import { accentColor } from "../core/theme";
import React, { useState, useMemo, useCallback } from "react";
import { Box, Text, useInput, useWindowSize } from "ink";
import type { McpServerStatus } from "@vegamo/deepcode-core";

export type McpDescribeDetail = {
  ok: boolean;
  prompts: Array<{
    name: string;
    description?: string;
    arguments: Array<{ name: string; description?: string; required: boolean }>;
  }>;
  resources: Array<{ uri: string; name?: string; description?: string }>;
  error?: string;
};

type Props = {
  statuses: McpServerStatus[];
  onCancel: () => void;
  onReconnect: (name: string) => void;
  onSetEnabled?: (name: string, enabled: boolean) => Promise<string>;
  onRemove?: (name: string) => Promise<string>;
  onLogin?: (name: string) => Promise<string>;
  /** Lazily list the prompts/resources a ready server exposes. */
  onDescribe?: (name: string) => Promise<McpDescribeDetail>;
  onInvokePrompt?: (
    name: string,
    prompt: string,
    args: Record<string, string>
  ) => Promise<{ ok: boolean; text: string; error?: string }>;
  onReadResource?: (
    name: string,
    uri: string
  ) => Promise<{ ok: boolean; text: string; error?: string }>;
  /** Put rendered MCP output into the prompt draft. */
  onInsertText?: (text: string) => void;
};

/**
 * Lazy backends report "not connected" for every idle server. Only surface
 * the messages that say something beyond that (deferral, earlier timeout).
 */
function informativeIdleNote(error?: string): string | undefined {
  const message = error?.trim();
  if (!message) return undefined;
  const generic = new Set(["not connected in this process", "closed", "configured", "stopped"]);
  return generic.has(message.toLowerCase().replace(/\.$/, "")) ? undefined : message;
}

export function McpStatusList({
  statuses,
  onCancel,
  onReconnect,
  onSetEnabled,
  onRemove,
  onLogin,
  onDescribe,
  onInvokePrompt,
  onReadResource,
  onInsertText,
}: Props): React.ReactElement {
  const { columns, rows } = useWindowSize();

  // 视图模式：server-list（服务器列表） 或 server-detail（服务器详情）
  const [viewMode, setViewMode] = useState<"server-list" | "server-detail">("server-list");
  // 选中的服务器索引
  const [selectedServerIndex, setSelectedServerIndex] = useState(0);

  // 返回服务器列表
  const goBack = useCallback(() => {
    setViewMode("server-list");
  }, []);

  // 进入服务器详情（ready 看工具；failed/reconnecting 看错误；stopped 可手动连接）
  const enterDetail = useCallback(() => {
    const server = statuses[selectedServerIndex];
    if (
      server &&
      (server.status === "ready" ||
        server.status === "failed" ||
        server.status === "reconnecting" ||
        server.status === "stopped")
    ) {
      setViewMode("server-detail");
    }
  }, [statuses, selectedServerIndex]);

  // 当没有服务器时，监听 Esc 键退出
  useInput((input, key) => {
    if (statuses.length === 0 && (key.escape || (key.ctrl && (input === "c" || input === "C")))) {
      onCancel();
    }
  });

  if (statuses.length === 0) {
    return (
      <Box flexDirection="column" marginLeft={1} paddingX={1} gap={1} borderStyle="round" borderDimColor>
        <Box flexDirection="column">
          <Text color={accentColor()} bold>
            Manage MCP servers
          </Text>
          <Text dimColor>0 servers</Text>
        </Box>
        <Box flexDirection="column">
          <Text dimColor>No MCP servers configured.</Text>
          <Text dimColor>/mcp add &lt;name&gt; &lt;command&gt; [args...] adds a stdio server</Text>
          <Text dimColor>/mcp add-http &lt;name&gt; &lt;url&gt; [--oauth] adds a remote one</Text>
        </Box>
        <Text dimColor>Esc to close</Text>
      </Box>
    );
  }

  if (viewMode === "server-detail") {
    return (
      <ServerDetailView
        server={statuses[selectedServerIndex]}
        onBack={goBack}
        onCancel={onCancel}
        onReconnect={onReconnect}
        onDescribe={onDescribe}
        onInvokePrompt={onInvokePrompt}
        onReadResource={onReadResource}
        onInsertText={onInsertText}
        rows={rows}
        columns={columns}
      />
    );
  }

  return (
    <ServerListView
      statuses={statuses}
      selectedIndex={selectedServerIndex}
      onSelect={setSelectedServerIndex}
      onEnter={enterDetail}
      onCancel={onCancel}
      onSetEnabled={onSetEnabled}
      onRemove={onRemove}
      onLogin={onLogin}
      rows={rows}
      columns={columns}
    />
  );
}

