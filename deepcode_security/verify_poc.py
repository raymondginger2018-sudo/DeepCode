"""Executable proof-of-concept verification gate (CodeMender ``verify`` model).

A finding only becomes ``VERIFIED`` when an exploit script actually ran and
demonstrated the issue. The conventions mirror CodeMender's verify agent:

* the only entry point is ``<workspace>/.exploit/exploit.sh``;
* all artifacts live under ``.exploit/``; source files are never modified;
* confidence scale: ``0`` fixed/removed, ``1`` false positive, ``2-99``
  plausible/inconclusive, ``100`` exploit confirmed (``>= 70`` counts as
  confirmed);
* verdicts: ``VERIFIED`` / ``EXPLOIT_FAILED`` / ``DISMISSED``;
* ``report_finding`` requires non-empty ``title``, ``file_path``,
  ``vulnerability_type``, ``vulnerability_id``, ``vulnerable_snippet`` and
  ``analysis``, positive line numbers, and a severity from the 4-level set.

The runner executes the script with the hardened environment, a timeout, and a
working directory inside the workspace; stdout/stderr are captured and
sanitised before they are returned or stored.
"""

from __future__ import annotations

import os
import subprocess
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from core.harness.env_sanitize import scrubbed_parent_env
from core.harness.untrusted import sanitize_unicode

EXPLOIT_DIR = ".exploit"
EXPLOIT_SCRIPT = "exploit.sh"
SEVERITIES = ("CRITICAL", "HIGH", "MEDIUM", "LOW")
CONFIRMED_THRESHOLD = 70

REQUIRED_REPORT_FIELDS = (
    "title",
    "file_path",
    "vulnerability_type",
    "vulnerability_id",
    "vulnerable_snippet",
    "analysis",
)

_VERDICT_BY_STATUS = {
    "VERIFIED": "VERIFIED",
    "EXPLOIT_FAILED": "EXPLOIT_FAILED",
    "DISMISSED": "DISMISSED",
}


class PocConventionError(ValueError):
    """A reported finding or artifact violates the verify contract."""


def validate_report_finding(fields: Mapping[str, Any]) -> dict[str, Any]:
    """Validate and normalise a ``report_finding`` payload.

    Raises :class:`PocConventionError` for missing required fields, invalid
    line numbers or an unknown severity. Returns the normalised dict.
    """

    cleaned: dict[str, Any] = {}
    missing = [
        name
        for name in REQUIRED_REPORT_FIELDS
        if not str(fields.get(name, "") or "").strip()
    ]
    if missing:
        raise PocConventionError("missing required argument(s): " + ", ".join(missing))
    for name in REQUIRED_REPORT_FIELDS:
        cleaned[name] = sanitize_unicode(str(fields.get(name, "")).strip())
    severity = str(fields.get("severity", "") or "").strip().upper()
    if severity not in SEVERITIES:
        raise PocConventionError(
            f"unrecognized severity {severity!r} (want one of {', '.join(SEVERITIES)})"
        )
    cleaned["severity"] = severity
    try:
        start = int(fields.get("start_line", 0))
        end = int(fields.get("end_line", start))
    except (TypeError, ValueError) as exc:
        raise PocConventionError("start_line and end_line must be integers") from exc
    if start < 1:
        raise PocConventionError("invalid start_line: must be a positive integer")
    if end < start:
        raise PocConventionError(
            f"invalid end_line: must be an integer >= start_line {start}"
        )
    cleaned["start_line"] = start
    cleaned["end_line"] = end
    confidence = fields.get("confidence", 0)
    try:
        confidence = int(confidence)
    except (TypeError, ValueError) as exc:
        raise PocConventionError(
            "confidence must be an integer between 0 and 100"
        ) from exc
    if not 0 <= confidence <= 100:
        raise PocConventionError("confidence must be an integer between 0 and 100")
    cleaned["confidence"] = confidence
    return cleaned


def verdict_for_confidence(
    confidence: int, *, exploit_succeeded: bool | None = None
) -> str:
    """Map a confidence value (and optional exploit run result) to a status."""

    if confidence <= 1 and exploit_succeeded is not True:
        return "DISMISSED"
    if exploit_succeeded is False:
        return "EXPLOIT_FAILED"
    if exploit_succeeded is True or confidence >= CONFIRMED_THRESHOLD:
        return "VERIFIED"
    return "EXPLOIT_FAILED"


