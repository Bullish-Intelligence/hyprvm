# hyprvm

hyprvm boots a Hyprland config in a throwaway NixOS virtual machine (VM). You push a new config, press keys, and take screenshots. The VM stays warm, so each change costs about one second.

Use it to try a Hyprland rice without risk to your own session. It also runs scripted tours (MP4 and PNG) and gates (steps with assertions).

## How it works

1. hyprvm builds a small NixOS VM image from your `nixpkgs` pin. The image holds Hyprland, kitty, grim, and wf-recorder. A guest module of your project can add more.
2. hyprvm builds your Home Manager activation without activating it. The guest sees the host `/nix/store`, so the apps of your home are on the guest `PATH`.
3. QEMU runs headless. Hyprland is the only compositor in the guest and uses a virtio-gpu output.
4. Host and guest share one directory over 9p (`/mnt/host`). `push` writes the config there and runs `hyprctl reload`.
5. QMP (the QEMU control socket) takes screenshots and sends keys. One ssh connection per VM carries the `hyprctl` calls.

## Install and run

Nix is required. Run it with Nix. Replace `vX.Y.Z` with a release tag:

```sh
nix run 'git+ssh://git@github.com/Bullish-Intelligence/hyprvm?ref=refs/tags/vX.Y.Z' -- --help
```

Or install it with Python 3.14:

```sh
uv tool install .          # or: uv run hyprvm ...
hyprvm --help
```

QEMU comes from the VM runner that Nix builds. KVM (`/dev/kvm`) makes the VM fast.

## The fast loop

```sh
hyprvm up --flake ~/dotfiles          # build once, boot, about 20 s when the image is cached
hyprvm push --config my.conf          # under 1 s; a Lua directory also works
hyprvm keys super+t                   # press a key combo in the guest
hyprvm keys --type "hello"            # type text (US layout)
hyprvm shot                           # print the path of a PNG
hyprvm down
```

* `up` takes `--flake PATH` (default: the current directory). It builds `homeConfigurations.<attr>` of that flake. `--home-attr` picks the attribute. Without it hyprvm uses the only home, or the home named like `$USER`.
* `up --config PATH` boots a `hyprland.conf` file or a Lua directory (with `main.lua`) instead of the config of the home. The home still supplies the apps. Add `--no-home` to skip the home build.
* `push` reuses the home of `up`. Add `--rebuild` to build it again. `--overlay DIR` copies files over the staged Lua config.
* `shot [PATH]` writes a PNG to PATH (a `.png` file or a directory). Without PATH it writes to `~/.local/state/hyprvm/shots/`. It prints the path and fails on a blank frame (`--no-check` turns this off).
* `shot --actions FILE` runs an action list (JSON, or Python with `ACTIONS = [...]`) and takes one shot per action.
* `keys COMBO...` sends combos in order, for example `super+shift+h ctrl+w`. Names `super`, `ctrl`, `alt`, `shift`, `enter`, `space`, `esc`, `tab`, and arrows are mapped. Other names are QEMU key codes (`f2`, `pgup`).
* `status` lists VMs. `down` stops one (`--all` stops all). `reap` removes dead VMs and leftover scratch.
* Name a VM with `--name` to run more than one.
* `imgdiff A.png B.png` prints the mean difference and the percent of changed pixels.
* `run` boots one or more VMs (`--parallel N`), runs an action list, and shuts them down. `--config a.conf,b.conf` pushes each config in turn.

Settings of the VM: `--resolution WxH` (default 1280x800), `--scale`, `--gpu soft|virgl`, `--mem MB`, `--cores N`.

Hyprland reads the config again on `hyprctl reload`, but it does not run `exec-once` again. Start apps with an action `run` item.

### The nixpkgs pin

The VM uses the same nixpkgs as your flake. hyprvm reads `flake.lock`: the root input `nixpkgs` (also when it follows another input), or else the `nixpkgs` input of the root input named in `[defaults] nixpkgs_from`. Pass `--nixpkgs REV` (or a flake reference) to override it.

## Tour

A tour is a JSON file with `steps` (actions) and optional `fixtures` (files relative to the flake root, copied to `/mnt/host/tour-files`). A step with `checkpoint` saves `<checkpoint>.png`. An optional `vm` object sets `resolution`, `scale`, `cores`, and `mem`.

```sh
hyprvm tour --tour binds --flake ~/dotfiles
```

`--tour` takes a file, or a name in the `tours` directory of `hyprvm.toml`. The result goes to `~/.local/state/hyprvm/runs/tour-<time>/`: `tour.mp4`, the PNG files, `run.json`, and `manifest.json`. `--no-record` skips the video. The tour needs `ffmpeg`. If none is on the `PATH`, hyprvm builds `ffmpeg-full` from your nixpkgs.

## Gate

A gate is a JSON spec: one throwaway VM, a list of variants, and for each variant a list of steps with assertions.

```sh
hyprvm gate gates/h0.json
hyprvm gate --all --parallel 4
hyprvm gate --all --update-baselines
```

* A variant has `config: {src, overlay, post_lua, files}`. `src` is a Lua directory under the `assets` path, or `home` (the built home). `files` copies host files to `/mnt/host/files/<name>`.
* A spec may set `vars: {name: value}` (passed to the hooks as `HYPRVM_VAR_<name>`) and `resolution`.
* A host gate (`"type": "host"`) runs host commands without a VM.
* Assertion kinds: `configerrors`, `getoption`, `layer`, `no_client`, `hypr_alive`, `repl`, `guest_file`, `file_exists`, `cmd`, `any`, `pixel`, `baseline`. A plugin can add kinds (see `[paths] plugin`).
* `getoption` with `equals_lua` or `matches_lua`, and `pixel` with `color_from`, run `luajit` (with `cjson`) in the guest. Put it in a guest module.
* A baseline compares a screenshot with `<baselines>/<scene>.png`.
* The exit code of `gate` is the lowest code that names the root cause (see Exit codes).

