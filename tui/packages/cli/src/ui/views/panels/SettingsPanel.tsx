import React, { useState } from "react";
import { Box, Text, useInput } from "ink";
import { PanelFrame, renderLines, useViewport, type PanelLine } from "./support";

type EditResult = { ok: boolean; message: string };

type Props = {
  kind: "config" | "statusline";
  lines: string[];
  /** The settings JSON file opened by Enter. */
  settingsPath: string;
  onEdit: () => Promise<EditResult>;
  onCancel: () => void;
};

/** `/config` and `/statusline`: the resolved values plus in-place editing. */
export function SettingsPanel({ kind, lines, settingsPath, onEdit, onCancel }: Props): React.ReactElement {
  const [notice, setNotice] = useState<string | null>(null);
  const [editing, setEditing] = useState(false);

  const content: PanelLine[] = lines.map((line) => ({
    text: line,
    dim: line.trimStart().startsWith("#") || line.length === 0,
    bold: line.length > 0 && !line.startsWith(" ") && !line.trimStart().startsWith("#"),
  }));
  content.push({ text: "" });
  content.push({
    text: `Settings file: ${settingsPath}`,
    dim: true,
  });
  if (notice) content.push({ text: notice, color: notice.startsWith("Edit failed") ? "red" : "green" });

  const { visible, offset, move } = useViewport(content.length);

  useInput((input, key) => {
    if (key.ctrl && (input === "c" || input === "C")) {
      onCancel();
      return;
    }
    if (key.escape) {
      onCancel();
      return;
    }
    if ((key.return || input === "e" || input === "E") && !editing) {
      setEditing(true);
      setNotice(null);
      void onEdit()
        .then((result) => setNotice(result.message))
        .catch((reason: unknown) => {
          setNotice(`Edit failed: ${reason instanceof Error ? reason.message : String(reason)}`);
        })
        .finally(() => setEditing(false));
      return;
    }
    if (key.upArrow) move(-1);
    else if (key.downArrow) move(1);
    else if (key.pageUp) move(-visible);
    else if (key.pageDown) move(visible);
    else if (key.home) move(-content.length);
    else if (key.end) move(content.length);
  });

  return (
    <PanelFrame
      title={kind === "config" ? "Config" : "Status line"}
      subtitle={settingsPath}
      footer={`Enter ${editing ? "editing…" : "edit settings file"} · ↑/↓ scroll · Esc close`}
    >
      <Box flexDirection="column">
        {renderLines(content, offset, visible)}
        {offset > 0 ? <Text dimColor>… {offset} above</Text> : null}
        {offset + visible < content.length ? (
          <Text dimColor>… {content.length - offset - visible} below</Text>
        ) : null}
      </Box>
    </PanelFrame>
  );
}
