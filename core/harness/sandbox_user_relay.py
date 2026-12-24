"""Execute one command as the sandbox user; stdlib only, by design.

This script is started by :mod:`core.harness.windows_sandbox_user` through
``CreateProcessWithLogonW`` in a *new logon session*. It therefore cannot
import anything from the DeepCode checkout (the sandbox user's environment
does not carry ``PYTHONPATH``; the checkout may not even be readable), so it
uses only the standard library and receives everything it needs as JSON.

Why a relay at all: inherited handles do not reliably cross a logon boundary,
and a dropped stdout is a silent wrong result. The relay instead redirects the
child's stdout/stderr to a file in the shared IO directory — an ordinary file
write, subject to ordinary ACLs — and the launcher tails that file to its own
stdout. No handles or credentials cross the boundary; the launcher owns the
credential and this process only sees the command spec.

When the spec carries ``restricted_sids`` the relay also mints a
``WRITE_RESTRICTED`` token (the Codex Windows sandbox pattern): the child keeps
the sandbox user's ordinary read access, but writes require a matching
capability SID in the restricted list. Workspace-write runs carry the
capability SIDs granted on the workspace and worktrees; read-only runs carry
only the sandbox profile capability, so the workspace is denied without
re-ACLing anything per command.

The spec is:

    {"argv": [...], "cwd": "...", "env": {...},
     "out": "<output file>", "status": "<status file>",
     "restricted_sids": [...]}          # optional

The status file is written atomically as ``{"exit": <code>}`` (plus an
``error`` string when the command could not be started).
"""

from __future__ import annotations

import json
import os
import subprocess
import sys


def _write_status(path: str, payload: dict) -> None:
    temporary = f"{path}.tmp"
    with open(temporary, "w", encoding="utf-8") as stream:
        json.dump(payload, stream)
    os.replace(temporary, path)


