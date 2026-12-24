"""Memory job leases (``memory_jobs`` table) and reply citation tracking."""

from __future__ import annotations

import asyncio
import inspect
from pathlib import Path

from core.loop import memory_jobs as mj
from core.loop.memory_citations import extract_citations, record_cited_memories
from core.loop.memory_selector import MemoryHeader, render_memory_headers
from core.loop.side_query import memory_citer_for
from core.persistence.database import Database


def _database(tmp_path: Path) -> Database:
    database = Database(tmp_path / "state" / "deepcode.sqlite3")
    database.initialize()
    return database


def test_enqueue_is_idempotent_and_claim_leases_with_token(tmp_path: Path) -> None:
    database = _database(tmp_path)
    try:
        with database.transaction() as connection:
            assert mj.enqueue_job(
                connection,
                kind="extract",
                job_key="extract:ws:1",
                workspace="C:/ws",
                payload={"messages": 2},
                now=100.0,
            )
            assert not mj.enqueue_job(
                connection,
                kind="extract",
                job_key="extract:ws:1",
                workspace="C:/ws",
                now=101.0,
            )
        with database.transaction() as connection:
            job = mj.claim_job(
                connection, worker_id="worker-a", lease_seconds=60, now=100.0
            )
        assert job is not None
        assert job.status == "leased"
        assert job.worker_id == "worker-a"
        assert job.ownership_token
        assert job.attempts == 1
        assert job.lease_until == 160.0
        assert job.payload == {"messages": 2}

        with database.transaction() as connection:
            assert (
                mj.claim_job(connection, worker_id="worker-b", now=110.0) is None
            )

        with database.transaction() as connection:
            assert not mj.heartbeat_job(
                connection, job.job_id, "wrong-token", lease_seconds=60, now=150.0
            )
            assert mj.heartbeat_job(
                connection,
                job.job_id,
                job.ownership_token or "",
                lease_seconds=60,
                now=150.0,
            )
        with database.read() as connection:
            refreshed = connection.execute(
                "SELECT lease_until FROM memory_jobs WHERE job_id = ?",
                (job.job_id,),
            ).fetchone()
        assert refreshed["lease_until"] == 210.0

        with database.transaction() as connection:
            assert not mj.complete_job(
                connection, job.job_id, "wrong-token", now=200.0
            )
            assert mj.complete_job(
                connection,
                job.job_id,
                job.ownership_token or "",
                detail="extracted 2",
                now=200.0,
            )
        with database.read() as connection:
            row = connection.execute(
                "SELECT status, attempts, detail, completed_at, worker_id "
                "FROM memory_jobs WHERE job_id = ?",
                (job.job_id,),
            ).fetchone()
        assert row["status"] == "done"
        assert row["attempts"] == 1
        assert row["detail"] == "extracted 2"
        assert row["completed_at"] == 200.0
        assert row["worker_id"] == "worker-a"

        with database.transaction() as connection:
            assert mj.claim_job(connection, worker_id="worker-c", now=500.0) is None
    finally:
        database.close()


