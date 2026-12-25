import assert from "node:assert/strict";
import { spawn, type ChildProcessWithoutNullStreams } from "node:child_process";
import { mkdirSync, mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import test from "node:test";

import { WebSocketServer } from "ws";

import { ensureProject } from "../packages/hku-client/src/entry/project";
import { readKernelVersion } from "../packages/hku-client/src/entry/python";
import { resolveExecutionPermissionMode } from "../packages/hku-client/src/core-adapter/permission-mode";
import { SessionManager } from "../packages/hku-client/src/core-adapter/session-manager";
import { estimateStreamTokens } from "../packages/hku-client/src/core-adapter/stream-tokens";
import {
  DirectTransport,
  serviceVersionMatches,
} from "../packages/hku-client/src/runtime/direct-transport";
import { replayThreadEvents } from "../packages/hku-client/src/runtime/replay";
import { RpcClient } from "../packages/hku-client/src/runtime/rpc";
import { ThreadStore } from "../packages/hku-client/src/runtime/store";
import { StdioTransport } from "../packages/hku-client/src/runtime/transport";
import {
  EMPTY_TOKEN_RATE,
  recordTokenRateSample,
  updateTokenRateFromProgress,
} from "../packages/cli/src/ui/core/token-rate";
import { sandboxStatusColor, sandboxStatusLabel } from "../packages/cli/src/ui/core/sandbox-status";
import {
  fetchLatestReleaseVersion,
  isNewerVersion,
  updateIndicatorColor,
  UPDATE_AVAILABLE_COLOR,
  UP_TO_DATE_COLOR,
} from "../packages/cli/src/ui/core/version-update";
import { buildStatusLine } from "../packages/cli/src/ui/utils/index";

type Frame = Record<string, unknown>;

class FakeTransport {
  readonly frames: Frame[] = [];
  private readonly frameListeners = new Set<(frame: Frame) => void>();
  private readonly exitListeners = new Set<(code: number | null) => void>();
  private readonly handler: (frame: Frame) => void;

  constructor(handler: (frame: Frame) => void) {
    this.handler = handler;
  }

  start(): void {}

  send(frame: unknown): void {
    const typed = frame as Frame;
    this.frames.push(typed);
    this.handler(typed);
  }

  onFrame(listener: (frame: Frame) => void): () => void {
    this.frameListeners.add(listener);
    return () => this.frameListeners.delete(listener);
  }

  onExit(listener: (code: number | null) => void): () => void {
    this.exitListeners.add(listener);
    return () => this.exitListeners.delete(listener);
  }

  onStderr(): () => void {
    return () => {};
  }

  stderrTail(): string {
    return "";
  }

  async stop(): Promise<void> {}

  respond(frame: Frame, result: unknown): void {
    for (const listener of this.frameListeners) {
      listener({ jsonrpc: "2.0", id: frame["id"], result });
    }
  }
}

test("resolveExecutionPermissionMode: explicit DEEPCODE allowAll beats claudeMode", () => {
  assert.equal(
    resolveExecutionPermissionMode(
      { permissions: { defaultMode: "allowAll" }, claudeMode: "default" },
      "default",
    ),
    "full_auto",
  );
  assert.equal(
    resolveExecutionPermissionMode(
      { permissions: { defaultMode: "allowAll" }, claudeMode: "plan" },
      "default",
    ),
    "full_auto",
  );
  assert.equal(
    resolveExecutionPermissionMode(
      { permissions: { defaultMode: "allowAll" }, claudeMode: "accept_edits" },
      "default",
    ),
    "full_auto",
  );
});

test("resolveExecutionPermissionMode: explicit DEEPCODE modes and claudeMode fallback", () => {
  assert.equal(
    resolveExecutionPermissionMode(
      { permissions: { defaultMode: "askAll" }, claudeMode: "accept_edits" },
      "default",
    ),
    "default",
  );
  assert.equal(
    resolveExecutionPermissionMode(
      { permissions: { defaultMode: "acceptEdits" }, claudeMode: "plan" },
      "default",
    ),
    "accept_edits",
  );
  assert.equal(
    resolveExecutionPermissionMode(
      { permissions: { defaultMode: "plan" }, claudeMode: "default" },
      "default",
    ),
    "plan",
  );
  assert.equal(
    resolveExecutionPermissionMode(
      { permissions: {}, claudeMode: "default" },
      "default",
    ),
    "default",
  );
  assert.equal(
    resolveExecutionPermissionMode(
      { permissions: {}, claudeMode: "accept_edits" },
      "default",
    ),
    "accept_edits",
  );
  assert.equal(
    resolveExecutionPermissionMode(
      { permissions: {}, claudeMode: "plan" },
      "default",
    ),
    "plan",
  );
  assert.equal(resolveExecutionPermissionMode({ permissions: {} }, "default"), "full_auto");
  assert.equal(
    resolveExecutionPermissionMode(
      { permissions: { defaultMode: "allowAll" }, claudeMode: "plan" },
      "accept_edits",
    ),
    "accept_edits",
  );
  assert.equal(
    resolveExecutionPermissionMode(
      { permissions: { defaultMode: "allowAll" }, claudeMode: "default" },
      "plan",
    ),
    "plan",
  );
});

test("RpcClient seeds slow-method budgets and applies initialize capabilities", async () => {
  let initResult = {
    protocolVersion: "1.0",
    capabilities: {
      requestTimeouts: {
        defaultSeconds: 0.05,
        methodSeconds: { "slow/method": 0.08 },
      },
    },
  };
  const transport = new FakeTransport((frame) => {
    if (frame["method"] === "initialize") transport.respond(frame, initResult);
  });
  const rpc = new RpcClient(transport, 30_000);
  const timeoutFor = (method: string): number =>
    (rpc as unknown as { timeoutFor(method: string): number }).timeoutFor(method);

  assert.equal(timeoutFor("thread/context/compact"), 600_000);
  assert.equal(timeoutFor("mcp/probe"), 330_000);
  assert.equal(timeoutFor("provider/test"), 120_000);
  assert.equal(timeoutFor("unknown/method"), 30_000);

  await rpc.initialize();
  assert.equal(timeoutFor("unknown/method"), 50);
  assert.equal(timeoutFor("slow/method"), 80);
  assert.equal(timeoutFor("thread/context/compact"), 600_000);

  const started = Date.now();
  await assert.rejects(rpc.request("slow/method"), /timed out after 80ms/);
  assert.ok(Date.now() - started >= 50);

  // Re-initialize (reconnect path) updates learned entries and keeps the rest.
  initResult = {
    protocolVersion: "1.0",
    capabilities: {
      requestTimeouts: {
        defaultSeconds: 0.02,
        methodSeconds: { "slow/method": 0.03, "extra/method": 0.04 },
      },
    },
  };
  await rpc.initialize();
  assert.equal(timeoutFor("unknown/method"), 20);
  assert.equal(timeoutFor("slow/method"), 30);
  assert.equal(timeoutFor("extra/method"), 40);
  assert.equal(timeoutFor("mcp/probe"), 330_000);
  await rpc.close();
});

test("StdioTransport spawn error fails pending initialize promptly and notifies once", async () => {
  const transport = new StdioTransport({
    command: `deepcode-tui-missing-binary-${process.pid}`,
    args: [],
    cwd: process.cwd(),
  });
  const rpc = new RpcClient(transport, 30_000);
  let exitCount = 0;
  transport.onExit(() => {
    exitCount += 1;
  });
  const started = Date.now();
  transport.start();
  await assert.rejects(rpc.initialize(), /app-server|ENOENT/);
  assert.ok(Date.now() - started < 5_000);
  await new Promise((resolve) => setTimeout(resolve, 50));
  assert.equal(exitCount, 1);
  await rpc.close();
});

test("replayThreadEvents follows hasMore past the old 20-page cap", async () => {
  const events = Array.from({ length: 25 }, (_, index) => ({
    type: "turn.usage.recorded",
    threadId: "thread-1",
    sequence: index + 1,
    payload: {},
  }));
  let cursor = 0;
  const calls: number[] = [];
  const rpc = {
    request: async (_method: string, params: { after: number }) => {
      calls.push(params.after);
      const event = events[params.after];
      return {
        events: event ? [event] : [],
        nextAfter: event ? event.sequence : params.after,
        hasMore: params.after < events.length - 1,
      };
    },
  };
  const applied: number[] = [];
  const seen: number[] = [];
  const store = {
    lastSequence: () => cursor,
    apply: (_type: string, event: { sequence: number }) => {
      applied.push(event.sequence);
      cursor = event.sequence;
    },
  };

  await replayThreadEvents(
    rpc as never,
    store as never,
    "thread-1",
    (event) => seen.push((event as { sequence: number }).sequence),
  );

  assert.equal(calls.length, 25);
  assert.deepEqual(applied, events.map((event) => event.sequence));
  assert.deepEqual(seen, events.map((event) => event.sequence));
});

test("compactSession races RPC against abort and propagates AbortError", async () => {
  const requests: Frame[] = [];
  let rejectPending: ((error: Error) => void) | undefined;
  const pending = new Promise((_resolve, reject) => {
    rejectPending = reject;
  });
  const sm = Object.create(SessionManager.prototype) as Record<string, unknown>;
  sm["runtime"] = {
    rpc: {
      request: (method: string, params: Frame) => {
        requests.push({ method, params });
        return pending;
      },
    },
  };

  const controller = new AbortController();
  const compacting = (sm as unknown as {
    compactSession(id: string, signal?: AbortSignal): Promise<boolean>;
  }).compactSession("thread-1", controller.signal);
  await Promise.resolve();
  controller.abort();
  await assert.rejects(compacting, (error: Error) => error.name === "AbortError");
  assert.equal(requests[0]?.["method"], "thread/context/compact");

  // Late settlement of the abandoned RPC must not become unhandled.
  rejectPending?.(new Error("late failure"));
  await new Promise((resolve) => setTimeout(resolve, 10));

  const alreadyAborted = new AbortController();
  alreadyAborted.abort();
  await assert.rejects(
    (sm as unknown as {
      compactSession(id: string, signal?: AbortSignal): Promise<boolean>;
    }).compactSession("thread-1", alreadyAborted.signal),
    (error: Error) => error.name === "AbortError",
  );

  sm["runtime"] = {
    rpc: { request: () => Promise.reject(new Error("compact failed")) },
  };
  assert.equal(
    await (sm as unknown as { compactSession(id: string): Promise<boolean> }).compactSession(
      "thread-1",
    ),
    false,
  );

  sm["runtime"] = { rpc: { request: () => Promise.resolve({}) } };
  assert.equal(
    await (sm as unknown as {
      compactSession(id: string, signal?: AbortSignal): Promise<boolean>;
    }).compactSession("thread-1", new AbortController().signal),
    true,
  );
});

test("resolveInactiveWaiters resolves terminal/vanished turns but keeps active ones", () => {
  const sm = Object.create(SessionManager.prototype) as any;
  sm.threads = new Map([
    ["a", {}],
    ["b", {}],
  ]);
  const turns = new Map<string, { status: string }>([
    ["t1", { status: "completed" }],
    ["t2", { status: "running" }],
  ]);
  sm.store = {
    turn: (threadId: string, turnId: string) => {
      if (threadId === "a" || threadId === "b") return turns.get(turnId) ?? null;
      return null;
    },
  };
  let r1 = 0;
  let r2 = 0;
  let r3 = 0;
  sm.waiters = new Map<string, { threadId: string; resolvers: Set<() => void> }>([
    ["t1", { threadId: "a", resolvers: new Set([() => (r1 += 1)]) }],
    ["t2", { threadId: "b", resolvers: new Set([() => (r2 += 1)]) }],
    ["t3", { threadId: "a", resolvers: new Set([() => (r3 += 1)]) }],
  ]);

  sm.resolveInactiveWaiters();
  assert.equal(r1, 1);
  assert.equal(r2, 0);
  assert.equal(r3, 1);
  assert.deepEqual([...sm.waiters.keys()], ["t2"]);

  turns.set("t2", { status: "waiting_approval" });
  sm.resolveInactiveWaiters();
  assert.equal(r2, 0);

  turns.set("t2", { status: "failed" });
  sm.resolveInactiveWaiters();
  assert.equal(r2, 1);
  assert.equal(sm.waiters.size, 0);
});

test("waitForSessionIdle waits for every non-terminal turn", async () => {
  const sm = Object.create(SessionManager.prototype) as any;
  sm.threads = new Map([["s", {}]]);
  const turns = [
    { id: "t1", status: "running" },
    { id: "t2", status: "waiting_approval" },
    { id: "t3", status: "completed" },
  ];
  let index = 0;
  sm.store = { latestTurn: () => turns[index] };
  const waited: Array<[string, string]> = [];
  sm.waitForTurn = async (sessionId: string, turnId: string) => {
    waited.push([sessionId, turnId]);
    index += 1;
  };
  await sm.waitForSessionIdle("s");
  assert.deepEqual(waited, [
    ["s", "t1"],
    ["s", "t2"],
  ]);
  await sm.waitForSessionIdle("unknown");
});

test("ensureActiveThread shares one in-flight createThread promise", async () => {
  let resolveThread: ((id: string) => void) | undefined;
  let calls = 0;
  const sm = Object.create(SessionManager.prototype) as any;
  sm.activeSessionId = null;
  sm.createThreadPromise = null;
  sm.createThread = () => {
    calls += 1;
    return new Promise<string>((resolve) => {
      resolveThread = resolve;
    });
  };

  const first = sm.ensureActiveThread();
  const second = sm.ensureActiveThread();
  assert.strictEqual(first, second);
  assert.equal(calls, 1);
  resolveThread?.("thread-new");
  assert.equal(await first, "thread-new");
  assert.equal(await second, "thread-new");
  assert.equal(sm.createThreadPromise, null);
});

test("prepareSession shares hydration across concurrent callers", async () => {
  const sm = Object.create(SessionManager.prototype) as any;
  sm.threads = new Map([["s", {}]]);
  sm.hydrated = new Set();
  sm.preparing = new Map();
  let finish: (() => void) | undefined;
  let hydrateCalls = 0;
  sm.hydrateSession = () => {
    hydrateCalls += 1;
    return new Promise<void>((resolve) => {
      finish = () => {
        sm.hydrated.add("s");
        resolve();
      };
    });
  };

  const first = sm.prepareSession("s");
  const second = sm.prepareSession("s");
  assert.equal(hydrateCalls, 1);
  let resolved = false;
  first.then(() => {
    resolved = true;
  });
  await Promise.resolve();
  assert.equal(resolved, false);
  finish?.();
  await Promise.all([first, second]);
  assert.equal(resolved, true);
  assert.equal(sm.preparing.size, 0);

  await sm.prepareSession("s");
  assert.equal(hydrateCalls, 1);
});

test("resyncAfterReconnect only replays active/live threads and marks skipped stale", async () => {
  const sm = Object.create(SessionManager.prototype) as any;
  const latest = {
    active: {
      id: "ta",
      threadId: "active",
      ordinal: 1,
      status: "running",
    },
    idle: {
      id: "ti",
      threadId: "idle",
      ordinal: 1,
      status: "completed",
    },
    "busy-other": {
      id: "tb",
      threadId: "busy-other",
      ordinal: 1,
      status: "running",
    },
  };
  sm.threads = new Map([
    ["active", {}],
    ["idle", {}],
    ["busy-other", {}],
  ]);
  sm.store = {
    threadIds: () => ["active", "idle", "busy-other"],
    latestTurn: (id: keyof typeof latest) => latest[id] ?? null,
    approvals: () => [],
    applySnapshot: () => {},
    turn: () => null,
  };
  sm.hydrated = new Set(["active", "idle", "busy-other"]);
  sm.liveProcesses = new Map();
  sm.pendingUserInputs = new Map();
  sm.queued = [];
  sm.activeSessionId = "active";
  sm.runtimeListeners = new Set();
  sm.waiters = new Map();
  sm.refreshThreads = async () => {};
  sm.emitMessages = () => {};
  sm.emitEntries = () => {};
  const replayed: string[] = [];
  sm.replayThread = async (id: string) => {
    replayed.push(id);
  };
  const reads: Array<[string, string]> = [];
  sm.runtime = {
    rpc: {
      request: async (method: string, params: { turnId: string }) => {
        reads.push([method, params.turnId]);
        return {
          turn: {
            id: params.turnId,
            threadId: params.turnId === "ta" ? "active" : "busy-other",
            ordinal: 1,
            prompt: "",
            status: "running",
            stopReason: null,
            errorMessage: null,
            startedAt: null,
            completedAt: null,
          },
          items: [],
          approvals: [],
        };
      },
    },
  };

  await sm.resyncAfterReconnect();

  assert.deepEqual(replayed, ["active", "busy-other"]);
  assert.equal(sm.hydrated.has("idle"), false);
  assert.equal(sm.hydrated.has("active"), true);
  assert.deepEqual(reads, [
    ["turn/read", "ta"],
    ["turn/read", "tb"],
  ]);
});

test("handleUserPrompt waits for a running turn before turn/start (including deny reply)", async () => {
  const sm = Object.create(SessionManager.prototype) as any;
  sm.activeSessionId = "s";
  sm.threads = new Map([["s", {}]]);
  sm.pendingUserInputs = new Map();
  let status = "running";
  sm.store = {
    latestTurn: () => ({ id: "old", threadId: "s", status }),
  };
  sm.promptPermissionModes = new Map();
  sm.promptPlanMode = new Map();
  sm.planReplies = new Map();
  sm.maybeAutoTitle = () => {};
  sm.executionParams = () => ({
    model: "m",
    reasoningEffort: "none",
    permissionMode: "full_auto",
  });
  const calls: string[] = [];
  sm.waitForTurn = async (_sessionId: string, turnId: string) => {
    calls.push(`wait:${turnId}`);
    if (turnId === "old") status = "completed";
  };
  sm.runtime = {
    rpc: {
      request: async (method: string, params: { threadId: string }) => {
        calls.push(`${method}:${params.threadId}`);
        if (method === "turn/start") {
          return { turn: { id: "new", threadId: "s", status: "running" } };
        }
        return {};
      },
    },
  };

  await sm.handleUserPrompt({ text: "follow up", imageUrls: [], permissions: [] });
  assert.deepEqual(calls, ["wait:old", "turn/start:s", "wait:new"]);

  calls.length = 0;
  status = "running";
  sm.respondPermissions = async () => {
    calls.push("respond:deny");
  };
  await sm.handleUserPrompt({
    text: "please explain",
    imageUrls: [],
    permissions: [{ permission: "deny" }],
  });
  assert.deepEqual(calls, ["respond:deny", "wait:old", "turn/start:s", "wait:new"]);
});

function spawnWindow(
  args: string[],
  home: string,
): { child: ChildProcessWithoutNullStreams; nextLine(prefix: string): Promise<string> } {
  const child = spawn(process.execPath, [process.env["TUI_COLD_CHILD_MODULE"]!, ...args], {
    env: {
      ...process.env,
      USERPROFILE: home,
      HOME: home,
      APPDATA: join(home, "AppData", "Roaming"),
      LOCALAPPDATA: join(home, "AppData", "Local"),
    },
    stdio: ["pipe", "pipe", "pipe"],
  });
  let buffer = "";
  const waiters: Array<{ prefix: string; resolve: (line: string) => void }> = [];
  child.stdout.on("data", (chunk: Buffer) => {
    buffer += chunk.toString("utf8");
    for (;;) {
      const newline = buffer.indexOf("\n");
      if (newline < 0) break;
      const line = buffer.slice(0, newline).trim();
      buffer = buffer.slice(newline + 1);
      const index = waiters.findIndex((waiter) => line.startsWith(waiter.prefix));
      if (index >= 0) {
        const [waiter] = waiters.splice(index, 1);
        waiter!.resolve(line);
      }
  }
});

test("isNewerVersion compares kernel versions", () => {
  assert.equal(isNewerVersion("2.6.0", "2.5.0"), true);
  assert.equal(isNewerVersion("v2.6.0", "2.5.0"), true);
  assert.equal(isNewerVersion("2.5.0", "2.5.0"), false);
  assert.equal(isNewerVersion("2.5.0", "2.6.0"), false);
  assert.equal(isNewerVersion("2.5.0", "2.5.0-rc.1"), true);
  assert.equal(isNewerVersion("2.5.0-rc.1", "2.5.0"), false);
  assert.equal(isNewerVersion(undefined, "2.5.0"), false);
  assert.equal(isNewerVersion("not-a-version", "2.5.0"), false);
  assert.equal(isNewerVersion("2.6.0", "unknown"), false);
});

test("updateIndicatorColor is orange for updates and green otherwise", () => {
  assert.equal(updateIndicatorColor(true), "#f59e0b");
  assert.equal(updateIndicatorColor(false), "#22c55e");
  assert.notEqual(UPDATE_AVAILABLE_COLOR, UP_TO_DATE_COLOR);
});

test("fetchLatestReleaseVersion uses PyPI, falls back to GitHub, and fails soft", async () => {
  const ok = (payload: unknown): Response =>
    ({ ok: true, json: async () => payload }) as unknown as Response;
  const fail = { ok: false, json: async () => ({}) } as unknown as Response;

  const urls: string[] = [];
  const fromPyPI = await fetchLatestReleaseVersion({
    timeoutMs: 500,
    fetchImpl: (async (url: string | URL) => {
      urls.push(String(url));
      return ok({ info: { version: "2.6.0" } });
    }) as typeof fetch,
  });
  assert.equal(fromPyPI, "2.6.0");
  assert.match(urls[0], /pypi\.org\/pypi\/deepcode-hku/);

  const githubUrls: string[] = [];
  const fromGitHub = await fetchLatestReleaseVersion({
    timeoutMs: 500,
    fetchImpl: (async (url: string | URL) => {
      githubUrls.push(String(url));
      return String(url).includes("pypi") ? fail : ok({ tag_name: "v2.6.0" });
    }) as typeof fetch,
  });
  assert.equal(fromGitHub, "2.6.0");
  assert.equal(githubUrls.length, 2);
  assert.match(githubUrls[1], /api\.github\.com\/repos\/HKUDS\/DeepCode\/releases\/latest/);

  const offline = await fetchLatestReleaseVersion({
    timeoutMs: 500,
    fetchImpl: (async () => {
      throw new Error("offline");
    }) as typeof fetch,
  });
  assert.equal(offline, undefined);

  const started = Date.now();
  const hung = await fetchLatestReleaseVersion({
    timeoutMs: 60,
    fetchImpl: ((_url: string | URL, init?: RequestInit) =>
      new Promise<Response>((_resolve, reject) => {
        init?.signal?.addEventListener("abort", () => reject(new Error("aborted")));
      })) as typeof fetch,
  });
  assert.equal(hung, undefined);
  assert.ok(Date.now() - started < 1000);
});
  return {
    child,
    nextLine(prefix: string): Promise<string> {
      return new Promise((resolve, reject) => {
        const timer = setTimeout(() => reject(new Error(`timeout waiting for ${prefix}`)), 10_000);
        waiters.push({
          prefix,
          resolve: (line) => {
            clearTimeout(timer);
            resolve(line);
          },
        });
      });
    },
  };
}

function parsePayload<T>(line: string, prefix: string): T {
  return JSON.parse(line.slice(prefix.length)) as T;
}

test("cold-start registry tracks reuse windows and only stops when the last cold window exits", async () => {
  const home = mkdtempSync(join(tmpdir(), "tui-cold-registry-"));
  const database = join(home, "state", "test.sqlite3");
  const children: ChildProcessWithoutNullStreams[] = [];
  try {
    // First window is a normal reuse window: it must still register.
    const first = spawnWindow([database, "reuse", "hold"], home);
    children.push(first.child);
    const firstState = parsePayload<{
      enabled: boolean;
      registered: boolean;
      cold: boolean;
    }>(await first.nextLine("STATE:"), "STATE:");
    assert.deepEqual(firstState, { enabled: false, registered: true, cold: true });

    // Second window asks for cold start while the reuse window is attached.
    const second = spawnWindow([database, "cold", "hold"], home);
    children.push(second.child);
    const secondState = parsePayload<{
      enabled: boolean;
      registered: boolean;
      cold: boolean;
    }>(await second.nextLine("STATE:"), "STATE:");
    assert.deepEqual(secondState, { enabled: true, registered: true, cold: false });

    // Reuse window exits first: the cold-request window is still attached.
    const secondUnreg = second.nextLine("UNREG:");
    first.child.stdin.end();
    const firstUnregLine = await first.nextLine("UNREG:");
    assert.deepEqual(parsePayload(firstUnregLine, "UNREG:"), { last: false });
    await new Promise<void>((resolve) => first.child.once("exit", () => resolve()));

    // Now the cold window is the last one: unregister reports last=true.
    second.child.stdin.end();
    const secondUnregLine = await secondUnreg;
    assert.deepEqual(parsePayload(secondUnregLine, "UNREG:"), { last: true });
    await new Promise<void>((resolve) => second.child.once("exit", () => resolve()));

    // A lone cold-start window sees cold=true at registration.
    const third = spawnWindow([database, "cold", "hold"], home);
    children.push(third.child);
    const thirdState = parsePayload<{
      enabled: boolean;
      registered: boolean;
      cold: boolean;
    }>(await third.nextLine("STATE:"), "STATE:");
    assert.deepEqual(thirdState, { enabled: true, registered: true, cold: true });
    const thirdUnreg = third.nextLine("UNREG:");
    third.child.stdin.end();
    assert.deepEqual(parsePayload(await thirdUnreg, "UNREG:"), { last: true });
    await new Promise<void>((resolve) => third.child.once("exit", () => resolve()));
  } finally {
    for (const child of children) {
      if (child.exitCode === null) child.kill();
    }
    await new Promise((resolve) => setTimeout(resolve, 100));
    rmSync(home, { recursive: true, force: true });
  }
});

test("token-rate: rolling window reports tokens per second and restarts on a new stream", () => {
  let state = recordTokenRateSample(EMPTY_TOKEN_RATE, 10, 0);
  assert.equal(state.rate, null); // not enough elapsed time yet
  state = recordTokenRateSample(state, 60, 1_000);
  assert.equal(state.rate, 50);

  // A smaller cumulative estimate means a new response: the window resets.
  state = updateTokenRateFromProgress(
    state,
    { phase: "update", estimatedTokens: 5 },
    1_100
  );
  state = updateTokenRateFromProgress(
    state,
    { phase: "update", estimatedTokens: 105 },
    2_100
  );
  assert.equal(state.rate, 100);

  // A turn start clears the last rate; a turn end keeps the measured one.
  const started = updateTokenRateFromProgress(state, { phase: "start", estimatedTokens: 0 }, 2_200);
  assert.deepEqual(started, { samples: [], rate: null });
  const ended = updateTokenRateFromProgress(state, { phase: "end", estimatedTokens: 105 }, 2_300);
  assert.equal(ended.rate, 100);
  assert.deepEqual(ended.samples, []);
});

test("buildStatusLine: drops the git branch segment and shows tokens/s", () => {
  const entry = {
    id: "session-1",
    summary: null,
    assistantReply: null,
    assistantThinking: null,
    assistantRefusal: null,
    toolCalls: null,
    status: "processing",
    failReason: null,
    usage: null,
    usagePerModel: null,
    activeTokens: 0,
    createTime: "",
    updateTime: "",
    processes: null,
  } as Parameters<typeof buildStatusLine>[0];
  const settings = {
    model: "deepseek-v4-flash",
    thinkingEnabled: false,
    reasoningEffort: "medium",
    contextWindow: 1_000_000,
  } as Parameters<typeof buildStatusLine>[1];

  const withRate = buildStatusLine(entry, settings, { tokensPerSecond: 42.34 });
  assert.equal(withRate, "status: processing · 42.3 tok/s · deepseek-v4-flash");
  assert.equal(withRate.includes("⎇"), false);

  const withoutRate = buildStatusLine(entry, settings, {});
  assert.equal(withoutRate, "status: processing · deepseek-v4-flash");

  // The rate must survive the status line's left-to-right truncation even
  // when the context bar, cache and session totals fill an 80-column line.
  const fullEntry = {
    ...entry,
    activeTokens: 174_600,
    usage: { prompt_tokens: 1000, completion_tokens: 500, total_tokens: 1500, prompt_cache_hit_tokens: 992 },
  } as Parameters<typeof buildStatusLine>[0];
  const full = buildStatusLine(fullEntry, settings, { tokensPerSecond: 64.1 });
  assert.ok(full.startsWith("status: processing · 64.1 tok/s · "), full);
  assert.ok(full.length > 80);
});

test("ThreadStore: streaming output counts reasoning channels and clears on turn end", () => {
  const store = new ThreadStore();
  store.apply("item.delta", {
    threadId: "t1",
    turnId: "turn-1",
    itemId: "reason-1",
    channel: "provider_trace",
    offset: 0,
    nextOffset: 6,
    delta: "思考",
  });
  assert.equal(store.streamingText("t1"), "");
  assert.equal(store.streamingOutputText("t1"), "思考");

  store.apply("item.delta", {
    threadId: "t1",
    turnId: "turn-1",
    itemId: "answer-1",
    channel: "text",
    offset: 0,
    nextOffset: 6,
    delta: "答复",
  });
  assert.equal(store.streamingText("t1"), "答复");
  assert.equal(store.streamingOutputText("t1"), "思考答复");

  store.apply("turn.completed", {
    eventId: "e1",
    sequence: 1,
    type: "turn.completed",
    threadId: "t1",
    turnId: "turn-1",
    itemId: null,
    timestamp: "",
    payload: { turn: { id: "turn-1", status: "completed", ordinal: 0 } },
  });
  assert.equal(store.streamingOutputText("t1"), "");
});

test("stream token estimate: CJK characters weigh more than ASCII", () => {
  // DeepSeek approximation: 0.6 token per CJK char, 0.3 per other char.
  assert.ok(Math.abs(estimateStreamTokens("你好世界") - 2.4) < 1e-9);
  assert.ok(Math.abs(estimateStreamTokens("abcd") - 1.2) < 1e-9);
  assert.equal(Math.ceil(estimateStreamTokens("你好世界")), 3);
  // A flat chars/4 would have priced the four CJK characters at 1 token.
  assert.ok(estimateStreamTokens("你好世界") > 4 / 4);
});

test("sandbox status labels and colors distinguish enforcement from degradation", () => {
  assert.equal(
    sandboxStatusLabel({
      state: "ok",
      enabled: true,
      backend: "sandbox-user",
      backendDescription: "",
      writeFence: true,
      strictWriteFence: false,
      detail: "",
    }),
    "on (sandbox-user)",
  );
  assert.equal(
    sandboxStatusLabel({
      state: "limited",
      enabled: true,
      backend: "job",
      backendDescription: "",
      writeFence: false,
      strictWriteFence: false,
      detail: "",
    }),
    "limited (job)",
  );
  assert.equal(
    sandboxStatusLabel({
      state: "degraded",
      enabled: true,
      backend: "none",
      backendDescription: "",
      writeFence: false,
      strictWriteFence: false,
      detail: "",
    }),
    "degraded",
  );
  assert.equal(
    sandboxStatusLabel({
      state: "off",
      enabled: false,
      backend: "none",
      backendDescription: "",
      writeFence: false,
      strictWriteFence: false,
      detail: "",
    }),
    "off",
  );
  assert.equal(sandboxStatusLabel(null), "unknown");

  assert.equal(sandboxStatusColor({ state: "ok" } as never), "green");
  assert.equal(sandboxStatusColor({ state: "limited" } as never), "yellow");
  assert.equal(sandboxStatusColor({ state: "degraded" } as never), "red");
  assert.equal(sandboxStatusColor({ state: "off" } as never), undefined);
  assert.equal(sandboxStatusColor(null), undefined);
});

test("SessionManager.getSandboxStatus surfaces the kernel answer and degrades to null", async () => {
  const sm = Object.create(SessionManager.prototype) as any;
  sm["runtime"] = {
    projectId: "proj_1",
    rpc: {
      request: async (method: string, params: Frame) => {
        assert.equal(method, "sandbox/status");
        assert.deepEqual(params, { projectId: "proj_1" });
        return {
          sandbox: {
            state: "limited",
            enabled: true,
            backend: "job",
            backendDescription: "Windows Job Object",
            writeFence: false,
            strictWriteFence: false,
            detail: "process-tree isolation only",
          },
        };
      },
    },
  };
  const ok = await sm.getSandboxStatus();
  assert.equal(ok?.state, "limited");
  assert.equal(ok?.backend, "job");

  sm["runtime"] = {
    projectId: "proj_1",
    rpc: { request: async () => Promise.reject(new Error("transport closed")) },
  };
  assert.equal(await sm.getSandboxStatus(), null);
});

test("ensureProject finds a trusted workspace beyond the first project page", async () => {
  const calls: Array<{ method: string; params: Frame }> = [];
  const projects = Array.from({ length: 520 }, (_, index) => ({
    id: `p_${index}`,
    canonicalPath: `C:\\bench\\project-${index}`,
    displayName: `project-${index}`,
    trustState: "trusted",
    settings: {},
    createdAt: "2026-01-01T00:00:00Z",
    updatedAt: "2026-01-01T00:00:00Z",
    lastOpenedAt: "2026-01-01T00:00:00Z",
  }));
  const rpc = {
    request: async (method: string, params: Frame) => {
      calls.push({ method, params });
      assert.equal(method, "project/list");
      const limit = Number(params["limit"]);
      const offset = Number(params["offset"]);
      return { projects: projects.slice(offset, offset + limit) };
    },
  } as never;
  const found = await ensureProject(rpc, "C:\\bench\\project-510", { trust: false });
  assert.equal(found.project.canonicalPath, "C:\\bench\\project-510");
  assert.equal(found.created, false);
  assert.deepEqual(calls[0]?.params, { limit: 500, offset: 0 });
  assert.deepEqual(calls[1]?.params, { limit: 500, offset: 500 });
});

test("DirectTransport does not attach to a service from a previous kernel version", async () => {
  const root = mkdtempSync(join(tmpdir(), "deepcode-kernel-version-"));
  const database = join(root, "state.db");
  const serviceDir = `${database}.service`;
  mkdirSync(join(root, "core"), { recursive: true });
  mkdirSync(serviceDir, { recursive: true });
  writeFileSync(join(root, "core", "version.py"), '# kernel version\n__version__ = "2.5.0"\n');
  assert.equal(readKernelVersion(root), "2.5.0");
  assert.equal(readKernelVersion(join(root, "missing")), undefined);

  const server = new WebSocketServer({ host: "127.0.0.1", port: 0, path: "/api/rpc" });
  await new Promise<void>((resolve) => server.once("listening", () => resolve()));
  const address = server.address();
  const port = typeof address === "object" && address !== null ? address.port : 0;
  writeFileSync(join(serviceDir, "token"), "test-token\n");
  const writeInstance = (version: string): void =>
    writeFileSync(
      join(serviceDir, "instance.json"),
      JSON.stringify({ instance_id: "inst-1", port, version, protocol_version: 1 }),
    );

  try {
    assert.equal(serviceVersionMatches("2.4.0", "2.5.0"), false);
    assert.equal(serviceVersionMatches("2.5.0", "2.5.0"), true);
    assert.equal(serviceVersionMatches(undefined, "2.5.0"), true);

    writeInstance("2.4.0");
    assert.equal(
      await DirectTransport.create({ database, expectedVersion: "2.5.0", timeoutMs: 500 }),
      null,
    );

    writeInstance("2.5.0");
    const attached = await DirectTransport.create({
      database,
      expectedVersion: "2.5.0",
      timeoutMs: 2000,
    });
    assert.notEqual(attached, null);
    await attached?.stop();
  } finally {
    for (const client of server.clients) client.terminate();
    await new Promise<void>((resolve) => server.close(() => resolve()));
    rmSync(root, { recursive: true, force: true });
  }
});
