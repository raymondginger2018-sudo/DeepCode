"""Shared constants/types for workflow_service and its split modules."""

from __future__ import annotations

from __future__ import annotations
import asyncio
import logging
import threading
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from core.application.errors import (
    ArtifactNotFoundError,
    ConflictError,
    InvalidArgumentError,
    ProjectNotTrustedError,
    ThreadNotFoundError,
    TurnAlreadyRunningError,
    WorkflowInteractionError,
    WorkflowNotFoundError,
)
from core.application.event_service import EventBroker
from core.application.execution_coordinator import (
    ExecutionCoordinator,
    ExecutionDispatch,
    OrphanedExecution,
)
from core.application.execution_registry import ExecutionRegistry
from core.application.llm_configuration_service import LLMConfigurationService
from core.application.views import (
    artifact_view,
    item_view,
    thread_view,
    turn_view,
    workflow_view,
)
from core.application.workflow_adapter import (
    DefaultWorkflowRunner,
    WorkflowCallbacks,
    WorkflowExecutionRequest,
    WorkflowOutcome,
    WorkflowRunner,
)
from core.application.workspace_service import WorkspaceService
from core.compat.runtime import DeepCodeRuntime, use_runtime
from core.config import load_config_for_workspace
from core.domain.artifact import Artifact
from core.domain.common import JsonObject, new_id, utc_now, validate_json_object
from core.domain.event import DomainEvent
from core.domain.execution_profile import ExecutionProfile, ExecutionSelection
from core.domain.item import Item, ItemKind, ItemStatus
from core.domain.project import TrustState
from core.domain.runtime_coordination import ResourceClaim
from core.domain.thread import ThreadStatus
from core.domain.turn import Turn, TurnExecutor, TurnStatus
from core.domain.workflow import WorkflowRun, WorkflowStatus
from core.persistence.coordination_repository import RuntimeCoordinationRepository
from core.persistence.database import Database
from core.persistence.event_repository import EventRepository
from core.persistence.execution_repository import (
    ItemRepository,
    TurnRepository,
    TurnWriteConflictError,
)
from core.persistence.project_repository import ProjectRepository
from core.persistence.thread_repository import ThreadRepository
from core.persistence.workflow_repository import ArtifactRepository, WorkflowRepository
from core.sessions import SessionStore


MAX_SUMMARY_LENGTH = 4_000


@dataclass(slots=True)
class _InteractionWaiter:
    interaction_id: str
    loop: asyncio.AbstractEventLoop
    future: asyncio.Future[None]
