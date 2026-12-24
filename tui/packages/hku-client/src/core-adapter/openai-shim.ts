import type { CreateOpenAIClient } from "@deepcode-core-real/common/tool-types";

/**
 * HKUDS owns the model client. App memoizes this factory at mount and the
 * adapter's SessionManager never calls it; it exists so the UI's contract
 * stays unchanged.
 *
 * The marker lets App skip its mount-time connection warmup, which would
 * otherwise call the thrower below and surface a spurious startup error.
 */
export function createOpenAIClientFactory(..._args: unknown[]): CreateOpenAIClient {
  const factory = (() => {
    throw new Error("HKUDS owns the model client; this client is not used");
  }) as unknown as CreateOpenAIClient & { hkuOwnsModelClient: true };
  factory.hkuOwnsModelClient = true;
  return factory;
}
