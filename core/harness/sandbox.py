"""Platform sandbox command wrapping (mechanism only).

Given a shell command and a :class:`SandboxPolicy`, produce an equivalent
command that runs confined to a set of writable roots. Backends:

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
  same wrapper pattern as the other backends. When the policy denies the
  network (or filters it by domain) an :class:`~core.harness.network_sandbox.EgressProxy`
  is started in the parent and handed to the child through the proxy
  environment variables.
* **Windows (opt-in)** — ``sandbox-user``: the command runs as a dedicated
  local user whose NTFS grants cover the workspace only, so writes elsewhere
  are denied by the OS. Setup is a one-time elevated step
  (``deepcode sandbox-user setup``); the token is an ordinary user token, so
  pipes, PowerShell, node and git behave normally. The launcher
  (``core.harness.windows_sandbox_user``) fails closed when setup is
  incomplete. The egress gate is the same loopback proxy as ``job``.

Honest boundary: the reference agent adds seccomp-bpf + Landlock on Linux;
those are kernel facilities Python cannot install from userspace, so DeepCode
relies on bubblewrap's namespaces (a real, standard isolation primitive) rather
than faking an equivalent. On Windows, the Job Object backend intentionally
does not fake a write-fence — it provides process-tree isolation and leaves
write restriction to explicit approval. The opt-in ``sandbox-user`` backend
is the real fence there: NTFS grants on a separate local account (see
:mod:`core.harness.sandbox_user`). The Windows network gate on either backend
is a loopback filtering proxy: it confines clients that honour the proxy
variables, not raw sockets (see :mod:`core.harness.network_sandbox`).

If no backend is available :func:`sandbox_backend` returns ``"none"`` and
:func:`wrap_shell_command` returns the command unchanged — callers must decide
whether to degrade to approval-first. This module never raises for an
unsupported platform; it degrades.

Network is denied by default (``allow_network=False``) on the seatbelt and
bwrap backends. The Windows Job Object backend gates it through the loopback
proxy in :mod:`core.harness.network_sandbox` (best effort: proxy-aware clients
only — raw sockets bypass it).

Command *strings* are run through :func:`default_shell`, which resolves a real
interpreter instead of assuming a POSIX layout (``/bin/bash`` cannot be spawned
by native Windows Python). Set ``DEEPCODE_SHELL`` to pin a specific shell.
"""

from __future__ import annotations

import glob
import os
import platform
import shutil
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from loguru import logger

from core.harness.network_sandbox import EgressProxy, NetworkPolicy, SecretBinding
from core.harness.permissions import (
    public_files_in_sensitive_locations,
    sensitive_locations_with_env,
)
from core.platform_compat import script_command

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

_WINDOWS_JOB_LAUNCHER = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "windows_sandbox.py"
)
_WINDOWS_USER_LAUNCHER = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "windows_sandbox_user.py"
)


def _is_wsl_launcher(path: str) -> bool:
    """``bash.exe`` in the Windows directory or a Store app alias starts WSL."""
    lowered = path.replace("/", "\\").lower()
    windows = os.environ.get("SystemRoot", "C:\\Windows").replace("/", "\\").lower()
    return (
        lowered.startswith(windows.rstrip("\\") + "\\") or "\\windowsapps\\" in lowered
    )


def _probe_shell() -> str:
    """Best executable shell for this platform.

    Not cached: PATH can change between commands, and a cached *missing*
    answer would keep failing after the user installs Git for Windows. The
    probe is two ``which`` calls.
    """
    if os.name != "nt":
        return _POSIX_SHELL
    # Prefer the bash that ships beside Git for Windows' cmd directory: it is
    # the most reliable Windows shell and needs no POSIX mount table.
    git = shutil.which("git")
    if git:
        bash = Path(git).resolve().parent.parent / "bin" / "bash.exe"
        if bash.is_file():
            return str(bash)
    # Any other bash on PATH (MSYS2, Cygwin, ...), except the WSL launcher,
    # which runs a Linux distro instead of the user's Windows tools.
    for candidate in ("bash", "sh"):
        found = shutil.which(candidate)
        if found and not _is_wsl_launcher(found):
            return found
    # Nothing usable found. Raise rather than silently substituting a
    # different shell language: BashTool turns this into an actionable error
    # that names Git for Windows instead of a bare WinError.
    raise FileNotFoundError(
        "Git for Windows bash not found; install Git for Windows "
        "(https://git-scm.com/download/win) to run shell commands"
    )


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


