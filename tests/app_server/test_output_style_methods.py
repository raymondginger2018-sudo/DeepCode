"""Wire-level output-style methods: roster, current style, switch and errors."""

from __future__ import annotations

import io
import json
from pathlib import Path
from typing import Any

from app_server.protocol.codec import encode_message
from app_server.server import AppServer
from core.application.application import DeepCodeApplication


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


def test_output_style_roster_switch_and_unknown_style_error(
    tmp_path: Path, monkeypatch
) -> None:
    config = tmp_path / "claude"
    config.mkdir()
    (config / "settings.json").write_text(
        json.dumps({"outputStyle": "Explanatory"}), encoding="utf-8"
    )
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config))
    monkeypatch.setenv("DEEPCODE_HOME", str(tmp_path / "deepcode-home"))

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    application = DeepCodeApplication.open(tmp_path / "state.sqlite3")
    project = application.projects.add(str(workspace))
    thread = application.threads.start(project.id, title="Style wire test")

    source = io.BytesIO(
        _request(
            1,
            "initialize",
            {
                "protocolVersion": "1.0",
                "clientInfo": {"name": "style-test", "version": "1.0"},
            },
        )
        + _request(
            2, "output-style/list", {"projectId": project.id, "threadId": thread.id}
        )
        + _request(
            3, "output-style/select", {"threadId": thread.id, "style": "Learning"}
        )
        + _request(
            4, "output-style/list", {"projectId": project.id, "threadId": thread.id}
        )
        + _request(5, "output-style/select", {"threadId": thread.id, "style": "Nope"})
        + _request(6, "shutdown", {})
    )
    sink = io.BytesIO()

    assert AppServer(application).serve(source, sink) == 0
    responses = {
        message["id"]: message for message in _messages(sink) if "id" in message
    }

    roster = {entry["name"] for entry in responses[2]["result"]["styles"]}
    assert {"default", "Explanatory", "Learning"} <= roster
    # The thread baked the user's selected style at start.
    assert responses[2]["result"]["current"] == "Explanatory"
    assert responses[2]["result"]["selected"] == "Explanatory"

    assert responses[3]["result"]["style"] == "Learning"
    assert responses[4]["result"]["current"] == "Learning"

    assert responses[5]["error"]["data"]["code"] == "INVALID_REQUEST"
    assert "available" in responses[5]["error"]["message"]

    # The selection is shared with Claude Code via the same settings file.
    saved = json.loads((config / "settings.json").read_text(encoding="utf-8"))
    assert saved["outputStyle"] == "Learning"
