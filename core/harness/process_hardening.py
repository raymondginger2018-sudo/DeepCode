"""Pre-main process self-hardening, modelled on Codex's ``process-hardening``.

Long-lived DeepCode processes (the CLI entry point and the background
service) hold provider credentials in memory.  A same-user process on the
same machine can read that memory through a debugger/physical-memory reader
(ptrace on Linux, ``task_for_pid`` on macOS) or harvest a core dump; and
dynamic-linker environment variables (``LD_PRELOAD``, ``DYLD_INSERT_LIBRARIES``
and friends) can inject code into the process before any Python runs.

This module applies the same cheap, fail-closed hardening Codex applies to its
own binaries, called at the top of :func:`deepcode.main` and the service
entry:

* Linux/Android: ``prctl(PR_SET_DUMPABLE, 0)`` (blocks same-user ptrace and
  makes the process non-dumpable), ``RLIMIT_CORE = 0``, strip ``LD_*``.
* macOS: ``ptrace(PT_DENY_ATTACH)``, ``RLIMIT_CORE = 0``, strip ``DYLD_*``.
* BSDs: ``RLIMIT_CORE = 0``, strip ``LD_*``.
* Windows: a no-op, like Codex — Windows has no equivalent cheap restriction
  to apply here (a debugger's attach still needs ``SeDebugPrivilege`` or a
  same-user token, and Job Objects already fence the sandbox backends).

Failure is fatal on Unix (Codex exits 5/6/7): running with hardening silently
skipped is worse than not starting.  ``DEEPCODE_PROCESS_HARDENING=0`` (or
``false``/``off``/``no``) opts out explicitly, which is what tests and some
embedded uses need.
"""

from __future__ import annotations

import ctypes
import errno
import os
import sys
from dataclasses import dataclass, field

__all__ = [
    "DANGEROUS_ENV_PREFIXES",
    "HARDENING_ENV_VAR",
    "ProcessHardeningError",
    "disable_process_dumping",
    "hardening_enabled",
    "pre_main_hardening",
    "remove_env_vars_with_prefix",
    "set_core_file_size_limit_to_zero",
]

HARDENING_ENV_VAR = "DEEPCODE_PROCESS_HARDENING"

# Exit codes mirror Codex's process-hardening crate so parallel documentation
# and logs mean the same thing on both products.
PRCTL_FAILED_EXIT_CODE = 5
PTRACE_DENY_ATTACH_FAILED_EXIT_CODE = 6
SET_RLIMIT_CORE_FAILED_EXIT_CODE = 7

_PR_SET_DUMPABLE = 4
_PT_DENY_ATTACH = 31

DANGEROUS_ENV_PREFIXES: dict[str, tuple[str, ...]] = {
    "linux": ("LD_",),
    "android": ("LD_",),
    "darwin": ("DYLD_",),
    "freebsd": ("LD_",),
    "openbsd": ("LD_",),
    "netbsd": ("LD_",),
}


class ProcessHardeningError(RuntimeError):
    """A hardening step failed; ``exit_code`` is the fatal exit status."""

    def __init__(self, message: str, *, exit_code: int) -> None:
        super().__init__(message)
        self.exit_code = exit_code


@dataclass
class HardeningReport:
    """What :func:`pre_main_hardening` applied (or why it did nothing)."""

    enabled: bool
    platform: str
    applied: list[str] = field(default_factory=list)
    removed_env: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {
            "enabled": self.enabled,
            "platform": self.platform,
            "applied": list(self.applied),
            "removedEnv": list(self.removed_env),
            "notes": list(self.notes),
        }


def hardening_enabled() -> bool:
    """Whether process self-hardening is on (default) or explicitly opted out."""

    raw = os.environ.get(HARDENING_ENV_VAR, "").strip().lower()
    if not raw:
        return True
    return raw not in {"0", "false", "off", "no"}


def remove_env_vars_with_prefix(
    prefix: str, environ: dict[str, str] | None = None
) -> list[str]:
    """Delete every variable whose name starts with ``prefix``; return the names.

    POSIX variable names are case-sensitive, matching Codex's byte-prefix
    check.  Removing them from the process environment keeps a ``dlopen``
    performed later (by Python's ``ctypes`` or a child) from honouring them
    even if the loader already ignored them at exec time.
    """

    target = os.environ if environ is None else environ
    removed = [key for key in list(target) if key.startswith(prefix)]
    for key in removed:
        target.pop(key, None)
    return removed


