"""Exercise NVP, the real NVC/backend, and an explicitly fake NVLD boundary."""
import hashlib
import json
import pathlib
import subprocess
import sys
import tempfile

from link_fixtures import write_fake_nvld, write_link_inputs


repo = pathlib.Path(__file__).resolve().parents[2]
nvp = repo / "tools" / "nvp.py"
nvc = pathlib.Path(sys.argv[1]).resolve()
backend = pathlib.Path(sys.argv[2]).resolve()


def tool(path, body):
    path.write_text(
        f"#!{sys.executable}\nimport hashlib,json,pathlib,sys\na=sys.argv[1:]\n{body}",
        encoding="utf-8")
    path.chmod(0o755)


with tempfile.TemporaryDirectory(prefix="nvp real backend handoff ") as temporary:
    root = pathlib.Path(temporary)
    (root / "src").mkdir()
    (root / "nvp.toml").write_text(
        '[package]\nname = "smoke"\nversion = "0.1.0"\nedition = "nova-2"\n'
        '[package.targets]\nmain = "src/main.nova"\n', encoding="utf-8")
    (root / "src/main.nova").write_text(
        "function main() -> int { return 0; }\n", encoding="utf-8")

    bind_log = root / "bind.json"
    binder = root / "nvld-object-bind-test-double"
    tool(binder,
         "if a==['--version']: print('nvld-object-bind test-double 1'); raise SystemExit(0)\n"
         "assert a[0]=='--declarations' and a[1]=='--runtime-interface'\n"
         "obj=pathlib.Path(a[3]); decl=json.loads(pathlib.Path(a[4]).read_text())\n"
         "assert obj.read_bytes().startswith(b'\\x7fELF')\n"
         f"pathlib.Path({str(bind_log)!r}).write_text(json.dumps({{'package': decl['package']['name']}}))\n"
         "out=pathlib.Path(a[5]); out.write_bytes(obj.read_bytes()); data=out.read_bytes()\n"
         "print(json.dumps({'schema':1,'status':'ok','path':str(out),"
         "'digest':'sha256:'+hashlib.sha256(data).hexdigest(),'size':len(data),"
         "'already-bound':False,'warning':''}))\n")
    linker = root / "nvld-compiler-link-test-double"
    tool(linker,
         "if a==['--version']: print('nvld-compiler-link test-double 1'); raise SystemExit(0)\n"
         "out=pathlib.Path(a[a.index('--output')+1]); out.write_bytes(b'NVLD TEST DOUBLE IMAGE')\n"
         "data=out.read_bytes()\n"
         "print(json.dumps({'schema':1,'status':'ok','diagnostics':[],'request-id':'test',"
         "'outputs':[{'path':str(out),'kind':'executable','size':len(data),"
         "'digest':'sha256:'+hashlib.sha256(data).hexdigest()}]}))\n")
    sdk, runtime = write_link_inputs(root)
    nvld = write_fake_nvld(root / "nvld")
    output = root / "smoke-image"
    result = subprocess.run(
        [sys.executable, str(nvp), "build", "--manifest", str(root / "nvp.toml"),
         "--link", "--entrypoint", "--nvc", str(nvc), "--backend", str(backend),
         "--nvld", str(nvld),
         "--nvld-object-bind", str(binder), "--nvld-compiler-link", str(linker),
         "--sdk", str(sdk), "--runtime-interface", str(runtime), "--output", str(output)],
        text=True, capture_output=True, check=False)
    assert result.returncode == 0, (result.stdout, result.stderr)
    assert json.loads(bind_log.read_text(encoding="utf-8")) == {"package": "smoke"}
    assert output.read_bytes() == b"NVLD TEST DOUBLE IMAGE"
    report = json.loads((root / ".nvp/build/x86_64-unknown-linux-gnu/nvp-build.json")
                        .read_text(encoding="utf-8"))
    assert report["linker"]["status"] == "succeeded"
    assert report["toolchain"]["nvc"]["version"].startswith("nvc ")
    assert report["linker"]["toolchain"]["backend"]["version"].startswith(
        "nova-llvm-backend ")
    assert report["linker"]["toolchain"]["nvld_compiler_link"]["version"].endswith(
        "test-double 1")
print("NVP/NVC/LLVM backend object handoff passed; final NVLD image was a test double")
