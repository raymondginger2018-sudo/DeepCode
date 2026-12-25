"""Finding triage: hard exclusions, confidence, dedup, novelty, judge."""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from deepcode_security.bounty_triage import (
    DEFAULT_MIN_CONFIDENCE,
    HardExclusionRules,
    JudgeVerdict,
    confidence_ok,
    deduplicate_findings,
    finding_signature,
    judge_finding,
    normalized_confidence,
    path_commits_since,
    rule_family,
    triage_findings,
)


def _finding(**overrides):
    base = {
        "tool": "semgrep",
        "rule_id": "python.lang.security.audit.eval",
        "title": "Use of eval with user input",
        "severity": "high",
        "file": "app/views.py",
        "line": 42,
        "message": "User input reaches eval().",
    }
    base.update(overrides)
    return base


def test_hard_exclusions_filter_common_noise(tmp_path: Path) -> None:
    rules = HardExclusionRules()
    (tmp_path / "gen.py").write_text(
        "# @generated - do not edit\nx = 1\n", encoding="utf-8"
    )
    (tmp_path / "real.py").write_text("print('ok')\n", encoding="utf-8")

    cases = [
        (_finding(file="package-lock.json"), "lockfile"),
        (_finding(file="static/app.min.js"), "minified_or_generated_artifact"),
        (_finding(file="node_modules/pkg/index.js"), "vendored_or_build_output"),
        (_finding(file="README.md"), "documentation"),
        (
            _finding(message="Hardcoded example API key AKIAIOSFODNN7EXAMPLE"),
            "placeholder_credential",
        ),
        (_finding(title="Denial of service via unbounded regex"), "denial_of_service"),
        (_finding(title="Open redirect in login"), "open_redirect"),
        (
            _finding(title="Theoretical SQL injection best-practice issue"),
            "theoretical_or_best_practice",
        ),
        (_finding(message="only in tests"), "test_mock_only"),
    ]
    for finding, expected_rule in cases:
        match = rules.check(finding)
        assert match is not None and match.rule == expected_rule, (finding, match)

    assert (
        rules.check(_finding(file="gen.py"), repo_root=tmp_path).rule
        == "generated_header"
    )
    assert rules.check(_finding(file="real.py"), repo_root=tmp_path) is None
    assert rules.check(_finding()) is None


def test_confidence_gate_normalizes_and_allows_missing() -> None:
    assert DEFAULT_MIN_CONFIDENCE == 80
    assert normalized_confidence({}) is None
    assert normalized_confidence({"confidence": 0.85}) == 85
    assert normalized_confidence({"confidence": 80}) == 80
    assert normalized_confidence({"confidence": "bogus"}) is None

    assert confidence_ok({}) is True
    assert confidence_ok({"confidence": 85}) is True
    assert confidence_ok({"confidence": 79}) is False
    assert confidence_ok({"confidence": 0.79}) is False


def test_rule_family_and_signature_dedup_keep_strongest() -> None:
    assert rule_family({"rule_id": "python.lang.security.audit.eval"}) == "eval"
    assert rule_family({"rule_id": "lang.security.eval"}) == "eval"
    assert rule_family({"rule_id": "B602"}) == "b602"
    assert rule_family({"title": "SQL Injection!"}) == "sql-injection"

    weak = _finding(severity="low", title="eval")
    strong = _finding(
        severity="critical", title="eval with command input", tool="bandit"
    )
    other = _finding(rule_id="B602", file="app/run.py", line=7)

    unique, duplicates = deduplicate_findings([weak, strong, other])

    assert len(unique) == 2
    assert len(duplicates) == 1
    assert unique[0]["severity"] == "critical"
    assert unique[0]["title"] == "eval with command input"
    assert unique[0]["duplicates"][0]["severity"] == "low"
    assert duplicates[0]["severity"] == "low"
    assert "duplicate_of" in duplicates[0]
    assert finding_signature(weak) == finding_signature(strong)


