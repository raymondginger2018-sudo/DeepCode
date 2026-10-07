"""Platform sandbox command wrapping (mechanism only).

Given a shell command and a :class:`SandboxPolicy`, produce an equivalent
command that runs confined to a set of writable roots. Three backends:

* **macOS** — ``sandbox-exec`` (seatbelt) with a generated ``.sbpl`` policy
  that is **closed-by-default** (``(deny default)``, Chrome-inspired, C4b):
  it denies everything, then re-grants only the narrow set a build needs
  (process spawn, a curated sysctl allowlist, IPC for Python multiproc /
  OpenMP, PTYs, user prefs), plus broad reads and writes confined to the
  policy's roots (and ``/tmp``). The binary is referenced by its absolute
  path (``/usr/bin/sandbox-exec``) to defend against PATH injection.
* **Linux** — ``bwrap`` (bubblewrap): mount-namespace isolation — bind the
  filesystem read-only, bind writable roots read-write, fresh ``/tmp``,
  ``--unshare-net`` for no network.
* **Windows** — ``job``: a Windows Job Object with
  ``JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`` provides process-tree isolation and
  lifetime management (no orphaned descendants survive the wrapper). The
  inner command is launched through ``core.harness.windows_sandbox``, the
  same wrapper pattern as the other backends.

Honest boundary: the reference agent adds seccomp-bpf + Landlock on Linux;
those are kernel facilities Python cannot install from userspace, so DeepCode
relies on bubblewrap's namespaces (a real, standard isolation primitive) rather
than faking an equivalent. On Windows, a userspace write-fence (like seatbelt's
or bubblewrap's) needs disk quotas or an AppContainer/SILO; the Job Object
backend intentionally does not fake it — it provides process-tree isolation and
leaves write restriction to explicit approval.

If no backend is available :func:`sandbox_backend` returns ``"none"`` and
:func:`wrap_shell_command` returns the command unchanged — callers must decide
whether to degrade to approval-first. This module never raises for an
unsupported platform; it degrades.

Network is denied by default (``allow_network=False``) on the seatbelt and
bwrap backends; the Windows Job Object backend does not gate the network
(honest boundary above).

Command *strings* are run through :func:`default_shell`, which resolves a real
interpreter instead of assuming a POSIX layout (``/bin/bash`` cannot be spawned
by native Windows Python). Set ``DEEPCODE_SHELL`` to pin a specific shell.
"""

from __future__ import annotations

import os
import platform
import shutil
import tempfile
from dataclasses import dataclass, field
from functools import lru_cache

# Absolute path — never resolved via PATH (PATH-injection defense).
_MACOS_SANDBOX_EXEC = "/usr/bin/sandbox-exec"

# Shell used to run command *strings*. ``/bin/bash`` is a path relative to a POSIX
# filesystem root, so it is only meaningful where such a root exists. Native
# Windows Python does not honour an MSYS mount table: ``/bin/bash`` resolves to a
# literal ``C:\bin\bash`` that does not exist, so the spawn fails with
# ``WinError 2`` *before* the shell ever reads the command — leaving the bash tool
# unusable on Windows (both with the sandbox on, where the job wrapper cannot
# start the inner command, and off, where the spawn itself fails). Probe a real
# interpreter instead of assuming a POSIX layout.
_POSIX_SHELL = "/bin/bash"
_SHELL_ENV_VAR = "DEEPCODE_SHELL"


@lru_cache(maxsize=1)
def _probe_shell() -> str:
    """Best executable shell for this platform, probed once per process."""
    if os.name != "nt":
        return _POSIX_SHELL
    # Git for Windows ships bash outside the POSIX layout (…\Git\usr\bin\bash.exe);
    # PATH lookup is the only portable way to find it.
    for candidate in ("bash", "sh"):
        found = shutil.which(candidate)
        if found:
            return found
    # Nothing usable found. Keep the POSIX default rather than silently
    # substituting a different shell language: the failure then surfaces at the
    # spawn site with the offending path in the message.
    return _POSIX_SHELL


