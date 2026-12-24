"use strict";

/**
 * DeepCode chat webview.
 *
 * Renders the ACP session the extension forwards: answers (Markdown), tool
 * cards with diffs and locations, plans, notices, usage, modes, the model
 * picker, slash commands and session history. It never talks to the agent
 * directly — every action is a message to `extension.js` — and it renders
 * model output with the escaping Markdown renderer in `markdown.js`.
 */

const api = acquireVsCodeApi();
const md = globalThis.DeepCodeMarkdown;

const log = document.getElementById("log");
const input = document.getElementById("input");
const sendButton = document.getElementById("send");
const cancelButton = document.getElementById("cancel");
const attachButton = document.getElementById("attach");
const newButton = document.getElementById("new-session");
const sessionsButton = document.getElementById("sessions");
const slash = document.getElementById("slash");
const attachmentsBox = document.getElementById("attachments");
const planBox = document.getElementById("plan");
const planList = document.getElementById("plan-list");
const drawer = document.getElementById("drawer");
const sessionList = document.getElementById("session-list");
const titleLabel = document.getElementById("title");
const modeSelect = document.getElementById("mode");
const modelSelect = document.getElementById("model");
const usageLabel = document.getElementById("usage");

const state = {
  sessionId: null,
  title: "",
  cwd: "",
  prompting: false,
  commands: [],
  attachments: [],
  assistant: null,
  thinking: null,
  tools: new Map(),
  slashIndex: 0,
  slashItems: [],
};

const renderTimers = new WeakMap();

// -- rendering helpers -------------------------------------------------------

function atBottom() {
  return log.scrollHeight - log.scrollTop - log.clientHeight < 90;
}

function scrollToEnd() {
  log.scrollTop = log.scrollHeight;
}

function scrollIfPinned(pinned) {
  if (pinned) {
    scrollToEnd();
  }
}

function create(className, tag = "div") {
  const node = document.createElement(tag);
  if (className) {
    node.className = className;
  }
  return node;
}

function appendEntry(node) {
  const pinned = atBottom();
  log.appendChild(node);
  scrollIfPinned(pinned);
  return node;
}

function scheduleMarkdown(block, getText) {
  if (renderTimers.has(block)) {
    return;
  }
  renderTimers.set(
    block,
    setTimeout(() => {
      renderTimers.delete(block);
      const pinned = atBottom();
      block.innerHTML = md.renderMarkdown(getText());
      scrollIfPinned(pinned);
    }, 70)
  );
}

function flushMarkdown(block, text) {
  if (renderTimers.has(block)) {
    clearTimeout(renderTimers.get(block));
    renderTimers.delete(block);
  }
  const pinned = atBottom();
  block.innerHTML = md.renderMarkdown(text);
  scrollIfPinned(pinned);
}

function addUser(text) {
  state.assistant = null;
  state.thinking = null;
  const entry = create("entry user");
  const bubble = create("bubble");
  bubble.textContent = String(text ?? "");
  entry.appendChild(bubble);
  appendEntry(entry);
}

function addStatus(text) {
  const entry = create("entry status");
  entry.textContent = text;
  appendEntry(entry);
}

function addError(text) {
  const entry = create("entry error");
  entry.textContent = text;
  appendEntry(entry);
}

function addNotice(severity, title, description) {
  const entry = create("entry notice");
  entry.dataset.severity = severity || "info";
  if (title) {
    const heading = create("notice-title");
    heading.textContent = title;
    entry.appendChild(heading);
  }
  const body = create("notice-body");
  body.textContent = description || "";
  entry.appendChild(body);
  appendEntry(entry);
}

function addChunk(text) {
  if (!state.assistant) {
    const entry = create("entry agent");
    const block = create("markdown");
    entry.appendChild(block);
    appendEntry(entry);
    state.assistant = { block, text: "" };
  }
  state.assistant.text += text;
  scheduleMarkdown(state.assistant.block, () => state.assistant.text);
}

