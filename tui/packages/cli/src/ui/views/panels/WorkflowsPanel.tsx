import { accentColor } from "../../core/theme";
import React, { useEffect, useState } from "react";
import { Box, Text, useInput } from "ink";
import type { WorkflowRunSnapshot } from "@vegamo/deepcode-core";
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
  load: () => Promise<WorkflowRunSnapshot[]>;
  onCancel: () => void;
};

function statusIcon(status: string): { icon: string; color: PanelLine["color"] } {
  switch (status) {
    case "completed":
      return { icon: "✓", color: "green" };
    case "running":
      return { icon: "●", color: "yellow" };
    case "failed":
      return { icon: "✗", color: "red" };
    case "skipped":
      return { icon: "○", color: undefined };
    default:
      return { icon: "◌", color: undefined };
  }
}

/** Deterministic workflow runs persisted by the kernel's DSL executor. */
export function WorkflowsPanel({ load, onCancel }: Props): React.ReactElement {
  const { data, error, reload } = usePolledData(load, 2000);
  const runs = data ?? [];
  const [selected, setSelected] = useState(0);
  const [detail, setDetail] = useState(false);

  useEffect(() => {
    if (runs.length === 0) {
      setSelected(0);
      setDetail(false);
      return;
    }
    setSelected((current) => Math.min(current, runs.length - 1));
  }, [runs.length]);

  const current = runs[Math.min(selected, Math.max(0, runs.length - 1))] ?? null;

  const listLines: PanelLine[] = [];
  if (data) {
    if (runs.length === 0) {
      listLines.push({ text: "No workflow runs for this workspace yet.", dim: true });
      listLines.push({
        text: "Run one with: python -m cli.workflow_dsl_cli run --file <workflow.json>",
        dim: true,
      });
    }
    runs.forEach((run, index) => {
      const { icon, color } = statusIcon(run.status);
      const marker = index === selected ? "> " : "  ";
      const steps = run.steps.length;
      const name = run.name ? ` · ${run.name}` : "";
      listLines.push({
        text: `${marker}${icon} ${run.runId.slice(0, 12)}${name} · ${run.status} · ${steps} step(s) · ${shortTime(
          run.updatedAt
        )}`,
        color: index === selected ? accentColor() : color,
        bold: index === selected,
      });
      if (run.error) {
        listLines.push({ text: `      ${truncate(run.error, 110)}`, color: "red" });
      }
    });
  } else if (!error) {
    listLines.push({ text: "Loading…", dim: true });
  }

  const detailLines: PanelLine[] = [];
  if (detail && current) {
    detailLines.push({ text: `Run ${current.runId}`, bold: true, color: accentColor() });
    detailLines.push({
      text: `status ${current.status} · started ${shortTime(current.startedAt)} · updated ${shortTime(
        current.updatedAt
      )}`,
      dim: true,
    });
    if (current.name) detailLines.push({ text: `name ${current.name}` });
    const inputs = Object.keys(current.inputs);
    if (inputs.length > 0) {
      detailLines.push({ text: "" });
      detailLines.push({ text: "Inputs", bold: true });
      for (const key of inputs) {
        detailLines.push({
          text: `  ${key} = ${truncate(JSON.stringify(current.inputs[key]), 100)}`,
          dim: true,
        });
      }
    }
    detailLines.push({ text: "" });
    detailLines.push({ text: `Steps · ${current.steps.length}`, bold: true });
    for (const step of current.steps) {
      detailLines.push({ text: `  ✓ ${step.id} → ${step.output}`, color: "green" });
      if (step.text.trim()) {
        for (const line of step.text.split("\n").slice(0, 4)) {
          detailLines.push({ text: `      ${truncate(line, 120)}`, dim: true });
        }
      }
    }
    const outputs = Object.keys(current.outputs);
    if (outputs.length > 0) {
      detailLines.push({ text: "" });
      detailLines.push({ text: "Outputs", bold: true });
      for (const key of outputs) {
        detailLines.push({
          text: `  ${key} = ${truncate(JSON.stringify(current.outputs[key]), 110)}`,
          dim: true,
        });
      }
    }
    if (current.error) {
      detailLines.push({ text: "" });
      detailLines.push({ text: `Error: ${truncate(current.error, 200)}`, color: "red" });
    }
    if (current.path) detailLines.push({ text: `state: ${current.path}`, dim: true });
  }

  const activeLines = detail ? detailLines : listLines;
  const { visible, offset, move, reset } = useViewport(activeLines.length);

  useEffect(() => {
    reset();
  }, [detail, reset]);

  useInput((input, key) => {
    if (key.ctrl && (input === "c" || input === "C")) {
      onCancel();
      return;
    }
    if (key.escape) {
      if (detail) {
        setDetail(false);
        return;
      }
      onCancel();
      return;
    }
    if (input === "r" || input === "R") {
      void reload();
      return;
    }
    if (!detail) {
      if (key.upArrow && runs.length > 0) setSelected((value) => Math.max(0, value - 1));
      else if (key.downArrow && runs.length > 0) {
        setSelected((value) => Math.min(runs.length - 1, value + 1));
      } else if (key.return && current) setDetail(true);
      return;
    }
    if (key.upArrow) move(-1);
    else if (key.downArrow) move(1);
    else if (key.pageUp) move(-visible);
    else if (key.pageDown) move(visible);
    else if (key.return) setDetail(false);
  });

  return (
    <PanelFrame
      title="Workflows"
      subtitle={`${runs.length} run(s)`}
      footer={
        detail
          ? "↑/↓ scroll · Enter/Esc back · Ctrl+C close"
          : "↑/↓ select · Enter open · r reload · Esc close"
      }
    >
      {errorLine(error)}
      <Box flexDirection="column">
        {renderLines(activeLines, offset, visible)}
        {offset > 0 ? <Text dimColor>… {offset} above</Text> : null}
        {offset + visible < activeLines.length ? (
          <Text dimColor>… {activeLines.length - offset - visible} below</Text>
        ) : null}
      </Box>
    </PanelFrame>
  );
}
