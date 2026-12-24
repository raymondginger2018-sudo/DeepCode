"""Tests for the §8 landing: bridge, bootstrap, entitlements, facade self-check."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.extension_api import (
    BOOTSTRAP_LOG_ENV,
    TOKEN_TABLE,
    BootstrapError,
    BridgeError,
    BridgeErrorCode,
    BridgeMethodSpec,
    CapabilityBridge,
    CapabilityFlag,
    DeepCodeApi,
    Edition,
    EnhancedCapability,
    EntitlementError,
    EntitlementMatrix,
    Entitlements,
    ExecutionMode,
    ExtensionBase,
    ExtensionHost,
    ExtensionModule,
    ResolvedValue,
    bootstrap,
    count_signature_params,
    parse_overrides,
    probe_environment,
    resolve_mode_modules,
)
from core.extension_api.cli import main as cli_main


# ---------------------------------------------------------------------------
# CapabilityBridge
# ---------------------------------------------------------------------------


def test_bridge_signature_parsing():
    assert count_signature_params("()V") == 0
    assert count_signature_params("(Ljava/lang/String;I)Ljava/lang/String;") == 2
    assert count_signature_params("(ZBCSIJFD[B[Ljava/lang/Object;)Z") == 10
    with pytest.raises(BridgeError) as exc:
        count_signature_params("not-a-signature")
    assert exc.value.code is BridgeErrorCode.INVALID_SIGNATURE


def test_bridge_register_call_and_deregister():
    bridge = CapabilityBridge()
    spec = BridgeMethodSpec(
        namespace="decompiler.pe",
        name="analyze",
        signature="(Ljava/lang/String;I)Ljava/lang/String;",
        handler=lambda path, limit: f"{path}:{limit}",
        version="1.0.0",
    )
    handle = bridge.register_method(spec)
    assert handle.is_registered
    assert bridge.call("decompiler.pe", "analyze", "a.exe", 1024) == "a.exe:1024"
    assert bridge.namespaces() == {"decompiler.pe": "1.0.0"}
    assert bridge.require_version("decompiler.pe", "1.0.0") is None

    diag = bridge.diagnostics()
    assert diag["audit"] == {"calls": 1, "failures": 0}
    assert diag["methods"]["decompiler.pe"][0]["arity"] == 2

    handle.deregister()
    assert not handle.is_registered
    with pytest.raises(BridgeError) as exc:
        bridge.call("decompiler.pe", "analyze", "a.exe", 1)
    assert exc.value.code is BridgeErrorCode.METHOD_NOT_FOUND
    assert "a.exe" not in str(exc.value)  # error names the method, not the payload


def test_bridge_error_diagnostics_are_actionable():
    bridge = CapabilityBridge()
    with pytest.raises(BridgeError) as exc:
        bridge.call("missing.ns", "x")
    assert exc.value.code is BridgeErrorCode.NAMESPACE_NOT_FOUND
    assert "declare_namespace" in str(exc.value)

    bridge.register_method(BridgeMethodSpec(
        namespace="core.tools", name="ping", signature="()Ljava/lang/String;",
        handler=lambda: "pong",
    ))
    with pytest.raises(BridgeError) as exc:
        bridge.call("core.tools", "nope")
    assert exc.value.code is BridgeErrorCode.METHOD_NOT_FOUND
    assert "available: ping" in str(exc.value)

    with pytest.raises(BridgeError) as exc:
        bridge.call("core.tools", "ping", "extra")
    assert exc.value.code is BridgeErrorCode.INVALID_ARGUMENT
    assert "expected 0 argument(s), got 1" in str(exc.value)
    assert "()Ljava/lang/String;" in str(exc.value)

    with pytest.raises(BridgeError) as exc:
        bridge.register_method(BridgeMethodSpec(
            namespace="core.tools", name="ping", signature="()V", handler=lambda: None,
        ))
    assert exc.value.code is BridgeErrorCode.DUPLICATE_METHOD

    bridge.register_method(BridgeMethodSpec(
        namespace="core.tools", name="boom", signature="()V",
        handler=lambda: (_ for _ in ()).throw(RuntimeError("kaboom")),
    ))
    with pytest.raises(BridgeError) as exc:
        bridge.call("core.tools", "boom")
    assert exc.value.code is BridgeErrorCode.EXECUTION_FAILED
    assert "kaboom" in str(exc.value)
    assert bridge.diagnostics()["audit"]["failures"] >= 3


def test_bridge_version_mismatch_and_invalid_names():
    bridge = CapabilityBridge()
    bridge.declare_namespace("ai.prompt", version="1.0.0")
    with pytest.raises(BridgeError) as exc:
        bridge.register_method(BridgeMethodSpec(
            namespace="ai.prompt", name="run", signature="()V",
            handler=lambda: None, version="2.0.0",
        ))
    assert exc.value.code is BridgeErrorCode.VERSION_MISMATCH
    bridge.register_method(BridgeMethodSpec(
        namespace="ai.prompt", name="run", signature="()V",
        handler=lambda: "ok", version="1.0.0",
    ))
    bridge.require_version("ai.prompt", "1.0.0")
    with pytest.raises(BridgeError) as exc:
        bridge.require_version("ai.prompt", "3.0.0")
    assert exc.value.code is BridgeErrorCode.VERSION_MISMATCH
    with pytest.raises(BridgeError) as exc:
        bridge.declare_namespace("ai.prompt", version="2.1.0")
    assert exc.value.code is BridgeErrorCode.VERSION_MISMATCH
    with pytest.raises(BridgeError) as exc:
        bridge.declare_namespace("bad namespace")
    assert exc.value.code is BridgeErrorCode.INVALID_NAMESPACE


def test_bridge_extension_function_hook():
    bridge = CapabilityBridge()
    handle = bridge.register_extension_function(
        "native.ext", "scan", lambda: (lambda target: f"scanned:{target}"),
        signature="(Ljava/lang/String;)Ljava/lang/String;",
    )
    assert bridge.call("native.ext", "scan", "x.dll") == "scanned:x.dll"
    assert bridge.diagnostics()["extension_points"] == ["native.ext.scan"]
    handle.deregister()
    with pytest.raises(BridgeError) as exc:
        bridge.call("native.ext", "scan", "x.dll")
    assert exc.value.code is BridgeErrorCode.NAMESPACE_NOT_FOUND

    with pytest.raises(BridgeError) as exc:
        bridge.register_extension_function("native.ext", "missing", lambda: None)
    assert exc.value.code is BridgeErrorCode.EXTENSION_NOT_FOUND
    with pytest.raises(BridgeError) as exc:
        bridge.register_extension_function(
            "native.ext", "broken", lambda: (_ for _ in ()).throw(ImportError("nope"))
        )
    assert exc.value.code is BridgeErrorCode.EXTENSION_FAILED


# ---------------------------------------------------------------------------
# Entitlement matrix (30 tokens × 2 bits)
# ---------------------------------------------------------------------------


def test_token_table_has_30_unique_tokens():
    names = [t.name for t in TOKEN_TABLE]
    assert len(names) == 30 and len(set(names)) == 30
    gated = {t.requires for t in TOKEN_TABLE if t.requires}
    assert EnhancedCapability.AI_FEATURES in gated
    assert EnhancedCapability.NATIVE_BRIDGE in gated


def test_entitlement_matrix_professional_vs_community():
    pro = EntitlementMatrix.from_entitlements(Entitlements.for_edition(Edition.PROFESSIONAL))
    report = pro.self_check()
    assert report["total_tokens"] == 30
    assert report["enabled"] == 30
    assert report["disabled"] == []
    assert report["missing_capabilities"] == []
    assert report["delegable"] == 30
    assert report["ok"] is True
    assert pro.get("core.bridge").flags == CapabilityFlag.ENABLED | CapabilityFlag.DELEGABLE
    assert pro.is_enabled("core.bridge") and pro.is_delegable("core.bridge")
    pro.require("core.bridge", delegable=True)

    community = EntitlementMatrix.from_entitlements(Entitlements.for_edition(Edition.COMMUNITY))
    community_report = community.self_check()
    assert community_report["ok"] is False
    assert "ai_features" in community_report["missing_capabilities"]
    assert "core.bridge" in community_report["disabled"]
    assert community.is_enabled("core.tools")
    with pytest.raises(EntitlementError) as exc:
        community.require("ai.prompt")
    assert "ai_features" in str(exc.value)
    assert "ai.prompt" in str(exc.value)


def test_entitlement_matrix_disable_env_and_errors():
    pro = Entitlements.for_edition(Edition.PROFESSIONAL)
    matrix = EntitlementMatrix.from_env(
        pro, env={"DEEPCODE_TOKENS_DISABLE": "core.bridge, core.shell"}
    )
    assert not matrix.is_enabled("core.bridge")
    assert "core.bridge" in matrix.disabled_names()
    with pytest.raises(KeyError):
        matrix.require("core.cleanup_does_not_exist")
    with pytest.raises(EntitlementError) as exc:
        matrix.require("core.bridge")
    assert "DEEPCODE_TOKENS_DISABLE" in str(exc.value)
    with pytest.raises(ValueError, match="unknown entitlement token"):
        EntitlementMatrix.from_env(pro, env={"DEEPCODE_TOKENS_DISABLE": "bogus.token"})
    assert matrix.to_dict()["edition"] == "professional"


# ---------------------------------------------------------------------------
# Bootstrap (thin launcher → runtime)
# ---------------------------------------------------------------------------


def test_execution_mode_parsing():
    assert ExecutionMode.from_argv([]) is ExecutionMode.DESKTOP
    assert ExecutionMode.from_argv(["--mode=server"]) is ExecutionMode.SERVER
    assert ExecutionMode.from_argv(["--mode=agent", "--mode=agent"]) is ExecutionMode.AGENT
    assert ExecutionMode.SERVER.command_line_switch == "--mode=server"
    with pytest.raises(BootstrapError) as exc:
        ExecutionMode.from_argv(["--mode=cloud"])
    assert exc.value.stage == "parse"
    with pytest.raises(BootstrapError):
        ExecutionMode.from_argv(["--mode=server", "--mode=desktop"])


def test_parse_overrides_precedence_and_sources():
    resolved = parse_overrides(
        ["--model=m-cli", "--profile=fast", "--override", "runtime_home=/opt/dc"],
        env={"DEEPCODE_MODEL": "m-env", "DEEPCODE_PROVIDER": "p-env"},
        defaults={"model": "m-default", "provider": "p-default", "python": "py-default"},
    )
    assert resolved["model"].value == "m-cli" and resolved["model"].source == "command_line"
    assert resolved["provider"].value == "p-env" and resolved["provider"].source == "env"
    assert resolved["profile"].value == "fast" and resolved["profile"].source == "command_line"
    assert resolved["runtime_home"].value == "/opt/dc"
    assert resolved["python"].value == "py-default" and resolved["python"].source == "default"

    env_only = parse_overrides([], env={"DEEPCODE_MODEL": "m-env"}, defaults={"model": "m-default"})
    assert env_only["model"] == ResolvedValue("m-env", "env")
    with pytest.raises(BootstrapError) as exc:
        parse_overrides(["--override", "bogus=1"])
    assert exc.value.stage == "parse"
    with pytest.raises(BootstrapError):
        parse_overrides(["--override", "noequals"])
    with pytest.raises(BootstrapError):
        parse_overrides(["--model="])


def test_probe_environment_and_mode_modules(tmp_path):
    overrides = parse_overrides(
        [f"--runtime_home={tmp_path}", "--profile=balanced"],
        defaults={"python": sys.executable},
    )
    results = {p.name: p for p in probe_environment(overrides)}
    assert results["python"].ok
    assert results["runtime_home"].ok
    assert results["profile"].ok

    bad = parse_overrides(
        [f"--runtime_home={tmp_path / 'missing'}", "--profile=does_not_exist"],
        defaults={"python": sys.executable},
    )
    bad_results = {p.name: p for p in probe_environment(bad)}
    assert not bad_results["runtime_home"].ok
    assert not bad_results["profile"].ok
    assert "unknown profile" in bad_results["profile"].detail

    pro = EntitlementMatrix.from_entitlements(Entitlements.for_edition(Edition.PROFESSIONAL))
    enabled = pro.enabled_names()
    desktop = resolve_mode_modules(ExecutionMode.DESKTOP, enabled)
    server = resolve_mode_modules(ExecutionMode.SERVER, enabled)
    agent = resolve_mode_modules(ExecutionMode.AGENT, enabled)
    assert "ai.prompt" in desktop and "ai.prompt" not in server
    assert "mcp.server" in server and "mcp.client" in agent
    assert "scanner.passive" in agent and "browser.cdp" not in agent
    custom = resolve_mode_modules(
        ExecutionMode.SERVER, enabled, {ExecutionMode.SERVER: ("core.bootstrap", "decompiler.")}
    )
    assert custom == ("core.bootstrap", "decompiler.bytes", "decompiler.elf", "decompiler.pe")


def test_bootstrap_happy_path_logging_and_failure(tmp_path, monkeypatch):
    monkeypatch.delenv(BOOTSTRAP_LOG_ENV, raising=False)
    seen: list[dict[str, object]] = []

    def factory(ctx):
        seen.append({"mode": ctx.mode.value, "model": ctx.value("model"), "modules": ctx.modules})
        return "RUNTIME-OBJ"

    result = bootstrap(
        ["--mode=server", "--model=deepseek-v4-flash", "--bootstrap-log"],
        env={"DEEPCODE_PROVIDER": "headroom"},
        defaults={"profile": "balanced", "runtime_home": str(tmp_path)},
        entitlements=Entitlements.for_edition(Edition.PROFESSIONAL),
        runtime_factory=factory,
    )
    assert result.ok and result.runtime == "RUNTIME-OBJ"
    assert seen[0]["mode"] == "server"
    assert seen[0]["model"] == "deepseek-v4-flash"
    assert result.context.overrides["provider"].source == "env"
    log = result.to_dict()["log"]
    assert log["enabled"] is True
    stages = [entry["stage"] for entry in log["entries"]]
    assert stages[0] == "start" and "override" in stages and stages[-1] == "runtime"

    quiet = bootstrap(
        ["--mode=desktop"],
        defaults={"profile": "balanced", "runtime_home": str(tmp_path)},
        entitlements=Entitlements.for_edition(Edition.PROFESSIONAL),
    )
    assert quiet.to_dict()["log"]["enabled"] is False
    assert quiet.entitlement_report["ok"] is True

    with pytest.raises(BootstrapError) as exc:
        bootstrap(["--runtime-home=" + str(tmp_path / "nope")])
    assert exc.value.stage == "probe"
    assert "hint" in str(exc.value).lower()

    with pytest.raises(BootstrapError) as exc:
        bootstrap(
            ["--mode=desktop"],
            entitlements=Entitlements.for_edition(Edition.COMMUNITY),
            raise_on_missing_entitlement=True,
        )
    assert exc.value.stage == "entitlements"

    tolerant = bootstrap(
        ["--mode=agent"],
        entitlements=Entitlements.for_edition(Edition.COMMUNITY),
    )
    assert tolerant.ok and tolerant.entitlement_report["ok"] is False
    assert "core.tools" in tolerant.context.modules
    assert "ai.prompt" not in tolerant.context.modules


# ---------------------------------------------------------------------------
# Facade integration + CLI doctor
# ---------------------------------------------------------------------------


def test_facade_exposes_bridge_mode_and_self_check():
    host = ExtensionHost(
        entitlements=Entitlements.for_edition(Edition.PROFESSIONAL),
        execution_mode=ExecutionMode.SERVER,
    )
    captured: dict[str, object] = {}

    class Ext(ExtensionBase):
        def initialize(self, api: DeepCodeApi) -> None:
            captured["mode"] = api.execution_mode
            spec = BridgeMethodSpec(
                namespace="ext.demo", name="echo", signature="(Ljava/lang/String;)Ljava/lang/String;",
                handler=lambda value: value,
            )
            handle = api.register(api.bridge.register_method(spec))
            captured["handle"] = handle
            captured["value"] = api.bridge.call("ext.demo", "echo", "hello")

    host.register_module(ExtensionModule(name="demo.ext", factory=Ext))
    api = host.load("demo.ext")
    assert api is not None
    assert captured["mode"] is ExecutionMode.SERVER
    assert captured["value"] == "hello"
    report = host.self_check()
    assert report["execution_mode"] == "server"
    assert report["tokens"]["ok"] is True
    assert report["bridge"]["methods"]["ext.demo"][0]["name"] == "echo"
    assert report["modules_loaded"] == ["demo.ext"]

    host.unload("demo.ext")
    assert captured["handle"].is_registered is False
    assert host.self_check()["bridge"]["methods"] == {}


def test_cli_doctor_reports_json(monkeypatch, capsys):
    monkeypatch.setenv("DEEPCODE_EDITION", "professional")
    monkeypatch.setenv("DEEPCODE_CAPABILITIES", "")
    rc = cli_main(["doctor", "--mode", "desktop", "--bootstrap-log"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["mode"] == "desktop"
    assert payload["version"] == "deepcode-extension-api/2"
    assert payload["entitlements"]["ok"] is True
    assert payload["log"]["enabled"] is True

    monkeypatch.setenv("DEEPCODE_EDITION", "community")
    rc = cli_main(["doctor", "--mode", "agent", "--strict"])
    assert rc == 2
    assert "entitlements" in capsys.readouterr().err
    rc = cli_main(["doctor", "--mode", "agent"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["entitlements"]["ok"] is False
