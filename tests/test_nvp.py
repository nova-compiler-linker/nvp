#!/usr/bin/env python3
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
NVP = ROOT / "tools" / "nvp.py"


def run_nvp(*args, cwd=None):
    return subprocess.run(
        ["python3", str(NVP), *args],
        cwd=cwd,
        text=True,
        capture_output=True,
        check=False,
    )


class NvpTest(unittest.TestCase):
    def make_package(self, root, name, version="0.1.0", dependency=None):
        root.mkdir(parents=True, exist_ok=True)
        (root / "src").mkdir(exist_ok=True)
        lines = [
            "[package]",
            f'name = "{name}"',
            f'version = "{version}"',
            'edition = "nova-2"',
            "",
        ]
        if dependency:
            lines += [
                "[dependencies]",
                f'{dependency[0]} = {{ path = "{dependency[1]}" }}',
                "",
            ]
        (root / "nvp.toml").write_text("\n".join(lines), encoding="utf-8")
        (root / "src" / "main.nova").write_text(
            "function main() -> int { return 0; }\n", encoding="utf-8"
        )

    def test_resolve_writes_stable_lock_for_path_dependency(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            self.make_package(root / "dep", "dep", "1.2.0")
            self.make_package(root / "app", "app", dependency=("dep", "../dep"))
            first = run_nvp("resolve", "--manifest", str(root / "app" / "nvp.toml"))
            self.assertEqual(first.returncode, 0, first.stderr)
            lock = (root / "app" / "nvp.lock").read_text(encoding="utf-8")
            second = run_nvp("resolve", "--manifest", str(root / "app" / "nvp.toml"))
            self.assertEqual(second.returncode, 0, second.stderr)
            self.assertEqual(lock, (root / "app" / "nvp.lock").read_text(encoding="utf-8"))
            self.assertIn('name = "dep"', lock)

    def test_locked_build_rejects_missing_lock(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            self.make_package(root, "app")
            result = run_nvp("build", "--locked", "--manifest", str(root / "nvp.toml"))
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("NVP-E-LOCK", result.stderr)

    def test_build_prepares_plan_but_never_claims_executable(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            self.make_package(root, "app")
            result = run_nvp("build", "--manifest", str(root / "nvp.toml"))
            self.assertEqual(result.returncode, 4, result.stderr)
            plan = root / ".nvp" / "build" / "x86_64-unknown-linux-gnu" / "nvp-build.json"
            self.assertTrue(plan.is_file())
            payload = json.loads(plan.read_text(encoding="utf-8"))
            self.assertEqual(payload["linker"]["status"], "unavailable")
            self.assertFalse((root / ".nvp" / "build" / "x86_64-unknown-linux-gnu" / "app").exists())

    def test_cycle_is_rejected_at_package_layer(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            self.make_package(root / "a", "a", dependency=("b", "../b"))
            self.make_package(root / "b", "b", dependency=("a", "../a"))
            result = run_nvp("resolve", "--manifest", str(root / "a" / "nvp.toml"))
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("package dependency cycle", result.stderr)

    def test_target_is_explicit_and_not_host_inferred(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            self.make_package(root, "app")
            result = run_nvp(
                "resolve", "--target", "native-host", "--manifest", str(root / "nvp.toml")
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("NVP-E-RESOLVE", result.stderr)

    def test_path_dependency_cannot_escape_project_root(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            self.make_package(root / "app", "app", dependency=("outside", "../../outside"))
            self.make_package(root.parent / "outside", "outside")
            result = run_nvp("resolve", "--manifest", str(root / "app" / "nvp.toml"))
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("escapes the project root", result.stderr)


if __name__ == "__main__":
    unittest.main()
