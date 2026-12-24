"""Tests for execution engines, persistence, profiles and analysis graph."""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.extension_api import (
    AnalysisGraph,
    AnalysisProfile,
    EdgeKind,
    EvidenceExchange,
    ExecutionState,
    GraphConflictError,
    GraphEdge,
    GraphError,
    GraphNode,
    GraphValidationError,
    ItemResult,
    NodeKind,
    OptionsError,
    PersistedObject,
    Persistence,
    PersistenceError,
    ProfileError,
    RequestExecutionEngine,
    ResourcePool,
    Retention,
    TaskExecutionEngine,
    available_profiles,
    export_options,
    import_options,
    load_profile,
    load_profile_file,
    merge_options,
    profile_from_dict,
)
from core.extension_api import (
    TaskExecutionEngine as _TaskEngine,
)
from core.extension_api.adapters import ingest_into_graph, parse_artifact

# ---------------------------------------------------------------------------
# execution engines
# ---------------------------------------------------------------------------


async def _double(value: int) -> int:
    await asyncio.sleep(0)
    return value * 2


def test_request_engine_preserves_order_and_notifies_handler():
    seen: list[ItemResult] = []
    engine = RequestExecutionEngine(
        _double, pool=ResourcePool(2), retention=Retention.KEEP_ALL
    )

    class Handler:
        def on_response(self, result: ItemResult) -> None:
            seen.append(result)

    for i in range(4):
        engine.queue(i, f"item-{i}")
    assert engine.queued_count == 4
    run = asyncio.run(engine.send_all(Handler()))
    assert [r.response for r in run.results] == [0, 2, 4, 6]
    assert run.stats.completed == 4 and run.stats.failed == 0
    assert run.ok
    assert len(seen) == 4


def test_request_engine_errors_timeouts_and_retention():
    async def sender(value: str) -> str:
        if value == "boom":
            raise RuntimeError("nope")
        if value == "slow":
            await asyncio.sleep(1)
        return value.upper()

    engine = RequestExecutionEngine(
        sender,
        pool=ResourcePool(3),
        retention=Retention.FAILURES_ONLY,
        default_timeout=0.05,
    )
    engine.queue("ok", "a")
    engine.queue("boom", "b")
    engine.queue("slow", "c")
    run = asyncio.run(engine.send_all())
    assert run.stats.completed == 1
    assert run.stats.failed == 2
    assert not run.ok
    # failures_only keeps the two failures and drops the success
    assert [r.label for r in run.results] == ["b", "c"]
    assert "RuntimeError: nope" in (run.results[0].error or "")
    assert "timed out" in (run.results[1].error or "")

    none_engine = RequestExecutionEngine(_double, retention=Retention.NONE)
    none_engine.queue(3, "x")
    run_none = asyncio.run(none_engine.send_all())
    assert run_none.results == []
    assert run_none.stats.completed == 1


def test_task_engine_pause_resume_gates_execution():
    async def scenario() -> tuple[str, str]:
        task_engine = TaskExecutionEngine()
        task_engine.pause()
        assert task_engine.state is ExecutionState.PAUSED
        engine = RequestExecutionEngine(
            _double, task_engine=task_engine, pool=ResourcePool(1)
        )
        engine.queue(1, "one")
        task = asyncio.create_task(engine.send_all())
        await asyncio.sleep(0.02)
        assert not task.done()
        state_before = task_engine.state.value
        task_engine.resume()
        run = await task
        return state_before, f"{run.results[0].response}:{run.stats.completed}"

    before, outcome = asyncio.run(scenario())
    assert before == "paused"
    assert outcome == "2:1"
    assert _TaskEngine is TaskExecutionEngine


def test_resource_pool_validation():
    with pytest.raises(ValueError):
        ResourcePool(0)
    pool = ResourcePool(2)
    assert pool.capacity == 2


# ---------------------------------------------------------------------------
# persistence
# ---------------------------------------------------------------------------


