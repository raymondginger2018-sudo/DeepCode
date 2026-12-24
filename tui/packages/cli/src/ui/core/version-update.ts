/**
 * Release lookup for the welcome-screen update indicator.
 *
 * The version shown on the welcome screen is the kernel's reported version,
 * which follows HKUDS/DeepCode releases. Those releases publish the
 * `deepcode-hku` package to PyPI and tag the same version on GitHub; PyPI is
 * queried first because it needs no auth and has no rate limit, with the
 * GitHub release endpoint as a fallback.
 */

const RELEASE_SOURCES = [
  {
    url: "https://pypi.org/pypi/deepcode-hku/json",
    read: (payload: unknown): unknown =>
      (payload as { info?: { version?: unknown } } | null)?.info?.version,
  },
  {
    url: "https://api.github.com/repos/HKUDS/DeepCode/releases/latest",
    read: (payload: unknown): unknown =>
      (payload as { tag_name?: unknown } | null)?.tag_name,
  },
] as const;

export const UPDATE_AVAILABLE_COLOR = "#f59e0b"; // orange: a newer release exists
export const UP_TO_DATE_COLOR = "#22c55e"; // green: no newer release

type ParsedVersion = {
  release: [number, number, number];
  prerelease: string[];
};

function parseVersion(raw: unknown): ParsedVersion | null {
  if (typeof raw !== "string") return null;
  const match = /^v?(\d+)\.(\d+)\.(\d+)(?:-([0-9A-Za-z.-]+))?(?:\+[0-9A-Za-z.-]+)?$/.exec(
    raw.trim(),
  );
  if (!match) return null;
  return {
    release: [Number(match[1]), Number(match[2]), Number(match[3])],
    prerelease: match[4] ? match[4].split(".") : [],
  };
}

/** True only when `latest` is a valid semver strictly newer than `current`. */
export function isNewerVersion(
  latest: string | undefined,
  current: string | undefined,
): boolean {
  const next = parseVersion(latest);
  const have = parseVersion(current);
  if (!next || !have) return false;
  for (let i = 0; i < 3; i++) {
    if (next.release[i] !== have.release[i]) return next.release[i] > have.release[i];
  }
  if (!next.prerelease.length !== !have.prerelease.length) {
    return next.prerelease.length === 0;
  }
  const length = Math.max(next.prerelease.length, have.prerelease.length);
  for (let i = 0; i < length; i++) {
    const a = next.prerelease[i];
    const b = have.prerelease[i];
    if (a === b) continue;
    if (a === undefined) return false;
    if (b === undefined) return true;
    const aNumeric = /^\d+$/.test(a);
    const bNumeric = /^\d+$/.test(b);
    if (aNumeric && bNumeric) return Number(a) > Number(b);
    if (aNumeric !== bNumeric) return aNumeric;
    return a > b;
  }
  return false;
}

export type FetchLatestVersionOptions = {
  /** Total network budget across all sources; defaults to 2000 ms. */
  timeoutMs?: number;
  fetchImpl?: typeof fetch;
};

function normalizeVersion(raw: unknown): string | undefined {
  if (typeof raw !== "string") return undefined;
  const version = raw.trim().replace(/^v(?=\d)/, "");
  return parseVersion(version) ? version : undefined;
}

/** Latest published release version, or undefined when offline/unreachable. */
export async function fetchLatestReleaseVersion(
  options: FetchLatestVersionOptions = {},
): Promise<string | undefined> {
  const timeoutMs = options.timeoutMs ?? 2000;
  const fetchImpl = options.fetchImpl ?? fetch;
  const perSourceMs = Math.max(1, Math.floor(timeoutMs / RELEASE_SOURCES.length));
  const deadline = Date.now() + timeoutMs;
  for (const source of RELEASE_SOURCES) {
    const remaining = Math.min(perSourceMs, deadline - Date.now());
    if (remaining <= 0) break;
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), remaining);
    try {
      const response = await fetchImpl(source.url, {
        signal: controller.signal,
        headers: { Accept: "application/json", "User-Agent": "deepcode-tui" },
      });
      if (!response.ok) continue;
      const version = normalizeVersion(source.read(await response.json()));
      if (version) return version;
    } catch {
      // Offline or blocked: try the next source, then give up quietly.
    } finally {
      clearTimeout(timer);
    }
  }
  return undefined;
}

/** Welcome-screen indicator color right after the DEEPCODE version. */
export function updateIndicatorColor(updateAvailable: boolean): string {
  return updateAvailable ? UPDATE_AVAILABLE_COLOR : UP_TO_DATE_COLOR;
}
