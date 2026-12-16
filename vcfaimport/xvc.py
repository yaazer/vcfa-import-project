"""Cross-vCenter vMotion: move VMs from a legacy vSphere 8 vCenter onto the VCF vCenter this
workspace imports from, so the existing pipeline (discover -> select -> stage -> precheck ->
import) can take them into VCF Automation namespaces.

Separate SSO domains are assumed, so every move is an Advanced Cross vCenter vMotion: the
relocate is sent to the *source* vCenter with a ServiceLocator naming the target (its URL,
instance UUID, pinned certificate thumbprint and an account on it). Compute, storage and
network always change: the VM lands in a chosen cluster / resource pool / folder, every disk
on a chosen datastore with a chosen storage policy, every NIC on a mapped VCF portgroup.

Ground rules (CLAUDE.md, "Cross-vCenter vMotion"):
  - Fail closed. Anything unread or ambiguous is a hold record (eligibility.MIG_CAUSES), never
    a guess. vCenter's own CheckRelocate runs right before every submit; if it cannot run, the
    VM is held.
  - Storage is checked before (the planned policy must be one the destination namespace offers:
    the same `storage_policy_findings` the import gate uses) and after the move (actual
    datastores, NICs, identity, policy and live compliance on the landed VM).
  - Every state change goes through Store.set_mig_state. mig_migrating is written BEFORE the
    relocate is submitted. A task error alone never decides an outcome: the VM is looked for on
    both vCenters by instance UUID. Unknown stays mig_migrating. Nothing is submitted twice.
  - The ServiceLocator password is resolved at run time and only ever travels in the relocate
    body: never in state.db, the ledger, the log or an error message.

Everything about the VI/JSON wire format and vMotion's behaviour is assumed until observed on a
real vCenter -- see vijson.py and CLAUDE.md "Cross-vCenter facts to confirm".
"""

from __future__ import annotations

import fnmatch
import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from . import eligibility
from . import state as st
from .discovery import SelectionError, _map_rows, write_map_rows
from .folders import folder_matches
from .vcenter import (VCenterClient, VCenterError, normalize_server, storage_compliance_ok,
                      storage_compliance_reason, storage_policy_findings)
from .vijson import (VimClient, VimFault, cert_thumbprints, moref, moref_value, norm_thumbprint,
                     task_error)

ENV_SOURCE_SERVER = "VCFA_XVC_SOURCE"
ENV_SOURCE_USER = "VCFA_XVC_SOURCE_USER"
ENV_SOURCE_PASSWORD = "VCFA_XVC_SOURCE_PASSWORD"
ENV_LOCATOR_USER = "VCFA_XVC_LOCATOR_USER"
ENV_LOCATOR_PASSWORD = "VCFA_XVC_LOCATOR_PASSWORD"

META_SOURCE = "xvc_source"            # {server, user, instance_uuid, version, api_version, connected_at}
META_PIN = "xvc_target_pin"           # {server, instance_uuid, thumbprint, sha256, url, pinned_at}
META_CATALOG = "xvc_target_catalog"   # what `migrate targets` read from the VCF vCenter
META_LOCATOR_USER = "xvc_locator_user"

PG_MAP_COLUMNS = ["source_portgroup", "target_portgroup", "target_switch"]
PG_MAP_NAME = "xvc-portgroup-map.csv"
MIN_SOURCE_API = (8, 0, 1)            # VI/JSON exists from vSphere 8.0 Update 1
CHECK_TESTS = ["sourceTests", "hostTests", "resourcePoolTests", "datastoreTests", "networkTests"]
NIC_BACKING_DVPORT = "VirtualEthernetCardDistributedVirtualPortBackingInfo"
NIC_TYPES = ("VirtualVmxnet3", "VirtualVmxnet2", "VirtualVmxnet", "VirtualE1000", "VirtualE1000e",
             "VirtualPCNet32", "VirtualVmxnet3Vrdma", "VirtualSriovEthernetCard")


class XvcError(Exception):
    """Refused: wrong input, wrong vCenter, nothing to do. CLI exit 2, console 400."""


@dataclass
class Creds:
    server: str
    user: str
    password: str


# =============================================================================== credentials
def _password(server: str, user: str, env: str, what: str, prompt: bool) -> str:
    from . import secrets_store
    password = os.environ.get(env) or secrets_store.load(server, user) or ""
    if not password and prompt:
        import getpass
        import sys
        if sys.stdin and sys.stdin.isatty():
            password = getpass.getpass("Password for {}@{} ({}): ".format(user, server, what))
    if not password:
        raise XvcError("no password for {}@{} ({}): set {}, run `auth save --vcenter {} --user {}`, or run "
                       "interactively".format(user, server, what, env, server, user))
    return password


def source_creds(store: st.Store, server: Optional[str] = None, user: Optional[str] = None,
                 prompt: bool = True) -> Creds:
    """The legacy vCenter's account. Only this workspace's own registered source is ever used --
    never the machine-wide "last saved" account, never the target's VCFA_VC_* variables."""
    reg = store.get_meta(META_SOURCE) or {}
    server = server or os.environ.get(ENV_SOURCE_SERVER) or reg.get("server") or ""
    user = user or os.environ.get(ENV_SOURCE_USER) or reg.get("user") or ""
    if not server or not user:
        raise XvcError("no source vCenter: pass --source and --source-user (or set {} / {})".format(
            ENV_SOURCE_SERVER, ENV_SOURCE_USER))
    if reg.get("server") and normalize_server(server) != normalize_server(reg["server"]):
        raise XvcError("this workspace moves VMs from {}; {} is a different vCenter. Use another workspace "
                       "for it (morefs are only unique within one vCenter)".format(reg["server"], server))
    return Creds(server, user, _password(server, user, ENV_SOURCE_PASSWORD, "source vCenter", prompt))


def target_creds(store: st.Store, server: Optional[str] = None, user: Optional[str] = None,
                 prompt: bool = True) -> Creds:
    """The VCF vCenter's account: the same one discovery uses, and only for this workspace's own
    VCF vCenter (meta "vcenter") when it has one."""
    from .vcenter import ENV_PASSWORD, ENV_SERVER, ENV_USER
    from . import service
    known = store.get_meta("vcenter")
    pin = store.get_meta(META_PIN) or {}
    hint = service.saved_credential_hint(store) if known else None
    server = server or os.environ.get(ENV_SERVER) or known or pin.get("server") or (hint[0] if hint else "")
    user = user or os.environ.get(ENV_USER) or store.get_meta("vcenter_user") or (hint[1] if hint else "")
    if not server or not user:
        raise XvcError("no VCF vCenter: pass --target and --target-user (or set {} / {}), or run `discover` first"
                       .format(ENV_SERVER, ENV_USER))
    for ref in (known, pin.get("server")):
        if ref and normalize_server(server) != normalize_server(ref):
            raise XvcError("this workspace's VCF vCenter is {}, not {}".format(ref, server))
    return Creds(server, user, _password(server, user, ENV_PASSWORD, "VCF vCenter", prompt))


def locator_creds(store: st.Store, target: Creds, user: Optional[str] = None, prompt: bool = True) -> Creds:
    """The account the source vCenter uses to log in to the VCF vCenter (ServiceLocator). Defaults
    to the VCF account itself; a dedicated one needs its own password."""
    user = user or os.environ.get(ENV_LOCATOR_USER) or store.get_meta(META_LOCATOR_USER) or target.user
    if user == target.user:
        return Creds(target.server, user, target.password)
    return Creds(target.server, user, _password(target.server, user, ENV_LOCATOR_PASSWORD,
                                                "VCF account for the move", prompt))


def _api_tuple(version: str) -> Tuple[int, ...]:
    out = []
    for part in str(version or "").split(".")[:3]:
        try:
            out.append(int(part))
        except ValueError:
            break
    return tuple(out)


# =============================================================================== connect
def connect(store: st.Store, src: Creds, tgt: Creds, *, accept_thumbprint: Optional[str] = None,
            locator_user: Optional[str] = None, insecure: bool = False, timeout: int = 60,
            log: Callable[[str], None] = print) -> Dict[str, Any]:
    """Register the legacy vCenter with this workspace and pin the VCF vCenter's certificate.

    Refused when source and target are the same vCenter, when the source is too old for VI/JSON,
    and -- until the operator has compared and accepted it -- when the target's thumbprint is
    not given. Reads the target catalog afterwards (`targets`)."""
    if normalize_server(src.server) == normalize_server(tgt.server):
        raise XvcError("the source and the VCF vCenter are the same server ({})".format(src.server))
    known = store.get_meta("vcenter")
    if known and normalize_server(known) == normalize_server(src.server):
        raise XvcError("{} is this workspace's VCF vCenter (discover reads it); it cannot also be the source"
                       .format(src.server))
    svim = VimClient(src.server, src.user, src.password, insecure=insecure, timeout=timeout, log=log)
    tvim = VimClient(tgt.server, tgt.user, tgt.password, insecure=insecure, timeout=timeout, log=log)
    try:
        svim.connect()
        api = svim.about.get("apiVersion") or svim.about.get("version") or ""
        if _api_tuple(api) < MIN_SOURCE_API:
            raise XvcError("{} reports API {}: cross-vCenter moves need vSphere 8.0 Update 1 or later (VI/JSON)"
                           .format(src.server, api or "unknown"))
        tvim.connect()
        if not tvim.instance_uuid:
            raise XvcError("{} did not report its instance UUID; cannot build a ServiceLocator".format(tgt.server))
        if svim.instance_uuid and svim.instance_uuid == tvim.instance_uuid:
            raise XvcError("{} and {} are the same vCenter (same instance UUID)".format(src.server, tgt.server))
        thumbs = cert_thumbprints(tgt.server)
        if thumbs:
            if not accept_thumbprint:
                raise XvcError("the VCF vCenter {} presents certificate thumbprint\n  SHA-1   {}\n  SHA-256 {}\n"
                               "Compare it with the one vCenter shows, then run again with --accept-thumbprint {}"
                               .format(tgt.server, thumbs["sha1"], thumbs["sha256"], thumbs["sha1"]))
            if norm_thumbprint(accept_thumbprint) not in (norm_thumbprint(thumbs["sha1"]),
                                                          norm_thumbprint(thumbs["sha256"])):
                raise XvcError("--accept-thumbprint does not match the certificate {} presents now ({})"
                               .format(tgt.server, thumbs["sha1"]))
            thumbprint, sha256 = thumbs["sha1"], thumbs["sha256"]
        else:
            # plain HTTP (the fakes): no certificate to read, so the given value is the pin
            if not accept_thumbprint:
                raise XvcError("{} has no TLS certificate to read; pass --accept-thumbprint".format(tgt.server))
            thumbprint, sha256 = accept_thumbprint.upper(), ""
        now = time.strftime("%Y-%m-%d %H:%M:%S")
        store.set_meta(META_SOURCE, {"server": src.server, "user": src.user, "instance_uuid": svim.instance_uuid,
                                     "version": svim.about.get("version"), "api_version": api,
                                     "build": svim.about.get("build"), "connected_at": now})
        store.set_meta(META_PIN, {"server": tgt.server, "instance_uuid": tvim.instance_uuid, "url": tvim.url,
                                  "thumbprint": thumbprint, "sha256": sha256, "pinned_at": now})
        store.set_meta(META_LOCATOR_USER, locator_user or tgt.user)
        store.log_event("cross-vCenter source {} registered; VCF vCenter {} pinned ({})".format(
            src.server, tgt.server, thumbprint))
        rest = VCenterClient(tgt.server, tgt.user, tgt.password, insecure=insecure, timeout=timeout, log=log)
        rest.connect()
        try:
            catalog = read_target_catalog(rest, tvim, log=log)
        finally:
            rest.close()
        catalog["server"] = tgt.server
        store.set_meta(META_CATALOG, catalog)
    finally:
        svim.close()
        tvim.close()
    return {"source": store.get_meta(META_SOURCE), "pin": store.get_meta(META_PIN), "catalog": catalog}


