"""History compaction and context-window helpers for AgentRunner."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from loguru import logger

from core.agent_runtime.compaction import (
    DEFAULT_COMPACTION_STRATEGY,
    message_chars,
)
from core.agent_runtime.compaction_policy import (
    BoundarySignal,
    estimate_economics as _estimate_compaction_economics,
)
from core.agent_runtime.helpers import (
    estimate_message_tokens,
    find_legal_message_start,
    maybe_persist_tool_result,
    named_tool_calls,
    strip_stale_reasoning_content,
)
from core.agent_runtime.runtime import (
    encode_structured_tool_result,
    ensure_nonempty_tool_result,
)
from core.secret_placeholders import is_enabled as secret_placeholders_enabled
from core.providers.base import ToolCallRequest

if TYPE_CHECKING:
    from core.agent_runtime.runner_spec import AgentRunSpec

_BACKFILL_CONTENT = "[Tool result unavailable — call was interrupted or lost]"


class RunnerHistoryMixin:
    def _estimate_prompt(
        self,
        spec: AgentRunSpec,
        messages: list[dict[str, Any]],
    ) -> int | None:
        """Estimate the routed-request token size of ``messages``, or ``None``."""
        routed = strip_stale_reasoning_content(messages)
        return spec.token_meter.measure(
            self.provider,
            spec.model,
            self._with_transient_context(
                routed,
                spec.transient_context_messages,
            ),
            spec.tool_definitions(),
        )

    def _boundary_compaction_due(
        self,
        spec: AgentRunSpec,
        messages: list[dict[str, Any]],
        estimate: int,
        budget: int,
        *,
        extra_boundary: BoundarySignal | None = None,
    ) -> bool:
        """Ask the boundary clock for permission to compact *below* pressure.

        Returns ``False`` whenever ``spec.compaction_clock`` is unset, which is
        the default and leaves the pressure gauge as the only trigger. When a
        clock is configured, a closed subtask boundary (the agent's own
        ``update_plan`` closing or advancing a step) permits the rewrite early —
        but only if the reclaim repays the summarization round trip and the
        prefix-cache invalidation it causes. See ``compaction_policy``.

        ``extra_boundary`` is a harness-declared boundary the history cannot
        show — a measured repeat-call loop leaves no plan update behind. It is
        only a *fallback*: when the history has a boundary of its own, the
        agent's plan describes its work better than an out-of-band signal does.

        ``growth_per_turn`` is left at zero: the runner does not track prompt
        growth between turns, and inventing a number would let the clock's
        anticipatory rule fire on made-up data. Callers that do track growth can
        drive ``CompactionClock`` directly. The decision is logged in full,
        because "why did it not compact" has to be answerable from a session log
        rather than by re-deriving the arithmetic.
        """
        clock = spec.compaction_clock
        if clock is None:
            return False
        economics = _estimate_compaction_economics(
            prompt_tokens=estimate,
            budget_tokens=budget,
            remaining_turns=spec.compaction_horizon_turns,
        )
        decision = clock.evaluate_history(
            messages, economics, extra_boundary=extra_boundary
        )
        if not decision.compact:
            logger.debug(
                "Boundary clock held compaction for {}: {}",
                spec.session_key or "default",
                "; ".join(decision.reasons),
            )
            return False
        logger.info(
            "Boundary clock approved early compaction for {} ({}): {}",
            spec.session_key or "default",
            decision.reason,
            "; ".join(decision.reasons),
        )
        return True

    @staticmethod
    def _history_chars(messages: list[dict[str, Any]]) -> int:
        # Tool-call arguments count too: in a coding session they are most of
        # the volume a summary replaces (a write_file call carries the file).
        return sum(message_chars(m) for m in messages)

    async def compact_history(
        self,
        spec: AgentRunSpec,
        messages: list[dict[str, Any]],
        *,
        instructions: str | None = None,
        intra_turn: bool = False,
    ) -> tuple[list[dict[str, Any]] | None, str]:
        """Summarize ``messages`` on demand — the manual `/compact` engine.

        Unlike :meth:`_maybe_compact`, this skips the automatic pressure
        gate (dsh's rule: manual compaction works even below pressure) and
        the compaction hooks — those are the AUTO path's policy points; a
        human asking directly is the policy. Returns the compacted history,
        or ``None`` with a stable reason the caller can surface verbatim:
        the model produced no usable summary, or the summary did not shrink
        anything (nothing worth replacing). ``instructions`` is the optional
        ``/compact <focus>`` guidance passed to the summarizer. ``intra_turn``
        switches to the tool-call-history prompt (Grok Build's second
        compaction layer) for compacting an in-progress turn.
        """
        if sum(1 for m in messages if m.get("role") != "system") < 4:
            return None, "No compactable history yet."
        summary = await self._summarize(
            spec, messages, instructions=instructions, intra_turn=intra_turn
        )
        if not summary:
            return None, (
                "Compaction could not produce a useful summary. "
                "The conversation is unchanged."
            )
        compacted = spec.compaction_strategy.build_history(
            messages,
            summary,
            context_window_tokens=spec.context_window_tokens,
        )
        # Shrinkage is judged by VOLUME, not message count: replacing four
        # short turns with three longer ones is growth wearing a summary's
        # clothes (dsh's convergence rule — reject a summary that does not
        # shrink its source). Observed live: a short conversation "compacted"
        # 4 → 3 messages while gaining 1,347 characters.
        if self._history_chars(compacted) >= self._history_chars(messages):
            return None, (
                "Compaction would not shrink the conversation. "
                "The conversation is unchanged."
            )
        self._notify_compaction_summary(spec, summary, messages, compacted, "manual")
        return compacted, "compacted"

    def _overflow_reduce(
        self,
        spec: AgentRunSpec,
        messages: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        """One maximal head reduction that keeps a legal recent tail."""
        reduced = self._snip_history(spec, messages)
        if reduced != messages:
            return reduced
        system = [dict(item) for item in messages if item.get("role") == "system"]
        non_system = [dict(item) for item in messages if item.get("role") != "system"]
        if len(non_system) <= 1:
            return messages
        start = find_legal_message_start(non_system[1:])
        return system + non_system[1:][start:]

    def _notify_compaction_summary(
        self,
        spec: AgentRunSpec,
        summary: str,
        before: list[dict[str, Any]],
        after: list[dict[str, Any]],
        phase: str,
    ) -> None:
        """Deposit the handoff summary + anchors into the memory sink (P1-5).

        Pure fire-and-forget: a failing or absent sink never affects the
        compaction result. Anchors keep the summary retrievable and
        attributable (lesson 15: compressed summaries must carry session id,
        phase, and timestamps rather than vanishing into the vault).
        """
        if spec.compaction_summary_sink is None:
            return
        import time as _time

        anchor = {
            "session_key": spec.session_key or "default",
            "phase": phase,
            "at": _time.strftime("%Y-%m-%dT%H:%M:%S"),
            "messages_before": len(before),
            "messages_after": len(after),
            "chars_before": self._history_chars(before),
            "chars_after": self._history_chars(after),
        }
        try:
            spec.compaction_summary_sink(summary, anchor)
        except Exception:  # noqa: BLE001 - memory work must never break the turn
            logger.debug("compaction summary sink failed", exc_info=True)

    @staticmethod
    def _build_compacted_history(
        messages: list[dict[str, Any]], summary: str
    ) -> list[dict[str, Any]]:
        """Replacement history via the default strategy (tests call this)."""
        return DEFAULT_COMPACTION_STRATEGY.build_history(messages, summary)

    def _snip_history(
        self,
        spec: AgentRunSpec,
        messages: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        if not messages or not spec.context_window_tokens:
            return messages

        budget = self._context_budget(spec)
        if budget is None:
            return messages

        measured = strip_stale_reasoning_content(messages)
        estimate = spec.token_meter.measure(
            self.provider,
            spec.model,
            measured,
            spec.tool_definitions(),
        )
        if estimate is None or estimate <= budget:
            return messages

        system_messages = [dict(msg) for msg in measured if msg.get("role") == "system"]
        non_system = [dict(msg) for msg in measured if msg.get("role") != "system"]
        if not non_system:
            return messages

        system_tokens = sum(estimate_message_tokens(msg) for msg in system_messages)
        remaining_budget = max(128, budget - system_tokens)
        kept: list[dict[str, Any]] = []
        kept_tokens = 0
        for message in reversed(non_system):
            msg_tokens = estimate_message_tokens(message)
            if kept and kept_tokens + msg_tokens > remaining_budget:
                break
            kept.append(message)
            kept_tokens += msg_tokens
        kept.reverse()

        if kept:
            for i, message in enumerate(kept):
                if message.get("role") == "user":
                    kept = kept[i:]
                    break
            else:
                for idx in range(len(non_system) - 1, -1, -1):
                    if non_system[idx].get("role") == "user":
                        kept = non_system[idx:]
                        break
            start = find_legal_message_start(kept)
            if start:
                kept = kept[start:]
        if not kept:
            kept = non_system[-min(len(non_system), 4) :]
            start = find_legal_message_start(kept)
            if start:
                kept = kept[start:]
        return system_messages + kept

    @classmethod
    def _with_transient_context(
        cls,
        messages: list[dict[str, Any]],
        context_messages: tuple[dict[str, Any], ...],
    ) -> list[dict[str, Any]]:
        """Compose provider-neutral context around the latest user input.

        ``developer`` is an internal priority used by capability catalogs. Some
        supported providers do not accept that wire role, and both Anthropic
        Messages and OpenAI Responses expose one top-level instruction block.
        Merge existing system messages and transient developer guidance into a
        single system message, then place user-priority Turn context immediately
        before the canonical user request.
        """

        if not context_messages:
            return list(messages)

        privileged_contents: list[Any] = []
        non_system_messages: list[dict[str, Any]] = []
        for message in messages:
            if message.get("role") == "system":
                privileged_contents.append(message.get("content"))
            else:
                non_system_messages.append(dict(message))

        turn_context: list[dict[str, Any]] = []
        for message in context_messages:
            role = message.get("role")
            if role in {"developer", "system"}:
                privileged_contents.append(message.get("content"))
            else:
                turn_context.append(dict(message))

        composed: list[dict[str, Any]] = non_system_messages
        if privileged_contents:
            privileged_content: Any = privileged_contents[0]
            for content in privileged_contents[1:]:
                privileged_content = cls._merge_message_content(
                    privileged_content,
                    content,
                )
            composed = [
                {"role": "system", "content": privileged_content},
                *composed,
            ]

        if not turn_context:
            return composed
        insertion = next(
            (
                index
                for index in range(len(composed) - 1, -1, -1)
                if composed[index].get("role") == "user"
            ),
            len(composed),
        )
        return [
            *composed[:insertion],
            *turn_context,
            *composed[insertion:],
        ]

    def _partition_tool_batches(
        self,
        spec: AgentRunSpec,
        tool_calls: list[ToolCallRequest],
    ) -> list[list[ToolCallRequest]]:
        if not spec.concurrent_tools:
            return [[tool_call] for tool_call in tool_calls]

        batches: list[list[ToolCallRequest]] = []
        current: list[ToolCallRequest] = []
        for tool_call in tool_calls:
            get_tool = getattr(spec.tools, "get", None)
            tool = get_tool(tool_call.name) if callable(get_tool) else None
            can_batch = bool(tool and tool.concurrency_safe)
            if can_batch:
                current.append(tool_call)
                continue
            if current:
                batches.append(current)
                current = []
            batches.append([tool_call])
        if current:
            batches.append(current)
        return batches

    def _normalize_tool_result(
        self,
        spec: AgentRunSpec,
        tool_call_id: str,
        tool_name: str,
        result: Any,
    ) -> Any:
        result = ensure_nonempty_tool_result(
            tool_name, encode_structured_tool_result(result)
        )
        if isinstance(result, str):
            # Tool output is untrusted: drop ANSI escapes, Unicode tag
            # characters, zero-width/bidi controls and other hidden payloads
            # before the result is persisted or replayed to the model, then
            # wrap it in a frame whose delimiters the content cannot forge
            # (core.harness.untrusted.frame_tool_result).
            from core.harness.untrusted import (
                TOOL_RESULT_CLOSE,
                TOOL_RESULT_OPEN,
                frame_tool_result,
                sanitize_unicode,
            )

            if not (
                result.startswith(TOOL_RESULT_OPEN)
                and result.endswith(TOOL_RESULT_CLOSE)
            ):
                result = sanitize_unicode(result)
                framed = frame_tool_result(result, tool_name=tool_name)
                result = framed or result
        if secret_placeholders_enabled() and isinstance(result, str):
            # Keep credentials out of the persisted copy, the spill file, and
            # every later model message. Markers are restored only when a tool
            # is about to execute (``_execute_tools``).
            result = self._ph.redact(result)
        try:
            content = maybe_persist_tool_result(
                spec.workspace,
                spec.session_key,
                tool_call_id,
                result,
                max_chars=spec.max_tool_result_chars,
            )
        except Exception as exc:  # noqa: BLE001 - defensive boundary: failures stay errors-as-data
            logger.warning(
                "Tool result persist failed for {} in {}: {}; using raw result",
                tool_call_id,
                spec.session_key or "default",
                exc,
            )
            content = result
        if isinstance(content, str) and len(content) > spec.max_tool_result_chars:
            from core.context_guards import bound_fenced_text
            from core.harness.untrusted import TOOL_RESULT_CLOSE, TOOL_RESULT_OPEN

            what = f"{tool_name} output"
            if content.startswith(TOOL_RESULT_OPEN) and content.endswith(
                TOOL_RESULT_CLOSE
            ):
                body = content[len(TOOL_RESULT_OPEN) : -len(TOOL_RESULT_CLOSE)].strip(
                    "\n"
                )
                return bound_fenced_text(
                    body,
                    spec.max_tool_result_chars,
                    fence_start=TOOL_RESULT_OPEN,
                    fence_end=TOOL_RESULT_CLOSE,
                    what=what,
                )
            from core.context_guards import truncate_with_attribution

            return truncate_with_attribution(
                content, spec.max_tool_result_chars, what=what
            )
        return content

    @staticmethod
    def _annotate_tool_event(result: str, event: dict[str, Any]) -> None:
        """R4–R6 signals attached to a tool event (see tool_annotation.py)."""
        from core.agent_runtime.tool_annotation import annotate_tool_event

        annotate_tool_event(result, event)

    @staticmethod
    def _drop_nameless_tool_calls(
        messages: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        """Drop tool calls that name no function, their results, and empty turns.

        A live session keeps ``AgentSession._history`` in memory between turns,
        so the record boundary in :mod:`core.sessions.transcript` cannot heal a
        run that is already poisoned: the nameless call sits in the message list
        the provider is about to receive, and the request is rejected until the
        process restarts. (New replies never get this far: the loop drops such
        calls before they run. This heals histories written before that.)

        The results dropped are exactly the ones that answered a dropped call,
        read from the tool messages right after it. Matching by id alone is not
        enough: ids repeat across turns with some providers, and a stream that
        splits one call in two can give a named and a nameless call one id, in
        which case the id keeps a single result.
        """
        updated: list[dict[str, Any]] | None = None
        # Ids whose results to drop in the tool block after a changed turn,
        # and, for an id a kept and a dropped call share, which of its results
        # (counted in call order) belongs to the kept call.
        drop_ids: set[str] = set()
        keep_nth: dict[str, int] = {}
        seen_results: dict[str, int] = {}
        for idx, msg in enumerate(messages):
            role = msg.get("role")
            if role == "tool" and (drop_ids or keep_nth):
                call_id = str(msg.get("tool_call_id") or "")
                drop = call_id in drop_ids
                if call_id in keep_nth:
                    nth = seen_results.get(call_id, 0)
                    seen_results[call_id] = nth + 1
                    drop = nth != keep_nth[call_id]
                if drop:
                    if updated is None:
                        updated = [dict(m) for m in messages[:idx]]
                    continue
            elif role != "tool":
                drop_ids, keep_nth, seen_results = set(), {}, {}
            current = msg
            raw = msg.get("tool_calls")
            if role == "assistant" and isinstance(raw, (list, tuple)):
                raw_calls = list(raw)
                kept = named_tool_calls(raw_calls)
                if len(kept) != len(raw_calls):
                    if updated is None:
                        updated = [dict(m) for m in messages[:idx]]
                    kept_ids = {str(call.get("id") or "") for call in kept}
                    kept_calls = {id(call) for call in kept}
                    dropped_ids = {
                        str(call.get("id") or "")
                        for call in raw_calls
                        if isinstance(call, dict) and id(call) not in kept_calls
                    } - {""}
                    drop_ids = dropped_ids - kept_ids
                    for shared in dropped_ids & kept_ids:
                        same_id = [
                            call
                            for call in raw_calls
                            if isinstance(call, dict)
                            and str(call.get("id") or "") == shared
                        ]
                        keep_nth[shared] = next(
                            nth
                            for nth, call in enumerate(same_id)
                            if id(call) in kept_calls
                        )
                    if not kept and not msg.get("content"):
                        # Nothing survives this turn: no name to run, no text.
                        continue
                    current = dict(msg)
                    if kept:
                        current["tool_calls"] = kept
                    else:
                        current.pop("tool_calls", None)
            if updated is not None:
                updated.append(dict(current))

        if updated is None:
            return messages
        return updated

    @staticmethod
    def _drop_orphan_tool_results(
        messages: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        declared: set[str] = set()
        updated: list[dict[str, Any]] | None = None
        for idx, msg in enumerate(messages):
            role = msg.get("role")
            if role == "assistant":
                for tc in msg.get("tool_calls") or []:
                    if isinstance(tc, dict) and tc.get("id"):
                        declared.add(str(tc["id"]))
            if role == "tool":
                tid = msg.get("tool_call_id")
                if tid and str(tid) not in declared:
                    if updated is None:
                        updated = [dict(m) for m in messages[:idx]]
                    continue
            if updated is not None:
                updated.append(dict(msg))

        if updated is None:
            return messages
        return updated

    @staticmethod
    def _backfill_missing_tool_results(
        messages: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        declared: list[tuple[int, str, str]] = []
        fulfilled: set[str] = set()
        for idx, msg in enumerate(messages):
            role = msg.get("role")
            if role == "assistant":
                for tc in msg.get("tool_calls") or []:
                    if isinstance(tc, dict) and tc.get("id"):
                        name = ""
                        func = tc.get("function")
                        if isinstance(func, dict):
                            name = func.get("name", "")
                        declared.append((idx, str(tc["id"]), name))
            elif role == "tool":
                tid = msg.get("tool_call_id")
                if tid:
                    fulfilled.add(str(tid))

        missing = [
            (ai, cid, name) for ai, cid, name in declared if cid not in fulfilled
        ]
        if not missing:
            return messages

        updated = list(messages)
        for offset, (assistant_idx, call_id, name) in enumerate(missing):
            insert_at = assistant_idx + 1 + offset
            while insert_at < len(updated) and updated[insert_at].get("role") == "tool":
                insert_at += 1
            updated.insert(
                insert_at,
                {
                    "role": "tool",
                    "tool_call_id": call_id,
                    "name": name,
                    "content": _BACKFILL_CONTENT,
                },
            )
        return updated

    def _apply_tool_result_budget(
        self,
        spec: AgentRunSpec,
        messages: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        updated = messages
        for idx, message in enumerate(messages):
            if message.get("role") != "tool":
                continue
            normalized = self._normalize_tool_result(
                spec,
                str(message.get("tool_call_id") or f"tool_{idx}"),
                str(message.get("name") or "tool"),
                message.get("content"),
            )
            if normalized != message.get("content"):
                if updated is messages:
                    updated = [dict(m) for m in messages]
                updated[idx]["content"] = normalized
        return updated
