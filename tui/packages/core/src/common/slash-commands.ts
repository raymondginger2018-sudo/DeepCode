import * as fs from "fs";
import * as os from "os";
import * as path from "path";
import type { SkillInfo } from "../session";

/** One `.claude/commands/**` prompt command (Claude-Code compatible). */
export type CustomSlashCommand = {
  /** Namespaced name: ``frontend:component`` for ``frontend/component.md``. */
  name: string;
  description: string;
  argumentHint?: string;
  prompt: string;
  sourcePath: string;
};

export type SlashCommandKind =
  | "skill"
  | "skills"
  | "help"
  | "status"
  | "doctor"
  | "reload"
  | "model"
  | "output-style"
  | "vim"
  | "experimental"
  | "permissions"
  | "plan"
  | "new"
  | "init"
  | "resume"
  | "fork"
  | "continue"
  | "compact"
  | "context"
  | "cost"
  | "export"
  | "retry"
  | "copy"
  | "undo"
  | "edit"
  | "add-dir"
  | "mcp"
  | "tasks"
  | "workflows"
  | "agents"
  | "hooks"
  | "memory"
  | "config"
  | "statusline"
  | "plugin"
  | "theme"
  | "login"
  | "logout"
  | "raw"
  | "exit"
  | "prompt"
  | "custom";

export type SlashCommandItem = {
  kind: SlashCommandKind;
  name: string;
  label: string;
  description: string;
  skill?: SkillInfo;
  args?: string[];
  custom?: CustomSlashCommand;
  /** Built-in prompt template for ``kind: "prompt"`` (supports $ARGUMENTS). */
  prompt?: string;
};

// Built-in prompt commands. They are ordinary prompt templates — the model
// runs `gh` itself — so they work in any repository and need no kernel API.
const REVIEW_PROMPT = `Review the GitHub pull request for this repository.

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

const SECURITY_REVIEW_PROMPT = `Perform a security review of the GitHub pull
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

const PR_COMMENTS_PROMPT = `Address the review comments on a GitHub pull request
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
2. Triage every open comment: valid → fix it; already fixed → verify and
   note the evidence; question or disagreement → draft a reply, do not
   silently ignore it.
3. Apply the fixes, then run the tests relevant to the changed files.
4. Summarize per comment: what changed, or why no change was made. Do not
   post replies or resolve threads unless I explicitly ask.

`;

