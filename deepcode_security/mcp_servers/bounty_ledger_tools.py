"""bounty_ledger_tools split out of bounty_mcp.py."""

from __future__ import annotations

import sys

_PARENT_MODULE = None


def _parent_attr(name: str):
    if _PARENT_MODULE is None:
        raise RuntimeError("bounty_mcp parent module is not loaded")
    return getattr(_PARENT_MODULE, name)


_FUNCTIONS = (
    "_file_digest",
    "_evidence_allowed_roots",
    "_evidence_path_ok",
    "_register_evidence_files",
    "bounty_evidence_manifest",
    "bounty_register_program",
    "bounty_policy_set",
    "bounty_policy_get",
    "bounty_register_target",
    "bounty_ledger_list",
    "_tri_state",
    "bounty_preflight",
    "_parse_utc",
    "_watch_snapshot_meta",
    "_program_watch_status",
    "_program_watch_warning",
    "_watch_domains",
    "bounty_program_watch",
    "bounty_record_finding",
    "bounty_update_finding",
    "bounty_submit_record",
)


def register(mcp, ns):
    global _PARENT_MODULE
    g = globals()
    _PARENT_MODULE = sys.modules.get(ns.get("__name__", ""))
    for key, value in ns.items():
        if key not in g:
            g[key] = value
    for name in _FUNCTIONS:
        if not name.startswith("_"):
            mcp.tool()(g[name])


def _file_digest(path: Path) -> tuple[str, int]:
    h = hashlib.sha256()
    size = 0
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
            size += len(chunk)
    return h.hexdigest(), size


def _evidence_allowed_roots(conn: sqlite3.Connection, finding_id: int) -> list[Path]:
    roots: list[Path] = []
    for base in (_parent_attr("ROOT"), _parent_attr("ROOT").parent):
        try:
            roots.append(base.resolve())
        except OSError:
            pass
    _, adir, ws = _finding_context(conn, finding_id)
    for cand in (adir, ws):
        if cand is not None:
            try:
                roots.append(cand.resolve())
            except OSError:
                pass
    uniq: list[Path] = []
    for r in roots:
        if r not in uniq:
            uniq.append(r)
    return uniq


def _evidence_path_ok(
    conn: sqlite3.Connection, finding_id: int, raw: str
) -> tuple[Path | None, str | None]:
    p = Path(raw).expanduser()
    if not p.is_absolute():
        p = _parent_attr("ROOT") / p
    try:
        rp = p.resolve()
    except OSError as exc:
        return None, f"cannot resolve path: {exc}"
    roots = _evidence_allowed_roots(conn, finding_id)
    if not any(rp == root or rp.is_relative_to(root) for root in roots):
        return (
            None,
            "path outside allowed roots (BOUNTY_ROOT / its parent / finding workspace)",
        )
    if not rp.exists():
        return None, "file not found"
    if not rp.is_file():
        return None, "not a regular file"
    return rp, None


def _register_evidence_files(
    conn: sqlite3.Connection, finding_id: int, spec: str, kind: str = "evidence"
) -> tuple[list[dict], list[dict]]:
    entries: list[dict] = []
    rejected: list[dict] = []
    kind_value = (kind or "evidence").strip() or "evidence"
    for raw in _split_paths(spec):
        rp, err = _evidence_path_ok(conn, finding_id, raw)
        if err or rp is None:
            rejected.append({"path": raw, "reason": err or "invalid path"})
            continue
        try:
            digest, size = _file_digest(rp)
        except OSError as exc:
            rejected.append({"path": raw, "reason": f"unreadable: {exc}"})
            continue
        conn.execute(
            "DELETE FROM finding_evidence WHERE finding_id = ? AND path = ?",
            (finding_id, str(rp)),
        )
        cur = conn.execute(
            "INSERT INTO finding_evidence (finding_id, path, sha256, size, kind, created_at) "
            "VALUES (?,?,?,?,?,?)",
            (finding_id, str(rp), digest, size, kind_value, _now()),
        )
        entries.append(
            {
                "id": int(cur.lastrowid),
                "path": str(rp),
                "sha256": digest,
                "size": size,
                "kind": kind_value,
            }
        )
    return entries, rejected


