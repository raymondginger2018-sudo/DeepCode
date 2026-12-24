"""Cursor 借鉴落地三处接线的回归测试 (2026-10-12).

组1: router_mcp_server.effort_to_model legacy 5 名零行为变化 + tier 档位别名.
组2: permission_checker 写路径 × agentic_policy 人工审查闸门 (只收紧不放松).
组3: SkillTool 执行前 advisory notice (只提示, 永不阻断).
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
# 两个 mcp_servers 目录扁平导入 (目录名含连字符, 无模块名冲突: 仅 __pycache__)
for _sub in ("deepcode_security/mcp_servers", "deepcode-engine-mcp/mcp_servers"):
    _p = str(ROOT / _sub)
    if _p not in sys.path:
        sys.path.append(_p)

from deepcode_security.mcp_servers import router_mcp_server as rms  # noqa: E402
import tier_aliases  # noqa: E402
from permission_checker import (  # noqa: E402
    PermissionChecker,
    PermissionContext,
    PermissionEffect,
    PermissionScope,
)

from core.harness import skills as skills_mod  # noqa: E402
from core.harness.skills import SkillTool, _agentic_skill_notice, discover_skills  # noqa: E402

# ── 组1: effort_to_model × tier_aliases ─────────────────────────────


def test_legacy_effort_zero_change() -> None:
    """旧 effort 5 名 (low/medium/high/xhigh/max) 走原表, 行为逐字不变."""
    for effort, model in rms.EFFORT_MODEL_MAP.items():
        rec = rms.effort_to_model(effort)
        assert rec["effort"] == effort
        assert rec["model"] == model
        assert rec["max_tokens"] == rms.EFFORT_MAX_TOKENS[effort]
        assert rec["note"] == rms.EFFORT_LABELS[effort]
        assert rec["model_id"] == rms.MODEL_ID_MAP.get(model, model)
    # 铁律: max=32768 不得被 tier reasoning=16384 覆盖
    assert rms.effort_to_model("max")["max_tokens"] == 32768


def test_tier_alias_resolution_consistent_with_legacy_map() -> None:
    """tier 别名归一后与 legacy 表同模型 (fast/standard→flash, deep→pro, reasoning→r1)."""
    for effort, model in rms.EFFORT_MODEL_MAP.items():
        assert tier_aliases.resolve(effort).model == model
    # 新档位: 非 legacy 名走 resolve()
    rec = rms.effort_to_model("fast")
    assert rec["model"] == "deepseek-v4-flash"
    assert rec["max_tokens"] == 2048
    assert rec["effort"] == "fast"  # 归一后的 canonical 档位


def test_unknown_effort_falls_back_like_high() -> None:
    """垃圾值 → deep 档 → 与旧 high 回退同模型同 token (仅文案允许不同)."""
    rec = rms.effort_to_model("banana")
    assert rec["model"] == rms.EFFORT_MODEL_MAP["high"]
    assert rec["max_tokens"] == rms.EFFORT_MAX_TOKENS["high"]


# ── 组2: permission_checker × agentic_policy 闸门 ──────────────────


def _checker(tmp_path: Path) -> PermissionChecker:
    import os

    os.chdir(ROOT)  # policy.yml 构造为相对 cwd
    checker = PermissionChecker()
    checker.set_mode("accept")
    return checker


def test_write_to_protected_policy_path_gated(tmp_path: Path) -> None:
    checker = _checker(tmp_path)
    ctx = PermissionContext.for_path(str(ROOT / ".deepcode" / "policy.yml"))
    res = checker.check(ctx)
    assert res.effect == PermissionEffect.ASK
    assert res.allowed is True  # ASK = allowed + requires_confirm
    assert res.requires_confirm is True
    assert "agentic_policy" in res.reason


def test_write_to_self_review_path_stays_allow(tmp_path: Path) -> None:
    """self_review 显式规则 → 不门闸 (policy 只收紧: human_review_required 才 ASK)."""
    checker = _checker(tmp_path)
    ctx = PermissionContext.for_path(str(ROOT / "core" / "mcp_servers" / "foo.py"))
    res = checker.check(ctx)
    assert res.effect == PermissionEffect.ALLOW
    assert res.requires_confirm is False


def test_fallback_catchall_rule_stays_neutral(tmp_path: Path) -> None:
    """`**` 兜底规则 is_fallback=True → 闸门中立, 普通写路径不被打成 ASK."""
    checker = _checker(tmp_path)
    ctx = PermissionContext.for_path(str(ROOT / "some_random_file.txt"))
    res = checker.check(ctx)
    assert res.effect == PermissionEffect.ALLOW


def test_sensitive_write_denied_not_relaxed(tmp_path: Path) -> None:
    """policy 只收紧不放松: SENSITIVE WRITE 的 DENY 不被闸门改动."""
    checker = _checker(tmp_path)
    ctx = PermissionContext.for_path(str(ROOT / "some.key"))
    res = checker.check(ctx)
    assert res.effect == PermissionEffect.DENY
    assert res.allowed is False


def test_read_scope_not_gated(tmp_path: Path) -> None:
    """闸门只作用于写路径."""
    checker = _checker(tmp_path)
    ctx = PermissionContext.for_path(
        str(ROOT / ".deepcode" / "policy.yml"), scope=PermissionScope.READ
    )
    res = checker.check(ctx)
    assert res.effect != PermissionEffect.ASK or "agentic_policy" not in res.reason


def test_approved_cache_bypasses_gate(tmp_path: Path) -> None:
    """审批缓存 = 人工已审 → early return 绕过闸门."""
    checker = _checker(tmp_path)
    ctx = PermissionContext.for_path(str(ROOT / ".deepcode" / "policy.yml"))
    checker.approve(ctx, duration_s=60)
    res = checker.check(ctx)
    assert res.cached is True
    assert res.effect == PermissionEffect.ALLOW
    assert "agentic_policy" not in res.reason


# ── 组3: SkillTool advisory notice ─────────────────────────────────


def test_notice_on_protected_skill_path() -> None:
    notice = _agentic_skill_notice(
        ROOT / "core" / "agent_runtime" / "runner" / "foo" / "SKILL.md"
    )
    assert notice  # 显式规则路径 → 非空
    assert "agentic-policy" in notice


def test_notice_neutral_on_catchall_and_outside_workspace() -> None:
    # 工作区内落 `**` 兜底 → 中立
    assert (
        _agentic_skill_notice(ROOT / ".deepcode" / "skills" / "deploy" / "SKILL.md")
        == ""
    )
    # workspace 外绝对路径 → 中立
    assert _agentic_skill_notice(Path("C:/definitely/outside/workspace/SKILL.md")) == ""


def test_notice_never_blocks_on_error(monkeypatch) -> None:
    """引擎异常 → 空串 (advisory 永不阻断)."""
    import agentic_policy as ap

    def boom(*_a, **_k):
        raise RuntimeError("policy engine down")

    monkeypatch.setattr(ap, "check_path_policy", boom)
    # 受保护路径本应有提示; 引擎炸了必须降级为空串而不是向上抛
    target = ROOT / "core" / "agent_runtime" / "runner" / "foo" / "SKILL.md"
    assert _agentic_skill_notice(target) == ""


def test_skill_tool_prepends_notice(monkeypatch, tmp_path) -> None:
    """挂钩验证: notice 前置于渲染正文, 不破坏原有内容."""
    ws = tmp_path / "ws"
    skill_dir = ws / ".deepcode" / "skills" / "deploy"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(
        "---\nname: deploy\ndescription: does a thing\n---\n\nStep 1. Do it.\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(ROOT)
    monkeypatch.setattr(skills_mod, "_agentic_skill_notice", lambda _f: "> NOTICE\n\n")
    tool = SkillTool(discover_skills(ws, include_user=False))
    out = asyncio.run(tool.execute(name="deploy"))
    assert out.startswith("> NOTICE")
    assert "Skill: deploy" in out
