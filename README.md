# vcfa-import

Bulk-import vCenter VMs into VCF Automation namespaces.

> **Experimental and unsupported. Use entirely at your own risk.** This tool
> changes production infrastructure, and some of those changes cannot be undone.
> It is provided "as is", without warranty of any kind, and is not a VMware or
> Broadcom product. Read [DISCLAIMER.md](DISCLAIMER.md) before using it. Using
> the tool means you accept those terms.

VCF 9.1's Mobility Operator imports VMs by applying an `ImportOperationBatch`
to a Supervisor namespace ([Tomas Fojta's
walkthrough](https://fojta.wordpress.com/2026/06/19/how-to-import-vms-into-vcf-automation/)).
Hand-writing those manifests is fine for a handful of VMs. This tool exists for
the case where you have 1800 of them. It pulls your whole VM inventory out of
vCenter, lets you choose which VMs are in scope, turns that choice into batched
manifests, applies them against your live VCF context with a controlled amount
of concurrency, tracks every VM's state in a resumable local database, and tells
you exactly what failed and why.

```
vCenter ──discover──> folder tree ──select --folder──> selection ──stage──>
    import queue ──precheck──> run ──> committed in VCFA
```

It is a **wrapper around `kubectl`**, not a reimplementation of it — whatever
authentication already works for your Supervisor context works here.

---

## See it work first

```bash
python tools/demo.py --keep ./rehearsal
```

Runs a complete campaign -- discover, select, stage, preflight, precheck,
import in waves, retry, export -- against a simulated vCenter and a simulated
Mobility Operator. No cluster, no vCenter, nothing real is contacted. It injects
import failures so you can watch the rollback -- ownership handed back to
vCenter, batch deleted, VMs retried and landing -- and leaves a workspace
containing the picker, the report, the tracker CSVs, the ledger and every
generated manifest.

```
--vms 200          how many VMs the fake vCenter serves
--scenario flaky   fail at precheck instead of import
--scenario happy   no injected failures
--batch-size 25    batch sizing to rehearse
```

The same simulation, driven from the browser instead:

```bash
python tools/web_demo.py --keep ./webdemo     # opens the console on http://127.0.0.1:8765
```

---

## The web console

```bash
python vcfa-import.pyz -c vcfa-import.toml serve --open
```

Everything the CLI does, from a browser: discover, select, map, arrange waves,
execute, then follow progress and triage failures. It is the same engine,
state database and ledger as the CLI. The two can be used interchangeably on
one workspace, and a batch started from either shows up in both.

**Layout.** The sidebar leads with the six stages as a vertical stepper,
Discover → Select VMs → Map & Stage → Waves → Execute → Validate:
- A tick marks each stage that is done.
- A line under each stage says where it stands, such as *75 selected* or
  *48 of 75 committed*.
- The next stage to do is outlined.

Each stage page is one column of numbered sections that you work down, and it
ends with a bar leading to the next stage. Below the stepper, two collapsible
groups hold everything else:
- **Monitor**: Overview, Import queue, Batches and Triage. **Activity & logs** is a pane on the right of every page (below).
- **Admin**: Change control, Settings and Help.

A group opens by itself when you land on one of its pages. While a group is
closed, its alerts still show on it, such as a red failure count. The open or
closed state is remembered per browser.

| page | what you do there |
|---|---|
| **Overview** (Monitor) | Campaign totals, progress by wave, namespace and application (with time left per wave), live batches, recent failures, requests waiting for approval, the next change window, and a *next step* prompt that tells you what to do now |
| **1 Discover** | Connect to vCenter (server/user pre-filled from `VCFA_VC_*`; the password is used once and never stored) and read the inventory, with a live progress bar |
| **2 Select VMs** | Folder tree with tri-state checkboxes (a folder takes its whole subtree), then the VM list with search and facet filters (including **readiness**, vCenter **tag** and **application**), shift-click ranges and saved views. An optional, folded-away bar sets a namespace, wave or application on the selection by hand |
| **3 Map & Stage** | Edit the folder and portgroup maps in place. Each folder and network of the selection shows what it resolves to, or **unmapped**, with one-click *+ Map*. A folded *What you can map to* panel (its summary counts them; open it when you need the list, and filter it by name) lists the Supervisor's namespaces, its Subnets and SubnetSets (each with the namespace it lives in, VPC ones included) and every vCenter portgroup from the last discovery; each is suggested as you type in the matching field, a click fills the field you are in (or adds an unmapped portgroup to the map), and names that do not exist are flagged; if two maps name different namespaces for a VM, the preview says which one won. An optional **tag map** places VMs by vCenter tag. A live preview shows exactly which VMs stage, into which namespace and wave, and which can't be placed. Entries that match no discovered VM (a folder renamed or moved in vCenter, a tag removed) are flagged, with a button to remove them. Staging saves the maps to the same CSVs the CLI uses |
| **4 Waves** | One row per wave, top to bottom, with its folders and its estimated time. Drag a VM or a whole folder between waves, drop onto *New wave*, and reorder waves with ← →. The pencil names a wave and keeps notes on it, typically the tenant it moves (see [Naming waves](#naming-waves)). With *Move whole apps* an application moves as one; apps split across waves are flagged, with *Pull into wave N*. VMs already in a batch are locked and cannot move |
| **5 Execute** | Preflight checklist, then precheck or import per wave, with an optional folder scope, batch size, parallelism, dry run and *roll back failures after the run*. You review the batch plan before anything is applied; an import under `commitAction: Auto` makes you type `IMPORT`. When a precheck passes for every VM it ran, the page switches to Import for the same waves and folder, ready to review; it never starts the import for you, and a precheck with failures stays on Precheck. Includes a commit gate, a *Watch* for batches left over from an earlier session, an ETA per wave, what is held back and why, post-import verification, and *Schedule…* to run it in a change window instead |
| **Import queue** (Monitor) | Every VM with state, application and verification filters and saved views; bulk retry / skip / move wave / verify / roll back / abandon |
| **Batches** (Monitor) | Every `ImportOperationBatch` with its members, the manifest that was applied, and its events |
| **Triage** (Monitor) | Failures grouped by cause (VM-specific details are normalised away), each with the likely fix and the right buttons: retry, skip, abandon, roll back. Also stalled VMs, rolled-back VMs, and batches safe to clean up |
| **Activity & logs** (the pane on the right) | A column of the page, never a floating window: it sits beside whatever stage you are on and collapses to a thin rail (the `Activity & logs` entry in the sidebar, or the chevron in its header, toggles it; the state is remembered per browser; **Wider** makes it roomier). A new job never opens a collapsed pane: the rail shows it running. Two tabs. **Log**: the followed job's live log (job picker, filter, *problems only*, Stop). **Timeline**: one pane for "what is it doing, and why is it stuck?". **Right now**: a verdict (idle, running, possibly stuck, needs attention) and the signals behind it, each with what to do: a known cause in an operator message (such as the Supervisor's DNS stall) named while the batch still runs, each batch's age against `batch_timeout_minutes`, a job that has gone quiet, batches left on the cluster that nothing polls, timed-out batches, VMs held at the commit gate, a CLI run holding the workspace. **Timeline**: jobs, events and state changes in one stream, a batch's VMs collapsed into one entry, filtered to problems, jobs, state changes or events; pick a job to see only its window. Clicking a job there opens its log in the Log tab. Downloads at the foot: tracker.csv, transitions.csv, ledger.jsonl, report.html |
| **Change control** (Admin) | Change windows on a week timeline (plan one and see whether the work fits before it closes), and the approvals queue for the two-person rule |
| **Settings** (Admin) | Guardrails (pacing, safety, governance, applications, verification) with their file values and allowed ranges, notification channels with a *Test* button, and people: personal links for viewers, operators and admins |
| **Help & guides** (Admin) | The welcome tour, a step-by-step *first import*, this README and the lab guide rendered offline with a table of contents, and a searchable glossary |

**App icon.** A "V" drops the VM into the automation platform. It appears in
the sidebar, the browser tab, the sign-in card, the welcome tour and on
`vcfa-import.exe`. It uses one geometry in two cuts (full from 40 px up, a
heavier small cut for 32 px and below) and four colourways from the icon proof:
- navy, the default;
- navy with a light edge, on dark themes;
- light, under vCenter Classic's blue header;
- mono, when printing.

`tools/make_icons.py` writes the SVGs and builds the `.ico` with the standard
library only.

**Look and feel.** The Overview opens on the **Migration Stream**: every VM is a
particle, flowing from vCenter through precheck and import into VCF Automation,
with anything that needs attention pooled underneath. The same stream follows
you to Execute while a run is in progress. Behind the glass, a slow aurora
reacts to the campaign: failures tint it with a hazard colour, held commits
turn it amber, a running job quickens it, and a finished campaign blooms.

- **Theme Studio** (palette icon, top right): nine themes. Seven are generated -- Aurora, Nebula,
  Solar Flare, Phosphor, Graphite, Glacier, Daylight -- with a hue shift, glow
  intensity, and motion (Full / Calm / Off). Palettes are generated in OKLCH so
  every hue stays legible, and status colours keep their meaning in every theme.
  Your operating system's *reduce motion* setting selects Off automatically.
- **Design-language themes**: two more themes restyle the whole console after
  familiar VMware tools, with their own layout details, fonts and icons rather
  than just colours. They are flat by design (no aurora, glow or glass), so hue
  shift and glow do not apply to them.
  - *VMware Modern*: the dark Clarity look of the HTML5 vSphere Client. It has
    slate panels, outlined uppercase buttons, underlined tabs and fields, and
    thin line icons.
  - *vCenter Classic*: the Flex-era Web Client. It has a blue gradient title
    bar, grey-blue panels with gradient headers, glossy buttons, zebra tables
    and colourful filled icons in the navigation.

  Fonts are never downloaded, because the jump box may be air-gapped:
  - *Clarity City* or *Metropolis* is used if installed, otherwise Avenir or
    Segoe UI.
  - Classic uses Arial or Tahoma.

  The icons are original drawings in each style. The themes are inspired by
  these tools and are not affiliated with VMware.
- **Command palette** (`Ctrl+K` or `/`): jump to any page, VM or batch, run
  preflight/refresh/watch/verify, or switch theme, from the keyboard.
- **Stream lanes**: the Migration Stream flows by stage, or regroups its
  particles into one lane per wave, namespace or application, coloured by state.
- **Density**: *Compact* in the Theme Studio fits more rows on a screen.
- **Rendering: Auto / Full / Lite.** Frosted glass and the aurora cost almost
  nothing on a GPU and a great deal on a machine without one -- a jump box VM
  or a remote desktop session, where every frame is composited in software.
  *Auto* (the default) checks for hardware acceleration and switches to
  **Lite** without it: same layout, colours and status meaning, no glass, no
  aurora, no pointer effects. Measured in software rendering, a frame costs
  about 2 ms in Lite against 14-40 ms in Full. If Auto guesses wrong, pick Full
  or Lite in the Theme Studio or with `Ctrl+K` -> *Rendering*.
  (`python tools/ui_perf.py` measures it on your machine.)

**Help while you work.** The first visit opens a two-minute welcome tour
(it changes nothing; re-run it from *Help & guides* or `Ctrl+K`). A small **?**
sits next to every value that matters -- commitAction, batch size, dry run,
the maps, the subnet, readiness and more -- and explains it on hover or tap,
with a link to the right section of the lab guide or this README, which the
console carries offline. Status pills explain themselves too. Experts can
hide the marks under *Help & guides -> Hints*.

Long operations run as background **jobs**. Their log streams into a panel at
the bottom of every page, and is kept under `<workdir>/jobs/` so it survives a
restart. **Stop** acts like the first Ctrl-C: nothing new is applied, and
batches already on the cluster are polled to completion. Only one job runs at a
time.

**Safety.** The console listens on `127.0.0.1` by default and needs the access
token printed at start-up (the link carries it after `#t=`, so it never reaches
a server log). Every API call sends it in a header, so another web page in the
same browser cannot drive the console. Requests naming a foreign `Host` are
refused. Cluster-changing actions need an explicit confirmation, which the
server enforces as well as the UI. The start-up link is the **owner** (an
admin); give colleagues their own links from Settings -> People (see
[Campaign controls](#campaign-controls)). To reach it from your desk, keep it on
loopback and tunnel:

```bash
ssh -L 8765:127.0.0.1:8765 jumpbox        # then open the printed link locally
```

On a Linux jump box, run `serve` inside `tmux` so it survives your SSH session,
and reach it through the tunnel above. No SSH on the jump box (a Windows jump
box over RDP, say)? Use the browser on the jump box itself. [LAB-GUIDE.md](LAB-GUIDE.md#prefer-a-browser-run-the-same-lab-from-the-web-console)
walks through the whole setup: kubectl login, the map files, the access link,
the ways to reach the console, and each lab step in the console.

```
serve [--host 127.0.0.1] [--port 8765] [--token T] [--open]
      [--folder-map folder-map.csv] [--map portgroup-map.csv] [--tag-map tag-map.csv]   # default: next to the config
```

Like the rest of the tool it is standard library only, and the UI is plain
HTML/CSS/JS with no CDN, so it works on an air-gapped jump box and ships inside
the `.pyz` and `.exe`.

---

## Requirements

| | |
|---|---|
| Python | 3.11+ (standard library only — no pip install). Ubuntu 24.04 ships 3.12; on 22.04 (3.10) `sudo apt install python3.11` and run the tool with `python3.11`. The native binary and installer packages (below) need no Python at all |
| `kubectl` | on `PATH`, logged in to the Supervisor |
| VCF | 9.1 or later (Mobility Operator CRDs) |
| Permissions | ability to create `importoperationbatches` in the target namespaces |

PyYAML is needed only to run the offline test suite, never by the tool itself.

## Install

From least to most packaging:

```bash
python vcfa-import.py --help          # from the source tree
python vcfa-import.pyz --help         # single file, any OS with Python 3.11+
./vcfa-import --help                  # Linux, no Python required
vcfa-import.exe --help                # Windows, no Python required
```

`tools/build.py` produces the `.pyz` (no extra tooling needed) and, with
PyInstaller installed, a single native binary with Python embedded -- plus a
`.zip`/`.tar.gz` bundling that binary with this README, the lab guide, examples
and source. PyInstaller doesn't cross-compile, so the native binary for a
platform can only be built by running `tools/build.py` *on* that platform.

**Installer packages**, for a jump box you want vcfa-import to just be "on",
rather than a file you remember to run from somewhere:

- **Windows:** `vcfa-import-<ver>-windows-amd64-setup.exe`, built with
  [Inno Setup](https://jrsoftware.org/isinfo.php) (`winget install
  JRSoftware.InnoSetup`, then `tools/build.py` finds `ISCC.exe` on its own).
  Installs per-user (no admin rights needed), adds a Start Menu entry, and adds
  itself to your `PATH`. The licence page is the Apache 2.0 licence above; the
  terms-of-use page right after it is shown for reading only -- the installer
  itself records no acceptance of it. `vcfa-import accept` (above) is the one
  place acceptance is ever recorded, and it still runs at first use either way.
- **Linux:** `vcfa-import-<ver>-linux-<arch>-installer.tar.gz` -- extract it and
  run `./install.sh` (installs to `~/.local/share`, links into `~/.local/bin`)
  or `sudo ./install.sh` (installs to `/opt`, links into `/usr/local/bin`).
  `./uninstall.sh` removes it again. Built by
  [`.github/workflows/build-linux.yml`](.github/workflows/build-linux.yml) on
  an Ubuntu runner (PyInstaller can't cross-compile from Windows/macOS). Needs
  glibc 2.35+ to run (Ubuntu 22.04+, Debian 12+) -- **not** RHEL 8 or 9, which
  ship older glibc; rebuilding inside a `manylinux_2_28` container would be
  needed for those.

Either way, **[LAB-GUIDE.md](LAB-GUIDE.md)** walks through a first run against
a real Supervisor, and `kubectl` on `PATH` and logged in is still required --
no installer bundles it.

---

## Terms of use and licence

**Nobody uses vcfa-import without accepting its terms of use first**
([DISCLAIMER.md](DISCLAIMER.md)).

**From the command line,** the first run asks you to accept. It shows the terms
in short, lets you read them in full, and records your acceptance once you give
your name and type `I ACCEPT`. Until then, every command except `disclaimer` and
`accept` refuses to run (exit code `8`).

```bash
vcfa-import disclaimer                 # read the terms; says whether this account accepted
vcfa-import accept                     # accept them interactively
vcfa-import accept --name "Jane Smith" --i-accept   # a scheduled task or service account
vcfa-import accept --revoke            # withdraw this account's acceptance
```

The acceptance is kept per OS account, in `%APPDATA%\vcfa-import\acceptance.json`
(Windows) or `~/.config/vcfa-import/acceptance.json` (Linux, macOS). It records
the name, account, machine, time and the SHA-256 of the exact terms text.
`VCFA_ACCEPTANCE_FILE` points it elsewhere, for example for a shared service
account.

**In the web console,** each person accepts for themselves. The terms fill the
screen when someone opens the console, and nothing else works until that person
has:

1. read to the end of the terms;
2. ticked the three statements;
3. entered their name and typed `I ACCEPT`.

The server enforces this too: until then it answers every other API call with
`451`. Every acceptance is stored in the workspace with the console user, their
name, the time, their address and the terms version, and it appears in the event
log. **Help & guides** shows who accepted and has the full terms, the licence and
the third-party notices.

**When the terms change,** in a new release or by editing the file, everyone
must accept again: an acceptance is tied to the exact text. A build that doesn't
include its terms refuses to run at all.

**Licence.** vcfa-import is licensed under the [Apache License 2.0](LICENSE);
see [NOTICE](NOTICE). The Windows `.exe` also embeds the Python runtime and its
libraries, under their own licences, which are listed in
[THIRD-PARTY-NOTICES.md](THIRD-PARTY-NOTICES.md) with full texts in `licenses/`.
The `.pyz` contains only vcfa-import's own code.

---

## Quick start

Two ways in. **Discover from vCenter and pick** (start here if you don't already
have a VM list):

```bash
python vcfa-import.py init --dir ./campaign
cd campaign

export VCFA_VC_SERVER=vcenter.example.local
export VCFA_VC_USER=administrator@vsphere.local
python ../vcfa-import.py -c vcfa-import.toml discover        # prompts for the password
python ../vcfa-import.py -c vcfa-import.toml browse --folders   # the folder tree
python ../vcfa-import.py -c vcfa-import.toml select --folder Production/Web
python ../vcfa-import.py -c vcfa-import.toml stage --folder-map folder-map.csv --map portgroup-map.csv
```

**Or bring your own CSV**:

```bash
python ../vcfa-import.py -c vcfa-import.toml load -i inventory.csv
```

Either way, the import itself is the same:

```bash
python ../vcfa-import.py -c vcfa-import.toml preflight
python ../vcfa-import.py -c vcfa-import.toml precheck  --wave 1
python ../vcfa-import.py -c vcfa-import.toml run       --wave 1
python ../vcfa-import.py -c vcfa-import.toml status
```

Every command is safe to re-run: state lives in `run/state.db`, and re-running
`run` picks up wherever the last invocation stopped.

---

## Discovering and selecting VMs

`discover` pulls the whole VM inventory straight from the vCenter REST API into
a local cache — moref, name, power state, cluster, folder, guest OS, VM Tools
state, and every network adapter with its **device key** (which is exactly what
`ImportOperationBatch` needs). No PowerCLI required.

```bash
vcfa-import discover --vcenter vcenter.example.local --user administrator@vsphere.local
vcfa-import discover --insecure          # self-signed vCenter certificate
vcfa-import discover --powered-on --no-tools --concurrency 24   # large estate, in a hurry
```

That last line is the "thousands of VMs" combination: `--powered-on` caches only
powered-on VMs, `--no-tools` drops the per-VM VM Tools call (discovery makes one
REST call per VM for details and a second for Tools, so this roughly halves the
calls), and `--concurrency 24` raises the worker pool from the default 12 —
values above 32 are clamped.

`--no-tools` is the one with a cost. Without it `tools_status` stays empty, so
discovery cannot print its *"N VM(s) are not running VM Tools (likely precheck
failures)"* warning and `--tools-running` filters match nothing. VM Tools not
running is a common precheck failure, so you are trading an early, cheap warning
for speed — worth it on a first sweep of a large estate, less so on the batch you
are about to import.

Credentials come from `--vcenter/--user/--password`, then `VCFA_VC_SERVER` /
`VCFA_VC_USER` / `VCFA_VC_PASSWORD`, then an interactive prompt. **The password
is never written to disk**, and the session is deleted when the command ends.
Re-running `discover` refreshes the cache and keeps whatever you had selected.

Each pass also asks vCenter's own Workload Management for its Supervisor
namespace list, and then for each of those namespaces' NSX Subnet and
SubnetSet list (no Supervisor login needed for either part). When this
account cannot list namespaces on the Supervisor itself -- the usual tenant
case -- that vCenter namespace list fills in the suggestions in `namespaces`
and the mapping dropdowns in the web console's Map & Stage, and widens the
per-namespace fallback `subnets` uses when it cannot list Subnets
cluster-wide. For a namespace (or kind) the Supervisor still can't answer for
even then, vCenter's own subnet list fills that in too, so a namespace this
login can't list -- a VPC's, say -- can still have its subnets found, if
vCenter lists them. Against a full Supervisor listing, either list only
confirms a name already there, never adding one the Supervisor itself did
not name. Either way nothing is ever written into a map or a VM's target --
namespaces and subnets are suggested, never guessed. Pass `--no-namespaces`
or `--no-subnets` to skip either part on an older vCenter or one this account
cannot query that way.

### Re-discovery: renamed, moved and removed VMs

Every pass compares itself with the cache:

- **Renamed or moved to another folder.** A VM keeps its moref through both, so it is updated
  in place and the pass lists it (`web-01 -> web-01-old`, `Production/Web -> Legacy`). A queued
  VM not yet handed to the importer takes the new name, unless the queue carries a name of its
  own from an inventory file.
- **No longer in vCenter** (deleted, unregistered, or moved to another vCenter). Each VM the
  pass did not return is looked up by moref; **only a 404 counts as gone**. A timeout or a
  refusal keeps the VM and is reported as *could not be confirmed*. A gone VM leaves the cache
  (and the selection). If it was queued and is still with vCenter (pending, prechecked, failed
  or rolled back), it becomes **skipped**, with the reason in its history. A VM in flight or
  committed is never touched, only reported.
- **Changed since it passed precheck.** A queued VM that was renamed, moved, powered on or
  off, or whose Tools state changed since its facts were recorded is logged as an event. If it
  had **passed precheck**, the pass no longer vouches for it: it goes back to `pending` with
  the reason (*"precheck cleared: renamed ubuntu-22 -> ubuntu-template; power POWERED_ON ->
  POWERED_OFF since it passed"*) and must be prechecked again before it can import.

Not checked: VMs a `--powered-on` pass leaves out (a full pass checks them), and anything when
the pass reads a different vCenter than the one the cache came from (a moref is only unique
within one vCenter). If vCenter reports more than half of the cache gone (20 VMs or more),
nothing is removed: that is far more often an account that lost sight of part of the inventory
than an estate halved overnight. Check the account's permissions, or pass
`--allow-mass-removal` (console: *Options → Allow mass removal*) if they really are gone.

### Refreshing a large inventory without reading everything again

Discovery is six independent phases: VM details, the per-VM Tools/IP check,
folder/cluster placement, vCenter tags, the Supervisor namespace/subnet catalog,
and -- the most expensive one -- each VM's storage-policy compliance (two extra
REST calls per VM). Any phase can be skipped on its own:

```bash
vcfa-import discover --no-storage-compliance    # skip the 2-calls-per-VM storage-policy read
vcfa-import discover --no-placement             # keep each VM's last known folder/cluster
vcfa-import discover --no-tags --no-namespaces --no-subnets
```

For a routine re-sync between full discoveries -- a few VMs added or changed,
nothing that needs a fresh storage-policy or tag read -- `--profile refresh` (console:
the *Discovery profile* dropdown) bundles the two priciest, least time-sensitive
phases off at once:

```bash
vcfa-import discover --profile refresh    # same as --no-tags --no-storage-compliance
```

A skipped phase never erases what the last full discover knew: a VM keeps its last
known Tools status, placement, tags and storage-policy verdict instead of those
being blanked out, and a precheck a skipped phase has nothing new to say about stays
passed. A VM discovered for the first time *only* on a skipped-storage pass is the
one exception -- it has no storage-policy facts yet, so it is held back ("Storage
policy not read") until a full discover reads them. This is safe to rely on only
because of the live recheck `precheck`/`run` already does at the gate right before
import (`storage_compliance_enforce`) -- which needs vCenter credentials. See
**Saving a vCenter credential** below so that recheck can run unattended.

An explicit `--no-*` flag always skips its phase too, on top of whichever profile
is chosen; there is no flag to force a profile-skipped phase back on short of using
`--profile full` (the default).

### Saving a vCenter credential

By default a vCenter password is **never written to disk**: `--vcenter/--user/--password`,
then `VCFA_VC_SERVER`/`VCFA_VC_USER`/`VCFA_VC_PASSWORD`, then an interactive prompt,
every time. `auth save` is the one opt-in exception, through the operating system's
own secret store -- never a custom cipher, never a plain or obfuscated file:

```bash
vcfa-import auth save --vcenter vcenter.example.local --user administrator@vsphere.local
vcfa-import discover                 # no --vcenter/--user/--password needed now
vcfa-import auth forget              # remove it again
```

Windows stores it with DPAPI (`CryptProtectData`), decryptable only by the same
signed-in Windows account; Linux goes through the desktop/session keyring via
`secret-tool` (install `libsecret-tools` or your distribution's equivalent --
`secret-tool` also needs a running desktop/session keyring, so it still refuses
cleanly on a headless jump box with no D-Bus session). Anywhere neither exists,
`auth save` refuses outright -- there is no weaker fallback. A saved credential is
tried after flags and environment variables, before any prompt, so a scheduled or
unattended `discover`/`run` can use one without anything else changing.

**A saved credential never crosses between workspaces.** Once a workspace has
discovered before, only the vCenter and user it last used are ever tried for it --
never a different workspace's saved account, even if that one was saved more
recently (morefs are only unique within one vCenter, so using the wrong one could
judge the wrong VMs' storage policies). Only a brand-new workspace that has not
discovered anything yet falls back to whichever account was saved most recently on
the machine. A bare `discover` in a workspace with its own vCenter but no saved
credential of its own still asks for a password, rather than silently reaching into
another workspace's.

In the console, saving (and forgetting) a credential is an admin-only action on the
Discover page, next to "Keep these credentials in memory" (which stays session-only,
unchanged).

### Collect by folder

VM folders are the unit of collection. Discovery walks the folder tree, so
every VM carries its **full path** below the datacenter (`Production/Web/Tier1`),
not just its leaf folder name — two folders both called `Web` under different
parents are never confused.

```bash
vcfa-import browse --folders
```

```
  folder                                       direct  subtree selected
  -------------------------------------------- ------ -------- --------
  (datacenter root)                                 5      240
    Databases/                                     30       30
    Production/                                            120
      App/                                         40       40
      Web/                                         50       80       80
        Tier1/                                     30       30       30
```

A folder takes **everything beneath it**:

```bash
vcfa-import select --folder Production/Web            # Web + Tier1: 80 VMs
vcfa-import select --folder Production --folder DMZ   # repeatable
vcfa-import select --folder Production --no-subfolders   # that folder only
vcfa-import select --folder 'Legacy/*'                # globs; * crosses slashes
vcfa-import select --folder /                         # the whole datacenter
```

Paths are case-insensitive, accept either slash, and ignore leading/trailing
slashes. With more than one datacenter, `--datacenter` disambiguates.

### Look around

```bash
vcfa-import browse --facets                       # datacenters, clusters, folders, networks
vcfa-import browse --folder Production/Web --powered-on
vcfa-import browse --cluster 'PROD-*' --network VLAN197-Prod --limit 200
vcfa-import browse --folder DMZ --json            # for scripting
vcfa-import browse --selected --csv chosen.csv
```

### Pick them by hand

```bash
vcfa-import pick --out picker.html
```

Opens as a normal local web page: search, pick a folder from the tree (its
subtree is included), filter by cluster / network / power state, sort any
column, tick the VMs you want, bulk-assign a namespace and wave, then
**Download selection.csv**. Feed that straight back in:

```bash
vcfa-import select --from-file selection.csv
```

Namespaces and waves typed in the picker are carried through. The file can also
just be a plain list of morefs or VM names, one per line.

### Narrow further, non-interactively

```bash
vcfa-import select --folder Production/Web --powered-on --with-nics \
                   --namespace redbull-ns1-r95mc --wave 1
vcfa-import select --folder Legacy --exclude-name 'test-*'
```

Filters are ANDed. `--folder` takes paths (subtree by default); `--name`,
`--cluster`, `--datacenter`, `--network`, `--guest-os` and `--exclude-name`
take globs; all are repeatable; `--regex` matches VM names. `select` with no
filters refuses to act — pass `--all` if you really mean every VM.

### Unselecting: the selection is cumulative

**`select` only ever adds.** Each run marks its matches as selected and leaves
every other VM untouched, so running `select` again with a narrower filter does
not narrow the selection — it just selects a few more VMs you had already
selected. After `select --all`, a following `select --folder Production/Web` is
effectively a no-op, and the whole estate is still queued.

This surprises people most often in this shape:

```bash
vcfa-import select --all                          # 2,400 VMs selected
vcfa-import select --folder Production/Web        # still 2,400 -- not 80
```

Two ways back:

```bash
vcfa-import select --none                         # clear the selection entirely
vcfa-import select --deselect --folder Lab/Scratch   # subtract just these
vcfa-import select --deselect --powered-off          # any filter works in reverse
```

`--none` resets every row in one step and ignores all other filters. `--deselect`
takes exactly the same filters as a normal `select` and removes the matches
instead of adding them.

To make the selection *exactly* some set — the usual intent — clear first, then
select:

```bash
vcfa-import select --none
vcfa-import select --folder Production/Web
```

That two-step also applies to the picker: `select --from-file selection.csv`
adds the VMs listed in the file but does **not** deselect the ones absent from
it, so re-exporting a narrowed list from `pick` will not shrink an existing
selection on its own.

Check what you actually have at any point with `browse --selected`, or the
`selected` column of `folders`.

### Stage the selection for import

```bash
vcfa-import stage --folder-map folder-map.csv --map portgroup-map.csv
vcfa-import stage --folder-map folder-map.csv --map portgroup-map.csv --out inventory.csv
```

`stage` turns selected VMs into import inventory. Two maps do two jobs:

**`folder-map.csv`** — which namespace and wave a folder's VMs go to. A folder
covers its subtree; the **most specific folder wins**, so a rule for
`Production/Web` overrides one for `Production` for the VMs under Web. An
optional `group` column keeps those VMs in their own batches.

```csv
folder,namespace,wave,group
Production,redbull-ns1-r95mc,2,
Production/Web,redbull-ns1-r95mc,1,web
Databases,redbull-ns2-k22ab,1,
Legacy/*,redbull-ns3-legacy,3,
```

**`portgroup-map.csv`** — which subnet each network adapter lands on. It can
also carry a namespace and wave, used only for VMs no folder rule covers (when
both name a namespace for the same VM, the folder map wins and `stage` reports
the conflict, so leave the column blank unless you mean it), plus
per-portgroup overrides for the NIC device key and the subnet kind/API group.
All columns after `namespace` are optional:

```csv
portgroup,namespace,subnet,wave,device_key,subnet_kind,subnet_api_group
VLAN197-Prod,,subnet-vlan197,1,,,
VLAN2*,,subnet-vlan2xx,2,,,
```

`init` writes both map files with the header row only: every column present, no rows.

Namespace precedence: picker / `select --namespace` → folder map → portgroup
map → `--default-namespace`. Wave follows the same order, unless staging puts new
VMs in the next wave (below). **A VM with no namespace is reported, never
guessed** — `stage` lists it with its folder and leaves it out; folders with no
rule are listed too.

### Where the maps live

The maps are the CSV files themselves; nothing about them is kept in `state.db`. The console's
**Map & Stage** edits them in place: it loads `folder-map.csv`, `portgroup-map.csv` and
`tag-map.csv` from the config file's folder (or the paths given to `serve --folder-map`, `--map`
and `--tag-map`), and *Save maps* and *Stage* write them back. `stage --folder-map …` reads the
same files, so the CLI and the console always agree, and a campaign reset leaves them alone.

**Stale entries.** An entry outlives the vCenter object it names. Rename or move a folder, or
remove a tag, and its entry matches no VM any more: it places nothing, but still reads like a
mapping. Map & Stage flags such entries -- judged against every discovered VM, not only the
selection, as of the last discovery -- and offers to remove them; `stage` lists them. Map the
folder under its new name with *+ Map*. A folder that holds no VMs is flagged too: there is
nothing for its entry to place.

### Waves for newly staged VMs

A campaign usually moves one wave at a time: stage some VMs, import them, stage the next
batch. So staging decides where VMs **new to the queue** go:

| choice | `stage --wave` | console (*Map & Stage → Wave for new VMs*) | new VMs go to |
|---|---|---|---|
| next wave | `next` | *Next wave (N)* | one past the highest wave in the queue |
| the maps | `maps` | *As the maps say* | the wave the tag, folder or portgroup map gives them (1 if none does): how staging always worked |
| a wave | `3` | *Wave…* | that wave |

Without a choice, the first staging of a campaign (an empty queue) follows the maps, so
they can lay out the opening waves, and every staging after that goes to the **next wave**.
A wave in the maps (`migration-wave3,ns,2`) therefore no longer pins every later staging to
wave 2: the preview and the CLI say when a map's wave was set aside, and `--wave maps` follows
it.

In the console, every folder and tag row and the bar next to the *Stage* button say where the
new VMs land (*3 new VMs ready to stage → Wave 6*). The maps' own *Wave* column is only shown while
*As the maps say* is chosen; its values stay in the map files either way.

**Changing the wave of VMs already queued.** You don't have to use the Waves page: change the
wave on *Map & Stage* and stage again. With *Also move VMs already queued* ticked (the default;
`--keep-queued-waves` on the CLI turns it off):

- *Wave…* (`--wave N`) moves every **selected** VM already in the queue to wave N.
- *As the maps say* (`--wave maps`) moves each queued VM to the wave its tag, folder or portgroup
  map entry names. This beats a wave set by an earlier drag on the Waves page. A VM whose entry
  names no wave gets the wave staging gives it otherwise.
- *Next wave* never moves a queued VM, so staging again can't merge the whole campaign into one
  new wave.
- The preview shows each move in the *Wave* column (`3 → 5`) before you stage.
- A move is the same as a drag on the Waves page: an event is logged, a precheck pass is kept
  (a wave is not a state), and with `app_together` the whole application moves.
- A VM already in a batch never moves.

Unticked, VMs already in the queue keep their wave (*As the maps say* still re-applies the maps
to pending VMs, as before). Staging again always refreshes their namespace and subnets.

Whatever the choice:

- **A wave set on a new VM in Select** (the picker, the selection bar, `select --wave`) wins.
- **With `app_together`,** a new VM whose application is already queued joins that application's wave.

```bash
vcfa-import stage --folder-map folder-map.csv --map portgroup-map.csv              # next wave after the first staging
vcfa-import stage --folder-map folder-map.csv --map portgroup-map.csv --wave maps  # follow the maps' wave column
vcfa-import stage --folder-map folder-map.csv --map portgroup-map.csv --wave 4
```

### Naming waves

Waves are numbered by running order. Once a campaign is under way, the number alone does not say
much; what people track is *whose* VMs a wave moves. Clients usually keep one top-level vCenter
folder per tenant, so a wave can carry a **name** (up to 60 characters, e.g. the tenant) and free
**notes** (contacts, the change ticket, what to watch for):

```bash
vcfa-import waves                                          # wave, name, VMs, top-level folders, notes
vcfa-import waves set 2 --name "Acme Corp" --notes "CAB-1234; owner: j.smith"
vcfa-import waves set 2 --notes ""                         # "" clears a field
```

In the console, the pencil on each wave on the Waves page does the same. A wave whose VMs all come
from one top-level folder offers it: *All from Acme · Use as wave name*.

The name then appears wherever the wave does: next to the wave number on the Overview, Execute,
the Import queue filter, Change control and the Migration Stream lanes, in `status`, in the HTML
report (including the *Moved into VCFA* table), and as a `wave_name` column in `tracker.csv`. It
belongs to the wave's VMs, not to its number: when two waves swap places, their names and notes
move with them. Naming a wave is recorded as an event, with who did it.

### Run by folder

Folders are the unit of execution as well as collection. Every command that
acts on the import queue takes `--folder PATH` (subtree included, `--no-subfolders`
to exclude), so a migration can be driven one folder at a time regardless of
how waves were assigned:

```bash
vcfa-import precheck --folder Production/Web
vcfa-import run      --folder Production/Web --rollback-failed
vcfa-import status   --folder Production/Web        # progress for that subtree, by folder
vcfa-import rollback --folder Production/Web/Tier1
vcfa-import retry    --folder Production/Web/Tier1
vcfa-import vms      --folder Legacy --state failed
```

Batches are built **per folder** — a batch never mixes VMs from two folders —
so batch names carry the folder (`imp-w1-production-web-tier1-001-…`) and
`rollback --folder` maps cleanly onto whole batches. `rollbackAction` is
batch-scoped, so if a batch *does* span the scope (possible only with an
explicit `group` in the folder map, or a CSV-loaded inventory), `rollback`
names the VMs outside the scope that would be reverted too, before asking for
confirmation.

---

## The inventory CSV

One row per VM. Column names are matched loosely (case, spaces and underscores
are ignored, and common aliases are accepted).

| column | required | meaning |
|---|---|---|
| `moref` | **yes** | vCenter managed object reference, e.g. `vm-1483405`. Aliases: `moid`, `vm_id`, `virtualMachineID` |
| `namespace` | **yes** | target Supervisor namespace |
| `vm_name` | no | display name, used in reports and to build operation names |
| `subnet` | no | target subnet name for the VM's NIC |
| `device_key` | no | NIC device key (default `4000`) |
| `subnet_kind` | no | default `Subnet` |
| `subnet_api_group` | no | default `crd.nsx.vmware.com` |
| `mode` | no | default `preserve` |
| `wave` | no | integer; waves run in order (default `1`) |
| `group` | no | forces VMs into separate batches |
| `skip` | no | `yes`/`true` excludes the row |
| `notes` | no | free text, carried into reports |

Multi-NIC VMs, either way:

```csv
vm_name,moref,namespace,nic1_subnet,nic1_device_key,nic2_subnet,nic2_device_key
app-01,vm-1483405,ns-prod,front-subnet,4000,back-subnet,4001
```

```csv
vm_name,moref,namespace,nics
app-01,vm-1483405,ns-prod,"[{""deviceKey"":4000,""subnet"":""front""},{""deviceKey"":4001,""subnet"":""back""}]"
```

### Getting the inventory out of vCenter with PowerCLI

`discover` is usually the easier path (see above), but if REST access to vCenter
is blocked from where you run this, or you would rather work from a spreadsheet,
`tools/Export-VcenterInventory.ps1` (PowerCLI, read-only) exports every VM with
its moref and per-NIC portgroups, and translates portgroups into namespaces and
subnets via a mapping file:

```powershell
Connect-VIServer vcenter.example.local
.\tools\Export-VcenterInventory.ps1 -MappingCsv .\portgroup-map.csv -OutFile .\inventory.csv
```

`portgroup-map.csv`:

```csv
portgroup,namespace,subnet,wave
VLAN197-Prod,redbull-ns1-r95mc,subnet-vlan197,1
VLAN200-DB,redbull-ns2-k22ab,subnet-vlan200,2
```

It flags VMs with unmapped portgroups, no target namespace, or VM Tools not
running (a common precheck failure) rather than dropping them silently.

---

## What gets generated

A batch of VMs sharing a wave, namespace, mode and subnet set becomes one
`ImportOperationBatch`:

```yaml
apiVersion: mobility-operator.vmware.com/v1alpha3
kind: ImportOperationBatch
metadata:
  name: imp-w1-subnet-vlan197-001-8821b
  namespace: redbull-ns1-r95mc
  labels:
    vcfa-import/run: 20260910-191649
    vcfa-import/wave: "1"
    vcfa-import/stage: import
spec:
  defaultSpec:
    mode: preserve
    controlAction:
      commitAction: Auto
  operations:
    - name: app-web-01-1483405
      spec:
        virtualMachineID: vm-1483405
        networkInterfaces:
          - deviceKey: 4000
            subnetInfo:
              apiGroup: crd.nsx.vmware.com
              kind: Subnet
              name: subnet-vlan197
```

Manifests are written to `run/manifests/` before they are applied, so every
change is auditable and you can `kubectl apply -f` any of them by hand.

The `vcfa-import/run` label is how the tool finds its own batches when polling —
it never touches batches it did not create.

---

## Moving VMs from another vCenter

> **Not yet run against a real vCenter.** Everything below was built and tested against simulated
> vCenters. Try it on a throwaway VM first; CLAUDE.md lists what still has to be confirmed in a lab.

In the console the legacy vCenter is simply a second source, worked through the same stages:

| Stage | Legacy vCenter |
|---|---|
| **Discover** | *Legacy vCenter* section: connect it, pin the VCF vCenter's certificate, read its VMs |
| **Select VMs** | switch to *Legacy vCenter* and tick VMs (or whole folders) to move |
| **Map & Stage** | *Legacy folders → landing spot* (cluster, pool, host, VCF folder, datastore, policy) and *Legacy portgroups → VCF portgroups*; Stage gives each VM its landing spot, namespace (folder map on the landing folder) and wave |
| **Waves** | each wave shows the VMs it still has to move; *Change wave* moves them |
| **Execute** | *Move from the legacy vCenter*, per wave, before precheck: check, dry run, move. Moved VMs that pass their checks join the import queue in their wave, pending precheck |
| **Validate** | the checks after the move, and post-import verification |

Every read and move runs as a job in the Activity pane; passwords typed on Discover stay in the console's
memory only. The CLI does the same through the same engine, on the same workspace (`stage` stages the
selected legacy VMs too):

```bash
export VCFA_VC_SERVER=vcf-vc.example.local VCFA_VC_USER=administrator@vsphere.local     # the VCF vCenter
export VCFA_XVC_SOURCE=old-vc.example.local VCFA_XVC_SOURCE_USER=administrator@legacy.local
# passwords: VCFA_VC_PASSWORD / VCFA_XVC_SOURCE_PASSWORD, `auth save`, or the prompt

vcfa-import -c cfg.toml migrate connect                       # prints the VCF vCenter's thumbprint
vcfa-import -c cfg.toml migrate connect --accept-thumbprint AB:CD:...   # after you compared it
vcfa-import -c cfg.toml migrate targets                       # clusters, pools, folders, datastores, portgroups, policies
vcfa-import -c cfg.toml migrate inventory                     # read the legacy VMs
vcfa-import -c cfg.toml migrate select --folder Legacy-Apps    # which of them move
# xvc-landing-map.csv next to the config: source_folder,namespace,cluster,pool,host,vm_folder,datastore,policy,mode
vcfa-import -c cfg.toml stage --folder-map folder-map.csv      # landing spot, namespace and wave (and the VCF VMs)
vcfa-import -c cfg.toml migrate check --wave 1                 # every precheck, incl. vCenter's own; moves nothing
vcfa-import -c cfg.toml migrate run --wave 1 --yes             # move, verify, and put them in the import queue
vcfa-import -c cfg.toml migrate status                         # new VCF morefs, and how far each got in the import
vcfa-import -c cfg.toml precheck -y --wave 1                   # then the ordinary pipeline
```

**Where a VM lands** comes from the landing map, per legacy folder (most specific folder wins, `/` covers
everything). It starts with the **destination namespace** -- the VCF Automation namespace the VM will be
imported into, chosen before the move because the storage policy it lands on must be one that namespace
offers -- then cluster, resource pool (default `Resources`), optional host (needed when the cluster's DRS
is off), VCF VM folder, one datastore and one storage policy for the VM home and every disk. A VM with no
destination namespace is never moved. Names are
checked against what `migrate targets` read; an unknown or ambiguous name is refused. `migrate place`
overrides it for single VMs.

**Move or clone**, per landing spot (the landing map's `mode` column, or `migrate place --mode`). **Clone is the
default**: an empty `mode` means clone, and so does a new landing spot in the console.
*Move* takes the VM itself across -- live if it is running -- and nothing is left behind. *Clone* keeps the
original as a fallback: its guest is shut down cleanly (VM Tools; the tool never forces a power-off and holds
the VM when Tools is not running), it is copied to the VCF vCenter with the same MAC addresses, the copy is
powered on if the original was running, and the original stays powered off on the legacy vCenter with a note
saying where its clone went. Downtime lasts the whole copy, and the disks take space twice until you retire
the original; Validate lists the originals kept.

**Across distributed-switch versions.** A live vMotion of a running VM between VDS versions (VDS 8.0 to
9.0 in the lab) is where moves failed, so a powered-on VM set to *Move* whose legacy switch version differs
from its VCF switch's is flagged at Stage and when moves are checked (`mig_vds_live`, a warning: Clone it, or
power it off first). A VCF switch older than the legacy one holds the VM (`mig_vds_downgrade`): vMotion only
goes to the same or a newer VDS. A clone or a powered-off move hands no running port over and is not flagged. If a copy fails, the original is powered back on and any
partial clone is named for you to remove.

**Networks** move through `xvc-portgroup-map.csv` next to the config (`source_portgroup,target_portgroup
[,target_switch]`, globs allowed). Every adapter must map to a VCF distributed portgroup. The target
portgroup should also be in the network map (`portgroup-map.csv`), or staging will not know its subnet.

**Storage is checked before and after.** Before: the policy must be one the destination folder's
namespace offers (from the folder map -- no namespace means no move), the datastore must be mounted on
the destination hosts, have room for the disks plus `xvc_ds_headroom_pct`, and be compatible with the
policy. After: the landed VM's datastores, adapters, identity, power state, policies and live compliance
are read back. A VM that fails these is `mig_post_failed`; one whose compliance has not settled yet stays
`mig_landed` until `migrate verify`.

**What holds a VM back** (it never moves while held): no placement, unmapped portgroups, encryption or a
vTPM, Fault Tolerance, passthrough or host USB devices, connected CD/floppy media, RDMs, shared disks,
templates, VMs managed by another solution, a name already in the destination folder, the VM already on
the VCF vCenter, a task running on it, or vCenter's own relocate check failing (CPU/EVC, vMotion network,
permissions). Snapshots, powered-off VMs (a cold move) and VM Tools not running are warnings.

**When something goes wrong.** A move that fails leaves the VM on the legacy vCenter (`mig_failed`);
`migrate retry --id N` queues it again. The tool never trusts a task's error alone: it looks for the VM on
both vCenters. A VM it cannot place with certainty stays `mig_migrating` until `migrate reconcile`, which
also settles moves after a crash or a closed terminal. Ctrl-C once stops new moves and follows the running
ones to the end; a move is never cancelled automatically.

**How many at once.** `xvc_parallel` moves or clones run together (1-8, default 4), never more than
`xvc_max_per_source_host` reading from one legacy ESXi host or `xvc_max_per_datastore` writing to one VCF
datastore (default 2 each); a VM whose host or datastore is busy waits for the next free slot. All three are
on the console's Settings page (*Legacy vCenter*). Every move records its copy time, GB/min and -- for a clone
of a running VM -- its downtime; Execute shows the medians and estimates the wave still to move from them.
Copies that share a link slow each other: start low and raise it while the per-copy rate holds.

Settings (`[xvc]` in the config): `xvc_parallel`, `xvc_max_per_source_host`, `xvc_max_per_datastore`, `xvc_poll_interval_seconds`,
`xvc_task_timeout_minutes` (reported only), `xvc_ds_headroom_pct`, `xvc_compliance_retries`,
`xvc_compliance_retry_seconds`.

## Commands

| command | what it does |
|---|---|
| `disclaimer` | show the terms of use and whether this account has accepted them (runs before accepting) |
| `accept` | accept the terms of use; `--name ... --i-accept` for unattended accounts, `--revoke` to withdraw |
| `init` | write a starter config and inventory template |
| `discover` | pull the full VM inventory from vCenter into the local cache |
| `catalog` | re-read vCenter's namespaces, their NSX subnets and each namespace's storage policies (no VMs); the logs name what vCenter lists, which queue targets it does not, and what each namespace offers |
| `browse` | the folder tree (`--folders`), facets, or a filtered list (`--json`, `--csv`) |
| `pick` | write a clickable HTML picker of the discovered VMs |
| `select` | choose VMs to import, by folder (`--folder`, subtree included) or other filters |
| `stage` | turn the selection into the import queue, via folder and portgroup maps |
| `validate` | check an inventory CSV; touches nothing |
| `load` | merge an inventory CSV into the run state |
| `preflight` | verify CRDs, namespaces, subnets and RBAC |
| `plan` | compute batches and render manifests; `--server-dry-run` validates them against the API server |
| `precheck` | apply `precheckOnly: true` batches |
| `run` | apply the real import batches; `--folder` scopes, `--rollback-failed` reverts failures afterwards |
| `status` | progress by wave and namespace, or `--folder` for one subtree; `--refresh` re-polls first |
| `watch` | redraw `status` on an interval until nothing is in flight |
| `commit` | release VMs held by `commitAction: Wait`; scopes by `--wave` or `--vm` (**no `--folder`**), or commits everything waiting |
| `retry` | return failed VMs to the queue |
| `reset` | archive the campaign and start afresh; `--keep-discovery` keeps the vCenter inventory |
| `rollback` | hand failed imports back to vCenter: set `rollbackAction`, wait for the revert, optionally delete |
| `release-rollback` | the Supervisor-side way out of a rollback step that failed (`rollback_failed`): deletes the stuck VM's `VirtualMachine` object and its batch; never touches vCenter |
| `cleanup` | delete batch objects the cluster no longer needs: every batch of a finished wave, confirmed rollbacks and finished prechecks; `--wave N` scopes it |
| `abandon` | discard a batch without rollback (precheck-only, or nothing in flight); VMs return to `pending` |
| `vms` | list VMs and their states (`--json` for scripting) |
| `skip` | exclude or re-include VMs |
| `events` | the run's event log |
| `report` | standalone HTML and/or CSV report |
| `namespaces` | the namespaces you can map to: from the Supervisor, your kubeconfig's contexts when this login may not list them, and vCenter's own Workload Management list from the last discovery |
| `portgroups` | every vCenter portgroup from the last discovery, with how many (selected) VMs use it |
| `subnets` | the Subnets and SubnetSets on the Supervisor, with their namespace and display name; filled in from vCenter's own list for a namespace the Supervisor can't answer for |
| `readiness` | grade discovered VMs from their vCenter facts before precheck (advisory); exit 4 when some are likely to fail |
| `verify` | check committed VMs: powered on, Tools running, IP kept, ping, TCP ports |
| `schedule` | change windows: `add --start --end`, `list`, `cancel ID`, `tick` (run from Task Scheduler or cron) |
| `waves` | list the waves with their names, notes and top-level folders; `set WAVE --name ... --notes ...` describes one |
| `settings` | show, `set key=value ...` or `reset key ...` the workspace settings the console edits |
| `users` | personal console links: `add NAME --role viewer\|operator\|admin`, `list`, `disable`, `enable` |
| `approvals` | the two-person rule: `list`, `request --stage`, `approve ID`, `reject ID` |
| `serve` | the web console: every step above from a browser (see [The web console](#the-web-console)) |

### Preflight vs precheck

`preflight` is the **tool** checking the **environment**: read-only `kubectl`
calls from the jump box that confirm the context is a Supervisor with the
Mobility Operator CRDs, the operator pod is healthy, every target namespace in
the queue exists, you may create batches in it, and every subnet the queue
names resolves (in the namespace, or VPC-scoped in the VPC's namespace).
Nothing is created; a failure exits 2. Run it before anything is applied and
again after any change to the config or the maps.

`precheck` is the **operator** checking the **VMs**: a real
`ImportOperationBatch` with `precheckOnly: true`. The operator connects to
vCenter, locates each VM and runs its compatibility checks, then stops with
`ReadyForImport: True` instead of migrating. Each VM lands in
`precheck_passed` or `precheck_failed` with the operator's message. It moves
nothing, and `run` refuses a VM that has not passed one (`require_precheck = true`).

It does cost storage quota while it exists: each child `ImportOperation`, precheck
ones included, holds a `StoragePolicyReservation` the size of its VM's disks. So
once a precheck's verdict is recorded on every VM, the tool **deletes the precheck
batch** and its reservations go with it. The verdict stays on the VM rows, the
ledger and the Batches page (state `deleted`, with the verdict in its message).
A workspace from before this change may still have finished precheck batches on
the cluster; `cleanup` lists and deletes them.

Preflight finds the mistakes that would fail every batch the same way;
precheck finds the per-VM problems only the operator can see. Note that
precheck does **not** validate the subnet reference — an import with a wrong
subnet name is only caught by the real import, which is why
`commit_action = "Wait"` matters.

### VM lifecycle

```
pending ──precheck──> precheck_passed ──run──> importing ──> committed
   │                        │                      │
   └──> precheck_failed     └──> (retry)           ├──> awaiting_commit ──commit──> committed
                                                   │         │
                                                   └──> failed ──rollback──> rolled_back ──retry──> pending
```

---

## The commit gate

With `commit_action = "Wait"` (the default in the sample config), `run` stops
one step short of finishing. The operator imports each VM, hands ownership to
the Supervisor, and then holds: the VM is running under VCFA but the import is
not final. Those VMs sit in `awaiting_commit` until you release them.

This is the safety gate. Up to this point the import is reversible; after the
commit it is not.

**1. See what is waiting.**

```bash
vcfa-import status                      # "awaiting commit  2"
vcfa-import vms --state awaiting_commit # the VMs, with wave, namespace and batch
```

**2. Release them.**

```bash
vcfa-import commit                                   # everything awaiting commit
vcfa-import commit --wave 1                          # just this wave
vcfa-import commit --vm vm-3082 --vm vm-3083         # named VMs, repeatable
```

`commit` lists what it is about to release, warns that it is irreversible, and
prompts for confirmation (`-y` skips the prompt for scripted runs). It reads
each batch first -- a VM the operator already committed is recorded, not
released again -- then patches the gate and follows the operator until every
VM is committed (up to 15 minutes; Stop in the console ends the wait, not the
commit). Anything not confirmed by then is reported, and `status --refresh`
records it later.

> **The gate lives on the batch, not the VM.** `commit` patches
> `commitAction: Auto` onto each batch holding a selected VM, and the operator
> then releases *every* operation still waiting in that batch. So
> `commit --vm vm-3082` commits vm-3082's whole batch, not just vm-3082.
>
> Be aware that the confirmation prompt currently lists only the VMs your filter
> matched, so it **under-reports** what a narrowed `--vm` or `--wave` will
> actually commit. Check the `batch` column in `vms --state awaiting_commit` and
> assume every waiting VM sharing a batch goes with it. To commit a genuine
> subset, the VMs have to be in separate batches (`batch_size`, or a `group`
> column in the inventory).

> **`commit` does not take `--folder`.** `precheck`, `run`, `status` and
> `rollback` all scope by folder; `commit` scopes only by `--wave` or `--vm`. If
> you have been working through a campaign with `--folder`, drop the flag here or
> switch to `--wave`.
>
> Watch the wave number too: a folder called `migration-wave3` says nothing about
> which wave its VMs are in. Check with `vms --state awaiting_commit` rather than
> assuming — `commit --wave 3` on wave-1 VMs reports *"no VMs are awaiting
> commit"* and does nothing, which looks like a failure but is just an empty
> filter.

**3. Confirm it landed.**

```bash
vcfa-import status --refresh
```

The VMs move `awaiting_commit → committed` once the operator reports
`Complete: True`.

### Or hand them back instead

A VM at the gate has not been committed, so it can still be returned to vCenter:

```bash
vcfa-import rollback --batch imp-w1-migration-wave3-001-5271a
```

That is the last moment this is possible. See below.

---

## When an import fails: rollback

A failed import can leave a VM half-owned by the Supervisor (WCP). The
Mobility Operator's recovery is to edit the `ImportOperationBatch`, add
`rollbackAction: Immediate` under `controlAction`, save, and wait — the
operator hands ownership back to vCenter, after which the batch object can be
safely deleted. `rollback` does exactly that sequence, and records every step:

```bash
vcfa-import rollback --failed                # every batch with failed or uncommitted VMs
vcfa-import rollback --batch imp-w1-vlan197-003-8a1c2
vcfa-import rollback --vm vm-1483405         # whichever batch this VM is in
vcfa-import rollback --failed --delete       # ...and delete each batch once confirmed
vcfa-import rollback --failed --no-wait      # set the action and come back later
```

What happens, in order:

1. **Patch.** `controlAction.rollbackAction: Immediate` is merged onto each
   batch (equivalent to `kubectl edit`). The affected VMs move to
   `rolling_back` and the request is written to the ledger.
2. **Wait.** The batch is polled until the operator reports the VMs reverted
   (`RolledBack` / `RollbackComplete` phases), up to `rollback_timeout_minutes`
   (default 30). A VM whose revert **step itself fails** (e.g. vCenter refuses
   the CNS disk unregister — see *A rollback step fails* below) moves to
   `rollback_failed`, not `failed`: it stays watched (`refresh`/`watch` keep
   polling it, with no timeout) rather than being given up on, because the
   operator can keep retrying for days on its own. `rollback --wait` itself
   does not sit out the full timeout for it, though: it reports the failure as
   soon as the first poll sees it.
3. **Confirm.** Reverted VMs move to `rolled_back`, with `rolled_back_at`
   stamped. They are retryable: `retry` returns them to the queue.
4. **Delete** — only with `--delete`, and **only after step 3 confirms**.
   Deleting a batch whose rollback has not completed, or that has any VM at
   `rollback_failed`, is refused. Batches you rolled back without `--delete`
   stay on the cluster for inspection; remove them later with `cleanup`, which
   likewise deletes only confirmed rollbacks (and finished precheck batches,
   see *Preflight vs precheck*).

```
importing ──> failed ──rollback──> rolling_back ──> rolled_back ──retry──> pending
                                        │
                                        └──> rollback_failed ──release-rollback──> skipped
```

Two things it will not do:

- **Touch a committed VM.** A committed import is irreversible; `rollback`
  reports those and leaves them alone. A batch where 8 committed and 2 failed
  rolls back the 2.
- **Guess.** If a batch vanished from the cluster mid-rollback, the VMs are
  left as they were and you are told to verify ownership in vCenter.

A batch held by `commitAction: Wait` can be rolled back instead of committed —
that is the point of the gate.

### A rollback step fails: `release-rollback`

The operator's revert is itself a sequence of steps (unregister the CNS
volume, relocate, restore properties), and the first of those can fail
outright — observed once in the lab: vCenter refused to unregister a VM's
disk ("the operation is not supported on the object") and the operator
retried every ~4.5 minutes for three days without ever resolving it, while
the VM sat at `rollback_failed`. There is no way to make vCenter accept the
unregister from here; getting the VM back needs the same thing a human would
do by hand, so `release-rollback` automates the part of that which is safe
to automate:

```bash
vcfa-import release-rollback --batch imp-w1-vlan197-003-8a1c2   # preview only
vcfa-import release-rollback --batch imp-w1-vlan197-003-8a1c2 -y
vcfa-import release-rollback --vm vm-1483405                    # whichever batch it's in
```

Without `-y` it only previews. Confirmed, it deletes the Supervisor
`VirtualMachine` object for each `rollback_failed` VM in the batch (**this
detaches its disk — copy the VMDK first if the VM matters, there is no undo
here**), then the batch itself, then cleans up an empty `VirtualMachine` the
still-running child may have recreated in between. The VM ends at `skipped`
(not `failed`): its disk is gone, so nothing here offers to retry it. It
never touches vCenter directly — no CNS volume delete, no VMDK delete — and
never patches the `CnsUnregisterVolume` finalizer a namespace user is refused
anyway; those are printed back as a short checklist for you to clear by hand
once you are sure. It refuses a batch where another VM is still plainly
`rolling_back` (that one may yet succeed on its own) or where a VM's target
`VirtualMachine` name was never recorded (never guess it) — and `--vm` only
ever chooses *which batch*; every `rollback_failed` VM in it is released
together, never just the one named, so none is left behind unwatched.

**`--target NAME`** supplies the Supervisor `VirtualMachine` name by hand when
it was never recorded on the VM's own row. This is likely needed on *every*
release in the lab, not an edge case: the target-name field itself has never
been confirmed as populated by the operator (see the VM drawer's "Resource"
row — if it reads "not reported yet" even for a committed VM, expect to need
`--target` here too). It only applies when exactly one VM in the batch is
stuck, and it is trusted only after two more checks beyond the usual
existence one: the name must not already be on record as some *other* VM's
target (a typo must never land on a real, unrelated VM), and the object
itself must carry the annotation
`vmoperator.vmware.com.protected/skip-delete-platform-resource: "import in
progress"` — observed once, on the incident's own unfinished import, not
confirmed as a general rule. A VM legitimately missing it is refused, and you
are pointed back to the Automation console to finish by hand -- fails safe,
at the cost of `--target` not working everywhere it might need to.

When no `target_resource` is on record, the refusal lists *candidates*
instead of leaving you to go find the name by hand: every `VirtualMachine`
in that namespace carrying the annotation above, not already on record as
some other VM's own target (a read-only `kubectl get` — nothing is touched).
This is a hint, not a pick: even when exactly one candidate turns up,
`release-rollback` never uses it on its own — the same annotation can sit on
a healthy, unrelated import in the same namespace, and the stuck VM's own
object may itself be gone or missing the annotation (observed: the
still-running child recreates it empty). Confirm it's the right one yourself
(check it against the Automation console, or the VM drawer's "Resource" row
if that VM still has one), then pass it as `--target NAME` as usual.

**Unverified:** deleting the `VirtualMachine` object with `kubectl`, in place
of the Automation console's own delete-without-persistent-volumes action, has
not been tried against a real Supervisor. If a namespace user's RBAC refuses
the delete, it stops cleanly and tells you to use the console instead.

**Notification:** nothing polls the Supervisor on its own in the background.
A `rollback_failed` notification only fires when `run`, `rollback --wait`,
`watch`, `status --refresh` or a console job next reads the batch's status —
if you ran `rollback --no-wait` and walked away with nothing else watching,
you won't hear about it until one of those runs again. Leave `watch` running
after a rollback (or schedule `status --refresh`) if you want to be told
without asking.

**Governance note:** `release-rollback` is requested and approved under the
same two-person-rule stage as `rollback` (`require_approval = ["rollback"]`
covers both). An approval granted for one is technically usable to run the
other from the CLI's `--approval`; the web console does not have this gap
(it dispatches the exact action that was requested). Treat an approval as
scoped to its own request, not interchangeable, until this is tightened.

### Why rollback is never in the manifest

The operator reads `controlAction.rollbackAction` as an **instruction** —
"revert now" — not as a policy of "revert on failure". A batch created with the
field already present reverts every VM in it instead of importing them. So the
tool never writes it at creation time, there is no config option for it, and a
config that still contains `rollback_action` is refused with an explanation.
Rollback is only ever patched onto a batch that has already run — which is
exactly the manual `kubectl edit` procedure, automated.

### Rolling back as part of the run

For a long campaign, three commands per wave is tedious. `--rollback-failed`
does the patch-and-wait for whatever failed, in the same invocation, after the
wave settles:

```bash
vcfa-import run --wave 3 --rollback-failed
vcfa-import retry && vcfa-import precheck --wave 3 && vcfa-import run --wave 3
vcfa-import cleanup                      # delete the rolled-back batch objects
```

It never deletes anything — batches stay for inspection until `cleanup` — and
it fires even when the circuit breaker halts the run, so a wave that went badly
does not leave VMs half-owned overnight.

---

## Cleaning up finished waves

Every precheck and every import leaves an `ImportOperationBatch` (and an `ImportOperation`
per VM) in the namespace. Over a campaign that is hundreds of objects. What the tool cleans up:

| batch | when | how |
|---|---|---|
| precheck | as soon as every VM's verdict is recorded | automatically (each child holds a storage reservation until then) |
| import, rolled back | once the operator confirms the rollback | `rollback --delete`, `cleanup`, Triage |
| **every batch of a finished wave** | once **every VM in the wave is committed or skipped** | **Execute → *Clean up finished waves***, or `cleanup` |

```bash
vcfa-import cleanup              # every finished wave, plus confirmed rollbacks and finished prechecks
vcfa-import cleanup --wave 3     # just wave 3
```

A wave with anything still open (pending, failed, rolled back, held at the commit gate) is not
finished: it is listed with what is open, and nothing of it is deleted. Each batch is checked again
just before it is deleted.

Deleting a committed batch does not touch its VMs: they carry no reference to the batch or its
children, and stay in their namespaces (observed 2026-10-01). Every result stays in the tool: each
VM's history, the ledger and the Batches page, where cleaned-up batches are hidden behind *Show
cleaned up*.

## Resetting a campaign

To start afresh in the same workspace (before a demo, after a rehearsal, between lab runs), an
admin uses **Settings → *Reset campaign*** (type `RESET` to confirm), or the CLI:

```bash
vcfa-import reset                    # shows what it clears, keeps and deletes, then asks
vcfa-import reset --keep-discovery   # keep the discovered vCenter inventory (selection cleared)
```

| | what happens |
|---|---|
| archived first | `state.db`, the ledger and the console's job logs, to `<workdir>/archive/campaign-<time>/` with a `reset.json` summary |
| deleted from the cluster | every batch object the campaign still has there; if one cannot be deleted, nothing is reset |
| cleared | the queue, every VM's history, waves and their names, events, change windows, approvals, verifications, and the discovered inventory (unless kept) |
| kept | settings, people and their links, the maps, the config file and the vCenter server name |

A reset is refused while any VM is in flight (precheck, import, rollback) or awaiting commit: the
operator owns those VMs until they are committed or rolled back. Commit or roll back first.

**Committed VMs stay in their namespaces.** An import cannot be undone; to import the same VMs again
in a lab, delete them in VCFA and recreate them in vCenter, then discover again. A ledger configured
with `ledger_path` (a file share) is never moved: it gets a `campaign_reset` line instead. To look at
an archived campaign, point a config's `workdir` at its archive folder.

## The tracker

Every VM movement is recorded permanently. Nothing is ever overwritten — each
state change appends a new entry, so months later you can still answer "when did
`app-web-042` move, out of which cluster, into which namespace, and how long did
it take?"

Three views of the same record:

| | |
|---|---|
| `run/ledger.jsonl` | append-only, one JSON object per state change, written as it happens |
| `transitions` table | the same entries in SQLite, for querying |
| `vms` table | current state per VM, plus source facts, milestones and the target resource |

```bash
vcfa-import history                        # the last 40 movements, newest first
vcfa-import history --vm vm-1483405        # one VM's complete story
vcfa-import history --state failed --json  # everything that failed, for scripting
vcfa-import history --since 2026-09-10T00:00:00Z

vcfa-import ledger                         # writes tracker.csv + transitions.csv
vcfa-import ledger --tracker cmdb.csv      # per-VM: source -> target, with timings
vcfa-import ledger --verify                # cross-check the JSONL against the database
```

`vcfa-import history --vm <moref>` prints the full picture for one VM:

```
app-web-042  (vm-1483405)
  state      : committed
  source     : vcenter.example.local  cluster PROD-CL01  folder Production
  networks   : VLAN197-Prod
  sizing     : 4 vCPU, 8192 MiB
  target     : redbull-ns1-r95mc / vm-a1b2c3d4
  interfaces : 4000->subnet-vlan197
  durations  : import 3m12s, end to end 1h04m

  when                  from             to                stage     batch                 held   detail
  2026-09-10T09:00:11Z  -                pending           queue                                  queued for import
  2026-09-10T09:58:02Z  pending          precheck_running  precheck  pre-w1-vlan197-001-8  3471s  Applied
  2026-09-10T09:59:40Z  precheck_running precheck_passed   precheck  pre-w1-vlan197-001-8  98s
  2026-09-10T10:00:51Z  precheck_passed  importing         import    imp-w1-vlan197-001-a  71s    Applied
  2026-09-10T10:04:03Z  importing        committed         import    imp-w1-vlan197-001-a  192s
```

### What each VM record keeps

**Where it came from** — captured when the VM is queued, from the discovery
cache, so the record stands on its own even after the cache is refreshed or the
VM no longer exists in vCenter: source vCenter, cluster, folder, ESXi host,
portgroups, power state, vCPU/RAM, VM Tools state.

**Where it went** — namespace, the per-NIC subnet mapping actually applied, and
`target_resource`: the generated `vm-xxxyyyzzzz` name the operator gave the VM
inside the namespace. That name is the only durable link between the VCFA object
and the vCenter VM it came from, which makes it the column your CMDB wants.
It is read from the operator's status where reported, and left blank otherwise —
never guessed.

**When** — queued, precheck started/finished, import started, committed, plus
computed durations. `history` also reports average, fastest and slowest import
times across everything committed so far, which is what you need to forecast how
long the remaining waves will take.

**Why, when things went wrong** — the failure message from the operator is kept
on the transition itself, so a VM that failed, was requeued and later succeeded
shows all three steps rather than just its final state.

The ledger file is deliberately separate from the database: delete or rebuild
`state.db` and `ledger.jsonl` still holds the complete history. Point it
somewhere durable with `ledger_path` in the config:

```toml
[paths]
ledger_path = "//fileserver/migration/vcfa-ledger.jsonl"
```

The HTML report gains a **Moved into VCFA** table with the same data, and
`report --csv` / `ledger --tracker` write the per-VM tracker for a change record.

---

## Safety

Importing is not reversible once committed — a committed VM cannot be exported
back to vCenter management. The tool is built around that fact:

- **Precheck first.** `run` refuses to import a VM that has not passed a
  precheck (`require_precheck = true`). Override per-run with `--no-precheck`.
- **A precheck is only as good as the VM it checked.** Discovery sends a
  prechecked VM back to `pending` when it was renamed, moved, powered off or
  lost Tools since. `precheck_max_age_hours` (default 0, off) also holds back
  any VM whose pass is older than that, with the reason in the plan.
- **Left-over queue entries are named.** Deselecting never removes a VM from the
  queue. The plan, in the console and the CLI, lists every VM in the run and
  warns about any that are queued but no longer selected, with the date they
  were queued; `skip` keeps one out.
- **Waves.** Nothing crosses a wave boundary. Pilot with `--wave 1 --limit 10`.
- **Circuit breaker.** If `failure_rate_abort` (default 25%) of a wave's results
  fail, the run halts and applies nothing further. Exit code 3.
- **Concurrency ceilings.** `max_parallel_batches` cluster-wide and
  `max_parallel_batches_per_namespace` cap in-flight work.
- **Explicit confirmation.** `run`, `precheck`, `commit` and `rollback` prompt
  unless `--yes` is given; in a non-interactive shell they refuse without it.
- **`--dry-run`** renders and validates everything without applying it.
- **Ctrl-C** stops new applies, polls what is already in flight to completion,
  and leaves resumable state.
- **In-flight VMs are locked.** Re-running `load` after editing the CSV will not
  change the target of a VM that is mid-import; it reports the conflict instead.
- **One writer per workspace.** `precheck`, `run`, `commit`, `rollback`, `abandon`
  and `cleanup` -- from the CLI or the web console -- take an OS lock on
  `<workdir>/run.lock`. A second one is refused with the holder's name (exit 7)
  instead of applying duplicate batches for the same VMs. The OS releases the lock
  if its holder crashes, so it can never be left stuck. Dry runs and read-only
  commands do not take it.
- **A flapping API server is not a verdict.** Timeouts are retried; preflight
  reports what it could not verify as a warning, never as "missing".

Exit codes: `0` ok · `1` aborted by the operator · `2` config/inventory/preflight
problem · `3` circuit breaker · `4` finished with failures · `5` kubectl error ·
`6` vCenter error · `7` workspace busy (another run holds it) · `8` terms of use not accepted.

---

## Reading operator status

The vocabulary the Mobility Operator actually uses (VCF 9.1, `v1alpha3`,
observed 2026-09-18) is handled explicitly:

```
status.conditions[]  type: ReadyForImport | ReadyForCommit | Complete
                     status "True" when reached; otherwise "False" with
                     reason: ObjectNotReady and a message saying why
status.readyCount / readyOps      operations that passed precheck
```

| stage | what the tool reads |
|---|---|
| precheck | `ReadyForImport: True` → `precheck_passed`. `ReadyForCommit`/`Complete` stay False for a precheck-only batch and are ignored |
| import | `ReadyForCommit: True` → `awaiting_commit`; `Complete: True` → `committed` |

Children use **different condition names than their batch** — a point worth
knowing if you ever read the CRs by hand:

| | batch | child `ImportOperation` |
|---|---|---|
| import finished | `Complete` | `Completed` |
| precheck verdict | `ReadyForImport: True` | `PrecheckSucceeded` |

A precheck-only child carries `PrecheckSucceeded` and nothing else. A finished
import child adds the VM-lifecycle conditions (`VirtualMachineCreated`,
`VirtualMachineReady`, `NetworkBackingReady`, `GuestCustomization`, …) and a
`completionTime`. Per-VM status is read from the children in preference to the
batch, so both spellings matter.
| any | `ObjectNotReady` → still running; the condition's message is copied onto the VM row so `vms` shows *why* it is waiting (a DNS failure on the Supervisor node looked like this) |

Three observations from the lab shape how to use it. A precheck-only batch
**does** create `ImportOperation` children, each named after its operation with
no batch-name prefix and owned by the batch — so two batches that name the same
operation fight over one object, and the loser reports `number of operations
from status: 0 does not match number of operations from spec: N` forever (see
*Operation names* below). A precheck **passed with an invalid subnet name** —
the subnet reference is evidently only exercised by a real import. And the
per-operation lists for failure/commit/rollback outcomes have not been observed
yet; the names the tool tries are in `status.py` (`FAILED_OPS_KEYS` etc.).

#### Operation names

Every operation name carries a five-character digest of its batch's name, so
`ubuntu-3` in moref `vm-3079` becomes `ubuntu-3-3079-be78d` under a precheck
batch and `ubuntu-3-3079-008cf` under the import that follows. The digest is
derived from the batch name, so it is stable across re-planning (a resumed run
still recognises its children) and differs for every distinct batch, so a
precheck batch still on the cluster never blocks the import. (Finished precheck
batches are deleted anyway, to release their storage reservations.) Two VMs that slug to the same name inside *one* batch get a counter
appended to the digest.

Anything outside that vocabulary falls back to the heuristics below.

The Mobility Operator's status schema is at `v1alpha3` and is not fully
documented, so the tool does not hard-code it. Per-VM outcomes are read from,
in order of preference:

1. child `ImportOperation` objects owned by the batch (these carry
   `spec.virtualMachineID`, so the mapping to a VM is exact);
2. an inline per-operation list on the batch's `status`;
3. the batch-level phase, applied to all of its VMs.

Whatever phase string comes back is classified into `succeeded` / `failed` /
`awaiting_commit` / `running` / `unknown` by an ordered regex table. If your
build reports a phase the defaults do not recognise, add it to the config
rather than patching code:

```toml
phase_patterns = [
  ["^(succeeded|committed|imported)$", "succeeded"],
  ["(failed|error|rejected)",          "failed"],
  ["(awaitingcommit|readytocommit)",   "awaiting_commit"],
  ["(pending|running|migrating)",      "running"],
]
```

Patterns are matched case-insensitively against the phase with spaces, dashes
and underscores removed. First match wins. Anything unmatched is treated as
still running, so an unknown phase stalls a batch rather than declaring a false
success — check `vcfa-import vms --state importing` and the `last_phase` column
if a batch sits still.

---

## Running 1800 VMs

```bash
# 0. Discover everything in vCenter, then collect by folder
python vcfa-import.py -c cfg.toml discover
python vcfa-import.py -c cfg.toml browse --folders             # what is where
python vcfa-import.py -c cfg.toml select --folder Migration/Wave1 --powered-on
python vcfa-import.py -c cfg.toml stage --folder-map folder-map.csv --map portgroup-map.csv

# 1. ...or bring your own CSV instead
python vcfa-import.py validate -i inventory.csv
python vcfa-import.py -c cfg.toml load -i inventory.csv
python vcfa-import.py -c cfg.toml preflight            # namespaces, subnets, RBAC

# 2. Validate the manifests server-side without applying anything
python vcfa-import.py -c cfg.toml plan --stage precheck --server-dry-run

# 3. Pilot: ten VMs, watched closely
python vcfa-import.py -c cfg.toml precheck --wave 1 --limit 10
python vcfa-import.py -c cfg.toml run      --wave 1 --limit 10
python vcfa-import.py -c cfg.toml status

# 4. Precheck the whole estate (cheap, non-destructive) and fix what it finds
python vcfa-import.py -c cfg.toml precheck -y
python vcfa-import.py -c cfg.toml vms --state precheck_failed

# 5. Import wave by wave; anything that fails is handed back to vCenter at once
python vcfa-import.py -c cfg.toml run --wave 1 -y --rollback-failed
python vcfa-import.py -c cfg.toml report --html wave1.html
python vcfa-import.py -c cfg.toml retry && python vcfa-import.py -c cfg.toml precheck --wave 1 -y
python vcfa-import.py -c cfg.toml run --wave 1 -y --rollback-failed     # the retry
python vcfa-import.py -c cfg.toml cleanup -y
python vcfa-import.py -c cfg.toml run --wave 2 -y --rollback-failed
```

Sizing: `batch_size` × `max_parallel_batches` is how many VMs can be migrating
at once. Start at 10 × 4 and raise it only after a wave completes cleanly;
`max_parallel_batches_per_namespace` keeps one namespace from monopolising the
operator. With `poll_interval_seconds = 20`, polling costs two `kubectl get`
calls per namespace per interval regardless of VM count.

Long campaigns: run under `screen`/`tmux`, or drive it from a scheduled job —
`run` is idempotent and resumable, so re-invoking it after any interruption
continues the campaign.

---

## Campaign controls

Everything in this section is **off until you turn it on** -- a workspace that
does not use it behaves exactly as before. Each works the same from the CLI and
from the console, and each is stored in the same workspace.

### Readiness, before precheck

Discovery also reads what vCenter knows that predicts a precheck failure: VMware
Tools not running, a disk that is not a plain VMDK (RDM), an ISO left connected,
a disconnected NIC, no NICs, old virtual hardware, no guest IP. Each VM gets a
grade -- *ready*, *check first* or *likely to fail* -- with the reason and the fix.

An ISO left connected grades *likely to fail* even though the operator's precheck
passes it: it often means an OS install is still running. Tools cannot tell you
that either -- an installer runs `open-vm-tools` itself, so Tools reads *running*
before the OS is on disk.

```bash
vcfa-import readiness --selected          # exit 4 when something is likely to fail
```

It is advice: the operator's precheck is the authority. To keep VMs graded
*likely to fail* out of precheck batches, set `readiness_exclude_blocked = true`
(Settings -> Safety); the run says how many it held back.

### Storage-policy compliance -- on by default, not advisory

Unlike everything else in this section, this one is **on from the start** and
is a hard gate, not advice: `discover` records vCenter's own storage-policy
compliance verdict for each VM (`GET .../storage/policy/compliance`), and
neither `precheck` nor `run` will move a VM that is not known `COMPLIANT` or
`NOT_APPLICABLE` -- including one that has **never been checked at all**.
"Unless compliant" means fail closed, the same way as everywhere else in this
tool: an unknown answer is treated the same as a known-bad one, never as a
pass.

> **Breaking change for existing campaigns.** A VM discovered before this
> feature existed, or loaded straight from an inventory CSV with no
> `discover` pass, has no compliance verdict on record and is held back by
> this gate until a fresh `discover` runs. Re-run `discover`, or set
> `storage_compliance_enforce = false` (Settings -> Safety) if this vCenter
> is too old for the compliance API or you need the old behaviour back.

`run` can also recheck live, right before each wave's batch is applied --
closing the gap a cached `discover` snapshot cannot (a policy edited mid
campaign, which is the suspected cause of the rollback incident below):

```bash
vcfa-import run --vcenter vc01.lab --user administrator@vsphere.local   # prompts for the password
VCFA_VC_PASSWORD=... vcfa-import run --vcenter vc01.lab --user admin@vsphere.local --insecure  # non-interactive
vcfa-import run                                                         # cached-only (from the last discover)
vcfa-import run --no-vcenter-check                                      # silence the "no live recheck" note
```

Without `--vcenter`/`--user` (or the `VCFA_VC_SERVER`/`VCFA_VC_USER`
environment variables), `run` simply uses each VM's last `discover` and says
so; the cached gate above still applies either way. In the console, the
live recheck only runs if a prior `discover` job ticked "remember these
credentials" -- otherwise it falls back the same way, with a log line saying
so. `readiness` shows the per-VM reason (`storage_noncompliant`), and the
console's Settings page has the
same `storage_compliance_enforce` override.

#### The right policy, not just a compliant one

Compliance only says a VM's disks match **whatever policy is attached to
them**. A disk can be perfectly `COMPLIANT` with a policy its target namespace
does not offer. So the same gate also checks *which* policy each part of the VM
uses:

- `discover` reads which storage policy each VM's home and each of its disks is
  on (`GET /vcenter/vm/{vm}/storage/policy`), and which policies each
  Supervisor namespace offers (the `storage_specs` of
  `GET /vcenter/namespaces/instances/{namespace}`). It asks for every namespace
  vCenter lists, plus every namespace the import queue already targets.
- `precheck` and `run` hold back a VM if its home or **any** disk:
  - is on a policy its target namespace does not offer;
  - has no storage policy at all (a VM with no policy now blocks, where it
    used to pass as `NO_POLICY`).
- If the tool cannot tell which policies a VM or a namespace uses, the VM is
  held back too (fail closed). That covers a failed read, a namespace vCenter
  never described, and a VM discovered before this release.
- **Held-back VMs are explained where they would have run.** Execute shows a
  *held back* block whether or not anything else is eligible: one section per
  cause (namespace's policies unknown, VM on a policy the namespace does not
  offer, no policy, not compliant, readiness, stale precheck, application
  waiting), each with what it means, what to do, a button to the page or
  action that fixes it, and the VMs it holds with their own detail, for example
  `disk 2000 uses 'Bronze'; namespace ns-a offers: 'DS2-Thick', 'Gold'`. The
  Import queue badges each held VM with its cause and has a **Held back**
  filter; `precheck` / `run` print the same causes with `why:` and `fix:`
  lines, and `discover` lists them after reading. All of it comes from one
  record per VM and cause (`vcfaimport/eligibility.py`), so the pages cannot
  disagree. `readiness` flags a home or disk with no policy
  (`storage_policy_missing`).
- **Select VMs shows the check for every VM, before anything is queued.** A
  **Storage** column tags each VM *pass*, *fail*, *unknown* or *no target yet*
  (with the first reason under a failing tag); a summary bar counts the selected
  VMs by verdict and **Show them** filters to the ones that will be held back;
  a **Storage** filter does the same by verdict. Click a tag for the VM
  disk by disk: its policy, whether the target namespace offers it, vCenter's
  own compliance status and cause for that part (this is where a thin disk under
  a thick-provisioning rule, or a wrong datastore, shows up), and the datastore
  and size from the VMDK. A section below lists each namespace with the policies
  it offers and their limits, and how many selected VMs aimed at it pass or fail;
  **Read from vCenter** refreshes it. The target namespace is the queued one, else
  the one set in Select, else what the saved maps would assign (it says which);
  with none it reads *no target yet*, never a guess. Pass means exactly what the
  gate lets through (`service.storage_breakdown`, tested against the engine).
  vCenter's REST API reports no per-disk thin/thick flag, so the tool shows
  vCenter's verdict and cause rather than the provisioning setting itself.
  A VM discovered before this release has no datastore detail: Discover again.
- **Other disk and device checks** (advisory; they warn, they never hold a VM back or change what
  `readiness_exclude_blocked` skips): *The VM has a snapshot* (a disk named like `vm-000001.vmdk`; vCenter's
  REST API has no snapshot list, so a snapshot that left no delta disk is not seen), *Serial port, parallel port
  or floppy attached*, *A large VM* (over 2048 GB of disk or 8 or more disks), and, at info level, a name that is
  not a valid Kubernetes name or that another VM shares (the manifest refers to a VM by its ID, so whether
  either matters has not been observed). They read the disk detail of the last discover: an older cache says
  nothing rather than guess. A snapshot, a new disk or a resized disk after a precheck passed sends the VM back
  to pending like a rename does; the first discover after upgrading only records the layout.
- **Storage quota advice on the import plan.** Every import reserves its disks' size against the namespace's
  per-policy limit until it is committed, rolled back or its batch deleted. The Execute plan and `import` add up
  the planned VMs' disks plus what the tool's own in-flight imports reserve, per namespace and policy, and warn
  when that is over the limit vCenter reports. It is advice only: usage by anything else in the namespace is not
  visible, and a limit that was never read is skipped, not treated as full.
- **Triage knows the usual storage failures**: quota, a datastore too full, a policy the datastore cannot satisfy,
  independent or shared disks, a snapshot, a vSAN policy that needs more hosts, an RDM. Only the quota stall has been seen
  on a real cluster (2026-10-01); the rest of the wording is a best guess. Not checked at all (nothing in
  vCenter's API to read it, or it cannot be known in advance): independent or multi-writer disk mode before
  import, TPM or encryption, USB or PCI passthrough, snapshots without a delta disk, credentials expiring mid-run,
  maintenance or DRS during an import, clock skew.
- **"Namespace's storage policies unknown"** means the tool has not read what
  that namespace offers: discover reads the namespaces vCenter lists plus the
  ones the queue targets, so a namespace staged after the last discover (or
  one vCenter does not list) is unread. `catalog` (console: **Read from
  vCenter** on Execute's held-back block and on Map & Stage's *What you can map
  to*) re-reads namespaces, their NSX subnets and each namespace's policies
  without reading any VM, then re-judges the held VMs. It refuses a vCenter
  other than the one the VM cache came from.
- With vCenter credentials on `run`, the live recheck before each wave re-reads
  both sides as well.

Fix the policy in vCenter and re-run `discover`. `storage_compliance_enforce =
false` turns off both checks.

### vCenter tags and applications

Discovery reads each VM's vCenter tags (`--no-tags` skips it). Tags can select
VMs (`select --tag "Application:Payroll"`, glob allowed) and place them, with a
third map that sits between a VM's own setting and the folder map:

```csv
tag,namespace,wave,group
Application:Payroll,prod-pay-ns,1,
Application:*,prod-apps-ns,,
```

```bash
vcfa-import stage --map portgroup-map.csv --folder-map folder-map.csv --tag-map tag-map.csv
```

An exact tag beats a glob. Name the tag category that identifies applications
with `app_category = "Application"`, or set an application by hand
(`select --app Payroll`, or *Set app* in the console). With
`app_together = true`:

- staging puts every VM of an application in its earliest wave (and says so),
- moving one VM of an application to another wave moves all of it,
- an import takes an application only when **every** VM of it has passed
  precheck and is in scope; otherwise the whole application is held back and
  the run lists why.

### Time estimates

Every plan shows how long it should take: batches are laid out against the
parallel limits exactly as the engine will run them, times the median batch
duration measured in this workspace (a conservative default until batches have
run). The Overview and Waves pages show the time left per wave; `run` and
`precheck` print the estimate before asking to confirm.

### Change windows

A change window runs a precheck or an import between two times, unattended.
No batch is started that would not finish before the window closes, given the
measured batch time; batches already on the cluster are polled to completion,
and what is left waits for the next window. Planning one shows whether the
work fits.

```bash
vcfa-import schedule add --stage import --wave 2 --start "2026-09-26 22:00" --end "2026-09-27 04:00"
vcfa-import schedule list
vcfa-import schedule cancel 3
```

Times without a zone are the machine's local time. Something must be running
to start a window: `serve` checks every 15 seconds, or run `schedule tick`
from Task Scheduler / cron every few minutes (it takes the workspace lock like
any run, so it never overlaps a CLI or console run):

```powershell
schtasks /Create /SC MINUTE /MO 5 /TN vcfa-import-tick /TR "python C:\vcfa\vcfa-import.pyz -c C:\vcfa\vcfa-import.toml schedule tick"
```

A window that closes without starting is marked *missed* (and notified).

### The two-person rule

```toml
[governance]
require_approval = ["import", "rollback"]   # any of import, commit, rollback
```

A gated step becomes a request that someone **other than the requester**
approves; it then runs once, on behalf of both. A dry run needs no approval.
In the console, *Import* turns into *Request approval* and Change control
shows the queue. From the CLI, people are identified by their OS login:

```bash
vcfa-import approvals request --stage import --wave 2     # alice
vcfa-import approvals approve 7 --note "CAB-1234"         # bob
vcfa-import run --wave 2 --approval 7                     # alice or bob
```

A change window for a gated stage waits for approval, and is cancelled if it
is rejected. This is an audit control -- it records two names against every
gated change -- not a security boundary against someone with shell access to
the jump box.

### People, roles and read-only links

The link `serve` prints is the **owner** (admin). Everyone else gets a
personal link from Settings -> People, or:

```bash
vcfa-import users add jsmith --role operator     # prints the link token, once
vcfa-import users add auditor --role viewer
vcfa-import users disable jsmith
```

| role | can |
|---|---|
| viewer | look at everything, change nothing -- for managers and change boards |
| operator | discover, select, stage, run, commit, roll back, approve other people's requests |
| admin | also change settings and notification channels, and manage people |

Only a hash of each token is stored. Every job, event, state change and ledger
line records who did it (the CLI records the OS user).

**Signing in with a name and password.** Links are optional. Give a person a
password and they sign in at the console's front page instead:

```bash
vcfa-import users add jsmith --role operator --password   # asks twice; no link is issued
vcfa-import users passwd jsmith                           # set or reset (asks twice)
```

In the console an admin does the same from Settings -> People (*Add person* with
a password, or *Set password* / *Reset password* on a row), and people change
their own with *Password* in the top bar. Passwords are 8-256 characters, stored
only as salted PBKDF2-SHA256 hashes, and never taken on the command line.

- Signing in returns a session that lives in memory only: it ends after 8 idle
  hours or 24 hours in all, on *Sign out*, when the person is disabled or has
  their password reset, and whenever the console restarts. Role changes apply
  immediately.
- Five wrong passwords for a name pause sign-in for that name for five minutes
  (so someone can lock a name out briefly); from a non-loopback address, twenty
  wrong ones pause that address. Every failure is an event.
- The links and the start-up token keep working next to passwords. The
  start-up token is how the first admin is created, so keep it.
- **Passwords cross the wire in clear text over plain HTTP.** Keep the console
  on `127.0.0.1` and reach it through an SSH tunnel, as for the token.

### Workspace settings

Pacing, safety, governance, application and verification settings can be
changed per workspace -- from Settings in the console, or:

```bash
vcfa-import settings show
vcfa-import settings set batch_size=20 max_parallel_batches=6
vcfa-import settings reset batch_size
```

Precedence: built-in defaults < the TOML file < workspace settings <
flags on a single command. Every value is range-checked, loosening a guardrail
in the console asks first, and every change is an event with who made it.

### Notifications

Nothing is sent anywhere until a channel is configured, in the TOML or in
Settings -> Notifications (with a *Test* button):

```toml
[[notify]]
name   = "migration-ops"
type   = "teams"                 # teams | slack | webhook | email
url    = "https://example.webhook.office.com/webhookb2/..."
events = ["job_failed", "circuit_breaker", "awaiting_commit", "approval_requested", "verify_failed"]

[[notify]]
name         = "on-call"
type         = "email"
smtp_host    = "smtp.corp.local"
smtp_port    = 587
from         = "vcfa-import@corp.local"
to           = ["oncall@corp.local"]
username     = "svc-vcfa"
password_env = "VCFA_SMTP_PASSWORD"   # the password itself is never stored
```

Events: `job_succeeded`, `job_warning`, `job_failed`, `circuit_breaker`,
`awaiting_commit`, `approval_requested`, `approval_decided`,
`schedule_started`, `schedule_finished`, `schedule_missed`, `verify_failed`,
`rollback_failed` (a rollback step the operator could not finish; sent by
whichever of `run`, `rollback --wait`, `watch`, `status --refresh` or a
console job first sees it, with no console tab needed -- keep `watch`
running after a rollback to be told without having to ask again; see
[`release-rollback`](#a-rollback-step-fails-release-rollback)).
No `events` means all of them. `webhook` posts a JSON document with the event,
severity, title, text and fields; delivery is retried and a failure is logged,
never fatal.

### Post-import verification

```toml
[verify]
verify_after_import = true    # check automatically when an import finishes
verify_ping         = true
verify_ports        = [22, 443, 3389]
```

Each committed VM is checked for: powered on, VMware Tools running, the same
IP as before the move, ping, and the TCP ports listed. The vCenter checks need
a session (`VCFA_VC_*`, or tick *keep credentials in memory* on Discover in the
console); without one only the network checks run. Results appear in the queue
and each VM's drawer, and failures are notified. Verification never changes a
VM's state: a committed import stays committed.

```bash
vcfa-import verify --wave 2 --unverified
```

---

## Post-import

As the article notes, imported VMs arrive without a VM Class (they keep their
source CPU/RAM), get a generated resource name like `vm-xxxyyyzzzz` with the
original name kept as a display annotation, and cannot be exported back to
vCenter once committed. `report --csv` gives you the moref-to-namespace mapping
to reconcile against your CMDB.

---

## Tests

```bash
python tests/run_tests.py --unit-only   # stdlib only
python tests/run_tests.py               # + end-to-end (needs PyYAML)
python tests/run_tests.py --slow        # + the 1800-VM scale case
```

`tools/fake_kubectl.py` stands in for kubectl and the Mobility Operator and
`tools/fake_vcenter.py` stands in for the vCenter REST API, so discovery,
selection, staging and the apply/poll/commit/retry loop are all exercised offline — including failure
injection, the commit gate, and the circuit breaker. Point the tool at the fake
to rehearse a campaign without a cluster:

```toml
kubectl = "python /path/to/tools/fake_kubectl.py"
```

The web console is tested the same way: its API is driven end to end (discover
through rollback and retry, plus Stop), and its token/Host/confirm guards are
unit-tested.

The `stress/` tests go after failure conditions on purpose: hostile HTTP
(pipelined and smuggled bodies, oversized and malformed requests, a fuzz matrix
over every route, DNS-rebinding Host headers, path traversal), 24 concurrent
clients, a crash of the console mid-run, the CLI and console racing on one
workspace, an API server that times out a quarter of the time, a missing
kubectl, a sick operator, bad vCenter credentials, the circuit breaker, and
1800 VMs end to end (`--slow`).

```bash
python tests/run_tests.py --only=stress/chaos   # any test whose name contains the text
python tools/ui_stress.py [--scale]             # the UI itself, in headless Chrome/Edge
```

`tools/ui_stress.py` drives the real UI -- clicks, typing, drag and drop,
confirmations -- against the fakes. It covers hostile VM names (no markup is
ever injected), a server that disappears and comes back, phone-width layout, an
empty workspace, both themes, and 1800-VM rendering timed on the server's
clock.

