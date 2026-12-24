"""Migration SQL constants (part 1)."""

from __future__ import annotations

_INITIAL_SCHEMA = r"""
CREATE TABLE projects (
    id TEXT PRIMARY KEY,
    canonical_path TEXT NOT NULL UNIQUE,
    display_name TEXT NOT NULL,
    trust_state TEXT NOT NULL CHECK (trust_state IN ('untrusted', 'trusted')),
    settings_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    last_opened_at TEXT NOT NULL
);

CREATE TABLE threads (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    parent_thread_id TEXT REFERENCES threads(id) ON DELETE SET NULL,
    title TEXT NOT NULL,
    mode TEXT NOT NULL CHECK (mode IN ('code', 'paper', 'brief', 'review', 'goal')),
    status TEXT NOT NULL CHECK (status IN ('idle', 'running', 'waiting', 'failed', 'archived')),
    model TEXT,
    workspace_path TEXT NOT NULL,
    worktree_path TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    archived_at TEXT,
    CHECK (
        (status = 'archived' AND archived_at IS NOT NULL) OR
        (status <> 'archived' AND archived_at IS NULL)
    )
);
CREATE INDEX idx_threads_project_updated ON threads(project_id, updated_at DESC);

CREATE TABLE turns (
    id TEXT PRIMARY KEY,
    thread_id TEXT NOT NULL REFERENCES threads(id) ON DELETE CASCADE,
    ordinal INTEGER NOT NULL CHECK (ordinal > 0),
    prompt TEXT NOT NULL,
    status TEXT NOT NULL CHECK (
        status IN ('queued', 'running', 'waiting_approval', 'completed', 'failed', 'interrupted')
    ),
    stop_reason TEXT,
    error_code TEXT,
    error_message TEXT,
    started_at TEXT,
    completed_at TEXT,
    UNIQUE(thread_id, ordinal),
    UNIQUE(id, thread_id),
    CHECK (
        (status IN ('completed', 'failed', 'interrupted') AND completed_at IS NOT NULL) OR
        (status NOT IN ('completed', 'failed', 'interrupted') AND completed_at IS NULL)
    ),
    CHECK (
        (status = 'failed' AND error_code IS NOT NULL) OR
        (status <> 'failed' AND error_code IS NULL AND error_message IS NULL)
    )
);
CREATE INDEX idx_turns_thread ON turns(thread_id, ordinal);

CREATE TABLE items (
    id TEXT PRIMARY KEY,
    thread_id TEXT NOT NULL REFERENCES threads(id) ON DELETE CASCADE,
    turn_id TEXT NOT NULL,
    ordinal INTEGER NOT NULL CHECK (ordinal > 0),
    kind TEXT NOT NULL CHECK (kind IN (
        'user_message', 'assistant_message', 'reasoning_summary', 'plan',
        'tool_call', 'command_execution', 'file_change', 'diff', 'test_result',
        'approval_request', 'workflow_stage', 'artifact', 'error', 'completion'
    )),
    status TEXT NOT NULL CHECK (status IN ('pending', 'in_progress', 'completed', 'failed', 'declined')),
    summary TEXT NOT NULL,
    payload_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(turn_id, ordinal),
    UNIQUE(id, thread_id, turn_id),
    FOREIGN KEY(turn_id, thread_id) REFERENCES turns(id, thread_id) ON DELETE CASCADE
);
CREATE INDEX idx_items_thread ON items(thread_id, created_at, ordinal);

CREATE TABLE approvals (
    id TEXT PRIMARY KEY,
    thread_id TEXT NOT NULL REFERENCES threads(id) ON DELETE CASCADE,
    turn_id TEXT NOT NULL,
    item_id TEXT NOT NULL,
    category TEXT NOT NULL CHECK (category IN ('command', 'file_write', 'network', 'external_tool', 'destructive')),
    status TEXT NOT NULL CHECK (status IN ('pending', 'approved_once', 'approved_session', 'denied', 'cancelled', 'expired')),
    request_json TEXT NOT NULL,
    decision_json TEXT,
    requested_at TEXT NOT NULL,
    resolved_at TEXT,
    FOREIGN KEY(turn_id, thread_id) REFERENCES turns(id, thread_id) ON DELETE CASCADE,
    FOREIGN KEY(item_id, thread_id, turn_id)
        REFERENCES items(id, thread_id, turn_id) ON DELETE CASCADE,
    CHECK (
        (status = 'pending' AND decision_json IS NULL AND resolved_at IS NULL) OR
        (status <> 'pending' AND decision_json IS NOT NULL AND resolved_at IS NOT NULL)
    )
);
CREATE INDEX idx_approvals_pending ON approvals(thread_id, status);

CREATE TABLE workflow_runs (
    id TEXT PRIMARY KEY,
    thread_id TEXT NOT NULL REFERENCES threads(id) ON DELETE CASCADE,
    turn_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('queued', 'running', 'waiting', 'completed', 'failed', 'cancelled')),
    current_stage TEXT,
    progress_current INTEGER NOT NULL DEFAULT 0 CHECK (progress_current >= 0),
    progress_total INTEGER,
    checkpoint_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    completed_at TEXT,
    UNIQUE(id, thread_id),
    FOREIGN KEY(turn_id, thread_id) REFERENCES turns(id, thread_id) ON DELETE CASCADE,
    CHECK (progress_total IS NULL OR (progress_total >= 0 AND progress_current <= progress_total)),
    CHECK (
        (status IN ('completed', 'failed', 'cancelled') AND completed_at IS NOT NULL) OR
        (status NOT IN ('completed', 'failed', 'cancelled') AND completed_at IS NULL)
    )
);
CREATE INDEX idx_workflows_thread ON workflow_runs(thread_id, updated_at DESC);

CREATE TABLE artifacts (
    id TEXT PRIMARY KEY,
    thread_id TEXT NOT NULL REFERENCES threads(id) ON DELETE CASCADE,
    turn_id TEXT REFERENCES turns(id) ON DELETE SET NULL,
    workflow_run_id TEXT REFERENCES workflow_runs(id) ON DELETE SET NULL,
    kind TEXT NOT NULL,
    name TEXT NOT NULL,
    media_type TEXT NOT NULL,
    storage_path TEXT NOT NULL,
    byte_size INTEGER CHECK (byte_size IS NULL OR byte_size >= 0),
    metadata_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL
);
CREATE INDEX idx_artifacts_thread ON artifacts(thread_id, created_at DESC);

CREATE TABLE event_log (
    id TEXT PRIMARY KEY,
    thread_id TEXT NOT NULL REFERENCES threads(id) ON DELETE CASCADE,
    sequence INTEGER NOT NULL CHECK (sequence > 0),
    type TEXT NOT NULL,
    turn_id TEXT REFERENCES turns(id) ON DELETE SET NULL,
    item_id TEXT REFERENCES items(id) ON DELETE SET NULL,
    timestamp TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    UNIQUE(thread_id, sequence)
);
CREATE INDEX idx_events_replay ON event_log(thread_id, sequence);

CREATE TRIGGER enforce_artifact_scope_insert
BEFORE INSERT ON artifacts
WHEN
    (NEW.turn_id IS NOT NULL AND NOT EXISTS (
        SELECT 1 FROM turns WHERE id = NEW.turn_id AND thread_id = NEW.thread_id
    )) OR
    (NEW.workflow_run_id IS NOT NULL AND NOT EXISTS (
        SELECT 1 FROM workflow_runs WHERE id = NEW.workflow_run_id AND thread_id = NEW.thread_id
    ))
BEGIN
    SELECT RAISE(ABORT, 'artifact references a different thread');
END;

CREATE TRIGGER enforce_event_scope_insert
BEFORE INSERT ON event_log
WHEN
    (NEW.turn_id IS NOT NULL AND NOT EXISTS (
        SELECT 1 FROM turns WHERE id = NEW.turn_id AND thread_id = NEW.thread_id
    )) OR
    (NEW.item_id IS NOT NULL AND NOT EXISTS (
        SELECT 1 FROM items WHERE id = NEW.item_id AND thread_id = NEW.thread_id
    ))
BEGIN
    SELECT RAISE(ABORT, 'event references a different thread');
END;

CREATE TABLE legacy_imports (
    source_key TEXT PRIMARY KEY,
    source_session_id TEXT NOT NULL,
    project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    thread_id TEXT NOT NULL REFERENCES threads(id) ON DELETE CASCADE,
    imported_at TEXT NOT NULL
);
"""

