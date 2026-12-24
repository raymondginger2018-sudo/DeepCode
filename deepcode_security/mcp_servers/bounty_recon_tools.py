"""bounty_recon_tools split out of bounty_mcp.py."""

from __future__ import annotations

from .bounty_mcp_common import (
    BIN,
    Path,
    STAGE_TIMEOUT_CAP,
    _ARTIFACTS,
    _NEXT_STAGE,
    _RUNNING,
    _RUN_LOCK,
    _SCRIPTS,
    _STAGES,
    _STAGE_INPUTS,
    _apply_policy_to_argv,
    _clamp_flag,
    _db,
    _enh,
    _err,
    _katana_field_scope,
    _load_policy,
    _now,
    _ok,
    _program_watch_warning,
    _require_authorized,
    _set_flag,
    _slug,
    json,
    kill_tree,
    quiescence_state,
    re,
    sqlite3,
    subprocess,
    threading,
    time,
)

from .bounty_plus import (
    filter_artifact,
    filter_lines,
    load_program_scope_text,
)


import sys

STAGE_TIMEOUT = int(__import__("os").environ.get("BOUNTY_STAGE_TIMEOUT", "600"))


_PARENT_MODULE = None


def _parent_attr(name: str):
    if _PARENT_MODULE is None:
        raise RuntimeError("bounty_mcp parent module is not loaded")
    return getattr(_PARENT_MODULE, name)


_FUNCTIONS = (
    "_art_dir",
    "_read_lines",
    "_summarize",
    "_finish_run",
    "_scope_text_for",
    "_scoped_input",
    "_apply_post_filter",
    "_terminate_proc",
    "_watchdog_tick",
    "_watchdog_loop",
    "bounty_recon_run",
    "bounty_recon_status",
    "bounty_recon_cancel",
    "_probe_tool_version",
    "bounty_tool_health",
    "bounty_recon_where",
)


def register(mcp, ns):
    global _PARENT_MODULE
    _PARENT_MODULE = sys.modules.get(ns.get("__name__", ""))
    g = globals()
    for name in _FUNCTIONS:
        if not name.startswith("_"):
            mcp.tool()(g[name])


def _art_dir(domain: str) -> Path:
    p = _parent_attr("ROOT") / "artifacts" / _slug(domain)
    p.mkdir(parents=True, exist_ok=True)
    return p


def _read_lines(path: Path, pattern: str = r"https?://\S+") -> list[str]:
    if not path.exists():
        return []
    out = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        m = re.search(pattern, line.strip())
        if m:
            out.append(m.group(0))
    return out


def _summarize(
    stage: str, adir: Path, status: str, elapsed_s: float, log_tail: str, tool: Path
) -> dict:
    """读产物 → 结构化摘要（行数/样例/360 复查）。stdout-only 阶段的产物就是 log 本身。"""
    art_path = adir / _ARTIFACTS[stage]
    log_path = adir / f"{stage}.log"
    if stage in ("katana", "gau", "js") and not art_path.exists() and log_path.exists():
        # stdout-only：log 即产物（copy 而非 move，log 保留作证据）
        art_path.write_text(
            log_path.read_text(encoding="utf-8", errors="replace"), encoding="utf-8"
        )
    lines: list[str] = []
    if art_path.exists():
        raw = art_path.read_text(encoding="utf-8", errors="replace")
        if stage == "content":
            # JSONL: 先按对象解析取 url, 失败再退回 URL 正则
            for ln in raw.splitlines():
                ln = ln.strip()
                if not ln:
                    continue
                try:
                    obj = json.loads(ln)
                    lines.append(str(obj.get("url") or ln))
                except (json.JSONDecodeError, ValueError):
                    lines.extend(_read_lines(art_path))
                    break
        else:
            lines = _read_lines(art_path) or [
                ln for ln in raw.splitlines() if ln.strip()
            ]
    # Tools can emit the same row twice (naabu connect-scan + retries reported
    # localhost:445/80/135 twice in the 2026-10-08 smoke run) — count/sample
    # must be unique results; the raw artifact on disk is left untouched.
    lines = list(dict.fromkeys(lines))
    summary = {
        "stage": stage,
        "status": status,
        "elapsed_s": round(elapsed_s, 1),
        "artifact": str(art_path) if art_path.exists() else "",
        "count": len(lines),
        "sample": lines[:5],
        "log_tail": log_tail,
        "av_killed": not tool.exists(),
    }
    if summary["av_killed"]:
        summary["av_warning"] = (
            f"AV (360) deleted the tool binary — add {BIN} "
            "to the 360 trust list (see .deepcode/skills/tool-index.md 2026-10-08)"
        )
    if (
        status == "ok"
        and summary["count"] == 0
        and stage
        in (
            "httpx",
            "naabu",
            "gau",
            "js",
            "content",
            "nuclei",
        )
    ):
        # 2026-10-09: run 32/35 间歇性出口故障(DNS/连接全快速失败) → httpx rc=0
        # 静默 0 结果，与"目标真没响应"不可区分（假阴性）。显式告警要求复跑确认。
        summary["warning"] = (
            "0 results with exit 0 — may be a transient DNS/network false "
            "negative; re-run the stage to confirm before trusting empty output"
        )
    return summary


