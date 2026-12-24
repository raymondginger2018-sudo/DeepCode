"use strict";

/**
 * DeepCode for VS Code — a zero-dependency ACP (Agent Client Protocol) client.
 *
 * The extension spawns `deepcode acp` and renders its streamed session in a
 * webview: Markdown answers, reasoning, tool cards with diffs and locations,
 * plans, notices, usage, permission modes, the model picker, slash commands
 * and workspace session history. All work — model calls, tools, approvals,
 * sessions — stays in the Python harness; this file only owns the editor-facing
 * surface, so it cannot drift from the other clients.
 *
 * Nothing here imports or requires the INK client (`ink/`).
 */

const crypto = require("node:crypto");
const path = require("node:path");
const vscode = require("vscode");
const { AcpClient } = require("./acpClient");
const {
  composePrompt,
  formatEditorContext,
  proposedEdit,
  resolveEditPath,
} = require("./editorContext");

const DEFAULT_COMMAND = ["deepcode", "acp"];
const STATUS_INTRO =
  "DeepCode edits your workspace through the agent; approvals appear here.";
const PROPOSED_SCHEME = "deepcode-proposed";
const MAX_PROPOSED_DOCUMENTS = 40;
const MAX_ATTACHMENTS = 8;
const MAX_ATTACHMENT_BYTES = 10 * 1024 * 1024;
const SEVERITY_NAMES = ["error", "warning", "information", "hint"];
const IMAGE_TYPES = {
  ".png": "image/png",
  ".jpg": "image/jpeg",
  ".jpeg": "image/jpeg",
  ".gif": "image/gif",
  ".webp": "image/webp",
  ".bmp": "image/bmp",
};
const TEXT_EXTENSIONS = new Set([
  ".txt",
  ".md",
  ".markdown",
  ".json",
  ".jsonc",
  ".yaml",
  ".yml",
  ".toml",
  ".ini",
  ".cfg",
  ".py",
  ".js",
  ".jsx",
  ".ts",
  ".tsx",
  ".mjs",
  ".cjs",
  ".css",
  ".scss",
  ".html",
  ".htm",
  ".xml",
  ".sh",
  ".bash",
  ".ps1",
  ".bat",
  ".cmd",
  ".sql",
  ".java",
  ".kt",
  ".go",
  ".rs",
  ".c",
  ".h",
  ".cpp",
  ".hpp",
  ".cs",
  ".rb",
  ".php",
  ".lua",
  ".vue",
  ".svelte",
  ".log",
]);

/** @type {ProposedContentProvider} */
let proposedProvider;
/** @type {ChatPanel | undefined} */
let activePanel;

function activate(context) {
  const output = vscode.window.createOutputChannel("DeepCode");
  context.subscriptions.push(output);

  proposedProvider = new ProposedContentProvider();
  context.subscriptions.push(
    vscode.workspace.registerTextDocumentContentProvider(
      PROPOSED_SCHEME,
      proposedProvider
    ),
    proposedProvider
  );

  const status = vscode.window.createStatusBarItem(
    vscode.StatusBarAlignment.Right,
    90
  );
  status.text = "$(sparkle) DeepCode";
  status.tooltip = "Open the DeepCode chat";
  status.command = "deepcode.openChat";
  status.show();
  context.subscriptions.push(status);

  context.subscriptions.push(
    vscode.commands.registerCommand("deepcode.openChat", () => {
      ChatPanel.show(context, output);
    }),
    vscode.commands.registerCommand("deepcode.newSession", async () => {
      await ChatPanel.show(context, output).newSession();
    }),
    vscode.commands.registerCommand("deepcode.sessions", async () => {
      await ChatPanel.show(context, output).showSessions();
    }),
    vscode.commands.registerCommand("deepcode.cancel", () => {
      activePanel?.cancel();
    }),
    vscode.commands.registerCommand("deepcode.restart", async () => {
      await ChatPanel.show(context, output).restart();
    })
  );

  context.subscriptions.push(
    vscode.workspace.onDidChangeConfiguration((event) => {
      if (activePanel && event.affectsConfiguration("deepcode")) {
        activePanel.restart();
      }
    })
  );
}

function deactivate() {
  activePanel?.dispose();
  activePanel = undefined;
  proposedProvider = undefined;
}