# =============================================================================== target catalog
def read_target_catalog(rest: VCenterClient, vim: VimClient, log: Callable[[str], None] = print) -> Dict[str, Any]:
    """Clusters (DRS, hosts, resource pools), VM folders, datastores (space, which hosts mount
    them), distributed portgroups (key, switch UUID, hosts) and storage policies. Any read that
    fails raises: a partial catalog would let placement trust what it never saw."""
    cat: Dict[str, Any] = {"clusters": {}, "hosts": {}, "pools": {}, "folders": {}, "datastores": {},
                           "portgroups": {}, "policies": {}, "read_at": time.strftime("%Y-%m-%d %H:%M:%S")}
    for c in rest.get("/vcenter/cluster") or []:
        cid = c.get("cluster")
        if not cid:
            continue
        hosts = rest.get("/vcenter/host", {"clusters": cid}) or []
        pools = rest.get("/vcenter/resource-pool", {"clusters": cid}) or []
        cat["clusters"][cid] = {"name": c.get("name", cid), "drs": bool(c.get("drs_enabled")),
                                "hosts": [h["host"] for h in hosts if h.get("host")],
                                "pools": [p["resource_pool"] for p in pools if p.get("resource_pool")]}
        for h in hosts:
            if h.get("host"):
                cat["hosts"][h["host"]] = {"name": h.get("name", h["host"]), "cluster": cid,
                                           "connection_state": h.get("connection_state", "")}
        for p in pools:
            if p.get("resource_pool"):
                cat["pools"][p["resource_pool"]] = {"name": p.get("name", ""), "cluster": cid}
    for node in rest.folder_tree():
        cat["folders"][node.folder_id] = {"path": node.path, "datacenter": node.datacenter}
    for d in rest.get("/vcenter/datastore") or []:
        if d.get("datastore"):
            cat["datastores"][d["datastore"]] = {"name": d.get("name", ""), "type": d.get("type", ""),
                                                 "free_gb": round((d.get("free_space") or 0) / 1024 ** 3, 1),
                                                 "capacity_gb": round((d.get("capacity") or 0) / 1024 ** 3, 1),
                                                 "hosts": []}
    for hid in cat["hosts"]:
        for d in rest.get("/vcenter/datastore", {"hosts": hid}) or []:
            if d.get("datastore") in cat["datastores"]:
                cat["datastores"][d["datastore"]]["hosts"].append(hid)
    switch_uuid: Dict[str, str] = {}
    switch_version: Dict[str, str] = {}
    for n in rest.get("/vcenter/network", {"types": "DISTRIBUTED_PORTGROUP"}) or []:
        pid = n.get("network")
        if not pid or n.get("type") != "DISTRIBUTED_PORTGROUP":
            continue
        config = vim.get("DistributedVirtualPortgroup", pid, "config") or {}
        dvs = moref_value(config.get("distributedVirtualSwitch"))
        if dvs and dvs not in switch_uuid:
            switch_uuid[dvs] = str(vim.get("VmwareDistributedVirtualSwitch", dvs, "uuid") or "")
        if dvs and dvs not in switch_version:
            sw = vim.get("VmwareDistributedVirtualSwitch", dvs, "config") or {}
            switch_version[dvs] = str((sw.get("productInfo") or {}).get("version") or "")
        cat["portgroups"][pid] = {"name": n.get("name", ""), "switch_version": switch_version.get(dvs or "", ""),
                                  "backing": str(config.get("backingType") or "standard"),
                                  "key": str(vim.get("DistributedVirtualPortgroup", pid, "key") or config.get("key") or ""),
                                  "switch": dvs or "", "switch_uuid": switch_uuid.get(dvs or "", ""),
                                  "hosts": [moref_value(h) for h in vim.get("DistributedVirtualPortgroup", pid, "host") or []
                                            if moref_value(h)]}
    for p in rest.get("/vcenter/storage/policies") or []:
        if p.get("policy"):
            cat["policies"][p["policy"]] = p.get("name") or p["policy"]
    log("read the VCF vCenter: {} cluster(s), {} host(s), {} folder(s), {} datastore(s), {} distributed "
        "portgroup(s), {} storage polic(ies)".format(len(cat["clusters"]), len(cat["hosts"]), len(cat["folders"]),
                                                    len(cat["datastores"]), len(cat["portgroups"]), len(cat["policies"])))
    return cat


def catalog_lines(cat: Dict[str, Any]) -> List[str]:
    """`migrate targets`: what a VM can be placed on."""
    if not cat:
        return ["no VCF catalog read yet -- run `migrate connect` (or `migrate targets --refresh`)"]
    lines = ["VCF vCenter {} (read {})".format(cat.get("server", "?"), cat.get("read_at", "?")), "", "clusters:"]
    for cid, c in sorted(cat["clusters"].items(), key=lambda kv: kv[1]["name"]):
        lines.append("  {}  DRS {}".format(c["name"], "on" if c["drs"] else "OFF (pick --host)"))
        lines.append("    hosts: " + (", ".join("{} ({})".format(cat["hosts"][h]["name"],
                                                                  cat["hosts"][h]["connection_state"].lower() or "?")
                                                  for h in c["hosts"]) or "none"))
        lines.append("    resource pools: " + (", ".join(cat["pools"][p]["name"] for p in c["pools"]) or "none"))
    lines += ["", "VM folders:"]
    lines += ["  " + (f["path"] or "(datacenter root)") for f in sorted(cat["folders"].values(), key=lambda f: f["path"])]
    lines += ["", "datastores:"]
    for d in sorted(cat["datastores"].values(), key=lambda d: d["name"]):
        lines.append("  {:<24} {:<6} {:>8} GB free of {:>8}  on {}".format(
            d["name"], d["type"], d["free_gb"], d["capacity_gb"],
            ", ".join(cat["hosts"].get(h, {}).get("name", h) for h in d["hosts"]) or "no host"))
    lines += ["", "distributed portgroups:"]
    lines += ["  " + p["name"] for p in sorted(cat["portgroups"].values(), key=lambda p: p["name"])]
    lines += ["", "storage policies:"]
    lines += ["  " + n for n in sorted(cat["policies"].values())]
    return lines


# =============================================================================== placement
def _by_name(items: Dict[str, Dict[str, Any]], value: str, what: str, key: str = "name") -> str:
    """The id of the one item whose id or name is `value`; SelectionError when none or several."""
    if value in items:
        return value
    hits = [i for i, it in items.items() if str(it.get(key, "")).lower() == value.lower()]
    if not hits:
        raise SelectionError("no {} named '{}' on the VCF vCenter (see `migrate targets`)".format(what, value))
    if len(hits) > 1:
        raise SelectionError("{} '{}' is ambiguous ({}); give its id instead".format(what, value, ", ".join(hits)))
    return hits[0]


def resolve_placement(cat: Dict[str, Any], *, cluster: str, vm_folder: str, datastore: str, policy: str,
                      pool: Optional[str] = None, host: Optional[str] = None) -> Dict[str, Any]:
    """Names (or ids) -> a placement, every object resolved against the cached catalog."""
    if not cat:
        raise SelectionError("no VCF catalog yet -- run `migrate connect` first")
    for label, val in (("--cluster", cluster), ("--vm-folder", vm_folder), ("--datastore", datastore),
                       ("--policy", policy)):
        if val is None or not str(val).strip():
            raise SelectionError("{} is required".format(label))
    cid = _by_name(cat["clusters"], cluster, "cluster")
    pools = {p: cat["pools"][p] for p in cat["clusters"][cid]["pools"] if p in cat["pools"]}
    pid = _by_name(pools, pool or "Resources", "resource pool in cluster {}".format(cat["clusters"][cid]["name"]))
    folder_norm = str(vm_folder).strip().strip("/")
    fid = _by_name(cat["folders"], folder_norm, "VM folder", key="path")
    hid = ""
    if host:
        hosts = {h: cat["hosts"][h] for h in cat["clusters"][cid]["hosts"] if h in cat["hosts"]}
        hid = _by_name(hosts, host, "host in cluster {}".format(cat["clusters"][cid]["name"]))
    did = _by_name(cat["datastores"], datastore, "datastore")
    pol = _by_name({k: {"name": v} for k, v in cat["policies"].items()}, policy, "storage policy")
    return {"cluster": cat["clusters"][cid]["name"], "cluster_id": cid, "pool": pools[pid]["name"], "pool_id": pid,
            "folder": cat["folders"][fid]["path"], "folder_id": fid,
            "host": cat["hosts"][hid]["name"] if hid else "", "host_id": hid,
            "datastore": cat["datastores"][did]["name"], "datastore_id": did,
            "policy": cat["policies"][pol], "policy_id": pol}


# =============================================================================== portgroup map
def default_pg_map_path(cfg: Any) -> str:
    base = Path(cfg.source_path).parent if getattr(cfg, "source_path", None) else Path(cfg.workdir).expanduser()
    return str(base / PG_MAP_NAME)


def read_pg_map_rows(path: str) -> List[Dict[str, str]]:
    p = Path(path).expanduser()
    if not p.is_file():
        return []
    # _read_map_csv insists on a 'namespace' column (import maps); this map has none, so read it plainly
    import csv
    try:
        with p.open("r", encoding="utf-8-sig", newline="") as fh:
            reader = csv.DictReader(fh)
            fields = {(k or "").strip().lower(): k for k in (reader.fieldnames or [])}
            if "source_portgroup" not in fields or "target_portgroup" not in fields:
                raise SelectionError("{}: needs 'source_portgroup' and 'target_portgroup' columns".format(p))
            return [{name: str(raw.get(orig) or "").strip() for name, orig in fields.items()} for raw in reader]
    except (UnicodeDecodeError, csv.Error) as exc:
        raise SelectionError("portgroup map ({}) is not a readable CSV: {}".format(p, exc))


def pg_map_from_rows(rows: Any, where: str = "portgroup map") -> Dict[str, Dict[str, str]]:
    out: Dict[str, Dict[str, str]] = {}
    for row in _map_rows(rows, where):
        src = str(row.get("source_portgroup") or "").strip()
        tgt = str(row.get("target_portgroup") or "").strip()
        if not src:
            continue
        if not tgt:
            raise SelectionError("{}: source portgroup '{}' has no target_portgroup".format(where, src))
        out[src] = {"target": tgt, "switch": str(row.get("target_switch") or "").strip()}
    return out


def write_pg_map(path: str, rows: Sequence[Dict[str, Any]]) -> int:
    pg_map_from_rows(rows)       # validate before writing
    return write_map_rows(path, PG_MAP_COLUMNS, rows)


def match_pg(name: str, mapping: Dict[str, Dict[str, str]]) -> Optional[Dict[str, str]]:
    if name in mapping:
        return mapping[name]
    low = (name or "").lower()
    for pattern, entry in mapping.items():
        if fnmatch.fnmatch(low, pattern.lower()):
            return entry
    return None


# =============================================================================== plan (source selection)
META_LAST_CHECK = "xvc_last_check"      # {mig id: [hold records]} from the last check or run

# namespace first: where a legacy VM is imported is decided before where it lands (user, 2026-12-16)
LANDING_COLUMNS = ["source_folder", "namespace", "cluster", "pool", "host", "vm_folder", "datastore", "policy", "mode"]
MODES = ("move", "clone")       # clone: shut the original down, cold-clone it across, keep it powered off
# Clone is the default (user, 2026-12-16): a cold copy sidesteps the live vMotion between VDS versions that failed in
# their lab (VDS 8.0 -> 9.0), and keeps the original as a fallback. A landing spot with no mode is a clone.
DEFAULT_MODE = "clone"
CLONE_MARKER = "vcfa.xvc.source"  # extraConfig key on a clone: the instance UUID of its original
LANDING_MAP_NAME = "xvc-landing-map.csv"


def _version_tuple(v: Optional[str]) -> Tuple[int, ...]:
    return _api_tuple(v or "")


def switch_versions(vim: VimClient, portgroup_ids: Sequence[str]) -> Dict[str, Dict[str, str]]:
    """{portgroup id: {"switch": dvs moref, "version": VDS version, "mtu": max MTU}} read over VI/JSON. A portgroup
    whose switch cannot be read is left out (unknown, never guessed)."""
    out: Dict[str, Dict[str, str]] = {}
    seen: Dict[str, Dict[str, str]] = {}
    for pg in portgroup_ids:
        try:
            dvs = moref_value((vim.get("DistributedVirtualPortgroup", pg, "config") or {}).get("distributedVirtualSwitch"))
            if not dvs:
                continue
            if dvs not in seen:
                cfg = vim.get("VmwareDistributedVirtualSwitch", dvs, "config") or {}
                seen[dvs] = {"switch": dvs, "version": str((cfg.get("productInfo") or {}).get("version") or ""),
                             "mtu": str(cfg.get("maxMtu") or "")}
            out[pg] = seen[dvs]
        except VCenterError:
            continue
    return out


