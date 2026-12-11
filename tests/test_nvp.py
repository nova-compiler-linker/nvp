#!/usr/bin/env python3
import json
import hashlib
import os
import shutil
import sys
import tarfile
import subprocess
import tempfile
import tomllib
import unittest
from pathlib import Path
from tools.nvp import load_package, satisfies, version_key


ROOT = Path(__file__).resolve().parents[1]
NVP = ROOT / "tools" / "nvp.py"


def run_nvp(*args, cwd=None):
    return subprocess.run(
        [sys.executable, str(NVP), *args],
        cwd=cwd,
        text=True,
        capture_output=True,
        check=False,
    )


class NvpTest(unittest.TestCase):
    def test_semver_prerelease_and_zero_major_ranges(self):
        self.assertTrue(satisfies("0.2.9", "^0.2.3"))
        self.assertFalse(satisfies("0.3.0", "^0.2.3"))
        self.assertTrue(satisfies("0.0.4", "^0.0.4"))
        self.assertFalse(satisfies("0.0.5", "^0.0.4"))
        self.assertFalse(satisfies("1.3.0-rc.1", "*"))
        self.assertTrue(satisfies("1.3.0-rc.1", ">=1.3.0-rc.1, <1.3.0"))
        self.assertLess(version_key("1.0.0-alpha.2"), version_key("1.0.0-alpha.10"))
        self.assertLess(version_key("1.0.0-rc.1"), version_key("1.0.0"))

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

    def make_nvld_main(self, root, capabilities=None):
        value = capabilities if capabilities is not None else {
            "abi": ["nvc-nova-2.0-elf-v1"],
            "extensions": ["nvc-2.0-static-link"],
            "operations": ["link"],
            "runtime": ["nova-runtime-v1"],
            "schema": 1, "targets": ["x86_64-unknown-linux-gnu"],
            "tool": "nvld", "version": "nvld test",
        }
        path = root / "nvld-main"
        path.write_text("#!/usr/bin/env python3\nimport json\n"
                        f"print(json.dumps({value!r}))\n", encoding="utf-8")
        path.chmod(0o755)
        return path

    def make_link_inputs(self, root, archive_digest=None):
        digest = archive_digest or "sha256:" + "1" * 64
        sdk = root / "sdk.json"
        runtime = root / "runtime.json"
        sdk.write_text(json.dumps({
            "schema": 1, "triple": "x86_64-unknown-linux-gnu",
            "runtime-version": "1.0.0",
            "target": {"profile": "x86_64-linux-gnu",
                       "abi": "nvc-nova-2.0-elf-v1",
                       "runtime": {"family": "nova-runtime-v1"}},
            "libraries": [{"group": [{"path": "/sdk/lib.a", "digest": digest}]}],
        }), encoding="utf-8")
        runtime.write_text(json.dumps({
            "schema": 1, "target": "x86_64-unknown-linux-gnu",
            "abi-family": "nova-runtime-v1",
            "logical-type-policy": "native-c-abi-v1",
            "archive-digest": digest, "provides": [],
        }), encoding="utf-8")
        return sdk, runtime

    def write_link_response_tool(self, path):
        path.write_text(
            "#!/usr/bin/env python3\nimport hashlib,json,pathlib,sys\n"
            "if sys.argv[1:] == ['--version']:\n"
            "    print('linker test'); raise SystemExit(0)\n"
            "out=pathlib.Path(sys.argv[sys.argv.index('--output')+1])\n"
            "data=out.read_bytes()\n"
            "print(json.dumps({'schema':1,'status':'ok','diagnostics':[],"
            "'request-id':'test','outputs':[{'path':str(out),'kind':'executable',"
            "'size':len(data),'digest':'sha256:'+hashlib.sha256(data).hexdigest()}]}))\n",
            encoding="utf-8")
        path.chmod(0o755)
        return path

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
            self.assertTrue(lock.startswith("lock_format = 2\n"))

    def test_metadata_is_stable_read_only_and_lock_aware(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            self.make_package(root / "dep", "dep")
            self.make_package(root / "app", "app", dependency=("dep", "../dep"))
            manifest = root / "app" / "nvp.toml"
            first = run_nvp("metadata", "--manifest", str(manifest))
            second = run_nvp("metadata", "--manifest", str(manifest))
            self.assertEqual(first.returncode, 0, first.stderr)
            self.assertEqual(second.returncode, 0, second.stderr)
            self.assertEqual(first.stdout, second.stdout)
            payload = json.loads(first.stdout)
            self.assertEqual(payload["schema"], 1)
            self.assertEqual(payload["root"], "app")
            self.assertEqual(payload["dependency_graph"], {"app": ["dep"], "dep": []})
            self.assertFalse((root / "app" / "nvp.lock").exists())

            missing_lock = run_nvp("metadata", "--frozen", "--manifest", str(manifest))
            self.assertNotEqual(missing_lock.returncode, 0)
            self.assertFalse((root / "app" / "nvp.lock").exists())
            resolve = run_nvp("resolve", "--manifest", str(manifest))
            self.assertEqual(resolve.returncode, 0, resolve.stderr)
            frozen = run_nvp("metadata", "--frozen", "--manifest", str(manifest))
            self.assertEqual(frozen.returncode, 0, frozen.stderr)
            self.assertEqual(frozen.stdout, first.stdout)

    def test_up_resolves_dependencies_and_writes_lock(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            self.make_package(root, "app")
            result = run_nvp("up", "--manifest", str(root / "nvp.toml"))
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertTrue((root / "nvp.lock").is_file())
            self.assertIn(str(root / "nvp.lock"), result.stdout)

    def test_update_can_select_registry_packages_and_preserves_other_versions(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            registry = root / "registry"
            archives = registry / "archives"
            archives.mkdir(parents=True)
            candidates = {"alpha": [], "beta": []}

            def add_candidate(name, version):
                package_root = registry / "work" / f"{name}-{version}"
                self.make_package(package_root, name, version)
                archive = archives / f"{name}-{version}.tar.gz"
                with tarfile.open(archive, "w:gz") as stream:
                    for path in sorted(package_root.rglob("*")):
                        if path.is_file():
                            stream.add(path, arcname=path.relative_to(package_root))
                candidates[name].append({
                    "version": version,
                    "archive": f"archives/{archive.name}",
                    "sha256": hashlib.sha256(archive.read_bytes()).hexdigest(),
                    "target": "x86_64-unknown-linux-gnu",
                    "abi": "nova-runtime-v1",
                    "kind": "nova",
                })

            add_candidate("alpha", "1.0.0")
            add_candidate("beta", "1.0.0")
            index = registry / "index.json"

            def write_index():
                index.write_text(json.dumps({"format": 1, "packages": candidates},
                                            sort_keys=True), encoding="utf-8")

            write_index()
            app = root / "app"
            self.make_package(app, "app")
            manifest = app / "nvp.toml"
            manifest.write_text(manifest.read_text(encoding="utf-8") +
                '\n[registries.default]\nindex = "../registry/index.json"\n'
                '\n[dependencies]\nalpha = { version = "^1.0.0", registry = "default" }\n'
                'beta = { version = "^1.0.0", registry = "default" }\n',
                encoding="utf-8")
            initial = run_nvp("resolve", "--manifest", str(manifest))
            self.assertEqual(initial.returncode, 0, initial.stderr)
            add_candidate("alpha", "1.1.0")
            add_candidate("beta", "1.1.0")
            write_index()

            updated = run_nvp("update", "alpha", "--manifest", str(manifest))
            self.assertEqual(updated.returncode, 0, updated.stderr)
            lock = tomllib.loads((app / "nvp.lock").read_text(encoding="utf-8"))
            versions = {item["name"]: item["version"] for item in lock["package"]}
            self.assertEqual(versions["alpha"], "1.1.0")
            self.assertEqual(versions["beta"], "1.0.0")

            before = (app / "nvp.lock").read_bytes()
            unknown = run_nvp("update", "missing", "--manifest", str(manifest))
            self.assertNotEqual(unknown.returncode, 0)
            self.assertEqual((app / "nvp.lock").read_bytes(), before)


    def test_publish_adds_local_registry_candidate_and_is_idempotent(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            library = root / "lib"
            self.make_package(library, "lib", "1.2.0")
            registry = root / "registry"
            registry.mkdir()
            index = registry / "index.json"
            first = run_nvp("publish", "--manifest", str(library / "nvp.toml"),
                            "--registry-index", str(index))
            self.assertEqual(first.returncode, 0, first.stderr)
            published = json.loads(first.stdout)
            self.assertEqual(published["package"], "lib@1.2.0")
            archive = registry / published["archive"]
            self.assertTrue(archive.is_file())
            self.assertEqual(published["sha256"], hashlib.sha256(archive.read_bytes()).hexdigest())
            index_data = json.loads(index.read_text(encoding="utf-8"))
            self.assertEqual(index_data["format"], 1)
            self.assertEqual(index_data["packages"]["lib"][0]["version"], "1.2.0")
            self.assertEqual(index_data["packages"]["lib"][0]["kind"], "nova")
            with tarfile.open(archive, "r:gz") as stream:
                names = set(stream.getnames())
            self.assertIn("nvp.toml", names)
            self.assertIn("src/main.nova", names)
            self.assertNotIn("nvp.lock", names)
            again = run_nvp("publish", "--manifest", str(library / "nvp.toml"),
                            "--registry-index", str(index))
            self.assertEqual(again.returncode, 0, again.stderr)
            self.assertEqual(json.loads(again.stdout)["status"], "unchanged")

            app = root / "app"
            self.make_package(app, "app")
            manifest = app / "nvp.toml"
            manifest.write_text(manifest.read_text(encoding="utf-8") +
                '\n[registries.default]\nindex = "../registry/index.json"\n'
                '\n[dependencies]\nlib = { version = "^1.2.0", registry = "default" }\n',
                encoding="utf-8")
            resolved = run_nvp("resolve", "--manifest", str(manifest))
            self.assertEqual(resolved.returncode, 0, resolved.stderr)
            lock = tomllib.loads((app / "nvp.lock").read_text(encoding="utf-8"))
            versions = {item["name"]: item["version"] for item in lock["package"]}
            self.assertEqual(versions["lib"], "1.2.0")
            fetched = run_nvp("fetch", "--manifest", str(manifest), "--frozen")
            self.assertEqual(fetched.returncode, 0, fetched.stderr)

    def test_lockfile_is_relocatable_across_workspace_roots(self):
        with tempfile.TemporaryDirectory() as left, tempfile.TemporaryDirectory() as right:
            lock_texts = []
            for base in (Path(left), Path(right)):
                self.make_package(base / "dep", "dep", "1.2.0")
                self.make_package(base / "app", "app", dependency=("dep", "../dep"))
                result = run_nvp("resolve", "--manifest", str(base / "app/nvp.toml"))
                self.assertEqual(result.returncode, 0, result.stderr)
                lock_texts.append((base / "app/nvp.lock").read_text(encoding="utf-8"))
            self.assertEqual(lock_texts[0], lock_texts[1])

    def test_source_identity_ignores_version_control_metadata(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            self.make_package(root, "app")
            package = load_package(root)
            expected = package.source_digest
            git_dir = root / ".git"
            (git_dir / "objects").mkdir(parents=True)
            (git_dir / "objects" / "pack").write_bytes(b"repository-specific object data")
            self.assertEqual(load_package(root).source_digest, expected)
            shutil.rmtree(git_dir)
            git_dir.write_text("gitdir: ../shared/worktree.git\n", encoding="utf-8")
            self.assertEqual(load_package(root).source_digest, expected)

    def test_workspace_members_are_resolved_locked_and_defaults_selected(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            self.make_package(root, "app")
            self.make_package(root / "packages" / "core", "core")
            self.make_package(root / "packages" / "tools", "tools",
                              dependency=("core", "../core"))
            manifest = root / "nvp.toml"
            with manifest.open("a", encoding="utf-8") as stream:
                stream.write('\n[workspace]\nmembers = ["packages/core", "packages/tools"]\n'
                             'default_members = ["packages/core"]\n')
            resolve = run_nvp("resolve", "--manifest", str(manifest))
            self.assertEqual(resolve.returncode, 0, resolve.stderr)
            lock = (root / "nvp.lock").read_text(encoding="utf-8")
            self.assertIn('source = "workspace:packages/core"', lock)
            self.assertIn('source = "workspace:packages/tools"', lock)
            listing = run_nvp("list", "--manifest", str(manifest))
            self.assertEqual(listing.returncode, 0, listing.stderr)
            self.assertIn("core 0.1.0", listing.stdout)
            self.assertIn("tools 0.1.0", listing.stdout)
            frozen = run_nvp("resolve", "--manifest", str(manifest), "--frozen")
            self.assertEqual(frozen.returncode, 0, frozen.stderr)
            nvc = root / "nvc-stub"
            nvc.write_text("#!/usr/bin/env python3\nimport pathlib,sys\n"
                "if '--version' in sys.argv: print('nvc test'); raise SystemExit(0)\n"
                "for opt,data in [('--output',b'; ir'),('--manifest',b'{}')] :\n"
                " pathlib.Path(sys.argv[sys.argv.index(opt)+1]).write_bytes(data)\n",
                encoding="utf-8")
            nvc.chmod(0o755)
            built = run_nvp("build", "--manifest", str(manifest), "--nvc", str(nvc))
            self.assertEqual(built.returncode, 4, built.stderr)
            report = json.loads((root / ".nvp/build/x86_64-unknown-linux-gnu/nvp-build.json")
                                .read_text(encoding="utf-8"))
            self.assertEqual(report["cache_misses"], ["app", "core"])

    def test_workspace_rejects_escape_and_duplicate_member_paths(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "workspace"
            self.make_package(root, "app")
            outside = Path(temporary) / "outside"
            self.make_package(outside, "outside")
            manifest = root / "nvp.toml"
            base = manifest.read_text(encoding="utf-8")
            for members in ('["../outside"]', '["packages/a", "packages/a"]'):
                manifest.write_text(base + f'\n[workspace]\nmembers = {members}\n', encoding="utf-8")
                result = run_nvp("resolve", "--manifest", str(manifest))
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("NVP-E-MANIFEST", result.stderr)

    def test_locked_build_rejects_missing_lock(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            self.make_package(root, "app")
            result = run_nvp("build", "--locked", "--manifest", str(root / "nvp.toml"))
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("NVP-E-LOCK", result.stderr)

    def test_locked_resolve_rejects_manifest_drift_without_rewriting_lock(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            self.make_package(root, "app")
            initial = run_nvp("resolve", "--manifest", str(root / "nvp.toml"))
            self.assertEqual(initial.returncode, 0, initial.stderr)
            lock = root / "nvp.lock"
            original_lock = lock.read_bytes()
            manifest = root / "nvp.toml"
            manifest.write_text(manifest.read_text(encoding="utf-8").replace("0.1.0", "0.2.0"),
                                encoding="utf-8")
            result = run_nvp("resolve", "--frozen", "--manifest", str(manifest))
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("NVP-E-LOCK", result.stderr)
            self.assertEqual(lock.read_bytes(), original_lock)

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
            self.assertEqual(payload["runtime_profile"], "nova-runtime-v1")
            self.assertEqual(payload["nvp_version"], "0.1.0")
            self.assertEqual(payload["toolchain"]["nvp"]["version"], "0.1.0")
            self.assertTrue(payload["toolchain"]["nvp"]["sha256"])
            self.assertTrue(payload["manifest_sha256"])
            self.assertTrue(payload["lock_sha256"])
            self.assertEqual(payload["dependency_graph"], {"app": []})

    def test_explicit_link_pipeline_records_verified_executable(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            self.make_package(root, "app")
            nvc = root / "nvc-stub"
            nvc.write_text("#!/usr/bin/env python3\nimport hashlib,json,pathlib,sys\n"
                           "if '--version' in sys.argv: print('nvc test'); raise SystemExit(0)\n"
                           "out=pathlib.Path(sys.argv[sys.argv.index('-o')+1]); out.write_bytes(b'ELF-test')\n"
                           "data=out.read_bytes()\n"
                           "print(json.dumps({'schema':1,'status':'ok','diagnostics':[],'request-id':'test',"
                           "'outputs':[{'path':str(out),'kind':'executable','size':len(data),"
                           "'digest':'sha256:'+hashlib.sha256(data).hexdigest()}]}))\n",
                           encoding="utf-8")
            nvc.chmod(0o755)
            tools = []
            for name in ("backend", "binder"):
                tool = root / name
                tool.write_text("#!/bin/sh\necho test-tool\n", encoding="utf-8")
                tool.chmod(0o755)
                tools.append(tool)
            compiler_link = self.write_link_response_tool(root / "compiler-link")
            nvld_main = self.make_nvld_main(root)
            sdk, runtime = self.make_link_inputs(root)
            output = root / "app"
            result = run_nvp("build", "--manifest", str(root / "nvp.toml"),
                             "--link", "--entrypoint", "--nvc", str(nvc),
                             "--backend", str(tools[0]), "--nvld", str(nvld_main),
                             "--nvld-object-bind", str(tools[1]),
                             "--nvld-compiler-link", str(compiler_link), "--sdk", str(sdk),
                             "--runtime-interface", str(runtime), "--output", str(output))
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(output.read_bytes(), b"ELF-test")
            report = json.loads((root / ".nvp/build/x86_64-unknown-linux-gnu/nvp-build.json")
                                .read_text(encoding="utf-8"))
            self.assertEqual(report["linker"]["status"], "succeeded")
            self.assertEqual(report["linker"]["sha256"], hashlib.sha256(b"ELF-test").hexdigest())
            self.assertEqual(report["toolchain"]["nvc"]["version"], "nvc test")

    def test_link_rejects_tool_replacement_during_executable_pipeline(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            self.make_package(root, "app")
            backend = root / "backend"
            backend.write_text("#!/bin/sh\necho backend-v1\n", encoding="utf-8")
            backend.chmod(0o755)
            nvc = root / "nvc-stub"
            nvc.write_text(
                "#!/usr/bin/env python3\nimport hashlib,json,pathlib,sys\n"
                "if '--version' in sys.argv: print('nvc test'); raise SystemExit(0)\n"
                "backend=pathlib.Path(sys.argv[sys.argv.index('--backend')+1])\n"
                "backend.write_text('#!/bin/sh\\necho backend-v2\\n')\n"
                "out=pathlib.Path(sys.argv[sys.argv.index('-o')+1]); out.write_bytes(b'ELF-test')\n"
                "data=out.read_bytes()\n"
                "print(json.dumps({'schema':1,'status':'ok','diagnostics':[],'request-id':'test',"
                "'outputs':[{'path':str(out),'kind':'executable','size':len(data),"
                "'digest':'sha256:'+hashlib.sha256(data).hexdigest()}]}))\n",
                encoding="utf-8")
            nvc.chmod(0o755)
            tools = []
            for name in ("binder",):
                tool = root / name
                tool.write_text("#!/bin/sh\necho test-tool\n", encoding="utf-8")
                tool.chmod(0o755)
                tools.append(tool)
            compiler_link = self.write_link_response_tool(root / "compiler-link")
            nvld_main = self.make_nvld_main(root)
            sdk, runtime = self.make_link_inputs(root)
            result = run_nvp("build", "--manifest", str(root / "nvp.toml"),
                "--link", "--entrypoint", "--nvc", str(nvc), "--backend", str(backend),
                "--nvld", str(nvld_main),
                "--nvld-object-bind", str(tools[0]), "--nvld-compiler-link", str(compiler_link),
                "--sdk", str(sdk), "--runtime-interface", str(runtime),
                "--output", str(root / "app-executable"))
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("NVP-E-TOOLCHAIN", result.stderr)

    def test_link_failures_are_recorded_without_claiming_success(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            self.make_package(root, "app")
            report_path = root / ".nvp/build/x86_64-unknown-linux-gnu/nvp-build.json"
            nvld_main = self.make_nvld_main(root)
            sdk, runtime = self.make_link_inputs(root)
            tools = []
            for name in ("backend", "binder"):
                tool = root / name
                tool.write_text("#!/bin/sh\necho test-tool\n", encoding="utf-8")
                tool.chmod(0o755)
                tools.append(tool)
            compiler_link = self.write_link_response_tool(root / "compiler-link")
            base = ["build", "--manifest", str(root / "nvp.toml"), "--link",
                    "--entrypoint", "--nvc", str(root / "nvc-stub"),
                    "--backend", str(tools[0]), "--nvld", str(nvld_main),
                    "--nvld-object-bind", str(tools[1]),
                    "--nvld-compiler-link", str(compiler_link), "--sdk", str(sdk),
                    "--runtime-interface", str(runtime), "--output", str(root / "app")]
            missing = run_nvp(*[x for i, x in enumerate(base)
                                if x != "--nvld" and base[i - 1] != "--nvld"])
            self.assertNotEqual(missing.returncode, 0)
            report = json.loads(report_path.read_text(encoding="utf-8"))
            self.assertEqual(report["linker"]["status"], "unavailable")
            self.assertEqual(report["linker"]["stage"], "tools")
            self.assertEqual(report["linker"]["error"]["code"], "NVP-E-LINKER")

            bad_nvld = self.make_nvld_main(root, {
                "abi": ["nvc-nova-2.0-elf-v1"], "extensions": ["nvc-2.0-static-link"],
                "operations": [], "runtime": ["nova-runtime-v1"], "schema": 1,
                "targets": ["x86_64-unknown-linux-gnu"], "tool": "nvld",
                "version": "fake-nvld 1"})
            rejected = run_nvp(*[str(bad_nvld) if x == str(nvld_main) else x for x in base])
            self.assertNotEqual(rejected.returncode, 0)
            self.assertIn("does not advertise required operation", rejected.stderr)
            report = json.loads(report_path.read_text(encoding="utf-8"))
            self.assertEqual(report["linker"]["status"], "rejected")
            self.assertEqual(report["linker"]["stage"], "capabilities")

            self.make_nvld_main(root)
            nvc = root / "nvc-stub"
            nvc.write_text("#!/usr/bin/env python3\nimport sys\n"
                           "if '--version' in sys.argv: print('nvc test'); raise SystemExit(0)\n"
                           "print('link failed', file=sys.stderr)\n"
                           "raise SystemExit(5)\n", encoding="utf-8")
            nvc.chmod(0o755)
            output = root / "app"
            output.write_bytes(b"OLD-EXECUTABLE")
            failed = run_nvp(*base)
            self.assertNotEqual(failed.returncode, 0)
            self.assertIn("failed with exit 5", failed.stderr)
            self.assertEqual(output.read_bytes(), b"OLD-EXECUTABLE")
            report = json.loads(report_path.read_text(encoding="utf-8"))
            self.assertEqual(report["linker"]["status"], "failed")
            self.assertEqual(report["linker"]["stage"], "link")
            self.assertEqual(report["linker"]["error"]["code"], "NVP-E-LINKER")
            self.assertEqual(report["linker"]["output_state"]["present"], True)
            self.assertEqual(report["linker"]["output_state"]["sha256"],
                             hashlib.sha256(b"OLD-EXECUTABLE").hexdigest())
            self.assertNotIn("sha256", report["linker"])

    def test_link_rejects_unverified_linker_response(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            self.make_package(root, "app")
            nvc = root / "nvc-stub"
            nvc.write_text(
                "#!/usr/bin/env python3\nimport json,pathlib,sys\n"
                "if '--version' in sys.argv: print('nvc test'); raise SystemExit(0)\n"
                "out=pathlib.Path(sys.argv[sys.argv.index('-o')+1]); out.write_bytes(b'ELF-test')\n"
                "print(json.dumps({'schema':1,'status':'ok','diagnostics':[],'request-id':'test',"
                "'outputs':[{'path':str(out),'kind':'executable','size':8,"
                "'digest':'sha256:'+'0'*64}]}))\n", encoding="utf-8")
            nvc.chmod(0o755)
            tools = []
            for name in ("backend", "binder"):
                tool = root / name
                tool.write_text("#!/bin/sh\necho test-tool\n", encoding="utf-8")
                tool.chmod(0o755)
                tools.append(tool)
            sdk, runtime = self.make_link_inputs(root)
            result = run_nvp(
                "build", "--manifest", str(root / "nvp.toml"), "--link",
                "--entrypoint", "--nvc", str(nvc), "--backend", str(tools[0]),
                "--nvld", str(self.make_nvld_main(root)),
                "--nvld-object-bind", str(tools[1]),
                "--nvld-compiler-link", str(self.write_link_response_tool(root / "compiler-link")),
                "--sdk", str(sdk), "--runtime-interface", str(runtime),
                "--output", str(root / "app-executable"))
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("NVP-E-LINK", result.stderr)
            self.assertIn("digest does not match", result.stderr)

    def test_explicit_link_pipeline_binds_nova_dependency(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            self.make_package(root / "dep", "dep")
            self.make_package(root / "app", "app", dependency=("dep", "../dep"))
            nvc = root / "nvc-stub"
            nvc.write_text("#!/usr/bin/env python3\nimport hashlib,json,pathlib,sys\n"
                "if '--version' in sys.argv: print('nvc test'); raise SystemExit(0)\n"
                "key='--output' if '--output' in sys.argv else '-o'; out=pathlib.Path(sys.argv[sys.argv.index(key)+1])\n"
                "if '--emit=exe' in sys.argv:\n"
                " out.write_bytes(b'ELF-test'); data=out.read_bytes()\n"
                " print(json.dumps({'schema':1,'status':'ok','diagnostics':[],'request-id':'test',"
                "'outputs':[{'path':str(out),'kind':'executable','size':len(data),"
                "'digest':'sha256:'+hashlib.sha256(data).hexdigest()}]})); raise SystemExit(0)\n"
                "man=pathlib.Path(sys.argv[sys.argv.index('--manifest')+1]); abi=pathlib.Path(sys.argv[sys.argv.index('--abi-declarations')+1])\n"
                "ir=b'; fake ir\\n'; h=14695981039346656037\n"
                "for b in ir: h=((h^b)*1099511628211)&((1<<64)-1)\n"
                "out.write_bytes(ir); man.write_text(json.dumps({'schema':1,'llvm_ir_version':18,'runtime_abi':'nova-runtime-v1','target':'x86_64-unknown-linux-gnu','ir_fingerprint_fnv1a64':f'{h:016x}','data_layout':''})); abi.write_text('{}')\n",
                encoding="utf-8")
            nvc.chmod(0o755)
            backend = root / "backend"
            backend.write_text("#!/usr/bin/env python3\nimport pathlib,sys\n"
                "if '--version' in sys.argv: print('backend test'); raise SystemExit(0)\n"
                "pathlib.Path(sys.argv[sys.argv.index('-o')+1]).write_bytes(b'OBJECT')\n",
                encoding="utf-8")
            backend.chmod(0o755)
            binder = root / "binder"
            binder.write_text("#!/usr/bin/env python3\nimport hashlib,json,pathlib,sys\n"
                "if '--version' in sys.argv: print('binder test'); raise SystemExit(0)\n"
                "out=pathlib.Path(sys.argv[-1]); out.write_bytes(b'BOUND'); data=out.read_bytes()\n"
                "print(json.dumps({'schema':1,'status':'ok','path':str(out),"
                "'digest':'sha256:'+hashlib.sha256(data).hexdigest(),'size':len(data),"
                "'already-bound':False,'warning':''}))\n", encoding="utf-8")
            binder.chmod(0o755)
            compiler_link = self.write_link_response_tool(root / "compiler-link")
            nvld_main = self.make_nvld_main(root)
            sdk, runtime = self.make_link_inputs(root)
            result = run_nvp("build", "--manifest", str(root / "app/nvp.toml"),
                "--link", "--entrypoint", "--nvc", str(nvc), "--backend", str(backend),
                "--nvld", str(nvld_main),
                "--nvld-object-bind", str(binder), "--nvld-compiler-link", str(compiler_link),
                "--sdk", str(sdk), "--runtime-interface", str(runtime),
                "--output", str(root / "app/app"))
            self.assertEqual(result.returncode, 0, result.stderr)
            report = json.loads((root / "app/.nvp/build/x86_64-unknown-linux-gnu/nvp-build.json")
                                .read_text(encoding="utf-8"))
            self.assertEqual(report["linker"]["status"], "succeeded")
            self.assertEqual(len(report["linker"]["package_objects"]), 1)

    def test_run_executes_only_reported_fresh_executable(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            self.make_package(root, "app")
            nvc = root / "nvc-stub"
            nvc.write_text("#!/usr/bin/env python3\nimport hashlib,json,pathlib,sys\n"
                "if '--version' in sys.argv: print('nvc test'); raise SystemExit(0)\n"
                "key='--output' if '--output' in sys.argv else '-o'; out=pathlib.Path(sys.argv[sys.argv.index(key)+1])\n"
                "out.write_text('#!/bin/sh\\n[ \\\"$1\\\" = hello ] || exit 99\\nexit 17\\n'); out.chmod(0o755)\n"
                "data=out.read_bytes()\n"
                "print(json.dumps({'schema':1,'status':'ok','diagnostics':[],'request-id':'test',"
                "'outputs':[{'path':str(out),'kind':'executable','size':len(data),"
                "'digest':'sha256:'+hashlib.sha256(data).hexdigest()}]}))\n",
                encoding="utf-8")
            nvc.chmod(0o755)
            tools = []
            for name in ("backend", "binder"):
                tool = root / name
                tool.write_text("#!/bin/sh\necho test-tool\n", encoding="utf-8")
                tool.chmod(0o755)
                tools.append(tool)
            compiler_link = self.write_link_response_tool(root / "compiler-link")
            nvld_main = self.make_nvld_main(root)
            sdk, runtime = self.make_link_inputs(root)
            result = run_nvp("run", "--manifest", str(root / "nvp.toml"),
                "--entrypoint", "--nvc", str(nvc), "--backend", str(tools[0]),
                "--nvld", str(nvld_main),
                "--nvld-object-bind", str(tools[1]), "--nvld-compiler-link", str(compiler_link),
                "--sdk", str(sdk), "--runtime-interface", str(runtime), "--", "hello")
            self.assertEqual(result.returncode, 17, result.stderr)
            self.assertFalse((root / ".nvp" / "build" / "x86_64-unknown-linux-gnu" / "app").exists())

    def test_cycle_is_rejected_at_package_layer(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            self.make_package(root / "a", "a", dependency=("b", "../b"))
            self.make_package(root / "b", "b", dependency=("a", "../a"))
            result = run_nvp("resolve", "--manifest", str(root / "a" / "nvp.toml"))
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("package dependency cycle", result.stderr)

    def test_same_package_identity_with_different_content_is_rejected(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            self.make_package(root / "app", "app")
            self.make_package(root / "depa", "depa", dependency=("shared", "../shared_a"))
            self.make_package(root / "depb", "depb", dependency=("shared", "../shared_b"))
            self.make_package(root / "shared_a", "shared", "1.0.0")
            self.make_package(root / "shared_b", "shared", "1.0.0")
            (root / "shared_b/src/main.nova").write_text("function changed() -> int { return 1; }\n", encoding="utf-8")
            manifest = root / "app/nvp.toml"
            manifest.write_text(manifest.read_text(encoding="utf-8") +
                '\n[dependencies]\ndepa = { path = "../depa" }\ndepb = { path = "../depb" }\n',
                encoding="utf-8")
            result = run_nvp("resolve", "--manifest", str(manifest))
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("different contents", result.stderr)

    def test_build_rejects_source_mutation_during_compilation(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            self.make_package(root, "app")
            compiler = root.parent / (root.name + "-mutating-nvc")
            source = root / "src/main.nova"
            compiler.write_text(
                "#!/usr/bin/env python3\nimport pathlib,sys\n"
                "if '--version' in sys.argv: print('mutator 1'); raise SystemExit(0)\n"
                "a=sys.argv; pathlib.Path(a[a.index('--output')+1]).write_text('IR')\n"
                "pathlib.Path(a[a.index('--manifest')+1]).write_text('{}')\n"
                f"pathlib.Path({str(source)!r}).write_text('changed')\n",
                encoding="utf-8")
            compiler.chmod(0o755)
            result = run_nvp("build", "--nvc", str(compiler), "--manifest", str(root / "nvp.toml"))
            self.assertNotEqual(result.returncode, 4)
            self.assertIn("sources changed during build", result.stderr)
            report = json.loads((root / ".nvp/build/x86_64-unknown-linux-gnu/nvp-build.json").read_text())
            self.assertEqual(report["link_inputs"], [])
            compiler.unlink(missing_ok=True)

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

    def test_dependency_name_must_match_resolved_package(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            self.make_package(root / "app", "app")
            self.make_package(root / "actual", "actual")
            manifest = root / "app/nvp.toml"
            manifest.write_text(manifest.read_text(encoding="utf-8") +
                '\n[dependencies]\nexpected = { path = "../actual" }\n', encoding="utf-8")
            result = run_nvp("resolve", "--manifest", str(manifest))
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("resolved to package 'actual'", result.stderr)

    def make_registry(self, root, package_name="dep", version="1.2.0", malicious=False):
        registry = root / "registry"
        registry.mkdir(parents=True)
        package = root / "archive-package"
        self.make_package(package, package_name, version)
        archive = registry / "dep.tar.gz"
        with tarfile.open(archive, "w:gz") as stream:
            if malicious:
                import io
                if malicious == "symlink":
                    member = tarfile.TarInfo("src/link")
                    member.type = tarfile.SYMTYPE
                    member.linkname = "../../escape"
                    stream.addfile(member)
                else:
                    member = tarfile.TarInfo({
                        True: "../escape", "absolute": "/escape",
                        "windows": "C:\\escape", "duplicate": "same",
                    }.get(malicious, "../escape"))
                    member.size = 1
                    stream.addfile(member, io.BytesIO(b"x"))
                    if malicious == "duplicate":
                        stream.addfile(member, io.BytesIO(b"x"))
            else:
                for path in package.rglob("*"):
                    if path.is_file():
                        stream.add(path, arcname=path.relative_to(package))
        digest = hashlib.sha256(archive.read_bytes()).hexdigest()
        (registry / "index.json").write_text(json.dumps({
            "format": 1,
            "packages": {package_name: [{
                "version": version, "archive": "dep.tar.gz", "sha256": digest,
                "target": "x86_64-unknown-linux-gnu", "abi": "nova-runtime-v1",
                "kind": "nova",
            }]},
        }), encoding="utf-8")
        return registry

    def test_local_registry_resolves_and_caches_verified_archive(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            registry = self.make_registry(root)
            app = root / "app"
            self.make_package(app, "app")
            (app / "nvp.toml").write_text(
                (app / "nvp.toml").read_text(encoding="utf-8") +
                '\n[registries.default]\nindex = "../registry/index.json"\n'
                '\n[dependencies]\ndep = { version = "^1.0.0", registry = "default" }\n',
                encoding="utf-8",
            )
            result = run_nvp("resolve", "--manifest", str(app / "nvp.toml"))
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn('"version": "1.2.0"', result.stdout)
            lock = (app / "nvp.lock").read_text(encoding="utf-8")
            self.assertIn('source_type = "registry"', lock)
            self.assertIn("archive_sha256 =", lock)
            self.assertTrue((app / ".nvp/cache/sha256").is_dir())
            offline = run_nvp("resolve", "--offline", "--manifest", str(app / "nvp.toml"))
            self.assertEqual(offline.returncode, 0, offline.stderr)
            cached_source = next((app / ".nvp/cache/sha256").glob("*/*/src/main.nova"))
            cached_source.write_text("tampered\n", encoding="utf-8")
            corrupt_offline = run_nvp("resolve", "--offline", "--manifest", str(app / "nvp.toml"))
            self.assertNotEqual(corrupt_offline.returncode, 0)
            self.assertIn("offline cache missing", corrupt_offline.stderr)
            repaired = run_nvp("resolve", "--manifest", str(app / "nvp.toml"))
            self.assertEqual(repaired.returncode, 0, repaired.stderr)

    def test_concurrent_registry_resolve_writes_one_valid_cache_entry(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            self.make_registry(root)
            app = root / "app"
            self.make_package(app, "app")
            manifest = app / "nvp.toml"
            manifest.write_text(manifest.read_text(encoding="utf-8") +
                '\n[registries.default]\nindex = "../registry/index.json"\n'
                '\n[dependencies]\ndep = { version = "^1.0.0", registry = "default" }\n',
                encoding="utf-8")
            command = [sys.executable, str(NVP), "resolve", "--manifest", str(manifest)]
            processes = [subprocess.Popen(command, cwd=ROOT, text=True,
                                          stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                         for _ in range(2)]
            results = [process.communicate(timeout=10) + (process.returncode,)
                       for process in processes]
            for stdout, stderr, code in results:
                self.assertEqual(code, 0, stderr)
            cache_entries = list((app / ".nvp/cache/sha256").glob("*/*/nvp.toml"))
            self.assertEqual(len(cache_entries), 1)
            lock_before = (app / "nvp.lock").read_bytes()
            self.assertTrue(lock_before)
            repeated = run_nvp("resolve", "--manifest", str(manifest))
            self.assertEqual(repeated.returncode, 0, repeated.stderr)
            self.assertEqual((app / "nvp.lock").read_bytes(), lock_before)

    def test_frozen_resolve_uses_locked_cached_registry_version(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            registry = self.make_registry(root)
            app = root / "app"
            self.make_package(app, "app")
            manifest = app / "nvp.toml"
            manifest.write_text(manifest.read_text(encoding="utf-8") +
                '\n[registries.default]\nindex = "../registry/index.json"\n'
                '\n[dependencies]\ndep = { version = "^1.0.0", registry = "default" }\n',
                encoding="utf-8")
            initial = run_nvp("resolve", "--manifest", str(manifest))
            self.assertEqual(initial.returncode, 0, initial.stderr)
            locked_text = (app / "nvp.lock").read_text(encoding="utf-8")
            (registry / "index.json").write_text(
                json.dumps({"format": 1, "packages": {"dep": []}}), encoding="utf-8")
            frozen = run_nvp("resolve", "--frozen", "--manifest", str(manifest))
            self.assertEqual(frozen.returncode, 0, frozen.stderr)
            self.assertEqual((app / "nvp.lock").read_text(encoding="utf-8"), locked_text)

    def test_pinned_local_git_source_and_frozen_cache(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            repository = root / "git-dep"
            self.make_package(repository, "dep", "1.4.0")
            subprocess.run(["git", "init", "--quiet", str(repository)], check=True)
            subprocess.run(["git", "-C", str(repository), "add", "nvp.toml", "src/main.nova"], check=True)
            subprocess.run(["git", "-C", str(repository), "-c", "user.name=nvp-test",
                            "-c", "user.email=nvp@example.invalid", "commit", "--quiet", "-m", "fixture"],
                           check=True)
            revision = subprocess.run(["git", "-C", str(repository), "rev-parse", "HEAD"],
                                      check=True, text=True, capture_output=True).stdout.strip()
            app = root / "app"
            self.make_package(app, "app")
            manifest = app / "nvp.toml"
            manifest.write_text(manifest.read_text(encoding="utf-8") +
                f'\n[dependencies]\ndep = {{ git = "{repository.as_uri()}", rev = "{revision}" }}\n',
                encoding="utf-8")
            resolved = run_nvp("resolve", "--manifest", str(manifest))
            self.assertEqual(resolved.returncode, 0, resolved.stderr)
            lock = (app / "nvp.lock").read_text(encoding="utf-8")
            self.assertIn(f'git_revision = "{revision}"', lock)
            self.assertIn('source_type = "git"', lock)
            shutil.rmtree(app / ".nvp/cache/git")
            frozen = run_nvp("resolve", "--frozen", "--manifest", str(manifest))
            self.assertEqual(frozen.returncode, 0, frozen.stderr)

    def test_https_git_requires_explicit_network_authorization(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            self.make_package(root, "app")
            manifest = root / "nvp.toml"
            manifest.write_text(manifest.read_text(encoding="utf-8") +
                '\n[dependencies]\ndep = { git = "https://example.invalid/dep.git", '
                'rev = "0123456789abcdef0123456789abcdef01234567" }\n',
                encoding="utf-8")
            result = run_nvp("resolve", "--manifest", str(manifest))
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("requires --allow-network", result.stderr)

    def test_clean_cache_preserves_manifest_and_lock(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            self.make_package(root, "app")
            resolved = run_nvp("resolve", "--manifest", str(root / "nvp.toml"))
            self.assertEqual(resolved.returncode, 0, resolved.stderr)
            lock = root / "nvp.lock"
            before = lock.read_bytes()
            cache = root / ".nvp/cache"
            cache.mkdir(parents=True)
            (cache / "sentinel").write_text("cache", encoding="utf-8")
            cleaned = run_nvp("clean", "--cache", "--manifest", str(root / "nvp.toml"))
            self.assertEqual(cleaned.returncode, 0, cleaned.stderr)
            self.assertFalse(cache.exists())
            self.assertEqual(lock.read_bytes(), before)
            self.assertTrue((root / "nvp.toml").is_file())

    def test_registry_rejects_archive_traversal(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            self.make_registry(root, malicious=True)
            app = root / "app"
            self.make_package(app, "app")
            (app / "nvp.toml").write_text(
                (app / "nvp.toml").read_text(encoding="utf-8") +
                '\n[registries.default]\nindex = "../registry/index.json"\n'
                '\n[dependencies]\ndep = { version = "^1.0.0", registry = "default" }\n',
                encoding="utf-8",
            )
            result = run_nvp("resolve", "--manifest", str(app / "nvp.toml"))
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("unsafe archive path", result.stderr)

    def test_registry_rejects_portable_path_attacks_and_symlinks(self):
        for attack in ("absolute", "windows", "symlink", "duplicate"):
            with self.subTest(attack=attack), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                self.make_registry(root, malicious=attack)
                app = root / "app"
                self.make_package(app, "app")
                (app / "nvp.toml").write_text(
                    (app / "nvp.toml").read_text(encoding="utf-8") +
                    '\n[registries.default]\nindex = "../registry/index.json"\n'
                    '\n[dependencies]\ndep = { version = "^1.0.0", registry = "default" }\n',
                    encoding="utf-8",
                )
                result = run_nvp("resolve", "--manifest", str(app / "nvp.toml"))
                self.assertNotEqual(result.returncode, 0)

    def test_registry_index_rejects_duplicate_json_keys(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            self.make_registry(root)
            index = root / "registry/index.json"
            index.write_text('{"format":1,"format":1,"packages":{}}', encoding="utf-8")
            app = root / "app"
            self.make_package(app, "app")
            manifest = app / "nvp.toml"
            manifest.write_text(manifest.read_text(encoding="utf-8") +
                '\n[registries.default]\nindex = "../registry/index.json"\n'
                '\n[dependencies]\ndep = { version = "^1.0.0", registry = "default" }\n',
                encoding="utf-8")
            result = run_nvp("resolve", "--manifest", str(manifest))
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("duplicate JSON key", result.stderr)

    def test_managed_cache_symlink_cannot_redirect_writes(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            self.make_registry(root)
            app = root / "app"
            self.make_package(app, "app")
            manifest = app / "nvp.toml"
            manifest.write_text(manifest.read_text(encoding="utf-8") +
                '\n[registries.default]\nindex = "../registry/index.json"\n'
                '\n[dependencies]\ndep = { version = "^1.0.0", registry = "default" }\n',
                encoding="utf-8")
            (app / ".nvp").mkdir()
            outside = root / "outside-cache"
            outside.mkdir()
            (app / ".nvp/cache").symlink_to(outside, target_is_directory=True)
            result = run_nvp("resolve", "--manifest", str(manifest))
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("NVP-E-PATH", result.stderr)
            self.assertEqual(list(outside.iterdir()), [])

    def test_manifest_rejects_unknown_fields_and_target_mismatch(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            self.make_package(root, "app")
            manifest = root / "nvp.toml"
            manifest.write_text(manifest.read_text(encoding="utf-8") + "\ntyop = true\n", encoding="utf-8")
            unknown = run_nvp("resolve", "--manifest", str(manifest))
            self.assertNotEqual(unknown.returncode, 0)
            self.assertIn("unknown field", unknown.stderr)
            manifest.write_text(manifest.read_text(encoding="utf-8").replace("tyop = true\n", "") +
                                '\n[build]\ntarget = "other-target"\n', encoding="utf-8")
            mismatch = run_nvp("resolve", "--manifest", str(manifest))
            self.assertNotEqual(mismatch.returncode, 0)
            self.assertIn("target/ABI", mismatch.stderr)

    def test_add_remove_are_transactional_and_fetch_does_not_compile(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            self.make_package(root / "dep", "dep", "1.0.0")
            app = root / "app"
            self.make_package(app, "app")
            original = (app / "nvp.toml").read_bytes()
            failed = run_nvp("add", "missing", "--path", "../missing",
                             "--manifest", str(app / "nvp.toml"))
            self.assertNotEqual(failed.returncode, 0)
            self.assertEqual((app / "nvp.toml").read_bytes(), original)
            added = run_nvp("add", "dep", "--path", "../dep",
                            "--manifest", str(app / "nvp.toml"))
            self.assertEqual(added.returncode, 0, added.stderr)
            fetched = run_nvp("fetch", "--manifest", str(app / "nvp.toml"))
            self.assertEqual(fetched.returncode, 0, fetched.stderr)
            self.assertIn('"compiled": false', fetched.stdout)
            removed = run_nvp("remove", "dep", "--manifest", str(app / "nvp.toml"))
            self.assertEqual(removed.returncode, 0, removed.stderr)

    def test_native_interface_is_validated_and_recorded_without_execution(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            self.make_package(root, "native_pkg")
            (root / "native.novai").write_text("function work(x: int) -> int;\n", encoding="utf-8")
            (root / "native.cpp").write_text("int native_work() { return 1; }\n", encoding="utf-8")
            with (root / "nvp.toml").open("a", encoding="utf-8") as manifest:
                manifest.write('\n[native]\ninterface = "native.novai"\ncompiler = "cxx"\n'
                               'standard = "c++17"\nsources = ["native.cpp"]\n')
            good = run_nvp("resolve", "--manifest", str(root / "nvp.toml"))
            self.assertEqual(good.returncode, 0, good.stderr)
            self.assertIn('"interface_sha256"', good.stdout)
            denied = run_nvp("build", "--manifest", str(root / "nvp.toml"))
            self.assertNotEqual(denied.returncode, 0)
            self.assertIn("--allow-native", denied.stderr)
            counter = root.parent / (root.name + "-native-calls")
            compiler = root.parent / (root.name + "-fake-cxx")
            compiler.write_text(
                "#!/usr/bin/env python3\nimport pathlib,sys\n"
                "if '--version' in sys.argv: print('fake-cxx 1'); raise SystemExit(0)\n"
                "if '-M' in sys.argv:\n"
                " source=next(x for x in sys.argv if x.endswith('.cpp'))\n"
                " print('nvp: '+source); raise SystemExit(0)\n"
                f"count=pathlib.Path({str(counter)!r})\n"
                "count.write_text(str(int(count.read_text())+1) if count.exists() else '1')\n"
                "out=pathlib.Path(sys.argv[sys.argv.index('-o')+1]); out.write_bytes(b'ELF-object-fixture')\n",
                encoding="utf-8")
            compiler.chmod(0o755)
            built = run_nvp("build", "--allow-native", "--native-cxx", str(compiler),
                            "--manifest", str(root / "nvp.toml"))
            self.assertEqual(built.returncode, 4, built.stderr)
            report_path = root / ".nvp/build/x86_64-unknown-linux-gnu/nvp-build.json"
            build_report = json.loads(report_path.read_text(encoding="utf-8"))
            self.assertEqual(len(build_report["native_link_inputs"]), 1)
            self.assertEqual(len(build_report["native_link_inputs"][0]["objects"]), 1)
            self.assertEqual(build_report["linker"]["status"], "unavailable")
            self.assertEqual(counter.read_text(), "1")
            cached = run_nvp("build", "--allow-native", "--native-cxx", str(compiler),
                             "--manifest", str(root / "nvp.toml"))
            self.assertEqual(cached.returncode, 4, cached.stderr)
            cached_report = json.loads(report_path.read_text(encoding="utf-8"))
            self.assertEqual(cached_report["native_cache_hits"], ["native_pkg:native.cpp"])
            self.assertEqual(counter.read_text(), "1")
            compiler.unlink(missing_ok=True)
            counter.unlink(missing_ok=True)
            (root / "native.novai").write_text("async function work() -> int;\n", encoding="utf-8")
            bad = run_nvp("resolve", "--manifest", str(root / "nvp.toml"))
            self.assertNotEqual(bad.returncode, 0)
            self.assertIn("async declarations are forbidden", bad.stderr)

    def test_native_interface_rejects_unknown_declarations_and_bodies(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            invalid = ("garbage;", "async function work();",
                       "function work() { return 1; }",
                       "class C { public { function f() { } } }",
                       "class C { public { override function __constructor__(); } }",
                       "type Ref = &int; class C { public { value: Ref; } }",
                       "class C { public { static title: string; } }",
                       "type A = B; type B = A;")
            for number, contents in enumerate(invalid):
                self.make_package(root / str(number), "native_pkg")
                package = root / str(number)
                (package / "native.novai").write_text(contents, encoding="utf-8")
                with (package / "nvp.toml").open("a", encoding="utf-8") as manifest:
                    manifest.write('\n[native]\ninterface = "native.novai"\n')
                result = run_nvp("resolve", "--manifest", str(package / "nvp.toml"))
                self.assertNotEqual(result.returncode, 0, contents)
                self.assertIn("NVP-E-NATIVE", result.stderr)

    def test_native_interface_requires_novai_extension(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            self.make_package(root, "native_pkg")
            (root / "interface.nova").write_text("function work();\n", encoding="utf-8")
            with (root / "nvp.toml").open("a", encoding="utf-8") as manifest:
                manifest.write('\n[native]\ninterface = "interface.nova"\n')
            result = run_nvp("resolve", "--manifest", str(root / "nvp.toml"))
            self.assertNotEqual(result.returncode, 0)
            self.assertIn(".novai extension", result.stderr)

    def test_native_interface_ignores_comments_and_string_contents(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            self.make_package(root, "native_pkg")
            (root / "native.novai").write_text(
                '// async function bad() { }\n'
                'function work(value: string) -> string;\n'
                'class C <- public Base { public { value: int; override function run(x: int) -> int; '
                'function __constructor__(x: int); static count: int; static total: Count; } }\n'
                'type Count = int;\nconst Limit: int = 42;\n',
                encoding="utf-8")
            (root / "native.cpp").write_text("", encoding="utf-8")
            with (root / "nvp.toml").open("a", encoding="utf-8") as manifest:
                manifest.write('\n[native]\ninterface = "native.novai"\n'
                               'compiler = "cxx"\nstandard = "c++17"\n'
                               'sources = ["native.cpp"]\n')
            result = run_nvp("resolve", "--manifest", str(root / "nvp.toml"))
            self.assertEqual(result.returncode, 0, result.stderr)

    def test_link_requires_nvld_capabilities_and_consistent_sdk(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            project = root / "project"
            self.make_package(project, "app")
            nvld = root / "fake-nvld"
            capabilities = {
                "abi": ["nvc-nova-2.0-elf-v1"],
                "extensions": ["nvc-2.0-static-link"],
                "operations": ["link"],
                "runtime": ["nova-runtime-v1"],
                "schema": 1, "targets": ["x86_64-unknown-linux-gnu"],
                "tool": "nvld", "version": "fake-nvld 1",
            }

            def nvld_script(value):
                nvld.write_text(
                    "#!/usr/bin/env python3\nimport json\n"
                    f"print(json.dumps({value!r}))\n", encoding="utf-8")
                nvld.chmod(0o755)

            nvld_script(capabilities)
            base = ["build", "--manifest", str(project / "nvp.toml"), "--link",
                    "--entrypoint", "--nvc", "nvc", "--backend", "backend",
                    "--nvld", str(nvld), "--nvld-object-bind", "bind",
                    "--nvld-compiler-link", "link", "--sdk", str(root / "sdk.json"),
                    "--runtime-interface", str(root / "runtime.json")]
            missing = run_nvp(*[x for i, x in enumerate(base)
                                if x != "--nvld" and base[i - 1] != "--nvld"])
            self.assertNotEqual(missing.returncode, 0)
            self.assertIn("explicit NVLD tools", missing.stderr)
            for key, value in (("operations", []), ("targets", ["other"]),
                               ("abi", []), ("runtime", []), ("extensions", [])):
                with self.subTest(field=key):
                    altered = dict(capabilities)
                    altered[key] = value
                    nvld_script(altered)
                    result = run_nvp(*base)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn("does not advertise required", result.stderr)
            nvld_script(capabilities)
            (root / "runtime.json").write_text(
                json.dumps({"schema": 1, "target": "x86_64-unknown-linux-gnu",
                            "abi-family": "nova-runtime-v1",
                            "logical-type-policy": "native-c-abi-v1",
                            "archive-digest": "sha256:" + "1" * 64,
                            "provides": []}), encoding="utf-8")
            (root / "sdk.json").write_text(
                json.dumps({"schema": 1, "triple": "x86_64-unknown-linux-gnu",
                            "runtime-version": "1.0.0",
                            "target": {"profile": "x86_64-linux-gnu",
                                       "abi": "nvc-nova-2.0-elf-v1",
                                       "runtime": {"family": "nova-runtime-v1"}},
                            "libraries": [{"path": "/sdk/lib.a",
                                           "digest": "sha256:" + "2" * 64}]}),
                encoding="utf-8")
            mismatch = run_nvp(*base)
            self.assertNotEqual(mismatch.returncode, 0)
            self.assertIn("not part of the selected SDK", mismatch.stderr)
            (root / "sdk.json").write_text(
                (root / "sdk.json").read_text(encoding="utf-8").replace("2" * 64, "1" * 64),
                encoding="utf-8")
            good = run_nvp(*base)
            self.assertNotEqual(good.returncode, 0)
            self.assertNotIn("NVP-E-ABI", good.stderr)
            self.assertNotIn("NVP-E-LINKER:", good.stderr)

    def test_build_report_records_absolute_tool_paths(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            project = root / "project"
            self.make_package(project, "app")
            fake = root / "fake-nvc"
            fake.write_text(
                "#!/usr/bin/env python3\nimport pathlib,sys\n"
                "if '--version' in sys.argv: print('fake-nvc 1'); raise SystemExit(0)\n"
                "args=sys.argv\n"
                "pathlib.Path(args[args.index('--output')+1]).write_text('IR\\n')\n"
                "pathlib.Path(args[args.index('--manifest')+1]).write_text('{}\\n')\n",
                encoding="utf-8")
            fake.chmod(0o755)
            result = run_nvp("build", "--nvc", "./fake-nvc",
                             "--manifest", str(project / "nvp.toml"), cwd=root)
            self.assertEqual(result.returncode, 4, result.stderr)
            report = json.loads(
                (project / ".nvp/build/x86_64-unknown-linux-gnu/nvp-build.json")
                .read_text(encoding="utf-8"))
            self.assertTrue(Path(report["toolchain"]["nvc"]["path"]).is_absolute())
            self.assertEqual(Path(report["toolchain"]["nvc"]["path"]).resolve(), fake.resolve())

    def test_build_cache_hits_then_invalidates_on_source_change(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            project = root / "project"
            self.make_package(project, "app")
            self.make_package(root / "dep", "dep")
            with (project / "nvp.toml").open("a", encoding="utf-8") as manifest:
                manifest.write('\n[dependencies]\ndep = { path = "../dep" }\n')
            counter = root / "calls"
            nvc = root / "fake-nvc"
            nvc.write_text(
                "#!/usr/bin/env python3\nimport pathlib,sys\n"
                "if '--version' in sys.argv: print('fake-nvc 1'); raise SystemExit(0)\n"
                "args=sys.argv\n"
                "out=pathlib.Path(args[args.index('--output')+1])\n"
                "man=pathlib.Path(args[args.index('--manifest')+1])\n"
                f"counter=pathlib.Path({str(counter)!r})\n"
                "counter.write_text(str(int(counter.read_text())+1) if counter.exists() else '1')\n"
                "import hashlib\n"
                "sources=[pathlib.Path(x) for x in args if x.endswith('.nova')]\n"
                "source_hash=hashlib.sha256(b''.join(p.read_bytes() for p in sources)).hexdigest()\n"
                "out.write_text('IR\\n'); man.write_text('{\\\"exports\\\":\\\"'+source_hash+'\\\"}\\n')\n",
                encoding="utf-8",
            )
            nvc.chmod(0o755)
            first = run_nvp("build", "--nvc", str(nvc), "--manifest", str(project / "nvp.toml"))
            self.assertEqual(first.returncode, 4, first.stderr)
            report_path = project / ".nvp/build/x86_64-unknown-linux-gnu/nvp-build.json"
            first_report = json.loads(report_path.read_text(encoding="utf-8"))
            self.assertEqual(first_report["cache_misses"], ["dep", "app"])
            second = run_nvp("build", "--nvc", str(nvc), "--manifest", str(project / "nvp.toml"))
            self.assertEqual(second.returncode, 4, second.stderr)
            second_report = json.loads(report_path.read_text(encoding="utf-8"))
            self.assertEqual(second_report["cache_hits"], ["dep", "app"])
            self.assertEqual(counter.read_text(), "2")
            configured = run_nvp("build", "--entrypoint", "--pass", "verify", "--nvc", str(nvc),
                                 "--manifest", str(project / "nvp.toml"))
            self.assertEqual(configured.returncode, 4, configured.stderr)
            configured_report = json.loads(report_path.read_text(encoding="utf-8"))
            self.assertEqual(configured_report["cache_misses"], ["dep", "app"])
            self.assertEqual(counter.read_text(), "4")
            cache_entries = list((project / ".nvp/cache/artifacts").glob("*/cache.json"))
            default_entry = next(path for path in cache_entries
                                 if json.loads(path.read_text(encoding="utf-8"))["inputs"]["pass_configuration"] == [])
            cached_ir = default_entry.parent / "output.ll"
            cached_ir.write_text("corrupt\n", encoding="utf-8")
            damaged = run_nvp("build", "--nvc", str(nvc), "--manifest", str(project / "nvp.toml"))
            self.assertEqual(damaged.returncode, 4, damaged.stderr)
            damaged_report = json.loads(report_path.read_text(encoding="utf-8"))
            self.assertEqual(len(damaged_report["cache_misses"]), 1)
            self.assertEqual(counter.read_text(), "5")
            (root / "dep/src/main.nova").write_text("function main() -> int { return 1; }\n", encoding="utf-8")
            third = run_nvp("build", "--nvc", str(nvc), "--manifest", str(project / "nvp.toml"))
            self.assertEqual(third.returncode, 4, third.stderr)
            third_report = json.loads(report_path.read_text(encoding="utf-8"))
            self.assertEqual(third_report["cache_misses"], ["dep", "app"])
            self.assertEqual(counter.read_text(), "7")


if __name__ == "__main__":
    unittest.main()
