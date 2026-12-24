import { accentColor } from "../core/theme";
import React from "react";
import { Box, Text, useInput, useWindowSize } from "ink";

type Props = {
  title: string;
  lines: string[];
  onCancel: () => void;
};

/**
 * Read-only report view for `/context` and `/cost`. It replaces the prompt
 * while open, like the other sub-views; Esc (or q / Ctrl-C) returns to chat
 * without disturbing the session.
 */
export function SessionInfoPanel({ title, lines, onCancel }: Props): React.ReactElement {
  const { rows } = useWindowSize();

  useInput((input, key) => {
    if (key.escape || (key.ctrl && (input === "c" || input === "C")) || input === "q") {
      onCancel();
    }
  });

  // Leave room for the border, title, hint and the terminal's last line.
  const maxLines = Math.max(4, rows - 8);
  const shown = lines.slice(0, maxLines);

  return (
    <Box flexDirection="column" marginLeft={1} paddingX={1} gap={1} borderStyle="round" borderDimColor>
      <Text color={accentColor()} bold>
        {title}
      </Text>
      <Box flexDirection="column">
        {shown.map((line, index) => (
          <Text key={index} dimColor={line.length === 0}>
            {line.length > 0 ? line : " "}
          </Text>
        ))}
        {lines.length > shown.length ? (
          <Text dimColor>… {lines.length - shown.length} more line(s)</Text>
        ) : null}
      </Box>
      <Text dimColor>Esc to return</Text>
    </Box>
  );
}
