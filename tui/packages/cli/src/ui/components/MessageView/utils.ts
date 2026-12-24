import { accentColor } from "../../core/theme";
import { getDiffDetails, getDiffFilePath, parseLegacyDiffPreview } from "@vegamo/deepcode-core";
import { formatDisplayPath } from "../../core/display-path";
import type { DiffPreviewLine, ToolSummary } from "./types";
import type { SessionMessage } from "@vegamo/deepcode-core";
import { RawMode } from "../../contexts";
import chalk from "chalk";
import { renderMarkdown } from "./markdown";

/** Type guard that checks whether a value is a plain object (not null, not an array). */
export function isPlainRecord(value: unknown): value is Record<string, unknown> {
  return Boolean(value && typeof value === "object" && !Array.isArray(value));
}

/** Capitalizes the first character of a tool status name, falling back to "Tool". */
export function formatStatusName(value: string): string {
  return value ? `${value.charAt(0).toUpperCase()}${value.slice(1)}` : "Tool";
}

/** Truncates a string to the given maximum length, appending an ellipsis when truncated. */
export function truncate(value: string, max: number): string {
  if (value.length <= max) {
    return value;
  }
  return `${value.slice(0, max)}…`;
}

/** Returns the first non-empty line from a multi-line string, normalizing whitespace. */
export function firstNonEmptyLine(value: string): string {
  for (const line of value.split(/\r?\n/)) {
    const trimmed = line.trim().replace(/\s+/g, " ");
    if (trimmed) {
      return trimmed;
    }
  }
  return "";
}

/** Prefer the assistant's own text, using the generated summary only for display. */
export function getThinkingDisplayContent(message: SessionMessage): string {
  return message.content?.trim() || message.meta?.reasoningSummary?.trim() || "";
}

/**
 * Builds a one-line summary of thinking / reasoning content.
 * Falls back to "(reasoning...)" when only reasoning_content params are present.
 */
export function buildThinkingSummary(content: string, messageParams: unknown | null, mode?: RawMode): string {
  if (content) {
    const normalized = content.replace(/\r?\n/g, " ").replace(/\s+/g, " ");
    let result = truncate(normalized, 100);
    if (result.endsWith(":") || result.endsWith("：")) {
      result = result.slice(0, -1);
    }
    return result;
  }

  const params = messageParams as { reasoning_content?: unknown } | null | undefined;
  if (typeof params?.reasoning_content === "string" && params.reasoning_content.trim()) {
    return mode !== RawMode.Lite ? params?.reasoning_content || "" : "(reasoning...)";
  }

  return "";
}

/** Formats multi-line Bash params as first line, a placeholder, and the final line. */
export function formatBashStatusParams(params: string): string {
  const value = params.trim();
  if (!value) {
    return "";
  }

  const lines = value.split(/\r?\n/);
  if (lines.length <= 1) {
    return value;
  }

  return `${lines[0]} ... ${lines[lines.length - 1].trimStart()}`;
}

/** Formats a tool's parameters for status display, compacting multi-line Bash commands and truncating others. */
export function formatToolStatusParams(summary: ToolSummary, projectRoot = process.cwd()): string {
  if (summary.name.toLowerCase() === "bash") {
    return formatBashStatusParams(summary.params);
  }
  if (["edit", "write"].includes(summary.name.toLowerCase())) {
    const filePath = getDiffFilePath(summary.metadata);
    if (filePath) return formatDisplayPath(filePath, projectRoot);
  }
  const params = firstNonEmptyLine(summary.params);
  return truncate(params, 120);
}

/** Builds a structured summary (name, params, ok, metadata) from a tool session message. */
export function buildToolSummary(message: SessionMessage): ToolSummary {
  const payload = parseToolPayload(message.content);
  const metaFunctionName =
    message.meta?.function && typeof (message.meta.function as { name?: unknown }).name === "string"
      ? (message.meta.function as { name: string }).name
      : null;
  const name = payload.name || metaFunctionName || "tool";
  const params =
    name === "AskUserQuestion"
      ? extractAskUserQuestionParams(message) || getMetaParams(message)
      : getMetaParams(message);

  return {
    name,
    params,
    ok: payload.ok !== false,
    metadata: payload.metadata,
  };
}

/** Extracts the paramsMd field from a session message's metadata, trimmed. */
export function getMetaParams(message: SessionMessage): string {
  return typeof message.meta?.paramsMd === "string" ? message.meta.paramsMd.trim() : "";
}

