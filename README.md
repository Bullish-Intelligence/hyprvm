# hyprvm

hyprvm boots a Hyprland config in a throwaway NixOS virtual machine (VM). You push a new config, press keys, and take screenshots. The VM stays warm, so each change costs about one second.

Use it to try a Hyprland rice without risk to your own session. It also runs scripted tours (MP4 and PNG) and gates (steps with assertions).

hyprvm needs Hyprland 0.57 or newer with a Lua config.

## How it works

1. hyprvm builds a small NixOS VM image from your `nixpkgs` pin. The image holds Hyprland, kitty, grim, and wf-recorder. A guest module of your project can add more.
2. hyprvm builds your Home Manager activation without activating it. The guest sees the host `/nix/store`, so the apps of your home are on the guest `PATH`.
3. QEMU runs headless. Hyprland is the only compositor in the guest and uses a virtio-gpu output. The guest starts it with `start-hyprland`, as Hyprland expects. If Hyprland crashes, `start-hyprland` starts it again in safe mode (without your config). hyprvm sees the new instance signature and reports a crash (exit code 7).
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
hyprvm push --config hypr             # under 1 s; a Lua directory (main.lua or hyprland.lua)
hyprvm keys super+t                   # press a key combo in the guest
hyprvm keys --type "hello"            # type text (US layout)
hyprvm click 300 200                  # move the mouse and click (logical pixels)
hyprvm shot                           # print the path of a PNG
hyprvm down
```

* `up` takes `--flake PATH` (default: the current directory). It builds `homeConfigurations.<attr>` of that flake. `--home-attr` picks the attribute. Without it hyprvm uses the only home, or the home named like `$USER`.
* `up --config PATH` boots a Lua config directory instead of the config of the home. The directory needs `main.lua` or `hyprland.lua`. The home still supplies the apps. Add `--no-home` to skip the home build.
* `--config` is optional in a project whose `hyprvm.toml` sets `[paths] hypr`. `up`, `push`, `tour`, `run`, and `gate` then use that directory. `--config` still wins. See [hyprvm.toml](#hyprvmtoml).
* hyprvm checks the config on the host. A `--config` that is not a directory with a Lua entry file, or a home with no `hypr/main.lua` or `hypr/hyprland.lua`, fails with exit code 1 before any build or boot.
* `push` reuses the home of `up`. Add `--rebuild` to build it again. `--overlay DIR` copies files over the staged Lua config.
* `push` also builds and swaps the app when `hyprvm.toml` has an `[app]` table. Add `--no-app` to skip it (see "The app").
* `shot [PATH]` writes a PNG to PATH (a `.png` file or a directory). Without PATH it writes to `~/.local/state/hyprvm/shots/`. It prints the path and fails on a blank frame (`--no-check` turns this off).
* `shot --actions FILE` runs an action list (JSON, or Python with `ACTIONS = [...]`) and takes one shot per action.
* `keys COMBO...` sends combos in order, for example `super+shift+h ctrl+w`. Names `super`, `ctrl`, `alt`, `shift`, `enter`, `space`, `esc`, `tab`, and arrows are mapped. Other names are QEMU key codes (`f2`, `pgup`).
* `exec [--name VM] [--root] [--timeout S] -- CMD...` runs a shell command in a running VM. See [Run a command](#run-a-command).
* `scenario FILE` runs a Python scenario against the running VM (see Scenario).
* `move X Y` moves the pointer. `click X Y` moves and clicks (`--button left|right|middle`, `--double`). `scroll N` turns the wheel: a negative `N` scrolls up, a positive `N` scrolls down (`--at X Y` moves first). Run `hyprvm scroll -3` as is: the command accepts a negative number. See [Pointer input](#pointer-input).
* `status` lists VMs. `down` stops one (`--all` stops all). `reap` removes dead VMs and leftover scratch.
* hyprvm reads only the state files of its own version. A state file that does not load (bad JSON, an unknown field, or a missing field) makes an unreadable VM. `status` lists it as `UNREADABLE` with the path of the file. `reap` removes it and its scratch when no live process holds the name. `down` and the other commands refuse it and name the file.
* Name a VM with `--name` to run more than one. A name has one owner: a second `up`, `tour`, or `gate` with the same name fails with "already starting or running".
* `reap` never removes a VM that is still booting. Each VM holds a lock (`~/.local/state/hyprvm/vms/.<name>.lock`) from the claim of its name until it is up or torn down. The OS drops the lock when the process dies, so `reap` still removes the VM of a crashed `up`. A VM with no lock file has no holder: `reap` removes it unless its QEMU or its owner lives.
* `imgdiff A.png B.png` prints the mean difference and the percent of changed pixels.
* `run` boots one or more VMs (`--parallel N`), runs an action list, and shuts them down. `--config a,b` (Lua directories) pushes each config in turn.

Settings of the VM: `--resolution WxH` (default 1280x800), `--scale`, `--gpu soft|virgl`, `--mem MB`, `--cores N`.

Hyprland reads the config again on `hyprctl reload`, but it does not run `exec-once` again. Start apps with an action `run` item.

### Run a command

`exec` runs a shell command in a running VM. It replaces a hand-made ssh call with the key and port of `state.json`.

```sh
hyprvm exec --name dev -- hyprctl -j monitors
hyprvm exec --name dev --root -- id -u        # prints 0
hyprvm exec --name dev -- 'pgrep -a kitty | head -1'
```

* Put `--` before the command. Several words are one command: hyprvm quotes each word. One word is a shell string, so a pipe or `&&` works.
* The command runs as the guest user, with the same Wayland and Hyprland environment as `g.run` of a scenario. `--root` runs it through `sudo -n`.
* hyprvm prints stdout and stderr as they arrive. `exec` exits with the exit code of the command.
* `--timeout S` (default 60) stops the ssh client after S seconds. `exec` then exits with 124. A remote command that ignores SIGPIPE can keep running in the guest.
* hyprvm runs ssh with `-F /dev/null`, so it never reads the ssh config of the host. This works in a sandbox such as a Testee task, where ssh rejects the system config with "Bad owner or permissions".
* An ssh failure, or a guest that does not answer, exits with 2. A command that exits 255 also gives 2, because ssh uses 255 for its own errors.
* `exec` writes no run folder and no manifest.

### The app

Use the `[app]` table to test an app while you develop it. The app is a package of your project flake, for example a Flet app. hyprvm builds it on the host, so the guest sees it in the shared `/nix/store`.

```toml
[app]
package = ".#default"
link = "/run/hyprvm/app"     # default
restart = "pkill -x myapp; setsid /run/hyprvm/app/bin/myapp >/dev/null 2>&1 &"
```

```sh
hyprvm up --no-home --config hypr             # builds the app, links it, boots; Hyprland starts the app
# edit the app source
hyprvm push --config hypr                     # builds again, swaps the link, runs `restart`
hyprvm push --config hypr --no-app            # reload the config only
```

* A project with no home needs a config directory on each `up` and `push`. Set `[paths] hypr` in `hyprvm.toml` to give it once (see [hyprvm.toml](#hyprvmtoml)).
* `up`, `push`, `tour`, `run`, and `gate` build the package with `nix build` in the flake root. A failed build stops the command with exit code 1. The log of the run holds the store path (`APP: store path ...`).
* hyprvm then runs `sudo ln -sfn <store path> <link>` in the guest. It does this in the login shell, before Hyprland starts. A Hyprland config can use `<link>/bin/myapp` in `exec-once` and in rules. It sees the new build after each boot, and after each `push` (the link changes while the VM runs).
* At boot, hyprvm does not run `restart`. The Hyprland config starts the app (an exec rule, so that Hyprland can match the window to the process by its process ID).
* `restart` runs on `push` only (and on the second and later variants of a gate), after the link and the reload. It runs in the guest, as the guest user, with the Wayland and Hyprland environment (`WAYLAND_DISPLAY`, `HYPRLAND_INSTANCE_SIGNATURE`, `XDG_RUNTIME_DIR`). The command must stop the old copy of the app and start a new one.
* `restart` must detach the app (`setsid app >/dev/null 2>&1 &`). Otherwise the command waits for the app, and hyprvm stops it after 60 s with an error. A non-zero exit status stops the command with exit code 1. The log of the run holds the output of the command.
* A TOML basic string (`"..."`) reads a backslash as an escape. A `restart` with a backslash, for example in a regular expression, needs a literal string: `restart = '''pkill -f "my\.app"; setsid ...'''`.
* `pkill -f PATTERN` inside `restart` also matches the shell that runs `restart`, because that shell holds the pattern in its command line. The shell kills itself. Write one character of the pattern in brackets: `pkill -f "[m]yapp"`.
* Without `restart`, hyprvm swaps the link and does nothing else.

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
* A spec may set `vars: {name: value}` (passed to the hooks as `HYPRVM_VAR_<name>`, and to each scenario step in `g.vars`) and `resolution`.
* A host gate (`"type": "host"`) runs host commands without a VM.
* Assertion kinds: `configerrors`, `getoption`, `layer`, `no_client`, `hypr_alive`, `repl`, `guest_file`, `file_exists`, `cmd`, `any`, `pixel`, `baseline`. A plugin can add kinds (see `[paths] plugin`).
* `getoption` with `equals_lua` or `matches_lua`, and `pixel` with `color_from`, run `luajit` (with `cjson`) in the guest. Put it in a guest module.
* A baseline compares a screenshot with `<baselines>/<scene>.png`.
* The exit code of `gate` is the lowest code that names the root cause (see Exit codes).

## Actions

An action is a JSON object. The keys are: `name`, `dispatch`, `run` (shell strings or `{cmd, background}`), `input` (`{keys}`, `{type}`, `{sleep_ms}`), `pointer` (a list of mouse items, see [Pointer input](#pointer-input)), `wait` (conditions: `clients`, `layer`, `client`, `activewindow_changed`, `active`, `hypr_ready`, `{cmd}`; see [Wait conditions](#wait-conditions)), `render_ms`, `reload`, `restart_hyprland`, `sleep_ms`, `visible`, `repeat` with `do`, `scenario` (with `function` and `vars`), `assert`, and `shot`. After each step hyprvm checks that the compositor is alive.

The `scenario` key runs a Python file (see Scenario). It runs after `dispatch`, `run`, `input`, and `wait`, and before `assert`.

### Wait conditions

`wait` is one condition (an object) or a list of conditions. Each condition has one or more kinds, with option keys next to them. hyprvm checks the shape on the host, before it boots a VM. A wrong value type or an unknown key fails with exit code 1 and names the key.

| Kind | Value | Option keys |
|---|---|---|
| `clients` | `{"class": "kitty", "count": 2}`: `class` is required. `count` (default 1), `workspace`, `titled`, `exact`. | none |
| `layer` | A part of a layer namespace (string). | `exclude` (string), `absent` (bool) |
| `client` | A part of a window class (string). | `absent` (bool) |
| `activewindow_changed` | `true` | none |
| `active` | `{"floating": true, "workspace": 2, "class": "kitty", "x_min": 100}`. Keys: `floating`, `workspace`, `class`, `x`, `y`, `w`, `h`. `x`, `y`, `w`, `h` also take `_min` and `_max`. | none |
| `hypr_ready` | `true` | none |
| `cmd` | A guest shell command. The condition holds when it exits 0. | `stdout_contains` (string) |

Every condition also takes `timeout_s` (a positive number, default 20).

### Pointer input

QEMU has an absolute pointer (virtio tablet). Hyprland sees real mouse events. Use it to click a tab, hover an icon, or scroll a list.

Positions are **logical pixels**: the unit of `hyprctl cursorpos` and `hyprctl clients`. At scale 1 a logical pixel is a physical pixel. At scale 2 the output 1280x800 has 640x400 logical pixels. Hyprland can change a fractional scale (for example 1.5 becomes 1.6 on 1280x800). So hyprvm asks `hyprctl monitors` for the real scale. A position outside the screen is a usage error: it fails with exit code 1 and a message that names the screen size.

Each item of a `pointer` list has one verb. Items run in order.

| Item | Meaning |
|---|---|
| `{"move": [x, y]}` | Move the pointer (hover). |
| `{"click": [x, y], "button": "left"}` | Move, then press and release. `button` is `left` (default), `right`, or `middle`. `"click": true` clicks where the pointer is. |
| `{"double": [x, y]}` | Two clicks. Takes `button` too. |
| `{"down": "left", "at": [x, y]}` | Press a button and hold it. `at` moves first. |
| `{"up": "left"}` | Release a button. Use `down`, `move`, and `up` to drag. |
| `{"scroll": -3, "at": [x, y]}` | Turn the wheel 3 steps up. A positive number scrolls down. `at` moves first. |
| `{"sleep_ms": 200}` | Wait. |

Options: `hold_ms` (how long a click holds the button, default 60) and `gap_ms` (pause after the item, default 150).

```json
{"name": "open-tab", "pointer": [{"click": [40, 120]}, {"scroll": 3, "at": [400, 300]}]}
```

A `pointer` action keeps the pointer where it is for the shot. Other actions park the pointer in the last pixel before the shot.

## Scenario

A gate stops at the first failed step. It cannot keep state, such as a process ID, between steps. To test an app, write a scenario: a Python file that drives the VM and records checks. A failed check does not stop the run. One run lists every failure.

```python
# scenarios/kitty.py
def run(g):
    g.run_ok("setsid kitty --class demo >/dev/null 2>&1 &")
    client = g.wait("kitty window", lambda: [c for c in g.hyprctl("clients") if c["class"] == "demo"])[0]
    g.shot("kitty-open")
    g.check("window is mapped", client["mapped"], client["address"])
    g.action({"dispatch": "killactive"})
    g.wait("window gone", lambda: not g.hyprctl("clients"))
    g.check("window closed", True)
