"""The web console's JSON API.

Handlers are thin: they parse a request, call the same engine / store /
service functions the CLI calls, and return plain data. Anything that touches
vCenter or the cluster runs as a background job (see jobs.py); anything that
only reads or edits the local state store runs inline.
"""

from __future__ import annotations

import contextlib
import copy
import json
import os
import pkgutil
import re
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .. import __version__
from .. import access
from .. import eligibility
from .. import estimate as est
from .. import legal
from .. import notify as notify_mod
from .. import readiness
from .. import report
from .. import schedule as sch
from .. import service
from .. import settings as settings_mod
from .. import state as st
from ..config import Config, ConfigError
from ..discovery import (
    FOLDER_MAP_COLUMNS,
    NETWORK_MAP_COLUMNS,
    TAG_MAP_COLUMNS,
    SelectionError,
    app_of,
    folder_map_from_rows,
    network_map_from_rows,
    read_folder_map_rows,
    read_network_map_rows,
    read_tag_map_rows,
    row_tags,
    stage,
    tag_map_from_rows,
    write_map_rows,
)
from ..engine import STAGE_IMPORT, STAGE_PRECHECK, Engine
from ..kube import Kubectl
from ..vcenter import (ENV_PASSWORD, ENV_SERVER, ENV_USER, VCenterClient, VCenterError,
                       storage_compliance_checker, storage_policy_checker)
from .jobs import FAILED, STOPPED, WARNING, Job, JobManager


# The guides the console shows under Help. Bundled into the .pyz/.exe as package
# data (tools/build.py); read from the source tree when running from a checkout.
DOCS = {"lab": ("LAB-GUIDE.md", "Lab guide"), "readme": ("README.md", "README"),
        "disclaimer": ("DISCLAIMER.md", "Terms of use"), "license": ("LICENSE", "Licence (Apache 2.0)"),
        "notice": ("NOTICE", "Notice"), "thirdparty": ("THIRD-PARTY-NOTICES.md", "Third-party notices")}


def doc_text(name: str) -> Optional[str]:
    fname = DOCS[name][0]
    data = None
    try:
        data = pkgutil.get_data("vcfaimport.web", "docs/" + fname)
    except (OSError, ValueError):
        data = None
    if data is None:
        src = Path(__file__).resolve().parents[2] / fname
        if src.is_file():
            data = src.read_bytes()
    return data.decode("utf-8", "replace") if data is not None else None


# The user a request thread is serving; set by the HTTP layer for each request.
CTX = threading.local()
OWNER = {"name": "owner", "role": "admin"}


def current_user() -> Dict[str, Any]:
    return getattr(CTX, "user", None) or OWNER


class ApiError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


def _row(r) -> Dict[str, Any]:
    return dict(r) if r is not None else None


def _list(value, cast=str) -> Optional[List[Any]]:
    """Accept a list, a comma-separated string, or nothing."""
    if value is None or value == "" or value == []:
        return None
    if isinstance(value, str):
        value = [v for v in value.split(",") if v.strip()]
    try:
        return [cast(v) for v in value]
    except (TypeError, ValueError):
        raise ApiError(400, "expected a list of {} values, got {!r}".format(cast.__name__, value))


def _code_mtime() -> float:
    """Newest modification time of this package's Python files when it runs from a source tree; 0 inside a .pyz
    or a frozen build (nothing there can change under a running console)."""
    root = Path(__file__).resolve().parent.parent
    if not root.is_dir():
        return 0.0
    try:
        return max((p.stat().st_mtime for p in root.rglob("*.py")), default=0.0)
    except OSError:
        return 0.0


def _str_list(value) -> List[str]:
    """A list of non-empty strings from a JSON body field; anything else is a 400."""
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(x, str) for x in value):
        raise ApiError(400, "expected a list of strings")
    return [x for x in (v.strip() for v in value) if x]


def _int(value, default: Optional[int] = None, minimum: Optional[int] = None) -> Optional[int]:
    if value is None or value == "":
        return default
    try:
        out = int(value)
    except (TypeError, ValueError):
        raise ApiError(400, "expected a number, got {!r}".format(value))
    if minimum is not None and out < minimum:
        raise ApiError(400, "{} is below the minimum of {}".format(out, minimum))
    return out


def _stage(value) -> str:
    if value not in (STAGE_PRECHECK, STAGE_IMPORT):
        raise ApiError(400, "stage must be 'precheck' or 'import'")
    return value


RESET_PHRASE = "RESET"


def _require_confirm(body: Dict[str, Any]) -> None:
    # The browser asks the human; this stops a stray script from skipping that.
    if body.get("confirm") is not True:
        raise ApiError(400, "this action changes the cluster; resend with \"confirm\": true")


