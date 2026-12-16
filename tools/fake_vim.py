"""The VI/JSON half of the fake vCenter (tools/fake_vcenter.py dispatches /sdk/* here).

Models the calls cross-vCenter vMotion needs: service content, Login/Logout, VirtualMachine
config/runtime/snapshot/recentTask, DistributedVirtualPortgroup key/config/host, DVS uuid,
SearchIndex.FindByUuid, CheckRelocate_Task, RelocateVM_Task, Task info / CancelTask.

A `World` links a legacy and a VCF fake: a relocate that succeeds takes the VM off the
source and registers it on the target with a new moref, the same instance UUID and MACs, its
NICs on the target DVPGs and its disks on the target datastore with the policies the spec
asked for -- so the target's REST discovery then sees it, as it would in a real estate.

EVERYTHING HERE IS ASSUMED, NOT OBSERVED. The wire format follows VMware's published VI/JSON
docs; the vMotion behaviour (a failure before switchover leaves the VM on the source, UUID and
MACs survive, tasks age out) is the documented design. Replace each assumption with what a real
vCenter does once the lab can run it (CLAUDE.md, "Cross-vCenter facts to confirm").

Fault injection, by VM name: FAKE_VC_XVC_FAIL="leg-app-000:pre_switchover,leg-db-001:check_error"
  pre_switchover      the task fails part-way; the VM stays on the source
  check_error         CheckRelocate reports a CPU incompatibility
  slow                the task takes ten polls instead of three
  lost_task           the move succeeds but the task is never found again (aged out)
  wrong_policy_after  lands with disk 2000 on Bronze, a policy no namespace offers
  compliance_lag      the target reads OUT_OF_DATE compliance twice before COMPLIANT
  shutdown_hang       ShutdownGuest is accepted but the guest never powers off (clone mode)
  clone_fail          the clone task fails part-way and leaves a partial clone on the target (clone mode)
Device oddities, by VM name: FAKE_VC_XVC_ODD="leg-app-000:encrypted,leg-db-001:snapshot"
  encrypted vtpm passthrough usb iso template managed ft shared rdm snapshot task_running
"""

from __future__ import annotations

import json
import os
import threading
import urllib.parse
from typing import Any, Dict, List, Optional, Tuple

TOKEN_PREFIX = "fake-vim-session-"
NIC_TYPE = "VirtualVmxnet3"
DVPORT_BACKING = "VirtualEthernetCardDistributedVirtualPortBackingInfo"


def _env_map(var: str) -> Dict[str, List[str]]:
    out: Dict[str, List[str]] = {}
    for item in [x.strip() for x in os.environ.get(var, "").split(",") if x.strip()]:
        who, _, kind = item.partition(":")
        out.setdefault(who, []).append(kind)
    return out


def _moref(kind: str, value: str) -> Dict[str, str]:
    return {"_typeName": "ManagedObjectReference", "type": kind, "value": value}


def _val(ref: Any) -> str:
    if isinstance(ref, dict):
        return str(ref.get("value") or "")
    return str(ref or "")


class World:
    """Links fake vCenters so a relocate moves a VM between them."""

    def __init__(self) -> None:
        self.servers: List[Any] = []
        self.lock = threading.RLock()
        self.counter = 0

    def add(self, server: Any) -> None:
        server.world = self
        self.servers.append(server)

    def by_instance_uuid(self, uuid: str) -> Optional[Any]:
        for srv in self.servers:
            if srv.inventory.get("instance_uuid") == uuid:
                return srv
        return None


def _url(server: Any) -> str:
    host, port = server.server_address[:2]
    return "http://{}:{}".format(host, port)


# --------------------------------------------------------------------------- VM as vim sees it
def _ds_by_name(inv: Dict[str, Any], name: str) -> Optional[str]:
    for did, d in (inv.get("datastores") or {}).items():
        if d[0] == name:
            return did
    return None


