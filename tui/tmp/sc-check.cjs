var __create = Object.create;
var __defProp = Object.defineProperty;
var __getOwnPropDesc = Object.getOwnPropertyDescriptor;
var __getOwnPropNames = Object.getOwnPropertyNames;
var __getProtoOf = Object.getPrototypeOf;
var __hasOwnProp = Object.prototype.hasOwnProperty;
var __export = (target, all) => {
  for (var name in all)
    __defProp(target, name, { get: all[name], enumerable: true });
};
var __copyProps = (to, from, except, desc) => {
  if (from && typeof from === "object" || typeof from === "function") {
    for (let key of __getOwnPropNames(from))
      if (!__hasOwnProp.call(to, key) && key !== except)
        __defProp(to, key, { get: () => from[key], enumerable: !(desc = __getOwnPropDesc(from, key)) || desc.enumerable });
  }
  return to;
};
var __toESM = (mod, isNodeMode, target) => (target = mod != null ? __create(__getProtoOf(mod)) : {}, __copyProps(
  // If the importer is in node compatibility mode or this is not an ESM
  // file that has been converted to a CommonJS file using a Babel-
  // compatible transform (i.e. "__esModule" has not been set), then set
  // "default" to the CommonJS "module.exports" for node compatibility.
  isNodeMode || !mod || !mod.__esModule ? __defProp(target, "default", { value: mod, enumerable: true }) : target,
  mod
));
var __toCommonJS = (mod) => __copyProps(__defProp({}, "__esModule", { value: true }), mod);

