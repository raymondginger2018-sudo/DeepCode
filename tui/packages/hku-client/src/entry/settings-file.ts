import { mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";

/**
 * `--settings <file|json>` (Claude Code parity).
 *
 * A plain path flows through to the settings loader; inline JSON is written
 * to a private temp file so the same loader sees a real file. The temp
 * directory is removed when the run exits.
 */
export function materializeSettingsArg(value: string | undefined): {
  file?: string;
  cleanup: () => void;
} {
  if (!value) return { cleanup: () => undefined };
  if (!value.trim().startsWith("{")) return { file: value, cleanup: () => undefined };
  try {
    JSON.parse(value);
  } catch (error) {
    throw new Error(
      `--settings JSON is invalid: ${error instanceof Error ? error.message : String(error)}`,
    );
  }
  const dir = mkdtempSync(join(tmpdir(), "deepcode-settings-"));
  const file = join(dir, "settings.json");
  writeFileSync(file, value, "utf8");
  return {
    file,
    cleanup: () => {
      try {
        rmSync(dir, { recursive: true, force: true });
      } catch {
        // Best effort: the OS cleans the temp directory eventually.
      }
    },
  };
}