def _finish_run(run_id: int, meta: dict, status: str) -> dict:
    """收尾（幂等）：产物后过滤、汇总、写回 runs 表、注销进程。并发调用返回同一结果。"""
    with _RUN_LOCK:
        if meta.get("finished"):
            return dict(meta.get("result") or {"run_id": run_id, "status": status})
        adir: Path = meta["adir"]
        stage = meta["stage"]
        log_path: Path = meta["log"]
        if stage in ("katana", "gau", "js"):
            art_path = adir / _ARTIFACTS[stage]
            if not art_path.exists() and log_path.exists():
                art_path.write_text(
                    log_path.read_text(encoding="utf-8", errors="replace"),
                    encoding="utf-8",
                )
        post_filter_result = None
        if meta.get("post_filter"):
            try:
                post_filter_result = _apply_post_filter(
                    stage, adir, meta["post_filter"]
                )
            except Exception as exc:  # noqa: BLE001 — post-filter failure must be visible
                post_filter_result = {
                    "status": "error",
                    "error": f"{type(exc).__name__}: {exc}",
                }
        log_tail = ""
        if log_path.exists():
            log_tail = log_path.read_text(encoding="utf-8", errors="replace").strip()[
                -500:
            ]
        elapsed = time.monotonic() - meta["t0"]
        summary = _summarize(stage, adir, status, elapsed, log_tail, meta["tool"])
        summary["run_id"] = run_id
        if meta.get("scope_filter"):
            summary["scope_filter"] = meta["scope_filter"]
        if post_filter_result is not None:
            summary["post_filter"] = post_filter_result
        if meta.get("field_scope"):
            summary["field_scope"] = meta["field_scope"]
        if meta.get("policy"):
            summary["policy"] = meta["policy"]
        if meta.get("policy_applied"):
            summary["policy_applied"] = meta["policy_applied"]
        if meta.get("cancel_reason"):
            summary["cancel_reason"] = meta["cancel_reason"]
        if meta.get("timed_out_by"):
            summary["timed_out_by"] = meta["timed_out_by"]
        if meta.get("kill_info"):
            summary["kill_info"] = meta["kill_info"]
        # 覆盖账本摘要与盲区（若 bounty_surface_build 已生成）
        cov = _enh.coverage_summary(adir)
        if cov.get("ok"):
            summary["coverage"] = cov.get("summary")
            summary["coverage_blind_spots"] = [
                unit.get("coverage_id")
                for unit in cov.get("units") or []
                if unit.get("status") not in {"covered", "candidate"}
            ]
        with _db() as conn:
            conn.execute(
                "UPDATE runs SET status=?, summary=?, artifact=?, finished_at=? WHERE id=?",
                (
                    status,
                    json.dumps(summary, ensure_ascii=False),
                    summary.get("artifact", ""),
                    _now(),
                    run_id,
                ),
            )
            conn.commit()
        _RUNNING.pop(run_id, None)
        summary["quiescence"] = quiescence_state(adir, _RUNNING)
        meta["result"] = summary
        meta["finished"] = True
        return dict(summary)


def _scope_text_for(row: sqlite3.Row) -> tuple[str, list[str], str]:
    """取 scope 原文: 台账 scope_text 优先, 空则复用 bounty/scope_audit 的 h1 读取。"""
    text = (row["scope_text"] or "").strip()
    if text:
        return text, [], "ledger"
    text, warnings = load_program_scope_text(row["program"] or "")
    return text.strip(), warnings, "h1_scopes" if text.strip() else "missing"


