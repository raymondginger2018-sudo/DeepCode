"""Reporting, hypothesis, dedupe, and verification tools split out of ``bounty_mcp.py``."""

from __future__ import annotations

from .bounty_mcp_common import (
    HYPOTHESIS_CATEGORIES,
    Path,
    RETRY_VERDICT,
    _db,
    _enh,
    _err,
    _lookup_target,
    _now,
    _ok,
    _require_authorized,
    _slug,
    classify_verify_evidence,
    effective_verdict,
    internal_duplicate_check,
    json,
    note_with_class,
    parse_witness_payload,
    sqlite3,
    witness_record,
)

from .bounty_plus import (
    finding_gate,
    render_retro_md,
    RETRO_OUTCOMES,
    VERIFY_LENSES,
    corpus_search,
    known_issues_search,
    latest_verifications,
    normalize_signature,
    refresh_finding_status,
)


import sys


_PARENT_MODULE = None


def _parent_attr(name: str):
    if _PARENT_MODULE is None:
        raise RuntimeError("bounty_mcp parent module is not loaded")
    return getattr(_PARENT_MODULE, name)


_FUNCTIONS = (
    "bounty_hypothesis_add",
    "bounty_hypothesis_list",
    "bounty_hypothesis_update",
    "bounty_dedupe_check",
    "bounty_verify_finding",
    "_finding_context",
    "bounty_finding_gate",
    "bounty_retro_record",
)


def register(mcp, ns):
    """Register every tool on ``mcp`` after injecting parent helpers."""
    global _PARENT_MODULE
    _PARENT_MODULE = sys.modules.get(ns.get("__name__", ""))
    g = globals()
    for name in _FUNCTIONS:
        if not name.startswith("_"):
            mcp.tool()(g[name])


def bounty_hypothesis_add(
    domain: str,
    category: str,
    title: str,
    request: str,
    expected: str,
    impact: str,
    cost: str,
    refutation: str,
) -> str:
    """记录一条可证伪假设（每个目标最多 3 条 active，逼先做最有价值的）。

    category: web|api|js|content|ports|repo。七个字段全必填 — 尤其 refutation
    （什么观察结果会证明假设错），没有证伪条件的假设不许进队列。
    返回 {ok, hypothesis_id, active_count, max_active}。
    """
    category = (category or "").strip().lower()
    if category not in HYPOTHESIS_CATEGORIES:
        return _err(f"invalid category {category!r} (expect {HYPOTHESIS_CATEGORIES})")
    fields = {
        "title": title,
        "request": request,
        "expected": expected,
        "impact": impact,
        "cost": cost,
        "refutation": refutation,
    }
    empty = [k for k, v in fields.items() if not (v or "").strip()]
    if empty:
        return _err(f"missing required fields: {', '.join(empty)}")
    row, deny = _require_authorized(domain)
    if deny:
        return _err(deny)
    with _db() as conn:
        active = conn.execute(
            "SELECT COUNT(*) AS n FROM hypotheses WHERE target_id = ? AND status = 'active'",
            (row["id"],),
        ).fetchone()["n"]
        if active >= 3:
            return _err(
                f"{row['domain']} already has 3 active hypotheses — refute/close one first",
                active_count=active,
            )
        now = _now()
        cur = conn.execute(
            "INSERT INTO hypotheses (target_id, category, title, request, expected, impact, "
            "cost, refutation, status, note, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                row["id"],
                category,
                title.strip(),
                request.strip(),
                expected.strip(),
                impact.strip(),
                cost.strip(),
                refutation.strip(),
                "active",
                "",
                now,
                now,
            ),
        )
    return _ok(
        hypothesis_id=cur.lastrowid,
        active_count=active + 1,
        max_active=3,
        domain=row["domain"],
    )


def bounty_hypothesis_list(domain: str = "", status: str = "") -> str:
    """列出假设（可按目标/状态过滤）；返回 hypotheses + active counts per target。"""
    with _db() as conn:
        sql = "SELECT h.*, t.domain FROM hypotheses h JOIN targets t ON t.id = h.target_id"
        conds, args = [], []
        if domain.strip():
            row = _lookup_target(domain)
            if row is None:
                return _err(f"target '{domain}' not in ledger")
            conds.append("h.target_id = ?")
            args.append(row["id"])
        if status.strip():
            conds.append("h.status = ?")
            args.append(status.strip())
        if conds:
            sql += " WHERE " + " AND ".join(conds)
        sql += " ORDER BY h.id DESC LIMIT 100"
        rows = [dict(r) for r in conn.execute(sql, args)]
    return _ok(hypotheses=rows, count=len(rows))