def _run_restricted(
    argv: list[str],
    cwd: str | None,
    env: dict[str, str],
    out_path: str,
    restricted_sids: list[str],
    capability_sid: str | None = None,
    integrity_sid: str | None = None,
) -> int:
    """Spawn ``argv`` under a WRITE_RESTRICTED token; return its exit code.

    Mirrors the recipe validated in the Codex Windows sandbox:
    ``CreateRestrictedToken`` with DISABLE_MAX_PRIVILEGE | LUA_TOKEN |
    WRITE_RESTRICTED, restricted SIDs = capability SIDs + logon SID + Everyone,
    a default DACL granting the logon SID and shared profile capability SID
    full control plus OWNER RIGHTS READ_CONTROL, SeChangeNotifyPrivilege
    enabled, an explicit ``WinSta0\\Default`` desktop, and inheritable standard
    handles with a Unicode environment block, then ``CreateProcessAsUserW``.
    """

    import ctypes
    import ctypes.wintypes as wt
    import msvcrt

    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    class SID_AND_ATTRIBUTES(ctypes.Structure):
        _fields_ = [("Sid", ctypes.c_void_p), ("Attributes", wt.DWORD)]

    class STARTUPINFOW(ctypes.Structure):
        _fields_ = [
            ("cb", wt.DWORD),
            ("lpReserved", wt.LPWSTR),
            ("lpDesktop", wt.LPWSTR),
            ("lpTitle", wt.LPWSTR),
            ("dwX", wt.DWORD),
            ("dwY", wt.DWORD),
            ("dwXSize", wt.DWORD),
            ("dwYSize", wt.DWORD),
            ("dwXCountChars", wt.DWORD),
            ("dwYCountChars", wt.DWORD),
            ("dwFillAttribute", wt.DWORD),
            ("dwFlags", wt.DWORD),
            ("wShowWindow", wt.WORD),
            ("cbReserved2", wt.WORD),
            ("lpReserved2", ctypes.POINTER(ctypes.c_byte)),
            ("hStdInput", wt.HANDLE),
            ("hStdOutput", wt.HANDLE),
            ("hStdError", wt.HANDLE),
        ]

    class PROCESS_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("hProcess", wt.HANDLE),
            ("hThread", wt.HANDLE),
            ("dwProcessId", wt.DWORD),
            ("dwThreadId", wt.DWORD),
        ]

    class LUID(ctypes.Structure):
        _fields_ = [("LowPart", wt.DWORD), ("HighPart", wt.LONG)]

    class LUID_AND_ATTRIBUTES(ctypes.Structure):
        _fields_ = [("Luid", LUID), ("Attributes", wt.DWORD)]

    class TOKEN_PRIVILEGES(ctypes.Structure):
        _fields_ = [
            ("PrivilegeCount", wt.DWORD),
            ("Privileges", LUID_AND_ATTRIBUTES * 1),
        ]

    class TokenDefaultDaclInfo(ctypes.Structure):
        _fields_ = [("DefaultDacl", ctypes.c_void_p)]

    class TOKEN_MANDATORY_LABEL(ctypes.Structure):
        _fields_ = [("Label", SID_AND_ATTRIBUTES)]

    advapi32.OpenProcessToken.argtypes = [
        wt.HANDLE,
        wt.DWORD,
        ctypes.POINTER(wt.HANDLE),
    ]
    advapi32.OpenProcessToken.restype = wt.BOOL
    advapi32.ConvertStringSidToSidW.argtypes = [
        wt.LPCWSTR,
        ctypes.POINTER(ctypes.c_void_p),
    ]
    advapi32.ConvertStringSidToSidW.restype = wt.BOOL
    advapi32.ConvertSidToStringSidW.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(wt.LPWSTR),
    ]
    advapi32.ConvertSidToStringSidW.restype = wt.BOOL
    advapi32.GetTokenInformation.argtypes = [
        wt.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wt.DWORD,
        ctypes.POINTER(wt.DWORD),
    ]
    advapi32.GetTokenInformation.restype = wt.BOOL
    advapi32.SetTokenInformation.argtypes = [
        wt.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wt.DWORD,
    ]
    advapi32.SetTokenInformation.restype = wt.BOOL
    advapi32.CreateRestrictedToken.argtypes = [
        wt.HANDLE,
        wt.DWORD,
        wt.DWORD,
        ctypes.c_void_p,
        wt.DWORD,
        ctypes.c_void_p,
        wt.DWORD,
        ctypes.POINTER(SID_AND_ATTRIBUTES),
        ctypes.POINTER(wt.HANDLE),
    ]
    advapi32.CreateRestrictedToken.restype = wt.BOOL
    advapi32.CreateProcessAsUserW.argtypes = [
        wt.HANDLE,
        wt.LPCWSTR,
        wt.LPWSTR,
        ctypes.c_void_p,
        ctypes.c_void_p,
        wt.BOOL,
        wt.DWORD,
        ctypes.c_void_p,
        wt.LPCWSTR,
        ctypes.c_void_p,
        ctypes.c_void_p,
    ]
    advapi32.CreateProcessAsUserW.restype = wt.BOOL
    advapi32.LookupPrivilegeValueW.argtypes = [
        wt.LPCWSTR,
        wt.LPCWSTR,
        ctypes.c_void_p,
    ]
    advapi32.LookupPrivilegeValueW.restype = wt.BOOL
    advapi32.AdjustTokenPrivileges.argtypes = [
        wt.HANDLE,
        wt.BOOL,
        ctypes.c_void_p,
        wt.DWORD,
        ctypes.c_void_p,
        ctypes.c_void_p,
    ]
    advapi32.AdjustTokenPrivileges.restype = wt.BOOL
    advapi32.InitializeAcl.argtypes = [ctypes.c_void_p, wt.DWORD, wt.DWORD]
    advapi32.InitializeAcl.restype = wt.BOOL
    advapi32.AddAccessAllowedAceEx.argtypes = [
        ctypes.c_void_p,
        wt.DWORD,
        wt.DWORD,
        wt.DWORD,
        ctypes.c_void_p,
    ]
    advapi32.AddAccessAllowedAceEx.restype = wt.BOOL
    kernel32.GetCurrentProcess.restype = wt.HANDLE
    kernel32.WaitForSingleObject.argtypes = [wt.HANDLE, wt.DWORD]
    kernel32.WaitForSingleObject.restype = wt.DWORD
    kernel32.GetExitCodeProcess.argtypes = [
        wt.HANDLE,
        ctypes.POINTER(wt.DWORD),
    ]
    kernel32.GetExitCodeProcess.restype = wt.BOOL
    kernel32.CloseHandle.argtypes = [wt.HANDLE]
    kernel32.CloseHandle.restype = wt.BOOL
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p

    constants = {
        "TOKEN_ALL_ACCESS": 0xF01FF,
        "TOKEN_GROUPS": 2,
        "TOKEN_DEFAULT_DACL": 6,
        "TOKEN_INTEGRITY_LEVEL": 25,
        "TOKEN_MANDATORY_POLICY": 27,
        "SE_GROUP_INTEGRITY": 0x00000020,
        "TOKEN_MANDATORY_POLICY_NO_WRITE_UP": 0x1,
        "SE_GROUP_LOGON_ID": 0xC0000000,
        "RESTRICTED_FLAGS": 0x1 | 0x4 | 0x8,
        "GENERIC_ALL": 0x10000000,
        "READ_CONTROL": 0x00020000,
        "ACL_REVISION": 2,
        "SE_PRIVILEGE_ENABLED": 2,
        "STARTF_USESTDHANDLES": 0x100,
        "CREATE_UNICODE_ENVIRONMENT": 0x00000400,
        "CREATE_NO_WINDOW": 0x08000000,
        "INFINITE": 0xFFFFFFFF,
    }

    def win_error(api: str) -> OSError:
        code = ctypes.get_last_error()
        return OSError(f"{api} failed ({code})")

    fin = os.open("NUL", os.O_RDONLY)
    os.set_inheritable(fin, True)
    fout = os.open(
        out_path,
        os.O_WRONLY | os.O_CREAT | os.O_TRUNC,
        0o666,
    )
    os.set_inheritable(fout, True)
    htok = wt.HANDLE()
    hres = wt.HANDLE()
    pi = PROCESS_INFORMATION()
    sid_pointers: list[ctypes.c_void_p] = []
    try:
        if not advapi32.OpenProcessToken(
            kernel32.GetCurrentProcess(),
            constants["TOKEN_ALL_ACCESS"],
            ctypes.byref(htok),
        ):
            raise win_error("OpenProcessToken")

        size = wt.DWORD(0)
        advapi32.GetTokenInformation(
            htok, constants["TOKEN_GROUPS"], None, 0, ctypes.byref(size)
        )
        if size.value == 0:
            raise win_error("GetTokenInformation")
        group_buffer = ctypes.create_string_buffer(size.value)
        if not advapi32.GetTokenInformation(
            htok,
            constants["TOKEN_GROUPS"],
            group_buffer,
            size.value,
            ctypes.byref(size),
        ):
            raise win_error("GetTokenInformation")
        group_count = ctypes.cast(
            group_buffer, ctypes.POINTER(wt.DWORD)
        ).contents.value
        alignment = ctypes.alignment(SID_AND_ATTRIBUTES)
        offset = (
            (ctypes.sizeof(wt.DWORD) + alignment - 1) // alignment * alignment
        )
        groups = (SID_AND_ATTRIBUTES * group_count).from_address(
            ctypes.addressof(group_buffer) + offset
        )
        logon_sid = None
        for index in range(group_count):
            if (
                groups[index].Attributes & 0xC0000000
            ) == constants["SE_GROUP_LOGON_ID"]:
                text = wt.LPWSTR()
                if advapi32.ConvertSidToStringSidW(
                    groups[index].Sid, ctypes.byref(text)
                ):
                    try:
                        logon_sid = text.value
                    finally:
                        kernel32.LocalFree(ctypes.cast(text, ctypes.c_void_p))
                break
        if not logon_sid:
            raise OSError("the sandbox logon token has no logon SID")

        all_sids: list[str] = []
        for sid in [*restricted_sids, logon_sid, "S-1-1-0"]:
            if sid and sid not in all_sids:
                all_sids.append(sid)
        restrict_array = (SID_AND_ATTRIBUTES * len(all_sids))()
        for index, sid_text in enumerate(all_sids):
            pointer = ctypes.c_void_p()
            if not advapi32.ConvertStringSidToSidW(
                sid_text, ctypes.byref(pointer)
            ):
                raise win_error(f"ConvertStringSidToSidW({sid_text})")
            sid_pointers.append(pointer)
            restrict_array[index].Sid = pointer.value
            restrict_array[index].Attributes = 0
        if not advapi32.CreateRestrictedToken(
            htok,
            constants["RESTRICTED_FLAGS"],
            0,
            None,
            0,
            None,
            len(all_sids),
            restrict_array,
            ctypes.byref(hres),
        ):
            raise win_error("CreateRestrictedToken")

        def sid_pointer(text: str) -> ctypes.c_void_p:
            pointer = ctypes.c_void_p()
            if not advapi32.ConvertStringSidToSidW(text, ctypes.byref(pointer)):
                raise win_error(f"ConvertStringSidToSidW({text})")
            sid_pointers.append(pointer)
            return pointer

        acl = ctypes.create_string_buffer(256)
        if not advapi32.InitializeAcl(
            acl, 256, constants["ACL_REVISION"]
        ):
            raise win_error("InitializeAcl")
        if not advapi32.AddAccessAllowedAceEx(
            acl,
            constants["ACL_REVISION"],
            0,
            constants["GENERIC_ALL"],
            sid_pointer(logon_sid),
        ):
            raise win_error("AddAccessAllowedAceEx(logon)")
        if capability_sid:
            if not advapi32.AddAccessAllowedAceEx(
                acl,
                constants["ACL_REVISION"],
                0,
                constants["GENERIC_ALL"],
                sid_pointer(capability_sid),
            ):
                raise win_error("AddAccessAllowedAceEx(capability)")
        if not advapi32.AddAccessAllowedAceEx(
            acl,
            constants["ACL_REVISION"],
            0,
            constants["READ_CONTROL"],
            sid_pointer("S-1-3-4"),
        ):
            raise win_error("AddAccessAllowedAceEx(owner)")
        dacl_info = TokenDefaultDaclInfo(ctypes.cast(acl, ctypes.c_void_p))
        if not advapi32.SetTokenInformation(
            hres,
            constants["TOKEN_DEFAULT_DACL"],
            ctypes.byref(dacl_info),
            ctypes.sizeof(dacl_info),
        ):
            raise win_error("SetTokenInformation(TokenDefaultDacl)")

        if integrity_sid:
            label = TOKEN_MANDATORY_LABEL()
            label.Label.Sid = sid_pointer(integrity_sid).value
            label.Label.Attributes = constants["SE_GROUP_INTEGRITY"]
            if not advapi32.SetTokenInformation(
                hres,
                constants["TOKEN_INTEGRITY_LEVEL"],
                ctypes.byref(label),
                ctypes.sizeof(label),
            ):
                raise win_error("SetTokenInformation(TokenIntegrityLevel)")
            policy = wt.DWORD(constants["TOKEN_MANDATORY_POLICY_NO_WRITE_UP"])
            if not advapi32.SetTokenInformation(
                hres,
                constants["TOKEN_MANDATORY_POLICY"],
                ctypes.byref(policy),
                ctypes.sizeof(policy),
            ):
                ctypes.set_last_error(0)

        luid = LUID()
        if not advapi32.LookupPrivilegeValueW(
            None, "SeChangeNotifyPrivilege", ctypes.byref(luid)
        ):
            raise win_error("LookupPrivilegeValueW")
        privileges = TOKEN_PRIVILEGES()
        privileges.PrivilegeCount = 1
        privileges.Privileges[0].Luid = luid
        privileges.Privileges[0].Attributes = constants["SE_PRIVILEGE_ENABLED"]
        ctypes.set_last_error(0)
        if not advapi32.AdjustTokenPrivileges(
            hres,
            False,
            ctypes.byref(privileges),
            0,
            None,
            None,
        ):
            raise win_error("AdjustTokenPrivileges")
        if ctypes.get_last_error() != 0:
            raise win_error("AdjustTokenPrivileges")

        pairs = sorted(
            (
                (key, value)
                for key, value in (env or {}).items()
                if key
                and "=" not in key
                and "\0" not in key
                and "\0" not in value
            ),
            key=lambda pair: pair[0].upper(),
        )
        env_text = "".join(f"{key}={value}\0" for key, value in pairs) + "\0"
        env_buffer = ctypes.create_string_buffer(env_text.encode("utf-16-le"))

        startup = STARTUPINFOW()
        startup.cb = ctypes.sizeof(STARTUPINFOW)
        startup.dwFlags = constants["STARTF_USESTDHANDLES"]
        desktop = ctypes.create_unicode_buffer("WinSta0\\Default")
        startup.lpDesktop = ctypes.cast(desktop, wt.LPWSTR)
        startup.hStdInput = msvcrt.get_osfhandle(fin)
        startup.hStdOutput = msvcrt.get_osfhandle(fout)
        startup.hStdError = msvcrt.get_osfhandle(fout)
        command_line = subprocess.list2cmdline(list(argv))
        command_buffer = ctypes.create_unicode_buffer(command_line)

        if not advapi32.CreateProcessAsUserW(
            hres,
            None,
            command_buffer,
            None,
            None,
            True,
            constants["CREATE_UNICODE_ENVIRONMENT"]
            | constants["CREATE_NO_WINDOW"],
            ctypes.cast(env_buffer, ctypes.c_void_p),
            cwd or None,
            ctypes.byref(startup),
            ctypes.byref(pi),
        ):
            raise win_error("CreateProcessAsUserW")
        wait = kernel32.WaitForSingleObject(pi.hProcess, constants["INFINITE"])
        if wait != 0:
            kernel32.CloseHandle(pi.hProcess)
            pi.hProcess = None
            raise OSError(f"WaitForSingleObject failed ({wait})")
        exit_code = wt.DWORD()
        if not kernel32.GetExitCodeProcess(
            pi.hProcess, ctypes.byref(exit_code)
        ):
            raise win_error("GetExitCodeProcess")
        return int(exit_code.value)
    finally:
        if pi.hThread:
            kernel32.CloseHandle(pi.hThread)
        if pi.hProcess:
            kernel32.CloseHandle(pi.hProcess)
        if hres:
            kernel32.CloseHandle(hres)
        if htok:
            kernel32.CloseHandle(htok)
        for pointer in sid_pointers:
            kernel32.LocalFree(pointer)
        for handle in (fin, fout):
            try:
                os.close(handle)
            except OSError:
                pass


