import { accentColor } from "../../core/theme";
import React, { useState } from "react";
import { Box, Text, useInput } from "ink";
import type { HookInventory } from "@vegamo/deepcode-core";
import {
  PanelFrame,
  errorLine,
  renderLines,
  truncate,
  usePolledData,
  useViewport,
  type PanelLine,
} from "./support";

type Props = {
  load: () => Promise<HookInventory>;
  /** Re-reads and records approval of the currently discovered project hooks. */
  approve: () => Promise<HookInventory>;
  onCancel: () => void;
};

/** Discovered hooks (user/project/plugin) with project-hook approval. */
export function HooksPanel({ load, approve, onCancel }: Props): React.ReactElement {
  const { data, error, reload } = usePolledData(load, 5000);
  const [notice, setNotice] = useState<string | null>(null);
  const [pending, setPending] = useState(false);

  const lines: PanelLine[] = [];
  const status = data?.projectHooks.status ?? "none";
  if (data) {
    const statusText =
      status === "approved"
        ? "approved"
        : status === "unapproved"
          ? "pending approval — Enter approves"
          : "no project hooks";
    const statusColor: PanelLine["color"] =
      status === "approved" ? "green" : status === "unapproved" ? "yellow" : undefined;
    lines.push({ text: `Project hooks: ${statusText}`, color: statusColor, bold: status !== "none" });
    if (status === "unapproved") {
      lines.push({
        text: "  Project hooks run only after their digest is approved for this project.",
        dim: true,
      });
    }
    lines.push({ text: "" });
    const byEvent = new Map<string, typeof data.hooks>();
    for (const hook of data.hooks) {
      const list = byEvent.get(hook.eventName) ?? [];
      list.push(hook);
      byEvent.set(hook.eventName, list);
    }
    lines.push({
      text: `Hooks · ${data.hooks.length}${data.truncated ? " (truncated)" : ""}`,
      bold: true,
      color: accentColor(),
    });
    if (data.hooks.length === 0) {
      lines.push({ text: "  No hooks discovered for this workspace.", dim: true });
    }
    for (const [eventName, hooks] of [...byEvent.entries()].sort(([a], [b]) => a.localeCompare(b))) {
      lines.push({ text: `  ${eventName} · ${hooks.length}`, bold: true });
      for (const hook of hooks) {
        const matcher = hook.matcher ? ` [${hook.matcher}]` : "";
        const timeout = hook.timeoutSeconds > 0 ? ` · ${hook.timeoutSeconds}s` : "";
        lines.push({
          text: `    #${hook.groupIndex} ${hook.source}${matcher}${timeout} — ${truncate(hook.command, 90)}`,
          dim: hook.source !== "project",
        });
        if (hook.statusMessage) {
          lines.push({ text: `          ${truncate(hook.statusMessage, 100)}`, dim: true });
        }
        if (hook.sourcePath) lines.push({ text: `          ${hook.sourcePath}`, dim: true });
      }
    }
    if (data.warnings.length > 0) {
      lines.push({ text: "" });
      lines.push({ text: "Warnings", bold: true, color: "yellow" });
      for (const warning of data.warnings) {
        lines.push({ text: `  ${truncate(warning, 140)}`, color: "yellow" });
      }
    }
  } else if (!error) {
    lines.push({ text: "Loading…", dim: true });
  }
  if (notice) {
    lines.push({ text: "" });
    lines.push({ text: notice, color: "green" });
  }

  const { visible, offset, move } = useViewport(lines.length);

  useInput((input, key) => {
    if (key.escape || (key.ctrl && (input === "c" || input === "C"))) {
      onCancel();
      return;
    }
    if (key.return) {
      if (pending) return;
      setPending(true);
      setNotice(null);
      void approve()
        .then((next) => {
          setNotice(
            next.projectHooks.status === "approved"
              ? "Project hooks approved."
              : "Nothing to approve: no project hooks."
          );
        })
        .catch((reason: unknown) => {
          setNotice(`Approval failed: ${reason instanceof Error ? reason.message : String(reason)}`);
        })
        .finally(() => setPending(false));
      return;
    }
    if (input === "r" || input === "R") {
      void reload();
      return;
    }
    if (key.upArrow) move(-1);
    else if (key.downArrow) move(1);
    else if (key.pageUp) move(-visible);
    else if (key.pageDown) move(visible);
  });

  return (
    <PanelFrame
      title="Hooks"
      subtitle={`${data?.hooks.length ?? 0} discovered · project hooks ${status}`}
      footer={`Enter ${pending ? "approving…" : "approve project hooks"} · ↑/↓ scroll · r reload · /hooks add|remove <Event> <index> · Esc close`}
    >
      {errorLine(error)}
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