def bounty_hypothesis_update(hypothesis_id: int, status: str, note: str = "") -> str:
    """推进假设状态: active → passed / refuted / abandoned。note 记观察结果。"""
    if status not in ("active", "passed", "refuted", "abandoned"):
        return _err("status must be active|passed|refuted|abandoned")
    with _db() as conn:
        row = conn.execute(
            "SELECT * FROM hypotheses WHERE id = ?", (hypothesis_id,)
        ).fetchone()
        if row is None:
            return _err(f"hypothesis #{hypothesis_id} not found")
        merged = (row["note"] + ("\n" if row["note"] and note else "") + note).strip()
        conn.execute(
            "UPDATE hypotheses SET status = ?, note = ?, updated_at = ? WHERE id = ?",
            (status, merged, _now(), hypothesis_id),
        )
    return _ok(hypothesis_id=hypothesis_id, old_status=row["status"], status=status)


def bounty_dedupe_check(
    finding_id: int,
    keywords: str = "",
    verdict: str = "review",
    note: str = "",
    program: str = "",
) -> str:
    """提交前查重闸门 — 查询 h1/bugcrowd 已披露库，人工裁决 clear/dup/review 落台账。

    首次 verdict=review 只返回候选（h1 + bugcrowd 命中，同程序命中优先）；确认不重复后
    调用 verdict=clear（命中 >0 时必须给 note 说明差异），确认撞车用 verdict=dup。
    keywords 为空时自动拼 finding.title + vuln_type + domain；program 为空时从
    finding→target→program 自动取，并按同程序优先排序。查重索引报错（errors 非空）时
    拒绝 clear（避免在索引缺失/损坏时误清）。bounty_finding_gate 只认最新 verdict=clear。
    """
    verdict = (verdict or "review").strip().lower()
    if verdict not in ("review", "clear", "dup"):
        return _err("verdict must be review|clear|dup")
    with _db() as conn:
        finding = conn.execute(
            "SELECT f.*, t.domain AS domain, p.name AS program_name "
            "FROM findings f JOIN targets t ON t.id = f.target_id "
            "JOIN programs p ON p.id = t.program_id WHERE f.id = ?",
            (finding_id,),
        ).fetchone()
        if finding is None:
            return _err(f"finding #{finding_id} not found")
        explicit_keywords = bool(keywords.strip())
        evidence_text = str(finding["evidence"] or "")[:600]
        notes_text = str(finding["notes"] or "")[:400]
        signature = normalize_signature(
            " ".join(
                [
                    finding["title"] or "",
                    finding["vuln_type"] or "",
                    finding["domain"] or "",
                    evidence_text,
                    notes_text,
                ]
            )
        )
        if explicit_keywords:
            kw = keywords.strip()
        else:
            parts = [
                finding["title"] or "",
                finding["vuln_type"] or "",
                finding["domain"] or "",
            ]
            sig_terms = (
                list(signature["paths"][:4])
                + list(signature["params"][:6])
                + [c.replace("_", " ") for c in signature["vuln_classes"][:3]]
            )
            joined = " ".join(parts).lower()
            for term in sig_terms:
                if term and term.lower() not in joined:
                    parts.append(term)
                    joined += " " + term.lower()
            kw = " ".join(p for p in parts if p).strip()
        prog = program.strip() or (finding["program_name"] or "")
        internal = internal_duplicate_check(conn, finding_id)
        matches = _parent_attr("dedupe_search")(kw, program=prog)
        search_kw = kw
        for extra in list(signature["paths"][:4]) + list(signature["params"][:6]):
            if extra and extra not in search_kw:
                search_kw += " " + extra
        try:
            corpus_hits = corpus_search(search_kw, program=prog, ledger_db=_parent_attr("DB_PATH"))
        except Exception:  # corpus lookup must not break the dedupe gate
            corpus_hits = []
        try:
            known_hits = known_issues_search(prog, search_kw, ledger_db=_parent_attr("DB_PATH"))
        except Exception:  # known issues lookup must not break the dedupe gate
            known_hits = []
        baseline_hits = int(matches.get("hits") or 0)
        total_hits = baseline_hits + len(corpus_hits) + len(known_hits)
        if verdict == "clear" and matches.get("errors"):
            return _err(
                "dedupe search incomplete (lookup errors) — cannot clear while index "
                "errors exist; fix H1_BRAIN_DB/BC_BRAIN_DB paths and re-run",
                errors=matches["errors"],
                sources=matches.get("sources", {}),
            )
        if verdict == "clear" and (total_hits > 0 or internal) and not note.strip():
            return _err(
                "dedupe hits exist — clearing requires note explaining why this is distinct",
                hits=baseline_hits,
                hits_total=total_hits,
                h1=matches.get("h1", []),
                bugcrowd=matches.get("bugcrowd", []),
                corpus=corpus_hits,
                known_issues=known_hits,
                internal_duplicates=internal,
                sources=matches.get("sources", {}),
            )
        stored = {
            **matches,
            "corpus": corpus_hits,
            "known_issues": known_hits,
            "signature": signature,
            "hits_total": total_hits,
        }
        conn.execute(
            "INSERT INTO dedupe_checks (finding_id, keywords, result, verdict, note, created_at) "
            "VALUES (?,?,?,?,?,?)",
            (
                finding_id,
                kw,
                json.dumps(stored, ensure_ascii=False),
                verdict,
                note.strip(),
                _now(),
            ),
        )
        conn.commit()
    same_program_hits = sum(1 for row in corpus_hits if row.get("same_program"))
    return _ok(
        finding_id=finding_id,
        verdict=verdict,
        program=prog,
        keywords=kw,
        auto_keywords=not explicit_keywords,
        hits=baseline_hits,
        hits_total=total_hits,
        h1=matches.get("h1", []),
        bugcrowd=matches.get("bugcrowd", []),
        corpus=corpus_hits,
        known_issues=known_hits,
        signature=signature,
        same_program_hits=same_program_hits,
        sources=matches.get("sources", {}),
        internal_duplicates=internal,
        deterministic_hits=len(internal),
        short_circuit=bool(
            verdict == "review" and (internal or corpus_hits or known_hits)
        ),
        errors=matches.get("errors", []),
        hint=(
            "hits_total>0 → 逐条对比同项目 endpoint/漏洞类/known_issues；"
            "确认不同再 verdict=clear 并写 note"
        ),
    )


