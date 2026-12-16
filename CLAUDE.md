# vcfa-import — project notes for Claude Code

Bulk-import vCenter VMs into VCF Automation (VCFA) namespaces via the VCF 9.1
Mobility Operator (`ImportOperationBatch`, `mobility-operator.vmware.com/v1alpha3`).
CLI wrapper around `kubectl`; discovery talks to the vCenter REST API.
Read `README.md` for usage and `LAB-GUIDE.md` for the lab runbook.

## Ground rules

- **Standard library only** in `vcfaimport/`. No pip dependencies: the tool has to
  run as a single `.pyz` on a jump box. PyYAML is allowed in `tools/` and `tests/`.
- **Never emit `controlAction.rollbackAction` at creation time.** The operator treats
  it as "revert now", not "revert on failure". Rollback is only ever patched onto a
  batch that already ran (`rollback` command). The config refuses `rollback_action`.
- **Never guess a namespace or subnet.** `stage` reports VMs it cannot place and
  leaves them out. Same spirit everywhere: an unknown operator phase keeps a VM
  "running" rather than declaring a false verdict.
- **Committed imports are irreversible.** `rollback`, `abandon` and `cleanup` all
  refuse to touch a committed VM.
- Every state change is a transition + a line in the append-only `ledger.jsonl`.
  Do not bypass `Store.set_vm_state`.
- Batches are built **per vCenter folder**; folders are the unit of collection
  (`select --folder`) and execution (`run --folder`).
- **CLI and web console must not diverge.** Put behaviour in the engine, store or
  `service.py`; `cli.py` and `web/api.py` only parse input and format output.
- Web console: no external assets (no CDN, no web fonts; the jump box may be air-gapped),
  every `/api` call needs the `X-VCFA-Token` header (the one exception is `POST /api/login`,
  `api.PRE_AUTH`, which trades a name + password for a session token sent in that same header;
  sessions are in-memory, role/disabled are re-read per request, passwords are salted
  PBKDF2 and never on argv or in logs), and cluster-changing endpoints
  require `"confirm": true` on the server side too. Only one job runs at a time.
- **A finished wave** (every VM committed or skipped, `engine.wave_finished`) can have all its batch
  objects deleted (`engine.cleanup_plan` / `delete_batches`, Execute step "Clean up finished waves",
  `cleanup --wave`). `delete_batches` re-checks each batch at delete time; a wave with anything open
  is never touched. Cleaned-up batches stay in the store as `deleted`.
- **A campaign reset** (`service.reset_campaign`; Settings → *Reset campaign*, `reset`) is refused
  while a VM is in flight or awaiting commit, deletes the campaign's batch objects first (one failure
  = nothing reset), archives `state.db` + local ledger + job logs to `<workdir>/archive/`, then
  empties `Store.CAMPAIGN_TABLES`. Users, settings and maps survive; a shared `ledger_path` is never moved.
  `POST /api/reset` needs `"confirm_phrase": "RESET"` as well as `confirm` (the HTTP fuzz test sends `confirm: true`).
- **Staging places VMs entering the queue** (`service.place_new_vms`): "auto" =
  the maps on a campaign's first staging (empty queue), the next wave (highest + 1) after that;
  "next" / "maps" / a number on request; a wave set in Select wins for a new VM.
  **Queued VMs move too when `move_queued`** (console checkbox, default on; CLI default on,
  `--keep-queued-waves` off; lab, 2026-11-17): a number moves every selected queued VM there,
  "maps" moves each to its map entry's wave (`StageResult.mapped_waves`, beating a drag), "next"
  never moves one. Moves are planned in `wave_choice["moves"]` (records keep their current wave so
  `sync_inventory` does not move them itself) and applied after it by `service.apply_wave_moves`
  through `move_wave`; `WAVE_LOCKED_STATES` VMs land in `wave_choice["locked"]`, never moved.
- A wave's **name and notes** (`wave_info`, often the tenant it moves) belong to its VMs, not its
  number: `swap_waves` moves them along. Setting them is an event (`Store.set_wave_info`), and
  every "Wave N" label in the UI goes through `waveLabel()` (names arrive with `/api/pulse`).
- A wave is not a state: `Store.set_vm_wave` / `swap_waves` log an event, not a
  transition, and refuse VMs already in a batch (`WAVE_LOCKED_STATES`).
- **Anything that changes the cluster takes `service.WorkspaceLock`** (CLI: exit 7 when
  busy; console: 409). Two runs on one state.db were seen applying duplicate batches.
