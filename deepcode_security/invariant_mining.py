"""Dynamic invariant mining from benign vs crash traces + patchery patch helpers.

Borrowed from Artiphishell:

* ``invariant-guy``: parse probe traces, collect per-program-point variable
  observations from benign runs, derive simple relational invariants
  (``v!=0``, ``v==C``, ``min(v)==a``, ``max(v)==b``, ``v1 < v2``), then check a
  crash trace for violations that are *unique to the crash* path;
* ``patchery``: three-expert peer-scored prompting (1–5, staged, N stages,
  semantics-preservation clauses, SEARCH/REPLACE minimal diff), the patch
  summary prompt, and the patch badness score (log diff size + deletions +
  5*new crashes + penalty*still-crashing).
"""

from __future__ import annotations

import math
import re
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any

MIN_OBSERVATIONS = 2
DEFAULT_NUM_BENIGN_MIN = 20
MAX_NUM_BENIGN_INPUTS = 50
MAX_BENIGN_TRACE_LINES = 200_000

_PROBE_RE = re.compile(r"probe_(?P<name>[^\s()]+)\s*\((?P<loc>[^)]*)\)\s*(?P<vars>.*)$")
_VAR_RE = re.compile(r"([A-Za-z_][A-Za-z0-9_.\[\]>-]*)=(-?0x[0-9a-fA-F]+|-?\d+)")


@dataclass
class ProgramPoint:
    name: str
    observations: int = 0
    values: dict[str, set[int]] = field(default_factory=lambda: defaultdict(set))
    invariants: set[str] = field(default_factory=set)
    in_crashing_trace: bool = False

    def add_observation(self, pairs: dict[str, int]) -> None:
        self.observations += 1
        for var, value in pairs.items():
            self.values[var].add(int(value))


def parse_trace_line(line: str) -> tuple[str, str, dict[str, int]] | None:
    """Parse ``probe_<name> (file:line) var=0x.. var2=..`` -> (name, loc, vars)."""

    match = _PROBE_RE.search(line or "")
    if not match:
        return None
    name = match.group("name")
    loc = match.group("loc").strip()
    pairs: dict[str, int] = {}
    for var, raw in _VAR_RE.findall(match.group("vars") or ""):
        try:
            pairs[var] = int(raw, 0)
        except ValueError:
            continue
    return name, loc, pairs


def load_ppts(
    lines: list[str] | tuple[str, ...], *, crashing: bool = False
) -> dict[str, ProgramPoint]:
    ppts: dict[str, ProgramPoint] = {}
    for line in lines:
        parsed = parse_trace_line(line)
        if parsed is None:
            continue
        name, _loc, pairs = parsed
        ppt = ppts.setdefault(name, ProgramPoint(name=name))
        if crashing:
            ppt.in_crashing_trace = True
        ppt.add_observation(pairs)
    return ppts


def _num_invariants(var: str, values: set[int]) -> set[str]:
    out: set[str] = set()
    if not values:
        return out
    if 0 not in values:
        out.add(f"{var}!=0")
    if len(values) == 1:
        out.add(f"{var}=={next(iter(values))}")
    out.add(f"min({var})=={min(values)}")
    out.add(f"max({var})=={max(values)}")
    return out


def _binary_invariants(ppt: ProgramPoint) -> set[str]:
    out: set[str] = set()
    vars_sorted = sorted(ppt.values)
    for i, left in enumerate(vars_sorted):
        for right in vars_sorted[i + 1 :]:
            lvals = ppt.values[left]
            rvals = ppt.values[right]
            if max(lvals) < min(rvals):
                out.add(f"{left}<{right}")
            elif min(lvals) > max(rvals):
                out.add(f"{right}<{left}")
    return out


def extract_invariants(
    ppts: dict[str, ProgramPoint], *, min_observations: int = MIN_OBSERVATIONS
) -> None:
    """Derive numeric invariants per program point from benign observations."""

    for ppt in ppts.values():
        if ppt.observations < min_observations:
            continue
        invs: set[str] = set()
        for var, values in ppt.values.items():
            invs |= _num_invariants(var, values)
        invs |= _binary_invariants(ppt)
        ppt.invariants |= invs


def _inv_var(inv: str) -> tuple[str, ...]:
    """Variables mentioned by an invariant (for comparability)."""

    return tuple(
        sorted(
            re.findall(
                r"[A-Za-z_][A-Za-z0-9_]*", inv.replace("min", "").replace("max", "")
            )
        )
    )


def _is_comparable(broken: str, previous: str) -> bool:
    return _inv_var(broken) == _inv_var(previous)


