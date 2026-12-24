import { accentColor } from "../../core/theme";
import React, { useEffect, useRef } from "react";
import { Box, Text, useInput } from "ink";
import type { SessionMessage } from "@vegamo/deepcode-core";
import {
  PanelFrame,
  renderLines,
  shortTime,
  useViewport,
  type PanelLine,
} from "./support";

type Props = {
  messages: SessionMessage[];
  onClose: () => void;
};

/** Long tool outputs are the bulk of a transcript; keep each block bounded. */
const MAX_BODY_CHARS = 6000;

function roleLabel(message: SessionMessage): string {
  if (message.role === "user") return "You";
  if (message.role === "assistant") {
    return message.meta?.asThinking ? "Assistant · thinking" : "Assistant";
  }
  if (message.role === "system") return "System";
  const tool = message.meta?.function as { name?: string } | undefined;
  return tool?.name ? `Tool · ${tool.name}` : "Tool";
}

/**
 * Ctrl+O full transcript: every visible message of the active conversation,
 * scrollable like a pager (the inline `<Static>` view only keeps scrollback,
 * so an overlay is needed to review long turns without leaving the app).
 */
export function TranscriptPanel({ messages, onClose }: Props): React.ReactElement {
  const lines: PanelLine[] = [];
  for (const message of messages) {
    const body = (message.content ?? "").trim();
    const tool = message.meta?.function as { name?: string } | undefined;
    if (!body && !tool?.name) continue;
    lines.push({ text: "" });
    lines.push({
      text: `${roleLabel(message)}${message.createTime ? ` · ${shortTime(message.createTime)}` : ""}`,
      bold: true,
      color:
        message.role === "user" ? accentColor() : message.role === "system" ? "yellow" : undefined,
      dim: message.role === "tool",
    });
    const text =
      body.length > MAX_BODY_CHARS
        ? `${body.slice(0, MAX_BODY_CHARS)}\n…[truncated ${body.length - MAX_BODY_CHARS} chars]`
        : body;
    for (const line of text.split(/\r?\n/)) {
      lines.push({ text: `  ${line}`, dim: message.role === "tool" });
    }
  }
  if (lines.length === 0) lines.push({ text: "No transcript yet.", dim: true });

  const { visible, offset, move, reveal } = useViewport(lines.length);
  // Open at the newest message: the reason to press Ctrl+O mid-turn is
  // usually "what did it just say?".
  const opened = useRef(false);
  useEffect(() => {
    if (opened.current) return;
    opened.current = true;
    reveal(lines.length - 1);
  }, [lines.length, reveal]);

  useInput((input, key) => {
    if (key.escape || input === "q" || (key.ctrl && (input === "o" || input === "O"))) {
      onClose();
      return;
    }
    if (key.upArrow || input === "k") move(-1);
    else if (key.downArrow || input === "j") move(1);
    else if (key.pageUp || input === "b") move(-visible);
    else if (key.pageDown || input === " " || input === "f") move(visible);
    else if (input === "g") reveal(0);
    else if (input === "G") reveal(lines.length - 1);
  });

  return (
    <PanelFrame
      title="Transcript"
      subtitle={`${messages.length} messages`}
      footer="↑/↓ scroll · PgUp/PgDn page · g/G top/end · Esc or Ctrl+O close"
    >
      <Box flexDirection="column">
        {renderLines(lines, offset, visible)}
        {offset > 0 ? <Text dimColor>… {offset} above</Text> : null}
        {offset + visible < lines.length ? (
          <Text dimColor>… {lines.length - offset - visible} below</Text>
        ) : null}
      </Box>
    </PanelFrame>
  );
}