def test_fail_requeues_until_attempts_exhausted(tmp_path: Path) -> None:
    database = _database(tmp_path)
    try:
        with database.transaction() as connection:
            mj.enqueue_job(
                connection,
                kind="consolidate",
                job_key="consolidate:ws:1",
                workspace="C:/ws",
                max_attempts=2,
                now=100.0,
            )
        with database.transaction() as connection:
            first = mj.claim_job(
                connection, worker_id="w", lease_seconds=60, now=100.0
            )
        assert first is not None and first.max_attempts == 2
        with database.transaction() as connection:
            status = mj.fail_job(
                connection,
                first.job_id,
                first.ownership_token or "",
                error="boom",
                retry_delay_seconds=30,
                now=100.0,
            )
        assert status == "pending"
        with database.read() as connection:
            row = connection.execute(
                "SELECT status, retry_at, last_error, attempts FROM memory_jobs "
                "WHERE job_id = ?",
                (first.job_id,),
            ).fetchone()
        assert row["status"] == "pending"
        assert row["retry_at"] == 130.0
        assert row["last_error"] == "boom"
        assert row["attempts"] == 1

        with database.transaction() as connection:
            assert mj.claim_job(connection, worker_id="w", now=110.0) is None
            second = mj.claim_job(connection, worker_id="w", now=130.0)
        assert second is not None
        assert second.attempts == 2
        assert second.ownership_token != first.ownership_token
        with database.transaction() as connection:
            status = mj.fail_job(
                connection,
                second.job_id,
                second.ownership_token or "",
                error="boom again",
                now=140.0,
            )
        assert status == "failed"
        with database.read() as connection:
            row = connection.execute(
                "SELECT status, completed_at, last_error FROM memory_jobs "
                "WHERE job_id = ?",
                (first.job_id,),
            ).fetchone()
        assert row["status"] == "failed"
        assert row["completed_at"] == 140.0
        assert row["last_error"] == "boom again"
        with database.transaction() as connection:
            assert mj.claim_job(connection, worker_id="w", now=999.0) is None
            assert mj.job_counts(connection) == {"failed": 1}
    finally:
        database.close()


def test_expired_lease_is_taken_over_and_stale_owner_is_fenced(
    tmp_path: Path,
) -> None:
    database = _database(tmp_path)
    try:
        with database.transaction() as connection:
            mj.enqueue_job(
                connection,
                kind="extract",
                job_key="extract:ws:stale",
                workspace="C:/ws",
                max_attempts=3,
                now=100.0,
            )
            first = mj.claim_job(
                connection, worker_id="worker-a", lease_seconds=50, now=100.0
            )
        assert first is not None and first.lease_until == 150.0

        with database.transaction() as connection:
            assert (
                mj.claim_job(connection, worker_id="worker-b", now=149.0) is None
            )
            second = mj.claim_job(
                connection, worker_id="worker-b", lease_seconds=50, now=150.0
            )
        assert second is not None
        assert second.job_id == first.job_id
        assert second.worker_id == "worker-b"
        assert second.attempts == 2
        assert second.ownership_token != first.ownership_token

        with database.transaction() as connection:
            assert not mj.complete_job(
                connection, first.job_id, first.ownership_token or "", now=160.0
            )
            assert not mj.heartbeat_job(
                connection, first.job_id, first.ownership_token or "", now=160.0
            )
            assert (
                mj.fail_job(
                    connection,
                    first.job_id,
                    first.ownership_token or "",
                    error="late",
                    now=160.0,
                )
                is None
            )
            assert mj.complete_job(
                connection,
                second.job_id,
                second.ownership_token or "",
                detail="b won",
                now=160.0,
            )
        with database.read() as connection:
            row = connection.execute(
                "SELECT status, detail, worker_id FROM memory_jobs WHERE job_id = ?",
                (first.job_id,),
            ).fetchone()
        assert row["status"] == "done"
        assert row["detail"] == "b won"
        assert row["worker_id"] == "worker-b"
    finally:
        database.close()


def test_expired_exhausted_lease_is_reaped_on_claim(tmp_path: Path) -> None:
    database = _database(tmp_path)
    try:
        with database.transaction() as connection:
            mj.enqueue_job(
                connection,
                kind="extract",
                job_key="extract:ws:reap",
                workspace="C:/ws",
                max_attempts=1,
                now=100.0,
            )
            job = mj.claim_job(
                connection, worker_id="worker-a", lease_seconds=10, now=100.0
            )
        assert job is not None
        with database.transaction() as connection:
            assert (
                mj.claim_job(connection, worker_id="worker-b", now=200.0) is None
            )
        with database.read() as connection:
            row = connection.execute(
                "SELECT status, completed_at, ownership_token, last_error "
                "FROM memory_jobs WHERE job_id = ?",
                (job.job_id,),
            ).fetchone()
        assert row["status"] == "failed"
        assert row["completed_at"] == 200.0
        assert row["ownership_token"] is None
        assert row["last_error"] == "lease expired"
    finally:
        database.close()