```

Run it in a gate or on the warm VM:

```sh
hyprvm up --flake . --name dev
hyprvm scenario scenarios/kitty.py --name dev --var app=kitty    # edit the file and run again: no reboot
```

```json
{"name": "kitty-test", "scenario": "scenarios/kitty.py", "vars": {"app": "kitty"}}
```

* The `scenario` step has the keys `scenario` (a path), `function` (default `run`), and `vars` (an object). A relative path starts at the project root, the `--flake` directory. A missing file or a syntax error fails before the VM boots.
* hyprvm reads the file again on each run, in a new module namespace. A helper module that the file imports is cached by Python. The folder of the file is on `sys.path` during the run.
* hyprvm calls `run(g)` (or the `function`). `g` has these members:
  * `g.run(cmd, *, root=False, timeout=60)` returns `(status, output)`. The command runs in the guest as the guest user, with the Wayland and Hyprland environment. With `root=True` it runs as root. `output` holds stdout and stderr. A timeout gives status 124.
  * `g.run_ok(...)` is the same, but it returns the output and raises on a non-zero status.
  * `g.hyprctl(*args)` runs `hyprctl -j ARGS` and returns the parsed JSON.
  * `g.keys(*combos)` and `g.type(text)` send keys through QEMU, like the `keys` command.
  * `g.action(step)` runs any action step (a dict, validated like a gate action), for example `{"dispatch": "workspace 2"}`. It takes no screenshot.
  * `g.shot(name, *, check=True, settle=0.5)` takes a screenshot and returns its path. The file name is `NN-name.png`. With `check` a blank frame raises.
  * `g.wait(desc, fn, timeout=60, step=0.25)` polls `fn` until it returns a true value, and returns that value. On timeout it raises `ScenarioFailure` with the last value.
  * `g.check(name, ok, detail="")` records a result and prints `PASS name` or `FAIL name detail`. It returns `ok` as a bool.
  * `g.vars` holds the `vars` of the gate spec, the `vars` of the step, and the `--var` values. A later source wins: spec, then step, then `--var`. `g.out_dir` is the folder of the shots. `g.log(msg)` writes to the run log and the terminal.
* An exception in the function stops the function. hyprvm records it as the failed check `scenario ran to the end` and logs the traceback. The checks that ran stay in the result.
* The step fails when a check failed or the function raised. The exit code is 4. The code of a `LoudFailure` that the function lets pass (for example 2 for an ssh failure) wins when it is lower.
* After a failed scenario, hyprvm probes the compositor, as it does after every step. If Hyprland died or restarted, the exit code is 7, not 4. The error names the crash, and the run log has a `CRASH during` line. The check results stay in `manifest.json`.
* The result is in `manifest.json`, in the step of the VM: `scenario` (`file`, `function`, `passed`, `failed`, `summary`, `checks`, `shots`, `actions`, `error`, `out_dir`) and one entry per check in `assertions`.
* Shots go to `<phase folder>/<step name>.scenario/`. The step takes no extra shot when it has `"shot": false`.

`hyprvm scenario FILE [--name VM] [--function F] [--var KEY=VALUE] [--out DIR]` runs a scenario on a VM that `up` started. A relative `FILE` starts at the current directory. It prints each `PASS` and `FAIL` line, a summary, and the run folder. The run folder is below `~/.local/state/hyprvm/runs/`. It holds the shots, the logs, and `manifest.json`. The exit code is 0 when every check passed. A failed check gives 4, unless Hyprland crashed during the scenario: then it gives 7. The other codes are in Exit codes.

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
hypr = "vm/hypr"                       # default Lua config directory when a command gets no --config

[app]
package = ".#default"                  # flake installable of the project; hyprvm builds it on the host
link = "/run/hyprvm/app"               # guest path that points at the store path; default: /run/hyprvm/app
restart = "pkill -x myapp; setsid myapp >/dev/null 2>&1 &"   # optional guest command that starts the app again
```

