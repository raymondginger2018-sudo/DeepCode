import React from "react";
import { AppContext } from "../contexts";
import App from "./App";
import { RawModeProvider } from "../contexts";

const AppContainer: React.FC<{
  projectRoot: string;
  projectTrusted?: boolean;
  settingsFile?: string;
  version: string;
  updateAvailable?: boolean;
  initialPrompt: string | undefined;
  resumeSessionId: string | true | undefined;
  forkSessionId: string | undefined;
  /** ``--permission-mode`` rung the prompt starts on. */
  initialPermissionMode?: "default" | "accept_edits" | "plan";
  /** Extra writable roots beyond the workspace (Claude Code ``--add-dir``). */
  additionalDirectories?: string[];
  /** Absent = `/new` resets to the welcome screen instead of remounting. */
  onRestart?: () => void;
  /**
   * Command printed in the exit resume hint. Defaults to ``deepcode`` (the
   * classic TUI); the TUI passes ``deepcode tui`` so the hint names its own binary.
   */
  resumeCommand?: string;
}> = ({
  version,
  updateAvailable = false,
  projectRoot,
  projectTrusted = false,
  settingsFile,
  initialPrompt,
  resumeSessionId,
  forkSessionId,
  initialPermissionMode,
  additionalDirectories,
  onRestart,
  resumeCommand,
}) => {
  return (
    <AppContext.Provider value={{ version: version, updateAvailable: updateAvailable }}>
      <RawModeProvider>
        <App
          initialPrompt={initialPrompt}
          resumeSessionId={resumeSessionId}
          forkSessionId={forkSessionId}
          projectRoot={projectRoot}
          projectTrusted={projectTrusted}
          settingsFile={settingsFile}
          initialPermissionMode={initialPermissionMode}
          additionalDirectories={additionalDirectories}
          onRestart={onRestart}
          resumeCommand={resumeCommand}
        />
      </RawModeProvider>
    </AppContext.Provider>
  );
};

export default AppContainer;
