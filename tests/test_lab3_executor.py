"""Contract tests for bounded Lab 3 job execution."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timezone

import pytest

from lab3_backend.analyzers import AnalysisRequest
from lab3_backend.executor import (
    AnalysisJobService,
    JobStatus,
    QueueFull,
)


@dataclass
class FakeSubmission:
    submission_id: str = "submission-1"


@dataclass
class FakeReport:
    analyzer_id: str = "basic"


class ControlledAdapter:
    """Test adapter whose calls complete only when explicitly released."""

    def __init__(self) -> None:
        self.entered: asyncio.Queue[AnalysisRequest] = asyncio.Queue()
        self.release: dict[str, asyncio.Future] = {}
        self.cancelled: list[str] = []

    async def __call__(self, request: AnalysisRequest) -> FakeReport:
        job_id = request.submission.submission_id
        future = asyncio.get_running_loop().create_future()
        self.release[job_id] = future
        await self.entered.put(request)
        try:
            return await future
        except asyncio.CancelledError:
            self.cancelled.append(job_id)
            raise

    async def wait_for(self, count: int = 1) -> list[AnalysisRequest]:
        return [await asyncio.wait_for(self.entered.get(), 1) for _ in range(count)]

    def finish(self, submission_id: str, report: FakeReport | None = None) -> None:
        self.release[submission_id].set_result(report or FakeReport())


class MemoryRepository:
    def __init__(self) -> None:
        self.jobs = {}
        self.reports = {}
        self.transitions = []

    async def save_job(self, job) -> None:
        self.jobs[job.job_id] = job
        self.transitions.append((job.job_id, job.status))

    async def get_job(self, job_id):
        return self.jobs.get(job_id)

    async def save_report(self, job_id, report) -> None:
        self.reports[job_id] = report


def new_service(adapter, **kwargs):
    return AnalysisJobService(None, adapter=adapter, max_workers=kwargs.pop("max_workers", 1),
                              max_queue=kwargs.pop("max_queue", 1), **kwargs)


@pytest.mark.asyncio
async def test_queue_limit_and_terminal_timestamps_and_repository_hooks():
    adapter = ControlledAdapter()
    repository = MemoryRepository()
    service = new_service(adapter, repository=repository)
    first = await service.submit("basic", FakeSubmission("one"))
    running = (await adapter.wait_for())[0]
    second = await service.submit("basic", FakeSubmission("two"))

    with pytest.raises(QueueFull):
        await service.submit("basic", FakeSubmission("three"))

    assert running.submission.submission_id == "one"
    assert first.status == JobStatus.RUNNING
    assert first.attempt == 1
    assert first.created_at.tzinfo is not None
    assert first.started_at is not None
    assert second.status == JobStatus.QUEUED

    adapter.finish("one")
    await asyncio.wait_for(_until(lambda: second.status == JobStatus.RUNNING), 1)
    await adapter.wait_for()
    adapter.finish("two")
    await asyncio.wait_for(_until(lambda: second.status == JobStatus.SUCCEEDED), 1)

    assert first.status == JobStatus.SUCCEEDED
    assert first.finished_at is not None and first.updated_at >= first.finished_at
    assert second.report is not None
    assert repository.reports[first.job_id] is first.report
    assert await service.get(first.job_id) is first
    assert await service.get("missing") is None
    assert (first.job_id, JobStatus.RUNNING) in repository.transitions
    await service.shutdown()


@pytest.mark.asyncio
async def test_cancel_queued_job_releases_capacity_and_shutdown_cancels_running():
    adapter = ControlledAdapter()
    service = new_service(adapter)
    running = await service.submit("basic", FakeSubmission("running"))
    await adapter.wait_for()
    queued = await service.submit("basic", FakeSubmission("queued"))

    assert await service.cancel(queued.job_id)
    assert queued.status == JobStatus.CANCELLED
    assert queued.finished_at is not None
    assert await service.cancel(queued.job_id) is False
    replacement = await service.submit("basic", FakeSubmission("replacement"))

    shutdown = asyncio.create_task(service.shutdown())
    await asyncio.wait_for(_until(lambda: running.status == JobStatus.CANCELLED), 1)
    assert "running" in adapter.cancelled
    assert replacement.status == JobStatus.CANCELLED
    await asyncio.wait_for(shutdown, 1)
    with pytest.raises(RuntimeError):
        await service.submit("basic", FakeSubmission("closed"))


@pytest.mark.asyncio
async def test_timeout_is_recorded_as_terminal_state():
    adapter = ControlledAdapter()
    service = new_service(adapter, timeout_seconds=0.02, max_queue=0)
    job = await service.submit("basic", FakeSubmission("timeout"))
    await adapter.wait_for()
    await asyncio.wait_for(_until(lambda: job.status == JobStatus.TIMED_OUT), 1)
    assert job.error and "exceeded" in job.error
    assert job.finished_at is not None
    await service.shutdown()


@pytest.mark.asyncio
async def test_cancel_during_durable_enqueue_does_not_run():
    adapter = ControlledAdapter()
    entered = asyncio.Event()
    release = asyncio.Event()

    class DelayedRepository(MemoryRepository):
        async def save_job(self, job):
            if job.status == JobStatus.QUEUED:
                entered.set()
                await release.wait()
                job.status = JobStatus.CANCELLED
            await super().save_job(job)

    service = new_service(adapter, repository=DelayedRepository(), max_queue=0)
    await service.reserve("reserved")
    enqueue = asyncio.create_task(service.submit("basic", FakeSubmission("one"), job_id="reserved"))
    await asyncio.wait_for(entered.wait(), 1)
    await service.release_reservation("reserved")
    release.set()
    job = await enqueue
    assert job.status == JobStatus.CANCELLED
    assert adapter.entered.empty()
    assert service._accepted == 0
    await service.shutdown()


@pytest.mark.asyncio
async def test_twenty_jobs_respect_limit_and_collect_errors():
    adapter = ControlledAdapter()
    service = new_service(adapter, max_workers=3, max_queue=17)
    jobs = [await service.submit("basic", FakeSubmission(str(index))) for index in range(20)]
    try:
        for batch in range(0, 20, 3):
            requests = await adapter.wait_for(min(3, 20 - batch))
            assert service.active_count <= 3
            for request in requests:
                submission_id = request.submission.submission_id
                if submission_id == "5":
                    adapter.release[submission_id].set_exception(ValueError("controlled failure"))
                else:
                    adapter.finish(submission_id)
        await asyncio.wait_for(_until(lambda: all(
            job.status in {JobStatus.SUCCEEDED, JobStatus.FAILED} for job in jobs)), 2)
        assert sum(job.status == JobStatus.FAILED for job in jobs) == 1
        assert sum(job.status == JobStatus.SUCCEEDED for job in jobs) == 19
    finally:
        await service.shutdown()


async def _until(predicate):
    while not predicate():
        await asyncio.sleep(0)
