import * as fs from "fs";
import type {
  McpServerStatus,
  ResolvedDeepcodingSettings,
  SessionEntry,
  SessionMessage,
} from "@vegamo/deepcode-core";
import { BUILTIN_SLASH_COMMANDS } from "./core/slash-commands";
import { buildContextReport, buildCostReport, type SessionInfoSettings } from "./session-info";

/**
 * Read-only reports for the Claude-compatible `/help`, `/status` and
 * `/doctor` commands. They are pure builders so the panels stay a one-line
 * render and the content can be tested without a terminal.
 */

function formatCount(value: number): string {
  return Math.max(0, Math.round(value)).toLocaleString("en-US");
}

function mcpSummary(statuses: McpServerStatus[]): string {
  if (statuses.length === 0) {
    return "none configured";
  }
  const counts = new Map<string, number>();
  for (const status of statuses) {
    counts.set(status.status, (counts.get(status.status) ?? 0) + 1);
  }
  const parts = [...counts.entries()]
    .sort(([left], [right]) => left.localeCompare(right))
    .map(([state, count]) => `${state} ${count}`);
  return `${statuses.length} server${statuses.length === 1 ? "" : "s"} (${parts.join(" · ")})`;
}

export function buildHelpReport(): string[] {
  const width = Math.max(...BUILTIN_SLASH_COMMANDS.map((item) => item.label.length));
  return [
    "Built-in commands",
    ...BUILTIN_SLASH_COMMANDS.map(
      (item) => `  ${item.label.padEnd(width)}  ${item.description}`
    ),
    "",
    "Skills and .claude/commands prompts appear as you type / in the input.",
    "Sub-views close with Esc. /plan switches the input to Plan Mode.",
    "Ctrl+B moves a running shell command to the background.",
  ];
}

export function buildStatusReport(input: {
  entry: SessionEntry | null;
  sessionId: string | null;
  projectRoot: string;
  settings: SessionInfoSettings;
  messages: SessionMessage[];
  mcpStatuses: McpServerStatus[];
}): string[] {
  const { entry, sessionId, projectRoot, settings, messages, mcpStatuses } = input;
  const lines = [
    `Session: ${sessionId ?? "none"}`,
    `Workspace: ${projectRoot}`,
    `Model: ${settings.model.trim() || "unknown"}${
      settings.thinkingEnabled ? ` · thinking ${settings.reasoningEffort}` : ""
    }`,
    `Permission mode: ${entry?.permissionMode ?? "default"}`,
    `Status: ${entry?.status ?? "idle"}`,
    `MCP: ${mcpSummary(mcpStatuses)}`,
  ];
  if (!entry) {
    lines.push("", "No active conversation.");
    return lines;
  }
  const activeTokens = typeof entry.activeTokens === "number" ? entry.activeTokens : 0;
  if (activeTokens > 0) {
    lines.push(`Active context tokens: ${formatCount(activeTokens)}`);
  }
  lines.push("", ...buildContextReport({ entry, settings, messages }), "", ...buildCostReport(entry));
  return lines;
}

export function buildDoctorReport(input: {
  nodeVersion: string;
  platform: string;
  arch: string;
  projectRoot: string;
  projectTrusted: boolean;
  settingsPath: string;
  sessionId: string | null;
  settings: SessionInfoSettings;
  skillCount: number;
  mcpStatuses: McpServerStatus[];
}): string[] {
  const {
    nodeVersion,
    platform,
    arch,
    projectRoot,
    projectTrusted,
    settingsPath,
    sessionId,
    settings,
    skillCount,
    mcpStatuses,
  } = input;

  const readable = (path: string): string => {
    try {
      fs.accessSync(path, fs.constants.R_OK);
      return "readable";
    } catch {
      return "missing";
    }
  };
  const writable = (path: string): string => {
    try {
      fs.accessSync(path, fs.constants.W_OK);
      return "writable";
    } catch {
      return "not writable";
    }
  };

  const issues: string[] = [];
  const workspaceState = writable(projectRoot);
  const settingsState = readable(settingsPath);
  if (workspaceState !== "writable") {
    issues.push(`workspace is ${workspaceState}`);
  }
  if (settingsState !== "readable") {
    issues.push(`settings file is ${settingsState} at ${settingsPath}`);
  }
  const failedMcp = mcpStatuses.filter((status) => status.status === "failed");
  if (failedMcp.length > 0) {
    issues.push(`MCP server(s) failed: ${failedMcp.map((status) => status.name).join(", ")}`);
  }

  return [
    `Node: ${nodeVersion} (${platform} ${arch})`,
    `Workspace: ${projectRoot} (${projectTrusted ? "trusted" : "untrusted"}; ${workspaceState})`,
    `Settings: ${settingsPath} (${settingsState})`,
    `Model: ${settings.model.trim() || "unknown"}`,
    `Session: ${sessionId ?? "none"}`,
    `Skills: ${skillCount} discovered`,
    `MCP: ${mcpSummary(mcpStatuses)}`,
    "",
    issues.length === 0 ? "All checks passed." : `Warnings (${issues.length}):`,
    ...issues.map((issue) => `  · ${issue}`),
  ];
}

