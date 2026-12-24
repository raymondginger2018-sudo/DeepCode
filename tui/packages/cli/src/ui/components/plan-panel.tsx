import React from "react";
import { Box, Text } from "ink";
import { formatPlanPreviewLine } from "./MessageView/utils";

export type PlanChecklist = {
  explanation: string;
  steps: Array<{ step: string; status: string }>;
};

/**
 * The agent's live `update_plan` checklist as a status-style panel.
 *
 * lessweb renders the plan inline under the UpdatePlan tool card; the HKUDS
 * kernel keeps plan updates out of the transcript, so the client shows the
 * latest checklist above the prompt instead.
 */
export const PlanPanel = React.memo(function PlanPanel({
  plan,
  width,
}: {
  plan: PlanChecklist;
  width: number;
}): React.ReactElement {
  const completed = plan.steps.filter((step) => step.status === "completed").length;
  const header = [`Plan ${completed}/${plan.steps.length}`, plan.explanation.trim()]
    .filter(Boolean)
    .join(" · ");
  return (
    <Box flexDirection="column" width={Math.max(1, width - 1)} marginLeft={1}>
      <Text dimColor wrap="truncate-end">
        {header}
      </Text>
      <Box flexDirection="column" marginLeft={2}>
        {plan.steps.map((step, index) => (
          <Text key={`${index}-${step.step}`} wrap="wrap">
            {formatPlanPreviewLine(`- [${planMark(step.status)}] ${step.step}`)}
          </Text>
        ))}
      </Box>
    </Box>
  );
});

/** Map the kernel's step status onto lessweb's `[ ]/[>]/[x]` plan markers. */
function planMark(status: string): string {
  if (status === "completed") return "x";
  if (status === "in_progress") return ">";
  return " ";
}
