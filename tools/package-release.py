#!/usr/bin/env python3
"""Build a deterministic NVP source release archive.

NVP is a Python standard-library tool, so the release artifact is the
source tree plus docs, tests and metadata.  The script adds SOURCE_INFO.json
and SHA256SUMS, then writes a reproducible zip.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import shutil
import subprocess
import sys
import tempfile
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import NoReturn

ROOT = Path(__file__).resolve().parents[1]
INCLUDE = (
    "README.md",
    "LICENSE",
    "NOTICE",
    "assets",
    "tools",
    "docs",
    "tests",
)


def run(command: list[str], cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run([str(part) for part in command], cwd=cwd,
                          text=True, capture_output=True)


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def fail(message: str) -> NoReturn:
    print(f"error: {message}", file=sys.stderr)
    raise SystemExit(1)


def git(*args: str) -> str:
    result = run(["git", *args], cwd=ROOT)
    if result.returncode:
        fail(f"git {' '.join(args)} failed: {result.stderr.strip()}")
    return result.stdout.strip()


def copy_tree(source: Path, destination: Path) -> None:
    for item in source.rglob("*"):
        if item.is_dir() or "__pycache__" in item.parts or item.suffix == ".pyc":
            continue
        relative = item.relative_to(ROOT)
        target = destination / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(item, target)


def write_checksums(root: Path) -> Path:
    checksum = root / "SHA256SUMS"
    rows = []
    for path in sorted(root.rglob("*")):
        if not path.is_file() or path == checksum or path.name.endswith(".asc"):
            continue
        rows.append(f"{sha256(path)}  {path.relative_to(root).as_posix()}")
    checksum.write_text("\n".join(rows) + "\n", encoding="utf-8")
    return checksum


def deterministic_zip(root: Path, output: Path, prefix: str, epoch: int) -> None:
    date_time = datetime.fromtimestamp(max(epoch, 315532800), tz=timezone.utc).timetuple()[:6]
    with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as archive:
        for path in sorted(root.rglob("*")):
            relative = path.relative_to(root).as_posix()
            name = f"{prefix}/{relative}/" if path.is_dir() else f"{prefix}/{relative}"
            info = zipfile.ZipInfo(name, date_time=date_time)
            info.create_system = 3
            if path.is_dir():
                info.external_attr = (0o40755 << 16) | 0x10
                archive.writestr(info, b"")
            else:
                mode = 0o100755 if os.access(path, os.X_OK) else 0o100644
                info.external_attr = mode << 16
                archive.writestr(info, path.read_bytes())


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True)
    parser.add_argument("--version", help="release version; default is tools/nvp.py NVP_VERSION")
    parser.add_argument("--tag")
    parser.add_argument("--source-date-epoch", type=int)
    parser.add_argument("--gpg-key")
    parser.add_argument("--require-clean", action="store_true")
    args = parser.parse_args()

    if args.require_clean and git("status", "--porcelain"):
        fail("git worktree is dirty")
    version_result = run([str(ROOT / "tools" / "nvp"), "--version"])
    if version_result.returncode:
        fail(f"nvp --version failed: {version_result.stderr.strip()}")
    version = args.version or version_result.stdout.strip().split()[-1]
    if version_result.stdout.strip().split()[-1] != version:
        fail(f"requested version {version} does not match {version_result.stdout.strip()}")
    tag = args.tag or ""
    if tag and tag.startswith("v") and tag[1:] != version:
        fail(f"tag {tag} does not match version {version}")

    epoch = args.source_date_epoch
    if epoch is None:
        epoch = int(git("log", "-1", "--format=%ct"))
    output = Path(args.output).resolve()
    output.mkdir(parents=True, exist_ok=True)
    prefix = f"nvp-{version}"

    with tempfile.TemporaryDirectory(prefix="nvp-release-") as directory:
        stage = Path(directory) / prefix
        stage.mkdir()
        for name in INCLUDE:
            source = ROOT / name
            if not source.exists():
                fail(f"missing release input: {source}")
            if source.is_dir():
                copy_tree(source, stage)
            else:
                shutil.copy2(source, stage / name)
        info = {
            "schema": 1,
            "tool": "nvp",
            "version": version,
            "tag": tag,
            "commit": git("rev-parse", "HEAD"),
            "source-date-epoch": epoch,
            "built-at": datetime.fromtimestamp(epoch, tz=timezone.utc).isoformat(),
            "host": {"platform": platform.platform(), "python": sys.version.split()[0]},
            "target": "x86_64-unknown-linux-gnu",
            "runtime": "nova-runtime-v1",
        }
        (stage / "SOURCE_INFO.json").write_text(json.dumps(info, indent=2, sort_keys=True) + "\n")
        checksums = write_checksums(stage)
        if args.gpg_key:
            signature = checksums.with_name(checksums.name + ".asc")
            result = run(["gpg", "--batch", "--yes", "--armor", "--detach-sign",
                          "--local-user", args.gpg_key, "--output", signature, checksums])
            if result.returncode:
                fail(f"gpg signing failed: {result.stderr.strip()}")
        archive = output / f"{prefix}-src.zip"
        deterministic_zip(stage, archive, prefix, epoch)
        digest = sha256(archive)
        (output / f"{archive.name}.sha256").write_text(
            f"{digest}  {archive.name}\n", encoding="utf-8")
        print(json.dumps({
            "archive": str(archive),
            "sha256": digest,
            "version": version,
            "checksums": str(checksums),
        }, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