/**
 * Backs "DeepCode: proposed change" diff tabs. Virtual documents are bounded:
 * each new proposal evicts the oldest, so a long session cannot grow the map.
 */
class ProposedContentProvider {
  constructor() {
    this.documents = new Map();
    this.changed = new vscode.EventEmitter();
    this.onDidChange = this.changed.event;
  }

  set(uri, content) {
    const key = uri.toString();
    this.documents.delete(key);
    this.documents.set(key, content);
    while (this.documents.size > MAX_PROPOSED_DOCUMENTS) {
      this.documents.delete(this.documents.keys().next().value);
    }
    this.changed.fire(uri);
  }

  provideTextDocumentContent(uri) {
    return this.documents.get(uri.toString()) ?? "";
  }

  dispose() {
    this.changed.dispose();
    this.documents.clear();
  }
}

class ChatPanel {
  /**
   * @param {vscode.ExtensionContext} context
   * @param {vscode.OutputChannel} output
   */
  constructor(context, output) {
    this.context = context;
    this.output = output;
    this.client = null;
    this.startPromise = null;
    this.prompting = false;
    this.disposed = false;
    this.sessionId = null;
    this.sessionTitle = "";
    this.modes = null;
    this.configOptions = [];
    this.attachments = [];

    this.panel = vscode.window.createWebviewPanel(
      "deepcode.chat",
      "DeepCode",
      vscode.ViewColumn.Beside,
      {
        enableScripts: true,
        retainContextWhenHidden: true,
        localResourceRoots: [
          vscode.Uri.joinPath(context.extensionUri, "webview"),
        ],
      }
    );
    this.panel.webview.html = this._html(this.panel.webview);
    this.panel.onDidDispose(() => this.dispose());
    this.panel.webview.onDidReceiveMessage(
      (message) => this._onMessage(message),
      null,
      context.subscriptions
    );
    this.post({ type: "status", text: STATUS_INTRO });
  }

  /**
   * @param {vscode.ExtensionContext} context
   * @param {vscode.OutputChannel} output
   * @returns {ChatPanel}
   */
  static show(context, output) {
    if (activePanel && !activePanel.disposed) {
      activePanel.panel.reveal(vscode.ViewColumn.Beside);
      return activePanel;
    }
    activePanel = new ChatPanel(context, output);
    return activePanel;
  }

  // -- agent lifecycle --------------------------------------------------------

  async _ensureClient() {
    if (this.client) {
      return this.client;
    }
    if (this.startPromise) {
      return this.startPromise;
    }
    this.startPromise = this._startClient().finally(() => {
      this.startPromise = null;
    });
    return this.startPromise;
  }

  async _startClient() {
    this.output.appendLine("[deepcode] starting ACP agent");
    const command = vscode.workspace
      .getConfiguration("deepcode")
      .get("acpCommand", DEFAULT_COMMAND);
    const configuredCwd = (
      vscode.workspace.getConfiguration("deepcode").get("acpCwd", "") || ""
    ).trim();
    const cwd = configuredCwd || defaultWorkspaceFolder();

    if (!Array.isArray(command) || command.length === 0) {
      throw new Error(
        'deepcode.acpCommand must be an array like ["deepcode", "acp"]'
      );
    }

    this.output.appendLine(
      `[deepcode] starting ${command.join(" ")} (cwd: ${cwd || process.cwd()})`
    );
    const client = new AcpClient(command, {
      cwd,
      requestPermission: (request) => this._askPermission(request),
    });
    client.on("stderr", (chunk) => this.output.append(chunk));
    client.on("protocolError", (error) =>
      this.output.appendLine(`[deepcode] protocol: ${error.message}`)
    );
    client.on("exit", (code) => {
      this.output.appendLine(`[deepcode] agent exited (${code})`);
      if (this.client === client) {
        this.client = null;
      }
      if (!this.disposed) {
        this.post({
          type: "status",
          text: `Agent exited (${code}). Run "DeepCode: Restart Agent" to reconnect.`,
        });
        this.post({ type: "turnEnd", stopReason: "agent_exited" });
      }
    });
    client.on("update", (params) => this._onUpdate(params));

    this.client = client;
    try {
      const initialized = await client.start();
      this.output.appendLine(
        `[deepcode] ${initialized.agentInfo?.name || "agent"} ${
          initialized.agentInfo?.version || ""
        }`.trim()
      );
      try {
        await client.authenticate();
      } catch (error) {
        // A missing provider is actionable, not fatal to the connection.
        this.post({
          type: "error",
          text: `Authentication failed: ${error.message}. Configure one with "deepcode provider set".`,
        });
      }
      await this._newSession(client);
      return client;
    } catch (error) {
      this.client = null;
      client.dispose();
      throw error;
    }
  }