def bounty_evidence_manifest(
    finding_id: int, paths: str = "", kind: str = "evidence", clear: bool = False
) -> str:
    """登记/复核 finding 的证据文件清单（sha256 + size，落 finding_evidence 表）。

    paths: 换行/逗号分隔的文件路径（相对路径按 BOUNTY_ROOT 解析）。只接受
    BOUNTY_ROOT、其父目录（bounty/）或 finding 工作区（artifacts/<domain> 或 repo_ref）下的
    普通文件；越界/不存在记入 rejected。bounty_record_finding(..., evidence_files=...)
    自动调用同一逻辑；bounty_finding_gate 会对清单逐条复核存在性+sha256
    （文件被删/被改 → evidence_integrity 阻塞）。clear=True 先清空该 finding 清单；
    paths 为空且不 clear → 只读列出并校验当前清单。
    """
    with _db() as conn:
        finding = conn.execute(
            "SELECT id FROM findings WHERE id = ?", (finding_id,)
        ).fetchone()
        if finding is None:
            return _err(f"finding #{finding_id} not found")
        if clear:
            conn.execute(
                "DELETE FROM finding_evidence WHERE finding_id = ?", (finding_id,)
            )
        entries: list[dict] = []
        rejected: list[dict] = []
        if paths.strip():
            entries, rejected = _register_evidence_files(
                conn, finding_id, paths, kind=kind
            )
        rows = [
            dict(r)
            for r in conn.execute(
                "SELECT id, path, sha256, size, kind, created_at FROM finding_evidence "
                "WHERE finding_id = ? ORDER BY id",
                (finding_id,),
            )
        ]
        try:
            conn.commit()
        except sqlite3.Error:
            pass
    manifest = []
    for row in rows:
        p = Path(row["path"])
        current = ""
        exists = p.is_file()
        if exists:
            try:
                current, _ = _file_digest(p)
            except OSError:
                exists = False
        manifest.append(
            {
                **row,
                "exists": exists,
                "hash_ok": bool(exists and current == row["sha256"]),
            }
        )
    if rejected and not entries:
        return _err(
            f"no valid evidence paths for finding #{finding_id}",
            rejected=rejected,
        )
    return _ok(
        finding_id=finding_id,
        registered=entries,
        rejected=rejected,
        manifest=manifest,
    )


def bounty_register_program(
    name: str,
    platform: str = "",
    url: str = "",
    rules: str = "",
    policy_profile: str = "",
) -> str:
    """登记一个漏洞赏金程序（HackerOne/Bugcrowd/SRC…）。name 幂等，重复调用返回已有记录。

    policy_profile: 可选机器可读策略 JSON 字符串，键: required_headers{name:value} /
    user_agent / max_rate / max_threads / auto_scan_allowed / requires_prior_notice /
    forbidden_stages[]。登记后用 bounty_policy_set / bounty_policy_get 维护与查询；
    bounty_recon_run 会自动按它给工具 argv 注入头/UA/限速并拦截禁止阶段。
    """
    if not name.strip():
        return _err("program name is required")
    try:
        policy, policy_warnings = _normalize_policy(policy_profile or "")
    except ValueError as exc:
        return _err(str(exc))
    with _db() as conn:
        row = conn.execute(
            "SELECT * FROM programs WHERE name = ?", (name.strip(),)
        ).fetchone()
        if row:
            return _ok(
                program=dict(row),
                created=False,
                policy=policy,
                policy_warnings=policy_warnings,
            )
        cur = conn.execute(
            "INSERT INTO programs (name, platform, url, rules, policy_profile, created_at) "
            "VALUES (?,?,?,?,?,?)",
            (
                name.strip(),
                platform,
                url,
                rules,
                json.dumps(policy, ensure_ascii=False),
                _now(),
            ),
        )
        row = conn.execute(
            "SELECT * FROM programs WHERE id = ?", (cur.lastrowid,)
        ).fetchone()
        return _ok(
            program=dict(row),
            created=True,
            policy=policy,
            policy_warnings=policy_warnings,
        )