def _scoped_input(
    row: sqlite3.Row,
    adir: Path,
    stage: str,
    allow_unfiltered: bool = False,
    scope: tuple[str, list[str], str] | None = None,
) -> tuple[Path | None, dict, str | None]:
    """下游阶段的输入按 scope 过滤 → (可用输入路径, 元信息, 错误)。fail-closed。"""
    src_name, dst_name, url_mode = _STAGE_INPUTS[stage]
    src = adir / src_name
    if (
        not src.exists()
        or not src.read_text(encoding="utf-8", errors="replace").strip()
    ):
        return None, {}, f"{src_name} empty/missing — run prerequisite stage first"
    text, warnings, source = scope or _scope_text_for(row)
    if not text:
        meta = {
            "status": "skipped_unfiltered_override" if allow_unfiltered else "refused",
            "reason": "no scope_text in ledger or h1 scopes",
            "input": src_name,
            "source": source,
            "allow_unfiltered": bool(allow_unfiltered),
        }
        if warnings:
            meta["warnings"] = warnings
        if not allow_unfiltered:
            return (
                None,
                meta,
                "no scope_text in ledger or h1 scopes — recon refused (fail-closed); "
                "register the target with scope_text=<expand detail layer>, or pass "
                "allow_unfiltered=True only after manual scope verification",
            )
        return src, meta, None
    res = filter_artifact(src, adir / dst_name, text, row["domain"], url_mode)
    meta = {
        "status": "filtered",
        "input": src_name,
        "output": dst_name,
        "source": source,
        **res["stats"],
        "dropped_sample": res["dropped"],
    }
    if warnings:
        meta["warnings"] = warnings
    if not res["kept"]:
        return (
            None,
            meta,
            f"scope filter kept 0/{res['stats']['input']} lines from {src_name} — "
            "all candidates are OUT/UNKNOWN; widen scope_text or verify the program scope "
            "before testing",
        )
    return adir / dst_name, meta, None


def _apply_post_filter(stage: str, adir: Path, pf: dict) -> dict | None:
    """Post-filter a stage artifact against scope_text; raw kept as <stem>.raw<suffix>."""
    art = adir / _ARTIFACTS[stage]
    if not art.exists():
        return None
    raw_lines = [
        ln
        for ln in art.read_text(encoding="utf-8", errors="replace").splitlines()
        if ln.strip()
    ]
    raw_path = art.with_name(f"{art.stem}.raw{art.suffix}")
    raw_path.write_text(
        "\n".join(raw_lines) + ("\n" if raw_lines else ""), encoding="utf-8"
    )
    res = filter_lines(
        raw_lines, pf.get("text", ""), pf.get("domain", ""), pf.get("url_mode", True)
    )
    art.write_text(
        "\n".join(res["kept"]) + ("\n" if res["kept"] else ""), encoding="utf-8"
    )
    dropped_path = art.with_name(f"{art.stem}.dropped.json")
    try:
        dropped_path.write_text(
            json.dumps(res["dropped"][:500], ensure_ascii=False, indent=1),
            encoding="utf-8",
        )
    except OSError:
        pass
    return {
        "status": "filtered",
        "input": art.name,
        "output": art.name,
        "raw": str(raw_path),
        "source": pf.get("source", ""),
        **res["stats"],
        "dropped_sample": res["dropped"][:50],
    }


def _terminate_proc(proc) -> dict:
    """Kill a child process tree and wait for it."""
    info: dict = {}
    pid = getattr(proc, "pid", None)
    poll = getattr(proc, "poll", None)
    try:
        if pid and callable(poll) and poll() is None:
            info["kill_tree"] = kill_tree(int(pid))
    except Exception as exc:  # noqa: BLE001
        info["kill_tree_error"] = f"{type(exc).__name__}: {exc}"
    try:
        proc.kill()
    except Exception as exc:  # noqa: BLE001
        info["kill_error"] = f"{type(exc).__name__}: {exc}"
    try:
        proc.wait(timeout=10)
    except TypeError:
        try:
            proc.wait()
        except Exception:  # noqa: BLE001
            pass
    except Exception:  # noqa: BLE001
        pass
    return info


