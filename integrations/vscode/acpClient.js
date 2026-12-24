"use strict";

/**
 * Zero-dependency ACP (Agent Client Protocol) client over newline-delimited
 * JSON-RPC.
 *
 * DeepCode speaks ACP on stdio (`deepcode acp`). This client spawns that
 * process, performs the handshake and exposes the calls an editor integration
 * needs: sessions (new/list/load/resume/fork/delete/close/status/title/
 * options), prompts with rich content blocks, modes, model config, permission
 * requests and cancellation. It has no dependencies on `vscode` and none on
 * LESSWEB, so it can be exercised from a plain Node test.
 */

const { spawn } = require("node:child_process");
const { EventEmitter } = require("node:events");
const path = require("node:path");

const PROTOCOL_VERSION = 1;
const DEFAULT_TIMEOUT_MS = 30_000;
const DEFAULT_PROMPT_TIMEOUT_MS = 310_000;

class AcpClient extends EventEmitter {
  /**
   * @param {string[]} command argv of the agent process, e.g. ["deepcode", "acp"]
   * @param {object} [options]
   * @param {string} [options.cwd] process working directory
   * @param {NodeJS.ProcessEnv} [options.env]
   * @param {(request: {sessionId: string, toolCall: any, options: any[]}) => Promise<string|null>} [options.requestPermission]
   */
  constructor(command, options = {}) {
    super();
    if (!Array.isArray(command) || command.length === 0) {
      throw new Error("ACP command must be a non-empty array");
    }
    this.command = command;
    this.cwd = options.cwd || process.cwd();
    this.env = { ...process.env, ...(options.env || {}) };
    this.requestPermission =
      options.requestPermission || (async () => null);
    this.timeoutMs = options.timeoutMs || DEFAULT_TIMEOUT_MS;
    this.promptTimeoutMs = options.promptTimeoutMs || DEFAULT_PROMPT_TIMEOUT_MS;
    this.process = null;
    this.buffer = "";
    this.nextId = 1;
    this.pending = new Map();
    this.sessionId = null;
    this.sessionResult = null;
    this.initializeResult = null;
    this.disposed = false;
  }

  /** Spawn the agent and perform `initialize`. */
  async start() {
    if (this.process) {
      return this.initializeResult;
    }
    const [file, ...args] = this.command;
    const useShell = shouldUseShell(file);
    this.process = spawn(file, args, {
      cwd: this.cwd,
      env: this.env,
      shell: useShell,
      stdio: ["pipe", "pipe", "pipe"],
      windowsHide: true,
    });
    this.process.stdout.setEncoding("utf8");
    this.process.stdout.on("data", (chunk) => this._onData(chunk));
    this.process.stderr.setEncoding("utf8");
    this.process.stderr.on("data", (chunk) => this.emit("stderr", chunk));
    this.process.on("error", (error) => this._failAll(error));
    this.process.on("close", (code) => {
      this._failAll(
        new Error(`ACP agent exited${code === null ? "" : ` (code ${code})`}`)
      );
      this.emit("exit", code);
    });

    this.initializeResult = await this.request("initialize", {
      protocolVersion: PROTOCOL_VERSION,
      clientCapabilities: {
        fs: { readTextFile: false, writeTextFile: false },
        terminal: false,
      },
    });
    return this.initializeResult;
  }

  /** Authenticate with the first advertised method, if the agent lists one. */
  async authenticate() {
    const methods = this.initializeResult?.authMethods || [];
    if (methods.length === 0) {
      return null;
    }
    return this.request("authenticate", { methodId: methods[0].id });
  }

  /**
   * Open one ACP session rooted at `cwd`.
   *
   * @param {string} cwd
   * @param {object} [options]
   * @param {string[]} [options.additionalDirectories]
   * @param {{mode: string, content: {type: string, text: string}[]}} [options.systemPrompt]
   * @param {{configId: string, value: string}[]} [options.configOptions]
   * @returns {Promise<string>} the session id
   */
  async newSession(cwd, options = {}) {
    const params = {
      cwd: cwd || this.cwd,
      mcpServers: [],
    };
    if (options.additionalDirectories?.length) {
      params.additionalDirectories = options.additionalDirectories;
    }
    if (options.systemPrompt) {
      params.systemPrompt = options.systemPrompt;
    }
    if (options.configOptions?.length) {
      params.configOptions = options.configOptions;
    }
    this.sessionResult = await this.request("session/new", params);
    this.sessionId = this.sessionResult.sessionId;
    return this.sessionId;
  }

  /** List sessions for a workspace (the current one by default). */
  async listSessions(cwd = this.cwd) {
    return this.request("session/list", { cwd });
  }

  /** Replay a saved session's history, then make it current. */
  async loadSession(sessionId, cwd = this.cwd) {
    this.sessionResult = await this.request("session/load", {
      sessionId,
      cwd: cwd || this.cwd,
      mcpServers: [],
    });
    this.sessionId = sessionId;
    return this.sessionResult;
  }

  /** Reopen a saved session without replaying its history. */
  async resumeSession(sessionId, cwd = this.cwd) {
    this.sessionResult = await this.request("session/resume", {
      sessionId,
      cwd: cwd || this.cwd,
      mcpServers: [],
    });
    this.sessionId = sessionId;
    return this.sessionResult;
  }

  async forkSession(sessionId = this.sessionId, cwd = this.cwd) {
    const result = await this.request("session/fork", {
      sessionId,
      cwd: cwd || this.cwd,
      mcpServers: [],
    });
    this.sessionResult = result;
    this.sessionId = result.sessionId;
    return result.sessionId;
  }