// ==================== 服务器列表视图 ====================
function ServerListView({
  statuses,
  selectedIndex,
  onSelect,
  onEnter,
  onCancel,
  onSetEnabled,
  onRemove,
  onLogin,
  rows,
  columns,
}: {
  statuses: McpServerStatus[];
  selectedIndex: number;
  onSelect: (index: number) => void;
  onEnter: () => void;
  onCancel: () => void;
  onSetEnabled?: (name: string, enabled: boolean) => Promise<string>;
  onRemove?: (name: string) => Promise<string>;
  onLogin?: (name: string) => Promise<string>;
  rows: number;
  columns: number;
}): React.ReactElement {
  const [scrollOffset, setScrollOffset] = useState(0);
  const [notice, setNotice] = useState<string | null>(null);
  const [pendingRemove, setPendingRemove] = useState<string | null>(null);
  const [actionRunning, setActionRunning] = useState(false);
  const serverCount = statuses.length;

  const runAction = useCallback((action: () => Promise<string>) => {
    setActionRunning(true);
    void action()
      .then((message) => setNotice(message))
      .catch((error) => setNotice(`Failed: ${error instanceof Error ? error.message : String(error)}`))
      .finally(() => setActionRunning(false));
  }, []);

  const maxVisible = useMemo(() => {
    const reservedLines = 8; // header + footer + borders
    const availableLines = Math.max(0, Math.min(rows, 30) - reservedLines);
    // 每个服务器占用 1 行（标题）+ 1 行（错误信息或统计）+ 1 行（间隔）
    return Math.max(1, Math.floor(availableLines / 3));
  }, [rows]);

  // 计算标签列宽度：找到最长的服务器名称，加上前缀和图标
  const labelColumnWidth = useMemo(() => {
    if (serverCount === 0) return 0;
    const longestName = Math.max(...statuses.map((s) => s.name.length));
    const contentWidth = longestName + 5; // +2 for prefix "> " or "  ", +3 for icon "✓ "
    const maxAllowed = Math.max(15, Math.floor((columns - 6) * 0.4)); // 容器40%宽度，至少15列
    return Math.min(contentWidth, maxAllowed);
  }, [statuses, serverCount, columns]);

  const safeIndex = useMemo(() => {
    if (serverCount === 0) return 0;
    return Math.max(0, Math.min(selectedIndex, serverCount - 1));
  }, [selectedIndex, serverCount]);

  // 自动滚动确保选中项可见
  React.useEffect(() => {
    if (safeIndex < scrollOffset) {
      setScrollOffset(safeIndex);
    } else if (safeIndex >= scrollOffset + maxVisible) {
      setScrollOffset(safeIndex - maxVisible + 1);
    }
  }, [safeIndex, scrollOffset, maxVisible]);

  const visibleServers = useMemo(() => {
    return statuses.slice(scrollOffset, scrollOffset + maxVisible);
  }, [statuses, scrollOffset, maxVisible]);

  useInput((input, key) => {
    if (key.escape || (key.ctrl && (input === "c" || input === "C"))) {
      onCancel();
      return;
    }
    if (serverCount === 0) {
      return;
    }
    const server = statuses[safeIndex];
    if (pendingRemove && input.toLowerCase() !== "x") {
      setPendingRemove(null);
    }
    if (
      (input === " " || input.toLowerCase() === "e") &&
      server &&
      onSetEnabled &&
      server.enabled !== undefined &&
      server.source !== "plugin" &&
      !actionRunning
    ) {
      runAction(() => onSetEnabled(server.name, !server.enabled));
      return;
    }
    if (
      input.toLowerCase() === "x" &&
      server &&
      onRemove &&
      server.source !== "plugin" &&
      !actionRunning
    ) {
      if (pendingRemove === server.name) {
        setPendingRemove(null);
        runAction(() => onRemove(server.name));
      } else {
        setPendingRemove(server.name);
        setNotice(`Press x again to remove ${server.name}`);
      }
      return;
    }
    if (
      input.toLowerCase() === "o" &&
      server &&
      onLogin &&
      server.auth === "oauth" &&
      !actionRunning
    ) {
      runAction(() => onLogin(server.name));
      return;
    }
    if (key.upArrow) {
      onSelect(Math.max(0, selectedIndex - 1));
      return;
    }
    if (key.downArrow) {
      onSelect(Math.min(serverCount - 1, selectedIndex + 1));
      return;
    }
    if (key.pageUp) {
      onSelect(Math.max(0, selectedIndex - maxVisible));
      return;
    }
    if (key.pageDown) {
      onSelect(Math.min(serverCount - 1, selectedIndex + maxVisible));
      return;
    }
    if (key.home) {
      onSelect(0);
      return;
    }
    if (key.end) {
      onSelect(serverCount - 1);
    }
    // Enter 键进入详情
    if (key.return) {
      onEnter();
      return;
    }
  });

  const readyCount = statuses.filter((s) => s.status === "ready").length;
  const startingCount = statuses.filter((s) => s.status === "starting").length;
  const stoppedCount = statuses.filter((s) => s.status === "stopped").length;
  const reconnectingCount = statuses.filter((s) => s.status === "reconnecting").length;
  const failedCount = statuses.filter((s) => s.status === "failed").length;

  return (
    <Box
      flexDirection="column"
      width={Math.max(20, columns - 6)}
      height={Math.max(5, Math.min(rows - 1, 30))}
      overflow="hidden"
      paddingX={1}
      marginTop={1}
    >
      <Box flexDirection="column" borderStyle="round" borderDimColor flexGrow={1} overflow="hidden">
        {/* Header row */}
        <Box paddingX={1} gap={1}>
          <Text bold color={accentColor()}>
            Manage MCP servers
          </Text>
          <Box gap={1}>
            <Text dimColor>(</Text>
            <Text color="green">{readyCount} ready,</Text>
            <Text color="yellow">{startingCount} starting,</Text>
            {stoppedCount > 0 && <Text dimColor>{stoppedCount} idle,</Text>}
            {reconnectingCount > 0 && <Text color="#ff9900">{reconnectingCount} reconnecting,</Text>}
            <Text color="red">{failedCount} failed</Text>
            <Text dimColor>)</Text>
          </Box>
        </Box>
        {/* Items list */}
        <Box
          borderTop={true}
          borderBottom={true}
          borderLeft={false}
          borderRight={false}
          borderStyle="round"
          borderDimColor
          flexDirection="column"
          flexGrow={1}
          paddingX={1}
          overflow="hidden"
        >
          {visibleServers.map((status, i) => {
            const actualIndex = scrollOffset + i;
            const isSelected = actualIndex === safeIndex;

            return (
              <ServerRow
                key={`server-${status.name}`}
                status={status}
                selected={isSelected}
                labelColumnWidth={labelColumnWidth}
              />
            );
          })}
          {scrollOffset > 0 || scrollOffset + maxVisible < serverCount ? (
            <Box marginTop={1}>
              {scrollOffset > 0 ? <Text dimColor>… {scrollOffset} servers above. </Text> : null}
              {scrollOffset + maxVisible < serverCount ? (
                <Text dimColor>… {serverCount - scrollOffset - maxVisible} servers below.</Text>
              ) : null}
            </Box>
          ) : null}
        </Box>
        {/* Footer */}
        <Box paddingX={1} flexDirection="column">
          {notice ? (
            <Text color="yellow" wrap="wrap">
              {notice}
            </Text>
          ) : null}
          <Text dimColor>
            ↑/↓ navigate · Enter view details · e/space enable|disable · x remove · o login · Esc close
          </Text>
        </Box>
      </Box>
    </Box>
  );
}