def _watchdog_tick(run_id: int, meta: dict) -> bool:
    """One lifecycle check; returns True when the run is finished/timed out."""
    if meta.get("finished"):
        return True
    proc = meta["proc"]
    rc = proc.poll()
    if rc is not None:
        status = "ok" if rc == 0 else f"exit:{rc}"
        _finish_run(run_id, meta, status)
        return True
    if time.monotonic() - meta["t0"] > meta["timeout"]:
        meta["kill_info"] = _terminate_proc(proc)
        meta["timed_out_by"] = "watchdog"
        _finish_run(run_id, meta, "timeout")
        return True
    return False


def _watchdog_loop(run_id: int, meta: dict) -> None:
    while True:
        try:
            if _watchdog_tick(run_id, meta):
                return
        except Exception:  # noqa: BLE001 — watchdog must never crash the server
            return
        remaining = meta["timeout"] - (time.monotonic() - meta["t0"])
        time.sleep(max(0.05, min(0.5, remaining)))


def bounty_recon_run(
    domain: str,
    stage: str = "subfinder",
    timeout_s: int = STAGE_TIMEOUT,
    allow_unfiltered: bool = False,
    policy_ack: bool = False,
) -> str:
    """启动一个侦察阶段（异步：立即返回 run_id，用 bounty_recon_status 轮询结果）。

    stage 依赖链（2026-12-06 扩展）：
      subfinder → subs.txt；dnsx(读 subs) → dnsx.txt；httpx(读 subs) → live.txt；
      gau(裸域名, 历史 URL) → gau.txt；naabu(裸域名) → ports.txt；
      katana(读 live) → urls.txt；js(读 live, katana -jc -jsl -kf all) → js.txt；
      content(读 live, ffuf 低速率) → content.txt；nuclei(读 live) → nuclei.txt。
    scope fail-closed：ALL 阶段要求台账 scope_text（或 program h1 scopes）非空；为空 →
    拒绝，除非显式 allow_unfiltered=True（须已人工核对 scope，原因记入摘要）。
    dnsx/httpx/katana/js/content/nuclei 输入先按 scope 过滤；subfinder/gau/naabu/katana/js
    的产物在收尾时再按 scope 后过滤（原始保留 *.raw.txt，丢弃样本进 *.dropped.json）。
    katana/js 额外用 -fs regex 限定爬取字段域。
    policy profile：自动注入 required_headers / user_agent / max_rate / max_threads，
    forbidden_stages 直接拒绝；auto_scan_allowed=false 或 requires_prior_notice=true 时需
    policy_ack=True。同一目标同阶段已有运行中的 run → 拒绝（先 cancel/等完成）。
    timeout_s 生效范围 30..STAGE_TIMEOUT_CAP（默认 7200s），默认值 600s；后台 watchdog
    独立强制超时，不依赖轮询。取消用 bounty_recon_cancel(run_id)。
    """
    if stage not in _STAGES:
        return _err(f"unknown stage {stage!r}, expect one of {_STAGES}")
    row, deny = _require_authorized(domain)
    if deny:
        return _err(deny)
    if row["kind"] != "domain":
        return _err("recon applies to domain targets only (this is a repo target)")
    if not (row["scope_audited_at"] or "").strip():
        return _err(
            f"target '{row['domain']}' not scope-audited — run bounty_scope_audit first (侦察前 MUST 过 §2)"
        )
    d = row["domain"]
    adir = _art_dir(d)
    timeout_s = max(30, min(int(timeout_s), STAGE_TIMEOUT_CAP))

    policy, policy_warnings = _load_policy(row)
    program = row["program"] if "program" in row.keys() else ""
    if stage in policy["forbidden_stages"]:
        return _err(
            f"stage '{stage}' is forbidden by policy profile of program '{program}'",
            policy=policy,
        )
    if not policy["auto_scan_allowed"] and not policy_ack:
        return _err(
            "program policy disallows automatic scanning (auto_scan_allowed=false) — "
            "set policy_ack=True only after manual approval",
            policy=policy,
        )
    if policy["requires_prior_notice"] and not policy_ack:
        return _err(
            "program policy requires prior notice before testing (requires_prior_notice=true) — "
            "send the required notice first, then set policy_ack=True",
            policy=policy,
        )

    text, warnings, source = _scope_text_for(row)
    scope_meta: dict = {}
    scoped: Path | None = None
    if stage in _STAGE_INPUTS:
        scoped, scope_meta, deny = _scoped_input(
            row,
            adir,
            stage,
            allow_unfiltered=allow_unfiltered,
            scope=(text, warnings, source),
        )
        if deny:
            return _err(deny, scope_filter=scope_meta)
    else:
        if not text:
            override_meta = {
                "status": "skipped_unfiltered_override"
                if allow_unfiltered
                else "refused",
                "reason": "no scope_text in ledger or h1 scopes",
                "source": source,
                "allow_unfiltered": bool(allow_unfiltered),
            }
            if warnings:
                override_meta["warnings"] = warnings
            if not allow_unfiltered:
                return _err(
                    "no scope_text in ledger or h1 scopes — recon refused (fail-closed) for ALL "
                    "stages; register the target with scope_text=<expand detail layer>, or pass "
                    "allow_unfiltered=True only after manual scope verification",
                    scope_filter=override_meta,
                )
            scope_meta = override_meta
        else:
            scope_meta = {
                "status": "post_filtered",
                "source": source,
                "scope_text": True,
                "note": f"{stage} artifact will be post-filtered against scope_text before summary",
            }
            if warnings:
                scope_meta["warnings"] = warnings

    policy_applied: dict = {}
    fs_pattern = (
        _katana_field_scope(text, d) if (text and stage in ("katana", "js")) else ""
    )
    if stage == "subfinder":
        argv = ["-d", d, "-silent", "-nc", "-o", str(adir / "subs.txt")]
    elif stage == "dnsx":
        argv = [
            "-l",
            str(scoped),
            "-silent",
            "-nc",
            "-a",
            "-resp",
            "-o",
            str(adir / "dnsx.txt"),
        ]
    elif stage == "httpx":
        argv = [
            "-l",
            str(scoped),
            "-silent",
            "-status-code",
            "-nc",
            "-retries",
            "2",
            "-o",
            str(adir / "live.txt"),
        ]
    elif stage == "gau":
        # 纯被动历史 URL（wayback/commoncrawl/otx/urlscan）；-subs 含子域
        argv = [
            "--subs",
            "--threads",
            "5",
            "--timeout",
            "30",
            "--o",
            str(adir / "gau.txt"),
            d,
        ]
    elif stage == "naabu":
        argv = ["-host", d, "-silent", "-nc", "-o", str(adir / "ports.txt")]
    elif stage == "katana":
        argv = [
            "-d",
            "2",
            "-silent",
            "-nc",
            "-timeout",
            "10",
            "-o",
            str(adir / "urls.txt"),
        ]
        if fs_pattern:
            argv += ["-fs", fs_pattern]
    elif stage == "js":
        argv = [
            "-d",
            "3",
            "-jc",
            "-jsl",
            "-kf",
            "all",
            "-silent",
            "-nc",
            "-timeout",
            "10",
            "-o",
            str(adir / "js.txt"),
        ]
        if fs_pattern:
            argv += ["-fs", fs_pattern]
    elif stage == "content":
        runner = _SCRIPTS / "recon_content.py"
        wordlist = _SCRIPTS / "wordlists" / "common_paths.txt"
        if not runner.is_file():
            return _err(f"content runner missing: {runner}")
        if not wordlist.is_file():
            return _err(f"content wordlist missing: {wordlist}")
        argv = [
            str(runner),
            "--live",
            str(scoped),
            "--wordlist",
            str(wordlist),
            "--out",
            str(adir / "content.txt"),
            "--max-hosts",
            "5",
            "--rate",
            "10",
            "--per-host-timeout",
            "60",
        ]
        if policy["max_rate"]:
            argv = _clamp_flag(argv, "--rate", int(policy["max_rate"]))
        if policy["max_threads"]:
            argv = _set_flag(argv, "--threads", int(policy["max_threads"]))
        for name, value in (policy["required_headers"] or {}).items():
            argv += ["--header", f"{name}: {value}"]
        if policy["user_agent"]:
            argv += ["--user-agent", policy["user_agent"]]
        policy_applied = {
            "headers": sorted(policy["required_headers"] or {}),
            "user_agent": bool(policy["user_agent"]),
            "max_rate": policy["max_rate"],
            "max_threads": policy["max_threads"],
        }
    else:  # nuclei
        live = _read_lines(scoped)
        if not live:
            return _err(f"{scoped.name} empty — no in-scope live URLs")
        # -l 吃 URL 清单；只跑 high/critical，nc 去色，低并发低速
        live_file = adir / "live_urls.txt"
        live_file.write_text("\n".join(live) + "\n", encoding="utf-8")
        argv = [
            "-l",
            str(live_file),
            "-severity",
            "high,critical",
            "-silent",
            "-nc",
            "-retries",
            "1",
            "-c",
            "10",
            "-rl",
            "50",
            "-o",
            str(adir / "nuclei.txt"),
        ]
    if stage != "content":
        argv, policy_applied = _apply_policy_to_argv(stage, argv, policy)

    try:
        tool = _parent_attr("_find_tool")(stage)
    except FileNotFoundError as exc:
        return _err(str(exc), scope_filter=scope_meta or None, policy=policy)
    if not tool.exists():  # 360 AV 可能在 which 之后删 exe — fail-fast 不开线程
        return _err(
            f"tool '{stage}' vanished at {tool} (360 AV?) — see .deepcode/skills/tool-index.md",
            scope_filter=scope_meta or None,
            policy=policy,
        )

    input_text = ""
    if stage in ("katana", "js"):
        urls = _read_lines(scoped)
        if not urls:
            return _err(f"{scoped.name} empty — no in-scope live URLs")
        input_text = "\n".join(urls) + "\n"

    # Lifecycle: reap stale DB rows + refuse duplicate running stage.
    with _db() as conn:
        stale_rows = [
            r["id"]
            for r in conn.execute(
                "SELECT id FROM runs WHERE target_id = ? AND stage = ? AND status = 'running' "
                "AND COALESCE(finished_at, '') = ''",
                (row["id"], stage),
            )
            if r["id"] not in _RUNNING
        ]
        for sid in stale_rows:
            conn.execute(
                "UPDATE runs SET status = 'stale', summary = ?, finished_at = ? "
                "WHERE id = ? AND status = 'running'",
                (
                    json.dumps(
                        {
                            "status": "stale",
                            "note": "stale running row reaped at new run start "
                            "(server restarted or process lost)",
                        },
                        ensure_ascii=False,
                    ),
                    _now(),
                    sid,
                ),
            )
        if stale_rows:
            conn.commit()
    for rid, existing in list(_RUNNING.items()):
        if (
            existing.get("target_id") == row["id"]
            and existing.get("stage") == stage
            and not existing.get("finished")
        ):
            proc = existing.get("proc")
            try:
                rc = proc.poll() if proc is not None else 0
            except Exception:  # noqa: BLE001
                rc = 0
            if rc is None:
                return _err(
                    f"stage '{stage}' already running for {d} (run_id={rid}); "
                    "poll bounty_recon_status or cancel it with bounty_recon_cancel first",
                    existing_run_id=rid,
                    stage=stage,
                    domain=d,
                    scope_filter=scope_meta or None,
                    policy=policy,
                )

    # content 阶段用 Python runner 驱动 ffuf；spawn 的 exe 与健康检查的 tool 分开
    spawn_exe = Path(sys.executable) if stage == "content" else tool
    started = _now()
    with _db() as conn:
        cur = conn.execute(
            "INSERT INTO runs (target_id, stage, status, summary, artifact, started_at, finished_at) "
            "VALUES (?,?,?, '', '', ?, '')",
            (row["id"], stage, "running", started),
        )
        run_id = int(cur.lastrowid)

    log_path = adir / f"{stage}.log"
    log_fh = None
    try:
        # Popen needs an already-open handle to hand the child; we close our
        # copy right after spawn (see below), so no long-lived fd here.
        log_fh = open(log_path, "w", encoding="utf-8", errors="replace")  # noqa: SIM115
        proc = subprocess.Popen(
            [str(spawn_exe), *argv],
            stdin=subprocess.PIPE if input_text else subprocess.DEVNULL,
            stdout=log_fh,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            shell=False,
        )
        log_fh.close()  # 父进程关自己的句柄，子进程持有 dup
        log_fh = None
        if input_text:
            proc.stdin.write(input_text)
            proc.stdin.close()
    except OSError as exc:
        if log_fh is not None:
            log_fh.close()
        with _db() as conn:
            conn.execute(
                "UPDATE runs SET status='error', finished_at=? WHERE id=?",
                (_now(), run_id),
            )
        return _err(f"failed to start {stage}: {exc}")

    post_filter = None
    if text and stage in ("subfinder", "gau", "naabu", "katana", "js"):
        post_filter = {
            "text": text,
            "source": source,
            "domain": d,
            "url_mode": stage in ("gau", "katana", "js"),
        }
    meta = {
        "proc": proc,
        "t0": time.monotonic(),
        "timeout": timeout_s,
        "tool": tool,
        "stage": stage,
        "adir": adir,
        "log": log_path,
        "scope_filter": scope_meta or None,
        "target_id": row["id"],
        "domain": d,
        "started_at": started,
        "policy": policy,
        "policy_applied": policy_applied,
        "post_filter": post_filter,
        "field_scope": fs_pattern,
        "finished": False,
    }
    _RUNNING[run_id] = meta
    watchdog = threading.Thread(
        target=_watchdog_loop,
        args=(run_id, meta),
        name=f"bounty-recon-watchdog-{run_id}",
        daemon=True,
    )
    meta["watchdog"] = watchdog
    watchdog.start()
    watch_warning = _program_watch_warning(program)
    result_payload = {
        "run_id": run_id,
        "stage": stage,
        "status": "running",
        "scope_filter": scope_meta or None,
        "policy": policy,
        "policy_applied": policy_applied,
        "quiescence": quiescence_state(adir, _RUNNING),
        "hint": "poll bounty_recon_status(run_id=...) until status != 'running'",
    }
    if policy_warnings:
        result_payload["policy_warnings"] = policy_warnings
    if watch_warning:
        result_payload["program_watch_warning"] = watch_warning
    if fs_pattern:
        result_payload["field_scope"] = fs_pattern
    return _ok(**result_payload)