- kubectl probes (`exists`, `can_i`, `api_resources`) return `None` / raise when the API
  server never answered. Never turn a timeout into "missing" or "denied".
- **Re-discovery removes a VM only when vCenter answers 404 for its moref** (`VCenterClient.vm_exists`);
  no answer keeps it. A queued VM still with vCenter becomes skipped (a transition); in-flight and
  committed VMs are never touched. Nothing is checked across vCenters or outside a pass's power filter,
  and a pass that would remove over half the cache is held (`service.reconcile_discovery`).
- Map rows reach the parsers from files *and* from the browser: validate shape, never
  assume a list of dicts. Report bad input as `SelectionError` (400), never a 500.
- UI colours are tokens (`app.css` defaults = Aurora; `fx.js` regenerates them per
  theme in OKLCH). Never hard-code a colour in a view. Status colours (`--s-*`)
  keep their hue in every theme -- green is always committed, red always failed.
- Design-language skins (`skin:` in `fx.js` THEMES -> `html[data-skin]`) carry exact
  colours in `vars`, their structure in the `app.css` skin block and icons in `skins.js`.
  Colour-art icon sets (not `everywhere`) only render where `icon(name, 'art')` marks
  the slot (nav, palette, empty states, folder rows). Skins are flat: no aurora or glass.
- **Every hold-back is a record, not just a sentence.** `Engine.eligible()` appends to `engine.held`
  (`eligibility.hold`: code, VM, detail) beside the text in `engine.holdbacks`; `eligibility.CAUSES` says what each code
  means and how to fix it. The Execute plan (`held`, shown even when nothing is eligible), the Import queue badges
  (`/api/eligibility`), the CLI and the discover log all render those records. A new reason for holding a VM back needs a
  code and a CAUSES entry, never only a string. Unknown still means held (fail closed).
- **Select shows the storage verdict per VM** (`service.storage_breakdown`, served in `/api/discovered` as `storage`):
  same inputs and predicates as the gate (`storage_compliance_ok`, `storage_policy_findings`); a test asserts "pass" exactly
  where the engine keeps the VM, so never add a rule to one and not the other. Target namespace = queued, else set in Select,
  else what `stage()` would assign from the saved maps; none = "no target", never a guess. Cached facts only, no vCenter call.
  Per-disk `facts.disks` (datastore from the VMDK path) is absent in old caches: say "Discover again", never infer.
  No thin/thick flag is read: REST reports none, the compliance cause carries it. Do not invent provisioning rules.
- **Disk and device readiness rules are WARN/INFO only** (`snapshot_disk`, `legacy_devices`, `large_vm`, `k8s_name`,
  `duplicate_name`): none was seen to fail a precheck, so none may BLOCK (that would silently change what
  `readiness_exclude_blocked` skips). They read `facts.disks` / `facts.devices`; absent in an old cache = quiet, never a guess.
  `duplicate_name` needs `readiness.context(rows)`. `vms.src_layout` (`state.disk_layout`) is compared only when both the
  recorded and the new discovery carry it, so the first discover after an upgrade never mass-resets prechecked VMs.
- **`service.quota_check` is advice, never a hold** (no eligibility code): planned disks + our own in-flight reservations vs
  the namespace's per-policy limit; unknown limit = skipped. Triage patterns for storage failures: quota before `apply`,
  independent before snapshot (first match wins); only the 2026-10-01 placement stall was observed, the rest is guesswork.
- **`service.read_catalog` / `catalog`** re-reads namespaces, subnets and per-namespace policies with no VMs, and refuses a
  vCenter other than the cache's. Discover uses the same `vcenter.read_namespace_catalog`.
- **No floating panels over the work.** The Activity pane (`#pane`, views.js "PANE") is the third column of
  `.app`: job log + timeline + exports, collapsible to a rail, state in localStorage `vcfa-pane`. A new job never
  opens it. The "next stage" bar (`.flow-next`) is in the page flow; only an unsaved-changes bar may stick.
  `#/activity` stays as a redirect that opens the pane. Pane actions are prefixed `pane*` (`GLOBAL_ACT`) so a view's own
  `act` names can never shadow them.
- **The six stages flow top to bottom** (Discover, Select, Map & Stage, Waves, Execute, Validate). Their pages are one column: numbered `flowSec`
  sections ending in a `flowNext` bar to the next stage (views.js); no side-by-side grids
  there. The sidebar is the `FLOW` stepper plus collapsible groups (`NAV` group markers,
  open state in `NAVG` / localStorage `vcfa-nav`); a closed group still shows alert badges.
