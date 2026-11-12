#!/usr/bin/env python3
"""Nova package manager: deterministic local resolution and linker-free builds."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

try:
    import tomllib
except ModuleNotFoundError as error:  # pragma: no cover - depends on interpreter.
    raise SystemExit("nvp requires Python 3.11 or newer") from error


VERSION_RE = re.compile(r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)(?:-[0-9A-Za-z.-]+)?$")
NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
SUPPORTED_TARGET = "x86_64-unknown-linux-gnu"
SUPPORTED_ABI = "nova-runtime-v1"


class NvpError(Exception):
    """A user-facing package manager error."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def fail(code: str, message: str) -> NvpError:
    return NvpError(code, message)


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def canonical(path: Path) -> Path:
    return path.expanduser().resolve(strict=False)


def under(path: Path, root: Path) -> bool:
    try:
        canonical(path).relative_to(canonical(root))
        return True
    except ValueError:
        return False


def version_tuple(version: str) -> tuple[int, int, int]:
    match = re.match(r"^(\d+)\.(\d+)\.(\d+)", version)
    if not match:
        raise fail("NVP-E-IDENTITY", f"invalid SemVer version '{version}'")
    return tuple(int(part) for part in match.groups())


def satisfies(version: str, constraint: str) -> bool:
    actual = version_tuple(version)
    constraint = constraint.strip()
    if constraint in ("", "*"):
        return True
    for part in (item.strip() for item in constraint.split(",")):
        match = re.match(r"^(>=|<=|>|<|=|\^|~)?\s*(\d+\.\d+\.\d+)", part)
        if not match:
            raise fail("NVP-E-RESOLVE", f"unsupported version constraint '{constraint}'")
        operator, raw = match.groups()
        expected = version_tuple(raw)
        if operator == "^":
            ok = actual >= expected and actual < (expected[0] + 1, 0, 0)
        elif operator == "~":
            ok = actual >= expected and actual < (expected[0], expected[1] + 1, 0)
        elif operator == ">=":
            ok = actual >= expected
        elif operator == "<=":
            ok = actual <= expected
        elif operator == ">":
            ok = actual > expected
        elif operator == "<":
            ok = actual < expected
        else:
            ok = actual == expected
        if not ok:
            return False
    return True


