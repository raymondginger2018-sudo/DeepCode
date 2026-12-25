#!/usr/bin/env python3
"""Audit the skill/harness dependency layer: hygiene + mirrors + MCP pinning + bloat.

Usage:
    python scripts/skill_audit.py                  # report; exit 1 on NEW hygiene violations
    python scripts/skill_audit.py --strict         # also fail on mirror drift / unpinned MCP
    python scripts/skill_audit.py --report-only    # never fail (visibility mode)
    python scripts/skill_audit.py --json           # machine-readable
    python scripts/skill_audit.py --write-allowlist  # refresh known-debt baseline

Three checks from arXiv:2609.07360 ("Scanning the Harness") -- an empirical study of
supply-chain defects in AI coding-agent configurations -- plus a budget check from
arXiv:2608.21929 ("SkillBloat"):

  1. hygiene   skill dirs missing SKILL.md / missing front-matter / duplicate names.
               FAIL on anything not listed in the baseline (see below).
  2. mirrors   canonical .deepcode/skills vs ~/.dsh/skills vs .claude/skills:
               name asymmetry + SKILL.md hash drift.  WARN only (see STAGING).
  3. pins      MCP servers launched by a package runner (npx/uvx/pipx/...) whose
               package spec has no version -- the harness has no lockfile, so the
               server that runs tomorrow is not the server that ran today.
               WARN only (see STAGING).
  4. bloat     skills over the size/file budget, or carrying a nested git repo: a
               skill is instructions plus references, not a vendored checkout, and
               every listing/copy/mirror has to carry whatever it holds.
               WARN only (see STAGING) -- trimming a skill is a content decision.

STAGING (deliberate, 2026-09-13): checks 2 and 3 report pre-existing debt that cannot
be resolved by editing this script -- name asymmetry is a content decision, and pinning
a package requires verifying that version actually works.  Same for check 4: whether a
skill may carry a 50 MB reference dump is a product call, not a lint error.  So they are
WARN-only today and `--strict` escalates them for CI once the debt is cleared.  Do not
"fix" the debt by adding it to the baseline: the baseline is for hygiene entries only,
and its whole purpose is to stop NEW breakage from landing silently.

Baseline: ``.skill-audit-baseline`` (repo root, one ``kind|id`` per line, ``#`` comments).
Known debt warns; anything not listed fails.  Same convention as ``.size-allowlist``.

Roots scanned: .deepcode/skills (project) and core/skills/builtin.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core.unicode_guard import scan_text

DEFAULT_ROOTS = [ROOT / ".deepcode" / "skills", ROOT / "core" / "skills" / "builtin"]
FRONT_MATTER_REQUIRED = ("name", "description")
BASELINE_PATH = ROOT / ".skill-audit-baseline"
CAP = 12  # max detail lines printed per section; land_check only shows the output tail

# kind: "source" = the contract, "full" = must carry every skill (a gap is a finding),
# "partial" = a deliberately smaller mirror (.claude keeps a hand-picked subset), so only
# hash drift is reported for it -- listing its 100-odd gaps would be pure noise.
MIRROR_ROOTS = [
    ("canonical", ROOT / ".deepcode" / "skills", "source"),
    ("~/.dsh", Path.home() / ".dsh" / "skills", "full"),
    (".claude", ROOT / ".claude" / "skills", "partial"),
]
# Only the canonical contract is audited for pins: settings.json / cordis.patch.yml are
# generated from it, and the profile entries are local script paths, not packages.
MCP_CANONICAL = ROOT / "mcp_servers_canonical.json"
RUNNERS = {"npx", "npx.cmd", "uvx", "pipx", "bunx", "pnpm", "npm"}

# Skill budget (check 4).  A normal skill is a SKILL.md plus a few references, well
# under a megabyte; the budget is deliberately loose so only genuine bloat trips it.
# Measured 2026-09-14 over 141 skills: three over 5 MiB (harmony-next 93 MiB / 7669
# files, deepcode-cerebellum 34 MiB, src-hunter 10 MiB) and two carrying a nested
# `.git` (harmony-next -- a 17 MiB clone of its upstream repo -- and schematic).
SKILL_MAX_BYTES = 5 * 1024 * 1024
SKILL_MAX_FILES = 500
NESTED_GIT = ".git"


# --------------------------------------------------------------------------- hygiene


def _parse_frontmatter(text: str) -> dict[str, str]:
    if not text.startswith("---"):
        return {}
    end = text.find("\n---", 3)
    if end == -1:
        return {}
    meta: dict[str, str] = {}
    for raw in text[3:end].splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if ":" in line:
            key, _, value = line.partition(":")
            meta[key.strip()] = value.strip().strip("\"'")
    return meta


def audit_root(root: Path) -> dict:
    result = {
        "root": root.relative_to(ROOT).as_posix(),
        "skills": [],
        "missing_skill_md": [],
    }
    if not root.is_dir():
        return result
    for child in sorted(root.iterdir()):
        # Generated bytecode is not a Skill; importing the sync helper once used
        # to create `.deepcode/skills/__pycache__` and this audit then reported
        # it as "no SKILL.md" (2026-12-01).
        if (
            not child.is_dir()
            or child.name.startswith(".")
            or child.name == "__pycache__"
        ):
            continue
        skill_md = child / "SKILL.md"
        if not skill_md.is_file():
            result["missing_skill_md"].append(child.name)
            continue
        text = skill_md.read_text(encoding="utf-8", errors="replace")
        meta = _parse_frontmatter(text)
        missing = [f for f in FRONT_MATTER_REQUIRED if not meta.get(f)]
        result["skills"].append(
            {
                "name": meta.get("name") or child.name,
                "path": child.relative_to(ROOT).as_posix(),
                "missing": missing,
            }
        )
    return result


# --------------------------------------------------------------------------- mirrors


def _skill_names(root: Path) -> set[str]:
    if not root.is_dir():
        return set()
    return {c.name for c in root.iterdir() if c.is_dir() and not c.name.startswith(".")}


def _skill_hash(root: Path, name: str) -> str | None:
    skill_md = root / name / "SKILL.md"
    if not skill_md.is_file():
        return None
    return hashlib.sha256(skill_md.read_bytes()).hexdigest()[:12]


def audit_mirrors() -> dict:
    """Name asymmetry + SKILL.md drift, canonical treated as the source of truth."""
    present = [
        (label, root, kind) for label, root, kind in MIRROR_ROOTS if root.is_dir()
    ]
    sets = {label: _skill_names(root) for label, root, _ in present}
    kinds = {label: kind for label, _, kind in present}
    canonical = sets.get("canonical", set())

    report = {
        "counts": {label: len(names) for label, names in sets.items()},
        "partial": [label for label, kind in kinds.items() if kind == "partial"],
        "missing_here": {},
        "drift": {},
    }
    for label, names in sets.items():
        if kinds.get(label) != "full":
            continue
        report["missing_here"][label] = {
            "only_in_mirror": sorted(names - canonical),
            "only_in_canonical": sorted(canonical - names),
        }
    canonical_root = {label: root for label, root, _ in present}.get("canonical")
    for label, root, kind in present:
        if kind == "source":
            continue
        drifted = []
        for name in sorted(canonical & sets[label]):
            a = _skill_hash(canonical_root, name)
            b = _skill_hash(root, name)
            if a and b and a != b:
                drifted.append(name)
        report["drift"][label] = drifted
    return report


# --------------------------------------------------------------------------- pins


def _package_spec(command: object, args: object) -> str | None:
    """The package a runner-style MCP server would fetch at launch, if any."""
    if Path(str(command)).name not in RUNNERS:
        return None
    for arg in args or []:
        if not str(arg).startswith("-"):
            return str(arg)
    return None


def _is_pinned(spec: str) -> bool:
    """``pkg@1.2.3`` pinned; ``pkg`` and ``pkg@latest`` are not."""
    at = spec.find("@", 1) if spec.startswith("@") else spec.find("@")
    if at < 0:
        return False
    version = spec[at + 1 :]
    return bool(version) and version != "latest"


def audit_pins() -> list[dict]:
    if not MCP_CANONICAL.is_file():
        return []
    try:
        doc = json.loads(MCP_CANONICAL.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        print(f"[X] cannot parse {MCP_CANONICAL.name}: {exc}", file=sys.stderr)
        return []
    servers = doc.get("mcpServers", doc)
    found = []
    for name, cfg in sorted(servers.items()):
        if not isinstance(cfg, dict):
            continue
        spec = _package_spec(cfg.get("command"), cfg.get("args"))
        if spec is not None:
            found.append({"server": name, "spec": spec, "pinned": _is_pinned(spec)})
    return found


# --------------------------------------------------------------------------- bloat


def audit_bloat(roots: list[Path]) -> list[dict]:
    """Skills over the size/file budget, or carrying a nested git repository.

    Byte counts are the sum of file sizes (not on-disk blocks) so the number is the
    same on every platform, and ``.git`` contents are *excluded* from it -- the nested
    repository is reported on its own, because deleting it is the cheap half of the fix.
    """
    findings = []
    for root in roots:
        if not root.is_dir():
            continue
        for child in sorted(root.iterdir()):
            if not child.is_dir() or child.name.startswith("."):
                continue
            total = 0
            files = 0
            nested_git = []
            for dirpath, dirnames, filenames in os.walk(child):
                if Path(dirpath).name == NESTED_GIT:
                    nested_git.append(Path(dirpath).relative_to(child).as_posix())
                    dirnames[:] = []
                    continue
                for name in filenames:
                    try:
                        total += os.path.getsize(os.path.join(dirpath, name))
                    except OSError:
                        continue
                    files += 1
            if total > SKILL_MAX_BYTES or files > SKILL_MAX_FILES or nested_git:
                findings.append(
                    {
                        "path": child.relative_to(ROOT).as_posix(),
                        "bytes": total,
                        "files": files,
                        "nested_git": nested_git,
                    }
                )
    return findings


# ------------------------------------------------------------------ spec conformance


# Normative source: https://agentskills.io/specification
# (anthropics/skills ships only a 87-byte pointer to it; the standard has moved.)
NAME_MAX = 64
DESC_MAX = 1024
BODY_LINES_RECOMMENDED = 500
NAME_RE = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")
BLOCK_SCALAR = {">", "|", ">-", "|-", ">+", "|+"}


def _frontmatter_body(text: str) -> str:
    if not text.startswith("---"):
        return text
    end = text.find("\n---", 3)
    return text if end == -1 else text[end + 4 :]


def audit_spec_conformance(roots: list[Path]) -> list[tuple[str, str, str]]:
    """(baseline_id, detail, severity) for Agent Skills spec violations.

    Severity mirrors the spec's own modality: ``fail`` for MUST rules (name format
    and directory match, description length, allowed-tools shape) and ``warn`` for
    SHOULD rules (keep SKILL.md under 500 lines -- splitting a skill is a content
    decision, not a lint error, so it never blocks a landing).

    Measured 2026-11-14 over 152 skills: 20 name defects (display names such as
    ``'AgentDB Advanced Features'`` were written into ``name`` instead of the
    directory slug), 3 ``allowed-tools`` written as a YAML list where the spec
    requires a space-separated string, and 28 bodies over 500 lines. All of that
    was invisible before this check existed.
    """
    out: list[tuple[str, str, str]] = []
    for root in roots:
        if not root.is_dir():
            continue
        for child in sorted(root.iterdir()):
            if not child.is_dir() or child.name.startswith("."):
                continue
            skill_md = child / "SKILL.md"
            if not skill_md.is_file():
                continue
            text = skill_md.read_text(encoding="utf-8", errors="replace")
            meta = _parse_frontmatter(text)
            path = child.relative_to(ROOT).as_posix()

            name = meta.get("name", "").strip()
            if name:
                problems = []
                if not NAME_RE.match(name):
                    problems.append("must be lowercase alphanumeric + single hyphens")
                if len(name) > NAME_MAX:
                    problems.append(f"{len(name)} chars > {NAME_MAX}")
                if name != child.name:
                    problems.append(f"must match directory {child.name!r}")
                if problems:
                    out.append(
                        (
                            f"spec-name|{path}",
                            f"name {name!r}: " + "; ".join(problems),
                            "fail",
                        )
                    )

            desc = meta.get("description", "").strip()
            if desc and desc not in BLOCK_SCALAR and len(desc) > DESC_MAX:
                out.append(
                    (
                        f"spec-desc|{path}",
                        f"description {len(desc)} chars > {DESC_MAX}",
                        "fail",
                    )
                )

            tools = meta.get("allowed-tools", "").strip()
            if tools.startswith("["):
                out.append(
                    (
                        f"spec-allowed-tools|{path}",
                        "allowed-tools is a YAML list; spec requires a space-separated string",
                        "fail",
                    )
                )

            body_lines = len(_frontmatter_body(text).splitlines())
            if body_lines > BODY_LINES_RECOMMENDED:
                out.append(
                    (
                        f"spec-body-lines|{path}",
                        (
                            f"body {body_lines} lines > {BODY_LINES_RECOMMENDED} "
                            "(spec: move detail into references/)"
                        ),
                        "warn",
                    )
                )
    return out


# --------------------------------------------------------------------------- index registration


INDEX_PATH = ROOT / ".deepcode" / "skills" / "INDEX.md"
INDEX_ROOT = ROOT / ".deepcode" / "skills"


def audit_index_registration() -> list[str]:
    """Skill dirs on disk that the skills ``INDEX.md`` never names.

    Landing a skill directory is only half of landing the capability: the
    catalogue is how a skill is discovered at all, so an unregistered skill is
    one nobody invokes.  Found by measurement rather than by reading -- 13 of the
    143 project skills were present on disk and absent from the index, one of
    them (``verification-baseline``) in active use.

    Only the project root is checked, since that is the tree ``INDEX.md``
    describes.  The front-matter ``name`` matched the directory name for every
    skill inspected, so matching on the directory name is a fair test here
    rather than a guess at which of the two the index would have used.
    """
    if not INDEX_PATH.is_file() or not INDEX_ROOT.is_dir():
        return []
    index = INDEX_PATH.read_text(encoding="utf-8", errors="replace")
    return sorted(
        child.name
        for child in INDEX_ROOT.iterdir()
        if child.is_dir()
        and not child.name.startswith(".")
        and (child / "SKILL.md").is_file()
        and child.name not in index
    )


# --------------------------------------------------------------------------- baseline


def _load_baseline() -> set[str]:
    if not BASELINE_PATH.is_file():
        return set()
    entries = set()
    for line in BASELINE_PATH.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        entry = stripped.split("#", 1)[0].strip()
        if entry:
            entries.add(entry)
    return entries


def _collect_hygiene(
    reports: list[dict], unregistered: list[str] | None = None
) -> list[tuple[str, str, str]]:
    """(baseline_id, detail, severity) for every hygiene violation found."""
    out = []
    for name in unregistered or ():
        path = f".deepcode/skills/{name}"
        out.append((f"index-unregistered|{path}", f"not in INDEX.md: {path}/", "fail"))
    for report in reports:
        for name in report["missing_skill_md"]:
            path = f"{report['root']}/{name}"
            out.append((f"no-skill-md|{path}", f"no SKILL.md: {path}/", "fail"))
        for skill in report["skills"]:
            if skill["missing"]:
                key = f"missing-meta|{skill['path']}"
                out.append(
                    (
                        key,
                        "missing {}: {}".format(
                            ",".join(skill["missing"]), skill["path"]
                        ),
                        "fail",
                    )
                )
    return out


def audit_unicode_instructions(roots: list[Path]) -> list[tuple[str, str, str]]:
    """High/critical invisible instruction carriers in SKILL.md.

    The Unicode Tag block maps onto ASCII but renders as nothing, and bidi
    controls can reorder what a reviewer reads - both are model-visible once
    the Skill loads. They gate a landing (fail), like a missing frontmatter
    field. Only SKILL.md is read here so the audit stays fast; the standalone
    ``scripts/scan_skill_unicode.py`` covers every resource file.
    """
    out: list[tuple[str, str, str]] = []
    for root in roots:
        if not root.is_dir():
            continue
        for skill in sorted(root.iterdir()):
            if not skill.is_dir():
                continue
            path = skill / "SKILL.md"
            if not path.is_file():
                continue
            try:
                text = path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            for hit in scan_text(text):
                if hit.severity not in {"high", "critical"}:
                    continue
                out.append(
                    (
                        f"unicode|{skill.name}|{hit.codepoint}",
                        f"{path}:{hit.line}:{hit.column} {hit.category} {hit.detail}",
                        "fail",
                    )
                )
    return out


# --------------------------------------------------------------------------- main


def main() -> int:
    args = sys.argv[1:]
    want_json = "--json" in args
    report_only = "--report-only" in args
    strict = "--strict" in args

    roots = [r for r in DEFAULT_ROOTS if r.is_dir()]
    reports = [audit_root(root) for root in roots]

    names: dict[str, list[str]] = {}
    for report in reports:
        for skill in report["skills"]:
            names.setdefault(skill["name"], []).append(skill["path"])
    duplicates = {name: paths for name, paths in names.items() if len(paths) > 1}

    unregistered = audit_index_registration()
    hygiene = _collect_hygiene(reports, unregistered) + audit_unicode_instructions(
        roots
    )
    mirrors = audit_mirrors()
    pins = audit_pins()
    bloat = audit_bloat(roots)
    spec = audit_spec_conformance(roots)

    if "--write-allowlist" in args:
        lines = [
            "# Known skill-audit debt (repo debt). Remove a line once fixed.",
            "# Regenerate with: python scripts/skill_audit.py --write-allowlist",
        ]
        lines += [f"{key}  # {detail}" for key, detail, _ in hygiene + spec]
        BASELINE_PATH.write_text("\n".join(lines) + "\n", encoding="utf-8")
        print(f"[OK] Wrote {len(hygiene) + len(spec)} entries to {BASELINE_PATH.name}")
        return 0

    baseline = _load_baseline()
    knowndebt = [(k, d) for k, d, _ in hygiene if k in baseline]
    newdebt = [(k, d) for k, d, _ in hygiene if k not in baseline]

    # Spec conformance is baseline-backed for the same reason hygiene is: the debt
    # predates the check.  Split by the spec's own modality -- ``fail`` rows are MUST
    # rules (they gate a landing once baselined), ``warn`` rows are SHOULD rules.
    spec_fails = [(k, d) for k, d, sev in spec if sev == "fail"]
    spec_warns = [(k, d) for k, d, sev in spec if sev == "warn"]
    spec_new = [(k, d) for k, d in spec_fails if k not in baseline]
    spec_known = [(k, d) for k, d in spec_fails if k in baseline]
    spec_warn_new = [(k, d) for k, d in spec_warns if k not in baseline]
    spec_warn_known = [(k, d) for k, d in spec_warns if k in baseline]

    mirror_warns = []
    for label, groups in mirrors["missing_here"].items():
        for name in groups["only_in_mirror"]:
            mirror_warns.append(f"only in {label} (not in canonical): {name}")
        for name in groups["only_in_canonical"]:
            mirror_warns.append(f"only in canonical ({label} cannot read it): {name}")
    for label, drifted in mirrors["drift"].items():
        for name in drifted:
            mirror_warns.append(f"SKILL.md drift (canonical vs {label}): {name}")
    pin_warns = [
        "unpinned package: {} -> {}".format(p["server"], p["spec"])
        for p in pins
        if not p["pinned"]
    ]

    if want_json:
        print(
            json.dumps(
                {
                    "roots": [r.as_posix() for r in roots],
                    "reports": reports,
                    "index_unregistered": unregistered,
                    "duplicates": duplicates,
                    "hygiene": {"known": knowndebt, "new": newdebt},
                    "spec": {
                        "fail_known": spec_known,
                        "fail_new": spec_new,
                        "warn_known": spec_warn_known,
                        "warn_new": spec_warn_new,
                    },
                    "mirrors": mirrors,
                    "pins": pins,
                    "bloat": bloat,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    total_skills = sum(len(r["skills"]) for r in reports)
    total_missing_md = sum(len(r["missing_skill_md"]) for r in reports)
    total_missing_meta = sum(1 for r in reports for s in r["skills"] if s["missing"])
    # ``knowndebt`` now holds more than one kind of hygiene entry, so its length
    # can no longer stand in for the "missing SKILL.md" baseline: counting per
    # kind keeps each line honest about what it is reporting.
    baselined_md = sum(1 for key, _ in knowndebt if key.startswith("no-skill-md|"))
    baselined_index = sum(
        1 for key, _ in knowndebt if key.startswith("index-unregistered|")
    )
    print("== 1) skill hygiene ==")
    print(f"Skill roots scanned : {len(roots)}")
    print(f"Skills found        : {total_skills}")
    print(f"Missing SKILL.md    : {total_missing_md}  (baselined {baselined_md})")
    print(f"Missing frontmatter : {total_missing_meta}")
    print(f"Duplicate names     : {len(duplicates)}")
    print(f"Not in INDEX.md     : {len(unregistered)}  (baselined {baselined_index})")
    for key, detail in knowndebt:
        print(f"  [BASELINED] {detail}")
    for key, detail in newdebt:
        print(f"  [NEW]       {detail}")
    if duplicates:
        print("Duplicate skill names:")
        for name, paths in duplicates.items():
            print(f"  {name}: {', '.join(paths)}")

    counts = mirrors["counts"]
    print("\n== 2) mirror consistency ==")
    print("  " + "  ".join(f"{k}={v}" for k, v in counts.items()))
    for label in mirrors["partial"]:
        print(f"  [info] {label} is a partial mirror (drift only, gaps not listed)")
    if mirror_warns:
        for msg in mirror_warns[:CAP]:
            print(f"  [WARN] {msg}")
        if len(mirror_warns) > CAP:
            print(f"  [WARN] ... and {len(mirror_warns) - CAP} more (see --json)")
    else:
        print("  [OK] all mirrors consistent")

    print("\n== 3) MCP pinning (mcp_servers_canonical.json) ==")
    if pins:
        unpinned = sum(1 for p in pins if not p["pinned"])
        print(f"  package-launched servers: {len(pins)}, unpinned: {unpinned}")
        for p in pins:
            if not p["pinned"]:
                print(f"  [WARN] unpinned package: {p['server']} -> {p['spec']}")
    else:
        print("  (no package-launched MCP servers found)")

    print("\n== 4) skill budget (SkillBloat 2608.21929) ==")
    print(
        f"  budget per skill: {SKILL_MAX_BYTES // (1024 * 1024)} MiB / {SKILL_MAX_FILES} files"
    )
    if bloat:
        for found in bloat[:CAP]:
            reasons = []
            if found["bytes"] > SKILL_MAX_BYTES:
                reasons.append(f"{found['bytes'] / 1048576:.1f} MiB")
            if found["files"] > SKILL_MAX_FILES:
                reasons.append(f"{found['files']} files")
            if found["nested_git"]:
                reasons.append("nested git: " + ", ".join(found["nested_git"]))
            print(f"  [WARN] {found['path']}: {', '.join(reasons)}")
        if len(bloat) > CAP:
            print(f"  [WARN] ... and {len(bloat) - CAP} more (see --json)")
    else:
        print("  [OK] every skill is within budget")

    print("\n== 5) Agent Skills spec conformance (agentskills.io/specification) ==")
    print(f"  MUST violations : {len(spec_fails)}  (baselined {len(spec_known)})")
    print(
        f"  SHOULD violations: {len(spec_warns)}  (SKILL.md > {BODY_LINES_RECOMMENDED} lines)"
    )
    for key, detail in spec_known:
        print(f"  [BASELINED] {detail}")
    for key, detail in spec_new:
        print(f"  [NEW]       {detail}")
    for key, detail in spec_warn_new[:CAP]:
        print(f"  [WARN]      {detail}")
    if len(spec_warn_new) > CAP:
        print(f"  [WARN]      ... and {len(spec_warn_new) - CAP} more (see --json)")
    if not spec_fails and not spec_warns:
        print("  [OK] every skill conforms")

    print("\n== summary ==")
    if newdebt:
        print(f"  [FAIL] hygiene: {len(newdebt)} new violation(s)")
    else:
        print(f"  [PASS] hygiene: no new violations ({len(knowndebt)} baselined)")
    if spec_new:
        print(f"  [FAIL] spec: {len(spec_new)} new MUST violation(s)")
    else:
        print(f"  [PASS] spec: no new MUST violations ({len(spec_known)} baselined)")
    warn_count = len(mirror_warns) + len(pin_warns) + len(bloat)
    if warn_count:
        print(
            f"  [{'FAIL' if strict else 'WARN'}] mirrors+pins+bloat: {warn_count} finding(s)"
        )
    else:
        print("  [OK] mirrors+pins+bloat: 0 finding(s)")
    if spec_warns:
        print(f"  [WARN] spec SHOULD: {len(spec_warns)} oversize body/bodies")
    else:
        print("  [OK] spec SHOULD: 0 oversize body/bodies")

    if report_only:
        return 0
    if newdebt or spec_new:
        print(
            "\n[X] Fix the new violations, or add a justified line to "
            f"{BASELINE_PATH.name}."
        )
        return 1
    if strict and warn_count:
        print("\n[X] --strict: mirror/pin/bloat findings must be zero.")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
