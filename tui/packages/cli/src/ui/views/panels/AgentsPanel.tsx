import { accentColor } from "../../core/theme";
import React from "react";
import { Box, Text, useInput } from "ink";
import type { AgentInventory } from "@vegamo/deepcode-core";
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

type Props = {
  load: () => Promise<AgentInventory>;
  onCancel: () => void;
};

/** Subagent definitions (`.deepcode/agents/*.md`) plus recent durable runs. */
export function AgentsPanel({ load, onCancel }: Props): React.ReactElement {
  const { data, error, reload } = usePolledData(load, 3000);

  const lines: PanelLine[] = [];
  if (data) {
    lines.push({
      text: `Definitions · ${data.definitions.length}`,
      bold: true,
      color: accentColor(),
    });
    if (data.definitions.length === 0) {
      lines.push({
        text: "  No subagent definitions. Add .deepcode/agents/<name>.md or ~/.deepcode/agents/<name>.md.",
        dim: true,
      });
    }
    for (const definition of data.definitions) {
      const broken = definition.broken ? ` · BROKEN: ${truncate(definition.broken, 80)}` : "";
      lines.push({
        text: `  ${definition.name}${broken}`,
        bold: true,
        color: definition.broken ? "red" : undefined,
      });
      if (definition.description) {
        lines.push({ text: `      ${truncate(definition.description, 110)}`, dim: true });
      }
      const traits: string[] = [];
      if (definition.model) traits.push(`model ${definition.model}`);
      if (definition.effort) traits.push(`effort ${definition.effort}`);
      if (definition.permissionMode) traits.push(`mode ${definition.permissionMode}`);
      if (definition.maxTurns !== undefined) traits.push(`max turns ${definition.maxTurns}`);
      if (definition.isolation) traits.push(`isolation ${definition.isolation}`);
      if (traits.length > 0) {
        lines.push({ text: `      ${traits.join(" · ")}`, dim: true });
      }
      if (definition.tools === null) {
        lines.push({ text: "      tools: all", dim: true });
      } else if (definition.tools.length > 0) {
        lines.push({ text: `      tools: ${truncate(definition.tools.join(", "), 100)}`, dim: true });
      }
      if (definition.path) lines.push({ text: `      ${definition.path}`, dim: true });
    }
    lines.push({ text: "" });

    lines.push({ text: `Runs · ${data.runs.length}`, bold: true, color: accentColor() });
    if (data.runs.length === 0) {
      lines.push({ text: "  No subagent runs recorded for this workspace.", dim: true });
    }
    for (const run of data.runs) {
      lines.push({
        text: `  run ${run.runId.slice(0, 10)} · ${shortTime(run.updatedAt)}${
          run.live ? " · live" : ""
        }`,
        bold: true,
      });
      for (const agent of run.agents) {
        const color: PanelLine["color"] =
          agent.status === "completed"
            ? "green"
            : agent.status === "failed" || agent.status === "error"
              ? "red"
              : agent.status === "running"
                ? "yellow"
                : undefined;
        const backend = agent.backend ? ` · ${agent.backend}` : "";
        const model = agent.model ? ` · ${agent.model}` : "";
        lines.push({
          text: `      [${agent.status}] ${agent.agentId}${backend}${model} · ${truncate(agent.task, 64)}`,
          color,
        });
        if (agent.result) {
          lines.push({ text: `          ${truncate(agent.result, 110)}`, dim: true });
        }
      }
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
      title="Agents"
      subtitle={`${data?.definitions.length ?? 0} definitions · ${data?.runs.length ?? 0} runs`}
      footer="↑/↓ scroll · r reload · Esc close"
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
