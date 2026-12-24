/** Command-line surface for the TUI entry. */

export type Args = {
  project: string;
  trust: boolean;
  database?: string;
  repo?: string;
  prompt?: string;
  once: boolean;
  /** A thread id to resume, or `true` for the interactive session picker. */
  resume?: string | true;
  /** Resume the most recently updated thread. */
  last: boolean;
  /** `--model`: model id for this run (thread start plus every turn). */
  model?: string;
  /** `--fork <id>`: open this thread forked instead of resumed. */
  fork?: string;
  /** `--fork-session`: fork whichever session `--resume`/`--last`/`--continue` picks. */
  forkSession: boolean;
  /** Restart the app-server on launch and stop it on exit (default on). */
  coldStart?: boolean;
  /** Extra writable roots beyond the workspace (`--add-dir`, repeatable). */
  addDir: string[];
  /** `--continue`: resume the most recently updated thread (Claude alias). */
  continueRecent: boolean;
  /** Headless stdout shape (piped runs only). */
  outputFormat: "text" | "json" | "stream-json";
  /** Headless stdin shape: one prompt or newline-delimited JSON messages. */
  inputFormat: "text" | "stream-json";
  /** `--allowedTools`: per-session tool allowlist (repeatable / comma list). */
  allowedTools: string[];
  /** `--disallowedTools`: per-session tool denylist (repeatable / comma list). */
  disallowedTools: string[];
  /** `--append-system-prompt` text (repeatable, joined by blank lines). */
  appendSystemPrompt: string[];
  /** `--settings <file-or-json>` overriding the project settings file. */
  settings?: string;
  /** Claude `-p`/`--print`: run headless even on a TTY and print the result. */
  print: boolean;
  /** Claude `--permission-mode`: the permission rung the first turn starts on. */
  permissionMode?: StartupPermissionMode;
  /**
   * Headless per-turn timeout in milliseconds; 0 (default) waits indefinitely,
   * matching the Claude SDK. Long builds otherwise fail at an arbitrary 3min.
   */
  turnTimeoutMs: number;
  /**
   * Claude `--max-turns`: stop headless runs after this many prompts/turns.
   * 0/undefined = no limit. DEEPCODE turns are internally agentic, so this
   * caps the number of submitted turns, not the model-call loop inside one.
   */
  maxTurns?: number;
  /** `--debug`: extra service diagnostics on stderr. */
  debug: boolean;
  /** `-v/--verbose`: log every server notification on stderr. */
  verbose: boolean;
  /** `--mcp-config <file|json>`: extra MCP servers for this run. */
  mcpConfig?: string;
  /** `--strict-mcp-config`: only the `--mcp-config` servers stay enabled. */
  strictMcpConfig: boolean;
};

/** The TUI input ladder (Shift+Tab) spelled the way Claude Code spells it. */
export type StartupPermissionMode = "default" | "accept_edits" | "plan";

export type ParsedArgs = { help: true } | { help: false; args: Args };

export const HELP_TEXT = [
  "deepcode tui — the DEEPCODE terminal client over the app-server",
  "               (also launched by bare `deepcode`; `deepcode-ink` is a legacy alias)",
  "",
  "  --project <path>   workspace (default: cwd)",
  "  --trust            trust an unregistered/untrusted project",
  "  --database <path>  app-server database override",
  "  --repo <path>      HKUDS checkout (default: C:\\deepcode)",
  "  --prompt <text>    send one prompt after mount",
  "  --once             exit when that prompt's turn finishes",
  "  --resume [id], -r  resume a session (bare: pick from the session list)",
  "  --last, -l         resume the most recently updated session",
  "  --fork <id>        start on a fork of session <id> instead of resuming it",
  "  --fork-session     fork the session --resume/--last/--continue selects",
  "  --model <id>       model id for this run (overrides settings until /model)",
  "  --add-dir <dir>    allow file writes inside dir beyond the workspace (repeatable)",
  "  --continue, -c     resume the most recently updated session",
  "  --output-format <text|json|stream-json>",
  "                     headless stdout shape (piped runs; default: text)",
  "  --input-format <text|stream-json>",
  "                     stream-json reads newline-delimited user messages from stdin",
  "  --allowedTools <tools>      per-session tool allowlist (comma or space separated)",
  "  --disallowedTools <tools>   per-session tool denylist (comma or space separated)",
  "  --append-system-prompt <text>  extra system-prompt text (repeatable)",
  "  --settings <file|json>     settings file (or inline JSON) for this run",
  "  --permission-mode <default|accept_edits|plan>",
  "                     permission rung the first turn starts on",
  "  -p, --print [prompt]       headless print mode (implies --once; reads",
  "                     --prompt/stdin when no prompt is given)",
  "  --turn-timeout <seconds>   headless per-turn limit (default: no limit)",
  "  --max-turns <n>            headless: stop after n prompts/turns",
  "  --mcp-config <file|json>   extra MCP servers for this run",
  "                     ({\"mcpServers\": {...}} or an inline JSON string)",
  "  --strict-mcp-config        keep only --mcp-config servers enabled",
  "                     for this run (restored on exit)",
  "  --debug                    verbose service diagnostics on stderr",
  "  -v, --verbose              log server notifications on stderr",
  "  --cold-start       stop a running service and start a fresh one for this",
  "                     launch (default: reuse a running service and leave it",
  "                     running on exit; env DEEPCODE_TUI_COLD_START=1)",
  "  --no-cold-start    reuse a running service (the default; kept for",
  "                     compatibility)",
  "",
  "Without --resume/--last every window starts a fresh session, so several",
  "TUI windows can run independent tasks side by side.",
].join("\n");

