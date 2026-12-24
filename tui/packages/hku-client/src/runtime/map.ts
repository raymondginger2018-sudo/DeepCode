import { tmpdir } from "node:os";
import path from "node:path";

import type {
  AskPermissionRequest,
  AskPermissionScope,
} from "@deepcode-core-real/common/permissions";
import type { SessionEntry, SessionStatus, SessionMessage } from "@deepcode-core-real/session";

import type { Approval, Item, Thread, Turn } from "./protocol";

type ToolPayload = {
  callId?: string;
  name?: string;
  detail?: string;
  activity?: { kind?: string; label?: string; subject?: string } | null;
  isError?: boolean;
  resultPreview?: string;
};

function payloadOf(item: Item): Record<string, unknown> {
  return item.payload ?? {};
}

function textOf(value: unknown): string {
  return typeof value === "string" ? value : "";
}

/** Assistant/reasoning items stream; only the terminal snapshot becomes a message. */
export function isStreamingItem(item: Item): boolean {
  if (item.kind !== "assistant_message" && item.kind !== "reasoning_summary") return false;
  if (item.status === "completed" || item.status === "failed" || item.status === "declined") {
    return false;
  }
  const payload = payloadOf(item);
  return payload["streaming"] !== false;
}

export function isTerminalItem(item: Item): boolean {
  return item.status === "completed" || item.status === "failed" || item.status === "declined";
}

function baseMessage(item: Item, role: SessionMessage["role"], content: string): SessionMessage {
  return {
    id: item.id,
    sessionId: item.threadId,
    role,
    content,
    contentParams: null,
    messageParams: null,
    compacted: false,
    visible: true,
    createTime: item.createdAt,
    updateTime: item.updatedAt,
  };
}

function toolMessage(item: Item, payload: ToolPayload, name: string): SessionMessage {
  const params = payload.detail || payload.activity?.subject || payload.activity?.label || "";
  const message = baseMessage(item, "tool", JSON.stringify({ name, ok: payload.isError !== true, metadata: {} }));
  message.meta = {
    function: { name, arguments: params },
    paramsMd: params,
    resultMd: payload.resultPreview ?? "",
  };
  return message;
}

/** Map one terminal wire item to the UI's whole-message model, or null. */
export function itemToMessage(item: Item): SessionMessage | null {
  const payload = payloadOf(item);

  switch (item.kind) {
    case "user_message": {
      const text = textOf(payload["text"]);
      const imageUrls = Array.isArray(payload["imageUrls"])
        ? (payload["imageUrls"] as unknown[])
            .map((url) => String(url))
            .filter((url) => url.length > 0)
        : [];
      const message = baseMessage(item, "user", text);
      message.meta = {
        userPrompt: imageUrls.length > 0 ? { text, imageUrls } : { text },
      };
      return message;
    }
    case "assistant_message": {
      if (isStreamingItem(item)) return null;
      return baseMessage(item, "assistant", textOf(payload["text"]));
    }
    case "reasoning_summary": {
      if (isStreamingItem(item)) return null;
      const summary = textOf(payload["summaryText"]);
      const trace = textOf(payload["traceText"]);
      const message = baseMessage(item, "assistant", summary || trace);
      message.meta = { asThinking: true, reasoningSummary: summary || trace };
      return message;
    }
    case "tool_call":
      return toolMessage(item, payload as ToolPayload, textOf((payload as ToolPayload).name) || "Tool");
    case "command_execution": {
      const tool = payload as ToolPayload;
      return toolMessage(item, tool, tool.activity?.label || tool.name || "Bash");
    }
    case "file_change": {
      const tool = payload as ToolPayload;
      return toolMessage(item, tool, tool.activity?.label || tool.name || "Edit");
    }
    case "test_result": {
      const command = Array.isArray(payload["command"]) ? payload["command"].join(" ") : "";
      const ok = payload["exitCode"] === 0 && payload["timedOut"] !== true;
      const message = baseMessage(item, "tool", JSON.stringify({ name: "Bash", ok, metadata: {} }));
      message.meta = {
        function: { name: "Bash", arguments: command },
        paramsMd: command,
        resultMd: textOf(payload["stdout"]) || textOf(payload["stderr"]),
      };
      return message;
    }
    case "error":
      return baseMessage(item, "assistant", textOf(payload["message"]));
    default:
      return null;
  }
}

/** Resolve the tool argument the kernel names a path under. */
function permissionPath(args: Record<string, unknown>): string {
  for (const key of ["file_path", "notebook_path", "path"]) {
    const value = args[key];
    if (typeof value === "string" && value) return value;
  }
  return "";
}

function classifyPathScope(
  filePath: string,
  projectRoot: string,
  kind: "read" | "write",
): AskPermissionScope {
  const resolved = path.resolve(projectRoot, filePath);
  const root = path.resolve(projectRoot);
  const tmp = path.resolve(tmpdir());
  const inRoot = resolved === root || resolved.startsWith(root + path.sep);
  const inTmp = resolved.startsWith(tmp + path.sep);
  if (kind === "read") {
    return inRoot ? "read-in-cwd" : inTmp ? "read-in-tmp" : "read-out-cwd";
  }
  return inRoot ? "write-in-cwd" : inTmp ? "write-in-tmp" : "write-out-cwd";
}

