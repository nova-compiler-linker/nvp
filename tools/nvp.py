#!/usr/bin/env python3
"""Nova package manager: deterministic resolution, builds, and toolchain orchestration."""

from __future__ import annotations

import argparse
import contextlib
import gzip
import io
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import tarfile
import time
from urllib.parse import urlparse
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

try:
    import tomllib
except ModuleNotFoundError as error:  # pragma: no cover - depends on interpreter.
    raise SystemExit("nvp requires Python 3.11 or newer") from error


VERSION_RE = re.compile(
    r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)"
    r"(?:-([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?"
    r"(?:\+([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?$")
NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
SUPPORTED_TARGET = "x86_64-unknown-linux-gnu"
SUPPORTED_ABI = "nova-runtime-v1"
NVLD_PROTOCOL_ABI = "nvc-nova-2.0-elf-v1"
NVLD_REQUIRED_EXTENSION = "nvc-2.0-static-link"
NVP_VERSION = "0.1.0"
LOCK_FORMAT = 2


class NvpError(Exception):
    """A user-facing package manager error."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def fail(code: str, message: str) -> NvpError:
    return NvpError(code, message)


def _unique_json_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON key '{key}'")
        result[key] = value
    return result


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def canonical(path: Path) -> Path:
    return path.expanduser().resolve(strict=False)


def is_absolute_reference(value: str) -> bool:
    return Path(value).is_absolute() or bool(re.match(r"^(?:[A-Za-z]:[\\/]|\\\\)", value))


def ensure_no_symlink_components(root: Path, path: Path) -> None:
    root = root.absolute()
    path = path.absolute()
    try:
        relative = path.relative_to(root)
    except ValueError as error:
        raise fail("NVP-E-PATH", f"managed path escapes project root: {path}") from error
    current = root
    for part in relative.parts:
        current = current / part
        if current.is_symlink():
            raise fail("NVP-E-PATH", f"managed path contains a symbolic link: {current}")


def under(path: Path, root: Path) -> bool:
    try:
        canonical(path).relative_to(canonical(root))
        return True
    except ValueError:
        return False


def parse_version(version: str) -> tuple[tuple[int, int, int], tuple[str, ...]]:
    match = VERSION_RE.fullmatch(version)
    if not match:
        raise fail("NVP-E-IDENTITY", f"invalid SemVer version '{version}'")
    core = tuple(int(part) for part in match.groups()[:3])
    prerelease = tuple(match.group(4).split(".")) if match.group(4) else ()
    if any(part.isdigit() and len(part) > 1 and part.startswith("0") for part in prerelease):
        raise fail("NVP-E-IDENTITY", f"invalid SemVer version '{version}': numeric prerelease has a leading zero")
    return core, prerelease


def version_tuple(version: str) -> tuple[int, int, int]:
    return parse_version(version)[0]


def version_key(version: str) -> tuple[Any, ...]:
    core, prerelease = parse_version(version)
    if not prerelease:
        return (*core, (1,))
    identifiers = tuple((0, int(part)) if part.isdigit() else (1, part)
                        for part in prerelease)
    return (*core, (0, identifiers))


def satisfies(version: str, constraint: str) -> bool:
    parse_version(version)
    actual = version_key(version)
    constraint = constraint.strip()
    if constraint in ("", "*"):
        return not parse_version(version)[1]
    parts = [item.strip() for item in constraint.split(",")]
    comparators = []
    for part in parts:
        match = re.fullmatch(r"(>=|<=|>|<|=|\^|~)?\s*(.+)", part)
        if not match:
            raise fail("NVP-E-RESOLVE", f"unsupported version constraint '{constraint}'")
        operator, raw = match.groups()
        try:
            parsed = parse_version(raw)
        except NvpError as error:
            raise fail("NVP-E-RESOLVE", f"unsupported version constraint '{constraint}'") from error
        comparators.append((operator or "=", raw, parsed))
    candidate_core, candidate_pre = parse_version(version)
    if candidate_pre and not any(parsed[1] and parsed[0] == candidate_core
                                 for _, _, parsed in comparators):
        return False
    for operator, raw, parsed in comparators:
        expected = version_key(raw)
        if operator == "^":
            core = parsed[0]
            if core[0] > 0:
                upper = (core[0] + 1, 0, 0)
            elif core[1] > 0:
                upper = (0, core[1] + 1, 0)
            else:
                upper = (0, 0, core[2] + 1)
            ok = actual >= expected and actual < (*upper, (1,))
        elif operator == "~":
            ok = actual >= expected and actual < (parsed[0][0], parsed[0][1] + 1, 0, (1,))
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


def _toml_value(value: Any) -> str:
    if isinstance(value, str):
        return toml_quote(value)
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, list):
        return "[" + ", ".join(_toml_value(item) for item in value) + "]"
    raise fail("NVP-E-MANIFEST", f"cannot serialize TOML value {type(value).__name__}")


def serialize_toml(data: dict[str, Any]) -> str:
    lines: list[str] = []
    def table(values: dict[str, Any], prefix: tuple[str, ...] = ()) -> None:
        scalars = [(key, value) for key, value in sorted(values.items()) if not isinstance(value, dict)]
        children = [(key, value) for key, value in sorted(values.items()) if isinstance(value, dict)]
        if prefix:
            if lines:
                lines.append("")
            lines.append("[" + ".".join(prefix) + "]")
        lines.extend(f"{key} = {_toml_value(value)}" for key, value in scalars)
        for key, value in children:
            table(value, prefix + (key,))
    table(data)
    return "\n".join(lines) + "\n"


@dataclass(frozen=True)
class Dependency:
    name: str
    version: str | None = None
    path: Path | None = None
    kind: str = "nova"
    source: str = "path"
    registry: str | None = None
    git_url: str | None = None
    git_rev: str | None = None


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
    native_compiler: str | None = None
    native_standard: str | None = None
    source_type: str = "path"
    archive_sha256: str | None = None
    build_target: str | None = None
    build_abi: str | None = None
    source_reference: str | None = None
    resolved_source_digest: str | None = None
    native_sources: list[Path] = field(default_factory=list)
    native_include_dirs: list[Path] = field(default_factory=list)
    git_revision: str | None = None
    workspace_members: list[str] = field(default_factory=list)
    workspace_default_members: list[str] | None = None

    @property
    def source_digest(self) -> str:
        digest = hashlib.sha256()
        def walk_error(error: OSError) -> None:
            raise error

        for current_name, directories, files in os.walk(
                self.root, topdown=True, followlinks=False, onerror=walk_error):
            current = Path(current_name)
            retained: list[str] = []
            for name in sorted(directories):
                path = current / name
                if path.is_symlink():
                    raise fail("NVP-E-SOURCE", f"symlinks are not allowed in package sources: {path}")
                relative = path.relative_to(self.root)
                if (name in (".git", ".hg", ".svn")
                        or relative in (Path(".nvp"), Path("build"))):
                    continue
                retained.append(name)
            directories[:] = retained
            for name in sorted(files):
                path = current / name
                if path.is_symlink():
                    raise fail("NVP-E-SOURCE", f"symlinks are not allowed in package sources: {path}")
                relative = path.relative_to(self.root)
                if (name == ".git" or not path.is_file()
                        or relative in (Path("nvp.lock"), Path(".nvp-archive-sha256"),
                                        Path(".nvp-source-sha256"))):
                    continue
                digest.update(relative.as_posix().encode())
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


def _check_keys(table: dict[str, Any], allowed: set[str], where: str) -> None:
    unknown = sorted(set(table) - allowed)
    if unknown:
        raise fail("NVP-E-MANIFEST", f"unknown field(s) in {where}: {', '.join(unknown)}")


def load_package(root: Path, expected_kind: str | None = None) -> Package:
    root = canonical(root)
    data, manifest_digest = _read_manifest(root / "nvp.toml")
    _check_keys(data, {"package", "build", "dependencies", "registries", "native", "workspace"},
                str(root / "nvp.toml"))
    section = data.get("package")
    if not isinstance(section, dict):
        raise fail("NVP-E-MANIFEST", f"{root / 'nvp.toml'} needs [package]")
    _check_keys(section, {"name", "version", "edition", "targets"}, "[package]")
    name = section.get("name")
    version = section.get("version")
    edition = section.get("edition", "nova-2")
    if not isinstance(name, str) or not NAME_RE.fullmatch(name):
        raise fail("NVP-E-IDENTITY", f"invalid package name in {root / 'nvp.toml'}")
    if not isinstance(version, str) or not VERSION_RE.fullmatch(version):
        raise fail("NVP-E-IDENTITY", f"invalid package version for {name}: {version!r}")
    if not isinstance(edition, str):
        raise fail("NVP-E-MANIFEST", f"edition for {name} must be a string")
    if edition != "nova-2":
        raise fail("NVP-E-MANIFEST", f"unsupported edition '{edition}' for {name}")
    native = data.get("native")
    if native is not None and not isinstance(native, dict):
        raise fail("NVP-E-MANIFEST", "[native] must be a table")
    kind = "native" if isinstance(native, dict) else "nova"
    if expected_kind and kind != expected_kind:
        raise fail("NVP-E-IDENTITY", f"{root} is {kind}, expected {expected_kind}")
    build = data.get("build", {})
    if not isinstance(build, dict):
        raise fail("NVP-E-MANIFEST", f"[build] for {name} must be a table")
    _check_keys(build, {"target", "abi"}, "[build]")
    build_target, build_abi = build.get("target"), build.get("abi")
    if build_target is not None and not isinstance(build_target, str):
        raise fail("NVP-E-MANIFEST", f"build.target for {name} must be a string")
    if build_abi is not None and not isinstance(build_abi, str):
        raise fail("NVP-E-MANIFEST", f"build.abi for {name} must be a string")
    targets = section.get("targets", {})
    if not isinstance(targets, dict):
        raise fail("NVP-E-MANIFEST", f"package.targets for {name} must be a table")
    _check_keys(targets, {"main", "library"}, "[package.targets]")
    if any(not isinstance(item, str) for item in targets.values()):
        raise fail("NVP-E-MANIFEST", f"package targets for {name} must be strings")
    if any(is_absolute_reference(item) for item in targets.values()):
        raise fail("NVP-E-MANIFEST", f"package target paths for {name} must be relative")
    target = targets.get("main")
    interface = None
    native_compiler = native_standard = None
    native_sources: list[Path] = []
    native_include_dirs: list[Path] = []
    if kind == "native" and not isinstance(native.get("interface"), str):
        raise fail("NVP-E-NATIVE", f"native package {name} must declare an interface")
    if isinstance(native, dict) and native.get("interface"):
        _check_keys(native, {"interface", "compiler", "standard", "target", "abi",
                             "sources", "include_dirs"}, "[native]")
        if is_absolute_reference(native["interface"]):
            raise fail("NVP-E-NATIVE", f"native interface path must be relative: {native['interface']}")
        interface = canonical(root / native["interface"])
        if interface.suffix != ".novai":
            raise fail("NVP-E-NATIVE", "native interface file must use the .novai extension")
        if not under(interface, root) or not interface.is_file():
            raise fail("NVP-E-SOURCE", f"native interface is outside package or missing: {interface}")
        validate_native_interface(interface)
        compiler = native.get("compiler")
        standard = native.get("standard")
        if compiler not in ("cc", "cxx") or not isinstance(standard, str):
            raise fail("NVP-E-NATIVE", f"native package {name} must declare compiler and standard")
        if ((compiler == "cc" and standard not in ("c11", "c17"))
                or (compiler == "cxx" and standard != "c++17")):
            raise fail("NVP-E-NATIVE", f"unsupported native compiler standard {compiler}/{standard}")
        if native.get("target", SUPPORTED_TARGET) != SUPPORTED_TARGET or native.get("abi", SUPPORTED_ABI) != SUPPORTED_ABI:
            raise fail("NVP-E-NATIVE", f"native package {name} target/ABI does not match this build")
        native_compiler, native_standard = compiler, standard
        sources = native.get("sources", [])
        include_dirs = native.get("include_dirs", [])
        if not isinstance(sources, list) or not sources or any(not isinstance(item, str) for item in sources):
            raise fail("NVP-E-NATIVE", f"native package {name} needs a non-empty string sources list")
        if not isinstance(include_dirs, list) or any(not isinstance(item, str) for item in include_dirs):
            raise fail("NVP-E-NATIVE", f"native package {name} include_dirs must be strings")
        for source in sources:
            if is_absolute_reference(source):
                raise fail("NVP-E-NATIVE", f"native source path must be relative: {source}")
            source_path = canonical(root / source)
            if (not under(source_path, root) or not source_path.is_file()
                    or source_path.suffix.lower() not in ({".c"} if compiler == "cc"
                                                          else {".cc", ".cpp", ".cxx"})):
                raise fail("NVP-E-NATIVE", f"invalid native source for {compiler}: {source}")
            native_sources.append(source_path)
        for include in include_dirs:
            if is_absolute_reference(include):
                raise fail("NVP-E-NATIVE", f"native include path must be relative: {include}")
            include_path = canonical(root / include)
            if not under(include_path, root) or not include_path.is_dir():
                raise fail("NVP-E-NATIVE", f"invalid native include directory: {include}")
            native_include_dirs.append(include_path)
    deps: list[Dependency] = []
    raw_deps = data.get("dependencies", {})
    if not isinstance(raw_deps, dict):
        raise fail("NVP-E-MANIFEST", f"[dependencies] for {name} must be a table")
    for dep_name in sorted(raw_deps):
        raw = raw_deps[dep_name]
        if not NAME_RE.fullmatch(dep_name):
            raise fail("NVP-E-IDENTITY", f"invalid dependency name '{dep_name}'")
        if isinstance(raw, str):
            deps.append(Dependency(dep_name, version=raw, source="registry", registry="default"))
        elif isinstance(raw, dict):
            _check_keys(raw, {"version", "path", "registry", "git", "rev", "kind"},
                        f"dependency {dep_name}")
            source_fields = [key for key in ("path", "registry", "git") if key in raw]
            if len(source_fields) > 1:
                raise fail("NVP-E-MANIFEST", f"dependency {dep_name} declares multiple sources")
            if "path" in raw and not isinstance(raw["path"], str):
                raise fail("NVP-E-MANIFEST", f"dependency {dep_name} path must be a string")
            if "path" in raw and is_absolute_reference(raw["path"]):
                raise fail("NVP-E-MANIFEST", f"dependency {dep_name} path must be relative")
            if "version" in raw and not isinstance(raw["version"], str):
                raise fail("NVP-E-MANIFEST", f"dependency {dep_name} version must be a string")
            if "registry" in raw and not isinstance(raw["registry"], str):
                raise fail("NVP-E-MANIFEST", f"dependency {dep_name} registry must be a string")
            if "kind" in raw and raw["kind"] not in ("nova", "native"):
                raise fail("NVP-E-MANIFEST", f"dependency {dep_name} has invalid kind")
            if "git" in raw:
                revision = raw.get("rev")
                url = raw["git"]
                if not isinstance(url, str) or not isinstance(revision, str) or not re.fullmatch(
                        r"(?:[0-9a-f]{40}|[0-9a-f]{64})", revision):
                    raise fail("NVP-E-MANIFEST", f"git dependency {dep_name} needs a full immutable rev")
                parsed_url = urlparse(url)
                if parsed_url.scheme not in ("https", "file") or parsed_url.username or parsed_url.password:
                    raise fail("NVP-E-MANIFEST", f"git dependency {dep_name} URL must use HTTPS or file:// without credentials")
                if parsed_url.scheme == "https" and (not parsed_url.hostname or parsed_url.query or parsed_url.fragment):
                    raise fail("NVP-E-MANIFEST", f"invalid HTTPS git URL for {dep_name}")
                if parsed_url.scheme == "file" and (parsed_url.netloc not in ("", "localhost")
                                                       or not parsed_url.path or parsed_url.query
                                                       or parsed_url.fragment):
                    raise fail("NVP-E-MANIFEST", f"invalid file git URL for {dep_name}")
                if "version" in raw and not isinstance(raw["version"], str):
                    raise fail("NVP-E-MANIFEST", f"dependency {dep_name} version must be a string")
                deps.append(Dependency(dep_name, version=raw.get("version"),
                                       kind=str(raw.get("kind", "nova")), source="git",
                                       git_url=url, git_rev=revision))
                continue
            if "rev" in raw:
                raise fail("NVP-E-MANIFEST", f"dependency {dep_name} rev requires git source")
            path = canonical(root / raw["path"]) if "path" in raw else None
            source = "path" if path else "registry"
            deps.append(Dependency(
                dep_name, version=raw.get("version"), path=path,
                kind=str(raw.get("kind", "nova")), source=source,
                registry=raw.get("registry") if isinstance(raw.get("registry"), str) else None,
            ))
        else:
            raise fail("NVP-E-MANIFEST", f"dependency {dep_name} has invalid declaration")
    registries = data.get("registries", {})
    if not isinstance(registries, dict):
        raise fail("NVP-E-MANIFEST", "[registries] must be a table")
    for registry_name, config in registries.items():
        if not NAME_RE.fullmatch(registry_name) or not isinstance(config, dict):
            raise fail("NVP-E-MANIFEST", f"invalid registry declaration '{registry_name}'")
        _check_keys(config, {"index"}, f"registry {registry_name}")
        if not isinstance(config.get("index"), str):
            raise fail("NVP-E-MANIFEST", f"registry {registry_name} needs string index path")
        if is_absolute_reference(config["index"]):
            raise fail("NVP-E-MANIFEST", f"registry {registry_name} index path must be relative")
    workspace = data.get("workspace", {})
    if not isinstance(workspace, dict):
        raise fail("NVP-E-MANIFEST", "[workspace] must be a table")
    _check_keys(workspace, {"members", "default_members"}, "[workspace]")
    members = workspace.get("members", [])
    defaults = workspace.get("default_members")
    validated_defaults = members if defaults is None else defaults
    for label, values in (("members", members), ("default_members", validated_defaults)):
        if (not isinstance(values, list) or any(not isinstance(item, str) or not item
                                                for item in values)):
            raise fail("NVP-E-MANIFEST", f"workspace.{label} must be an array of relative package paths")
        if len(values) != len(set(values)):
            raise fail("NVP-E-MANIFEST", f"workspace.{label} contains duplicate paths")
        for item in values:
            if is_absolute_reference(item) or "*" in item or "?" in item:
                raise fail("NVP-E-MANIFEST", f"workspace.{label} contains an unsupported path: {item}")
            member_root = canonical(root / item)
            if (not under(member_root, root) or member_root == root
                    or not (member_root / "nvp.toml").is_file()):
                raise fail("NVP-E-MANIFEST", f"workspace member is missing or escapes workspace: {item}")
    if not set(validated_defaults).issubset(members):
        raise fail("NVP-E-MANIFEST", "workspace.default_members must be a subset of workspace.members")
    return Package(root, name, version, edition, kind, manifest_digest, deps, target,
                   interface, native_compiler, native_standard,
                   build_target=build_target, build_abi=build_abi,
                   native_sources=sorted(native_sources),
                   native_include_dirs=sorted(native_include_dirs),
                   workspace_members=list(members),
                   workspace_default_members=(list(defaults) if defaults is not None else None))


def validate_native_interface(path: Path) -> None:
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as error:
        raise fail("NVP-E-NATIVE", f"cannot read native interface {path}: {error}") from error
    lexical = re.compile(r"\s+|//[^\n]*|#[^\n]*|/\*[\s\S]*?\*/|"
                         r'"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'|'
                         r"[A-Za-z_][A-Za-z0-9_]*|->|::|<-|[^\s]")
    tokens: list[str] = []
    offset = 0
    for match in lexical.finditer(text):
        if match.start() != offset:
            raise fail("NVP-E-NATIVE", f"invalid token in {path} at byte {offset}")
        offset = match.end()
        token = match.group(0)
        if token.isspace() or token.startswith(("//", "#", "/*")):
            continue
        tokens.append(token)
    if offset != len(text):
        raise fail("NVP-E-NATIVE", f"invalid token in {path} at byte {offset}")
    if "async" in tokens:
        raise fail("NVP-E-NATIVE", f"async declarations are forbidden in {path}")

    index = 0
    aliases: dict[str, list[str]] = {}
    scan = 0
    while scan < len(tokens):
        if tokens[scan] == "class":
            scan += 1
            while scan < len(tokens) and tokens[scan] != "{":
                scan += 1
            if scan < len(tokens):
                depth = 1
                scan += 1
                while scan < len(tokens) and depth:
                    if tokens[scan] == "{":
                        depth += 1
                    elif tokens[scan] == "}":
                        depth -= 1
                    scan += 1
            continue
        if tokens[scan] == "type" and scan + 2 < len(tokens) and tokens[scan + 2] == "=":
            alias_name = tokens[scan + 1]
            start = scan + 3
            end = start
            nesting = 0
            while end < len(tokens):
                if tokens[end] in ("[", "("):
                    nesting += 1
                elif tokens[end] in ("]", ")"):
                    nesting -= 1
                elif tokens[end] == ";" and nesting == 0:
                    break
                end += 1
            if end < len(tokens):
                aliases[alias_name] = tokens[start:end]
                scan = end + 1
                continue
        scan += 1

    def expand_type(type_tokens: list[str], seen: frozenset[str] = frozenset()) -> list[str]:
        if not type_tokens:
            return []
        if type_tokens[0] == "const":
            type_tokens = type_tokens[1:]
        if type_tokens and type_tokens[0] == "&":
            return ["&", *expand_type(type_tokens[1:], seen)]
        if len(type_tokens) == 1 and type_tokens[0] in aliases:
            name = type_tokens[0]
            if name in seen:
                raise fail("NVP-E-NATIVE", f"cyclic type alias '{name}' in {path}")
            return expand_type(aliases[name], seen | {name})
        return type_tokens

    for alias_name in aliases:
        expand_type([alias_name])

    def error(message: str) -> NvpError:
        return fail("NVP-E-NATIVE", f"{message} in {path} near token {index + 1}")

    def statement(allow_initializer: bool, require_initializer: bool = False) -> None:
        nonlocal index
        stack: list[str] = []
        initialized = False
        closing = {")": "(", "]": "[", "}": "{"}
        while index < len(tokens):
            token = tokens[index]
            if token in ("{", "}"):
                raise error("bodies and nested blocks are forbidden in an interface")
            if token in ("(", "["):
                stack.append(token)
            elif token in closing:
                if not stack or stack.pop() != closing[token]:
                    raise error("unbalanced delimiters")
            elif token == "=" and not stack:
                initialized = True
                if not allow_initializer:
                    raise error("instance field initializers are forbidden")
            elif token == ";" and not stack:
                index += 1
                if require_initializer and not initialized:
                    raise error("static fields require an initializer")
                return
            index += 1
        raise error("declaration must end with ';'")

    def function(member: bool) -> None:
        nonlocal index
        index += 1
        if index >= len(tokens) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", tokens[index]):
            raise error("function declaration needs a name")
        constructor = tokens[index] == "__constructor__"
        if constructor and not member:
            raise error("constructor is only valid inside a class")
        index += 1
        begin = index
        statement(False)
        signature = tokens[begin:index - 1]
        if "(" not in signature or ")" not in signature:
            raise error("function declaration needs a parameter list")
        if constructor and "->" in signature:
            raise error("constructor cannot declare a return type")

    def class_declaration() -> None:
        nonlocal index
        index += 1
        if index >= len(tokens) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", tokens[index]):
            raise error("class declaration needs a name")
        index += 1
        while index < len(tokens) and tokens[index] != "{":
            if tokens[index] == ";":
                raise error("malformed class header")
            index += 1
        if index >= len(tokens):
            raise error("class body is missing")
        index += 1
        while index < len(tokens) and tokens[index] != "}":
            if tokens[index] not in ("public", "protected", "private"):
                raise error("members must appear inside an access group")
            index += 1
            if index >= len(tokens) or tokens[index] != "{":
                raise error("access group needs a body")
            index += 1
            while index < len(tokens) and tokens[index] != "}":
                static = tokens[index] == "static"
                if static:
                    index += 1
                override = index < len(tokens) and tokens[index] == "override"
                if override:
                    index += 1
                constant = index < len(tokens) and tokens[index] == "const"
                if constant:
                    index += 1
                if index < len(tokens) and tokens[index] == "function":
                    if constant:
                        raise error("const function is invalid")
                    if static and override:
                        raise error("static method cannot be override")
                    if (override and index + 1 < len(tokens)
                            and tokens[index + 1] == "__constructor__"):
                        raise error("constructor cannot be override")
                    if (static and index + 1 < len(tokens)
                            and tokens[index + 1] == "__constructor__"):
                        raise error("constructor cannot be static")
                    function(True)
                    continue
                if override:
                    raise error("override only applies to methods")
                if index >= len(tokens) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", tokens[index]):
                    raise error("class member must be a field or function")
                index += 1
                if index >= len(tokens) or tokens[index] != ":":
                    raise error("field needs a type")
                index += 1
                type_start = index
                statement(False)
                field_type = expand_type(tokens[type_start:index - 1])
                if not field_type:
                    raise error("field type is empty")
                if static and field_type not in (["bool"], ["char"], ["int"], ["float"]):
                    raise error("static fields must have a value type bool, char, int, or float")
                if not static and field_type[0] == "&":
                    raise error("instance fields cannot have reference types")
            if index >= len(tokens):
                raise error("access group is not closed")
            index += 1
        if index >= len(tokens):
            raise error("class is not closed")
        index += 1
        if index < len(tokens) and tokens[index] == ";":
            index += 1

    while index < len(tokens):
        token = tokens[index]
        if token == "function":
            function(False)
        elif token == "class":
            class_declaration()
        elif token in ("type", "const"):
            declaration = token
            index += 1
            statement(True, declaration == "const")
        else:
            raise error(f"unsupported top-level declaration '{token}'")


@dataclass
class ResolvedGraph:
    root: Package
    packages: dict[str, Package]
    workspace_build_roots: list[str] = field(default_factory=list)

    def ordered(self) -> list[Package]:
        return [self.packages[key] for key in sorted(self.packages)]

    def build_order(self) -> list[Package]:
        result: list[Package] = []
        visited: set[str] = set()
        def visit(package: Package) -> None:
            if package.name in visited:
                return
            visited.add(package.name)
            for dependency in sorted(package.dependencies, key=lambda item: item.name):
                child = self.packages.get(dependency.name)
                if child:
                    visit(child)
            result.append(package)
        roots = [self.packages[name] for name in self.workspace_build_roots
                 if name in self.packages]
        if not roots:
            roots = self.ordered()
        for package in roots:
            visit(package)
        return result

    def dependency_order(self, root: Package) -> list[Package]:
        result: list[Package] = []
        visited: set[str] = set()
        def visit(package: Package) -> None:
            for dependency in sorted(package.dependencies, key=lambda item: item.name):
                child = self.packages.get(dependency.name)
                if child and child.name not in visited:
                    visited.add(child.name)
                    visit(child)
                    result.append(child)
        visit(root)
        return result


MAX_ARCHIVE_FILES = 10000
MAX_ARCHIVE_FILE_SIZE = 64 * 1024 * 1024
MAX_ARCHIVE_TOTAL_SIZE = 512 * 1024 * 1024
MAX_ARCHIVE_BYTES = 512 * 1024 * 1024


@contextlib.contextmanager
def cache_lock(path: Path):
    lock = path.with_suffix(".lock")
    lock.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + 30
    descriptor = None
    while descriptor is None:
        try:
            descriptor = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            if time.monotonic() >= deadline:
                raise fail("NVP-E-CACHE", f"timed out waiting for cache lock: {lock}")
            time.sleep(0.05)
    try:
        yield
    finally:
        os.close(descriptor)
        lock.unlink(missing_ok=True)


def _safe_member_name(name: str) -> Path:
    if name in (".", "./"):
        return Path(".")
    if not name:
        raise fail("NVP-E-ARCHIVE", "empty archive path")
    if "\\" in name or re.match(r"^[A-Za-z]:", name):
        raise fail("NVP-E-ARCHIVE", f"non-portable archive path: {name!r}")
    candidate = Path(name)
    if candidate.is_absolute() or ".." in candidate.parts or not candidate.parts:
        raise fail("NVP-E-ARCHIVE", f"unsafe archive path: {name!r}")
    return candidate


def extract_archive(archive: Path, destination: Path) -> None:
    if archive.stat().st_size > MAX_ARCHIVE_BYTES:
        raise fail("NVP-E-ARCHIVE", "compressed archive exceeds size limit")
    temporary = Path(tempfile.mkdtemp(prefix="nvp-extract-", dir=destination.parent))
    count = total = 0
    seen: set[str] = set()
    try:
        with tarfile.open(archive, "r:*") as stream:
            members = stream.getmembers()
            if len(members) > MAX_ARCHIVE_FILES:
                raise fail("NVP-E-ARCHIVE", "archive contains too many entries")
            for member in members:
                relative = _safe_member_name(member.name)
                normalized = relative.as_posix().rstrip("/")
                if normalized in seen:
                    raise fail("NVP-E-ARCHIVE", f"duplicate archive path: {member.name}")
                seen.add(normalized)
                target = temporary / relative
                if member.isdir():
                    target.mkdir(parents=True, exist_ok=True)
                elif member.issym() or member.islnk():
                    if "\\" in member.linkname or re.match(r"^[A-Za-z]:", member.linkname):
                        raise fail("NVP-E-ARCHIVE", f"non-portable archive link: {member.name}")
                    link = Path(member.linkname)
                    resolved = (target.parent / link).resolve(strict=False)
                    if link.is_absolute() or not under(resolved, temporary):
                        raise fail("NVP-E-ARCHIVE", f"archive link escapes package root: {member.name}")
                    if member.islnk():
                        raise fail("NVP-E-ARCHIVE", "hard links are not supported in package archives")
                    raise fail("NVP-E-ARCHIVE", "symbolic links are not supported in package archives")
                elif member.isfile():
                    count += 1
                    if member.size > MAX_ARCHIVE_FILE_SIZE:
                        raise fail("NVP-E-ARCHIVE", f"archive file is too large: {member.name}")
                    total += member.size
                    if count > MAX_ARCHIVE_FILES or total > MAX_ARCHIVE_TOTAL_SIZE:
                        raise fail("NVP-E-ARCHIVE", "archive exceeds extraction limits")
                    target.parent.mkdir(parents=True, exist_ok=True)
                    source = stream.extractfile(member)
                    if source is None:
                        raise fail("NVP-E-ARCHIVE", f"cannot read archive entry: {member.name}")
                    with source, target.open("xb") as output:
                        shutil.copyfileobj(source, output)
                else:
                    raise fail("NVP-E-ARCHIVE", f"unsupported archive entry: {member.name}")
        manifests = list(temporary.rglob("nvp.toml"))
        if len(manifests) != 1:
            raise fail("NVP-E-ARCHIVE", "archive must contain exactly one nvp.toml")
        package_root = manifests[0].parent
        package_root.replace(destination)
    except (tarfile.TarError, OSError) as error:
        raise fail("NVP-E-ARCHIVE", f"cannot extract archive: {error}") from error
    finally:
        if temporary.exists():
            shutil.rmtree(temporary, ignore_errors=True)


def resolve_registry(project_root: Path, dependency: Dependency, target: str,
                     abi: str, offline: bool,
                     locked_entry: dict[str, Any] | None = None) -> tuple[Path, str]:
    data, _ = _read_manifest(project_root / "nvp.toml")
    registries = data.get("registries", {})
    registry_name = dependency.registry or "default"
    config = registries.get(registry_name) if isinstance(registries, dict) else None
    if not isinstance(config, dict) or not isinstance(config.get("index"), str):
        raise fail("NVP-E-REGISTRY", f"registry '{registry_name}' needs a local index path")
    if locked_entry and locked_entry.get("source_type") == "registry":
        locked_digest = locked_entry.get("archive_sha256")
        locked_version = locked_entry.get("version")
        if (isinstance(locked_digest, str) and re.fullmatch(r"[0-9a-f]{64}", locked_digest)
                and isinstance(locked_version, str)):
            locked_cache = project_root / ".nvp" / "cache" / "sha256" / locked_digest[:2] / locked_digest
            marker = locked_cache / ".nvp-archive-sha256"
            source_marker = locked_cache / ".nvp-source-sha256"
            if marker.is_file() and source_marker.is_file() and (locked_cache / "nvp.toml").is_file():
                package = load_package(locked_cache, dependency.kind)
                if (marker.read_text(encoding="ascii").strip() == locked_digest
                        and source_marker.read_text(encoding="ascii").strip() == package.source_digest
                        and package.name == dependency.name and package.version == locked_version):
                    return locked_cache, locked_digest
            if offline:
                raise fail("NVP-E-FETCH", f"frozen cache missing or corrupt for {dependency.name}@{locked_version}")
    index_path = canonical(project_root / config["index"])
    if not under(index_path, project_root.parent) or not index_path.is_file():
        raise fail("NVP-E-REGISTRY", f"local registry index not found or outside workspace root: {index_path}")
    try:
        index = json.loads(index_path.read_text(encoding="utf-8"),
                            object_pairs_hook=_unique_json_object)
    except (OSError, UnicodeDecodeError, ValueError) as error:
        raise fail("NVP-E-REGISTRY", f"invalid registry index {index_path}: {error}") from error
    if not isinstance(index, dict) or index.get("format") != 1 or not isinstance(index.get("packages"), dict):
        raise fail("NVP-E-REGISTRY", "registry index must use format 1 and contain packages")
    if set(index) != {"format", "packages"}:
        raise fail("NVP-E-REGISTRY", "registry index contains unknown fields")
    candidates = index["packages"].get(dependency.name)
    if not isinstance(candidates, list):
        raise fail("NVP-E-REGISTRY", f"registry has no package '{dependency.name}'")
    usable = []
    seen_versions: set[str] = set()
    for candidate in candidates:
        if not isinstance(candidate, dict):
            raise fail("NVP-E-REGISTRY", f"invalid candidate for {dependency.name}")
        if set(candidate) - {"version", "archive", "sha256", "target", "abi", "kind"}:
            raise fail("NVP-E-REGISTRY", f"candidate has unknown fields for {dependency.name}")
        version = candidate.get("version")
        digest = candidate.get("sha256")
        archive_name = candidate.get("archive")
        if (not isinstance(version, str) or not VERSION_RE.fullmatch(version)
                or not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest)
                or not isinstance(archive_name, str) or not archive_name):
            raise fail("NVP-E-REGISTRY", f"invalid candidate metadata for {dependency.name}")
        parse_version(version)
        if version in seen_versions:
            raise fail("NVP-E-REGISTRY", f"duplicate version {version} for {dependency.name}")
        seen_versions.add(version)
        if candidate.get("target", target) != target or candidate.get("abi", abi) != abi:
            continue
        if candidate.get("kind", dependency.kind) != dependency.kind:
            continue
        if locked_entry and (version != locked_entry.get("version")
                             or digest != locked_entry.get("archive_sha256")):
            continue
        if dependency.version and not satisfies(version, dependency.version):
            continue
        usable.append(candidate)
    if not usable:
        raise fail("NVP-E-REGISTRY", f"no compatible version of {dependency.name} satisfies {dependency.version or '*'}")
    selected = max(usable, key=lambda item: (version_key(item["version"]), item["version"]))
    cache_root = project_root / ".nvp" / "cache" / "sha256" / selected["sha256"][:2]
    cached = cache_root / selected["sha256"]
    ensure_no_symlink_components(project_root, cached)
    if _cached_source(project_root, dependency, selected["version"], selected["sha256"]):
        return cached, selected["sha256"]
    with cache_lock(cached):
        # A concurrent resolver may have populated the entry after our first
        # unlocked lookup but before we acquired its publication lock.
        marker = cached / ".nvp-archive-sha256"
        source_marker = cached / ".nvp-source-sha256"
        if (cached / "nvp.toml").is_file() and marker.is_file() and source_marker.is_file():
            try:
                current = load_package(cached, dependency.kind)
                if (marker.read_text(encoding="ascii").strip() == selected["sha256"]
                        and source_marker.read_text(encoding="ascii").strip() == current.source_digest
                        and current.name == dependency.name
                        and current.version == selected["version"]):
                    return cached, selected["sha256"]
            except (OSError, UnicodeError, NvpError):
                pass
            shutil.rmtree(cached, ignore_errors=True)
        if offline:
            raise fail("NVP-E-FETCH", f"offline cache missing {dependency.name}@{selected['version']} sha256:{selected['sha256']}")
        archive_path = canonical(index_path.parent / selected["archive"])
        if not under(archive_path, index_path.parent) or not archive_path.is_file():
            raise fail("NVP-E-REGISTRY", f"registry archive missing or outside registry: {archive_path}")
        if archive_path.stat().st_size > MAX_ARCHIVE_BYTES:
            raise fail("NVP-E-ARCHIVE", "compressed archive exceeds size limit")
        cache_root.mkdir(parents=True, exist_ok=True)
        stage_parent = Path(tempfile.mkdtemp(prefix="nvp-source-", dir=cache_root))
        stage = stage_parent / "package"
        try:
            staged_archive = stage_parent / "archive.tar"
            shutil.copyfile(archive_path, staged_archive)
            if sha256_file(staged_archive) != selected["sha256"]:
                raise fail("NVP-E-INTEGRITY", f"archive SHA-256 mismatch for {dependency.name}@{selected['version']}")
            extract_archive(staged_archive, stage)
            package = load_package(stage, dependency.kind)
            if package.name != dependency.name or package.version != selected["version"]:
                raise fail("NVP-E-INTEGRITY", "archive package identity does not match registry index")
            source_digest = package.source_digest
            (stage / ".nvp-archive-sha256").write_text(selected["sha256"] + "\n", encoding="ascii")
            (stage / ".nvp-source-sha256").write_text(source_digest + "\n", encoding="ascii")
            stage.replace(cached)
        finally:
            shutil.rmtree(stage_parent, ignore_errors=True)
    return cached, selected["sha256"]


def _cached_source(project_root: Path, dependency: Dependency, version: str,
                  archive_digest: str) -> Path | None:
    cached = project_root / ".nvp" / "cache" / "sha256" / archive_digest[:2] / archive_digest
    ensure_no_symlink_components(project_root, cached)
    with cache_lock(cached):
        marker = cached / ".nvp-archive-sha256"
        source_marker = cached / ".nvp-source-sha256"
        if not ((cached / "nvp.toml").is_file() and marker.is_file() and source_marker.is_file()):
            return None
        try:
            package = load_package(cached, dependency.kind)
            if (marker.read_text(encoding="ascii").strip() == archive_digest
                    and source_marker.read_text(encoding="ascii").strip() == package.source_digest
                    and package.name == dependency.name and package.version == version):
                return cached
        except (OSError, UnicodeError, NvpError):
            pass
        shutil.rmtree(cached, ignore_errors=True)
    return None


def resolve_git(project_root: Path, dependency: Dependency, target: str, abi: str,
                offline: bool, allow_network: bool,
                locked_entry: dict[str, Any] | None = None) -> tuple[Path, str, str]:
    assert dependency.git_url and dependency.git_rev
    revision = dependency.git_rev
    if locked_entry and locked_entry.get("source_type") == "git":
        if (locked_entry.get("git_revision") != revision
                or locked_entry.get("source") != f"git:{dependency.git_url}#{revision}"):
            raise fail("NVP-E-LOCK", f"git source drift for {dependency.name}")
        digest = locked_entry.get("archive_sha256")
        version = locked_entry.get("version")
        if isinstance(digest, str) and re.fullmatch(r"[0-9a-f]{64}", digest) and isinstance(version, str):
            cached = _cached_source(project_root, dependency, version, digest)
            if cached:
                return cached, digest, revision
            if offline:
                raise fail("NVP-E-FETCH", f"frozen git cache missing for {dependency.name}@{revision}")
    parsed = urlparse(dependency.git_url)
    local = parsed.scheme == "file"
    git = shutil.which("git")
    if not git:
        raise fail("NVP-E-TOOLCHAIN", "git executable is required for git dependencies")
    url_key = hashlib.sha256(dependency.git_url.encode()).hexdigest()
    repo = project_root / ".nvp" / "cache" / "git" / f"{url_key}.git"
    ensure_no_symlink_components(project_root, repo)
    repo.parent.mkdir(parents=True, exist_ok=True)
    environment = {
        "PATH": os.defpath,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_ALLOW_PROTOCOL": "https:file",
        "LC_ALL": "C", "LANG": "C",
    }
    with cache_lock(repo):
        if not repo.is_dir():
            init = subprocess.run([git, "-c", f"init.templateDir={os.devnull}",
                                   "init", "--bare", str(repo)], check=False,
                                  capture_output=True, text=True, env=environment, timeout=30)
            if init.returncode:
                raise fail("NVP-E-GIT", f"cannot initialize git cache: {init.stderr.strip()}")
        has_commit = subprocess.run(
            [git, "--git-dir", str(repo), "cat-file", "-e", f"{revision}^{{commit}}"],
            check=False, capture_output=True, text=True, env=environment, timeout=30)
        if has_commit.returncode:
            if not local and (offline or not allow_network):
                raise fail("NVP-E-FETCH", f"HTTPS git fetch for {dependency.name} requires --allow-network and online mode")
            fetch = subprocess.run([
                git, "-c", f"core.hooksPath={os.devnull}", "--git-dir", str(repo),
                "fetch", "--no-tags", "--no-recurse-submodules", "--depth=1",
                dependency.git_url, revision,
            ], check=False, capture_output=True, text=True, env=environment, timeout=300)
            if fetch.returncode:
                raise fail("NVP-E-GIT", f"cannot fetch pinned git revision: {fetch.stderr.strip()}")
        resolved = subprocess.run(
            [git, "--git-dir", str(repo), "rev-parse", f"{revision}^{{commit}}"],
            check=False, capture_output=True, text=True, env=environment, timeout=30)
        if resolved.returncode or resolved.stdout.strip() != revision:
            raise fail("NVP-E-GIT", f"git revision is not the requested commit: {revision}")
        cache_root = project_root / ".nvp" / "cache" / "sha256"
        cache_root.mkdir(parents=True, exist_ok=True)
        stage_parent = Path(tempfile.mkdtemp(prefix="nvp-git-archive-", dir=cache_root))
        archive = stage_parent / "source.tar"
        try:
            error_path = stage_parent / "archive.stderr"
            command = [git, "--git-dir", str(repo), "archive", "--format=tar", revision]
            with archive.open("wb") as output, error_path.open("wb") as error_output:
                process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=error_output,
                                           env=environment)
                assert process.stdout is not None
                total = 0
                archive_deadline = time.monotonic() + 300
                while True:
                    if time.monotonic() >= archive_deadline:
                        process.kill()
                        process.wait()
                        raise fail("NVP-E-GIT", "git archive timed out")
                    chunk = process.stdout.read(1024 * 1024)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > MAX_ARCHIVE_BYTES:
                        process.kill()
                        process.wait()
                        raise fail("NVP-E-ARCHIVE", "git source archive exceeds size limit")
                    output.write(chunk)
                process.stdout.close()
                return_code = process.wait(timeout=300)
            if return_code:
                message = error_path.read_text(encoding="utf-8", errors="replace").strip()
                raise fail("NVP-E-GIT", f"cannot archive git revision: {message}")
            if archive.stat().st_size > MAX_ARCHIVE_BYTES:
                raise fail("NVP-E-ARCHIVE", "git source archive exceeds size limit")
            digest = sha256_file(archive)
            cached = project_root / ".nvp" / "cache" / "sha256" / digest[:2] / digest
            ensure_no_symlink_components(project_root, cached)
            with cache_lock(cached):
                valid = False
                if ((cached / "nvp.toml").is_file()
                        and (cached / ".nvp-archive-sha256").is_file()
                        and (cached / ".nvp-source-sha256").is_file()):
                    try:
                        cached_package = load_package(cached, dependency.kind)
                        valid = ((cached / ".nvp-archive-sha256").read_text(encoding="ascii").strip() == digest
                                 and (cached / ".nvp-source-sha256").read_text(encoding="ascii").strip()
                                 == cached_package.source_digest
                                 and cached_package.name == dependency.name)
                    except (OSError, UnicodeError, NvpError):
                        valid = False
                if not valid:
                    shutil.rmtree(cached, ignore_errors=True)
                    cached.parent.mkdir(parents=True, exist_ok=True)
                    stage = stage_parent / "package"
                    extract_archive(archive, stage)
                    package = load_package(stage, dependency.kind)
                    if package.name != dependency.name:
                        raise fail("NVP-E-INTEGRITY", f"git source contains package '{package.name}', expected '{dependency.name}'")
                    if dependency.version and not satisfies(package.version, dependency.version):
                        raise fail("NVP-E-RESOLVE", f"git package version {package.version} does not satisfy {dependency.version}")
                    source_digest = package.source_digest
                    (stage / ".nvp-archive-sha256").write_text(digest + "\n", encoding="ascii")
                    (stage / ".nvp-source-sha256").write_text(source_digest + "\n", encoding="ascii")
                    stage.replace(cached)
                package = load_package(cached, dependency.kind)
                if package.name != dependency.name:
                    raise fail("NVP-E-INTEGRITY", "cached git package identity mismatch")
                return cached, digest, revision
        finally:
            shutil.rmtree(stage_parent, ignore_errors=True)


class Resolver:
    def __init__(self, root: Path, target: str, abi: str, offline: bool = False,
                 locked: bool = False, allow_network: bool = False,
                 update_packages: set[str] | None = None):
        self.root = canonical(root)
        self.target = target
        self.abi = abi
        self.offline = offline
        self.locked = locked
        self.allow_network = allow_network
        self.update_packages = update_packages
        self.locked_packages: dict[str, dict[str, Any]] = {}
        self.packages: dict[str, Package] = {}
        self.visiting: list[str] = []
        self.source_roots: dict[tuple[str, str], Path] = {}
        self.workspace_build_roots: list[str] = []
        self.workspace_source_paths: dict[Path, str] = {}

    def resolve(self) -> ResolvedGraph:
        if self.target != SUPPORTED_TARGET:
            raise fail("NVP-E-RESOLVE", f"unsupported target '{self.target}'")
        if self.abi != SUPPORTED_ABI:
            raise fail("NVP-E-RESOLVE", f"unsupported ABI profile '{self.abi}'")
        root = load_package(self.root)
        if self.locked or self.update_packages is not None:
            lock_path = self.root / "nvp.lock"
            if not lock_path.is_file():
                raise fail("NVP-E-LOCK", f"lock file not found: {lock_path}")
            try:
                lock_data = tomllib.loads(lock_path.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as error:
                raise fail("NVP-E-LOCK", f"cannot read lock file: {error}") from error
            if (lock_data.get("lock_format") != LOCK_FORMAT or lock_data.get("target") != self.target
                    or lock_data.get("abi") != self.abi or not isinstance(lock_data.get("package"), list)):
                raise fail("NVP-E-LOCK", "lock format, target, ABI, or package table is invalid")
            for item in lock_data["package"]:
                if not isinstance(item, dict) or not isinstance(item.get("name"), str):
                    raise fail("NVP-E-LOCK", "lock contains invalid package entry")
                if item["name"] in self.locked_packages:
                    raise fail("NVP-E-LOCK", f"duplicate package in lock: {item['name']}")
                self.locked_packages[item["name"]] = item
            root_entry = self.locked_packages.get(root.name)
            if (not root_entry or root_entry.get("version") != root.version
                    or root_entry.get("manifest_sha256") != root.manifest_digest
                    or root_entry.get("source") != "workspace:."):
                raise fail("NVP-E-LOCK", "root package does not match nvp.lock")
        root.source_type = "workspace"
        root.source_reference = "workspace:."
        if root.build_target not in (None, self.target) or root.build_abi not in (None, self.abi):
            raise fail("NVP-E-RESOLVE", "manifest build target/ABI does not match selected target/ABI")
        for relative in root.workspace_members:
            self.workspace_source_paths[canonical(root.root / relative)] = Path(relative).as_posix()
        self._visit(root)
        member_names: set[str] = set()
        for relative in root.workspace_members:
            member = load_package(root.root / relative)
            if member.name == root.name or member.name in member_names:
                raise fail("NVP-E-MANIFEST", f"duplicate workspace package identity: {member.name}")
            member_names.add(member.name)
            member.source_type = "workspace"
            member.source_reference = "workspace:" + Path(relative).as_posix()
            if member.build_target not in (None, self.target) or member.build_abi not in (None, self.abi):
                raise fail("NVP-E-RESOLVE", f"{member.identity} target/ABI does not match selected target/ABI")
            self._visit(member)
            if self.locked or self.update_packages is not None:
                entry = self.locked_packages.get(member.name)
                if (not entry or entry.get("version") != member.version
                        or entry.get("source") != member.source_reference
                        or entry.get("source_type") != "workspace"
                        or entry.get("manifest_sha256") != member.manifest_digest
                        or entry.get("source_sha256") != member.source_digest):
                    raise fail("NVP-E-LOCK", f"workspace member drift for {member.identity}")
        selected_names = (root.workspace_members if root.workspace_default_members is None
                          else root.workspace_default_members)
        self.workspace_build_roots = [root.name]
        for relative in selected_names:
            selected = load_package(root.root / relative)
            self.workspace_build_roots.append(selected.name)
        return ResolvedGraph(root, self.packages, self.workspace_build_roots)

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
            if (existing.manifest_digest != package.manifest_digest
                    or existing.resolved_source_digest != package.source_digest):
                raise fail("NVP-E-RESOLVE",
                           f"package {package.name}@{package.version} resolves to different contents")
            return
        package.resolved_source_digest = package.source_digest
        self.packages[package.name] = package
        self.visiting.append(package.identity)
        for dep in package.dependencies:
            registry_digest = None
            git_revision = None
            if dep.path is None:
                pin_dependency = (self.locked or
                                  (self.update_packages is not None
                                   and dep.name not in self.update_packages
                                   and dep.name in self.locked_packages))
                locked_entry = self.locked_packages.get(dep.name) if pin_dependency else None
                if dep.source == "registry":
                    child_root, registry_digest = resolve_registry(
                        self.root, dep, self.target, self.abi, self.offline, locked_entry)
                elif dep.source == "git":
                    child_root, registry_digest, git_revision = resolve_git(
                        self.root, dep, self.target, self.abi, self.offline,
                        self.allow_network, locked_entry)
                else:
                    raise fail("NVP-E-FETCH", f"source for {dep.name} is not implemented")
            else:
                child_root = dep.path
            # A package may refer to a sibling package in a workspace directory,
            # but never to a path above that workspace root.
            if dep.path is not None and not under(dep.path, self.root.parent):
                raise fail("NVP-E-SOURCE",
                           f"path dependency {dep.name} escapes the project root: {dep.path}")
            child = load_package(child_root, dep.kind)
            if child.name != dep.name:
                raise fail("NVP-E-IDENTITY",
                           f"dependency '{dep.name}' resolved to package '{child.name}'")
            if child.build_target not in (None, self.target) or child.build_abi not in (None, self.abi):
                raise fail("NVP-E-RESOLVE", f"{child.identity} target/ABI does not match selected target/ABI")
            workspace_relative = self.workspace_source_paths.get(canonical(child.root))
            child.source_type = "workspace" if workspace_relative else dep.source
            child.archive_sha256 = registry_digest
            child.git_revision = git_revision
            if workspace_relative:
                child.source_reference = "workspace:" + workspace_relative
            elif dep.source == "registry":
                child.source_reference = f"registry:{dep.registry or 'default'}"
            elif dep.source == "git":
                child.source_reference = f"git:{dep.git_url}#{git_revision}"
            else:
                child.source_reference = "path:" + Path(
                    os.path.relpath(child.root, package.root)).as_posix()
            pin_dependency = (self.locked or
                              (self.update_packages is not None
                               and child.name not in self.update_packages
                               and child.name in self.locked_packages))
            if pin_dependency:
                locked_entry = self.locked_packages.get(child.name)
                if (not locked_entry or locked_entry.get("source") != child.source_reference
                        or locked_entry.get("source_type") != child.source_type
                        or (child.source_type == "registry"
                            and locked_entry.get("archive_sha256") != registry_digest)
                        or (child.source_type == "git"
                            and (locked_entry.get("archive_sha256") != registry_digest
                                 or locked_entry.get("git_revision") != git_revision))):
                    raise fail("NVP-E-LOCK", f"source drift for {child.identity}")
            if dep.version and not satisfies(child.version, dep.version):
                raise fail("NVP-E-RESOLVE",
                           f"{package.identity} requires {dep.name} {dep.version}, "
                           f"found {child.version}")
            if pin_dependency:
                locked_entry = self.locked_packages.get(child.name)
                if not locked_entry or locked_entry.get("version") != child.version:
                    raise fail("NVP-E-LOCK", f"{child.identity} is not selected by nvp.lock")
                if (locked_entry.get("manifest_sha256") != child.manifest_digest
                        or locked_entry.get("source_sha256") != child.source_digest):
                    raise fail("NVP-E-LOCK", f"locked content changed for {child.identity}")
            self.source_roots[(child.name, child.version)] = child.root
            self._visit(child)
        self.visiting.pop()


def manifest_line(graph: ResolvedGraph) -> list[dict[str, Any]]:
    return [{
        "name": package.name,
        "version": package.version,
        "kind": package.kind,
        "root": Path(os.path.relpath(package.root, graph.root.root)).as_posix(),
        "manifest_sha256": package.manifest_digest,
        "source_sha256": package.resolved_source_digest or package.source_digest,
        "modules": [Path(os.path.relpath(path, graph.root.root)).as_posix()
                    for path in package.modules()] if package.kind == "nova" else [],
        "interface": Path(os.path.relpath(package.interface, graph.root.root)).as_posix()
                     if package.interface else None,
        "native": ({
            "compiler": package.native_compiler,
            "standard": package.native_standard,
            "target": SUPPORTED_TARGET,
            "abi": SUPPORTED_ABI,
            "interface_sha256": sha256_file(package.interface) if package.interface else None,
            "sources": [{"path": Path(os.path.relpath(path, package.root)).as_posix(),
                         "sha256": sha256_file(path)} for path in package.native_sources],
        } if package.kind == "native" else None),
    } for package in graph.ordered()]


def lock_text(graph: ResolvedGraph, target: str, abi: str) -> str:
    lines = [
        f"lock_format = {LOCK_FORMAT}",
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
            f"source = {toml_quote(package.source_reference or package.source_type)}",
            f"source_type = {toml_quote(package.source_type)}",
            *( [f"archive_sha256 = {toml_quote(package.archive_sha256)}"]
               if package.archive_sha256 else [] ),
            *( [f"git_revision = {toml_quote(package.git_revision)}"]
               if package.git_revision else [] ),
            f"manifest_sha256 = {toml_quote(package.manifest_digest)}",
            f"source_sha256 = {toml_quote(package.resolved_source_digest or package.source_digest)}",
            "",
        ]
    return "\n".join(lines)


def write_atomic(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    previous_mode = path.stat().st_mode & 0o777 if path.exists() else 0o644
    temporary: Path | None = None
    try:
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=path.parent,
                                         delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        temporary.chmod(previous_mode)
        temporary.replace(path)
        directory_fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    finally:
        if temporary and temporary.exists():
            temporary.unlink(missing_ok=True)


def write_plan(graph: ResolvedGraph, build_root: Path, target: str, abi: str,
               manifest_digest: str, lock_digest: str) -> Path:
    output = build_root / target / "nvp-build.json"
    ensure_no_symlink_components(graph.root.root, output)
    payload = {
        "schema": 1,
        "target": target,
        "abi": abi,
        "runtime_profile": abi,
        "nvp_version": NVP_VERSION,
        "manifest_sha256": manifest_digest,
        "lock_sha256": lock_digest,
        "toolchain": {
            "nvp": {"path": str(Path(__file__).resolve()),
                    "sha256": sha256_file(Path(__file__).resolve()),
                    "version": NVP_VERSION},
            "nvc": None, "backend": None, "backend_bridge": None,
        },
        "dependency_graph": {
            package.name: sorted(dependency.name for dependency in package.dependencies)
            for package in graph.ordered()
        },
        "linker": {"status": "unavailable", "required": "nvld"},
        "packages": manifest_line(graph),
        "link_inputs": [],
        "native_link_inputs": [],
        "cache_hits": [],
        "cache_misses": [],
        "native_cache_hits": [],
        "native_cache_misses": [],
    }
    write_atomic(output, json.dumps(payload, indent=2, ensure_ascii=False) + "\n")
    return output


def write_link_failure(plan_path: Path, stage: str, error: NvpError,
                       root_package: Package, output: Path) -> None:
    """Record an attempted link that did not produce a verified executable."""
    try:
        plan = json.loads(plan_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    if stage == "tools":
        status = "unavailable"
    elif stage in ("capabilities", "link_inputs"):
        status = "rejected"
    else:
        status = "failed"
    state: dict[str, Any] = {"present": output.is_file()}
    if state["present"]:
        state["size"] = output.stat().st_size
        state["sha256"] = sha256_file(output)
    plan["linker"] = {
        "status": status,
        "required": "nvld",
        "stage": stage,
        "error": {"code": error.code, "message": str(error)},
        "root_package": root_package.name,
        "output": str(output),
        "output_state": state,
    }
    try:
        write_atomic(plan_path, json.dumps(plan, indent=2, ensure_ascii=False) + "\n")
    except OSError:
        pass


def compile_graph(graph: ResolvedGraph, build_root: Path, target: str, abi: str,
                  nvc: str, entrypoint: bool, backend: str | None,
                  backend_bridge: Path, passes: list[str]) -> None:
    target_root = build_root / target
    ensure_no_symlink_components(graph.root.root, target_root)
    target_root.mkdir(parents=True, exist_ok=True)
    plan = json.loads((target_root / "nvp-build.json").read_text(encoding="utf-8"))
    plan["toolchain"]["nvc"] = _tool_metadata(nvc)
    if backend:
        plan["toolchain"]["backend"] = _tool_metadata(backend)
        plan["toolchain"]["backend_bridge"] = {
            "path": str(backend_bridge.resolve()), "sha256": sha256_file(backend_bridge)}
    dependency_exports: dict[str, str] = {}
    for package in graph.build_order():
        if package.kind != "nova":
            continue
        _verify_package_snapshot(package)
        modules = package.modules()
        if not modules:
            raise fail("NVP-E-SOURCE", f"{package.identity} has no Nova modules")
        output = target_root / f"{package.name}.ll"
        manifest = target_root / f"{package.name}.ll.json"
        backend_output = target_root / f"{package.name}.o" if backend else None
        dependency_digest = hashlib.sha256(json.dumps(
            {name: dependency_exports[name] for name in sorted(dependency_exports)
             if any(item.name == name for item in package.dependencies)},
            sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        cache_inputs = {
            "source_sha256": package.source_digest,
            "manifest_sha256": package.manifest_digest,
        "source_type": package.source_type,
        "archive_sha256": package.archive_sha256,
        "git_revision": package.git_revision,
            "dependency_export_sha256": dependency_digest,
            "compiler": plan["toolchain"]["nvc"],
            "backend": plan["toolchain"]["backend"] if backend else None,
            "backend_bridge_sha256": (plan["toolchain"]["backend_bridge"]["sha256"]
                                       if backend else None),
            "nvp_pipeline": {"version": NVP_VERSION,
                             "sha256": sha256_file(Path(__file__).resolve()),
                             "python": list(sys.version_info[:3])},
            "target": target, "abi": abi, "pass_configuration": passes,
            "entrypoint": bool(entrypoint and package is graph.root),
        }
        cache_key = hashlib.sha256(json.dumps(cache_inputs, sort_keys=True,
            separators=(",", ":")).encode()).hexdigest()
        cache_entry = build_root.parent / "cache" / "artifacts" / cache_key
        ensure_no_symlink_components(graph.root.root, cache_entry)
        if _restore_artifact_cache(cache_entry, cache_inputs, output, manifest, backend_output):
            _verify_package_snapshot(package)
            _verify_tool_snapshot(nvc, plan["toolchain"]["nvc"])
            if backend:
                _verify_tool_snapshot(backend, plan["toolchain"]["backend"])
            plan["cache_hits"].append(package.name)
            plan["link_inputs"].append(_link_input(package.name, output, manifest, backend_output))
            dependency_exports[package.name] = sha256_file(manifest)
            continue
        plan["cache_misses"].append(package.name)
        command = [nvc, "--target", target, "--package", package.name,
                   "--output", str(output), "--manifest", str(manifest)]
        for pass_name in passes:
            command.extend(("--pass", pass_name))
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
            "artifacts": [
                {"path": str(output), "sha256": sha256_file(output)},
                {"path": str(manifest), "sha256": sha256_file(manifest)},
            ],
        }
        if backend_output:
            backend_result = subprocess.run([
                sys.executable, str(backend_bridge), "--backend", backend,
                "--input", str(output), "--manifest", str(manifest),
                "--output", str(backend_output), "--emit", "obj",
            ], check=False)
            if backend_result.returncode:
                raise fail("NVP-E-COMPILE", f"backend failed for {package.identity}")
        _verify_package_snapshot(package)
        _verify_tool_snapshot(nvc, plan["toolchain"]["nvc"])
        if backend:
            _verify_tool_snapshot(backend, plan["toolchain"]["backend"])
        _store_artifact_cache(cache_entry, cache_inputs, output, manifest, backend_output)
        plan["link_inputs"].append(_link_input(package.name, output, manifest, backend_output))
        dependency_exports[package.name] = sha256_file(manifest)
    write_atomic(target_root / "nvp-build.json",
                 json.dumps(plan, indent=2, ensure_ascii=False) + "\n")


def compile_native_graph(graph: ResolvedGraph, build_root: Path, target: str, abi: str,
                         cc: str | None, cxx: str | None,
                         plan_path: Path) -> None:
    target_root = build_root / target
    ensure_no_symlink_components(graph.root.root, target_root)
    plan = json.loads(plan_path.read_text(encoding="utf-8"))
    native_packages = [package for package in graph.build_order() if package.kind == "native"]
    plan["toolchain"]["native"] = {}
    environment = {"PATH": os.defpath, "LC_ALL": "C", "LANG": "C"}
    for family, executable in (("cc", cc), ("cxx", cxx)):
        if any(package.native_compiler == family for package in native_packages):
            if not executable:
                raise fail("NVP-E-NATIVE", f"native {family} compiler must be explicitly provided")
            plan["toolchain"]["native"][family] = _tool_metadata(executable)
    for package in native_packages:
        _verify_package_snapshot(package)
        executable = cc if package.native_compiler == "cc" else cxx
        assert executable is not None
        tool = plan["toolchain"]["native"][package.native_compiler]
        include_inputs = [{"path": Path(os.path.relpath(directory, package.root)).as_posix(),
                           "files": _directory_digest(directory)}
                          for directory in package.native_include_dirs]
        cache_inputs = {
            "schema": 1,
            "package": package.name,
            "source_sha256": package.resolved_source_digest,
            "manifest_sha256": package.manifest_digest,
            "interface_sha256": sha256_file(package.interface),
            "compiler": tool,
            "standard": package.native_standard,
            "target": target,
            "abi": abi,
            "compiler_flags": (["-fPIC", "-fno-exceptions"]
                               if package.native_compiler == "cxx" else ["-fPIC"]),
            "sources": [{"path": path.relative_to(package.root).as_posix(),
                         "sha256": sha256_file(path)} for path in package.native_sources],
            "include_inputs": include_inputs,
            "nvp_sha256": sha256_file(Path(__file__).resolve()),
        }
        package_objects: list[dict[str, str]] = []
        for index, source in enumerate(package.native_sources):
            compiler_dependencies = _native_dependencies(
                executable, package, source, target, environment)
            _verify_tool_snapshot(executable, tool)
            _verify_native_dependencies(package, compiler_dependencies)
            object_inputs = dict(cache_inputs)
            object_inputs["current_source"] = {
                "path": source.relative_to(package.root).as_posix(),
                "sha256": sha256_file(source),
            }
            object_inputs["compiler_dependencies"] = compiler_dependencies
            key = hashlib.sha256(json.dumps(object_inputs, sort_keys=True,
                                            separators=(",", ":")).encode()).hexdigest()
            cache_entry = build_root.parent / "cache" / "artifacts" / f"native-{key}"
            ensure_no_symlink_components(graph.root.root, cache_entry)
            object_name = f"{package.name}_{index}_{source.stem}.o"
            output = target_root / object_name
            if _restore_native_cache(cache_entry, object_inputs, output):
                _verify_package_snapshot(package)
                _verify_native_dependencies(package, compiler_dependencies)
                _verify_tool_snapshot(executable, tool)
                plan["native_cache_hits"].append(f"{package.name}:{source.name}")
            else:
                plan["native_cache_misses"].append(f"{package.name}:{source.name}")
                stage = Path(tempfile.mkdtemp(prefix="nvp-native-", dir=target_root))
                staged_object = stage / object_name
                command = [executable, f"--target={target}",
                           f"-std={package.native_standard}", *cache_inputs["compiler_flags"],
                           "-c", str(source),
                           "-o", str(staged_object)]
                for directory in package.native_include_dirs:
                    command.extend(("-I", str(directory)))
                try:
                    result = subprocess.run(command, check=False, stdin=subprocess.DEVNULL,
                                            env=environment, timeout=300)
                    if result.returncode or not staged_object.is_file() or staged_object.stat().st_size == 0:
                        raise fail("NVP-E-NATIVE", f"native compiler failed for {package.identity}:{source.name}")
                    _verify_package_snapshot(package)
                    _verify_native_dependencies(package, compiler_dependencies)
                    _verify_tool_snapshot(executable, tool)
                    staged_object.replace(output)
                    _store_native_cache(cache_entry, object_inputs, output)
                except subprocess.TimeoutExpired as error:
                    raise fail("NVP-E-NATIVE", f"native compile timed out for {package.identity}:{source.name}") from error
                finally:
                    shutil.rmtree(stage, ignore_errors=True)
            package_objects.append({"path": str(output), "sha256": sha256_file(output)})
        plan["native_link_inputs"].append({
            "package": package.name,
            "interface_sha256": sha256_file(package.interface),
            "compiler": tool,
            "standard": package.native_standard,
            "target": target,
            "abi": abi,
            "inputs": cache_inputs["sources"],
            "compiler_dependencies": compiler_dependencies,
            "objects": package_objects,
        })
    write_atomic(plan_path, json.dumps(plan, indent=2, ensure_ascii=False) + "\n")


def compile_link_dependencies(graph: ResolvedGraph, build_root: Path, target: str,
                             nvc: str, backend: str, binder: str,
                             runtime_interface: str,
                             link_root: Package | None = None) -> list[dict[str, Any]]:
    """Compile and ABI-bind Nova dependencies for the compiler executable pipeline."""
    target_root = build_root / target
    ensure_no_symlink_components(graph.root.root, target_root)
    target_root.mkdir(parents=True, exist_ok=True)
    tool_metadata = {tool: _tool_metadata(tool) for tool in (nvc, backend, binder)}
    result: list[dict[str, Any]] = []
    bridge = Path(__file__).resolve().parent / "backend_bridge.py"
    link_root = link_root or graph.root
    for package in graph.dependency_order(link_root):
        if package.kind != "nova":
            raise fail("NVP-E-LINKER", f"cannot bind non-Nova dependency {package.identity}")
        _verify_package_snapshot(package)
        prefix = target_root / f"{package.name}.link-dependency"
        ir, manifest = prefix.with_suffix(".ll"), prefix.with_suffix(".json")
        declarations = target_root / f"{package.name}.abi.json"
        object_file = target_root / f"{package.name}.o"
        bound_object = target_root / f"{package.name}.bound.o"
        command = [nvc, "--target", target, "--package", package.name,
                   "--output", str(ir), "--manifest", str(manifest),
                   "--abi-declarations", str(declarations),
                   "--abi-package-origin", package.source_reference,
                   "--abi-package-version", package.version]
        command.extend(str(source) for source in package.modules())
        if subprocess.run(command, check=False, stdin=subprocess.DEVNULL).returncode:
            raise fail("NVP-E-COMPILE", f"nvc failed for dependency {package.identity}")
        backend_command = [sys.executable, str(bridge), "--backend", backend,
                           "--input", str(ir), "--manifest", str(manifest),
                           "--output", str(object_file), "--emit", "obj"]
        if subprocess.run(backend_command, check=False, stdin=subprocess.DEVNULL).returncode:
            raise fail("NVP-E-COMPILE", f"backend failed for dependency {package.identity}")
        bind_command = [binder, "--declarations", "--runtime-interface",
                        runtime_interface, str(object_file), str(declarations), str(bound_object)]
        binding = subprocess.run(bind_command, capture_output=True, text=True, check=False,
                                 stdin=subprocess.DEVNULL)
        if binding.returncode:
            detail = (binding.stderr or binding.stdout).strip().splitlines()
            suffix = f": {detail[-1][:500]}" if detail else ""
            raise fail("NVP-E-LINKER",
                       f"NVLD object binding failed for {package.identity} with exit "
                       f"{binding.returncode}{suffix}")
        binding_state = _verify_bound_object_response(
            _parse_json_object(binding.stdout, "NVP-E-LINKER", "NVLD object binder"),
            bound_object)
        for path in (ir, manifest, declarations, object_file, bound_object):
            if not path.is_file() or path.stat().st_size == 0:
                raise fail("NVP-E-LINKER", f"dependency pipeline omitted {path.name} for {package.identity}")
        _verify_package_snapshot(package)
        for tool, metadata in tool_metadata.items():
            _verify_tool_snapshot(tool, metadata)
        result.append({
            "package": package.name,
            "version": package.version,
            "object": {"path": str(bound_object), "sha256": sha256_file(bound_object),
                       "size": bound_object.stat().st_size},
            "abi_declarations": {"path": str(declarations),
                                 "sha256": sha256_file(declarations)},
            "ir": {"path": str(ir), "sha256": sha256_file(ir)},
            "manifest": {"path": str(manifest), "sha256": sha256_file(manifest)},
            "binding": binding_state,
        })
    return result


def _directory_digest(directory: Path) -> list[dict[str, str]]:
    result = []
    for path in sorted(directory.rglob("*")):
        if path.is_symlink():
            raise fail("NVP-E-NATIVE", f"symlink in native include directory: {path}")
        if path.is_file():
            result.append({"path": path.relative_to(directory).as_posix(),
                           "sha256": sha256_file(path)})
    return result


def _native_dependencies(executable: str, package: Package, source: Path,
                         target: str, environment: dict[str, str]) -> list[dict[str, str]]:
    command = [executable, f"--target={target}", f"-std={package.native_standard}",
               "-M", "-MT", "nvp"]
    for directory in package.native_include_dirs:
        command.extend(("-I", str(directory)))
    command.append(str(source))
    try:
        result = subprocess.run(command, check=False, capture_output=True, text=True,
                                stdin=subprocess.DEVNULL, env=environment,
                                cwd=package.root, timeout=300)
    except subprocess.TimeoutExpired as error:
        raise fail("NVP-E-NATIVE", f"native dependency scan timed out for {source.name}") from error
    if result.returncode:
        raise fail("NVP-E-NATIVE", f"native dependency scan failed for {source.name}: {result.stderr.strip()}")
    flattened = result.stdout.replace("\\\n", " ").replace("\\\r\n", " ")
    if ":" not in flattened:
        raise fail("NVP-E-NATIVE", f"invalid native dependency output for {source.name}")
    try:
        names = shlex.split(flattened.split(":", 1)[1])
    except ValueError as error:
        raise fail("NVP-E-NATIVE", f"invalid native dependency output for {source.name}") from error
    dependencies: list[dict[str, str]] = []
    for name in sorted(set(names)):
        path = canonical(package.root / name)
        if not path.is_file():
            raise fail("NVP-E-NATIVE", f"compiler dependency is missing: {name}")
        display = (path.relative_to(package.root).as_posix()
                   if under(path, package.root) else str(path))
        dependencies.append({"path": display, "sha256": sha256_file(path)})
    if not any(item["sha256"] == sha256_file(source) for item in dependencies):
        raise fail("NVP-E-NATIVE", f"dependency scan omitted source file: {source.name}")
    return dependencies


def _verify_native_dependencies(package: Package,
                               dependencies: list[dict[str, str]]) -> None:
    for dependency in dependencies:
        path = Path(dependency["path"])
        if not path.is_absolute():
            path = package.root / path
        if not path.is_file() or sha256_file(path) != dependency["sha256"]:
            raise fail("NVP-E-NATIVE", f"native compiler input changed during build: {path}")


def _restore_native_cache(entry: Path, inputs: dict[str, Any], output: Path) -> bool:
    try:
        with cache_lock(entry):
            metadata = json.loads((entry / "cache.json").read_text(encoding="utf-8"))
            cached = entry / "output.o"
            if (metadata.get("inputs") != inputs or not cached.is_file()
                    or sha256_file(cached) != metadata.get("output_sha256")):
                return False
            shutil.copyfile(cached, output)
            return True
    except (OSError, ValueError, KeyError, TypeError):
        return False


def _store_native_cache(entry: Path, inputs: dict[str, Any], output: Path) -> None:
    with cache_lock(entry):
        if _restore_native_cache_unlocked(entry, inputs):
            return
        entry.parent.mkdir(parents=True, exist_ok=True)
        stage = Path(tempfile.mkdtemp(prefix="nvp-native-cache-", dir=entry.parent))
        try:
            cached = stage / "output.o"
            shutil.copyfile(output, cached)
            write_atomic(stage / "cache.json", json.dumps({
                "inputs": inputs, "output_sha256": sha256_file(cached)},
                sort_keys=True) + "\n")
            if entry.exists():
                shutil.rmtree(entry)
            stage.replace(entry)
        finally:
            shutil.rmtree(stage, ignore_errors=True)


def _restore_native_cache_unlocked(entry: Path, inputs: dict[str, Any]) -> bool:
    try:
        metadata = json.loads((entry / "cache.json").read_text(encoding="utf-8"))
        cached = entry / "output.o"
        return (metadata.get("inputs") == inputs and cached.is_file()
                and sha256_file(cached) == metadata.get("output_sha256"))
    except (OSError, ValueError, KeyError, TypeError):
        return False


def _tool_version(command: list[str]) -> str | None:
    try:
        result = subprocess.run(command, capture_output=True, text=True, check=False, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return None
    value = (result.stdout or result.stderr).strip()
    return value.splitlines()[0][:500] if result.returncode == 0 and value else None


def _verify_package_snapshot(package: Package) -> None:
    if (package.resolved_source_digest != package.source_digest
            or sha256_file(package.root / "nvp.toml") != package.manifest_digest):
        raise fail("NVP-E-SOURCE", f"package sources changed during build: {package.identity}")


def _verify_tool_snapshot(executable: str, snapshot: dict[str, Any]) -> None:
    current = _tool_metadata(executable)
    if current != snapshot:
        raise fail("NVP-E-TOOLCHAIN", f"tool changed during build: {executable}")


def _verify_tool_digest(executable: str, snapshot: dict[str, Any]) -> None:
    path = canonical(Path(executable))
    if (str(path) != snapshot.get("path") or not path.is_file()
            or sha256_file(path) != snapshot.get("sha256")):
        raise fail("NVP-E-TOOLCHAIN", f"tool changed during build: {executable}")


def _tool_metadata(executable: str) -> dict[str, Any]:
    resolved = shutil.which(executable) or executable
    path = canonical(Path(resolved))
    digest = sha256_file(path) if path.is_file() else None
    return {"path": str(path), "sha256": digest,
            "version": _tool_version([executable, "--version"])}


def _read_json_document(path: Path, code: str, description: str) -> Any:
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as error:
        raise fail(code, f"cannot read {description} {path}: {error}") from error
    try:
        return json.loads(text, object_pairs_hook=_unique_json_object)
    except ValueError as error:
        raise fail(code, f"invalid {description} {path}: {error}") from error


def _parse_json_object(text: str, code: str, description: str) -> dict[str, Any]:
    output = text.strip()
    if not output:
        raise fail(code, f"{description} produced no JSON response")
    try:
        value = json.loads(output, object_pairs_hook=_unique_json_object)
    except ValueError as error:
        raise fail(code, f"{description} produced invalid JSON: {error}") from error
    if not isinstance(value, dict):
        raise fail(code, f"{description} response must be a JSON object")
    return value


def _run_json_tool(command: list[str], code: str, description: str) -> dict[str, Any]:
    try:
        result = subprocess.run(command, capture_output=True, text=True, check=False,
                                stdin=subprocess.DEVNULL, timeout=30)
    except (OSError, subprocess.SubprocessError) as error:
        raise fail(code, f"cannot run {description}: {error}") from error
    if result.returncode:
        detail = (result.stderr or result.stdout).strip().splitlines()
        suffix = f": {detail[-1][:500]}" if detail else ""
        raise fail(code, f"{description} failed with exit {result.returncode}{suffix}")
    return _parse_json_object(result.stdout, code, description)


def _digest_reference(path: Path) -> str:
    return "sha256:" + sha256_file(path)


def _nvld_capabilities(executable: str, target: str, abi: str) -> dict[str, Any]:
    path = canonical(Path(executable))
    capabilities = _run_json_tool([executable, "--capabilities"], "NVP-E-LINKER",
                                  "NVLD capabilities query")
    if capabilities.get("schema") != 1:
        raise fail("NVP-E-LINKER", "NVLD capabilities must use schema 1")
    if capabilities.get("tool") != "nvld":
        raise fail("NVP-E-LINKER", "NVLD capabilities identify a different tool")
    for key, required, label in (("operations", "link", "operation"),
                                 ("targets", target, "target"),
                                 ("abi", NVLD_PROTOCOL_ABI, "ABI"),
                                 ("runtime", abi, "Runtime family"),
                                 ("extensions", NVLD_REQUIRED_EXTENSION, "extension")):
        values = capabilities.get(key)
        if not isinstance(values, list) or required not in values:
            raise fail("NVP-E-LINKER",
                       f"NVLD does not advertise required {label} '{required}'")
    version = capabilities.get("version")
    if not isinstance(version, str) or not version:
        raise fail("NVP-E-LINKER", "NVLD capabilities omit the tool version")
    return {"path": str(path), "sha256": sha256_file(path), "version": version,
            "protocol": {"schema": 1, "abi": NVLD_PROTOCOL_ABI,
                         "extension": NVLD_REQUIRED_EXTENSION},
            "capabilities": capabilities}


def _link_input_identity(sdk_path: Path, runtime_interface_path: Path,
                         target: str, abi: str) -> dict[str, Any]:
    sdk_path = canonical(sdk_path)
    runtime_interface_path = canonical(runtime_interface_path)
    sdk = _read_json_document(sdk_path, "NVP-E-ABI", "SDK descriptor")
    interface = _read_json_document(runtime_interface_path, "NVP-E-ABI",
                                    "Runtime interface")
    if not isinstance(sdk, dict) or sdk.get("schema") != 1:
        raise fail("NVP-E-ABI", "SDK descriptor must use schema 1")
    if sdk.get("triple") != target:
        raise fail("NVP-E-ABI", f"SDK target triple is not {target}")
    target_description = sdk.get("target")
    if (not isinstance(target_description, dict)
            or target_description.get("profile") != "x86_64-linux-gnu"
            or target_description.get("abi") != NVLD_PROTOCOL_ABI):
        raise fail("NVP-E-ABI", "SDK target is not the NVLD x86_64 GNU profile")
    runtime = target_description.get("runtime")
    if not isinstance(runtime, dict) or runtime.get("family") != abi:
        raise fail("NVP-E-ABI", f"SDK Runtime family is not {abi}")
    if not isinstance(sdk.get("runtime-version"), str) or not sdk["runtime-version"]:
        raise fail("NVP-E-ABI", "SDK descriptor omits the Runtime version")
    if not isinstance(sdk.get("libraries"), list):
        raise fail("NVP-E-ABI", "SDK descriptor must list libraries")
    digests: set[str] = set()
    for library in sdk["libraries"]:
        entries = library.get("group") if isinstance(library, dict) else None
        if not isinstance(entries, list):
            entries = [library]
        for entry in entries:
            if isinstance(entry, dict) and isinstance(entry.get("digest"), str):
                digests.add(entry["digest"])
    if not isinstance(interface, dict) or interface.get("schema") != 1:
        raise fail("NVP-E-ABI", "Runtime interface must use schema 1")
    if interface.get("target") != target:
        raise fail("NVP-E-ABI", f"Runtime interface target is not {target}")
    if interface.get("abi-family") != abi:
        raise fail("NVP-E-ABI", f"Runtime interface family is not {abi}")
    if interface.get("logical-type-policy") != "native-c-abi-v1":
        raise fail("NVP-E-ABI", "Runtime interface uses an unsupported logical type policy")
    if not isinstance(interface.get("provides"), list):
        raise fail("NVP-E-ABI", "Runtime interface must list provided entities")
    archive_digest = interface.get("archive-digest")
    if not isinstance(archive_digest, str) or archive_digest not in digests:
        raise fail("NVP-E-ABI",
                   "Runtime interface archive is not part of the selected SDK")
    return {
        "sdk": {"path": str(sdk_path), "sha256": sha256_file(sdk_path),
                "runtime_version": sdk["runtime-version"], "triple": target,
                "protocol_abi": NVLD_PROTOCOL_ABI},
        "runtime_interface": {"path": str(runtime_interface_path),
                              "sha256": sha256_file(runtime_interface_path),
                              "archive_digest": archive_digest,
                              "entities": len(interface["provides"])},
    }


def _verify_bound_object_response(response: dict[str, Any], output: Path) -> dict[str, Any]:
    if response.get("schema") != 1 or response.get("status") != "ok":
        raise fail("NVP-E-LINKER", "NVLD object binder did not report schema 1 success")
    if response.get("path") != str(output):
        raise fail("NVP-E-LINKER", "NVLD object binder reported a different output path")
    if response.get("digest") != _digest_reference(output):
        raise fail("NVP-E-LINKER", "NVLD object binder digest does not match its output")
    if response.get("size") != output.stat().st_size:
        raise fail("NVP-E-LINKER", "NVLD object binder size does not match its output")
    if not isinstance(response.get("already-bound"), bool):
        raise fail("NVP-E-LINKER", "NVLD object binder omitted its binding state")
    return {"already_bound": response["already-bound"],
            "warning": response.get("warning") or ""}


def _verify_linker_response(response: dict[str, Any], output: Path) -> dict[str, Any]:
    if response.get("schema") != 1:
        raise fail("NVP-E-LINK", "NVLD response must use schema 1")
    if response.get("status") != "ok":
        raise fail("NVP-E-LINK", "NVLD did not report link success")
    diagnostics = response.get("diagnostics")
    if (not isinstance(diagnostics, list)
            or any(not isinstance(item, dict) or item.get("severity") == "error"
                   for item in diagnostics)):
        raise fail("NVP-E-LINK", "NVLD response reports errors without a failure status")
    outputs = response.get("outputs")
    if not isinstance(outputs, list) or len(outputs) != 1:
        raise fail("NVP-E-LINK", "NVLD response must publish exactly one output")
    entry = outputs[0]
    if not isinstance(entry, dict) or entry.get("kind") != "executable":
        raise fail("NVP-E-LINK", "NVLD response did not publish an executable")
    if entry.get("path") != str(output):
        raise fail("NVP-E-LINK", "NVLD published a different output path")
    if entry.get("digest") != _digest_reference(output):
        raise fail("NVP-E-LINK", "NVLD output digest does not match the published file")
    if entry.get("size") != output.stat().st_size:
        raise fail("NVP-E-LINK", "NVLD output size does not match the published file")
    return {"schema": 1, "status": "ok", "request_id": response.get("request-id"),
            "output": {"path": entry["path"], "kind": entry["kind"],
                       "size": entry["size"], "digest": entry["digest"]}}


def _select_workspace_package(graph: ResolvedGraph, name: str | None) -> Package:
    if not name or name == graph.root.name:
        return graph.root
    package = graph.packages.get(name)
    if not package or package.source_type != "workspace" or package is graph.root:
        raise fail("NVP-E-WORKSPACE", f"'{name}' is not a workspace member")
    return package


def _link_input(name: str, output: Path, manifest: Path,
                object_output: Path | None) -> dict[str, Any]:
    artifacts = [{"path": str(path), "sha256": sha256_file(path)}
                 for path in (output, manifest)]
    result: dict[str, Any] = {"package": name, "llvm_ir": str(output),
                              "manifest": str(manifest), "artifacts": artifacts}
    if object_output:
        result["object"] = str(object_output)
        artifacts.append({"path": str(object_output), "sha256": sha256_file(object_output)})
    return result


def _restore_artifact_cache(entry: Path, inputs: dict[str, Any], output: Path,
                            manifest: Path, object_output: Path | None) -> bool:
    try:
        with cache_lock(entry):
            if not _cache_entry_valid(entry, inputs, object_output is not None):
                return False
            files = {"ir": entry / "output.ll", "manifest": entry / "output.json"}
            if object_output:
                files["object"] = entry / "output.o"
            shutil.copyfile(files["ir"], output)
            shutil.copyfile(files["manifest"], manifest)
            if object_output:
                shutil.copyfile(files["object"], object_output)
            return True
    except (OSError, ValueError, KeyError, TypeError):
        return False


def _cache_entry_valid(entry: Path, inputs: dict[str, Any], has_object: bool) -> bool:
    try:
        metadata = json.loads((entry / "cache.json").read_text(encoding="utf-8"))
        if metadata.get("inputs") != inputs:
            return False
        files = {"ir": entry / "output.ll", "manifest": entry / "output.json"}
        if has_object:
            files["object"] = entry / "output.o"
        return all(path.is_file() and sha256_file(path) == metadata["outputs"][key]
                   for key, path in files.items())
    except (OSError, ValueError, KeyError, TypeError):
        return False


def _store_artifact_cache(entry: Path, inputs: dict[str, Any], output: Path,
                          manifest: Path, object_output: Path | None) -> None:
    with cache_lock(entry):
        if _cache_entry_valid(entry, inputs, object_output is not None):
            return
        entry.parent.mkdir(parents=True, exist_ok=True)
        stage = Path(tempfile.mkdtemp(prefix="nvp-artifact-", dir=entry.parent))
        try:
            shutil.copyfile(output, stage / "output.ll")
            shutil.copyfile(manifest, stage / "output.json")
            output_hashes = {"ir": sha256_file(stage / "output.ll"),
                             "manifest": sha256_file(stage / "output.json")}
            if object_output:
                shutil.copyfile(object_output, stage / "output.o")
                output_hashes["object"] = sha256_file(stage / "output.o")
            write_atomic(stage / "cache.json", json.dumps(
                {"inputs": inputs, "outputs": output_hashes}, sort_keys=True) + "\n")
            if entry.exists():
                shutil.rmtree(entry)
            stage.replace(entry)
        finally:
            if stage.exists():
                shutil.rmtree(stage, ignore_errors=True)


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
    graph = Resolver(root, args.target, args.abi,
                     args.offline or getattr(args, "frozen", False),
                     getattr(args, "locked", False) or getattr(args, "frozen", False),
                     getattr(args, "allow_network", False)).resolve()
    return graph, root


def command_resolve(args: argparse.Namespace) -> int:
    graph, root = resolve_from_args(args)
    lock = lock_text(graph, args.target, args.abi)
    lock_path = root / "nvp.lock"
    if args.locked or args.frozen:
        if not lock_path.is_file() or lock_path.read_text(encoding="utf-8") != lock:
            raise fail("NVP-E-LOCK", "locked resolve requires an exact matching nvp.lock")
    else:
        write_atomic(lock_path, lock)
    print(json.dumps({"packages": manifest_line(graph), "lockfile": str(lock_path)}, indent=2))
    return 0


def command_fetch(args: argparse.Namespace) -> int:
    graph, root = resolve_from_args(args)
    lock_path = root / "nvp.lock"
    current = lock_text(graph, args.target, args.abi)
    if args.locked or args.frozen:
        if not lock_path.is_file() or lock_path.read_text(encoding="utf-8") != current:
            raise fail("NVP-E-LOCK", "fetch requires an exact matching nvp.lock")
    print(json.dumps({"fetched": [f"{p.name}@{p.version}" for p in graph.ordered()],
                      "compiled": False, "linked": False}, indent=2))
    return 0


def mutate_dependencies(args: argparse.Namespace, remove: bool = False) -> int:
    root = canonical(Path(args.manifest).parent if args.manifest else Path.cwd())
    manifest = root / "nvp.toml"
    raw, _ = _read_manifest(manifest)
    dependencies = raw.setdefault("dependencies", {})
    if not isinstance(dependencies, dict):
        raise fail("NVP-E-MANIFEST", "[dependencies] must be a table")
    old_manifest = manifest.read_text(encoding="utf-8")
    if remove:
        if args.name not in dependencies:
            raise fail("NVP-E-DEPENDENCY", f"dependency '{args.name}' is not declared")
        del dependencies[args.name]
    else:
        if not NAME_RE.fullmatch(args.name):
            raise fail("NVP-E-IDENTITY", f"invalid dependency name '{args.name}'")
        if args.path and args.git:
            raise fail("NVP-E-MANIFEST", "--path and --git are mutually exclusive")
        if args.path:
            if args.version or args.registry:
                raise fail("NVP-E-MANIFEST", "--path cannot be combined with --version or --registry")
            dependencies[args.name] = {"path": args.path, "kind": args.kind}
        elif args.git:
            if args.registry or not args.rev or not re.fullmatch(
                    r"(?:[0-9a-f]{40}|[0-9a-f]{64})", args.rev):
                raise fail("NVP-E-MANIFEST", "--git requires a full --rev and cannot use --registry")
            declaration = {"git": args.git, "rev": args.rev, "kind": args.kind}
            if args.version:
                declaration["version"] = args.version
            dependencies[args.name] = declaration
        elif args.rev:
            raise fail("NVP-E-MANIFEST", "--rev requires --git")
        else:
            dependencies[args.name] = {"version": args.version or "*",
                                       "registry": args.registry or "default",
                                       "kind": args.kind}
    old_lock = (root / "nvp.lock").read_bytes() if (root / "nvp.lock").exists() else None
    try:
        write_atomic(manifest, serialize_toml(raw))
        graph = Resolver(root, args.target, args.abi, args.offline,
                         allow_network=args.allow_network).resolve()
        write_atomic(root / "nvp.lock", lock_text(graph, args.target, args.abi))
    except Exception:
        write_atomic(manifest, old_manifest)
        if old_lock is None:
            (root / "nvp.lock").unlink(missing_ok=True)
        else:
            write_atomic(root / "nvp.lock", old_lock.decode("utf-8"))
        raise
    print(f"updated {manifest} and nvp.lock")
    return 0


def command_update(args: argparse.Namespace) -> int:
    if not args.packages:
        graph, root = resolve_from_args(args)
    else:
        root = canonical(Path(args.manifest).parent if args.manifest else Path.cwd())
        current = Resolver(root, args.target, args.abi, args.offline, True,
                           args.allow_network).resolve()
        requested = set(args.packages)
        for name in sorted(requested):
            package = current.packages.get(name)
            if not package:
                raise fail("NVP-E-RESOLVE", f"cannot update unknown package '{name}'")
            if package.source_type != "registry":
                raise fail("NVP-E-RESOLVE", f"cannot update pinned {package.source_type} package '{name}'")
        graph = Resolver(root, args.target, args.abi, args.offline, False,
                         args.allow_network, requested).resolve()
    write_atomic(root / "nvp.lock", lock_text(graph, args.target, args.abi))
    print(root / "nvp.lock")
    return 0


def command_build(args: argparse.Namespace) -> int:
    graph, root = resolve_from_args(args)
    if getattr(args, "workspace_member", None) and not args.link:
        raise fail("NVP-E-WORKSPACE", "--workspace-member currently selects an executable target and requires --link")
    target_package = _select_workspace_package(graph, getattr(args, "workspace_member", None))
    link_packages = graph.dependency_order(target_package) + [target_package]
    native_packages = ([package for package in graph.build_order() if package.kind == "native"]
                       if not args.link else [package for package in link_packages
                                              if package.kind == "native"])
    if args.link and native_packages:
        raise fail("NVP-E-LINKER", "native packages need a verified Native ABI contract before linking")
    if native_packages and not args.allow_native:
        raise fail("NVP-E-NATIVE", "native compilation requires explicit --allow-native")
    if any(package.native_compiler == "cc" for package in native_packages) and not args.native_cc:
        raise fail("NVP-E-NATIVE", "provide --native-cc for native C packages")
    if any(package.native_compiler == "cxx" for package in native_packages) and not args.native_cxx:
        raise fail("NVP-E-NATIVE", "provide --native-cxx for native C++ packages")
    lock_path = root / "nvp.lock"
    expected_lock = lock_text(graph, args.target, args.abi)
    if args.locked or args.frozen:
        if not lock_path.is_file() or lock_path.read_text(encoding="utf-8") != expected_lock:
            raise fail("NVP-E-LOCK", "locked build requires an exact matching nvp.lock")
    elif not args.no_lock:
        write_atomic(lock_path, expected_lock)
    build_root = root / ".nvp" / "build"
    manifest_digest = sha256_file(root / "nvp.toml")
    lock_digest = sha256_file(lock_path) if lock_path.exists() else hashlib.sha256(b"").hexdigest()
    plan = write_plan(graph, build_root, args.target, args.abi,
                      manifest_digest, lock_digest)
    if args.backend and not args.nvc:
        raise fail("NVP-E-COMPILE", "--backend requires --nvc")
    if args.nvc and not args.link:
        compile_graph(
            graph, build_root, args.target, args.abi, args.nvc, args.entrypoint,
            args.backend, Path(__file__).resolve().parent / "backend_bridge.py",
            args.passes,
        )
    if native_packages:
        compile_native_graph(graph, build_root, args.target, args.abi,
                             args.native_cc, args.native_cxx, plan)
    if args.link:
        output = canonical(Path(args.output or (root / target_package.name)))
        stage = "tools"
        try:
            if not args.nvc or not args.backend:
                raise fail("NVP-E-LINKER", "--link requires --nvc and --backend")
            required = (args.nvld, args.nvld_object_bind, args.nvld_compiler_link,
                        args.sdk, args.runtime_interface)
            if any(not item for item in required):
                raise fail("NVP-E-LINKER", "--link requires explicit NVLD tools, SDK and Runtime interface")
            if not args.entrypoint:
                raise fail("NVP-E-LINKER", "--link requires explicit --entrypoint")
            stage = "capabilities"
            nvld_identity = _nvld_capabilities(args.nvld, args.target, args.abi)
            stage = "link_inputs"
            link_input_identity = _link_input_identity(
                Path(args.sdk), Path(args.runtime_interface), args.target, args.abi)
            stage = "dependencies"
            dependency_objects = compile_link_dependencies(
                graph, build_root, args.target, args.nvc, args.backend,
                args.nvld_object_bind, args.runtime_interface, target_package)
            _verify_package_snapshot(target_package)
            toolchain = {
                "nvc": _tool_metadata(args.nvc),
                "backend": _tool_metadata(args.backend),
                "nvld": nvld_identity,
                "nvld_object_bind": _tool_metadata(args.nvld_object_bind),
                "nvld_compiler_link": _tool_metadata(args.nvld_compiler_link),
            }
            stage = "link"
            command = [args.nvc, "--emit=exe", "--target", args.target,
                       "--package", target_package.name,
                       "--abi-package-origin", "local:" + target_package.name,
                       "--abi-package-version", target_package.version,
                       "--backend", args.backend,
                       "--nvld-object-bind", args.nvld_object_bind,
                       "--nvld-compiler-link", args.nvld_compiler_link,
                       "--sdk", args.sdk, "--runtime-interface", args.runtime_interface,
                       "-o", str(output)]
            if args.build_directory:
                command.extend(("--build-directory", args.build_directory))
            if args.link_cache_directory:
                command.extend(("--link-cache-directory", args.link_cache_directory))
            if args.link_map:
                command.extend(("--link-map", args.link_map))
            if args.link_trace:
                command.extend(("--link-trace", args.link_trace))
            for item in dependency_objects:
                command.extend(("--link-package", item["object"]["path"]))
            command.extend(str(path) for path in target_package.modules())
            result = subprocess.run(command, capture_output=True, text=True, check=False,
                                    stdin=subprocess.DEVNULL)
            if result.returncode:
                detail = (result.stderr or result.stdout).strip().splitlines()
                suffix = f": {detail[-1][:500]}" if detail else ""
                raise fail("NVP-E-LINKER",
                           f"nvc/NVLD executable pipeline failed with exit {result.returncode}{suffix}")
            stage = "verification"
            linker_response = _verify_linker_response(
                _parse_json_object(result.stdout, "NVP-E-LINK", "NVLD link"),
                output)
            if result.stdout.strip():
                print(result.stdout.strip())
            for executable, metadata in ((args.nvc, toolchain["nvc"]),
                                         (args.backend, toolchain["backend"]),
                                         (args.nvld_object_bind, toolchain["nvld_object_bind"]),
                                         (args.nvld_compiler_link, toolchain["nvld_compiler_link"])):
                _verify_tool_snapshot(executable, metadata)
            _verify_tool_digest(args.nvld, toolchain["nvld"])
            if not output.is_file() or output.stat().st_size == 0:
                raise fail("NVP-E-LINKER", "linker reported success without producing the executable")
            plan_data = json.loads(plan.read_text(encoding="utf-8"))
            plan_data["toolchain"].update(toolchain)
            plan_data["link_inputs"].extend({
                "package": item["package"], "role": "package", "version": item["version"],
                "ir": item["ir"], "manifest": item["manifest"],
                "abi_declarations": item["abi_declarations"], "object": item["object"],
            } for item in dependency_objects)
            plan_data["linker"] = {"status": "succeeded", "root_package": target_package.name,
                              "output": str(output), "size": output.stat().st_size,
                              "sha256": sha256_file(output), "toolchain": toolchain,
                              "link_inputs": link_input_identity,
                              "response": linker_response,
                              "package_objects": [item["object"] for item in dependency_objects]}
            write_atomic(build_root / args.target / "nvp-build.json",
                         json.dumps(plan_data, indent=2, ensure_ascii=False) + "\n")
            print(build_root / args.target / "nvp-build.json")
            return 0
        except NvpError as error:
            write_link_failure(plan, stage, error, target_package, output)
            raise
    print(plan)
    if not args.allow_dev_link:
        print("nvp: prepared artifacts; linker options were not provided, no executable was produced",
              file=sys.stderr)
        return 4
    raise fail("NVP-E-LINKER-UNAVAILABLE", "use --link with explicit compiler, NVLD and SDK inputs")


def command_run(args: argparse.Namespace) -> int:
    args.link = True
    result = command_build(args)
    if result:
        return result
    root = canonical(Path(args.manifest).parent if args.manifest else Path.cwd())
    graph, _ = resolve_from_args(args)
    package = _select_workspace_package(graph, getattr(args, "workspace_member", None))
    executable = canonical(Path(args.output) if args.output else root / package.name)
    report_path = root / ".nvp" / "build" / args.target / "nvp-build.json"
    try:
        report = json.loads(report_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise fail("NVP-E-RUN", f"cannot read current build report: {error}") from error
    linker = report.get("linker", {})
    if (linker.get("status") != "succeeded" or linker.get("output") != str(executable)
            or not executable.is_file() or sha256_file(executable) != linker.get("sha256")):
        raise fail("NVP-E-RUN", "refusing to run an executable that does not match this build report")
    program_args = args.program_args[1:] if args.program_args[:1] == ["--"] else args.program_args
    try:
        return subprocess.run([str(executable), *program_args], cwd=root,
                              check=False).returncode
    except OSError as error:
        raise fail("NVP-E-RUN", f"cannot start executable: {error}") from error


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


def command_metadata(args: argparse.Namespace) -> int:
    graph, root = resolve_from_args(args)
    current_lock = lock_text(graph, args.target, args.abi)
    lock_path = root / "nvp.lock"
    if args.locked or args.frozen:
        if not lock_path.is_file() or lock_path.read_text(encoding="utf-8") != current_lock:
            raise fail("NVP-E-LOCK", "metadata requires an exact matching nvp.lock")
    payload = {
        "schema": 1,
        "root": graph.root.name,
        "target": args.target,
        "abi": args.abi,
        "runtime_profile": args.abi,
        "packages": manifest_line(graph),
        "dependency_graph": {
            package.name: sorted(dependency.name for dependency in package.dependencies)
            for package in graph.ordered()
        },
    }
    print(json.dumps(payload, indent=2, ensure_ascii=False))
    return 0



def _publish_archive(package: Package, destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(prefix=".nvp-publish-", suffix=".tar.gz",
                                         dir=destination.parent, delete=False) as raw:
            temporary = Path(raw.name)
        with temporary.open("wb") as raw:
            with gzip.GzipFile(filename="", fileobj=raw, mode="wb",
                               compresslevel=9, mtime=0) as compressed:
                with tarfile.open(fileobj=compressed, mode="w",
                                  format=tarfile.PAX_FORMAT) as stream:
                    for path in sorted(package.root.rglob("*")):
                        relative = path.relative_to(package.root)
                        if (not relative.parts
                                or relative.parts[0] in (".git", ".hg", ".svn", ".nvp", "build")
                                or relative == Path("nvp.lock")):
                            continue
                        if path.is_symlink():
                            raise fail("NVP-E-PUBLISH",
                                       f"symlinks cannot be published: {relative.as_posix()}")
                        info = tarfile.TarInfo(relative.as_posix())
                        info.mtime = 0
                        info.uid = info.gid = 0
                        info.uname = info.gname = ""
                        if path.is_dir():
                            info.type = tarfile.DIRTYPE
                            info.mode = 0o755
                            stream.addfile(info)
                        elif path.is_file():
                            info.size = path.stat().st_size
                            info.mode = 0o755 if os.access(path, os.X_OK) else 0o644
                            with path.open("rb") as handle:
                                stream.addfile(info, handle)
        temporary.replace(destination)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _registry_index(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {"format": 1, "packages": {}}
    try:
        data = json.loads(path.read_text(encoding="utf-8"),
                          object_pairs_hook=_unique_json_object)
    except (OSError, UnicodeDecodeError, ValueError) as error:
        raise fail("NVP-E-REGISTRY", f"invalid registry index {path}: {error}") from error
    if (not isinstance(data, dict) or data.get("format") != 1
            or not isinstance(data.get("packages"), dict)
            or set(data) != {"format", "packages"}):
        raise fail("NVP-E-REGISTRY", "registry index must use format 1 and contain packages")
    return data


def command_publish(args: argparse.Namespace) -> int:
    root = canonical(Path(args.manifest).parent if args.manifest else Path.cwd())
    package = load_package(root)
    if package.workspace_members:
        raise fail("NVP-E-PUBLISH", "workspace roots cannot be published as a single package")
    for dependency in package.dependencies:
        if dependency.path is not None:
            raise fail("NVP-E-PUBLISH",
                       f"path dependency {dependency.name} cannot be published")
    index_path = canonical(Path(args.registry_index))
    registry_root = index_path.parent
    archive_dir = canonical(Path(args.archive_dir)) if args.archive_dir else registry_root / "archives"
    if not under(archive_dir, registry_root):
        raise fail("NVP-E-PUBLISH", "archive directory must stay inside the registry root")
    archive = archive_dir / f"{package.name}-{package.version}.tar.gz"
    _publish_archive(package, archive)
    digest = sha256_file(archive)
    relative = archive.relative_to(registry_root).as_posix()
    index = _registry_index(index_path)
    candidates = index["packages"].setdefault(package.name, [])
    if not isinstance(candidates, list):
        raise fail("NVP-E-REGISTRY", f"registry candidates for {package.name} must be a list")
    for candidate in candidates:
        if isinstance(candidate, dict) and candidate.get("version") == package.version:
            if candidate.get("sha256") == digest:
                print(json.dumps({"package": package.identity, "archive": relative,
                                  "sha256": digest, "status": "unchanged"}, indent=2))
                return 0
            raise fail("NVP-E-PUBLISH",
                       f"{package.identity} already exists with a different digest")
    candidates.append({
        "version": package.version,
        "archive": relative,
        "sha256": digest,
        "target": args.target,
        "abi": args.abi,
        "kind": package.kind,
    })
    candidates.sort(key=lambda item: version_key(str(item["version"])))
    write_atomic(index_path, json.dumps(index, indent=2, sort_keys=True) + "\n")
    print(json.dumps({"package": package.identity, "archive": relative,
                      "sha256": digest, "status": "published"}, indent=2))
    return 0


def command_clean(args: argparse.Namespace) -> int:
    root = canonical(Path(args.manifest).parent if args.manifest else Path.cwd())
    build_root = root / ".nvp" / "build"
    ensure_no_symlink_components(root, build_root)
    if build_root.exists():
        shutil.rmtree(build_root)
    if args.cache:
        cache_root = root / ".nvp" / "cache"
        ensure_no_symlink_components(root, cache_root)
        if cache_root.exists():
            shutil.rmtree(cache_root)
    return 0


def parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--manifest", default=None)
    common.add_argument("--target", default=SUPPORTED_TARGET)
    common.add_argument("--abi", default=SUPPORTED_ABI)
    common.add_argument("--offline", action="store_true")
    common.add_argument("--allow-network", action="store_true",
                        help="allow pinned HTTPS git fetches")
    command = argparse.ArgumentParser(prog="nvp")
    command.add_argument("--version", action="version", version=f"nvp {NVP_VERSION}")
    sub = command.add_subparsers(dest="command", required=True)
    init = sub.add_parser("init")
    init.add_argument("name")
    init.add_argument("path", nargs="?", default=".")
    init.add_argument("--force", action="store_true")
    init.set_defaults(function=command_init)
    for name, function in (("resolve", command_resolve), ("list", command_list),
                           ("tree", command_tree), ("metadata", command_metadata)):
        item = sub.add_parser(name, parents=[common])
        if name in ("resolve", "metadata"):
            item.add_argument("--locked", action="store_true")
            item.add_argument("--frozen", action="store_true")
        item.set_defaults(function=function)
    up = sub.add_parser("up", parents=[common])
    up.add_argument("--locked", action="store_true")
    up.add_argument("--frozen", action="store_true")
    up.set_defaults(function=command_resolve)
    fetch = sub.add_parser("fetch", parents=[common])
    fetch.add_argument("--locked", action="store_true")
    fetch.add_argument("--frozen", action="store_true")
    fetch.set_defaults(function=command_fetch)
    add = sub.add_parser("add", parents=[common])
    add.add_argument("name")
    add.add_argument("--version")
    add.add_argument("--registry")
    add.add_argument("--path")
    add.add_argument("--git")
    add.add_argument("--rev")
    add.add_argument("--kind", choices=("nova", "native"), default="nova")
    add.set_defaults(function=mutate_dependencies)
    remove = sub.add_parser("remove", parents=[common])
    remove.add_argument("name")
    remove.set_defaults(function=lambda args: mutate_dependencies(args, remove=True))
    update = sub.add_parser("update", parents=[common])
    update.add_argument("packages", nargs="*")
    update.set_defaults(function=command_update)
    publish = sub.add_parser("publish", parents=[common])
    publish.add_argument("--registry-index", required=True)
    publish.add_argument("--archive-dir", default=None)
    publish.set_defaults(function=command_publish)
    def add_build_options(item: argparse.ArgumentParser) -> None:
        item.add_argument("--locked", action="store_true")
        item.add_argument("--frozen", action="store_true")
        item.add_argument("--no-lock", action="store_true")
        item.add_argument("--nvc", default=None)
        item.add_argument("--backend", default=None)
        item.add_argument("--entrypoint", action="store_true")
        item.add_argument("--pass", dest="passes", action="append", default=[])
        item.add_argument("--allow-native", action="store_true")
        item.add_argument("--native-cc", default=None)
        item.add_argument("--native-cxx", default=None)
        item.add_argument("--link", action="store_true")
        item.add_argument("--nvld", default=None)
        item.add_argument("--nvld-object-bind", default=None)
        item.add_argument("--nvld-compiler-link", default=None)
        item.add_argument("--sdk", default=None)
        item.add_argument("--runtime-interface", default=None)
        item.add_argument("--output", default=None)
        item.add_argument("--workspace-member", default=None,
                          help="select a workspace member executable target (requires --link)")
        item.add_argument("--build-directory", default=None)
        item.add_argument("--link-cache-directory", default=None)
        item.add_argument("--link-map", default=None)
        item.add_argument("--link-trace", default=None)
        item.add_argument("--allow-dev-link", action="store_true")
    build = sub.add_parser("build", parents=[common])
    add_build_options(build)
    build.set_defaults(function=command_build)
    run = sub.add_parser("run", parents=[common])
    add_build_options(run)
    run.add_argument("program_args", nargs=argparse.REMAINDER)
    run.set_defaults(function=command_run)
    clean = sub.add_parser("clean", parents=[common])
    clean.add_argument("--cache", action="store_true",
                       help="also remove verified source and artifact caches")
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
