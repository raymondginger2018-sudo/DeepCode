import sys as _sys
from pathlib import Path as _Path

if __package__ in {None, ""}:
    _root = str(_Path(__file__).resolve().parents[2])
    if _root not in _sys.path:
        _sys.path.insert(0, _root)
    __package__ = "deepcode_security.mcp_servers"
if __name__ == "__main__":
    _sys.modules.setdefault(
        "deepcode_security.mcp_servers.bounty_mcp", _sys.modules[__name__]
    )

from .bounty_mcp_common import (
    BIN,
    HYPOTHESIS_CATEGORIES,
    STAGE_TIMEOUT_CAP,
    TRIAL_MAX,
    _ARTIFACTS,
    _GYM,
    _NEXT_STAGE,
    _RUNNING,
    _RUN_LOCK,
    _SCRIPTS,
    _STAGES,
    _STAGE_INPUTS,
    _TRANSITIONS,
    _TRIAGE_OUTCOMES,
    _WATCH_KINDS,
    _db,
    _err,
    _load_policy,
    _lookup_target,
    _normalize_policy,
    _now,
    _ok,
    _program_watch_status,
    _program_watch_warning,
    _require_authorized,
    _split_paths,
    _watch_domains,
    _watch_snapshot_meta,
    cnt_summary,
    DB_PATH,
    ROOT,
    _DOMAIN_TOKEN_RE,
    _FILE_TLD_NOISE,
    _POLICY_KEYS,
    _ROOT,
    _SCHEMA,
    _WATCH_STALE_DAYS,
    _migrate,
    _parse_utc,
    _target_row,
    _POLICY_DEFAULTS,
)

"""bounty_mcp — 赏金驾驶舱骨架（target_ledger + recon_pipeline）.

定位（2026-10-08 起）:
    bug-bounty-omnibus 管"怎么想"（方法论），本 server 管"怎么干"（执行与状态），
    cerebellum 管"记住什么"（经验回灌，后续接入）。当前是骨架阶段，先落地两个工具面:

    1. target_ledger —— 目标台账（SQLite 持久化）
       程序(program) → 目标(target, 带 in_scope/authorized 授权标记, kind=domain|repo)
       → 侦察记录(runs) → 发现(findings, 带证据与状态机)。
       target.kind 支持两类目标(2026-10-30 加)：
         - domain：网络目标(裸域名)，recon/takeover 均适用；
         - repo：OSS 代码库/二进制审计目标(git URL 或 host/org/repo，含可选 ref/本地二进制路径)。
           grok-build/ruby 类"审计一个代码库"的目标终于能进台账，不再绕开 ledger 临时建目录。
       会话断了状态不丢：多天多目标的长战役靠它续命。

    2. recon_pipeline —— 侦察流水线（阶段化、授权门控、异步执行）
       subfinder → dnsx → httpx → gau → naabu / katana / js / content / nuclei
       (2026-12-06 扩展 5 个阶段；下游输入自动按 scope_text 过滤，OUT/UNKNOWN 丢弃并记账)
       recon_run 启动一个 stage 立即返回 run_id（subfinder 实测 4min，远超 MCP 60s
       调用超时，绝不同步等待）；recon_status 轮询收尾并汇总产物。
       产物按目标落盘到 BOUNTY_ROOT/artifacts/<domain>/，天然断点续跑。

    3. takeover_recon —— 被动子域接管侦察(2026-10-30 加，移植自 bounty/xai 三脚本)
       CT 双源枚举(crt.sh+certspotter, 零登录) → DNS CNAME 链分类(ALIVE/DANGLING_*)
       → DANGLING 候选 HTTP 签名验证(SIGS)。纯被动、GET/HEAD、不登录不 claim。
       takeover_scan 启动后台线程立即返回 scan_id；takeover_status 轮询。仅 domain 目标。
       proof-of-takeover/claim 是独立的用户批准动作，本工具绝不执行。

合规门控（呼应 bug-bounty-omnibus §0 红线，机器强制而不是靠自觉）:
    * recon 只对台账中 `in_scope=1 AND authorized=1` 且过 bounty_scope_audit 的目标放行；没登记 = 拒绝。
    * 登记 authorized 需显式传 ``authorization_ack=True``，防止顺手默认开。
    * 非破坏性约束：默认低速率、无爆破阶段；nuclei 只跑 high/critical 模板集。

安全边界（工程纪律 §6，动态边界在边缘处理）:
    * domain 只允许裸域名/IP（去 scheme、拒路径），落盘用 slug 化文件名；
    * 子进程全程 list-args + shell=False，超时 kill；
    * 360 杀软可能中途删 exe（见 tool-index.md 2026-10-08 教训），跑完复查并在
      结果里显式提示，不静默。
"""

