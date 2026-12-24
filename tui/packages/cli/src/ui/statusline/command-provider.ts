import { spawn } from "child_process";
import * as path from "path";
import type { StatusLineProviderConfig } from "@vegamo/deepcode-core";
import type { StatusProvider, StatusProviderContext } from "./types";

const DEFAULT_TIMEOUT_MS = 1500;
const MIN_TIMEOUT_MS = 100;
const MAX_OUTPUT_BYTES = 4096;

function resolveTimeout(value: number | undefined): number {
  if (typeof value !== "number" || !Number.isFinite(value) || value < MIN_TIMEOUT_MS) {
    return DEFAULT_TIMEOUT_MS;
  }
  return Math.floor(value);
}

function resolveCwd(configCwd: string | undefined, projectRoot: string): string {
  if (!configCwd) {
    return projectRoot;
  }
  return path.isAbsolute(configCwd) ? configCwd : path.resolve(projectRoot, configCwd);
}

/**
 * Claude Code's statusLine stdin payload, filled with what DEEPCODE knows.
 *
 * Scripts written for Claude Code commonly read ``.model.display_name``,
 * ``.workspace.current_dir`` or ``.context_window.used_percentage``; the
 * fields DEEPCODE cannot know (transcript path, cost) are omitted or zeroed
 * rather than invented as plausible-looking data.
 */
function claudeStatusPayload(ctx: StatusProviderContext): string {
  const info = ctx.getSessionInfo?.() ?? null;
  const payload: Record<string, unknown> = {
    hook_event_name: "Status",
    session_id: info?.activeSessionId ?? null,
    cwd: ctx.projectRoot,
    workspace: { current_dir: ctx.projectRoot, project_dir: ctx.projectRoot },
  };
  if (info) {
    payload.model = { id: info.model, display_name: info.model };
    const size = info.maxContextTokens > 0 ? info.maxContextTokens : 0;
    const used =
      size > 0 ? Math.min(100, Math.round((info.activeTokens / size) * 100)) : 0;
    payload.context_window = {
      total_input_tokens: info.activeTokens,
      total_output_tokens: 0,
      context_window_size: size,
      used_percentage: used,
      remaining_percentage: Math.max(0, 100 - used),
    };
    payload.cost = { total_cost_usd: 0 };
  }
  return JSON.stringify(payload);
}

export function createCommandStatusProvider(
  config: Extract<StatusLineProviderConfig, { type: "command" }>,
  projectRoot: string,
  id: string
): StatusProvider {
  const timeoutMs = resolveTimeout(config.timeoutMs);
  const cwd = resolveCwd(config.cwd, projectRoot);

  return {
    id,
    color: config.color,
    newLine: config.newLine,
    maxLength: config.maxLength,
    fetch: (context: StatusProviderContext) =>
      new Promise<string>((resolve) => {
        const { signal } = context;
        if (signal.aborted) {
          resolve("");
          return;
        }
        const isWindows = process.platform === "win32";
        const wantsInput = config.stdin === "claude";
        const child = spawn(config.command, {
          cwd,
          shell: isWindows ? true : "/bin/sh",
          windowsHide: true,
          stdio: [wantsInput ? "pipe" : "ignore", "pipe", "pipe"],
        });
        if (wantsInput) {
          child.stdin?.on("error", () => undefined);
          child.stdin?.end(claudeStatusPayload(context));
        }

        let stdout = "";
        let stdoutBytes = 0;
        let settled = false;
        const finish = (value: string): void => {
          if (settled) {
            return;
          }
          settled = true;
          cleanup();
          if (!child.killed) {
            child.kill();
          }
          resolve(value);
        };

        const onAbort = (): void => finish("");
        signal.addEventListener("abort", onAbort, { once: true });

        const timer = setTimeout(() => finish(""), timeoutMs);

        const cleanup = (): void => {
          clearTimeout(timer);
          signal.removeEventListener("abort", onAbort);
        };

        child.stdout?.on("data", (chunk: Buffer | string) => {
          if (settled) {
            return;
          }
          const text = typeof chunk === "string" ? chunk : chunk.toString("utf8");
          if (stdoutBytes >= MAX_OUTPUT_BYTES) {
            return;
          }
          const remaining = MAX_OUTPUT_BYTES - stdoutBytes;
          const slice = text.length > remaining ? text.slice(0, remaining) : text;
          stdout += slice;
          stdoutBytes += slice.length;
        });
        // Drain stderr to avoid blocking, but ignore content.
        child.stderr?.on("data", () => undefined);
        child.on("error", () => finish(""));
        child.on("close", () => finish(stdout));
      }),
  };
}
