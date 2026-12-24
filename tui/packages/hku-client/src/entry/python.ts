import { existsSync, readFileSync } from "node:fs";
import { join, resolve } from "node:path";

import type { LaunchSpec } from "../runtime/transport";

export type PythonResolution = {
  command: string;
  argsPrefix: string[];
  source: string;
};

export function resolveRepoRoot(env: NodeJS.ProcessEnv = process.env): string {
  return env["DEEPCODE_REPO"] ? resolve(env["DEEPCODE_REPO"]) : "C:\\deepcode";
}

/**
 * Version declared by the repo's kernel (`core/version.py`), used to decide
 * whether a running service belongs to the current build. Undefined when the
 * file is missing or unreadable, in which case callers skip the version check.
 */
export function readKernelVersion(repoRoot: string): string | undefined {
  try {
    const source = readFileSync(join(repoRoot, "core", "version.py"), "utf8");
    return /__version__\s*=\s*["']([^"']+)["']/.exec(source)?.[1];
  } catch {
    return undefined;
  }
}

/**
 * Pick the interpreter that can import `app_server`.
 *
 * The repo's .venv is what the Desktop sidecar launches and the only one
 * guaranteed to have the dependencies; `py -3` (the global launcher the rest
 * of this machine uses) is the fallback.
 */
export function resolvePython(
  repoRoot: string,
  env: NodeJS.ProcessEnv = process.env,
): PythonResolution {
  const explicit = env["DEEPCODE_APP_SERVER_PYTHON"];
  if (explicit) {
    return { command: explicit, argsPrefix: [], source: "DEEPCODE_APP_SERVER_PYTHON" };
  }

  const venv =
    process.platform === "win32"
      ? join(repoRoot, ".venv", "Scripts", "python.exe")
      : join(repoRoot, ".venv", "bin", "python");
  if (existsSync(venv)) {
    return { command: venv, argsPrefix: [], source: "repo .venv" };
  }

  if (process.platform === "win32") {
    return { command: "py", argsPrefix: ["-3"], source: "py -3" };
  }
  return { command: "python3", argsPrefix: [], source: "python3" };
}

export function buildLaunchSpec(options: {
  repoRoot: string;
  database?: string;
  python?: PythonResolution;
}): LaunchSpec {
  const python = options.python ?? resolvePython(options.repoRoot);
  const args = [...python.argsPrefix, "-m", "app_server"];
  if (options.database) args.push("--database", options.database);
  return {
    command: python.command,
    args,
    cwd: options.repoRoot,
    env: process.env,
  };
}