def _shadow_denied_paths(workspace: str) -> tuple[str, ...]:
    """P0-5 Python shadow files registered by :mod:`core.harness.sandbox_shadow`.

    Merged into ``SandboxPolicy.unreadable`` so the path-gating backends
    (seatbelt / bwrap) deny reads of extension modules that would run in
    place of readable source; ``import`` of those modules fails inside the
    sandbox.
    """

    try:
        from core.harness.sandbox_shadow_deny import load_denied_paths

        return load_denied_paths(workspace)
    except Exception:  # noqa: BLE001 - a broken deny store must not break policy builds
        return ()


@dataclass(frozen=True)
class SandboxPolicy:
    """What a sandboxed command may write to and whether it has network.

    ``writable_roots`` are absolute directories the command may modify;
    everything else on disk is read-only. Reads are unrestricted (agents
    routinely need to read system headers, site-packages, etc.) except for
    ``unreadable``: credential stores the command may neither read nor write.
    ``readable`` names files inside them (glob patterns) it may still read.
    ``read_only_roots`` are directories the command may read but never write,
    even where they sit inside a writable area such as ``/tmp``.
    """

    writable_roots: tuple[str, ...] = ()
    allow_network: bool = False
    #: Hosts the Windows egress proxy may reach when ``allow_network`` is true;
    #: empty means "any host". ``denied_domains`` always wins.
    allowed_domains: tuple[str, ...] = ()
    denied_domains: tuple[str, ...] = ()
    unreadable: tuple[str, ...] = ()
    readable: tuple[str, ...] = ()
    read_only_roots: tuple[str, ...] = ()
    #: Placeholder secret bindings handed to the Windows egress proxy; the
    #: child receives placeholders and the proxy substitutes them only after
    #: the destination passed the host policy.
    proxy_secrets: tuple[SecretBinding, ...] = ()
    #: Whether the Windows egress proxy inspects HTTPS ``CONNECT`` tunnels
    #: through an ephemeral CA (off by default; needs ``cryptography``).
    proxy_mitm: bool = False

    @classmethod
    def for_workspace(
        cls,
        workspace: str | os.PathLike[str],
        *,
        allow_network: bool = False,
        allowed_domains: tuple[str, ...] = (),
        denied_domains: tuple[str, ...] = (),
        proxy_secrets: tuple[SecretBinding, ...] = (),
        proxy_mitm: bool = False,
    ) -> SandboxPolicy:
        root = os.path.abspath(str(workspace))
        return cls(
            writable_roots=(root,),
            allow_network=allow_network,
            allowed_domains=tuple(allowed_domains),
            denied_domains=tuple(denied_domains),
            unreadable=sensitive_locations_with_env() + _shadow_denied_paths(root),
            readable=public_files_in_sensitive_locations(),
            proxy_secrets=tuple(proxy_secrets),
            proxy_mitm=bool(proxy_mitm),
        )

    @classmethod
    def read_only_workspace(
        cls,
        workspace: str | os.PathLike[str],
        *,
        allow_network: bool = False,
        allowed_domains: tuple[str, ...] = (),
        denied_domains: tuple[str, ...] = (),
        proxy_secrets: tuple[SecretBinding, ...] = (),
        proxy_mitm: bool = False,
    ) -> SandboxPolicy:
        """A command that may inspect ``workspace`` but not change it.

        Only the ephemeral areas stay writable, so test runners can still keep
        their caches and temporary files there.
        """
        root = os.path.abspath(str(workspace))
        return cls(
            allow_network=allow_network,
            allowed_domains=tuple(allowed_domains),
            denied_domains=tuple(denied_domains),
            unreadable=sensitive_locations_with_env() + _shadow_denied_paths(root),
            readable=public_files_in_sensitive_locations(),
            read_only_roots=(root,),
            proxy_secrets=tuple(proxy_secrets),
            proxy_mitm=bool(proxy_mitm),
        )

    def normalized_roots(self) -> list[str]:
        return [os.path.abspath(r) for r in self.writable_roots if r]


def sandbox_backend() -> str:
    """Return the active backend.

    ``"seatbelt"`` | ``"bwrap"`` | ``"job"`` | ``"sandbox-user"`` | ``"none"``.
    """
    forced = os.environ.get("DEEPCODE_SANDBOX_BACKEND", "").strip().lower()
    if forced in {"none", "off", "disabled"}:
        return "none"
    if forced in {"sandbox-user", "sandbox_user", "sandboxuser", "user"}:
        # Opt-in and only when the one-time setup actually completed and its
        # smoke test passed. A requested-but-unready backend degrades to
        # "none" (approval-first) rather than pretending a fence exists;
        # ``deepcode doctor`` names the missing step.
        from core.harness.sandbox_user import sandbox_user_ready

        return "sandbox-user" if sandbox_user_ready() else "none"
    if forced == "docker":
        from core.harness.docker_sandbox import docker_available

        return "docker" if docker_available() else "none"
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