def bounty_verify_finding(
    finding_id: int,
    lens: str,
    verdict: str,
    note: str = "",
    level: str = "",
    output: str = "",
    expected_nonce: str = "",
    returncode: int = -1,
    witness_json: str = "",
) -> str:
    """对抗验证三视角之一（repro / impact / dedupe），append-only，任一 fail → rejected。

    repro: 能否按证据原样复现（失败即 reject）；impact: 影响是否落 G2 信任边界且可被
    拒绝模板打回（NA 模拟）；dedupe: 与 bounty_dedupe_check 结论一致。
    三视角全部 pass 后 findings.status 自动置 verified；之后仍须过 bounty_finding_gate。

    output/expected_nonce/returncode 传入本次复现的输出时先做证据分类：
    harness/env 失败或输出截断不会把 finding 判死（stored_verdict=retry），
    可用 witness_json（JSON 字符串/数组）登记内容寻址 witness。
    """
    lens = (lens or "").strip().lower()
    verdict = (verdict or "").strip().lower()
    if lens not in VERIFY_LENSES:
        return _err(f"lens must be one of {VERIFY_LENSES}")
    if verdict not in ("pass", "fail"):
        return _err("verdict must be pass|fail")
    evidence = classify_verify_evidence(
        output,
        note,
        expected_nonce=expected_nonce,
        returncode=returncode if returncode >= 0 else None,
    )
    stored_verdict = effective_verdict(verdict, evidence["class"])
    if verdict == "fail" and not note.strip() and stored_verdict == verdict:
        return _err("fail verdict requires note explaining the refutation")
    note_body = note.strip() or evidence["reason"]
    stored_note = (
        note_with_class(note_body, evidence["class"])
        if stored_verdict == RETRY_VERDICT
        else note_body
    )
    witness_ids: list[str] = []
    with _db() as conn:
        finding = conn.execute(
            "SELECT * FROM findings WHERE id = ?", (finding_id,)
        ).fetchone()
        if finding is None:
            return _err(f"finding #{finding_id} not found")
        conn.execute(
            "INSERT INTO verifications (finding_id, lens, verdict, note, created_at) "
            "VALUES (?,?,?,?,?)",
            (finding_id, lens, stored_verdict, stored_note, _now()),
        )
        if evidence["class"]:
            conn.execute(
                "UPDATE findings SET evidence_class = ? WHERE id = ?",
                (evidence["class"], finding_id),
            )
        elif stored_verdict == "pass":
            conn.execute(
                "UPDATE findings SET evidence_class = '' WHERE id = ?", (finding_id,)
            )
        status = refresh_finding_status(conn, finding_id)
        latest = latest_verifications(conn, finding_id)
        level_result = None
        if level.strip() and stored_verdict == verdict:
            level_result = _enh.set_verification_level(
                conn,
                finding_id,
                level.strip().lower(),
                lens=lens,
                verdict=verdict,
                note=note_body,
            )
            refreshed = conn.execute(
                "SELECT status FROM findings WHERE id = ?", (finding_id,)
            ).fetchone()
            status = refreshed["status"] if refreshed else status
        for item in parse_witness_payload(witness_json):
            recorded = witness_record(
                conn, finding_id, item["kind"], item["content"], created_at=_now()
            )
            if recorded.get("ok"):
                witness_ids.append(recorded["witness_id"])
        observed = _enh.observe_finding(conn, finding_id, event_type="VERIFY")
    return _ok(
        finding_id=finding_id,
        lens=lens,
        verdict=verdict,
        stored_verdict=stored_verdict,
        status=status,
        latest=latest,
        remaining=[l for l in VERIFY_LENSES if l not in latest],
        level_result=level_result,
        occurrence_id=observed.get("occurrence_id"),
        evidence_class=evidence["class"],
        evidence_reason=evidence["reason"],
        retry_recommended=evidence["retry_recommended"],
        witness_ids=witness_ids,
    )


