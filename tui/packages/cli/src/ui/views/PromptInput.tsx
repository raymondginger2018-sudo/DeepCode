import { accentColor } from "../core/theme";
import { isBusyCommandAllowed } from "../core/slash-commands";
import {
  type KeybindingAction,
  chordFromKey,
  loadKeybindings,
  resolveKeybinding,
} from "@vegamo/deepcode-core/common/keybindings";
import { handleVimNormalKey, type VimMode } from "../core/vim-input";
import { buildInitPrompt } from "../core/init-prompt";
import { useHistorySearch, isHistorySearchShortcut } from "../hooks/useHistorySearch";
import { historySearchFooter, historyMatchRange } from "../core/history-search-display";
import React, { useEffect, useMemo, useRef, useState } from "react";
import { Box, Text, useApp, useStdin, useStdout } from "ink";
import type { DOMElement } from "ink";
import chalk from "chalk";
import { editInExternalEditor } from "../core/external-editor";
import { ARGS_SEPARATOR } from "../constants";
import { PromptText } from "../components/PromptText";
import { AttachmentPreviews } from "../components/AttachmentPreviews";
import {
  EMPTY_BUFFER,
  PASTE_MARKER_REGEX,
  backspace,
  deleteForward,
  deletePasteMarkerBackward,
  deletePasteMarkerForward,
  deleteWordBefore,
  deleteWordAfter,
  expandPasteMarkers,
  getCurrentSlashToken,
  insertText,
  isEmpty,
  killLine,
  moveDown,
  moveLeft,
  moveLineEnd,
  moveLineStart,
  moveRight,
  moveWordLeft,
  moveWordRight,
  moveUp,
} from "../core/prompt-buffer";
import type { PromptBufferState } from "../core/prompt-buffer";
import {
  clearPromptUndoRedoState,
  createPromptUndoRedoState,
  recordPromptEdit,
  redoPromptEdit,
  undoPromptEdit,
} from "../core/prompt-undo-redo";
import {
  buildSlashCommands,
  expandCustomSlashCommand,
  filterSlashCommands,
  findExactSlashCommand,
  loadCustomSlashCommands,
  resolveSlashSubmission,
} from "../core/slash-commands";
import type { SlashCommandItem, SlashCommandKind } from "../core/slash-commands";
import {
  filterFileMentionItems,
  formatFileMentionPath,
  getCurrentFileMentionToken,
  replaceCurrentFileMentionToken,
  scanFileMentionItems,
} from "../core/file-mentions";
import type { FileMentionItem } from "../core/file-mentions";
import {
  readClipboardFilePathsAsync,
  readClipboardHtmlAsync,
  readClipboardImageAsync,
  writeClipboardTextAsync,
} from "../core/clipboard";
import { htmlToMarkdown } from "../core/html-to-markdown";
import { getClipboardPasteShortcutLabel, isClipboardPasteShortcut } from "../../utils/clipboard-paste-shortcut";
import {
  useTerminalInput,
  usePasteHandling,
  useHistoryNavigation,
  getPromptCursorPlacement,
  isPromptCursorAtWrapBoundary,
  usePromptTerminalCursor,
} from "../hooks";
import type { InputKey } from "../hooks";
import { useHiddenTerminalCursor, useTerminalExtendedKeys, useBracketedPaste } from "../hooks";
import SlashCommandMenu, { isSkillSelected } from "./SlashCommandMenu";
import {
  readPermissionSettingsEdit,
  type ModelConfigSelection,
  type ReasoningSummaryMode,
  type SettingsTarget,
  type PermissionSettingsEdit,
  type PermissionSettingsChanges,
} from "@vegamo/deepcode-core";
import ExperimentalDropdown from "../components/ExperimentalDropdown";
import PermissionsDropdown from "../components/PermissionsDropdown";
import { FileMentionMenu, ModelsDropdown, RawModelDropdown, SkillsDropdown } from "../components";
import type { ModelCommandOption } from "../components/ModelsDropdown";
import { RawMode } from "../contexts";
import type { SkillInfo } from "@vegamo/deepcode-core";
import type { PermissionReply } from "@vegamo/deepcode-core";
import type { PromptPermissionMode } from "@vegamo/deepcode-core";
import type { SandboxStatusInfo } from "@vegamo/deepcode-core";
import { sandboxStatusColor, sandboxStatusLabel } from "../core/sandbox-status";
import type { StatusSegment } from "../statusline";

export type PromptSubmission = PermissionReply & {
  text: string;
  imageUrls: string[];
  selectedSkills?: SkillInfo[];
  planMode?: boolean;
  permissionMode?: PromptPermissionMode;
  isAnswers?: boolean;
  savedDraft?: PromptDraft;
  command?:
    | "new"
    | "resume"
    | "fork"
    | "reload"
    | "continue"
    | "compact"
    | "context"
    | "cost"
    | "help"
    | "status"
    | "doctor"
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
    | "output-style"
    | "exit";
};

export type PromptDraft = {
  nonce: number;
  text: string;
  imageUrls: string[];
  selectedSkills?: SkillInfo[];
  planMode?: boolean;
  permissionMode?: PromptPermissionMode;
};

type Props = {
  projectRoot: string;
  /** Load project `.claude/commands` only for a trusted checkout. */
  projectTrusted?: boolean;
  skills: SkillInfo[];
  modelConfig: ModelConfigSelection;
  /** Backend-declared model roster; omitted keeps the static fallback list. */
  modelOptions?: ModelCommandOption[];
  reasoningSummary: ReasoningSummaryMode;
  screenWidth: number;
  promptHistory: string[];
  getPromptHistory?: () => string[];
  busy: boolean;
  pendingMessageCount?: number;
  cursorLayoutKey?: string;
  loadingText?: string | null;
  disabled?: boolean;
  placeholder?: string;
  promptDraft?: PromptDraft | null;
  statusLineSegments?: StatusSegment[];
  statusLineSeparator?: string;
  planMode: boolean;
  autoAcceptEdits?: boolean;
  /** Label for the persisted base mode shown while resting on `default`. */
  configuredBaseLabel?: string;
  /** Live command-sandbox health shown beside the mode row. */
  sandboxStatus?: SandboxStatusInfo | null;
  onCyclePermissionMode?: () => void;
  onPermissionModeChange?: (mode: PromptPermissionMode) => void;
  onSubmit: (submission: PromptSubmission) => void | Promise<string | void>;
  onPromptDraftApplied: (nonce: number) => void;
  onReasoningSummaryChange: (selection: ReasoningSummaryMode, target: SettingsTarget) => string | Promise<string>;
  onModelConfigChange: (selection: ModelConfigSelection, target: SettingsTarget) => string | Promise<string>;
  onPermissionSettingsChange: (
    target: PermissionSettingsEdit["target"],
    changes: PermissionSettingsChanges
  ) => string | Promise<string>;
  onRawModeChange?: (mode: string, draft?: PromptDraft) => void;
  onPlanModeChange: (enabled: boolean) => void;
  editingQueuedMessage?: boolean;
  onCancelQueueEdit?: () => void;
  onInterrupt: () => void;
  onToggleProcessStdout?: () => void;
  /** Ctrl+O full scrollable transcript (when no live process output owns it). */
  onToggleTranscript?: () => void;
  /** A live tool process is producing output, so Ctrl+O opens that first. */
  hasProcessOutput?: boolean;
  /**
   * Claude Code Ctrl+B: promote the running bash command to the background.
   * Returns the process id it asked to move, or ``null`` when nothing is
   * running (then Ctrl+B keeps its readline cursor-left behaviour).
   */
  onBackgroundProcess?: () => string | null;
  onExitShortcut?: () => void;
  onExternalEditorChange?: (running: boolean, draft?: PromptDraft) => void;
};

const PROMPT_PREFIX_WIDTH = 2;
const promptGraphemes = new Intl.Segmenter();

const PromptPrefixLine = React.memo(function PromptPrefixLine(): React.ReactElement {
  return (
    <Box width={PROMPT_PREFIX_WIDTH}>
      <Text color={accentColor()}>{"> "}</Text>
    </Box>
  );
});

