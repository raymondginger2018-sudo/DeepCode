"""Tests for core.retools — integration of F:\\STUDY\\retools into DEEPCODE."""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.extension_api import CapabilityBridge, Edition, Entitlements, ExtensionHost
from core.retools import binaries, catalog, launch, managed
from core.retools.bridge import install_into_host, register_bridge
from core.retools.runner import RetoolError, cap_text, parse_json_output, run_process

UPX_EXE = r"F:\STUDY\retools\03_pe_binary\upx\upx.exe"
DEPS_EXE = r"F:\STUDY\retools\03_pe_binary\dependencies\Dependencies.exe"
DE4DOT_TEST = r"F:\STUDY\retools\04_dotnet\de4dot\Test.Rename.exe"
VINEFLOWER_JAR = r"F:\STUDY\retools\05_java_android\vineflower\vineflower-1.12.0.jar"

pytestmark = pytest.mark.skipif(
    not Path(UPX_EXE).is_file(), reason="retools toolchain not installed at F:\\STUDY\\retools"
)


# ---------------------------------------------------------------------------
# catalog / health
# ---------------------------------------------------------------------------


def test_catalog_health_all_tools_present():
    report = catalog.health()
    assert report["root_exists"] is True
    assert report["tools_total"] >= 27
    assert report["tools_ok"] == report["tools_total"], report["tools"]
    assert report["java"], "java.exe should be detected for jadx/apktool/CFR"
    ids = {t["id"] for t in report["tools"]}
    for expected in (
        "radare2", "rizin", "cutter", "retdec", "x64dbg", "systeminformer",
        "sysinternals", "die", "pe-bear", "dependencies", "pe-sieve",
        "hollows_hunter", "upx", "imhex", "floss", "capa", "innoextract",
        "dnspy", "ilspy", "de4dot", "jadx", "apktool", "dex2jar",
        "vineflower", "cfr", "jd-gui", "python_venv",
    ):
        assert expected in ids
    data = catalog.catalog(category="04_dotnet")
    assert data["count"] == 3
    assert all(t["category"] == "04_dotnet" for t in data["tools"])
    with pytest.raises(KeyError):
        catalog.get_tool("nope")


# ---------------------------------------------------------------------------
# runner
# ---------------------------------------------------------------------------


def test_runner_timeout_truncation_and_errors():
    res = run_process([sys.executable, "-c", "import time; time.sleep(5)"], timeout=0.5)
    assert res["ok"] is False and res["timeout"] is True
    assert res["error_code"] == "timeout"

    big = run_process(
        [sys.executable, "-c", "print('x' * 5000)"], max_output=800
    )
    assert big["ok"] is True and big["truncated"] is True
    assert len(big["stdout"]) < 1000 and "truncated" in big["stdout"]

    missing = run_process(["C:/definitely/not/here.exe"])
    assert missing["ok"] is False and missing["error_code"] == "command_not_found"
    with pytest.raises(RetoolError) as exc:
        binaries.die_scan(r"C:\no\such\file.exe")
    assert exc.value.code == "file_not_found"
    assert cap_text("abc", 10) == ("abc", False)
    assert parse_json_output('warning\n{"a": 1}')["a"] == 1


# ---------------------------------------------------------------------------
# native binaries
# ---------------------------------------------------------------------------


def test_re_disasm_radare2_and_rizin():
    info = binaries.disasm(UPX_EXE, action="info")
    assert info["ok"] and info["data"]["class"] == "PE32+"
    sections = binaries.disasm(UPX_EXE, action="sections")
    assert sections["ok"] and len(sections["data"]) >= 2
    imports = binaries.disasm(UPX_EXE, action="imports")
    assert imports["ok"] and any(i.get("name") == "LoadLibraryA" for i in imports["data"])
    strings = binaries.disasm(UPX_EXE, action="strings")
    assert strings["ok"] and len(strings["data"]) > 5

    dis = binaries.disasm(UPX_EXE, action="disasm", instructions=5)
    assert dis["ok"] and "entry0" in dis["text"]
    pseudo = binaries.disasm(UPX_EXE, action="decompile", timeout=60)
    assert pseudo["ok"] and "entry0" in pseudo["text"]

    riz = binaries.disasm(UPX_EXE, backend="rizin", action="info")
    assert riz["ok"] and riz["data"]["bintype"] == "pe"
    with pytest.raises(RetoolError) as exc:
        binaries.disasm(UPX_EXE, backend="rizin", action="decompile")
    assert exc.value.code == "unsupported"
    with pytest.raises(RetoolError):
        binaries.disasm(UPX_EXE, backend="ghidra", action="info")
    with pytest.raises(RetoolError):
        binaries.disasm(UPX_EXE, action="magic")

    # r2 command-script injection must be rejected before spawning r2
    for bad_loc in ("entry0; !calc", "0x1000; pd 1", "`id`", "a b", "-x", "0x10\n!id"):
        with pytest.raises(RetoolError) as exc:
            binaries.disasm(UPX_EXE, action="disasm", address=bad_loc)
        assert exc.value.code == "bad_address"
    for bad_extra in (["-c", "!calc"], ["-qc", "!calc"], ["-i", "x.txt"], ["-w"]):
        with pytest.raises(RetoolError) as exc:
            binaries.disasm(UPX_EXE, action="disasm", extra_args=bad_extra)
        assert exc.value.code == "bad_argument"
    assert binaries._clean_r2_extra(["-e", "scr.color=0", "-n"]) == ["-e", "scr.color=0", "-n"]


