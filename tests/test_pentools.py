"""Tests for core.pentools — security-learning toolchain F:\\STUDY\\pentools."""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.extension_api import CapabilityBridge, Edition, Entitlements, ExtensionHost
from core.pentools import catalog, launch, wrappers
from core.pentools.bridge import install_into_host, register_bridge
from core.retools.runner import RetoolError, run_process

PENTO_ROOT = Path(r"F:\STUDY\pentools")
FFUF_EXE = PENTO_ROOT / "02_web_security" / "ffuf" / "ffuf.exe"
NUCLEI_EXE = PENTO_ROOT / "02_web_security" / "nuclei" / "nuclei.exe"


def _require_nuclei() -> None:
    if not NUCLEI_EXE.is_file():
        pytest.skip("nuclei binary is quarantined on this host")


pytestmark = pytest.mark.skipif(
    not FFUF_EXE.is_file(), reason="pentools not installed at F:\\STUDY\\pentools"
)


# ---------------------------------------------------------------------------
# catalog / health
# ---------------------------------------------------------------------------


def test_catalog_health_all_tools_present():
    _require_nuclei()
    report = catalog.health()
    assert report["root_exists"] is True
    assert report["tools_total"] >= 29
    assert report["tools_ok"] == report["tools_total"], report["tools"]
    assert report["optional_missing"] == []
    assert report["java"], "java.exe should be detected for ZAP"
    ids = {t["id"] for t in report["tools"]}
    for expected in (
        "nmap",
        "subfinder",
        "amass",
        "dnsx",
        "httpx",
        "gau",
        "sqlmap",
        "ffuf",
        "nuclei",
        "gobuster",
        "feroxbuster",
        "dirsearch",
        "katana",
        "zap",
        "hashcat",
        "wireshark",
        "bettercap",
        "platform_tools",
        "frida",
        "objection",
        "mitmproxy",
        "yara",
        "volatility3",
        "cyberchef",
        "python_venv",
        "metasploit",
        "seclists",
        "exploitdb",
        "payloads",
    ):
        assert expected in ids, expected
    data = catalog.catalog(category="02_web_security")
    assert data["count"] >= 8
    assert all(t["category"] == "02_web_security" for t in data["tools"])
    with pytest.raises(KeyError):
        catalog.get_tool("nope")


# ---------------------------------------------------------------------------
# input validation (no subprocess spawned)
# ---------------------------------------------------------------------------


def test_validation_guards():
    with pytest.raises(RetoolError) as exc:
        wrappers.web_ffuf("https://example.com/no-keyword")
    assert exc.value.code == "bad_argument"

    with pytest.raises(RetoolError) as exc:
        wrappers.recon_subfinder("-oProxyCommand=x")
    assert exc.value.code == "bad_argument"

    with pytest.raises(RetoolError) as exc:
        wrappers.recon_nmap("127.0.0.1; whoami")
    assert exc.value.code == "bad_argument"

    with pytest.raises(RetoolError) as exc:
        wrappers.web_sqlmap("not-a-url")
    assert exc.value.code == "bad_argument"

    with pytest.raises(RetoolError) as exc:
        wrappers.web_sqlmap("https://example.com/?id=1", level=9)
    assert exc.value.code == "bad_argument"

    with pytest.raises(RetoolError) as exc:
        wrappers.blue_volatility(
            "run", plugin="windows.pslist", image="C:/nope/mem.raw"
        )
    assert exc.value.code == "file_not_found"

    with pytest.raises(RetoolError) as exc:
        wrappers.pass_hashcat("crack", hash_file="C:/nope/h.txt", wordlist="common")
    assert exc.value.code == "file_not_found"


# ---------------------------------------------------------------------------
# CLI smoke tests (versions)
# ---------------------------------------------------------------------------


def _exec(tool_id: str, key: str) -> str:
    exe = catalog.require_entry(tool_id, key)
    return str(exe)


def test_recon_cli_versions():
    cases = [
        ("nmap", "nmap", ["--version"]),
        ("subfinder", "exe", ["-version"]),
        ("dnsx", "exe", ["-version"]),
        ("httpx", "exe", ["-version"]),
        ("gau", "exe", ["--version"]),
    ]
    for tool_id, key, args in cases:
        res = run_process([_exec(tool_id, key), *args], timeout=30)
        assert res["ok"], (tool_id, res.get("error"), res.get("stderr"))
        assert (res["stdout"] + res["stderr"]).strip()


def test_web_cli_versions():
    cases = [
        ("ffuf", "exe", ["-V"]),
        ("gobuster", "exe", ["-v"]),
        ("feroxbuster", "exe", ["--version"]),
        ("katana", "exe", ["-version"]),
    ]
    for tool_id, key, args in cases:
        res = run_process([_exec(tool_id, key), *args], timeout=30)
        assert res["ok"], (tool_id, res.get("error"), res.get("stderr"))
        assert (res["stdout"] + res["stderr"]).strip()


def test_dirsearch_portable_python():
    py = _exec("dirsearch", "python")
    script = _exec("dirsearch", "script")
    res = run_process(
        [py, script, "--version"], timeout=30, cwd=str(Path(script).parent)
    )
    assert res["ok"], res.get("error")
    assert "dirsearch" in res["stdout"].lower()