import hashlib
import importlib.util
import json
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import threading
import time
from datetime import UTC, datetime
from pathlib import Path

if __package__ in (None, "") and str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

try:
    # Script / flat-import mode (the MCP launcher and tests put this
    # directory on sys.path): share the sibling module instances.
    from bounty_gates import report_gate_core, scope_audit_core, target_score_core
    from bounty_plus import (
        RETRO_OUTCOMES,
        VERIFY_LENSES,
        build_surface,
        corpus_search,
        dedupe_search,
        ensure_corpus_schema,
        filter_artifact,
        filter_lines,
        finding_gate,
        known_issues_search,
        latest_dedupe,
        normalize_signature,
        latest_verifications,
        load_program_scope_text,
        refresh_finding_status,
        render_retro_md,
        render_surface_md,
        score_findings,
    )
    from bounty_takeover import _TAKEOVER_RUNNING, takeover_worker
except ImportError:  # package import: import the same modules as siblings
    from deepcode_security.mcp_servers.bounty_gates import (
        report_gate_core,
        scope_audit_core,
        target_score_core,
    )
    from deepcode_security.mcp_servers.bounty_plus import (
        RETRO_OUTCOMES,
        VERIFY_LENSES,
        build_surface,
        corpus_search,
        dedupe_search,
        ensure_corpus_schema,
        filter_artifact,
        filter_lines,
        finding_gate,
        known_issues_search,
        latest_dedupe,
        normalize_signature,
        latest_verifications,
        load_program_scope_text,
        refresh_finding_status,
        render_retro_md,
        render_surface_md,
        score_findings,
    )
    from deepcode_security.mcp_servers.bounty_takeover import (
        _TAKEOVER_RUNNING,
        takeover_worker,
    )

from deepcode_security.mcp_servers.bounty_helpers import (
    _clean_domain,
    _clean_repo,
    _slug,
)
from deepcode_security.mcp_servers.bounty_recon_args import (
    _apply_policy_to_argv,
    _clamp_flag,
    _katana_field_scope,
    _set_flag,
)
from mcp.server.fastmcp import FastMCP

from deepcode_security import bounty_enhance as _enh
from deepcode_security.bounty_r2_wiring import (
    RETRY_VERDICT,
    artifact_coverage,
    artifact_safety_report,
    artifact_snapshot,
    augment_report_gate,
    classify_verify_evidence,
    effective_verdict,
    internal_duplicate_check,
    load_surface_hashes,
    note_with_class,
    parse_witness_payload,
    quiescence_state,
    save_surface_hashes,
    witness_record,
    witness_verify,  # noqa: F401 - injected into bounty_aux_tools via globals()
)
from core.fanout_guard import (
    FanoutPlan,  # noqa: F401 - injected into bounty_aux_tools via globals()
    evaluate_self_test,  # noqa: F401 - injected into bounty_aux_tools via globals()
    forbidden_calls,  # noqa: F401 - injected into bounty_aux_tools via globals()
    kill_tree,
    pending_packets,  # noqa: F401 - injected into bounty_aux_tools via globals()
)

# Windows 控制台默认 GBK，统一 UTF-8 输出，防中文/特殊字符崩溃
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

mcp = FastMCP("bounty-mcp")

STAGE_TIMEOUT = int(__import__("os").environ.get("BOUNTY_STAGE_TIMEOUT", "600"))
# 调用方可传更大 timeout_s（如 nuclei 大清单）；CAP 是防呆硬顶，独立于默认值
# (2026-10-09 fix: 旧实现把 CAP 与默认值绑死在同一常量，调用方 timeout_s 被钳到 600)
# 单 stage 硬超时(秒)，与 MCP 调用超时解耦：recon_run 启动即返回，status 轮询

# 进程注册表：run_id -> 启动元信息（server 重启后 _RUNNING 丢失 → status 判 orphaned）

# 各 stage 的工具候选路径（PATH 优先，BIN 兜底；子目录工具单独指明）
_TOOL_FILES = {
    "subfinder": [BIN / "subfinder.exe"],
    "dnsx": [BIN / "dnsx.exe"],
    "httpx": [BIN / "httpx.exe"],
    "gau": [BIN / "gau.exe"],
    "naabu": [BIN / "naabu.exe"],
    "katana": [BIN / "katana.exe"],
    "js": [BIN / "katana.exe"],
    "content": [BIN / "ffuf.exe"],
    "nuclei": [BIN / "nuclei.exe"],
}
# artifact 依赖: 下游阶段吃什么 (scope 过滤的输入契约)


