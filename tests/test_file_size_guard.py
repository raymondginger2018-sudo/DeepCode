"""Tests for the fail-closed file-size debt guard."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "check_file_sizes.py"


def _load_script():
    spec = importlib.util.spec_from_file_location(
        "deepcode_test_check_file_sizes",
        SCRIPT,
    )
    if spec is None or spec.loader is None:  # pragma: no cover - static path
        raise RuntimeError(f"could not load {SCRIPT}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


guard = _load_script()


def _prepare(monkeypatch, tmp_path, *, source: str, allowlist: str):
    (tmp_path / "big.py").write_text(source, encoding="utf-8")
    allowlist_path = tmp_path / ".size-allowlist"
    allowlist_path.write_text(allowlist, encoding="utf-8")
    monkeypatch.setattr(guard, "ROOT", tmp_path)
    monkeypatch.setattr(guard, "ALLOWLIST_PATH", allowlist_path)
    monkeypatch.setattr(guard, "DEFAULT_LIMIT", 2)
    monkeypatch.setattr(guard, "_tracked_python_files", lambda: ["big.py"])
    monkeypatch.setattr(guard.sys, "argv", ["check_file_sizes.py"])


def test_allowlisted_file_at_its_recorded_ceiling_passes(
    monkeypatch,
    tmp_path,
    capsys,
):
    _prepare(
        monkeypatch,
        tmp_path,
        source="one\ntwo\nthree\n",
        allowlist="big.py  # 3 known debt\n",
    )

    assert guard.main() == 0
    assert "ceiling 3" in capsys.readouterr().out


def test_allowlisted_file_cannot_grow_past_its_ceiling(
    monkeypatch,
    tmp_path,
    capsys,
):
    _prepare(
        monkeypatch,
        tmp_path,
        source="one\ntwo\nthree\nfour\n",
        allowlist="big.py  # 3 known debt\n",
    )

    assert guard.main() == 1
    assert "3" in capsys.readouterr().out


def test_new_oversized_file_fails(monkeypatch, tmp_path):
    _prepare(
        monkeypatch,
        tmp_path,
        source="one\ntwo\nthree\n",
        allowlist="",
    )

    assert guard.main() == 1


def test_unreadable_tracked_file_fails_closed(monkeypatch, tmp_path, capsys):
    _prepare(
        monkeypatch,
        tmp_path,
        source="one\n",
        allowlist="",
    )
    monkeypatch.setattr(
        guard,
        "_count_lines",
        lambda _path: (_ for _ in ()).throw(PermissionError("denied")),
    )

    assert guard.main() == 1
    assert "could not be read" in capsys.readouterr().err


def test_malformed_allowlist_fails(monkeypatch, tmp_path, capsys):
    _prepare(
        monkeypatch,
        tmp_path,
        source="one\n",
        allowlist="big.py  # no-ceiling\n",
    )

    assert guard.main() == 1
    assert "maximum-lines" in capsys.readouterr().err
