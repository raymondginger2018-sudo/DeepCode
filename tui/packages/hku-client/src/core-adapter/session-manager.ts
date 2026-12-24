import { randomUUID } from "node:crypto";
import path from "node:path";

import type {
  BashTimeoutAdjustment,
  LlmStreamProgress,
  McpServerStatus,
  MessageMeta,
  ModelCatalogEntry,
  PromptContent,
  PromptPermissionMode,
  QueuedMessage,
  SessionEntry,
  SessionHistoryCursor,
  SessionManagerOptions,
  SessionMessage,
  SessionProcessEntry,
  SkillInfo,
  UndoTarget,
  UserPromptContent,
} from "@deepcode-core-real/index";

import {
  approvalToRequest,
  decisionForApproval,
  inferApprovalScopes,
  isNetworkTool,
  isShellTool,
  shellScopeKeys,
} from "../runtime/map";
import { mapMcpRuntimeState } from "./mcp-status";
import { resolveExecutionPermissionMode } from "./permission-mode";
import { resolveCurrentSettings } from "./settings";
import { estimateStreamTokens } from "./stream-tokens";
import type { Approval, EventPayload, Thread, Turn, TurnSnapshot } from "../runtime/protocol";
import { replayThreadEvents } from "../runtime/replay";
import { getHkuRuntime, type HkuRuntime } from "../runtime/runtime";
import type { PlanState, ThreadStore } from "../runtime/store";

const TERMINAL_TURN = new Set(["completed", "failed", "interrupted"]);

/** Normalize an abort signal reason to an AbortError for the UI's catch path. */
function createAbortError(signal?: AbortSignal): Error {
  const reason = signal?.reason;
  if (reason instanceof Error && reason.name === "AbortError") return reason;
  const error = new Error("The operation was aborted.");
  error.name = "AbortError";
  return error;
}

/** Prompt/resource details shared by the MCP panel and the classic TUI. */
export type McpPromptArgumentInfo = {
  name: string;
  description?: string;
  required: boolean;
};

export type McpPromptInfo = {
  name: string;
  description?: string;
  arguments: McpPromptArgumentInfo[];
};

export type McpResourceInfo = {
  uri: string;
  name?: string;
  description?: string;
  mimeType?: string;
};

export type McpDescribeSnapshot = {
  serverId: string;
  name: string;
  ok: boolean;
  prompts: McpPromptInfo[];
  resources: McpResourceInfo[];
  truncated: boolean;
  error?: string;
};

/** Live command-sandbox health, as reported by the kernel `sandbox/status` RPC. */
export type SandboxStatusInfo = {
  state: "ok" | "limited" | "degraded" | "off";
  enabled: boolean;
  backend: string;
  backendDescription: string;
  writeFence: boolean;
  strictWriteFence: boolean;
  detail: string;
};

export type McpPromptSnapshot = {
  serverId: string;
  name: string;
  prompt: string;
  ok: boolean;
  description?: string;
  messages: Array<{ role: string; content: Record<string, unknown> }>;
  error?: string;
};

export type McpResourceSnapshot = {
  serverId: string;
  name: string;
  uri: string;
  ok: boolean;
  contents: Array<Record<string, unknown>>;
  error?: string;
};

/** One hook handler as written to ``hooks.json``. */
export type HookHandlerInput = {
  type?: "command" | "prompt" | "agent";
  command?: string;
  prompt?: string;
  timeout?: number;
  async?: boolean;
  priority?: number;
  statusMessage?: string;
};

/** Kernel plugin inventory used by ``/plugin`` (Claude Code compatible). */
export type KernelPluginComponent = {
  kind: string;
  status: string;
  resource?: string;
  itemCount?: number;
};

export type KernelPluginInfo = {
  id: string;
  name: string;
  version?: string;
  description: string;
  status: string;
  enabled: boolean;
  path: string;
  schema?: string;
  components: KernelPluginComponent[];
};

export type KernelMarketplacePlugin = {
  name: string;
  description: string;
  version?: string;
  source: string;
  path?: string;
  error?: string;
};

export type KernelPluginMarketplace = {
  name: string;
  path: string;
  owner?: string;
  plugins: KernelMarketplacePlugin[];
  diagnostics: string[];
  error?: string;
};

/** One workspace task-board entry (``/tasks``). */
/** One configured LLM route, as shown by `/login`. */
export type ProviderConnectionInfo = {
  id: string;
  label: string;
  auth: string;
  enabled: boolean;
  configured: boolean;
  accountId: string;
};

/** Live state of an OAuth provider login flow. */
export type ProviderLoginState = {
  flowId: string;
  connectionId: string;
  provider: string;
  status: string;
  authorizationUrl: string | null;
  expiresInSeconds: number;
  error: string | null;
  accountId: string;
};

export type TaskBoardItem = {
  id: string;
  subject: string;
  description: string;
  activeForm: string;
  status: string;
  owner: string;
  blocks: string[];
  blockedBy: string[];
};

export type TaskBoardSnapshot = {
  tasks: TaskBoardItem[];
  path: string;
};

/** A command promoted to the background by Ctrl+B. */
export type BackgroundShellInfo = {
  id: string;
  command: string;
  status: string;
  running: boolean;
  exitCode: number | null;
  pid: number | null;
  logPath: string;
};

export type AgentDefinitionInfo = {
  name: string;
  description: string;
  tools: string[] | null;
  model?: string;
  effort?: string;
  permissionMode?: string;
  maxTurns?: number;
  isolation: string;
  path: string;
  broken?: string;
};

export type AgentRunAgent = {
  agentId: string;
  task: string;
  status: string;
  backend: string;
  model?: string;
  result?: string;
  completedTurns: number;
  updatedAt: string;
};

export type AgentRunInfo = {
  runId: string;
  createdAt: string;
  updatedAt: string;
  live: boolean;
  agents: AgentRunAgent[];
};

export type AgentInventory = {
  definitions: AgentDefinitionInfo[];
  runs: AgentRunInfo[];
};

export type HookInfo = {
  eventName: string;
  matcher?: string;
  command: string;
  timeoutSeconds: number;
  source: string;
  sourcePath?: string;
  statusMessage?: string;
  /** Matcher-group index inside its event array — for ``hooks/remove``. */
  groupIndex: number;
};

export type HookInventory = {
  hooks: HookInfo[];
  warnings: string[];
  truncated: boolean;
  projectHooks: {
    digest: string;
    approvedDigest: string;
    status: string;
  };
};

export type MemoryFileInfo = {
  name: string;
  size: number;
};

export type MemorySnapshot = {
  index: string;
  files: MemoryFileInfo[];
  path: string;
};

export type WorkflowStepSnapshot = {
  id: string;
  output: string;
  text: string;
  data?: unknown;
};

/** One persisted deterministic-workflow run (``/workflows``). */
export type WorkflowRunSnapshot = {
  runId: string;
  name: string;
  status: string;
  startedAt: string;
  updatedAt: string;
  inputs: Record<string, unknown>;
  outputs: Record<string, unknown>;
  steps: WorkflowStepSnapshot[];
  error: string | null;
  path: string;
};

function asRecord(value: unknown): Record<string, unknown> {
  return value && typeof value === "object" && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : {};
}

function asString(value: unknown, fallback = ""): string {
  return typeof value === "string" ? value : fallback;
}

function asStringArray(value: unknown): string[] {
  return Array.isArray(value) ? value.filter((item): item is string => typeof item === "string") : [];
}

function mapHookInventory(result: Record<string, unknown>): HookInventory {
  const hooks = Array.isArray(result["hooks"]) ? result["hooks"] : [];
  const approval = asRecord(result["projectHooks"]);
  return {
    hooks: hooks.map((raw) => {
      const hook = asRecord(raw);
      return {
        eventName: asString(hook["eventName"]),
        ...(typeof hook["matcher"] === "string" ? { matcher: hook["matcher"] } : {}),
        command: asString(hook["command"]),
        timeoutSeconds: typeof hook["timeoutSeconds"] === "number" ? hook["timeoutSeconds"] : 0,
        source: asString(hook["source"]),
        ...(typeof hook["sourcePath"] === "string" ? { sourcePath: hook["sourcePath"] } : {}),
        ...(typeof hook["statusMessage"] === "string" ? { statusMessage: hook["statusMessage"] } : {}),
        groupIndex: typeof hook["groupIndex"] === "number" ? hook["groupIndex"] : 0,
      };
    }),
    warnings: asStringArray(result["warnings"]),
    truncated: result["truncated"] === true,
    projectHooks: {
      digest: asString(approval["digest"]),
      approvedDigest: asString(approval["approvedDigest"]),
      status: asString(approval["status"]),
    },
  };
}

function mapProviderLoginState(result: Record<string, unknown>): ProviderLoginState {
  return {
    flowId: asString(result["flowId"]),
    connectionId: asString(result["connectionId"]),
    provider: asString(result["provider"]),
    status: asString(result["status"]),
    authorizationUrl:
      typeof result["authorizationUrl"] === "string" ? result["authorizationUrl"] : null,
    expiresInSeconds:
      typeof result["expiresInSeconds"] === "number" ? result["expiresInSeconds"] : 0,
    error: typeof result["error"] === "string" ? result["error"] : null,
    accountId: asString(result["accountId"]),
  };
}

function mapKernelPlugins(value: unknown): KernelPluginInfo[] {
  if (!Array.isArray(value)) return [];
  return value.flatMap((item): KernelPluginInfo[] => {
    if (!item || typeof item !== "object") return [];
    const raw = item as Record<string, unknown>;
    const name = typeof raw["name"] === "string" ? raw["name"] : "";
    if (!name) return [];
    const components = Array.isArray(raw["components"])
      ? raw["components"].flatMap((entry): KernelPluginComponent[] => {
          if (!entry || typeof entry !== "object") return [];
          const component = entry as Record<string, unknown>;
          return [
            {
              kind: String(component["kind"] ?? ""),
              status: String(component["status"] ?? ""),
              ...(typeof component["resource"] === "string"
                ? { resource: component["resource"] }
                : {}),
              ...(typeof component["itemCount"] === "number"
                ? { itemCount: component["itemCount"] }
                : {}),
            },
          ];
        })
      : [];
    return [
      {
        id: String(raw["id"] ?? name),
        name,
        ...(typeof raw["version"] === "string" && raw["version"]
          ? { version: raw["version"] }
          : {}),
        description: typeof raw["description"] === "string" ? raw["description"] : "",
        status: String(raw["status"] ?? "unknown"),
        enabled: raw["enabled"] !== false,
        path: typeof raw["path"] === "string" ? raw["path"] : "",
        ...(typeof raw["schema"] === "string" && raw["schema"]
          ? { schema: raw["schema"] }
          : {}),
        components,
      },
    ];
  });
}

function mapKernelMarketplaces(value: unknown): KernelPluginMarketplace[] {
  if (!Array.isArray(value)) return [];
  return value.flatMap((item): KernelPluginMarketplace[] => {
    if (!item || typeof item !== "object") return [];
    const raw = item as Record<string, unknown>;
    const name = typeof raw["name"] === "string" ? raw["name"] : "";
    if (!name) return [];
    const plugins = Array.isArray(raw["plugins"])
      ? raw["plugins"].flatMap((entry): KernelMarketplacePlugin[] => {
          if (!entry || typeof entry !== "object") return [];
          const plugin = entry as Record<string, unknown>;
          const pluginName =
            typeof plugin["name"] === "string" ? plugin["name"] : "";
          if (!pluginName) return [];
          return [
            {
              name: pluginName,
              description:
                typeof plugin["description"] === "string"
                  ? plugin["description"]
                  : "",
              ...(typeof plugin["version"] === "string" && plugin["version"]
                ? { version: plugin["version"] }
                : {}),
              source: typeof plugin["source"] === "string" ? plugin["source"] : "",
              ...(typeof plugin["path"] === "string" && plugin["path"]
                ? { path: plugin["path"] }
                : {}),
              ...(typeof plugin["error"] === "string" && plugin["error"]
                ? { error: plugin["error"] }
                : {}),
            },
          ];
        })
      : [];
    return [
      {
        name,
        path: typeof raw["path"] === "string" ? raw["path"] : "",
        ...(typeof raw["owner"] === "string" && raw["owner"]
          ? { owner: raw["owner"] }
          : {}),
        plugins,
        diagnostics: Array.isArray(raw["diagnostics"])
          ? raw["diagnostics"].filter(
              (entry): entry is string => typeof entry === "string"
            )
          : [],
        ...(typeof raw["error"] === "string" && raw["error"]
          ? { error: raw["error"] }
          : {}),
      },
    ];
  });
}

