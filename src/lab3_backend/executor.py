"""Bounded asyncio execution and lifecycle management for Lab 3 analysis jobs."""
from __future__ import annotations

import asyncio
import inspect
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import StrEnum
from typing import Any, Protocol, runtime_checkable

from lab1_backend.domain import AnalysisReport, Submission
from .analyzers import AnalysisRequest, SyncAnalysisAdapter


class QueueFull(RuntimeError):
    """Raised immediately when active-plus-queued capacity is exhausted."""


ExecutorBusyError = QueueFull


class AnalysisTimeoutError(TimeoutError):
    """Analysis exceeded its deadline; an executing thread is drained first."""


class JobStatus(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"
    TIMED_OUT = "timed_out"


@dataclass(slots=True)
class AnalysisJob:
    job_id: str
    analyzer_id: str
    submission: Submission
    owner_id: str = ""
    submission_source: Any = None
    status: JobStatus = JobStatus.QUEUED
    attempt: int = 0
    created_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    started_at: datetime | None = None
    finished_at: datetime | None = None
    updated_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    report: AnalysisReport | None = None
    error: str | None = None

    def touch(self) -> None:
        self.updated_at = datetime.now(timezone.utc)


@runtime_checkable
class JobRepository(Protocol):
    def save_job(self, job: AnalysisJob) -> Any: ...
    def get_job(self, job_id: str) -> Any: ...
    def save_report(self, job_id: str, report: AnalysisReport) -> Any: ...


async def _resolve(value: Any) -> Any:
    return await value if inspect.isawaitable(value) else value


class AnalysisJobService:
    """Bounded persistent job runner with explicit queue and worker limits."""
    def __init__(self, service: Any, *, max_workers: int = 4, max_queue: int = 16,
                 timeout_seconds: float = 30.0, repository: JobRepository | None = None,
                 adapter: Any = None) -> None:
        if max_workers < 1 or max_queue < 0 or timeout_seconds <= 0:
            raise ValueError("workers must be positive, queue nonnegative, timeout positive")
        self.max_workers, self.max_queue = max_workers, max_queue
        self.timeout_seconds, self.repository = timeout_seconds, repository
        self.adapter = adapter if adapter is not None else SyncAnalysisAdapter(service)
        self._jobs: dict[str, AnalysisJob] = {}
        self._tasks: dict[str, asyncio.Task[None]] = {}
        self._pending: asyncio.Queue[AnalysisJob | None] = asyncio.Queue()
        self._workers: list[asyncio.Task[None]] = []
        self._accepted = 0
        self._reservations: set[str] = set()
        self._precreated: set[str] = set()
        self._closed = False
        self._cancel_requested: set[str] = set()
        self._shutting_down = False
        self._lock = asyncio.Lock()

    @property
    def active_count(self) -> int:
        return sum(job.status == JobStatus.RUNNING for job in self._jobs.values())

    @property
    def queued_count(self) -> int:
        return sum(job.status == JobStatus.QUEUED for job in self._jobs.values())

    async def _persist(self, method: str, *args: Any) -> Any:
        hook = getattr(self.repository, method, None) if self.repository else None
        return await _resolve(hook(*args)) if hook else None

    def _ensure_workers(self) -> None:
        if not self._workers:
            self._workers = [asyncio.create_task(self._worker(), name=f"lab3-worker-{i}")
                             for i in range(self.max_workers)]

    async def reserve(self, job_id: str) -> None:
        """Reserve one bounded active-or-waiting slot before durable API acceptance."""
        async with self._lock:
            if self._closed:
                raise RuntimeError("job service is shut down")
            if job_id in self._reservations:
                return
            if self._accepted >= self.max_workers + self.max_queue:
                raise QueueFull("analysis queue is full")
            self._accepted += 1
            self._reservations.add(job_id)

    async def release_reservation(self, job_id: str) -> None:
        async with self._lock:
            if job_id in self._reservations:
                self._reservations.remove(job_id)
                self._accepted -= 1

    async def submit(self, analyzer_id: str, submission: Submission, *, owner_id: str = "",
                     submission_source: Any = None, job_id: str | None = None) -> AnalysisJob:
        actual_job_id = job_id or str(uuid.uuid4())
        async with self._lock:
            if self._closed:
                raise RuntimeError("job service is shut down")
            self._ensure_workers()
            if actual_job_id in self._jobs:
                raise ValueError(f"job already exists: {actual_job_id}")
            reserved = actual_job_id in self._reservations
            if not reserved and self._accepted >= self.max_workers + self.max_queue:
                raise QueueFull("analysis queue is full")
            if not reserved:
                self._accepted += 1
            else:
                self._reservations.remove(actual_job_id)
        job = AnalysisJob(job_id=actual_job_id, analyzer_id=analyzer_id,
                          submission=submission, owner_id=owner_id, submission_source=submission_source)
        try:
            await self._persist("save_job", job)
        except BaseException:
            async with self._lock:
                self._reservations.discard(actual_job_id)
                self._accepted -= 1
            raise
        async with self._lock:
            self._reservations.discard(actual_job_id)
            self._jobs[job.job_id] = job
            if job.status == JobStatus.CANCELLED:
                self._accepted -= 1
            else:
                self._pending.put_nowait(job)
        return job

    async def restore(self, jobs: list[AnalysisJob]) -> None:
        """Requeue durable queued jobs at process startup."""
        self._ensure_workers()
        for job in jobs:
            async with self._lock:
                if self._closed:
                    return
                if job.status != JobStatus.QUEUED or job.job_id in self._jobs:
                    continue
                if self._accepted >= self.max_workers + self.max_queue:
                    raise QueueFull("recovered jobs exceed configured queue capacity")
                self._accepted += 1
                self._jobs[job.job_id] = job
                self._pending.put_nowait(job)

    async def get(self, job_id: str) -> AnalysisJob | None:
        return self._jobs.get(job_id) or await self._persist("get_job", job_id)

    async def cancel(self, job_id: str) -> bool:
        async with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                return False
            if job.status not in (JobStatus.QUEUED, JobStatus.RUNNING):
                return False
            if job.status == JobStatus.RUNNING:
                task = self._tasks.get(job_id)
                if task is None:
                    self._cancel_requested.add(job_id)
                    return True
                task.cancel()
            else:
                self._cancel_requested.add(job_id)
                job.status = JobStatus.CANCELLED
                job.finished_at = datetime.now(timezone.utc)
                job.touch()
                self._accepted -= 1
                await self._persist("save_job", job)
                return True
        await asyncio.gather(task, return_exceptions=True)
        return True

    async def shutdown(self, *, cancel_pending: bool = True) -> None:
        self._closed = True
        self._shutting_down = True
        if cancel_pending:
            for job in tuple(self._jobs.values()):
                if job.status == JobStatus.QUEUED:
                    await self.cancel(job.job_id)
        if self._workers:
            for job_id, task in tuple(self._tasks.items()):
                task.cancel()
            for _ in self._workers:
                self._pending.put_nowait(None)
            await asyncio.gather(*self._workers, return_exceptions=True)
            self._workers.clear()

    async def _worker(self) -> None:
        while True:
            job = await self._pending.get()
            try:
                if job is None:
                    return
                if job.status != JobStatus.QUEUED:
                    continue
                await self._execute(job)
            finally:
                self._pending.task_done()

    async def _execute(self, job: AnalysisJob) -> None:
        job.status = JobStatus.RUNNING
        job.started_at = datetime.now(timezone.utc)
        job.attempt += 1
        job.touch()
        await self._persist("save_job", job)
        if job.job_id in self._cancel_requested:
            job.status = JobStatus.CANCELLED
            self._cancel_requested.discard(job.job_id)
            await self._finish(job)
            return
        task = asyncio.create_task(self.adapter(AnalysisRequest(
            job.analyzer_id, job.submission, job.submission_source)))
        self._tasks[job.job_id] = task
        try:
            job.report = await asyncio.wait_for(asyncio.shield(task), timeout=self.timeout_seconds)
            if job.job_id in self._cancel_requested:
                job.status = JobStatus.CANCELLED
                self._cancel_requested.discard(job.job_id)
            else:
                job.status = JobStatus.SUCCEEDED
                await self._persist("save_report", job.job_id, job.report)
        except TimeoutError:
            task.cancel()
            await self._drain(task)
            job.status = JobStatus.TIMED_OUT
            job.error = f"analysis exceeded {self.timeout_seconds:g}s"
        except asyncio.CancelledError:
            task.cancel()
            await self._drain(task)
            job.status = JobStatus.CANCELLED
            self._cancel_requested.discard(job.job_id)
            raise
        except Exception as error:
            job.status = JobStatus.FAILED
            job.error = str(error)
        finally:
            self._tasks.pop(job.job_id, None)
            await self._finish(job)

    async def _finish(self, job: AnalysisJob) -> None:
        job.finished_at = datetime.now(timezone.utc)
        job.touch()
        async with self._lock:
            self._accepted -= 1
        await self._persist("save_job", job)

    @staticmethod
    async def _drain(task: asyncio.Task[Any]) -> None:
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                if task.cancelled():
                    break
                continue
            except Exception:
                break
        if task.done() and not task.cancelled():
            try:
                task.exception()
            except asyncio.CancelledError:
                pass