def read_source_inventory(store: st.Store, src_rest: VCenterClient, src_server: str,
                          log: Callable[[str], None] = print,
                          src_vim: Optional[VimClient] = None) -> List[Dict[str, Any]]:
    """Discover on the legacy vCenter: read its VMs (REST, the same `discover` as the VCF side minus
    namespaces, tags and compliance) into `xvc_discovered`, keeping each VM's selection."""
    from .vcenter import discover
    vms = discover(src_rest, with_tools=True, with_placement=True, with_tags=False, with_namespaces=False,
                   with_subnets=False, with_storage_compliance=False, log=log)
    rows = [{"moref": v.moref, "name": v.name, "folder": v.folder or "", "cluster": v.cluster or "",
             "power_state": v.power_state, "cpu": v.cpu_count, "memory_mb": v.memory_mb,
             "tools": v.tools_status or "", "networks": sorted({n.network_name for n in v.nics if n.network_name}),
             "disks_gb": round(sum(float(d.get("capacity_gb") or 0) for d in (v.facts.get("disks") or {}).values()), 1),
             "instance_uuid": v.facts.get("instance_uuid", "")} for v in vms]
    out = store.upsert_xvc_discovered(src_server, rows)
    store.set_meta("xvc_discovered_at", time.strftime("%Y-%m-%d %H:%M:%S"))
    if src_vim is not None:
        # the legacy switches' versions, by portgroup name: Stage warns about a live vMotion across VDS versions
        nets = {n["name"]: n["id"] for n in src_rest.network_list() if n.get("type") == "DISTRIBUTED_PORTGROUP"}
        vers = switch_versions(src_vim, list(nets.values()))
        store.set_meta("xvc_source_switches", {name: vers[pid] for name, pid in nets.items() if pid in vers})
    log("read {} VM(s) from the legacy vCenter {} ({} selected)".format(len(rows), src_server, out["selected"]))
    return rows


def _registered_source(store: st.Store) -> str:
    src = (store.get_meta(META_SOURCE) or {}).get("server")
    if not src:
        raise XvcError("no legacy vCenter connected -- connect it on Discover first (or `migrate connect`)")
    return src


def select_legacy(store: st.Store, *, folders: Sequence[str] = (), names: Sequence[str] = (),
                  morefs: Sequence[str] = (), selected: bool = True,
                  log: Callable[[str], None] = print) -> Dict[str, Any]:
    """Select: tick (or untick) legacy VMs to move. Nothing is planned until Stage."""
    if not (folders or names or morefs):
        raise XvcError("say which legacy VMs: a folder, a name or a moref")
    src = _registered_source(store)
    inv = store.query_xvc_discovered(src_vc=src)
    if not inv:
        raise XvcError("the legacy vCenter's VMs have not been read yet (Discover)")
    chosen = [v["moref"] for v in inv if (morefs and v["moref"] in morefs)
              or (names and any(fnmatch.fnmatch(v["name"].lower(), n.lower()) for n in names))
              or (folders and folder_matches(v["folder"], list(folders)))]
    store.set_xvc_selected(src, chosen, selected)
    log("{} {} legacy VM(s)".format("selected" if selected else "unselected", len(chosen)))
    return {"matched": len(chosen), "selected": len(store.query_xvc_discovered(src_vc=src, selected=True))}


# ------------------------------------------------------------------------------- landing map
def default_landing_map_path(cfg: Any) -> str:
    base = Path(cfg.source_path).parent if getattr(cfg, "source_path", None) else Path(cfg.workdir).expanduser()
    return str(base / LANDING_MAP_NAME)


def read_landing_rows(path: str) -> List[Dict[str, str]]:
    p = Path(path).expanduser()
    if not p.is_file():
        return []
    import csv
    try:
        with p.open("r", encoding="utf-8-sig", newline="") as fh:
            reader = csv.DictReader(fh)
            fields = {(k or "").strip().lower(): k for k in (reader.fieldnames or [])}
            if "source_folder" not in fields:
                raise SelectionError("{}: needs a 'source_folder' column".format(p))
            return [{name: str(raw.get(orig) or "").strip() for name, orig in fields.items()} for raw in reader]
    except (UnicodeDecodeError, csv.Error) as exc:
        raise SelectionError("landing map ({}) is not a readable CSV: {}".format(p, exc))


def landing_from_rows(rows: Any, where: str = "landing map") -> Dict[str, Dict[str, str]]:
    """legacy folder (glob, subtree) -> where its VMs land. Every destination field but host is required."""
    out: Dict[str, Dict[str, str]] = {}
    for row in _map_rows(rows, where):
        folder = str(row.get("source_folder") or "").strip().strip("/")
        if not folder and not str(row.get("source_folder") or "").strip():
            continue
        entry = {c: str(row.get(c) or "").strip() for c in LANDING_COLUMNS[1:]}
        entry["mode"] = (entry.get("mode") or DEFAULT_MODE).lower()
        if entry["mode"] not in MODES:
            raise SelectionError("{}: '{}' mode must be move or clone, not {}".format(where, folder or "/", entry["mode"]))
        missing = [c for c in ("namespace", "cluster", "vm_folder", "datastore", "policy") if not entry[c]]
        if missing:
            raise SelectionError("{}: '{}' has no {}".format(where, folder or "/", ", ".join(missing)))
        out[folder] = entry
    return out


def write_landing_map(path: str, rows: Sequence[Dict[str, Any]]) -> int:
    landing_from_rows(rows)
    return write_map_rows(path, LANDING_COLUMNS, rows)


def match_landing(folder: str, mapping: Dict[str, Dict[str, str]]) -> Optional[Tuple[str, Dict[str, str]]]:
    """Most specific legacy folder wins (same rule as the folder map)."""
    best: Optional[Tuple[int, str, Dict[str, str]]] = None
    for pattern, entry in mapping.items():
        if pattern == "" or folder_matches(folder or "", [pattern]):
            score = len(pattern)
            if best is None or score > best[0]:
                best = (score, pattern, entry)
    return (best[1], best[2]) if best else None


def vds_finding(mode: str, powered_on: bool, src_version: str, tgt_version: str) -> Optional[Tuple[str, str]]:
    """(code, detail) for moving a VM between distributed switches of different versions, or None. A target switch older
    than the source blocks (vMotion only goes to the same or a newer VDS); a live move across versions warns, because
    that is what failed in the lab (VDS 8.0 -> 9.0) -- a clone or a powered-off move does not hand a running port over."""
    if not src_version or not tgt_version or src_version == tgt_version:
        return None
    if _version_tuple(tgt_version) < _version_tuple(src_version):
        return ("mig_vds_downgrade", "VDS {} -> {}".format(src_version, tgt_version))
    if mode == "move" and powered_on:
        return ("mig_vds_live", "live vMotion from VDS {} to VDS {}".format(src_version, tgt_version))
    return None


def stage_legacy(store: st.Store, landing: Dict[str, Dict[str, str]], folder_map: Dict[str, Any], *,
                 wave: Optional[int] = None, dry_run: bool = False,
                 pg_map: Optional[Dict[str, Dict[str, str]]] = None) -> Dict[str, Any]:
    """Stage: every selected legacy VM gets a migration record, its landing spot and the namespace it will import into
    (both from the landing map; a hand-placed VM falls back to the folder map on its landing folder -- never guessed)
    and its wave (`wave` when given,
    else the folder map's wave for the landing folder, else the record's own, else 1). VMs already moving or
    moved keep everything. Problems name the VMs that cannot move as staged."""
    from .discovery import match_folder_map
    src = (store.get_meta(META_SOURCE) or {}).get("server")
    if not src:
        return {"records": [], "problems": [], "staged": 0, "unlanded": {}}
    cat = store.get_meta(META_CATALOG) or {}
    existing = {r["src_moref"]: r for r in store.query_migrations() if r["src_vc"] == src}
    records, problems, unlanded, staged = [], [], {}, 0   # type: ignore[var-annotated]
    for vm in store.query_xvc_discovered(src_vc=src, selected=True):
        rec = existing.get(vm["moref"])
        locked = rec is not None and rec["state"] not in st.MIG_PLACEABLE_STATES
        hit = match_landing(vm["folder"], landing)
        placement, problem = (rec or {}).get("placement") or {}, ""
        if not locked:
            if hit:
                e = hit[1]
                try:
                    placement = resolve_placement(cat, cluster=e["cluster"], pool=e["pool"] or None, host=e["host"] or None,
                                                  vm_folder=e["vm_folder"], datastore=e["datastore"], policy=e["policy"])
                    placement["mode"] = e.get("mode") or DEFAULT_MODE
                except SelectionError as exc:
                    problem = "landing map entry '{}': {}".format(hit[0] or "/", exc)
                    placement = {}
            elif not placement:
                unlanded[vm["folder"] or "(root)"] = unlanded.get(vm["folder"] or "(root)", 0) + 1
                problem = "no landing spot for folder {}".format(vm["folder"] or "(root)")
        fm = match_folder_map(placement.get("folder", ""), folder_map) if placement and folder_map else None
        namespace = (hit[1].get("namespace") if hit and not locked else "") or ((rec or {}).get("namespace") if locked
                                                                                 else "") or (fm.namespace if fm else "")
        if not namespace and not problem:
            problem = "no destination namespace -- choose one under 'Where the legacy VMs land'"
        if placement and namespace and not problem and not locked:
            offered = ((store.get_meta("vc_storage_policies") or {}).get("namespaces") or {}).get(namespace)
            if offered is not None and placement.get("policy_id") not in offered:
                problem = "storage policy {} is not one namespace {} offers ({})".format(
                    placement.get("policy"), namespace,
                    ", ".join(sorted(cat.get("policies", {}).get(x, x) for x in offered)) or "none")
        warning = ""
        if pg_map is not None and not problem:
            unmapped = [n for n in vm.get("networks") or [] if match_pg(n, pg_map) is None]
            if unmapped:
                problem = "portgroup {} not mapped to a VCF portgroup".format(", ".join(unmapped))
            elif placement and not locked:
                src_sw = store.get_meta("xvc_source_switches") or {}
                for net in vm.get("networks") or []:
                    tgt = [p for p in (cat.get("portgroups") or {}).values()
                           if p.get("name", "").lower() == match_pg(net, pg_map)["target"].lower()]
                    f = vds_finding(placement.get("mode") or DEFAULT_MODE, vm.get("power_state") == "POWERED_ON",
                                    (src_sw.get(net) or {}).get("version", ""), tgt[0].get("switch_version", "") if tgt else "")
                    if f and f[0] == "mig_vds_downgrade":
                        problem = "the VCF switch is older than the legacy one ({}): vMotion cannot go that way".format(f[1])
                        break
                    if f:
                        warning = "{}: consider Clone (cold) for this VM".format(f[1])
        w = (rec or {}).get("wave") if locked else (wave or (fm.wave if fm and fm.wave else None)
                                                     or (rec or {}).get("wave") or 1)
        if problem:
            problems.append("{}: {}".format(vm["name"], problem))
        records.append({"moref": vm["moref"], "vm_name": vm["name"], "folder": vm["folder"], "wave": w,
                        "namespace": namespace if not locked else (rec or {}).get("namespace", ""),
                        "placement": placement, "state": (rec or {}).get("state") or "new", "locked": locked,
                        "problem": problem, "warning": warning})
        if dry_run or locked:
            continue
        mig, _created = store.upsert_migration(src, vm["moref"], vm["name"], vm.get("instance_uuid", ""), vm["folder"])
        store.set_mig_stage(mig["id"], placement, int(w), namespace)
        clear_holds(store, [mig["id"]], why="staged again")
        staged += 1
    if staged and not dry_run:
        store.log_event("staged {} legacy VM(s) to move".format(staged))
    return {"records": records, "problems": problems, "staged": staged, "unlanded": unlanded}


def plan(store: st.Store, src_rest: VCenterClient, src_server: str, *, folders: Sequence[str] = (),
         names: Sequence[str] = (), morefs: Sequence[str] = (), landing: Optional[Dict[str, Dict[str, str]]] = None,
         folder_map: Optional[Dict[str, Any]] = None, log: Callable[[str], None] = print) -> Dict[str, Any]:
    """`migrate plan`: read the legacy inventory, select the matching VMs and stage them."""
    if not (folders or names or morefs):
        raise XvcError("say which VMs: --folder, --name or --moref")
    read_source_inventory(store, src_rest, src_server, log=log)
    sel = select_legacy(store, folders=folders, names=names, morefs=morefs, log=log)
    out = stage_legacy(store, landing or {}, folder_map or {})
    for p in out["problems"]:
        log("  ! " + p)
    log("{} legacy VM(s) staged to move".format(out["staged"]))
    return dict(sel, staged=out["staged"], problems=out["problems"])


