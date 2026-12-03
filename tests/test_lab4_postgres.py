"""PostgreSQL integration; URL must refer to an isolated disposable database."""
from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import uuid
from datetime import datetime, timezone

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from lab3_backend import api
from lab3_backend.models import AnalysisAttemptRecord, AnalysisReportRecord, TeacherDecisionRecord


URL = os.getenv("LAB4_TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not URL, reason="LAB4_TEST_DATABASE_URL is not configured")


@pytest.mark.asyncio
async def test_postgres_migrations_lifespan_and_end_to_end(monkeypatch):
    assert URL
    # Run only against the explicitly provisioned disposable database.
    env = dict(os.environ, DATABASE_URL=URL)
    subprocess.run([sys.executable, "-m", "alembic", "upgrade", "head"], env=env, check=True)
    subprocess.run([sys.executable, "-m", "alembic", "check"], env=env, check=True)
    db_engine = create_async_engine(URL)
    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    monkeypatch.setattr(api, "SessionFactory", factory)
    monkeypatch.setattr(api, "engine", db_engine)
    monkeypatch.setenv("API_TOKENS", "test-student:alice:student,test-teacher:teacher:teacher,test-other:bob:student")
    monkeypatch.setenv("TEACHER_ASSIGNMENTS", "teacher:lab-01")
    async def override():
        async with factory() as session:
            yield session
    api.app.dependency_overrides[api.get_session] = override
    auth = lambda token: {"Authorization": f"Bearer {token}"}
    submission_id = f"pg-smoke-{uuid.uuid4()}"
    try:
        async with api.app.router.lifespan_context(api.app):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=api.app), base_url="http://test") as client:
                assert (await client.get("/ready")).status_code == 200
                submitted = await client.post("/submissions", headers=auth("test-student"), json={
                    "submission_id": submission_id, "assignment_id": "lab-01", "student_id": "alice",
                    "submitted_at": datetime.now(timezone.utc).isoformat(), "text_answer": "Example",
                    "code": "print(1)", "language": "python", "ai_declaration": {"used": True, "details": "declared"}})
                assert submitted.status_code == 201
                headers = {**auth("test-student"), "Idempotency-Key": submission_id}
                first = await client.post(f"/submissions/{submission_id}/analysis", headers=headers, json={"analyzer_id": "length"})
                second = await client.post(f"/submissions/{submission_id}/analysis", headers=headers, json={"analyzer_id": "length"})
                assert first.status_code == second.status_code == 202
                assert first.json()["job_id"] == second.json()["job_id"]
                job_id = first.json()["job_id"]
                for _ in range(200):
                    result = await client.get(f"/jobs/{job_id}", headers=auth("test-student"))
                    if result.json()["status"] == "succeeded":
                        break
                    await asyncio.sleep(0.02)
                assert result.json()["status"] == "succeeded"
                report_id = result.json()["report_id"]
                assert (await client.get(f"/jobs/{job_id}", headers=auth("test-other"))).status_code == 404
                decision = await client.post(f"/reports/{report_id}/decisions", headers=auth("test-teacher"),
                                             json={"outcome": "no_issue", "rationale": "Reviewed"})
                assert decision.status_code == 201
                assert len((await client.get(f"/reports/{report_id}/decisions", headers=auth("test-student"))).json()["decisions"]) == 1
                async with factory() as session:
                    assert len(list(await session.scalars(select(AnalysisReportRecord).where(AnalysisReportRecord.job_id == job_id)))) == 1
                    assert len(list(await session.scalars(select(AnalysisAttemptRecord).where(AnalysisAttemptRecord.job_id == job_id)))) == 1
                    assert len(list(await session.scalars(select(TeacherDecisionRecord).where(TeacherDecisionRecord.report_id == report_id)))) == 1
    finally:
        api.app.dependency_overrides.clear()
        await db_engine.dispose()