def bounty_policy_set(program: str, profile: str = "{}") -> str:
    """设置/更新程序的机器可读 policy profile（JSON 字符串，空对象 = 恢复默认）。

    用于 bounty_recon_run 强制注入 required_headers / user_agent / max_rate /
    max_threads，并在 stage ∈ forbidden_stages 时拒绝；auto_scan_allowed=false 或
    requires_prior_notice=true 时需调用方显式 policy_ack=True。
    """
    program = (program or "").strip()
    if not program:
        return _err("program is empty")
    try:
        policy, warnings = _normalize_policy(profile or "{}")
    except ValueError as exc:
        return _err(str(exc))
    with _db() as conn:
        row = conn.execute(
            "SELECT id FROM programs WHERE name = ?", (program,)
        ).fetchone()
        if row is None:
            return _err(
                f"program '{program}' not registered — call bounty_register_program first"
            )
        conn.execute(
            "UPDATE programs SET policy_profile = ? WHERE id = ?",
            (json.dumps(policy, ensure_ascii=False), row["id"]),
        )
        conn.commit()
    return _ok(program=program, policy=policy, warnings=warnings)


def bounty_policy_get(program: str = "") -> str:
    """读取程序 policy profile（空 program → 返回全部程序的 profile 列表）。"""
    program = (program or "").strip()
    with _db() as conn:
        if program:
            row = conn.execute(
                "SELECT name, policy_profile FROM programs WHERE name = ?", (program,)
            ).fetchone()
            if row is None:
                return _err(f"program '{program}' not found")
            try:
                policy, warnings = _normalize_policy(row["policy_profile"] or "")
            except ValueError as exc:
                policy, warnings = _normalize_policy("")
                warnings.append(str(exc))
            return _ok(program=program, policy=policy, warnings=warnings)
        rows = conn.execute(
            "SELECT name, policy_profile FROM programs ORDER BY id"
        ).fetchall()
    out = []
    for row in rows:
        try:
            policy, warnings = _normalize_policy(row["policy_profile"] or "")
        except ValueError as exc:
            policy, warnings = _normalize_policy("")
            warnings.append(str(exc))
        out.append({"program": row["name"], "policy": policy, "warnings": warnings})
    return _ok(programs=out, count=len(out))


def bounty_register_target(
    program: str,
    domain: str,
    kind: str = "domain",
    repo_ref: str = "",
    in_scope: bool = True,
    authorized: bool = False,
    authorization_ack: bool = False,
    notes: str = "",
    scope_text: str = "",
) -> str:
    """登记测试目标。kind=domain（裸域名，默认）或 repo（OSS 代码库/二进制审计，git URL 或 host/org/repo）。

    repo 目标的 domain 参数传 git URL / host/org/repo（规整为 host/org/repo 存台账）；
    repo_ref 可存 git ref（分支/标签/commit）或本地二进制路径。authorized=True 必须同时给
    authorization_ack=True。scope_text = 资产详情层原文（expand 详情层），持久化到台账供
    bounty_scope_audit 复用（空值不覆盖已存内容）。

    语义：你（操作者）已核对程序 policy，确认该资产 in-scope 且允许授权测试。
    没有授权标记的目标，recon/takeover/findings 一律拒绝执行。
    """
    kind = (kind or "domain").strip().lower()
    if kind not in ("domain", "repo"):
        return _err(f"invalid kind {kind!r} (expect 'domain' or 'repo')")
    try:
        d = _clean_domain(domain) if kind == "domain" else _clean_repo(domain)
    except ValueError as exc:
        return _err(str(exc))
    if authorized and not authorization_ack:
        return _err(
            "authorized=True requires authorization_ack=True "
            "(explicit confirmation that the program policy allows testing this asset)"
        )
    with _db() as conn:
        prog = conn.execute(
            "SELECT id FROM programs WHERE name = ?", (program.strip(),)
        ).fetchone()
        if prog is None:
            return _err(
                f"program '{program}' not registered — call bounty_register_program first"
            )
        conn.execute(
            "INSERT INTO targets (program_id, domain, kind, repo_ref, in_scope, authorized, notes, scope_text, created_at) "
            "VALUES (?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(program_id, domain) DO UPDATE SET "
            "kind=excluded.kind, repo_ref=excluded.repo_ref, in_scope=excluded.in_scope, "
            "authorized=excluded.authorized, notes=excluded.notes, "
            "scope_text=COALESCE(NULLIF(excluded.scope_text,''), targets.scope_text)",
            (
                prog["id"],
                d,
                kind,
                repo_ref,
                int(in_scope),
                int(authorized),
                notes,
                scope_text.strip(),
                _now(),
            ),
        )
    return _ok(
        target=d,
        kind=kind,
        repo_ref=repo_ref,
        in_scope=in_scope,
        authorized=bool(in_scope and authorized),
    )


