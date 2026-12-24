import type { ModelUsage, SessionEntry, SessionMessage } from "@deepcode-core-real/session";

import {
  approvalToRequest,
  entryFrom,
  isStreamingItem,
  isTerminalItem,
  itemToMessage,
} from "./map";
import type {
  Approval,
  EventPayload,
  Item,
  ItemDelta,
  Thread,
  Turn,
  TurnSnapshot,
} from "./protocol";

type StreamBuffer = {
  itemId: string;
  channel: string;
  text: string;
  nextOffset: number;
};

export type PlanState = {
  turnId: string | null;
  explanation: string;
  steps: Array<{ step: string; status: string }>;
};

type ThreadState = {
  thread: Thread;
  turns: Map<string, Turn>;
  items: Map<string, Item>;
  messages: SessionMessage[];
  seen: Set<string>;
  approvals: Map<string, Approval>;
  streams: Map<string, StreamBuffer>;
  activeStream: string | null;
  lastSequence: number;
  resyncNeeded: boolean;
  plan: PlanState | null;
  /** Usage of the latest provider response: what the context holds right now. */
  lastUsage: ModelUsage | null;
};

/**
 * Only a pending approval is actionable. A `turn/read` snapshot also carries
 * the turn's resolved approval history, so hydrating every entry would turn
 * yesterday's answered commands into fresh prompts on every resume.
 */
function isPendingApproval(approval: Approval): boolean {
  return approval.status === "pending";
}

const TERMINAL_TURN = new Set(["completed", "failed", "interrupted"]);

/**
 * A dim one-line marker appended after a turn's transcript: when it finished
 * and how long it ran. Overnight runs otherwise end with no visible finish
 * time — the last assistant message can be hours older than the completion.
 *
 * `fallbackToNow` is for live events only: an older snapshot without
 * `completedAt` would otherwise be stamped with the resume time.
 */
function completionMarker(turn: Turn, fallbackToNow: boolean): SessionMessage | null {
  if (!TERMINAL_TURN.has(turn.status)) return null;
  const completedAt = turn.completedAt ?? (fallbackToNow ? new Date().toISOString() : null);
  if (!completedAt) return null;
  return {
    id: `turn-marker:${turn.id}`,
    sessionId: turn.threadId,
    role: "system",
    content: null,
    contentParams: null,
    messageParams: null,
    compacted: false,
    visible: true,
    createTime: completedAt,
    updateTime: completedAt,
    meta: { turnCompleted: { status: turn.status, startedAt: turn.startedAt, completedAt } },
  };
}

/**
 * Normalize a kernel usage map (or an older provider payload) to ``ModelUsage``.
 * The kernel reports DeepSeek cache hits as ``cached_tokens``; OpenAI-style
 * payloads nest them under ``prompt_tokens_details``; both become the
 * ``prompt_cache_hit_tokens`` field the exit summary already understands.
 */
function parseUsage(raw: unknown): ModelUsage | null {
  if (!raw || typeof raw !== "object") return null;
  const usage = raw as Record<string, unknown>;
  const number = (value: unknown): number =>
    typeof value === "number" && Number.isFinite(value) ? value : 0;
  const details = usage["prompt_tokens_details"];
  const cached =
    number(usage["cached_tokens"] ?? usage["prompt_cache_hit_tokens"]) ||
    (details && typeof details === "object"
      ? number((details as Record<string, unknown>)["cached_tokens"])
      : 0);
  const prompt = number(usage["prompt_tokens"] ?? usage["input_tokens"]);
  const completion = number(usage["completion_tokens"] ?? usage["output_tokens"]);
  return {
    prompt_tokens: prompt,
    completion_tokens: completion,
    total_tokens: number(usage["total_tokens"]) || prompt + completion,
    prompt_cache_hit_tokens: cached,
  };
}

function stubThread(threadId: string): Thread {
  const now = new Date().toISOString();
  return {
    id: threadId,
    projectId: "",
    title: "",
    mode: "code",
    status: "running",
    model: null,
    connectionId: null,
    reasoningEffort: null,
    contextWindow: null,
    workspacePath: "",
    createdAt: now,
    updatedAt: now,
  };
}

/**
 * The terminal UI's view of HKUDS: whole messages for the transcript, a
 * live buffer for the answer being written, and pending approvals.
 *
 * Ink's <Static> transcript never repaints, so deltas are kept OUT of the
 * message list and exposed separately; only terminal items become messages.
 */
