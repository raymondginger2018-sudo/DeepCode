"""Coverage ledger: no audit unit may be silently dropped.

Modelled on Cloudflare's ``coverage-ledger.json`` + validator:

* every unit of work (a surface × attack class, or a code batch) carries a
  canonical ``coverage_id`` and an explicit ``status``;
* ``planned`` units have no ``agent_id``; assigned units must have a valid
  lowercase agent id; ``deferred`` units must say why;
* only ``candidate`` units carry ``result_fingerprints``;
* ``validate_ledger`` returns the same class of errors the reference
  validator does, so a ledger can be machine-gated before a report is written.

The ledger is deliberately plain JSON-able dicts so bounty MCP tools and
code-audit scripts can read/write it without a schema dependency.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Iterable, Mapping
from typing import Any

STATUSES = frozenset(
    {
        "planned",
        "not_applicable",
        "out_of_scope",
        "in_progress",
        "covered",
        "candidate",
        "blocked",
        "deferred",
    }
)
ASSIGNED_STATUSES = frozenset({"in_progress", "covered", "candidate", "blocked"})
ATTEMPT_STATUSES = frozenset({"covered", "candidate", "blocked"})
PRIOR_STATUSES = frozenset(
    {
        "new",
        "prior_confirmed_same_source",
        "prior_confirmed_changed_source",
        "prior_needs_validation",
        "prior_deferred",
        "prior_blocked",
        "prior_out_of_scope",
        "prior_covered_same_source",
        "prior_covered_changed_source",
        "prior_rejected_claim_changed",
        "none",
    }
)

_AGENT_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_WINDOWS_RESERVED = frozenset(
    {
        "con",
        "prn",
        "aux",
        "nul",
        *(f"com{i}" for i in range(1, 10)),
        *(f"lpt{i}" for i in range(1, 10)),
    }
)
_FINGERPRINT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/@+-]*$")
_INVISIBLE_RE = re.compile(
    r"[\u0000-\u001f\u007f-\u009f\u061c\u200b-\u200f\u2028-\u202e\u2060-\u2069\ufeff]"
)
_VISIBLE_RE = re.compile(
    r"[^\s\u0000-\u001f\u007f-\u009f\u200b-\u200f\u2028-\u202e\u2060-\u2069\ufeff\U000e0000-\U000e007f]"
)

REQUIRED_FIELDS = (
    "coverage_id",
    "surface",
    "boundary",
    "subsystem",
    "attack_class",
    "starting_paths",
    "selected_blocks",
    "excluded_blocks",
    "prior_status",
    "attempts",
    "wave",
    "status",
    "agent_id",
    "reviewed_paths",
    "local_checks",
    "result_fingerprints",
    "unresolved",
)

# Attack classes used when building a domain ledger from a bounty surface.
DOMAIN_SURFACES: tuple[tuple[str, str, str], ...] = (
    ("web", "http", "public web entrypoints"),
    ("ports", "network", "open ports/services"),
    ("historical", "http", "historical URLs (gau)"),
    ("js", "client", "javascript endpoints"),
    ("content", "http", "content discovery"),
    ("nuclei", "template", "nuclei template surface"),
)


def _digest(*parts: str) -> str:
    return hashlib.sha256("\x1f".join(parts).encode("utf-8")).hexdigest()[:12]


def make_coverage_id(
    *,
    domain: str,
    surface: str,
    boundary: str,
    subsystem: str,
    attack_class: str,
    suffix: str = "",
) -> str:
    """Canonical, deterministic coverage id."""

    base = f"{domain}:{surface}:{boundary}:{subsystem}:{attack_class}"
    if suffix:
        base = f"{base}:{suffix}"
    return base


def make_unit(
    *,
    coverage_id: str,
    surface: str,
    boundary: str,
    subsystem: str,
    attack_class: str,
    starting_paths: Iterable[str] = (),
    selected_blocks: Iterable[str] = (),
    excluded_blocks: Iterable[Mapping[str, str]] = (),
    prior_status: str = "new",
    wave: int = 1,
    status: str = "planned",
    agent_id: str | None = None,
    reviewed_paths: Iterable[str] = (),
    local_checks: Iterable[str] = (),
    result_fingerprints: Iterable[str] = (),
    unresolved: Iterable[str] = (),
    deferred_reason: str = "",
) -> dict[str, Any]:
    """Create one ledger unit in its canonical shape."""

    unit: dict[str, Any] = {
        "coverage_id": coverage_id,
        "surface": surface,
        "boundary": boundary,
        "subsystem": subsystem,
        "attack_class": attack_class,
        "starting_paths": list(starting_paths),
        "selected_blocks": list(selected_blocks),
        "excluded_blocks": [dict(item) for item in excluded_blocks],
        "prior_status": prior_status if prior_status in PRIOR_STATUSES else "new",
        "attempts": [],
        "wave": int(wave),
        "status": status if status in STATUSES else "planned",
        "agent_id": agent_id,
        "reviewed_paths": list(reviewed_paths),
        "local_checks": list(local_checks),
        "result_fingerprints": list(result_fingerprints),
        "unresolved": list(unresolved),
    }
    if deferred_reason:
        unit["deferred_reason"] = deferred_reason
    return unit


def build_domain_ledger(
    domain: str, surface: Mapping[str, Any] | None = None
) -> dict[str, Any]:
    """Build a coverage ledger for a bounty domain from its surface data."""

    surface = dict(surface or {})
    counts = surface.get("counts") or {}
    units: list[dict[str, Any]] = []
    for key, boundary, subsystem in DOMAIN_SURFACES:
        count = int(counts.get(key, 0) or 0)
        status = "planned" if count > 0 else "not_applicable"
        unit = make_unit(
            coverage_id=make_coverage_id(
                domain=domain,
                surface="domain",
                boundary=boundary,
                subsystem=subsystem,
                attack_class=key,
            ),
            surface="domain",
            boundary=boundary,
            subsystem=subsystem,
            attack_class=key,
            starting_paths=[],
            selected_blocks=[key],
            status=status,
            unresolved=[] if count > 0 else ["no assets observed in recon artifacts"],
        )
        unit["asset_count"] = count
        units.append(unit)
    return {
        "target": domain,
        "kind": "domain",
        "snapshot_id": str(surface.get("snapshot_id") or ""),
        "units": units,
    }


def build_code_ledger(
    target: str,
    units: Iterable[Mapping[str, Any]],
    *,
    snapshot_id: str = "",
) -> dict[str, Any]:
    """Build a code-audit ledger from ``(path, attack_class)`` batches."""

    out: list[dict[str, Any]] = []
    for index, item in enumerate(units):
        paths = list(item.get("starting_paths") or [])
        attack_class = str(item.get("attack_class") or "general")
        label = str(item.get("subsystem") or f"batch-{index}")
        out.append(
            make_unit(
                coverage_id=make_coverage_id(
                    domain=target,
                    surface="code",
                    boundary=str(item.get("boundary") or "source"),
                    subsystem=label,
                    attack_class=attack_class,
                ),
                surface="code",
                boundary=str(item.get("boundary") or "source"),
                subsystem=label,
                attack_class=attack_class,
                starting_paths=paths,
                selected_blocks=list(item.get("selected_blocks") or [attack_class]),
                status=str(item.get("status") or "planned"),
            )
        )
    return {
        "target": target,
        "kind": "code",
        "snapshot_id": snapshot_id,
        "units": out,
    }


def _is_visible(text: Any) -> bool:
    value = str(text or "")
    return bool(value.strip()) and bool(_VISIBLE_RE.search(value))


def _quote(value: Any) -> str:
    text = _INVISIBLE_RE.sub("?", str(value if value is not None else ""))[:80]
    return repr(text)


def validate_ledger(ledger: Mapping[str, Any] | Any) -> list[str]:
    """Validate a coverage ledger; returns a list of error strings."""

    errors: list[str] = []
    if not isinstance(ledger, Mapping):
        return ["$: ledger must be an object"]
    units = ledger.get("units")
    if not isinstance(units, list):
        return ["$.units: must be an array"]
    if len(units) > 10_000:
        errors.append("$.units: too many units")
        return errors
    seen_ids: dict[str, int] = {}
    for index, unit in enumerate(units):
        base = f"$.units[{index}]"
        if not isinstance(unit, Mapping):
            errors.append(f"{base}: must be an object")
            continue
        missing = [
            name
            for name in REQUIRED_FIELDS
            if name not in unit
            and not (
                name == "selected_blocks" and "ordinary_attack_class_block" in unit
            )
        ]
        if missing:
            errors.append(f"{base}: missing fields: {', '.join(missing)}")
            continue
        coverage_id = unit.get("coverage_id")
        if not isinstance(coverage_id, str) or not _is_visible(coverage_id):
            errors.append(f"{base}.coverage_id: invalid text")
        else:
            if coverage_id in seen_ids:
                errors.append(
                    f"{base}.coverage_id: duplicate {_quote(coverage_id)} "
                    f"(first at $.units[{seen_ids[coverage_id]}])"
                )
            else:
                seen_ids[coverage_id] = index
        status = unit.get("status")
        if status not in STATUSES:
            errors.append(f"{base}.status: invalid value {_quote(status)}")
            continue
        prior = unit.get("prior_status")
        if prior is not None and prior not in PRIOR_STATUSES:
            errors.append(f"{base}.prior_status: invalid value {_quote(prior)}")
        agent_id = unit.get("agent_id")
        if status in ASSIGNED_STATUSES:
            if not isinstance(agent_id, str) or not _AGENT_ID_RE.match(agent_id):
                errors.append(
                    f"{base}.agent_id: unit with status {_quote(status)} requires a canonical lowercase agent ID"
                )
            elif agent_id in _WINDOWS_RESERVED:
                errors.append(f"{base}.agent_id: reserved Windows device name")
        if status == "planned" and agent_id is not None:
            errors.append(f"{base}.agent_id: planned unit must be unassigned")
        if status == "deferred":
            if agent_id is not None:
                errors.append(
                    f"{base}.agent_id: unit with status 'deferred' must be unassigned"
                )
            reason = str(unit.get("deferred_reason") or "").strip()
            if not reason:
                errors.append(
                    f"{base}.deferred_reason: deferred unit requires a reason"
                )
        fingerprints = unit.get("result_fingerprints") or []
        if not isinstance(fingerprints, list):
            errors.append(f"{base}.result_fingerprints: must be an array")
        else:
            if status != "candidate" and fingerprints:
                errors.append(
                    f"{base}.result_fingerprints: unit with status {_quote(status)} must keep this array empty"
                )
            for fp in fingerprints:
                if not isinstance(fp, str) or not _FINGERPRINT_RE.match(fp):
                    errors.append(
                        f"{base}.result_fingerprints: invalid fingerprint {_quote(fp)}"
                    )
        attempts = unit.get("attempts") or []
        if not isinstance(attempts, list):
            errors.append(f"{base}.attempts: must be an array")
        else:
            for a_index, attempt in enumerate(attempts):
                if not isinstance(attempt, Mapping):
                    errors.append(f"{base}.attempts[{a_index}]: must be an object")
                    continue
                a_status = attempt.get("status")
                if a_status not in ATTEMPT_STATUSES:
                    errors.append(
                        f"{base}.attempts[{a_index}].status: expected covered|candidate|blocked"
                    )
                if a_status == "candidate" and not attempt.get("result_fingerprints"):
                    errors.append(
                        f"{base}.attempts[{a_index}].result_fingerprints: candidate attempt requires fingerprints"
                    )
        for list_field in (
            "starting_paths",
            "reviewed_paths",
            "local_checks",
            "unresolved",
        ):
            value = unit.get(list_field)
            if not isinstance(value, list):
                errors.append(f"{base}.{list_field}: must be an array")
        if not _is_visible(unit.get("surface")) or not _is_visible(
            unit.get("attack_class")
        ):
            errors.append(f"{base}: surface/attack_class must be visible text")
    return errors


def ledger_summary(ledger: Mapping[str, Any]) -> dict[str, Any]:
    """Counts and coverage rate; deferred/blocked are surfaced, never hidden."""

    units = list(ledger.get("units") or [])
    counts: dict[str, int] = {}
    for unit in units:
        status = str(unit.get("status") or "unknown")
        counts[status] = counts.get(status, 0) + 1
    total = len(units)
    terminal = counts.get("covered", 0) + counts.get("candidate", 0)
    actionable = total - counts.get("not_applicable", 0) - counts.get("out_of_scope", 0)
    return {
        "total": total,
        "counts": counts,
        "covered": counts.get("covered", 0),
        "candidate": counts.get("candidate", 0),
        "deferred": counts.get("deferred", 0),
        "blocked": counts.get("blocked", 0),
        "planned": counts.get("planned", 0),
        "coverage_rate": (terminal / actionable) if actionable else 0.0,
        "complete": all(
            str(u.get("status"))
            in {"covered", "candidate", "not_applicable", "out_of_scope"}
            for u in units
        ),
    }


def update_unit(
    ledger: dict[str, Any],
    coverage_id: str,
    **changes: Any,
) -> dict[str, Any]:
    """Update one unit in place and return it (raises KeyError if unknown)."""

    for unit in ledger.get("units") or []:
        if unit.get("coverage_id") == coverage_id:
            unit.update(changes)
            return unit
    raise KeyError(coverage_id)


def assign_unit(
    ledger: dict[str, Any],
    coverage_id: str,
    agent_id: str,
    *,
    wave: int = 1,
) -> dict[str, Any]:
    """Transition a unit to in_progress with a canonical agent id."""

    if not _AGENT_ID_RE.match(str(agent_id or "")):
        raise ValueError("agent_id must match ^[a-z0-9][a-z0-9_-]{0,63}$")
    return update_unit(
        ledger,
        coverage_id,
        status="in_progress",
        agent_id=agent_id,
        wave=int(wave),
    )


def record_attempt(
    ledger: dict[str, Any],
    coverage_id: str,
    *,
    status: str,
    agent_id: str,
    reviewed_paths: Iterable[str] = (),
    local_checks: Iterable[str] = (),
    result_fingerprints: Iterable[str] = (),
    unresolved: Iterable[str] = (),
    reassignment_reason: str = "",
) -> dict[str, Any]:
    """Append an attempt and move the unit to its terminal status."""

    if status not in ATTEMPT_STATUSES:
        raise ValueError(f"attempt status must be one of {sorted(ATTEMPT_STATUSES)}")
    for unit in ledger.get("units") or []:
        if unit.get("coverage_id") == coverage_id:
            attempt = {
                "wave": unit.get("wave", 1),
                "status": status,
                "agent_id": agent_id,
                "reviewed_paths": list(reviewed_paths),
                "local_checks": list(local_checks),
                "result_fingerprints": list(result_fingerprints),
                "unresolved": list(unresolved),
            }
            if reassignment_reason:
                attempt["reassignment_reason"] = reassignment_reason
            unit.setdefault("attempts", []).append(attempt)
            unit["status"] = status
            unit["agent_id"] = agent_id
            unit["reviewed_paths"] = list(reviewed_paths)
            unit["local_checks"] = list(local_checks)
            unit["result_fingerprints"] = (
                list(result_fingerprints) if status == "candidate" else []
            )
            unit["unresolved"] = list(unresolved)
            return unit
    raise KeyError(coverage_id)


__all__ = [
    "ASSIGNED_STATUSES",
    "ATTEMPT_STATUSES",
    "DOMAIN_SURFACES",
    "PRIOR_STATUSES",
    "REQUIRED_FIELDS",
    "STATUSES",
    "assign_unit",
    "build_code_ledger",
    "build_domain_ledger",
    "ledger_summary",
    "make_coverage_id",
    "make_unit",
    "record_attempt",
    "update_unit",
    "validate_ledger",
]