def _find_tool(stage: str) -> Path:
    # js/content 是逻辑阶段, 复用一个二进制: 别让 which("js") 命中系统 JScript
    lookup = {"js": "katana", "content": "ffuf"}.get(stage, stage)
    exe = shutil.which(lookup)
    if exe and Path(exe).exists():  # which() 可能返回被 360 删掉的 stale PATH 条目
        return Path(exe)
    for cand in _TOOL_FILES.get(stage, []):
        if cand.exists():
            return cand
    raise FileNotFoundError(
        f"tool '{stage}' not found (PATH or {BIN}); "
        "see .deepcode/skills/tool-index.md (2026-10-08 fix) and the 360 AV warning"
    )


# ─────────────────────────── policy profile (machine-readable) ───────────────────────────


# ─────────────────────────── target_ledger 工具面 ───────────────────────────


# 状态机镜像 — keep in sync with bounty/findings_pipeline.py (TRANSITIONS/TRIAGE_OUTCOMES)


# ─────────────────────────── 2026-11-04: 提交记录一次性落账 (P1-2) ───────────────────────────


# ─────────────────────────── recon_pipeline 工具面 ───────────────────────────


# ─────────────── 2026-12-06: 攻击面 / 假设 / 查重 / 对抗验证 / 复盘 ───────────────

_JOURNAL = Path(
    __import__("os").environ.get(
        "BOUNTY_JOURNAL",
        str(_ROOT / ".deepcode" / "skills" / "field-journal" / "precedent-pentest.md"),
    )
)


# ─────────────────────────── bounty-gym 本地靶场 ───────────────────────────


# ─────────────────────────── takeover_recon（被动子域接管） ───────────────────────────

# 引擎层 (CT 枚举/DNS 分类/HTTP 探测/worker) 2026-11-04 拆分到同目录 bounty_takeover.py
# (文件大小纪律); _TAKEOVER_RUNNING 注册表在该模块, 工具面只保留包装与轮询。


# ────────────────────────── 2026-11-01: 范围审计 / 提交门禁 / 选题记分卡 ──────────────────────────
# RIPE NCC excluding 教训 (排除条款藏 expand 详情层) + 元教训 "缺的不是工具是接线" —
# 三个已存在独立脚本的 MCP 关键路径接线。脚本: bounty/{scope_audit,report_check,target_score}.py
# 2026-11-04 P3-1: 引擎体拆到 bounty_gates.py (scope_audit_core/report_gate_core/target_score_core),
#   本文件只留 @mcp.tool() 薄包装; _run_script 留在本文件 = mock 接缝 (冒烟 patch bm._run_script)。


# ───────────── 2026-11-04: H1 Signal trial 配额台账 (P1-1) ─────────────


# ───────────── 2026-11-04: G5b Known issues 面板快照 (P3-2) ─────────────


# ─────────────────── 2026-12-17: 证据层/独立验证/生命周期/审计排序接线 ───────────────────


# Auxiliary tools (validation / threat model / ranking / witness / fan-out)
# Tool-surface control (P2-12): BOUNTY_DISABLE_TOOL_GROUPS=aux,r3,r4,r5,r6,r7 skips
# registering low-frequency groups on demand (default: all groups enabled). All MCP
# tools are deferred by DEEPCODE regardless (core/mcp/tools.py McpToolAdapter.deferred).
_TOOL_GROUPS = ("aux", "r4", "r3", "r5", "r6", "r7")
_DISABLED_TOOL_GROUPS = {
    item.strip().lower()
    for item in __import__("os")
    .environ.get("BOUNTY_DISABLE_TOOL_GROUPS", "")
    .split(",")
    if item.strip()
}
ENABLED_TOOL_GROUPS = tuple(g for g in _TOOL_GROUPS if g not in _DISABLED_TOOL_GROUPS)


from deepcode_security.mcp_servers.bounty_report_tools import (
    _FUNCTIONS as _BOUNTY_REPORT_TOOLS_FUNCTIONS,
    register as _register_bounty_report_tools,
)
import deepcode_security.mcp_servers.bounty_report_tools as _bounty_report_tools_module

_register_bounty_report_tools(mcp, globals())
for _name in _BOUNTY_REPORT_TOOLS_FUNCTIONS:
    globals()[_name] = getattr(_bounty_report_tools_module, _name)


