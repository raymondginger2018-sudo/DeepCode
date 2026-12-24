import { randomUUID } from "node:crypto";
import { readFileSync } from "node:fs";
import { homedir } from "node:os";
import { resolve } from "node:path";

import { resolveCurrentSettings } from "@deepcode-core-real/settings";

import { runApp } from "./app-entry";
import { fetchLatestReleaseVersion, isNewerVersion } from "../../cli/src/ui/core/version-update";
import { HELP_TEXT, parseArgs } from "./entry/args";
import {
  buildHeadlessResult,
  emitNewMessages,
  formatStreamJsonEvent,
  parseStreamJsonPrompts,
} from "./entry/headless-output";
import { materializeSettingsArg } from "./entry/settings-file";
import {
  registerTuiWindow,
  stopTuiService,
  unregisterTuiWindow,
} from "./entry/cold-start";
import {
  buildLaunchSpec,
  readKernelVersion,
  resolvePython,
  resolveRepoRoot,
} from "./entry/python";
import { ensureProject } from "./entry/project";
import { ConnectionManager } from "./runtime/connection";
import type { Thread, Turn, TurnSnapshot } from "./runtime/protocol";
import { replayThreadEvents } from "./runtime/replay";
import { resolveExecutionPermissionMode } from "./core-adapter/permission-mode";
import { setHkuRuntime } from "./runtime/runtime";
import { ThreadStore } from "./runtime/store";

function log(message: string): void {
  process.stderr.write(`[hku] ${message}\n`);
}

/** Informational ``tools`` list for the headless init event. */
const HEADLESS_DEFAULT_TOOLS = [
  "bash",
  "read",
  "write",
  "edit",
  "glob",
  "grep",
  "web_fetch",
  "web_search",
  "notebook_edit",
  "apply_patch",
  "update_plan",
  "spawn_agent",
] as const;

/** Kernel-side MCP server fields (mirrors `core/application/mcp_service.py`). */
const MCP_SERVER_FIELDS = new Set([
  "type",
  "command",
  "args",
  "cwd",
  "env",
  "envVars",
  "requiredEnvVars",
  "credentialEnv",
  "url",
  "auth",
  "headers",
  "envHttpHeaders",
  "envUrlParams",
  "bearerTokenEnvVar",
  "bearerTokenCredential",
  "enabled",
  "required",
  "supportsParallelToolCalls",
  "startupTimeoutSeconds",
  "toolTimeoutSeconds",
  "enabledTools",
  "disabledTools",
  "approvalMode",
  "tools",
  "description",
]);

/** Parse `--mcp-config` (a file path or inline JSON in Claude's shape). */
function parseMcpConfigOption(value: string): Record<string, unknown> {
  const text = value.trim().startsWith("{")
    ? value
    : readFileSync(resolve(value.replace(/^~(?=$|[\\/])/, homedir())), "utf8");
  let parsed: unknown;
  try {
    parsed = JSON.parse(text);
  } catch (error) {
    throw new Error(
      `--mcp-config is not valid JSON: ${error instanceof Error ? error.message : String(error)}`,
    );
  }
  if (parsed === null || typeof parsed !== "object" || Array.isArray(parsed)) {
    throw new Error("--mcp-config must contain a JSON object");
  }
  const record = parsed as Record<string, unknown>;
  const servers = record.mcpServers ?? record.mcp_servers ?? record;
  if (servers === null || typeof servers !== "object" || Array.isArray(servers)) {
    throw new Error('--mcp-config "mcpServers" must be an object of server definitions');
  }
  return servers as Record<string, unknown>;
}

/** Normalize one Claude-style entry to the kernel's stored server shape. */
function normalizeMcpServerConfig(name: string, definition: unknown): Record<string, unknown> {
  if (definition === null || typeof definition !== "object" || Array.isArray(definition)) {
    throw new Error(`--mcp-config server ${name} must be an object`);
  }
  const source = { ...(definition as Record<string, unknown>) };
  if (source.type === "http") source.type = "streamableHttp";
  if (source.type === undefined) {
    if (typeof source.command === "string" && source.command.length > 0) source.type = "stdio";
    else if (typeof source.url === "string" && source.url.length > 0) source.type = "streamableHttp";
    else throw new Error(`--mcp-config server ${name} needs "command" or "url"`);
  }
  if (source.type === "stdio" && typeof source.command !== "string") {
    throw new Error(`--mcp-config server ${name}: stdio needs a "command"`);
  }
  if (
    (source.type === "sse" || source.type === "streamableHttp") &&
    typeof source.url !== "string"
  ) {
    throw new Error(`--mcp-config server ${name}: HTTP transport needs a "url"`);
  }
  const cleaned: Record<string, unknown> = {};
  for (const [key, entry] of Object.entries(source)) {
    if (MCP_SERVER_FIELDS.has(key)) cleaned[key] = entry;
  }
  if (source.disabled === true) cleaned.enabled = false;
  if (!("enabled" in cleaned)) cleaned.enabled = true;
  return cleaned;
}