export const BUILTIN_SLASH_COMMANDS: SlashCommandItem[] = [
  {
    kind: "help",
    name: "help",
    label: "/help",
    description: "Show available commands",
  },
  {
    kind: "status",
    name: "status",
    label: "/status",
    description: "Show session, model, permission, and MCP status",
  },
  {
    kind: "doctor",
    name: "doctor",
    label: "/doctor",
    description: "Run local installation and workspace health checks",
  },
  {
    kind: "skills",
    name: "skills",
    label: "/skills",
    description: "List available skills",
  },
  {
    kind: "reload",
    name: "reload",
    label: "/reload",
    description: "Reload skills from disk (SKILL.md edits apply without a new session)",
  },
  {
    kind: "model",
    name: "model",
    label: "/model",
    description: "Select model, thinking mode and effort control",
  },
  {
    kind: "output-style",
    name: "output-style",
    label: "/output-style",
    args: ["style name"],
    description: "Show or change the response style for this conversation",
  },
  {
    kind: "vim",
    name: "vim",
    label: "/vim",
    description: "Toggle vim-style editing for the prompt",
  },
  {
    kind: "experimental",
    name: "experimental",
    label: "/experimental",
    description: "Configure experimental features",
  },
  {
    kind: "permissions",
    name: "permissions",
    label: "/permissions",
    description: "Configure tool permissions",
  },
  {
    kind: "plan",
    name: "plan",
    label: "/plan",
    description: "Switch the input to Plan Mode",
  },
  {
    kind: "new",
    name: "new",
    label: "/new",
    description: "Start a fresh conversation",
  },
  {
    kind: "new",
    name: "clear",
    label: "/clear",
    description: "Clear the conversation and start fresh (alias for /new)",
  },
  {
    kind: "init",
    name: "init",
    label: "/init",
    description: "Create or update the project's instruction file (AGENTS.md / CLAUDE.md)",
  },
  {
    kind: "resume",
    name: "resume",
    label: "/resume",
    description: "Pick a previous conversation to continue",
  },
  {
    kind: "resume",
    name: "sessions",
    label: "/sessions",
    description: "List and pick a previous conversation (alias for /resume)",
  },
  {
    kind: "fork",
    name: "fork",
    label: "/fork",
    description: "Fork the current conversation",
  },
  {
    kind: "continue",
    name: "continue",
    label: "/continue",
    description: "Continue the active conversation or pick one to resume",
  },
  {
    kind: "compact",
    name: "compact",
    label: "/compact",
    description: "Compact the conversation; /compact <focus> says what to keep",
  },
  {
    kind: "context",
    name: "context",
    label: "/context",
    description: "Show context window usage for the active conversation",
  },
  {
    kind: "cost",
    name: "cost",
    label: "/cost",
    description: "Show token usage for the active conversation",
  },
  {
    kind: "cost",
    name: "usage",
    label: "/usage",
    description: "Show token usage for the active conversation (alias for /cost)",
  },
  {
    kind: "export",
    name: "export",
    label: "/export",
    description: "Export the conversation to a Markdown file",
  },
  {
    kind: "retry",
    name: "retry",
    label: "/retry",
    description: "Retry the last turn with the current model",
  },
  {
    kind: "copy",
    name: "copy",
    label: "/copy",
    description: "Copy the last assistant message",
  },
  {
    kind: "undo",
    name: "undo",
    label: "/undo",
    description: "Restore code and/or conversation to a previous point",
  },
  {
    kind: "undo",
    name: "rewind",
    label: "/rewind",
    description: "Rewind the conversation to an earlier point (alias for /undo)",
  },
  {
    kind: "edit",
    name: "edit",
    label: "/edit",
    description: "Edit an earlier assistant message",
  },
  {
    kind: "prompt",
    name: "review",
    label: "/review",
    args: ["[pr number | url]"],
    description: "Review a GitHub pull request and report findings",
    prompt: REVIEW_PROMPT,
  },
  {
    kind: "prompt",
    name: "security-review",
    label: "/security-review",
    args: ["[pr number | url]"],
    description: "Security-review a GitHub pull request",
    prompt: SECURITY_REVIEW_PROMPT,
  },
  {
    kind: "prompt",
    name: "pr-comments",
    label: "/pr-comments",
    args: ["[pr number | url]"],
    description: "Triage and address review comments on a pull request",
    prompt: PR_COMMENTS_PROMPT,
  },
  {
    kind: "add-dir",
    name: "add-dir",
    label: "/add-dir",
    args: ["<path>"],
    description: "Add a writable directory for this session",
  },
  {
    kind: "mcp",
    name: "mcp",
    label: "/mcp",
    description:
      "Manage MCP servers — list, add, add-http, remove, enable/disable, login, logout, presets",
  },
  {
    kind: "tasks",
    name: "tasks",
    label: "/tasks",
    description: "Show the task board, background shells, and subagent runs",
  },
  {
    kind: "tasks",
    name: "todos",
    label: "/todos",
    description: "Show the task board (alias for /tasks)",
  },
  {
    kind: "tasks",
    name: "t",
    label: "/t",
    description: "Show the task board (alias for /tasks)",
  },
  {
    kind: "tasks",
    name: "bashes",
    label: "/bashes",
    description: "Show background shells and subagent runs (alias for /tasks)",
  },
  {
    kind: "workflows",
    name: "workflows",
    label: "/workflows",
    description: "Show deterministic workflow runs and their progress",
  },
  {
    kind: "agents",
    name: "agents",
    label: "/agents",
    description: "List subagent definitions and recent runs",
  },
  {
    kind: "hooks",
    name: "hooks",
    label: "/hooks",
    description: "List hooks, approve project hooks, or add/remove hook groups",
  },
  {
    kind: "memory",
    name: "memory",
    label: "/memory",
    description: "Browse and edit workspace memory topics",
  },
  {
    kind: "theme",
    name: "theme",
    label: "/theme",
    args: ["dark", "light"],
    description: "Switch the color theme (dark | light)",
  },
  {
    kind: "login",
    name: "login",
    label: "/login",
    args: ["[connection id]"],
    description: "Sign in to a provider OAuth connection",
  },
  {
    kind: "logout",
    name: "logout",
    label: "/logout",
    args: ["[connection id]"],
    description: "Sign out of a provider connection",
  },
  {
    kind: "config",
    name: "config",
    label: "/config",
    description: "Show the resolved settings and open the settings file",
  },
  {
    kind: "statusline",
    name: "statusline",
    label: "/statusline",
    description: "Show the status line configuration and edit it",
  },
  {
    kind: "plugin",
    name: "plugin",
    label: "/plugin",
    args: [
      "install <name>[@<marketplace>]",
      "marketplace add|remove|list",
      "enable|disable|remove <name>",
    ],
    description: "Manage plugins and plugin marketplaces",
  },
  {
    kind: "raw",
    name: "raw",
    label: "/raw",
    args: ["lite", "normal", "raw-scrollback"],
    description: "Toggle display mode for viewing or collapsing reasoning content",
  },
  {
    kind: "exit",
    name: "exit",
    label: "/exit",
    description: "Quit Deep Code CLI",
  },
];

