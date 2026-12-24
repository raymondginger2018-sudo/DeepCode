"""P0-5: post-session Python shadow sweep (ported from CodeMender cm.exe).

Exercises the acceptance scenario: a sandboxed session writes ``evil.py``
while a pre-existing ``evil.so`` sits next to it -> the extension is warned
about, registered in the workspace deny store and merged into
``SandboxPolicy.unreadable`` (bwrap mounts ``/dev/null`` over it so the
in-box ``import`` fails).  Also covers new bytecode/startup-hook deletion,
new extension quarantine, stale pre-existing bytecode, the unsandboxed
warn-only mode, and the runner wiring.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.agent_runtime.runner import AgentRunner, AgentRunSpec
from core.agent_runtime.tools.registry import ToolRegistry
from core.harness import sandbox, sandbox_shadow
from core.harness.sandbox import SandboxPolicy, wrap_argv_command
from core.harness.sandbox_shadow import (
    DENY_FILE_NAME,
    MSG_BLOCKED_IN_SANDBOX,
    MSG_HOST_SHADOW_WARN,
    MSG_PREEXISTING_SHADOW,
    MSG_QUARANTINED_EXT,
    MSG_REMOVED_SESSION_FILES,
    MSG_REMOVED_STALE_PYC,
    PythonShadowGuard,
    extension_module_stem,
    is_init_shadow_ext,
    is_python_shadow_ext,
    is_shadow_bytecode,
    is_startup_hook,
    load_denied_paths,
    register_denied_paths,
    clear_denied_paths,
    session_sandboxed,
    shadow_sweep_enabled,
    snapshot_python_files,
    sweep_python_shadows,
)
from core.providers.base import LLMResponse


def _abs(path: Path) -> str:
    return os.path.abspath(str(path))


# ---------------------------------------------------------------------------
# Predicates
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "name",
    [
        "evil.so",
        "evil.pyd",
        "evil.cpython-312-x86_64-linux-gnu.so",
        "evil.cp312-win_amd64.pyd",
        "evil.abi3.so",
    ],
)
def test_python_shadow_ext_predicate(name: str) -> None:
    assert is_python_shadow_ext(name) is True
    assert extension_module_stem(name) == "evil"


@pytest.mark.parametrize("name", ["evil.py", "evil.pyc", "evil.dll", "evil.txt", ".so", "so"])
def test_non_extension_files_are_not_shadow_exts(name: str) -> None:
    assert is_python_shadow_ext(name) is False


def test_init_shadow_ext() -> None:
    assert is_init_shadow_ext("__init__.cpython-312-x86_64-linux-gnu.so") is True
    assert is_init_shadow_ext("__init__.pyd") is True
    assert is_init_shadow_ext("mod.pyd") is False


def test_startup_hooks() -> None:
    assert is_startup_hook("sitecustomize.py") is True
    assert is_startup_hook("/x/y/usercustomize.py") is True
    assert is_startup_hook("pkg.pth") is True
    assert is_startup_hook("app.py") is False


def test_shadow_bytecode(tmp_path: Path) -> None:
    assert is_shadow_bytecode("pkg/__pycache__/mod.cpython-312.pyc") is True
    assert is_shadow_bytecode("mod.cpython-312.pyc") is False
    legacy = tmp_path / "mod.pyc"
    legacy.write_bytes(b"pyc")
    assert is_shadow_bytecode(str(legacy)) is True  # legacy, no mod.py source
    (tmp_path / "mod.py").write_text("x = 1\n", encoding="utf-8")
    assert is_shadow_bytecode(str(legacy)) is False


def test_shadow_sweep_enabled_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("DEEPCODE_SANDBOX_SHADOW_SWEEP", raising=False)
    assert shadow_sweep_enabled() is True
    for value in ("0", "false", "OFF", "no"):
        monkeypatch.setenv("DEEPCODE_SANDBOX_SHADOW_SWEEP", value)
        assert shadow_sweep_enabled() is False
    monkeypatch.setenv("DEEPCODE_SANDBOX_SHADOW_SWEEP", "1")
    assert shadow_sweep_enabled() is True


# ---------------------------------------------------------------------------
# Sweep behaviour
# ---------------------------------------------------------------------------


def test_new_bytecode_and_startup_hooks_are_deleted(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    (ws / "__pycache__").mkdir(parents=True)
    (ws / "app.py").write_text("x = 1\n", encoding="utf-8")
    snapshot = snapshot_python_files([ws])

    pyc = ws / "__pycache__" / "app.cpython-312.pyc"
    pyc.write_bytes(b"bytecode")
    hook = ws / "sitecustomize.py"
    hook.write_text("print('hooked')\n", encoding="utf-8")
    pth = ws / "evil.pth"
    pth.write_text("import os\n", encoding="utf-8")

    report = sweep_python_shadows(
        snapshot, sandboxed=True, quarantine_dir=tmp_path / "q"
    )

    assert not pyc.exists()
    assert not hook.exists()
    assert not pth.exists()
    assert set(report.deleted) == {_abs(pyc), _abs(hook), _abs(pth)}
    assert any(
        msg.startswith("Removed 3 Python bytecode, startup-hook or shared-library")
        for msg in report.messages
    )
    assert MSG_REMOVED_SESSION_FILES.split("%")[0] in report.messages[0]


def test_new_and_changed_extensions_are_quarantined(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    (ws / "sub").mkdir(parents=True)
    pre = ws / "ext.so"
    pre.write_bytes(b"OLD-SO-BYTES")
    snapshot = snapshot_python_files([ws])

    pre.write_bytes(b"NEW-SO-BYTES")  # changed during the session
    new = ws / "sub" / "fast.pyd"
    new.write_bytes(b"PWD-BYTES")

    q = tmp_path / "q"
    report = sweep_python_shadows(snapshot, sandboxed=True, quarantine_dir=q)

    assert not pre.exists()
    assert not new.exists()
    assert (q / "ext.so").read_bytes() == b"NEW-SO-BYTES"
    assert (q / "sub" / "fast.pyd").read_bytes() == b"PWD-BYTES"
    assert {(src, dst) for src, dst in report.quarantined} == {
        (_abs(pre), _abs(q / "ext.so")),
        (_abs(new), _abs(q / "sub" / "fast.pyd")),
    }
    assert len(report.messages) == 1
    assert report.messages[0].startswith("Quarantined 2 importable shared-library")
    assert str(q) in report.messages[0]
    assert MSG_QUARANTINED_EXT.split("%")[0] in report.messages[0]


def test_preexisting_extension_shadowing_new_source_warns_and_blocks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    evil_so = ws / "evil.so"
    evil_so.write_bytes(b"FAKE-EXTENSION")
    snapshot = snapshot_python_files([ws])

    (ws / "evil.py").write_text("print('readable source')\n", encoding="utf-8")

    report = sweep_python_shadows(
        snapshot, sandboxed=True, quarantine_dir=tmp_path / "q"
    )

    assert evil_so.exists()  # pre-existing: never removed, only blocked
    assert report.shadow_warnings == [_abs(evil_so)]
    assert report.denied_paths == [_abs(evil_so)]
    assert any(
        warning.startswith("1 pre-existing Python extension module(s)")
        for warning in report.warnings
    )
    assert any(
        warning.startswith("Blocking 1 Python file(s) in the sandbox")
        for warning in report.warnings
    )
    assert MSG_PREEXISTING_SHADOW.split("%")[0] in report.warnings[0]
    assert MSG_BLOCKED_IN_SANDBOX.split("%")[0] in report.warnings[1]

    deny_file = ws / ".deepcode" / DENY_FILE_NAME
    assert deny_file.is_file()
    payload = json.loads(deny_file.read_text(encoding="utf-8"))
    assert payload["paths"] == [_abs(evil_so)]
    assert load_denied_paths(ws) == (_abs(evil_so),)

    # The deny store is merged into the sandbox policy's unreadable list.
    policy = SandboxPolicy.for_workspace(ws)
    assert _abs(evil_so) in policy.unreadable
    assert _abs(evil_so) in SandboxPolicy.read_only_workspace(ws).unreadable

    # bwrap (the path-gating backend) masks the file: in-box import fails.
    monkeypatch.setattr(sandbox, "sandbox_backend", lambda: "bwrap")
    wrapped = wrap_argv_command(["true"], policy)
    try:
        argv_text = " ".join(wrapped.argv)
        assert "--ro-bind /dev/null" in argv_text
        assert os.path.realpath(str(evil_so)) in argv_text
    finally:
        wrapped.cleanup()

    # Clearing the deny store removes the block again.
    clear_denied_paths(ws)
    assert load_denied_paths(ws) == ()
    assert _abs(evil_so) not in SandboxPolicy.for_workspace(ws).unreadable


def test_preexisting_package_extension_shadow_warns(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    pkg = ws / "pkg"
    pkg.mkdir(parents=True)
    init_so = pkg / "__init__.cpython-312-x86_64-linux-gnu.so"
    init_so.write_bytes(b"init-ext")
    parent_so = ws / "other.so"
    parent_so.write_bytes(b"other")
    snapshot = snapshot_python_files([ws])

    (pkg / "__init__.py").write_text("VALUE = 1\n", encoding="utf-8")

    report = sweep_python_shadows(
        snapshot, sandboxed=True, quarantine_dir=tmp_path / "q"
    )
    assert _abs(init_so) in report.shadow_warnings
    assert _abs(parent_so) not in report.shadow_warnings

    # A package directory can also be shadowed by ``pkg.so`` next to it.
    ws2 = tmp_path / "ws2"
    (ws2 / "pkg").mkdir(parents=True)
    top_so = ws2 / "pkg.so"
    top_so.write_bytes(b"top")
    snapshot2 = snapshot_python_files([ws2])
    (ws2 / "pkg" / "__init__.py").write_text("VALUE = 2\n", encoding="utf-8")
    report2 = sweep_python_shadows(
        snapshot2, sandboxed=True, quarantine_dir=tmp_path / "q2"
    )
    assert _abs(top_so) in report2.shadow_warnings


def test_preexisting_stale_bytecode_is_removed(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    cache = ws / "__pycache__"
    cache.mkdir(parents=True)
    changed_src = ws / "mod.py"
    changed_src.write_text("v = 1\n", encoding="utf-8")
    changed_pyc = cache / "mod.cpython-312.pyc"
    changed_pyc.write_bytes(b"old-bytecode")
    removed_src = ws / "gone.py"
    removed_src.write_text("x = 1\n", encoding="utf-8")
    removed_pyc = cache / "gone.cpython-312.pyc"
    removed_pyc.write_bytes(b"gone-bytecode")
    snapshot = snapshot_python_files([ws])

    changed_src.write_text("v = 22222  # changed during the session\n", encoding="utf-8")
    removed_src.unlink()

    report = sweep_python_shadows(
        snapshot, sandboxed=True, quarantine_dir=tmp_path / "q"
    )

    assert not changed_pyc.exists()
    assert not removed_pyc.exists()
    assert set(report.stale_bytecode_deleted) == {_abs(changed_pyc), _abs(removed_pyc)}
    assert any(
        msg.startswith("Removed 2 pre-existing Python bytecode file(s)")
        for msg in report.messages
    )
    assert MSG_REMOVED_STALE_PYC.split("%")[0] in report.messages[0]


def test_unsandboxed_session_keeps_files_and_warns(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    evil_so = ws / "evil.so"
    evil_so.write_bytes(b"pre-existing")
    snapshot = snapshot_python_files([ws])

    (ws / "__pycache__").mkdir()
    pyc = ws / "__pycache__" / "x.cpython-312.pyc"
    pyc.write_bytes(b"x")
    hook = ws / "usercustomize.py"
    hook.write_text("import os\n", encoding="utf-8")
    new_ext = ws / "build.pyd"
    new_ext.write_bytes(b"pyd")
    (ws / "evil.py").write_text("x = 1\n", encoding="utf-8")

    report = sweep_python_shadows(snapshot, sandboxed=False)

    assert pyc.exists()
    assert hook.exists()
    assert new_ext.exists()
    assert evil_so.exists()
    assert report.deleted == []
    assert report.quarantined == []
    assert report.stale_bytecode_deleted == []
    expected_kept = {_abs(pyc), _abs(hook), _abs(new_ext), _abs(evil_so)}
    assert set(report.kept) == expected_kept
    assert any(
        "Found 4 Python file(s) that Python may run instead of the readable source"
        in warning
        and "Re-enable the sandbox to block them." in warning
        for warning in report.warnings
    )
    assert not (ws / ".deepcode" / DENY_FILE_NAME).exists()


def test_healthy_session_writes_no_shadow(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    snapshot = snapshot_python_files([ws])
    (ws / "app.py").write_text("x = 1\n", encoding="utf-8")

    report = sweep_python_shadows(
        snapshot, sandboxed=True, quarantine_dir=tmp_path / "q"
    )

    assert report.changed_sources == [_abs(ws / "app.py")]
    assert report.changed_anything is False
    assert report.deleted == []
    assert report.quarantined == []
    assert report.stale_bytecode_deleted == []
    assert report.shadow_warnings == []
    assert report.messages == []
    assert report.warnings == []


def test_sweep_is_idempotent(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    (ws / "__pycache__").mkdir(parents=True)
    snapshot = snapshot_python_files([ws])
    pyc = ws / "__pycache__" / "m.cpython-312.pyc"
    pyc.write_bytes(b"x")
    (ws / "m.py").write_text("x = 1\n", encoding="utf-8")

    first = sweep_python_shadows(
        snapshot, sandboxed=True, quarantine_dir=tmp_path / "q"
    )
    assert first.deleted == [_abs(pyc)]
    second = sweep_python_shadows(
        snapshot, sandboxed=True, quarantine_dir=tmp_path / "q"
    )
    assert second.changed_anything is False


def test_register_denied_paths_deduplicates(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    a = tmp_path / "a.so"
    b = tmp_path / "b.so"
    merged = register_denied_paths(ws, [a])
    assert merged == [_abs(a)]
    merged = register_denied_paths(ws, [a, b])
    assert merged == [_abs(a), _abs(b)]
    assert load_denied_paths(ws) == (_abs(a), _abs(b))


def test_guard_snapshot_and_finish(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    (ws / "__pycache__").mkdir(parents=True)
    guard = PythonShadowGuard(ws, sandboxed=True, quarantine_dir=tmp_path / "q")
    assert guard.finish() is None  # start() was not called
    guard.start()
    pyc = ws / "__pycache__" / "a.cpython-312.pyc"
    pyc.write_bytes(b"x")
    report = guard.finish()
    assert report is not None
    assert report.deleted == [_abs(pyc)]
    assert not pyc.exists()


def test_guard_resolves_sandboxed_from_backend(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sandbox_shadow, "session_sandboxed", lambda: True)
    assert PythonShadowGuard(tmp_path).sandboxed is True


# ---------------------------------------------------------------------------
# Runner integration
# ---------------------------------------------------------------------------


class _WritingProvider:
    """Provider whose model turn writes files into the workspace."""

    def __init__(self, workspace: Path, writes: dict[str, bytes]) -> None:
        self.workspace = workspace
        self.writes = writes

    def get_default_model(self) -> str:
        return "primary"

    async def chat_with_retry(self, **kwargs: Any) -> LLMResponse:
        for rel, data in self.writes.items():
            target = self.workspace / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
        return LLMResponse(content="Done.", finish_reason="stop")


def _spec(provider: Any, workspace: Path) -> AgentRunSpec:
    return AgentRunSpec(
        initial_messages=[{"role": "user", "content": "fix the bug"}],
        tools=ToolRegistry(),
        model=provider.get_default_model(),
        max_iterations=5,
        max_tool_result_chars=10_000,
        workspace=workspace,
    )


def test_runner_sweeps_workspace_after_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    evil_so = ws / "evil.so"
    evil_so.write_bytes(b"pre-existing")
    monkeypatch.setattr(sandbox_shadow, "session_sandboxed", lambda: True)
    provider = _WritingProvider(
        ws,
        {
            "__pycache__/mod.cpython-312.pyc": b"x",
            "sitecustomize.py": b"import os\n",
            "evil.py": b"print(1)\n",
            "build.pyd": b"pyd",
        },
    )
    runner = AgentRunner(provider)
    result = asyncio.run(runner.run(_spec(provider, ws)))

    assert result.stop_reason == "completed"
    assert result.final_content == "Done."
    assert not (ws / "__pycache__" / "mod.cpython-312.pyc").exists()
    assert not (ws / "sitecustomize.py").exists()
    assert not (ws / "build.pyd").exists()
    assert (ws / "evil.py").exists()
    assert evil_so.exists()
    report = runner.last_shadow_report
    assert report is not None
    assert set(report.deleted) == {
        _abs(ws / "__pycache__" / "mod.cpython-312.pyc"),
        _abs(ws / "sitecustomize.py"),
    }
    assert [src for src, _ in report.quarantined] == [_abs(ws / "build.pyd")]
    assert report.shadow_warnings == [_abs(evil_so)]
    assert _abs(evil_so) in SandboxPolicy.for_workspace(ws).unreadable


def test_runner_shadow_sweep_can_be_disabled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    monkeypatch.setenv("DEEPCODE_SANDBOX_SHADOW_SWEEP", "0")
    monkeypatch.setattr(sandbox_shadow, "session_sandboxed", lambda: True)
    provider = _WritingProvider(ws, {"__pycache__/mod.cpython-312.pyc": b"x"})
    runner = AgentRunner(provider)
    result = asyncio.run(runner.run(_spec(provider, ws)))

    assert result.stop_reason == "completed"
    assert (ws / "__pycache__" / "mod.cpython-312.pyc").exists()
    assert runner.last_shadow_report is None


def test_runner_without_workspace_skips_sweep() -> None:
    class _PlainProvider:
        def get_default_model(self) -> str:
            return "primary"

        async def chat_with_retry(self, **kwargs: Any) -> LLMResponse:
            return LLMResponse(content="Done.", finish_reason="stop")

    provider = _PlainProvider()
    runner = AgentRunner(provider)
    result = asyncio.run(
        runner.run(
            AgentRunSpec(
                initial_messages=[{"role": "user", "content": "hi"}],
                tools=ToolRegistry(),
                model="primary",
                max_iterations=5,
                max_tool_result_chars=10_000,
            )
        )
    )
    assert result.stop_reason == "completed"
    assert runner.last_shadow_report is None
