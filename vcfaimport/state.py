"""Durable run state.

A campaign of ~1800 VMs runs for days across many sessions, so every decision
the tool makes is written to SQLite immediately. Killing the process mid-wave
and re-running `status` or `run` must always pick up exactly where it left off.
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

from .folders import folder_matches
from .inventory import VmRecord

# --- VM lifecycle -----------------------------------------------------------
S_PENDING = "pending"                    # in inventory, nothing done yet
S_PRECHECK_RUNNING = "precheck_running"
S_PRECHECK_PASSED = "precheck_passed"
S_PRECHECK_FAILED = "precheck_failed"
S_IMPORTING = "importing"
S_AWAITING_COMMIT = "awaiting_commit"    # commit_action = Wait, needs approval
S_COMMITTED = "committed"                # terminal success
S_FAILED = "failed"                      # terminal failure (retries exhausted)
S_ROLLING_BACK = "rolling_back"          # rollbackAction requested, operator reverting
S_ROLLBACK_FAILED = "rollback_failed"    # a rollback step failed; batch kept alive, needs a human
S_ROLLED_BACK = "rolled_back"            # ownership back with vCenter; retryable
S_SKIPPED = "skipped"                    # excluded by the operator

TERMINAL_STATES = (S_COMMITTED, S_FAILED, S_ROLLED_BACK, S_SKIPPED)
# rolling_back/rollback_failed included: `watch` stopping because nothing is
# "active" must not also mean it stops watching a stuck rollback (incident
# 2026-11-13 went unwatched for three days).
ACTIVE_STATES = (S_PRECHECK_RUNNING, S_IMPORTING, S_ROLLING_BACK, S_ROLLBACK_FAILED)
# A VM in one of these is inside a batch that already carries its wave (or is
# done): moving it to another wave would not move it, only mislabel it.
WAVE_LOCKED_STATES = (S_PRECHECK_RUNNING, S_IMPORTING, S_AWAITING_COMMIT,
                      S_ROLLING_BACK, S_ROLLBACK_FAILED, S_COMMITTED)
# A VM in one of these has not been handed to the importer (or is back with
# vCenter): a new discovery pass refreshes its recorded source facts.
PROVENANCE_REFRESH_STATES = (S_PENDING, S_PRECHECK_PASSED, S_PRECHECK_FAILED,
                             S_FAILED, S_ROLLED_BACK, S_SKIPPED)

# --- Batch lifecycle ---------------------------------------------------------
B_PLANNED = "planned"
B_APPLIED = "applied"
B_RUNNING = "running"
B_SUCCEEDED = "succeeded"
B_PARTIAL = "partial"
B_FAILED = "failed"
B_TIMEDOUT = "timedout"
B_ROLLING_BACK = "rolling_back"
B_ROLLED_BACK = "rolled_back"
B_DELETED = "deleted"
# A precheck batch in one of these has its verdict on every VM row; the object
# on the cluster only holds storage reservations from here on.
PRECHECK_DONE_STATES = (B_SUCCEEDED, B_PARTIAL, B_FAILED)

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT
);

CREATE TABLE IF NOT EXISTS vms (
    moref          TEXT PRIMARY KEY,
    vm_name        TEXT NOT NULL DEFAULT '',
    namespace      TEXT NOT NULL,
    mode           TEXT NOT NULL DEFAULT 'preserve',
    wave           INTEGER NOT NULL DEFAULT 1,
    grp            TEXT NOT NULL DEFAULT '',
    nics_json      TEXT NOT NULL DEFAULT '[]',
    notes          TEXT NOT NULL DEFAULT '',
    src_row        INTEGER NOT NULL DEFAULT 0,
    state          TEXT NOT NULL DEFAULT 'pending',
    attempts       INTEGER NOT NULL DEFAULT 0,
    batch_name     TEXT,
    precheck_batch TEXT,
    operation_name TEXT,
    last_phase     TEXT,
    message        TEXT,
    created_at     TEXT NOT NULL,
    updated_at     TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_vms_state ON vms(state);
CREATE INDEX IF NOT EXISTS idx_vms_wave  ON vms(wave);
CREATE INDEX IF NOT EXISTS idx_vms_ns    ON vms(namespace);

CREATE TABLE IF NOT EXISTS batches (
    name          TEXT NOT NULL,
    namespace     TEXT NOT NULL,
    run_id        TEXT NOT NULL DEFAULT '',
    wave          INTEGER NOT NULL DEFAULT 1,
    stage         TEXT NOT NULL DEFAULT 'import',
    state         TEXT NOT NULL DEFAULT 'planned',
    vm_count      INTEGER NOT NULL DEFAULT 0,
    manifest_path TEXT,
    message       TEXT,
    created_at    TEXT NOT NULL,
    applied_at    TEXT,
    finished_at   TEXT,
    PRIMARY KEY (name, namespace)
);
CREATE INDEX IF NOT EXISTS idx_batches_state ON batches(state);

CREATE TABLE IF NOT EXISTS transitions (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    ts         TEXT NOT NULL,
    moref      TEXT NOT NULL,
    vm_name    TEXT NOT NULL DEFAULT '',
    namespace  TEXT NOT NULL DEFAULT '',
    from_state TEXT,
    to_state   TEXT NOT NULL,
    stage      TEXT,
    batch      TEXT,
    operation  TEXT,
    phase      TEXT,
    message    TEXT,
    wave       INTEGER,
    attempt    INTEGER,
    held_secs  REAL
);
CREATE INDEX IF NOT EXISTS idx_trans_moref ON transitions(moref);
CREATE INDEX IF NOT EXISTS idx_trans_ts    ON transitions(ts);

-- What a wave is for, as the people running the campaign describe it: typically
-- the tenant its VMs belong to. Keyed by wave number; it follows its VMs when
-- two waves swap places.
CREATE TABLE IF NOT EXISTS wave_info (
    wave       INTEGER PRIMARY KEY,
    name       TEXT NOT NULL DEFAULT '',
    notes      TEXT NOT NULL DEFAULT '',
    updated_at TEXT,
    updated_by TEXT
);

CREATE TABLE IF NOT EXISTS discovered (
    moref         TEXT PRIMARY KEY,
    name          TEXT NOT NULL DEFAULT '',
    power_state   TEXT NOT NULL DEFAULT '',
    cpu_count     INTEGER NOT NULL DEFAULT 0,
    memory_mb     INTEGER NOT NULL DEFAULT 0,
    folder        TEXT NOT NULL DEFAULT '',
    cluster       TEXT NOT NULL DEFAULT '',
    host          TEXT NOT NULL DEFAULT '',
    guest_os      TEXT NOT NULL DEFAULT '',
    tools_status  TEXT NOT NULL DEFAULT '',
    nics_json     TEXT NOT NULL DEFAULT '[]',
    networks      TEXT NOT NULL DEFAULT '',
    selected      INTEGER NOT NULL DEFAULT 0,
    namespace     TEXT NOT NULL DEFAULT '',
    wave          INTEGER NOT NULL DEFAULT 0,   -- 0 = not set; the map or --wave decides
    notes         TEXT NOT NULL DEFAULT '',
    discovered_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_disc_selected ON discovered(selected);
CREATE INDEX IF NOT EXISTS idx_disc_cluster  ON discovered(cluster);

CREATE TABLE IF NOT EXISTS events (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    ts       TEXT NOT NULL,
    level    TEXT NOT NULL DEFAULT 'info',
    moref    TEXT,
    batch    TEXT,
    message  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_events_ts ON events(ts);

-- change windows: a stage to run between start_at and end_at (UTC)
CREATE TABLE IF NOT EXISTS schedules (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    stage        TEXT NOT NULL,
    body_json    TEXT NOT NULL,
    start_at     TEXT NOT NULL,
    end_at       TEXT NOT NULL,
    state        TEXT NOT NULL DEFAULT 'scheduled',
    created_by   TEXT,
    created_at   TEXT NOT NULL,
    approval_id  INTEGER,
    job_id       TEXT,
    message      TEXT,
    started_at   TEXT,
    finished_at  TEXT
);

-- two-person rule: a request, and a different person's decision
CREATE TABLE IF NOT EXISTS approvals (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    stage        TEXT NOT NULL,
    body_json    TEXT NOT NULL,
    summary      TEXT,
    requested_by TEXT,
    requested_at TEXT NOT NULL,
    state        TEXT NOT NULL DEFAULT 'pending',
    decided_by   TEXT,
    decided_at   TEXT,
    note         TEXT,
    job_id       TEXT,
    schedule_id  INTEGER
);

-- console users; only a hash of each personal token is kept
CREATE TABLE IF NOT EXISTS users (
    name       TEXT PRIMARY KEY,
    role       TEXT NOT NULL,
    token_hash TEXT NOT NULL,
    created_at TEXT NOT NULL,
    created_by TEXT,
    disabled   INTEGER NOT NULL DEFAULT 0,
    last_seen  TEXT
);

-- who accepted the terms of use (DISCLAIMER.md) in the console, and exactly which text
CREATE TABLE IF NOT EXISTS acceptances (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    identity    TEXT NOT NULL,
    name        TEXT NOT NULL,
    version     TEXT NOT NULL,
    sha256      TEXT NOT NULL,
    accepted_at TEXT NOT NULL,
    via         TEXT,
    client      TEXT,
    user_agent  TEXT
);
CREATE INDEX IF NOT EXISTS idx_accept_identity ON acceptances(identity, sha256);

-- post-import verification history (the latest result also sits on the VM)
CREATE TABLE IF NOT EXISTS verifications (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    moref       TEXT NOT NULL,
    ts          TEXT NOT NULL,
    verdict     TEXT NOT NULL,
    checks_json TEXT NOT NULL,
    actor       TEXT
);
CREATE INDEX IF NOT EXISTS idx_verif_moref ON verifications(moref);
"""


