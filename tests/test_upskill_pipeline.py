"""UpSkill capture → validate → promote, with hash-bound promotion."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def upskill():
    return _load("upskill_script", ROOT / "scripts" / "upskill.py")


@pytest.fixture(scope="module")
def hook():
    return _load(
        "upskill_hook", ROOT / ".deepcode" / "hooks" / "cerebellum_failure_signal.py"
    )


def _failure(workspace: Path, fp: str, ts: float, tool: str, result: str) -> None:
    path = workspace / ".deepcode" / "upskill" / "failures.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    record = {
        "ts": ts,
        "fingerprint": fp,
        "session_id": "s1",
        "cwd": str(workspace),
        "tool_name": tool,
        "tool_input": {"command": "pytest"},
        "result_excerpt": result,
    }
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record, ensure_ascii=False) + "\n")


def _candidate(workspace: Path, slug: str) -> Path:
    return workspace / ".deepcode" / "upskill" / "candidates" / slug / "SKILL.md"


def _ready_skill(path: Path, verify: str) -> None:
    text = path.read_text(encoding="utf-8")
    text = text.replace(
        "description: \"Distilled from a captured failure — edit before validating.\"",
        "description: \"Use when pytest exits 3 because the fixture path is missing.\"",
    )
    text = text.replace(
        "verify: 'python -c \"import sys; sys.exit(0)\"'",
        "verify: '" + verify.replace("'", "''") + "'",
    )
    path.write_text(text, encoding="utf-8")


def test_hook_capture_dedupes_within_the_window(tmp_path, hook, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("DEEPCODE_UPSKILL_CAPTURE", "1")
    payload = {
        "session_id": "abc",
        "tool_name": "bash",
        "tool_input": {"command": "pytest -q"},
    }
    text = "[exit 3]\nfixture not found"

    hook._record_upskill_failure(payload, text, "bash")
    hook._record_upskill_failure(payload, text, "bash")
    hook._record_upskill_failure(payload, "different failure", "bash")

    lines = (tmp_path / ".deepcode" / "upskill" / "failures.jsonl").read_text(
        encoding="utf-8"
    ).splitlines()
    assert len(lines) == 2
    first = json.loads(lines[0])
    assert first["tool_name"] == "bash"
    assert first["tool_input"] == '{"command": "pytest -q"}'
    assert first["fingerprint"] == first["fingerprint"].lower()


def test_grouped_reports_count_and_newest_sample(upskill, tmp_path):
    _failure(tmp_path, "aaaa1111", 100.0, "bash", "first")
    _failure(tmp_path, "aaaa1111", 200.0, "bash", "second")
    _failure(tmp_path, "bbbb2222", 150.0, "read", "other")

    groups = upskill._grouped(upskill._read_failures(tmp_path))

    by_fp = {g["fingerprint"]: g for g in groups}
    assert by_fp["aaaa1111"]["count"] == 2
    assert by_fp["aaaa1111"]["result_excerpt"] == "second"
    assert [g["fingerprint"] for g in groups] == ["aaaa1111", "bbbb2222"]


def test_validate_then_promote_round_trip(upskill, tmp_path, capsys):
    _failure(tmp_path, "cccc3333", 100.0, "bash", "fixture not found")
    assert upskill.main(["--workspace", str(tmp_path), "new", "fix-fixture", "--from", "1"]) == 0
    path = _candidate(tmp_path, "fix-fixture")
    _ready_skill(path, f'"{sys.executable}" -c "import sys; sys.exit(0)"')

    assert upskill.main(["--workspace", str(tmp_path), "validate", "fix-fixture"]) == 0
    assert upskill.main(["--workspace", str(tmp_path), "promote", "fix-fixture"]) == 0

    promoted = tmp_path / ".deepcode" / "skills" / "fix-fixture" / "SKILL.md"
    assert promoted.is_file()
    assert "source_failure: cccc3333" in promoted.read_text(encoding="utf-8")
    out = capsys.readouterr().out
    assert "promoted" in out


def test_failed_verification_cannot_promote(upskill, tmp_path):
    _failure(tmp_path, "dddd4444", 100.0, "bash", "fixture not found")
    assert upskill.main(["--workspace", str(tmp_path), "new", "fix-bad"]) == 0
    _ready_skill(_candidate(tmp_path, "fix-bad"), f'"{sys.executable}" -c "import sys; sys.exit(3)"')

    assert upskill.main(["--workspace", str(tmp_path), "validate", "fix-bad"]) == 1
    assert upskill.main(["--workspace", str(tmp_path), "promote", "fix-bad"]) == 1
    assert not (tmp_path / ".deepcode" / "skills" / "fix-bad").exists()


def test_editing_after_validation_blocks_promotion(upskill, tmp_path):
    _failure(tmp_path, "eeee5555", 100.0, "bash", "fixture not found")
    assert upskill.main(["--workspace", str(tmp_path), "new", "fix-edit"]) == 0
    path = _candidate(tmp_path, "fix-edit")
    _ready_skill(path, f'"{sys.executable}" -c "import sys; sys.exit(0)"')
    assert upskill.main(["--workspace", str(tmp_path), "validate", "fix-edit"]) == 0

    path.write_text(path.read_text(encoding="utf-8") + "\nlate edit\n", encoding="utf-8")

    assert upskill.main(["--workspace", str(tmp_path), "promote", "fix-edit"]) == 1
    assert not (tmp_path / ".deepcode" / "skills" / "fix-edit").exists()