  _workspaceCwd() {
    const configured = (
      vscode.workspace.getConfiguration("deepcode").get("acpCwd", "") || ""
    ).trim();
    return configured || defaultWorkspaceFolder() || process.cwd();
  }

  _postSession() {
    this.post({
      type: "session",
      id: this.sessionId,
      cwd: this._workspaceCwd(),
      title: this.sessionTitle,
      modes: this.modes,
      configOptions: this.configOptions,
    });
    this.post({ type: "attachments", attachments: [] });
  }

  _postMeta() {
    this.post({
      type: "meta",
      id: this.sessionId,
      title: this.sessionTitle,
      modes: this.modes,
      configOptions: this.configOptions,
    });
  }

  _rememberResult(result) {
    if (!result || typeof result !== "object") {
      return;
    }
    if (result.modes) {
      this.modes = result.modes;
    }
    if (Array.isArray(result.configOptions)) {
      this.configOptions = result.configOptions;
    }
  }

  async _newSession(client = this.client) {
    if (!client) {
      return null;
    }
    const cwd = this._workspaceCwd();
    const sessionId = await client.newSession(cwd);
    this.sessionId = sessionId;
    this.sessionTitle = "";
    this.attachments = [];
    this._rememberResult(client.sessionResult);
    this.output.appendLine(`[deepcode] session ${sessionId} in ${cwd}`);
    this._postSession();
    return sessionId;
  }

  async newSession() {
    try {
      this.post({ type: "status", text: "Starting a new session…" });
      const client = await this._ensureClient();
      await this._newSession(client);
      this.post({ type: "status", text: "New session ready." });
    } catch (error) {
      this._report("Could not start a session", error);
    }
  }

  async restart() {
    this._disposeClient();
    this.sessionId = null;
    this.attachments = [];
    this.post({ type: "status", text: "Agent restarted with current settings." });
    await this.newSession();
  }

  async showSessions() {
    const panel = ChatPanel.show(this.context, this.output);
    panel.panel.reveal(vscode.ViewColumn.Beside);
    panel.post({ type: "openSessions" });
    try {
      await panel._listSessions();
    } catch (error) {
      panel._report("Could not list sessions", error);
    }
  }

  _disposeClient() {
    if (this.client) {
      this.client.dispose();
      this.client = null;
    }
  }

  // -- prompts ---------------------------------------------------------------

  async _onMessage(message) {
    if (!message || typeof message.type !== "string") {
      return;
    }
    try {
      switch (message.type) {
        case "sendPrompt":
          await this.sendPrompt(String(message.text || ""));
          break;
        case "cancel":
          this.cancel();
          break;
        case "newSession":
          await this.newSession();
          break;
        case "listSessions":
          await this._listSessions();
          break;
        case "resumeSession":
          await this._openSavedSession(message.id, message.cwd);
          break;
        case "forkSession":
          await this._forkSession(message.id, message.cwd);
          break;
        case "deleteSession":
          await this._deleteSession(message.id);
          break;
        case "setMode":
          await this._setMode(String(message.modeId || ""));
          break;
        case "setConfig":
          await this._setConfig(
            String(message.configId || "model"),
            String(message.value ?? "")
          );
          break;
        case "attachFile":
          await this._attachFiles();
          break;
        case "removeAttachment":
          this._removeAttachment(String(message.uri || ""));
          break;
        case "openToolDiff":
          await this._openToolDiff(message);
          break;
        case "openFile":
          await this._openFile(String(message.path || ""), message.line);
          break;
        case "openExternal":
          await this._openExternal(String(message.url || ""));
          break;
        default:
          break;
      }
    } catch (error) {
      this._report("Request failed", error);
    }
  }