function addThought(text) {
  if (!state.thinking) {
    const entry = create("entry thinking");
    const details = document.createElement("details");
    const summary = document.createElement("summary");
    summary.textContent = "Thinking";
    const body = create("thinking-body");
    details.append(summary, body);
    entry.appendChild(details);
    appendEntry(entry);
    state.thinking = { details, body, text: "" };
  }
  state.thinking.text += text;
  state.thinking.body.textContent = state.thinking.text;
  if (atBottom()) {
    scrollToEnd();
  }
}

function toolLabel(kind, name) {
  const value = String(name || kind || "tool");
  return value.length > 34 ? `${value.slice(0, 31)}…` : value;
}

function toolContentBlocks(tool) {
  const list = Array.isArray(tool.content) ? tool.content : [];
  const body = create("tool-body");
  for (const item of list) {
    if (item.type === "diff") {
      const row = create("tool-diff");
      const label = create("", "span");
      label.textContent = `Diff: ${item.path || "file"}`;
      const open = document.createElement("button");
      open.textContent = "View diff";
      open.addEventListener("click", () => {
        api.postMessage({
          type: "openToolDiff",
          path: item.path,
          oldText: item.oldText || "",
          newText: item.newText || "",
          title: tool.title || "proposed change",
        });
      });
      row.append(label, open);
      body.appendChild(row);
    } else if (item.type === "content" && item.content?.type === "text") {
      const pre = document.createElement("pre");
      pre.textContent = item.content.text || "";
      body.appendChild(pre);
    }
  }
  const locations = Array.isArray(tool.locations) ? tool.locations : [];
  for (const location of locations) {
    if (!location.path) {
      continue;
    }
    const open = document.createElement("button");
    open.textContent = location.line
      ? `Open ${location.path}:${location.line}`
      : `Open ${location.path}`;
    open.addEventListener("click", () => {
      api.postMessage({
        type: "openFile",
        path: location.path,
        line: location.line || 1,
      });
    });
    body.appendChild(open);
  }
  return body;
}

function upsertTool(tool, isUpdate) {
  const id = String(tool.toolCallId || tool.tool_call_id || "");
  if (!id) {
    return;
  }
  let entry = state.tools.get(id);
  if (!entry) {
    entry = create("entry tool");
    const details = document.createElement("details");
    const summary = document.createElement("summary");
    const chevron = create("chevron", "span");
    chevron.textContent = "▶";
    const name = create("tool-name", "span");
    const title = create("tool-title", "span");
    const badge = create("badge", "span");
    badge.textContent = "pending";
    badge.dataset.status = "pending";
    summary.append(chevron, name, title, badge);
    const bodyHost = create("tool-body-host");
    details.append(summary, bodyHost);
    entry.append(details);
    appendEntry(entry);
    entry._parts = { name, title, badge, bodyHost, details };
    state.tools.set(id, entry);
  }
  const parts = entry._parts;
  if (tool.name || tool.kind) {
    parts.name.textContent = toolLabel(
      tool.kind,
      tool.name || tool.kind || "tool"
    );
  }
  if (tool.title !== undefined) {
    parts.title.textContent = tool.title || "";
  }
  if (tool.status) {
    parts.badge.textContent = tool.status;
    parts.badge.dataset.status = tool.status;
  }
  const showing = parts.bodyHost.childElementCount > 0;
  const body = toolContentBlocks(tool);
  if (body.childElementCount > 0 || (isUpdate && showing)) {
    parts.bodyHost.replaceChildren(body);
  }
  if (tool.status === "in_progress") {
    parts.details.open = true;
  }
}

function renderPlan(entries) {
  if (!Array.isArray(entries) || entries.length === 0) {
    planBox.classList.remove("visible");
    planList.replaceChildren();
    return;
  }
  const items = entries.map((entry) => {
    const item = document.createElement("li");
    item.dataset.status = entry.status || "pending";
    item.textContent = entry.content || "";
    return item;
  });
  planList.replaceChildren(...items);
  planBox.classList.add("visible");
}