`[paths] hypr` is a Lua config directory, relative to the project root. It needs `main.lua` or `hyprland.lua`, and hyprvm checks it on the host like `--config`. `up`, `push`, `tour`, and `run` use it when `--config` is absent. A gate variant uses it when its `config` has no `src`. With a home, the directory replaces the `hypr` directory of the home, as `--config` does.

`[app]` needs `package`. `link` is an absolute path of letters, digits, `_`, `.`, and `-`. `restart` is optional.

A guest module is a normal NixOS module. It gets the arguments `pkgs`, `lib`, `inputs`, and `guestUser`. The guest user is `ric`.

### The stage

For each `up`, `push`, and gate variant, hyprvm builds a stage in a temporary directory:

* `hypr/`: the Lua config. hyprvm adds the VM monitor override.
* `home/<rel>`: the `home_dirs` of the built home. In the guest, `.config/<x>` links to the share. If the guest already has a real `~/.config/<x>`, hyprvm links the entries into it. `.local/share/<x>` is copied to the guest disk, because many small reads over 9p are slow. A `.unpack.tar` in such a directory is unpacked after the copy. A `.sync-key` file skips the copy when the key is the same.
* `files/`: extra files at `/mnt/host/files`.
* `setup.sh`: a shell snippet that runs in the guest after the links.

