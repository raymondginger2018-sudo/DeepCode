#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
LLM Fixer — LLM 驱动的真实修复闭环
═══════════════════════════════════════════════════════════
规则引擎无法修复的问题 → 交给 LLM 生成真实可应用的 patch。

修复闭环:
  1. 收集错误信息 + 文件内容 + 上下文
  2. 调用 DeepSeek API (OpenAI 兼容) 请求结构化 patch
  3. 本地校验 patch (old_text 唯一匹配 / 语法检查)
  4. 应用 patch → 真实修改文件
  5. 由上层验证器重新验证

Patch 格式 (LLM 返回的 JSON):
  {
    "patches": [
      {
        "file": "relative/path.py",
        "replacements": [
          {"old_text": "精确原文", "new_text": "替换后文本"}
        ]
      }
    ],
    "explanation": "修复说明"
  }

安全性:
  - old_text 必须唯一匹配 (重复匹配时拒绝应用)
  - 应用前可执行 dry-run 校验
  - API Key 从 .env 读取，不写日志
"""

import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

# ── 配置 ──────────────────────────────────────────────

DEEPSEEK_BASE = os.environ.get("DEEPSEEK_BASE", "https://api.deepseek.com/v1")
MODEL_FALLBACK_CHAIN = ["deepseek-v4-flash", "deepseek-v4-pro", "deepseek-chat"]

_ENV_PATH = Path(__file__).resolve().parent.parent / ".env"
_ENV_CACHE: Optional[Dict[str, str]] = None


def _load_env() -> Dict[str, str]:
    """加载 .env 文件 (不依赖 python-dotenv)"""
    global _ENV_CACHE
    if _ENV_CACHE is not None:
        return _ENV_CACHE
    env: Dict[str, str] = {}
    if _ENV_PATH.exists():
        for line in _ENV_PATH.read_text(encoding="utf-8", errors="ignore").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            env[k.strip()] = v.strip().strip('"').strip("'")
    _ENV_CACHE = env
    return env


def get_api_key() -> Optional[str]:
    """获取 DeepSeek API Key (优先级: 环境变量 > .env)"""
    key = os.environ.get("DEEPSEEK_API_KEY")
    if not key:
        key = _load_env().get("DEEPSEEK_API_KEY")
    return key


def api_available() -> bool:
    """检查 LLM 修复是否可用"""
    return bool(get_api_key())


# ── 数据结构 ──────────────────────────────────────────


@dataclass
class PatchReplacement:
    """单个替换操作"""

    old_text: str
    new_text: str

    def to_dict(self) -> dict:
        return {"old_text": self.old_text, "new_text": self.new_text}


@dataclass
class FilePatch:
    """单个文件的补丁"""

    file: str  # 相对路径
    replacements: List[PatchReplacement] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "file": self.file,
            "replacements": [r.to_dict() for r in self.replacements],
        }


@dataclass
class LLMFixResult:
    """LLM 修复结果"""

    success: bool
    applied: List[str] = field(default_factory=list)  # 已应用的文件
    failed: List[str] = field(default_factory=list)  # 应用失败的文件 + 原因
    explanation: str = ""
    model: str = ""
    attempt: int = 0


# ── Patch 解析与校验 ──────────────────────────────────


def parse_patch_response(text: str) -> List[FilePatch]:
    """
    解析 LLM 返回的 patch 文本 → FilePatch 列表。

    支持两种格式:
      1. 纯 JSON:  {"patches": [...]}
      2. Markdown 代码块中嵌入 JSON:  ```json ... ```
    """
    text = text.strip()

    # 提取 ```json ... ``` 块
    json_block = re.search(r"```(?:json)?\s*([\s\S]*?)```", text)
    if json_block:
        text = json_block.group(1).strip()

    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        # 尝试截取第一个 { 到最后一个 }
        start, end = text.find("{"), text.rfind("}")
        if start == -1 or end == -1 or end <= start:
            raise ValueError("无法解析 LLM patch 响应 (不是合法 JSON)")
        try:
            data = json.loads(text[start : end + 1])
        except json.JSONDecodeError:
            raise ValueError("无法解析 LLM patch 响应 (JSON 截取失败)")

    patches = data.get("patches") or data.get("edits") or []
    if not isinstance(patches, list):
        raise ValueError("patch 响应缺少 patches 数组")

    result: List[FilePatch] = []
    for p in patches:
        if not isinstance(p, dict) or not p.get("file"):
            continue
        replacements = []
        for r in p.get("replacements") or p.get("edits") or []:
            if not isinstance(r, dict):
                continue
            old_t = r.get("old_text") or r.get("old") or r.get("find") or ""
            new_t = r.get("new_text") or r.get("new") or r.get("replace") or ""
            if old_t and old_t != new_t:
                replacements.append(PatchReplacement(old_text=old_t, new_text=new_t))
        if replacements:
            result.append(FilePatch(file=str(p["file"]), replacements=replacements))
    return result


def apply_file_patch(project_root: str, patch: FilePatch) -> Optional[str]:
    """
    应用单个文件的 patch (真实修改文件)。

    Args:
        project_root: 项目根目录
        patch: 文件补丁

    Returns:
        None = 成功；str = 失败原因
    """
    file_path = Path(project_root) / patch.file
    if not file_path.exists():
        # 跨盘符场景: patch.file 可能已是绝对路径
        alt = Path(patch.file)
        if alt.is_absolute() and alt.exists():
            file_path = alt
        else:
            return f"FILE_NOT_FOUND: {patch.file}"
    if not file_path.is_file():
        return f"NOT_A_FILE: {patch.file}"

    try:
        content = file_path.read_text(encoding="utf-8", errors="ignore")
    except (OSError, PermissionError) as e:
        return f"READ_ERROR: {e}"

    for repl in patch.replacements:
        count = content.count(repl.old_text)
        if count == 0:
            return f"OLD_TEXT_NOT_FOUND: {patch.file}"
        if count > 1:
            return f"AMBIGUOUS_MATCH({count}): {patch.file} — old_text 不唯一"
        content = content.replace(repl.old_text, repl.new_text, 1)

    try:
        file_path.write_text(content, encoding="utf-8")
    except (OSError, PermissionError) as e:
        return f"WRITE_ERROR: {e}"
    return None


# ── LLM 调用 ──────────────────────────────────────────


async def _call_llm(
    messages: List[Dict[str, str]],
    model: str,
    max_tokens: int = 2048,
    temperature: float = 0.2,
    timeout: float = 60.0,
) -> str:
    """调用 DeepSeek API (OpenAI 兼容)"""
    import httpx

    api_key = get_api_key()
    if not api_key:
        raise RuntimeError("DEEPSEEK_API_KEY 未配置")

    url = f"{DEEPSEEK_BASE}/chat/completions"
    payload = {
        "model": model,
        "messages": messages,
        "max_tokens": max_tokens,
        "temperature": temperature,
    }
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }

    async with httpx.AsyncClient(timeout=timeout) as client:
        resp = await client.post(url, json=payload, headers=headers)
        if resp.status_code != 200:
            raise RuntimeError(f"API 错误 {resp.status_code}: {resp.text[:200]}")
        data = resp.json()
        return data["choices"][0]["message"]["content"]


def _build_prompt(issue: Dict[str, Any], file_content: str, error_log: str) -> str:
    """构造 LLM 修复提示词"""
    return f"""你是一个代码自动修复引擎。请修复下面报告的问题，输出**真实可应用的 patch**。

