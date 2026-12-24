import { accentColor } from "../../core/theme";
import React from "react";
import { Box, Text, useInput } from "ink";
import type {
  AgentInventory,
  BackgroundShellInfo,
  TaskBoardSnapshot,
} from "@vegamo/deepcode-core";
import {
  PanelFrame,
  errorLine,
  renderLines,
  shortTime,
  truncate,
  usePolledData,
  useViewport,
  type PanelLine,
} from "./support";

export type TasksSnapshot = {
  tasks: TaskBoardSnapshot;
  shells: BackgroundShellInfo[];
  agents: AgentInventory;
};

type Props = {
  load: () => Promise<TasksSnapshot>;
  /** True while the active conversation is streaming (shells/tasks move). */
  busy: boolean;
  onCancel: () => void;
};

function taskIcon(status: string): { icon: string; color: PanelLine["color"] } {
  switch (status) {
    case "completed":
      return { icon: "✓", color: "green" };
    case "in_progress":
      return { icon: "●", color: "yellow" };
    case "deleted":
      return { icon: "✗", color: "red" };
    default:
      return { icon: "○", color: undefined };
  }
}

/**
 * The unified task surface: the durable task board, background shells and
 * recent subagent runs for the active conversation, in one polled view.
 */
export function TasksPanel({ load, busy, onCancel }: Props): React.ReactElement {
  const { data, error, reload } = usePolledData(load, busy ? 1000 : 2500);

  const lines: PanelLine[] = [];
  if (data) {
    const { tasks, shells, agents } = data;
    const running = tasks.tasks.filter((task) => task.status === "in_progress").length;
    lines.push({
      text: `Tasks · ${tasks.tasks.length} total · ${running} in progress`,
      bold: true,
      color: accentColor(),
    });
    if (tasks.tasks.length === 0) {
      lines.push({ text: "  No tasks on the board.", dim: true });
    }
    for (const task of tasks.tasks) {
      const { icon, color } = taskIcon(task.status);
      const owner = task.owner ? ` · owner ${task.owner}` : "";
      const blocked = task.blockedBy.length > 0 ? ` · blocked by ${task.blockedBy.join(",")}` : "";
      lines.push({
        text: `  ${icon} #${task.id} ${task.subject} [${task.status}]${owner}${blocked}`,
        color,
        dim: task.status === "deleted",
      });
      if (task.activeForm && task.status === "in_progress") {
        lines.push({ text: `      ${truncate(task.activeForm, 100)}`, dim: true });
      }
    }
    if (tasks.path) lines.push({ text: `  board: ${tasks.path}`, dim: true });
    lines.push({ text: "" });

    lines.push({ text: `Background shells · ${shells.length}`, bold: true, color: accentColor() });
    if (shells.length === 0) {
      lines.push({ text: "  None. Ctrl+B promotes a running command.", dim: true });
    }
    for (const shell of shells) {
      const done = !shell.running;
      const icon = shell.running ? "▶" : shell.exitCode === 0 ? "✓" : "✗";
      const color: PanelLine["color"] = shell.running
        ? "green"
        : shell.exitCode === 0
          ? undefined
          : "red";
      const pid = shell.pid !== null ? ` · pid ${shell.pid}` : "";
      const exit = shell.exitCode !== null ? ` · exit ${shell.exitCode}` : "";
      lines.push({ text: `  ${icon} ${truncate(shell.command, 90)}${pid}${exit}`, color, dim: done });
      if (shell.logPath) lines.push({ text: `      log: ${shell.logPath}`, dim: true });
    }
    lines.push({ text: "" });

    lines.push({ text: `Subagent runs · ${agents.runs.length}`, bold: true, color: accentColor() });
    if (agents.runs.length === 0) {
      lines.push({ text: "  No subagent runs yet.", dim: true });
    }
    for (const run of agents.runs.slice(0, 6)) {
      const live = run.live ? " · live" : "";
      lines.push({
        text: `  run ${run.runId.slice(0, 8)} · ${shortTime(run.updatedAt)}${live}`,
        bold: true,
      });
      for (const agent of run.agents) {
        const statusColor: PanelLine["color"] =
          agent.status === "completed"
            ? "green"
            : agent.status === "failed" || agent.status === "error"
              ? "red"
              : agent.status === "running"
                ? "yellow"
                : undefined;
        lines.push({
          text: `      [${agent.status}] ${agent.agentId} · ${truncate(agent.task, 70)}`,
          color: statusColor,
        });
        if (agent.result) {
          lines.push({ text: `          ${truncate(agent.result, 100)}`, dim: true });
        }
      }
    }
    if (agents.runs.length > 6) {
      lines.push({ text: `  … ${agents.runs.length - 6} older run(s) hidden`, dim: true });
    }
  } else if (!error) {
    lines.push({ text: "Loading…", dim: true });
  }

  const { visible, offset, move } = useViewport(lines.length);

  useInput((input, key) => {
    if (key.escape || (key.ctrl && (input === "c" || input === "C"))) {
      onCancel();
      return;
    }
    if (key.upArrow) move(-1);
    else if (key.downArrow) move(1);
    else if (key.pageUp) move(-visible);
    else if (key.pageDown) move(visible);
    else if (key.home) move(-lines.length);
    else if (key.end) move(lines.length);
    else if (input === "r" || input === "R") void reload();
  });

  return (
    <PanelFrame
      title="Tasks"
      subtitle={`${data?.tasks.tasks.length ?? 0} tasks · ${data?.shells.length ?? 0} shells · ${
        data?.agents.runs.length ?? 0
      } runs`}
      footer="↑/↓ scroll · r reload · Ctrl+T or Esc close"
    >
      {errorLine(error)}
      <Box flexDirection="column">
        {renderLines(lines, offset, visible)}
        {offset > 0 && offset + visible < lines.length ? (
          <Text dimColor>
            … {offset} above · {lines.length - offset - visible} below
          </Text>
        ) : offset > 0 ? (
          <Text dimColor>… {offset} above</Text>
        ) : offset + visible < lines.length ? (
          <Text dimColor>… {lines.length - offset - visible} below</Text>
        ) : null}
      </Box>
    </PanelFrame>
  );
}