def vm_config(inv: Dict[str, Any], vm: Dict[str, Any]) -> Dict[str, Any]:
    """VirtualMachine.config, built from the REST detail the fake already serves."""
    detail = vm["_detail"]
    odd = _env_map("FAKE_VC_XVC_ODD").get(vm["name"], [])
    devices: List[Dict[str, Any]] = []
    for key, nic in sorted((detail.get("nics") or {}).items()):
        devices.append({
            "_typeName": NIC_TYPE, "key": int(key), "deviceInfo": {"label": "Network adapter {}".format(int(key) - 3999)},
            "macAddress": nic.get("mac_address"), "addressType": "assigned",
            "connectable": {"connected": nic.get("state") == "CONNECTED", "startConnected": True},
            "backing": {"_typeName": DVPORT_BACKING,
                        "port": {"switchUuid": inv["dvs"]["uuid"], "portgroupKey": nic["backing"].get("network")}}})
    for key, disk in sorted((detail.get("disks") or {}).items()):
        b = disk.get("backing") or {}
        path = b.get("vmdk_file") or ""
        ds_name = path[1:path.index("]")] if path.startswith("[") and "]" in path else ""
        ds = _ds_by_name(inv, ds_name)
        rdm = b.get("type") == "RDM" or "rdm" in odd
        backing = {"_typeName": "VirtualDiskRawDiskMappingVer1BackingInfo" if rdm else "VirtualDiskFlatVer2BackingInfo",
                   "fileName": path, "diskMode": "persistent",
                   "sharing": "sharingMultiWriter" if "shared" in odd else "sharingNone"}
        if ds:
            backing["datastore"] = _moref("Datastore", ds)
        devices.append({"_typeName": "VirtualDisk", "key": int(key), "capacityInBytes": disk.get("capacity") or 0,
                        "deviceInfo": {"label": disk.get("label") or "Hard disk"}, "backing": backing})
    for key, cd in sorted((detail.get("cdroms") or {}).items()):
        iso = "iso" in odd or (cd.get("backing") or {}).get("type") == "ISO_FILE"
        devices.append({"_typeName": "VirtualCdrom", "key": int(key),
                        "connectable": {"connected": iso or cd.get("state") == "CONNECTED"},
                        "backing": {"_typeName": "VirtualCdromIsoBackingInfo", "fileName": "[x] os.iso"} if iso
                        else {"_typeName": "VirtualCdromRemotePassthroughBackingInfo", "deviceName": ""}})
    if "vtpm" in odd:
        devices.append({"_typeName": "VirtualTPM", "key": 11000})
    if "passthrough" in odd:
        devices.append({"_typeName": "VirtualPCIPassthrough", "key": 13000,
                        "backing": {"_typeName": "VirtualPCIPassthroughDeviceBackingInfo"}})
    if "usb" in odd:
        devices.append({"_typeName": "VirtualUSB", "key": 14000, "connected": True,
                        "backing": {"_typeName": "VirtualUSBUSBBackingInfo", "deviceName": "path:1/0/1"}})
    cfg: Dict[str, Any] = {
        "_typeName": "VirtualMachineConfigInfo", "name": vm["name"], "instanceUuid": vm.get("_uuid"),
        "uuid": (detail.get("identity") or {}).get("bios_uuid"), "template": "template" in odd,
        "version": "vmx-{}".format(str((detail.get("hardware") or {}).get("version", "VMX_19")).split("_")[-1]),
        "hardware": {"numCPU": (detail.get("cpu") or {}).get("count", 2),
                     "memoryMB": (detail.get("memory") or {}).get("size_MiB", 4096), "device": devices}}
    if vm.get("_extra"):
        cfg["extraConfig"] = [{"_typeName": "OptionValue", "key": k, "value": v} for k, v in vm["_extra"].items()]
    if vm.get("_annotation"):
        cfg["annotation"] = vm["_annotation"]
    if "encrypted" in odd:
        cfg["keyId"] = {"keyId": "k-1", "providerId": {"id": "legacy-kms"}}
    if "managed" in odd:
        cfg["managedBy"] = {"extensionKey": "com.vmware.vcDr", "type": "placeholderVm"}
    if "ft" in odd:
        cfg["ftInfo"] = {"_typeName": "FaultToleranceprimaryConfigInfo", "role": 1}
    return cfg


