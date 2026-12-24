"""Prompt contract: writing-style rules, conditional tool sections, size budget.

Borrowed from xai-org/grok-build's prompt templates and their contract tests:

* **Writing rules.** Plain, literal prose: state the intended action or finding
  directly instead of contrasting it with an alternative ("X, not Y"); never
  coin acronyms or shorthand; avoid canned model phrasing; never fabricate a
  person's name from a handle or email.
* **Conditional tool sections.** The "Core tools include ..." sentence is
  rendered from the tools actually registered for the session, so a disabled
  tool is never advertised. Grok Build does this with
  ``${%- if tools.by_kind.read %}`` template guards.
* **Size budget.** Grok Build holds its base template to a soft 16 KiB ceiling
  with a test (``PROMPT_SIZE_SOFT_CEILING_BYTES``); this module exports the
  same ceiling and a checker for tests.

Pure string functions, no I/O.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from typing import Any

PROMPT_SIZE_SOFT_CEILING_BYTES = 16_384

WRITING_STYLE_RULES: tuple[str, ...] = (
    (
        "State the intended action, finding, or relationship directly. Do not "
        "frame a point by contrasting it with an alternative ('X, not Y', "
        "'X rather than Y', 'X instead of Y')."
    ),
    (
        "Never coin acronyms, shorthand, or technical-sounding labels of your "
        "own. Use terminology already established in the conversation or "
        "context; otherwise describe the concept in plain language."
    ),
    (
        "State facts literally. Do not invent metaphors, idioms, or catchy "
        "labels to describe technical work."
    ),
    (
        "Avoid canned model-like phrases such as 'Bottom Line:', 'delve', "
        "'foster', 'leverage', \"it's worth noting\", 'importantly', or "
        "\"This isn't about X. It's about Y.\""
    ),
    (
        "Never fabricate a person's name or infer it from a username, handle, "
        "email address, or initials. Use the exact handle or a neutral "
        "description unless the conversation or tool results establish the "
        "name."
    ),
)

# Phrases the contract forbids in model-facing prompt prose. Kept lowercase
# for case-insensitive matching.
FORBIDDEN_PROMPT_PHRASES: tuple[str, ...] = (
    "bottom line:",
    "it's worth noting",
    "this isn't about",
)

# Canonical order of the always-on coding tools named in the base prompt.
CORE_TOOL_ORDER: tuple[str, ...] = (
    "read",
    "write",
    "edit",
    "apply_patch",
    "notebook_edit",
    "bash",
    "run_steps",
    "bash_output",
    "bash_kill",
    "grep",
    "glob",
    "web_fetch",
    "web_search",
    "update_plan",
)

# The base-prompt sentence listing core tools. Stops at the first period; the
# sentence itself contains no internal period.
_CORE_TOOLS_SENTENCE_RE = re.compile(r"Core tools include [^.\n]*\.")
_OPTIONAL_TAIL = (
    " optional capabilities such as Skills, delegation, or goals appear only "
    "when enabled."
)


def render_core_tools_sentence(tool_names: Iterable[str]) -> str:
    """The core-tools sentence, naming only tools present in ``tool_names``."""
    available = {str(name) for name in tool_names}
    listed = [name for name in CORE_TOOL_ORDER if name in available]
    if not listed:
        return "No core coding tools are enabled for this session."
    if len(listed) == 1:
        joined = listed[0]
    else:
        joined = ", ".join(listed[:-1]) + ", and " + listed[-1]
    return f"Core tools include {joined}." + _OPTIONAL_TAIL


def prompt_text(prompt: Any) -> str:
    """Flatten a prompt (string, block list, or mapping) to plain text."""
    if isinstance(prompt, str):
        return prompt
    if isinstance(prompt, Mapping):
        blocks: Iterable[Any] = (prompt,)
    elif isinstance(prompt, Iterable):
        blocks = prompt
    else:
        return str(prompt or "")
    parts: list[str] = []
    for block in blocks:
        if isinstance(block, str):
            parts.append(block)
        elif isinstance(block, Mapping):
            text = block.get("text")
            if isinstance(text, str):
                parts.append(text)
    return "\n".join(parts)


def apply_tool_conditioning(prompt: Any, tool_names: Iterable[str]) -> Any:
    """Rewrite the core-tools sentence to name only ``tool_names``.

    Accepts a string or the stable/dynamic block list the session builds; the
    shape is preserved so provider cache hints survive.
    """
    sentence = render_core_tools_sentence(tool_names)

    def rewrite(text: str) -> str:
        return _CORE_TOOLS_SENTENCE_RE.sub(lambda _match: sentence, text, count=1)

    if isinstance(prompt, str):
        return rewrite(prompt)
    if isinstance(prompt, list):
        rewritten: list[Any] = []
        for block in prompt:
            if isinstance(block, dict) and isinstance(block.get("text"), str):
                rewritten.append({**block, "text": rewrite(block["text"])})
            elif isinstance(block, str):
                rewritten.append(rewrite(block))
            else:
                rewritten.append(block)
        return rewritten
    return prompt


def prompt_contract_issues(prompt: Any, tool_names: Iterable[str]) -> list[str]:
    """Contract violations for a rendered system prompt (empty list = pass).

    * over the soft size ceiling;
    * the core-tools sentence names a tool that is not registered;
    * a forbidden canned phrase appears.
    """
    text = prompt_text(prompt)
    issues: list[str] = []
    size = len(text.encode("utf-8"))
    if size > PROMPT_SIZE_SOFT_CEILING_BYTES:
        issues.append(
            f"prompt is {size} bytes; soft ceiling is {PROMPT_SIZE_SOFT_CEILING_BYTES}"
        )
    available = {str(name) for name in tool_names}
    match = _CORE_TOOLS_SENTENCE_RE.search(text)
    if match is not None:
        listed = re.findall(r"[a-z_]+", match.group(0))
        known = set(CORE_TOOL_ORDER)
        missing = sorted(
            name for name in listed if name in known and name not in available
        )
        if missing:
            issues.append(
                "core-tools sentence names unavailable tool(s): " + ", ".join(missing)
            )
    lowered = text.lower()
    for phrase in FORBIDDEN_PROMPT_PHRASES:
        if phrase not in lowered:
            continue
        # A rule that names the phrase to forbid it ("Avoid canned phrases
        # such as ...") is the rule doing its job, not a violation.
        offending = [
            line
            for line in lowered.splitlines()
            if phrase in line and "avoid canned" not in line
        ]
        if offending:
            issues.append(f"forbidden canned phrase present: {phrase!r}")
    return issues


__all__ = [
    "CORE_TOOL_ORDER",
    "FORBIDDEN_PROMPT_PHRASES",
    "PROMPT_SIZE_SOFT_CEILING_BYTES",
    "WRITING_STYLE_RULES",
    "apply_tool_conditioning",
    "prompt_contract_issues",
    "prompt_text",
    "render_core_tools_sentence",
]
