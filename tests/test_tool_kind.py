"""ToolKind taxonomy: resolution, native registry coverage, permission sets."""

from __future__ import annotations

from core.harness.tool_kind import (
    FILE_EDIT_TOOL_NAMES,
    READ_ONLY_KINDS,
    READ_ONLY_TOOL_NAMES,
    ToolKind,
    is_read_only,
    presentation_name,
    resolve_tool_kind,
)
from core.harness.tools import default_coding_tools


def test_resolve_known_names_and_mcp_suffixes():
    assert resolve_tool_kind("read") is ToolKind.READ
    assert resolve_tool_kind("read_file") is ToolKind.READ
    assert resolve_tool_kind("bash") is ToolKind.EXECUTE
    assert resolve_tool_kind("edit") is ToolKind.EDIT
    assert resolve_tool_kind("hashline_edit") is ToolKind.EDIT
    assert resolve_tool_kind("mcp__fs__read_file") is ToolKind.READ
    assert resolve_tool_kind("mcp__srv__frobnicate") is ToolKind.OTHER


def test_unknown_name_is_other_and_not_read_only():
    assert resolve_tool_kind("brand_new_tool") is ToolKind.OTHER
    assert is_read_only(ToolKind.OTHER) is False
    assert "hashline_edit" in FILE_EDIT_TOOL_NAMES
    assert "read" in READ_ONLY_TOOL_NAMES


def test_every_default_coding_tool_has_a_semantic_kind():
    registry = default_coding_tools(".")
    unmapped = sorted(
        name
        for name in registry.visible_tool_names
        if registry.tool_kind(name) is ToolKind.OTHER
    )
    assert unmapped == []


def test_default_read_only_declarations_agree_with_kinds():
    registry = default_coding_tools(".")
    declared = registry.read_only_tool_names
    for name, tool in registry._tools.items():
        kind = tool.kind
        if kind in READ_ONLY_KINDS:
            assert tool.read_only is True, f"{name} ({kind}) should be read-only"
    # And tools that implement the property are represented in the registry set.
    assert "read" in declared and "grep" in declared


def test_presentation_names_are_stable():
    assert presentation_name(ToolKind.READ) == "Read"
    assert presentation_name(ToolKind.EXECUTE) == "Run Command"
    assert presentation_name(ToolKind.AGENT) == "Subagent"


def test_permission_engine_uses_kind_sets():
    from core.harness import permissions

    assert "hashline_edit" in permissions._FILE_EDIT_TOOL_NAMES
    assert permissions._is_file_edit_tool("hashline_edit") is True
    assert permissions._is_file_edit_tool("mcp_fs_hashline_edit") is True
    engine = permissions.PermissionEngine(cwd=".")
    assert engine.is_read_only("web_search") is True
    assert engine.is_read_only("hashline_edit") is False
