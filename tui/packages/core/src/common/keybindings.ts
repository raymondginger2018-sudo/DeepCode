import * as fs from "fs";
import * as os from "os";
import * as path from "path";

/**
 * Claude Code keybindings.json support.
 *
 * The file lives at ``$CLAUDE_CONFIG_DIR/keybindings.json`` (or
 * ``~/.claude/keybindings.json``) and looks like::
 *
 *     {
 *       "bindings": [
 *         {
 *           "context": "Chat",
 *           "bindings": {
 *             "ctrl+e": "chat:externalEditor",
 *             "ctrl+g": null
 *           }
 *         }
 *       ]
 *     }
 *
 * A ``null`` value removes a default binding. The loader never throws: a
 * malformed file falls back to the built-in defaults and reports diagnostics
 * the UI can surface. Unknown contexts/actions and malformed chords are
 * rejected one entry at a time so one typo cannot disable the rest of the
 * file.
 */

export type KeybindingContext = "Global" | "Chat";

export type KeybindingAction =
  | "chat:submit"
  | "chat:newline"
  | "chat:externalEditor"
  | "chat:historySearch"
  | "chat:cyclePermissionMode"
  | "chat:toggleVim"
  | "chat:clearInput"
  | "app:openModelPicker"
  | "app:openPermissions"
  | "app:openTasks"
  | "app:newSession"
  | "app:openHelp";

export const KEYBINDING_CONTEXTS: readonly KeybindingContext[] = ["Global", "Chat"];

export const KEYBINDING_ACTIONS: readonly KeybindingAction[] = [
  "chat:submit",
  "chat:newline",
  "chat:externalEditor",
  "chat:historySearch",
  "chat:cyclePermissionMode",
  "chat:toggleVim",
  "chat:clearInput",
  "app:openModelPicker",
  "app:openPermissions",
  "app:openTasks",
  "app:newSession",
  "app:openHelp",
];

const ACTION_SET = new Set<string>(KEYBINDING_ACTIONS);

/** Defaults implemented by the Ink UI. Claude's full table is larger; only
 * actions DEEPCODE has behavior for are declared, so a user binding can never
 * point at a no-op. */
export const DEFAULT_KEYBINDINGS: Record<
  KeybindingContext,
  Record<string, KeybindingAction>
> = {
  Global: {},
  Chat: {
    enter: "chat:submit",
    "shift+enter": "chat:newline",
    "ctrl+g": "chat:externalEditor",
    "ctrl+r": "chat:historySearch",
    "shift+tab": "chat:cyclePermissionMode",
    "alt+v": "chat:toggleVim",
    "ctrl+t": "app:openTasks",
  },
};

export type ResolvedBindings = Record<
  KeybindingContext,
  Record<string, KeybindingAction | null>
>;

export type Keybindings = {
  bindings: ResolvedBindings;
  diagnostics: string[];
  /** The file that was read, when one existed. */
  sourcePath: string | null;
};