# Paths in a writable root that DeepCode itself acts on later, outside the
# sandbox: the next session loads the project's hooks (.deepcode/hooks.json,
# .claude/settings.json) and config from them. A sandboxed command may not
# create or change them.
_CONTROL_DIRS = (".deepcode", ".claude")
_CONTROL_FILE = "deepcode_config.json"
_CONTROL_PATHS = (*_CONTROL_DIRS, _CONTROL_FILE)
# In a repository that already exists, the parts of .git that make git run a
# program (hooks, config) or take those from another git dir (commondir,
# submodule and linked-worktree git dirs), plus .git itself so it cannot be
# swapped for one the command wrote. The rest stays writable, so commits and
# branches still work. A repository the command starts is not covered, which
# keeps git init working.
_GIT_CONTROL_PATHS = (
    "config",
    "config.worktree",
    "commondir",
    "hooks",
    "modules",
    "worktrees",
)


def _control_paths(root: str) -> list[str]:
    """What a sandboxed command may not change inside writable ``root``
    (besides ``.git`` itself)."""
    paths = [os.path.join(root, name) for name in _CONTROL_PATHS]
    git = os.path.join(root, ".git")
    if os.path.isdir(git):
        paths += [os.path.join(git, name) for name in _GIT_CONTROL_PATHS]
    return paths


def _sbpl_string(path: str) -> str:
    return '"' + path.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _sbpl_regex(directory: str, name_glob: str) -> str:
    """A seatbelt regex for ``name_glob`` (``*`` only) inside ``directory``.

    Each character that is not plainly literal goes in a bracket: seatbelt's
    regex dialect rejects some backslash escapes (``\\-``).
    """

    def literal(text: str) -> str:
        return "".join(
            ch
            if ch.isalnum() or ch in "/_-~ ,:@%="
            else {"^": "\\^", "]": "[]]", "\\": "[\\]"}.get(ch, f"[{ch}]")
            for ch in text
        )

    pattern = "[^/]*".join(literal(part) for part in name_glob.split("*"))
    return f"^{literal(directory)}/{pattern}$"


def _public_in(store: str, readable) -> list[str]:
    """The ``readable`` patterns inside ``store``, relative to it."""
    prefix = os.path.abspath(store) + os.sep
    return [
        pattern[len(prefix) :]
        for pattern in map(os.path.abspath, readable)
        if pattern.startswith(prefix)
    ]


def _as_resolved(paths) -> list[str]:
    """Each path as given and resolved. Seatbelt matches the resolved path (in
    the filesystem's case), so naming where a path really is also covers it
    when reached through a symlink."""
    return list(
        dict.fromkeys(
            variant
            for path in paths
            for variant in (os.path.abspath(path), os.path.realpath(path))
        )
    )


def _seatbelt_profile(policy: SandboxPolicy) -> str:
    """Deny-by-default seatbelt (.sbpl): the curated base + broad reads + writes
    to ephemeral/device areas and the policy's roots + optional network, minus
    the roots' control paths and the policy's credential stores."""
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
    roots = policy.normalized_roots()
    for root in roots:
        parts.append(f"(allow file-write* (subpath {_sbpl_string(root)}))")
    if roots:
        gits = [os.path.join(root, ".git") for root in roots]
        controls = [path for root in roots for path in _control_paths(root)]
        parts.append("")
        parts.append("; control paths in the roots: DeepCode acts on them unsandboxed")
        parts.append("(deny file-write*")
        parts.extend(
            f"  (literal {_sbpl_string(git)})"
            for git in _as_resolved(git for git in gits if os.path.lexists(git))
        )
        parts.extend(
            f"  (subpath {_sbpl_string(path)})" for path in _as_resolved(controls)
        )
        parts[-1] += ")"
    read_only = _as_resolved(os.path.abspath(r) for r in policy.read_only_roots if r)
    if read_only:
        parts.append("")
        parts.append("; read-only roots: readable, never writable")
        parts.append("(deny file-write*")
        parts.extend(f"  (subpath {_sbpl_string(path)})" for path in read_only)
        parts[-1] += ")"
    if policy.unreadable:
        parts.append("")
        parts.append("; credential stores: not writable, and not readable")
        parts.append("; except for the files the policy names as public")
        parts.append("(deny file-write*")
        parts.extend(
            f"  (subpath {_sbpl_string(path)})"
            for path in _as_resolved(policy.unreadable)
        )
        parts[-1] += ")"
        parts.append("(deny file-read*")
        for store in policy.unreadable:
            public = _public_in(store, policy.readable)
            for path in _as_resolved([store]):
                keep = "".join(
                    f' (require-not (regex #"{_sbpl_regex(path, name)}"))'
                    for name in public
                )
                parts.append(
                    f"  (require-all (subpath {_sbpl_string(path)}){keep})"
                    if keep
                    else f"  (subpath {_sbpl_string(path)})"
                )
        parts[-1] += ")"
    if policy.allow_network:
        parts.append(_SEATBELT_NETWORK_POLICY.rstrip())
    return "\n".join(parts) + "\n"


