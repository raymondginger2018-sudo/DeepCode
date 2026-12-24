"""LLM/MCP log previews redact credentials before they hit disk.

The transparency log is deliberately local, but ``MCPLogRecord.arguments_preview``
and the LLM request/response previews were the one place a credential could
still land in plaintext after outbound redaction. These tests pin the boundary:

* a recognised credential shape never appears in the written JSONL;
* the record's content hashes still describe the original text (forensics);
* ``DEEPCODE_REDACT_LOGS=0`` opts out without touching outbound redaction.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from core.observability import bus

GITHUB_TOKEN = "ghp_" + "A" * 36


def _records(home: Path) -> list[dict]:
    records: list[dict] = []
    for path in home.rglob("*.jsonl"):
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                records.append(json.loads(line))
    return records


@pytest.fixture()
def log_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("DEEPCODE_HOME", str(tmp_path))
    bus.reset_transparency_chain()
    return tmp_path


def test_mcp_preview_redacts_arguments_and_result(log_home: Path) -> None:
    bus.log_mcp_call(
        server="demo",
        tool="read_file",
        arguments={"path": ".env", "token": GITHUB_TOKEN},
        result=f"GITHUB_TOKEN={GITHUB_TOKEN}",
    )
    records = _records(log_home)
    assert records, "the MCP record must be written"
    record = records[-1]
    assert GITHUB_TOKEN not in json.dumps(record)
    assert "redacted" in json.dumps(record).lower()


def test_llm_preview_redacts_request_and_response(log_home: Path) -> None:
    bus.log_llm_call(
        provider="deepseek",
        model="deepseek-v4-flash",
        request={"messages": [{"role": "user", "content": f"use {GITHUB_TOKEN}"}]},
        response=f"the key is {GITHUB_TOKEN}",
        status="ok",
    )
    records = _records(log_home)
    assert records
    record = records[-1]
    assert GITHUB_TOKEN not in json.dumps(record)
    # Hashes are computed before redaction, so the forensic fingerprint still
    # describes what the provider actually saw.
    assert record.get("response_sha256")


def test_redact_logs_can_be_disabled(log_home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DEEPCODE_REDACT_LOGS", "0")
    bus.log_mcp_call(
        server="demo",
        tool="read_file",
        arguments={"token": GITHUB_TOKEN},
    )
    records = _records(log_home)
    assert GITHUB_TOKEN in json.dumps(records[-1])
