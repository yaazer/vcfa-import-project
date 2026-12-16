"""Why a queued VM is not eligible: one vocabulary for every hold-back.

`Engine.eligible()` keeps VMs out of a precheck or import for several reasons
(storage policy, readiness, a stale precheck, an application waiting on its
members). Each reason used to be one line of prose in a list that the Execute
page showed only when something else *was* eligible, so a run with every VM held
back said "No VM is eligible" and nothing more.

Now each hold-back is a record per VM -- a stable `code`, the VM's own `detail`
-- and this module says what each code means, how to fix it and where to go to
do that. The same records feed the Execute page, the Import queue badges, the
CLI plan and the discover log, so they can never disagree.

Pure data and grouping; nothing here touches the store or the network.
"""

from __future__ import annotations

from typing import Any, Dict, Iterable, List, Optional, Sequence

# code -> (title, why, fix, where). `where` is a page of the console ("discover", "stage",
# "select", "queue", "execute") the fix starts from; "" when it is done elsewhere (vCenter).
CAUSES: Dict[str, Dict[str, str]] = {
    "sp_unread": {
        "title": "Storage policy not read",
        "why": "Discover has not recorded which storage policy this VM's home and disks use "
               "(an older discover, or storage-policy checking was switched off), so the tool "
               "cannot tell whether the target namespace will accept it.",
        "fix": "Run Discover again; it reads each VM's policies.",
        "where": "discover",
    },
    "sp_read_failed": {
        "title": "vCenter refused the storage-policy read",
        "why": "The call that reads this VM's storage policy failed, so the policy is unknown. "
               "The tool never guesses one.",
        "fix": "Give the Discover account the StorageProfile.View privilege, then Discover again.",
        "where": "discover",
    },
    "no_namespace": {
        "title": "No target namespace",
        "why": "The VM's folder has no namespace in the folder map and there is no default, so "
               "there is nothing to check its storage policy against.",
        "fix": "Map its folder to a namespace in Map & Stage, then stage again.",
        "where": "stage",
    },
    "ns_unread": {
        "title": "Namespace's storage policies unknown",
        "why": "The tool has not read which storage policies this namespace offers. Discover only "
               "reads the namespaces vCenter lists plus the ones the queue targets, and this one "
               "was not read -- it is not a namespace vCenter lists (a typo in the folder map, a "
               "namespace on another vCenter) or this login may not read it.",
        "fix": "Check the namespace name in the folder map. If it is right, re-read the namespaces and "
               "policies from vCenter (no need to read every VM again).",
        "where": "catalog",
    },
    "sp_not_offered": {
        "title": "VM uses a storage policy its namespace does not offer",
        "why": "A disk (or the VM home) is on a storage policy that is not one of the policies the "
               "target namespace offers. It may be compliant with that policy; the import would "
               "still have nowhere to put it.",
        "fix": "In vCenter, give the VM a policy the namespace offers and Discover again; or offer this "
               "policy to the namespace and re-read the namespaces; or map the VM's folder to a namespace "
               "that offers its policy.",
        "where": "catalog",
    },
    "sp_missing": {
        "title": "VM home or disk has no storage policy",
        "why": "vCenter reports no storage policy for part of this VM.",
        "fix": "Assign a VM storage policy in vCenter that the target namespace offers, then Discover again.",
        "where": "",
    },
    "sp_noncompliant": {
        "title": "Not compliant with its storage policy",
        "why": "vCenter's own check says this VM does not comply with the policy it is on.",
        "fix": "In vCenter, check compliance and reapply the policy (VM Storage Policies), then Discover again.",
        "where": "",
    },
    "sp_not_checked": {
        "title": "Storage-policy compliance never checked",
        "why": "No compliance verdict is recorded for this VM (an older discover, an older vCenter, or "
               "compliance checking was off).",
        "fix": "Run Discover again.",
        "where": "discover",
    },
    "readiness_blocked": {
        "title": "Readiness expects the precheck to fail",
        "why": "Readiness rules over the discovered facts (for example an ISO connected) grade this VM "
               "blocked, and readiness_exclude_blocked keeps blocked VMs out of precheck.",
        "fix": "Open Select VMs, filter by Readiness, fix what each rule says, then Discover again.",
        "where": "select",
    },
    "precheck_stale": {
        "title": "Precheck pass is too old",
        "why": "The VM passed precheck longer ago than precheck_max_age_hours; the VM may have changed since.",
        "fix": "Precheck it again.",
        "where": "execute",
    },
    "app_waiting": {
        "title": "Waiting for the rest of its application",
        "why": "app_together imports an application only when every one of its VMs can go in the same run.",
        "fix": "Get the other members ready (precheck them, or include their waves), or skip them.",
        "where": "queue",
    },
}


