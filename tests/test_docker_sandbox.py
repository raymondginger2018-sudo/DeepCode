"""Docker sandbox backend: argv construction and opt-in selection (P2)."""

from __future__ import annotations

from pathlib import Path

from core.harness.docker_sandbox import build_docker_argv


def test_docker_argv_mounts_the_workspace_and_disables_network(tmp_path, monkeypatch):
    monkeypatch.delenv("DEEPCODE_DOCKER_IMAGE", raising=False)
    workspace = tmp_path / "workspace"
    extra = tmp_path / "extra"
    ref = tmp_path / "ref"
    for path in (workspace, extra, ref):
        path.mkdir()

    argv = build_docker_argv(
        ["python", "-c", "print(1)"],
        workspace=workspace,
        writable_roots=(str(workspace), str(extra)),
        read_only_roots=(str(ref),),
    )

    resolved = lambda path: str(Path(path).resolve())
    assert argv[1:3] == ["run", "--rm"]
    assert "--network" in argv and argv[argv.index("--network") + 1] == "none"
    assert f"{resolved(workspace)}:{resolved(workspace)}" in argv
    assert f"{resolved(extra)}:{resolved(extra)}" in argv
    assert f"{resolved(ref)}:{resolved(ref)}:ro" in argv
    assert argv[-3:] == ["python", "-c", "print(1)"]


def test_network_is_left_alone_when_the_policy_allows_it(tmp_path, monkeypatch):
    monkeypatch.setenv("DEEPCODE_DOCKER_IMAGE", "custom:latest")
    argv = build_docker_argv(
        ["echo", "hi"], workspace=tmp_path, allow_network=True
    )
    assert "--network" not in argv
    assert "custom:latest" in argv


def test_a_read_only_profile_mounts_the_workspace_read_only(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    argv = build_docker_argv(
        ["ls"], workspace=workspace, writable_roots=()
    )
    resolved = str(workspace.resolve())
    assert f"{resolved}:{resolved}:ro" in argv
    assert f"{resolved}:{resolved}" not in argv