_DROP_INITIAL_SCHEMA = r"""
DROP TABLE IF EXISTS legacy_imports;
DROP TABLE IF EXISTS event_log;
DROP TABLE IF EXISTS artifacts;
DROP TABLE IF EXISTS workflow_runs;
DROP TABLE IF EXISTS approvals;
DROP TABLE IF EXISTS items;
DROP TABLE IF EXISTS turns;
DROP TABLE IF EXISTS threads;
DROP TABLE IF EXISTS projects;
"""

_WORKFLOW_LIFECYCLE_V2 = r"""
ALTER TABLE workflow_runs ADD COLUMN input_json TEXT NOT NULL DEFAULT '{}';
ALTER TABLE workflow_runs ADD COLUMN result_json TEXT NOT NULL DEFAULT '{}';
ALTER TABLE workflow_runs ADD COLUMN attempt INTEGER NOT NULL DEFAULT 1;
ALTER TABLE workflow_runs ADD COLUMN retry_of TEXT REFERENCES workflow_runs(id) ON DELETE SET NULL;
ALTER TABLE workflow_runs ADD COLUMN started_at TEXT;
ALTER TABLE workflow_runs ADD COLUMN error_code TEXT;
ALTER TABLE workflow_runs ADD COLUMN error_message TEXT;
CREATE INDEX idx_workflows_status ON workflow_runs(status, updated_at DESC);
CREATE INDEX idx_workflows_retry ON workflow_runs(retry_of, attempt);
"""

