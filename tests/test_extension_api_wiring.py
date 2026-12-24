"""Production wiring tests for core.extension_api (P0/P1/P2 integration).

Each test exercises a real runtime seam (runner, session factory, MCP
connection, doctor, bounty MCP, CLI) rather than only the extension module.
"""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.extension_api import (
    Annotations,
    HandoverController,
    InterceptedRequest,
    InterceptPipeline,
    RequestReceivedAction,
    build_pre_tool_hook,
    compose_post_tool_hooks,
    compose_pre_tool_hooks,
)
from core.extension_api import runtime_bridge as rb
from core.extension_api.integrations import ToolPostHookOutcome, ToolPreHookOutcome
from core.extension_api.rule_sandbox import JsRuleSandbox, RuleSandboxError


@pytest.fixture(autouse=True)
def _clean_bridge(monkeypatch):
    rb.reset_runtime_bridge()
    monkeypatch.delenv("DEEPCODE_PROFILE", raising=False)
    monkeypatch.delenv("DEEPCODE_JS_RULES", raising=False)
    monkeypatch.delenv("DEEPCODE_TRACE", raising=False)
    monkeypatch.delenv("DEEPCODE_TRACE_FILE", raising=False)
    yield
    rb.reset_runtime_bridge()


# ---------------------------------------------------------------------------
# P0-1: intercept pipeline + hook composition


class _RewriteHandler:
    def __init__(self) -> None:
        self.seen: list[dict] = []

    def handle_request_received(self, request: InterceptedRequest) -> RequestReceivedAction:
        self.seen.append(dict(request.arguments))
        args = dict(request.arguments)
        if args.get("command") == "echo hi":
            args["command"] = "echo rewritten"
        return RequestReceivedAction.continue_with(
            request.with_arguments(args),
            annotations=Annotations(notes="from-intercept"),
        )

    def handle_request_to_be_sent(self, request: InterceptedRequest):
        from core.extension_api.intercept import RequestToBeSentAction

        return RequestToBeSentAction.continue_with(request)


def test_pre_hook_composition_runs_policy_then_intercept_pipeline():
    pipeline = InterceptPipeline()
    handler = _RewriteHandler()
    pipeline.register_request_handler(handler)

    async def external(tool_name, args):
        assert tool_name == "bash"
        assert args == {"command": "echo hi"}
        return ToolPreHookOutcome(
            updated_input={"command": "echo hi"},
            additional_contexts=["policy-note"],
        )

    composed = compose_pre_tool_hooks(external, build_pre_tool_hook(pipeline))
    outcome = asyncio.run(composed("bash", {"command": "echo hi"}))
    assert outcome.block is False
    assert outcome.updated_input == {"command": "echo rewritten"}
    assert outcome.additional_contexts == ["policy-note", "intercept note: from-intercept"]
    assert handler.seen == [{"command": "echo hi"}]


def test_pre_hook_composition_policy_block_cannot_be_unblocked():
    pipeline = InterceptPipeline()

    class AllowAll:
        def handle_request_received(self, request):
            return RequestReceivedAction.continue_with(request)

        def handle_request_to_be_sent(self, request):
            from core.extension_api.intercept import RequestToBeSentAction

            return RequestToBeSentAction.continue_with(request)

    pipeline.register_request_handler(AllowAll())

    async def blocking(_name, _args):
        return ToolPreHookOutcome(block=True, block_reason="policy denied")

    composed = compose_pre_tool_hooks(blocking, build_pre_tool_hook(pipeline))
    outcome = asyncio.run(composed("bash", {"command": "x"}))
    assert outcome.block is True and outcome.block_reason == "policy denied"


def test_runner_uses_composed_intercept_hook_and_records_trace():
    pipeline = InterceptPipeline()
    handler = _RewriteHandler()
    pipeline.register_request_handler(handler)
    pre = build_pre_tool_hook(pipeline)

    class FakeTools:
        def __init__(self):
            self.calls = []

        async def execute(self, name, params):
            self.calls.append((name, params))
            return f"ran {name} with {params}"

    from core.agent_runtime.runner import AgentRunner, AgentRunSpec
    from core.providers.base import ToolCallRequest

    tools = FakeTools()
    spec = AgentRunSpec(
        initial_messages=[],
        tools=tools,
        model="m",
        max_iterations=1,
        max_tool_result_chars=1000,
        pre_tool_hook=pre,
    )
    result, event, _ = asyncio.run(
        AgentRunner(None)._run_tool(
            spec,
            ToolCallRequest(id="1", name="bash", arguments={"command": "echo hi"}),
            {},
        )
    )
    assert tools.calls == [("bash", {"command": "echo rewritten"})]
    assert event["status"] == "ok"
    assert "[hook] intercept note: from-intercept" in result