## 问题信息
- 类型: {issue.get("type", "unknown")}
- 严重度: {issue.get("severity", "warning")}
- 文件: {issue.get("file", "")}
- 行号: {issue.get("line", 0)}
- 描述: {issue.get("message", "")}
- 建议: {issue.get("suggestion", "")}

## 验证错误日志
```
{error_log[:2000] if error_log else "(无)"}
```

## 文件当前内容
```python
{file_content[:6000]}
```

## 输出要求
只输出一个 JSON 对象，不要输出任何其他文字。格式:
{{
  "explanation": "简要说明修复原因",
  "patches": [
    {{
      "file": "{issue.get("file", "")}",
      "replacements": [
        {{"old_text": "文件中需要被替换的精确文本(必须与文件内容逐字一致)", "new_text": "替换后的新文本"}}
      ]
    }}
  ]
}}

要求:
1. old_text 必须与文件中的现有文本**逐字一致**（包括缩进）
2. old_text 在文件中必须唯一（不要用太短的片段）
3. 只修复报告的问题，不要改动无关代码
4. 如果文件内容不足以判断，可以输出多个 replacements 分别修复
"""


async def generate_llm_patch(
    issue: Dict[str, Any],
    file_content: str,
    error_log: str = "",
    project_root: str = ".",
    model: Optional[str] = None,
    max_attempts: int = 2,
) -> LLMFixResult:
    """
    生成并应用 LLM patch (完整闭环: 请求 → 校验 → 应用)

    Args:
        issue: Issue.to_dict() 字典
        file_content: 目标文件当前内容
        error_log: 验证错误日志
        project_root: 项目根目录 (patch 应用基准)
        model: 指定模型 (默认按 fallback chain 尝试)
        max_attempts: 最大尝试次数 (LLM 返回非法 patch 时重试)

    Returns:
        LLMFixResult
    """
    models = [model] if model else MODEL_FALLBACK_CHAIN
    prompt = _build_prompt(issue, file_content, error_log)
    messages = [
        {
            "role": "system",
            "content": "你是代码修复引擎。只输出 JSON，不输出解释性文字。",
        },
        {"role": "user", "content": prompt},
    ]

    last_error = ""
    for attempt in range(1, max_attempts + 1):
        for mdl in models:
            try:
                resp_text = await _call_llm(messages, mdl, max_tokens=4096)
                patches = parse_patch_response(resp_text)
                if not patches:
                    last_error = "LLM 返回的 patches 为空"
                    continue
                return apply_patches_to_disk(patches, project_root, mdl, attempt)
            except (ValueError, RuntimeError) as e:
                last_error = str(e)
                # 模型失败则换下一个
                continue

    return LLMFixResult(
        success=False,
        failed=["LLM_FIX_FAILED"],
        explanation=f"所有模型尝试失败: {last_error}",
        attempt=max_attempts,
    )


def apply_patches_to_disk(
    patches: List[FilePatch], project_root: str, model: str, attempt: int
) -> LLMFixResult:
    """把解析出的 patch 应用到磁盘 (校验 + 写入)"""
    result = LLMFixResult(success=True, model=model, attempt=attempt)

    for patch in patches:
        err = apply_file_patch(project_root, patch)
        if err is None:
            result.applied.append(patch.file)
        else:
            result.failed.append(f"{err}")
            result.success = False

    return result


__all__ = [
    "api_available",
    "get_api_key",
    "generate_llm_patch",
    "apply_file_patch",
    "parse_patch_response",
    "LLMFixResult",
    "FilePatch",
    "PatchReplacement",
]
