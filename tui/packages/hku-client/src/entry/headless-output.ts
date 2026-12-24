/** Headless output/input formats for `--output-format` and `--input-format`. */

export type HeadlessOutputFormat = "text" | "json" | "stream-json";

export type HeadlessMessage = {
  id: string;
  role: string;
  content?: string | null;
  meta?: Record<string, unknown>;
};

/** Kernel usage counters (``ModelUsage``), shaped Claude-side in the result. */
export type HeadlessUsage = {
  prompt_tokens: number;
  completion_tokens: number;
  total_tokens?: number;
  prompt_cache_hit_tokens?: number;
  total_reqs?: number;
};

export type HeadlessResult = {
  type: "result";
  subtype: "success" | "error_during_execution";
  is_error: boolean;
  result: string;
  session_id: string;
  num_turns: number;
  duration_ms: number;
  /** Claude Agent SDK style token totals for the run. */
  usage?: {
    input_tokens: number;
    output_tokens: number;
    cache_read_input_tokens: number;
    cache_creation_input_tokens: number;
  };
  /** Per-model totals keyed by model id (what the SDK's `modelUsage` carries). */
  modelUsage?: Record<
    string,
    {
      inputTokens: number;
      outputTokens: number;
      cacheReadInputTokens: number;
      cacheCreationInputTokens: number;
    }
  >;
};

/** Extract user prompts from Claude SDK style newline-delimited JSON. */
export function parseStreamJsonPrompts(input: string): string[] {
  const prompts: string[] = [];
  const lines = input.split(/\r?\n/);
  lines.forEach((line, index) => {
    const trimmed = line.trim();
    if (!trimmed) return;
    let value: unknown;
    try {
      value = JSON.parse(trimmed);
    } catch (error) {
      throw new Error(
        `invalid stream-json input on line ${index + 1}: ${
          error instanceof Error ? error.message : String(error)
        }`,
      );
    }
    const record = value as {
      type?: unknown;
      message?: { role?: unknown; content?: unknown };
    };
    if (record?.type !== "user") return;
    const content = record.message?.content;
    if (typeof content === "string") {
      if (content.trim()) prompts.push(content);
      return;
    }
    if (!Array.isArray(content)) return;
    const text = content
      .map((part) =>
        part &&
        typeof part === "object" &&
        (part as { type?: unknown }).type === "text" &&
        typeof (part as { text?: unknown }).text === "string"
          ? (part as { text: string }).text
          : "",
      )
      .filter(Boolean)
      .join("\n");
    if (text.trim()) prompts.push(text);
  });
  return prompts;
}

/** Claude-shaped stream-json lines: system init, messages, then one result. */
export function formatStreamJsonEvent(
  event:
    | { kind: "init"; sessionId: string; model?: string; cwd: string; tools: string[] }
    | { kind: "assistant"; sessionId: string; text: string }
    | { kind: "tool"; sessionId: string; toolName: string; command?: string; output?: string }
    | { kind: "result"; result: HeadlessResult },
): string {
  switch (event.kind) {
    case "init":
      return JSON.stringify({
        type: "system",
        subtype: "init",
        session_id: event.sessionId,
        model: event.model ?? null,
        cwd: event.cwd,
        tools: event.tools,
        permissionMode: "default",
      });
    case "assistant":
      return JSON.stringify({
        type: "assistant",
        session_id: event.sessionId,
        message: { role: "assistant", content: [{ type: "text", text: event.text }] },
      });
    case "tool":
      return JSON.stringify({
        type: "user",
        session_id: event.sessionId,
        message: {
          role: "user",
          content: [
            {
              type: "tool_result",
              tool_use_id: event.toolName,
              content: event.output ?? "",
              ...(event.command ? { command: event.command } : {}),
            },
          ],
        },
      });
    case "result":
      return JSON.stringify(event.result);
  }
}

export function buildHeadlessResult(input: {
  text: string;
  sessionId: string;
  numTurns: number;
  durationMs: number;
  isError: boolean;
  usage?: HeadlessUsage | null;
  modelUsage?: Record<string, HeadlessUsage> | null;
}): HeadlessResult {
  const result: HeadlessResult = {
    type: "result",
    subtype: input.isError ? "error_during_execution" : "success",
    is_error: input.isError,
    result: input.text,
    session_id: input.sessionId,
    num_turns: input.numTurns,
    duration_ms: input.durationMs,
  };
  const usage = input.usage;
  if (usage) {
    result.usage = {
      input_tokens: usage.prompt_tokens,
      output_tokens: usage.completion_tokens,
      cache_read_input_tokens: usage.prompt_cache_hit_tokens ?? 0,
      cache_creation_input_tokens: 0,
    };
  }
  if (input.modelUsage) {
    result.modelUsage = Object.fromEntries(
      Object.entries(input.modelUsage).map(([model, row]) => [
        model,
        {
          inputTokens: row.prompt_tokens,
          outputTokens: row.completion_tokens,
          cacheReadInputTokens: row.prompt_cache_hit_tokens ?? 0,
          cacheCreationInputTokens: 0,
        },
      ]),
    );
  }
  return result;
}

function toolName(message: HeadlessMessage): string {
  const fn = (message.meta?.function as { name?: unknown } | undefined)?.name;
  return typeof fn === "string" ? fn : "tool";
}

function toolCommand(message: HeadlessMessage): string | undefined {
  const args = (message.meta?.function as { arguments?: unknown } | undefined)?.arguments;
  if (typeof args !== "string") return undefined;
  try {
    const parsed = JSON.parse(args) as { command?: unknown };
    return typeof parsed.command === "string" ? parsed.command : undefined;
  } catch {
    return undefined;
  }
}

/** Emit only messages added since the previous call (per printed id set). */
export function emitNewMessages(
  messages: HeadlessMessage[],
  printed: Set<string>,
  sessionId: string,
): string[] {
  const lines: string[] = [];
  for (const message of messages) {
    if (printed.has(message.id) || message.role === "user" || message.meta?.turnCompleted) continue;
    printed.add(message.id);
    if (message.role === "assistant" && message.content) {
      lines.push(formatStreamJsonEvent({ kind: "assistant", sessionId, text: message.content }));
    } else if (message.role === "tool") {
      lines.push(
        formatStreamJsonEvent({
          kind: "tool",
          sessionId,
          toolName: toolName(message),
          command: toolCommand(message),
          output: message.content ?? "",
        }),
      );
    }
  }
  return lines;
}