/** Wrap a built-in prompt template so `$ARGUMENTS` expansion is shared. */
function builtinPromptCommand(item: SlashCommandItem) {
  return {
    name: item.name,
    description: item.description,
    prompt: item.prompt ?? "",
    sourcePath: "<builtin>",
  };
}

export const PromptInput = React.memo(function PromptInput({
  editingQueuedMessage,
  onCancelQueueEdit,
  projectRoot,
  skills,
  projectTrusted = false,
  modelConfig,
  modelOptions,
  reasoningSummary,
  screenWidth,
  promptHistory,
  getPromptHistory = () => promptHistory,
  busy,
  pendingMessageCount = 0,
  cursorLayoutKey,
  loadingText,
  disabled,
  placeholder,
  promptDraft,
  statusLineSegments,
  statusLineSeparator,
  planMode,
  autoAcceptEdits = false,
  configuredBaseLabel,
  sandboxStatus,
  onCyclePermissionMode,
  onPermissionModeChange,
  onSubmit,
  onPromptDraftApplied,
  onModelConfigChange,
  onReasoningSummaryChange,
  onPermissionSettingsChange,
  onInterrupt,
  onToggleProcessStdout,
  onToggleTranscript,
  hasProcessOutput = false,
  onBackgroundProcess,
  onExitShortcut,
  onExternalEditorChange,
  onRawModeChange,
  onPlanModeChange,
}: Props): React.ReactElement {
  const { stdout } = useStdout();
  const { stdin } = useStdin();
  const { suspendTerminal, waitUntilRenderFlush } = useApp();
  const [editingExternally, setEditingExternally] = useState(false);
  const externalEditorRunningRef = useRef(false);
  const externalEditorChangeRef = useRef(onExternalEditorChange);
  externalEditorChangeRef.current = onExternalEditorChange;
  const terminalActive = !disabled && !editingExternally;
  const inputTextRef = useRef<DOMElement | null>(null);
  const searchTextRef = useRef<DOMElement | null>(null);
  const historySearch = useHistorySearch();
  const search = historySearch.view;
  const closeHistorySearch = historySearch.close;
  const searchFooter = historySearchFooter(search?.query ?? "", screenWidth);
  const [buffer, setBuffer] = useState<PromptBufferState>(EMPTY_BUFFER);
  const [imageUrls, setImageUrls] = useState<string[]>([]);
  const [showImagePreviews, setShowImagePreviews] = useState(false);
  const [imageLayoutRevision, setImageLayoutRevision] = useState(0);
  const onImageLayoutChange = React.useCallback(() => setImageLayoutRevision((value) => value + 1), []);
  const [selectedSkills, setSelectedSkills] = useState<SkillInfo[]>([]);
  const [statusMessage, setStatusMessage] = useState<string | null>(null);
  const [pendingExit, setPendingExit] = useState(false);
  const [menuIndex, setMenuIndex] = useState(0);
  const [showSkillsDropdown, setShowSkillsDropdown] = useState(false);
  const [openRawModelDropdown, setOpenRawModelDropdown] = useState(false);
  const [showExperimentalDropdown, setShowExperimentalDropdown] = useState(false);
  const [showModelDropdown, setShowModelDropdown] = useState(false);
  const [permissionEdit, setPermissionEdit] = useState<PermissionSettingsEdit | null>(null);
  const [fileMentionItems, setFileMentionItems] = useState<FileMentionItem[]>(() => scanFileMentionItems(projectRoot));
  const [dismissedFileMentionKey, setDismissedFileMentionKey] = useState<string | null>(null);
  const lastCtrlDAt = React.useRef<number>(0);
  const lastEscapeAt = React.useRef<number>(0);
  const undoRedoRef = React.useRef(createPromptUndoRedoState());
  const wasBusyRef = React.useRef(busy);
  const hadFileMentionTokenRef = React.useRef(false);
  const appliedDraftNonceRef = React.useRef<number | null>(null);
  const copyingRef = useRef(false);
  const keybindings = useMemo(() => loadKeybindings(), []);
  const [vimEnabled, setVimEnabled] = useState(false);
  const [vimMode, setVimMode] = useState<VimMode>("normal");
  const vimPendingRef = useRef<"g" | "d" | null>(null);

  const { historyCursor, navigateHistory, exitHistoryBrowsing } = useHistoryNavigation(
    buffer,
    setBuffer,
    getPromptHistory
  );

  const {
    pastesRef,
    expandedRegionsRef,
    handlePaste,
    expandPasteMarkerAtCursor,
    resetPastes,
    hasCollapsedMarkers,
    hasExpandedRegions,
  } = usePasteHandling(buffer, updateBuffer, setStatusMessage);

  const fileMentionToken = getCurrentFileMentionToken(buffer);
  const hasFileMentionToken = fileMentionToken !== null;
  const fileMentionKey = fileMentionToken ? `${fileMentionToken.start}:${fileMentionToken.query}` : null;
  const fileMentionMatches = React.useMemo(
    () => (fileMentionToken ? filterFileMentionItems(fileMentionItems, fileMentionToken.query) : []),
    [fileMentionItems, fileMentionToken]
  );
  const showFileMentionMenu =
    !editingExternally &&
    !search &&
    !showSkillsDropdown &&
    !showModelDropdown &&
    !showExperimentalDropdown &&
    !permissionEdit &&
    !openRawModelDropdown &&
    fileMentionToken !== null &&
    fileMentionKey !== dismissedFileMentionKey;
  const customCommands = React.useMemo(
    () => loadCustomSlashCommands(projectRoot, { trusted: projectTrusted }),
    [projectRoot, projectTrusted]
  );
  const slashItems = React.useMemo(
    () => buildSlashCommands(skills, customCommands),
    [skills, customCommands]
  );
  const slashToken = getCurrentSlashToken(buffer);
  const slashMenu = React.useMemo(
    () =>
      search ||
      showSkillsDropdown ||
      showModelDropdown ||
      showExperimentalDropdown ||
      permissionEdit ||
      openRawModelDropdown ||
      showFileMentionMenu
        ? []
        : slashToken
          ? filterSlashCommands(slashItems, slashToken).filter((item) => !busy || isBusyCommandAllowed(item.kind))
          : [],
    [
      search,
      showSkillsDropdown,
      showModelDropdown,
      showExperimentalDropdown,
      permissionEdit,
      openRawModelDropdown,
      showFileMentionMenu,
      slashToken,
      slashItems,
      busy,
    ]
  );
  const showMenu = slashMenu.length > 0;
  const promptHistoryKey = React.useMemo(() => promptHistory.join("\0"), [promptHistory]);
  const pasteHint = hasCollapsedMarkers
    ? " · ctrl+o expand"
    : hasExpandedRegions
      ? " · ctrl+o collapse"
      : imageUrls.length > 0
        ? ` · ctrl+o ${showImagePreviews ? "hide" : "preview"} images`
        : "";
  const processOrPasteHint =
    isEmpty(buffer) && imageUrls.length === 0
      ? hasProcessOutput
        ? " · ctrl+o view output"
        : " · ctrl+o transcript"
      : pasteHint;
  const busyStatusText =
    loadingText && loadingText.trim()
      ? `${loadingText}${processOrPasteHint}`
      : `enter queue · esc interrupt${processOrPasteHint}`;
  const vimPrefix = vimEnabled ? (vimMode === "normal" ? "[NORMAL] " : "[INSERT] ") : "";
  const footerText = `${vimPrefix}${
    statusMessage
      ? statusMessage
      : editingQueuedMessage
        ? "enter save · esc cancel"
        : busy
          ? busyStatusText
          : `enter send · shift+enter newline · @ files · ${getClipboardPasteShortcutLabel().toLowerCase()} image · ! shell · / commands · ctrl+d exit${pasteHint}`
  }`;
  const showFooterText = useMemo(
    () =>
      showMenu ||
      showSkillsDropdown ||
      openRawModelDropdown ||
      showModelDropdown ||
      showExperimentalDropdown ||
      Boolean(permissionEdit) ||
      showFileMentionMenu,
    [
      showMenu,
      showSkillsDropdown,
      showModelDropdown,
      showExperimentalDropdown,
      permissionEdit,
      openRawModelDropdown,
      showFileMentionMenu,
    ]
  );
  const inputContentWidth = Math.max(1, screenWidth - PROMPT_PREFIX_WIDTH);

  const cursorPlacement = useMemo(
    () => getPromptCursorPlacement(buffer, inputContentWidth),
    [buffer, inputContentWidth]
  );
  const useInlineCursor = isPromptCursorAtWrapBoundary(buffer, inputContentWidth);
  const usePositionedCursor = terminalActive && !showFooterText && stdout.isTTY && !useInlineCursor;
  const promptCursorLayoutKey = useMemo(
    () =>
      [
        screenWidth,
        cursorLayoutKey ?? "default",
        pendingMessageCount,
        imageUrls.length,
        showImagePreviews,
        imageLayoutRevision,
        planMode ? "plan-mode" : autoAcceptEdits ? "accept-edits-mode" : "default-mode",
        selectedSkills.map((skill) => skill.name).join("\u001F"),
      ].join("\u001E"),
    [
      cursorLayoutKey,
      pendingMessageCount,
      imageUrls.length,
      showImagePreviews,
      imageLayoutRevision,
      planMode,
      autoAcceptEdits,
      screenWidth,
      selectedSkills,
    ]
  );
  useTerminalExtendedKeys(stdout, terminalActive);
  useBracketedPaste(stdout, terminalActive);
  const terminalCursorActive = usePromptTerminalCursor(
    search ? searchTextRef : inputTextRef,
    search ? { row: 0, column: searchFooter.column } : cursorPlacement,
    !busy && (search ? terminalActive && Boolean(stdout.isTTY) : usePositionedCursor),
    `${promptCursorLayoutKey}:${search ? "search" : "input"}`
  );
  useHiddenTerminalCursor(stdout, terminalActive && !terminalCursorActive);

  const refreshFileMentionItems = React.useCallback(() => {
    setFileMentionItems(scanFileMentionItems(projectRoot));
  }, [projectRoot]);

  useEffect(() => {
    refreshFileMentionItems();
  }, [refreshFileMentionItems]);

  useEffect(() => {
    if (wasBusyRef.current && !busy) {
      refreshFileMentionItems();
    }
    wasBusyRef.current = busy;
  }, [busy, refreshFileMentionItems]);

  useEffect(() => {
    if (hasFileMentionToken && !hadFileMentionTokenRef.current) {
      refreshFileMentionItems();
    }
    hadFileMentionTokenRef.current = hasFileMentionToken;
  }, [hasFileMentionToken, refreshFileMentionItems]);

  useEffect(() => {
    if (!showMenu) {
      setMenuIndex(0);
      return;
    }
    if (menuIndex >= slashMenu.length) {
      setMenuIndex(slashMenu.length - 1);
    }
  }, [slashMenu, showMenu, menuIndex]);

  // Every edit to the slash token re-ranks the menu, so the highlight must
  // start over at the best (exact) match instead of a stale index.
  useEffect(() => {
    setMenuIndex(0);
  }, [slashToken]);

  useEffect(() => {
    if (!fileMentionKey) {
      setDismissedFileMentionKey(null);
    }
  }, [fileMentionKey]);

  useEffect(() => {
    if (!statusMessage) {
      return;
    }
    const timer = setTimeout(() => setStatusMessage(null), 2500);
    return () => clearTimeout(timer);
  }, [statusMessage]);

  useEffect(() => {
    if (!promptDraft || appliedDraftNonceRef.current === promptDraft.nonce) {
      return;
    }
    closeHistorySearch();
    appliedDraftNonceRef.current = promptDraft.nonce;
    setBuffer({ text: promptDraft.text, cursor: promptDraft.text.length });
    setImageUrls(promptDraft.imageUrls);
    setShowImagePreviews(false);
    setSelectedSkills(promptDraft.selectedSkills ?? []);
    setShowSkillsDropdown(false);
    setOpenRawModelDropdown(false);
    setPermissionEdit(null);
    exitHistoryBrowsing();
    clearPromptUndoRedoState(undoRedoRef.current);
    resetPastes();
    onPermissionModeChange?.(promptDraft.permissionMode ?? (promptDraft.planMode ? "plan" : "default"));
    onPromptDraftApplied(promptDraft.nonce);
  }, [promptDraft, onPromptDraftApplied, onPermissionModeChange, exitHistoryBrowsing, resetPastes, closeHistorySearch]);

  useEffect(() => {
    exitHistoryBrowsing();
  }, [promptHistoryKey, exitHistoryBrowsing]);

  useTerminalInput(
    (input, key) => {
      if (externalEditorRunningRef.current || disabled || key.focusIn || key.focusOut) {
        return;
      }

      if (
        historySearch.handleKey(input, key, (text) => {
          setBuffer({ text, cursor: text.length });
          setImageUrls([]);
          setShowImagePreviews(false);
          setSelectedSkills([]);
          resetPastes();
          clearUndoRedoStacks();
          exitHistoryBrowsing();
        })
      )
        return;

      // Acceptance/cancellation can be followed by more keys in the same packet.
      // Wait for the new draft to render before normal submission sees those keys.
      if (search) return;

      if (permissionEdit || showExperimentalDropdown) {
        return;
      }

      if (key.escape && editingQueuedMessage) {
        onCancelQueueEdit?.();
        return;
      }
      if (key.escape) {
        if (vimEnabled) {
          if (vimMode === "insert") setVimMode("normal");
          vimPendingRef.current = null;
          return;
        }
        if (openRawModelDropdown || showSkillsDropdown || showModelDropdown) {
          return;
        }
        if (showFileMentionMenu) {
          return;
        }
        if (busy) {
          onInterrupt();
          setStatusMessage("Interrupting…");
          return;
        }
        // Double-Esc rewinds, like Claude Code. A single Esc is inert here, so
        // the timing check never steals an existing action.
        const now = Date.now();
        if (now - lastEscapeAt.current < 500) {
          lastEscapeAt.current = 0;
          onSubmit({
            text: "/undo",
            imageUrls: [],
            command: "undo",
            savedDraft: snapshotDraft(),
          });
          resetPromptInput();
          return;
        }
        lastEscapeAt.current = now;
        return;
      }

      const inputModalOpen =
        Boolean(permissionEdit) ||
        showExperimentalDropdown ||
        openRawModelDropdown ||
        showSkillsDropdown ||
        showModelDropdown ||
        showMenu ||
        showFileMentionMenu;

      if (vimEnabled && vimMode === "normal" && !inputModalOpen) {
        const result = handleVimNormalKey(buffer, input, key, vimPendingRef.current);
        vimPendingRef.current = result.pending ?? null;
        if (result.mode) setVimMode(result.mode);
        if (result.buffer) {
          const next = result.buffer;
          // Pure motions must not pollute the undo stack with cursor moves.
          if (next.text === buffer.text) setBuffer(next);
          else updateBuffer(() => next);
        }
        if (result.undo) undo();
        if (result.submit) submitCurrentBuffer();
        if (result.handled) return;
      }

      const chord = chordFromKey(input, key);
      if (!inputModalOpen && chord) {
        const action = resolveKeybinding(keybindings.bindings, "Chat", chord);
        if (action === null) return;
        if (action) {
          runKeybindingAction(action);
          return;
        }
      }

      if (isHistorySearchShortcut(input, key)) {
        if (openRawModelDropdown || showSkillsDropdown || showModelDropdown) return;
        exitHistoryBrowsing();
        setPendingExit(false);
        setStatusMessage(null);
        historySearch.begin(getPromptHistory());
        return;
      }

      if (key.ctrl && (input === "o" || input === "O")) {
        if (expandPasteMarkerAtCursor(true)) return;
        if (imageUrls.length > 0) {
          setShowImagePreviews((value) => !value);
          setStatusMessage(null);
        } else if (isEmpty(buffer) && onToggleProcessStdout && hasProcessOutput) {
          onToggleProcessStdout();
        } else if (isEmpty(buffer) && onToggleTranscript) {
          onToggleTranscript();
        } else if (isEmpty(buffer) && onToggleProcessStdout) {
          onToggleProcessStdout();
        } else {
          expandPasteMarkerAtCursor();
        }
        return;
      }

      // Ctrl+Z suspends the process on POSIX terminals (fg resumes). Windows
      // consoles have no job control, so the hint explains the no-op there.
      if (key.ctrl && (input === "z" || input === "Z")) {
        if (process.platform === "win32") {
          setStatusMessage("Suspend (Ctrl+Z) is only available on POSIX terminals");
          return;
        }
        void suspendTerminal(async () => {
          try {
            process.kill(process.pid, "SIGTSTP");
          } catch {
            // Resume immediately when the signal is unavailable.
          }
        });
        return;
      }

      if (key.ctrl && (input === "d" || input === "D")) {
        if (!isEmpty(buffer)) {
          updateBuffer((s) => deleteForward(s));
          return;
        }
        const now = Date.now();
        if (pendingExit && now - lastCtrlDAt.current < 2000) {
          onExitShortcut?.();
          return;
        }
        lastCtrlDAt.current = now;
        setPendingExit(true);
        setStatusMessage("press ctrl+d again to exit");
        return;
      }

      if (key.ctrl && (input === "c" || input === "C")) {
        if (busy) {
          onInterrupt();
          setStatusMessage("Interrupting…");
        } else if (!isEmpty(buffer)) {
          setBuffer(EMPTY_BUFFER);
          clearUndoRedoStacks();
          resetPastes();
        } else {
          setStatusMessage("press ctrl+d to exit");
        }
        return;
      }

      if (pendingExit && (!key.ctrl || (input !== "d" && input !== "D"))) {
        setPendingExit(false);
      }

      if (openRawModelDropdown || showSkillsDropdown || showModelDropdown) {
        return;
      }

      if (key.ctrl && !key.meta && !key.paste && input.toLowerCase() === "g") {
        void openExternalEditor();
        return;
      }

      if (key.ctrl && !key.meta && !key.paste && (input === "y" || input === "Y")) {
        const text = expandPasteMarkers(buffer.text, pastesRef.current);
        if (text.length > 0 && !copyingRef.current) {
          copyingRef.current = true;
          writeClipboardTextAsync(text)
            .then((success) => setStatusMessage(success ? "Copied to clipboard" : "Failed to copy"))
            .catch(() => setStatusMessage("Failed to copy"))
            .finally(() => {
              copyingRef.current = false;
            });
        }
        return;
      }

      if (historyCursor !== -1 && !key.upArrow && !key.downArrow) {
        exitHistoryBrowsing();
      }

      if (key.paste) {
        handlePaste(input);
        return;
      }

      if (isClipboardPasteShortcut(input, key)) {
        setStatusMessage("Reading clipboard...");
        readClipboardFilePathsAsync()
          .catch(() => [] as string[])
          .then(async (pdfPaths) => {
            if (pdfPaths.length > 0) {
              updateBuffer((state) => {
                const spacer = state.text.length > 0 && !/\s$/.test(state.text) ? " " : "";
                return insertText(state, `${spacer}${pdfPaths.map(formatFileMentionPath).join(" ")} `);
              });
              setStatusMessage(`Attached ${pdfPaths.length} PDF file(s) — the model will read them`);
              return;
            }
            const image = await readClipboardImageAsync();
            if (image) {
              setImageUrls((prev) => [...prev, image.dataUrl]);
              setStatusMessage("Attached image from clipboard");
              return;
            }
            const html = await readClipboardHtmlAsync();
            const markdown = html ? htmlToMarkdown(html) : "";
            if (markdown.trim()) {
              handlePaste(markdown);
              setStatusMessage(null);
            } else {
              setStatusMessage("No image found in clipboard");
            }
          })
          .catch(() => {
            setStatusMessage("Failed to read clipboard");
          });
        return;
      }

      if (isClearImageAttachmentsShortcut(input, key)) {
        if (imageUrls.length > 0) {
          setImageUrls([]);
          setShowImagePreviews(false);
          setStatusMessage("Cleared attached images");
        } else {
          setStatusMessage("No attached images to clear");
        }
        return;
      }

      const noModifier = !key.shift && !key.ctrl && !key.meta;
      const returnAction = getPromptReturnKeyAction(key);

      if (key.shift && key.tab) {
        if (onCyclePermissionMode) onCyclePermissionMode();
        else onPlanModeChange(!planMode);
        return;
      }

      if (showFileMentionMenu) {
        if (key.upArrow || key.downArrow || key.tab || returnAction === "submit") {
          return;
        }
      }

      if (showMenu) {
        if (key.upArrow) {
          setMenuIndex((idx) => (idx - 1 + slashMenu.length) % slashMenu.length);
          return;
        }
        if (key.downArrow) {
          setMenuIndex((idx) => (idx + 1) % slashMenu.length);
          return;
        }
        if (key.tab || returnAction === "submit") {
          const selected = slashMenu[menuIndex];
          if (selected) {
            handleSlashSelection(selected);
            return;
          }
        }
      }

      if (returnAction === "newline") {
        updateBuffer((s) => insertText(s, "\n"));
        return;
      }

      if (returnAction === "submit") {
        submitCurrentBuffer();
        return;
      }

      if (key.delete) {
        updateBuffer((s) => deletePasteMarkerForward(s, pastesRef.current) ?? deleteForward(s));
        return;
      }

      if (key.backspace) {
        updateBuffer((s) => deletePasteMarkerBackward(s, pastesRef.current) ?? backspace(s));
        return;
      }

      if ((key.ctrl || key.meta) && key.leftArrow) {
        updateBuffer((s) => moveWordLeft(s));
        return;
      }

      if ((key.ctrl || key.meta) && key.rightArrow) {
        updateBuffer((s) => moveWordRight(s));
        return;
      }

      if (key.leftArrow) {
        updateBuffer((s) => moveLeft(s));
        return;
      }

      if (key.rightArrow) {
        updateBuffer((s) => moveRight(s));
        return;
      }

      if (key.home) {
        updateBuffer((s) => moveLineStart(s));
        return;
      }

      if (key.end) {
        updateBuffer((s) => moveLineEnd(s));
        return;
      }

      if (key.upArrow) {
        if (noModifier && (historyCursor !== -1 || buffer.cursor === 0) && getPromptHistory().length > 0) {
          navigateHistory(-1);
          return;
        }
        updateBuffer((s) => moveUp(s));
        return;
      }

      if (key.downArrow) {
        if (noModifier && (historyCursor !== -1 || buffer.cursor === buffer.text.length)) {
          navigateHistory(1);
          return;
        }
        updateBuffer((s) => moveDown(s));
        return;
      }

      if (key.ctrl && (input === "p" || input === "P")) {
        navigateHistory(-1);
        return;
      }
      if (key.ctrl && (input === "n" || input === "N")) {
        navigateHistory(1);
        return;
      }
      if (key.ctrl && (input === "a" || input === "A")) {
        updateBuffer((s) => moveLineStart(s));
        return;
      }
      if (key.ctrl && (input === "e" || input === "E")) {
        updateBuffer((s) => moveLineEnd(s));
        return;
      }
      if (key.ctrl && (input === "b" || input === "B")) {
        // With a live bash command, Ctrl+B moves it to the background (Claude
        // Code parity); otherwise it stays the readline cursor-left binding.
        if (onBackgroundProcess) {
          const moved = onBackgroundProcess();
          if (moved) {
            setStatusMessage(`Moving process ${moved} to the background…`);
            return;
          }
        }
        updateBuffer((s) => moveLeft(s));
        return;
      }
      if (key.ctrl && (input === "f" || input === "F")) {
        updateBuffer((s) => moveRight(s));
        return;
      }
      if (key.meta && (input === "b" || input === "B")) {
        updateBuffer((s) => moveWordLeft(s));
        return;
      }
      if (key.meta && (input === "f" || input === "F")) {
        updateBuffer((s) => moveWordRight(s));
        return;
      }
      if (key.ctrl && (input === "k" || input === "K")) {
        updateBuffer((s) => killLine(s));
        return;
      }
      if (key.ctrl && (input === "u" || input === "U")) {
        updateBuffer(() => EMPTY_BUFFER);
        resetPastes();
        return;
      }
      if (key.ctrl && (input === "w" || input === "W")) {
        updateBuffer((s) => deleteWordBefore(s));
        return;
      }
      if (key.meta && (input === "d" || input === "D")) {
        updateBuffer((s) => deleteWordAfter(s));
        return;
      }
      if (key.meta && (input === "\u007F" || input === "\b")) {
        updateBuffer((s) => deleteWordBefore(s));
        return;
      }
      if (key.ctrl && (input === "j" || input === "J")) {
        updateBuffer((s) => insertText(s, "\n"));
        return;
      }
      if (key.ctrl && key.shift && input === "-") {
        redo();
        return;
      }
      if (key.ctrl && input === "-") {
        undo();
        return;
      }
      if (input.startsWith("\u001B")) {
        // Unhandled escape sequence (e.g. function keys); ignore to avoid inserting garbage.
        return;
      }

      if (input && !key.ctrl && !key.meta) {
        // Normalize line endings from paste: \r\n (Windows) → \n, \r (old macOS/Enter) → \n.
        // This preserves multi-line formatting when the user pastes content.
        const sanitized = input.replace(/\r\n/g, "\n").replace(/\r/g, "\n");
        updateBuffer((s) => insertText(s, sanitized));
      }
    },
    { isActive: terminalActive }
  );

  async function openExternalEditor(): Promise<void> {
    if (externalEditorRunningRef.current || !stdin.isTTY || !stdout.isTTY) return;
    externalEditorRunningRef.current = true;
    const seed = expandPasteMarkers(buffer.text, pastesRef.current);
    let text = seed;
    setEditingExternally(true);
    setPendingExit(false);
    setStatusMessage(null);
    externalEditorChangeRef.current?.(true);
    try {
      // Let the custom input listener and terminal-mode hooks release ownership
      // before Ink hands the terminal to vim.
      await waitUntilRenderFlush();
      text = await editInExternalEditor(seed, projectRoot, (run) =>
        suspendTerminal(async () => {
          stdin.pause();
          await run();
        })
      );
      if (text !== seed) {
        // Old marker contents remain available to undo; expanded coordinates no
        // longer describe the edited text and must not be reused by Ctrl+O.
        for (const [id, region] of expandedRegionsRef.current) {
          pastesRef.current.set(id, region.content);
        }
        expandedRegionsRef.current.clear();
        updateBuffer(() => ({ text, cursor: text.length }));
      }
    } catch (error) {
      setStatusMessage(
        (error as NodeJS.ErrnoException).code === "ENOENT"
          ? "Could not open vim or read the edited text"
          : "Could not edit in vim"
      );
    } finally {
      setEditingExternally(false);
      externalEditorChangeRef.current?.(false, {
        nonce: Date.now(),
        text,
        imageUrls,
        selectedSkills,
        planMode,
        permissionMode: currentPermissionMode(),
      });
      await waitUntilRenderFlush();
      stdin.resume();
      externalEditorRunningRef.current = false;
    }
  }

  function undo(): void {
    const previous = undoPromptEdit(undoRedoRef.current, buffer);
    if (!previous) {
      return;
    }
    exitHistoryBrowsing();
    setBuffer(previous);
  }

  function redo(): void {
    const next = redoPromptEdit(undoRedoRef.current, buffer);
    if (!next) {
      return;
    }
    exitHistoryBrowsing();
    setBuffer(next);
  }

  function clearUndoRedoStacks(): void {
    clearPromptUndoRedoState(undoRedoRef.current);
  }

  function updateBuffer(updater: (state: PromptBufferState) => PromptBufferState): void {
    exitHistoryBrowsing();
    setBuffer((current) => {
      const next = updater(current);
      recordPromptEdit(undoRedoRef.current, current, next);
      return next;
    });
  }

  function insertFileMentionSelection(item: FileMentionItem): void {
    if (!fileMentionToken) {
      return;
    }
    updateBuffer((state) => replaceCurrentFileMentionToken(state, fileMentionToken, item.path));
    setDismissedFileMentionKey(null);
  }

  function resetPromptInput(): void {
    setBuffer(EMPTY_BUFFER);
    clearUndoRedoStacks();
    setImageUrls([]);
    setShowImagePreviews(false);
    setSelectedSkills([]);
    setShowSkillsDropdown(false);
    exitHistoryBrowsing();
    resetPastes();
  }

  function currentPermissionMode(): PromptPermissionMode {
    return planMode ? "plan" : autoAcceptEdits ? "accept_edits" : "default";
  }

  function snapshotDraft(): PromptDraft {
    return {
      nonce: Date.now(),
      text: expandPasteMarkers(removeCurrentSlashToken(buffer).text, pastesRef.current),
      imageUrls,
      selectedSkills,
      planMode,
      permissionMode: currentPermissionMode(),
    };
  }

  function toggleVim(): void {
    const next = !vimEnabled;
    setVimEnabled(next);
    setVimMode("normal");
    vimPendingRef.current = null;
    setStatusMessage(next ? "Vim mode on — i to insert, esc for normal" : "Vim mode off");
  }

  /**
   * Run a `keybindings.json` action through the same code paths the built-in
   * keys use, so a remapped key behaves exactly like the default one.
   */
  function runKeybindingAction(action: KeybindingAction): void {
    const openCommand = (kind: SlashCommandKind): void => {
      const item = slashItems.find((entry) => entry.kind === kind);
      if (item) handleSlashSelection(item);
    };
    switch (action) {
      case "chat:submit":
        submitCurrentBuffer();
        return;
      case "chat:newline":
        updateBuffer((state) => insertText(state, "\n"));
        return;
      case "chat:externalEditor":
        void openExternalEditor();
        return;
      case "chat:historySearch":
        exitHistoryBrowsing();
        setPendingExit(false);
        setStatusMessage(null);
        historySearch.begin(getPromptHistory());
        return;
      case "chat:cyclePermissionMode":
        if (onCyclePermissionMode) onCyclePermissionMode();
        else onPlanModeChange(!planMode);
        return;
      case "chat:toggleVim":
        toggleVim();
        return;
      case "chat:clearInput":
        setBuffer(EMPTY_BUFFER);
        clearUndoRedoStacks();
        resetPastes();
        return;
      case "app:openModelPicker":
        openCommand("model");
        return;
      case "app:openPermissions":
        openCommand("permissions");
        return;
      case "app:openTasks":
        openCommand("tasks");
        return;
      case "app:openHelp":
        openCommand("help");
        return;
      case "app:newSession":
        onSubmit({ text: "", imageUrls: [], command: "new" });
        resetPromptInput();
        return;
    }
  }

  function handleSlashSelection(item: SlashCommandItem): void {
    if (busy && !isBusyCommandAllowed(item.kind)) {
      setStatusMessage("wait for the current response or press esc to interrupt");
      return;
    }

    if (item.kind === "prompt" && item.prompt) {
      onSubmit({
        text: expandCustomSlashCommand(builtinPromptCommand(item), ""),
        imageUrls,
        selectedSkills,
        planMode,
        permissionMode: currentPermissionMode(),
      });
      resetPromptInput();
      return;
    }
    if (item.kind === "custom" && item.custom) {
      onSubmit({
        text: expandCustomSlashCommand(item.custom, ""),
        imageUrls,
        selectedSkills,
        planMode,
        permissionMode: currentPermissionMode(),
      });
      resetPromptInput();
      return;
    }
    if (item.kind === "skill" && item.skill) {
      addSelectedSkill(item.skill);
      clearSlashToken();
      setShowSkillsDropdown(false);
      return;
    }
    if (item.kind === "skills") {
      clearSlashToken();
      setShowSkillsDropdown(true);
      return;
    }
    if (item.kind === "reload") {
      onSubmit({ text: "", imageUrls: [], command: "reload" });
      resetPromptInput();
      return;
    }
    if (item.kind === "experimental") {
      clearSlashToken();
      setShowSkillsDropdown(false);
      setShowExperimentalDropdown(true);
      return;
    }
    if (item.kind === "model") {
      clearSlashToken();
      setShowSkillsDropdown(false);
      setShowModelDropdown(true);
      return;
    }
    if (item.kind === "output-style") {
      onSubmit({ text: "", imageUrls: [], command: "output-style" });
      resetPromptInput();
      return;
    }
    if (item.kind === "plugin") {
      onSubmit({ text: "", imageUrls: [], command: "plugin" });
      resetPromptInput();
      return;
    }
    if (item.kind === "vim") {
      clearSlashToken();
      toggleVim();
      return;
    }
    if (item.kind === "permissions") {
      clearSlashToken();
      try {
        setPermissionEdit(readPermissionSettingsEdit(projectRoot));
        setStatusMessage(null);
      } catch (error) {
        setStatusMessage(`Could not open permissions: ${error instanceof Error ? error.message : String(error)}`);
      }
      return;
    }
    if (item.kind === "plan") {
      clearSlashToken();
      onPlanModeChange(true);
      return;
    }
    if (item.kind === "raw") {
      clearSlashToken();
      setOpenRawModelDropdown(true);
      return;
    }
    if (item.kind === "new") {
      onSubmit({ text: "", imageUrls: [], command: "new" });
      resetPromptInput();
      return;
    }
    if (item.kind === "init") {
      onSubmit(buildInitPromptSubmission(selectedSkills, projectRoot));
      resetPromptInput();
      return;
    }
    if (item.kind === "resume") {
      onSubmit({ text: "", imageUrls: [], command: "resume" });
      resetPromptInput();
      return;
    }
    if (item.kind === "fork") {
      onSubmit({ text: "", imageUrls: [], command: "fork" });
      resetPromptInput();
      return;
    }
    if (item.kind === "continue") {
      onSubmit({ text: "/continue", imageUrls: [], command: "continue" });
      resetPromptInput();
      return;
    }
    if (item.kind === "undo") {
      onSubmit({
        text: "/undo",
        imageUrls: [],
        command: "undo",
        savedDraft: snapshotDraft(),
      });
      resetPromptInput();
      return;
    }
    if (item.kind === "edit") {
      onSubmit({
        text: "/edit",
        imageUrls: [],
        command: "edit",
        savedDraft: snapshotDraft(),
      });
      resetPromptInput();
      return;
    }
    if (item.kind === "compact") {
      onSubmit({ text: "", imageUrls: [], command: "compact" });
      resetPromptInput();
      return;
    }
    if (item.kind === "retry") {
      onSubmit({ text: "/retry", imageUrls: [], command: "retry" });
      resetPromptInput();
      return;
    }
    if (item.kind === "copy") {
      Promise.resolve(onSubmit({ text: "", imageUrls: [], command: "copy" }))
        .then((message) => {
          if (message) setStatusMessage(message);
        })
        .catch(() => setStatusMessage("Failed to copy"));
      resetPromptInput();
      return;
    }
    if (
      item.kind === "context" ||
      item.kind === "cost" ||
      item.kind === "help" ||
      item.kind === "status" ||
      item.kind === "doctor"
    ) {
      onSubmit({
        text: `/${item.kind}`,
        imageUrls: [],
        command: item.kind,
        savedDraft: snapshotDraft(),
      });
      resetPromptInput();
      return;
    }
    if (item.kind === "export") {
      onSubmit({
        text: "/export",
        imageUrls: [],
        command: "export",
        savedDraft: snapshotDraft(),
      });
      resetPromptInput();
      return;
    }
    if (item.kind === "add-dir") {
      onSubmit({ text: "", imageUrls: [], command: "add-dir" });
      resetPromptInput();
      return;
    }
    if (item.kind === "mcp") {
      onSubmit({ text: "/mcp", imageUrls: [], command: "mcp", savedDraft: snapshotDraft() });
      resetPromptInput();
      return;
    }
    if (item.kind === "theme" || item.kind === "login" || item.kind === "logout") {
      onSubmit({ text: "", imageUrls: [], command: item.kind, savedDraft: snapshotDraft() });
      resetPromptInput();
      return;
    }
    if (
      item.kind === "tasks" ||
      item.kind === "workflows" ||
      item.kind === "agents" ||
      item.kind === "hooks" ||
      item.kind === "memory" ||
      item.kind === "config" ||
      item.kind === "statusline"
    ) {
      onSubmit({
        text: `/${item.kind}`,
        imageUrls: [],
        command: item.kind,
        savedDraft: snapshotDraft(),
      });
      resetPromptInput();
      return;
    }
    if (item.kind === "exit") {
      onSubmit({ text: "/exit", imageUrls: [], command: "exit" });
      setBuffer(EMPTY_BUFFER);
      clearUndoRedoStacks();
      return;
    }
  }

  function submitCurrentBuffer(): void {
    const trimmed = buffer.text.trim();
    if (!trimmed && imageUrls.length === 0 && selectedSkills.length === 0) {
      return;
    }

    const slash = resolveSlashSubmission(slashItems, buffer.text);
    if (slash) {
      const kind = slash.kind === "plan" ? "plan" : slash.kind === "raw" ? "raw" : slash.item.kind;
      if (busy && !isBusyCommandAllowed(kind)) {
        setStatusMessage("wait for the current response or press esc to interrupt");
        return;
      }
      if (slash.kind === "command") {
        handleSlashSelection(slash.item);
        return;
      }
      if (slash.kind === "custom") {
        // A custom command is a prompt template, not a control command: expand
        // `$ARGUMENTS`/`$1…` and send the result as the user's message.
        onSubmit({
          text: expandPasteMarkers(
            expandCustomSlashCommand(slash.item.custom!, slash.text),
            pastesRef.current
          ),
          imageUrls,
          selectedSkills,
          planMode,
          permissionMode: currentPermissionMode(),
        });
        resetPromptInput();
        return;
      }
      if (slash.kind === "prompt") {
        // Built-in prompt command: `/review 123` becomes the expanded template.
        onSubmit({
          text: expandPasteMarkers(
            expandCustomSlashCommand(builtinPromptCommand(slash.item), slash.text),
            pastesRef.current
          ),
          imageUrls,
          selectedSkills,
          planMode,
          permissionMode: currentPermissionMode(),
        });
        resetPromptInput();
        return;
      }
      if (slash.kind === "compact") {
        // `/compact <focus>` — the trailing text is guidance for the
        // summarizer, not a prompt. It travels in `text`.
        onSubmit({
          text: expandPasteMarkers(slash.text, pastesRef.current),
          imageUrls: [],
          command: "compact",
        });
        resetPromptInput();
        return;
      }
      if (slash.kind === "output-style") {
        // `/output-style <name>` switches the style for the next turn.
        onSubmit({ text: slash.text, imageUrls: [], command: "output-style" });
        resetPromptInput();
        return;
      }
      if (slash.kind === "plugin") {
        // `/plugin install|enable|…` keeps its arguments as control input.
        onSubmit({ text: slash.text, imageUrls: [], command: "plugin" });
        resetPromptInput();
        return;
      }
      if (slash.kind === "add-dir") {
        // `/add-dir <path>` keeps the path as control input, not a prompt.
        onSubmit({ text: slash.text, imageUrls: [], command: "add-dir" });
        resetPromptInput();
        return;
      }
      if (slash.kind === "mcp") {
        // `/mcp add|remove|enable|disable|login|logout|presets …` is control
        // input: the arguments are parsed in App, never sent to the model.
        onSubmit({ text: slash.text, imageUrls: [], command: "mcp" });
        resetPromptInput();
        return;
      }
      if (slash.kind === "hooks") {
        // `/hooks add|remove …` is control input parsed in App.
        onSubmit({ text: `/hooks ${slash.text}`, imageUrls: [], command: "hooks" });
        resetPromptInput();
        return;
      }
      if (slash.kind === "theme") {
        // `/theme dark|light` — control input, never a prompt.
        onSubmit({ text: slash.text, imageUrls: [], command: "theme" });
        resetPromptInput();
        return;
      }
      if (slash.kind === "login" || slash.kind === "logout") {
        // `/login|/logout [connectionId]` — control input parsed in App.
        onSubmit({ text: slash.text, imageUrls: [], command: slash.kind });
        resetPromptInput();
        return;
      }
      if (slash.kind === "plan") {
        onPlanModeChange(true);
        onSubmit({
          text: expandPasteMarkers(slash.text, pastesRef.current),
          imageUrls,
          selectedSkills,
          planMode: true,
          permissionMode: "plan",
        });
        resetPromptInput();
        return;
      }
      if (slash.kind === "raw") {
        const mode = slash.mode === "lite" ? RawMode.Lite : slash.mode === "normal" ? RawMode.None : RawMode.Raw;
        onRawModeChange?.(mode, { ...snapshotDraft(), text: "" });
        resetPromptInput();
        return;
      }
      setStatusMessage(
        `Unknown ${slash.item.label} argument "${slash.argument}". Expected: ${slash.item.args?.join(", ") ?? "none"}.`
      );
      return;
    }

    onSubmit({
      text: expandPasteMarkers(buffer.text, pastesRef.current),
      imageUrls,
      selectedSkills,
      planMode,
      permissionMode: currentPermissionMode(),
    });
    resetPromptInput();
  }

  function addSelectedSkill(skill: SkillInfo): void {
    setSelectedSkills((prev) => addUniqueSkill(prev, skill));
  }

  function toggleSelectedSkill(skill: SkillInfo): void {
    setSelectedSkills((prev) => toggleSkillSelection(prev, skill));
  }

  function clearSlashToken(): void {
    exitHistoryBrowsing();
    setBuffer((state) => removeCurrentSlashToken(state));
    clearUndoRedoStacks();
  }

  const matchedCommand = slashToken ? findExactSlashCommand(slashItems, slashToken) : null;
  const inlineHint = !search && matchedCommand?.args ? ` ${matchedCommand.args.join(ARGS_SEPARATOR)}` : "";

  return (
    <Box flexDirection="column" width={screenWidth}>
      {pendingMessageCount > 0 ? (
        <Box>
          <Text color="magenta">
            {`⏳ ${pendingMessageCount} pending message${pendingMessageCount === 1 ? "" : "s"}`}
          </Text>
          <Text dimColor> (use /undo to remove or edit)</Text>
        </Box>
      ) : null}
      {(!search || search.preview === null) && imageUrls.length > 0 ? (
        <Box flexDirection="column">
          <Box>
            <Text color="magenta">{formatImageAttachmentStatus(imageUrls.length)}</Text>
            <Text dimColor>{` (${IMAGE_ATTACHMENT_CLEAR_HINT})`}</Text>
          </Box>
          {showImagePreviews && !editingExternally ? (
            <AttachmentPreviews urls={imageUrls} width={screenWidth} onLayoutChange={onImageLayoutChange} />
          ) : null}
        </Box>
      ) : null}
      {(!search || search.preview === null) && selectedSkills.length > 0 ? (
        <Box>
          <Text color="magenta" wrap="truncate-end">
            {formatSelectedSkillsStatus(selectedSkills)}
          </Text>
          <Text dimColor> (use /skills to edit)</Text>
        </Box>
      ) : null}
      {planMode || autoAcceptEdits || configuredBaseLabel || sandboxStatus !== undefined ? (
        <Box width={screenWidth} paddingLeft={2}>
          {planMode ? (
            <Text color="yellow">⏸ plan mode on</Text>
          ) : autoAcceptEdits ? (
            <Text color="green">⏵⏵ accept edits on</Text>
          ) : (
            <Text dimColor>mode: {configuredBaseLabel}</Text>
          )}
          <Text dimColor> (shift+tab to cycle)</Text>
          {sandboxStatus !== undefined ? (
            <Text color={sandboxStatusColor(sandboxStatus)}>
              {" "}· sandbox: {sandboxStatusLabel(sandboxStatus)}
            </Text>
          ) : null}
        </Box>
      ) : null}
      {/* Input */}
      <Box
        width={screenWidth}
        borderStyle="single"
        borderTop={true}
        borderBottom={true}
        borderLeft={false}
        borderRight={false}
        borderDimColor
      >
        <PromptPrefixLine />
        <Box ref={inputTextRef} flexGrow={1} flexShrink={1} width={inputContentWidth}>
          <PromptText width={inputContentWidth}>
            {search?.preview !== null && search?.preview !== undefined ? (
              <HistoryPreview text={search.preview} query={search.query} />
            ) : (
              renderBufferWithCursor(
                buffer,
                terminalActive && !search,
                placeholder,
                pastesRef.current,
                !terminalCursorActive && !search
              )
            )}
          </PromptText>
          {inlineHint ? <Text dimColor>{inlineHint}</Text> : null}
        </Box>
      </Box>
      <RawModelDropdown
        open={openRawModelDropdown}
        onClose={setOpenRawModelDropdown}
        onSelect={(mode) => onRawModeChange?.(mode, snapshotDraft())}
        screenWidth={screenWidth}
      />
      <SkillsDropdown
        width={screenWidth}
        open={showSkillsDropdown}
        onClose={setShowSkillsDropdown}
        skills={skills}
        selectedSkills={selectedSkills}
        onSelect={toggleSelectedSkill}
      />
      {permissionEdit ? (
        <PermissionsDropdown
          edit={permissionEdit}
          width={screenWidth}
          onClose={() => setPermissionEdit(null)}
          onSave={onPermissionSettingsChange}
          onStatusMessage={setStatusMessage}
        />
      ) : null}
      <ExperimentalDropdown
        projectRoot={projectRoot}
        open={showExperimentalDropdown}
        reasoningSummary={reasoningSummary}
        width={screenWidth}
        onClose={() => setShowExperimentalDropdown(false)}
        onSave={onReasoningSummaryChange}
        onStatusMessage={setStatusMessage}
      />
      <ModelsDropdown
        projectRoot={projectRoot}
        open={showModelDropdown}
        modelConfig={modelConfig}
        modelOptions={modelOptions}
        width={screenWidth}
        onClose={() => setShowModelDropdown(false)}
        onModelConfigChange={onModelConfigChange}
        onStatusMessage={setStatusMessage}
      />
      <FileMentionMenu
        open={showFileMentionMenu}
        width={screenWidth}
        token={fileMentionToken}
        items={fileMentionMatches}
        onClose={() => {
          if (fileMentionKey) {
            setDismissedFileMentionKey(fileMentionKey);
          }
        }}
        onSelect={insertFileMentionSelection}
      />
      <SlashCommandMenu width={screenWidth} items={slashMenu} activeIndex={menuIndex} />
      {search && (
        <Box ref={searchTextRef} width={screenWidth}>
          <Box flexShrink={0} width={searchFooter.column + 1}>
            <Text wrap="truncate-end">
              <Text dimColor>{searchFooter.prefix}</Text>
              <Text color="cyan">{searchFooter.query}</Text>
              <Text inverse={terminalActive && !terminalCursorActive}> </Text>
            </Text>
          </Box>
          {screenWidth > searchFooter.column + 1 && (
            <Box width={screenWidth - searchFooter.column - 1}>
              <Text dimColor wrap="truncate-end">
                {search.status === "no-match"
                  ? " no match"
                  : search.status === "unavailable"
                    ? " history unavailable"
                    : search.status === "searching"
                      ? " searching…"
                      : ""}
              </Text>
            </Box>
          )}
        </Box>
      )}
      {!search && !showFooterText && (
        <Box>
          <Text dimColor wrap="truncate-end">
            {footerText}
          </Text>
        </Box>
      )}
      {statusLineSegments && statusLineSegments.length > 0 && (
        <Box flexDirection="column">
          {(() => {
            const lines: StatusSegment[][] = [];
            let currentLine: StatusSegment[] = [];
            for (const segment of statusLineSegments) {
              if (segment.newLine && currentLine.length > 0) {
                lines.push(currentLine);
                currentLine = [];
              }
              currentLine.push(segment);
            }
            if (currentLine.length > 0) {
              lines.push(currentLine);
            }
            return lines.map((line, lineIndex) => (
              <Box key={lineIndex}>
                {line.map((segment, index) => (
                  <React.Fragment key={segment.id}>
                    {index > 0 && <Text dimColor>{statusLineSeparator ?? " · "}</Text>}
                    <Text color={segment.color} dimColor={!segment.color}>
                      {segment.text}
                    </Text>
                  </React.Fragment>
                ))}
              </Box>
            ));
          })()}
        </Box>
      )}
    </Box>
  );
});