export function buildSlashCommands(
  skills: SkillInfo[],
  customCommands: CustomSlashCommand[] = []
): SlashCommandItem[] {
  const skillItems: SlashCommandItem[] = skills.map((skill) => ({
    kind: "skill",
    name: skill.name,
    label: `/${skill.name}`,
    description: skill.description || "(no description)",
    skill,
  }));
  const customItems: SlashCommandItem[] = customCommands.map((custom) => ({
    kind: "custom",
    name: custom.name,
    label: `/${custom.name}`,
    description: custom.description || "(custom command)",
    custom,
  }));
  // Custom commands come last so a project file can never shadow a builtin.
  return [...skillItems, ...BUILTIN_SLASH_COMMANDS, ...customItems];
}

// -- custom prompt commands (``.claude/commands/**/*.md``) ------------------

function parseCommandFrontmatter(text: string): {
  description: string;
  argumentHint?: string;
  body: string;
} {
  const match = /^---\r?\n([\s\S]*?)\r?\n---\r?\n?/.exec(text);
  if (!match) {
    return { description: "", body: text.trim() };
  }
  const fields: Record<string, string> = {};
  for (const line of match[1].split(/\r?\n/)) {
    const pair = /^([A-Za-z0-9_-]+)\s*:\s*(.*)$/.exec(line.trim());
    if (!pair) continue;
    fields[pair[1].toLowerCase()] = pair[2].replace(/^["']|["']$/g, "").trim();
  }
  return {
    description: fields.description ?? "",
    argumentHint: fields["argument-hint"] ?? fields["argument_hint"],
    body: text.slice(match[0].length).trim(),
  };
}

function walkCommandFiles(dir: string): string[] {
  const files: string[] = [];
  try {
    if (fs.statSync(dir).isFile()) {
      return dir.toLowerCase().endsWith(".md") ? [dir] : [];
    }
  } catch {
    return files;
  }
  let entries: fs.Dirent[];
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

function commandsFromDir(
  root: string,
  trusted: boolean,
  seen: Set<string>,
  into: CustomSlashCommand[]
): void {
  if (!trusted) return;
  for (const file of walkCommandFiles(root)) {
    const relative = path.relative(root, file);
    const name = relative
      .replace(/\.md$/i, "")
      .split(path.sep)
      .filter(Boolean)
      .join(":");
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
        sourcePath: file,
      });
    } catch {
      // An unreadable command file drops out; it must not break the menu.
    }
  }
}