export class ThreadStore {
  private readonly threads = new Map<string, ThreadState>();
  private readonly listeners = new Set<() => void>();

  subscribe(listener: () => void): () => void {
    this.listeners.add(listener);
    return () => this.listeners.delete(listener);
  }

  ensureThread(thread: Thread): void {
    const state = this.state(thread.id);
    state.thread = thread;
    this.notify();
  }

  /** Seed several thread rows with a single notification (mount/resume). */
  seedThreads(threads: Thread[]): void {
    if (threads.length === 0) return;
    for (const thread of threads) {
      this.state(thread.id).thread = thread;
    }
    this.notify();
  }

  apply(method: string, params: unknown): void {
    if (method === "item.delta") {
      this.onDelta(params as ItemDelta);
      return;
    }
    const event = params as Partial<EventPayload>;
    if (typeof event?.threadId !== "string") return;
    const state = this.state(event.threadId);
    const sequence = typeof event.sequence === "number" ? event.sequence : null;
    if (sequence !== null) {
      if (sequence <= state.lastSequence) return; // replay/live overlap
      state.lastSequence = sequence;
    }
    const payload = (event.payload ?? {}) as Record<string, unknown>;

    switch (method) {
      case "item.created":
      case "item.updated":
        if (payload["item"]) this.onItem(state, payload["item"] as Item);
        break;
      case "turn.started":
      case "turn.updated":
      case "turn.queued":
      case "turn.recovered":
      case "turn.completed":
        if (payload["turn"]) {
          const turn = payload["turn"] as Turn;
          if (method === "turn.started" || TERMINAL_TURN.has(turn.status)) {
            // A turn boundary supersedes any live buffer left behind by an
            // interrupted response; otherwise stale stream text would leak
            // into the next response's token-rate estimate.
            state.streams.clear();
            state.activeStream = null;
          }
          this.onTurn(state, turn);
          this.appendCompletionMarker(state, turn);
        }
        break;
      case "approval.requested":
        if (payload["approval"]) {
          const approval = payload["approval"] as Approval;
          if (isPendingApproval(approval)) {
            state.approvals.set(approval.id, approval);
            this.notify();
          }
        }
        break;
      case "approval.resolved":
        if (payload["approval"]) {
          state.approvals.delete((payload["approval"] as Approval).id);
          this.notify();
        }
        break;
      case "userinput.requested": {
        // The card is a local message so a resumed thread can render a
        // question that arrived before the client reconnected.
        const requestId = String(payload["requestId"] ?? "");
        if (!requestId) break;
        const id = `userinput-${requestId}`;
        if (state.messages.some((message) => message.id === id)) break;
        const options = Array.isArray(payload["options"])
          ? (payload["options"] as unknown[]).map((option) => String(option))
          : [];
        const now = new Date().toISOString();
        state.messages.push({
          id,
          sessionId: event.threadId,
          role: "tool",
          content: JSON.stringify({
            awaitUserResponse: true,
            metadata: {
              kind: "ask_user_question",
              questions: [
                {
                  question: String(payload["question"] ?? ""),
                  options: options.map((label) => ({ label })),
                },
              ],
            },
          }),
          contentParams: null,
          messageParams: null,
          compacted: false,
          visible: true,
          createTime: now,
          updateTime: now,
        });
        this.notify();
        break;
      }
      case "thread.updated":
        if (payload["thread"]) {
          state.thread = payload["thread"] as Thread;
          this.notify();
        }
        break;
      case "turn.plan.updated": {
        const raw = payload["plan"] as Record<string, unknown> | undefined;
        if (raw) {
          const steps = Array.isArray(raw["steps"]) ? raw["steps"] : [];
          state.plan = {
            turnId: typeof event.turnId === "string" ? event.turnId : null,
            explanation: typeof raw["explanation"] === "string" ? raw["explanation"] : "",
            steps: steps.map((entry) => {
              const step = entry as Record<string, unknown>;
              return { step: String(step["step"] ?? ""), status: String(step["status"] ?? "") };
            }),
          };
          this.notify();
        }
        break;
      }
      case "turn.usage.recorded": {
        // One provider response's usage. The latest one is the live context
        // size; the turn's completion item only carries the sum of them all.
        const usage = parseUsage(payload["usage"]);
        if (usage) {
          state.lastUsage = usage;
          this.notify();
        }
        break;
      }
      case "server.warning":
        if (payload["replayRequired"] === true) {
          state.resyncNeeded = true;
          this.notify();
        }
        break;
      default:
        break;
    }
  }

