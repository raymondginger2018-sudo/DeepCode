/** Minimal wire types for the HKUDS app-server (protocol 1.0). */

export type JsonRpcRequest = {
  jsonrpc: "2.0";
  id: number;
  method: string;
  params?: unknown;
};

export type JsonRpcResponse = {
  jsonrpc: "2.0";
  id: number;
  result?: unknown;
  error?: { code: number; message: string; data?: unknown };
};

export type JsonRpcNotification = {
  jsonrpc: "2.0";
  method: string;
  params?: unknown;
};

export type InitializeResult = {
  protocolVersion: string;
  serverInfo?: { name: string; version: string };
  serviceInfo?: {
    instanceId?: string;
    schemaVersion?: number;
    transport?: string;
    shutdownScope?: string;
    frontendBuildId?: string | null;
  };
  capabilities?: {
    methods?: string[];
    eventReplay?: boolean;
    liveEvents?: boolean;
    maxMessageBytes?: number;
    requestTimeouts?: {
      defaultSeconds?: number;
      methodSeconds?: Record<string, number>;
    };
  };
};

export type Project = {
  id: string;
  canonicalPath: string;
  displayName: string;
  trustState: "trusted" | "untrusted" | string;
};

export type Thread = {
  id: string;
  projectId: string;
  title: string;
  mode: string;
  status: string;
  model: string | null;
  connectionId: string | null;
  reasoningEffort: string | null;
  contextWindow: number | null;
  workspacePath: string;
  createdAt: string;
  updatedAt: string;
};

export type Turn = {
  id: string;
  threadId: string;
  ordinal: number;
  prompt: string;
  status: "queued" | "running" | "waiting_approval" | "completed" | "failed" | "interrupted";
  stopReason: string | null;
  errorMessage: string | null;
  startedAt: string | null;
  completedAt: string | null;
};

export type ItemKind =
  | "user_message"
  | "assistant_message"
  | "reasoning_summary"
  | "plan"
  | "tool_call"
  | "command_execution"
  | "file_change"
  | "diff"
  | "test_result"
  | "approval_request"
  | "workflow_stage"
  | "artifact"
  | "error"
  | "completion";

export type Item = {
  id: string;
  threadId: string;
  turnId: string;
  ordinal: number;
  kind: ItemKind;
  status: "pending" | "in_progress" | "completed" | "failed" | "declined";
  summary: string;
  payload: Record<string, unknown>;
  createdAt: string;
  updatedAt: string;
};

export type ApprovalDecision = "approved_once" | "approved_session" | "denied";

export type Approval = {
  id: string;
  threadId: string;
  turnId: string;
  itemId: string;
  category: string;
  status: string;
  request: {
    toolName: string;
    arguments: Record<string, unknown>;
    reason?: string | null;
    sessionScope?: unknown;
  };
};

export type ItemDelta = {
  threadId: string;
  turnId: string;
  itemId: string;
  channel: "text" | "summary" | "provider_trace";
  offset: number;
  nextOffset: number;
  delta: string;
};

export type EventPayload = {
  eventId: string;
  sequence: number;
  type: string;
  threadId: string;
  turnId: string | null;
  itemId: string | null;
  timestamp: string;
  payload: Record<string, unknown>;
};

export type TurnSnapshot = {
  turn: Turn;
  items: Item[];
  approvals: Approval[];
};