/**
 * Extracts human-readable question text from an AskUserQuestion tool message.
 * Tries the tool function arguments first, then falls back to parsing metadata params.
 */
export function extractAskUserQuestionParams(message: SessionMessage): string {
  const fromFunction = extractQuestionsFromToolFunction(message.meta?.function);
  if (fromFunction) {
    return fromFunction;
  }

  const params = getMetaParams(message);
  if (!params) {
    return "";
  }

  try {
    const parsed = JSON.parse(params);
    return extractQuestionsFromValue(parsed);
  } catch {
    return "";
  }
}

/**
 * Extracts question strings from a tool function object by parsing its JSON arguments.
 */
export function extractQuestionsFromToolFunction(toolFunction: unknown): string {
  if (!toolFunction || typeof toolFunction !== "object") {
    return "";
  }
  const args = (toolFunction as { arguments?: unknown }).arguments;
  if (typeof args !== "string" || !args.trim()) {
    return "";
  }
  try {
    const parsed = JSON.parse(args);
    return extractQuestionsFromValue((parsed as { questions?: unknown })?.questions);
  } catch {
    return "";
  }
}

/** Extracts and joins question strings from an array of question objects. */
export function extractQuestionsFromValue(value: unknown): string {
  if (!Array.isArray(value)) {
    return "";
  }
  return value
    .map((item) => {
      if (!item || typeof item !== "object" || Array.isArray(item)) {
        return "";
      }
      return typeof (item as { question?: unknown }).question === "string"
        ? (item as { question: string }).question.trim()
        : "";
    })
    .filter(Boolean)
    .join(" / ");
}

/** Parses a tool's JSON payload, extracting name, ok flag, and metadata. */
export function parseToolPayload(content: string | null): {
  name: string | null;
  ok: boolean;
  metadata: Record<string, unknown> | null;
} {
  if (!content) {
    return { name: null, ok: true, metadata: null };
  }

  try {
    const parsed = JSON.parse(content) as { name?: unknown; ok?: unknown; metadata?: unknown };
    return {
      name: typeof parsed.name === "string" && parsed.name.trim() ? parsed.name.trim() : null,
      ok: parsed.ok !== false,
      metadata: isPlainRecord(parsed.metadata) ? parsed.metadata : null,
    };
  } catch {
    return { name: null, ok: true, metadata: null };
  }
}

/**
 * Returns structured diff preview lines for successful edit or write tool calls.
 * Returns an empty array if the tool is not edit/write or has no diff_preview metadata.
 */
export function getToolDiffPreviewLines(summary: ToolSummary): DiffPreviewLine[] {
  if (!summary.ok || !["edit", "write"].includes(summary.name.toLowerCase())) {
    return [];
  }
  return (getDiffDetails(summary.metadata)?.lines ?? []).map((line) => ({
    ...line,
    marker: line.kind === "added" ? "+" : line.kind === "removed" ? "-" : " ",
  }));
}

/** Parses a stored legacy preview, including its original context-position convention. */
export function parseDiffPreview(diffPreview: string): DiffPreviewLine[] {
  return parseLegacyDiffPreview(diffPreview).lines.map((line) => ({
    ...line,
    marker: line.kind === "added" ? "+" : line.kind === "removed" ? "-" : " ",
  }));
}