  /** Replace a thread's state from a turn/read snapshot (gap recovery). */
  applySnapshot(threadId: string, snapshot: TurnSnapshot): void {
    const state = this.state(threadId);
    state.turns.set(snapshot.turn.id, snapshot.turn);
    for (const item of snapshot.items) state.items.set(item.id, item);
    const pending = snapshot.approvals.filter(isPendingApproval);
    for (const approval of pending) state.approvals.set(approval.id, approval);
    // The snapshot is authoritative for its own turn's pending approvals. A
    // resolution notification dropped while disconnected would otherwise leave
    // the prompt on screen forever, because nothing else removes it.
    const live = new Set(pending.map((approval) => approval.id));
    for (const [id, approval] of [...state.approvals]) {
      if (approval.turnId === snapshot.turn.id && !live.has(id)) state.approvals.delete(id);
    }
    state.resyncNeeded = false;
    this.rebuildMessages(state);
    this.notify();
  }

  thread(threadId: string): Thread {
    return this.state(threadId).thread;
  }

  messages(threadId: string): SessionMessage[] {
    return [...this.state(threadId).messages];
  }

  streamingText(threadId: string): string {
    const state = this.state(threadId);
    if (!state.activeStream) return "";
    return state.streams.get(state.activeStream)?.text ?? "";
  }

  /**
   * Text of every live stream buffer for a thread, across assistant text and
   * reasoning channels. Token-rate metering feeds on this: DeepSeek streams
   * thinking on the provider_trace channel, so measuring only the text
   * channel left tok/s blank while the model was thinking.
   */
  streamingOutputText(threadId: string): string {
    const state = this.state(threadId);
    let text = "";
    for (const buffer of state.streams.values()) text += buffer.text;
    return text;
  }

  approvals(threadId: string): Approval[] {
    return [...this.state(threadId).approvals.values()];
  }

  approvalRequests(threadId: string): ReturnType<typeof approvalToRequest>[] {
    return this.approvals(threadId).map((approval) => approvalToRequest(approval));
  }

  /** Remove one approval locally after the server accepted the decision. */
  dropApproval(threadId: string, approvalId: string): void {
    const state = this.state(threadId);
    if (state.approvals.delete(approvalId)) this.notify();
  }

  /** Drop approvals left behind by a turn that already reached a terminal state. */
  clearApprovalsForTurn(threadId: string, turnId: string): void {
    const state = this.state(threadId);
    let changed = false;
    for (const [id, approval] of [...state.approvals]) {
      if (approval.turnId !== turnId) continue;
      state.approvals.delete(id);
      changed = true;
    }
    if (changed) this.notify();
  }

  /** Drop every cached turn/item/message for a thread (history rewind). */
  resetThread(threadId: string): void {
    const state = this.state(threadId);
    state.turns.clear();
    state.items.clear();
    state.messages = [];
    state.seen.clear();
    state.approvals.clear();
    state.streams.clear();
    state.activeStream = null;
    state.plan = null;
    state.lastUsage = null;
    this.notify();
  }

  /** Workspace checkpoint taken just before a user message's Turn, if any. */
  checkpointForMessage(threadId: string, messageId: string): string | null {
    const item = this.state(threadId).items.get(messageId);
    const checkpoint = item?.payload?.["checkpoint"];
    return typeof checkpoint === "string" && checkpoint ? checkpoint : null;
  }

  /** Inject a client-side message (e.g. a pending question card). */
  addLocalMessage(threadId: string, message: SessionMessage): void {
    const state = this.state(threadId);
    if (state.messages.some((existing) => existing.id === message.id)) return;
    state.messages.push(message);
    this.notify();
  }

  /** Latest plan checklist event for a thread (`turn.plan.updated`). */
  plan(threadId: string): PlanState | null {
    return this.state(threadId).plan;
  }

  /** Last committed assistant text, ignoring thinking summaries. */
  lastAssistantText(threadId: string): string | null {
    const messages = this.state(threadId).messages;
    for (let index = messages.length - 1; index >= 0; index -= 1) {
      const message = messages[index];
      if (message.role === "assistant" && message.meta?.asThinking !== true && message.content?.trim()) {
        return message.content;
      }
    }
    return null;
  }

  entry(threadId: string): SessionEntry {
    const state = this.state(threadId);
    return entryFrom(state.thread, [...state.turns.values()], [...state.approvals.values()]);
  }

