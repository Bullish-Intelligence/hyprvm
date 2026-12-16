# hyprvm

Boot a Hyprland home config in a headless VM, push config live, send keys, and take screenshots.

A [devenv](https://devenv.sh) Python project. It uses the template module `template-py`:
the shell, the Testee tasks, the agent rules, and the flake outputs come from the pinned template release.

## Getting started

```bash
devenv shell          # enter the environment (Python 3.14)
uv lock               # first time: write uv.lock
nix flake lock        # first time: write flake.lock
```

Commit `uv.lock`, `devenv.lock`, and `flake.lock`. Nix sees only files that Git tracks.

## Verify

```bash
testee doctor                    # list the tasks and their input rules
testee verify                    # check:lint, check:format, check:types, test:full
testee verify --profile quick    # check:lint, check:format and test:quick
```

## Author

Bullish-Intelligence <242310653+Bullish-Intelligence@users.noreply.github.com>
