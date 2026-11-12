"""Regression tests for the canonical-MCP secret rule (P2-1, 2026-09-14).

``mcp_servers_canonical.json`` is gitignored on this machine, so the tree scan never
listed it -- a plaintext ``postgresql://user:pass@host/db`` sat there unreported while
``scripts/scan_secrets.py`` printed "[OK] No secrets found."  These tests pin both
halves of the fix: the file is scanned explicitly, and the URL-credentials rule stays
scoped to that file (20 legitimate matches elsewhere in the tree).
"""

from __future__ import annotations

import contextlib
import importlib.util
import io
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


def test_scan_canonical_reports_a_credential(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    canonical = tmp_path / "mcp_servers_canonical.json"
    canonical.write_text(
        f'{{\n "postgres": {{"args": [{CREDENTIAL.strip()}]}}\n}}\n', encoding="utf-8"
    )
    monkeypatch.setattr(SCAN, "ROOT", tmp_path)
    monkeypatch.setattr(SCAN, "CANONICAL_PATH", canonical)

    findings = SCAN.scan_canonical([])

    assert [(lineno, name) for _, lineno, name, _ in findings] == [
        (2, "url-credentials")
    ]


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


def test_a_missing_canonical_file_is_silent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(SCAN, "ROOT", tmp_path)
    monkeypatch.setattr(SCAN, "CANONICAL_PATH", tmp_path / "absent.json")

    assert SCAN.scan_canonical([]) == []


def test_the_repo_canonical_file_has_no_inline_credentials() -> None:
    """The acceptance check for P2-1: "${ENV_VAR} only" in the source of truth."""
    if not SCAN.CANONICAL_PATH.is_file():
        pytest.skip("mcp_servers_canonical.json is a local-only file")
    assert SCAN.scan_canonical(SCAN._load_allowlist()) == []


# --- P1a (2026-10-14): jwt rule, anthropic-admin-key precedence, --fail-on gate ---

# The literal matches the scanner's own jwt rule, so it opts out here (the same
# convention as the SKILL_SECRET_* fixtures in test_skill_scan.py).
JWT_FIXTURE = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.abcdefghij0123456789"  # deepcode-scan-ignore
# Runtime concatenation keeps these credential shapes off their own source lines.
ADMIN_KEY_FIXTURE = "sk-ant-admin01-" + "A" * 89 + "AA"
SHORT_ADMIN_FIXTURE = "sk-ant-admin01-" + "s" * 24
GEN_SECRET_LINE = 'secret = "' + "a" * 16 + '"'


def _names(hits: list[tuple[int, str, str]]) -> set[str]:
    return {name for _, name, _ in hits}


def test_a_real_jwt_is_caught() -> None:
    assert "jwt" in _names(SCAN.scan_lines(f'token = "{JWT_FIXTURE}"', []))


@pytest.mark.parametrize(
    "line",
    [
        "short eyJxx.eyJyy.zz tail",  # segments too short
        "base64: e30.eyJhIjoxfQ.c2ln",  # first segment is not base64url eyJ
    ],
)
def test_pseudo_jwts_are_not_caught(line: str) -> None:
    assert "jwt" not in _names(SCAN.scan_lines(line, [])), line


def test_admin_key_rule_wins_over_the_loose_anthropic_rule() -> None:
    """The full-shape rule must not be shadowed by the prefix-only anthropic-key."""
    names = _names(SCAN.scan_lines(f'key = "{ADMIN_KEY_FIXTURE}"', []))
    assert "anthropic-admin-key" in names
    assert "anthropic-key" not in names


def test_a_short_admin_prefix_falls_back_to_anthropic_key() -> None:
    hits = SCAN.scan_lines(f'key = "{SHORT_ADMIN_FIXTURE}"', [])
    assert "anthropic-key" in _names(hits)


def test_every_rule_has_a_confidence_tier() -> None:
    pattern_names = {name for name, _ in SCAN.PATTERNS}
    assert set(SCAN.CONFIDENCE) == pattern_names | {"url-credentials"}


def test_the_confidence_tiers_are_split_sensibly() -> None:
    assert SCAN.CONFIDENCE["jwt"] == "high"
    assert SCAN.CONFIDENCE["anthropic-admin-key"] == "high"
    assert SCAN.CONFIDENCE["url-credentials"] == "high"
    assert SCAN.CONFIDENCE["generic-assignment"] == "normal"


def test_scan_file_accepts_paths_outside_the_repo(tmp_path: Path) -> None:
    """P1a: scan_file used to crash on relative_to() for --path targets outside ROOT."""
    outside = tmp_path / "outside.py"
    outside.write_text(f'token = "{JWT_FIXTURE}"\n', encoding="utf-8")

    hits = SCAN.scan_file(outside, [])

    assert hits
    rel, _, name, _ = hits[0]
    assert name == "jwt"
    assert rel == outside.as_posix()


def _run_main(monkeypatch: pytest.MonkeyPatch, *argv: str) -> int:
    monkeypatch.setattr(sys, "argv", ["scan_secrets.py", *argv])
    with contextlib.redirect_stdout(io.StringIO()):
        return SCAN.main()


def test_the_default_gate_fails_on_any_finding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Backward contract: ANY finding exits 1, high or normal."""
    jwt_file = tmp_path / "jwt.py"
    jwt_file.write_text(f'token = "{JWT_FIXTURE}"\n', encoding="utf-8")
    gen_file = tmp_path / "gen.py"
    gen_file.write_text(GEN_SECRET_LINE + "\n", encoding="utf-8")

    assert _run_main(monkeypatch, "--path", str(jwt_file)) == 1
    assert _run_main(monkeypatch, "--path", str(gen_file)) == 1


def test_fail_on_high_tolerates_normal_hits_but_still_gates_high_ones(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    jwt_file = tmp_path / "jwt.py"
    jwt_file.write_text(f'token = "{JWT_FIXTURE}"\n', encoding="utf-8")
    gen_file = tmp_path / "gen.py"
    gen_file.write_text(GEN_SECRET_LINE + "\n", encoding="utf-8")

    assert _run_main(monkeypatch, "--path", str(gen_file), "--fail-on", "high") == 0
    assert _run_main(monkeypatch, "--path", str(jwt_file), "--fail-on", "high") == 1


def test_an_invalid_fail_on_value_exits_2(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    jwt_file = tmp_path / "jwt.py"
    jwt_file.write_text(f'token = "{JWT_FIXTURE}"\n', encoding="utf-8")

    assert _run_main(monkeypatch, "--path", str(jwt_file), "--fail-on", "bogus") == 2
