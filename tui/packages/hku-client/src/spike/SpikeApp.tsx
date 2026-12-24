import React, { useEffect, useReducer, useState } from "react";
import { Box, Text, useInput, useStdout } from "ink";

import { MessageView } from "../../../cli/src/ui/components/MessageView";
import { StaticMessageHistory } from "../../../cli/src/ui/components/StaticMessageHistory";
import { RawModeProvider } from "../../../cli/src/ui/contexts";
import type { PermissionPromptResult } from "../../../cli/src/ui/core/permission-prompt";
import { PermissionPrompt } from "../../../cli/src/ui/views/PermissionPrompt";
import type { ThreadStore } from "../runtime/store";

type Props = {
  store: ThreadStore;
  threadId: string;
  workspace: string;
  onSubmit: (text: string) => void;
  onPermission: (result: PermissionPromptResult) => void;
  onCancelPermission: () => void;
  onInterrupt: () => void;
  onExit: () => void;
};

function Composer({
  busy,
  onSubmit,
  onInterrupt,
  onExit,
}: {
  busy: boolean;
  onSubmit: (text: string) => void;
  onInterrupt: () => void;
  onExit: () => void;
}): React.ReactElement {
  const [buffer, setBuffer] = useState("");

  useInput((input, key) => {
    if (key.ctrl && input === "c") {
      if (busy) onInterrupt();
      else onExit();
      return;
    }
    if (key.ctrl && input === "d") {
      onExit();
      return;
    }
    if (key.return) {
      const text = buffer.trim();
      if (text) {
        onSubmit(text);
        setBuffer("");
      }
      return;
    }
    if (key.backspace || key.delete) {
      setBuffer((current) => current.slice(0, -1));
      return;
    }
    if (input && !key.ctrl && !key.meta) {
      setBuffer((current) => current + input);
    }
  });

  return (
    <Box>
      <Text color="#229ac3">› </Text>
      <Text>{buffer}</Text>
      <Text color="#229ac3">▌</Text>
    </Box>
  );
}

export function SpikeApp(props: Props): React.ReactElement {
  const { store, threadId, workspace } = props;
  const [, force] = useReducer((value: number) => value + 1, 0);
  const { stdout } = useStdout();
  const width = stdout?.columns ?? 80;

  useEffect(() => store.subscribe(force), [store]);

  const messages = store.messages(threadId);
  const streaming = store.streamingText(threadId);
  const approvals = store.approvalRequests(threadId);
  const entry = store.entry(threadId);
  const busy = entry.status === "processing" || entry.status === "waiting_for_user";

  return (
    <RawModeProvider>
      <Box flexDirection="column" width={width}>
        <StaticMessageHistory messages={messages} width={width}>
          {(message, images) => (
            <MessageView
              key={message.id}
              message={message}
              width={width}
              projectRoot={workspace}
              imagePreviews={images}
            />
          )}
        </StaticMessageHistory>

        {streaming ? (
          <Box marginLeft={1} marginBottom={1}>
            <Text>{streaming}</Text>
          </Box>
        ) : null}

        {approvals.length > 0 ? (
          <PermissionPrompt
            requests={approvals}
            onSubmit={props.onPermission}
            onCancel={props.onCancelPermission}
          />
        ) : (
          <Composer
            busy={busy}
            onSubmit={props.onSubmit}
            onInterrupt={props.onInterrupt}
            onExit={props.onExit}
          />
        )}

        <Text dimColor>
          {busy ? " ◐ Working" : ` ○ ${entry.status}`} · Ctrl+C {busy ? "interrupt" : "exit"} ·
          Ctrl+D exit · v0.1 (HKUDS)
        </Text>
      </Box>
    </RawModeProvider>
  );
}