function setUsage(used, size) {
  const value = Number(used) || 0;
  if (!size) {
    usageLabel.textContent = value ? `${value} tokens` : "";
    return;
  }
  const percent = Math.min(100, Math.round((value / size) * 100));
  usageLabel.textContent = `${percent}% · ${value}/${size}`;
}

function updateTitle(title) {
  state.title = String(title || "");
  titleLabel.textContent = state.title;
  titleLabel.title = state.title;
}

function fillModes(modes) {
  if (!modes) {
    return;
  }
  const available = Array.isArray(modes.availableModes)
    ? modes.availableModes
    : Array.isArray(modes.available_modes)
      ? modes.available_modes
      : [];
  modeSelect.replaceChildren(
    ...available.map((mode) => {
      const option = document.createElement("option");
      option.value = mode.id;
      option.textContent = mode.name || mode.id;
      option.title = mode.description || "";
      return option;
    })
  );
  const current = modes.currentModeId || modes.current_mode_id;
  if (current) {
    modeSelect.value = current;
  }
  modeSelect.disabled = available.length === 0;
}

function optionValue(option) {
  return option.currentValue ?? option.current_value ?? "";
}

function fillConfig(configOptions) {
  if (!Array.isArray(configOptions)) {
    return;
  }
  const option = configOptions.find(
    (item) => (item.id || item.configId || item.config_id) === "model"
  );
  modelSelect.replaceChildren();
  if (!option) {
    modelSelect.disabled = true;
    return;
  }
  const choices = Array.isArray(option.options) ? option.options : [];
  const groups = choices.filter((item) => Array.isArray(item.options));
  const flat = choices.filter((item) => !Array.isArray(item.options));
  const addOption = (parent, item) => {
    const node = document.createElement("option");
    node.value = item.value;
    node.textContent = item.name || item.value;
    if (item.description) {
      node.title = item.description;
    }
    parent.appendChild(node);
  };
  if (groups.length) {
    for (const group of groups) {
      const groupNode = document.createElement("optgroup");
      groupNode.label = group.name || group.group || "Models";
      for (const item of group.options) {
        addOption(groupNode, item);
      }
      modelSelect.appendChild(groupNode);
    }
  } else {
    for (const item of flat) {
      addOption(modelSelect, item);
    }
  }
  const current = optionValue(option);
  if (current) {
    modelSelect.value = current;
  }
  modelSelect.disabled = modelSelect.options.length === 0;
}

function renderAttachments() {
  attachmentsBox.replaceChildren(
    ...state.attachments.map((attachment) => {
      const chip = create("chip");
      const name = create("", "span");
      name.textContent = attachment.name || attachment.uri;
      const remove = document.createElement("button");
      remove.textContent = "✕";
      remove.title = "Remove attachment";
      remove.addEventListener("click", () => {
        api.postMessage({ type: "removeAttachment", uri: attachment.uri });
      });
      chip.append(name, remove);
      return chip;
    })
  );
}

// -- slash commands ----------------------------------------------------------

function slashQuery() {
  const value = input.value;
  if (!value.startsWith("/") || value.includes("\n")) {
    return null;
  }
  return value.slice(1).trim().toLowerCase();
}

function refreshSlash() {
  const query = slashQuery();
  if (query === null || state.commands.length === 0) {
    hideSlash();
    return;
  }
  const matches = state.commands.filter(
    (command) =>
      command.name.toLowerCase().includes(query) ||
      String(command.description || "")
        .toLowerCase()
        .includes(query)
  );
  if (!matches.length) {
    hideSlash();
    return;
  }
  state.slashItems = matches.slice(0, 12);
  state.slashIndex = Math.min(state.slashIndex, state.slashItems.length - 1);
  if (state.slashIndex < 0) {
    state.slashIndex = 0;
  }
  slash.replaceChildren(
    ...state.slashItems.map((command, index) => {
      const item = create("slash-item");
      if (index === state.slashIndex) {
        item.classList.add("active");
      }
      const name = create("name", "span");
      name.textContent = `/${command.name}`;
      const desc = create("desc", "span");
      desc.textContent = command.description || "";
      item.append(name, desc);
      item.addEventListener("mousedown", (event) => {
        event.preventDefault();
        applySlash(index);
      });
      return item;
    })
  );
  slash.classList.add("visible");
}