# Cross-vCenter vMotion (xvc.py): one row per source VM moved from a legacy vCenter to the
# VCF vCenter. Separate from vms/transitions on purpose: a source moref can collide with a VCF
# moref, and nothing the import pipeline counts (waves, estimates, overview) may change meaning.
MIG_SCHEMA = """
CREATE TABLE IF NOT EXISTS migrations (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    src_vc         TEXT NOT NULL,
    src_moref      TEXT NOT NULL,
    instance_uuid  TEXT NOT NULL DEFAULT '',
    vm_name        TEXT NOT NULL DEFAULT '',
    src_folder     TEXT NOT NULL DEFAULT '',
    state          TEXT NOT NULL,
    placement_json TEXT NOT NULL DEFAULT '{}',   -- what the operator chose (names)
    plan_json      TEXT NOT NULL DEFAULT '{}',   -- what was submitted (ids), never a password
    task_moref     TEXT NOT NULL DEFAULT '',
    target_vc      TEXT NOT NULL DEFAULT '',
    target_moref   TEXT NOT NULL DEFAULT '',
    post_check_json TEXT NOT NULL DEFAULT '{}',
    progress       INTEGER NOT NULL DEFAULT 0,
    attempts       INTEGER NOT NULL DEFAULT 0,
    message        TEXT NOT NULL DEFAULT '',
    created_at     TEXT NOT NULL,
    updated_at     TEXT NOT NULL,
    submitted_at   TEXT,
    landed_at      TEXT,
    UNIQUE (src_vc, src_moref)
);
CREATE INDEX IF NOT EXISTS idx_mig_state ON migrations(state);
CREATE INDEX IF NOT EXISTS idx_mig_uuid  ON migrations(instance_uuid);

CREATE TABLE IF NOT EXISTS mig_transitions (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    ts         TEXT NOT NULL,
    mig_id     INTEGER NOT NULL,
    src_vc     TEXT NOT NULL,
    src_moref  TEXT NOT NULL,
    vm_name    TEXT NOT NULL DEFAULT '',
    from_state TEXT,
    to_state   TEXT NOT NULL,
    task       TEXT,
    target_moref TEXT,
    message    TEXT,
    attempt    INTEGER,
    actor      TEXT
);
CREATE INDEX IF NOT EXISTS idx_migtr_mig ON mig_transitions(mig_id);

-- The legacy vCenter's VMs as last read (Discover), and which are selected to move (Select).
CREATE TABLE IF NOT EXISTS xvc_discovered (
    src_vc        TEXT NOT NULL,
    moref         TEXT NOT NULL,
    name          TEXT NOT NULL DEFAULT '',
    folder        TEXT NOT NULL DEFAULT '',
    cluster       TEXT NOT NULL DEFAULT '',
    power_state   TEXT NOT NULL DEFAULT '',
    cpu_count     INTEGER NOT NULL DEFAULT 0,
    memory_mb     INTEGER NOT NULL DEFAULT 0,
    tools_status  TEXT NOT NULL DEFAULT '',
    networks      TEXT NOT NULL DEFAULT '',
    disks_gb      REAL NOT NULL DEFAULT 0,
    instance_uuid TEXT NOT NULL DEFAULT '',
    selected      INTEGER NOT NULL DEFAULT 0,
    discovered_at TEXT NOT NULL,
    PRIMARY KEY (src_vc, moref)
);
"""

M_PENDING = "mig_pending"            # planned; not moved
M_MIGRATING = "mig_migrating"        # written BEFORE the relocate is submitted; unknown stays here
M_LANDED = "mig_landed"              # found on the target; post-move checks not passed (yet)
M_VERIFIED = "mig_verified"          # landed and every post-move check passed
M_POST_FAILED = "mig_post_failed"    # landed, but a post-move check failed (datastore, policy, NIC, ...)
M_FAILED = "mig_failed"              # still on the source; retryable
M_SKIPPED = "mig_skipped"            # excluded by the operator
MIG_STATES = (M_PENDING, M_MIGRATING, M_LANDED, M_VERIFIED, M_POST_FAILED, M_FAILED, M_SKIPPED)
# A placement may only change while the VM has not left (or tried to leave) the source.
MIG_PLACEABLE_STATES = (M_PENDING, M_FAILED)
MIG_ON_TARGET_STATES = (M_LANDED, M_VERIFIED, M_POST_FAILED)


class MigrationLocked(Exception):
    """A migration record that may not change in its current state."""


# Columns added after the first release. CREATE TABLE IF NOT EXISTS will not add
# them to a database that already exists, so _migrate() does it explicitly.
ADDED_COLUMNS = {
    "users": [
        ("password_hash", "TEXT"),
    ],
    "vms": [
        ("src_vcenter", "TEXT NOT NULL DEFAULT ''"),
        ("src_cluster", "TEXT NOT NULL DEFAULT ''"),
        ("src_folder", "TEXT NOT NULL DEFAULT ''"),
        ("src_host", "TEXT NOT NULL DEFAULT ''"),
        ("src_networks", "TEXT NOT NULL DEFAULT ''"),
        ("src_power", "TEXT NOT NULL DEFAULT ''"),
        ("src_cpu", "INTEGER NOT NULL DEFAULT 0"),
        ("src_memory_mb", "INTEGER NOT NULL DEFAULT 0"),
        ("src_tools", "TEXT NOT NULL DEFAULT ''"),
        ("target_resource", "TEXT NOT NULL DEFAULT ''"),
        ("precheck_started_at", "TEXT"),
        ("precheck_finished_at", "TEXT"),
        ("import_started_at", "TEXT"),
        ("committed_at", "TEXT"),
        ("rolled_back_at", "TEXT"),
        ("src_datacenter", "TEXT NOT NULL DEFAULT ''"),
        ("app", "TEXT NOT NULL DEFAULT ''"),
        ("src_ip", "TEXT NOT NULL DEFAULT ''"),
        ("src_layout", "TEXT NOT NULL DEFAULT ''"),       # disks + devices as last recorded (see disk_layout)
        ("verify_state", "TEXT NOT NULL DEFAULT ''"),     # '', ok, warn, fail
        ("verified_at", "TEXT"),
        ("verify_json", "TEXT NOT NULL DEFAULT '[]'"),
    ],
    "discovered": [
        ("datacenter", "TEXT NOT NULL DEFAULT ''"),
        ("tags_json", "TEXT NOT NULL DEFAULT '[]'"),      # ["Category:Tag", ...]
        ("facts_json", "TEXT NOT NULL DEFAULT '{}'"),     # readiness facts from VM detail
        ("ip", "TEXT NOT NULL DEFAULT ''"),
        ("app", "TEXT NOT NULL DEFAULT ''"),              # set by hand; wins over the tag
    ],
    "transitions": [
        ("actor", "TEXT"),                                # who (or what) caused the change
    ],
    "events": [
        ("actor", "TEXT"),
    ],
    "migrations": [
        ("wave", "INTEGER NOT NULL DEFAULT 0"),           # the wave it moves (and then imports) in
        ("namespace", "TEXT NOT NULL DEFAULT ''"),        # where it is imported (landing map)
        ("handed_off_at", "TEXT"),                         # discovered + staged into the import queue
    ],
}

# When a VM reaches one of these states, stamp the matching column.
STATE_TIMESTAMPS = {
    S_PRECHECK_RUNNING: "precheck_started_at",
    S_PRECHECK_PASSED: "precheck_finished_at",
    S_PRECHECK_FAILED: "precheck_finished_at",
    S_IMPORTING: "import_started_at",
    S_COMMITTED: "committed_at",
    S_ROLLED_BACK: "rolled_back_at",
}


def _mig_row(row: sqlite3.Row) -> Dict[str, Any]:
    rec = dict(row)
    for col in ("placement_json", "plan_json", "post_check_json"):
        try:
            rec[col[:-5]] = json.loads(rec.get(col) or "{}")
        except json.JSONDecodeError:
            rec[col[:-5]] = {}
    return rec


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_ts(value: Optional[str]) -> Optional[datetime]:
    if not value:
        return None
    try:
        return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except (ValueError, TypeError):
        return None


def disk_layout(facts_json: Any) -> str:
    """A short, stable description of a VM's disks and legacy devices from its discovery facts, e.g.
    "2 disk(s) 70 GB; snapshot; 1 serial"; "" when the facts carry no disk detail (an older discover)."""
    try:
        facts = json.loads(facts_json or "{}") or {}
    except (TypeError, ValueError):
        return ""
    disks = facts.get("disks") if isinstance(facts, dict) else None
    if not isinstance(disks, dict):
        return ""
    gb = sum((d.get("capacity_gb") or 0) for d in disks.values() if isinstance(d, dict))
    parts = ["{} disk(s) {:g} GB".format(len(disks), round(gb, 1))]
    if any(isinstance(d, dict) and d.get("delta") for d in disks.values()):
        parts.append("snapshot")
    parts += ["{} {}".format(n, k) for k, n in sorted((facts.get("devices") or {}).items()) if n]
    return "; ".join(parts)


