"""XML tool-turn validation shared by the runner and prompt tooling."""

from __future__ import annotations

import re

GDB_TAGS = ("reason", "gdb")
BASH_TAGS = ("reason", "bash")


def validate_tool_turn(text: str, *, tool: str = "bash") -> dict[str, object]:
    """One command per message inside ``<reason>`` + ``<bash>``/``<gdb>``; no fences."""

    errors: list[str] = []
    tags = GDB_TAGS if tool == "gdb" else BASH_TAGS
    content = text or ""
    if "```" in content:
        errors.append("markdown code fence not allowed")
    cmd_tag = tags[1]
    cmds = re.findall(rf"<{cmd_tag}>(.*?)</{cmd_tag}>", content, re.DOTALL)
    if len(cmds) != 1:
        errors.append(f"expected exactly one <{cmd_tag}> block, got {len(cmds)}")
    if "<reason>" not in content:
        errors.append("missing <reason> block")
    if tool == "bash" and cmds:
        command = cmds[0]
        if re.search(r"(^|\s)(rm|mv|cp|touch|mkdir|chmod|dd)\s", command):
            errors.append("mutating shell command not allowed")
    return {
        "ok": not errors,
        "errors": errors,
        "command": cmds[0].strip() if cmds else "",
    }


def is_xml_tool_turn(text: str) -> bool:
    """True when a reply is a valid XML tool-turn (``<reason>`` + ``<bash>``/``<gdb>``)."""

    content = text or ""
    if "<bash>" not in content and "<gdb>" not in content:
        return False
    tool = "gdb" if "<gdb>" in content else "bash"
    return bool(validate_tool_turn(content, tool=tool)["ok"])
