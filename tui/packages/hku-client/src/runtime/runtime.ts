import type { ConnectionManager } from "./connection";
import type { Thread } from "./protocol";
import type { RpcClient } from "./rpc";
import type { ThreadStore } from "./store";

/** The single HKUDS connection this process owns, shared by the UI adapter. */
export type HkuRuntime = {
  rpc: RpcClient;
  store: ThreadStore;
  projectId: string;
  /**
   * The thread the window starts on. `null` means "no session yet": the UI
   * shows the welcome screen and the first prompt lazily creates a thread
   * (the same startup lessweb's own SessionManager uses).
   */
  threadId: string | null;
  /** Threads the entry already listed; avoids a duplicate thread/list RPC. */
  threads?: Thread[];
  /** Present when the entry owns reconnection; the adapter resyncs through it. */
  connection?: ConnectionManager;
  /**
   * `--settings <file>` for this run. The adapter resolves settings through
   * this file for every turn and thread, not just the welcome screen.
   */
  settingsFile?: string;
  /**
   * `--model <id>` for this run. Beats the settings files until the user
   * picks a model through `/model`, which clears it (an explicit UI choice
   * must not be shadowed by a startup flag).
   */
  modelOverride?: string;
  /**
   * A `/model` (or reasoning) pick made before any thread exists. The thread
   * the first prompt lazily creates consumes it once.
   */
  pendingExecution?: {
    connectionId?: string | null;
    model?: string;
    reasoningEffort?: string;
    contextWindow?: number | null;
  };
};

let runtime: HkuRuntime | null = null;

export function setHkuRuntime(value: HkuRuntime): void {
  runtime = value;
}

export function hasHkuRuntime(): boolean {
  return runtime !== null;
}

export function getHkuRuntime(): HkuRuntime {
  if (runtime === null) {
    throw new Error("HKUDS runtime is not configured; start the client through its own entry");
  }
  return runtime;
}
