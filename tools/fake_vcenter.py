#!/usr/bin/env python3
"""A stand-in vCenter REST API, for testing discovery offline.

Serves the handful of /api/vcenter endpoints vcfa-import uses, over plain HTTP
with a self-signed-free setup (the client is pointed at http:// via
VCFA_FAKE_VC_HTTP=1). Run standalone to poke at it:

    python tools/fake_vcenter.py --vms 200 --port 8099
"""

from __future__ import annotations

import argparse
import json
import os
import random
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, List

TOKEN = "fake-session-token"
USER = "administrator@vsphere.local"
PASSWORD = "hunter2"

# Supervisor namespaces vCenter's own Workload Management knows about -- two
# names so a test can tell "the tenant's own namespace" from "one it cannot
# list itself" (see t_e2e_vcenter_namespaces). FAKE_VC_NS_LIST overrides how
# the endpoint behaves: "forbidden" (403, no System.Read), "old" (404, as on
# a pre-7.0 /rest-only vCenter), "empty" (200, []).
NAMESPACE_INSTANCES = [
    {"cluster": "PROD-CL01", "namespace": "migration-testing-ns-kcvm5",
     "description": "", "config_status": "RUNNING"},
    {"cluster": "PROD-CL01", "namespace": "testing-vpc-k826r",
     "description": "VPC namespace", "config_status": "RUNNING"},
]
# NSX Subnets/SubnetSets vCenter lists per namespace (GET /vcenter/namespaces/{ns}/networks/nsx/subnets).
# FAKE_VC_SUBNET_LIST overrides how the endpoint behaves for every namespace:
# "forbidden" (403), "old" (404, as if the endpoint itself did not exist), "empty" (200, []).
# "type" is the real enum value from VMware's published OpenAPI spec (SUBNET /
# SUBNETSET), not the "Subnet" / "SubnetSet" kind name vcfaimport maps it to.
NAMESPACE_SUBNETS = {
    "migration-testing-ns-kcvm5": [{"name": "subnet-local", "type": "SUBNET"}],
    "testing-vpc-k826r": [{"name": "migration-testing", "type": "SUBNET"}],
}
# GET/POST(?action=check) /vcenter/vm/{vm}/storage/policy/compliance. Defaults
# every VM to COMPLIANT so existing tests that do not care about this feature
# are unaffected. FAKE_VC_STORAGE_COMPLIANCE overrides the answer for every
# VM: "forbidden" (403), "old" (404, as if the VM-level storage policy API did
# not exist), "nopolicy" (200, null body), "noncompliant" / "outofdate" /
# "unknown" (200, that overall_compliance value with a failure_cause).
STORAGE_COMPLIANCE_CAUSE = {
    "NON_COMPLIANT": "Datastore does not satisfy the policy's Space Efficiency rule",
    "OUT_OF_DATE": "The policy was edited but not re-applied to this entity",
    "UNKNOWN_COMPLIANCE": "SPBM could not reach the storage provider",
}

# Storage policies (GET /vcenter/storage/policies), which ones each namespace
# offers (storage_specs of GET /vcenter/namespaces/instances/{ns}), and which one
# each VM's home and disks use (GET /vcenter/vm/{vm}/storage/policy). By default
# every VM uses Gold everywhere, which every namespace offers, so tests that do
# not care about this feature are unaffected. FAKE_VC_VM_POLICY overrides every
# VM: "wrong" (disk 2000 on Bronze, which no namespace offers), "nodisk" (disk
# 2000 has no policy: left out of the map, as vCenter does), "none" (no policy
# at all), "forbidden" (403). FAKE_VC_NS_POLICY: "forbidden" (403 on the
# namespace instance), "nostorage" (no storage_specs).
STORAGE_POLICIES = {"pol-gold-0001": "Gold", "pol-ds2-0003": "DS2-Thick", "pol-bronze-0002": "Bronze"}
NAMESPACE_STORAGE = {
    "migration-testing-ns-kcvm5": ["pol-gold-0001", "pol-ds2-0003"],
    "testing-vpc-k826r": ["pol-gold-0001"],
    # The namespaces tools/ui_stress.py stages into. They are not in NAMESPACE_INSTANCES (the
    # autodiscovery suggestions stay as they were); the policy endpoint answers for them, because
    # the compliance gate fails closed on a namespace whose policies it could not read.
    "prod-web-ns1": ["pol-gold-0001"], "prod-db-ns2": ["pol-gold-0001"], "dmz-ns3": ["pol-gold-0001"],
    "zz-stress-ns": ["pol-gold-0001"], "zz-tag-ns": ["pol-gold-0001"],
}

