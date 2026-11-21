"""Shared NVLD protocol fixtures for NVP handoff checks.

These values stand in for a real linker, SDK and Runtime interface. Checks that
use them must state that the final image is a test double; only a configured
real NVLD installation verifies ELF production.
"""
import json
import pathlib
import sys

TARGET = "x86_64-unknown-linux-gnu"
ABI = "nova-runtime-v1"
PROTOCOL_ABI = "nvc-nova-2.0-elf-v1"
ARCHIVE_DIGEST = "sha256:" + "1" * 64


def nvld_capabilities(version="test-double 1"):
    return {
        "abi": [PROTOCOL_ABI],
        "extensions": ["nvc-2.0-static-link"],
        "operations": ["link"],
        "runtime": [ABI],
        "schema": 1,
        "targets": [TARGET],
        "tool": "nvld",
        "version": version,
    }


def write_fake_nvld(path, capabilities=None):
    capabilities = capabilities if capabilities is not None else nvld_capabilities()
    path.write_text(
        f"#!{sys.executable}\nimport json,sys\n"
        f"capabilities={capabilities!r}\n"
        "if sys.argv[1:] == ['--capabilities']:\n"
        "    print(json.dumps(capabilities))\n"
        "    raise SystemExit(0)\n"
        "raise SystemExit(2)\n",
        encoding="utf-8")
    path.chmod(0o755)
    return path


def write_link_inputs(root: pathlib.Path):
    target = {
        "profile": "x86_64-linux-gnu", "os": "linux", "arch": "x86_64",
        "environment": "gnu", "cpu-features": [], "minimum-os": "4.19",
        "minimum-libc": "2.36", "abi": PROTOCOL_ABI,
        "runtime": {"family": ABI, "minimum-version": "1.0.0"},
    }
    sdk = {
        "schema": 1, "target": target, "triple": TARGET, "runtime-version": "1.0.0",
        "crt-before": [], "crt-after": [],
        "libraries": [{"group": [{"path": "/sdk/libnova_runtime.a",
                                  "digest": ARCHIVE_DIGEST}]}],
        "provides": [], "linker-symbols": [],
    }
    interface = {
        "schema": 1, "target": TARGET, "abi-family": ABI,
        "logical-type-policy": "native-c-abi-v1",
        "header-digest": "sha256:" + "0" * 64,
        "archive-digest": ARCHIVE_DIGEST, "provides": [],
    }
    sdk_path = root / "sdk.json"
    interface_path = root / "runtime-interface.json"
    sdk_path.write_text(json.dumps(sdk), encoding="utf-8")
    interface_path.write_text(json.dumps(interface), encoding="utf-8")
    return sdk_path, interface_path
