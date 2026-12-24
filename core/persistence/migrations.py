"""Small, explicit SQLite migration runner.

Migrations are append-only source code. Each step runs in its own transaction;
the runner can also move backwards in tests and controlled recovery tooling.
"""

from __future__ import annotations
from core.persistence.migrations_part1 import _INITIAL_SCHEMA, _DROP_INITIAL_SCHEMA, _WORKFLOW_LIFECYCLE_V2, _DROP_WORKFLOW_LIFECYCLE_V2, _AUTOMATIONS_V3, _DROP_AUTOMATIONS_V3, _TURN_SKILLS_V4, _DROP_TURN_SKILLS_V4, _LLM_EXECUTION_PROFILES_V5, _DROP_LLM_EXECUTION_PROFILES_V5, _GOAL_TURN_LINKS_V6, _DROP_GOAL_TURN_LINKS_V6, _THREAD_REASONING_EFFORT_V7, _DROP_THREAD_REASONING_EFFORT_V7, _AUTOMATION_EXECUTION_FACTS_V8
from core.persistence.migrations_part2 import _DROP_AUTOMATION_EXECUTION_FACTS_V8, _AUTOMATION_RUN_INVARIANTS_V9, _DROP_AUTOMATION_RUN_INVARIANTS_V9, _RUNTIME_COORDINATION_V10, _DROP_RUNTIME_COORDINATION_V10, _TURN_EXECUTORS_V11, _DROP_TURN_EXECUTORS_V11, _APPROVAL_GRANTS_V12, _DROP_APPROVAL_GRANTS_V12, _TURN_EXECUTION_PERMISSION_V13, _DROP_TURN_EXECUTION_PERMISSION_V13, _SESSION_EXECUTION_SECURITY_V14, _DROP_SESSION_EXECUTION_SECURITY_V14, _WEB_ACCESS_POLICY_V15, _DROP_WEB_ACCESS_POLICY_V15, _SESSION_CONTEXT_WINDOW_V17, _DROP_SESSION_CONTEXT_WINDOW_V17, _TURN_PERMISSION_MODES_V18, _DROP_TURN_PERMISSION_MODES_V18, _EXTERNAL_AGENT_IMPORTS_V19, _DROP_EXTERNAL_AGENT_IMPORTS_V19, _MEMORY_JOBS_V20, _DROP_MEMORY_JOBS_V20

import sqlite3
from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class Migration:
    version: int
    name: str
    up: str
    down: str
































# v15 briefly persisted a search-provider policy. Keep that historical step so
# databases already opened by development builds can advance safely, then
# remove the abandoned columns in v16. Fresh databases end at the same minimal
# schema; downgrading to v15 recreates empty compatibility columns.
_REMOVE_WEB_ACCESS_POLICY_V16 = _DROP_WEB_ACCESS_POLICY_V15
_RESTORE_WEB_ACCESS_POLICY_V16 = _WEB_ACCESS_POLICY_V15



# v13 pinned execution_permission_mode to the three-mode ladder. The six-mode
# ladder added 'accept_edits', 'auto', and 'bypass' in code only, so every
# Turn admitted with one of those modes failed the CHECK on insert and the
# client saw only "internal error" with the Turn left pending. SQLite cannot
# widen a CHECK in place, so the column is dropped and re-added with the
# wider list. Rebuilding the whole table would work too, but it moves `turns`
# to the end of the schema, which flips SQLite's cascade order when a thread
# is deleted and trips the automation-run invariants instead.

# Downgrading cannot keep modes the old CHECK rejects; collapse them to the
# scheduler default rather than failing a recovery restore.

# Ledger of assets imported from another local coding agent (Codex, Claude
# Code). One row per (source, source_key) keeps re-runs idempotent; the row is
# provenance, never a claim that the imported material is trusted.


# Durable memory maintenance queue (Codex's memories job table). A worker
# claims one job by writing its worker id and ownership token under a lease;
# the lease expires if the worker dies, and only the token holder may
# complete, extend, or fail the job. Attempts are bounded so a poison job
# ends in 'failed' instead of bouncing between workers forever.


