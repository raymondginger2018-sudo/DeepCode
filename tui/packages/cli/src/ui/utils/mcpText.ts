/** Plain-text renderings of MCP prompt/resource payloads for the prompt draft. */

type PromptMessage = { role: string; content: Record<string, unknown> };

function contentText(content: Record<string, unknown>): string {
  if (typeof content["text"] === "string") {
    return content["text"];
  }
  if (typeof content["blob"] === "string") {
    return `[binary ${String(content["mimeType"] ?? "data")} · ${content["blob"].length} base64 chars]`;
  }
  if (typeof content["json"] === "string") {
    return content["json"];
  }
  return JSON.stringify(content);
}

export function renderPromptMessages(
  messages: PromptMessage[],
  description?: string
): string {
  const body = messages
    .map((message) => `${message.role.toUpperCase()}:\n${contentText(message.content)}`)
    .join("\n\n");
  return description ? `${description}\n\n${body}` : body;
}

export function renderResourceContents(contents: Array<Record<string, unknown>>): string {
  return contents
    .map((content) => {
      const header =
        typeof content["uri"] === "string"
          ? `${content["uri"]}${typeof content["mimeType"] === "string" ? ` (${content["mimeType"]})` : ""}`
          : undefined;
      const body = contentText(content);
      return header ? `${header}\n${body}` : body;
    })
    .join("\n\n---\n\n");
}
