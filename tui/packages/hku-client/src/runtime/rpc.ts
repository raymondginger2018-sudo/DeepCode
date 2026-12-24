import type {
  InitializeResult,
  JsonRpcNotification,
  JsonRpcResponse,
} from "./protocol";
import type { RpcTransport } from "./transport";

type Pending = {
  method: string;
  resolve: (value: unknown) => void;
  reject: (error: Error) => void;
  timer: NodeJS.Timeout;
};

export type NotificationListener = (method: string, params: unknown) => void;
export type DisconnectListener = (error: RpcError) => void;

export class RpcError extends Error {
  readonly code: number | undefined;

  constructor(message: string, code?: number) {
    super(message);
    this.name = "RpcError";
    this.code = code;
  }
}

/**
 * JSON-RPC over one transport: ids, per-method timeouts, notifications.
 *
 * The transport can be swapped while the client lives (`attachTransport`), so
 * a dropped relay/WebSocket can be replaced without rebuilding the listeners
 * the UI and the adapter registered.
 */
export class RpcClient {
  private transport: RpcTransport | null;
  private readonly defaultTimeoutMs: number;
  /** Server default from `capabilities.requestTimeouts.defaultSeconds`, if advertised. */
  private serverDefaultTimeoutMs: number | null = null;
  /**
   * Per-method budgets in milliseconds. Seeded with the slow-method defaults
   * the kernel uses (so a request issued before/without `initialize` still
   * gets the long budget) and refreshed from `initialize` capabilities.
   */
  private readonly methodTimeouts = new Map<string, number>([
    ["turn/start", 300_000],
    ["turn/enqueue", 300_000],
    ["initialize", 260_000],
    ["thread/context/compact", 600_000],
    ["mcp/probe", 330_000],
    ["provider/test", 120_000],
  ]);
  private nextId = 1;
  private readonly pending = new Map<number, Pending>();
  private readonly notificationListeners = new Set<NotificationListener>();
  private readonly disconnectListeners = new Set<DisconnectListener>();
  private detachers: Array<() => void> = [];
  private closed = false;

  constructor(transport: RpcTransport | null, defaultTimeoutMs = 30_000) {
    this.transport = transport;
    this.defaultTimeoutMs = defaultTimeoutMs;
    if (transport) this.listen(transport);
  }

  /** Point the client at a fresh transport after a reconnect. */
  attachTransport(transport: RpcTransport): void {
    if (this.closed) throw new RpcError("rpc client is closed");
    for (const detach of this.detachers.splice(0)) detach();
    this.transport = transport;
    this.listen(transport);
  }

  /**
   * Drop the current transport without closing it: the caller owns reconnection.
   * Pending requests fail fast instead of waiting for their timeouts.
   */
  detachTransport(reason = "connection lost"): void {
    for (const detach of this.detachers.splice(0)) detach();
    this.transport = null;
    this.failAll(new RpcError(reason));
  }

  isConnected(): boolean {
    return this.transport !== null && !this.closed;
  }

  /** Fires when the current transport exits; the client is already unusable then. */
  onDisconnect(listener: DisconnectListener): () => void {
    this.disconnectListeners.add(listener);
    return () => this.disconnectListeners.delete(listener);
  }

  request<T>(method: string, params: object = {}, options: { timeoutMs?: number } = {}): Promise<T> {
    if (this.closed) return Promise.reject(new RpcError("rpc client is closed"));
    const transport = this.transport;
    if (transport === null) {
      return Promise.reject(new RpcError("connection lost; reconnecting"));
    }
    const id = this.nextId++;
    const timeoutMs = options.timeoutMs ?? this.timeoutFor(method);
    return new Promise<T>((resolve, reject) => {
      const timer = setTimeout(() => {
        this.pending.delete(id);
        reject(new RpcError(`${method} timed out after ${timeoutMs}ms`));
      }, timeoutMs);
      this.pending.set(id, {
        method,
        resolve: (value) => resolve(value as T),
        reject,
        timer,
      });
      try {
        transport.send({ jsonrpc: "2.0", id, method, params });
      } catch (error) {
        clearTimeout(timer);
        this.pending.delete(id);
        reject(error instanceof Error ? error : new Error(String(error)));
      }
    });
  }