def _finding_context(
    conn: sqlite3.Connection, finding_id: int
) -> tuple[sqlite3.Row | None, Path | None, Path | None]:
    """Resolve (target row, artifacts dir, workspace dir) for a ledger finding."""
    row = conn.execute(
        "SELECT t.* FROM findings f JOIN targets t ON t.id = f.target_id WHERE f.id = ?",
        (finding_id,),
    ).fetchone()
    if row is None:
        return None, None, None
    adir = _parent_attr("ROOT") / "artifacts" / _slug(row["domain"])
    ws: Path | None = None
    ref = (row["repo_ref"] or "").strip()
    if ref:
        candidate = Path(ref).expanduser()
        if candidate.is_dir():
            ws = candidate
    if ws is None and adir.is_dir():
        ws = adir
    return row, adir, ws


def bounty_finding_gate(
    finding_id: int, run_poc: bool = False, current_snapshot: str = ""
) -> str:
    """提交前证据门（本地）：三视角 pass + dedupe clear + evidence 非空 + 指纹/occurrence
    + 威胁模型 Not wanted 否决（artifacts 或 repo_ref 下的 THREAT_MODEL.md）+ 可执行 PoC
    门（workspace/.exploit/exploit.sh，run_poc=True 或脚本存在时跑；不过门 → blocking 加
    poc_gate）。current_snapshot 传入时按 Mantis stale 规则重算 reportability。

    与 bounty_report_gate（报告文本 G1-G8）互补：本门看台账证据链，报告门看文本质量。
    reportability.blocked_by（Tier 3 复现级别、stale snapshot、R2 证据/引用/witness 完整性等）
    会并入顶层 blocking；因此 ok=true 同时意味着 reportability.reportable=true。
    返回 {ok, gates, blocking, dedupe, reportability, evidence}；blocking 非空 = 不许提交。
    """
    with _db() as conn:
        res = finding_gate(conn, finding_id)
        _, adir, ws = _finding_context(conn, finding_id)
        reportability = _enh.reportability(
            conn,
            finding_id,
            current_snapshot=current_snapshot,
            repo_root=str(ws) if ws else None,
        )
        res["reportability"] = reportability
        try:
            extras = _enh.gate_extras(
                conn, finding_id, adir=adir, workspace=ws, run_poc=run_poc
            )
        except Exception as exc:  # 证据扩展失败不得拖垮主门，但要可见
            extras = {"error": f"{type(exc).__name__}: {exc}"}
        res["evidence"] = extras
        blocking = list(res.get("blocking") or [])
        for item in reportability.get("blocked_by") or []:
            if item not in blocking:
                blocking.append(item)
        for item in extras.get("blocking") or []:
            if item not in blocking:
                blocking.append(item)
        poc = extras.get("poc")
        if (
            isinstance(poc, dict)
            and poc.get("ok") is False
            and poc.get("status") != "NO_WORKSPACE"
        ):
            if "poc_gate" not in blocking:
                blocking.append("poc_gate")
        res["blocking"] = blocking
        res["ok"] = bool(res.get("ok")) and not blocking
    return json.dumps(res, ensure_ascii=False)


