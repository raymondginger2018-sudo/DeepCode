import { resolve } from "node:path";

import type { Project } from "../runtime/protocol";
import type { RpcClient } from "../runtime/rpc";

/** Compare workspace paths the way the OS does (Windows: case/separator-insensitive). */
export function samePath(a: string, b: string): boolean {
  const normalize = (value: string): string => {
    let normalized = resolve(value).replace(/[\\/]+$/, "");
    if (process.platform === "win32") {
      normalized = normalized.replace(/\//g, "\\").toLowerCase();
    }
    return normalized;
  };
  return normalize(a) === normalize(b);
}

export type EnsuredProject = {
  project: Project;
  created: boolean;
};

/**
 * Reuse the project row for this workspace, or create it.
 *
 * `project/add` defaults to untrusted and every turn is rejected for an
 * untrusted project, so trusting is an explicit choice (`--trust` or an
 * interactive confirmation) — never silent.
 */
export async function ensureProject(
  rpc: RpcClient,
  workspace: string,
  options: { trust: boolean },
): Promise<EnsuredProject> {
  const listing = await rpc.request<{ projects: Project[] }>("project/list", {});
  const existing = (listing.projects ?? []).find((project) =>
    samePath(project.canonicalPath, workspace),
  );

  if (existing) {
    if (existing.trustState !== "trusted") {
      if (!options.trust) {
        throw new Error(
          `Project ${existing.canonicalPath} is untrusted. Re-run with --trust to trust it.`,
        );
      }
      const updated = await rpc.request<{ project: Project }>("project/update", {
        projectId: existing.id,
        trustState: "trusted",
      });
      return { project: updated.project, created: false };
    }
    return { project: existing, created: false };
  }

  if (!options.trust) {
    throw new Error(
      `No DeepCode project is registered for ${workspace}. Re-run with --trust to register it.`,
    );
  }
  const added = await rpc.request<{ project: Project }>("project/add", {
    path: workspace,
    trustState: "trusted",
  });
  return { project: added.project, created: true };
}
