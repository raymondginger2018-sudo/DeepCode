from __future__ import annotations

from scripts.prompt_ab import (
    _extract_prompt_from_python,
    _mock_tool,
    _verdict,
)


def test_extract_prompt_from_python_reads_named_variable() -> None:
    source = 'OTHER = "ignored"\nPROMPT = """hello\\nworld"""\n'
    assert _extract_prompt_from_python(source, "PROMPT") == "hello\nworld"


def test_mock_write_file_stays_inside_workspace(tmp_path) -> None:
    result = _mock_tool(
        "write_file",
        {"path": "src/gla.py", "content": "VALUE = 1\n"},
        tmp_path,
    )
    assert result == {"status": "success", "path": "src/gla.py"}
    assert (tmp_path / "src/gla.py").read_text(encoding="utf-8") == "VALUE = 1\n"

    escaped = _mock_tool(
        "write_file",
        {"path": "../escape.py", "content": "VALUE = 2\n"},
        tmp_path,
    )
    assert escaped["status"] == "error"
    assert not (tmp_path.parent / "escape.py").exists()


def test_verdict_requires_completion_before_penalties() -> None:
    baseline = {
        "required_files_complete": 1,
        "completed": 1,
        "total_parallel_violations": 1,
        "total_malformed_tool_calls": 0,
        "avg_usage": {"total_tokens": 100},
    }
    candidate = {
        **baseline,
        "total_parallel_violations": 0,
        "avg_usage": {"total_tokens": 200},
    }
    assert _verdict(baseline, candidate)["winner"] == "candidate"

    candidate["completed"] = 0
    assert _verdict(baseline, candidate)["winner"] == "baseline"