- The app icon's colours are brand constants (`.appicon` in app.css), not theme tokens; a theme
  only picks the colourway. Its geometry lives in `tools/make_icons.py` and is repeated inline in
  `appIcon()` (core.js) and index.html -- `t_app_icon` fails if they drift.
- **Nobody runs the tool without accepting DISCLAIMER.md** (`vcfaimport/legal.py`). The CLI gate
  (`cli.terms_gate`) lets only `disclaimer` and `accept` through (exit 8 otherwise); the console
  answers 451 to everything outside `LEGAL_OPEN` until that console user has accepted. Acceptances are
  bound to the SHA-256 of the text and fail closed. Never add a bypass: tests accept through
  `VCFA_ACCEPTANCE_FILE` and `_accept_terms()`, the UI harness through its `accept` flag.
- Animation is time-based, never per-frame, and every effect must degrade to a
  complete static render under Motion: Off (the OS reduce-motion default). `fx.js`
  hooks fail soft: the console must work if the look breaks.
- **Campaign controls are opt-in and default-off** (readiness exclusion, tag map, apps
  kept together, change windows, two-person rule, users, notifications, verification).
  An empty setting must mean "behave exactly as before".
- Settings precedence: defaults < TOML < workspace settings (`settings.py`, meta
  `settings`) < per-run CLI flags. `settings.apply()` runs once per cfg (marker attr).
- Approvals are an **audit control, not a security boundary**: the requester can never
  decide their own request, an approval is consumed once for its stage, dry runs are exempt.
- A change window never *starts* a batch that could not finish by its end
  (`Engine.deadline`); in-flight batches are still polled to completion.
- **A precheck vouches for the VM as it was.** Discovery (`Store.upsert_discovered`) sends a
  `precheck_passed` VM back to `pending` when it was renamed, moved, powered off/on or its Tools
  changed since its facts were recorded; `precheck_max_age_hours` (0 = off) holds stale passes
  back at import. Deselecting never unqueues: plans name every VM and flag left-over entries
  (`service.run_members`). A golden image was imported on a three-day-old pass (2026-10-01).
- **Discovery's phases can each be skipped** (`vcenter.discover`'s `with_*` flags; CLI
  `--no-tools/--no-placement/--no-tags/--no-namespaces/--no-subnets/--no-storage-compliance`,
  `--profile refresh` bundles tags + storage compliance off). `Store.upsert_discovered`
  takes `fetched` ("tools"/"placement"/"tags"/"storage") so a skipped phase keeps its
  last known value instead of being overwritten with the dataclass default
  (`service.discovery_flags` is the one place that turns a profile + explicit flags
  into the final set, used by both CLI and console). A VM discovered only on a
  skipped-storage pass has no policy facts yet and is held back (`sp_unread`) until a
  full discover; this is only safe because the live recheck at precheck/import
  (`storage_policy_checker`) can run off a saved credential instead of the cache.
  **Never let a skipped phase's blank default reach `vms.src_tools`/`src_folder`**:
  `_provenance_from_discovery` only flags a *real* change (both old and new non-empty),
  so a blank value is never mistaken for one -- the actual damage is that the blank
  becomes the new drift baseline, silently losing the ability to detect a later real
  Tools/folder change, and `src_folder` is also what `run --folder`/`select --folder`
  filter on. Facts are replaced wholesale on every pass, not merged -- only
  `storage_compliance`/`storage_policies` are explicitly copied back from the old
  value when storage was skipped, so a future `_facts()` key that is sometimes left
  out can never stick around after its condition clears.
- **A saved vCenter credential is scoped to the workspace that saved it**
  (`service.saved_credential_hint`): once a workspace has discovered before
  (`store.get_meta("vcenter")`/`"vcenter_user"`), only its own account is ever tried --
  never a different workspace's `secrets_store.last_account()` -- because morefs are
  only unique within one vCenter and a mismatched live recheck would judge the wrong
  VMs (same reason `read_catalog` refuses a mismatched vCenter). The OS-wide "last
  saved" pointer is consulted only by a workspace with no cache of its own yet. Every
  caller that resolves credentials automatically (the precheck/import live-recheck
  gate, the console's discover/catalog jobs, `_vcenter_client`) re-checks the resolved
  server against `store.get_meta("vcenter")` (`vcenter.normalize_server`) before using
  it, and skips the live recheck rather than connect to the wrong vCenter.
- **Compliant is not enough: the policy must be one the namespace offers** (lab, 2026-11-17).
  `eligible()` (both stages) also holds back a VM whose home or any disk has no policy or one
  outside its target namespace's `storage_specs` (`vcenter.storage_policy_problems`, snapshot in
  meta `vc_storage_policies`, per-VM `facts.storage_policies` + `facts.disk_ids`). vCenter omits
  an unpolicied disk from the policy map, so always compare against `disk_ids`. `NO_POLICY` blocks.