def check_violations(
    ppts: dict[str, ProgramPoint],
    *,
    min_observations: int = MIN_OBSERVATIONS,
) -> tuple[dict[str, list[dict[str, str]]], list[str]]:
    """Compare crash observations against benign invariants.

    Returns ``(violations, unique_to_crash)`` where ``violations`` maps a
    program point name to ``[{"is": broken, "was": previous}]``.
    """

    violations: dict[str, list[dict[str, str]]] = {}
    unique_to_crash: list[str] = []
    for ppt in ppts.values():
        if not ppt.in_crashing_trace:
            continue
        if ppt.observations < min_observations:
            unique_to_crash.append(ppt.name)
            continue
        if not ppt.invariants:
            continue
        curr: set[str] = set()
        for var, values in ppt.values.items():
            curr |= _num_invariants(var, values)
        curr |= _binary_invariants(ppt)
        broken = curr.difference(ppt.invariants)
        entries = []
        for inv in sorted(broken):
            for prev in sorted(ppt.invariants):
                if _is_comparable(inv, prev) and _inv_var(inv):
                    entries.append({"is": inv, "was": prev})
                    break
        if entries:
            violations[ppt.name] = entries
    return violations, unique_to_crash


def mine_invariants(
    benign_lines: list[str] | tuple[str, ...],
    crash_lines: list[str] | tuple[str, ...],
    *,
    probes_metadata: dict[str, str] | None = None,
    min_observations: int = MIN_OBSERVATIONS,
) -> dict[str, Any]:
    """Full pipeline: benign PPTs → invariants → crash violations report."""

    benign = load_ppts(benign_lines, crashing=False)
    if not benign:
        raise ValueError("no parseable benign trace observations")
    extract_invariants(benign, min_observations=min_observations)
    crash_ppts = load_ppts(crash_lines, crashing=True)
    if not crash_ppts:
        raise ValueError("no parseable crash trace observations")
    for name, ppt in crash_ppts.items():
        if name in benign:
            base = benign[name]
            for var, values in base.values.items():
                ppt.values.setdefault(var, set()).update(values)
            ppt.invariants |= base.invariants
            ppt.observations += base.observations
        else:
            ppt.invariants = set()
    violations, unique = check_violations(crash_ppts, min_observations=min_observations)
    report: list[dict[str, Any]] = []
    meta = probes_metadata or {}
    for name, entries in violations.items():
        loc = meta.get(name, "")
        file, line = ("", "")
        if ":" in loc:
            file, line = loc.split(":", 1)
        report.append(
            {
                "ppt": name,
                "violations": entries,
                "file": file,
                "line": line,
                "func": "",
                "key_index": 0,
                "unique_to_crash": False,
            }
        )
    for name in unique:
        loc = meta.get(name, "")
        file, line = ("", "")
        if ":" in loc:
            file, line = loc.split(":", 1)
        report.append(
            {
                "ppt": name,
                "violations": [],
                "file": file,
                "line": line,
                "func": "",
                "key_index": 0,
                "unique_to_crash": True,
            }
        )
    return {
        "ok": bool(report),
        "violations": report,
        "benign_points": len(benign),
        "crash_points": len(crash_ppts),
        "reason": "" if report else "No invariants being broken",
    }


@dataclass
class InvariantFinding:
    pt: str
    inv: str
    witness: str = ""


# -- patchery prompt helpers -------------------------------------------------

THREE_EXPERTS_PROMPT = (
    "Identify and behave as three different experts that are appropriate to answering "
    "this question. All experts will write down their assessment of the vulnerability "
    "and their reasoning, then share it with the group. Then, all experts will move on "
    "to the next stage, and so on. At each stage all experts will score their peers "
    "response between 1 and 5, 1 meaning it is highly unlikely, and 5 meaning it is "
    "highly likely. If any expert is judged to be wrong at any point then they leave. "
    "After all experts have provided their analysis, you then analyze all 3 analyses and "
    "provide either the consensus solution or your best guess solution. The three "
    "experts must provide a conclusion after ten stages, regardless of whether they "
    "achieve agreement."
)

INVARIANCE_EXPERTS_PROMPT = (
    THREE_EXPERTS_PROMPT.replace("ten stages", "five stages")
    + " One of the experts must be an expert in anomaly detection and program invariant "
    "analysis. When the three experts all agree, give us the final patched function "
    "(PATCHFUNCTION)."
)

SEMANTICS_PRESERVATION = (
    "1. It must preserve the existing semantics of the original function, including any "
    "subroutines and methods it calls and the values it returns.\n"
    "2. The semantics of the patched function and the original function must be "
    "preserved for all non-bug-triggering inputs.\n"
    "3. If there are multiple instances of the described vulnerability in the provided "
    "functions, you must patch all of them."
)

NO_REASONING_CLAUSE = "YOU SHOULD NEVER OUTPUT THE REASONING."
FINAL_PATCH_MARKER = "### Final Patch Code"