def bounty_recon_status(run_id: int) -> str:
    """轮询侦察阶段状态；完成后返回产物摘要（count/sample/artifact）并写回台账。"""
    with _db() as conn:
        row = conn.execute(
            "SELECT r.*, t.domain FROM runs r JOIN targets t ON t.id = r.target_id WHERE r.id = ?",
            (run_id,),
        ).fetchone()
    if row is None:
        return _err(f"run #{run_id} not found")

    meta = _RUNNING.get(run_id)
    if meta is None:
        if row["finished_at"]:  # 本 server 生命周期内已完成
            stored = (
                json.loads(row["summary"])
                if row["summary"]
                else {"status": row["status"]}
            )
            payload = dict(stored)
            payload.setdefault("run_id", run_id)
            payload["finished"] = True
            return _ok(**payload)
        return _ok(
            run_id=run_id,
            status="orphaned",
            hint="server restarted while stage was running — rerun the stage "
            "(artifacts are kept, stages are idempotent)",
        )

    rc = meta["proc"].poll()
    if rc is None:
        elapsed = time.monotonic() - meta["t0"]
        if elapsed > meta["timeout"]:
            meta["kill_info"] = _terminate_proc(meta["proc"])
            meta["timed_out_by"] = "status_poll"
            return _ok(**_finish_run(run_id, meta, "timeout"))
        return _ok(
            run_id=run_id,
            stage=meta["stage"],
            status="running",
            elapsed_s=round(elapsed, 1),
            quiescence=quiescence_state(meta["adir"], _RUNNING),
        )
    status = "ok" if rc == 0 else f"exit:{rc}"
    return _ok(**_finish_run(run_id, meta, status))