- Verification never changes a VM's state (a committed import stays committed); it
  writes `verifications` rows and `vms.verify_*` only.
- Secrets never hit disk **in our own form**: SMTP passwords via `password_env`, user
  tokens stored as sha256, and a vCenter credential a discovery form "remembers" lives
  in memory for the console's lifetime only. The one deliberate, opt-in exception is
  `secrets_store.py` (`auth save`/`auth forget`, the console's admin-only "Save this
  credential to this machine"): a password saved there goes through the OS's own
  secret store -- Windows DPAPI (`CryptProtectData`, decryptable only by the same
  Windows account) or the Linux session keyring via `secret-tool` -- never a custom
  cipher and never a plain or obfuscated file. Anywhere neither exists, saving refuses
  outright; there is no weaker fallback. A non-secret pointer (server + user, no
  password) may sit in a plain file so a bare `discover` knows whose saved credential
  to try (`secrets_store.last_account`/`remember_last`).
- Notifications must never break a run: delivery runs in threads and failures are events.
- **Rendering has two modes** (`body[data-fx]`): Full (glass, aurora, pointer effects) and
  Lite, which Auto picks without GPU acceleration. Anything that software compositing
  recomputes every frame -- `backdrop-filter`, CSS `filter` on large or many elements,
  blend modes, full-screen fixed layers, infinite decorative animations -- must be off in
  Lite and absent from the always-on baseline. Measure with `tools/ui_perf.py` before and
  after a visual change. `mount()` skips unchanged markup; keep renders deterministic.
- **Cross-vCenter vMotion** (`xvc.py`, `vijson.py`, CLI `migrate`, `/api/migrate*` + `migrate_*` jobs; behaviour lives
  in `xvc.py`, both front ends only parse and format). **A legacy vCenter is a second source inside the six stages**
  (user, 2026-12-14): Discover connects and reads it (`xvc_discovered`), Select ticks its VMs (source switch),
  Map & Stage gives them a landing spot (`xvc-landing-map.csv`, per legacy folder, **destination namespace first and
  required** -- user, 2026-12-16: it must be known before a move, since the landing policy must be one it offers),
  portgroups and -- through the ordinary Stage -- wave (`migrations.wave`); Execute moves them
  per wave before precheck; `xvc.hand_off` then reads just the landed VMs on the VCF side (no reconcile), selects
  and stages them into their wave; Validate shows post-move and post-import checks. No separate page. Moves VMs from a
  legacy vSphere 8.0U1+ vCenter onto the VCF vCenter (`meta "vcenter"`, still the only one `discover`
  reads) as Advanced Cross vCenter vMotion -- separate SSO domains, a ServiceLocator (target URL, instance
  UUID, pinned SHA-1 thumbprint, an account on the target) on a `RelocateVM_Task` sent to the *source*.
  Compute, storage and network always change. Rules:
  - **Own tables, own writer.** `migrations` + `mig_transitions`, written only by `Store.set_mig_state`
    (a transition row + a ledger line with `"track": "migrate"`). Never mixed into `vms`/`transitions`:
    source morefs collide with VCF ones. `mig_migrating` is written *before* the relocate is submitted;
    a placement is an event and is refused once a VM has left `mig_pending`/`mig_failed`.
  - **A task error never decides an outcome.** After any error, cancel, lost task or crash, the VM is
    looked for by instance UUID on both vCenters (`Migrator.locate`): source only = `mig_failed`, target
    only = `mig_landed`, both / neither / no answer = stays `mig_migrating` for a person. Nothing is ever
    submitted twice; only `mig_pending` is submitted (`migrate retry` puts a failed VM back).
  - **Holds are records** (`eligibility.MIG_CAUSES`, `level` block|warn, `where: "migrate"`); unknown = block.
    vCenter's own `CheckRelocate_Task` runs right before each submit; if it cannot run, the VM is held.
  - **Storage before and after.** Before: the chosen policy must be one the destination namespace offers
    (namespace = folder map applied to the destination folder; none = held, never guessed), judged by
    the same `storage_policy_findings` the import gate uses, plus datastore mounted on the chosen hosts,
    free space with headroom, and REST policy/datastore compatibility. After (`Migrator.post_check`): actual
    datastores, NIC networks, instance UUID, power, policies and *live* compliance on the landed VM.
    Compliance still OUT_OF_DATE/UNKNOWN after the retries = `mig_landed` (unverified), never failed.
  - **Credentials by role.** Source: only the workspace's registered source (`xvc_source` meta,
    `VCFA_XVC_SOURCE_*`), never `last_account()`. Target: as discover, re-checked against `meta "vcenter"`.
    `discover`/`catalog` refuse the registered source (`service.refuse_xvc_source`). The ServiceLocator
    password exists only in the relocate/check request body: never in state.db, ledger, logs, errors
    (`vijson.redact`); `t_e2e_xvc_happy` greps the workdir for it.
  - **Console:** source/target/locator passwords typed on Discover live in `WebApp._xvc_creds` (memory only) for
    the later jobs; `migrate_run` and `migrate_reconcile` need `confirm: true` and take the WorkspaceLock; Stop on a run
    stops new submits only. Holds from the last check/run are kept in meta `xvc_last_check` and dropped for a
    record whose placement changes (never a stale verdict). `ui_stress --only migrate` drives the whole page.
  - **Clone mode** (landing map `mode`, user 2026-12-16): the original's guest is shut down (VM Tools; never forced,
    `xvc_shutdown_timeout_seconds`), cold-cloned with the same MACs and an extraConfig marker naming it
    (`CLONE_MARKER`), the clone powered on only if the original ran, the original annotated and kept powered off.
    Phases in `plan.phase` (shutdown/clone/poweron/done) drive reconcile. A clone is found by name in its landing
    folder **and** its marker, never by name alone. Any failure before a complete clone powers the original back on
    (if the tool shut it down) and names a partial clone for a person; the tool never deletes a VM. Validate lists
    the kept originals.
  - **Clone is the default mode** (user, 2026-12-16; `DEFAULT_MODE`): live vMotion from VDS 8.0 to VDS 9.0 failed in
    their lab, and a cold clone hands no running port over. `vds_finding` is the one rule for switch versions, used
    at Stage (versions cached: `xvc_source_switches` at inventory read, `switch_version` per catalog portgroup) and at
    precheck (read live): older target switch = `mig_vds_downgrade` (block); powered-on + Move + versions differ =
    `mig_vds_live` (warn). Unread versions say nothing -- it is advice, the vMotion's own check still runs.
  - **Concurrency** (user, 2026-12-16): `xvc_parallel` 1-8 (default 4), `xvc_max_per_source_host` and
    `xvc_max_per_datastore` (default 2), all workspace settings. `Migrator._next_ready` picks the first queued VM whose
    legacy host (runtime read, cached; unread = no host limit) and target datastore are under their limits. Each landing
    stores `copy_min`/`gb_per_min`/`downtime_min` in its plan (`_measure`, once); `xvc.wave_estimate` is advice only.
  - **Hand-off is automatic and idempotent**: after a move (and after `verify`) every `mig_verified` VM without
    `handed_off_at` is read on the VCF vCenter alone, selected with its staged namespace/wave and staged into the
    queue; precheck and import are never started for it.
