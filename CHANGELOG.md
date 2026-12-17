# Changelog

## Unreleased

## 0.2.0 (2026-12-17)

### Added

- Add the `scenario` action step and the `hyprvm scenario` command. A scenario is a Python file that drives the VM and records checks. A failed check does not stop the run.
- Run the `pre_build` and `hook` hooks in a project with no home (`--no-home`, or `--config` with a flake that has no home).
- Add the `[app]` table of `hyprvm.toml`. hyprvm builds the app package on the host, links it in the guest, and runs `restart` on `push`.
- Add pointer input: the `pointer` action and the `move`, `click`, and `scroll` commands.
- Add `HYPRVM_SCRATCH`. It replaces `/dev/shm` as the scratch root.
- List a state file that does not load as an unreadable VM in `status`. `reap` removes it.

### Changed

- **Breaking:** hyprvm reads only Lua configs. `--config` takes a directory with `main.lua` or `hyprland.lua`. A `.conf` file fails on the host with exit code 1.
- **Breaking:** hyprvm needs Hyprland 0.57 or newer.
- **Breaking:** the guest starts Hyprland with `start-hyprland`. After a compositor crash, the watchdog starts Hyprland again in safe mode.
- **Breaking:** hyprvm does not read the state files of older versions. It lists them as unreadable VMs.
- **Breaking:** the VM lock rules changed. A VM name has one lock. A VM with no lock file has no holder, so `reap` removes it unless its QEMU or its owner lives. A second VM with a name in use fails with "already starting or running".
- Run the crash probe after a failed scenario or assert step. A crash gives exit code 7.

Upgrade note: run `hyprvm down --all` with the old version before you upgrade.

### Fixed

- Keep `reap` from deleting the scratch of a VM that is still booting.
- Make `probe_crash` see a Hyprland that restarted during its retries.

## 0.1.1 (2026-12-16)

- Set `mainProgram` so `nix run` starts `hyprvm`.

## 0.1.0 (2026-12-16)

- Add the hyprvm CLI: up, push, shot, keys, down, status, reap, tour, gate, imgdiff, run. Ported from the minix ricing VM harness.
