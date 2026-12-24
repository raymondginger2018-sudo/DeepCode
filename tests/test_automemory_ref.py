"""The local Auto_Memory reader: no external package, only static data."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _load():
    spec = importlib.util.spec_from_file_location(
        "automemory_ref", ROOT / "scripts" / "automemory_ref.py"
    )
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


@pytest.fixture()
def ref(tmp_path, monkeypatch):
    module = _load()
    hub = tmp_path / "reference" / "hub"
    hub.mkdir(parents=True)
    (hub.parent / "demo.md").write_text(
        "line1\nline2\nline3\nline4\nline5\n", encoding="utf-8"
    )
    catalog = {
        "version": 1,
        "categories": {"retrieval_ranking": "ranking things", "dedup_conflict": "dupes"},
        "techniques": [
            {
                "id": "demo-one",
                "name": "Progressive disclosure",
                "source": "demo",
                "category": "retrieval_ranking",
                "summary": "Show an index before details to save tokens.",
                "tradeoffs": "Two-step retrieval.",
                "when_to_use": "Large corpus.",
                "philosophy": {"weight": ["light"], "logic": ["intelligent"]},
                "detail_refs": [{"file": "demo.md", "lines": [2, 4]}],
                "prompt_refs": ["hub/prompts.md"],
            },
            {
                "id": "demo-two",
                "name": "Vector dedup",
                "source": "demo",
                "category": "dedup_conflict",
                "summary": "Vector prefilter then LLM decides.",
                "tradeoffs": "One LLM call per candidate.",
                "when_to_use": "Near-duplicate memories.",
                "philosophy": {"weight": ["medium"], "logic": ["deterministic"]},
                "detail_refs": [],
                "prompt_refs": [],
            },
        ],
    }
    (hub / "technique_map.json").write_text(
        json.dumps(catalog, ensure_ascii=False), encoding="utf-8"
    )
    monkeypatch.setattr(module, "HUB", hub)
    return module


def test_ls_lists_categories_and_filters(ref, capsys):
    assert ref.main(["ls"]) == 0
    out = capsys.readouterr().out
    assert "retrieval_ranking/ (1)" in out
    assert "demo-one" in out

    assert ref.main(["ls", "dedup_conflict"]) == 0
    out = capsys.readouterr().out
    assert "demo-two" in out
    assert "demo-one" not in out

    assert ref.main(["ls", "nope"]) == 1


def test_grep_requires_all_tokens_and_honours_filters(ref, capsys):
    assert ref.main(["grep", "vector llm"]) == 0
    out = capsys.readouterr().out
    assert "demo-two" in out
    assert "demo-one" not in out

    assert ref.main(["grep", "vector", "-c", "retrieval_ranking"]) == 0
    assert "demo-two" not in capsys.readouterr().out

    assert ref.main(["grep", "vector", "-l", "intelligent"]) == 0
    assert "demo-two" not in capsys.readouterr().out


def test_cat_splices_reference_lines_and_lists_prompts(ref, capsys):
    assert ref.main(["cat", "demo-one"]) == 0
    out = capsys.readouterr().out
    assert "line2\nline3\nline4" in out
    assert "line1" not in out
    assert "line5" not in out
    assert "reference/hub/prompts.md" in out

    assert ref.main(["cat", "missing"]) == 1


def test_json_mode_is_machine_readable(ref, capsys):
    assert ref.main(["--json", "cat", "demo-two"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["id"] == "demo-two"
    assert data["philosophy"]["logic"] == ["deterministic"]
