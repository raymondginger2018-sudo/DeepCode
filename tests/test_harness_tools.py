#!/usr/bin/env python3
"""Regression tests for the harness tools born from the 53 repair modes:

    scripts/safe_edit.py            byte-safe anchored editor
    scripts/import_failopen_check.py fail-open import guard + dual-profile probe
    scripts/copy_reconcile.py        canonical vs copies sha256 reconciler
    scripts/build_freshness.py       artifact vs source tree freshness
    scripts/session_lint.py          session jsonl poison-record lint

Run: python tests/test_harness_tools.py   (also runs under pytest)
"""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = ROOT / "scripts"


def run(
    *args: str, cwd: Path | None = None, input_text: str | None = None
) -> tuple[int, str]:
    proc = subprocess.run(
        [sys.executable, *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        input=input_text,
        cwd=str(cwd) if cwd else None,
        check=False,
    )
    return proc.returncode, (proc.stdout or "") + (proc.stderr or "")


def _tmp() -> tempfile.TemporaryDirectory:
    return tempfile.TemporaryDirectory(prefix="harness-tools-test-")


# ---------------------------------------------------------------- safe_edit


def test_safe_edit_replace_crlf_preserved() -> None:
    with _tmp() as td:
        f = Path(td) / "doc.md"
        f.write_bytes(b"AAA\r\nBBB\r\n")
        rc, out = run(
            str(SCRIPTS / "safe_edit.py"),
            str(f),
            "--replace",
            "AAA",
            "--text",
            "XX\nYY",
        )
        assert rc == 0, out
        data = f.read_bytes()
        assert data == b"XX\r\nYY\r\nBBB\r\n", data  # text newlines normalized to CRLF
        assert data.count(b"\n") - data.count(b"\r\n") == 0  # LF-only invariant
        assert list(Path(td).glob("doc.md.bak-*")), "backup was not created"
        assert "[ok]" in out


def test_safe_edit_mismatch_leaves_file_untouched() -> None:
    with _tmp() as td:
        f = Path(td) / "doc.md"
        f.write_bytes(b"AAA\r\nAAA\r\n")
        rc, out = run(
            str(SCRIPTS / "safe_edit.py"),
            str(f),
            "--replace",
            "AAA",
            "--text",
            "X",
            "--expect",
            "1",
        )
        assert rc == 1, out
        assert f.read_bytes() == b"AAA\r\nAAA\r\n"  # nothing written
        assert not list(Path(td).glob("doc.md.bak-*")), (
            "backup must not appear on aborted edit"
        )
        assert "expected 1" in out


def test_safe_edit_ops_batch_and_check_mode() -> None:
    with _tmp() as td:
        f = Path(td) / "doc.md"
        f.write_bytes(b"line1\r\nline2\r\n")
        ops = [
            {"kind": "insert-after", "anchor": "line1", "text": "X"},
            {"kind": "replace", "anchor": "line2", "text": "line2B"},
        ]
        ops_file = Path(td) / "ops.json"
        ops_file.write_text(json.dumps(ops), encoding="utf-8")
        rc, out = run(str(SCRIPTS / "safe_edit.py"), str(f), "--ops", str(ops_file))
        assert rc == 0, out
        assert f.read_bytes() == b"line1X\r\nline2B\r\n"
        rc, _ = run(str(SCRIPTS / "safe_edit.py"), str(f), "--check", "line2B")
        assert rc == 0
        rc, _ = run(str(SCRIPTS / "safe_edit.py"), str(f), "--check", "nope")
        assert rc == 1


# ------------------------------------------------------ import_failopen_check


def test_import_failopen_static_scan() -> None:
    with _tmp() as td:
        bare = Path(td) / "bare.py"
        bare.write_text("import numpy\nVALUE = 1\n", encoding="utf-8")
        rc, out = run(str(SCRIPTS / "import_failopen_check.py"), str(bare))
        assert rc == 1 and "[X]" in out and "numpy" in out, out

        guarded = Path(td) / "guarded.py"
        guarded.write_text(
            "try:\n    import numpy\nexcept ImportError:\n    numpy = None\nVALUE = 1\n",
            encoding="utf-8",
        )
        lazy = Path(td) / "lazy.py"
        lazy.write_text(
            "def work():\n    import numpy\n    return numpy\n", encoding="utf-8"
        )
        marked = Path(td) / "marked.py"
        marked.write_text("import numpy  # import-failopen: allow\n", encoding="utf-8")
        file_ok = Path(td) / "file_ok.py"
        file_ok.write_text(
            "# import-failopen: file-allow\nimport numpy\n", encoding="utf-8"
        )
        rc, out = run(
            str(SCRIPTS / "import_failopen_check.py"),
            str(guarded),
            str(lazy),
            str(marked),
            str(file_ok),
        )
        assert rc == 0, out
        assert "[OK]" in out


def test_import_failopen_dual_profile_probe() -> None:
    with _tmp() as td:
        (Path(td) / "mod_bare.py").write_text(
            "import numpy\nVALUE = 1\n", encoding="utf-8"
        )
        (Path(td) / "mod_guarded.py").write_text(
            "try:\n    import numpy\nexcept ImportError:\n    numpy = None\nVALUE = 1\n",
            encoding="utf-8",
        )
        rc, out = run(
            str(SCRIPTS / "import_failopen_check.py"),
            "--probe-import",
            "mod_bare",
            "--simulate-missing",
            "numpy",
            cwd=Path(td),
        )
        assert rc == 1 and "IMPORT-FAIL" in out, out
        rc, out = run(
            str(SCRIPTS / "import_failopen_check.py"),
            "--probe-import",
            "mod_guarded",
            "--simulate-missing",
            "numpy",
            cwd=Path(td),
        )
        assert rc == 0 and "IMPORT-OK" in out, out


# ----------------------------------------------------------- copy_reconcile


def test_copy_reconcile_ok_drift_sync() -> None:
    with _tmp() as td:
        canon = Path(td) / "canon.py"
        copy = Path(td) / "copy.py"
        canon.write_text("hello\n", encoding="utf-8")
        copy.write_text("hello\n", encoding="utf-8")
        rc, out = run(
            str(SCRIPTS / "copy_reconcile.py"),
            "--canonical",
            str(canon),
            "--copies",
            str(copy),
        )
        assert rc == 0 and "OK" in out, out

        copy.write_text("stale\n", encoding="utf-8")
        rc, out = run(
            str(SCRIPTS / "copy_reconcile.py"),
            "--canonical",
            str(canon),
            "--copies",
            str(copy),
        )
        assert rc == 1 and "DRIFT" in out, out

        rc, out = run(
            str(SCRIPTS / "copy_reconcile.py"),
            "--canonical",
            str(canon),
            "--copies",
            str(copy),
            "--sync",
        )
        assert rc == 0 and "SYNCED" in out, out
        assert copy.read_text(encoding="utf-8") == "hello\n"
        assert list(Path(td).glob("copy.py.bak-*")), "sync must leave a backup"


def test_copy_reconcile_missing_copy() -> None:
    with _tmp() as td:
        canon = Path(td) / "canon.py"
        canon.write_text("x\n", encoding="utf-8")
        rc, out = run(
            str(SCRIPTS / "copy_reconcile.py"),
            "--canonical",
            str(canon),
            "--copies",
            str(Path(td) / "nope.py"),
        )
        assert rc == 1 and "MISSING" in out, out


# ---------------------------------------------------------- build_freshness


def test_build_freshness_verdicts() -> None:
    with _tmp() as td:
        src, art = Path(td) / "src", Path(td) / "art"
        src.mkdir(), art.mkdir()
        (src / "a.py").write_text("a\n", encoding="utf-8")
        (art / "a.py").write_text("a\n", encoding="utf-8")
        rc, out = run(
            str(SCRIPTS / "build_freshness.py"),
            "--source",
            str(src),
            "--artifact",
            str(art),
        )
        assert rc == 0 and "stale=0" in out, out

        (art / "a.py").write_text("old\n", encoding="utf-8")
        rc, out = run(
            str(SCRIPTS / "build_freshness.py"),
            "--source",
            str(src),
            "--artifact",
            str(art),
        )
        assert rc == 1 and "STALE" in out, out

        (art / "a.py").write_text("a\n", encoding="utf-8")
        (src / "b.py").write_text("b\n", encoding="utf-8")
        rc, out = run(
            str(SCRIPTS / "build_freshness.py"),
            "--source",
            str(src),
            "--artifact",
            str(art),
        )
        assert rc == 1 and "MISSING-ARTIFACT" in out, out

        (src / "b.py").unlink()
        (art / "extra.pyc").write_text("junk\n", encoding="utf-8")
        rc, out = run(
            str(SCRIPTS / "build_freshness.py"),
            "--source",
            str(src),
            "--artifact",
            str(art),
        )
        assert rc == 0 and "ORPHAN" in out, out  # orphan warns only
        rc, out = run(
            str(SCRIPTS / "build_freshness.py"),
            "--source",
            str(src),
            "--artifact",
            str(art),
            "--strict",
        )
        assert rc == 1, out


# -------------------------------------------------------------- session_lint

CLEAN_SESSION = (
    '{"role": "system", "content": "hi"}\n'
    '{"role": "user", "content": "q"}\n'
    '{"role": "assistant", "tool_calls": [{"id": "c1", "function": {"name": "bash", "arguments": "{}"}}]}\n'
    '{"role": "tool", "tool_call_id": "c1", "content": "out"}\n'
)
POISON_NAME = '{"role": "assistant", "tool_calls": [{"id": "c1", "function": {"name": null, "arguments": "{}"}}]}\n'


def test_session_lint_clean_and_poison() -> None:
    with _tmp() as td:
        good = Path(td) / "good.jsonl"
        good.write_text(CLEAN_SESSION, encoding="utf-8")
        rc, out = run(str(SCRIPTS / "session_lint.py"), str(good))
        assert rc == 0, out

        bad = Path(td) / "bad.jsonl"
        bad.write_text(CLEAN_SESSION + POISON_NAME, encoding="utf-8")
        rc, out = run(str(SCRIPTS / "session_lint.py"), str(bad))
        assert rc == 1 and "toolcall-missing-name" in out, out

        corrupt = Path(td) / "corrupt.jsonl"
        corrupt.write_text("{not json\n", encoding="utf-8")
        rc, out = run(str(SCRIPTS / "session_lint.py"), str(corrupt))
        assert rc == 1 and "corrupt-json" in out, out


def test_session_lint_stdin_and_strict() -> None:
    rc, out = run(str(SCRIPTS / "session_lint.py"), "--stdin", input_text=POISON_NAME)
    assert rc == 1 and "toolcall-missing-name" in out, out

    warn_only = (
        '{"role": "assistant", "tool_calls": [{"function": {"name": "bash"}}]}\n'
    )
    rc, out = run(str(SCRIPTS / "session_lint.py"), "--stdin", input_text=warn_only)
    assert rc == 0 and "toolcall-missing-id" in out, out  # warn, not error
    rc, out = run(
        str(SCRIPTS / "session_lint.py"), "--stdin", "--strict", input_text=warn_only
    )
    assert rc == 1, out


def main() -> int:
    tests = [
        v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)
    ]
    failed = 0
    for test in tests:
        try:
            test()
            print(f"[PASS] {test.__name__}")
        except AssertionError as exc:
            failed += 1
            print(f"[FAIL] {test.__name__}: {exc}")
    print(
        f"\n{'ALL PASS' if not failed else f'{failed} FAILED'} ({len(tests)} harness-tool tests)"
    )
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