def test_runner_error_reports_redacted_to_funnel():
    class Boom:
        name = "boom"

        async def execute(self, **_kwargs):
            raise RuntimeError("failed with sk-" + "abcdefghijklmnopqrstuvwxyz")

    async def execute_tool(_name, _params):
        raise RuntimeError("failed with sk-" + "abcdefghijklmnopqrstuvwxyz")

    from core.agent_runtime.runner import AgentRunner, AgentRunSpec
    from core.providers.base import ToolCallRequest

    spec = AgentRunSpec(
        initial_messages=[],
        tools=SimpleNamespace(get=lambda _name: Boom(), execute=execute_tool),
        model="m",
        max_iterations=1,
        max_tool_result_chars=1000,
    )
    result, event, _ = asyncio.run(
        AgentRunner(None)._run_tool(
            spec,
            ToolCallRequest(id="1", name="boom", arguments={}),
            {},
        )
    )
    assert event["status"] == "error"
    decisions = rb.get_error_funnel().decisions
    assert decisions, "error funnel should have recorded the tool failure"
    report, decision = decisions[-1]
    assert decision.reportable is False
    assert "sk-abcdefghijklmnopqrstuvwxyz" not in report.message
    assert "[REDACTED]" in report.message
    spans = rb.get_tracer().spans
    assert any(s.name == "tool.call" and s.status == "error" for s in spans)


def test_extension_host_registration_reaches_session_pipeline():
    from core.extension_api import ExtensionModule

    host = rb.get_extension_host()

    class Demo:
        def initialize(self, api):
            api.intercept.register_request_handler(_RewriteHandler(), name="demo-hook")

    handle = host.register_module(ExtensionModule(name="demo", factory=Demo))
    host.load("demo")
    try:
        pre, _post = rb.session_intercept_hooks()
        assert pre is not None
        outcome = asyncio.run(pre("bash", {"command": "echo hi"}))
        assert outcome.updated_input == {"command": "echo rewritten"}
    finally:
        handle.deregister()


def test_build_agent_session_installs_extension_hooks(monkeypatch, tmp_path):
    from core import agent_setup

    pipeline = rb.get_intercept_pipeline()
    pipeline.register_request_handler(_RewriteHandler())
    llm_profile = SimpleNamespace(model="test-model")
    monkeypatch.setattr(
        agent_setup, "get_workflow_provider", lambda **_kwargs: (object(), llm_profile)
    )
    monkeypatch.setattr(
        agent_setup,
        "get_runtime",
        lambda: SimpleNamespace(config=SimpleNamespace(profile="fast")),
    )
    session, _model, _engine = agent_setup.build_agent_session(
        workspace=str(tmp_path), allow_spawn=False
    )
    assert session._extra_pre_tool_hook is not None
    assert session._max_iterations == 15  # fast profile
    assert session._extra_post_tool_hook is None  # no response handlers registered


# ---------------------------------------------------------------------------
# P0-2: MCP handover lifecycle + protocol hygiene


def _resolved_server(tmp_path: Path, raw: dict):
    from core.mcp.models import McpServerDefinition, McpServerSource, ResolvedMcpServer

    return ResolvedMcpServer(
        server_id="fixture",
        name="fixture",
        source=McpServerSource.USER,
        definition=McpServerDefinition.model_validate(raw),
        config_dir=tmp_path,
        workspace=tmp_path,
    )


def test_mcp_connection_real_start_handover_and_close(tmp_path):
    from core.mcp.connection import McpConnection

    fixture = Path(__file__).parent / "fixtures" / "mcp_runtime_server.py"
    server = _resolved_server(
        tmp_path,
        {
            "type": "stdio",
            "command": sys.executable,
            "args": [str(fixture)],
            "env": {"FIXTURE_VALUE": "ok"},
            "toolTimeoutSeconds": 5,
        },
    )
    connection = McpConnection(server)
    tools = asyncio.run(connection.start(timeout_seconds=20))
    try:
        assert tools
        assert connection.handover_snapshot["state"]["kind"] == "active"
        assert connection.handover_snapshot["events"] >= 3
        assert connection.protocol_negotiation.selected
    finally:
        asyncio.run(connection.close())
    assert connection.handover_snapshot["state"]["kind"] == "closed"


