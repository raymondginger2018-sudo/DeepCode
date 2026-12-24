"""``hashline_edit`` tool: anchored, all-or-nothing line edits.

Borrowed from xai-org/grok-build's hashline toolset. The model reads a file
with ``read(file_path=..., anchors=true)``, which renders every line as
``LINE:HASH:CHUNK→CONTENT`` (for example ``22:abc:rst→code``). Each anchor is
then passed back as ``anchor="22:abc:rst"`` together with the replacement
``content`` for that line (``""`` deletes it; multi-line content inserts
lines). Anchors are validated against the file as it is on disk right now.
Any stale anchor rejects the whole batch and the error lists fresh anchors
where the line moved, so the model can retry without re-reading the file.

The fence, checkpoint capture, diagnostics and JIT-context seams match
:class:`core.harness.tools.files.EditTool`.
"""

from __future__ import annotations

import asyncio
from typing import Any

from core.agent_runtime.tools.base import Tool, tool_parameters
from core.harness.tools.diagnostics import format_diagnostics, run_diagnostics
from core.harness.tools.files import _resolve, _within
from core.harness.tools.hashline import AnchorEdit, apply_edits

_TOOL_TIMEOUT_S = 120.0


@tool_parameters(
    {
        "type": "object",
        "properties": {
            "file_path": {
                "type": "string",
                "description": "Path to the file to edit.",
            },
            "edits": {
                "type": "array",
                "description": (
                    "Anchored edits, applied atomically. Use the anchor shown "
                    "by read(anchors=true), e.g. '22:abc:rst'."
                ),
                "items": {
                    "type": "object",
                    "properties": {
                        "anchor": {
                            "type": "string",
                            "description": (
                                "Anchor copied verbatim from an anchored read: "
                                "LINE:HASH:CHUNK (never include the → or text)."
                            ),
                        },
                        "content": {
                            "type": "string",
                            "description": (
                                "Replacement for that line. May contain newlines "
                                "to insert lines; an empty string deletes the line."
                            ),
                        },
                    },
                    "required": ["anchor", "content"],
                },
            },
        },
        "required": ["file_path", "edits"],
    }
)
class HashlineEditTool(Tool):
    """Edit lines by anchor; a stale anchor rejects the entire batch."""

    def __init__(
        self,
        workspace: str,
        diagnostics=run_diagnostics,
        *,
        allow_outside_workspace: bool = False,
        additional_directories: tuple[str, ...] = (),
        checkpoint_capture=None,
        jit_context=None,
    ):
        self._workspace = str(workspace)
        self._diagnostics = diagnostics
        self._allow_outside_workspace = allow_outside_workspace
        self._extra_roots = tuple(additional_directories)
        self._checkpoint_capture = checkpoint_capture
        self._jit_context = jit_context

    @property
    def name(self) -> str:
        return "hashline_edit"

    @property
    def description(self) -> str:
        scope = (
            " Absolute paths outside the workspace are allowed by Full Access."
            if self._allow_outside_workspace
            else ""
        )
        return (
            "Edit a file by anchor, for exact line changes. First call "
            "read(file_path=..., anchors=true): each line comes back as "
            "ANCHOR→content (e.g. '22:abc:rst→code'). Pass the edits array with "
            "anchor='22:abc:rst' and the replacement content for that line "
            "(include newlines to insert lines; content='' deletes the line). "
            "Edits in one call are atomic: if any anchor is stale, ALL edits "
            "are rejected and the error returns fresh anchors so you can retry "
            "the full batch immediately. Never fabricate or edit anchors. For "
            "broad rewrites without anchors, use edit or write instead."
            f"{scope}"
        )

    @property
    def timeout_s(self) -> float:
        return _TOOL_TIMEOUT_S

    async def execute(self, **kwargs: Any) -> Any:
        file_path = kwargs.get("file_path", "")
        raw_edits = kwargs.get("edits") or []
        if not isinstance(raw_edits, list) or not raw_edits:
            return "Error: 'edits' must be a non-empty array of {anchor, content}."
        edits: list[AnchorEdit] = []
        for index, item in enumerate(raw_edits):
            if not isinstance(item, dict):
                return (
                    f"Error: edits[{index}] must be an object with anchor and content."
                )
            if "anchor" not in item or "content" not in item:
                return f"Error: edits[{index}] needs both 'anchor' and 'content'."
            edits.append(AnchorEdit(str(item["anchor"]), str(item["content"])))

        target = _resolve(self._workspace, file_path)
        if not self._allow_outside_workspace and not _within(
            self._workspace, target, self._extra_roots
        ):
            return (
                f"Error: refusing to edit outside the workspace: {file_path}. "
                "Edits are fenced to the workspace and any additional "
                "directories (permissions.additionalDirectories / --add-dir)."
            )
        error, applied = await asyncio.to_thread(self._apply, target, file_path, edits)
        if error is not None:
            return error
        result = f"Edited {file_path} ({applied} line(s) by anchor)."
        report = format_diagnostics(
            await self._diagnostics(str(target)), source_path=str(target)
        )
        text = f"{result}\n\n{report}" if report else result
        if self._jit_context is not None:
            text += self._jit_context.discover(target)
        return text

    def _apply(
        self, target, file_path: str, edits: list[AnchorEdit]
    ) -> tuple[str | None, int]:
        if not target.exists():
            return (
                f"Error: file not found: {file_path}. Use write to create a new file.",
                0,
            )
        try:
            content = target.read_text(encoding="utf-8")
        except OSError as exc:
            return f"Error: could not read {file_path}: {exc}", 0
        outcome = apply_edits(content, edits)
        if not outcome.ok:
            return f"Error: {outcome.error}", 0
        if self._checkpoint_capture is not None:
            self._checkpoint_capture(str(target))
        try:
            target.write_text(outcome.content, encoding="utf-8")
        except OSError as exc:
            return f"Error: could not write {file_path}: {exc}", 0
        return None, outcome.applied


__all__ = ["HashlineEditTool"]