/**
 * The UI submits answers through the normal prompt path; recover the free-text
 * answer from the "answer:" line that formatAskUserQuestionAnswers emits.
 */
function extractUserInputAnswer(text: string): string {
  const match = /answer:\s*([\s\S]*)$/.exec(text.trim());
  return (match?.[1] ?? text).trim();
}

/** Resolve the prompt's Shift+Tab mode, preserving legacy planMode-only callers. */
function resolvePromptPermissionMode(
  content: Pick<UserPromptContent, "planMode" | "permissionMode">
): PromptPermissionMode {
  return content.permissionMode ?? (content.planMode ? "plan" : "default");
}

/**
 * The UI's SessionManager, backed by HKUDS threads/turns instead of a local
 * agent loop. One process owns many threads from `thread/list`; the active
 * one receives the transcript callbacks.
 */
export class SessionManager {
  private readonly options: SessionManagerOptions;
  private readonly runtime: HkuRuntime;
  private readonly store: ThreadStore;
  private readonly unsubscribers: Array<() => void> = [];
  private readonly runtimeListeners = new Set<() => void>();
  private readonly emitted = new Set<string>();
  private readonly waiters = new Map<string, { threadId: string; resolvers: Set<() => void> }>();
  private readonly queued: QueuedMessage[] = [];
  private readonly threads = new Map<string, Thread>();
  private readonly hydrated = new Set<string>();
  private readonly skillIds = new Map<string, string>();
  /** In-flight history hydration, shared by concurrent prepareSession callers. */
  private readonly preparing = new Map<string, Promise<void>>();
  /** In-flight first-thread creation, shared by concurrent first prompts. */
  private createThreadPromise: Promise<string> | null = null;
  /** Shift+Tab selection for the latest prompt of each thread. */
  private readonly promptPermissionModes = new Map<string, PromptPermissionMode>();
  /** Whether the latest prompt for a thread ran in plan mode. */
  private readonly promptPlanMode = new Map<string, boolean>();
  /** Plan checklist rendered as a proposed plan for the mode chooser. */
  private readonly planReplies = new Map<string, { turnId: string; text: string }>();
  /** Questions the agent's request_user_input tool is waiting on, per thread. */
  private readonly pendingUserInputs = new Map<
    string,
    { requestId: string; question: string; options: string[]; messageId: string }
  >();
  /**
   * Server turn id behind each queued message, so edits/cancels can reach it.
   * `cancelled` marks a row removed or superseded while `turn/enqueue` was in
   * flight; when that RPC resolves we interrupt the Turn it created.
   */
  private readonly queuedTurns = new Map<
    string,
    { turnId?: string; started: boolean; cancelled: boolean }
  >();
  /** Live bash processes per thread, mirrored from process.* notifications. */
  private readonly liveProcesses = new Map<string, Map<string, SessionProcessEntry>>();
  private activeSessionId: string | null;
  private mcpStatuses: McpServerStatus[] = [];
  private streamStartedAt = "";
  private lastProgressAt = 0;
  /** Coalescing window for store-driven UI emissions (20 Hz, the server cadence). */
  private static readonly EMIT_INTERVAL_MS = 50;
  /** Pending coalesced emission; null when none is scheduled. */
  private emitTimer: ReturnType<typeof setTimeout> | null = null;

  constructor(options: SessionManagerOptions) {
    this.options = options;
    this.runtime = getHkuRuntime();
    this.store = this.runtime.store;
    this.activeSessionId = this.runtime.threadId;
    // A window may start without a session (lessweb parity): the welcome
    // screen renders and `handleUserPrompt` creates the thread on first use.
    if (this.runtime.threadId) {
      this.threads.set(this.runtime.threadId, this.store.thread(this.runtime.threadId));
    }

    this.unsubscribers.push(
      this.store.subscribe(() => {
        this.scheduleEmissions();
      })
    );
    this.unsubscribers.push(this.runtime.rpc.onNotification((method, params) => this.onNotification(method, params)));
    const connection = this.runtime.connection;
    if (connection) {
      this.unsubscribers.push(
        connection.onReconnected(() => {
          void this.resyncAfterReconnect();
        })
      );
    }

    // The entry already listed threads to pick the resumed one; seeding from
    // that list avoids a duplicate (and slow) thread/list RPC at mount.
    const initialThreads = this.runtime.threads ?? [];
    for (const thread of initialThreads) {
      this.threads.set(thread.id, thread);
    }

    // The callbacks close over App's `sessionManager` binding, which is not
    // assigned until useMemo returns; the first emission (and the store seed
    // notifications) must wait for that.
    queueMicrotask(() => {
      this.store.seedThreads(initialThreads);
      this.emitMessages();
      this.emitEntries();
    });
    if (initialThreads.length === 0) {
      void this.refreshThreads();
    }
  }

  // -- identity / runtime ---------------------------------------------------

  /**
   * The settings this window runs with. `--settings <file>` is resolved once
   * at entry and carried on the runtime so every turn, thread, and model
   * listing reads the same file the welcome screen and `/model` picker show.
   */
  private currentSettings() {
    return resolveCurrentSettings(this.options.projectRoot, this.runtime.settingsFile);
  }

  /**
   * Drop a `--model <id>` startup override. Called when the user picks a
   * model through `/model`: that explicit, persisted choice must win over
   * the flag from then on.
   */
  clearModelOverride(): void {
    this.runtime.modelOverride = undefined;
  }

  /**
   * Model and permission knobs for one turn. Sending them per turn makes a
   * `/model` or `/permissions` change take effect on the next prompt without
   * restarting the thread.
   */
  private executionParams(mode: PromptPermissionMode): {
    connectionId?: string;
    model: string;
    reasoningEffort: string;
    permissionMode: string;
  } {
    const settings = this.currentSettings();
    // Explicit Shift+Tab rungs map straight onto the kernel ladder; the
    // resting `default` rung keeps the persisted base (allowAll → full_auto,
    // askAll → ask, acceptEdits/plan → their kernel rungs).
    const permissionMode = resolveExecutionPermissionMode(settings, mode);
    return {
      ...(settings.provider ? { connectionId: settings.provider } : {}),
      model: this.runtime.modelOverride ?? settings.model,
      reasoningEffort: settings.thinkingEnabled ? settings.reasoningEffort : "none",
      permissionMode,
    };
  }

  /** Render a kernel plan checklist as the lessweb proposed-plan block. */
  private planText(plan: PlanState): string {
    const mark = (status: string): string => (status === "completed" ? "x" : status === "in_progress" ? "~" : " ");
    const lines = ["<proposed_plan>", "# Plan"];
    if (plan.explanation) lines.push("", plan.explanation);
    for (const step of plan.steps) lines.push(`- [${mark(step.status)}] ${step.step}`);
    lines.push("</proposed_plan>");
    return lines.join("\n");
  }

  private finalizePlan(threadId: string | null, turnId: string): void {
    if (!threadId || this.promptPlanMode.get(threadId) !== true) return;
    const plan = this.store.plan(threadId);
    if (!plan || plan.turnId !== turnId || plan.steps.length === 0) return;
    this.planReplies.set(threadId, { turnId, text: this.planText(plan) });
  }

  /**
   * The thread's live `update_plan` checklist, or null when there is none.
   *
   * The kernel persists plans as `turn.plan.updated` events, never as
   * transcript items, so this is the only way the UI can show them. A plan
   * belongs to the turn that produced it: once a newer turn starts, the old
   * checklist is history, not status, until the agent updates it again.
   */
  getLivePlan(sessionId: string): PlanState | null {
    if (!this.threads.has(sessionId)) return null;
    const plan = this.store.plan(sessionId);
    if (!plan || plan.steps.length === 0) return null;
    const latestTurnId = this.store.latestTurn(sessionId)?.id ?? null;
    if (latestTurnId !== null && plan.turnId !== latestTurnId) return null;
    return plan;
  }

  getActiveSessionId(): string | null {
    return this.activeSessionId;
  }

  setActiveSessionId(sessionId: string | null): void {
    if (sessionId !== null && !this.threads.has(sessionId)) {
      // Unknown ids (stale pickers) fall back to the welcome screen rather
      // than producing a thread the server has never heard of.
      sessionId = null;
    }
    this.activeSessionId = sessionId;
    // Keep the shared runtime in step: the settings picker reads
    // `runtime.threadId` to decide whether it can push `thread/execution/update`
    // directly or has to remember the choice for the first Turn's thread.
    this.runtime.threadId = sessionId;
    for (const listener of this.runtimeListeners) listener();
    this.emitEntry();
  }

  subscribeRuntime(listener: () => void): () => void {
    this.runtimeListeners.add(listener);
    return () => this.runtimeListeners.delete(listener);
  }

  isSessionRunning(sessionId: string): boolean {
    if (!this.threads.has(sessionId)) return false;
    if (this.store.approvals(sessionId).length > 0) return false;
    // A turn blocked on a question is waiting for the person, not running.
    if (this.pendingUserInputs.has(sessionId)) return false;
    const turn = this.store.latestTurn(sessionId);
    return Boolean(turn && (turn.status === "running" || turn.status === "queued"));
  }

  getSession(sessionId: string): SessionEntry | null {
    if (!this.threads.has(sessionId) && !this.store.hasThread(sessionId)) return null;
    return this.entryFor(sessionId);
  }

  listSessions(): SessionEntry[] {
    const ids = new Set<string>([...this.threads.keys(), ...this.hydrated]);
    return [...ids].map((id) => this.entryFor(id)).sort((a, b) => b.updateTime.localeCompare(a.updateTime));
  }

  listSessionMessages(sessionId: string): SessionMessage[] {
    return this.store.messages(sessionId);
  }

  readSessionHistoryPage(
    sessionId: string,
    _cursor?: SessionHistoryCursor,
    _pageBytes?: number
  ): { messages: SessionMessage[]; cursor: SessionHistoryCursor | null } | null {
    if (!this.threads.has(sessionId) && !this.store.hasThread(sessionId)) return null;
    return { messages: this.store.messages(sessionId), cursor: null };
  }

  /**
   * Load one thread's history from HKUDS. App awaits this before switching
   * sessions so the synchronous history reads see a populated cache.
   */
  async prepareSession(sessionId: string): Promise<void> {
    if (!this.threads.has(sessionId) || this.hydrated.has(sessionId)) {
      return;
    }
    // Concurrent callers (e.g. a double click or startup + select) must wait
    // for the same hydration instead of returning with an empty cache.
    const inFlight = this.preparing.get(sessionId);
    if (inFlight) return inFlight;
    const promise = this.hydrateSession(sessionId);
    this.preparing.set(sessionId, promise);
    try {
      await promise;
    } finally {
      if (this.preparing.get(sessionId) === promise) this.preparing.delete(sessionId);
    }
  }

  private async hydrateSession(sessionId: string): Promise<void> {
    const listing = await this.runtime.rpc.request<{ turns: Turn[] }>("turn/list", {
      threadId: sessionId,
      limit: 500,
    });
    const turns = [...(listing.turns ?? [])].sort((a, b) => a.ordinal - b.ordinal);
    // Hydrate with bounded parallelism: the old sequential loop cost one
    // stdio round-trip per turn, which dominated resume time on long threads.
    const snapshots: TurnSnapshot[] = [];
    const queue = [...turns];
    const worker = async (): Promise<void> => {
      for (let turn = queue.shift(); turn !== undefined; turn = queue.shift()) {
        try {
          snapshots.push(await this.runtime.rpc.request<TurnSnapshot>("turn/read", { turnId: turn.id }));
        } catch {
          // A pruned turn costs its own items, not the whole history.
        }
      }
    };
    await Promise.all(Array.from({ length: Math.min(8, queue.length) }, () => worker()));
    snapshots.sort((a, b) => a.turn.ordinal - b.turn.ordinal);
    this.store.hydrate(sessionId, snapshots);
    this.hydrated.add(sessionId);
    // Snapshots carry items but not event-only state: usage, the plan, and a
    // pending request_user_input all live in the durable log. `hydrate`
    // resets the cursor to zero, so replay the whole log in order rather
    // than picking usage/plan out of the tail — picking advances the cursor
    // past events (e.g. a pending question) that were never applied.
    await replayThreadEvents(this.runtime.rpc, this.store, sessionId, (event) =>
      this.dispatchReplayedEvent(event),
    ).catch(() => undefined);
    await this.restoreLiveProcesses(sessionId);
    this.emitMessages();
    this.emitEntries();
  }