def default_shell() -> str:
    """Resolve the shell used to run command strings.

    ``DEEPCODE_SHELL`` wins when set — an explicit override for a bash that PATH
    cannot see (WSL interop, a portable Git, a different MSYS root). Otherwise a
    real interpreter is probed: ``/bin/bash`` on POSIX, and a PATH-resolved
    ``bash``/``sh`` on Windows, where a bare ``/bin/bash`` cannot be spawned.
    """
    override = os.environ.get(_SHELL_ENV_VAR, "").strip()
    if override:
        return override
    return _probe_shell()


@dataclass(frozen=True)
class SandboxPolicy:
    """What a sandboxed command may write to and whether it has network.

    ``writable_roots`` are absolute directories the command may modify;
    everything else on disk is read-only. Reads are unrestricted (agents
    routinely need to read system headers, site-packages, etc.).
    """

    writable_roots: tuple[str, ...] = ()
    allow_network: bool = False

    @classmethod
    def for_workspace(
        cls, workspace: str | os.PathLike[str], *, allow_network: bool = False
    ) -> SandboxPolicy:
        root = os.path.abspath(str(workspace))
        return cls(writable_roots=(root,), allow_network=allow_network)

    def normalized_roots(self) -> list[str]:
        return [os.path.abspath(r) for r in self.writable_roots if r]


def sandbox_backend() -> str:
    """Return the active backend: ``"seatbelt"`` | ``"bwrap"`` | ``"job"`` | ``"none"``."""
    system = platform.system()
    if system == "Darwin" and os.path.exists(_MACOS_SANDBOX_EXEC):
        return "seatbelt"
    if system == "Linux" and shutil.which("bwrap"):
        return "bwrap"
    if system == "Windows":
        # The Job Object launcher is pure ctypes/stdlib; always available on
        # native Windows. Exposed as an opt-in backend so callers that need a
        # strict write-fence can still force approval-first degradation.
        return "job"
    return "none"


