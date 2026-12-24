import { isBusyCommandAllowed } from "../core/slash-commands";
import { getCompletedProposedPlan, persistProposedPlan } from "@vegamo/deepcode-core/common/plan-implementation";
import React, { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { Box, Text, useApp, useStdin, useStdout, useWindowSize } from "ink";
import chalk from "chalk";
import { createOpenAIClientFactory } from "@vegamo/deepcode-core";
import { launchNotifyScript } from "@deepcode-core-real/common/notify";
import type { PermissionSettingsEdit, PermissionSettingsChanges } from "@vegamo/deepcode-core";
import { type ReasoningSummaryMode, type ModelConfigSelection, type SettingsTarget } from "@vegamo/deepcode-core";
import { type PromptDraft, PromptInput, type PromptSubmission } from "./PromptInput";
import { MessageView, type PlanChecklist, PlanPanel, RawModeExitPrompt } from "../components";
import type { ModelCommandOption } from "../components/ModelsDropdown";
import { SessionList } from "./SessionList";
import { type UndoRestoreMode, type QueueUndoTarget, UndoSelector } from "./UndoSelector";
import { MessageEditSelector } from "./MessageEditSelector";
import { editInExternalEditor } from "../core/external-editor";
import { StatusLine } from "../components/status-line";
import { buildLoadingText } from "../core/loading-text";
import { updateTokenRateFromProgress, type TokenRateState } from "../core/token-rate";
import { writeClipboardTextAsync } from "../core/clipboard";
import { findExpandedThinkingId } from "../core/thinking-state";
import { WelcomeScreen } from "./WelcomeScreen";
import { AskUserQuestionPrompt } from "./AskUserQuestionPrompt";
import { McpStatusList, type McpDescribeDetail } from "./McpStatusList";
import { SessionInfoPanel } from "./SessionInfoPanel";
import { buildContextReport, buildCostReport } from "../session-info";
import {
  buildConfigReport,
  buildDoctorReport,
  buildHelpReport,
  buildStatusReport,
  buildStatuslineReport,
} from "../compat-reports";
import { TasksPanel } from "./panels/TasksPanel";
import { WorkflowsPanel } from "./panels/WorkflowsPanel";
import { AgentsPanel } from "./panels/AgentsPanel";
import { HooksPanel } from "./panels/HooksPanel";
import { MemoryPanel } from "./panels/MemoryPanel";
import { TranscriptPanel } from "./panels/TranscriptPanel";
import { SettingsPanel } from "./panels/SettingsPanel";
import { writeConversationExport } from "../export-conversation";
import { exec } from "node:child_process";
import { promisify } from "node:util";
import * as fs from "fs";
import * as os from "os";
import * as path from "path";
import { buildProcessOutputItems } from "../core/process-output";
import { ProcessStdoutView } from "./ProcessStdoutView";
import {
  type AskUserQuestionAnswers,
  findPendingAskUserQuestion,
  formatAskUserQuestionAnswers,
} from "../core/ask-user-question";
import { PermissionPrompt, type PermissionPromptResult } from "./PermissionPrompt";
import {
  PlanImplementationPrompt,
  getClearContextImplementationPrompt,
  getImplementationPrompt,
  type PlanImplementationChoice,
} from "./PlanImplementationPrompt";
import { buildExitSummaryText, buildPluginRateLimitHintText, buildResumeHintText } from "../exit-summary";
import { RawMode, useRawModeContext } from "../contexts";
import { renderMessageToStdout } from "../components/MessageView/utils";
import {
  buildPromptDraftFromSessionMessage,
  buildPromptHistory,
  buildStatusLine,
  buildSyntheticUserMessage,
  formatModelConfig,
  isCurrentSessionEmpty,
  renderRawModeMessages,
} from "../utils";
import {
  getProjectSettingsPath,
  getUserSettingsPath,
  resolveCurrentSettings,
  writeModelConfigSelection,
  writeReasoningSummarySelection,
  writeThemeSelection,
  writePermissionSettingsChanges,
  supportsPromptPermissionModes,
} from "@vegamo/deepcode-core";
import { renderPromptMessages, renderResourceContents } from "../utils/mcpText";
import { useStatusLine } from "../hooks";
import type { SessionInfo } from "../statusline";
import { isCollapsedThinking } from "../core/thinking-state";
import { ANSI_CLEAR_SCREEN } from "../constants";
import type {
  LlmStreamProgress,
  LlmRetryEvent,
  MessageMeta,
  SessionEntry,
  SessionMessage,
  SessionStatus,
  SkillInfo,
  UserPromptContent,
  QueuedMessage,
  PromptPermissionMode,
  ModelCatalogEntry,
  SandboxStatusInfo,
} from "@vegamo/deepcode-core";
import { SessionManager } from "@vegamo/deepcode-core";
import { writeStdoutLine } from "../../utils/stdio-helpers";
import { createTerminalTitle, terminalTitleState } from "../../utils/terminal-title";
import { writeRawMode } from "../../common/cli-config";
import { normalizeThemeName, setThemeName } from "../core/theme";
import { StaticMessageHistory } from "../components/StaticMessageHistory";
import { isSshSession } from "../../utils/ssh";

type View =
  | "chat"
  | "session-list"
  | "undo"
  | "message-edit"
  | "mcp-status"
  | "context"
  | "cost"
  | "help"
  | "status"
  | "doctor"
  | "tasks"
  | "workflows"
  | "agents"
  | "hooks"
  | "memory"
  | "config"
  | "statusline"
  | "transcript";

type AppProps = {
  projectRoot: string;
  /** The project is trusted, so project-supplied commands may load. */
  projectTrusted?: boolean;
  settingsFile?: string;
  initialPrompt?: string;
  resumeSessionId?: string | true;
  forkSessionId?: string;
  /** ``--permission-mode`` rung the prompt starts on. */
  initialPermissionMode?: PromptPermissionMode;
  /** Extra writable roots beyond the workspace (Claude Code ``--add-dir``). */
  additionalDirectories?: string[];
  onRestart?: () => void;
  /** Launcher named in the exit resume hint (default ``deepcode``). */
  resumeCommand?: string;
};

const SHELL_SHORTCUT_TIMEOUT_MS = 120_000;
const SHELL_SHORTCUT_MAX_CHARS = 20_000;
const execAsync = promisify(exec);

type ShellShortcutResult = {
  stdout: string;
  stderr: string;
  exitCode: number;
};

/**
 * Claude's `!command` prompt shortcut: run it locally in the workspace and
 * show the output in the transcript. The output is a system message, so the
 * model sees it on the next turn exactly like a tool result.
 */
async function runShellShortcut(command: string, cwd: string): Promise<ShellShortcutResult> {
  const shell =
    process.platform === "win32"
      ? process.env.ComSpec ?? "cmd.exe"
      : process.env.SHELL ?? "/bin/sh";
  try {
    const { stdout, stderr } = await execAsync(command, {
      cwd,
      timeout: SHELL_SHORTCUT_TIMEOUT_MS,
      maxBuffer: 8 * 1024 * 1024,
      windowsHide: true,
      shell,
    });
    return { stdout, stderr, exitCode: 0 };
  } catch (error) {
    const failure = error as {
      stdout?: string;
      stderr?: string;
      code?: number | string;
      killed?: boolean;
      signal?: string;
    };
    if (failure.killed) {
      throw new Error(`Command timed out after ${SHELL_SHORTCUT_TIMEOUT_MS / 1000}s`);
    }
    if (
      failure.stdout !== undefined ||
      failure.stderr !== undefined ||
      typeof failure.code === "number"
    ) {
      return {
        stdout: failure.stdout ?? "",
        stderr: failure.stderr ?? "",
        exitCode: typeof failure.code === "number" ? failure.code : 1,
      };
    }
    throw error;
  }
}

function formatShellShortcutOutput(command: string, result: ShellShortcutResult): string {
  const combined = [result.stdout, result.stderr]
    .map((stream) => stream.replace(/\s+$/, ""))
    .filter((stream) => stream.length > 0)
    .join("\n");
  const truncated =
    combined.length > SHELL_SHORTCUT_MAX_CHARS
      ? `${combined.slice(0, SHELL_SHORTCUT_MAX_CHARS)}\n… (truncated)`
      : combined;
  const status = result.exitCode === 0 ? "exit 0" : `exit ${result.exitCode}`;
  return `! ${command}\n${truncated || "(no output)"}\n(${status})`;
}

/**
 * The kernel's live `update_plan` checklist. The HKUDS adapter exposes it as
 * `getLivePlan`; backends that keep plan calls in the transcript omit it.
 */
type LivePlanSource = { getLivePlan?: (sessionId: string) => PlanChecklist | null };

/**
 * Ctrl+B promotion. The HKUDS adapter asks the kernel to hand the running
 * bash command to its background-shell registry; backends without live
 * process RPC omit it and Ctrl+B falls back to moving the cursor.
 */
type BackgroundBashSource = { backgroundActiveBash?: (processId?: string) => string | null };

/**
 * Output styles (Claude Code ``/output-style``). Adapters backed by a kernel
 * with ``output-style/*`` RPCs expose these; others fall back to a notice.
 */
type OutputStyleSource = {
  listOutputStyles?: (
    sessionId: string
  ) => Promise<{ styles: Array<{ name: string; description: string }>; current?: string }>;
  setOutputStyle?: (sessionId: string, style: string) => Promise<void>;
};

/**
 * Mid-session writable roots (Claude Code ``/add-dir``). The HKUDS adapter
 * persists them on the Session; backends without the RPC report a notice.
 */
type AddDirectorySource = {
  addDirectory?: (
    sessionId: string,
    directory: string
  ) => Promise<{ directories: string[] }>;
};

/**
 * Plugins and Claude Code marketplaces (``/plugin``). The HKUDS adapter exposes
 * these inline; backends without ``plugins/*`` RPCs report a notice.
 */
type PluginListing = {
  name: string;
  status: string;
  enabled?: boolean;
  version?: string;
  components?: Array<{ kind: string; status: string; itemCount?: number }>;
};
type MarketplaceListing = {
  name: string;
  plugins: Array<{ name: string; error?: string }>;
  error?: string;
};
type PluginSource = {
  listPlugins?: () => Promise<PluginListing[]>;
  installPlugin?: (plugin: string, marketplace?: string) => Promise<PluginListing[]>;
  setPluginEnabled?: (pluginId: string, enabled: boolean) => Promise<void>;
  removePlugin?: (pluginId: string) => Promise<void>;
  listPluginMarketplaces?: () => Promise<MarketplaceListing[]>;
  addPluginMarketplace?: (source: string) => Promise<void>;
  removePluginMarketplace?: (marketplace: string) => Promise<void>;
};
type McpCommandSource = {
  refreshMcpStatus?: () => Promise<void>;
  upsertMcpServer?: (
    scope: "user" | "project",
    name: string,
    server: Record<string, unknown>
  ) => Promise<void>;
  removeMcpServer?: (name: string, scope?: "user" | "project") => Promise<void>;
  setMcpServerEnabled?: (name: string, enabled: boolean) => Promise<void>;
  startMcpOauth?: (
    name: string
  ) => Promise<{ authorizationUrl?: string; status?: string; error?: string }>;
  logoutMcpServer?: (name: string) => Promise<boolean>;
  listMcpPresets?: () => Promise<
    Array<{
      id: string;
      displayName: string;
      description?: string;
      transport?: string;
      auth?: string;
      configured: boolean;
      missingEnvironment: string[];
    }>
  >;
  addMcpPreset?: (presetId: string, enabled?: boolean) => Promise<void>;
  describeMcpServer?: (name: string) => Promise<McpDescribeDetail>;
  getMcpPrompt?: (
    name: string,
    prompt: string,
    args?: Record<string, string>
  ) => Promise<{ ok: boolean; description?: string; messages: Array<{ role: string; content: Record<string, unknown> }>; error?: string }>;
  readMcpResource?: (
    name: string,
    uri: string
  ) => Promise<{ ok: boolean; contents: Array<Record<string, unknown>>; error?: string }>;
};

type HooksCommandSource = {
  addHook?: (
    sessionId: string,
    event: string,
    handler: { type?: "command" | "prompt" | "agent"; command?: string; prompt?: string; timeout?: number },
    options?: { matcher?: string; scope?: "user" | "project" }
  ) => Promise<unknown>;
  removeHook?: (
    sessionId: string,
    event: string,
    index: number,
    scope?: "user" | "project"
  ) => Promise<unknown>;
};

const HOOK_EVENT_NAMES = [
  "PreToolUse",
  "PermissionRequest",
  "PostToolUse",
  "PreCompact",
  "PostCompact",
  "SessionStart",
  "SessionEnd",
  "UserPromptSubmit",
  "SubagentStart",
  "SubagentStop",
  "Notification",
  "Stop",
] as const;

function readLivePlan(sessionManager: SessionManager, sessionId: string | null): PlanChecklist | null {
  if (!sessionId) return null;
  return (sessionManager as unknown as LivePlanSource).getLivePlan?.(sessionId) ?? null;
}

function App({
  projectRoot,
  projectTrusted = false,
  settingsFile,
  initialPrompt,
  resumeSessionId,
  forkSessionId,
  initialPermissionMode,
  additionalDirectories,
  onRestart,
  resumeCommand,
}: AppProps): React.ReactElement {
  const { exit, suspendTerminal, waitUntilRenderFlush } = useApp();
  const { stdout, write } = useStdout();
  const { stdin } = useStdin();
  const terminalTitle = useMemo(() => createTerminalTitle(stdout), [stdout]);
  const { columns, rows } = useWindowSize();
  const { mode, setMode } = useRawModeContext();
  const initialPromptSubmittedRef = useRef(false);
  const resumeSessionIdRef = useRef(false);
  const startupDoneRef = useRef(false);
  const processStdoutRef = useRef<Map<number, string>>(new Map());
  const rawModeRef = useRef<RawMode>(mode);
  const writeRef = useRef(write);
  const wasBusyRef = useRef(false);
  const lastRenderedColumnsRef = useRef<number | null>(null);
  const messagesRef = useRef<SessionMessage[]>([]);
  const compactionControllerRef = useRef<AbortController | null>(null);
  const [view, setView] = useState<View>("chat");
  const [busy, setBusy] = useState(false);
  const [externalEditorRunning, setExternalEditorRunning] = useState(false);
  const externalEditorDraftRef = useRef<PromptDraft | null>(null);
  const [compacting, setCompacting] = useState(false);
  const [commandNotice, setCommandNotice] = useState<string | null>(null);
  const [skills, setSkills] = useState<SkillInfo[]>([]);
  /** Kernel-declared model roster; null keeps the picker's static fallback. */
  const [modelCatalog, setModelCatalog] = useState<ModelCatalogEntry[] | null>(null);
  const [messages, setMessages] = useState<SessionMessage[]>([]);
  const [truncatedSessionId, setTruncatedSessionId] = useState<string | null>(null);
  const [historyRenderRevision, setHistoryRenderRevision] = useState(0);
  const handleHistoryRendered = useCallback(() => setHistoryRenderRevision((value) => value + 1), []);
  const [sessions, setSessions] = useState<SessionEntry[]>([]);
  const [queuedMessages, setQueuedMessages] = useState<QueuedMessage[]>([]);
  const [editingQueue, setEditingQueue] = useState<{ sessionId: string; id: string } | null>(null);
  const savedQueueDraft = useRef<PromptDraft | null>(null);
  const [promptDraft, setPromptDraft] = useState<PromptDraft | null>(null);
  const [statusLine, setStatusLine] = useState<string>("");
  const [livePlan, setLivePlan] = useState<PlanChecklist | null>(null);
  const [errorLine, setErrorLine] = useState<string | null>(null);
  const [streamProgress, setStreamProgress] = useState<LlmStreamProgress | null>(null);
  const streamRateRef = useRef<TokenRateState>({ samples: [], rate: null });
  const [retryEvent, setRetryEvent] = useState<LlmRetryEvent | null>(null);
  const [runningProcesses, setRunningProcesses] = useState<SessionEntry["processes"]>(null);
  const [activeStatus, setActiveStatus] = useState<SessionStatus | null>(null);
  const [activeAskPermissions, setActiveAskPermissions] = useState<SessionEntry["askPermissions"]>(undefined);
  const [pendingPermissionReply, setPendingPermissionReply] = useState<{
    sessionId: string;
    result: PermissionPromptResult;
  } | null>(null);
  const [dismissedQuestionIds, setDismissedQuestionIds] = useState<Set<string>>(() => new Set());
  const [isExiting, setIsExiting] = useState(false);
  const [exitSummary, setExitSummary] = useState<{ showCommand: boolean; showSummary: boolean } | null>(null);
  const exitingRef = useRef(false);
  const [showWelcome, setShowWelcome] = useState(true);
  const [welcomeNonce, setWelcomeNonce] = useState(0);
  const [resolvedSettings, setResolvedSettings] = useState(() => {
    const settings = resolveCurrentSettings(projectRoot, settingsFile);
    // The palette is module state read by every themed component, so it must
    // be set before the first render paints.
    setThemeName(settings.theme);
    return settings;
  });
  const [loginFlow, setLoginFlow] = useState<{
    flowId: string;
    connectionId: string;
    label: string;
    authorizationUrl: string | null;
    status: string;
  } | null>(null);
  const [nowTick, setNowTick] = useState(0);
  const [mcpStatuses, setMcpStatuses] = useState<ReturnType<typeof sessionManager.getMcpStatus>>([]);
  // `undefined` = not probed yet; `null` = the probe itself failed.
  const [sandboxStatus, setSandboxStatus] = useState<SandboxStatusInfo | null | undefined>(undefined);
  const [showProcessStdout, setShowProcessStdout] = useState(false);
  const [planMode, setPlanMode] = useState(initialPermissionMode === "plan");
  const [autoAcceptEdits, setAutoAcceptEdits] = useState(
    initialPermissionMode === "accept_edits"
  );
  const [pendingPlanImplementation, setPendingPlanImplementation] = useState<string | null>(null);
  const permissionMode: PromptPermissionMode = planMode ? "plan" : autoAcceptEdits ? "accept_edits" : "default";
  // The resting rung's label. `default` is the UI name for "whatever the
  // persisted base says", which on this machine is full-auto — say so instead
  // of showing nothing.
  const configuredBaseLabel = (() => {
    const base = resolvedSettings.permissions.defaultMode;
    if (base === "plan") return "plan";
    if (base === "acceptEdits") return "accept edits";
    if (base === "askAll") return "ask before changes";
    const claude = resolvedSettings.claudeMode;
    if (claude === "plan") return "plan";
    if (claude === "accept_edits") return "accept edits";
    if (claude === "default") return "ask before changes";
    return "full auto · no prompts";
  })();
  const applyPromptPermissionMode = useCallback((next: PromptPermissionMode) => {
    setPlanMode(next === "plan");
    setAutoAcceptEdits(next === "accept_edits");
  }, []);
  const handleCyclePermissionMode = useCallback(() => {
    if (!supportsPromptPermissionModes) {
      setPlanMode((current) => !current);
      return;
    }
    if (planMode) applyPromptPermissionMode("default");
    else if (autoAcceptEdits) applyPromptPermissionMode("plan");
    else applyPromptPermissionMode("accept_edits");
  }, [planMode, autoAcceptEdits, applyPromptPermissionMode]);

  rawModeRef.current = mode;
  messagesRef.current = messages;

  const clientFactory = useMemo(
    () => createOpenAIClientFactory(projectRoot, settingsFile),
    [projectRoot, settingsFile]
  );

  const sessionManager = useMemo(() => {
    return new SessionManager({
      projectRoot,
      additionalDirectories,
      createOpenAIClient: clientFactory,
      getResolvedSettings: () => resolveCurrentSettings(projectRoot, settingsFile),
      renderMarkdown: (text) => text,
      onAssistantMessage: (message: SessionMessage) => {
        setMessages((prev) => (prev.some((item) => item.id === message.id) ? prev : [...prev, message]));
        if (rawModeRef.current === RawMode.Raw) {
          const rendered = renderMessageToStdout(message, rawModeRef.current);
          if (rendered) {
            writeStdoutLine("\n");
            writeStdoutLine(rendered + "\n\n");
          }
        }
      },
      onUserMessage: (message) => {
        setMessages((previous) =>
          previous.some((item) => item.id === message.id) ? previous : [...previous, message]
        );
        if (rawModeRef.current === RawMode.Raw) {
          const rendered = renderMessageToStdout(message, rawModeRef.current);
          if (rendered) writeStdoutLine("\n" + rendered + "\n\n");
        }
      },
      onSessionEntryUpdated: (entry) => {
        setSessions((previous) =>
          [...previous.filter((session) => session.id !== entry.id), entry].sort((a, b) =>
            b.updateTime.localeCompare(a.updateTime)
          )
        );
        if (sessionManager.getActiveSessionId() !== entry.id) return;
        setStatusLine(
          buildStatusLine(entry, resolveCurrentSettings(projectRoot, settingsFile), {
            tokensPerSecond: streamRateRef.current.rate ?? undefined,
          })
        );
        setLivePlan(readLivePlan(sessionManager, entry.id));
        setRunningProcesses(entry.processes);
        setActiveStatus(entry.status);
        setActiveAskPermissions(entry.askPermissions);
      },
      onLlmStreamProgress: (progress) => {
        setRetryEvent(null);
        streamRateRef.current = updateTokenRateFromProgress(streamRateRef.current, progress, Date.now());
        if (progress.phase === "end") {
          setStreamProgress(null);
          return;
        }
        setStreamProgress(progress);
      },
      onLlmRetry: (event) => {
        setRetryEvent(event);
      },
      onMcpStatusChanged: () => {
        // 当 MCP 状态变更时，如果当前正在查看 MCP 状态页面，则更新显示
        setMcpStatuses(sessionManager.getMcpStatus());
      },
      onProcessStdout: (pid, chunk) => {
        const buf = processStdoutRef.current;
        const current = buf.get(pid) ?? "";
        // Cap at 1 MB per process to avoid unbounded memory growth
        // on noisy or long-running commands like `yes` or verbose builds.
        const MAX_STDOUT_BUFFER = 1_000_000;
        if (current.length >= MAX_STDOUT_BUFFER) {
          return;
        }
        const text = typeof chunk === "string" ? chunk : String(chunk);
        const available = MAX_STDOUT_BUFFER - current.length;
        buf.set(pid, current + text.slice(0, available));
      },
    });
  }, [projectRoot, settingsFile, clientFactory, additionalDirectories]);

  useEffect(
    () =>
      sessionManager.subscribeRuntime(() => {
        const id = sessionManager.getActiveSessionId();
        setQueuedMessages(id ? sessionManager.listQueuedMessages(id) : []);
        const nowBusy = Boolean(compactionControllerRef.current || (id && sessionManager.isSessionRunning(id)));
        setBusy(nowBusy);
        // Default completion bell: a terminal edge from running to idle emits
        // BEL, the same signal Claude Code uses when a turn finishes. The
        // optional `notify` command runs the user's desktop/terminal hook.
        if (wasBusyRef.current && !nowBusy) {
          stdout.write("\x07");
          const settings = resolveCurrentSettings(projectRoot, settingsFile);
          if (settings.notify) {
            const entry = id ? sessionManager.getSession(id) : null;
            launchNotifyScript(settings.notify, 0, projectRoot, undefined, {}, {
              sessionId: id ?? undefined,
              status: entry?.status ?? "completed",
              body: entry?.assistantReply ?? undefined,
              title: "DEEPCODE",
            });
          }
        }
        wasBusyRef.current = nowBusy;
        if (id && !sessionManager.isSessionRunning(id)) {
          const entry = sessionManager.getSession(id);
          setPendingPlanImplementation(
            getCompletedProposedPlan(Boolean(entry?.planMode), entry?.status, entry?.assistantReply ?? null)
          );
        }
      }),
    [projectRoot, sessionManager, settingsFile, stdout]
  );

  // The mode row above the prompt shows whether the command sandbox is
  // actually enforcing. Poll it so a degraded/off transition is visible
  // without restarting the client; the kernel probe is cheap (env + backend).
  useEffect(() => {
    let cancelled = false;
    const poll = async (): Promise<void> => {
      const status = await sessionManager.getSandboxStatus?.() ?? null;
      if (!cancelled) setSandboxStatus(status);
    };
    void poll();
    const timer = setInterval(() => {
      void poll();
    }, 15000);
    return () => {
      cancelled = true;
      clearInterval(timer);
    };
  }, [sessionManager]);

  const activeSessionId = sessionManager.getActiveSessionId();

  // Background shells outlive the turn that launched them. Poll while a
  // session is open and announce a running → exited edge with BEL plus the
  // optional `notify` script, so a finished build/test surfaces even when the
  // user is away from the window.
  useEffect(() => {
    if (!activeSessionId) return;
    let cancelled = false;
    const running = new Map<string, boolean>();
    const poll = async (): Promise<void> => {
      try {
        const shells = await sessionManager.listBackgroundShells(activeSessionId);
        if (cancelled) return;
        for (const shell of shells) {
          const was = running.get(shell.id);
          running.set(shell.id, shell.running);
          if (was !== true || shell.running) continue;
          stdout.write("\x07");
          const settings = resolveCurrentSettings(projectRoot, settingsFile);
          if (settings.notify) {
            launchNotifyScript(settings.notify, 0, projectRoot, undefined, {}, {
              sessionId: activeSessionId,
              status: shell.exitCode === 0 ? "completed" : "failed",
              body: `Background shell finished: ${shell.command}`,
              title: "DEEPCODE background shell",
            });
          }
          setCommandNotice(
            `Background shell finished${
              shell.exitCode !== null ? ` (exit ${shell.exitCode})` : ""
            }: ${shell.command}`
          );
        }
      } catch {
        // Background inventory is optional surface; ignore transport errors.
      }
    };
    void poll();
    const timer = setInterval(() => {
      void poll();
    }, 5000);
    return () => {
      cancelled = true;
      clearInterval(timer);
    };
  }, [activeSessionId, projectRoot, settingsFile, sessionManager, stdout]);

  const preparingPromptId = activeSessionId ? sessionManager.getPreparingPromptId(activeSessionId) : undefined;
  const queuedTargets = useMemo<QueueUndoTarget[]>(
    () =>
      queuedMessages
        .filter((message) => message.sessionId === activeSessionId)
        .map((queued, index) => ({
          queued,
          index,
          canRestoreCode: false,
          message: {
            id: queued.id,
            sessionId: queued.sessionId,
            role: "user",
            content:
              queued.content.text ||
              (queued.content.skills?.length
                ? `Use skills: ${queued.content.skills.map((skill) => skill.name).join(", ")}`
                : "") ||
              (queued.content.imageUrls?.length ? "[Image]" : ""),
            contentParams: queued.content.imageUrls?.map((url) => ({ type: "image_url", image_url: { url } })) ?? null,
            messageParams: null,
            compacted: false,
            visible: true,
            createTime: queued.submittedAt,
            updateTime: queued.submittedAt,
            meta: { userPrompt: queued.content },
          },
        })),
    [activeSessionId, queuedMessages]
  );
  const undoTargets = useMemo<QueueUndoTarget[]>(() => {
    if (view !== "undo" || !activeSessionId) return [];
    const history = sessionManager.listUndoTargets(activeSessionId);
    return [...history, ...queuedTargets];
  }, [view, activeSessionId, queuedTargets, sessionManager]);
  const editTargets = useMemo<SessionMessage[]>(() => {
    if (view !== "message-edit" || !activeSessionId) return [];
    return sessionManager
      .listSessionMessages(activeSessionId)
      .filter((message) => message.role === "assistant" && message.visible !== false && !message.meta?.asThinking);
  }, [view, activeSessionId, sessionManager]);

  useEffect(() => {
    processStdoutRef.current.clear();
  }, [activeSessionId]);
  useEffect(() => {
    if (editingQueue && editingQueue.sessionId !== activeSessionId) {
      sessionManager.finishQueuedMessageEdit(editingQueue.sessionId, editingQueue.id);
      setEditingQueue(null);
      savedQueueDraft.current = null;
    }
  }, [activeSessionId, editingQueue, sessionManager]);
  useEffect(() => {
    // A pending deny-reply belongs to one session; switching/deleting it must
    // not route the next prompt's permissions into another conversation.
    if (pendingPermissionReply && pendingPermissionReply.sessionId !== activeSessionId) {
      setPendingPermissionReply(null);
    }
  }, [activeSessionId, pendingPermissionReply]);
  const processOutputItems = useMemo(
    () =>
      buildProcessOutputItems(
        showProcessStdout && activeSessionId ? sessionManager.listSessionMessages(activeSessionId) : messages,
        runningProcesses
      ),
    [showProcessStdout, activeSessionId, sessionManager, messages, runningProcesses]
  );
  useEffect(() => {
    const entry = activeSessionId ? sessionManager.getSession(activeSessionId) : null;
    terminalTitle.set(entry?.summary || "Deep Code", terminalTitleState(entry?.status));
  }, [activeSessionId, sessionManager, sessions, terminalTitle]);

  useEffect(() => () => terminalTitle.clear(), [terminalTitle]);

  /**
   * Navigate to a sub-view.
   */
  const navigateToSubView = useCallback((targetView: View) => {
    setShowWelcome(false);
    setView(targetView);
  }, []);

  /**
   * Reset the static view to the welcome screen.
   */
  const resetStaticView = useCallback(
    (loadedMessages: SessionMessage[], options?: { clearScreen?: boolean }): Promise<void> => {
      if (options?.clearScreen) {
        stdout.write(ANSI_CLEAR_SCREEN);
      }
      setMessages([]);
      setWelcomeNonce((n) => n + 1);
      navigateToSubView("chat");
      return new Promise<void>((resolve) => {
        setTimeout(() => {
          setMessages(loadedMessages);
          setShowWelcome(true);
          resolve();
        }, 0);
      });
    },
    [navigateToSubView, stdout]
  );

  useEffect(() => {
    if (!busy) {
      return;
    }
    const id = setInterval(() => setNowTick((tick) => tick + 1), 500);
    return () => clearInterval(id);
  }, [busy]);

  const loadVisibleMessages = useCallback(
    (sessionId: string): SessionMessage[] => {
      const pageBytes = (isSshSession() ? 5 : 50) * 1024 * 1024;
      const page = sessionManager.readSessionHistoryPage(sessionId, undefined, pageBytes);
      setTruncatedSessionId(page?.cursor ? sessionId : null);
      return page?.messages.filter((message) => message.visible) ?? [];
    },
    [sessionManager]
  );

  const refreshSessionsList = useCallback((): void => {
    setSessions(sessionManager.listSessions());
  }, [sessionManager]);

  const refreshSkills = useCallback(
    async (sessionId?: string): Promise<void> => {
      try {
        const list = await sessionManager.listSkills(sessionId ?? sessionManager.getActiveSessionId() ?? undefined);
        setSkills(list);
      } catch {
        // ignore
      }
    },
    [sessionManager]
  );

  /**
   * Pull the model roster from the backend once at startup. A backend that
   * cannot enumerate models returns null, which keeps the picker's static
   * fallback list rather than showing an empty menu.
   */
  const refreshModelCatalog = useCallback(async (): Promise<void> => {
    try {
      setModelCatalog(await sessionManager.listModelCatalog());
    } catch {
      setModelCatalog(null);
    }
  }, [sessionManager]);

  useEffect(() => {
    void refreshModelCatalog();
  }, [refreshModelCatalog]);

  // Poll an in-flight `/login` until the kernel reports a terminal state, then
  // surface the outcome and refetch the model catalog (the new account may
  // expose a different roster). Declared after `refreshModelCatalog` so the
  // dependency array never reads it in its temporal dead zone.
  useEffect(() => {
    if (!loginFlow || !["starting", "pending", "exchanging"].includes(loginFlow.status)) {
      return;
    }
    let cancelled = false;
    const timer = setInterval(() => {
      void (async () => {
        try {
          const state = await sessionManager.pollProviderLogin(loginFlow.flowId);
          if (cancelled) return;
          if (state.status === "authenticated") {
            setLoginFlow(null);
            setCommandNotice(`Signed in to ${loginFlow.label}.`);
            const sessionId = sessionManager.getActiveSessionId();
            if (sessionId && sessionManager.getSession(sessionId)) {
              sessionManager.addSessionSystemMessage(
                sessionId,
                `Signed in to ${loginFlow.label}${state.accountId ? ` as ${state.accountId}` : ""}.`,
                true,
                { localOutput: true }
              );
            }
            void refreshModelCatalog();
            return;
          }
          if (["cancelled", "expired", "failed"].includes(state.status)) {
            setLoginFlow(null);
            setCommandNotice(state.error ?? `Sign-in ${state.status}.`);
            return;
          }
          setLoginFlow((current) =>
            current && current.flowId === state.flowId
              ? {
                  ...current,
                  status: state.status,
                  authorizationUrl: state.authorizationUrl ?? current.authorizationUrl,
                }
              : current
          );
        } catch (error) {
          if (cancelled) return;
          setLoginFlow(null);
          setCommandNotice(error instanceof Error ? error.message : String(error));
        }
      })();
    }, 2000);
    return () => {
      cancelled = true;
      clearInterval(timer);
    };
  }, [loginFlow, sessionManager, refreshModelCatalog]);

  const modelOptions = useMemo<ModelCommandOption[] | undefined>(() => {
    if (!modelCatalog || modelCatalog.length === 0) {
      return undefined;
    }
    return modelCatalog.map((entry) => ({
      model: entry.id,
      ...(entry.name ? { label: entry.name } : {}),
      // Selecting a row from the active backend's roster keeps that backend;
      // undefined leaves the currently active provider untouched.
      ...(resolvedSettings.provider ? { provider: resolvedSettings.provider } : {}),
      ...(entry.inputModalities ? { inputModalities: entry.inputModalities } : {}),
      ...(entry.reasoning !== undefined ? { reasoning: entry.reasoning } : {}),
    }));
  }, [modelCatalog, resolvedSettings.provider]);

  /**
   * Reset the app to the welcome screen.
   */
  const resetToWelcome = useCallback(async () => {
    writeRef.current(ANSI_CLEAR_SCREEN);
    sessionManager.setActiveSessionId(null);
    setStatusLine("");
    setLivePlan(null);
    setErrorLine(null);
    setCommandNotice(null);
    setRunningProcesses(null);
    setActiveStatus(null);
    setActiveAskPermissions(undefined);
    setPendingPermissionReply(null);
    setPlanMode(false);
    setAutoAcceptEdits(false);
    setPendingPlanImplementation(null);
    setDismissedQuestionIds(new Set());
    await resetStaticView([]);
    await refreshSkills();
  }, [sessionManager, resetStaticView, refreshSkills]);

  /**
   * Refresh the list of sessions.
   */
  useEffect(() => {
    refreshSessionsList();
    void refreshSkills();
  }, [refreshSessionsList, refreshSkills]);

  // Eagerly create the OpenAI client on mount so the TCP+TLS connection
  // warmup (fire-and-forget inside createOpenAIClient) starts before the
  // user sends their first prompt.
  useEffect(() => {
    // The HKUDS adapter owns the model client; its factory is intentionally
    // inert, so calling it would only report a spurious startup error.
    if ((clientFactory as { hkuOwnsModelClient?: boolean }).hkuOwnsModelClient) return;
    try {
      clientFactory();
    } catch (error) {
      setErrorLine(error instanceof Error ? error.message : String(error));
    }
  }, [clientFactory]);

  /**
   * Initialize MCP servers.
   */
  useLayoutEffect(() => {
    const settings = resolveCurrentSettings(projectRoot, settingsFile);
    void sessionManager.initMcpServers(settings.mcpServers);
  }, [projectRoot, settingsFile, sessionManager]);

  /**
   * Dispose the session manager on unmount.
   */
  useEffect(() => {
    return () => {
      compactionControllerRef.current?.abort();
      compactionControllerRef.current = null;
      try {
        sessionManager.dispose();
      } catch {
        // Cleanup errors must not prevent Ink from restoring the terminal.
      }
    };
  }, [sessionManager]);

  writeRef.current = write;
  const handleExit = useCallback(
    async ({ showCommand, showSummary }: { showCommand: boolean; showSummary: boolean }) => {
      if (exitingRef.current) return;
      exitingRef.current = true;
      setIsExiting(true);
      let timer: ReturnType<typeof setTimeout> | undefined;
      try {
        compactionControllerRef.current?.abort();
        compactionControllerRef.current = null;
        const sessionId = sessionManager.getActiveSessionId();
        if (sessionId && sessionManager.isSessionRunning(sessionId)) {
          const deadline = new Promise<void>((resolve) => {
            timer = setTimeout(resolve, 5_000);
          });
          sessionManager.interruptSession(sessionId);
          await Promise.race([sessionManager.waitForSessionIdle(sessionId), deadline]);
        }
      } catch {
        // Exit even when interruption or session cleanup fails.
      } finally {
        clearTimeout(timer);
      }
      setExitSummary({ showCommand, showSummary });
    },
    [sessionManager]
  );

  useEffect(() => {
    if (!exitSummary) return;
    const { showCommand, showSummary } = exitSummary;
    void (async () => {
      try {
        // Remove the transient notice before writing permanent output outside Ink.
        await waitUntilRenderFlush();
        const activeSessionId = sessionManager.getActiveSessionId();
        const session = activeSessionId ? sessionManager.getSession(activeSessionId) : null;
        const resumeHint = buildResumeHintText(activeSessionId ?? undefined, resumeCommand);
        const rateLimitHint = buildPluginRateLimitHintText(session);

        writeStdoutLine("\n");
        if (showCommand) {
          writeStdoutLine(chalk.rgb(34, 154, 195)(" > /exit "));
          writeStdoutLine("\n");
        }
        if (showSummary) {
          const summary = buildExitSummaryText({ session, sessionId: activeSessionId ?? undefined });
          writeStdoutLine(summary);
          writeStdoutLine("\n");
        }
        if (resumeHint) {
          writeStdoutLine(resumeHint);
          if (rateLimitHint) {
            writeStdoutLine(rateLimitHint);
          }
          writeStdoutLine("\n");
        }
      } catch {
        // Printing the summary is best effort during shutdown.
      }
      try {
        sessionManager.dispose();
      } catch {
        // Remaining handles are closed when the CLI process exits.
      } finally {
        exit();
      }
    })();
  }, [exitSummary, exit, sessionManager, waitUntilRenderFlush]);

  const handlePrompt = useCallback(
    async (submission: PromptSubmission) => {
      if (
        (busy ||
          (sessionManager.getActiveSessionId() &&
            sessionManager.isSessionRunning(sessionManager.getActiveSessionId()!))) &&
        submission.command &&
        !isBusyCommandAllowed(submission.command)
      )
        return;
      if (submission.command === "exit") {
        await handleExit({ showCommand: true, showSummary: true });
        return;
      }
      setCommandNotice(null);
      if (submission.command === "copy") {
        setErrorLine(null);
        const sessionId = sessionManager.getActiveSessionId();
        const lastAssistant = sessionId
          ? [...sessionManager.listSessionMessages(sessionId)].reverse().find((message) => message.role === "assistant")
          : undefined;
        if (!lastAssistant) {
          return "No assistant messages to copy yet.";
        }
        if (lastAssistant.meta?.asThinking || !lastAssistant.content?.trim()) {
          return "No text to copy from the last assistant message.";
        }
        try {
          const success = await writeClipboardTextAsync(lastAssistant.content);
          return success ? "Copied to clipboard" : "Failed to copy";
        } catch {
          return "Failed to copy";
        }
      }
      if (submission.command === "compact") {
        if (busy) return;
        setErrorLine(null);
        const sessionId = sessionManager.getActiveSessionId();
        if (!sessionId || !sessionManager.getSession(sessionId)) {
          setCommandNotice("No active conversation to compact.");
          return;
        }
        const controller = new AbortController();
        compactionControllerRef.current = controller;
        setBusy(true);
        setCompacting(true);
        setStreamProgress(null);
        setRetryEvent(null);
        try {
          const changed = await sessionManager.compactSession(
            sessionId,
            controller.signal,
            submission.text,
          );
          if (compactionControllerRef.current !== controller) return;
          const session = sessionManager.getSession(sessionId);
          setStatusLine(
            session
              ? buildStatusLine(session, resolveCurrentSettings(projectRoot, settingsFile), {
                  tokensPerSecond: streamRateRef.current.rate ?? undefined,
                })
              : ""
          );
          refreshSessionsList();
          if (!changed) setCommandNotice("Conversation was not compacted.");
        } catch (error) {
          if (compactionControllerRef.current !== controller) return;
          if (controller.signal.aborted) {
            setCommandNotice("Compaction cancelled.");
          } else {
            setErrorLine(error instanceof Error ? error.message : String(error));
          }
        } finally {
          if (compactionControllerRef.current === controller) {
            compactionControllerRef.current = null;
            setCompacting(false);
            setBusy(sessionManager.isSessionRunning(sessionId));
            setStreamProgress(null);
            setRetryEvent(null);
          }
        }
        return;
      }
      if (submission.command === "retry") {
        if (busy) return;
        setErrorLine(null);
        const sessionId = sessionManager.getActiveSessionId();
        const retry = (
          sessionManager as unknown as {
            retrySession?: (id: string) => Promise<boolean>;
          }
        ).retrySession;
        if (!sessionId || !retry) {
          setCommandNotice("Nothing to retry in this conversation.");
          return;
        }
        try {
          const started = await retry.call(sessionManager, sessionId);
          if (!started) setCommandNotice("The last turn is still running.");
        } catch (error) {
          setErrorLine(error instanceof Error ? error.message : String(error));
        }
        return;
      }
      if (submission.command === "new") {
        if (onRestart) {
          onRestart();
        } else {
          await resetToWelcome();
          refreshSessionsList();
        }
        return;
      }
      if (submission.command === "reload") {
        // `skills/list` is cache-backed; `skills/reload` forces the kernel to
        // re-walk the tree so a SKILL.md edited mid-session becomes visible.
        // Adapters that do not expose the force path still get a plain refresh.
        const reload = (
          sessionManager as unknown as {
            reloadSkills?: () => Promise<SkillInfo[]>;
          }
        ).reloadSkills;
        try {
          if (reload) {
            const list = await reload.call(sessionManager);
            setSkills(list);
            setCommandNotice(`Skills reloaded (${list.length}).`);
          } else {
            await refreshSkills();
            setCommandNotice("Skills reloaded.");
          }
        } catch (error) {
          setErrorLine(error instanceof Error ? error.message : String(error));
        }
        return;
      }
      if (submission.command === "resume") {
        refreshSessionsList();
        navigateToSubView("session-list");
        return;
      }
      if (submission.command === "fork") {
        const sourceSessionId = sessionManager.getActiveSessionId();
        if (!sourceSessionId) {
          setErrorLine("No active session to fork.");
          return;
        }
        try {
          const fork = (
            sessionManager as unknown as {
              forkSessionAsync?: (id: string) => Promise<string>;
            }
          ).forkSessionAsync;
          const sessionId = fork ? await fork(sourceSessionId) : sessionManager.forkSession(sourceSessionId);
          sessionManager.setActiveSessionId(sessionId);
          await resetStaticView(loadVisibleMessages(sessionId), { clearScreen: true });
          const session = sessionManager.getSession(sessionId);
          setStatusLine(
            session
              ? buildStatusLine(session, resolveCurrentSettings(projectRoot, settingsFile), {
                  tokensPerSecond: streamRateRef.current.rate ?? undefined,
                })
              : ""
          );
          setRunningProcesses(null);
          setActiveStatus(session?.status ?? null);
          setActiveAskPermissions(undefined);
          setPlanMode(
            session?.permissionMode === "plan" || (session?.permissionMode === undefined && session?.planMode === true)
          );
          setAutoAcceptEdits(session?.permissionMode === "accept_edits");
          setPendingPlanImplementation(null);
          setPendingPermissionReply(null);
          setErrorLine(null);
          refreshSessionsList();
          await refreshSkills(sessionId);
        } catch (error) {
          setErrorLine(error instanceof Error ? error.message : String(error));
        }
        return;
      }
      if (submission.command === "continue" && isCurrentSessionEmpty(sessionManager)) {
        refreshSessionsList();
        navigateToSubView("session-list");
        return;
      }
      if (submission.command === "undo") {
        const activeSessionId = sessionManager.getActiveSessionId();
        if (!activeSessionId) {
          setErrorLine("No active session to undo.");
          return;
        }
        if (editingQueue) {
          sessionManager.finishQueuedMessageEdit(editingQueue.sessionId, editingQueue.id);
          setEditingQueue(null);
        }
        savedQueueDraft.current = submission.savedDraft ?? null;
        navigateToSubView("undo");
        return;
      }
      if (submission.command === "edit") {
        const activeSessionId = sessionManager.getActiveSessionId();
        if (!activeSessionId) {
          setErrorLine("No active session to edit.");
          return;
        }
        if (sessionManager.isSessionRunning(activeSessionId)) {
          setErrorLine("History cannot be edited while a turn is running.");
          return;
        }
        setPromptDraft(submission.savedDraft ?? null);
        navigateToSubView("message-edit");
        return;
      }
      if (submission.command === "context" || submission.command === "cost") {
        if (!sessionManager.getActiveSessionId()) {
          setCommandNotice("No active conversation to inspect.");
          return;
        }
        setPromptDraft(submission.savedDraft ?? null);
        navigateToSubView(submission.command);
        return;
      }
      if (submission.command === "help" || submission.command === "status" || submission.command === "doctor") {
        setPromptDraft(submission.savedDraft ?? null);
        setCommandNotice(null);
        navigateToSubView(submission.command);
        return;
      }
      if (submission.command === "export") {
        const sessionId = sessionManager.getActiveSessionId();
        const entry = sessionId ? sessionManager.getSession(sessionId) : null;
        if (!sessionId || !entry) {
          setCommandNotice("No active conversation to export.");
          return;
        }
        try {
          const messages = sessionManager.listSessionMessages(sessionId);
          const target = writeConversationExport({
            projectRoot,
            sessionId,
            entry,
            messages,
          });
          setCommandNotice(`Exported ${messages.length} message(s) to ${target}`);
        } catch (error) {
          setErrorLine(error instanceof Error ? error.message : String(error));
        }
        return;
      }
      if (submission.command === "output-style") {
        const sessionId = sessionManager.getActiveSessionId();
        if (!sessionId) {
          setCommandNotice("No active conversation to style.");
          return;
        }
        const source = sessionManager as unknown as OutputStyleSource;
        const requested = submission.text.trim();
        try {
          if (requested) {
            if (!source.setOutputStyle) {
              setCommandNotice("This backend does not support output styles.");
              return;
            }
            await source.setOutputStyle(sessionId, requested);
            setCommandNotice(`Output style: ${requested} (applies to the next turn).`);
          } else {
            if (!source.listOutputStyles) {
              setCommandNotice("This backend does not support output styles.");
              return;
            }
            const listing = await source.listOutputStyles(sessionId);
            const current = listing.current ?? "default";
            const names = listing.styles.map((style) => style.name).join(", ");
            setCommandNotice(
              names
                ? `Output style: ${current}. Available: ${names}. Switch with /output-style <name>.`
                : `Output style: ${current}.`
            );
          }
        } catch (error) {
          setErrorLine(error instanceof Error ? error.message : String(error));
        }
        return;
      }
      if (submission.command === "add-dir") {
        const sessionId = sessionManager.getActiveSessionId();
        if (!sessionId) {
          setCommandNotice("No active conversation to add a directory to.");
          return;
        }
        const directory = submission.text.trim();
        if (!directory) {
          setCommandNotice("Usage: /add-dir <path>");
          return;
        }
        const source = sessionManager as unknown as AddDirectorySource;
        if (!source.addDirectory) {
          setCommandNotice("This backend does not support /add-dir.");
          return;
        }
        try {
          const result = await source.addDirectory(sessionId, directory);
          setCommandNotice(
            result.directories.length
              ? `Writable roots: ${result.directories.join(", ")} (applies from the next turn).`
              : "Directory added."
          );
        } catch (error) {
          setErrorLine(error instanceof Error ? error.message : String(error));
        }
        return;
      }
      if (submission.command === "plugin") {
        const source = sessionManager as unknown as PluginSource;
        const text = submission.text.trim();
        const words = text.split(/\s+/).filter(Boolean);
        const verb = words[0]?.toLowerCase() ?? "";
        const pluginSummary = (plugins: PluginListing[]) =>
          plugins.length
            ? plugins
                .map(
                  (plugin) =>
                    `${plugin.name}${plugin.version ? `@${plugin.version}` : ""} (${plugin.status})`
                )
                .join(", ")
            : "none";
        const marketplaceSummary = (marketplaces: MarketplaceListing[]) =>
          marketplaces.length
            ? marketplaces
                .map(
                  (marketplace) =>
                    `${marketplace.name} (${marketplace.plugins.length} plugins)`
                )
                .join(", ")
            : "none";
        try {
          if (!verb || verb === "list") {
            if (!source.listPlugins || !source.listPluginMarketplaces) {
              setCommandNotice("This backend does not support plugins.");
              return;
            }
            const [plugins, marketplaces] = await Promise.all([
              source.listPlugins(),
              source.listPluginMarketplaces(),
            ]);
            setCommandNotice(
              `Plugins: ${pluginSummary(plugins)}. Marketplaces: ${marketplaceSummary(marketplaces)}.`
            );
            return;
          }
          if (verb === "install") {
            const spec = words.slice(1).join(" ").trim();
            if (!spec || !source.installPlugin) {
              setCommandNotice(
                "Usage: /plugin install <name>[@<marketplace>]"
              );
              return;
            }
            const at = spec.indexOf("@");
            const name = at > 0 ? spec.slice(0, at) : spec;
            const marketplace = at > 0 ? spec.slice(at + 1) : undefined;
            const plugins = await source.installPlugin(name, marketplace);
            setCommandNotice(`Installed ${name}. ${pluginSummary(plugins)}.`);
            return;
          }
          if (verb === "marketplace" || verb === "marketplaces") {
            const sub = (words[1] ?? "list").toLowerCase();
            if (sub === "list") {
              if (!source.listPluginMarketplaces) {
                setCommandNotice("This backend does not support marketplaces.");
                return;
              }
              const marketplaces = await source.listPluginMarketplaces();
              setCommandNotice(
                `Marketplaces: ${marketplaceSummary(marketplaces)}.`
              );
              return;
            }
            if (sub === "add") {
              const value = text.replace(/^marketplaces?\s+add\s+/i, "").trim();
              if (!value || !source.addPluginMarketplace) {
                setCommandNotice("Usage: /plugin marketplace add <path-or-repo>");
                return;
              }
              await source.addPluginMarketplace(value);
              setCommandNotice(`Added plugin marketplace: ${value}`);
              return;
            }
            if (sub === "remove") {
              const value = text.replace(/^marketplaces?\s+remove\s+/i, "").trim();
              if (!value || !source.removePluginMarketplace) {
                setCommandNotice("Usage: /plugin marketplace remove <name>");
                return;
              }
              await source.removePluginMarketplace(value);
              setCommandNotice(`Removed plugin marketplace: ${value}`);
              return;
            }
            setCommandNotice(
              "Usage: /plugin marketplace add|remove|list"
            );
            return;
          }
          if (verb === "enable" || verb === "disable") {
            const name = words.slice(1).join(" ").trim();
            if (!name || !source.setPluginEnabled) {
              setCommandNotice(`Usage: /plugin ${verb} <name>`);
              return;
            }
            await source.setPluginEnabled(name, verb === "enable");
            setCommandNotice(
              `${verb === "enable" ? "Enabled" : "Disabled"} plugin: ${name}`
            );
            return;
          }
          if (verb === "remove" || verb === "uninstall") {
            const name = words.slice(1).join(" ").trim();
            if (!name || !source.removePlugin) {
              setCommandNotice("Usage: /plugin remove <name>");
              return;
            }
            await source.removePlugin(name);
            setCommandNotice(`Removed plugin: ${name}`);
            return;
          }
          setCommandNotice(
            "Usage: /plugin [list | install <name>[@<marketplace>] | " +
              "enable|disable|remove <name> | marketplace add|remove|list]"
          );
        } catch (error) {
          setErrorLine(error instanceof Error ? error.message : String(error));
        }
        return;
      }
      if (submission.command === "mcp") {
        setPromptDraft(submission.savedDraft ?? null);
        const source = sessionManager as unknown as McpCommandSource;
        const argText = submission.text.trim().replace(/^\/mcp\b\s*/i, "");
        const words = argText.split(/\s+/).filter(Boolean);
        const verb = (words[0] ?? "").toLowerCase();
        const refreshStatuses = async () => {
          await source.refreshMcpStatus?.();
          setMcpStatuses(sessionManager.getMcpStatus());
        };
        const scopeOf = (name: string): "user" | "project" => {
          const status = sessionManager.getMcpStatus().find((item) => item.name === name);
          return status?.source === "project" ? "project" : "user";
        };
        try {
          if (!argText || verb === "list" || verb === "status") {
            // Backends with lazy MCP connections need a fresh inventory read;
            // the refresh reports back through onMcpStatusChanged.
            await refreshStatuses();
            navigateToSubView("mcp-status");
            return;
          }
          if (verb === "add" || verb === "add-http" || verb === "add-sse") {
            const name = words[1] ?? "";
            const rest = words.slice(2);
            if (!name || rest.length === 0 || !source.upsertMcpServer) {
              setCommandNotice(
                verb === "add"
                  ? "Usage: /mcp add <name> <command> [args...]"
                  : `Usage: /mcp ${verb} <name> <url> [--oauth]`
              );
              return;
            }
            const server =
              verb === "add"
                ? { type: "stdio", command: rest[0], args: rest.slice(1), enabled: true }
                : {
                    type: verb === "add-sse" ? "sse" : "streamableHttp",
                    url: rest[0],
                    enabled: true,
                    ...(rest.includes("--oauth") ? { auth: "oauth" } : {}),
                  };
            await source.upsertMcpServer("user", name, server);
            await refreshStatuses();
            setCommandNotice(`Added MCP server: ${name}`);
            return;
          }
          if (verb === "remove" || verb === "rm") {
            const name = words[1] ?? "";
            if (!name || !source.removeMcpServer) {
              setCommandNotice("Usage: /mcp remove <name>");
              return;
            }
            await source.removeMcpServer(name, scopeOf(name));
            await refreshStatuses();
            setCommandNotice(`Removed MCP server: ${name}`);
            return;
          }
          if (verb === "enable" || verb === "disable") {
            const name = words[1] ?? "";
            if (!name || !source.setMcpServerEnabled) {
              setCommandNotice(`Usage: /mcp ${verb} <name>`);
              return;
            }
            await source.setMcpServerEnabled(name, verb === "enable");
            await refreshStatuses();
            setCommandNotice(`${verb === "enable" ? "Enabled" : "Disabled"} MCP server: ${name}`);
            return;
          }
          if (verb === "login" || verb === "auth") {
            const name = words[1] ?? "";
            if (!name || !source.startMcpOauth) {
              setCommandNotice("Usage: /mcp login <name>");
              return;
            }
            const flow = await source.startMcpOauth(name);
            await refreshStatuses();
            setCommandNotice(
              flow.authorizationUrl
                ? `Open this URL to authorize ${name}: ${flow.authorizationUrl}`
                : flow.error
                  ? `OAuth failed for ${name}: ${flow.error}`
                  : `OAuth flow started for ${name} (${flow.status ?? "pending"}).`
            );
            return;
          }
          if (verb === "logout") {
            const name = words[1] ?? "";
            if (!name || !source.logoutMcpServer) {
              setCommandNotice("Usage: /mcp logout <name>");
              return;
            }
            const removed = await source.logoutMcpServer(name);
            await refreshStatuses();
            setCommandNotice(
              removed ? `Cleared OAuth credentials for ${name}` : `No stored OAuth credentials for ${name}`
            );
            return;
          }
          if (verb === "presets") {
            if (!source.listMcpPresets) {
              setCommandNotice("This backend does not support MCP presets.");
              return;
            }
            const presets = await source.listMcpPresets();
            setCommandNotice(
              presets.length
                ? `Presets: ${presets
                    .map(
                      (preset) =>
                        `${preset.id}${preset.configured ? " ✓" : ""}${
                          preset.missingEnvironment.length
                            ? ` (missing ${preset.missingEnvironment.join(", ")})`
                            : ""
                        }`
                    )
                    .join(", ")}`
                : "No MCP presets available."
            );
            return;
          }
          if (verb === "add-preset") {
            const presetId = words[1] ?? "";
            if (!presetId || !source.addMcpPreset) {
              setCommandNotice("Usage: /mcp add-preset <preset-id>");
              return;
            }
            await source.addMcpPreset(presetId, true);
            await refreshStatuses();
            setCommandNotice(`Added MCP preset: ${presetId}`);
            return;
          }
          if (verb === "prompt" || verb === "read") {
            const serverName = words[1] ?? "";
            const target = words[2] ?? "";
            if (!serverName || !target) {
              setCommandNotice(
                verb === "prompt"
                  ? "Usage: /mcp prompt <server> <prompt> [key=value ...]"
                  : "Usage: /mcp read <server> <resource-uri>"
              );
              return;
            }
            if (verb === "prompt") {
              if (!source.getMcpPrompt) {
                setCommandNotice("This backend does not support MCP prompts.");
                return;
              }
              const args: Record<string, string> = {};
              for (const pair of words.slice(3)) {
                const separator = pair.indexOf("=");
                if (separator > 0) {
                  args[pair.slice(0, separator)] = pair.slice(separator + 1);
                }
              }
              const result = await source.getMcpPrompt(serverName, target, args);
              if (!result.ok) {
                setCommandNotice(`Prompt failed: ${result.error ?? "unknown error"}`);
                return;
              }
              const text = renderPromptMessages(result.messages, result.description);
              if (!text.trim()) {
                setCommandNotice(`Prompt ${target} returned no messages.`);
                return;
              }
              setPromptDraft({ nonce: Date.now(), text, imageUrls: [] });
              setCommandNotice(`Loaded prompt ${serverName}/${target} into the input.`);
              return;
            }
            if (!source.readMcpResource) {
              setCommandNotice("This backend does not support MCP resources.");
              return;
            }
            const result = await source.readMcpResource(serverName, target);
            if (!result.ok) {
              setCommandNotice(`Resource failed: ${result.error ?? "unknown error"}`);
              return;
            }
            const text = renderResourceContents(result.contents);
            if (!text.trim()) {
              setCommandNotice(`Resource ${target} is empty.`);
              return;
            }
            setPromptDraft({ nonce: Date.now(), text, imageUrls: [] });
            setCommandNotice(`Loaded ${target} into the input.`);
            return;
          }
          setCommandNotice(
            "Usage: /mcp [list | add <name> <cmd> [args...] | add-http <name> <url> [--oauth] | " +
              "remove <name> | enable|disable <name> | login|logout <name> | " +
              "prompt <server> <prompt> [k=v ...] | read <server> <uri> | " +
              "presets | add-preset <id>]"
          );
        } catch (error) {
          setErrorLine(error instanceof Error ? error.message : String(error));
        }
        return;
      }
      if (submission.command === "theme") {
        const raw = submission.text.trim();
        if (!raw) {
          setCommandNotice(`Theme: ${resolvedSettings.theme}. Use /theme dark|light.`);
          return;
        }
        const name = normalizeThemeName(raw.toLowerCase());
        if (!name) {
          setCommandNotice(`Unknown theme "${raw}". Use dark|light.`);
          return;
        }
        const { changed } = writeThemeSelection(name, projectRoot, "user");
        setThemeName(name);
        setResolvedSettings(resolveCurrentSettings(projectRoot, settingsFile));
        setCommandNotice(changed ? `Theme set to ${name}.` : `Theme is already ${name}.`);
        return;
      }
      if (submission.command === "login") {
        void (async () => {
          try {
            const connections = await sessionManager.listProviderConnections();
            const oauth = connections.filter((connection) => connection.auth === "oauth");
            const wanted = submission.text.trim();
            const target = wanted
              ? oauth.find((connection) => connection.id === wanted)
              : oauth.find((connection) => connection.enabled) ?? oauth[0];
            if (!target) {
              setCommandNotice(
                wanted
                  ? `No OAuth connection "${wanted}".`
                  : "No OAuth provider connection is configured."
              );
              return;
            }
            if (target.accountId) {
              setCommandNotice(`${target.label} is already signed in as ${target.accountId}.`);
              return;
            }
            const flow = await sessionManager.startProviderLogin(target.id, true);
            setLoginFlow({
              flowId: flow.flowId,
              connectionId: target.id,
              label: target.label,
              authorizationUrl: flow.authorizationUrl,
              status: flow.status,
            });
            setCommandNotice(
              flow.authorizationUrl
                ? `Sign in to ${target.label} in the browser…`
                : `Waiting for ${target.label} authorization…`
            );
            const sessionId = sessionManager.getActiveSessionId();
            if (sessionId && sessionManager.getSession(sessionId) && flow.authorizationUrl) {
              sessionManager.addSessionSystemMessage(
                sessionId,
                `Sign in to ${target.label}:\n  ${flow.authorizationUrl}`,
                true,
                { localOutput: true }
              );
            }
          } catch (error) {
            setCommandNotice(error instanceof Error ? error.message : String(error));
          }
        })();
        return;
      }
      if (submission.command === "logout") {
        void (async () => {
          try {
            const connections = await sessionManager.listProviderConnections();
            const oauth = connections.filter((connection) => connection.auth === "oauth");
            const wanted = submission.text.trim();
            const target = wanted
              ? oauth.find((connection) => connection.id === wanted)
              : oauth.find((connection) => connection.accountId) ?? oauth[0];
            if (!target) {
              setCommandNotice(
                wanted
                  ? `No OAuth connection "${wanted}".`
                  : "No OAuth provider connection is configured."
              );
              return;
            }
            const result = await sessionManager.logoutProvider(target.id);
            setCommandNotice(
              result.disconnected
                ? `Signed out of ${target.label}.${result.manageUrl ? ` Manage keys: ${result.manageUrl}` : ""}`
                : `${target.label} had no stored credentials.`
            );
          } catch (error) {
            setCommandNotice(error instanceof Error ? error.message : String(error));
          }
        })();
        return;
      }
      if (submission.command === "config" || submission.command === "statusline") {
        setPromptDraft(submission.savedDraft ?? null);
        setErrorLine(null);
        setCommandNotice(null);
        setResolvedSettings(resolveCurrentSettings(projectRoot, settingsFile));
        navigateToSubView(submission.command);
        return;
      }
      if (submission.command === "hooks") {
        const argText = submission.text.trim().replace(/^\/hooks\b\s*/i, "");
        if (argText) {
          const words = argText.split(/\s+/).filter(Boolean);
          const verb = (words[0] ?? "").toLowerCase();
          const source = sessionManager as unknown as HooksCommandSource;
          const sessionId = sessionManager.getActiveSessionId();
          if (!sessionId) {
            setCommandNotice("Open a conversation first.");
            return;
          }
          // Shared flag scan: positional text is the command/prompt body.
          let event = "";
          let matcher: string | undefined;
          let scope: "user" | "project" = "user";
          let timeout: number | undefined;
          let handlerType: "command" | "prompt" | "agent" = "command";
          const positional: string[] = [];
          for (let index = 1; index < words.length; index += 1) {
            const word = words[index]!;
            if (word === "--matcher" || word === "--scope" || word === "--timeout" || word === "--type") {
              const value = words[index + 1];
              if (!value) {
                setCommandNotice(`${word} needs a value.`);
                return;
              }
              index += 1;
              if (word === "--matcher") matcher = value;
              else if (word === "--scope") {
                if (value !== "user" && value !== "project") {
                  setCommandNotice("--scope must be user or project.");
                  return;
                }
                scope = value;
              } else if (word === "--timeout") {
                const parsed = Number.parseInt(value, 10);
                if (!Number.isFinite(parsed) || parsed <= 0) {
                  setCommandNotice("--timeout must be a positive integer.");
                  return;
                }
                timeout = parsed;
              } else {
                if (value !== "command" && value !== "prompt" && value !== "agent") {
                  setCommandNotice("--type must be command, prompt or agent.");
                  return;
                }
                handlerType = value;
              }
              continue;
            }
            if (!event && HOOK_EVENT_NAMES.some((name) => name.toLowerCase() === word.toLowerCase())) {
              event = word;
              continue;
            }
            positional.push(word);
          }
          const canonicalEvent = event
            ? HOOK_EVENT_NAMES.find((name) => name.toLowerCase() === event.toLowerCase()) ?? ""
            : "";
          if (verb === "add") {
            if (!canonicalEvent || positional.length === 0) {
              setCommandNotice("Usage: /hooks add <Event> <command...> [--matcher X] [--scope user|project] [--timeout 30] [--type command|prompt]");
              return;
            }
            if (!source.addHook) {
              setCommandNotice("This backend does not support editing hooks.");
              return;
            }
            const body = positional.join(" ");
            try {
              await source.addHook(
                sessionId,
                canonicalEvent,
                {
                  type: handlerType,
                  ...(handlerType === "command" ? { command: body } : { prompt: body }),
                  ...(timeout ? { timeout } : {}),
                },
                { ...(matcher ? { matcher } : {}), scope }
              );
              setCommandNotice(
                `${scope === "project" ? "Project" : "User"} hook added to ${canonicalEvent}.` +
                  (scope === "project" ? " Approve project hooks in /hooks before it runs." : "")
              );
            } catch (error) {
              setErrorLine(error instanceof Error ? error.message : String(error));
            }
            return;
          }
          if (verb === "remove" || verb === "rm") {
            const rawIndex = positional[0];
            const groupIndex = rawIndex !== undefined ? Number.parseInt(rawIndex, 10) : Number.NaN;
            if (!canonicalEvent || !Number.isFinite(groupIndex) || groupIndex < 0) {
              setCommandNotice("Usage: /hooks remove <Event> <group-index> [--scope user|project]");
              return;
            }
            if (!source.removeHook) {
              setCommandNotice("This backend does not support editing hooks.");
              return;
            }
            try {
              await source.removeHook(sessionId, canonicalEvent, groupIndex, scope);
              setCommandNotice(`Removed ${canonicalEvent} hook group #${groupIndex}.`);
            } catch (error) {
              setErrorLine(error instanceof Error ? error.message : String(error));
            }
            return;
          }
          setCommandNotice(
            "Usage: /hooks [add <Event> <command...> [--matcher X] [--scope user|project] | " +
              "remove <Event> <group-index> [--scope user|project]]"
          );
          return;
        }
      }
      if (
        submission.command === "tasks" ||
        submission.command === "workflows" ||
        submission.command === "agents" ||
        submission.command === "hooks" ||
        submission.command === "memory"
      ) {
        if (!sessionManager.getActiveSessionId()) {
          setCommandNotice("Open a conversation first.");
          return;
        }
        setPromptDraft(submission.savedDraft ?? null);
        setErrorLine(null);
        setCommandNotice(null);
        navigateToSubView(submission.command);
        return;
      }

      // `#note` is Claude Code's memory quick-add: append the note to the
      // workspace memory index (`MEMORY.md`), which is auto-loaded into the
      // system prompt on every session.
      if (!submission.command && submission.text.trimStart().startsWith("#")) {
        const note = submission.text.trimStart().slice(1).trim();
        if (!note) {
          setCommandNotice("Usage: #<note> — appends the note to .deepcode/memory/MEMORY.md");
          return;
        }
        const sessionId = sessionManager.getActiveSessionId();
        if (!sessionId || !sessionManager.getSession(sessionId)) {
          setCommandNotice("Open a conversation first.");
          return;
        }
        setErrorLine(null);
        try {
          let prefix = "";
          try {
            const current = await sessionManager.readMemory(sessionId, "MEMORY.md");
            if (current.status === "ok" && current.text.length > 0 && !current.text.endsWith("\n")) {
              prefix = "\n";
            }
          } catch {
            // A missing index is fine: memory/write creates the file.
          }
          await sessionManager.writeMemory(sessionId, "MEMORY.md", `${prefix}- ${note}\n`, {
            append: true,
          });
          sessionManager.addSessionSystemMessage(
            sessionId,
            `Memory saved to .deepcode/memory/MEMORY.md:\n  - ${note}`,
            true,
            { localOutput: true }
          );
          setCommandNotice("Memory saved to MEMORY.md");
        } catch (error) {
          setCommandNotice(null);
          setErrorLine(error instanceof Error ? error.message : String(error));
        }
        return;
      }

      // `!command` runs in the workspace and lands in the transcript as a
      // visible system message (also part of the next model request).
      if (!submission.command && submission.text.trimStart().startsWith("!")) {
        const commandText = submission.text.trimStart().slice(1).trim();
        const sessionId = sessionManager.getActiveSessionId();
        if (!commandText) {
          setCommandNotice("Usage: !<command> — runs in the workspace");
          return;
        }
        if (!sessionId || !sessionManager.getSession(sessionId)) {
          setCommandNotice("Open a conversation first.");
          return;
        }
        setErrorLine(null);
        setCommandNotice(`Running: ${commandText}`);
        try {
          const result = await runShellShortcut(commandText, projectRoot);
          sessionManager.addSessionSystemMessage(
            sessionId,
            formatShellShortcutOutput(commandText, result),
            true,
            { localOutput: true }
          );
          setCommandNotice(
            result.exitCode === 0
              ? `Ran: ${commandText}`
              : `Ran: ${commandText} (exit ${result.exitCode})`
          );
        } catch (error) {
          setCommandNotice(null);
          setErrorLine(error instanceof Error ? error.message : String(error));
        }
        return;
      }

      const activeSessionId = sessionManager.getActiveSessionId();
      const permissionReply =
        pendingPermissionReply?.sessionId === activeSessionId ? pendingPermissionReply.result : null;
      const { permissions, alwaysAllows, sessionAllows } = permissionReply ?? submission;
      const prompt: UserPromptContent = {
        text: submission.text,
        imageUrls: submission.imageUrls,
        skills:
          submission.selectedSkills && submission.selectedSkills.length > 0 ? submission.selectedSkills : undefined,
        permissions,
        alwaysAllows,
        sessionAllows,
        planMode: submission.planMode ?? planMode,
        permissionMode: submission.permissionMode ?? permissionMode,
        isAnswers: submission.isAnswers,
      };

      if (editingQueue && !submission.command) {
        const changed = sessionManager.finishQueuedMessageEdit(editingQueue.sessionId, editingQueue.id, {
          text: prompt.text,
          imageUrls: prompt.imageUrls,
          skills: prompt.skills,
          planMode: prompt.planMode,
          permissionMode: prompt.permissionMode,
        });
        setEditingQueue(null);
        setPromptDraft(savedQueueDraft.current ? { ...savedQueueDraft.current, nonce: Date.now() } : null);
        if (savedQueueDraft.current) {
          applyPromptPermissionMode(
            savedQueueDraft.current.permissionMode ?? (savedQueueDraft.current.planMode ? "plan" : "default")
          );
        }
        savedQueueDraft.current = null;
        if (!changed) setErrorLine("This message is no longer pending.");
        return;
      }
      if (
        activeSessionId &&
        (busy || sessionManager.isSessionRunning(activeSessionId)) &&
        !submission.command &&
        !submission.isAnswers &&
        !permissionReply
      ) {
        sessionManager.enqueuePrompt(activeSessionId, prompt);
        setErrorLine(null);
        return;
      }

      const trimmedText = (submission.text ?? "").trim();
      const selectedSkillNames = submission.selectedSkills?.map((skill) => skill.name).filter(Boolean) ?? [];
      const userDisplayContent =
        trimmedText ||
        (selectedSkillNames.length > 0 ? `Use skills: ${selectedSkillNames.join(", ")}` : "") ||
        (submission.imageUrls.length > 0 ? "[Image]" : "");

      if (userDisplayContent && submission.command !== "continue" && (submission.isAnswers || permissionReply)) {
        setMessages((prev) => [
          ...prev,
          buildSyntheticUserMessage(
            userDisplayContent,
            submission.imageUrls.length,
            submission.isAnswers ? { isAnswers: true } : undefined
          ),
        ]);
      }

      setBusy(true);
      setErrorLine(null);
      setRetryEvent(null);
      // The reply has been submitted; drop the deny-reply overlay even if the
      // turn dispatch below fails so the stale permissions cannot leak into a
      // later prompt.
      if (permissionReply) {
        setPendingPermissionReply(null);
      }
      const activeProcesses = activeSessionId ? (sessionManager.getSession(activeSessionId)?.processes ?? null) : null;
      setRunningProcesses(activeProcesses);
      setShowProcessStdout(false);
      if (!activeProcesses || activeProcesses.size === 0) {
        processStdoutRef.current.clear();
      }
      try {
        await sessionManager.handleUserPrompt(prompt);
        await refreshSkills();
        refreshSessionsList();
        const completedSession = sessionManager.getSession(sessionManager.getActiveSessionId() ?? "");
        const proposedPlan = getCompletedProposedPlan(
          completedSession?.planMode === true,
          completedSession?.status,
          completedSession?.assistantReply ?? null
        );
        if (proposedPlan) {
          // Persist before opening the chooser so the plan survives a compaction,
          // an undo, or a later session. Best-effort: never fails the turn.
          persistProposedPlan(projectRoot, proposedPlan);
        }
        setPendingPlanImplementation(proposedPlan);
      } catch (error) {
        const message = error instanceof Error ? error.message : String(error);
        setErrorLine(message);
      } finally {
        const id = sessionManager.getActiveSessionId();
        setBusy(Boolean(id && sessionManager.isSessionRunning(id)));
        setStreamProgress(null);
        setRetryEvent(null);
        const finalActiveSessionId = sessionManager.getActiveSessionId();
        setRunningProcesses(
          finalActiveSessionId ? (sessionManager.getSession(finalActiveSessionId)?.processes ?? null) : null
        );
      }
    },
    [
      busy,
      editingQueue,
      sessionManager,
      pendingPermissionReply,
      handleExit,
      onRestart,
      refreshSkills,
      refreshSessionsList,
      loadVisibleMessages,
      navigateToSubView,
      resetToWelcome,
      resetStaticView,
      planMode,
      permissionMode,
      applyPromptPermissionMode,
      projectRoot,
      settingsFile,
      resolvedSettings.theme,
      refreshModelCatalog,
    ]
  );

  const handleInterrupt = useCallback(() => {
    if (compactionControllerRef.current) {
      compactionControllerRef.current.abort();
      return;
    }
    sessionManager.interruptActiveSession();
  }, [sessionManager]);

  const handleToggleProcessStdout = useCallback(() => {
    setShowProcessStdout(true);
  }, []);

  const handleDismissProcessStdout = useCallback(() => {
    setShowProcessStdout(false);
  }, []);

  const [transcriptMessages, setTranscriptMessages] = useState<SessionMessage[]>([]);
  const handleToggleTranscript = useCallback(() => {
    if (view === "transcript") {
      setView("chat");
      return;
    }
    const id = sessionManager.getActiveSessionId();
    if (!id) {
      setCommandNotice("No conversation to show.");
      return;
    }
    setTranscriptMessages(loadVisibleMessages(id));
    setView("transcript");
  }, [view, sessionManager, loadVisibleMessages]);

  const handleAdjustBashTimeout = useCallback(
    (deltaMs: number, processId: string) => sessionManager.adjustActiveBashTimeout(deltaMs, processId),
    [sessionManager]
  );

  const handleBackgroundBash = useCallback(
    () => (sessionManager as unknown as BackgroundBashSource).backgroundActiveBash?.() ?? null,
    [sessionManager]
  );

  const handlePermissionSettingsChange = useCallback(
    (target: PermissionSettingsEdit["target"], changes: PermissionSettingsChanges): string => {
      const { changed } = writePermissionSettingsChanges(target, changes, projectRoot);
      setResolvedSettings(resolveCurrentSettings(projectRoot, settingsFile));
      return changed
        ? `Permissions saved (${target === "project" ? "This Project" : "All Projects"})`
        : "Permissions unchanged";
    },
    [projectRoot, settingsFile]
  );

  const handleReasoningSummaryChange = useCallback(
    (selection: ReasoningSummaryMode, target: SettingsTarget): string => {
      const { changed } = writeReasoningSummarySelection(selection, projectRoot, target);
      setResolvedSettings(resolveCurrentSettings(projectRoot, settingsFile));
      return changed
        ? `Experimental settings saved (${target === "project" ? "This Project" : "All Projects"})`
        : "Experimental settings unchanged";
    },
    [projectRoot, settingsFile]
  );

  const handleModelConfigChange = useCallback(
    (selection: ModelConfigSelection, target: SettingsTarget): string => {
      const current = resolveCurrentSettings(projectRoot, settingsFile);
      const { changed } = writeModelConfigSelection(selection, current, projectRoot, target);
      // An explicit `/model` pick supersedes any `--model` startup override.
      sessionManager.clearModelOverride();
      const next = resolveCurrentSettings(projectRoot, settingsFile);
      setResolvedSettings(next);
      // Switching provider or model can change which roster is authoritative;
      // refetch so the next open shows that backend's ids, not the old ones.
      void refreshModelCatalog();

      if (!changed) {
        return "Model settings unchanged";
      }
      if (formatModelConfig(current) === formatModelConfig(next)) {
        return `Model settings saved (${target === "project" ? "This Project" : "All Projects"})`;
      }

      const activeSessionId = sessionManager.getActiveSessionId();
      const meta: MessageMeta = {
        isModelChange: true,
      };
      const content = `/model\n└ Set model to ${next.model} (${next.thinkingEnabled ? next.reasoningEffort : "no thinking"})`;

      if (activeSessionId) {
        sessionManager.addSessionSystemMessage(activeSessionId, content, true, meta);
        const activeSession = sessionManager.getSession(activeSessionId);
        setStatusLine(
          activeSession
            ? buildStatusLine(activeSession, next, {
                tokensPerSecond: streamRateRef.current.rate ?? undefined,
              })
            : ""
        );
      } else {
        const now = new Date().toISOString();
        setMessages((prev) => [
          ...prev,
          {
            id: crypto.randomUUID(),
            sessionId: "local",
            role: "system" as const,
            content,
            contentParams: null,
            messageParams: null,
            compacted: false,
            visible: true,
            createTime: now,
            updateTime: now,
            meta,
          },
        ]);
      }

      return `Model settings updated: ${formatModelConfig(current)} → ${formatModelConfig(next)}`;
    },
    [projectRoot, settingsFile, sessionManager, refreshModelCatalog]
  );

  const handleSubmit = useCallback(
    (submission: PromptSubmission) => {
      return handlePrompt(submission);
    },
    [handlePrompt]
  );

  const handlePlanImplementationChoice = useCallback(
    (choice: PlanImplementationChoice) => {
      const proposedPlan = pendingPlanImplementation;
      setPendingPlanImplementation(null);
      if (choice === "stay") {
        return;
      }
      applyPromptPermissionMode("default");
      if (choice === "clear-context" && proposedPlan) {
        void resetToWelcome().then(() => {
          handleSubmit({
            text: getClearContextImplementationPrompt(proposedPlan),
            imageUrls: [],
            planMode: false,
            permissionMode: "default",
          });
        });
        return;
      }
      if (choice === "implement" && proposedPlan) {
        handleSubmit({
          text: getImplementationPrompt(proposedPlan),
          imageUrls: [],
          planMode: false,
          permissionMode: "default",
        });
      }
    },
    [applyPromptPermissionMode, handleSubmit, pendingPlanImplementation, resetToWelcome]
  );

  const handleExitShortcut = useCallback(() => {
    void handleExit({ showCommand: false, showSummary: false });
  }, [handleExit]);

  const reloadActiveSessionView = useCallback(
    (sessionId: string): void => {
      resetStaticView(loadVisibleMessages(sessionId), { clearScreen: true });
    },
    [resetStaticView, loadVisibleMessages]
  );

  const handleSelectSession = useCallback(
    async (sessionId: string) => {
      setCommandNotice(null);
      try {
        // HKUDS history is loaded asynchronously; the synchronous page read
        // below must see a warm cache. Backends without prepareSession skip it.
        await (
          sessionManager as unknown as {
            prepareSession?: (id: string) => Promise<void>;
          }
        ).prepareSession?.(sessionId);
        sessionManager.setActiveSessionId(sessionId);
        // Replace Static and its replay resources before restoring the selected history.
        await resetStaticView(loadVisibleMessages(sessionId), { clearScreen: true });
        const session = sessionManager.getSession(sessionId);
        setStatusLine(
          session
            ? buildStatusLine(session, resolveCurrentSettings(projectRoot, settingsFile), {
                tokensPerSecond: streamRateRef.current.rate ?? undefined,
              })
            : ""
        );
        setRunningProcesses(session?.processes ?? null);
        setActiveStatus(session?.status ?? null);
        setActiveAskPermissions(session?.askPermissions);
        setPlanMode(
          session?.permissionMode === "plan" || (session?.permissionMode === undefined && session?.planMode === true)
        );
        setAutoAcceptEdits(session?.permissionMode === "accept_edits");
        setPendingPlanImplementation(null);
        if (pendingPermissionReply && pendingPermissionReply.sessionId !== sessionId) {
          setPendingPermissionReply(null);
        }
        await refreshSkills(sessionId);
      } catch (error) {
        // Hydration failed: surface the error and keep the current view.
        setErrorLine(
          `Could not open session: ${error instanceof Error ? error.message : String(error)}`
        );
      }
    },
    [
      sessionManager,
      loadVisibleMessages,
      resetStaticView,
      pendingPermissionReply,
      projectRoot,
      settingsFile,
      refreshSkills,
    ]
  );

  /**
   * Coordinated startup effect: handle --resume and --prompt together.
   * When both are present, resume the session first, then submit the prompt.
   */
  useEffect(() => {
    if (startupDoneRef.current) {
      return;
    }
    startupDoneRef.current = true;

    async function run() {
      try {
        // Step 1: Resume or fork a session if requested
        if (forkSessionId) {
          const fork = (
            sessionManager as unknown as {
              forkSessionAsync?: (id: string) => Promise<string>;
            }
          ).forkSessionAsync;
          const sessionId = fork ? await fork(forkSessionId) : sessionManager.forkSession(forkSessionId);
          await handleSelectSession(sessionId);
        } else if (resumeSessionId) {
          resumeSessionIdRef.current = true;
          if (resumeSessionId === true) {
            // Bare --resume — show session picker; prompt makes no sense here
            refreshSessionsList();
            navigateToSubView("session-list");
            return;
          }
          await handleSelectSession(resumeSessionId);
        }

        // Step 2: Submit prompt if provided
        if (initialPrompt && initialPrompt.trim()) {
          initialPromptSubmittedRef.current = true;
          handleSubmit({
            text: initialPrompt,
            imageUrls: [],
            selectedSkills: undefined,
          });
        }
      } catch (error) {
        setErrorLine(error instanceof Error ? error.message : String(error));
      }
    }

    void run();
  }, [
    forkSessionId,
    handleSubmit,
    handleSelectSession,
    initialPrompt,
    navigateToSubView,
    refreshSessionsList,
    resumeSessionId,
    sessionManager,
  ]);

  const handleDeleteSession = useCallback(
    async (id: string): Promise<void> => {
      const isActiveSession = sessionManager.getActiveSessionId() === id;

      // If the deleted session is the active one, clear the active session first
      if (isActiveSession) {
        sessionManager.setActiveSessionId(null);
      }

      sessionManager.deleteSession(id);
      refreshSessionsList();

      if (isActiveSession) {
        await resetToWelcome();
      }
    },
    [sessionManager, refreshSessionsList, resetToWelcome]
  );

  const handlePromptDraftApplied = useCallback((nonce: number) => {
    if (externalEditorDraftRef.current?.nonce === nonce) externalEditorDraftRef.current = null;
    // Consume the draft so remounting PromptInput cannot restore it again.
    setPromptDraft((draft) => (draft?.nonce === nonce ? null : draft));
  }, []);

  const handleUndoRestore = useCallback(
    async (target: QueueUndoTarget, restoreMode: UndoRestoreMode): Promise<void> => {
      const sessionId = sessionManager.getActiveSessionId();
      if (!sessionId) {
        setErrorLine("No active session to undo.");
        setView("chat");
        setShowWelcome(true);
        return;
      }

      if (target.queued) {
        if (restoreMode === "remove") {
          sessionManager.removeQueuedMessage(sessionId, target.message.id);
          setPromptDraft(savedQueueDraft.current);
          savedQueueDraft.current = null;
        } else if (restoreMode === "edit") {
          const queued = sessionManager.beginQueuedMessageEdit(sessionId, target.message.id);
          if (queued) {
            setEditingQueue({ sessionId, id: queued.id });
            setPromptDraft({
              nonce: Date.now(),
              text: queued.content.text ?? "",
              imageUrls: queued.content.imageUrls ?? [],
              selectedSkills: queued.content.skills,
              planMode: queued.content.planMode,
              permissionMode: queued.content.permissionMode,
            });
            applyPromptPermissionMode(queued.content.permissionMode ?? (queued.content.planMode ? "plan" : "default"));
          } else setErrorLine("This message is no longer pending.");
        }
        setView("chat");
        return;
      }
      if (sessionManager.isSessionRunning(sessionId)) return;
      const errors: string[] = [];
      const asyncRestore = sessionManager as unknown as {
        restoreSessionCodeAsync?: (id: string, messageId: string) => Promise<void>;
        restoreSessionConversationAsync?: (id: string, messageId: string) => Promise<SessionMessage[]>;
      };
      if (restoreMode === "code-and-conversation") {
        try {
          if (asyncRestore.restoreSessionCodeAsync) {
            await asyncRestore.restoreSessionCodeAsync.call(sessionManager, sessionId, target.message.id);
          } else {
            sessionManager.restoreSessionCode(sessionId, target.message.id);
          }
        } catch (error) {
          errors.push(`Code restore failed: ${error instanceof Error ? error.message : String(error)}`);
        }
      }

      let conversationRestored = false;
      try {
        if (asyncRestore.restoreSessionConversationAsync) {
          await asyncRestore.restoreSessionConversationAsync.call(sessionManager, sessionId, target.message.id);
        } else {
          sessionManager.restoreSessionConversation(sessionId, target.message.id);
        }
        conversationRestored = true;
      } catch (error) {
        errors.push(`Conversation restore failed: ${error instanceof Error ? error.message : String(error)}`);
      }

      refreshSessionsList();
      await refreshSkills(sessionId);
      setView("chat");
      setErrorLine(errors.length > 0 ? errors.join(" ") : null);
      if (conversationRestored) {
        setPromptDraft(buildPromptDraftFromSessionMessage(target.message, Date.now()));
      }
      reloadActiveSessionView(sessionId);
    },
    [applyPromptPermissionMode, reloadActiveSessionView, refreshSessionsList, refreshSkills, sessionManager]
  );

  const handleMessageEdit = useCallback(
    async (message: SessionMessage): Promise<void> => {
      const sessionId = sessionManager.getActiveSessionId();
      if (!sessionId) {
        setErrorLine("No active session to edit.");
        setView("chat");
        return;
      }
      if (sessionManager.isSessionRunning(sessionId)) {
        setErrorLine("History cannot be edited while a turn is running.");
        setView("chat");
        return;
      }
      const backend = sessionManager as unknown as {
        editSessionMessageAsync?: (id: string, messageId: string, text: string) => Promise<void>;
      };
      if (!backend.editSessionMessageAsync) {
        setErrorLine("This backend does not support editing message history.");
        setView("chat");
        return;
      }
      setExternalEditorRunning(true);
      setErrorLine(null);
      const original = message.content ?? "";
      try {
        await waitUntilRenderFlush();
        const text = await editInExternalEditor(original, projectRoot, (run) =>
          suspendTerminal(async () => {
            stdin.pause();
            await run();
          })
        );
        if (text !== original) {
          await backend.editSessionMessageAsync.call(sessionManager, sessionId, message.id, text);
          refreshSessionsList();
          reloadActiveSessionView(sessionId);
        }
        setView("chat");
      } catch (error) {
        setView("chat");
        setErrorLine(`Message edit failed: ${error instanceof Error ? error.message : String(error)}`);
      } finally {
        setExternalEditorRunning(false);
        stdin.resume();
        void waitUntilRenderFlush();
      }
    },
    [
      projectRoot,
      reloadActiveSessionView,
      refreshSessionsList,
      sessionManager,
      stdin,
      suspendTerminal,
      waitUntilRenderFlush,
    ]
  );

  const handleRawModeChange = useCallback(
    (nextMode: string, draft?: PromptDraft) => {
      if (draft && editingQueue) setPromptDraft(draft);
      const activeSessionId = sessionManager.getActiveSessionId();
      setMode(nextMode as RawMode);
      if (nextMode === RawMode.Lite || nextMode === RawMode.None) {
        try {
          writeRawMode(nextMode === RawMode.Lite ? "lite" : "normal");
        } catch {
          setErrorLine("Could not save display mode.");
        }
      }
      // Reset chat view state synchronously so the transition frame does not
      // re-render a stale welcome screen before handleSelectSession runs.
      setShowWelcome(false);
      setMessages([]);
      setWelcomeNonce((n) => n + 1);
      // Clear screen to remove stale formatted text.
      stdout.write(ANSI_CLEAR_SCREEN);

      setTimeout(() => {
        if (nextMode === RawMode.Raw) {
          const recentMessages = activeSessionId ? loadVisibleMessages(activeSessionId) : [];
          renderRawModeMessages(recentMessages, nextMode);
        } else if (activeSessionId) {
          // Switch to chat view to render messages.
          void resetStaticView(loadVisibleMessages(activeSessionId), { clearScreen: true });
        } else {
          // No active session: the dynamic welcome panel re-appears on its own.
          setShowWelcome(true);
        }
      }, 200);
    },
    [editingQueue, loadVisibleMessages, resetStaticView, sessionManager, setMode, stdout]
  );

  useEffect(() => {
    if (!stdout?.isTTY) {
      return;
    }
    if (columns <= 0) {
      return;
    }
    if (lastRenderedColumnsRef.current === null) {
      lastRenderedColumnsRef.current = columns;
      return;
    }
    if (lastRenderedColumnsRef.current === columns) {
      return;
    }
    lastRenderedColumnsRef.current = columns;

    if (mode === RawMode.Raw) {
      // In raw mode, re-render recent messages directly to stdout at the new width.
      // Use direct stdout instead of writeRef to avoid Ink interference.
      stdout.write(ANSI_CLEAR_SCREEN);
      const activeSessionId = sessionManager.getActiveSessionId();
      const recentMessages = activeSessionId ? loadVisibleMessages(activeSessionId) : [];
      renderRawModeMessages(recentMessages, mode);
      return;
    }

    const activeSessionId = sessionManager.getActiveSessionId();
    const nextMessages = activeSessionId && !busy ? loadVisibleMessages(activeSessionId) : messagesRef.current;

    if (!busy && nextMessages.length === 0) {
      // Welcome-only screen: clear and remount the static splash at the new
      // width, so border rows wrapped at the old width cannot linger above the
      // prompt.
      writeRef.current(ANSI_CLEAR_SCREEN);
      setWelcomeNonce((n) => n + 1);
      return;
    }

    // Force full redraw on terminal resize to avoid stale wrapped rows.
    writeRef.current(ANSI_CLEAR_SCREEN);

    setMessages([]);
    setShowWelcome(false);
    setWelcomeNonce((n) => n + 1);

    setTimeout(() => {
      setMessages(nextMessages);
      setShowWelcome(true);
    }, 0);
  }, [busy, mode, sessionManager, columns, stdout, loadVisibleMessages]);

  const screenWidth = useMemo(() => columns ?? stdout?.columns ?? 80, [columns, stdout]);
  const screenHeight = useMemo(() => rows ?? stdout?.rows ?? 24, [rows, stdout]);
  const getSessionInfo = useCallback((): SessionInfo | null => {
    const activeSessionId = sessionManager.getActiveSessionId();
    const settings = resolveCurrentSettings(projectRoot, settingsFile);
    const model = settings.model || "";
    const thinkingEnabled = settings.thinkingEnabled;
    const reasoningEffort = settings.reasoningEffort;
    const maxContextTokens = settings.contextWindow;
    if (!activeSessionId) {
      return {
        activeSessionId: null,
        messageCount: 0,
        requestCount: 0,
        totalTokens: 0,
        activeTokens: 0,
        maxContextTokens,
        model,
        thinkingEnabled,
        reasoningEffort,
        toolUsage: {},
      };
    }
    const session = sessionManager.getSession(activeSessionId);
    const messages = sessionManager.listSessionMessages(activeSessionId);
    const usage = session?.usage;
    const totalTokens =
      usage && typeof (usage as { total_tokens?: unknown }).total_tokens === "number"
        ? ((usage as { total_tokens: number }).total_tokens ?? 0)
        : 0;
    const requestCount =
      usage && typeof (usage as { total_reqs?: unknown }).total_reqs === "number"
        ? ((usage as { total_reqs: number }).total_reqs ?? 0)
        : 0;
    const toolUsage: Record<string, number> = {};
    for (const msg of messages) {
      if (msg.role === "tool" && msg.meta?.function) {
        const fn = msg.meta.function as { name?: string };
        if (fn.name) {
          toolUsage[fn.name] = (toolUsage[fn.name] || 0) + 1;
        }
      }
    }
    return {
      activeSessionId,
      messageCount: messages.length,
      requestCount,
      totalTokens,
      activeTokens: session?.activeTokens ?? 0,
      maxContextTokens,
      model,
      thinkingEnabled,
      reasoningEffort,
      toolUsage,
    };
  }, [sessionManager, projectRoot, settingsFile]);
  const statusLineSegments = useStatusLine(resolvedSettings.statusline, projectRoot, getSessionInfo);
  const promptHistory = useMemo(() => buildPromptHistory(messages), [messages]);
  const getPromptHistory = useMemo(() => {
    if (!activeSessionId || truncatedSessionId !== activeSessionId) return () => promptHistory;
    // Recall and search can reach prompts outside the terminal replay window.
    let history: string[] | undefined;
    return () => (history ??= buildPromptHistory(sessionManager.listSessionMessages(activeSessionId)));
  }, [activeSessionId, truncatedSessionId, promptHistory, sessionManager]);
  // Walk the whole transcript once per message-list change, not once per
  // render: the status line and spinner re-render several times per second.
  const expandedThinkingId = useMemo(() => findExpandedThinkingId(messages), [messages]);
  const pendingQuestion = useMemo(() => {
    const question = findPendingAskUserQuestion(messages, activeStatus);
    if (question || activeStatus !== "waiting_for_user" || !activeSessionId || truncatedSessionId !== activeSessionId) {
      return question;
    }
    return findPendingAskUserQuestion(sessionManager.listSessionMessages(activeSessionId), activeStatus);
  }, [activeStatus, messages, activeSessionId, truncatedSessionId, sessionManager]);
  const shouldShowQuestionPrompt = Boolean(pendingQuestion && !dismissedQuestionIds.has(pendingQuestion.messageId));
  const pendingPromptDialog =
    !busy &&
    !editingQueue &&
    Boolean(
      shouldShowQuestionPrompt ||
      (activeStatus === "ask_permission" && activeAskPermissions?.length && !pendingPermissionReply) ||
      pendingPlanImplementation
    );

  const loadingText = useMemo(
    () =>
      compacting
        ? "Compacting conversation..."
        : busy
          ? buildLoadingText({
              progress: streamProgress,
              retry: retryEvent,
              processes: runningProcesses,
              screenWidth,
              now: Date.now(),
            })
          : null,
    // eslint-disable-next-line react-hooks/exhaustive-deps -- nowTick forces periodic recalculation for spinner animation
    [compacting, busy, streamProgress, retryEvent, runningProcesses, nowTick, screenWidth]
  );

  const welcomeItem: SessionMessage = useMemo(
    () => ({
      id: "__welcome__",
      sessionId: "",
      role: "system",
      content: "",
      contentParams: null,
      messageParams: null,
      compacted: false,
      visible: true,
      createTime: "",
      updateTime: "",
    }),
    []
  );
  // The splash belongs to the static transcript: Ink writes it once and never
  // redraws it. Keeping it out of the live frame avoids the viewport-overflow
  // erase bug that left ghost copies above the logo on Windows terminals.
  const showWelcomePanel = showWelcome && view === "chat" && messages.length === 0;
  // `/context`, `/cost` and `/status` are read-only reports over live session
  // state, so they are computed only while their view is open and stay current.
  const infoSessionId =
    view === "context" || view === "cost" || view === "status"
      ? sessionManager.getActiveSessionId()
      : null;
  const infoEntry = infoSessionId ? sessionManager.getSession(infoSessionId) : null;
  const infoSettings = resolveCurrentSettings(projectRoot, settingsFile);
  const infoMessages = infoSessionId ? sessionManager.listSessionMessages(infoSessionId) : [];
  const contextReport =
    view === "context"
      ? buildContextReport({
          entry: infoEntry ?? null,
          settings: infoSettings,
          messages: infoMessages,
        })
      : [];
  const costReport = view === "cost" ? buildCostReport(infoEntry ?? null) : [];
  const helpReport = view === "help" ? buildHelpReport() : [];
  const statusReport =
    view === "status"
      ? buildStatusReport({
          entry: infoEntry ?? null,
          sessionId: infoSessionId,
          projectRoot,
          settings: infoSettings,
          messages: infoMessages,
          mcpStatuses,
        })
      : [];
  const deepcodeHome = process.env.DEEPCODE_HOME?.trim() || path.join(os.homedir(), ".deepcode");
  const doctorReport =
    view === "doctor"
      ? buildDoctorReport({
          nodeVersion: process.version,
          platform: process.platform,
          arch: process.arch,
          projectRoot,
          projectTrusted,
          settingsPath: settingsFile ?? path.join(deepcodeHome, "settings.json"),
          sessionId: sessionManager.getActiveSessionId(),
          settings: infoSettings,
          skillCount: skills.length,
          mcpStatuses,
        })
      : [];
  const configReport = view === "config" ? buildConfigReport(resolvedSettings) : [];
  const statuslineReport = view === "statusline" ? buildStatuslineReport(resolvedSettings) : [];
  const settingsEditPath = useMemo(() => {
    if (settingsFile) return settingsFile;
    const projectPath = getProjectSettingsPath(projectRoot);
    return fs.existsSync(projectPath) ? projectPath : getUserSettingsPath();
  }, [settingsFile, projectRoot]);

  // Loaders for the management panels. They read the live active session so a
  // poll after a session switch follows the conversation that is open now.
  const loadTasksView = useCallback(async () => {
    const id = sessionManager.getActiveSessionId();
    if (!id) throw new Error("No active conversation.");
    const [tasks, shells, agents] = await Promise.all([
      sessionManager.listTasks(id),
      sessionManager.listBackgroundShells(id),
      sessionManager.listAgents(id),
    ]);
    return { tasks, shells, agents };
  }, [sessionManager]);
  const loadWorkflowsView = useCallback(async () => {
    const id = sessionManager.getActiveSessionId();
    if (!id) throw new Error("No active conversation.");
    return sessionManager.listWorkflowRuns(id);
  }, [sessionManager]);
  const loadAgentsView = useCallback(async () => {
    const id = sessionManager.getActiveSessionId();
    if (!id) throw new Error("No active conversation.");
    return sessionManager.listAgents(id);
  }, [sessionManager]);
  const loadHooksView = useCallback(async () => {
    const id = sessionManager.getActiveSessionId();
    if (!id) throw new Error("No active conversation.");
    return sessionManager.listHooks(id);
  }, [sessionManager]);
  const approveHooksView = useCallback(async () => {
    const id = sessionManager.getActiveSessionId();
    if (!id) throw new Error("No active conversation.");
    return sessionManager.approveHooks(id);
  }, [sessionManager]);
  const loadMemoryView = useCallback(async () => {
    const id = sessionManager.getActiveSessionId();
    if (!id) throw new Error("No active conversation.");
    return sessionManager.listMemory(id);
  }, [sessionManager]);

  const editMemoryTopic = useCallback(
    async (name: string): Promise<{ ok: boolean; message: string }> => {
      const id = sessionManager.getActiveSessionId();
      if (!id) return { ok: false, message: "No active conversation." };
      const existing = await sessionManager.readMemory(id, name);
      if (existing.status === "refused") {
        return { ok: false, message: existing.reason || "Refused topic path." };
      }
      const original = existing.status === "ok" ? existing.text : "";
      let text = original;
      setExternalEditorRunning(true);
      try {
        await waitUntilRenderFlush();
        text = await editInExternalEditor(original, projectRoot, (run) =>
          suspendTerminal(async () => {
            stdin.pause();
            await run();
          })
        );
      } catch (error) {
        return { ok: false, message: `Edit failed: ${error instanceof Error ? error.message : String(error)}` };
      } finally {
        setExternalEditorRunning(false);
        stdin.resume();
        void waitUntilRenderFlush();
      }
      if (text === original) {
        return { ok: true, message: `${name} unchanged.` };
      }
      if (!text.trim()) {
        return { ok: false, message: "Empty memory topic was not saved." };
      }
      try {
        await sessionManager.writeMemory(id, name, text);
      } catch (error) {
        return { ok: false, message: `Edit failed: ${error instanceof Error ? error.message : String(error)}` };
      }
      return { ok: true, message: `Saved ${name} (${text.length} chars).` };
    },
    [projectRoot, sessionManager, stdin, suspendTerminal, waitUntilRenderFlush]
  );

  const editSettingsFile = useCallback(async (): Promise<{ ok: boolean; message: string }> => {
    let original = "";
    try {
      original = fs.readFileSync(settingsEditPath, "utf8");
    } catch (error) {
      if ((error as NodeJS.ErrnoException).code !== "ENOENT") {
        return { ok: false, message: `Edit failed: ${error instanceof Error ? error.message : String(error)}` };
      }
    }
    let text = original;
    setExternalEditorRunning(true);
    try {
      await waitUntilRenderFlush();
      text = await editInExternalEditor(original, projectRoot, (run) =>
        suspendTerminal(async () => {
          stdin.pause();
          await run();
        })
      );
    } catch (error) {
      return { ok: false, message: `Edit failed: ${error instanceof Error ? error.message : String(error)}` };
    } finally {
      setExternalEditorRunning(false);
      stdin.resume();
      void waitUntilRenderFlush();
    }
    if (text === original) {
      return { ok: true, message: "Settings unchanged." };
    }
    try {
      const parsed: unknown = JSON.parse(text);
      if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
        return { ok: false, message: "Edit failed: settings must be a JSON object." };
      }
    } catch (error) {
      return { ok: false, message: `Edit failed: invalid JSON (${error instanceof Error ? error.message : String(error)}).` };
    }
    try {
      fs.writeFileSync(settingsEditPath, text, "utf8");
    } catch (error) {
      return { ok: false, message: `Edit failed: ${error instanceof Error ? error.message : String(error)}` };
    }
    setResolvedSettings(resolveCurrentSettings(projectRoot, settingsFile));
    return { ok: true, message: `Saved ${settingsEditPath}. Changes apply to new turns.` };
  }, [projectRoot, settingsEditPath, settingsFile, stdin, suspendTerminal, waitUntilRenderFlush]);

  const staticItems = useMemo(
    () => (mode === RawMode.Raw ? [] : showWelcomePanel ? [welcomeItem, ...messages] : messages),
    [mode, showWelcomePanel, welcomeItem, messages]
  );
  // When the first turn commits, drop the splash and reset the static buffer:
  // shrinking the list in place would leave Ink's positional index past the
  // history, and the reset also removes the panel from the screen.
  const welcomeWasShownRef = useRef(false);
  useEffect(() => {
    if (showWelcomePanel) {
      welcomeWasShownRef.current = true;
      return;
    }
    if (!welcomeWasShownRef.current || messages.length === 0) {
      return;
    }
    welcomeWasShownRef.current = false;
    stdout.write(ANSI_CLEAR_SCREEN);
    setShowWelcome(false);
    setWelcomeNonce((n) => n + 1);
  }, [showWelcomePanel, messages.length, stdout]);
  const promptCursorLayoutKey = useMemo(() => {
    const lastStaticItem = staticItems.at(-1);
    return [
      view,
      busy ? "busy" : "idle",
      statusLine,
      errorLine ?? "",
      commandNotice ?? "",
      showProcessStdout ? "stdout" : "main",
      activeStatus ?? "",
      staticItems.length,
      historyRenderRevision,
      lastStaticItem?.id ?? "",
      lastStaticItem?.updateTime ?? "",
      ...queuedTargets.map(
        ({ message, queued }) => `${message.id}:${message.content}:${queued?.content.imageUrls?.length ?? 0}`
      ),
      shouldShowQuestionPrompt ? (pendingQuestion?.messageId ?? "") : "",
      activeAskPermissions?.length ?? 0,
      pendingPermissionReply ? "pending-permission-reply" : "no-pending-permission-reply",
    ].join("\u001E");
  }, [
    activeAskPermissions,
    activeStatus,
    busy,
    commandNotice,
    errorLine,
    pendingPermissionReply,
    pendingQuestion,
    queuedTargets,
    shouldShowQuestionPrompt,
    showProcessStdout,
    staticItems,
    historyRenderRevision,
    statusLine,
    view,
  ]);

  const handleQuestionAnswers = useCallback(
    (answers: AskUserQuestionAnswers) => {
      void handlePrompt({
        text: formatAskUserQuestionAnswers(answers),
        imageUrls: [],
        isAnswers: true,
      });
    },
    [handlePrompt]
  );

  const handleQuestionCancel = useCallback(() => {
    if (!pendingQuestion) {
      return;
    }
    setDismissedQuestionIds((prev) => new Set(prev).add(pendingQuestion.messageId));
    sessionManager.interruptSession(pendingQuestion.sessionId);
  }, [pendingQuestion, sessionManager]);

  const handlePermissionResult = useCallback(
    (result: PermissionPromptResult) => {
      const sessionId = sessionManager.getActiveSessionId();
      if (!sessionId) {
        return;
      }
      setPromptDraft(externalEditorDraftRef.current);
      if (result.permissions.some(({ permission }) => permission === "deny")) {
        setPendingPermissionReply({ sessionId, result });
        setStatusLine("Permission denied. Add a reply, then press Enter to continue.");
        sessionManager.denySessionPermission(sessionId);
        return;
      }
      void handlePrompt({
        text: "/continue",
        imageUrls: [],
        command: "continue",
        ...result,
      });
    },
    [handlePrompt, sessionManager]
  );

  const handlePermissionCancel = useCallback(() => {
    sessionManager.interruptActiveSession();
    setActiveStatus("interrupted");
    setActiveAskPermissions(undefined);
    setPromptDraft(externalEditorDraftRef.current);
    refreshSessionsList();
  }, [refreshSessionsList, sessionManager]);

  if (mode === RawMode.Raw) {
    return <RawModeExitPrompt onExit={(prev) => handleRawModeChange(prev)} />;
  }

  // The kernel starts MCP servers lazily on the first turn; surface that wait
  // so a slow handshake does not look like a frozen prompt.
  const mcpStartingCount = mcpStatuses.filter((status) => status.status === "starting").length;
  const mcpHint = mcpStartingCount > 0 ? `MCP starting ${mcpStartingCount}` : undefined;

  return (
    <Box flexDirection="column" width={screenWidth}>
      <StaticMessageHistory
        key={welcomeNonce}
        messages={staticItems}
        width={screenWidth}
        isExiting={isExiting}
        onItemsRendered={handleHistoryRendered}
      >
        {(item, imagePreviews) => {
          if (item.id === "__welcome__") {
            return (
              <WelcomeScreen
                key={item.id}
                projectRoot={projectRoot}
                settings={resolvedSettings}
                skills={skills}
                width={screenWidth}
              />
            );
          }
          return (
            <MessageView
              key={item.id}
              message={item}
              projectRoot={projectRoot}
              collapsed={isCollapsedThinking(item, expandedThinkingId)}
              width={screenWidth}
              imagePreviews={imagePreviews}
              permanentImages
            />
          );
        }}
      </StaticMessageHistory>
      {view === "chat" &&
        queuedTargets.map(({ message }) => (
          <MessageView key={message.id} message={message} projectRoot={projectRoot} width={screenWidth} />
        ))}
      {livePlan && view === "chat" && !isExiting ? (
        <PlanPanel plan={livePlan} width={screenWidth} />
      ) : null}
      {(busy || statusLine || mcpHint) && !isExiting ? (
        <StatusLine busy={busy || Boolean(mcpHint)} text={statusLine} hint={mcpHint} width={screenWidth} />
      ) : null}
      {commandNotice && !isExiting ? (
        <Box>
          <Text dimColor>{commandNotice}</Text>
        </Box>
      ) : null}
      {errorLine ? (
        <Box>
          <Text color="red">Error: {errorLine}</Text>
        </Box>
      ) : null}
      {isExiting ? (
        exitSummary ? null : (
          <Text dimColor>Exiting…</Text>
        )
      ) : showProcessStdout ? (
        <ProcessStdoutView
          key={activeSessionId}
          items={processOutputItems}
          processStdoutRef={processStdoutRef}
          onDismiss={handleDismissProcessStdout}
          onAdjustTimeout={handleAdjustBashTimeout}
          screenWidth={screenWidth}
          screenHeight={screenHeight}
        />
      ) : view === "session-list" ? (
        <SessionList
          sessions={sessions}
          onSelect={(id) => void handleSelectSession(id)}
          onCancel={() => setView("chat")}
          onDelete={(id) => {
            void handleDeleteSession(id);
          }}
          onRename={(id, newName) => {
            if (sessionManager.renameSession(id, newName)) {
              refreshSessionsList();
              setStatusLine(`Session renamed to "${newName}".`);
            } else {
              setErrorLine("Failed to rename session.");
            }
          }}
        />
      ) : view === "undo" ? (
        <UndoSelector
          targets={undoTargets}
          busy={busy}
          onSelect={(target, restoreMode) => void handleUndoRestore(target, restoreMode)}
          onCancel={() => {
            setPromptDraft(savedQueueDraft.current);
            savedQueueDraft.current = null;
            setView("chat");
          }}
        />
      ) : view === "message-edit" ? (
        <MessageEditSelector
          messages={editTargets}
          busy={busy}
          onSelect={(message) => void handleMessageEdit(message)}
          onCancel={() => {
            setPromptDraft(savedQueueDraft.current);
            savedQueueDraft.current = null;
            setView("chat");
          }}
        />
      ) : view === "help" ? (
        <SessionInfoPanel title="Deep Code help" lines={helpReport} onCancel={() => setView("chat")} />
      ) : view === "status" ? (
        <SessionInfoPanel title="Status" lines={statusReport} onCancel={() => setView("chat")} />
      ) : view === "doctor" ? (
        <SessionInfoPanel title="Doctor" lines={doctorReport} onCancel={() => setView("chat")} />
      ) : view === "context" ? (
        <SessionInfoPanel title="Context usage" lines={contextReport} onCancel={() => setView("chat")} />
      ) : view === "cost" ? (
        <SessionInfoPanel title="Token usage" lines={costReport} onCancel={() => setView("chat")} />
      ) : view === "mcp-status" ? (
        <McpStatusList
          statuses={mcpStatuses}
          onCancel={() => setView("chat")}
          onReconnect={(name) => {
            const latest = resolveCurrentSettings(projectRoot, settingsFile);
            void sessionManager.reconnectMcpServer(name, latest.mcpServers?.[name]);
          }}
          onSetEnabled={(name, enabled) => {
            const source = sessionManager as unknown as McpCommandSource;
            return Promise.resolve(source.setMcpServerEnabled?.(name, enabled)).then(
              async () => {
                await source.refreshMcpStatus?.();
                setMcpStatuses(sessionManager.getMcpStatus());
                return `${enabled ? "Enabled" : "Disabled"} ${name}`;
              }
            );
          }}
          onRemove={(name) => {
            const source = sessionManager as unknown as McpCommandSource;
            const scope =
              mcpStatuses.find((status) => status.name === name)?.source === "project"
                ? "project"
                : "user";
            return Promise.resolve(source.removeMcpServer?.(name, scope)).then(async () => {
              await source.refreshMcpStatus?.();
              setMcpStatuses(sessionManager.getMcpStatus());
              return `Removed ${name}`;
            });
          }}
          onLogin={(name) => {
            const source = sessionManager as unknown as McpCommandSource;
            return Promise.resolve(source.startMcpOauth?.(name)).then(async (flow) => {
              await source.refreshMcpStatus?.();
              setMcpStatuses(sessionManager.getMcpStatus());
              return flow?.authorizationUrl
                ? `Open to authorize: ${flow.authorizationUrl}`
                : flow?.error
                  ? `OAuth failed: ${flow.error}`
                  : `OAuth flow started for ${name} (${flow?.status ?? "pending"})`;
            });
          }}
          onDescribe={(name) => {
            const source = sessionManager as unknown as McpCommandSource;
            if (!source.describeMcpServer) {
              return Promise.resolve({ ok: false, prompts: [], resources: [], error: "Unsupported" });
            }
            return source.describeMcpServer(name).then(
              (result): McpDescribeDetail => ({
                ok: result.ok,
                prompts: result.prompts,
                resources: result.resources,
                ...(result.error ? { error: result.error } : {}),
              })
            );
          }}
          onInvokePrompt={(name, prompt, args) => {
            const source = sessionManager as unknown as McpCommandSource;
            if (!source.getMcpPrompt) {
              return Promise.resolve({ ok: false, text: "", error: "Unsupported" });
            }
            return source.getMcpPrompt(name, prompt, args).then((result) => ({
              ok: result.ok,
              text: result.ok ? renderPromptMessages(result.messages, result.description) : "",
              ...(result.error ? { error: result.error } : {}),
            }));
          }}
          onReadResource={(name, uri) => {
            const source = sessionManager as unknown as McpCommandSource;
            if (!source.readMcpResource) {
              return Promise.resolve({ ok: false, text: "", error: "Unsupported" });
            }
            return source.readMcpResource(name, uri).then((result) => ({
              ok: result.ok,
              text: result.ok ? renderResourceContents(result.contents) : "",
              ...(result.error ? { error: result.error } : {}),
            }));
          }}
          onInsertText={(text) => {
            setPromptDraft({ nonce: Date.now(), text, imageUrls: [] });
            setView("chat");
          }}
        />
      ) : view === "transcript" ? (
        <TranscriptPanel messages={transcriptMessages} onClose={() => setView("chat")} />
      ) : view === "tasks" ? (
        <TasksPanel load={loadTasksView} busy={busy} onCancel={() => setView("chat")} />
      ) : view === "workflows" ? (
        <WorkflowsPanel load={loadWorkflowsView} onCancel={() => setView("chat")} />
      ) : view === "agents" ? (
        <AgentsPanel load={loadAgentsView} onCancel={() => setView("chat")} />
      ) : view === "hooks" ? (
        <HooksPanel load={loadHooksView} approve={approveHooksView} onCancel={() => setView("chat")} />
      ) : view === "memory" ? (
        <MemoryPanel load={loadMemoryView} onEdit={editMemoryTopic} onCancel={() => setView("chat")} />
      ) : view === "config" ? (
        <SettingsPanel
          kind="config"
          lines={configReport}
          settingsPath={settingsEditPath}
          onEdit={editSettingsFile}
          onCancel={() => setView("chat")}
        />
      ) : view === "statusline" ? (
        <SettingsPanel
          kind="statusline"
          lines={statuslineReport}
          settingsPath={settingsEditPath}
          onEdit={editSettingsFile}
          onCancel={() => setView("chat")}
        />
      ) : shouldShowQuestionPrompt && pendingQuestion && !busy && !editingQueue && !externalEditorRunning ? (
        <AskUserQuestionPrompt
          questions={pendingQuestion.questions}
          onSubmit={handleQuestionAnswers}
          onCancel={handleQuestionCancel}
        />
      ) : activeStatus === "ask_permission" &&
        activeAskPermissions &&
        activeAskPermissions.length > 0 &&
        !pendingPermissionReply &&
        !externalEditorRunning &&
        !editingQueue &&
        !busy ? (
        <PermissionPrompt
          key={sessionManager.getActiveSessionId()}
          requests={activeAskPermissions}
          planMode={sessionManager.getSession(sessionManager.getActiveSessionId() ?? "")?.planMode === true}
          onSubmit={handlePermissionResult}
          onCancel={handlePermissionCancel}
        />
      ) : pendingPlanImplementation && !busy && !editingQueue && !externalEditorRunning ? (
        <PlanImplementationPrompt onSelect={handlePlanImplementationChoice} />
      ) : (
        <PromptInput
          key={sessionManager.getActiveSessionId() ?? "new"}
          projectRoot={projectRoot}
          projectTrusted={projectTrusted}
          screenWidth={screenWidth}
          skills={skills}
          modelConfig={resolvedSettings}
          modelOptions={modelOptions}
          reasoningSummary={resolvedSettings.experimental.reasoningSummary}
          promptHistory={promptHistory}
          getPromptHistory={getPromptHistory}
          busy={busy}
          pendingMessageCount={queuedTargets.filter(({ message }) => message.id !== preparingPromptId).length}
          cursorLayoutKey={promptCursorLayoutKey}
          loadingText={loadingText}
          promptDraft={promptDraft}
          onExternalEditorChange={(running, draft) => {
            setExternalEditorRunning(running);
            if (!running && draft && pendingPromptDialog) {
              externalEditorDraftRef.current = draft;
              setPromptDraft(draft);
            }
          }}
          onPromptDraftApplied={handlePromptDraftApplied}
          editingQueuedMessage={Boolean(editingQueue)}
          onCancelQueueEdit={() => {
            if (editingQueue) sessionManager.finishQueuedMessageEdit(editingQueue.sessionId, editingQueue.id);
            setEditingQueue(null);
            setPromptDraft(
              savedQueueDraft.current
                ? { ...savedQueueDraft.current, nonce: Date.now() }
                : { nonce: Date.now(), text: "", imageUrls: [] }
            );
            if (savedQueueDraft.current) {
              applyPromptPermissionMode(
                savedQueueDraft.current.permissionMode ?? (savedQueueDraft.current.planMode ? "plan" : "default")
              );
            }
            savedQueueDraft.current = null;
          }}
          onSubmit={handleSubmit}
          onModelConfigChange={handleModelConfigChange}
          onReasoningSummaryChange={handleReasoningSummaryChange}
          onPermissionSettingsChange={handlePermissionSettingsChange}
          onRawModeChange={handleRawModeChange}
          onInterrupt={handleInterrupt}
          onToggleProcessStdout={handleToggleProcessStdout}
          onToggleTranscript={handleToggleTranscript}
          hasProcessOutput={Boolean(runningProcesses && runningProcesses.size > 0)}
          onBackgroundProcess={handleBackgroundBash}
          onExitShortcut={handleExitShortcut}
          placeholder="Type your message..."
          statusLineSegments={statusLineSegments}
          statusLineSeparator={resolvedSettings.statusline.separator}
          planMode={planMode}
          onPlanModeChange={(enabled) => {
            setPlanMode(enabled);
            if (enabled) setAutoAcceptEdits(false);
          }}
          autoAcceptEdits={autoAcceptEdits}
          configuredBaseLabel={configuredBaseLabel}
          sandboxStatus={sandboxStatus}
          onCyclePermissionMode={handleCyclePermissionMode}
          onPermissionModeChange={applyPromptPermissionMode}
        />
      )}
    </Box>
  );
}

export default App;
