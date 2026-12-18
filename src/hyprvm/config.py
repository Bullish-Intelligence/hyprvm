"""The optional hyprvm.toml at the target flake root, and the nixpkgs pin lookup."""

from __future__ import annotations

import json
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .common import DEFAULT_CORES, DEFAULT_MEM_MB, DEFAULT_RESOLUTION, DEFAULT_SCALE, EXIT_SETUP, GPU_MODES, LoudFailure

CONFIG_NAME = "hyprvm.toml"
RESOLUTION_RE = re.compile(r"^([1-9][0-9]{2,4})x([1-9][0-9]{2,4})$")

_ALLOWED: dict[str, set[str]] = {
    "defaults": {"resolution", "scale", "gpu", "home_attr", "mem", "cores", "nixpkgs_from"},
    "guest": {"modules", "inputs", "watch", "substituters", "trusted_public_keys", "logs"},
    "stage": {"home_dirs", "hook", "pre_build", "rewrite_host_home"},
    "paths": {"tours", "gates", "assets", "baselines", "plugin", "hypr"},
    "app": {"package", "link", "restart"},
}

DEFAULT_APP_LINK = "/run/hyprvm/app"
# A link path goes into a shell snippet and into a Hyprland config, so keep it plain.
APP_LINK_RE = re.compile(r"^/[A-Za-z0-9_.-]+(/[A-Za-z0-9_.-]+)*$")


def parse_resolution(res: str) -> tuple[int, int]:
    m = RESOLUTION_RE.match(res)
    if not m:
        raise LoudFailure(f"bad resolution {res!r}: expected WxH, for example 1280x800", EXIT_SETUP)
    return int(m.group(1)), int(m.group(2))


@dataclass(frozen=True)
class AppConfig:
    """The `[app]` table: a package of the project that hyprvm builds and links into the guest."""

    package: str  # flake installable, for example ".#default"
    link: str = DEFAULT_APP_LINK  # guest path that points at the built store path
    restart: str | None = None  # guest shell command that starts the app again


@dataclass
class Project:
    """Settings of one target. Every value has a default, so the file is optional."""

    root: Path
    resolution: str = DEFAULT_RESOLUTION
    scale: float = DEFAULT_SCALE
    gpu: str = "soft"
    mem: int = DEFAULT_MEM_MB
    cores: int = DEFAULT_CORES
    home_attr: str | None = None
    nixpkgs_from: str | None = None
    guest_modules: list[Path] = field(default_factory=list)
    guest_inputs: dict[str, str] = field(default_factory=dict)
    guest_watch: list[Path] = field(default_factory=list)
    substituters: list[str] = field(default_factory=list)
    trusted_public_keys: list[str] = field(default_factory=list)
    guest_logs: dict[str, str] = field(default_factory=dict)
    home_dirs: list[str] = field(default_factory=list)
    hook: str | None = None
    pre_build: str | None = None
    rewrite_host_home: bool = True
    tours: Path | None = None
    gates: Path | None = None
    assets: Path | None = None
    baselines: Path | None = None
    plugin: Path | None = None
    hypr: Path | None = None  # default Lua config directory, when a command gets no --config
    app: AppConfig | None = None
    source: Path | None = None  # the hyprvm.toml that was read, if any

    @property
    def assets_dir(self) -> Path:
        """Base of the relative paths in gate specs (src, overlay, files, schema)."""
        if self.assets:
            return self.assets
        return self.gates.parent if self.gates else self.root

    @property
    def baselines_dir(self) -> Path:
        return self.baselines or self.assets_dir / "baselines"

    def nix_args(self) -> list[str]:
        """Extra arguments of every nix command that builds the VM image."""
        out: list[str] = []
        if self.substituters:
            out += ["--extra-substituters", " ".join(self.substituters)]
        if self.trusted_public_keys:
            out += ["--extra-trusted-public-keys", " ".join(self.trusted_public_keys)]
        return out


def _section(data: dict[str, Any], name: str, path: Path) -> dict[str, Any]:
    sec = data.get(name, {})
    if not isinstance(sec, dict):
        raise LoudFailure(f"{path}: [{name}] must be a table", EXIT_SETUP)
    bad = sorted(set(sec) - _ALLOWED[name])
    if bad:
        raise LoudFailure(f"{path}: unknown key(s) in [{name}]: {bad}", EXIT_SETUP)
    return sec


def _strs(value: Any, what: str, path: Path) -> list[str]:
    if not isinstance(value, list) or not all(isinstance(x, str) for x in value):
        raise LoudFailure(f"{path}: {what} must be a list of strings", EXIT_SETUP)
    return list(value)