CLUSTERS = ["PROD-CL01", "PROD-CL02", "DMZ-CL01"]
# A realistic nested VM-folder tree. Keys are folder ids, values are
# (parent id, display name). "group-v1" is the datacenter's hidden root.
FOLDER_TREE = {
    "group-v1":   (None,        ""),            # datacenter root "vm" folder
    "group-v10":  ("group-v1",  "Production"),
    "group-v11":  ("group-v10", "Web"),
    "group-v12":  ("group-v10", "App"),
    "group-v13":  ("group-v11", "Tier1"),
    "group-v20":  ("group-v1",  "Databases"),
    "group-v30":  ("group-v1",  "DMZ"),
    "group-v40":  ("group-v1",  "Legacy"),
    "group-v41":  ("group-v40", "Decommission"),
}
# VMs are placed round-robin into these leaf-ish folders (the root included,
# because real estates always have a few VMs loose at the top).
PLACEMENT = ["group-v11", "group-v13", "group-v12", "group-v20", "group-v30",
             "group-v41", "group-v1", "group-v11"]


def folder_path(fid: str) -> str:
    parts = []
    while fid and FOLDER_TREE.get(fid, (None, ""))[0] is not None:
        parent, name = FOLDER_TREE[fid]
        parts.append(name)
        fid = parent
    return "/".join(reversed(parts))
NETWORKS = ["VLAN197-Prod", "VLAN200-DB", "VLAN210-App", "DMZ-Uplink"]
# Portgroups no VM uses (yet): mapping suggestions must list these too.
SPARE_NETWORKS = [("VLAN300-Spare", "DISTRIBUTED_PORTGROUP"), ("Lab-Isolated", "STANDARD_PORTGROUP")]

# vSphere tags: an "Application" category that spans folders (so apps are not
# just folders by another name) and a "Tier" category derived from the name.
CATEGORIES = {"cat-app": "Application", "cat-tier": "Tier"}
APPS = ["Payroll", "CRM", "Portal", "Billing"]
TIERS = {"app": "App", "web": "Web", "db": "DB", "svc": "App"}
TAGS = {"tag-app-{}".format(a.lower()): ("cat-app", a) for a in APPS}
TAGS.update({"tag-tier-{}".format(t.lower()): ("cat-tier", t) for t in set(TIERS.values())})
GUEST = ["RHEL_8_64", "WINDOWS_SERVER_2019", "UBUNTU_64"]


# ----------------------------------------------------------------------------------------------
# Cross-vCenter vMotion. Two profiles: "vcf" (the default: everything above, i.e. the VCF 9
# vCenter the tool imports from) and "legacy" (a vSphere 8.0U1 vCenter VMs are moved away from:
# its own folders, portgroups, datastores, credentials, no Workload Management). Each server has
# a compute/storage catalog the placement step reads over REST, and fake_vim answers the VI/JSON
# calls. Everything here is ASSUMED behaviour, not yet observed on a real vCenter.
LEGACY_USER = "administrator@legacy.local"
LEGACY_PASSWORD = "legacy-pw"
DVS_UUID = {"vcf": "50 2a 11 22 33 44 55 66-77 88 99 aa bb cc dd ee",
            "legacy": "50 1b 00 11 22 33 44 55-66 77 88 99 aa bb cc 01"}
# The fakes speak plain HTTP and have no certificate: the tool is told the target's
# thumbprint (--accept-thumbprint) and the fake checks the ServiceLocator carries this.
THUMBPRINT = {"vcf": "AA:BB:CC:DD:EE:FF:00:11:22:33:44:55:66:77:88:99:AA:BB:CC:DD",
              "legacy": "11:22:33:44:55:66:77:88:99:00:AA:BB:CC:DD:EE:FF:11:22:33:44"}
INSTANCE_UUID = {"vcf": "a1b2c3d4-0000-4000-8000-000000000009",
                 "legacy": "a1b2c3d4-0000-4000-8000-000000000008"}
ABOUT = {"vcf": {"version": "9.0.0", "build": "24755230", "apiVersion": "9.0.0.0",
                 "fullName": "VMware vCenter Server 9.0.0 build-24755230"},
         "legacy": {"version": "8.0.2", "build": "22617221", "apiVersion": "8.0.2.0",
                    "fullName": "VMware vCenter Server 8.0.2 build-22617221"}}
# cluster -> (DRS enabled, hosts)
COMPUTE = {"vcf": {"PROD-CL01": (True, ["host-10", "host-11"]), "PROD-CL02": (True, ["host-12"]),
                   "DMZ-CL01": (False, ["host-13"])},
           "legacy": {"OLD-CL01": (True, ["host-71", "host-72"])}}
HOST_NAMES = {"host-10": "esx00.lab", "host-11": "esx01.lab", "host-12": "esx02.lab", "host-13": "esx03.lab",
              "host-71": "old-esx01.lab", "host-72": "old-esx02.lab"}