# Closed-by-default (deny default) seatbelt base, aligned with the reference
# agent's Chrome-inspired policy (C4b hardening). Unlike an ``(allow default)``
# write-fence — which lets a command do anything except write outside its roots
# — this denies *everything* and re-grants only the narrow set a build actually
# needs (process spawn, a curated sysctl allowlist, IPC for Python multiproc/
# OpenMP, PTYs, user prefs). File reads, workspace writes, and (optional)
# network are layered on top in ``_seatbelt_profile``.
_SEATBELT_BASE_POLICY = r"""(version 1)

; Chrome-inspired closed-by-default sandbox policy.

; start with closed-by-default
(deny default)

; child processes inherit the policy of their parent
(allow process-exec)
(allow process-fork)
(allow signal (target same-sandbox))

; process-info
(allow process-info* (target same-sandbox))

(allow file-write-data
  (require-all
    (path "/dev/null")
    (vnode-type CHARACTER-DEVICE)))

; sysctls permitted.
(allow sysctl-read
  (sysctl-name "hw.activecpu")
  (sysctl-name "hw.busfrequency_compat")
  (sysctl-name "hw.byteorder")
  (sysctl-name "hw.cacheconfig")
  (sysctl-name "hw.cachelinesize_compat")
  (sysctl-name "hw.cpufamily")
  (sysctl-name "hw.cpufrequency_compat")
  (sysctl-name "hw.cputype")
  (sysctl-name "hw.l1dcachesize_compat")
  (sysctl-name "hw.l1icachesize_compat")
  (sysctl-name "hw.l2cachesize_compat")
  (sysctl-name "hw.l3cachesize_compat")
  (sysctl-name "hw.logicalcpu_max")
  (sysctl-name "hw.machine")
  (sysctl-name "hw.model")
  (sysctl-name "hw.memsize")
  (sysctl-name "hw.ncpu")
  (sysctl-name "hw.nperflevels")
  ; CPU feature detection; fingerprinting is not a concern here.
  (sysctl-name-prefix "hw.optional.arm.")
  (sysctl-name-prefix "hw.optional.armv8_")
  (sysctl-name "hw.packages")
  (sysctl-name "hw.pagesize_compat")
  (sysctl-name "hw.pagesize")
  (sysctl-name "hw.physicalcpu")
  (sysctl-name "hw.physicalcpu_max")
  (sysctl-name "hw.logicalcpu")
  (sysctl-name "hw.cpufrequency")
  (sysctl-name "hw.tbfrequency_compat")
  (sysctl-name "hw.vectorunit")
  (sysctl-name "machdep.cpu.brand_string")
  (sysctl-name "kern.argmax")
  (sysctl-name "kern.hostname")
  (sysctl-name "kern.maxfilesperproc")
  (sysctl-name "kern.maxproc")
  (sysctl-name "kern.osproductversion")
  (sysctl-name "kern.osrelease")
  (sysctl-name "kern.ostype")
  (sysctl-name "kern.osvariant_status")
  (sysctl-name "kern.osversion")
  (sysctl-name "kern.secure_kernel")
  (sysctl-name "kern.usrstack64")
  (sysctl-name "kern.version")
  (sysctl-name "sysctl.proc_cputype")
  (sysctl-name "vm.loadavg")
  (sysctl-name-prefix "hw.perflevel")
  (sysctl-name-prefix "kern.proc.pgrp.")
  (sysctl-name-prefix "kern.proc.pid.")
  (sysctl-name-prefix "net.routetable.")
)

; Allow Java to read some CPU info (misclassified as a "write").
(allow sysctl-write
  (sysctl-name "kern.grade_cputype"))

; IOKit
(allow iokit-open
  (iokit-registry-entry-class "RootDomainUserClient")
)

; needed to look up user info
(allow mach-lookup
  (global-name "com.apple.system.opendirectoryd.libinfo")
)

; Needed for Python multiprocessing on macOS for the SemLock
(allow ipc-posix-sem)

; Needed for PyTorch/libomp on macOS to register OpenMP runtimes.
(allow ipc-posix-shm-read-data
  ipc-posix-shm-write-create
  ipc-posix-shm-write-unlink
  (ipc-posix-name-regex #"^/__KMP_REGISTERED_LIB_[0-9]+$"))

(allow mach-lookup
  (global-name "com.apple.PowerManagement.control")
)

; allow openpty()
(allow pseudo-tty)
(allow file-read* file-write* file-ioctl (literal "/dev/ptmx"))
(allow file-read* file-write*
  (require-all
    (regex #"^/dev/ttys[0-9]+")
    (extension "com.apple.sandbox.pty")))
(allow file-ioctl (regex #"^/dev/ttys[0-9]+"))

; allow readonly user preferences
(allow ipc-posix-shm-read* (ipc-posix-name-prefix "apple.cfprefs."))
(allow mach-lookup
  (global-name "com.apple.cfprefsd.daemon")
  (global-name "com.apple.cfprefsd.agent")
  (local-name "com.apple.cfprefsd.agent"))
(allow user-preference-read)
"""

# Appended only when the policy permits network. Re-grants outbound/inbound
# plus the DNS/TLS platform lookups a real connection needs under deny-default.
_SEATBELT_NETWORK_POLICY = r"""
; network (only when allow_network)
(allow network-outbound)
(allow network-inbound)
(allow system-socket)
(allow mach-lookup
  (global-name "com.apple.SystemConfiguration.DNSConfiguration")
  (global-name "com.apple.SystemConfiguration.configd")
  (global-name "com.apple.SecurityServer")
  (global-name "com.apple.networkd")
  (global-name "com.apple.ocspd")
  (global-name "com.apple.trustd.agent")
  (global-name "com.apple.bsd.dirhelper")
  (global-name "com.apple.system.opendirectoryd.membership"))
"""


def _seatbelt_profile(policy: SandboxPolicy) -> str:
    """Deny-by-default seatbelt (.sbpl): the curated base + broad reads + writes
    to ephemeral/device areas and the policy's roots + optional network."""
    parts = [
        _SEATBELT_BASE_POLICY.rstrip(),
        "",
        "; broad read-only filesystem access (agents read headers, deps, etc.)",
        "(allow file-read*)",
        "",
        "; writable: ephemeral / device areas a build needs",
        '(allow file-write* (subpath "/tmp"))',
        '(allow file-write* (subpath "/private/tmp"))',
        '(allow file-write* (subpath "/private/var/folders"))',
        '(allow file-write* (literal "/dev/null"))',
        '(allow file-write* (literal "/dev/stdout"))',
        '(allow file-write* (literal "/dev/stderr"))',
        '(allow file-write-data (regex #"^/dev/tty"))',
        "",
        "; writable: the policy's workspace roots",
    ]
    for root in policy.normalized_roots():
        escaped = root.replace("\\", "\\\\").replace('"', '\\"')
        parts.append(f'(allow file-write* (subpath "{escaped}"))')
    if policy.allow_network:
        parts.append(_SEATBELT_NETWORK_POLICY.rstrip())
    return "\n".join(parts) + "\n"


