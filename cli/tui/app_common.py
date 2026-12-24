"""Shared constants/types for app and its split modules."""

from __future__ import annotations

from __future__ import annotations
import argparse
import asyncio
import concurrent.futures
import json
import logging
import os
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path
from rich.cells import cell_len
from rich.console import Console
from rich.markup import escape
from cli.config_errors import format_config_error
from cli.execution_options import (
    add_access_preset_argument,
    add_additional_directory_argument,
    add_reasoning_effort_argument,
    add_workspace_trust_argument,
    parse_access_preset,
)
from cli.project_trust import (
    open_workspace_project,
    require_project_trusted,
    set_project_trusted,
)
from cli.thread_client import ThreadClient
from cli.tui import approval_view, commands, custom_commands, management, mcp_view, theme
from cli.tui.goal_controller import TuiGoalController
from cli.tui.input import InputInterrupted, InputReader, expand_file_refs
from cli.tui.renderer import EventRenderer
from cli.tui.session_bridge import SessionBridge
from cli.tui.text import compact_count, effort_label, fit_head
from core.application.errors import ApplicationError
from core.config import ConfigError
from core.domain.approval import ApprovalStatus
from core.domain.event import DomainEvent
from core.domain.execution_security import ExecutionAccessPreset
from core.domain.message_provenance import GoalPrompt, goal_prompt
from core.domain.project import Project, TrustState
from core.file_lock import FileLease
from core.providers.catalog import context_window_for
from core.providers.reasoning import normalize_reasoning_effort
from core.sessions.transcript import is_compaction_checkpoint, is_context_note


_BACKGROUND_POLL_SECONDS = 5.0  # how often background shells are checked


_QUEUE_PROBE_SECONDS = 2.0  # how often a queued Turn's reason is re-read


_TERMINAL_TURN_STATUSES = frozenset({"completed", "failed", "interrupted"})


logger = logging.getLogger(__name__)