# resource pool id -> (name, cluster); every cluster has its root pool "Resources"
POOLS = {"vcf": {"resgroup-1": ("Resources", "PROD-CL01"), "resgroup-2": ("Resources", "PROD-CL02"),
                 "resgroup-3": ("Resources", "DMZ-CL01"), "resgroup-10": ("Migration", "PROD-CL01")},
         "legacy": {"resgroup-71": ("Resources", "OLD-CL01")}}
# datastore id -> (name, type, capacity GiB, free GiB, hosts that mount it)
DATASTORES = {"vcf": {"datastore-1": ("vsanDatastore", "VSAN", 4096, 2048, ["host-10", "host-11"]),
                      "datastore-2": ("DS2-Thick", "VMFS", 2048, 900, ["host-10", "host-11", "host-12"]),
                      "datastore-3": ("DMZ-DS", "VMFS", 1024, 10, ["host-13"])},
              "legacy": {"datastore-71": ("LegacyVMFS01", "VMFS", 2048, 800, ["host-71", "host-72"]),
                         "datastore-72": ("LegacyNFS", "NFS", 4096, 3000, ["host-71", "host-72"])}}
# Which datastores each storage policy can place on (POST .../policies/{p}?action=check-compatibility)
POLICY_DATASTORES = {"pol-gold-0001": ["datastore-1", "datastore-2", "datastore-3"],
                     "pol-ds2-0003": ["datastore-2"],
                     "pol-bronze-0002": ["datastore-1", "datastore-2", "datastore-3"]}
LEGACY_FOLDER_TREE = {
    "group-v1":   (None,         ""),
    "group-v100": ("group-v1",   "Legacy-Apps"),
    "group-v101": ("group-v100", "Payroll"),
    "group-v102": ("group-v1",   "Legacy-DB"),
}
LEGACY_NETWORKS = ["Old-VLAN197", "Old-VLAN200"]


def build_inventory(count: int, seed: int = 7, profile: str = "vcf") -> Dict[str, Any]:
    if profile == "legacy":
        return build_legacy_inventory(count, seed)
    inv = _build_vcf_inventory(count, seed)
    inv.update(_profile_catalog("vcf"))
    return inv


def _profile_catalog(profile: str) -> Dict[str, Any]:
    return {"profile": profile, "user": LEGACY_USER if profile == "legacy" else USER,
            "password": LEGACY_PASSWORD if profile == "legacy" else PASSWORD,
            "folder_tree": dict(LEGACY_FOLDER_TREE if profile == "legacy" else FOLDER_TREE),
            "networks": [("dvportgroup-{}".format(700 + i), n, "DISTRIBUTED_PORTGROUP")
                         for i, n in enumerate(LEGACY_NETWORKS)] if profile == "legacy" else
                        [("dvportgroup-{}".format(100 + i), n, "DISTRIBUTED_PORTGROUP") for i, n in enumerate(NETWORKS)]
                        + [("network-{}".format(200 + i), n, k) for i, (n, k) in enumerate(SPARE_NETWORKS)],
            "dvs": {"id": "dvs-{}".format(profile), "uuid": DVS_UUID[profile],
                    # FAKE_VC_DVS_VERSION overrides the legacy switch's version (e.g. 9.0.0, or 9.1.0 for a downgrade)
                    "version": (os.environ.get("FAKE_VC_DVS_VERSION") or "8.0.0") if profile == "legacy" else "9.0.0"},
            "compute": {c: (drs, list(h)) for c, (drs, h) in COMPUTE[profile].items()},
            "pools": dict(POOLS[profile]), "datastores": {k: tuple(v) for k, v in DATASTORES[profile].items()},
            "thumbprint": THUMBPRINT[profile], "instance_uuid": INSTANCE_UUID[profile], "about": dict(ABOUT[profile])}


def _instance_uuid(profile: str, i: int) -> str:
    return "5003{:04x}-{:04x}-4{:03x}-8000-{:012x}".format(len(profile), i, i % 4096, 0xC0FFEE00 + i)


