"""bounty_r7_tools — R7 Codex Security / Claude Security patterns on the bounty MCP surface.

Registered onto the same ``FastMCP`` instance as ``bounty_mcp`` (group ``r7``).
All tools are JSON-in / JSON-out and stateless (state is passed in payloads):

* ``deepcode_security.candidate_ledger``     -> ``bounty_candidate_ledger``
* ``deepcode_security.severity_vote``        -> ``bounty_severity_vote``
* ``deepcode_security.dedupe_policy``        -> ``bounty_dedupe_decide``
* ``deepcode_security.scan_seal``            -> ``bounty_scan_seal``
* ``deepcode_security.finding_panel``        -> ``bounty_panel_verdict``
* ``core.patch_claims``         -> ``bounty_patch_review``
* ``deepcode_security.scanner_import_gate``  -> ``bounty_import_gate``
* ``deepcode_security.skill_trust``          -> ``bounty_skill_trust``
"""

from __future__ import annotations

import json
from typing import Any

from deepcode_security.candidate_ledger import CandidateLedger
from deepcode_security.dedupe_policy import resolve_pairs
from deepcode_security.finding_panel import (
    derive_verdict,
    grade_finding,
    tally_panel,
    verification_summary,
)
from core.patch_claims import evaluate_patch_review, render_patch_header
from deepcode_security.scan_seal import (
    clean_scan_conclusion,
    scan_exit_code,
    seal_scan,
    verify_seal,
)
from deepcode_security.multi_pass_patch import (
    MultiPassConfig,
    MultiPassFlow,
    blind_reviewer_brief,
    score_round,
)
from deepcode_security.scanner_import_gate import check_import_rows
from deepcode_security.severity_vote import (
    build_reviewer_brief,
    review_record,
    tally_votes,
    verify_record_binding,
)
from deepcode_security.skill_trust import review_skill


def _ok(**kw: Any) -> str:
    return json.dumps({"ok": True, **kw}, ensure_ascii=False)


def _err(message: str, **kw: Any) -> str:
    return json.dumps({"ok": False, "error": message, **kw}, ensure_ascii=False)


def _payload(raw: str) -> tuple[dict[str, Any] | None, str | None]:
    if not (raw or "").strip():
        return {}, None
    try:
        data = json.loads(raw)
    except ValueError as exc:
        return None, f"invalid payload JSON: {exc}"
    if not isinstance(data, dict):
        return None, "payload must be a JSON object"
    return data, None


def _ledger_from(data: dict[str, Any]) -> CandidateLedger:
    ledger = CandidateLedger()
    for item in data.get("candidates") or data.get("ledger") or []:
        if isinstance(item, dict) and item.get("candidate_id"):
            ledger.add(
                candidate_id=str(item["candidate_id"]),
                title=str(item.get("title") or ""),
                file_path=str(item.get("file_path") or ""),
                line=int(item.get("line") or 0),
                identity=str(item.get("identity") or ""),
            )
            cand = ledger.candidates[str(item["candidate_id"])]
            for key in (
                "disposition",
                "disposition_reason",
                "validation_source",
                "attack_path_decision",
                "attack_path_reason",
            ):
                if key in item:
                    setattr(cand, key, str(item.get(key) or ""))
    return ledger


def _ledger_out(ledger: CandidateLedger) -> dict[str, Any]:
    return {
        "candidates": [c.to_dict() for c in ledger.candidates.values()],
        "summary": ledger.summary(),
    }