def toml_quote(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


@dataclass(frozen=True)
class Dependency:
    name: str
    version: str | None = None
    path: Path | None = None
    kind: str = "nova"
    source: str = "path"


@dataclass
class Package:
    root: Path
    name: str
    version: str
    edition: str
    kind: str
    manifest_digest: str
    dependencies: list[Dependency] = field(default_factory=list)
    target: str | None = None
    interface: Path | None = None

    @property
    def source_digest(self) -> str:
        digest = hashlib.sha256()
        for path in sorted(self.root.rglob("*")):
            if (not path.is_file() or ".nvp" in path.parts or "build" in path.parts
                    or path.name == "nvp.lock"):
                continue
            digest.update(path.relative_to(self.root).as_posix().encode())
            digest.update(path.read_bytes())
        return digest.hexdigest()

    @property
    def identity(self) -> str:
        return f"{self.name}@{self.version}"

    def modules(self) -> list[Path]:
        source_root = self.root / "src"
        if not source_root.is_dir():
            raise fail("NVP-E-SOURCE", f"{self.identity} has no src directory")
        return sorted(
            path for path in source_root.rglob("*.nova")
            if path.is_file() and not path.is_symlink()
        )


def _read_manifest(path: Path) -> tuple[dict[str, Any], str]:
    if not path.is_file():
        raise fail("NVP-E-MANIFEST", f"manifest not found: {path}")
    try:
        raw = path.read_bytes()
        return tomllib.loads(raw.decode("utf-8")), hashlib.sha256(raw).hexdigest()
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as error:
        raise fail("NVP-E-MANIFEST", f"cannot read {path}: {error}") from error


def load_package(root: Path, expected_kind: str | None = None) -> Package:
    root = canonical(root)
    data, manifest_digest = _read_manifest(root / "nvp.toml")
    section = data.get("package")
    if not isinstance(section, dict):
        raise fail("NVP-E-MANIFEST", f"{root / 'nvp.toml'} needs [package]")
    name = section.get("name")
    version = section.get("version")
    edition = section.get("edition", "nova-2")
    if not isinstance(name, str) or not NAME_RE.fullmatch(name):
        raise fail("NVP-E-IDENTITY", f"invalid package name in {root / 'nvp.toml'}")
    if not isinstance(version, str) or not VERSION_RE.fullmatch(version):
        raise fail("NVP-E-IDENTITY", f"invalid package version for {name}: {version!r}")
    if not isinstance(edition, str):
        raise fail("NVP-E-MANIFEST", f"edition for {name} must be a string")
    native = data.get("native")
    kind = "native" if isinstance(native, dict) else "nova"
    if expected_kind and kind != expected_kind:
        raise fail("NVP-E-IDENTITY", f"{root} is {kind}, expected {expected_kind}")
    build = data.get("build", {})
    if not isinstance(build, dict):
        raise fail("NVP-E-MANIFEST", f"[build] for {name} must be a table")
    target = section.get("targets", {}).get("main") if isinstance(section.get("targets"), dict) else None
    interface = None
    if isinstance(native, dict) and native.get("interface"):
        interface = canonical(root / str(native["interface"]))
        if not under(interface, root) or not interface.is_file():
            raise fail("NVP-E-SOURCE", f"native interface is outside package or missing: {interface}")
    deps: list[Dependency] = []
    raw_deps = data.get("dependencies", {})
    if not isinstance(raw_deps, dict):
        raise fail("NVP-E-MANIFEST", f"[dependencies] for {name} must be a table")
    for dep_name in sorted(raw_deps):
        raw = raw_deps[dep_name]
        if not NAME_RE.fullmatch(dep_name):
            raise fail("NVP-E-IDENTITY", f"invalid dependency name '{dep_name}'")
        if isinstance(raw, str):
            deps.append(Dependency(dep_name, version=raw))
        elif isinstance(raw, dict):
            path = canonical(root / raw["path"]) if "path" in raw else None
            source = "path" if path else ("git" if "git" in raw else "registry")
            deps.append(Dependency(
                dep_name, version=raw.get("version"), path=path,
                kind=str(raw.get("kind", "nova")), source=source,
            ))
        else:
            raise fail("NVP-E-MANIFEST", f"dependency {dep_name} has invalid declaration")
    return Package(root, name, version, edition, kind, manifest_digest, deps, target, interface)


@dataclass
class ResolvedGraph:
    root: Package
    packages: dict[str, Package]

    def ordered(self) -> list[Package]:
        return [self.packages[key] for key in sorted(self.packages)]


class Resolver:
    def __init__(self, root: Path, target: str, abi: str, offline: bool = False):
        self.root = canonical(root)
        self.target = target
        self.abi = abi
        self.offline = offline
        self.packages: dict[str, Package] = {}
        self.visiting: list[str] = []

    def resolve(self) -> ResolvedGraph:
        if self.target != SUPPORTED_TARGET:
            raise fail("NVP-E-RESOLVE", f"unsupported target '{self.target}'")
        if self.abi != SUPPORTED_ABI:
            raise fail("NVP-E-RESOLVE", f"unsupported ABI profile '{self.abi}'")
        root = load_package(self.root)
        self._visit(root)
        return ResolvedGraph(root, self.packages)

    def _visit(self, package: Package) -> None:
        if package.identity in self.visiting:
            chain = " -> ".join(self.visiting + [package.identity])
            raise fail("NVP-E-RESOLVE", f"package dependency cycle: {chain}")
        existing = self.packages.get(package.name)
        if existing and existing.identity != package.identity:
            raise fail("NVP-E-RESOLVE",
                       f"package {package.name} has incompatible versions "
                       f"{existing.version} and {package.version}")
        if existing:
            return
        self.packages[package.name] = package
        self.visiting.append(package.identity)
        for dep in package.dependencies:
            if dep.path is None:
                if self.offline:
                    raise fail("NVP-E-FETCH", f"offline mode cannot fetch {dep.name}")
                raise fail("NVP-E-FETCH",
                           f"source for {dep.name} is not implemented; use a path dependency")
            # A package may refer to a sibling package in a workspace directory,
            # but never to a path above that workspace root.
            if not under(dep.path, self.root.parent):
                raise fail("NVP-E-SOURCE",
                           f"path dependency {dep.name} escapes the project root: {dep.path}")
            child = load_package(dep.path, dep.kind)
            if dep.version and not satisfies(child.version, dep.version):
                raise fail("NVP-E-RESOLVE",
                           f"{package.identity} requires {dep.name} {dep.version}, "
                           f"found {child.version}")
            self._visit(child)
        self.visiting.pop()


def manifest_line(graph: ResolvedGraph) -> list[dict[str, Any]]:
    return [{
        "name": package.name,
        "version": package.version,
        "kind": package.kind,
        "root": str(package.root),
        "manifest_sha256": package.manifest_digest,
        "source_sha256": package.source_digest,
        "modules": [str(path) for path in package.modules()] if package.kind == "nova" else [],
        "interface": str(package.interface) if package.interface else None,
    } for package in graph.ordered()]


def lock_text(graph: ResolvedGraph, target: str, abi: str) -> str:
    lines = [
        "lock_format = 1",
        f"target = {toml_quote(target)}",
        f"abi = {toml_quote(abi)}",
        f"root = {toml_quote(graph.root.name)}",
        "",
    ]
    for package in graph.ordered():
        lines += [
            "[[package]]",
            f"name = {toml_quote(package.name)}",
            f"version = {toml_quote(package.version)}",
            f"kind = {toml_quote(package.kind)}",
            f"source = {toml_quote(str(package.root))}",
            f"manifest_sha256 = {toml_quote(package.manifest_digest)}",
            f"source_sha256 = {toml_quote(package.source_digest)}",
            "",
        ]
    return "\n".join(lines)


def write_atomic(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=path.parent, delete=False) as stream:
        temporary = Path(stream.name)
        stream.write(content)
    temporary.replace(path)


def write_plan(graph: ResolvedGraph, build_root: Path, target: str, abi: str) -> Path:
    output = build_root / target / "nvp-build.json"
    payload = {
        "schema": 1,
        "target": target,
        "abi": abi,
        "linker": {"status": "unavailable", "required": "nvld"},
        "packages": manifest_line(graph),
        "link_inputs": [],
    }
    write_atomic(output, json.dumps(payload, indent=2, ensure_ascii=False) + "\n")
    return output


def compile_graph(graph: ResolvedGraph, build_root: Path, target: str, abi: str,
                  nvc: str, entrypoint: bool, backend: str | None,
                  backend_bridge: Path) -> None:
    target_root = build_root / target
    target_root.mkdir(parents=True, exist_ok=True)
    plan = json.loads((target_root / "nvp-build.json").read_text(encoding="utf-8"))
    for package in graph.ordered():
        if package.kind != "nova":
            continue
        modules = package.modules()
        if not modules:
            raise fail("NVP-E-SOURCE", f"{package.identity} has no Nova modules")
        output = target_root / f"{package.name}.ll"
        manifest = target_root / f"{package.name}.ll.json"
        command = [nvc, "--target", target, "--package", package.name,
                   "--output", str(output), "--manifest", str(manifest)]
        if entrypoint and package is graph.root:
            command.append("--entrypoint")
        command.extend(str(path) for path in modules)
        result = subprocess.run(command, check=False)
        if result.returncode:
            raise fail("NVP-E-COMPILE", f"nvc failed for {package.identity}")
        link_input = {
            "package": package.name,
            "llvm_ir": str(output),
            "manifest": str(manifest),
        }
        if backend:
            object_output = target_root / f"{package.name}.o"
            backend_result = subprocess.run([
                sys.executable, str(backend_bridge), "--backend", backend,
                "--input", str(output), "--manifest", str(manifest),
                "--output", str(object_output), "--emit", "obj",
            ], check=False)
            if backend_result.returncode:
                raise fail("NVP-E-COMPILE", f"backend failed for {package.identity}")
            link_input["object"] = str(object_output)
        plan["link_inputs"].append(link_input)
    write_atomic(target_root / "nvp-build.json",
                 json.dumps(plan, indent=2, ensure_ascii=False) + "\n")


def command_init(args: argparse.Namespace) -> int:
    root = canonical(Path(args.path))
    root.mkdir(parents=True, exist_ok=True)
    manifest = root / "nvp.toml"
    if manifest.exists() and not args.force:
        raise fail("NVP-E-MANIFEST", f"manifest already exists: {manifest}")
    write_atomic(manifest, f'''[package]\nname = {toml_quote(args.name)}\nversion = "0.1.0"\nedition = "nova-2"\n\n[package.targets]\nmain = "src/main.nova"\n\n[build]\ntarget = "{SUPPORTED_TARGET}"\nabi = "{SUPPORTED_ABI}"\n''')
    (root / "src").mkdir(exist_ok=True)
    print(manifest)
    return 0


def resolve_from_args(args: argparse.Namespace) -> tuple[ResolvedGraph, Path]:
    root = canonical(Path(args.manifest).parent if args.manifest else Path.cwd())
    graph = Resolver(root, args.target, args.abi, args.offline).resolve()
    return graph, root


def command_resolve(args: argparse.Namespace) -> int:
    graph, root = resolve_from_args(args)
    lock = lock_text(graph, args.target, args.abi)
    lock_path = root / "nvp.lock"
    if getattr(args, "locked", False) and not lock_path.is_file():
        raise fail("NVP-E-LOCK", f"lock file not found: {lock_path}")
    if getattr(args, "frozen", False) and lock_path.is_file() and lock_path.read_text(encoding="utf-8") != lock:
        raise fail("NVP-E-LOCK", "lock file does not match the resolved graph")
    if not getattr(args, "locked", False) and not getattr(args, "frozen", False):
        write_atomic(lock_path, lock)
    print(json.dumps({"packages": manifest_line(graph), "lockfile": str(lock_path)}, indent=2))
    return 0


def command_build(args: argparse.Namespace) -> int:
    graph, root = resolve_from_args(args)
    lock_path = root / "nvp.lock"
    expected_lock = lock_text(graph, args.target, args.abi)
    if args.locked or args.frozen:
        if not lock_path.is_file() or lock_path.read_text(encoding="utf-8") != expected_lock:
            raise fail("NVP-E-LOCK", "locked build requires an exact matching nvp.lock")
    elif not args.no_lock:
        write_atomic(lock_path, expected_lock)
    build_root = root / ".nvp" / "build"
    plan = write_plan(graph, build_root, args.target, args.abi)
    if args.backend and not args.nvc:
        raise fail("NVP-E-COMPILE", "--backend requires --nvc")
    if args.nvc:
        compile_graph(
            graph, build_root, args.target, args.abi, args.nvc, args.entrypoint,
            args.backend, Path(__file__).resolve().parent / "backend_bridge.py",
        )
    print(plan)
    if not args.allow_dev_link:
        print("nvp: prepared artifacts; nvld is not implemented, no executable was produced",
              file=sys.stderr)
        return 4
    raise fail("NVP-E-LINKER-UNAVAILABLE",
               "development linker adapter is not implemented in this first version")


def command_list(args: argparse.Namespace) -> int:
    graph, _ = resolve_from_args(args)
    for package in graph.ordered():
        print(f"{package.name} {package.version} ({package.kind})")
    return 0


def command_tree(args: argparse.Namespace) -> int:
    graph, _ = resolve_from_args(args)
    for package in graph.ordered():
        print(f"{package.name}@{package.version} [{package.root}]")
        for dependency in package.dependencies:
            print(f"  -> {dependency.name}")
    return 0


def command_clean(args: argparse.Namespace) -> int:
    root = canonical(Path(args.manifest).parent if args.manifest else Path.cwd())
    build_root = root / ".nvp" / "build"
    if build_root.exists():
        shutil.rmtree(build_root)
    return 0


def parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--manifest", default=None)
    common.add_argument("--target", default=SUPPORTED_TARGET)
    common.add_argument("--abi", default=SUPPORTED_ABI)
    common.add_argument("--offline", action="store_true")
    command = argparse.ArgumentParser(prog="nvp")
    sub = command.add_subparsers(dest="command", required=True)
    init = sub.add_parser("init")
    init.add_argument("name")
    init.add_argument("path", nargs="?", default=".")
    init.add_argument("--force", action="store_true")
    init.set_defaults(function=command_init)
    for name, function in (("resolve", command_resolve), ("list", command_list),
                           ("tree", command_tree)):
        item = sub.add_parser(name, parents=[common])
        item.set_defaults(function=function)
    build = sub.add_parser("build", parents=[common])
    build.add_argument("--locked", action="store_true")
    build.add_argument("--frozen", action="store_true")
    build.add_argument("--no-lock", action="store_true")
    build.add_argument("--nvc", default=None)
    build.add_argument("--backend", default=None,
                       help="explicit nova-llvm-backend executable; does not link")
    build.add_argument("--entrypoint", action="store_true")
    build.add_argument("--allow-dev-link", action="store_true")
    build.set_defaults(function=command_build)
    clean = sub.add_parser("clean", parents=[common])
    clean.set_defaults(function=command_clean)
    return command


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    try:
        return args.function(args)
    except NvpError as error:
        print(f"{error.code}: {error}", file=sys.stderr)
        return 1 if error.code != "NVP-E-LINKER-UNAVAILABLE" else 4
    except (OSError, subprocess.SubprocessError) as error:
        print(f"NVP-E-IO: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
