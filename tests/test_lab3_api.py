from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

import lab3_backend.api as api_module
from lab1_backend.analysis import AnalysisService, JsonAssignmentSource, LengthAnalyzer, TemplateAnalyzer, AIDeclarationAnalyzer
from lab3_backend.executor import AnalysisJobService
from lab3_backend.repository import SQLAlchemyJobRepository
from lab3_backend.models import AnalysisReportRecord

import httpx
import pytest
from sqlalchemy import select
import pytest_asyncio
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from lab3_backend import api
from lab3_backend.models import AnalysisJob, Base, SubmissionRecord


@pytest_asyncio.fixture
async def client(tmp_path, monkeypatch):
    database = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/api.db")
    factory = async_sessionmaker(database, expire_on_commit=False)
    async with database.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    monkeypatch.setattr(api, "SessionFactory", factory)

    async def session_override():
        async with factory() as session:
            yield session

    api.app.dependency_overrides[api.get_session] = session_override
    api.app.state.tasks = set()
    class Executor:
        def __init__(self):
            self.reserved = set()
            self.reject_reservations = False
        async def reserve(self, job_id):
            from lab3_backend.executor import QueueFull
            if self.reject_reservations:
                raise QueueFull("analysis queue is full")
            self.reserved.add(job_id)
        async def release_reservation(self, job_id):
            self.reserved.discard(job_id)
        async def submit(self, analyzer_id, submission, *, owner_id="", job_id=None):
            self.reserved.discard(job_id)
            job = type("Job", (), {"status": type("Status", (), {"value": "succeeded"})(),
                                    "report": type("Report", (), {"analyzer_id": analyzer_id,
                                        "analyzer_version": "1", "score": None,
                                        "rubric_feedback": "ok", "evidence": (),
                                        "similarity": None, "metadata": {}})(), "error": None})()
            return job
        async def get(self, job_id):
            return type("Job", (), {"status": type("Status", (), {"value": "succeeded"})(),
                                    "report": type("Report", (), {"analyzer_id": "length",
                                        "analyzer_version": "1", "score": None,
                                        "rubric_feedback": "ok", "evidence": (),
                                        "similarity": None, "metadata": {}})(), "error": None})()
        async def cancel(self, job_id):
            return True
    api.app.state.executor = Executor()
    transport = httpx.ASGITransport(app=api.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
        yield http, factory
    tasks = tuple(api.app.state.tasks)
    for task in tasks:
        task.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)
    api.app.dependency_overrides.clear()
    await database.dispose()


def auth(token="student-token"):
    return {"Authorization": f"Bearer {token}"}


def payload(student="alice", submission_id="s1"):
    return {
        "submission_id": submission_id, "assignment_id": "a1", "student_id": student,
        "submitted_at": datetime.now(timezone.utc).isoformat(), "text_answer": "answer",
        "code": "print(1)", "language": "python", "ai_declaration": {"used": False},
    }


@pytest.fixture(autouse=True)
def token_config(monkeypatch):
    monkeypatch.setenv("API_TOKENS", "student-token:alice:student,other-token:bob:student,teacher-token:t1:teacher")
    monkeypatch.setenv("TEACHER_ASSIGNMENTS", "t1:a1")


@pytest.mark.asyncio
async def test_student_submission_ownership_and_opaque_not_found(client):
    http, _ = client
    assert (await http.post("/submissions", headers=auth(), json=payload())).status_code == 201
    assert (await http.post("/submissions", headers=auth("other-token"), json=payload("alice", "s2"))).status_code == 404
    assert (await http.post("/submissions", headers=auth("teacher-token"), json=payload("t1", "s3"))).status_code == 404
    assert (await http.get("/submissions/s1/reports", headers=auth("other-token"))).status_code == 404
    assert (await http.get("/submissions/s1/reports", headers=auth("teacher-token"))).status_code == 200


@pytest.mark.asyncio
async def test_idempotency_and_conflicting_payload(client):
    http, _ = client
    await http.post("/submissions", headers=auth(), json=payload())
    first = await http.post("/submissions/s1/analysis", headers={**auth(), "Idempotency-Key": "once"}, json={"analyzer_id": "length"})
    second = await http.post("/submissions/s1/analysis", headers={**auth(), "Idempotency-Key": "once"}, json={"analyzer_id": "length"})
    conflict = await http.post("/submissions/s1/analysis", headers={**auth(), "Idempotency-Key": "once"}, json={"analyzer_id": "template"})
    assert first.status_code == second.status_code == 202
    assert first.json()["job_id"] == second.json()["job_id"]
    assert second.json()["created"] is False
    assert conflict.status_code == 409
    api.app.state.executor.reject_reservations = True
    repeated_when_full = await http.post("/submissions/s1/analysis", headers={**auth(), "Idempotency-Key": "once"}, json={"analyzer_id": "length"})
    assert repeated_when_full.status_code == 202
    assert repeated_when_full.json()["job_id"] == first.json()["job_id"]
    api.app.state.executor.reject_reservations = False

    config_conflict = await http.post("/submissions/s1/analysis",
        headers={**auth(), "Idempotency-Key": "once"},
        json={"analyzer_id": "length", "config": {"threshold": 2}})
    assert config_conflict.status_code == 409