_DROP_WORKFLOW_LIFECYCLE_V2 = r"""
DROP INDEX IF EXISTS idx_workflows_retry;
DROP INDEX IF EXISTS idx_workflows_status;
ALTER TABLE workflow_runs DROP COLUMN error_message;
ALTER TABLE workflow_runs DROP COLUMN error_code;
ALTER TABLE workflow_runs DROP COLUMN started_at;
ALTER TABLE workflow_runs DROP COLUMN retry_of;
ALTER TABLE workflow_runs DROP COLUMN attempt;
ALTER TABLE workflow_runs DROP COLUMN result_json;
ALTER TABLE workflow_runs DROP COLUMN input_json;
"""

_AUTOMATIONS_V3 = r"""
CREATE TABLE automations (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    thread_id TEXT NOT NULL UNIQUE REFERENCES threads(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    prompt TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('enabled', 'paused')),
    schedule_kind TEXT NOT NULL CHECK (schedule_kind IN ('manual', 'interval')),
    interval_seconds INTEGER,
    next_run_at TEXT,
    last_run_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    CHECK (
        (
            schedule_kind = 'manual' AND
            interval_seconds IS NULL AND
            next_run_at IS NULL
        ) OR (
            schedule_kind = 'interval' AND
            interval_seconds >= 60 AND
            (status = 'paused' OR next_run_at IS NOT NULL)
        )
    )
);
CREATE INDEX idx_automations_project ON automations(project_id, updated_at DESC);
CREATE INDEX idx_automations_due
    ON automations(status, schedule_kind, next_run_at);

CREATE TABLE automation_runs (
    id TEXT PRIMARY KEY,
    automation_id TEXT NOT NULL REFERENCES automations(id) ON DELETE CASCADE,
    thread_id TEXT NOT NULL REFERENCES threads(id) ON DELETE CASCADE,
    turn_id TEXT REFERENCES turns(id) ON DELETE SET NULL,
    trigger TEXT NOT NULL CHECK (trigger IN ('manual', 'scheduled')),
    status TEXT NOT NULL CHECK (
        status IN (
            'queued', 'running', 'waiting', 'completed',
            'failed', 'interrupted', 'skipped'
        )
    ),
    scheduled_for TEXT NOT NULL,
    detail TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    started_at TEXT,
    completed_at TEXT,
    CHECK (
        (
            status IN ('completed', 'failed', 'interrupted', 'skipped') AND
            completed_at IS NOT NULL
        ) OR (
            status NOT IN ('completed', 'failed', 'interrupted', 'skipped') AND
            completed_at IS NULL
        )
    )
);
CREATE INDEX idx_automation_runs_job
    ON automation_runs(automation_id, created_at DESC);
CREATE INDEX idx_automation_runs_turn ON automation_runs(turn_id);
CREATE INDEX idx_automation_runs_active
    ON automation_runs(status, updated_at DESC);

CREATE TRIGGER enforce_automation_thread_scope_insert
BEFORE INSERT ON automations
WHEN NOT EXISTS (
    SELECT 1 FROM threads
    WHERE id = NEW.thread_id AND project_id = NEW.project_id
)
BEGIN
    SELECT RAISE(ABORT, 'automation references a different project');
END;

CREATE TRIGGER enforce_automation_run_scope_insert
BEFORE INSERT ON automation_runs
WHEN
    NOT EXISTS (
        SELECT 1 FROM automations
        WHERE id = NEW.automation_id AND thread_id = NEW.thread_id
    ) OR (
        NEW.turn_id IS NOT NULL AND NOT EXISTS (
            SELECT 1 FROM turns
            WHERE id = NEW.turn_id AND thread_id = NEW.thread_id
        )
    )
BEGIN
    SELECT RAISE(ABORT, 'automation run references a different thread');
END;

CREATE TRIGGER enforce_automation_run_scope_update
BEFORE UPDATE OF automation_id, thread_id, turn_id ON automation_runs
WHEN
    NOT EXISTS (
        SELECT 1 FROM automations
        WHERE id = NEW.automation_id AND thread_id = NEW.thread_id
    ) OR (
        NEW.turn_id IS NOT NULL AND NOT EXISTS (
            SELECT 1 FROM turns
            WHERE id = NEW.turn_id AND thread_id = NEW.thread_id
        )
    )
BEGIN
    SELECT RAISE(ABORT, 'automation run references a different thread');
END;
"""

