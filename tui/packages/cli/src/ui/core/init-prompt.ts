import * as fs from "fs";
import * as path from "path";

/**
 * `/init` support (Claude Code parity).
 *
 * The kernel reads AGENTS.md, DEEPCODE.md and CLAUDE.md as project memory,
 * with AGENTS.md highest precedence. `/init` therefore updates the memory
 * file the project already uses — including a pre-existing CLAUDE.md — and
 * only creates a new AGENTS.md when the repository has none. The model is
 * told to update rather than overwrite so a hand-written file is never
 * replaced by a generated template.
 */
export const INIT_MEMORY_CANDIDATES = [
  "AGENTS.md",
  "DEEPCODE.md",
  "CLAUDE.md",
  path.join(".claude", "CLAUDE.md"),
] as const;

export const INIT_MEMORY_DEFAULT = "AGENTS.md";

export type InitMemoryTarget = {
  /** Absolute path the model should read and write. */
  path: string;
  /** True when the file already exists and must be updated in place. */
  exists: boolean;
};

export function findInitMemoryTarget(projectRoot: string): InitMemoryTarget {
  for (const relative of INIT_MEMORY_CANDIDATES) {
    const candidate = path.join(projectRoot, relative);
    try {
      if (fs.statSync(candidate).isFile()) {
        return { path: candidate, exists: true };
      }
    } catch {
      // Missing or unreadable: try the next candidate.
    }
  }
  return { path: path.join(projectRoot, INIT_MEMORY_DEFAULT), exists: false };
}

export function buildInitPrompt(projectRoot: string): string {
  const target = findInitMemoryTarget(projectRoot);
  const action = target.exists
    ? "Read it first and update it in place: keep the user's existing sections and wording, and add or correct only what is missing or stale. Do not replace the file with a generated template."
    : "Create it.";

  return [
    "Initialize this project's agent instructions.",
    "",
    `Target file: ${target.path}`,
    "",
    action,
    "",
    "Inspect the repository before writing: the README, package manifests, build/test/lint configuration, and the top-level source layout. Document only what a future coding agent cannot infer quickly: the exact build, test and lint commands; the main modules and how they fit together; repository-specific conventions; and non-obvious pitfalls. Be concise and specific to this project. Never include secrets, credentials, or generic programming advice.",
  ].join("\n");
}
