"""Tests for MCP handover, telemetry/funnel, shell, handoff and integrations."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.extension_api import (
    Artifact,
    AuthConfig,
    AuthMode,
    ConnectionHandoverManager,
    DefaultIssueConsolidator,
    DefaultReportableDecider,
    ErrorFunnel,
    ErrorReport,
    ExecuteOptions,
    ExitCodeBehavior,
    HandoffError,
    HandoffRegistry,
    HandoverAuthError,
    HandoverError,
    HandoverPhase,
    HandoverPolicy,
    HandoverStateError,
    InterceptedRequest,
    InterceptedResponse,
    InterceptPipeline,
    IssueRecord,
    ListTelemetrySink,
    ManagedToolRegistry,
    RequestReceivedAction,
    RequestToBeSentAction,
    ResponseReceivedAction,
    ResponseToBeSentAction,
    ShellExecutor,
    ShellNonZeroExitError,
    ShellTimeoutError,
    StderrBehavior,
    TimeoutBehavior,
    Tracer,
    build_post_tool_hook,
    build_pre_tool_hook,
    merge_issue_list,
)

# ---------------------------------------------------------------------------
# MCP connection handover
# ---------------------------------------------------------------------------


class FakeDriver:
    def __init__(self, failures: int = 0) -> None:
        self.failures = failures
        self.open_calls = 0
        self.close_calls = 0
        self.last_headers: dict[str, str] = {}
        self._open = False

    async def open(self, headers) -> None:
        self.open_calls += 1
        self.last_headers = dict(headers)
        if self.open_calls <= self.failures:
            raise ConnectionError("refused")
        self._open = True

    async def close(self) -> None:
        self.close_calls += 1
        self._open = False

    def is_open(self) -> bool:
        return self._open


def test_handover_connect_success_transitions_and_telemetry():
    driver = FakeDriver()
    sink = ListTelemetrySink()
    mgr = ConnectionHandoverManager(session_id="s1", driver=driver, telemetry=sink)
    events: list[HandoverPhase] = []
    handle = mgr.subscribe(lambda e: events.append(e.phase))

    async def scenario():
        await mgr.connect()
        return mgr.snapshot()

    snap = asyncio.run(scenario())
    assert mgr.phase is HandoverPhase.ACTIVE
    assert [e.value for e in events] == [
        "preparing",
        "verifying",
        "accepted",
        "connecting",
        "active",
    ]
    assert len(sink.events) == 5
    assert snap["phase"] == "active" and snap["events"] == 5
    assert driver.open_calls == 1

    handle.deregister()
    asyncio.run(mgr.close())
    assert mgr.phase is HandoverPhase.CLOSED
    assert driver.close_calls == 1
    asyncio.run(mgr.close())  # idempotent
    assert driver.close_calls == 1


def test_handover_retries_with_backoff_then_succeeds():
    driver = FakeDriver(failures=2)
    sleeps: list[float] = []
    mgr = ConnectionHandoverManager(
        session_id="s1",
        driver=driver,
        policy=HandoverPolicy(max_attempts=3, base_backoff_s=0.25, multiplier=2.0),
        sleep=lambda seconds: sleeps.append(seconds),
    )
    asyncio.run(mgr.connect())
    assert mgr.phase is HandoverPhase.ACTIVE
    assert driver.open_calls == 3
    assert sleeps == [0.25, 0.5]
    phases = [e.phase for e in mgr.history]
    assert phases.count(HandoverPhase.PREPARING) == 3
    assert phases.count(HandoverPhase.CLOSED) == 2


def test_handover_exhausts_attempts_and_raises():
    driver = FakeDriver(failures=5)
    sleeps: list[float] = []
    mgr = ConnectionHandoverManager(
        session_id="s1",
        driver=driver,
        policy=HandoverPolicy(max_attempts=2, base_backoff_s=1.0, multiplier=3.0),
        sleep=lambda seconds: sleeps.append(seconds),
    )
    with pytest.raises(HandoverError) as exc:
        asyncio.run(mgr.connect())
    assert exc.value.attempts == 2
    assert mgr.phase is HandoverPhase.CLOSED
    assert sleeps == [1.0]
    assert driver.open_calls == 2


def test_handover_auth_modes():
    driver = FakeDriver()
    bearer = ConnectionHandoverManager(
        session_id="s-bearer",
        driver=driver,
        auth=AuthConfig(mode=AuthMode.BEARER, token_env="MCP_TOKEN"),
    )
    asyncio.run(bearer.connect(env={"MCP_TOKEN": "tok-123"}))
    assert driver.last_headers == {"Authorization": "Bearer tok-123"}
    missing = ConnectionHandoverManager(
        session_id="s-missing",
        driver=FakeDriver(),
        auth=AuthConfig(mode=AuthMode.BEARER, token_env="UNSET_VAR"),
    )
    with pytest.raises(HandoverAuthError):
        asyncio.run(missing.connect(env={}))

    provider = ConnectionHandoverManager(
        session_id="s-provider",
        driver=driver,
        auth=AuthConfig(mode=AuthMode.BEARER, token_provider=lambda: "dynamic"),
    )
    asyncio.run(provider.connect())
    assert driver.last_headers == {"Authorization": "Bearer dynamic"}

    forward = ConnectionHandoverManager(
        session_id="s-forward",
        driver=driver,
        auth=AuthConfig(mode=AuthMode.FORWARD),
    )
    asyncio.run(
        forward.connect(incoming_headers={"x-forwarded-authorization": "Fwd xyz"})
    )
    assert driver.last_headers == {"Authorization": "Fwd xyz"}
    events_text = " ".join(str(e.to_dict()) for e in forward.history)
    assert "Fwd xyz" not in events_text  # secrets never enter handover events

    with pytest.raises(HandoverAuthError):
        asyncio.run(forward.connect(incoming_headers={}))


def test_handover_reconnect_reclaim_and_illegal_transition():
    driver = FakeDriver()
    mgr = ConnectionHandoverManager(session_id="s1", driver=driver)
    asyncio.run(mgr.connect())
    asyncio.run(mgr.reconnect())
    assert mgr.phase is HandoverPhase.ACTIVE
    phases = [e.phase for e in mgr.history]
    assert HandoverPhase.DRAINING in phases
    assert HandoverPhase.RECLAIMING in phases
    assert driver.close_calls >= 1 and driver.open_calls == 2

    def illegal() -> None:
        mgr._transition(HandoverPhase.ACCEPTED)

    with pytest.raises(HandoverStateError):
        illegal()
    with pytest.raises(ValueError):
        HandoverPolicy(max_attempts=0)
    assert (
        HandoverPolicy(base_backoff_s=1.0, multiplier=2.0, max_backoff_s=3.0).delay_for(
            3
        )
        == 3.0
    )


# ---------------------------------------------------------------------------
# telemetry + error funnel
# ---------------------------------------------------------------------------


def test_tracer_nested_spans_export_and_error_status(tmp_path):
    tracer = Tracer(trace_id="trace-1")
    with tracer.span("agent.turn", model="flash") as outer:
        with tracer.span("tool.read", tool="read") as inner:
            inner.add_event("chunk", size=10)
        assert inner.parent_id == outer.span_id
        with pytest.raises(RuntimeError), tracer.span("tool.fail"):
            raise RuntimeError("x")
    statuses = {s.name: s.status for s in tracer.spans}
    assert statuses == {"agent.turn": "ok", "tool.read": "ok", "tool.fail": "error"}
    assert outer.duration_ms is not None and outer.duration_ms >= 0

    path = tracer.export_jsonl(tmp_path / "spans.jsonl")
    lines = path.read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 3
    first = __import__("json").loads(lines[0])
    assert first["trace_id"] == "trace-1" and first["attributes"] == {"model": "flash"}


def test_error_funnel_redacts_gates_dedupes_and_delivers():
    delivered: list[ErrorReport] = []
    disabled = ErrorFunnel(sink=delivered.append)
    fake_sk = "sk-" + "abcdefghijklmnopqrstuvwxyz"
    fake_gh = "ghp_" + "abcdefghijklmnopqrstuvwxyz"
    dropped = disabled.report(RuntimeError("secret " + fake_sk))
    assert dropped.delivered is False and delivered == []
    assert "disabled" in dropped.decision.reason

    decider = DefaultReportableDecider(
        enabled=True,
        assertions=(lambda report: report.exception_type != "KeyboardInterrupt",),
    )
    funnel = ErrorFunnel(decider, sink=delivered.append)
    result = funnel.report(
        ValueError("token=" + fake_gh + " failed"),
        tags={"tool": "bash"},
    )
    assert result.delivered is True
    assert result.decision.reportable is True
    assert result.decision.fingerprint
    assert "ghp_" not in result.report.message
    assert "[REDACTED]" in result.report.message
    assert delivered and delivered[0].tags == {"tool": "bash"}

    duplicate = funnel.report(ValueError("token=" + fake_gh + " failed"))
    assert duplicate.delivered is False
    assert "duplicate" in duplicate.decision.reason

    blocked = funnel.report(KeyboardInterrupt("stop"))
    assert blocked.delivered is False
    assert "assertion" in blocked.decision.reason


# ---------------------------------------------------------------------------
# shell executor
# ---------------------------------------------------------------------------


def test_shell_execute_argv_structured_options():
    executor = ShellExecutor()
    py = sys.executable
    ok = executor.execute(py, "-c", "import sys; print('out'); sys.stderr.write('err')")
    assert ok.returncode == 0 and ok.stdout.strip() == "out"
    assert ok.stderr.strip() == "err"
    assert ok.timed_out is False

    merged = executor.execute(
        py,
        "-c",
        "import sys; sys.stderr.write('e')",
        options=ExecuteOptions(stderr_behavior=StderrBehavior.MERGE),
    )
    assert "e" in merged.stdout and merged.stderr == ""

    failed = executor.execute(py, "-c", "raise SystemExit(3)")
    assert failed.returncode == 3

    with pytest.raises(ShellNonZeroExitError) as exc:
        executor.execute(
            py,
            "-c",
            "raise SystemExit(4)",
            options=ExecuteOptions(
                exit_code_behavior=ExitCodeBehavior.RAISE_ON_NONZERO
            ),
        )
    assert exc.value.result.returncode == 4

    slow = executor.execute(
        py,
        "-c",
        "import time; time.sleep(5)",
        options=ExecuteOptions(timeout_s=0.1),
    )
    assert slow.timed_out is True
    with pytest.raises(ShellTimeoutError):
        executor.execute(
            py,
            "-c",
            "import time; time.sleep(5)",
            options=ExecuteOptions(
                timeout_s=0.1, timeout_behavior=TimeoutBehavior.RAISE
            ),
        )

    with pytest.raises(ValueError):
        executor.execute()

    shell_out = executor.dangerously_execute("echo hi")
    assert shell_out.returncode == 0 and "hi" in shell_out.stdout


# ---------------------------------------------------------------------------
# handoff + issue consolidation
# ---------------------------------------------------------------------------


def test_handoff_registry_routes_revocable_targets():
    registry = HandoffRegistry()
    received: list[Artifact] = []
    handle = registry.register_callable(
        "report", lambda art: received.append(art) or None
    )
    assert registry.names() == ("report",)

    artifact = Artifact(kind="finding", payload={"title": "IDOR"}, source="scanner")
    receipt = registry.send_to("report", artifact)
    assert receipt.accepted is True and receipt.target == "report"
    assert receipt.artifact_id == artifact.artifact_id
    assert received == [artifact]
    assert len(registry.history()) == 1

    with pytest.raises(HandoffError):
        registry.send_to("missing", artifact)
    handle.deregister()
    assert registry.names() == ()
    with pytest.raises(HandoffError):
        registry.send_to("report", artifact)


def test_issue_consolidation_merges_same_fingerprint():
    issues = [
        IssueRecord("fp1", "IDOR", "low", "/api/a", ("evidence-1",), {"a": 1}),
        IssueRecord("fp2", "XSS", "high", "/search"),
        IssueRecord("fp1", "IDOR again", "critical", "", ("evidence-2",), {"b": 2}),
    ]
    merged = merge_issue_list(issues, DefaultIssueConsolidator())
    assert [i.fingerprint for i in merged] == ["fp1", "fp2"]
    first = merged[0]
    assert first.severity == "critical"
    assert first.location == "/api/a"
    assert first.evidence == ("evidence-1", "evidence-2")
    assert first.metadata == {"a": 1, "b": 2}

    class PreferNew:
        def consolidate(self, existing, new):
            from core.extension_api.handoff import (
                ConsolidationAction,
                ConsolidationResult,
            )

            return ConsolidationResult(ConsolidationAction.REPLACE_EXISTING, new)

    replaced = merge_issue_list(issues, PreferNew())
    assert replaced[0].title == "IDOR again"


# ---------------------------------------------------------------------------
# integrations with the existing agent runtime
# ---------------------------------------------------------------------------


async def _run_integration_scenario() -> tuple:
    class Rewrite:
        def handle_request_received(self, request: InterceptedRequest):
            args = dict(request.arguments)
            args["reviewed"] = True
            if request.tool_name == "danger":
                return RequestReceivedAction.drop()
            return RequestReceivedAction.continue_with(
                request.with_arguments(args),
                __import__("core.extension_api", fromlist=["Annotations"]).Annotations(
                    notes="rewritten"
                ),
            )

        def handle_request_to_be_sent(self, request: InterceptedRequest):
            return RequestToBeSentAction.continue_with(request)

        def handle_response_received(self, response: InterceptedResponse):
            return ResponseReceivedAction.continue_with(response)

        def handle_response_to_be_sent(self, response: InterceptedResponse):
            return ResponseToBeSentAction.continue_with(response)

    class Ask:
        def handle_request_received(self, request: InterceptedRequest):
            return RequestReceivedAction.intercept(request)

        def handle_request_to_be_sent(self, request: InterceptedRequest):
            return RequestToBeSentAction.continue_with(request)

    pipeline = InterceptPipeline()
    pipeline.register_request_handler(Rewrite())
    pre = build_pre_tool_hook(pipeline)
    post = build_post_tool_hook(pipeline)
    normal = await pre("read", {"path": "a.py"})
    denied = await pre("danger", {"path": "b.py"})
    asked = await pre("write", {"path": "c.py"})
    after = await post("read", {"path": "a.py"}, "result text")

    # response drop handler
    class DropResponse:
        def handle_response_received(self, response):
            return ResponseReceivedAction.drop()

        def handle_response_to_be_sent(self, response):
            return ResponseToBeSentAction.continue_with(response)

    pipeline.register_response_handler(DropResponse())
    dropped_post = await post("read", {}, "result")
    return normal, denied, asked, after, dropped_post


def test_intercept_pipeline_bridges_to_runner_tool_hooks():
    normal, denied, asked, after, dropped_post = asyncio.run(
        _run_integration_scenario()
    )
    assert normal.block is False
    assert normal.updated_input == {"path": "a.py", "reviewed": True}
    assert any("rewritten" in c for c in normal.additional_contexts)
    assert denied.block is True
    assert denied.block_reason == "request dropped by handler"
    assert asked.ask is False  # Rewrite handler applied, Ask not registered here

    # Register an ask handler in a separate pipeline to verify ASK mapping.
    async def scenario_ask():
        class AskOnly:
            def handle_request_received(self, request):
                return RequestReceivedAction.intercept(request)

            def handle_request_to_be_sent(self, request):
                return RequestToBeSentAction.continue_with(request)

        pipeline = InterceptPipeline()
        pipeline.register_request_handler(AskOnly())
        return await build_pre_tool_hook(pipeline)("write", {"x": 1})

    outcome = asyncio.run(scenario_ask())
    assert outcome.ask is True
    assert outcome.block is False
    assert outcome.ask_reason

    assert after.block is False
    assert dropped_post.block is True
    assert dropped_post.block_reason


def test_managed_tool_registry_returns_revocable_handles():
    from core.agent_runtime.tools.base import Tool
    from core.agent_runtime.tools.registry import ToolRegistry

    class DummyTool(Tool):
        def __init__(self, name: str) -> None:
            self._name = name

        @property
        def name(self) -> str:
            return self._name

        @property
        def description(self) -> str:
            return "dummy"

        @property
        def parameters(self) -> dict:
            return {"type": "object", "properties": {}}

        async def execute(self, **kwargs):
            return "ok"

    registry = ToolRegistry()
    managed = ManagedToolRegistry(registry)
    handle = managed.register(DummyTool("alpha"), owner="ext")
    assert registry.has("alpha")
    with pytest.raises(ValueError):
        managed.register(DummyTool("alpha"))
    handle.deregister()
    assert not registry.has("alpha")
    handle.deregister()  # idempotent