def bounty_ledger_list(program: str = "", include_runs: bool = True) -> str:
    """读取台账：程序、目标（含授权状态）、最近侦察记录、发现汇总。会话恢复就靠它。"""
    with _db() as conn:
        sql = (
            "SELECT t.*, p.name AS program FROM targets t "
            "JOIN programs p ON p.id = t.program_id"
        )
        args: tuple = ()
        if program:
            sql += " WHERE p.name = ?"
            args = (program.strip(),)
        sql += " ORDER BY t.id"
        targets = [dict(r) for r in conn.execute(sql, args)]
        findings = [
            dict(r)
            for r in conn.execute(
                "SELECT f.id, f.title, f.severity, f.status, t.domain, f.updated_at "
                "FROM findings f JOIN targets t ON t.id = f.target_id ORDER BY f.updated_at DESC LIMIT 50"
            )
        ]
        runs = []
        if include_runs:
            runs = [
                dict(r)
                for r in conn.execute(
                    "SELECT r.id, r.stage, r.status, r.summary, t.domain, r.finished_at "
                    "FROM runs r JOIN targets t ON t.id = r.target_id ORDER BY r.id DESC LIMIT 30"
                )
            ]
        programs = [dict(r) for r in conn.execute("SELECT * FROM programs ORDER BY id")]
    return _ok(programs=programs, targets=targets, runs=runs, findings=findings)


def _tri_state(value: object) -> bool | None:
    if value is None:
        return None
    text = str(value).strip().lower()
    if not text:
        return None
    if text in ("1", "true", "yes", "y", "pass", "ok"):
        return True
    if text in ("0", "false", "no", "n", "fail"):
        return False
    return None


def bounty_preflight(
    domain: str,
    signup_self_serve: str = "",
    sandbox_credentials: str = "",
    sandbox_in_scope: str = "",
    security_logic_readable: str = "",
    vpn_required: str = "",
    notes: str = "",
) -> str:
    """目标准入 preflight 评估（三态字符串：'' 未评估 / 'true'|'pass' / 'false'|'fail'）。

    评估可测性 → GO / WATCH / SKIP + blockers/cautions，落 targets.preflight (JSON)：
      SKIP  blocker: 无自助注册且无测试凭证; 有凭证但 sandbox 不在 scope; 安全逻辑不可读
      WATCH caution: 需 VPN; 自助注册（与本项目不登录不注册红线冲突）; 字段未评估完整
    bounty_ledger_list 可直接看到 preflight；bounty_target_score 会附带同一 program 的
    preflight 汇总（如已登记）。
    """
    row = _lookup_target(domain)
    if row is None:
        return _err(
            f"target '{(domain or '').strip()}' not in ledger — register it first with "
            "bounty_register_target"
        )
    states = {
        "signup_self_serve": _tri_state(signup_self_serve),
        "sandbox_credentials": _tri_state(sandbox_credentials),
        "sandbox_in_scope": _tri_state(sandbox_in_scope),
        "security_logic_readable": _tri_state(security_logic_readable),
        "vpn_required": _tri_state(vpn_required),
    }
    blockers: list[str] = []
    cautions: list[str] = []
    if (
        states["signup_self_serve"] is False
        and states["sandbox_credentials"] is not True
    ):
        blockers.append(
            "no self-serve signup and no test credentials — account required to reach target surface"
        )
    if states["sandbox_credentials"] is True and states["sandbox_in_scope"] is False:
        blockers.append("test credentials exist but sandbox is out of scope")
    if states["security_logic_readable"] is False:
        blockers.append(
            "security logic not readable (opaque/closed) — cannot verify impact"
        )
    if states["vpn_required"] is True:
        cautions.append(
            "VPN/private network access required — adds access friction and policy questions"
        )
    if states["signup_self_serve"] is True:
        cautions.append(
            "self-serve signup available, but global red line forbids registering accounts — "
            "treat signup as blocked; test public surface or in-scope sandbox only"
        )
    if states["sandbox_credentials"] is True and states["sandbox_in_scope"] is None:
        cautions.append(
            "sandbox credentials provided but sandbox_in_scope not assessed"
        )
    unknown = [k for k, v in states.items() if v is None]
    if unknown:
        cautions.append("preflight incomplete (not assessed): " + ", ".join(unknown))
    verdict = "SKIP" if blockers else ("WATCH" if cautions else "GO")
    record = {
        "domain": row["domain"],
        "fields": states,
        "verdict": verdict,
        "blockers": blockers,
        "cautions": cautions,
        "notes": (notes or "").strip(),
        "assessed_at": _now(),
    }
    with _db() as conn:
        conn.execute(
            "UPDATE targets SET preflight = ? WHERE id = ?",
            (json.dumps(record, ensure_ascii=False), row["id"]),
        )
        conn.commit()
    return _ok(domain=row["domain"], preflight=record)


