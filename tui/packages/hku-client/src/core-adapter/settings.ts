import type {
  ModelConfigSelection,
  ReasoningSummaryMode,
  ResolvedDeepcodingSettings,
  SettingsTarget,
} from "@deepcode-core-real/settings";
import {
  getDefaultSettingsTarget,
  resolveCurrentSettings as realResolveCurrentSettings,
  writeModelConfigSelection as realWriteModelConfigSelection,
  writeReasoningSummarySelection as realWriteReasoningSummarySelection,
} from "@deepcode-core-real/settings";

import { getHkuRuntime, hasHkuRuntime } from "../runtime/runtime";

/**
 * The settings file stays the UI's source of truth (the same JSON lessweb
 * and the Desktop read), but model changes must also reach the HKUDS kernel —
 * both the defaults new threads start from and the active thread's next Turn.
 */

/** Kernel ``agents.defaults`` fields for a picker selection. */
export function kernelModelDefaultsPatch(
  selection: ModelConfigSelection,
): { agents: { defaults: Record<string, unknown> } } {
  const defaults: Record<string, unknown> = {
    model: selection.model,
    // "none" is the kernel's canonical spelling for thinking disabled.
    reasoningEffort: selection.thinkingEnabled ? selection.reasoningEffort : "none",
  };
  // The kernel resolves `connection` before `provider`; the picker's provider
  // field is a connection id, so mirror it there without rewriting `provider`.
  if (selection.provider) {
    defaults.connection = selection.provider;
  }
  return { agents: { defaults } };
}

export function resolveCurrentSettings(
  projectRoot: string = process.cwd(),
  settingsFile?: string,
): ResolvedDeepcodingSettings {
  return realResolveCurrentSettings(projectRoot, settingsFile);
}

export function writeModelConfigSelection(
  selection: ModelConfigSelection,
  current: ModelConfigSelection = resolveCurrentSettings(),
  projectRoot: string = process.cwd(),
  target: SettingsTarget = getDefaultSettingsTarget(projectRoot),
): { changed: boolean; settings: unknown } {
  const result = realWriteModelConfigSelection(selection, current, projectRoot, target);
  if (hasHkuRuntime()) {
    const runtime = getHkuRuntime();
    const threadId = runtime.threadId;
    const reasoningEffort = selection.thinkingEnabled ? selection.reasoningEffort : "none";
    // Mirror the picker's scope into the kernel config so a later CLI/Desktop
    // launch starts on the same default. Project scope needs a trusted
    // project; a rejected write is best-effort because the per-thread update
    // below still governs the conversation that is already open.
    const scope = target === "project" ? "project" : "user";
    if (scope === "user" || runtime.projectId) {
      void runtime.rpc
        .request("settings/update", {
          patch: kernelModelDefaultsPatch(selection),
          scope,
          ...(scope === "project" ? { projectId: runtime.projectId } : {}),
        })
        .catch(() => undefined);
    }
    if (threadId) {
      const thread = runtime.store.thread(threadId);
      void runtime.rpc
        .request("thread/execution/update", {
          threadId,
          connectionId: selection.provider ?? thread.connectionId ?? null,
          model: selection.model,
          reasoningEffort,
          contextWindow: thread.contextWindow ?? null,
        })
        .catch(() => undefined);
    } else {
      // No session yet (fresh window): remember the pick so the thread the
      // first prompt creates starts on it instead of the pre-picker default.
      runtime.pendingExecution = {
        connectionId: selection.provider ?? null,
        model: selection.model,
        reasoningEffort,
        contextWindow: null,
      };
    }
  }
  return result;
}

export function writeReasoningSummarySelection(
  selection: ReasoningSummaryMode,
  projectRoot: string = process.cwd(),
  target: SettingsTarget = getDefaultSettingsTarget(projectRoot),
): { changed: boolean; settings: unknown } {
  return realWriteReasoningSummarySelection(selection, projectRoot, target);
}
