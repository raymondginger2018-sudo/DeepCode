import type { PromptPermissionMode } from "@deepcode-core-real/index";

/** The persistent base mode plus the Claude-derived fallback. */
export type ExecutionPermissionSettings = {
  permissions: {
    defaultMode?: "allowAll" | "askAll" | "acceptEdits" | "plan";
  };
  claudeMode?: "default" | "accept_edits" | "plan";
};

/**
 * Map the UI's Shift+Tab rung plus the persisted base to the kernel rung.
 *
 * Explicit ``plan``/``accept_edits`` selections win for the turn. Otherwise
 * ``default`` keeps the configured preset: ``allowAll`` maps to full-auto
 * (deny rules and the sensitive-path denylist still apply), ``askAll`` asks on
 * mutations, and the Claude-style values map to their kernel equivalents.
 */
export function resolveExecutionPermissionMode(
  settings: ExecutionPermissionSettings,
  mode: PromptPermissionMode
): string {
  if (mode === "plan") return "plan";
  if (mode === "accept_edits") return "accept_edits";
  switch (settings.permissions?.defaultMode) {
    // An explicit DEEPCODE preset always wins over the Claude-derived mode:
    // `allowAll` is the permissive default and must not be tightened by a
    // `.claude/settings.json` claudeMode.
    case "allowAll":
      return "full_auto";
    case "acceptEdits":
      return "accept_edits";
    case "plan":
      return "plan";
    case "askAll":
      return "default";
    case undefined:
      return settings.claudeMode ?? "full_auto";
    default:
      return "full_auto";
  }
}