const PLUGIN_COMMAND_NAME = /^[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?$/;
const MAX_PLUGIN_COMMANDS = 500;

type PluginCommandRoot = { root: string; namespace: string };

function pluginCommandRoots(deepcodeHome: string): PluginCommandRoot[] {
  const registryPath = path.join(deepcodeHome, "plugins", "registry.json");
  let registry: unknown;
  try {
    registry = JSON.parse(fs.readFileSync(registryPath, "utf8"));
  } catch {
    return [];
  }
  const entries =
    registry && typeof registry === "object"
      ? (registry as { registrations?: unknown }).registrations
      : undefined;
  if (!Array.isArray(entries)) return [];
  const roots: PluginCommandRoot[] = [];
  for (const entry of entries) {
    if (!entry || typeof entry !== "object") continue;
    const raw = entry as Record<string, unknown>;
    const name = typeof raw["name"] === "string" ? raw["name"] : "";
    if (!PLUGIN_COMMAND_NAME.test(name)) continue;
    if (raw["enabled"] !== true) continue;
    const source = raw["source"];
    const pluginRoot =
      source && typeof source === "object" && typeof (source as Record<string, unknown>)["path"] === "string"
        ? ((source as Record<string, unknown>)["path"] as string)
        : "";
    if (!pluginRoot) continue;
    let manifest: Record<string, unknown>;
    try {
      manifest = JSON.parse(
        fs.readFileSync(path.join(pluginRoot, ".claude-plugin", "plugin.json"), "utf8")
      ) as Record<string, unknown>;
    } catch {
      // Agent Plugins packages have no prompt-command component.
      continue;
    }
    const declared = manifest["commands"];
    const values =
      typeof declared === "string"
        ? [declared]
        : Array.isArray(declared) &&
          declared.every((item): item is string => typeof item === "string")
        ? declared
        : declared === undefined
        ? ["commands"]
        : [];
    for (const value of values) {
      const absolute = path.resolve(pluginRoot, value);
      const relativeToRoot = path.relative(path.resolve(pluginRoot), absolute);
      if (relativeToRoot.startsWith("..") || path.isAbsolute(relativeToRoot)) continue;
      roots.push({ root: absolute, namespace: name });
    }
  }
  return roots;
}

function pluginCommandsFromDir(
  root: string,
  namespace: string,
  seen: Set<string>,
  into: CustomSlashCommand[]
): void {
  const prefix = `${namespace}:`;
  for (const file of walkCommandFiles(root)) {
    if (into.length >= MAX_PLUGIN_COMMANDS) return;
    const relative = path.relative(root, file);
    const name =
      prefix +
      relative
        .replace(/\.md$/i, "")
        .split(path.sep)
        .filter(Boolean)
        .join(":");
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
        sourcePath: file,
      });
    } catch {
      // Unreadable plugin commands drop out; they must not break the menu.
    }
  }
}

/**
 * Load Claude-Code-compatible prompt commands.
 *
 * User commands (``~/.claude/commands``, honouring ``CLAUDE_CONFIG_DIR``) are
 * always loaded, followed by the commands of installed plugins. Project
 * commands (``<project>/.claude/commands`` and the native
 * ``<project>/.deepcode/commands``) load only when the project is trusted: a
 * command body becomes a prompt, so an untrusted checkout must not be able to
 * inject one. User commands win name collisions; deeper paths are namespaced
 * with ``:`` and plugin commands are namespaced by plugin name.
 */
export function loadCustomSlashCommands(
  projectRoot: string,
  options: { trusted?: boolean; home?: string; deepcodeHome?: string } = {}
): CustomSlashCommand[] {
  const commands: CustomSlashCommand[] = [];
  const seen = new Set<string>();
  const home = options.home ?? os.homedir();
  const configDir = process.env.CLAUDE_CONFIG_DIR?.trim()
    ? path.resolve(process.env.CLAUDE_CONFIG_DIR.trim())
    : path.join(home, ".claude");
  commandsFromDir(path.join(configDir, "commands"), true, seen, commands);
  const deepcodeHome =
    options.deepcodeHome ??
    (process.env.DEEPCODE_HOME?.trim()
      ? path.resolve(process.env.DEEPCODE_HOME.trim())
      : path.join(home, ".deepcode"));
  for (const plugin of pluginCommandRoots(deepcodeHome)) {
    pluginCommandsFromDir(plugin.root, plugin.namespace, seen, commands);
  }
  const trusted = options.trusted === true;
  commandsFromDir(path.join(projectRoot, ".claude", "commands"), trusted, seen, commands);
  commandsFromDir(path.join(projectRoot, ".deepcode", "commands"), trusted, seen, commands);
  return commands;
}

