"""PowerShell exit-code semantics and the host-shell tool."""

from __future__ import annotations

import shutil

import pytest

from core.harness.tools.powershell import PowerShellTool, host_shell
from core.harness.tools.powershell_semantics import describe_exit, primary_command


def test_grep_one_is_no_match_not_failure():
    verdict = describe_exit("grep foo file.txt", 1)
    assert verdict.is_error is False
    assert verdict.message == "No matches found"

    assert describe_exit("grep foo file.txt", 2).is_error is True
    assert describe_exit("grep foo file.txt", 0).is_error is False


def test_rg_and_findstr_share_the_grep_reading():
    assert describe_exit("rg pattern .", 1).is_error is False
    assert describe_exit("findstr /s pattern *.txt", 1).is_error is False
    assert describe_exit("rg pattern .", 3).is_error is True


@pytest.mark.parametrize(
    ("code", "is_error"),
    [
        (0, False),
        (1, False),
        (2, False),
        (3, False),
        (4, False),
        (7, False),
        (8, True),
        (16, True),
    ],
)
def test_robocopy_is_a_bitfield(code, is_error):
    assert describe_exit("robocopy src dst /MIR", code).is_error is is_error


def test_robocopy_success_message_distinguishes_copied_from_in_sync():
    assert "already in sync" in describe_exit("robocopy a b", 0).message
    assert "copied successfully" in describe_exit("robocopy a b", 1).message
    assert "no errors" in describe_exit("robocopy a b", 2).message


def test_unknown_command_keeps_the_default_reading():
    verdict = describe_exit("mytool --check", 3)
    assert verdict.is_error is True
    assert "exit code 3" in verdict.message


def test_the_last_pipeline_segment_decides():
    assert primary_command("Get-Content x | Select-String foo") == "select-string"
    assert primary_command("foo; bar") == "bar"
    assert primary_command('& "C:\\bin\\rg.exe" pattern') == "rg"
    assert primary_command("") == ""


def test_host_shell_prefers_pwsh(monkeypatch):
    def fake_which(name):
        return {"pwsh": "/usr/bin/pwsh", "powershell": "/usr/bin/powershell"}.get(name)

    monkeypatch.setattr(shutil, "which", fake_which)
    shell = host_shell()
    assert shell is not None
    assert shell[0].endswith("pwsh")
    assert "-NonInteractive" in shell


def test_host_shell_is_none_without_one(monkeypatch):
    monkeypatch.setattr(shutil, "which", lambda name: None)
    assert host_shell() is None


@pytest.mark.asyncio
async def test_missing_shell_is_an_actionable_error(tmp_path):
    tool = PowerShellTool(str(tmp_path), shell=None)
    result = str(await tool.execute(command="Get-Location"))
    assert "not installed" in result
    assert "bash" in result


@pytest.mark.asyncio
async def test_read_only_workspace_uses_the_write_fence(tmp_path, monkeypatch):
    import core.harness.tools.powershell as ps

    captured: dict[str, object] = {}

    class Wrapped:
        argv = ["WRAPPED", "--", "pwsh", "-EncodedCommand", "AB=="]
        extra_env: dict[str, str] = {}

        def cleanup(self) -> None:
            captured["cleaned"] = True

    class FakeProcess:
        returncode = 0

        async def communicate(self):
            return b"read-only-ok", None

    def fake_build(**kwargs):
        captured["build"] = kwargs
        return Wrapped()

    async def fake_start(*args, **kwargs):
        return FakeProcess()

    monkeypatch.setattr(ps, "build_exec_command", fake_build)
    monkeypatch.setattr(ps, "start_process_group", fake_start)
    tool = PowerShellTool(
        str(tmp_path),
        shell=("pwsh", "-NoProfile", "-Command"),
        read_only_workspace=True,
    )
    result = await tool.execute(command="Get-Location")

    assert "read-only-ok" in str(result)
    build = captured["build"]
    assert build["read_only"] is True
    assert build["allow_network"] is False
    assert captured["cleaned"] is True


@pytest.mark.asyncio
async def test_read_only_workspace_fails_closed_without_a_fence(tmp_path, monkeypatch):
    import core.harness.tools.powershell as ps

    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/pwsh")

    def _boom(*args, **kwargs):
        raise AssertionError("unfenced read-only command must not spawn")

    monkeypatch.setattr(ps, "start_process_group", _boom)
    monkeypatch.setattr(
        "core.harness.sandbox.fences_writes", lambda backend=None: False
    )
    tool = PowerShellTool(str(tmp_path), read_only_workspace=True)
    result = str(await tool.execute(command="Set-Content x 1"))
    assert "Error" in result
    assert "read-only" in result
    assert "no active sandbox" in result


