"""Tests for the PaperBench-style rubric grader + CORE-Bench capsule helpers."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "codemender_tools.py"

from deepcode_security.replication_grader import (
    DISQUALIFIED_EXPLANATION,
    CapsuleTask,
    GradedRubricNode,
    RubricNode,
    build_criterion_prompt,
    build_file_ranking_prompt,
    build_judge_task_prompt,
    capsule_manifest,
    capsule_prompt,
    code_only,
    compute_agg_stats,
    compute_ars,
    duplicate_with_new_ids,
    grade_rubric,
    grade_with_scores,
    load_graded_tree,
    parse_judge_response,
    per_paper_results,
    reduce_to_category,
    score_from_children,
    total_leaf_weight,
    validate_tree,
    zero_weight_by_category,
)


def _leaf(node_id: str, weight: float, category: str) -> RubricNode:
    return RubricNode(
        node_id, f"Requirement {node_id}", weight, task_category=category
    )


def _tree() -> RubricNode:
    dev = RubricNode(
        "dev",
        "Code development",
        2,
        sub_tasks=(
            _leaf("dev1", 1, "Code Development"),
            _leaf("dev2", 3, "Code Development"),
        ),
    )
    exe = RubricNode(
        "exe", "Execution", 1, sub_tasks=(_leaf("exec1", 1, "Code Execution"),)
    )
    ana = RubricNode(
        "ana", "Analysis", 1, sub_tasks=(_leaf("an1", 1, "Result Analysis"),)
    )
    return RubricNode("root", "Reproduce paper", 1, sub_tasks=(dev, exe, ana))


FULL_SCORES = {"dev1": 1.0, "dev2": (0.5, "half done"), "exec1": 1.0, "an1": 0.0}


def test_rubric_node_validation_rules():
    leaf = _leaf("l", 1, "Code Development")
    assert leaf.is_leaf is True
    with pytest.raises(ValueError):
        RubricNode("l", "x", 1)  # leaf without task_category
    with pytest.raises(ValueError):
        RubricNode("l", "x", 1, task_category="Bogus Category")
    with pytest.raises(ValueError):
        RubricNode("p", "x", 1, sub_tasks=(leaf,), task_category="Code Development")
    with pytest.raises(ValueError):
        RubricNode("n", "x", -1, task_category="Code Development")
    with pytest.raises(ValueError):
        RubricNode("n", "x", True, task_category="Code Development")
    with pytest.raises(ValueError):
        RubricNode("  ", "x", 1, task_category="Code Development")
    with pytest.raises(ValueError):
        RubricNode("n", "  ", 1, task_category="Code Development")
    with pytest.raises(ValueError):
        RubricNode("n", "x", 1, task_category="Code Development",
                   finegrained_task_category="  ")
    parent = RubricNode("p", "parent", 1, sub_tasks=(leaf,))
    assert parent.is_leaf is False
    assert parent.task_category is None


def test_score_from_children():
    a = GradedRubricNode.from_rubric(_leaf("a", 2, "Code Development"), score=1.0)
    b = GradedRubricNode.from_rubric(_leaf("b", 3, "Code Development"), score=0.5)
    assert score_from_children([a, b]) == pytest.approx(0.7)
    zero = GradedRubricNode.from_rubric(_leaf("z", 0, "Code Execution"), score=1.0)
    assert score_from_children([zero]) == 0.0


def test_grade_with_scores_aggregates_tree():
    result = grade_with_scores(_tree(), FULL_SCORES)
    assert result["score"] == pytest.approx(0.5625)
    assert result["num_leaf_nodes"] == 4
    assert result["num_invalid_leaf_nodes"] == 0
    graded = load_graded_tree(result["graded_task_tree"])
    assert graded.score == pytest.approx(0.5625)
    assert graded.find("dev").score == pytest.approx(0.625)
    assert graded.find("dev2").explanation == "half done"
    assert graded.find("dev1").explanation == ""
    # JSON round-trips tuples as lists; list pairs still carry the explanation.
    from_list = grade_with_scores(
        _tree(), {"dev1": 1.0, "dev2": [0.5, "half done"], "exec1": 1.0, "an1": 0.0}
    )
    assert from_list["score"] == pytest.approx(0.5625)
    assert from_list["num_invalid_leaf_nodes"] == 0
    assert load_graded_tree(from_list["graded_task_tree"]).find("dev2").explanation == "half done"
    # Missing scores are invalid and count as 0.
    partial = grade_with_scores(_tree(), {"dev1": 1.0})
    assert partial["num_invalid_leaf_nodes"] == 3
    assert partial["score"] == pytest.approx(0.125)
    # Out-of-range scores are invalid too.
    bad = grade_with_scores(_tree(), {"dev1": 1.5, "dev2": 0.5, "exec1": 1.0, "an1": 0.0})
    assert bad["num_invalid_leaf_nodes"] == 1
    assert bad["score"] == pytest.approx(0.4375)


def test_disqualify_zeroes_leaves_and_recomputes():
    result = grade_with_scores(_tree(), FULL_SCORES)
    graded = load_graded_tree(result["graded_task_tree"])
    dev = graded.find("dev")
    dev.disqualify()
    for leaf_id in ("dev1", "dev2"):
        leaf = graded.find(leaf_id)
        assert leaf.score == 0.0
        assert leaf.explanation == DISQUALIFIED_EXPLANATION
    graded.update_all_grades()
    # root = (2*0 + 1*1.0 + 1*0.0) / 4
    assert graded.score == pytest.approx(0.25)
    single = GradedRubricNode.from_rubric(_tree(), score=0.9)
    leaf = single.find("exec1")
    leaf.disqualify()
    assert leaf.score == 0.0 and leaf.explanation == DISQUALIFIED_EXPLANATION


def test_grade_rubric_calls_judge_with_preceding_criteria():
    calls: list[tuple[str, str, list[str]]] = []

    def judge(node, prompt, preceding):
        calls.append((node.id, prompt, list(preceding)))
        return {"score": 0.5, "explanation": "half", "token_usage": {"total_tokens": 10}}

    result = grade_rubric(_tree(), judge, task_prompt="TASK: reproduce the paper")
    assert result["score"] == pytest.approx(0.5)
    assert result["num_leaf_nodes"] == 4
    assert result["num_invalid_leaf_nodes"] == 0
    assert result["token_usage"] == {"total_tokens": 40}
    assert [call[0] for call in calls] == ["dev1", "dev2", "exec1", "an1"]
    assert calls[0][2][0] == "TASK: reproduce the paper"
    second_prompt = calls[1][1]
    assert "<preceding_criteria>" in second_prompt
    assert "- TASK: reproduce the paper" in second_prompt
    assert "dev1:" in second_prompt
    assert "dev2:" in calls[1][1]
    graded = load_graded_tree(result["graded_task_tree"])
    assert graded.find("dev1").explanation == "half"


def test_grade_rubric_float_judge_invalid_scores_and_max_depth():
    floats = grade_rubric(_tree(), lambda node, prompt, preceding: 0.25)
    assert floats["score"] == pytest.approx(0.25)
    assert floats["num_invalid_leaf_nodes"] == 0
    assert "token_usage" not in floats

    high = grade_rubric(_tree(), lambda node, prompt, preceding: 1.5)
    assert high["num_invalid_leaf_nodes"] == 4
    assert high["score"] == 0.0

    flagged = grade_rubric(
        _tree(), lambda node, prompt, preceding: {"score": 0.8, "valid_score": False}
    )
    assert flagged["num_invalid_leaf_nodes"] == 4
    assert flagged["score"] == 0.0

    non_numeric = grade_rubric(_tree(), lambda node, prompt, preceding: "high")
    assert non_numeric["num_invalid_leaf_nodes"] == 4

    def fail_if_called(node, prompt, preceding):
        raise AssertionError("judge must not be called beyond max_depth")

    shallow = grade_rubric(_tree(), fail_if_called, max_depth=1)
    assert shallow["num_leaf_nodes"] == 0
    assert shallow["score"] == 0.0
    assert load_graded_tree(shallow["graded_task_tree"]).score == 0.0


def test_grade_rubric_code_only_note_in_prompt():
    prompts: list[str] = []

    def judge(node, prompt, preceding):
        prompts.append(prompt)
        return 0.5

    grade_rubric(_tree(), judge, code_only_mode=True)
    assert prompts and all("code-only grading" in prompt for prompt in prompts)


def test_validate_tree_and_duplicate_ids():
    result = validate_tree(_tree())
    assert result == {"ok": True, "errors": [], "nodes": 8}
    dup = RubricNode(
        "root",
        "dup",
        1,
        sub_tasks=(
            _leaf("dup", 1, "Code Development"),
            _leaf("dup", 1, "Code Development"),
        ),
    )
    dup_result = validate_tree(dup)
    assert dup_result["ok"] is False
    assert any("duplicate rubric node id: dup" in error for error in dup_result["errors"])
    bad_leaf = _leaf("x", 1, "Code Development")
    object.__setattr__(bad_leaf, "weight", -1)
    bad_tree = RubricNode("root2", "bad", 1, sub_tasks=(bad_leaf,))
    bad_result = validate_tree(bad_tree)
    assert bad_result["ok"] is False
    assert any("invalid weight" in error for error in bad_result["errors"])


def test_zero_weight_and_code_only_reduction():
    original = _tree()
    zeroed = zero_weight_by_category(original, ["Result Analysis"])
    assert zeroed.find("an1").weight == 0.0
    assert zeroed.find("dev1").weight == 1
    assert original.find("an1").weight == 1

    reduced = code_only(original)
    assert [leaf.id for leaf in reduced.leaf_nodes()] == ["dev1", "dev2", "exec1"]
    assert validate_tree(reduced)["ok"] is True
    scored = grade_with_scores(reduced, {"dev1": 1.0, "dev2": 0.5, "exec1": 1.0})
    assert scored["num_leaf_nodes"] == 3
    assert scored["score"] == pytest.approx(0.75)
    assert total_leaf_weight(reduced) == 5.0

    analysis_only = RubricNode(
        "r", "only analysis", 1, sub_tasks=(_leaf("a", 1, "Result Analysis"),)
    )
    with pytest.raises(ValueError):
        code_only(analysis_only)
    assert reduce_to_category(analysis_only.find("a"), ["Code Development"]) is None


def test_tree_navigation_and_transforms():
    root = _tree()
    assert root.find("dev2").requirements == "Requirement dev2"
    assert root.find("missing") is None
    assert root.find_path_to_descendant("dev2") == ["root", "dev", "dev2"]
    assert root.contains("an1") is True and root.contains("nope") is False
    assert root.get_parent("dev2").id == "dev"
    assert root.get_parent("root") is None
    assert [node.id for node in root.get_prior_nodes("exec1")] == [
        "root", "dev", "dev1", "dev2", "exe"
    ]
    descendants = root.descendants_depth_first()
    assert (root.find("dev"), 1) in descendants
    assert ("dev2", 2) in [(node.id, depth) for node, depth in descendants]

    replaced = root.replace("dev2", root.find("dev2").set_requirements("changed"))
    assert replaced.find("dev2").requirements == "changed"
    assert root.find("dev2").requirements == "Requirement dev2"

    pruned = root.delete("dev2")
    assert pruned.find("dev2") is None
    assert validate_tree(pruned)["ok"] is True
    with pytest.raises(ValueError):
        root.delete("root")

    leaf = root.find("dev1")
    with pytest.raises(ValueError):
        leaf.set_sub_tasks([])
    with pytest.raises(ValueError):
        root.set_task_category("Code Development")
    grown = root.find("dev").add_sub_task(_leaf("dev3", 1, "Code Execution"))
    assert grown.find("dev3") is not None
    child = _leaf("child", 1, "Result Analysis")
    demoted = leaf.add_sub_task(child)
    assert demoted.is_leaf is False
    assert demoted.task_category is None
    assert demoted.find("child") is child
    assert leaf.set_weight(5).weight == 5
    assert leaf.set_id("renamed").id == "renamed"
    assert leaf.set_task_category("Result Analysis").task_category == "Result Analysis"
    round_trip = RubricNode.from_dict(root.to_dict())
    assert round_trip.to_dict() == root.to_dict()


def test_duplicate_with_new_ids():
    dup = duplicate_with_new_ids(_tree())
    ids = [node.id for node, _path in dup.walk()]
    assert ids[0] == "copy_1"
    assert len(ids) == 8 and len(set(ids)) == 8
    assert all(node_id.startswith("copy_") for node_id in ids)
    assert validate_tree(dup)["ok"] is True
    renamed = duplicate_with_new_ids(_tree(), "alt")
    assert all(node_id.startswith("alt") for node_id in
               [node.id for node, _path in renamed.walk()])


def test_judge_prompts():
    default = build_judge_task_prompt()
    assert "reproduce.sh" in default and "reproduce.log" in default
    assert "Only code-related criteria" not in default
    code = build_judge_task_prompt(code_only=True)
    assert "Only code-related criteria" in code
    resourced = build_judge_task_prompt(resources_provided=True)
    assert "allowed to use the provided resources" in resourced

    leaf = _leaf("dev1", 1, "Code Development").set_requirements("Implement attention")
    prompt = build_criterion_prompt(
        leaf, preceding_criteria=["root: reproduce", "dev: code"], code_only=True
    )
    assert "<preceding_criteria>" in prompt and "</preceding_criteria>" in prompt
    assert "- root: reproduce" in prompt
    assert "<criterion>" in prompt and "</criterion>" in prompt
    assert "dev1: Implement attention" in prompt
    assert "Category: Code Development — Does the submission contain code" in prompt
    assert "code-only grading" in prompt
    plain = build_criterion_prompt(leaf)
    assert "(none)" in plain
    assert "code-only grading" not in plain
    analysis = build_criterion_prompt(
        RubricNode("an", "Analyze results", 1, task_category="Result Analysis")
    )
    assert "analyze the results" in analysis

    ranking = build_file_ranking_prompt("Implement attention")
    assert "Rank the files" in ranking
    assert "Criterion: Implement attention" in ranking


def test_parse_judge_response():
    marked = parse_judge_response(
        "# Expectations\nfoo\n# Reality\nbar\n# Score\n0.75\nGood work"
    )
    assert marked["valid_score"] is True
    assert marked["score"] == pytest.approx(0.75)
    assert marked["explanation"] == "Good work"

    sectioned = parse_judge_response(
        "# Score\n0.75\n# Explanation\nThe code runs and reproduces most numbers."
    )
    assert sectioned["score"] == pytest.approx(0.75)
    assert sectioned["explanation"] == "The code runs and reproduces most numbers."

    labelled = parse_judge_response("Score: 0.8\nMostly correct")
    assert labelled["valid_score"] is True
    assert labelled["score"] == pytest.approx(0.8)
    assert labelled["explanation"] == "Mostly correct"

    too_high = parse_judge_response("Score: 1.2")
    assert too_high["valid_score"] is False
    assert too_high["score"] == 1.0

    negative = parse_judge_response("Score: -0.3")
    assert negative["valid_score"] is False
    assert negative["score"] == 0.0

    missing = parse_judge_response("no score section here")
    assert missing["valid_score"] is False
    assert missing["explanation"] == "no score section"

    no_number = parse_judge_response("Score: high")
    assert no_number["valid_score"] is False
    assert no_number["explanation"] == "no number"

    empty = parse_judge_response("")
    assert empty["valid_score"] is False
    assert empty["explanation"] == "empty response"


def test_metrics():
    assert compute_ars([0.2, 0.4]) == pytest.approx(0.3)
    assert compute_ars([{"score": 0.5}, {"score": 1.0}]) == pytest.approx(0.75)
    assert compute_ars([]) is None
    stats = compute_agg_stats([1.0, 2.0, 3.0])
    assert stats["count"] == 3
    assert stats["mean"] == pytest.approx(2.0)
    assert stats["median"] == pytest.approx(2.0)
    assert stats["std"] == pytest.approx(0.816497, rel=1e-4)
    assert stats["min"] == 1.0 and stats["max"] == 3.0
    empty = compute_agg_stats([])
    assert empty["count"] == 0 and empty["mean"] is None and empty["max"] is None
    assert compute_agg_stats([5.0])["std"] == 0.0
    assert per_paper_results({"b": 0.2, "a": 0.8}) == [
        {"paper_id": "a", "score": 0.8},
        {"paper_id": "b", "score": 0.2},
    ]


def test_capsule_task_and_manifest():
    with pytest.raises(ValueError):
        CapsuleTask("t", "c", "expert", "prompt")
    task = CapsuleTask("t1", "cap1", "hard", "Reproduce the paper.", ["out/results.json"])
    assert CapsuleTask.from_dict(task.to_dict()).to_dict() == task.to_dict()
    prompt = capsule_prompt(task)
    assert "Task t1" in prompt and "difficulty: hard" in prompt
    assert "Only the README is provided" in prompt
    assert "Relevant result files: out/results.json" in prompt
    assert "Reproduce the paper." in prompt
    medium = CapsuleTask("t2", "cap2", "medium", "Do it.")
    assert "Dockerfile is provided" in capsule_prompt(medium)
    easy = CapsuleTask("t3", "cap3", "easy", "Answer.")
    assert "already computed" in capsule_prompt(easy)
    manifest = capsule_manifest([easy, task, medium, task.__class__("t4", "c4", "hard", "x")])
    assert manifest["count"] == 4
    assert manifest["by_difficulty"] == {"easy": 1, "medium": 1, "hard": 2}
    assert len(manifest["tasks"]) == 4


def _run_cli(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
        check=False,
    )


def test_cli_replication_grade_smoke(tmp_path):
    rubric_file = tmp_path / "rubric.json"
    rubric_file.write_text(json.dumps(_tree().to_dict()), encoding="utf-8")
    scores_file = tmp_path / "scores.json"
    scores_file.write_text(
        json.dumps({"dev1": 1.0, "dev2": 0.5, "exec1": 1.0, "an1": 0.0}),
        encoding="utf-8",
    )

    proc = _run_cli("replication-grade", "validate", "--rubric", str(rubric_file), "--json")
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout) == {"ok": True, "errors": [], "nodes": 8}

    bad_rubric = tmp_path / "bad_rubric.json"
    bad_rubric.write_text(
        json.dumps(
            {
                "id": "root",
                "requirements": "r",
                "weight": 1,
                "sub_tasks": [
                    {"id": "leaf", "requirements": "x", "weight": 1, "sub_tasks": []}
                ],
            }
        ),
        encoding="utf-8",
    )
    proc = _run_cli("replication-grade", "validate", "--rubric", str(bad_rubric), "--json")
    assert proc.returncode == 2
    assert json.loads(proc.stdout)["ok"] is False

    proc = _run_cli(
        "replication-grade", "score",
        "--rubric", str(rubric_file),
        "--scores", str(scores_file),
        "--json",
    )
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["score"] == pytest.approx(0.5625)
    assert payload["num_leaf_nodes"] == 4
    assert payload["num_invalid_leaf_nodes"] == 0

    proc = _run_cli("replication-grade", "prompts")
    assert proc.returncode == 0, proc.stderr
    assert "reproduce.sh" in proc.stdout and "reproduce.log" in proc.stdout
    proc = _run_cli("replication-grade", "prompts", "--code-only")
    assert "Only code-related criteria" in proc.stdout
    proc = _run_cli("replication-grade", "prompts", "--criterion", "Implement X")
    assert "Criterion: Implement X" in proc.stdout

    proc = _run_cli("replication-grade", "parse", "--text", "Score: 0.5\nOK")
    assert proc.returncode == 0, proc.stderr
    parsed = json.loads(proc.stdout)
    assert parsed["valid_score"] is True
    assert parsed["score"] == pytest.approx(0.5)
    assert parsed["explanation"] == "OK"

    results_file = tmp_path / "results.json"
    results_file.write_text(json.dumps({"p2": 0.4, "p1": 0.2}), encoding="utf-8")
    proc = _run_cli("replication-grade", "ars", "--results", str(results_file), "--json")
    assert proc.returncode == 0, proc.stderr
    ars = json.loads(proc.stdout)
    assert ars["ars"] == pytest.approx(0.3)
    assert ars["stats"]["count"] == 2
    assert [row["paper_id"] for row in ars["per_paper"]] == ["p1", "p2"]

    proc = _run_cli(
        "replication-grade", "capsule-prompt",
        "--task-id", "t1", "--capsule-id", "cap1", "--difficulty", "hard",
        "--prompt", "Do it.",
    )
    assert proc.returncode == 0, proc.stderr
    assert "Task t1" in proc.stdout
    assert "Only the README is provided" in proc.stdout

    tasks_file = tmp_path / "tasks.json"
    tasks_file.write_text(
        json.dumps(
            [
                {"task_id": "t1", "capsule_id": "c1", "difficulty": "easy", "prompt": "a"},
                {"task_id": "t2", "capsule_id": "c2", "difficulty": "hard", "prompt": "b"},
            ]
        ),
        encoding="utf-8",
    )
    proc = _run_cli("replication-grade", "capsule-manifest", "--tasks", str(tasks_file),
                    "--json")
    assert proc.returncode == 0, proc.stderr
    manifest = json.loads(proc.stdout)
    assert manifest["count"] == 2
    assert manifest["by_difficulty"] == {"easy": 1, "medium": 0, "hard": 1}
