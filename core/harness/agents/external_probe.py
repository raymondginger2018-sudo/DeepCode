"""Read-only preflight for external CLI sub-agent backends.

`run_external_subagent` already fails loud when a CLI is missing, but a CLI
that is installed yet broken (bad version, unusable temp directory, read-only
workspace) only fails after the task has started.  This module is the cheap
check in front of that spawn: resolve the executable, ask for ``--version``,
and prove the scratch directory the answer file needs is writable.  It never
calls a model and never starts an agent turn.

What it deliberately does not prove: authentication, model access, quota, or
that the CLI's session/approval semantics work.  A version string is not a
login.  ``--workspace`` adds the one filesystem check the backend needs; a
real ``--probe`` is left to the caller and must be explicit because it spends
model calls.

Usage::

    python -m core.harness.agents.external_probe --workspace .
    python -m core.harness.agents.external_probe codex --json
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from core.harness.agents.external_backend import (
    BACKENDS,
    ExternalBackendError,
    resolve_backend,
)
from core.agent_runtime.processes import hidden_console_kwargs

__all__ = [
    "ExternalBackendProbe",
    "ProbeCheck",
    "main",
    "probe_all",
    "probe_external_backend",
]


@dataclass(frozen=True)
class ProbeCheck:
    name: str
    ok: bool
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {"name": self.name, "ok": self.ok, "detail": self.detail}


@dataclass(frozen=True)
class ExternalBackendProbe:
    backend: str
    ok: bool
    executable: str | None
    checks: tuple[ProbeCheck, ...]
    warnings: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "backend": self.backend,
            "ok": self.ok,
            "executable": self.executable,
            "checks": [check.to_dict() for check in self.checks],
            "warnings": list(self.warnings),
        }


def _version_check(executable: str, timeout_s: float) -> ProbeCheck:
    try:
        completed = subprocess.run(
            [executable, "--version"],
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
            stdin=subprocess.DEVNULL,
            **hidden_console_kwargs(),
        )
    except subprocess.TimeoutExpired:
        return ProbeCheck("version", False, f"--version timed out after {timeout_s:g}s")
    except OSError as exc:
        return ProbeCheck("version", False, f"--version failed: {exc}")
    text = (completed.stdout or completed.stderr or "").strip()
    first = text.splitlines()[0][:200] if text else ""
    if completed.returncode != 0:
        return ProbeCheck(
            "version",
            False,
            f"--version exited {completed.returncode}: {first or '(no output)'}",
        )
    if not first:
        return ProbeCheck("version", False, "--version produced no output")
    return ProbeCheck("version", True, first)


def _temp_check() -> ProbeCheck:
    try:
        with tempfile.TemporaryDirectory(prefix="deepcode-probe-") as tmp:
            path = Path(tmp) / "probe.txt"
            path.write_text("ok", encoding="utf-8")
            if path.read_text(encoding="utf-8") != "ok":
                return ProbeCheck("temp", False, "temporary file did not round-trip")
            path.unlink()
    except OSError as exc:
        return ProbeCheck("temp", False, f"temporary directory is not writable: {exc}")
    return ProbeCheck("temp", True, "temporary directory is writable")


def _workspace_check(workspace: str | Path) -> ProbeCheck:
    root = Path(workspace)
    if not root.is_dir():
        return ProbeCheck("workspace", False, f"not a directory: {root}")
    if not os.access(root, os.W_OK):
        return ProbeCheck("workspace", False, f"not writable: {root}")
    return ProbeCheck("workspace", True, str(root))


def probe_external_backend(
    name: str,
    *,
    workspace: str | Path | None = None,
    timeout_s: float = 5.0,
) -> ExternalBackendProbe:
    """Check one external CLI without calling a model.

    Returns a structured probe instead of raising: a missing or broken CLI is
    the expected input to a doctor command, not an exceptional condition.
    """
    try:
        cli = resolve_backend(name)
    except ExternalBackendError as exc:
        return ExternalBackendProbe(
            backend=name,
            ok=False,
            executable=None,
            checks=(ProbeCheck("backend", False, str(exc)),),
            warnings=(),
        )

    checks: list[ProbeCheck] = [ProbeCheck("backend", True, cli.name)]
    executable = shutil.which(cli.executable)
    if executable is None:
        checks.append(
            ProbeCheck("executable", False, f"{cli.executable!r} not found on PATH")
        )
        return ExternalBackendProbe(
            backend=name,
            ok=False,
            executable=None,
            checks=tuple(checks),
            warnings=(
                "the CLI is not installed; this probe did not start a model turn",
            ),
        )
    checks.append(ProbeCheck("executable", True, executable))
    checks.append(_version_check(executable, timeout_s))
    checks.append(_temp_check())
    if workspace is not None:
        checks.append(_workspace_check(workspace))

    warnings = [
        (
            "version/temp checks only; authentication and model access are not "
            "verified. Run a real task to verify them."
        ),
    ]
    if workspace is None:
        warnings.append("workspace not checked; pass --workspace to include it.")
    return ExternalBackendProbe(
        backend=name,
        ok=all(check.ok for check in checks),
        executable=executable,
        checks=tuple(checks),
        warnings=tuple(warnings),
    )


def probe_all(
    backends: list[str] | None = None,
    *,
    workspace: str | Path | None = None,
    timeout_s: float = 5.0,
) -> list[ExternalBackendProbe]:
    """Probe every named backend, or every registered backend when omitted."""
    names = list(backends) if backends else sorted(BACKENDS)
    return [
        probe_external_backend(name, workspace=workspace, timeout_s=timeout_s)
        for name in names
    ]


def _format_text(probes: list[ExternalBackendProbe]) -> str:
    lines: list[str] = []
    for probe in probes:
        lines.append(
            f"{probe.backend:<14} {'ok' if probe.ok else 'FAIL'}  "
            f"executable={probe.executable or '-'}"
        )
        for check in probe.checks:
            lines.append(
                f"  {'ok' if check.ok else 'FAIL':<4} {check.name:<10} {check.detail}"
            )
        for warning in probe.warnings:
            lines.append(f"  note  {warning}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m core.harness.agents.external_probe",
        description="Read-only preflight for external CLI sub-agent backends.",
    )
    parser.add_argument(
        "backends",
        nargs="*",
        help="Backend names to probe (default: every registered backend)",
    )
    parser.add_argument("--workspace", help="Also check this workspace is writable")
    parser.add_argument("--timeout", type=float, default=5.0, help="Version timeout")
    parser.add_argument("--json", action="store_true", help="Emit JSON")
    args = parser.parse_args(argv)
    if args.timeout <= 0:
        parser.error("--timeout must be positive")

    probes = probe_all(
        args.backends or None,
        workspace=args.workspace,
        timeout_s=args.timeout,
    )
    if args.json:
        print(json.dumps([probe.to_dict() for probe in probes], indent=2))
    else:
        print(_format_text(probes))
    return 0 if all(probe.ok for probe in probes) else 1


if __name__ == "__main__":
    sys.exit(main())
