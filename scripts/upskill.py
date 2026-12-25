#!/usr/bin/env python3
"""Failure-sample → distilled-skill pipeline (UpSkill adapted to DEEPCODE).

The capture half lives in ``.deepcode/hooks/cerebellum_failure_signal.py``:
that hook already runs on every PostToolUse and already decides what counts
as a failure, so it also mirrors the failure (with its tool input) to
``.deepcode/upskill/failures.jsonl``. Keeping capture there means the hooks
declaration, and therefore the project-hook approval digest, does not change.

This script is the build half:

    list      pending failure fingerprints, newest first
    show      one full sample (input + result excerpt)
    new       scaffold a candidate SKILL.md (three sections + verify command)
    validate  run the candidate's ``verify`` command and record a hash-bound
              PASS/FAIL verdict
    promote   copy the candidate into .deepcode/skills/ — only when the
              verdict passed AND the SKILL.md hash still matches what was
              validated (edit-after-validate cannot slip through)

Validation is deliberately narrow: it runs the check the skill author wrote.
It proves the lesson's concrete assertion holds; it is NOT a full task replay
of the original failure. Say so in the skill and do not overclaim.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

try:  # pragma: no cover - the kernel is always present in this repo
    from core.agent_runtime.processes import hidden_console_kwargs
except Exception:  # noqa: BLE001 - standalone use must still work

    def hidden_console_kwargs() -> dict[str, Any]:
        if sys.platform == "win32":
            return {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)}
        return {}


UPSKILL_DIR = ".deepcode/upskill"
FAILURES_FILE = "failures.jsonl"
CANDIDATES_DIR = "candidates"
SKILLS_DIR = ".deepcode/skills"
SKILL_FILENAME = "SKILL.md"
VALIDATION_FILE = "validation.json"
MAX_VERIFY_TIMEOUT = 900
_SLUG_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
_TODO = "TODO"
_SECTIONS = (
    "## Domain Knowledge",
    "## Step-by-Step",
    "## Feedback & Lessons",
)


def _dirs(workspace: Path) -> tuple[Path, Path, Path]:
    base = workspace / UPSKILL_DIR
    return base, base / CANDIDATES_DIR, workspace / SKILLS_DIR


def _read_failures(workspace: Path) -> list[dict[str, Any]]:
    path = workspace / UPSKILL_DIR / FAILURES_FILE
    records: list[dict[str, Any]] = []
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return records
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if isinstance(record, dict) and record.get("fingerprint"):
            records.append(record)
    return records


def _grouped(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Newest record per fingerprint, with occurrence count and span."""
    groups: dict[str, dict[str, Any]] = {}
    for record in records:
        fp = str(record["fingerprint"])
        entry = groups.get(fp)
        if entry is None:
            groups[fp] = dict(record, count=1, first_ts=record.get("ts"))
            continue
        entry["count"] += 1
        entry["first_ts"] = min(
            entry.get("first_ts") or record.get("ts"), record.get("ts")
        )
        if float(record.get("ts") or 0) > float(entry.get("ts") or 0):
            keep = {k: v for k, v in entry.items() if k in ("count", "first_ts")}
            entry = dict(record, **keep)
            groups[fp] = entry
    return sorted(
        groups.values(), key=lambda item: float(item.get("ts") or 0), reverse=True
    )


def _preview(text: str, width: int = 110) -> str:
    flat = " ".join(str(text).split())
    return flat if len(flat) <= width else flat[: width - 1] + "…"


def cmd_list(workspace: Path, as_json: bool) -> int:
    groups = _grouped(_read_failures(workspace))
    if as_json:
        print(json.dumps(groups, ensure_ascii=False, indent=2))
        return 0
    if not groups:
        print("No captured failures. (Capture is active via the PostToolUse hook.)")
        return 0
    print(
        f"{'#':>3}  {'fingerprint':<16}  {'count':>5}  {'tool':<18}  last seen / excerpt"
    )
    for index, record in enumerate(groups, start=1):
        seen = time.strftime(
            "%m-%d %H:%M", time.localtime(float(record.get("ts") or 0))
        )
        print(
            f"{index:>3}  {record['fingerprint']:<16}  {record['count']:>5}  "
            f"{str(record.get('tool_name') or '?')[:18]:<18}  {seen}  "
            f"{_preview(record.get('result_excerpt') or '', 70)}"
        )
    return 0


def _find_record(workspace: Path, selector: str) -> dict[str, Any] | None:
    groups = _grouped(_read_failures(workspace))
    if selector.isdigit():
        index = int(selector)
        if 1 <= index <= len(groups):
            return groups[index - 1]
        return None
    for record in groups:
        if str(record.get("fingerprint", "")).startswith(selector):
            return record
    return None