- Help links point at heading slugs of README.md / LAB-GUIDE.md (GitHub rule). Renaming a
  heading breaks them; `t_help_doc_anchors` and ui_stress `help` catch it. The guides ship
  inside the .pyz/.exe as `vcfaimport/web/docs/` (tools/build.py); new UI terms get a
  `GLOSSARY` entry and a `tip('key')`.

## Layout

| path | role |
|---|---|
| `vcfaimport/cli.py` | argparse commands; `_execute` drives precheck/run |
| `vcfaimport/engine.py` | orchestration: preflight, apply/poll loop, rollback, abandon |
| `vcfaimport/status.py` | reads operator status; `operator_status()` is the real vocabulary |
| `vcfaimport/state.py` | SQLite store, transitions, ledger, discovery cache |
| `vcfaimport/discovery.py` | filters, folder/portgroup maps, `stage()`, HTML picker |
| `vcfaimport/vcenter.py` | REST client: VM list, folder tree, NICs |
| `vcfaimport/render.py` | manifest builder + dependency-free YAML emitter |
| `vcfaimport/service.py` | logic shared by CLI and web: `Workspace`, `run_stage`, skip, previews, overview, triage (`KNOWN_ISSUES`), map coverage |
| `vcfaimport/web/server.py` | `serve`: stdlib HTTP server, token + Host checks, static assets via `pkgutil` (works in .pyz/.exe) |
| `vcfaimport/web/api.py` | JSON API; `ROUTES` table; cluster-touching actions start jobs, DB-only ones run inline |
| `vcfaimport/web/jobs.py` | background jobs: one at a time, own `Store`, log streamed + kept in `<workdir>/jobs/` |
| `vcfaimport/eligibility.py` | why a VM is held back: one record per VM and cause (`hold`), what each cause means and how to fix it, grouping for the console / CLI / discover log |
| `vcfaimport/readiness.py` | advisory pre-precheck rules over discovery facts: ready / warn / block |
| `vcfaimport/estimate.py` | batch-time median (measured or default) + parallel-limit simulation -> ETA |
| `vcfaimport/schedule.py` | change windows: states, due / missed, deadline |
| `vcfaimport/access.py` | users + roles (token hashes), approvals (request / decide / consume) |
| `vcfaimport/secrets_store.py` | opt-in saved vCenter credentials: Windows DPAPI / Linux `secret-tool`, never a custom cipher; `auth save`/`auth forget` |
| `vcfaimport/settings.py` | workspace settings overlay: `FIELDS` with ranges, `apply`, `update`, `describe` |
| `vcfaimport/notify.py` | Teams / Slack / webhook / email channels, `EVENTS`, retrying delivery |
| `vcfaimport/verify.py` | post-import checks: power, Tools, IP kept, ping, TCP ports |
| `vcfaimport/vijson.py` | minimal VI/JSON (vim25 over JSON, vCenter 8.0U1+) client: login, property reads, methods, tasks, FindByUuid, faults, redaction, thumbprints |
| `vcfaimport/xvc.py` | cross-vCenter vMotion: connect + pin, target catalog, placement, portgroup map, prechecks, `Migrator` (run, reconcile, post-check), status |
| `vcfaimport/web/static/` | the UI: `core.js` (templating, shell, job-log polling, shared actions), `fx.js` (theme engine, aurora, Migration Stream, palette, studio), `skins.js` (icon sets of the design-language skins), `views.js` (pages, and the Activity pane: Log + Timeline tabs), `gov.js` (Change control, Settings, badges, saved views), `help.js` (glossary + `?` tooltips, welcome tour, offline Markdown viewer for the guides), `app.css` (token design system) |
| `tools/web_demo.py` | the console against the fakes: `--keep ./webdemo` |
| `tools/ui_perf.py` | rendering cost in software compositing (a GPU-less jump box): traces Full vs Lite |
| `tools/ui_stress.py` | browser stress: injects a harness into the real UI, headless Chrome/Edge (`govern` runs in its own workspace) |
| `tools/fake_kubectl.py` | simulated kubectl + operator (emits the real condition vocabulary) |
| `tools/fake_vcenter.py` | simulated vCenter REST API; per-server inventory, profiles `vcf` (default) and `legacy` (vSphere 8, no WCP), target catalog endpoints |
| `tools/fake_vim.py` | the VI/JSON half of the fake: a `World` links a legacy and a VCF fake so a relocate moves the VM; strict spec checks; fault injection (`FAKE_VC_XVC_FAIL`, `FAKE_VC_XVC_ODD`) |
| `tools/demo.py` | full offline campaign; `--keep ./rehearsal` |
| `tools/build.py` | builds `dist/vcfa-import.pyz` (+ `.exe` on Windows with PyInstaller, icon from `make_icons`) |
| `tools/make_icons.py` | the app icon: one 64-unit geometry -> `static/appicon.svg`, `favicon.svg`, the exe's `.ico` |