@pytest.mark.asyncio
async def test_analysis_and_authorization_routes(client):
    http, _ = client
    await http.post("/submissions", headers=auth(), json=payload())
    created = await http.post("/submissions/s1/analysis", headers=auth(), json={"analyzer_id": "length"})
    assert created.status_code == 202
    assert (await http.get(f"/jobs/{created.json()['job_id']}", headers=auth("other-token"))).status_code == 404
    assert (await http.get(f"/jobs/{created.json()['job_id']}", headers=auth("teacher-token"))).status_code == 200
    assert (await http.get("/submissions/s1/reports", headers=auth("teacher-token"))).status_code == 200


@pytest.mark.asyncio
async def test_recovery_of_stale_running_job(client):
    _http, factory = client
    async with factory() as session:
        session.add(SubmissionRecord(submission_id="old", assignment_id="a1", student_id="alice",
            submitted_at=datetime.now(timezone.utc), payload={}, content_hash="0" * 64))
        session.add(AnalysisJob(job_id="old-job", owner_id="alice", idempotency_key=None,
            request_hash="1" * 64, config_hash="2" * 64, submission_hash="3" * 64,
            attempt_no=1, submission_id="old", analyzer_id="length", status="running",
            created_at=datetime.now(timezone.utc) - timedelta(hours=1),
            updated_at=datetime.now(timezone.utc) - timedelta(hours=1)))
        await session.commit()
    assert await api.recover_stale_jobs(stale_after_seconds=60) == 1
    async with factory() as session:
        job = await session.get(AnalysisJob, "old-job")
        assert job.status == "failed"
        assert job.error == "analysis interrupted by process restart"


@pytest.mark.asyncio
async def test_queue_full_returns_429_without_creating_a_job(client):
    http, factory = client
    await http.post("/submissions", headers=auth(), json=payload())
    api.app.state.executor.reject_reservations = True
    headers = {**auth(), "Idempotency-Key": "after-overload"}
    response = await http.post("/submissions/s1/analysis", headers=headers, json={"analyzer_id": "length"})
    assert response.status_code == 429
    assert response.headers["retry-after"] == "1"
    async with factory() as session:
        assert await session.scalar(select(AnalysisJob)) is None
        assert await session.get(SubmissionRecord, "s1") is not None
    api.app.state.executor.reject_reservations = False
    retry = await http.post("/submissions/s1/analysis", headers=headers, json={"analyzer_id": "length"})
    assert retry.status_code == 202
    assert retry.json()["created"] is True


