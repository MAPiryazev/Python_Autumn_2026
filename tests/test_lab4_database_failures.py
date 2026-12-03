from __future__ import annotations

import asyncio
from datetime import timedelta

import httpx
import pytest
from sqlalchemy import func, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from lab1_backend.domain import AnalysisReport
from lab3_backend import api
from lab3_backend.durable import DurableDispatcher
from lab3_backend.models import AnalysisAttemptRecord, AnalysisJob, AnalysisReportRecord, Base
from test_lab4_reliability import add_job, dispatcher, wait_status


@pytest.mark.asyncio
async def test_commit_rollback_retries_without_double_report(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/commit.db")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    class FailReportCommitOnce(AsyncSession):
        failed = False
        async def flush(self, objects=None):
            if any(isinstance(obj, AnalysisReportRecord) for obj in self.new):
                self.saving_report = True
            return await super().flush(objects)
        async def commit(self):
            if not self.failed and (getattr(self, "saving_report", False) or any(isinstance(obj, AnalysisReportRecord) for obj in self.new)):
                type(self).failed = True
                raise OperationalError("safe", {}, Exception("simulated"))
            return await super().commit()
    factory = async_sessionmaker(engine, class_=FailReportCommitOnce, expire_on_commit=False)
    await add_job(factory)
    async def analyze(_):
        return AnalysisReport(analyzer_id="length", analyzer_version="1", score=None, rubric_feedback="ok")
    runner = dispatcher(factory, analyze)
    await runner.start()
    try:
        job = await wait_status(factory, "j1", {"succeeded"})
        assert job.attempt_no == 2
        async with factory() as session:
            assert await session.scalar(select(func.count()).select_from(AnalysisReportRecord)) == 1
            attempts = list(await session.scalars(select(AnalysisAttemptRecord).order_by(AnalysisAttemptRecord.attempt_no)))
            assert [(a.status, a.error_code) for a in attempts] == [("failed", "persistence_unavailable"), ("succeeded", None)]
    finally:
        await runner.shutdown()
        await engine.dispose()


@pytest.mark.asyncio
async def test_committed_but_acknowledgement_lost_keeps_one_report(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/lost.db")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    class LostAckOnce(AsyncSession):
        failed = False
        async def flush(self, objects=None):
            if any(isinstance(obj, AnalysisReportRecord) for obj in self.new):
                self.saving_report = True
            return await super().flush(objects)
        async def commit(self):
            lose_ack = not self.failed and (getattr(self, "saving_report", False) or any(isinstance(obj, AnalysisReportRecord) for obj in self.new))
            await super().commit()
            if lose_ack:
                type(self).failed = True
                raise OperationalError("safe", {}, Exception("simulated"))
    factory = async_sessionmaker(engine, class_=LostAckOnce, expire_on_commit=False)
    await add_job(factory)
    async def analyze(_):
        return AnalysisReport(analyzer_id="length", analyzer_version="1", score=None, rubric_feedback="ok")
    runner = dispatcher(factory, analyze)
    await runner.start()
    try:
        job = await wait_status(factory, "j1", {"succeeded"})
        await asyncio.sleep(0.05)
        assert job.attempt_no == 1
        async with factory() as session:
            assert await session.scalar(select(func.count()).select_from(AnalysisReportRecord)) == 1
            assert (await session.scalar(select(AnalysisAttemptRecord))).status == "succeeded"
    finally:
        await runner.shutdown()
        await engine.dispose()


@pytest.mark.asyncio
async def test_liveness_and_readiness_with_unavailable_database(tmp_path, monkeypatch):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/missing.db")
    factory = async_sessionmaker(engine, expire_on_commit=False)
    runner = dispatcher(factory, lambda _: None)
    monkeypatch.setattr(api, "SessionFactory", factory)
    monkeypatch.setattr(api.app.state, "executor", runner, raising=False)
    await runner.start()
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=api.app), base_url="http://test") as client:
            assert (await client.get("/live")).status_code == 200
            assert (await client.get("/ready")).status_code == 503
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        for _ in range(100):
            if runner.ready:
                break
            await asyncio.sleep(0.01)
        assert runner.ready
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=api.app), base_url="http://test") as client:
            assert (await client.get("/ready")).status_code == 200
    finally:
        await runner.shutdown()
        await engine.dispose()


@pytest.mark.asyncio
async def test_jitter_backoff_is_deterministic_and_persisted(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/backoff.db")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    await add_job(factory)
    runner = DurableDispatcher(None, factory, adapter=lambda _: None, backoff_seconds=2, random_fn=lambda: 0.25)
    claim = await runner._claim("j1")
    assert claim
    before = runner.clock()
    await runner._failure("j1", 1, "dependency_unavailable", True)
    async with factory() as session:
        job = await session.get(AnalysisJob, "j1")
        expected = before.replace(tzinfo=None) + timedelta(seconds=2.5)
        assert abs((job.next_attempt_at - expected).total_seconds()) < 0.1
        assert job.status == "queued"
    await engine.dispose()
