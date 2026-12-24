"""Tests for the DeepCode extension platform: capabilities, intercept, facade."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.extension_api import (
    AiService,
    Annotations,
    CapabilityDeniedError,
    DeepCodeApi,
    Disposition,
    Edition,
    EnhancedCapability,
    Entitlements,
    ExtensionBase,
    ExtensionError,
    ExtensionHost,
    ExtensionModule,
    InterceptedRequest,
    InterceptedResponse,
    InterceptPipeline,
    Message,
    PromptError,
    PromptOptions,
    PromptResponse,
    RegistrationScope,
    RequestReceivedAction,
    RequestToBeSentAction,
    ResponseReceivedAction,
    ResponseToBeSentAction,
    ServiceContainer,
    ServiceNotFoundError,
)

# ---------------------------------------------------------------------------
# capabilities
# ---------------------------------------------------------------------------


def test_entitlements_edition_grants():
    community = Entitlements.for_edition(Edition.COMMUNITY)
    assert not community.has(EnhancedCapability.AI_FEATURES)
    assert not community.allows([EnhancedCapability.MCP_SESSIONS])
    with pytest.raises(CapabilityDeniedError) as exc:
        community.require(EnhancedCapability.AI_FEATURES, "demo")
    assert "ai_features" in str(exc.value)
    assert "demo" in str(exc.value)

    pro = Entitlements.for_edition(Edition.PROFESSIONAL)
    assert pro.has(EnhancedCapability.AI_FEATURES)
    assert pro.has(EnhancedCapability.DANGEROUS_SHELL)

    override = Entitlements.for_edition(
        Edition.COMMUNITY, extra=[EnhancedCapability.AI_FEATURES]
    )
    assert override.has(EnhancedCapability.AI_FEATURES)
    assert not override.has(EnhancedCapability.MCP_SESSIONS)


def test_entitlements_from_env(monkeypatch):
    monkeypatch.setenv("DEEPCODE_EDITION", "community")
    monkeypatch.setenv("DEEPCODE_CAPABILITIES", "ai_features")
    ent = Entitlements.from_env()
    assert ent.edition is Edition.COMMUNITY
    assert ent.has(EnhancedCapability.AI_FEATURES)
    assert not ent.has(EnhancedCapability.MCP_SESSIONS)

    monkeypatch.setenv("DEEPCODE_CAPABILITIES", "bogus_cap")
    with pytest.raises(ValueError, match="unknown capability"):
        Entitlements.from_env()
    monkeypatch.setenv("DEEPCODE_EDITION", "platinum")
    monkeypatch.setenv("DEEPCODE_CAPABILITIES", "")
    with pytest.raises(ValueError, match="unknown edition"):
        Entitlements.from_env()


# ---------------------------------------------------------------------------
# registration scope
# ---------------------------------------------------------------------------


def test_registration_scope_revokes_and_runs_unload_handlers():
    scope = RegistrationScope("demo")
    order: list[str] = []
    handle = scope.add_callback("first", lambda: order.append("first"))
    scope.add_callback("second", lambda: order.append("second"))

    class Handler:
        def extension_unloading(self) -> None:
            order.append("unload")

    scope.add_unloading_handler(Handler())
    assert scope.active_count() == 3
    handle.deregister()
    handle.deregister()  # idempotent
    assert order == ["first"]
    scope.deregister_all()
    assert order == ["first", "unload", "second"]
    assert scope.active_count() == 0


def test_add_unloading_handler_rejects_bad_object():
    scope = RegistrationScope("demo")
    with pytest.raises(TypeError):
        scope.add_unloading_handler(object())  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# intercept pipeline
# ---------------------------------------------------------------------------


class RewriteAndAnnotate:
    def handle_request_received(self, request: InterceptedRequest):
        args = dict(request.arguments)
        args["safe"] = True
        return RequestReceivedAction.continue_with(
            request.with_arguments(args),
            Annotations(notes="rewritten", tags=("guard",)),
        )

    def handle_request_to_be_sent(self, request: InterceptedRequest):
        return RequestToBeSentAction.continue_with(
            request, Annotations(highlight="yellow")
        )


class AskHandler:
    def handle_request_received(self, request: InterceptedRequest):
        return RequestReceivedAction.intercept(
            request, Annotations(notes="needs human")
        )

    def handle_request_to_be_sent(self, request: InterceptedRequest):
        return RequestToBeSentAction.continue_with(request)


class DropSensitive:
    def handle_request_received(self, request: InterceptedRequest):
        if request.tool_name == "danger":
            return RequestReceivedAction.drop(Annotations(notes="blocked tool"))
        return RequestReceivedAction.do_not_intercept(request)

    def handle_request_to_be_sent(self, request: InterceptedRequest):
        return RequestToBeSentAction.continue_with(request)


class RedactResponse:
    def handle_response_received(self, response: InterceptedResponse):
        content = str(response.content).replace("secret", "[REDACTED]")
        return ResponseReceivedAction.continue_with(
            response.with_content(content), Annotations(tags=("redacted",))
        )

    def handle_response_to_be_sent(self, response: InterceptedResponse):
        return ResponseToBeSentAction.continue_with(response)


def _request(name: str = "read", args: dict | None = None) -> InterceptedRequest:
    return InterceptedRequest(
        tool_call_id="call-1", tool_name=name, arguments=args or {"path": "a.py"}
    )


def test_request_pipeline_rewrites_and_merges_annotations_once():
    pipeline = InterceptPipeline()
    pipeline.register_request_handler(RewriteAndAnnotate())
    result = pipeline.evaluate_request(_request())
    assert result.disposition is Disposition.PROCEED
    assert result.request is not None
    assert result.request.arguments == {"path": "a.py", "safe": True}
    assert result.annotations.notes == "rewritten"
    assert result.annotations.highlight == "yellow"
    assert result.annotations.tags == ("guard",)
    fresh = pipeline.evaluate_request(_request())
    assert fresh.annotations.notes == "rewritten"


def test_intercept_then_do_not_intercept_clears_ask():
    pipeline = InterceptPipeline()
    pipeline.register_request_handler(AskHandler())
    asked = pipeline.evaluate_request(_request())
    assert asked.disposition is Disposition.ASK
    assert asked.reason == "needs human"

    pipeline.register_request_handler(DropSensitive())
    cleared = pipeline.evaluate_request(_request())
    assert cleared.disposition is Disposition.PROCEED


def test_drop_wins_and_second_phase_can_drop():
    pipeline = InterceptPipeline()
    pipeline.register_request_handler(DropSensitive())
    dropped = pipeline.evaluate_request(_request("danger"))
    assert dropped.disposition is Disposition.DROP
    assert dropped.dropped_by == "DropSensitive"
    assert dropped.reason == "blocked tool"
    assert dropped.request is None

    class DropBeforeSend:
        def handle_request_received(self, request):
            return RequestReceivedAction.continue_with(request)

        def handle_request_to_be_sent(self, request):
            return RequestToBeSentAction.drop(Annotations(notes="final veto"))

    pipeline2 = InterceptPipeline()
    pipeline2.register_request_handler(DropBeforeSend())
    result = pipeline2.evaluate_request(_request())
    assert result.disposition is Disposition.DROP
    assert result.reason == "final veto"


def test_handler_error_is_isolated_unless_reraise():
    class Broken:
        def handle_request_received(self, request):
            raise RuntimeError("boom")

        def handle_request_to_be_sent(self, request):
            raise RuntimeError("boom")

    pipeline = InterceptPipeline()
    handle = pipeline.register_request_handler(Broken())
    result = pipeline.evaluate_request(_request())
    assert result.disposition is Disposition.PROCEED
    assert pipeline.handler_counts() == (1, 0)
    handle.deregister()
    assert pipeline.handler_counts() == (0, 0)

    strict = InterceptPipeline(reraise=True)
    strict.register_request_handler(Broken())
    with pytest.raises(RuntimeError, match="boom"):
        strict.evaluate_request(_request())


def test_response_pipeline_redacts_and_drops():
    pipeline = InterceptPipeline()
    pipeline.register_response_handler(RedactResponse())
    result = pipeline.evaluate_response(
        InterceptedResponse(tool_name="read", content="value=secret")
    )
    assert result.disposition is Disposition.PROCEED
    assert result.response is not None
    assert result.response.content == "value=[REDACTED]"
    assert "redacted" in result.annotations.tags

    class DropResponse:
        def handle_response_received(self, response):
            return ResponseReceivedAction.drop()

        def handle_response_to_be_sent(self, response):
            return ResponseToBeSentAction.continue_with(response)

    pipeline.register_response_handler(DropResponse())
    dropped = pipeline.evaluate_response(
        InterceptedResponse(tool_name="x", content="y")
    )
    assert dropped.disposition is Disposition.DROP


def test_annotations_merge_dedupes_tags_and_joins_notes():
    merged = Annotations(notes="a", tags=("x",)).merge(
        Annotations(notes="b", highlight="red", tags=("x", "y"))
    )
    assert merged.notes == "a; b"
    assert merged.tags == ("x", "y")
    assert merged.highlight == "red"
    assert Annotations.from_dict(merged.to_dict()) == merged


# ---------------------------------------------------------------------------
# facade, services and module host
# ---------------------------------------------------------------------------


class DemoExtension(ExtensionBase):
    def __init__(self) -> None:
        self.api: DeepCodeApi | None = None
        self.unloaded = False

    def initialize(self, api: DeepCodeApi) -> None:
        self.api = api
        self.handle = api.register(
            api.intercept.register_request_handler(RewriteAndAnnotate())
        )
        api.on_unload(lambda: setattr(self, "unloaded", True))
        api.register(api.services.register_instance("greeting", "hello"))
        api.extension_data().set_string("last", "run")
        api.log("ready")


def test_service_container_singleton_factory_and_revoke():
    container = ServiceContainer()
    calls: list[int] = []

    def factory() -> object:
        calls.append(1)
        return object()

    first_handle = container.register("svc", factory, singleton=True)
    assert container.resolve("svc") is container.resolve("svc")
    assert len(calls) == 1
    before = len(calls)
    transient = container.register("tmp", factory, singleton=False)
    assert container.resolve("tmp") is not container.resolve("tmp")
    assert len(calls) == before + 2
    transient.deregister()
    with pytest.raises(ServiceNotFoundError):
        container.resolve("tmp")
    first_handle.deregister()
    assert not container.has("svc")


def test_host_loads_extension_tracks_registrations_and_unloads(tmp_path):
    host = ExtensionHost(
        persistence=None,
        log_sink=lambda ext, msg: None,
        entitlements=Entitlements.for_edition(Edition.PROFESSIONAL),
    )
    # Redirect persistence to a temp directory so the test writes nothing home.
    from core.extension_api.persistence import Persistence

    host._persistence = Persistence(tmp_path)
    host.services.register_instance("config", {"x": 1})
    extension = DemoExtension()
    module = ExtensionModule(name="demo", factory=extension)
    host.register_module(module)
    with pytest.raises(ExtensionError):
        host.register_module(ExtensionModule(name="demo", factory=DemoExtension))
    with pytest.raises(ExtensionError):
        ExtensionModule(name="bad name!", factory=DemoExtension)

    api = host.load("demo")
    assert api.extension_name == "demo"
    assert host.is_loaded("demo")
    assert host.loaded_names() == ("demo",)
    assert len(api.services.names()) >= 2
    assert api.services.resolve("greeting") == "hello"
    assert api.persistence.extension_data("demo").get_string("last") == "run"
    assert host.pipeline.handler_counts() == (1, 0)
    assert host.unload("demo") is True
    assert extension.unloaded is True
    assert host.pipeline.handler_counts() == (0, 0)
    assert not host.is_loaded("demo")
    assert not host.services.has("greeting")
    assert host.services.has("config")
    assert host.unload("demo") is False


def test_host_capability_gating_blocks_community_module(tmp_path):
    from core.extension_api.persistence import Persistence

    host = ExtensionHost(entitlements=Entitlements.for_edition(Edition.COMMUNITY))
    host._persistence = Persistence(tmp_path)
    module = ExtensionModule(
        name="ai-helper",
        factory=DemoExtension,
        capabilities=frozenset({EnhancedCapability.AI_FEATURES}),
    )
    with pytest.raises(CapabilityDeniedError):
        host.register_module(module)

    pro_host = ExtensionHost(
        entitlements=Entitlements.for_edition(Edition.PROFESSIONAL)
    )
    pro_host._persistence = Persistence(tmp_path)
    pro_host.register_module(module)
    api = pro_host.load("ai-helper")
    api.require(EnhancedCapability.AI_FEATURES)


def test_host_shell_gate_and_request_engine(tmp_path):
    from core.extension_api.persistence import Persistence

    host = ExtensionHost(
        entitlements=Entitlements.for_edition(
            Edition.COMMUNITY, extra=[EnhancedCapability.AI_FEATURES]
        )
    )
    host._persistence = Persistence(tmp_path)
    captured: list[DeepCodeApi] = []

    class ShellUser:
        def initialize(self, api: DeepCodeApi) -> None:
            captured.append(api)
            api.require(EnhancedCapability.AI_FEATURES)
            with pytest.raises(CapabilityDeniedError):
                api.shell.dangerously_execute("echo hi")
            with pytest.raises(CapabilityDeniedError):
                api.require(EnhancedCapability.DANGEROUS_SHELL)
            engine = api.create_request_engine(lambda item: _echo(item))
            assert engine.task_engine is host.task_engine

    host.register_module(
        ExtensionModule(
            name="shell-user",
            factory=ShellUser,
            capabilities=frozenset({EnhancedCapability.AI_FEATURES}),
        )
    )
    host.load("shell-user")
    assert captured
    host.shutdown()


async def _echo(value):
    return value


def test_host_rolls_back_when_initialize_fails(tmp_path):
    from core.extension_api.persistence import Persistence

    host = ExtensionHost()
    host._persistence = Persistence(tmp_path)
    seen: list[int] = []

    class Exploding:
        def initialize(self, api: DeepCodeApi) -> None:
            api.on_unload(lambda: seen.append(1))
            raise RuntimeError("init failed")

    host.register_module(ExtensionModule(name="boom", factory=Exploding))
    with pytest.raises(RuntimeError, match="init failed"):
        host.load("boom")
    assert not host.is_loaded("boom")
    assert seen == [1]


def test_host_discover_entry_points(monkeypatch, tmp_path):
    from core.extension_api.persistence import Persistence

    class FakeEntryPoint:
        name = "demo.ep"

        def load(self):
            return ExtensionModule(name="from-ep", factory=DemoExtension)

    monkeypatch.setattr(
        "core.extension_api.facade.importlib.metadata.entry_points",
        lambda group=None: [FakeEntryPoint()],
    )
    host = ExtensionHost()
    host._persistence = Persistence(tmp_path)
    names = host.discover_and_register()
    assert names == ("from-ep",)
    assert host.module_names() == ("from-ep",)


def test_ai_service_is_capability_gated_and_minimal(tmp_path):
    from core.extension_api.persistence import Persistence

    calls: list[tuple] = []

    def executor(messages, options):
        calls.append((messages, options))
        return PromptResponse("pong")

    host = ExtensionHost(
        entitlements=Entitlements.for_edition(Edition.PROFESSIONAL),
        ai_service=AiService(executor),
    )
    host._persistence = Persistence(tmp_path)
    seen: list[object] = []

    class AiExt:
        def initialize(self, api: DeepCodeApi) -> None:
            assert api.ai.is_enabled() is True
            out = api.ai.prompt.execute(
                Message.system_message("be brief"),
                "ping",
                options=PromptOptions(temperature=0.2),
            )
            seen.append(out.content)
            assert [m.role.value for m in calls[0][0]] == ["system", "user"]
            assert calls[0][1].temperature == 0.2

    host.register_module(
        ExtensionModule(
            name="ai-ext",
            factory=AiExt,
            capabilities=frozenset({EnhancedCapability.AI_FEATURES}),
        )
    )
    host.load("ai-ext")
    assert seen == ["pong"]

    denied_host = ExtensionHost(
        entitlements=Entitlements.for_edition(
            Edition.COMMUNITY, extra=[EnhancedCapability.AI_FEATURES]
        ),
        ai_service=AiService(executor),
    )
    denied_host._persistence = Persistence(tmp_path)
    captured: list[DeepCodeApi] = []

    class DeniedUser:
        def initialize(self, api: DeepCodeApi) -> None:
            captured.append(api)
            assert api.ai is not None  # entitled by override

    denied_host.register_module(
        ExtensionModule(
            name="no-declare",
            factory=DeniedUser,
            capabilities=frozenset(),
        )
    )
    denied_host.register_module(
        ExtensionModule(
            name="declared",
            factory=DeniedUser,
            capabilities=frozenset({EnhancedCapability.AI_FEATURES}),
        )
    )
    with pytest.raises(CapabilityDeniedError):
        denied_host.load("no-declare")
    denied_host.load("declared")

    # Disabled service raises PromptError, invalid options raise ValueError.
    with pytest.raises(PromptError):
        AiService(enabled=False).prompt.execute("x")
    with pytest.raises(ValueError):
        PromptOptions(temperature=5)
