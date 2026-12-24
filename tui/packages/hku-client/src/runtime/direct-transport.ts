import { readFileSync } from "node:fs";
import { homedir } from "node:os";
import { join } from "node:path";

import WebSocket from "ws";

import type { FrameListener, RpcTransport } from "./transport";

type ServiceInstance = {
  instance_id?: string;
  port?: number;
  version?: string;
  protocol_version?: number;
};

/**
 * Whether a service record is from the build the client expects. A record
 * without a version (older writers) is still attachable; a known mismatch is
 * not: the service is from a previous build and would report its stale version.
 */
export function serviceVersionMatches(
  instanceVersion: string | undefined,
  expectedVersion: string | undefined,
): boolean {
  if (!expectedVersion || !instanceVersion) return true;
  return instanceVersion === expectedVersion;
}

/**
 * Talk to the already-running local service over its authenticated WebSocket
 * (`/api/rpc`), skipping the `python -m app_server` stdio relay entirely.
 *
 * Falls back to the relay when the service record/token is missing or the
 * socket cannot open, so a cold machine still starts (the relay starts the
 * service on demand).
 *
 * `ws` is used instead of the global WHATWG WebSocket because the service
 * authenticates native clients with handshake headers, which the built-in
 * implementation cannot send.
 */
export class DirectTransport implements RpcTransport {
  private readonly socket: WebSocket;
  private readonly frameListeners = new Set<FrameListener>();
  private readonly exitListeners = new Set<(code: number | null) => void>();
  private readonly stderrListeners = new Set<(chunk: string) => void>();
  private pending: string[] = [];
  private stopped = false;

  private constructor(socket: WebSocket) {
    this.socket = socket;
    socket.on("message", (data: WebSocket.RawData) => {
      const text = Array.isArray(data)
        ? Buffer.concat(data).toString("utf8")
        : Buffer.isBuffer(data)
          ? data.toString("utf8")
          : String(data);
      this.consume(text);
    });
    socket.on("error", () => this.fail());
    socket.on("close", () => this.fail());
  }

  static async create(options: {
    database?: string;
    expectedVersion?: string;
    timeoutMs?: number;
  } = {}): Promise<DirectTransport | null> {
    const database =
      options.database ??
      join(homedir(), ".deepcode", "state", "deepcode.sqlite3");
    const directory = `${database}.service`;
    let instance: ServiceInstance;
    let token: string;
    try {
      instance = JSON.parse(
        readFileSync(join(directory, "instance.json"), "utf8"),
      ) as ServiceInstance;
      token = readFileSync(join(directory, "token"), "utf8").trim();
    } catch {
      return null;
    }
    if (!instance.port || !instance.instance_id || !token) return null;
    // Skip a service left running by a previous build: the relay restarts an
    // idle mismatched service and reports the current kernel version.
    if (!serviceVersionMatches(instance.version, options.expectedVersion)) return null;

    const socket = new WebSocket(`ws://127.0.0.1:${instance.port}/api/rpc`, {
      headers: {
        Authorization: `Bearer ${token}`,
        "X-DeepCode-Instance": instance.instance_id,
      },
      handshakeTimeout: options.timeoutMs ?? 2500,
    });
    const transport = new DirectTransport(socket);
    const opened = await new Promise<boolean>((resolve) => {
      const timer = setTimeout(() => resolve(false), options.timeoutMs ?? 2500);
      socket.once("open", () => {
        clearTimeout(timer);
        resolve(true);
      });
      socket.once("error", () => {
        clearTimeout(timer);
        resolve(false);
      });
    });
    if (!opened) {
      try {
        socket.terminate();
      } catch {
        /* ignore */
      }
      return null;
    }
    transport.flush();
    return transport;
  }

  start(): void {
    /* Created already connected. */
  }

  send(frame: unknown): void {
    const line = `${JSON.stringify(frame)}\n`;
    if (this.socket.readyState === WebSocket.OPEN) {
      this.socket.send(line);
    } else if (!this.stopped) {
      this.pending.push(line);
    }
  }

  onFrame(listener: FrameListener): () => void {
    this.frameListeners.add(listener);
    return () => this.frameListeners.delete(listener);
  }

  onExit(listener: (code: number | null) => void): () => void {
    this.exitListeners.add(listener);
    return () => this.exitListeners.delete(listener);
  }

  onStderr(listener: (chunk: string) => void): () => void {
    this.stderrListeners.add(listener);
    return () => this.stderrListeners.delete(listener);
  }

  stderrTail(): string {
    return "";
  }

  async stop(): Promise<void> {
    if (this.stopped) return;
    this.stopped = true;
    try {
      this.socket.close();
    } catch {
      /* already closed */
    }
  }

  private flush(): void {
    const queued = this.pending.splice(0);
    for (const line of queued) this.socket.send(line);
  }

  private consume(chunk: string): void {
    for (const line of chunk.split("\n")) {
      if (!line.trim()) continue;
      let frame: Record<string, unknown>;
      try {
        const parsed = JSON.parse(line);
        if (parsed === null || typeof parsed !== "object" || Array.isArray(parsed)) continue;
        frame = parsed as Record<string, unknown>;
      } catch {
        continue;
      }
      for (const listener of this.frameListeners) {
        try {
          listener(frame);
        } catch {
          // listener isolation
        }
      }
    }
  }

  private fail(): void {
    if (this.stopped) return;
    this.stopped = true;
    for (const listener of this.exitListeners) {
      try {
        listener(null);
      } catch {
        /* ignore */
      }
    }
  }
}
