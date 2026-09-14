"""Regression tests for the canonical-MCP secret rule (P2-1, 2026-09-14).

``mcp_servers_canonical.json`` is gitignored on this machine, so the tree scan never
listed it -- a plaintext ``postgresql://user:pass@host/db`` sat there unreported while
``scripts/scan_secrets.py`` printed "[OK] No secrets found."  These tests pin both
halves of the fix: the file is scanned explicitly, and the URL-credentials rule stays
scoped to that file (20 legitimate matches elsewhere in the tree).
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _load(name: str, filename: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / filename)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


SCAN = _load("scan_secrets_under_test", "scan_secrets.py")

CREDENTIAL = '  "postgresql://postgres:postgres@localhost:5432/claude_analytics"'


def test_a_password_in_a_url_is_caught() -> None:
    assert SCAN.URL_CREDENTIALS.search(CREDENTIAL)


def test_env_placeholders_are_not_caught() -> None:
    """``${VAR}`` is the supported form (scripts/sync_mcp_config.py expands it)."""
    for line in (
        '"postgresql://${POSTGRES_DSN}"',
        '"postgresql://user:${POSTGRES_PASSWORD}@localhost:5432/db"',
        '"${MYSQL_URL}"',
        '"postgresql://localhost:5432/analytics"',
    ):
        assert SCAN.URL_CREDENTIALS.search(line) is None, line


def test_the_url_rule_is_not_applied_tree_wide() -> None:
    """It must stay out of PATTERNS: on 2026-09-14 the shape matched 17 vendored
    sqlmap files and 4 intentional test fixtures, and one real finding."""
    assert "url-credentials" not in {name for name, _ in SCAN.PATTERNS}


def test_scan_canonical_reports_a_credential(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    canonical = tmp_path / "mcp_servers_canonical.json"
    canonical.write_text(f'{{\n "postgres": {{"args": [{CREDENTIAL.strip()}]}}\n}}\n', encoding="utf-8")
    monkeypatch.setattr(SCAN, "ROOT", tmp_path)
    monkeypatch.setattr(SCAN, "CANONICAL_PATH", canonical)

    findings = SCAN.scan_canonical([])

    assert [(lineno, name) for _, lineno, name, _ in findings] == [(2, "url-credentials")]


def test_scan_canonical_accepts_placeholders_and_ignores(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    canonical = tmp_path / "mcp_servers_canonical.json"
    canonical.write_text(
        '{\n "postgres": {"args": ["postgresql://${POSTGRES_DSN}"]},\n'
        ' "legacy": {"args": ["postgresql://a:b@host/db"]}  # deepcode-scan-ignore\n}\n',
        encoding="utf-8",
    )
    monkeypatch.setattr(SCAN, "ROOT", tmp_path)
    monkeypatch.setattr(SCAN, "CANONICAL_PATH", canonical)

    assert SCAN.scan_canonical([]) == []


def test_a_missing_canonical_file_is_silent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(SCAN, "ROOT", tmp_path)
    monkeypatch.setattr(SCAN, "CANONICAL_PATH", tmp_path / "absent.json")

    assert SCAN.scan_canonical([]) == []


def test_the_repo_canonical_file_has_no_inline_credentials() -> None:
    """The acceptance check for P2-1: "${ENV_VAR} only" in the source of truth."""
    if not SCAN.CANONICAL_PATH.is_file():
        pytest.skip("mcp_servers_canonical.json is a local-only file")
    assert SCAN.scan_canonical(SCAN._load_allowlist()) == []