def _write_seatbelt_profile(policy: SandboxPolicy) -> str:
    """Write the profile to a temp file and return its path (caller cleans up)."""
    fd, path = tempfile.mkstemp(prefix="deepcode-sb-", suffix=".sbpl")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(_seatbelt_profile(policy))
    except Exception:
        os.unlink(path)
        raise
    return path


@dataclass
class WrappedCommand:
    """A sandboxed command plus any temp artifact to clean up after run."""

    argv: list[str]
    cleanup_path: str | None = None
    backend: str = "none"
    extra_env: dict[str, str] = field(default_factory=dict)

    def cleanup(self) -> None:
        if self.cleanup_path and os.path.exists(self.cleanup_path):
            try:
                os.unlink(self.cleanup_path)
            except OSError:
                pass


def wrap_argv_command(
    inner_argv: list[str],
    policy: SandboxPolicy,
) -> WrappedCommand:
    """Wrap an already-tokenized command (argv list) inside the sandbox.

    Use this for commands that aren't a shell string — e.g. running an
    interpreter on a script file (``[sys.executable, "/tmp/x.py"]``). When
    no backend is available the inner argv is returned unchanged with
    ``backend="none"`` (caller degrades safely).
    """
    backend = sandbox_backend()

    if backend == "seatbelt":
        profile_path = _write_seatbelt_profile(policy)
        argv = [_MACOS_SANDBOX_EXEC, "-f", profile_path, *inner_argv]
        return WrappedCommand(argv=argv, cleanup_path=profile_path, backend=backend)

    if backend == "bwrap":
        argv = ["bwrap", "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc"]
        argv += ["--tmpfs", "/tmp"]
        for root in policy.normalized_roots():
            if os.path.exists(root):
                argv += ["--bind", root, root]
        if not policy.allow_network:
            argv += ["--unshare-net"]
        argv += ["--die-with-parent", *inner_argv]
        return WrappedCommand(argv=argv, backend=backend)

    if backend == "job":
        # Windows Job Object launcher: same wrapper pattern as seatbelt/bwrap, but
        # launched by *file path* rather than ``-m core.harness.windows_sandbox``.
        # The ``-m`` form needs the repo root on ``sys.path``, so it only resolved when
        # the caller's cwd happened to be the repo; measured 2026-09-27, from any other
        # cwd it died with ``ModuleNotFoundError: No module named 'core'`` and rc=1, i.e.
        # sandboxing failed exactly where it is most needed — a shell whose cwd walked
        # away from the checkout.  ``windows_sandbox.py`` imports only the stdlib, so an
        # absolute path resolves from anywhere.  It creates a KILL_ON_JOB_CLOSE job,
        # spawns the inner command into it suspended, and resumes it — the whole process
        # tree dies with the wrapper.
        import sys as _sys

        argv = [
            _sys.executable,
            os.path.join(
                os.path.dirname(os.path.abspath(__file__)), "windows_sandbox.py"
            ),
            "--",
            *inner_argv,
        ]
        return WrappedCommand(argv=argv, backend=backend)

    return WrappedCommand(argv=list(inner_argv), backend="none")


def wrap_shell_command(
    command: str,
    policy: SandboxPolicy,
    *,
    shell: str | None = None,
) -> WrappedCommand:
    """Wrap a shell ``command`` string so it runs inside the sandbox.

    Returns a :class:`WrappedCommand`. When no backend is available the
    argv falls back to ``[shell, -c, command]`` with ``backend="none"`` —
    the caller is responsible for degrading safely (e.g. requiring approval
    or refusing network-touching commands).

    ``shell`` defaults to :func:`default_shell`. Pass a value only to pin a
    specific interpreter (the sandbox design notes say the shell path is part of
    the argv contract, so tests and non-POSIX callers may want it explicit).
    """
    return wrap_argv_command([shell or default_shell(), "-c", command], policy)


