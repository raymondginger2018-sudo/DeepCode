import type {
  ModelUsage,
  ResolvedDeepcodingSettings,
  SessionEntry,
  SessionMessage,
} from "@vegamo/deepcode-core";

export type SessionInfoSettings = Pick<
  ResolvedDeepcodingSettings,
  "model" | "thinkingEnabled" | "reasoningEffort" | "contextWindow" | "autoCompactWindow"
>;

type UsageTotals = {
  requests: number;
  prompt: number;
  completion: number;
  total: number;
  cached: number;
};

const EMPTY_USAGE: UsageTotals = { requests: 0, prompt: 0, completion: 0, total: 0, cached: 0 };

function numberValue(value: unknown): number {
  return typeof value === "number" && Number.isFinite(value) ? value : 0;
}

function readUsage(usage: ModelUsage | null | undefined): UsageTotals {
  if (!usage || typeof usage !== "object" || Array.isArray(usage)) {
    return EMPTY_USAGE;
  }
  const record = usage as Record<string, unknown>;
  const prompt = numberValue(record.prompt_tokens);
  const completion = numberValue(record.completion_tokens);
  let cached = 0;
  const details = record.prompt_tokens_details;
  if (details && typeof details === "object" && !Array.isArray(details)) {
    cached = numberValue((details as Record<string, unknown>).cached_tokens);
  }
  // Some providers report the hit count as a top-level field instead.
  if (!cached) {
    cached = numberValue(record.prompt_cache_hit_tokens);
  }
  return {
    requests: numberValue(record.total_reqs),
    prompt,
    completion,
    total: numberValue(record.total_tokens) || prompt + completion,
    cached: Math.min(cached, prompt > 0 ? prompt : cached),
  };
}

function formatCount(value: number): string {
  return Math.max(0, Math.round(value)).toLocaleString("en-US");
}

function formatPercent(value: number, base: number): string {
  if (!(base > 0)) {
    return "n/a";
  }
  return `${((value / base) * 100).toFixed(1)}%`;
}

function modelLabel(settings: SessionInfoSettings): string {
  const model = settings.model.trim() || "unknown";
  return settings.thinkingEnabled ? `${model} (thinking ${settings.reasoningEffort})` : model;
}

/**
 * `/context`: what occupies the model window now, and how close the session is
 * to the automatic compaction threshold. The active count is the most recent
 * response's own token total; a resumed session without one is reported as
 * unmeasured rather than guessed (the same rule the status line follows).
 */
export function buildContextReport(input: {
  entry: SessionEntry | null;
  settings: SessionInfoSettings;
  messages?: SessionMessage[];
}): string[] {
  const { entry, settings } = input;
  if (!entry) {
    return ["No active conversation."];
  }
  const active = typeof entry.activeTokens === "number" && entry.activeTokens > 0 ? entry.activeTokens : 0;
  const window = settings.contextWindow;
  const threshold = settings.autoCompactWindow;
  const lines = [
    `Model: ${modelLabel(settings)}`,
    `Context window: ${formatCount(window)} tokens`,
    active > 0
      ? `Active context: ${formatCount(active)} tokens (${formatPercent(active, window)})`
      : "Active context: not measured yet (no live response in this session)",
    `Auto-compact at: ${formatCount(threshold)} tokens (${formatPercent(threshold, window)})`,
  ];
  if (active > 0 && threshold > 0) {
    const room = threshold - active;
    lines.push(
      room >= 0
        ? `Room before auto-compact: ${formatCount(room)} tokens`
        : `Over the auto-compact threshold by ${formatCount(-room)} tokens`
    );
  }

  const messages = input.messages;
  if (messages) {
    const total = messages.length;
    const visible = messages.filter((message) => message.visible !== false && !message.meta?.isSummary).length;
    const summaries = messages.filter((message) => message.meta?.isSummary === true).length;
    const archived = messages.filter((message) => message.compacted === true).length;
    const parts = [`${formatCount(total)} total`, `${formatCount(visible)} visible`];
    if (summaries > 0) {
      parts.push(`${formatCount(summaries)} checkpoint${summaries === 1 ? "" : "s"}`);
    }
    if (archived > 0) {
      parts.push(`${formatCount(archived)} compacted`);
    }
    lines.push(`Messages: ${parts.join(" · ")}`);
  }
  return lines;
}

/**
 * `/cost`: session total token usage plus a per-model breakdown. Session
 * totals come from the per-model accumulators (the adapter keeps them for the
 * exit summary); the newest recorded request is shown separately because the
 * adapter records the live response there while a plain session accumulates.
 */
export function buildCostReport(entry: SessionEntry | null): string[] {
  if (!entry) {
    return ["No active conversation."];
  }
  const rows = Object.entries(entry.usagePerModel ?? {})
    .map(([model, usage]) => ({ model, totals: readUsage(usage) }))
    .filter((row) => row.totals.requests > 0 || row.totals.total > 0 || row.totals.prompt > 0)
    .sort((left, right) => right.totals.total - left.totals.total || left.model.localeCompare(right.model));

  const lines: string[] = [];
  if (rows.length > 0) {
    const totals = rows.reduce<UsageTotals>(
      (sum, row) => ({
        requests: sum.requests + row.totals.requests,
        prompt: sum.prompt + row.totals.prompt,
        completion: sum.completion + row.totals.completion,
        total: sum.total + row.totals.total,
        cached: sum.cached + row.totals.cached,
      }),
      { ...EMPTY_USAGE }
    );
    lines.push("Session totals");
    lines.push(`  Requests: ${formatCount(totals.requests)}`);
    lines.push(
      `  Input: ${formatCount(totals.prompt)} tokens (cached ${formatCount(totals.cached)} · ${formatPercent(
        totals.cached,
        totals.prompt
      )})`
    );
    lines.push(`  Output: ${formatCount(totals.completion)} tokens`);
    lines.push(`  Total: ${formatCount(totals.total)} tokens`);
    lines.push("");
    lines.push("By model");
    for (const { model, totals: row } of rows) {
      lines.push(
        `  ${model}: ${formatCount(row.requests)} reqs · in ${formatCount(row.prompt)}` +
          ` (cached ${formatCount(row.cached)}) · out ${formatCount(row.completion)} · total ${formatCount(row.total)}`
      );
    }
  }

  const latest = readUsage(entry.usage);
  if (latest.requests > 0 || latest.total > 0 || latest.prompt > 0) {
    if (lines.length > 0) {
      lines.push("");
    }
    lines.push(
      `Most recent recorded request: in ${formatCount(latest.prompt)}` +
        (latest.cached > 0 ? ` (cached ${formatCount(latest.cached)})` : "") +
        ` · out ${formatCount(latest.completion)} · total ${formatCount(latest.total)}`
    );
  }

  if (lines.length === 0) {
    return ["No token usage recorded in this session yet."];
  }
  return lines;
}
