"""Tests for the Mantis-style structural index (hint-only, Python ast + regex)."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "codemender_tools.py"

from core.structural_index import (
    StructuralIndex,
    build_index,
    default_state_dir,
    open_index,
)

SAMPLE = '''\
import os


class Greeter:
    def __init__(self, name):
        self.name = name

    def greet(self):
        return helper(self.name)


def helper(value):
    return clean(value)


def clean(x):
    return x.strip()
'''


def _write(root: Path, rel: str, text: str) -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _line_of(text: str, needle: str) -> int:
    for i, line in enumerate(text.splitlines(), 1):
        if needle in line:
            return i
    raise AssertionError(f"{needle!r} not found")


def _run_cli(*args: str):
    return subprocess.run(
        [sys.executable, str(SCRIPT), "structural-index", *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        cwd=str(ROOT),
        check=False,
    )


def test_build_python_symbols_edges_boundaries(tmp_path):
    repo = tmp_path / "repo"
    state = tmp_path / "state"
    _write(repo, "app.py", SAMPLE)

    manifest = build_index(repo, state)
    assert manifest["status"] == "complete"
    assert manifest["files_indexed"] == 1
    assert manifest["reused"] is False
    assert manifest["hint_only"] is True
    assert manifest["counts"]["symbols"] >= 5
    assert (state / "catalog.sqlite").is_file()
    assert (state / "manifest.json").is_file()
    assert not [p for p in state.iterdir() if p.name.endswith(".tmp")]

    idx = open_index(state_dir=state)
    assert idx.status == "complete"
    assert idx.snapshot_id == manifest["snapshot_id"]

    helper = idx.find_symbol("helper")
    assert len(helper) == 1
    assert helper[0]["kind"] == "function"
    assert helper[0]["file_path"] == "app.py"

    greet = idx.find_symbol("greet")
    assert len(greet) == 1
    assert greet[0]["kind"] == "method"
    assert greet[0]["qualified_name"] == "Greeter.greet"

    assert idx.find_symbol("Greeter", kind="class")[0]["kind"] == "class"
    assert idx.find_symbol("helper", kind="class") == []

    callers = idx.find_callers("clean")
    assert [row["caller_qualified_name"] for row in callers] == ["helper"]
    assert all(row["caller_file"] == "app.py" for row in callers)
    assert [row["caller_qualified_name"] for row in idx.find_callers("helper")] == ["Greeter.greet"]

    callees = idx.find_callees("helper")
    assert len(callees) == 1
    assert callees[0]["callee_name"] == "clean"
    assert callees[0]["resolved"] is True

    line = _line_of(SAMPLE, "return helper(self.name)")
    boundary = idx.function_at("app.py", line)
    assert boundary is not None
    assert boundary["qualified_name"] == "Greeter.greet"
    assert idx.function_at("app.py", 1) is None


def test_incremental_reuse_and_reextract_changed_file(tmp_path):
    repo = tmp_path / "repo"
    state = tmp_path / "state"
    _write(repo, "app.py", SAMPLE)
    _write(repo, "other.py", "def standalone():\n    return 1\n")

    first = build_index(repo, state)
    assert first["reused"] is False
    second = build_index(repo, state)
    assert second["reused"] is True
    assert second["counts"] == first["counts"]

    _write(repo, "app.py", SAMPLE + "\n\ndef extra(y):\n    return clean(y)\n")
    third = build_index(repo, state)
    assert third["reused"] is False
    assert third["snapshot_id"] != first["snapshot_id"]
    assert Path(third["state_dir"]) == state
    assert third["files"]["app.py"]["sha"] != first["files"]["app.py"]["sha"]
    assert third["files"]["other.py"]["sha"] == first["files"]["other.py"]["sha"]

    idx = open_index(state_dir=state)
    assert idx.find_symbol("extra")
    extra_callees = idx.find_callees("extra")
    assert [row["callee_name"] for row in extra_callees] == ["clean"]
    assert extra_callees[0]["resolved"] is True
    assert idx.find_symbol("helper")


def test_snapshot_mismatch_forces_rebuild(tmp_path):
    repo = tmp_path / "repo"
    state = tmp_path / "state"
    _write(repo, "a.py", "def f():\n    return 1\n")
    a = build_index(repo, state, snapshot_id="snap-a")
    assert a["reused"] is False
    again = build_index(repo, state, snapshot_id="snap-a")
    assert again["reused"] is True
    b = build_index(repo, state, snapshot_id="snap-b")
    assert b["reused"] is False
    assert b["snapshot_id"] == "snap-b"


def test_unit_cache_is_content_addressed(tmp_path):
    repo = tmp_path / "repo"
    state = tmp_path / "state"
    _write(repo, "a.py", SAMPLE)
    _write(repo, "b.py", SAMPLE)
    manifest = build_index(repo, state)
    assert manifest["files_indexed"] == 2
    unit_files = list((state / "units").glob("*.json"))
    assert len(unit_files) == 1
    # SAMPLE: 1 class + 2 methods + 2 functions -> duplicated across a.py and b.py
    assert manifest["counts"]["symbols"] == 10
    assert manifest["counts"]["boundaries"] == 8
    idx = open_index(state_dir=state)
    assert len(idx.find_symbol("helper")) == 2


def test_regex_languages_js_go_java(tmp_path):
    repo = tmp_path / "repo"
    state = tmp_path / "state"
    js = (
        "export function alpha(x) {\n"
        "  return beta(x);\n"
        "}\n"
        "function beta(y) {\n"
        "  return y + 1;\n"
        "}\n"
        "class Widget {\n"
        "}\n"
        "const delta = (v) => v;\n"
    )
    go = "package main\n\nfunc Gamma(a int) int {\n\treturn 1\n}\n"
    java = (
        "public class Foo {\n"
        "    public int bar(int x) {\n"
        "        return baz(x);\n"
        "    }\n"
        "    private int baz(int y) {\n"
        "        return y;\n"
        "    }\n"
        "}\n"
    )
    _write(repo, "web.js", js)
    _write(repo, "main.go", go)
    _write(repo, "Foo.java", java)
    _write(repo, "notes.txt", "not source\n")

    manifest = build_index(repo, state)
    assert manifest["status"] == "complete"
    assert manifest["files_indexed"] == 3
    assert manifest["coverage"].get("parsed_regex") == 3

    idx = open_index(state_dir=state)
    assert idx.find_symbol("alpha")[0]["kind"] == "function"
    assert idx.find_symbol("Widget")[0]["kind"] == "class"
    assert idx.find_symbol("delta")[0]["kind"] == "function"
    assert idx.find_symbol("Gamma")[0]["kind"] == "function"
    assert idx.find_symbol("Foo")[0]["kind"] == "class"
    bar = idx.find_symbol("bar")
    assert bar and bar[0]["kind"] == "method" and bar[0]["file_path"] == "Foo.java"

    callees = idx.find_callees("alpha")
    assert [row["callee_name"] for row in callees] == ["beta"]
    assert callees[0]["resolved"] is True
    bar_callees = idx.find_callees("bar")
    assert bar_callees[0]["callee_name"] == "baz"
    assert bar_callees[0]["resolved"] is True

    line = _line_of(java, "return y;")
    boundary = idx.function_at("Foo.java", line)
    assert boundary is not None and boundary["qualified_name"] == "baz"


def test_fail_safe_syntax_error_binary_and_large(tmp_path):
    repo = tmp_path / "repo"
    state = tmp_path / "state"
    _write(repo, "good.py", "def ok():\n    return 1\n")
    _write(repo, "bad.py", "def broken(:\n    pass\n")
    (repo / "blob.py").write_bytes(b"\x00\x01\x02binary")
    _write(repo, "huge.py", "def big():\n    return 1\n" + "# pad\n" * 40)

    manifest = build_index(repo, state, max_file_bytes=128)
    assert manifest["status"] == "partial"
    cov = manifest["coverage"]
    assert cov.get("parsed") == 1
    assert cov.get("failed_parse") == 1
    assert cov.get("skipped_binary") == 1
    assert cov.get("skipped_large") == 1
    assert any("bad.py" in w and "syntax error" in w for w in manifest["warnings"])
    assert any("blob.py" in w for w in manifest["warnings"])

    idx = open_index(state_dir=state)
    assert idx.status == "partial"
    assert idx.find_symbol("ok")
    assert idx.find_symbol("broken") == []


def test_symlink_is_skipped(tmp_path):
    repo = tmp_path / "repo"
    state = tmp_path / "state"
    target = _write(tmp_path, "outside/target.py", "def secret():\n    return 0\n")
    repo.mkdir(parents=True, exist_ok=True)
    try:
        (repo / "link.py").symlink_to(target)
    except (OSError, NotImplementedError):
        pytest.skip("symlink creation not permitted on this platform")
    _write(repo, "real.py", "def real():\n    return 1\n")

    manifest = build_index(repo, state)
    assert manifest["coverage"].get("skipped_symlink") == 1
    assert manifest["status"] == "partial"
    idx = open_index(state_dir=state)
    assert idx.find_symbol("secret") == []
    assert idx.find_symbol("real")


def test_file_budget_truncation(tmp_path):
    repo = tmp_path / "repo"
    state = tmp_path / "state"
    for i in range(5):
        _write(repo, f"m{i}.py", f"def fn_{i}():\n    return {i}\n")
    manifest = build_index(repo, state, max_files=2)
    assert manifest["truncated"] is True
    assert manifest["status"] == "partial"
    assert manifest["files_indexed"] == 2
    assert any("file budget" in w for w in manifest["warnings"])


def test_empty_repo_and_missing_state(tmp_path):
    repo = tmp_path / "empty"
    repo.mkdir()
    state = tmp_path / "state"
    manifest = build_index(repo, state)
    assert manifest["status"] == "empty"
    idx = open_index(state_dir=state)
    assert idx.status == "empty"
    assert idx.find_symbol("anything") == []
    assert idx.find_callers("x") == []
    assert idx.function_at("a.py", 1) is None

    missing = StructuralIndex(tmp_path / "does-not-exist")
    assert missing.status == "unavailable"
    assert missing.find_symbol("x") == []
    assert missing.find_callees("x") == []
    assert missing.coverage_summary()["status"] == "unavailable"


def test_default_state_dir_env_and_target_untouched(tmp_path, monkeypatch):
    base = tmp_path / "index-base"
    monkeypatch.setenv("DEEPCODE_STRUCTURAL_INDEX_DIR", str(base))
    repo = tmp_path / "repo"
    _write(repo, "app.py", SAMPLE)
    manifest = build_index(repo)
    state_dir = Path(manifest["state_dir"])
    assert state_dir == default_state_dir(repo)
    assert base in state_dir.parents
    assert (state_dir / "catalog.sqlite").is_file()
    inside = sorted(p.name for p in repo.rglob("*"))
    assert inside == ["app.py"]


def test_ambiguous_callee_is_unresolved_hint_only(tmp_path):
    repo = tmp_path / "repo"
    state = tmp_path / "state"
    _write(repo, "f1.py", "def target():\n    return 1\n")
    _write(repo, "f2.py", "def target():\n    return 2\n")
    _write(repo, "caller.py", "def use():\n    return target()\n")

    manifest = build_index(repo, state)
    assert manifest["hint_only"] is True
    idx = open_index(state_dir=state)
    callees = idx.find_callees("use")
    assert len(callees) == 1
    assert callees[0]["callee_name"] == "target"
    assert callees[0]["callee_id"] is None
    assert callees[0]["resolved"] is False
    # unlinked edge: "no indexed callers" — a hint, not proof
    assert idx.find_callers("target") == []


def test_nested_function_boundary_and_qualified_names(tmp_path):
    repo = tmp_path / "repo"
    state = tmp_path / "state"
    src = (
        "class Outer:\n"
        "    def method(self):\n"
        "        def inner():\n"
        "            return 1\n"
        "        return inner()\n"
        "\n"
        "def top():\n"
        "    return 2\n"
    )
    _write(repo, "nest.py", src)
    build_index(repo, state)
    idx = open_index(state_dir=state)

    inner = idx.find_symbol("inner")
    assert len(inner) == 1
    assert inner[0]["qualified_name"] == "Outer.method.inner"
    assert inner[0]["kind"] == "function"
    assert idx.find_symbol("inner", kind="method") == []

    line = _line_of(src, "return 1")
    boundary = idx.function_at("nest.py", line)
    assert boundary is not None
    assert boundary["qualified_name"] == "Outer.method.inner"

    method_callees = idx.find_callees("method")
    assert [row["callee_name"] for row in method_callees] == ["inner"]
    assert method_callees[0]["resolved"] is True


def test_cli_structural_index(tmp_path):
    repo = tmp_path / "repo"
    state = tmp_path / "state"
    _write(repo, "app.py", SAMPLE)

    proc = _run_cli("build", "--root", str(repo), "--state-dir", str(state), "--json")
    assert proc.returncode == 0, proc.stderr
    manifest = json.loads(proc.stdout)
    assert manifest["status"] == "complete"
    assert manifest["reused"] is False

    proc = _run_cli("build", "--root", str(repo), "--state-dir", str(state), "--json")
    assert json.loads(proc.stdout)["reused"] is True

    proc = _run_cli("find", "--root", str(repo), "--state-dir", str(state), "--name", "helper", "--json")
    assert proc.returncode == 0
    results = json.loads(proc.stdout)["results"]
    assert results and results[0]["qualified_name"] == "helper"

    proc = _run_cli("callers", "--root", str(repo), "--state-dir", str(state), "--name", "clean", "--json")
    assert proc.returncode == 0
    assert {r["caller_qualified_name"] for r in json.loads(proc.stdout)["results"]} == {"helper"}
    proc = _run_cli("callers", "--root", str(repo), "--state-dir", str(state), "--name", "helper", "--json")
    assert {r["caller_qualified_name"] for r in json.loads(proc.stdout)["results"]} == {"Greeter.greet"}

    proc = _run_cli("callees", "--root", str(repo), "--state-dir", str(state), "--name", "helper", "--json")
    assert json.loads(proc.stdout)["results"][0]["callee_name"] == "clean"

    line = _line_of(SAMPLE, "return helper(self.name)")
    proc = _run_cli(
        "boundary", "--root", str(repo), "--state-dir", str(state), "--file", "app.py", "--line", str(line), "--json"
    )
    assert json.loads(proc.stdout)["result"]["qualified_name"] == "Greeter.greet"

    proc = _run_cli("status", "--root", str(repo), "--state-dir", str(state), "--json")
    payload = json.loads(proc.stdout)
    assert payload["status"] == "complete"
    assert payload["hint_only"] is True

    proc = _run_cli("build", "--root", str(repo), "--state-dir", str(state))
    assert proc.returncode == 0
    assert "status=complete" in proc.stdout
