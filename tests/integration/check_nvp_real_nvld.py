"""Exercise NVP against a real NVLD installation, SDK and Runtime interface.

This check compiles Nova sources, binds dependency objects, links a static ELF
with the real NVLD and executes the result on a Linux x86-64 host. It never
stands in for NVLD with a test double.
"""
import hashlib
import json
import os
import pathlib
import subprocess
import sys
import tempfile

repo = pathlib.Path(__file__).resolve().parents[2]
nvp = repo / "tools" / "nvp.py"
nvc, backend, nvld_dir, sdk, runtime_interface = (
    pathlib.Path(value).resolve() for value in sys.argv[1:6])
target = "x86_64-unknown-linux-gnu"

if os.name != "posix" or not sys.platform.startswith("linux"):
    print("real NVLD link check requires a Linux POSIX host")
    raise SystemExit(0)

for name, path in (("nvc", nvc), ("backend", backend), ("SDK", sdk),
                   ("Runtime interface", runtime_interface)):
    if not path.is_file():
        print(f"missing {name}: {path}")
        raise SystemExit(2)
for tool in ("nvld", "nvld-object-bind", "nvld-compiler-link"):
    if not (nvld_dir / tool).is_file():
        print(f"missing NVLD tool: {nvld_dir / tool}")
        raise SystemExit(2)


def require(condition, message):
    if not condition:
        raise AssertionError(message)


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def package(root, name, version="0.1.0", source=None, dependencies=(), workspace=None):
    lines = ["[package]", f'name = "{name}"', f'version = "{version}"',
             'edition = "nova-2"']
    if source is not None:
        lines += ["", "[package.targets]", 'main = "src/main.nova"']
    if dependencies:
        lines += ["", "[dependencies]"]
        lines += [f'{dep} = {{ path = "{path}" }}' for dep, path in dependencies]
    if workspace is not None:
        lines += ["", "[workspace]", f'members = {json.dumps(workspace["members"])}',
                  f'default_members = {json.dumps(workspace["default_members"])}']
    lines += ["", "[build]", f'target = "{target}"', 'abi = "nova-runtime-v1"', ""]
    write(root / "nvp.toml", "\n".join(lines))
    if source is not None:
        write(root / "src/main.nova", source)


def command(action, manifest, output, extra=()):
    return [sys.executable, str(nvp), action, "--manifest", str(manifest),
            *extra, "--nvc", str(nvc), "--backend", str(backend),
            "--nvld", str(nvld_dir / "nvld"),
            "--nvld-object-bind", str(nvld_dir / "nvld-object-bind"),
            "--nvld-compiler-link", str(nvld_dir / "nvld-compiler-link"),
            "--sdk", str(sdk), "--runtime-interface", str(runtime_interface),
            "--output", str(output)]


def run(arguments, expected=0):
    result = subprocess.run(arguments, text=True, capture_output=True, check=False,
                            timeout=180)
    require(result.returncode == expected,
            f"command failed ({result.returncode}): {' '.join(map(str, arguments))}\n"
            f"stdout:\n{result.stdout[-4000:]}\nstderr:\n{result.stderr[-4000:]}")
    return result


def report(project):
    path = project / ".nvp/build" / target / "nvp-build.json"
    return json.loads(path.read_text(encoding="utf-8"))


def check_success(project, output, expected_digest=None):
    data = report(project)
    linker = data["linker"]
    require(linker["status"] == "succeeded", f"link did not succeed: {linker}")
    require(linker["output"] == str(output), "report names a different output")
    require(linker["sha256"] == digest(output), "report digest differs from output")
    require(linker["size"] == output.stat().st_size, "report size differs from output")
    response = linker["response"]
    require(response["status"] == "ok", "NVLD response is not ok")
    require(response["output"]["path"] == str(output), "response output path differs")
    require(response["output"]["digest"] == "sha256:" + digest(output),
            "response digest differs from output")
    nvld_identity = linker["toolchain"]["nvld"]
    require(nvld_identity["version"], "NVLD version was not recorded")
    require(nvld_identity["protocol"]["abi"] == "nvc-nova-2.0-elf-v1",
            "NVLD protocol ABI was not recorded")
    require(linker["link_inputs"]["sdk"]["sha256"] == digest(sdk),
            "SDK digest was not recorded")
    require(linker["link_inputs"]["runtime_interface"]["sha256"]
            == digest(runtime_interface), "Runtime interface digest was not recorded")
    if expected_digest is not None:
        require(digest(output) == expected_digest, "repeated link is not deterministic")
    return data


