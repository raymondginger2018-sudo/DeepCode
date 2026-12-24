"""One command that answers "what is actually running right now?".

DEEPCODE's security posture is spread across independent inputs: the
``.deepcode/settings.json`` permission mode, the ``.claude/settings.json``
mode DEEPCODE adopts, the ``DEEPCODE_PERMISSION_MODE`` environment override,
the product access preset, the sandbox backend, and the response-side anomaly
screen. Reading any one of them is enough to be wrong — most notably on
Windows, where the Job Object backend isolates the process tree but does not
fence filesystem writes.

``deepcode doctor`` resolves all of them into one report. It is read-only: it
never prints or copies credentials, never starts or stops the service, and
never writes settings.
"""

from __future__ import annotations

from .doctor_cli_common import build_report, _approvals_section, _configuration_section, _database_section, _extension_api_section, _guardrail_section, _health_section, _llm_docs_section, _mcp_section, _module_specs_section, _security_section, _service_section, _sessions_section, _HIGH_CONTEXT_TOKENS, _anomaly_screen, _count_rules, _http_status, _last_log_posture, _safe_reason, match_mcp_processes, resolve_default_mode, _DEFAULT_MODE_TO_KERNEL, _KERNEL_MODES, _claude_session_mode, _deepcode_default_mode, _normalize_path_token, _server_tokens, _CLAUDE_MODE_TO_KERNEL, _DEFAULT_MODES, _GENERIC_COMMANDS, _read_json_object


import argparse
import ast
import json
import os
import platform
import re
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from app_server.service_state import ServiceFiles
from core.domain.execution_security import (
    ExecutionAccessPreset,
    ExecutionSecurityProfile,
    normalize_permission_rules,
)
from core.harness.policy import (
    describe_security_posture,
    resolve_execution_security_profile,
)
from core.harness.sandbox import (
    STRICT_WRITE_FENCE_ENV,
    describe_backend,
    sandbox_backend,
    strict_write_fence_enabled,
)
from core.harness.sandbox_user import (
    sandbox_user_diagnostics,
    sandbox_user_status,
)
from core.harness.toolcall_anomaly import (
    DISABLE_ENV,
    _disabled_value,
    resolve_threshold,
)
from core.persistence.database import default_database_path
from core.version import __version__

# Mirrors ``tui/packages/core/src/settings.ts``: the persisted
# default mode is resolved before any Claude-adopted session mode, and a
# project file that contains a ``permissions`` object owns the value even when
# it omits ``defaultMode`` (normalisation then yields ``allowAll``).












































#: Advisory threshold for the latest request's input tokens. The point is not
#: to guess a model's window (they differ) but to make an active session's
#: context visible before it has to compact mid-task.
















__all__ = ["build_report", "resolve_default_mode", "run"]




from .doctor_cli_part import _print_report, run

if __name__ == "__main__":
    raise SystemExit(run())