# Cross-vCenter vMotion (xvc.py): why a VM is not moved from the legacy vCenter. "level" is
# "block" (never moved while it holds) or "warn" (moved; said beside the plan). Unknown = block.
def _mig(title: str, why: str, fix: str, level: str = "block") -> Dict[str, str]:
    return {"title": title, "why": why, "fix": fix, "where": "migrate", "level": level}


MIG_CAUSES: Dict[str, Dict[str, str]] = {
    "mig_facts_unread": _mig("VM not readable on the source", "The tool could not read this VM's configuration "
                             "from the legacy vCenter, so it cannot tell what would move.",
                             "Check the source account's privileges and that the VM still exists, then try again."),
    "mig_no_placement": _mig("No destination chosen", "Nothing says where on the VCF vCenter this VM should land.",
                             "Pick a cluster, resource pool, folder, datastore and storage policy with `migrate place`."),
    "mig_target_object_missing": _mig("Destination not found", "A cluster, resource pool, folder, datastore or "
                                      "portgroup in this VM's placement is not (or no longer) on the VCF vCenter.",
                                      "Re-read the targets (`migrate targets --refresh`) and place the VM again."),
    "mig_host_unavailable": _mig("Destination host not connected", "The chosen host (or every host of the chosen "
                                 "cluster) is not connected.", "Pick another host or cluster, or fix the host."),
    "mig_no_host_drs_off": _mig("DRS is off: a host is needed", "The chosen cluster does not place VMs itself (DRS is "
                                "off), and no host was chosen.", "Place the VM again with --host."),
    "mig_no_portgroup_map": _mig("Source portgroup not mapped", "A network adapter is on a portgroup the portgroup "
                                 "migration map does not cover. Every adapter must move to a VCF portgroup.",
                                 "Add the source portgroup to the xvc portgroup map."),
    "mig_target_pg_unreachable": _mig("Target portgroup not on the destination hosts", "The mapped VCF portgroup is "
                                      "not available on the chosen host(s), or is not a distributed portgroup.",
                                      "Map to a distributed portgroup the destination cluster's hosts are on."),
    "mig_pg_no_subnet": _mig("Target portgroup not in the network map", "The VCF portgroup this VM moves to has no "
                             "entry in the network map, so staging will not know its subnet after the move.",
                             "Add the target portgroup to the network map (Map & Stage).", "warn"),
    "mig_no_namespace": _mig("No destination namespace", "Nothing says which VCF Automation namespace this VM is to be "
                             "imported into. It is chosen before the move, because the storage policy it lands on must "
                             "be one that namespace offers. The tool never guesses one.",
                             "On Map & Stage, under 'Where the legacy VMs land', choose its destination namespace, then "
                             "Stage again."),
    "mig_ns_policy_unread": _mig("Namespace's storage policies unknown", "The tool could not read which storage "
                                 "policies the destination namespace offers.",
                                 "Check the namespace name in the folder map; run `catalog` to re-read namespaces."),
    "mig_policy_not_offered": _mig("Chosen policy not offered by the namespace", "The storage policy chosen for this "
                                   "VM is not one its namespace offers: the import would refuse it after the move.",
                                   "Place the VM again with a policy the namespace offers."),
    "mig_ds_not_mounted": _mig("Datastore not on the destination hosts", "The chosen datastore is not mounted on the "
                               "chosen host (or on every host of the chosen cluster).",
                               "Pick a datastore the destination hosts all mount."),
    "mig_ds_space": _mig("Not enough free space", "The chosen datastore's free space is below the VM's disks plus "
                         "the headroom setting (xvc_ds_headroom_pct).", "Pick another datastore or free space."),
    "mig_ds_policy_incompatible": _mig("Datastore does not satisfy the policy", "The VCF vCenter says the chosen "
                                       "datastore is not compatible with the chosen storage policy, or could not "
                                       "say.", "Pick a datastore compatible with the policy, or another policy."),
    "mig_encrypted": _mig("Encrypted VM or vTPM", "The VM is encrypted or has a virtual TPM. Moving it needs the "
                          "same key provider on the VCF side; this version does not move such VMs.",
                          "Move it by hand, or wait for key-provider support."),
    "mig_ft": _mig("Fault Tolerance on", "A VM protected by Fault Tolerance cannot be moved this way.",
                   "Turn off Fault Tolerance first."),
    "mig_passthrough": _mig("Passthrough device", "PCI passthrough, SR-IOV or vGPU ties the VM to its host.",
                            "Remove the device, or move the VM by hand."),
    "mig_usb_host": _mig("Host USB device", "A USB device from the ESXi host is connected.", "Remove it first."),
    "mig_host_media": _mig("Connected CD/DVD or floppy media", "An ISO, host device or client device is "
                           "connected; it would not exist on the destination.", "Disconnect the media first."),
    "mig_rdm": _mig("Raw device mapping", "A disk is not a plain VMDK (RDM). The import refuses those anyway.",
                    "Convert the disk to VMDK, or leave the VM out."),
    "mig_shared_disk": _mig("Shared disk", "A disk is shared (multi-writer or bus sharing) with another VM.",
                            "Unshare it, or leave the VM out."),
    "mig_template": _mig("Template", "Templates are not moved.", "Convert it to a VM, or leave it out."),
    "mig_managed_by": _mig("Managed by another solution", "Another solution (SRM, vCLS, an appliance) owns this VM.",
                           "Leave it out."),
    "mig_name_conflict": _mig("Name already used in the destination folder", "A VM with this name is already in the "
                              "destination folder on the VCF vCenter.", "Rename one of them, or pick another folder."),
    "mig_uuid_on_target": _mig("Already on the VCF vCenter", "A VM with this VM's instance UUID already exists on the "
                               "VCF vCenter.", "Check by hand: `migrate reconcile` if it was moved, else skip it."),
    "mig_task_running": _mig("A task is running on the VM", "vCenter reports a task still running on this VM.",
                             "Wait for it to finish."),
    "mig_check_failed": _mig("vCenter's own check failed", "vCenter's relocate check (CheckRelocate) reported an error "
                             "-- CPU or EVC, vMotion network, version, permissions -- or could not run at all.",
                             "Read the detail and fix the cause in vCenter."),
    "mig_thumbprint_changed": _mig("VCF vCenter certificate changed", "The VCF vCenter's certificate is not the one "
                                   "pinned when the source was connected.",
                                   "If the change is expected, run `migrate connect --accept-thumbprint` again."),
    "mig_locator_creds_missing": _mig("No credentials for the VCF side", "The move needs an account on the VCF "
                                      "vCenter (the ServiceLocator credential), and none was given.",
                                      "Set VCFA_VC_PASSWORD (or VCFA_XVC_LOCATOR_PASSWORD), or `auth save` it."),
    "mig_vds_downgrade": _mig("Target switch older than the source", "The VCF portgroup is on a distributed switch "
                              "of an older version than the legacy one. vMotion only moves a VM to the same or a newer "
                              "VDS version.", "Map the portgroup to one on a newer switch, or upgrade the VCF switch."),
    "mig_vds_live": _mig("Live vMotion across VDS versions", "This VM is powered on and set to Move, so its running port "
                         "is handed from one distributed switch version to another during the vMotion. That is what "
                         "failed in the lab going from VDS 8.0 to VDS 9.0.",
                         "Set its landing spot to Clone (a cold copy), or power it off before moving it.", "warn"),
    "mig_clone_no_tools": _mig("Clone needs VM Tools to shut the guest down", "In clone mode the original is shut down "
                               "cleanly before it is copied, which needs VM Tools running. The tool never forces a "
                               "power-off.", "Start VM Tools, shut the VM down yourself, or move it instead of cloning."),
    "mig_clone": _mig("Cloned, not moved", "The original is shut down, copied to the VCF vCenter with the same MACs, and "
                      "kept powered off on the legacy vCenter as a fallback. Downtime lasts the whole copy; the copy "
                      "needs the disk space twice until you retire the original.", "", "warn"),
    "mig_snapshot": _mig("Has snapshots", "The VM has snapshots; they move with it but make the move longer and "
                         "the import warns about them.", "Consolidate the snapshots first.", "warn"),
    "mig_tools_not_running": _mig("VM Tools not running", "The move does not need VM Tools, but the import "
                                  "precheck will hold the VM back later.", "Start VM Tools.", "warn"),
    "mig_powered_off": _mig("Powered off", "The VM is powered off: this will be a cold migration.", "", "warn"),
}
CAUSES.update(MIG_CAUSES)
MIG_ORDER = list(MIG_CAUSES)