def build_legacy_inventory(count: int, seed: int = 7) -> Dict[str, Any]:
    """A vSphere 8 estate to move VMs away from. Names, folders, portgroups and datastores
    all differ from the VCF side, so every move has to be mapped."""
    rng = random.Random(seed + 1)
    leaves = ["group-v101", "group-v102", "group-v100"]
    vms: Dict[str, Any] = {}
    folders: Dict[str, List[str]] = {f: [] for f in LEGACY_FOLDER_TREE}
    clusters: Dict[str, List[str]] = {"OLD-CL01": []}
    for i in range(count):
        moref = "vm-{}".format(5000 + i)
        nics = {"4000": {"state": "CONNECTED",
                         "backing": {"type": "DISTRIBUTED_PORTGROUP",
                                     "network": "dvportgroup-{}".format(700 + i % len(LEGACY_NETWORKS))},
                         "mac_address": "00:50:56:a0:{:02x}:{:02x}".format(i % 255, rng.randint(0, 255))}}
        ds = ["LegacyVMFS01", "LegacyNFS"][i % 2]
        name = "leg-{}-{:03d}".format(["app", "db", "web"][i % 3], i)
        vms[moref] = {
            "vm": moref, "name": name, "power_state": "POWERED_ON" if i % 5 else "POWERED_OFF",
            "cpu_count": 2, "memory_size_MiB": 4096,
            "_detail": {"cpu": {"count": 2}, "memory": {"size_MiB": 4096}, "guest_OS": GUEST[i % len(GUEST)],
                        "host": "host-{}".format(71 + i % 2), "nics": nics,
                        "hardware": {"version": "VMX_19"},
                        "disks": {"2000": {"label": "Hard disk 1", "capacity": 20 * 1024 ** 3,
                                           "backing": {"type": "VMDK_FILE",
                                                       "vmdk_file": "[{}] {}/{}.vmdk".format(ds, name, name)}}},
                        "floppies": {}, "serial_ports": {}, "parallel_ports": {},
                        "cdroms": {"3000": {"state": "NOT_CONNECTED", "backing": {"type": "CLIENT_DEVICE"}}},
                        "identity": {"instance_uuid": _instance_uuid("legacy", i),
                                     "bios_uuid": _instance_uuid("legacybios", i)}},
            "_tools": "RUNNING", "_ip": "203.0.113.{}".format(i % 250 + 1), "_tags": [],
            "_uuid": _instance_uuid("legacy", i),
        }
        folders[leaves[i % len(leaves)]].append(moref)
        clusters["OLD-CL01"].append(moref)
    inv = {"vms": vms, "folders": folders, "clusters": clusters}
    inv.update(_profile_catalog("legacy"))
    return inv