  /** Seed the process list after a reconnect/resume (stdout history is lost). */
  private async restoreLiveProcesses(sessionId: string): Promise<void> {
    try {
      const result = await this.runtime.rpc.request<{ processes?: unknown[] }>("process/list", { threadId: sessionId });
      const processes = this.liveProcesses.get(sessionId) ?? new Map();
      for (const raw of result.processes ?? []) {
        const info = raw as Record<string, unknown>;
        const pid = String(info["pid"] ?? "");
        if (!pid) continue;
        const entry: SessionProcessEntry = {
          command: String(info["command"] ?? ""),
          startTime: String(info["startTime"] ?? new Date().toISOString()),
          timedOut: info["timedOut"] === true,
        };
        if (typeof info["timeoutMs"] === "number") entry.timeoutMs = info["timeoutMs"];
        if (typeof info["deadlineAt"] === "string") entry.deadlineAt = info["deadlineAt"];
        processes.set(pid, entry);
      }
      if (processes.size > 0) this.liveProcesses.set(sessionId, processes);
    } catch {
      // Older servers may not implement process/list.
    }
  }

  /**
   * Pull durable events the client missed (server overflow, replay warning)
   * and hand them to the store in sequence order.
   */
  async replayThread(sessionId: string): Promise<void> {
    await replayThreadEvents(this.runtime.rpc, this.store, sessionId, (event) =>
      this.dispatchReplayedEvent(event),
    );
    await this.restoreLiveProcesses(sessionId);
    this.emitMessages();
    this.emitEntries();
    for (const listener of this.runtimeListeners) listener();
  }

  /**
   * Replayed events bypass `onNotification`, so the two the UI tracks outside
   * the store are dispatched here: a pending question card/answer slot must be
   * rebuilt, and a resolution must clear it, or the turn waits out the
   * server's 300s answer timeout.
   */
  private dispatchReplayedEvent(event: EventPayload): void {
    if (event.type === "userinput.requested") {
      this.onUserInputRequested(event);
    } else if (event.type === "userinput.resolved") {
      this.onUserInputResolved(event);
    }
  }

  /**
   * A reconnect swapped the transport under a live UI: replay what the durable
   * log kept for every thread we know, then repair the running turn's snapshot.
   * Deltas are live-only, so an interrupted stream is replaced by turn/read.
   */
  private async resyncAfterReconnect(): Promise<void> {
    try {
      await this.refreshThreads();
      const sessionIds = new Set([...this.threads.keys(), ...this.store.threadIds()]);
      // Only replay what can be live right now: the active session, sessions
      // with a non-terminal turn / live process / pending prompt, and queued
      // turns. Replaying every known thread sequentially monopolized the
      // kernel's ordered connection dispatch ahead of the user's next action.
      const liveSessionIds = new Set<string>();
      for (const sessionId of sessionIds) {
        if (this.isLiveSession(sessionId)) liveSessionIds.add(sessionId);
      }
      const active = this.activeSessionId;
      if (active && sessionIds.has(active)) liveSessionIds.add(active);

      // Hydrated sessions we skip are marked stale (removed from `hydrated`)
      // so selecting them lazily re-runs prepareSession from a fresh snapshot.
      for (const sessionId of sessionIds) {
        if (!liveSessionIds.has(sessionId)) this.hydrated.delete(sessionId);
      }

      const ordered = [...liveSessionIds].sort((left, right) => {
        if (left === active) return -1;
        if (right === active) return 1;
        return 0;
      });
      for (const sessionId of ordered) {
        try {
          await this.replayThread(sessionId);
        } catch {
          // A pruned or foreign thread must not stop the others.
        }
        const turn = this.store.latestTurn(sessionId);
        if (turn && !TERMINAL_TURN.has(turn.status)) {
          try {
            const snapshot = await this.runtime.rpc.request<TurnSnapshot>("turn/read", {
              turnId: turn.id,
            });
            this.store.applySnapshot(sessionId, snapshot);
          } catch {
            // The replay above already carried the terminal items.
          }
        }
      }
    } finally {
      // Turns that finished (or vanished) while we were disconnected will not
      // emit another live terminal notification; unblock their waiters even
      // if part of the resync failed.
      this.resolveInactiveWaiters();
      this.emitMessages();
      this.emitEntries();
      for (const listener of this.runtimeListeners) listener();
    }
  }

  /** Whether a session has state that the reconnect replay must repair now. */
  private isLiveSession(sessionId: string): boolean {
    if (this.liveProcesses.get(sessionId)?.size) return true;
    if (this.pendingUserInputs.has(sessionId)) return true;
    if (this.queued.some((entry) => entry.sessionId === sessionId)) return true;
    if (this.store.approvals(sessionId).length > 0) return true;
    const turn = this.store.latestTurn(sessionId);
    return Boolean(turn && !TERMINAL_TURN.has(turn.status));
  }

  /** Resolve waitForTurn waiters whose turn is terminal or no longer active. */
  private resolveInactiveWaiters(): void {
    const activeStatuses = new Set(["queued", "running", "waiting_approval"]);
    for (const [turnId, waiter] of [...this.waiters]) {
      const turn = this.threads.has(waiter.threadId)
        ? this.store.turn(waiter.threadId, turnId)
        : null;
      if (!turn || !activeStatuses.has(turn.status)) {
        this.resolveTurn(turnId);
      }
    }
  }

  // -- prompts --------------------------------------------------------------

  async handleUserPrompt(userPrompt: UserPromptContent, _options: { sessionId?: string } = {}): Promise<void> {
    const sessionId = this.activeSessionId ?? (await this.ensureActiveThread());
    const text = (userPrompt.text ?? "").trim();
    const permissions = userPrompt.permissions ?? [];

    // The asked question is a tool result, not a new turn.
    if (userPrompt.isAnswers === true) {
      const pending = this.pendingUserInputs.get(sessionId);
      if (!pending) throw new Error("There is no pending question to answer.");
      const answer = extractUserInputAnswer(userPrompt.text ?? "");
      await this.runtime.rpc.request("userinput/respond", {
        requestId: pending.requestId,
        answer,
      });
      this.pendingUserInputs.delete(sessionId);
      this.emitEntryFor(sessionId);
      for (const listener of this.runtimeListeners) listener();
      return;
    }

    if (permissions.length > 0) {
      await this.respondPermissions(sessionId, userPrompt);
      const denied = permissions.some((entry) => entry.permission === "deny");
      const sendReply = denied && text.length > 0 && text !== "/continue";
      if (!sendReply) {
        await this.waitForSessionIdle(sessionId);
        return;
      }
    }

    // A deny reply (or any direct caller) can arrive while the prior Turn is
    // still running; never send turn/start over it — wait until it settles so
    // the kernel does not see two active turns on one thread.
    await this.waitForSessionIdle(sessionId);

    const { body, skillIds } = this.promptBody(userPrompt);
    const imageUrls = (userPrompt.imageUrls ?? []).filter(Boolean);
    if (!body && imageUrls.length === 0) return;

    this.maybeAutoTitle(sessionId, body);
    const permissionMode = resolvePromptPermissionMode(userPrompt);
    this.promptPermissionModes.set(sessionId, permissionMode);
    this.promptPlanMode.set(sessionId, permissionMode === "plan");
    if (permissionMode !== "plan") this.planReplies.delete(sessionId);

    const snapshot = await this.runtime.rpc.request<TurnSnapshot>("turn/start", {
      threadId: sessionId,
      prompt: body,
      ...(imageUrls.length > 0 ? { images: imageUrls } : {}),
      messageId: randomUUID(),
      ...(skillIds.length > 0 ? { skills: skillIds } : {}),
      ...this.executionParams(permissionMode),
    });
    await this.waitForTurn(sessionId, snapshot.turn.id);
  }

  /**
   * Prompt text with selected skills mapped to kernel ids. A skill-only prompt
   * still needs a body, so it becomes "Use skills: ..." the same way the
   * direct turn path builds it.
   */
  private promptBody(
    content: Pick<UserPromptContent, "text" | "skills">,
  ): { body: string; skillIds: string[] } {
    const text = (content.text ?? "").trim();
    const skillNames = (content.skills ?? []).map((skill) => skill.name).filter(Boolean);
    const skillIds = skillNames
      .map((name) => this.skillIds.get(name))
      .filter((id): id is string => Boolean(id))
      .slice(0, 8);
    const body = text || (skillNames.length > 0 ? `Use skills: ${skillNames.join(", ")}` : "");
    return { body, skillIds };
  }

  enqueuePrompt(sessionId: string, content: PromptContent): QueuedMessage {
    const threadId = this.threads.has(sessionId) ? sessionId : this.activeSessionId;
    const queued: QueuedMessage = {
      id: randomUUID(),
      sessionId: threadId ?? sessionId,
      submittedAt: new Date().toISOString(),
      content,
    };
    this.queued.push(queued);
    if (threadId) {
      const info = { started: false, cancelled: false };
      this.queuedTurns.set(queued.id, info);
      const permissionMode = resolvePromptPermissionMode(content);
      this.promptPermissionModes.set(threadId, permissionMode);
      this.promptPlanMode.set(threadId, permissionMode === "plan");
      if (permissionMode !== "plan") this.planReplies.delete(threadId);
      this.postQueuedTurn(queued.id, threadId, content, info);
    }
    for (const listener of this.runtimeListeners) listener();
    return queued;
  }

  /** Post one queued prompt; the server runs it after earlier Turns settle. */
  private requestEnqueue(threadId: string, content: PromptContent): Promise<TurnSnapshot> {
    const images = (content.imageUrls ?? []).filter(Boolean);
    const { body, skillIds } = this.promptBody(content);
    if (!body && images.length === 0) {
      return Promise.reject(new Error("The queued prompt is empty."));
    }
    return this.runtime.rpc.request<TurnSnapshot>("turn/enqueue", {
      threadId,
      prompt: body,
      ...(images.length > 0 ? { images } : {}),
      messageId: randomUUID(),
      ...(skillIds.length > 0 ? { skills: skillIds } : {}),
      ...this.executionParams(resolvePromptPermissionMode(content)),
    });
  }

  /**
   * Bind a queued prompt to the Turn the server just created. The row may have
   * been removed or edited while the RPC was in flight; in that case nobody
   * wants the Turn, so interrupt it now that its id is known.
   */
  private postQueuedTurn(
    queueId: string,
    threadId: string,
    content: PromptContent,
    info: { turnId?: string; started: boolean; cancelled: boolean },
  ): void {
    const stillCurrent = (): boolean =>
      !info.cancelled && this.queuedTurns.get(queueId) === info;
    void this.requestEnqueue(threadId, content)
      .then((snapshot) => {
        const turnId = snapshot.turn.id;
        if (!stillCurrent()) {
          void this.runtime.rpc
            .request("turn/interrupt", { threadId, turnId })
            .catch(() => undefined);
          if (this.queuedTurns.get(queueId) === info) this.queuedTurns.delete(queueId);
          return;
        }
        info.turnId = turnId;
      })
      .catch(() => {
        if (this.queuedTurns.get(queueId) !== info) return;
        this.queuedTurns.delete(queueId);
        const index = this.queued.findIndex((entry) => entry.id === queueId);
        if (index >= 0) this.queued.splice(index, 1);
        for (const listener of this.runtimeListeners) listener();
      });
  }