/** Local wall-clock stamp for completion markers: `2026-12-02 03:14:22`. */
export function formatLocalTimestamp(iso: string): string {
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return iso;
  const pad = (value: number): string => String(value).padStart(2, "0");
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())} ${pad(date.getHours())}:${pad(date.getMinutes())}:${pad(date.getSeconds())}`;
}

/** Compact run time for a turn: `42s`, `8m 5s`, `2h 18m`, `1d 3h`. */
export function formatDuration(
  startIso: string | null | undefined,
  endIso: string | null | undefined,
): string | null {
  if (!startIso || !endIso) return null;
  const start = new Date(startIso).getTime();
  const end = new Date(endIso).getTime();
  if (!Number.isFinite(start) || !Number.isFinite(end) || end < start) return null;
  const seconds = Math.round((end - start) / 1000);
  if (seconds < 60) return `${seconds}s`;
  const minutes = Math.floor(seconds / 60);
  if (minutes < 60) return `${minutes}m ${seconds % 60}s`;
  const hours = Math.floor(minutes / 60);
  if (hours < 24) return `${hours}h ${minutes % 60}m`;
  return `${Math.floor(hours / 24)}d ${hours % 24}h`;
}

export type TurnCompletionInfo = {
  status: string;
  startedAt?: string | null;
  completedAt?: string | null;
};

/** Symbol/label/color and formatted finish time for a terminal turn marker. */
export function turnCompletionParts(
  info: TurnCompletionInfo,
  fallbackIso: string,
): { symbol: string; label: string; color: "green" | "red" | "yellow"; stamp: string; duration: string | null } {
  const at = info.completedAt ?? fallbackIso;
  const completed = info.status === "completed";
  const failed = info.status === "failed";
  return {
    symbol: completed ? "✓" : failed ? "✗" : "◼",
    label: completed ? "Completed" : failed ? "Failed" : "Interrupted",
    color: completed ? "green" : failed ? "red" : "yellow",
    stamp: formatLocalTimestamp(at),
    duration: formatDuration(info.startedAt, at),
  };
}

export function renderMessageToStdout(message: SessionMessage, mode: RawMode): string {
  if (!message.visible) {
    return "";
  }

  if (
    mode === RawMode.Raw &&
    message.role !== "user" &&
    (message.role !== "assistant" || message.meta?.asThinking || !message.content?.trim())
  ) {
    return "";
  }

  if (message.meta?.turnCompleted) {
    const done = turnCompletionParts(message.meta.turnCompleted, message.updateTime);
    return chalk.dim(`${done.symbol} ${done.label} ${done.stamp}${done.duration ? ` · took ${done.duration}` : ""}`);
  }

  if (message.role === "user") {
    const content = message.content || "(no content)";
    const text = message.meta?.isAnswers ? renderMarkdown(content) : content;
    return mode === RawMode.Raw ? chalk.hex(accentColor())(`> ${text}`) : chalk(`> ${text}`);
  }

  if (message.role === "assistant") {
    const isThinking = Boolean(message.meta?.asThinking);
    const content = (message.content || "").trim();

    if (isThinking) {
      const summary = buildThinkingSummary(getThinkingDisplayContent(message), message.messageParams, mode);
      return `${chalk("✧")} ${chalk("Thinking")}${summary ? ` ${chalk(summary)}` : ""}`;
    }

    return `${chalk("✦")} ${content}`;
  }

  if ((message.role === "system" || message.role === "tool") && message.meta?.skill) {
    return chalk(`⚡ Loaded skill: ${message.meta.skill.name}`);
  }

  if (message.role === "tool") {
    const summary = buildToolSummary(message);
    const params = formatToolStatusParams(summary);
    const statusLine = `${chalk("✧")} ${chalk(formatStatusName(summary.name))}${params ? ` ${chalk(params)}` : ""}`;

    const metaResultMd = typeof message.meta?.resultMd === "string" ? message.meta.resultMd.trim() : "";
    const result = metaResultMd ? `\n${chalk.dim("  └ Result")}\n${metaResultMd}` : "";

    const planLines = getUpdatePlanPreviewLines(summary);
    if (planLines.length > 0) {
      const planText = planLines.map((line) => `  ${formatPlanPreviewLine(line)}`).join("\n");
      return `${statusLine}\n${chalk.dim("  └ Plan")}\n${planText}${result}`;
    }

    return `${statusLine}${result}`;
  }

  if (message.role === "system") {
    if (message.meta?.isModelChange) {
      return chalk(`> ${message.content}`);
    }
    if (message.meta?.isSummary) {
      return chalk.dim.italic("(conversation summary inserted)");
    }
    return "";
  }

  return "";
}

export function formatPlanPreviewLine(line: string): string {
  const match = /^([ \t]*)- \[([x> ])\](?:[ \t]+(.*))?$/.exec(line);
  if (!match) {
    return line;
  }

  const [, indent, status, text = ""] = match;
  if (status === "x") {
    return `${indent}${chalk.green("✔")} ${text}`;
  }
  if (status === ">") {
    return `${indent}${chalk.yellow("●")} ${chalk.bold(text)}`;
  }
  return `${indent}○ ${text}`;
}

export function getUpdatePlanPreviewLines(summary: ToolSummary): string[] {
  if (!summary.ok || summary.name !== "UpdatePlan") {
    return [];
  }
  const plan = summary.metadata?.plan;
  if (typeof plan !== "string" || !plan.trim()) {
    return [];
  }
  return plan
    .split(/\r?\n/)
    .map((line) => line.trimEnd())
    .filter((line) => line.trim().length > 0);
}