export const IMAGE_ATTACHMENT_CLEAR_HINT = "ctrl+x clear images";

export function formatImageAttachmentStatus(count: number): string {
  if (count <= 0) {
    return "";
  }
  return `📎 ${count} image${count === 1 ? "" : "s"} attached`;
}

export function formatSelectedSkillsStatus(skills: SkillInfo[]): string {
  const names = skills.map((skill) => skill.name).filter(Boolean);
  if (names.length === 0) {
    return "";
  }
  return `⚡ ${names.join(", ")}`;
}

export function addUniqueSkill(skills: SkillInfo[], skill: SkillInfo): SkillInfo[] {
  if (isSkillSelected(skills, skill)) {
    return skills;
  }
  return [...skills, skill];
}

export function toggleSkillSelection(skills: SkillInfo[], skill: SkillInfo): SkillInfo[] {
  return isSkillSelected(skills, skill) ? skills.filter((item) => item.name !== skill.name) : [...skills, skill];
}

export function buildInitPromptSubmission(
  selectedSkills: SkillInfo[],
  projectRoot: string = process.cwd()
): PromptSubmission {
  return {
    text: buildInitPrompt(projectRoot),
    imageUrls: [],
    selectedSkills: selectedSkills.length > 0 ? selectedSkills : undefined,
  };
}