def _find_vm(inv: Dict[str, Any], moid: str) -> Optional[Dict[str, Any]]:
    return inv["vms"].get(moid)


# --------------------------------------------------------------------------- spec checks
def check_spec(world: Optional[World], source_inv: Dict[str, Any], vm: Dict[str, Any],
               spec: Dict[str, Any]) -> Tuple[Optional[Any], List[Tuple[str, str]]]:
    """Validate a relocate spec against the target it names. Returns (target server, faults)."""
    faults: List[Tuple[str, str]] = []
    service = spec.get("service")
    if not isinstance(service, dict):
        return None, [("InvalidArgument", "spec.service is required for a move to another vCenter")]
    target = world.by_instance_uuid(str(service.get("instanceUuid") or "")) if world else None
    if target is None:
        return None, [("InvalidArgument", "no vCenter with instanceUuid {}".format(service.get("instanceUuid")))]
    tinv = target.inventory
    if str(service.get("url") or "").rstrip("/") != _url(target):
        faults.append(("InvalidArgument", "service.url {} is not the vCenter with that instanceUuid"
                       .format(service.get("url"))))
    cred = service.get("credential") or {}
    if (cred.get("_typeName") != "ServiceLocatorNamePassword" or cred.get("username") != tinv["user"]
            or cred.get("password") != tinv["password"]):
        faults.append(("InvalidLogin", "Cannot complete login due to an incorrect user name or password."))
    if str(service.get("sslThumbprint") or "").upper() != tinv["thumbprint"]:
        faults.append(("SSLVerifyFault", "the target vCenter's certificate thumbprint does not match"))
    pool = _val(spec.get("pool"))
    folder = _val(spec.get("folder"))
    host = _val(spec.get("host"))
    ds = _val(spec.get("datastore"))
    if pool not in tinv["pools"]:
        faults.append(("InvalidArgument", "spec.pool {} not found on the target".format(pool or "(none)")))
    if folder not in tinv["folder_tree"]:
        faults.append(("InvalidArgument", "spec.folder {} not found on the target".format(folder or "(none)")))
    if ds not in tinv["datastores"]:
        faults.append(("InvalidArgument", "spec.datastore {} not found on the target".format(ds or "(none)")))
    cluster = tinv["pools"].get(pool, ("", ""))[1]
    drs, hosts = tinv["compute"].get(cluster, (True, []))
    if host and host not in hosts:
        faults.append(("InvalidArgument", "spec.host {} is not in cluster {}".format(host, cluster)))
    if not host and not drs:
        faults.append(("InvalidArgument", "cluster {} has DRS off: spec.host is required".format(cluster)))
    chosen_hosts = [host] if host else hosts
    if ds in tinv["datastores"] and not set(chosen_hosts) <= set(tinv["datastores"][ds][4]):
        faults.append(("DatastoreNotWritableOnHost", "datastore {} is not mounted on every chosen host".format(ds)))
    cfg = vm_config(source_inv, vm)
    disks = [d for d in cfg["hardware"]["device"] if d["_typeName"] == "VirtualDisk"]
    nics = [d for d in cfg["hardware"]["device"] if d["_typeName"] == NIC_TYPE]
    locators = {int(l.get("diskId", -1)): l for l in spec.get("disk") or []}
    for d in disks:
        loc = locators.get(d["key"])
        if not loc:
            faults.append(("InvalidArgument", "disk {} has no locator: the source datastore is not on the target"
                           .format(d["key"])))
        elif _val(loc.get("datastore")) not in tinv["datastores"]:
            faults.append(("InvalidArgument", "disk {} datastore not found on the target".format(d["key"])))
    edits = {}
    for change in spec.get("deviceChange") or []:
        dev = change.get("device") or {}
        if change.get("operation") != "edit":
            faults.append(("InvalidDeviceSpec", "only edit is expected in deviceChange"))
            continue
        edits[int(dev.get("key", -1))] = dev
    target_pgs = {nid for nid, _n, kind in tinv["networks"] if kind == "DISTRIBUTED_PORTGROUP"}
    for nic in nics:
        dev = edits.get(nic["key"])
        if not dev:
            faults.append(("InvalidDeviceBacking", "network adapter {} keeps a source portgroup the target does "
                           "not have".format(nic["key"])))
            continue
        port = (dev.get("backing") or {}).get("port") or {}
        if (dev.get("backing") or {}).get("_typeName") != DVPORT_BACKING or dev.get("_typeName") != nic["_typeName"]:
            faults.append(("InvalidDeviceBacking", "network adapter {} edit has the wrong type".format(nic["key"])))
        elif port.get("switchUuid") != tinv["dvs"]["uuid"] or port.get("portgroupKey") not in target_pgs:
            faults.append(("InvalidDeviceBacking", "network adapter {}: portgroup {} on switch {} not found on the "
                           "target".format(nic["key"], port.get("portgroupKey"), port.get("switchUuid"))))
        elif dev.get("macAddress") != nic.get("macAddress"):
            faults.append(("InvalidDeviceSpec", "network adapter {} edit changed its MAC".format(nic["key"])))
    for pid in [p.get("profileId") for p in spec.get("profile") or []] + [
            p.get("profileId") for loc in locators.values() for p in loc.get("profile") or []]:
        if pid and pid not in ("pol-gold-0001", "pol-ds2-0003", "pol-bronze-0002"):
            faults.append(("InvalidArgument", "storage policy {} not found on the target".format(pid)))
    folder_members = (tinv.get("folders") or {}).get(folder, [])
    if any(tinv["vms"][m]["name"] == vm["name"] for m in folder_members if m in tinv["vms"]):
        faults.append(("DuplicateName", "The name '{}' already exists.".format(vm["name"])))
    return target, faults