def test_persistence_namespaces_typed_buckets_and_reload(tmp_path):
    store = Persistence(tmp_path)
    a = store.extension_data("alpha")
    b = store.extension_data("beta")
    a.set_string("key", "from-alpha")
    b.set_string("key", "from-beta")
    a.set_boolean("flag", True)
    a.set_integer("count", 3)
    a.set_float("ratio", 0.5)
    a.set_bytes("blob", b"\x00\x01raw")
    assert a.get_string("key") == "from-alpha"
    assert b.get_string("key") == "from-beta"
    assert a.get_boolean("flag") is True
    assert a.get_integer("count") == 3
    assert a.get_float("ratio") == 0.5
    assert a.get_bytes("blob") == b"\x00\x01raw"
    assert a.string_keys() == {"key"}
    assert a.boolean_keys() == {"flag"}
    with pytest.raises(TypeError):
        a.set_integer("bad", True)  # bool is not an int here
    with pytest.raises(TypeError):
        a.set_string("bad", 1)  # type: ignore[arg-type]
    child = PersistedObject()
    child.set_string("inner", "v")
    a.set_child_object("nested", child)
    assert a.child_object_keys() == {"nested"}
    assert a.get_child_object("nested").get_string("inner") == "v"

    # set_string on a key that held another type clears the old bucket
    a.set_string("count", "now a string")
    assert a.get_integer("count") is None

    reloaded = Persistence(tmp_path).extension_data("alpha")
    assert reloaded.get_string("key") == "from-alpha"
    assert reloaded.get_bytes("blob") == b"\x00\x01raw"
    assert reloaded.get_child_object("nested").get_string("inner") == "v"
    assert "children" in json.loads(
        (tmp_path / "extensions" / "alpha.json").read_text("utf-8")
    )


def test_persistence_rejects_bad_namespace_and_preferences(tmp_path):
    store = Persistence(tmp_path)
    with pytest.raises(PersistenceError):
        store.extension_data("../escape")
    prefs = store.preferences()
    prefs.set_boolean("telemetry", False)
    prefs.set_integer("limit", 5)
    assert Persistence(tmp_path).preferences().get_boolean("telemetry") is False
    assert Persistence(tmp_path).preferences().get_integer("limit") == 5


def test_persistence_project_identity_is_stable(tmp_path):
    store = Persistence(tmp_path)
    info = store.project
    assert info.id.startswith("prj_")
    again = Persistence(tmp_path).project
    assert again == info


def test_options_export_import_paths_and_merge():
    project = {"model": "x", "nested": {"a": 1, "b": 2}}
    user = {"theme": "dark", "nested": {"a": 9}}
    exported = export_options(project, user, paths=["nested.a", "theme"])
    snapshot = import_options(exported)
    assert snapshot.project == {"nested": {"a": 1}}
    assert snapshot.user == {"theme": "dark", "nested": {"a": 9}}

    full = json.loads(export_options(project, user))
    assert full["schema_version"] == 1
    assert full["project"]["model"] == "x"

    with pytest.raises(OptionsError):
        import_options({"schema_version": 99, "project": {}, "user": {}})
    with pytest.raises(OptionsError):
        import_options({"schema_version": 1, "project": [], "user": {}})
    merged = merge_options({"a": {"b": 1, "c": 2}}, {"a": {"b": 3}, "d": 4})
    assert merged == {"a": {"b": 3, "c": 2}, "d": 4}


# ---------------------------------------------------------------------------
# profiles
# ---------------------------------------------------------------------------


def test_builtin_profiles_are_valid_json_data():
    names = available_profiles()
    assert set(names) >= {"fast", "balanced", "deep", "ci", "low_noise"}
    for name in names:
        profile = load_profile(name)
        assert profile.name == name
        assert profile.max_iterations >= 1
        restored = profile_from_dict(profile.to_dict())
        assert restored == profile
    assert load_profile("ci").approval_mode == "auto"
    assert load_profile("ci").telemetry is False
    assert load_profile("deep").analysis.deep is True
    assert isinstance(load_profile("balanced").analysis, AnalysisProfile)


