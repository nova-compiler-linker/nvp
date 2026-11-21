"""Exercise NVP against the real NVC CLI and explicit NVLD test doubles."""
import hashlib
import json
import os
import pathlib
import subprocess
import sys
import tempfile

from link_fixtures import write_fake_nvld, write_link_inputs

if os.name != "posix":
    print("NVP/NVC subprocess integration requires POSIX")
    raise SystemExit(0)

repo = pathlib.Path(__file__).resolve().parents[2]
nvc = pathlib.Path(sys.argv[1]).resolve()
nvp = repo / "tools" / "nvp.py"
version = subprocess.run([str(nvc), "--version"], text=True, capture_output=True, check=True)
assert version.stdout.strip() == "nvc 0.1.0", version.stdout

with tempfile.TemporaryDirectory(prefix="nvp nvc link ") as temporary:
    root = pathlib.Path(temporary)
    app = root / "app"
    core = root / "core"
    source = app / "src" / "main.nova"
    source.parent.mkdir(parents=True)
    source.write_text("function main() -> int { return 0; }\n", encoding="utf-8")
    dep_source = core / "src" / "core.nova"
    dep_source.parent.mkdir(parents=True)
    dep_source.write_text("function answer() -> int { return 42; }\n", encoding="utf-8")
    (core / "nvp.toml").write_text(
        '[package]\nname = "core"\nversion = "1.0.0"\nedition = "nova-2"\n',
        encoding="utf-8")
    tool = app / "packages" / "tool"
    tool_source = tool / "src" / "main.nova"
    tool_source.parent.mkdir(parents=True)
    tool_source.write_text("function main() -> int { return 1; }\n", encoding="utf-8")
    (tool / "nvp.toml").write_text(
        '[package]\nname = "tool"\nversion = "1.0.0"\nedition = "nova-2"\n'
        '[dependencies]\ncore = { path = "../../../core" }\n', encoding="utf-8")
    manifest = app / "nvp.toml"
    manifest.write_text(
        '[package]\nname = "app"\nversion = "1.0.0"\nedition = "nova-2"\n'
        '[package.targets]\nmain = "src/main.nova"\n'
        '[workspace]\nmembers = ["packages/tool"]\ndefault_members = []\n'
        '[build]\ntarget = "x86_64-unknown-linux-gnu"\nabi = "nova-runtime-v1"\n',
        encoding="utf-8")

    def tool(name: str, body: str) -> pathlib.Path:
        path = root / name
        path.write_text("#!" + sys.executable + "\nimport hashlib,pathlib,sys,json\na=sys.argv[1:]\n" + body,
                        encoding="utf-8")
        path.chmod(0o700)
        return path

    backend = tool("backend", "key='--output' if '--output' in a else '-o'\n"
                   "pathlib.Path(a[a.index(key)+1]).write_bytes(b'OBJECT')\n")
    binder = tool("binder", "assert a[:2]==['--declarations','--runtime-interface']\n"
                  "decl=json.loads(pathlib.Path(a[4]).read_text())\n"
                  "assert decl['schema']==1 and decl['package']['name'] in ('app','core','tool')\n"
                  "out=pathlib.Path(a[5]); out.write_bytes(pathlib.Path(a[3]).read_bytes())\n"
                  "data=out.read_bytes()\n"
                  "print(json.dumps({'schema':1,'status':'ok','path':str(out),"
                  "'digest':'sha256:'+hashlib.sha256(data).hexdigest(),'size':len(data),"
                  "'already-bound':False,'warning':''}))\n")
    linker = tool("linker", "assert '--root-package' in a and '--application' in a and '--package' in a\n"
                  "out=pathlib.Path(a[a.index('--output')+1]); out.write_bytes(b'LINKED TEST IMAGE')\n"
                  "data=out.read_bytes()\n"
                  "print(json.dumps({'schema':1,'status':'ok','diagnostics':[],'request-id':'test',"
                  "'outputs':[{'path':str(out),'kind':'executable','size':len(data),"
                  "'digest':'sha256:'+hashlib.sha256(data).hexdigest()}]}))\n")
    nvld = write_fake_nvld(root / "nvld")
    sdk, runtime = write_link_inputs(root)
    output = app / "tool-executable"
    command = [sys.executable, str(nvp), "build", "--manifest", str(manifest),
               "--link", "--workspace-member", "tool", "--entrypoint",
               "--nvc", str(nvc), "--backend", str(backend),
               "--nvld", str(nvld),
               "--nvld-object-bind", str(binder), "--nvld-compiler-link", str(linker),
               "--sdk", str(sdk), "--runtime-interface", str(runtime),
               "--output", str(output)]
    result = subprocess.run(command, text=True, capture_output=True, check=False)
    assert result.returncode == 0, (result.stdout, result.stderr)
    assert output.read_bytes() == b"LINKED TEST IMAGE"
    report_path = app / ".nvp" / "build" / "x86_64-unknown-linux-gnu" / "nvp-build.json"
    report = json.loads(report_path.read_text(encoding="utf-8"))
    assert report["linker"]["status"] == "succeeded"
    assert report["linker"]["root_package"] == "tool"
    assert report["toolchain"]["nvc"]["version"] == "nvc 0.1.0"
    assert report["linker"]["sha256"] == hashlib.sha256(output.read_bytes()).hexdigest()
    assert len(report["linker"]["package_objects"]) == 1
    assert report["linker"]["toolchain"]["nvld"]["version"] == "test-double 1"
    assert (report["linker"]["link_inputs"]["sdk"]["sha256"]
            == hashlib.sha256(sdk.read_bytes()).hexdigest())
