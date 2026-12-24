export * from "@vegamo/deepcode-core/common/slash-commands";

import type { SlashCommandKind } from "@vegamo/deepcode-core/common/slash-commands";

export function isBusyCommandAllowed(kind: SlashCommandKind): boolean {
  // Read-only reports can be opened while a turn is streaming.
  return [
    "help",
    "status",
    "doctor",
    "copy",
    "cost",
    "context",
    "export",
    "model",
    "output-style",
    "plugin",
    "theme",
    "add-dir",
    "vim",
    "experimental",
    "permissions",
    "raw",
    "skills",
    "mcp",
    "tasks",
    "workflows",
    "agents",
    "hooks",
    "memory",
    "config",
    "statusline",
    "undo",
    "exit",
  ].includes(kind);
}
