import type { EventPayload } from "./protocol";
import type { RpcClient } from "./rpc";
import type { ThreadStore } from "./store";

/** One replay page is the kernel's maximum; scan a few back when needed. */
const TAIL_WINDOW = 1000;
const TAIL_WINDOWS = 3;

/**
 * Seed the store's event-only state after a hydrate.
 *
 * A turn/read snapshot carries items but not usage or plan events, so without
 * this the status line has no current-context figure and the plan checklist is
 * missing until the next response/update. Both live in the durable log: walk
 * the tail backwards in bounded windows and replay the newest usage plus the
 * latest turn's plan. Older windows are only walked when the plan was not in
 * the newest one — a long turn can put its `update_plan` calls far from the
 * end. Events are replayed oldest-first because the store drops any event
 * behind its sequence cursor.
 */
export async function replayLatestTurnState(
  rpc: RpcClient,
  store: ThreadStore,
  threadId: string,
  latestTurnId: string | null,
): Promise<void> {
  const probe = await rpc.request<{ headSequence?: number }>("event/replay", {
    threadId,
    after: 0,
    limit: 1,
  });
  const head = typeof probe.headSequence === "number" ? probe.headSequence : 0;
  if (head <= 0) return;

  const picked: EventPayload[] = [];
  let cursor = Math.max(0, head - TAIL_WINDOW);
  for (let round = 0; round < TAIL_WINDOWS; round += 1) {
    const page = await rpc.request<{ events?: EventPayload[] }>("event/replay", {
      threadId,
      after: cursor,
      limit: TAIL_WINDOW,
    });
    let planFound = false;
    for (const event of page.events ?? []) {
      if (event?.type === "turn.usage.recorded") {
        picked.push(event);
      } else if (
        event?.type === "turn.plan.updated" &&
        latestTurnId !== null &&
        event.turnId === latestTurnId
      ) {
        picked.push(event);
        planFound = true;
      }
    }
    if (planFound || cursor === 0) break;
    cursor = Math.max(0, cursor - TAIL_WINDOW);
  }

  picked.sort((left, right) => left.sequence - right.sequence);
  for (const event of picked) store.apply(event.type, event);
}

/**
 * Pull durable events the client missed (a dropped connection, a replay
 * warning) and hand them to the store in sequence order.
 *
 * Reconnecting swaps the transport but not the store, so `lastSequence` is
 * still the right cursor: everything after it is exactly what was missed.
 */
export async function replayThreadEvents(
  rpc: RpcClient,
  store: ThreadStore,
  threadId: string,
  onEvent?: (event: EventPayload) => void,
): Promise<void> {
  let after = store.lastSequence(threadId);
  // Follow `hasMore` to the end: a fixed round cap silently dropped the rest
  // of a long thread's durable state (pending question, plan, usage cursor).
  for (;;) {
    const page = await rpc.request<{
      events?: EventPayload[];
      nextAfter?: number;
      hasMore?: boolean;
    }>("event/replay", { threadId, after, limit: 500 });
    const events = page.events ?? [];
    for (const item of events) {
      if (typeof item?.type === "string") {
        store.apply(item.type, item);
        onEvent?.(item);
      }
    }
    const next = typeof page.nextAfter === "number" ? page.nextAfter : after;
    if (!page.hasMore || next <= after) break;
    after = next;
  }
}