class Store:
    def __init__(self, path: str, ledger_path: Optional[str] = None,
                 check_same_thread: bool = True):
        """check_same_thread=False lets one connection serve several threads;
        the caller must then serialise access (the web console does, with a lock)."""
        self.path = str(Path(path).expanduser())
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        # The ledger is an append-only JSONL mirror of the transitions table. It
        # survives the database being deleted or rebuilt, and can be shipped
        # straight to a ticket, a SIEM, or a change record.
        self.ledger_path = str(
            Path(ledger_path).expanduser() if ledger_path
            else Path(self.path).parent / "ledger.jsonl"
        )
        self.conn = sqlite3.connect(self.path, timeout=30, check_same_thread=check_same_thread)
        # Who is acting: an OS user for the CLI, a console user for web jobs.
        # Recorded on every transition and event, and in the ledger.
        self.actor: Optional[str] = None
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA foreign_keys=ON")
        with closing(self.conn.cursor()) as cur:
            cur.executescript(SCHEMA)
            cur.executescript(MIG_SCHEMA)
        self.conn.commit()
        self._migrate()

    def _migrate(self) -> None:
        """Add columns introduced after a database was first created."""
        for table, columns in ADDED_COLUMNS.items():
            existing = {r["name"] for r in
                        self.conn.execute("PRAGMA table_info({})".format(table)).fetchall()}
            for name, decl in columns:
                if name not in existing:
                    self.conn.execute(
                        "ALTER TABLE {} ADD COLUMN {} {}".format(table, name, decl))
        self.conn.commit()

    def _append_ledger(self, entry: Dict[str, Any]) -> None:
        try:
            Path(self.ledger_path).parent.mkdir(parents=True, exist_ok=True)
            with open(self.ledger_path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(entry, sort_keys=True) + "\n")
        except OSError:
            # The ledger is a convenience mirror; never fail a migration over it.
            pass

    # ------------------------------------------------------------ reset
    # What one campaign leaves behind. People, workspace settings and the vCenter
    # server belong to the workspace and survive a reset; so does the discovered
    # inventory when asked (its per-VM choices are cleared either way).
    CAMPAIGN_TABLES = ("vms", "batches", "transitions", "wave_info", "events", "schedules",
                       "approvals", "verifications", "migrations", "mig_transitions")
    CAMPAIGN_META = ("run_id", "inventory_path")
    DISCOVERY_META = ("discovered_at", "vc_networks", "vc_namespaces", "vc_subnets", "vc_storage_policies")

    def backup_to(self, path: str) -> None:
        """A consistent copy of the whole database, taken while other connections stay open."""
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(path)) as dst:
            self.conn.backup(dst)

    def clear_campaign(self, keep_discovered: bool = False) -> None:
        """Empty every campaign table in one transaction. Callers archive first
        (`backup_to`) and check that nothing is in flight: this bypasses
        set_vm_state on purpose, as there is no VM left to have a transition."""
        with self.conn:
            for table in self.CAMPAIGN_TABLES:
                self.conn.execute("DELETE FROM {}".format(table))
            meta = self.CAMPAIGN_META + (() if keep_discovered else self.DISCOVERY_META)
            self.conn.execute("DELETE FROM meta WHERE key IN ({})".format(",".join("?" * len(meta))), meta)
            if keep_discovered:
                self.conn.execute("UPDATE discovered SET selected=0, namespace='', wave=0, notes='', app=''")
                self.conn.execute("UPDATE xvc_discovered SET selected=0")
            else:
                self.conn.execute("DELETE FROM discovered")
                self.conn.execute("DELETE FROM xvc_discovered")

    def note_in_ledger(self, event: str, message: str, **extra: Any) -> None:
        """A line in the ledger that is not a VM transition, e.g. a campaign reset."""
        self._append_ledger(dict(extra, ts=_now(), event=event, message=message, actor=self.actor))

    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> "Store":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    # ------------------------------------------------------------ meta
    def set_meta(self, key: str, value: Any) -> None:
        self.conn.execute(
            "INSERT INTO meta(key, value) VALUES(?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, json.dumps(value)),
        )
        self.conn.commit()

    def get_meta(self, key: str, default: Any = None) -> Any:
        row = self.conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return json.loads(row["value"]) if row else default

    # ------------------------------------------------------------- vms
    def sync_inventory(self, records: Sequence[VmRecord]) -> Dict[str, Any]:
        """Merge the inventory into the store without losing progress.

        New rows are inserted as pending. Rows already in a terminal or active
        state keep that state; their target definition is only refreshed while
        they are still pending, so a mid-flight VM can never have its target
        silently changed underneath it.
        """
        summary = {"added": 0, "updated": 0, "unchanged": 0, "locked": 0, "conflicts": []}
        for rec in records:
            existing = self.get_vm(rec.moref)
            nics_json = json.dumps([n.to_dict() for n in rec.nics])
            if existing is None:
                self.conn.execute(
                    "INSERT INTO vms(moref, vm_name, namespace, mode, wave, grp, nics_json, notes,"
                    " src_row, state, created_at, updated_at, app)"
                    " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (rec.moref, rec.vm_name, rec.namespace, rec.mode, rec.wave,
                     rec.group, nics_json, rec.notes, rec.row, S_PENDING, _now(), _now(),
                     getattr(rec, "app", "") or ""),
                )
                self._queued_transition(rec)
                self._provenance_from_discovery(rec.moref)
                summary["added"] += 1
                continue

            app = getattr(rec, "app", "") or ""
            if existing["app"] != app and existing["state"] not in WAVE_LOCKED_STATES:
                # An app label is bookkeeping, not a target: safe to refresh any time
                # the VM is not already in a batch.
                self.conn.execute("UPDATE vms SET app=? WHERE moref=?", (app, rec.moref))
            changed = (
                existing["namespace"] != rec.namespace
                or existing["nics_json"] != nics_json
                or existing["mode"] != rec.mode
                or existing["wave"] != rec.wave
                or existing["grp"] != rec.group
            )
            if not changed:
                summary["unchanged"] += 1
                continue
            if existing["state"] in (S_PENDING, S_PRECHECK_FAILED, S_FAILED, S_SKIPPED):
                self.conn.execute(
                    "UPDATE vms SET vm_name=?, namespace=?, mode=?, wave=?, grp=?, nics_json=?,"
                    " notes=?, src_row=?, updated_at=? WHERE moref=?",
                    (rec.vm_name, rec.namespace, rec.mode, rec.wave, rec.group,
                     nics_json, rec.notes, rec.row, _now(), rec.moref),
                )
                summary["updated"] += 1
            else:
                summary["locked"] += 1
                summary["conflicts"].append(
                    "{} ({}) is {} -- inventory change ignored".format(
                        rec.moref, rec.vm_name, existing["state"])
                )
        self.conn.commit()
        return summary

    def _queued_transition(self, rec: VmRecord) -> None:
        """The first ledger entry for a VM: the moment it entered the campaign."""
        ts = _now()
        entry = {
            "ts": ts, "moref": rec.moref, "vm_name": rec.vm_name, "namespace": rec.namespace,
            "from_state": None, "to_state": S_PENDING, "stage": "queue", "batch": None,
            "operation": None, "phase": None, "message": "queued for import",
            "wave": rec.wave, "attempt": 0, "held_secs": None, "actor": self.actor,
        }
        self.conn.execute(
            "INSERT INTO transitions(ts, moref, vm_name, namespace, from_state, to_state,"
            " stage, batch, operation, phase, message, wave, attempt, held_secs, actor)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (ts, rec.moref, rec.vm_name, rec.namespace, None, S_PENDING, "queue", None,
             None, None, "queued for import", rec.wave, 0, None, self.actor),
        )
        self._append_ledger(entry)

    def _provenance_from_discovery(self, moref: str) -> List[str]:
        """Copy the vCenter facts onto the VM row so the record stands alone.

        Returns what changed since the facts were last recorded (moved, powered
        on or off, Tools state). Only facts that were known before count: a row
        loaded from a CSV has nothing to drift from yet. Renames are detected by
        upsert_discovered, which also decides whether the queued name follows.
        """
        row = self.conn.execute(
            "SELECT * FROM discovered WHERE moref=?", (moref,)).fetchone()
        vm = self.get_vm(moref)
        if row is None or vm is None:
            return []
        changes: List[str] = []
        # Disks and legacy devices vouch the same way folder and power do: a snapshot taken, a disk added or
        # grown after a precheck passed means the pass describes a different VM. Compared only when both the
        # recorded and the new discovery carry the layout: the first discover after an upgrade has nothing
        # to compare, and must not send every prechecked VM back to pending.
        layout = disk_layout(row["facts_json"])
        recorded = vm["src_layout"] if "src_layout" in vm.keys() else ""
        if recorded and layout and recorded != layout:
            changes.append("disks or devices {} -> {}".format(recorded, layout))
        if vm["src_power"] or vm["src_folder"]:      # facts came from an earlier discovery
            for label, old, new in (("folder", vm["src_folder"], row["folder"]),
                                    ("power", vm["src_power"], row["power_state"]),
                                    ("Tools", vm["src_tools"], row["tools_status"])):
                if old and new and old != new:
                    changes.append("{} {} -> {}".format(label, old, new))
        self.conn.execute(
            "UPDATE vms SET src_vcenter=?, src_cluster=?, src_folder=?, src_host=?,"
            " src_networks=?, src_power=?, src_cpu=?, src_memory_mb=?, src_tools=?,"
            " src_datacenter=?, src_ip=?, src_layout=? WHERE moref=?",
            (str(self.get_meta("vcenter") or ""), row["cluster"], row["folder"], row["host"],
             row["networks"], row["power_state"], row["cpu_count"], row["memory_mb"],
             row["tools_status"], row["datacenter"], row["ip"] or "", layout or recorded, moref),
        )
        return changes

    def get_vm(self, moref: str) -> Optional[sqlite3.Row]:
        return self.conn.execute("SELECT * FROM vms WHERE moref=?", (moref,)).fetchone()

    def query_vms(
        self,
        states: Optional[Sequence[str]] = None,
        wave: Optional[int] = None,
        namespace: Optional[str] = None,
        morefs: Optional[Sequence[str]] = None,
        batch_name: Optional[str] = None,
        limit: Optional[int] = None,
        order: str = "wave, namespace, grp, vm_name",
        folders: Optional[Sequence[str]] = None,
        folder_exact: bool = False,
    ) -> List[sqlite3.Row]:
        """Query queued VMs. `folders` scopes to source-folder subtrees (see folders.py)."""
        sql = "SELECT * FROM vms WHERE 1=1"
        params: List[Any] = []
        if states:
            sql += " AND state IN ({})".format(",".join("?" * len(states)))
            params += list(states)
        if wave is not None:
            sql += " AND wave=?"
            params.append(wave)
        if namespace:
            sql += " AND namespace=?"
            params.append(namespace)
        if morefs:
            sql += " AND moref IN ({})".format(",".join("?" * len(morefs)))
            params += list(morefs)
        if batch_name:
            sql += " AND (batch_name=? OR precheck_batch=?)"
            params += [batch_name, batch_name]
        sql += " ORDER BY " + order
        if limit and not folders:
            sql += " LIMIT {}".format(int(limit))
        rows = list(self.conn.execute(sql, params).fetchall())
        if folders:
            # Subtree semantics live in Python; the limit is applied afterwards.
            rows = [r for r in rows
                    if folder_matches(r["src_folder"] or "", folders, exact=folder_exact)]
            if limit:
                rows = rows[:int(limit)]
        return rows

    def set_vm_state(
        self,
        moref: str,
        state: str,
        *,
        message: Optional[str] = None,
        phase: Optional[str] = None,
        batch_name: Optional[str] = None,
        precheck_batch: Optional[str] = None,
        operation_name: Optional[str] = None,
        target_resource: Optional[str] = None,
        stage: Optional[str] = None,
        bump_attempts: bool = False,
    ) -> None:
        """Move a VM to a new state, recording the transition.

        Every state change is written to the transitions table and mirrored to
        the append-only ledger, so the full history of each VM is recoverable
        long after the campaign ends.
        """
        before = self.get_vm(moref)
        if before is None:
            return
        now = _now()

        sets = ["state=?", "updated_at=?"]
        params: List[Any] = [state, now]
        for column, value in (
            ("message", message),
            ("last_phase", phase),
            ("batch_name", batch_name),
            ("precheck_batch", precheck_batch),
            ("operation_name", operation_name),
            ("target_resource", target_resource),
        ):
            if value is not None:
                sets.append("{}=?".format(column))
                params.append(value if value != "" else None)
        if bump_attempts:
            sets.append("attempts=attempts+1")

        # Stamp the milestone columns the first time each is reached.
        stamp = STATE_TIMESTAMPS.get(state)
        if stamp and before["state"] != state:
            sets.append("{}=?".format(stamp))
            params.append(now)

        params.append(moref)
        self.conn.execute("UPDATE vms SET {} WHERE moref=?".format(", ".join(sets)), params)

        if before["state"] != state:
            self._record_transition(
                before, state, now,
                stage=stage,
                batch=batch_name or precheck_batch or before["batch_name"],
                operation=operation_name or before["operation_name"],
                phase=phase,
                message=message,
                bump_attempts=bump_attempts,
            )
        self.conn.commit()

    def _record_transition(
        self,
        before: sqlite3.Row,
        to_state: str,
        ts: str,
        *,
        stage: Optional[str] = None,
        batch: Optional[str] = None,
        operation: Optional[str] = None,
        phase: Optional[str] = None,
        message: Optional[str] = None,
        bump_attempts: bool = False,
    ) -> None:
        # How long the VM sat in the state it is leaving.
        start = _parse_ts(before["updated_at"]) or _parse_ts(before["created_at"])
        end = _parse_ts(ts)
        held = (end - start).total_seconds() if (start and end) else None
        attempt = before["attempts"] + (1 if bump_attempts else 0)

        entry = {
            "ts": ts,
            "moref": before["moref"],
            "vm_name": before["vm_name"],
            "namespace": before["namespace"],
            "from_state": before["state"],
            "to_state": to_state,
            "stage": stage,
            "batch": batch,
            "operation": operation,
            "phase": phase,
            "message": (message or "")[:2000] or None,
            "wave": before["wave"],
            "attempt": attempt,
            "held_secs": round(held, 1) if held is not None else None,
            "actor": self.actor,
        }
        self.conn.execute(
            "INSERT INTO transitions(ts, moref, vm_name, namespace, from_state, to_state,"
            " stage, batch, operation, phase, message, wave, attempt, held_secs, actor)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (entry["ts"], entry["moref"], entry["vm_name"], entry["namespace"],
             entry["from_state"], entry["to_state"], entry["stage"], entry["batch"],
             entry["operation"], entry["phase"], entry["message"], entry["wave"],
             entry["attempt"], entry["held_secs"], entry["actor"]),
        )
        self._append_ledger(entry)

    def transitions(
        self,
        moref: Optional[str] = None,
        limit: Optional[int] = None,
        to_state: Optional[str] = None,
        since: Optional[str] = None,
        newest_first: bool = False,
        until: Optional[str] = None,
    ) -> List[sqlite3.Row]:
        sql = "SELECT * FROM transitions WHERE 1=1"
        params: List[Any] = []
        if moref:
            sql += " AND moref=?"
            params.append(moref)
        if to_state:
            sql += " AND to_state=?"
            params.append(to_state)
        if since:
            sql += " AND ts >= ?"
            params.append(since)
        if until:
            sql += " AND ts <= ?"
            params.append(until)
        sql += " ORDER BY id DESC" if newest_first else " ORDER BY id ASC"
        if limit:
            sql += " LIMIT {}".format(int(limit))
        return list(self.conn.execute(sql, params).fetchall())

    def transition_stats(self) -> Dict[str, Any]:
        """Throughput and duration figures for the campaign so far."""
        row = self.conn.execute(
            "SELECT COUNT(*) AS n, MIN(ts) AS first_ts, MAX(ts) AS last_ts FROM transitions"
        ).fetchone()
        out: Dict[str, Any] = {
            "transitions": row["n"], "first": row["first_ts"], "last": row["last_ts"]}

        durations = self.conn.execute(
            "SELECT AVG(d) AS avg_d, MIN(d) AS min_d, MAX(d) AS max_d, COUNT(*) AS n FROM ("
            "  SELECT (julianday(committed_at) - julianday(import_started_at)) * 86400.0 AS d"
            "  FROM vms WHERE committed_at IS NOT NULL AND import_started_at IS NOT NULL)"
        ).fetchone()
        if durations and durations["n"]:
            out["import_seconds"] = {
                "count": durations["n"],
                "avg": round(durations["avg_d"] or 0, 1),
                "min": round(durations["min_d"] or 0, 1),
                "max": round(durations["max_d"] or 0, 1),
            }
        return out

    def attach_provenance(self, moref: str, source: Dict[str, Any]) -> None:
        """Record where a VM came from, captured at the moment it was queued."""
        self.conn.execute(
            "UPDATE vms SET src_vcenter=?, src_cluster=?, src_folder=?, src_host=?,"
            " src_networks=?, src_power=?, src_cpu=?, src_memory_mb=?, src_tools=?"
            " WHERE moref=?",
            (source.get("vcenter", ""), source.get("cluster", ""), source.get("folder", ""),
             source.get("host", ""), source.get("networks", ""), source.get("power_state", ""),
             int(source.get("cpu_count") or 0), int(source.get("memory_mb") or 0),
             source.get("tools_status", ""), moref),
        )
        self.conn.commit()

    def set_many_states(self, morefs: Iterable[str], state: str, **kwargs) -> int:
        count = 0
        for moref in morefs:
            self.set_vm_state(moref, state, **kwargs)
            count += 1
        return count

    def counts(self, wave: Optional[int] = None) -> Dict[str, int]:
        sql = "SELECT state, COUNT(*) AS n FROM vms"
        params: List[Any] = []
        if wave is not None:
            sql += " WHERE wave=?"
            params.append(wave)
        sql += " GROUP BY state"
        return {r["state"]: r["n"] for r in self.conn.execute(sql, params).fetchall()}

    def waves(self) -> List[int]:
        rows = self.conn.execute("SELECT DISTINCT wave FROM vms ORDER BY wave").fetchall()
        return [r["wave"] for r in rows]

    WAVE_NAME_MAX = 60
    WAVE_NOTES_MAX = 2000

    def wave_info(self) -> Dict[int, Dict[str, Any]]:
        """wave -> {name, notes, updated_at, updated_by}, for every wave ever described."""
        return {r["wave"]: dict(r) for r in self.conn.execute("SELECT * FROM wave_info ORDER BY wave")}

    def set_wave_info(self, wave: int, name: Optional[str] = None,
                      notes: Optional[str] = None) -> Dict[str, Any]:
        """Name a wave and/or write its notes. None leaves a field as it is; "" clears it.

        Not a state change: recorded as an event, like moving VMs between waves.
        """
        wave = int(wave)
        if wave < 1:
            raise ValueError("wave must be 1 or higher")
        current = self.wave_info().get(wave) or {"name": "", "notes": ""}
        new_name = current["name"] if name is None else " ".join(str(name).split())
        new_notes = current["notes"] if notes is None else str(notes).strip()
        if len(new_name) > self.WAVE_NAME_MAX:
            raise ValueError("a wave name is at most {} characters".format(self.WAVE_NAME_MAX))
        if len(new_notes) > self.WAVE_NOTES_MAX:
            raise ValueError("wave notes are at most {} characters".format(self.WAVE_NOTES_MAX))
        if (new_name, new_notes) == (current["name"], current["notes"]):
            return dict(current, wave=wave)
        now = _now()
        self.conn.execute(
            "INSERT INTO wave_info(wave, name, notes, updated_at, updated_by) VALUES(?,?,?,?,?)"
            " ON CONFLICT(wave) DO UPDATE SET name=excluded.name, notes=excluded.notes,"
            " updated_at=excluded.updated_at, updated_by=excluded.updated_by",
            (wave, new_name, new_notes, now, self.actor))
        what = []
        if new_name != current["name"]:
            what.append("named {!r}".format(new_name) if new_name else "name cleared")
        if new_notes != current["notes"]:
            what.append("notes updated" if new_notes else "notes cleared")
        self.conn.execute(
            "INSERT INTO events(ts, level, moref, batch, message, actor) VALUES(?,?,?,?,?,?)",
            (now, "info", None, None, "wave {}: {}".format(wave, ", ".join(what)), self.actor))
        self.conn.commit()
        return {"wave": wave, "name": new_name, "notes": new_notes, "updated_at": now,
                "updated_by": self.actor}

    def set_vm_wave(self, morefs: Sequence[str], wave: int) -> Tuple[int, List[str]]:
        """Move queued VMs to another wave. Returns (moved, refusals).

        A wave is not a state, so this is not a transition; it is recorded as
        an event instead. VMs already in a batch (or committed) are refused.
        The discovery row is updated too, so re-staging keeps the choice.
        updated_at is left alone: it measures time held in the current state.
        """
        wave = int(wave)
        if wave < 1:
            raise ValueError("wave must be 1 or higher")
        moved, refused = 0, []
        for moref in morefs:
            row = self.get_vm(moref)
            if row is None:
                refused.append("{}: not in the import queue".format(moref))
                continue
            if row["state"] in WAVE_LOCKED_STATES:
                refused.append("{} ({}) is {}; its wave can no longer change".format(
                    moref, row["vm_name"], row["state"]))
                continue
            if row["wave"] == wave:
                continue
            self.conn.execute("UPDATE vms SET wave=? WHERE moref=?", (wave, moref))
            self.conn.execute("UPDATE discovered SET wave=? WHERE moref=?", (wave, moref))
            self.conn.execute(
                "INSERT INTO events(ts, level, moref, batch, message) VALUES(?,?,?,?,?)",
                (_now(), "info", moref, None,
                 "moved from wave {} to wave {}".format(row["wave"], wave)))
            moved += 1
        self.conn.commit()
        return moved, refused

    def app_members(self, apps: Sequence[str]) -> List[str]:
        """morefs of every queued VM belonging to any of these applications."""
        apps = [a for a in apps if a]
        if not apps:
            return []
        return [r["moref"] for r in self.conn.execute(
            "SELECT moref FROM vms WHERE app IN ({})".format(",".join("?" * len(apps))), apps)]

    def record_verification(self, moref: str, verdict: str, checks: List[Dict[str, Any]]) -> None:
        """A post-import check result. Not a state change: a committed VM stays committed."""
        now = _now()
        blob = json.dumps(checks)
        self.conn.execute(
            "INSERT INTO verifications(moref, ts, verdict, checks_json, actor) VALUES(?,?,?,?,?)",
            (moref, now, verdict, blob, self.actor))
        self.conn.execute("UPDATE vms SET verify_state=?, verified_at=?, verify_json=? WHERE moref=?",
                          (verdict, now, blob, moref))
        self.conn.commit()

    def set_app(self, morefs: Sequence[str], app: str) -> int:
        """Name the application of discovered (and queued, not in-flight) VMs by hand."""
        app = (app or "").strip()
        n = 0
        locked = ",".join("?" * len(WAVE_LOCKED_STATES))
        for moref in morefs:
            n += self.conn.execute("UPDATE discovered SET app=? WHERE moref=?", (app, moref)).rowcount
            self.conn.execute("UPDATE vms SET app=? WHERE moref=? AND state NOT IN ({})".format(locked),
                              [app, moref] + list(WAVE_LOCKED_STATES))
        self.conn.commit()
        return n

    def swap_waves(self, a: int, b: int) -> Tuple[bool, List[str]]:
        """Exchange two waves' positions in the running order, all or nothing."""
        a, b = int(a), int(b)
        if a < 1 or b < 1 or a == b:
            raise ValueError("two different waves, each 1 or higher, are needed")
        locked = self.conn.execute(
            "SELECT moref, vm_name, wave, state FROM vms WHERE wave IN (?,?) AND state IN ({})"
            .format(",".join("?" * len(WAVE_LOCKED_STATES))),
            [a, b] + list(WAVE_LOCKED_STATES)).fetchall()
        if locked:
            return False, ["{} ({}) in wave {} is {}".format(
                r["moref"], r["vm_name"], r["wave"], r["state"]) for r in locked[:10]]
        morefs = [r["moref"] for r in self.conn.execute(
            "SELECT moref FROM vms WHERE wave IN (?,?)", (a, b)).fetchall()]
        self.conn.execute(
            "UPDATE vms SET wave = CASE WHEN wave=? THEN ? ELSE ? END WHERE wave IN (?,?)",
            (a, b, a, a, b))
        for moref in morefs:
            self.conn.execute(
                "UPDATE discovered SET wave=(SELECT wave FROM vms WHERE moref=?) WHERE moref=?",
                (moref, moref))
        # A wave's name and notes describe its VMs (a tenant, say): they move with them.
        self.conn.execute("UPDATE wave_info SET wave = -wave WHERE wave IN (?,?)", (a, b))
        self.conn.execute("UPDATE wave_info SET wave = CASE WHEN wave=? THEN ? ELSE ? END WHERE wave IN (?,?)",
                          (-a, b, a, -a, -b))
        self.conn.execute(
            "INSERT INTO events(ts, level, moref, batch, message) VALUES(?,?,?,?,?)",
            (_now(), "info", None, None,
             "waves {} and {} swapped ({} VM(s))".format(a, b, len(morefs))))
        self.conn.commit()
        return True, []

    def state_matrix(self, column: str) -> Dict[Any, Dict[str, int]]:
        """{wave, namespace or app: {state: count}} in one query."""
        if column not in ("wave", "namespace", "app"):
            raise ValueError(column)
        out: Dict[Any, Dict[str, int]] = {}
        for r in self.conn.execute(
                "SELECT {0} AS k, state, COUNT(*) AS n FROM vms GROUP BY {0}, state".format(column)):
            out.setdefault(r["k"], {})[r["state"]] = r["n"]
        return out

    def batch_member_counts(self) -> Dict[Tuple[str, str], Dict[str, int]]:
        """{(namespace, batch): {state: count}} for every batch a VM currently points at."""
        out: Dict[Tuple[str, str], Dict[str, int]] = {}
        for col in ("batch_name", "precheck_batch"):
            for r in self.conn.execute(
                    "SELECT namespace, {0} AS b, state, COUNT(*) AS n FROM vms "
                    "WHERE {0} IS NOT NULL AND {0} != '' GROUP BY namespace, {0}, state"
                    .format(col)):
                bucket = out.setdefault((r["namespace"], r["b"]), {})
                bucket[r["state"]] = bucket.get(r["state"], 0) + r["n"]
        return out

    def namespaces(self) -> List[str]:
        rows = self.conn.execute("SELECT DISTINCT namespace FROM vms ORDER BY namespace").fetchall()
        return [r["namespace"] for r in rows]

    def subnets(self) -> List[Dict[str, str]]:
        """Distinct (namespace, subnet, kind, apiGroup) tuples referenced by the inventory."""
        out: Dict[str, Dict[str, str]] = {}
        for row in self.conn.execute("SELECT namespace, nics_json FROM vms").fetchall():
            for nic in json.loads(row["nics_json"]):
                if not nic.get("subnet"):
                    continue
                key = "{}|{}".format(row["namespace"], nic["subnet"])
                out[key] = {
                    "namespace": row["namespace"],
                    "subnet": nic["subnet"],
                    "kind": nic.get("subnet_kind", "Subnet"),
                    "api_group": nic.get("subnet_api_group", ""),
                }
        return sorted(out.values(), key=lambda d: (d["namespace"], d["subnet"]))

    # --------------------------------------------------------- batches
    def create_batch(
        self,
        name: str,
        namespace: str,
        run_id: str,
        wave: int,
        stage: str,
        vm_count: int,
        manifest_path: Optional[str] = None,
    ) -> None:
        self.conn.execute(
            "INSERT INTO batches(name, namespace, run_id, wave, stage, state, vm_count,"
            " manifest_path, created_at) VALUES(?,?,?,?,?,?,?,?,?)"
            " ON CONFLICT(name, namespace) DO UPDATE SET"
            " run_id=excluded.run_id, wave=excluded.wave, stage=excluded.stage,"
            " vm_count=excluded.vm_count, manifest_path=excluded.manifest_path",
            (name, namespace, run_id, wave, stage, B_PLANNED, vm_count, manifest_path, _now()),
        )
        self.conn.commit()

    def set_batch_state(
        self,
        name: str,
        namespace: str,
        state: str,
        message: Optional[str] = None,
    ) -> None:
        sets = ["state=?"]
        params: List[Any] = [state]
        if message is not None:
            sets.append("message=?")
            params.append(message)
        if state == B_APPLIED:
            sets.append("applied_at=?")
            params.append(_now())
        if state in (B_SUCCEEDED, B_PARTIAL, B_FAILED, B_TIMEDOUT, B_ROLLED_BACK, B_DELETED):
            sets.append("finished_at=?")
            params.append(_now())
        params += [name, namespace]
        self.conn.execute(
            "UPDATE batches SET {} WHERE name=? AND namespace=?".format(", ".join(sets)), params
        )
        self.conn.commit()

    def get_batch(self, name: str, namespace: str) -> Optional[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM batches WHERE name=? AND namespace=?", (name, namespace)
        ).fetchone()

    def query_batches(
        self,
        states: Optional[Sequence[str]] = None,
        stage: Optional[str] = None,
        run_id: Optional[str] = None,
        wave: Optional[int] = None,
    ) -> List[sqlite3.Row]:
        sql = "SELECT * FROM batches WHERE 1=1"
        params: List[Any] = []
        if states:
            sql += " AND state IN ({})".format(",".join("?" * len(states)))
            params += list(states)
        if stage:
            sql += " AND stage=?"
            params.append(stage)
        if run_id:
            sql += " AND run_id=?"
            params.append(run_id)
        if wave is not None:
            sql += " AND wave=?"
            params.append(wave)
        sql += " ORDER BY wave, namespace, name"
        return list(self.conn.execute(sql, params).fetchall())

    # ------------------------------------------------------ discovered
    def upsert_discovered(self, vms: Sequence[Any], *, fetched: Optional[Dict[str, bool]] = None) -> Dict[str, Any]:
        """Merge a vCenter discovery pass, preserving any existing selection.

        A moref survives a rename and a move between folders, so those VMs are
        updated in place; "renamed" and "moved" list them so the pass can say so.
        A move is only reported when both placements are known (a pass without
        placement, or a failed folder read, leaves the folder empty).

        A queued VM that changed since its facts were recorded is "drifted"; one
        that had passed precheck goes back to pending ("precheck_cleared").

        `fetched` says which phases this pass actually read -- "tools", "placement",
        "tags", "storage" (default, when omitted: every phase ran, the historical
        full-discovery behaviour). A phase this pass skipped leaves `DiscoveredVm` at
        its dataclass default ("", [], {}), and that default must never overwrite a
        real value a previous pass recorded. The actual damage a blank value would do
        is not a false "Tools/folder changed" (`_provenance_from_discovery` only flags
        a change when *both* the old and new values are non-empty, so a blank new
        value is never flagged) -- it is **losing the drift baseline silently**:
        `_provenance_from_discovery` copies `discovered.tools_status`/`folder` onto
        `vms.src_tools`/`src_folder` right after this runs, so a blanked value becomes
        the new baseline, and a later *real* Tools or folder change then goes
        undetected against that blank. `src_folder` is also what `run --folder` /
        `select --folder` filter on (`query_vms`), so a blanked one silently drops the
        VM out of every folder-scoped command too. Storage facts
        (`facts["storage_compliance"/"storage_policies"]`) are handled explicitly
        below rather than by a blanket facts-dict merge: a merge would let any future
        `_facts()` key that is sometimes left out (rather than emitted empty/False)
        stick around after its condition clears, so a full pass still replaces
        `facts` wholesale and only the two storage keys are copied back from the old
        value when "storage" was not fetched.
        """
        fetched = fetched or {}
        want_tools = fetched.get("tools", True)
        want_storage = fetched.get("storage", True)
        want_placement = fetched.get("placement", True)
        want_tags = fetched.get("tags", True)
        summary: Dict[str, Any] = {"added": 0, "updated": 0, "renamed": [], "moved": [],
                                   "drifted": 0, "precheck_cleared": 0}
        cleared: List[Tuple[str, str]] = []
        for vm in vms:
            d = vm.to_dict() if hasattr(vm, "to_dict") else dict(vm)
            nics = d.get("nics", [])
            networks = ",".join(
                n.get("network_name") or n.get("network_id") or "" for n in nics)
            existing = self.conn.execute(
                "SELECT moref, name, folder, datacenter, cluster, tools_status, tags_json,"
                " facts_json, ip FROM discovered WHERE moref=?",
                (d["moref"],)).fetchone()
            if existing and not want_tools:
                tools_status, ip = existing["tools_status"], existing["ip"]
            else:
                tools_status, ip = d.get("tools_status", ""), d.get("ip") or ""
            if existing and not want_placement:
                folder, datacenter, cluster = existing["folder"], existing["datacenter"], existing["cluster"]
            else:
                folder, datacenter, cluster = d.get("folder", ""), d.get("datacenter", ""), d.get("cluster", "")
            tags_json = (existing["tags_json"] if existing and not want_tags
                        else json.dumps(d.get("tags") or []))
            # A full replace, not a merge: an un-fetched key must disappear if _facts()
            # ever stops reporting it (never silently stick from an older pass). The
            # two storage keys are the one deliberate exception, copied back by name.
            new_facts = dict(d.get("facts") or {})
            if existing and not want_storage:
                old_facts = json.loads(existing["facts_json"] or "{}") if existing["facts_json"] else {}
                for key in ("storage_compliance", "storage_policies"):
                    if key in old_facts and key not in new_facts:
                        new_facts[key] = old_facts[key]
            extra = (tags_json, json.dumps(new_facts), ip)
            d["folder"], d["datacenter"], d["cluster"], d["tools_status"] = folder, datacenter, cluster, tools_status
            renamed_from = None
            if existing:
                new_name = d.get("name", "")
                if existing["name"] and new_name and existing["name"] != new_name:
                    renamed_from = existing["name"]
                    summary["renamed"].append({"moref": d["moref"], "from": existing["name"], "to": new_name})
                old_place = "/".join(x for x in (existing["datacenter"], existing["folder"]) if x)
                new_place = "/".join(x for x in (d.get("datacenter", ""), d.get("folder", "")) if x)
                if existing["folder"] and d.get("folder") and old_place != new_place:
                    summary["moved"].append({"moref": d["moref"], "name": new_name or existing["name"],
                                             "from": old_place, "to": new_place})
                self.conn.execute(
                    "UPDATE discovered SET name=?, power_state=?, cpu_count=?, memory_mb=?,"
                    " folder=?, datacenter=?, cluster=?, host=?, guest_os=?, tools_status=?,"
                    " nics_json=?, networks=?, discovered_at=?, tags_json=?, facts_json=?, ip=?"
                    " WHERE moref=?",
                    (d.get("name", ""), d.get("power_state", ""), d.get("cpu_count", 0),
                     d.get("memory_mb", 0), d.get("folder", ""), d.get("datacenter", ""),
                     d.get("cluster", ""), d.get("host", ""), d.get("guest_os", ""),
                     d.get("tools_status", ""), json.dumps(nics), networks, _now()) + extra
                    + (d["moref"],),
                )
                summary["updated"] += 1
            else:
                self.conn.execute(
                    "INSERT INTO discovered(moref, name, power_state, cpu_count, memory_mb,"
                    " folder, datacenter, cluster, host, guest_os, tools_status, nics_json,"
                    " networks, discovered_at, tags_json, facts_json, ip)"
                    " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (d["moref"], d.get("name", ""), d.get("power_state", ""),
                     d.get("cpu_count", 0), d.get("memory_mb", 0), d.get("folder", ""),
                     d.get("datacenter", ""), d.get("cluster", ""), d.get("host", ""),
                     d.get("guest_os", ""), d.get("tools_status", ""), json.dumps(nics),
                     networks, _now()) + extra,
                )
                summary["added"] += 1
            # A VM not yet handed to the importer takes the newest facts (a guest
            # can change IP between discovery passes); once it has moved, its
            # record keeps the facts from when it moved.
            vm_row = self.conn.execute(
                "SELECT state, vm_name FROM vms WHERE moref=?", (d["moref"],)).fetchone()
            if vm_row is not None and vm_row["state"] in PROVENANCE_REFRESH_STATES:
                changes = self._provenance_from_discovery(d["moref"])
                # Renamed in vCenter: the queue follows, unless it carries a name of
                # its own (an inventory file may name VMs differently). The importer
                # targets the moref, and operation names carry a per-batch digest.
                if renamed_from is not None and vm_row["vm_name"] == renamed_from:
                    self.conn.execute("UPDATE vms SET vm_name=? WHERE moref=?", (d["name"], d["moref"]))
                if renamed_from is not None:
                    changes.insert(0, "renamed {} -> {}".format(renamed_from, d["name"]))
                if changes:
                    summary["drifted"] += 1
                    self.log_event("changed in vCenter since it was queued: " + "; ".join(changes),
                                   "warn", moref=d["moref"])
                    if vm_row["state"] == S_PRECHECK_PASSED:
                        cleared.append((d["moref"], "; ".join(changes)))
        self.conn.commit()
        # A precheck vouches for the VM as it was. One that has since been renamed,
        # moved, powered off or lost Tools gets checked again before it may import
        # (a golden image was imported on a three-day-old pass, 2026-10-01).
        for moref, why in cleared:
            self.set_vm_state(moref, S_PENDING, stage="discover", precheck_batch="",
                              message="precheck cleared: {} since it passed".format(why))
            summary["precheck_cleared"] += 1
        return summary

    def merge_discovered_facts(self, moref: str, patch: Dict[str, Any]) -> bool:
        """Merge keys into one VM's stored discovery facts without a full
        re-discovery pass -- used to record a live storage-policy recheck
        made right before import (see engine.py), so the next plan's own
        cached-facts gate (`eligible()`) sees the same answer this VM was
        actually held back or let through on."""
        row = self.conn.execute(
            "SELECT facts_json FROM discovered WHERE moref=?", (moref,)).fetchone()
        if row is None:
            return False
        facts = json.loads(row["facts_json"] or "{}") or {}
        facts.update(patch)
        self.conn.execute("UPDATE discovered SET facts_json=? WHERE moref=?",
                          (json.dumps(facts), moref))
        self.conn.commit()
        return True

    def remove_discovered(self, morefs: Sequence[str]) -> int:
        """Drop VMs from the inventory cache (and so from any selection)."""
        n = 0
        for moref in morefs:
            n += self.conn.execute("DELETE FROM discovered WHERE moref=?", (moref,)).rowcount
        self.conn.commit()
        return n

    def query_discovered(
        self,
        selected: Optional[bool] = None,
        morefs: Optional[Sequence[str]] = None,
        limit: Optional[int] = None,
        order: str = "name COLLATE NOCASE",
    ) -> List[sqlite3.Row]:
        sql = "SELECT * FROM discovered WHERE 1=1"
        params: List[Any] = []
        if selected is not None:
            sql += " AND selected=?"
            params.append(1 if selected else 0)
        if morefs:
            sql += " AND moref IN ({})".format(",".join("?" * len(morefs)))
            params += list(morefs)
        sql += " ORDER BY " + order
        if limit:
            sql += " LIMIT {}".format(int(limit))
        return list(self.conn.execute(sql, params).fetchall())

    def set_selected(
        self,
        morefs: Sequence[str],
        selected: bool,
        namespace: Optional[str] = None,
        wave: Optional[int] = None,
    ) -> int:
        count = 0
        for moref in morefs:
            sets = ["selected=?"]
            params: List[Any] = [1 if selected else 0]
            if namespace is not None:
                sets.append("namespace=?")
                params.append(namespace)
            if wave is not None:
                sets.append("wave=?")
                params.append(wave)
            params.append(moref)
            cur = self.conn.execute(
                "UPDATE discovered SET {} WHERE moref=?".format(", ".join(sets)), params)
            count += cur.rowcount
        self.conn.commit()
        return count

    def clear_selection(self) -> int:
        cur = self.conn.execute("UPDATE discovered SET selected=0 WHERE selected=1")
        self.conn.commit()
        return cur.rowcount

    def discovered_counts(self) -> Dict[str, int]:
        row = self.conn.execute(
            "SELECT COUNT(*) AS total, COALESCE(SUM(selected), 0) AS selected FROM discovered"
        ).fetchone()
        return {"total": row["total"], "selected": row["selected"]}

    def discovered_facets(self) -> Dict[str, List[str]]:
        """Distinct clusters, folders and networks, for filtering and the picker."""
        out: Dict[str, List[str]] = {}
        for field_name in ("datacenter", "cluster", "folder", "power_state"):
            rows = self.conn.execute(
                "SELECT DISTINCT {0} AS v FROM discovered WHERE {0} != '' ORDER BY v"
                .format(field_name)).fetchall()
            out[field_name] = [r["v"] for r in rows]
        nets = set()
        for row in self.conn.execute("SELECT networks FROM discovered").fetchall():
            for name in (row["networks"] or "").split(","):
                if name:
                    nets.add(name)
        out["network"] = sorted(nets)
        return out

    def discovered_folders_tags(self) -> Tuple[int, Set[str], Set[str]]:
        """Discovered VM count, the distinct folders holding them and every tag they carry."""
        folders: Set[str] = set()
        tags: Set[str] = set()
        total = 0
        for row in self.conn.execute("SELECT folder, tags_json FROM discovered").fetchall():
            total += 1
            folders.add(row["folder"] or "")
            try:
                tags.update(str(t) for t in json.loads(row["tags_json"] or "[]") or [])
            except (TypeError, ValueError):
                pass
        return total, folders, tags

    def folder_tree(self) -> List[Dict[str, Any]]:
        """Distinct folder paths with direct and subtree VM counts, sorted for display."""
        direct: Dict[Tuple[str, str], int] = {}
        selected: Dict[Tuple[str, str], int] = {}
        for row in self.conn.execute(
                "SELECT datacenter, folder, selected FROM discovered").fetchall():
            key = (row["datacenter"] or "", row["folder"] or "")
            direct[key] = direct.get(key, 0) + 1
            if row["selected"]:
                selected[key] = selected.get(key, 0) + 1
        # Make sure every ancestor appears even if it holds no VMs directly.
        keys = set(direct)
        for dc, path in list(direct):
            parts = path.split("/") if path else []
            for i in range(len(parts)):
                keys.add((dc, "/".join(parts[:i])))
        out: List[Dict[str, Any]] = []
        for dc, path in sorted(keys, key=lambda k: (k[0], k[1].lower())):
            prefix = path + "/" if path else ""
            subtree = sum(n for (d, p), n in direct.items()
                          if d == dc and (p == path or p.startswith(prefix)))
            sub_sel = sum(n for (d, p), n in selected.items()
                          if d == dc and (p == path or p.startswith(prefix)))
            out.append({
                "datacenter": dc, "path": path, "depth": path.count("/") + (1 if path else 0),
                "direct": direct.get((dc, path), 0), "subtree": subtree, "selected": sub_sel,
            })
        return out

    # ---------------------------------------------------------- events
    # ------------------------------------------------------------ migrations (cross-vCenter)
    def upsert_migration(self, src_vc: str, src_moref: str, vm_name: str, instance_uuid: str,
                         src_folder: str = "") -> Tuple[Dict[str, Any], bool]:
        """The migration record for a source VM, created as mig_pending when new. An existing
        record keeps its state; its name/folder/uuid refresh only while it is still on the source
        and not in flight. Returns (record, created)."""
        row = self.conn.execute("SELECT * FROM migrations WHERE src_vc=? AND src_moref=?",
                                (src_vc, src_moref)).fetchone()
        now = _now()
        if row is None:
            cur = self.conn.execute(
                "INSERT INTO migrations(src_vc, src_moref, instance_uuid, vm_name, src_folder, state, created_at, "
                "updated_at) VALUES(?,?,?,?,?,?,?,?)",
                (src_vc, src_moref, instance_uuid or "", vm_name, src_folder, M_PENDING, now, now))
            mig_id = cur.lastrowid
            self._record_mig_transition(dict(self.get_migration(mig_id), state=None), M_PENDING, now,
                                        message="planned")
            self.conn.commit()
            return self.get_migration(mig_id), True
        if row["state"] in MIG_PLACEABLE_STATES:
            self.conn.execute("UPDATE migrations SET vm_name=?, src_folder=?, instance_uuid=?, updated_at=? WHERE id=?",
                              (vm_name, src_folder, instance_uuid or row["instance_uuid"], now, row["id"]))
            self.conn.commit()
        return self.get_migration(row["id"]), False

    def set_mig_stage(self, mig_id: int, placement: Dict[str, Any], wave: int, namespace: str) -> bool:
        """Staging: where it lands, which wave it moves in, which namespace it imports into. Only while it is
        still on the source; False (and nothing changed) otherwise. An event, not a transition."""
        rec = self.get_migration(mig_id)
        if rec is None or rec["state"] not in MIG_PLACEABLE_STATES:
            return False
        self.conn.execute("UPDATE migrations SET placement_json=?, wave=?, namespace=?, updated_at=? WHERE id=?",
                          (json.dumps(placement, sort_keys=True), int(wave), namespace, _now(), mig_id))
        self.conn.commit()
        return True

    def set_mig_wave(self, ids: Sequence[int], wave: int) -> Tuple[int, List[str]]:
        moved, refused = 0, []
        for rec in self.query_migrations(ids=list(ids)):
            if rec["state"] not in MIG_PLACEABLE_STATES:
                refused.append("{} is {}".format(rec["vm_name"], rec["state"]))
                continue
            self.conn.execute("UPDATE migrations SET wave=? WHERE id=?", (int(wave), rec["id"]))
            moved += 1
        self.conn.commit()
        if moved:
            self.log_event("{} legacy VM(s) moved to wave {}".format(moved, wave))
        return moved, refused

    def mark_handed_off(self, mig_id: int, target_moref: str) -> None:
        self.conn.execute("UPDATE migrations SET handed_off_at=?, target_moref=? WHERE id=?",
                          (_now(), target_moref, mig_id))
        self.conn.commit()

    # legacy inventory (Discover / Select)
    def upsert_xvc_discovered(self, src_vc: str, rows: Sequence[Dict[str, Any]]) -> Dict[str, int]:
        """Replace the legacy inventory with a fresh read, keeping each VM's selection."""
        keep = {r["moref"] for r in self.conn.execute(
            "SELECT moref FROM xvc_discovered WHERE src_vc=? AND selected=1", (src_vc,))}
        now = _now()
        with self.conn:
            self.conn.execute("DELETE FROM xvc_discovered")      # one legacy vCenter per workspace
            for r in rows:
                self.conn.execute(
                    "INSERT INTO xvc_discovered(src_vc, moref, name, folder, cluster, power_state, cpu_count, memory_mb, "
                    "tools_status, networks, disks_gb, instance_uuid, selected, discovered_at) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (src_vc, r["moref"], r.get("name", ""), r.get("folder", ""), r.get("cluster", ""),
                     r.get("power_state", ""), int(r.get("cpu") or 0), int(r.get("memory_mb") or 0),
                     r.get("tools", ""), ",".join(r.get("networks") or []), float(r.get("disks_gb") or 0),
                     r.get("instance_uuid", ""), 1 if r["moref"] in keep else 0, now))
        return {"vms": len(rows), "selected": len(keep & {r["moref"] for r in rows})}

    def query_xvc_discovered(self, src_vc: Optional[str] = None, selected: Optional[bool] = None) -> List[Dict[str, Any]]:
        sql, params, where = "SELECT * FROM xvc_discovered", [], []   # type: ignore[var-annotated]
        if src_vc:
            where.append("src_vc=?")
            params.append(src_vc)
        if selected is not None:
            where.append("selected=?")
            params.append(1 if selected else 0)
        if where:
            sql += " WHERE " + " AND ".join(where)
        out = []
        for r in self.conn.execute(sql + " ORDER BY name COLLATE NOCASE", params).fetchall():
            d = dict(r)
            d["networks"] = [n for n in (d.get("networks") or "").split(",") if n]
            out.append(d)
        return out

    def set_xvc_selected(self, src_vc: str, morefs: Sequence[str], selected: bool) -> int:
        cur = self.conn.executemany("UPDATE xvc_discovered SET selected=? WHERE src_vc=? AND moref=?",
                                    [(1 if selected else 0, src_vc, m) for m in morefs])
        self.conn.commit()
        return cur.rowcount if cur.rowcount is not None else 0

    def get_migration(self, mig_id: int) -> Optional[Dict[str, Any]]:
        row = self.conn.execute("SELECT * FROM migrations WHERE id=?", (mig_id,)).fetchone()
        return _mig_row(row) if row else None

    def query_migrations(self, states: Optional[Sequence[str]] = None,
                         ids: Optional[Sequence[int]] = None) -> List[Dict[str, Any]]:
        sql, params = "SELECT * FROM migrations", []   # type: ignore[var-annotated]
        where = []
        if states:
            where.append("state IN ({})".format(",".join("?" * len(states))))
            params.extend(states)
        if ids is not None:
            if not ids:
                return []
            where.append("id IN ({})".format(",".join("?" * len(ids))))
            params.extend(int(i) for i in ids)
        if where:
            sql += " WHERE " + " AND ".join(where)
        return [_mig_row(r) for r in self.conn.execute(sql + " ORDER BY id", params).fetchall()]

    def migration_counts(self) -> Dict[str, int]:
        return {r["state"]: r["n"] for r in
                self.conn.execute("SELECT state, COUNT(*) AS n FROM migrations GROUP BY state").fetchall()}

    def set_mig_placement(self, mig_id: int, placement: Dict[str, Any]) -> None:
        """Where a VM is to land. An event, not a transition; refused once the VM has left
        (or is leaving) the source."""
        rec = self.get_migration(mig_id)
        if rec is None:
            raise MigrationLocked("no migration record {}".format(mig_id))
        if rec["state"] not in MIG_PLACEABLE_STATES:
            raise MigrationLocked("{} is {}: its placement can no longer change".format(rec["vm_name"], rec["state"]))
        self.conn.execute("UPDATE migrations SET placement_json=?, updated_at=? WHERE id=?",
                          (json.dumps(placement, sort_keys=True), _now(), mig_id))
        self.conn.commit()
        self.log_event("{}: placement set to {}".format(rec["vm_name"], ", ".join(
            "{}={}".format(k, v) for k, v in sorted(placement.items()) if v)), moref=rec["src_moref"])

    def set_mig_state(self, mig_id: int, state: str, *, message: Optional[str] = None,
                      task_moref: Optional[str] = None, target_vc: Optional[str] = None,
                      target_moref: Optional[str] = None, plan: Optional[Dict[str, Any]] = None,
                      post_check: Optional[Dict[str, Any]] = None, progress: Optional[int] = None,
                      bump_attempts: bool = False) -> Dict[str, Any]:
        """The single writer of a migration's state: the row, a mig_transitions row and a ledger
        line ("track": "migrate") for every change of state. Never bypass it."""
        if state not in MIG_STATES:
            raise ValueError("unknown migration state {}".format(state))
        before = self.get_migration(mig_id)
        if before is None:
            raise MigrationLocked("no migration record {}".format(mig_id))
        now = _now()
        sets, params = ["state=?", "updated_at=?"], [state, now]   # type: ignore[list-item]
        for col, val in (("message", message), ("task_moref", task_moref), ("target_vc", target_vc),
                         ("target_moref", target_moref), ("progress", progress)):
            if val is not None:
                sets.append("{}=?".format(col))
                params.append(val)
        if plan is not None:
            sets.append("plan_json=?")
            params.append(json.dumps(plan, sort_keys=True))
        if post_check is not None:
            sets.append("post_check_json=?")
            params.append(json.dumps(post_check, sort_keys=True))
        if bump_attempts:
            sets.append("attempts=attempts+1")
        if state == M_MIGRATING and before["state"] != M_MIGRATING:
            sets.append("submitted_at=?")
            params.append(now)
        if state in MIG_ON_TARGET_STATES and not before.get("landed_at"):
            sets.append("landed_at=?")
            params.append(now)
        params.append(mig_id)
        self.conn.execute("UPDATE migrations SET {} WHERE id=?".format(", ".join(sets)), params)
        if before["state"] != state:
            after = self.get_migration(mig_id) or before
            self._record_mig_transition(before, state, now, message=message, task=after["task_moref"],
                                        target_moref=after["target_moref"], attempt=after["attempts"])
        self.conn.commit()
        return self.get_migration(mig_id) or before

    def _record_mig_transition(self, before: Dict[str, Any], to_state: str, ts: str, *,
                               message: Optional[str] = None, task: Optional[str] = None,
                               target_moref: Optional[str] = None, attempt: Optional[int] = None) -> None:
        entry = {"ts": ts, "mig_id": before["id"], "src_vc": before["src_vc"], "src_moref": before["src_moref"],
                 "vm_name": before["vm_name"], "from_state": before.get("state"), "to_state": to_state,
                 "task": task or None, "target_moref": target_moref or None, "message": message,
                 "attempt": attempt if attempt is not None else before.get("attempts", 0), "actor": self.actor}
        self.conn.execute(
            "INSERT INTO mig_transitions(ts, mig_id, src_vc, src_moref, vm_name, from_state, to_state, task, "
            "target_moref, message, attempt, actor) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (ts, entry["mig_id"], entry["src_vc"], entry["src_moref"], entry["vm_name"], entry["from_state"],
             to_state, entry["task"], entry["target_moref"], message, entry["attempt"], self.actor))
        self._append_ledger(dict(entry, track="migrate", moref=before["src_moref"], vcenter=before["src_vc"]))

    def mig_history(self, mig_id: int) -> List[Dict[str, Any]]:
        return [dict(r) for r in self.conn.execute(
            "SELECT * FROM mig_transitions WHERE mig_id=? ORDER BY id", (mig_id,)).fetchall()]

    def log_event(
        self,
        message: str,
        level: str = "info",
        moref: Optional[str] = None,
        batch: Optional[str] = None,
        actor: Optional[str] = None,
    ) -> None:
        self.conn.execute(
            "INSERT INTO events(ts, level, moref, batch, message, actor) VALUES(?,?,?,?,?,?)",
            (_now(), level, moref, batch, message, actor or self.actor),
        )
        self.conn.commit()

    def recent_events(self, limit: int = 50, level: Optional[str] = None,
                      moref: Optional[str] = None,
                      batch: Optional[str] = None,
                      since: Optional[str] = None,
                      until: Optional[str] = None) -> List[sqlite3.Row]:
        sql = "SELECT * FROM events WHERE 1=1"
        params: List[Any] = []
        if since:
            sql += " AND ts >= ?"
            params.append(since)
        if until:
            sql += " AND ts <= ?"
            params.append(until)
        if level:
            sql += " AND level=?"
            params.append(level)
        if moref:
            sql += " AND moref=?"
            params.append(moref)
        if batch:
            sql += " AND batch=?"
            params.append(batch)
        sql += " ORDER BY id DESC LIMIT ?"
        params.append(limit)
        return list(self.conn.execute(sql, params).fetchall())
