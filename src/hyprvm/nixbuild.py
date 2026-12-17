"""Nix side: the VM image (a generated flake workspace), the home activation build, and the ssh key."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import time
from pathlib import Path
from typing import Any

from .common import (
    EXIT_SETUP,
    GUEST_USER,
    LUA_ENTRY,
    MOUNT_POINT,
    NIX_BUILD_TIMEOUT_S,
    SHARE_TAG,
    LoudFailure,
    cache_dir,
    file_lock,
    log_line,
    ms_since,
    run_checked,
    state_dir,
)
from .config import Project
from .vm import ENV_FILE

_BUILD_CACHE: dict[str, Path] = {}


def ensure_keypair(log_fh: Any) -> tuple[Path, str]:
    """The persistent ssh keypair of hyprvm in the state dir (0700/0600). Generated once."""
    d = state_dir()
    d.mkdir(parents=True, exist_ok=True)
    d.chmod(0o700)
    with file_lock(d / ".lock"):
        key = d / "id_ed25519"
        pub = d / "id_ed25519.pub"
        if not key.exists() or not pub.exists():
            key.unlink(missing_ok=True)
            pub.unlink(missing_ok=True)
            run_checked(
                ["ssh-keygen", "-t", "ed25519", "-N", "", "-f", str(key), "-C", "hyprvm"], timeout=30, log_fh=log_fh
            )
            log_line(log_fh, f"KEY: generated ssh keypair {key}")
        key.chmod(0o600)
        return key, pub.read_text().strip()


# --- VM image ---------------------------------------------------------------------------------------------------


def flake_text(nixpkgs: str, inputs: dict[str, str], modules: list[Path]) -> str:
    """The flake of the VM image workspace. Extra inputs reach the modules as the `inputs` argument."""
    extra_inputs = "".join(f'  inputs.{name}.url = "{url}";\n' for name, url in sorted(inputs.items()))
    extra_modules = "".join(f"        {m}\n" for m in modules)
    return f"""{{
  inputs.nixpkgs.url = "{nixpkgs}";
{extra_inputs}  outputs = {{ self, nixpkgs, ... }}@inputs: {{
    nixosConfigurations.hyprvm = nixpkgs.lib.nixosSystem {{
      system = "x86_64-linux";
      specialArgs = {{ inherit inputs; guestUser = "{GUEST_USER}"; }};
      modules = [
        ./configuration.nix
{extra_modules}      ];
    }};
  }};
}}
"""


def configuration_nix(pubkey: str, mem: int) -> str:
    """The base system of the VM. It does not depend on the home, so nix keeps the image across home changes.

    * autologin on tty1 runs a login script that mounts the 9p share, links the staged home, and execs Hyprland
    * the host /nix/store is visible in the guest, so the PATH of the built home needs no copy
    * openssh with the ssh key of hyprvm is the control channel
    """
    m = MOUNT_POINT
    return f"""{{ config, lib, pkgs, modulesPath, ... }}:
{{
  imports = [ (modulesPath + "/profiles/qemu-guest.nix") ];
  system.stateVersion = "24.05";

  boot.kernelParams = [ "console=ttyS0" ];
  boot.initrd.availableKernelModules = [ "virtio_blk" "virtio_pci" "virtio_net" "virtio_gpu" ];
  boot.kernelModules = [ "virtio_gpu" "9p" "9pnet_virtio" ];

  programs.hyprland.enable = true;

  environment.systemPackages = [
    pkgs.kitty
    pkgs.grim # PNG frames when the GPU is virgl (QMP screendump has no surface then)
    pkgs.wf-recorder # the tour records the guest screen
  ];
  fonts.packages = [ pkgs.dejavu_fonts ];

  users.users.{GUEST_USER} = {{
    isNormalUser = true;
    extraGroups = [ "wheel" "video" ];
    initialPassword = "{GUEST_USER}";
    openssh.authorizedKeys.keys = [ "{pubkey}" ];
  }};
  security.sudo.wheelNeedsPassword = lib.mkForce false;

  services.openssh = {{
    enable = true;
    settings.PasswordAuthentication = false;
    settings.PermitRootLogin = "no";
  }};
  networking.firewall.enable = false;

  services.getty.autologinUser = "{GUEST_USER}";

  # The autologin shell on tty1 waits for the 9p share, links the staged home, and starts Hyprland.
  # Hyprland picks Lua or conf once, at start: the entry file that the host pushed decides.
  # Hyprland 0.55 and 0.56 pick the parser by the .lua extension of the path. Hyprland 0.57 reads only Lua.
  programs.bash.loginShellInit = ''
    if [ -z "$WAYLAND_DISPLAY" ] && [ "$(tty)" = "/dev/tty1" ]; then
      sudo mkdir -p {m}
      for i in $(seq 1 100); do
        [ -f {m}/hypr/{LUA_ENTRY} ] && break
        [ -f {m}/hyprland.conf ] && break
        sudo mount -t 9p -o trans=virtio,version=9p2000.L,msize=524288 {SHARE_TAG} {m} 2>/dev/null
        sleep 0.3
      done
      export XDG_CONFIG_HOME="$HOME/.config"
      [ -f {m}/link-home.sh ] && sh {m}/link-home.sh
      [ -f {m}/{ENV_FILE} ] && . {m}/{ENV_FILE}
      if [ -f {m}/hypr/{LUA_ENTRY} ]; then
        exec Hyprland --config {m}/hypr/{LUA_ENTRY}
      fi
      if [ ! -f {m}/hyprland.conf ]; then
        echo "hyprvm: FATAL: no hypr/{LUA_ENTRY} or hyprland.conf appeared on {m}" >&2
      fi
      exec Hyprland --config {m}/hyprland.conf
    fi
  '';

  # nofail so that a missing share never hangs the boot.
  fileSystems."{m}" = {{
    device = "{SHARE_TAG}";
    fsType = "9p";
    options = [ "trans=virtio" "version=9p2000.L" "msize=524288" "nofail" "x-systemd.device-timeout=10" ];
  }};

  virtualisation.vmVariant.virtualisation = {{
    graphics = true;
    memorySize = {mem};
    cores = 2;
  }};

  nix.settings.experimental-features = [ "nix-command" "flakes" ];
}}
"""


def seed_digest(project: Project) -> str:
    """Hash of the files that the guest modules bake into the image (the modules and the `watch` paths)."""
    h = hashlib.sha256()
    for root in [*project.guest_modules, *project.guest_watch]:
        files = sorted(x for x in root.rglob("*") if x.is_file()) if root.is_dir() else [root]
        for f in files:
            if f.is_file():
                h.update(str(f).encode() + b"\0" + f.read_bytes() + b"\0")
    return h.hexdigest()


def build_vm_runner(ws: Path, project: Project, log_fh: Any) -> Path:
    """Build config.system.build.vm from the generated workspace; return the runner."""
    attr = "nixosConfigurations.hyprvm.config.system.build.vm"
    proc = run_checked(
        [
            "nix",
            "build",
            f"path:{ws}#{attr}",
            "--no-link",
            "--print-out-paths",
            "--no-warn-dirty",
            "--impure",
            *project.nix_args(),
        ],
        cwd=ws,
        timeout=NIX_BUILD_TIMEOUT_S,
        log_fh=log_fh,
    )
    out_paths = [ln.strip() for ln in proc.stdout.splitlines() if ln.strip().startswith("/nix/store/")]
    if not out_paths:
        raise LoudFailure("VM build produced no /nix/store output path")
    runners = list((Path(out_paths[-1]) / "bin").glob("run-*-vm"))
    if not runners:
        raise LoudFailure(f"no run-*-vm runner in {out_paths[-1]}/bin")
    log_line(log_fh, f"BUILD: VM runner {runners[0]}")
    return runners[0]


def ensure_vm_image(project: Project, nixpkgs: str, pub: str, mem: int, log_fh: Any) -> tuple[Path, int, bool]:
    """Return (runner, build_ms, cache_hit). The workspace is rewritten only when the content hash changes.
    An unchanged hash with a runner still in the store skips nix."""
    t0 = time.monotonic()
    root = cache_dir()
    flake_txt = flake_text(nixpkgs, project.guest_inputs, project.guest_modules)
    conf_txt = configuration_nix(pub, mem)
    digest = hashlib.sha256(
        f"{flake_txt}\0{conf_txt}\0{seed_digest(project)}\0{project.nix_args()}".encode()
    ).hexdigest()
    with file_lock(root / ".lock"):
        marker = root / "runner.json"
        cache: dict[str, str] = json.loads(marker.read_text()) if marker.is_file() else {}
        if digest in cache and Path(cache[digest]).exists():
            log_line(log_fh, f"IMAGE: cache hit ({digest[:12]}), runner {cache[digest]}")
            return Path(cache[digest]), ms_since(t0), True
        ws = root / "vm-workspace" / digest[:16]
        ws.mkdir(parents=True, exist_ok=True)
        for fname, text in (("flake.nix", flake_txt), ("configuration.nix", conf_txt)):
            f = ws / fname
            if not f.exists() or f.read_text() != text:
                f.write_text(text)
        log_line(log_fh, f"IMAGE: building VM image ({digest[:12]})")
        runner = build_vm_runner(ws, project, log_fh)
        cache = {h: r for h, r in cache.items() if Path(r).exists()}
        cache[digest] = str(runner)
        marker.write_text(json.dumps(cache))
        return runner, ms_since(t0), False


# --- home activation --------------------------------------------------------------------------------------------


def nix_build_path(target: str, cwd: Path, log_fh: Any, extra: list[str] | None = None) -> Path:
    """Build a flake attribute without activation and return the store path. The result is kept per process."""
    key = f"{cwd}\0{target}\0{extra}"
    if key in _BUILD_CACHE:
        return _BUILD_CACHE[key]
    log_line(log_fh, f"BUILD: nix build {target} --no-link --print-out-paths")
    proc = run_checked(
        ["nix", "build", target, "--no-link", "--print-out-paths", "--no-warn-dirty", *(extra or [])],
        cwd=cwd,
        timeout=NIX_BUILD_TIMEOUT_S,
        log_fh=log_fh,
    )
    out_paths = [ln.strip() for ln in proc.stdout.splitlines() if ln.strip().startswith("/nix/store/")]
    if not out_paths:
        raise LoudFailure(f"nix build {target!r} produced no /nix/store output path")
    out = Path(out_paths[-1])
    if not out.exists():
        raise LoudFailure(f"nix build claimed {out} but it does not exist")
    log_line(log_fh, f"BUILD: resolved {out}")
    _BUILD_CACHE[key] = out
    return out


def pick_home_attr(names: list[str], user: str | None = None) -> str:
    """The home configuration to use: the only one, else the one named like the user. Pure."""
    if len(names) == 1:
        return names[0]
    if user and user in names:
        return user
    raise LoudFailure(f"the flake has home configurations {names}; choose one with --home-attr", EXIT_SETUP)


def has_home_configurations(flake_dir: Path) -> bool:
    p = subprocess.run(
        [
            "nix",
            "eval",
            "--json",
            f"path:{flake_dir}#homeConfigurations",
            "--apply",
            "builtins.attrNames",
            "--no-warn-dirty",
        ],
        capture_output=True,
        text=True,
        timeout=NIX_BUILD_TIMEOUT_S,
    )
    return p.returncode == 0 and bool(json.loads(p.stdout))


def detect_home_attr(flake_dir: Path, extra: list[str], log_fh: Any) -> str:
    """The name of the home configuration of a flake (see pick_home_attr)."""
    p = subprocess.run(
        [
            "nix",
            "eval",
            "--json",
            f"path:{flake_dir}#homeConfigurations",
            "--apply",
            "builtins.attrNames",
            "--no-warn-dirty",
            *extra,
        ],
        capture_output=True,
        text=True,
        timeout=NIX_BUILD_TIMEOUT_S,
    )
    if p.returncode != 0:
        raise LoudFailure(
            f"{flake_dir} has no evaluable homeConfigurations (pass --home-attr): {p.stderr.strip()[-400:]}"
        )
    pick = pick_home_attr(json.loads(p.stdout), os.environ.get("USER"))
    log_line(log_fh, f"HOME: {flake_dir} -> homeConfigurations.{pick}")
    return pick


def build_home(flake_dir: Path, attr: str | None, extra: list[str], log_fh: Any) -> Path:
    """Build the home activation package of a flake (non-activating)."""
    name = attr or detect_home_attr(flake_dir, extra, log_fh)
    name = name.removeprefix("homeConfigurations.").removesuffix(".activationPackage")
    return nix_build_path(f"path:{flake_dir}#homeConfigurations.{name}.activationPackage", flake_dir, log_fh, extra)