  async sendPrompt(text) {
    const prompt = text.trim();
    const isCommand = prompt.startsWith("/");
    if ((!prompt && this.attachments.length === 0) || this.prompting) {
      return;
    }
    if (isCommand && this.attachments.length > 0) {
      this.post({
        type: "error",
        text: "Slash commands cannot carry attachments. Remove them first.",
      });
      return;
    }
    const client = await this._ensureClient();
    if (!client.sessionId) {
      await this._newSession(client);
    }
    this.prompting = true;
    if (!prompt) {
      this.post({
        type: "user",
        text: `[Attached: ${this.attachments.map((item) => item.name).join(", ")}]`,
      });
    } else {
      this.post({ type: "user", text: prompt });
    }
    this.post({ type: "turnStart" });
    try {
      let context = null;
      if (!isCommand) {
        try {
          context = this._editorContext();
        } catch (error) {
          this.output.appendLine(
            `[deepcode] editor context skipped: ${error.message}`
          );
        }
      }
      const blocks = [];
      const composed = composePrompt(prompt, context);
      if (composed) {
        blocks.push({ type: "text", text: composed });
      }
      for (const attachment of this.attachments) {
        blocks.push(attachment.block);
      }
      const response = await client.prompt(blocks);
      this.post({ type: "turnEnd", stopReason: response?.stopReason || "" });
    } catch (error) {
      this._report("Turn failed", error);
      this.post({ type: "turnEnd", stopReason: "error" });
    } finally {
      this.prompting = false;
      this.attachments = [];
      this.post({ type: "attachments", attachments: [] });
    }
  }

  cancel() {
    if (!this.client || !this.client.sessionId) {
      return;
    }
    this.client.cancel();
    this.post({ type: "status", text: "Cancelling the current turn…" });
  }

  /** The active editor as a bounded prompt prefix, or null. */
  _editorContext() {
    const configuration = vscode.workspace.getConfiguration("deepcode");
    if (!configuration.get("includeEditorContext", true)) {
      return null;
    }
    const editor = vscode.window.activeTextEditor;
    if (!editor) {
      return null;
    }
    const document = editor.document;
    const selection = editor.selection;
    const diagnostics = vscode.languages
      .getDiagnostics(document.uri)
      .slice(0, 20)
      .map((diagnostic) => ({
        severity: SEVERITY_NAMES[diagnostic.severity] || "diagnostic",
        line: diagnostic.range.start.line + 1,
        message: diagnostic.message,
      }));
    return formatEditorContext({
      filePath: vscode.workspace.asRelativePath(document.uri, false),
      languageId: document.languageId,
      cursorLine: selection.active.line + 1,
      selection: selection.isEmpty
        ? null
        : {
            text: document.getText(selection),
            startLine: selection.start.line + 1,
            endLine: selection.end.line + 1,
          },
      diagnostics,
    });
  }

  // -- sessions --------------------------------------------------------------

  async _listSessions() {
    const client = await this._ensureClient();
    const result = await client.listSessions(this._workspaceCwd());
    this.post({ type: "sessions", sessions: result?.sessions || [] });
  }

  async _openSavedSession(sessionId, cwd) {
    if (!sessionId) {
      return;
    }
    if (this.prompting) {
      this.post({
        type: "error",
        text: "Finish or cancel the current turn before opening another session.",
      });
      return;
    }
    const client = await this._ensureClient();
    const workspace = cwd || this._workspaceCwd();
    this.sessionId = sessionId;
    this.sessionTitle = "";
    this.attachments = [];
    this.post({ type: "session", id: sessionId, cwd: workspace, title: "" });
    this.post({ type: "status", text: "Loading session history…" });
    const result = await client.loadSession(sessionId, workspace);
    this._rememberResult(result);
    this._postMeta();
    this.output.appendLine(`[deepcode] loaded ${sessionId}`);
  }

  async _forkSession(sessionId, cwd) {
    if (!sessionId) {
      return;
    }
    const client = await this._ensureClient();
    const workspace = cwd || this._workspaceCwd();
    const forked = await client.forkSession(sessionId, workspace);
    this.sessionId = forked;
    this.sessionTitle = "";
    this.attachments = [];
    this._rememberResult(client.sessionResult);
    this.post({
      type: "session",
      id: forked,
      cwd: workspace,
      title: "",
      modes: this.modes,
      configOptions: this.configOptions,
    });
    this.post({ type: "status", text: "Forked session ready." });
  }

