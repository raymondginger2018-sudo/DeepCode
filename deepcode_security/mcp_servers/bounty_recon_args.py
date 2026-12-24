"""Pure bounty recon argument/policy helpers."""

from __future__ import annotations

import re

from deepcode_security.mcp_servers.bounty_plus import parse_scope_hosts


def _regex_escape_literal(text: str) -> str:
    return re.sub(r"([\\.^$|?*+()\[\]{}])", r"\\\1", text)


def _katana_field_scope(scope_text: str, domain: str) -> str:
    """Build a katana ``-fs`` regex from scope assets ('' when no host pattern)."""
    scope = parse_scope_hosts(scope_text or "")
    patterns: list[str] = []
    root = (domain or "").strip().lower().strip(".")

    def add(p: str) -> None:
        if p and p not in patterns:
            patterns.append(p)

    if root:
        add(rf"(?:.+\.)?{_regex_escape_literal(root)}")
    for host in sorted(scope.get("allowed") or ()):
        h = host.lower().strip(".")
        if not h or h == root:
            continue
        if h.startswith("*."):
            add(rf"(?:.+\.)?{_regex_escape_literal(h[2:])}")
        elif scope.get("subtree"):
            add(rf"(?:.+\.)?{_regex_escape_literal(h)}")
        else:
            add(_regex_escape_literal(h))
    if not patterns:
        return ""
    return "regex:^(?:" + "|".join(patterns) + ")$"


_POLICY_FLAG_MAP = {
    "subfinder": {"threads": "-t"},
    "dnsx": {"rate": "-rl", "threads": "-t"},
    "httpx": {"rate": "-rl", "threads": "-threads"},
    "gau": {"threads": "--threads"},
    "naabu": {"rate": "-rate", "threads": "-c"},
    "katana": {"rate": "-rl", "threads": "-c"},
    "js": {"rate": "-rl", "threads": "-c"},
    "nuclei": {"rate": "-rl", "threads": "-c"},
}

_HEADER_STAGES = ("httpx", "katana", "js", "nuclei")


def _set_flag(argv: list[str], flag: str, value: object) -> list[str]:
    out = list(argv)
    if flag in out:
        idx = out.index(flag)
        if idx + 1 < len(out):
            out[idx + 1] = str(value)
            return out
        return out + [str(value)]
    return out + [flag, str(value)]


def _clamp_flag(argv: list[str], flag: str, ceiling: int) -> list[str]:
    """Set flag to min(existing_value, ceiling) (or ceiling if absent)."""
    out = list(argv)
    if flag in out:
        idx = out.index(flag)
        current: int | None = None
        if idx + 1 < len(out):
            try:
                current = int(out[idx + 1])
            except ValueError:
                current = None
        value = min(current, ceiling) if current is not None else ceiling
        return _set_flag(out, flag, value)
    return _set_flag(out, flag, ceiling)


def _apply_policy_to_argv(
    stage: str, argv: list[str], policy: dict
) -> tuple[list[str], dict]:
    """Inject policy-enforced headers/UA/rate/threads into a stage argv."""
    out = list(argv)
    headers = dict(policy.get("required_headers") or {})
    ua = (policy.get("user_agent") or "").strip()
    max_rate = int(policy.get("max_rate") or 0)
    max_threads = int(policy.get("max_threads") or 0)
    notes: list[str] = []
    applied_headers: list[str] = []
    if headers or ua:
        if stage in _HEADER_STAGES:
            for name, value in headers.items():
                out += ["-H", f"{name}: {value}"]
            if ua:
                out += ["-H", f"User-Agent: {ua}"]
            applied_headers = sorted(headers)
        else:
            notes.append(
                f"required_headers/user_agent not applicable to {stage} (no HTTP header flag)"
            )
    flag_map = _POLICY_FLAG_MAP.get(stage, {})
    applied_rate = 0
    applied_threads = 0
    if max_rate:
        flag = flag_map.get("rate")
        if flag:
            out = _clamp_flag(out, flag, max_rate)
            applied_rate = max_rate
        else:
            notes.append(f"max_rate not applicable to {stage}")
    if max_threads:
        flag = flag_map.get("threads")
        if flag:
            out = _clamp_flag(out, flag, max_threads)
            applied_threads = max_threads
        else:
            notes.append(f"max_threads not applicable to {stage}")
    applied = {
        "headers": applied_headers,
        "user_agent": bool(ua) and stage in _HEADER_STAGES,
        "max_rate": applied_rate,
        "max_threads": applied_threads,
    }
    if notes:
        applied["notes"] = notes
    return out, applied