  async initialize(
    clientInfo: { name: string; version: string; surface: string } = {
      name: "deepcode-tui",
      version: "0.1.0",
      surface: "cli",
    },
  ): Promise<InitializeResult> {
    // Through the stdio relay, `initialize` also boots the service on a cold
    // machine (session-tree ACL hardening can take 25-90s, with a 240s cap in
    // the kernel). Keep this budget above the kernel's start timeout so a
    // booting kernel is not mistaken for a dead one.
    const result = await this.request<InitializeResult>(
      "initialize",
      { protocolVersion: "1.0", clientInfo },
      { timeoutMs: 260_000 },
    );
    this.applyTimeoutCapabilities(result?.capabilities);
    return result;
  }

  /**
   * Adopt the kernel's advertised request budgets. Called on every successful
   * initialize (start, reconnect, re-auth), so a server that advertises new
   * slow methods is honored without dropping previously learned entries.
   */
  private applyTimeoutCapabilities(
    capabilities: InitializeResult["capabilities"],
  ): void {
    const timeouts = capabilities?.requestTimeouts;
    if (!timeouts) return;
    if (
      typeof timeouts.defaultSeconds === "number" &&
      Number.isFinite(timeouts.defaultSeconds) &&
      timeouts.defaultSeconds > 0
    ) {
      this.serverDefaultTimeoutMs = Math.round(timeouts.defaultSeconds * 1000);
    }
    const methodSeconds = timeouts.methodSeconds;
    if (methodSeconds && typeof methodSeconds === "object") {
      for (const [method, seconds] of Object.entries(methodSeconds)) {
        if (typeof seconds === "number" && Number.isFinite(seconds) && seconds > 0) {
          this.methodTimeouts.set(method, Math.round(seconds * 1000));
        }
      }
    }
  }

  onNotification(listener: NotificationListener): () => void {
    this.notificationListeners.add(listener);
    return () => this.notificationListeners.delete(listener);
  }

  async close(): Promise<void> {
    if (this.closed) return;
    this.closed = true;
    for (const detach of this.detachers.splice(0)) detach();
    this.failAll(new RpcError("rpc client closed"));
    const transport = this.transport;
    this.transport = null;
    if (transport) await transport.stop();
  }

  private listen(transport: RpcTransport): void {
    this.detachers = [
      transport.onFrame((frame) => this.onFrame(frame)),
      transport.onExit((code) => this.onExit(transport, code)),
    ];
  }

  private onExit(transport: RpcTransport, code: number | null): void {
    if (this.closed || this.transport !== transport) return;
    const tail = transport.stderrTail();
    const error = new RpcError(
      `app-server exited${code === null ? "" : ` (code ${code})`}${
        tail ? `: ${tail.split("\n").slice(-3).join(" | ")}` : ""
      }`,
    );
    for (const detach of this.detachers.splice(0)) detach();
    this.transport = null;
    this.failAll(error);
    for (const listener of this.disconnectListeners) {
      try {
        listener(error);
      } catch {
        // A listener error must not break reconnection.
      }
    }
  }

  private timeoutFor(method: string): number {
    const perMethod = this.methodTimeouts.get(method);
    if (perMethod !== undefined) return perMethod;
    return this.serverDefaultTimeoutMs ?? this.defaultTimeoutMs;
  }

  private failAll(error: Error): void {
    for (const [id, pending] of this.pending) {
      clearTimeout(pending.timer);
      this.pending.delete(id);
      pending.reject(error);
    }
  }

  private onFrame(frame: Record<string, unknown>): void {
    const response = frame as Partial<JsonRpcResponse>;
    if (typeof response.id === "number") {
      const pending = this.pending.get(response.id);
      if (!pending) return;
      clearTimeout(pending.timer);
      this.pending.delete(response.id);
      if (response.error) {
        pending.reject(new RpcError(response.error.message, response.error.code));
      } else {
        pending.resolve(response.result);
      }
      return;
    }
    const notification = frame as Partial<JsonRpcNotification>;
    if (typeof notification.method === "string") {
      for (const listener of this.notificationListeners) {
        try {
          listener(notification.method, notification.params);
        } catch {
          // A listener error must not break the shared stream.
        }
      }
    }
  }
}