function ServerRow({
  status,
  selected,
  labelColumnWidth,
}: {
  status: McpServerStatus;
  selected: boolean;
  labelColumnWidth: number;
}): React.ReactElement {
  const disabled = status.enabled === false;
  const icon = disabled
    ? "◌"
    : status.status === "ready"
      ? "✓"
      : status.status === "failed"
        ? "✗"
        : status.status === "reconnecting"
          ? "↻"
          : status.status === "stopped"
            ? "○"
            : "●";
  const color = disabled
    ? "gray"
    : status.status === "ready"
      ? "green"
      : status.status === "failed"
        ? "red"
        : status.status === "reconnecting"
          ? "#ff9900"
          : status.status === "stopped"
            ? "gray"
            : "yellow";

  // 加载动画：循环显示 (空) → . → .. → ... → (空) → ...
  const [dots, setDots] = React.useState(0);
  React.useEffect(() => {
    if (status.status !== "starting" && status.status !== "reconnecting") return;
    const interval = setInterval(() => {
      setDots((d) => (d + 1) % 4);
    }, 500);
    return () => clearInterval(interval);
  }, [status.status]);

  const stateDetail = disabled
    ? "Disabled"
    : status.status === "ready"
      ? `Ready (${status.toolCount} tools, ${status.promptCount} prompts, ${status.resourceCount} resources)`
      : status.status === "failed"
        ? `Failed`
        : status.status === "reconnecting"
          ? `Reconnecting${dots > 0 ? ".".repeat(dots) : "   "}`
          : status.status === "stopped"
            ? "Idle — connects while a turn runs"
            : "Starting" + (dots > 0 ? ".".repeat(dots) : "   ");
  const detail = status.source
    ? `${stateDetail} · ${status.transport ?? ""}${status.transport ? " · " : ""}${status.source}`
    : stateDetail;

  return (
    <Box flexDirection="column" marginBottom={1}>
      {/* Server row */}
      <Box gap={2}>
        <Box width={labelColumnWidth} flexShrink={0}>
          <Text color={selected ? accentColor() : undefined}>
            {selected ? "> " : "  "}
            <Text color={color}>{icon} </Text>
            <Text bold>{status.name}</Text>
          </Text>
        </Box>
        <Box flexGrow={1}>
          <Text dimColor>{detail}</Text>
        </Box>
      </Box>

      {/* Error message for failed or reconnecting servers */}
      {(status.status === "failed" || status.status === "reconnecting") && status.error ? (
        <ErrorRow error={status.error} />
      ) : null}
      {/* Meaningful idle notes (deferral / startup timeout), not the generic "not connected" */}
      {status.status === "stopped" && informativeIdleNote(status.error) ? (
        <Box marginLeft={4}>
          <Text dimColor wrap="truncate-end">
            {informativeIdleNote(status.error)}
          </Text>
        </Box>
      ) : null}
    </Box>
  );
}