### Hooks

Both hooks run through `sh -c` in the flake root. A non-zero exit stops the command.

* `pre_build` runs before the home build. If its last output line is a directory, hyprvm builds the home from there (use this to build from a scratch tree).
* `hook` runs when the stage has the config and the home files. It may edit the stage.

Both hooks also run when the project has no home (`--no-home`, or `--config` with a flake that has no home configuration). Then `pre_build` runs where the home build would run: `up`, `tour`, `run`, `gate`, and `push --rebuild`. `push` also runs it before each app build. Its output directory has no use then.

Environment of the hooks: `HYPRVM_ROOT`, `HYPRVM_FLAKE`, `HYPRVM_RESOLUTION`, `HYPRVM_SCALE`, `HYPRVM_GUEST_USER`, `HYPRVM_GUEST_HOME`, `HYPRVM_CACHE`, and `HYPRVM_VAR_<name>` for each `--var name=value`. The stage hook also gets `HYPRVM_STAGE`, and `HYPRVM_APP` (the store path of the app) when `[app]` exists. With a home, it also gets `HYPRVM_ACTIVATION` and `HYPRVM_PATH_BIN`. Without a home, hyprvm does not set these two variables (it does not set them to an empty string). Test them with `${HYPRVM_ACTIVATION-}` or `[ -n "${HYPRVM_ACTIVATION+x}" ]`.