## Build

```
python tools/build.py                 # dist/vcfa-import.pyz + native binary + installer (needs pyinstaller)
python tools/build.py --no-exe        # just the .pyz, stdlib only
python tools/build.py --no-installer  # skip the platform installer package
```

## Testing

```
python tests/run_tests.py --unit-only   # stdlib only, seconds
python tests/run_tests.py               # + e2e against the fakes (needs PyYAML), ~2 min
python tests/run_tests.py --slow        # + 1800-VM scale case
```

No pytest; tests are `@test`-decorated functions registered in the `UNIT` / `E2E`
lists at the bottom of `tests/run_tests.py`. `_Console` runs the web console
in-process on a free port for API tests; `--only=<text>` runs matching tests.
UI changes: run `python tools/ui_stress.py` (headless Chrome/Edge; drives the real
UI against the fakes) and add a scenario for new interactions. Add a test for any operator behaviour
learned from a real cluster — the fakes should model what was observed.
CI (`.github/workflows/build-linux.yml`) builds on Ubuntu 22.04 / Python 3.12, then runs
`--unit-only`; there is no lint or type-check step anywhere in the project — don't assume one.

## Operator facts observed on a real Supervisor (2026-09-18, VCF 9.1)

- Conditions: `ReadyForImport` / `ReadyForCommit` / `Complete`; `False` with reason
  `ObjectNotReady` while working; `True` when reached. `readyCount`, `readyOps`.