  /**
   * Drop a queued prompt whose server Turn is still queued, not started.
   * Without a turn id yet, the marker stays so `postQueuedTurn` can interrupt
   * the Turn it creates when `turn/enqueue` resolves.
   */
  private cancelQueuedTurn(threadId: string, queuedId: string): void {
    const info = this.queuedTurns.get(queuedId);
    if (!info) return;
    info.cancelled = true;
    if (info.started) {
      this.queuedTurns.delete(queuedId);
      return;
    }
    if (info.turnId) {
      void this.runtime.rpc
        .request("turn/interrupt", { threadId, turnId: info.turnId })
        .catch(() => undefined);
      this.queuedTurns.delete(queuedId);
    }
  }

  /** First readable line of the first prompt, when the thread has no title. */
  private maybeAutoTitle(threadId: string, prompt: string): void {
    const thread = this.threads.get(threadId) ?? this.store.thread(threadId);
    const title = (thread?.title ?? "").trim();
    // "deepcode-tui" / "deepcode-ink" stay for threads created before renames.
    const placeholders = new Set(["", "DEEPCODE", "deepcode-tui", "deepcode-ink", "New task"]);
    if (!placeholders.has(title)) return;
    const line =
      prompt
        .split(/\r?\n/)
        .map((part) => part.trim())
        .find((part) => part.length > 0) ?? "";
    const clean = line.replace(/\s+/g, " ").slice(0, 60).trim();
    if (!clean) return;
    void this.runtime.rpc
      .request<{ thread?: Thread }>("thread/rename", { threadId, title: clean })
      .then((result) => {
        const renamed = result.thread;
        if (!renamed) return;
        this.threads.set(renamed.id, renamed);
        this.store.ensureThread(renamed);
        this.emitEntries();
      })
      .catch(() => undefined);
  }

  listQueuedMessages(sessionId: string): QueuedMessage[] {
    return [...this.queued].filter((entry) => entry.sessionId === sessionId);
  }

  getPreparingPromptId(_sessionId: string): string | undefined {
    return undefined;
  }

  getQueuePausedReason(_sessionId: string): undefined {
    return undefined;
  }

  removeQueuedMessage(_sessionId: string, id: string): boolean {
    const index = this.queued.findIndex((entry) => entry.id === id);
    if (index < 0) return false;
    const [entry] = this.queued.splice(index, 1);
    this.cancelQueuedTurn(entry.sessionId, id);
    this.queuedTurns.delete(id);
    return true;
  }

  beginQueuedMessageEdit(_sessionId: string, id: string): QueuedMessage | undefined {
    return this.queued.find((entry) => entry.id === id);
  }

  finishQueuedMessageEdit(_sessionId: string, id: string, content?: PromptContent): boolean {
    const queued = this.queued.find((entry) => entry.id === id);
    if (!queued) return false;
    if (!content) return true;
    queued.content = { ...queued.content, ...content };
    // Replace the server-side queued Turn so the edit actually takes effect.
    this.cancelQueuedTurn(queued.sessionId, id);
    const info = { started: false, cancelled: false };
    this.queuedTurns.set(id, info);
    const permissionMode = resolvePromptPermissionMode(queued.content);
    this.promptPermissionModes.set(queued.sessionId, permissionMode);
    this.promptPlanMode.set(queued.sessionId, permissionMode === "plan");
    if (permissionMode !== "plan") this.planReplies.delete(queued.sessionId);
    this.postQueuedTurn(id, queued.sessionId, queued.content, info);
    return true;
  }

  /** Remove the local queue row for a Turn that just started on the server. */
  private takeStartedQueued(turn: Turn): QueuedMessage | undefined {
    let index = this.queued.findIndex((entry) => this.queuedTurns.get(entry.id)?.turnId === turn.id);
    if (index < 0) {
      index = this.queued.findIndex(
        (entry) => entry.sessionId === turn.threadId && (entry.content.text ?? "") === turn.prompt
      );
    }
    if (index < 0) return undefined;
    const [entry] = this.queued.splice(index, 1);
    this.queuedTurns.delete(entry.id);
    return entry;
  }

  async waitForSessionIdle(sessionId: string): Promise<void> {
    if (!this.threads.has(sessionId)) return;
    // Idle means no non-terminal Turn, not just "no running Turn": a turn
    // waiting on an approval/item is still active on the kernel.
    for (;;) {
      const turn = this.store.latestTurn(sessionId);
      if (!turn || TERMINAL_TURN.has(turn.status)) return;
      await this.waitForTurn(sessionId, turn.id);
    }
  }

  // -- interruption / approvals --------------------------------------------

  interruptSession(sessionId: string): void {
    const turn = this.store.latestTurn(sessionId);
    if (!turn || TERMINAL_TURN.has(turn.status)) return;
    void this.runtime.rpc.request("turn/interrupt", { threadId: sessionId, turnId: turn.id }).catch(() => undefined);
  }

  interruptActiveSession(): void {
    if (this.activeSessionId) this.interruptSession(this.activeSessionId);
  }

  denySessionPermission(sessionId: string, _reason?: string): void {
    for (const approval of this.store.approvals(sessionId)) {
      void this.runtime.rpc
        .request("approval/respond", { approvalId: approval.id, decision: "denied" })
        .then(() => this.store.dropApproval(approval.threadId, approval.id))
        .catch(() => this.reconcileApprovals(approval.threadId));
    }
  }

  adjustActiveBashTimeout(deltaMs: number, processId?: string): BashTimeoutAdjustment | null {
    const sessionId = this.activeSessionId;
    if (!sessionId || !Number.isFinite(deltaMs)) return null;
    const processes = this.liveProcesses.get(sessionId);
    if (!processes) return null;
    const pid = processId ?? [...processes.keys()][0];
    const current = pid ? processes.get(pid) : undefined;
    if (!pid || !current) return null;

    // Optimistic answer: the server owns the real deadline; the optimistic
    // value keeps the footer responsive until process.updated lands.
    const timeoutMs = Math.max(1000, (current.timeoutMs ?? 0) + deltaMs);
    const base = current.deadlineAt ? new Date(current.deadlineAt).getTime() : Date.now() + timeoutMs;
    const deadlineAt = new Date(base + deltaMs).toISOString();
    processes.set(pid, { ...current, timeoutMs, deadlineAt });
    this.emitEntryFor(sessionId);

    void this.runtime.rpc
      .request<{ process?: Record<string, unknown> }>("process/adjust-timeout", {
        threadId: sessionId,
        processId: pid,
        deltaMs,
      })
      .then((result) => {
        const info = result.process;
        if (!info) return;
        const map = this.liveProcesses.get(sessionId);
        const entry = map?.get(pid);
        if (!map || !entry) return;
        map.set(pid, {
          ...entry,
          ...(typeof info["timeoutMs"] === "number" ? { timeoutMs: info["timeoutMs"] } : {}),
          ...(typeof info["deadlineAt"] === "string" ? { deadlineAt: info["deadlineAt"] } : {}),
        });
        this.emitEntryFor(sessionId);
      })
      .catch(() => undefined);

    return { processId: pid, timeoutMs, deadlineAt, timedOut: false };
  }

  /**
   * Move the active session's running bash command to the background
   * (Claude Code Ctrl+B). The kernel keeps the process, writes its output to
   * a shell log and returns a ``shell_id`` to the model through the tool
   * result; the live-process entry disappears when ``process.exited`` lands.
   */
  backgroundActiveBash(processId?: string): string | null {
    const sessionId = this.activeSessionId;
    if (!sessionId) return null;
    const processes = this.liveProcesses.get(sessionId);
    if (!processes) return null;
    const pid = processId ?? [...processes.keys()][0];
    if (!pid || !processes.has(pid)) return null;
    void this.runtime.rpc
      .request("process/background", { threadId: sessionId, processId: pid })
      .catch(() => undefined);
    return pid;
  }

  // -- skills / MCP ---------------------------------------------------------

  /**
   * The kernel's own model roster. This is what keeps the picker honest: the
   * vendor retires ids (`deepseek-v4-flash` is an alias today) and capability
   * claims (image input is Flash-only) live on the kernel side, not in a
   * hardcoded array in the UI. Returns `null` when discovery fails so the
   * UI can fall back to its static list instead of showing an empty menu.
   */
  async listModelCatalog(connectionId?: string): Promise<ModelCatalogEntry[] | null> {
    const settings = this.currentSettings();
    const activeId = this.getActiveSessionId() ?? this.runtime.threadId;
    const thread = activeId
      ? (this.threads.get(activeId) ?? this.runtime.store.thread(activeId))
      : undefined;
    const id = connectionId ?? settings.provider ?? thread?.connectionId ?? undefined;
    if (!id) {
      return null;
    }
    try {
      const result = await this.runtime.rpc.request<{ models?: unknown[] }>("model/list", {
        connectionId: String(id),
        ...(this.runtime.projectId ? { projectId: this.runtime.projectId } : {}),
      });
      if (!Array.isArray(result.models)) {
        return null;
      }
      return result.models.flatMap((value): ModelCatalogEntry[] => {
        if (!value || typeof value !== "object") return [];
        const raw = value as Record<string, unknown>;
        const modelId = String(raw["id"] ?? "").trim();
        if (!modelId) return [];
        const modalities = Array.isArray(raw["inputModalities"])
          ? raw["inputModalities"].filter((item): item is string => typeof item === "string")
          : undefined;
        const reasoningRaw = raw["reasoning"];
        let reasoning: ModelCatalogEntry["reasoning"];
        if (reasoningRaw === null) {
          reasoning = null;
        } else if (reasoningRaw && typeof reasoningRaw === "object") {
          const source = reasoningRaw as Record<string, unknown>;
          reasoning = {
            supportedEfforts: Array.isArray(source["supportedEfforts"])
              ? source["supportedEfforts"].filter((item): item is string => typeof item === "string")
              : [],
            ...(typeof source["defaultEffort"] === "string" ? { defaultEffort: source["defaultEffort"] } : {}),
            defaultEnabled: source["defaultEnabled"] === true,
            ...(typeof source["mandatory"] === "boolean" ? { mandatory: source["mandatory"] } : {}),
            ...(typeof source["supportsSummary"] === "boolean"
              ? { supportsSummary: source["supportsSummary"] }
              : {}),
          };
        }
        const name = typeof raw["name"] === "string" && raw["name"] !== modelId ? raw["name"] : undefined;
        return [
          {
            id: modelId,
            ...(name ? { name } : {}),
            contextWindow: Number(raw["contextWindow"] ?? 0),
            maxOutputTokens: Number(raw["maxOutputTokens"] ?? 0),
            ...(modalities ? { inputModalities: modalities } : {}),
            ...(reasoning !== undefined ? { reasoning } : {}),
          },
        ];
      });
    } catch {
      return null;
    }
  }

  /**
   * Output styles for the active project (Claude Code ``/output-style``).
   * The kernel merges built-ins, user styles and — for trusted projects —
   * project styles, and reports the style this thread currently uses.
   */
  async listOutputStyles(
    sessionId: string
  ): Promise<{ styles: Array<{ name: string; description: string }>; current: string }> {
    const result = await this.runtime.rpc.request<{
      styles?: unknown[];
      selected?: unknown;
      current?: unknown;
    }>("output-style/list", {
      projectId: this.runtime.projectId,
      threadId: sessionId,
    });
    const styles = Array.isArray(result.styles)
      ? result.styles.flatMap((value): Array<{ name: string; description: string }> => {
          if (!value || typeof value !== "object") return [];
          const raw = value as Record<string, unknown>;
          const name = String(raw["name"] ?? "").trim();
          if (!name) return [];
          return [
            {
              name,
              description: typeof raw["description"] === "string" ? raw["description"] : "",
            },
          ];
        })
      : [];
    const current =
      (typeof result.current === "string" && result.current.trim()) ||
      (typeof result.selected === "string" && result.selected.trim()) ||
      "default";
    return { styles, current };
  }

  /** Switch the thread's output style; the agent re-composes next turn. */
  async setOutputStyle(sessionId: string, style: string): Promise<void> {
    await this.runtime.rpc.request("output-style/select", {
      threadId: sessionId,
      style,
    });
  }

  /**
   * Widen the thread's writable roots (Claude Code ``/add-dir``). Persisted on
   * the Session; the resident agent rebuilds on the next turn with the roots.
   */
  async addDirectory(
    sessionId: string,
    directory: string
  ): Promise<{ directories: string[] }> {
    const result = await this.runtime.rpc.request<{
      additionalDirectories?: unknown;
    }>("thread/additional-directories/add", {
      threadId: sessionId,
      directory,
    });
    const directories = Array.isArray(result.additionalDirectories)
      ? result.additionalDirectories.filter(
          (value): value is string => typeof value === "string"
        )
      : [];
    return { directories };
  }