  lastSequence(threadId: string): number {
    return this.state(threadId).lastSequence;
  }

  latestTurn(threadId: string): Turn | null {
    const turns = [...this.state(threadId).turns.values()];
    return turns.sort((a, b) => a.ordinal - b.ordinal).at(-1) ?? null;
  }

  /** One known turn by id (used to reconcile waiters after a reconnect). */
  turn(threadId: string, turnId: string): Turn | null {
    const state = this.threads.get(threadId);
    return state?.turns.get(turnId) ?? null;
  }

  hasThread(threadId: string): boolean {
    return this.threads.has(threadId);
  }

  /**
   * The latest completion item's usage, when the provider reported one.
   *
   * Item ordinals restart every turn, so the newest completion is the one
   * with the latest ``createdAt`` — sorting by ordinal picked the turn that
   * happened to have the most items, not the most recent one.
   */
  usage(threadId: string): ModelUsage | null {
    const completions = [...this.state(threadId).items.values()]
      .filter((item) => item.kind === "completion")
      .sort((a, b) => a.createdAt.localeCompare(b.createdAt));
    return parseUsage(completions.at(-1)?.payload?.["usage"]);
  }

  /**
   * Usage of the latest provider response on this thread.
   *
   * Unlike ``usage`` (a turn's completion item holds the SUM of every
   * response in the turn), this is one request's prompt/completion counts —
   * the size of what the model has in context right now. Null until the
   * client has seen a ``turn.usage.recorded`` event.
   */
  lastResponseUsage(threadId: string): ModelUsage | null {
    return this.state(threadId).lastUsage;
  }

  /**
   * Cumulative usage for one thread, shaped for the exit summary's
   * per-model table. The kernel's completion payload does not name the
   * model, so the caller supplies the thread's current one.
   */
  usagePerModel(threadId: string, modelName: string): Record<string, ModelUsage> | null {
    const completions = [...this.state(threadId).items.values()]
      .filter((item) => item.kind === "completion")
      .sort((a, b) => a.ordinal - b.ordinal);
    const total: ModelUsage = {
      prompt_tokens: 0,
      completion_tokens: 0,
      total_tokens: 0,
      prompt_cache_hit_tokens: 0,
      total_reqs: 0,
    };
    for (const item of completions) {
      const row = parseUsage(item.payload?.["usage"]);
      if (!row) continue;
      total.prompt_tokens += row.prompt_tokens;
      total.completion_tokens += row.completion_tokens;
      total.total_tokens += row.total_tokens;
      total.prompt_cache_hit_tokens = (total.prompt_cache_hit_tokens ?? 0) + (row.prompt_cache_hit_tokens ?? 0);
      total.total_reqs = (total.total_reqs ?? 0) + 1;
    }
    if (!total.total_reqs) return null;
    return { [modelName]: total };
  }

  /** Thread ids this store has state for (used to replay after a reconnect). */
  threadIds(): string[] {
    return [...this.threads.keys()];
  }

  /**
   * Replace one thread's history from turn/read snapshots, oldest turn first.
   * Item ordinals are per turn, so the turn order is what keeps the
   * transcript readable — a global sort by ordinal would interleave turns.
   */
  hydrate(threadId: string, snapshots: TurnSnapshot[]): void {
    const state = this.state(threadId);
    state.turns.clear();
    state.items.clear();
    state.messages = [];
    state.seen = new Set();
    state.approvals.clear();
    state.streams.clear();
    state.activeStream = null;
    state.lastSequence = 0;
    state.lastUsage = null;
    for (const snapshot of snapshots) {
      state.turns.set(snapshot.turn.id, snapshot.turn);
      for (const approval of snapshot.approvals) {
        if (isPendingApproval(approval)) state.approvals.set(approval.id, approval);
      }
      const ordered = [...snapshot.items].sort((a, b) => a.ordinal - b.ordinal);
      for (const item of ordered) {
        state.items.set(item.id, item);
        if (item.kind === "user_message" || (isTerminalItem(item) && !isStreamingItem(item))) {
          this.commit(state, item);
        }
      }
      const marker = completionMarker(snapshot.turn, false);
      if (marker) {
        state.seen.add(marker.id);
        state.messages.push(marker);
      }
    }
    this.notify();
  }

  needsResync(threadId: string): boolean {
    return this.state(threadId).resyncNeeded;
  }

