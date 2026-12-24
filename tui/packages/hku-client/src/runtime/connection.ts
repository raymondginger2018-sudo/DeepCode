import type { InitializeResult } from "./protocol";
import { DirectTransport } from "./direct-transport";
import { RpcClient, RpcError } from "./rpc";
import { StdioTransport, type LaunchSpec, type RpcTransport } from "./transport";

export type ConnectionStatus = "connecting" | "ready" | "reconnecting" | "closed";

export type ConnectionManagerOptions = {
  /** Spawn spec for the stdio relay (starts the service when none is running). */
  launch: () => LaunchSpec;
  database?: string;
  /** Attach to an already-running service over its WebSocket before spawning. */
  preferDirect?: boolean;
  /** Version the running service must report to be attached directly. */
  expectedServiceVersion?: string;
  log?: (message: string) => void;
  minDelayMs?: number;
  maxDelayMs?: number;
  /** Test seam: replace the direct/stdio transport choice. */
  openTransport?: () => Promise<RpcTransport | null>;
  sleep?: (ms: number) => Promise<void>;
};

/**
 * Owns the connection to the app-server: one RpcClient whose transport can be
 * replaced. A dropped relay/WebSocket starts a backoff loop that re-attaches
 * (WebSocket first, then a fresh stdio relay) and re-initializes; the UI keeps
 * its listeners and the adapter replays whatever it missed from the event log.
 */
export class ConnectionManager {
  readonly rpc: RpcClient;
  private readonly options: ConnectionManagerOptions;
  private status: ConnectionStatus = "connecting";
  private stopping = false;
  private starting = false;
  private reconnectRun: Promise<boolean> | null = null;
  private lastStderr = "";
  /** Last transport opened, kept for its stderr ring after a failed handshake. */
  private lastTransport: RpcTransport | null = null;
  private readonly statusListeners = new Set<(status: ConnectionStatus) => void>();
  private readonly reconnectedListeners = new Set<() => void>();

  constructor(options: ConnectionManagerOptions) {
    this.options = options;
    this.rpc = new RpcClient(null);
    this.rpc.onDisconnect((error) => {
      if (this.stopping || this.starting) return;
      this.scheduleReconnect(error);
    });
  }

  async start(): Promise<InitializeResult> {
    this.starting = true;
    try {
      const transport = await this.openTransport();
      this.lastTransport = transport;
      this.rpc.attachTransport(transport);
      // Keep stderr available if the handshake fails, before `stop` clears it.
      this.lastStderr = transport.stderrTail();
      const initialized = await this.rpc.initialize();
      if (initialized.protocolVersion !== "1.0") {
        throw new Error(`unsupported protocol version ${initialized.protocolVersion}`);
      }
      this.status = "ready";
      this.notifyStatus();
      return initialized;
    } catch (error) {
      this.lastStderr = this.lastStderr || this.rpcTransportTail();
      this.rpc.detachTransport(error instanceof Error ? error.message : String(error));
      throw error;
    } finally {
      this.starting = false;
    }
  }

  getStatus(): ConnectionStatus {
    return this.status;
  }

  stderrTail(): string {
    return this.lastStderr || this.rpcTransportTail();
  }

  onStatus(listener: (status: ConnectionStatus) => void): () => void {
    this.statusListeners.add(listener);
    return () => this.statusListeners.delete(listener);
  }

  /** Fires after a reconnect has re-initialized the new transport. */
  onReconnected(listener: () => void): () => void {
    this.reconnectedListeners.add(listener);
    return () => this.reconnectedListeners.delete(listener);
  }

  async stop(): Promise<void> {
    if (this.stopping) return;
    this.stopping = true;
    this.status = "closed";
    this.notifyStatus();
    await this.rpc.close();
  }

  private scheduleReconnect(error: RpcError): void {
    if (this.reconnectRun) return;
    this.options.log?.(`connection lost (${error.message}); reconnecting`);
    this.status = "reconnecting";
    this.notifyStatus();
    this.reconnectRun = this.reconnectLoop().finally(() => {
      this.reconnectRun = null;
    });
  }

  private async reconnectLoop(): Promise<boolean> {
    let delay = this.options.minDelayMs ?? 250;
    const maxDelay = this.options.maxDelayMs ?? 10_000;
    for (;;) {
      if (this.stopping) return false;
      await this.sleep(delay);
      if (this.stopping) return false;
      let transport: RpcTransport | null = null;
      try {
        transport = await this.openTransport();
        this.lastTransport = transport;
        this.rpc.attachTransport(transport);
        const initialized = await this.rpc.initialize();
        if (initialized.protocolVersion !== "1.0") {
          throw new Error(`unsupported protocol version ${initialized.protocolVersion}`);
        }
        this.status = "ready";
        this.notifyStatus();
        this.options.log?.("reconnected");
        for (const listener of this.reconnectedListeners) {
          try {
            listener();
          } catch {
            // A resync failure must not take down the connection.
          }
        }
        return true;
      } catch (error) {
        this.lastStderr = transport?.stderrTail() || this.lastStderr;
        try {
          await transport?.stop();
        } catch {
          /* already gone */
        }
        this.rpc.detachTransport(error instanceof Error ? error.message : String(error));
        this.options.log?.(
          `reconnect failed (${error instanceof Error ? error.message : String(error)}); retrying in ${delay}ms`,
        );
        delay = Math.min(Math.round(delay * 2), maxDelay);
      }
    }
  }

  private async openTransport(): Promise<RpcTransport> {
    if (this.options.openTransport) {
      const transport = await this.options.openTransport();
      if (transport === null) throw new Error("no transport available");
      return transport;
    }
    if (this.options.preferDirect !== false) {
      const direct = await DirectTransport.create({
        database: this.options.database,
        expectedVersion: this.options.expectedServiceVersion,
      });
      if (direct !== null) return direct;
    }
    const transport = new StdioTransport(this.options.launch());
    transport.start();
    return transport;
  }

  private rpcTransportTail(): string {
    // The RpcClient does not expose its transport; diagnostics come from the
    // last transport we opened (recorded in start/reconnect loops).
    try {
      return this.lastTransport?.stderrTail() ?? "";
    } catch {
      return "";
    }
  }

  private sleep(ms: number): Promise<void> {
    if (this.options.sleep) return this.options.sleep(ms);
    return new Promise((resolve) => setTimeout(resolve, ms));
  }

  private notifyStatus(): void {
    for (const listener of this.statusListeners) {
      try {
        listener(this.status);
      } catch {
        // listener isolation
      }
    }
  }
}