  async _deleteSession(sessionId) {
    if (!sessionId) {
      return;
    }
    const answer = await vscode.window.showWarningMessage(
      "Delete this DeepCode session permanently?",
      { modal: true },
      "Delete"
    );
    if (answer !== "Delete") {
      return;
    }
    const client = await this._ensureClient();
    await client.deleteSession(sessionId);
    this.output.appendLine(`[deepcode] deleted ${sessionId}`);
    if (sessionId === this.sessionId) {
      await this._newSession(client);
    }
    await this._listSessions();
  }

  async _setMode(modeId) {
    if (!modeId) {
      return;
    }
    const client = await this._ensureClient();
    await client.setSessionMode(modeId);
    this.post({ type: "mode", modeId });
    this.post({ type: "status", text: `Mode: ${modeId}` });
  }

  async _setConfig(configId, value) {
    const client = await this._ensureClient();
    const result = await client.setConfigOption(configId, value);
    if (Array.isArray(result?.configOptions)) {
      this.configOptions = result.configOptions;
    }
    this.post({ type: "config", configOptions: this.configOptions });
    this.post({ type: "status", text: `Updated ${configId}` });
  }

  // -- attachments -----------------------------------------------------------

  async _attachFiles() {
    const picked = await vscode.window.showOpenDialog({
      canSelectMany: true,
      openLabel: "Attach",
      filters: {
        "Text and images": [...TEXT_EXTENSIONS].map((ext) => ext.slice(1)).concat(
          Object.keys(IMAGE_TYPES).map((ext) => ext.slice(1))
        ),
        "All files": ["*"],
      },
    });
    if (!picked?.length) {
      return;
    }
    for (const uri of picked) {
      if (this.attachments.length >= MAX_ATTACHMENTS) {
        break;
      }
      if (this.attachments.some((item) => item.uri === uri.toString())) {
        continue;
      }
      try {
        const attachment = await this._readAttachment(uri);
        if (attachment) {
          this.attachments.push(attachment);
        }
      } catch (error) {
        this.output.appendLine(
          `[deepcode] attachment ${uri.fsPath} skipped: ${error.message}`
        );
      }
    }
    this.post({
      type: "attachments",
      attachments: this.attachments.map((item) => ({
        name: item.name,
        uri: item.uri,
      })),
    });
  }

  async _readAttachment(uri) {
    const bytes = await vscode.workspace.fs.readFile(uri);
    if (bytes.byteLength > MAX_ATTACHMENT_BYTES) {
      throw new Error("larger than 10 MB");
    }
    const extension = path.extname(uri.fsPath).toLowerCase();
    const name = path.basename(uri.fsPath);
    const uriString = uri.toString();
    const imageType = IMAGE_TYPES[extension];
    if (imageType) {
      return {
        name,
        uri: uriString,
        block: {
          type: "image",
          mimeType: imageType,
          data: Buffer.from(bytes).toString("base64"),
        },
      };
    }
    const text = Buffer.from(bytes).toString("utf8");
    if (!TEXT_EXTENSIONS.has(extension) && text.includes("\u0000")) {
      throw new Error("binary file");
    }
    return {
      name,
      uri: uriString,
      block: {
        type: "resource",
        resource: {
          uri: uriString,
          text,
          mimeType: "text/plain",
        },
      },
    };
  }

  _removeAttachment(uri) {
    this.attachments = this.attachments.filter((item) => item.uri !== uri);
    this.post({
      type: "attachments",
      attachments: this.attachments.map((item) => ({
        name: item.name,
        uri: item.uri,
      })),
    });
  }

  // -- diffs and files -------------------------------------------------------

  _proposedUri(kind, absolute) {
    return vscode.Uri.parse(
      `${PROPOSED_SCHEME}:${kind}:${encodeURIComponent(absolute)}`
    );
  }

  async _showDiff(absolute, before, after, title) {
    if (!proposedProvider) {
      return;
    }
    const oldUri = this._proposedUri("old", absolute);
    const newUri = this._proposedUri("new", absolute);
    proposedProvider.set(oldUri, before ?? "");
    proposedProvider.set(newUri, after ?? "");
    await vscode.commands.executeCommand(
      "vscode.diff",
      oldUri,
      newUri,
      `DeepCode: ${path.basename(absolute)} (${title})`,
      { preview: true }
    );
  }