- A precheck-only batch ends at `ReadyForImport: True`; `Complete` never turns True.
- The operator creates a child `ImportOperation` named after the operation,
  owned by the batch (controller ownerRef), carrying the same conditions.
  Precheck-only batches create children too (2026-09-21). Two batches naming the
  same operation deadlock: the second can neither create the child nor adopt it,
  and reports `number of operations from status: 0 does not match number of
  operations from spec: N`. Operation names therefore carry a per-batch digest
  (`render.batch_discriminator`) — do not remove it.
- `subnetInfo` is `{apiGroup, kind (Subnet|SubnetSet), name}` — no namespace. In a
  VPC-backed namespace the `Subnet` lives in the VPC's own namespace and is referenced
  by plain name. Precheck **does not validate** the subnet reference.
- **Children speak a different condition vocabulary than batches** (2026-09-23). A
  batch's completion condition is `Complete`; a child's is `Completed`. A child states
  its precheck verdict as `PrecheckSucceeded` (batches have no equivalent and signal a
  pass with `ReadyForImport: True`); a precheck-only child carries that condition alone.
  A finished import child also carries `VirtualMachineCreated`, `VirtualMachineReady`,
  `VirtualMachineReadyForImport`, `NetworkBackingReady`, `GuestCustomization`,
  `VirtualMachineSetManagedBySucceeded`, plus `completionTime`, `stateTransitions` and
  `taskMonitor` in `status`. Child status wins over the batch, so reading only the batch
  spelling left committed VMs stuck at `awaiting_commit` and failed prechecks reading as
  "still running" until the 90-minute batch timeout. See `COMPLETE_CONDITIONS` /
  `COND_PRECHECK_OK` in `status.py` — do not collapse them back to the batch names.
- **Precheck passes a VM with an ISO connected** (2026-09-25): a guest mid-install
  got `PrecheckSucceeded=True`. Tools read `RUNNING` too -- the Ubuntu installer
  runs open-vm-tools -- so Tools status cannot detect an unfinished install.
  Readiness grades `iso_connected` as block for this reason.
- **Under `commitAction: Wait`, the operator set `Completed: True` with no commit**
  (2026-09-25): `ReadyForCommit` at 17:15:37, `Completed` at 17:16:05, the gate never
  patched. Either Wait is not honoured in this build or `Completed` does not mean
  committed under Wait -- unresolved. The run stops polling at the gate, so the tool
  read "awaiting commit" for days; `commit` now re-reads the batch before patching
  and follows it to the end.
- A batch `status` may also carry `operationPlacements` (seen 2026-09-23; unparsed).
- **Every ImportOperation holds a `StoragePolicyReservation`** (cns.vmware.com) the size of
  its VM's disks, owned by the child -- precheck-only children included -- until its batch is
  deleted (2026-10-01). Committed and rolled-back imports release theirs. Old precheck batches
  held 426 GiB of a 250 GiB namespace limit; the quota webhook then denied the next import's
  reservation and its children sat at `VirtualMachineReadyForImport: False
  (VirtualMachineRelocateFailure) waiting for placement results from importoperationbatch` with the
  batch at `ObjectNotReady` -- the quota error is only in the operator's log. Deleting the precheck
  batches let the import proceed within seconds. So finished precheck batches are deleted
  (`Engine._release_precheck`), and a running child's blocking condition is surfaced
  (`status._blocking_condition`).
- **A VirtualMachine deleted mid-import** (2026-10-01): the child keeps `ReadyForCommit: True`
  and adds `VirtualMachineCreated: False (VMCRNotFoundPostCreation) VM CR was created but not
  found`; the batch never reaches `Complete`, and a commit changes nothing for that VM. The vCenter
  VM stays in the namespace's folder. Read as failed after 2 minutes (`status._fatal_condition`).