## Actions

An action is a JSON object. The keys are: `name`, `dispatch`, `run` (shell strings or `{cmd, background}`), `input` (`{keys}`, `{type}`, `{sleep_ms}`), `wait` (conditions: `clients`, `layer`, `client`, `activewindow_changed`, `active`, `hypr_ready`, `{cmd}`), `render_ms`, `reload`, `restart_hyprland`, `sleep_ms`, `visible`, `repeat` with `do`, `assert`, and `shot`. After each step hyprvm checks that the compositor is alive.

## hyprvm.toml

The file is optional. It sits at the root of the target flake. Paths are relative to the file. An unknown key is an error.

```toml
[defaults]
resolution = "1280x800"     # WxH
scale = 1.0
gpu = "soft"                # soft | virgl
mem = 2560                  # MB
cores = 2
home_attr = "me"            # the home configuration; default: detect
nixpkgs_from = "minix"      # root input that holds the nixpkgs pin, when `nixpkgs` is not a root input

[guest]
modules = ["nix/guest.nix"]            # NixOS modules imported into the guest
watch = ["assets/seeds"]               # files that a module reads; a change rebuilds the image
substituters = ["https://x.cachix.org"]
trusted_public_keys = ["x.cachix.org-1:..."]

[guest.inputs]                         # extra flake inputs of the image; modules get them as `inputs`
tool = "github:owner/tool/v1.0.0"

[guest.logs]                           # extra guest logs, pulled into <run>/logs/
"app.log" = 'cat "$HOME/.local/state/app.log"'

[stage]
home_dirs = [".config/kitty"]          # directories of home-files that reach the guest
rewrite_host_home = true               # replace /home/<host user> with the guest home in those files
hook = "python3 scripts/stage.py"      # runs after staging
pre_build = "python3 scripts/pre.py"   # runs before the home build

[paths]
tours = "tours"
gates = "gates"
assets = "."                           # base of `src`, `overlay`, `files`, and `schema` in gate specs; default: parent of gates
baselines = "baselines"                # default: <assets>/baselines
plugin = "gate_asserts.py"             # extra assertion kinds
```

A guest module is a normal NixOS module. It gets the arguments `pkgs`, `lib`, `inputs`, and `guestUser`. The guest user is `ric`.

### The stage

For each `up`, `push`, and gate variant, hyprvm builds a stage in a temporary directory:

* `hypr/`: the Lua config (or `hyprland.conf`). hyprvm adds the VM monitor override.
* `home/<rel>`: the `home_dirs` of the built home. In the guest, `.config/<x>` links to the share. If the guest already has a real `~/.config/<x>`, hyprvm links the entries into it. `.local/share/<x>` is copied to the guest disk, because many small reads over 9p are slow. A `.unpack.tar` in such a directory is unpacked after the copy. A `.sync-key` file skips the copy when the key is the same.
* `files/`: extra files at `/mnt/host/files`.
* `setup.sh`: a shell snippet that runs in the guest after the links.

### Hooks

Both hooks run through `sh -c` in the flake root. A non-zero exit stops the command.

* `pre_build` runs before the home build. If its last output line is a directory, hyprvm builds the home from there (use this to build from a scratch tree).
* `hook` runs when the stage has the config and the home files. It may edit the stage.

Environment of the hooks: `HYPRVM_ROOT`, `HYPRVM_FLAKE`, `HYPRVM_RESOLUTION`, `HYPRVM_SCALE`, `HYPRVM_GUEST_USER`, `HYPRVM_GUEST_HOME`, `HYPRVM_CACHE`, and `HYPRVM_VAR_<name>` for each `--var name=value`. The stage hook also gets `HYPRVM_STAGE`, `HYPRVM_ACTIVATION`, and `HYPRVM_PATH_BIN`.

### Assertion plugin

The plugin is a Python file with `ASSERTS = {"kind": fn}`. `fn(a, guest, ctx)` returns `(ok, actual, warning)`. `a` is the assertion dict, `guest` runs commands in the guest (`guest.run_rc(cmd)`), and `ctx` has `assets_dir`, `env` (a guest shell prefix), and `log_fh`.

## State

* `~/.local/state/hyprvm/id_ed25519`: the ssh key of the VMs.
* `~/.local/state/hyprvm/vms/<name>/state.json`: one file per live VM.
* `~/.local/state/hyprvm/runs/<run>/`: logs, screenshots, and `manifest.json` of each command.
* `~/.cache/hyprvm/`: VM image workspaces and the runner cache.
* `/dev/shm/hyprvm-<name>/`: disk overlay, sockets, and the 9p share of a VM.

Press Ctrl-C during `run`, `tour`, or `gate` to stop the VMs. `up` VMs stay until `down`.

## Exit codes

| Code | Meaning |
| --- | --- |
| 0 | ok |
| 1 | usage or setup (bad arguments, build failure, rejected dispatch) |
| 2 | VM boot or ssh failure |
| 3 | config error (`configerrors` is not empty) |
| 4 | assertion failed |
| 5 | readiness timeout |
| 6 | blank or invisible screenshot |
| 7 | compositor crash |
| 8 | internal error |

## Development

The project uses the `template-py` devenv module. The shell, the Testee tasks, and the flake outputs come from the pinned template release.

```sh
devenv shell          # enter the environment (Python 3.14)
testee verify         # check:lint, check:format, check:types, test:full
```

The unit tests need no VM.

## Author

Bullish-Intelligence <242310653+Bullish-Intelligence@users.noreply.github.com>