def register(mcp: Any) -> None:
    """Register the R7 tools on an existing FastMCP instance."""

    @mcp.tool()
    def bounty_candidate_ledger(action: str, payload: str = "") -> str:
        """Candidate ledger with exact-once dispositions (reportable/suppressed/not_applicable/deferred). payload JSON.

        action:
          validate    — {"candidates": [...], "updates": [{"candidate_id","disposition","reason"}]}
          attack-path — {"candidates": [...], "updates": [{"candidate_id","decision":"chained|standalone|dismissed"}]}
          add         — {"candidates": [...], "new": [{"title","file_path","line"}]}
        A write with a missing/repeated/unknown candidate id is rejected in full.
        """
        action = (action or "").strip().lower()
        data, err = _payload(payload)
        if err:
            return _err(err)
        assert data is not None
        ledger = _ledger_from(data)
        if action == "add":
            for item in data.get("new") or []:
                if isinstance(item, dict):
                    ledger.add(
                        title=str(item.get("title") or ""),
                        file_path=str(item.get("file_path") or ""),
                        line=int(item.get("line") or 0),
                        identity=str(item.get("identity") or ""),
                    )
            return _ok(written=True, **_ledger_out(ledger))
        if action == "validate":
            result = ledger.apply_validation(
                data.get("updates") or [], source=str(data.get("source") or "")
            )
            return _ok(**result, **_ledger_out(ledger))
        if action == "attack-path":
            result = ledger.apply_attack_path(data.get("updates") or [])
            return _ok(**result, **_ledger_out(ledger))
        return _err(f"unknown action {action!r}")

    @mcp.tool()
    def bounty_severity_vote(
        votes: str, facts: str = "", rubric: str = "", finding_id: str = ""
    ) -> str:
        """Blind severity tally: mode wins, ties go higher, 'excluded' loses ties. votes = JSON array."""
        try:
            vote_list = json.loads(votes) if votes.strip() else []
            fact_map = json.loads(facts) if facts.strip() else {}
        except ValueError as exc:
            return _err(f"invalid JSON: {exc}")
        if not isinstance(vote_list, list) or not isinstance(fact_map, dict):
            return _err("votes must be an array and facts an object")
        result = tally_votes(vote_list)
        record = review_record(
            fact_map, vote_list, rubric=rubric, finding_id=finding_id
        )
        return _ok(
            result=result,
            record=record,
            binding_valid=verify_record_binding(record, fact_map, rubric=rubric),
            brief=build_reviewer_brief(fact_map, rubric=rubric),
        )

    @mcp.tool()
    def bounty_dedupe_decide(pairs: str) -> str:
        """Resolve dedupe pair decisions. pairs = JSON [{"a","b","decision":"SAME|DISTINCT|NO_DECISION"}].

        SAME needs one concrete fix closing both; refusals become NO_DECISION and never count as unique.
        """
        try:
            items = json.loads(pairs) if pairs.strip() else []
        except ValueError as exc:
            return _err(f"invalid pairs JSON: {exc}")
        if not isinstance(items, list):
            return _err("pairs must be a JSON array")
        return _ok(**resolve_pairs(items))

    @mcp.tool()
    def bounty_scan_seal(action: str, payload: str = "") -> str:
        """Sealed scan bundles: stopped/failed scans with zero findings are NOT clean.

        action=seal   payload {"scan_id","status","findings","manifest","interrupt_cause","fail_on_severities"}
        action=verify payload {"bundle": {...}}
        """
        action = (action or "").strip().lower()
        data, err = _payload(payload)
        if err:
            return _err(err)
        assert data is not None
        if action == "seal":
            try:
                bundle = seal_scan(
                    str(data.get("scan_id") or ""),
                    status=str(data.get("status") or ""),
                    findings=data.get("findings") or [],
                    manifest=data.get("manifest") or {},
                    interrupt_cause=str(data.get("interrupt_cause") or ""),
                )
            except ValueError as exc:
                return _err(str(exc))
            conclusion = clean_scan_conclusion(bundle)
            exit_code = scan_exit_code(
                bundle, fail_on_severities=data.get("fail_on_severities") or ()
            )
            return _ok(
                bundle=bundle,
                conclusion=conclusion,
                exit_code=exit_code,
                seal_valid=verify_seal(bundle),
            )
        if action == "verify":
            bundle = data.get("bundle") or {}
            return _ok(
                valid=verify_seal(bundle), conclusion=clean_scan_conclusion(bundle)
            )
        return _err(f"unknown action {action!r}")

    @mcp.tool()
    def bounty_panel_verdict(action: str, payload: str = "") -> str:
        """Code-computed verification: four-question derived verdict, 3-lens panel, severity cap.

        action=derive         payload {"answers": {present/ships/reachable/gain: {"answer","citation"}}, "root"?}
        action=panel          payload {"candidate": {"severity","confidence"}, "votes": [{"lens","answers"|"verdict","severity","confidence"}], "root"?}
        action=summary        payload {"candidate_panels": [...], "findings_digest": "...", "recorded_digest": "..."}
        """
        action = (action or "").strip().lower()
        data, err = _payload(payload)
        if err:
            return _err(err)
        assert data is not None
        root = data.get("root") or None
        if action == "derive":
            return _ok(**derive_verdict(data.get("answers"), root=root))
        if action == "panel":
            panel = tally_panel(data.get("votes") or [], root=root)
            candidate = data.get("candidate") or {}
            graded = grade_finding(
                submitted_severity=str(candidate.get("severity") or ""),
                submitted_confidence=str(candidate.get("confidence") or "medium"),
                panel=panel,
            )
            return _ok(panel=panel, graded=graded)
        if action == "summary":
            return _ok(
                **verification_summary(
                    data.get("candidate_panels") or [],
                    findings_digest=str(data.get("findings_digest") or ""),
                    recorded_digest=str(data.get("recorded_digest") or ""),
                )
            )
        return _err(f"unknown action {action!r}")

    @mcp.tool()
    def bounty_patch_review(payload: str = "") -> str:
        """Three-claim patch gate: TARGETED / NO_NEW_VULNERABILITY / BEHAVIOUR_UNCHANGED all CONFIDENT.

        payload: {"finding_confirmed","exploit_closed","staged","tests_passed","untested",
                  "unrelated_changes","security_weakening","claims":{...},"objections":[...]}
        """
        data, err = _payload(payload)
        if err:
            return _err(err)
        assert data is not None
        result = evaluate_patch_review(
            finding_confirmed=bool(data.get("finding_confirmed")),
            exploit_closed=bool(data.get("exploit_closed")),
            staged=bool(data.get("staged")),
            tests_passed=data.get("tests_passed"),
            untested=bool(data.get("untested")),
            unrelated_changes=bool(data.get("unrelated_changes")),
            security_weakening=bool(data.get("security_weakening")),
            claims=data.get("claims") or {},
            revision_rounds=int(data.get("revision_rounds") or 0),
            objections=data.get("objections") or [],
        )
        header = render_patch_header(
            title=str(data.get("title") or "Patch"),
            finding_id=str(data.get("finding_id") or ""),
            review=result,
        )
        return _ok(review=result, header=header)

    @mcp.tool()
    def bounty_import_gate(payload: str = "") -> str:
        """Validate imported scanner rows: each row yields evidence or a numbered exclusion."""
        data, err = _payload(payload)
        if err:
            return _err(err)
        assert data is not None
        rows = data.get("rows")
        if not isinstance(rows, list):
            return _err("rows must be a JSON array")
        result = check_import_rows(
            rows, exclusion_reasons=data.get("exclusion_reasons") or None
        )
        return _ok(**result)

    @mcp.tool()
    def bounty_patch_multipass(action: str = "flow", payload: str = "") -> str:
        """Multi-pass patch competition (blind reviewers, scored rounds, refine/restart).

        action:
          brief — {"finding": {...}, "patch": "..."} -> one blind reviewer brief
          score — {"scores": [0-10, ...], "config": {...}} -> one round tally
          flow  — {"rounds": [[scores...], ...], "config": {...}, "parallel_available": bool}
                  -> round-by-round decision summary (accept/refine_serial/parallel_restart/exhausted)
        config keys: rounds, accept_threshold, early_stop, reviewers, scale.
        """
        action = (action or "").strip().lower()
        data, err = _payload(payload)
        if err:
            return _err(err)
        assert data is not None
        cfg_data = data.get("config") if isinstance(data.get("config"), dict) else {}
        defaults = MultiPassConfig()
        try:
            config = MultiPassConfig(
                rounds=int(cfg_data.get("rounds", defaults.rounds)),
                accept_threshold=float(
                    cfg_data.get("accept_threshold", defaults.accept_threshold)
                ),
                early_stop=float(cfg_data.get("early_stop", defaults.early_stop)),
                reviewers=int(cfg_data.get("reviewers", defaults.reviewers)),
                scale=float(cfg_data.get("scale", defaults.scale)),
            )
        except (TypeError, ValueError) as exc:
            return _err(f"invalid multipass config: {exc}")
        if action == "brief":
            finding = (
                data.get("finding") if isinstance(data.get("finding"), dict) else {}
            )
            return _ok(
                brief=blind_reviewer_brief(
                    finding=finding, patch_text=str(data.get("patch") or "")
                )
            )
        if action == "score":
            scores = data.get("scores")
            if not isinstance(scores, list):
                return _err("scores must be a JSON array")
            try:
                return _ok(round=score_round(scores, config))
            except (TypeError, ValueError) as exc:
                return _err(f"invalid scores: {exc}")
        if action == "flow":
            rounds = data.get("rounds")
            if not isinstance(rounds, list) or not rounds:
                return _err("rounds must be a non-empty JSON array of score arrays")
            flow = MultiPassFlow(config=config)
            parallel = bool(data.get("parallel_available"))
            try:
                for index, scores in enumerate(rounds, start=1):
                    if not isinstance(scores, list):
                        return _err(f"rounds[{index - 1}] must be a score array")
                    flow.record_round(
                        scores, round_index=index, parallel_available=parallel
                    )
                    if flow.done:
                        break
            except (TypeError, ValueError) as exc:
                return _err(f"invalid round scores: {exc}")
            return _ok(summary=flow.summary(), done=flow.done)
        return _err(f"unknown action {action!r}")

    @mcp.tool()
    def bounty_skill_trust(path: str) -> str:
        """Read-only content trust review of a downloaded skill bundle (PASS/REVIEW/BLOCK/INCOMPLETE)."""
        if not (path or "").strip():
            return _err("path is required")
        return _ok(**review_skill(path))


__all__ = ["register"]