export function removeCurrentSlashToken(state: PromptBufferState): PromptBufferState {
  let start = state.cursor;
  while (start > 0 && !/\s/.test(state.text[start - 1] ?? "")) {
    start -= 1;
  }

  const token = state.text.slice(start, state.cursor);
  if (!token.startsWith("/")) {
    return state;
  }

  const text = `${state.text.slice(0, start)}${state.text.slice(state.cursor)}`;
  return { text, cursor: start };
}

export function isClearImageAttachmentsShortcut(input: string, key: Pick<InputKey, "ctrl">): boolean {
  return key.ctrl && (input === "x" || input === "X");
}

function HistoryPreview({ text, query }: { text: string; query: string }): React.ReactElement {
  const match = historyMatchRange(text, query);
  if (!match) return <Text>{text}</Text>;
  return (
    <Text>
      {text.slice(0, match.start)}
      <Text inverse>{text.slice(match.start, match.end)}</Text>
      {text.slice(match.end)}
    </Text>
  );
}

export type PromptReturnKeyAction = "submit" | "newline" | null;

export function getPromptReturnKeyAction(key: Pick<InputKey, "return" | "shift" | "meta">): PromptReturnKeyAction {
  if (!key.return) {
    return null;
  }
  if (key.shift || key.meta) {
    return "newline";
  }
  return "submit";
}