class WebApp:
    def __init__(self, cfg: Config, *, config_path: Optional[str] = None,
                 folder_map: Optional[str] = None, network_map: Optional[str] = None,
                 verbose: bool = False, tag_map: Optional[str] = None):
        self.file_cfg = copy.deepcopy(cfg)       # the TOML baseline, before workspace settings
        self.cfg = cfg
        self.config_path = config_path
        base = Path(config_path).expanduser().resolve().parent if config_path else Path.cwd()
        self.folder_map_path = str(Path(folder_map).expanduser() if folder_map
                                   else base / "folder-map.csv")
        self.network_map_path = str(Path(network_map).expanduser() if network_map
                                    else base / "portgroup-map.csv")
        self.tag_map_path = str(Path(tag_map).expanduser() if tag_map else base / "tag-map.csv")
        from .. import xvc as _xvc
        self.pg_map_path = str(Path(self.folder_map_path).parent / _xvc.PG_MAP_NAME)   # beside the other maps
        self.landing_map_path = str(Path(self.folder_map_path).parent / _xvc.LANDING_MAP_NAME)
        # cross-vCenter credentials typed on the migrate page: memory only, gone when the console stops
        self._xvc_creds: Dict[str, Any] = {}
        self.verbose = verbose
        # One shared connection for request threads, serialised by a lock.
        # Jobs open their own (a connection is not shared across a long run).
        self._ws = service.Workspace(copy.deepcopy(cfg), check_same_thread=False, actor="console")
        self.store = self._ws.store
        self.lock = threading.RLock()
        self.cfg = self._effective_cfg()
        self.jobs = JobManager(Path(cfg.workdir).expanduser() / "jobs", on_finish=self._on_job_finish)
        # vCenter credentials kept in memory (never on disk) when the operator
        # ticks "remember for verification" on Discover; gone when the console stops.
        self._vc_creds: Optional[Dict[str, Any]] = None
        self._scheduler: Optional[threading.Thread] = None
        self._scheduler_stop = threading.Event()
        self._accepted: set = set()             # (console user, terms sha256) known to have accepted
        self.sessions = access.Sessions()       # password sign-ins; memory only
        # The page's files are read from disk on every load, the server's code only at start: after an update a
        # running console would serve new pages from old logic. Pulse says so, and the page asks for a restart.
        self._code_stamp = _code_mtime()

    def _effective_cfg(self) -> Config:
        """The TOML baseline with the workspace settings layered on."""
        cfg = copy.deepcopy(self.file_cfg)
        with self.lock:
            settings_mod.apply(cfg, self.store)
        return cfg

    def _actor(self) -> str:
        return current_user()["name"]

    def _start(self, kind: str, title: str, params: Dict[str, Any], fn, **kw) -> Job:
        return self.jobs.start(kind, title, params, fn, user=self._actor(), **kw)

    def close(self) -> None:
        self._scheduler_stop.set()
        self._vc_creds = None
        self._xvc_creds = {}
        self._ws.close()

    def _engine(self, cfg: Optional[Config] = None) -> Engine:
        """An engine over the shared store, for DB-only operations (planning, previews)."""
        c = cfg or self.cfg
        return Engine(c, self.store, Kubectl(c), lambda msg: None)

    def _lock_for(self, what: str) -> service.WorkspaceLock:
        return service.WorkspaceLock(self.cfg, "{} from the web console".format(what))

    def _job_workspace(self, job: Job, cfg: Optional[Config] = None,
                       dry_run: bool = False) -> service.Workspace:
        return service.Workspace(copy.deepcopy(cfg or self.cfg), dry_run=dry_run,
                                 verbose=self.verbose, log=job.log, actor=job.user)

    # ================================================================ info
    def info(self, q, body) -> Dict[str, Any]:
        from .. import secrets_store
        c = self.cfg
        with self.lock:
            vcenter_meta = self.store.get_meta("vcenter")
            hint = service.saved_credential_hint(self.store)
        saved_password = bool(hint and secrets_store.has_saved(*hint))
        return {
            "version": __version__,
            "config_path": self.config_path,
            "workdir": str(Path(c.workdir).expanduser().resolve()),
            "context": c.context,
            "api_version": c.api_version,
            "settings": {
                "commit_action": c.commit_action, "mode": c.mode,
                "batch_size": c.batch_size, "max_parallel_batches": c.max_parallel_batches,
                "max_parallel_batches_per_namespace": c.max_parallel_batches_per_namespace,
                "poll_interval_seconds": c.poll_interval_seconds,
                "batch_timeout_minutes": c.batch_timeout_minutes,
                "rollback_timeout_minutes": c.rollback_timeout_minutes,
                "require_precheck": c.require_precheck, "max_retries": c.max_retries,
                "failure_rate_abort": c.failure_rate_abort,
                "failure_rate_min_sample": c.failure_rate_min_sample,
                "max_vms_per_run": c.max_vms_per_run, "subnet_kind": c.subnet_kind,
                "subnet_api_group": c.subnet_api_group,
            },
            "vcenter": {
                "server": os.environ.get(ENV_SERVER) or vcenter_meta or (hint[0] if hint else ""),
                "user": os.environ.get(ENV_USER) or (hint[1] if hint else ""),
                "password_from_env": bool(os.environ.get(ENV_PASSWORD)),
            },
            "maps": {"folder": self.folder_map_path, "network": self.network_map_path, "tag": self.tag_map_path},
            "me": current_user(),
            "features": {"require_approval": list(c.require_approval), "app_category": c.app_category,
                         "app_together": c.app_together, "verify_after_import": c.verify_after_import,
                         "readiness_exclude_blocked": c.readiness_exclude_blocked,
                         "notify_channels": len(c.notify or []),
                         "vcenter_remembered": self._vc_creds is not None,
                         "saved_auth_available": secrets_store.available(),
                         # Scoped to this workspace's own vCenter (service.saved_credential_hint) --
                         # never says yes because some *other* workspace has one saved.
                         "vcenter_password_saved": saved_password},
            "states": report.STATE_ORDER,
            "state_labels": report.STATE_LABEL,
        }

    def pulse(self, q, body) -> Dict[str, Any]:
        """Cheap, polled every couple of seconds: badges, counters, the running job."""
        with self.lock:
            counts = self.store.counts()
            disc = self.store.discovered_counts()
            waves = len(self.store.waves())
            wave_names = {w: i["name"] for w, i in self.store.wave_info().items() if i["name"]}
            live = len(self.store.query_batches(
                states=[st.B_APPLIED, st.B_RUNNING, st.B_ROLLING_BACK]))
            pending = self.store.conn.execute(
                "SELECT COUNT(*) FROM approvals WHERE state=?", (access.PENDING,)).fetchone()[0]
            window = sch.next_open(self.store)
            mig = self.store.migration_counts()
            src = (self.store.get_meta("xvc_source") or {}).get("server")
            legacy_inv = self.store.conn.execute(
                "SELECT COUNT(*) AS n, COALESCE(SUM(selected), 0) AS sel FROM xvc_discovered WHERE src_vc=?",
                (src or "",)).fetchone()
        active = self.jobs.active
        latest = self.jobs.list()[:1]
        return {
            "counts": counts,
            "total": sum(counts.values()),
            "failed": sum(counts.get(s, 0) for s in service.FAILED_STATES),
            "in_flight": sum(counts.get(s, 0) for s in service.IN_FLIGHT_STATES),
            "awaiting_commit": counts.get(st.S_AWAITING_COMMIT, 0),
            "discovered": disc,
            "waves": waves,
            "wave_names": wave_names,
            "live_batches": live,
            "job": active.summary() if active else None,
            "latest_job": latest[0] if latest else None,
            "approvals_pending": pending,
            "next_window": window,
            "migrations": {"total": sum(mig.values()), "moving": mig.get(st.M_MIGRATING, 0),
                           "failed": mig.get(st.M_FAILED, 0) + mig.get(st.M_POST_FAILED, 0),
                           "landed": sum(mig.get(x, 0) for x in st.MIG_ON_TARGET_STATES),
                           "inventory": legacy_inv["n"], "selected": legacy_inv["sel"]},
            "me": current_user(),
            "code_changed": bool(self._code_stamp) and _code_mtime() > self._code_stamp,
        }

    def eligibility(self, q, body) -> Dict[str, Any]:
        """Which queued VMs are held back from their next step, grouped by cause, with the fix."""
        with self.lock:
            return service.eligibility_overview(self._engine())

    def overview(self, q, body) -> Dict[str, Any]:
        with self.lock:
            out = service.overview(self.store, self.cfg)
            out["apps"] = [{"app": a, "total": sum(c.values()), "counts": c}
                           for a, c in sorted(self.store.state_matrix("app").items()) if a]
            out["app_splits"] = service.app_splits(self.store)
            out["estimates"] = service.wave_estimates(self.store, self.cfg)
            out["next_window"] = sch.next_open(self.store)
            out["pending_approvals"] = len(access.list_approvals(self.store, state=access.PENDING))
            vc = {"ok": 0, "warn": 0, "fail": 0, "none": 0}
            for r in self.store.conn.execute(
                    "SELECT COALESCE(NULLIF(verify_state, ''), 'none') AS v, COUNT(*) AS n FROM vms WHERE state=?"
                    " GROUP BY 1", (st.S_COMMITTED,)):
                vc[r["v"]] = r["n"]
            out["verify"] = vc
            out["verify_ports"] = list(self.cfg.verify_ports)
        return out

    # =========================================================== discovery
    def discovered(self, q, body) -> Dict[str, Any]:
        with self.lock:
            rows = self.store.query_discovered()
            meta = {"vcenter": self.store.get_meta("vcenter"),
                    "discovered_at": self.store.get_meta("discovered_at")}
            queued = {r["moref"]: r["state"] for r in self.store.conn.execute(
                "SELECT moref, state FROM vms")}
        # Where each VM would go: its queued namespace, else the one set in Select, else what the saved maps
        # would assign (the same stage() the next step runs). None of the three means "no target yet".
        where: Dict[str, Tuple[str, str]] = {}
        try:
            folder_rows, network_rows = self._map_rows()
            staged = stage(rows, self.cfg, mapping=network_map_from_rows(network_rows),
                           folder_mapping=folder_map_from_rows(folder_rows),
                           tag_mapping=tag_map_from_rows(self._tag_rows()))
            where = {rec.moref: (rec.namespace, "maps") for rec in staged.records}
        except Exception:  # a bad map file is reported where the maps are edited, not here
            where = {}
        with self.lock:
            queued_ns = {r["moref"]: r["namespace"] for r in self.store.conn.execute(
                "SELECT moref, namespace FROM vms") if r["namespace"]}
            sp_snapshot = self.store.get_meta("vc_storage_policies") or {}
        out = []
        rctx = readiness.context(rows)
        for r in rows:
            nics = json.loads(r["nics_json"] or "[]")
            found = readiness.assess(r, rctx)
            if r["moref"] in queued_ns:
                ns, src = queued_ns[r["moref"]], "queue"
            elif (r["namespace"] or "").strip():
                ns, src = r["namespace"].strip(), "set in Select"
            else:
                ns, src = where.get(r["moref"], ("", ""))
            try:
                facts = json.loads(r["facts_json"] or "{}")
            except ValueError:
                facts = {}
            sb = service.storage_breakdown(facts, ns, sp_snapshot, src)
            out.append({
                "storage": sb, "storage_verdict": sb["verdict"],
                "tags": row_tags(r), "app": app_of(r, self.cfg), "ip": r["ip"],
                "readiness": readiness.grade(found), "findings": [f["title"] for f in found],
                "moref": r["moref"], "name": r["name"], "power_state": r["power_state"],
                "cpu_count": r["cpu_count"], "memory_mb": r["memory_mb"],
                "folder": r["folder"], "datacenter": r["datacenter"], "cluster": r["cluster"],
                "host": r["host"], "guest_os": r["guest_os"], "tools_status": r["tools_status"],
                "networks": r["networks"], "nic_count": len(nics),
                "selected": bool(r["selected"]), "namespace": r["namespace"],
                "wave": r["wave"] or None, "queue_state": queued.get(r["moref"]),
            })
        # The namespaces' storage policies, read from vCenter: the reference every VM above is measured against.
        names = sp_snapshot.get("names") or {}
        meta["storage_catalog"] = {
            "read": bool(sp_snapshot.get("namespaces")),
            "namespaces": [{"name": ns, "offers": [{"id": p, "name": names.get(p) or p,
                                                    "limit": ((sp_snapshot.get("limits") or {}).get(ns) or {}).get(p)}
                                                   for p in ids]}
                           for ns, ids in sorted((sp_snapshot.get("namespaces") or {}).items())]}
        return {"vms": out, "meta": meta}

    def folders(self, q, body) -> Dict[str, Any]:
        with self.lock:
            return {"tree": self.store.folder_tree()}

    def select(self, q, body) -> Dict[str, Any]:
        morefs = _list(body.get("morefs")) or []
        namespace = body.get("namespace")
        wave = body.get("wave")
        if wave is not None:
            wave = _int(wave, minimum=0)
        if namespace is not None:
            namespace = str(namespace).strip()
        with self.lock:
            if body.get("app") is not None:
                self.store.set_app(morefs, str(body["app"]))
            if "selected" in body:
                changed = self.store.set_selected(morefs, bool(body["selected"]),
                                                  namespace=namespace, wave=wave)
            else:
                changed = 0
                for r in self.store.query_discovered(morefs=morefs):
                    changed += self.store.set_selected([r["moref"]], bool(r["selected"]),
                                                       namespace=namespace, wave=wave)
            counts = self.store.discovered_counts()
        return {"changed": changed, "counts": counts}

    def select_clear(self, q, body) -> Dict[str, Any]:
        with self.lock:
            cleared = self.store.clear_selection()
            return {"changed": cleared, "counts": self.store.discovered_counts()}

    # ============================================================= mapping
    def _map_rows(self) -> Tuple[List[Dict[str, str]], List[Dict[str, str]]]:
        folder_rows = (read_folder_map_rows(self.folder_map_path)
                       if Path(self.folder_map_path).is_file() else [])
        network_rows = (read_network_map_rows(self.network_map_path)
                        if Path(self.network_map_path).is_file() else [])
        trim = lambda rows, cols: [{c: r.get(c, "") for c in cols} for r in rows]  # noqa: E731
        return trim(folder_rows, FOLDER_MAP_COLUMNS), trim(network_rows, NETWORK_MAP_COLUMNS)

    def _tag_rows(self) -> List[Dict[str, str]]:
        if not Path(self.tag_map_path).is_file():
            return []
        return [{c: r.get(c, "") for c in TAG_MAP_COLUMNS} for r in read_tag_map_rows(self.tag_map_path)]

    @staticmethod
    def _tag_coverage(selected, tag_mapping) -> List[Dict[str, Any]]:
        from ..discovery import match_tag_map
        counts: Dict[str, int] = {}
        for r in selected:
            for t in row_tags(r):
                counts[t] = counts.get(t, 0) + 1
        out = []
        for tag, n in sorted(counts.items(), key=lambda kv: kv[0].lower()):
            hit = match_tag_map([tag], tag_mapping)
            out.append({"tag": tag, "vms": n, "pattern": hit[0] if hit else None,
                        "namespace": hit[1].namespace if hit else None, "wave": hit[1].wave if hit else None})
        return out

    def maps_get(self, q, body) -> Dict[str, Any]:
        folder_rows, network_rows = self._map_rows()
        with self.lock:
            selected = self.store.query_discovered(selected=True)
        folder_mapping, tag_rows = folder_map_from_rows(folder_rows), self._tag_rows()
        tag_mapping = tag_map_from_rows(tag_rows)
        coverage = service.mapping_coverage(selected, folder_mapping, network_map_from_rows(network_rows))
        coverage["tags"] = self._tag_coverage(selected, tag_mapping)
        with self.lock:
            coverage["stale"] = service.stale_map_entries(self.store, folder_mapping, tag_mapping)
        return {
            "tag": {"path": self.tag_map_path, "exists": Path(self.tag_map_path).is_file(),
                    "columns": TAG_MAP_COLUMNS, "rows": tag_rows},
            "folder": {"path": self.folder_map_path, "exists": Path(self.folder_map_path).is_file(),
                       "columns": FOLDER_MAP_COLUMNS, "rows": folder_rows},
            "network": {"path": self.network_map_path,
                        "exists": Path(self.network_map_path).is_file(),
                        "columns": NETWORK_MAP_COLUMNS, "rows": network_rows},
            "coverage": coverage,
        }

    def _maps_changed(self, what: str) -> None:
        """A map the move checks read changed: their saved results no longer describe the VMs."""
        from .. import xvc
        with self.lock:
            xvc.clear_holds(self.store, why="{} changed".format(what))

    def _save_maps(self, body: Dict[str, Any]) -> None:
        if any(body.get(k) is not None for k in ("folder_rows", "network_rows", "tag_rows")):
            self._maps_changed("the maps")
        if body.get("folder_rows") is not None:
            rows = body["folder_rows"]
            folder_map_from_rows(rows)       # validates; raises SelectionError
            write_map_rows(self.folder_map_path, FOLDER_MAP_COLUMNS, rows)
        if body.get("network_rows") is not None:
            rows = body["network_rows"]
            network_map_from_rows(rows)
            write_map_rows(self.network_map_path, NETWORK_MAP_COLUMNS, rows)
        if body.get("tag_rows") is not None:
            rows = body["tag_rows"]
            tag_map_from_rows(rows)
            write_map_rows(self.tag_map_path, TAG_MAP_COLUMNS, rows)

    def maps_put(self, q, body) -> Dict[str, Any]:
        self._save_maps(body)
        return self.maps_get(q, {})

    def _stage_result(self, body: Dict[str, Any]):
        if body.get("folder_rows") is not None or body.get("network_rows") is not None:
            saved_f, saved_n = self._map_rows()
            folder_rows = body.get("folder_rows") if body.get("folder_rows") is not None else saved_f
            network_rows = (body.get("network_rows") if body.get("network_rows") is not None
                            else saved_n)
        else:
            folder_rows, network_rows = self._map_rows()
        folder_mapping = folder_map_from_rows(folder_rows)
        network_mapping = network_map_from_rows(network_rows)
        tag_mapping = tag_map_from_rows(body["tag_rows"] if body.get("tag_rows") is not None
                                        else self._tag_rows())
        default_ns = (body.get("default_namespace") or "").strip() or None
        default_wave = _int(body.get("default_wave"), default=1, minimum=1)
        wave_mode = str(body.get("wave_mode") or "auto")
        wave_no = _int(body.get("wave"), minimum=1)
        # On by default (the console's checkbox): the wave chosen here moves VMs already queued too.
        move_queued = body.get("move_queued") is not False
        with self.lock:
            selected = self.store.query_discovered(selected=True)
            result = stage(selected, self.cfg, mapping=network_mapping,
                           folder_mapping=folder_mapping, default_namespace=default_ns,
                           default_wave=default_wave, tag_mapping=tag_mapping)
            result.wave_choice = service.place_new_vms(self.store, self.cfg, selected, result.records,
                                                       wave_mode, wave_no, move_queued=move_queued,
                                                       mapped_waves=result.mapped_waves)
            stale = service.stale_map_entries(self.store, folder_mapping, tag_mapping)
        coverage = service.mapping_coverage(selected, folder_mapping, network_mapping)
        coverage["tags"] = self._tag_coverage(selected, tag_mapping)
        coverage["stale"] = stale
        return selected, result, coverage

    def _stage_legacy(self, body: Dict[str, Any], wave_choice: Dict[str, Any], dry_run: bool) -> Dict[str, Any]:
        """The legacy VMs selected to move, staged with the same folder map and wave choice as the rest."""
        from .. import xvc
        rows = body.get("landing_rows")
        landing = xvc.landing_from_rows(rows if rows is not None else xvc.read_landing_rows(self.landing_map_path))
        wave = wave_choice.get("wave") if wave_choice.get("mode") not in (None, "maps") else None
        folder_rows = body.get("folder_rows") if body.get("folder_rows") is not None else self._map_rows()[0]
        pg_rows = body.get("pg_rows")
        pg = xvc.pg_map_from_rows(pg_rows if pg_rows is not None else xvc.read_pg_map_rows(self.pg_map_path),
                                  where=self.pg_map_path)
        with self.lock:
            return xvc.stage_legacy(self.store, landing, folder_map_from_rows(folder_rows), wave=wave, dry_run=dry_run,
                                    pg_map=pg)

    def stage_preview(self, q, body) -> Dict[str, Any]:
        selected, result, coverage = self._stage_result(body)
        folder_of = {r["moref"]: r["folder"] for r in selected}
        with self.lock:
            queued = {r["moref"]: r["state"] for r in self.store.conn.execute(
                "SELECT moref, state FROM vms")}
        by_wave: Dict[int, int] = {}
        by_ns: Dict[str, int] = {}
        records = []
        # A queued VM staging will move shows where it lands, and where it comes from.
        moving = {m["moref"]: m["to"] for m in result.wave_choice.get("moves") or []}
        for rec in result.records:
            wave = moving.get(rec.moref, rec.wave)
            by_wave[wave] = by_wave.get(wave, 0) + 1
            by_ns[rec.namespace] = by_ns.get(rec.namespace, 0) + 1
            state = queued.get(rec.moref)
            records.append({
                "moref": rec.moref, "vm_name": rec.vm_name, "namespace": rec.namespace,
                "wave": wave, "wave_from": rec.wave if rec.moref in moving else None,
                "group": rec.group, "folder": folder_of.get(rec.moref, ""),
                "subnets": [n.subnet for n in rec.nics if n.subnet], "notes": rec.notes,
                "queue_state": state, "app": rec.app,
                "locked": state is not None and state not in (
                    st.S_PENDING, st.S_PRECHECK_FAILED, st.S_FAILED, st.S_SKIPPED),
            })
        return {
            "selected": len(selected),
            "records": records,
            "legacy": self._stage_legacy(body, result.wave_choice, dry_run=True),
            "problems": result.problems,
            "unmapped_folders": result.unmapped_folders,
            "unmapped_networks": result.unmapped_networks,
            "by_wave": sorted(by_wave.items()),
            "by_namespace": sorted(by_ns.items()),
            "coverage": coverage,
            "app_moves": result.app_moves,
            "ns_conflicts": result.ns_conflicts,
            "wave_choice": result.wave_choice,
            "wave_notes": service.wave_choice_lines(result.wave_choice),
        }

    def stage_commit(self, q, body) -> Dict[str, Any]:
        if body.get("save_maps"):
            self._save_maps(body)
        if body.get("save_maps") and body.get("landing_rows") is not None:
            from .. import xvc
            xvc.write_landing_map(self.landing_map_path, body["landing_rows"])
        selected, result, _coverage = self._stage_result(body)
        legacy = self._stage_legacy(body, result.wave_choice, dry_run=True)
        if not selected and not legacy["records"]:
            raise ApiError(400, "no VMs are selected")
        if selected and not result.records and not legacy["records"]:
            raise ApiError(400, "nothing could be staged: {}".format(
                "; ".join(result.problems[:3]) or "no records"))
        legacy = self._stage_legacy(body, result.wave_choice, dry_run=False)
        with self.lock:
            summary = self.store.sync_inventory(result.records) if result.records else \
                {"added": 0, "updated": 0, "unchanged": 0, "locked": 0, "conflicts": []}
            wc = result.wave_choice
            moved = service.apply_wave_moves(self.store, self.cfg, wc)
            self.store.log_event("staged {} VM(s) from the web console ({} added, {} updated); {}"
                                 .format(len(result.records), summary["added"], summary["updated"],
                                         "waves as the maps say" if wc["mode"] == "maps" else
                                         "new VMs into wave {}".format(wc["wave"])))
        summary["staged"] = len(result.records)
        summary["legacy_staged"] = legacy["staged"]
        summary["legacy_problems"] = legacy["problems"]
        summary["legacy"] = {"records": [{k: r.get(k) for k in ("vm_name", "wave", "namespace", "state", "locked", "problem",
                                                                 "warning")}
                                         | {"mode": (r.get("placement") or {}).get("mode") or "move"}
                                         for r in legacy["records"]]}
        summary["problems"] = result.problems
        summary["app_moves"] = result.app_moves
        summary["ns_conflicts"] = result.ns_conflicts
        summary["wave_choice"] = result.wave_choice
        summary["wave_moves"] = moved
        return summary

    # =============================================================== queue
    def vms(self, q, body) -> Dict[str, Any]:
        with self.lock:
            rows = self.store.query_vms()
            grades = {r["moref"]: readiness.grade(readiness.assess(r)) for r in self.store.query_discovered()}
        out = []
        for r in rows:
            d = service.vm_summary(r)
            d.update(app=r["app"], verify_state=r["verify_state"], verified_at=r["verified_at"],
                     readiness=grades.get(r["moref"], ""))
            out.append(d)
        return {"vms": out}

    def vm_detail(self, q, body, moref: str) -> Dict[str, Any]:
        with self.lock:
            row = self.store.get_vm(moref)
            if row is None:
                raise ApiError(404, "{} is not in the import queue".format(moref))
            transitions = [dict(t) for t in self.store.transitions(moref=moref)]
            events = [dict(e) for e in self.store.recent_events(limit=100, moref=moref)]
            batches = []
            for name in {row["precheck_batch"], row["batch_name"]} - {None, ""}:
                b = self.store.get_batch(name, row["namespace"])
                if b is not None:
                    batches.append(dict(b))
        vm = dict(row)
        vm["nics"] = json.loads(vm.pop("nics_json") or "[]")
        issue = service.classify_failure(row["message"] or "") if row["state"] in \
            service.FAILED_STATES else None
        with self.lock:
            disc = self.store.query_discovered(morefs=[moref])
            history = [dict(v) for v in self.store.conn.execute(
                "SELECT ts, verdict, checks_json, actor FROM verifications WHERE moref=? ORDER BY id DESC LIMIT 10",
                (moref,))]
        vm["readiness"] = readiness.assess(disc[0]) if disc else []
        vm["tags"] = row_tags(disc[0]) if disc else []
        vm["verify"] = json.loads(vm.get("verify_json") or "[]")
        for h in history:
            h["checks"] = json.loads(h.pop("checks_json") or "[]")
        vm["verify_history"] = history
        return {"vm": vm, "summary": service.vm_summary(row), "transitions": transitions,
                "events": events, "batches": batches, "issue": issue}

    def vms_wave(self, q, body) -> Dict[str, Any]:
        morefs = _list(body.get("morefs")) or []
        wave = _int(body.get("wave"), minimum=1)
        if wave is None:
            raise ApiError(400, "wave is required")
        with_app = body.get("with_app")
        with self.lock:
            return service.move_wave(self.store, self.cfg, morefs, wave,
                                     with_app=None if with_app is None else bool(with_app))

    def waves(self, q, body) -> Dict[str, Any]:
        with self.lock:
            return {"waves": service.wave_summaries(self.store)}

    def waves_info(self, q, body) -> Dict[str, Any]:
        wave = _int(body.get("wave"), minimum=1)
        if wave is None:
            raise ApiError(400, "wave is required")
        name, notes = body.get("name"), body.get("notes")
        if (name is not None and not isinstance(name, str)) or (notes is not None and not isinstance(notes, str)):
            raise ApiError(400, "name and notes must be text")
        with self.lock:
            try:
                return self.store.set_wave_info(wave, name=name, notes=notes)
            except ValueError as exc:
                raise ApiError(400, str(exc)) from None

    def waves_swap(self, q, body) -> Dict[str, Any]:
        a, b = _int(body.get("a"), minimum=1), _int(body.get("b"), minimum=1)
        if a is None or b is None:
            raise ApiError(400, "two waves are needed: a and b")
        with self.lock:
            ok, refused = self.store.swap_waves(a, b)
        if not ok:
            raise ApiError(409, "waves {} and {} cannot be swapped -- some of their VMs are "
                                "already in a batch: {}".format(a, b, "; ".join(refused)))
        return {"swapped": True}

    def vms_skip(self, q, body) -> Dict[str, Any]:
        with self.lock:
            changed, notes = service.skip_vms(self.store, _list(body.get("morefs")) or [],
                                              unskip=bool(body.get("unskip")))
        return {"changed": changed, "notes": notes}

    def vms_retry(self, q, body) -> Dict[str, Any]:
        with self.lock:
            moved = self._engine().requeue(
                morefs=_list(body.get("morefs")), wave=_int(body.get("wave")),
                force=bool(body.get("force")), folders=_list(body.get("folders")),
                folder_exact=bool(body.get("folder_exact")))
        return {"requeued": moved}

    # ============================================================= batches
    def batches(self, q, body) -> Dict[str, Any]:
        with self.lock:
            rows = self.store.query_batches()
            members = self.store.batch_member_counts()
        out = []
        for b in rows:
            d = dict(b)
            d["members"] = members.get((b["namespace"], b["name"]), {})
            out.append(d)
        out.sort(key=lambda d: d["created_at"] or "", reverse=True)
        return {"batches": out}

    def batch_detail(self, q, body, ns: str, name: str) -> Dict[str, Any]:
        with self.lock:
            b = self.store.get_batch(name, ns)
            if b is None:
                raise ApiError(404, "no batch {}/{} in the run state".format(ns, name))
            members = [service.vm_summary(v) for v in service.batch_members(self.store, b)]
            events = [dict(e) for e in self.store.recent_events(limit=100, batch=name)]
        manifest = None
        if b["manifest_path"]:
            p = Path(b["manifest_path"])
            if p.is_file() and p.stat().st_size < 2_000_000:
                manifest = p.read_text(encoding="utf-8", errors="replace")
        return {"batch": dict(b), "members": members, "events": events, "manifest": manifest}

    # ============================================================ previews
    def _exec_cfg(self, body: Dict[str, Any]) -> Config:
        cfg = copy.deepcopy(self.cfg)
        if body.get("batch_size"):
            cfg.batch_size = _int(body["batch_size"], minimum=1)
        if body.get("parallel"):
            cfg.max_parallel_batches = _int(body["parallel"], minimum=1)
        if body.get("no_precheck"):
            cfg.require_precheck = False
        cfg.validate()
        return cfg

    def execute_preview(self, q, body) -> Dict[str, Any]:
        stage_name = _stage(body.get("stage"))
        cfg = self._exec_cfg(body)
        waves = _list(body.get("waves"), int)
        folders = _list(body.get("folders"))
        morefs = _list(body.get("morefs"))
        include_failed = bool(body.get("include_failed"))
        limit = _int(body.get("limit"), default=0, minimum=0)
        with self.lock:
            engine = self._engine(cfg)
            rows = service.eligible_by_wave(engine, stage_name, waves, morefs=morefs,
                                            include_failed=include_failed, folders=folders,
                                            folder_exact=bool(body.get("folder_exact")))
            plan = []
            planned: List[str] = []
            holdbacks, held = service.holds(engine, stage_name, waves, morefs=morefs,
                                            include_failed=include_failed, folders=folders,
                                            folder_exact=bool(body.get("folder_exact")))
            for wave, count in rows:
                batches = engine.plan(stage_name, wave=wave, morefs=morefs, limit=limit,
                                      include_failed=include_failed, write_manifests=False,
                                      folders=folders, folder_exact=bool(body.get("folder_exact")))
                per_ns: Dict[str, int] = {}
                for b in batches:
                    per_ns[b.namespace] = per_ns.get(b.namespace, 0) + b.size
                    planned.extend(r.moref for r in b.records)
                eta = est.estimate(self.store, cfg, stage_name, per_ns)
                plan.append({"wave": wave, "vms": sum(b.size for b in batches),
                             "eligible": count, "batches": len(batches),
                             "namespaces": sorted({b.namespace for b in batches}),
                             "seconds": eta["seconds"], "basis": eta["basis"]})
            all_waves = self.store.waves()
            per_wave_all = {w: len(engine.eligible(stage_name, w, include_failed=include_failed))
                            for w in all_waves}
            who = service.run_members(self.store, planned)
            quota = service.quota_check(self.store, planned) if stage_name == "import" else []
        return {
            "stage": stage_name, "plan": plan, "quota": quota,
            "total": sum(p["vms"] for p in plan),
            "seconds": sum(p["seconds"] for p in plan),
            "holdbacks": holdbacks,
            "held": eligibility.group(held), "held_vms": len({h["moref"] for h in held}),
            "members": who["members"], "left_over": who["left_over"],
            "needs_approval": access.needs_approval(cfg, stage_name, body),
            "eligible_by_wave": per_wave_all,
            "settings": {"context": cfg.context, "batch_size": cfg.batch_size,
                         "max_parallel_batches": cfg.max_parallel_batches,
                         "max_parallel_batches_per_namespace": cfg.max_parallel_batches_per_namespace,
                         "commit_action": cfg.commit_action,
                         "require_precheck": cfg.require_precheck},
        }

    def rollback_preview(self, q, body) -> Dict[str, Any]:
        with self.lock:
            engine = self._engine()
            batches, notes = engine.rollback_targets(
                batch_names=_list(body.get("batches")), morefs=_list(body.get("morefs")),
                failed_only=bool(body.get("failed")), wave=_int(body.get("wave")),
                folders=_list(body.get("folders")), folder_exact=bool(body.get("folder_exact")))
            rows = service.rollback_preview(engine, batches)
        return {"batches": rows, "notes": notes,
                "revert": sum(r["revert"] for r in rows),
                "committed": sum(r["committed"] for r in rows)}

    def release_rollback_preview(self, q, body) -> Dict[str, Any]:
        with self.lock:
            engine = self._engine()
            return engine.release_rollback(
                batch_names=_list(body.get("batches")), morefs=_list(body.get("morefs")),
                confirm=False, target=(body.get("target") or "").strip() or None)

    def abandon_preview(self, q, body) -> Dict[str, Any]:
        with self.lock:
            engine = self._engine()
            batches, notes = engine.abandon_targets(
                batch_names=_list(body.get("batches")), morefs=_list(body.get("morefs")),
                folders=_list(body.get("folders")), folder_exact=bool(body.get("folder_exact")),
                stage=body.get("stage") or None)
            rows = service.abandon_preview(self.store, batches)
        return {"batches": rows, "notes": notes}

    def triage(self, q, body) -> Dict[str, Any]:
        with self.lock:
            return service.failure_groups(self.store, self.cfg)

    # ============================================================ activity
    def activity(self, q, body) -> Dict[str, Any]:
        """The Activity page in one call: what is happening now (and why it may be
        stuck), one merged timeline, and the jobs to pick a log from.

        scope: job (the picked job's time window), day (last 24 hours) or all."""
        jobs = self.jobs.list()
        active = self.jobs.active
        job_id = q.get("job") or ""
        picked = next((j for j in jobs if j["id"] == job_id), None)
        scope = q.get("scope") or ("job" if picked else "day")
        since = until = None
        if scope == "job" and picked:
            since, until = picked["started_at"], picked.get("finished_at")
        elif scope == "day":
            since = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 86400))
        else:
            scope = "all"
        holder = service.other_lock_holder(self.cfg)
        with self.lock:
            pending = self.store.conn.execute(
                "SELECT COUNT(*) FROM approvals WHERE state=?", (access.PENDING,)).fetchone()[0]
            now = service.activity_now(
                self.store, self.cfg, job=active.summary() if active else None,
                latest_job=jobs[0] if jobs else None, other_holder=holder,
                approvals_pending=pending, next_window=sch.next_open(self.store))
            timeline = service.activity_timeline(self.store, jobs=jobs, since=since, until=until,
                                                 limit=_int(q.get("limit"), default=300, minimum=1))
        return {"now": now, "timeline": timeline, "jobs": jobs, "scope": scope, "job": picked["id"] if picked else None,
                "since": since, "until": until, "ledger_path": self.store.ledger_path,
                "active": active.id if active else None}

    def events(self, q, body) -> Dict[str, Any]:
        with self.lock:
            rows = self.store.recent_events(
                limit=_int(q.get("limit"), default=300, minimum=1),
                level=q.get("level") or None, moref=q.get("moref") or None,
                batch=q.get("batch") or None)
        return {"events": [dict(r) for r in rows]}

    def transitions(self, q, body) -> Dict[str, Any]:
        with self.lock:
            rows = self.store.transitions(
                moref=q.get("moref") or None, limit=_int(q.get("limit"), default=500, minimum=1),
                to_state=q.get("state") or None, since=q.get("since") or None,
                newest_first=True)
            stats = self.store.transition_stats()
        return {"transitions": [dict(r) for r in rows], "stats": stats,
                "ledger_path": self.store.ledger_path}

    def jobs_list(self, q, body) -> Dict[str, Any]:
        return {"jobs": self.jobs.list(), "active": self.jobs.active.id if self.jobs.active else None}

    def job(self, q, body, job_id: str) -> Dict[str, Any]:
        job = self.jobs.get(job_id)
        if job is None:
            raise ApiError(404, "no job {}".format(job_id))
        return job.snapshot(since=_int(q.get("since"), default=0, minimum=0))

    def job_stop(self, q, body, job_id: str) -> Dict[str, Any]:
        job = self.jobs.get(job_id)
        if job is None:
            raise ApiError(404, "no job {}".format(job_id))
        if not job.request_stop():
            raise ApiError(409, "this job cannot be stopped (finished, or not interruptible)")
        return {"stopping": True}

    def export(self, q, body, name: str) -> Tuple[bytes, str, str]:
        workdir = Path(self.cfg.workdir).expanduser()
        with self.lock:
            if name == "ledger.jsonl":
                path = Path(self.store.ledger_path)
                data = path.read_bytes() if path.is_file() else b""
                return data, "application/x-ndjson", name
            fd, tmp = tempfile.mkstemp(dir=str(workdir), suffix="-" + name)
            os.close(fd)
            try:
                if name == "tracker.csv":
                    report.write_csv(self.store, tmp)
                    kind = "text/csv"
                elif name == "transitions.csv":
                    report.write_transitions_csv(self.store, tmp)
                    kind = "text/csv"
                else:
                    report.write_html(self.store, self.cfg, tmp)
                    kind = "text/html"
                return Path(tmp).read_bytes(), kind, name
            finally:
                Path(tmp).unlink(missing_ok=True)

    # ================================================================ cross-vCenter vMotion (xvc.py)
    def migrate_overview(self, q, body) -> Dict[str, Any]:
        from .. import xvc
        with self.lock:
            out = xvc.overview(self.store, self.pg_map_path, self.landing_map_path)
        src = out.get("source") or {}
        mem = self._xvc_creds
        out["creds"] = {"source_in_memory": bool(mem.get("source")), "target_in_memory": bool(mem.get("target")),
                        "source_env": bool(os.environ.get(xvc.ENV_SOURCE_PASSWORD)),
                        "target_env": bool(os.environ.get(ENV_PASSWORD)),
                        "source_server": src.get("server") or os.environ.get(xvc.ENV_SOURCE_SERVER, ""),
                        "source_user": src.get("user") or os.environ.get(xvc.ENV_SOURCE_USER, "")}
        out["settings"] = {k: getattr(self.cfg, k) for k in ("xvc_parallel", "xvc_max_per_source_host",
                                                             "xvc_max_per_datastore", "xvc_poll_interval_seconds",
                                                             "xvc_task_timeout_minutes", "xvc_ds_headroom_pct",
                                                             "xvc_compliance_retries", "xvc_compliance_retry_seconds")}
        return out

    def migrate_estimate(self, q, body) -> Dict[str, Any]:
        """Measured copy rate and clone downtime so far, and what the VMs still to move (one wave, or all) would take."""
        from .. import xvc
        with self.lock:
            return xvc.wave_estimate(self.store, self.cfg, _int(q.get("wave"), minimum=1))

    def migrate_thumbprint(self, q, body) -> Dict[str, Any]:
        """The VCF vCenter's certificate thumbprints, for the operator to compare before pinning."""
        from .. import vijson
        server = str(body.get("server") or "").strip()
        if not server:
            raise ApiError(400, "server is required")
        try:
            got = vijson.cert_thumbprints(server)
        except OSError as exc:
            raise ApiError(400, "could not read the certificate of {}: {}".format(server, exc)) from None
        if not got and os.environ.get("VCFA_DEMO_THUMBPRINT"):
            # tools/web_demo.py: a simulated vCenter on plain HTTP has no certificate; the demo says which
            # thumbprint it pins so the page works as with a real one. Never consulted for an https server.
            return {"server": server, "sha1": os.environ["VCFA_DEMO_THUMBPRINT"], "sha256": "", "plain_http": True,
                    "demo": True}
        return {"server": server, "sha1": got.get("sha1", ""), "sha256": got.get("sha256", ""),
                "plain_http": not got}

    def migrate_pgmap_put(self, q, body) -> Dict[str, Any]:
        from .. import xvc
        rows = body.get("rows")
        n = xvc.write_pg_map(self.pg_map_path, rows if rows is not None else [])
        self._maps_changed("the portgroup map")
        return {"saved": n, "path": self.pg_map_path}

    def migrate_select(self, q, body) -> Dict[str, Any]:
        """Select: tick or untick legacy VMs to move (by moref or folder)."""
        from .. import xvc
        with self.lock:
            return xvc.select_legacy(self.store, folders=_str_list(body.get("folders")),
                                     names=_str_list(body.get("names")), morefs=_str_list(body.get("morefs")),
                                     selected=body.get("selected") is not False, log=lambda m: None)

    def migrate_landing_put(self, q, body) -> Dict[str, Any]:
        from .. import xvc
        rows = body.get("rows")
        n = xvc.write_landing_map(self.landing_map_path, rows if rows is not None else [])
        self._maps_changed("the landing map")
        return {"saved": n, "path": self.landing_map_path}

    def migrate_wave(self, q, body) -> Dict[str, Any]:
        recs = self._mig_records(body)
        wave = _int(body.get("wave"), minimum=1)
        if wave is None:
            raise ApiError(400, "wave is required")
        with self.lock:
            moved, refused = self.store.set_mig_wave([r["id"] for r in recs], wave)
        return {"moved": moved, "refused": refused}

    def _mig_records(self, body: Dict[str, Any]) -> List[Dict[str, Any]]:
        ids = body.get("ids")
        if not isinstance(ids, list) or not ids or not all(isinstance(i, int) and not isinstance(i, bool) for i in ids):
            raise ApiError(400, "ids must be a non-empty list of migration record ids")
        with self.lock:
            return self.store.query_migrations(ids=ids)

    def migrate_place(self, q, body) -> Dict[str, Any]:
        from .. import xvc
        recs = self._mig_records(body)
        with self.lock:
            cat = self.store.get_meta(xvc.META_CATALOG) or {}
            placement = xvc.resolve_placement(cat, cluster=str(body.get("cluster") or ""), pool=body.get("pool") or None,
                                              vm_folder=str(body.get("vm_folder") or ""), host=body.get("host") or None,
                                              datastore=str(body.get("datastore") or ""),
                                              policy=str(body.get("policy") or ""))
            self.store.actor = self._actor()
            done, refused = xvc.place(self.store, recs, placement)
        return {"placed": done, "refused": refused, "placement": placement}

    def migrate_skip(self, q, body) -> Dict[str, Any]:
        changed, notes = 0, []
        recs = self._mig_records(body)
        with self.lock:
            self.store.actor = self._actor()
            for r in recs:
                if r["state"] in (st.M_PENDING, st.M_FAILED):
                    self.store.set_mig_state(r["id"], st.M_SKIPPED, message="skipped by {}".format(self._actor()))
                    changed += 1
                else:
                    notes.append("{} is {}".format(r["vm_name"], r["state"]))
        return {"changed": changed, "notes": notes}

    def migrate_retry(self, q, body) -> Dict[str, Any]:
        changed, notes = 0, []
        recs = self._mig_records(body)
        with self.lock:
            self.store.actor = self._actor()
            for r in recs:
                if r["state"] in (st.M_FAILED, st.M_SKIPPED):
                    self.store.set_mig_state(r["id"], st.M_PENDING, message="retry requested by {}".format(self._actor()))
                    changed += 1
                else:
                    notes.append("{} is {}".format(r["vm_name"], r["state"]))
        return {"changed": changed, "notes": notes}

    def _xvc_creds_for(self, body: Dict[str, Any], need_source: bool = True) -> Dict[str, Any]:
        """Source, target and locator credentials: typed now, else kept from the connect form, else the
        environment / this workspace's saved credentials (never another workspace's)."""
        from .. import xvc
        mem = self._xvc_creds
        out: Dict[str, Any] = {"insecure": bool(body.get("insecure", mem.get("insecure", False)))}

        def pick(role: str, server_key: str, user_key: str, pass_key: str, fallback) -> Any:
            typed = (body.get(server_key) or "").strip(), (body.get(user_key) or "").strip(), body.get(pass_key) or ""
            if typed[2] and typed[0] and typed[1]:
                return xvc.Creds(*typed)
            kept = mem.get(role)
            if kept and not typed[0]:
                return xvc.Creds(kept["server"], kept["user"], kept["password"])
            try:
                with self.lock:
                    return fallback(self.store, typed[0] or None, typed[1] or None, prompt=False)
            except xvc.XvcError as exc:
                raise ApiError(400, str(exc)) from None
        if need_source:
            out["source"] = pick("source", "source_server", "source_user", "source_password", xvc.source_creds)
        vc = self._vc_creds or {}

        def target_fallback(store, server, user, prompt=False):
            if vc and not server:
                return xvc.Creds(vc["server"], vc["user"], vc["password"])
            return xvc.target_creds(store, server, user, prompt=prompt)
        out["target"] = pick("target", "target_server", "target_user", "target_password", target_fallback)
        loc_user = (body.get("locator_user") or "").strip() or None
        loc_pass = body.get("locator_password") or ""
        if loc_user and loc_pass:
            out["locator"] = xvc.Creds(out["target"].server, loc_user, loc_pass)
        elif mem.get("locator") and not loc_user:
            k = mem["locator"]
            out["locator"] = xvc.Creds(k["server"], k["user"], k["password"])
        else:
            try:
                with self.lock:
                    out["locator"] = xvc.locator_creds(self.store, out["target"], loc_user, prompt=False)
            except xvc.XvcError:
                out["locator"] = None
        return out

    def _xvc_migrator(self, ws: Any, creds: Dict[str, Any], log) -> Any:
        from .. import xvc
        from ..discovery import load_folder_map, load_network_map
        fm = load_folder_map(self.folder_map_path) if Path(self.folder_map_path).is_file() else {}
        nm = load_network_map(self.network_map_path) if Path(self.network_map_path).is_file() else None
        pg = xvc.pg_map_from_rows(xvc.read_pg_map_rows(self.pg_map_path), where=self.pg_map_path)
        return xvc.Migrator(ws.store, ws.cfg, src=creds["source"], tgt=creds["target"], locator=creds.get("locator"),
                            insecure=creds["insecure"], folder_map=fm, network_map=nm, pg_map=pg, log=log)

    def _job_migrate_connect(self, body: Dict[str, Any]) -> Job:
        from .. import xvc
        creds = self._xvc_creds_for(body)
        thumb = (body.get("accept_thumbprint") or "").strip()
        if not thumb:
            raise ApiError(400, "compare the VCF vCenter's certificate thumbprint first, then send it as "
                                "accept_thumbprint")

        def run(job: Job) -> Dict[str, Any]:
            with self._job_workspace(job) as ws:
                try:
                    out = xvc.connect(ws.store, creds["source"], creds["target"], accept_thumbprint=thumb,
                                      locator_user=(creds["locator"].user if creds.get("locator") else None),
                                      insecure=creds["insecure"], log=job.log)
                except xvc.XvcError as exc:
                    raise ApiError(400, str(exc)) from None
            # kept for the other migrate jobs, in memory only
            self._xvc_creds = {"insecure": creds["insecure"],
                               **{r: {"server": c.server, "user": c.user, "password": c.password}
                                  for r, c in (("source", creds["source"]), ("target", creds["target"]),
                                               ("locator", creds.get("locator"))) if c}}
            job.log("source {} registered; VCF vCenter {} pinned ({})".format(
                out["source"]["server"], out["pin"]["server"], out["pin"]["thumbprint"]))
            return {"source": out["source"]["server"], "target": out["pin"]["server"]}
        return self._start("migrate_connect", "Connect the legacy vCenter",
                           {"source": creds["source"].server, "target": creds["target"].server}, run)

    def _job_migrate_inventory(self, body: Dict[str, Any]) -> Job:
        from .. import xvc
        creds = self._xvc_creds_for(body)

        def run(job: Job) -> Dict[str, Any]:
            rest = VCenterClient(creds["source"].server, creds["source"].user, creds["source"].password,
                                 insecure=creds["insecure"], timeout=60, log=job.log)
            with self._job_workspace(job) as ws:
                src = (ws.store.get_meta(xvc.META_SOURCE) or {}).get("server")
                if not src:
                    raise ApiError(400, "connect the legacy vCenter first")
                vim = xvc.VimClient(creds["source"].server, creds["source"].user, creds["source"].password,
                                    insecure=creds["insecure"], log=job.log)
                rest.connect()
                vim.connect()
                try:
                    rows = xvc.read_source_inventory(ws.store, rest, src, log=job.log, src_vim=vim)
                finally:
                    rest.close()
                    vim.close()
            return {"vms": len(rows)}
        return self._start("migrate_inventory", "Read the legacy vCenter's VMs", {"source": creds["source"].server}, run)

    def _job_migrate_targets(self, body: Dict[str, Any]) -> Job:
        from .. import xvc
        creds = self._xvc_creds_for(body, need_source=False)
        tgt = creds["target"]

        def run(job: Job) -> Dict[str, Any]:
            rest = VCenterClient(tgt.server, tgt.user, tgt.password, insecure=creds["insecure"], timeout=60, log=job.log)
            vim = xvc.VimClient(tgt.server, tgt.user, tgt.password, insecure=creds["insecure"], log=job.log)
            rest.connect()
            vim.connect()
            try:
                cat = xvc.read_target_catalog(rest, vim, log=job.log)
            finally:
                rest.close()
                vim.close()
            cat["server"] = tgt.server
            with self._job_workspace(job) as ws:
                ws.store.set_meta(xvc.META_CATALOG, cat)
            return {"clusters": len(cat["clusters"]), "datastores": len(cat["datastores"])}
        return self._start("migrate_targets", "Read the VCF vCenter's clusters, datastores and portgroups",
                           {"target": tgt.server}, run)

    def _job_migrate_check(self, body: Dict[str, Any]) -> Job:
        from .. import xvc
        creds = self._xvc_creds_for(body)
        ids = body.get("ids") or None
        wave = _int(body.get("wave"), minimum=1)

        def run(job: Job) -> Dict[str, Any]:
            with self._job_workspace(job) as ws:
                recs = [r for r in ws.store.query_migrations(states=[st.M_PENDING], ids=ids)
                        if wave is None or int(r.get("wave") or 0) == wave]
                if not recs:
                    job.log("no pending migration to check")
                    return {"checked": 0, "ready": 0}
                with self._xvc_migrator(ws, creds, job.log) as mig:
                    holds = mig.check(recs, run_check=not body.get("no_vcenter_check"))
            from .. import eligibility as elig
            ready = sum(1 for h in holds.values() if not elig.mig_blocking(h))
            job.log("{} of {} pending VM(s) ready to move".format(ready, len(holds)))
            return {"checked": len(holds), "ready": ready, "status": None if ready == len(holds) else WARNING}
        return self._start("migrate_check", "Precheck cross-vCenter moves", {"ids": ids}, run)

    def _job_migrate_run(self, body: Dict[str, Any]) -> Job:
        creds = self._xvc_creds_for(body)
        dry = bool(body.get("dry_run"))
        if not dry:
            _require_confirm(body)
        ids = body.get("ids") or None
        wave = _int(body.get("wave"), minimum=1)
        limit = _int(body.get("limit"), default=0, minimum=0)

        def run(job: Job) -> Dict[str, Any]:
            lock = None if dry else self._lock_for("cross-vCenter move")
            if lock:
                lock.__enter__()
            try:
                with self._job_workspace(job) as ws:
                    recs = [r for r in ws.store.query_migrations(states=[st.M_PENDING], ids=ids)
                            if wave is None or int(r.get("wave") or 0) == wave]
                    with self._xvc_migrator(ws, creds, job.log) as mig:
                        # Stop: submit nothing new, follow the moves already running to the end
                        job.on_stop(lambda: setattr(mig, "stopping", True))
                        summary = mig.run(recs, limit=limit, dry_run=dry)
                        if not dry and summary["verified"]:
                            self._hand_off(ws, mig, job)
            finally:
                if lock:
                    lock.__exit__(None, None, None)
            job.log("submitted {submitted}, landed {landed}, verified {verified}, failed checks after landing "
                    "{post_failed}, did not move {failed}, held back {held}, unconfirmed {unknown}".format(**summary))
            bad = summary["failed"] or summary["post_failed"] or summary["unknown"]
            return dict(summary, status=WARNING if bad or summary["held"] else None)
        what = "wave {}".format(wave) if wave else "VMs"
        return self._start("migrate_run", ("Dry run: move " if dry else "Move ") + what + " from the legacy vCenter",
                           {"ids": ids, "wave": wave, "dry_run": dry, "limit": limit}, run)

    def _hand_off(self, ws: Any, mig: Any, job: Job) -> None:
        """Verified VMs join the import queue in their wave (xvc.hand_off), with the console's own maps."""
        from .. import xvc
        from ..discovery import load_folder_map, load_network_map
        fm = load_folder_map(self.folder_map_path) if Path(self.folder_map_path).is_file() else {}
        nm = load_network_map(self.network_map_path) if Path(self.network_map_path).is_file() else None
        out = xvc.hand_off(ws.store, ws.cfg, mig.trest, folder_map=fm, network_map=nm, log=job.log)
        job.log("{} moved VM(s) joined the import queue".format(out["handed_off"]))

    def _job_migrate_reconcile(self, body: Dict[str, Any]) -> Job:
        creds = self._xvc_creds_for(body)
        _require_confirm(body)

        def run(job: Job) -> Dict[str, Any]:
            with self._lock_for("cross-vCenter reconcile"):
                with self._job_workspace(job) as ws:
                    with self._xvc_migrator(ws, creds, job.log) as mig:
                        mig.reconcile()
                        return dict(mig.summary)
        return self._start("migrate_reconcile", "Settle cross-vCenter moves", {}, run)

    def _job_migrate_verify(self, body: Dict[str, Any]) -> Job:
        creds = self._xvc_creds_for(body)
        ids = body.get("ids") or None

        def run(job: Job) -> Dict[str, Any]:
            with self._job_workspace(job) as ws:
                recs = ws.store.query_migrations(states=[st.M_LANDED, st.M_POST_FAILED], ids=ids)
                with self._xvc_migrator(ws, creds, job.log) as mig:
                    for r in recs:
                        mig.post_check(r)
                    self._hand_off(ws, mig, job)
                    return dict(mig.summary, checked=len(recs))
        return self._start("migrate_verify", "Verify VMs landed on the VCF vCenter", {"ids": ids}, run)

    # ================================================================ jobs
    def run_job(self, q, body, kind: str) -> Dict[str, Any]:
        starter = getattr(self, "_job_" + kind)
        stage_name = body.get("stage") if kind == "execute" else "rollback" if kind == "release_rollback" else kind
        if kind in ("execute", "commit", "rollback", "release_rollback") and access.needs_approval(
                self.cfg, stage_name, body):
            _require_confirm(body)
            # release_rollback is requested under the "rollback" governance
            # stage (so require_approval=["rollback"] covers both), but it
            # must not be dispatched as a plain rollback once approved -- mark
            # which job kind this really is, read back in _run_approved.
            req_body = dict(body, _job_kind=kind) if kind == "release_rollback" else body
            with self.lock:
                a = access.request(self.store, stage_name, req_body, self._actor())
            service.notifier(self.cfg)("approval_requested", "Approval #{} requested".format(a["id"]),
                                       a["summary"], {"by": a["requested_by"]})
            return {"approval": a}
        job = starter(body)
        return {"job": job.summary()}

    def _job_catalog(self, body: Dict[str, Any]) -> Job:
        """Read namespaces, subnets and per-namespace storage policies from vCenter, no VMs. Uses the
        credentials typed here, else the ones remembered from Discover, saved for this workspace's
        own vCenter (service.saved_credential_hint), or in the environment."""
        from .. import secrets_store
        from ..vcenter import VCenterClient, VCenterError
        creds = self._vc_creds or {}
        server = (body.get("server") or creds.get("server") or os.environ.get(ENV_SERVER) or "").strip()
        user = (body.get("user") or creds.get("user") or os.environ.get(ENV_USER) or "").strip()
        if not (server and user):
            with self.lock:
                hint = service.saved_credential_hint(self.store)
            if hint:
                server, user = server or hint[0], user or hint[1]
        password = body.get("password") or creds.get("password") or os.environ.get(ENV_PASSWORD) or ""
        if not password and server and user:
            password = secrets_store.load(server, user) or ""
        if not (server and user and password):
            raise ApiError(400, "vCenter credentials are needed: run Discover once with 'remember' ticked, "
                                "save one for this workspace (Discover's 'Save this credential'), or "
                                "start the console with {}/{}/{} set".format(ENV_SERVER, ENV_USER, ENV_PASSWORD))
        insecure = bool(body.get("insecure", creds.get("insecure")))
        concurrency = _int(body.get("concurrency"), default=12, minimum=1)

        def run(job: Job) -> Dict[str, Any]:
            client = VCenterClient(server, user, password, insecure=insecure, timeout=60, log=job.log)
            try:
                client.connect()
                with self._job_workspace(job) as ws:
                    out = service.read_catalog(client, ws.store, server, concurrency=concurrency,
                                               with_subnets=not body.get("no_subnets"),
                                               with_storage_compliance=not body.get("no_storage_compliance"),
                                               log=job.log)
            except (VCenterError, service.SelectionError) as exc:
                raise ApiError(400, str(exc)) from None
            finally:
                client.close()
            self._ns_cache = None
            self._subnet_cache = None
            return out
        return self._start("catalog", "Read namespaces & storage policies from vCenter", {"server": server}, run)

    def _job_discover(self, body: Dict[str, Any]) -> Job:
        from .. import secrets_store
        server = (body.get("server") or os.environ.get(ENV_SERVER) or "").strip()
        user = (body.get("user") or os.environ.get(ENV_USER) or "").strip()
        if not (server and user):
            # Only this workspace's own saved/last-discovered account, never another
            # workspace's -- see service.saved_credential_hint.
            with self.lock:
                hint = service.saved_credential_hint(self.store)
            if hint:
                server, user = server or hint[0], user or hint[1]
        if not server or not user:
            raise ApiError(400, "vCenter server and user are required")
        password = body.get("password") or os.environ.get(ENV_PASSWORD) or ""
        if not password:
            password = secrets_store.load(server, user) or ""
        if not password:
            raise ApiError(400, "a password is required (or set {}, or save one for {}@{} first)"
                                .format(ENV_PASSWORD, user, server))
        insecure = bool(body.get("insecure"))
        if body.get("remember"):
            self._vc_creds = {"server": server, "user": user, "password": password, "insecure": insecure}
        profile = body.get("profile") or "full"
        flags = service.discovery_flags(
            profile, no_tools=bool(body.get("no_tools")), no_placement=bool(body.get("no_placement")),
            no_tags=bool(body.get("no_tags")), no_namespaces=bool(body.get("no_namespaces")),
            no_subnets=bool(body.get("no_subnets")), no_storage_compliance=bool(body.get("no_storage_compliance")))
        opts = dict(flags, power_state="POWERED_ON" if body.get("powered_on") else None,
                    concurrency=_int(body.get("concurrency"), default=12, minimum=1))
        timeout = _int(body.get("timeout"), default=60, minimum=5)
        allow_mass_removal = bool(body.get("allow_mass_removal"))
        params = {"server": server, "user": user, "insecure": insecure, "profile": profile,
                  "powered_on": bool(body.get("powered_on")), "no_tools": bool(body.get("no_tools")),
                  "concurrency": opts["concurrency"], "allow_mass_removal": allow_mass_removal}

        def run(job: Job) -> Dict[str, Any]:
            if insecure:
                job.log("warning: TLS verification disabled")
            client = VCenterClient(server, user, password, insecure=insecure,
                                   timeout=timeout, log=job.log)

            @contextlib.contextmanager
            def open_store():
                with self._job_workspace(job) as ws:
                    yield ws.store

            result = service.run_discovery(
                open_store, client, server, user, flags, power_state=opts["power_state"],
                concurrency=opts["concurrency"], allow_mass_removal=allow_mass_removal,
                progress=lambda d, t: job.set_progress(d, t, "VM details read"), log=job.log)
            # A fresh vc_namespaces/vc_networks snapshot just landed: drop the
            # in-memory suggestion caches so the mapping dropdowns see it on
            # their next look, not up to 120s later.
            self._ns_cache = None
            self._subnet_cache = None
            for line in service.discovery_summary_lines(result, readiness_hint="Readiness"):
                job.log(line)
            out = service.discovery_counts(result)
            out["status"] = WARNING if out["held"] else None
            return out

        return self._start("discover", "Discover {}".format(server), params, run)

    def _job_preflight(self, body: Dict[str, Any]) -> Job:
        skip_targets = bool(body.get("skip_targets"))

        def run(job: Job) -> Dict[str, Any]:
            with self._job_workspace(job) as ws:
                job.log("checking context, CRDs, operator, namespaces, RBAC and subnets...")
                result = ws.engine.preflight(check_targets=not skip_targets)
            job.log("context        : {}".format(result.context))
            job.log("server version : {}".format(result.server_version or "unknown"))
            for name, ok, detail in result.checks:
                job.log("  [{}] {:<32} {}".format("ok" if ok else "!!", name, detail))
            for w in result.warnings:
                job.log("  warning: " + w)
            for p in result.problems:
                job.log("  PROBLEM: " + p)
            job.log("preflight passed" if result.ok else "preflight found problems")
            return {"status": None if result.ok else WARNING, "ok": result.ok,
                    "context": result.context, "server_version": result.server_version,
                    "checks": [{"name": n, "ok": ok, "detail": d} for n, ok, d in result.checks],
                    "problems": result.problems, "warnings": result.warnings,
                    "crds": sorted(result.crds)}

        return self._start("preflight", "Preflight", {"skip_targets": skip_targets}, run)

    def _job_execute(self, body: Dict[str, Any]) -> Job:
        _require_confirm(body)
        stage_name = _stage(body.get("stage"))
        cfg = self._exec_cfg(body)
        waves = _list(body.get("waves"), int)
        folders = _list(body.get("folders"))
        folder_exact = bool(body.get("folder_exact"))
        morefs = _list(body.get("morefs"))
        include_failed = bool(body.get("include_failed"))
        limit = _int(body.get("limit"), default=0, minimum=0)
        dry_run = bool(body.get("dry_run"))
        rollback_failed = bool(body.get("rollback_failed")) and stage_name == STAGE_IMPORT
        params = {"stage": stage_name, "waves": waves, "folders": folders, "morefs": morefs,
                  "include_failed": include_failed, "limit": limit, "dry_run": dry_run,
                  "batch_size": cfg.batch_size, "parallel": cfg.max_parallel_batches,
                  "require_precheck": cfg.require_precheck, "rollback_failed": rollback_failed}
        title = "{}{} {}".format(
            "Dry run: " if dry_run else "", "Precheck" if stage_name == STAGE_PRECHECK else "Import",
            "wave " + ", ".join(str(w) for w in waves) if waves else "all waves")

        def run(job: Job) -> Dict[str, Any]:
            with self._job_workspace(job, cfg, dry_run=dry_run) as ws:
                job.on_stop(ws.engine.request_stop)
                job.log("{} with context {} | batch size {} | parallel {} (per namespace {})".format(
                    stage_name, cfg.context or "(kubectl current-context)", cfg.batch_size,
                    cfg.max_parallel_batches, cfg.max_parallel_batches_per_namespace))
                if stage_name == STAGE_IMPORT:
                    job.log("commitAction {}".format(cfg.commit_action))
                if dry_run:
                    job.log("DRY RUN: manifests are rendered and validated, nothing is applied")
                vc_client = None
                if stage_name == STAGE_IMPORT and not dry_run and cfg.storage_compliance_enforce:
                    vc_client = self._vcenter_client(job.log)
                    if vc_client is not None:
                        ws.engine.storage_compliance_check = storage_compliance_checker(vc_client)
                        ws.engine.storage_policy_check = storage_policy_checker(vc_client)
                        job.log("vCenter connected for a live storage-policy recheck at each "
                                "wave's submission")
                    else:
                        job.log("no vCenter credentials remembered or saved; the import gate uses "
                                "each VM's last-known storage-policy compliance from discover instead "
                                "of a fresh recheck")
                try:
                    totals = service.run_stage(
                        ws.engine, stage_name, waves=waves, limit=limit, morefs=morefs,
                        include_failed=include_failed, folders=folders, folder_exact=folder_exact,
                        rollback_failed=rollback_failed, log=job.log)
                finally:
                    if vc_client is not None:
                        vc_client.close()
                job.log("")
                if totals["halted"]:
                    job.log("RUN HALTED: {}".format(totals["halted"]))
                job.log("{} finished: applied {} | succeeded {} | failed {} | awaiting commit {}"
                        .format(stage_name, totals["applied"], totals["succeeded"],
                                totals["failed"], totals["awaiting_commit"]))
                job.log("")
                job.log(report.render_status(ws.store, cfg, failures=5))
                if stage_name == STAGE_IMPORT and not dry_run and cfg.verify_after_import:
                    rows = service.verify_rows(ws.store, only_unverified=True)
                    if rows:
                        job.log("")
                        job.log("verifying {} newly committed VM(s)...".format(len(rows)))
                        vr = service.run_verification(ws, rows, self._vcenter_client(job.log))
                        c = vr["counts"]
                        job.log("verification: {} ok · {} unverifiable · {} FAILED".format(
                            c.get("ok", 0), c.get("warn", 0), c.get("fail", 0)))
                        totals["verify"] = c
            status = None
            if totals["halted"] or totals["failed"]:
                status = WARNING
            if job.stop_requested:
                status = STOPPED
            return dict(totals, status=status)

        lock = None if dry_run else service.WorkspaceLock(cfg, "'{}' from the web console".format(title))
        return self._start("execute", title, params, run, stoppable=True, lock=lock)

    def _job_refresh(self, body: Dict[str, Any]) -> Job:
        def run(job: Job) -> Dict[str, Any]:
            with self._job_workspace(job) as ws:
                counts = ws.engine.refresh()
                service.notify_rollback_failed(ws.cfg, ws.engine)
            job.log("re-polled {} batch(es); {} VM result(s) recorded".format(
                counts["batches"], counts["updated"]))
            return counts

        return self._start("refresh", "Refresh from cluster", {}, run, lock=self._lock_for("refresh"))

    def _job_watch(self, body: Dict[str, Any]) -> Job:
        interval = _int(body.get("interval"), default=max(self.cfg.poll_interval_seconds, 5),
                        minimum=1)

        def run(job: Job) -> Dict[str, Any]:
            stop = threading.Event()
            job.on_stop(stop.set)
            polls = 0
            with self._job_workspace(job) as ws:
                while not stop.is_set():
                    counts = ws.engine.refresh()
                    service.notify_rollback_failed(ws.cfg, ws.engine)
                    polls += 1
                    remaining = ws.store.counts()
                    active = sum(remaining.get(s, 0) for s in service.IN_FLIGHT_STATES)
                    job.log("refreshed {} batch(es); {} VM(s) still in flight".format(
                        counts["batches"], active))
                    if not active:
                        job.log("nothing in flight; watch finished")
                        break
                    stop.wait(interval)
            return {"polls": polls}

        return self._start("watch", "Watch in-flight batches", {"interval": interval}, run,
                               stoppable=True, lock=self._lock_for("watch"))

    def _job_commit(self, body: Dict[str, Any]) -> Job:
        _require_confirm(body)
        morefs = _list(body.get("morefs"))
        wave = _int(body.get("wave"))

        def run(job: Job) -> Dict[str, Any]:
            with self._job_workspace(job) as ws:
                # Stop ends the wait; a gate already released stays released.
                job.on_stop(ws.engine.request_commit_stop)
                result = ws.engine.commit(morefs=morefs, wave=wave)
            job.log(service.commit_summary(result))
            for err in result["errors"]:
                job.log("  ! " + err)
            bad = result["errors"] or result["pending"] or result["failed"]
            return dict(result, status=STOPPED if job.stop_requested else WARNING if bad else None)

        return self._start("commit", "Commit held imports", {"morefs": morefs, "wave": wave}, run,
                           stoppable=True, lock=self._lock_for("commit"))

    def _job_rollback(self, body: Dict[str, Any]) -> Job:
        _require_confirm(body)
        sel = {"batch_names": _list(body.get("batches")), "morefs": _list(body.get("morefs")),
               "failed_only": bool(body.get("failed")), "wave": _int(body.get("wave")),
               "folders": _list(body.get("folders")), "folder_exact": bool(body.get("folder_exact"))}
        if not (sel["batch_names"] or sel["morefs"] or sel["failed_only"] or sel["folders"]):
            raise ApiError(400, "say what to roll back: batches, morefs, folders or failed")
        action = body.get("action") or "Immediate"
        delete = bool(body.get("delete"))
        wait = body.get("wait", True) is not False
        timeout = _int(body.get("timeout"), minimum=1)

        def run(job: Job) -> Dict[str, Any]:
            with self._job_workspace(job) as ws:
                # Stop ends the wait for the operator; the revert itself carries on.
                job.on_stop(ws.engine.request_rollback_stop)
                batches, notes = ws.engine.rollback_targets(**sel)
                for note in notes:
                    job.log("  ! " + note)
                if not batches:
                    job.log("nothing to roll back")
                    return {"patched": [], "reverted": 0, "status": WARNING if notes else None}
                result = ws.engine.rollback(batches, action=action, wait=wait, delete=delete,
                                            timeout_minutes=timeout)
                service.notify_rollback_failed(ws.cfg, ws.engine)
            job.log("patched {} batch(es); {} VM(s) confirmed reverted to vCenter; {} deleted".format(
                len(result["patched"]), result["reverted"], len(result["deleted"])))
            for name in result["pending"]:
                job.log("  ~ {} still reverting -- refresh to follow up".format(name))
            for err in result["errors"]:
                job.log("  ! " + err)
            bad = result["errors"] or result["pending"]
            return dict(result, status=STOPPED if job.stop_requested else WARNING if bad else None)

        params = dict(sel, action=action, delete=delete, wait=wait)
        return self._start("rollback", "Roll back to vCenter", params, run, stoppable=True,
                           lock=self._lock_for("rollback"))

    def _job_release_rollback(self, body: Dict[str, Any]) -> Job:
        _require_confirm(body)
        batch_names = _list(body.get("batches"))
        morefs = _list(body.get("morefs"))
        target = (body.get("target") or "").strip() or None
        if not (batch_names or morefs):
            raise ApiError(400, "say what to release: batches or morefs")

        def run(job: Job) -> Dict[str, Any]:
            with self._job_workspace(job) as ws:
                preview = ws.engine.release_rollback(batch_names=batch_names, morefs=morefs,
                                                     confirm=False, target=target)
                if not preview["preview"]:
                    if not preview["errors"]:
                        job.log("nothing eligible: a batch needs a VM in rollback_failed state")
                    for err in preview["errors"]:
                        job.log("  ! " + err)
                    for group in preview["candidates"]:
                        for c in group["candidates"]:
                            job.log("      release-rollback --batch {} --target {}".format(
                                group["batch"], c["name"]))
                    return {"released": [], "status": WARNING if preview["errors"] else None}
                for line in preview["preview"]:
                    job.log("  " + line)
                result = ws.engine.release_rollback(batch_names=batch_names, morefs=morefs,
                                                    confirm=True, target=target)
            job.log("released {} batch(es)".format(len(result["released"])))
            for err in result["errors"]:
                job.log("  ! " + err)
            for line in result["leftover_checklist"]:
                job.log("  * " + line)
            return dict(result, status=WARNING if result["errors"] else None)

        params = {"batches": batch_names, "morefs": morefs, "target": target}
        return self._start("release_rollback", "Release stuck rollback", params, run,
                           lock=self._lock_for("rollback"))

    def _job_abandon(self, body: Dict[str, Any]) -> Job:
        _require_confirm(body)
        sel = {"batch_names": _list(body.get("batches")), "morefs": _list(body.get("morefs")),
               "folders": _list(body.get("folders")), "folder_exact": bool(body.get("folder_exact")),
               "stage": body.get("stage") or None}
        if not (sel["batch_names"] or sel["morefs"] or sel["folders"] or sel["stage"]):
            raise ApiError(400, "say what to abandon: batches, morefs, folders or stage")

        def run(job: Job) -> Dict[str, Any]:
            with self._job_workspace(job) as ws:
                batches, notes = ws.engine.abandon_targets(**sel)
                for note in notes:
                    job.log("  ! " + note)
                if not batches:
                    job.log("nothing to abandon")
                    return {"deleted": [], "requeued": 0, "status": WARNING if notes else None}
                result = ws.engine.abandon(batches)
            job.log("deleted {} batch(es); {} VM(s) back to pending".format(
                len(result["deleted"]), result["requeued"]))
            for err in result["errors"]:
                job.log("  ! " + err)
            return dict(result, status=WARNING if (result["errors"] or notes) else None)

        return self._start("abandon", "Abandon batches", sel, run, lock=self._lock_for("abandon"))

    # ================================================================ reset
    def reset_preview(self, q, body) -> Dict[str, Any]:
        with self.lock:
            return service.reset_preview(self.store, self.cfg)

    def reset_run(self, q, body) -> Dict[str, Any]:
        _require_confirm(body)
        # Nothing else is this final: "confirm": true alone (a stray script, a replayed
        # request) must not wipe a campaign. The word the person typed must come too.
        if body.get("confirm_phrase") != RESET_PHRASE:
            raise ApiError(400, "a reset also needs \"confirm_phrase\": \"{}\"".format(RESET_PHRASE))
        keep = bool(body.get("keep_discovered"))

        def run(job: Job) -> Dict[str, Any]:
            with self._job_workspace(job) as ws:
                result = service.reset_campaign(ws, keep_discovered=keep, keep_jobs=[job.id])
            # Their files went to the archive with the rest of the campaign.
            self.jobs.forget_others(job.id)
            job.log("campaign reset; {} VM(s) and their history archived to {}".format(
                result["vms"], result["archive"]))
            if result["committed"]:
                job.log("{} committed VM(s) stay in their namespaces: the tool cannot return them to vCenter"
                        .format(result["committed"]))
            return result

        job = self._start("reset", "Reset campaign", {"keep_discovered": keep}, run,
                          lock=self._lock_for("campaign reset"))
        return {"job": job.summary()}

    def _job_cleanup(self, body: Dict[str, Any]) -> Job:
        _require_confirm(body)
        wanted = set(_list(body.get("batches")) or [])
        waves = _list(body.get("waves"), int) or None

        def run(job: Job) -> Dict[str, Any]:
            with self._job_workspace(job) as ws:
                candidates = service.cleanup_plan(ws.store, waves)
                if wanted:
                    candidates = [b for b in candidates if b["name"] in wanted]
                    for name in sorted(wanted - {b["name"] for b in candidates}):
                        job.log("  ! {}: not a confirmed rollback, a finished precheck or part of a finished "
                                "wave; refusing to delete".format(name))
                if not candidates:
                    job.log("no batches to clean up (no finished waves, confirmed rollbacks or finished "
                            "prechecks on the cluster)")
                    return {"deleted": []}
                job.log("deleting {} batch object(s){}; committed VMs are not affected".format(
                    len(candidates), " of wave " + ", ".join(str(w) for w in waves) if waves else ""))
                result = ws.engine.delete_batches(candidates)
            job.log("deleted {} batch(es)".format(len(result["deleted"])))
            for err in result["errors"]:
                job.log("  ! " + err)
            return dict(result, status=WARNING if result["errors"] else None)

        title = ("Clean up wave " + ", ".join(str(w) for w in waves)) if waves else "Delete finished batches"
        return self._start("cleanup", title, {"batches": sorted(wanted), "waves": waves or []}, run,
                           lock=self._lock_for("cleanup"))

    # ================================================================ identity
    def identify(self, token: str) -> Optional[Dict[str, Any]]:
        """A session or a named user's token -> {name, role}; None when unknown or disabled."""
        with self.lock:
            session_user = self.sessions.lookup(token)
            if session_user is not None:
                row = access.user_row(self.store, session_user)      # role and disabled read fresh
                user = {"name": row["name"], "role": row["role"]} if row else None
            else:
                user = access.authenticate(self.store, token)
            if user:
                seen = getattr(self, "_seen", {})
                self._seen = seen
                now = time.monotonic()
                if now - seen.get(user["name"], -1e9) > 60:      # at most one write a minute
                    seen[user["name"]] = now
                    access.touch(self.store, user["name"])
        return user

    def cluster_namespaces(self, q, body) -> Dict[str, Any]:
        """Suggestions for the namespace fields; cached, since each look is a kubectl call."""
        cached = getattr(self, "_ns_cache", None)
        if cached and not q.get("refresh") and time.time() - cached[0] < 120:
            return cached[1]
        with self.lock:
            vc_namespaces = self.store.get_meta("vc_namespaces")
            sp = self.store.get_meta("vc_storage_policies") or {}
        data = service.cluster_namespaces(Kubectl(self.cfg), vc_namespaces)
        names = sp.get("names") or {}
        # namespace -> the storage policies it offers, by name; a namespace missing here was never read
        data["policies"] = {ns: [names.get(p) or p for p in ids] for ns, ids in (sp.get("namespaces") or {}).items()}
        data["checked_at"] = _local_now()
        data["context"] = self.cfg.context or ""
        self._ns_cache = (time.time(), data)
        return data

    def vcenter_portgroups(self, q, body) -> Dict[str, Any]:
        with self.lock:
            return service.vcenter_portgroups(self.store)

    def cluster_subnets(self, q, body) -> Dict[str, Any]:
        """Subnet suggestions; cached like the namespaces, since each look is several kubectl calls."""
        cached = getattr(self, "_subnet_cache", None)
        if cached and not q.get("refresh") and time.time() - cached[0] < 120:
            return cached[1]
        names = [n["name"] for n in self.cluster_namespaces({"refresh": q.get("refresh")}, {})["namespaces"]]
        with self.lock:
            names += [r["namespace"] for r in self.store.query_vms() if r["namespace"]]
            for rows in self._map_rows():
                names += [r.get("namespace", "") for r in rows]
            names += [r.get("namespace", "") for r in self._tag_rows()]
            vc_subnets = self.store.get_meta("vc_subnets")
        data = service.cluster_subnets(Kubectl(self.cfg), sorted(set(n for n in names if n)), vc_subnets)
        data["checked_at"] = _local_now()
        self._subnet_cache = (time.time(), data)
        return data

    def docs(self, q, body, name: str) -> Dict[str, Any]:
        if name not in DOCS:
            raise ApiError(404, "no such guide")
        text = doc_text(name)
        if text is None:
            raise ApiError(404, "{} is not bundled with this build".format(DOCS[name][0]))
        return {"name": name, "file": DOCS[name][0], "title": DOCS[name][1], "markdown": text}

    def me(self, q, body) -> Dict[str, Any]:
        return {"user": current_user()}

    # -------------------------------------------------------------- terms of use
    def terms_accepted(self, user: Dict[str, Any]) -> bool:
        """Has this console user accepted the terms as they read now? Fails closed."""
        try:
            sha = legal.terms()["sha256"]
        except legal.NotAccepted:
            return False
        key = (user["name"], sha)
        if key in self._accepted:
            return True
        with self.lock:
            row = self.store.conn.execute("SELECT 1 FROM acceptances WHERE identity=? AND sha256=? LIMIT 1",
                                          (user["name"], sha)).fetchone()
        if row:
            self._accepted.add(key)
        return bool(row)

    def _acceptance(self, identity: str, sha: str) -> Optional[Dict[str, Any]]:
        with self.lock:
            row = self.store.conn.execute(
                "SELECT identity, name, version, sha256, accepted_at, via FROM acceptances"
                " WHERE identity=? AND sha256=? ORDER BY id DESC LIMIT 1", (identity, sha)).fetchone()
        return dict(row) if row else None

    def legal_status(self, q, body) -> Dict[str, Any]:
        try:
            t = legal.terms()
        except legal.NotAccepted as exc:
            raise ApiError(503, str(exc))
        user = current_user()
        rec = self._acceptance(user["name"], t["sha256"])
        return {"accepted": rec is not None, "record": rec, "user": user, "version": t["version"],
                "sha256": t["sha256"], "markdown": t["text"], "summary": t["summary"],
                "confirmations": list(legal.CONFIRMATIONS), "phrase": legal.ACCEPT_PHRASE,
                "license": legal.LICENSE_NAME, "tool_version": __version__}

    def legal_accept(self, q, body) -> Dict[str, Any]:
        """A console user accepts the terms (each person for themselves; any role may)."""
        user = current_user()
        rec = legal.check_and_build(body.get("name"), body.get("phrase"), body.get("confirmations"),
                                    via="console", sha256=body.get("sha256"))
        with self.lock:
            self.store.conn.execute(
                "INSERT INTO acceptances(identity, name, version, sha256, accepted_at, via, client, user_agent)"
                " VALUES(?,?,?,?,?,?,?,?)",
                (user["name"], rec["name"], rec["version"], rec["sha256"], rec["accepted_at"], "console",
                 getattr(CTX, "client", None), (getattr(CTX, "user_agent", None) or "")[:300]))
            self.store.conn.commit()
            self.store.log_event("terms of use accepted by {} as console user {} (terms version {}, {})".format(
                rec["name"], user["name"], rec["version"], rec["sha256"][:12]), actor=user["name"])
        self._accepted.add((user["name"], rec["sha256"]))
        return self.legal_status(q, body)

    def _on_job_finish(self, job: Job) -> None:
        kinds = ("execute", "rollback", "release_rollback", "commit", "schedule", "abandon", "cleanup")
        if job.kind not in kinds and job.status != "failed":
            return
        result = dict(job.result or {}, error=job.error)
        service.notify_run(self.cfg, job.kind, job.title, job.status, result, actor=job.user)

    def _vcenter_client(self, log=None):
        """A connected vCenter client from the remembered, saved or environment credentials, or
        None. Saved credentials (opt-in, `secrets_store`, scoped to this workspace's own vCenter
        -- see `service.saved_credential_hint`) are what let a live storage-policy recheck happen
        automatically after a 'refresh' discovery pass skipped it, with nobody re-entering a
        password -- CLI and console share this fallback order so they cannot diverge. Never
        connects to a vCenter other than the one this workspace's cache came from: morefs are
        only unique within one vCenter, so a mismatched client would judge the wrong VMs."""
        from .. import secrets_store
        from ..vcenter import VCenterClient, VCenterError, normalize_server
        creds = self._vc_creds or {}
        server = creds.get("server") or os.environ.get(ENV_SERVER)
        user = creds.get("user") or os.environ.get(ENV_USER)
        password = creds.get("password") or os.environ.get(ENV_PASSWORD)
        if not (server and user):
            with self.lock:
                hint = service.saved_credential_hint(self.store)
            if hint:
                server, user = server or hint[0], user or hint[1]
        if not password and server and user:
            password = secrets_store.load(server, user)
        if not (server and user and password):
            return None
        with self.lock:
            cached_vcenter = self.store.get_meta("vcenter")
        if cached_vcenter and normalize_server(server) != normalize_server(cached_vcenter):
            if log:
                log("  (vCenter checks skipped: {} is not the vCenter this cache came from "
                    "({}))".format(server, cached_vcenter))
            return None
        try:
            client = VCenterClient(server, user, password, insecure=bool(creds.get("insecure")), log=log)
            client.connect()
            return client
        except VCenterError as exc:
            if log:
                log("  (vCenter checks skipped: {})".format(str(exc)[:200]))
            return None

    def vcenter_auth_save(self, q, body) -> Dict[str, Any]:
        """Admin only: save a vCenter credential to this machine's OS secret store
        (DPAPI on Windows, the session keyring via secret-tool on Linux -- never a
        custom cipher or a plain file), so the next discovery or live storage-policy
        recheck does not need it typed in again. Confirms the credential actually
        works before saving it. Falls back to the credential last remembered in
        memory (the existing 'remember' checkbox) when the request omits one."""
        from .. import secrets_store
        from ..vcenter import VCenterClient, VCenterError
        creds = self._vc_creds or {}
        server = (body.get("server") or creds.get("server") or "").strip()
        user = (body.get("user") or creds.get("user") or "").strip()
        password = body.get("password") or creds.get("password") or ""
        if not (server and user and password):
            raise ApiError(400, "server, user and password are required")
        client = VCenterClient(server, user, password,
                               insecure=bool(body.get("insecure", creds.get("insecure"))))
        try:
            client.connect()
        except VCenterError as exc:
            raise ApiError(400, "not saved -- could not connect: {}".format(str(exc)[:200])) from None
        finally:
            client.close()
        try:
            secrets_store.save(server, user, password)
        except secrets_store.SecretStoreError as exc:
            raise ApiError(400, str(exc)) from None
        with self.lock:
            self.store.log_event("vCenter credential for {}@{} saved to this machine".format(user, server),
                                 actor=self._actor())
        return {"saved": True, "server": server, "user": user}

    def vcenter_auth_forget(self, q, body) -> Dict[str, Any]:
        """Admin only: remove whichever credential is saved for (server, user), or
        for this workspace's own account (service.saved_credential_hint) when
        neither is given."""
        from .. import secrets_store
        server = (body.get("server") or "").strip()
        user = (body.get("user") or "").strip()
        if not (server and user):
            with self.lock:
                hint = service.saved_credential_hint(self.store)
            if hint:
                server, user = hint
        removed = secrets_store.forget(server, user) if server and user else False
        if removed:
            with self.lock:
                self.store.log_event("saved vCenter credential for {}@{} removed".format(user, server),
                                     actor=self._actor())
        return {"removed": removed}

    # ================================================================ readiness
    def readiness_summary(self, q, body) -> Dict[str, Any]:
        with self.lock:
            rows = self.store.query_discovered(selected=True if q.get("selected") else None)
        return readiness.summary(rows)

    def apps(self, q, body) -> Dict[str, Any]:
        with self.lock:
            rows = self.store.conn.execute(
                "SELECT app, wave, state, COUNT(*) AS n FROM vms WHERE app != '' GROUP BY app, wave, state").fetchall()
        apps: Dict[str, Dict[str, Any]] = {}
        for r in rows:
            a = apps.setdefault(r["app"], {"app": r["app"], "total": 0, "waves": {}, "counts": {}})
            a["total"] += r["n"]
            a["waves"][r["wave"]] = a["waves"].get(r["wave"], 0) + r["n"]
            a["counts"][r["state"]] = a["counts"].get(r["state"], 0) + r["n"]
        out = sorted(apps.values(), key=lambda a: a["app"].lower())
        for a in out:
            a["split"] = len(a["waves"]) > 1
        return {"apps": out, "category": self.cfg.app_category, "together": self.cfg.app_together}

    # ================================================================ verification
    def _job_verify(self, body: Dict[str, Any]) -> Job:
        morefs = _list(body.get("morefs"))
        wave = _int(body.get("wave"))
        only_new = bool(body.get("unverified"))

        def run(job: Job) -> Dict[str, Any]:
            with self._job_workspace(job) as ws:
                rows = service.verify_rows(ws.store, morefs=morefs, wave=wave, only_unverified=only_new)
                if not rows:
                    job.log("no committed VMs to verify")
                    return {"checked": 0}
                client = self._vcenter_client(job.log)
                job.log("verifying {} committed VM(s){}...".format(
                    len(rows), "" if client else " (network checks only: no vCenter session)"))
                try:
                    result = service.run_verification(ws, rows, client,
                                                      progress=lambda d, t: job.set_progress(d, t, "VMs checked"))
                finally:
                    if client:
                        client.close()
            c = result["counts"]
            job.log("verified {}: {} ok · {} unverifiable · {} FAILED".format(
                result["checked"], c.get("ok", 0), c.get("warn", 0), c.get("fail", 0)))
            for line in result["failures"][:20]:
                job.log("  ! " + line)
            return dict(result, status=WARNING if c.get("fail") else None)

        return self._start("verify", "Verify committed VMs", {"morefs": morefs, "wave": wave}, run)

    # ================================================================ approvals
    def approvals(self, q, body) -> Dict[str, Any]:
        with self.lock:
            return {"approvals": access.list_approvals(self.store, state=q.get("state") or None),
                    "required": list(self.cfg.require_approval), "me": current_user()}

    def approval_decide(self, q, body, aid: str) -> Dict[str, Any]:
        approve = bool(body.get("approve"))
        with self.lock:
            a = access.decide(self.store, int(aid), approve, self._actor(), str(body.get("note") or ""))
            sch.on_approval(self.store, a)
        service.notifier(self.cfg)("approval_decided", "Approval #{} {}".format(a["id"], a["state"]),
                                   a["summary"] or "", {"by": a["decided_by"], "requested by": a["requested_by"]})
        job = None
        if approve and not a.get("schedule_id"):
            job = self._run_approved(a)
        return {"approval": a, "job": job.summary() if job else None}

    def _run_approved(self, a: Dict[str, Any]) -> Job:
        """Start an approved request, on behalf of both people."""
        # release_rollback is requested and governed under stage "rollback"
        # (run_job), so that alone can't tell it apart from a plain rollback
        # approval -- _job_kind in the stored body says which it really was.
        kind = a["body"].get("_job_kind") or ("execute" if a["stage"] in ("import", "precheck") else a["stage"])
        body = dict(a["body"], confirm=True)
        body.pop("_job_kind", None)
        if kind == "execute":
            body["stage"] = a["stage"]
        prev = getattr(CTX, "user", None)
        CTX.user = {"name": "{} (approved by {})".format(a["requested_by"], a["decided_by"]), "role": "operator"}
        try:
            job = getattr(self, "_job_" + kind)(body)
        finally:
            CTX.user = prev
        with self.lock:
            access.consume(self.store, a["id"], a["stage"], job.id)
        return job

    def approval_cancel(self, q, body, aid: str) -> Dict[str, Any]:
        with self.lock:
            a = access.get(self.store, int(aid))
            if a["requested_by"] != self._actor() and not access.allows(current_user()["role"], "admin"):
                raise ApiError(403, "only the requester or an admin can withdraw a request")
            access.cancel(self.store, int(aid), self._actor())
            a = access.get(self.store, int(aid))
            sch.on_approval(self.store, a)
        return {"approval": a}

    # ================================================================ schedules
    def schedules(self, q, body) -> Dict[str, Any]:
        with self.lock:
            rows = sch.list_schedules(self.store)
        return {"schedules": rows, "now": sch.iso(sch.now_utc()),
                "scheduler": bool(self._scheduler and self._scheduler.is_alive())}

    def _fit(self, stage_name: str, body: Dict[str, Any]) -> Dict[str, Any]:
        with self.lock:
            engine = self._engine(self._exec_cfg(body))
            per_ns: Dict[str, int] = {}
            for w, _n in service.eligible_by_wave(engine, stage_name, _list(body.get("waves"), int),
                                                  folders=_list(body.get("folders"))):
                for vm in engine.eligible(stage_name, w, folders=_list(body.get("folders"))):
                    per_ns[vm["namespace"]] = per_ns.get(vm["namespace"], 0) + 1
            return est.estimate(self.store, engine.cfg, stage_name, per_ns)

    def schedule_fit(self, q, body) -> Dict[str, Any]:
        stage_name = _stage(body.get("stage"))
        eta = self._fit(stage_name, body)
        out = {"estimate": eta}
        if body.get("start_at") and body.get("end_at"):
            span = (sch.parse_when(body["end_at"]) - sch.parse_when(body["start_at"])).total_seconds()
            out.update(window_seconds=span, fits=eta["seconds"] <= span)
        return out

    def schedule_create(self, q, body) -> Dict[str, Any]:
        stage_name = _stage(body.get("stage"))
        try:
            start, end = sch.parse_when(body.get("start_at", "")), sch.parse_when(body.get("end_at", ""))
        except sch.ScheduleError as exc:
            raise ApiError(400, str(exc))
        self._exec_cfg(body)            # validate batch size / parallel overrides now
        needs = access.needs_approval(self.cfg, stage_name, body)
        with self.lock:
            try:
                s_ = sch.create(self.store, stage_name, body, start, end, self._actor(), needs_approval=needs)
            except sch.ScheduleError as exc:
                raise ApiError(400, str(exc)) from None
            if needs:
                a = access.request(self.store, stage_name, dict(body, stage=stage_name), self._actor(),
                                   schedule_id=s_["id"])
                s_ = sch.mark(self.store, s_["id"], sch.AWAITING, approval_id=a["id"])
        if needs:
            service.notifier(self.cfg)("approval_requested", "Approval #{} requested".format(s_["approval_id"]),
                                       "Change window #{}: {}".format(s_["id"], access.summarize(stage_name, body)),
                                       {"by": self._actor()})
        return {"schedule": s_, "fit": self.schedule_fit(q, dict(body, start_at=s_["start_at"], end_at=s_["end_at"]))}

    def schedule_cancel(self, q, body, sid: str) -> Dict[str, Any]:
        with self.lock:
            try:
                return {"schedule": sch.cancel(self.store, int(sid), self._actor())}
            except sch.ScheduleError as exc:
                raise ApiError(409, str(exc))

    def scheduler_tick(self) -> Optional[Job]:
        """Start whatever window is due (one at a time); mark missed ones. Returns a started job."""
        with self.lock:
            missed = sch.sweep_missed(self.store)
            due = sch.due(self.store)
        for m in missed:
            service.notifier(self.cfg)("schedule_missed", "Change window #{} missed".format(m["id"]),
                                       m["message"] or "")
        if not due or self.jobs.active is not None:
            return None
        s_ = due[0]
        with self.lock:
            sch.mark(self.store, s_["id"], sch.RUNNING)     # before the job: no tick may start it twice

        def run(job: Job) -> Dict[str, Any]:
            try:
                with self._job_workspace(job) as ws:
                    result = service.run_schedule(ws, s_, job.log, on_stop=job.on_stop)
            except Exception as exc:
                with self.lock:
                    if sch.get(self.store, s_["id"])["state"] == sch.RUNNING:
                        sch.mark(self.store, s_["id"], sch.FAILED, str(exc)[:500])
                raise
            status = STOPPED if result["schedule_state"] == sch.STOPPED else (
                WARNING if result.get("failed") or result.get("halted") else None)
            return dict(result, status=status)

        prev = getattr(CTX, "user", None)
        CTX.user = {"name": "scheduler (window #{} by {})".format(s_["id"], s_["created_by"]), "role": "operator"}
        try:
            job = self._start("schedule", "Change window #{}: {}".format(s_["id"], s_["stage"]),
                              {"schedule": s_["id"]}, run, stoppable=True,
                              lock=self._lock_for("change window #{}".format(s_["id"])))
        except Exception:  # noqa: BLE001 -- busy (a CLI run holds the workspace): retry next tick
            with self.lock:
                sch.mark(self.store, s_["id"], sch.SCHEDULED, "waiting: the workspace was busy")
            return None
        finally:
            CTX.user = prev
        with self.lock:
            self.store.conn.execute("UPDATE schedules SET job_id=? WHERE id=?", (job.id, s_["id"]))
            self.store.conn.commit()
        return job

    def start_scheduler(self, interval: float = 15.0) -> None:
        def loop() -> None:
            while not self._scheduler_stop.wait(interval):
                try:
                    self.scheduler_tick()
                except Exception:  # noqa: BLE001 -- keep the scheduler alive
                    pass
        self._scheduler = threading.Thread(target=loop, name="scheduler", daemon=True)
        self._scheduler.start()

    # ================================================================ settings & users
    def settings_get(self, q, body) -> Dict[str, Any]:
        with self.lock:
            rows = settings_mod.describe(self.file_cfg, self.store)
            channels = self.cfg.notify
        return {"settings": rows, "notify": channels, "events": notify_mod.EVENTS,
                "types": notify_mod.TYPES, "me": current_user()}

    def settings_put(self, q, body) -> Dict[str, Any]:
        changes = body.get("changes")
        if not isinstance(changes, dict):
            raise ApiError(400, "send {\"changes\": {key: value or null}}")
        with self.lock:
            try:
                settings_mod.update(self.store, changes, self._actor())
            except (ConfigError, ValueError) as exc:
                raise ApiError(400, str(exc)) from None
        self.cfg = self._effective_cfg()
        return self.settings_get(q, {})

    def notify_test(self, q, body) -> Dict[str, Any]:
        try:
            channels = notify_mod.validate(body.get("channels") if body.get("channels") is not None
                                           else self.cfg.notify)
        except ValueError as exc:
            raise ApiError(400, str(exc))
        results = []

        def record(level, message):
            results.append({"level": level, "message": message})
        notify_mod.send(channels, "test", "Test from the vcfa-import console",
                        "If you can read this, notifications reach you.", {"sent by": self._actor()},
                        {"context": self.cfg.context}, record=record, wait=True)
        return {"results": results}

    def users_list(self, q, body) -> Dict[str, Any]:
        with self.lock:
            return {"users": access.list_users(self.store), "roles": list(access.ROLES)}

    def users_add(self, q, body) -> Dict[str, Any]:
        password = body.get("password")
        if password is not None and not isinstance(password, str):
            raise ApiError(400, "password must be text")
        try:
            pw_hash = access.hash_password(password) if password else None     # slow: before the lock
        except access.AccessError as exc:
            raise ApiError(400, str(exc))
        with self.lock:
            try:
                token = access.create_user(self.store, str(body.get("name") or ""), str(body.get("role") or ""),
                                           self._actor(), pw_hash=pw_hash)
            except access.AccessError as exc:
                raise ApiError(400, str(exc)) from None
            if password:
                self.sessions.end_user(str(body.get("name")).strip())
        return {"name": body.get("name"), "token": token}

    def users_password(self, q, body, name: str) -> Dict[str, Any]:
        """An admin sets (or resets) someone's password; that user is signed out everywhere."""
        password = body.get("password")
        if not isinstance(password, str):
            raise ApiError(400, "password is required")
        try:
            pw_hash = access.hash_password(password)
        except access.AccessError as exc:
            raise ApiError(400, str(exc))
        with self.lock:
            try:
                access.set_password(self.store, name, password, self._actor(), pw_hash=pw_hash)
            except access.AccessError as exc:
                raise ApiError(400 if "password" in str(exc) else 404, str(exc))
            self.sessions.end_user(name)
            return {"users": access.list_users(self.store)}

    # ----------------------------------------------------------- sign-in
    def login(self, q, body) -> Dict[str, Any]:
        """Open to anyone: a name and password in, a session token out (sent as X-VCFA-Token)."""
        name, password = body.get("name"), body.get("password")
        if not isinstance(name, str) or not isinstance(password, str) or not name.strip() or not password:
            raise ApiError(400, "name and password are required")
        if len(name) > 64 or len(password) > access.PASSWORD_MAX:
            raise ApiError(401, "wrong name or password")
        client = getattr(CTX, "client", None) or "?"
        try:
            got = access.login(self.store, self.lock, self.sessions, name, password, client)
        except access.LoginThrottled as exc:
            raise ApiError(429, str(exc))
        except access.LoginDenied as exc:
            raise ApiError(401, str(exc))
        return {"token": got["session"], "user": {"name": got["name"], "role": got["role"]}}

    def logout(self, q, body) -> Dict[str, Any]:
        token = getattr(CTX, "token", None)
        if token:
            self.sessions.end(token)
        return {"ok": True}

    def password_change(self, q, body) -> Dict[str, Any]:
        """Change your own password. Needs the current one; other sign-ins of yours end."""
        user = current_user()
        current, new = body.get("current"), body.get("password")
        if not isinstance(current, str) or not isinstance(new, str):
            raise ApiError(400, "current and new password are required")
        with self.lock:
            row = access.user_row(self.store, user["name"])
        if row is None or not row["password_hash"]:
            raise ApiError(400, "this sign-in has no password; ask an admin to set one")
        if self.sessions.throttled(user["name"], "?"):
            raise ApiError(429, "too many failed attempts; wait a few minutes")
        if not access.verify_password(row["password_hash"], current):
            self.sessions.fail(user["name"], "?")
            raise ApiError(401, "the current password is wrong")
        try:
            pw_hash = access.hash_password(new)
        except access.AccessError as exc:
            raise ApiError(400, str(exc))
        with self.lock:
            try:
                access.set_password(self.store, user["name"], new, user["name"], pw_hash=pw_hash)
            except access.AccessError as exc:
                raise ApiError(400, str(exc)) from None
        self.sessions.end_user(user["name"], keep=getattr(CTX, "token", None))
        return {"ok": True}

    def users_toggle(self, q, body, name: str, action: str) -> Dict[str, Any]:
        with self.lock:
            try:
                access.set_disabled(self.store, name, action == "disable", self._actor())
            except access.AccessError as exc:
                raise ApiError(404, str(exc))
            return {"users": access.list_users(self.store)}