def sandbox_available() -> bool:
    return sandbox_backend() != "none"


def sandbox_enabled(configured: bool | None = None) -> bool:
    """Resolve whether command sandboxing is enabled.

    ``DEEPCODE_SANDBOX`` accepts ``0``/``false``/``off``/``no`` to disable;
    any other *non-empty* value enables it.  When the variable is absent,
    ``configured`` is used, falling back to the legacy default (enabled).
    Keeping environment resolution here preserves the public escape hatch
    while allowing a frozen execution profile to pass an explicit decision to
    :func:`build_exec_command`.

    The explicit Full Access profile also disables the permission engine's
    sensitive-path protection; legacy sandbox toggles do not.
    """
    raw = os.environ.get("DEEPCODE_SANDBOX", "").strip().lower()
    if raw:
        return raw not in ("0", "false", "off", "no")
    return True if configured is None else configured


def build_exec_command(
    *,
    command: str | None = None,
    argv: list[str] | None = None,
    workspace: str | os.PathLike[str],
    allow_network: bool = True,
    shell: str | None = None,
    enabled: bool | None = None,
) -> WrappedCommand:
    """Build the (possibly sandboxed) command a tool executor should run.

    Exactly one of ``command`` (shell string) or ``argv`` (token list) must
    be given. Applies the workspace write-fence when sandboxing is enabled
    and a backend is available; otherwise returns the bare command flagged
    ``backend="none"``/``"disabled"`` so the caller can log the degradation.

    ``allow_network`` defaults to ``True``: coding tasks routinely need pip /
    downloads, so the executor keeps the filesystem write-fence (the high-
    value, low-breakage protection) while leaving the network open. Callers
    that want strict isolation pass ``allow_network=False``.

    ``shell`` defaults to :func:`default_shell` — resolved rather than assumed,
    because a hard-coded ``/bin/bash`` cannot be spawned by native Windows
    Python (see the module-level note). It is resolved once here so both the
    sandboxed and the unsandboxed path are guaranteed to use the same
    interpreter; a value passed in is never rewritten.
    """
    if (command is None) == (argv is None):
        raise ValueError("provide exactly one of command= or argv=")

    resolved_shell = shell or default_shell()

    # ``enabled`` is the immutable per-execution value used by product access
    # presets.  ``None`` intentionally retains the legacy env/default behavior
    # for direct embedders that have not adopted ExecutionSecurityProfile yet.
    effective_enabled = sandbox_enabled() if enabled is None else enabled
    if not effective_enabled:
        bare = (
            [resolved_shell, "-c", command] if command is not None else list(argv or [])
        )
        return WrappedCommand(argv=bare, backend="disabled")

    policy = SandboxPolicy.for_workspace(workspace, allow_network=allow_network)
    if command is not None:
        return wrap_shell_command(command, policy, shell=resolved_shell)
    return wrap_argv_command(list(argv or []), policy)


#: Backends that confine writes to the policy's writable roots. The Job Object
#: backend deliberately does not (see the module docstring): it isolates the
#: process tree but leaves the filesystem open, so callers must not advertise a
#: write-fence on Windows.
_WRITE_FENCING_BACKENDS = frozenset({"seatbelt", "bwrap"})


def fences_writes(backend: str | None = None) -> bool:
    """Whether the active backend actually confines writes to the workspace.

    ``backend`` lets a caller that has *already* resolved the backend ask about
    that value instead of re-probing the environment. Without it a report could
    name one backend and describe the confinement of another, which is the whole
    failure this predicate exists to prevent.
    """
    return (backend or sandbox_backend()) in _WRITE_FENCING_BACKENDS


def describe_backend() -> str:
    """Human-readable one-liner for logs/prompts."""
    backend = sandbox_backend()
    return {
        "seatbelt": "macOS seatbelt (sandbox-exec)",
        "bwrap": "Linux bubblewrap (bwrap)",
        "job": "Windows Job Object (process-tree isolation)",
        "none": "no sandbox (degraded: approval-first)",
    }[backend]