# bwrap can only mount over a path that exists. A control directory the
# workspace lacks is held, for as long as a command runs, by an empty
# placeholder mounted read-only; commands running at once share it.
_placeholders: dict[str, int] = {}
_placeholders_lock = threading.Lock()


def _hold_placeholder(path: str) -> bool:
    with _placeholders_lock:
        if path not in _placeholders:
            try:
                os.mkdir(path)
            except OSError:
                return False  # it exists (or cannot be made): nothing to hold
            _placeholders[path] = 0
        _placeholders[path] += 1
        return True


def _release_placeholder(path: str) -> None:
    with _placeholders_lock:
        _placeholders[path] -= 1
        if _placeholders[path]:
            return
        del _placeholders[path]
        try:
            os.rmdir(path)
        except OSError:
            pass  # DeepCode itself wrote into it meanwhile: it is real now


@dataclass
class WrappedCommand:
    """A sandboxed command, and what to undo once it has run.

    ``placeholders`` are the empty directories holding bwrap's mounts.
    ``watched`` is a project config file that did not exist: one that does
    after the command was made by it (bwrap could not stop that), and is set
    aside before DeepCode would load it. ``extra_env`` is the sandbox's
    contribution to the child environment (the Windows egress proxy);
    callers must merge it *after* their own scrubbing. ``proxy`` is the live
    egress proxy the Windows backend started for this command; cleanup stops
    it. Callers run :meth:`cleanup` after the command.
    """

    argv: list[str]
    backend: str = "none"
    extra_env: dict[str, str] = field(default_factory=dict)
    placeholders: list[str] = field(default_factory=list)
    watched: list[str] = field(default_factory=list)
    proxy: EgressProxy | None = field(default=None, repr=False)

    def cleanup(self) -> None:
        for path in self.placeholders:
            _release_placeholder(path)
        self.placeholders = []
        for path in self.watched:
            if os.path.lexists(path):
                aside = f"{path}.from-sandbox-{time.time_ns()}"
                try:
                    os.rename(path, aside)
                except OSError:
                    continue
                logger.warning(
                    "A sandboxed command created {}; set aside as {}", path, aside
                )
        self.watched = []
        proxy, self.proxy = self.proxy, None
        if proxy is not None:
            proxy.stop()
        self.extra_env = {}


def _windows_network_gate_needed(policy: SandboxPolicy) -> bool:
    """Whether the Job Object backend must start the egress proxy.

    An open network with no domain rules needs no gate; anything else (deny
    network, allow-list, deny-list) is enforced through the proxy.
    """

    return (
        not policy.allow_network
        or bool(policy.allowed_domains)
        or bool(policy.denied_domains)
        or bool(policy.proxy_secrets)
        or bool(policy.proxy_mitm)
    )


def _windows_egress(
    policy: SandboxPolicy,
) -> tuple[dict[str, str], EgressProxy | None]:
    """Start the loopback egress gate for a Windows backend when needed.

    Windows has no in-kernel socket fence on either backend. When the policy
    denies or filters egress, start the filtering proxy and hand it to the
    child through the proxy variables; if it cannot start, fail closed rather
    than run the command with the policy silently discarded.
    """

    if not _windows_network_gate_needed(policy):
        return {}, None
    proxy = EgressProxy(
        NetworkPolicy(
            allow_network=policy.allow_network,
            allowed_domains=policy.allowed_domains,
            denied_domains=policy.denied_domains,
        ),
        secrets=tuple(policy.proxy_secrets),
        mitm=bool(policy.proxy_mitm),
    )
    try:
        proxy.start()
    except OSError as exc:
        raise OSError(
            "Windows network sandbox could not start its egress filter "
            f"({exc}); refusing to run with the network unfenced"
        ) from exc
    return proxy.environment(), proxy