with tempfile.TemporaryDirectory(prefix="nvp real nvld ") as temporary:
    work = pathlib.Path(temporary)

    minimal = work / "minimal"
    package(minimal, "minimal", source="function main() -> int { return 7; }\n")
    minimal_output = minimal / "minimal"
    run(command("build", minimal / "nvp.toml", minimal_output, ("--link", "--entrypoint")))
    executable = subprocess.run([str(minimal_output)], text=True, capture_output=True,
                                check=False)
    require(executable.returncode == 7,
            f"minimal program returned {executable.returncode}: {executable.stderr}")
    first_digest = digest(minimal_output)
    check_success(minimal, minimal_output, expected_digest=first_digest)

    repeated_output = minimal / "minimal-again"
    run(command("build", minimal / "nvp.toml", repeated_output, ("--link", "--entrypoint")))
    check_success(minimal, repeated_output, expected_digest=first_digest)

    hello = work / "hello"
    package(hello, "hello", source=(
        'function main() -> int {\n'
        '    println("hello {}", 3);\n'
        '    return 3;\n'
        '}\n'))
    hello_output = hello / "hello"
    run(command("build", hello / "nvp.toml", hello_output, ("--link", "--entrypoint")))
    check_success(hello, hello_output)
    executed = subprocess.run([str(hello_output)], text=True, capture_output=True,
                              check=False)
    require(executed.returncode == 3, f"hello returned {executed.returncode}")
    require("hello 3" in executed.stdout, f"Runtime output differs: {executed.stdout!r}")

    ran = run(command("run", hello / "nvp.toml", hello_output, ("--entrypoint",)),
              expected=3)
    require(ran.returncode == 3, f"nvp run returned {ran.returncode}")
    require("hello 3" in ran.stdout, "nvp run did not forward program output")

    library = work / "library"
    package(library, "core", "1.0.0")
    write(library / "src/core.nova", "function answer() -> int { return 42; }\n")
    linked = work / "linked"
    package(linked, "linked", source="function main() -> int { return 7; }\n",
            dependencies=(("core", "../library"),))
    linked_output = linked / "linked"
    run(command("build", linked / "nvp.toml", linked_output, ("--link", "--entrypoint")))
    data = check_success(linked, linked_output)
    dependency = [item for item in data["link_inputs"] if item["package"] == "core"]
    require(len(dependency) == 1, "dependency object is missing from link inputs")
    require(dependency[0]["role"] == "package", "dependency role is not package")
    require(pathlib.Path(dependency[0]["object"]["path"]).is_file(),
            "bound dependency object is missing")
    require(data["linker"]["package_objects"][0]["sha256"]
            == dependency[0]["object"]["sha256"], "package object digest differs")

    workspace = work / "workspace"
    package(workspace, "workspace_root", workspace={"members": ["packages/tool", "packages/lib"],
                                                   "default_members": []},
            source="function main() -> int { return 1; }\n")
    tool = workspace / "packages/tool"
    package(tool, "tool", "1.0.0", source="function main() -> int { return 9; }\n",
            dependencies=(("lib", "../lib"),))
    lib = workspace / "packages/lib"
    package(lib, "lib", "1.0.0")
    write(lib / "src/lib.nova", "function value() -> int { return 5; }\n")
    workspace_output = workspace / "tool-executable"
    mapping, trace = workspace / "link-map.json", workspace / "link-trace.json"
    run(command("build", workspace / "nvp.toml", workspace_output, (
        "--link", "--entrypoint", "--workspace-member", "tool",
        "--build-directory", str(workspace / ".nvp/stable"),
        "--link-cache-directory", str(workspace / ".nvp/link-cache"),
        "--link-map", str(mapping), "--link-trace", str(trace))))
    data = check_success(workspace, workspace_output)
    require([item["package"] for item in data["link_inputs"]] == ["lib"],
            "workspace member dependencies are not recorded")
    require(mapping.is_file() and trace.is_file(), "link map or trace was not written")
    require(json.loads(mapping.read_text(encoding="utf-8")), "link map is empty")
    executed = subprocess.run([str(workspace_output)], text=True, capture_output=True,
                              check=False)
    require(executed.returncode == 9, f"workspace tool returned {executed.returncode}")

    failed = work / "failed"
    package(failed, "failed", source="function main() -> int { return 0; }\n")
    old_output = failed / "failed"
    old_output.write_bytes(b"OLD-PRODUCT")
    missing_entrypoint = run(command("build", failed / "nvp.toml", old_output,
                                     ("--link",)), expected=1)
    require("--entrypoint" in missing_entrypoint.stderr,
            "missing --entrypoint was not diagnosed")
    require(old_output.read_bytes() == b"OLD-PRODUCT",
            "failed link changed the previous output")
    data = report(failed)
    require(data["linker"]["status"] == "unavailable", "failed link is not recorded")
    require(data["linker"]["stage"] == "tools", "failed link stage is not recorded")
    require(data["linker"]["output_state"]["sha256"] == digest(old_output),
            "preserved output digest is not recorded")

    rejected = work / "rejected"
    package(rejected, "rejected", source="function main() -> int { return 0; }\n")
    rejected_output = rejected / "rejected"
    rejected_output.write_bytes(b"OLD-PRODUCT")
    bad_tool = run([sys.executable, str(nvp), "build", "--manifest",
                    str(rejected / "nvp.toml"), "--link", "--entrypoint",
                    "--nvc", str(nvc), "--backend", str(backend),
                    "--nvld", "/bin/false",
                    "--nvld-object-bind", str(nvld_dir / "nvld-object-bind"),
                    "--nvld-compiler-link", str(nvld_dir / "nvld-compiler-link"),
                    "--sdk", str(sdk), "--runtime-interface", str(runtime_interface),
                    "--output", str(rejected_output)], expected=1)
    require("NVP-E-LINKER" in bad_tool.stderr, "bad linker was not diagnosed")
    require(rejected_output.read_bytes() == b"OLD-PRODUCT",
            "rejected link changed the previous output")
    data = report(rejected)
    require(data["linker"]["status"] == "rejected", "rejected link is not recorded")
    require(data["linker"]["stage"] == "capabilities", "rejection stage is not recorded")

    print(json.dumps({
        "success": True,
        "host": sys.platform,
        "target": target,
        "tools": {name: str(nvld_dir / name)
                  for name in ("nvld", "nvld-object-bind", "nvld-compiler-link")},
        "checks": ["minimal", "determinism", "runtime", "run", "dependency",
                   "workspace", "failure", "rejection"],
    }))
