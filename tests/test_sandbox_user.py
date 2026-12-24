"""Tests for the Windows sandbox-user backend.

The privileged half (account creation, ACLs, the logon) is exercised by
``deepcode sandbox-user setup`` itself through its smoke test; these tests
cover everything that must be right *before* elevation: the environment the
sandbox user receives, DPAPI at rest, state/readiness gating, backend
selection and wrapping, the relay contract, and the CLI's refusal paths.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import core.harness.sandbox as sandbox  # noqa: E402
import core.harness.sandbox_user as su  # noqa: E402

ON_WINDOWS = os.name == "nt"


def test_build_env_is_clean_and_profile_scoped(tmp_path):
    host = {
        "SystemRoot": r"C:\Windows",
        "ComSpec": r"C:\Windows\system32\cmd.exe",
        "COMPUTERNAME": "BOX",
        "PATH": r"C:\Users\Someone\bin",
        "HTTPS_PROXY": "http://127.0.0.1:9",
        "OPENAI_API_KEY": "sk-should-not-appear",
        "PYTHONPATH": r"C:\deepcode",
        "USERPROFILE": r"C:\Users\Someone",
    }
    env = su.build_env(
        r"C:\Users\DeepCodeSandbox",
        username="DeepCodeSandbox",
        host_env=host,
        machine_path=r"C:\Windows\system32;C:\Windows",
    )
    assert env["USERNAME"] == "DeepCodeSandbox"
    assert env["USERPROFILE"] == r"C:\Users\DeepCodeSandbox"
    assert env["HOME"] == r"C:\Users\DeepCodeSandbox"
    assert env["TEMP"] == r"C:\Users\DeepCodeSandbox\AppData\Local\Temp"
    assert env["PATH"] == r"C:\Windows\system32;C:\Windows"
    assert env["HTTPS_PROXY"] == "http://127.0.0.1:9"
    assert "OPENAI_API_KEY" not in env
    assert "PYTHONPATH" not in env
    assert env["USERPROFILE"] != host["USERPROFILE"]


def test_build_env_matches_uppercased_windows_keys():
    # os.environ on Windows lists names upper-cased; a plain dict is
    # case-sensitive, so the kept machine facts used to vanish silently.
    host = {
        "SYSTEMROOT": r"C:\Windows",
        "COMSPEC": r"C:\Windows\system32\cmd.exe",
        "WINDIR": r"C:\Windows",
        "COMPUTERNAME": "BOX",
        "HTTP_PROXY": "http://127.0.0.1:9",
    }
    env = su.build_env(
        r"C:\Users\S",
        username="S",
        host_env=host,
        machine_path=r"C:\Windows\system32",
    )
    assert env["SystemRoot"] == r"C:\Windows"
    assert env["ComSpec"] == r"C:\Windows\system32\cmd.exe"
    assert env["windir"] == r"C:\Windows"
    assert env["USERDOMAIN"] == "BOX"
    assert env["HTTP_PROXY"] == "http://127.0.0.1:9"


def test_build_env_appends_operator_path(monkeypatch):
    monkeypatch.setenv(su.USER_PATH_ENV, r"C:\Tools\bin")
    env = su.build_env(
        r"C:\Users\S",
        username="S",
        host_env={"SystemRoot": r"C:\Windows"},
        machine_path=r"C:\Windows\system32",
    )
    assert env["PATH"].split(os.pathsep) == [r"C:\Windows\system32", r"C:\Tools\bin"]


def test_environment_block_sorted_and_double_nul():
    block = su.encode_environment_block({"b": "2", "A": "1", "bad=key": "x"})
    text = block.decode("utf-16-le")
    assert text == "A=1\0b=2\0\0"
    assert block.endswith(b"\0\0")


def test_valid_username_rejects_unsafe_names():
    assert su.valid_username("DeepCodeSandbox")
    assert su.valid_username("dc-sandbox_1")
    assert not su.valid_username("")
    assert not su.valid_username("-nope")
    assert not su.valid_username("has space")
    assert not su.valid_username("trailing.")
    assert not su.valid_username("x" * 21)


def test_state_readiness_requires_ready_flag_and_credential(monkeypatch, tmp_path):
    state = tmp_path / "state.json"
    credential = tmp_path / "cred.enc"
    monkeypatch.setattr(su, "state_path", lambda: state)
    monkeypatch.setattr(su, "credential_path", lambda: credential)
    if not ON_WINDOWS:
        monkeypatch.setattr(su, "is_windows", lambda: True)
    state.write_text(json.dumps({"username": "S", "ready": False}), encoding="utf-8")
    credential.write_bytes(b"blob")
    assert su.sandbox_user_ready() is False
    state.write_text(json.dumps({"username": "S", "ready": True}), encoding="utf-8")
    assert su.sandbox_user_ready() is True
    credential.unlink()
    assert su.sandbox_user_ready() is False


def test_status_never_decrypts_or_exposes_secret(monkeypatch, tmp_path):
    state = tmp_path / "state.json"
    credential = tmp_path / "cred.enc"
    monkeypatch.setattr(su, "state_path", lambda: state)
    monkeypatch.setattr(su, "credential_path", lambda: credential)
    monkeypatch.setattr(su, "io_dir", lambda: tmp_path / "io")
    # The record is what this test is about; the SID lookup is a live Win32
    # call at test time, so stand in for "the account exists".
    monkeypatch.setattr(su, "lookup_sid", lambda name: "S-1-5-21-1-2-3-1001")
    state.write_text(
        json.dumps(
            {
                "username": "S",
                "sid": "S-1-5-21-1-2-3-1001",
                "profile": r"C:\Users\S",
                "ready": True,
                "smoke": {"stdout": True, "workspace_write": True, "fence": True},
                "worktree_roots": [r"C:\.deepcode.deepcode-worktrees"],
                "git": {"safe_directory": True, "identity": True, "detail": ""},
            }
        ),
        encoding="utf-8",
    )
    credential.write_bytes(b"encrypted-blob")
    status = su.sandbox_user_status()
    assert status["ready"] is True
    assert status["username"] == "S"
    assert status["worktree_roots"] == [r"C:\.deepcode.deepcode-worktrees"]
    assert status["git"]["safe_directory"] is True
    text = json.dumps(status)
    assert "password" not in text.lower()
    assert "encrypted-blob" not in text


def test_has_modify_grant_is_false_when_absent(tmp_path):
    import cli.sandbox_user_cli as cli

    if not ON_WINDOWS:
        pytest.skip("icacls is Windows-only")
    assert (
        cli._has_modify_grant(
            str(tmp_path), "S-1-5-21-1-2-3-1006", "NobodySandboxAccount"
        )
        is False
    )


def test_extend_path_with_interpreter(tmp_path):
    base = r"C:\Windows\system32"
    # A bare command name must not inject the cwd into PATH.
    assert su.extend_path_with_interpreter(base, "cmd.exe") == base
    # An absolute interpreter path contributes its own directory, once.
    exe = tmp_path / "bash.exe"
    exe.write_bytes(b"")
    extended = su.extend_path_with_interpreter(base, str(exe))
    assert extended.split(os.pathsep)[0] == str(tmp_path)
    again = su.extend_path_with_interpreter(extended, str(exe))
    assert again == extended


def test_interpreter_roots_exclude_the_venv():
    import cli.sandbox_user_cli as cli

    for root in cli._interpreter_roots():
        assert root.is_dir()
        assert root != Path(sys.prefix)


def test_modules_store_dir_reads_json_and_yaml(tmp_path):
    import cli.sandbox_user_cli as cli

    store = tmp_path / "store"
    store.mkdir()
    manifests = tmp_path / "manifests"
    manifests.mkdir()
    modern = manifests / "modern.yaml"
    modern.write_text(json.dumps({"storeDir": str(store)}), encoding="utf-8")
    assert cli._modules_store_dir(modern) == store
    legacy = manifests / "legacy.yaml"
    legacy.write_text(
        "packageManager: 'pnpm@9'\nstoreDir: '"
        + str(store).replace("'", "''")
        + "'\n",
        encoding="utf-8",
    )
    assert cli._modules_store_dir(legacy) == store
    missing = manifests / "missing.yaml"
    missing.write_text(
        json.dumps({"storeDir": str(tmp_path / "not-there")}), encoding="utf-8"
    )
    assert cli._modules_store_dir(missing) is None


def test_pnpm_store_roots_discovers_nested_projects(tmp_path, monkeypatch):
    import cli.sandbox_user_cli as cli

    store = tmp_path / "store"
    store.mkdir()
    workspace = tmp_path / "ws"
    nested_modules = workspace / "packages" / "web" / "node_modules"
    nested_modules.mkdir(parents=True)
    (nested_modules / ".modules.yaml").write_text(
        json.dumps({"storeDir": str(store)}), encoding="utf-8"
    )
    # A manifest inside node_modules must not be scanned (pruned).
    pruned = workspace / "node_modules" / "inner" / "node_modules"
    pruned.mkdir(parents=True)
    (pruned / ".modules.yaml").write_text(
        json.dumps({"storeDir": str(tmp_path / "ignored-store")}),
        encoding="utf-8",
    )
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "no-local-store"))
    roots = cli._pnpm_store_roots([str(workspace)])
    assert [path.resolve() for path in roots] == [store.resolve()]


def test_pnpm_store_roots_collapses_version_under_default_base(
    tmp_path, monkeypatch
):
    import cli.sandbox_user_cli as cli

    base = tmp_path / "pnpm-store"
    versioned = base / "v11"
    versioned.mkdir(parents=True)
    workspace = tmp_path / "ws"
    (workspace / "node_modules").mkdir(parents=True)
    (workspace / "node_modules" / ".modules.yaml").write_text(
        json.dumps({"storeDir": str(versioned)}), encoding="utf-8"
    )
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    roots = cli._pnpm_store_roots([str(workspace)])
    assert [path.resolve() for path in roots] == [base.resolve()]


def test_pnpm_store_probe_file_finds_versioned_store(tmp_path):
    import cli.sandbox_user_cli as cli

    base = tmp_path / "pnpm-store"
    bucket = base / "v11" / "files" / "00"
    bucket.mkdir(parents=True)
    store_file = bucket / "content"
    store_file.write_bytes(b"x")
    assert cli._pnpm_store_probe_file([base]) == store_file


def test_worktree_roots_match_the_managers():
    import cli.sandbox_user_cli as cli

    roots = [str(root) for root in cli._worktree_roots(r"C:\deepcode")]
    assert roots == [
        r"C:\.deepcode.deepcode-worktrees",
        r"C:\deepcode.worktrees",
    ]


@pytest.mark.skipif(not ON_WINDOWS, reason="DPAPI is Windows-only")
def test_credential_roundtrip(monkeypatch, tmp_path):
    monkeypatch.setattr(su, "credential_path", lambda: tmp_path / "cred.enc")
    su.write_credential("DeepCodeSandbox", "not-a-real-password")
    raw = (tmp_path / "cred.enc").read_bytes()
    assert b"not-a-real-password" not in raw  # DPAPI encrypted at rest
    credential = su.read_credential()
    assert credential == {
        "username": "DeepCodeSandbox",
        "password": "not-a-real-password",
    }


def test_backend_selection_degrades_when_not_ready(monkeypatch):
    monkeypatch.setenv("DEEPCODE_SANDBOX_BACKEND", "sandbox-user")
    monkeypatch.setattr(su, "sandbox_user_ready", lambda: False)
    assert sandbox.sandbox_backend() == "none"
    monkeypatch.setattr(su, "sandbox_user_ready", lambda: True)
    assert sandbox.sandbox_backend() == "sandbox-user"
    assert sandbox.fences_writes("sandbox-user") is True


def test_wrap_uses_the_user_launcher(monkeypatch):
    monkeypatch.setattr(sandbox, "sandbox_backend", lambda: "sandbox-user")
    wrapped = sandbox.wrap_argv_command(
        ["cmd.exe", "/c", "echo hi"],
        sandbox.SandboxPolicy(allow_network=True),
    )
    assert wrapped.backend == "sandbox-user"
    # ``script_command`` prefixes the interpreter; the ``--`` separator and
    # the inner argv must survive verbatim.
    assert wrapped.argv[:1] == [sys.executable]
    assert Path(wrapped.argv[1]).name == "windows_sandbox_user.py"
    assert wrapped.argv[2:] == ["--", "cmd.exe", "/c", "echo hi"]
    assert wrapped.proxy is None  # allow_network with no domain rules: no gate


def test_read_only_sandbox_user_requires_capability_state(monkeypatch, tmp_path):
    monkeypatch.setattr(sandbox, "sandbox_backend", lambda: "sandbox-user")
    monkeypatch.setattr(su, "read_state", lambda: {"ready": True})
    with pytest.raises(OSError, match="profile capability"):
        sandbox.build_exec_command(
            command="echo hi",
            workspace=str(tmp_path),
            read_only=True,
            allow_network=True,
            shell="bash",
        )


def test_read_only_sandbox_user_wraps_with_readonly_mode(monkeypatch, tmp_path):
    monkeypatch.setattr(sandbox, "sandbox_backend", lambda: "sandbox-user")
    profile_cap = "S-1-5-21-1-2-3-3001"
    monkeypatch.setattr(
        su,
        "read_state",
        lambda: {
            "ready": True,
            "sid": "S-1-5-21-1-2-3-1006",
            "profile_capability_sid": profile_cap,
        },
    )
    wrapped = sandbox.build_exec_command(
        command="echo hi",
        workspace=str(tmp_path),
        read_only=True,
        allow_network=True,
        shell="bash",
    )
    assert wrapped.backend == "sandbox-user"
    assert wrapped.extra_env["DEEPCODE_SANDBOX_MODE"] == "readonly"
    assert wrapped.argv[-3:] == ["bash", "-c", "echo hi"]


def test_read_only_sandbox_user_uses_isolated_bash_mirror(
    monkeypatch, tmp_path
):
    profile_cap = "S-1-5-21-1-2-3-3001"
    mirror_bash = tmp_path / "git-bash-ro" / "bin" / "bash.exe"
    mirror_bash.parent.mkdir(parents=True)
    mirror_bash.write_bytes(b"")
    monkeypatch.setattr(sandbox, "sandbox_backend", lambda: "sandbox-user")
    monkeypatch.setattr(
        su,
        "read_state",
        lambda: {
            "ready": True,
            "sid": "S-1-5-21-1-2-3-1006",
            "profile_capability_sid": profile_cap,
            "read_only_bash": str(mirror_bash),
        },
    )
    wrapped = sandbox.build_exec_command(
        command="echo hi",
        workspace=str(tmp_path),
        read_only=True,
        allow_network=True,
    )
    assert wrapped.argv[-3:] == [str(mirror_bash), "-c", "echo hi"]

    # An explicit shell is part of the argv contract and is never rewritten.
    explicit = sandbox.build_exec_command(
        command="echo hi",
        workspace=str(tmp_path),
        read_only=True,
        allow_network=True,
        shell="bash",
    )
    assert explicit.argv[-3:] == ["bash", "-c", "echo hi"]

    # A stale mirror path falls back to the normal shell.
    monkeypatch.setattr(
        su,
        "read_state",
        lambda: {
            "ready": True,
            "sid": "S-1-5-21-1-2-3-1006",
            "profile_capability_sid": profile_cap,
            "read_only_bash": str(tmp_path / "missing" / "bash.exe"),
        },
    )
    fallback = sandbox.build_exec_command(
        command="echo hi",
        workspace=str(tmp_path),
        read_only=True,
        allow_network=True,
    )
    assert fallback.argv[-3] != str(tmp_path / "missing" / "bash.exe")
    assert fallback.argv[-2:] == ["-c", "echo hi"]


def test_restricted_token_sids_and_capability_sid_format():
    account_sid = "S-1-5-21-1-2-3-1006"
    profile_cap = "S-1-5-21-1-2-3-4003"
    state = {
        "sid": account_sid,
        "workspaces": [r"C:\work\ws"],
        "profile_capability_sid": profile_cap,
    }
    # Read-only keeps the account SID (Cygwin signal pipe names it) and the
    # profile capability; the write fence comes from the Low integrity level.
    assert su.restricted_token_sids(state, read_only=True) == [
        account_sid,
        profile_cap,
    ]
    assert su.restricted_token_sids(state) == [
        account_sid,
        "S-1-5-11",
        profile_cap,
    ]
    assert su.restricted_token_sids({}) is None
    assert su.restricted_token_sids(dict(state, profile_capability_sid="bad")) is None
    assert su.restricted_token_sids(dict(state, profile_capability_sid="bad"), read_only=True) is None
    assert su.restricted_token_sids(dict(state, sid="bad")) is None
    assert su.restricted_token_sids(dict(state, sid="bad"), read_only=True) is None
    generated = su.new_capability_sid()
    assert su.valid_sid(generated)
    assert generated.startswith("S-1-5-21-")
    assert generated != su.new_capability_sid()
    assert su.READ_ONLY_INTEGRITY_SID == "S-1-16-4096"


@pytest.mark.skipif(not ON_WINDOWS, reason="the launcher is Windows-only")
def test_launcher_spec_carries_profile_capability_for_cygwin_objects(tmp_path):
    import core.harness.windows_sandbox_user as wsu

    cap = "S-1-5-21-1-2-3-4003"
    kwargs = {
        "argv": ["bash"],
        "cwd": str(tmp_path),
        "environment": {},
        "output_path": tmp_path / "out.txt",
        "status_path": tmp_path / "status.json",
    }
    spec = wsu._build_spec(
        **kwargs, restricted_sids=[cap], capability_sid=cap
    )
    assert spec["restricted_sids"] == [cap]
    assert spec["capability_sid"] == cap

    legacy = wsu._build_spec(
        **kwargs, restricted_sids=None, capability_sid=cap
    )
    assert "restricted_sids" not in legacy
    assert "capability_sid" not in legacy

    missing = wsu._build_spec(
        **kwargs, restricted_sids=[cap], capability_sid=None
    )
    assert "capability_sid" not in missing

    low = wsu._build_spec(
        **kwargs,
        restricted_sids=[cap],
        capability_sid=cap,
        integrity_sid=su.READ_ONLY_INTEGRITY_SID,
    )
    assert low["integrity_sid"] == su.READ_ONLY_INTEGRITY_SID
    assert "integrity_sid" not in spec


def test_relay_executes_and_reports(monkeypatch, tmp_path):
    spec = tmp_path / "spec.json"
    out = tmp_path / "out.txt"
    status = tmp_path / "status.json"
    spec.write_text(
        json.dumps(
            {
                "argv": [
                    sys.executable,
                    "-c",
                    "import sys; print('relay-out'); print('relay-err', file=sys.stderr); "
                    "sys.exit(7)",
                ],
                "cwd": str(tmp_path),
                "env": {"SystemRoot": os.environ.get("SystemRoot", r"C:\Windows")},
                "out": str(out),
                "status": str(status),
            }
        ),
        encoding="utf-8",
    )
    relay = ROOT / "core" / "harness" / "sandbox_user_relay.py"
    completed = subprocess.run(
        [sys.executable, str(relay), str(spec)], capture_output=True, timeout=60
    )
    assert completed.returncode == 0
    assert "relay-out" in out.read_text(encoding="utf-8")
    assert "relay-err" in out.read_text(encoding="utf-8")
    assert json.loads(status.read_text(encoding="utf-8"))["exit"] == 7


def test_relay_preserves_argument_boundaries(tmp_path):
    spec = tmp_path / "spec.json"
    out = tmp_path / "out.txt"
    status = tmp_path / "status.json"
    tricky = 'a b "q" c:\\x\\'
    spec.write_text(
        json.dumps(
            {
                "argv": [
                    sys.executable,
                    "-c",
                    "import sys; print(repr(sys.argv[1]))",
                    tricky,
                ],
                "cwd": str(tmp_path),
                "env": {"SystemRoot": os.environ.get("SystemRoot", r"C:\Windows")},
                "out": str(out),
                "status": str(status),
            }
        ),
        encoding="utf-8",
    )
    relay = ROOT / "core" / "harness" / "sandbox_user_relay.py"
    subprocess.run(
        [sys.executable, str(relay), str(spec)], capture_output=True, timeout=60
    )
    assert out.read_text(encoding="utf-8").strip() == repr(tricky)


def test_setup_refuses_without_elevation(monkeypatch, tmp_path, capsys):
    import cli.sandbox_user_cli as cli

    monkeypatch.setattr(cli, "is_admin", lambda: False)
    code = cli.run(["setup", "-C", str(tmp_path)])
    assert code == 2
    assert "Administrator" in capsys.readouterr().err


@pytest.mark.skipif(not ON_WINDOWS, reason="the logon API is Windows-only")
def test_launcher_binds_logon_api(tmp_path, capsys):
    # CreateProcessWithLogonW lives in advapi32, not kernel32; binding it via
    # kernel32 raised AttributeError and broke every smoke test. A bogus
    # account exercises the binding and the failure path without logging on.
    import core.harness.windows_sandbox_user as wsu

    result = wsu._launch(
        username="DeepCodeNoSuchAccount",
        password="not-a-real-password",
        command_line="cmd.exe /c exit 0",
        environment={"SystemRoot": os.environ.get("SystemRoot", r"C:\Windows")},
        cwd=str(tmp_path),
    )
    assert result is None
    err = capsys.readouterr().err
    assert "deepcode-sandbox-user" in err
    assert "failed (1326)" in err


def test_launcher_readonly_fails_closed_without_capability_state(
    monkeypatch, tmp_path
):
    if os.name != "nt":
        pytest.skip("the launcher is Windows-only")
    program_data = tmp_path / "pd"
    state_dir = program_data / "DeepCode" / "state"
    state_dir.mkdir(parents=True)
    (state_dir / "sandbox-user.state.json").write_text(
        json.dumps(
            {
                "username": "DeepCodeSandbox",
                "sid": "S-1-5-21-1-2-3-1006",
                "ready": True,
            }
        ),
        encoding="utf-8",
    )
    launcher = ROOT / "core" / "harness" / "windows_sandbox_user.py"
    completed = subprocess.run(
        [sys.executable, str(launcher), "--", "cmd.exe", "/c", "echo hi"],
        capture_output=True,
        timeout=60,
        cwd=str(tmp_path),
        env={
            **os.environ,
            "ProgramData": str(program_data),
            "LOCALAPPDATA": str(tmp_path),
            "DEEPCODE_SANDBOX_MODE": "readonly",
        },
    )
    assert completed.returncode == 126
    assert b"profile capability SID" in completed.stderr


def test_launcher_fails_closed_without_setup(monkeypatch, tmp_path):
    state = tmp_path / "state.json"
    monkeypatch.setattr(su, "state_path", lambda: state)
    launcher = ROOT / "core" / "harness" / "windows_sandbox_user.py"
    completed = subprocess.run(
        [sys.executable, str(launcher), "--", "cmd.exe", "/c", "echo hi"],
        capture_output=True,
        timeout=60,
        cwd=str(tmp_path),
        env={**os.environ, "LOCALAPPDATA": str(tmp_path)},
    )
    if os.name != "nt":
        pytest.skip("the launcher is Windows-only")
    assert completed.returncode == 126
    assert b"deepcode-sandbox-user" in completed.stderr
    assert os.listdir(tmp_path) == [] or not any(
        name.endswith(".spec.json") for name in os.listdir(tmp_path)
    )


def test_state_lives_in_programdata_not_localappdata(monkeypatch, tmp_path):
    monkeypatch.setenv("ProgramData", str(tmp_path / "pd"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "lad"))
    assert str(su.state_path()).startswith(str(tmp_path / "pd"))
    assert not str(su.state_path()).startswith(str(tmp_path / "lad"))
    assert su.legacy_state_path().parent == tmp_path / "lad" / "DeepCode"


def test_uninstall_state_validation_rejects_tampering(monkeypatch, tmp_path):
    monkeypatch.setenv("ProgramData", str(tmp_path / "pd"))
    good_sid = "S-1-5-21-1-2-3-1001"
    monkeypatch.setattr(su, "lookup_sid", lambda name: good_sid)
    good = {
        "username": "DeepCodeSandbox",
        "sid": good_sid,
        "workspaces": [str(tmp_path / "ws")],
        "worktree_roots": [str(tmp_path / "wt")],
        "runtime_roots": [str(tmp_path / "rt")],
        "pnpm_store_roots": [str(tmp_path / "pnpm-store")],
        "io_dir": str(su.io_dir()),
    }
    validated = su.validate_uninstall_state(good)
    assert validated["username"] == "DeepCodeSandbox"
    assert validated["sid"] == good_sid
    assert validated["pnpm_store_roots"] == [str(tmp_path / "pnpm-store")]

    bad_states = [
        dict(good, username="Administrator"),
        dict(good, sid="S-1-5-21-1-2-3-9999"),
        dict(good, sid="S-1-5-21-1'; Remove-Item C:\\"),
        dict(good, workspaces=[str(tmp_path)] + ["relative/path"]),
        dict(good, workspaces=[str(tmp_path / "ws"), "C:\\"]),
        dict(good, workspaces="not-a-list"),
        dict(good, pnpm_store_roots=["relative/path"]),
        dict(good, io_dir=str(tmp_path / "outside")),
        dict(good, profile_capability_sid="bad"),
        "not-a-mapping",
    ]
    for bad in bad_states:
        with pytest.raises(ValueError):
            su.validate_uninstall_state(bad)
    monkeypatch.setattr(su, "lookup_sid", lambda name: None)
    with pytest.raises(ValueError):
        su.validate_uninstall_state(good)


def test_safe_rmtree_path_confines_to_programdata_subtrees(monkeypatch, tmp_path):
    monkeypatch.setenv("ProgramData", str(tmp_path / "pd"))
    assert su.safe_rmtree_path(su.io_dir())
    assert su.safe_rmtree_path(su.program_data_dir() / "python")
    assert not su.safe_rmtree_path(su.program_data_dir())
    assert not su.safe_rmtree_path(tmp_path / "outside")
    assert not su.safe_rmtree_path(su.program_data_dir() / "other")


def test_uninstall_refuses_tampered_state_without_actions(
    monkeypatch, tmp_path, capsys
):
    import cli.sandbox_user_cli as cli

    state = tmp_path / "state.json"
    state.write_text(
        json.dumps(
            {
                "username": "Administrator",
                "sid": "S-1-5-21-1-500",
                "workspaces": [r"C:\Windows\System32"],
                "io_dir": str(tmp_path / "outside"),
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(su, "state_path", lambda: state)
    monkeypatch.setattr(su, "legacy_state_path", lambda: tmp_path / "legacy.json")
    monkeypatch.setattr(cli, "is_admin", lambda: True)
    monkeypatch.setattr(su, "lookup_sid", lambda name: "S-1-5-21-1-500")
    calls = []
    monkeypatch.setattr(cli, "_remove_firewall", lambda: calls.append("firewall"))
    monkeypatch.setattr(cli, "_icacls", lambda *a, **k: calls.append("icacls"))
    monkeypatch.setattr(cli, "_delete_user", lambda u: calls.append("delete"))
    monkeypatch.setattr(cli, "_remove_profile", lambda s: calls.append("profile"))
    monkeypatch.setattr(cli.shutil, "rmtree", lambda *a, **k: calls.append("rmtree"))

    assert cli.run(["uninstall"]) == 1
    assert calls == []
    assert capsys.readouterr().err


def test_remove_profile_passes_sid_as_literal_argument(monkeypatch):
    import cli.sandbox_user_cli as cli

    captured = {}

    def fake_run(argv, **kwargs):
        captured["argv"] = list(argv)
        script_path = Path(argv[argv.index("-File") + 1])
        captured["script"] = script_path.read_text(encoding="utf-8")
        return subprocess.CompletedProcess(argv, 0, b"", b"")

    monkeypatch.setattr(cli.subprocess, "run", fake_run)
    sid = "S-1-5-21-1-2-3-1001"
    cli._remove_profile(sid)
    assert captured["argv"][-1] == sid
    assert sid not in captured["script"]
    assert "$ProfileSid" in captured["script"]

def test_read_state_legacy_fallback_requires_valid_shape(monkeypatch, tmp_path):
    monkeypatch.setenv("ProgramData", str(tmp_path / "pd"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "lad"))
    legacy = su.legacy_state_path()
    legacy.parent.mkdir(parents=True, exist_ok=True)
    legacy.write_text(
        json.dumps(
            {
                "username": "Administrator",
                "sid": "S-1-5-21-1-500",
                "io_dir": str(tmp_path / "outside"),
            }
        ),
        encoding="utf-8",
    )
    assert su.read_state() is None
    legacy.write_text(
        json.dumps(
            {
                "username": "DeepCodeSandbox",
                "sid": "S-1-5-21-1-2-3-1001",
                "io_dir": str(su.io_dir()),
                "ready": True,
            }
        ),
        encoding="utf-8",
    )
    state = su.read_state()
    assert state is not None and state["username"] == "DeepCodeSandbox"


# ── Hardening helpers (network mode, control paths, job limits, IO ACL) ──


def test_job_limit_settings_defaults_and_env_overrides():
    assert su.job_limit_settings({}) == {
        "processes": su.DEFAULT_JOB_PROCESSES,
        "memory_mb": su.DEFAULT_JOB_MEMORY_MB,
        "cpu_seconds": su.DEFAULT_JOB_CPU_SECONDS,
    }
    assert su.job_limit_settings(
        {
            "DEEPCODE_SANDBOX_JOB_PROCESSES": "64",
            "DEEPCODE_SANDBOX_JOB_MEMORY_MB": "4096",
            "deepcode_sandbox_job_cpu_seconds": "120",
        }
    ) == {"processes": 64, "memory_mb": 4096, "cpu_seconds": 120}
    # 0 explicitly disables one limit; invalid / negative values fall back.
    assert su.job_limit_settings(
        {
            "DEEPCODE_SANDBOX_JOB_PROCESSES": "0",
            "DEEPCODE_SANDBOX_JOB_MEMORY_MB": "nope",
            "DEEPCODE_SANDBOX_JOB_CPU_SECONDS": "-5",
        }
    ) == {
        "processes": 0,
        "memory_mb": su.DEFAULT_JOB_MEMORY_MB,
        "cpu_seconds": su.DEFAULT_JOB_CPU_SECONDS,
    }


def test_job_object_limits_set_flags_values_and_units():
    import core.harness.windows_sandbox_user as wsu

    values = wsu.job_object_limits(
        {"processes": 64, "memory_mb": 4096, "cpu_seconds": 30}
    )
    assert values["flags"] & 0x2000  # KILL_ON_JOB_CLOSE always on
    assert values["flags"] & 0x0008  # ACTIVE_PROCESS
    assert values["flags"] & 0x0200  # JOB_MEMORY
    assert values["flags"] & 0x0004  # JOB_TIME
    assert values["active_process_limit"] == 64
    assert values["job_memory_limit"] == 4096 * 1024 * 1024
    assert values["per_job_user_time_limit"] == 30 * 10_000_000

    limits = wsu._JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
    wsu.apply_job_limits(limits, {"processes": 64, "memory_mb": 4096, "cpu_seconds": 30})
    assert limits.BasicLimitInformation.LimitFlags == values["flags"]
    assert limits.BasicLimitInformation.ActiveProcessLimit == 64
    assert limits.BasicLimitInformation.PerJobUserTimeLimit == 30 * 10_000_000
    assert limits.JobMemoryLimit == 4096 * 1024 * 1024

    disabled = wsu.job_object_limits(
        {"processes": 0, "memory_mb": 0, "cpu_seconds": 0}
    )
    assert disabled["flags"] == 0x2000
    assert disabled["active_process_limit"] == 0
    assert disabled["job_memory_limit"] == 0
    assert disabled["per_job_user_time_limit"] == 0


def test_acl_helpers_classify_grants_denies_and_broad_users():
    sid = "S-1-5-21-1-2-3-1006"
    name = "DeepCodeSandbox"
    modify = f"  {name}:(OI)(CI)(M)\n"
    read = f"  {name}:(OI)(CI)(RX)\n"
    assert su.acl_has_grant(modify, sid, name, require="modify")
    assert su.acl_has_grant(read, sid, name, require="read")
    assert not su.acl_has_grant(read, sid, name, require="modify")
    assert not su.acl_has_grant("  OTHER:(OI)(CI)(M)\n", sid, name)
    deny = f"  {name}:(DENY)(W,D,DC)\n"
    assert su.acl_has_deny(deny, sid, name)
    assert not su.acl_has_deny(modify, sid, name)
    # A longer principal whose name starts with the account name, on the line
    # icacls joins with the path, must not be attributed to the account.
    mixed = (
        r"C:\work HOST\DeepCodeSandboxWriters:(OI)(CI)(M)" + "\n"
        r"       HOST\DeepCodeSandbox:(OI)(CI)(RX)" + "\n"
    )
    assert not su.acl_has_grant(mixed, sid, name, require="modify")
    assert su.acl_has_grant(mixed, sid, name, require="read")
    assert su.acl_has_grant(
        mixed,
        "S-1-5-21-1-2-3-1007",
        "DeepCodeSandboxWriters",
        require="modify",
    )
    assert su.acl_has_low_integrity(
        "  Mandatory Label\\Low Mandatory Level:(OI)(CI)(NW)\n"
    )
    assert not su.acl_has_low_integrity("  DeepCodeSandbox:(OI)(CI)(M)\n")
    assert su.io_dir_acl_hardened(
        "C:\\io S-1-5-18:(OI)(CI)(F)\n"
        "     S-1-5-32-544:(OI)(CI)(F)\n"
        "     Raymond Ginger:(OI)(CI)(M)\n"
        "     DeepCodeSandbox:(OI)(CI)(M)\n"
    )
    assert not su.io_dir_acl_hardened(
        "C:\\io NT AUTHORITY\\SYSTEM:(OI)(CI)(F)\n"
        "     BUILTIN\\Users:(I)(OI)(CI)(RX)\n"
        "     DeepCodeSandbox:(OI)(CI)(M)\n"
    )
    assert not su.io_dir_acl_hardened("")
    cred_ok = (
        "  NT AUTHORITY\\SYSTEM:(F)\n"
        "  BUILTIN\\Administrators:(F)\n"
        "  Raymond Ginger:(F)\n"
    )
    assert su.credential_acl_hardened(cred_ok, sid, name)
    assert not su.credential_acl_hardened(
        cred_ok + f"  {name}:(RX)\n", sid, name
    )
    assert not su.credential_acl_hardened(
        cred_ok + "  CodexSandboxUsers:(I)(RX)\n", sid, name
    )
    assert not su.credential_acl_hardened(
        "  BUILTIN\\Users:(I)(RX)\n", sid, name
    )


def test_io_dir_acl_command_replaces_inheritance_and_grants(tmp_path):
    host = "S-1-5-21-1-2-3-1001"
    sandbox_sid = "S-1-5-21-1-2-3-1006"
    argv = su.io_dir_acl_command(str(tmp_path), host, sandbox_sid)
    assert "/inheritance:r" in argv
    assert f"*{host}:(OI)(CI)M" in argv
    assert f"*{sandbox_sid}:(OI)(CI)M" in argv
    assert "*S-1-5-18:(OI)(CI)F" in argv
    assert "*S-1-5-32-544:(OI)(CI)F" in argv


def test_protected_path_deny_command_matches_file_or_directory(tmp_path):
    sid = "S-1-5-21-1-2-3-1006"
    directory = tmp_path / "hooks"
    directory.mkdir()
    file_path = tmp_path / "config"
    file_path.write_text("[core]\n", encoding="utf-8")
    assert su.protected_path_deny_command(str(directory), sid)[-1] == (
        f"*{sid}:(OI)(CI)(WD,AD,WEA,WA,DC,DE)"
    )
    assert su.protected_path_deny_command(str(file_path), sid)[-1] == (
        f"*{sid}:(WD,AD,WEA,WA,DE)"
    )
    assert su.protected_path_remove_command(str(directory), sid)[-2:] == [
        "/remove:d",
        f"*{sid}",
    ]


def test_protected_control_paths_picks_only_control_plane(tmp_path):
    import cli.sandbox_user_cli as cli

    (tmp_path / ".git" / "hooks").mkdir(parents=True)
    (tmp_path / ".git" / "config").write_text("", encoding="utf-8")
    (tmp_path / ".mr").mkdir()
    (tmp_path / ".deepcode").mkdir()
    (tmp_path / ".claude").mkdir()
    (tmp_path / "src").mkdir()
    found = {str(path) for path in cli._protected_control_paths(str(tmp_path))}
    assert found == {
        str(tmp_path / ".git" / "hooks"),
        str(tmp_path / ".git" / "config"),
        str(tmp_path / ".mr"),
        str(tmp_path / ".deepcode"),
        str(tmp_path / ".claude"),
    }


def test_diagnostics_reports_drift_and_accepts_clean_state(monkeypatch, tmp_path):
    sid = "S-1-5-21-1-2-3-1006"
    username = "DeepCodeSandbox"
    state_file = tmp_path / "state.json"
    legacy_file = tmp_path / "legacy.json"
    monkeypatch.setattr(su, "state_path", lambda: state_file)
    monkeypatch.setattr(su, "legacy_state_path", lambda: legacy_file)
    monkeypatch.setattr(su, "lookup_sid", lambda name: sid)
    ws = str(tmp_path / "ws")
    wt = str(tmp_path / "wt")
    rt = str(tmp_path / "rt")
    pnpm = str(tmp_path / "pnpm")
    prot_dir = str(tmp_path / "prot-dir")
    prot_file = str(tmp_path / "prot-file")
    io = str(tmp_path / "io")
    profile = str(tmp_path / "profile")
    profile_cap = "S-1-5-21-1-2-3-2003"
    state = {
        "version": su.STATE_VERSION,
        "username": username,
        "sid": sid,
        "profile": profile,
        "ready": True,
        "workspaces": [ws],
        "worktree_roots": [wt],
        "runtime_roots": [rt],
        "pnpm_store_roots": [pnpm],
        "protected_paths": [prot_dir, prot_file],
        "io_dir": io,
        "profile_capability_sid": profile_cap,
        "network_mode": "offline",
        "firewall": "offline",
    }
    state_file.write_text(json.dumps(state), encoding="utf-8")
    acl = {
        ws: f"  {username}:(OI)(CI)(M)\n",
        wt: f"  {username}:(OI)(CI)(M)\n",
        rt: f"  {username}:(OI)(CI)(RX)\n",
        pnpm: f"  {username}:(OI)(CI)(RX)\n",
        prot_dir: f"  {username}:(DENY)(W,D,DC)\n",
        prot_file: f"  {username}:(DENY)(W,D)\n",
        profile: (
            "  Mandatory Label\\Low Mandatory Level:(OI)(CI)(NW)\n"
        ),
        io: (
            "  NT AUTHORITY\\SYSTEM:(OI)(CI)(F)\n"
            "  BUILTIN\\Administrators:(OI)(CI)(F)\n"
            "  Raymond Ginger:(OI)(CI)(M)\n"
            f"  {username}:(OI)(CI)(M)\n"
        ),
    }
    diag = su.sandbox_user_diagnostics(
        state,
        acl_reader=lambda path: acl.get(path, ""),
        firewall_checker=lambda value: True,
    )
    assert diag["ok"] is True
    assert diag["issues"] == []
    checks = diag["checks"]
    assert checks["protected_paths"] == {prot_dir: True, prot_file: True}
    assert checks["io_dir_acl_protected"] is True
    assert checks["profile_low_integrity"] is True
    assert checks["firewall_rule_present"] is True
    assert checks["sid_matches_account"] is True
    assert checks["restricted_token_ready"] is True

    # Drift: broad Users on IO dir, missing firewall rule, legacy state file.
    acl[io] = (
        "  BUILTIN\\Users:(I)(OI)(CI)(RX)\n"
        f"  {username}:(OI)(CI)(RX)\n"
    )
    legacy_file.write_text(json.dumps(state), encoding="utf-8")
    drifted = su.sandbox_user_diagnostics(
        state,
        acl_reader=lambda path: acl.get(path, ""),
        firewall_checker=lambda value: False,
    )
    assert drifted["ok"] is False
    assert drifted["checks"]["io_dir_acl_protected"] is False
    assert drifted["checks"]["firewall_rule_present"] is False
    issues = " | ".join(drifted["issues"])
    assert "legacy state" in issues
    assert "IO directory ACL" in issues
    assert "firewall rule is missing" in issues

    # Online mode with a stale offline firewall rule is also drift.
    online = dict(state, network_mode="online")
    stale = su.sandbox_user_diagnostics(
        online,
        acl_reader=lambda path: acl.get(path, ""),
        firewall_checker=lambda value: True,
    )
    assert any("still active" in issue for issue in stale["issues"])


def test_diagnostics_flags_sid_mismatch_and_missing_grants(monkeypatch, tmp_path):
    sid = "S-1-5-21-1-2-3-1006"
    state_file = tmp_path / "state.json"
    legacy_file = tmp_path / "legacy.json"
    monkeypatch.setattr(su, "state_path", lambda: state_file)
    monkeypatch.setattr(su, "legacy_state_path", lambda: legacy_file)
    monkeypatch.setattr(su, "lookup_sid", lambda name: "S-1-5-21-1-2-3-9999")
    state = {
        "username": "DeepCodeSandbox",
        "sid": sid,
        "workspaces": [str(tmp_path / "ws")],
        "io_dir": str(tmp_path / "io"),
        "network_mode": "online",
    }
    state_file.write_text(json.dumps(state), encoding="utf-8")
    diag = su.sandbox_user_diagnostics(
        state,
        acl_reader=lambda path: "",
        firewall_checker=lambda value: False,
    )
    assert diag["checks"]["sid_matches_account"] is False
    assert diag["checks"]["workspaces"][str(tmp_path / "ws")] is False
    issues = " | ".join(diag["issues"])
    assert "SID" in issues
    assert "workspace grant missing" in issues
    assert "profile capability SID is missing" in issues

    missing = su.sandbox_user_diagnostics(
        None,
        acl_reader=lambda path: "",
        firewall_checker=lambda value: False,
    )
    assert missing["ok"] is False


def test_firewall_rule_present_reads_stdout_not_stderr_echo(monkeypatch):
    class Completed:
        returncode = 0
        stdout = b"deepcode-firewall-missing" + bytes([10])
        stderr = (
            b"#< CLIXML ... if ($rule) { Write-Output 'deepcode-firewall-present' } ..."
        )

    monkeypatch.setattr(su, "is_windows", lambda: True)
    monkeypatch.setattr(su.subprocess, "run", lambda *a, **k: Completed())
    assert su.firewall_rule_present("S-1-5-21-1-2-3-1006") is False


def test_install_firewall_uses_sddl_for_local_user_principal(monkeypatch):
    import cli.sandbox_user_cli as cli

    sid = "S-1-5-21-1-2-3-1006"
    captured = {}

    class Completed:
        returncode = 0
        stdout = b""
        stderr = b""

    def fake_run_ps(script):
        captured["script"] = script
        return Completed()

    monkeypatch.setattr(cli, "_run_ps", fake_run_ps)
    ok, detail = cli._install_firewall(sid)
    assert ok is True
    assert detail == ""
    assert f"-LocalUser 'D:(A;;CC;;;{sid})'" in captured["script"]
    assert f"-LocalUser '{sid}'" not in captured["script"]


def test_network_probe_targets_reachable_endpoint():
    import base64

    import cli.sandbox_user_cli as cli

    encoded = cli._network_probe_argv()[-1]
    script = base64.b64decode(encoded).decode("utf-16-le")
    assert "223.5.5.5" in script
    assert "443" in script
    assert "1.1.1.1" not in script