def main() -> int:
    if len(sys.argv) != 2:
        print("usage: sandbox_user_relay.py <spec.json>", file=sys.stderr)
        return 2
    with open(sys.argv[1], encoding="utf-8") as stream:
        spec = json.load(stream)

    status_path = spec["status"]
    try:
        restricted_sids = [
            str(sid) for sid in (spec.get("restricted_sids") or []) if sid
        ]
        if restricted_sids and os.name == "nt":
            exit_code = _run_restricted(
                list(spec["argv"]),
                spec.get("cwd") or None,
                dict(spec.get("env") or {}),
                spec["out"],
                restricted_sids,
                str(spec.get("capability_sid") or "") or None,
                str(spec.get("integrity_sid") or "") or None,
            )
        else:
            with open(spec["out"], "wb", buffering=0) as output:
                process = subprocess.Popen(
                    list(spec["argv"]),
                    cwd=spec.get("cwd") or None,
                    env=dict(spec.get("env") or {}),
                    stdin=subprocess.DEVNULL,
                    stdout=output,
                    stderr=subprocess.STDOUT,
                )
                exit_code = process.wait()
        _write_status(status_path, {"exit": int(exit_code)})
    except Exception as exc:  # noqa: BLE001 - the launcher reports this verbatim
        try:
            with open(spec["out"], "ab") as output:
                output.write(
                    f"\ndeepcode-sandbox-user: {type(exc).__name__}: {exc}\n".encode(
                        "utf-8", errors="replace"
                    )
                )
        except OSError:
            pass
        try:
            _write_status(
                status_path, {"exit": 126, "error": f"{type(exc).__name__}: {exc}"}
            )
        except OSError:
            pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