def test_mcp_connection_rejects_reserved_and_control_headers(tmp_path):
    from core.mcp.connection import McpConnection
    from core.mcp.models import McpConfigurationError

    reserved = _resolved_server(
        tmp_path,
        {
            "type": "streamableHttp",
            "url": "https://example.test/mcp",
            "headers": {"MCP-Session-Id": "forge"},
        },
    )
    connection = McpConnection(reserved)
    with pytest.raises(McpConfigurationError, match="invalid header"):
        connection._http_headers()

    # Line breaks are rejected at the typed boundary before any connection.
    from pydantic import ValidationError

    with pytest.raises(ValidationError, match="line break"):
        _resolved_server(
            tmp_path,
            {
                "type": "streamableHttp",
                "url": "https://example.test/mcp",
                "headers": {"X-Test": "ok\r\nX-Injected: 1"},
            },
        )


# ---------------------------------------------------------------------------
# P0-3: profiles


def test_profile_mapping_and_security_policy(monkeypatch, tmp_path):
    from core.application.execution_security_policy import ExecutionSecurityPolicy

    (tmp_path / "deepcode_config.json").write_text(
        json.dumps({"profile": "fast"}), encoding="utf-8"
    )
    policy = ExecutionSecurityPolicy().resolve_default(str(tmp_path))
    assert policy.permission_mode.value == "full_auto"

    monkeypatch.setenv("DEEPCODE_PROFILE", "low_noise")
    policy = ExecutionSecurityPolicy().resolve_default(str(tmp_path))
    assert policy.permission_mode.value == "default"
    defaults = rb.profile_runtime_defaults(rb.resolve_active_profile())
    assert defaults["max_iterations"] == 30
    assert defaults["parallelism"] == 2
    assert defaults["retention"] == "failures_only"


def test_tracer_retention_and_telemetry_profile(monkeypatch, tmp_path):
    monkeypatch.setenv("DEEPCODE_PROFILE", "ci")  # telemetry=false
    assert rb.trace_enabled() is False
    # explicitly enabled trace overrides the profile's telemetry switch
    monkeypatch.setenv("DEEPCODE_TRACE", "1")
    assert rb.trace_enabled() is True
    assert rb.flush_trace(tmp_path / "spans-ci.jsonl") is None  # telemetry gate
    monkeypatch.setenv("DEEPCODE_PROFILE", "balanced")
    with rb.trace_span("unit.fail", tool="x") as span:
        span.finish("error")
    with rb.trace_span("unit.ok", tool="x"):
        pass
    path = rb.flush_trace(tmp_path / "spans.jsonl", retention="failures_only")
    assert path is not None
    lines = path.read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 1
    assert json.loads(lines[0])["name"] == "unit.fail"


# ---------------------------------------------------------------------------
# P0-4: adapters + bounty/CLI import


def test_adapters_cover_soap_mcp_sarif_cyclonedx_and_sbom():
    from core.extension_api.adapters import parse_artifact

    wsdl = """<definitions xmlns="http://schemas.xmlsoap.org/wsdl/">
      <service name="S"><port name="P"><address location="https://soap.example/x"/></port></service>
      <portType name="PT"><operation name="GetThing"/><operation name="PutThing"/></portType>
    </definitions>"""
    soap = parse_artifact(wsdl)
    assert soap.format == "soap"
    assert [ep.path for ep in soap.endpoints] == ["/soap/GetThing", "/soap/PutThing"]
    assert soap.endpoints[0].base_url == "https://soap.example/x"

    mcp = parse_artifact(
        {"mcpServers": {"a": {"type": "stdio", "command": "python", "args": []}}}
    )
    assert mcp.format == "mcp" and mcp.endpoints[0].path == "/mcp/a"

    sarif = parse_artifact(
        {
            "version": "2.1.0",
            "runs": [
                {
                    "tool": {"driver": {"name": "semgrep"}},
                    "results": [
                        {
                            "ruleId": "r1",
                            "level": "error",
                            "message": {"text": "x"},
                            "locations": [
                                {
                                    "physicalLocation": {
                                        "artifactLocation": {"uri": "a.py"},
                                        "region": {"startLine": 2},
                                    }
                                }
                            ],
                        }
                    ],
                }
            ],
        }
    )
    assert sarif.format == "sarif"
    assert sarif.endpoints[0].metadata["severity"] == "high"

    cdx = parse_artifact(
        {
            "bomFormat": "CycloneDX",
            "specVersion": "1.5",
            "components": [{"name": "lib", "version": "1.0"}],
        }
    )
    assert cdx.format == "cyclonedx" and cdx.endpoints[0].path == "lib@1.0"

    spdx = parse_artifact(
        "SPDXVersion: SPDX-2.3\nPackageName: lib\nSPDXID: SPDXRef-lib\nPackageVersion: 1.0\n"
    )
    assert spdx.format == "sbom" and spdx.endpoints[0].path == "lib@1.0"