def wrap_argv_command(
    inner_argv: list[str],
    policy: SandboxPolicy,
    *,
    read_only: bool | None = None,
) -> WrappedCommand:
    """Wrap an already-tokenized command (argv list) inside the sandbox.

    Use this for commands that aren't a shell string — e.g. running an
    interpreter on a script file (``[sys.executable, "/tmp/x.py"]``). When
    no backend is available the inner argv is returned unchanged with
    ``backend="none"`` (caller degrades safely).
    """
    backend = sandbox_backend()

    if backend == "docker":
        from core.harness.docker_sandbox import build_docker_argv

        workspace = next(
            (root for root in policy.writable_roots if root),
            policy.read_only_roots[0] if policy.read_only_roots else os.getcwd(),
        )
        writable = tuple(policy.writable_roots)
        docker_read_only = tuple(policy.read_only_roots)
        if not writable:
            # A read-only profile must not mount its workspace writable just
            # because the container needs a workdir.
            docker_read_only = docker_read_only or (workspace,)
        return WrappedCommand(
            argv=build_docker_argv(
                inner_argv,
                workspace=workspace,
                writable_roots=writable,
                read_only_roots=docker_read_only,
                allow_network=policy.allow_network,
            ),
            backend=backend,
        )

    if backend == "seatbelt":
        # Inline, not a file: a profile file would sit in the temp directory,
        # which sandboxed commands may write, so one still running could
        # swap the profile of the next command before it starts.
        argv = [_MACOS_SANDBOX_EXEC, "-p", _seatbelt_profile(policy), *inner_argv]
        return WrappedCommand(argv=argv, backend=backend)

    if backend == "bwrap":
        argv = ["bwrap", "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc"]
        # Its own process namespace: nothing the command starts outlives it
        # (to write where the placeholders below no longer stand guard).
        argv += ["--unshare-pid", "--tmpfs", "/tmp"]
        placeholders: list[str] = []
        watched: list[str] = []
        for root in policy.normalized_roots():
            if os.path.exists(root):
                argv += ["--bind", root, root]
        for root in policy.normalized_roots():
            # Real paths, as for the stores below: bwrap does not follow a
            # symlinked destination.
            git = os.path.realpath(os.path.join(root, ".git"))
            if os.path.isdir(git):
                # Mounted on itself: a mount point cannot be moved away.
                argv += ["--bind", git, git]
            elif os.path.isfile(git):
                argv += ["--ro-bind", git, git]
            for path in map(os.path.realpath, _control_paths(root)):
                name = os.path.basename(path)
                if name in _CONTROL_DIRS and _hold_placeholder(path):
                    placeholders.append(path)
                if os.path.exists(path):
                    argv += ["--ro-bind", path, path]
                elif name == _CONTROL_FILE:
                    watched.append(path)
        # After the fresh /tmp, so a read-only root inside it is still there.
        for root in policy.read_only_roots:
            path = os.path.realpath(root)
            if os.path.exists(path):
                argv += ["--ro-bind", path, path]
        # Mounted over after the binds so they win even inside a writable
        # root. bwrap can only mount over what exists; a store that does not
        # exist has nothing to hide. A symlinked store (dotfile managers) is
        # masked where it really is: bwrap would not follow the link there.
        for store in policy.unreadable:
            path = os.path.realpath(store)
            if os.path.isdir(path):
                argv += ["--tmpfs", path]
                # ... with the files the policy names as public back in it.
                for name in _public_in(store, policy.readable):
                    for public in sorted(glob.glob(os.path.join(path, name))):
                        if os.path.isfile(public):
                            argv += ["--ro-bind", public, public]
            elif os.path.exists(path):
                argv += ["--ro-bind", "/dev/null", path]
        if not policy.allow_network:
            argv += ["--unshare-net"]
        argv += ["--die-with-parent", *inner_argv]
        return WrappedCommand(
            argv=argv, backend=backend, placeholders=placeholders, watched=watched
        )

    if backend == "job":
        # Windows Job Object launcher: same wrapper pattern as seatbelt/bwrap.
        # ``python windows_sandbox.py -- <inner argv...>`` creates a
        # KILL_ON_JOB_CLOSE job, spawns the inner command into it suspended,
        # and resumes it — the whole process tree dies with the wrapper. It
        # runs by path, not ``-m``: it needs only the standard library, and a
        # command's environment does not carry DeepCode's PYTHONPATH. Measured
        # 2026-09-27, the ``-m`` form died with
        # ``ModuleNotFoundError: No module named 'core'`` from any cwd outside
        # the checkout; the absolute path resolves from anywhere.
        #
        # The Job Object does not gate sockets; the egress gate below does.
        extra_env, proxy = _windows_egress(policy)
        argv = [*script_command(_WINDOWS_JOB_LAUNCHER), "--", *inner_argv]
        return WrappedCommand(
            argv=argv, backend=backend, extra_env=extra_env, proxy=proxy
        )

    if backend == "sandbox-user":
        # Real NTFS write fence: the command runs as a dedicated local user
        # whose grants cover the workspace only (see sandbox_user.py). When
        # setup installed a profile capability SID the relay also mints a
        # WRITE_RESTRICTED token (Codex-style): workspace-write carries the
        # sandbox account SID + profile capability; read-only carries only the
        # profile capability so the workspace stays denied without re-ACLing
        # per command. The
        # launcher fails closed when setup is incomplete; the egress gate is
        # the same loopback proxy as the Job Object backend.
        if read_only is None:
            read_only = bool(policy.read_only_roots) and not policy.writable_roots
        extra_env, proxy = _windows_egress(policy)
        extra_env = dict(extra_env or {})
        extra_env["DEEPCODE_SANDBOX_MODE"] = (
            "readonly" if read_only else "workspace-write"
        )
        argv = [*script_command(_WINDOWS_USER_LAUNCHER), "--", *inner_argv]
        return WrappedCommand(
            argv=argv, backend=backend, extra_env=extra_env, proxy=proxy
        )

    return WrappedCommand(argv=list(inner_argv), backend="none")


