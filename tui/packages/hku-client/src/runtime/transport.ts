import { spawn, type ChildProcessWithoutNullStreams } from "node:child_process";

export type LaunchSpec = {
  command: string;
  args: string[];
  cwd: string;
  env?: NodeJS.ProcessEnv;
};

export type FrameListener = (frame: Record<string, unknown>) => void;

/** Common surface RpcClient needs; stdio relay or direct WebSocket both fit. */
export interface RpcTransport {
  start(): void;
  send(frame: unknown): void;
  onFrame(listener: FrameListener): () => void;
  onExit(listener: (code: number | null) => void): () => void;
  onStderr(listener: (chunk: string) => void): () => void;
  stderrTail(): string;
  stop(): Promise<void>;
}

const MAX_STDERR_CHARS = 16 * 1024;
const NEWLINE = 0x0a;

/**
 * The stdio relay: one JSON-RPC object per line on stdout, protocol only.
 * stdout is always piped (never inherited); stderr is kept in a ring buffer
 * so a failed handshake can be reported with the server's own words.
 */
export class StdioTransport implements RpcTransport {
  private readonly spec: LaunchSpec;
  private child: ChildProcessWithoutNullStreams | null = null;
  private pending: Buffer<ArrayBufferLike> = Buffer.alloc(0);
  private stderrText = "";
  private readonly frameListeners = new Set<FrameListener>();
  private readonly exitListeners = new Set<(code: number | null) => void>();
  private readonly stderrListeners = new Set<(chunk: string) => void>();
  private stopping = false;

  constructor(spec: LaunchSpec) {
    this.spec = spec;
  }

  start(): void {
    if (this.child) return;
    const child = spawn(this.spec.command, this.spec.args, {
      cwd: this.spec.cwd,
      env: {
        ...process.env,
        PYTHONUTF8: "1",
        PYTHONIOENCODING: "utf-8",
        ...this.spec.env,
      },
      stdio: ["pipe", "pipe", "pipe"],
      windowsHide: true,
      shell: false,
    });
    this.child = child;

    // A spawn failure (ENOENT/EACCES on Windows) may only emit 'error', never
    // 'exit'; both paths notify exit listeners exactly once so pending RPCs
    // (initialize in particular) fail fast instead of hanging for 260s.
    let exitNotified = false;
    const notifyExit = (code: number | null): void => {
      if (exitNotified) return;
      exitNotified = true;
      this.child = null;
      for (const listener of this.exitListeners) listener(code);
    };

    child.stdout.on("data", (chunk: Buffer) => this.consume(chunk));
    child.stderr.on("data", (chunk: Buffer) => {
      const text = chunk.toString("utf8");
      this.stderrText = (this.stderrText + text).slice(-MAX_STDERR_CHARS);
      for (const listener of this.stderrListeners) listener(text);
    });
    child.on("error", (error) => {
      this.stderrText = `${this.stderrText}\n${String(error)}`.slice(-MAX_STDERR_CHARS);
      notifyExit(null);
    });
    // A write racing the server's exit surfaces as an async EPIPE on stdin.
    // Without a listener that 'error' event is uncaught and kills the client.
    child.stdin.on("error", (error) => {
      this.stderrText = `${this.stderrText}\nstdin: ${String(error)}`.slice(-MAX_STDERR_CHARS);
    });
    child.on("exit", (code) => notifyExit(code));
  }

  send(frame: unknown): void {
    const child = this.child;
    if (!child || !child.stdin.writable) {
      throw new Error("app-server process is not running");
    }
    try {
      child.stdin.write(`${JSON.stringify(frame)}\n`);
    } catch {
      // The process died between the writable check and the write.
      throw new Error("app-server process is not running");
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
    return this.stderrText.trim();
  }

  async stop(): Promise<void> {
    if (this.stopping) return;
    this.stopping = true;
    const child = this.child;
    if (!child) return;
    try {
      if (child.stdin.writable) {
        child.stdin.write(`${JSON.stringify({ jsonrpc: "2.0", id: -1, method: "shutdown", params: {} })}\n`);
        child.stdin.end();
      }
    } catch {
      // The process may already be gone; the kill below is the backstop.
    }
    await new Promise<void>((resolve) => {
      const timer = setTimeout(() => {
        try {
          child.kill();
        } catch {
          // already exited
        }
        resolve();
      }, 2000);
      child.once("exit", () => {
        clearTimeout(timer);
        resolve();
      });
    });
    this.child = null;
  }

  private consume(chunk: Buffer): void {
    this.pending = this.pending.length === 0 ? chunk : Buffer.concat([this.pending, chunk]);
    let index = this.pending.indexOf(NEWLINE);
    while (index >= 0) {
      const line = this.pending.subarray(0, index).toString("utf8").replace(/\r$/, "");
      this.pending = this.pending.subarray(index + 1);
      if (line.trim()) this.dispatch(line);
      index = this.pending.indexOf(NEWLINE);
    }
    // A pathological peer must not grow this buffer without bound.
    if (this.pending.length > 8 * 1024 * 1024) this.pending = Buffer.alloc(0);
  }

  private dispatch(line: string): void {
    let frame: Record<string, unknown>;
    try {
      const parsed = JSON.parse(line);
      if (parsed === null || typeof parsed !== "object" || Array.isArray(parsed)) return;
      frame = parsed as Record<string, unknown>;
    } catch {
      // A non-protocol line on stdout is a bug in the relay; keep reading.
      this.stderrText = `${this.stderrText}\n[non-json stdout] ${line}`.slice(-MAX_STDERR_CHARS);
      return;
    }
    for (const listener of this.frameListeners) {
      try {
        listener(frame);
      } catch {
        // One bad listener must not take down the stream.
      }
    }
  }
}