def _libc():
    return ctypes.CDLL(None, use_errno=True)


def disable_process_dumping() -> None:
    """Linux/Android: mark the process non-dumpable (blocks same-user ptrace)."""

    ctypes.set_errno(0)
    libc = _libc()
    result = libc.prctl(_PR_SET_DUMPABLE, 0, 0, 0, 0)
    if result != 0:
        code = ctypes.get_errno() or errno.EPERM
        raise ProcessHardeningError(
            f"prctl(PR_SET_DUMPABLE, 0) failed: {os.strerror(code)}",
            exit_code=PRCTL_FAILED_EXIT_CODE,
        )


def deny_ptrace_attach() -> None:
    """macOS: refuse debugger attachment for the life of the process."""

    ctypes.set_errno(0)
    libc = _libc()
    result = libc.ptrace(_PT_DENY_ATTACH, 0, None, 0)
    if result == -1:
        code = ctypes.get_errno() or errno.EPERM
        raise ProcessHardeningError(
            f"ptrace(PT_DENY_ATTACH) failed: {os.strerror(code)}",
            exit_code=PTRACE_DENY_ATTACH_FAILED_EXIT_CODE,
        )


def set_core_file_size_limit_to_zero() -> None:
    """Unix: forbid core dumps (defence in depth against memory disclosure)."""

    import resource

    try:
        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    except (OSError, ValueError) as exc:
        raise ProcessHardeningError(
            f"setrlimit(RLIMIT_CORE) failed: {exc}",
            exit_code=SET_RLIMIT_CORE_FAILED_EXIT_CODE,
        ) from exc


def _normalised_platform(platform_name: str | None = None) -> str:
    raw = (platform_name or sys.platform or "").strip().lower()
    if raw.startswith("linux"):
        return "linux"
    if raw.startswith("darwin"):
        return "darwin"
    if raw.startswith("freebsd"):
        return "freebsd"
    if raw.startswith("openbsd"):
        return "openbsd"
    if raw.startswith("netbsd"):
        return "netbsd"
    if raw.startswith("win"):
        return "win32"
    return raw


def pre_main_hardening(
    *,
    exit_on_failure: bool = True,
    platform_name: str | None = None,
    environ: dict[str, str] | None = None,
) -> HardeningReport:
    """Apply the platform's cheap process-hardening steps.

    Called before any command dispatch (and in the service entry) so the
    process is hardened before it reads configuration or credentials.  With
    ``exit_on_failure=True`` a failed step prints ``ERROR: ...`` to stderr and
    raises ``SystemExit`` with Codex's exit code; with ``False`` it raises
    :class:`ProcessHardeningError` instead (tests, embedders).  Windows and
    unknown platforms are a no-op, exactly like Codex.
    """

    name = _normalised_platform(platform_name)
    report = HardeningReport(enabled=hardening_enabled(), platform=name)
    if not report.enabled:
        report.notes.append(f"disabled by {HARDENING_ENV_VAR}")
        return report

    try:
        if name in {"linux", "android"}:
            disable_process_dumping()
            report.applied.append("disable_process_dumping")
            set_core_file_size_limit_to_zero()
            report.applied.append("core_file_size_limit_zero")
        elif name == "darwin":
            deny_ptrace_attach()
            report.applied.append("deny_ptrace_attach")
            set_core_file_size_limit_to_zero()
            report.applied.append("core_file_size_limit_zero")
        elif name in {"freebsd", "openbsd", "netbsd"}:
            set_core_file_size_limit_to_zero()
            report.applied.append("core_file_size_limit_zero")
        else:
            report.notes.append(
                "no cheap process-level hardening step on this platform (no-op)"
            )
            return report

        prefixes = DANGEROUS_ENV_PREFIXES.get(name, ())
        for prefix in prefixes:
            removed = remove_env_vars_with_prefix(prefix, environ)
            report.removed_env.extend(removed)
            if removed:
                report.applied.append(f"strip_{prefix}*")
    except ProcessHardeningError as exc:
        if exit_on_failure:
            print(f"ERROR: {exc}", file=sys.stderr)
            raise SystemExit(exc.exit_code) from exc
        raise
    return report
