"""Tests for the ReproAgent-style persistent implementation contract."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "codemender_tools.py"

from core.implementation_contract import (
    EvidenceItem,
    FileContract,
    ImplementationContract,
    ProvenanceRecord,
    RequirementUnit,
    WorkPackage,
    build_contract_from_text,
    extract_evidence_from_repo,
    extract_hyperparameters,
    extract_metrics,
    extract_named_experiments,
    extract_protocol_obligations,
    extract_result_artifacts,
    infer_requirements_from_text,
    load_contract,
    save_contract,
    strip_rubric_keys,
)

SAMPLE_PAPER = """\
We propose a spectral attention module for graph classification.
We evaluate on Cora dataset and PubMed dataset.
We train for 200 epochs with a learning rate of 0.001 and batch size of 32.
We use a train/validation/test split and report accuracy and F1-score using five random seeds.
Our method outperforms GCN by 12% on Cora (Table 2).
"""

def _simple_contract() -> ImplementationContract:
    req = RequirementUnit(
        requirement_id="REQ-METHOD-001",
        unit_type="method",
        statement="Implement spectral attention.",
        obligations=["implement attention layer"],
        verification_targets=["attention"],
    )
    ev = EvidenceItem(
        evidence_id="EV-001",
        file_path="model.py",
        snippet="def spectral_attention(): ...",
        why_relevant="matches attention keyword",
        matched_keywords=["attention", "spectral"],
    )
    wp = WorkPackage(
        work_package_id="WP-METHOD",
        goal="Implement method",
        requirement_ids=["REQ-METHOD-001"],
        evidence_ids=["EV-001"],
        grounding_status="grounded",
    )
    fc = FileContract(
        target_file="model.py",
        work_package_id="WP-METHOD",
        purpose="attention module",
        requirement_ids=["REQ-METHOD-001"],
        evidence_ids=["EV-001"],
    )
    prov = ProvenanceRecord(
        target_file="model.py",
        work_package_id="WP-METHOD",
        requirement_ids=["REQ-METHOD-001"],
        evidence_ids=["EV-001"],
    )
    return ImplementationContract(
        paper_id="demo-paper",
        requirements=[req],
        evidence=[ev],
        work_packages=[wp],
        file_contracts=[fc],
        provenance=[prov],
    )


def test_infer_requirements_covers_all_extractor_channels():
    datasets = extract_named_experiments(SAMPLE_PAPER)
    assert "Cora" in datasets and "PubMed" in datasets

    hyper = extract_hyperparameters(SAMPLE_PAPER)
    assert any("learning rate" in item for item in hyper)
    assert any("batch size" in item for item in hyper)

    metrics = extract_metrics(SAMPLE_PAPER)
    assert "accuracy" in metrics
    assert "f1-score" in metrics

    protocol = extract_protocol_obligations(SAMPLE_PAPER)
    assert any("split" in item for item in protocol)
    assert any("seeds" in item for item in protocol)

    artifacts = extract_result_artifacts(SAMPLE_PAPER)
    assert "Table 2" in artifacts


def test_infer_requirements_units_are_typed_and_unique():
    units = infer_requirements_from_text(SAMPLE_PAPER)
    assert units, "heuristics should extract at least one requirement"
    ids = [unit.requirement_id for unit in units]
    assert len(ids) == len(set(ids))
    types = {unit.unit_type for unit in units}
    assert {"task", "method", "protocol", "claim", "artifact"} <= types
    for unit in units:
        assert unit.statement.strip()
        assert unit.status == "open"
        assert unit.priority == "must"
    assert any("spectral attention" in unit.statement.lower()
               for unit in units if unit.unit_type == "method")


def test_requirement_unit_validation_rejects_unknown_types():
    with pytest.raises(ValueError):
        RequirementUnit(requirement_id="R1", unit_type="nonsense", statement="x")
    with pytest.raises(ValueError):
        RequirementUnit(requirement_id="R1", unit_type="method", statement="  ")
    with pytest.raises(ValueError):
        RequirementUnit(
            requirement_id="R1", unit_type="method", statement="x", status="bogus"
        )
    with pytest.raises(ValueError):
        WorkPackage(work_package_id="W1", goal="x", grounding_status="bogus")


def test_round_trip_persistence_and_fingerprint(tmp_path):
    contract = _simple_contract()
    path = tmp_path / "nested" / "contract.json"
    save_contract(contract, path)
    loaded = load_contract(path)
    assert loaded.to_dict() == contract.to_dict()
    assert loaded.fingerprint() == contract.fingerprint()

    changed = _simple_contract()
    changed.validation_gates.append("extra gate")
    assert changed.fingerprint() != contract.fingerprint()


def test_coverage_and_clean_contract_has_no_tickets():
    contract = _simple_contract()
    coverage = contract.coverage()
    assert coverage["requirements"] == 1
    assert coverage["requirements_in_file_contracts"] == 1
    assert coverage["coverage_ratio"] == 1.0
    assert contract.repair_tickets() == []
    assert contract.validate()["ok"] is True


def test_repair_tickets_report_gaps_and_unknown_references():
    contract = _simple_contract()
    contract.requirements.append(
        RequirementUnit(
            requirement_id="REQ-CLAIM-001",
            unit_type="claim",
            statement="Report accuracy.",
            expected_artifacts=["Table 2"],
        )
    )
    contract.work_packages.append(
        WorkPackage(
            work_package_id="WP-ORPHAN", goal="nothing", depends_on=["WP-MISSING"]
        )
    )
    contract.file_contracts.append(
        FileContract(
            target_file="ghost.py",
            work_package_id="WP-NOPE",
            purpose="ghost",
            requirement_ids=["REQ-UNKNOWN"],
            evidence_ids=["EV-NOPE"],
        )
    )
    kinds = [ticket.kind for ticket in contract.repair_tickets()]
    assert "uncovered_requirement" in kinds
    assert "orphan_work_package" in kinds
    assert "unknown_reference" in kinds
    validation = contract.validate()
    assert validation["ok"] is False
    assert any("unknown requirement" in error for error in validation["errors"])
    assert any("unknown dependency" in error for error in validation["errors"])


def test_validate_detects_dependency_cycles_and_duplicates():
    contract = ImplementationContract(
        paper_id="p",
        work_packages=[
            WorkPackage(work_package_id="A", goal="a", depends_on=["B"]),
            WorkPackage(work_package_id="B", goal="b", depends_on=["A"]),
        ],
        requirements=[
            RequirementUnit(requirement_id="R1", unit_type="task", statement="one"),
            RequirementUnit(requirement_id="R1", unit_type="task", statement="two"),
        ],
    )
    result = contract.validate()
    assert result["ok"] is False
    assert any("cycle" in error for error in result["errors"])
    assert any("duplicate requirement" in error for error in result["errors"])


def test_strip_rubric_keys_is_recursive_and_selective():
    payload = {
        "experiment_design": {
            "objective": "reproduce Table 2",
            "rubric": "secret grading rubric",
            "rubric_items": ["a", "b"],
            "judge_addendum_1": "extra",
            "paperbench_rubric_summary": "leak",
            "blacklist": ["x"],
            "nested": [{"ok": 1, "rubric_path": "/tmp/r"}],
        },
        "keep": {"value": 3},
    }
    cleaned = strip_rubric_keys(payload)
    design = cleaned["experiment_design"]
    assert design["objective"] == "reproduce Table 2"
    for key in ("rubric", "rubric_items", "judge_addendum_1",
                "paperbench_rubric_summary", "blacklist"):
        assert key not in design
    assert design["nested"] == [{"ok": 1}]
    assert cleaned["keep"] == {"value": 3}


def test_render_keeps_channels_separate_and_bounds_length():
    contract = _simple_contract()
    req_text = contract.render("requirements")
    ev_text = contract.render("evidence")
    both = contract.render("both")
    assert "REQ-METHOD-001" in req_text
    assert "def spectral_attention" not in req_text
    assert "def spectral_attention" in ev_text
    assert "REQ-METHOD-001" in both and "def spectral_attention" in both
    truncated = contract.render("both", max_chars=120)
    assert len(truncated) <= 120
    assert truncated.endswith("[contract truncated]")
    with pytest.raises(ValueError):
        contract.render("other")


def test_extract_evidence_from_repo_matches_keywords(tmp_path):
    (tmp_path / "model.py").write_text(
        "def spectral_attention(graph):\n    return graph\n", encoding="utf-8"
    )
    (tmp_path / "unrelated.txt").write_text("nothing about models\n", encoding="utf-8")
    requirements = infer_requirements_from_text(SAMPLE_PAPER)
    evidence = extract_evidence_from_repo(tmp_path, requirements)
    assert evidence, "expected at least one evidence item"
    paths = [item.file_path for item in evidence]
    assert "model.py" in paths
    first = evidence[0]
    assert first.structural_role == "defines_symbol"
    assert first.evidence_id == "EV-001"
    assert any(keyword in {"spectral", "attention", "graph"} for keyword in first.matched_keywords)


def test_build_contract_from_text_with_repo(tmp_path):
    (tmp_path / "train.py").write_text(
        "def train_accuracy():\n    return 0.0  # Cora accuracy\n", encoding="utf-8"
    )
    contract = build_contract_from_text(
        SAMPLE_PAPER, "demo", repo_root=tmp_path
    )
    assert contract.paper_id == "demo"
    assert contract.requirements
    assert contract.work_packages
    assert all(wp.work_package_id.startswith("WP-") for wp in contract.work_packages)
    assert contract.file_contracts and contract.provenance
    assert any(fc.target_file == "train.py" for fc in contract.file_contracts)
    assert contract.result_targets
    assert contract.validate()["ok"] is True


def test_cli_paper_contract_build_and_render(tmp_path):
    paper_file = tmp_path / "paper.txt"
    paper_file.write_text(SAMPLE_PAPER, encoding="utf-8")
    out = tmp_path / "contract.json"
    proc = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "paper-contract",
            "build",
            "--paper-file",
            str(paper_file),
            "--paper-id",
            "cli-demo",
            "--out",
            str(out),
            "--json",
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["contract"]["paper_id"] == "cli-demo"
    assert payload["coverage"]["requirements"] > 0
    assert out.exists()

    proc = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "paper-contract",
            "render",
            "--contract",
            str(out),
            "--channel",
            "requirements",
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert "Implementation requirements" in proc.stdout

    proc = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "paper-contract",
            "validate",
            "--contract",
            str(out),
            "--json",
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout)["ok"] is True
