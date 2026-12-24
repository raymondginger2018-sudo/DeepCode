"""The sandbox health summary behind the CLI's status row and sandbox/status RPC."""

from __future__ import annotations

import io
import json
from pathlib import Path
from typing import Any

from app_server.protocol.codec import encode_message
from app_server.server import AppServer
from core.application.application import DeepCodeApplication
from core.harness import sandbox


def _request(request_id: int, method: str, params: dict[str, Any]) -> bytes:
    return encode_message(
        {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params}
    )


def _messages(sink: io.BytesIO) -> list[dict[str, Any]]:
    return [
        json.loads(line)
        for line in sink.getvalue().decode("utf-8").splitlines()
        if line.strip()
    ]


def test_status_ok_when_backend_fences_writes(monkeypatch) -> None:
    monkeypatch.delenv("DEEPCODE_SANDBOX", raising=False)
    monkeypatch.delenv("DEEPCODE_SANDBOX_BACKEND", raising=False)
    monkeypatch.setattr(sandbox, "sandbox_backend", lambda: "sandbox-user")

    status = sandbox.sandbox_status(True)

    assert status == {
        "state": "ok",
        "enabled": True,
        "backend": "sandbox-user",
        "backendDescription": (
            "Windows sandbox user (real NTFS write fence; commands run as a "
            "separate local user)"
        ),
        "writeFence": True,
        "strictWriteFence": False,
        "detail": (
            "Windows sandbox user (real NTFS write fence; commands run as a "
            "separate local user)"
        ),
    }


def test_status_limited_when_backend_has_no_write_fence(monkeypatch) -> None:
    monkeypatch.delenv("DEEPCODE_SANDBOX", raising=False)
    monkeypatch.setattr(sandbox, "sandbox_backend", lambda: "job")

    status = sandbox.sandbox_status(True)

    assert status["state"] == "limited"
    assert status["enabled"] is True
    assert status["backend"] == "job"
    assert status["writeFence"] is False
    assert "not fenced" in status["detail"]


def test_status_degraded_when_requested_backend_is_unavailable(monkeypatch) -> None:
    monkeypatch.delenv("DEEPCODE_SANDBOX", raising=False)
    monkeypatch.setenv("DEEPCODE_SANDBOX_BACKEND", "sandbox-user")
    monkeypatch.setattr(sandbox, "sandbox_backend", lambda: "none")

    status = sandbox.sandbox_status(True)

    assert status["state"] == "degraded"
    assert status["enabled"] is True
    assert status["backend"] == "none"
    assert "sandbox-user" in status["detail"]


def test_status_off_is_distinct_from_degraded(monkeypatch) -> None:
    monkeypatch.setenv("DEEPCODE_SANDBOX", "0")
    monkeypatch.setattr(sandbox, "sandbox_backend", lambda: "none")

    status = sandbox.sandbox_status(True)

    assert status["state"] == "off"
    assert status["enabled"] is False
    assert status["detail"] == "command sandbox disabled"


def test_strict_write_fence_is_reported(monkeypatch) -> None:
    monkeypatch.delenv("DEEPCODE_SANDBOX", raising=False)
    monkeypatch.setenv("DEEPCODE_SANDBOX_WRITE_FENCE", "strict")
    monkeypatch.setattr(sandbox, "sandbox_backend", lambda: "job")

    status = sandbox.sandbox_status(True)

    assert status["strictWriteFence"] is True


def test_sandbox_status_rpc_reports_the_live_backend(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.delenv("DEEPCODE_SANDBOX", raising=False)
    monkeypatch.setattr(sandbox, "sandbox_backend", lambda: "sandbox-user")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    application = DeepCodeApplication.open(tmp_path / "state.sqlite3")
    project = application.projects.add(str(workspace))

    source = io.BytesIO(
        _request(
            1,
            "initialize",
            {
                "protocolVersion": "1.0",
                "clientInfo": {"name": "sandbox-test", "version": "1.0"},
            },
        )
        + _request(2, "sandbox/status", {"projectId": project.id})
        + _request(3, "shutdown", {})
    )
    sink = io.BytesIO()

    assert AppServer(application).serve(source, sink) == 0
    responses = {
        message["id"]: message for message in _messages(sink) if "id" in message
    }

    sandbox_status = responses[2]["result"]["sandbox"]
    assert sandbox_status["state"] == "ok"
    assert sandbox_status["backend"] == "sandbox-user"
    assert sandbox_status["writeFence"] is True
