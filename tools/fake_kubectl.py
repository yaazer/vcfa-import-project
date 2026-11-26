#!/usr/bin/env python3
"""A stand-in kubectl + Mobility Operator, for testing vcfa-import offline.

Point the tool at it with:

    kubectl = "python /path/to/tools/fake_kubectl.py"

and set these environment variables:

    FAKE_KUBECTL_STATE     path to a JSON file holding simulated cluster state
    FAKE_KUBECTL_SCENARIO  happy | flaky | import-flaky | wait | disaster | rollback-stuck
                           (default: happy). flaky fails some VMs at precheck; import-flaky
                           passes precheck and fails some at import time (the case that
                           needs rollback); rollback-stuck reaches AwaitingCommit and then,
                           once rollbackAction is set, never reverts -- the operator's own
                           RollbackCustomResourceCompleted step fails and keeps retrying
                           (incident 2026-11-13: a vCenter CNS-unregister NotSupported)
    FAKE_KUBECTL_STORAGE_FAILS  when set (the web demo does), about 5% of VMs -- on top of whatever the
                           scenario fails -- fail at import with a storage / virtual-disk cause: a spread
                           of the ways such imports go wrong (datastore space, policy and datastore
                           mismatch, namespace quota, disk types the import cannot move). The wording is
                           illustrative, not observed, except the quota one (2026-10-01).
    FAKE_KUBECTL_SETTLE    polls before a batch reaches a terminal phase (default 2)
    FAKE_KUBECTL_VM_DELETE     "forbidden" makes deleting a vm-operator VirtualMachine refused
                               (release_rollback)
    FAKE_KUBECTL_VM_RECREATE   when set, GETting a deleted VirtualMachine recreates it empty
                               exactly once per name (models the still-running child doing so)

It is deliberately not a general kubectl: it implements only the verbs
vcfa-import actually uses. Unlike the tool itself, it may use PyYAML.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Optional

import yaml  # test-only dependency

GROUP = "mobility-operator.vmware.com"
VERSION = "v1alpha3"


def state_path() -> Path:
    return Path(os.environ.get("FAKE_KUBECTL_STATE", "fake-cluster.json"))


def load_state() -> dict:
    p = state_path()
    if p.is_file():
        return json.loads(p.read_text(encoding="utf-8"))
    return {
        "namespaces": [],
        "subnets": [],
        "batches": {},      # "ns/name" -> object
        "polls": {},        # "ns/name" -> int
        "vms": {},          # "ns/name" -> vm-operator VirtualMachine object (release-rollback)
        "vm_recreated": {}, # "ns/name" -> True once FAKE_KUBECTL_VM_RECREATE has recreated it once
        "applies": 0,
    }


def save_state(data: dict) -> None:
    state_path().write_text(json.dumps(data, indent=1), encoding="utf-8")


def scenario() -> str:
    return os.environ.get("FAKE_KUBECTL_SCENARIO", "happy")


def settle() -> int:
    return int(os.environ.get("FAKE_KUBECTL_SETTLE", "2"))


# Storage / virtual-disk causes for FAKE_KUBECTL_STORAGE_FAILS: what an import that gets as far as moving the
# disks can run into. Only the namespace-quota one has been seen on a real cluster (2026-10-01: the quota
# webhook denied the reservation; the operator log said so, the condition only said "waiting for placement").
STORAGE_FAILURES = [
    "VirtualMachineRelocateFailure: datastore 'DS2-Thick' has insufficient free space for the thick-provisioned "
    "disk 'Hard disk 1' (needs 60 GiB, 42 GiB free)",
    "storage policy 'Gold' cannot be satisfied on datastore 'vsanDatastore': the rule requires thick "
    "provisioning (object space reservation 100%) but the disk is thin",
    "StoragePolicyReservation denied: the namespace storage quota for policy 'Gold' is exceeded "
    "(requested 80 GiB, 12 GiB remaining)",
    "disk 'Hard disk 2' is independent-persistent: it is not part of snapshots, so it cannot be relocated with the VM",
    "disk 'Hard disk 1' is shared between virtual machines (multi-writer): it cannot be moved with this VM alone",
    "the VM has a snapshot: the delta disk chain (disk1-000001.vmdk) cannot be imported; consolidate the snapshots first",
    "vSAN object not compliant: the policy's failures-to-tolerate needs 3 hosts, 2 are available in the target cluster",
    "disk 'Hard disk 3' is a raw device mapping (RDM): not a plain VMDK, so it cannot be imported",
]


def storage_failure(vm_id: str) -> str:
    """The storage cause this VM fails with under FAKE_KUBECTL_STORAGE_FAILS ('' when it does not)."""
    if not os.environ.get("FAKE_KUBECTL_STORAGE_FAILS"):
        return ""
    idx = (int("".join(ch for ch in vm_id if ch.isdigit()) or "0") - 1483400) // 2
    if idx < 0 or idx % 20 != 3:                 # 1 VM in 20 = 5%
        return ""
    return STORAGE_FAILURES[(idx // 20) % len(STORAGE_FAILURES)]


def op_outcome(vm_id: str, precheck: bool) -> str:
    """Decide the terminal phase for one operation."""
    scen = scenario()
    if not precheck and storage_failure(vm_id):
        return "Failed"
    tail = int("".join(ch for ch in vm_id if ch.isdigit()) or "0")
    if scen == "disaster":
        return "Failed"
    if scen == "flaky" and tail % 5 == 0:
        return "Failed"
    if scen == "import-flaky" and not precheck and tail % 5 == 0:
        return "Failed"
    if scen in ("wait", "rollback-stuck") and not precheck:
        return "AwaitingCommit"
    return "Succeeded"


def operation_name_owners(data: dict) -> dict:
    """Which batch owns each child ImportOperation name.

    Children are cluster objects in a shared namespace, so the first batch to
    claim a name keeps it; dict order here is apply order. Mirrors the real
    controller, which cannot adopt a child another controller already owns.
    """
    owners: dict = {}
    for key, obj in data.get("batches", {}).items():
        ns = key.split("/", 1)[0]
        for entry in ((obj.get("spec") or {}).get("operations") or []):
            owners.setdefault((ns, entry.get("name")), key)
    return owners


def blocked_operations(obj: dict, key: str, data: dict) -> list:
    """Operation names this batch wants but another batch already owns."""
    owners = operation_name_owners(data)
    ns = key.split("/", 1)[0]
    return [e.get("name") for e in ((obj.get("spec") or {}).get("operations") or [])
            if owners.get((ns, e.get("name")), key) != key]


# Every ImportOperation holds a StoragePolicyReservation the size of its VM's
# disks -- precheck-only ones included -- until its batch is deleted (observed
# 2026-10-01; the lab VMs were 25 GiB each). A namespace's storage quota is
# optional state: {"quota_gib": {"ns-a": 100}}; absent means unlimited.
RESERVATION_GIB = 25


def reserved_before(data: dict, key: str) -> int:
    """GiB the namespace already holds for batches applied before this one.

    Precheck batches hold their reservations for as long as they exist; an
    import holds them (as reservations, then as the imported VM's volumes)
    unless it was rolled back. Dict order is apply order.
    """
    ns = key.split("/", 1)[0]
    total = 0
    for other, obj in data.get("batches", {}).items():
        if other == key:
            break
        if not other.startswith(ns + "/") or obj.get("_rollback_poll") is not None:
            continue
        total += RESERVATION_GIB * len((obj.get("spec") or {}).get("operations") or [])
    return total


def over_quota(obj: dict, key: str, data: dict) -> bool:
    """An import whose reservations do not fit what the namespace has left.

    Observed: the quota webhook denies the reservation, the operator retries it
    every second, and every child waits for placement -- nothing ever fails.
    Whether a precheck can be denied the same way is not known; the fake only
    holds imports back.
    """
    quota = (data.get("quota_gib") or {}).get(key.split("/", 1)[0])
    if quota is None:
        return False
    want = RESERVATION_GIB * len((obj.get("spec") or {}).get("operations") or [])
    return reserved_before(data, key) + want > quota


def build_status(obj: dict, polls: int, key: str = "", data: Optional[dict] = None) -> dict:
    """Synthesise the status the operator would report after `polls` reads."""
    spec = obj.get("spec", {})
    default = spec.get("defaultSpec", {})
    control = default.get("controlAction", {}) or {}
    precheck = bool(control.get("precheckOnly"))
    committed = control.get("commitAction") == "Auto" and obj.get("_committed")

    blocked = blocked_operations(obj, key, data) if data is not None and key else []
    if blocked:
        # Observed 2026-09-21: the batch applies fine, but its controller can
        # neither create nor adopt the children, so it never reports any
        # operations at all. It stays here until the other batch is deleted.
        total = len((spec.get("operations") or []))
        msg = ("number of operations from status: 0 does not match number of "
               "operations from spec: {}".format(total))
        busy = "Operations are not ready. Operation Names: " + "; ".join(blocked)
        return {"conditions": [
            {"type": "Complete", "status": "False", "reason": "ObjectNotReady",
             "message": busy},
            {"type": "ReadyForCommit", "status": "False", "reason": "ObjectNotReady",
             "message": busy},
            {"type": "ReadyForImport", "status": "False", "reason": "ObjectNotReady",
             "message": msg}],
            "readyCount": 0, "readyOps": [], "_blocked_on": blocked}

    if not precheck and data is not None and key and over_quota(obj, key, data):
        names = [e.get("name", "") for e in spec.get("operations", [])]
        busy = "Operations are not ready. Operation Names: " + "; ".join(names)
        return {"conditions": [
            {"type": t, "status": "False", "reason": "ObjectNotReady", "message": busy}
            for t in ("Complete", "ReadyForCommit", "ReadyForImport")],
            "activeCount": len(names), "activeOps": names,
            "_ops": [{"name": e.get("name"), "phase": "Placing", "message": "",
                      "virtualMachineID": (e.get("spec") or {}).get("virtualMachineID", "")}
                     for e in spec.get("operations", [])],
            "_precheck": False}

    if polls < settle():
        # Still working: every gate False / ObjectNotReady, exactly as observed.
        names = ", ".join(e.get("name", "") for e in spec.get("operations", []))
        msg = "Operations are not ready. Operation Names: " + names
        return {"conditions": [
            {"type": t, "status": "False", "reason": "ObjectNotReady", "message": msg}
            for t in ("Complete", "ReadyForCommit", "ReadyForImport")],
            "readyCount": 0, "readyOps": []}

    rollback_at = obj.get("_rollback_poll")   # poll count when rollbackAction arrived
    rolling = rollback_at is not None
    reverted = rolling and polls >= rollback_at + settle()
    # Incident 2026-11-13: a VM already AwaitingCommit when rollbackAction
    # landed never reverted -- vCenter refused the operator's CNS unregister
    # step (NotSupported) and it retried for three days without resolving.
    # "RollbackStuck" never reaches RolledBack, no matter how many polls.
    rollback_stuck = scenario() == "rollback-stuck"

    ops = []
    terminal = True
    for entry in spec.get("operations", []):
        vm_id = entry.get("spec", {}).get("virtualMachineID", "")
        phase = op_outcome(vm_id, precheck)
        if phase == "AwaitingCommit" and committed:
            phase = "Succeeded"
        if rolling and (phase in ("Failed", "AwaitingCommit") or obj.get("_rollback_at_creation")):
            if rollback_stuck and phase == "AwaitingCommit":
                phase = "RollbackStuck"
                terminal = False
            else:
                # Only what did not commit can be handed back to vCenter -- and
                # with the action present from the start, nothing ever commits.
                phase = "RolledBack" if reverted else "RollingBack"
                if not reverted:
                    terminal = False
        if not precheck and phase in ("Succeeded", "AwaitingCommit") and vm_id in (obj.get("_vm_deleted") or []):
            # Observed 2026-10-01: the VirtualMachine the import created was deleted
            # before the import completed. The operator retries for ever: the op stays
            # ReadyForCommit, Complete never turns True, a commit changes nothing.
            phase = "VmGone"
        if phase in ("AwaitingCommit", "VmGone"):
            terminal = False
        ops.append({
            "name": entry.get("name"),
            "virtualMachineID": vm_id,
            "phase": phase,
            "message": {"Succeeded": "", "Failed": storage_failure(vm_id) or "VM Tools not running",
                        "AwaitingCommit": "waiting for commit",
                        "RollingBack": "reverting ownership to vCenter",
                        "RolledBack": "ownership reverted to vCenter",
                        "RollbackStuck": "rollback step failed: ObjectDeletionFailure"}.get(phase, ""),
        })

    return real_vocabulary(obj, ops, precheck, rolling, reverted)


def real_vocabulary(obj: dict, ops: list, precheck: bool, rolling: bool, reverted: bool) -> dict:
    """Shape the status the way the real operator does (VCF 9.1, v1alpha3).

    Observed in a lab on 2026-09-18:
      conditions ReadyForImport / ReadyForCommit / Complete, each "True" when
      reached or "False" with reason ObjectNotReady and a message such as
      "Operations are not ready. Operation Names: <op>"; plus readyCount and
      readyOps. No per-operation list. Precheck-only batches *do* get
      ImportOperation children (2026-09-21). The failed/completed/rolled-back
      name lists below (failedOps, completedOps, rolledBackOps) are guesses.
    """
    names = [o["name"] for o in ops]
    failed = [o["name"] for o in ops if o["phase"] == "Failed"]
    ok = [o["name"] for o in ops if o["phase"] == "Succeeded"]
    waiting = [o["name"] for o in ops if o["phase"] == "AwaitingCommit"]
    rolled = [o["name"] for o in ops if o["phase"] == "RolledBack"]
    rolling_ops = [o["name"] for o in ops if o["phase"] in ("RollingBack", "RollbackStuck")]
    gone = [o["name"] for o in ops if o["phase"] == "VmGone"]
    not_ready_msg = "Operations are not ready. Operation Names: " + ", ".join(gone or names)

    def cond(kind, ok_flag, reason=None, message=""):
        return {"type": kind, "status": "True" if ok_flag else "False",
                "reason": "True" if ok_flag else (reason or "ObjectNotReady"),
                "message": "" if ok_flag else message,
                "lastTransitionTime": "2026-09-18T17:16:39Z"}

    if precheck:
        # The precheck verdict: ReadyForImport. Commit/Complete never turn True.
        if failed:
            ready_import = cond("ReadyForImport", False, "PrecheckFailed",
                                "VM Tools not running: " + ", ".join(failed))
        else:
            ready_import = cond("ReadyForImport", True)
        ready = ok
        status = {
            "conditions": [cond("Complete", False, message=not_ready_msg),
                           cond("ReadyForCommit", False, message=not_ready_msg),
                           ready_import],
            "readyCount": len(ready), "readyOps": ready,
        }
        if failed:
            status["failedOps"] = failed
        return status

    # Import batch.
    ready = ok + waiting + rolled + rolling_ops + gone
    done = ok
    conds = [
        cond("ReadyForImport", bool(ready), message=not_ready_msg),
        cond("ReadyForCommit", bool(ok or waiting or gone) and not rolling,
             "RolledBack" if reverted else ("RollingBack" if rolling else None),
             "rollback requested" if rolling else not_ready_msg),
        cond("Complete", bool(ok) and not waiting and not failed and not rolling and not gone,
             "RolledBack" if reverted else ("RollingBack" if rolling else None),
             "rollback requested" if rolling else not_ready_msg),
    ]
    status = {"conditions": conds, "readyCount": len(ready), "readyOps": ready,
              "completedOps": done}
    if failed:
        status["failedOps"] = failed
        status["conditions"][2] = cond("Complete", False, "OperationsFailed",
                                       "VM Tools not running: " + ", ".join(failed))
    if rolled:
        status["rolledBackOps"] = rolled
    # Per-VM detail for import batches also comes through ImportOperation children.
    status["_ops"] = ops
    status["_precheck"] = precheck
    return status


def child_operations(obj: dict, status: dict) -> list:
    """The ImportOperation objects the operator would create for a batch.

    Observed on a real Supervisor (2026-09-21): precheck-only batches create
    children too, and a child is named after its operation exactly -- the batch
    name is *not* prefixed. That naming is what lets two batches collide.

    A batch that lost the race for its names creates nothing (see build_status).
    """
    name = obj["metadata"]["name"]
    ns = obj["metadata"]["namespace"]
    if status.get("_blocked_on"):
        return []
    out = []
    for entry in status.get("_ops", []):
        out.append({
            "apiVersion": "{}/{}".format(GROUP, VERSION),
            "kind": "ImportOperation",
            "metadata": {
                "name": entry["name"][:63],
                "namespace": ns,
                "ownerReferences": [{"kind": "ImportOperationBatch", "name": name,
                                     "controller": True, "blockOwnerDeletion": True}],
            },
            "spec": {"virtualMachineID": entry["virtualMachineID"]},
            "status": child_conditions(entry["phase"], entry.get("message", ""),
                                       precheck=bool(status.get("_precheck"))),
        })
    return out


# The VM-lifecycle conditions a finished import child carries alongside its
# verdict (observed 2026-09-23). The tool ignores them; they are here so the
# fake's objects look like the real ones.
CHILD_LIFECYCLE = ("VirtualMachineCreated", "VirtualMachineReady",
                   "VirtualMachineReadyForImport", "NetworkBackingReady",
                   "GuestCustomization", "VirtualMachineSetManagedBySucceeded")


def child_conditions(phase: str, message: str, precheck: bool = False) -> dict:
    """An ImportOperation's status in the child condition vocabulary.

    Children do NOT speak the batch's vocabulary -- observed 2026-09-23 on a
    real Supervisor:
      * a child's completion condition is `Completed`, not the batch's `Complete`
      * a child states its precheck verdict as `PrecheckSucceeded`; batches have
        no equivalent and signal a pass with ReadyForImport: True
      * a precheck-only child carries `PrecheckSucceeded` and nothing else
    Mirroring the batch's three conditions onto children (as this fake used to)
    hid a bug that left committed VMs reading as awaiting_commit forever.
    """
    def cond(kind, ok, reason=None):
        return {"type": kind, "status": "True" if ok else "False",
                "reason": "True" if ok else (reason or "ObjectNotReady"),
                "message": "" if ok else message}

    if precheck:
        # Observed: the only condition on a precheck child.
        if phase == "Succeeded":
            return {"conditions": [cond("PrecheckSucceeded", True)]}
        if phase == "Failed":
            return {"conditions": [cond("PrecheckSucceeded", False, "PrecheckFailed")]}
        return {"conditions": [cond("PrecheckSucceeded", False)]}

    done = [cond(k, True) for k in CHILD_LIFECYCLE]
    if phase == "Succeeded":
        return {"conditions": [cond("PrecheckSucceeded", True), cond("ReadyForCommit", True),
                               cond("Completed", True)] + done,
                "completionTime": "2026-09-23T19:52:11Z"}
    if phase == "AwaitingCommit":
        # Completed-while-False at the gate is inferred, not yet observed: the
        # lab only ever caught these children after the commit had landed.
        return {"conditions": [cond("PrecheckSucceeded", True), cond("ReadyForCommit", True),
                               cond("Completed", False)] + done}
    if phase == "Failed":
        return {"conditions": [cond("PrecheckSucceeded", True),
                               cond("ReadyForCommit", False, "OperationFailed"),
                               cond("Completed", False, "OperationFailed")]}
    if phase in ("RollingBack", "RolledBack"):
        # Observed 2026-09-25: the import conditions stay where the import stopped
        # (here a placement failure); the revert is reported by Rollback* conditions.
        reverted = phase == "RolledBack"
        stuck = cond("VirtualMachineReadyForImport", False, "VirtualMachineRelocateFailure")
        stuck["message"] = "waiting for placement results from importoperationbatch"
        return {"conditions": [cond("PrecheckSucceeded", True), cond("NetworkBackingReady", True),
                               stuck, cond("VirtualMachineSetManagedBySucceeded", True)]
                + [cond(k, reverted) for k in ("RollbackCompleted", "RollbackCustomResourceCompleted",
                                               "RollbackVirtualMachineLocationCompleted",
                                               "RollbackVirtualMachinePropertyCompleted")]}
    if phase == "RollbackStuck":
        # Incident 2026-11-13: the child kept ReadyForCommit (and the VM
        # lifecycle conditions) True straight through a failed rollback --
        # only RollbackCustomResourceCompleted appears, as False with a real
        # reason. Location and Property never start (never observed at all),
        # and RollbackCompleted never appears either: this is what let the
        # tool read the whole thing as "still awaiting commit" before the fix.
        return {"conditions": [cond("PrecheckSucceeded", True), cond("ReadyForCommit", True)] + done
                + [{"type": "RollbackCustomResourceCompleted", "status": "False",
                   "reason": "ObjectDeletionFailure",
                   "message": "failed to unregister PVCs from CNS: failed to unregister associated "
                              "volume f126123a-89a5-46e8-afd4-53cc9e8e10f7"}]}
    if phase == "VmGone":
        missing = cond("VirtualMachineCreated", False, "VMCRNotFoundPostCreation")
        missing["message"] = 'VM CR was created but not found: VirtualMachine.vmoperator.vmware.com "vm-gone" not found'
        missing["lastTransitionTime"] = "2026-10-01T19:25:01Z"
        return {"conditions": [cond("PrecheckSucceeded", True), cond("ReadyForCommit", True), missing]}
    if phase == "Placing":
        # Observed 2026-10-01 while the namespace was out of storage quota.
        stuck = cond("VirtualMachineReadyForImport", False, "VirtualMachineRelocateFailure")
        stuck["message"] = "waiting for placement results from importoperationbatch"
        return {"conditions": [cond("PrecheckSucceeded", True), cond("NetworkBackingReady", True),
                               stuck, cond("VirtualMachineSetManagedBySucceeded", True)]}
    return {"conditions": [cond("ReadyForCommit", False), cond("Completed", False)]}


def strip_globals(argv: list) -> list:
    out = []
    i = 0
    while i < len(argv):
        if argv[i] in ("--kubeconfig", "--context"):
            i += 2
            continue
        out.append(argv[i])
        i += 1
    return out


def arg_value(argv: list, flag: str, default=None):
    if flag in argv:
        idx = argv.index(flag)
        if idx + 1 < len(argv):
            return argv[idx + 1]
    return default


def main(argv: list) -> int:
    argv = strip_globals(argv)
    if not argv:
        return 1
    verb = argv[0]
    data = load_state()
    data.setdefault("vms", {})
    data.setdefault("vm_recreated", {})
    data.setdefault("subnet_shared", {})
    ns = arg_value(argv, "-n") or arg_value(argv, "--namespace")

    if verb == "config":
        if len(argv) > 1 and argv[1] == "view":
            # What `kubectl vsphere login` leaves behind: a Supervisor context, one
            # context per namespace on the same cluster, and an unrelated cluster.
            contexts = [{"name": "fake-supervisor", "context": {"cluster": "10.0.0.10", "user": "wcp:10.0.0.10:admin"}}]
            contexts += [{"name": n, "context": {"cluster": "10.0.0.10", "namespace": n, "user": "wcp:10.0.0.10:admin"}}
                         for n in data["namespaces"]]
            contexts.append({"name": "elsewhere", "context": {"cluster": "10.9.9.9", "namespace": "other-cluster-ns",
                                                             "user": "someone"}})
            print(json.dumps({"apiVersion": "v1", "kind": "Config", "current-context": "fake-supervisor",
                              "contexts": contexts}))
            return 0
        print("fake-supervisor")
        return 0

    if verb == "version":
        print(json.dumps({"serverVersion": {"gitVersion": "v1.30.0+vmware.wcp.1"}}))
        return 0

    if verb == "api-resources":
        group = arg_value(argv, "--api-group", "")
        if group == GROUP:
            for res, kind in (
                ("importoperationbatches", "ImportOperationBatch"),
                ("importoperations", "ImportOperation"),
                ("virtualmachineinframigrations", "VirtualMachineInfraMigration"),
                ("namespaceinframigrations", "NamespaceInfraMigration"),
            ):
                print("{}   {}/{}   true   {}".format(res, GROUP, VERSION, kind))
        return 0

    if verb == "auth":
        print("yes")
        return 0

    if verb == "apply":
        text = sys.stdin.read()
        obj = yaml.safe_load(text)
        if obj is None:
            sys.stderr.write("error: empty manifest\n")
            return 1
        meta = obj.get("metadata", {})
        key = "{}/{}".format(meta.get("namespace"), meta.get("name"))
        if "--dry-run=server" in argv:
            if meta.get("namespace") not in data["namespaces"]:
                sys.stderr.write('Error from server (NotFound): namespaces "{}" not found\n'
                                 .format(meta.get("namespace")))
                return 1
            print("importoperationbatch.{}/{} created (server dry run)".format(GROUP, meta.get("name")))
            return 0
        data["batches"][key] = obj
        data["polls"].setdefault(key, 0)
        data["applies"] += 1
        control = ((obj.get("spec") or {}).get("defaultSpec") or {}).get("controlAction") or {}
        if control.get("rollbackAction"):
            # The real operator reads rollbackAction as an instruction: a batch
            # created with it reverts every operation and imports nothing.
            obj["_rollback_poll"] = 0
            obj["_rollback_at_creation"] = True
        save_state(data)
        print("importoperationbatch.{}/{} created".format(GROUP, meta.get("name")))
        return 0

    if verb == "get":
        resource = argv[1] if len(argv) > 1 else ""
        name = argv[2] if len(argv) > 2 and not argv[2].startswith("-") else None
        base = resource.split(".")[0]

        if base in ("pod", "pods"):
            phase = os.environ.get("FAKE_KUBECTL_OPERATOR_POD", "Running")
            healthy = phase == "Running"
            print(json.dumps({"apiVersion": "v1", "kind": "List", "items": [{
                "metadata": {"name": "mobility-operator-controller-manager-7d9f8b6c4-x2k9p",
                             "namespace": "vmware-system-mobility"},
                "status": {"phase": phase if healthy else "Running",
                           "containerStatuses": [{"name": "manager", "ready": healthy,
                                                  "restartCount": 0 if healthy else 17,
                                                  "state": {} if healthy else
                                                  {"waiting": {"reason": phase}}}]},
            }, {
                "metadata": {"name": "coredns-abc", "namespace": "kube-system"},
                "status": {"phase": "Running", "containerStatuses": [{"ready": True}]},
            }]}))
            return 0

        if base in ("namespace", "namespaces", "ns") and name is None:
            mode = os.environ.get("FAKE_KUBECTL_NS_LIST", "")
            if mode == "forbidden":
                sys.stderr.write('Error from server (Forbidden): namespaces is forbidden: User "sso:admin@vsphere.local" '
                                 'cannot list resource "namespaces" in API group "" at the cluster scope\n')
                return 1
            if mode == "timeout":
                sys.stderr.write("Unable to connect to the server: dial tcp 10.0.0.10:443: i/o timeout\n")
                return 1
            system = ["default", "kube-system", "kube-public", "vmware-system-mobility", "svc-tmc-c8", "tkg-system"]
            print(json.dumps({"apiVersion": "v1", "kind": "List", "items": [
                {"metadata": {"name": n}} for n in system + list(data["namespaces"])]}))
            return 0
        if base in ("namespace", "namespaces", "ns"):
            if name in data["namespaces"]:
                print("namespace/{}".format(name))
                return 0
            sys.stderr.write('Error from server (NotFound): namespaces "{}" not found\n'.format(name))
            return 1

        if base == "pods" and "-A" in argv:
            # The operator's pod, as preflight's health check sees it.
            print(json.dumps({"apiVersion": "v1", "kind": "List", "items": [{
                "metadata": {"name": "mobility-operator-controller-manager-7d9f8b6c4-x2k9p",
                             "namespace": "vmware-system-mobility"},
                "status": {"phase": "Running",
                           "containerStatuses": [{"ready": True, "restartCount": 0}]},
            }]}))
            return 0

        if base in ("subnet", "subnets"):
            if name is None and not ns and os.environ.get("FAKE_KUBECTL_SUBNET_LIST") == "forbidden":
                sys.stderr.write('Error from server (Forbidden): subnets.crd.nsx.vmware.com is forbidden: User '
                                 '"sso:admin@vsphere.local" cannot list resource "subnets" in API group '
                                 '"crd.nsx.vmware.com" at the cluster scope\n')
                return 1
            if name is None:
                # A listing: everything seeded for this namespace, shaped like the API.
                # `status.shared` lives on the item (lab, 2026-11-26: that field is under
                # status, not spec) so _find_subnet_elsewhere can read it from this same
                # cluster-wide listing without a second named get.
                items = []
                for key in data["subnets"]:
                    if ns and not key.startswith(ns + "/"):   # no -n means -A
                        continue
                    obj_name = key.split("/", 1)[1]
                    shared = data.get("subnet_shared", {}).get(key)
                    items.append({
                        "apiVersion": "crd.nsx.vmware.com/v1alpha1", "kind": "Subnet",
                        "metadata": {"name": obj_name, "namespace": key.split("/", 1)[0],
                                     "annotations": {"vmware-system-display-name":
                                                     obj_name.replace("subnet-", "")}},
                        "status": ({"shared": shared} if shared is not None else {}),
                    })
                print(json.dumps({"apiVersion": "v1", "kind": "List", "items": items}))
                return 0
            if "{}/{}".format(ns, name) in data["subnets"]:
                print("subnet/{}".format(name))
                return 0
            sys.stderr.write('Error from server (NotFound): subnets "{}" not found\n'.format(name))
            return 1

        if base in ("subnetsets", "networks"):
            sys.stderr.write("error: the server doesn't have a resource type \"{}\"\n".format(base))
            return 1

        if base in ("virtualmachine", "virtualmachines", "vm"):
            # release_rollback's own GET, re-checking for the empty VirtualMachine
            # the still-running child recreates (observed 2026-11-13) in the gap
            # between deleting it and deleting its batch. FAKE_KUBECTL_VM_RECREATE
            # models exactly one such recreation per name, so a test can prove the
            # second delete pass catches it.
            if name is None:
                # release_rollback's read-only candidate lookup: every stored
                # VirtualMachine in this namespace, same shape as a real `get
                # virtualmachines -n ns -o json` List. FAKE_KUBECTL_VM_LIST=
                # forbidden models a namespace user without `list` on this
                # resource -- distinct from "zero candidates", which must
                # not read the same as "could not ask" (CLAUDE.md: never
                # turn a refusal/timeout into "missing").
                if os.environ.get("FAKE_KUBECTL_VM_LIST") == "forbidden":
                    sys.stderr.write(
                        'Error from server (Forbidden): virtualmachines.vmoperator.vmware.com is '
                        'forbidden: User "sso:vm-user@vsphere.local" cannot list resource '
                        '"virtualmachines" in API group "vmoperator.vmware.com" in the namespace '
                        '"{}"\n'.format(ns))
                    return 1
                items = [obj for key, obj in data["vms"].items()
                        if not ns or key.split("/", 1)[0] == ns]
                print(json.dumps({"apiVersion": "v1", "kind": "List", "items": items}))
                return 0
            key = "{}/{}".format(ns, name)
            if (key not in data["vms"] and os.environ.get("FAKE_KUBECTL_VM_RECREATE")
                    and not data["vm_recreated"].get(key)):
                data["vms"][key] = {"apiVersion": "vmoperator.vmware.com/v1alpha2", "kind": "VirtualMachine",
                                    "metadata": {"name": name, "namespace": ns},
                                    "status": {"conditions": []}}
                data["vm_recreated"][key] = True
                save_state(data)
            if key in data["vms"]:
                print(json.dumps(data["vms"][key]))
                return 0
            sys.stderr.write(
                'Error from server (NotFound): virtualmachines.vmoperator.vmware.com "{}" not found\n'.format(name))
            return 1

        if base == "importoperationbatches":
            matches = []
            for key, obj in data["batches"].items():
                obj_ns, obj_name = key.split("/", 1)
                if ns and obj_ns != ns:
                    continue
                if name and obj_name != name:
                    continue
                data["polls"][key] = data["polls"].get(key, 0) + 1
                enriched = json.loads(json.dumps(obj))
                enriched["status"] = {k: v for k, v in build_status(obj, data["polls"][key], key, data).items()
                                      if not k.startswith("_")}
                matches.append(enriched)
            save_state(data)
            if name:
                if not matches:
                    sys.stderr.write('Error from server (NotFound): "{}" not found\n'.format(name))
                    return 1
                print(json.dumps(matches[0]))
            else:
                print(json.dumps({"apiVersion": "v1", "kind": "List", "items": matches}))
            return 0

        if base == "importoperations":
            items = []
            for key, obj in data["batches"].items():
                obj_ns = key.split("/", 1)[0]
                if ns and obj_ns != ns:
                    continue
                status = build_status(obj, data["polls"].get(key, 0), key, data)
                items.extend(child_operations(obj, status))
            print(json.dumps({"apiVersion": "v1", "kind": "List", "items": items}))
            return 0

        sys.stderr.write('error: the server doesn\'t have a resource type "{}"\n'.format(resource))
        return 1

    if verb == "patch":
        name = argv[2]
        key = "{}/{}".format(ns, name)
        if key not in data["batches"]:
            sys.stderr.write('Error from server (NotFound): "{}" not found\n'.format(name))
            return 1
        patch = json.loads(arg_value(argv, "-p", "{}"))
        commit = (patch.get("spec", {}).get("defaultSpec", {})
                  .get("controlAction", {}).get("commitAction"))
        if commit == "Auto":
            data["batches"][key]["_committed"] = True
            data["batches"][key]["spec"]["defaultSpec"].setdefault("controlAction", {})
            data["batches"][key]["spec"]["defaultSpec"]["controlAction"]["commitAction"] = "Auto"
        rollback = (patch.get("spec", {}).get("defaultSpec", {})
                    .get("controlAction", {}).get("rollbackAction"))
        if rollback and data["batches"][key].get("_committed"):
            # Observed 2026-10-01 once the commit gate had been released.
            sys.stderr.write('Error from server (spec.defaultSpec.controlAction.rollbackAction: Invalid '
                             'value: "Immediate": field is immutable): admission webhook '
                             '"default.validating.importoperationbatch.v1alpha3.mobility-operator.vmware.com"'
                             ' denied the request\n')
            return 1
        if rollback:
            # Same effect as `kubectl edit` adding rollbackAction: Immediate.
            data["batches"][key].setdefault("_rollback_poll", data["polls"].get(key, 0))
            data["batches"][key]["spec"]["defaultSpec"].setdefault("controlAction", {})
            data["batches"][key]["spec"]["defaultSpec"]["controlAction"]["rollbackAction"] = rollback
        save_state(data)
        print("importoperationbatch.{}/{} patched".format(GROUP, name))
        return 0

    if verb == "delete":
        resource = argv[1]
        name = argv[2]
        base = resource.split(".")[0]
        if os.environ.get("FAKE_KUBECTL_DELETE_FAILS"):
            sys.stderr.write('Error from server (InternalError): etcdserver: request timed out\n')
            return 1
        if base in ("virtualmachine", "virtualmachines", "vm"):
            # release_rollback deleting the Supervisor VirtualMachine object --
            # UNVERIFIED against a real Supervisor (see engine.py). FAKE_KUBECTL_VM_DELETE=forbidden
            # models a namespace user without delete rights on it.
            if os.environ.get("FAKE_KUBECTL_VM_DELETE") == "forbidden":
                sys.stderr.write(
                    'Error from server (Forbidden): virtualmachines.vmoperator.vmware.com "{}" is forbidden: '
                    'User "sso:vm-user@vsphere.local" cannot delete resource "virtualmachines" in API group '
                    '"vmoperator.vmware.com" in the namespace "{}"\n'.format(name, ns))
                return 1
            data["vms"].pop("{}/{}".format(ns, name), None)
            save_state(data)
            print('virtualmachine.vmoperator.vmware.com/{} deleted'.format(name))
            return 0
        data["batches"].pop("{}/{}".format(ns, name), None)
        save_state(data)
        print('importoperationbatch.{}/{} deleted'.format(GROUP, name))
        return 0

    sys.stderr.write("fake-kubectl: unsupported verb {}\n".format(verb))
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