  /** Registered plugins (Claude Code and Agent Plugins formats). */
  async listPlugins(): Promise<KernelPluginInfo[]> {
    const result = await this.runtime.rpc.request<{ plugins?: unknown[] }>(
      "plugins/list",
      {}
    );
    return mapKernelPlugins(result.plugins);
  }

  /** Install one marketplace entry into the shared local plugin registry. */
  async installPlugin(
    plugin: string,
    marketplace?: string
  ): Promise<KernelPluginInfo[]> {
    const result = await this.runtime.rpc.request<{ plugins?: unknown[] }>(
      "plugins/install",
      {
        plugin,
        ...(marketplace ? { marketplace } : {}),
      }
    );
    return mapKernelPlugins(result.plugins);
  }

  async setPluginEnabled(pluginId: string, enabled: boolean): Promise<void> {
    await this.runtime.rpc.request("plugins/set-enabled", {
      pluginId,
      enabled,
    });
  }

  async removePlugin(pluginId: string): Promise<void> {
    await this.runtime.rpc.request("plugins/remove", { pluginId });
  }

  /** Claude Code style marketplaces added to this installation. */
  async listPluginMarketplaces(): Promise<KernelPluginMarketplace[]> {
    const result = await this.runtime.rpc.request<{
      marketplaces?: unknown[];
    }>("plugins/marketplaces", {});
    return mapKernelMarketplaces(result.marketplaces);
  }

  async addPluginMarketplace(source: string): Promise<void> {
    await this.runtime.rpc.request("plugins/marketplace/add", { source });
  }

  async removePluginMarketplace(marketplace: string): Promise<void> {
    await this.runtime.rpc.request("plugins/marketplace/remove", { marketplace });
  }

  async listSkills(_sessionId?: string): Promise<SkillInfo[]> {
    try {
      const result = await this.runtime.rpc.request<{ skills?: unknown[] }>("skills/list", {
        projectId: this.runtime.projectId,
      });
      return this.mapSkills(result.skills);
    } catch {
      return [];
    }
  }

  /**
   * Force the kernel to re-walk the skill tree (`skills/reload`) and adopt the
   * result. The plain `skills/list` is cache-backed, so a SKILL.md edited while
   * a session is open stays invisible until the next session; this is the
   * explicit refresh behind the `/reload` slash command.
   */
  async reloadSkills(): Promise<SkillInfo[]> {
    const result = await this.runtime.rpc.request<{ skills?: unknown[] }>("skills/reload", {
      projectId: this.runtime.projectId,
    });
    return this.mapSkills(result.skills);
  }

  private mapSkills(rawSkills: unknown): SkillInfo[] {
    const skills = Array.isArray(rawSkills) ? rawSkills : [];
    return skills.map((raw) => {
      const skill = raw as Record<string, unknown>;
      const name = String(skill["name"] ?? skill["id"] ?? "");
      const id = String(skill["id"] ?? "");
      if (name && id) this.skillIds.set(name, id);
      return {
        name,
        path: String(skill["path"] ?? ""),
        description: String(skill["description"] ?? ""),
        isLoaded: false,
      };
    });
  }

  // -- workspace views for the management panels ---------------------------

  /** Read the durable task board for one conversation's workspace. */
  async listTasks(sessionId: string): Promise<TaskBoardSnapshot> {
    const result = await this.runtime.rpc.request<{ tasks?: unknown[]; path?: unknown }>("tasks/list", {
      threadId: sessionId,
    });
    const tasks = Array.isArray(result.tasks) ? result.tasks : [];
    return {
      tasks: tasks.map((raw) => {
        const task = asRecord(raw);
        return {
          id: asString(task["id"]),
          subject: asString(task["subject"]),
          description: asString(task["description"]),
          activeForm: asString(task["active_form"]),
          status: asString(task["status"], "pending"),
          owner: asString(task["owner"]),
          blocks: asStringArray(task["blocks"]),
          blockedBy: asStringArray(task["blocked_by"]),
        };
      }),
      path: asString(result.path),
    };
  }

  async listBackgroundShells(sessionId: string): Promise<BackgroundShellInfo[]> {
    const result = await this.runtime.rpc.request<{ shells?: unknown[] }>("process/background-list", {
      threadId: sessionId,
    });
    const shells = Array.isArray(result.shells) ? result.shells : [];
    return shells.map((raw) => {
      const shell = asRecord(raw);
      return {
        id: asString(shell["id"]),
        command: asString(shell["command"]),
        status: asString(shell["status"]),
        running: shell["running"] === true,
        exitCode: typeof shell["exitCode"] === "number" ? shell["exitCode"] : null,
        pid: typeof shell["pid"] === "number" ? shell["pid"] : null,
        logPath: asString(shell["logPath"]),
      };
    });
  }

  /** Agent definitions plus the recent durable subagent runs. */
  async listAgents(sessionId: string): Promise<AgentInventory> {
    const result = await this.runtime.rpc.request<{ definitions?: unknown[]; runs?: unknown[] }>(
      "agents/list",
      { threadId: sessionId }
    );
    const definitions = Array.isArray(result.definitions) ? result.definitions : [];
    const runs = Array.isArray(result.runs) ? result.runs : [];
    return {
      definitions: definitions.map((raw) => {
        const definition = asRecord(raw);
        const tools = definition["tools"];
        return {
          name: asString(definition["name"]),
          description: asString(definition["description"]),
          tools: Array.isArray(tools) ? asStringArray(tools) : null,
          ...(typeof definition["model"] === "string" ? { model: definition["model"] } : {}),
          ...(typeof definition["effort"] === "string" ? { effort: definition["effort"] } : {}),
          ...(typeof definition["permissionMode"] === "string"
            ? { permissionMode: definition["permissionMode"] }
            : {}),
          ...(typeof definition["maxTurns"] === "number" ? { maxTurns: definition["maxTurns"] } : {}),
          isolation: asString(definition["isolation"]),
          path: asString(definition["path"]),
          ...(typeof definition["broken"] === "string" ? { broken: definition["broken"] } : {}),
        };
      }),
      runs: runs.map((raw) => {
        const run = asRecord(raw);
        const agents = Array.isArray(run["agents"]) ? run["agents"] : [];
        return {
          runId: asString(run["runId"]),
          createdAt: asString(run["createdAt"]),
          updatedAt: asString(run["updatedAt"]),
          live: run["live"] === true,
          agents: agents.map((item) => {
            const agent = asRecord(item);
            return {
              agentId: asString(agent["agentId"]),
              task: asString(agent["task"]),
              status: asString(agent["status"]),
              backend: asString(agent["backend"]),
              ...(typeof agent["model"] === "string" ? { model: agent["model"] } : {}),
              ...(typeof agent["result"] === "string" ? { result: agent["result"] } : {}),
              completedTurns:
                typeof agent["completedTurns"] === "number" ? agent["completedTurns"] : 0,
              updatedAt: asString(agent["updatedAt"]),
            };
          }),
        };
      }),
    };
  }

  async listHooks(sessionId: string): Promise<HookInventory> {
    const result = await this.runtime.rpc.request<Record<string, unknown>>("hooks/list", {
      threadId: sessionId,
    });
    return mapHookInventory(result);
  }

  async approveHooks(sessionId: string): Promise<HookInventory> {
    const current = await this.listHooks(sessionId);
    const digest = current.projectHooks.digest;
    if (!digest) {
      return current;
    }
    const result = await this.runtime.rpc.request<Record<string, unknown>>("hooks/approve", {
      threadId: sessionId,
      digest,
    });
    return mapHookInventory(result);
  }

  async listMemory(sessionId: string): Promise<MemorySnapshot> {
    const result = await this.runtime.rpc.request<{ index?: unknown; files?: unknown[]; path?: unknown }>(
      "memory/list",
      { threadId: sessionId }
    );
    const files = Array.isArray(result.files) ? result.files : [];
    return {
      index: asString(result.index),
      files: files.map((raw) => {
        const file = asRecord(raw);
        return {
          name: asString(file["name"]),
          size: typeof file["size"] === "number" ? file["size"] : 0,
        };
      }),
      path: asString(result.path),
    };
  }

  async readMemory(sessionId: string, name: string): Promise<{ status: string; text: string; reason: string }> {
    const result = await this.runtime.rpc.request<{
      status?: unknown;
      text?: unknown;
      reason?: unknown;
    }>("memory/read", { threadId: sessionId, name });
    return {
      status: asString(result.status),
      text: asString(result.text),
      reason: asString(result.reason),
    };
  }

  async writeMemory(
    sessionId: string,
    name: string,
    text: string,
    options?: { append?: boolean }
  ): Promise<void> {
    await this.runtime.rpc.request("memory/write", {
      threadId: sessionId,
      name,
      text,
      ...(options?.append ? { append: true } : {}),
    });
  }

  async listProviderConnections(): Promise<ProviderConnectionInfo[]> {
    const result = await this.runtime.rpc.request<{ connections?: unknown[] }>("provider/list", {});
    const connections = Array.isArray(result.connections) ? result.connections : [];
    return connections.map((raw) => {
      const connection = asRecord(raw);
      return {
        id: asString(connection["id"]),
        label: asString(connection["label"]),
        auth: asString(connection["auth"]),
        enabled: connection["enabled"] === true,
        configured: connection["configured"] === true,
        accountId: asString(connection["accountId"]),
      };
    });
  }

  async startProviderLogin(connectionId: string, openBrowser = true): Promise<ProviderLoginState> {
    const result = await this.runtime.rpc.request<Record<string, unknown>>("provider/login/start", {
      connectionId,
      openBrowser,
    });
    return mapProviderLoginState(result);
  }

  async pollProviderLogin(flowId: string): Promise<ProviderLoginState> {
    const result = await this.runtime.rpc.request<Record<string, unknown>>("provider/login/poll", {
      flowId,
    });
    return mapProviderLoginState(result);
  }

  async cancelProviderLogin(flowId: string): Promise<ProviderLoginState> {
    const result = await this.runtime.rpc.request<Record<string, unknown>>("provider/login/cancel", {
      flowId,
    });
    return mapProviderLoginState(result);
  }

  async logoutProvider(connectionId: string): Promise<{ disconnected: boolean; manageUrl: string }> {
    const result = await this.runtime.rpc.request<Record<string, unknown>>("provider/logout", {
      connectionId,
    });
    return {
      disconnected: result["disconnected"] === true,
      manageUrl: asString(result["manageUrl"]),
    };
  }

  async listWorkflowRuns(sessionId: string, limit = 20): Promise<WorkflowRunSnapshot[]> {
    const result = await this.runtime.rpc.request<{ runs?: unknown[] }>("workflow/runs/list", {
      threadId: sessionId,
      limit,
    });
    const runs = Array.isArray(result.runs) ? result.runs : [];
    return runs.map((raw) => {
      const run = asRecord(raw);
      const steps = Array.isArray(run["steps"]) ? run["steps"] : [];
      return {
        runId: asString(run["runId"]),
        name: asString(run["name"]),
        status: asString(run["status"]),
        startedAt: asString(run["startedAt"]),
        updatedAt: asString(run["updatedAt"]),
        inputs: asRecord(run["inputs"]),
        outputs: asRecord(run["outputs"]),
        steps: steps.map((item) => {
          const step = asRecord(item);
          return {
            id: asString(step["id"]),
            output: asString(step["output"]),
            text: asString(step["text"]),
            ...(step["data"] !== undefined ? { data: step["data"] } : {}),
          };
        }),
        error: typeof run["error"] === "string" ? run["error"] : null,
        path: asString(run["path"]),
      };
    });
  }

  async initMcpServers(_servers?: unknown): Promise<void> {
    await this.refreshMcp();
  }

  getMcpStatus(): McpServerStatus[] {
    return [...this.mcpStatuses];
  }