def land(world: World, source: Any, vm_id: str, target: Any, spec: Dict[str, Any],
         clone: Optional[Dict[str, Any]] = None) -> str:
    """The VM switches over: off the source, onto the target with a new moref. With `clone` (the CloneVM_Task
    arguments) the source keeps its VM and the target gets a copy: a new instance UUID, the clone spec's MACs,
    its extraConfig and powered off (ASSUMED: a cross-vCenter cold clone)."""
    with world.lock:
        sinv, tinv = source.inventory, target.inventory
        if clone is None:
            vm = sinv["vms"].pop(vm_id)
            for members in list(sinv["folders"].values()) + list(sinv["clusters"].values()):
                if vm_id in members:
                    members.remove(vm_id)
        else:
            vm = json.loads(json.dumps(sinv["vms"][vm_id]))
            vm["name"] = clone.get("name") or vm["name"]
            vm["power_state"] = "POWERED_OFF"
            world.counter += 0
            vm["_uuid"] = "c10ne000-{:04x}-4000-8000-{}".format(world.counter + 1, (vm.get("_uuid") or "x")[-12:])
            vm["_detail"]["identity"] = {"instance_uuid": vm["_uuid"], "bios_uuid": vm["_uuid"]}
            vm["_extra"] = {o.get("key"): o.get("value") for o in ((clone.get("config") or {}).get("extraConfig") or [])}
        world.counter += 1
        new_id = "vm-{}".format(9100000 + world.counter)
        pool, folder, host = _val(spec.get("pool")), _val(spec.get("folder")), _val(spec.get("host"))
        cluster = tinv["pools"][pool][1]
        if not host:
            host = tinv["compute"][cluster][1][0]
        detail = json.loads(json.dumps(vm["_detail"]))
        detail["host"] = host
        edits = {int(c["device"]["key"]): c["device"] for c in spec.get("deviceChange") or []}
        for key, nic in detail.get("nics", {}).items():
            dev = edits.get(int(key))
            if dev:
                nic["backing"] = {"type": "DISTRIBUTED_PORTGROUP", "network": dev["backing"]["port"]["portgroupKey"]}
                if clone is not None:
                    # a clone gets a generated MAC unless the spec pins one (addressType manual)
                    nic["mac_address"] = dev.get("macAddress") if dev.get("addressType") == "manual" \
                        else "00:50:56:bf:{:02x}:{:02x}".format(world.counter % 255, int(key) % 255)
        locators = {int(l["diskId"]): l for l in spec.get("disk") or []}
        policy = {"vm_home": next((p.get("profileId") for p in spec.get("profile") or []), None), "disks": {}}
        for key, disk in detail.get("disks", {}).items():
            loc = locators.get(int(key))
            if not loc:
                continue
            ds_name = tinv["datastores"][_val(loc["datastore"])][0]
            disk["backing"] = dict(disk.get("backing") or {},
                                   vmdk_file="[{}] {}/{}.vmdk".format(ds_name, vm["name"], vm["name"]))
            pid = next((p.get("profileId") for p in loc.get("profile") or []), None)
            if pid:
                policy["disks"][key] = pid
        fail = _env_map("FAKE_VC_XVC_FAIL").get(vm["name"], [])
        if "wrong_policy_after" in fail:
            policy["disks"]["2000"] = "pol-bronze-0002"
        landed = dict(vm, vm=new_id, _detail=detail, _tags=[], _policy=policy)
        if "compliance_lag" in fail:
            landed["_compliance_lag"] = 2
        tinv["vms"][new_id] = landed
        tinv["folders"].setdefault(folder, []).append(new_id)
        tinv["clusters"].setdefault(cluster, []).append(new_id)
        return new_id


