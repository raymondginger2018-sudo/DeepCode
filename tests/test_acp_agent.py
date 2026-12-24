"""ACP agent surface: auth, sessions, history, prompts, edits and modes."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

acp = pytest.importorskip("acp")

from acp.schema import (
    EmbeddedResourceContentBlock,
    ImageContentBlock,
    TextContentBlock,
    TextResourceContents,
)

from app_server.acp_agent import (
    AUTH_METHOD_ID,
    DeepCodeAcpAgent,
    _edit_content,
    _parse_model_value,
    _plan_entries,
    _prompt_parts,
    _usage_total,
)
from app_server.acp_support import (
    BUILTIN_COMMANDS,
    PROMPT_COMMAND_TEMPLATES,
    expand_prompt_command,
)
from core.domain.project import TrustState


def test_initialize_advertises_the_provider_auth_method():
    echo = asyncio.run(DeepCodeAcpAgent(echo=True).initialize(1))
    assert echo.auth_methods == []

    agent = DeepCodeAcpAgent(echo=False)
    response = asyncio.run(agent.initialize(1))
    assert [method.id for method in response.auth_methods] == [AUTH_METHOD_ID]
    assert response.agent_info.name == "deepcode"


def test_authenticate_requires_a_configured_provider(monkeypatch):
    agent = DeepCodeAcpAgent(echo=True)
    monkeypatch.setattr(
        DeepCodeAcpAgent, "_provider_configured", staticmethod(lambda: True)
    )
    assert asyncio.run(agent.authenticate(AUTH_METHOD_ID)) is not None

    monkeypatch.setattr(
        DeepCodeAcpAgent, "_provider_configured", staticmethod(lambda: False)
    )
    with pytest.raises(acp.RequestError) as excinfo:
        asyncio.run(agent.authenticate(AUTH_METHOD_ID))
    assert "provider" in str(excinfo.value.data).lower()


def test_unknown_auth_method_is_invalid_params():
    agent = DeepCodeAcpAgent(echo=True)
    with pytest.raises(acp.RequestError):
        asyncio.run(agent.authenticate("telepathy"))


def test_cancel_interrupts_the_running_turn():
    class _Turns:
        def __init__(self):
            self.calls = []

        def interrupt(self, thread_id, turn_id):
            self.calls.append((thread_id, turn_id))
            return True, None

    turns = _Turns()
    DeepCodeAcpAgent._interrupt_turn(
        SimpleNamespace(turns=turns), "thread-1", "turn-1"
    )

    assert turns.calls == [("thread-1", "turn-1")]


def test_interrupt_without_a_turn_id_is_a_noop():
    class _Turns:
        def interrupt(self, *args):
            raise AssertionError("must not be called")

    DeepCodeAcpAgent._interrupt_turn(SimpleNamespace(turns=_Turns()), "t", None)


def test_echo_prompt_returns_end_turn():
    agent = DeepCodeAcpAgent(echo=True)
    response = asyncio.run(
        agent.prompt("deepcode_test", [TextContentBlock(text="hello")])
    )
    assert response.stop_reason == "end_turn"


class _Projects:
    def __init__(self, existing=()):
        self.existing = list(existing)
        self.added = []
        self.updated = []

    def list(self, limit=500):
        return list(self.existing)

    def add(self, path, *, trust_state):
        self.added.append((path, trust_state))
        return SimpleNamespace(
            id="proj-new",
            canonical_path=path,
            display_name="ws",
            trust_state=trust_state,
        )

    def update(self, project_id, **fields):
        self.updated.append((project_id, fields))
        return SimpleNamespace(
            id=project_id,
            canonical_path=str(fields.get("path", "")),
            display_name="ws",
            trust_state=fields["trust_state"],
        )


class _Threads:
    def __init__(self):
        self.calls = []

    def start(self, project_id, **fields):
        self.calls.append((project_id, fields))
        return SimpleNamespace(id="thread-1")


def _fake_application(existing=()):
    projects = _Projects(existing)
    threads = _Threads()
    return SimpleNamespace(projects=projects, threads=threads), projects, threads


def test_open_thread_trusts_a_new_project_when_flag_is_set(tmp_path):
    application, projects, threads = _fake_application()
    agent = DeepCodeAcpAgent(echo=True, trust_workspace=True)
    agent._application = application

    assert agent._open_thread(str(tmp_path)) == "thread-1"
    assert projects.added == [(str(tmp_path), TrustState.TRUSTED)]
    assert threads.calls[0][0] == "proj-new"


def test_open_thread_leaves_a_new_project_untrusted_by_default(tmp_path):
    application, projects, _ = _fake_application()
    agent = DeepCodeAcpAgent(echo=True)
    agent._application = application

    agent._open_thread(str(tmp_path))
    assert projects.added == [(str(tmp_path), TrustState.UNTRUSTED)]
    assert projects.updated == []


def test_open_thread_upgrades_an_existing_project_when_flag_is_set(tmp_path):
    existing = SimpleNamespace(
        id="proj-1",
        canonical_path=str(tmp_path),
        display_name="ws",
        trust_state=TrustState.UNTRUSTED,
    )
    application, projects, threads = _fake_application([existing])
    agent = DeepCodeAcpAgent(echo=True, trust_workspace=True)
    agent._application = application

    agent._open_thread(str(tmp_path))
    assert projects.added == []
    assert projects.updated == [("proj-1", {"trust_state": TrustState.TRUSTED})]
    assert threads.calls[0][0] == "proj-1"


def test_initialize_advertises_sessions_images_and_commands():
    agent = DeepCodeAcpAgent(echo=False)
    response = asyncio.run(agent.initialize(1))
    capabilities = response.agent_capabilities

    assert capabilities.load_session is True
    assert capabilities.prompt_capabilities.image is True
    assert capabilities.prompt_capabilities.embedded_context is True
    assert capabilities.prompt_capabilities.audio is False
    sessions = capabilities.session_capabilities
    assert sessions.list is not None
    assert sessions.delete is not None
    assert sessions.resume is not None
    assert sessions.fork is not None
    assert sessions.options is not None
    assert sessions.title is not None
    assert sessions.close is not None


def test_list_sessions_maps_threads_and_filters_archived():
    def thread(index, archived=False):
        return SimpleNamespace(
            id=f"thread-{index}",
            workspace_path="/ws",
            title=f"title {index}",
            archived_at="2026-01-01T00:00:00+00:00" if archived else None,
            updated_at=None,
        )

    class _Threads:
        def list(self, project_id=None, *, cwd=None, **kwargs):
            assert cwd == "/ws"
            return [thread(1), thread(2, archived=True)]

    agent = DeepCodeAcpAgent(echo=False)
    agent._application = SimpleNamespace(threads=_Threads())

    async def run():
        visible = await agent.list_sessions(cwd="/ws")
        only = await agent.list_sessions(cwd="/ws", archived="only")
        return visible, only

    visible, only = asyncio.run(run())
    assert [item.session_id for item in visible.sessions] == ["thread-1"]
    assert [item.session_id for item in only.sessions] == ["thread-2"]
    assert only.sessions[0].archived is True


def test_history_snapshot_folds_items_plan_and_usage():
    def event(kind, payload):
        return SimpleNamespace(type=kind, payload=payload)

    events = (
        event(
            "item.created",
            {
                "item": {
                    "id": "item-1",
                    "ordinal": 1,
                    "kind": "user_message",
                    "status": "completed",
                    "payload": {"text": "hello"},
                }
            },
        ),
        event(
            "item.created",
            {
                "item": {
                    "id": "item-2",
                    "ordinal": 2,
                    "kind": "assistant_message",
                    "status": "completed",
                    "payload": {"text": "hi"},
                }
            },
        ),
        event(
            "item.created",
            {
                "item": {
                    "id": "item-3",
                    "ordinal": 3,
                    "kind": "tool_call",
                    "status": "in_progress",
                    "summary": "pytest",
                    "payload": {"name": "bash"},
                }
            },
        ),
        event(
            "item.updated",
            {
                "item": {
                    "id": "item-3",
                    "ordinal": 3,
                    "kind": "tool_call",
                    "status": "completed",
                    "summary": "pytest",
                    "payload": {"name": "bash", "resultPreview": "ok"},
                }
            },
        ),
        event(
            "turn.plan.updated",
            {
                "plan": {
                    "steps": [
                        {"step": "read", "status": "completed"},
                        {"step": "write", "status": "in_progress"},
                    ]
                }
            },
        ),
        event(
            "turn.usage.recorded",
            {
                "responseOrdinal": 1,
                "usage": {"prompt_tokens": 10, "completion_tokens": 2},
            },
        ),
        event(
            "turn.usage.recorded",
            {
                "responseOrdinal": 1,
                "usage": {"prompt_tokens": 10, "completion_tokens": 2},
            },
        ),
        event(
            "turn.usage.recorded",
            {
                "responseOrdinal": 2,
                "usage": {"prompt_tokens": 5, "completion_tokens": 1},
            },
        ),
    )

    class _Events:
        def replay_page(self, thread_id, *, after=0, limit=500):
            return SimpleNamespace(
                events=events if after == 0 else (),
                has_more=False,
                next_after=None,
            )

    agent = DeepCodeAcpAgent(echo=False)
    agent._application = SimpleNamespace(events=_Events())
    items, plan, usage = agent._history_snapshot("thread-1")

    assert [item["id"] for item in items] == ["item-1", "item-2", "item-3"]
    assert items[2]["status"] == "completed"
    assert [step["step"] for step in plan] == ["read", "write"]
    assert usage == {"prompt_tokens": 15, "completion_tokens": 3}


def test_prompt_parts_collect_text_images_and_resources():
    blocks = [
        TextContentBlock(text="look"),
        ImageContentBlock(data="aGk=", mime_type="image/png"),
        EmbeddedResourceContentBlock(
            resource=TextResourceContents(uri="file:///a.txt", text="body")
        ),
    ]
    text, images = _prompt_parts(blocks)

    assert "look" in text
    assert 'uri="file:///a.txt"' in text
    assert "body" in text
    assert images == ("data:image/png;base64,aGk=",)


def test_edit_preview_reads_and_applies_the_exact_replacement(tmp_path):
    target = tmp_path / "a.py"
    target.write_text("x = 1\nx = 2\n", encoding="utf-8")

    write = _edit_content(
        "write", {"file_path": str(target), "content": "fresh\n"}, str(tmp_path)
    )
    assert write is not None
    assert write.new_text == "fresh\n"
    assert write.old_text == "x = 1\nx = 2\n"

    edit = _edit_content(
        "edit",
        {
            "file_path": "a.py",
            "old_string": "x = ",
            "new_string": "y = ",
            "replace_all": True,
        },
        str(tmp_path),
    )
    assert edit is not None
    assert edit.new_text == "y = 1\ny = 2\n"

    missing = _edit_content(
        "edit",
        {"file_path": "a.py", "old_string": "nope", "new_string": "x"},
        str(tmp_path),
    )
    assert missing is None


def test_usage_total_does_not_double_count_cached_input():
    assert _usage_total({"prompt_tokens": 10, "completion_tokens": 2}) == 12
    assert _usage_total({"total_tokens": 30, "cached_tokens": 20}) == 30
    assert _usage_total({"input_tokens": 7, "output_tokens": 3, "cached_tokens": 2}) == 10


def test_plan_entries_ignore_unknown_statuses_and_empty_steps():
    entries = _plan_entries(
        [
            {"step": "a", "status": "completed"},
            {"step": "b", "status": "weird"},
            {"step": "  ", "status": "pending"},
        ]
    )

    assert [entry.content for entry in entries] == ["a", "b"]
    assert [entry.status for entry in entries] == ["completed", "pending"]


def test_model_values_round_trip_through_connection_and_model():
    assert _parse_model_value("conn::model") == ("conn", "model")
    assert _parse_model_value("model") == (None, "model")
    assert _parse_model_value("") == (None, None)


def test_load_session_replays_history_then_commands_and_title(tmp_path):
    item = lambda item_id, ordinal, kind, payload, status="completed": {
        "id": item_id,
        "ordinal": ordinal,
        "kind": kind,
        "status": status,
        "summary": "",
        "payload": payload,
    }

    events = (
        SimpleNamespace(
            type="item.created",
            payload={
                "item": item("i1", 1, "user_message", {"text": "question"})
            },
        ),
        SimpleNamespace(
            type="item.created",
            payload={
                "item": item("i2", 2, "assistant_message", {"text": "answer"})
            },
        ),
        SimpleNamespace(
            type="turn.plan.updated",
            payload={"plan": {"steps": [{"step": "go", "status": "completed"}]}},
        ),
        SimpleNamespace(
            type="turn.usage.recorded",
            payload={
                "responseOrdinal": 1,
                "usage": {"prompt_tokens": 3, "completion_tokens": 1},
            },
        ),
    )

    class _Events:
        def replay_page(self, thread_id, *, after=0, limit=500):
            return SimpleNamespace(
                events=events if after == 0 else (),
                has_more=False,
                next_after=None,
            )

    class _Skills:
        def list(self, project_id):
            return SimpleNamespace(skills=())

    class _LLM:
        def resolve(self, workspace, selection):
            return SimpleNamespace(
                connection_id="conn", model_id="model", context_window=1000
            )

        def list_connections(self):
            return {"connections": []}

    thread = SimpleNamespace(
        id="thread-1",
        workspace_path=str(tmp_path),
        project_id="project-1",
        title="Saved session",
        connection_id="conn",
        model="model",
        context_window=1000,
    )

    class _Threads:
        def read(self, thread_id):
            return thread

    class _Client:
        def __init__(self):
            self.updates = []

        async def session_update(self, session_id, update):
            self.updates.append(update)

    agent = DeepCodeAcpAgent(echo=False)
    agent._application = SimpleNamespace(
        threads=_Threads(),
        events=_Events(),
        skills=_Skills(),
        llm=_LLM(),
    )
    agent._client = _Client()

    response = asyncio.run(agent.load_session(str(tmp_path), "thread-1"))
    kinds = [update.session_update for update in agent._client.updates]

    assert kinds == [
        "user_message_chunk",
        "agent_message_chunk",
        "plan",
        "usage_update",
        "available_commands_update",
        "session_info_update",
    ]
    assert agent._sessions["thread-1"].thread_id == "thread-1"
    assert response.modes.currentModeId == "default"
    assert response.configOptions[0].currentValue == "conn::model"


def test_prompt_commands_are_advertised_and_expand_arguments():
    names = {command.name for command in BUILTIN_COMMANDS}
    assert {"review", "security-review", "pr-comments"} <= names

    for name in ("review", "security-review", "pr-comments"):
        expanded = expand_prompt_command(PROMPT_COMMAND_TEMPLATES[name], "42")
        assert "PR selection: 42" in expanded
        assert "$ARGUMENTS" not in expanded

    empty = expand_prompt_command(PROMPT_COMMAND_TEMPLATES["review"], "")
    assert "PR selection:" in empty


def test_dispatch_turns_a_prompt_command_into_a_normal_prompt():
    agent = DeepCodeAcpAgent(echo=False)
    handled, text, skills = asyncio.run(
        agent._dispatch_command(SimpleNamespace(session_id="s"), "/review 42")
    )
    assert handled is False
    assert "Review the GitHub pull request" in text
    assert "PR selection: 42" in text
    assert skills == ()


def test_dispatch_add_dir_persists_the_directory_and_notices():
    class _Threads:
        def __init__(self):
            self.calls = []

        def add_additional_directories(self, thread_id, directories):
            self.calls.append((thread_id, directories))
            return ("C:\\shared",)

    class _Client:
        def __init__(self):
            self.updates = []

        async def session_update(self, session_id, update):
            self.updates.append(update)

    threads = _Threads()
    agent = DeepCodeAcpAgent(echo=False)
    agent._application = SimpleNamespace(threads=threads)
    agent._client = _Client()

    handled, text, skills = asyncio.run(
        agent._dispatch_command(
            SimpleNamespace(session_id="s", thread_id="t1"), "/add-dir ../shared"
        )
    )

    assert handled is True
    assert text == ""
    assert skills == ()
    assert threads.calls == [("t1", ("../shared",))]


def test_dispatch_add_dir_without_an_argument_is_a_warning_notice():
    class _Client:
        def __init__(self):
            self.updates = []

        async def session_update(self, session_id, update):
            self.updates.append(update)

    agent = DeepCodeAcpAgent(echo=False)
    agent._application = SimpleNamespace(threads=SimpleNamespace())
    agent._client = _Client()

    handled, _, _ = asyncio.run(
        agent._dispatch_command(
            SimpleNamespace(session_id="s", thread_id="t1"), "/add-dir"
        )
    )

    assert handled is True


def test_prompt_in_an_untrusted_project_returns_an_actionable_error():
    from core.application.errors import ProjectNotTrustedError

    class _Broker:
        def subscribe(self):
            return "token"

        def unsubscribe(self, token):
            pass

        def wait_for_events(self, token, timeout):
            return None

        def drain(self, token):
            return SimpleNamespace(events=())

    class _Turns:
        def start(self, *args, **kwargs):
            raise ProjectNotTrustedError("project must be trusted")

    application = SimpleNamespace(broker=_Broker(), turns=_Turns())
    agent = DeepCodeAcpAgent(echo=True)
    agent._application = application

    async def run():
        return agent._run_turn(
            "s", "t", "hi", asyncio.Event(), asyncio.get_running_loop()
        )

    with pytest.raises(acp.RequestError) as excinfo:
        asyncio.run(run())
    assert "hint" in excinfo.value.data
    assert "--trust" in excinfo.value.data["hint"]
