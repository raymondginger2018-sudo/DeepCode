import { accentColor } from "../../core/theme";
import React, { useEffect, useState } from "react";
import { Box, Text, useInput } from "ink";
import type { MemorySnapshot } from "@vegamo/deepcode-core";
import {
  PanelFrame,
  errorLine,
  renderLines,
  truncate,
  usePolledData,
  useViewport,
  type PanelLine,
} from "./support";

type EditResult = { ok: boolean; message: string };

type Props = {
  load: () => Promise<MemorySnapshot>;
  /** Opens the topic text in the external editor and saves it back. */
  onEdit: (name: string) => Promise<EditResult>;
  onCancel: () => void;
};

/**
 * Workspace memory: the MEMORY.md index plus every topic file, editable in
 * the external editor. New topics are created by naming one (``n``).
 */
export function MemoryPanel({ load, onEdit, onCancel }: Props): React.ReactElement {
  const { data, error, reload } = usePolledData(load, 5000);
  const [selected, setSelected] = useState(0);
  const [naming, setNaming] = useState(false);
  const [buffer, setBuffer] = useState("");
  const [notice, setNotice] = useState<string | null>(null);
  const [editing, setEditing] = useState(false);

  const files = data?.files ?? [];
  useEffect(() => {
    if (files.length === 0) {
      setSelected(0);
      return;
    }
    setSelected((current) => Math.min(current, files.length - 1));
  }, [files.length]);

  const runEdit = (name: string): void => {
    if (editing) return;
    setEditing(true);
    setNotice(null);
    void onEdit(name)
      .then((result) => setNotice(result.message))
      .catch((reason: unknown) => {
        setNotice(`Edit failed: ${reason instanceof Error ? reason.message : String(reason)}`);
      })
      .finally(() => {
        setEditing(false);
        void reload();
      });
  };

  const lines: PanelLine[] = [];
  const fileLineIndexes: number[] = [];
  if (data) {
    lines.push({ text: "Index (MEMORY.md)", bold: true, color: accentColor() });
    if (data.index.trim()) {
      for (const line of data.index.split("\n").slice(0, 6)) {
        lines.push({ text: `  ${truncate(line, 120)}`, dim: true });
      }
    } else {
      lines.push({ text: "  No index yet.", dim: true });
    }
    lines.push({ text: "" });
    lines.push({ text: `Topics · ${files.length}`, bold: true, color: accentColor() });
    if (files.length === 0) {
      lines.push({ text: "  No memory topics. Press n to create one.", dim: true });
    }
    files.forEach((file, index) => {
      fileLineIndexes.push(lines.length);
      const marker = index === selected ? "> " : "  ";
      lines.push({
        text: `${marker}${file.name} · ${file.size} B`,
        color: index === selected ? accentColor() : undefined,
        bold: index === selected,
      });
    });
    lines.push({ text: "" });
    lines.push({ text: `directory: ${data.path}`, dim: true });
  } else if (!error) {
    lines.push({ text: "Loading…", dim: true });
  }
  if (notice) {
    lines.push({ text: notice, color: notice.startsWith("Edit failed") ? "red" : "green" });
  }

  const { visible, offset, move, reveal } = useViewport(lines.length);

  useEffect(() => {
    const line = fileLineIndexes[selected];
    if (line !== undefined) reveal(line);
    // fileLineIndexes is rebuilt every render from the current data.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [selected, reveal]);

  useInput((input, key) => {
    if (naming) {
      if (key.escape) {
        setNaming(false);
        setBuffer("");
        return;
      }
      if (key.return) {
        const name = buffer.trim();
        setNaming(false);
        setBuffer("");
        if (name) runEdit(name);
        return;
      }
      if (key.backspace || key.delete) {
        setBuffer((value) => value.slice(0, -1));
        return;
      }
      if (!key.ctrl && !key.meta && input && [...input].length === 1) {
        setBuffer((value) => value + input);
      }
      return;
    }
    if (key.ctrl && (input === "c" || input === "C")) {
      onCancel();
      return;
    }
    if (key.escape) {
      onCancel();
      return;
    }
    if ((key.return || input === "e" || input === "E") && files.length > 0) {
      const file = files[Math.min(selected, files.length - 1)];
      if (file) runEdit(file.name);
      return;
    }
    if (input === "n" || input === "N") {
      setNaming(true);
      setBuffer("");
      return;
    }
    if (input === "r" || input === "R") {
      void reload();
      return;
    }
    if (key.upArrow) {
      setSelected((value) => Math.max(0, value - 1));
    } else if (key.downArrow) {
      setSelected((value) => Math.min(Math.max(0, files.length - 1), value + 1));
    } else if (key.pageUp) {
      move(-visible);
    } else if (key.pageDown) {
      move(visible);
    }
  });

  return (
    <PanelFrame
      title="Memory"
      subtitle={`${files.length} topic(s)`}
      footer={
        naming
          ? `New topic name: ${buffer || "…"} · Enter save · Esc cancel`
          : `${editing ? "editing…" : "Enter/e edit topic"} · n new topic · ↑/↓ select · r reload · Esc close`
      }
    >
      {errorLine(error)}
      <Box flexDirection="column">
        {renderLines(lines, offset, visible)}
      </Box>
    </PanelFrame>
  );
}