def hand_off(store: st.Store, cfg: Any, trest: VCenterClient, *, folder_map: Dict[str, Any],
             network_map: Optional[Dict[str, Any]], ids: Optional[Sequence[int]] = None,
             log: Callable[[str], None] = print) -> Dict[str, Any]:
    """Landed and verified VMs join the import queue in their own wave: read just them on the VCF vCenter
    (no reconcile -- a partial pass removes nothing), select them with the namespace and wave staging gave
    them, and stage them like any other VM. Idempotent: a VM already handed off is left alone."""
    from .discovery import stage
    from .vcenter import discover
    recs = [r for r in store.query_migrations(states=[st.M_VERIFIED], ids=ids)
            if r.get("target_moref") and not r.get("handed_off_at")]
    if not recs:
        return {"handed_off": 0, "problems": []}
    known = store.get_meta("vcenter")
    if known and normalize_server(known) != normalize_server(trest.server):
        raise XvcError("this workspace discovers {}, not {}".format(known, trest.server))
    by_moref = {r["target_moref"]: r for r in recs}
    vms = discover(trest, only_morefs=list(by_moref), with_tools=True, with_tags=True, policy_namespaces=sorted(
        {r["namespace"] for r in recs if r["namespace"]}), log=log)
    found = {v.moref for v in vms}
    store.upsert_discovered(vms, fetched={"tools": True, "placement": True, "tags": True, "storage": True})
    if not known:
        store.set_meta("vcenter", trest.server)
    problems = ["{}: {} not found on the VCF vCenter".format(r["vm_name"], m) for m, r in by_moref.items()
                if m not in found]
    ready = [m for m in by_moref if m in found]
    for m in ready:
        r = by_moref[m]
        store.set_selected([m], True, namespace=r["namespace"] or None, wave=int(r["wave"] or 1))
    result = stage(store.query_discovered(morefs=ready), cfg, mapping=network_map, folder_mapping=folder_map)
    problems += result.problems
    staged = {rec.moref for rec in result.records}
    if result.records:
        store.sync_inventory(result.records)
    for m in ready:
        if m in staged:
            store.mark_handed_off(by_moref[m]["id"], m)
            log("  +  {} joined the import queue (wave {}, {})".format(by_moref[m]["vm_name"], by_moref[m]["wave"],
                                                                        by_moref[m]["namespace"]))
    for p in problems:
        log("  !  " + p)
    if staged:
        store.log_event("{} VM(s) moved from the legacy vCenter joined the import queue".format(len(staged)))
    return {"handed_off": len(staged), "problems": problems}


def clear_holds(store: st.Store, ids: Optional[Sequence[int]] = None, why: str = "") -> None:
    """Forget saved check results (all, or these records'): what they judged has changed -- a map, a staging,
    a placement -- so showing them would present a stale verdict as the current one."""
    snap = store.get_meta(META_LAST_CHECK) or {}
    if not snap.get("records"):
        return
    keep = {} if ids is None else {k: v for k, v in snap["records"].items() if k not in {str(i) for i in ids}}
    store.set_meta(META_LAST_CHECK, dict(snap, records=keep, cleared=why or snap.get("cleared", "")))


def save_holds(store: st.Store, holds: Dict[int, List[Dict[str, Any]]]) -> None:
    """Keep the latest hold records per migration (merged into the earlier ones) for the console."""
    snap = store.get_meta(META_LAST_CHECK) or {}
    recs = dict(snap.get("records") or {})
    for mig_id, hs in holds.items():
        recs[str(mig_id)] = hs
    store.set_meta(META_LAST_CHECK, {"at": time.strftime("%Y-%m-%d %H:%M:%S"), "records": recs})


def select_records(store: st.Store, *, ids: Sequence[int] = (), names: Sequence[str] = (),
                   folders: Sequence[str] = (), states: Optional[Sequence[str]] = None) -> List[Dict[str, Any]]:
    recs = store.query_migrations(states=states)
    if not (ids or names or folders):
        return recs
    out = []
    for r in recs:
        if (ids and r["id"] in ids) or (names and any(fnmatch.fnmatch(r["vm_name"].lower(), n.lower()) for n in names)) \
                or (folders and folder_matches(r["src_folder"] or "", list(folders))):
            out.append(r)
    return out


def place(store: st.Store, records: Sequence[Dict[str, Any]], placement: Dict[str, Any]) -> Tuple[int, List[str]]:
    """Give each record this placement. Records that already left the source are refused and named."""
    done, refused, changed = 0, [], []
    for r in records:
        try:
            store.set_mig_placement(r["id"], placement)
            done += 1
            changed.append(str(r["id"]))
        except st.MigrationLocked as exc:
            refused.append(str(exc))
    if changed:
        # the last check judged the old destination: forget it rather than show a stale verdict
        clear_holds(store, [int(i) for i in changed], why="placement changed")
    return done, refused


# =============================================================================== the mover
def _clone_spec(spec: Dict[str, Any]) -> Dict[str, Any]:
    """The CloneVM_Task spec without this tool's own bookkeeping keys (folder and name travel as arguments)."""
    return {k: v for k, v in spec.items() if not k.startswith("_") or k == "_typeName"}


def _hold(rec: Dict[str, Any], code: str, detail: str = "") -> Dict[str, Any]:
    h = eligibility.hold({"moref": rec["src_moref"], "vm_name": rec["vm_name"]}, code, detail)
    h["mig_id"] = rec["id"]
    h["level"] = eligibility.cause(code).get("level", "block")
    return h