def test_wrapper_version_actions():
    _require_nuclei()
    nuc = wrappers.web_nuclei(action="version")
    assert nuc["ok"] and nuc["text"]
    hc = wrappers.pass_hashcat(action="version")
    assert hc["ok"] and hc["text"]
    ts = wrappers.net_tshark(action="version")
    assert ts["ok"] and "TShark" in ts["text"]
    yr = wrappers.blue_yara(action="version")
    assert yr["ok"] and yr["text"]
    adb = wrappers.mobile_adb("version")
    assert adb["ok"] and "Android" in adb["text"]
    fr = wrappers.mobile_frida("version")
    assert fr["ok"] and fr["text"].strip()
    bc = wrappers.net_bettercap(action="version")
    assert bc["ok"]
    mp = wrappers.net_mitmproxy(action="version")
    assert mp["ok"] and "Mitmproxy" in mp["text"]


# ---------------------------------------------------------------------------
# reference databases / wordlists
# ---------------------------------------------------------------------------


def test_references_wordlists_exploitdb_payloads():
    wl = wrappers.ref_wordlists()
    assert wl["ok"] and wl["count"] >= 8
    assert any("common.txt" in w["name"] for w in wl["wordlists"])

    edb = wrappers.ref_exploitdb(query="apache", limit=5)
    assert edb["ok"] and len(edb["hits"]) >= 1
    assert all("file" in h for h in edb["hits"])

    pat = wrappers.ref_payloads(query="sql", limit=10)
    assert pat["ok"] and pat["count"] >= 1


# ---------------------------------------------------------------------------
# pcap integration: scapy writes -> tshark + blue_scapy read
# ---------------------------------------------------------------------------


def test_pcap_tshark_and_scapy(tmp_path):
    py = _exec("python_venv", "python")
    pcap = tmp_path / "sample.pcap"
    make = (
        "import sys; from scapy.all import IP, TCP, Raw, wrpcap; "
        "p=IP(src='10.0.0.1',dst='10.0.0.2')/TCP(sport=1234,dport=80)/Raw(b'GET / HTTP/1.0\\r\\n\\r\\n'); "
        "wrpcap(sys.argv[1], [p]); print('ok')"
    )
    res = run_process([py, "-c", make, str(pcap)], timeout=60)
    assert res["ok"], res.get("error")
    assert pcap.is_file() and pcap.stat().st_size > 20

    ts = wrappers.net_tshark(
        action="read", pcap=str(pcap), fields="ip.src,ip.dst", limit=5
    )
    assert ts["ok"], ts.get("error")
    assert "10.0.0.1" in ts["text"] and "10.0.0.2" in ts["text"]

    sc = wrappers.blue_scapy(pcap=str(pcap), limit=5)
    assert sc["ok"]
    assert sc["data"]["total_packets"] == 1
    assert "10.0.0.1" in sc["data"]["packets"][0]["src"]


# ---------------------------------------------------------------------------
# extension-api bridge + GUI launch guard
# ---------------------------------------------------------------------------


def test_extension_bridge_and_launch_guard():
    host = ExtensionHost(entitlements=Entitlements.for_edition(Edition.PROFESSIONAL))
    handles = install_into_host(host)
    assert len(handles) >= 25
    diag = host.bridge.diagnostics()
    assert "pt.catalog" in diag["namespaces"] and "pt.web" in diag["namespaces"]

    listed = host.bridge.call("pt.catalog", "list", {})
    assert listed["ok"] and listed["count"] >= 29
    wl = host.bridge.call("pt.refs", "wordlists", {})
    assert wl["ok"] and wl["count"] >= 8
    bad = host.bridge.call("pt.recon", "nmap", {})  # missing required target
    assert bad["ok"] is False

    for handle in handles:
        handle.deregister()
    assert host.bridge.diagnostics()["methods"] == {}

    bridge = CapabilityBridge()
    register_bridge(bridge)
    assert "pt.launch" in bridge.namespaces()
    with pytest.raises(RetoolError) as exc:
        launch.launch("not-a-gui-tool")
    assert exc.value.code == "unknown_gui_tool"
    assert {"wireshark", "zap", "cyberchef"} <= set(launch.LAUNCHABLE)


# ---------------------------------------------------------------------------
# MCP stdio handshake + real tool calls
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
    _require_nuclei()
    server = ROOT / "deepcode_security" / "mcp_servers" / "pentools_mcp_server.py"
    proc = subprocess.Popen(
        [sys.executable, str(server)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        cwd=str(ROOT),
    )
    try:
        init = _mcp_call(
            proc,
            1,
            "initialize",
            {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "pytest", "version": "1"},
            },
        )
        assert init["result"]["serverInfo"]["name"] == "pentools"
        assert "tools" in init["result"]["capabilities"]
        proc.stdin.write(b'{"jsonrpc":"2.0","method":"notifications/initialized"}\n')
        proc.stdin.flush()

        tools = _mcp_call(proc, 2, "tools/list")
        names = {t["name"] for t in tools["result"]["tools"]}
        assert {
            "pentools_health",
            "recon_nmap",
            "web_ffuf",
            "ref_wordlists",
            "blue_yara",
        } <= names
        assert len(names) >= 30

        called = _mcp_call(
            proc,
            3,
            "tools/call",
            {
                "name": "ref_wordlists",
                "arguments": {},
            },
        )
        payload = json.loads(called["result"]["content"][0]["text"])
        assert payload["ok"] is True and payload["count"] >= 8

        called2 = _mcp_call(
            proc,
            4,
            "tools/call",
            {
                "name": "pentools_health",
                "arguments": {},
            },
        )
        health = json.loads(called2["result"]["content"][0]["text"])
        assert health["ok"] is True and health["tools_ok"] == health["tools_total"]
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
