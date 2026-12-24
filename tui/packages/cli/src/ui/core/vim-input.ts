import {
  type PromptBufferState,
  backspace,
  deleteForward,
  insertText,
  moveDown,
  moveLeft,
  moveLineEnd,
  moveLineStart,
  moveRight,
  moveUp,
  moveWordLeft,
} from "./prompt-buffer";

/**
 * Vim-style normal mode for the prompt input. This is a deliberately small,
 * predictable subset (motions, insert entry points, and the common edits); it
 * is a reducer so the keystroke semantics are unit-testable without Ink.
 *
 * Insert mode reuses the regular prompt editing path; only normal mode is
 * handled here.
 */

export type VimMode = "normal" | "insert";

export type VimKeyLike = {
  escape?: boolean;
  return?: boolean;
  ctrl?: boolean;
  meta?: boolean;
  shift?: boolean;
};

export type VimResult = {
  /** The key was consumed; the caller must not run its default handling. */
  handled: boolean;
  buffer?: PromptBufferState;
  mode?: VimMode;
  /** Ask the caller to use its undo stack (same as vim's `u`). */
  undo?: boolean;
  /** Ask the caller to submit the prompt (vim's Enter). */
  submit?: boolean;
  /** Pending multi-key prefix (`g` or `d`), or null when none. */
  pending?: "g" | "d" | null;
};

const NOT_HANDLED: VimResult = { handled: false };

function lineBounds(state: PromptBufferState): { start: number; end: number } {
  const before = state.text.slice(0, state.cursor);
  const start = before.lastIndexOf("\n") + 1;
  const nextNewline = state.text.indexOf("\n", state.cursor);
  return { start, end: nextNewline === -1 ? state.text.length : nextNewline };
}

/** Vim `w`: move to the start of the next word (not the end of this one). */
function wordForward(state: PromptBufferState): PromptBufferState {
  let cursor = state.cursor;
  while (cursor < state.text.length && !/\s/.test(state.text[cursor] ?? "")) cursor++;
  while (cursor < state.text.length && /\s/.test(state.text[cursor] ?? "")) cursor++;
  return { ...state, cursor };
}

function deleteLine(state: PromptBufferState): PromptBufferState {
  const { start, end } = lineBounds(state);
  if (end < state.text.length) {
    return { text: state.text.slice(0, start) + state.text.slice(end + 1), cursor: start };
  }
  // Last line: drop the preceding newline too so no empty line remains.
  if (start > 0) {
    return { text: state.text.slice(0, start - 1), cursor: start - 1 };
  }
  return { text: "", cursor: 0 };
}

/**
 * Handle one key while vim normal mode is active.
 *
 * ``pending`` carries a lone `g`/`d` between calls; any other key clears it.
 */
export function handleVimNormalKey(
  state: PromptBufferState,
  input: string,
  key: VimKeyLike,
  pending: "g" | "d" | null
): VimResult {
  if (key.escape) {
    return { handled: true, mode: "normal", pending: null };
  }
  if (key.return && !key.ctrl && !key.meta) {
    return { handled: true, submit: true, pending: null };
  }
  if (key.ctrl || key.meta) {
    // Let Ctrl/Alt combinations fall through to the regular handler
    // (interrupt, exit, keybindings) instead of treating them as vim keys.
    return { ...NOT_HANDLED, pending: null };
  }

  if (pending === "g") {
    return input === "g"
      ? { handled: true, buffer: { ...state, cursor: 0 }, pending: null }
      : { ...NOT_HANDLED, pending: null };
  }
  if (pending === "d") {
    return input === "d"
      ? { handled: true, buffer: deleteLine(state), pending: null }
      : { ...NOT_HANDLED, pending: null };
  }

  switch (input) {
    case "i":
      return { handled: true, mode: "insert", pending: null };
    case "a":
      return { handled: true, mode: "insert", buffer: moveRight(state), pending: null };
    case "I":
      return { handled: true, mode: "insert", buffer: moveLineStart(state), pending: null };
    case "A":
      return { handled: true, mode: "insert", buffer: moveLineEnd(state), pending: null };
    case "o": {
      const { end } = lineBounds(state);
      return {
        handled: true,
        mode: "insert",
        buffer: insertText({ ...state, cursor: end }, "\n"),
        pending: null,
      };
    }
    case "O": {
      const { start } = lineBounds(state);
      const text = `${state.text.slice(0, start)}\n${state.text.slice(start)}`;
      return { handled: true, mode: "insert", buffer: { text, cursor: start }, pending: null };
    }
    case "h":
      return { handled: true, buffer: moveLeft(state), pending: null };
    case "l":
      return { handled: true, buffer: moveRight(state), pending: null };
    case "j":
      return { handled: true, buffer: moveDown(state), pending: null };
    case "k":
      return { handled: true, buffer: moveUp(state), pending: null };
    case "w":
      return { handled: true, buffer: wordForward(state), pending: null };
    case "b":
      return { handled: true, buffer: moveWordLeft(state), pending: null };
    case "0":
      return { handled: true, buffer: moveLineStart(state), pending: null };
    case "$":
      return { handled: true, buffer: moveLineEnd(state), pending: null };
    case "g":
      return { handled: true, pending: "g" };
    case "G":
      return { handled: true, buffer: { ...state, cursor: state.text.length }, pending: null };
    case "x":
      return { handled: true, buffer: deleteForward(state), pending: null };
    case "X":
      return { handled: true, buffer: backspace(state), pending: null };
    case "D": {
      const { end } = lineBounds(state);
      return {
        handled: true,
        buffer: { text: state.text.slice(0, state.cursor) + state.text.slice(end), cursor: state.cursor },
        pending: null,
      };
    }
    case "d":
      return { handled: true, pending: "d" };
    case "u":
      return { handled: true, undo: true, pending: null };
    case "/":
      // Drop into insert mode with the slash typed so the command menu opens.
      return { handled: true, mode: "insert", buffer: insertText(state, "/"), pending: null };
    default:
      return { handled: true, pending: null };
  }
}