### Assertion plugin

The plugin is a Python file with `ASSERTS = {"kind": fn}`. `fn(a, guest, ctx)` returns `(ok, actual, warning)`. `a` is the assertion dict, `guest` runs commands in the guest (`guest.run_rc(cmd)`), and `ctx` has `assets_dir`, `env` (a guest shell prefix), and `log_fh`.

## State

* `~/.local/state/hyprvm/id_ed25519`: the ssh key of the VMs.
* `~/.local/state/hyprvm/vms/<name>/state.json`: one file per live VM.
* `~/.local/state/hyprvm/runs/<run>/`: logs, screenshots, and `manifest.json` of each command.
* `~/.cache/hyprvm/`: VM image workspaces and the runner cache.
* `/dev/shm/hyprvm-<name>/`: disk overlay, sockets, and the 9p share of a VM. `HYPRVM_SCRATCH` replaces `/dev/shm`.

Press Ctrl-C during `run`, `tour`, or `gate` to stop the VMs. `up` VMs stay until `down`.

## Exit codes

| Code | Meaning |
| --- | --- |
| 0 | ok |
| 1 | usage or setup (bad arguments, a pointer position outside the screen, build failure, rejected dispatch) |
| 2 | VM boot or ssh failure |
| 3 | config error (`configerrors` is not empty) |
| 4 | assertion failed |
| 5 | readiness timeout |
| 6 | blank or invisible screenshot |
| 7 | compositor crash (also after a failed assertion or scenario check) |
| 8 | internal error |
| 124 | `exec` only: the command ran past `--timeout` |

`exec` exits with the exit code of the command, so a code from 1 to 8 can also come from the command.

## Development

The project uses the `template-py` devenv module. The shell, the Testee tasks, and the flake outputs come from the pinned template release.

```sh
devenv shell          # enter the environment (Python 3.14)
testee verify         # check:lint, check:format, check:types, test:full
```

The unit tests need no VM.

## Author

Bullish-Intelligence <242310653+Bullish-Intelligence@users.noreply.github.com>
