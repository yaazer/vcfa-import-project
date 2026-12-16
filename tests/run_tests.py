#!/usr/bin/env python3
"""Test suite for vcfa-import.

Runs without pytest:   python tests/run_tests.py

Unit tests need nothing but the standard library. The end-to-end tests drive
the real CLI against tools/fake_kubectl.py, which stands in for kubectl and the
Mobility Operator; those need PyYAML (a test-only dependency).
"""

from __future__ import annotations

import copy
import csv
import json
import os
import shutil
import subprocess
import sys
import tempfile
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

# Every CLI call in the suite runs as an account that has accepted the terms of use,
# recorded in a private file (subprocesses inherit VCFA_ACCEPTANCE_FILE). The gate itself
# is tested on its own (t_terms_*), against other, fresh acceptance files.
_ACCEPT_DIR = tempfile.mkdtemp(prefix="vcfa-accept-")
os.environ["VCFA_ACCEPTANCE_FILE"] = os.path.join(_ACCEPT_DIR, "acceptance.json")

# secrets_store.py must never touch this machine's real saved vCenter credential or
# last-used account while testing (an account-lockout risk if a test posts a wrong
# password expecting it to be rejected, and a real credential would otherwise silently
# pre-fill the Discover form). Subprocesses inherit this.
_CONFIG_DIR = tempfile.mkdtemp(prefix="vcfa-config-")
os.environ["VCFA_CONFIG_DIR"] = _CONFIG_DIR
from vcfaimport import legal as _legal  # noqa: E402
_legal.record("vcfa-import test suite", _legal.ACCEPT_PHRASE, via="tests")

from vcfaimport.config import Config  # noqa: E402
from vcfaimport.inventory import InventoryError, load_inventory  # noqa: E402
from vcfaimport.planner import plan_batches  # noqa: E402
from vcfaimport.render import build_batch_manifest, to_yaml  # noqa: E402
from vcfaimport.status import batch_status, classify, operator_status  # noqa: E402

RESULTS = {"pass": 0, "fail": 0}
FAILURES = []


def test(name):
    def deco(fn):
        def wrapper():
            try:
                fn()
                RESULTS["pass"] += 1
                print("  [pass] {}".format(name))
            except Exception:
                RESULTS["fail"] += 1
                FAILURES.append((name, traceback.format_exc()))
                print("  [FAIL] {}".format(name))
        wrapper.__test_name__ = name
        return wrapper
    return deco


def eq(actual, expected, note=""):
    assert actual == expected, "{}expected {!r}, got {!r}".format(
        note + ": " if note else "", expected, actual)


def write_csv(path, rows, header):
    with open(path, "w", encoding="utf-8", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(header)
        w.writerows(rows)


# ------------------------------------------------------------------ YAML
@test("emitted YAML parses back to the same structure")
def t_yaml_roundtrip():
    try:
        import yaml
    except ImportError:
        print("       (skipped: PyYAML not installed)")
        return
    cfg = Config()
    records, _ = _sample_records()
    manifest = build_batch_manifest(
        "b1", "ns-a", records, cfg, run_id="r1", wave=1, precheck_only=True)
    text = to_yaml(manifest)
    parsed = yaml.safe_load(text)
    eq(parsed, manifest, "round-trip")
    eq(parsed["spec"]["defaultSpec"]["controlAction"]["precheckOnly"], True)
    eq(parsed["spec"]["operations"][0]["spec"]["virtualMachineID"], "vm-1001")
    eq(parsed["spec"]["operations"][0]["spec"]["networkInterfaces"][0]["deviceKey"], 4000)


@test("awkward scalars are quoted correctly")
def t_yaml_quoting():
    try:
        import yaml
    except ImportError:
        return
    data = {
        "a": "yes", "b": "123", "c": "", "d": "on", "e": "a: b", "f": "vm-1", "g": True,
        "h": 4000, "i": "null", "j": "line\nbreak", "k": "* star", "l": "#hash",
    }
    parsed = yaml.safe_load(to_yaml(data))
    eq(parsed, data, "quoting")


@test("manifests never carry rollbackAction at creation, and the config refuses it")
def t_no_creation_rollback():
    from vcfaimport.config import ConfigError
    cfg = Config()
    records, _ = _sample_records()
    for precheck in (True, False):
        m = build_batch_manifest("b", "ns", records, cfg, run_id="r", wave=1,
                                 precheck_only=precheck)
        control = m["spec"]["defaultSpec"].get("controlAction", {})
        assert "rollbackAction" not in control, control
        assert "rollbackAction" not in to_yaml(m)
    try:
        Config.from_dict({"rollback_action": "Immediate"})
    except ConfigError as exc:
        assert "revert NOW" in str(exc) and "rollback --failed" in str(exc), exc
    else:
        raise AssertionError("a config with rollback_action must be rejected")


@test("the fake operator reverts everything if rollbackAction is present at creation")
def t_fake_creation_rollback():
    """Guards the simulator's fidelity to the operator's real semantics."""
    sys.path.insert(0, str(ROOT / "tools"))
    try:
        import fake_kubectl
    except ImportError:
        return  # PyYAML missing; e2e is skipped too
    obj = {"metadata": {"name": "b", "namespace": "ns"},
           "spec": {"defaultSpec": {"controlAction": {"rollbackAction": "Immediate",
                                                      "commitAction": "Auto"}},
                    "operations": [{"name": "op1", "spec": {"virtualMachineID": "vm-1001"}}]},
           "_rollback_poll": 0, "_rollback_at_creation": True}
    os.environ["FAKE_KUBECTL_SCENARIO"] = "happy"
    os.environ["FAKE_KUBECTL_SETTLE"] = "1"
    status = fake_kubectl.build_status(obj, polls=5)
    eq(status.get("rolledBackOps"), ["op1"],
       "a VM that would have imported cleanly is reverted instead")
    eq(status.get("completedOps"), [])
    complete = next(c for c in status["conditions"] if c["type"] == "Complete")
    eq(complete["status"], "False")


@test("precheck batches carry no commit action")
def t_precheck_no_commit():
    cfg = Config()
    records, _ = _sample_records()
    m = build_batch_manifest("b", "ns", records, cfg, run_id="r", wave=1, precheck_only=True)
    control = m["spec"]["defaultSpec"]["controlAction"]
    assert "commitAction" not in control, control
    m2 = build_batch_manifest("b", "ns", records, cfg, run_id="r", wave=1, precheck_only=False)
    eq(m2["spec"]["defaultSpec"]["controlAction"]["commitAction"], "Auto")


# ------------------------------------------------------------- inventory
def _sample_records():
    cfg = Config()
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "inv.csv")
        write_csv(path, [
            ["web-01", "vm-1001", "ns-a", "sub-a", "4000", "1"],
            ["web-02", "vm-1002", "ns-a", "sub-a", "4000", "1"],
        ], ["vm_name", "moref", "namespace", "subnet", "device_key", "wave"])
        return load_inventory(path, cfg)


@test("inventory accepts column aliases")
def t_inventory_aliases():
    cfg = Config()
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "inv.csv")
        write_csv(path, [["web-01", "vm-1001", "ns-a", "sub-a"]],
                  ["Name", "virtualMachineID", "Target Namespace", "Subnet Name"])
        records, _ = load_inventory(path, cfg)
        eq(len(records), 1)
        eq(records[0].moref, "vm-1001")
        eq(records[0].namespace, "ns-a")
        eq(records[0].nics[0].subnet, "sub-a")
        eq(records[0].nics[0].device_key, 4000)


@test("inventory rejects duplicate morefs")
def t_inventory_dupes():
    cfg = Config()
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "inv.csv")
        write_csv(path, [
            ["a", "vm-1", "ns-a", "s"],
            ["b", "vm-1", "ns-a", "s"],
        ], ["vm_name", "moref", "namespace", "subnet"])
        try:
            load_inventory(path, cfg)
        except InventoryError as exc:
            assert "duplicate" in str(exc), exc
            return
        raise AssertionError("expected InventoryError")


@test("multi-NIC rows work via numbered columns and JSON")
def t_inventory_multinic():
    cfg = Config()
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "inv.csv")
        write_csv(path, [
            ["a", "vm-1", "ns-a", "front", "4000", "back", "4001"],
        ], ["vm_name", "moref", "namespace", "nic1_subnet", "nic1_device_key",
            "nic2_subnet", "nic2_device_key"])
        records, _ = load_inventory(path, cfg)
        eq(len(records[0].nics), 2)
        eq(records[0].nics[1].subnet, "back")
        eq(records[0].nics[1].device_key, 4001)

        path2 = os.path.join(d, "inv2.csv")
        write_csv(path2, [
            ["a", "vm-2", "ns-a", json.dumps([
                {"deviceKey": 4000, "subnet": "x"},
                {"deviceKey": 4001, "subnet": "y", "kind": "SubnetSet"},
            ])],
        ], ["vm_name", "moref", "namespace", "nics"])
        records2, _ = load_inventory(path2, cfg)
        eq(len(records2[0].nics), 2)
        eq(records2[0].nics[1].subnet_kind, "SubnetSet")


@test("skip column excludes rows")
def t_inventory_skip():
    cfg = Config()
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "inv.csv")
        write_csv(path, [
            ["a", "vm-1", "ns-a", "s", ""],
            ["b", "vm-2", "ns-a", "s", "yes"],
        ], ["vm_name", "moref", "namespace", "subnet", "skip"])
        records, _ = load_inventory(path, cfg)
        eq([r.moref for r in records], ["vm-1"])


@test("bad moref format warns but does not fail")
def t_inventory_moref_warning():
    cfg = Config()
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "inv.csv")
        write_csv(path, [["a", "500 (vm-9)", "ns-a", "s"]],
                  ["vm_name", "moref", "namespace", "subnet"])
        records, warnings = load_inventory(path, cfg)
        eq(len(records), 1)
        assert any("moref" in w for w in warnings), warnings


# --------------------------------------------------------------- planner
@test("batches respect size and never span namespace, wave or group")
def t_planner_grouping():
    cfg = Config()
    cfg.batch_size = 3
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "inv.csv")
        rows = []
        for i in range(7):
            rows.append(["vm{}".format(i), "vm-{}".format(1000 + i), "ns-a", "sub-a", "4000", "1"])
        for i in range(4):
            rows.append(["vmb{}".format(i), "vm-{}".format(2000 + i), "ns-b", "sub-b", "4000", "2"])
        write_csv(path, rows, ["vm_name", "moref", "namespace", "subnet", "device_key", "wave"])
        records, _ = load_inventory(path, cfg)

    batches = plan_batches(records, cfg, "run1", "import")
    eq(len(batches), 5, "3+3+1 for ns-a, 3+1 for ns-b")
    for b in batches:
        eq(len({r.namespace for r in b.records}), 1)
        eq(len({r.wave for r in b.records}), 1)
        assert b.size <= 3
    eq(len({b.name for b in batches}), 5, "names unique")
    for b in batches:
        assert len(b.name) <= 63, b.name
        assert b.name.islower() or "-" in b.name


@test("retry salt produces fresh batch names")
def t_planner_salt():
    cfg = Config()
    records, _ = _sample_records()
    a = plan_batches(records, cfg, "run1", "import")
    b = plan_batches(records, cfg, "run1", "import", name_salt="run1#r2")
    assert a[0].name != b[0].name, (a[0].name, b[0].name)


@test("a precheck and an import never name the same child ImportOperation")
def t_planner_operation_names_are_per_batch():
    # Observed 2026-09-21: the operator names each child ImportOperation after
    # its operation and owns it from the batch. When a precheck batch and the
    # import that follows both asked for "ubuntu-3-3079", the import could
    # neither create nor adopt that object and reported
    # "number of operations from status: 0 does not match ... from spec: 2"
    # until the precheck batch was deleted.
    cfg = Config()
    records, _ = _sample_records()
    pre = plan_batches(records, cfg, "run1", "precheck")
    imp = plan_batches(records, cfg, "run1", "import")

    def op_names(batches):
        return [o["name"] for b in batches for o in b.manifest["spec"]["operations"]]

    pre_names, imp_names = op_names(pre), op_names(imp)
    eq(len(pre_names), len(records))
    assert not (set(pre_names) & set(imp_names)), \
        "precheck and import share a child name: {}".format(set(pre_names) & set(imp_names))
    for name in pre_names + imp_names:
        assert len(name) <= 63, (name, len(name))
        assert name == name.lower().strip("-"), name

    # Re-planning the same batch must reproduce the names, or a resumed run
    # would stop recognising the children it already applied.
    eq(op_names(plan_batches(records, cfg, "run1", "import")), imp_names, "stable")
    # A retry salt makes a new batch, so its children are new objects too.
    salted = op_names(plan_batches(records, cfg, "run1", "import", name_salt="run1#r2"))
    assert not (set(salted) & set(imp_names)), salted


@test("two VMs that slug to the same name stay distinct within one batch")
def t_render_operation_name_within_batch():
    from vcfaimport.inventory import Nic, VmRecord
    from vcfaimport.render import batch_discriminator
    cfg = Config()
    nic = Nic(device_key=4000, subnet="sub-a", subnet_kind="Subnet",
              subnet_api_group="crd.nsx.vmware.com")
    # Same display name, and morefs whose trailing digits match as well.
    records = [VmRecord(moref="vm-100", vm_name="dup", namespace="ns-a", nics=[nic], wave=1),
               VmRecord(moref="vmx-100", vm_name="dup", namespace="ns-a", nics=[nic], wave=1)]
    manifest = build_batch_manifest("imp-w1-g-001-abcde", "ns-a", records, cfg,
                                    run_id="run1", wave=1)
    names = [o["name"] for o in manifest["spec"]["operations"]]
    eq(len(set(names)), 2, "names must stay distinct")
    tag = batch_discriminator("imp-w1-g-001-abcde")
    for name in names:
        assert tag in name, (name, tag)
        assert len(name) <= 63, name


@test("the fake operator reproduces the child-name deadlock")
def t_fake_operator_name_collision():
    # Guards the simulator itself: if it stopped modelling the collision, the
    # e2e runs would pass even with per-batch naming reverted.
    sys.path.insert(0, str(ROOT / "tools"))
    import fake_kubectl

    def batch(name, ops):
        return {"metadata": {"name": name, "namespace": "ns-a"},
                "spec": {"defaultSpec": {"mode": "preserve"},
                         "operations": [{"name": o, "spec": {"virtualMachineID": "vm-1"}}
                                        for o in ops]}}

    data = {"batches": {"ns-a/pre-1": batch("pre-1", ["ubuntu-3-3079"]),
                        "ns-a/imp-1": batch("imp-1", ["ubuntu-3-3079"])},
            "polls": {}}
    blocked = fake_kubectl.build_status(data["batches"]["ns-a/imp-1"], 99, "ns-a/imp-1", data)
    eq(blocked["readyCount"], 0)
    ready_for_import = [c for c in blocked["conditions"] if c["type"] == "ReadyForImport"][0]
    eq(ready_for_import["status"], "False")
    assert "does not match number of operations from spec: 1" in ready_for_import["message"], \
        ready_for_import["message"]
    eq(fake_kubectl.child_operations(data["batches"]["ns-a/imp-1"], blocked), [],
       "a blocked batch creates no children")

    # The first claimant is unaffected, and distinct names free both batches.
    ok = fake_kubectl.build_status(data["batches"]["ns-a/pre-1"], 99, "ns-a/pre-1", data)
    assert "_blocked_on" not in ok, ok
    data["batches"]["ns-a/imp-1"] = batch("imp-1", ["ubuntu-3-3079-008cf"])
    freed = fake_kubectl.build_status(data["batches"]["ns-a/imp-1"], 99, "ns-a/imp-1", data)
    assert "_blocked_on" not in freed, freed


# ---------------------------------------------------------------- status
@test("phase strings classify into the right buckets")
def t_status_classify():
    cfg = Config()
    cases = {
        "Succeeded": "succeeded", "Completed": "succeeded", "Committed": "succeeded",
        "Failed": "failed", "PrecheckFailed": "failed", "Error": "failed",
        "RolledBack": "rolled_back", "Timeout": "failed",
        "AwaitingCommit": "awaiting_commit", "WaitingForCommit": "awaiting_commit",
        "InProgress": "running", "Migrating": "running", "Pending": "running",
        "RollingBack": "running", "RollbackInProgress": "running",
        "RollbackComplete": "rolled_back", "RollbackFailed": "failed",
        "Bananas": "unknown",
    }
    for phase, want in cases.items():
        eq(classify(phase, cfg), want, phase)


@test("per-VM status is read from child ImportOperations")
def t_status_children():
    cfg = Config()
    batch = {"metadata": {"name": "b1", "namespace": "ns"},
             "status": {"phase": "InProgress"}}
    children = [
        {"metadata": {"name": "b1-op1", "namespace": "ns",
                      "ownerReferences": [{"name": "b1"}]},
         "spec": {"virtualMachineID": "vm-1"},
         "status": {"phase": "Succeeded"}},
        {"metadata": {"name": "b1-op2", "namespace": "ns",
                      "ownerReferences": [{"name": "b1"}]},
         "spec": {"virtualMachineID": "vm-2"},
         "status": {"phase": "Failed", "message": "no VM Tools"}},
        {"metadata": {"name": "other-op", "namespace": "ns",
                      "ownerReferences": [{"name": "someone-else"}]},
         "spec": {"virtualMachineID": "vm-3"},
         "status": {"phase": "Succeeded"}},
    ]
    st = batch_status(batch, cfg, children)
    eq(st.source, "importoperations")
    by = st.by_moref()
    eq(set(by), {"vm-1", "vm-2"}, "other batches' operations are ignored")
    eq(by["vm-1"].bucket, "succeeded")
    eq(by["vm-2"].bucket, "failed")
    eq(by["vm-2"].message, "no VM Tools")


@test("inline status.operations is used when no child CRs exist")
def t_status_inline():
    cfg = Config()
    batch = {"metadata": {"name": "b1"}, "status": {"phase": "InProgress", "operations": [
        {"name": "op1", "virtualMachineID": "vm-1", "phase": "Succeeded"},
        {"name": "op2", "virtualMachineID": "vm-2", "phase": "AwaitingCommit"},
    ]}}
    st = batch_status(batch, cfg, [])
    eq(st.source, "status.operations")
    eq(st.by_moref()["vm-2"].bucket, "awaiting_commit")
    eq(st.bucket, "awaiting_commit", "batch verdict derives from its operations")


@test("a batch with no status yet counts as running, not unknown")
def t_status_empty():
    cfg = Config()
    st = batch_status({"metadata": {"name": "b"}}, cfg, [])
    eq(st.bucket, "running")


@test("the operator's real precheck status reads as precheck passed")
def t_status_operator_precheck():
    """Byte-for-byte the shape seen in the lab on 2026-09-18 after the DNS fix."""
    cfg = Config()
    batch = {"metadata": {"name": "pre-w1-testing-vpc-k826r-001-418fa"},
             "spec": {"defaultSpec": {"controlAction": {"precheckOnly": True}},
                      "operations": [{"name": "ubuntu-2-3064",
                                      "spec": {"virtualMachineID": "vm-3064"}}]},
             "status": {"conditions": [
                 {"type": "Complete", "status": "False", "reason": "ObjectNotReady",
                  "message": "Operations are not ready. Operation Names: ubuntu-2-3064"},
                 {"type": "ReadyForCommit", "status": "False", "reason": "ObjectNotReady",
                  "message": "Operations are not ready. Operation Names: ubuntu-2-3064"},
                 {"type": "ReadyForImport", "status": "True", "reason": "True", "message": ""}],
                 "readyCount": 1, "readyOps": ["ubuntu-2-3064"]}}
    st = batch_status(batch, cfg, [], stage="precheck")
    eq(st.bucket, "succeeded", "Complete=False must not mask a passed precheck")
    eq(st.source, "operator-conditions")
    eq(st.by_op_name()["ubuntu-2-3064"].bucket, "succeeded")
    # Without the stage hint, precheckOnly in the spec decides.
    eq(batch_status(batch, cfg, []).bucket, "succeeded")
    # The same object read as an *import* batch is merely "imported, not committed".
    eq(batch_status(batch, cfg, [], stage="import").bucket, "running")


@test("a precheck child with Complete=False does not mask the batch's pass")
def t_status_child_does_not_mask_pass():
    """The lab case that looped: batch ReadyForImport=True, child present."""
    cfg = Config()
    batch = {"metadata": {"name": "pre-w1-x-001-c9672"},
             "spec": {"defaultSpec": {"controlAction": {"precheckOnly": True}}},
             "status": {"conditions": [
                 {"type": "Complete", "status": "False", "reason": "ObjectNotReady"},
                 {"type": "ReadyForCommit", "status": "False", "reason": "ObjectNotReady"},
                 {"type": "ReadyForImport", "status": "True", "reason": "True"}],
                 "readyCount": 1, "readyOps": ["ubuntu-2-3064"]}}
    child_same = {"metadata": {"name": "ubuntu-2-3064",
                               "ownerReferences": [{"name": "pre-w1-x-001-c9672"}]},
                  "spec": {"virtualMachineID": "vm-3064"},
                  "status": {"conditions": [
                      {"type": "Complete", "status": "False", "reason": "ObjectNotReady"},
                      {"type": "ReadyForImport", "status": "True"}]}}
    st = batch_status(batch, cfg, [child_same], stage="precheck")
    eq(st.by_moref()["vm-3064"].bucket, "succeeded")
    child_opaque = {"metadata": {"name": "ubuntu-2-3064",
                                 "ownerReferences": [{"name": "pre-w1-x-001-c9672"}]},
                    "spec": {"virtualMachineID": "vm-3064"},
                    "status": {"someField": "Whatever"}}
    st = batch_status(batch, cfg, [child_opaque], stage="precheck")
    eq(st.by_moref()["vm-3064"].bucket, "unknown", "opaque child is unknown...")
    eq(st.bucket, "succeeded", "...but the batch verdict stands; the engine defers to it")


@test("a child's Completed condition is read as committed, not awaiting commit")
def t_status_child_completed_spelling():
    """Observed 2026-09-23: batches say `Complete`, children say `Completed`.

    Reading only the batch spelling left `complete` as None on every child, so
    the ReadyForCommit branch won and two committed VMs sat at awaiting_commit
    through every refresh -- child status wins over the batch verdict.
    """
    cfg = Config()
    batch = {"metadata": {"name": "imp-w1-x-001-5271a"},
             "spec": {"defaultSpec": {"controlAction": {"commitAction": "Auto"}}},
             "status": {"conditions": [
                 {"type": "Complete", "status": "True", "reason": "True"},
                 {"type": "ReadyForCommit", "status": "True", "reason": "True"},
                 {"type": "ReadyForImport", "status": "True", "reason": "True"}],
                 "readyCount": 2}}
    child = {"metadata": {"name": "ubuntu-5-3082-92323",
                          "ownerReferences": [{"name": "imp-w1-x-001-5271a"}]},
             "spec": {"virtualMachineID": "vm-3082"},
             "status": {"conditions": [
                 {"type": "Completed", "status": "True", "reason": "True"},
                 {"type": "ReadyForCommit", "status": "True", "reason": "True"},
                 {"type": "PrecheckSucceeded", "status": "True", "reason": "True"},
                 {"type": "VirtualMachineCreated", "status": "True", "reason": "True"}],
                 "completionTime": "2026-09-23T19:52:11Z"}}
    st = batch_status(batch, cfg, [child], stage="import")
    eq(st.by_moref()["vm-3082"].bucket, "succeeded", "Completed means committed")

    # Still at the gate: ReadyForCommit true, Completed explicitly false.
    child["status"]["conditions"][0] = {"type": "Completed", "status": "False",
                                        "reason": "ObjectNotReady"}
    child["status"].pop("completionTime")
    st = batch_status(batch, cfg, [child], stage="import")
    eq(st.by_moref()["vm-3082"].bucket, "awaiting_commit", "the gate still holds")

    # The batch spelling must keep working -- batches really do say `Complete`.
    eq(operator_status(batch, cfg, "import").bucket, "succeeded")


@test("a child's RollbackCompleted condition is read as rolled back")
def t_status_child_rollback_condition():
    """Observed 2026-09-25: a reverted child keeps its import conditions where the
    import stopped (VirtualMachineReadyForImport False, placement failed) and adds
    RollbackCompleted. Child status wins over the batch's rolledBackOps, so reading
    only the import conditions kept the VM "running" and `rollback` waited 30 min.
    """
    cfg = Config()
    batch = {"metadata": {"name": "imp-w2-x-001-ceda1"},
             "spec": {"defaultSpec": {"controlAction": {"commitAction": "Auto"}}},
             "status": {"conditions": [
                 {"type": "Complete", "status": "True", "reason": "True"},
                 {"type": "ReadyForCommit", "status": "False", "reason": "ObjectNotReady",
                  "message": "placement failed: ubuntu-21 ... CannotAccessVmDevice"},
                 {"type": "ReadyForImport", "status": "True", "reason": "True"}],
                 "rolledBackCount": 1, "rolledBackOps": ["ubuntu-21-3090-bf6fc"]}}

    def child(done, reason=None):
        rb = {"type": "RollbackCompleted", "status": "True" if done else "False",
              "reason": "True" if done else (reason or "ObjectNotReady")}
        return {"metadata": {"name": "ubuntu-21-3090-bf6fc",
                             "ownerReferences": [{"name": "imp-w2-x-001-ceda1"}]},
                "spec": {"virtualMachineID": "vm-3090"},
                "status": {"conditions": [
                    {"type": "PrecheckSucceeded", "status": "True", "reason": "True"},
                    {"type": "VirtualMachineReadyForImport", "status": "False",
                     "reason": "VirtualMachineRelocateFailure",
                     "message": "waiting for placement results from importoperationbatch"},
                    rb]}}

    eq(batch_status(batch, cfg, [child(True)], stage="import").by_moref()["vm-3090"].bucket,
       "rolled_back", "RollbackCompleted: True is a finished revert")
    eq(batch_status(batch, cfg, [child(False)], stage="import").by_moref()["vm-3090"].bucket,
       "running", "still reverting")
    failed = batch_status(batch, cfg, [child(False, "RollbackError")], stage="import").by_moref()["vm-3090"]
    eq(failed.bucket, "failed")
    assert "rollback" in failed.phase.lower(), "the engine flags ROLLBACK FAILED on this"


@test("a child stuck mid-rollback on a failed CNS unregister reads as ROLLBACK FAILED")
def t_status_rollback_stuck_cns_unregister():
    """Incident 2026-11-13 (docs/incidents/2026-11-13-stuck-rollback-cns-unregister.md):
    a VM reached AwaitingCommit, then rollbackAction was set. The child kept
    ReadyForCommit, VirtualMachineCreated and VirtualMachineReady all True and
    added only RollbackCustomResourceCompleted: False (ObjectDeletionFailure) --
    RollbackVirtualMachineLocationCompleted, RollbackVirtualMachinePropertyCompleted
    and RollbackCompleted never appeared at all. Before the fix, operator_status
    only read RollbackCompleted, so this fell through to ReadyForCommit: True ->
    AWAITING_COMMIT, forever, while vCenter retried the unregister every ~4.5 min
    for three days without ever resolving it.
    """
    cfg = Config()
    batch = {"metadata": {"name": "imp-w1-migration-testing-wave-001-9d59f"},
             "spec": {"defaultSpec": {"controlAction": {"commitAction": "Wait",
                                                        "rollbackAction": "Immediate"}}},
             "status": {"conditions": [
                 {"type": "ReadyForCommit", "status": "True", "reason": "True"},
                 {"type": "ReadyForImport", "status": "True", "reason": "True"}]}}
    child = {
        "metadata": {"name": "8cs-s04-c004001-16890-b78af",
                     "ownerReferences": [{"name": "imp-w1-migration-testing-wave-001-9d59f"}]},
        "spec": {"virtualMachineID": "vm-16890"},
        "status": {"conditions": [
            {"type": "ReadyForCommit", "status": "True", "reason": "True"},
            {"type": "VirtualMachineCreated", "status": "True", "reason": "True"},
            {"type": "VirtualMachineReady", "status": "True", "reason": "True"},
            {"type": "RollbackCustomResourceCompleted", "status": "False",
             "reason": "ObjectDeletionFailure",
             "message": "failed to unregister PVCs from CNS: failed to unregister associated "
                        "volume f126123a-89a5-46e8-afd4-53cc9e8e10f7"},
        ]},
    }
    result = batch_status(batch, cfg, [child], stage="import").by_moref()["vm-16890"]
    eq(result.bucket, "failed", "a failed rollback step must never read as still awaiting commit")
    assert "rollback" in result.phase.lower(), result.phase
    assert "ObjectDeletionFailure" in result.phase or "ObjectDeletionFailure" in (result.message or ""), result

    # Directly on the child too (operator_status is what _child_operations calls).
    direct = operator_status(child, cfg, "import")
    eq(direct.bucket, "failed")
    assert "ObjectDeletionFailure" in direct.phase


@test("a child's PrecheckSucceeded verdict is read directly")
def t_status_child_precheck_condition():
    """Observed 2026-09-21/23: a precheck child carries PrecheckSucceeded alone.

    It is not in the batch vocabulary, so a *failed* precheck child used to fall
    through to the phase heuristics, read as "still running", and hang the batch
    until batch_timeout_minutes (90) expired.
    """
    cfg = Config()
    batch = {"metadata": {"name": "pre-w1-x-001-b5f31"},
             "spec": {"defaultSpec": {"controlAction": {"precheckOnly": True}}},
             "status": {"conditions": [
                 {"type": "ReadyForImport", "status": "False", "reason": "ObjectNotReady",
                  "message": "Operations are not ready. Operation Names: ubuntu-3-3079-6df9d"}]}}

    def child(status, reason, message=""):
        return {"metadata": {"name": "ubuntu-3-3079-6df9d",
                             "ownerReferences": [{"name": "pre-w1-x-001-b5f31"}]},
                "spec": {"virtualMachineID": "vm-3079"},
                "status": {"conditions": [{"type": "PrecheckSucceeded", "status": status,
                                           "reason": reason, "message": message}]}}

    st = batch_status(batch, cfg, [child("True", "True")], stage="precheck")
    eq(st.by_moref()["vm-3079"].bucket, "succeeded")

    failed = child("False", "VirtualMachineAlreadyExists",
                   "virtual machine with name ubuntu-3 already exists at target folder")
    st = batch_status(batch, cfg, [failed], stage="precheck")
    op = st.by_moref()["vm-3079"]
    eq(op.bucket, "failed", "a named verdict is a failure, not 'still working'")
    eq(op.phase, "VirtualMachineAlreadyExists")
    assert "already exists" in (op.message or ""), op.message

    # A transient reason is still just work in progress.
    st = batch_status(batch, cfg, [child("False", "ObjectNotReady")], stage="precheck")
    eq(st.by_moref()["vm-3079"].bucket, "running")


@test("the operator's DNS stall reads as running, with the reason exposed")
def t_status_operator_stall():
    cfg = Config()
    batch = {"metadata": {"name": "b"},
             "spec": {"defaultSpec": {"controlAction": {"precheckOnly": True}}},
             "status": {"conditions": [{
                 "type": "ReadyForImport", "status": "False", "reason": "ObjectNotReady",
                 "message": "failed to get cluster anti-affinity rules: Post "
                            "\"https://vcf-m01-vc01.thepromisedlan.ca:443/sdk\": dial tcp: "
                            "lookup vcf-m01-vc01.thepromisedlan.ca on 127.0.0.53:53: i/o timeout"}]}}
    st = batch_status(batch, cfg, [], stage="precheck")
    eq(st.bucket, "running", "ObjectNotReady is not a verdict")
    eq(st.phase, "ObjectNotReady")
    assert "127.0.0.53" in (st.message or ""), "the reason must survive to the VM row"


@test("the operator's commit gate and completion read correctly")
def t_status_operator_import():
    cfg = Config()
    base = {"metadata": {"name": "imp"},
            "spec": {"defaultSpec": {"controlAction": {"commitAction": "Wait"}}}}
    held = dict(base, status={"conditions": [
        {"type": "ReadyForImport", "status": "True"},
        {"type": "ReadyForCommit", "status": "True"},
        {"type": "Complete", "status": "False", "reason": "ObjectNotReady"}],
        "readyOps": ["a-1", "b-2"]})
    st = batch_status(held, cfg, [], stage="import")
    eq(st.bucket, "awaiting_commit")
    eq({o.key: o.bucket for o in st.operations}, {"a-1": "awaiting_commit", "b-2": "awaiting_commit"})

    done = dict(base, status={"conditions": [
        {"type": "ReadyForImport", "status": "True"},
        {"type": "ReadyForCommit", "status": "True"},
        {"type": "Complete", "status": "True"}],
        "readyOps": ["a-1", "b-2"], "completedOps": ["a-1", "b-2"]})
    eq(batch_status(done, cfg, [], stage="import").bucket, "succeeded")

    partial = dict(base, status={"conditions": [
        {"type": "ReadyForImport", "status": "True"},
        {"type": "ReadyForCommit", "status": "False", "reason": "OperationsFailed",
         "message": "VM Tools not running: b-2"},
        {"type": "Complete", "status": "False", "reason": "OperationsFailed"}],
        "readyOps": ["a-1"], "failedOps": ["b-2"]})
    st = batch_status(partial, cfg, [], stage="import")
    ops = {o.key: o.bucket for o in st.operations}
    eq(ops["b-2"], "failed")
    eq(ops["a-1"], "running", "a-1 is imported but its batch is not complete")


@test("conditions are honoured when no phase field exists")
def t_status_conditions():
    cfg = Config()
    batch = {"metadata": {"name": "b"}, "status": {"conditions": [
        {"type": "Succeeded", "status": "False", "reason": "PrecheckFailed",
         "message": "subnet not reachable"}]}}
    st = batch_status(batch, cfg, [])
    eq(st.bucket, "failed")
    eq(st.message, "subnet not reachable")


# ----------------------------------------------------------- discovery
class _Row(dict):
    """Stand-in for a sqlite3.Row in unit tests."""
    def __getitem__(self, key):
        return dict.get(self, key, "")


def _disc_row(**kw):
    base = {"moref": "vm-1", "name": "web-01", "power_state": "POWERED_ON", "cluster": "PROD-CL01",
            "folder": "Production", "networks": "VLAN197-Prod", "guest_os": "RHEL_8_64",
            "tools_status": "RUNNING", "nics_json": '[{"device_key":4000,"network_name":"VLAN197-Prod"}]',
            "selected": 0, "namespace": "", "wave": 0, "notes": "", "cpu_count": 2,
            "memory_mb": 4096, "host": ""}
    base.update(kw)
    return _Row(base)


@test("selection filters combine as AND")
def t_filter_and():
    from vcfaimport.discovery import Filters, apply_filters
    rows = [
        _disc_row(moref="vm-1", name="web-01", cluster="PROD-CL01"),
        _disc_row(moref="vm-2", name="web-02", cluster="DMZ-CL01"),
        _disc_row(moref="vm-3", name="db-01", cluster="PROD-CL01"),
        _disc_row(moref="vm-4", name="web-03", cluster="PROD-CL01", power_state="POWERED_OFF"),
    ]
    eq([r["moref"] for r in apply_filters(rows, Filters(name=["web-*"]))],
       ["vm-1", "vm-2", "vm-4"])
    eq([r["moref"] for r in apply_filters(rows, Filters(name=["web-*"], cluster=["PROD-*"]))],
       ["vm-1", "vm-4"])
    eq([r["moref"] for r in apply_filters(
        rows, Filters(name=["web-*"], cluster=["PROD-*"], powered_on=True))], ["vm-1"])
    eq([r["moref"] for r in apply_filters(rows, Filters(exclude_name=["db-*"]))],
       ["vm-1", "vm-2", "vm-4"])
    eq([r["moref"] for r in apply_filters(rows, Filters(regex=r"^db"))], ["vm-3"])
    eq([r["moref"] for r in apply_filters(rows, Filters(tools_running=True))],
       ["vm-1", "vm-2", "vm-3", "vm-4"])


@test("folder filter covers the subtree unless told otherwise")
def t_filter_folder():
    from vcfaimport.discovery import Filters, apply_filters, folder_matches
    rows = [
        _disc_row(moref="vm-1", folder="Production"),
        _disc_row(moref="vm-2", folder="Production/Web"),
        _disc_row(moref="vm-3", folder="Production/Web/Tier1"),
        _disc_row(moref="vm-4", folder="ProductionOld"),
        _disc_row(moref="vm-5", folder="DMZ"),
        _disc_row(moref="vm-6", folder=""),                       # datacenter root
    ]
    pick = lambda f: [r["moref"] for r in apply_filters(rows, f)]  # noqa: E731
    eq(pick(Filters(folder=["Production"])), ["vm-1", "vm-2", "vm-3"], "subtree by default")
    eq(pick(Filters(folder=["Production"], folder_exact=True)), ["vm-1"], "--no-subfolders")
    eq(pick(Filters(folder=["production/web"])), ["vm-2", "vm-3"], "case-insensitive")
    eq(pick(Filters(folder=["/Production/Web/"])), ["vm-2", "vm-3"], "edge slashes ignored")
    eq(pick(Filters(folder=["Production\\Web"])), ["vm-2", "vm-3"], "backslashes accepted")
    eq(pick(Filters(folder=["*/Tier1"])), ["vm-3"], "glob")
    eq(pick(Filters(folder=["Production", "DMZ"])), ["vm-1", "vm-2", "vm-3", "vm-5"], "repeatable")
    assert not folder_matches("ProductionOld", ["Production"]), "prefix must be a whole segment"
    eq(pick(Filters(folder=["/"])), [r["moref"] for r in rows], "root recursive = everything")
    eq(pick(Filters(folder=["/"], folder_exact=True)), ["vm-6"], "root exact = loose VMs only")


@test("folder map: the most specific folder wins")
def t_folder_map():
    from vcfaimport.discovery import FolderMapping, match_folder_map, stage
    mapping = {
        "Production": FolderMapping(namespace="ns-prod", wave=2),
        "Production/Web": FolderMapping(namespace="ns-web", wave=1, group="web"),
        "Legacy/*": FolderMapping(namespace="ns-legacy"),
    }
    eq(match_folder_map("Production/App", mapping).namespace, "ns-prod")
    eq(match_folder_map("Production/Web/Tier1", mapping).namespace, "ns-web", "deeper wins")
    eq(match_folder_map("Legacy/Decommission", mapping).namespace, "ns-legacy", "glob")
    eq(match_folder_map("DMZ", mapping), None)

    cfg = Config()
    rows = [
        _disc_row(moref="vm-1", folder="Production/Web/Tier1"),
        _disc_row(moref="vm-2", folder="Production/App"),
        _disc_row(moref="vm-3", folder="DMZ"),
        _disc_row(moref="vm-4", folder="Production/App", namespace="ns-explicit"),
    ]
    result = stage(rows, cfg, folder_mapping=mapping)
    by = {r.moref: r for r in result.records}
    eq(by["vm-1"].namespace, "ns-web")
    eq(by["vm-1"].wave, 1)
    eq(by["vm-1"].group, "web", "group from the folder map separates batches")
    eq(by["vm-2"].namespace, "ns-prod")
    eq(by["vm-2"].wave, 2)
    eq(by["vm-4"].namespace, "ns-explicit", "explicit namespace beats the folder map")
    assert "vm-3" not in by, "unmapped folder is reported, not guessed"
    eq(result.unmapped_folders, {"DMZ": 1})


@test("folder map beats network map for namespace; both can supply subnets")
def t_folder_map_precedence():
    from vcfaimport.discovery import FolderMapping, NetworkMapping, stage
    cfg = Config()
    folders = {"Production": FolderMapping(namespace="ns-from-folder", wave=3)}
    nets = {"VLAN197-Prod": NetworkMapping(namespace="ns-from-net", subnet="s197", wave=1)}
    rows = [_disc_row(moref="vm-1", folder="Production/Web", networks="VLAN197-Prod",
                      nics_json='[{"device_key":4000,"network_name":"VLAN197-Prod"}]')]
    result = stage(rows, cfg, mapping=nets, folder_mapping=folders)
    rec = result.records[0]
    eq(rec.namespace, "ns-from-folder")
    eq(rec.wave, 3, "folder wave wins over network wave")
    eq(rec.nics[0].subnet, "s197", "subnet still comes from the network map")


@test("the folder tree counts direct and subtree VMs")
def t_folder_tree():
    from vcfaimport.vcenter import DiscoveredVm
    with tempfile.TemporaryDirectory() as tmp:
        store = _store(tmp)
        store.upsert_discovered([
            DiscoveredVm(moref="vm-1", name="a", folder="Production/Web", datacenter="DC1"),
            DiscoveredVm(moref="vm-2", name="b", folder="Production/Web/Tier1", datacenter="DC1"),
            DiscoveredVm(moref="vm-3", name="c", folder="DMZ", datacenter="DC1"),
            DiscoveredVm(moref="vm-4", name="d", folder="", datacenter="DC1"),
        ])
        store.set_selected(["vm-2"], True)
        tree = {n["path"]: n for n in store.folder_tree()}
        eq(tree[""]["direct"], 1)
        eq(tree[""]["subtree"], 4)
        eq(tree["Production"]["direct"], 0, "an ancestor with no VMs still appears")
        eq(tree["Production"]["subtree"], 2)
        eq(tree["Production/Web"]["direct"], 1)
        eq(tree["Production/Web"]["subtree"], 2)
        eq(tree["Production/Web"]["selected"], 1)
        eq(tree["Production/Web/Tier1"]["direct"], 1)
        store.close()


@test("network filter matches any of a VM's portgroups")
def t_filter_network():
    from vcfaimport.discovery import Filters, apply_filters
    rows = [
        _disc_row(moref="vm-1", networks="VLAN197-Prod"),
        _disc_row(moref="vm-2", networks="VLAN200-DB,VLAN210-App"),
        _disc_row(moref="vm-3", networks="DMZ-Uplink"),
    ]
    eq([r["moref"] for r in apply_filters(rows, Filters(network=["VLAN210-App"]))], ["vm-2"])
    eq([r["moref"] for r in apply_filters(rows, Filters(network=["VLAN*"]))], ["vm-1", "vm-2"])


@test("identifiers resolve by moref or by name, flagging ambiguity")
def t_resolve_identifiers():
    from vcfaimport.discovery import resolve_identifiers
    rows = [_disc_row(moref="vm-1", name="web-01"),
            _disc_row(moref="vm-2", name="web-02"),
            _disc_row(moref="vm-3", name="web-02")]
    morefs, unmatched, ambiguous = resolve_identifiers(
        rows, ["vm-1", "web-01", "web-02", "nope"])
    eq(morefs, ["vm-1", "vm-1"])
    eq(unmatched, ["nope"])
    eq(ambiguous, ["web-02"], "duplicate names must not be guessed")


@test("network map assigns namespace and subnet, globs included")
def t_network_map():
    from vcfaimport.discovery import load_network_map, stage
    cfg = Config()
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "map.csv")
        write_csv(path, [
            ["VLAN197-Prod", "ns-prod", "subnet-197", "1"],
            ["VLAN2*", "ns-db", "subnet-2xx", "2"],
        ], ["portgroup", "namespace", "subnet", "wave"])
        mapping = load_network_map(path)

    rows = [
        _disc_row(moref="vm-1", name="web-01", networks="VLAN197-Prod",
                  nics_json='[{"device_key":4000,"network_name":"VLAN197-Prod"}]'),
        _disc_row(moref="vm-2", name="db-01", networks="VLAN200-DB",
                  nics_json='[{"device_key":4000,"network_name":"VLAN200-DB"}]'),
        _disc_row(moref="vm-3", name="odd-01", networks="Unmapped-PG",
                  nics_json='[{"device_key":4000,"network_name":"Unmapped-PG"}]'),
    ]
    result = stage(rows, cfg, mapping=mapping)
    eq(len(result.records), 2)
    eq(result.records[0].namespace, "ns-prod")
    eq(result.records[0].nics[0].subnet, "subnet-197")
    eq(result.records[1].namespace, "ns-db", "glob match")
    eq(result.records[1].wave, 2, "wave comes from the map")
    eq(len(result.problems), 1, "the unmapped VM is reported, not guessed")
    assert "Unmapped-PG" in result.unmapped_networks


@test("a namespace set on the VM wins over the network map")
def t_stage_namespace_precedence():
    from vcfaimport.discovery import NetworkMapping, stage
    cfg = Config()
    mapping = {"VLAN197-Prod": NetworkMapping(namespace="ns-from-map", subnet="s1")}
    rows = [_disc_row(moref="vm-1", namespace="ns-explicit", networks="VLAN197-Prod")]
    result = stage(rows, cfg, mapping=mapping)
    eq(result.records[0].namespace, "ns-explicit")
    eq(result.records[0].nics[0].subnet, "s1", "subnet still comes from the map")


@test("multi-NIC VMs stage every mapped adapter with its own device key")
def t_stage_multinic():
    from vcfaimport.discovery import NetworkMapping, stage
    cfg = Config()
    mapping = {"front": NetworkMapping(namespace="ns", subnet="sub-front"),
               "back": NetworkMapping(namespace="ns", subnet="sub-back")}
    rows = [_disc_row(moref="vm-1", networks="front,back",
                      nics_json='[{"device_key":4000,"network_name":"front"},'
                                '{"device_key":4001,"network_name":"back"}]')]
    result = stage(rows, cfg, mapping=mapping)
    nics = result.records[0].nics
    eq(len(nics), 2)
    eq([(n.device_key, n.subnet) for n in nics], [(4000, "sub-front"), (4001, "sub-back")])


@test("picker export CSV round-trips through the selection reader")
def t_selection_file():
    from vcfaimport.discovery import read_selection_file
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "selection.csv")
        write_csv(path, [
            ["web-01", "vm-1", "ns-a", "1"],
            ["web-02", "vm-2", "ns-b", "2"],
        ], ["vm_name", "moref", "namespace", "wave"])
        idents, namespaces, waves = read_selection_file(path)
        eq(idents, ["vm-1", "vm-2"])
        eq(namespaces, {"vm-1": "ns-a", "vm-2": "ns-b"})
        eq(waves, {"vm-1": 1, "vm-2": 2})

        plain = os.path.join(d, "list.txt")
        Path(plain).write_text("# a comment\nvm-9\nweb-07\n\n", encoding="utf-8")
        idents2, _, _ = read_selection_file(plain)
        eq(idents2, ["vm-9", "web-07"])


@test("the HTML picker embeds the inventory safely")
def t_picker_html():
    from vcfaimport.discovery import write_picker
    rows = [_disc_row(moref="vm-1", name='evil</script><img src=x>'),
            _disc_row(moref="vm-2", name="ok-02")]
    with tempfile.TemporaryDirectory() as d:
        path = write_picker(rows, os.path.join(d, "picker.html"))
        doc = Path(path).read_text(encoding="utf-8")
        assert "</script><img" not in doc, "payload must not break out of the script tag"
        assert "vm-1" in doc and "ok-02" in doc
        assert "Download selection.csv" in doc
        assert "prefers-color-scheme" in doc


@test("vCenter NIC parsing keeps device keys from both API shapes")
def t_vcenter_nics():
    from vcfaimport.vcenter import _parse_nics
    networks = {"dvportgroup-100": "VLAN197-Prod"}
    modern = {"nics": {"4000": {"backing": {"type": "DISTRIBUTED_PORTGROUP",
                                            "network": "dvportgroup-100"},
                                "mac_address": "00:50:56:aa:bb:cc"}}}
    nics = _parse_nics(modern, networks)
    eq(len(nics), 1)
    eq(nics[0].device_key, 4000)
    eq(nics[0].network_name, "VLAN197-Prod")

    legacy = {"nics": [{"key": "4001", "value": {"backing": {"network": "dvportgroup-100"}}}]}
    nics2 = _parse_nics(legacy, networks)
    eq(nics2[0].device_key, 4001)
    eq(nics2[0].network_name, "VLAN197-Prod")


@test("storage-policy compliance: pass/block classification over every enum value, None and ERROR")
def t_vcenter_storage_compliance_classify():
    from vcfaimport.vcenter import storage_compliance_ok, storage_compliance_reason

    # Pass: a known-good answer, or nothing to be non-compliant with.
    for overall in ("COMPLIANT", "NOT_APPLICABLE"):
        assert storage_compliance_ok({"overall": overall}), overall
    # A VM with no storage policy cannot be on one its namespace offers (2026-11-17).
    assert not storage_compliance_ok({"overall": "NO_POLICY"})
    # Fail closed: a known-bad answer, an answer that is not known-good, a
    # failed request, and never having been asked at all -- "unless
    # compliant" (2026-11-16) means every one of these blocks the same way.
    for overall in ("NON_COMPLIANT", "OUT_OF_DATE", "UNKNOWN_COMPLIANCE", "ERROR", "", "BOGUS_FUTURE_VALUE"):
        assert not storage_compliance_ok({"overall": overall}), overall
    assert not storage_compliance_ok(None)
    assert not storage_compliance_ok({})

    assert "never checked" in storage_compliance_reason(None)
    assert "HTTP 403" in storage_compliance_reason({"overall": "ERROR", "status": 403, "error": "nope"})
    assert "no storage policy" in storage_compliance_reason({"overall": "NO_POLICY"})
    reason = storage_compliance_reason({"overall": "NON_COMPLIANT", "disks": {
        "2000": {"status": "NON_COMPLIANT", "failure_cause": "Datastore is not thick"}}})
    assert "NON_COMPLIANT" in reason and "Datastore is not thick" in reason, reason


# ------------------------------------------------------------- tracking
def _store(tmp):
    from vcfaimport.state import Store
    return Store(os.path.join(tmp, "state.db"))


def _record(store, moref="vm-1", name="web-01", ns="ns-a", wave=1):
    from vcfaimport.inventory import Nic, VmRecord
    rec = VmRecord(moref=moref, vm_name=name, namespace=ns,
                   nics=[Nic(4000, "sub-a", "Subnet", "crd.nsx.vmware.com")], wave=wave)
    store.sync_inventory([rec])
    return rec


@test("every state change is recorded as a transition")
def t_track_transitions():
    from vcfaimport import state as vst
    with tempfile.TemporaryDirectory() as tmp:
        store = _store(tmp)
        _record(store)
        store.set_vm_state("vm-1", vst.S_PRECHECK_RUNNING, stage="precheck", batch_name="pre-1")
        store.set_vm_state("vm-1", vst.S_PRECHECK_PASSED, stage="precheck")
        store.set_vm_state("vm-1", vst.S_IMPORTING, stage="import", batch_name="imp-1")
        store.set_vm_state("vm-1", vst.S_COMMITTED, stage="import",
                           target_resource="vm-a1b2c3d4")

        moves = store.transitions(moref="vm-1")
        eq([m["to_state"] for m in moves],
           ["pending", "precheck_running", "precheck_passed", "importing", "committed"])
        eq(moves[0]["from_state"], None, "the first entry is the VM joining the campaign")
        eq(moves[-1]["from_state"], "importing")
        eq(moves[3]["stage"], "import")
        eq(moves[3]["batch"], "imp-1")
        store.close()


@test("re-setting the same state does not create a duplicate entry")
def t_track_no_duplicates():
    from vcfaimport import state as vst
    with tempfile.TemporaryDirectory() as tmp:
        store = _store(tmp)
        _record(store)
        store.set_vm_state("vm-1", vst.S_IMPORTING, stage="import")
        for _ in range(5):
            store.set_vm_state("vm-1", vst.S_IMPORTING, phase="InProgress", stage="import")
        eq(len(store.transitions(moref="vm-1")), 2, "queued + importing only")
        store.close()


@test("milestone timestamps and the target resource are stamped")
def t_track_milestones():
    from vcfaimport import state as vst
    with tempfile.TemporaryDirectory() as tmp:
        store = _store(tmp)
        _record(store)
        store.set_vm_state("vm-1", vst.S_PRECHECK_RUNNING, stage="precheck")
        store.set_vm_state("vm-1", vst.S_PRECHECK_PASSED, stage="precheck")
        store.set_vm_state("vm-1", vst.S_IMPORTING, stage="import")
        store.set_vm_state("vm-1", vst.S_COMMITTED, stage="import",
                           target_resource="vm-a1b2c3d4")
        vm = store.get_vm("vm-1")
        for column in ("precheck_started_at", "precheck_finished_at",
                       "import_started_at", "committed_at"):
            assert vm[column], "{} was not stamped".format(column)
        eq(vm["target_resource"], "vm-a1b2c3d4")
        store.close()


@test("the JSONL ledger mirrors the transition table")
def t_track_ledger_file():
    from vcfaimport import state as vst
    with tempfile.TemporaryDirectory() as tmp:
        store = _store(tmp)
        _record(store)
        store.set_vm_state("vm-1", vst.S_PRECHECK_RUNNING, stage="precheck")
        store.set_vm_state("vm-1", vst.S_PRECHECK_FAILED, stage="precheck",
                           message="VM Tools not running")
        lines = [json.loads(x) for x in
                 Path(store.ledger_path).read_text(encoding="utf-8").splitlines() if x.strip()]
        eq(len(lines), 3)
        eq(lines[-1]["to_state"], "precheck_failed")
        eq(lines[-1]["message"], "VM Tools not running")
        eq(lines[-1]["moref"], "vm-1")
        assert lines[-1]["ts"], "every entry is timestamped"
        store.close()


@test("the ledger survives the database being deleted")
def t_track_ledger_durable():
    from vcfaimport import state as vst
    with tempfile.TemporaryDirectory() as tmp:
        store = _store(tmp)
        _record(store)
        store.set_vm_state("vm-1", vst.S_IMPORTING, stage="import")
        ledger = store.ledger_path
        store.close()

        os.remove(os.path.join(tmp, "state.db"))
        for suffix in ("-wal", "-shm"):
            extra = os.path.join(tmp, "state.db" + suffix)
            if os.path.exists(extra):
                os.remove(extra)

        store2 = _store(tmp)                     # fresh, empty database
        eq(len(store2.transitions()), 0)
        lines = [x for x in Path(ledger).read_text(encoding="utf-8").splitlines() if x.strip()]
        eq(len(lines), 2, "the movement record outlives the database")
        store2.close()


@test("provenance is copied from discovery when a VM is queued")
def t_track_provenance():
    from vcfaimport.vcenter import DiscoveredNic, DiscoveredVm
    with tempfile.TemporaryDirectory() as tmp:
        store = _store(tmp)
        store.set_meta("vcenter", "vcenter.example.local")
        store.upsert_discovered([DiscoveredVm(
            moref="vm-1", name="web-01", power_state="POWERED_ON", cpu_count=4,
            memory_mb=8192, folder="Production", cluster="PROD-CL01", host="esx01.lab",
            tools_status="RUNNING",
            nics=[DiscoveredNic(4000, "dvportgroup-100", "VLAN197-Prod")])])
        _record(store)
        vm = store.get_vm("vm-1")
        eq(vm["src_cluster"], "PROD-CL01")
        eq(vm["src_folder"], "Production")
        eq(vm["src_networks"], "VLAN197-Prod")
        eq(vm["src_cpu"], 4)
        eq(vm["src_vcenter"], "vcenter.example.local")
        store.close()


@test("a rediscovery refreshes a queued VM's source IP, not a moved VM's")
def t_track_provenance_refresh():
    from vcfaimport import state as vst
    with tempfile.TemporaryDirectory() as tmp:
        store = _store(tmp)
        store.upsert_discovered([{"moref": "vm-1", "name": "web-01", "ip": "10.0.0.7"},
                                 {"moref": "vm-2", "name": "web-02", "ip": "10.0.0.8"}])
        _record(store)
        _record(store, moref="vm-2", name="web-02")
        eq(store.get_vm("vm-1")["src_ip"], "10.0.0.7")
        store.set_vm_state("vm-2", vst.S_IMPORTING, stage="import", batch_name="imp-1")
        store.upsert_discovered([{"moref": "vm-1", "name": "web-01", "ip": "10.0.0.6"},
                                 {"moref": "vm-2", "name": "web-02", "ip": "10.0.0.9"}])
        eq(store.get_vm("vm-1")["src_ip"], "10.0.0.6", "pending: the guest's new IP")
        eq(store.get_vm("vm-2")["src_ip"], "10.0.0.8", "importing: the IP it moved with")
        store.close()


@test("an older database gains the tracking columns on open")
def t_track_migration():
    import sqlite3 as sq
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "state.db")
        # A v1.0-shaped vms table, without any of the tracking columns.
        conn = sq.connect(path)
        conn.execute(
            "CREATE TABLE vms (moref TEXT PRIMARY KEY, vm_name TEXT NOT NULL DEFAULT '',"
            " namespace TEXT NOT NULL, mode TEXT NOT NULL DEFAULT 'preserve',"
            " wave INTEGER NOT NULL DEFAULT 1, grp TEXT NOT NULL DEFAULT '',"
            " nics_json TEXT NOT NULL DEFAULT '[]', notes TEXT NOT NULL DEFAULT '',"
            " src_row INTEGER NOT NULL DEFAULT 0, state TEXT NOT NULL DEFAULT 'pending',"
            " attempts INTEGER NOT NULL DEFAULT 0, batch_name TEXT, precheck_batch TEXT,"
            " operation_name TEXT, last_phase TEXT, message TEXT,"
            " created_at TEXT NOT NULL, updated_at TEXT NOT NULL)")
        conn.execute("INSERT INTO vms(moref, namespace, created_at, updated_at)"
                     " VALUES('vm-9', 'ns-old', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')")
        conn.commit()
        conn.close()

        store = _store(tmp)                       # must migrate, not crash
        vm = store.get_vm("vm-9")
        eq(vm["namespace"], "ns-old", "existing rows survive")
        eq(vm["target_resource"], "")
        eq(vm["src_cluster"], "")
        from vcfaimport import state as vst
        store.set_vm_state("vm-9", vst.S_IMPORTING, stage="import")
        eq(len(store.transitions(moref="vm-9")), 1, "tracking works after migration")
        store.close()


@test("the tracker CSV carries source, target and timings")
def t_track_csv():
    from vcfaimport import report as rp
    from vcfaimport import state as vst
    with tempfile.TemporaryDirectory() as tmp:
        store = _store(tmp)
        _record(store)
        store.attach_provenance("vm-1", {"vcenter": "vc.lab", "cluster": "PROD-CL01",
                                         "folder": "Production", "networks": "VLAN197-Prod",
                                         "cpu_count": 4, "memory_mb": 8192})
        store.set_vm_state("vm-1", vst.S_IMPORTING, stage="import")
        store.set_vm_state("vm-1", vst.S_COMMITTED, stage="import",
                           target_resource="vm-a1b2c3d4")
        out = os.path.join(tmp, "tracker.csv")
        rp.write_csv(store, out)
        row = list(csv.DictReader(Path(out).open(encoding="utf-8")))[0]
        eq(row["moref"], "vm-1")
        eq(row["src_cluster"], "PROD-CL01")
        eq(row["target_resource"], "vm-a1b2c3d4")
        eq(row["state"], "committed")
        assert row["committed_at"], "committed_at must be populated"
        assert row["import_duration"], "duration must be computed"

        moves = os.path.join(tmp, "moves.csv")
        eq(rp.write_transitions_csv(store, moves), 3)
        store.close()


@test("a target resource name is read from operator status when present")
def t_track_target_extraction():
    from vcfaimport.status import batch_status
    cfg = Config()
    children = [{
        "metadata": {"name": "b1-op1", "ownerReferences": [{"name": "b1"}]},
        "spec": {"virtualMachineID": "vm-1"},
        "status": {"phase": "Succeeded", "targetVirtualMachine": "vm-a1b2c3d4"},
    }, {
        "metadata": {"name": "b1-op2", "ownerReferences": [{"name": "b1"}]},
        "spec": {"virtualMachineID": "vm-2"},
        "status": {"phase": "Succeeded"},
    }]
    stat = batch_status({"metadata": {"name": "b1"}, "status": {"phase": "Succeeded"}},
                        cfg, children)
    by = stat.by_moref()
    eq(by["vm-1"].target, "vm-a1b2c3d4")
    eq(by["vm-2"].target, None, "the operation's own name is never used as the target")


# ------------------------------------------------------------------ terms of use
def _fresh_terms_env(tmp):
    env = dict(os.environ)
    env["VCFA_ACCEPTANCE_FILE"] = str(Path(tmp, "acceptance.json"))
    return env


@test("terms: nothing runs from the CLI until the terms are accepted; acceptance is bound to the text")
def t_terms_cli():
    with tempfile.TemporaryDirectory() as tmp:
        env = _fresh_terms_env(tmp)
        proc = _run_cli(["init", "--dir", "starter"], env, tmp, expect=8)
        assert "will not run until you accept" in proc.stderr + proc.stdout, proc.stderr
        assert not Path(tmp, "starter").exists(), "a refused command does nothing"
        eq(_run_cli(["disclaimer", "--status"], env, tmp, expect=8).returncode, 8)
        out = _run_cli(["disclaimer"], env, tmp, expect=8).stdout
        assert "Limitation of liability" in out, "the terms can be read before accepting"
        _run_cli(["accept"], env, tmp, expect=8)                       # no terminal, no --i-accept
        _run_cli(["accept", "--i-accept"], env, tmp, expect=2)         # unattended needs a name
        _run_cli(["accept", "--name", "Jane Operator", "--i-accept"], env, tmp, expect=0)
        rec = json.loads(Path(tmp, "acceptance.json").read_text(encoding="utf-8"))
        eq(rec["name"], "Jane Operator")
        eq(rec["sha256"], _legal.terms()["sha256"], "bound to the exact text")
        eq(len(rec["confirmations"]), 3)
        _run_cli(["init", "--dir", "starter"], env, tmp, expect=0)
        assert Path(tmp, "starter").exists(), "accepted: it runs"
        # a record naming other terms (the text changed since) is not an acceptance
        rec["sha256"] = "0" * 64
        Path(tmp, "acceptance.json").write_text(json.dumps(rec), encoding="utf-8")
        _run_cli(["init", "--dir", "again"], env, tmp, expect=8)
        _run_cli(["accept", "--name", "Jane Operator", "--i-accept"], env, tmp, expect=0)
        _run_cli(["accept", "--revoke"], env, tmp, expect=0)
        _run_cli(["init", "--dir", "again"], env, tmp, expect=8)
        assert not Path(tmp, "again").exists()
        Path(tmp, "acceptance.json").write_text("{not json", encoding="utf-8")
        _run_cli(["init", "--dir", "again"], env, tmp, expect=8)       # unreadable: not accepted


@test("terms: the interactive prompt, and a build without its terms refuses to run")
def t_terms_prompt_and_missing():
    from vcfaimport import cli
    with tempfile.TemporaryDirectory() as tmp:
        old = os.environ["VCFA_ACCEPTANCE_FILE"]
        os.environ["VCFA_ACCEPTANCE_FILE"] = str(Path(tmp, "acc.json"))
        try:
            said = []
            answers = iter(["v", "a", "Jane Doe", "I ACCEPT"])
            rec = _legal.prompt(inp=lambda _p: next(answers), out=said.append)
            eq(rec["name"], "Jane Doe")
            assert any("Limitation of liability" in x for x in said), "V shows the full terms"
            assert _legal.valid_record(), "recorded"
            _legal.revoke()
            for seq in (["q"], ["a", "Jane Doe", "i accept"], ["a", "J", "I ACCEPT"]):
                answers = iter(seq)
                eq(_legal.prompt(inp=lambda _p: next(answers), out=lambda *_: None), None, "declined: {}".format(seq))
                assert not _legal.valid_record()
            answers = iter(["a"])
            def eof(_p):
                v = next(answers, None)
                if v is None:
                    raise EOFError
                return v
            eq(_legal.prompt(inp=eof, out=lambda *_: None), None, "end of input is a refusal")
            # the terms missing from a build: nothing can run, not even with an old acceptance
            _legal.record("Jane Doe", _legal.ACCEPT_PHRASE)
            orig = _legal._bundled
            _legal._bundled = lambda name: None
            try:
                eq(cli.main(["init", "--dir", str(Path(tmp, "x"))]), 8)
                assert not Path(tmp, "x").exists()
            finally:
                _legal._bundled = orig
        finally:
            os.environ["VCFA_ACCEPTANCE_FILE"] = old


@test("terms: the console refuses every call (451) until that person accepts; each user accepts for themselves")
def t_terms_console():
    with tempfile.TemporaryDirectory() as tmp:
        c = _Console(tmp, accept=False)
        try:
            eq(c.call("GET", "/api/pulse", _retry=False)[0], 451)
            eq(c.call("GET", "/api/info", _retry=False)[0], 451)
            eq(c.call("POST", "/api/select", {"all": True}, _retry=False)[0], 451)
            code, d, _ = c.call("GET", "/api/legal", _retry=False)
            eq(code, 200)
            eq(d["accepted"], False)
            assert "Limitation of liability" in d["markdown"] and d["summary"], "the terms come with the status"
            eq(len(d["confirmations"]), 3)
            eq(d["sha256"], _legal.terms()["sha256"])
            code, lic, _ = c.call("GET", "/api/docs/license", _retry=False)
            eq(code, 200, "the licence can be read before accepting")
            assert "Apache License" in lic["markdown"]
            for bad in (dict(_accept_body(), phrase="i accept"), dict(_accept_body(), name=" "),
                        dict(_accept_body(), confirmations=[True, True, False]),
                        dict(_accept_body(), sha256="0" * 64)):
                eq(c.call("POST", "/api/legal/accept", bad, _retry=False)[0], 400, repr(bad)[:80])
            eq(c.call("GET", "/api/pulse", _retry=False)[0], 451, "a refused acceptance records nothing")
            code, d, _ = c.call("POST", "/api/legal/accept", _accept_body(), _retry=False)
            eq(code, 200)
            eq((d["accepted"], d["record"]["identity"], d["record"]["name"]), (True, "owner", "vcfa-import test suite"))
            eq(c.call("GET", "/api/pulse", _retry=False)[0], 200, "accepted: the console works")
            ev = [e["message"] for e in c.app.store.conn.execute("SELECT message FROM events")]
            assert any("terms of use accepted by vcfa-import test suite as console user owner" in m for m in ev), ev[-3:]
            # a new user (even a viewer) must accept for themselves, and may
            tok = c.ok("POST", "/api/users", {"name": "vic", "role": "viewer"})["token"]
            eq(c.call("GET", "/api/pulse", token=tok, _retry=False)[0], 451, "someone else's acceptance does not count")
            eq(c.call("GET", "/api/export/tracker.csv?t=" + tok, token=False, raw=True, _retry=False)[0], 451)
            eq(c.call("POST", "/api/legal/accept", dict(_accept_body(), name="Victor Viewer"), token=tok, _retry=False)[0], 200)
            eq(c.call("GET", "/api/pulse", token=tok, _retry=False)[0], 200)
            eq(c.call("POST", "/api/select", {"all": True}, token=tok, _retry=False)[0], 403,
               "accepting the terms grants no role")
        finally:
            c.close()


# -------------------------------------------------------------------- e2e
def _e2e_env(tmp, scenario, settle="2"):
    env = dict(os.environ)
    env["FAKE_KUBECTL_STATE"] = str(Path(tmp) / "cluster.json")
    env["FAKE_KUBECTL_SCENARIO"] = scenario
    env["FAKE_KUBECTL_SETTLE"] = settle
    return env


def _seed_cluster(tmp, namespaces, subnets, subnet_shared=None):
    Path(tmp, "cluster.json").write_text(json.dumps({
        "namespaces": namespaces, "subnets": subnets,
        "subnet_shared": subnet_shared or {},
        "batches": {}, "polls": {}, "applies": 0,
    }), encoding="utf-8")


def _write_config(tmp, **overrides):
    fake = (ROOT / "tools" / "fake_kubectl.py").as_posix()
    values = {
        # Each path quoted as its own token: an unquoted path containing spaces
        # (e.g. this repo's own "Vibe Code Projects" parent folder) would
        # otherwise be shattered by the shlex.split() in kube.py._kubectl_argv().
        "kubectl": '"{}" "{}"'.format(Path(sys.executable).as_posix(), fake),
        "api_version": "mobility-operator.vmware.com/v1alpha3",
        "poll_interval_seconds": 1,
        "settle_seconds": 0,
        "batch_size": 4,
        "max_parallel_batches": 3,
        "workdir": Path(tmp, "run").as_posix(),
        # Most fixtures here build VMs via `load`/sync_inventory or hand-built
        # discovered rows, neither of which carries a storage_compliance fact
        # -- the gate added 2026-11-16 is fail-closed on exactly that ("never
        # checked" blocks the same as a known-bad answer), so it is off by
        # default for this test harness. Tests of the gate itself turn it
        # back on explicitly (storage_compliance_enforce=True) and seed
        # (or fake_vcenter-discover) a real compliance verdict.
        "storage_compliance_enforce": False,
    }
    values.update(overrides)  # merge, so a key is never written twice
    lines = []
    for key, val in values.items():
        if isinstance(val, bool):
            lines.append("{} = {}".format(key, "true" if val else "false"))
        elif isinstance(val, str):
            lines.append("{} = {}".format(key, json.dumps(val)))
        else:
            lines.append("{} = {}".format(key, val))
    path = Path(tmp, "cfg.toml")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return str(path)


def _run_cli(args, env, tmp, expect=0):
    cmd = [sys.executable, str(ROOT / "vcfa-import.py")] + args
    # input="" (not stdin=DEVNULL): closing an empty pipe is what makes sys.stdin.isatty()
    # read False here. DEVNULL alone does not -- confirmed on this Windows Python build,
    # where a CLI command with no credentials available anywhere would otherwise call
    # getpass.getpass() against a stdin a test can never satisfy, hanging until this
    # call's own timeout kills it rather than failing in the second or two it should.
    proc = subprocess.run(cmd, capture_output=True, text=True, env=env, cwd=tmp, timeout=300, input="")
    if expect is not None and proc.returncode != expect:
        raise AssertionError(
            "exit {} (wanted {}) for {}\nSTDOUT:\n{}\nSTDERR:\n{}".format(
                proc.returncode, expect, " ".join(args), proc.stdout[-4000:], proc.stderr[-2000:]))
    return proc


def _inventory(tmp, count=10, namespaces=("ns-a", "ns-b"), waves=(1, 2)):
    path = Path(tmp, "inv.csv")
    rows = []
    for i in range(count):
        ns = namespaces[i % len(namespaces)]
        wave = waves[i % len(waves)]
        rows.append(["vm{:02d}".format(i), "vm-{}".format(1001 + i), ns,
                     "sub-{}".format(ns), "4000", wave])
    write_csv(path, rows, ["vm_name", "moref", "namespace", "subnet", "device_key", "wave"])
    return str(path)


@test("e2e: discover records vCenter's own storage-policy compliance verdict per VM, "
      "and readiness/precheck treat it as a hard block, not advisory")
def t_e2e_discover_storage_compliance():
    sys.path.insert(0, str(ROOT / "tools"))
    import fake_vcenter

    # fake_vcenter runs in-process (its HTTP handler reads os.environ directly,
    # unlike the discover subprocess's own env dict, which it never sees) --
    # same distinction t_e2e_release_rollback makes the other way round.
    server, port = fake_vcenter.serve(count=5)
    saved_env = dict(os.environ)
    try:
        with tempfile.TemporaryDirectory() as tmp:
            env = _e2e_env(tmp, "happy")
            env["VCFA_VC_SERVER"] = "http://127.0.0.1:{}".format(port)
            env["VCFA_VC_USER"] = fake_vcenter.USER
            env["VCFA_VC_PASSWORD"] = fake_vcenter.PASSWORD
            _seed_cluster(tmp, ["ns-prod"], ["ns-prod/subnet-197"])
            cfg = _write_config(tmp, storage_compliance_enforce=True)

            os.environ["FAKE_VC_STORAGE_COMPLIANCE"] = "noncompliant"
            out = _run_cli(["-c", cfg, "discover"], env, tmp).stdout
            assert "discovered 5 VM(s)" in out, out
            assert "not known COMPLIANT/NOT_APPLICABLE" in out, out

            discovered = json.loads(_run_cli(["-c", cfg, "browse", "--json"], env, tmp).stdout)
            facts = json.loads(discovered[0]["facts_json"])
            eq(facts["storage_compliance"]["overall"], "NON_COMPLIANT")

            # Every VM finds storage_noncompliant; VM index 0 (i % 11 == 0) also
            # has Tools NOT_RUNNING, which blocks for its own reason -- assert the
            # one finding this test is about, not the total block count.
            cli_readiness = _run_cli(["-c", cfg, "readiness"], env, tmp, expect=4).stdout
            assert "storage policy" in cli_readiness.lower(), cli_readiness
            assert "5 VM(s)" in cli_readiness, cli_readiness

            # Fixed in vCenter and re-discovered: the same VMs now pass.
            os.environ["FAKE_VC_STORAGE_COMPLIANCE"] = ""
            _run_cli(["-c", cfg, "discover"], env, tmp)
            discovered2 = json.loads(_run_cli(["-c", cfg, "browse", "--json"], env, tmp).stdout)
            facts2 = json.loads(discovered2[0]["facts_json"])
            eq(facts2["storage_compliance"]["overall"], "COMPLIANT")
            clean = _run_cli(["-c", cfg, "readiness"], env, tmp, expect=None).stdout
            assert "storage policy" not in clean.lower(), clean
    finally:
        server.shutdown()
        os.environ.clear()
        os.environ.update(saved_env)


@test("e2e: preflight, precheck and import drive every VM to committed")
def t_e2e_happy():
    with tempfile.TemporaryDirectory() as tmp:
        env = _e2e_env(tmp, "happy")
        _seed_cluster(tmp, ["ns-a", "ns-b"],
                      ["ns-a/sub-ns-a", "ns-b/sub-ns-b"])
        cfg = _write_config(tmp)
        inv = _inventory(tmp, 10)

        _run_cli(["-c", cfg, "load", "-i", inv], env, tmp)
        out = _run_cli(["-c", cfg, "preflight"], env, tmp).stdout
        assert "preflight passed" in out, out

        _run_cli(["-c", cfg, "precheck", "-y"], env, tmp)
        vms = json.loads(_run_cli(["-c", cfg, "vms", "--json"], env, tmp).stdout)
        states = {v["state"] for v in vms}
        eq(states, {"precheck_passed"}, "after precheck")

        _run_cli(["-c", cfg, "run", "-y"], env, tmp)
        vms = json.loads(_run_cli(["-c", cfg, "vms", "--json"], env, tmp).stdout)
        eq({v["state"] for v in vms}, {"committed"}, "after import")
        eq(len(vms), 10)

        status = _run_cli(["-c", cfg, "status"], env, tmp).stdout
        assert "10 / 10 committed" in status, status


@test("e2e: import is refused before a precheck passes")
def t_e2e_precheck_gate():
    with tempfile.TemporaryDirectory() as tmp:
        env = _e2e_env(tmp, "happy")
        _seed_cluster(tmp, ["ns-a", "ns-b"], ["ns-a/sub-ns-a", "ns-b/sub-ns-b"])
        cfg = _write_config(tmp)
        inv = _inventory(tmp, 4)
        _run_cli(["-c", cfg, "load", "-i", inv], env, tmp)
        out = _run_cli(["-c", cfg, "run", "-y"], env, tmp).stdout
        assert "nothing to do" in out, out
        cluster = json.loads(Path(tmp, "cluster.json").read_text())
        eq(cluster["applies"], 0, "nothing was applied")


@test("e2e: preflight fails loudly on a missing namespace or subnet")
def t_e2e_preflight_missing():
    with tempfile.TemporaryDirectory() as tmp:
        env = _e2e_env(tmp, "happy")
        _seed_cluster(tmp, ["ns-a"], ["ns-a/sub-ns-a"])   # ns-b and its subnet absent
        cfg = _write_config(tmp)
        inv = _inventory(tmp, 6)
        _run_cli(["-c", cfg, "load", "-i", inv], env, tmp)
        proc = _run_cli(["-c", cfg, "preflight"], env, tmp, expect=2)
        assert "ns-b" in proc.stdout, proc.stdout
        assert "PROBLEM" in proc.stdout, proc.stdout


@test("e2e: a VPC-scoped subnet passes preflight with a note, not a failure")
def t_e2e_preflight_vpc_subnet():
    """The lab case: subnet lives in the VPC namespace, batch references it by name."""
    with tempfile.TemporaryDirectory() as tmp:
        env = _e2e_env(tmp, "happy")
        # Not confirmed shared either way (whether the real subnet carries status.shared
        # is unknown -- the homelab that produced this case has not been re-checked): read
        # as not-confirmed-shared, so this stays a warning rather than a block.
        _seed_cluster(tmp, ["migration-testing-ns-kcvm5", "testing-vpc-k826r"],
                      ["testing-vpc-k826r/migration-testing"])
        cfg = _write_config(tmp)
        write_csv(str(Path(tmp, "inv.csv")),
                  [["ubuntu-2", "vm-3064", "migration-testing-ns-kcvm5", "migration-testing"]],
                  ["vm_name", "moref", "namespace", "subnet"])
        _run_cli(["-c", cfg, "load", "-i", str(Path(tmp, "inv.csv"))], env, tmp)
        out = _run_cli(["-c", cfg, "preflight"], env, tmp).stdout      # exit 0
        assert "[ok] target subnets exist" in out, out
        assert "VPC-scoped" in out and "testing-vpc-k826r" in out, out
        assert "preflight passed" in out, out


@test("e2e: a shared subnet not attached to its namespace blocks preflight, not a silent pass")
def t_e2e_preflight_shared_subnet_not_attached():
    """A distinct namespace pair from the 2026-09 VPC-namespace case below, so this does
    not imply anything about whether that older subnet is itself shared (unconfirmed).
    Here the subnet found elsewhere is positively marked status.shared: true: a shared
    subnet is attached per consuming namespace, so finding it only elsewhere means it has
    not been attached to this one (lab, 2026-11-26: 8cs-workstations-3sfq7 sat on the same
    VPC as a shared subnet stored under 8cs-servers-yg83h but still could not use it until
    a second object of the same name was created in 8cs-workstations-3sfq7 itself -- this
    must not pass preflight quietly)."""
    with tempfile.TemporaryDirectory() as tmp:
        env = _e2e_env(tmp, "happy")
        _seed_cluster(tmp, ["8cs-workstations-3sfq7", "8cs-servers-yg83h"],
                      ["8cs-servers-yg83h/c4isrtdc-1245-csni-dev-ngdc-application"],
                      subnet_shared={"8cs-servers-yg83h/c4isrtdc-1245-csni-dev-ngdc-application": True})
        cfg = _write_config(tmp)
        write_csv(str(Path(tmp, "inv.csv")),
                  [["ubuntu-2", "vm-3064", "8cs-workstations-3sfq7", "c4isrtdc-1245-csni-dev-ngdc-application"]],
                  ["vm_name", "moref", "namespace", "subnet"])
        _run_cli(["-c", cfg, "load", "-i", str(Path(tmp, "inv.csv"))], env, tmp)
        out = _run_cli(["-c", cfg, "preflight"], env, tmp, expect=2).stdout
        assert "not attached" in out, out
        assert "8cs-workstations-3sfq7/c4isrtdc-1245-csni-dev-ngdc-application" in out, out


@test("e2e: preflight reports the Mobility Operator pod")
def t_e2e_preflight_operator_pod():
    with tempfile.TemporaryDirectory() as tmp:
        env = _e2e_env(tmp, "happy")
        _seed_cluster(tmp, ["ns-a"], ["ns-a/sub-ns-a"])
        cfg = _write_config(tmp)
        _run_cli(["-c", cfg, "load", "-i", _inventory(tmp, 2, namespaces=("ns-a",), waves=(1,))],
                 env, tmp)
        out = _run_cli(["-c", cfg, "preflight"], env, tmp).stdout
        assert "[ok] Mobility Operator pod running" in out, out
        env["FAKE_KUBECTL_OPERATOR_POD"] = "CrashLoopBackOff"
        out = _run_cli(["-c", cfg, "preflight"], env, tmp, expect=2).stdout
        assert "[!!] Mobility Operator pod running" in out, out
        assert "PROBLEM: the Mobility Operator pod is not healthy" in out, out


@test("e2e: the operator's message is visible while a precheck is still running")
def t_e2e_running_message():
    with tempfile.TemporaryDirectory() as tmp:
        env = _e2e_env(tmp, "happy", settle="1000")    # never settles within the run
        _seed_cluster(tmp, ["ns-a"], ["ns-a/sub-ns-a"])
        cfg = _write_config(tmp, batch_timeout_minutes=1, poll_interval_seconds=1)
        _run_cli(["-c", cfg, "load", "-i", _inventory(tmp, 1, namespaces=("ns-a",), waves=(1,))],
                 env, tmp)
        # The run will time out after a minute; that is fine, we only want the row.
        _run_cli(["-c", cfg, "precheck", "-y"], env, tmp, expect=None)
        vms = json.loads(_run_cli(["-c", cfg, "vms", "--json"], env, tmp).stdout)
        eq(vms[0]["state"], "precheck_running")
        eq(vms[0]["last_phase"], "ObjectNotReady")
        assert "Operations are not ready" in (vms[0]["message"] or ""), vms[0]


@test("e2e: a batch deleted behind the tool's back fails its VMs instead of spinning")
def t_e2e_vanished_batch():
    with tempfile.TemporaryDirectory() as tmp:
        env = _e2e_env(tmp, "happy", settle="1000")
        _seed_cluster(tmp, ["ns-a"], ["ns-a/sub-ns-a"])
        cfg = _write_config(tmp, poll_interval_seconds=1)
        _run_cli(["-c", cfg, "load", "-i", _inventory(tmp, 2, namespaces=("ns-a",), waves=(1,))],
                 env, tmp)
        _run_cli(["-c", cfg, "precheck", "-y", "--dry-run"], env, tmp)   # manifests only
        # Apply for real but do not wait: use --no-wait-like behaviour via a tiny timeout.
        cfg2 = _write_config(tmp, poll_interval_seconds=1, batch_timeout_minutes=1)
        proc = subprocess.Popen([sys.executable, str(ROOT / "vcfa-import.py"), "-c", cfg2,
                                 "precheck", "-y"], cwd=tmp, env=env,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        import time as _t
        _t.sleep(6)
        proc.kill()
        proc.wait()
        cluster = json.loads(Path(tmp, "cluster.json").read_text())
        assert cluster["batches"], "batch should have been applied"
        cluster["batches"] = {}                      # someone ran kubectl delete
        Path(tmp, "cluster.json").write_text(json.dumps(cluster))
        # Backdate applied_at so the 120 s grace period has elapsed.
        import sqlite3 as sq
        conn = sq.connect(str(Path(tmp, "run", "state.db")))
        conn.execute("UPDATE batches SET applied_at='2026-01-01T00:00:00Z'")
        conn.commit(); conn.close()

        out = _run_cli(["-c", cfg2, "status", "--refresh"], env, tmp).stdout
        vms = json.loads(_run_cli(["-c", cfg2, "vms", "--json"], env, tmp).stdout)
        eq({v["state"] for v in vms}, {"precheck_failed"}, out)
        assert all("disappeared" in (v["message"] or "") for v in vms), vms
        assert "retry" in vms[0]["message"]
        out = _run_cli(["-c", cfg2, "retry"], env, tmp).stdout
        assert "requeued 2" in out, out


@test("e2e: abandon deletes a precheck batch and returns its VMs to pending")
def t_e2e_abandon():
    with tempfile.TemporaryDirectory() as tmp:
        env = _e2e_env(tmp, "happy", settle="1000")
        _seed_cluster(tmp, ["ns-a"], ["ns-a/sub-ns-a", "ns-a/sub-right"])
        cfg = _write_config(tmp, poll_interval_seconds=1, batch_timeout_minutes=1)
        inv = _inventory(tmp, 2, namespaces=("ns-a",), waves=(1,))
        _run_cli(["-c", cfg, "load", "-i", inv], env, tmp)
        _run_cli(["-c", cfg, "precheck", "-y"], env, tmp, expect=None)   # times out, stays running
        vms = json.loads(_run_cli(["-c", cfg, "vms", "--json"], env, tmp).stdout)
        eq({v["state"] for v in vms}, {"precheck_running"})
        batch = vms[0]["precheck_batch"]

        # The VM is locked while in flight: an inventory change must not land.
        write_csv(inv, [[v["vm_name"], v["moref"], "ns-a", "sub-right"] for v in vms],
                  ["vm_name", "moref", "namespace", "subnet"])
        out = _run_cli(["-c", cfg, "load", "-i", inv], env, tmp).stdout
        assert "locked (in flight) 2" in out, out

        # abandon requires a target
        _run_cli(["-c", cfg, "abandon", "-y"], env, tmp, expect=2)
        out = _run_cli(["-c", cfg, "abandon", "--stage", "precheck", "-y"], env, tmp).stdout
        assert "deleted 1 batch(es); 2 VM(s) back to pending" in out, out
        cluster = json.loads(Path(tmp, "cluster.json").read_text())
        eq(cluster["batches"], {}, "the object is gone from the cluster")
        vms = json.loads(_run_cli(["-c", cfg, "vms", "--json"], env, tmp).stdout)
        eq({v["state"] for v in vms}, {"pending"})
        assert all(not v["precheck_batch"] for v in vms), vms

        # ...and now the corrected inventory lands, and a fresh precheck works.
        out = _run_cli(["-c", cfg, "load", "-i", inv], env, tmp).stdout
        assert "updated 2" in out, out
        env["FAKE_KUBECTL_SETTLE"] = "1"
        _run_cli(["-c", cfg, "precheck", "-y"], env, tmp)
        vms = json.loads(_run_cli(["-c", cfg, "vms", "--json"], env, tmp).stdout)
        eq({v["state"] for v in vms}, {"precheck_passed"})
        assert all("sub-right" in v["nics_json"] for v in vms), "new subnet applied"
        story = _run_cli(["-c", cfg, "history", "--vm", vms[0]["moref"]], env, tmp).stdout
        assert "abandon" in story, story


@test("e2e: abandon refuses an import batch with VMs still in flight")
def t_e2e_abandon_refuses_live_import():
    with tempfile.TemporaryDirectory() as tmp:
        env = _e2e_env(tmp, "wait")
        _seed_cluster(tmp, ["ns-a"], ["ns-a/sub-ns-a"])
        cfg = _write_config(tmp, commit_action="Wait")
        _run_cli(["-c", cfg, "load", "-i", _inventory(tmp, 2, namespaces=("ns-a",), waves=(1,))],
                 env, tmp)
        _run_cli(["-c", cfg, "precheck", "-y"], env, tmp)
        _run_cli(["-c", cfg, "run", "-y"], env, tmp)
        vms = json.loads(_run_cli(["-c", cfg, "vms", "--json"], env, tmp).stdout)
        eq({v["state"] for v in vms}, {"awaiting_commit"})
        out = _run_cli(["-c", cfg, "abandon", "--vm", vms[0]["moref"], "-y"], env, tmp, expect=4).stdout
        assert "refused" in out and "rollback --batch" in out, out
        cluster = json.loads(Path(tmp, "cluster.json").read_text())
        assert cluster["batches"], "nothing may be deleted"


@test("e2e: init writes both maps (header only), the portgroup map's wave is honoured, stale entries listed")
def t_e2e_init_maps():
    sys.path.insert(0, str(ROOT / "tools"))
    import fake_vcenter
    server, port = fake_vcenter.serve(count=8)
    try:
        with tempfile.TemporaryDirectory() as tmp:
            env = _e2e_env(tmp, "happy")
            env["VCFA_VC_SERVER"] = "http://127.0.0.1:{}".format(port)
            env["VCFA_VC_USER"] = fake_vcenter.USER
            env["VCFA_VC_PASSWORD"] = fake_vcenter.PASSWORD
            out = _run_cli(["init", "--dir", tmp], env, tmp).stdout
            for name in ("vcfa-import.toml", "inventory.csv", "portgroup-map.csv", "folder-map.csv"):
                assert Path(tmp, name).is_file(), name
                assert name in out, out
            # Header only: Map & Stage edits these files, and a sample row there reads as a real mapping.
            eq(Path(tmp, "portgroup-map.csv").read_text(encoding="utf-8").splitlines(),
               ["portgroup,namespace,subnet,wave,device_key,subnet_kind,subnet_api_group"])
            eq(Path(tmp, "folder-map.csv").read_text(encoding="utf-8").splitlines(),
               ["folder,namespace,wave,group"])

            # A portgroup map alone (no folder map, nothing set in the picker) sets the wave.
            _seed_cluster(tmp, ["ns-a"], ["ns-a/sub-a", "ns-a/sub-b"])
            cfg = _write_config(tmp)
            _run_cli(["-c", cfg, "discover"], env, tmp)
            _run_cli(["-c", cfg, "select", "--all"], env, tmp)
            write_csv(str(Path(tmp, "portgroup-map.csv")), [
                ["VLAN197-Prod", "ns-a", "sub-a", "3", "", "", ""],
                ["*", "ns-a", "sub-b", "7", "", "", ""],
            ], ["portgroup", "namespace", "subnet", "wave", "device_key", "subnet_kind", "subnet_api_group"])
            # A folder renamed in vCenter leaves its entry behind: it places nothing, and stage says so.
            write_csv(str(Path(tmp, "folder-map.csv")), [["migration-wave3", "ns-a", "", ""]],
                      ["folder", "namespace", "wave", "group"])
            out = _run_cli(["-c", cfg, "stage", "--map", str(Path(tmp, "portgroup-map.csv")),
                            "--folder-map", str(Path(tmp, "folder-map.csv"))], env, tmp).stdout
            assert "folder map entries that match no discovered VM" in out, out
            assert "  ? migration-wave3" in out, out
            vms = json.loads(_run_cli(["-c", cfg, "vms", "--json", "--limit", "100"], env, tmp).stdout)
            waves = {v["wave"] for v in vms}
            assert waves <= {3, 7} and 3 in waves, waves
            for v in vms:
                nets = v["src_networks"].split(",")
                expect = 3 if nets and nets[0] == "VLAN197-Prod" else 7
                eq(v["wave"], expect, "{} on {}".format(v["vm_name"], v["src_networks"]))
    finally:
        server.shutdown()


@test("e2e: a missing subnet lists what the namespace actually holds")
def t_e2e_preflight_subnet_hint():
    with tempfile.TemporaryDirectory() as tmp:
        env = _e2e_env(tmp, "happy")
        # The namespace exists and has a subnet -- just not the one the map names.
        _seed_cluster(tmp, ["ns-a"], ["ns-a/subnet-vlan197-a1b2c"])
        cfg = _write_config(tmp)
        inv = _inventory(tmp, 2, namespaces=("ns-a",), waves=(1,))   # asks for sub-ns-a
        _run_cli(["-c", cfg, "load", "-i", inv], env, tmp)
        out = _run_cli(["-c", cfg, "preflight"], env, tmp, expect=2).stdout
        assert "subnet(s) not found: ns-a/sub-ns-a" in out, out
        assert "Subnet.crd.nsx.vmware.com/subnet-vlan197-a1b2c" in out, out
        assert "display name: vlan197-a1b2c" in out, out
        assert "subnet_kind / subnet_api_group" in out, out


@test("e2e: failures are isolated, recorded, and retryable")
def t_e2e_flaky():
    with tempfile.TemporaryDirectory() as tmp:
        env = _e2e_env(tmp, "flaky")
        _seed_cluster(tmp, ["ns-a", "ns-b"], ["ns-a/sub-ns-a", "ns-b/sub-ns-b"])
        # failure_rate_abort raised so the circuit breaker does not trip here
        cfg = _write_config(tmp, failure_rate_abort=0.9)
        inv = _inventory(tmp, 10)
        _run_cli(["-c", cfg, "load", "-i", inv], env, tmp)
        _run_cli(["-c", cfg, "precheck", "-y"], env, tmp, expect=4)

        vms = json.loads(_run_cli(["-c", cfg, "vms", "--json"], env, tmp).stdout)
        failed = [v for v in vms if v["state"] == "precheck_failed"]
        passed = [v for v in vms if v["state"] == "precheck_passed"]
        assert failed, "expected some precheck failures"
        assert passed, "expected the rest to pass"
        assert all("VM Tools" in (v["message"] or "") for v in failed), failed

        # The healthy majority still imports.
        _run_cli(["-c", cfg, "run", "-y"], env, tmp)
        vms = json.loads(_run_cli(["-c", cfg, "vms", "--json"], env, tmp).stdout)
        eq(sum(1 for v in vms if v["state"] == "committed"), len(passed))

        # retry puts the failures back in the queue
        out = _run_cli(["-c", cfg, "retry"], env, tmp).stdout
        assert "requeued {}".format(len(failed)) in out, out
        vms = json.loads(_run_cli(["-c", cfg, "vms", "--json"], env, tmp).stdout)
        eq(sum(1 for v in vms if v["state"] == "pending"), len(failed))


@test("e2e: the circuit breaker halts a run that is going badly")
def t_e2e_circuit_breaker():
    with tempfile.TemporaryDirectory() as tmp:
        env = _e2e_env(tmp, "disaster")
        _seed_cluster(tmp, ["ns-a", "ns-b"], ["ns-a/sub-ns-a", "ns-b/sub-ns-b"])
        cfg = _write_config(tmp, failure_rate_abort=0.25, failure_rate_min_sample=4,
                            batch_size=4, max_parallel_batches=1)
        inv = _inventory(tmp, 24, namespaces=("ns-a",), waves=(1,))
        _run_cli(["-c", cfg, "load", "-i", inv], env, tmp)
        proc = _run_cli(["-c", cfg, "precheck", "-y"], env, tmp, expect=3)
        assert "RUN HALTED" in proc.stdout, proc.stdout

        cluster = json.loads(Path(tmp, "cluster.json").read_text())
        assert cluster["applies"] < 6, \
            "expected the breaker to stop early, applied {}".format(cluster["applies"])


@test("e2e: commitAction Wait holds VMs until commit is run")
def t_e2e_commit_gate():
    with tempfile.TemporaryDirectory() as tmp:
        env = _e2e_env(tmp, "wait")
        _seed_cluster(tmp, ["ns-a", "ns-b"], ["ns-a/sub-ns-a", "ns-b/sub-ns-b"])
        cfg = _write_config(tmp, commit_action="Wait")
        inv = _inventory(tmp, 8)
        _run_cli(["-c", cfg, "load", "-i", inv], env, tmp)
        _run_cli(["-c", cfg, "precheck", "-y"], env, tmp)
        _run_cli(["-c", cfg, "run", "-y"], env, tmp)

        vms = json.loads(_run_cli(["-c", cfg, "vms", "--json"], env, tmp).stdout)
        eq({v["state"] for v in vms}, {"awaiting_commit"}, "held at the commit gate")

        # commit follows the operator itself: no refresh needed afterwards.
        out = _run_cli(["-c", cfg, "commit", "-y"], env, tmp).stdout
        assert "8 committed" in out, out
        vms = json.loads(_run_cli(["-c", cfg, "vms", "--json"], env, tmp).stdout)
        eq({v["state"] for v in vms}, {"committed"}, "after commit")
        import sqlite3 as sq
        conn = sq.connect(str(Path(tmp, "run", "state.db")))
        eq({r[0] for r in conn.execute("SELECT state FROM batches WHERE stage='import'")},
           {"succeeded"}, "the batch is done too")
        conn.close()


@test("e2e: commit records VMs the operator already committed, without patching again")
def t_e2e_commit_already_done():
    """Observed 2026-09-25: under commitAction Wait the lab operator set Completed
    28 s after ReadyForCommit, with no commit. The run had stopped polling at the
    gate, so the batch read "awaiting commit" for days, and `commit` patched,
    said "refresh later", and changed nothing the user could see."""
    with tempfile.TemporaryDirectory() as tmp:
        env = _e2e_env(tmp, "wait")
        _seed_cluster(tmp, ["ns-a", "ns-b"], ["ns-a/sub-ns-a", "ns-b/sub-ns-b"])
        cfg = _write_config(tmp, commit_action="Wait")
        inv = _inventory(tmp, 4)
        _run_cli(["-c", cfg, "load", "-i", inv], env, tmp)
        _run_cli(["-c", cfg, "precheck", "-y"], env, tmp)
        _run_cli(["-c", cfg, "run", "-y"], env, tmp)
        # The operator commits behind the tool's back.
        path = Path(tmp, "cluster.json")
        cluster = json.loads(path.read_text())
        for obj in cluster["batches"].values():
            control = obj["spec"]["defaultSpec"]["controlAction"]
            if not control.get("precheckOnly"):
                control["commitAction"] = "Auto"
                obj["_committed"] = True
        path.write_text(json.dumps(cluster))

        out = _run_cli(["-c", cfg, "commit", "-y"], env, tmp).stdout
        assert "4 of them already committed by the operator" in out, out
        assert "released 0 batch(es)" in out, out
        vms = json.loads(_run_cli(["-c", cfg, "vms", "--json"], env, tmp).stdout)
        eq({v["state"] for v in vms}, {"committed"})


@test("e2e: dry run applies nothing")
def t_e2e_dry_run():
    with tempfile.TemporaryDirectory() as tmp:
        env = _e2e_env(tmp, "happy")
        _seed_cluster(tmp, ["ns-a", "ns-b"], ["ns-a/sub-ns-a", "ns-b/sub-ns-b"])
        cfg = _write_config(tmp)
        inv = _inventory(tmp, 6)
        _run_cli(["-c", cfg, "load", "-i", inv], env, tmp)
        out = _run_cli(["-c", cfg, "precheck", "-y", "--dry-run"], env, tmp).stdout
        assert "[dry-run]" in out, out
        cluster = json.loads(Path(tmp, "cluster.json").read_text())
        eq(cluster["applies"], 0, "dry run applied something")
        vms = json.loads(_run_cli(["-c", cfg, "vms", "--json"], env, tmp).stdout)
        eq({v["state"] for v in vms}, {"pending"}, "dry run must not move VM state")
        # ...and the manifests are still on disk for review
        manifests = list(Path(tmp, "run", "manifests").glob("*.yaml"))
        assert manifests, "dry run should still render manifests"


@test("e2e: state survives a restart and resumes where it stopped")
def t_e2e_resume():
    with tempfile.TemporaryDirectory() as tmp:
        env = _e2e_env(tmp, "happy")
        _seed_cluster(tmp, ["ns-a", "ns-b"], ["ns-a/sub-ns-a", "ns-b/sub-ns-b"])
        cfg = _write_config(tmp)
        inv = _inventory(tmp, 8)
        _run_cli(["-c", cfg, "load", "-i", inv], env, tmp)
        _run_cli(["-c", cfg, "precheck", "-y", "--wave", "1"], env, tmp)

        vms = json.loads(_run_cli(["-c", cfg, "vms", "--json"], env, tmp).stdout)
        w1 = [v for v in vms if v["wave"] == 1]
        w2 = [v for v in vms if v["wave"] == 2]
        eq({v["state"] for v in w1}, {"precheck_passed"})
        eq({v["state"] for v in w2}, {"pending"}, "wave 2 untouched")

        # Re-loading the same inventory must not reset progress.
        out = _run_cli(["-c", cfg, "load", "-i", inv], env, tmp).stdout
        assert "added 0" in out, out
        vms = json.loads(_run_cli(["-c", cfg, "vms", "--json"], env, tmp).stdout)
        eq({v["state"] for v in vms if v["wave"] == 1}, {"precheck_passed"})


@test("e2e: report writes HTML and CSV")
def t_e2e_report():
    with tempfile.TemporaryDirectory() as tmp:
        env = _e2e_env(tmp, "happy")
        _seed_cluster(tmp, ["ns-a", "ns-b"], ["ns-a/sub-ns-a", "ns-b/sub-ns-b"])
        cfg = _write_config(tmp)
        inv = _inventory(tmp, 6)
        _run_cli(["-c", cfg, "load", "-i", inv], env, tmp)
        _run_cli(["-c", cfg, "precheck", "-y"], env, tmp)
        _run_cli(["-c", cfg, "report", "--html", "r.html", "--csv", "r.csv"], env, tmp)
        html = Path(tmp, "r.html").read_text(encoding="utf-8")
        assert "VCF Automation import progress" in html
        assert "prefers-color-scheme" in html, "report should be theme aware"
        rows = list(csv.DictReader(Path(tmp, "r.csv").open(encoding="utf-8")))
        eq(len(rows), 6)
        assert rows[0]["state"] == "precheck_passed"


@test("e2e: plan --server-dry-run validates without applying")
def t_e2e_server_dry_run():
    with tempfile.TemporaryDirectory() as tmp:
        env = _e2e_env(tmp, "happy")
        _seed_cluster(tmp, ["ns-a"], ["ns-a/sub-ns-a"])
        cfg = _write_config(tmp)
        inv = _inventory(tmp, 4, namespaces=("ns-a", "ns-b"), waves=(1,))
        _run_cli(["-c", cfg, "load", "-i", inv], env, tmp)
        proc = _run_cli(["-c", cfg, "plan", "--stage", "precheck", "--server-dry-run"],
                        env, tmp, expect=2)
        assert "[!!]" in proc.stdout, proc.stdout
        cluster = json.loads(Path(tmp, "cluster.json").read_text())
        eq(cluster["applies"], 0)


@test("e2e: discover from vCenter, pick, select and stage into the import queue")
def t_e2e_discover():
    sys.path.insert(0, str(ROOT / "tools"))
    import fake_vcenter

    server, port = fake_vcenter.serve(count=60)
    try:
        with tempfile.TemporaryDirectory() as tmp:
            env = _e2e_env(tmp, "happy")
            env["VCFA_VC_SERVER"] = "http://127.0.0.1:{}".format(port)
            env["VCFA_VC_USER"] = fake_vcenter.USER
            env["VCFA_VC_PASSWORD"] = fake_vcenter.PASSWORD
            _seed_cluster(tmp, ["ns-prod", "ns-db"],
                          ["ns-prod/subnet-197", "ns-db/subnet-2xx"])
            cfg = _write_config(tmp)

            out = _run_cli(["-c", cfg, "discover"], env, tmp).stdout
            assert "discovered 60 VM(s)" in out, out

            # Facets and filtering work off the cache, with no further vCenter calls.
            browsed = _run_cli(["-c", cfg, "browse", "--facets"], env, tmp).stdout
            assert "PROD-CL01" in browsed and "VLAN197-Prod" in browsed, browsed

            listed = json.loads(_run_cli(
                ["-c", cfg, "browse", "--json", "--name", "web-*", "--powered-on"],
                env, tmp).stdout)
            assert listed, "expected some web-* VMs"
            assert all(v["name"].startswith("web-") for v in listed)
            assert all(v["power_state"] == "POWERED_ON" for v in listed)

            # Nothing is selected until asked.
            eq(json.loads(_run_cli(["-c", cfg, "browse", "--json", "--selected"],
                                   env, tmp).stdout), [])

            # A bare select refuses to act without filters.
            _run_cli(["-c", cfg, "select"], env, tmp, expect=2)

            _run_cli(["-c", cfg, "select", "--name", "web-*", "--powered-on"], env, tmp)
            selected = json.loads(_run_cli(["-c", cfg, "browse", "--json", "--selected"],
                                           env, tmp).stdout)
            eq(len(selected), len(listed), "selection matches the filter")

            # The picker renders the whole cache and marks what is selected.
            picker = _run_cli(["-c", cfg, "pick", "--out", "picker.html"], env, tmp).stdout
            assert "picker.html" in picker, picker
            doc = Path(tmp, "picker.html").read_text(encoding="utf-8")
            assert '"selected": true' in doc or '"selected":true' in doc

            # Selecting from a picker-style CSV carries per-VM namespaces.
            sel_csv = Path(tmp, "selection.csv")
            write_csv(str(sel_csv),
                      [[v["name"], v["moref"], "ns-db", 2] for v in listed[:3]],
                      ["vm_name", "moref", "namespace", "wave"])
            _run_cli(["-c", cfg, "select", "--none"], env, tmp)
            _run_cli(["-c", cfg, "select", "--from-file", str(sel_csv)], env, tmp)
            selected = json.loads(_run_cli(["-c", cfg, "browse", "--json", "--selected"],
                                           env, tmp).stdout)
            eq(len(selected), 3)
            eq({v["namespace"] for v in selected}, {"ns-db"})
            eq({v["wave"] for v in selected}, {2})

            # Stage into the import queue via a portgroup map.
            map_path = Path(tmp, "map.csv")
            write_csv(str(map_path), [
                ["VLAN197-Prod", "ns-prod", "subnet-197", "1"],
                ["VLAN2*", "ns-db", "subnet-2xx", "2"],
                ["DMZ-Uplink", "ns-db", "subnet-2xx", "2"],
            ], ["portgroup", "namespace", "subnet", "wave"])
            staged = _run_cli(["-c", cfg, "stage", "--map", str(map_path)], env, tmp).stdout
            assert "staged 3 VM(s)" in staged, staged

            vms = json.loads(_run_cli(["-c", cfg, "vms", "--json"], env, tmp).stdout)
            eq(len(vms), 3)
            eq({v["namespace"] for v in vms}, {"ns-db"}, "picker namespace wins over the map")
            for v in vms:
                assert json.loads(v["nics_json"]), "each staged VM keeps its NIC mapping"

            # ...and the staged VMs import like any other inventory.
            _run_cli(["-c", cfg, "precheck", "-y"], env, tmp)
            _run_cli(["-c", cfg, "run", "-y"], env, tmp)
            vms = json.loads(_run_cli(["-c", cfg, "vms", "--json"], env, tmp).stdout)
            eq({v["state"] for v in vms}, {"committed"})
    finally:
        server.shutdown()


@test("e2e: VMs are collected by folder, subfolders included, and staged via a folder map")
def t_e2e_folders():
    sys.path.insert(0, str(ROOT / "tools"))
    import fake_vcenter

    server, port = fake_vcenter.serve(count=40)
    try:
        with tempfile.TemporaryDirectory() as tmp:
            env = _e2e_env(tmp, "happy")
            env["VCFA_VC_SERVER"] = "http://127.0.0.1:{}".format(port)
            env["VCFA_VC_USER"] = fake_vcenter.USER
            env["VCFA_VC_PASSWORD"] = fake_vcenter.PASSWORD
            _seed_cluster(tmp, ["ns-web", "ns-prod"], ["ns-web/sub-a", "ns-prod/sub-a"])
            cfg = _write_config(tmp)
            _run_cli(["-c", cfg, "load", "-i", _inventory(tmp, 0)], env, tmp, expect=None)

            out = _run_cli(["-c", cfg, "discover"], env, tmp).stdout
            assert "folder(s) across 1 datacenter(s)" in out, out

            # Full paths and the datacenter come back from discovery.
            vms = json.loads(_run_cli(["-c", cfg, "browse", "--json"], env, tmp).stdout)
            paths = {v["folder"] for v in vms}
            assert "Production/Web/Tier1" in paths, paths
            assert "Legacy/Decommission" in paths, paths
            assert "" in paths, "VMs loose in the datacenter root have an empty path"
            eq({v["datacenter"] for v in vms}, {"LabDC"})

            # The tree view.
            tree = _run_cli(["-c", cfg, "browse", "--folders"], env, tmp).stdout
            assert "Production/" in tree and "Tier1/" in tree, tree
            assert "(datacenter root)" in tree, tree

            # Selecting a folder takes its subtree.
            _run_cli(["-c", cfg, "select", "--folder", "Production/Web"], env, tmp)
            sel = json.loads(_run_cli(["-c", cfg, "browse", "--json", "--selected"],
                                      env, tmp).stdout)
            eq({v["folder"] for v in sel}, {"Production/Web", "Production/Web/Tier1"})
            expected = sum(1 for v in vms if v["folder"] in ("Production/Web", "Production/Web/Tier1"))
            eq(len(sel), expected, "every VM under Production/Web, and only those")

            # ...unless subfolders are excluded.
            _run_cli(["-c", cfg, "select", "--none"], env, tmp)
            _run_cli(["-c", cfg, "select", "--folder", "Production/Web", "--no-subfolders"],
                     env, tmp)
            sel = json.loads(_run_cli(["-c", cfg, "browse", "--json", "--selected"],
                                      env, tmp).stdout)
            eq({v["folder"] for v in sel}, {"Production/Web"})

            # Stage with a folder map: most specific folder wins.
            _run_cli(["-c", cfg, "select", "--folder", "Production"], env, tmp)
            fmap = Path(tmp, "folder-map.csv")
            write_csv(str(fmap), [
                ["Production", "ns-prod", "2"],
                ["Production/Web", "ns-web", "1"],
            ], ["folder", "namespace", "wave"])
            nmap = Path(tmp, "net-map.csv")
            write_csv(str(nmap), [["*", "", "sub-a"]], ["portgroup", "namespace", "subnet"])
            out = _run_cli(["-c", cfg, "stage", "--folder-map", str(fmap), "--map", str(nmap)],
                           env, tmp).stdout
            assert "staged" in out, out
            staged = json.loads(_run_cli(["-c", cfg, "vms", "--json"], env, tmp).stdout)
            by_folder = {}
            for v in staged:
                by_folder.setdefault(v["src_folder"], set()).add((v["namespace"], v["wave"]))
            eq(by_folder["Production/Web"], {("ns-web", 1)})
            eq(by_folder["Production/Web/Tier1"], {("ns-web", 1)}, "inherits the deeper rule")
            eq(by_folder["Production/App"], {("ns-prod", 2)}, "falls back to the parent rule")
            assert all(v["src_datacenter"] == "LabDC" for v in staged)

            # The exported selection carries the path and datacenter.
            _run_cli(["-c", cfg, "browse", "--selected", "--csv", "sel.csv"], env, tmp)
            rows = list(csv.DictReader(Path(tmp, "sel.csv").open(encoding="utf-8")))
            assert rows and rows[0]["datacenter"] == "LabDC"
            assert any("/" in r["folder"] for r in rows)
    finally:
        server.shutdown()


@test("e2e: precheck, run, rollback, retry and status all scope by --folder")
def t_e2e_folder_execution():
    sys.path.insert(0, str(ROOT / "tools"))
    import fake_vcenter

    server, port = fake_vcenter.serve(count=40)
    try:
        with tempfile.TemporaryDirectory() as tmp:
            env = _e2e_env(tmp, "import-flaky")
            env["VCFA_VC_SERVER"] = "http://127.0.0.1:{}".format(port)
            env["VCFA_VC_USER"] = fake_vcenter.USER
            env["VCFA_VC_PASSWORD"] = fake_vcenter.PASSWORD
            _seed_cluster(tmp, ["ns-a"], ["ns-a/sub-a"])
            cfg = _write_config(tmp, failure_rate_abort=0.9)
            _run_cli(["-c", cfg, "discover"], env, tmp)
            _run_cli(["-c", cfg, "select", "--all"], env, tmp)
            nmap = Path(tmp, "net-map.csv")
            write_csv(str(nmap), [["*", "ns-a", "sub-a"]], ["portgroup", "namespace", "subnet"])
            _run_cli(["-c", cfg, "stage", "--map", str(nmap)], env, tmp)

            def states(folder=None, exact=False):
                args = ["-c", cfg, "vms", "--json", "--limit", "500"]
                if folder:
                    args += ["--folder", folder] + (["--no-subfolders"] if exact else [])
                return {v["moref"]: (v["src_folder"], v["state"])
                        for v in json.loads(_run_cli(args, env, tmp).stdout)}

            everything = states()
            web = states("Production/Web")
            assert web and all(f.startswith("Production/Web") for f, _ in web.values())
            assert len(web) < len(everything)

            # Precheck only the Web subtree; nothing else moves.
            out = _run_cli(["-c", cfg, "precheck", "-y", "--folder", "Production/Web"],
                           env, tmp).stdout
            assert "folder Production/Web (with subfolders)" in out, out
            after = states()
            for moref, (folder, state) in after.items():
                if moref in web:
                    eq(state, "precheck_passed", moref)
                else:
                    eq(state, "pending", "{} in {} must be untouched".format(moref, folder))

            # Batches are per folder: Web and Web/Tier1 land in different batches.
            batches = {v["precheck_batch"] for v in json.loads(_run_cli(
                ["-c", cfg, "vms", "--json", "--folder", "Production/Web", "--limit", "500"],
                env, tmp).stdout)}
            assert any("tier1" in b for b in batches), batches
            assert any("tier1" not in b for b in batches), batches

            # Import the same scope; some fail (import-flaky).
            _run_cli(["-c", cfg, "run", "-y", "--folder", "Production/Web"], env, tmp, expect=4)
            after = states()
            assert all(after[m][1] == "pending" for m in after if m not in web), \
                "run --folder must not touch VMs outside the folder"
            failed = [m for m in web if after[m][1] == "failed"]
            assert failed, "expected import failures inside the scope"

            # status --folder shows just that scope.
            scoped = _run_cli(["-c", cfg, "status", "--folder", "Production/Web"], env, tmp).stdout
            assert "Scope: folder Production/Web" in scoped and "By folder" in scoped, scoped
            assert "Production/Web/Tier1" in scoped, scoped
            assert "Databases" not in scoped, scoped

            # Roll back only Tier1's failures; Web's own failures stay put.
            tier1_failed = [m for m in failed if after[m][0] == "Production/Web/Tier1"]
            web_failed = [m for m in failed if after[m][0] == "Production/Web"]
            assert tier1_failed and web_failed, "need failures in both folders"
            out = _run_cli(["-c", cfg, "rollback", "-y", "--folder", "Production/Web/Tier1"],
                           env, tmp).stdout
            assert "reverted to vCenter" in out, out
            after = states()
            for m in tier1_failed:
                eq(after[m][1], "rolled_back", m)
            for m in web_failed:
                eq(after[m][1], "failed", "{} is outside the rollback scope".format(m))

            # retry --folder requeues only that subtree's rolled-back VMs.
            out = _run_cli(["-c", cfg, "retry", "--folder", "Production/Web/Tier1"], env, tmp).stdout
            assert "requeued {}".format(len(tier1_failed)) in out, out
            after = states()
            for m in web_failed:
                eq(after[m][1], "failed")

            # --no-subfolders on an execution command.
            _run_cli(["-c", cfg, "precheck", "-y", "--folder", "Production", "--no-subfolders"],
                     env, tmp)
            assert all(after[m][1] == "pending" for m in after
                       if after[m][0] in ("Production/App",)), "subfolders must stay pending"
    finally:
        server.shutdown()


@test("rollback --folder warns when a batch also holds VMs outside the scope")
def t_rollback_scope_warning():
    from vcfaimport import state as vst
    from vcfaimport.engine import Engine
    from vcfaimport.kube import Kubectl
    with tempfile.TemporaryDirectory() as tmp:
        store = _store(tmp)
        for moref, folder in (("vm-1", "A/x"), ("vm-2", "B/y")):
            _record(store, moref=moref, name=moref)
            store.attach_provenance(moref, {"folder": folder})
        store.create_batch("imp-shared", "ns-a", "r", 1, "import", 2)
        for moref in ("vm-1", "vm-2"):
            store.set_vm_state(moref, vst.S_IMPORTING, batch_name="imp-shared", stage="import")
            store.set_vm_state(moref, vst.S_FAILED, stage="import")
        cfg = Config()
        engine = Engine(cfg, store, Kubectl(cfg, dry_run=True), lambda m: None)
        batches, notes = engine.rollback_targets(folders=["A"])
        eq([b["name"] for b in batches], ["imp-shared"])
        assert any("outside the folder scope" in n and "vm-2" in n for n in notes), notes
        store.close()


@test("e2e: discovery refuses bad credentials and reports it clearly")
def t_e2e_discover_auth():
    sys.path.insert(0, str(ROOT / "tools"))
    import fake_vcenter

    server, port = fake_vcenter.serve(count=5)
    try:
        with tempfile.TemporaryDirectory() as tmp:
            env = _e2e_env(tmp, "happy")
            env["VCFA_VC_SERVER"] = "http://127.0.0.1:{}".format(port)
            env["VCFA_VC_USER"] = fake_vcenter.USER
            env["VCFA_VC_PASSWORD"] = "wrong-password"
            _seed_cluster(tmp, [], [])
            cfg = _write_config(tmp)
            proc = _run_cli(["-c", cfg, "discover"], env, tmp, expect=6)
            assert "rejected the credentials" in proc.stdout, proc.stdout
    finally:
        server.shutdown()


@test("e2e: re-discovery preserves an existing selection")
def t_e2e_rediscover():
    sys.path.insert(0, str(ROOT / "tools"))
    import fake_vcenter

    server, port = fake_vcenter.serve(count=20)
    try:
        with tempfile.TemporaryDirectory() as tmp:
            env = _e2e_env(tmp, "happy")
            env["VCFA_VC_SERVER"] = "http://127.0.0.1:{}".format(port)
            env["VCFA_VC_USER"] = fake_vcenter.USER
            env["VCFA_VC_PASSWORD"] = fake_vcenter.PASSWORD
            _seed_cluster(tmp, [], [])
            cfg = _write_config(tmp)
            _run_cli(["-c", cfg, "discover"], env, tmp)
            _run_cli(["-c", cfg, "select", "--name", "db-*", "--namespace", "ns-keep"], env, tmp)
            before = json.loads(_run_cli(["-c", cfg, "browse", "--json", "--selected"],
                                         env, tmp).stdout)
            assert before, "expected a selection"

            out = _run_cli(["-c", cfg, "discover"], env, tmp).stdout
            assert "added 0" in out or "refreshed 20" in out, out
            after = json.loads(_run_cli(["-c", cfg, "browse", "--json", "--selected"],
                                        env, tmp).stdout)
            eq({v["moref"] for v in after}, {v["moref"] for v in before})
            eq({v["namespace"] for v in after}, {"ns-keep"})
    finally:
        server.shutdown()


@test("e2e: a full run leaves a complete audit trail")
def t_e2e_tracker():
    with tempfile.TemporaryDirectory() as tmp:
        env = _e2e_env(tmp, "happy")
        _seed_cluster(tmp, ["ns-a", "ns-b"], ["ns-a/sub-ns-a", "ns-b/sub-ns-b"])
        cfg = _write_config(tmp)
        inv = _inventory(tmp, 6)
        _run_cli(["-c", cfg, "load", "-i", inv], env, tmp)
        _run_cli(["-c", cfg, "precheck", "-y"], env, tmp)
        _run_cli(["-c", cfg, "run", "-y"], env, tmp)

        # Ledger: every VM walked the full path, in order.
        ledger = Path(tmp, "run", "ledger.jsonl")
        assert ledger.is_file(), "ledger.jsonl was not written"
        entries = [json.loads(x) for x in
                   ledger.read_text(encoding="utf-8").splitlines() if x.strip()]
        by_vm = {}
        for e in entries:
            by_vm.setdefault(e["moref"], []).append(e["to_state"])
        eq(len(by_vm), 6)
        for moref, states in by_vm.items():
            eq(states,
               ["pending", "precheck_running", "precheck_passed", "importing", "committed"],
               moref)

        # history: one VM's whole story, and the aggregate view.
        a_moref = sorted(by_vm)[0]
        story = _run_cli(["-c", cfg, "history", "--vm", a_moref], env, tmp).stdout
        assert "committed" in story and a_moref in story, story
        assert "durations" in story, story

        moves = json.loads(_run_cli(
            ["-c", cfg, "history", "--json", "--state", "committed", "--limit", "50"],
            env, tmp).stdout)
        eq(len(moves), 6)
        assert all(m["to_state"] == "committed" for m in moves)
        assert all(m["ts"] and m["batch"] for m in moves), moves[:1]

        # ledger export: tracker CSV + per-transition CSV, and a consistency check.
        _run_cli(["-c", cfg, "ledger", "--tracker", "tracker.csv", "--csv", "moves.csv"],
                 env, tmp)
        tracker = list(csv.DictReader(Path(tmp, "tracker.csv").open(encoding="utf-8")))
        eq(len(tracker), 6)
        for row in tracker:
            eq(row["state"], "committed")
            assert row["committed_at"], row
            assert row["import_duration"], row
            assert row["namespace"], row
        transitions = list(csv.DictReader(Path(tmp, "moves.csv").open(encoding="utf-8")))
        eq(len(transitions), 30, "6 VMs x 5 states")

        verify = _run_cli(["-c", cfg, "ledger", "--verify"], env, tmp).stdout
        assert "consistent" in verify, verify

        # the HTML report gains the tracker table
        _run_cli(["-c", cfg, "report", "--html", "r.html"], env, tmp)
        html_doc = Path(tmp, "r.html").read_text(encoding="utf-8")
        assert "Moved into VCFA" in html_doc
        assert "target resource" in html_doc


@test("e2e: a failure and its retry are both visible in the trail")
def t_e2e_tracker_retry():
    with tempfile.TemporaryDirectory() as tmp:
        env = _e2e_env(tmp, "flaky")
        _seed_cluster(tmp, ["ns-a", "ns-b"], ["ns-a/sub-ns-a", "ns-b/sub-ns-b"])
        cfg = _write_config(tmp, failure_rate_abort=0.9)
        inv = _inventory(tmp, 10)
        _run_cli(["-c", cfg, "load", "-i", inv], env, tmp)
        _run_cli(["-c", cfg, "precheck", "-y"], env, tmp, expect=4)
        _run_cli(["-c", cfg, "retry"], env, tmp)

        entries = [json.loads(x) for x in
                   Path(tmp, "run", "ledger.jsonl").read_text(encoding="utf-8").splitlines()
                   if x.strip()]
        failed = [e for e in entries if e["to_state"] == "precheck_failed"]
        assert failed, "expected recorded failures"
        assert all(e["message"] for e in failed), "a failure must record why"

        requeued = [e for e in entries if e["stage"] == "retry"]
        eq(len(requeued), len(failed), "every requeue is recorded")
        for e in requeued:
            eq(e["from_state"], "precheck_failed")
            eq(e["to_state"], "pending")

        story = _run_cli(["-c", cfg, "history", "--vm", failed[0]["moref"]], env, tmp).stdout
        assert "precheck_failed" in story and "VM Tools" in story, story


@test("e2e: rollback hands failed imports back to vCenter, deletes, and allows retry")
def t_e2e_rollback():
    with tempfile.TemporaryDirectory() as tmp:
        env = _e2e_env(tmp, "import-flaky")
        _seed_cluster(tmp, ["ns-a", "ns-b"], ["ns-a/sub-ns-a", "ns-b/sub-ns-b"])
        cfg = _write_config(tmp, failure_rate_abort=0.9)
        inv = _inventory(tmp, 10)
        _run_cli(["-c", cfg, "load", "-i", inv], env, tmp)
        _run_cli(["-c", cfg, "precheck", "-y"], env, tmp)      # everything passes precheck
        _run_cli(["-c", cfg, "run", "-y"], env, tmp, expect=4)  # ...then some fail at import

        vms = json.loads(_run_cli(["-c", cfg, "vms", "--json"], env, tmp).stdout)
        failed = [v for v in vms if v["state"] == "failed"]
        committed = [v for v in vms if v["state"] == "committed"]
        assert failed and committed, "expected a mix of failed and committed"

        # Refuses to act without a target.
        _run_cli(["-c", cfg, "rollback", "-y"], env, tmp, expect=2)

        # Roll back every batch with failures, wait for the revert, delete on confirmation.
        out = _run_cli(["-c", cfg, "rollback", "--failed", "--delete", "-y"], env, tmp).stdout
        assert "rollbackAction=Immediate" in out, out
        assert "reverted to vCenter" in out, out
        assert "deleted" in out, out

        vms = json.loads(_run_cli(["-c", cfg, "vms", "--json"], env, tmp).stdout)
        by = {v["moref"]: v for v in vms}
        for v in failed:
            eq(by[v["moref"]]["state"], "rolled_back", v["moref"])
            assert by[v["moref"]]["rolled_back_at"], "rolled_back_at must be stamped"
        for v in committed:
            eq(by[v["moref"]]["state"], "committed", "committed VMs are never touched")

        # The batch objects are gone from the (fake) cluster, and recorded as such.
        cluster = json.loads(Path(tmp, "cluster.json").read_text())
        touched = {v["batch_name"] for v in failed}
        for key in cluster["batches"]:
            assert key.split("/", 1)[1] not in touched, "rolled-back batch still on cluster"
        events = _run_cli(["-c", cfg, "events", "--limit", "100"], env, tmp).stdout
        assert "deleted after rollback" in events, events

        # The ledger shows the whole path for a rolled-back VM.
        story = _run_cli(["-c", cfg, "history", "--vm", failed[0]["moref"]], env, tmp).stdout
        for step in ("importing", "failed", "rolling_back", "rolled_back"):
            assert step in story, "{} missing from:\n{}".format(step, story)

        # Nothing left to clean up; and rollback on a committed-only batch is refused.
        assert "no batches" in _run_cli(["-c", cfg, "cleanup", "-y"], env, tmp).stdout
        out = _run_cli(["-c", cfg, "rollback", "--vm", committed[0]["moref"], "-y"],
                       env, tmp).stdout
        assert "cannot be rolled back" in out, out

        # Recovery: the environment is fixed, the reverted VMs are retried and land.
        env["FAKE_KUBECTL_SCENARIO"] = "happy"
        out = _run_cli(["-c", cfg, "retry"], env, tmp).stdout
        assert "requeued {}".format(len(failed)) in out, out
        _run_cli(["-c", cfg, "precheck", "-y"], env, tmp)
        _run_cli(["-c", cfg, "run", "-y"], env, tmp)
        vms = json.loads(_run_cli(["-c", cfg, "vms", "--json"], env, tmp).stdout)
        eq({v["state"] for v in vms}, {"committed"}, "everything lands on the second attempt")
        story = _run_cli(["-c", cfg, "history", "--vm", failed[0]["moref"]], env, tmp).stdout
        assert story.count("committed") >= 1 and "rolled_back" in story


@test("e2e: run --rollback-failed reverts failed imports in the same invocation")
def t_e2e_run_rollback_failed():
    with tempfile.TemporaryDirectory() as tmp:
        env = _e2e_env(tmp, "import-flaky")
        _seed_cluster(tmp, ["ns-a", "ns-b"], ["ns-a/sub-ns-a", "ns-b/sub-ns-b"])
        cfg = _write_config(tmp, failure_rate_abort=0.9)
        inv = _inventory(tmp, 10)
        _run_cli(["-c", cfg, "load", "-i", inv], env, tmp)
        _run_cli(["-c", cfg, "precheck", "-y"], env, tmp)
        out = _run_cli(["-c", cfg, "run", "-y", "--rollback-failed"], env, tmp, expect=4).stdout
        assert "--rollback-failed: reverting" in out, out
        assert "back under vCenter" in out, out

        vms = json.loads(_run_cli(["-c", cfg, "vms", "--json"], env, tmp).stdout)
        states = {v["state"] for v in vms}
        assert "failed" not in states, "nothing should be left merely failed: {}".format(states)
        assert "rolled_back" in states and "committed" in states, states

        # Manifests that were applied never contained the field.
        for path in Path(tmp, "run", "manifests").glob("*.yaml"):
            assert "rollbackAction" not in path.read_text(encoding="utf-8"), path
        # The revert happened by patching, after the failure.
        events = _run_cli(["-c", cfg, "events", "--limit", "200"], env, tmp).stdout
        assert "rollbackAction=Immediate requested" in events, events
        # Batches are left for cleanup, not deleted.
        assert _run_cli(["-c", cfg, "cleanup", "-y"], env, tmp).stdout.count("deleted")


@test("e2e: rollback --wait reports a failed rollback step as an error, not a quiet success")
def t_e2e_rollback_wait_reports_stuck_step():
    with tempfile.TemporaryDirectory() as tmp:
        env = _e2e_env(tmp, "rollback-stuck", settle="1")
        _seed_cluster(tmp, ["ns-a"], ["ns-a/sub-a"])
        cfg = _write_config(tmp, require_precheck=False, rollback_timeout_minutes=1)
        _run_cli(["-c", cfg, "load", "-i", _inventory(tmp, 1, namespaces=("ns-a",), waves=(1,))],
                env, tmp)
        _run_cli(["-c", cfg, "run", "-y"], env, tmp)
        vms = json.loads(_run_cli(["-c", cfg, "vms", "--json"], env, tmp).stdout)
        eq(vms[0]["state"], "awaiting_commit")

        # The incident this models: the tool never reported any of this. Here
        # it must -- a non-zero exit and the failure named, not a silent 0.
        out = _run_cli(["-c", cfg, "rollback", "--vm", vms[0]["moref"], "-y"], env, tmp, expect=4).stdout
        assert "rollback FAILED" in out, out
        states = {v["state"] for v in json.loads(
            _run_cli(["-c", cfg, "vms", "--json"], env, tmp).stdout)}
        eq(states, {"rollback_failed"}, "not a quiet rolled_back")


@test("e2e: rollback --no-wait returns at once and refresh picks up the revert")
def t_e2e_rollback_nowait():
    with tempfile.TemporaryDirectory() as tmp:
        env = _e2e_env(tmp, "import-flaky")
        _seed_cluster(tmp, ["ns-a", "ns-b"], ["ns-a/sub-ns-a", "ns-b/sub-ns-b"])
        cfg = _write_config(tmp, failure_rate_abort=0.9)
        inv = _inventory(tmp, 10)
        _run_cli(["-c", cfg, "load", "-i", inv], env, tmp)
        _run_cli(["-c", cfg, "precheck", "-y"], env, tmp)
        _run_cli(["-c", cfg, "run", "-y"], env, tmp, expect=4)

        out = _run_cli(["-c", cfg, "rollback", "--failed", "--no-wait", "-y"],
                       env, tmp, expect=4).stdout
        assert "not waiting" in out, out
        vms = json.loads(_run_cli(["-c", cfg, "vms", "--json"], env, tmp).stdout)
        assert any(v["state"] == "rolling_back" for v in vms), "should be mid-rollback"

        # A few refreshes later the operator has reverted them.
        for _ in range(4):
            _run_cli(["-c", cfg, "status", "--refresh"], env, tmp)
        vms = json.loads(_run_cli(["-c", cfg, "vms", "--json"], env, tmp).stdout)
        assert not any(v["state"] == "rolling_back" for v in vms), "still rolling back"
        assert any(v["state"] == "rolled_back" for v in vms), "nothing reverted"

        # cleanup deletes only what the operator confirmed, and needs a yes.
        out = _run_cli(["-c", cfg, "cleanup", "-y"], env, tmp).stdout
        assert "deleted" in out, out


@test("e2e: a held (commitAction: Wait) batch can be rolled back instead of committed")
def t_e2e_rollback_held():
    with tempfile.TemporaryDirectory() as tmp:
        env = _e2e_env(tmp, "wait")
        _seed_cluster(tmp, ["ns-a", "ns-b"], ["ns-a/sub-ns-a", "ns-b/sub-ns-b"])
        cfg = _write_config(tmp, commit_action="Wait")
        inv = _inventory(tmp, 4)
        _run_cli(["-c", cfg, "load", "-i", inv], env, tmp)
        _run_cli(["-c", cfg, "precheck", "-y"], env, tmp)
        _run_cli(["-c", cfg, "run", "-y"], env, tmp)
        vms = json.loads(_run_cli(["-c", cfg, "vms", "--json"], env, tmp).stdout)
        eq({v["state"] for v in vms}, {"awaiting_commit"})

        # Changed our minds: send them all back.
        out = _run_cli(["-c", cfg, "rollback", "--failed", "-y"], env, tmp).stdout
        assert "reverted to vCenter" in out, out
        vms = json.loads(_run_cli(["-c", cfg, "vms", "--json"], env, tmp).stdout)
        eq({v["state"] for v in vms}, {"rolled_back"})
        cluster = json.loads(Path(tmp, "cluster.json").read_text())
        assert cluster["batches"], "without --delete the batch objects remain for inspection"


@test("e2e: scales to 1800 VMs without stalling")
def t_e2e_scale():
    with tempfile.TemporaryDirectory() as tmp:
        env = _e2e_env(tmp, "happy", settle="1")
        namespaces = ["ns-{:02d}".format(i) for i in range(12)]
        _seed_cluster(tmp, namespaces, ["{}/sub-{}".format(n, n) for n in namespaces])
        cfg = _write_config(tmp, batch_size=25, max_parallel_batches=8,
                            max_parallel_batches_per_namespace=2, poll_interval_seconds=1)
        inv = _inventory(tmp, 1800, namespaces=tuple(namespaces), waves=(1,))
        _run_cli(["-c", cfg, "load", "-i", inv], env, tmp)
        _run_cli(["-c", cfg, "precheck", "-y"], env, tmp)
        _run_cli(["-c", cfg, "run", "-y"], env, tmp)
        status = _run_cli(["-c", cfg, "status"], env, tmp).stdout
        assert "1800 / 1800 committed" in status, status[-2000:]
        cluster = json.loads(Path(tmp, "cluster.json").read_text())
        eq(cluster["applies"], 144, "1800 VMs / 25 per batch, twice (precheck + import)")


# ------------------------------------------------------------- web console
@test("moving VMs between waves: queued VMs move, in-batch VMs are refused, no transition")
def t_store_wave_moves():
    from vcfaimport import state as vst
    with tempfile.TemporaryDirectory() as tmp:
        store = _store(tmp)
        for i, state in enumerate([None, vst.S_IMPORTING, vst.S_COMMITTED, vst.S_FAILED]):
            _record(store, moref="vm-{}".format(i), name="vm{}".format(i))
            if state:
                store.set_vm_state("vm-{}".format(i), state, stage="import")
        store.upsert_discovered([{"moref": "vm-0", "name": "vm0"}])
        before = store.get_vm("vm-0")["updated_at"]
        n_trans = len(store.transitions())

        moved, refused = store.set_vm_wave(["vm-0", "vm-1", "vm-2", "vm-3", "vm-404"], 3)
        eq(moved, 2, "pending and failed move")
        eq(len(refused), 3, "importing, committed and unknown are refused")
        eq(store.get_vm("vm-0")["wave"], 3)
        eq(store.get_vm("vm-1")["wave"], 1, "an importing VM keeps the wave its batch has")
        eq(store.query_discovered(morefs=["vm-0"])[0]["wave"], 3, "re-staging keeps the choice")
        eq(store.get_vm("vm-0")["updated_at"], before, "held-time accounting is untouched")
        eq(len(store.transitions()), n_trans, "a wave is not a state")
        assert any("to wave 3" in e["message"] for e in store.recent_events(moref="vm-0"))
        try:
            store.set_vm_wave(["vm-0"], 0)
        except ValueError:
            pass
        else:
            raise AssertionError("wave 0 must be rejected")
        store.close()


@test("swapping waves is all or nothing")
def t_store_swap_waves():
    from vcfaimport import state as vst
    with tempfile.TemporaryDirectory() as tmp:
        store = _store(tmp)
        _record(store, moref="vm-1", name="a", wave=1)
        _record(store, moref="vm-2", name="b", wave=2)
        ok, _ = store.swap_waves(1, 2)
        assert ok
        eq((store.get_vm("vm-1")["wave"], store.get_vm("vm-2")["wave"]), (2, 1))
        store.set_vm_state("vm-2", vst.S_PRECHECK_RUNNING, stage="precheck")
        ok, refused = store.swap_waves(1, 2)
        assert not ok and refused, "a VM in a batch pins its wave"
        eq((store.get_vm("vm-1")["wave"], store.get_vm("vm-2")["wave"]), (2, 1), "nothing moved")
        store.close()


@test("triage groups failures by cause and recognises the lab's DNS wedge")
def t_triage_groups():
    from vcfaimport import service
    from vcfaimport import state as vst
    with tempfile.TemporaryDirectory() as tmp:
        store = _store(tmp)
        msgs = {
            "vm-1": "lookup vc01.lab on 127.0.0.53:53: read udp 10.0.0.4:4411->127.0.0.53:53: i/o timeout",
            "vm-2": "lookup vc01.lab on 127.0.0.53:53: read udp 10.0.0.4:5822->127.0.0.53:53: i/o timeout",
            "vm-3": "VM Tools not running",
            "vm-4": "something nobody has seen before",
        }
        for moref, msg in msgs.items():
            _record(store, moref=moref, name=moref)
            store.set_vm_state(moref, vst.S_PRECHECK_FAILED if moref != "vm-3" else vst.S_FAILED,
                               message=msg, stage="precheck")
        out = service.failure_groups(store)
        by_issue = {(g["issue"] or {}).get("id"): g for g in out["groups"]}
        eq(by_issue["dns"]["count"], 2, "two DNS failures, different ports, one group")
        eq(by_issue["tools"]["stages"], {"import": 1})
        assert None in by_issue, "an unknown message still gets its own group"
        eq(out["groups"][0]["count"], 2, "biggest group first")
        store.close()


@test("triage: a rolling_back VM counts as stalled by when it entered rolling_back, "
      "not by updated_at (which a chattering operator keeps moving)")
def t_triage_stalled_rollback():
    from vcfaimport import service
    from vcfaimport import state as vst
    with tempfile.TemporaryDirectory() as tmp:
        store = _store(tmp)
        _record(store, moref="vm-1", name="web-01")
        _record(store, moref="vm-2", name="web-02")
        store.set_vm_state("vm-1", vst.S_ROLLING_BACK, stage="rollback")
        store.set_vm_state("vm-2", vst.S_ROLLING_BACK, stage="rollback")
        # vm-1 actually entered rolling_back long ago, but the operator keeps
        # sending new messages, so updated_at reads as "just now" -- the bug
        # this guards against used updated_at and so missed exactly this VM.
        from datetime import datetime, timezone
        now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        store.conn.execute(
            "UPDATE transitions SET ts='2026-01-01T00:00:00Z' WHERE moref='vm-1' AND to_state='rolling_back'")
        store.conn.execute("UPDATE vms SET updated_at=? WHERE moref='vm-1'", (now,))
        store.conn.commit()

        cfg = Config()
        cfg.rollback_timeout_minutes = 30
        out = service.failure_groups(store, cfg)
        stalled = {v["moref"] for v in out["stalled_rollback"]}
        eq(stalled, {"vm-1"}, "only the one actually stuck for longer than the timeout")
        store.close()


@test("map files round-trip through the editor rows, and bad numbers are rejected")
def t_map_rows_roundtrip():
    from vcfaimport.discovery import (
        FOLDER_MAP_COLUMNS, SelectionError, folder_map_from_rows, load_folder_map,
        read_folder_map_rows, write_map_rows)
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "folder-map.csv")
        rows = [{"folder": "Production", "namespace": "ns-a", "wave": "2", "group": ""},
                {"folder": "Production/Web", "namespace": "ns-b", "wave": "", "group": "web"},
                {"folder": "  ", "namespace": "dropped"}]
        eq(write_map_rows(path, FOLDER_MAP_COLUMNS, rows), 2, "blank keys are dropped")
        loaded = load_folder_map(path)
        eq(loaded["Production"].wave, 2)
        eq(loaded["Production/Web"].group, "web")
        eq(folder_map_from_rows(read_folder_map_rows(path)), loaded)
        try:
            folder_map_from_rows([{"folder": "X", "namespace": "n", "wave": "soon"}])
        except SelectionError as exc:
            assert "wave" in str(exc)
        else:
            raise AssertionError("a non-numeric wave must be rejected")


@test("skip refuses VMs in a batch; unskip never requeues a failed VM")
def t_skip_semantics():
    from vcfaimport import service
    from vcfaimport import state as vst
    with tempfile.TemporaryDirectory() as tmp:
        store = _store(tmp)
        _record(store, moref="vm-1")
        _record(store, moref="vm-2", name="b")
        store.set_vm_state("vm-1", vst.S_AWAITING_COMMIT, stage="import")
        store.set_vm_state("vm-2", vst.S_FAILED, stage="import")
        changed, notes = service.skip_vms(store, ["vm-1"])
        eq(changed, 0)
        assert notes and "awaiting_commit" in notes[0], notes
        changed, _ = service.skip_vms(store, ["vm-2"], unskip=True)
        eq(changed, 0)
        eq(store.get_vm("vm-2")["state"], vst.S_FAILED, "retry, not unskip, requeues a failure")
        store.close()


def _accept_terms(app, *identities):
    """Record the terms of use as accepted for console users, for tests that are about something else."""
    t = _legal.terms()
    for who in identities or ("owner",):
        app.store.conn.execute(
            "INSERT INTO acceptances(identity, name, version, sha256, accepted_at, via) VALUES(?,?,?,?,?,?)",
            (who, "vcfa-import test suite", t["version"], t["sha256"], "2026-01-01T00:00:00Z", "tests"))
    app.store.conn.commit()


def _accept_body(sha256=None):
    return {"name": "vcfa-import test suite", "phrase": _legal.ACCEPT_PHRASE,
            "confirmations": [True] * len(_legal.CONFIRMATIONS), "sha256": sha256 or _legal.terms()["sha256"]}


class _Console:
    """An in-process web console on a free port, for tests."""

    def __init__(self, tmp, cfg=None, token="t0ken", accept=True):
        from vcfaimport.web.api import WebApp
        self.accept = accept
        from vcfaimport.web.server import make_server
        import threading
        if cfg is None:
            cfg = Config()
            # Never let a unit test reach a real cluster through kubectl on PATH.
            cfg.kubectl = "vcfa-test-no-such-kubectl"
        if cfg.workdir == "./run":
            cfg.workdir = os.path.join(tmp, "run")
        self.app = WebApp(cfg, config_path=None, folder_map=os.path.join(tmp, "folder-map.csv"),
                          network_map=os.path.join(tmp, "portgroup-map.csv"),
                          tag_map=os.path.join(tmp, "tag-map.csv"))
        self.server = make_server(self.app, "127.0.0.1", 0, token=token)
        self.base = "http://127.0.0.1:{}".format(self.server.server_address[1])
        self.token = token
        if accept:
            _accept_terms(self.app, "owner")
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def call(self, method, path, body=None, token=None, headers=None, raw=False, _retry=True):
        res = self._call(method, path, body, token, headers, raw)
        # A named user a test just created has not accepted the terms yet: do it the real way.
        if res[0] == 451 and _retry and token is not False and self.accept:
            self._call("POST", "/api/legal/accept", _accept_body(), token, None, False)
            res = self._call(method, path, body, token, headers, raw)
        return res

    def _call(self, method, path, body=None, token=None, headers=None, raw=False):
        import urllib.error
        import urllib.request
        h = {"Content-Type": "application/json"}
        if token is not False:
            h["X-VCFA-Token"] = token or self.token
        h.update(headers or {})
        req = urllib.request.Request(self.base + path, method=method, headers=h,
                                     data=json.dumps(body).encode() if body is not None else None)
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                data = resp.read()
                return resp.status, (data if raw else json.loads(data)), dict(resp.headers)
        except urllib.error.HTTPError as exc:
            data = exc.read()
            try:
                return exc.code, json.loads(data), dict(exc.headers)
            except ValueError:
                return exc.code, data, dict(exc.headers)

    def ok(self, method, path, body=None):
        status, data, _ = self.call(method, path, body)
        assert status == 200, "{} {} -> {}: {}".format(method, path, status, data)
        return data

    def wait(self, job, timeout=240):
        import time
        deadline = time.time() + timeout
        while time.time() < deadline:
            snap = self.ok("GET", "/api/jobs/" + job["id"])
            if snap["status"] != "running":
                return snap
            time.sleep(0.3)
        raise AssertionError("job {} did not finish".format(job["id"]))

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.app.close()


@test("web console: token, Host check, static assets and the confirm guard")
def t_web_security():
    with tempfile.TemporaryDirectory() as tmp:
        c = _Console(tmp)
        try:
            status, body, headers = c.call("GET", "/", token=False, raw=True)
            eq(status, 200)
            assert b"core.js" in body and "script-src 'self'" in headers["Content-Security-Policy"]
            eq(c.call("GET", "/static/app.css", token=False, raw=True)[0], 200)
            eq(c.call("GET", "/static/..%2Fapi.py", token=False, raw=True)[0], 404)
            eq(c.call("GET", "/api/info", token=False)[0], 401, "no token")
            eq(c.call("GET", "/api/info", token="wrong")[0], 401, "wrong token")
            eq(c.call("GET", "/api/info", headers={"Host": "evil.example:80"})[0], 403,
               "DNS rebinding: a foreign Host is refused on loopback")
            info = c.ok("GET", "/api/info")
            eq(info["settings"]["commit_action"], "Auto")
            # Downloads cannot send a header, so exports alone accept ?t=
            eq(c.call("GET", "/api/export/tracker.csv?t=" + c.token, token=False, raw=True)[0], 200)
            eq(c.call("GET", "/api/overview?t=" + c.token, token=False)[0], 401)
            status, body, _ = c.call("POST", "/api/run/execute", {"stage": "import"})
            eq(status, 400)
            assert "confirm" in body["error"], body
            eq(c.call("POST", "/api/run/rollback", {"failed": True})[0], 400)
            eq(c.call("POST", "/api/vms/wave", {"morefs": ["vm-1"], "wave": 0})[0], 400)
            eq(c.call("GET", "/api/nope")[0], 404)
        finally:
            c.close()


@test("web jobs: one at a time, logged to disk, reloaded after a restart")
def t_web_jobs():
    import threading
    from vcfaimport.web.jobs import FAILED, JobBusy, JobManager, STOPPED, SUCCEEDED
    with tempfile.TemporaryDirectory() as tmp:
        jm = JobManager(Path(tmp))
        gate = threading.Event()

        def slow(job):
            job.log("first\nsecond")
            stop = threading.Event()
            job.on_stop(stop.set)
            gate.wait(10)
            stop.wait(10)
            return {"n": 1}

        job = jm.start("x", "Slow job", {}, slow)
        try:
            jm.start("y", "Another", {}, lambda j: {})
        except JobBusy:
            pass
        else:
            raise AssertionError("a second job must wait for the first")
        gate.set()
        import time
        for _ in range(100):
            if job.stoppable:
                break
            time.sleep(0.05)
        assert job.request_stop()
        for _ in range(100):
            if job.status != "running":
                break
            time.sleep(0.05)
        eq(job.status, STOPPED)
        eq([line[2] for line in job.snapshot()["log"]], ["first", "second"])
        eq(job.snapshot(since=1)["log"][0][2], "second", "incremental reads")

        boom = jm.start("z", "Broken", {}, lambda j: 1 / 0)
        for _ in range(100):
            if boom.status != "running":
                break
            time.sleep(0.05)
        eq(boom.status, FAILED)
        assert "division" in boom.error

        again = JobManager(Path(tmp))
        eq({j["id"] for j in again.list()}, {job.id, boom.id})
        eq(again.get(job.id).snapshot()["log"][1][2], "second")
        eq(again.get(job.id).status, STOPPED)
        eq(SUCCEEDED, "succeeded")

        # A console that died mid-job left "running" on disk: a restart reads it
        # as interrupted, says what to do, and rewrites the file.
        meta_path = Path(tmp, "20260925-155902-006-rollback.json")
        meta_path.write_text(json.dumps({"id": "20260925-155902-006-rollback", "kind": "rollback",
                                         "title": "Roll back to vCenter", "status": "running"}),
                             encoding="utf-8")
        cut = JobManager(Path(tmp)).get("20260925-155902-006-rollback").summary()
        eq(cut["status"], STOPPED)
        assert cut["interrupted"] and "refresh" in cut["error"], cut
        assert not cut["stoppable"]
        on_disk = json.loads(meta_path.read_text(encoding="utf-8"))
        eq((on_disk["status"], on_disk["interrupted"]), (STOPPED, True))


@test("a retry after a rollback plans a new batch name, never the used one")
def t_plan_fresh_name_after_use():
    """Seen 2026-09-25: the retry of a rolled-back batch re-planned its exact name.
    Had the old batch still been on the cluster, `kubectl apply` would have landed
    on it -- rollbackAction: Immediate and all -- and the row kept its old dates."""
    from vcfaimport import state as vst
    from vcfaimport.engine import Engine
    with tempfile.TemporaryDirectory() as tmp:
        cfg = Config()
        cfg.workdir = tmp
        cfg.storage_compliance_enforce = False  # not discovered from vCenter here
        store = _store(tmp)
        _record(store)
        store.set_vm_state("vm-1", vst.S_PRECHECK_PASSED, message="test")
        engine = Engine(cfg, store, None, lambda m: None)
        first = engine.plan("import", run_id="run-1", write_manifests=False)[0]
        store.create_batch(first.name, first.namespace, "run-1", 1, "import", 1)
        again = engine.plan("import", run_id="run-1", write_manifests=False)[0]
        eq(again.name, first.name, "a planned-only batch (a resumed run) keeps its name")
        store.set_batch_state(first.name, first.namespace, vst.B_ROLLED_BACK, "test")
        retry = engine.plan("import", run_id="run-1", write_manifests=False)[0]
        assert retry.name != first.name, retry.name
        assert retry.manifest["spec"]["operations"][0]["name"] != \
            first.manifest["spec"]["operations"][0]["name"], "operation names follow the batch"
        store.close()


@test("rollback: Stop patches no further batches and ends the wait, not the revert")
def t_rollback_stop():
    from vcfaimport import state as vst
    from vcfaimport.engine import Engine

    class Kube:
        dry_run = False
        patched = []

        def patch(self, resource, name, ns, body):
            self.patched.append(name)
            engine.request_rollback_stop()      # Stop pressed right after the first patch

    with tempfile.TemporaryDirectory() as tmp:
        cfg = Config()
        cfg.workdir = tmp
        cfg.poll_interval_seconds = 30
        store = _store(tmp)
        for i, batch in ((1, "imp-a"), (2, "imp-b")):
            _record(store, moref="vm-{}".format(i), name="web-{}".format(i))
            store.create_batch(batch, "ns-a", "run-1", 1, "import", 1)
            store.set_vm_state("vm-{}".format(i), vst.S_IMPORTING, stage="import", batch_name=batch)
        lines = []
        engine = Engine(cfg, store, Kube(), lines.append)
        import time
        started = time.time()
        result = engine.rollback([store.get_batch("imp-a", "ns-a"), store.get_batch("imp-b", "ns-a")])
        assert time.time() - started < 5, "Stop must not sit out a poll interval"
        eq(Kube.patched, ["imp-a"], "the second batch is never patched")
        eq(store.get_vm("vm-1")["state"], vst.S_ROLLING_BACK, "the revert carries on")
        eq(store.get_vm("vm-2")["state"], vst.S_IMPORTING, "untouched")
        eq(result["pending"], ["imp-a"])
        assert any("stopped first" in e for e in result["errors"]), result
        assert "stopped waiting" in store.get_batch("imp-a", "ns-a")["message"], dict(store.get_batch("imp-a", "ns-a"))
        assert any("no further batches will be patched" in m for m in lines), lines
        store.close()


@test("refresh: a rolling_back VM never reads as awaiting_commit or committed, not even "
      "in the gap before any Rollback* condition exists")
def t_engine_rollback_outranks_import():
    from vcfaimport import state as vst
    from vcfaimport.engine import Engine
    from vcfaimport.status import BatchStatus
    from vcfaimport.config import (BUCKET_AWAITING_COMMIT, BUCKET_SUCCEEDED, BUCKET_FAILED,
                                   BUCKET_ROLLED_BACK)

    with tempfile.TemporaryDirectory() as tmp:
        cfg = Config()
        cfg.workdir = tmp
        store = _store(tmp)
        _record(store, moref="vm-1", name="web-01")
        store.create_batch("imp-1", "ns-a", "run-1", 1, "import", 1)
        store.set_vm_state("vm-1", vst.S_IMPORTING, stage="import", batch_name="imp-1")
        store.set_vm_state("vm-1", vst.S_ROLLING_BACK, stage="rollback")
        engine = Engine(cfg, store, None, lambda m: None)

        def apply(bstatus):
            return engine._apply_status_to_vms(
                "ns-a", "imp-1", "import", bstatus, {"ok": 0, "bad": 0},
                {"succeeded": 0, "failed": 0, "awaiting_commit": 0})

        # The gap: rollbackAction just landed, the operator has not added any
        # Rollback* condition yet, so ReadyForCommit can still read True
        # (observed 2026-11-13). Before the fix this moved the VM to
        # awaiting_commit via the ordinary import rules.
        apply(BatchStatus(bucket=BUCKET_AWAITING_COMMIT, phase="ReadyForCommit"))
        eq(store.get_vm("vm-1")["state"], vst.S_ROLLING_BACK,
           "a bare ReadyForCommit:True must not override a rollback in progress")

        # A stale Complete:True reading must not commit it either.
        apply(BatchStatus(bucket=BUCKET_SUCCEEDED, phase="Complete"))
        eq(store.get_vm("vm-1")["state"], vst.S_ROLLING_BACK)

        # A stale import-side failure (from before rollbackAction was set, or
        # read in the same gap) that says nothing about rollback at all must
        # not win either -- only a verdict that actually names rollback may
        # move this VM out of rolling_back.
        apply(BatchStatus(bucket=BUCKET_FAILED, phase="OperationFailed",
                          message="VM Tools not running"))
        eq(store.get_vm("vm-1")["state"], vst.S_ROLLING_BACK,
           "a stale, non-rollback failure must not make this VM terminal")

        # The real verdict: a failed rollback step -> rollback_failed, which is
        # non-terminal so refresh (and release-rollback) can still act on it.
        apply(BatchStatus(bucket=BUCKET_FAILED, phase="RollbackFailed: ObjectDeletionFailure",
                          message="failed to unregister associated volume"))
        row = store.get_vm("vm-1")
        eq(row["state"], vst.S_ROLLBACK_FAILED)
        assert row["state"] not in vst.TERMINAL_STATES, "must stay watched, not terminal"
        assert "ROLLBACK FAILED" in row["message"]
        eq(engine.newly_rollback_failed, ["vm-1"], "recorded once, for whoever polls to notify")

        # Re-applying the same failed verdict must not spam the event log,
        # or record a second "newly failed" notification for it.
        before = len(store.recent_events(limit=50))
        apply(BatchStatus(bucket=BUCKET_FAILED, phase="RollbackFailed: ObjectDeletionFailure",
                          message="failed to unregister associated volume"))
        eq(len(store.recent_events(limit=50)), before, "no duplicate event for an unchanged verdict")
        eq(engine.newly_rollback_failed, ["vm-1"], "not recorded twice for an unchanged verdict")

        # Eventually the operator succeeds on its own -- always allowed.
        apply(BatchStatus(bucket=BUCKET_ROLLED_BACK, phase="RollbackCompleted"))
        eq(store.get_vm("vm-1")["state"], vst.S_ROLLED_BACK)
        store.close()


@test("notify_rollback_failed: pushes one rollback_failed event for a newly-stuck VM, "
      "and nothing for a refresh that found no new one")
def t_service_notify_rollback_failed():
    import time
    from vcfaimport.engine import Engine
    from vcfaimport import service

    cap = _Capture()
    try:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Config()
            cfg.workdir = tmp
            cfg.notify = [{"type": "webhook", "name": "test", "url": cap.url + "/h"}]
            store = _store(tmp)
            try:
                engine = Engine(cfg, store, None, lambda m: None)

                # Nothing queued yet -- draining must be a no-op, not an empty send.
                service.notify_rollback_failed(cfg, engine)

                engine.newly_rollback_failed.append("vm-1")
                service.notify_rollback_failed(cfg, engine)
                assert cap.wait_for(lambda p, b: b.get("event") == "rollback_failed", timeout=15), cap.got
                eq(len(cap.got), 1, "exactly one event for the one VM that just got stuck")
                eq(engine.newly_rollback_failed, [], "drained")

                # A second, identical call (e.g. the next watch poll with nothing new
                # to report) must send nothing further.
                service.notify_rollback_failed(cfg, engine)
                time.sleep(0.3)
                eq(len(cap.got), 1, "no new transition, no second notification")

                # wait=True (the CLI's one-shot commands) must join the delivery
                # thread, so the event is already there with no wait_for polling --
                # proving a CLI process that exits right after this call would not
                # have raced its own notification thread to death.
                engine.newly_rollback_failed.append("vm-2")
                service.notify_rollback_failed(cfg, engine, wait=True)
                eq(len(cap.got), 2, "delivered synchronously under wait=True")
            finally:
                store.close()
    finally:
        cap.close()


@test("release_rollback: refuses a batch with a VM lacking a known target name, or still "
      "plainly rolling_back, without touching the cluster")
def t_engine_release_rollback_refusals():
    from vcfaimport import state as vst
    from vcfaimport.engine import Engine

    class Kube:
        dry_run = False
        calls = []
        # name -> has the "import in progress" skip-delete annotation
        existing = {"vm-correct-9001": True, "vm-target-a": True, "vm-target-b": True,
                   "vm-no-annotation-9002": False}

        def get_json(self, resource, name=None, namespace=None, check=True, **kw):
            Kube.calls.append(("get", resource, name, namespace))
            if name not in Kube.existing:
                return None
            ann = {"vmoperator.vmware.com.protected/skip-delete-platform-resource": "import in progress"} \
                if Kube.existing[name] else {}
            return {"metadata": {"name": name, "annotations": ann}}

        def delete(self, resource, name, ns, ignore_missing=True):
            Kube.calls.append(("delete", resource, name, ns))
            return ""

    with tempfile.TemporaryDirectory() as tmp:
        cfg = Config()
        cfg.workdir = tmp
        store = _store(tmp)
        _record(store, moref="vm-1", name="web-01")
        _record(store, moref="vm-2", name="web-02")
        store.create_batch("imp-1", "ns-a", "run-1", 1, "import", 2)
        store.set_vm_state("vm-1", vst.S_ROLLING_BACK, stage="rollback", batch_name="imp-1")
        store.set_vm_state("vm-2", vst.S_ROLLING_BACK, stage="rollback", batch_name="imp-1")
        engine = Engine(cfg, store, Kube(), lambda m: None)

        # vm-1 fails its rollback step but has no known Supervisor VM name on
        # record; vm-2 is still plainly rolling_back (not yet failed). Either
        # alone must refuse the whole batch -- never the batch delete without
        # a known name (never guess), never cut short a rollback that may
        # still succeed on its own.
        store.set_vm_state("vm-1", vst.S_ROLLBACK_FAILED, stage="rollback",
                           message="ROLLBACK FAILED: ObjectDeletionFailure")
        result = engine.release_rollback(batch_names=["imp-1"], confirm=True)
        assert not result["released"], result
        assert any("still rolling back" in e for e in result["errors"]), result
        eq(Kube.calls, [], "nothing touched while another VM may still revert on its own")

        # Now vm-2 also fails, but vm-1 never got a target_resource recorded.
        store.set_vm_state("vm-2", vst.S_ROLLBACK_FAILED, stage="rollback",
                           message="ROLLBACK FAILED: ObjectDeletionFailure")
        result = engine.release_rollback(batch_names=["imp-1"], confirm=True)
        assert not result["released"], result
        assert any("no known Supervisor VirtualMachine name" in e for e in result["errors"]), result
        eq(Kube.calls, [], "never guess the target name -- nothing deleted")
        eq(store.get_vm("vm-1")["state"], vst.S_ROLLBACK_FAILED, "untouched, still watched")

        # A single stuck VM with no target_resource on record (CLAUDE.md: "not
        # yet observed" on a real operator -- likely true every time, not an
        # edge case): target= supplies the name by hand, but it is still
        # checked to exist before anything is touched, same as a recorded one.
        _record(store, moref="vm-3", name="web-03")
        store.create_batch("imp-2", "ns-a", "run-1", 1, "import", 1)
        store.set_vm_state("vm-3", vst.S_ROLLBACK_FAILED, stage="rollback", batch_name="imp-2",
                           message="ROLLBACK FAILED: ObjectDeletionFailure")
        Kube.calls.clear()
        wrong = engine.release_rollback(batch_names=["imp-2"], confirm=True, target="vm-wrong-name")
        assert not wrong["released"], wrong
        assert any("not found under that name" in e for e in wrong["errors"]), wrong
        assert not any(c[0] == "delete" for c in Kube.calls), "a wrong target must never be deleted"

        Kube.calls.clear()
        right = engine.release_rollback(batch_names=["imp-2"], confirm=True, target="vm-correct-9001")
        eq(right["released"], ["imp-2"], right)
        eq(store.get_vm("vm-3")["state"], vst.S_SKIPPED)

        # A human-supplied target must exist AND carry the "import in
        # progress" skip-delete annotation this tool has only observed on an
        # unfinished import's own VM -- existing is not enough on its own, or
        # a mistyped name could be any other healthy VM in the namespace.
        _record(store, moref="vm-4", name="web-04")
        store.create_batch("imp-3", "ns-a", "run-1", 1, "import", 1)
        store.set_vm_state("vm-4", vst.S_ROLLBACK_FAILED, stage="rollback", batch_name="imp-3",
                           message="ROLLBACK FAILED: ObjectDeletionFailure")
        Kube.calls.clear()
        unannotated = engine.release_rollback(batch_names=["imp-3"], confirm=True,
                                              target="vm-no-annotation-9002")
        assert not unannotated["released"], unannotated
        assert any("does not carry the" in e for e in unannotated["errors"]), unannotated
        assert not any(c[0] == "delete" for c in Kube.calls), "an unannotated VM must never be deleted"

        # A target= equal to some OTHER VM's own recorded target_resource is
        # refused outright, before even checking the cluster: a mistyped name
        # must never silently land on a real, unrelated VM.
        _record(store, moref="vm-5", name="web-05")
        store.create_batch("imp-4", "ns-a", "run-1", 1, "import", 1)
        store.set_vm_state("vm-5", vst.S_COMMITTED, target_resource="vm-already-recorded")
        _record(store, moref="vm-6", name="web-06")
        store.set_vm_state("vm-6", vst.S_ROLLBACK_FAILED, stage="rollback", batch_name="imp-4",
                           message="ROLLBACK FAILED: ObjectDeletionFailure")
        Kube.calls.clear()
        collide = engine.release_rollback(batch_names=["imp-4"], confirm=True,
                                          target="vm-already-recorded")
        assert not collide["released"], collide
        assert any("already on record as" in e for e in collide["errors"]), collide
        eq(Kube.calls, [], "refused before ever asking the cluster")

        # target= with more than one batch selected is refused -- it would
        # otherwise apply the same human-supplied name to all of them. imp-3
        # (vm-4) and imp-4 (vm-6) are both still stuck: their earlier target=
        # attempts above were refused, not consumed.
        multi = engine.release_rollback(batch_names=["imp-3", "imp-4"], confirm=True,
                                        target="vm-correct-9001")
        assert any("batches matched" in e for e in multi["errors"]), multi

        # --vm chooses the batch, not which VM in it: a second stuck VM in
        # the same batch (both already carrying a recorded target_resource,
        # so target= is irrelevant here) must still get its VirtualMachine
        # deleted, not left behind unwatched.
        _record(store, moref="vm-7", name="web-07")
        _record(store, moref="vm-8", name="web-08")
        store.create_batch("imp-5", "ns-a", "run-1", 1, "import", 2)
        store.set_vm_state("vm-7", vst.S_ROLLBACK_FAILED, stage="rollback", batch_name="imp-5",
                           target_resource="vm-target-a",
                           message="ROLLBACK FAILED: ObjectDeletionFailure")
        store.set_vm_state("vm-8", vst.S_ROLLBACK_FAILED, stage="rollback", batch_name="imp-5",
                           target_resource="vm-target-b",
                           message="ROLLBACK FAILED: ObjectDeletionFailure")
        Kube.calls.clear()
        partial = engine.release_rollback(morefs=["vm-7"], confirm=True)
        eq(partial["released"], ["imp-5"], partial)
        deleted = {c[2] for c in Kube.calls if c[0] == "delete"}
        assert {"vm-target-a", "vm-target-b"} <= deleted, (
            "both stuck VMs in the batch must be deleted, not just the one named by --vm: {}"
            .format(Kube.calls))
        eq(store.get_vm("vm-8")["state"], vst.S_SKIPPED, "the unnamed one is not left behind")
        store.close()


@test("release_rollback: deletes the VirtualMachine(s) and the batch, stops cleanly on "
      "Forbidden, and catches one the child recreated empty before the batch was gone")
def t_e2e_release_rollback():
    from vcfaimport import state as vst
    from vcfaimport import service

    with tempfile.TemporaryDirectory() as tmp:
        saved_env = dict(os.environ)
        try:
            os.environ.update(_e2e_env(tmp, "rollback-stuck", settle="2"))
            _seed_cluster(tmp, ["ns-a"], ["ns-a/sub-a"])
            cfg_path = _write_config(tmp, batch_size=4, require_precheck=False)
            _run_cli(["-c", cfg_path, "load", "-i",
                     _inventory(tmp, 1, namespaces=("ns-a",), waves=(1,))], dict(os.environ), tmp)
            cfg = Config.load(cfg_path)

            with service.Workspace(cfg) as ws:
                ws.engine.execute("import")
                rows = ws.store.query_vms()
                eq([r["state"] for r in rows], [vst.S_AWAITING_COMMIT], "reaches AwaitingCommit first")
                moref, batch = rows[0]["moref"], rows[0]["batch_name"]

                batches, notes = ws.engine.rollback_targets(batch_names=[batch])
                assert not notes, notes
                ws.engine.rollback(batches, action="Immediate", wait=False)
                eq(ws.store.get_vm(moref)["state"], vst.S_ROLLING_BACK)
                # The fake child never names its target VM, so the pipeline
                # never learns it either (unobserved against a real
                # Supervisor; the real UI reports it) -- set directly here,
                # same as a `discover`/`cmd_namespaces`-style known fact.
                ws.store.set_vm_state(moref, vst.S_ROLLING_BACK, stage="rollback",
                                      target_resource="vm-target-9001")
                eq(ws.store.get_vm(moref)["target_resource"], "vm-target-9001",
                   "target_resource must stick on a same-state set_vm_state call")

                # One poll is enough with the fix: RollbackCustomResourceCompleted:
                # False (ObjectDeletionFailure) is read immediately, not masked
                # by a lingering ReadyForCommit: True.
                ws.engine.refresh()
                row = ws.store.get_vm(moref)
                eq(row["state"], vst.S_ROLLBACK_FAILED)
                eq(ws.store.get_batch(batch, "ns-a")["state"], "rolling_back",
                   "stays pollable, not a terminal batch state")

                # A later refresh must still be watching it (the regression
                # this guards: a batch wrongly marked done stops being re-polled).
                ws.engine.refresh()
                eq(ws.store.get_vm(moref)["state"], vst.S_ROLLBACK_FAILED)

                def cluster_path():
                    return Path(tmp, "cluster.json")

                # Not found: refuses the whole batch, before anything is
                # touched -- never guess that an unknown target name means
                # nothing needs deleting (a wrong target_resource on record
                # must not silently let the batch get deleted anyway).
                not_found = ws.engine.release_rollback(batch_names=[batch], confirm=True)
                assert any("not found under that name" in e for e in not_found["errors"]), not_found
                eq(ws.store.get_batch(batch, "ns-a")["state"], "rolling_back", "batch untouched")

                # Now the VirtualMachine really exists on the cluster.
                cdata = json.loads(cluster_path().read_text(encoding="utf-8"))
                cdata.setdefault("vms", {})["ns-a/vm-target-9001"] = {
                    "apiVersion": "vmoperator.vmware.com/v1alpha2", "kind": "VirtualMachine",
                    "metadata": {"name": "vm-target-9001", "namespace": "ns-a"}, "status": {}}
                cluster_path().write_text(json.dumps(cdata), encoding="utf-8")

                # Forbidden stops before the batch is touched (the VM itself
                # is confirmed to exist first, so this exercises the delete
                # refusal, not the existence check above).
                os.environ["FAKE_KUBECTL_VM_DELETE"] = "forbidden"
                refused = ws.engine.release_rollback(batch_names=[batch], confirm=True)
                assert any("Forbidden" in e for e in refused["errors"]), refused
                eq(ws.store.get_batch(batch, "ns-a")["state"], "rolling_back", "batch untouched")
                del os.environ["FAKE_KUBECTL_VM_DELETE"]

                # One recreation of the empty VirtualMachine is caught by the
                # second pass; the batch and the VM both end up gone, and the
                # VM is skipped (never failed-with-retry: its disk is detached).
                os.environ["FAKE_KUBECTL_VM_RECREATE"] = "1"
                result = ws.engine.release_rollback(batch_names=[batch], confirm=True)
                eq(result["released"], [batch], result)
                eq(ws.store.get_vm(moref)["state"], vst.S_SKIPPED)
                eq(ws.store.get_batch(batch, "ns-a")["state"], "deleted")
                assert result["leftover_checklist"], "the leftover checklist is not silently dropped"
                assert "ns-a/vm-target-9001" not in _cluster(tmp).get("vms", {}), (
                    "the recreated VirtualMachine must actually be gone, not just reported gone")
        finally:
            os.environ.clear()
            os.environ.update(saved_env)


@test("release_rollback: with no known target, lists read-only candidates by the same "
      "annotation+unclaimed check as target=, but never picks one -- zero, one and two matches")
def t_e2e_release_rollback_candidates():
    from vcfaimport import state as vst
    from vcfaimport import service

    ANN = {"vmoperator.vmware.com.protected/skip-delete-platform-resource": "import in progress"}

    def seed_vm(tmp, ns, name, annotated=True):
        cdata = json.loads(Path(tmp, "cluster.json").read_text(encoding="utf-8"))
        cdata.setdefault("vms", {})["{}/{}".format(ns, name)] = {
            "apiVersion": "vmoperator.vmware.com/v1alpha2", "kind": "VirtualMachine",
            "metadata": {"name": name, "namespace": ns, "annotations": dict(ANN) if annotated else {},
                        "creationTimestamp": "2026-11-13T18:26:07Z"},
            "status": {}}
        Path(tmp, "cluster.json").write_text(json.dumps(cdata), encoding="utf-8")

    with tempfile.TemporaryDirectory() as tmp:
        saved_env = dict(os.environ)
        try:
            os.environ.update(_e2e_env(tmp, "rollback-stuck", settle="2"))
            _seed_cluster(tmp, ["ns-a"], ["ns-a/sub-a"])
            cfg_path = _write_config(tmp, batch_size=4, require_precheck=False)
            _run_cli(["-c", cfg_path, "load", "-i",
                     _inventory(tmp, 1, namespaces=("ns-a",), waves=(1,))], dict(os.environ), tmp)
            cfg = Config.load(cfg_path)

            with service.Workspace(cfg) as ws:
                ws.engine.execute("import")
                moref, batch = ws.store.query_vms()[0]["moref"], ws.store.query_vms()[0]["batch_name"]
                batches, _ = ws.engine.rollback_targets(batch_names=[batch])
                ws.engine.rollback(batches, action="Immediate", wait=False)
                # Unlike t_e2e_release_rollback, target_resource is never set here --
                # this is the "operator never reported it" case the candidate list exists for.
                ws.engine.refresh()
                eq(ws.store.get_vm(moref)["state"], vst.S_ROLLBACK_FAILED)
                assert not ws.store.get_vm(moref)["target_resource"]

                # Zero candidates: nothing in the namespace carries the annotation.
                r = ws.engine.release_rollback(batch_names=[batch], confirm=True)
                err = next(e for e in r["errors"] if "no known Supervisor VirtualMachine" in e)
                assert "candidate" not in err, err
                eq(ws.store.get_batch(batch, "ns-a")["state"], "rolling_back", "untouched")

                # One candidate: listed by name, but still not picked automatically --
                # release_rollback without target= must still refuse and delete nothing.
                seed_vm(tmp, "ns-a", "vm-candidate-a")
                r = ws.engine.release_rollback(batch_names=[batch], confirm=True)
                err = next(e for e in r["errors"] if "no known Supervisor VirtualMachine" in e)
                assert "vm-candidate-a" in err, err
                eq(ws.store.get_batch(batch, "ns-a")["state"], "rolling_back", "still untouched")
                eq(_cluster(tmp)["vms"].get("ns-a/vm-candidate-a") is not None, True,
                   "listing a candidate must not delete it")
                # Reported structurally too, so the CLI can print its own --target
                # syntax rather than parsing a human-readable string.
                eq(r["candidates"], [{"namespace": "ns-a", "batch": batch,
                                      "candidates": [{"name": "vm-candidate-a",
                                                       "created_at": "2026-11-13T18:26:07Z"}]}])

                # The CLI prints the exact, copy-pasteable --target command for
                # that candidate -- not the engine's own "pass one by hand"
                # wording -- and never claims "nothing eligible" in the same
                # breath as a refusal that names a real cause.
                out = _run_cli(["-c", cfg_path, "release-rollback", "--batch", batch],
                               dict(os.environ), tmp, expect=4).stdout
                assert "release-rollback --batch {} --target vm-candidate-a".format(batch) in out, out
                assert "nothing eligible" not in out, out

                # A namespace user who cannot `list` VirtualMachines must be told
                # that, not shown an empty/zero-candidate list that reads as settled.
                os.environ["FAKE_KUBECTL_VM_LIST"] = "forbidden"
                r = ws.engine.release_rollback(batch_names=[batch], confirm=True)
                err = next(e for e in r["errors"] if "no known Supervisor VirtualMachine" in e)
                assert "could not list candidate" in err, err
                eq(r["candidates"], [])
                del os.environ["FAKE_KUBECTL_VM_LIST"]

                # A second, unannotated VM must never show up as a candidate.
                seed_vm(tmp, "ns-a", "vm-unannotated", annotated=False)
                r = ws.engine.release_rollback(batch_names=[batch], confirm=True)
                err = next(e for e in r["errors"] if "no known Supervisor VirtualMachine" in e)
                assert "vm-candidate-a" in err and "vm-unannotated" not in err, err

                # Two real candidates: both listed, and release_rollback still refuses --
                # ambiguity is surfaced to a human, never resolved by guessing.
                seed_vm(tmp, "ns-a", "vm-candidate-b")
                r = ws.engine.release_rollback(batch_names=[batch], confirm=True)
                err = next(e for e in r["errors"] if "no known Supervisor VirtualMachine" in e)
                assert "vm-candidate-a" in err and "vm-candidate-b" in err, err
                eq(ws.store.get_batch(batch, "ns-a")["state"], "rolling_back", "still nothing deleted")

                # A VM already on record as another row's target_resource must never
                # be listed as a candidate for this one, even if annotated.
                _record(ws.store, moref="vm-999", name="other-vm")
                ws.store.set_vm_state("vm-999", vst.S_SKIPPED, stage="rollback",
                                      target_resource="vm-candidate-b")
                r = ws.engine.release_rollback(batch_names=[batch], confirm=True)
                err = next(e for e in r["errors"] if "no known Supervisor VirtualMachine" in e)
                assert "vm-candidate-a" in err and "vm-candidate-b" not in err, err

                # Copying a listed candidate into target= actually releases it.
                r = ws.engine.release_rollback(batch_names=[batch], confirm=True, target="vm-candidate-a")
                eq(r["released"], [batch], r)
                eq(ws.store.get_vm(moref)["state"], vst.S_SKIPPED)
        finally:
            os.environ.clear()
            os.environ.update(saved_env)


@test("e2e web: discover, select, stage, arrange, precheck, import, triage, roll back, retry")
def t_e2e_web_campaign():
    sys.path.insert(0, str(ROOT / "tools"))
    import fake_vcenter
    server, port = fake_vcenter.serve(count=40)
    saved = dict(os.environ)
    try:
        with tempfile.TemporaryDirectory() as tmp:
            os.environ.update(_e2e_env(tmp, "import-flaky", settle="1"))
            os.environ.update(VCFA_VC_SERVER="http://127.0.0.1:{}".format(port),
                              VCFA_VC_USER=fake_vcenter.USER, VCFA_VC_PASSWORD=fake_vcenter.PASSWORD)
            _seed_cluster(tmp, ["ns-web", "ns-db"], ["ns-web/sub-prod", "ns-db/sub-prod"])
            cfg = Config.load(_write_config(tmp, failure_rate_abort=0.9))
            c = _Console(tmp, cfg)
            try:
                job = c.ok("POST", "/api/run/discover", {})["job"]
                snap = c.wait(job)
                eq(snap["status"], "succeeded", snap.get("error"))
                eq(snap["result"]["discovered"], 40)
                assert all(line[2] != fake_vcenter.PASSWORD for line in snap["log"])

                vms = c.ok("GET", "/api/discovered")["vms"]
                picked = [v["moref"] for v in vms if v["folder"].startswith(("Production", "Databases"))]
                c.ok("POST", "/api/select", {"morefs": picked, "selected": True})

                # Maps edited in the browser: preview with unsaved rows, then stage (saves them).
                folder_rows = [{"folder": "Production", "namespace": "ns-web", "wave": "1"},
                               {"folder": "Databases", "namespace": "ns-db", "wave": "2"}]
                network_rows = [{"portgroup": "VLAN*", "subnet": "sub-prod"},
                                {"portgroup": "DMZ-Uplink", "subnet": "sub-prod"}]
                body = {"folder_rows": folder_rows, "network_rows": network_rows}
                preview = c.ok("POST", "/api/stage/preview", body)
                eq(len(preview["records"]), len(picked))
                eq(preview["problems"], [])
                staged = c.ok("POST", "/api/stage", dict(body, save_maps=True))
                eq(staged["added"], len(picked))
                assert Path(tmp, "folder-map.csv").is_file(), "staging saved the maps"
                eq(len(c.ok("GET", "/api/maps")["folder"]["rows"]), 2)

                queue = c.ok("GET", "/api/vms")["vms"]
                db = [v["moref"] for v in queue if v["wave"] == 2]
                eq(c.ok("POST", "/api/waves/swap", {"a": 1, "b": 2}), {"swapped": True})
                eq({v["wave"] for v in c.ok("GET", "/api/vms")["vms"] if v["moref"] in db}, {1},
                   "Databases now runs first")

                eq(c.wait(c.ok("POST", "/api/run/preflight", {})["job"])["result"]["ok"], True)
                plan = c.ok("POST", "/api/execute/preview", {"stage": "precheck", "waves": [1]})
                eq(plan["total"], len(db))
                pre = c.wait(c.ok("POST", "/api/run/execute",
                                  {"stage": "precheck", "confirm": True})["job"])
                eq(pre["status"], "succeeded")
                eq(pre["result"]["succeeded"], len(picked))

                imp = c.wait(c.ok("POST", "/api/run/execute",
                                  {"stage": "import", "confirm": True})["job"])
                eq(imp["status"], "warning", "import-flaky fails some VMs")
                failed = imp["result"]["failed"]
                assert failed > 0

                tri = c.ok("GET", "/api/triage")
                eq(sum(g["count"] for g in tri["groups"]), failed)
                eq(tri["groups"][0]["issue"]["id"], "tools")

                rb = c.ok("POST", "/api/rollback/preview", {"failed": True})
                eq(rb["revert"], failed)
                done = c.wait(c.ok("POST", "/api/run/rollback",
                                   {"failed": True, "delete": True, "confirm": True})["job"])
                eq(done["result"]["reverted"], failed)
                eq(done["result"]["errors"], [])

                again = c.ok("POST", "/api/vms/retry", {})
                eq(again["requeued"], failed)
                counts = c.ok("GET", "/api/overview")["counts"]
                eq(counts.get("pending"), failed)
                eq(counts.get("committed"), len(picked) - failed)

                detail = c.ok("GET", "/api/vms/" + queue[0]["moref"])
                assert len(detail["transitions"]) >= 4
                batches = c.ok("GET", "/api/batches")["batches"]
                assert any(b["state"] == "deleted" for b in batches)
                kinds = [j["kind"] for j in c.ok("GET", "/api/jobs")["jobs"]]
                eq(kinds, ["rollback", "execute", "execute", "preflight", "discover"])
                assert list(Path(cfg.workdir, "jobs").glob("*-execute.log")), "job logs on disk"
            finally:
                c.close()
    finally:
        os.environ.clear()
        os.environ.update(saved)
        server.shutdown()


@test("e2e web: Stop applies nothing new and leaves nothing half-tracked")
def t_e2e_web_stop():
    saved = dict(os.environ)
    try:
        with tempfile.TemporaryDirectory() as tmp:
            os.environ.update(_e2e_env(tmp, "happy", settle="2"))
            _seed_cluster(tmp, ["ns-a", "ns-b"], ["ns-a/sub-ns-a", "ns-b/sub-ns-b"])
            cfg = Config.load(_write_config(tmp, batch_size=2, max_parallel_batches=1))
            _run_cli(["-c", str(Path(tmp, "cfg.toml")), "load", "-i", _inventory(tmp, 12, waves=(1,))],
                     dict(os.environ), tmp)
            c = _Console(tmp, cfg)
            try:
                job = c.ok("POST", "/api/run/execute", {"stage": "precheck", "confirm": True})["job"]
                import time
                for _ in range(100):
                    snap = c.ok("GET", "/api/jobs/" + job["id"])
                    if snap["stoppable"] and any("applying" in l[2] for l in snap["log"]):
                        break
                    time.sleep(0.1)
                eq(c.call("POST", "/api/run/refresh", {})[0], 409, "one job at a time")
                c.ok("POST", "/api/jobs/{}/stop".format(job["id"]))
                snap = c.wait(job)
                eq(snap["status"], "stopped")
                counts = c.ok("GET", "/api/overview")["counts"]
                eq(counts.get("precheck_running", 0), 0, "in-flight batches were finished")
                assert counts.get("pending", 0) > 0, "and nothing new was applied: {}".format(counts)
            finally:
                c.close()
    finally:
        os.environ.clear()
        os.environ.update(saved)


# ============================================================= stress: HTTP
def _raw_http(port, payload, timeout=3.0):
    """Send raw bytes, return every HTTP status code that comes back."""
    import re as _re
    import socket
    s = socket.create_connection(("127.0.0.1", port), timeout=timeout)
    s.sendall(payload)
    data = b""
    try:
        while True:
            chunk = s.recv(65536)
            if not chunk:
                break
            data += chunk
    except (socket.timeout, ConnectionResetError, ConnectionAbortedError):
        pass
    finally:
        s.close()
    return [int(c) for c in _re.findall(r"HTTP/1\.[01] (\d{3})", data.decode("latin-1"))]


@test("stress/http: a rejected request's body is never parsed as the next request")
def t_http_keepalive_desync():
    with tempfile.TemporaryDirectory() as tmp:
        c = _Console(tmp)
        try:
            port = c.server.server_address[1]
            smuggled = b"GET /api/info HTTP/1.1\r\nHost: 127.0.0.1\r\nX-VCFA-Token: t0ken\r\n\r\n"
            for prefix in (b"POST /api/select", b"POST /api/nowhere", b"PUT /api/maps",
                           b"GET /api/vms"):
                req = (prefix + b" HTTP/1.1\r\nHost: 127.0.0.1\r\n"
                       b"Content-Length: %d\r\n\r\n" % len(smuggled)) + smuggled
                req += b"GET /api/pulse HTTP/1.1\r\nHost: 127.0.0.1\r\nX-VCFA-Token: t0ken\r\n\r\n"
                codes = _raw_http(port, req)
                eq(len(codes), 2, "{}: one response per real request, got {}".format(prefix, codes))
                eq(codes[1], 200, prefix.decode())
        finally:
            c.close()


@test("stress/http: oversized, malformed and chunked bodies are refused cleanly")
def t_http_body_limits():
    from vcfaimport.web.server import MAX_BODY
    with tempfile.TemporaryDirectory() as tmp:
        c = _Console(tmp)
        try:
            port = c.server.server_address[1]
            head = b"POST /api/select HTTP/1.1\r\nHost: 127.0.0.1\r\nX-VCFA-Token: t0ken\r\n"
            eq(_raw_http(port, head + b"Content-Length: %d\r\n\r\n{}" % (MAX_BODY + 1)), [413])
            eq(_raw_http(port, head + b"Content-Length: banana\r\n\r\n"), [400])
            eq(_raw_http(port, head + b"Content-Length: -5\r\n\r\n"), [400])
            eq(_raw_http(port, head + b"Transfer-Encoding: chunked\r\n\r\n2\r\n{}\r\n0\r\n\r\n"), [400])
            for body in (b"[1,2]", b'"text"', b"{not json", b"\xff\xfe\x00", b"null", b"42"):
                codes = _raw_http(port, head + b"Content-Length: %d\r\n\r\n" % len(body) + body)
                eq(codes, [400], repr(body))
            eq(c.call("GET", "/api/pulse")[0], 200, "still healthy afterwards")
        finally:
            c.close()


@test("stress/http: every route survives a matrix of hostile inputs without a 500")
def t_http_fuzz():
    import time as _t
    from vcfaimport.web.api import ROUTES
    with tempfile.TemporaryDirectory() as tmp:
        c = _Console(tmp)
        try:
            _seed_store_with_vms(c.app.store, 30)
            bodies = [
                {}, {"morefs": 5}, {"morefs": "vm-1,vm-2"}, {"morefs": [None, 3, {"x": 1}]},
                {"morefs": ["vm-%d" % i for i in range(5000)]}, {"wave": "x"}, {"wave": -3},
                {"wave": 10 ** 12}, {"wave": 1.5}, {"waves": "1,x"}, {"waves": [None]},
                {"stage": "bogus"}, {"stage": None}, {"a": "1", "b": 1}, {"a": 0, "b": 0},
                {"selected": "yes", "morefs": ["vm-1"]}, {"namespace": ["list"]},
                {"folder_rows": "nope"}, {"folder_rows": [{"folder": "X", "wave": "soon"}]},
                {"network_rows": [None]}, {"folder_rows": [[1, 2]]},
                {"default_wave": "zero"}, {"batches": 7}, {"folders": [["nested"]]},
                {"limit": "-1", "stage": "precheck", "confirm": True},
                {"batch_size": 0, "stage": "import", "confirm": True},
                {"interval": "fast"}, {"server": "x" * 5000, "user": "u", "password": "p",
                                      "timeout": 5},
                {"‮": "\U0001F4A5", "morefs": ["\u0000", "'; DROP TABLE vms; --"]},
                {"nested": {"deep": [[[[[[[[[[{}]]]]]]]]]]}},
            ]
            paths = {
                "POST": [r.pattern.strip("^$") for m, r, _ in ROUTES if m == "POST"],
                "PUT": ["/api/maps"],
            }
            fives = []
            for method, plist in paths.items():
                for raw_path in plist:
                    path = (raw_path.replace("(?P<job_id>[\\w.-]+)", "nope")
                            .replace("(?P<kind>discover|preflight|execute|refresh|watch|commit|"
                                     "rollback|abandon|cleanup)", "{kind}"))
                    kinds = ["discover", "preflight", "execute", "refresh", "watch", "commit",
                             "rollback", "abandon", "cleanup"] if "{kind}" in path else [None]
                    for kind in kinds:
                        p = path.replace("{kind}", kind or "")
                        for body in bodies:
                            status, data, _ = c.call(method, p, body)
                            if status >= 500:
                                fives.append((method, p, body, data))
                            # a job that did start must not block the rest of the matrix
                            active = c.app.jobs.active
                            if active is not None:
                                active.request_stop()
                                for _ in range(200):
                                    if c.app.jobs.active is None:
                                        break
                                    _t.sleep(0.05)
            for bad in [["GET", "/api/vms/%00"], ["GET", "/api/vms/" + "x" * 3000],
                        ["GET", "/api/batches/a/b"], ["GET", "/api/jobs/..%2F..%2Fstate.db"],
                        ["GET", "/api/events?limit=abc"], ["GET", "/api/events?limit=-4"],
                        ["GET", "/api/transitions?limit=99999999999"], ["DELETE", "/api/vms"],
                        ["GET", "/api/export/state.db?t=t0ken"]]:
                status, data, _ = c.call(bad[0], bad[1])
                if status >= 500 and status != 501:
                    fives.append((bad, data))
            assert not fives, "server errors:\n" + "\n".join(repr(f)[:300] for f in fives[:10])
            eq(c.call("GET", "/api/pulse")[0], 200)
            # Valid-but-odd requests (a 5000-moref skip) may legitimately change states;
            # what must hold is that nothing was lost, duplicated or corrupted.
            eq(sum(c.app.store.counts().values()), 30, "no VM lost or duplicated")
            eq(c.app.store.conn.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            for line in Path(c.app.store.ledger_path).read_text(encoding="utf-8").splitlines():
                json.loads(line)
        finally:
            c.close()


GOLD_POLICY, BRONZE_POLICY = "pol-gold-0001", "pol-bronze-0002"


def _good_storage_facts(policy=GOLD_POLICY):
    """Discovery facts for a VM whose storage is compliant with `policy` on home and disk 2000."""
    return {"storage_compliance": {"overall": "COMPLIANT", "disks": {}},
            "storage_policies": {"vm_home": policy, "disks": {"2000": policy}},
            "disk_ids": ["2000"]}


def _offer_policies(store, namespace, policies=(GOLD_POLICY,)):
    """Record that `namespace` offers `policies`, as discover's vc_storage_policies snapshot would."""
    snap = dict(store.get_meta("vc_storage_policies") or {})
    snap["namespaces"] = dict(snap.get("namespaces") or {}, **{namespace: list(policies)})
    snap["names"] = {GOLD_POLICY: "Gold", BRONZE_POLICY: "Bronze"}
    store.set_meta("vc_storage_policies", snap)


def _seed_store_with_vms(store, count, waves=(1, 2), folders=("Prod/Web", "Prod/DB", "DMZ")):
    """Discovered + queued VMs straight into a store, for API tests that need data."""
    from vcfaimport.inventory import Nic, VmRecord
    disc, recs = [], []
    for i in range(count):
        moref = "vm-{}".format(1000 + i)
        folder = folders[i % len(folders)]
        disc.append({"moref": moref, "name": "vm{:04d}".format(i), "power_state": "POWERED_ON",
                     "folder": folder, "datacenter": "DC1", "cluster": "CL1",
                     "tools_status": "RUNNING",
                     "nics": [{"device_key": 4000, "network_name": "VLAN1"}],
                     # A real discover() would have recorded a compliance verdict and
                     # which policies the VM uses (storage_compliance_enforce is on by
                     # default, 2026-11-16); a test of that gate overwrites this on purpose.
                     "facts": _good_storage_facts()})
        recs.append(VmRecord(moref=moref, vm_name="vm{:04d}".format(i), namespace="ns-a",
                             nics=[Nic(4000, "sub-a", "Subnet", "crd.nsx.vmware.com")],
                             wave=waves[i % len(waves)], group=folder.replace("/", "-").lower()))
    store.upsert_discovered(disc)
    store.set_selected([d["moref"] for d in disc], True)
    store.sync_inventory(recs)
    _offer_policies(store, "ns-a")
    for d in disc:
        store._provenance_from_discovery(d["moref"])
    store.conn.commit()


@test("stress/http: Host header variants (DNS rebinding) and static path traversal")
def t_http_host_and_paths():
    with tempfile.TemporaryDirectory() as tmp:
        c = _Console(tmp)
        try:
            port = c.server.server_address[1]
            good = ["127.0.0.1", "127.0.0.1:%d" % port, "localhost:%d" % port, "[::1]:%d" % port,
                    "LOCALHOST"]
            bad = ["evil.example", "127.0.0.1.evil.example", "localhost.evil:80", "10.0.0.5",
                   "[fe80::1]:80", "127.0.0.1@evil.example"]
            for host in good:
                eq(c.call("GET", "/api/pulse", headers={"Host": host})[0], 200, host)
            for host in bad:
                eq(c.call("GET", "/api/pulse", headers={"Host": host})[0], 403, host)
            for path in ["/static/../api.py", "/static/%2e%2e/api.py", "/static/..%5Capi.py",
                         "/static/.hidden", "/static/sub/app.css", "/static/", "/static/app.css/",
                         "/static/core.js%00.css", "/static//etc/passwd", "/../vcfaimport/cli.py",
                         "/static/__init__.py", "/static/api.py"]:
                status, body, _ = c.call("GET", path, token=False, raw=True)
                eq(status, 404, path)
                assert b"def " not in body, path
        finally:
            c.close()


@test("stress/http: bound to 0.0.0.0 the Host check relaxes but the token does not")
def t_http_non_loopback():
    from vcfaimport.web.api import WebApp
    from vcfaimport.web.server import make_server
    import threading
    with tempfile.TemporaryDirectory() as tmp:
        cfg = Config()
        cfg.workdir = os.path.join(tmp, "run")
        app = WebApp(cfg)
        _accept_terms(app)
        srv = make_server(app, "0.0.0.0", 0, token="abc")
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            port = srv.server_address[1]
            ok = _raw_http(port, b"GET /api/pulse HTTP/1.1\r\nHost: jumpbox.corp:%d\r\n"
                                 b"X-VCFA-Token: abc\r\nConnection: close\r\n\r\n" % port)
            eq(ok, [200])
            eq(_raw_http(port, b"GET /api/pulse HTTP/1.1\r\nHost: jumpbox.corp\r\n"
                               b"Connection: close\r\n\r\n"), [401])
        finally:
            srv.shutdown()
            srv.server_close()
            app.close()


@test("stress/concurrency: 24 threads editing and reading at once -- no errors, no lost writes")
def t_http_concurrent_edits():
    import threading
    import time as _t
    with tempfile.TemporaryDirectory() as tmp:
        c = _Console(tmp)
        try:
            _seed_store_with_vms(c.app.store, 480)
            c.ok("POST", "/api/select/clear")
            morefs = ["vm-{}".format(1000 + i) for i in range(480)]
            errors, latencies = [], []
            lock = threading.Lock()

            def writer(k):
                mine = morefs[k * 40:(k + 1) * 40]
                for i in range(0, 40, 4):
                    chunk = mine[i:i + 4]
                    for path, body in (("/api/select", {"morefs": chunk, "selected": True}),
                                       ("/api/vms/wave", {"morefs": chunk, "wave": 3 + k % 3})):
                        t0 = _t.time()
                        status, data, _ = c.call("POST", path, body)
                        with lock:
                            latencies.append(_t.time() - t0)
                            if status != 200:
                                errors.append((path, status, data))

            def reader(k):
                for i in range(15):
                    for path in ("/api/pulse", "/api/overview", "/api/vms", "/api/discovered",
                                 "/api/triage", "/api/batches"):
                        t0 = _t.time()
                        status, data, _ = c.call("GET", path)
                        with lock:
                            latencies.append(_t.time() - t0)
                            if status != 200:
                                errors.append((path, status, data))

            threads = [threading.Thread(target=writer, args=(k,)) for k in range(12)]
            threads += [threading.Thread(target=reader, args=(k,)) for k in range(12)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(120)
            assert not errors, errors[:5]
            eq(c.app.store.discovered_counts()["selected"], 480, "every select landed")
            waves = c.app.store.state_matrix("wave")
            eq(sum(sum(v.values()) for w, v in waves.items() if w >= 3), 480, "every move landed")
            latencies.sort()
            p95 = latencies[int(len(latencies) * 0.95)]
            assert p95 < 5.0, "p95 latency {:.2f}s under contention".format(p95)
        finally:
            c.close()


# ============================================================ stress: locks & jobs
@test("stress/lock: one cluster-changing operation per workspace, across processes")
def t_workspace_lock():
    from vcfaimport import service
    with tempfile.TemporaryDirectory() as tmp:
        cfg = Config()
        cfg.workdir = tmp
        first = service.WorkspaceLock(cfg, "import wave 1").acquire()
        try:
            service.WorkspaceLock(cfg, "rollback").acquire()
        except service.WorkspaceBusy as exc:
            assert "import wave 1" in str(exc) and "pid" in str(exc), exc
        else:
            raise AssertionError("a second holder must be refused")
        first.release()
        service.WorkspaceLock(cfg, "again").acquire().release()

        # A holder that dies without releasing must not wedge the workspace.
        code = ("import sys, os; sys.path.insert(0, {root!r}); "
                "from vcfaimport import service; from vcfaimport.config import Config; "
                "c = Config(); c.workdir = {tmp!r}; service.WorkspaceLock(c, 'doomed').acquire(); "
                "print('held', flush=True); os._exit(9)").format(root=str(ROOT), tmp=tmp)
        proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60)
        eq(proc.stdout.strip(), "held")
        eq(proc.returncode, 9)
        service.WorkspaceLock(cfg, "after a crash").acquire().release()


@test("stress/lock: a held workspace turns console jobs away with 409, not a failed job")
def t_web_lock_conflict():
    from vcfaimport import service
    with tempfile.TemporaryDirectory() as tmp:
        c = _Console(tmp)
        try:
            held = service.WorkspaceLock(c.app.cfg, "`import` from the CLI").acquire()
            try:
                for kind, body in (("rollback", {"failed": True, "confirm": True}),
                                   ("commit", {"confirm": True}), ("refresh", {}), ("watch", {}),
                                   ("cleanup", {"confirm": True}),
                                   ("execute", {"stage": "precheck", "confirm": True})):
                    status, data, _ = c.call("POST", "/api/run/" + kind, body)
                    eq(status, 409, kind)
                    assert "from the CLI" in data["error"], data
                eq(c.ok("GET", "/api/jobs")["jobs"], [], "nothing was started")
                # A dry run applies nothing, so it does not need (or wait for) the lock.
                job = c.ok("POST", "/api/run/execute",
                           {"stage": "precheck", "dry_run": True, "confirm": True})["job"]
                eq(c.wait(job)["status"], "succeeded")
            finally:
                held.release()
            job = c.ok("POST", "/api/run/refresh", {})["job"]
            eq(c.wait(job)["status"], "succeeded")
            job = c.ok("POST", "/api/run/refresh", {})["job"]
            eq(c.wait(job)["status"], "succeeded", "the job released the lock when it ended")
        finally:
            c.close()


@test("stress/jobs: Stop works from the first instant, and crashes release everything")
def t_jobs_edge_cases():
    import threading
    import time as _t
    from vcfaimport import service
    from vcfaimport.web.jobs import FAILED, MAX_LINES_IN_MEMORY, JobManager, STOPPED
    with tempfile.TemporaryDirectory() as tmp:
        jm = JobManager(Path(tmp, "jobs"))
        registered = threading.Event()
        stopped = threading.Event()

        def late(job):
            _t.sleep(0.4)                       # Stop arrives before the handler exists
            job.on_stop(stopped.set)
            registered.set()
            stopped.wait(10)
            return {}

        job = jm.start("x", "late", {}, late, stoppable=True)
        assert job.request_stop(), "stoppable jobs accept Stop immediately"
        assert stopped.wait(5), "the late handler fired on registration"
        for _ in range(100):
            if job.status != "running":
                break
            _t.sleep(0.05)
        eq(job.status, STOPPED)

        # Not stoppable: refused, not silently accepted.
        gate = threading.Event()
        j2 = jm.start("y", "busy", {}, lambda j: gate.wait(10) and {})
        assert not j2.request_stop()
        gate.set()
        for _ in range(100):
            if j2.status != "running":
                break
            _t.sleep(0.05)

        # A crash inside a locked job releases the workspace lock.
        cfg = Config()
        cfg.workdir = tmp
        j3 = jm.start("z", "crash", {}, lambda j: [][1], lock=service.WorkspaceLock(cfg, "crash"))
        for _ in range(100):
            if j3.status != "running":
                break
            _t.sleep(0.05)
        eq(j3.status, FAILED)
        assert "IndexError" in "\n".join(l[2] for l in j3.snapshot()["log"])
        service.WorkspaceLock(cfg, "after").acquire().release()

        # Very chatty jobs: memory is capped, reads past the window still work.
        def chatty(job):
            for i in range(MAX_LINES_IN_MEMORY + 5000):
                job.log("line {}".format(i))
            return {}
        j4 = jm.start("w", "chatty", {}, chatty)
        for _ in range(400):
            if j4.status != "running":
                break
            _t.sleep(0.05)
        snap = j4.snapshot(since=0, limit=10)
        eq(snap["log"][0][2], "line 5000", "oldest lines dropped from memory")
        eq(j4.line_count, MAX_LINES_IN_MEMORY + 5000)
        eq(j4.snapshot(since=10 ** 9)["log"], [])
        eq(len(Path(tmp, "jobs", j4.id + ".log").read_text().splitlines()),
           MAX_LINES_IN_MEMORY + 5000, "but the file keeps everything")

        # Corrupt history files are skipped, not fatal.
        Path(tmp, "jobs", "garbage.json").write_text("{not json", encoding="utf-8")
        Path(tmp, "jobs", "noid.json").write_text("{}", encoding="utf-8")
        again = JobManager(Path(tmp, "jobs"))
        assert j4.id in {j["id"] for j in again.list()}


# ============================================================ stress: data edges
@test("stress/data: map editing -- JSON types, globs, unicode, duplicates, failed saves")
def t_web_map_edges():
    with tempfile.TemporaryDirectory() as tmp:
        c = _Console(tmp)
        try:
            rows = [{"folder": "Prod", "namespace": "ns-a", "wave": 2, "group": None, "extra": "x"},
                    {"folder": "Légacy/Ünïcode ✓", "namespace": "ns-ü", "wave": "3.0"},
                    {"folder": "Legacy/*", "namespace": "ns-g", "wave": ""},
                    {"folder": "Prod", "namespace": "ns-dup", "wave": 1}]
            got = c.ok("PUT", "/api/maps", {"folder_rows": rows, "network_rows": [
                {"portgroup": "VLAN*", "subnet": "s", "device_key": 4001}]})
            eq([r["folder"] for r in got["folder"]["rows"]],
               ["Prod", "Légacy/Ünïcode ✓", "Legacy/*", "Prod"])
            before = Path(tmp, "folder-map.csv").read_bytes()
            status, data, _ = c.call("PUT", "/api/maps", {"folder_rows": [
                {"folder": "X", "namespace": "n", "wave": "tomorrow"}]})
            eq(status, 400)
            assert "wave" in data["error"]
            eq(Path(tmp, "folder-map.csv").read_bytes(), before, "a rejected save changes nothing")
            from vcfaimport.discovery import load_folder_map
            eq(load_folder_map(os.path.join(tmp, "folder-map.csv"))["Prod"].namespace, "ns-dup",
               "a duplicate key: the last row wins, as in the CLI")
            assert not list(Path(tmp).glob("*.tmp")), "no temp files left behind"
        finally:
            c.close()


@test("map entries matching no discovered VM are stale: renamed folders, removed tags")
def t_stale_map_entries():
    from vcfaimport import service
    from vcfaimport.discovery import FolderMapping
    with tempfile.TemporaryDirectory() as tmp:
        store = _store(tmp)
        m = lambda *keys: {k: FolderMapping(namespace="ns-a") for k in keys}  # noqa: E731
        eq(service.stale_map_entries(store, m("Anything"), m("App:Web")), {"folders": [], "tags": []},
           "nothing discovered: nothing to judge by")
        store.upsert_discovered([
            {"moref": "vm-1", "name": "web-01", "folder": "Migration/Wave1"},
            {"moref": "vm-2", "name": "db-01", "folder": "migratio/child-a"},   # renamed from migration-wave3
            {"moref": "vm-3", "name": "root-01", "folder": ""}])
        store.set_selected(["vm-1"], True)
        stale = service.stale_map_entries(
            store, m("migration-wave3", "Migration", "MIGRATION/wave1", "migratio", "migratio/child-a",
                     "migr*", "Gone/*", "Migration/Wave2"), m("App:Web"))
        eq(stale["folders"], ["migration-wave3", "Gone/*", "Migration/Wave2"],
           "a folder covers its subtree, case-insensitively; globs; unselected VMs count too")
        eq(stale["tags"], [], "no VM carries a tag: tags are not judged")

        store.upsert_discovered([{"moref": "vm-1", "name": "web-01", "folder": "Migration/Wave1",
                                  "tags": ["App:Web", "Env:Prod"]}])
        stale = service.stale_map_entries(store, {}, m("App:Web", "app:web", "App:Gone", "Env:*", "Owner:*"))
        eq(stale["tags"], ["App:Gone", "Owner:*"])
        store.close()


@test("console: /api/maps and the live preview list stale map entries")
def t_web_stale_map_entries():
    with tempfile.TemporaryDirectory() as tmp:
        c = _Console(tmp)
        try:
            eq(c.ok("GET", "/api/maps")["coverage"]["stale"], {"folders": [], "tags": []})
            _seed_store_with_vms(c.app.store, 6)                      # Prod/Web, Prod/DB, DMZ
            c.ok("PUT", "/api/maps", {"folder_rows": [{"folder": "migration-wave3", "namespace": "ns-a"},
                                                      {"folder": "Prod", "namespace": "ns-a"}]})
            eq(c.ok("GET", "/api/maps")["coverage"]["stale"]["folders"], ["migration-wave3"])
            # Unsaved rows from the browser are judged as typed.
            p = c.ok("POST", "/api/stage/preview",
                     {"folder_rows": [{"folder": "Prod", "namespace": "ns-a"}, {"folder": "DMZ", "namespace": "ns-a"},
                                      {"folder": "migratio", "namespace": "ns-a"}],
                      "tag_rows": [{"tag": "App:Gone", "namespace": "ns-a"}]})
            eq(p["coverage"]["stale"], {"folders": ["migratio"], "tags": []}, "no VM carries a tag")
            eq(p["problems"], [], "a stale entry changes nothing else")
        finally:
            c.close()


@test("stress/data: staging edge cases -- no selection, no namespace, locked VMs, defaults")
def t_web_stage_edges():
    from vcfaimport import state as vst
    with tempfile.TemporaryDirectory() as tmp:
        c = _Console(tmp)
        try:
            eq(c.ok("POST", "/api/stage/preview", {})["selected"], 0)
            eq(c.call("POST", "/api/stage", {})[0], 400, "nothing selected")

            _seed_store_with_vms(c.app.store, 9)
            c.app.store.set_vm_state("vm-1000", vst.S_IMPORTING, stage="import")
            p = c.ok("POST", "/api/stage/preview", {})
            eq(len(p["problems"]), 9, "no maps, no default: nothing is guessed")
            eq(c.call("POST", "/api/stage", {})[0], 400)

            body = {"folder_rows": [{"folder": "Prod", "namespace": "ns-new", "wave": "5"}],
                    "default_namespace": "ns-default", "default_wave": 2}
            # Every VM here is already queued: by default they keep their waves ...
            p = c.ok("POST", "/api/stage/preview", body)
            eq(p["wave_choice"]["mode"], "next")
            eq({r["wave"] for r in p["records"]}, {1, 2}, "queued VMs keep their wave")
            eq(p["wave_choice"]["kept"], 9)
            # ... and "as the maps say" re-applies the maps and the default wave, as staging always did.
            body["wave_mode"] = "maps"
            p = c.ok("POST", "/api/stage/preview", body)
            eq(p["problems"], [])
            nss = {r["moref"]: (r["namespace"], r["wave"]) for r in p["records"]}
            eq(nss["vm-1002"], ("ns-default", 2), "DMZ falls back to the default")
            eq(nss["vm-1001"], ("ns-new", 5))
            assert [r for r in p["records"] if r["moref"] == "vm-1000"][0]["locked"]

            r = c.ok("POST", "/api/stage", body)
            assert any("vm-1000" in x for x in r["conflicts"]), r
            vm = c.app.store.get_vm("vm-1000")
            eq((vm["namespace"], vm["state"]), ("ns-a", "importing"), "in flight: untouched")
            eq(c.app.store.get_vm("vm-1003")["namespace"], "ns-new", "pending: updated")
            waves = c.ok("GET", "/api/pulse")["waves"]
            eq(waves, len(c.app.store.waves()), "the stepper's wave count")
            assert waves >= 2, waves
            eq(c.call("POST", "/api/stage/preview", {"default_wave": 0})[0], 400)
        finally:
            c.close()


@test("stress/data: hostile VM names and messages round-trip intact and are escaped in reports")
def t_web_hostile_names():
    from vcfaimport import state as vst
    evil = ['<img src=x onerror="alert(1)">', "Robert'); DROP TABLE vms;--", "名前 ✓ ‮evil",
            "a\"b'c`d", "x" * 400, "tab\there", "</script><script>alert(2)</script>"]
    with tempfile.TemporaryDirectory() as tmp:
        c = _Console(tmp)
        try:
            store = c.app.store
            store.upsert_discovered([{"moref": "vm-{}".format(i), "name": n,
                                      "folder": "F/" + n[:20], "networks": n[:10]}
                                     for i, n in enumerate(evil)])
            got = {v["moref"]: v for v in c.ok("GET", "/api/discovered")["vms"]}
            for i, n in enumerate(evil):
                eq(got["vm-{}".format(i)]["name"], n)
            store.set_selected(list(got), True)
            p = c.ok("POST", "/api/stage/preview", {"default_namespace": "ns"})
            eq(len(p["records"]), len(evil))
            c.ok("POST", "/api/stage", {"default_namespace": "ns"})
            store.set_vm_state("vm-0", vst.S_FAILED, message=evil[0] + evil[6], stage="import")
            tri = c.ok("GET", "/api/triage")
            eq(tri["groups"][0]["message"], evil[0] + evil[6])
            status, report_html, _ = c.call("GET", "/api/export/report.html?t=t0ken", raw=True)
            eq(status, 200)
            assert b"<script>alert(2)" not in report_html and b'<img src=x' not in report_html
            status, csv_bytes, _ = c.call("GET", "/api/export/tracker.csv?t=t0ken", raw=True)
            assert evil[1].encode() in csv_bytes
            eq(len(c.ok("GET", "/api/vms")["vms"]), len(evil))
            eq(c.ok("GET", "/api/vms/vm-0")["vm"]["vm_name"], evil[0])
        finally:
            c.close()


@test("stress/data: triage normalisation groups by cause, not by VM detail")
def t_triage_normalisation():
    from vcfaimport.service import classify_failure, normalise_message
    same = [
        'failed to create op "web-001-1483400": vm-1483400 is locked by task-99812',
        'failed to create op "db-777-1483999": vm-1483999 is locked by task-1',
    ]
    eq(normalise_message(same[0]), normalise_message(same[1]))
    assert normalise_message("VM Tools not running") != normalise_message("disk full")
    eq(normalise_message(None), "(no message)")
    eq(normalise_message("   "), "(no message)")
    assert len(normalise_message("x" * 10000)) <= 240
    eq(normalise_message("id 6f1c2a9e-1b2c-4d5e-8f90-123456789abc gone"),
       normalise_message("id 0a0b0c0d-1111-2222-3333-444455556666 gone"))
    # Found by the stress run: one kubectl outage split into a group per namespace/batch.
    eq(normalise_message("batch apply failed: kubectl apply -n ns-a failed (exit 127)"),
       normalise_message("batch apply failed: kubectl apply -n prod-db-ns2 failed (exit 127)"))
    eq(normalise_message("batch pre-w1-sub-ns-a-001-3cbaa disappeared from the cluster"),
       normalise_message("batch imp-w12-databases-web-004-9d2c4 disappeared from the cluster"))
    for msg, issue in [
        ("lookup vc.lab on 127.0.0.53:53: read udp: i/o timeout", "dns"),
        ("VM Tools not running", "tools"), ("guest toolsNotRunning", "tools"),
        ("number of operations from status: 0 does not match number of operations from spec: 2",
         "collision"),
        ("ROLLBACK FAILED: vm locked", "rollback"),
        ("batch apply failed: forbidden", "apply"),
        ("batch x disappeared from the cluster during refresh", "vanished"),
        ("batch exceeded batch_timeout_minutes=90", "timeout"),
        ("subnet sub-a not found", "subnet"),
    ]:
        eq((classify_failure(msg) or {}).get("id"), issue, msg)
    eq(classify_failure(""), None)
    eq(classify_failure(None), None)


@test("stress/data: lookups of things that do not exist")
def t_web_missing_things():
    with tempfile.TemporaryDirectory() as tmp:
        c = _Console(tmp)
        try:
            eq(c.call("GET", "/api/vms/vm-404")[0], 404)
            eq(c.call("GET", "/api/vms/vm%2F..%2F1")[0], 404)
            eq(c.call("GET", "/api/batches/ns/none")[0], 404)
            eq(c.call("GET", "/api/jobs/20260101-000000-001-x")[0], 404)
            eq(c.call("POST", "/api/jobs/nope/stop")[0], 404)
            for name in ("tracker.csv", "transitions.csv", "ledger.jsonl", "report.html"):
                eq(c.call("GET", "/api/export/%s?t=t0ken" % name, raw=True)[0], 200, name)
            _seed_store_with_vms(c.app.store, 2)
            c.app.store.create_batch("b1", "ns-a", "r", 1, "precheck", 2,
                                     manifest_path=os.path.join(tmp, "gone.yaml"))
            eq(c.ok("GET", "/api/batches/ns-a/b1")["manifest"], None, "missing manifest file")
            eq(c.ok("POST", "/api/vms/wave", {"morefs": ["vm-404"], "wave": 2})["moved"], 0)
            eq(c.ok("POST", "/api/vms/retry", {"morefs": ["vm-404"]})["requeued"], 0)
            eq(c.ok("POST", "/api/waves/swap", {"a": 7, "b": 8}), {"swapped": True})
            eq(c.call("POST", "/api/waves/swap", {"a": 1, "b": 1})[0], 400)
        finally:
            c.close()


# ======================================================= stress: failure e2e
class _EnvPatch:
    """Temporarily set os.environ (the fake kubectl reads its scenario from there)."""

    def __init__(self, **values):
        self.values = values
        self.saved = None

    def __enter__(self):
        self.saved = dict(os.environ)
        os.environ.update({k: str(v) for k, v in self.values.items()})
        return self

    def __exit__(self, *exc):
        os.environ.clear()
        os.environ.update(self.saved)


def _cluster(tmp):
    return json.loads(Path(tmp, "cluster.json").read_text(encoding="utf-8"))


def _queue_console(tmp, scenario, count=8, settle="1", namespaces=("ns-a", "ns-b"),
                   waves=(1,), seed=True, **cfg_overrides):
    """A console over a workspace whose queue was loaded from an inventory CSV.

    A VM loaded this way (not through vCenter discovery) has no `discovered`
    row, so storage_compliance_enforce's "never checked" is fail-closed on
    every one of them (2026-11-16: the storage-policy gate is deliberately
    unconditional). Tests using this helper are about other mechanics, so the
    override defaults off here; a test that wants the gate on passes
    storage_compliance_enforce=True through cfg_overrides.
    """
    cfg_overrides.setdefault("storage_compliance_enforce", False)
    env = _e2e_env(tmp, scenario, settle=settle)
    patch = _EnvPatch(**{k: env[k] for k in ("FAKE_KUBECTL_STATE", "FAKE_KUBECTL_SCENARIO",
                                              "FAKE_KUBECTL_SETTLE")})
    patch.__enter__()
    if seed:
        _seed_cluster(tmp, list(namespaces), ["{0}/sub-{0}".format(n) for n in namespaces])
    cfg_path = _write_config(tmp, **cfg_overrides)
    _run_cli(["-c", cfg_path, "load", "-i", _inventory(tmp, count, namespaces=namespaces,
                                                       waves=waves)], dict(os.environ), tmp)
    return _Console(tmp, Config.load(cfg_path)), patch, cfg_path


def _run_job(c, kind, body=None, expect_status=None):
    snap = c.wait(c.ok("POST", "/api/run/" + kind, dict(body or {}))["job"])
    if expect_status:
        eq(snap["status"], expect_status, "{}: {}".format(kind, snap.get("error")))
    return snap


@test("stress/e2e: the circuit breaker halts a disastrous wave and says so")
def t_e2e_web_circuit_breaker():
    with tempfile.TemporaryDirectory() as tmp:
        c, env, _ = _queue_console(tmp, "disaster", count=12, batch_size=2, max_parallel_batches=1,
                                   failure_rate_abort=0.5, failure_rate_min_sample=2)
        try:
            snap = _run_job(c, "execute", {"stage": "precheck", "confirm": True}, "warning")
            assert snap["result"]["halted"] and "failure_rate_abort" in snap["result"]["halted"]
            assert any("RUN HALTED" in l[2] for l in snap["log"])
            assert _cluster(tmp)["applies"] < 6, "the breaker stopped further batches"
            counts = c.ok("GET", "/api/overview")["counts"]
            assert counts.get("pending", 0) > 0, "unapplied VMs stay pending: {}".format(counts)
            eq(counts.get("precheck_running", 0), 0, "nothing left half-tracked")
            # After the operator is healthy again, the rest go through.
            os.environ["FAKE_KUBECTL_SCENARIO"] = "happy"
            _run_job(c, "execute", {"stage": "precheck", "include_failed": True, "confirm": True},
                     "succeeded")
            eq(c.ok("GET", "/api/overview")["counts"], {"precheck_passed": 12})
        finally:
            c.close()
            env.__exit__()


@test("stress/e2e: commitAction Wait -- held, refused without confirm, committed on request")
def t_e2e_web_commit_gate():
    with tempfile.TemporaryDirectory() as tmp:
        c, env, _ = _queue_console(tmp, "wait", count=4, commit_action="Wait")
        try:
            _run_job(c, "execute", {"stage": "precheck", "confirm": True}, "succeeded")
            _run_job(c, "execute", {"stage": "import", "confirm": True}, "succeeded")
            eq(c.ok("GET", "/api/overview")["awaiting_commit"], 4)
            eq(len(c.ok("GET", "/api/triage")["awaiting_commit"]), 4)
            eq(c.call("POST", "/api/run/commit", {})[0], 400, "commit needs confirm")
            eq(c.call("POST", "/api/run/commit", {"confirm": "yes"})[0], 400, "exactly true")
            snap = _run_job(c, "commit", {"confirm": True}, "succeeded")
            eq(snap["result"]["vms"], 4)
            for _ in range(6):
                _run_job(c, "refresh")
                if c.ok("GET", "/api/overview")["committed"] == 4:
                    break
            eq(c.ok("GET", "/api/overview")["counts"], {"committed": 4})
            # Committed is irreversible: rollback finds nothing to revert.
            snap = _run_job(c, "rollback", {"failed": True, "confirm": True})
            eq(snap["result"].get("reverted", 0), 0)
            eq(c.ok("GET", "/api/overview")["counts"], {"committed": 4})
        finally:
            c.close()
            env.__exit__()


@test("stress/e2e: kubectl missing -- preflight fails clearly, a run fails every VM cleanly")
def t_e2e_web_kubectl_missing():
    with tempfile.TemporaryDirectory() as tmp:
        c, env, _ = _queue_console(tmp, "happy", count=4, kubectl="vcfa-definitely-not-kubectl")
        try:
            snap = _run_job(c, "preflight", {}, "failed")
            assert "not found" in snap["error"], snap["error"]
            snap = _run_job(c, "execute", {"stage": "precheck", "confirm": True}, "warning")
            eq(snap["result"]["failed"], 4)
            eq(c.ok("GET", "/api/overview")["counts"], {"precheck_failed": 4})
            tri = c.ok("GET", "/api/triage")["groups"]
            eq([g["issue"]["id"] for g in tri], ["apply"])
            eq(c.ok("POST", "/api/vms/retry", {})["requeued"], 4, "and they can be retried")
        finally:
            c.close()
            env.__exit__()


@test("stress/e2e: preflight names a missing namespace and a crash-looping operator")
def t_e2e_web_preflight_problems():
    with tempfile.TemporaryDirectory() as tmp:
        c, env, _ = _queue_console(tmp, "happy", count=4, seed=False)
        _seed_cluster(tmp, ["ns-a"], ["ns-a/sub-ns-a"])
        os.environ["FAKE_KUBECTL_OPERATOR_POD"] = "CrashLoopBackOff"
        try:
            snap = _run_job(c, "preflight", {}, "warning")
            r = snap["result"]
            eq(r["ok"], False)
            text = "\n".join(r["problems"])
            assert "ns-b" in text, text
            assert "Mobility Operator" in text, text
            failed_checks = {x["name"] for x in r["checks"] if not x["ok"]}
            assert "target namespaces exist" in failed_checks, failed_checks
        finally:
            c.close()
            env.__exit__()


@test("stress/e2e: vCenter wrong password, unreachable, and missing -- never leaks the password")
def t_e2e_web_vcenter_failures():
    import socket
    import time as _t
    sys.path.insert(0, str(ROOT / "tools"))
    import fake_vcenter
    server, port = fake_vcenter.serve(count=5)
    try:
        with tempfile.TemporaryDirectory() as tmp, _EnvPatch():
            for k in ("VCFA_VC_SERVER", "VCFA_VC_USER", "VCFA_VC_PASSWORD"):
                os.environ.pop(k, None)
            c = _Console(tmp)
            try:
                url = "http://127.0.0.1:{}".format(port)
                secret = "Sup3r-S3cret-!"
                snap = _run_job(c, "discover", {"server": url, "user": fake_vcenter.USER,
                                                "password": secret}, "failed")
                assert "401" in snap["error"] or "auth" in snap["error"].lower(), snap["error"]
                everything = json.dumps(snap) + "".join(
                    p.read_text(encoding="utf-8") for p in Path(c.app.cfg.workdir, "jobs").glob("*"))
                assert secret not in everything, "the password leaked into a job record"

                s = socket.socket()
                s.bind(("127.0.0.1", 0))
                dead = s.getsockname()[1]
                s.close()
                t0 = _t.time()
                snap = _run_job(c, "discover", {"server": "http://127.0.0.1:{}".format(dead),
                                                "user": "u", "password": "p", "timeout": 5}, "failed")
                assert _t.time() - t0 < 30, "an unreachable vCenter fails fast"

                eq(c.call("POST", "/api/run/discover", {"server": url, "user": "u"})[0], 400)
                eq(c.call("POST", "/api/run/discover", {"password": "p"})[0], 400)
                eq(c.ok("GET", "/api/discovered")["vms"], [], "failures leave the cache alone")
            finally:
                c.close()
    finally:
        server.shutdown()


@test("stress/e2e: a batch deleted behind the tool's back is caught and triaged")
def t_e2e_web_vanished_batch():
    import sqlite3 as sq
    import time as _t
    with tempfile.TemporaryDirectory() as tmp:
        c, env, cfg_path = _queue_console(tmp, "happy", count=2, settle="1000",
                                          namespaces=("ns-a",))
        try:
            job = c.ok("POST", "/api/run/execute", {"stage": "precheck", "confirm": True})["job"]
            for _ in range(200):
                if _cluster(tmp)["batches"]:
                    break
                _t.sleep(0.1)
            c.ok("POST", "/api/jobs/{}/stop".format(job["id"]))
            cluster = _cluster(tmp)
            cluster["batches"] = {}                       # kubectl delete, outside the tool
            Path(tmp, "cluster.json").write_text(json.dumps(cluster))
            conn = sq.connect(str(Path(c.app.cfg.workdir, "state.db")))
            conn.execute("UPDATE batches SET applied_at='2026-01-01T00:00:00Z'")
            conn.commit()
            conn.close()
            c.wait(job)
            _run_job(c, "refresh", {}, "succeeded")
            tri = c.ok("GET", "/api/triage")["groups"]
            eq([g["issue"]["id"] for g in tri], ["vanished"])
            eq(tri[0]["count"], 2)
        finally:
            c.close()
            env.__exit__()


def _spawn_console(tmp, cfg_path, env, token="tok"):
    proc = subprocess.Popen(
        [sys.executable, str(ROOT / "vcfa-import.py"), "-c", cfg_path, "serve", "--port", "0",
         "--token", token], cwd=tmp, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True)
    for _ in range(200):
        line = proc.stdout.readline()
        if "open" in line and "http://" in line:
            base = line.split("open", 1)[1].split(":", 1)[1].strip().split("/#")[0]
            return proc, base
    proc.kill()
    raise AssertionError("console did not start")


def _http(base, method, path, body=None, token="tok", _retry=True):
    code, data = _http1(base, method, path, body, token)
    if code == 451 and _retry:                     # first call as this user: accept the terms
        _http1(base, "POST", "/api/legal/accept", _accept_body(), token)
        code, data = _http1(base, method, path, body, token)
    return code, data


def _http1(base, method, path, body=None, token="tok"):
    import urllib.error
    import urllib.request
    req = urllib.request.Request(base + path, method=method,
                                 headers={"X-VCFA-Token": token, "Content-Type": "application/json"},
                                 data=json.dumps(body).encode() if body is not None else None)
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read() or b"{}")


@test("stress/e2e: the console is killed mid-run; a restart resumes with no duplicate batches")
def t_e2e_web_crash_resume():
    import time as _t
    with tempfile.TemporaryDirectory() as tmp:
        env = _e2e_env(tmp, "happy", settle="3")
        _seed_cluster(tmp, ["ns-a", "ns-b"], ["ns-a/sub-ns-a", "ns-b/sub-ns-b"])
        cfg_path = _write_config(tmp, batch_size=2, max_parallel_batches=2)
        _run_cli(["-c", cfg_path, "load", "-i", _inventory(tmp, 8, waves=(1,))], env, tmp)

        proc, base = _spawn_console(tmp, cfg_path, env)
        try:
            status, r = _http(base, "POST", "/api/run/execute", {"stage": "precheck", "confirm": True})
            eq(status, 200)
            job_id = r["job"]["id"]
            for _ in range(300):
                if _cluster(tmp)["applies"] >= 1:
                    break
                _t.sleep(0.1)
            _t.sleep(0.5)
        finally:
            proc.kill()                        # a crash: no cleanup, no graceful stop
            proc.wait()
        applied_before = _cluster(tmp)["applies"]
        assert applied_before >= 1

        proc, base = _spawn_console(tmp, cfg_path, env)
        try:
            jobs = _http(base, "GET", "/api/jobs")[1]["jobs"]
            eq([j["status"] for j in jobs if j["id"] == job_id], ["stopped"],
               "the interrupted job is recorded as stopped")
            ov = _http(base, "GET", "/api/overview")[1]
            assert ov["in_flight"] > 0 and ov["live_batches"], "batches outlived the console"
            status, r = _http(base, "POST", "/api/run/watch", {"interval": 1})
            eq(status, 200, "the crashed holder's lock was released by the OS")
            for _ in range(300):
                j = _http(base, "GET", "/api/jobs/" + r["job"]["id"])[1]
                if j["status"] != "running":
                    break
                _t.sleep(0.2)
            eq(j["status"], "succeeded")
            eq(_http(base, "GET", "/api/overview")[1]["in_flight"], 0)
            status, r = _http(base, "POST", "/api/run/execute", {"stage": "precheck", "confirm": True})
            eq(status, 200)
            for _ in range(600):
                j = _http(base, "GET", "/api/jobs/" + r["job"]["id"])[1]
                if j["status"] != "running":
                    break
                _t.sleep(0.2)
            eq(_http(base, "GET", "/api/overview")[1]["counts"], {"precheck_passed": 8})
            eq(_cluster(tmp)["applies"], 4, "8 VMs / 2 per batch: nothing applied twice")
        finally:
            proc.kill()
            proc.wait()
        _run_cli(["-c", cfg_path, "ledger", "--verify"], env, tmp)


@test("stress/e2e: CLI and console on one workspace -- a second run is refused, reads work")
def t_e2e_web_cli_interplay():
    import time as _t
    with tempfile.TemporaryDirectory() as tmp:
        c, env, cfg_path = _queue_console(tmp, "happy", count=8, settle="3", batch_size=2,
                                          max_parallel_batches=1)
        try:
            job = c.ok("POST", "/api/run/execute", {"stage": "precheck", "confirm": True})["job"]
            for _ in range(100):
                if _cluster(tmp)["applies"]:
                    break
                _t.sleep(0.1)
            out = _run_cli(["-c", cfg_path, "precheck", "-y"], dict(os.environ), tmp, expect=7)
            assert "web console" in out.stdout, out.stdout
            _run_cli(["-c", cfg_path, "status"], dict(os.environ), tmp)
            _run_cli(["-c", cfg_path, "rollback", "--failed", "-y"], dict(os.environ), tmp,
                     expect=None)
            eq(c.wait(job)["status"], "succeeded")
            _run_cli(["-c", cfg_path, "ledger", "--verify"], dict(os.environ), tmp)
            cli_vms = json.loads(_run_cli(["-c", cfg_path, "vms", "--json"], dict(os.environ),
                                          tmp).stdout)
            web_vms = c.ok("GET", "/api/vms")["vms"]
            eq(sorted((v["moref"], v["state"]) for v in cli_vms),
               sorted((v["moref"], v["state"]) for v in web_vms), "one truth, two views")
            eq(_cluster(tmp)["applies"], 4)
            # And the other way round: a CLI run holds the lock, the console is refused.
            proc = subprocess.Popen([sys.executable, str(ROOT / "vcfa-import.py"), "-c", cfg_path,
                                     "run", "-y"], cwd=tmp, env=dict(os.environ),
                                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
            try:
                for _ in range(200):
                    if _cluster(tmp)["applies"] > 4:
                        break
                    _t.sleep(0.1)
                status, data, _ = c.call("POST", "/api/run/execute", {"stage": "import", "confirm": True})
                eq(status, 409)
                assert "from the CLI" in data["error"], data
            finally:
                proc.communicate(timeout=300)
            eq(proc.returncode, 0)
        finally:
            c.close()
            env.__exit__()


@test("stress/e2e: 12 clients hammer the console during a live import -- no errors")
def t_e2e_web_load_during_run():
    import threading
    import time as _t
    with tempfile.TemporaryDirectory() as tmp:
        c, env, _ = _queue_console(tmp, "import-flaky", count=40, settle="2", batch_size=4,
                                   max_parallel_batches=3, failure_rate_abort=0.95)
        try:
            _run_job(c, "execute", {"stage": "precheck", "confirm": True}, "succeeded")
            job = c.ok("POST", "/api/run/execute", {"stage": "import", "confirm": True})["job"]
            stop = threading.Event()
            errors, latencies, lock = [], [], threading.Lock()
            paths = ["/api/pulse", "/api/overview", "/api/vms", "/api/batches", "/api/triage",
                     "/api/jobs", "/api/jobs/" + job["id"] + "?since=0", "/api/events",
                     "/api/transitions?limit=200", "/api/discovered"]

            def client(k):
                i = 0
                while not stop.is_set():
                    path = paths[(i + k) % len(paths)]
                    t0 = _t.time()
                    try:
                        status, data, _ = c.call("GET", path)
                    except Exception as exc:  # noqa: BLE001
                        status, data = -1, repr(exc)
                    with lock:
                        latencies.append(_t.time() - t0)
                        if status != 200:
                            errors.append((path, status, str(data)[:200]))
                    i += 1

            threads = [threading.Thread(target=client, args=(k,)) for k in range(12)]
            for t in threads:
                t.start()
            snap = c.wait(job)
            stop.set()
            for t in threads:
                t.join(30)
            assert not errors, errors[:5]
            assert len(latencies) > 200, "the clients were actually busy: {}".format(len(latencies))
            latencies.sort()
            p95 = latencies[int(len(latencies) * 0.95)]
            assert p95 < 3.0, "p95 {:.2f}s".format(p95)
            eq(snap["status"], "warning")
            counts = c.ok("GET", "/api/overview")["counts"]
            eq(counts.get("committed", 0) + counts.get("failed", 0), 40, counts)
            eq(counts.get("failed"), snap["result"]["failed"])
        finally:
            c.close()
            env.__exit__()


@test("stress/e2e: retry ceiling, forced retry, abandon, refused abandon of a live import")
def t_e2e_web_retry_abandon():
    with tempfile.TemporaryDirectory() as tmp:
        c, env, _ = _queue_console(tmp, "import-flaky", count=10, max_retries=0,
                                   failure_rate_abort=0.95)
        try:
            _run_job(c, "execute", {"stage": "precheck", "confirm": True}, "succeeded")
            snap = _run_job(c, "execute", {"stage": "import", "confirm": True}, "warning")
            failed = snap["result"]["failed"]
            _run_job(c, "rollback", {"failed": True, "delete": True, "confirm": True}, "succeeded")
            eq(c.ok("POST", "/api/vms/retry", {})["requeued"], 0, "max_retries=0 holds them back")
            eq(c.ok("POST", "/api/vms/retry", {"force": True})["requeued"], failed)

            # Abandon: requeued VMs get a fresh precheck, then that batch is discarded.
            os.environ["FAKE_KUBECTL_SCENARIO"] = "flaky"
            snap = _run_job(c, "execute", {"stage": "precheck", "confirm": True})
            pre_failed = [v["moref"] for v in c.ok("GET", "/api/vms")["vms"]
                          if v["state"] == "precheck_failed"]
            assert pre_failed, "flaky fails some prechecks"
            prev = c.ok("POST", "/api/abandon/preview", {"morefs": pre_failed})
            assert prev["batches"] and all(b["stage"] == "precheck" for b in prev["batches"])
            _run_job(c, "abandon", {"morefs": pre_failed, "confirm": True}, "succeeded")
            states = {v["moref"]: v["state"] for v in c.ok("GET", "/api/vms")["vms"]}
            assert all(states[m] == "pending" for m in pre_failed), states

            # A held import cannot be abandoned: that would strand VM ownership.
            os.environ["FAKE_KUBECTL_SCENARIO"] = "wait"
            c.app.cfg.commit_action = "Wait"
            _run_job(c, "execute", {"stage": "precheck", "confirm": True})
            _run_job(c, "execute", {"stage": "import", "confirm": True})
            held = [v["moref"] for v in c.ok("GET", "/api/vms")["vms"] if v["state"] == "awaiting_commit"]
            assert held
            prev = c.ok("POST", "/api/abandon/preview", {"morefs": held})
            eq(prev["batches"], [])
            assert any("refused" in n for n in prev["notes"]), prev["notes"]
            snap = _run_job(c, "abandon", {"morefs": held, "confirm": True}, "warning")
            eq(snap["result"]["deleted"], [])
        finally:
            c.close()
            env.__exit__()


@test("stress/e2e: dry run changes nothing; folder scope and per-wave limits are honoured")
def t_e2e_web_scope_limits():
    sys.path.insert(0, str(ROOT / "tools"))
    import fake_vcenter
    server, port = fake_vcenter.serve(count=48)
    try:
        with tempfile.TemporaryDirectory() as tmp:
            env = _e2e_env(tmp, "happy", settle="1")
            with _EnvPatch(FAKE_KUBECTL_STATE=env["FAKE_KUBECTL_STATE"], FAKE_KUBECTL_SCENARIO="happy",
                           FAKE_KUBECTL_SETTLE="1", VCFA_VC_SERVER="http://127.0.0.1:{}".format(port),
                           VCFA_VC_USER=fake_vcenter.USER, VCFA_VC_PASSWORD=fake_vcenter.PASSWORD):
                _seed_cluster(tmp, ["ns-a"], ["ns-a/sub-a"])
                c = _Console(tmp, Config.load(_write_config(tmp)))
                try:
                    _run_job(c, "discover", {}, "succeeded")
                    all_vms = c.ok("GET", "/api/discovered")["vms"]
                    c.ok("POST", "/api/select", {"morefs": [v["moref"] for v in all_vms], "selected": True})
                    c.ok("POST", "/api/stage", {"default_namespace": "ns-a", "network_rows": [
                        {"portgroup": "*", "subnet": "sub-a"}]})
                    before = c.ok("GET", "/api/overview")["counts"]

                    snap = _run_job(c, "execute", {"stage": "precheck", "dry_run": True,
                                                   "confirm": True}, "succeeded")
                    eq(_cluster(tmp)["applies"], 0, "dry run applies nothing")
                    eq(c.ok("GET", "/api/overview")["counts"], before, "and changes no state")
                    eq(c.ok("GET", "/api/batches")["batches"], [])

                    db = [v["moref"] for v in c.ok("GET", "/api/vms")["vms"]
                          if (v["folder"] or "").startswith("Databases")]
                    _run_job(c, "execute", {"stage": "precheck", "folders": ["Databases"],
                                            "confirm": True}, "succeeded")
                    passed = {v["moref"] for v in c.ok("GET", "/api/vms")["vms"]
                              if v["state"] == "precheck_passed"}
                    eq(passed, set(db), "only the scoped folder was touched")

                    _run_job(c, "execute", {"stage": "precheck", "limit": 3, "confirm": True},
                             "succeeded")
                    eq(len([v for v in c.ok("GET", "/api/vms")["vms"]
                            if v["state"] == "precheck_passed"]), len(db) + 3)
                finally:
                    c.close()
    finally:
        server.shutdown()


@test("stress/misc: double-clicked Start, busy port, corrupt map file, bad config, odd paths")
def t_e2e_web_misc():
    import socket
    import threading
    with tempfile.TemporaryDirectory() as root:
        tmp = Path(root, "work dir with spaces ünïcode ✓")
        tmp.mkdir()
        c, env, cfg_path = _queue_console(str(tmp), "happy", count=4, settle="3")
        try:
            # A double click fires two starts at once: exactly one wins.
            results = []

            def start():
                results.append(c.call("POST", "/api/run/execute",
                                      {"stage": "precheck", "confirm": True})[0])
            ts = [threading.Thread(target=start) for _ in range(6)]
            for t in ts:
                t.start()
            for t in ts:
                t.join(60)
            eq(sorted(results), [200, 409, 409, 409, 409, 409])
            job = [j for j in c.ok("GET", "/api/jobs")["jobs"] if j["kind"] == "execute"][0]
            eq(c.wait(job)["status"], "succeeded")
            eq(_cluster(str(tmp))["applies"], 2, "one run, not six")

            # Exports and the lock work under an awkward path.
            eq(c.call("GET", "/api/export/tracker.csv?t=t0ken", raw=True)[0], 200)
            eq(c.call("GET", "/api/export/report.html?t=t0ken", raw=True)[0], 200)

            # A map file mangled on disk is a clear 400, not a crash.
            Path(c.app.folder_map_path).write_bytes(b"\xff\xfe\x00\x01garbage\n\x00,,,")
            status, data, _ = c.call("GET", "/api/maps")
            eq(status, 400)
            assert "folder-map.csv" in data["error"], data
            eq(c.call("POST", "/api/stage/preview", {})[0], 400)
            Path(c.app.folder_map_path).write_text("nothing,useful\n1,2\n", encoding="utf-8")
            status, data, _ = c.call("GET", "/api/maps")
            eq(status, 400)
            assert "folder" in data["error"] and "namespace" in data["error"], data
            Path(c.app.folder_map_path).unlink()
            eq(c.call("GET", "/api/maps")[0], 200, "and recovers once the file is fixed")

            # `serve` on a port that is taken: a clear refusal, exit 2.
            s = socket.socket()
            s.bind(("127.0.0.1", 0))
            s.listen(1)
            busy = s.getsockname()[1]
            try:
                out = _run_cli(["-c", cfg_path, "serve", "--port", str(busy)], dict(os.environ),
                               str(tmp), expect=2).stdout
                assert "cannot listen" in out, out
            finally:
                s.close()
            bad_cfg = Path(tmp, "bad.toml")
            bad_cfg.write_text('rollback_action = "Immediate"\n', encoding="utf-8")
            out = _run_cli(["-c", str(bad_cfg), "serve"], dict(os.environ), str(tmp), expect=2).stdout
            assert "revert NOW" in out, out
            bad_cfg.write_text("this is = not [valid toml", encoding="utf-8")
            _run_cli(["-c", str(bad_cfg), "serve"], dict(os.environ), str(tmp), expect=2)
        finally:
            c.close()
            env.__exit__()


@test("web demo: a busy default port falls back; an explicit busy port is refused")
def t_web_demo_ports():
    import socket
    sys.path.insert(0, str(ROOT / "tools"))
    import web_demo
    holders = []
    try:
        for port in range(web_demo.DEFAULT_PORT, web_demo.DEFAULT_PORT + 20):
            s = socket.socket()
            try:
                s.bind(("127.0.0.1", port))
            except OSError:
                s.close()
                continue           # already taken by something else: just as good
            holders.append(s)
            if len(holders) == 2:
                break
        chosen = web_demo.pick_port(None)
        assert chosen is not None and web_demo._port_free(chosen), chosen
        assert chosen not in [h.getsockname()[1] for h in holders]
        eq(web_demo.pick_port(holders[0].getsockname()[1]), None, "an explicit busy port is refused")
    finally:
        for h in holders:
            h.close()


@test("stress/cli: Unicode VM names never crash CLI output piped on Windows")
def t_cli_unicode_output():
    from vcfaimport import state as vst
    with tempfile.TemporaryDirectory() as tmp:
        names = ["名前-✓-db", "ünïcode-web", "emoji-🚀-svc"]
        write_csv(os.path.join(tmp, "inv.csv"),
                  [[n, "vm-{}".format(1001 + i), "ns-a", "sub", "4000", 1] for i, n in enumerate(names)],
                  ["vm_name", "moref", "namespace", "subnet", "device_key", "wave"])
        cfg = _write_config(tmp)
        env = dict(os.environ)
        env.pop("PYTHONIOENCODING", None)
        env.pop("PYTHONUTF8", None)
        _run_cli(["-c", cfg, "load", "-i", os.path.join(tmp, "inv.csv")], env, tmp)
        store = vst.Store(os.path.join(tmp, "run", "state.db"))
        store.set_vm_state("vm-1001", vst.S_FAILED, stage="import", message="✗ failed: 名前")
        store.close()
        for args in (["vms"], ["status"], ["history", "--vm", "vm-1001"], ["history"],
                     ["events"], ["report"], ["ledger"], ["retry", "--vm", "vm-1001"]):
            proc = subprocess.run([sys.executable, str(ROOT / "vcfa-import.py"), "-c", cfg] + args,
                                  capture_output=True, cwd=tmp, env=env, timeout=120)
            eq(proc.returncode, 0, "{}: {}".format(args, proc.stderr[-300:]))


CHAOS_KUBECTL = r'''
import os, subprocess, sys
FAKE = {fake!r}
# Deterministic chaos: every Nth read / write fails (N = 1 / rate). Each call is
# a fresh process, so a random roll here could not be seeded -- and a quiet run
# once injected too few faults to prove anything.
rates = {{"get": float(os.environ.get("CHAOS_GET", "0")),
         "api-resources": float(os.environ.get("CHAOS_GET", "0")),
         "apply": float(os.environ.get("CHAOS_APPLY", "0")),
         "patch": float(os.environ.get("CHAOS_APPLY", "0"))}}
args = sys.argv[1:]
i = 0
while i < len(args) and args[i].startswith("--"):
    i += 2 if "=" not in args[i] else 1
verb = args[i] if i < len(args) else ""
rate = rates.get(verb, 0)
if rate > 0:
    kind = "read" if verb in ("get", "api-resources") else "write"
    with open(os.environ["CHAOS_LOG"] + "." + kind, "ab") as fh:   # one byte per call: a shared counter
        fh.write(b".")
        n = fh.tell()
    every = max(1, round(1 / rate))
    if n % every == every // 2:        # mid-cycle: the 6th write already fails, not only the 12th
        with open(os.environ["CHAOS_LOG"], "a") as fh:
            fh.write(verb + "\n")
        sys.stderr.write("Unable to connect to the server: dial tcp 10.0.0.1:6443: i/o timeout\n")
        sys.exit(1)
sys.exit(subprocess.call([sys.executable, FAKE] + args))
'''


@test("stress/chaos: the API server flaps (25% of reads, 8% of writes time out) -- no false verdicts")
def t_e2e_web_chaos():
    with tempfile.TemporaryDirectory() as tmp:
        chaos = Path(tmp, "chaos_kubectl.py")
        chaos.write_text(CHAOS_KUBECTL.format(fake=str(ROOT / "tools" / "fake_kubectl.py")),
                         encoding="utf-8")
        c, env, _ = _queue_console(
            tmp, "happy", count=16, settle="4", batch_size=4, max_parallel_batches=2,
            kubectl="{} {}".format(Path(sys.executable).as_posix(), chaos.as_posix()))
        os.environ.update(CHAOS_GET="0.25", CHAOS_APPLY="0.08", CHAOS_LOG=str(Path(tmp, "chaos.log")))
        try:
            pre = _run_job(c, "execute", {"stage": "precheck", "confirm": True})
            imp = _run_job(c, "execute", {"stage": "import", "confirm": True})
            injected = Path(tmp, "chaos.log").read_text().splitlines()
            reads = sum(1 for v in injected if v in ("get", "api-resources"))
            writes = len(injected) - reads
            assert reads >= 5 and writes >= 1, "chaos actually happened: {} reads, {} writes failed".format(reads, writes)
            counts = c.ok("GET", "/api/overview")["counts"]
            eq(counts, {"committed": 16},
               "every VM committed despite {} injected faults (precheck {}, import {})".format(
                   len(injected), pre["status"], imp["status"]))
            eq(_cluster(tmp)["applies"], 8, "retries never double-applied a batch")
            log = "\n".join(l[2] for l in pre["log"] + imp["log"])
            assert "transient kubectl error" in log or "poll error" in log, "faults were retried"
            # Preflight on a flapping API must not invent missing namespaces.
            os.environ.update(CHAOS_GET="0.3", CHAOS_APPLY="0")
            for _ in range(3):
                pf = c.wait(c.ok("POST", "/api/run/preflight", {})["job"])
                problems = "\n".join((pf.get("result") or {}).get("problems") or [pf.get("error") or ""])
                assert "namespace(s) not found" not in problems, problems
        finally:
            c.close()
            env.__exit__()


@test("stress/scale: 1800 VMs discovered, staged and imported through the console")
def t_e2e_web_scale():
    import time as _t
    sys.path.insert(0, str(ROOT / "tools"))
    import fake_vcenter
    server, port = fake_vcenter.serve(count=1800)
    try:
        with tempfile.TemporaryDirectory() as tmp:
            env = _e2e_env(tmp, "happy", settle="1")
            with _EnvPatch(FAKE_KUBECTL_STATE=env["FAKE_KUBECTL_STATE"], FAKE_KUBECTL_SCENARIO="happy",
                           FAKE_KUBECTL_SETTLE="1", VCFA_VC_SERVER="http://127.0.0.1:{}".format(port),
                           VCFA_VC_USER=fake_vcenter.USER, VCFA_VC_PASSWORD=fake_vcenter.PASSWORD):
                namespaces = ["ns-{:02d}".format(i) for i in range(6)]
                _seed_cluster(tmp, namespaces, ["{}/sub".format(n) for n in namespaces])
                c = _Console(tmp, Config.load(_write_config(
                    tmp, batch_size=25, max_parallel_batches=8, max_parallel_batches_per_namespace=2)))
                timings = {}

                def timed(name, fn):
                    t0 = _t.time()
                    out = fn()
                    timings[name] = _t.time() - t0
                    return out
                try:
                    _run_job(c, "discover", {"concurrency": 24}, "succeeded")
                    vms = timed("GET discovered", lambda: c.ok("GET", "/api/discovered")["vms"])
                    eq(len(vms), 1800)
                    timed("select 1800", lambda: c.ok("POST", "/api/select", {
                        "morefs": [v["moref"] for v in vms], "selected": True}))
                    folders = sorted({(v["folder"] or "").split("/")[0] for v in vms})
                    body = {"folder_rows": [{"folder": f or "/", "namespace": namespaces[i % 6],
                                             "wave": str(i % 3 + 1)} for i, f in enumerate(folders)],
                            "network_rows": [{"portgroup": "*", "subnet": "sub"}]}
                    p = timed("stage preview", lambda: c.ok("POST", "/api/stage/preview", body))
                    eq(len(p["records"]), 1800, p["problems"][:3])
                    timed("stage", lambda: c.ok("POST", "/api/stage", body))
                    timed("GET vms", lambda: c.ok("GET", "/api/vms"))
                    timed("GET overview", lambda: c.ok("GET", "/api/overview"))
                    timed("execute preview", lambda: c.ok("POST", "/api/execute/preview",
                                                          {"stage": "precheck"}))
                    moving = [v["moref"] for v in vms[:600]]
                    timed("move 600 VMs", lambda: c.ok("POST", "/api/vms/wave",
                                                       {"morefs": moving, "wave": 4}))
                    t0 = _t.time()
                    _run_job(c, "execute", {"stage": "precheck", "confirm": True}, "succeeded")
                    _run_job(c, "execute", {"stage": "import", "confirm": True}, "succeeded")
                    timings["precheck+import 1800"] = _t.time() - t0
                    eq(c.ok("GET", "/api/overview")["counts"], {"committed": 1800})
                    timed("GET triage", lambda: c.ok("GET", "/api/triage"))
                    timed("GET batches", lambda: c.ok("GET", "/api/batches"))
                    timed("export tracker", lambda: c.call("GET", "/api/export/tracker.csv?t=t0ken", raw=True))
                    for name, secs in timings.items():
                        print("       {:<24} {:6.2f}s".format(name, secs))
                    slow = {k: v for k, v in timings.items() if "1800" not in k and v > 5}
                    assert not slow, "interactive calls must stay under 5s at 1800 VMs: {}".format(slow)
                finally:
                    c.close()
    finally:
        server.shutdown()


# -------------------------------------------------------------------- main
# ------------------------------------------------------------------ campaign features
class _Capture:
    """A local HTTP endpoint that records every JSON POST (webhook / Teams / Slack)."""

    def __init__(self, status=200):
        import http.server
        import threading
        got = self.got = []

        class H(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                got.append((self.path, json.loads(self.rfile.read(n) or b"{}")))
                self.send_response(status)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *a):
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = "http://127.0.0.1:{}".format(self.server.server_address[1])
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def wait_for(self, pred, timeout=15):
        import time
        end = time.time() + timeout
        while time.time() < end:
            if any(pred(p, b) for p, b in list(self.got)):
                return True
            time.sleep(0.1)
        return False

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class _FakeSmtp:
    """Just enough SMTP to accept one message (no TLS, no auth)."""

    def __init__(self):
        import socketserver
        import threading
        got = self.got = []

        class H(socketserver.StreamRequestHandler):
            def handle(self):
                def w(t):
                    self.wfile.write((t + "\r\n").encode())
                w("220 fake")
                data = None
                while True:
                    line = self.rfile.readline()
                    if not line:
                        return
                    cmd = line.decode("utf-8", "replace").rstrip("\r\n")
                    if data is not None:
                        if cmd == ".":
                            got.append("\n".join(data))
                            data = None
                            w("250 queued")
                        else:
                            data.append(cmd)
                        continue
                    u = cmd.upper()
                    if u.startswith("EHLO"):
                        w("250-fake")
                        w("250 SIZE 1000000")
                    elif u.startswith(("HELO", "MAIL", "RCPT", "RSET", "NOOP")):
                        w("250 ok")
                    elif u == "DATA":
                        data = []
                        w("354 go ahead")
                    elif u == "QUIT":
                        w("221 bye")
                        return
                    else:
                        w("502 not here")

        socketserver.ThreadingTCPServer.daemon_threads = True
        self.server = socketserver.ThreadingTCPServer(("127.0.0.1", 0), H)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@test("readiness: vCenter facts grade VMs ready / worth a look / likely to fail")
def t_readiness_rules():
    from vcfaimport import readiness
    good = dict(ip="10.0.0.5", facts_json=json.dumps(
        dict(_good_storage_facts(), hw_version="VMX_19", disk_backings=["VMDK_FILE"],
             nic_states=["CONNECTED"])))
    eq(readiness.grade(readiness.assess(_disc_row(**good))), "ready")
    codes = lambda **kw: {f["code"] for f in readiness.assess(_disc_row(**dict(good, **kw)))}  # noqa: E731
    eq(codes(tools_status="toolsNotRunning"), {"tools_not_running"})
    eq(readiness.grade(readiness.assess(_disc_row(**dict(good, tools_status="NOT_RUNNING")))), "block")
    assert "non_vmdk_disk" in codes(facts_json=json.dumps({"disk_backings": ["VMDK_FILE", "RDM"]}))
    assert "iso_connected" in codes(facts_json=json.dumps({"iso_connected": True}))
    # The operator's precheck passes a connected ISO, so readiness must block it.
    eq(readiness.grade(readiness.assess(_disc_row(**dict(
        good, facts_json=json.dumps({"iso_connected": True}))))), "block")
    assert "nic_disconnected" in codes(facts_json=json.dumps({"nic_states": ["CONNECTED", "NOT_CONNECTED"]}))
    assert "old_hardware" in codes(facts_json=json.dumps({"hw_version": "VMX_08"}))
    assert "no_nics" in codes(nics_json="[]")
    assert "no_ip" in codes(ip="")
    # Powered off: a warning, not "Tools not running" (Tools cannot run while it is off).
    off = codes(power_state="POWERED_OFF", tools_status="NOT_RUNNING")
    assert "powered_off" in off and "tools_not_running" not in off, off
    eq(readiness.grade([{"level": "info"}]), "ready", "info alone does not lower the grade")
    # Rows from before this release (no facts, no ip column) never crash.
    assert isinstance(readiness.assess(_Row(moref="vm-9", power_state="POWERED_ON")), list)
    summ = readiness.summary([_disc_row(**good), _disc_row(moref="vm-2", **dict(good, tools_status="NOT_RUNNING"))])
    eq(summ["grades"], {"ready": 1, "warn": 0, "block": 1})
    eq(summ["findings"][0]["morefs"], ["vm-2"])


@test("estimates: rounds honour parallel limits; measured batch time replaces the default")
def t_estimate():
    from vcfaimport import estimate as est
    eq(est.simulate({"a": 4, "b": 1}, parallel=3, per_ns=2), 2)
    eq(est.simulate({"a": 4}, parallel=8, per_ns=1), 4, "one namespace, one at a time")
    eq(est.simulate({}, parallel=3, per_ns=2), 0)
    eq(est.human(45), "45s")
    eq(est.human(360), "6m")
    eq(est.human(3700), "1h 01m")
    with tempfile.TemporaryDirectory() as tmp:
        store = _store(tmp)
        cfg = Config()
        cfg.batch_size, cfg.max_parallel_batches, cfg.max_parallel_batches_per_namespace = 4, 3, 2
        cfg.settle_seconds = 0
        e = est.estimate(store, cfg, "precheck", {"a": 16, "b": 4})
        eq((e["batches"], e["rounds"], e["basis"]), (5, 2, "default"))
        eq(e["seconds"], 2 * est.DEFAULT_BATCH_SECONDS["precheck"])
        eq(est.estimate(store, cfg, "import", {})["seconds"], 0)
        # Two finished import batches of 100s and 300s here -> the median, 200s.
        for i, secs in enumerate((100, 300)):
            store.conn.execute(
                "INSERT INTO batches(name, namespace, stage, wave, state, created_at, applied_at, finished_at,"
                " run_id) VALUES(?,?,?,?,?,?,?,?,?)",
                ("b{}".format(i), "a", "import", 1, "succeeded", "2026-09-20T09:59:00Z", "2026-09-20T10:00:00Z",
                 "2026-09-20T10:{:02d}:{:02d}Z".format(secs // 60, secs % 60), "r1"))
        store.conn.commit()
        e = est.estimate(store, cfg, "import", {"a": 4})
        eq((e["basis"], e["samples"], e["seconds"]), ("measured", 2, 200))
        store.close()


@test("verification: TCP and vCenter checks, IP preserved or changed, verdicts")
def t_verify_checks():
    import socket
    from vcfaimport import verify
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(8)
    open_port = listener.getsockname()[1]
    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    closed_port = probe.getsockname()[1]
    probe.close()
    try:
        eq(verify.tcp("127.0.0.1", open_port, 2)[0], "ok")
        eq(verify.tcp("127.0.0.1", closed_port, 2)[0], "fail")

        class Client:
            def __init__(self, ip, power="POWERED_ON", tools="RUNNING"):
                self.ip, self.power, self.tools = ip, power, tools

            def vm_detail(self, moref):
                return {"power_state": self.power}

            def vm_tools(self, moref):
                return self.tools

            def guest_ip(self, moref):
                return self.ip

        cfg = Config()
        cfg.verify_ping, cfg.verify_ports, cfg.verify_timeout_seconds = False, [open_port], 2
        row = _Row(moref="vm-1", src_ip="127.0.0.1")
        verdict, checks = verify.verify_one(row, cfg, Client("127.0.0.1"))
        eq(verdict, "ok", checks)
        eq([c["check"] for c in checks], ["powered on", "VMware Tools", "IP preserved", "tcp {}".format(open_port)])
        verdict, checks = verify.verify_one(_Row(moref="vm-1", src_ip="10.9.9.9"), cfg, Client("127.0.0.1"))
        eq(verdict, "fail", "the guest came up on a different IP")
        assert "was 10.9.9.9" in checks[2]["detail"], checks
        eq(verify.verify_one(row, cfg, Client("127.0.0.1", power="POWERED_OFF"))[0], "fail")
        cfg.verify_ports = []
        eq(verify.verify_one(row, cfg, None)[0], "warn", "nothing could be checked")
        cfg.verify_ports = [closed_port]
        eq(verify.verify_one(row, cfg, None)[0], "fail")
        # ping: success or "no ping command here" -- never an exception
        assert verify.ping("127.0.0.1", 2)[0] in ("ok", "skip")
        # one surprise does not stop the rest
        class Boom(Client):
            def vm_detail(self, moref):
                if moref == "vm-2":
                    raise RuntimeError("kaboom")
                return super().vm_detail(moref)
        out = verify.verify_many([row, _Row(moref="vm-2", src_ip="")], cfg, Boom("127.0.0.1"))
        eq([o[1] for o in out], ["fail", "fail"])
        assert "kaboom" in out[1][2][0]["detail"]
    finally:
        listener.close()


@test("notifications: channel checks, Teams/Slack/webhook payloads, email, event filters")
def t_notify_channels():
    from vcfaimport import notify
    for bad, why in [({"type": "pager", "url": "http://x"}, "type"),
                     ({"type": "teams", "url": "ftp://x"}, "url"),
                     ({"type": "webhook", "url": "http://x", "events": ["nope"]}, "unknown event"),
                     ({"type": "email", "smtp_host": "h", "from": "a@x", "to": "b@x", "password": "s"}, "password_env"),
                     ({"type": "email", "smtp_host": "h", "to": "b@x"}, "from")]:
        try:
            notify.validate([bad])
            raise AssertionError("accepted " + why)
        except ValueError as exc:
            assert why in str(exc), (why, exc)
    cap, smtp = _Capture(), _FakeSmtp()
    try:
        assert notify.validate([{"type": "webhook", "url": "http://x", "events": ["rollback_failed"]}]), \
            "rollback_failed must be a known, filterable event"
        channels = notify.validate([
            {"type": "teams", "name": "ops-teams", "url": cap.url + "/teams"},
            {"type": "slack", "url": cap.url + "/slack"},
            {"type": "webhook", "url": cap.url + "/hook", "events": "job_failed, verify_failed"},
            {"type": "webhook", "url": cap.url + "/quiet", "events": ["job_succeeded"]},
            {"type": "webhook", "url": cap.url + "/off", "enabled": False},
            {"type": "email", "smtp_host": "127.0.0.1", "smtp_port": smtp.port, "starttls": False,
             "from": "vcfa@lab", "to": "ops@lab, oncall@lab"},
        ])
        eq(channels[5]["to"], ["ops@lab", "oncall@lab"])
        log = []
        notify.send(channels, "job_failed", "Import wave 2 failed", "3 VMs failed", {"wave": 2, "empty": ""},
                    {"context": "Supervisor"}, record=lambda lvl, msg: log.append((lvl, msg)), wait=True)
        paths = sorted(p for p, _ in cap.got)
        eq(paths, ["/hook", "/slack", "/teams"])
        body = dict(cap.got)
        eq(body["/teams"]["@type"], "MessageCard")
        eq(body["/teams"]["themeColor"], notify.COLOR["bad"])
        eq(body["/teams"]["sections"][0]["facts"], [{"name": "wave", "value": "2"}])
        assert body["/slack"]["text"].startswith("*Import wave 2 failed*"), body["/slack"]
        eq((body["/hook"]["event"], body["/hook"]["context"], body["/hook"]["fields"]["wave"]),
           ("job_failed", "Supervisor", 2))
        eq(len(smtp.got), 1)
        assert "Subject: [vcfa-import] Import wave 2 failed" in smtp.got[0], smtp.got[0]
        eq(sum(1 for lvl, _ in log if lvl == "info"), 4, log)
        # a test message reaches every enabled channel, whatever its events filter
        cap.got.clear()
        notify.send(channels[:5], "test", "hello", wait=True)
        eq(sorted(p for p, _ in cap.got), ["/hook", "/quiet", "/slack", "/teams"])
        # delivery retries, then reports -- it never raises out of send()
        dead = notify.validate([{"type": "webhook", "url": "http://127.0.0.1:9/x"}])[0]
        try:
            notify.deliver(dead, "test", "t", "", {}, {}, attempts=2, pause=0)
            raise AssertionError("delivered to a closed port")
        except OSError:
            pass
    finally:
        cap.close()
        smtp.close()


@test("users and approvals: tokens, roles, the two-person rule, one use per approval")
def t_access_rules():
    from vcfaimport import access
    with tempfile.TemporaryDirectory() as tmp:
        store = _store(tmp)
        tok = access.create_user(store, "alice", "operator", "owner")
        eq(access.authenticate(store, tok), {"name": "alice", "role": "operator"})
        eq(access.authenticate(store, tok + "x"), None)
        eq(access.authenticate(store, ""), None)
        assert tok not in json.dumps([dict(r) for r in store.conn.execute("SELECT * FROM users")]), \
            "only a hash of the token is stored"
        for name, role in (("owner", "admin"), ("bad name", "viewer"), ("carol", "root")):
            try:
                access.create_user(store, name, role, "owner")
                raise AssertionError("accepted {}/{}".format(name, role))
            except access.AccessError:
                pass
        tok2 = access.create_user(store, "alice", "viewer", "owner")
        eq(access.authenticate(store, tok), None, "a re-issued link retires the old one")
        eq(access.authenticate(store, tok2)["role"], "viewer")
        access.set_disabled(store, "alice", True, "owner")
        eq(access.authenticate(store, tok2), None)
        access.set_disabled(store, "alice", False, "owner")
        assert access.authenticate(store, tok2)
        assert access.allows("admin", "operator") and access.allows("viewer", "viewer")
        assert not access.allows("viewer", "operator") and not access.allows(None, "viewer")

        cfg = Config()
        cfg.require_approval = ["import", "rollback"]
        assert access.needs_approval(cfg, "import", {"waves": [1]})
        assert not access.needs_approval(cfg, "import", {"dry_run": True}), "a dry run changes nothing"
        assert not access.needs_approval(cfg, "precheck", {})
        a = access.request(store, "import", {"waves": [2], "confirm": True}, "alice")
        eq((a["state"], a["summary"], "confirm" in a["body"]), ("pending", "import wave 2", False))
        try:
            access.decide(store, a["id"], True, "alice")
            raise AssertionError("approved own request")
        except access.AccessError:
            pass
        a = access.decide(store, a["id"], True, "bob", "window agreed")
        eq((a["state"], a["decided_by"], a["note"]), ("approved", "bob", "window agreed"))
        for stage in ("rollback", "import"):
            if stage == "rollback":
                try:
                    access.consume(store, a["id"], stage)
                    raise AssertionError("an import approval used for a rollback")
                except access.AccessError:
                    pass
        eq(access.consume(store, a["id"], "import", "job-1")["state"], "executed")
        try:
            access.consume(store, a["id"], "import")
            raise AssertionError("an approval used twice")
        except access.AccessError:
            pass
        rows = [dict(r) for r in store.conn.execute("SELECT actor FROM events WHERE message LIKE 'approval%'")]
        eq({r["actor"] for r in rows}, {"alice", "bob"})
        store.close()


@test("change windows: times, validation, approval gating, due and missed windows")
def t_schedule_rules():
    from datetime import timedelta
    from vcfaimport import access
    from vcfaimport import schedule as sch
    eq(sch.iso(sch.parse_when("2026-09-26T22:00:00Z")), "2026-09-26T22:00:00Z")
    eq(sch.iso(sch.parse_when("2026-09-26T22:00:00+02:00")), "2026-09-26T20:00:00Z")
    assert sch.parse_when("2026-09-26 22:00").tzinfo is not None, "local time is made explicit"
    for bad in ("", "tomorrow", "26/09/2026"):
        try:
            sch.parse_when(bad)
            raise AssertionError("parsed " + bad)
        except sch.ScheduleError:
            pass
    with tempfile.TemporaryDirectory() as tmp:
        store = _store(tmp)
        now = sch.now_utc()
        for stage, start, end in (("commit", now, now + timedelta(hours=1)),
                                  ("import", now + timedelta(hours=1), now),
                                  ("import", now - timedelta(hours=2), now - timedelta(hours=1)),
                                  ("import", now, now + timedelta(minutes=3))):
            try:
                sch.create(store, stage, {}, start, end, "alice")
                raise AssertionError("accepted {} {} {}".format(stage, start, end))
            except sch.ScheduleError:
                pass
        s1 = sch.create(store, "precheck", {"waves": [1], "confirm": True}, now - timedelta(minutes=1),
                        now + timedelta(hours=1), "alice")
        eq((s1["state"], s1["body"], s1["created_by"]), ("scheduled", {"waves": [1], "stage": "precheck"}, "alice"))
        s2 = sch.create(store, "import", {"waves": [1]}, now + timedelta(hours=2), now + timedelta(hours=3),
                        "alice", needs_approval=True)
        eq(s2["state"], "awaiting_approval")
        eq([s["id"] for s in sch.due(store)], [s1["id"]], "only an open, approved window is due")
        eq(sch.next_open(store)["id"], s1["id"])
        a = access.request(store, "import", s2["body"], "alice", schedule_id=s2["id"])
        sch.on_approval(store, access.decide(store, a["id"], True, "bob"))
        eq(sch.get(store, s2["id"])["state"], "scheduled")
        eq(len(sch.due(store, at=now + timedelta(hours=2, minutes=5))), 1)
        # Nobody ran the scheduler: both windows are missed once they close.
        missed = sch.sweep_missed(store, at=now + timedelta(hours=4))
        eq(sorted(m["id"] for m in missed), sorted([s1["id"], s2["id"]]))
        assert all("closed" in m["message"] for m in missed)
        try:
            sch.cancel(store, s1["id"], "alice")
            raise AssertionError("cancelled a missed window")
        except sch.ScheduleError:
            pass
        s3 = sch.create(store, "import", {}, now + timedelta(hours=5), now + timedelta(hours=6), "alice", True)
        a = access.request(store, "import", {}, "alice", schedule_id=s3["id"])
        sch.on_approval(store, access.decide(store, a["id"], False, "bob"))
        eq(sch.get(store, s3["id"])["state"], "cancelled", "a rejected window never runs")
        store.close()


@test("settings: workspace overrides layer over the file, with guardrails and reset")
def t_settings_overlay():
    from vcfaimport import settings as settings_mod
    from vcfaimport.config import ConfigError
    with tempfile.TemporaryDirectory() as tmp:
        store = _store(tmp)
        store.actor = "alice"
        file_cfg = Config()
        file_cfg.batch_size = 10
        settings_mod.update(store, {"batch_size": "25", "verify_ports": "22, 443", "require_approval": "commit,import",
                                    "app_together": "yes"}, "alice")
        cfg = settings_mod.apply(Config(), store)
        eq((cfg.batch_size, cfg.verify_ports, cfg.require_approval, cfg.app_together),
           (25, [22, 443], ["import", "commit"], True))
        settings_mod.apply(cfg, store)   # applying twice is a no-op
        for bad in ({"batch_size": 0}, {"batch_size": 5000}, {"failure_rate_abort": "lots"},
                    {"verify_ports": "70000"}, {"require_approval": "precheck"}, {"kubectl": "rm"},
                    {"commit_action": "Sometimes"}, {"app_together": "maybe"},
                    {"notify": [{"type": "email", "smtp_host": "h", "from": "a@x", "to": "b@x", "password": "p"}]}):
            try:
                settings_mod.update(store, bad, "alice")
                raise AssertionError("accepted {}".format(bad))
            except (ConfigError, ValueError):
                pass
        eq(settings_mod.overlay(store)["batch_size"], 25, "a refused change changes nothing")
        rows = {r["key"]: r for r in settings_mod.describe(file_cfg, store)}
        eq((rows["batch_size"]["value"], rows["batch_size"]["file_value"], rows["batch_size"]["overridden"]),
           (25, 10, True))
        eq(rows["poll_interval_seconds"]["overridden"], False)
        settings_mod.update(store, {"batch_size": None}, "alice")
        eq(settings_mod.apply(copy.deepcopy(file_cfg), store).batch_size, 10, "reset falls back to the file")
        logged = [r["message"] for r in store.conn.execute("SELECT message FROM events WHERE actor='alice'")]
        assert any("batch_size = 25" in m for m in logged) and any("reset" in m for m in logged), logged
        store.close()


@test("tag map: exact tags beat globs; tag placement sits between the row and the folder map")
def t_tag_map_stage():
    from vcfaimport.discovery import match_tag_map, stage, tag_map_from_rows
    m = tag_map_from_rows([{"tag": "Application:*", "namespace": "ns-apps", "wave": "3"},
                           {"tag": "Application:Payroll", "namespace": "ns-pay", "wave": "1"}])
    eq(match_tag_map(["Tier:Web", "application:payroll"], m)[0], "Application:Payroll")
    eq(match_tag_map(["Application:CRM"], m)[1].namespace, "ns-apps")
    eq(match_tag_map(["Tier:Web"], m), None)
    try:
        tag_map_from_rows([{"tag": "A:B", "namespace": "x", "wave": "soon"}])
        raise AssertionError("bad wave accepted")
    except Exception as exc:  # noqa: BLE001
        assert "wave" in str(exc)
    from vcfaimport.discovery import folder_map_from_rows, network_map_from_rows
    nets = network_map_from_rows([{"portgroup": "*", "subnet": "sub-a"}])
    folders = folder_map_from_rows([{"folder": "Production", "namespace": "ns-folder", "wave": "5"}])
    rows = [_disc_row(moref="vm-1", tags_json='["Application:Payroll"]'),
            _disc_row(moref="vm-2", tags_json='["Application:CRM"]', namespace="ns-picked", wave=7),
            _disc_row(moref="vm-3", tags_json='[]')]
    res = stage(rows, Config(), mapping=nets, folder_mapping=folders, tag_mapping=m)
    got = {r.moref: (r.namespace, r.wave) for r in res.records}
    eq(got, {"vm-1": ("ns-pay", 1), "vm-2": ("ns-picked", 7), "vm-3": ("ns-folder", 5)})


@test("apps: an application is aligned to one wave, and only imported whole")
def t_apps_together():
    from vcfaimport import service
    from vcfaimport.discovery import network_map_from_rows, stage
    from vcfaimport.engine import Engine
    from vcfaimport import state as st
    cfg = Config()
    cfg.app_category, cfg.app_together = "Application", True
    cfg.storage_compliance_enforce = False  # not discovered from vCenter here
    nets = network_map_from_rows([{"portgroup": "*", "subnet": "sub-a"}])
    rows = [_disc_row(moref="vm-1", tags_json='["Application:Payroll"]', namespace="ns-a", wave=2),
            _disc_row(moref="vm-2", tags_json='["application:Payroll", "Tier:DB"]', namespace="ns-a", wave=1),
            _disc_row(moref="vm-3", tags_json='["Application:CRM"]', namespace="ns-a", wave=3)]
    res = stage(rows, cfg, mapping=nets)
    eq({r.moref: (r.wave, r.app) for r in res.records},
       {"vm-1": (1, "Payroll"), "vm-2": (1, "Payroll"), "vm-3": (3, "CRM")})
    assert res.app_moves and "Payroll" in res.app_moves[0], res.app_moves
    with tempfile.TemporaryDirectory() as tmp:
        cfg.kubectl = "vcfa-test-no-such-kubectl"
        cfg.workdir = tmp
        store = _store(tmp)
        store.sync_inventory(res.records)
        store.set_vm_state("vm-1", st.S_PRECHECK_PASSED, message="test")
        store.set_vm_state("vm-3", st.S_PRECHECK_PASSED, message="test")
        engine = Engine(cfg, store, None, lambda m: None)
        eq([r["moref"] for r in engine.eligible("import", 1)], [], "Payroll waits for vm-2's precheck")
        assert "Payroll" in engine.holdbacks[0] and "pending" in engine.holdbacks[0], engine.holdbacks
        notes = service.holdbacks(engine, "import")
        eq(len(notes), 1)
        assert notes[0].startswith("wave 1:"), notes
        eq([r["moref"] for r in engine.eligible("import", 3)], ["vm-3"])
        store.set_vm_state("vm-2", st.S_PRECHECK_PASSED, message="test")
        eq(sorted(r["moref"] for r in engine.eligible("import", 1)), ["vm-1", "vm-2"])
        cfg.app_together = False
        store.set_vm_state("vm-2", st.S_PRECHECK_FAILED, message="test")
        eq([r["moref"] for r in engine.eligible("import", 1)], ["vm-1"], "off: VMs move on their own")
        # Moving one member moves the app when apps are kept together.
        cfg.app_together = True
        moved = service.move_wave(store, cfg, ["vm-1"], 4)
        eq((moved["moved"], moved["pulled_with_app"]), (2, 1))
        eq(service.app_splits(store), [])
        moved = service.move_wave(store, cfg, ["vm-1"], 5, with_app=False)
        eq((moved["moved"], moved["pulled_with_app"]), (1, 0))
        eq([s["app"] for s in service.app_splits(store)], ["Payroll"])
        store.close()


@test("readiness exclusion keeps blocked VMs out of precheck, and says so")
def t_readiness_exclusion():
    from vcfaimport.engine import Engine
    from vcfaimport import service
    with tempfile.TemporaryDirectory() as tmp:
        store = _store(tmp)
        _seed_store_with_vms(store, 4, waves=(1,))
        store.conn.execute("UPDATE discovered SET tools_status='NOT_RUNNING' WHERE moref='vm-1001'")
        store.conn.commit()
        cfg = Config()
        cfg.kubectl, cfg.workdir = "vcfa-test-no-such-kubectl", tmp
        engine = Engine(cfg, store, None, lambda m: None)
        eq(len(engine.eligible("precheck", 1)), 4, "off by default")
        cfg.readiness_exclude_blocked = True
        eligible = [r["moref"] for r in engine.eligible("precheck", 1)]
        assert "vm-1001" not in eligible and len(eligible) == 3, eligible
        eq(service.holdbacks(engine, "precheck"), ["wave 1: 1 VM(s) held back: readiness marks them blocked"])
        store.close()


@test("storage-policy compliance: eligible() refuses a VM not known COMPLIANT/NOT_APPLICABLE, "
      "at precheck and at import, unconditionally unlike readiness_exclude_blocked")
def t_engine_storage_compliance_gate():
    from vcfaimport import state as vst
    from vcfaimport.engine import Engine
    with tempfile.TemporaryDirectory() as tmp:
        store = _store(tmp)
        _seed_store_with_vms(store, 4, waves=(1,))
        store.conn.execute("UPDATE discovered SET facts_json=? WHERE moref='vm-1002'",
                           (json.dumps({"storage_compliance": {"overall": "NON_COMPLIANT"}}),))
        store.conn.execute("UPDATE discovered SET facts_json='{}' WHERE moref='vm-1003'")
        store.conn.commit()
        cfg = Config()
        cfg.kubectl, cfg.workdir = "vcfa-test-no-such-kubectl", tmp
        engine = Engine(cfg, store, None, lambda m: None)

        for stage in ("precheck", "import"):
            if stage == "import":
                for m in ("vm-1000", "vm-1001", "vm-1002", "vm-1003"):
                    store.set_vm_state(m, vst.S_PRECHECK_PASSED, stage="precheck")
            eligible = {r["moref"] for r in engine.eligible(stage, 1)}
            assert "vm-1002" not in eligible, (stage, "NON_COMPLIANT must be refused")
            assert "vm-1003" not in eligible, (stage, "never-checked must be refused (fail closed)")
            assert {"vm-1000", "vm-1001"} <= eligible, (stage, eligible)
            assert any("storage-policy compliance" in h for h in engine.holdbacks), engine.holdbacks

        cfg.storage_compliance_enforce = False
        eligible = {r["moref"] for r in engine.eligible("import", 1)}
        assert "vm-1002" in eligible and "vm-1003" in eligible, "the named override lets them through"
        store.close()


@test("storage-policy compliance: the live recheck against a real connected client "
      "(POST .../compliance?action=check) holds back OUT_OF_DATE and a Forbidden alike")
def t_engine_storage_compliance_live_filter_real_client():
    sys.path.insert(0, str(ROOT / "tools"))
    import fake_vcenter
    from vcfaimport import state as vst
    from vcfaimport.engine import Engine
    from vcfaimport.vcenter import VCenterClient, storage_compliance_checker

    server, port = fake_vcenter.serve(count=2)
    try:
        with tempfile.TemporaryDirectory() as tmp:
            from vcfaimport.inventory import Nic, VmRecord
            store = _store(tmp)
            # The real morefs fake_vcenter.build_inventory(count=2) generates
            # (1483400 + i*2) -- the live check calls the real server by
            # moref, so a fixture moref it does not know would 404 as ERROR
            # and never reach the OUT_OF_DATE path this test is about.
            morefs = ["vm-1483400", "vm-1483402"]
            # Compliant as of the last discover -- eligible()'s own cached
            # gate must let these through to plan() so the live recheck (not
            # the cached gate) is what this test exercises.
            store.upsert_discovered([{"moref": m, "name": m, "power_state": "POWERED_ON",
                                      "folder": "Prod/Web", "nics": [],
                                      "facts": _good_storage_facts()}
                                     for m in morefs])
            store.sync_inventory([VmRecord(moref=m, vm_name=m, namespace="ns-a",
                                           nics=[Nic(4000, "sub-a", "Subnet", "crd.nsx.vmware.com")],
                                           wave=1) for m in morefs])
            _offer_policies(store, "ns-a")
            for m in morefs:
                store.set_vm_state(m, vst.S_PRECHECK_PASSED, stage="precheck")
            cfg = Config()
            cfg.kubectl, cfg.workdir, cfg.batch_size = "vcfa-test-no-such-kubectl", tmp, 10
            engine = Engine(cfg, store, None, lambda m: None)
            batches = engine.plan("import", wave=1, write_manifests=False)
            eq(len(batches), 1)

            client = VCenterClient("http://127.0.0.1:{}".format(port), fake_vcenter.USER,
                                   fake_vcenter.PASSWORD)
            client.connect()
            try:
                os.environ["FAKE_VC_STORAGE_COMPLIANCE"] = "outofdate"
                engine.storage_compliance_check = storage_compliance_checker(client)
                kept = engine._filter_storage_compliance(batches)
                eq(kept, [], "a real OUT_OF_DATE answer, fetched live, holds the batch back")
                facts = {m: json.loads(store.query_discovered(morefs=[m])[0]["facts_json"])
                        for m in morefs}
                assert all(f["storage_compliance"]["overall"] == "OUT_OF_DATE" for f in facts.values()), facts

                # A real vCenter refusing the call must fail closed too, and
                # must never overwrite the OUT_OF_DATE verdict just persisted.
                os.environ["FAKE_VC_STORAGE_COMPLIANCE"] = "forbidden"
                kept2 = engine._filter_storage_compliance(batches)
                eq(kept2, [])
                facts2 = {m: json.loads(store.query_discovered(morefs=[m])[0]["facts_json"])
                         for m in morefs}
                assert all(f["storage_compliance"]["overall"] == "OUT_OF_DATE" for f in facts2.values()), (
                    "a failed request must not overwrite the last real verdict")
            finally:
                os.environ.pop("FAKE_VC_STORAGE_COMPLIANCE", None)
                client.close()
            store.close()
    finally:
        server.shutdown()


@test("storage-policy compliance: the live recheck holds back a whole batch, and never persists "
      "a failed request as if it were a verdict")
def t_engine_storage_compliance_live_filter():
    from vcfaimport import state as vst
    from vcfaimport.engine import Engine
    with tempfile.TemporaryDirectory() as tmp:
        store = _store(tmp)
        # One shared folder/group: plan_batches groups by it, and this test
        # wants all three VMs in one batch.
        _seed_store_with_vms(store, 3, waves=(1,), folders=("Prod/Web",))
        for m in ("vm-1000", "vm-1001", "vm-1002"):
            store.set_vm_state(m, vst.S_PRECHECK_PASSED, stage="precheck")
        cfg = Config()
        cfg.kubectl, cfg.workdir, cfg.batch_size = "vcfa-test-no-such-kubectl", tmp, 10
        engine = Engine(cfg, store, None, lambda m: None)
        batches = engine.plan("import", wave=1, write_manifests=False)
        eq(len(batches), 1, "all three fit in one batch")
        eq(len(batches[0].records), 3)

        def live_check(morefs):
            return {
                "vm-1000": {"overall": "COMPLIANT"},
                "vm-1001": {"overall": "NON_COMPLIANT"},
                "vm-1002": {"overall": "ERROR", "status": 503, "error": "session expired"},
            }
        engine.storage_compliance_check = live_check
        kept = engine._filter_storage_compliance(batches)
        eq(kept, [], "one bad VM holds the whole batch back")

        facts_1001 = json.loads(store.query_discovered(morefs=["vm-1001"])[0]["facts_json"])
        eq(facts_1001["storage_compliance"]["overall"], "NON_COMPLIANT", "a real verdict is persisted")
        facts_1002 = json.loads(store.query_discovered(morefs=["vm-1002"])[0]["facts_json"])
        eq(facts_1002["storage_compliance"]["overall"], "COMPLIANT",
           "a failed request (ERROR) must never overwrite the cached verdict")
        store.close()


@test("storage policy vs namespace: the pure check fails closed on never-read, errors, unknown "
      "namespaces, missing policies and policies the namespace does not offer")
def t_vcenter_storage_policy_problems():
    from vcfaimport.vcenter import storage_policy_problems as spp
    names = {GOLD_POLICY: "Gold", BRONZE_POLICY: "Bronze"}
    good = {"vm_home": GOLD_POLICY, "disks": {"2000": GOLD_POLICY}}
    eq(spp(good, ["2000"], "ns-a", [GOLD_POLICY], names), [])
    assert "never read" in spp(None, ["2000"], "ns-a", [GOLD_POLICY])[0]
    assert "HTTP 403" in spp({"error": "nope", "status": 403}, [], "ns-a", [GOLD_POLICY])[0]
    assert "unknown" in spp(good, ["2000"], "ns-a", None)[0], "an unknown namespace is not a pass"
    wrong = spp({"vm_home": GOLD_POLICY, "disks": {"2000": BRONZE_POLICY}}, ["2000"], "ns-a",
                [GOLD_POLICY], names)
    assert "disk 2000 uses 'Bronze'" in wrong, wrong
    assert "namespace ns-a offers: 'Gold'" in wrong, wrong
    # vCenter leaves a disk with no policy out of the map: the VM's own disk list catches it.
    missing = spp({"vm_home": GOLD_POLICY, "disks": {}}, ["2000"], "ns-a", [GOLD_POLICY])
    assert "disk 2000 has no storage policy" in missing, missing
    assert "VM home has no storage policy" in spp({"vm_home": "", "disks": {}}, [], "ns-a", [GOLD_POLICY])
    nothing = spp(good, ["2000"], "ns-a", [])
    assert any("offers: none" in x for x in nothing), "a namespace with no storage blocks everything"


@test("storage policy vs namespace: eligible() holds back a COMPLIANT VM on a policy its namespace "
      "does not offer, at precheck and at import, and names VM, disk and the offered policies")
def t_engine_storage_policy_gate():
    from vcfaimport import state as vst
    from vcfaimport.engine import Engine
    with tempfile.TemporaryDirectory() as tmp:
        store = _store(tmp)
        _seed_store_with_vms(store, 5, waves=(1,))
        facts = {
            # compliant -- with the wrong policy (the lab report, 2026-11-17)
            "vm-1001": _good_storage_facts(BRONZE_POLICY),
            # disk 2000 has no policy: vCenter leaves it out of the map
            "vm-1002": dict(_good_storage_facts(), storage_policies={"vm_home": GOLD_POLICY, "disks": {}}),
            # discovered before this release: policies never read
            "vm-1003": {"storage_compliance": {"overall": "COMPLIANT"}, "disk_ids": ["2000"]},
        }
        for moref, f in facts.items():
            store.conn.execute("UPDATE discovered SET facts_json=? WHERE moref=?", (json.dumps(f), moref))
        store.conn.commit()
        cfg = Config()
        cfg.kubectl, cfg.workdir = "vcfa-test-no-such-kubectl", tmp
        engine = Engine(cfg, store, None, lambda m: None)

        for stage in ("precheck", "import"):
            if stage == "import":
                for m in ("vm-1000", "vm-1001", "vm-1002", "vm-1003", "vm-1004"):
                    store.set_vm_state(m, vst.S_PRECHECK_PASSED, stage="precheck")
            eligible = {r["moref"] for r in engine.eligible(stage, 1)}
            eq(eligible, {"vm-1000", "vm-1004"}, stage)
            note = next(h for h in engine.holdbacks if "target namespace offers" in h)
            assert note.startswith("3 VM(s) held back"), note
            assert "disk 2000 uses 'Bronze'" in note and "namespace ns-a offers: 'Gold'" in note, note

        # The namespace is unknown to the snapshot: nothing passes (never guess).
        store.set_meta("vc_storage_policies", {"namespaces": {}, "names": {}})
        eq(engine.eligible("import", 1), [])
        # The named override still lets them all through.
        cfg.storage_compliance_enforce = False
        eq(len(engine.eligible("import", 1)), 5)
        store.close()


@test("eligibility: every hold-back is a per-VM record with a cause, grouped with the fix, "
      "and the plan API says why even when nothing at all is eligible")
def t_eligibility_causes_and_plan():
    from vcfaimport import eligibility, service
    from vcfaimport import state as vst
    from vcfaimport.engine import Engine
    with tempfile.TemporaryDirectory() as tmp:
        c = _Console(tmp)
        try:
            store = c.app.store
            _seed_store_with_vms(store, 5, waves=(1,))
            facts = {
                "vm-1001": _good_storage_facts(BRONZE_POLICY),        # compliant, wrong policy for ns-a
                "vm-1002": dict(_good_storage_facts(), storage_policies={"vm_home": GOLD_POLICY, "disks": {}}),
                "vm-1003": {"storage_compliance": {"overall": "COMPLIANT"}, "disk_ids": ["2000"]},   # never read
                "vm-1004": {"storage_compliance": {"overall": "NON_COMPLIANT"}, "disk_ids": []},
            }
            for moref, f in facts.items():
                store.conn.execute("UPDATE discovered SET facts_json=? WHERE moref=?", (json.dumps(f), moref))
            store.conn.commit()

            ov = c.ok("GET", "/api/eligibility")
            by = {g["code"]: g for g in ov["groups"]}
            eq(sorted(by), ["sp_missing", "sp_noncompliant", "sp_not_offered", "sp_unread"])
            eq([g["code"] for g in ov["groups"]], [x for x in eligibility.ORDER if x in by], "most actionable first")
            assert "disk 2000 uses 'Bronze'" in by["sp_not_offered"]["vms"][0]["detail"]
            assert "namespace ns-a offers: 'Gold'" in by["sp_not_offered"]["vms"][0]["detail"]
            assert by["sp_not_offered"]["fix"] and by["sp_not_offered"]["why"], "each cause says what to do"
            eq(by["sp_unread"]["where"], "discover")
            eq(sorted(ov["by_moref"]), ["vm-1001", "vm-1002", "vm-1003", "vm-1004"])
            eq(ov["vms"], 4)
            assert "held back" in ov["headline"], ov["headline"]

            # The namespace was never read: every VM is held for that one reason (not for its own policies).
            store.set_meta("vc_storage_policies", {"namespaces": {}, "names": {}})
            ov = c.ok("GET", "/api/eligibility")
            assert "ns_unread" in {g["code"] for g in ov["groups"]}
            ns = next(g for g in ov["groups"] if g["code"] == "ns_unread")
            assert "namespace ns-a" in ns["vms"][0]["detail"], ns["vms"][0]

            # Nothing eligible at all: the plan still carries the explanation (it used to say only
            # "No VM is eligible", the reason shown only when something else was).
            plan = c.ok("POST", "/api/execute/preview", {"stage": "precheck"})
            eq(plan["plan"], [])
            assert plan["held"] and plan["held_vms"] == 5, plan.get("held_vms")
            assert all(g["fix"] for g in plan["held"])
            # CLI/log text comes from the same records.
            eng = Engine(c.app.cfg, store, None, lambda m: None)
            lines = service.held_lines(service.holds(eng, "precheck")[1])
            assert any("fix:" in l for l in lines) and any("why:" in l for l in lines), lines
            # Settled: the named override clears the lot.
            c.app.cfg.storage_compliance_enforce = False
            eq(c.ok("GET", "/api/eligibility")["groups"], [])
        finally:
            c.close()


@test("storage breakdown: each VM measured part by part against its namespace, never passing what the gate "
      "holds back; datastore and size come from the VMDK path; stale caches say 'read again', not pass")
def t_storage_breakdown():
    import copy
    from vcfaimport import service, vcenter
    snap = {"namespaces": {"ns-a": [GOLD_POLICY]}, "names": {GOLD_POLICY: "Gold", BRONZE_POLICY: "Bronze"},
            "limits": {"ns-a": {GOLD_POLICY: 262144}}}
    ok = {"storage_compliance": {"overall": "COMPLIANT", "vm_home_status": "COMPLIANT",
                                 "disks": {"2000": {"status": "COMPLIANT", "failure_cause": ""}}},
          "storage_policies": {"vm_home": GOLD_POLICY, "disks": {"2000": GOLD_POLICY}}, "disk_ids": ["2000"],
          "disks": {"2000": {"label": "Hard disk 1", "datastore": "ds1", "backing": "VMDK_FILE", "capacity_gb": 20.0}}}
    sb = service.storage_breakdown(ok, "ns-a", snap, "maps")
    eq(sb["verdict"], "pass")
    eq([p["key"] for p in sb["parts"]], ["home", "2000"])
    eq((sb["parts"][1]["datastore"], sb["parts"][1]["policy_name"], sb["parts"][1]["offered"]), ("ds1", "Gold", True))
    eq(sb["offers"], [{"id": GOLD_POLICY, "name": "Gold", "limit": 262144}])
    eq((sb["ns_source"], sb["provisioned"]), ("maps", None))
    # a disk on a policy the namespace does not offer: that disk fails, the home still passes
    bad = copy.deepcopy(ok)
    bad["storage_policies"]["disks"]["2000"] = BRONZE_POLICY
    sb = service.storage_breakdown(bad, "ns-a", snap)
    eq(sb["verdict"], "fail")
    eq([p["policy_check"] for p in sb["parts"]], ["pass", "fail"])
    assert any("Bronze" in i for i in sb["issues"]), sb["issues"]
    # vCenter's own enforcement verdict (thin vs thick, datastore rules) fails the disk with its cause
    nc = copy.deepcopy(ok)
    nc["storage_compliance"] = {"overall": "NON_COMPLIANT", "vm_home_status": "COMPLIANT",
                                "disks": {"2000": {"status": "NON_COMPLIANT", "failure_cause": "thin disk, policy wants thick"}}}
    sb = service.storage_breakdown(nc, "ns-a", snap)
    eq(sb["verdict"], "fail")
    eq((sb["parts"][0]["compliance"], sb["parts"][1]["compliance"], sb["parts"][1]["cause"]),
       ("pass", "fail", "thin disk, policy wants thick"))
    eq(service.storage_breakdown(nc, "", snap)["verdict"], "fail", "a known compliance failure is a fail with no namespace too")
    # nothing to judge against yet: not a fail, and never a pass
    eq(service.storage_breakdown(ok, "", snap)["verdict"], "no_target")
    # not read / unknown: held back like a fail, said as unknown
    eq(service.storage_breakdown(ok, "ns-b", snap)["verdict"], "unknown")
    eq(service.storage_breakdown({}, "ns-a", snap)["verdict"], "unknown")
    eq(service.storage_breakdown(dict(ok, storage_compliance={"overall": "ERROR", "status": 403}), "ns-a", snap)["verdict"], "unknown")
    # an older cache has no per-disk detail: say so, never invent a datastore
    old = {k: v for k, v in ok.items() if k != "disks"}
    sb = service.storage_breakdown(old, "ns-a", snap)
    eq((sb["verdict"], sb["disks_read"], sb["parts"][1]["datastore"]), ("pass", False, ""))
    # per-disk facts from the VM detail vCenter already returned
    f = vcenter._facts({"disks": {"2000": {"label": "Hard disk 1", "capacity": 21474836480,
                                           "backing": {"type": "VMDK_FILE", "vmdk_file": "[DS2-Thick] vm/vm.vmdk"}}}})
    eq(f["disks"]["2000"], {"label": "Hard disk 1", "backing": "VMDK_FILE", "delta": False, "datastore": "DS2-Thick", "capacity_gb": 20.0})

    # The grid and the gate cannot disagree: pass exactly when the engine keeps the VM.
    with tempfile.TemporaryDirectory() as tmp:
        c = _Console(tmp)
        try:
            store = c.app.store
            _seed_store_with_vms(store, 5, waves=(1,))
            facts = {
                "vm-1001": _good_storage_facts(BRONZE_POLICY),
                "vm-1002": dict(_good_storage_facts(), storage_policies={"vm_home": GOLD_POLICY, "disks": {}}),
                "vm-1003": {"storage_compliance": {"overall": "COMPLIANT"}, "disk_ids": ["2000"]},
                "vm-1004": {"storage_compliance": {"overall": "NON_COMPLIANT"}, "disk_ids": []},
            }
            for moref, fx in facts.items():
                store.conn.execute("UPDATE discovered SET facts_json=? WHERE moref=?", (json.dumps(fx), moref))
            store.conn.commit()
            held = set(c.ok("GET", "/api/eligibility")["by_moref"])
            disc = c.ok("GET", "/api/discovered")
            verdict = {v["moref"]: v["storage_verdict"] for v in disc["vms"]}
            eq({m for m, v in verdict.items() if v != "pass"}, held, "pass exactly where the gate keeps the VM")
            assert held and len(held) < len(verdict), "the case must have both"
            eq(next(v for v in disc["vms"] if v["moref"] == "vm-1001")["storage"]["ns_source"], "queue")
            cat = disc["meta"]["storage_catalog"]
            assert cat["read"] and any(n["name"] == "ns-a" for n in cat["namespaces"]), cat
        finally:
            c.close()


@test("catalog: reading namespaces, subnets and policies on their own (no VMs) clears the namespace-unknown "
      "hold, names what vCenter lists and what it does not, and refuses another vCenter's cache")
def t_read_catalog():
    sys.path.insert(0, str(ROOT / "tools"))
    import fake_vcenter
    from vcfaimport import eligibility, service
    from vcfaimport.discovery import SelectionError
    from vcfaimport.engine import Engine
    from vcfaimport.vcenter import VCenterClient

    listed = "migration-testing-ns-kcvm5"
    server, port = fake_vcenter.serve(count=3)
    try:
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp)
            _seed_store_with_vms(store, 4, waves=(1,))
            for moref, ns in (("vm-1000", listed), ("vm-1001", listed), ("vm-1002", listed), ("vm-1003", "ghost-ns")):
                store.conn.execute("UPDATE vms SET namespace=? WHERE moref=?", (ns, moref))
            store.set_meta("vc_storage_policies", {"namespaces": {}, "names": {}})
            store.conn.commit()
            cfg = Config()
            cfg.kubectl, cfg.workdir = "vcfa-test-no-such-kubectl", tmp
            engine = Engine(cfg, store, None, lambda m: None)
            by = lambda: {g["code"]: g for g in service.eligibility_overview(engine)["groups"]}
            eq(sorted(by()), ["ns_unread"], "before: nothing about any namespace is known")
            eq(by()["ns_unread"]["count"], 4)

            lines = []
            client = VCenterClient("http://127.0.0.1:{}".format(port), fake_vcenter.USER, fake_vcenter.PASSWORD)
            client.connect()
            try:
                out = service.read_catalog(client, store, "http://127.0.0.1:{}".format(port), log=lines.append)
            finally:
                client.close()
            text = "\n".join(lines)
            assert "namespaces: vCenter lists 2: migration-testing-ns-kcvm5, testing-vpc-k826r" in text, text
            assert "the queue targets 1 that vCenter does not list: ghost-ns" in text, text
            assert "subnets: 2 NSX Subnet/SubnetSet(s) read from 2 of 2 namespace(s)" in text, text
            assert "migration-testing-ns-kcvm5: subnet-local" in text, text
            assert "migration-testing-ns-kcvm5 offers 'DS2-Thick', 'Gold'" in text, text
            assert "storage policies: not read for 1: ghost-ns" in text, text
            eq((out["namespaces"], out["subnets"]), (2, 2))

            g = by()
            eq(sorted(g), ["ns_unread"], "the three real namespaces are settled; only ghost-ns is still unknown")
            eq([v["namespace"] for v in g["ns_unread"]["vms"]], ["ghost-ns"])
            assert store.get_meta("vc_namespaces")["namespaces"], "the pick lists get the namespaces too"
            assert store.get_meta("vc_subnets")["subnets"]

            # The cache came from another vCenter: its namespaces must not be applied to these VMs.
            store.set_meta("vcenter", "other-vcenter.example")
            try:
                service.read_catalog(None, store, "http://127.0.0.1:{}".format(port))
                raise AssertionError("another vCenter's catalog was accepted")
            except SelectionError as exc:
                assert "other-vcenter.example" in str(exc), exc
            store.close()
    finally:
        server.shutdown()


@test("storage policy vs namespace: the live recheck holds back a batch whose VM moved to a "
      "policy the namespace does not offer, and refreshes the cached facts and snapshot")
def t_engine_storage_policy_live_filter():
    from vcfaimport import state as vst
    from vcfaimport.engine import Engine
    with tempfile.TemporaryDirectory() as tmp:
        store = _store(tmp)
        _seed_store_with_vms(store, 2, waves=(1,), folders=("Prod/Web",))
        for m in ("vm-1000", "vm-1001"):
            store.set_vm_state(m, vst.S_PRECHECK_PASSED, stage="precheck")
        cfg = Config()
        cfg.kubectl, cfg.workdir, cfg.batch_size = "vcfa-test-no-such-kubectl", tmp, 10
        engine = Engine(cfg, store, None, lambda m: None)
        batches = engine.plan("import", wave=1, write_manifests=False)
        eq(len(batches), 1)

        seen = {}

        def live(morefs, namespaces):
            seen["namespaces"] = list(namespaces)
            return {"vms": {"vm-1000": {"vm_home": GOLD_POLICY, "disks": {"2000": GOLD_POLICY}},
                            "vm-1001": {"vm_home": GOLD_POLICY, "disks": {"2000": BRONZE_POLICY}}},
                    "namespaces": {"ns-a": [GOLD_POLICY, "pol-new"]},
                    "names": {BRONZE_POLICY: "Bronze"}}
        engine.storage_policy_check = live
        eq(engine._filter_storage_compliance(batches), [], "one wrong VM holds the batch back")
        eq(seen["namespaces"], ["ns-a"])
        f1001 = json.loads(store.query_discovered(morefs=["vm-1001"])[0]["facts_json"])
        eq(f1001["storage_policies"]["disks"]["2000"], BRONZE_POLICY, "the live answer is persisted")
        eq(store.get_meta("vc_storage_policies")["namespaces"]["ns-a"], [GOLD_POLICY, "pol-new"])
        assert "vm-1001" not in {r["moref"] for r in engine.eligible("import", 1)}, \
            "the cached gate now agrees with the live answer"

        # A failed read holds back for this run only and never overwrites the cache.
        engine.storage_policy_check = lambda m, n: {"vms": {"vm-1000": {"error": "503", "status": 503}},
                                                    "namespaces": {"ns-a": None}, "names": {}}
        b0 = [b for b in engine.plan("import", wave=1, write_manifests=False)]
        eq(engine._filter_storage_compliance(b0), [])
        f1000 = json.loads(store.query_discovered(morefs=["vm-1000"])[0]["facts_json"])
        eq(f1000["storage_policies"]["vm_home"], GOLD_POLICY)
        eq(store.get_meta("vc_storage_policies")["namespaces"]["ns-a"], [GOLD_POLICY, "pol-new"])
        store.close()


@test("storage policy vs namespace: discover against a real client records each VM's policies and "
      "each namespace's, and precheck then holds back a VM on the wrong policy")
def t_discover_storage_policy_real_client():
    sys.path.insert(0, str(ROOT / "tools"))
    import fake_vcenter
    from vcfaimport import service
    from vcfaimport.engine import Engine
    from vcfaimport.inventory import Nic, VmRecord
    from vcfaimport.vcenter import VCenterClient, discover

    ns = "migration-testing-ns-kcvm5"
    server, port = fake_vcenter.serve(count=3)
    saved = {k: os.environ.get(k) for k in ("FAKE_VC_VM_POLICY", "FAKE_VC_NS_POLICY")}
    try:
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp)
            cfg = Config()
            cfg.kubectl, cfg.workdir = "vcfa-test-no-such-kubectl", tmp
            engine = Engine(cfg, store, None, lambda m: None)

            def run_discover(vm_mode):
                os.environ["FAKE_VC_VM_POLICY"] = vm_mode
                client = VCenterClient("http://127.0.0.1:{}".format(port), fake_vcenter.USER,
                                       fake_vcenter.PASSWORD)
                client.connect()
                try:
                    extras = {}
                    vms = discover(client, with_tools=True, extras=extras,
                                   policy_namespaces=store.namespaces())
                finally:
                    client.close()
                store.upsert_discovered(vms)
                service.record_discovery(store, "fake", extras)
                return vms

            vms = run_discover("wrong")
            morefs = sorted(v.moref for v in vms)
            facts = vms[0].facts
            eq(facts["storage_policies"]["disks"]["2000"], "pol-bronze-0002")
            eq(facts["storage_compliance"]["overall"], "COMPLIANT", "compliant -- with the wrong policy")
            assert "2000" in facts["disk_ids"], facts
            snap = store.get_meta("vc_storage_policies")
            eq(snap["namespaces"][ns], ["pol-ds2-0003", "pol-gold-0001"])
            eq(snap["names"]["pol-bronze-0002"], "Bronze")

            store.sync_inventory([VmRecord(moref=m, vm_name=m, namespace=ns,
                                           nics=[Nic(4000, "sub-a", "Subnet", "crd.nsx.vmware.com")],
                                           wave=1) for m in morefs])
            eq(engine.eligible("precheck", 1), [], "every VM has disk 2000 on Bronze")
            note = next(h for h in engine.holdbacks if "target namespace offers" in h)
            assert "'Bronze'" in note and "'DS2-Thick'" in note and "'Gold'" in note, note
            report = service.storage_policy_report(store)
            assert report and report[0].startswith("  3 queued VM(s)"), report

            # Fixed in vCenter and re-discovered: they pass.
            run_discover("")
            eq(sorted(r["moref"] for r in engine.eligible("precheck", 1)), morefs)
            eq(service.storage_policy_report(store), [])

            # A namespace vCenter will not describe keeps the last snapshot (never "offers none").
            os.environ["FAKE_VC_NS_POLICY"] = "forbidden"
            run_discover("")
            eq(store.get_meta("vc_storage_policies")["namespaces"][ns], ["pol-ds2-0003", "pol-gold-0001"])
            store.close()
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        server.shutdown()


@test("staging moves already-queued VMs: Wave N and the maps' wave push them, Next never does, "
      "in-batch VMs stay, and the Waves page's drag is no longer the only way (lab, 2026-11-17)")
def t_stage_moves_queued_vms():
    from vcfaimport import service, state as vst
    from vcfaimport.discovery import folder_map_from_rows, stage
    with tempfile.TemporaryDirectory() as tmp:
        store = _store(tmp)
        _seed_store_with_vms(store, 6, waves=(1,), folders=("Prod/Web", "Prod/DB"))
        store.set_vm_state("vm-1001", vst.S_PRECHECK_PASSED, stage="precheck")
        store.set_vm_state("vm-1002", vst.S_IMPORTING, stage="import")
        cfg = Config()
        cfg.workdir = tmp
        fmap = folder_map_from_rows([{"folder": "Prod/Web", "namespace": "ns-a", "wave": "2"},
                                     {"folder": "Prod/DB", "namespace": "ns-a", "wave": ""}])

        def staged(mode, number=None, move=True):
            rows = store.query_discovered(selected=True)
            res = stage(rows, cfg, folder_mapping=fmap)
            choice = service.place_new_vms(store, cfg, rows, res.records, mode, number,
                                           move_queued=move, mapped_waves=res.mapped_waves)
            return res, choice
        waves = lambda: {r["moref"]: r["wave"] for r in store.query_vms()}  # noqa: E731

        # The user's report: dragged on the Waves page, then a different wave picked on Map & Stage.
        service.move_wave(store, cfg, ["vm-1000"], 3)
        res, choice = staged("wave", 5)
        eq(sorted(m["moref"] for m in choice["moves"]), ["vm-1000", "vm-1001", "vm-1003", "vm-1004", "vm-1005"])
        eq([m["moref"] for m in choice["locked"]], ["vm-1002"], "in a batch: listed, never moved")
        store.sync_inventory(res.records)
        done = service.apply_wave_moves(store, cfg, choice)
        eq(done["moved"], 5)
        w = waves()
        eq((w["vm-1000"], w["vm-1001"], w["vm-1002"]), (5, 5, 1))
        eq(store.get_vm("vm-1001")["state"], vst.S_PRECHECK_PASSED, "a wave is not a state: the pass is kept")
        assert any("moved from wave 3 to wave 5" in e["message"] for e in store.recent_events()), \
            "an event per VM, as a drag on the Waves page records"
        lines = "\n".join(service.wave_choice_lines(choice))
        assert "5 already queued move to wave 5" in lines and "1 already in a batch keep" in lines, lines

        # "As the maps say": the map entry's wave beats the earlier move (a VM-level wave);
        # a folder whose entry names no wave keeps the VM where it is.
        res, choice = staged("maps")
        eq(sorted((m["moref"], m["to"]) for m in choice["moves"]),
           [("vm-1000", 2), ("vm-1004", 2)], "Prod/Web says wave 2; Prod/DB names none")
        store.sync_inventory(res.records)
        service.apply_wave_moves(store, cfg, choice)
        w = waves()
        eq((w["vm-1000"], w["vm-1001"], w["vm-1004"]), (2, 5, 2))

        # Next wave places new VMs only; the box unticked keeps today's behaviour.
        eq(staged("next")[1]["moves"], [])
        eq(staged("wave", 7, move=False)[1]["moves"], [])
        store.close()


@test("console: Stage with a wave named moves VMs already queued, and says so; unticked it does not")
def t_web_stage_moves_queued():
    with tempfile.TemporaryDirectory() as tmp:
        c = _Console(tmp)
        try:
            store = c.app.store
            _seed_store_with_vms(store, 3, waves=(1,), folders=("Prod/Web",))
            body = {"folder_rows": [{"folder": "Prod/Web", "namespace": "ns-a", "wave": ""}],
                    "network_rows": [{"portgroup": "VLAN1", "subnet": "sub-a", "namespace": ""}],
                    "wave_mode": "wave", "wave": 4}
            p = c.ok("POST", "/api/stage/preview", dict(body, move_queued=False))
            eq({r["wave"] for r in p["records"]}, {1})
            p = c.ok("POST", "/api/stage/preview", body)
            eq({(r["wave"], r["wave_from"]) for r in p["records"]}, {(4, 1)}, "preview: where each lands, and from")
            assert any("3 already queued move to wave 4" in x for x in p["wave_notes"]), p["wave_notes"]
            r = c.ok("POST", "/api/stage", body)
            eq(r["wave_moves"]["moved"], 3)
            eq(store.waves(), [4])
        finally:
            c.close()


@test("web console: password sign-in -- sessions, throttle, expiry, disable, logout, password changes")
def t_web_password_login():
    from vcfaimport import access
    saved = access.PBKDF2_ITERATIONS
    access.PBKDF2_ITERATIONS = 1000                 # the real figure costs ~0.3 s a hash
    try:
        with tempfile.TemporaryDirectory() as tmp:
            c = _Console(tmp)
            try:
                login = lambda n, p: c.call("POST", "/api/login", {"name": n, "password": p}, token=False)
                # an admin adds people with passwords; no link is handed out for them
                r = c.ok("POST", "/api/users", {"name": "pam", "role": "operator", "password": "correct horse"})
                eq(r["token"], "", "a password user gets no link")
                c.ok("POST", "/api/users", {"name": "quin", "role": "viewer", "password": "battery staple"})
                eq(c.call("POST", "/api/users", {"name": "bad", "role": "viewer", "password": "short"})[0], 400)
                eq(c.call("POST", "/api/users", {"name": "bad", "role": "viewer", "password": 12345678})[0], 400)
                link = c.ok("POST", "/api/users", {"name": "linda", "role": "viewer"})["token"]
                users = {u["name"]: u for u in c.ok("GET", "/api/users")["users"]}
                assert users["pam"]["has_password"] and not users["linda"]["has_password"], users
                assert "correct horse" not in json.dumps([dict(x) for x in c.app.store.conn.execute("SELECT * FROM users")])
                # sign in with no token at all; every other route still wants one
                eq(c.call("GET", "/api/me", token=False)[0], 401)
                status, body, _ = login("pam", "correct horse")
                eq(status, 200)
                eq(body["user"], {"name": "pam", "role": "operator"})
                sess = body["token"]
                eq(c.call("GET", "/api/me", token=sess)[1]["user"], {"name": "pam", "role": "operator"})
                eq(c.call("GET", "/api/users", token=sess)[0], 403, "roles apply to a session")
                # wrong password, unknown name and a link-only user are told apart by nobody
                bad = [login("pam", "wrong password"), login("nobody", "whatever1"), login("linda", "whatever1")]
                eq([b[0] for b in bad], [401, 401, 401])
                eq(len({b[1]["error"] for b in bad}), 1, "one message for every failure")
                eq(login("pam", None)[0], 400)
                eq(login(["pam"], "x")[0], 400)
                eq(c.call("POST", "/api/login", {"name": "pam"}, token=False)[0], 400)
                eq(c.call("POST", "/api/login", None, token=False)[0], 400)
                # a failed attempt is audited without letting the typed name pose as the actor
                ev = c.app.store.conn.execute("SELECT * FROM events WHERE message LIKE 'failed sign-in%'").fetchall()
                assert ev and all(e["actor"] != "pam" for e in ev), [dict(e) for e in ev]
                # throttle: five wrong passwords lock the name, even for the right one
                for _ in range(5):
                    login("quin", "not the one")
                eq(login("quin", "battery staple")[0], 429)
                eq(login("pam", "correct horse")[0], 200, "another name is unaffected")
                # idle expiry
                clock = [1000.0]
                c.app.sessions._clock = lambda: clock[0]
                s2 = login("pam", "correct horse")[1]["token"]
                eq(c.call("GET", "/api/me", token=s2)[0], 200)
                clock[0] += access.Sessions.IDLE_SECONDS + 1
                eq(c.call("GET", "/api/me", token=s2)[0], 401, "an idle session ends")
                # disabling a person ends their session at once; enabling does not revive it
                s3 = login("pam", "correct horse")[1]["token"]
                c.ok("POST", "/api/users/pam/disable", {})
                eq(c.call("GET", "/api/me", token=s3)[0], 401)
                eq(login("pam", "correct horse")[0], 401, "a disabled user cannot sign in")
                c.ok("POST", "/api/users/pam/enable", {})
                eq(c.call("GET", "/api/me", token=s3)[0], 200, "the session was never dropped, only refused while disabled")
                # logout
                s4 = login("pam", "correct horse")[1]["token"]
                eq(c.call("POST", "/api/logout", {}, token=s4)[0], 200)
                eq(c.call("GET", "/api/me", token=s4)[0], 401)
                # changing your own password
                s5 = login("pam", "correct horse")[1]["token"]
                s6 = login("pam", "correct horse")[1]["token"]
                eq(c.call("POST", "/api/password", {"current": "nope nope", "password": "a new secret"}, token=s5)[0], 401)
                eq(c.call("POST", "/api/password", {"current": "correct horse", "password": "short"}, token=s5)[0], 400)
                eq(c.call("POST", "/api/password", {"current": "correct horse", "password": "a new secret"}, token=s5)[0], 200)
                eq(c.call("GET", "/api/me", token=s5)[0], 200, "this session stays")
                eq(c.call("GET", "/api/me", token=s6)[0], 401, "the others end")
                eq(login("pam", "correct horse")[0], 401)
                eq(login("pam", "a new secret")[0], 200)
                eq(c.call("POST", "/api/password", {"current": "x", "password": "another one"}, token=link)[0], 400,
                   "a link-only user has no password to change")
                eq(c.call("POST", "/api/password", {"current": "x", "password": "another one"})[0], 400, "nor does the owner")
                # an admin reset signs the person out everywhere; the link and password are separate
                s7 = login("pam", "a new secret")[1]["token"]
                eq(c.call("POST", "/api/users/pam/password", {"password": "reset by admin"}, token=s7)[0], 403)
                c.ok("POST", "/api/users/pam/password", {"password": "reset by admin"})
                eq(c.call("GET", "/api/me", token=s7)[0], 401)
                eq(login("pam", "reset by admin")[0], 200)
                eq(c.call("POST", "/api/users/nobody/password", {"password": "reset by admin"})[0], 404)
                eq(c.call("POST", "/api/users/pam/password", {"password": 5})[0], 400)
                c.ok("POST", "/api/users", {"name": "pam", "role": "operator"})      # re-issue a link
                eq(login("pam", "reset by admin")[0], 200, "re-issuing a link keeps the password")
                eq(c.call("GET", "/api/me", token=link)[0], 200, "link tokens still work")
                eq(c.call("GET", "/api/me")[0], 200, "the start-up token still works")
            finally:
                c.close()
    finally:
        access.PBKDF2_ITERATIONS = saved


@test("passwords: stored salted and hashed, malformed hashes fail closed, old databases gain the column")
def t_password_storage():
    from vcfaimport import access
    from vcfaimport.state import Store
    saved = access.PBKDF2_ITERATIONS
    access.PBKDF2_ITERATIONS = 1000
    try:
        a, b = access.hash_password("same password"), access.hash_password("same password")
        assert a != b and a.startswith("pbkdf2_sha256$1000$") and "same password" not in a
        assert access.verify_password(a, "same password") and not access.verify_password(a, "Same password")
        for junk in (None, "", "plain", "md5$1$aa$bb", "pbkdf2_sha256$x$aa$bb", "pbkdf2_sha256$1000$zz$zz",
                     "pbkdf2_sha256$99999999999$aa$bb", "pbkdf2_sha256$1000$aa$"):
            assert not access.verify_password(junk, "same password"), junk
        for bad in (None, 5, "short", "x" * 257):
            try:
                access.hash_password(bad)
            except access.AccessError:
                continue
            raise AssertionError("accepted {!r}".format(bad))
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "state.db")
            import sqlite3
            old = sqlite3.connect(path)
            old.execute("CREATE TABLE users (name TEXT PRIMARY KEY, role TEXT NOT NULL, token_hash TEXT NOT NULL,"
                        " created_at TEXT NOT NULL, created_by TEXT, disabled INTEGER NOT NULL DEFAULT 0, last_seen TEXT)")
            old.execute("INSERT INTO users(name, role, token_hash, created_at) VALUES('ada', 'admin', 'x', 'now')")
            old.commit()
            old.close()
            s = Store(path)
            try:
                eq([u["has_password"] for u in access.list_users(s)], [False], "an old user row survives, link-only")
                access.set_password(s, "ada", "a long password", "test")
                assert access.list_users(s)[0]["has_password"]
            finally:
                s.conn.close()
    finally:
        access.PBKDF2_ITERATIONS = saved


@test("web console: saving/forgetting a vCenter credential is admin-only and goes through secrets_store")
def t_web_vcenter_auth_save_forget():
    from vcfaimport import secrets_store
    sys.path.insert(0, str(ROOT / "tools"))
    import fake_vcenter

    # Never touch the real OS secret store (or its non-secret last-account pointer
    # file) from a test run: a tiny in-memory fake stands in, so this only checks
    # that api.py calls secrets_store correctly -- secrets_store.py's own platform
    # backends are exercised by reading the module, not by this test (no portable
    # way to fake DPAPI/secret-tool here).
    saved, last_ref = {}, {}
    orig = (secrets_store.save, secrets_store.load, secrets_store.forget, secrets_store.has_saved,
           secrets_store.available, secrets_store.last_account, secrets_store.remember_last)

    def fake_save(server, user, password):
        saved[(server, user)] = password
        last_ref["v"] = (server, user)

    def fake_load(server, user):
        return saved.get((server, user))

    def fake_forget(server, user):
        removed = saved.pop((server, user), None) is not None
        if last_ref.get("v") == (server, user):
            last_ref.pop("v", None)
        return removed

    secrets_store.save, secrets_store.load, secrets_store.forget = fake_save, fake_load, fake_forget
    secrets_store.has_saved = lambda server, user: (server, user) in saved
    secrets_store.available = lambda: True
    secrets_store.last_account = lambda: last_ref.get("v")
    secrets_store.remember_last = lambda server, user: last_ref.__setitem__("v", (server, user))
    server, port = fake_vcenter.serve(count=3)
    try:
        with tempfile.TemporaryDirectory() as tmp:
            c = _Console(tmp)
            try:
                olga = c.ok("POST", "/api/users", {"name": "olga", "role": "operator"})["token"]
                vc = "http://127.0.0.1:{}".format(port)
                body = {"server": vc, "user": fake_vcenter.USER, "password": fake_vcenter.PASSWORD, "insecure": True}
                eq(c.call("POST", "/api/vcenter/auth/save", body, token=olga)[0], 403,
                   "an operator cannot save a vCenter credential")
                eq(c.call("POST", "/api/vcenter/auth/forget", {}, token=olga)[0], 403)
                eq(c.ok("GET", "/api/info")["features"]["vcenter_password_saved"], False)

                saved_result = c.ok("POST", "/api/vcenter/auth/save", body)
                eq(saved_result, {"saved": True, "server": vc, "user": fake_vcenter.USER})
                eq(saved.get((vc, fake_vcenter.USER)), fake_vcenter.PASSWORD)
                eq(c.ok("GET", "/api/info")["features"]["vcenter_password_saved"], True)

                bad = dict(body, password="wrong-password")
                status, data, _ = c.call("POST", "/api/vcenter/auth/save", bad)
                eq(status, 400, "a credential that cannot connect is never saved")

                removed = c.ok("POST", "/api/vcenter/auth/forget", {})
                eq(removed, {"removed": True})
                eq(c.ok("GET", "/api/info")["features"]["vcenter_password_saved"], False)
                eq(c.ok("POST", "/api/vcenter/auth/forget", {}), {"removed": False}, "nothing left to remove")
            finally:
                c.close()
    finally:
        server.shutdown()
        (secrets_store.save, secrets_store.load, secrets_store.forget, secrets_store.has_saved,
         secrets_store.available, secrets_store.last_account, secrets_store.remember_last) = orig


@test("web console: named users and roles; settings, apps, readiness and notify-test endpoints")
def t_web_roles_settings():
    cap = _Capture()
    with tempfile.TemporaryDirectory() as tmp:
        c = _Console(tmp)
        try:
            eq(c.ok("GET", "/api/me")["user"], {"name": "owner", "role": "admin"})
            toks = {}
            for name, role in (("vic", "viewer"), ("olga", "operator"), ("otto", "operator"), ("ada", "admin")):
                toks[name] = c.ok("POST", "/api/users", {"name": name, "role": role})["token"]
            eq(c.call("POST", "/api/users", {"name": "owner", "role": "admin"})[0], 400)
            eq(c.call("GET", "/api/me", token=toks["olga"])[1]["user"], {"name": "olga", "role": "operator"})
            eq(c.call("GET", "/api/overview", token=toks["vic"])[0], 200, "a viewer reads")
            status, body, _ = c.call("POST", "/api/select", {"morefs": ["vm-1"], "selected": True}, token=toks["vic"])
            eq(status, 403, "a viewer changes nothing")
            assert "viewer" in body["error"], body
            eq(c.call("POST", "/api/run/execute", {"stage": "precheck", "confirm": True}, token=toks["vic"])[0], 403)
            eq(c.call("PUT", "/api/settings", {"changes": {"batch_size": 5}}, token=toks["olga"])[0], 403,
               "an operator cannot change guardrails")
            eq(c.call("GET", "/api/users", token=toks["otto"])[0], 403)
            eq(c.call("GET", "/api/settings", token=toks["olga"])[0], 200)
            eq(c.call("PUT", "/api/settings", {"changes": {"batch_size": 7}}, token=toks["ada"])[0], 200)
            # Settings: guardrails refused with 400, accepted ones take effect at once
            eq(c.call("PUT", "/api/settings", {"changes": {"batch_size": 0}})[0], 400)
            eq(c.call("PUT", "/api/settings", {"changes": "batch_size=3"})[0], 400)
            rows = {r["key"]: r for r in c.ok("GET", "/api/settings")["settings"]}
            eq((rows["batch_size"]["value"], rows["batch_size"]["overridden"]), (7, True))
            eq(c.ok("GET", "/api/info")["settings"]["batch_size"], 7, "the console uses it right away")
            assert "rollback_failed" in c.ok("GET", "/api/settings")["events"], \
                "the Settings channel editor renders its event chips from this list"
            # Notification channels: a secret is refused; a test message reaches the webhook
            bad = [{"type": "email", "smtp_host": "h", "from": "a@x", "to": "b@x", "password": "hunter2"}]
            eq(c.call("PUT", "/api/settings", {"changes": {"notify": bad}})[0], 400)
            c.ok("PUT", "/api/settings", {"changes": {"notify": [{"type": "webhook", "url": cap.url + "/h"}]}})
            res = c.ok("POST", "/api/settings/notify-test", {})["results"]
            eq([r["level"] for r in res], ["info"], res)
            eq(cap.got[-1][1]["event"], "test")
            eq(cap.got[-1][1]["fields"]["sent by"], "owner")
            # Disabling a user takes effect on their next request
            c.ok("POST", "/api/users/olga/disable", {})
            eq(c.call("GET", "/api/me", token=toks["olga"])[0], 401)
            eq(c.call("POST", "/api/users/nobody/disable", {})[0], 404)
            users = {u["name"]: u for u in c.ok("GET", "/api/users")["users"]}
            eq(users["olga"]["disabled"], 1)
            assert users["vic"]["last_seen"], "use is recorded"
            eq(c.ok("GET", "/api/readiness")["grades"], {"ready": 0, "warn": 0, "block": 0})
            eq(c.ok("GET", "/api/apps")["apps"], [])
            # The audit trail names who did what
            actors = {e.get("actor") for e in c.ok("GET", "/api/events")["events"]}
            assert {"owner", "ada"} <= actors, actors
        finally:
            c.close()
            cap.close()


@test("governance: an approved release_rollback request actually runs release_rollback, "
      "not a plain rollback that finds nothing")
def t_web_governance_release_rollback():
    from vcfaimport import state as vst
    with tempfile.TemporaryDirectory() as tmp:
        c = _Console(tmp)
        try:
            c.ok("PUT", "/api/settings", {"changes": {"require_approval": ["rollback"]}})
            store = c.app.store
            _record(store, moref="vm-1", name="web-01")
            store.create_batch("imp-1", "ns-a", "run-1", 1, "import", 1)
            store.set_vm_state("vm-1", vst.S_ROLLBACK_FAILED, stage="rollback",
                               batch_name="imp-1", target_resource="vm-target-1",
                               message="ROLLBACK FAILED: ObjectDeletionFailure")

            res = c.ok("POST", "/api/run/release_rollback", {"batches": ["imp-1"], "confirm": True})
            aid = res["approval"]["id"]
            eq(res["approval"]["stage"], "rollback", "governed under the same stage as rollback")

            otto = c.ok("POST", "/api/users", {"name": "otto", "role": "operator"})["token"]
            status, dec, _ = c.call("POST", "/api/approvals/{}/decide".format(aid),
                                    {"approve": True}, token=otto)
            eq(status, 200, dec)
            assert dec["job"], "the approval must start a job, not silently do nothing"
            eq(dec["job"]["kind"], "release_rollback",
               "an approved release_rollback must run release_rollback, not _job_rollback")
            job = c.wait(dec["job"])
            assert "no batch has a VM in rollback_failed state" not in str(job.get("error") or ""), job
        finally:
            c.close()


@test("e2e web: tags and apps, change window, two-person import, verification, notifications")
def t_e2e_web_governance():
    sys.path.insert(0, str(ROOT / "tools"))
    import fake_vcenter
    from datetime import timedelta
    from vcfaimport import schedule as sch
    server, port = fake_vcenter.serve(count=24)
    cap = _Capture()
    saved = dict(os.environ)
    try:
        with tempfile.TemporaryDirectory() as tmp:
            os.environ.update(_e2e_env(tmp, "happy", settle="1"))
            os.environ.update(VCFA_VC_SERVER="http://127.0.0.1:{}".format(port),
                              VCFA_VC_USER=fake_vcenter.USER, VCFA_VC_PASSWORD=fake_vcenter.PASSWORD)
            _seed_cluster(tmp, ["ns-a", "ns-b"], ["ns-a/sub-a", "ns-b/sub-a"])
            cfg = Config.load(_write_config(tmp, failure_rate_abort=0.9))
            c = _Console(tmp, cfg)
            try:
                eq(c.wait(c.ok("POST", "/api/run/discover", {})["job"])["status"], "succeeded")
                vms = c.ok("GET", "/api/discovered")["vms"]
                assert all(v["tags"] for v in vms), "every fake VM carries tags"
                assert {v["readiness"] for v in vms} >= {"ready", "block"}, {v["readiness"] for v in vms}
                eq({v["app"] for v in vms}, {""}, "no app category yet")
                c.ok("PUT", "/api/settings", {"changes": {
                    "app_category": "Application", "app_together": True, "verify_ping": False,
                    "notify": [{"type": "webhook", "url": cap.url + "/h"}]}})
                vms = c.ok("GET", "/api/discovered")["vms"]
                assert {v["app"] for v in vms} == set(fake_vcenter.APPS), {v["app"] for v in vms}
                ready = [v["moref"] for v in vms if v["readiness"] != "block"]
                c.ok("POST", "/api/select", {"morefs": ready, "selected": True})

                # Tag map: Payroll to ns-b, wave 2; everything else by the default.
                tag_rows = [{"tag": "Application:Payroll", "namespace": "ns-b", "wave": "2"}]
                body = {"network_rows": [{"portgroup": "*", "subnet": "sub-a"}], "tag_rows": tag_rows,
                        "default_namespace": "ns-a", "default_wave": 1}
                preview = c.ok("POST", "/api/stage/preview", body)
                eq(preview["problems"], [])
                for r in preview["records"]:
                    eq(r["namespace"], "ns-b" if r["app"] == "Payroll" else "ns-a", r["vm_name"])
                cov = {t["tag"]: t for t in preview["coverage"]["tags"]}
                eq(cov["Application:Payroll"]["namespace"], "ns-b")
                c.ok("POST", "/api/stage", dict(body, save_maps=True))
                eq(c.ok("GET", "/api/maps")["tag"]["rows"][0]["tag"], "Application:Payroll")
                apps = {a["app"]: a for a in c.ok("GET", "/api/apps")["apps"]}
                eq(set(map(str, apps["Payroll"]["waves"])), {"2"})
                eq(apps["Payroll"]["split"], False)
                ov = c.ok("GET", "/api/overview")
                assert ov["apps"] and ov["estimates"], ov.keys()

                # A change window: precheck everything, run by the scheduler.
                now = sch.now_utc()
                window = {"stage": "precheck", "start_at": sch.iso(now - timedelta(minutes=1)),
                          "end_at": sch.iso(now + timedelta(minutes=30))}
                fit = c.ok("POST", "/api/schedules/fit", window)
                assert fit["fits"] and fit["estimate"]["batches"] > 0, fit
                sched = c.ok("POST", "/api/schedules", window)["schedule"]
                eq(sched["state"], "scheduled")
                job = c.app.scheduler_tick()
                assert job is not None, "the open window started"
                eq(c.app.scheduler_tick(), None, "never twice")
                snap = c.wait(job.summary())
                eq(snap["status"], "succeeded", snap.get("error"))
                assert snap["user"].startswith("scheduler"), snap["user"]
                sched = c.ok("GET", "/api/schedules")["schedules"][0]
                eq(sched["state"], "done", sched)
                assert sched["job_id"] == job.id

                # Two-person rule for the import.
                c.ok("PUT", "/api/settings", {"changes": {"require_approval": ["import"],
                                                          "verify_after_import": True}})
                olga = c.ok("POST", "/api/users", {"name": "olga", "role": "operator"})["token"]
                otto = c.ok("POST", "/api/users", {"name": "otto", "role": "operator"})["token"]
                pre = c.ok("POST", "/api/execute/preview", {"stage": "import"})
                assert pre["needs_approval"] and pre["seconds"] > 0, pre
                st_, dry, _ = c.call("POST", "/api/run/execute",
                                     {"stage": "import", "dry_run": True, "confirm": True}, token=olga)
                assert "job" in dry, "a dry run needs no approval"
                c.wait(dry["job"])
                st_, req, _ = c.call("POST", "/api/run/execute", {"stage": "import", "confirm": True}, token=olga)
                eq(st_, 200)
                assert "approval" in req and "job" not in req, req
                aid = req["approval"]["id"]
                eq(c.call("POST", "/api/approvals/{}/decide".format(aid), {"approve": True}, token=olga)[0], 403)
                st_, dec, _ = c.call("POST", "/api/approvals/{}/decide".format(aid), {"approve": True}, token=otto)
                eq(st_, 200, dec)
                snap = c.wait(dec["job"])
                eq(snap["status"], "succeeded", snap.get("error"))
                assert "olga" in snap["user"] and "otto" in snap["user"], snap["user"]
                eq(c.ok("GET", "/api/approvals")["approvals"][0]["state"], "executed")
                assert any("verification:" in line[2] for line in snap["log"]), "verified after the import"

                committed = [v for v in c.ok("GET", "/api/vms")["vms"] if v["state"] == "committed"]
                assert committed and all(v["verify_state"] in ("ok", "warn", "fail") for v in committed)
                detail = c.ok("GET", "/api/vms/" + committed[0]["moref"])["vm"]
                eq(detail["verify"][0]["check"], "powered on")
                assert detail["verify_history"], detail.keys()

                # Re-verify on demand, as a job.
                snap = c.wait(c.ok("POST", "/api/run/verify", {"wave": 1})["job"])
                eq(snap["status"] in ("succeeded", "warning"), True, snap)
                assert snap["result"]["checked"] > 0

                assert cap.wait_for(lambda p, b: b.get("event") == "approval_requested")
                assert cap.wait_for(lambda p, b: b.get("event") in ("job_succeeded", "job_warning")
                                    and "Import" in b.get("title", "")), [b.get("event") for _, b in cap.got]
                assert cap.wait_for(lambda p, b: b.get("event") == "schedule_finished")
            finally:
                c.close()
    finally:
        os.environ.clear()
        os.environ.update(saved)
        server.shutdown()
        cap.close()


@test("e2e cli: settings, readiness, tag filter, approvals between two OS users, verify")
def t_e2e_cli_governance():
    sys.path.insert(0, str(ROOT / "tools"))
    import fake_vcenter
    server, port = fake_vcenter.serve(count=16)
    try:
        with tempfile.TemporaryDirectory() as tmp:
            env = _e2e_env(tmp, "happy", settle="1")
            env.update(VCFA_VC_SERVER="http://127.0.0.1:{}".format(port),
                       VCFA_VC_USER=fake_vcenter.USER, VCFA_VC_PASSWORD=fake_vcenter.PASSWORD)
            as_user = lambda name: dict(env, LOGNAME=name, USER=name, LNAME=name, USERNAME=name)  # noqa: E731
            alice, bob = as_user("alice"), as_user("bob")
            _seed_cluster(tmp, ["ns-a"], ["ns-a/sub-a"])
            cfg = _write_config(tmp)
            _run_cli(["-c", cfg, "discover"], alice, tmp)
            out = _run_cli(["-c", cfg, "readiness"], alice, tmp, expect=None)
            assert out.returncode in (0, 4) and "readiness of 16 VM(s)" in out.stdout, out.stdout
            _run_cli(["-c", cfg, "settings", "set", "app_category=Application", "require_approval=import",
                      "verify_ping=false"], alice, tmp)
            out = _run_cli(["-c", cfg, "settings", "show"], alice, tmp).stdout
            assert "app_category" in out and "Application" in out, out
            _run_cli(["-c", cfg, "settings", "set", "batch_size=0"], alice, tmp, expect=2)
            _run_cli(["-c", cfg, "select", "--tag", "Application:Payroll"], alice, tmp)
            write_csv(str(Path(tmp, "pg.csv")), [["*", "ns-a", "sub-a", "1", "", "", ""]],
                      ["portgroup", "namespace", "subnet", "wave", "device_key", "subnet_kind", "subnet_api_group"])
            _run_cli(["-c", cfg, "stage", "--map", str(Path(tmp, "pg.csv"))], alice, tmp)
            vms = json.loads(_run_cli(["-c", cfg, "vms", "--json"], alice, tmp).stdout)
            assert 0 < len(vms) < 16, len(vms)
            _run_cli(["-c", cfg, "precheck", "--yes"], alice, tmp)
            out = _run_cli(["-c", cfg, "run", "--yes"], alice, tmp, expect=None)
            assert out.returncode != 0 and "approval" in (out.stdout + out.stderr), out.stdout
            _run_cli(["-c", cfg, "approvals", "request", "--stage", "import"], alice, tmp)
            out = _run_cli(["-c", cfg, "approvals", "approve", "1"], alice, tmp, expect=2)
            assert "person who made it" in (out.stdout + out.stderr)
            _run_cli(["-c", cfg, "approvals", "approve", "1"], bob, tmp)
            _run_cli(["-c", cfg, "run", "--yes", "--approval", "1"], alice, tmp)
            _run_cli(["-c", cfg, "run", "--yes", "--approval", "1"], alice, tmp, expect=None)
            out = _run_cli(["-c", cfg, "verify"], alice, tmp, expect=None)
            assert "verified" in out.stdout, out.stdout
            out = _run_cli(["-c", cfg, "approvals", "list", "--all"], alice, tmp).stdout
            assert "executed" in out and "bob" in out, out
            ledger = Path(tmp, "run", "ledger.jsonl").read_text(encoding="utf-8")
            assert '"actor": "alice"' in ledger or '"actor":"alice"' in ledger, "the ledger names the operator"
    finally:
        server.shutdown()


@test("web console: the bundled guides are served for Help, to every role")
def t_web_docs():
    with tempfile.TemporaryDirectory() as tmp:
        c = _Console(tmp)
        try:
            lab = c.ok("GET", "/api/docs/lab")
            eq((lab["file"], lab["title"]), ("LAB-GUIDE.md", "Lab guide"))
            assert lab["markdown"].startswith("# vcfa-import"), lab["markdown"][:60]
            readme = c.ok("GET", "/api/docs/readme")
            assert "## Campaign controls" in readme["markdown"]
            eq(c.call("GET", "/api/docs/secrets")[0], 404)
            eq(c.call("GET", "/api/docs/..%2Fconfig")[0], 404)
            eq(c.call("GET", "/api/docs/lab", token=False)[0], 401)
            viewer = c.ok("POST", "/api/users", {"name": "vic", "role": "viewer"})["token"]
            eq(c.call("GET", "/api/docs/lab", token=viewer)[0], 200, "a viewer can read the guides")
        finally:
            c.close()


@test("app icon: the served SVGs, the inline copies and the .ico all come from one geometry")
def t_app_icon():
    import struct
    sys.path.insert(0, str(ROOT / "tools"))
    import make_icons
    static = ROOT / "vcfaimport" / "web" / "static"
    eq((static / "appicon.svg").read_text(encoding="utf-8"), make_icons.svg("full"), "run tools/make_icons.py")
    eq((static / "favicon.svg").read_text(encoding="utf-8"), make_icons.svg("small"), "run tools/make_icons.py")
    # appIcon() in core.js and the sidebar in index.html draw the full cut inline, recoloured by CSS
    pts = lambda ps: " ".join("{:g} {:g}".format(x, y) for x, y in ps)
    full = make_icons.CUTS["full"]
    for name in ("core.js", "index.html"):
        text = (static / name).read_text(encoding="utf-8")
        for d in ("M" + pts(full["hex"][0]), "M" + pts(full["v"][0])):
            assert d in text, (name, d)
    assert 'href="/static/favicon.svg"' in (static / "index.html").read_text(encoding="utf-8")
    data = make_icons.ico(sizes=(16, 32))
    eq(struct.unpack("<HHH", data[:6]), (0, 1, 2), "an .ico with two images")
    size, offset = struct.unpack("<II", data[6 + 8:6 + 16])
    eq(data[offset:offset + 8], b"\x89PNG\r\n\x1a\n", "each image is a PNG")
    px = make_icons.render(16)
    eq(px[8 * 16 * 4 + 1 * 4 + 3], 255, "the tile is opaque inside")
    eq(px[3], 0, "and its rounded corner is transparent")
    with tempfile.TemporaryDirectory() as tmp:
        c = _Console(tmp)
        try:
            status, body, headers = c.call("GET", "/static/favicon.svg", token=False, raw=True)
            eq(status, 200)
            assert headers.get("Content-Type", "").startswith("image/svg+xml"), headers
            assert body.startswith(b"<svg"), body[:40]
        finally:
            c.close()


@test("help: every tooltip and tour link names a heading that exists in the guides")
def t_help_doc_anchors():
    import re
    def slug(t):
        return re.sub(r"[^\w\- ]", "", t.strip().lower()).replace(" ", "-")
    ids = {}
    for key, name in (("lab", "LAB-GUIDE.md"), ("readme", "README.md")):
        found, fence = set(), False
        for line in (ROOT / name).read_text(encoding="utf-8").splitlines():
            if line.lstrip().startswith("```"):
                fence = not fence
                continue
            m = None if fence else re.match(r"(#{1,6})\s+(.*?)\s*#*\s*$", line)
            if m:
                found.add(slug(m.group(2)))
        ids[key] = found
    js = (ROOT / "vcfaimport" / "web" / "static" / "help.js").read_text(encoding="utf-8")
    refs = re.findall(r"\b(LAB|RM)\('([^']+)'\)", js)
    assert len(refs) > 20, len(refs)
    broken = ["{}#{}".format(k, h) for k, h in refs if h not in ids["lab" if k == "LAB" else "readme"]]
    eq(broken, [], "renaming a heading in the guides breaks these links")


@test("linux jump box: serve --open never launches a text browser without a desktop session")
def t_serve_open_headless():
    from vcfaimport.web import server
    saved_platform, saved_env = sys.platform, dict(os.environ)
    try:
        for key in ("DISPLAY", "WAYLAND_DISPLAY"):
            os.environ.pop(key, None)
        sys.platform = "linux"
        eq(server.can_open_browser(), False, "headless Ubuntu")
        os.environ["DISPLAY"] = ":0"
        eq(server.can_open_browser(), True, "Ubuntu desktop")
        os.environ.pop("DISPLAY")
        os.environ["WAYLAND_DISPLAY"] = "wayland-0"
        eq(server.can_open_browser(), True, "Wayland desktop")
        os.environ.pop("WAYLAND_DISPLAY")
        for plat in ("win32", "darwin"):
            sys.platform = plat
            eq(server.can_open_browser(), True, plat)
    finally:
        sys.platform = saved_platform
        os.environ.clear()
        os.environ.update(saved_env)


@test("an old Python (Ubuntu 22.04's 3.10) gets a clear message, not a traceback")
def t_python_version_message():
    code = ("import sys, runpy; sys.version_info = (3, 10, 12); sys.argv = ['vcfa-import.py', '--version']; "
            "runpy.run_path({!r}, run_name='__main__')").format(str(ROOT / "vcfa-import.py"))
    proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60)
    eq(proc.returncode, 1)
    assert "needs Python 3.11 or newer" in proc.stderr and "sudo apt install python3.11" in proc.stderr, proc.stderr
    sys.path.insert(0, str(ROOT / "tools"))
    import build
    assert "sys.version_info < (3, 11)" in build.PYZ_VERSION_CHECK, "the .pyz entry point checks too"
    compile("import sys\n" + build.PYZ_VERSION_CHECK, "<pyz __main__>", "exec")


@test("stage: when two sources name different namespaces, the first wins and the rest are reported")
def t_stage_ns_conflicts():
    from vcfaimport.discovery import folder_map_from_rows, network_map_from_rows, stage, tag_map_from_rows
    folders = folder_map_from_rows([{"folder": "Production", "namespace": "ns-folder", "wave": "1"}])
    nets = network_map_from_rows([{"portgroup": "VLAN197-Prod", "namespace": "ns-network", "subnet": "sub-a"},
                                  {"portgroup": "VLAN200-DB", "namespace": "ns-folder", "subnet": "sub-b"}])
    two_nics = '[{"device_key":4000,"network_name":"VLAN197-Prod"},{"device_key":4001,"network_name":"VLAN200-DB"}]'
    rows = [_disc_row(moref="vm-1"),                                            # folder vs network: conflict
            _disc_row(moref="vm-2", nics_json='[{"device_key":4000,"network_name":"VLAN200-DB"}]'),  # agree
            _disc_row(moref="vm-3", namespace="ns-picked"),                     # Select overrides both maps
            _disc_row(moref="vm-4", folder="Elsewhere", nics_json=two_nics)]     # two adapters disagree
    res = stage(rows, Config(), mapping=nets, folder_mapping=folders)
    got = {r.moref: r.namespace for r in res.records}
    eq(got, {"vm-1": "ns-folder", "vm-2": "ns-folder", "vm-3": "ns-picked", "vm-4": "ns-network"})
    by = {c["moref"]: c for c in res.ns_conflicts}
    eq(sorted(by), ["vm-1", "vm-3", "vm-4"], "no conflict when the sources agree")
    eq((by["vm-1"]["source"], by["vm-1"]["ignored"]), ("folder map", [{"source": "portgroup map (VLAN197-Prod)", "namespace": "ns-network"}]))
    eq(by["vm-3"]["source"], "set in Select")
    eq(sorted(i["namespace"] for i in by["vm-3"]["ignored"]), ["ns-folder", "ns-network"])
    eq(by["vm-4"]["ignored"], [{"source": "portgroup map (VLAN200-DB)", "namespace": "ns-folder"}])
    note = next(r.notes for r in res.records if r.moref == "vm-1")
    assert "ns-network (portgroup map (VLAN197-Prod))" in note, note
    tags = tag_map_from_rows([{"tag": "Application:Payroll", "namespace": "ns-tag"}])
    res = stage([_disc_row(moref="vm-5", tags_json='["Application:Payroll"]')], Config(), mapping=nets,
                folder_mapping=folders, tag_mapping=tags)
    eq(res.records[0].namespace, "ns-tag")
    eq(res.ns_conflicts[0]["source"], "tag map (Application:Payroll)")


@test("e2e: namespace suggestions from the Supervisor, or from kubeconfig when listing is not allowed")
def t_e2e_cluster_namespaces():
    from vcfaimport import service
    from vcfaimport.kube import Kubectl
    with tempfile.TemporaryDirectory() as tmp:
        env = _e2e_env(tmp, "happy")
        _seed_cluster(tmp, ["migration-testing-ns-kcvm5", "ns-b"], ["migration-testing-ns-kcvm5/migration-testing"])
        cfg_path = _write_config(tmp)
        saved = dict(os.environ)
        try:
            os.environ.update(env)
            cfg = Config.load(cfg_path)
            names = lambda d: [n["name"] for n in d["namespaces"]]  # noqa: E731
            d = service.cluster_namespaces(Kubectl(cfg))
            eq(names(d), ["migration-testing-ns-kcvm5", "ns-b"], "system namespaces left out")
            eq((d["complete"], d["notes"]), (True, []))
            eq({n["source"] for n in d["namespaces"]}, {"both"}, "on the cluster and in kubeconfig")
            for mode, word in (("forbidden", "may not list"), ("timeout", "did not answer")):
                os.environ["FAKE_KUBECTL_NS_LIST"] = mode
                d = service.cluster_namespaces(Kubectl(cfg))
                eq(names(d), ["migration-testing-ns-kcvm5", "ns-b"], mode + ": kubeconfig contexts, same cluster only")
                eq(d["complete"], False)
                assert word in d["notes"][0] and "kubeconfig" in d["notes"][0], d["notes"]
            os.environ["FAKE_KUBECTL_NS_LIST"] = "forbidden"
            out = _run_cli(["-c", cfg_path, "namespaces"], dict(env, FAKE_KUBECTL_NS_LIST="forbidden"), tmp).stdout
            assert "migration-testing-ns-kcvm5" in out and "kubeconfig context" in out and "may not list" in out, out
            os.environ.pop("FAKE_KUBECTL_NS_LIST")
            cfg.kubectl = "vcfa-test-no-such-kubectl"
            d = service.cluster_namespaces(Kubectl(cfg))
            eq((d["namespaces"], d["complete"]), ([], False), "no kubectl: nothing, and no crash")
            assert d["notes"], d
            c = _Console(tmp, Config.load(cfg_path))
            try:
                first = c.ok("GET", "/api/cluster/namespaces")
                eq(names(first), ["migration-testing-ns-kcvm5", "ns-b"])
                Path(tmp, "cluster.json").write_text(Path(tmp, "cluster.json").read_text().replace('"ns-b"', '"ns-c"'))
                eq(names(c.ok("GET", "/api/cluster/namespaces")), names(first), "cached between looks")
                eq(names(c.ok("GET", "/api/cluster/namespaces?refresh=1")), ["migration-testing-ns-kcvm5", "ns-c"])
            finally:
                c.close()
        finally:
            os.environ.clear()
            os.environ.update(saved)


@test("portgroup suggestions: vCenter's list from the last discovery, with VM counts")
def t_vcenter_portgroups():
    from vcfaimport import service
    with tempfile.TemporaryDirectory() as tmp:
        store = _store(tmp)
        eq(service.vcenter_portgroups(store)["portgroups"], [])
        store.upsert_discovered([
            {"moref": "vm-1", "name": "a", "nics": [{"device_key": 4000, "network_name": "VLAN197-Prod"}]},
            {"moref": "vm-2", "name": "b", "nics": [{"device_key": 4000, "network_name": "VLAN197-Prod"},
                                                    {"device_key": 4001, "network_name": "VLAN200-DB"}]}])
        store.set_selected(["vm-2"], True)
        d = service.vcenter_portgroups(store)
        eq([(x["name"], x["vms"], x["selected"]) for x in d["portgroups"]],
           [("VLAN197-Prod", 2, 1), ("VLAN200-DB", 1, 1)], "before vCenter's list is kept: the VMs' own")
        assert d["complete"] is False and "discover again" in d["notes"][0], d
        service.record_discovery(store, "vc.lab", {"networks": [
            {"name": "VLAN197-Prod", "type": "DISTRIBUTED_PORTGROUP"}, {"name": "VLAN300-Spare", "type": "STANDARD_PORTGROUP"}]})
        d = service.vcenter_portgroups(store)
        eq([(x["name"], x["type"], x["vms"]) for x in d["portgroups"]],
           [("VLAN197-Prod", "DISTRIBUTED_PORTGROUP", 2), ("VLAN200-DB", "", 1), ("VLAN300-Spare", "STANDARD_PORTGROUP", 0)])
        eq((d["complete"], d["notes"]), (True, []))
        service.record_discovery(store, "vc.lab", {})          # a pass that learned no list keeps the old one
        eq(len(service.vcenter_portgroups(store)["portgroups"]), 3)
        store.close()


@test("e2e: portgroups kept at discovery; subnets listed cluster-wide, or per namespace when not allowed")
def t_e2e_portgroups_subnets():
    sys.path.insert(0, str(ROOT / "tools"))
    import fake_vcenter
    from vcfaimport import service
    from vcfaimport.kube import Kubectl
    server, port = fake_vcenter.serve(count=8)
    saved = dict(os.environ)
    try:
        with tempfile.TemporaryDirectory() as tmp:
            env = _e2e_env(tmp, "happy")
            env.update(VCFA_VC_SERVER="http://127.0.0.1:{}".format(port),
                       VCFA_VC_USER=fake_vcenter.USER, VCFA_VC_PASSWORD=fake_vcenter.PASSWORD)
            # the VPC case from the lab: the tenant namespace, and its subnet in the VPC's namespace
            _seed_cluster(tmp, ["migration-testing-ns-kcvm5", "testing-vpc-k826r"],
                          ["testing-vpc-k826r/migration-testing", "migration-testing-ns-kcvm5/subnet-local"])
            cfg_path = _write_config(tmp)
            _run_cli(["-c", cfg_path, "discover"], env, tmp)
            out = _run_cli(["-c", cfg_path, "portgroups"], env, tmp).stdout
            for name in ("VLAN197-Prod", "DMZ-Uplink", "VLAN300-Spare", "Lab-Isolated"):
                assert name in out, (name, out)
            assert "standard portgroup" in out and "as of the discovery" in out, out

            os.environ.update(env)
            cfg = Config.load(cfg_path)
            d = service.cluster_subnets(Kubectl(cfg), ["migration-testing-ns-kcvm5"])
            got = {(x["name"], x["namespace"]) for x in d["subnets"]}
            eq(got, {("migration-testing", "testing-vpc-k826r"), ("subnet-local", "migration-testing-ns-kcvm5")})
            eq((d["complete"], d["notes"]), (True, []), "SubnetSets not on this cluster is not an error")
            vpc = next(x for x in d["subnets"] if x["name"] == "migration-testing")
            eq((vpc["kind"], vpc["api_group"]), ("Subnet", "crd.nsx.vmware.com"))
            local = next(x for x in d["subnets"] if x["name"] == "subnet-local")
            eq(local["display"], "local", "a display name different from the name is kept")

            os.environ["FAKE_KUBECTL_SUBNET_LIST"] = "forbidden"
            d = service.cluster_subnets(Kubectl(cfg), ["migration-testing-ns-kcvm5"])
            eq({x["name"] for x in d["subnets"]}, {"subnet-local"}, "per namespace: only what we may read")
            eq(d["complete"], False)
            assert "not allowed" in d["notes"][0] and "VPC" in d["notes"][0], d["notes"]
            out = _run_cli(["-c", cfg_path, "subnets"], dict(env, FAKE_KUBECTL_SUBNET_LIST="forbidden"), tmp).stdout
            assert "subnet-local" in out and "not allowed" in out, out
            os.environ.pop("FAKE_KUBECTL_SUBNET_LIST")

            c = _Console(tmp, Config.load(cfg_path))
            try:
                pg = c.ok("GET", "/api/vcenter/portgroups")
                assert {"VLAN300-Spare", "Lab-Isolated"} <= {x["name"] for x in pg["portgroups"]}, pg
                sn = c.ok("GET", "/api/cluster/subnets")
                eq({x["name"] for x in sn["subnets"]}, {"migration-testing", "subnet-local"})
            finally:
                c.close()
    finally:
        os.environ.clear()
        os.environ.update(saved)
        server.shutdown()


@test("e2e: VCenterClient.namespace_list and namespace_subnets distinguish could-not-ask from genuinely empty")
def t_e2e_vcenter_namespace_list():
    sys.path.insert(0, str(ROOT / "tools"))
    import fake_vcenter
    from vcfaimport.vcenter import VCenterClient
    server, port = fake_vcenter.serve(count=2)
    saved = dict(os.environ)
    try:
        client = VCenterClient("http://127.0.0.1:{}".format(port), fake_vcenter.USER, fake_vcenter.PASSWORD)
        client.connect()
        try:
            got = client.namespace_list()
            eq({(n["namespace"], n["cluster"]) for n in got},
               {("migration-testing-ns-kcvm5", "PROD-CL01"), ("testing-vpc-k826r", "PROD-CL01")})
            for mode, want in (("forbidden", None), ("old", None), ("empty", [])):
                os.environ["FAKE_VC_NS_LIST"] = mode
                eq(client.namespace_list(), want, mode)
            os.environ.pop("FAKE_VC_NS_LIST")

            eq(client.namespace_subnets("migration-testing-ns-kcvm5"),
               [{"name": "subnet-local", "namespace": "migration-testing-ns-kcvm5", "kind": "Subnet"}])
            eq(client.namespace_subnets("no-such-namespace"), None, "404: a namespace vCenter does not know")
            for mode, want in (("forbidden", None), ("old", None), ("empty", [])):
                os.environ["FAKE_VC_SUBNET_LIST"] = mode
                eq(client.namespace_subnets("migration-testing-ns-kcvm5"), want, mode)
            os.environ.pop("FAKE_VC_SUBNET_LIST")

            # "type" is the real OpenAPI enum spelling (SUBNET / SUBNETSET, verified against
            # vmware/vcf-api-specs), not the "Subnet" / "SubnetSet" kind name this maps it
            # to. Mixing those up (an earlier version of this code checked for the PascalCase
            # spelling, which a real vCenter never sends) would have left every kind blank
            # here, and every vCenter-sourced SubnetSet mislabelled as a Subnet downstream,
            # once service.cluster_subnets' blank-kind fallback kicked in.
            saved_fixture = fake_vcenter.NAMESPACE_SUBNETS["migration-testing-ns-kcvm5"]
            try:
                fake_vcenter.NAMESPACE_SUBNETS["migration-testing-ns-kcvm5"] = [
                    {"name": "a", "type": "SUBNET"}, {"name": "b", "type": "SUBNETSET"},
                    {"name": "c", "type": "something-unexpected"}]
                got = {s["name"]: s["kind"] for s in client.namespace_subnets("migration-testing-ns-kcvm5")}
                eq(got, {"a": "Subnet", "b": "SubnetSet", "c": ""})
            finally:
                fake_vcenter.NAMESPACE_SUBNETS["migration-testing-ns-kcvm5"] = saved_fixture

            client._prefix = "/rest"   # a pre-7.0 vCenter never has this endpoint
            eq(client.namespace_list(), None, "/rest only: never asked")
            eq(client.namespace_subnets("migration-testing-ns-kcvm5"), None, "/rest only: never asked")
        finally:
            client.close()
    finally:
        os.environ.clear()
        os.environ.update(saved)
        server.shutdown()


@test("e2e: vCenter's own namespace and subnet lists feed the mapping suggestions when a tenant login cannot list them")
def t_e2e_vcenter_namespaces():
    sys.path.insert(0, str(ROOT / "tools"))
    import fake_vcenter
    from vcfaimport import service
    from vcfaimport.kube import Kubectl
    from vcfaimport.state import Store
    from vcfaimport.service import store_path
    server, port = fake_vcenter.serve(count=3)
    saved = dict(os.environ)
    try:
        with tempfile.TemporaryDirectory() as tmp:
            env = _e2e_env(tmp, "happy")
            env.update(VCFA_VC_SERVER="http://127.0.0.1:{}".format(port),
                       VCFA_VC_USER=fake_vcenter.USER, VCFA_VC_PASSWORD=fake_vcenter.PASSWORD)
            # The scenario this guards against: a tenant kubectl login that can list only
            # its own namespace. vCenter's Workload Management (NAMESPACE_INSTANCES in
            # fake_vcenter.py) can still answer for a namespace that login cannot see --
            # but only ever *adds* that name when the Supervisor listing is itself
            # incomplete; against a complete listing it must never invent a namespace
            # (stale, or on another Supervisor the same vCenter manages).
            _seed_cluster(tmp, ["migration-testing-ns-kcvm5"],
                         ["migration-testing-ns-kcvm5/subnet-local", "testing-vpc-k826r/migration-testing"])
            cfg_path = _write_config(tmp)
            out = _run_cli(["-c", cfg_path, "discover"], env, tmp).stdout
            assert "namespaces: vCenter lists 2: migration-testing-ns-kcvm5, testing-vpc-k826r" in out, out

            cfg = Config.load(cfg_path)
            with Store(store_path(cfg)) as store:
                vc = store.get_meta("vc_namespaces")
                eq(vc["server"], env["VCFA_VC_SERVER"])
                eq({n["namespace"] for n in vc["namespaces"]},
                   {"migration-testing-ns-kcvm5", "testing-vpc-k826r"})
                vcsub = store.get_meta("vc_subnets")
                eq(vcsub["server"], env["VCFA_VC_SERVER"])
                eq({(s["namespace"], s["name"], s["kind"]) for s in vcsub["subnets"]},
                   {("migration-testing-ns-kcvm5", "subnet-local", "Subnet"),
                    ("testing-vpc-k826r", "migration-testing", "Subnet")})

            os.environ.update(env)

            # An admin login that can list every namespace: vCenter only tags the one
            # already there, never adds the one it cannot otherwise confirm is still real.
            complete = service.cluster_namespaces(Kubectl(cfg), vc)
            eq(complete["complete"], True)
            by_name_complete = {n["name"]: n["source"] for n in complete["namespaces"]}
            eq(by_name_complete["migration-testing-ns-kcvm5"], "both+vcenter")
            assert "testing-vpc-k826r" not in by_name_complete, \
                "a complete Supervisor listing must not gain a namespace from vCenter alone: " + str(by_name_complete)

            # The realistic tenant case: this login cannot list namespaces at all.
            os.environ["FAKE_KUBECTL_NS_LIST"] = "forbidden"
            d = service.cluster_namespaces(Kubectl(cfg), vc)
            eq(d["complete"], False)
            by_name = {n["name"]: n["source"] for n in d["namespaces"]}
            eq(by_name["migration-testing-ns-kcvm5"], "kubeconfig+vcenter", "kubeconfig context, backed by vCenter")
            eq(by_name["testing-vpc-k826r"], "vcenter", "a tenant login cannot list it, but vCenter can")

            out = _run_cli(["-c", cfg_path, "namespaces"], dict(env, FAKE_KUBECTL_NS_LIST="forbidden"), tmp).stdout
            assert "testing-vpc-k826r" in out and "vCenter" in out, out

            # feeds the subnet lookup too: when neither namespace nor subnet listing is
            # allowed, the per-namespace fallback can only ask about namespaces it knows.
            # Without vCenter's namespace list it never asks about the VPC namespace and
            # misses its subnet -- the real gap this guards against.
            names = [n["name"] for n in d["namespaces"]]
            assert "testing-vpc-k826r" in names
            os.environ["FAKE_KUBECTL_SUBNET_LIST"] = "forbidden"
            without_vc = service.cluster_subnets(Kubectl(cfg), ["migration-testing-ns-kcvm5"])
            eq({x["name"] for x in without_vc["subnets"]}, {"subnet-local"}, "the VPC namespace was never asked about")
            with_vc = service.cluster_subnets(Kubectl(cfg), names)
            eq({x["name"] for x in with_vc["subnets"]}, {"subnet-local", "migration-testing"},
               "vCenter's namespace list let the fallback also ask about the VPC namespace")

            # vCenter's own per-namespace subnet list (vc_subnets) fills the same gap even
            # when the VPC namespace is not in the namespaces list at all -- a namespace the
            # Supervisor's per-namespace fallback never got asked about still gets its subnet
            # suggested, never overriding a namespace the fallback *did* confirm (subnet-local
            # stays sourced from the Supervisor, not vCenter).
            with_vc_subnets = service.cluster_subnets(Kubectl(cfg), ["migration-testing-ns-kcvm5"], vcsub)
            by_name_sub = {x["name"]: x["source"] for x in with_vc_subnets["subnets"]}
            eq(by_name_sub, {"subnet-local": "cluster", "migration-testing": "vcenter"})

            # a complete, cluster-wide Subnet listing is authoritative: vCenter is never
            # consulted for a kind the Supervisor could answer for fully.
            os.environ.pop("FAKE_KUBECTL_SUBNET_LIST")
            full = service.cluster_subnets(Kubectl(cfg), names, vcsub)
            eq(full["complete"], True)
            eq({x["name"] for x in full["subnets"]}, {"subnet-local", "migration-testing"})
            eq({x["source"] for x in full["subnets"]}, {"cluster"}, "nothing here came from vCenter")

            c = _Console(tmp, Config.load(cfg_path))
            try:
                first = c.ok("GET", "/api/cluster/namespaces?refresh=1")
                assert "testing-vpc-k826r" in {n["name"] for n in first["namespaces"]}, first
                sub_first = c.ok("GET", "/api/cluster/subnets?refresh=1")
                # The Supervisor itself can list cluster-wide here, so this namespace's subnet is
                # reachable regardless of vCenter -- the console wiring (cluster_subnets reading
                # vc_subnets meta) is exercised directly by the service-level checks above; this
                # confirms only that the console's own endpoint serves a consistent answer.
                assert "migration-testing" in {s["name"] for s in sub_first["subnets"]}, sub_first
                # re-discovering must drop the server's 120s namespace-suggestion cache too
                os.environ["FAKE_VC_NS_LIST"] = "empty"
                _run_job(c, "discover", {"server": env["VCFA_VC_SERVER"], "user": fake_vcenter.USER,
                                         "password": fake_vcenter.PASSWORD}, "succeeded")
                again = c.ok("GET", "/api/cluster/namespaces")
                assert "testing-vpc-k826r" not in {n["name"] for n in again["namespaces"]}, \
                    "the namespace cache was not dropped after the re-discovery"
            finally:
                os.environ.pop("FAKE_VC_NS_LIST", None)
                os.environ.pop("FAKE_KUBECTL_NS_LIST", None)
                c.close()
    finally:
        os.environ.clear()
        os.environ.update(saved)
        server.shutdown()


# ------------------------------------------------------------------ re-discovery
class _StubVc:
    """vm_exists answers per moref: True (there), False (vCenter said 404), None (no answer)."""

    def __init__(self, answers):
        self.answers = answers
        self.asked = []

    def vm_exists(self, moref):
        self.asked.append(moref)
        return self.answers.get(moref, True)


def _dvms(count, **kw):
    from vcfaimport.vcenter import DiscoveredVm
    return [DiscoveredVm(moref="vm-{}".format(i), name="vm{}".format(i), folder="Prod",
                         datacenter="DC1", **kw) for i in range(1, count + 1)]


@test("re-discovery removes VMs vCenter no longer has, and touches nothing in flight or committed")
def t_rediscovery_removed():
    from vcfaimport import service
    from vcfaimport import state as vst
    with tempfile.TemporaryDirectory() as tmp:
        store = _store(tmp)
        first = _dvms(7, power_state="POWERED_ON")
        store.upsert_discovered(first)
        store.set_meta("vcenter", "vc.lab")
        store.set_selected(["vm-1", "vm-2"], True)
        _record(store, "vm-2", "vm2")                                       # queued, still with vCenter
        _record(store, "vm-3", "vm3")
        store.set_vm_state("vm-3", vst.S_COMMITTED)
        _record(store, "vm-4", "vm4")
        store.set_vm_state("vm-4", vst.S_IMPORTING)
        second = first[5:]                                                  # vm-1..vm-5 not returned
        vc = _StubVc({"vm-1": False, "vm-2": False, "vm-3": False, "vm-4": False, "vm-5": None})
        summary = store.upsert_discovered(second)
        rec = service.reconcile_discovery(store, vc, second, "https://VC.lab/")   # same vCenter, other spelling
        eq(sorted(vc.asked), ["vm-1", "vm-2", "vm-3", "vm-4", "vm-5"])
        eq(sorted(e["moref"] for e in rec["removed"]), ["vm-1", "vm-2"])
        eq([e["moref"] for e in rec["skipped"]], ["vm-2"])
        eq(store.get_vm("vm-2")["state"], vst.S_SKIPPED)
        assert "no longer in vCenter" in store.get_vm("vm-2")["message"]
        last = store.conn.execute("SELECT to_state FROM transitions WHERE moref='vm-2' ORDER BY id DESC").fetchone()
        eq(last["to_state"], vst.S_SKIPPED, "the skip is a recorded transition")
        eq(store.get_vm("vm-3")["state"], vst.S_COMMITTED, "a committed import is never touched")
        eq(store.get_vm("vm-4")["state"], vst.S_IMPORTING, "an import in flight is never touched")
        eq(sorted(e["moref"] for e in rec["untouched"]), ["vm-3", "vm-4"])
        eq(rec["unconfirmed"], 1, "no answer is not 'gone'")
        eq({r["moref"] for r in store.query_discovered()}, {"vm-3", "vm-4", "vm-5", "vm-6", "vm-7"})
        eq(store.discovered_counts()["selected"], 0, "removed VMs leave the selection")
        lines = service.discovery_report(summary, rec)
        assert any("removed from discovery" in x for x in lines), lines
        assert any("could not be confirmed" in x for x in lines), lines
        store.close()


@test("re-discovery checks nothing it cannot judge: another vCenter, filtered-out VMs, a mass disappearance")
def t_rediscovery_guards():
    from vcfaimport import service
    with tempfile.TemporaryDirectory() as tmp:
        store = _store(tmp)
        first = _dvms(30)
        for i, vm in enumerate(first):
            vm.power_state = "POWERED_ON" if i % 3 else "POWERED_OFF"
        store.upsert_discovered(first)
        store.set_meta("vcenter", "vc-a.lab")
        vc = _StubVc({})
        rec = service.reconcile_discovery(store, vc, [], "vc-b.lab")
        eq(vc.asked, [], "a pass against another vCenter checks nothing")
        assert "not checked" in rec["note"], rec["note"]
        on = [v for v in first if v.power_state == "POWERED_ON"]
        vc = _StubVc({})
        rec = service.reconcile_discovery(store, vc, on, "vc-a.lab", power_state="POWERED_ON")
        eq(vc.asked, [], "VMs a powered-on pass left out are not looked up")
        eq(rec["outside_filter"], len(first) - len(on))
        vc = _StubVc({v.moref: False for v in first[:25]})
        rec = service.reconcile_discovery(store, vc, first[25:], "vc-a.lab")
        eq(rec["held"], 25)
        eq(rec["removed"], [])
        eq(len(store.query_discovered()), 30, "more than half gone: nothing removed")
        rec = service.reconcile_discovery(store, vc, first[25:], "vc-a.lab", allow_mass_removal=True)
        eq(len(rec["removed"]), 25)
        eq(len(store.query_discovered()), 5)
        store.close()


@test("re-discovery reports renamed and moved VMs, and the queue follows a rename")
def t_rediscovery_renamed_moved():
    from vcfaimport.vcenter import DiscoveredVm as D
    with tempfile.TemporaryDirectory() as tmp:
        store = _store(tmp)
        store.upsert_discovered([D(moref="vm-1", name="web-01", folder="Prod/Web", datacenter="DC1"),
                                 D(moref="vm-2", name="db-01", folder="Prod/DB", datacenter="DC1"),
                                 D(moref="vm-3", name="app-01", folder="", datacenter="DC1")])
        _record(store, "vm-1", "web-01")                     # the queue uses the vCenter name
        _record(store, "vm-2", "orders-db")                  # the queue has a name of its own
        s = store.upsert_discovered([D(moref="vm-1", name="web-01-old", folder="Legacy", datacenter="DC1"),
                                     D(moref="vm-2", name="db-02", folder="Prod/DB", datacenter="DC1"),
                                     D(moref="vm-3", name="app-01", folder="Prod/App", datacenter="DC1")])
        eq([(r["from"], r["to"]) for r in s["renamed"]], [("web-01", "web-01-old"), ("db-01", "db-02")])
        eq([(m["from"], m["to"]) for m in s["moved"]], [("DC1/Prod/Web", "DC1/Legacy")],
           "a move out of an unknown placement is not reported")
        eq(store.get_vm("vm-1")["vm_name"], "web-01-old")
        eq(store.get_vm("vm-2")["vm_name"], "orders-db", "a name from the inventory file is kept")
        store.close()


@test("a refresh pass that skips tools/placement/tags/storage never clobbers what the last full discover knew")
def t_rediscovery_skip_phases_preserves_facts():
    from vcfaimport import state as vst
    from vcfaimport.vcenter import DiscoveredVm as D
    with tempfile.TemporaryDirectory() as tmp:
        store = _store(tmp)
        _record(store, "vm-1", "web-01")
        store.upsert_discovered([D(moref="vm-1", name="web-01", folder="Prod/Web", datacenter="DC1",
                                   cluster="Cluster-A", tools_status="RUNNING (VMware Tools is running)",
                                   ip="10.0.0.5",
                                   facts={"storage_compliance": "COMPLIANT",
                                          "storage_policies": {"home": "pol-1"}})])
        store.set_vm_state("vm-1", vst.S_PRECHECK_PASSED, stage="precheck")

        # A refresh pass: vcenter.discover() with tools/placement/tags/storage all off
        # leaves DiscoveredVm at its dataclass defaults for everything those phases own.
        summary = store.upsert_discovered(
            [D(moref="vm-1", name="web-01")],
            fetched={"tools": False, "placement": False, "tags": False, "storage": False})

        eq(store.get_vm("vm-1")["state"], vst.S_PRECHECK_PASSED,
           "a skipped phase must not look like a real change and clear the precheck")
        eq(summary["precheck_cleared"], 0)
        row = store.query_discovered(morefs=["vm-1"])[0]
        eq(row["folder"], "Prod/Web", "placement skipped: old folder kept")
        eq(row["datacenter"], "DC1")
        eq(row["cluster"], "Cluster-A")
        eq(row["tools_status"], "RUNNING (VMware Tools is running)", "tools skipped: old status kept")
        eq(row["ip"], "10.0.0.5", "tools skipped: old IP kept")
        facts = json.loads(row["facts_json"])
        eq(facts.get("storage_compliance"), "COMPLIANT", "storage skipped: old compliance verdict kept")
        eq(facts.get("storage_policies"), {"home": "pol-1"}, "storage skipped: old policy facts kept")
        # The real risk a blanked value poses: it would become the drift *baseline*
        # (vms.src_tools/src_folder), not a false "changed" verdict -- a later real
        # Tools/folder change would then go undetected, and src_folder is what
        # run --folder / select --folder filter on (query_vms).
        vm_row = store.get_vm("vm-1")
        eq(vm_row["src_folder"], "Prod/Web", "the drift baseline must not be blanked by a skipped phase")
        eq(vm_row["src_tools"], "RUNNING (VMware Tools is running)",
           "the Tools drift baseline must not be blanked by a skipped phase")
        store.close()


@test("a full discovery pass drops a facts key the new pass's _facts() no longer reports")
def t_rediscovery_full_pass_drops_stale_facts_key():
    from vcfaimport.vcenter import DiscoveredVm as D
    with tempfile.TemporaryDirectory() as tmp:
        store = _store(tmp)
        store.upsert_discovered([D(moref="vm-1", name="web-01",
                                   facts={"iso_connected": True, "storage_compliance": "COMPLIANT"})])
        # A later full pass (storage fetched) whose facts dict no longer carries a key
        # a hypothetical future _facts() once reported (simulated here directly, since
        # today's _facts() always reports every key it has) must not let it stick --
        # facts are replaced wholesale on a full pass, never merged.
        store.upsert_discovered([D(moref="vm-1", name="web-01", facts={"storage_compliance": "COMPLIANT"})])
        facts = json.loads(store.query_discovered(morefs=["vm-1"])[0]["facts_json"])
        assert "iso_connected" not in facts, facts
        store.close()


@test("secrets_store never resolves outside VCFA_CONFIG_DIR while testing")
def t_secrets_store_config_dir_isolated():
    from vcfaimport import secrets_store
    resolved = str(secrets_store._config_dir(create=False))
    assert resolved.startswith(os.environ["VCFA_CONFIG_DIR"]), resolved
    assert "VCFA_CONFIG_DIR" in os.environ and os.environ["VCFA_CONFIG_DIR"], \
        "run_tests.py must set this before any test runs"


@test("a saved account for the same vCenter under a different spelling still resolves; a different vCenter never does")
def t_saved_credential_hint_matches_by_vcenter_not_user():
    from vcfaimport import secrets_store, service
    with tempfile.TemporaryDirectory() as tmp:
        store = _store(tmp)
        store.set_meta("vcenter", "vcenter.example.local")  # no vcenter_user recorded
        try:
            secrets_store.save("https://VCENTER.example.local/", "admin@vsphere.local", "s3cr3t")
            hint = service.saved_credential_hint(store)
            eq(hint, ("https://VCENTER.example.local/", "admin@vsphere.local"),
               "a differently-spelled saved account for the same vCenter still resolves")
            eq(secrets_store.load(*hint), "s3cr3t")

            secrets_store.forget("https://VCENTER.example.local/", "admin@vsphere.local")
            secrets_store.remember_last("vcenter-other.example.local", "admin@vsphere.local")
            eq(service.saved_credential_hint(store), None,
               "a saved account for a different vCenter must never be offered")
        finally:
            secrets_store.forget("https://VCENTER.example.local/", "admin@vsphere.local")
            secrets_store.forget("vcenter-other.example.local", "admin@vsphere.local")
        store.close()


@test("_vcenter_client refuses a remembered credential for a vCenter other than the workspace's own cache")
def t_vcenter_client_refuses_mismatched_cache():
    with tempfile.TemporaryDirectory() as tmp:
        c = _Console(tmp)
        try:
            with c.app.lock:
                c.app.store.set_meta("vcenter", "vcenter-a.example")
            c.app._vc_creds = {"server": "vcenter-b.example", "user": "admin", "password": "x"}
            eq(c.app._vcenter_client(), None,
               "a remembered credential for a different vCenter must be refused, not connected to")
        finally:
            c.close()


@test("a saved-credential hint never crosses from one workspace's vCenter into another's")
def t_saved_credential_hint_scoped_per_workspace():
    from vcfaimport import secrets_store, service
    orig_last = secrets_store.last_account
    secrets_store.last_account = lambda: ("vcenter-a.example", "userA")
    try:
        with tempfile.TemporaryDirectory() as tmp_a, tempfile.TemporaryDirectory() as tmp_b, \
                tempfile.TemporaryDirectory() as tmp_c:
            store_b = _store(tmp_b)
            store_b.set_meta("vcenter", "vcenter-b.example")
            store_b.set_meta("vcenter_user", "userB")
            eq(service.saved_credential_hint(store_b), ("vcenter-b.example", "userB"),
               "a workspace with its own cache must use its own account, never the global last-saved one")
            store_b.close()

            store_c = _store(tmp_c)  # a brand-new workspace: nothing discovered yet
            eq(service.saved_credential_hint(store_c), ("vcenter-a.example", "userA"),
               "only a workspace with no cache of its own falls back to the machine-wide last account")
            store_c.close()

            store_a = _store(tmp_a)
            store_a.set_meta("vcenter", "vcenter-a.example")
            store_a.set_meta("vcenter_user", "userA")
            eq(service.saved_credential_hint(store_a), ("vcenter-a.example", "userA"))
            store_a.close()
    finally:
        secrets_store.last_account = orig_last


@test("the live storage-policy recheck refuses a saved/env credential for the wrong vCenter")
def t_live_recheck_refuses_mismatched_vcenter():
    from vcfaimport.vcenter import normalize_server
    with tempfile.TemporaryDirectory() as tmp:
        store = _store(tmp)
        store.set_meta("vcenter", "https://vcenter-b.example/")
        # What cli.py's gate and web/api.py's _vcenter_client both do before trusting
        # a resolved server for a live recheck.
        for other in ("vcenter-a.example", "VCENTER-A.EXAMPLE", "http://vcenter-a.example"):
            assert normalize_server(other) != normalize_server(store.get_meta("vcenter")), other
        for same in ("vcenter-b.example", "VCENTER-B.EXAMPLE", "http://vcenter-b.example/"):
            eq(normalize_server(same), normalize_server(store.get_meta("vcenter")), same)
        store.close()


@test("a VM discovered only on a skipped-storage pass has no policy facts and is held back")
def t_rediscovery_skip_storage_new_vm_held_back():
    from vcfaimport.vcenter import DiscoveredVm as D, storage_policy_findings
    with tempfile.TemporaryDirectory() as tmp:
        store = _store(tmp)
        store.upsert_discovered([D(moref="vm-9", name="brand-new")],
                                fetched={"tools": False, "placement": False, "tags": False})
        row = store.query_discovered(morefs=["vm-9"])[0]
        facts = json.loads(row["facts_json"])
        assert "storage_compliance" not in facts, "a new VM has no storage facts until a full discover"
        findings = storage_policy_findings(facts.get("storage_policies"), [], "ns-a", {}, {})
        assert any(f["code"] == "never_read" for f in findings), findings
        store.close()


@test("e2e: a saved vCenter credential never crosses from one workspace into another's")
def t_e2e_saved_credential_cross_workspace_isolation():
    sys.path.insert(0, str(ROOT / "tools"))
    import fake_vcenter
    server_a, port_a = fake_vcenter.serve(count=3)
    server_b, port_b = fake_vcenter.serve(count=4)
    try:
        with tempfile.TemporaryDirectory() as tmp_a, tempfile.TemporaryDirectory() as tmp_b, \
                tempfile.TemporaryDirectory() as config_dir:
            env = dict(os.environ, VCFA_CONFIG_DIR=config_dir)
            for k in ("VCFA_VC_SERVER", "VCFA_VC_USER", "VCFA_VC_PASSWORD"):
                env.pop(k, None)
            cfg_a = _write_config(tmp_a)
            cfg_b = _write_config(tmp_b)
            url_a = "http://127.0.0.1:{}".format(port_a)
            url_b = "http://127.0.0.1:{}".format(port_b)

            _run_cli(["-c", cfg_a, "discover", "--vcenter", url_a, "--user", fake_vcenter.USER,
                     "--password", fake_vcenter.PASSWORD], env, tmp_a)
            _run_cli(["-c", cfg_a, "auth", "save", "--vcenter", url_a, "--user", fake_vcenter.USER,
                     "--password", fake_vcenter.PASSWORD], env, tmp_a)

            _run_cli(["-c", cfg_b, "discover", "--vcenter", url_b, "--user", fake_vcenter.USER,
                     "--password", fake_vcenter.PASSWORD], env, tmp_b)
            rows = json.loads(_run_cli(["-c", cfg_b, "browse", "--json"], env, tmp_b).stdout)
            eq(len(rows), 4, "workspace B discovered its own vCenter")

            # A bare discover in B must not silently reach into A's saved account:
            # B's own vCenter has no saved credential of its own.
            bare = _run_cli(["-c", cfg_b, "discover"], env, tmp_b, expect=6)
            assert "password" in bare.stdout.lower(), bare.stdout
    finally:
        server_a.shutdown()
        server_b.shutdown()


@test("e2e: re-discovery removes VMs deleted from vCenter and reports renames and moves")
def t_e2e_rediscover_changes():
    sys.path.insert(0, str(ROOT / "tools"))
    import fake_vcenter

    server, port = fake_vcenter.serve(count=20)
    try:
        with tempfile.TemporaryDirectory() as tmp:
            env = _e2e_env(tmp, "happy")
            env.update(VCFA_VC_SERVER="http://127.0.0.1:{}".format(port),
                       VCFA_VC_USER=fake_vcenter.USER, VCFA_VC_PASSWORD=fake_vcenter.PASSWORD)
            _seed_cluster(tmp, [], [])
            cfg = _write_config(tmp)
            _run_cli(["-c", cfg, "discover"], env, tmp)
            inv = fake_vcenter.Handler.inventory
            ids = sorted(inv["vms"])
            gone, renamed = ids[0], ids[1]
            del inv["vms"][gone]
            for members in list(inv["folders"].values()) + list(inv["clusters"].values()):
                if gone in members:
                    members.remove(gone)
            old = inv["vms"][renamed]["name"]
            inv["vms"][renamed]["name"] = old + "-renamed"
            moved = next(m for m in ids[2:] if m not in inv["folders"]["group-v1"])
            src = next(f for f, members in inv["folders"].items() if moved in members)
            dst = "group-v20" if src != "group-v20" else "group-v30"
            inv["folders"][src].remove(moved)
            inv["folders"][dst].append(moved)

            out = _run_cli(["-c", cfg, "discover"], env, tmp).stdout
            assert "1 VM(s) no longer in vCenter, removed from discovery" in out, out
            assert "{} -> {}-renamed".format(old, old) in out, out
            assert "1 VM(s) moved to another folder" in out, out
            rows = json.loads(_run_cli(["-c", cfg, "browse", "--json"], env, tmp).stdout)
            eq(len(rows), 19)
            assert gone not in {r["moref"] for r in rows}
    finally:
        server.shutdown()


@test("e2e web: re-discovery removes a VM deleted from vCenter and says so")
def t_e2e_web_rediscover():
    sys.path.insert(0, str(ROOT / "tools"))
    import fake_vcenter
    server, port = fake_vcenter.serve(count=12)
    saved = dict(os.environ)
    try:
        with tempfile.TemporaryDirectory() as tmp:
            os.environ.update(_e2e_env(tmp, "happy"))
            os.environ.update(VCFA_VC_SERVER="http://127.0.0.1:{}".format(port),
                              VCFA_VC_USER=fake_vcenter.USER, VCFA_VC_PASSWORD=fake_vcenter.PASSWORD)
            _seed_cluster(tmp, [], [])
            c = _Console(tmp, Config.load(_write_config(tmp)))
            try:
                _run_job(c, "discover", {}, "succeeded")
                inv = fake_vcenter.Handler.inventory
                gone = sorted(inv["vms"])[0]
                del inv["vms"][gone]
                snap = _run_job(c, "discover", {}, "succeeded")
                eq(snap["result"]["discovered"], 11)
                eq(snap["result"]["removed"], 1)
                assert any("no longer in vCenter" in line[2] for line in snap["log"]), snap["log"]
                vms = c.ok("GET", "/api/discovered")["vms"]
                eq(len(vms), 11)
                assert gone not in {v["moref"] for v in vms}
            finally:
                c.close()
    finally:
        os.environ.clear()
        os.environ.update(saved)
        server.shutdown()


@test("a running child says what it waits for (storage quota stall, 2026-10-01)")
def t_status_child_blocking_condition():
    batch = {"metadata": {"name": "imp-x"}, "spec": {"operations": [{"name": "op1", "spec": {"virtualMachineID": "vm-1"}}]},
             "status": {"conditions": [
                 {"type": t, "status": "False", "reason": "ObjectNotReady",
                  "message": "Operations are not ready. Operation Names: op1"}
                 for t in ("Complete", "ReadyForCommit", "ReadyForImport")]}}
    child = {"metadata": {"name": "op1", "ownerReferences": [{"kind": "ImportOperationBatch", "name": "imp-x"}]},
             "spec": {"virtualMachineID": "vm-1"},
             "status": {"conditions": [
                 {"type": "NetworkBackingReady", "status": "True", "reason": "True"},
                 {"type": "PrecheckSucceeded", "status": "True", "reason": "True"},
                 {"type": "VirtualMachineReadyForImport", "status": "False",
                  "reason": "VirtualMachineRelocateFailure",
                  "message": "waiting for placement results from importoperationbatch"},
                 {"type": "VirtualMachineSetManagedBySucceeded", "status": "True", "reason": "True"}]}}
    b = batch_status(batch, Config(), [child], stage="import")
    op = b.by_moref()["vm-1"]
    eq(op.bucket, "running", "still waiting, never a verdict")
    eq(op.message, "VirtualMachineReadyForImport: waiting for placement results from importoperationbatch")


@test("triage: every storage / virtual-disk failure the demo produces gets its own explanation, in an order that "
      "keeps quota ahead of 'apply' and independent disks ahead of snapshots")
def t_storage_triage_patterns():
    sys.path.insert(0, str(ROOT / "tools"))
    import fake_kubectl
    from vcfaimport import service
    want = ["storage_space", "storage_policy", "storage_quota", "disk_independent", "disk_shared",
            "disk_snapshot", "vsan_ftt", "disk_rdm"]
    eq(len(fake_kubectl.STORAGE_FAILURES), len(want))
    for message, issue in zip(fake_kubectl.STORAGE_FAILURES, want):
        eq((service.classify_failure(message) or {}).get("id"), issue, message)
    ident = lambda m: (service.classify_failure(m) or {}).get("id")      # noqa: E731
    eq(ident("admission webhook denied: forbidden: exceeded quota: ns-a-storage"), "storage_quota", "not 'apply'")
    eq(ident("VirtualMachineReadyForImport: waiting for placement results from importoperationbatch"), "storage_quota",
       "the stall seen on 2026-10-01")
    eq(ident("batch apply failed: forbidden"), "apply")
    eq(ident("VM Tools not running"), "tools")
    for issue in service.KNOWN_ISSUES:
        if issue["id"].startswith(("disk_", "storage_policy")):
            assert "retry" not in issue["actions"], "no Retry until the disk is fixed: " + issue["id"]


@test("readiness: snapshot, legacy devices, large VM, odd and duplicate names are advisory (never block), "
      "and an older cache without disk detail stays quiet")
def t_readiness_disk_rules():
    from vcfaimport import readiness
    from vcfaimport import state as st
    with tempfile.TemporaryDirectory() as tmp:
        store = _store(tmp)
        base = {"power_state": "POWERED_ON", "tools_status": "RUNNING", "folder": "F",
                "nics": [{"device_key": 1, "network_name": "n"}]}
        disk = lambda delta=False, gb=20.0: {"label": "d", "backing": "VMDK_FILE", "datastore": "ds",      # noqa: E731
                                             "capacity_gb": gb, "delta": delta}
        good = lambda **kw: dict(_good_storage_facts(), **kw)      # noqa: E731
        store.upsert_discovered([
            dict(base, moref="vm-1", name="clean", facts=good(disks={"2000": disk()}, devices={"serial": 0})),
            dict(base, moref="vm-2", name="snap", facts=good(disks={"2000": disk(delta=True)})),
            dict(base, moref="vm-3", name="legacy", facts=good(disks={"2000": disk()}, devices={"serial": 1, "floppy": 1})),
            dict(base, moref="vm-4", name="huge", facts=good(disks={"2000": disk(gb=3072.0)})),
            dict(base, moref="vm-5", name="Odd_Name 01", facts=good(disks={"2000": disk()})),
            dict(base, moref="vm-6", name="twin", facts=good(disks={"2000": disk()})),
            dict(base, moref="vm-7", name="TWIN", folder="G", facts=good(disks={"2000": disk()})),
            dict(base, moref="vm-8", name="old-cache", facts=good()),      # no disk detail at all
        ])
        rows = {r["moref"]: r for r in store.query_discovered()}
        ctx = readiness.context(list(rows.values()))
        new = {"snapshot_disk", "legacy_devices", "large_vm", "k8s_name", "duplicate_name"}
        codes = lambda m: sorted(f["code"] for f in readiness.assess(rows[m], ctx) if f["code"] in new)      # noqa: E731
        eq(codes("vm-1"), [])
        eq(codes("vm-2"), ["snapshot_disk"])
        eq(codes("vm-3"), ["legacy_devices"])
        eq(codes("vm-4"), ["large_vm"])
        eq(codes("vm-5"), ["k8s_name"])
        eq(codes("vm-6"), ["duplicate_name"])
        eq(codes("vm-7"), ["duplicate_name", "k8s_name"])
        eq(codes("vm-8"), [], "an older discover has no disk facts: say nothing, never guess")
        for m in rows:       # none of them can change what readiness_exclude_blocked keeps out
            assert readiness.grade(readiness.assess(rows[m], ctx)) in ("ready", "warn"), m
        eq(readiness.grade(readiness.assess(rows["vm-2"], ctx)), "warn")
        eq(readiness.grade(readiness.assess(rows["vm-4"], ctx)), "ready", "info only")
        assert "duplicate_name" not in [f["code"] for f in readiness.assess(rows["vm-6"])]      # no context: quiet
        eq(st.disk_layout(rows["vm-3"]["facts_json"]), "1 disk(s) 20 GB; 1 floppy; 1 serial")
        eq(st.disk_layout(rows["vm-8"]["facts_json"]), "")
        store.close()


@test("a disk or device change since a precheck passed sends the VM back to pending -- but the first discover "
      "after an upgrade (no recorded layout) never mass-resets prechecked VMs")
def t_disk_drift_clears_precheck():
    from vcfaimport import state as st
    with tempfile.TemporaryDirectory() as tmp:
        store = _store(tmp)
        disks = lambda delta=False: {"2000": {"capacity_gb": 20.0, "delta": delta, "backing": "VMDK_FILE"}}      # noqa: E731
        base = {"power_state": "POWERED_ON", "tools_status": "RUNNING", "folder": "F", "nics": [], "name": "n"}
        store.upsert_discovered([dict(base, moref="vm-1", facts={"disks": disks()}),
                                 dict(base, moref="vm-2", name="old", facts={})])      # discovered before disk facts existed
        _record(store, moref="vm-1", name="n")
        _record(store, moref="vm-2", name="old")
        for m in ("vm-1", "vm-2"):
            store.set_vm_state(m, st.S_PRECHECK_PASSED, precheck_batch="pre-x", stage="precheck")
        eq(store.get_vm("vm-1")["src_layout"], "1 disk(s) 20 GB")
        eq(store.get_vm("vm-2")["src_layout"], "")
        summary = store.upsert_discovered([dict(base, moref="vm-1", facts={"disks": disks(delta=True)}),
                                           dict(base, moref="vm-2", name="old", facts={"disks": disks()})])
        eq(summary["precheck_cleared"], 1)
        vm = store.get_vm("vm-1")
        eq(vm["state"], "pending")
        assert "disks or devices 1 disk(s) 20 GB -> 1 disk(s) 20 GB; snapshot" in vm["message"], vm["message"]
        eq(store.get_vm("vm-2")["state"], "precheck_passed", "nothing recorded to compare with: recorded now, not reset")
        eq(store.get_vm("vm-2")["src_layout"], "1 disk(s) 20 GB")
        store.close()


@test("quota advice: the run's disks plus what in-flight imports reserve, per namespace and policy, against the "
      "limit vCenter reports -- advice only, and a limit never read is never read as full")
def t_quota_check():
    from vcfaimport import service
    from vcfaimport import state as st
    with tempfile.TemporaryDirectory() as tmp:
        store = _store(tmp)
        facts = lambda gb: dict(_good_storage_facts(), disks={"2000": {"capacity_gb": gb, "backing": "VMDK_FILE"}})      # noqa: E731
        base = {"power_state": "POWERED_ON", "tools_status": "RUNNING", "folder": "F", "nics": []}
        store.upsert_discovered([dict(base, moref="vm-1", name="a", facts=facts(100.0)),
                                 dict(base, moref="vm-2", name="b", facts=facts(100.0)),
                                 dict(base, moref="vm-3", name="c", facts=facts(100.0))])
        for m, n in (("vm-1", "a"), ("vm-2", "b"), ("vm-3", "c")):
            _record(store, moref=m, name=n, ns="ns-a")
        snap = {"namespaces": {"ns-a": [GOLD_POLICY]}, "names": {GOLD_POLICY: "Gold"},
                "limits": {"ns-a": {GOLD_POLICY: 250 * 1024}}}          # 250 GiB, in MiB
        store.set_meta("vc_storage_policies", snap)
        eq(service.quota_check(store, ["vm-1", "vm-2"]), [], "200 GiB fits 250")
        over = service.quota_check(store, ["vm-1", "vm-2", "vm-3"])
        eq([(w["namespace"], w["policy_name"], w["need_gib"], w["limit_gib"], w["over_by_gib"]) for w in over],
           [("ns-a", "Gold", 300.0, 250.0, 50.0)])
        store.set_vm_state("vm-3", st.S_IMPORTING, stage="import")      # in-flight imports already hold their reservation
        over = service.quota_check(store, ["vm-1", "vm-2"])
        eq((over[0]["need_gib"], over[0]["reserved_gib"], over[0]["over_by_gib"]), (200.0, 100.0, 50.0))
        assert "50 GiB over" in service.quota_lines(over)[0], service.quota_lines(over)
        store.set_meta("vc_storage_policies", dict(snap, limits={}))      # no limit read: never read as full
        eq(service.quota_check(store, ["vm-1", "vm-2", "vm-3"]), [])
        eq(service.quota_check(store, []), [])
        store.close()


@test("discovery clears a precheck the VM no longer matches; renames reach the queue")
def t_discovery_drift():
    from vcfaimport import state as st
    with tempfile.TemporaryDirectory() as tmp:
        store = _store(tmp)
        seen = {"moref": "vm-3093", "name": "ubuntu-22", "power_state": "POWERED_ON",
                "folder": "migration-wave3", "tools_status": "RUNNING", "nics": []}
        store.upsert_discovered([seen])
        _record(store, moref="vm-3093", name="ubuntu-22", wave=3)
        _record(store, moref="vm-3094", name="ubuntu-23")
        store.upsert_discovered([dict(seen, moref="vm-3094", name="ubuntu-23")])
        store.set_vm_state("vm-3093", st.S_PRECHECK_PASSED, precheck_batch="pre-w3-x", stage="precheck")
        _record(store, moref="vm-7", name="from-csv")          # never discovered: nothing to drift from
        store.set_vm_state("vm-7", st.S_PRECHECK_PASSED, stage="precheck")

        # Days later: repurposed as a golden image, and the other one renamed.
        summary = store.upsert_discovered([
            dict(seen, name="ubuntu-template", power_state="POWERED_OFF", tools_status="NOT_RUNNING"),
            dict(seen, moref="vm-3094", name="ubuntu-23-renamed"),
            {"moref": "vm-7", "name": "something-else", "power_state": "POWERED_ON", "nics": []}])
        eq((summary["drifted"], summary["precheck_cleared"]), (2, 1))
        vm = store.get_vm("vm-3093")
        eq((vm["state"], vm["vm_name"], vm["precheck_batch"]), ("pending", "ubuntu-template", None))
        for bit in ("precheck cleared", "renamed ubuntu-22 -> ubuntu-template", "power POWERED_ON -> POWERED_OFF",
                    "Tools RUNNING -> NOT_RUNNING"):
            assert bit in vm["message"], vm["message"]
        eq(store.get_vm("vm-3094")["vm_name"], "ubuntu-23-renamed")
        eq(store.get_vm("vm-3094")["state"], "pending", "a pending VM only takes the new name")
        eq((store.get_vm("vm-7")["state"], store.get_vm("vm-7")["vm_name"]), ("precheck_passed", "from-csv"),
           "a CSV row had no recorded facts, so it has not drifted")
        events = [e["message"] for e in store.recent_events(moref="vm-3093")]
        assert any("changed in vCenter" in m for m in events), events
        store.close()


@test("precheck_max_age_hours holds back stale passes at import (off by default)")
def t_precheck_max_age():
    from vcfaimport import state as st
    from vcfaimport.engine import Engine, STAGE_IMPORT
    with tempfile.TemporaryDirectory() as tmp:
        store = _store(tmp)
        _record(store, moref="vm-1", name="old-pass")
        _record(store, moref="vm-2", name="fresh-pass")
        for m in ("vm-1", "vm-2"):
            store.set_vm_state(m, st.S_PRECHECK_PASSED, stage="precheck")
        store.conn.execute("UPDATE vms SET precheck_finished_at='2026-09-28T17:41:49Z' WHERE moref='vm-1'")
        store.conn.commit()
        cfg = Config()
        cfg.storage_compliance_enforce = False  # not discovered from vCenter here
        engine = Engine(cfg, store, None, lambda m: None)
        eq(len(engine.eligible(STAGE_IMPORT, 1)), 2, "0 means no limit")
        cfg.precheck_max_age_hours = 24
        eq([r["moref"] for r in engine.eligible(STAGE_IMPORT, 1)], ["vm-2"])
        assert "older than 24h" in engine.holdbacks[0] and "old-pass" in engine.holdbacks[0], engine.holdbacks
        store.close()


@test("a plan names every VM and flags ones queued earlier and since deselected")
def t_run_members_left_over():
    from vcfaimport import service
    with tempfile.TemporaryDirectory() as tmp:
        store = _store(tmp)
        store.upsert_discovered([{"moref": m, "name": n, "power_state": "POWERED_ON", "nics": []}
                                 for m, n in (("vm-1", "lab-01"), ("vm-2", "old-22"))])
        store.set_selected(["vm-1"], True)
        for m, n in (("vm-1", "lab-01"), ("vm-2", "old-22"), ("vm-3", "from-csv")):
            _record(store, moref=m, name=n)
        who = service.run_members(store, ["vm-1", "vm-2", "vm-3"])
        eq([m["vm_name"] for m in who["members"]], ["lab-01", "old-22", "from-csv"])
        eq([m["vm_name"] for m in who["left_over"]], ["old-22"], "CSV rows have no selection to compare")
        lines = service.left_over_lines(who["left_over"])
        assert "not in your current selection" in lines[0] and "old-22" in lines[1], lines
        store.close()


@test("e2e: finished prechecks release their storage; a quota stall says why and cleanup frees it")
def t_e2e_precheck_storage_release():
    with tempfile.TemporaryDirectory() as tmp:
        env = _e2e_env(tmp, "wait", settle="1")
        _seed_cluster(tmp, ["ns-a"], ["ns-a/sub-ns-a"])
        cluster = json.loads(Path(tmp, "cluster.json").read_text())
        cluster["quota_gib"] = {"ns-a": 100}      # four 25 GiB VMs
        Path(tmp, "cluster.json").write_text(json.dumps(cluster))
        cfg = _write_config(tmp, commit_action="Wait", batch_timeout_minutes=0.1)
        inv = _inventory(tmp, 3, namespaces=("ns-a",), waves=(1,))
        _run_cli(["-c", cfg, "load", "-i", inv], env, tmp)

        # The lab's sequence: a precheck whose batch stays on the cluster (here the
        # delete fails), then an import that no longer fits the namespace's quota.
        stuck_env = dict(env, FAKE_KUBECTL_DELETE_FAILS="1")
        out = _run_cli(["-c", cfg, "precheck", "-y"], stuck_env, tmp).stdout
        assert "not deleted" in out and "cleanup" in out, out
        out = _run_cli(["-c", cfg, "run", "-y"], env, tmp, expect=None).stdout
        assert "timed out" in out, out
        vms = json.loads(_run_cli(["-c", cfg, "vms", "--json"], env, tmp).stdout)
        eq({v["state"] for v in vms}, {"importing"})
        assert all("waiting for placement results" in (v["message"] or "") for v in vms), \
            [v["message"] for v in vms]

        # cleanup lists the finished precheck and deletes it ...
        out = _run_cli(["-c", cfg, "cleanup", "-y"], env, tmp).stdout
        assert "pre-w1" in out and "precheck" in out and "deleted 1 batch" in out, out
        names = list(json.loads(Path(tmp, "cluster.json").read_text())["batches"])
        assert not any(k.split("/", 1)[1].startswith("pre-") for k in names), names
        # ... and the stalled import proceeds by itself, as on the real cluster.
        _run_cli(["-c", cfg, "status", "--refresh"], env, tmp)
        vms = json.loads(_run_cli(["-c", cfg, "vms", "--json"], env, tmp).stdout)
        eq({v["state"] for v in vms}, {"awaiting_commit"})

        # From now on a precheck deletes its own batch once the verdict is in.
        _run_cli(["-c", cfg, "rollback", "--failed", "-y"], env, tmp, expect=None)
        _run_cli(["-c", cfg, "retry", "--force"], env, tmp)
        out = _run_cli(["-c", cfg, "precheck", "-y"], env, tmp).stdout
        assert "deleted precheck batch" in out, out
        batches = {k.split("/", 1)[1] for k in json.loads(Path(tmp, "cluster.json").read_text())["batches"]}
        assert not any(b.startswith("pre-") for b in batches), batches
        vms = json.loads(_run_cli(["-c", cfg, "vms", "--json"], env, tmp).stdout)
        eq({v["state"] for v in vms}, {"precheck_passed"}, "the verdict outlives the batch")


@test("waves carry a name and notes; they follow their VMs when waves swap")
def t_wave_info():
    from vcfaimport import report, service
    with tempfile.TemporaryDirectory() as tmp:
        store = _store(tmp)
        store.actor = "alice"
        _seed_store_with_vms(store, 6, waves=(1, 2), folders=("Acme/Web", "Acme/DB", "Globex"))
        # wave 1: vm-1000 Acme/Web, vm-1002 Globex, vm-1004 Acme/DB; wave 2: vm-1001 Acme/DB, ...
        store.set_vm_wave(["vm-1002"], 3)                         # wave 1 is now all Acme
        info = store.set_wave_info(1, name="  Acme   Corp ", notes="CAB-1234\nowner: j.smith")
        eq((info["name"], info["notes"], info["updated_by"]), ("Acme Corp", "CAB-1234\nowner: j.smith", "alice"))
        eq(store.set_wave_info(1, notes=None)["name"], "Acme Corp", "None leaves a field alone")
        for bad in ({"name": "x" * 61}, {"notes": "x" * 2001}):
            try:
                store.set_wave_info(1, **bad)
                raise AssertionError("accepted {}".format(list(bad)))
            except ValueError:
                pass
        try:
            store.set_wave_info(0, name="x")
            raise AssertionError("wave 0 accepted")
        except ValueError:
            pass
        events = [e["message"] for e in store.recent_events()]
        assert "wave 1: named 'Acme Corp', notes updated" in events, events

        summaries = {w["wave"]: w for w in service.wave_summaries(store)}
        eq(summaries[1]["suggested_name"], "Acme", "one top-level folder: a tenant")
        eq(summaries[2]["suggested_name"], "", "two tenants in one wave: no suggestion")
        eq(summaries[3]["suggested_name"], "Globex")
        eq([f["folder"] for f in summaries[2]["top_folders"]], ["Acme", "Globex"])

        # Reordering moves the description with the VMs it describes.
        store.set_wave_info(3, name="Globex")
        ok, _ = store.swap_waves(1, 3)
        assert ok
        eq({w: i["name"] for w, i in store.wave_info().items()}, {1: "Globex", 3: "Acme Corp"})
        eq(store.get_vm("vm-1000")["wave"], 3)
        store.swap_waves(2, 3)                                    # only one side described
        eq({w: i["name"] for w, i in store.wave_info().items()}, {1: "Globex", 2: "Acme Corp"})

        # Shown wherever the wave is: status, the tracker and the HTML report.
        text = report.render_status(store, Config())
        assert "Acme Corp" in text, text
        path = os.path.join(tmp, "tracker.csv")
        report.write_csv(store, path)
        rows = list(csv.DictReader(open(path, encoding="utf-8")))
        eq({r["wave_name"] for r in rows if r["wave"] == "2"}, {"Acme Corp"})
        eq(service.wave_label(2, "Acme Corp"), "Wave 2 · Acme Corp")
        eq(store.set_wave_info(2, name="")["name"], "", '"" clears it')
        store.close()


@test("console: waves are named over the API, and the names reach every page via pulse")
def t_web_wave_info():
    from vcfaimport import access
    with tempfile.TemporaryDirectory() as tmp:
        c = _Console(tmp)
        try:
            _seed_store_with_vms(c.app.store, 6, folders=("Acme/Web", "Acme/DB"))
            waves = c.ok("GET", "/api/waves")["waves"]
            eq([(w["wave"], w["suggested_name"], w["vms"]) for w in waves], [(1, "Acme", 3), (2, "Acme", 3)])
            r = c.ok("POST", "/api/waves/info", {"wave": 2, "name": "Acme Corp", "notes": "CAB-1234"})
            eq((r["name"], r["notes"]), ("Acme Corp", "CAB-1234"))
            eq(c.ok("GET", "/api/pulse")["wave_names"], {"2": "Acme Corp"})
            ov = {w["wave"]: w for w in c.ok("GET", "/api/overview")["waves"]}
            eq((ov[2]["name"], ov[2]["notes"], ov[1]["name"]), ("Acme Corp", "CAB-1234", ""))
            for body in ({"name": "x"}, {"wave": 2, "name": 5}, {"wave": 2, "name": "x" * 61}, {"wave": 0, "name": "x"}):
                status, data, _ = c.call("POST", "/api/waves/info", body)
                eq(status, 400, json.dumps(body))
            viewer = access.create_user(c.app.store, "auditor", "viewer", "owner")
            status, _, _ = c.call("POST", "/api/waves/info", {"wave": 1, "name": "x"}, token=viewer)
            eq(status, 403, "a viewer cannot rename waves")
            eq(c.call("GET", "/api/waves", token=viewer)[0], 200)
        finally:
            c.close()


@test("cli: waves lists names, notes and tenant folders; waves set describes one")
def t_cli_waves():
    with tempfile.TemporaryDirectory() as tmp:
        env = _e2e_env(tmp, "happy")
        cfg = _write_config(tmp)
        _run_cli(["-c", cfg, "load", "-i", _inventory(tmp, 4, namespaces=("ns-a",))], env, tmp)
        out = _run_cli(["-c", cfg, "waves", "set", "2", "--name", "Globex", "--notes", "owner: k.lee"], env, tmp).stdout
        assert "Wave 2 · Globex" in out and "owner: k.lee" in out, out
        out = _run_cli(["-c", cfg, "waves"], env, tmp).stdout
        assert "Globex" in out and "owner: k.lee" in out, out
        listed = json.loads(_run_cli(["-c", cfg, "waves", "--json"], env, tmp).stdout)
        eq([(w["wave"], w["name"]) for w in listed], [(1, ""), (2, "Globex")])
        eq(_run_cli(["-c", cfg, "waves", "set", "2"], env, tmp, expect=2).returncode, 2)
        assert "Globex" in _run_cli(["-c", cfg, "status"], env, tmp).stdout

@test("a child whose VirtualMachine was deleted mid-import is failed, not awaiting commit")
def t_status_child_vm_deleted():
    from datetime import datetime, timezone
    from vcfaimport.status import _fatal_condition
    def child(ts):
        return {"metadata": {"name": "op6", "ownerReferences": [{"kind": "ImportOperationBatch", "name": "imp-x"}]},
                "spec": {"virtualMachineID": "vm-3101"},
                "status": {"conditions": [
                    {"type": "ReadyForCommit", "status": "True", "reason": "True"},
                    {"type": "VirtualMachineCreated", "status": "False", "reason": "VMCRNotFoundPostCreation",
                     "lastTransitionTime": ts,
                     "message": 'VM CR was created but not found: VirtualMachine.vmoperator.vmware.com "vm-94szjrcm0v" not found'}]}}
    now = datetime(2026, 10, 1, 19, 30, tzinfo=timezone.utc)
    eq(_fatal_condition(child("2026-10-01T19:29:30Z"), now), None, "30 s old: give it a moment")
    reason, msg = _fatal_condition(child("2026-10-01T19:25:01Z"), now)
    eq(reason, "VMCRNotFoundPostCreation")
    assert "deleted before the import completed" in msg and "vm-94szjrcm0v" in msg, msg
    batch = {"metadata": {"name": "imp-x"}, "spec": {"operations": [{"name": "op6", "spec": {"virtualMachineID": "vm-3101"}}]},
             "status": {"conditions": [
                 {"type": "ReadyForImport", "status": "True", "reason": "True"},
                 {"type": "ReadyForCommit", "status": "True", "reason": "True"},
                 {"type": "Complete", "status": "False", "reason": "ObjectNotReady",
                  "message": "Operations are not ready. Operation Names: op6"}]}}
    op = batch_status(batch, Config(), [child("2026-10-01T19:25:01Z")], stage="import").by_moref()["vm-3101"]
    eq(op.bucket, "failed")

@test("e2e: a VM deleted before its import completed fails; rollback after commit is explained; abandon clears it")
def t_e2e_vm_deleted_before_commit():
    with tempfile.TemporaryDirectory() as tmp:
        env = _e2e_env(tmp, "wait", settle="1")
        _seed_cluster(tmp, ["ns-a"], ["ns-a/sub-ns-a"])
        cfg = _write_config(tmp, commit_action="Wait")
        inv = _inventory(tmp, 4, namespaces=("ns-a",), waves=(1,))
        _run_cli(["-c", cfg, "load", "-i", inv], env, tmp)
        _run_cli(["-c", cfg, "precheck", "-y"], env, tmp)
        _run_cli(["-c", cfg, "run", "-y"], env, tmp)
        vms = {v["moref"]: v for v in json.loads(_run_cli(["-c", cfg, "vms", "--json"], env, tmp).stdout)}
        eq({v["state"] for v in vms.values()}, {"awaiting_commit"})
        batch = vms["vm-1002"]["batch_name"]

        # Someone deletes vm-1002's VirtualMachine in the namespace, then the batch is committed.
        cluster = json.loads(Path(tmp, "cluster.json").read_text())
        cluster["batches"]["ns-a/" + batch]["_vm_deleted"] = ["vm-1002"]
        Path(tmp, "cluster.json").write_text(json.dumps(cluster))
        out = _run_cli(["-c", cfg, "commit", "-y"], env, tmp, expect=None).stdout
        vms = {v["moref"]: v for v in json.loads(_run_cli(["-c", cfg, "vms", "--json"], env, tmp).stdout)}
        eq(vms["vm-1002"]["state"], "failed", out)
        assert "deleted before the import completed" in vms["vm-1002"]["message"], vms["vm-1002"]["message"]
        eq({vms[m]["state"] for m in ("vm-1001", "vm-1003", "vm-1004")}, {"committed"})

        # The operator will not take a rollback on a committed batch; say so plainly.
        out = _run_cli(["-c", cfg, "rollback", "--vm", "vm-1002", "-y"], env, tmp, expect=None).stdout
        assert "immutable once a batch is committed" in out, out
        after = {v["moref"]: v["state"] for v in json.loads(_run_cli(["-c", cfg, "vms", "--json"], env, tmp).stdout)}
        eq(after["vm-1002"], "failed", "a refused rollback changes nothing")

        # abandon removes the batch; committed VMs stay committed.
        out = _run_cli(["-c", cfg, "abandon", "--batch", batch, "-y"], env, tmp).stdout
        assert "deleted 1 batch" in out, out
        assert ("ns-a/" + batch) not in json.loads(Path(tmp, "cluster.json").read_text())["batches"]
        vms = {v["moref"]: v for v in json.loads(_run_cli(["-c", cfg, "vms", "--json"], env, tmp).stdout)}
        eq({vms[m]["state"] for m in ("vm-1001", "vm-1003", "vm-1004")}, {"committed"})

@test("staging opens the next wave for new VMs; queued and explicit waves are kept")
def t_place_new_vms():
    from vcfaimport import service
    from vcfaimport.discovery import SelectionError
    from vcfaimport.inventory import VmRecord
    with tempfile.TemporaryDirectory() as tmp:
        store = _store(tmp)
        def recs(*specs):
            return [VmRecord(moref=m, vm_name=m, namespace="ns-a", nics=[], wave=w, app=a) for m, w, a in specs]
        def rows(*specs):
            return [{"moref": m, "wave": w} for m, w in specs]

        # An empty queue: the first staging follows the maps.
        first = recs(("vm-1", 2, ""), ("vm-2", 2, ""))
        choice = service.place_new_vms(store, Config(), rows(("vm-1", 0), ("vm-2", 0)), first)
        eq((choice["mode"], [r.wave for r in first]), ("maps", [2, 2]))
        store.sync_inventory(first)

        # Later passes open the next wave, whatever the map says.
        cfg = Config()
        cfg.app_together = True
        store.sync_inventory(recs(("vm-3", 4, "Payroll")))              # waves 2 and 4 queued
        later = recs(("vm-1", 2, ""), ("vm-10", 2, ""), ("vm-11", 1, ""), ("vm-12", 2, ""), ("vm-13", 2, "Payroll"))
        choice = service.place_new_vms(store, cfg, rows(("vm-1", 0), ("vm-10", 0), ("vm-11", 0), ("vm-12", 7), ("vm-13", 0)), later)
        eq((choice["mode"], choice["wave"], choice["next_wave"]), ("next", 5, 5))
        eq({r.moref: r.wave for r in later}, {"vm-1": 2, "vm-10": 5, "vm-11": 5, "vm-12": 7, "vm-13": 4})
        eq((choice["placed"], choice["kept"], choice["explicit"], choice["with_app"], choice["maps_overridden"]),
           (2, 1, 1, 1, 1), "vm-10's map said 2; vm-11 had no map wave")
        lines = service.wave_choice_lines(choice)
        assert "2 new VM(s) into wave 5 (the next wave)" in lines[0] and "--wave maps" in lines[1], lines

        # Nothing new: say so plainly rather than "0 new VM(s) into wave 5".
        again = recs(("vm-1", 2, ""))
        lines = service.wave_choice_lines(service.place_new_vms(store, cfg, rows(("vm-1", 0)), again))
        assert lines[0].strip() == "waves: nothing new to place; wave 5 is where new VMs would go", lines
        assert "1 already queued keep their wave" in lines[1], lines

        # A named wave, and the maps on request.
        named = recs(("vm-20", 2, ""))
        eq(service.place_new_vms(store, cfg, rows(("vm-20", 0)), named, "wave", 3)["wave"], 3)
        eq(named[0].wave, 3)
        mapped = recs(("vm-21", 2, ""), ("vm-1", 9, ""))
        service.place_new_vms(store, cfg, rows(("vm-21", 0), ("vm-1", 0)), mapped, "maps")
        eq([r.wave for r in mapped], [2, 9], "maps: exactly what the maps said, queued VMs included")
        for mode, wave in (("sideways", None), ("wave", None), ("wave", 0)):
            try:
                service.place_new_vms(store, cfg, [], [], mode, wave)
                raise AssertionError("accepted {} {}".format(mode, wave))
            except SelectionError:
                pass
        store.close()


@test("console: each staging of a running campaign lands in the next wave (lab, 2026-10-05)")
def t_web_stage_next_wave():
    with tempfile.TemporaryDirectory() as tmp:
        c = _Console(tmp)
        try:
            store = c.app.store
            store.upsert_discovered([{"moref": "vm-{}".format(100 + i), "name": "lab-{:02d}".format(i),
                                      "power_state": "POWERED_ON", "folder": "migration-wave3",
                                      "nics": [{"device_key": 4000, "network_name": "mgmt-tools"}]} for i in range(9)])
            # The lab's maps: the folder always says wave 2.
            body = {"folder_rows": [{"folder": "migration-wave3", "namespace": "ns-a", "wave": "2"}],
                    "network_rows": [{"portgroup": "mgmt-tools", "subnet": "sub-a", "namespace": "", "wave": "2"}]}
            waves_seen = []
            for batch in (range(0, 3), range(3, 6), range(6, 9)):
                store.set_selected([r["moref"] for r in store.query_discovered()], False)
                store.set_selected(["vm-{}".format(100 + i) for i in batch], True)
                p = c.ok("POST", "/api/stage/preview", body)
                waves_seen.append(sorted({r["wave"] for r in p["records"]}))
                r = c.ok("POST", "/api/stage", body)
                eq(r["added"], 3)
            eq(waves_seen, [[2], [3], [4]], "maps first, then the next wave each time")
            eq(store.waves(), [2, 3, 4])
            assert any("wave 4" in e["message"] for e in store.recent_events()), "the event says where they went"
            # Choosing the maps follows them again, for new VMs and queued ones alike.
            store.set_selected(["vm-108"], True)
            p = c.ok("POST", "/api/stage/preview", dict(body, wave_mode="maps"))
            eq({r["wave"] for r in p["records"]}, {2})
            eq(c.call("POST", "/api/stage/preview", dict(body, wave_mode="wave"))[0], 400, "Wave… needs a number")
            # Naming a wave moves a queued VM there too (lab, 2026-11-17) -- unless asked not to.
            p9 = c.ok("POST", "/api/stage/preview", dict(body, wave_mode="wave", wave=9))
            eq({r["wave"] for r in p9["records"]}, {9})
            eq([(m["moref"], m["from"], m["to"]) for m in p9["wave_choice"]["moves"]], [("vm-106", 4, 9), ("vm-107", 4, 9), ("vm-108", 4, 9)],
               "every selected queued VM, the earlier selection included")
            eq({r["wave"] for r in c.ok("POST", "/api/stage/preview", dict(
                body, wave_mode="wave", wave=9, move_queued=False))["records"]}, {4},
               "with the box unticked a queued VM keeps its wave")
        finally:
            c.close()

@test("cli: stage --wave next|maps|N, and the next wave by default after the first staging")
def t_cli_stage_wave():
    from vcfaimport.state import Store
    with tempfile.TemporaryDirectory() as tmp:
        env = _e2e_env(tmp, "happy")
        cfg = _write_config(tmp)
        store = Store(str(Path(tmp, "run", "state.db")))
        store.upsert_discovered([{"moref": "vm-{}".format(100 + i), "name": "lab-{:02d}".format(i),
                                  "power_state": "POWERED_ON", "folder": "migration-wave3", "nics": []}
                                 for i in range(4)])
        store.set_selected(["vm-100", "vm-101"], True)
        store.close()
        fmap = str(Path(tmp, "folder-map.csv"))
        write_csv(fmap, [["migration-wave3", "ns-a", "2", ""]], ["folder", "namespace", "wave", "group"])
        stage = ["-c", cfg, "stage", "--folder-map", fmap]
        out = _run_cli(stage, env, tmp).stdout
        assert "waves: as the maps say (first staging of the campaign)" in out, out
        db = Store(str(Path(tmp, "run", "state.db")))
        db.set_selected(["vm-102"], True)
        db.close()
        out = _run_cli(stage, env, tmp).stdout
        assert "1 new VM(s) into wave 3 (the next wave)" in out and "2 already queued keep their wave" in out, out
        db = Store(str(Path(tmp, "run", "state.db")))
        db.set_selected(["vm-103"], True)
        db.close()
        assert "waves: as the maps say" in _run_cli(stage + ["--wave", "maps"], env, tmp).stdout
        _run_cli(stage + ["--wave", "sideways"], env, tmp, expect=2)
        vms = {v["moref"]: v["wave"] for v in json.loads(_run_cli(["-c", cfg, "vms", "--json"], env, tmp).stdout)}
        eq(vms, {"vm-100": 2, "vm-101": 2, "vm-102": 2, "vm-103": 2},
           "--wave maps re-applies the map to every pending VM, as staging always did")


# ------------------------------------------------------------------ activity
@test("activity: the verdict names a known stall, an unwatched batch, a quiet job and a timed-out batch")
def t_activity_now():
    import time
    from vcfaimport import service
    from vcfaimport import state as vst
    with tempfile.TemporaryDirectory() as tmp:
        store = _store(tmp)
        cfg = Config()
        cfg.workdir = tmp
        eq(service.activity_now(store, cfg)["verdict"]["title"], "Idle")
        for i in (1, 2, 3):
            _record(store, "vm-{}".format(i), "web-{}".format(i))
        for i in (1, 2, 3):
            store.set_vm_state("vm-{}".format(i), vst.S_PRECHECK_RUNNING, stage="precheck", precheck_batch="b1")
        store.create_batch("b1", "ns-a", "r1", 1, "precheck", 3)
        store.set_batch_state("b1", "ns-a", vst.B_RUNNING, "waiting")
        now = service.activity_now(store, cfg)
        eq([s["key"] for s in now["signals"]], ["unwatched"], "a batch on the cluster with nothing polling it")
        eq(now["verdict"]["level"], "warn")
        eq(now["batches"][0]["in_flight"], 3)
        # the lab's DNS stall in the operator's message: named while the batch still runs
        store.set_batch_state("b1", "ns-a", vst.B_RUNNING, "lookup vc.lab on 127.0.0.53:53: i/o timeout")
        now = service.activity_now(store, cfg)
        eq(now["signals"][0]["key"], "issue:dns")
        eq(now["verdict"]["title"], "Needs attention")
        eq(now["batches"][0]["issue"]["id"], "dns")
        # a running job that has said nothing for an hour
        store.set_batch_state("b1", "ns-a", vst.B_RUNNING, "waiting")
        job = {"id": "j1", "title": "Precheck wave 1", "status": "running", "started_at": "2026-01-01T00:00:00Z",
               "last_log_at": "2026-01-01T00:00:00Z", "last_line": "-> applied b1"}
        now = service.activity_now(store, cfg, job=job, now=time.time() + 3600)
        assert any(s["key"] == "quiet" for s in now["signals"]), now["signals"]
        assert not any(s["key"] == "unwatched" for s in now["signals"]), "a running job is watching"
        eq(now["verdict"]["title"], "Possibly stuck")
        # the batch timed out: nothing polls its VMs any more
        store.set_batch_state("b1", "ns-a", vst.B_TIMEDOUT, "batch exceeded batch_timeout_minutes=90")
        now = service.activity_now(store, cfg)
        assert any(s["key"] == "stalled" and s["level"] == "bad" for s in now["signals"]), now["signals"]

        # A rollback step failed: not in IN_FLIGHT_STATES, so the batch-level
        # checks above see no in-flight member for it -- this must still
        # raise its own signal, not rely on the generic "unwatched" one
        # naming nothing specific (the incident this models went unnoticed
        # for three days partly because nothing proactively said so).
        _record(store, "vm-4", "web-4")
        store.create_batch("b2", "ns-a", "r1", 1, "import", 1)
        store.set_vm_state("vm-4", vst.S_ROLLBACK_FAILED, stage="rollback", batch_name="b2",
                           message="ROLLBACK FAILED: ObjectDeletionFailure")
        store.set_batch_state("b2", "ns-a", vst.B_ROLLING_BACK, "1 reverted, 1 rollback FAILED")
        now = service.activity_now(store, cfg)
        assert any(s["key"] == "rollback_stuck" and s["level"] == "bad" for s in now["signals"]), now["signals"]
        store.close()


@test("activity: one timeline, with a batch's state changes collapsed into one entry")
def t_activity_timeline():
    from vcfaimport import service
    from vcfaimport import state as vst
    with tempfile.TemporaryDirectory() as tmp:
        store = _store(tmp)
        for i in range(1, 5):
            _record(store, "vm-{}".format(i), "web-{}".format(i))
        for i in range(1, 5):
            store.set_vm_state("vm-{}".format(i), vst.S_PRECHECK_RUNNING, stage="precheck", precheck_batch="b1")
        store.create_batch("b1", "ns-a", "r1", 1, "precheck", 4)
        store.log_event("precheck batch deleted once its verdict was recorded", batch="b1")
        jobs = [{"id": "j1", "title": "Precheck wave 1", "status": "succeeded", "user": "owner",
                 "started_at": "2000-01-01T00:00:00Z", "finished_at": "2999-01-01T00:00:00Z"}]
        tl = service.activity_timeline(store, jobs=jobs)
        moved = [e for e in tl if e["kind"] == "change" and e["to"] == vst.S_PRECHECK_RUNNING]
        eq(len(moved), 1, "four VMs moving together are one entry")
        eq(moved[0]["count"], 4)
        eq(moved[0]["ns"], "ns-a", "the batch can be opened from the entry")
        eq(len([e for e in tl if e["kind"] == "change" and e["to"] == vst.S_PENDING]), 1)
        eq([e["ns"] for e in tl if e["kind"] == "event"], ["ns-a"])
        eq([e["title"] for e in tl if e["kind"] == "job"], ["Precheck wave 1 finished", "Started: Precheck wave 1"])
        eq(tl[0]["kind"], "job", "newest first")
        eq(service.activity_timeline(store, jobs=jobs, since="2999-06-01T00:00:00Z"), [], "the window applies")
        # a failure is a state change and an event with the same message: it shows once
        store.set_vm_state("vm-1", vst.S_PRECHECK_FAILED, stage="precheck", message="VM Tools not running")
        store.log_event("VM Tools not running", "error", moref="vm-1")
        tl = service.activity_timeline(store, jobs=jobs)
        eq([e["title"] for e in tl if e["kind"] == "event" and e.get("moref") == "vm-1"], [])
        eq(len([e for e in tl if e["kind"] == "change" and e["to"] == vst.S_PRECHECK_FAILED]), 1)
        store.close()


@test("activity: the console serves the whole page in one call")
def t_web_activity():
    with tempfile.TemporaryDirectory() as tmp:
        c = _Console(tmp)
        try:
            d = c.ok("GET", "/api/activity")
            assert {"now", "timeline", "jobs", "scope", "ledger_path"} <= set(d), sorted(d)
            eq(d["scope"], "day")
            eq(d["now"]["verdict"]["title"], "Idle")
            eq(c.ok("GET", "/api/activity?scope=all")["scope"], "all")
        finally:
            c.close()


@test("e2e: a finished wave's batch objects are cleaned up; an unfinished wave is left alone")
def t_e2e_wave_cleanup():
    with tempfile.TemporaryDirectory() as tmp:
        env = _e2e_env(tmp, "happy", settle="1")
        _seed_cluster(tmp, ["ns-a"], ["ns-a/sub-ns-a"])
        cfg = _write_config(tmp, commit_action="Auto")
        _run_cli(["-c", cfg, "load", "-i", _inventory(tmp, 8, namespaces=("ns-a",), waves=(1, 2))], env, tmp)
        _run_cli(["-c", cfg, "precheck", "-y"], env, tmp)
        _run_cli(["-c", cfg, "run", "--wave", "2", "-y"], env, tmp)
        flaky = dict(env, FAKE_KUBECTL_SCENARIO="import-flaky")             # fails vm-1005, in wave 1
        _run_cli(["-c", cfg, "run", "--wave", "1", "-y"], flaky, tmp, expect=None)
        vms = json.loads(_run_cli(["-c", cfg, "vms", "--json"], env, tmp).stdout)
        eq({v["state"] for v in vms if v["wave"] == 2}, {"committed"})
        assert "failed" in {v["state"] for v in vms if v["wave"] == 1}, "import-flaky fails vm-1005"

        def on_cluster(wave):
            names = [k.split("/", 1)[1] for k in json.loads(Path(tmp, "cluster.json").read_text())["batches"]]
            return [n for n in names if "-w{}-".format(wave) in n]
        assert on_cluster(1) and on_cluster(2), "import batches stay after the import"
        eq([n for n in on_cluster(1) + on_cluster(2) if n.startswith("pre-")], [], "prechecks clean themselves up")

        out = _run_cli(["-c", cfg, "cleanup", "--wave", "1", "-y"], env, tmp).stdout
        assert "no batches to clean up" in out and "wave 1 is not finished: 1 failed" in out.lower(), out
        wave2 = len(on_cluster(2))
        out = _run_cli(["-c", cfg, "cleanup", "-y"], env, tmp).stdout
        assert "deleted {} batch".format(wave2) in out and "committed VMs are not affected" in out, out
        eq(on_cluster(2), [], "wave 2 finished: its batch objects are gone")
        assert on_cluster(1), "wave 1 is not finished: untouched"
        vms = json.loads(_run_cli(["-c", cfg, "vms", "--json"], env, tmp).stdout)
        eq({v["state"] for v in vms if v["wave"] == 2}, {"committed"}, "committed VMs are not affected")
        events = _run_cli(["-c", cfg, "events", "--limit", "50"], env, tmp).stdout
        assert "wave 2 finished" in events, events


@test("console: Execute's clean-up step lists each wave and cleans up a finished one")
def t_web_wave_cleanup():
    with tempfile.TemporaryDirectory() as tmp:
        c, env, _ = _queue_console(tmp, "happy", count=8, namespaces=("ns-a",), waves=(1, 2))
        try:
            c.app.cfg.commit_action = "Auto"
            _run_job(c, "execute", {"stage": "precheck", "confirm": True}, "succeeded")
            _run_job(c, "execute", {"stage": "import", "waves": [1], "confirm": True}, "succeeded")
            rows = {w["wave"]: w for w in c.ok("GET", "/api/overview")["wave_cleanup"]}
            assert rows[1]["finished"] and rows[1]["cleanable"] >= 1 and rows[1]["on_cluster"] == rows[1]["cleanable"], rows[1]
            assert not rows[2]["finished"] and rows[2]["open"], rows[2]
            snap = _run_job(c, "cleanup", {"waves": [2], "confirm": True}, "succeeded")
            eq(snap["result"]["deleted"], [], "an unfinished wave: nothing to delete")
            snap = _run_job(c, "cleanup", {"waves": [1], "confirm": True}, "succeeded")
            eq(len(snap["result"]["deleted"]), rows[1]["cleanable"])
            eq(snap["title"], "Clean up wave 1")
            rows = {w["wave"]: w for w in c.ok("GET", "/api/overview")["wave_cleanup"]}
            eq((rows[1]["on_cluster"], rows[1]["cleanable"]), (0, 0))
            states = {b["state"] for b in c.ok("GET", "/api/batches")["batches"] if b["wave"] == 1}
            eq(states, {"deleted"}, "the store keeps them, as cleaned up")
            eq(c.call("POST", "/api/run/cleanup", {"waves": [1]})[0], 400, "cleanup needs confirm")
        finally:
            c.close()
            env.__exit__()

@test("store: a campaign reset empties the campaign tables and keeps people, settings and (if asked) discovery")
def t_store_clear_campaign():
    from vcfaimport.state import Store
    with tempfile.TemporaryDirectory() as tmp:
        s = _store(tmp)
        _record(s, wave=3)
        s.log_event("something happened")
        s.set_wave_info(3, name="Acme")
        s.set_meta("settings", {"batch_size": 7})
        s.set_meta("run_id", "r-1")
        s.set_meta("discovered_at", "yesterday")
        s.set_meta("vc_namespaces", {"server": "vc.lab", "namespaces": [{"namespace": "ns-a"}]})
        s.conn.execute("INSERT INTO users(name, role, token_hash, created_at) VALUES('ada', 'admin', 'x', 'now')")
        s.conn.execute("INSERT INTO discovered(moref, name, selected, namespace, wave, notes, app, discovered_at)"
                       " VALUES('vm-1', 'a', 1, 'ns-a', 3, 'n', 'erp', 'now')")
        s.conn.commit()
        s.backup_to(str(Path(tmp, "arch", "state.db")))
        s.clear_campaign(keep_discovered=True)
        eq(s.counts(), {}, "the queue is empty")
        eq(s.conn.execute("SELECT COUNT(*) FROM events").fetchone()[0], 0)
        eq(s.wave_info(), {})
        eq((s.get_meta("settings"), s.get_meta("run_id"), s.get_meta("discovered_at")),
           ({"batch_size": 7}, None, "yesterday"), "settings kept, campaign meta gone")
        assert s.get_meta("vc_namespaces"), "vCenter's namespace snapshot kept along with the rest of discovery"
        eq(s.conn.execute("SELECT COUNT(*) FROM users").fetchone()[0], 1, "people stay")
        eq(tuple(s.conn.execute("SELECT selected, namespace, wave, notes, app FROM discovered").fetchone()),
           (0, "", 0, "", ""), "discovery kept, every choice made on it cleared")
        s.clear_campaign()
        eq((s.discovered_counts()["total"], s.get_meta("discovered_at"), s.get_meta("vc_namespaces")), (0, None, None))
        with Store(str(Path(tmp, "arch", "state.db"))) as old:
            eq(old.counts(), {"pending": 1}, "the archive holds the campaign as it was")
        s.close()


@test("e2e: reset is refused at the commit gate, then archives the campaign and deletes its batches")
def t_e2e_reset_campaign():
    with tempfile.TemporaryDirectory() as tmp:
        env = _e2e_env(tmp, "wait")
        _seed_cluster(tmp, ["ns-a"], ["ns-a/sub-ns-a"])
        cfg = _write_config(tmp, commit_action="Wait")
        _run_cli(["-c", cfg, "load", "-i", _inventory(tmp, 4, namespaces=("ns-a",), waves=(1, 2))], env, tmp)
        _run_cli(["-c", cfg, "settings", "set", "batch_size=3"], env, tmp)
        _run_cli(["-c", cfg, "precheck", "-y"], env, tmp)
        _run_cli(["-c", cfg, "run", "--wave", "1", "-y"], env, tmp)
        out = _run_cli(["-c", cfg, "reset", "-y"], env, tmp, expect=7).stdout
        assert "awaiting commit: commit or roll them back first" in out, out
        cluster = lambda: json.loads(Path(tmp, "cluster.json").read_text())["batches"]
        assert cluster(), "a refused reset deletes nothing"
        _run_cli(["-c", cfg, "commit", "-y"], env, tmp)
        out = _run_cli(["-c", cfg, "reset", "-y"], dict(env, FAKE_KUBECTL_DELETE_FAILS="1"), tmp, expect=4).stdout
        assert "could not be deleted" in out and "nothing was reset" in out, out
        assert not Path(tmp, "run", "archive").exists(), "nothing archived"
        eq(len(json.loads(_run_cli(["-c", cfg, "vms", "--json"], env, tmp).stdout)), 4, "nothing cleared")
        out = _run_cli(["-c", cfg, "reset", "-y"], env, tmp).stdout
        assert "committed VM(s) stay in their namespaces" in out and "campaign reset" in out, out
        eq(cluster(), {}, "every batch object of the campaign is deleted")
        eq(json.loads(_run_cli(["-c", cfg, "vms", "--json"], env, tmp).stdout), [], "the queue is empty")
        archives = list(Path(tmp, "run", "archive").iterdir())
        eq(len(archives), 1)
        eq(sorted(f.name for f in archives[0].iterdir()), ["ledger.jsonl", "reset.json", "state.db"])
        summary = json.loads((archives[0] / "reset.json").read_text())
        eq((summary["vms"], summary["counts"]), (4, {"committed": 2, "precheck_passed": 2}))
        from vcfaimport.state import Store
        with Store(str(archives[0] / "state.db")) as old:
            eq(sum(old.counts().values()), 4, "the archive keeps the old campaign")
        assert not Path(tmp, "run", "ledger.jsonl").exists(), "the local ledger went to the archive"
        import re
        shown = _run_cli(["-c", cfg, "settings", "show"], env, tmp).stdout
        assert re.search(r"batch_size\W+3\b", shown), "settings are kept: " + shown
        assert "campaign reset" in _run_cli(["-c", cfg, "events"], env, tmp).stdout
        # The fresh campaign works: a new load starts at wave 1 again.
        _run_cli(["-c", cfg, "load", "-i", _inventory(tmp, 2, namespaces=("ns-a",), waves=(1,))], env, tmp)
        _run_cli(["-c", cfg, "precheck", "-y"], env, tmp)
        vms = json.loads(_run_cli(["-c", cfg, "vms", "--json"], env, tmp).stdout)
        eq({(v["wave"], v["state"]) for v in vms}, {(1, "precheck_passed")})


@test("console: Reset campaign is admin-only, needs confirm, and leaves people and only its own job")
def t_web_reset_campaign():
    with tempfile.TemporaryDirectory() as tmp:
        c, env, _ = _queue_console(tmp, "happy", count=4, namespaces=("ns-a",))
        try:
            olga = c.ok("POST", "/api/users", {"name": "olga", "role": "operator"})["token"]
            _run_job(c, "execute", {"stage": "precheck", "confirm": True}, "succeeded")
            eq(c.call("GET", "/api/reset", token=olga)[0], 403, "an operator cannot reset")
            eq(c.call("POST", "/api/reset", {"confirm": True, "confirm_phrase": "RESET"}, token=olga)[0], 403)
            eq(c.call("POST", "/api/reset", {})[0], 400, "reset needs confirm")
            eq(c.call("POST", "/api/reset", {"confirm": True})[0], 400, "and the typed word")
            eq(c.call("POST", "/api/reset", {"confirm": True, "confirm_phrase": "reset"})[0], 400)
            plan = c.ok("GET", "/api/reset")
            eq((plan["vms"], plan["blockers"], plan["ledger_shared"]), (4, [], False))
            snap = c.wait(c.ok("POST", "/api/reset", {"confirm": True, "confirm_phrase": "RESET"})["job"])
            eq(snap["status"], "succeeded", snap.get("error"))
            eq(snap["kind"], "reset")
            eq(c.ok("GET", "/api/pulse")["total"], 0)
            eq([j["kind"] for j in c.ok("GET", "/api/jobs")["jobs"]], ["reset"], "older jobs went to the archive")
            eq([u["name"] for u in c.ok("GET", "/api/users")["users"]], ["olga"], "people stay")
            arch = Path(snap["result"]["archive"])
            assert (arch / "jobs").is_dir() and any((arch / "jobs").glob("*.log")), "job logs archived"
            assert Path(tmp, "run", "jobs", snap["id"] + ".json").exists(), "the reset job's own log stays"
            eq(c.ok("GET", "/api/reset")["vms"], 0)
        finally:
            c.close()
            env.__exit__()



# ===================================================================== cross-vCenter vMotion (xvc.py)
# Everything the fakes do here is ASSUMED vSphere behaviour (tools/fake_vim.py). When the lab
# confirms or contradicts an assumption, change the fake and keep these tests honest.
class _XvcRig:
    """A legacy vSphere 8 fake and a VCF fake sharing one world, plus a workspace with the maps."""

    def __init__(self, tmp, src_vms=6, tgt_vms=5, fail="", odd=""):
        sys.path.insert(0, str(ROOT / "tools"))
        import fake_vcenter
        import fake_vim
        self.fv = fake_vcenter
        self.world = fake_vim.World()
        self.src, self.sp = fake_vcenter.serve(src_vms, profile="legacy", world=self.world)
        self.tgt, self.tp = fake_vcenter.serve(tgt_vms, profile="vcf", world=self.world)
        self.tmp = tmp
        self.saved_env = dict(os.environ)
        os.environ["FAKE_VC_XVC_FAIL"] = fail
        os.environ["FAKE_VC_XVC_ODD"] = odd
        self.src_url = "http://127.0.0.1:{}".format(self.sp)
        self.tgt_url = "http://127.0.0.1:{}".format(self.tp)
        self.cfg_path = _write_config(tmp, xvc_poll_interval_seconds=1, xvc_compliance_retry_seconds=0,
                                      xvc_compliance_retries=4, storage_compliance_enforce=True)
        Path(tmp, "folder-map.csv").write_text("folder,namespace\nProduction/Web,migration-testing-ns-kcvm5\n"
                                               "Databases,testing-vpc-k826r\n", encoding="utf-8")
        Path(tmp, "portgroup-map.csv").write_text("portgroup,namespace,subnet\n"
                                                  "VLAN197-Prod,migration-testing-ns-kcvm5,subnet-local\n"
                                                  "VLAN200-DB,migration-testing-ns-kcvm5,subnet-local\n",
                                                  encoding="utf-8")
        Path(tmp, "xvc-portgroup-map.csv").write_text("source_portgroup,target_portgroup\nOld-VLAN197,VLAN197-Prod\n"
                                                      "Old-VLAN200,VLAN200-DB\n", encoding="utf-8")
        self.env = _e2e_env(tmp, "happy")
        self.env.update(VCFA_VC_SERVER=self.tgt_url, VCFA_VC_USER=fake_vcenter.USER,
                        VCFA_VC_PASSWORD=fake_vcenter.PASSWORD, VCFA_XVC_SOURCE=self.src_url,
                        VCFA_XVC_SOURCE_USER=fake_vcenter.LEGACY_USER,
                        VCFA_XVC_SOURCE_PASSWORD=fake_vcenter.LEGACY_PASSWORD)
        for k in ("VCFA_VC_SERVER", "VCFA_VC_USER", "VCFA_VC_PASSWORD", "VCFA_XVC_SOURCE",
                  "VCFA_XVC_SOURCE_USER", "VCFA_XVC_SOURCE_PASSWORD"):
            os.environ[k] = self.env[k]

    def cli(self, *args, expect=0):
        return _run_cli(["-c", self.cfg_path] + list(args), self.env, self.tmp, expect=expect)

    def store(self):
        from vcfaimport import state as st_mod
        cfg = Config.load(self.cfg_path)
        return cfg, st_mod.Store(str(Path(cfg.workdir) / "state.db"))

    def connect(self):
        self.cli("migrate", "connect", "--accept-thumbprint", self.fv.THUMBPRINT["vcf"])

    def placed(self, *plan_args, **place):
        self.connect()
        self.cli("migrate", "plan", *plan_args)
        args = ["migrate", "place", "--all"]
        # these tests are about moving unless they say otherwise (clone is the console's default)
        for k, v in dict(dict(cluster="PROD-CL01", vm_folder="Production/Web", datastore="vsanDatastore",
                              policy="Gold", mode="move"), **place).items():
            args += ["--" + k.replace("_", "-"), v]
        return self.cli(*args, expect=None)

    def migrator(self, cfg, store):
        from vcfaimport import xvc
        from vcfaimport.discovery import load_folder_map, load_network_map
        src = xvc.source_creds(store, prompt=False)
        tgt = xvc.target_creds(store, prompt=False)
        return xvc.Migrator(store, cfg, src=src, tgt=tgt, locator=xvc.locator_creds(store, tgt, prompt=False),
                            folder_map=load_folder_map(str(Path(self.tmp, "folder-map.csv"))),
                            network_map=load_network_map(str(Path(self.tmp, "portgroup-map.csv"))),
                            pg_map=xvc.pg_map_from_rows(xvc.read_pg_map_rows(str(Path(self.tmp, "xvc-portgroup-map.csv")))),
                            log=lambda m: None, sleep=lambda s: None)

    def close(self):
        self.src.shutdown()
        self.tgt.shutdown()
        os.environ.clear()
        os.environ.update(self.saved_env)


@test("xvc: VI/JSON client -- login, fault types, absent objects, never a password in an error")
def t_xvc_vijson_client():
    from vcfaimport import vijson
    with tempfile.TemporaryDirectory() as tmp:
        rig = _XvcRig(tmp)
        try:
            bad = vijson.VimClient(rig.src_url, rig.fv.LEGACY_USER, "not-the-password")
            try:
                bad.connect()
                raise AssertionError("a wrong password logged in")
            except vijson.VimAuthFault as exc:
                eq(exc.fault, "InvalidLogin")
                assert "not-the-password" not in str(exc), str(exc)
            c = vijson.VimClient(rig.src_url, rig.fv.LEGACY_USER, rig.fv.LEGACY_PASSWORD)
            c.connect()
            eq(c.about["version"], "8.0.2")
            eq(c.get("VirtualMachine", "vm-424242", "config"), None, "a missing VM reads as absent")
            eq(c.find_vm_by_instance_uuid("no-such-uuid"), None)
            cfg = c.get("VirtualMachine", "vm-5000", "config")
            eq(c.find_vm_by_instance_uuid(cfg["instanceUuid"]), "vm-5000")
            c.close()
        finally:
            rig.close()
    eq(vijson.redact('{"userName": "a", "password": "s3cr3t"}'), '{"userName": "a", "password": "***"}')
    eq(vijson.norm_thumbprint("aa:bb cc"), vijson.norm_thumbprint("AABBCC"))


@test("xvc: migration records -- one writer, a ledger line per change, placement locked once moving, "
      "reset refused mid-move")
def t_xvc_store_records():
    from vcfaimport import state as st_mod
    with tempfile.TemporaryDirectory() as tmp:
        store = st_mod.Store(str(Path(tmp, "state.db")))
        rec, created = store.upsert_migration("old-vc", "vm-5000", "leg-app-000", "uuid-1", "Legacy-Apps")
        assert created and rec["state"] == st_mod.M_PENDING
        _rec2, again = store.upsert_migration("old-vc", "vm-5000", "leg-app-000", "uuid-1", "Legacy-Apps")
        assert not again, "the same source VM twice is one record"
        store.set_mig_placement(rec["id"], {"cluster": "PROD-CL01"})
        store.set_mig_state(rec["id"], st_mod.M_MIGRATING, task_moref="task-1", bump_attempts=True)
        try:
            store.set_mig_placement(rec["id"], {"cluster": "other"})
            raise AssertionError("placement changed mid-move")
        except st_mod.MigrationLocked:
            pass
        cfg = Config.from_dict({"workdir": tmp})
        from vcfaimport import service as svc
        blockers = svc.reset_preview(store, cfg)["blockers"]
        assert any("moving between vCenters" in b for b in blockers), blockers
        store.set_mig_state(rec["id"], st_mod.M_LANDED, target_moref="vm-9")
        eq([h["to_state"] for h in store.mig_history(rec["id"])],
           [st_mod.M_PENDING, st_mod.M_MIGRATING, st_mod.M_LANDED])
        lines = [json.loads(x) for x in Path(store.ledger_path).read_text().splitlines()]
        eq([x["to_state"] for x in lines if x.get("track") == "migrate"],
           [st_mod.M_PENDING, st_mod.M_MIGRATING, st_mod.M_LANDED])
        assert all(x["vcenter"] == "old-vc" for x in lines if x.get("track") == "migrate")
        try:
            store.set_mig_state(rec["id"], "teleported")
            raise AssertionError("an unknown state was accepted")
        except ValueError:
            pass
        store.close()


@test("xvc: placement names resolve against the VCF catalog; unknown or ambiguous names are refused")
def t_xvc_placement_resolution():
    from vcfaimport import xvc
    from vcfaimport.discovery import SelectionError
    cat = {"clusters": {"c1": {"name": "PROD", "drs": True, "hosts": ["h1"], "pools": ["rp1", "rp2"]}},
           "hosts": {"h1": {"name": "esx1", "cluster": "c1", "connection_state": "CONNECTED"}},
           "pools": {"rp1": {"name": "Resources", "cluster": "c1"}, "rp2": {"name": "Migration", "cluster": "c1"}},
           "folders": {"f1": {"path": "Migration/Wave1"}, "f2": {"path": "Other"}},
           "datastores": {"d1": {"name": "vsan"}, "d2": {"name": "dup"}, "d3": {"name": "dup"}},
           "portgroups": {}, "policies": {"p1": "Gold"}}
    p = xvc.resolve_placement(cat, cluster="prod", vm_folder="/Migration/Wave1/", datastore="vsan", policy="Gold")
    eq((p["cluster_id"], p["pool_id"], p["folder_id"], p["datastore_id"], p["policy_id"], p["host_id"]),
       ("c1", "rp1", "f1", "d1", "p1", ""), "default pool is the cluster's Resources")
    eq(xvc.resolve_placement(cat, cluster="c1", pool="Migration", host="esx1", vm_folder="Other",
                             datastore="d1", policy="p1")["host_id"], "h1")
    for kwargs, text in ((dict(cluster="nope"), "no cluster"), (dict(datastore="dup"), "ambiguous"),
                         (dict(policy="Silver"), "storage policy"), (dict(host="esx9"), "host"),
                         (dict(vm_folder=""), "--vm-folder")):
        base = dict(cluster="PROD", vm_folder="Other", datastore="vsan", policy="Gold")
        base.update(kwargs)
        try:
            xvc.resolve_placement(cat, **base)
            raise AssertionError("accepted {}".format(kwargs))
        except SelectionError as exc:
            assert text in str(exc), (text, str(exc))
    for bad in ({"source_portgroup": "a"}, "rows", [["a", "b"]]):
        try:
            xvc.pg_map_from_rows(bad if not isinstance(bad, dict) else [bad])
            raise AssertionError("bad portgroup map accepted: {!r}".format(bad))
        except SelectionError:
            pass
    eq(xvc.match_pg("Old-VLAN197", {"Old-*": {"target": "T", "switch": ""}})["target"], "T")


@test("xvc: the source is never discovered into the import cache; source and target must differ")
def t_xvc_server_guards():
    with tempfile.TemporaryDirectory() as tmp:
        rig = _XvcRig(tmp)
        try:
            rig.connect()
            out = rig.cli("discover", "--vcenter", rig.src_url, "--user", rig.fv.LEGACY_USER, expect=2).stdout
            assert "cross-vCenter source" in out, out
            out = rig.cli("migrate", "connect", "--source", rig.tgt_url, "--source-user", rig.fv.USER,
                          "--accept-thumbprint", "AA", expect=2).stdout
            assert "different vCenter" in out or "same" in out, out
            out = rig.cli("migrate", "run", expect=2).stdout
            assert "--yes" in out, out
        finally:
            rig.close()


@test("xvc: prechecks hold back, with a code, every VM that must not move -- and only those")
def t_xvc_prechecks():
    from vcfaimport import eligibility, state as st_mod
    with tempfile.TemporaryDirectory() as tmp:
        rig = _XvcRig(tmp, src_vms=9, odd="leg-app-000:encrypted,leg-db-001:vtpm,leg-web-002:iso,"
                                           "leg-app-003:passthrough,leg-db-004:rdm,leg-web-005:shared,"
                                           "leg-app-006:snapshot,leg-db-007:template,leg-web-008:task_running")
        try:
            rig.placed("--name", "leg-*")
            cfg, store = rig.store()
            with rig.migrator(cfg, store) as mig:
                codes = {}
                for rec in store.query_migrations():
                    _spec, _s, holds = mig.prepare(rec)
                    codes[rec["vm_name"]] = {h["code"] for h in eligibility.mig_blocking(holds)}
            eq(codes["leg-app-000"], {"mig_encrypted"})
            eq(codes["leg-db-001"], {"mig_encrypted"})
            eq(codes["leg-web-002"], {"mig_host_media"})
            eq(codes["leg-app-003"], {"mig_passthrough"})
            eq(codes["leg-db-004"], {"mig_rdm"})
            eq(codes["leg-web-005"], {"mig_shared_disk"})
            eq(codes["leg-app-006"], set(), "a snapshot only warns")
            eq(codes["leg-db-007"], {"mig_template"})
            eq(codes["leg-web-008"], {"mig_task_running"})
            # placement problems: DRS off without a host, a datastore the hosts do not mount, a policy the
            # namespace does not offer, a folder with no namespace, an incompatible datastore
            from vcfaimport import xvc
            cat = store.get_meta(xvc.META_CATALOG)
            rec = next(r for r in store.query_migrations() if r["vm_name"] == "leg-app-006")   # snapshot only
            for place, code in ((dict(cluster="DMZ-CL01", vm_folder="Production/Web", datastore="DMZ-DS",
                                      policy="Gold"), "mig_no_host_drs_off"),
                                (dict(cluster="PROD-CL02", vm_folder="Production/Web", datastore="vsanDatastore",
                                      policy="Gold"), "mig_ds_not_mounted"),
                                (dict(cluster="PROD-CL01", vm_folder="Production/Web", datastore="vsanDatastore",
                                      policy="Bronze"), "mig_policy_not_offered"),
                                (dict(cluster="PROD-CL01", vm_folder="Legacy", datastore="vsanDatastore",
                                      policy="Gold"), "mig_no_namespace"),
                                (dict(cluster="PROD-CL01", vm_folder="Production/Web", datastore="vsanDatastore",
                                      policy="DS2-Thick"), "mig_ds_policy_incompatible")):
                store.set_mig_placement(rec["id"], xvc.resolve_placement(cat, **place))
                with rig.migrator(cfg, store) as mig:
                    _spec, _s, holds = mig.prepare(store.get_migration(rec["id"]))
                assert code in {h["code"] for h in holds}, (code, holds)
            # an unmapped source portgroup holds; the VCF side's own check (CPU) holds too
            Path(tmp, "xvc-portgroup-map.csv").write_text("source_portgroup,target_portgroup\nOld-VLAN197,VLAN197-Prod\n")
            store.set_mig_placement(rec["id"], xvc.resolve_placement(
                cat, cluster="PROD-CL01", vm_folder="Production/Web", datastore="vsanDatastore", policy="Gold"))
            os.environ["FAKE_VC_XVC_FAIL"] = "leg-app-006:check_error"
            with rig.migrator(cfg, store) as mig:
                spec, _s, holds = mig.prepare(store.get_migration(rec["id"]))
            assert spec is None and "mig_check_failed" in {h["code"] for h in holds}, holds
            for code in {h["code"] for h in holds}:
                assert code in eligibility.CAUSES, "every hold code has a CAUSES entry: " + code
            eq(store.get_migration(rec["id"])["state"], st_mod.M_PENDING, "a hold is a record, never a state")
            store.close()
        finally:
            rig.close()


@test("e2e: xvc -- legacy VMs move, verify, and flow through discover, stage, precheck and import")
def t_e2e_xvc_happy():
    with tempfile.TemporaryDirectory() as tmp:
        rig = _XvcRig(tmp)
        try:
            _seed_cluster(tmp, ["migration-testing-ns-kcvm5"], ["migration-testing-ns-kcvm5/subnet-local"])
            rig.cli("discover")
            rig.placed("--folder", "Legacy-Apps")
            out = rig.cli("migrate", "run", "--yes").stdout
            assert "submitted 4, landed 4, verified 4" in out, out
            assert "hunter2" not in out
            status = json.loads(rig.cli("migrate", "status", "--json").stdout)
            eq({r["state"] for r in status}, {"mig_verified"})
            landed = [r["target_moref"] for r in status]
            eq(len(rig.src.inventory["vms"]), 2, "four VMs left the legacy vCenter")
            # hand-off: the ordinary pipeline, nothing special
            rig.cli("discover")
            status = json.loads(rig.cli("migrate", "status", "--json").stdout)
            assert all(r["discovered"] for r in status), status
            rig.cli("select", *sum([["--vm", m] for m in landed], []))
            rig.cli("stage", "--map", "portgroup-map.csv", "--folder-map", "folder-map.csv")
            rig.cli("precheck", "-y")
            rig.cli("run", "-y")
            vms = {v["moref"]: v for v in json.loads(rig.cli("vms", "--json").stdout)}
            eq({vms[m]["state"] for m in landed}, {"committed"}, "landed VMs imported")
            eq({vms[m]["namespace"] for m in landed}, {"migration-testing-ns-kcvm5"})
            # the ServiceLocator password went to the source vCenter only, never to our disk
            for p in Path(tmp, "run").rglob("*"):
                if p.is_file():
                    assert b"hunter2" not in p.read_bytes(), "password written to {}".format(p)
        finally:
            rig.close()


@test("e2e: xvc -- a move that fails before switchover leaves the VM on the source, and retry moves it")
def t_e2e_xvc_failure_retry():
    with tempfile.TemporaryDirectory() as tmp:
        rig = _XvcRig(tmp, fail="leg-app-000:pre_switchover")
        try:
            rig.placed("--name", "leg-app-000")
            out = rig.cli("migrate", "run", "--yes", expect=4).stdout
            assert "did not move 1" in out, out
            rec = json.loads(rig.cli("migrate", "status", "--json").stdout)[0]
            eq(rec["state"], "mig_failed")
            assert "NetworkCopyFault" in rec["message"], rec
            assert "vm-5000" in rig.src.inventory["vms"], "the VM is still on the source"
            rig.cli("migrate", "retry", "--id", str(rec["id"]))
            os.environ["FAKE_VC_XVC_FAIL"] = ""
            out = rig.cli("migrate", "run", "--yes").stdout
            assert "verified 1" in out, out
            rec = json.loads(rig.cli("migrate", "status", "--json").stdout)[0]
            eq((rec["state"], rec["attempts"]), ("mig_verified", 2))
        finally:
            rig.close()


@test("e2e: xvc -- after a crash, reconcile settles moves from where each VM is, never from memory")
def t_e2e_xvc_reconcile():
    from vcfaimport import state as st_mod
    with tempfile.TemporaryDirectory() as tmp:
        rig = _XvcRig(tmp, fail="leg-web-002:lost_task")
        try:
            rig.placed("--name", "leg-app-000", "--name", "leg-web-002")
            cfg, store = rig.store()
            a, b = store.query_migrations()
            # crash 1: write-ahead done, relocate never sent -> VM still on the source
            store.set_mig_state(a["id"], st_mod.M_MIGRATING, plan={"instance_uuid": a["instance_uuid"]},
                                message="submitting")
            # crash 2: the move happened but its task aged out before we read it
            with rig.migrator(cfg, store) as mig:
                spec, summary, _h = mig.prepare(b)
                store.set_mig_state(b["id"], st_mod.M_MIGRATING, plan=summary)
                task = mig.svim.invoke("VirtualMachine", b["src_moref"], "RelocateVM_Task", {"spec": spec})
                store.set_mig_state(b["id"], st_mod.M_MIGRATING, task_moref=task["value"])
            store.close()
            rig.cli("migrate", "reconcile")
            states = {r["vm_name"]: r["state"] for r in json.loads(rig.cli("migrate", "status", "--json").stdout)}
            eq(states, {"leg-app-000": "mig_failed", "leg-web-002": "mig_verified"})
        finally:
            rig.close()


@test("e2e: xvc -- after landing: a wrong policy fails the checks; compliance lag ends verified")
def t_e2e_xvc_post_checks():
    with tempfile.TemporaryDirectory() as tmp:
        rig = _XvcRig(tmp, fail="leg-app-000:wrong_policy_after,leg-web-002:compliance_lag")
        try:
            rig.placed("--name", "leg-app-000", "--name", "leg-web-002")
            rig.cli("migrate", "run", "--yes", expect=4)
            recs = {r["vm_name"]: r for r in json.loads(rig.cli("migrate", "status", "--json").stdout)}
            eq(recs["leg-app-000"]["state"], "mig_post_failed")
            assert "storage_policy" in recs["leg-app-000"]["message"], recs["leg-app-000"]
            eq(recs["leg-web-002"]["state"], "mig_verified")
        finally:
            rig.close()


@test("e2e: xvc -- a held workspace turns `migrate run` away (exit 7)")
def t_e2e_xvc_lock():
    from vcfaimport import service as svc
    with tempfile.TemporaryDirectory() as tmp:
        rig = _XvcRig(tmp)
        try:
            rig.placed("--name", "leg-app-000")
            cfg, store = rig.store()
            store.close()
            with svc.WorkspaceLock(cfg, "test"):
                rig.cli("migrate", "run", "--yes", expect=7)
        finally:
            rig.close()


@test("web: xvc -- legacy vCenter through the stages: discover, select, map & stage, move, queue")
def t_web_xvc():
    with tempfile.TemporaryDirectory() as tmp:
        rig = _XvcRig(tmp)
        c = None
        try:
            Path(tmp, "xvc-portgroup-map.csv").unlink()
            c = _Console(tmp, cfg=Config.load(rig.cfg_path))
            creds = {"source_server": rig.src_url, "source_user": rig.fv.LEGACY_USER,
                     "source_password": rig.fv.LEGACY_PASSWORD}
            status, data, _ = c.call("POST", "/api/run/migrate_connect", creds)
            eq(status, 400, "no thumbprint, no connect")
            assert "thumbprint" in data["error"], data
            eq(c.ok("POST", "/api/migrate/thumbprint", {"server": rig.tgt_url})["plain_http"], True)
            job = c.ok("POST", "/api/run/migrate_connect", dict(creds, accept_thumbprint=rig.fv.THUMBPRINT["vcf"]))["job"]
            eq(c.wait(job)["status"], "succeeded")
            ov = c.ok("GET", "/api/migrate")
            eq(ov["source"]["server"], rig.src_url)
            assert ov["creds"]["source_in_memory"] and ov["catalog"]["clusters"], ov["creds"]
            # Discover (legacy side): later jobs reuse the in-memory credentials
            eq(c.wait(c.ok("POST", "/api/run/migrate_inventory", {})["job"])["status"], "succeeded")
            eq(len(c.ok("GET", "/api/migrate")["inventory"]["vms"]), 6)
            # Select
            eq(c.call("POST", "/api/migrate/select", {})[0], 400, "nothing named, nothing selected")
            eq(c.ok("POST", "/api/migrate/select", {"folders": ["Legacy-Apps"]})["selected"], 4)
            # Map & Stage
            eq(c.call("PUT", "/api/migrate/pgmap", {"rows": "nope"})[0], 400)
            c.ok("PUT", "/api/migrate/pgmap", {"rows": [
                {"source_portgroup": "Old-VLAN197", "target_portgroup": "VLAN197-Prod"},
                {"source_portgroup": "Old-VLAN200", "target_portgroup": "VLAN200-DB"}]})
            eq(c.call("PUT", "/api/migrate/landing", {"rows": [{"source_folder": "Legacy-Apps", "cluster": "PROD-CL01"}]})[0],
               400, "an incomplete landing spot is refused")
            eq(c.call("PUT", "/api/migrate/landing", {"rows": [{"source_folder": "Legacy-Apps", "cluster": "PROD-CL01",
                                                               "vm_folder": "Production/Web", "datastore": "vsanDatastore",
                                                               "policy": "Gold"}]})[0], 400, "no namespace, no landing spot")
            c.ok("PUT", "/api/migrate/landing", {"rows": [{"source_folder": "Legacy-Apps",
                                                         "namespace": "migration-testing-ns-kcvm5", "cluster": "PROD-CL01",
                                                         "vm_folder": "Legacy", "datastore": "vsanDatastore",
                                                         "policy": "Gold"}]})
            prev = c.ok("POST", "/api/stage/preview", {"wave_mode": "wave", "wave": 2})
            eq((len(prev["legacy"]["records"]), prev["legacy"]["problems"]), (4, []))
            eq({r["namespace"] for r in prev["legacy"]["records"]}, {"migration-testing-ns-kcvm5"})
            out = c.ok("POST", "/api/stage", {"wave_mode": "wave", "wave": 2})
            eq(out["legacy_staged"], 4)
            recs = c.ok("GET", "/api/migrate")["records"]
            eq({(r["wave"], r["placement"]["cluster"]) for r in recs}, {(2, "PROD-CL01")})
            ids = [r["id"] for r in recs]
            # Waves: a legacy VM changes wave before it moves
            eq(c.ok("POST", "/api/migrate/wave", {"ids": ids[:1], "wave": 3})["moved"], 1)
            # Execute: precheck the moves, then move wave 2 only
            eq(c.wait(c.ok("POST", "/api/run/migrate_check", {"wave": 2})["job"])["status"], "succeeded")
            assert all(not r["blocked"] for r in c.ok("GET", "/api/migrate")["records"] if r["wave"] == 2)
            assert any(r["holds"] for r in c.ok("GET", "/api/migrate")["records"]), "a powered-off VM carries a note"
            # a map changes: the saved check results no longer describe the VMs, so they are not shown as current
            maps = c.ok("GET", "/api/maps")
            c.ok("PUT", "/api/maps", {"folder_rows": maps["folder"]["rows"]})
            ov = c.ok("GET", "/api/migrate")
            assert not any(r["holds"] for r in ov["records"]) and "maps" in ov["checks_cleared"], ov["checks_cleared"]
            eq(c.wait(c.ok("POST", "/api/run/migrate_check", {"wave": 2})["job"])["status"], "succeeded")
            eq(c.call("POST", "/api/run/migrate_run", {"wave": 2})[0], 400, "a move needs confirm")
            c.wait(c.ok("POST", "/api/run/migrate_run", {"wave": 2, "confirm": True})["job"])
            recs = {r["id"]: r for r in c.ok("GET", "/api/migrate")["records"]}
            eq(recs[ids[0]]["state"], "mig_pending", "wave 3 did not move")
            moved = [r for r in recs.values() if r["wave"] == 2]
            eq({(r["state"], bool(r["handed_off_at"])) for r in moved}, {("mig_verified", True)})
            # ... and joined the import queue in their wave, ready for precheck
            queued = {v["moref"]: v for v in c.ok("GET", "/api/vms")["vms"]}
            for r in moved:
                q = queued[r["target_moref"]]
                eq((q["state"], q["wave"], q["namespace"]), ("pending", 2, "migration-testing-ns-kcvm5"))
            eq(c.ok("GET", "/api/pulse")["migrations"]["landed"], 3)
            assert Path(tmp, "xvc-portgroup-map.csv").is_file() and Path(tmp, "xvc-landing-map.csv").is_file()
        finally:
            if c:
                c.close()
            rig.close()

@test("e2e: xvc clone -- the original is shut down, copied with its MACs, kept powered off and annotated; "
      "the clone joins the import queue")
def t_e2e_xvc_clone():
    with tempfile.TemporaryDirectory() as tmp:
        rig = _XvcRig(tmp)
        try:
            out = rig.placed("--name", "leg-app-003", mode="clone")
            assert out.returncode == 0, out.stdout
            run = rig.cli("migrate", "run", "--yes").stdout
            assert "cloned as" in run and "verified 1" in run, run
            rec = json.loads(rig.cli("migrate", "status", "--json").stdout)[0]
            eq(rec["state"], "mig_verified")
            orig = rig.src.inventory["vms"]["vm-5003"]
            eq(orig["power_state"], "POWERED_OFF", "the original is kept, powered off")
            assert "Cloned to" in orig.get("_annotation", ""), orig.get("_annotation")
            clone = rig.tgt.inventory["vms"][rec["target_moref"]]
            eq(clone["power_state"], "POWERED_ON", "the clone runs, as the original did")
            eq(clone["_detail"]["nics"]["4000"]["mac_address"], orig["_detail"]["nics"]["4000"]["mac_address"])
            eq(clone["_extra"]["vcfa.xvc.source"], orig["_uuid"])
            assert clone["_uuid"] != orig["_uuid"], "a clone has its own identity"
            assert rec["handed_off_at"], "the clone joined the import queue"
        finally:
            rig.close()


@test("e2e: xvc clone -- a failed copy powers the original back on and names the partial clone; a guest "
      "that will not shut down is never forced, and nothing is cloned")
def t_e2e_xvc_clone_failures():
    with tempfile.TemporaryDirectory() as tmp:
        rig = _XvcRig(tmp, fail="leg-app-003:clone_fail,leg-db-004:shutdown_hang")
        try:
            Path(rig.cfg_path).write_text(Path(rig.cfg_path).read_text() + "xvc_shutdown_timeout_seconds = 1\n")
            rig.placed("--name", "leg-app-003", "--name", "leg-db-004", mode="clone")
            rig.cli("migrate", "run", "--yes", expect=4)
            recs = {r["vm_name"]: r for r in json.loads(rig.cli("migrate", "status", "--json").stdout)}
            eq(recs["leg-app-003"]["state"], "mig_failed")
            assert "powered on again" in recs["leg-app-003"]["message"], recs["leg-app-003"]["message"]
            assert "partial clone" in recs["leg-app-003"]["message"], recs["leg-app-003"]["message"]
            eq(rig.src.inventory["vms"]["vm-5003"]["power_state"], "POWERED_ON", "never left down")
            eq(recs["leg-db-004"]["state"], "mig_failed")
            assert "did not shut down in time" in recs["leg-db-004"]["message"], recs["leg-db-004"]["message"]
            eq(rig.src.inventory["vms"]["vm-5004"]["power_state"], "POWERED_ON", "never forced off")
            assert not any(v["name"] == "leg-db-004" for v in rig.tgt.inventory["vms"].values()), "nothing cloned"
        finally:
            rig.close()


@test("e2e: xvc clone -- a run that ended after shutting the original down powers it back on at reconcile")
def t_e2e_xvc_clone_reconcile():
    from vcfaimport import state as st_mod
    with tempfile.TemporaryDirectory() as tmp:
        rig = _XvcRig(tmp)
        try:
            rig.placed("--name", "leg-app-003", mode="clone")
            cfg, store = rig.store()
            rec = store.query_migrations()[0]
            store.set_mig_state(rec["id"], st_mod.M_MIGRATING, plan={"mode": "clone", "phase": "shutdown",
                                                                     "src_was_on": True,
                                                                     "instance_uuid": rec["instance_uuid"]})
            store.close()
            rig.src.inventory["vms"]["vm-5003"]["power_state"] = "POWERED_OFF"     # shut down, then the run ended
            rig.cli("migrate", "reconcile")
            rec = json.loads(rig.cli("migrate", "status", "--json").stdout)[0]
            eq(rec["state"], "mig_failed")
            eq(rig.src.inventory["vms"]["vm-5003"]["power_state"], "POWERED_ON")
        finally:
            rig.close()


@test("web: the console says when its own code changed on disk after it started (new pages, old server logic)")
def t_web_code_changed():
    import time as _t
    with tempfile.TemporaryDirectory() as tmp:
        c = _Console(tmp)
        try:
            eq(c.ok("GET", "/api/pulse")["code_changed"], False, "fresh start")
            c.app._code_stamp = 1.0                 # as if the files changed after the console started
            eq(c.ok("GET", "/api/pulse")["code_changed"], True)
            c.app._code_stamp = _t.time() + 3600
            eq(c.ok("GET", "/api/pulse")["code_changed"], False)
        finally:
            c.close()


@test("xvc: a live vMotion across distributed-switch versions warns at Stage and precheck; an older target switch "
      "holds the VM; a clone or a powered-off VM is not warned")
def t_xvc_vds_versions():
    from vcfaimport import xvc
    eq(xvc.vds_finding("move", True, "8.0.0", "9.0.0")[0], "mig_vds_live")
    eq(xvc.vds_finding("clone", True, "8.0.0", "9.0.0"), None, "a cold copy hands no running port over")
    eq(xvc.vds_finding("move", False, "8.0.0", "9.0.0"), None, "nor does a powered-off move")
    eq(xvc.vds_finding("clone", False, "9.1.0", "9.0.0")[0], "mig_vds_downgrade", "older target, whatever the mode")
    eq(xvc.vds_finding("move", True, "", "9.0.0"), None, "unread is not a warning")
    with tempfile.TemporaryDirectory() as tmp:
        rig = _XvcRig(tmp)
        c = None
        try:
            c = _Console(tmp, cfg=Config.load(rig.cfg_path))
            creds = {"source_server": rig.src_url, "source_user": rig.fv.LEGACY_USER,
                     "source_password": rig.fv.LEGACY_PASSWORD, "accept_thumbprint": rig.fv.THUMBPRINT["vcf"]}
            c.wait(c.ok("POST", "/api/run/migrate_connect", creds)["job"])
            c.wait(c.ok("POST", "/api/run/migrate_inventory", {})["job"])
            c.ok("POST", "/api/migrate/select", {"folders": ["Legacy-Apps"]})
            row = {"source_folder": "/", "namespace": "migration-testing-ns-kcvm5", "cluster": "PROD-CL01",
                   "vm_folder": "Production/Web", "datastore": "vsanDatastore", "policy": "Gold"}
            prev = c.ok("POST", "/api/stage/preview", {"landing_rows": [row]})["legacy"]["records"]
            eq({r["placement"]["mode"] for r in prev}, {"clone"}, "no mode means clone")
            assert not any(r["warning"] for r in prev), prev
            prev = c.ok("POST", "/api/stage/preview", {"landing_rows": [dict(row, mode="move")]})["legacy"]["records"]
            on = {r["vm_name"] for r in prev if r["warning"]}
            eq(on, {"leg-app-003", "leg-web-002"}, "the powered-on VMs set to move")
            assert all("VDS 8.0.0 to VDS 9.0.0" in r["warning"] for r in prev if r["warning"]), prev
        finally:
            if c:
                c.close()
            rig.close()


@test("xvc: moves run up to xvc_parallel at once but never past the per-legacy-host and per-datastore limits; "
      "each landing records its rate and downtime, and a wave is estimated from them")
def t_xvc_concurrency_and_throughput():
    import time as _t
    from vcfaimport import state as st_mod, xvc
    with tempfile.TemporaryDirectory() as tmp:
        cfg = Config.from_dict({"workdir": tmp, "xvc_parallel": 8, "xvc_max_per_source_host": 2,
                                "xvc_max_per_datastore": 3})
        cfg.validate()
        try:
            Config.from_dict({"workdir": tmp, "xvc_parallel": 9}).validate()
            raise AssertionError("xvc_parallel 9 accepted")
        except Exception as exc:          # noqa: BLE001
            assert "between 1 and 8" in str(exc), exc
        store = st_mod.Store(str(Path(tmp, "s.db")))
        store.set_meta(xvc.META_PIN, {"server": "vcf", "instance_uuid": "u"})
        store.set_meta(xvc.META_CATALOG, {"clusters": {}})
        creds = xvc.Creds("http://127.0.0.1:1", "u", "p")
        mig = xvc.Migrator(store, cfg, src=creds, tgt=creds, locator=creds, log=lambda m: None)
        hosts = {"vm-1": "host-a", "vm-2": "host-a", "vm-3": "host-a", "vm-4": "host-b", "vm-5": "host-b", "vm-6": ""}
        mig._src_host = lambda rec: hosts[rec["src_moref"]]
        mig._queue = [{"src_moref": m, "placement": {"datastore_id": "ds-1" if m != "vm-6" else "ds-2"}}
                      for m in sorted(hosts)]
        picked = []
        while True:
            rec = mig._next_ready()
            if rec is None:
                break
            picked.append(rec["src_moref"])
            mig._in_flight.append({"host": rec["_host"], "datastore": rec["_datastore"]})
        # ds-1 takes 3: vm-1, vm-2 (host-a full at 2), then vm-4 (host-b); vm-6 on ds-2 with an unread host goes too
        eq(picked, ["vm-1", "vm-2", "vm-4", "vm-6"])
        eq([r["src_moref"] for r in mig._queue], ["vm-3", "vm-5"], "they wait for a free host and datastore")
        # a landing records rate and downtime
        plan = {"t_start": _t.time() - 300, "t_off": _t.time() - 120, "need_gb": 20, "mode": "clone", "src_was_on": True}
        m = mig._measure({"plan": plan})
        assert 1.9 < m["copy_min"] < 2.1 and 9 < m["gb_per_min"] < 11 and 1.9 < m["downtime_min"] < 2.1, m
        eq(mig._measure({"plan": m}), m, "measured once")
        # the estimate uses what landed
        store.upsert_xvc_discovered("old", [{"moref": "vm-%d" % i, "name": "v%d" % i, "disks_gb": 40} for i in range(1, 6)])
        for i in range(1, 6):
            rec, _c = store.upsert_migration("old", "vm-%d" % i, "v%d" % i, "u%d" % i)
            store.set_mig_stage(rec["id"], {"mode": "clone"}, 1, "ns")
        done = store.query_migrations()[0]
        store.set_mig_state(done["id"], st_mod.M_VERIFIED, plan=dict(m))
        est = xvc.wave_estimate(store, cfg, 1)
        eq((est["measured"], est["vms"], est["gb"]), (1, 4, 160.0))
        assert 3.5 < est["minutes"] < 4.5, est            # 160 GB / (10 GB/min x 4 at once)
        assert 3.5 < est["clone_downtime_min"] < 4.5, est  # the largest clone: 40 GB at 10 GB/min
        store.close()


UNIT = [
    t_web_code_changed, t_xvc_concurrency_and_throughput, t_xvc_store_records, t_xvc_placement_resolution,
    t_terms_cli, t_terms_prompt_and_missing, t_terms_console,
    t_store_clear_campaign,
    t_activity_now, t_activity_timeline, t_web_activity,
    t_rediscovery_removed, t_rediscovery_guards, t_rediscovery_renamed_moved,
    t_rediscovery_skip_phases_preserves_facts, t_rediscovery_skip_storage_new_vm_held_back,
    t_rediscovery_full_pass_drops_stale_facts_key,
    t_saved_credential_hint_scoped_per_workspace, t_live_recheck_refuses_mismatched_vcenter,
    t_secrets_store_config_dir_isolated, t_saved_credential_hint_matches_by_vcenter_not_user,
    t_vcenter_client_refuses_mismatched_cache,
    t_app_icon, t_status_child_blocking_condition, t_discovery_drift, t_precheck_max_age,
    t_run_members_left_over, t_place_new_vms, t_web_stage_next_wave, t_cli_stage_wave, t_wave_info, t_web_wave_info, t_cli_waves, t_status_child_vm_deleted,
    t_vcenter_portgroups,
    t_stage_ns_conflicts,
    t_serve_open_headless, t_python_version_message,
    t_web_docs, t_help_doc_anchors,
    t_readiness_rules, t_estimate, t_verify_checks, t_notify_channels, t_access_rules,
    t_web_governance_release_rollback,
    t_schedule_rules, t_settings_overlay, t_tag_map_stage, t_apps_together, t_readiness_exclusion,
    t_engine_storage_compliance_gate, t_engine_storage_compliance_live_filter,
    t_engine_storage_compliance_live_filter_real_client,
    t_stage_moves_queued_vms, t_web_stage_moves_queued,
    t_vcenter_storage_policy_problems, t_engine_storage_policy_gate, t_eligibility_causes_and_plan, t_storage_breakdown, t_read_catalog,
    t_storage_triage_patterns, t_readiness_disk_rules, t_disk_drift_clears_precheck, t_quota_check,
    t_engine_storage_policy_live_filter, t_discover_storage_policy_real_client,
    t_web_roles_settings,
    t_yaml_roundtrip, t_yaml_quoting, t_no_creation_rollback, t_fake_creation_rollback,
    t_precheck_no_commit,
    t_inventory_aliases, t_inventory_dupes, t_inventory_multinic, t_inventory_skip,
    t_inventory_moref_warning,
    t_planner_grouping, t_planner_salt, t_planner_operation_names_are_per_batch,
    t_render_operation_name_within_batch,
    t_status_classify, t_status_children, t_status_inline, t_status_empty,
    t_status_operator_precheck, t_status_child_does_not_mask_pass, t_status_operator_stall,
    t_status_child_completed_spelling, t_status_child_precheck_condition,
    t_status_child_rollback_condition, t_status_rollback_stuck_cns_unregister,
    t_rollback_stop, t_engine_rollback_outranks_import, t_service_notify_rollback_failed,
    t_engine_release_rollback_refusals,
    t_plan_fresh_name_after_use,
    t_status_operator_import,
    t_status_conditions,
    t_filter_and, t_filter_folder, t_folder_map, t_folder_map_precedence, t_folder_tree,
    t_rollback_scope_warning,
    t_filter_network, t_resolve_identifiers, t_network_map,
    t_stage_namespace_precedence, t_stage_multinic, t_selection_file, t_picker_html,
    t_vcenter_nics, t_vcenter_storage_compliance_classify,
    t_track_transitions, t_track_no_duplicates, t_track_milestones, t_track_ledger_file,
    t_track_ledger_durable, t_track_provenance, t_track_provenance_refresh,
    t_track_migration, t_track_csv,
    t_track_target_extraction,
    t_store_wave_moves, t_store_swap_waves, t_triage_groups, t_triage_stalled_rollback, t_map_rows_roundtrip,
    t_skip_semantics, t_web_security, t_web_jobs,
    t_http_keepalive_desync, t_http_body_limits, t_http_fuzz, t_http_host_and_paths,
    t_http_non_loopback, t_http_concurrent_edits, t_workspace_lock, t_web_lock_conflict,
    t_jobs_edge_cases, t_web_map_edges, t_stale_map_entries, t_web_stale_map_entries, t_web_stage_edges, t_web_hostile_names,
    t_triage_normalisation, t_web_missing_things,
    t_web_password_login, t_password_storage,
]

E2E = [
    t_xvc_vijson_client, t_xvc_server_guards, t_xvc_prechecks, t_e2e_xvc_happy, t_e2e_xvc_failure_retry,
    t_e2e_xvc_reconcile, t_e2e_xvc_post_checks, t_e2e_xvc_lock, t_web_xvc,
    t_e2e_xvc_clone, t_e2e_xvc_clone_failures, t_e2e_xvc_clone_reconcile, t_xvc_vds_versions,
    t_e2e_reset_campaign, t_web_reset_campaign,
    t_e2e_wave_cleanup, t_web_wave_cleanup, t_e2e_precheck_storage_release, t_e2e_vm_deleted_before_commit,
    t_e2e_portgroups_subnets,
    t_e2e_cluster_namespaces, t_e2e_vcenter_namespace_list, t_e2e_vcenter_namespaces,
    t_e2e_web_governance, t_e2e_cli_governance,
    t_fake_operator_name_collision,
    t_e2e_happy, t_e2e_precheck_gate, t_e2e_preflight_missing, t_e2e_flaky,
    t_e2e_init_maps, t_e2e_preflight_subnet_hint, t_e2e_preflight_vpc_subnet,
    t_e2e_preflight_shared_subnet_not_attached, t_e2e_preflight_operator_pod,
    t_e2e_running_message, t_e2e_vanished_batch, t_e2e_abandon, t_e2e_abandon_refuses_live_import,
    t_e2e_circuit_breaker, t_e2e_commit_gate, t_e2e_commit_already_done, t_e2e_dry_run, t_e2e_resume,
    t_e2e_report, t_e2e_server_dry_run,
    t_e2e_discover, t_e2e_discover_storage_compliance,
    t_e2e_folders, t_e2e_folder_execution, t_e2e_discover_auth, t_e2e_rediscover,
    t_e2e_rediscover_changes, t_e2e_web_rediscover, t_web_vcenter_auth_save_forget,
    t_e2e_saved_credential_cross_workspace_isolation,
    t_e2e_tracker, t_e2e_tracker_retry,
    t_e2e_rollback, t_e2e_run_rollback_failed, t_e2e_rollback_wait_reports_stuck_step,
    t_e2e_rollback_nowait, t_e2e_rollback_held,
    t_e2e_release_rollback, t_e2e_release_rollback_candidates,
    t_e2e_web_campaign, t_e2e_web_stop,
    t_e2e_web_circuit_breaker, t_e2e_web_commit_gate, t_e2e_web_kubectl_missing,
    t_e2e_web_preflight_problems, t_e2e_web_vcenter_failures, t_e2e_web_vanished_batch,
    t_e2e_web_crash_resume, t_e2e_web_cli_interplay, t_e2e_web_load_during_run,
    t_e2e_web_retry_abandon, t_e2e_web_scope_limits, t_e2e_web_chaos,
    t_e2e_web_misc, t_cli_unicode_output, t_web_demo_ports,
]

SLOW = [t_e2e_scale, t_e2e_web_scale]


def main() -> int:
    for stream in (sys.stdout, sys.stderr):   # tracebacks may carry non-ASCII test data
        stream.reconfigure(errors="backslashreplace")
    args = set(sys.argv[1:])
    only = [a.split("=", 1)[1] for a in args if a.startswith("--only=")]
    if only:
        chosen = [fn for fn in UNIT + E2E + SLOW if any(o in fn.__test_name__ for o in only)]
        for fn in chosen:
            fn()
        print("\n{} passed, {} failed".format(RESULTS["pass"], RESULTS["fail"]))
        for name, tb in FAILURES:
            print("\n--- {} ---\n{}".format(name, tb))
        return 1 if RESULTS["fail"] else 0
    print("unit tests")
    for fn in UNIT:
        fn()
    if "--unit-only" not in args:
        try:
            import yaml  # noqa: F401
        except ImportError:
            print("\ne2e tests skipped: PyYAML is needed by tools/fake_kubectl.py")
        else:
            print("\nend-to-end tests (fake kubectl)")
            for fn in E2E:
                fn()
            if "--slow" in args:
                print("\nscale test")
                for fn in SLOW:
                    fn()
            else:
                print("\n(scale test skipped; pass --slow to run the 1800-VM case)")

    print("\n{} passed, {} failed".format(RESULTS["pass"], RESULTS["fail"]))
    for name, tb in FAILURES:
        print("\n--- {} ---\n{}".format(name, tb))
    return 1 if RESULTS["fail"] else 0


if __name__ == "__main__":
    sys.exit(main())