function splitCommandArguments(text: string): string[] {
  const args: string[] = [];
  let current = "";
  let quote: string | null = null;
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

/**
 * Expand a custom command body with its arguments (``$ARGUMENTS``, ``$1``…).
 * With no placeholder, Claude appends the arguments as a final paragraph.
 */
export function expandCustomSlashCommand(
  command: CustomSlashCommand,
  argumentText: string
): string {
  const args = splitCommandArguments(argumentText);
  let body = command.prompt;
  const hadPlaceholder = /\$(ARGUMENTS|[1-9])\b/.test(body);
  body = body.replace(/\$ARGUMENTS\b/g, argumentText.trim());
  body = body.replace(/\$([1-9])\b/g, (_match, index: string) => args[Number(index) - 1] ?? "");
  if (!hadPlaceholder && argumentText.trim()) {
    body = `${body}\n\n${argumentText.trim()}`;
  }
  return body;
}

export function filterSlashCommands(items: SlashCommandItem[], token: string): SlashCommandItem[] {
  if (!token.startsWith("/")) {
    return [];
  }
  const query = token.slice(1).toLowerCase();
  if (!query) {
    return items;
  }
  const exactMatches: SlashCommandItem[] = [];
  const prefixMatches: SlashCommandItem[] = [];
  const otherMatches: SlashCommandItem[] = [];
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
  // An exact name always wins: a skill such as `/mcp-builder` must not take
  // the highlighted slot from the built-in `/mcp` it merely prefixes.
  return [...exactMatches, ...prefixMatches, ...otherMatches];
}

export function findExactSlashCommand(items: SlashCommandItem[], token: string): SlashCommandItem | null {
  if (!token.startsWith("/")) {
    return null;
  }
  const query = token.slice(1);
  const matches = items.filter((item) => item.name === query);
  return matches.find((item) => item.kind !== "skill") ?? matches[0] ?? null;
}

export type SlashSubmission =
  | { kind: "command"; item: SlashCommandItem }
  | { kind: "plan"; item: SlashCommandItem; text: string }
  | { kind: "compact"; item: SlashCommandItem; text: string }
  | { kind: "custom"; item: SlashCommandItem; text: string }
  | { kind: "prompt"; item: SlashCommandItem; text: string }
  | { kind: "output-style"; item: SlashCommandItem; text: string }
  | { kind: "plugin"; item: SlashCommandItem; text: string }
  | { kind: "add-dir"; item: SlashCommandItem; text: string }
  | { kind: "mcp"; item: SlashCommandItem; text: string }
  | { kind: "hooks"; item: SlashCommandItem; text: string }
  | { kind: "theme"; item: SlashCommandItem; text: string }
  | { kind: "login"; item: SlashCommandItem; text: string }
  | { kind: "logout"; item: SlashCommandItem; text: string }
  | { kind: "raw"; item: SlashCommandItem; mode: string }
  | { kind: "argument-error"; item: SlashCommandItem; argument: string };

/**
 * Classify a submitted slash input without touching UI state. A command alone
 * runs as before; `/plan <text>` is a one-shot plan-mode prompt; `/raw <mode>`
 * selects that mode and reports an unknown mode; `/compact <focus>` passes the
 * focus text to the summarizer. Other commands keep their existing behavior
 * and ignore trailing text.
 */
export function resolveSlashSubmission(items: SlashCommandItem[], text: string): SlashSubmission | null {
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
    // `/output-style <name>` selects a style; a bare command lists the roster.
    return { kind: "output-style", item, text: rest };
  }
  if (item.kind === "plugin") {
    // `/plugin install …`, `/plugin marketplace …`, `/plugin enable …`.
    return { kind: "plugin", item, text: rest };
  }
  if (item.kind === "add-dir") {
    // `/add-dir <path>` widens this session's writable roots.
    return { kind: "add-dir", item, text: rest };
  }
  if (item.kind === "mcp") {
    // `/mcp add|remove|enable|disable|login|logout …` keeps its arguments.
    return { kind: "mcp", item, text: rest };
  }
  if (item.kind === "hooks") {
    // `/hooks add|remove …` keeps its arguments.
    return { kind: "hooks", item, text: rest };
  }
  if (item.kind === "theme") {
    // `/theme dark|light` — the App validates the name.
    return { kind: "theme", item, text: rest };
  }
  if (item.kind === "login") {
    // `/login [connectionId]` — no argument picks the OAuth connection.
    return { kind: "login", item, text: rest };
  }
  if (item.kind === "logout") {
    return { kind: "logout", item, text: rest };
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
  // Other commands keep their existing behavior and ignore trailing text.
  return { kind: "command", item };
}

export function formatSlashCommandDescription(description: string): string {
  return (description || "(no description)").trim().replace(/\s+/g, " ");
}

export function formatSlashCommandLabel(item: SlashCommandItem): string {
  return item.kind === "skill" && item.skill?.isLoaded ? `${item.label} ✓` : item.label;
}

export function getSlashToken(text: string): string | null {
  return text.startsWith("/") ? text : null;
}
