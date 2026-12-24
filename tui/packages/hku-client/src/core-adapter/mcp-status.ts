import type { McpServerStatus } from "@deepcode-core-real/index";

/**
 * Translate the app-server's `mcp/list` `runtimeState` into the UI's status.
 *
 * The backend connects MCP servers lazily, so its states do not line up with
 * the UI's eager-connection model:
 *   stopped    — configured; not connected in this process yet
 *   connecting — handshake in flight
 *   connected  — live client attached to a running turn
 *   tested     — one-shot handshake passed; the connection is already closed
 *   failed     — handshake or runtime failure
 *
 * Anything unknown is reported as stopped rather than spinning forever.
 */
export function mapMcpRuntimeState(runtimeState: string): McpServerStatus["status"] {
  switch (runtimeState) {
    case "connected":
    case "tested":
      return "ready";
    case "connecting":
      return "starting";
    case "failed":
      return "failed";
    default:
      return "stopped";
  }
}