export function renderBufferWithCursor(
  state: PromptBufferState,
  isFocused: boolean,
  placeholder?: string,
  validPastes?: Map<number, string>,
  showSimulatedCursor = true
): string {
  const text = state.text || "";
  const cursor = Math.max(0, Math.min(state.cursor, text.length));
  const validIds = validPastes ?? new Map<number, string>();

  if (text.length === 0 && placeholder) {
    if (!isFocused || !showSimulatedCursor) {
      return chalk.dim(`  ${placeholder}`);
    }
    return renderCursorCell(" ") + chalk.dim(` ${placeholder}`);
  }

  if (text.length === 0) {
    if (!isFocused) {
      return "";
    }
    return showSimulatedCursor ? renderCursorCell(" ") : " ";
  }

  if (!isFocused || !showSimulatedCursor) {
    return highlightPasteMarkersInText(text, validIds);
  }

  return renderFocusedText(text, cursor, validIds);
}

function highlightPasteMarkersInText(s: string, validIds: Map<number, string>): string {
  if (!s.includes("[paste #")) return s.endsWith("\n") ? `${s} ` : s;
  PASTE_MARKER_REGEX.lastIndex = 0;
  let result = "";
  let pos = 0;
  let match: RegExpExecArray | null;
  while ((match = PASTE_MARKER_REGEX.exec(s)) !== null) {
    result += s.slice(pos, match.index);
    const id = Number.parseInt(match[1]!, 10);
    result += validIds.has(id) ? chalk.yellow(match[0]) : match[0];
    pos = match.index + match[0].length;
  }
  result += s.slice(pos);
  return result.endsWith("\n") ? `${result} ` : result;
}