  /**
   * Whether the command sandbox is actually enforcing right now.
   *
   * The status row polls this; a transport/probe failure resolves to ``null``
   * so the row can say "unknown" instead of hiding the sandbox state.
   */
  async getSandboxStatus(): Promise<SandboxStatusInfo | null> {
    try {
      const result = await this.runtime.rpc.request<{ sandbox: SandboxStatusInfo }>(
        "sandbox/status",
        { projectId: this.runtime.projectId },
      );
      return result?.sandbox ?? null;
    } catch {
      return null;
    }
  }

  /** Re-read the inventory so a freshly opened panel shows current state. */
  async refreshMcpStatus(): Promise<void> {
    await this.refreshMcp();
  }

  async reconnectMcpServer(name: string, _config?: unknown): Promise<void> {
    try {
      await this.runtime.rpc.request("mcp/probe", { projectId: this.runtime.projectId, name });
    } catch {
      // the refresh below still reports the failure state
    }
    await this.refreshMcp();
  }

  async upsertMcpServer(
    scope: "user" | "project",
    name: string,
    server: Record<string, unknown>,
  ): Promise<void> {
    await this.runtime.rpc.request("mcp/upsert", {
      projectId: this.runtime.projectId,
      scope,
      name,
      server,
    });
    await this.refreshMcp();
  }

  async removeMcpServer(name: string, scope: "user" | "project" = "user"): Promise<void> {
    await this.runtime.rpc.request("mcp/remove", {
      projectId: this.runtime.projectId,
      scope,
      name,
    });
    await this.refreshMcp();
  }

  async setMcpServerEnabled(name: string, enabled: boolean): Promise<void> {
    await this.runtime.rpc.request("mcp/set-enabled", {
      projectId: this.runtime.projectId,
      name,
      enabled,
    });
    await this.refreshMcp();
  }

  async startMcpOauth(
    name: string,
  ): Promise<{ authorizationUrl?: string; status?: string; error?: string }> {
    const flow = await this.runtime.rpc.request<Record<string, unknown>>("mcp/oauth/start", {
      projectId: this.runtime.projectId,
      name,
      openBrowser: true,
    });
    await this.refreshMcp();
    return {
      authorizationUrl:
        typeof flow["authorizationUrl"] === "string" ? flow["authorizationUrl"] : undefined,
      status: typeof flow["status"] === "string" ? flow["status"] : undefined,
      error: typeof flow["error"] === "string" ? flow["error"] : undefined,
    };
  }

  async logoutMcpServer(name: string): Promise<boolean> {
    const result = await this.runtime.rpc.request<{ removed?: boolean }>("mcp/oauth/logout", {
      projectId: this.runtime.projectId,
      name,
    });
    await this.refreshMcp();
    return Boolean(result.removed);
  }

  async listMcpPresets(): Promise<
    Array<{
      id: string;
      displayName: string;
      description?: string;
      transport?: string;
      auth?: string;
      configured: boolean;
      missingEnvironment: string[];
    }>
  > {
    const inventory = await this.runtime.rpc.request<{ presets?: unknown[] }>("mcp/presets", {
      projectId: this.runtime.projectId,
    });
    const presets = Array.isArray(inventory.presets) ? inventory.presets : [];
    return presets.map((raw) => {
      const preset = raw as Record<string, unknown>;
      return {
        id: String(preset["id"] ?? ""),
        displayName: String(preset["displayName"] ?? preset["id"] ?? ""),
        description:
          typeof preset["description"] === "string" ? preset["description"] : undefined,
        transport: typeof preset["transport"] === "string" ? preset["transport"] : undefined,
        auth: typeof preset["auth"] === "string" ? preset["auth"] : undefined,
        configured: Boolean(preset["configured"]),
        missingEnvironment: Array.isArray(preset["missingEnvironment"])
          ? (preset["missingEnvironment"] as unknown[]).map((item) => String(item))
          : [],
      };
    });
  }

  async addMcpPreset(presetId: string, enabled = true): Promise<void> {
    await this.runtime.rpc.request("mcp/preset/add", {
      projectId: this.runtime.projectId,
      presetId,
      enabled,
    });
    await this.refreshMcp();
  }

  async describeMcpServer(name: string): Promise<McpDescribeSnapshot> {
    const result = await this.runtime.rpc.request<Record<string, unknown>>("mcp/describe", {
      projectId: this.runtime.projectId,
      name,
    });
    const prompts = Array.isArray(result["prompts"]) ? result["prompts"] : [];
    const resources = Array.isArray(result["resources"]) ? result["resources"] : [];
    return {
      serverId: asString(result["serverId"]),
      name: asString(result["name"]),
      ok: Boolean(result["ok"]),
      prompts: prompts.map((raw) => {
        const prompt = asRecord(raw);
        const args = Array.isArray(prompt["arguments"]) ? prompt["arguments"] : [];
        return {
          name: asString(prompt["name"]),
          ...(asString(prompt["description"]) ? { description: asString(prompt["description"]) } : {}),
          arguments: args.map((item) => {
            const argument = asRecord(item);
            return {
              name: asString(argument["name"]),
              ...(asString(argument["description"])
                ? { description: asString(argument["description"]) }
                : {}),
              required: Boolean(argument["required"]),
            };
          }),
        };
      }),
      resources: resources.map((raw) => {
        const resource = asRecord(raw);
        return {
          uri: asString(resource["uri"]),
          ...(asString(resource["name"]) ? { name: asString(resource["name"]) } : {}),
          ...(asString(resource["description"])
            ? { description: asString(resource["description"]) }
            : {}),
          ...(asString(resource["mimeType"]) ? { mimeType: asString(resource["mimeType"]) } : {}),
        };
      }),
      truncated: Boolean(result["truncated"]),
      ...(asString(result["error"]) ? { error: asString(result["error"]) } : {}),
    };
  }

  async getMcpPrompt(
    name: string,
    prompt: string,
    args?: Record<string, string>,
  ): Promise<McpPromptSnapshot> {
    const result = await this.runtime.rpc.request<Record<string, unknown>>("mcp/prompt/get", {
      projectId: this.runtime.projectId,
      name,
      prompt,
      ...(args && Object.keys(args).length > 0 ? { arguments: args } : {}),
    });
    const messages = Array.isArray(result["messages"]) ? result["messages"] : [];
    return {
      serverId: asString(result["serverId"]),
      name: asString(result["name"]),
      prompt: asString(result["prompt"]),
      ok: Boolean(result["ok"]),
      ...(asString(result["description"]) ? { description: asString(result["description"]) } : {}),
      messages: messages.map((raw) => {
        const message = asRecord(raw);
        return { role: asString(message["role"]), content: asRecord(message["content"]) };
      }),
      ...(asString(result["error"]) ? { error: asString(result["error"]) } : {}),
    };
  }

  async readMcpResource(name: string, uri: string): Promise<McpResourceSnapshot> {
    const result = await this.runtime.rpc.request<Record<string, unknown>>("mcp/resource/read", {
      projectId: this.runtime.projectId,
      name,
      uri,
    });
    const contents = Array.isArray(result["contents"]) ? result["contents"] : [];
    return {
      serverId: asString(result["serverId"]),
      name: asString(result["name"]),
      uri: asString(result["uri"]),
      ok: Boolean(result["ok"]),
      contents: contents.map((raw) => asRecord(raw)),
      ...(asString(result["error"]) ? { error: asString(result["error"]) } : {}),
    };
  }

  async addHook(
    sessionId: string,
    event: string,
    handler: HookHandlerInput,
    options: { matcher?: string; scope?: "user" | "project"; index?: number } = {},
  ): Promise<HookInventory> {
    const result = await this.runtime.rpc.request<Record<string, unknown>>("hooks/upsert", {
      threadId: sessionId,
      scope: options.scope ?? "user",
      event,
      ...(options.matcher ? { matcher: options.matcher } : {}),
      handler,
      ...(options.index !== undefined ? { index: options.index } : {}),
    });
    return mapHookInventory(result);
  }

  async removeHook(
    sessionId: string,
    event: string,
    index: number,
    scope: "user" | "project" = "user",
  ): Promise<HookInventory> {
    const result = await this.runtime.rpc.request<Record<string, unknown>>("hooks/remove", {
      threadId: sessionId,
      scope,
      event,
      index,
    });
    return mapHookInventory(result);
  }

  private async refreshMcp(): Promise<void> {
    try {
      const inventory = await this.runtime.rpc.request<{ servers?: unknown[] }>("mcp/list", {
        projectId: this.runtime.projectId,
      });
      const servers = Array.isArray(inventory.servers) ? inventory.servers : [];
      this.mcpStatuses = servers.map((raw) => {
        const server = raw as Record<string, unknown>;
        const runtimeState = String(server["runtimeState"] ?? "stopped");
        const configurationState = String(server["configurationState"] ?? "");
        // Disabled/invalid servers never start, so their runtime message is
        // the generic "not connected". Say why they are idle instead.
        const error =
          configurationState === "disabled" || configurationState === "invalid"
            ? String(server["configurationMessage"] ?? configurationState)
            : String(server["runtimeMessage"] ?? "") || undefined;
        return {
          name: String(server["name"] ?? ""),
          status: mapMcpRuntimeState(runtimeState),
          connected: runtimeState === "connected",
          error,
          toolCount: Number(server["toolCount"] ?? 0),
          tools: Array.isArray(server["tools"]) ? (server["tools"] as unknown[]).map((tool) => String(tool)) : [],
          promptCount: Number(server["promptCount"] ?? 0),
          prompts: [],
          resourceCount: Number(server["resourceCount"] ?? 0),
          resources: [],
          source: typeof server["source"] === "string" ? server["source"] : undefined,
          enabled: typeof server["enabled"] === "boolean" ? server["enabled"] : undefined,
          transport: typeof server["transport"] === "string" ? server["transport"] : undefined,
          auth: typeof server["auth"] === "string" ? server["auth"] : undefined,
        };
      });
      this.options.onMcpStatusChanged?.();
    } catch {
      // keep the last snapshot
    }
  }

  // -- session management ---------------------------------------------------

  async compactSession(
    sessionId: string,
    signal?: AbortSignal,
    instructions?: string,
  ): Promise<boolean> {
    if (signal?.aborted) throw createAbortError(signal);
    const focus = instructions?.trim();
    const request = this.runtime.rpc.request("thread/context/compact", {
      threadId: sessionId,
      ...(focus ? { instructions: focus } : {}),
    });
    // The kernel keeps compacting after a client-side cancel; swallow the
    // late rejection so an abandoned request cannot become unhandled.
    request.catch(() => undefined);
    let onAbort: (() => void) | undefined;
    try {
      if (!signal) {
        await request;
        return true;
      }
      const aborted = new Promise<never>((_resolve, reject) => {
        onAbort = () => reject(createAbortError(signal));
        if (signal.aborted) onAbort();
        else signal.addEventListener("abort", onAbort, { once: true });
      });
      return await Promise.race([request.then(() => true), aborted]);
    } catch (error) {
      if (signal?.aborted) throw createAbortError(signal);
      if (error instanceof Error && error.name === "AbortError") throw error;
      return false;
    } finally {
      if (signal && onAbort) signal.removeEventListener("abort", onAbort);
    }
  }

  async forkSessionAsync(sourceSessionId: string): Promise<string> {
    const source = this.threads.get(sourceSessionId);
    const forked = await this.runtime.rpc.request<{ thread: Thread }>("thread/fork", {
      threadId: sourceSessionId,
      title: source ? `${source.title} (fork)` : undefined,
    });
    const thread = forked.thread;
    this.threads.set(thread.id, thread);
    this.store.ensureThread(thread);
    this.hydrated.delete(thread.id);
    this.emitEntries();
    return thread.id;
  }

  /** Kept for App's synchronous contract; callers use forkSessionAsync. */
  forkSession(_sourceSessionId: string): string {
    throw new Error("forkSession is asynchronous in the HKUDS client");
  }

  deleteSession(sessionId: string): boolean {
    if (!this.threads.has(sessionId)) return false;
    void this.runtime.rpc.request("thread/delete", { threadId: sessionId }).catch(() => undefined);
    this.threads.delete(sessionId);
    this.hydrated.delete(sessionId);
    if (this.activeSessionId === sessionId) this.setActiveSessionId(null);
    this.emitEntries();
    return true;
  }