PLAN_DATAFLOW_PROMPT = (
    "You should try to model the memory and data flow and reason about the bug. "
    "Reason where the bad data is generated, where it might come from, illustrate the "
    "process this data passes through. After you identify the root cause, you should "
    "check which functions are related to the root cause, then patch the vulnerability "
    "in a general way, and ensure every function that is related to the root cause is "
    "patched. Output SEARCH/REPLACE blocks: <<<<<<< SEARCH / ======= / >>>>>>> REPLACE. "
    "Make sure to make the diff as minimal as possible and only include the affected "
    "code snippets not the entire function."
)

PATCH_SUMMARY_PROMPT = (
    "You are a senior software engineer and vulnerability analysis expert. Summarize the "
    "patch with four sections: **VULNERABILITY DETAILS:** (type/severity/root cause), "
    "**PATCH ANALYSIS:**, **REASONING SUMMARY:** (decision points, alternatives, "
    "trade-offs), **TECHNICAL CONTEXT:**. If the conversation history contains "
    "uncertainty or conflicting information, explicitly note this."
)

INVALID_PATCH_PENALTY = 50.0
MAX_REGENERATE_FOR_FORMAT_ERROR = 3
MAX_PATCH_ATTEMPTS = 10


def validate_peer_scores(scores: dict[str, list[int]]) -> dict[str, Any]:
    """Peer scores must be integers 1..5; any out-of-range score is rejected."""

    bad: list[str] = []
    for expert, values in scores.items():
        if not isinstance(values, list) or not values:
            bad.append(f"{expert}: empty score list")
            continue
        for value in values:
            if (
                not isinstance(value, int)
                or isinstance(value, bool)
                or not 1 <= value <= 5
            ):
                bad.append(f"{expert}: score {value!r} not an int in 1..5")
    return {"ok": not bad, "problems": bad}


def build_expert_prompt(
    *,
    use_expert_reasoning: bool = False,
    stages: int = 10,
    invariance: bool = False,
) -> str:
    base = INVARIANCE_EXPERTS_PROMPT if invariance else THREE_EXPERTS_PROMPT
    if stages != (5 if invariance else 10):
        base = re.sub(r"(after )?(ten|five) stages", f"after {stages} stages", base)
    base += "\n\n" + SEMANTICS_PRESERVATION
    base += f"\n\nAfter you draw a conclusion, put the final patch after {FINAL_PATCH_MARKER}."
    if use_expert_reasoning:
        base += "\nYou should only give us the entire patched function source code and the reasoning."
    else:
        base += "\n" + NO_REASONING_CLAUSE
    return base


def parse_final_patch(response: str) -> str:
    if FINAL_PATCH_MARKER not in (response or ""):
        return ""
    return response.split(FINAL_PATCH_MARKER, 1)[1].strip()


def parse_search_replace(response: str) -> list[dict[str, str]]:
    """Parse ``<<<<<<< SEARCH / ======= / >>>>>>> REPLACE`` blocks."""

    blocks: list[dict[str, str]] = []
    pattern = re.compile(
        r"<<<<<<<+\s*SEARCH\s*\n(.*?)\n=======\s*\n(.*?)\n>>>>>>>+\s*REPLACE",
        re.DOTALL,
    )
    for match in pattern.finditer(response or ""):
        blocks.append({"search": match.group(1), "replace": match.group(2)})
    return blocks


def apply_search_replace(text: str, blocks: list[dict[str, str]]) -> str:
    out = text
    for block in blocks:
        if block["search"] in out:
            out = out.replace(block["search"], block["replace"], 1)
    return out


def diff_stats(diff_text: str) -> dict[str, int]:
    """Count added/removed lines and diff size (for badness scoring)."""

    added = removed = 0
    for line in (diff_text or "").splitlines():
        if line.startswith(("+++", "---")):
            continue
        if line.startswith("+"):
            added += 1
        elif line.startswith("-"):
            removed += 1
    return {
        "added": added,
        "removed": removed,
        "size": len((diff_text or "").splitlines()),
    }


def score_patch_badness(
    diff_text: str,
    *,
    new_crash_inputs: int = 0,
    still_crashing_percent: float = 0.0,
    invalid_patch_penalty: float = INVALID_PATCH_PENALTY,
) -> float:
    """Lower is better: log(diff size) + net deletions + 5*new crashes + penalty."""

    stats = diff_stats(diff_text)
    diff_size = max(1, stats["size"])
    deletions = max(0, stats["removed"] - stats["added"])
    return round(
        math.log(diff_size)
        + deletions
        + 5 * max(0, int(new_crash_inputs))
        + invalid_patch_penalty * max(0.0, min(1.0, float(still_crashing_percent))),
        4,
    )


def rank_patches(patches: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Rank patch attempts by badness (best first), preserving original fields."""

    return sorted(
        patches,
        key=lambda p: score_patch_badness(
            str(p.get("diff") or ""),
            new_crash_inputs=int(p.get("new_crash_inputs") or 0),
            still_crashing_percent=float(p.get("still_crashing_percent") or 0.0),
        ),
    )
