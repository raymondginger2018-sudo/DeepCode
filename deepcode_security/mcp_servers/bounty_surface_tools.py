"""bounty_surface_tools split out of bounty_mcp.py."""

from __future__ import annotations

from .bounty_mcp_common import (
    Path,
    _GYM,
    _SCRIPTS,
    _db,
    _enh,
    _err,
    _now,
    _ok,
    _require_authorized,
    artifact_coverage,
    artifact_safety_report,
    artifact_snapshot,
    cnt_summary,
    importlib,
    json,
    load_surface_hashes,
    save_surface_hashes,
    socket,
    subprocess,
    threading,
    time,
)

from .bounty_takeover import (
    _TAKEOVER_RUNNING,
)

from .bounty_recon_tools import (
    _art_dir,
    _scope_text_for,
)

from .bounty_plus import (
    score_findings,
    build_surface,
    filter_lines,
    render_surface_md,
)


import sys

_PARENT_MODULE = None


def _parent_attr(name: str):
    if _PARENT_MODULE is None:
        raise RuntimeError("bounty_mcp parent module is not loaded")
    return getattr(_PARENT_MODULE, name)


_FUNCTIONS = (
    "bounty_scope_filter",
    "bounty_surface_build",
    "_gym_running",
    "bounty_gym",
    "bounty_takeover_scan",
    "bounty_takeover_status",
)


def register(mcp, ns):
    global _PARENT_MODULE
    _PARENT_MODULE = sys.modules.get(ns.get("__name__", ""))
    g = globals()
    for name in _FUNCTIONS:
        if not name.startswith("_"):
            mcp.tool()(g[name])


def bounty_scope_filter(
    domain: str, artifact: str = "live.txt", write: bool = False
) -> str:
    """手动 scope 过滤一个产物（recon 已自动做；用于审计/复核 OUT/UNKNOWN 明细）。

    artifact: artifacts/<domain>/ 下的文件名（默认 live.txt）。write=True 时把 IN 行写到
    `<stem>.scoped<suffix>`。返回 {ok, stats, dropped(≤50), output}。
    scope 原文优先台账 scope_text，空则读 program 的 h1 scopes；两者皆空 → 拒绝（不猜）。
    """
    row, deny = _require_authorized(domain)
    if deny:
        return _err(deny)
    adir = _art_dir(row["domain"])
    src = adir / Path(artifact).name
    if not src.is_file():
        return _err(f"artifact not found: {src}")
    text, warnings, source = _scope_text_for(row)
    if not text:
        return _err(
            "no scope_text in ledger or h1 scopes — re-register the target with "
            "scope_text=<expand detail-layer text> before filtering",
            warnings=warnings,
        )
    url_mode = src.suffix == ".txt" and artifact not in (
        "subs.txt",
        "dnsx.txt",
        "ports.txt",
    )
    lines = [
        ln.strip()
        for ln in src.read_text(encoding="utf-8", errors="replace").splitlines()
        if ln.strip()
    ]
    res = filter_lines(lines, text, row["domain"], url_mode)
    payload = {
        "source": source,
        "stats": res["stats"],
        "dropped": res["dropped"][:50],
        "warnings": warnings,
        "scope_chars": len(text),
        "output": "",
    }
    if write:
        dst = src.with_name(f"{src.stem}.scoped{src.suffix}")
        dst.write_text(
            "\n".join(res["kept"]) + ("\n" if res["kept"] else ""), encoding="utf-8"
        )
        payload["output"] = str(dst)
    return _ok(**payload)