def bounty_recon_cancel(run_id: int, reason: str = "cancelled by operator") -> str:
    """取消运行中的侦察阶段：杀进程树并收尾（status=cancelled），返回最终摘要。

    watchdog 超时/正常退出同样经 _finish_run 幂等收尾；对已结束的 run 返回错误说明当前状态。
    """
    with _db() as conn:
        row = conn.execute(
            "SELECT id, status, finished_at FROM runs WHERE id = ?", (run_id,)
        ).fetchone()
    if row is None:
        return _err(f"run #{run_id} not found")
    meta = _RUNNING.get(run_id)
    if meta is None:
        if row["finished_at"] or row["status"] != "running":
            return _err(f"run #{run_id} is not running (status={row['status']})")
        with _db() as conn:
            summary = {
                "status": "cancelled",
                "run_id": run_id,
                "cancel_reason": reason,
                "note": "process not tracked by this server (restart?)",
            }
            conn.execute(
                "UPDATE runs SET status='cancelled', summary=?, finished_at=? "
                "WHERE id=? AND status='running'",
                (json.dumps(summary, ensure_ascii=False), _now(), run_id),
            )
            conn.commit()
        return _ok(**summary)
    meta["cancel_reason"] = reason
    meta["kill_info"] = _terminate_proc(meta["proc"])
    summary = _finish_run(run_id, meta, "cancelled")
    return _ok(**summary)


