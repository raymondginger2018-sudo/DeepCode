/**
 * The alias target for `@vegamo/deepcode-core` when building the HKUDS
 * client.
 *
 * Runtime values are either the real pure helpers (diff preview, history,
 * slash commands via subpaths, permission settings) or the HKUDS-backed
 * replacements below. Types are re-exported from the real package so the
 * UI's expectations can never drift from a hand-written copy.
 */
export { SessionManager } from "./session-manager";
export type {
  AgentDefinitionInfo,
  AgentInventory,
  AgentRunAgent,
  AgentRunInfo,
  BackgroundShellInfo,
  HookInfo,
  HookInventory,
  MemoryFileInfo,
  MemorySnapshot,
  ProviderConnectionInfo,
  ProviderLoginState,
  SandboxStatusInfo,
  TaskBoardItem,
  TaskBoardSnapshot,
  WorkflowRunSnapshot,
  WorkflowStepSnapshot,
} from "./session-manager";
export { createOpenAIClientFactory } from "./openai-shim";

/**
 * The HKUDS kernel has the full permission ladder (``default``,
 * ``accept_edits``, ``plan``), so Shift+Tab can cycle modes instead of just
 * toggling Plan Mode.
 */
export const supportsPromptPermissionModes = true;
export {
  kernelModelDefaultsPatch,
  resolveCurrentSettings,
  writeModelConfigSelection,
  writeReasoningSummarySelection,
} from "./settings";

export {
  getDefaultSettingsTarget,
  getProjectSettingsPath,
  getUserSettingsPath,
  writeThemeSelection,
  PERMISSION_SCOPES,
} from "@deepcode-core-real/settings";
export {
  getPermissionScopeSelection,
  previewPermissionSettings,
  readPermissionSettingsEdit,
  writePermissionSettingsChanges,
} from "@deepcode-core-real/permission-settings";
export { getDiffDetails, getDiffFilePath, parseLegacyDiffPreview } from "@deepcode-core-real/common/diff-preview";
export {
  HistoryChangedError,
  getHistoryRevision,
  isUserHistoryMessage,
  readHistoryBatch,
} from "@deepcode-core-real/common/message-history";
export { BASH_TIMEOUT_DECREMENT_MS, BASH_TIMEOUT_INCREMENT_MS } from "@deepcode-core-real/common/bash-timeout";

export type {
  AskPermissionRequest,
  AskPermissionScope,
  BashTimeoutAdjustment,
  HistoryBatch,
  HistoryCursor,
  LlmRetryEvent,
  LlmStreamProgress,
  McpServerStatus,
  MessageMeta,
  ModelConfigSelection,
  ModelUsage,
  PermissionDefaultMode,
  PermissionReply,
  PermissionScope,
  PermissionScopeSelection,
  PermissionSettingsChanges,
  PermissionSettingsEdit,
  QueuedMessage,
  ReasoningEffort,
  ReasoningSummaryMode,
  ResolvedDeepcodingSettings,
  ResolvedStatusLineSettings,
  SessionEntry,
  SessionMessage,
  SessionStatus,
  SettingsTarget,
  SkillInfo,
  StatusLineProviderConfig,
  UndoTarget,
  UserPromptContent,
  UserToolPermission,
} from "@deepcode-core-real/index";