def _local_now() -> str:
    import time
    return time.strftime("%Y-%m-%d %H:%M:%S")


# (method, path regex, handler name). Named groups become keyword arguments.
ROUTES: List[Tuple[str, "re.Pattern[str]", str]] = [
    (m, re.compile("^" + p + "$"), h) for m, p, h in [
        ("GET", r"/api/info", "info"),
        ("GET", r"/api/pulse", "pulse"),
        ("GET", r"/api/overview", "overview"),
        ("GET", r"/api/eligibility", "eligibility"),
        ("GET", r"/api/discovered", "discovered"),
        ("GET", r"/api/folders", "folders"),
        ("POST", r"/api/select", "select"),
        ("POST", r"/api/select/clear", "select_clear"),
        ("GET", r"/api/maps", "maps_get"),
        ("PUT", r"/api/maps", "maps_put"),
        ("POST", r"/api/stage/preview", "stage_preview"),
        ("POST", r"/api/stage", "stage_commit"),
        ("GET", r"/api/vms", "vms"),
        ("POST", r"/api/vms/wave", "vms_wave"),
        ("POST", r"/api/vms/skip", "vms_skip"),
        ("POST", r"/api/vms/retry", "vms_retry"),
        ("GET", r"/api/vms/(?P<moref>[^/]+)", "vm_detail"),
        ("POST", r"/api/waves/swap", "waves_swap"),
        ("GET", r"/api/waves", "waves"),
        ("POST", r"/api/waves/info", "waves_info"),
        ("GET", r"/api/batches", "batches"),
        ("GET", r"/api/batches/(?P<ns>[^/]+)/(?P<name>[^/]+)", "batch_detail"),
        ("POST", r"/api/execute/preview", "execute_preview"),
        ("POST", r"/api/rollback/preview", "rollback_preview"),
        ("POST", r"/api/release_rollback/preview", "release_rollback_preview"),
        ("POST", r"/api/abandon/preview", "abandon_preview"),
        ("GET", r"/api/triage", "triage"),
        ("GET", r"/api/activity", "activity"),
        ("GET", r"/api/events", "events"),
        ("GET", r"/api/transitions", "transitions"),
        ("GET", r"/api/jobs", "jobs_list"),
        ("GET", r"/api/jobs/(?P<job_id>[\w.-]+)", "job"),
        ("POST", r"/api/jobs/(?P<job_id>[\w.-]+)/stop", "job_stop"),
        ("POST", r"/api/run/(?P<kind>discover|catalog|preflight|execute|refresh|watch|commit|rollback|"
                 r"release_rollback|abandon|cleanup|verify|migrate_connect|migrate_inventory|migrate_targets|"
                 r"migrate_check|migrate_run|migrate_reconcile|migrate_verify)", "run_job"),
        ("GET", r"/api/migrate", "migrate_overview"),
        ("POST", r"/api/migrate/thumbprint", "migrate_thumbprint"),
        ("GET", r"/api/migrate/estimate", "migrate_estimate"),
        ("PUT", r"/api/migrate/pgmap", "migrate_pgmap_put"),
        ("POST", r"/api/migrate/select", "migrate_select"),
        ("PUT", r"/api/migrate/landing", "migrate_landing_put"),
        ("POST", r"/api/migrate/wave", "migrate_wave"),
        ("POST", r"/api/migrate/place", "migrate_place"),
        ("POST", r"/api/migrate/skip", "migrate_skip"),
        ("POST", r"/api/migrate/retry", "migrate_retry"),
        ("GET", r"/api/reset", "reset_preview"),
        ("POST", r"/api/reset", "reset_run"),
        ("GET", r"/api/me", "me"),
        ("GET", r"/api/legal", "legal_status"),
        ("POST", r"/api/legal/accept", "legal_accept"),
        ("GET", r"/api/docs/(?P<name>[a-z]+)", "docs"),
        ("GET", r"/api/cluster/namespaces", "cluster_namespaces"),
        ("GET", r"/api/cluster/subnets", "cluster_subnets"),
        ("GET", r"/api/vcenter/portgroups", "vcenter_portgroups"),
        ("POST", r"/api/vcenter/auth/save", "vcenter_auth_save"),
        ("POST", r"/api/vcenter/auth/forget", "vcenter_auth_forget"),
        ("GET", r"/api/readiness", "readiness_summary"),
        ("GET", r"/api/apps", "apps"),
        ("GET", r"/api/approvals", "approvals"),
        ("POST", r"/api/approvals/(?P<aid>\d+)/decide", "approval_decide"),
        ("POST", r"/api/approvals/(?P<aid>\d+)/cancel", "approval_cancel"),
        ("GET", r"/api/schedules", "schedules"),
        ("POST", r"/api/schedules", "schedule_create"),
        ("POST", r"/api/schedules/fit", "schedule_fit"),
        ("POST", r"/api/schedules/(?P<sid>\d+)/cancel", "schedule_cancel"),
        ("GET", r"/api/settings", "settings_get"),
        ("PUT", r"/api/settings", "settings_put"),
        ("POST", r"/api/settings/notify-test", "notify_test"),
        ("GET", r"/api/users", "users_list"),
        ("POST", r"/api/users", "users_add"),
        ("POST", r"/api/users/(?P<name>[\w.@-]+)/(?P<action>disable|enable)", "users_toggle"),
        ("POST", r"/api/users/(?P<name>[\w.@-]+)/password", "users_password"),
        ("POST", r"/api/login", "login"),
        ("POST", r"/api/logout", "logout"),
        ("POST", r"/api/password", "password_change"),
        ("GET", r"/api/export/(?P<name>tracker\.csv|transitions\.csv|ledger\.jsonl|report\.html)",
         "export"),
    ]
]

# Errors that are the user's to fix, reported as 400 rather than 500.
from ..xvc import XvcError as _XvcError  # noqa: E402
USER_ERRORS = (SelectionError, ValueError, VCenterError, sch.ScheduleError, _XvcError, st.MigrationLocked)
# Who may call what: GETs need a viewer, other calls an operator, these an admin.
ADMIN_HANDLERS = {"settings_put", "notify_test", "users_list", "users_add", "users_toggle", "users_password",
                  "reset_preview", "reset_run", "vcenter_auth_save", "vcenter_auth_forget"}
# The one call that needs no token: it is how a person gets one.
PRE_AUTH = {"login"}
FORBIDDEN_ERRORS = (access.AccessError,)
# The only calls allowed before a console user has accepted the terms of use (the rest get 451),
# and the one change any role may make: accepting them.
LEGAL_OPEN = {"legal_status", "legal_accept", "docs", "me", "logout"}
ANY_ROLE_HANDLERS = {"legal_accept", "logout", "password_change"}
# Errors meaning "not now": reported as 409 Conflict.
BUSY_ERRORS = (service.WorkspaceBusy,)