/**
 * Render focused text with paste-marker highlighting and cursor insertion.
 * Scans through the entire string in one pass, so the cursor can land
 * anywhere (including inside or at the boundary of a paste marker) and the
 * marker will still be highlighted correctly.
 */
function renderFocusedText(text: string, cursor: number, validIds: Map<number, string>): string {
  let result = "";
  let pos = 0;
  PASTE_MARKER_REGEX.lastIndex = 0;
  let match: RegExpExecArray | null;

  while ((match = PASTE_MARKER_REGEX.exec(text)) !== null) {
    const markerStart = match.index;
    const markerEnd = match.index + match[0].length;
    const id = Number.parseInt(match[1]!, 10);
    const isReal = validIds.has(id);

    // 1. Non-marker segment before this marker.
    result += renderTextSegmentWithCursor(text, pos, markerStart, cursor, false);
    pos = markerStart;

    // 2. Marker segment — highlighted only if it corresponds to a real paste.
    result += renderTextSegmentWithCursor(text, pos, markerEnd, cursor, isReal);
    pos = markerEnd;
  }

  // 3. Remainder after the last marker.
  result += renderTextSegmentWithCursor(text, pos, text.length, cursor, false);

  return result;
}

/**
 * Render a segment of `text` from `start` to `end`.
 * The cursor (if it falls inside this segment) is rendered as an inverse-video cell.
 */
