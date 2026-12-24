import type { SandboxStatusInfo } from "@vegamo/deepcode-core";

/** One-word state shown on the prompt's mode row. */
export function sandboxStatusLabel(status: SandboxStatusInfo | null): string {
  if (!status) return "unknown";
  switch (status.state) {
    case "ok":
      return `on (${status.backend})`;
    case "limited":
      return `limited (${status.backend})`;
    case "degraded":
      return "degraded";
    case "off":
      return "off";
    default:
      return status.state;
  }
}

/** Color of the sandbox status on the mode row: green only when fully fenced. */
export function sandboxStatusColor(
  status: SandboxStatusInfo | null
): "green" | "yellow" | "red" | undefined {
  if (!status) return undefined;
  switch (status.state) {
    case "ok":
      return "green";
    case "limited":
      return "yellow";
    case "degraded":
      return "red";
    default:
      return undefined;
  }
}