class Migrator:
    """One session against both vCenters: prechecks, runs, follows and verifies moves."""

    def __init__(self, store: st.Store, cfg: Any, *, src: Creds, tgt: Creds, locator: Optional[Creds],
                 insecure: bool = False, timeout: int = 60, folder_map: Optional[Dict[str, Any]] = None,
                 network_map: Optional[Dict[str, Any]] = None, pg_map: Optional[Dict[str, Dict[str, str]]] = None,
                 log: Callable[[str], None] = print, sleep: Callable[[float], None] = time.sleep) -> None:
        self.store, self.cfg, self.log, self.sleep = store, cfg, log, sleep
        self.src_server = (store.get_meta(META_SOURCE) or {}).get("server") or src.server
        self.pin = store.get_meta(META_PIN) or {}
        self.cat = store.get_meta(META_CATALOG) or {}
        if not self.pin or not self.cat:
            raise XvcError("no source registered -- run `migrate connect` first")
        self.locator = locator
        self.folder_map = folder_map or {}
        self.network_map = network_map
        self.pg_map = pg_map or {}
        self.svim = VimClient(src.server, src.user, src.password, insecure=insecure, timeout=timeout, log=log)
        self.tvim = VimClient(tgt.server, tgt.user, tgt.password, insecure=insecure, timeout=timeout, log=log)
        self.srest = VCenterClient(src.server, src.user, src.password, insecure=insecure, timeout=timeout, log=log)
        self.trest = VCenterClient(tgt.server, tgt.user, tgt.password, insecure=insecure, timeout=timeout, log=log)
        self.target_server = tgt.server
        self.stopping = False
        self._session_holds: List[Tuple[str, str]] = []
        self._src_nets: Dict[str, str] = {}
        self._policy_names: Dict[str, str] = dict(self.cat.get("policies") or {})
        self._ns_offered: Dict[str, Optional[List[str]]] = {}
        self._in_flight: List[Dict[str, Any]] = []
        self.holds: Dict[int, List[Dict[str, Any]]] = {}
        self._queue: List[Dict[str, Any]] = []
        self.summary: Dict[str, Any] = {"submitted": 0, "landed": 0, "verified": 0, "post_failed": 0,
                                        "failed": 0, "held": 0, "unknown": 0}

    # ----------------------------------------------------------------- session
    def __enter__(self) -> "Migrator":
        self.open()
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def open(self) -> None:
        for client in (self.svim, self.tvim, self.srest, self.trest):
            client.connect()
        if self.tvim.instance_uuid != self.pin.get("instance_uuid"):
            raise XvcError("{} is not the VCF vCenter pinned at connect (instance UUID {} != {})".format(
                self.target_server, self.tvim.instance_uuid, self.pin.get("instance_uuid")))
        thumbs = cert_thumbprints(self.target_server)
        if thumbs and norm_thumbprint(thumbs["sha1"]) != norm_thumbprint(self.pin.get("thumbprint")):
            self._session_holds.append(("mig_thumbprint_changed", "now {}, pinned {}".format(
                thumbs["sha1"], self.pin.get("thumbprint"))))
        if self.locator is None:
            self._session_holds.append(("mig_locator_creds_missing", ""))
        self._src_nets = {n["id"]: n["name"] for n in self.srest.network_list()}

    def close(self) -> None:
        for client in (self.svim, self.tvim, self.srest, self.trest):
            try:
                client.close()
            except Exception:  # noqa: BLE001 - closing is best effort
                pass

    # ----------------------------------------------------------------- facts
    def _vm_facts(self, rec: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        moid = rec["src_moref"]
        cfg = self.svim.get("VirtualMachine", moid, "config")
        if not isinstance(cfg, dict):
            return None
        runtime = self.svim.get("VirtualMachine", moid, "runtime") or {}
        recent = self.svim.get("VirtualMachine", moid, "recentTask") or []
        busy = []
        for t in recent:
            tid = moref_value(t)
            info = self.svim.task_info(tid) if tid else None
            if info is None or str(info.get("state")) in ("queued", "running"):
                busy.append(tid or "?")
        return {"config": cfg, "runtime": runtime, "snapshot": self.svim.get("VirtualMachine", moid, "snapshot"),
                "busy_tasks": busy, "tools": self.srest.vm_tools(moid)}

    def _offered(self, namespace: str) -> Optional[List[str]]:
        if namespace not in self._ns_offered:
            live = self.trest.namespace_storage_policies(namespace)
            if live is None:
                snap = (self.store.get_meta("vc_storage_policies") or {}).get("namespaces") or {}
                live = snap.get(namespace)
            self._ns_offered[namespace] = live
        return self._ns_offered[namespace]

    def namespace_for(self, folder_path: str) -> str:
        from .discovery import match_folder_map
        hit = match_folder_map(folder_path or "", self.folder_map) if self.folder_map else None
        return hit.namespace if hit else ""

    # ----------------------------------------------------------------- prechecks + spec
    def prepare(self, rec: Dict[str, Any], run_check: bool = True) -> Tuple[Optional[Dict[str, Any]],
                                                                           Dict[str, Any], List[Dict[str, Any]]]:
        """(spec or None, plan summary, holds). The spec carries the ServiceLocator password: it is
        only ever handed to RelocateVM_Task / CheckRelocate_Task, never stored or logged."""
        holds = [_hold(rec, code, detail) for code, detail in self._session_holds]
        summary: Dict[str, Any] = {}
        p = rec.get("placement") or {}
        try:
            facts = self._vm_facts(rec)
        except VCenterError as exc:
            return None, summary, holds + [_hold(rec, "mig_facts_unread", str(exc)[:200])]
        if facts is None:
            return None, summary, holds + [_hold(rec, "mig_facts_unread", "the source vCenter has no VM {}".format(
                rec["src_moref"]))]
        cfg = facts["config"]
        devices = ((cfg.get("hardware") or {}).get("device")) or []
        holds += self._device_holds(rec, cfg, devices, facts)
        if not p:
            return None, summary, holds + [_hold(rec, "mig_no_placement")]
        cat = self.cat
        missing = [what for what, key, table in (("cluster", "cluster_id", "clusters"), ("pool", "pool_id", "pools"),
                                                  ("folder", "folder_id", "folders"),
                                                  ("datastore", "datastore_id", "datastores"))
                   if p.get(key) not in cat.get(table, {})]
        if p.get("host_id") and p["host_id"] not in cat.get("hosts", {}):
            missing.append("host")
        if p.get("policy_id") not in cat.get("policies", {}):
            missing.append("storage policy")
        if missing:
            return None, summary, holds + [_hold(rec, "mig_target_object_missing", ", ".join(missing))]
        cluster = cat["clusters"][p["cluster_id"]]
        chosen = [p["host_id"]] if p.get("host_id") else list(cluster["hosts"])
        if not p.get("host_id") and not cluster["drs"]:
            holds.append(_hold(rec, "mig_no_host_drs_off", cluster["name"]))
        if not any(str(cat["hosts"].get(h, {}).get("connection_state", "")).upper() == "CONNECTED" for h in chosen):
            holds.append(_hold(rec, "mig_host_unavailable", ", ".join(cat["hosts"].get(h, {}).get("name", h)
                                                                       for h in chosen) or "no host"))
        # ---- storage before the move
        ds = cat["datastores"][p["datastore_id"]]
        unmounted = [cat["hosts"].get(h, {}).get("name", h) for h in chosen if h not in ds["hosts"]]
        if unmounted:
            holds.append(_hold(rec, "mig_ds_not_mounted", "{} not on {}".format(ds["name"], ", ".join(unmounted))))
        disks = [d for d in devices if d.get("_typeName") == "VirtualDisk"]
        need_gb = sum(float(d.get("capacityInBytes") or 0) for d in disks) / 1024 ** 3
        headroom = 1 + max(0, int(getattr(self.cfg, "xvc_ds_headroom_pct", 10))) / 100.0
        if need_gb * headroom > float(ds.get("free_gb") or 0):
            holds.append(_hold(rec, "mig_ds_space", "needs {:.1f} GB (+{}%), {} has {} GB free".format(
                need_gb, int(round((headroom - 1) * 100)), ds["name"], ds.get("free_gb"))))
        compat = self._compatible(p["policy_id"], p["datastore_id"])
        if compat is not True:
            holds.append(_hold(rec, "mig_ds_policy_incompatible", "{} with {}: {}".format(
                p["policy"], ds["name"], "not compatible" if compat is False else "the VCF vCenter could not say")))
        namespace = rec.get("namespace") or self.namespace_for(p["folder"])
        disk_ids = [str(d.get("key")) for d in disks]
        if not namespace:
            holds.append(_hold(rec, "mig_no_namespace", "folder {}".format(p["folder"] or "(root)")))
        else:
            offered = self._offered(namespace)
            if offered is None:
                holds.append(_hold(rec, "mig_ns_policy_unread", namespace))
            else:
                planned = {"vm_home": p["policy_id"], "disks": {k: p["policy_id"] for k in disk_ids}}
                findings = [f for f in storage_policy_findings(planned, disk_ids, namespace, offered,
                                                               self._policy_names) if f["code"] != "offers"]
                if findings:
                    holds.append(_hold(rec, "mig_policy_not_offered", "{} (namespace {} offers {})".format(
                        "; ".join(f["text"] for f in findings), namespace,
                        ", ".join(sorted(self._policy_names.get(x, x) for x in offered)) or "none")))
        # ---- network: every NIC moves to a mapped VCF distributed portgroup
        changes, nic_plan = [], {}
        for nic in [d for d in devices if d.get("_typeName") in NIC_TYPES]:
            backing = nic.get("backing") or {}
            src_pg = ""
            if backing.get("_typeName") == NIC_BACKING_DVPORT:
                key = (backing.get("port") or {}).get("portgroupKey") or ""
                src_pg = self._src_nets.get(key, key)
            else:
                src_pg = backing.get("deviceName") or ""
            entry = match_pg(src_pg, self.pg_map)
            if entry is None:
                holds.append(_hold(rec, "mig_no_portgroup_map", "adapter {} on '{}'".format(nic.get("key"), src_pg)))
                continue
            pgs = {k: v for k, v in cat["portgroups"].items() if v["name"].lower() == entry["target"].lower()
                   and (not entry["switch"] or entry["switch"] in (v.get("switch"), v.get("switch_uuid")))}
            if len(pgs) != 1:
                holds.append(_hold(rec, "mig_target_object_missing", "portgroup '{}' ({})".format(
                    entry["target"], "not found" if not pgs else "on several switches: set target_switch")))
                continue
            pg_id, pg = next(iter(pgs.items()))
            if not pg.get("key") or not pg.get("switch_uuid"):
                holds.append(_hold(rec, "mig_target_pg_unreachable", "'{}' has no key or switch UUID".format(pg["name"])))
                continue
            off = [cat["hosts"].get(h, {}).get("name", h) for h in chosen if h not in pg.get("hosts", [])]
            if off:
                holds.append(_hold(rec, "mig_target_pg_unreachable", "'{}' not on {}".format(pg["name"], ", ".join(off))))
            if self.network_map is not None:
                from .discovery import _match_mapping
                if _match_mapping(pg["name"], self.network_map) is None:
                    holds.append(_hold(rec, "mig_pg_no_subnet", pg["name"]))
            src_key = (backing.get("port") or {}).get("portgroupKey") or ""
            if src_key and pg.get("switch_version"):
                src_ver = (switch_versions(self.svim, [src_key]).get(src_key) or {}).get("version", "")
                f = vds_finding(p.get("mode") or DEFAULT_MODE,
                                str((facts["runtime"] or {}).get("powerState")) == "poweredOn", src_ver, pg["switch_version"])
                if f:
                    holds.append(_hold(rec, f[0], f[1]))
            dev = dict(nic)
            dev["backing"] = {"_typeName": NIC_BACKING_DVPORT,
                              "port": {"switchUuid": pg["switch_uuid"], "portgroupKey": pg["key"]}}
            changes.append({"_typeName": "VirtualDeviceConfigSpec", "operation": "edit", "device": dev})
            nic_plan[str(nic.get("key"))] = {"from": src_pg, "to": pg["name"], "network": pg_id}
        # ---- conflicts on the VCF side
        uuid = cfg.get("instanceUuid") or rec.get("instance_uuid") or ""
        if not uuid:
            holds.append(_hold(rec, "mig_facts_unread", "no instance UUID"))
        else:
            try:
                there = self.tvim.find_vm_by_instance_uuid(uuid)
            except VCenterError as exc:
                holds.append(_hold(rec, "mig_check_failed", "could not ask the VCF vCenter: {}".format(str(exc)[:150])))
            else:
                if there:
                    holds.append(_hold(rec, "mig_uuid_on_target", there))
        try:
            same = [v for v in self.trest.get("/vcenter/vm", {"folders": p["folder_id"]}) or []
                    if str(v.get("name", "")).lower() == str(cfg.get("name") or rec["vm_name"]).lower()]
        except VCenterError as exc:
            holds.append(_hold(rec, "mig_check_failed", "could not list the destination folder: {}".format(str(exc)[:150])))
        else:
            if same:
                holds.append(_hold(rec, "mig_name_conflict", "{} in {}".format(same[0].get("vm"), p["folder"])))
        power = str((facts["runtime"] or {}).get("powerState") or "")
        mode = p.get("mode") or "move"
        if mode == "clone":
            holds.append(_hold(rec, "mig_clone", "the original is shut down for the copy and kept, powered off"))
            if power == "poweredOn" and "running" not in str(facts.get("tools") or "").lower():
                holds.append(_hold(rec, "mig_clone_no_tools", str(facts.get("tools") or "unknown")))
        summary = {"mode": mode, "folder_id": p["folder_id"], "cluster": p["cluster"], "pool": p["pool"], "folder": p["folder"], "host": p.get("host", ""),
                   "datastore": ds["name"], "datastore_id": p["datastore_id"], "policy": p["policy"],
                   "policy_id": p["policy_id"], "namespace": namespace, "disk_ids": disk_ids, "nics": nic_plan,
                   "power_state": power, "instance_uuid": uuid, "target_server": self.target_server,
                   "need_gb": round(need_gb, 1)}
        if eligibility.mig_blocking(holds) or self.locator is None:
            return None, summary, holds
        prof = [{"_typeName": "VirtualMachineDefinedProfileSpec", "profileId": p["policy_id"]}]
        spec: Dict[str, Any] = {
            "_typeName": "VirtualMachineRelocateSpec",
            "service": {"_typeName": "ServiceLocator", "instanceUuid": self.pin["instance_uuid"],
                        "url": self.pin.get("url") or self.tvim.url,
                        "credential": {"_typeName": "ServiceLocatorNamePassword", "username": self.locator.user,
                                       "password": self.locator.password},
                        "sslThumbprint": self.pin["thumbprint"]},
            "folder": moref("Folder", p["folder_id"]), "pool": moref("ResourcePool", p["pool_id"]),
            "datastore": moref("Datastore", p["datastore_id"]), "profile": prof,
            "disk": [{"_typeName": "VirtualMachineRelocateSpecDiskLocator", "diskId": d.get("key"),
                      "datastore": moref("Datastore", p["datastore_id"]), "profile": prof} for d in disks],
            "deviceChange": changes}
        if p.get("host_id"):
            spec["host"] = moref("HostSystem", p["host_id"])
        if mode == "clone":
            # the same landing, as a clone's location; the clone keeps its original's MACs (user, 2026-12-16), which is
            # safe only because the original never runs at the same time (it is shut down first and left off)
            for change in spec["deviceChange"]:
                change["device"] = dict(change["device"], addressType="manual")
            spec = {"_typeName": "VirtualMachineCloneSpec", "location": spec, "powerOn": False, "template": False,
                    "config": {"_typeName": "VirtualMachineConfigSpec", "extraConfig": [
                        {"_typeName": "OptionValue", "key": CLONE_MARKER, "value": uuid}]},
                    "_folder": p["folder_id"], "_name": cfg.get("name") or rec["vm_name"]}
        if run_check:
            holds += self._check_relocate(rec, spec)
            if eligibility.mig_blocking(holds):
                return None, summary, holds
        return spec, summary, holds

    def _device_holds(self, rec: Dict[str, Any], cfg: Dict[str, Any], devices: List[Dict[str, Any]],
                      facts: Dict[str, Any]) -> List[Dict[str, Any]]:
        out = []
        kinds = [d.get("_typeName", "") for d in devices]
        if cfg.get("keyId") or "VirtualTPM" in kinds:
            out.append(_hold(rec, "mig_encrypted", "vTPM" if "VirtualTPM" in kinds else "encrypted"))
        if cfg.get("ftInfo"):
            out.append(_hold(rec, "mig_ft"))
        if cfg.get("template"):
            out.append(_hold(rec, "mig_template"))
        if cfg.get("managedBy"):
            out.append(_hold(rec, "mig_managed_by", str((cfg["managedBy"] or {}).get("extensionKey") or "")))
        for d in devices:
            t, b = d.get("_typeName", ""), d.get("backing") or {}
            label = (d.get("deviceInfo") or {}).get("label") or "{} {}".format(t, d.get("key"))
            if t in ("VirtualPCIPassthrough", "VirtualSriovEthernetCard") or "Vgpu" in str(b.get("_typeName", "")):
                out.append(_hold(rec, "mig_passthrough", label))
            elif t == "VirtualUSB":
                out.append(_hold(rec, "mig_usb_host", label))
            elif t in ("VirtualCdrom", "VirtualFloppy") and (d.get("connectable") or {}).get("connected"):
                out.append(_hold(rec, "mig_host_media", label))
            elif t == "VirtualDisk":
                if "RawDiskMapping" in str(b.get("_typeName", "")) or "RawDisk" in str(b.get("_typeName", "")):
                    out.append(_hold(rec, "mig_rdm", label))
                if b.get("sharing") not in (None, "", "sharingNone"):
                    out.append(_hold(rec, "mig_shared_disk", "{} ({})".format(label, b.get("sharing"))))
            elif t.endswith("Controller") and d.get("sharedBus") not in (None, "", "noSharing"):
                out.append(_hold(rec, "mig_shared_disk", "{} bus sharing {}".format(label, d.get("sharedBus"))))
        if facts.get("busy_tasks"):
            out.append(_hold(rec, "mig_task_running", ", ".join(facts["busy_tasks"])))
        if facts.get("snapshot"):
            out.append(_hold(rec, "mig_snapshot"))
        if str((facts.get("runtime") or {}).get("powerState")) == "poweredOff":
            out.append(_hold(rec, "mig_powered_off"))
        elif "running" not in str(facts.get("tools") or "").lower():
            out.append(_hold(rec, "mig_tools_not_running", str(facts.get("tools") or "unknown")))
        return out

    def _compatible(self, policy_id: str, datastore_id: str) -> Optional[bool]:
        try:
            data = self.trest._request("POST", "/api/vcenter/storage/policies/{}?action=check-compatibility"
                                       .format(policy_id), body={"datastores": [datastore_id]})
        except VCenterError:
            return None
        if not isinstance(data, dict):
            return None
        ok = {str((d or {}).get("datastore")) for d in data.get("compatible_datastores") or []}
        bad = {str((d or {}).get("datastore")) for d in data.get("incompatible_datastores") or []}
        if datastore_id in ok:
            return True
        if datastore_id in bad:
            return False
        return None

    def _check_relocate(self, rec: Dict[str, Any], spec: Dict[str, Any]) -> List[Dict[str, Any]]:
        try:
            checker = moref_value(self.svim.content.get("vmProvisioningChecker"))
            if not checker:
                return [_hold(rec, "mig_check_failed", "the source vCenter has no provisioning checker")]
            if spec.get("_typeName") == "VirtualMachineCloneSpec":
                task = moref_value(self.svim.invoke("VirtualMachineProvisioningChecker", checker, "CheckClone_Task", {
                    "vm": moref("VirtualMachine", rec["src_moref"]), "folder": moref("Folder", spec["_folder"]),
                    "name": spec["_name"], "spec": _clone_spec(spec), "testType": CHECK_TESTS}))
            else:
                task = moref_value(self.svim.invoke("VirtualMachineProvisioningChecker", checker, "CheckRelocate_Task",
                                                    {"vm": moref("VirtualMachine", rec["src_moref"]), "spec": spec,
                                                     "testType": CHECK_TESTS}))
            info = self.svim.wait_task(task or "", poll=1.0, timeout=600, sleep=self.sleep)
        except VCenterError as exc:
            return [_hold(rec, "mig_check_failed", "the check could not run: {}".format(str(exc)[:200]))]
        if info.get("state") != "success":
            return [_hold(rec, "mig_check_failed", task_error(info) if info.get("state") == "error"
                          else "the check did not finish")]
        errors = []
        for result in info.get("result") or []:
            for err in (result or {}).get("error") or []:
                fault = (err.get("fault") or {}).get("_typeName", "") if isinstance(err, dict) else ""
                errors.append("{}{}".format(fault + ": " if fault else "", (err or {}).get("localizedMessage", "")))
        return [_hold(rec, "mig_check_failed", "; ".join(errors)[:400])] if errors else []

    # ----------------------------------------------------------------- where is it?
    def locate(self, rec: Dict[str, Any]) -> Tuple[Optional[bool], Optional[str]]:
        """(on source?, target moref or None). Either side unanswered -> (None, None)."""
        uuid = rec.get("instance_uuid") or (rec.get("plan") or {}).get("instance_uuid") or ""
        if not uuid:
            return None, None
        try:
            on_src = self.svim.find_vm_by_instance_uuid(uuid)
            on_tgt = self.tvim.find_vm_by_instance_uuid(uuid)
        except VCenterError:
            return None, None
        return bool(on_src), on_tgt

    def _settle(self, rec: Dict[str, Any], info: Optional[Dict[str, Any]]) -> str:
        """Decide a submitted move's outcome from where the VM actually is."""
        if (rec.get("plan") or {}).get("mode") == "clone":
            return self._clone_settle(rec, info)
        reason = task_error(info) if info and info.get("state") == "error" else (
            "the task is no longer known to the source vCenter" if info is None else "")
        on_src, on_tgt = self.locate(rec)
        if on_tgt and not on_src:
            rec = self.store.set_mig_state(rec["id"], st.M_LANDED, target_moref=on_tgt, target_vc=self.target_server,
                                           progress=100, message="on the VCF vCenter as {}".format(on_tgt))
            self.summary["landed"] += 1
            self.log("  >  {} landed as {}".format(rec["vm_name"], on_tgt))
            return self.post_check(rec)
        if on_src is True and not on_tgt:
            busy = []
            try:
                busy = [moref_value(t) for t in self.svim.get("VirtualMachine", rec["src_moref"], "recentTask") or []
                        if (self.svim.task_info(moref_value(t) or "") or {}).get("state") in ("queued", "running")]
            except VCenterError:
                busy = ["?"]
            if busy and info is None:
                self.store.set_mig_state(rec["id"], st.M_MIGRATING, task_moref=busy[0] or "",
                                         message="re-attached to running task {}".format(busy[0]))
                return st.M_MIGRATING
            self.store.set_mig_state(rec["id"], st.M_FAILED, message="still on the source: {}".format(
                reason or "the move did not complete"))
            self.summary["failed"] += 1
            self.log("  !  {} did not move: {}".format(rec["vm_name"], reason or "still on the source"))
            return st.M_FAILED
        where = ("on BOTH vCenters" if on_src and on_tgt else "on neither vCenter" if on_src is False and not on_tgt
                 else "could not be confirmed (a vCenter did not answer)")
        self.store.set_mig_state(rec["id"], st.M_MIGRATING, message="{}{}: check by hand, then `migrate reconcile`"
                                 .format(where, " -- " + reason if reason else ""))
        self.summary["unknown"] += 1
        self.log("  ?  {}: {}".format(rec["vm_name"], where))
        return st.M_MIGRATING

    # ----------------------------------------------------------------- after the move
    def _measure(self, rec: Dict[str, Any]) -> Dict[str, Any]:
        """Add the copy's duration, rate and (clone) downtime to the plan once, at landing."""
        p = dict(rec.get("plan") or {})
        if p.get("copy_min") is not None or not p.get("t_start"):
            return p
        now = time.time()
        begin = p.get("t_off") or p["t_start"]
        p["copy_min"] = round(max(0.0, now - begin) / 60.0, 2)
        if p.get("need_gb") and p["copy_min"] > 0:
            p["gb_per_min"] = round(float(p["need_gb"]) / p["copy_min"], 2)
        if p.get("mode") == "clone" and p.get("src_was_on") and p.get("t_off"):
            p["downtime_min"] = round(max(0.0, now - float(p["t_off"])) / 60.0, 2)
        p["parallel"] = len(self._in_flight) + 1
        return p

    def post_check(self, rec: Dict[str, Any], retries: Optional[int] = None,
                   retry_seconds: Optional[float] = None) -> str:
        """Check the landed VM against its plan over REST on the VCF vCenter. Datastore, NICs,
        identity, power and policy are pass/fail; compliance that is still OUT_OF_DATE / UNKNOWN after
        the retries leaves the VM mig_landed (unverified), never failed."""
        measured = self._measure(rec)
        if measured != (rec.get("plan") or {}):
            rec = self.store.set_mig_state(rec["id"], rec["state"], plan=measured)
        plan_ = rec.get("plan") or {}
        new = rec.get("target_moref") or ""
        retries = int(getattr(self.cfg, "xvc_compliance_retries", 6)) if retries is None else retries
        retry_seconds = float(getattr(self.cfg, "xvc_compliance_retry_seconds", 20)) if retry_seconds is None \
            else retry_seconds
        detail = self.trest.vm_detail(new) if new else None
        checks: List[Dict[str, Any]] = []

        def add(name: str, ok: Optional[bool], text: str) -> None:
            checks.append({"check": name, "ok": ok, "detail": text})
        if not detail:
            self.store.set_mig_state(rec["id"], st.M_LANDED, message="landed; the VCF vCenter did not return {} "
                                     "for checking -- `migrate verify` later".format(new or "its moref"))
            return st.M_LANDED
        if plan_.get("mode") == "clone":
            marker = self._clone_marker(new)
            add("identity", (marker == plan_.get("instance_uuid")) if marker is not None else None,
                "clone of {} (marker {})".format(rec["src_moref"], marker or "not read"))
        else:
            got_uuid = str((detail.get("identity") or {}).get("instance_uuid") or "")
            add("identity", got_uuid == plan_.get("instance_uuid") if got_uuid else None,
                "instance UUID {}".format(got_uuid or "not reported"))
        disks = detail.get("disks") or {}
        wrong_ds = []
        for key, d in disks.items():
            path = str(((d or {}).get("backing") or {}).get("vmdk_file") or "")
            ds = path[1:path.index("]")] if path.startswith("[") and "]" in path else ""
            if ds != plan_.get("datastore"):
                wrong_ds.append("disk {} on {}".format(key, ds or "?"))
        add("datastore", not wrong_ds, "; ".join(wrong_ds) or "every disk on {}".format(plan_.get("datastore")))
        wrong_net = []
        for key, nic in (plan_.get("nics") or {}).items():
            got = (((detail.get("nics") or {}).get(key) or {}).get("backing") or {}).get("network")
            if got != nic.get("network"):
                wrong_net.append("adapter {} on {}".format(key, got or "?"))
        add("network", not wrong_net, "; ".join(wrong_net) or "every adapter on its mapped portgroup")
        want_power = {"poweredOn": "POWERED_ON", "poweredOff": "POWERED_OFF", "suspended": "SUSPENDED"}.get(
            plan_.get("power_state") or "", "")
        add("power", (detail.get("power_state") == want_power) if want_power else None,
            "{} (was {})".format(detail.get("power_state"), want_power or "unknown"))
        ns = plan_.get("namespace") or ""
        offered = self._offered(ns) if ns else None
        attached = self.trest.vm_storage_policies(new)
        findings = [f for f in storage_policy_findings(attached, plan_.get("disk_ids") or [], ns, offered,
                                                       self._policy_names) if f["code"] != "offers"]
        add("storage_policy", not findings, "; ".join(f["text"] for f in findings) or "home and disks on {}".format(
            plan_.get("policy")))
        compliance = None
        for attempt in range(max(1, retries)):
            compliance = self.trest.vm_storage_compliance(new, live=True)
            overall = (compliance or {}).get("overall")
            if storage_compliance_ok(compliance) or overall == "NON_COMPLIANT":
                break
            if attempt + 1 < max(1, retries):
                self.sleep(retry_seconds)
        overall = (compliance or {}).get("overall")
        add("compliance", True if storage_compliance_ok(compliance) else (False if overall == "NON_COMPLIANT" else None),
            storage_compliance_reason(compliance))
        failed = [c for c in checks if c["ok"] is False]
        pending = [c for c in checks if c["ok"] is None]
        result = {"checked_at": time.strftime("%Y-%m-%d %H:%M:%S"), "checks": checks}
        if failed:
            self.store.set_mig_state(rec["id"], st.M_POST_FAILED, post_check=result, message="; ".join(
                "{}: {}".format(c["check"], c["detail"]) for c in failed)[:400])
            self.summary["post_failed"] += 1
            self.log("  !  {} landed but failed its checks: {}".format(rec["vm_name"], ", ".join(c["check"] for c in failed)))
            return st.M_POST_FAILED
        if pending:
            self.store.set_mig_state(rec["id"], st.M_LANDED, post_check=result, message="landed; not yet verified: "
                                     + "; ".join("{}: {}".format(c["check"], c["detail"]) for c in pending)[:300])
            self.log("  ~  {} landed; {} not confirmed yet (`migrate verify` later)".format(
                rec["vm_name"], ", ".join(c["check"] for c in pending)))
            return st.M_LANDED
        self.store.set_mig_state(rec["id"], st.M_VERIFIED, post_check=result, message="landed and verified")
        self.summary["verified"] += 1
        self.log("  ok {} verified on the VCF vCenter ({})".format(rec["vm_name"], new))
        return st.M_VERIFIED

    # ----------------------------------------------------------------- clone mode
    # Phases (plan["phase"]): shutdown -> clone -> poweron -> landed. Every phase is recorded before it starts, so
    # reconcile knows what the tool had done when a run ended. The original is never deleted; if anything fails
    # before the clone is complete, the original is powered back on when the tool had shut it down.
    def _clone_marker(self, moid: str) -> Optional[str]:
        try:
            cfg = self.tvim.get("VirtualMachine", moid, "config") or {}
        except VCenterError:
            return None
        for opt in cfg.get("extraConfig") or []:
            if isinstance(opt, dict) and opt.get("key") == CLONE_MARKER:
                return str(opt.get("value") or "")
        return ""

    def find_clone(self, rec: Dict[str, Any]) -> Tuple[Optional[bool], Optional[str]]:
        """(answered?, moref of the clone on the VCF vCenter) -- found by name in its landing folder and confirmed
        by the marker naming its original; never by name alone."""
        plan_ = rec.get("plan") or {}
        folder_id = plan_.get("folder_id") or (rec.get("placement") or {}).get("folder_id")
        try:
            same = [v.get("vm") for v in self.trest.get("/vcenter/vm", {"folders": folder_id}) or []
                    if str(v.get("name", "")).lower() == rec["vm_name"].lower()]
        except VCenterError:
            return False, None
        for moid in same:
            marker = self._clone_marker(moid)
            if marker is None:
                return False, None
            if marker and marker == (plan_.get("instance_uuid") or rec.get("instance_uuid")):
                return True, moid
        return True, None

    def _power(self, vim: VimClient, moid: str, on: bool) -> Optional[str]:
        """Power a VM on (and wait); None when done, else why not."""
        try:
            task = moref_value(vim.invoke("VirtualMachine", moid, "PowerOnVM_Task", {}))
            info = vim.wait_task(task or "", poll=1.0, timeout=600, sleep=self.sleep)
        except VCenterError as exc:
            return str(exc)[:200]
        return None if info.get("state") == "success" else task_error(info)

    def _restore_original(self, rec: Dict[str, Any]) -> str:
        """The tool shut the original down and no clone was completed: power it back on."""
        if not (rec.get("plan") or {}).get("src_was_on"):
            return "the original was off before and stays off"
        why = self._power(self.svim, rec["src_moref"], True)
        return "the original is powered on again" if why is None else \
            "the original could NOT be powered on again ({}): power it on in vCenter".format(why)

    def _clone_submit(self, rec: Dict[str, Any], spec: Dict[str, Any], summary: Dict[str, Any]) -> None:
        was_on = summary.get("power_state") == "poweredOn"
        host, datastore = rec.get("_host", ""), rec.get("_datastore", "")
        rec = self.store.set_mig_state(rec["id"], st.M_MIGRATING, plan=dict(summary, phase="shutdown", src_was_on=was_on,
                                                                             t_start=time.time()),
                                       target_vc=self.target_server, task_moref="", progress=0, bump_attempts=True,
                                       message="shutting down the original" if was_on else "cloning")
        self.summary["submitted"] += 1
        item = {"rec": rec, "spec": spec, "phase": "shutdown", "host": host, "datastore": datastore,
                "deadline": time.monotonic() + float(getattr(self.cfg, "xvc_shutdown_timeout_seconds", 600))}
        if was_on:
            try:
                self.svim.invoke("VirtualMachine", rec["src_moref"], "ShutdownGuest", {})
            except VCenterError as exc:
                self.store.set_mig_state(rec["id"], st.M_FAILED, message="the guest refused to shut down ({}); the "
                                         "original was left running, nothing was cloned".format(str(exc)[:150]))
                self.summary["failed"] += 1
                self.log("  !  {}: guest shutdown refused: {}".format(rec["vm_name"], exc))
                return
            self.log("  ~  {}: shutting down the original for a cold clone".format(rec["vm_name"]))
        self._in_flight.append(item)

    def _clone_start(self, item: Dict[str, Any]) -> bool:
        rec, spec = item["rec"], item["spec"]
        plan_ = dict(rec.get("plan") or {}, phase="clone", t_off=time.time())
        rec = self.store.set_mig_state(rec["id"], st.M_MIGRATING, plan=plan_, message="cloning")
        try:
            task = moref_value(self.svim.invoke("VirtualMachine", rec["src_moref"], "CloneVM_Task", {
                "folder": moref("Folder", spec["_folder"]), "name": spec["_name"], "spec": _clone_spec(spec)}))
        except VimFault as exc:
            msg = self._restore_original(rec)
            self.store.set_mig_state(rec["id"], st.M_FAILED, message="the source vCenter refused the clone ({}); {}"
                                     .format(exc, msg))
            self.summary["failed"] += 1
            self.log("  !  {}: clone refused: {}; {}".format(rec["vm_name"], exc, msg))
            return True
        except VCenterError as exc:
            self.log("  ?  {}: no answer to the clone ({}); looking for it".format(rec["vm_name"], str(exc)[:150]))
            return self._clone_settle(self.store.get_migration(rec["id"]) or rec, None) != st.M_MIGRATING
        item.update(rec=self.store.set_mig_state(rec["id"], st.M_MIGRATING, task_moref=task or "",
                                                 message="cloning ({})".format(task)), phase="clone", task=task)
        self.log("  -> {} cloning to {} / {} on {} ({})".format(rec["vm_name"], plan_.get("cluster"),
                                                               plan_.get("folder") or "(root)", plan_.get("datastore"), task))
        return False

    def _clone_step(self, item: Dict[str, Any]) -> bool:
        """Advance one clone; True when it is finished (whatever the outcome)."""
        rec = self.store.get_migration(item["rec"]["id"]) or item["rec"]
        item["rec"] = rec
        if item["phase"] == "shutdown":
            if not (rec.get("plan") or {}).get("src_was_on"):
                return self._clone_start(item)
            try:
                power = str((self.svim.get("VirtualMachine", rec["src_moref"], "runtime") or {}).get("powerState"))
            except VCenterError:
                return False
            if power == "poweredOff":
                self.log("  .. {}: the original is off".format(rec["vm_name"]))
                return self._clone_start(item)
            if time.monotonic() > item["deadline"]:
                self.store.set_mig_state(rec["id"], st.M_FAILED, message="the original did not shut down in time; it "
                                         "was left as it is (it may still finish shutting down: check it in vCenter). "
                                         "Nothing was cloned.")
                self.summary["failed"] += 1
                self.log("  !  {}: the guest did not shut down in time; nothing cloned".format(rec["vm_name"]))
                return True
            return False
        if item["phase"] == "clone":
            try:
                info = self.svim.task_info(item["task"])
            except VCenterError:
                return False
            if info is not None and str(info.get("state")) in ("queued", "running"):
                if int(info.get("progress") or 0) != rec.get("progress"):
                    self.store.set_mig_state(rec["id"], st.M_MIGRATING, progress=int(info.get("progress") or 0))
                    self.log("  .. {} {}%".format(rec["vm_name"], info.get("progress") or 0))
                return False
            return self._clone_settle(rec, info) != st.M_MIGRATING
        return True

    def _clone_settle(self, rec: Dict[str, Any], info: Optional[Dict[str, Any]]) -> str:
        """A clone's outcome from what is actually on the VCF vCenter (the marker), never from the task alone."""
        plan_ = rec.get("plan") or {}
        reason = task_error(info) if info and info.get("state") == "error" else ""
        answered, clone = self.find_clone(rec)
        if info is not None and info.get("state") == "error":
            msg = self._restore_original(rec)
            left = " A partial clone {} is on the VCF vCenter: remove it there.".format(clone) if clone else ""
            self.store.set_mig_state(rec["id"], st.M_FAILED, message="the clone failed: {}; {}.{}".format(
                reason, msg, left))
            self.summary["failed"] += 1
            self.log("  !  {}: clone failed ({}); {}{}".format(rec["vm_name"], reason, msg, left))
            return st.M_FAILED
        if clone and (info is None or info.get("state") == "success"):
            return self._clone_finish(rec, clone)
        if not answered:
            self.store.set_mig_state(rec["id"], st.M_MIGRATING, message="the VCF vCenter did not answer: check by hand, "
                                     "then `migrate reconcile`")
            self.summary["unknown"] += 1
            return st.M_MIGRATING
        msg = self._restore_original(rec)
        self.store.set_mig_state(rec["id"], st.M_FAILED, message="no clone was found on the VCF vCenter ({}); {}".format(
            "the task reports success" if info else "the task is no longer known", msg))
        self.summary["failed"] += 1
        return st.M_FAILED

    def _clone_finish(self, rec: Dict[str, Any], clone: str) -> str:
        plan_ = rec.get("plan") or {}
        if plan_.get("src_was_on"):
            self.store.set_mig_state(rec["id"], st.M_MIGRATING, plan=dict(plan_, phase="poweron"), target_moref=clone,
                                     message="powering on the clone")
            why = self._power(self.tvim, clone, True)
            if why:
                self.log("  !  {}: the clone {} did not power on: {}".format(rec["vm_name"], clone, why))
        try:   # leave a note on the original: where it went, and not to power it on
            self.svim.invoke("VirtualMachine", rec["src_moref"], "ReconfigVM_Task", {"spec": {
                "_typeName": "VirtualMachineConfigSpec", "annotation": "Cloned to {} as {} by vcfa-import on {}. Kept "
                "powered off as a fallback: do not power it on while the clone runs (same IP and MACs).".format(
                    self.target_server, clone, time.strftime("%Y-%m-%d %H:%M"))}})
        except VCenterError as exc:
            self.log("  ~  {}: could not annotate the original: {}".format(rec["vm_name"], str(exc)[:120]))
        rec = self.store.set_mig_state(rec["id"], st.M_LANDED, plan=dict(plan_, phase="done"), target_moref=clone,
                                       target_vc=self.target_server, progress=100,
                                       message="cloned as {}; the original is kept powered off".format(clone))
        self.summary["landed"] += 1
        self.log("  >  {} cloned as {} (original kept, powered off)".format(rec["vm_name"], clone))
        return self.post_check(rec)

    def _clone_reconcile(self, rec: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """A clone left mid-way by an earlier run: follow it if it still runs, else settle it from the facts."""
        plan_ = rec.get("plan") or {}
        if plan_.get("phase") == "clone" and rec.get("task_moref"):
            try:
                info = self.svim.task_info(rec["task_moref"])
            except VCenterError:
                return None
            if info and str(info.get("state")) in ("queued", "running"):
                self.log("  .. {} still cloning ({}%)".format(rec["vm_name"], info.get("progress") or 0))
                return {"rec": rec, "phase": "clone", "task": rec["task_moref"]}
            self._clone_settle(rec, info)
            return None
        if plan_.get("phase") in ("clone", "poweron", "done"):
            self._clone_settle(rec, None)
            return None
        # interrupted while shutting the original down: nothing was cloned
        msg = self._restore_original(rec)
        self.store.set_mig_state(rec["id"], st.M_FAILED, message="interrupted before the clone started; {}".format(msg))
        self.summary["failed"] += 1
        return None

    # ----------------------------------------------------------------- reconcile / run
    def reconcile(self, follow: bool = False) -> List[Dict[str, Any]]:
        """Settle every mig_migrating record from facts, not memory. Running tasks are left running
        (and returned, so `run` can follow them)."""
        still = []
        for rec in self.store.query_migrations(states=[st.M_MIGRATING]):
            if (rec.get("plan") or {}).get("mode") == "clone":
                item = self._clone_reconcile(rec)
                if item:
                    still.append(item)
                continue
            info = None
            if rec.get("task_moref"):
                try:
                    info = self.svim.task_info(rec["task_moref"])
                except VCenterError as exc:
                    self.log("  ?  {}: task {} could not be read ({}); left as it is".format(
                        rec["vm_name"], rec["task_moref"], str(exc)[:120]))
                    still.append(rec)
                    continue
                if info and str(info.get("state")) in ("queued", "running"):
                    self.log("  .. {} still moving ({}%)".format(rec["vm_name"], info.get("progress") or 0))
                    still.append(rec)
                    continue
            if self._settle(rec, info) == st.M_MIGRATING:
                fresh = self.store.get_migration(rec["id"]) or rec
                if fresh.get("task_moref") and fresh["task_moref"] != rec.get("task_moref"):
                    still.append(fresh)
        return still if follow else []

    def run(self, records: Sequence[Dict[str, Any]], limit: int = 0, dry_run: bool = False) -> Dict[str, Any]:
        """Move these records (each must be mig_pending), at most `xvc_parallel` at a time."""
        # a dry run changes nothing, so it does not settle earlier moves either (`migrate reconcile` does)
        self._in_flight = [] if dry_run else [r if "phase" in r else {"rec": r, "task": r["task_moref"]}
                                              for r in self.reconcile(follow=True)]
        queue = [r for r in records if r["state"] == st.M_PENDING]
        if limit:
            queue = queue[:limit]
        self._queue = queue
        while True:
            try:
                self._loop(dry_run)
                if self.holds:
                    save_holds(self.store, self.holds)
                break
            except KeyboardInterrupt:
                if self.stopping:
                    self.log("stopped; moves in flight stay mig_migrating -- `migrate reconcile` settles them")
                    raise
                self.stopping = True
                self.log("stopping: nothing new is submitted; following {} move(s) in flight (Ctrl-C again to "
                         "leave them running)".format(len(self._in_flight)))
        return self.summary

    def _src_host(self, rec: Dict[str, Any]) -> str:
        """The legacy ESXi host a VM runs on (one runtime read, cached); "" when it cannot be read."""
        cache = self.__dict__.setdefault("_host_cache", {})
        if rec["src_moref"] not in cache:
            try:
                cache[rec["src_moref"]] = moref_value((self.svim.get("VirtualMachine", rec["src_moref"], "runtime")
                                                       or {}).get("host")) or ""
            except VCenterError:
                cache[rec["src_moref"]] = ""
        return cache[rec["src_moref"]]

    def _next_ready(self) -> Optional[Dict[str, Any]]:
        """The first queued VM whose legacy host and target datastore are both under their limits (overall parallelism
        is checked by the caller). An unread host counts against no host limit but still against the datastore's."""
        per_host = max(1, int(getattr(self.cfg, "xvc_max_per_source_host", 2)))
        per_ds = max(1, int(getattr(self.cfg, "xvc_max_per_datastore", 2)))
        hosts: Dict[str, int] = {}
        dss: Dict[str, int] = {}
        for item in self._in_flight:
            h, d = item.get("host", ""), item.get("datastore", "")
            if h:
                hosts[h] = hosts.get(h, 0) + 1
            if d:
                dss[d] = dss.get(d, 0) + 1
        for i, rec in enumerate(self._queue):
            ds = (rec.get("placement") or {}).get("datastore_id", "")
            if ds and dss.get(ds, 0) >= per_ds:
                continue
            host = self._src_host(rec)
            if host and hosts.get(host, 0) >= per_host:
                continue
            rec["_host"], rec["_datastore"] = host, ds
            return self._queue.pop(i)
        return None

    def _loop(self, dry_run: bool) -> None:
        parallel = max(1, min(8, int(getattr(self.cfg, "xvc_parallel", 4))))
        poll = float(getattr(self.cfg, "xvc_poll_interval_seconds", 10))
        timeout_s = 60 * float(getattr(self.cfg, "xvc_task_timeout_minutes", 240))
        while self._queue or self._in_flight:
            while self._queue and len(self._in_flight) < parallel and not self.stopping:
                rec = self._next_ready()
                if rec is None:          # everything queued waits on a busy host or datastore
                    break
                self._submit(rec, dry_run)
            if self.stopping:
                self._queue = []
            for item in list(self._in_flight):
                if item.get("phase"):
                    if self._clone_step(item):
                        self._in_flight.remove(item)
                    continue
                rec = self.store.get_migration(item["rec"]["id"]) or item["rec"]
                try:
                    info = self.svim.task_info(item["task"])
                except VCenterError as exc:
                    self.log("  ?  {}: task unreadable ({}); retrying".format(rec["vm_name"], str(exc)[:120]))
                    continue
                state = str((info or {}).get("state") or "")
                if info is not None and state in ("queued", "running"):
                    progress = int(info.get("progress") or 0)
                    if progress != rec.get("progress"):
                        self.store.set_mig_state(rec["id"], st.M_MIGRATING, progress=progress)
                        self.log("  .. {} {}%".format(rec["vm_name"], progress))
                    started = item.setdefault("started", time.monotonic())
                    if time.monotonic() - started > timeout_s and not item.get("warned"):
                        item["warned"] = True
                        self.log("  !  {} has been moving for over {} minutes; still following it (never "
                                 "cancelled automatically)".format(rec["vm_name"], int(timeout_s / 60)))
                    continue
                self._in_flight.remove(item)
                if state == "success":
                    new = moref_value(info.get("result")) if info else None
                    on_src, on_tgt = self.locate(rec)
                    if on_tgt and not on_src:
                        rec = self.store.set_mig_state(rec["id"], st.M_LANDED, target_moref=on_tgt,
                                                       target_vc=self.target_server, progress=100,
                                                       message="on the VCF vCenter as {}".format(on_tgt))
                        self.summary["landed"] += 1
                        self.log("  >  {} landed as {}".format(rec["vm_name"], on_tgt))
                        self.post_check(rec)
                        continue
                    self.log("  ?  {}: the task reports success ({}) but the VM was not found only on the VCF "
                             "vCenter".format(rec["vm_name"], new))
                self._settle(rec, info)
            if self._in_flight:
                self.sleep(poll)

    def check(self, records: Sequence[Dict[str, Any]], run_check: bool = True) -> Dict[int, List[Dict[str, Any]]]:
        """Every precheck for these records (vCenter's own CheckRelocate too, unless told not to), moving
        nothing. The holds are kept for the console (META_LAST_CHECK)."""
        out = {}
        for rec in records:
            _spec, _summary, holds = self.prepare(rec, run_check=run_check)
            out[rec["id"]] = holds
            blocking = eligibility.mig_blocking(holds)
            self.log("  {} {}{}".format("x " if blocking else "ok", rec["vm_name"], ": " + "; ".join(
                eligibility.cause(h["code"])["title"] for h in blocking) if blocking else ""))
        save_holds(self.store, out)
        return out

    def _submit(self, rec: Dict[str, Any], dry_run: bool) -> None:
        spec, summary, holds = self.prepare(rec)
        self.holds[rec["id"]] = holds
        for h in holds:
            if h["level"] != "block":
                self.log("  ~  {}: {}{}".format(rec["vm_name"], eligibility.cause(h["code"])["title"],
                                                " ({})".format(h["detail"]) if h["detail"] else ""))
        blocking = eligibility.mig_blocking(holds)
        if blocking or spec is None:
            self.summary["held"] += 1
            for h in blocking:
                self.log("  x  {} held: {}{}".format(rec["vm_name"], eligibility.cause(h["code"])["title"],
                                                     " ({})".format(h["detail"]) if h["detail"] else ""))
            return
        if dry_run:
            self.log("  -  {} would {} to {} / {} / {} on {} ({})".format(
                rec["vm_name"], "be cloned" if summary.get("mode") == "clone" else "move", summary["cluster"], summary["pool"], summary["folder"] or "(root)",
                summary["datastore"], summary["policy"]))
            return
        if summary.get("mode") == "clone":
            self._clone_submit(rec, spec, summary)
            return
        # write-ahead: the record says "migrating" before vCenter is asked, so a crash can never
        # leave a VM moving with no record of it
        summary = dict(summary, t_start=time.time())
        rec = self.store.set_mig_state(rec["id"], st.M_MIGRATING, plan=summary, target_vc=self.target_server,
                                       task_moref="", progress=0, bump_attempts=True, message="submitting")
        try:
            task = moref_value(self.svim.invoke("VirtualMachine", rec["src_moref"], "RelocateVM_Task",
                                                {"spec": spec, "priority": "defaultPriority"}))
        except VimFault as exc:
            self.log("  !  {}: the source vCenter refused the move: {}".format(rec["vm_name"], exc))
            self._settle(rec, {"state": "error", "error": {"fault": {"_typeName": exc.fault},
                                                           "localizedMessage": str(exc)}})
            return
        except VCenterError as exc:
            # no answer: it may or may not have started -- find out, never resubmit
            self.log("  ?  {}: no answer to the relocate ({}); looking for the VM".format(rec["vm_name"], str(exc)[:150]))
            self._settle(rec, None)
            return
        self.store.set_mig_state(rec["id"], st.M_MIGRATING, task_moref=task or "", message="moving ({})".format(task))
        self.summary["submitted"] += 1
        self.log("  -> {} moving to {} / {} on {} ({})".format(rec["vm_name"], summary["cluster"],
                                                              summary["folder"] or "(root)", summary["datastore"], task))
        self._in_flight.append({"rec": self.store.get_migration(rec["id"]) or rec, "task": task or "",
                                "host": rec.get("_host", ""), "datastore": rec.get("_datastore", "")})


# =============================================================================== reporting
def status_rows(store: st.Store) -> List[Dict[str, Any]]:
    """Each migration with, once landed, whether the VCF discovery cache has it and whether it is selected."""
    rows = []
    for r in store.query_migrations():
        disc = None
        if r.get("target_moref"):
            disc = store.conn.execute("SELECT selected, namespace FROM discovered WHERE moref=?",
                                      (r["target_moref"],)).fetchone()
        rows.append(dict(r, discovered=bool(disc), selected=bool(disc and disc["selected"]),
                         queued=bool(r.get("target_moref") and store.get_vm(r["target_moref"]))))
    return rows


def plan_lines(store: st.Store, holds_by_id: Optional[Dict[int, List[Dict[str, Any]]]] = None) -> List[str]:
    lines = []
    for r in store.query_migrations():
        p = r.get("placement") or {}
        where = "{} / {} / {} on {} ({})".format(p.get("cluster"), p.get("pool"), p.get("folder") or "(root)",
                                                 p.get("datastore"), p.get("policy")) if p else "no placement yet"
        lines.append("  [{:>3}] {:<28} {:<16} -> {}".format(r["id"], r["vm_name"], r["state"], where))
        for h in (holds_by_id or {}).get(r["id"], []):
            lines.append("          {} {}{}".format("x" if h["level"] == "block" else "~",
                                                    eligibility.cause(h["code"])["title"],
                                                    " ({})".format(h["detail"]) if h["detail"] else ""))
    return lines or ["  no migration records -- `migrate plan --folder ...` first"]


def overview(store: st.Store, pg_map_path: str, landing_map_path: str) -> Dict[str, Any]:
    """Everything the console shows about the legacy vCenter, from the store alone (no vCenter call)."""
    src = store.get_meta(META_SOURCE) or {}
    pin = store.get_meta(META_PIN) or {}
    cat = store.get_meta(META_CATALOG) or {}
    last = store.get_meta(META_LAST_CHECK) or {}
    held = last.get("records") or {}

    def rows_of(reader, path):
        try:
            return reader(path), ""
        except SelectionError as exc:
            return [], str(exc)
    pg_rows, pg_error = rows_of(read_pg_map_rows, pg_map_path)
    landing_rows, landing_error = rows_of(read_landing_rows, landing_map_path)
    records = []
    for r in status_rows(store):
        hs = held.get(str(r["id"])) or []
        records.append({k: r.get(k) for k in ("id", "src_moref", "vm_name", "src_folder", "state", "placement",
                                              "target_moref", "progress", "attempts", "message", "updated_at",
                                              "landed_at", "post_check", "discovered", "selected", "queued",
                                              "wave", "namespace", "handed_off_at", "plan")}
                       | {"holds": [dict(h, title=eligibility.cause(h["code"])["title"]) for h in hs],
                          "blocked": bool(eligibility.mig_blocking(hs))})
    waves: Dict[int, Dict[str, int]] = {}
    for r in records:
        w = waves.setdefault(int(r["wave"] or 0), {})
        w[r["state"]] = w.get(r["state"], 0) + 1
    inv = store.query_xvc_discovered(src_vc=src.get("server")) if src.get("server") else []
    snap = store.get_meta("vc_storage_policies") or {}
    names = dict(snap.get("names") or {}, **(cat.get("policies") or {}))
    offered = snap.get("namespaces") or {}
    listed = {(n.get("namespace") or "").strip() for n in (store.get_meta("vc_namespaces") or {}).get("namespaces") or []}
    namespaces = [{"name": ns, "policies": None if offered.get(ns) is None else sorted(names.get(p, p) for p in offered[ns])}
                  for ns in sorted((listed | set(offered) | set(store.namespaces())) - {""})]
    return {
        "namespaces": namespaces,
        "source": src, "pin": {k: pin.get(k) for k in ("server", "thumbprint", "sha256", "pinned_at", "instance_uuid")}
        if pin else {}, "locator_user": store.get_meta(META_LOCATOR_USER) or "",
        "catalog": cat,
        "inventory": {"read_at": store.get_meta("xvc_discovered_at"), "vms": inv,
                      "selected": sum(1 for v in inv if v["selected"])},
        "records": records, "counts": store.migration_counts(), "checked_at": last.get("at"),
        "checks_cleared": last.get("cleared", ""),
        "waves": [{"wave": w, "counts": c} for w, c in sorted(waves.items())],
        "throughput": throughput(store),
        "pg_map": {"path": pg_map_path, "rows": pg_rows, "error": pg_error, "columns": PG_MAP_COLUMNS},
        "landing_map": {"path": landing_map_path, "rows": landing_rows, "error": landing_error,
                        "columns": LANDING_COLUMNS},
    }


def throughput(store: st.Store) -> Dict[str, Any]:
    """What the moves so far measured: per-copy GB/min and clone downtime (medians), and how many at once they ran."""
    rates, downs, par = [], [], []
    for r in store.query_migrations(states=list(st.MIG_ON_TARGET_STATES)):
        p = r.get("plan") or {}
        if p.get("gb_per_min"):
            rates.append(float(p["gb_per_min"]))
            par.append(int(p.get("parallel") or 1))
        if p.get("downtime_min") is not None:
            downs.append(float(p["downtime_min"]))

    def median(xs: List[float]) -> Optional[float]:
        if not xs:
            return None
        xs = sorted(xs)
        mid = len(xs) // 2
        return round(xs[mid] if len(xs) % 2 else (xs[mid - 1] + xs[mid]) / 2, 2)
    return {"measured": len(rates), "gb_per_min": median(rates), "downtime_min": median(downs),
            "parallel": max(par) if par else None}


def wave_estimate(store: st.Store, cfg: Any, wave: Optional[int] = None) -> Dict[str, Any]:
    """How long the VMs still to move (in one wave, or all) would take at the measured per-copy rate, run
    `xvc_parallel` at once. Rough: copies sharing a link slow each other, which one measured rate cannot see."""
    t = throughput(store)
    sizes = {v["moref"]: float(v.get("disks_gb") or 0) for v in store.query_xvc_discovered()}
    todo = [r for r in store.query_migrations(states=[st.M_PENDING])
            if wave is None or int(r.get("wave") or 0) == int(wave)]
    gb = round(sum(sizes.get(r["src_moref"], 0.0) for r in todo), 1)
    clone_gb = [sizes.get(r["src_moref"], 0.0) for r in todo
                if ((r.get("placement") or {}).get("mode") or DEFAULT_MODE) == "clone"]
    out = dict(t, vms=len(todo), gb=gb, parallel_setting=int(getattr(cfg, "xvc_parallel", 4)), minutes=None,
               clone_downtime_min=None)
    if t["gb_per_min"]:
        lanes = max(1, min(out["parallel_setting"], len(todo) or 1))
        out["minutes"] = round(gb / (t["gb_per_min"] * lanes), 1)
        if clone_gb:
            out["clone_downtime_min"] = round(max(clone_gb) / t["gb_per_min"], 1)
    return out