# --------------------------------------------------------------------------- tasks
def _new_task(server: Any, kind: str, vm_id: str, steps: int, outcome: str, **extra: Any) -> str:
    tasks = server.vim_tasks
    tid = "task-{}".format(1000 + len(tasks))
    tasks[tid] = dict(extra, kind=kind, vm=vm_id, polls=0, steps=steps, outcome=outcome, state="running",
                      progress=0, cancelled=False)
    return tid


def _advance(server: Any, tid: str) -> Optional[Dict[str, Any]]:
    t = server.vim_tasks.get(tid)
    if t is None or t.get("lost"):
        return None
    if t["state"] == "running":
        t["polls"] += 1
        t["progress"] = min(100, int(100 * t["polls"] / t["steps"]))
        if t["cancelled"]:
            t["state"], t["error"] = "error", ("RequestCanceled", "The task was canceled by a user.")
        elif t["polls"] >= t["steps"]:
            if t["outcome"] == "success":
                if t["kind"] == "relocate":
                    t["result"] = _moref("VirtualMachine", land(server.world, server, t["vm"], t["target"], t["spec"]))
                elif t["kind"] == "clone":
                    t["result"] = _moref("VirtualMachine", land(server.world, server, t["vm"], t["target"],
                                                                t["spec"]["location"], clone=t["spec"]))
                elif t["kind"] == "poweron":
                    vm = t["server_inv"]["vms"].get(t["vm"])
                    if vm:
                        vm["power_state"] = "POWERED_ON"
                t["state"] = "success"
            else:
                if t["kind"] == "clone" and t.get("partial"):
                    # a clone that fails part-way can leave its half-made copy behind (ASSUMED)
                    land(server.world, server, t["vm"], t["target"], t["spec"]["location"], clone=t["spec"])
                t["state"], t["error"] = "error", t["outcome_error"]
        elif t["outcome"] != "success" and t["polls"] * 2 >= t["steps"] and t["kind"] in ("relocate", "clone"):
            if t["kind"] == "clone" and t.get("partial"):
                land(server.world, server, t["vm"], t["target"], t["spec"]["location"], clone=t["spec"])
                t["partial"] = False
            t["state"], t["error"] = "error", t["outcome_error"]       # fails before switchover / mid-copy
    info: Dict[str, Any] = {"_typeName": "TaskInfo", "key": tid, "task": _moref("Task", tid),
                            "descriptionId": {"relocate": "VirtualMachine.relocate", "clone": "VirtualMachine.clone",
                                              "poweron": "VirtualMachine.powerOn"}.get(
                                t["kind"], "VirtualMachineProvisioningChecker.check"),
                            "entity": _moref("VirtualMachine", t["vm"]), "state": t["state"],
                            "progress": t["progress"], "cancelable": True}
    if t["state"] == "success" and "result" in t:
        info["result"] = t["result"]
    if t["state"] == "error":
        fault, msg = t["error"]
        info["error"] = {"_typeName": "LocalizedMethodFault", "fault": {"_typeName": fault},
                         "localizedMessage": msg}
    return info


