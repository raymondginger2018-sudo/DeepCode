import { accentColor } from "../core/theme";
import React, { useMemo, useState } from "react";
import { Box, Text, useInput, useWindowSize } from "ink";
import type { SessionMessage } from "@vegamo/deepcode-core";

type Props = {
  messages: SessionMessage[];
  busy?: boolean;
  onSelect: (message: SessionMessage) => void;
  onCancel: () => void;
};

const MAX_VISIBLE_TARGETS = 7;

function formatMessage(message: SessionMessage): string {
  const text = typeof message.content === "string" && message.content.trim() ? message.content.trim() : "(empty message)";
  const singleLine = text.replace(/\r?\n/g, " ").replace(/\s+/g, " ");
  return singleLine.length > 90 ? `${singleLine.slice(0, 89)}…` : singleLine;
}

function formatTimestamp(value: string | undefined): string {
  if (!value) return "";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return value;
  return date.toLocaleTimeString();
}

/** Pick one historical assistant message to edit in the external editor. */
export function MessageEditSelector({ messages, busy = false, onSelect, onCancel }: Props): React.ReactElement {
  const [targetIndex, setTargetIndex] = useState(Math.max(0, messages.length - 1));
  const { columns, rows } = useWindowSize();

  const safeTargetIndex = useMemo(() => {
    if (messages.length === 0) return 0;
    return Math.max(0, Math.min(targetIndex, messages.length - 1));
  }, [messages.length, targetIndex]);
  const selected = messages[safeTargetIndex] ?? null;
  const disabled = busy;
  const maxVisible = Math.max(1, Math.min(MAX_VISIBLE_TARGETS, rows - 8));
  const scrollOffset = Math.max(0, Math.min(safeTargetIndex - Math.floor(maxVisible / 2), messages.length - maxVisible));
  const visible = messages.slice(scrollOffset, scrollOffset + maxVisible);

  useInput((input, key) => {
    if (key.escape || (key.ctrl && (input === "c" || input === "C"))) {
      onCancel();
      return;
    }
    if (messages.length === 0) return;
    if (key.upArrow) {
      setTargetIndex((index) => Math.max(0, index - 1));
      return;
    }
    if (key.downArrow) {
      setTargetIndex((index) => Math.min(messages.length - 1, index + 1));
      return;
    }
    if (key.home) {
      setTargetIndex(0);
      return;
    }
    if (key.end) {
      setTargetIndex(messages.length - 1);
      return;
    }
    if (key.return && selected && !disabled) onSelect(selected);
  });

  if (messages.length === 0) {
    return (
      <Box flexDirection="column" marginTop={1}>
        <Text color="yellow">No assistant messages to edit yet.</Text>
        <Text dimColor>Press Esc to go back.</Text>
      </Box>
    );
  }

  return (
    <Box
      flexDirection="column"
      width={Math.max(20, columns - 6)}
      height={Math.max(5, Math.min(rows - 1, 30))}
      overflow="hidden"
      paddingX={1}
      marginTop={1}
    >
      <Box flexDirection="column" borderStyle="round" borderDimColor flexGrow={1} overflow="hidden">
        <Box paddingX={1}>
          <Text bold color={accentColor()}>
            Edit message
          </Text>
          <Text dimColor> pick an assistant message</Text>
        </Box>
        <Box
          borderTop={true}
          borderBottom={true}
          borderLeft={false}
          borderRight={false}
          borderStyle="round"
          borderDimColor
          flexDirection="column"
          flexGrow={1}
          paddingX={1}
          overflow="hidden"
        >
          {visible.map((message, visibleIndex) => {
            const actualIndex = scrollOffset + visibleIndex;
            const isActive = actualIndex === safeTargetIndex;
            return (
              <Box key={message.id} height={2} marginBottom={1}>
                <Text color={disabled ? "gray" : accentColor()}>{isActive ? "> " : "  "}</Text>
                <Box flexDirection="column" flexGrow={1}>
                  <Text color={isActive && !disabled ? accentColor() : undefined} bold={isActive} dimColor={disabled}>
                    {formatMessage(message)}
                  </Text>
                  <Text dimColor>{formatTimestamp(message.createTime)}</Text>
                </Box>
              </Box>
            );
          })}
        </Box>
        <Box>
          <Text dimColor>{disabled ? "↑/↓ navigate · Esc cancel" : "↑/↓ navigate · Enter edit in $EDITOR · Esc cancel"}</Text>
        </Box>
      </Box>
    </Box>
  );
}
