"""Process self-hardening: env stripping, platform flow, fail-closed exits."""

from __future__ import annotations

import pytest

from core.harness import process_hardening as hardening
from core.harness.process_hardening import (
    HARDENING_ENV_VAR,
    ProcessHardeningError,
    hardening_enabled,
    pre_main_hardening,
    remove_env_vars_with_prefix,
)


def test_hardening_enabled_defaults_on_and_accepts_opt_out(monkeypatch) -> None:
    monkeypatch.delenv(HARDENING_ENV_VAR, raising=False)
    assert hardening_enabled() is True
    for value in ("0", "false", "OFF", " no "):
        monkeypatch.setenv(HARDENING_ENV_VAR, value)
        assert hardening_enabled() is False, value
    monkeypatch.setenv(HARDENING_ENV_VAR, "1")
    assert hardening_enabled() is True


def test_remove_env_vars_with_prefix_is_exact_and_returns_names() -> None:
    environ = {
        "LD_PRELOAD": "evil.so",
        "LD_LIBRARY_PATH": "/tmp/evil",
        "ld_lowercase": "kept",
        "PATH": "/usr/bin",
        "DYLD_FOO": "bar",
    }
    removed = remove_env_vars_with_prefix("LD_", environ)
    assert removed == ["LD_PRELOAD", "LD_LIBRARY_PATH"]
    assert "LD_PRELOAD" not in environ and "LD_LIBRARY_PATH" not in environ
    assert environ["PATH"] == "/usr/bin"
    assert environ["ld_lowercase"] == "kept"
    assert environ["DYLD_FOO"] == "bar"


def test_windows_and_unknown_platforms_are_a_noop(monkeypatch) -> None:
    monkeypatch.delenv(HARDENING_ENV_VAR, raising=False)
    for platform_name in ("win32", "plan9"):
        report = pre_main_hardening(
            platform_name=platform_name, exit_on_failure=False, environ={}
        )
        assert report.enabled is True
        assert report.applied == []
        assert any("no-op" in note for note in report.notes)


def test_opt_out_skips_every_step(monkeypatch) -> None:
    monkeypatch.setenv(HARDENING_ENV_VAR, "0")
    called: list[str] = []
    monkeypatch.setattr(
        hardening, "disable_process_dumping", lambda: called.append("prctl")
    )
    monkeypatch.setattr(
        hardening,
        "set_core_file_size_limit_to_zero",
        lambda: called.append("rlimit"),
    )
    report = pre_main_hardening(
        platform_name="linux", exit_on_failure=False, environ={"LD_PRELOAD": "x"}
    )
    assert report.enabled is False
    assert report.applied == []
    assert called == []


def test_linux_applies_prctl_core_limit_and_strips_ld_vars(monkeypatch) -> None:
    monkeypatch.delenv(HARDENING_ENV_VAR, raising=False)
    called: list[str] = []
    monkeypatch.setattr(
        hardening, "disable_process_dumping", lambda: called.append("prctl")
    )
    monkeypatch.setattr(
        hardening,
        "set_core_file_size_limit_to_zero",
        lambda: called.append("rlimit"),
    )
    environ = {"LD_PRELOAD": "evil.so", "LD_AUDIT": "a.so", "PATH": "/bin"}
    report = pre_main_hardening(
        platform_name="linux", exit_on_failure=False, environ=environ
    )
    assert called == ["prctl", "rlimit"]
    assert report.applied == [
        "disable_process_dumping",
        "core_file_size_limit_zero",
        "strip_LD_*",
    ]
    assert report.removed_env == ["LD_PRELOAD", "LD_AUDIT"]
    assert environ == {"PATH": "/bin"}


def test_macos_denies_ptrace_and_strips_dyld_vars(monkeypatch) -> None:
    monkeypatch.delenv(HARDENING_ENV_VAR, raising=False)
    called: list[str] = []
    monkeypatch.setattr(
        hardening, "deny_ptrace_attach", lambda: called.append("ptrace")
    )
    monkeypatch.setattr(
        hardening,
        "set_core_file_size_limit_to_zero",
        lambda: called.append("rlimit"),
    )
    environ = {
        "DYLD_INSERT_LIBRARIES": "evil.dylib",
        "DYLD_FRAMEWORK_PATH": "/tmp",
        "LD_PRELOAD": "ignored-on-macos",
        "HOME": "/Users/x",
    }
    report = pre_main_hardening(
        platform_name="darwin", exit_on_failure=False, environ=environ
    )
    assert called == ["ptrace", "rlimit"]
    assert report.removed_env == ["DYLD_INSERT_LIBRARIES", "DYLD_FRAMEWORK_PATH"]
    assert "LD_PRELOAD" in environ and environ["HOME"] == "/Users/x"


def test_bsd_applies_core_limit_and_strips_ld_vars(monkeypatch) -> None:
    monkeypatch.delenv(HARDENING_ENV_VAR, raising=False)
    monkeypatch.setattr(
        hardening, "set_core_file_size_limit_to_zero", lambda: None
    )
    environ = {"LD_LIBRARY_PATH": "/tmp"}
    report = pre_main_hardening(
        platform_name="freebsd13", exit_on_failure=False, environ=environ
    )
    assert "core_file_size_limit_zero" in report.applied
    assert report.removed_env == ["LD_LIBRARY_PATH"]


def test_failure_is_fatal_with_the_codex_exit_code(monkeypatch, capsys) -> None:
    monkeypatch.delenv(HARDENING_ENV_VAR, raising=False)

    def explode() -> None:
        raise ProcessHardeningError("prctl failed", exit_code=5)

    monkeypatch.setattr(hardening, "disable_process_dumping", explode)
    with pytest.raises(ProcessHardeningError) as caught:
        pre_main_hardening(
            platform_name="linux", exit_on_failure=False, environ={}
        )
    assert caught.value.exit_code == 5

    with pytest.raises(SystemExit) as exited:
        pre_main_hardening(
            platform_name="linux", exit_on_failure=True, environ={}
        )
    assert exited.value.code == 5
    assert "ERROR: prctl failed" in capsys.readouterr().err


def test_core_limit_failure_uses_exit_code_7(monkeypatch) -> None:
    monkeypatch.delenv(HARDENING_ENV_VAR, raising=False)

    def explode() -> None:
        raise ProcessHardeningError("rlimit failed", exit_code=7)

    monkeypatch.setattr(hardening, "disable_process_dumping", lambda: None)
    monkeypatch.setattr(hardening, "set_core_file_size_limit_to_zero", explode)
    with pytest.raises(ProcessHardeningError) as caught:
        pre_main_hardening(
            platform_name="linux", exit_on_failure=False, environ={}
        )
    assert caught.value.exit_code == 7


def test_cli_entry_calls_pre_main_hardening() -> None:
    import inspect

    import deepcode

    source = inspect.getsource(deepcode.main)
    assert "pre_main_hardening()" in source
    assert source.index("pre_main_hardening()") < source.index("_bootstrap_logging()")