def cmd_show(workspace: Path, selector: str) -> int:
    record = _find_record(workspace, selector)
    if record is None:
        print(f"No failure matches {selector!r}. Run `list` first.", file=sys.stderr)
        return 1
    print(json.dumps(record, ensure_ascii=False, indent=2))
    return 0


def _slugify(text: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return slug[:64].strip("-") or "upskill"


def _template(slug: str, description: str, source: str) -> str:
    safe_description = json.dumps(description, ensure_ascii=False)
    return f"""---
name: {slug}
description: {safe_description}
verify: 'python -c "import sys; sys.exit(0)"'
source_failure: {source}
---

# {slug}

> Replace the placeholder description and verify command with this lesson's
> specific trigger words and a concrete check. Keep the skill narrow: one
> recurring failure, one reusable procedure.

## Domain Knowledge

What the failing tool/environment actually does, and the fact that surprised
the agent (quote the error excerpt from `python scripts/upskill.py show`).

## Step-by-Step

1. First concrete action.
2. Second concrete action.
3. How to confirm success before moving on.

## Feedback & Lessons

- Root cause of the captured failure.
- The check that catches it next time.
- What NOT to generalize from this single sample.

## Verification

`verify` in the frontmatter is the check `scripts/upskill.py validate` runs.
It must fail on the old behaviour and pass on the fixed one. Verification is
hash-bound: editing SKILL.md after a PASS invalidates the verdict.
"""


def cmd_new(workspace: Path, slug: str, source: str, description: str) -> int:
    base, candidates, _ = _dirs(workspace)
    slug = _slugify(slug)
    if not _SLUG_RE.fullmatch(slug):
        print(f"invalid slug: {slug!r}", file=sys.stderr)
        return 1
    record = None
    if source:
        record = _find_record(workspace, source)
        if record is None:
            print(f"No failure matches {source!r}.", file=sys.stderr)
            return 1
        description = (
            description
            or f"Fix recurring {record.get('tool_name')} failure: {_preview(record.get('result_excerpt') or '', 60)}"
        )
    description = (
        description or "Distilled from a captured failure — edit before validating."
    )
    target = candidates / slug
    if target.exists():
        print(f"candidate already exists: {target}", file=sys.stderr)
        return 1
    target.mkdir(parents=True, exist_ok=True)
    (target / SKILL_FILENAME).write_text(
        _template(slug, description, record["fingerprint"] if record else ""),
        encoding="utf-8",
    )
    print(f"scaffolded {target / SKILL_FILENAME}")
    print("Fill the three sections + set a real `verify` command, then run:")
    print(f"  python scripts/upskill.py validate {slug}")
    return 0


def _split_frontmatter(text: str) -> tuple[dict[str, Any], str]:
    if not text.startswith("---"):
        raise ValueError("SKILL.md must open with a YAML frontmatter block")
    end = text.find("\n---", 3)
    if end < 0:
        raise ValueError("unterminated YAML frontmatter")
    import yaml

    metadata = yaml.safe_load(text[3:end]) or {}
    if not isinstance(metadata, dict):
        raise ValueError("frontmatter must be a mapping")
    return metadata, text[end + 4 :]


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def cmd_validate(workspace: Path, slug: str, timeout: int) -> int:
    _, candidates, _ = _dirs(workspace)
    path = candidates / slug / SKILL_FILENAME
    if not path.is_file():
        print(f"candidate not found: {path}", file=sys.stderr)
        return 1
    text = path.read_text(encoding="utf-8")
    try:
        metadata, body = _split_frontmatter(text)
    except ValueError as exc:
        print(f"frontmatter error: {exc}", file=sys.stderr)
        return 1
    verify = metadata.get("verify")
    if not isinstance(verify, str) or not verify.strip() or verify.strip() == _TODO:
        print("frontmatter needs a real `verify` command (not TODO)", file=sys.stderr)
        return 1
    description = str(metadata.get("description") or "")
    if not description.strip() or description.strip().startswith(_TODO):
        print("frontmatter needs a real `description` (not TODO)", file=sys.stderr)
        return 1
    missing = [section for section in _SECTIONS if section not in body]
    if missing:
        print(f"missing sections: {', '.join(missing)}", file=sys.stderr)
        return 1
    try:
        from core.skills.catalog import validate_skill_directory

        validate_skill_directory(candidates / slug)
    except Exception as exc:  # noqa: BLE001 - report, don't crash
        print(f"skill validation failed: {exc}", file=sys.stderr)
        return 1

    timeout = max(1, min(int(timeout), MAX_VERIFY_TIMEOUT))
    try:
        proc = subprocess.run(
            verify,
            shell=True,
            cwd=str(workspace),
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
            env={**os.environ, "PYTHONIOENCODING": "utf-8"},
            **hidden_console_kwargs(),
        )
        exit_code = proc.returncode
        output = (proc.stdout or "") + (proc.stderr or "")
    except subprocess.TimeoutExpired:
        exit_code = -1
        output = f"verify timed out after {timeout}s"
    except Exception as exc:  # noqa: BLE001 - a broken verify is a failed verify
        exit_code = -1
        output = f"verify could not run: {exc}"

    verdict = {
        "status": "passed" if exit_code == 0 else "failed",
        "exit_code": exit_code,
        "command": verify,
        "artifact_sha256": _sha256(path),
        "ts": time.time(),
        "output_tail": output[-4000:],
        "note": "Narrow check only: the author's own verify command, not a task replay.",
    }
    (candidates / slug / VALIDATION_FILE).write_text(
        json.dumps(verdict, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(f"{verdict['status'].upper()} (exit {exit_code})")
    if output.strip():
        print(output[-1200:])
    return 0 if exit_code == 0 else 1


def cmd_promote(workspace: Path, slug: str, force: bool) -> int:
    _, candidates, skills = _dirs(workspace)
    source_dir = candidates / slug
    skill_file = source_dir / SKILL_FILENAME
    if not skill_file.is_file():
        print(f"candidate not found: {skill_file}", file=sys.stderr)
        return 1
    verdict_path = source_dir / VALIDATION_FILE
    try:
        verdict = json.loads(verdict_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        print("no validation verdict; run `validate` first", file=sys.stderr)
        return 1
    if verdict.get("status") != "passed":
        print("last validation did not pass; refusing to promote", file=sys.stderr)
        return 1
    if verdict.get("artifact_sha256") != _sha256(skill_file):
        print(
            "SKILL.md changed after validation; run `validate` again before promoting",
            file=sys.stderr,
        )
        return 1
    target = skills / slug
    if target.exists() and not force:
        print(
            f"skill already exists: {target} (use --force to overwrite)",
            file=sys.stderr,
        )
        return 1
    if target.exists():
        shutil.rmtree(target)
    target.mkdir(parents=True, exist_ok=True)
    for item in source_dir.iterdir():
        if item.name in (VALIDATION_FILE, "promotion.json"):
            continue
        if item.is_file():
            shutil.copy2(item, target / item.name)
        elif item.is_dir():
            shutil.copytree(item, target / item.name)
    promotion = {
        "promoted_ts": time.time(),
        "artifact_sha256": verdict["artifact_sha256"],
        "verify": verdict.get("command"),
        "source_failure": _split_frontmatter(skill_file.read_text(encoding="utf-8"))[
            0
        ].get("source_failure"),
    }
    (source_dir / "promotion.json").write_text(
        json.dumps(promotion, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(f"promoted → {target}")
    print("New skills become visible on the next session (catalog snapshot).")
    return 0


def cmd_stats(workspace: Path) -> int:
    base, candidates, skills = _dirs(workspace)
    groups = _grouped(_read_failures(workspace))
    candidate_count = (
        sum(1 for p in candidates.iterdir() if p.is_dir()) if candidates.is_dir() else 0
    )
    skill_count = (
        sum(
            1 for p in skills.iterdir() if p.is_dir() and (p / SKILL_FILENAME).is_file()
        )
        if skills.is_dir()
        else 0
    )
    print(
        f"failures: {len(groups)} fingerprints ({sum(g['count'] for g in groups)} samples)"
    )
    print(f"candidates: {candidate_count}")
    print(f"skills total: {skill_count}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--workspace",
        type=Path,
        default=Path.cwd(),
        help="Workspace holding .deepcode/upskill (default: cwd, like the hook)",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_list = sub.add_parser("list", help="list captured failure fingerprints")
    p_list.add_argument("--json", action="store_true")

    p_show = sub.add_parser("show", help="show one sample by fingerprint or list index")
    p_show.add_argument("selector")

    p_new = sub.add_parser("new", help="scaffold a candidate skill")
    p_new.add_argument("slug")
    p_new.add_argument(
        "--from", dest="source", default="", help="fingerprint or list index"
    )
    p_new.add_argument("--description", default="")

    p_validate = sub.add_parser("validate", help="run the candidate's verify command")
    p_validate.add_argument("slug")
    p_validate.add_argument("--timeout", type=int, default=300)

    p_promote = sub.add_parser("promote", help="copy a validated candidate into skills")
    p_promote.add_argument("slug")
    p_promote.add_argument("--force", action="store_true")

    sub.add_parser("stats", help="counts")

    args = parser.parse_args(argv)
    workspace = args.workspace.resolve()
    if args.command == "list":
        return cmd_list(workspace, args.json)
    if args.command == "show":
        return cmd_show(workspace, args.selector)
    if args.command == "new":
        return cmd_new(workspace, args.slug, args.source, args.description)
    if args.command == "validate":
        return cmd_validate(workspace, args.slug, args.timeout)
    if args.command == "promote":
        return cmd_promote(workspace, args.slug, args.force)
    return cmd_stats(workspace)


if __name__ == "__main__":
    sys.exit(main())
