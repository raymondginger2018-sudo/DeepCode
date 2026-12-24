"""ORG_CONTEXT.md: per-program organisation context (template/parser/veto/slice).

Cloudflare's bounty agents load an ORG-CONTEXT file next to the target so a
reviewer knows the program's own In/Out of scope, reporting and triage rules.
This module anchors the parser, the Out-of-scope veto with its two exceptions,
the verifier slice, and the ``org-context`` / ``release-verify`` CLI surfaces.
"""

from __future__ import annotations

import hashlib
import io
import json
import subprocess
import sys
import tarfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.org_context import (  # noqa: E402
    FILENAME,
    find_org_context,
    load_org_context,
    org_veto,
    parse_org_context,
    render_org_context,
    verifier_context,
    write_template,
)

SCRIPT = ROOT / "scripts" / "codemender_tools.py"


def _run_cli(*args: str):
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        timeout=120,
        stdin=subprocess.DEVNULL,
    )


def test_template_roundtrip(tmp_path):
    path = write_template(tmp_path / FILENAME, "acme")
    assert path.name == "ORG_CONTEXT.md"
    ctx = load_org_context(path)
    assert ctx.name == "acme"
    assert ctx.program["name"] == "acme"
    assert any("self-XSS" in item for item in ctx.out_of_scope)
    assert ctx.preferences and ctx.constraints and ctx.reporting
    again = parse_org_context(render_org_context(ctx))
    assert again.name == "acme"
    assert again.program == ctx.program
    assert again.out_of_scope == ctx.out_of_scope
    assert again.preferences == ctx.preferences
    assert again.constraints == ctx.constraints


def test_parse_tolerates_numbered_bold_and_section_aliases():
    text = (
        "# ORG-CONTEXT: demo\n\n"
        "## Rules\n\n1. **No DoS**: nothing that degrades service\n\n"
        "## Triage preferences\n- control vs attack pair\n\n"
        "## Reporting\n* one report per root cause\n"
    )
    ctx = parse_org_context(text)
    assert ctx.name == "demo"
    assert any("No DoS" in item for item in ctx.constraints)
    assert ctx.preferences == ["control vs attack pair"]
    assert ctx.reporting == ["one report per root cause"]


def test_org_veto_and_exceptions():
    ctx = parse_org_context(
        "# Org context: p\n\n## Out of scope\n\n"
        "- self-XSS\n- missing security headers without an exploitation path\n"
    )
    candidate = {
        "title": "missing security headers without an exploitation path",
        "severity": "low",
    }
    veto = org_veto(candidate, ctx)
    assert veto["veto"] is True
    assert "missing security headers" in veto["entry"]
    # high/critical severity with a complete source path overrides a stale entry
    high = dict(candidate, severity="high")
    override = org_veto(high, ctx)
    assert override["veto"] is False
    assert override["exception"] == "high_severity_complete_path"
    # ...but an incomplete source path does not
    assert org_veto(high, ctx, complete_source_path=False)["veto"] is True
    # the source contradicts the entry
    contradict = org_veto(candidate, ctx, source_contradicts=True)
    assert contradict["veto"] is False
    assert contradict["exception"] == "source_contradicts"
    # an unrelated finding is never vetoed
    unrelated = {"title": "SQL injection in login", "severity": "low"}
    assert org_veto(unrelated, ctx)["veto"] is False


def test_find_and_verifier_slice(tmp_path):
    assert find_org_context(tmp_path) is None
    assert find_org_context(None, "") is None
    write_template(tmp_path / FILENAME, "x")
    ctx = find_org_context(tmp_path / "missing", tmp_path)
    assert ctx is not None and ctx.name == "x"
    slice_ = verifier_context(ctx)
    assert set(slice_) == {"program", "out_of_scope", "preferences", "constraints"}
    assert "reporting" not in slice_ and "notes" not in slice_
    assert verifier_context(ctx.to_dict()) == slice_


def test_cli_org_context_write_parse_and_veto(tmp_path):
    path = tmp_path / FILENAME
    proc = _run_cli("org-context", str(path), "--write", "--name", "cli-org")
    assert proc.returncode == 0, proc.stderr
    assert path.is_file()

    proc = _run_cli("org-context", str(path), "--json")
    assert proc.returncode == 0, proc.stderr
    data = json.loads(proc.stdout)
    assert data["name"] == "cli-org"
    assert data["out_of_scope"]

    finding = tmp_path / "f.json"
    finding.write_text(
        json.dumps({"title": "self-XSS in profile settings", "severity": "low"}),
        encoding="utf-8",
    )
    proc = _run_cli("org-context", str(path), "--veto", str(finding))
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout)["veto"] is True

    high = tmp_path / "high.json"
    high.write_text(
        json.dumps({"title": "self-XSS in profile settings", "severity": "critical"}),
        encoding="utf-8",
    )
    proc = _run_cli("org-context", str(path), "--veto", str(high), "--incomplete-path")
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout)["veto"] is True
    proc = _run_cli("org-context", str(path), "--veto", str(high))
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout)["veto"] is False


def _tar_bytes(entries):
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        for name, data in entries:
            info = tarfile.TarInfo(name=name)
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


def test_cli_release_verify_ok_and_failure(tmp_path):
    payload = _tar_bytes([("pkg/app.txt", b"hello")])
    archive = tmp_path / "release.tar.gz"
    archive.write_bytes(payload)
    digest = hashlib.sha256(payload).hexdigest()

    proc = _run_cli(
        "release-verify",
        str(archive),
        "--sha256",
        digest,
        "--installed-version",
        "1.0.0",
        "--manifest-version",
        "1.1.0",
        "--json",
        "--extract",
        str(tmp_path / "out"),
    )
    assert proc.returncode == 0, proc.stderr
    result = json.loads(proc.stdout)
    assert result["ok"] is True
    assert result["extracted"] == ["pkg/app.txt"]
    assert (tmp_path / "out" / "pkg" / "app.txt").read_bytes() == b"hello"

    bad_digest = _run_cli(
        "release-verify",
        str(archive),
        "--sha256",
        "00" * 32,
        "--installed-version",
        "1.0.0",
        "--manifest-version",
        "1.1.0",
        "--json",
    )
    assert bad_digest.returncode == 1
    assert json.loads(bad_digest.stdout)["ok"] is False