function hideSlash() {
  slash.classList.remove("visible");
  state.slashItems = [];
  state.slashIndex = 0;
}

function applySlash(index) {
  const command = state.slashItems[index];
  if (!command) {
    return;
  }
  input.value = `/${command.name} `;
  hideSlash();
  input.focus();
}

// -- sessions drawer ---------------------------------------------------------

function openDrawer() {
  drawer.classList.add("visible");
  api.postMessage({ type: "listSessions" });
}

function closeDrawer() {
  drawer.classList.remove("visible");
}

function formatWhen(value) {
  if (!value) {
    return "";
  }
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? String(value) : date.toLocaleString();
}

function renderSessions(sessions) {
  if (!Array.isArray(sessions) || sessions.length === 0) {
    const empty = create("empty");
    empty.textContent = "No saved sessions for this workspace.";
    sessionList.replaceChildren(empty);
    return;
  }
  sessionList.replaceChildren(
    ...sessions.map((session) => {
      const id = session.sessionId || session.session_id;
      const item = create("session-item");
      if (id === state.sessionId) {
        item.classList.add("current");
      }
      const info = create("info");
      const title = create("s-title");
      title.textContent = session.title || id;
      const meta = create("s-meta");
      meta.textContent = [session.cwd, formatWhen(session.updatedAt)].filter(Boolean).join(" · ");
      info.append(title, meta);
      const actions = create("actions");

      const resume = document.createElement("button");
      resume.textContent = "Open";
      resume.addEventListener("click", () => {
        closeDrawer();
        api.postMessage({ type: "resumeSession", id, cwd: session.cwd });
      });

      const fork = document.createElement("button");
      fork.textContent = "Fork";
      fork.addEventListener("click", () => {
        closeDrawer();
        api.postMessage({ type: "forkSession", id, cwd: session.cwd });
      });

      const remove = document.createElement("button");
      remove.textContent = "Delete";
      remove.addEventListener("click", () => {
        api.postMessage({ type: "deleteSession", id });
      });

      actions.append(resume, fork, remove);
      item.append(info, actions);
      return item;
    })
  );
}

// -- message plumbing --------------------------------------------------------

function setPrompting(value) {
  state.prompting = Boolean(value);
  sendButton.disabled = state.prompting;
  cancelButton.disabled = !state.prompting;
  input.placeholder = state.prompting
    ? "DeepCode is working…"
    : "Ask DeepCode… (Enter to send, Shift+Enter for a new line)";
}

function resetConversation() {
  log.replaceChildren();
  state.assistant = null;
  state.thinking = null;
  state.tools.clear();
  renderPlan([]);
  setUsage(0, 0);
}

