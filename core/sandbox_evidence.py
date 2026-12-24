"""Classify command/test output into evidence, harness failure, or truncation.

Borrowed from Mantis ``sandbox_tools.py``: distinguishing "the harness/launcher
broke" from "the target did not reproduce" avoids false conclusions.  A
truncated output is ``EVIDENCE_TRUNCATED`` with a retry instruction, never
``EVIDENCE_ABSENT``.
"""

from __future__ import annotations

import re
from typing import Any

from core.context_guards import is_truncated

EVIDENCE_PRESENT = "EVIDENCE_PRESENT"
EVIDENCE_ABSENT = "EVIDENCE_ABSENT"
EVIDENCE_TRUNCATED = "EVIDENCE_TRUNCATED"
HARNESS_FAILURE = "HARNESS_FAILURE"
ENV_FAILURE = "ENV_FAILURE"

_LAUNCHER_FAIL_RE = re.compile(
    r"(command not found|no such file or directory|is not recognized as an internal|"
    r"cannot execute|exec format error|permission denied:.*executable)",
    re.IGNORECASE,
)
_ENV_FAIL_RE = re.compile(
    r"(modulenotfounderror|importerror|no module named|could not find a version that satisfies|"
    r"docker daemon is not running|cannot connect to the docker daemon|"
    r"address already in use|temporary failure in name resolution)",
    re.IGNORECASE,
)
_TARGET_UNREACHABLE_RE = re.compile(
    r"(not found in the (module|binary)|unreachable|target .* does not exist)",
    re.IGNORECASE,
)
_SENTINEL_RE = re.compile(r"(POC_[A-Z0-9_]+_(?:RAN|OK|DONE)[A-Z0-9_]*)")
_CRASH_RE = re.compile(
    r"(segmentation fault|sigsegv|sigabrt|asan:|ubsan:|addresssanitizer|"
    r"runtime error:|heap-buffer-overflow|use-after-free|assertion .* failed|core dumped)",
    re.IGNORECASE,
)


def classify_sandbox_output(
    stdout: str,
    stderr: str = "",
    *,
    expected_nonce: str = "",
    returncode: int | None = None,
) -> dict[str, Any]:
    """Classify one sandbox run into a deterministic evidence class."""

    out = (stdout or "") + "\n" + (stderr or "")
    if is_truncated(out):
        return {
            "class": EVIDENCE_TRUNCATED,
            "retry": True,
            "reason": "output was truncated; run again with less noise",
        }
    if returncode is not None and returncode != 0 and _LAUNCHER_FAIL_RE.search(out):
        return {"class": HARNESS_FAILURE, "retry": True, "reason": "launcher failed"}
    if _ENV_FAIL_RE.search(out):
        return {"class": ENV_FAILURE, "retry": True, "reason": "environment failed to start"}
    if _TARGET_UNREACHABLE_RE.search(out):
        return {
            "class": EVIDENCE_ABSENT,
            "retry": False,
            "reason": "target unreachable (build/import error in the target)",
        }
    if expected_nonce and expected_nonce not in out:
        if _CRASH_RE.search(out):
            return {
                "class": EVIDENCE_PRESENT,
                "retry": False,
                "reason": "crash signal observed without nonce",
            }
        return {
            "class": EVIDENCE_ABSENT,
            "retry": False,
            "reason": "expected nonce not observed",
        }
    if expected_nonce and expected_nonce in out:
        return {"class": EVIDENCE_PRESENT, "retry": False, "reason": "nonce observed"}
    if _CRASH_RE.search(out) or _SENTINEL_RE.search(out):
        return {"class": EVIDENCE_PRESENT, "retry": False, "reason": "target evidence observed"}
    if returncode is not None and returncode != 0:
        return {"class": EVIDENCE_ABSENT, "retry": False, "reason": "nonzero exit without crash signal"}
    return {"class": EVIDENCE_ABSENT, "retry": False, "reason": "no evidence observed"}


def is_infrastructure_failure(result: dict[str, Any]) -> bool:
    return result.get("class") in {HARNESS_FAILURE, ENV_FAILURE}


def evidence_present(result: dict[str, Any]) -> bool:
    return result.get("class") == EVIDENCE_PRESENT


def sentinel_verified(output: str, expected_nonce: str) -> bool:
    return bool(expected_nonce) and expected_nonce in (output or "")