  async deleteSession(sessionId) {
    return this.request("session/delete", { sessionId });
  }

  async closeSession(sessionId = this.sessionId) {
    return this.request("session/close", { sessionId });
  }

  async sessionStatus(sessionId = this.sessionId) {
    return this.request("session/status", { sessionId });
  }

  async sessionOptions(cwd = this.cwd, sessionId = this.sessionId) {
    const params = { cwd: cwd || this.cwd };
    if (sessionId) {
      params.sessionId = sessionId;
    }
    return this.request("session/options", params);
  }

  async setSessionTitle(sessionId, title) {
    return this.request("session/set_title", { sessionId, title });
  }

  async setSessionMode(modeId, sessionId = this.sessionId) {
    return this.request("session/set_mode", { sessionId, modeId });
  }

  async setConfigOption(configId, value, sessionId = this.sessionId) {
    return this.request("session/set_config_option", {
      sessionId,
      configId,
      value,
    });
  }

  /**
   * Send a prompt and resolve with the ACP PromptResponse when the turn ends.
   * Live chunks arrive as `update` events. `prompt` is a string or an array
   * of ACP content blocks.
   */
  async prompt(prompt, sessionId = this.sessionId) {
    if (!sessionId) {
      throw new Error("No ACP session; call newSession first");
    }
    const blocks =
      typeof prompt === "string" ? [{ type: "text", text: prompt }] : prompt;
    return this.request(
      "session/prompt",
      { sessionId, prompt: blocks },
      this.promptTimeoutMs
    );
  }

  /** Ask the agent to stop the current turn (a notification, no response). */
  cancel(sessionId = this.sessionId) {
    if (sessionId && this.process && !this.disposed) {
      this._write({
        jsonrpc: "2.0",
        method: "session/cancel",
        params: { sessionId },
      });
    }
  }

  /** Send one JSON-RPC request and resolve with its result. */
  request(method, params, timeoutMs = this.timeoutMs) {
    if (this.disposed) {
      return Promise.reject(new Error("ACP client is disposed"));
    }
    const id = this.nextId++;
    return new Promise((resolve, reject) => {
      const timer = setTimeout(() => {
        this.pending.delete(id);
        reject(new Error(`ACP ${method} timed out after ${timeoutMs} ms`));
      }, timeoutMs);
      timer.unref?.();
      this.pending.set(id, { resolve, reject, timer });
      this._write({ jsonrpc: "2.0", id, method, params });
    });
  }

  dispose() {
    if (this.disposed) {
      return;
    }
    this.disposed = true;
    this._failAll(new Error("ACP client disposed"));
    if (this.process) {
      try {
        this.process.kill();
      } catch {
        // already gone
      }
      this.process = null;
    }
  }

  // -- wire ------------------------------------------------------------------

  _write(message) {
    if (!this.process || !this.process.stdin.writable) {
      return;
    }
    this.process.stdin.write(`${JSON.stringify(message)}\n`);
  }

  _onData(chunk) {
    this.buffer += chunk;
    let index;
    while ((index = this.buffer.indexOf("\n")) >= 0) {
      const line = this.buffer.slice(0, index).trim();
      this.buffer = this.buffer.slice(index + 1);
      if (!line) {
        continue;
      }
      let message;
      try {
        message = JSON.parse(line);
      } catch (error) {
        this.emit("protocolError", new Error(`Bad ACP frame: ${error.message}`));
        continue;
      }
      this._route(message);
    }
  }

  _route(message) {
    if (message.id !== undefined && message.method) {
      this._onRequest(message);
      return;
    }
    if (message.id !== undefined) {
      const entry = this.pending.get(message.id);
      if (!entry) {
        return;
      }
      this.pending.delete(message.id);
      clearTimeout(entry.timer);
      if (message.error) {
        const error = new Error(
          message.error.message || "ACP request failed"
        );
        error.code = message.error.code;
        error.data = message.error.data;
        entry.reject(error);
      } else {
        entry.resolve(message.result);
      }
      return;
    }
    if (message.method) {
      this.emit("notification", message);
      if (message.method === "session/update") {
        this.emit("update", message.params);
      }
    }
  }

  async _onRequest(message) {
    if (message.method !== "session/request_permission") {
      this._write({
        jsonrpc: "2.0",
        id: message.id,
        error: { code: -32601, message: `Unsupported client method ${message.method}` },
      });
      return;
    }
    const params = message.params || {};
    let optionId = null;
    try {
      optionId = await this.requestPermission({
        sessionId: params.sessionId,
        toolCall: params.toolCall,
        options: params.options || [],
      });
    } catch (error) {
      this.emit("protocolError", error);
    }
    const outcome = optionId
      ? { outcome: { outcome: "selected", optionId } }
      : { outcome: { outcome: "cancelled" } };
    this._write({ jsonrpc: "2.0", id: message.id, result: outcome });
  }

  _failAll(error) {
    for (const [id, entry] of this.pending) {
      clearTimeout(entry.timer);
      entry.reject(error);
      this.pending.delete(id);
    }
  }
}

function shouldUseShell(file) {
  if (process.platform !== "win32") {
    return false;
  }
  // A bare name resolves through PATHEXT (npm-style .cmd shims) only under a
  // shell; an explicit .exe path spawns directly.
  return !path.extname(file) && !path.isAbsolute(file);
}

module.exports = { AcpClient, PROTOCOL_VERSION };
