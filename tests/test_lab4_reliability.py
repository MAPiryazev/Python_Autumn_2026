from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from lab1_backend.domain import AnalysisReport
from lab1_backend.exceptions import AnalyzerExecutionError
from lab3_backend import api
from lab3_backend.durable import DurableDispatcher, TransientAnalysisError, classify_error
from lab3_backend.models import (AnalysisAttemptRecord, AnalysisJob, AnalysisReportRecord,
                                 Base, SubmissionRecord, TeacherDecisionRecord)


@pytest_asyncio.fixture
async def db(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/lab4.db")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    yield factory
    await engine.dispose()


def payload(job_id="j1"):
    return {"submission_id": f"s-{job_id}", "assignment_id": "a1", "student_id": "alice",
            "submitted_at": "2026-12-03T10:00:00+00:00", "text_answer": "private-text-marker",
            "code": "secret-code-marker", "language": "python", "ai_declaration": {"used": False}}


async def add_job(factory, job_id="j1", status="queued", attempt=0, maximum=3):
    now = datetime.now(timezone.utc)
    data = payload(job_id)
    async with factory() as session:
        session.add(SubmissionRecord(submission_id=data["submission_id"], assignment_id="a1", student_id="alice",
                    submitted_at=now, payload=data, content_hash="0" * 64))
        session.add(AnalysisJob(job_id=job_id, submission_id=data["submission_id"], owner_id="alice",
                    request_hash="1" * 64, config_hash="2" * 64, submission_hash="0" * 64,
                    analyzer_id="length", status=status, attempt_no=attempt, max_attempts=maximum,
                    correlation_id=f"corr-{job_id}", created_at=now, updated_at=now, started_at=now if attempt else None))
        if attempt:
            session.add(AnalysisAttemptRecord(job_id=job_id, attempt_no=attempt, status="running", started_at=now))
        await session.commit()


def report():
    return AnalysisReport(analyzer_id="length", analyzer_version="1.0.0", score=None, rubric_feedback="safe")


async def wait_status(factory, job_id, statuses, timeout=3):
    async def poll():
        while True:
            async with factory() as session:
                job = await session.get(AnalysisJob, job_id)
                if job.status in statuses:
                    return job
            await asyncio.sleep(0.01)
    return await asyncio.wait_for(poll(), timeout)


def dispatcher(factory, adapter, **kwargs):
    return DurableDispatcher(None, factory, adapter=adapter, poll_seconds=0.01,
                             backoff_seconds=0, random_fn=lambda: 0.5, **kwargs)


@pytest.mark.asyncio
async def test_transient_retry_success_and_no_sensitive_logs(db, caplog):
    await add_job(db)
    calls = []
    async def adapter(request):
        calls.append(request)
        if len(calls) == 1:
            raise TransientAnalysisError("secret-code-marker token-marker")
        return report()
    runner = dispatcher(db, adapter)
    caplog.set_level(logging.INFO, logger="lab3_backend.jobs")
    await runner.start()
    try:
        job = await wait_status(db, "j1", {"succeeded"})
        async with db() as session:
            attempts = list(await session.scalars(select(AnalysisAttemptRecord).order_by(AnalysisAttemptRecord.attempt_no)))
            assert [(a.attempt_no, a.status, a.error_code) for a in attempts] == [
                (1, "failed", "dependency_unavailable"), (2, "succeeded", None)]
            assert await session.scalar(select(func.count()).select_from(AnalysisReportRecord)) == 1
        assert job.attempt_no == 2
        assert "secret-code-marker" not in caplog.text and "token-marker" not in caplog.text
        assert '"correlation_id": "corr-j1"' in caplog.text
    finally:
        await runner.shutdown()


@pytest.mark.asyncio
async def test_permanent_failure_and_transient_exhaustion(db):
    await add_job(db, "permanent")
    await add_job(db, "transient", maximum=2)
    async def adapter(request):
        if request.submission.submission_id.endswith("permanent"):
            raise ValueError("private-text-marker")
        raise TransientAnalysisError("temporary")
    runner = dispatcher(db, adapter)
    await runner.start()
    try:
        first = await wait_status(db, "permanent", {"failed"})
        second = await wait_status(db, "transient", {"failed"})
        assert (first.attempt_no, first.error) == (1, "invalid_input")
        assert (second.attempt_no, second.error) == (2, "dependency_unavailable")
    finally:
        await runner.shutdown()


def test_wrapped_transient_is_classified_by_cause():
    try:
        try:
            raise TransientAnalysisError("password")
        except TransientAnalysisError as cause:
            raise AnalyzerExecutionError("length", "hidden") from cause
    except AnalyzerExecutionError as wrapped:
        assert classify_error(wrapped) == ("dependency_unavailable", True)


@pytest.mark.asyncio
async def test_recover_interrupted_and_backlog_larger_than_capacity(db):
    await add_job(db, "running", status="running", attempt=1)
    for n in range(5):
        await add_job(db, f"queued-{n}")
    async def adapter(_request):
        return report()
    runner = dispatcher(db, adapter, max_workers=1, max_queue=0)
    await runner.start()
    try:
        for job_id in ["running", *(f"queued-{n}" for n in range(5))]:
            await wait_status(db, job_id, {"succeeded"})
        async with db() as session:
            attempts = list(await session.scalars(select(AnalysisAttemptRecord).where(
                AnalysisAttemptRecord.job_id == "running").order_by(AnalysisAttemptRecord.attempt_no)))
            assert [(a.attempt_no, a.status) for a in attempts] == [(1, "interrupted"), (2, "succeeded")]
            assert await session.scalar(select(func.count()).select_from(AnalysisReportRecord)) == 6
    finally:
        await runner.shutdown()


@pytest.mark.asyncio
async def test_commit_after_success_and_repeated_write_do_not_duplicate(db):
    await add_job(db)
    async def adapter(_request):
        return report()
    runner = dispatcher(db, adapter)
    claimed = await runner._claim("j1")
    assert claimed is not None
    await runner._success("j1", 1, report())
    # Simulate a lost acknowledgement: retrying the final write observes success.
    await runner._success("j1", 1, report())
    await runner._reconcile("j1", 1)
    async with db() as session:
        assert await session.scalar(select(func.count()).select_from(AnalysisReportRecord)) == 1
        assert (await session.get(AnalysisJob, "j1")).status == "succeeded"


@pytest.mark.asyncio
async def test_shutdown_during_analysis_and_restart(db):
    await add_job(db)
    started = asyncio.Event()
    async def blocked(_request):
        started.set()
        await asyncio.Event().wait()
    first = dispatcher(db, blocked)
    await first.start()
    await asyncio.wait_for(started.wait(), 1)
    await first.shutdown()
    async with db() as session:
        assert (await session.get(AnalysisJob, "j1")).status == "running"
    async def succeed(_request):
        return report()
    second = dispatcher(db, succeed)
    await second.start()
    try:
        await wait_status(db, "j1", {"succeeded"})
        async with db() as session:
            attempts = list(await session.scalars(select(AnalysisAttemptRecord).order_by(AnalysisAttemptRecord.attempt_no)))
            assert [a.status for a in attempts] == ["interrupted", "succeeded"]
    finally:
        await second.shutdown()


@pytest.mark.asyncio
async def test_decisions_history_and_access(db, monkeypatch):
    await add_job(db, status="running", attempt=1)
    runner = dispatcher(db, lambda _: None)
    await runner._success("j1", 1, report())
    monkeypatch.setenv("API_TOKENS", "student:alice:student,other:bob:student,teacher:t1:teacher,wrong:t2:teacher")
    monkeypatch.setenv("TEACHER_ASSIGNMENTS", "t1:a1")
    async def override():
        async with db() as session:
            yield session
    api.app.dependency_overrides[api.get_session] = override
    headers = lambda token: {"Authorization": f"Bearer {token}"}
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=api.app), base_url="http://test") as client:
            reports = await client.get("/submissions/s-j1/reports", headers=headers("student"))
            report_id = reports.json()["reports"][0]["report_id"]
            url = f"/reports/{report_id}/decisions"
            assert (await client.post(url, headers=headers("student"), json={"outcome": "no_issue"})).status_code == 404
            assert (await client.post(url, headers=headers("wrong"), json={"outcome": "no_issue"})).status_code == 404
            assert (await client.get(url, headers=headers("other"))).status_code == 404
            assert (await client.post(url, headers=headers("teacher"), json={"outcome": "policy_violation", "rationale": "  "})).status_code == 422
            assert (await client.post(url, headers=headers("teacher"), json={"outcome": "needs_clarification"})).status_code == 201
            assert (await client.post(url, headers=headers("teacher"), json={"outcome": "policy_violation", "rationale": "Please explain"})).status_code == 201
            decisions = await client.get(url, headers=headers("student"))
            assert len(decisions.json()["decisions"]) == 2
            async with db() as session:
                assert await session.scalar(select(func.count()).select_from(TeacherDecisionRecord)) == 2
    finally:
        api.app.dependency_overrides.clear()