# --------------------------------------------------------------------------- HTTP
def _send(h: Any, code: int, payload: Any, headers: Optional[Dict[str, str]] = None) -> None:
    body = json.dumps(payload).encode("utf-8") if payload is not None else b""
    h.send_response(code)
    h.send_header("Content-Type", "application/json")
    h.send_header("Content-Length", str(len(body)))
    for k, v in (headers or {}).items():
        h.send_header(k, v)
    h.end_headers()
    h.wfile.write(body)


def _fault(h: Any, fault: str, msg: str = "", code: int = 500) -> None:
    _send(h, code, {"_typeName": fault, "faultMessage": [{"key": "fake", "message": msg}] if msg else []})


def handle(h: Any, method: str) -> None:
    server = h.server
    inv = server.inventory
    parts = urllib.parse.urlparse(h.path).path.split("/")
    # /sdk/vim25/<release>/<Type>/<moId>/<prop-or-method>
    if len(parts) < 7 or parts[1] != "sdk" or parts[2] != "vim25":
        _fault(h, "InvalidRequest", "bad path", 400)
        return
    kind, moid, op = parts[4], urllib.parse.unquote(parts[5]), parts[6]
    body: Dict[str, Any] = {}
    if method == "POST":
        length = int(h.headers.get("Content-Length") or 0)
        raw = h.rfile.read(length) if length else b""
        try:
            body = json.loads(raw) if raw else {}
        except json.JSONDecodeError:
            _fault(h, "InvalidRequest", "body is not JSON", 400)
            return
    sessions = server.__dict__.setdefault("vim_sessions", set())

    if kind == "ServiceInstance" and op == "content" and method == "GET":
        _send(h, 200, {"_typeName": "ServiceContent", "about": dict(inv["about"], instanceUuid=inv["instance_uuid"],
                                                                     _typeName="AboutInfo"),
                       "sessionManager": _moref("SessionManager", "SessionManager"),
                       "searchIndex": _moref("SearchIndex", "SearchIndex"),
                       "vmProvisioningChecker": _moref("VirtualMachineProvisioningChecker",
                                                       "VirtualMachineProvisioningChecker"),
                       "rootFolder": _moref("Folder", "group-d1")})
        return
    if kind == "SessionManager" and op == "Login":
        if body.get("userName") != inv["user"] or body.get("password") != inv["password"]:
            _fault(h, "InvalidLogin", "Cannot complete login due to an incorrect user name or password.")
            return
        token = TOKEN_PREFIX + str(len(sessions) + 1)
        sessions.add(token)
        _send(h, 200, {"_typeName": "UserSession", "userName": inv["user"]}, {"vmware-api-session-id": token})
        return
    token = h.headers.get("vmware-api-session-id")
    if token not in sessions:
        _fault(h, "NotAuthenticated", "The session is not authenticated.")
        return
    if kind == "SessionManager" and op == "Logout":
        sessions.discard(token)
        _send(h, 204, None)
        return

    fail = _env_map("FAKE_VC_XVC_FAIL")
    if kind == "VirtualMachine":
        vm = _find_vm(inv, moid)
        if vm is None:
            _fault(h, "ManagedObjectNotFound", "The object 'vim.VirtualMachine:{}' has already been deleted or has "
                   "not been completely created".format(moid))
            return
        odd = _env_map("FAKE_VC_XVC_ODD").get(vm["name"], [])
        if method == "GET" and op == "config":
            _send(h, 200, vm_config(inv, vm))
            return
        if method == "GET" and op == "runtime":
            if vm.get("_shutdown_polls"):
                vm["_shutdown_polls"] -= 1
                if not vm["_shutdown_polls"]:
                    vm["power_state"] = "POWERED_OFF"
            _send(h, 200, {"_typeName": "VirtualMachineRuntimeInfo", "host": _moref("HostSystem", vm["_detail"]["host"]),
                           "powerState": {"POWERED_ON": "poweredOn", "POWERED_OFF": "poweredOff"}.get(
                               vm["power_state"], "suspended"), "connectionState": "connected"})
            return
        if method == "GET" and op == "snapshot":
            _send(h, 200, {"_typeName": "VirtualMachineSnapshotInfo", "rootSnapshotList": [{"name": "before"}]}
                  if "snapshot" in odd else None)
            return
        if method == "GET" and op == "recentTask":
            running = [_moref("Task", tid) for tid, t in server.vim_tasks.items()
                       if t["vm"] == moid and t["state"] == "running" and t["kind"] == "relocate"]
            if "task_running" in odd:
                running.append(_moref("Task", "task-busy"))
            _send(h, 200, running)
            return
        if method == "POST" and op == "ShutdownGuest":
            if vm["power_state"] != "POWERED_ON" or vm.get("_tools") != "RUNNING":
                _fault(h, "ToolsUnavailable", "VMware Tools is not running in the guest")
                return
            if "shutdown_hang" not in fail.get(vm["name"], []):
                vm["_shutdown_polls"] = 2          # powers off a couple of runtime reads later
            _send(h, 204, None)
            return
        if method == "POST" and op == "PowerOnVM_Task":
            tid = _new_task(server, "poweron", moid, 1, "success", server_inv=inv)
            _send(h, 200, _moref("Task", tid))
            return
        if method == "POST" and op == "ReconfigVM_Task":
            spec = body.get("spec") or {}
            if "annotation" in spec:
                vm["_annotation"] = spec["annotation"]
            tid = _new_task(server, "reconfig", moid, 1, "success")
            _send(h, 200, _moref("Task", tid))
            return
        if method == "POST" and op == "CloneVM_Task":
            spec = body.get("spec") or {}
            location = spec.get("location") or {}
            target, faults = check_spec(getattr(server, "world", None), inv, vm, dict(location, folder=body.get("folder")))
            hard = [f for f in faults if f[0] in ("InvalidArgument", "InvalidDeviceSpec")]
            if hard:
                _fault(h, hard[0][0], hard[0][1])
                return
            if vm["power_state"] != "POWERED_OFF":
                faults.append(("InvalidPowerState", "the tool clones cold: the source must be powered off"))
            name_fail = fail.get(vm["name"], [])
            outcome, err, partial = "success", None, False
            if faults:
                outcome, err = "error", faults[0]
            elif "clone_fail" in name_fail:
                outcome, err, partial = "error", ("NetworkCopyFault", "Failed to copy one or more of the disks."), True
            spec = dict(spec, name=body.get("name"), location=dict(location, folder=body.get("folder")))
            tid = _new_task(server, "clone", moid, 10 if "slow" in name_fail else 3, outcome, target=target, spec=spec,
                            outcome_error=err, partial=partial)
            _send(h, 200, _moref("Task", tid))
            return
        if method == "POST" and op == "RelocateVM_Task":
            spec = body.get("spec") or {}
            target, faults = check_spec(getattr(server, "world", None), inv, vm, spec)
            hard = [f for f in faults if f[0] in ("InvalidArgument", "InvalidDeviceSpec")]
            if hard:
                _fault(h, hard[0][0], hard[0][1])
                return
            name_fail = fail.get(vm["name"], [])
            outcome, err = "success", None
            if faults:
                outcome, err = "error", faults[0]
            elif "pre_switchover" in name_fail:
                outcome, err = "error", ("NetworkCopyFault", "Failed to copy one or more of the disks.")
            tid = _new_task(server, "relocate", moid, 10 if "slow" in name_fail else 3, outcome,
                            target=target, spec=spec, outcome_error=err)
            if "lost_task" in name_fail and outcome == "success":
                server.vim_tasks[tid]["result"] = _moref("VirtualMachine", land(server.world, server, moid, target, spec))
                server.vim_tasks[tid]["lost"] = True
            _send(h, 200, _moref("Task", tid))
            return
    if kind == "VirtualMachineProvisioningChecker" and op in ("CheckRelocate_Task", "CheckClone_Task") and method == "POST":
        vm_id = _val(body.get("vm"))
        vm = _find_vm(inv, vm_id)
        if vm is None:
            _fault(h, "ManagedObjectNotFound", "no such VM {}".format(vm_id))
            return
        spec = body.get("spec") or {}
        if op == "CheckClone_Task":
            spec = dict(spec.get("location") or {}, folder=body.get("folder"))
        _target, faults = check_spec(getattr(server, "world", None), inv, vm, spec)
        if "check_error" in fail.get(vm["name"], []):
            faults.append(("CpuIncompatible", "The virtual machine requires hardware features that are unsupported "
                           "or disabled on the target host"))
        tid = _new_task(server, "check", vm_id, 1, "success")
        server.vim_tasks[tid]["result"] = [{"_typeName": "CheckResult", "vm": _moref("VirtualMachine", vm_id),
                                            "error": [{"_typeName": "LocalizedMethodFault", "fault": {"_typeName": f},
                                                       "localizedMessage": m} for f, m in faults],
                                            "warning": []}]
        _send(h, 200, _moref("Task", tid))
        return
    if kind == "Task":
        if method == "GET" and op == "info":
            info = _advance(server, moid)
            if info is None:
                _fault(h, "ManagedObjectNotFound", "The object 'vim.Task:{}' has already been deleted".format(moid))
                return
            _send(h, 200, info)
            return
        if method == "POST" and op == "CancelTask":
            t = server.vim_tasks.get(moid)
            if t is None:
                _fault(h, "ManagedObjectNotFound", "no such task")
                return
            if t["state"] != "running" or t["progress"] >= 90:
                _fault(h, "InvalidState", "The operation is not allowed in the current state.")
                return
            t["cancelled"] = True
            _send(h, 204, None)
            return
    if kind == "SearchIndex" and op == "FindByUuid" and method == "POST":
        uuid = body.get("uuid")
        found = next((mid for mid, v in inv["vms"].items() if v.get("_uuid") == uuid), None) \
            if body.get("instanceUuid") else None
        _send(h, 200, _moref("VirtualMachine", found) if found else None)
        return
    if kind == "DistributedVirtualPortgroup" and method == "GET":
        nets = {nid: (name, k) for nid, name, k in inv["networks"] if k == "DISTRIBUTED_PORTGROUP"}
        if moid not in nets:
            _fault(h, "ManagedObjectNotFound", "no such portgroup {}".format(moid))
            return
        if op == "key":
            _send(h, 200, moid)
            return
        if op == "config":
            _send(h, 200, {"_typeName": "DVPortgroupConfigInfo", "key": moid, "name": nets[moid][0],
                           "distributedVirtualSwitch": _moref("VmwareDistributedVirtualSwitch", inv["dvs"]["id"])})
            return
        if op == "host":
            _send(h, 200, [_moref("HostSystem", hh) for _c, (_d, hs) in inv["compute"].items() for hh in hs])
            return
    if kind == "VmwareDistributedVirtualSwitch" and method == "GET" and op in ("uuid", "config"):
        if moid != inv["dvs"]["id"]:
            _fault(h, "ManagedObjectNotFound", "no such switch {}".format(moid))
            return
        if op == "uuid":
            _send(h, 200, inv["dvs"]["uuid"])
        else:
            _send(h, 200, {"_typeName": "VMwareDVSConfigInfo", "name": inv["dvs"]["id"], "uuid": inv["dvs"]["uuid"],
                           "productInfo": {"_typeName": "DistributedVirtualSwitchProductSpec", "name": "DVS",
                                           "vendor": "VMware, Inc.", "version": inv["dvs"]["version"]},
                           "maxMtu": 1500})
        return
    _fault(h, "MethodNotFound", "{} {}.{} is not modelled by the fake".format(method, kind, op), 404)