MIGRATIONS = (
    Migration(1, "initial_domain", _INITIAL_SCHEMA, _DROP_INITIAL_SCHEMA),
    Migration(
        2,
        "workflow_lifecycle",
        _WORKFLOW_LIFECYCLE_V2,
        _DROP_WORKFLOW_LIFECYCLE_V2,
    ),
    Migration(
        3,
        "desktop_automations",
        _AUTOMATIONS_V3,
        _DROP_AUTOMATIONS_V3,
    ),
    Migration(
        4,
        "turn_skill_selections",
        _TURN_SKILLS_V4,
        _DROP_TURN_SKILLS_V4,
    ),
    Migration(
        5,
        "llm_execution_profiles",
        _LLM_EXECUTION_PROFILES_V5,
        _DROP_LLM_EXECUTION_PROFILES_V5,
    ),
    Migration(
        6,
        "goal_turn_links",
        _GOAL_TURN_LINKS_V6,
        _DROP_GOAL_TURN_LINKS_V6,
    ),
    Migration(
        7,
        "thread_reasoning_effort",
        _THREAD_REASONING_EFFORT_V7,
        _DROP_THREAD_REASONING_EFFORT_V7,
    ),
    Migration(
        8,
        "automation_execution_facts",
        _AUTOMATION_EXECUTION_FACTS_V8,
        _DROP_AUTOMATION_EXECUTION_FACTS_V8,
    ),
    Migration(
        9,
        "automation_run_invariants",
        _AUTOMATION_RUN_INVARIANTS_V9,
        _DROP_AUTOMATION_RUN_INVARIANTS_V9,
    ),
    Migration(
        10,
        "runtime_coordination",
        _RUNTIME_COORDINATION_V10,
        _DROP_RUNTIME_COORDINATION_V10,
    ),
    Migration(
        11,
        "turn_executors",
        _TURN_EXECUTORS_V11,
        _DROP_TURN_EXECUTORS_V11,
    ),
    Migration(
        12,
        "approval_grants",
        _APPROVAL_GRANTS_V12,
        _DROP_APPROVAL_GRANTS_V12,
    ),
    Migration(
        13,
        "turn_execution_permission",
        _TURN_EXECUTION_PERMISSION_V13,
        _DROP_TURN_EXECUTION_PERMISSION_V13,
    ),
    Migration(
        14,
        "session_execution_security",
        _SESSION_EXECUTION_SECURITY_V14,
        _DROP_SESSION_EXECUTION_SECURITY_V14,
    ),
    Migration(
        15,
        "web_access_policy",
        _WEB_ACCESS_POLICY_V15,
        _DROP_WEB_ACCESS_POLICY_V15,
    ),
    Migration(
        16,
        "remove_web_access_policy",
        _REMOVE_WEB_ACCESS_POLICY_V16,
        _RESTORE_WEB_ACCESS_POLICY_V16,
    ),
    Migration(
        17,
        "session_context_window",
        _SESSION_CONTEXT_WINDOW_V17,
        _DROP_SESSION_CONTEXT_WINDOW_V17,
    ),
    Migration(
        18,
        "turn_permission_modes",
        _TURN_PERMISSION_MODES_V18,
        _DROP_TURN_PERMISSION_MODES_V18,
    ),
    Migration(
        19,
        "external_agent_imports",
        _EXTERNAL_AGENT_IMPORTS_V19,
        _DROP_EXTERNAL_AGENT_IMPORTS_V19,
    ),
    Migration(
        20,
        "memory_jobs",
        _MEMORY_JOBS_V20,
        _DROP_MEMORY_JOBS_V20,
    ),
)
LATEST_SCHEMA_VERSION = MIGRATIONS[-1].version


class MigrationError(RuntimeError):
    pass


def migrate(
    connection: sqlite3.Connection, target: int = LATEST_SCHEMA_VERSION
) -> None:
    """Move ``connection`` to ``target`` using ordered atomic migrations."""
    if target < 0 or target > LATEST_SCHEMA_VERSION:
        raise MigrationError(f"unsupported schema version: {target}")
    connection.execute(
        "CREATE TABLE IF NOT EXISTS schema_migrations ("
        "version INTEGER PRIMARY KEY, name TEXT NOT NULL, applied_at TEXT NOT NULL)"
    )
    by_version = {migration.version: migration for migration in MIGRATIONS}
    current = 0
    try:
        # Lock before reading the current version. Otherwise two fresh
        # processes can both plan migration 1 and the loser executes a stale
        # CREATE script after the winner commits.
        connection.execute("BEGIN IMMEDIATE")
        row = connection.execute(
            "SELECT COALESCE(MAX(version), 0) FROM schema_migrations"
        ).fetchone()
        current = int(row[0])
        if current > LATEST_SCHEMA_VERSION:
            raise MigrationError(
                f"database schema {current} is newer than supported "
                f"{LATEST_SCHEMA_VERSION}"
            )
        if current < target:
            for version in range(current + 1, target + 1):
                migration = by_version[version]
                _execute_script(connection, migration.up)
                connection.execute(
                    "INSERT INTO schema_migrations(version, name, applied_at) "
                    "VALUES (?, ?, datetime('now'))",
                    (migration.version, migration.name),
                )
        elif current > target:
            for version in range(current, target, -1):
                migration = by_version[version]
                _execute_script(connection, migration.down)
                connection.execute(
                    "DELETE FROM schema_migrations WHERE version = ?", (version,)
                )
        connection.commit()
    except MigrationError:
        if connection.in_transaction:
            connection.rollback()
        raise
    except sqlite3.Error as exc:
        if connection.in_transaction:
            connection.rollback()
        raise MigrationError(
            f"failed to migrate schema from {current} to {target}"
        ) from exc