/** `/config`: the resolved settings with secrets deliberately omitted. */
export function buildConfigReport(settings: ResolvedDeepcodingSettings): string[] {
  const permissions = settings.permissions;
  const mcpServers = Object.entries(settings.mcpServers ?? {});
  const envKeys = Object.keys(settings.env).sort();
  return [
    "Secret values are never shown; edit the settings file to change them.",
    "",
    "# Model",
    `  provider: ${settings.provider?.trim() || "default"}`,
    `  model: ${settings.model.trim() || "unknown"}`,
    `  thinking: ${settings.thinkingEnabled ? `on (${settings.reasoningEffort})` : "off"}`,
    `  context window: ${formatCount(settings.contextWindow)} tokens`,
    `  auto-compact window: ${formatCount(settings.autoCompactWindow)} tokens`,
    `  retain ratio: ${settings.retainRatio ?? "default"}${settings.retainTokens ? ` · retain tokens: ${formatCount(settings.retainTokens)}` : ""}`,
    ...(settings.temperature !== undefined ? [`  temperature: ${settings.temperature}`] : []),
    "",
    "# Permissions",
    `  default mode: ${permissions.defaultMode}`,
    ...(settings.claudeMode ? [`  inherited Claude mode: ${settings.claudeMode}`] : []),
    `  allow rules: ${permissions.allow.length} · ask rules: ${permissions.ask.length} · deny rules: ${permissions.deny.length}`,
    ...(permissions.addWorkingDirs.length > 0
      ? [`  extra writable dirs: ${permissions.addWorkingDirs.join(", ")}`]
      : []),
    "",
    "# MCP",
    ...(mcpServers.length === 0
      ? ["  none configured"]
      : mcpServers.map(([name, server]) => `  ${name}: ${server.command} ${(server.args ?? []).join(" ")}`.trimEnd())),
    "",
    "# Environment (names only)",
    ...(envKeys.length === 0 ? ["  none"] : envKeys.map((key) => `  ${key}`)),
    "",
    "# Status line",
    `  ${settings.statusline.enabled ? "enabled" : "disabled"} · refresh ${settings.statusline.refreshMs}ms · ${settings.statusline.providers.length} provider(s)`,
  ];
}

/** `/statusline`: the resolved status line configuration. */
export function buildStatuslineReport(settings: ResolvedDeepcodingSettings): string[] {
  const statusline = settings.statusline;
  const lines = [
    `Status line: ${statusline.enabled ? "enabled" : "disabled"}`,
    `Refresh: ${statusline.refreshMs}ms`,
    `Separator: ${JSON.stringify(statusline.separator)}`,
    `Providers: ${statusline.providers.length}`,
  ];
  if (statusline.providers.length === 0) {
    lines.push("  none configured");
  }
  statusline.providers.forEach((provider, index) => {
    const id = provider.id ? `${provider.id} ` : "";
    const color = provider.color ? ` · color ${provider.color}` : "";
    const timeout = provider.timeoutMs ? ` · timeout ${provider.timeoutMs}ms` : "";
    if (provider.type === "command") {
      lines.push(`  ${index + 1}. command ${id}${provider.command}${timeout}${color}`);
      if (provider.stdin === "claude") lines.push("     stdin: Claude statusLine JSON payload");
    } else {
      lines.push(`  ${index + 1}. module ${id}${provider.path}${timeout}${color}`);
    }
  });
  lines.push("", 'Set these under the "statusline" key in the settings file.');
  return lines;
}