  renameSession(sessionId: string, summary: string): boolean {
    const title = summary.trim();
    if (!title || !this.threads.has(sessionId)) return false;
    void this.runtime.rpc
      .request<{ thread: Thread }>("thread/rename", { threadId: sessionId, title })
      .then(({ thread }) => {
        this.threads.set(thread.id, thread);
        this.store.ensureThread(thread);
      })
      .catch(() => undefined);
    const thread = this.threads.get(sessionId);
    if (thread) {
      const updated = { ...thread, title, updatedAt: new Date().toISOString() };
      this.threads.set(sessionId, updated);
      this.store.ensureThread(updated);
    }
    return true;
  }

  addSessionSystemMessage(sessionId: string, content: string, visible = true, meta?: MessageMeta): void {
    const now = new Date().toISOString();
    const message: SessionMessage = {
      id: randomUUID(),
      sessionId,
      role: "system",
      content,
      contentParams: null,
      messageParams: null,
      compacted: false,
      visible,
      createTime: now,
      updateTime: now,
      meta,
    };
    this.emitted.add(message.id);
    this.options.onAssistantMessage?.(message, false);
  }

  listUndoTargets(sessionId: string): UndoTarget[] {
    const targets: UndoTarget[] = [];
    this.store.messages(sessionId).forEach((message, index) => {
      if (message.role !== "user" || message.visible === false) return;
      if (message.id.startsWith("userinput-")) return;
      targets.push({
        message,
        index,
        canRestoreCode: Boolean(this.store.checkpointForMessage(sessionId, message.id)),
      });
    });
    return targets;
  }

  /** Synchronous contract kept for App's fallback; prefer the Async variant. */
  restoreSessionConversation(sessionId: string, _messageId: string): SessionMessage[] {
    return this.listSessionMessages(sessionId);
  }

  /**
   * Rewind the canonical transcript on the server, then reload it. The UI
   * awaits this before replacing its static transcript.
   */
  async restoreSessionConversationAsync(sessionId: string, messageId: string): Promise<SessionMessage[]> {
    await this.runtime.rpc.request("thread/context/truncate", {
      threadId: sessionId,
      beforeMessageId: messageId,
    });
    this.store.resetThread(sessionId);
    this.hydrated.delete(sessionId);
    // A question or process from the truncated tail has no live counterpart
    // after a rewind; leaving it pending would answer a request that no
    // longer exists.
    this.pendingUserInputs.delete(sessionId);
    this.liveProcesses.delete(sessionId);
    this.planReplies.delete(sessionId);
    await this.prepareSession(sessionId);
    this.emitEntries();
    for (const listener of this.runtimeListeners) listener();
    return this.store.messages(sessionId);
  }

  /**
   * Replace the text of one historical assistant message. The kernel rewrites
   * the canonical transcript so the next Turn reads the edited text, then the
   * local view is rebuilt from that transcript.
   */
  async editSessionMessageAsync(sessionId: string, messageId: string, text: string): Promise<void> {
    await this.runtime.rpc.request("thread/message/edit", {
      threadId: sessionId,
      itemId: messageId,
      text,
    });
    this.store.resetThread(sessionId);
    this.hydrated.delete(sessionId);
    this.pendingUserInputs.delete(sessionId);
    this.liveProcesses.delete(sessionId);
    this.planReplies.delete(sessionId);
    await this.prepareSession(sessionId);
    this.emitEntries();
    for (const listener of this.runtimeListeners) listener();
  }

  /** Fire-and-forget fallback; App uses ``restoreSessionCodeAsync``. */
  restoreSessionCode(_sessionId: string, _messageId: string): void {
    // Code restore is asynchronous; see restoreSessionCodeAsync.
  }

  async restoreSessionCodeAsync(sessionId: string, messageId: string): Promise<void> {
    const checkpoint = this.store.checkpointForMessage(sessionId, messageId);
    if (!checkpoint) {
      throw new Error("This message has no code checkpoint (workspace checkpoints are opt-in).");
    }
    await this.runtime.rpc.request("thread/checkpoint/restore", {
      threadId: sessionId,
      snapshotId: checkpoint,
    });
  }

  dispose(): void {
    if (this.emitTimer !== null) {
      clearTimeout(this.emitTimer);
      this.emitTimer = null;
    }
    for (const unsubscribe of this.unsubscribers.splice(0)) unsubscribe();
    this.runtimeListeners.clear();
  }

  // -- wiring ---------------------------------------------------------------

  private entryFor(sessionId: string): SessionEntry {
    const entry = this.store.entry(sessionId);
    // A completion item's usage is the turn's SUM over every model call;
    // the status line needs the latest request's own counts instead.
    const lastResponse = this.store.lastResponseUsage(sessionId);
    const usage = lastResponse ?? this.store.usage(sessionId);
    const modelName =
      this.store.thread(sessionId).model ||
      this.currentSettings().model ||
      "model";
    const usagePerModel = this.store.usagePerModel(sessionId, modelName);
    const latestTurnId = this.store.latestTurn(sessionId)?.id ?? null;
    const planReply = this.planReplies.get(sessionId);
    const assistantReply =
      planReply && planReply.turnId === latestTurnId ? planReply.text : this.store.lastAssistantText(sessionId);
    const liveProcesses = this.liveProcesses.get(sessionId);
    const permissionMode = this.promptPermissionModes.get(sessionId) ?? "default";
    const enriched: SessionEntry = {
      ...entry,
      // A pending question is the UI's "waiting for user" state.
      status: this.pendingUserInputs.has(sessionId) ? "waiting_for_user" : entry.status,
      assistantReply,
      permissionMode,
      planMode: permissionMode === "plan",
      processes: liveProcesses && liveProcesses.size > 0 ? new Map(liveProcesses) : null,
      // Scope-aware prompts need the workspace root to classify file paths.
      askPermissions: this.store
        .approvals(sessionId)
        .map((approval) => approvalToRequest(approval, this.options.projectRoot)),
      // The exit summary's per-model table; null until a completion exists.
      usagePerModel,
    };
    if (!usage) return enriched;
    return {
      ...enriched,
      usage,
      // Only a live per-response usage can say what the context holds; a
      // resume without one stays at 0 so the status line omits the meter
      // rather than printing the turn's cumulative spend as if it were the
      // window occupancy.
      activeTokens: lastResponse
        ? lastResponse.total_tokens || lastResponse.prompt_tokens + lastResponse.completion_tokens
        : 0,
    };
  }

  /** Retry the most recent terminal turn with the current model selection. */
  async retrySession(sessionId: string): Promise<boolean> {
    const turn = this.store.latestTurn(sessionId);
    if (!turn || !TERMINAL_TURN.has(turn.status)) return false;
    await this.runtime.rpc.request("turn/retry", {
      turnId: turn.id,
      useCurrentSelection: true,
    });
    return true;
  }

  private async refreshThreads(): Promise<void> {
    try {
      const listing = await this.runtime.rpc.request<{ threads?: Thread[] }>("thread/list", {
        projectId: this.runtime.projectId,
        limit: 100,
      });
      const listed = listing.threads ?? [];
      for (const thread of listed) {
        this.threads.set(thread.id, thread);
      }
      this.store.seedThreads(listed.filter((thread) => !this.store.hasThread(thread.id)));
      this.emitEntries();
    } catch {
      // A thread list failure must not stop the app from starting.
    }
  }

  /** Share one thread creation across concurrent first prompts. */
  private ensureActiveThread(): Promise<string> {
    if (this.activeSessionId) return Promise.resolve(this.activeSessionId);
    if (this.createThreadPromise) return this.createThreadPromise;
    const created = this.createThread().finally(() => {
      if (this.createThreadPromise === created) this.createThreadPromise = null;
    });
    this.createThreadPromise = created;
    return created;
  }

  private async createThread(): Promise<string> {
    const settings = this.currentSettings();
    // A `/model` pick made before the first prompt had no thread to update;
    // carry it into the thread this prompt creates.
    const pending = this.runtime.pendingExecution;
    if (pending) this.runtime.pendingExecution = undefined;
    const model = pending?.model ?? this.runtime.modelOverride ?? settings.model;
    const reasoningEffort =
      pending?.reasoningEffort ?? (settings.thinkingEnabled ? settings.reasoningEffort : "none");
    const contextWindow = pending?.contextWindow ?? settings.contextWindow;
    const started = await this.runtime.rpc.request<{ thread: Thread }>("thread/start", {
      projectId: this.runtime.projectId,
      title: "DEEPCODE",
      mode: "code",
      workspacePath: this.options.projectRoot,
      connectionId: pending ? (pending.connectionId ?? undefined) : (settings.provider ?? undefined),
      model,
      reasoningEffort,
      contextWindow,
      // Kernel-side write fence widening; the kernel persists the list on the
      // thread so a resumed session keeps the same extra roots.
      ...(this.options.additionalDirectories?.length
        ? { additionalDirectories: this.options.additionalDirectories }
        : {}),
    });
    const thread = started.thread;
    this.threads.set(thread.id, thread);
    this.store.ensureThread(thread);
    this.hydrated.add(thread.id);
    this.activeSessionId = thread.id;
    this.runtime.threadId = thread.id;
    this.emitEntries();
    return thread.id;
  }

  /**
   * Coalesce store notifications into one UI emission per window.
   *
   * The store notifies on every streamed delta. Re-emitting the message log,
   * every thread entry (each an O(history) ``entryFor``), and all runtime
   * listeners per delta re-renders the whole Ink tree at token rate and makes
   * a long stream O(history x deltas). A 50ms window matches the server's own
   * flush cadence: the UI still updates at 20 Hz, and the final state is never
   * dropped because the pending flush is always the last one scheduled.
   */
  private scheduleEmissions(): void {
    if (this.emitTimer !== null) return;
    this.emitTimer = setTimeout(() => {
      this.emitTimer = null;
      this.emitMessages();
      this.emitEntries();
      for (const listener of this.runtimeListeners) listener();
    }, SessionManager.EMIT_INTERVAL_MS);
  }

  /** Emit now, cancelling a pending coalesced emission. */
  private flushEmissions(): void {
    if (this.emitTimer !== null) {
      clearTimeout(this.emitTimer);
      this.emitTimer = null;
    }
    this.emitMessages();
    this.emitEntries();
    for (const listener of this.runtimeListeners) listener();
  }

  private emitMessages(): void {
    if (!this.activeSessionId) return;
    for (const message of this.store.messages(this.activeSessionId)) {
      if (this.emitted.has(message.id)) continue;
      this.emitted.add(message.id);
      if (message.role === "user") this.options.onUserMessage?.(message);
      else this.options.onAssistantMessage?.(message, false);
    }
  }

  private emitEntry(): void {
    if (this.activeSessionId) {
      this.options.onSessionEntryUpdated?.(this.entryFor(this.activeSessionId));
    }
  }

  private emitEntries(): void {
    for (const sessionId of this.threads.keys()) {
      this.options.onSessionEntryUpdated?.(this.entryFor(sessionId));
    }
    this.emitEntry();
  }