def parse_project(data: dict[str, Any], root: Path, source: Path | None = None) -> Project:
    """Build a Project from parsed TOML. Relative paths resolve against `root`."""
    path = source or root / CONFIG_NAME
    bad_top = sorted(set(data) - set(_ALLOWED))
    if bad_top:
        raise LoudFailure(f"{path}: unknown section(s): {bad_top}", EXIT_SETUP)
    p = Project(root=root, source=source)
    d = _section(data, "defaults", path)
    if "resolution" in d:
        parse_resolution(str(d["resolution"]))
        p.resolution = str(d["resolution"])
    if "scale" in d:
        p.scale = float(d["scale"])
    if "gpu" in d:
        if d["gpu"] not in GPU_MODES:
            raise LoudFailure(f"{path}: gpu must be one of {GPU_MODES}", EXIT_SETUP)
        p.gpu = d["gpu"]
    p.mem = int(d.get("mem", p.mem))
    p.cores = int(d.get("cores", p.cores))
    p.home_attr = d.get("home_attr")
    p.nixpkgs_from = d.get("nixpkgs_from")
    g = _section(data, "guest", path)
    p.guest_modules = [root / m for m in _strs(g.get("modules", []), "[guest] modules", path)]
    p.guest_watch = [root / m for m in _strs(g.get("watch", []), "[guest] watch", path)]
    p.substituters = _strs(g.get("substituters", []), "[guest] substituters", path)
    p.trusted_public_keys = _strs(g.get("trusted_public_keys", []), "[guest] trusted_public_keys", path)
    inputs = g.get("inputs", {})
    logs = g.get("logs", {})
    if not isinstance(inputs, dict) or not all(isinstance(v, str) for v in inputs.values()):
        raise LoudFailure(f"{path}: [guest.inputs] must map names to flake URLs", EXIT_SETUP)
    if not isinstance(logs, dict) or not all(isinstance(v, str) for v in logs.values()):
        raise LoudFailure(f"{path}: [guest.logs] must map file names to shell commands", EXIT_SETUP)
    p.guest_inputs, p.guest_logs = dict(inputs), dict(logs)
    s = _section(data, "stage", path)
    p.home_dirs = _strs(s.get("home_dirs", []), "[stage] home_dirs", path)
    p.hook = s.get("hook")
    p.pre_build = s.get("pre_build")
    p.rewrite_host_home = bool(s.get("rewrite_host_home", True))
    pa = _section(data, "paths", path)
    for key in ("tours", "gates", "assets", "baselines", "plugin", "hypr"):
        if key in pa:
            setattr(p, key, root / str(pa[key]))
    if "app" in data:
        p.app = _parse_app(_section(data, "app", path), path)
    return p


def _parse_app(a: dict[str, Any], path: Path) -> AppConfig:
    package = a.get("package")
    if not isinstance(package, str) or not package.strip():
        raise LoudFailure(f'{path}: [app] package is required: a flake installable such as ".#default"', EXIT_SETUP)
    link = a.get("link", DEFAULT_APP_LINK)
    if not isinstance(link, str) or not APP_LINK_RE.match(link) or ".." in link.split("/"):
        raise LoudFailure(
            f"{path}: [app] link must be an absolute path of plain characters (letters, digits, _ . -): {link!r}",
            EXIT_SETUP,
        )
    restart = a.get("restart")
    if restart is not None and (not isinstance(restart, str) or not restart.strip()):
        raise LoudFailure(f"{path}: [app] restart must be a non-empty shell command", EXIT_SETUP)
    return AppConfig(package=package.strip(), link=link, restart=restart)


def load_project(root: Path) -> Project:
    """Read <root>/hyprvm.toml when it exists; else return the defaults."""
    root = root.expanduser().resolve()
    f = root / CONFIG_NAME
    if not f.is_file():
        return Project(root=root)
    try:
        data = tomllib.loads(f.read_text())
    except tomllib.TOMLDecodeError as exc:
        raise LoudFailure(f"cannot parse {f}: {exc}", EXIT_SETUP) from exc
    return parse_project(data, root, f)


# --- nixpkgs pin ----------------------------------------------------------------------------------------------


def _follow(nodes: dict[str, Any], root: str, ref: Any) -> str:
    """Resolve an input reference of flake.lock to a node name. A list is a `follows` path from the root."""
    if isinstance(ref, str):
        return ref
    node = root
    for key in ref:
        node = _follow(nodes, root, nodes[node]["inputs"][key])
    return node


def nixpkgs_rev(lock: dict[str, Any], via: str | None = None) -> str:
    """The nixpkgs rev of a flake.lock: the root input `nixpkgs`, else the `nixpkgs` input of the root input `via`."""
    nodes = lock["nodes"]
    root = lock.get("root", "root")
    inputs = nodes[root].get("inputs", {})
    try:
        if "nixpkgs" in inputs:
            node = _follow(nodes, root, inputs["nixpkgs"])
        elif via:
            via_node = _follow(nodes, root, inputs[via])
            node = _follow(nodes, root, nodes[via_node]["inputs"]["nixpkgs"])
        else:
            raise LoudFailure(
                "flake.lock has no root input `nixpkgs`; set [defaults] nixpkgs_from or pass --nixpkgs", EXIT_SETUP
            )
        return str(nodes[node]["locked"]["rev"])
    except KeyError as exc:
        raise LoudFailure(f"flake.lock has no nixpkgs pin (missing {exc}); pass --nixpkgs", EXIT_SETUP) from exc


def nixpkgs_ref(project: Project, override: str | None) -> str:
    """The flake reference of nixpkgs for the VM image: --nixpkgs, else the pin of the target flake.lock."""
    if override:
        return override if ":" in override else f"github:NixOS/nixpkgs/{override}"
    lock_file = project.root / "flake.lock"
    if lock_file.is_file():
        rev = nixpkgs_rev(json.loads(lock_file.read_text()), project.nixpkgs_from)
        return f"github:NixOS/nixpkgs/{rev}"
    raise LoudFailure(f"no flake.lock in {project.root}: pass --nixpkgs REV", EXIT_SETUP)