function isPlainObject(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

const KEY_ALIASES: Record<string, string> = {
  return: "enter",
  esc: "escape",
  space: "space",
  pgup: "pageup",
  pgdn: "pagedown",
  del: "delete",
  arrowup: "up",
  arrowdown: "down",
  arrowleft: "left",
  arrowright: "right",
  option: "alt",
  opt: "alt",
  control: "ctrl",
  cmd: "meta",
  command: "meta",
  super: "meta",
  win: "meta",
};

const MODIFIER_ORDER = ["ctrl", "alt", "shift", "meta"] as const;

/**
 * Normalize a chord such as ``Ctrl+E`` or ``shift + enter`` to the canonical
 * ``ctrl+e`` / ``shift+enter`` form. Returns ``null`` for unusable input.
 */
export function normalizeChord(chord: string): string | null {
  if (typeof chord !== "string") return null;
  const rawParts = chord
    .toLowerCase()
    .split("+")
    .map((part) => part.trim())
    .filter(Boolean);
  if (rawParts.length === 0) return null;
  const modifiers = new Set<string>();
  let key = "";
  for (const part of rawParts) {
    const alias = KEY_ALIASES[part] ?? part;
    if (MODIFIER_ORDER.includes(alias as (typeof MODIFIER_ORDER)[number])) {
      modifiers.add(alias);
    } else if (key) {
      return null;
    } else {
      key = alias;
    }
  }
  if (!key || key.length > 16) return null;
  const ordered = MODIFIER_ORDER.filter((modifier) => modifiers.has(modifier));
  return [...ordered, key].join("+");
}

/** Build the canonical chord for an Ink ``useInput`` event. */
export type KeyLike = {
  ctrl?: boolean;
  meta?: boolean;
  shift?: boolean;
  return?: boolean;
  escape?: boolean;
  tab?: boolean;
  backspace?: boolean;
  delete?: boolean;
  upArrow?: boolean;
  downArrow?: boolean;
  leftArrow?: boolean;
  rightArrow?: boolean;
  pageUp?: boolean;
  pageDown?: boolean;
  home?: boolean;
  end?: boolean;
};

const NAMED_KEYS: Array<[keyof KeyLike, string]> = [
  ["return", "enter"],
  ["escape", "escape"],
  ["tab", "tab"],
  ["backspace", "backspace"],
  ["delete", "delete"],
  ["upArrow", "up"],
  ["downArrow", "down"],
  ["leftArrow", "left"],
  ["rightArrow", "right"],
  ["pageUp", "pageup"],
  ["pageDown", "pagedown"],
  ["home", "home"],
  ["end", "end"],
];

export function chordFromKey(input: string, key: KeyLike): string | null {
  let base: string | null = null;
  for (const [flag, name] of NAMED_KEYS) {
    if (key[flag] === true) {
      base = name;
      break;
    }
  }
  if (base === null) {
    // A printable key. Terminals report multi-character sequences for pastes
    // and unknown escapes; those are not rebindable.
    if (!input || [...input].length !== 1) return null;
    base = input.toLowerCase();
  }
  const modifiers: string[] = [];
  if (key.ctrl) modifiers.push("ctrl");
  if (key.meta) modifiers.push("alt");
  if (key.shift && !(base === "enter" || base === "tab" || base === "escape")) {
    modifiers.push("shift");
  }
  // Shift+Enter arrives as key.shift with a return key: keep "shift+enter".
  if (key.shift && (base === "enter" || base === "tab")) modifiers.push("shift");
  return [...modifiers, base].join("+");
}

export function defaultKeybindings(): ResolvedBindings {
  return {
    Global: { ...DEFAULT_KEYBINDINGS.Global },
    Chat: { ...DEFAULT_KEYBINDINGS.Chat },
  };
}

/** Resolve a chord. ``undefined`` means "no binding", ``null`` means the
 * default was explicitly removed. */
export function resolveKeybinding(
  bindings: ResolvedBindings,
  context: KeybindingContext,
  chord: string
): KeybindingAction | null | undefined {
  return bindings[context][chord];
}

export function keybindingsPath(options: { home?: string; env?: NodeJS.ProcessEnv } = {}): string {
  const env = options.env ?? process.env;
  const home = options.home ?? os.homedir();
  const configured = env["CLAUDE_CONFIG_DIR"]?.trim();
  const configDir = configured ? path.resolve(configured) : path.join(home, ".claude");
  return path.join(configDir, "keybindings.json");
}

function parseFile(
  text: string,
  sourcePath: string,
  bindings: ResolvedBindings,
  diagnostics: string[]
): void {
  let data: unknown;
  try {
    data = JSON.parse(text);
  } catch (error) {
    diagnostics.push(`${sourcePath}: invalid JSON (${error instanceof Error ? error.message : String(error)})`);
    return;
  }
  if (!isPlainObject(data)) {
    diagnostics.push(`${sourcePath}: expected a JSON object`);
    return;
  }
  const entries = data["bindings"];
  if (entries === undefined) {
    diagnostics.push(`${sourcePath}: missing "bindings" array`);
    return;
  }
  if (!Array.isArray(entries)) {
    diagnostics.push(`${sourcePath}: "bindings" must be an array`);
    return;
  }
  entries.forEach((entry, index) => {
    const where = `${sourcePath}: bindings[${index}]`;
    if (!isPlainObject(entry)) {
      diagnostics.push(`${where}: expected an object`);
      return;
    }
    const context = entry["context"];
    if (typeof context !== "string" || !KEYBINDING_CONTEXTS.includes(context as KeybindingContext)) {
      diagnostics.push(
        `${where}: unknown context ${JSON.stringify(context)} (expected ${KEYBINDING_CONTEXTS.join(", ")})`
      );
      return;
    }
    const map = entry["bindings"];
    if (!isPlainObject(map)) {
      diagnostics.push(`${where}: "bindings" must be an object`);
      return;
    }
    for (const [rawChord, action] of Object.entries(map)) {
      const chord = normalizeChord(rawChord);
      if (!chord) {
        diagnostics.push(`${where}: invalid key chord ${JSON.stringify(rawChord)}`);
        continue;
      }
      if (action === null) {
        bindings[context as KeybindingContext][chord] = null;
        continue;
      }
      if (typeof action !== "string" || !ACTION_SET.has(action)) {
        diagnostics.push(
          `${where}: unknown action ${JSON.stringify(action)} for ${chord}`
        );
        continue;
      }
      bindings[context as KeybindingContext][chord] = action as KeybindingAction;
    }
  });
}

/**
 * Load the user keybindings, layered over the built-in defaults.
 *
 * Project files are intentionally not read: a repository must not be able to
 * remap keys just by being opened (the same reasoning as project hooks).
 */
export function loadKeybindings(
  options: { home?: string; env?: NodeJS.ProcessEnv; readFile?: (file: string) => string } = {}
): Keybindings {
  const bindings = defaultKeybindings();
  const diagnostics: string[] = [];
  const file = keybindingsPath(options);
  let text: string | null = null;
  try {
    text = (options.readFile ?? ((target: string) => fs.readFileSync(target, "utf8")))(file);
  } catch (error) {
    const code = (error as NodeJS.ErrnoException).code;
    if (code !== "ENOENT") {
      diagnostics.push(`${file}: ${error instanceof Error ? error.message : String(error)}`);
    }
    text = null;
  }
  if (text !== null) {
    parseFile(text, file, bindings, diagnostics);
  }
  return { bindings, diagnostics, sourcePath: text === null ? null : file };
}