  private onNotification(method: string, params: unknown): void {
    const event = params as Partial<EventPayload>;
    const active = this.activeSessionId;

    if (method === "item.delta") {
      if (event.threadId === active) this.emitProgress("update");
      return;
    }
    if (method === "mcp.changed") {
      void this.refreshMcp();
      return;
    }
    if (method === "thread.updated") {
      const payload = (event.payload ?? {}) as Record<string, unknown>;
      const thread = payload["thread"] as Thread | undefined;
      if (thread && this.threads.has(thread.id)) {
        this.threads.set(thread.id, thread);
        this.store.ensureThread(thread);
        this.emitEntries();
      }
      return;
    }
    if (method === "userinput.requested") {
      this.onUserInputRequested(event);
      return;
    }
    if (method === "userinput.resolved") {
      this.onUserInputResolved(event);
      return;
    }
    if (method.startsWith("process.")) {
      this.onProcessNotification(method, event);
      return;
    }
    if (method === "server.warning") {
      const raw = event as Record<string, unknown>;
      const payload = (raw["payload"] ?? raw) as Record<string, unknown>;
      if (payload["replayRequired"] === true && this.activeSessionId) {
        void this.replayThread(this.activeSessionId).catch(() => undefined);
      }
      return;
    }
    if (!method.startsWith("turn.")) return;

    const payload = (event.payload ?? {}) as Record<string, unknown>;
    const turn = payload["turn"] as Turn | undefined;
    if (method === "turn.started" && turn) {
      if (event.threadId === active) {
        this.streamStartedAt = new Date().toISOString();
        this.emitProgress("start", turn.id);
      }
      for (const info of this.queuedTurns.values()) {
        if (info.turnId === turn.id) info.started = true;
      }
      this.takeStartedQueued(turn);
      for (const listener of this.runtimeListeners) listener();
    }
    if (turn && TERMINAL_TURN.has(turn.status)) {
      if (event.threadId === active) this.emitProgress("end", turn.id);
      this.resolveTurn(turn.id);
      // A finished turn cannot still be waiting on an approval. The server
      // resolves them on completion, but a dropped resolution would leave the
      // prompt on screen with nothing left to answer.
      if (event.threadId) this.store.clearApprovalsForTurn(event.threadId, turn.id);
      if (event.threadId && this.pendingUserInputs.delete(event.threadId)) {
        for (const listener of this.runtimeListeners) listener();
      }
      if (event.threadId) this.liveProcesses.delete(event.threadId);
      this.finalizePlan(event.threadId ?? null, turn.id);
      if (event.threadId) this.emitEntryFor(event.threadId);
      // The turn is over: deliver the final items now rather than waiting out
      // the coalescing window, so the prompt line and completion summary land
      // in the same tick as the terminal event.
      this.flushEmissions();
    }
  }

  private onProcessNotification(method: string, event: Partial<EventPayload>): void {
    // Host notifications carry the payload directly; brokered events wrap it.
    const raw = event as Record<string, unknown>;
    const payload = (raw["payload"] ?? raw) as Record<string, unknown>;
    const threadId =
      typeof event.threadId === "string"
        ? event.threadId
        : typeof payload["threadId"] === "string"
          ? (payload["threadId"] as string)
          : undefined;
    if (!threadId) return;
    const info = (payload["process"] ?? {}) as Record<string, unknown>;
    const pid = String(info["pid"] ?? payload["pid"] ?? "");
    if (!pid) return;
    let processes = this.liveProcesses.get(threadId);
    if (!processes) {
      processes = new Map();
      this.liveProcesses.set(threadId, processes);
    }

    if (method === "process.output") {
      this.options.onProcessStdout?.(Number(pid), String(payload["chunk"] ?? ""));
      return;
    }
    if (method === "process.exited") {
      processes.delete(pid);
      if (processes.size === 0) this.liveProcesses.delete(threadId);
      this.emitEntryFor(threadId);
      for (const listener of this.runtimeListeners) listener();
      return;
    }

    const entry: SessionProcessEntry = {
      command: String(info["command"] ?? ""),
      startTime: String(info["startTime"] ?? new Date().toISOString()),
      timedOut: info["timedOut"] === true,
    };
    if (typeof info["timeoutMs"] === "number") entry.timeoutMs = info["timeoutMs"];
    if (typeof info["deadlineAt"] === "string") entry.deadlineAt = info["deadlineAt"];
    processes.set(pid, entry);
    this.emitEntryFor(threadId);
    for (const listener of this.runtimeListeners) listener();
  }

  private onUserInputRequested(event: Partial<EventPayload>): void {
    const threadId = event.threadId;
    if (!threadId) return;
    const payload = (event.payload ?? {}) as Record<string, unknown>;
    const requestId = String(payload["requestId"] ?? "");
    if (!requestId) return;
    const question = String(payload["question"] ?? "");
    const options = Array.isArray(payload["options"])
      ? (payload["options"] as unknown[]).map((option) => String(option))
      : [];
    const now = new Date().toISOString();
    const message: SessionMessage = {
      id: `userinput-${requestId}`,
      sessionId: threadId,
      role: "tool",
      content: JSON.stringify({
        awaitUserResponse: true,
        metadata: {
          kind: "ask_user_question",
          questions: [{ question, options: options.map((label) => ({ label })) }],
        },
      }),
      contentParams: null,
      messageParams: null,
      compacted: false,
      visible: true,
      createTime: now,
      updateTime: now,
    };
    this.store.addLocalMessage(threadId, message);
    this.pendingUserInputs.set(threadId, {
      requestId,
      question,
      options,
      messageId: message.id,
    });
    this.emitEntryFor(threadId);
    for (const listener of this.runtimeListeners) listener();
  }

  private onUserInputResolved(event: Partial<EventPayload>): void {
    const payload = (event.payload ?? {}) as Record<string, unknown>;
    const requestId = String(payload["requestId"] ?? "");
    if (!requestId) return;
    for (const [threadId, pending] of [...this.pendingUserInputs]) {
      if (pending.requestId !== requestId) continue;
      this.pendingUserInputs.delete(threadId);
      this.emitEntryFor(threadId);
      for (const listener of this.runtimeListeners) listener();
    }
  }

  private emitEntryFor(threadId: string): void {
    if (threadId === this.activeSessionId) {
      this.emitEntry();
      return;
    }
    this.options.onSessionEntryUpdated?.(this.entryFor(threadId));
  }

  private emitProgress(phase: LlmStreamProgress["phase"], turnId?: string): void {
    const now = Date.now();
    // 50ms matches the server's own delta flush cadence (20 Hz): a slower
    // client-side gate would just drop freshly streamed text on the floor.
    if (phase === "update" && now - this.lastProgressAt < 50) return;
    this.lastProgressAt = now;
    const preview = this.activeSessionId ? this.store.streamingText(this.activeSessionId) : "";
    const outputText = this.activeSessionId ? this.store.streamingOutputText(this.activeSessionId) : "";
    // The UI only shows the preview once it estimates real content; reporting
    // a hard-coded 0 kept the spinner on "Thinking..." for the whole answer.
    // Count reasoning channels too: with thinking enabled most streamed tokens
    // arrive on provider_trace before any assistant text exists, and feeding
    // only `preview` into the rate window kept tok/s hidden during thinking.
    const estimatedTokens = Math.ceil(estimateStreamTokens(outputText));
    this.options.onLlmStreamProgress?.({
      requestId: `hku-${turnId ?? "turn"}`,
      sessionId: this.activeSessionId ?? undefined,
      startedAt: this.streamStartedAt || new Date().toISOString(),
      estimatedTokens,
      formattedTokens: outputText ? `${estimatedTokens}` : "",
      previewText: preview ? preview.slice(-2000) : undefined,
      phase,
    });
  }

  private waitForTurn(threadId: string, turnId: string): Promise<void> {
    return new Promise((resolve) => {
      const existing = this.waiters.get(turnId);
      if (existing) {
        existing.resolvers.add(resolve);
        return;
      }
      this.waiters.set(turnId, { threadId, resolvers: new Set([resolve]) });
    });
  }

  private resolveTurn(turnId: string): void {
    const waiter = this.waiters.get(turnId);
    if (!waiter) return;
    this.waiters.delete(turnId);
    for (const resolve of waiter.resolvers) resolve();
  }

  /**
   * Persist an "always allow" choice as a project permission rule.
   *
   * In-workspace file scopes use path globs. A shell command is stored as the
   * Session-scope keys the approval carried (``cmd:<program [subcommand]>`` /
   * ``cmd=<exact line>``): the kernel honours such a pattern only when every
   * simple command in the line was granted, so ``git status`` never covers
   * ``git status && rm -rf /``. MCP and network tools are whole-tool grants.
   */
  private persistAlwaysAllowRules(approval: Approval, scopes: string[]): void {
    const tool = approval.request.toolName;
    const lower = tool.toLowerCase();
    const args = approval.request.arguments ?? {};
    const rawPath =
      typeof args["file_path"] === "string"
        ? (args["file_path"] as string)
        : typeof args["notebook_path"] === "string"
          ? (args["notebook_path"] as string)
          : typeof args["path"] === "string"
            ? (args["path"] as string)
            : "";
    const rules: Array<{ tool: string; pattern: string }> = [];

    if (rawPath) {
      const fileTools: string[] = [];
      if (scopes.includes("read-in-cwd") && lower === "read") fileTools.push("read");
      if (scopes.includes("write-in-cwd") && ["write", "edit", "apply_patch", "notebook_edit"].includes(lower)) {
        fileTools.push(lower);
      }
      const workspace = path.resolve(this.options.projectRoot);
      const patterns = new Set<string>();
      const absolute = path.isAbsolute(rawPath);
      const resolved = absolute ? path.resolve(rawPath) : "";
      if (absolute && resolved !== workspace && !resolved.startsWith(workspace + path.sep)) {
        // Outside the workspace: the kernel rule would be a glob the user did
        // not mean, so this choice stays Session-only.
        fileTools.length = 0;
      } else if (absolute) {
        patterns.add(`${workspace}${path.sep}*`);
        patterns.add(`${workspace.replace(/\\/g, "/")}/*`);
      } else {
        const directory = path.posix.dirname(rawPath.replace(/\\/g, "/"));
        patterns.add(directory === "." ? "*" : `${directory}/*`);
        patterns.add(directory === "." ? "*" : `${directory}\\*`);
      }
      for (const fileTool of fileTools) {
        for (const pattern of patterns) rules.push({ tool: fileTool, pattern });
      }
    }

    if (scopes.includes("bash") && isShellTool(tool)) {
      for (const key of shellScopeKeys(approval.request.sessionScope)) {
        rules.push({ tool, pattern: key });
      }
    }
    if (scopes.includes("mcp") && lower.startsWith("mcp_")) {
      rules.push({ tool, pattern: "*" });
    }
    if (scopes.includes("network") && isNetworkTool(tool)) {
      rules.push({ tool, pattern: "*" });
    }

    // The rule belongs to the approval's thread, whichever session is active.
    for (const rule of rules) {
      void this.runtime.rpc
        .request("permission/grant", {
          threadId: approval.threadId,
          tool: rule.tool,
          pattern: rule.pattern,
          action: "allow",
        })
        .catch(() => undefined);
    }
  }

  private async respondPermissions(sessionId: string, userPrompt: UserPromptContent): Promise<void> {
    const failures: string[] = [];
    for (const approval of [...this.store.approvals(sessionId)]) {
      const answered = (userPrompt.permissions ?? []).some((entry) => entry.toolCallId === approval.id);
      if (!answered) continue;
      const decision = decisionForApproval(
        approval as Approval,
        {
          permissions: userPrompt.permissions ?? [],
          sessionAllows: userPrompt.sessionAllows ?? [],
          alwaysAllows: userPrompt.alwaysAllows ?? [],
        },
        this.options.projectRoot
      );
      if (decision === "approved_session") {
        const always = new Set<string>(userPrompt.alwaysAllows ?? []);
        const scopes = inferApprovalScopes(
          approval.request.toolName,
          approval.request.arguments ?? {},
          this.options.projectRoot
        ).filter((scope) => always.has(scope));
        if (scopes.length > 0) this.persistAlwaysAllowRules(approval, scopes);
      }
      try {
        await this.runtime.rpc.request("approval/respond", {
          approvalId: approval.id,
          decision,
        });
        // Do not wait for the notification: a dropped `approval.resolved`
        // would leave the prompt on screen forever with nothing to answer.
        this.store.dropApproval(approval.threadId, approval.id);
      } catch (error) {
        // Another client may have answered first, or the reply committed but
        // its response was lost. The durable snapshot is authoritative.
        await this.reconcileApprovals(approval.threadId);
        if (this.store.approvals(approval.threadId).some((entry) => entry.id === approval.id)) {
          failures.push(error instanceof Error ? error.message : String(error));
        }
      }
    }
    if (failures.length > 0) {
      throw new Error(`Could not answer the permission prompt: ${failures[0]}`);
    }
  }

  /**
   * Re-read the thread's latest turn and replace its pending approvals with
   * the server's view. Used after a failed or ambiguous approval response;
   * snapshots are authoritative for the turn they cover.
   */
  private async reconcileApprovals(threadId: string): Promise<void> {
    const turn = this.store.latestTurn(threadId);
    if (!turn) return;
    try {
      const snapshot = await this.runtime.rpc.request<TurnSnapshot>("turn/read", { turnId: turn.id });
      this.store.applySnapshot(threadId, snapshot);
    } catch {
      // Keep the current view; the next reconnect replays the durable log.
    }
  }
}
