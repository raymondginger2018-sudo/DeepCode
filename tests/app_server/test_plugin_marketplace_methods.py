"""Wire-level plugin marketplace RPCs: add, list, install, remove."""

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


def _write_json(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value), encoding="utf-8")


def _fixture(tmp_path: Path) -> Path:
    plugin = tmp_path / "market" / "plugins" / "review"
    _write_json(
        plugin / ".claude-plugin" / "plugin.json",
        {"name": "claude-review", "version": "1.0.0"},
    )
    (plugin / "commands").mkdir()
    (plugin / "commands" / "review.md").write_text("Review.\n", encoding="utf-8")
    _write_json(
        tmp_path / "market" / ".claude-plugin" / "marketplace.json",
        {
            "name": "example-market",
            "plugins": [
                {"name": "claude-review", "source": "./plugins/review"}
            ],
        },
    )
    return tmp_path / "market"


def test_plugin_marketplace_wire_methods(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("DEEPCODE_HOME", str(tmp_path / "home"))
    marketplace = _fixture(tmp_path)
    application = DeepCodeApplication.open(tmp_path / "state.sqlite3")

    source = io.BytesIO(
        _request(
            1,
            "initialize",
            {
                "protocolVersion": "1.0",
                "clientInfo": {"name": "plugin-test", "version": "1.0"},
            },
        )
        + _request(2, "plugins/marketplaces", {})
        + _request(3, "plugins/marketplace/add", {"source": str(marketplace)})
        + _request(4, "plugins/marketplaces", {})
        + _request(
            5,
            "plugins/install",
            {"plugin": "claude-review@example-market"},
        )
        + _request(6, "plugins/list", {})
        + _request(7, "plugins/marketplace/remove", {"marketplace": "example-market"})
        + _request(8, "plugins/marketplace/remove", {"marketplace": "example-market"})
        + _request(9, "shutdown", {})
    )
    sink = io.BytesIO()

    assert AppServer(application).serve(source, sink) == 0
    responses = {
        message["id"]: message for message in _messages(sink) if "id" in message
    }

    assert responses[2]["result"]["marketplaces"] == []

    added = responses[3]["result"]["marketplaces"]
    assert added[0]["name"] == "example-market"
    assert added[0]["plugins"][0]["name"] == "claude-review"

    listed = responses[4]["result"]["marketplaces"]
    assert listed[0]["plugins"][0]["path"].endswith(
        str(Path("plugins") / "review")
    )

    installed = responses[5]["result"]["plugins"]
    assert installed[0]["name"] == "claude-review"
    assert installed[0]["status"] == "active"
    assert {item["kind"] for item in installed[0]["components"]} == {"commands"}

    assert responses[6]["result"]["plugins"][0]["name"] == "claude-review"
    assert responses[7]["result"]["marketplaces"] == []
    assert responses[8]["error"]["data"]["code"] == "PLUGIN_NOT_FOUND"