def test_die_capa_floss_dependencies_and_imhex():
    die = binaries.die_scan(UPX_EXE, entropy=True, info=True)
    assert die["ok"] and "UPX" in die["text"]

    deps = binaries.dependencies(UPX_EXE, action="imports")
    assert deps["ok"] and any(m["Name"] == "KERNEL32.DLL" for m in deps["data"]["Imports"])

    capa = binaries.capa_scan(UPX_EXE, timeout=120)
    assert capa["ok"] and isinstance(capa["data"].get("rules"), (dict, list))

    floss = binaries.floss_scan(DEPS_EXE, timeout=90)
    assert floss["ok"] and isinstance(floss["data"].get("strings"), dict)

    h = binaries.imhex("hash", UPX_EXE)
    assert h["ok"] and "sha256" in h["text"]
    magic = binaries.imhex("magic", UPX_EXE)
    assert magic["ok"] and "PORTABLE EXECUTABLE" in magic["text"].upper()
    hd = binaries.imhex("hexdump", UPX_EXE)
    assert hd["ok"] and "4D 5A" in hd["text"]
    calc = binaries.imhex("calc", value="1+2*3")
    assert calc["ok"] and "7" in calc["text"]
    with pytest.raises(RetoolError):
        binaries.imhex("nope")


def test_upx_list_test_and_decompress(tmp_path):
    ver = binaries.upx_op("version")
    assert ver["ok"] and "UPX" in ver["text"].upper()
    listed = binaries.upx_op("list", UPX_EXE)
    assert listed["ok"] and "upx.exe" in listed["text"]
    tested = binaries.upx_op("test", UPX_EXE)
    assert tested["ok"]
    out = tmp_path / "upx_unpacked.exe"
    unpacked = binaries.upx_op("decompress", UPX_EXE, output=str(out))
    assert unpacked["ok"] and out.is_file()
    assert out.read_bytes()[:2] == b"MZ"
    # refusing to overwrite existing output is enforced
    with pytest.raises(RetoolError) as exc:
        binaries.upx_op("decompress", UPX_EXE, output=str(out))
    assert exc.value.code == "output_exists"


def test_sysinternals_strings_and_handle():
    import os

    strings = binaries.sysinternals("strings", target=UPX_EXE, min_length=12)
    assert strings["ok"] and "DOS mode" in strings["text"]
    handle = binaries.sysinternals("handle", pid=os.getpid(), timeout=30)
    assert handle["ok"]
    with pytest.raises(RetoolError):
        binaries.sysinternals("strings", target=UPX_EXE, min_length=2)
    with pytest.raises(RetoolError):
        binaries.sysinternals("handle")
    with pytest.raises(RetoolError):
        binaries.process_scan("pe-sieve")  # pid required
    with pytest.raises(RetoolError):
        binaries.process_scan("unknown")


def test_retdec_fileinfo_and_validation():
    info = binaries.retdec(UPX_EXE, action="fileinfo", timeout=60)
    assert info["ok"] and "fileFormat" in info["data"]
    with pytest.raises(RetoolError) as exc:
        binaries.retdec(UPX_EXE, action="bogus")
    assert exc.value.code == "bad_action"


# ---------------------------------------------------------------------------
# .NET / Java / Android / Python
# ---------------------------------------------------------------------------


def test_dotnet_detect_and_dnspy_decompile(tmp_path):
    detected = managed.dotnet("de4dot_detect", DE4DOT_TEST, timeout=60)
    assert detected["ok"] and "de4dot" in detected["text"]

    out_dir = tmp_path / "dnspy_proj"
    decomp = managed.dotnet("decompile", DE4DOT_TEST, output_dir=str(out_dir), timeout=120)
    assert decomp["ok"] and decomp["file_count"] > 0
    assert (out_dir / "solution.sln").is_file()


def test_java_decompilers_and_apktool(tmp_path):
    with zipfile.ZipFile(VINEFLOWER_JAR) as zf:
        cls_name = next(n for n in zf.namelist() if n.endswith(".class") and "$" not in n)
        zf.extract(cls_name, tmp_path)
    cls = tmp_path / cls_name
    cfr = managed.java_decompile("cfr", str(cls), timeout=90)
    assert cfr["ok"] and "Decompiled with CFR" in cfr["text"]
    cfr_dir = managed.java_decompile("cfr", str(cls), output_dir=str(tmp_path / "cfr_out"), timeout=90)
    assert cfr_dir["ok"] and cfr_dir["file_count"] >= 1
    vf = managed.java_decompile("vineflower", str(cls), output_dir=str(tmp_path / "vf_out"), timeout=90)
    assert vf["ok"] and vf["file_count"] >= 1
    ver = managed.android("apktool_version", timeout=60)
    assert ver["ok"] and "3.0.3" in ver["text"]
    with pytest.raises(RetoolError):
        managed.java_decompile("bogus", str(cls))