def test_drain_memory_jobs_runs_handlers_and_retries_failures(
    tmp_path: Path,
) -> None:
    database = _database(tmp_path)
    try:
        with database.transaction() as connection:
            mj.enqueue_job(
                connection,
                kind="extract",
                job_key="extract:ws:drain",
                workspace="C:/ws",
                now=1.0,
            )
            mj.enqueue_job(
                connection,
                kind="consolidate",
                job_key="consolidate:ws:drain",
                workspace="C:/ws",
                max_attempts=2,
                now=2.0,
            )
        consolidate_calls = 0

        async def extract_handler(job: mj.MemoryJob) -> str:
            await asyncio.sleep(0)
            return f"extracted {job.job_key}"

        def consolidate_handler(_job: mj.MemoryJob) -> str:
            nonlocal consolidate_calls
            consolidate_calls += 1
            raise RuntimeError("nope")

        outcomes = asyncio.run(
            mj.drain_memory_jobs(
                database,
                {"extract": extract_handler, "consolidate": consolidate_handler},
                worker_id="drain-worker",
                max_jobs=10,
                retry_delay_seconds=0.0,
                now_fn=lambda: 1000.0,
            )
        )
        by_kind: dict[str, list[str]] = {}
        for outcome in outcomes:
            by_kind.setdefault(outcome.kind, []).append(outcome.status)
        assert by_kind["extract"] == ["done"]
        assert by_kind["consolidate"] == ["pending", "failed"]
        assert consolidate_calls == 2
        extract_outcome = next(o for o in outcomes if o.kind == "extract")
        assert extract_outcome.detail == "extracted extract:ws:drain"
        with database.read() as connection:
            assert mj.job_counts(connection) == {"done": 1, "failed": 1}
    finally:
        database.close()


def test_drain_reports_missing_handler_and_lost_lease(tmp_path: Path) -> None:
    database = _database(tmp_path)
    try:
        with database.transaction() as connection:
            mj.enqueue_job(
                connection,
                kind="extract",
                job_key="extract:ws:missing-handler",
                workspace="C:/ws",
                max_attempts=1,
                now=1.0,
            )
        outcomes = asyncio.run(
            mj.drain_memory_jobs(database, {}, worker_id="w", max_jobs=1)
        )
        assert [o.status for o in outcomes] == ["failed"]
        assert "no handler" in outcomes[0].detail

        stolen: list[mj.MemoryJob | None] = []

        def stealing_handler(job: mj.MemoryJob) -> str:
            with database.transaction() as connection:
                stolen.append(
                    mj.claim_job(
                        connection,
                        worker_id="thief",
                        lease_seconds=60,
                        now=(job.lease_until or 0.0) + 1.0,
                    )
                )
            return "stale result"

        with database.transaction() as connection:
            mj.enqueue_job(
                connection,
                kind="consolidate",
                job_key="consolidate:ws:lost",
                workspace="C:/ws",
                max_attempts=2,
                now=1.0,
            )
        outcomes = asyncio.run(
            mj.drain_memory_jobs(
                database,
                {"consolidate": stealing_handler},
                worker_id="slow-worker",
                max_jobs=1,
                lease_seconds=30.0,
            )
        )
        assert [o.status for o in outcomes] == ["lost"]
        assert stolen and stolen[0] is not None
        assert stolen[0].worker_id == "thief"
        assert stolen[0].attempts == 2
    finally:
        database.close()


