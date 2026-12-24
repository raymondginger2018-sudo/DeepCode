import { render } from "ink";
import React from "react";

import AppContainer from "../../cli/src/ui/views/AppContainer";

/** Mount lessweb's full App over the configured HKUDS runtime. */
export async function runApp(options: {
  workspace: string;
  /** Kernel-reported version (``serverInfo.version`` from the handshake). */
  version?: string;
  /** A newer release exists on the update channel (drives the welcome LED). */
  updateAvailable?: boolean;
  initialPrompt?: string;
  /** A thread id to resume, or `true` for the session picker. */
  resumeSessionId?: string | true;
  /** A thread id to open as a fork (`--fork` / `--fork-session`). */
  forkSessionId?: string;
  /** Project trust was established by the kernel handshake. */
  projectTrusted?: boolean;
  /** Extra writable roots from ``--add-dir`` (absolute paths). */
  additionalDirectories?: string[];
  /** ``--settings`` override for this run (file path). */
  settingsFile?: string;
  /** ``--permission-mode`` rung the prompt starts on. */
  initialPermissionMode?: "default" | "accept_edits" | "plan";
}): Promise<void> {
  // The shared App prints "<launcher> --resume <id>" on exit. Name the TUI
  // subcommand explicitly so the hint can never resolve to the classic TUI,
  // and carry the workspace when it differs from the shell's cwd (resume
  // resolves the thread through the project derived from the workspace).
  const resumeCommand =
    options.workspace === process.cwd()
      ? "deepcode tui"
      : `deepcode tui --project "${options.workspace}"`;
  const instance = render(
    <AppContainer
      projectRoot={options.workspace}
      projectTrusted={options.projectTrusted ?? false}
      version={options.version ?? "unknown"}
      updateAvailable={options.updateAvailable ?? false}
      initialPrompt={options.initialPrompt}
      resumeSessionId={options.resumeSessionId}
      forkSessionId={options.forkSessionId}
      settingsFile={options.settingsFile}
      initialPermissionMode={options.initialPermissionMode}
      additionalDirectories={options.additionalDirectories}
      // No `onRestart`: `/new` then runs the App's resetToWelcome path, which
      // clears the active session and lets the next prompt start a new thread.
      // (Passing a no-op here made `/new` silently do nothing.)
      resumeCommand={resumeCommand}
    />,
    { exitOnCtrlC: false },
  );
  await instance.waitUntilExit();
}