def exploit_dir(workspace: str | os.PathLike[str]) -> Path:
    return Path(workspace).resolve() / EXPLOIT_DIR


def exploit_script_path(workspace: str | os.PathLike[str]) -> Path:
    return exploit_dir(workspace) / EXPLOIT_SCRIPT


def validate_artifact_path(
    workspace: str | os.PathLike[str], path: str | os.PathLike[str]
) -> Path:
    """Resolve ``path`` and require it to stay inside ``<workspace>/.exploit``.

    Symlinks are resolved first so a link inside ``.exploit`` cannot point at
    a source file or anywhere else.
    """

    root = Path(workspace).resolve()
    exploit_root = (root / EXPLOIT_DIR).resolve()
    candidate = Path(path)
    if not candidate.is_absolute():
        candidate = root / candidate
    resolved = candidate.resolve()
    try:
        resolved.relative_to(exploit_root)
    except ValueError as exc:
        raise PocConventionError(
            f"writes outside {exploit_root} are rejected: {candidate}"
        ) from exc
    return resolved


def prepare_exploit_dir(workspace: str | os.PathLike[str]) -> Path:
    directory = exploit_dir(workspace)
    directory.mkdir(parents=True, exist_ok=True)
    return directory


@dataclass
class ExploitRun:
    ran: bool = False
    exit_code: int | None = None
    stdout: str = ""
    stderr: str = ""
    timed_out: bool = False
    reason: str = ""
    script: str = ""

    @property
    def succeeded(self) -> bool:
        return self.ran and not self.timed_out and self.exit_code == 0


def run_exploit(
    workspace: str | os.PathLike[str],
    *,
    timeout: int = 120,
    env_extra: Mapping[str, str] | None = None,
    max_output_chars: int = 20_000,
) -> ExploitRun:
    """Run ``.exploit/exploit.sh`` (if present) inside ``workspace``.

    The script is executed directly (no shell) with the scrubbed environment;
    stdout/stderr are capped and sanitised. A missing script yields
    ``ran=False`` with the reason (a finding then becomes EXPLOIT_FAILED).
    """

    root = Path(workspace).resolve()
    script = exploit_script_path(root)
    if not script.is_file():
        return ExploitRun(reason=f"no {EXPLOIT_SCRIPT} found in {EXPLOIT_DIR}")
    try:
        resolved = validate_artifact_path(root, script)
    except PocConventionError as exc:
        return ExploitRun(reason=str(exc))
    if resolved != script.resolve():
        return ExploitRun(reason="exploit script resolves outside .exploit")
    env = scrubbed_parent_env()
    env["DEEPCODE_WORKSPACE"] = str(root)
    env["EXPLOIT_DIR"] = str(resolved.parent)
    if env_extra:
        env.update({str(k): str(v) for k, v in env_extra.items()})
    command = [str(resolved)]
    if os.name == "nt":
        # .sh on Windows needs an interpreter. Use a POSIX relative path (a
        # drive-letter path's backslashes are escapes to bash) and a real
        # shell, never the WSL launcher stub.
        shell = _resolve_windows_bash()
        if shell is None:
            return ExploitRun(
                ran=False,
                script=str(resolved),
                reason="no POSIX shell found on Windows (set DEEPCODE_BASH)",
            )
        command = [shell, f"{EXPLOIT_DIR}/{EXPLOIT_SCRIPT}"]
    try:
        completed = subprocess.run(
            command,
            cwd=str(root),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            shell=False,
            check=False,
            stdin=subprocess.DEVNULL,
        )
    except subprocess.TimeoutExpired as exc:
        return ExploitRun(
            ran=True,
            timed_out=True,
            script=str(resolved),
            stdout=sanitize_unicode(_decode(exc.stdout))[:max_output_chars],
            stderr=sanitize_unicode(_decode(exc.stderr))[:max_output_chars],
            reason=f"exploit timed out after {timeout}s",
        )
    except OSError as exc:
        return ExploitRun(
            ran=False, script=str(resolved), reason=f"failed to start exploit: {exc}"
        )
    return ExploitRun(
        ran=True,
        exit_code=completed.returncode,
        stdout=sanitize_unicode(completed.stdout or "")[:max_output_chars],
        stderr=sanitize_unicode(completed.stderr or "")[:max_output_chars],
        script=str(resolved),
    )