@pytest.mark.asyncio
async def test_real_service_submission_analysis_and_report_are_persisted(client, monkeypatch):
    http, factory = client
    real_service = AnalysisService(
        {analyzer.analyzer_id: analyzer for analyzer in
         (LengthAnalyzer(), TemplateAnalyzer(), AIDeclarationAnalyzer())},
        JsonAssignmentSource("examples/assignments.json"),
    )
    executor = AnalysisJobService(
        real_service,
        repository=SQLAlchemyJobRepository(factory),
        max_workers=1,
        max_queue=1,
        timeout_seconds=2,
    )
    monkeypatch.setattr(api.app.state, "executor", executor, raising=False)
    try:
        submission = payload()
        submission["assignment_id"] = "lab-01"
        submitted = await http.post("/submissions", headers=auth(), json=submission)
        assert submitted.status_code == 201
        accepted = await http.post(
            "/submissions/s1/analysis", headers=auth(), json={"analyzer_id": "length"}
        )
        assert accepted.status_code == 202
        job_id = accepted.json()["job_id"]

        async def persisted_report():
            async with factory() as session:
                job = await session.get(AnalysisJob, job_id)
                report = await session.scalar(
                    select(AnalysisReportRecord).where(AnalysisReportRecord.job_id == job_id)
                )
                return job, report

        async def wait_for_success():
            while True:
                job, report = await persisted_report()
                if job and job.status == "succeeded" and report is not None:
                    return job, report
                await asyncio.sleep(0.01)

        job, report = await asyncio.wait_for(wait_for_success(), timeout=3)
        assert job.submission_id == "s1"
        assert job.analyzer_id == "length"
        assert job.finished_at is not None
        assert report.analyzer_id == "length"
        assert report.report_json["analyzer_version"] == "1.0.0"
        assert report.report_json["metadata"] == {"text_answer": 1, "code": 1}

        fetched = await http.get(f"/jobs/{job_id}", headers=auth())
        assert fetched.status_code == 200
        assert fetched.json()["status"] == "succeeded"
        assert fetched.json()["report"] == report.report_json
        reports = await http.get("/submissions/s1/reports", headers=auth())
        assert reports.status_code == 200
        assert [item["job_id"] for item in reports.json()["reports"]] == [job_id]
        from lab3_backend.service import create_job, store_report
        from lab1_backend.domain import AnalysisReport
        from sqlalchemy.exc import IntegrityError
        async with factory() as session:
            rollback_job, _ = await create_job(session, submission_id="s1", analyzer_id="length",
                                               owner_id="alice", idempotency_key="rollback")
            rollback_id = rollback_job.job_id
            rollback_job.status = "running"
            await session.commit()
            assert await api.recover_stale_jobs() == 1
            async with factory() as recovery_session:
                interrupted = await recovery_session.get(AnalysisJob, rollback_id)
                assert interrupted.status == "failed"
            await session.refresh(rollback_job)
            rollback_job.status = "running"
            await session.commit()
            broken_report = AnalysisReport(analyzer_id="length", analyzer_version="1", score=None,
                                           rubric_feedback=None)
            with pytest.raises(IntegrityError):
                await store_report(session, rollback_id, broken_report)
            await session.rollback()
        async with factory() as session:
            rolled_back = await session.get(AnalysisJob, rollback_id)
            assert rolled_back.status == "running"
            assert await session.scalar(select(AnalysisReportRecord).where(
                AnalysisReportRecord.job_id == rollback_id)) is None
            rolled_back.status = "failed"
            await session.commit()
        async with factory() as session:
            interrupted, _ = await create_job(session, submission_id="s1", analyzer_id="length",
                                               owner_id="alice", idempotency_key="recovery")
            interrupted_id = interrupted.job_id
        assert await api.recover_stale_jobs(executor) == 0
        async def wait_for_recovery():
            while True:
                async with factory() as session:
                    recovered = await session.get(AnalysisJob, interrupted_id)
                    report = await session.scalar(select(AnalysisReportRecord).where(
                        AnalysisReportRecord.job_id == interrupted_id))
                    if recovered.status == "succeeded" and report is not None:
                        return
                await asyncio.sleep(0.01)
        await asyncio.wait_for(wait_for_recovery(), timeout=3)
    finally:
        await executor.shutdown(cancel_pending=False)


@pytest.mark.asyncio
async def test_real_executor_queue_full_rejects_without_queued_ghost(client, monkeypatch):
    http, factory = client
    monkeypatch.setenv("ANALYSIS_WORKERS", "1")
    monkeypatch.setenv("ANALYSIS_QUEUE", "0")
    submitted = await http.post("/submissions", headers=auth(), json=payload())
    assert submitted.status_code == 201

    executor = AnalysisJobService(
        AnalysisService(
            {analyzer.analyzer_id: analyzer for analyzer in
             (LengthAnalyzer(), TemplateAnalyzer(), AIDeclarationAnalyzer())},
            JsonAssignmentSource("examples/assignments.json"),
        ),
        repository=SQLAlchemyJobRepository(factory),
        max_workers=1,
        max_queue=0,
        timeout_seconds=2,
    )
    # Occupy the sole executor slot so API reservation rejects deterministically.
    await executor.reserve("occupying-job")
    monkeypatch.setattr(api.app.state, "executor", executor, raising=False)
    try:
        response = await http.post(
            "/submissions/s1/analysis", headers=auth(), json={"analyzer_id": "length"}
        )
        assert response.status_code == 429
        assert response.headers["retry-after"] == "1"
        async with factory() as session:
            jobs = list((await session.scalars(select(AnalysisJob))).all())
            persisted_submission = await session.get(SubmissionRecord, "s1")
        assert jobs == []
        assert persisted_submission is not None
        assert persisted_submission.student_id == "alice"
    finally:
        await executor.release_reservation("occupying-job")
        await executor.shutdown(cancel_pending=False)