/** Claude accepts `--allowedTools "Bash(git:*), Read"`; keep the tool names. */
export function splitToolList(value: string): string[] {
  return value
    .split(/[\s,]+/)
    .map((name) => name.trim().split("(")[0] ?? "")
    .filter(Boolean);
}

function outputFormat(value: string): Args["outputFormat"] {
  if (value === "text" || value === "json" || value === "stream-json") return value;
  throw new Error(`--output-format must be text, json or stream-json (got ${value})`);
}

function inputFormat(value: string): Args["inputFormat"] {
  if (value === "text" || value === "stream-json") return value;
  throw new Error(`--input-format must be text or stream-json (got ${value})`);
}

export function parseArgs(argv: string[]): ParsedArgs {
  const args: Args = {
    project: process.cwd(),
    trust: false,
    once: false,
    last: false,
    forkSession: false,
    addDir: [],
    continueRecent: false,
    outputFormat: "text",
    inputFormat: "text",
    allowedTools: [],
    disallowedTools: [],
    appendSystemPrompt: [],
    print: false,
    turnTimeoutMs: 0,
    debug: false,
    verbose: false,
    strictMcpConfig: false,
  };
  for (let index = 0; index < argv.length; index += 1) {
    const flag = argv[index];
    const next = (): string => {
      const value = argv[index + 1];
      if (value === undefined) throw new Error(`${flag} needs a value`);
      index += 1;
      return value;
    };
    switch (flag) {
      case "--project":
        args.project = next();
        break;
      case "--trust":
        args.trust = true;
        break;
      case "--database":
        args.database = next();
        break;
      case "--repo":
        args.repo = next();
        break;
      case "--prompt":
        args.prompt = next();
        break;
      case "--once":
        args.once = true;
        break;
      case "--resume":
      case "-r": {
        // `--resume <id>` resumes one thread; a bare `--resume` (next token is
        // another flag or absent) opens the session picker.
        const value = argv[index + 1];
        if (value !== undefined && !value.startsWith("-")) {
          args.resume = value;
          index += 1;
        } else {
          args.resume = true;
        }
        break;
      }
      case "--last":
      case "-l":
        args.last = true;
        break;
      case "--model":
        args.model = next().trim();
        if (args.model.length === 0) throw new Error("--model needs a non-empty model id");
        break;
      case "--fork":
        args.fork = next().trim();
        if (args.fork.length === 0) throw new Error("--fork needs a session id");
        break;
      case "--fork-session":
        args.forkSession = true;
        break;
      case "--add-dir":
        args.addDir.push(next());
        break;
      case "--continue":
      case "-c":
        args.continueRecent = true;
        break;
      case "--output-format":
        args.outputFormat = outputFormat(next());
        break;
      case "--input-format":
        args.inputFormat = inputFormat(next());
        break;
      case "--allowedTools":
      case "--allowed-tools":
        args.allowedTools.push(...splitToolList(next()));
        break;
      case "--disallowedTools":
      case "--disallowed-tools":
        args.disallowedTools.push(...splitToolList(next()));
        break;
      case "--append-system-prompt":
        args.appendSystemPrompt.push(next());
        break;
      case "--settings":
        args.settings = next();
        break;
      case "--permission-mode": {
        const value = next().trim();
        if (value !== "default" && value !== "accept_edits" && value !== "plan") {
          throw new Error(
            `--permission-mode must be default, accept_edits or plan (got ${value})`,
          );
        }
        args.permissionMode = value;
        break;
      }
      case "--print":
      case "-p": {
        // Claude's `-p "prompt"`: the token after -p is the prompt unless it
        // is another flag. Bare `-p` keeps --prompt/stdin as the source.
        const value = argv[index + 1];
        if (value !== undefined && !value.startsWith("-")) {
          args.prompt = value;
          index += 1;
        }
        args.print = true;
        args.once = true;
        break;
      }
      case "--turn-timeout": {
        const seconds = Number(next());
        if (!Number.isFinite(seconds) || seconds < 0) {
          throw new Error(`--turn-timeout must be a non-negative number of seconds (got ${seconds})`);
        }
        args.turnTimeoutMs = Math.round(seconds * 1000);
        break;
      }
      case "--max-turns": {
        const turns = Number(next().trim());
        if (!Number.isInteger(turns) || turns <= 0) {
          throw new Error(`--max-turns must be a positive integer (got ${turns})`);
        }
        args.maxTurns = turns;
        break;
      }
      case "--mcp-config":
        args.mcpConfig = next();
        break;
      case "--strict-mcp-config":
        args.strictMcpConfig = true;
        break;
      case "--debug":
        args.debug = true;
        args.verbose = true;
        break;
      case "--verbose":
      case "-v":
        args.verbose = true;
        break;
      case "--cold-start":
        args.coldStart = true;
        break;
      case "--no-cold-start":
        args.coldStart = false;
        break;
      case "--help":
      case "-h":
        return { help: true };
      default:
        throw new Error(`unknown argument: ${flag}`);
    }
  }
  return { help: false, args };
}