function handleMessage(message) {
  switch (message.type) {
    case "session":
      state.sessionId = message.id || null;
      state.cwd = message.cwd || state.cwd;
      updateTitle(message.title || "");
      resetConversation();
      if (message.modes) {
        fillModes(message.modes);
      }
      if (message.configOptions) {
        fillConfig(message.configOptions);
      }
      break;
    case "meta":
      if (message.id) {
        state.sessionId = message.id;
      }
      if (message.title) {
        updateTitle(message.title);
      }
      if (message.modes) {
        fillModes(message.modes);
      }
      if (message.configOptions) {
        fillConfig(message.configOptions);
      }
      break;
    case "openSessions":
      openDrawer();
      break;
    case "title":
      updateTitle(message.title);
      break;
    case "user":
      addUser(message.text);
      break;
    case "chunk":
      if (message.text) {
        addChunk(message.text);
      }
      break;
    case "thought":
      if (message.text) {
        addThought(message.text);
      }
      break;
    case "tool":
      upsertTool(message.tool || {}, message.update === true);
      break;
    case "plan":
      renderPlan(message.entries || []);
      break;
    case "notice":
      addNotice(message.severity, message.title, message.description);
      break;
    case "usage":
      setUsage(message.used, message.size);
      break;
    case "commands":
      state.commands = Array.isArray(message.commands)
        ? message.commands
        : [];
      refreshSlash();
      break;
    case "status":
      addStatus(message.text);
      break;
    case "error":
      addError(message.text);
      break;
    case "turnStart":
      state.assistant = null;
      state.thinking = null;
      setPrompting(true);
      break;
    case "turnEnd": {
      if (state.assistant) {
        flushMarkdown(state.assistant.block, state.assistant.text);
      }
      setPrompting(false);
      if (message.stopReason && message.stopReason !== "end_turn") {
        addStatus(`Stopped: ${message.stopReason}`);
      }
      state.assistant = null;
      state.thinking = null;
      break;
    }
    case "mode":
      if (message.modeId) {
        modeSelect.value = message.modeId;
      }
      break;
    case "config":
      fillConfig(message.configOptions || []);
      break;
    case "attachments":
      state.attachments = Array.isArray(message.attachments)
        ? message.attachments
        : [];
      renderAttachments();
      break;
    case "sessions":
      renderSessions(message.sessions);
      break;
    default:
      break;
  }
}

window.addEventListener("message", (event) => {
  handleMessage(event.data || {});
});

// External links ask the extension to open them in the user's browser.
log.addEventListener("click", (event) => {
  const anchor = event.target.closest?.("a[href]");
  if (!anchor) {
    return;
  }
  event.preventDefault();
  api.postMessage({ type: "openExternal", url: anchor.href });
});

// -- composer ----------------------------------------------------------------

function send() {
  const text = input.value.trim();
  if ((!text && state.attachments.length === 0) || state.prompting) {
    return;
  }
  input.value = "";
  hideSlash();
  api.postMessage({ type: "sendPrompt", text });
}

sendButton.addEventListener("click", send);

cancelButton.addEventListener("click", () => {
  api.postMessage({ type: "cancel" });
});

attachButton.addEventListener("click", () => {
  api.postMessage({ type: "attachFile" });
});

newButton.addEventListener("click", () => {
  api.postMessage({ type: "newSession" });
});

sessionsButton.addEventListener("click", openDrawer);

document.getElementById("close-drawer").addEventListener("click", closeDrawer);

input.addEventListener("input", () => {
  state.slashIndex = 0;
  refreshSlash();
  input.style.height = "auto";
  input.style.height = `${Math.min(input.scrollHeight, 220)}px`;
});

input.addEventListener("keydown", (event) => {
  if (slash.classList.contains("visible")) {
    if (event.key === "ArrowDown") {
      event.preventDefault();
      state.slashIndex = (state.slashIndex + 1) % state.slashItems.length;
      refreshSlash();
      return;
    }
    if (event.key === "ArrowUp") {
      event.preventDefault();
      state.slashIndex =
        (state.slashIndex - 1 + state.slashItems.length) %
        state.slashItems.length;
      refreshSlash();
      return;
    }
    if (event.key === "Tab" || event.key === "Enter") {
      event.preventDefault();
      applySlash(state.slashIndex);
      return;
    }
    if (event.key === "Escape") {
      event.preventDefault();
      hideSlash();
      return;
    }
  }
  if (event.key === "Enter" && !event.shiftKey) {
    event.preventDefault();
    send();
  }
});

modeSelect.addEventListener("change", () => {
  api.postMessage({ type: "setMode", modeId: modeSelect.value });
});

modelSelect.addEventListener("change", () => {
  api.postMessage({
    type: "setConfig",
    configId: "model",
    value: modelSelect.value,
  });
});

setPrompting(false);
input.focus();