from deepcode_security.mcp_servers.bounty_audit_tools import (
    _FUNCTIONS as _BOUNTY_AUDIT_TOOLS_FUNCTIONS,
    register as _register_bounty_audit_tools,
)
import deepcode_security.mcp_servers.bounty_audit_tools as _bounty_audit_tools_module

_register_bounty_audit_tools(mcp, globals())
for _name in _BOUNTY_AUDIT_TOOLS_FUNCTIONS:
    globals()[_name] = getattr(_bounty_audit_tools_module, _name)


from deepcode_security.mcp_servers.bounty_gate_tools import (
    _FUNCTIONS as _BOUNTY_GATE_TOOLS_FUNCTIONS,
    register as _register_bounty_gate_tools,
)
import deepcode_security.mcp_servers.bounty_gate_tools as _bounty_gate_tools_module

_register_bounty_gate_tools(mcp, globals())
for _name in _BOUNTY_GATE_TOOLS_FUNCTIONS:
    globals()[_name] = getattr(_bounty_gate_tools_module, _name)

from deepcode_security.mcp_servers.bounty_recon_tools import (
    _FUNCTIONS as _BOUNTY_RECON_TOOLS_FUNCTIONS,
    register as _register_bounty_recon_tools,
)
import deepcode_security.mcp_servers.bounty_recon_tools as _bounty_recon_tools_module

_register_bounty_recon_tools(mcp, globals())
for _name in _BOUNTY_RECON_TOOLS_FUNCTIONS:
    globals()[_name] = getattr(_bounty_recon_tools_module, _name)


from deepcode_security.mcp_servers.bounty_ledger_tools import (
    _FUNCTIONS as _BOUNTY_LEDGER_TOOLS_FUNCTIONS,
    register as _register_bounty_ledger_tools,
)
import deepcode_security.mcp_servers.bounty_ledger_tools as _bounty_ledger_tools_module

_register_bounty_ledger_tools(mcp, globals())
for _name in _BOUNTY_LEDGER_TOOLS_FUNCTIONS:
    globals()[_name] = getattr(_bounty_ledger_tools_module, _name)


from deepcode_security.mcp_servers.bounty_surface_tools import (
    _FUNCTIONS as _BOUNTY_SURFACE_TOOLS_FUNCTIONS,
    register as _register_bounty_surface_tools,
)
import deepcode_security.mcp_servers.bounty_surface_tools as _bounty_surface_tools_module

_register_bounty_surface_tools(mcp, globals())
for _name in _BOUNTY_SURFACE_TOOLS_FUNCTIONS:
    globals()[_name] = getattr(_bounty_surface_tools_module, _name)


if "aux" in ENABLED_TOOL_GROUPS:
    from deepcode_security.mcp_servers.bounty_aux_tools import (
        register as _register_aux_tools,
    )

    _register_aux_tools(mcp, globals())
    from deepcode_security.mcp_servers.bounty_aux_tools import (
        _FUNCTIONS as _AUX_FUNCTIONS,
    )
    import deepcode_security.mcp_servers.bounty_aux_tools as _bounty_aux_mod

    for _name in _AUX_FUNCTIONS:
        globals()[_name] = getattr(_bounty_aux_mod, _name)

# R3 capabilities (harness surface / challenge corpus / dspy signatures /
# invariant mining / code model / libCRS checks) live in their own module so
# this file does not grow further.
if "r3" in ENABLED_TOOL_GROUPS:
    from deepcode_security.mcp_servers.bounty_r3_tools import (
        register as _register_r3_tools,
    )

    _register_r3_tools(mcp)

if "r4" in ENABLED_TOOL_GROUPS:
    from deepcode_security.mcp_servers.bounty_r4_tools import (
        register as _register_r4_tools,
    )

    _register_r4_tools(mcp)

if "r5" in ENABLED_TOOL_GROUPS:
    from deepcode_security.mcp_servers.bounty_r5_tools import (
        register as _register_r5_tools,
    )

    _register_r5_tools(mcp)

if "r6" in ENABLED_TOOL_GROUPS:
    from deepcode_security.mcp_servers.bounty_r6_tools import (
        register as _register_r6_tools,
    )

    _register_r6_tools(mcp)

if "r7" in ENABLED_TOOL_GROUPS:
    from deepcode_security.mcp_servers.bounty_r7_tools import (
        register as _register_r7_tools,
    )

    _register_r7_tools(mcp)


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()