_DROP_AUTOMATIONS_V3 = r"""
DROP TRIGGER IF EXISTS enforce_automation_run_scope_update;
DROP TRIGGER IF EXISTS enforce_automation_run_scope_insert;
DROP TRIGGER IF EXISTS enforce_automation_thread_scope_insert;
DROP TABLE IF EXISTS automation_runs;
DROP TABLE IF EXISTS automations;
"""

_TURN_SKILLS_V4 = r"""
ALTER TABLE turns
    ADD COLUMN skill_ids_json TEXT NOT NULL DEFAULT '[]';
"""

_DROP_TURN_SKILLS_V4 = r"""
ALTER TABLE turns DROP COLUMN skill_ids_json;
"""

_LLM_EXECUTION_PROFILES_V5 = r"""
ALTER TABLE threads ADD COLUMN connection_id TEXT;
ALTER TABLE turns ADD COLUMN execution_profile_json TEXT;
"""

_DROP_LLM_EXECUTION_PROFILES_V5 = r"""
ALTER TABLE turns DROP COLUMN execution_profile_json;
ALTER TABLE threads DROP COLUMN connection_id;
"""

_GOAL_TURN_LINKS_V6 = r"""
ALTER TABLE turns ADD COLUMN goal_id TEXT;
ALTER TABLE turns ADD COLUMN goal_definition_revision INTEGER;
ALTER TABLE turns ADD COLUMN goal_attempt_id TEXT;
CREATE UNIQUE INDEX idx_turns_goal_attempt
    ON turns(goal_attempt_id)
    WHERE goal_attempt_id IS NOT NULL;
"""

_DROP_GOAL_TURN_LINKS_V6 = r"""
DROP INDEX IF EXISTS idx_turns_goal_attempt;
ALTER TABLE turns DROP COLUMN goal_attempt_id;
ALTER TABLE turns DROP COLUMN goal_definition_revision;
ALTER TABLE turns DROP COLUMN goal_id;
"""

_THREAD_REASONING_EFFORT_V7 = r"""
ALTER TABLE threads ADD COLUMN reasoning_effort TEXT;
"""