def test_python_venv_and_capstone():
    probe = managed.python_run(
        code="import angr, z3, pwn, capstone, unicorn, keystone, pefile, lief, miasm, yara, oletools; print('libs-ok')",
        timeout=120,
    )
    assert probe["ok"] and "libs-ok" in probe["stdout"]
    args = managed.python_run(
        code="import sys; print('|'.join(sys.argv[1:]))", args=["a", "b"], timeout=60
    )
    assert args["ok"] and "a|b" in args["stdout"]
    with pytest.raises(RetoolError):
        managed.python_run(code="print(1)", script="x.py")

    dis = managed.capstone_disasm(
        "554889e54883ec20488d45f8c745fc01000000b801000000c9c3", arch="x64", address=0x400000
    )
    assert dis["ok"] and dis["count"] == 8
    first = dis["data"][0]
    assert first["address"] == "0x400000" and first["mnemonic"] == "push"
    arm = managed.capstone_disasm("00bf", arch="arm", mode="thumb", address=0x1000)
    assert arm["ok"] and arm["count"] >= 1
    with pytest.raises(RetoolError):
        managed.capstone_disasm("zz")


# ---------------------------------------------------------------------------
# extension-api bridge + GUI launch validation
# ---------------------------------------------------------------------------


def test_extension_bridge_and_gui_launch_guard():
    host = ExtensionHost(entitlements=Entitlements.for_edition(Edition.PROFESSIONAL))
    handles = install_into_host(host)
    assert len(handles) >= 15
    diag = host.bridge.diagnostics()
    assert "re.capstone" in diag["namespaces"] and "re.disasm" in diag["namespaces"]

    listed = host.bridge.call("re.catalog", "list", {})
    assert listed["ok"] and listed["count"] >= 27
    dis = host.bridge.call("re.capstone", "run", {
        "hex_bytes": "c3", "arch": "x64", "address": "0x1000",
    })
    assert dis["ok"] and dis["data"][0]["mnemonic"] == "ret"
    bad = host.bridge.call("re.die", "run", {})  # missing target
    assert bad["ok"] is False and bad["error_code"] == "missing_argument"

    for handle in handles:
        handle.deregister()
    assert host.bridge.diagnostics()["methods"] == {}

    bridge = CapabilityBridge()
    register_bridge(bridge)
    assert "re.launch" in bridge.namespaces()

    with pytest.raises(RetoolError) as exc:
        launch.launch("not-a-gui-tool")
    assert exc.value.code == "unknown_gui_tool"
    assert {"cutter", "x64dbg", "pe-bear", "dnspy", "jd-gui"} <= set(launch.LAUNCHABLE)


# ---------------------------------------------------------------------------
# MCP stdio handshake + real tool call
# ---------------------------------------------------------------------------


def _mcp_call(proc, req_id, method, params=None):
    payload = {"jsonrpc": "2.0", "id": req_id, "method": method}
    if params is not None:
        payload["params"] = params
    proc.stdin.write((json.dumps(payload) + "\n").encode("utf-8"))
    proc.stdin.flush()
    line = proc.stdout.readline()
    return json.loads(line.decode("utf-8"))


def test_mcp_server_handshake_and_call():
    if importlib.util.find_spec("mcp") is None:
        pytest.skip("mcp package not available in this interpreter")
    server = ROOT / "deepcode_security" / "mcp_servers" / "retools_mcp_server.py"
    proc = subprocess.Popen(
        [sys.executable, str(server)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        cwd=str(ROOT),
    )
    try:
        init = _mcp_call(proc, 1, "initialize", {
            "protocolVersion": "2024-11-05", "capabilities": {},
            "clientInfo": {"name": "pytest", "version": "1"},
        })
        assert init["result"]["serverInfo"]["name"] == "retools"
        assert "tools" in init["result"]["capabilities"]
        proc.stdin.write(b'{"jsonrpc":"2.0","method":"notifications/initialized"}\n')
        proc.stdin.flush()

        tools = _mcp_call(proc, 2, "tools/list")
        names = {t["name"] for t in tools["result"]["tools"]}
        assert {"retools_health", "re_disasm", "re_capstone", "re_python"} <= names
        assert len(names) == 18

        called = _mcp_call(proc, 3, "tools/call", {
            "name": "re_capstone",
            "arguments": {"hex_bytes": "554889e5c3", "arch": "x64"},
        })
        text = called["result"]["content"][0]["text"]
        payload = json.loads(text)
        assert payload["ok"] is True and payload["count"] == 3
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