def bounty_retro_record(
    program: str,
    target: str,
    outcome: str,
    missed_signal: str = "",
    dup_reason: str = "",
    root_cause: str = "",
    predictive_signal: str = "",
    lesson: str = "",
    append_journal: bool = False,
) -> str:
    """战役复盘闭环 — 落 retros 台账 + retros/<date>-<slug>.md，可选追加 field-journal。

    outcome: miss|dup|reject|na|triaged|paid|informative。至少给 root_cause 或 lesson
    （否则复盘无沉淀价值）。predictive_signal = 下次可观测、可提前预警的信号。
    append_journal=True 时在 field-journal/precedent-pentest.md 追加一条（幂等：同 id 不重复）。
    """
    outcome = (outcome or "").strip().lower()
    if outcome not in RETRO_OUTCOMES:
        return _err(f"outcome must be one of {RETRO_OUTCOMES}")
    if not program.strip() or not target.strip():
        return _err("program and target are required")
    if not (root_cause.strip() or lesson.strip()):
        return _err("at least root_cause or lesson is required")
    now = _now()
    with _db() as conn:
        cur = conn.execute(
            "INSERT INTO retros (program, target, outcome, missed_signal, dup_reason, "
            "root_cause, predictive_signal, lesson, artifact, created_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                program.strip(),
                target.strip(),
                outcome,
                missed_signal.strip(),
                dup_reason.strip(),
                root_cause.strip(),
                predictive_signal.strip(),
                lesson.strip(),
                "",
                now,
            ),
        )
        retro_id = int(cur.lastrowid)
    record = {
        "id": retro_id,
        "program": program.strip(),
        "target": target.strip(),
        "outcome": outcome,
        "missed_signal": missed_signal.strip(),
        "dup_reason": dup_reason.strip(),
        "root_cause": root_cause.strip(),
        "predictive_signal": predictive_signal.strip(),
        "lesson": lesson.strip(),
        "created_at": now,
    }
    retros_dir = _parent_attr("ROOT") / "retros"
    retros_dir.mkdir(parents=True, exist_ok=True)
    path = (
        retros_dir
        / f"{now[:10]}-{retro_id}-{_slug(record['program'])}-{_slug(record['target'])}.md"
    )
    path.write_text(render_retro_md(record), encoding="utf-8")
    journal = {"appended": False}
    if append_journal and _parent_attr("_JOURNAL").is_file():
        marker = f"retro #{retro_id}"
        text = _parent_attr("_JOURNAL").read_text(encoding="utf-8", errors="replace")
        if marker not in text:
            bullet = (
                f"- {now[:10]} [{record['program']}/{record['target']}] {outcome}: "
                f"{record['lesson'] or record['root_cause']}"
                f"（signal: {record['predictive_signal'] or '—'}，{marker}）\n"
            )
            if "## 赏金复盘（自动追加）" not in text:
                text = text.rstrip() + "\n\n## 赏金复盘（自动追加）\n\n"
            text += bullet
            _parent_attr("_JOURNAL").write_text(text, encoding="utf-8")
            journal = {"appended": True, "path": str(_parent_attr("_JOURNAL"))}
        else:
            journal = {
                "appended": False,
                "reason": "already present",
                "path": str(_parent_attr("_JOURNAL")),
            }
    with _db() as conn:
        conn.execute(
            "UPDATE retros SET artifact = ? WHERE id = ?", (str(path), retro_id)
        )
    return _ok(retro_id=retro_id, artifact=str(path), journal=journal)