@pytest.mark.asyncio
async def test_empty_command_is_rejected(tmp_path):
    tool = PowerShellTool(str(tmp_path), shell=("pwsh",))
    assert "required" in str(await tool.execute(command="  "))


requires_powershell = pytest.mark.skipif(
    host_shell() is None, reason="no PowerShell host installed"
)


@requires_powershell
@pytest.mark.asyncio
async def test_runs_a_script_and_reports_output(tmp_path):
    tool = PowerShellTool(str(tmp_path))
    result = await tool.execute(command="Write-Output 'hello from ps'")

    assert "hello from ps" in str(result)
    assert "exit 0" in str(result)
    assert not getattr(result, "is_error", False)


@requires_powershell
@pytest.mark.asyncio
async def test_non_zero_exit_is_marked_as_an_error(tmp_path):
    tool = PowerShellTool(str(tmp_path))
    result = await tool.execute(command="exit 3")

    assert "exit 3" in str(result)
    assert getattr(result, "is_error", False) is True


@requires_powershell
@pytest.mark.asyncio
async def test_output_is_capped(tmp_path):
    tool = PowerShellTool(str(tmp_path))
    result = await tool.execute(command="'x' * 40000")

    assert "truncated" in str(result)


def test_script_argv_encodes_the_script_as_one_token():
    from core.harness.tools.powershell import encode_script, script_argv

    shell = ("pwsh", "-NoProfile", "-NonInteractive", "-ExecutionPolicy",
             "Bypass", "-Command")
    script = 'Write-Output "a \\"quoted\\" b"; $x = \'中文\''
    argv = script_argv(shell, script)
    assert argv[:-2] == list(shell[:-1])
    assert argv[-2] == "-EncodedCommand"
    import base64

    decoded = base64.b64decode(argv[-1]).decode("utf-16-le")
    assert decoded == script


def test_script_argv_keeps_a_custom_prefix_convention():
    from core.harness.tools.powershell import script_argv

    assert script_argv(("mypwsh", "run"), "Get-Date") == ["mypwsh", "run", "Get-Date"]


@pytest.mark.asyncio
async def test_command_runs_through_the_wrapped_argv(tmp_path, monkeypatch):
    from core.harness.tools import powershell as ps

    captured: dict[str, object] = {}

    class Wrapped:
        argv = ["WRAPPED", "--", "pwsh", "-EncodedCommand", "AB=="]
        extra_env = {"HTTPS_PROXY": "http://127.0.0.1:9"}

        def cleanup(self) -> None:
            captured["cleaned"] = True

    class FakeProcess:
        returncode = 0

        async def communicate(self):
            return b"wrapped-ok", None

    def fake_build(**kwargs):
        captured["build"] = kwargs
        return Wrapped()

    async def fake_start(*args, **kwargs):
        captured["start"] = (args, kwargs)
        return FakeProcess()

    monkeypatch.setattr(ps, "build_exec_command", fake_build)
    monkeypatch.setattr(ps, "start_process_group", fake_start)
    script = 'Write-Output "a \\"quoted\\" b"'
    tool = ps.PowerShellTool(
        str(tmp_path),
        shell=("pwsh", "-NoProfile", "-Command"),
        sandbox_enabled=True,
    )
    result = await tool.execute(command=script)

    assert "wrapped-ok" in str(result)
    build = captured["build"]
    assert build["enabled"] is True
    assert build["argv"][-2:] == ["-EncodedCommand", ps.encode_script(script)]
    args, kwargs = captured["start"]
    assert args == tuple(Wrapped.argv)
    assert kwargs["env"]["HTTPS_PROXY"] == "http://127.0.0.1:9"
    assert captured["cleaned"] is True


@pytest.mark.asyncio
async def test_destructive_command_is_blocked_before_spawn(tmp_path, monkeypatch):
    import core.harness.tools.powershell as ps

    def _boom(*args, **kwargs):
        raise AssertionError("the screened command must not reach the host")

    monkeypatch.setattr(ps, "build_exec_command", _boom)
    monkeypatch.setattr(ps, "start_process_group", _boom)
    tool = PowerShellTool(str(tmp_path), shell=("pwsh",))
    result = str(
        await tool.execute(command="Remove-Item -Recurse -Force C:\\temp\\x")
    )
    assert "policy screen" in result
