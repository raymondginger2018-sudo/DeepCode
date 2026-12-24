import React, { useEffect, useState } from "react";
import { Box, Text } from "ink";

const STATUS_SPINNER_FRAMES = ["⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏"];

export const StatusLine = React.memo(function StatusLine({
  busy,
  text,
  hint,
  width,
}: {
  busy: boolean;
  text?: string;
  hint?: string;
  width: number;
}): React.ReactElement {
  const [spinnerIndex, setSpinnerIndex] = useState(0);

  useEffect(() => {
    if (!busy) {
      setSpinnerIndex(0);
      return;
    }

    const timer = setInterval(() => {
      setSpinnerIndex((index) => (index + 1) % STATUS_SPINNER_FRAMES.length);
    }, 80);
    return () => clearInterval(timer);
  }, [busy]);

  return (
    <Box width={width} height={1} overflow="hidden">
      {/* The spinner slot is always reserved so the text keeps a fixed left
          edge whether or not a turn is running; the mode row above the prompt
          is indented to the same column. */}
      <Box marginRight={1} flexShrink={0}>
        <Text color="yellow">{busy ? STATUS_SPINNER_FRAMES[spinnerIndex] : " "}</Text>
      </Box>
      {text ? (
        <Box flexGrow={hint ? 0 : 1} flexShrink={1} minWidth={0}>
          <Text dimColor wrap="truncate-end">
            {text}
          </Text>
        </Box>
      ) : null}
      {hint ? (
        <Box flexShrink={0} marginLeft={text ? 1 : 0}>
          <Text dimColor>{hint}</Text>
        </Box>
      ) : null}
    </Box>
  );
});