def _execute_script(connection: sqlite3.Connection, script: str) -> None:
    """Execute a SQLite script without `executescript`'s implicit COMMIT."""

    pending = ""
    for line in script.splitlines(keepends=True):
        pending += line
        if not sqlite3.complete_statement(pending):
            continue
        statement = pending.strip()
        pending = ""
        if statement:
            connection.execute(statement)
    if pending.strip():
        raise sqlite3.OperationalError("migration contains an incomplete statement")


def current_version(connection: sqlite3.Connection) -> int:
    row = connection.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'schema_migrations'"
    ).fetchone()
    if row is None:
        return 0
    result = connection.execute(
        "SELECT COALESCE(MAX(version), 0) FROM schema_migrations"
    ).fetchone()
    return int(result[0])


try:
    from .migrations_part1 import _INITIAL_SCHEMA, _DROP_INITIAL_SCHEMA, _WORKFLOW_LIFECYCLE_V2, _DROP_WORKFLOW_LIFECYCLE_V2, _AUTOMATIONS_V3, _DROP_AUTOMATIONS_V3, _TURN_SKILLS_V4, _DROP_TURN_SKILLS_V4, _LLM_EXECUTION_PROFILES_V5, _DROP_LLM_EXECUTION_PROFILES_V5, _GOAL_TURN_LINKS_V6, _DROP_GOAL_TURN_LINKS_V6, _THREAD_REASONING_EFFORT_V7, _DROP_THREAD_REASONING_EFFORT_V7, _AUTOMATION_EXECUTION_FACTS_V8
except ImportError:
    from migrations_part1 import _INITIAL_SCHEMA, _DROP_INITIAL_SCHEMA, _WORKFLOW_LIFECYCLE_V2, _DROP_WORKFLOW_LIFECYCLE_V2, _AUTOMATIONS_V3, _DROP_AUTOMATIONS_V3, _TURN_SKILLS_V4, _DROP_TURN_SKILLS_V4, _LLM_EXECUTION_PROFILES_V5, _DROP_LLM_EXECUTION_PROFILES_V5, _GOAL_TURN_LINKS_V6, _DROP_GOAL_TURN_LINKS_V6, _THREAD_REASONING_EFFORT_V7, _DROP_THREAD_REASONING_EFFORT_V7, _AUTOMATION_EXECUTION_FACTS_V8


try:
    from .migrations_part2 import _DROP_AUTOMATION_EXECUTION_FACTS_V8, _AUTOMATION_RUN_INVARIANTS_V9, _DROP_AUTOMATION_RUN_INVARIANTS_V9, _RUNTIME_COORDINATION_V10, _DROP_RUNTIME_COORDINATION_V10, _TURN_EXECUTORS_V11, _DROP_TURN_EXECUTORS_V11, _APPROVAL_GRANTS_V12, _DROP_APPROVAL_GRANTS_V12, _TURN_EXECUTION_PERMISSION_V13, _DROP_TURN_EXECUTION_PERMISSION_V13, _SESSION_EXECUTION_SECURITY_V14, _DROP_SESSION_EXECUTION_SECURITY_V14, _WEB_ACCESS_POLICY_V15, _DROP_WEB_ACCESS_POLICY_V15, _SESSION_CONTEXT_WINDOW_V17, _DROP_SESSION_CONTEXT_WINDOW_V17, _TURN_PERMISSION_MODES_V18, _DROP_TURN_PERMISSION_MODES_V18, _EXTERNAL_AGENT_IMPORTS_V19, _DROP_EXTERNAL_AGENT_IMPORTS_V19, _MEMORY_JOBS_V20, _DROP_MEMORY_JOBS_V20
except ImportError:
    from migrations_part2 import _DROP_AUTOMATION_EXECUTION_FACTS_V8, _AUTOMATION_RUN_INVARIANTS_V9, _DROP_AUTOMATION_RUN_INVARIANTS_V9, _RUNTIME_COORDINATION_V10, _DROP_RUNTIME_COORDINATION_V10, _TURN_EXECUTORS_V11, _DROP_TURN_EXECUTORS_V11, _APPROVAL_GRANTS_V12, _DROP_APPROVAL_GRANTS_V12, _TURN_EXECUTION_PERMISSION_V13, _DROP_TURN_EXECUTION_PERMISSION_V13, _SESSION_EXECUTION_SECURITY_V14, _DROP_SESSION_EXECUTION_SECURITY_V14, _WEB_ACCESS_POLICY_V15, _DROP_WEB_ACCESS_POLICY_V15, _SESSION_CONTEXT_WINDOW_V17, _DROP_SESSION_CONTEXT_WINDOW_V17, _TURN_PERMISSION_MODES_V18, _DROP_TURN_PERMISSION_MODES_V18, _EXTERNAL_AGENT_IMPORTS_V19, _DROP_EXTERNAL_AGENT_IMPORTS_V19, _MEMORY_JOBS_V20, _DROP_MEMORY_JOBS_V20
