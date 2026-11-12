"""Tests for the local-path hygiene check (scripts/check_local_paths.py).

The check exists because DEEPCODE contributes upstream: an absolute path from
the developer's machine in a diff names the user account and the private
fork's directory layout. It reads added lines only and has a small allowlist,
so these tests care as much about what it *does not* flag as about what it
does — a hygiene check that fires on ordinary documentation gets bypassed.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.check_local_paths import _PATTERNS, _is_allowlisted, scan


def _rules_for(line: str) -> list[str]:
    return [rule for _path, _line, rule, _snippet in scan([("f.py", 1, line)])]


@pytest.mark.parametrize(
    "line",
    [
        r'workdir = "C:\deepcode\core"',
        r'workdir = "C:\\deepcode\\core"',
        r"F:\DEEPCODE\core\harness",
        r"C:\DS-HARNESS\.dsh",
        r'profile = "C:\Users\Some User\AppData\Roaming"',
        "/f/DEEPCODE/core",
        # file:// keeps matching: the slash before the drive segment is a
        # plain slash, not a word character, so the boundary still holds.
        "open file:///f/DEEPCODE/notes.md",
    ],
)
def test_local_layout_is_flagged(line):
    assert _rules_for(line), f"expected a finding for {line!r}"


@pytest.mark.parametrize(
    "line",
    [
        "import requests  # relative path: core/harness/shell.py",
        'home = "/home/dev/project"',
        'root = "/usr/local/share"',
        "see docs/PR8-Claude-Code-Improvements-Schematic.md",
        "a purely ordinary line of prose",
        "",
        # Badge/CDN URLs: the version segment of the PyPI badge looks like an
        # msys mount when the slash is read out of context. Regression: these
        # four README lines blocked the fork-to-master merge (2026-11-11).
        '<img src="https://img.shields.io/pypi/v/deepcode-hku.svg">',
        '<a href="https://pypi.org/project/deepcode-hku/">pkg</a>',
        # A remote URL path is not this machine either.
        "docs live at https://host.example/f/DEEPCODE/pages",
    ],
)
def test_ordinary_content_is_not_flagged(line):
    assert _rules_for(line) == [], f"unexpected finding for {line!r}"


def test_finding_reports_the_matched_text_not_the_whole_line():
    findings = scan([("f.py", 7, r'x = "C:\deepcode\core\harness"')])
    assert len(findings) == 1
    path, line_no, rule, snippet = findings[0]
    assert (path, line_no) == ("f.py", 7)
    assert rule == "workspace-root"
    assert snippet.lower().startswith("c:\\deepcode")


def test_allowlist_matches_exact_path_and_directory_prefix():
    assert _is_allowlisted(
        "docs/ROUTER_SUPPLY_CHAIN_HARDENING.md", "docs/ROUTER_SUPPLY_CHAIN_HARDENING.md"
    )
    assert _is_allowlisted("docs/sub/page.md", "docs")
    assert not _is_allowlisted("docs_other/page.md", "docs")
    assert not _is_allowlisted("core/config.py", "docs")


def test_every_pattern_has_a_name():
    assert all(name and pattern for name, pattern in _PATTERNS)


def test_scan_handles_many_lines_without_crossing_them():
    lines = [
        ("a.py", 1, "clean"),
        ("a.py", 2, r'p = "C:\deepcode"'),
        ("a.py", 3, "clean again"),
    ]
    findings = scan(lines)
    assert len(findings) == 1
    assert findings[0][1] == 2


def test_staged_parse_keeps_file_path_so_allowlist_can_match(monkeypatch):
    """Regression: a ``+++ b/...`` file header used to be skip-continued, so
    ``current_path`` stayed empty for every staged row and a
    ``.local-paths-allowlist`` entry could never match under ``--staged``
    (invisible until a first-ever file add quoted local paths).
    """
    import scripts.check_local_paths as guard

    diff = (
        "diff --git a/core/app.py b/core/app.py\n"
        "new file mode 100644\n"
        "--- /dev/null\n"
        "+++ b/core/app.py\n"
        "@@ -0,0 +1,3 @@\n"
        "+first\n"
        "+second\n"
        "+third\n"
    )

    class _Result:
        stdout = diff

    monkeypatch.setattr(guard.subprocess, "run", lambda *a, **k: _Result())
    rows = guard._staged_changed_lines()
    assert [text for _path, _n, text in rows] == ["first", "second", "third"]
    assert {path for path, _n, _text in rows} == {"core/app.py"}
    assert [n for _path, n, _text in rows] == [1, 2, 3]
