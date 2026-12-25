"""Test-wide isolation for DeepCode's process-global SessionStore."""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest


# The longest a test's id may be. Ids are printed by ``pytest -v``, which is
# how CI runs the tests.
MAX_TEST_ID_CHARS = 1_000


def pytest_collection_modifyitems(items):
    """Refuse a test whose id is too long to print.

    A parametrised test takes its id from its values unless it is given one.
    A value of a million characters once made a single log line of two
    million: the CI runner never got past it, the job ran into its time
    limit with every test passing, and no log was kept. Such a test is named
    here instead, before anything runs.
    """
    too_long = [item.nodeid for item in items if len(item.nodeid) > MAX_TEST_ID_CHARS]
    if too_long:
        shown = "\n".join(
            f"  {nodeid[:160]}… ({len(nodeid):,} characters)"
            for nodeid in too_long[:10]
        )
        raise pytest.UsageError(
            f"These test ids are longer than {MAX_TEST_ID_CHARS:,} characters, "
            "which the CI log cannot take. Give the parameters short names with "
            f"`ids=` or `pytest.param(..., id=...)`:\n{shown}"
        )


@pytest.fixture(autouse=True)
def _isolate_session_store(tmp_path, tmp_path_factory, monkeypatch):
    home = tmp_path / "deepcode-home"
    monkeypatch.setenv("DEEPCODE_HOME", str(home))
    monkeypatch.setenv("DEEPCODE_SESSIONS_DIR", str(home / "sessions"))
    # Keep the developer's shell overrides, ~/.claude settings, and the
    # interpreter's bin directory out of each test's workspace directory.
    user_home = tmp_path_factory.mktemp("user-home")
    monkeypatch.setenv("HOME", str(user_home))
    monkeypatch.setenv("USERPROFILE", str(user_home))
    python_bin = str(Path(sys.executable).parent)
    shim_bin = tmp_path_factory.mktemp("bin")
    if os.name == "nt":
        # Project test commands invoke ``python3``; Windows has no such alias.
        (shim_bin / "python3.cmd").write_text(
            f'@echo off\r\n"{sys.executable}" %*\r\n',
            encoding="utf-8",
        )
    monkeypatch.setenv(
        "PATH",
        os.pathsep.join(
            filter(
                None,
                (str(shim_bin), python_bin, os.environ.get("PATH", "")),
            )
        ),
    )
    monkeypatch.setenv("TERM", "xterm-256color")
    # Match the configured developer baseline: egress/install screens on.
    monkeypatch.setenv("DEEPCODE_COMMAND_SCREEN", "strict")
    # The optional memory layers are off in tests unless a test turns them on
    # itself; the default-on side query probes a local Ollama server on every
    # answer.
    for _name in (
        "DEEPCODE_MEMORY_AUTOCAPTURE",
        "DEEPCODE_MEMORY_LEXICAL",
        "DEEPCODE_MEMORY_SIDE_QUERY",
    ):
        monkeypatch.setenv(_name, "0")
    for _name in (
        "DEEPCODE_CORE_MEMORY",
        "DEEPCODE_COMPACTION_MEMORY",
    ):
        monkeypatch.delenv(_name, raising=False)
    for _name in list(os.environ):
        if _name.startswith("CLAUDE_CODE_"):
            monkeypatch.delenv(_name, raising=False)
    for _name in (
        "DEEPCODE_TOOLCALL_ANOMALY",
        "DEEPCODE_TOOLCALL_ANOMALY_THRESHOLD",
        "DEEPCODE_SANDBOX_BACKEND",
        "DEEPCODE_ENGINE_TOOLS",
        "DEEPCODE_SANDBOX_USER_PATH",
        "FORCE_COLOR",
        "TTY_COMPATIBLE",
        "DEEPCODE_API_KEY",
        "DEEPCODE_DEEPSEEK_API_KEY",
        "DEEPCODE_BASE_URL",
        "DEEPCODE_MODEL",
        "DEEPCODE_THINKING_ENABLED",
        "DEEPCODE_ROOT",
    ):
        monkeypatch.delenv(_name, raising=False)
    from core.providers.registry import PROVIDERS

    credential_environment_names = {
        "ANTHROPIC_API_KEY",
        "AZURE_OPENAI_API_KEY",
        "DEEPSEEK_API_KEY",
        "GEMINI_API_KEY",
        "GOOGLE_API_KEY",
        "GROQ_API_KEY",
        "OPENAI_API_KEY",
        "OPENROUTER_API_KEY",
        *(provider.env_key for provider in PROVIDERS if provider.env_key),
    }
    for name in credential_environment_names:
        monkeypatch.delenv(name, raising=False)
    # The repository's deepcode_config.json references this variable; a
    # placeholder lets tests exercise config-backed code without real keys.
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-placeholder")
    # A developer's own command policy would decide commands in tests.
    monkeypatch.delenv("DEEPCODE_EXEC_POLICY", raising=False)
    # And their prompt cue would add a section to every built system prompt.
    monkeypatch.delenv("DEEPCODE_PROMPT_CUE", raising=False)
    import core.compat.runtime as runtime_module
    import core.sessions.store as store_module
    from core import private_storage

    monkeypatch.setattr(store_module, "_DEFAULT_STORE", None)
    monkeypatch.setattr(runtime_module, "_runtime", None)
    # One test's abandoned icacls spawn must not silently switch ACL hardening
    # off for the tests after it.
    monkeypatch.setattr(private_storage, "_sweep_retry_after", 0.0)
    yield


@pytest.fixture
def plain_shell(monkeypatch):
    """Open terminals in /bin/sh rather than the developer's login shell.

    An interactive login shell runs its rc files first (a conda hook alone
    takes seconds, far longer on a loaded machine), which used up the few
    seconds PTY tests allow for output from the command they type into it.
    """
    monkeypatch.setenv("SHELL", "/bin/sh")


@pytest.fixture
def shared_cli_service(monkeypatch):
    """Real HTTP/WS host in a test thread, so patched model providers stay local."""
    import asyncio
    import threading

    from core.application.agent_adapter import ConfiguredAgentSessionFactory
    from core.harness.permissions import PermissionMode
    from tests.app_server.support import control_server
    from tests.app_server.test_native_client import publish

    loop = asyncio.new_event_loop()
    thread = threading.Thread(target=loop.run_forever, daemon=True)
    thread.start()
    contexts = []
    lock = threading.Lock()

    async def open_host(files):
        context = control_server(
            files.database.parent,
            database_name=files.database.name,
            session_factory=ConfiguredAgentSessionFactory(
                default_permission_mode=PermissionMode.DEFAULT, streaming=False
            ),
        )
        control, _ = await context.__aenter__()
        published, lease = publish(control)
        contexts.append((context, published, lease))
        return await control.status()

    def start(files, **_kwargs):
        with lock:
            if not files.running():
                return asyncio.run_coroutine_threadsafe(open_host(files), loop).result(
                    20
                )

    monkeypatch.setattr("cli.service_cli.start_service", start)
    yield

    async def cleanup():
        for context, files, lease in reversed(contexts):
            try:
                await context.__aexit__(None, None, None)
            finally:
                files.clear()
                lease.close()

    try:
        asyncio.run_coroutine_threadsafe(cleanup(), loop).result(30)
    finally:
        loop.call_soon_threadsafe(loop.stop)
        thread.join(5)
        loop.close()