def test_import_api_cli_writes_graph(tmp_path, capsys):
    from cli.import_api_cli import run as import_api_run

    spec = tmp_path / "openapi.json"
    spec.write_text(
        json.dumps(
            {
                "openapi": "3.0.1",
                "info": {"title": "Demo"},
                "paths": {"/pets": {"get": {"operationId": "listPets"}}},
            }
        ),
        encoding="utf-8",
    )
    out = tmp_path / "graph.json"
    rc = import_api_run([str(spec), "--output", str(out), "--json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["format"] == "openapi" and payload["endpoint_count"] == 1
    assert out.is_file()
    graph = json.loads(out.read_text(encoding="utf-8"))
    assert graph["schema_version"] == 1 and len(graph["nodes"]) == 1


# ---------------------------------------------------------------------------
# P0-5: doctor + P1 persistence/ai/shell/execution


def test_main_doctor_includes_extension_api_section(monkeypatch, tmp_path):
    import cli.doctor_cli as doctor

    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("HOME", str(home))
    workspace = tmp_path / "ws"
    workspace.mkdir()
    (workspace / "deepcode_config.json").write_text(
        json.dumps({"profile": "balanced"}), encoding="utf-8"
    )
    report = doctor.build_report(str(workspace))
    section = report["extension_api"]
    assert section["ok"] is True
    assert "balanced" in section["profiles"]
    assert section["active_profile"]["name"] == "balanced"
    assert section["bootstrap"]["ok"] is True


def test_persistence_namespaces_do_not_share_state(monkeypatch, tmp_path):
    monkeypatch.setenv("DEEPCODE_HOME", str(tmp_path / "home"))
    rb.record_skill_policy_state(tmp_path / "ws", ["sk_" + "a" * 24])
    rb.record_plugin_state([{"id": "plg_1", "name": "demo", "enabled": True}])
    rb.namespace("demo.ext").set_string("k", "v")
    assert rb.read_skill_policy_state(tmp_path / "ws")["disabled"] == ["sk_" + "a" * 24]
    assert rb.namespace("deepcode.plugins").get_string("registry").find("demo") > 0
    assert rb.namespace("deepcode.skills").get_string("k") is None
    assert rb.namespace("demo.ext").get_string("k") == "v"


def test_ai_service_and_shell_executor_are_live(monkeypatch):
    rb.reset_runtime_bridge()
    rb._AI_EXECUTOR_OVERRIDE = lambda messages, options: rb.PromptResponse(
        content="echo:" + messages[0].content
    )
    try:
        host = rb.get_extension_host()
        assert host.ai_service.is_enabled()
        response = host.ai_service.prompt.execute("hello")
        assert response.content == "echo:hello"
        result = host.shell.execute(sys.executable, "-c", "print('shell-ok')")
        assert result.returncode == 0 and "shell-ok" in result.stdout
    finally:
        rb.reset_runtime_bridge()


def test_request_execution_engine_runs_concurrently():
    async def scenario():
        active = 0
        peak = 0

        async def sender(item):
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            await asyncio.sleep(0.02)
            active -= 1
            return item * 2

        run = await rb.run_request_batch(
            sender, [(1, "a"), (2, "b"), (3, "c")], concurrency=2
        )
        return run, peak

    run, peak = asyncio.run(scenario())
    assert run.ok and [r.response for r in run.results] == [2, 4, 6]
    assert peak <= 2


# ---------------------------------------------------------------------------
# P1: ranking/handoff inside bounty MCP; P2: JS sandbox and CDP


@pytest.fixture()
def bounty(tmp_path, monkeypatch):
    mcp_dir = str(ROOT / "deepcode_security" / "mcp_servers")
    if mcp_dir not in sys.path:
        sys.path.insert(0, mcp_dir)
    from deepcode_security.mcp_servers import bounty_mcp as bm

    monkeypatch.setattr(bm, "ROOT", tmp_path / "bounty")
    monkeypatch.setattr(bm, "DB_PATH", tmp_path / "bounty" / "ledger.db")
    return bm


def test_bounty_import_artifact_rank_and_consolidate(bounty, tmp_path):
    bm = bounty
    res = json.loads(
        bm.bounty_import_artifact(
            json.dumps(
                {
                    "openapi": "3.0.1",
                    "info": {"title": "Bounty API"},
                    "paths": {"/admin": {"get": {}}},
                }
            ),
            save_graph=True,
        )
    )
    assert res["ok"] and res["format"] == "openapi"
    assert Path(res["graph_path"]).is_file()

    ranked = json.loads(
        bm.bounty_rank_responses(
            json.dumps(
                [
                    {"label": "base", "status": 200, "body": "ok"},
                    {"label": "boom", "status": 500, "body": "error error"},
                ]
            ),
            keywords="error",
            top_k=1,
        )
    )
    assert ranked["ok"] and ranked["ranked"][0]["label"] == "boom"

    assert json.loads(bm.bounty_register_program("demo"))["ok"]
    assert json.loads(
        bm.bounty_register_target(
            "demo",
            "example.com",
            authorized=True,
            authorization_ack=True,
            scope_text="in scope: *.example.com",
        )
    )["ok"]
    with sqlite3.connect(bm.DB_PATH) as conn:
        conn.execute(
            "UPDATE targets SET scope_audited_at = '2026-01-01T00:00:00Z' WHERE domain = 'example.com'"
        )
        conn.commit()
    first = json.loads(
        bm.bounty_record_finding(
            "example.com", "Same bug", severity="medium", evidence="/x"
        )
    )
    second = json.loads(
        bm.bounty_record_finding(
            "example.com", "Same bug", severity="high", evidence="/x"
        )
    )
    assert first["handoff"]["accepted"] is True
    with sqlite3.connect(bm.DB_PATH) as conn:
        conn.execute(
            "UPDATE findings SET fingerprint = ? WHERE id = ?",
            (first["fingerprint"], second["finding_id"]),
        )
        conn.commit()
    merged = json.loads(bm.bounty_consolidate_findings("example.com"))
    assert merged["ok"] and merged["total"] == 2 and merged["consolidated"] == 1
    assert merged["merged"][0]["severity"] == "high"
    assert merged["handoff"]["accepted"] is True


def test_js_rule_sandbox_blocks_fs_and_plugs_into_pipeline(monkeypatch, tmp_path):
    sandbox = JsRuleSandbox()
    with pytest.raises(RuleSandboxError, match="restricted|Access"):
        sandbox.evaluate(
            'return require("fs").readFileSync("C:/Windows/win.ini", "utf8");',
            {},
        )

    rule = tmp_path / "deny_bash.js"
    rule.write_text(
        'if (ctx.tool_name === "bash") { return {drop: true, reason: "js policy"}; }\n'
        "return null;",
        encoding="utf-8",
    )
    monkeypatch.setenv("DEEPCODE_JS_RULES", str(rule))
    rb.reset_runtime_bridge()
    pre, _post = rb.session_intercept_hooks()
    assert pre is not None
    outcome = asyncio.run(pre("bash", {"command": "echo x"}))
    assert outcome.block is True and outcome.block_reason == "js policy"


def test_typed_cdp_client_roundtrip_on_loopback():
    pytest.importorskip("websockets")
    from core.extension_api.cdp import CdpClient, CdpError, discover

    async def scenario():
        try:
            from websockets.asyncio.server import serve
        except ImportError:  # pragma: no cover
            from websockets.server import serve  # type: ignore

        async def handler(ws):
            async for raw in ws:
                msg = json.loads(raw)
                await ws.send(
                    json.dumps(
                        {
                            "id": msg["id"],
                            "result": {
                                "result": {"type": "string", "value": "ok:" + msg["method"]}
                            },
                        }
                    )
                )

        async with serve(handler, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            client = CdpClient(f"ws://127.0.0.1:{port}/devtools/page/1")
            await client.connect()
            try:
                value = await client.evaluate("1+1")
            finally:
                await client.close()
            return value

    assert asyncio.run(scenario()) == "ok:Runtime.evaluate"
    with pytest.raises(CdpError, match="non-loopback"):
        asyncio.run(CdpClient("ws://example.com/devtools/page/1").connect())
    with pytest.raises(CdpError, match="non-loopback"):
        asyncio.run(discover("http://example.com:9222"))