def test_judge_new_better_skip_and_fail_open_new() -> None:
    existing = _finding(severity="medium", confidence=85)
    base = _finding(severity="medium", confidence=85)

    assert (
        judge_finding(_finding(file="other.py"), [existing]).verdict is JudgeVerdict.NEW
    )
    assert (
        judge_finding(_finding(severity="high"), [existing]).verdict
        is JudgeVerdict.DUP_BETTER
    )
    assert judge_finding(base, [existing]).verdict is JudgeVerdict.DUP_SKIP
    assert (
        judge_finding(_finding(severity="low"), [existing]).verdict
        is JudgeVerdict.DUP_SKIP
    )

    def broken(_finding):
        raise RuntimeError("boom")

    decision = judge_finding(base, [existing], signature_fn=broken)
    assert decision.verdict is JudgeVerdict.NEW
    assert "failed open" in decision.rationale


def _init_repo(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    env_cmds = [
        ["git", "init", "-q"],
        ["git", "config", "user.email", "test@example.invalid"],
        ["git", "config", "user.name", "Test"],
        ["git", "config", "commit.gpgsign", "false"],
    ]
    for cmd in env_cmds:
        subprocess.run(cmd, cwd=path, check=True, capture_output=True, text=True)
    (path / "changed.py").write_text("x = 1\n", encoding="utf-8")
    (path / "same.py").write_text("y = 2\n", encoding="utf-8")
    subprocess.run(
        ["git", "add", "."], cwd=path, check=True, capture_output=True, text=True
    )
    subprocess.run(
        ["git", "commit", "-q", "-m", "base"],
        cwd=path,
        check=True,
        capture_output=True,
        text=True,
    )
    (path / "changed.py").write_text("x = 2\n", encoding="utf-8")
    subprocess.run(
        ["git", "add", "."], cwd=path, check=True, capture_output=True, text=True
    )
    subprocess.run(
        ["git", "commit", "-q", "-m", "touch changed"],
        cwd=path,
        check=True,
        capture_output=True,
        text=True,
    )


def test_novelty_precheck_uses_git_history_and_fails_open(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)

    changed = path_commits_since(repo, "HEAD~1", "changed.py")
    same = path_commits_since(repo, "HEAD~1", "same.py")
    assert changed and "touch changed" in changed[0]
    assert same == []
    assert path_commits_since(repo, "does-not-exist", "changed.py") is None
    assert path_commits_since(repo, "HEAD~1", "../escape.py") is None

    findings = [
        _finding(file="changed.py"),
        _finding(file="same.py", line=1),
        _finding(file="missing.py"),
    ]
    result = triage_findings(
        findings,
        repo_root=repo,
        novelty_ref="HEAD~1",
    )
    kept_files = [item["file"] for item in result.kept]
    assert "changed.py" in kept_files
    assert "same.py" not in kept_files
    assert any(item["excluded_by"] == "not_novel" for item in result.excluded)


def test_triage_findings_pipeline_counts_and_existing_judge() -> None:
    existing = [
        _finding(severity="medium", confidence=95),
        _finding(file="dup2.py", rule_id="B301", severity="high"),
    ]
    findings = [
        _finding(file="package-lock.json"),
        _finding(confidence=60),
        _finding(severity="high", title="eval dup"),
        _finding(severity="low", title="eval weaker"),
        _finding(file="other.py", rule_id="B602", severity="medium"),
        _finding(file="dup2.py", rule_id="B301", severity="low"),
    ]

    result = triage_findings(findings, existing=existing)

    assert result.summary()["raw"] == 6
    assert result.summary()["kept"] == 2
    assert result.summary()["excluded"] == 2
    assert result.summary()["duplicates"] == 2
    assert result.summary()["judged_duplicate_skip"] == 1
    kept_files = sorted(item["file"] for item in result.kept)
    assert kept_files == ["app/views.py", "other.py"]
    verdicts = {d["verdict"] for d in result.decisions}
    assert "DUP_SKIP" in verdicts
    assert "NEW" in verdicts
    assert "DUP_BETTER" in verdicts


def test_sast_scan_main_applies_triage_and_can_disable(
    tmp_path: Path, capsys, monkeypatch
) -> None:
    spec = importlib.util.spec_from_file_location(
        "bounty_sast_scan_triage_test", ROOT / "bounty" / "tools" / "sast_scan.py"
    )
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)

    raw = [
        _finding(file="package-lock.json"),
        _finding(confidence=40),
        _finding(severity="high"),
        _finding(severity="low"),
    ]

    def fake_run_bandit(target, out, timeout):
        return {
            "status": "ok",
            "rc": 0,
            "count": len(raw),
            "duration_s": 0.01,
            "error": "",
            "findings": [dict(item) for item in raw],
            "sarif": None,
        }

    monkeypatch.setattr(module, "run_bandit", fake_run_bandit)
    target = tmp_path / "target"
    target.mkdir()

    rc = module.main(
        [str(target), "--only", "bandit", "--out", str(tmp_path / "out1"), "--json"]
    )
    assert rc == 0
    report = json.loads(capsys.readouterr().out)
    assert report["triage"]["raw"] == 4
    assert report["triage"]["kept"] == 1
    assert report["triage"]["excluded"] == 2
    assert report["triage"]["duplicates"] == 1
    saved = json.loads(
        (tmp_path / "out1" / "sast_findings.json").read_text(encoding="utf-8")
    )
    assert saved["triage"]["kept"] == 1

    rc = module.main(
        [
            str(target),
            "--only",
            "bandit",
            "--out",
            str(tmp_path / "out2"),
            "--json",
            "--no-triage",
        ]
    )
    assert rc == 0
    raw_report = json.loads(capsys.readouterr().out)
    assert raw_report["triage"]["kept"] == 4
    assert len(raw_report["findings"]) == 4