_DROP_THREAD_REASONING_EFFORT_V7 = r"""
ALTER TABLE threads DROP COLUMN reasoning_effort;
"""

_AUTOMATION_EXECUTION_FACTS_V8 = r"""
DROP TRIGGER IF EXISTS enforce_automation_run_scope_update;
DROP TRIGGER IF EXISTS enforce_automation_run_scope_insert;
DROP TRIGGER IF EXISTS enforce_automation_thread_scope_insert;
DROP INDEX IF EXISTS idx_automation_runs_active;
DROP INDEX IF EXISTS idx_automation_runs_turn;
DROP INDEX IF EXISTS idx_automation_runs_job;
DROP INDEX IF EXISTS idx_automations_due;
DROP INDEX IF EXISTS idx_automations_project;

ALTER TABLE automation_runs RENAME TO automation_runs_v7;
ALTER TABLE automations RENAME TO automations_v7;

CREATE TABLE automations (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    thread_id TEXT NOT NULL UNIQUE REFERENCES threads(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    current_revision_id TEXT NOT NULL,
    status TEXT NOT NULL CHECK (
        status IN ('enabled', 'paused', 'retired')
    ),
    schedule_kind TEXT NOT NULL CHECK (
        schedule_kind IN ('manual', 'interval')
    ),
    interval_seconds INTEGER,
    next_run_at TEXT,
    last_run_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    FOREIGN KEY(current_revision_id, id)
        REFERENCES automation_revisions(id, automation_id)
        ON DELETE NO ACTION DEFERRABLE INITIALLY DEFERRED,
    CHECK (
        (
            schedule_kind = 'manual' AND
            interval_seconds IS NULL AND
            next_run_at IS NULL
        ) OR (
            schedule_kind = 'interval' AND
            interval_seconds >= 60 AND
            (status <> 'enabled' OR next_run_at IS NOT NULL)
        )
    ),
    CHECK (status <> 'retired' OR next_run_at IS NULL)
);

CREATE TABLE automation_revisions (
    id TEXT PRIMARY KEY,
    automation_id TEXT NOT NULL,
    ordinal INTEGER NOT NULL CHECK (ordinal > 0),
    instruction TEXT NOT NULL CHECK (length(trim(instruction)) > 0),
    created_at TEXT NOT NULL,
    UNIQUE(automation_id, ordinal),
    UNIQUE(id, automation_id),
    FOREIGN KEY(automation_id) REFERENCES automations(id)
        ON DELETE CASCADE DEFERRABLE INITIALLY DEFERRED
);

CREATE TABLE automation_occurrences (
    id TEXT PRIMARY KEY,
    automation_id TEXT NOT NULL REFERENCES automations(id) ON DELETE CASCADE,
    kind TEXT NOT NULL CHECK (kind IN ('manual', 'scheduled')),
    occurrence_key TEXT NOT NULL CHECK (length(trim(occurrence_key)) > 0),
    nominal_at TEXT NOT NULL,
    observed_at TEXT NOT NULL,
    UNIQUE(automation_id, kind, occurrence_key),
    UNIQUE(id, automation_id)
);

CREATE TABLE automation_runs (
    id TEXT PRIMARY KEY,
    automation_id TEXT NOT NULL REFERENCES automations(id) ON DELETE CASCADE,
    revision_id TEXT NOT NULL,
    occurrence_id TEXT NOT NULL UNIQUE,
    goal_id TEXT,
    thread_id TEXT NOT NULL REFERENCES threads(id) ON DELETE NO ACTION,
    turn_id TEXT REFERENCES turns(id) ON DELETE SET NULL,
    trigger TEXT NOT NULL CHECK (trigger IN ('manual', 'scheduled')),
    status TEXT NOT NULL CHECK (
        status IN (
            'queued', 'running', 'waiting', 'blocked', 'completed',
            'failed', 'interrupted', 'skipped'
        )
    ),
    scheduled_for TEXT NOT NULL,
    detail TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    started_at TEXT,
    completed_at TEXT,
    FOREIGN KEY(revision_id, automation_id)
        REFERENCES automation_revisions(id, automation_id)
        ON DELETE NO ACTION,
    FOREIGN KEY(occurrence_id, automation_id)
        REFERENCES automation_occurrences(id, automation_id)
        ON DELETE NO ACTION,
    CHECK (
        (
            status IN ('completed', 'failed', 'interrupted', 'skipped') AND
            completed_at IS NOT NULL
        ) OR (
            status NOT IN ('completed', 'failed', 'interrupted', 'skipped') AND
            completed_at IS NULL
        )
    )
);

INSERT INTO automations (
    id, project_id, thread_id, name, current_revision_id, status,
    schedule_kind, interval_seconds, next_run_at, last_run_at,
    created_at, updated_at
)
SELECT
    id, project_id, thread_id, name, 'arev_legacy_' || id, status,
    schedule_kind, interval_seconds, next_run_at, last_run_at,
    created_at, updated_at
FROM automations_v7;

INSERT INTO automation_revisions (
    id, automation_id, ordinal, instruction, created_at
)
SELECT
    'arev_legacy_' || id, id, 1, prompt, created_at
FROM automations_v7;

INSERT INTO automation_occurrences (
    id, automation_id, kind, occurrence_key, nominal_at, observed_at
)
SELECT
    'aocc_legacy_' || id,
    automation_id,
    trigger,
    'legacy:' || id,
    scheduled_for,
    created_at
FROM automation_runs_v7;

INSERT INTO automation_runs (
    id, automation_id, revision_id, occurrence_id, goal_id, thread_id,
    turn_id, trigger, status, scheduled_for, detail, created_at,
    updated_at, started_at, completed_at
)
SELECT
    id,
    automation_id,
    'arev_legacy_' || automation_id,
    'aocc_legacy_' || id,
    (
        SELECT goal_id
        FROM turns
        WHERE turns.id = automation_runs_v7.turn_id
    ),
    thread_id,
    turn_id,
    trigger,
    status,
    scheduled_for,
    detail,
    created_at,
    updated_at,
    started_at,
    completed_at
FROM automation_runs_v7;

UPDATE automation_runs
SET
    status = 'interrupted',
    detail = CASE
        WHEN detail = '' THEN
            'Interrupted during v8 migration: superseded duplicate open run'
        ELSE
            detail || '; interrupted during v8 migration: superseded duplicate open run'
    END,
    updated_at = CASE
        WHEN updated_at < created_at THEN created_at
        ELSE updated_at
    END,
    completed_at = COALESCE(completed_at, updated_at, created_at)
WHERE id IN (
    SELECT id
    FROM (
        SELECT
            id,
            ROW_NUMBER() OVER (
                PARTITION BY automation_id
                ORDER BY updated_at DESC, created_at DESC, id DESC
            ) AS open_rank
        FROM automation_runs
        WHERE status IN ('queued', 'running', 'waiting', 'blocked')
    )
    WHERE open_rank > 1
);

UPDATE automation_runs
SET
    goal_id = NULL,
    turn_id = NULL,
    status = 'interrupted',
    detail = CASE
        WHEN detail = '' THEN
            'Interrupted during v8 migration: duplicate Goal ownership'
        ELSE
            detail || '; interrupted during v8 migration: duplicate Goal ownership'
    END,
    updated_at = CASE
        WHEN updated_at < created_at THEN created_at
        ELSE updated_at
    END,
    completed_at = COALESCE(completed_at, updated_at, created_at)
WHERE id IN (
    SELECT id
    FROM (
        SELECT
            id,
            ROW_NUMBER() OVER (
                PARTITION BY goal_id
                ORDER BY
                    CASE WHEN turn_id IS NOT NULL THEN 0 ELSE 1 END,
                    CASE
                        WHEN status IN ('queued', 'running', 'waiting', 'blocked')
                        THEN 0
                        ELSE 1
                    END,
                    updated_at DESC,
                    created_at DESC,
                    id DESC
            ) AS goal_rank
        FROM automation_runs
        WHERE goal_id IS NOT NULL
    )
    WHERE goal_rank > 1
);

DROP TABLE automation_runs_v7;
DROP TABLE automations_v7;

CREATE INDEX idx_automations_project
    ON automations(project_id, updated_at DESC);
CREATE INDEX idx_automations_due
    ON automations(status, schedule_kind, next_run_at);
CREATE INDEX idx_automation_revisions_definition
    ON automation_revisions(automation_id, ordinal DESC);
CREATE INDEX idx_automation_occurrences_nominal
    ON automation_occurrences(automation_id, nominal_at DESC);
CREATE INDEX idx_automation_runs_job
    ON automation_runs(automation_id, created_at DESC);
CREATE INDEX idx_automation_runs_turn ON automation_runs(turn_id);
CREATE UNIQUE INDEX idx_automation_runs_goal
    ON automation_runs(goal_id)
    WHERE goal_id IS NOT NULL;
CREATE INDEX idx_automation_runs_active
    ON automation_runs(status, updated_at DESC);
CREATE UNIQUE INDEX idx_automation_runs_one_open
    ON automation_runs(automation_id)
    WHERE status IN ('queued', 'running', 'waiting', 'blocked');

CREATE TRIGGER enforce_automation_thread_scope_insert
BEFORE INSERT ON automations
WHEN NOT EXISTS (
    SELECT 1 FROM threads
    WHERE id = NEW.thread_id AND project_id = NEW.project_id
)
BEGIN
    SELECT RAISE(ABORT, 'automation references a different project');
END;

CREATE TRIGGER enforce_automation_thread_scope_update
BEFORE UPDATE OF project_id, thread_id ON automations
WHEN NOT EXISTS (
    SELECT 1 FROM threads
    WHERE id = NEW.thread_id AND project_id = NEW.project_id
)
BEGIN
    SELECT RAISE(ABORT, 'automation references a different project');
END;

CREATE TRIGGER prevent_automation_revision_update
BEFORE UPDATE ON automation_revisions
BEGIN
    SELECT RAISE(ABORT, 'automation revisions are immutable');
END;

CREATE TRIGGER prevent_automation_occurrence_update
BEFORE UPDATE ON automation_occurrences
BEGIN
    SELECT RAISE(ABORT, 'automation occurrences are immutable');
END;

CREATE TRIGGER enforce_automation_run_scope_insert
BEFORE INSERT ON automation_runs
WHEN
    NOT EXISTS (
        SELECT 1 FROM automations
        WHERE id = NEW.automation_id AND thread_id = NEW.thread_id
    ) OR
    NOT EXISTS (
        SELECT 1 FROM automation_occurrences
        WHERE
            id = NEW.occurrence_id AND
            automation_id = NEW.automation_id AND
            kind = NEW.trigger AND
            nominal_at = NEW.scheduled_for
    ) OR (
        NEW.turn_id IS NOT NULL AND NOT EXISTS (
            SELECT 1 FROM turns
            WHERE
                id = NEW.turn_id AND
                thread_id = NEW.thread_id AND
                (NEW.goal_id IS NULL OR goal_id = NEW.goal_id)
        )
    )
BEGIN
    SELECT RAISE(ABORT, 'automation run references inconsistent execution scope');
END;

CREATE TRIGGER enforce_automation_run_scope_update
BEFORE UPDATE OF
    automation_id, revision_id, occurrence_id, goal_id,
    thread_id, turn_id, trigger, scheduled_for
ON automation_runs
WHEN
    NOT EXISTS (
        SELECT 1 FROM automations
        WHERE id = NEW.automation_id AND thread_id = NEW.thread_id
    ) OR
    NOT EXISTS (
        SELECT 1 FROM automation_occurrences
        WHERE
            id = NEW.occurrence_id AND
            automation_id = NEW.automation_id AND
            kind = NEW.trigger AND
            nominal_at = NEW.scheduled_for
    ) OR (
        NEW.turn_id IS NOT NULL AND NOT EXISTS (
            SELECT 1 FROM turns
            WHERE
                id = NEW.turn_id AND
                thread_id = NEW.thread_id AND
                (NEW.goal_id IS NULL OR goal_id = NEW.goal_id)
        )
    )
BEGIN
    SELECT RAISE(ABORT, 'automation run references inconsistent execution scope');
END;
"""
