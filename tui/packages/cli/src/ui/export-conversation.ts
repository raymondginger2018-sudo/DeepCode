import * as fs from "fs";
import * as path from "path";
import type { SessionEntry, SessionMessage } from "@vegamo/deepcode-core";

/**
 * `/export`: serialise the visible conversation to a Markdown file next to
 * the project. Tool chatter and internal summary records stay out — the file
 * mirrors what the user sees in the transcript.
 */

function timestamp(now: Date): string {
  const pad = (value: number): string => String(value).padStart(2, "0");
  return (
    `${now.getFullYear()}${pad(now.getMonth() + 1)}${pad(now.getDate())}-` +
    `${pad(now.getHours())}${pad(now.getMinutes())}${pad(now.getSeconds())}`
  );
}

function safeSegment(value: string): string {
  return value.replace(/[^A-Za-z0-9._-]+/g, "-").replace(/^-+|-+$/g, "") || "session";
}

export function renderConversationMarkdown(input: {
  entry: SessionEntry | null;
  messages: SessionMessage[];
  sessionId: string;
  projectRoot: string;
  now?: Date;
}): string {
  const { entry, messages, sessionId, projectRoot } = input;
  const now = input.now ?? new Date();
  const lines = [
    "# Deep Code conversation",
    "",
    `- Session: ${sessionId}`,
  ];
  if (entry?.summary) {
    lines.push(`- Title: ${entry.summary}`);
  }
  lines.push(
    `- Workspace: ${projectRoot}`,
    `- Exported: ${now.toISOString()}`,
    "",
    "---",
    ""
  );
  for (const message of messages) {
    if (message.visible === false || message.meta?.isSummary === true) {
      continue;
    }
    const content = typeof message.content === "string" ? message.content.trim() : "";
    if (!content) {
      continue;
    }
    lines.push(`## ${message.role}`, "", content, "");
  }
  return lines.join("\n");
}

export function writeConversationExport(input: {
  projectRoot: string;
  sessionId: string;
  entry: SessionEntry | null;
  messages: SessionMessage[];
  now?: Date;
}): string {
  const now = input.now ?? new Date();
  const target = path.join(
    input.projectRoot,
    `deepcode-conversation-${safeSegment(input.sessionId).slice(0, 12)}-${timestamp(now)}.md`
  );
  const text = renderConversationMarkdown({ ...input, now });
  fs.writeFileSync(target, text, "utf8");
  return target;
}