def test_profile_validation_and_file_loading(tmp_path):
    with pytest.raises(ProfileError, match="unknown profile"):
        load_profile("does-not-exist")
    with pytest.raises(ProfileError):
        load_profile("../fast")
    with pytest.raises(ProfileError, match="missing"):
        profile_from_dict({"name": "x"})
    base = load_profile("fast").to_dict()
    with pytest.raises(ProfileError, match="approval_mode"):
        profile_from_dict({**base, "approval_mode": "yolo"})
    with pytest.raises(ProfileError, match="max_iterations"):
        profile_from_dict({**base, "max_iterations": 0})
    custom = tmp_path / "custom.json"
    custom.write_text(json.dumps({**base, "name": "custom"}), encoding="utf-8")
    loaded = load_profile_file(custom)
    assert loaded.name == "custom"


# ---------------------------------------------------------------------------
# analysis graph + adapter ingestion
# ---------------------------------------------------------------------------


def _sample_graph() -> AnalysisGraph:
    graph = AnalysisGraph(meta={"target": "demo"})
    file_node = GraphNode(id="file:app.py", kind=NodeKind.FILE, label="app.py")
    func_node = GraphNode(id="func:login", kind=NodeKind.FUNCTION, label="login")
    graph.add_node(file_node)
    graph.add_node(func_node)
    graph.add_edge(
        GraphEdge(
            id="e1",
            source="file:app.py",
            target="func:login",
            kind=EdgeKind.CONTAINS,
        )
    )
    graph.add_evidence(
        EvidenceExchange(
            id="ev1",
            request="POST /login",
            response="302",
            status="302",
            node_id="func:login",
        )
    )
    return graph


def test_graph_roundtrip_validation_and_merge(tmp_path):
    graph = _sample_graph()
    result = graph.validate()
    assert result.ok
    assert result.warnings == ()
    assert graph.summary()["nodes"] == 2
    assert [n.id for n in graph.neighbors("func:login")] == ["file:app.py"]

    path = graph.save(tmp_path / "graph.json")
    loaded = AnalysisGraph.load(path)
    assert loaded.to_dict() == graph.to_dict()

    merged = graph.merge(loaded)
    assert merged.summary() == graph.summary()

    other = AnalysisGraph()
    other.add_node(GraphNode(id="finding:1", kind=NodeKind.FINDING, label="IDOR"))
    merged2 = graph.merge(other)
    assert "finding:1" in merged2.nodes

    conflict = AnalysisGraph()
    conflict.add_node(GraphNode(id="file:app.py", kind=NodeKind.FILE, label="changed"))
    with pytest.raises(GraphConflictError):
        graph.merge(conflict)


def test_graph_errors_and_validation_findings(tmp_path):
    graph = AnalysisGraph()
    graph.add_node(GraphNode(id="a", kind=NodeKind.FILE, label="a"))
    with pytest.raises(GraphError):
        graph.add_edge(
            GraphEdge(id="bad", source="a", target="missing", kind=EdgeKind.CALLS)
        )
    graph.add_node(GraphNode(id="orphan", kind=NodeKind.OTHER, label="lonely"))
    graph.add_evidence(EvidenceExchange(id="ev", request="r", node_id="missing"))
    result = graph.validate()
    assert not result.ok
    assert any("missing" in e for e in result.errors)
    assert any("isolated" in w for w in result.warnings)
    with pytest.raises(GraphValidationError):
        graph.save(tmp_path / "bad.json")
    with pytest.raises(GraphError):
        AnalysisGraph.from_dict({"schema_version": 99})


def test_ingest_parsed_artifact_into_graph_is_deterministic():
    doc = {
        "openapi": "3.0.0",
        "info": {"title": "Demo API"},
        "servers": [{"url": "https://api.example.test"}],
        "paths": {
            "/users/{id}": {
                "get": {"operationId": "getUser", "parameters": [{"name": "id"}]},
                "delete": {"operationId": "deleteUser", "security": [{"bearer": []}]},
            }
        },
    }
    parsed = parse_artifact(doc)
    g1 = ingest_into_graph(parsed)
    g2 = ingest_into_graph(parsed, g1)  # idempotent: same deterministic ids
    assert g1.to_dict() == g2.to_dict()
    assert len(g1.nodes) == 3  # one asset + two endpoints
    assert g1.validate().ok