def _resolve_windows_bash() -> str | None:
    """Find a real POSIX shell on Windows (not the WSL stub).

    ``C:\\Windows\\System32\\bash.exe`` is the WSL launcher, which fails on
    machines without a distro. Prefer an explicit override, then Git for
    Windows, then ``sh``.
    """

    import shutil

    override = os.environ.get("DEEPCODE_BASH", "").strip()
    candidates = [
        override,
        r"C:\Program Files\Git\bin\bash.exe",
        r"C:\Program Files\Git\usr\bin\bash.exe",
        r"C:\Program Files (x86)\Git\bin\bash.exe",
    ]
    for candidate in candidates:
        if candidate and Path(candidate).is_file():
            return candidate
    for name in ("sh", "bash"):
        found = shutil.which(name)
        if (
            found
            and "windowsapps" not in found.lower()
            and "system32" not in found.lower()
        ):
            return found
    return None


def _decode(value: bytes | str | None) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    return value


def evaluate_verification(
    workspace: str | os.PathLike[str],
    finding: Mapping[str, Any],
    *,
    timeout: int = 120,
    skip_exploit: bool = False,
) -> dict[str, Any]:
    """Run the exploit (unless skipped) and derive the finding verdict.

    Returns a dict with ``status`` (VERIFIED / EXPLOIT_FAILED / DISMISSED),
    ``confidence``, ``exploit`` (run summary) and ``reason``.
    """

    confidence = int(finding.get("confidence") or 0)
    if skip_exploit:
        status = "VERIFIED" if confidence >= CONFIRMED_THRESHOLD else "DISMISSED"
        return {
            "status": status,
            "confidence": confidence,
            "exploit": None,
            "reason": "exploit verification skipped",
        }
    run = run_exploit(workspace, timeout=timeout)
    if run.succeeded:
        return {
            "status": "VERIFIED",
            "confidence": max(confidence, 100),
            "exploit": {"exit_code": run.exit_code, "script": run.script},
            "reason": "exploit execution succeeded",
        }
    if not run.ran:
        status = verdict_for_confidence(confidence, exploit_succeeded=False)
        return {
            "status": status,
            "confidence": confidence,
            "exploit": None,
            "reason": run.reason or "exploit was not run",
        }
    return {
        "status": "EXPLOIT_FAILED",
        "confidence": confidence,
        "exploit": {
            "exit_code": run.exit_code,
            "timed_out": run.timed_out,
            "script": run.script,
            "stdout": (run.stdout or "")[-4000:],
            "stderr": (run.stderr or "")[-4000:],
        },
        "reason": run.reason or f"exploit exited with code {run.exit_code}",
    }


def source_tree_snapshot(workspace: str | os.PathLike[str]) -> dict[str, str]:
    """Content digests for source files outside ``.exploit`` (read-only check)."""

    import hashlib

    root = Path(workspace).resolve()
    digest: dict[str, str] = {}
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        try:
            relative = path.relative_to(root)
        except ValueError:
            continue
        if relative.parts and relative.parts[0] in {EXPLOIT_DIR, ".git"}:
            continue
        try:
            digest[relative.as_posix()] = hashlib.sha256(path.read_bytes()).hexdigest()
        except OSError:
            continue
    return digest


def assert_sources_untouched(
    before: Mapping[str, str], after: Mapping[str, str]
) -> list[str]:
    """List source paths changed between two snapshots (empty when clean)."""

    changed = [
        path for path in set(before) | set(after) if before.get(path) != after.get(path)
    ]
    return sorted(changed)


__all__ = [
    "CONFIRMED_THRESHOLD",
    "EXPLOIT_DIR",
    "EXPLOIT_SCRIPT",
    "REQUIRED_REPORT_FIELDS",
    "SEVERITIES",
    "ExploitRun",
    "PocConventionError",
    "assert_sources_untouched",
    "evaluate_verification",
    "exploit_dir",
    "exploit_script_path",
    "prepare_exploit_dir",
    "run_exploit",
    "source_tree_snapshot",
    "validate_artifact_path",
    "validate_report_finding",
    "verdict_for_confidence",
]