def test_extract_citations_formats() -> None:
    available = ["alpha.md", "beta-note.md", "gamma.md"]
    text = (
        "<citation_entries>\n"
        "  <citation>alpha.md</citation>\n"
        "  <citation>hallucinated.md</citation>\n"
        "</citation_entries>\n"
        "Also [[beta-note]] and see gamma.md.\n"
        "Again alpha and ALPHA.MD.\n"
    )
    assert extract_citations(text, available) == [
        "alpha.md",
        "beta-note.md",
        "gamma.md",
    ]
    assert extract_citations("only hallucinated.md", available) == []
    assert extract_citations("see alpha.txt", ["alpha.md"]) == []
    assert extract_citations("", available) == []
    assert extract_citations("alpha.md", []) == []
    # Stems only match whole tokens, not prefixes of other words.
    assert extract_citations("alphabet soup", ["alpha.md"]) == []
    # A trailing sentence period still counts as a mention.
    assert extract_citations("Use gamma.", ["gamma.md"]) == ["gamma.md"]


def test_record_cited_memories_bumps_usage(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    directory = workspace / ".deepcode" / "memory"
    directory.mkdir(parents=True)
    (directory / "alpha.md").write_text("# Alpha\nFact A.\n", encoding="utf-8")
    (directory / "beta.md").write_text("# Beta\nFact B.\n", encoding="utf-8")
    (directory / "MEMORY.md").write_text("- [Alpha](alpha.md)\n", encoding="utf-8")

    assert record_cited_memories(workspace, "I used [alpha.md] here.") == ["alpha.md"]
    assert mj_usage(directory, "alpha.md") == 1
    assert mj_usage(directory, "beta.md") == 0

    assert record_cited_memories(workspace, "See [[alpha.md]] and beta") == [
        "alpha.md",
        "beta.md",
    ]
    assert mj_usage(directory, "alpha.md") == 2
    assert mj_usage(directory, "beta.md") == 1

    # The index, hidden files, and missing files are never counted.
    assert record_cited_memories(workspace, "see MEMORY.md and missing.md") == []
    assert mj_usage(directory, "MEMORY.md") == 0
    # No memory directory is a no-op, not an error.
    assert record_cited_memories(tmp_path / "absent", "alpha.md") == []
    assert record_cited_memories(tmp_path, "alpha.md") == []


def mj_usage(directory: Path, name: str) -> int:
    from core.harness.memory_lifecycle import usage_for

    return int(usage_for(directory, name).get("use_count") or 0)


def test_memory_citer_for_gates_on_core_memory_switch(
    tmp_path: Path, monkeypatch
) -> None:
    workspace = tmp_path / "ws"
    directory = workspace / ".deepcode" / "memory"
    directory.mkdir(parents=True)
    (directory / "alpha.md").write_text("# Alpha\nFact.\n", encoding="utf-8")
    assert memory_citer_for(None) is None

    monkeypatch.delenv("DEEPCODE_CORE_MEMORY", raising=False)
    citer = memory_citer_for(workspace)
    assert citer is not None
    assert citer("According to alpha.md, done.") == ["alpha.md"]
    assert mj_usage(directory, "alpha.md") == 1

    monkeypatch.setenv("DEEPCODE_CORE_MEMORY", "0")
    assert memory_citer_for(workspace) is None


def test_render_memory_headers_asks_for_citations(tmp_path: Path) -> None:
    note = tmp_path / "alpha.md"
    note.write_text("# Alpha\nFact A.\n", encoding="utf-8")
    rendered = render_memory_headers(
        [MemoryHeader(name="alpha.md", path=note, description="Alpha", mtime=0.0)]
    )
    assert rendered is not None
    assert "cite it by filename" in rendered
    assert rendered.index("cite it by filename") < rendered.index("[1] alpha.md")


def test_runner_and_session_wire_memory_citer() -> None:
    from core.agent_runtime import runner
    from core.events import session

    assert "memory_citer" in inspect.getsource(runner.AgentRunSpec)
    runner_source = inspect.getsource(runner)
    assert "spec.memory_citer(final_content)" in runner_source
    session_source = inspect.getsource(session)
    assert "memory_citer_for" in session_source
    assert "memory_citer=self._memory_citer" in session_source