def _probe_tool_version(tool: Path, timeout: float = 5.0) -> dict:
    """Run the tool with -version/--version to prove it is executable."""
    try:
        if not tool.exists():
            return {"ok": False, "error": "missing"}
        if not tool.is_file() or tool.stat().st_size == 0:
            return {"ok": False, "error": "empty or not a regular file"}
    except OSError as exc:
        return {"ok": False, "error": f"stat failed: {exc}"}
    last = "no version output"
    for flag in ("-version", "--version", "-V"):
        try:
            proc = subprocess.run(
                [str(tool), flag],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
                stdin=subprocess.DEVNULL,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            last = f"{type(exc).__name__}: {exc}"[:160]
            continue
        out = (proc.stdout or "") + (proc.stderr or "")
        first = next((ln.strip() for ln in out.splitlines() if ln.strip()), "")
        if proc.returncode == 0 and first:
            return {
                "ok": True,
                "version": first[:160],
                "returncode": proc.returncode,
            }
        last = (
            f"rc={proc.returncode}: {first[:120]}"
            if first
            else f"rc={proc.returncode} with empty output"
        )
    return {"ok": False, "error": last}


def bounty_tool_health() -> str:
    """侦察工具链健康检查：存在性 + 可执行 + -version 探测 + 是否刚被杀软删掉。

    返回每个 stage 的 {path, alive, version, version_ok[, hint]}；跑 recon 前先调它。
    """
    report = {}
    for stage in _STAGES:
        try:
            tool = _parent_attr("_find_tool")(stage)
            alive = tool.exists()  # 360 删文件是主风险，存在性即核心指标
            report[stage] = {"path": str(tool), "alive": alive}
            if not alive:
                report[stage]["hint"] = (
                    "binary vanished (360 AV?) — restore from zip, see tool-index.md"
                )
            else:
                probe = _probe_tool_version(tool)
                report[stage]["version"] = probe.get("version", "")
                report[stage]["version_ok"] = bool(probe.get("ok"))
                if not probe.get("ok"):
                    report[stage]["hint"] = (
                        f"version probe failed ({probe.get('error', 'unknown')}) — "
                        "binary may be corrupt/blocked; see tool-index.md"
                    )
        except FileNotFoundError:
            report[stage] = {
                "alive": False,
                "hint": "missing — see .deepcode/skills/tool-index.md",
            }
    return _ok(tools=report, bin_dir=str(BIN), bin_exists=BIN.exists())


def bounty_recon_where(domain: str) -> str:
    """战役续跑面板：列出该目标所有产物计数、最近 run、下一步建议与 scope 来源。"""
    row, deny = _require_authorized(domain)
    if deny:
        return _err(deny)
    if row["kind"] != "domain":
        return _err("recon_where applies to domain targets only")
    adir = _art_dir(row["domain"])
    artifacts = {}
    missing = []
    for stage, name in _ARTIFACTS.items():
        path = adir / name
        lines = []
        if path.exists():
            lines = [
                ln.strip()
                for ln in path.read_text(
                    encoding="utf-8", errors="replace"
                ).splitlines()
                if ln.strip()
            ]
        artifacts[stage] = {
            "file": str(path),
            "exists": path.exists(),
            "count": len(list(dict.fromkeys(lines))),
        }
        if not lines:
            missing.append(stage)
    next_stage = next((s for s in _NEXT_STAGE if s in missing), "")
    text, warnings, source = _scope_text_for(row)
    with _db() as conn:
        runs = [
            dict(r)
            for r in conn.execute(
                "SELECT id, stage, status, finished_at FROM runs "
                "WHERE target_id = ? ORDER BY id DESC LIMIT 10",
                (row["id"],),
            )
        ]
    return _ok(
        domain=row["domain"],
        artifacts=artifacts,
        missing_stages=missing,
        next_stage=next_stage,
        scope={
            "source": source,
            "has_text": bool(text),
            "chars": len(text),
            "warnings": warnings,
        },
        recent_runs=runs,
        hint="bounty_surface_build 汇总攻击面；bounty_recon_run(stage=next_stage) 继续",
    )