- **`rollbackAction` is refused once a batch is committed**: the webhook answers
  `rollbackAction: Invalid value: "Immediate": field is immutable`. Whether a batch *created*
  with `commitAction: Auto` refuses it too is not known, so `rollback` explains the error rather
  than refusing up front. Deleting a committed batch (finalizer included) left its imported
  VMs alone: they carry no ownerReferences to the batch or its children.
- Not yet observed: the per-op lists for failed/completed/rolled-back operations, the
  target VM resource name field. `status.py` tries several spellings; confirm when seen.
- A wedged `systemd-resolved` on a Supervisor CP node showed up as
  `lookup <vcenter> on 127.0.0.53:53: i/o timeout` in the condition message.

## Cross-vCenter facts to confirm (nothing below has been seen on a real vCenter yet)

Phase 1 was built with no lab: `tools/fake_vim.py` models each of these as an assumption. Confirm each on
the lab (8.0U1+ source, VCF 9 target, separate SSO), fix the fake where reality differs, add a test.
1. VI/JSON path `/sdk/vim25/8.0.1.0/<Type>/<moId>/<prop|Method>` is accepted by both vCenters.
2. `SessionManager.Login` returns the session id in the `vmware-api-session-id` response header.
3. A property GET returns the bare value; a moref is `{"_typeName": "ManagedObjectReference", "type", "value"}`;
   a fault is a non-2xx answer whose body is the fault object (`_typeName`, `faultMessage`).
4. A NIC device read from `config.hardware.device` can be posted back in a `deviceChange` edit with only
   its `backing` replaced (`VirtualEthernetCardDistributedVirtualPortBackingInfo{port{switchUuid, portgroupKey}}`).
5. `ServiceLocator.sslThumbprint` takes the SHA-1 colon form (or does it want SHA-256?).
6. `CheckRelocate_Task` on an 8.x source honours `spec.service` (cross-vCenter) and its result is
   `[CheckResult{error[], warning[]}]`.
7. A REST storage policy id equals the vim `profileId` the relocate spec takes.
8. A move that fails before switchover leaves the VM registered (and running) on the source.
9. Instance UUID and MACs survive the move, and `FindByUuid(instanceUuid=true)` finds the VM on the
   target as soon as the task succeeds.
10. `GET /api/vcenter/vm/{vm}` carries `identity.instance_uuid`.
11. `POST /api/vcenter/storage/policies/{policy}?action=check-compatibility` exists with that body/answer.
12. `pool` is required and `host` optional when the destination cluster has DRS on.
13. How long SPBM compliance reads OUT_OF_DATE/UNKNOWN after a move (sets `xvc_compliance_retries`).
14. Whether a VM moved this way passes the Mobility Operator's import precheck like a native one.
15. `recentTask` lists finished tasks too (the tool reads each task's state before calling a VM busy).
16. Clone mode: `CloneVM_Task(folder, name, spec)` across vCenters takes `spec.location.service` like a relocate, and
    `folder` is the *target* folder; `CheckClone_Task` honours it too.
17. A clone may keep its original's MACs (`addressType: manual`, same `macAddress`) even outside the manual-MAC
    range 00:50:56:00-3F -- vCenter may refuse generated-range MACs as manual ones.
18. `ShutdownGuest` returns at once and the guest powers off later; `extraConfig` set in the clone spec survives
    onto the clone (`vcfa.xvc.source`, how a clone is found again after a crash).

## Lab environment (fill in)

- Supervisor kubectl context: `Supervisor`
- Tenant namespace: `migration-testing-ns-kcvm5` (VPC `default-homelab`, VPC namespace `testing-vpc-k826r`)
- Subnet (VLAN extension, 10.10.11.0/24): `migration-testing`
- Lab VM: `ubuntu-2` (`vm-3064`), folder `Migration/Wave1`
- Jump box runs the `.pyz`; the lab workspace is `vcfa-lab/` (gitignored)

## Backlog

- `adopt --batch NAME`: take over a batch the tool did not create.
- `abandon` should delete the batch's `ImportOperation` children and wait for them.
- Refuse to apply when the cluster already has an `ImportOperation` for the same vmID
  (still worth having for batches the tool did not create).
- Preflight: warn when two lab workspaces (two `run/state.db`) target the same namespace.