def _parse_utc(ts: str) -> datetime | None:
    try:
        return datetime.strptime(ts, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
    except (TypeError, ValueError):
        return None


def _watch_snapshot_meta(row: sqlite3.Row) -> dict:
    return {
        "id": row["id"],
        "program": row["program"],
        "kind": row["kind"],
        "sha256": row["sha256"],
        "content_len": len(row["content"] or ""),
        "created_at": row["created_at"],
    }


def _program_watch_status(conn: sqlite3.Connection, program: str) -> dict:
    program = (program or "").strip()
    if not program:
        return {
            "program": "",
            "kinds": [],
            "stale": True,
            "stale_days": _WATCH_STALE_DAYS,
            "reason": "program empty",
        }
    rows = conn.execute(
        "SELECT id, program, kind, content, sha256, created_at FROM program_watch_snapshots "
        "WHERE program = ? ORDER BY id DESC",
        (program,),
    ).fetchall()
    by_kind: dict[str, list] = {}
    for r in rows:
        by_kind.setdefault(r["kind"], []).append(r)
    now_dt = datetime.now(UTC)
    kinds: list[dict] = []
    for kind, items in sorted(by_kind.items()):
        latest = items[0]
        created = _parse_utc(latest["created_at"])
        age_days = (
            round((now_dt - created).total_seconds() / 86400, 1) if created else None
        )
        stale = age_days is None or age_days > _WATCH_STALE_DAYS
        kinds.append(
            {
                "kind": kind,
                "latest": _watch_snapshot_meta(latest),
                "snapshots": len(items),
                "age_days": age_days,
                "stale": stale,
            }
        )
    policy_kinds = [k for k in kinds if k["kind"] == "policy"]
    if not kinds:
        stale, reason = True, "no watch snapshots for program"
    elif not policy_kinds:
        stale, reason = True, "no policy snapshot for program"
    elif policy_kinds[0]["stale"]:
        stale = True
        reason = (
            f"policy snapshot is {policy_kinds[0]['age_days']} days old "
            f"(> {_WATCH_STALE_DAYS}d)"
        )
    else:
        stale, reason = False, ""
    return {
        "program": program,
        "kinds": kinds,
        "stale": stale,
        "stale_days": _WATCH_STALE_DAYS,
        "reason": reason,
    }


def _program_watch_warning(program: str) -> dict | None:
    program = (program or "").strip()
    if not program:
        return None
    try:
        with _db() as conn:
            status = _program_watch_status(conn, program)
    except Exception:  # noqa: BLE001 — watch check must never block recon
        return None
    if not status.get("stale"):
        return None
    return {
        "stale": True,
        "reason": status.get("reason", ""),
        "hint": "re-read the program policy/scope and save a fresh snapshot via "
        "bounty_program_watch(action='save', program=..., kind='policy', content=...)",
    }


def _watch_domains(lines: list[str]) -> list[str]:
    out: list[str] = []
    for line in lines:
        for tok in _DOMAIN_TOKEN_RE.findall(line.lower()):
            tld = tok.rsplit(".", 1)[-1]
            if tld in _FILE_TLD_NOISE:
                continue
            if tok not in out:
                out.append(tok)
    return out


def bounty_program_watch(
    action: str = "status",
    program: str = "",
    kind: str = "policy",
    content: str = "",
    content_file: str = "",
) -> str:
    """程序变化监控（policy / scope / known_issues / disclosed 快照 + diff + 新鲜度）。

    action:
      save  — 存快照（program + content 或 content_file），记 sha256；同 hash 返回 changed=false
      diff  — 比较同 program+kind 最近两次快照，返回 added/removed 行与新增域名类资产
      list  — 列快照 meta（program 为空列全部；按 id DESC LIMIT 20）
      status— 新鲜度：每 kind 最新快照 age_days，policy 缺失或 >14 天 → stale=true
    bounty_recon_run 会附带 program_watch_warning（stale 时非阻塞提醒刷新快照）。
    """
    action = (action or "status").strip().lower()
    if action not in ("save", "diff", "list", "status"):
        return _err(f"unknown action {action!r} (save|diff|list|status)")
    program = (program or "").strip()
    kind = (kind or "policy").strip().lower() or "policy"
    if kind not in _WATCH_KINDS:
        return _err(f"invalid kind {kind!r} (expect one of {_WATCH_KINDS})")
    if action == "save":
        if not program:
            return _err("program is empty")
        body = content
        if not body.strip() and content_file:
            fp = Path(content_file).expanduser()
            if not fp.is_file():
                return _err(f"content_file not found: {fp}")
            try:
                body = fp.read_text(encoding="utf-8", errors="replace")
            except OSError as exc:
                return _err(f"cannot read content_file: {exc}")
        if not body.strip():
            return _err("content is empty (pass content or content_file)")
        digest = hashlib.sha256(body.encode("utf-8")).hexdigest()
        with _db() as conn:
            prev = conn.execute(
                "SELECT id, sha256 FROM program_watch_snapshots WHERE program = ? AND kind = ? "
                "ORDER BY id DESC LIMIT 1",
                (program, kind),
            ).fetchone()
            cur = conn.execute(
                "INSERT INTO program_watch_snapshots (program, kind, content, sha256, created_at) "
                "VALUES (?,?,?,?,?)",
                (program, kind, body, digest, _now()),
            )
            conn.commit()
            row = conn.execute(
                "SELECT id, program, kind, content, sha256, created_at "
                "FROM program_watch_snapshots WHERE id = ?",
                (cur.lastrowid,),
            ).fetchone()
        meta = _watch_snapshot_meta(row)
        changed = prev is None or prev["sha256"] != digest
        return _ok(
            action=action,
            snapshot=meta,
            changed=changed,
            previous_snapshot_id=prev["id"] if prev is not None else None,
        )
    if action == "diff":
        if not program:
            return _err("program is empty")
        with _db() as conn:
            rows = conn.execute(
                "SELECT id, program, kind, content, sha256, created_at "
                "FROM program_watch_snapshots WHERE program = ? AND kind = ? "
                "ORDER BY id DESC LIMIT 2",
                (program, kind),
            ).fetchall()
        if len(rows) < 2:
            return _ok(
                action=action,
                program=program,
                kind=kind,
                snapshots=len(rows),
                changed=False,
                added=[],
                removed=[],
                added_domains=[],
                removed_domains=[],
                hint="need at least two snapshots of this kind (save twice)",
            )
        newer, older = rows[0], rows[1]
        new_lines = [
            ln.strip() for ln in (newer["content"] or "").splitlines() if ln.strip()
        ]
        old_lines = [
            ln.strip() for ln in (older["content"] or "").splitlines() if ln.strip()
        ]
        old_set, new_set = set(old_lines), set(new_lines)
        added = list(dict.fromkeys(ln for ln in new_lines if ln not in old_set))
        removed = list(dict.fromkeys(ln for ln in old_lines if ln not in new_set))
        return _ok(
            action=action,
            program=program,
            kind=kind,
            snapshots=2,
            from_snapshot=_watch_snapshot_meta(older),
            to_snapshot=_watch_snapshot_meta(newer),
            changed=bool(added or removed),
            added=added,
            removed=removed,
            added_domains=_watch_domains(added),
            removed_domains=_watch_domains(removed),
        )
    if action == "list":
        with _db() as conn:
            if program:
                rows = conn.execute(
                    "SELECT id, program, kind, content, sha256, created_at "
                    "FROM program_watch_snapshots WHERE program = ? ORDER BY id DESC LIMIT 20",
                    (program,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT id, program, kind, content, sha256, created_at "
                    "FROM program_watch_snapshots ORDER BY id DESC LIMIT 20"
                ).fetchall()
        return _ok(
            action=action,
            entries=[_watch_snapshot_meta(r) for r in rows],
            count=len(rows),
        )
    if not program:
        return _err("program is empty")
    with _db() as conn:
        status = _program_watch_status(conn, program)
    return _ok(action=action, **status)


def bounty_record_finding(
    domain: str,
    title: str,
    severity: str = "medium",
    evidence: str = "",
    notes: str = "",
    status: str = "new",
    vuln_type: str = "",
    snapshot_id: str = "",
    evidence_files: str = "",
) -> str:
    """记录一个发现（证据路径/原始响应放 evidence）。severity: critical/high/medium/low/info。
    新发现固定以 status=new 入账；后续状态必须走 bounty_update_finding 的转移校验。
    自动落 stable fingerprint + 首条 occurrence 审计行（finding_occurrences）；
    可传 vuln_type(CWE/漏洞类型) 与 snapshot_id(发现时代码快照) 供 lifecycle/报告门使用。
    evidence_files: 可选换行/逗号分隔的证据文件路径，自动登记到 finding_evidence 清单
    （sha256+size；越界/缺失路径进 evidence_rejected，不影响 finding 落库）。"""
    if severity not in ("critical", "high", "medium", "low", "info"):
        return _err(f"invalid severity {severity!r}")
    status = str(status or "new").strip().lower()
    if status != "new":
        return _err(
            f"new findings must start at status 'new' (got {status!r}); "
            "record first, then use bounty_update_finding after verification"
        )
    row, deny = _require_authorized(domain)
    if deny:
        return _err(deny)
    now = _now()
    with _db() as conn:
        cur = conn.execute(
            "INSERT INTO findings (target_id, title, severity, status, evidence, notes, created_at, updated_at) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (row["id"], title, severity, "new", evidence, notes, now, now),
        )
        finding_id = int(cur.lastrowid)
        if vuln_type.strip():
            conn.execute(
                "UPDATE findings SET vuln_type = ? WHERE id = ?",
                (vuln_type.strip(), finding_id),
            )
        manifest_entries: list[dict] = []
        manifest_rejected: list[dict] = []
        if evidence_files.strip():
            manifest_entries, manifest_rejected = _register_evidence_files(
                conn, finding_id, evidence_files
            )
        conn.commit()
        fp = _enh.ensure_fingerprint(conn, finding_id).get("fingerprint", "")
        observed = _enh.observe_finding(
            conn, finding_id, event_type="SCAN", snapshot_id=snapshot_id
        )
        handoff = None
        try:
            from core.extension_api.runtime_bridge import send_handoff

            handoff = send_handoff(
                "ledger",
                "finding",
                {
                    "finding_id": finding_id,
                    "domain": row["domain"],
                    "severity": severity,
                    "status": status,
                    "fingerprint": fp,
                    "vuln_type": vuln_type,
                },
                source="bounty_mcp",
            ).to_dict()
        except Exception:  # noqa: BLE001 - handoff telemetry is non-blocking
            handoff = None
        return _ok(
            finding_id=finding_id,
            domain=row["domain"],
            status=status,
            fingerprint=fp,
            occurrence_id=observed.get("occurrence_id"),
            snapshot_id=observed.get("snapshot_id", ""),
            evidence_manifest=manifest_entries,
            evidence_rejected=manifest_rejected,
            handoff=handoff,
        )


def bounty_update_finding(
    finding_id: int,
    status: str,
    notes: str = "",
    report_id: str = "",
    outcome: str = "",
    snapshot_id: str = "",
) -> str:
    """推进发现状态机（带转移校验 + finding_outcomes 回灌，G6 自家历史数据源）：new → verified →
    reported → triaged → resolved / duplicate / informative。非法转移被拒并列出合法集。可显式传
    outcome(na|dup|duplicate|informative|resolved|accepted) 补录结局词，须与 status 映射一致
    （na→informative、accepted→resolved、dup→duplicate）；落终态未给时补默认词。report_id 以
    `report-id: …` 约定并入 notes；同状态调用只并 notes（可显式 outcome 补录）。
    每次更新追加一条 lifecycle occurrence；传 snapshot_id 且与发现快照不同时，VERIFIED 会被
    标为 reopened（Mantis stale 规则）。"""
    if status not in _TRANSITIONS:
        return _err(f"invalid status {status!r} ({'|'.join(_TRANSITIONS)})")
    if outcome and outcome not in _TRIAGE_OUTCOMES:
        return _err(f"invalid outcome {outcome!r} ({'|'.join(_TRIAGE_OUTCOMES)})")
    if outcome and _TRIAGE_OUTCOMES[outcome][0] != status:
        return _err(
            f"outcome {outcome!r} implies {_TRIAGE_OUTCOMES[outcome][0]!r}, not {status!r}"
        )
    with _db() as conn:
        row = conn.execute(
            "SELECT * FROM findings WHERE id = ?", (finding_id,)
        ).fetchone()
        if row is None:
            return _err(f"finding #{finding_id} not found")
        old = row["status"]
        allowed = _TRANSITIONS.get(old, _TRANSITIONS["new"])  # legacy 状态按 new 同级
        if status != old and status not in allowed:
            return _err(
                f"illegal transition {old} -> {status} (legal from {old}: "
                f"{', '.join(sorted(allowed)) or '— 终端态, 只可追加 notes'})"
            )
        if report_id:
            notes = (notes + "\n" if notes else "") + f"report-id: {report_id}"
        merged = (
            (row["notes"] + ("\n" if row["notes"] and notes else "") + notes)
            if notes
            else row["notes"]
        )
        conn.execute(
            "UPDATE findings SET status = ?, notes = ?, updated_at = ? WHERE id = ?",
            (status, merged, _now(), finding_id),
        )
        word = ""
        if status != old or outcome:
            word = (
                _TRIAGE_OUTCOMES[outcome][1]
                if outcome
                else _TRIAGE_OUTCOMES.get(status, ("", ""))[1]
            )
        if word:
            conn.execute(
                "INSERT INTO finding_outcomes (finding_id, outcome, note, created_at) VALUES (?,?,?,?)",
                (finding_id, word, notes, _now()),
            )
        conn.commit()
        observed = _enh.observe_finding(
            conn, finding_id, event_type="UPDATE", snapshot_id=snapshot_id
        )
        return _ok(
            finding_id=finding_id,
            old_status=old,
            status=status,
            outcome=word or None,
            occurrence_id=observed.get("occurrence_id"),
            reopened=bool(observed.get("reopened")),
        )


def bounty_submit_record(
    finding_id: int,
    platform: str = "",
    report_id: str = "",
    report_url: str = "",
    note: str = "",
) -> str:
    """提交记录一次性工具 — 落 submissions 行 + 联动状态机 finding → reported（P1-2）。

    幂等: 同 (finding_id, report_url) 重复调用返回 created=False 不重复落行;
    report_url 为空时以 report_id 作幂等键, 二者至少给一个。
    联动: 复用 bounty_update_finding 的转移校验 (new/verified → reported 合法, 非法转移/
    终态原样报错不落行), report_id 以 `report-id: …` 约定并入 findings.notes。
    platform=hackerone|bugcrowd|intigriti|…; 返回 {ok, created, submission_id, old_status, status}。
    """
    if not report_url.strip() and not report_id.strip():
        return _err("report_url / report_id 至少给一个")
    with _db() as conn:
        dup = conn.execute(
            "SELECT id FROM submissions WHERE finding_id = ? AND "
            "((? != '' AND report_url = ?) OR (? != '' AND report_id = ?))",
            (
                finding_id,
                report_url.strip(),
                report_url.strip(),
                report_id.strip(),
                report_id.strip(),
            ),
        ).fetchone()
        if dup is not None:
            return _ok(
                created=False,
                submission_id=dup["id"],
                finding_id=finding_id,
                note="already recorded (idempotent)",
            )
        if platform.strip().lower() in ("hackerone", "h1", ""):
            dedupe = latest_dedupe(conn, finding_id)
            if dedupe is None or str(dedupe["verdict"] or "").lower() != "clear":
                return _err(
                    "H1 提交被拦截: finding 最新 dedupe 裁决不是 clear — 先跑 "
                    "bounty_dedupe_check(finding_id, verdict='clear', note='...')",
                    finding_id=finding_id,
                    dedupe=dict(dedupe) if dedupe is not None else None,
                )
    res = json.loads(
        bounty_update_finding(
            finding_id, "reported", notes=note, report_id=report_id.strip()
        )
    )
    if not res.get("ok"):
        return json.dumps(
            res, ensure_ascii=False
        )  # 非法转移/finding 不存在原样透传, 不落行
    with _db() as conn:
        cur = conn.execute(
            "INSERT INTO submissions (finding_id, platform, report_id, report_url, note, created_at) "
            "VALUES (?,?,?,?,?,?)",
            (
                finding_id,
                platform.strip(),
                report_id.strip(),
                report_url.strip(),
                note.strip(),
                _now(),
            ),
        )
        sid = cur.lastrowid
    return _ok(
        created=True,
        submission_id=sid,
        finding_id=finding_id,
        old_status=res.get("old_status"),
        status=res.get("status"),
    )