def mig_blocking(held: Iterable[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """The hold records that keep a VM from moving (level block, or a code nobody knows)."""
    return [h for h in held if CAUSES.get(h["code"], {}).get("level", "block") == "block"]


# Order of the groups on screen: what the user can act on first.
ORDER = ["no_namespace", "ns_unread", "sp_not_offered", "sp_missing", "sp_read_failed", "sp_unread",
         "sp_noncompliant", "sp_not_checked", "readiness_blocked", "precheck_stale", "app_waiting"] + MIG_ORDER

# vcenter.storage_policy_findings() codes -> a cause above.
FINDING_CAUSE = {
    "never_read": "sp_unread", "read_failed": "sp_read_failed", "no_namespace": "no_namespace",
    "ns_unread": "ns_unread", "home_wrong": "sp_not_offered", "disk_wrong": "sp_not_offered",
    "home_none": "sp_missing", "disk_none": "sp_missing",
}


def cause(code: str) -> Dict[str, str]:
    return CAUSES.get(code) or {"title": code, "why": "", "fix": "", "where": ""}


def hold(row: Any, code: str, detail: str = "") -> Dict[str, Any]:
    """One VM kept out of a run, as a record. `row` is a vms row (or any mapping)."""
    def get(key: str, default: Any = "") -> Any:
        try:
            return row[key]
        except (KeyError, IndexError, TypeError):
            return default
    return {"moref": get("moref"), "vm_name": get("vm_name") or get("moref"), "wave": get("wave", None),
            "namespace": get("namespace"), "code": code, "detail": detail}


def from_findings(row: Any, findings: Sequence[Dict[str, str]]) -> List[Dict[str, Any]]:
    """vcenter.storage_policy_findings() for one VM -> its hold records, one per cause.

    A VM with two bad disks is one "not offered" record carrying both, plus what the
    namespace does offer."""
    by_cause: Dict[str, List[str]] = {}
    for f in findings:
        c = FINDING_CAUSE.get(f["code"])
        if c:
            by_cause.setdefault(c, []).append(f["text"])
    offers = next((f["text"] for f in findings if f["code"] == "offers"), "")
    return [hold(row, c, "; ".join(texts) + ("; " + offers if offers and c in ("sp_not_offered", "sp_missing") else ""))
            for c, texts in by_cause.items()]


def group(held: Iterable[Dict[str, Any]], per_group: int = 200) -> List[Dict[str, Any]]:
    """Held records -> one group per cause, most actionable first, each with its VMs.

    A VM held for two causes appears in both groups; `vms` counts distinct VMs per group.
    Duplicate (moref, code) records -- the same VM asked about by two waves or stages -- collapse."""
    groups: Dict[str, Dict[str, Any]] = {}
    seen = set()
    for h in held:
        key = (h["moref"], h["code"])
        if key in seen:
            continue
        seen.add(key)
        g = groups.get(h["code"])
        if g is None:
            c = cause(h["code"])
            g = groups[h["code"]] = dict(c, code=h["code"], count=0, vms=[])
        g["count"] += 1
        if len(g["vms"]) < per_group:
            g["vms"].append({k: h[k] for k in ("moref", "vm_name", "wave", "namespace", "detail")})
    rank = {c: i for i, c in enumerate(ORDER)}
    return sorted(groups.values(), key=lambda g: (rank.get(g["code"], len(ORDER)), g["code"]))


def by_moref(held: Iterable[Dict[str, Any]]) -> Dict[str, List[Dict[str, str]]]:
    """moref -> its reasons ({code, title, detail}), for a badge next to the VM."""
    out: Dict[str, List[Dict[str, str]]] = {}
    for h in held:
        reasons = out.setdefault(h["moref"], [])
        if not any(r["code"] == h["code"] for r in reasons):
            reasons.append({"code": h["code"], "title": cause(h["code"])["title"], "detail": h["detail"]})
    return out


def headline(groups: Sequence[Dict[str, Any]]) -> Optional[str]:
    """One sentence for a log or a CLI line: how many VMs are held and the biggest cause."""
    if not groups:
        return None
    vms = {v["moref"] for g in groups for v in g["vms"]}
    top = max(groups, key=lambda g: g["count"])
    return "{} VM(s) held back; most for: {} ({})".format(len(vms), top["title"].lower(), top["count"])
