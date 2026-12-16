# Changelog

Reconstructed retroactively from git history on 2026-11-26; `__version__` had stayed
at `1.1.1` since the first commit despite ~80 commits of subsequent work. Versions
below are grouped by date/theme rather than one bump per merged branch. Historical
versions are tagged on the commit where that milestone's work completed; checking
out an old tag still reports whatever `--version` said at that commit (the in-code
version only starts moving with the 2.4.0 commit).

## [Unreleased] - feature/cross-vcenter-vmotion
### Added
- A legacy vSphere 8.0U1+ vCenter as a second source inside the six stages: connect and read it on
  Discover, select its VMs, give them a landing spot (destination namespace first), portgroups and a
  wave on Map & Stage, move or clone them per wave on Execute, then import them like any other VM.
- Clone mode (the default): the original is shut down, cold-copied with the same MACs and kept powered
  off; failures power it back on. Concurrent moves with per-host and per-datastore limits, measured
  throughput and wave estimates. A sixth stage, Validate.
### Changed
- Terms of use: version 2.4.0 (was 1.0), to match the tool. The text is otherwise unchanged; everyone
  accepts again once.

## [2.4.0] - 2026-11-26
### Added
- Block a shared subnet that hasn't been attached to its target namespace.
- Let discovery skip phases independently, add a `--profile refresh` preset, and
  save vCenter credentials.

## [2.3.0] - 2026-11-17 to 2026-11-20
### Added
- Enforce storage-policy compliance against the namespace; make rollback failures
  recoverable.
- Let Map & Stage move queued VMs once their storage policy clears.
- Replace the floating log dock and Activity page with a static Activity pane.
- Explain every held-back VM; read namespaces, subnets and policies on their own.
- Show each VM's storage-policy verdict on Select VMs, disk by disk.
- Add disk, device and quota checks; explain the usual storage failures.
- Show which filters are narrowing Select VMs, and let any of them be cleared.
- Demo mode: fail about 5% of imports with storage and virtual-disk causes.
### Fixed
- Fix ui_stress for the namespace-aware storage-policy gate.

## [2.2.0] - 2026-11-16
### Added
- Autodiscover namespaces and NSX subnets from vCenter in the discover phase.
### Docs
- Add incident write-up: rollback stuck on CNS unregister.

## [2.1.1] - 2026-11-10
### Fixed
- Remove duplicated password sign-in section from README.
- Fix demo.py cfg.toml kubectl path quoting.

## [2.1.0] - 2026-11-09
### Added
- Add self-sufficient installer packages for Windows and Linux.
- Add name and password sign-in to the web console.
### Fixed
- Fix executable bit on the Linux installer scripts.

## [2.0.0] - 2026-10-07
### Changed
- **Breaking:** require accepting the terms of use before anything runs (CLI and
  web console both gate on it now); add licences.

## [1.5.0] - 2026-10-05 to 2026-10-07
### Added
- Stage new VMs into the next wave, and say so plainly on Map & Stage.
- Activity: say what it is doing right now, and why it may be stuck.
- Clean up finished waves; reset a campaign and archive the old one.
- Flag map entries that match no discovered VM; init writes header-only maps.

## [1.4.1] - 2026-10-02
### Added
- Name waves and keep notes on them, e.g. the tenant each one moves to.
- Fail a VM whose VirtualMachine was deleted mid-import; explain refused rollbacks.

## [1.4.0] - 2026-10-01
### Added
- Switch Execute to Import automatically once a precheck passes every VM.
- Remove VMs gone from vCenter on re-discovery; report renames and moves.
- Release precheck storage, surface stalls, and stop stale prechecks importing.

## [1.3.0] - 2026-09-28
### Changed
- Redesign the console around a vertical flow through the five stages.
### Added
- Add the app icon to the console and the Windows build.

## [1.2.1] - 2026-09-25
### Added
- Add dropdown menus for subnet and portgroup.
- Add VMware Modern and vCenter Classic design-language themes.
### Fixed
- Block VMs with a CD-ROM attached instead of just warning.
- Fix restart on the same port after stopping the hosting website.

## [1.2.0] - 2026-09-24
### Added
- Add a GUI (117-point stress test passed on it).
- Custom animations and theming.
- Tooltips and a tutorial.
- Namespace suggestions, namespace-conflict warnings, Ubuntu jump-box support.
- Change-control and verification related features.
### Fixed
- Fix duplicate instance bug.
- Fix post-verification ping handling.
### Changed
- Make the chaos stress test deterministic.

## [1.1.2] - 2026-09-23
### Changed
- Update LAB-GUIDE.md and README.md with new instructions and information.
### Fixed
- Fix child-name collisions and child condition vocabulary.

## [1.1.1] - 2026-09-18
- Initial release: bulk VM import into VCF Automation namespaces.
