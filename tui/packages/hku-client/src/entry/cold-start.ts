/**
 * Cold-start ownership for TUI windows.
 *
 * By default the TUI reuses an already-running app-server service and leaves it
 * running on exit, so a launch is a WebSocket attach instead of a full
 * service boot. Pass `--cold-start` (or set `DEEPCODE_TUI_COLD_START=1` (legacy: `DEEPCODE_INK_COLD_START=1`)) to
 * force the older behaviour: claim the service for this window, stop whatever
 * daemon is still running, and start fresh.
 *
 * The registry below tracks the TUI windows attached to one service database
 * so a second window never kills the service out from under the first (and
 * the last window out is the one that stops it).
 */

import { spawnSync } from "node:child_process";
import {
  closeSync,
  existsSync,
  mkdirSync,
  openSync,
  readFileSync,
  renameSync,
  statSync,
  unlinkSync,
  writeFileSync,
} from "node:fs";
import { homedir } from "node:os";
import { basename, dirname, join, resolve } from "node:path";

import type { PythonResolution } from "./python";

const DEFAULT_DATABASE = join(homedir(), ".deepcode", "state", "deepcode.sqlite3");
const REGISTRY_PATH = join(homedir(), ".deepcode", "state", "ink-windows.json");
const LOCK_PATH = `${REGISTRY_PATH}.lock`;
const LOCK_STALE_MS = 10_000;
const LOCK_WAIT_MS = 3_000;

type Registry = { windows: Record<string, number[]> };

export type TuiWindowState = {
  /** Cold start was requested for this window. */
  enabled: boolean;
  /** This window was recorded in the registry. */
  registered: boolean;
  /** No other TUI window owns the service, so this one may restart it. */
  cold: boolean;
  /** Registry failure; callers should fall back to reusing the service. */
  error?: string;
};

export type StopServiceOptions = {
  repoRoot: string;
  python: PythonResolution;
  database?: string;
  log: (message: string) => void;
};

function databaseFor(database?: string): string {
  return resolve(database ?? DEFAULT_DATABASE);
}

function serviceKey(database?: string): string {
  return databaseFor(database).toLowerCase();
}

function serviceInstancePath(database?: string): string {
  const databasePath = databaseFor(database);
  return join(dirname(databasePath), `${basename(databasePath)}.service`, "instance.json");
}

/** A hard kill leaves instance.json behind; only a live recorded pid counts. */
function instancePid(database?: string): number | undefined {
  try {
    const parsed = JSON.parse(readFileSync(serviceInstancePath(database), "utf8")) as {
      pid?: unknown;
    };
    return typeof parsed.pid === "number" && Number.isInteger(parsed.pid) && parsed.pid > 0
      ? parsed.pid
      : undefined;
  } catch {
    return undefined;
  }
}

function isProcessAlive(pid: number): boolean {
  if (!Number.isInteger(pid) || pid <= 0) return false;
  try {
    process.kill(pid, 0);
    return true;
  } catch (error) {
    // EPERM still means the process exists; only ESRCH proves it is gone.
    return (error as NodeJS.ErrnoException).code === "EPERM";
  }
}

function readRegistry(): Registry {
  try {
    const parsed = JSON.parse(readFileSync(REGISTRY_PATH, "utf8")) as Partial<Registry>;
    const windows: Record<string, number[]> = {};
    for (const [key, pids] of Object.entries(parsed.windows ?? {})) {
      if (Array.isArray(pids)) {
        windows[key] = pids.filter((pid): pid is number => Number.isInteger(pid));
      }
    }
    return { windows };
  } catch {
    return { windows: {} };
  }
}

function pruneRegistry(registry: Registry): void {
  for (const [key, pids] of Object.entries(registry.windows)) {
    const alive = pids.filter(isProcessAlive);
    if (alive.length > 0) registry.windows[key] = alive;
    else delete registry.windows[key];
  }
}

function writeRegistry(registry: Registry): void {
  mkdirSync(dirname(REGISTRY_PATH), { recursive: true });
  const temporary = `${REGISTRY_PATH}.${process.pid}.tmp`;
  writeFileSync(temporary, JSON.stringify(registry));
  renameSync(temporary, REGISTRY_PATH);
}

async function acquireLock(): Promise<void> {
  mkdirSync(dirname(REGISTRY_PATH), { recursive: true });
  const deadline = Date.now() + LOCK_WAIT_MS;
  for (;;) {
    try {
      closeSync(openSync(LOCK_PATH, "wx"));
      return;
    } catch (error) {
      if ((error as NodeJS.ErrnoException).code !== "EEXIST") throw error;
      try {
        if (Date.now() - statSync(LOCK_PATH).mtimeMs > LOCK_STALE_MS) {
          unlinkSync(LOCK_PATH);
          continue;
        }
      } catch {
        // The holder released it between our open and stat; retry.
      }
      if (Date.now() > deadline) {
        throw new Error("timed out waiting for the TUI window registry lock");
      }
      await new Promise((resolveSleep) => setTimeout(resolveSleep, 25));
    }
  }
}