/** Drain piped stdin (``--input-format stream-json`` carries the prompts). */
function readStdin(): Promise<string> {
  return new Promise((resolveInput, rejectInput) => {
    const chunks: Buffer[] = [];
    process.stdin.on("data", (chunk: Buffer) => chunks.push(chunk));
    process.stdin.on("end", () => resolveInput(Buffer.concat(chunks).toString("utf8")));
    process.stdin.on("error", rejectInput);
  });
}

async function main(): Promise<void> {
  const parsed = parseArgs(process.argv.slice(2));
  if (parsed.help) {
    console.log(HELP_TEXT);
    process.exit(0);
  }
  const args = parsed.args;
  const settingsArg = materializeSettingsArg(args.settings);
  const settingsFile = settingsArg.file;
  const workspace = resolve(args.project);
  // ``--add-dir`` entries resolve the way the kernel would: ``~`` expands and
  // a relative path is read from the workspace, then the list is persisted on
  // the thread so a resumed session keeps the same write fence.
  const additionalDirectories = args.addDir.map((dir) =>
    resolve(workspace, dir.replace(/^~(?=$|[\\/])/, homedir())),
  );
  const repoRoot = args.repo ? resolve(args.repo) : resolveRepoRoot();
  const python = resolvePython(repoRoot);
  const kernelVersion = readKernelVersion(repoRoot);

  log(`repo ${repoRoot} · python ${python.source} · workspace ${workspace}`);

  // Reuse a running service by default: a cold start stops the daemon on
  // exit, so every launch pays a full service boot (the Windows scheduled
  // task path measured 25-160s per launch). Opt in with --cold-start or
  // DEEPCODE_TUI_COLD_START=1 to claim the service and start fresh.
  const coldStartEnabled =
    args.coldStart ??
    (process.env["DEEPCODE_TUI_COLD_START"] ?? process.env["DEEPCODE_INK_COLD_START"]) === "1";
  const windowState = await registerTuiWindow(args.database, coldStartEnabled);
  // Only a window that actually performed the cold reset owns service
  // shutdown on exit; a reuse window must leave the shared daemon alone.
  const coldStarted = windowState.registered && windowState.enabled && windowState.cold;
  if (windowState.error) {
    log(`cold start: window registry unavailable (${windowState.error}); reusing the service`);
  } else if (coldStarted) {
    log("cold start: resetting the service");
    stopTuiService({ repoRoot, python, database: args.database, log });
  } else if (windowState.registered && !windowState.cold) {
    log("another TUI window is attached to the service; reusing it (cold start skipped)");
  }

  const connection = new ConnectionManager({
    launch: () => buildLaunchSpec({ repoRoot, database: args.database, python }),
    database: args.database,
    expectedServiceVersion: kernelVersion,
    log,
  });
  const rpc = connection.rpc;
  // Only an interactive window shows the welcome screen. Start the release
  // lookup now so it overlaps the kernel handshake and the welcome LED can be
  // rendered on its first (Static) paint instead of flipping after the fact.
  const interactive = !args.print && Boolean(process.stdin.isTTY);
  const latestVersionPromise = interactive
    ? fetchLatestReleaseVersion()
    : Promise.resolve<string | undefined>(undefined);

  let exiting = false;
  /** Undo `--mcp-config` / `--strict-mcp-config` mutations before the service stops. */
  let restoreMcpConfig: (() => Promise<void>) | undefined;

  const exit = async (code = 0): Promise<void> => {
    if (exiting) return;
    exiting = true;
    log(`exiting (${code})`);
    const started = Date.now();
    if (restoreMcpConfig) {
      const restore = restoreMcpConfig;
      restoreMcpConfig = undefined;
      try {
        await restore();
      } catch (error) {
        log(`mcp config restore failed: ${error instanceof Error ? error.message : String(error)}`);
      }
    }
    try {
      await connection.stop();
      log(`connection stopped in ${Date.now() - started}ms`);
    } finally {
      settingsArg.cleanup();
      if (windowState.registered) {
        try {
          const { last } = await unregisterTuiWindow(args.database);
          if (coldStarted && last) {
            log("cold start: stopping the service for the next launch");
            stopTuiService({ repoRoot, python, database: args.database, log });
          } else if (!last) {
            log("cold start: another TUI window remains; leaving the service running");
          } else {
            log("reuse window: leaving the service running");
          }
        } catch (error) {
          log(
            `cold start: could not release the window registry (${
              error instanceof Error ? error.message : String(error)
            })`,
          );
        }
      }
      process.exit(code);
    }
  };

  try {
    // The kernel's handshake reports its version; the welcome screen shows
    // that instead of a client-side constant so the TUI tracks HKUDS releases.
    const initialized = await connection.start();
    const appVersion = initialized.serverInfo?.version?.trim() || "unknown";

    const { project } = await ensureProject(rpc, workspace, { trust: args.trust });
    if (args.mcpConfig) {
      const configServers = parseMcpConfigOption(args.mcpConfig);
      const listing = await rpc.request<{
        servers?: Array<{ name: string; enabled: boolean; source?: string }>;
      }>("mcp/list", { projectId: project.id });
      const existing = new Map((listing.servers ?? []).map((server) => [server.name, server]));
      const created: string[] = [];
      const disabledNow: string[] = [];
      const enabledNow: string[] = [];
      for (const [name, definition] of Object.entries(configServers)) {
        const server = normalizeMcpServerConfig(name, definition);
        const prior = existing.get(name);
        if (prior) {
          log(`--mcp-config: ${name} is already configured; keeping the stored definition`);
          if (!prior.enabled) {
            try {
              await rpc.request("mcp/set-enabled", {
                projectId: project.id,
                name,
                enabled: true,
              });
              enabledNow.push(name);
            } catch (error) {
              log(
                `--mcp-config: could not enable ${name}: ${
                  error instanceof Error ? error.message : String(error)
                }`,
              );
            }
          }
          continue;
        }
        await rpc.request("mcp/upsert", {
          projectId: project.id,
          scope: "project",
          name,
          server,
        });
        created.push(name);
      }
      if (args.strictMcpConfig) {
        const keep = new Set(Object.keys(configServers));
        for (const server of listing.servers ?? []) {
          if (keep.has(server.name) || !server.enabled || server.source === "plugin") continue;
          try {
            await rpc.request("mcp/set-enabled", {
              projectId: project.id,
              name: server.name,
              enabled: false,
            });
            disabledNow.push(server.name);
          } catch (error) {
            log(
              `--strict-mcp-config: could not disable ${server.name}: ${
                error instanceof Error ? error.message : String(error)
              }`,
            );
          }
        }
      }
      restoreMcpConfig = async (): Promise<void> => {
        for (const name of disabledNow) {
          await rpc.request("mcp/set-enabled", { projectId: project.id, name, enabled: true });
        }
        for (const name of enabledNow) {
          await rpc.request("mcp/set-enabled", { projectId: project.id, name, enabled: false });
        }
        for (const name of created) {
          await rpc.request("mcp/remove", {
            projectId: project.id,
            scope: "project",
            name,
          });
        }
      };
      log(
        `--mcp-config: ${created.length} added${
          args.strictMcpConfig ? `, ${disabledNow.length} disabled by --strict-mcp-config` : ""
        }`,
      );
    }
    const settings = resolveCurrentSettings(workspace, settingsFile);
    if (args.debug) {
      log(
        `settings: model=${settings.model} provider=${settings.provider ?? "default"} context=${
          settings.contextWindow ?? "auto"
        }`,
      );
    }
    // Claude headless overrides are persisted on the thread, so a resumed
    // Session keeps the same tool set and appended system prompt.
    const sessionOverrides = {
      ...(args.allowedTools.length > 0 ? { allowedTools: args.allowedTools } : {}),
      ...(args.disallowedTools.length > 0
        ? { disallowedTools: args.disallowedTools }
        : {}),
      ...(args.appendSystemPrompt.length > 0
        ? { appendSystemPrompt: args.appendSystemPrompt.join("\n\n") }
        : {}),
    };
    const newThread = async (): Promise<Thread> => {
      const started = await rpc.request<{ thread: Thread }>("thread/start", {
        projectId: project.id,
        title: "DEEPCODE",
        mode: "code",
        workspacePath: workspace,
        connectionId: settings.provider ?? undefined,
        model: args.model ?? settings.model,
        reasoningEffort: settings.thinkingEnabled ? settings.reasoningEffort : "none",
        contextWindow: settings.contextWindow,
        additionalDirectories,
        ...sessionOverrides,
      });
      return started.thread;
    };

    // Each interactive window starts a fresh session by default (lessweb
    // parity): the welcome screen shows, and the first prompt creates its own
    // thread — so several TUI windows never share a conversation. `--last` and
    // `--resume` opt back into continuing an earlier thread. Piped runs always
    // get a fresh thread so a smoke test never appends to the user's chat.
    let thread: Thread | null = null;
    let resumeSessionId: string | true | undefined;
    /** A thread the window opens as a fork instead of resuming. */
    let forkSessionId: string | undefined;
    let initialThreads: Thread[] = [];
    const fetchThreads = async (): Promise<Thread[]> => {
      try {
        const listing = await rpc.request<{ threads?: Thread[] }>("thread/list", {
          projectId: project.id,
          limit: 50,
        });
        return listing.threads ?? [];
      } catch {
        // No resumable sessions: fall through to a fresh start.
        return [];
      }
    };
    const newestOf = (threads: Thread[]): Thread | undefined =>
      [...threads].sort((a, b) => b.updatedAt.localeCompare(a.updatedAt))[0];
    // `-p/--print` forces the headless path even when stdin is a TTY.
    const headless = args.print || !process.stdin.isTTY;
    if (headless) {
      if (args.continueRecent || args.last || typeof args.resume === "string") {
        const listing = await fetchThreads();
        const chosen =
          typeof args.resume === "string"
            ? listing.find((candidate) => candidate.id === args.resume)
            : newestOf(listing);
        if (chosen) {
          thread = chosen;
        } else {
          log("no earlier session found; starting a new one");
        }
      }
      if (args.fork) {
        try {
          const forked = await rpc.request<{ thread: Thread }>("thread/fork", {
            threadId: args.fork,
            title: "DEEPCODE (fork)",
          });
          thread = forked.thread;
        } catch (error) {
          log(
            `could not fork ${args.fork}: ${
              error instanceof Error ? error.message : String(error)
            }; starting a new session`,
          );
        }
      }
      thread ??= await newThread();
    } else {
      initialThreads = await fetchThreads();
      const newest = newestOf(initialThreads);
      if (args.continueRecent || args.last) {
        if (newest) {
          thread = newest;
          resumeSessionId = newest.id;
        } else {
          log("no earlier session found; starting a new one");
        }
      } else if (typeof args.resume === "string") {
        const existing = initialThreads.find((candidate) => candidate.id === args.resume);
        if (existing) {
          thread = existing;
          resumeSessionId = existing.id;
        } else {
          log(`session ${args.resume} not found; starting a new one`);
        }
      } else if (args.resume === true) {
        // Bare --resume: the App opens the session-list picker on mount.
        resumeSessionId = true;
      }
      // `--fork <id>` wins over any resume selection; `--fork-session` forks
      // whatever `--resume/--last/--continue` resolved to above.
      if (args.fork) {
        forkSessionId = args.fork;
        thread = null;
        resumeSessionId = undefined;
      } else if (args.forkSession) {
        if (thread) {
          forkSessionId = thread.id;
          thread = null;
          resumeSessionId = undefined;
        } else if (resumeSessionId === true) {
          log("--fork-session with bare --resume: pick a session, then fork it from the list");
        } else {
          log("--fork-session needs --resume/--last/--continue (or use --fork <id>)");
        }
      }
    }
    const threadId = thread?.id ?? null;

    const store = new ThreadStore();
    if (thread) store.ensureThread(thread);

    let submitted = false;
    const headlessRun = headless;
    const exitWhenDone = (): void => {
      // Piped runs drive their own turn loop and exit path.
      if (headlessRun) return;
      if (!args.once || !submitted || !threadId) return;
      const turn = store.latestTurn(threadId);
      if (turn && ["completed", "failed", "interrupted"].includes(turn.status)) {
        log(`turn ${turn.id} is ${turn.status}; exiting shortly`);
        // Give the terminal item.updated a beat to reach <Static>.
        setTimeout(() => void exit(0), 800);
      }
    };
    store.subscribe(exitWhenDone);

    const resync = async (): Promise<void> => {
      if (!threadId) return;
      const turn = store.latestTurn(threadId);
      if (!turn || !store.needsResync(threadId)) return;
      try {
        const snapshot = await rpc.request<TurnSnapshot>("turn/read", { turnId: turn.id });
        store.applySnapshot(threadId, snapshot);
      } catch (error) {
        log(`resync failed: ${error instanceof Error ? error.message : String(error)}`);
      }
    };

    rpc.onNotification((method, params) => {
      if (args.verbose) log(`event ${method}`);
      store.apply(method, params);
      if (method === "server.warning" || method === "turn.completed") {
        void resync();
      }
    });

    // A dropped relay/WebSocket: the transport is replaced and re-initialized,
    // but nothing replays what was missed on its own. The full TUI app has a
    // SessionManager for this; the headless path (smoke tests, --once) does
    // its own replay so a killed server does not strand the wait loop.
    const recoverAfterReconnect = async (): Promise<void> => {
      if (!threadId) return;
      try {
        log("reconnected; replaying missed events");
        await replayThreadEvents(rpc, store, threadId);
        const turn = store.latestTurn(threadId);
        if (turn) {
          const snapshot = await rpc.request<TurnSnapshot>("turn/read", { turnId: turn.id });
          log(`turn ${snapshot.turn.id} is ${snapshot.turn.status}`);
          store.applySnapshot(threadId, snapshot);
        } else {
          log("no local turn to resync");
        }
        exitWhenDone();
      } catch (error) {
        log(
          `resync after reconnect failed: ${
            error instanceof Error ? error.message : String(error)
          }`,
        );
      }
    };
    if (headless) {
      connection.onReconnected(() => {
        void recoverAfterReconnect();
      });
    }

    const submit = async (text: string): Promise<TurnSnapshot | null> => {
      if (!threadId) {
        log("turn/start failed: no active thread");
        return null;
      }
      try {
        const snapshot = await rpc.request<TurnSnapshot>("turn/start", {
          threadId,
          prompt: text,
          messageId: randomUUID(),
          ...(args.model ? { model: args.model } : {}),
          permissionMode: resolveExecutionPermissionMode(
            settings,
            args.permissionMode ?? "default",
          ),
        });
        submitted = true;
        exitWhenDone();
        return snapshot;
      } catch (error) {
        log(`turn/start failed: ${error instanceof Error ? error.message : String(error)}`);
        return null;
      }
    };

    // The TUI needs a raw-mode TTY for its input hook. Piped runs (smoke tests,
    // CI) and `-p/--print` use a plain transcript instead of a UI.
    if (headless) {
      if (!threadId) throw new Error("headless runs must start with a thread");
      const outputFormat = args.outputFormat;
      const sessionId = threadId;
      const startedAt = Date.now();
      // Claude-shaped headless input: one user message per line, one turn each.
      let prompts: string[];
      if (args.inputFormat === "stream-json") {
        prompts = parseStreamJsonPrompts(await readStdin());
        if (prompts.length === 0) {
          throw new Error("--input-format stream-json received no user messages");
        }
      } else {
        if (!args.prompt) throw new Error("--prompt (or -p <prompt>) is required in headless mode");
        prompts = [args.prompt];
      }

      const printed = new Set<string>();
      const writeLine = (line: string): void => {
        process.stdout.write(`${line}\n`);
      };
      const flushMessages = (): void => {
        if (outputFormat === "stream-json") {
          for (const line of emitNewMessages(store.messages(threadId), printed, sessionId)) {
            writeLine(line);
          }
          return;
        }
        if (outputFormat !== "text") return; // json prints one result at the end
        for (const message of store.messages(threadId)) {
          if (printed.has(message.id) || message.role === "user" || message.meta?.turnCompleted) continue;
          printed.add(message.id);
          const label = message.role === "tool" ? "tool" : "assistant";
          const body =
            message.role === "tool"
              ? `${(message.meta?.function as { name?: string } | undefined)?.name ?? "tool"}: ${
                  message.meta?.paramsMd ?? ""
                }`
              : (message.content ?? "");
          process.stdout.write(`[${label}] ${body}\n`);
        }
      };
      store.subscribe(flushMessages);
      // Headless smoke: surface approvals and decline them so a tool turn
      // still reaches a terminal state instead of waiting forever.
      const declined = new Set<string>();
      const handleApprovals = (): void => {
        for (const approval of store.approvals(threadId)) {
          if (declined.has(approval.id)) continue;
          declined.add(approval.id);
          if (outputFormat === "text") {
            process.stdout.write(
              `[approval] ${approval.request.toolName}: ${JSON.stringify(approval.request.arguments)}\n`,
            );
          }
          void rpc
            .request("approval/respond", { approvalId: approval.id, decision: "denied" })
            .catch(() => undefined);
        }
      };
      store.subscribe(handleApprovals);
      if (outputFormat === "stream-json") {
        writeLine(
          formatStreamJsonEvent({
            kind: "init",
            sessionId,
            model: args.model ?? settings.model,
            cwd: workspace,
            tools: args.allowedTools.length > 0 ? args.allowedTools : [...HEADLESS_DEFAULT_TOOLS],
          }),
        );
      }

      const waitForTurn = (turnId: string): Promise<Turn | null> =>
        new Promise((resolveTurn) => {
          let settled = false;
          let unsubscribe = (): void => undefined;
          let timer: ReturnType<typeof setTimeout> | undefined;
          const finish = (turn: Turn | null): void => {
            if (settled) return;
            settled = true;
            unsubscribe();
            if (timer) clearTimeout(timer);
            resolveTurn(turn);
          };
          const check = (): void => {
            const turn = store.latestTurn(threadId);
            if (
              turn &&
              turn.id === turnId &&
              ["completed", "failed", "interrupted"].includes(turn.status)
            ) {
              finish(turn);
            }
          };
          unsubscribe = store.subscribe(check);
          // No limit by default (Claude SDK parity); an opt-in limit keeps
          // `--once` from hanging forever on a wedged turn.
          if (args.turnTimeoutMs > 0) {
            timer = setTimeout(() => {
              log(`turn ${turnId} did not finish within ${args.turnTimeoutMs}ms; giving up`);
              finish(null);
            }, args.turnTimeoutMs);
          }
          check();
        });

      let failed = false;
      let numTurns = 0;
      const maxTurns = args.maxTurns ?? 0;
      const runnable = maxTurns > 0 ? prompts.slice(0, maxTurns) : prompts;
      const skipped = prompts.length - runnable.length;
      for (const prompt of runnable) {
        const snapshot = await submit(prompt);
        if (!snapshot) {
          failed = true;
          break;
        }
        numTurns += 1;
        const turn = await waitForTurn(snapshot.turn.id);
        flushMessages();
        if (!turn || turn.status !== "completed") {
          failed = true;
          break;
        }
      }
      if (skipped > 0) {
        log(`reached --max-turns ${maxTurns}; ${skipped} prompt(s) not run`);
        failed = true;
      }
      // Give the final terminal items a beat to reach the store, then flush.
      await new Promise((resolve) => setTimeout(resolve, 300));
      flushMessages();
      const modelUsage = store.usagePerModel(threadId, settings.model);
      const result = buildHeadlessResult({
        text: store.lastAssistantText(threadId) ?? "",
        sessionId,
        numTurns,
        durationMs: Date.now() - startedAt,
        isError: failed,
        usage:
          (modelUsage ? Object.values(modelUsage)[0] : null) ??
          store.lastResponseUsage(threadId) ??
          store.usage(threadId),
        modelUsage,
      });
      if (outputFormat === "json" || outputFormat === "stream-json") {
        writeLine(formatStreamJsonEvent({ kind: "result", result }));
      }
      await exit(failed ? 1 : 0);
      return;
    }

    // The full lessweb App is driven by the SessionManager adapter.
    setHkuRuntime({
      rpc,
      store,
      projectId: project.id,
      threadId,
      threads: initialThreads,
      connection,
      settingsFile,
      ...(args.model ? { modelOverride: args.model } : {}),
    });
    await runApp({
      workspace,
      version: appVersion,
      updateAvailable: isNewerVersion(await latestVersionPromise, appVersion),
      initialPrompt: args.prompt,
      resumeSessionId,
      forkSessionId,
      projectTrusted: true,
      additionalDirectories,
      settingsFile,
      initialPermissionMode: args.permissionMode,
    });
    if (!exiting) await exit(0);
  } catch (error) {
    const message = error instanceof Error ? error.message : String(error);
    const tail = connection.stderrTail();
    log(`fatal: ${message}`);
    if (tail) log(`server stderr:\n${tail}`);
    await exit(1);
  }
}

void main();
