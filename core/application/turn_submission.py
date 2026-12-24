"""Turn admission and submission mixin for TurnService."""

from __future__ import annotations

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import replace

from core.application.errors import (
    ConflictError,
    DuplicateMessageConflictError,
    EmptyInputError,
    InvalidArgumentError,
    ProjectNotTrustedError,
    ThreadNotFoundError,
    ThreadUnreadableError,
    TurnAlreadyRunningError,
)
from core.application.goal_turn_port import (
    GoalTurnAssociation,
)
from core.application.input_identity import submission_fingerprint
from core.application.turn_queries import TurnSnapshot
from core.application.views import (
    item_view,
    thread_view,
    turn_view,
)
from core.domain.common import utc_now
from core.domain.event import DomainEvent
from core.domain.execution_permission import ExecutionPermissionMode
from core.domain.execution_profile import ExecutionProfile, ExecutionSelection
from core.domain.execution_security import (
    ExecutionSecurityProfile,
    parse_access_preset_override,
)
from core.domain.item import Item, ItemKind, ItemStatus
from core.domain.message_provenance import (
    ClientSurface,
    TurnInputDelivery,
    TurnInputSource,
)
from core.domain.project import TrustState
from core.domain.runtime_coordination import ExecutionClass
from core.domain.thread import ThreadStatus
from core.domain.turn import Turn
from core.events import Event
from core.persistence.event_repository import EventRepository
from core.persistence.execution_repository import (
    ApprovalRepository,
    ItemRepository,
    TurnRepository,
)
from core.persistence.project_repository import ProjectRepository
from core.persistence.thread_repository import ThreadRepository
from core.skills.models import MAX_SELECTED_SKILLS, SkillSelection

from core.application.turn_types import (
    ParticipantResultT,
    MAX_TURN_IMAGES,
    _checkpoints_enabled,
    TurnAdmissionContext,
    TurnTransactionContext,
    TurnTransactionContribution,
    TurnTransactionParticipant,
    TurnSubmissionResult,
    _TurnSubmission,
    _retry_origin,
    _execution_class_for,
)