  async _openToolDiff(message) {
    const absolute = resolveEditPath(message.path, this.client?.cwd);
    if (!absolute) {
      return;
    }
    await this._showDiff(
      absolute,
      String(message.oldText || ""),
      String(message.newText || ""),
      String(message.title || "proposed change")
    );
  }

  async _openFile(filePath, line) {
    const absolute = resolveEditPath(filePath, this.client?.cwd);
    if (!absolute) {
      return;
    }
    const document = await vscode.workspace.openTextDocument(
      vscode.Uri.file(absolute)
    );
    const editor = await vscode.window.showTextDocument(document, {
      preview: true,
      viewColumn: vscode.ViewColumn.One,
    });
    const target = Math.max(0, (Number(line) || 1) - 1);
    const position = new vscode.Position(target, 0);
    editor.selection = new vscode.Selection(position, position);
    editor.revealRange(
      new vscode.Range(position, position),
      vscode.TextEditorRevealType.InCenter
    );
  }

  async _openExternal(url) {
    if (!/^https?:\/\//i.test(url)) {
      return;
    }
    await vscode.env.openExternal(vscode.Uri.parse(url));
  }

  /**
   * Show what a write/edit call would change before approving it.
   * ACP may already carry the full old/new text; otherwise recompute it from
   * the arguments and the file on disk. Any failure still allows the prompt.
   */
  async _showProposedDiff(toolCall) {
    if (!proposedProvider) {
      return;
    }
    const configuration = vscode.workspace.getConfiguration("deepcode");
    if (!configuration.get("showProposedDiffs", true)) {
      return;
    }
    const content = Array.isArray(toolCall?.content) ? toolCall.content : [];
    const diff = content.find((item) => item?.type === "diff");
    if (diff?.path) {
      const absolute = resolveEditPath(
        diff.path,
        this.client?.cwd || this._workspaceCwd()
      );
      if (absolute) {
        await this._showDiff(
          absolute,
          diff.oldText ?? "",
          diff.newText ?? "",
          "proposed"
        );
        return;
      }
    }
    const raw = toolCall?.raw_input || toolCall?.rawInput || {};
    const toolName = String(toolCall?.title || toolCall?.name || "");
    const cwd = this.client?.cwd || this._workspaceCwd();
    const absolute = resolveEditPath(raw.file_path || raw.path, cwd);
    if (!absolute) {
      return;
    }
    let current = "";
    try {
      const bytes = await vscode.workspace.fs.readFile(
        vscode.Uri.file(absolute)
      );
      current = Buffer.from(bytes).toString("utf8");
    } catch {
      current = ""; // a file that does not exist yet has an empty left side
    }
    const proposal = proposedEdit(toolName, raw, current);
    if (!proposal) {
      return;
    }
    await this._showDiff(
      absolute,
      proposal.before,
      proposal.after,
      "proposed"
    );
  }

  // -- ACP updates -----------------------------------------------------------

  _onUpdate(params) {
    if (
      params?.sessionId &&
      this.sessionId &&
      params.sessionId !== this.sessionId
    ) {
      return;
    }
    const update = params?.update || {};
    switch (update.sessionUpdate) {
      case "agent_message_chunk": {
        const block = update.content || {};
        if (block.type === "text" && block.text) {
          this.post({ type: "chunk", text: block.text });
        }
        break;
      }
      case "agent_thought_chunk": {
        const block = update.content || {};
        if (block.type === "text" && block.text) {
          this.post({ type: "thought", text: block.text });
        }
        break;
      }
      case "user_message_chunk": {
        const block = update.content || {};
        if (block.type === "text" && block.text) {
          this.post({ type: "user", text: block.text });
        }
        break;
      }
      case "tool_call":
      case "tool_call_update":
        this.post({
          type: "tool",
          tool: update,
          update: update.sessionUpdate === "tool_call_update",
        });
        break;
      case "plan":
        this.post({ type: "plan", entries: update.entries || [] });
        break;
      case "notice":
        this.post({
          type: "notice",
          severity: update.severity || "info",
          title: update.title || "",
          description: update.description || "",
        });
        break;
      case "usage_update":
        this.post({ type: "usage", used: update.used, size: update.size });
        break;
      case "available_commands_update":
        this.post({
          type: "commands",
          commands: update.availableCommands || update.available_commands || [],
        });
        break;
      case "current_mode_update": {
        const modeId = update.currentModeId || update.current_mode_id;
        if (modeId) {
          this.post({ type: "mode", modeId });
        }
        break;
      }
      case "config_option_update": {
        const options = update.configOptions || update.config_options;
        if (Array.isArray(options)) {
          this.configOptions = options;
          this.post({ type: "config", configOptions: options });
        }
        break;
      }
      case "session_info_update": {
        if (update.title) {
          this.sessionTitle = update.title;
          this.post({ type: "title", title: update.title });
        }
        break;
      }
      default:
        break;
    }
  }