function renderTextSegmentWithCursor(
  text: string,
  start: number,
  end: number,
  cursor: number,
  highlighted: boolean
): string {
  if (start >= end) return "";

  const segText = text.slice(start, end);
  const cursorRel = cursor - start; // relative cursor position inside this segment

  // Cursor not in this segment – just return the text.
  if (cursorRel < 0 || cursorRel > segText.length || (cursorRel === segText.length && end < text.length)) {
    return highlighted ? chalk.yellow(segText) : segText;
  }

  // Cursor is exactly at `end` (which equals `segText.length`).
  if (cursorRel === segText.length) {
    return highlighted ? chalk.yellow(segText) + renderCursorCell(" ") : segText + renderCursorCell(" ");
  }

  // Cursor is somewhere inside the segment.
  const grapheme = promptGraphemes.segment(segText).containing(cursorRel)!;
  const at = grapheme.segment;
  const cellStart = grapheme.index;

  if (at === "\n") {
    // Render newline as a space in the cursor cell, then output the actual newline.
    const before = segText.slice(0, cellStart);
    const after = segText.slice(cellStart + at.length);
    return before + renderCursorCell(" ") + "\n" + after;
  }

  const before = segText.slice(0, cellStart);
  const after = segText.slice(cellStart + at.length);
  if (highlighted) {
    return chalk.yellow(before) + renderCursorCell(at) + chalk.yellow(after);
  }
  return before + renderCursorCell(at) + after;
}

// Use explicit ANSI instead of chalk.inverse so cursor rendering stays enabled
// in non-TTY environments such as tests, where Chalk may strip styling.
function renderCursorCell(value: string): string {
  return `\u001B[7m${value}\u001B[27m`;
}