class TurnSubmissionMixin:
    def start(
        self,
        thread_id: str,
        *,
        prompt: str,
        message_id: str | None = None,
        skill_ids: tuple[str, ...] = (),
        connection_id: str | None = None,
        model: str | None = None,
        reasoning_effort: str | None = None,
        images: tuple[str, ...] = (),
        event_observer: Callable[[Event], None] | None = None,
        client_surface: ClientSurface = ClientSurface.INTERNAL,
        input_source: TurnInputSource = TurnInputSource.START,
        expected_goal_id: str | None = None,
        execution_class: ExecutionClass | None = None,
        execution_security_profile: ExecutionSecurityProfile | None = None,
        execution_permission_mode: ExecutionPermissionMode | None = None,
    ) -> TurnSnapshot:
        with self._goal_submission(thread_id) as association:
            self._require_goal_association(association, expected_goal_id)
            submission = self._submit(
                thread_id,
                prompt=prompt,
                images=images,
                skill_ids=self._merge_goal_skills(skill_ids, association),
                connection_id=connection_id,
                model=model,
                reasoning_effort=reasoning_effort,
                queue_if_busy=False,
                event_observer=event_observer,
                input_message_id=message_id,
                requested_skill_ids=skill_ids,
                client_surface=client_surface,
                input_source=input_source,
                input_delivery=TurnInputDelivery.CURRENT_TURN,
                execution_class=(execution_class or _execution_class_for(input_source)),
                execution_security_profile_override=execution_security_profile,
                execution_permission_mode_override=execution_permission_mode,
                goal_id=association.goal_id if association is not None else None,
                goal_turn_settlement_ids=(
                    association.turn_settlement_ids
                    if association is not None
                    else frozenset()
                ),
            )
        return self._activate_submission(submission).snapshot

    def start_with_participant(
        self,
        thread_id: str,
        *,
        prompt: str,
        participant: TurnTransactionParticipant[ParticipantResultT],
        reservation_id: str | None = None,
        skill_ids: tuple[str, ...] = (),
        connection_id: str | None = None,
        model: str | None = None,
        reasoning_effort: str | None = None,
        event_observer: Callable[[Event], None] | None = None,
        client_surface: ClientSurface = ClientSurface.INTERNAL,
        input_source: TurnInputSource = TurnInputSource.START,
        expected_goal_id: str | None = None,
        execution_class: ExecutionClass | None = None,
        execution_security_profile: ExecutionSecurityProfile | None = None,
        execution_permission_mode: ExecutionPermissionMode | None = None,
    ) -> TurnSubmissionResult[ParticipantResultT]:
        """Start a Turn and atomically persist one owner-provided sidecar.

        The participant runs after the Turn, initial user Item, running Thread,
        and their events have been written, but before the transaction commits.
        It must perform all writes through ``context.connection`` and return any
        DomainEvents appended with that connection. TurnService publishes both
        core and participant events only after the shared commit. Any participant
        exception rolls back the entire submission and prevents scheduling.
        """

        with self._goal_submission(thread_id) as association:
            self._require_goal_association(association, expected_goal_id)
            submission = self._submit(
                thread_id,
                prompt=prompt,
                skill_ids=self._merge_goal_skills(skill_ids, association),
                connection_id=connection_id,
                model=model,
                reasoning_effort=reasoning_effort,
                queue_if_busy=False,
                event_observer=event_observer,
                client_surface=client_surface,
                input_source=input_source,
                input_delivery=TurnInputDelivery.CURRENT_TURN,
                execution_class=(execution_class or _execution_class_for(input_source)),
                execution_security_profile_override=execution_security_profile,
                execution_permission_mode_override=execution_permission_mode,
                goal_id=association.goal_id if association is not None else None,
                goal_turn_settlement_ids=(
                    association.turn_settlement_ids
                    if association is not None
                    else frozenset()
                ),
                reservation_id=reservation_id,
                transaction_participant=participant,
            )
        submission = self._activate_submission(submission)
        contribution = submission.participant
        if contribution is None:
            raise AssertionError("Turn transaction participant did not run")
        return TurnSubmissionResult(
            snapshot=submission.snapshot,
            participant_result=contribution.value,
        )

    def enqueue(
        self,
        thread_id: str,
        *,
        prompt: str,
        message_id: str | None = None,
        skill_ids: tuple[str, ...] = (),
        connection_id: str | None = None,
        model: str | None = None,
        reasoning_effort: str | None = None,
        images: tuple[str, ...] = (),
        execution_permission_mode: ExecutionPermissionMode | None = None,
        event_observer: Callable[[Event], None] | None = None,
        client_surface: ClientSurface = ClientSurface.INTERNAL,
    ) -> TurnSnapshot:
        """Persist a next Turn and run it after earlier Turns settle."""

        with self._goal_submission(thread_id) as association:
            submission = self._submit(
                thread_id,
                prompt=prompt,
                images=images,
                skill_ids=self._merge_goal_skills(skill_ids, association),
                connection_id=connection_id,
                model=model,
                reasoning_effort=reasoning_effort,
                queue_if_busy=True,
                event_observer=event_observer,
                input_message_id=message_id,
                requested_skill_ids=skill_ids,
                client_surface=client_surface,
                input_source=TurnInputSource.QUEUE,
                input_delivery=TurnInputDelivery.NEXT_TURN,
                execution_class=ExecutionClass.INTERACTIVE,
                execution_permission_mode_override=execution_permission_mode,
                goal_id=association.goal_id if association is not None else None,
                goal_turn_settlement_ids=(
                    association.turn_settlement_ids
                    if association is not None
                    else frozenset()
                ),
            )
        return self._activate_submission(submission).snapshot

    def _submit(
        self,
        thread_id: str,
        *,
        prompt: str,
        images: tuple[str, ...] = (),
        skill_ids: tuple[str, ...],
        connection_id: str | None,
        model: str | None,
        reasoning_effort: str | None,
        queue_if_busy: bool,
        event_observer: Callable[[Event], None] | None,
        execution_profile_override: ExecutionProfile | None = None,
        execution_security_profile_override: ExecutionSecurityProfile | None = None,
        execution_permission_mode_override: ExecutionPermissionMode | None = None,
        goal_id: str | None = None,
        goal_turn_settlement_ids: frozenset[str] = frozenset(),
        input_message_id: str | None = None,
        requested_skill_ids: tuple[str, ...] | None = None,
        client_surface: ClientSurface = ClientSurface.INTERNAL,
        input_source: TurnInputSource = TurnInputSource.START,
        input_delivery: TurnInputDelivery = TurnInputDelivery.CURRENT_TURN,
        execution_class: ExecutionClass = ExecutionClass.INTERACTIVE,
        retry_of: Mapping[str, str] | None = None,
        reservation_id: str | None = None,
        transaction_participant: (
            TurnTransactionParticipant[ParticipantResultT] | None
        ) = None,
    ) -> _TurnSubmission[ParticipantResultT]:
        clean_prompt = prompt.strip()
        clean_images = tuple(str(url) for url in images if str(url).strip())
        if len(clean_images) > MAX_TURN_IMAGES:
            raise InvalidArgumentError(
                f"a turn may attach at most {MAX_TURN_IMAGES} images"
            )
        if not clean_prompt and not clean_images:
            raise EmptyInputError("turn prompt must not be empty")
        try:
            clean_skill_ids = tuple(
                SkillSelection(skill_id=skill_id).skill_id for skill_id in skill_ids
            )
            if len(set(clean_skill_ids)) != len(clean_skill_ids):
                raise ValueError("skill IDs must be unique")
            if len(clean_skill_ids) > MAX_SELECTED_SKILLS:
                raise ValueError(
                    f"a turn may select at most {MAX_SELECTED_SKILLS} Skills"
                )
        except (TypeError, ValueError) as exc:
            raise InvalidArgumentError(str(exc)) from exc
        fingerprint = (
            submission_fingerprint(
                prompt=clean_prompt,
                skill_ids=requested_skill_ids
                if requested_skill_ids is not None
                else clean_skill_ids,
                connection_id=connection_id,
                model=model,
                reasoning_effort=reasoning_effort,
                source=input_source,
                delivery=input_delivery,
                execution_class=execution_class,
                security_override=execution_security_profile_override,
                permission_override=execution_permission_mode_override,
            )
            if input_message_id is not None
            else None
        )
        events: list[DomainEvent] = []
        schedule_now = False
        participant_contribution: (
            TurnTransactionContribution[ParticipantResultT] | None
        ) = None
        with self.database.transaction() as connection:
            threads = ThreadRepository(connection)
            thread = threads.get(thread_id)
            if thread is None:
                raise ThreadNotFoundError(f"thread not found: {thread_id}")
            # JSONL Session metadata is canonical. A prior metadata update may
            # have committed before its disposable SQLite projection failed,
            # so admission revalidates the security override and repairs the
            # projection inside the same transaction that creates the Turn.
            canonical_session = self.session_store.get_session(thread_id)
            if (
                canonical_session is None
                and not self.session_store.is_deletion_pending(thread_id)
                and not self.session_store.is_missing(thread_id)
            ):
                # On disk but unreadable: a Turn could not see its history.
                raise ThreadUnreadableError(thread_id)
            if canonical_session is not None:
                try:
                    canonical_access = parse_access_preset_override(
                        canonical_session.metadata or {}
                    )
                except ValueError as exc:
                    raise ConflictError(
                        "canonical Session contains an invalid access preset override"
                    ) from exc
                if canonical_access is not thread.access_preset_override:
                    thread = replace(
                        thread,
                        access_preset_override=canonical_access,
                        updated_at=utc_now(),
                    )
                    threads.update(thread)
            if thread.status is ThreadStatus.ARCHIVED:
                raise ConflictError("cannot start a turn in an archived thread")
            project = ProjectRepository(connection).get(thread.project_id)
            if project is None:
                raise ConflictError("thread project is missing")
            if project.trust_state is not TrustState.TRUSTED:
                raise ProjectNotTrustedError(
                    "project must be trusted before agent execution"
                )
            self._refuse_if_running_elsewhere(thread_id)
            self._validate_workspace(thread, project.canonical_path)
            checkpoints_enabled = _checkpoints_enabled()
            turns = TurnRepository(connection)
            items = ItemRepository(connection)
            if input_message_id is not None:
                input_message_id = input_message_id.strip()
                if not input_message_id:
                    raise EmptyInputError("messageId must not be empty")
                existing_item = items.find_user_message_by_message_id(
                    thread_id,
                    input_message_id,
                )
                if existing_item is not None:
                    if (
                        existing_item.payload.get("text") != clean_prompt
                        or existing_item.payload.get("source") != input_source.value
                        or (
                            existing_item.payload.get("requestFingerprint") is not None
                            and existing_item.payload["requestFingerprint"]
                            != fingerprint
                        )
                    ):
                        raise DuplicateMessageConflictError(
                            "messageId was already used with different content"
                        )
                    existing_turn = turns.get(existing_item.turn_id)
                    if existing_turn is None:
                        raise DuplicateMessageConflictError(
                            "idempotent input references a missing Turn"
                        )
                    if existing_item.payload.get("requestFingerprint") is None:
                        # Older receipts did not preserve the requested selection.
                        # Check supplied selectors against their execution snapshot;
                        # omitted defaults continue to refer to the original Turn.
                        profile = existing_turn.execution_profile
                        if clean_skill_ids != existing_turn.skill_ids or any(
                            value is not None
                            and (profile is None or value != getattr(profile, name))
                            for value, name in (
                                (connection_id, "connection_id"),
                                (model, "model_id"),
                                (reasoning_effort, "reasoning_effort"),
                            )
                        ):
                            raise DuplicateMessageConflictError(
                                "messageId was already used with a different selection"
                            )
                    return _TurnSubmission(
                        TurnSnapshot(
                            existing_turn,
                            tuple(items.list_for_turn(existing_turn.id)),
                            tuple(
                                ApprovalRepository(connection).list_for_turn(
                                    existing_turn.id
                                )
                            ),
                        ),
                        duplicate=True,
                    )
            with self._admission_guard_lock:
                admission_guards = tuple(self._admission_guards)
            admission = TurnAdmissionContext(
                connection=connection,
                thread=thread,
                goal_id=goal_id,
                goal_turn_settlement_ids=goal_turn_settlement_ids,
                input_source=input_source,
                reservation_id=reservation_id,
                queue_if_busy=queue_if_busy,
            )
            for guard in admission_guards:
                guard(admission)
            active = turns.active_for_thread(thread_id)
            if active is not None and not queue_if_busy:
                raise TurnAlreadyRunningError(
                    f"thread already has an active Turn: {active.id}",
                    details={
                        "threadId": thread_id,
                        "actualTurnId": active.id,
                    },
                )
            schedule_now = active is None
            execution_profile = execution_profile_override
            if execution_profile is None:
                execution_profile = self.llm_configuration.resolve(
                    thread.workspace_path,
                    ExecutionSelection(
                        connection_id=connection_id or thread.connection_id,
                        model_id=model or thread.model,
                        reasoning_effort=(
                            reasoning_effort
                            if reasoning_effort is not None
                            else thread.reasoning_effort
                        ),
                        context_window=thread.context_window,
                    ),
                )
            # Refuse a doomed image turn at admission: the provider would
            # otherwise send the request, fail on the image, strip it and
            # retry blind — the user paid for a request that could never see
            # what they attached. Tool-produced images are handled separately
            # (the runner omits them and tells the model), because a tool
            # returning a screenshot must not abort an otherwise valid turn.
            if (
                clean_images
                and execution_profile.input_modalities is not None
                and "image" not in execution_profile.input_modalities
            ):
                raise InvalidArgumentError(
                    f"model '{execution_profile.model_id}' does not accept image "
                    "input; remove the attached image(s) or switch to an "
                    "image-capable model"
                )
            goal_turns = (
                turns.list_for_goal(thread_id, goal_id) if goal_id is not None else ()
            )
            execution_security_profile = self.execution_security_policy.resolve(
                thread,
                explicit_profile=execution_security_profile_override,
                explicit_permission_mode=execution_permission_mode_override,
                goal_turns=goal_turns,
            )
            execution_permission_mode = execution_security_profile.permission_mode
            turn = Turn(
                thread_id=thread_id,
                ordinal=turns.next_ordinal(thread_id),
                prompt=clean_prompt,
                skill_ids=clean_skill_ids,
                execution_profile=execution_profile,
                execution_permission_mode=execution_permission_mode,
                execution_security_profile=execution_security_profile,
                goal_id=goal_id,
                execution_class=execution_class,
                home_worker_id=self._submitting_worker_id(),
            )
            turns.add(turn)
            now = utc_now()
            input_metadata = {
                "client": client_surface.value,
                "delivery": input_delivery.value,
                "source": input_source.value,
                **({"retryOf": dict(retry_of)} if retry_of is not None else {}),
                **(
                    {"messageId": input_message_id, "requestFingerprint": fingerprint}
                    if input_message_id is not None
                    else {}
                ),
            }
            user_item = Item(
                thread_id=thread_id,
                turn_id=turn.id,
                ordinal=items.next_ordinal(turn.id),
                kind=ItemKind.USER_MESSAGE,
                status=ItemStatus.COMPLETED,
                summary=clean_prompt[:160],
                payload={
                    "text": clean_prompt,
                    **({"imageUrls": list(clean_images)} if clean_images else {}),
                    **({"checkpoint": turn.id} if checkpoints_enabled else {}),
                    "skillIds": list(clean_skill_ids),
                    "skills": [],
                    "executionProfile": execution_profile.to_dict(),
                    "executionSecurityProfile": (execution_security_profile.to_dict()),
                    **input_metadata,
                    "goal": ({"id": goal_id} if goal_id is not None else None),
                },
                created_at=now,
                updated_at=now,
            )
            items.add(user_item)
            running_thread = replace(
                thread, status=ThreadStatus.RUNNING, updated_at=now
            )
            threads.update(running_thread)
            event_repo = EventRepository(connection)
            events.extend(
                (
                    event_repo.append(
                        thread_id=thread_id,
                        turn_id=turn.id,
                        type="turn.started" if schedule_now else "turn.queued",
                        payload={"turn": turn_view(turn)},
                    ),
                    event_repo.append(
                        thread_id=thread_id,
                        turn_id=turn.id,
                        item_id=user_item.id,
                        type="item.created",
                        payload={"item": item_view(user_item)},
                    ),
                    event_repo.append(
                        thread_id=thread_id,
                        type="thread.status_changed",
                        payload={"thread": thread_view(running_thread)},
                    ),
                )
            )
            if input_message_id is not None:
                events.append(
                    event_repo.append(
                        thread_id=thread_id,
                        turn_id=turn.id,
                        item_id=user_item.id,
                        type=(
                            "turn.input_queued"
                            if input_delivery is TurnInputDelivery.NEXT_TURN
                            else "turn.input_started"
                        ),
                        payload={
                            "turnId": turn.id,
                            "messageId": input_message_id,
                            "delivery": input_delivery.value,
                        },
                    )
                )
            if transaction_participant is not None:
                participant_contribution = transaction_participant(
                    TurnTransactionContext(
                        connection=connection,
                        turn=turn,
                        user_item=user_item,
                        thread=running_thread,
                    )
                )
                if not isinstance(
                    participant_contribution,
                    TurnTransactionContribution,
                ):
                    raise TypeError(
                        "Turn transaction participant must return "
                        "TurnTransactionContribution"
                    )
                events.extend(participant_contribution.events)
        return _TurnSubmission(
            TurnSnapshot(turn, (user_item,), ()),
            participant=participant_contribution,
            events=tuple(events),
            schedule_now=schedule_now,
            event_observer=event_observer,
        )

    def retry(
        self,
        turn_id: str,
        *,
        use_current_selection: bool = False,
    ) -> TurnSnapshot:
        snapshot = self.read(turn_id)
        original = snapshot.turn
        if not original.status.is_terminal:
            raise ConflictError(
                "only a completed, failed, or interrupted Turn can retry"
            )
        original_images = tuple(
            str(url)
            for item in snapshot.items
            if item.kind is ItemKind.USER_MESSAGE and item.ordinal == 1
            for url in item.payload.get("imageUrls", ())
        )
        with self._goal_submission(original.thread_id) as association:
            submission = self._submit(
                original.thread_id,
                prompt=original.prompt,
                images=original_images,
                skill_ids=self._merge_goal_skills(original.skill_ids, association),
                connection_id=None,
                model=None,
                reasoning_effort=None,
                queue_if_busy=False,
                event_observer=None,
                execution_profile_override=(
                    None if use_current_selection else original.execution_profile
                ),
                # A retry is a new Turn. Model selection may be replayed for
                # reproducibility, but an old Full Access grant must never be
                # replayed after the Session has been downgraded. The admission
                # policy resolves current Session access; Automation-owned Goals
                # still inherit their authoritative owner policy there.
                execution_security_profile_override=None,
                execution_permission_mode_override=None,
                goal_id=association.goal_id if association is not None else None,
                goal_turn_settlement_ids=(
                    association.turn_settlement_ids
                    if association is not None
                    else frozenset()
                ),
                client_surface=ClientSurface.INTERNAL,
                input_source=TurnInputSource.RETRY,
                execution_class=ExecutionClass.INTERACTIVE,
                retry_of=_retry_origin(snapshot),
            )
        return self._activate_submission(submission).snapshot

    def _activate_submission(
        self,
        submission: _TurnSubmission[ParticipantResultT],
    ) -> _TurnSubmission[ParticipantResultT]:
        """Publish and schedule only after every admission lock is released."""

        if submission.duplicate:
            return submission
        turn = submission.snapshot.turn
        self._publish(submission.events)
        if submission.event_observer is not None:
            with self._observer_lock:
                self._event_observers[turn.id] = submission.event_observer
        if submission.schedule_now:
            self._schedule(turn.id)
        return submission

    def _goal_association(self, thread_id: str) -> GoalTurnAssociation | None:
        provider = self._goal_context_provider
        return provider(thread_id) if provider is not None else None

    @staticmethod
    def _require_goal_association(
        association: GoalTurnAssociation | None,
        expected_goal_id: str | None,
    ) -> None:
        if expected_goal_id is None:
            return
        actual_goal_id = association.goal_id if association is not None else None
        if actual_goal_id != expected_goal_id:
            raise ConflictError(
                "Goal association changed before Turn submission",
                details={
                    "expectedGoalId": expected_goal_id,
                    "actualGoalId": actual_goal_id,
                },
            )

    @contextmanager
    def _goal_submission(
        self,
        thread_id: str,
    ) -> Iterator[GoalTurnAssociation | None]:
        scope = self._goal_submission_scope
        if scope is None:
            yield self._goal_association(thread_id)
            return
        with scope(thread_id) as association:
            yield association

    @staticmethod
    def _merge_goal_skills(
        explicit: tuple[str, ...],
        association: GoalTurnAssociation | None,
    ) -> tuple[str, ...]:
        if association is None or not association.skill_ids:
            return explicit
        merged = tuple(dict.fromkeys((*explicit, *association.skill_ids)))
        if len(merged) > MAX_SELECTED_SKILLS:
            raise InvalidArgumentError(
                "the selected Turn and active Goal Skills exceed "
                f"the {MAX_SELECTED_SKILLS}-Skill limit"
            )
        return merged