// ==================== 服务器详情视图 ====================
type DetailItem = {
  type: "action" | "tool" | "prompt" | "resource";
  name: string;
  requiredArgs?: string[];
};

function ServerDetailView({
  server,
  onBack,
  onCancel,
  onReconnect,
  onDescribe,
  onInvokePrompt,
  onReadResource,
  onInsertText,
  rows,
  columns,
}: {
  server: McpServerStatus;
  onBack: () => void;
  onCancel: () => void;
  onReconnect: (name: string) => void;
  onDescribe?: (name: string) => Promise<McpDescribeDetail>;
  onInvokePrompt?: (
    name: string,
    prompt: string,
    args: Record<string, string>
  ) => Promise<{ ok: boolean; text: string; error?: string }>;
  onReadResource?: (
    name: string,
    uri: string
  ) => Promise<{ ok: boolean; text: string; error?: string }>;
  onInsertText?: (text: string) => void;
  rows: number;
  columns: number;
}): React.ReactElement {
  const [activeIndex, setActiveIndex] = React.useState(0);
  const [describe, setDescribe] = React.useState<McpDescribeDetail | null>(null);
  const [notice, setNotice] = React.useState<string | null>(null);
  const [busy, setBusy] = React.useState(false);
  // Lazy backends park servers in "stopped"; probing is how you connect them.
  const hasReconnect = server.status === "failed" || server.status === "stopped";
  const canScroll = server.status === "ready";

  React.useEffect(() => {
    if (server.status !== "ready" || !onDescribe) {
      return;
    }
    let cancelled = false;
    onDescribe(server.name)
      .then((result) => {
        if (cancelled) return;
        setDescribe(result);
        if (!result.ok && result.error) {
          setNotice(result.error);
        }
      })
      .catch((error: unknown) => {
        if (!cancelled) {
          setNotice(error instanceof Error ? error.message : String(error));
        }
      });
    return () => {
      cancelled = true;
    };
  }, [server.name, server.status, onDescribe]);

  // 合并所有 items（tools, prompts, resources）+ Reconnect/Connect 选项
  const allItems = useMemo(() => {
    const items: DetailItem[] = [];
    if (hasReconnect) {
      items.push({ type: "action", name: server.status === "stopped" ? "Connect" : "Reconnect" });
    }
    server.tools.forEach((tool) => items.push({ type: "tool", name: tool }));
    if (describe) {
      describe.prompts.forEach((prompt) =>
        items.push({
          type: "prompt",
          name: prompt.name,
          requiredArgs: prompt.arguments
            .filter((argument) => argument.required)
            .map((argument) => argument.name),
        })
      );
      describe.resources.forEach((resource) =>
        items.push({ type: "resource", name: resource.uri })
      );
    } else {
      server.prompts.forEach((prompt) => items.push({ type: "prompt", name: prompt }));
      server.resources.forEach((resource) => items.push({ type: "resource", name: resource }));
    }
    return items;
  }, [server, hasReconnect, describe]);

  const activate = useCallback(async () => {
    const item = allItems[activeIndex];
    if (!item || busy) {
      return;
    }
    if (item.type === "action") {
      onReconnect(server.name);
      onBack();
      return;
    }
    if (
      item.type === "prompt" &&
      onInvokePrompt &&
      onInsertText
    ) {
      if ((item.requiredArgs?.length ?? 0) > 0) {
        setNotice(
          `Arguments required: ${item.requiredArgs!.join(", ")} — ` +
            `/mcp prompt ${server.name} ${item.name} ${item.requiredArgs![0]}=…`
        );
        return;
      }
      setBusy(true);
      try {
        const rendered = await onInvokePrompt(server.name, item.name, {});
        if (!rendered.ok) {
          setNotice(rendered.error ?? `Prompt ${item.name} failed`);
          return;
        }
        if (!rendered.text.trim()) {
          setNotice(`Prompt ${item.name} returned no messages.`);
          return;
        }
        onInsertText(rendered.text);
        onBack();
      } catch (error) {
        setNotice(error instanceof Error ? error.message : String(error));
      } finally {
        setBusy(false);
      }
      return;
    }
    if (item.type === "resource" && onReadResource && onInsertText) {
      setBusy(true);
      try {
        const rendered = await onReadResource(server.name, item.name);
        if (!rendered.ok) {
          setNotice(rendered.error ?? `Resource ${item.name} failed`);
          return;
        }
        if (!rendered.text.trim()) {
          setNotice(`Resource ${item.name} is empty.`);
          return;
        }
        onInsertText(rendered.text);
        onBack();
      } catch (error) {
        setNotice(error instanceof Error ? error.message : String(error));
      } finally {
        setBusy(false);
      }
      return;
    }
    onBack();
  }, [
    allItems,
    activeIndex,
    busy,
    onReconnect,
    onBack,
    server.name,
    onInvokePrompt,
    onReadResource,
    onInsertText,
  ]);

  const totalItems = allItems.length;

  const maxVisible = useMemo(() => {
    const reservedLines = 12; // header + title + stats + error + footer + borders
    const availableLines = Math.max(0, Math.min(rows, 30) - reservedLines);
    return Math.max(1, availableLines);
  }, [rows]);

  const visibleStartRef = React.useRef(0);

  const visibleStart = useMemo(() => {
    if (totalItems === 0) return 0;
    const currentStart = visibleStartRef.current;
    let newStart = currentStart;
    if (activeIndex < currentStart) {
      newStart = activeIndex;
    } else if (activeIndex >= currentStart + maxVisible) {
      newStart = activeIndex - maxVisible + 1;
    }
    newStart = Math.max(0, Math.min(newStart, Math.max(0, totalItems - maxVisible)));
    visibleStartRef.current = newStart;
    return newStart;
  }, [activeIndex, maxVisible, totalItems]);

  const visibleItems = allItems.slice(visibleStart, visibleStart + maxVisible);

  useInput((input, key) => {
    if (key.ctrl && (input === "c" || input === "C")) {
      onCancel();
      return;
    }
    if (key.escape) {
      onBack();
      return;
    }
    if (key.return || input === " ") {
      void activate();
      return;
    }
    if (!canScroll && !hasReconnect) return;
    if (key.upArrow) {
      setActiveIndex((prev) => Math.max(0, prev - 1));
      return;
    }
    if (key.downArrow) {
      setActiveIndex((prev) => Math.min(totalItems - 1, prev + 1));
      return;
    }
    if (key.pageUp && canScroll) {
      setActiveIndex((prev) => Math.max(0, prev - maxVisible));
      return;
    }
    if (key.pageDown && canScroll) {
      setActiveIndex((prev) => Math.min(totalItems - 1, prev + maxVisible));
      return;
    }
    if (key.home && canScroll) {
      setActiveIndex(0);
      return;
    }
    if (key.end && canScroll) {
      setActiveIndex(totalItems - 1);
    }
  });

  const statusIcon =
    server.status === "ready"
      ? "✓"
      : server.status === "failed"
        ? "✗"
        : server.status === "reconnecting"
          ? "↻"
          : server.status === "stopped"
            ? "○"
            : "●";
  const statusColor =
    server.status === "ready"
      ? "green"
      : server.status === "failed"
        ? "red"
        : server.status === "reconnecting"
          ? "#ff9900"
          : server.status === "stopped"
            ? "gray"
            : "yellow";

  return (
    <Box
      flexDirection="column"
      width={Math.max(20, columns - 6)}
      height={Math.max(5, Math.min(rows - 1, 30))}
      overflow="hidden"
      paddingX={1}
      marginTop={1}
    >
      <Box flexDirection="column" borderStyle="round" borderDimColor flexGrow={1} overflow="hidden">
        {/* Header row */}
        <Box paddingX={1} gap={1}>
          <Text color={statusColor}>{statusIcon} </Text>
          <Text bold color={accentColor()} wrap="truncate-end">
            {server.name}
          </Text>
          <Text dimColor>— {server.status === "ready" ? "Details" : "Status"}</Text>
        </Box>
        {/* Server info */}
        <Box paddingX={1} marginLeft={3} flexDirection="column">
          <Text wrap="truncate-end">
            {server.status === "ready"
              ? `${server.toolCount} tools, ${server.promptCount} prompts, ${server.resourceCount} resources`
              : server.status === "stopped"
                ? "Idle — connects while a turn runs"
                : `Status: ${server.status}`}
          </Text>
          {server.status === "stopped" ? (
            <Text dimColor wrap="truncate-end">
              Select Connect to test the handshake.
            </Text>
          ) : null}
          {server.status === "stopped" && informativeIdleNote(server.error) ? (
            <Text dimColor wrap="truncate-end">
              {informativeIdleNote(server.error)}
            </Text>
          ) : null}
        </Box>
        {/* Error for failed/reconnecting */}
        {server.error && (server.status === "failed" || server.status === "reconnecting") ? (
          <Box paddingX={1} marginLeft={3}>
            <ErrorRow error={server.error} />
          </Box>
        ) : null}
        {/* Items list */}
        <Box
          borderTop={true}
          borderBottom={true}
          borderLeft={false}
          borderRight={false}
          borderStyle="round"
          borderDimColor
          flexDirection="column"
          flexGrow={1}
          paddingX={1}
          overflow="hidden"
        >
          {visibleStart > 0 ? (
            <Box>
              <Text dimColor>▲</Text>
            </Box>
          ) : (
            <Text> </Text>
          )}
          <Box paddingX={1} flexDirection="column">
            {visibleItems.length === 0 ? (
              <Box paddingY={1}>
                <Text dimColor>No items available</Text>
              </Box>
            ) : (
              visibleItems.map((item, idx) => {
                const actualIndex = visibleStart + idx;
                const isSelected = actualIndex === activeIndex;
                return <ItemRow key={`${item.type}-${item.name}-${actualIndex}`} item={item} selected={isSelected} />;
              })
            )}
          </Box>
          {visibleStart > 0 || visibleStart + maxVisible < totalItems ? (
            <Box marginTop={1} gap={1}>
              {totalItems - visibleStart - maxVisible > 0 ? <Text dimColor>▼</Text> : <Text> </Text>}
              {visibleStart > 0 ? <Text dimColor>… {visibleStart} items above. </Text> : null}
              {totalItems - visibleStart - maxVisible > 0 ? (
                <Text dimColor>… {totalItems - visibleStart - maxVisible} items below.</Text>
              ) : null}
            </Box>
          ) : null}
        </Box>
        {/* Notice / loading */}
        {busy || notice || (canScroll && onDescribe && !describe) ? (
          <Box paddingX={1} flexDirection="column">
            {busy ? <Text color="#ff9900">Loading…</Text> : null}
            {!busy && notice ? (
              <Text color="#ff9900" wrap="truncate-end">
                {notice}
              </Text>
            ) : null}
            {!busy && !notice && canScroll && onDescribe && !describe ? (
              <Text dimColor>Loading prompts &amp; resources…</Text>
            ) : null}
          </Box>
        ) : null}
        {/* Footer */}
        <Box paddingX={1}>
          <Text dimColor>
            {hasReconnect
              ? `Enter to ${server.status === "stopped" ? "connect" : "reconnect"} · Esc back · Ctrl+C close`
              : canScroll
                ? "↑/↓ scroll · Enter use prompt / read resource · Esc back · Ctrl+C close"
                : "Space/Enter back · Esc back · Ctrl+C close"}
          </Text>
        </Box>
      </Box>
    </Box>
  );
}