def background_command_argv(wrapped: WrappedCommand) -> list[str]:
    """Keep a Windows job owner even for a background command with the sandbox disabled."""
    if os.name != "nt":
        return wrapped.argv
    launcher = script_command(_WINDOWS_JOB_LAUNCHER)
    inner = (
        wrapped.argv[len(launcher) + 1 :] if wrapped.backend == "job" else wrapped.argv
    )
    return [*launcher, "--require-job", "--", *inner]


def _shell_command_argv(command: str, shell: str) -> list[str]:
    """Build the shell argv, using cmd.exe's slash switch on Windows."""

    switch = "/c" if Path(shell).name.lower() in {"cmd", "cmd.exe"} else "-c"
    return [shell, switch, command]


def wrap_shell_command(
    command: str,
    policy: SandboxPolicy,
    *,
    shell: str | None = None,
    read_only: bool | None = None,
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
    return wrap_argv_command(
        _shell_command_argv(command, shell or default_shell()),
        policy,
        read_only=read_only,
    )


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


#: Ready-position switch for egress. Unset keeps today's behavior (network
#: allowed). Set to ``1``/``true``/``on``/``yes`` to deny the network for
#: sandboxed commands. Default-on is deliberately NOT taken: pip / gh / model
#: downloads are ordinary coding traffic, and a fail-closed default would break
#: them for everyone to defend one attack chain. See paper-radar study
#: `2026-11-15-embracethered-automode-study.md` (P1-3).
SANDBOX_NO_NETWORK_ENV_VAR = "DEEPCODE_SANDBOX_NO_NETWORK"

#: Windows-only domain rules for the loopback egress proxy, comma or semicolon
#: separated. ``ALLOWED`` is an allow-list (empty = any host); ``DENIED`` always
#: wins. Malformed entries are ignored by the hostname matcher (they can only
#: deny, never widen).
SANDBOX_ALLOW_DOMAINS_ENV_VAR = "DEEPCODE_SANDBOX_ALLOWED_DOMAINS"
SANDBOX_DENY_DOMAINS_ENV_VAR = "DEEPCODE_SANDBOX_DENIED_DOMAINS"


def _env_domains(name: str) -> tuple[str, ...]:
    raw = os.environ.get(name, "")
    if not raw.strip():
        return ()
    return tuple(
        part
        for part in (item.strip() for item in raw.replace(";", ",").split(","))
        if part
    )


def sandbox_network_allowed() -> bool:
    """Resolve the egress default for sandboxed commands.

    ``DEEPCODE_SANDBOX_NO_NETWORK`` accepts ``1``/``true``/``yes``/``on`` to
    deny; absent or any other value keeps the network open (legacy behavior).
    """
    raw = os.environ.get(SANDBOX_NO_NETWORK_ENV_VAR, "").strip().lower()
    if raw:
        return raw not in {"1", "true", "yes", "on"}
    return True


def build_exec_command(
    *,
    command: str | None = None,
    argv: list[str] | None = None,
    workspace: str | os.PathLike[str],
    allow_network: bool | None = None,
    allowed_domains: tuple[str, ...] | None = None,
    denied_domains: tuple[str, ...] | None = None,
    shell: str | None = None,
    enabled: bool | None = None,
    read_only: bool = False,
    proxy_secrets: tuple[SecretBinding, ...] = (),
    proxy_mitm: bool = False,
) -> WrappedCommand:
    """Build the (possibly sandboxed) command a tool executor should run.

    Exactly one of ``command`` (shell string) or ``argv`` (token list) must
    be given. Applies the workspace write-fence when sandboxing is enabled
    and a backend is available; otherwise returns the bare command flagged
    ``backend="none"``/``"disabled"`` so the caller can log the degradation.

    ``allow_network`` keeps today's behavior when left as ``None``: the network
    stays open, because coding tasks routinely need pip / downloads, so the
    executor keeps the filesystem write-fence (the high-value, low-breakage
    protection). ``DEEPCODE_SANDBOX_NO_NETWORK=1`` flips that default — the
    ready-position switch for operators who want egress closed — and an
    explicit ``True``/``False`` still wins over both.

    ``allowed_domains`` / ``denied_domains`` feed the Windows loopback egress
    proxy (deny wins; an empty allow-list admits any host when the network is
    open). Left as ``None`` they come from
    ``DEEPCODE_SANDBOX_ALLOWED_DOMAINS`` / ``DEEPCODE_SANDBOX_DENIED_DOMAINS``.
    Other backends have no domain-level control and ignore them.

    ``shell`` defaults to :func:`default_shell` — resolved rather than assumed,
    because a hard-coded ``/bin/bash`` cannot be spawned by native Windows
    Python (see the module-level note). It is resolved once here so both the
    sandboxed and the unsandboxed path are guaranteed to use the same
    interpreter; a value passed in is never rewritten.

    ``read_only=True`` makes ``workspace`` readable but not writable. It is
    always sandboxed, whatever ``enabled`` says, and raises :class:`OSError`
    where no backend can fence writes (see :func:`fences_writes`).
    """
    if (command is None) == (argv is None):
        raise ValueError("provide exactly one of command= or argv=")

    resolved_shell = shell or default_shell()

    resolved_allowed = (
        _env_domains(SANDBOX_ALLOW_DOMAINS_ENV_VAR)
        if allowed_domains is None
        else tuple(allowed_domains)
    )
    resolved_denied = (
        _env_domains(SANDBOX_DENY_DOMAINS_ENV_VAR)
        if denied_domains is None
        else tuple(denied_domains)
    )

    if read_only:
        active_backend = sandbox_backend()
        if not fences_writes(active_backend):
            raise OSError(
                "no active sandbox can keep the workspace read-only "
                f"(backend: {describe_backend(active_backend)}). Use read/grep/"
                "glob to inspect files, or enable a write-fencing backend "
                "(macOS seatbelt, Linux bwrap/docker, Windows sandbox-user)."
            )
        if sandbox_backend() == "sandbox-user":
            from core.harness.sandbox_user import read_state, restricted_token_sids

            state = read_state()
            if restricted_token_sids(state, read_only=True) is None:
                raise OSError(
                    "the Windows sandbox-user backend cannot enforce a read-only "
                    "workspace until setup installs the profile capability SID "
                    "and Low-integrity profile; re-run `deepcode sandbox-user "
                    "setup` from an elevated terminal"
                )
            # A Low-integrity shell cannot share Cygwin's per-installation
            # directory object with Medium shells (host tools included), so
            # default Bash calls use the isolated mirror setup prepared.
            if command is not None and shell is None:
                isolated = str(state.get("read_only_bash") or "")
                if isolated and os.path.isfile(isolated):
                    resolved_shell = isolated
        policy = SandboxPolicy.read_only_workspace(
            workspace,
            allow_network=allow_network,
            allowed_domains=resolved_allowed,
            denied_domains=resolved_denied,
            proxy_secrets=proxy_secrets,
            proxy_mitm=proxy_mitm,
        )
        if command is not None:
            return wrap_shell_command(
                command, policy, shell=resolved_shell, read_only=True
            )
        return wrap_argv_command(list(argv or []), policy, read_only=True)

    # ``enabled`` is the immutable per-execution value used by product access
    # presets.  ``None`` intentionally retains the legacy env/default behavior
    # for direct embedders that have not adopted ExecutionSecurityProfile yet.
    effective_enabled = sandbox_enabled() if enabled is None else enabled
    if not effective_enabled:
        bare = (
            _shell_command_argv(command, resolved_shell)
            if command is not None
            else list(argv or [])
        )
        return WrappedCommand(argv=bare, backend="disabled")

    # ``None`` keeps the legacy default (network open); the env switch is the
    # operator opt-in, and an explicit True/False always wins over it.
    effective_network = (
        sandbox_network_allowed() if allow_network is None else allow_network
    )
    policy = SandboxPolicy.for_workspace(
        workspace,
        allow_network=effective_network,
        allowed_domains=resolved_allowed,
        denied_domains=resolved_denied,
        proxy_secrets=proxy_secrets,
        proxy_mitm=proxy_mitm,
    )
    if command is not None:
        return wrap_shell_command(command, policy, shell=resolved_shell)
    return wrap_argv_command(list(argv or []), policy)


#: Backends that confine writes to the policy's writable roots. The Job Object
#: backend deliberately does not (see the module docstring): it isolates the
#: process tree but leaves the filesystem open, so callers must not advertise a
#: write-fence on Windows. ``sandbox-user`` is a real NTFS fence: the command
#: runs as a local user granted only the workspace (and its own profile).
_WRITE_FENCING_BACKENDS = frozenset({"seatbelt", "bwrap", "docker", "sandbox-user"})


def fences_writes(backend: str | None = None) -> bool:
    """Whether the active backend actually confines writes to the workspace.

    ``backend`` lets a caller that has *already* resolved the backend ask about
    that value instead of re-probing the environment. Without it a report could
    name one backend and describe the confinement of another, which is the whole
    failure this predicate exists to prevent.
    """
    return (backend or sandbox_backend()) in _WRITE_FENCING_BACKENDS


def describe_backend(backend: str | None = None) -> str:
    """Human-readable one-liner for logs/prompts."""
    backend = backend or sandbox_backend()
    return {
        "seatbelt": "macOS seatbelt (sandbox-exec)",
        "bwrap": "Linux bubblewrap (bwrap)",
        "docker": "Docker container (writes bind-mounted to the selected roots)",
        "job": "Windows Job Object (process-tree isolation only; filesystem "
        "writes are NOT fenced)",
        "sandbox-user": "Windows sandbox user (real NTFS write fence; commands "
        "run as a separate local user)",
        "none": "no sandbox (degraded: approval-first)",
    }[backend]


#: Opt-in fail-closed switch: when the active backend cannot fence writes,
#: shell-like tools require approval instead of running unconfined.
STRICT_WRITE_FENCE_ENV = "DEEPCODE_SANDBOX_WRITE_FENCE"


def strict_write_fence_enabled() -> bool:
    """Whether the operator asked for the fail-closed write-fence posture."""

    return os.environ.get(STRICT_WRITE_FENCE_ENV, "").strip().lower() == "strict"


def sandbox_status(configured: bool | None = None) -> dict[str, Any]:
    """Live health summary of the command sandbox for status surfaces.

    ``configured`` is the execution profile's ``command_sandbox`` flag; the
    ``DEEPCODE_SANDBOX`` environment override still applies through
    :func:`sandbox_enabled`.  ``state`` separates an intentional **off**
    from **degraded** (enabled, but no backend is usable) so a status line
    never equates "disabled on purpose" with "broken".
    """

    enabled = sandbox_enabled(configured)
    requested = os.environ.get("DEEPCODE_SANDBOX_BACKEND", "").strip().lower()
    backend = sandbox_backend()
    write_fence = fences_writes(backend)
    if not enabled:
        state = "off"
        detail = "command sandbox disabled"
    elif backend == "none":
        state = "degraded"
        if requested in {"sandbox-user", "sandbox_user", "sandboxuser", "user"}:
            detail = (
                "sandbox-user requested but not ready; "
                "run `deepcode sandbox-user status`"
            )
        elif requested == "docker":
            detail = "docker sandbox requested but not available"
        else:
            detail = "no sandbox backend available"
    elif write_fence:
        state = "ok"
        detail = describe_backend(backend)
    else:
        state = "limited"
        detail = "process-tree isolation only; filesystem writes are not fenced"
    return {
        "state": state,
        "enabled": enabled,
        "backend": backend,
        "backendDescription": describe_backend(backend),
        "writeFence": write_fence,
        "strictWriteFence": strict_write_fence_enabled(),
        "detail": detail,
    }