def test_triage_prompt_template_has_confidence_bar() -> None:
    text = (ROOT / "bounty" / "prompts" / "triage_confidence.md").read_text(
        encoding="utf-8"
    )
    assert "80%" in text
    assert "Hard exclusions" in text
    assert "untrusted data" in text


def test_mcp_imports_run_triage_by_default() -> None:
    """bounty_import_sarif / bounty_import_findings apply triage unless opted out."""

    import importlib
    import sys

    root = Path(__file__).resolve().parents[1]
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))
    bm = importlib.import_module("deepcode_security.mcp_servers.bounty_mcp")
    doc = {
        "version": "2.1.0",
        "runs": [
            {
                "tool": {"driver": {"name": "scanner"}},
                "results": [
                    {
                        "ruleId": "CWE-79",
                        "level": "error",
                        "message": {"text": "xss in template"},
                        "locations": [
                            {
                                "physicalLocation": {
                                    "artifactLocation": {"uri": "src/a.py"},
                                    "region": {"startLine": 10},
                                }
                            }
                        ],
                    },
                    {
                        "ruleId": "CWE-1004",
                        "level": "warning",
                        "message": {"text": "open redirect in login"},
                        "locations": [
                            {
                                "physicalLocation": {
                                    "artifactLocation": {"uri": "src/b.py"},
                                    "region": {"startLine": 2},
                                }
                            }
                        ],
                    },
                ],
            }
        ],
    }
    res = json.loads(bm.bounty_import_sarif(json.dumps(doc)))
    assert res["ok"] and res["raw_count"] == 2 and res["count"] == 1
    assert res["triage"]["excluded"] == 1
    raw = json.loads(bm.bounty_import_sarif(json.dumps(doc), triage=False))
    assert raw["count"] == 2 and "triage" not in raw

    payload = json.dumps(
        [
            {
                "title": "real xss",
                "severity": "high",
                "file_path": "app/views.py",
                "line": 3,
            },
            {
                "title": "open redirect",
                "severity": "medium",
                "file_path": "app/login.py",
                "line": 4,
            },
        ]
    )
    imported = json.loads(bm.bounty_import_findings(payload, source="nuclei"))
    assert imported["ok"] and imported["raw_count"] == 2 and imported["count"] == 1
    assert imported["accepted"][0]["title"] == "real xss"