function ItemRow({ item, selected }: { item: { type: string; name: string }; selected: boolean }): React.ReactElement {
  const isAction = item.type === "action";
  const icon = isAction ? "↻" : item.type === "tool" ? "🔧" : item.type === "prompt" ? "📝" : "📦";
  const color = isAction && selected ? "#ff9900" : selected ? accentColor() : undefined;

  return (
    <Box height={1} flexDirection="row">
      <Text color={selected ? accentColor() : undefined}>{selected ? "> " : "  "}</Text>
      <Text dimColor>{icon} </Text>
      <Text color={color} dimColor={!selected} bold={isAction} wrap="truncate-end">
        {isAction ? `[${item.name}]` : item.name}
      </Text>
    </Box>
  );
}

function ErrorRow({ error }: { error: string }): React.ReactElement {
  // 将错误消息按行分割，每行单独显示
  const lines = error.split("\n").filter((line) => line.trim().length > 0);

  return (
    <Box
      flexDirection="column"
      marginLeft={4}
      marginTop={0}
      marginBottom={0}
      borderStyle="round"
      borderColor="red"
      borderDimColor
    >
      {lines.map((line, index) => (
        <Box key={index}>
          <Text color="red" dimColor>
            {line}
          </Text>
        </Box>
      ))}
    </Box>
  );
}