  markResync(threadId: string): void {
    this.state(threadId).resyncNeeded = true;
  }

  private state(threadId: string): ThreadState {
    let state = this.threads.get(threadId);
    if (!state) {
      state = {
        thread: stubThread(threadId),
        turns: new Map(),
        items: new Map(),
        messages: [],
        seen: new Set(),
        approvals: new Map(),
        streams: new Map(),
        activeStream: null,
        lastSequence: 0,
        resyncNeeded: false,
        plan: null,
        lastUsage: null,
      };
      this.threads.set(threadId, state);
    }
    return state;
  }

  private onTurn(state: ThreadState, turn: Turn): void {
    state.turns.set(turn.id, turn);
    this.notify();
  }

  /** Append the finish-time marker once per terminal turn. */
  private appendCompletionMarker(state: ThreadState, turn: Turn): void {
    const marker = completionMarker(turn, true);
    if (!marker || state.messages.some((message) => message.id === marker.id)) return;
    state.seen.add(marker.id);
    state.messages.push(marker);
    this.notify();
  }

  private onItem(state: ThreadState, item: Item): void {
    state.items.set(item.id, item);
    if (item.kind === "user_message" || (isTerminalItem(item) && !isStreamingItem(item))) {
      this.commit(state, item);
    }
    this.notify();
  }

  private onDelta(delta: ItemDelta): void {
    if (typeof delta?.threadId !== "string") return;
    const state = this.state(delta.threadId);
    const key = `${delta.itemId}:${delta.channel}`;
    let buffer = state.streams.get(key);
    if (!buffer) {
      buffer = { itemId: delta.itemId, channel: delta.channel, text: "", nextOffset: 0 };
      state.streams.set(key, buffer);
    }
    if (delta.offset !== buffer.nextOffset) {
      // Dropped/out-of-order delta: the terminal item.updated (or a
      // turn/read resync) carries the authoritative text.
      state.resyncNeeded = true;
      if (delta.offset === 0) buffer.text = "";
      buffer.text += delta.delta;
    } else {
      buffer.text += delta.delta;
    }
    buffer.nextOffset = delta.nextOffset;
    if (delta.channel === "text") state.activeStream = key;
    this.notify();
  }

  private commit(state: ThreadState, item: Item): void {
    // The terminal snapshot replaces the live buffer: drop it so the same
    // text is not shown twice (once streaming, once as a message).
    for (const [key, buffer] of state.streams) {
      if (buffer.itemId === item.id) state.streams.delete(key);
    }
    if (state.activeStream && !state.streams.has(state.activeStream)) {
      state.activeStream = null;
    }
    if (state.seen.has(item.id)) {
      // A terminal snapshot supersedes the earlier copy (stream finalize).
      const existing = state.messages.findIndex((message) => message.id === item.id);
      const message = itemToMessage(item);
      if (existing >= 0 && message) state.messages[existing] = message;
      return;
    }
    const message = itemToMessage(item);
    if (!message) return;
    state.seen.add(item.id);
    state.messages.push(message);
  }

  private rebuildMessages(state: ThreadState): void {
    state.messages = [];
    state.seen = new Set();
    // Ordinals restart every turn, so group by turn first and order turns by
    // their own ordinal; a flat ordinal sort interleaves turns and would put
    // a completion marker in the middle of the transcript.
    const turns = [...state.turns.values()].sort((a, b) => a.ordinal - b.ordinal);
    const byTurn = new Map<string, Item[]>();
    const orphans: Item[] = [];
    for (const item of state.items.values()) {
      if (!state.turns.has(item.turnId)) {
        orphans.push(item);
        continue;
      }
      const bucket = byTurn.get(item.turnId);
      if (bucket) bucket.push(item);
      else byTurn.set(item.turnId, [item]);
    }
    const commitTurnItems = (items: Item[]): void => {
      for (const item of [...items].sort((a, b) => a.ordinal - b.ordinal)) {
        if (item.kind === "user_message" || (isTerminalItem(item) && !isStreamingItem(item))) {
          this.commit(state, item);
        }
      }
    };
    for (const turn of turns) {
      commitTurnItems(byTurn.get(turn.id) ?? []);
      const marker = completionMarker(turn, false);
      if (marker) {
        state.seen.add(marker.id);
        state.messages.push(marker);
      }
    }
    commitTurnItems(orphans);
    state.streams.clear();
    state.activeStream = null;
  }

  private notify(): void {
    for (const listener of this.listeners) listener();
  }
}