// packages/core/src/common/slash-commands.ts
var slash_commands_exports = {};
__export(slash_commands_exports, {
  BUILTIN_SLASH_COMMANDS: () => BUILTIN_SLASH_COMMANDS,
  buildSlashCommands: () => buildSlashCommands,
  expandCustomSlashCommand: () => expandCustomSlashCommand,
  filterSlashCommands: () => filterSlashCommands,
  findExactSlashCommand: () => findExactSlashCommand,
  formatSlashCommandDescription: () => formatSlashCommandDescription,
  formatSlashCommandLabel: () => formatSlashCommandLabel,
  getSlashToken: () => getSlashToken,
  loadCustomSlashCommands: () => loadCustomSlashCommands,
  resolveSlashSubmission: () => resolveSlashSubmission
});
module.exports = __toCommonJS(slash_commands_exports);
var fs = __toESM(require("fs"), 1);
var os = __toESM(require("os"), 1);
var path = __toESM(require("path"), 1);
var REVIEW_PROMPT = `Review the GitHub pull request for this repository.

PR selection: $ARGUMENTS
- If the selection above is empty, use the PR for the current branch
  (\`gh pr view --json number,title,url\`).
- Otherwise treat it as a PR number or URL.

Steps:
1. Run \`gh pr view <pr> --json number,title,body,baseRefName,headRefName,files\`
   and \`gh pr diff <pr>\`. If \`gh\` is missing or unauthenticated, say so
   plainly and stop.
2. Read the changed files as needed.
3. Review for correctness bugs, unhandled edge cases, security problems,
   missing tests, and regressions. Anchor findings at file:line; skip pure
   style opinions.
4. Report a short summary, then findings grouped by severity
   (blocking / important / nit). Do not modify code unless I ask.

`;
var SECURITY_REVIEW_PROMPT = `Perform a security review of the GitHub pull
request for this repository.

PR selection: $ARGUMENTS
- If the selection above is empty, use the PR for the current branch
  (\`gh pr view --json number,title,url\`).
- Otherwise treat it as a PR number or URL.

Steps:
1. Run \`gh pr view <pr> --json number,title,body,files\` and
   \`gh pr diff <pr>\`. If \`gh\` is missing or unauthenticated, say so plainly
   and stop.
2. Inspect the diff for: injection (shell/SQL/template), path traversal,
   secret or credential exposure, missing authorization checks, unsafe
   deserialization, command execution, SSRF, and dependency/supply-chain
   risk. Read surrounding code where the diff alone is ambiguous.
3. Report findings with severity, file:line, the concrete attack path, and
   a suggested fix. If you find nothing, say what you checked and any
   residual risk. Do not modify code unless I ask.

`;
var PR_COMMENTS_PROMPT = `Address the review comments on a GitHub pull request
in this repository.

PR selection: $ARGUMENTS
- If the selection above is empty, use the PR for the current branch
  (\`gh pr view --json number,title,url\`).
- Otherwise treat it as a PR number or URL.

Steps:
1. Read the discussion:
   \`gh pr view <pr> --comments\` and
   \`gh api repos/{owner}/{repo}/pulls/<pr>/comments --paginate\`
   (plus review threads if available). If \`gh\` is missing or
   unauthenticated, say so plainly and stop.
2. Triage every open comment: valid \u2192 fix it; already fixed \u2192 verify and
   note the evidence; question or disagreement \u2192 draft a reply, do not
   silently ignore it.
3. Apply the fixes, then run the tests relevant to the changed files.
4. Summarize per comment: what changed, or why no change was made. Do not
   post replies or resolve threads unless I explicitly ask.

`;
var BUILTIN_SLASH_COMMANDS = [
  {
    kind: "help",
    name: "help",
    label: "/help",
    description: "Show available commands"
  },
  {
    kind: "status",
    name: "status",
    label: "/status",
    description: "Show session, model, permission, and MCP status"
  },
  {
    kind: "doctor",
    name: "doctor",
    label: "/doctor",
    description: "Run local installation and workspace health checks"
  },
  {
    kind: "skills",
    name: "skills",
    label: "/skills",
    description: "List available skills"
  },
  {
    kind: "reload",
    name: "reload",
    label: "/reload",
    description: "Reload skills from disk (SKILL.md edits apply without a new session)"
  },
  {
    kind: "model",
    name: "model",
    label: "/model",
    description: "Select model, thinking mode and effort control"
  },
  {
    kind: "output-style",
    name: "output-style",
    label: "/output-style",
    args: ["style name"],
    description: "Show or change the response style for this conversation"
  },
  {
    kind: "vim",
    name: "vim",
    label: "/vim",
    description: "Toggle vim-style editing for the prompt"
  },
  {
    kind: "experimental",
    name: "experimental",
    label: "/experimental",
    description: "Configure experimental features"
  },
  {
    kind: "permissions",
    name: "permissions",
    label: "/permissions",
    description: "Configure tool permissions"
  },
  {
    kind: "plan",
    name: "plan",
    label: "/plan",
    description: "Switch the input to Plan Mode"
  },
  {
    kind: "new",
    name: "new",
    label: "/new",
    description: "Start a fresh conversation"
  },
  {
    kind: "new",
    name: "clear",
    label: "/clear",
    description: "Clear the conversation and start fresh (alias for /new)"
  },
  {
    kind: "init",
    name: "init",
    label: "/init",
    description: "Create or update the project's instruction file (AGENTS.md / CLAUDE.md)"
  },
  {
    kind: "resume",
    name: "resume",
    label: "/resume",
    description: "Pick a previous conversation to continue"
  },
  {
    kind: "fork",
    name: "fork",
    label: "/fork",
    description: "Fork the current conversation"
  },
  {
    kind: "continue",
    name: "continue",
    label: "/continue",
    description: "Continue the active conversation or pick one to resume"
  },
  {
    kind: "compact",
    name: "compact",
    label: "/compact",
    description: "Compact the conversation; /compact <focus> says what to keep"
  },
  {
    kind: "context",
    name: "context",
    label: "/context",
    description: "Show context window usage for the active conversation"
  },
  {
    kind: "cost",
    name: "cost",
    label: "/cost",
    description: "Show token usage for the active conversation"
  },
  {
    kind: "export",
    name: "export",
    label: "/export",
    description: "Export the conversation to a Markdown file"
  },
  {
    kind: "retry",
    name: "retry",
    label: "/retry",
    description: "Retry the last turn with the current model"
  },
  {
    kind: "copy",
    name: "copy",
    label: "/copy",
    description: "Copy the last assistant message"
  },
  {
    kind: "undo",
    name: "undo",
    label: "/undo",
    description: "Restore code and/or conversation to a previous point"
  },
  {
    kind: "undo",
    name: "rewind",
    label: "/rewind",
    description: "Rewind the conversation to an earlier point (alias for /undo)"
  },
  {
    kind: "edit",
    name: "edit",
    label: "/edit",
    description: "Edit an earlier assistant message"
  },
  {
    kind: "prompt",
    name: "review",
    label: "/review",
    args: ["[pr number | url]"],
    description: "Review a GitHub pull request and report findings",
    prompt: REVIEW_PROMPT
  },
  {
    kind: "prompt",
    name: "security-review",
    label: "/security-review",
    args: ["[pr number | url]"],
    description: "Security-review a GitHub pull request",
    prompt: SECURITY_REVIEW_PROMPT
  },
  {
    kind: "prompt",
    name: "pr-comments",
    label: "/pr-comments",
    args: ["[pr number | url]"],
    description: "Triage and address review comments on a pull request",
    prompt: PR_COMMENTS_PROMPT
  },
  {
    kind: "add-dir",
    name: "add-dir",
    label: "/add-dir",
    args: ["<path>"],
    description: "Add a writable directory for this session"
  },
  {
    kind: "mcp",
    name: "mcp",
    label: "/mcp",
    description: "Show MCP server status and available tools"
  },
  {
    kind: "plugin",
    name: "plugin",
    label: "/plugin",
    args: [
      "install <name>[@<marketplace>]",
      "marketplace add|remove|list",
      "enable|disable|remove <name>"
    ],
    description: "Manage plugins and plugin marketplaces"
  },
  {
    kind: "raw",
    name: "raw",
    label: "/raw",
    args: ["lite", "normal", "raw-scrollback"],
    description: "Toggle display mode for viewing or collapsing reasoning content"
  },
  {
    kind: "exit",
    name: "exit",
    label: "/exit",
    description: "Quit Deep Code CLI"
  }
];
function buildSlashCommands(skills, customCommands = []) {
  const skillItems = skills.map((skill) => ({
    kind: "skill",
    name: skill.name,
    label: `/${skill.name}`,
    description: skill.description || "(no description)",
    skill
  }));
  const customItems = customCommands.map((custom) => ({
    kind: "custom",
    name: custom.name,
    label: `/${custom.name}`,
    description: custom.description || "(custom command)",
    custom
  }));
  return [...skillItems, ...BUILTIN_SLASH_COMMANDS, ...customItems];
}
function parseCommandFrontmatter(text) {
  const match = /^---\r?\n([\s\S]*?)\r?\n---\r?\n?/.exec(text);
  if (!match) {
    return { description: "", body: text.trim() };
  }
  const fields = {};
  for (const line of match[1].split(/\r?\n/)) {
    const pair = /^([A-Za-z0-9_-]+)\s*:\s*(.*)$/.exec(line.trim());
    if (!pair) continue;
    fields[pair[1].toLowerCase()] = pair[2].replace(/^["']|["']$/g, "").trim();
  }
  return {
    description: fields.description ?? "",
    argumentHint: fields["argument-hint"] ?? fields["argument_hint"],
    body: text.slice(match[0].length).trim()
  };
}
function walkCommandFiles(dir) {
  const files = [];
  try {
    if (fs.statSync(dir).isFile()) {
      return dir.toLowerCase().endsWith(".md") ? [dir] : [];
    }
  } catch {
    return files;
  }
  let entries;
  try {
    entries = fs.readdirSync(dir, { withFileTypes: true });
  } catch {
    return files;
  }
  for (const entry of entries.sort((a, b) => a.name.localeCompare(b.name))) {
    const absolute = path.join(dir, entry.name);
    if (entry.isDirectory()) {
      files.push(...walkCommandFiles(absolute));
    } else if (entry.isFile() && entry.name.toLowerCase().endsWith(".md")) {
      files.push(absolute);
    }
  }
  return files;
}
function commandsFromDir(root, trusted, seen, into) {
  if (!trusted) return;
  for (const file of walkCommandFiles(root)) {
    const relative2 = path.relative(root, file);
    const name = relative2.replace(/\.md$/i, "").split(path.sep).filter(Boolean).join(":");
    if (!name || seen.has(name)) continue;
    try {
      const text = fs.readFileSync(file, "utf8");
      const parsed = parseCommandFrontmatter(text);
      if (!parsed.body) continue;
      seen.add(name);
      into.push({
        name,
        description: parsed.description,
        argumentHint: parsed.argumentHint,
        prompt: parsed.body,
        sourcePath: file
      });
    } catch {
    }
  }
}
var PLUGIN_COMMAND_NAME = /^[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?$/;
var MAX_PLUGIN_COMMANDS = 500;
function pluginCommandRoots(deepcodeHome) {
  const registryPath = path.join(deepcodeHome, "plugins", "registry.json");
  let registry;
  try {
    registry = JSON.parse(fs.readFileSync(registryPath, "utf8"));
  } catch {
    return [];
  }
  const entries = registry && typeof registry === "object" ? registry.registrations : void 0;
  if (!Array.isArray(entries)) return [];
  const roots = [];
  for (const entry of entries) {
    if (!entry || typeof entry !== "object") continue;
    const raw = entry;
    const name = typeof raw["name"] === "string" ? raw["name"] : "";
    if (!PLUGIN_COMMAND_NAME.test(name)) continue;
    if (raw["enabled"] !== true) continue;
    const source = raw["source"];
    const pluginRoot = source && typeof source === "object" && typeof source["path"] === "string" ? source["path"] : "";
    if (!pluginRoot) continue;
    let manifest;
    try {
      manifest = JSON.parse(
        fs.readFileSync(path.join(pluginRoot, ".claude-plugin", "plugin.json"), "utf8")
      );
    } catch {
      continue;
    }
    const declared = manifest["commands"];
    const values = typeof declared === "string" ? [declared] : Array.isArray(declared) && declared.every((item) => typeof item === "string") ? declared : declared === void 0 ? ["commands"] : [];
    for (const value of values) {
      const absolute = path.resolve(pluginRoot, value);
      const relativeToRoot = path.relative(path.resolve(pluginRoot), absolute);
      if (relativeToRoot.startsWith("..") || path.isAbsolute(relativeToRoot)) continue;
      roots.push({ root: absolute, namespace: name });
    }
  }
  return roots;
}
function pluginCommandsFromDir(root, namespace, seen, into) {
  const prefix = `${namespace}:`;
  for (const file of walkCommandFiles(root)) {
    if (into.length >= MAX_PLUGIN_COMMANDS) return;
    const relative2 = path.relative(root, file);
    const name = prefix + relative2.replace(/\.md$/i, "").split(path.sep).filter(Boolean).join(":");
    if (!name || seen.has(name)) continue;
    try {
      const parsed = parseCommandFrontmatter(fs.readFileSync(file, "utf8"));
      if (!parsed.body) continue;
      seen.add(name);
      into.push({
        name,
        description: parsed.description,
        argumentHint: parsed.argumentHint,
        prompt: parsed.body,
        sourcePath: file
      });
    } catch {
    }
  }
}
function loadCustomSlashCommands(projectRoot, options = {}) {
  const commands = [];
  const seen = /* @__PURE__ */ new Set();
  const home = options.home ?? os.homedir();
  const configDir = process.env.CLAUDE_CONFIG_DIR?.trim() ? path.resolve(process.env.CLAUDE_CONFIG_DIR.trim()) : path.join(home, ".claude");
  commandsFromDir(path.join(configDir, "commands"), true, seen, commands);
  const deepcodeHome = options.deepcodeHome ?? (process.env.DEEPCODE_HOME?.trim() ? path.resolve(process.env.DEEPCODE_HOME.trim()) : path.join(home, ".deepcode"));
  for (const plugin of pluginCommandRoots(deepcodeHome)) {
    pluginCommandsFromDir(plugin.root, plugin.namespace, seen, commands);
  }
  const trusted = options.trusted === true;
  commandsFromDir(path.join(projectRoot, ".claude", "commands"), trusted, seen, commands);
  commandsFromDir(path.join(projectRoot, ".deepcode", "commands"), trusted, seen, commands);
  return commands;
}
function splitCommandArguments(text) {
  const args = [];
  let current = "";
  let quote = null;
  for (const char of text) {
    if (quote) {
      if (char === quote) quote = null;
      else current += char;
      continue;
    }
    if (char === '"' || char === "'") {
      quote = char;
    } else if (/\s/.test(char)) {
      if (current) {
        args.push(current);
        current = "";
      }
    } else {
      current += char;
    }
  }
  if (current) args.push(current);
  return args;
}
function expandCustomSlashCommand(command, argumentText) {
  const args = splitCommandArguments(argumentText);
  let body = command.prompt;
  const hadPlaceholder = /\$(ARGUMENTS|[1-9])\b/.test(body);
  body = body.replace(/\$ARGUMENTS\b/g, argumentText.trim());
  body = body.replace(/\$([1-9])\b/g, (_match, index) => args[Number(index) - 1] ?? "");
  if (!hadPlaceholder && argumentText.trim()) {
    body = `${body}

${argumentText.trim()}`;
  }
  return body;
}
function filterSlashCommands(items, token) {
  if (!token.startsWith("/")) {
    return [];
  }
  const query = token.slice(1).toLowerCase();
  if (!query) {
    return items;
  }
  const exactMatches = [];
  const prefixMatches = [];
  const otherMatches = [];
  for (const item of items) {
    const name = item.name.toLowerCase();
    if (name === query) {
      exactMatches.push(item);
    } else if (name.startsWith(query)) {
      prefixMatches.push(item);
    } else if (name.includes(query)) {
      otherMatches.push(item);
    }
  }
  return [...exactMatches, ...prefixMatches, ...otherMatches];
}
function findExactSlashCommand(items, token) {
  if (!token.startsWith("/")) {
    return null;
  }
  const query = token.slice(1);
  const matches = items.filter((item) => item.name === query);
  return matches.find((item) => item.kind !== "skill") ?? matches[0] ?? null;
}
function resolveSlashSubmission(items, text) {
  const trimmed = text.trim();
  if (!trimmed.startsWith("/")) {
    return null;
  }
  const match = /^(\S+)([\s\S]*)$/.exec(trimmed);
  if (!match) {
    return null;
  }
  const item = findExactSlashCommand(items, match[1]);
  if (!item) {
    return null;
  }
  const rest = match[2].trim();
  if (!rest) {
    return { kind: "command", item };
  }
  if (item.kind === "plan") {
    return { kind: "plan", item, text: rest };
  }
  if (item.kind === "compact") {
    return { kind: "compact", item, text: rest };
  }
  if (item.kind === "output-style") {
    return { kind: "output-style", item, text: rest };
  }
  if (item.kind === "plugin") {
    return { kind: "plugin", item, text: rest };
  }
  if (item.kind === "add-dir") {
    return { kind: "add-dir", item, text: rest };
  }
  if (item.kind === "custom") {
    return { kind: "custom", item, text: rest };
  }
  if (item.kind === "prompt") {
    return { kind: "prompt", item, text: rest };
  }
  if (item.kind === "raw") {
    if (item.args?.includes(rest)) {
      return { kind: "raw", item, mode: rest };
    }
    return { kind: "argument-error", item, argument: rest };
  }
  return { kind: "command", item };
}
function formatSlashCommandDescription(description) {
  return (description || "(no description)").trim().replace(/\s+/g, " ");
}
function formatSlashCommandLabel(item) {
  return item.kind === "skill" && item.skill?.isLoaded ? `${item.label} \u2713` : item.label;
}
function getSlashToken(text) {
  return text.startsWith("/") ? text : null;
}
// Annotate the CommonJS export names for ESM import in node:
0 && (module.exports = {
  BUILTIN_SLASH_COMMANDS,
  buildSlashCommands,
  expandCustomSlashCommand,
  filterSlashCommands,
  findExactSlashCommand,
  formatSlashCommandDescription,
  formatSlashCommandLabel,
  getSlashToken,
  loadCustomSlashCommands,
  resolveSlashSubmission
});
