import type { LlmStreamProgress } from "@vegamo/deepcode-core";

export type TokenRateSample = {
  at: number;
  tokens: number;
};

export type TokenRateState = {
  samples: TokenRateSample[];
  rate: number | null;
};

/** Rolling window: long enough to smooth token bursts, short enough to react. */
const WINDOW_MS = 2_000;
/** One noisy sample is not a rate; wait for a little real elapsed time. */
const MIN_ELAPSED_MS = 400;

export const EMPTY_TOKEN_RATE: TokenRateState = { samples: [], rate: null };

/**
 * Feed one streamed-token estimate into the rate window.
 *
 * The estimate is cumulative for the active response, so a smaller value
 * means a new response started and the window begins again. The previous
 * rate is kept while the new window warms up so the status line does not
 * flicker between consecutive model calls in one turn.
 */
export function recordTokenRateSample(
  state: TokenRateState,
  tokens: number,
  now: number
): TokenRateState {
  if (!Number.isFinite(tokens) || tokens <= 0) {
    return state;
  }
  const last = state.samples.at(-1);
  let samples = last && tokens < last.tokens ? [] : state.samples.slice();
  samples.push({ at: now, tokens });
  const cutoff = now - WINDOW_MS;
  samples = samples.filter((sample) => sample.at >= cutoff);
  const first = samples[0]!;
  const latest = samples[samples.length - 1]!;
  const elapsedMs = latest.at - first.at;
  if (elapsedMs < MIN_ELAPSED_MS || latest.tokens <= first.tokens) {
    return { samples, rate: state.rate };
  }
  return {
    samples,
    rate: ((latest.tokens - first.tokens) * 1000) / elapsedMs,
  };
}

/** Apply a stream progress event to the rate state. */
export function updateTokenRateFromProgress(
  state: TokenRateState,
  progress: Pick<LlmStreamProgress, "phase" | "estimatedTokens">,
  now: number
): TokenRateState {
  if (progress.phase === "start") {
    return { samples: [], rate: null };
  }
  if (progress.phase === "end") {
    return { samples: [], rate: state.rate };
  }
  return recordTokenRateSample(state, progress.estimatedTokens, now);
}