def bounty_surface_build(domain: str, write: bool = True, enrich: bool = True) -> str:
    """汇总本地 artifacts 为结构化攻击面（surface.md + surface.json），不发起新请求。

    六类入口: web(live)/ports/historical(gau)/js/content/nuclei；另列带 query 参数的 URL。
    scope_text 可用时逐类过滤，计数只反映 IN 资产，过滤统计进 scope_filters。
    write=False 只返回内容不落盘。下一步用 bounty_hypothesis_add 最多写 3 条可证伪假设。
    enrich=True（默认）时在返回的 audit 里附带 artifacts/ 的确定性排序（rank）、
    入口/sink 清单（sinks，含符号链接策略）与 THREAT_MODEL.md（存在时）。"""
    row, deny = _require_authorized(domain)
    if deny:
        return _err(deny)
    if row["kind"] != "domain":
        return _err(
            "surface build applies to domain targets (repo 目标用 codegraph/verifier)"
        )
    adir = _art_dir(row["domain"])
    text, warnings, source = _scope_text_for(row)
    surface = build_surface(adir, text, row["domain"])
    surface["domain"] = row["domain"]
    surface["scope_source"] = source
    md = render_surface_md(surface, row["domain"], row["repo_ref"] or "")
    payload = {
        "domain": row["domain"],
        "counts": surface["counts"],
        "top_params": surface["params"],
        "scope_source": source,
        "scope_filters": surface["scope_filters"],
        "warnings": warnings,
        "surface": surface,
        "markdown": md if not write else "",
    }
    # R2: artifact safety (symlinks are never followed) + content-hash coverage
    # against the previous build so changed recon inputs are visible.
    current_hashes = artifact_snapshot(adir)
    payload["artifact_safety"] = artifact_safety_report(adir)
    payload["artifact_coverage"] = artifact_coverage(
        load_surface_hashes(adir), current_hashes
    )
    if enrich:
        audit: dict = {}
        try:
            audit["rank"] = _enh.rank_workspace(adir)
        except Exception as exc:
            audit["rank"] = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        try:
            audit["sinks"] = _enh.sinks_workspace(adir)
        except Exception as exc:
            audit["sinks"] = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        tm = _enh.load_threat_model_file(adir)
        if tm is None and (row["repo_ref"] or "").strip():
            tm = _enh.load_threat_model_file(row["repo_ref"])
        audit["threat_model"] = tm.to_dict() if tm is not None else None
        org_ctx = _enh.load_org_context_file(adir)
        if org_ctx is None and (row["repo_ref"] or "").strip():
            org_ctx = _enh.load_org_context_file(row["repo_ref"])
        audit["org_context"] = org_ctx.to_dict() if org_ctx is not None else None
        payload["audit"] = audit
    if write:
        md_path = adir / "surface.md"
        json_path = adir / "surface.json"
        md_path.write_text(md, encoding="utf-8")
        json_path.write_text(
            json.dumps(surface, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        save_surface_hashes(adir, current_hashes)
        ledger = _enh.sync_surface_coverage(adir, row["domain"], surface)
        payload["md_path"] = str(md_path)
        payload["json_path"] = str(json_path)
        payload["coverage"] = {
            "path": str(_enh.coverage_path(adir)),
            "summary": cnt_summary(ledger),
        }
    return _ok(**payload)


def _gym_running(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.6)
        return s.connect_ex(("127.0.0.1", int(port))) == 0


def bounty_gym(
    action: str = "status",
    port: int = 3999,
    findings_path: str = "",
    out_path: str = "",
) -> str:
    """bounty-gym 本地受控靶场（127.0.0.1）— 练攻击面/假设/PoC/证据门，不碰外部资产。

    action:
      status = 探测端口 + 已启动 pid；
      start = 启动 gym/server.py（默认 3999，后台、无控制台窗口）；
      stop = 停止本 server 启动的靶场；
      scenarios = 列出 ground truth（scenarios.json）；
      score = 用 findings_path 的 JSON 对照 scenarios 计分（recall/precision/FP/gate），
              可选 out_path 写结果文件。
    """
    action = (action or "status").strip().lower()
    gym = _SCRIPTS / "gym"
    if action not in ("status", "start", "stop", "scenarios", "score"):
        return _err(f"unknown action {action!r} (status|start|stop|scenarios|score)")
    if action == "scenarios":
        path = gym / "scenarios.json"
        if not path.is_file():
            return _err(f"scenarios missing: {path}")
        data = json.loads(path.read_text(encoding="utf-8"))
        return _ok(count=len(data), scenarios=data, path=str(path))
    if action == "status":
        running = _gym_running(port)
        return _ok(
            running=running,
            port=port,
            url=f"http://127.0.0.1:{port}" if running else "",
            pid=(_GYM.get("proc").pid if _GYM.get("proc") and running else None),
        )
    if action == "start":
        if _gym_running(port):
            return _ok(started=False, running=True, port=port, note="already listening")
        server = gym / "server.py"
        if not server.is_file():
            return _err(f"gym server missing: {server}")
        log = gym / "gym.log"
        try:
            flags = (
                getattr(subprocess, "CREATE_NO_WINDOW", 0)
                if sys.platform == "win32"
                else 0
            )
            fh = open(log, "a", encoding="utf-8", errors="replace")  # noqa: SIM115
            proc = subprocess.Popen(
                [sys.executable, str(server), "--port", str(int(port))],
                stdin=subprocess.DEVNULL,
                stdout=fh,
                stderr=subprocess.STDOUT,
                creationflags=flags,
                shell=False,
            )
            fh.close()
        except OSError as exc:
            return _err(f"failed to start gym: {exc}")
        for _ in range(20):
            time.sleep(0.15)
            if _gym_running(port):
                break
        _GYM.update({"proc": proc, "port": int(port), "log": str(log)})
        return _ok(
            started=True,
            running=_gym_running(port),
            port=port,
            pid=proc.pid,
            url=f"http://127.0.0.1:{port}",
            log=str(log),
        )
    if action == "stop":
        proc = _GYM.get("proc")
        if proc is None or proc.poll() is not None:
            return _ok(stopped=False, note="not started by this server process")
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
        _GYM.update({"proc": None})
        return _ok(stopped=True, port=port)
    # score
    if not findings_path.strip():
        return _err("findings_path is required for action=score")
    fpath = Path(findings_path)
    spath = gym / "scenarios.json"
    if not fpath.is_file():
        return _err(f"findings file missing: {fpath}")
    if not spath.is_file():
        return _err(f"scenarios missing: {spath}")
    raw = json.loads(fpath.read_text(encoding="utf-8"))
    findings = raw.get("findings", raw) if isinstance(raw, dict) else raw
    scenarios = json.loads(spath.read_text(encoding="utf-8"))
    score = score_findings(findings, scenarios)
    if out_path.strip():
        Path(out_path).write_text(
            json.dumps(score, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        score["out_path"] = out_path
    return _ok(**score)


def bounty_takeover_scan(domain: str, timeout_s: int = 900) -> str:
    """被动子域接管侦察（CT 枚举 → DNS 掉线分类 → HTTP 签名验证）。零登录、GET/HEAD、合规门控。

    只对台账中 in_scope+authorized 的 domain 目标执行；纯被动，不登录、不 claim、不利用。
    proof-of-takeover / claim 是独立的、需用户批准的动作，本工具绝不执行。
    依赖 dnspython + requests（缺失时返回明确错误）。立即返回 scan_id，用
    bounty_takeover_status(scan_id=...) 轮询。产物落盘 BOUNTY_ROOT/artifacts/<domain>/。
    """
    row, deny = _require_authorized(domain)
    if deny:
        return _err(deny)
    if row["kind"] != "domain":
        return _err(
            "takeover scan applies to domain targets only (this is a repo target)"
        )
    missing = [n for n in ("dns", "requests") if importlib.util.find_spec(n) is None]
    if missing:
        return _err(
            f"missing deps for takeover scan: {missing} (pip install dnspython requests)"
        )
    d = row["domain"]
    adir = _art_dir(d)
    timeout_s = max(1, int(timeout_s))
    with _db() as conn:
        cur = conn.execute(
            "INSERT INTO runs (target_id, stage, status, summary, artifact, started_at, finished_at) "
            "VALUES (?,?,?, '', '', ?, '')",
            (row["id"], "takeover_passive", "running", _now()),
        )
        scan_id = int(cur.lastrowid)
    cancel_event = threading.Event()
    meta = {
        "t0": time.monotonic(),
        "timeout": timeout_s,
        "thread": None,
        "cancel_event": cancel_event,
    }
    _TAKEOVER_RUNNING[scan_id] = meta
    t = threading.Thread(
        target=_parent_attr("takeover_worker"),
        args=(scan_id, d, adir, _db, _now, cancel_event),
        daemon=True,
    )
    meta["thread"] = t
    t.start()
    return _ok(
        scan_id=scan_id,
        stage="takeover_passive",
        status="running",
        hint="poll bounty_takeover_status(scan_id=...) until status != 'running'",
    )


def bounty_takeover_status(scan_id: int) -> str:
    """轮询被动接管扫描状态；超时会请求取消 worker（不再继续调度新查询）。"""
    with _db() as conn:
        row = conn.execute(
            "SELECT r.*, t.domain FROM runs r JOIN targets t ON t.id = r.target_id WHERE r.id = ?",
            (scan_id,),
        ).fetchone()
    if row is None:
        return _err(f"scan #{scan_id} not found")
    meta = _TAKEOVER_RUNNING.get(scan_id)
    if meta is None:
        if row["finished_at"]:
            stored = (
                json.loads(row["summary"])
                if row["summary"]
                else {"status": row["status"]}
            )
            return _ok(scan_id=scan_id, finished=True, **stored)
        return _ok(
            scan_id=scan_id,
            status="orphaned",
            hint="server restarted while scan was running — rerun bounty_takeover_scan",
        )
    thread = meta.get("thread")
    if thread is not None and thread.is_alive():
        if time.monotonic() - meta["t0"] > meta["timeout"]:
            event = meta.get("cancel_event")
            if event is not None:
                event.set()
            return _ok(
                scan_id=scan_id,
                status="timeout",
                cancel_requested=True,
                hint="scan exceeded timeout_s; cancellation requested — poll again for final status",
            )
        return _ok(
            scan_id=scan_id,
            stage="takeover_passive",
            status="running",
            elapsed_s=round(time.monotonic() - meta["t0"], 1),
        )
    stored = json.loads(row["summary"]) if row["summary"] else {"status": row["status"]}
    return _ok(scan_id=scan_id, finished=True, **stored)

