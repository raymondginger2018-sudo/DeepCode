import { accentColor } from "../../core/theme";
import React, { useCallback, useEffect, useRef, useState } from "react";
import { Box, Text, useWindowSize } from "ink";

/**
 * Poll one loader on an interval so a management panel stays current while a
 * turn is running. Overlapping calls are skipped: the RPC layer is serialized
 * anyway, so a slow read must not queue up behind itself.
 */
export function usePolledData<T>(
  load: () => Promise<T>,
  intervalMs = 2000
): { data: T | null; error: string | null; reload: () => Promise<void> } {
  const [data, setData] = useState<T | null>(null);
  const [error, setError] = useState<string | null>(null);
  const loadRef = useRef(load);
  loadRef.current = load;
  const inFlight = useRef(false);
  const mounted = useRef(true);

  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
    };
  }, []);

  const reload = useCallback(async () => {
    if (inFlight.current) return;
    inFlight.current = true;
    try {
      const next = await loadRef.current();
      if (mounted.current) {
        setData(next);
        setError(null);
      }
    } catch (reason) {
      if (mounted.current) {
        setError(reason instanceof Error ? reason.message : String(reason));
      }
    } finally {
      inFlight.current = false;
    }
  }, []);

  useEffect(() => {
    void reload();
    const timer = setInterval(() => {
      void reload();
    }, intervalMs);
    return () => clearInterval(timer);
  }, [intervalMs, reload]);

  return { data, error, reload };
}

/** The shared round-bordered frame: fixed to the terminal, scrolls inside. */
export function PanelFrame({
  title,
  subtitle,
  footer,
  children,
}: {
  title: string;
  subtitle?: string;
  footer?: string;
  children: React.ReactNode;
}): React.ReactElement {
  const { rows, columns } = useWindowSize();
  return (
    <Box
      flexDirection="column"
      width={Math.max(20, columns - 6)}
      height={Math.max(5, Math.min(rows - 1, 30))}
      overflow="hidden"
      paddingX={1}
      marginTop={1}
    >
      <Box flexDirection="column" borderStyle="round" borderDimColor flexGrow={1} overflow="hidden" paddingX={1}>
        <Box gap={1}>
          <Text bold color={accentColor()}>
            {title}
          </Text>
          {subtitle ? <Text dimColor wrap="truncate-end">{subtitle}</Text> : null}
        </Box>
        <Box flexDirection="column" flexGrow={1} overflow="hidden">
          {children}
        </Box>
        {footer ? <Text dimColor wrap="truncate-end">{footer}</Text> : null}
      </Box>
    </Box>
  );
}

/**
 * Visible-line count for a frame; leaves room for the border, header, footer
 * and the shell's own status line.
 */
export function useViewport(total: number): {
  visible: number;
  offset: number;
  move: (delta: number) => void;
  /** Scroll the window so the given line is inside it. */
  reveal: (lineIndex: number) => void;
  reset: () => void;
} {
  const { rows } = useWindowSize();
  const visible = Math.max(3, Math.min(rows, 30) - 9);
  const [offset, setOffset] = useState(0);
  const maxOffset = Math.max(0, total - visible);
  const clamped = Math.min(offset, maxOffset);
  const move = useCallback(
    (delta: number) => {
      setOffset((current) => Math.max(0, Math.min(maxOffset, current + delta)));
    },
    [maxOffset]
  );
  const reveal = useCallback(
    (lineIndex: number) => {
      setOffset((current) => {
        if (lineIndex < current) return Math.max(0, Math.min(maxOffset, lineIndex));
        if (lineIndex >= current + visible) {
          return Math.max(0, Math.min(maxOffset, lineIndex - visible + 1));
        }
        return current;
      });
    },
    [maxOffset, visible]
  );
  const reset = useCallback(() => setOffset(0), []);
  return { visible, offset: clamped, move, reveal, reset };
}

// `(string & {})` keeps the literal suggestions above while still accepting the
// runtime accent color, which changes with `/theme`.
export type PanelColor = "red" | "green" | "yellow" | "#ff9900" | (string & {}) | undefined;

export type PanelLine = {
  text: string;
  color?: PanelColor;
  dim?: boolean;
  bold?: boolean;
};

export function renderLines(lines: PanelLine[], offset: number, visible: number): React.ReactElement {
  return (
    <>
      {lines.slice(offset, offset + visible).map((line, index) => (
        <Text
          key={offset + index}
          color={line.color}
          dimColor={line.dim === true}
          bold={line.bold === true}
          wrap="truncate-end"
        >
          {line.text.length > 0 ? line.text : " "}
        </Text>
      ))}
    </>
  );
}

export function shortTime(iso: string): string {
  const trimmed = iso.trim();
  if (!trimmed) return "—";
  return trimmed.replace("T", " ").replace(/\.\d+Z?$/, "").replace(/Z$/, "");
}

export function truncate(value: string, max: number): string {
  const oneLine = value.replace(/\s+/g, " ").trim();
  return oneLine.length <= max ? oneLine : `${oneLine.slice(0, Math.max(0, max - 1))}…`;
}

export function errorLine(error: string | null): React.ReactElement | null {
  if (!error) return null;
  return (
    <Text color="red" wrap="truncate-end">
      {error}
    </Text>
  );
}