// The kernel's shell tool names (``core/harness/permissions.py`` includes the
// bare names plus common wrapped suffixes such as ``mcp_shell_exec``).
const SHELL_TOOL_NAMES = ["bash", "exec", "execute_bash", "execute_commands"];
// Tools whose work is network access, matching the core permission helper's
// own WebSearch classification. A broader set stays "unknown" rather than
// pretending a side effect the kernel did not report.
const NETWORK_TOOL_NAMES = new Set(["web_fetch", "web_search", "fetch", "webfetch", "websearch"]);

export function isShellTool(toolName: string): boolean {
  const lower = toolName.toLowerCase();
  return SHELL_TOOL_NAMES.includes(lower) || SHELL_TOOL_NAMES.some((name) => lower.endsWith(`_${name}`));
}

export function isNetworkTool(toolName: string): boolean {
  return NETWORK_TOOL_NAMES.has(toolName.toLowerCase());
}

/**
 * Infer the lessweb permission scopes for one kernel approval. The kernel only
 * reports the tool name and arguments, so this mirrors the file-tool rules from
 * the real permission helper. Shell, MCP and network tools are named directly
 * so the prompt can offer "allow during this session" / "always allow" for
 * them; the kernel persists those choices as scope-key or whole-tool rules.
 */
export function inferApprovalScopes(
  toolName: string,
  args: Record<string, unknown>,
  projectRoot?: string,
): AskPermissionScope[] {
  const lower = toolName.toLowerCase();
  if (isShellTool(toolName)) return ["bash"];
  // The kernel names MCP tools ``mcp_<server>_<tool>``; the double-underscore
  // form is the MCP convention other clients use.
  if (lower.startsWith("mcp_")) return ["mcp"];
  if (isNetworkTool(toolName)) return ["network"];
  if (!projectRoot) return ["unknown"];
  if (lower === "read" || lower === "write" || lower === "edit" || lower === "notebook_edit") {
    const filePath = permissionPath(args);
    if (!filePath) return ["unknown"];
    return [classifyPathScope(filePath, projectRoot, lower === "read" ? "read" : "write")];
  }
  return ["unknown"];
}

/** What the kernel recorded that "always allow" covers, when it did. */
function scopeLabelOf(sessionScope: unknown): string | undefined {
  if (!sessionScope || typeof sessionScope !== "object") return undefined;
  const target = (sessionScope as { target?: unknown }).target;
  return typeof target === "string" && target.trim() ? target.trim() : undefined;
}

/**
 * The shell scope keys the kernel recorded for an approval (``cmd:…`` /
 * ``cmd=…``). Persisted as-is: the kernel matches them literally and only
 * covers a call when every key in the command line was granted.
 */
export function shellScopeKeys(sessionScope: unknown): string[] {
  if (!sessionScope || typeof sessionScope !== "object") return [];
  const keys = (sessionScope as { keys?: unknown }).keys;
  if (!Array.isArray(keys)) return [];
  return keys.filter(
    (key): key is string =>
      typeof key === "string" && (key.startsWith("cmd:") || key.startsWith("cmd=")),
  );
}

/** Approval view → the UI's permission request shape. */
export function approvalToRequest(approval: Approval, projectRoot?: string): AskPermissionRequest {
  const request = approval.request;
  const args = request.arguments ?? {};
  const command =
    typeof args["command"] === "string"
      ? (args["command"] as string)
      : Object.keys(args).length > 0
        ? JSON.stringify(args)
        : request.toolName;
  return {
    toolCallId: approval.id,
    scopes: inferApprovalScopes(request.toolName, args, projectRoot),
    name: request.toolName,
    command,
    description: request.reason ?? approval.category,
    scopeLabel: scopeLabelOf(request.sessionScope),
  };
}

/** PermissionPrompt result → the wire decision for one approval. */
export function decisionForApproval(
  approval: Approval,
  result: {
    permissions: Array<{ toolCallId: string; permission: "allow" | "deny" }>;
    sessionAllows: string[];
    alwaysAllows: string[];
  },
  projectRoot?: string,
): "approved_once" | "approved_session" | "denied" {
  const reply = result.permissions.find((entry) => entry.toolCallId === approval.id);
  if (reply?.permission === "deny") return "denied";
  const scopes = inferApprovalScopes(
    approval.request.toolName,
    approval.request.arguments ?? {},
    projectRoot,
  );
  const sessionWide = new Set([...result.sessionAllows, ...result.alwaysAllows]);
  return scopes.some((scope) => scope !== "unknown" && sessionWide.has(scope))
    ? "approved_session"
    : "approved_once";
}

/** Thread + latest turn + pending approvals → the UI's session row. */
export function entryFrom(
  thread: Thread,
  turns: Turn[],
  approvals: Approval[],
): SessionEntry {
  const latest = [...turns].sort((a, b) => a.ordinal - b.ordinal).at(-1) ?? null;
  let status: SessionStatus = "pending";
  if (approvals.length > 0) {
    status = "ask_permission";
  } else if (thread.status === "running") {
    status = "processing";
  } else if (thread.status === "waiting") {
    status = "waiting_for_user";
  } else if (thread.status === "failed") {
    status = "failed";
  } else if (latest?.status === "interrupted") {
    status = "interrupted";
  } else if (latest?.status === "completed") {
    status = "completed";
  }

  return {
    id: thread.id,
    summary: thread.title || null,
    assistantReply: null,
    assistantThinking: null,
    assistantRefusal: null,
    toolCalls: null,
    status,
    failReason: latest?.errorMessage ?? null,
    usage: null,
    usagePerModel: null,
    activeTokens: 0,
    createTime: thread.createdAt,
    updateTime: thread.updatedAt,
    processes: null,
    askPermissions: approvals.map((approval) => approvalToRequest(approval)),
  };
}
