/**
 * Approximate token count for streamed text.
 *
 * DeepSeek's tokenizer costs roughly 0.6 token per CJK character and 0.3 per
 * other character; a flat `chars / 4` undercounts Chinese output by ~2.4x and
 * makes the TUI tok/s readout look far slower than the model actually streams.
 * Mirrors the estimator in packages/core/src/session.ts so both local and
 * HKU-backed sessions report the same rate.
 */
export function estimateStreamTokens(text: string): number {
  let tokens = 0;
  for (const char of text) {
    const code = char.codePointAt(0) ?? 0;
    const isCjk =
      (code >= 0x3400 && code <= 0x9fff) || (code >= 0xf900 && code <= 0xfaff);
    tokens += isCjk ? 0.6 : 0.3;
  }
  return tokens;
}