def _build_vcf_inventory(count: int, seed: int = 7) -> Dict[str, Any]:
    rng = random.Random(seed)
    vms: Dict[str, Any] = {}
    folder_members: Dict[str, List[str]] = {f: [] for f in FOLDER_TREE}
    cluster_members: Dict[str, List[str]] = {c: [] for c in CLUSTERS}
    for i in range(count):
        moref = "vm-{}".format(1483400 + i * 2)
        folder = PLACEMENT[i % len(PLACEMENT)]
        cluster = CLUSTERS[i % len(CLUSTERS)]
        nic_count = 2 if i % 9 == 0 else 1
        nics = {}
        for n in range(nic_count):
            nics[str(4000 + n)] = {
                # readiness: a disconnected adapter now and then
                "state": "NOT_CONNECTED" if (i % 19 == 0 and n == 0) else "CONNECTED",
                "backing": {
                    "type": "DISTRIBUTED_PORTGROUP",
                    "network": "dvportgroup-{}".format(NETWORKS.index(
                        NETWORKS[(i + n) % len(NETWORKS)]) + 100),
                },
                "mac_address": "00:50:56:{:02x}:{:02x}:{:02x}".format(i % 255, n, rng.randint(0, 255)),
            }
        vms[moref] = {
            "vm": moref,
            "name": "{}-{:03d}".format(["app", "web", "db", "svc"][i % 4], i),
            "power_state": "POWERED_ON" if i % 7 else "POWERED_OFF",
            "cpu_count": [2, 4, 8][i % 3],
            "memory_size_MiB": [4096, 8192, 16384][i % 3],
            "_detail": {
                "cpu": {"count": [2, 4, 8][i % 3]},
                "memory": {"size_MiB": [4096, 8192, 16384][i % 3]},
                "guest_OS": GUEST[i % len(GUEST)],
                "host": "host-{}".format(10 + (i % 4)),
                "nics": nics,
                "hardware": {"version": "VMX_08" if i % 23 == 0 else "VMX_19"},
                "disks": dict({"2000": {"label": "Hard disk 1", "capacity": (20 + 10 * (i % 4)) * 1024 ** 3,
                                         "backing": {"type": "VMDK_FILE", "vmdk_file": "[{}] vm-{}/disk1.vmdk".format(
                                             ["vsanDatastore", "DS2-Thick"][i % 2], i)}}},
                              **({"2001": {"label": "Hard disk 2", "backing": {"type": "RDM"}}}
                                 if i % 17 == 0 else {})),
                "floppies": {}, "serial_ports": {}, "parallel_ports": {},
                "cdroms": {"3000": {"state": "CONNECTED" if i % 13 == 0 else "NOT_CONNECTED",
                                    "backing": {"type": "ISO_FILE" if i % 13 == 0 else "CLIENT_DEVICE"}}},
            },
            "_uuid": _instance_uuid("vcf", i),
            "_tools": "RUNNING" if i % 11 else "NOT_RUNNING",
            # every third VM answers on loopback; the rest sit on TEST-NET (never reachable)
            "_ip": "127.0.0.1" if i % 3 == 0 else "203.0.113.{}".format(i % 250 + 1),
            "_tags": ["tag-app-{}".format(APPS[(i // 4) % len(APPS)].lower())]
                     + (["tag-tier-{}".format(TIERS[["app", "web", "db", "svc"][i % 4]].lower())]),
        }
        vms[moref]["_detail"]["identity"] = {"instance_uuid": vms[moref]["_uuid"],
                                             "bios_uuid": _instance_uuid("vcfbios", i)}
        folder_members[folder].append(moref)
        cluster_members[cluster].append(moref)
    return {"vms": vms, "folders": folder_members, "clusters": cluster_members}


class Handler(BaseHTTPRequestHandler):
    # Kept for old callers; each server now carries its own (`server.inventory`), so a legacy
    # and a VCF fake can run side by side in one process.
    inventory: Dict[str, Any] = {}

    @property
    def inv(self) -> Dict[str, Any]:
        return getattr(self.server, "inventory", None) or Handler.inventory

    def log_message(self, *args) -> None:  # silence
        pass

    def _send(self, code: int, payload: Any) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _authed(self) -> bool:
        return self.headers.get("vmware-api-session-id") == TOKEN

    def _storage_compliance_response(self, moref: str) -> None:
        vm = self.inv["vms"].get(moref)
        if not vm:
            self._send(404, {"error": "no such vm"})
            return
        mode = os.environ.get("FAKE_VC_STORAGE_COMPLIANCE", "")
        if mode == "forbidden":
            self._send(403, {"error_type": "UNAUTHORIZED",
                             "messages": [{"default_message": "System.Read is required"}]})
            return
        if mode == "old":
            self._send(404, {"error": "not found"})
            return
        if mode == "nopolicy":
            self._send(200, None)
            return
        if vm.get("_compliance_lag"):    # just landed: SPBM has not caught up yet
            vm["_compliance_lag"] -= 1
            self._send(200, {"overall_compliance": "OUT_OF_DATE", "vm_home": {"status": "OUT_OF_DATE"},
                             "disks": {"2000": {"status": "OUT_OF_DATE"}}})
            return
        overall = {"noncompliant": "NON_COMPLIANT", "outofdate": "OUT_OF_DATE",
                  "unknown": "UNKNOWN_COMPLIANCE"}.get(mode, "COMPLIANT")
        # FAKE_VC_NONCOMPLIANT_VMS="web-005": those VMs (by name) fail their policy on disk 2000 only, with a
        # cause and a healthy home -- the shape a thin disk under a thick-provisioning policy would have.
        if vm.get("name") in [n.strip() for n in os.environ.get("FAKE_VC_NONCOMPLIANT_VMS", "").split(",") if n.strip()]:
            self._send(200, {"overall_compliance": "NON_COMPLIANT", "vm_home": {"status": "COMPLIANT"},
                             "disks": {"2000": {"status": "NON_COMPLIANT", "failure_cause": [
                                 {"id": "com.vmware.spbm.fake", "args": [],
                                  "default_message": STORAGE_COMPLIANCE_CAUSE["NON_COMPLIANT"]}]}}})
            return
        disk_info = {"status": overall}
        cause = STORAGE_COMPLIANCE_CAUSE.get(overall)
        if cause:
            disk_info["failure_cause"] = [{"id": "com.vmware.spbm.fake", "default_message": cause, "args": []}]
        self._send(200, {
            "overall_compliance": overall,
            "vm_home": dict(disk_info),
            "disks": {"2000": dict(disk_info)},
        })

    def _vm_policy_response(self, moref: str) -> None:
        vm = self.inv["vms"].get(moref)
        if not vm:
            self._send(404, {"error": "no such vm"})
            return
        mode = os.environ.get("FAKE_VC_VM_POLICY", "")
        if mode == "forbidden":
            self._send(403, {"error_type": "UNAUTHORIZED",
                             "messages": [{"default_message": "StorageProfile.View is required"}]})
            return
        if mode == "none":
            self._send(200, {"disks": {}})
            return
        if vm.get("_policy"):        # a VM that landed by cross-vCenter vMotion: what its spec asked for
            self._send(200, {"vm_home": vm["_policy"].get("vm_home"), "disks": dict(vm["_policy"].get("disks") or {})})
            return
        disks = {key: "pol-gold-0001" for key in vm["_detail"].get("disks", {})}
        # FAKE_VC_WRONG_POLICY_VMS="web-005,web-013": those VMs (by name) have disk 2000 on Bronze, whatever
        # the mode -- a discover run again reads the same wrong policy, as it would in a real estate.
        if vm.get("name") in [n.strip() for n in os.environ.get("FAKE_VC_WRONG_POLICY_VMS", "").split(",") if n.strip()]:
            disks["2000"] = "pol-bronze-0002"
        if mode == "wrong":
            disks["2000"] = "pol-bronze-0002"
        if mode == "nodisk":
            disks.pop("2000", None)
        self._send(200, {"vm_home": "pol-gold-0001", "disks": disks})

    def do_POST(self) -> None:  # noqa: N802
        if self.path.startswith("/sdk/"):
            import fake_vim
            fake_vim.handle(self, "POST")
            return
        if self.path.startswith("/api/cis/tagging/tag-association"):
            if not self._authed():
                self._send(401, {"error": "unauthenticated"})
                return
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length) or b"{}")
            vms = self.inv["vms"]
            out = []
            for obj in body.get("object_ids", []):
                vm = vms.get(obj.get("id"))
                if vm:
                    out.append({"object_id": obj, "tag_ids": vm["_tags"]})
            self._send(200, out)
            return
        parsed = urllib.parse.urlparse(self.path)
        if (parsed.path.startswith("/api/vcenter/vm/") and parsed.path.endswith("/storage/policy/compliance")
                and urllib.parse.parse_qs(parsed.query).get("action") == ["check"]):
            if not self._authed():
                self._send(401, {"error": "unauthenticated"})
                return
            self._storage_compliance_response(parsed.path.split("/")[4])
            return
        if (parsed.path.startswith("/api/vcenter/storage/policies/")
                and urllib.parse.parse_qs(parsed.query).get("action") == ["check-compatibility"]):
            if not self._authed():
                self._send(401, {"error": "unauthenticated"})
                return
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length) or b"{}")
            pid = urllib.parse.unquote(parsed.path.split("/")[5])
            if pid not in STORAGE_POLICIES:
                self._send(404, {"error": "no such policy"})
                return
            ok = set(POLICY_DATASTORES.get(pid, []))
            asked = body.get("datastores") or list(self.inv.get("datastores") or {})
            self._send(200, {"compatible_datastores": [{"datastore": d} for d in asked if d in ok],
                             "incompatible_datastores": [{"datastore": d} for d in asked if d not in ok]})
            return
        if self.path != "/api/session":
            self._send(404, {"error": "not found"})
            return
        import base64
        auth = self.headers.get("Authorization", "")
        if not auth.startswith("Basic "):
            self._send(401, {"error": "no credentials"})
            return
        decoded = base64.b64decode(auth[6:]).decode("utf-8")
        user, _, password = decoded.partition(":")
        if user != self.inv.get("user", USER) or password != self.inv.get("password", PASSWORD):
            self._send(401, {"error": "invalid credentials"})
            return
        self._send(201, TOKEN)

    def do_DELETE(self) -> None:  # noqa: N802
        self._send(204, None)

    def do_GET(self) -> None:  # noqa: N802
        if self.path.startswith("/sdk/"):
            import fake_vim
            fake_vim.handle(self, "GET")
            return
        if not self._authed():
            self._send(401, {"error": "unauthenticated"})
            return
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        query = urllib.parse.parse_qs(parsed.query)
        inv = self.inv

        if path == "/api/vcenter/vm":
            items = list(inv["vms"].values())
            if "folders" in query:
                wanted = set()
                for f in query["folders"]:
                    wanted |= set(inv["folders"].get(f, []))
                items = [v for v in items if v["vm"] in wanted]
            if "clusters" in query:
                wanted = set()
                for c in query["clusters"]:
                    wanted |= set(inv["clusters"].get(c, []))
                items = [v for v in items if v["vm"] in wanted]
            if "power_states" in query:
                items = [v for v in items if v["power_state"] in query["power_states"]]
            self._send(200, [{k: v for k, v in vm.items() if not k.startswith("_")}
                             for vm in items])
            return

        if path.startswith("/api/cis/tagging/tag/"):
            tid = path.rsplit("/", 1)[-1]
            if tid not in TAGS:
                self._send(404, {"error": "no such tag"})
                return
            cat, name = TAGS[tid]
            self._send(200, {"id": tid, "name": name, "category_id": cat})
            return

        if path.startswith("/api/cis/tagging/category/"):
            cid = path.rsplit("/", 1)[-1]
            self._send(200, {"id": cid, "name": CATEGORIES.get(cid, cid)})
            return

        if path.startswith("/api/vcenter/vm/") and path.endswith("/guest/identity"):
            vm = inv["vms"].get(path.split("/")[4])
            if not vm or vm["_tools"] != "RUNNING" or vm["power_state"] != "POWERED_ON":
                self._send(503, {"error": "tools not running"})
                return
            self._send(200, {"ip_address": vm["_ip"], "host_name": vm["name"]})
            return

        if path.startswith("/api/vcenter/vm/") and path.endswith("/tools"):
            moref = path.split("/")[4]
            vm = inv["vms"].get(moref)
            self._send(200, {"run_state": vm["_tools"]} if vm else {})
            return

        if path.startswith("/api/vcenter/vm/") and path.endswith("/storage/policy/compliance"):
            self._storage_compliance_response(path.split("/")[4])
            return

        if path.startswith("/api/vcenter/vm/") and path.endswith("/storage/policy"):
            self._vm_policy_response(path.split("/")[4])
            return

        if path == "/api/vcenter/storage/policies":
            self._send(200, [{"policy": pid, "name": name, "description": ""}
                             for pid, name in STORAGE_POLICIES.items()])
            return

        if path.startswith("/api/vcenter/namespaces/instances/"):
            namespace = urllib.parse.unquote(path.split("/")[5])
            mode = os.environ.get("FAKE_VC_NS_POLICY", "")
            if mode == "forbidden":
                self._send(403, {"error_type": "UNAUTHORIZED",
                                 "messages": [{"default_message": "System.Read is required"}]})
                return
            known = {n["namespace"]: n for n in NAMESPACE_INSTANCES}
            if namespace not in known and namespace in NAMESPACE_STORAGE:
                known[namespace] = {"namespace": namespace, "cluster": "PROD-CL01", "description": ""}
            if namespace not in known:
                self._send(404, {"error": "no such namespace"})
                return
            info = {"cluster": known[namespace]["cluster"], "config_status": "RUNNING",
                    "description": known[namespace]["description"]}
            if mode != "nostorage":
                info["storage_specs"] = [{"policy": pid, "limit": 262144}
                                         for pid in NAMESPACE_STORAGE.get(namespace, [])]
            self._send(200, info)
            return

        if path.startswith("/api/vcenter/vm/"):
            moref = path.split("/")[4]
            vm = inv["vms"].get(moref)
            if not vm:
                self._send(404, {"error": "no such vm"})
                return
            detail = dict(vm["_detail"])
            # FAKE_VC_ODD_VMS="app-008:snapshot,web-009:serial,db-010:floppy,svc-011:big": disk and device oddities,
            # opt-in so the grades other tests count do not move.
            for item in [x.strip() for x in os.environ.get("FAKE_VC_ODD_VMS", "").split(",") if x.strip()]:
                who, _, kind = item.partition(":")
                if who != vm["name"]:
                    continue
                if kind == "snapshot":
                    detail["disks"] = {k: dict(v, backing=dict(v.get("backing") or {}, vmdk_file="[vsanDatastore] {}/disk1-000001.vmdk".format(vm["name"])))
                                       for k, v in detail["disks"].items()}
                elif kind in ("serial", "floppy", "parallel"):
                    key = {"serial": "serial_ports", "floppy": "floppies", "parallel": "parallel_ports"}[kind]
                    detail[key] = {"9000": {"label": kind, "state": "CONNECTED"}}
                elif kind == "big":
                    detail["disks"] = {k: dict(v, capacity=3 * 1024 ** 4) if k == "2000" else v for k, v in detail["disks"].items()}
            detail["name"] = vm["name"]
            detail["power_state"] = vm["power_state"]
            self._send(200, detail)
            return

        if path == "/api/vcenter/folder":
            tree = inv.get("folder_tree") or FOLDER_TREE
            items = [{"folder": fid, "name": name, "type": "VIRTUAL_MACHINE"}
                     for fid, (parent, name) in tree.items() if parent is not None]
            if "parent_folders" in query:
                wanted = set(query["parent_folders"])
                items = [it for it in items if tree[it["folder"]][0] in wanted]
            if "folders" in query:
                items = [it for it in items if it["folder"] in set(query["folders"])]
            self._send(200, items)
            return

        if path == "/api/vcenter/datacenter":
            self._send(200, [{"datacenter": "datacenter-1", "name": "LabDC"}])
            return

        if path == "/api/vcenter/datacenter/datacenter-1":
            self._send(200, {"name": "LabDC", "vm_folder": "group-v1",
                             "host_folder": "group-h1", "datastore_folder": "group-s1",
                             "network_folder": "group-n1"})
            return

        if path == "/api/vcenter/cluster":
            self._send(200, [{"cluster": name, "name": name,
                              "drs_enabled": (inv.get("compute") or {}).get(name, (True, []))[0],
                              "ha_enabled": True} for name in inv["clusters"]])
            return

        if path.startswith("/api/vcenter/cluster/"):
            cid = urllib.parse.unquote(path.split("/")[4])
            if cid not in inv["clusters"]:
                self._send(404, {"error": "no such cluster"})
                return
            drs, _hosts = (inv.get("compute") or {}).get(cid, (True, []))
            self._send(200, {"name": cid, "resource_pool": next(
                (p for p, (n, c) in (inv.get("pools") or {}).items() if c == cid and n == "Resources"), ""),
                "drs_enabled": drs, "ha_enabled": True})
            return

        if path == "/api/vcenter/network":
            nets = inv.get("networks") or (
                [("dvportgroup-{}".format(100 + i), n, "DISTRIBUTED_PORTGROUP") for i, n in enumerate(NETWORKS)]
                + [("network-{}".format(200 + i), n, k) for i, (n, k) in enumerate(SPARE_NETWORKS)])
            items = [{"network": nid, "name": name, "type": kind} for nid, name, kind in nets]
            if "types" in query:
                items = [it for it in items if it["type"] in query["types"]]
            if "names" in query:
                items = [it for it in items if it["name"] in query["names"]]
            self._send(200, items)
            return

        if path == "/api/vcenter/host":
            compute = inv.get("compute") or {}
            if compute:
                pairs = [(h, c) for c, (_drs, hs) in compute.items() for h in hs]
            else:
                pairs = [("host-{}".format(10 + i), "") for i in range(4)]
            if "clusters" in query:
                pairs = [(h, c) for h, c in pairs if c in query["clusters"]]
            self._send(200, [{"host": h, "name": HOST_NAMES.get(h, h), "connection_state": "CONNECTED",
                              "power_state": "POWERED_ON"} for h, _c in pairs])
            return

        if path == "/api/vcenter/resource-pool":
            items = [{"resource_pool": rid, "name": name, "_cluster": c}
                     for rid, (name, c) in (inv.get("pools") or {}).items()]
            if "clusters" in query:
                items = [it for it in items if it["_cluster"] in query["clusters"]]
            self._send(200, [{k: v for k, v in it.items() if not k.startswith("_")} for it in items])
            return

        if path == "/api/vcenter/datastore":
            items = [(did, d) for did, d in (inv.get("datastores") or {}).items()]
            if "hosts" in query:
                items = [(did, d) for did, d in items if set(d[4]) & set(query["hosts"])]
            if "names" in query:
                items = [(did, d) for did, d in items if d[0] in query["names"]]
            self._send(200, [{"datastore": did, "name": d[0], "type": d[1], "capacity": d[2] * 1024 ** 3,
                              "free_space": d[3] * 1024 ** 3} for did, d in items])
            return

        if path.startswith("/api/vcenter/namespaces") and inv.get("profile") == "legacy":
            self._send(404, {"error": "Workload Management is not enabled"})   # a vSphere 8 estate
            return

        if path == "/api/vcenter/namespaces/instances":
            mode = os.environ.get("FAKE_VC_NS_LIST", "")
            if mode == "forbidden":
                self._send(403, {"error_type": "UNAUTHORIZED",
                                 "messages": [{"default_message": "System.Read is required"}]})
                return
            if mode == "old":
                self._send(404, {"error": "not found"})
                return
            if mode == "empty":
                self._send(200, [])
                return
            self._send(200, NAMESPACE_INSTANCES)
            return

        if path.startswith("/api/vcenter/namespaces/") and path.endswith("/networks/nsx/subnets"):
            namespace = urllib.parse.unquote(path.split("/")[4])
            mode = os.environ.get("FAKE_VC_SUBNET_LIST", "")
            if mode == "forbidden":
                self._send(403, {"error_type": "UNAUTHORIZED",
                                 "messages": [{"default_message": "System.Read is required"}]})
                return
            if mode == "old":
                self._send(404, {"error": "not found"})
                return
            if mode == "empty":
                self._send(200, {"subnets": []})
                return
            if namespace not in {n["namespace"] for n in NAMESPACE_INSTANCES}:
                self._send(404, {"error": "no such namespace"})
                return
            self._send(200, {"subnets": NAMESPACE_SUBNETS.get(namespace, [])})
            return

        self._send(404, {"error": "unsupported path {}".format(path)})


def serve(count: int = 50, port: int = 0, profile: str = "vcf", world: Any = None) -> tuple:
    """Start one fake vCenter. `world` (fake_vim.World) links a legacy and a VCF fake so a
    relocate on one lands the VM on the other."""
    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    server.inventory = build_inventory(count, profile=profile)
    if profile == "vcf":
        Handler.inventory = server.inventory
    server.vim_tasks = {}
    if world is not None:
        world.add(server)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, server.server_address[1]


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--vms", type=int, default=50)
    ap.add_argument("--port", type=int, default=8099)
    args = ap.parse_args()
    srv, port = serve(args.vms, args.port)
    print("fake vCenter on http://127.0.0.1:{} ({} VMs)".format(port, args.vms))
    print("user: {}  password: {}".format(USER, PASSWORD))
    try:
        threading.Event().wait()
    except KeyboardInterrupt:
        srv.shutdown()