function releaseLock(): void {
  try {
    unlinkSync(LOCK_PATH);
  } catch {
    // Already gone.
  }
}

function acquireLockSync(): boolean {
  const deadline = Date.now() + 500;
  for (;;) {
    try {
      closeSync(openSync(LOCK_PATH, "wx"));
      return true;
    } catch (error) {
      if ((error as NodeJS.ErrnoException).code !== "EEXIST") return false;
      try {
        if (Date.now() - statSync(LOCK_PATH).mtimeMs > LOCK_STALE_MS) {
          unlinkSync(LOCK_PATH);
          continue;
        }
      } catch {
        // Retry.
      }
      if (Date.now() > deadline) return false;
      const until = Date.now() + 5;
      while (Date.now() < until) {
        // Best-effort blocking wait; this only runs from the exit hook.
      }
    }
  }
}

function removePid(key: string, registry: Registry): number[] {
  const remaining = (registry.windows[key] ?? []).filter((pid) => pid !== process.pid);
  if (remaining.length > 0) registry.windows[key] = remaining;
  else delete registry.windows[key];
  return remaining;
}

/**
 * Register this attached window; `cold` means no other TUI window is attached
 * to this database. Every reuse-mode window registers too, so a `--cold-start`
 * window cannot stop the service another (normally started) window is using.
 * `enabled` only says whether this window asked for a cold reset on entry.
 */
export async function registerTuiWindow(
  database: string | undefined,
  enabled: boolean,
): Promise<TuiWindowState> {
  const key = serviceKey(database);
  try {
    await acquireLock();
    try {
      const registry = readRegistry();
      pruneRegistry(registry);
      const others = (registry.windows[key] ?? []).filter((pid) => pid !== process.pid);
      const cold = others.length === 0;
      registry.windows[key] = [...others, process.pid];
      writeRegistry(registry);
      // A hard kill (SIGKILL, closed console) never reaches the async cleanup;
      // drop our pid so the next launch can prune and restart cleanly.
      process.once("exit", () => unregisterTuiWindowSync(key));
      return { enabled, registered: true, cold };
    } finally {
      releaseLock();
    }
  } catch (error) {
    return {
      enabled,
      registered: false,
      cold: false,
      error: error instanceof Error ? error.message : String(error),
    };
  }
}

/** Remove this window; `last` means no other TUI window remains. */
export async function unregisterTuiWindow(
  database: string | undefined,
): Promise<{ last: boolean }> {
  const key = serviceKey(database);
  await acquireLock();
  try {
    const registry = readRegistry();
    pruneRegistry(registry);
    const remaining = removePid(key, registry);
    writeRegistry(registry);
    return { last: remaining.length === 0 };
  } finally {
    releaseLock();
  }
}

function unregisterTuiWindowSync(key: string): void {
  if (!acquireLockSync()) return;
  try {
    const registry = readRegistry();
    pruneRegistry(registry);
    removePid(key, registry);
    writeRegistry(registry);
  } catch {
    // Best effort: a stale pid is pruned by the next launch.
  } finally {
    releaseLock();
  }
}

/**
 * Stop the service for this database. Skips the Python round-trip when no
 * instance record exists (or the recorded pid is already gone), which keeps
 * the common "already stopped" launch/exit fast.
 */
export function stopTuiService(options: StopServiceOptions): boolean {
  const instancePath = serviceInstancePath(options.database);
  if (!existsSync(instancePath)) return true;

  const pid = instancePid(options.database);
  if (pid === undefined || !isProcessAlive(pid)) {
    try {
      unlinkSync(instancePath);
    } catch {
      // Another window may have cleaned it up first.
    }
    return true;
  }

  const args = [
    ...options.python.argsPrefix,
    "deepcode.py",
    "service",
    "stop",
    "--cancel-running",
    "--timeout",
    "10",
  ];
  if (options.database) args.push("--database", options.database);

  const started = Date.now();
  const result = spawnSync(options.python.command, args, {
    cwd: options.repoRoot,
    stdio: "ignore",
    windowsHide: true,
    timeout: 60_000,
  });
  const elapsed = Date.now() - started;
  if (result.error) {
    options.log(`cold start: service stop failed: ${result.error.message}`);
    return false;
  }
  if (result.status !== 0) {
    options.log(`cold start: service stop exited ${result.status} after ${elapsed}ms`);
    return false;
  }
  options.log(`cold start: service stopped in ${elapsed}ms`);
  return true;
}