  // -- permissions -----------------------------------------------------------

  async _askPermission(request) {
    const toolCall = request.toolCall || {};
    const title = String(toolCall.title || toolCall.name || "tool");
    const options = request.options || [];
    try {
      await this._showProposedDiff(toolCall);
    } catch (error) {
      this.output.appendLine(
        `[deepcode] proposed diff unavailable: ${error.message}`
      );
    }
    const labels = options.map((option) => option.name || option.kind || "Allow");
    const picked = await vscode.window.showInformationMessage(
      `DeepCode wants to run: ${title}`,
      { modal: true },
      ...labels
    );
    const index = picked ? labels.indexOf(picked) : -1;
    const option = index >= 0 ? options[index] : null;
    this.output.appendLine(
      `[deepcode] permission ${title}: ${
        option?.optionId ? `option ${option.optionId}` : "cancelled"
      }`
    );
    return option?.optionId || null;
  }

  // -- webview ---------------------------------------------------------------

  post(message) {
    if (!this.disposed) {
      this.panel.webview.postMessage(message);
    }
  }

  _report(prefix, error) {
    const hint = error?.data?.hint ? ` ${error.data.hint}` : "";
    const message = `${prefix}: ${error?.message || error}${hint}`;
    this.output.appendLine(`[deepcode] ${message}`);
    this.post({ type: "error", text: message });
  }

  _html(webview) {
    const nonce = crypto.randomBytes(16).toString("base64");
    const script = (name) =>
      webview.asWebviewUri(
        vscode.Uri.joinPath(this.context.extensionUri, "webview", name)
      );
    const csp = [
      "default-src 'none'",
      `style-src ${webview.cspSource} 'nonce-${nonce}'`,
      `img-src ${webview.cspSource} data: https:`,
      `font-src ${webview.cspSource}`,
      `script-src 'nonce-${nonce}' ${webview.cspSource}`,
    ].join("; ");
    return `<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta http-equiv="Content-Security-Policy" content="${csp};">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<link rel="stylesheet" href="${script("main.css")}">
<title>DeepCode</title>
</head>
<body>
<header>
  <span class="brand">DeepCode</span>
  <span class="title" id="title"></span>
  <span class="spacer"></span>
  <select id="mode" title="Permission mode" disabled></select>
  <select id="model" title="Model" disabled></select>
  <span class="meta" id="usage"></span>
  <button id="sessions" title="Open a saved session">History</button>
  <button id="new-session" title="Start a new session">New</button>
</header>
<section id="plan">
  <div class="plan-title">Plan</div>
  <ol id="plan-list"></ol>
</section>
<main id="log"></main>
<footer id="composer">
  <div id="attachments"></div>
  <div id="slash"></div>
  <textarea id="input" placeholder="Ask DeepCode… (Enter to send, Shift+Enter for a new line)"></textarea>
  <div class="composer-row">
    <button id="send" class="primary">Send</button>
    <button id="cancel" disabled>Cancel</button>
    <button id="attach">Attach</button>
    <span class="hint">/ commands · Shift+Enter newline</span>
  </div>
</footer>
<div id="drawer">
  <div class="drawer-head">
    <span>Sessions in this workspace</span>
    <span class="spacer"></span>
    <button id="close-drawer">Close</button>
  </div>
  <div id="session-list"></div>
</div>
<script nonce="${nonce}" src="${script("markdown.js")}"></script>
<script nonce="${nonce}" src="${script("main.js")}"></script>
</body>
</html>`;
  }

  dispose() {
    if (this.disposed) {
      return;
    }
    this.disposed = true;
    this._disposeClient();
    if (activePanel === this) {
      activePanel = undefined;
    }
  }
}

function defaultWorkspaceFolder() {
  return vscode.workspace.workspaceFolders?.[0]?.uri.fsPath || "";
}

module.exports = { activate, deactivate };
