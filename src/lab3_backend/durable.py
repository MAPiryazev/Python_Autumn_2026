"""Single-process durable dispatcher for analysis jobs.

The database is the source of truth; computation may run more than once, but a
job can have at most one canonical report.  This is not a distributed worker.
"""
from __future__ import annotations

import asyncio
import json
import logging
import random
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import or_, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from lab1_backend.exceptions import AnalyzerExecutionError, ConfigurationError, SubmissionSchemaError
from .analyzers import AnalysisRequest, SyncAnalysisAdapter
from .models import AnalysisAttemptRecord, AnalysisJob, AnalysisReportRecord, SubmissionRecord
from .service import decode_submission, report_payload

logger = logging.getLogger("lab3_backend.jobs")


class TransientAnalysisError(Exception):
    """Explicitly retryable failure of an analyzer or its dependency."""


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def duration_ms(start: datetime, end: datetime) -> int:
    if start.tzinfo is None:
        start = start.replace(tzinfo=timezone.utc)
    if end.tzinfo is None:
        end = end.replace(tzinfo=timezone.utc)
    return max(0, int((end - start).total_seconds() * 1000))


def classify_error(error: BaseException) -> tuple[str, bool]:
    """Return a safe error code and whether another attempt is allowed."""
    seen: set[int] = set()
    while isinstance(error, AnalyzerExecutionError) and error.__cause__ is not None and id(error) not in seen:
        seen.add(id(error))
        error = error.__cause__
    if isinstance(error, TimeoutError):
        return "analysis_timeout", True
    if isinstance(error, (TransientAnalysisError, ConnectionError)):
        return "dependency_unavailable", True
    if isinstance(error, (ConfigurationError, SubmissionSchemaError, ValueError)):
        return "invalid_input", False
    return "analysis_error", False


def log_event(*, correlation_id: str | None, job_id: str, attempt_no: int,
              status: str, elapsed: int | None = None, error_code: str | None = None,
              analyzer_version: str | None = None) -> None:
    # Only this fixed set is logged. Never include an exception or submission.
    logger.info(json.dumps({"correlation_id": correlation_id, "job_id": job_id,
                            "attempt_no": attempt_no, "status": status,
                            "duration_ms": elapsed, "error_code": error_code,
                            "analyzer_version": analyzer_version}, ensure_ascii=True))


class DurableDispatcher:
    """DB-backed, bounded internal workers in one API process."""

    def __init__(self, service: Any, sessions: async_sessionmaker[AsyncSession], *,
                 max_workers: int = 3, max_queue: int = 16, timeout_seconds: float = 30,
                 max_attempts: int = 3, backoff_seconds: float = 0.2,
                 poll_seconds: float = 0.1, random_fn: Any = random.random,
                 clock: Any = utcnow, adapter: Any = None) -> None:
        if max_workers < 1 or max_queue < 0 or timeout_seconds <= 0 or max_attempts < 1 or backoff_seconds < 0:
            raise ValueError("invalid dispatcher settings")
        self.sessions = sessions
        self.max_workers, self.max_queue = max_workers, max_queue
        self.timeout_seconds, self.max_attempts = timeout_seconds, max_attempts
        self.backoff_seconds, self.poll_seconds = backoff_seconds, poll_seconds
        self.random_fn, self.clock = random_fn, clock
        self.adapter = adapter or SyncAnalysisAdapter(service)
        self._tasks: dict[str, asyncio.Task[None]] = {}
        self._reservations: set[str] = set()
        self._lock = asyncio.Lock()
        self._loop_task: asyncio.Task[None] | None = None
        self._closed = False
        self.ready = False
        self._recovery_needed = True
        self._wake = asyncio.Event()

    async def start(self) -> None:
        # Try immediately but do not prevent liveness when DB is unavailable.
        try:
            await self.recover()
            self._recovery_needed = False
            self.ready = True
        except (SQLAlchemyError, OSError):
            self.ready = False
        self._loop_task = asyncio.create_task(self._dispatch_loop(), name="durable-dispatcher")
        self._wake.set()

    async def reserve(self, job_id: str) -> None:
        from .executor import QueueFull
        async with self._lock:
            if self._closed or not self.ready:
                raise RuntimeError("dispatcher unavailable")
            if job_id in self._reservations:
                return
            async with self.sessions() as session:
                from sqlalchemy import func
                pending = await session.scalar(select(func.count()).select_from(AnalysisJob).where(
                    AnalysisJob.status.in_(("queued", "running"))))
            # A committed reservation is already included in pending. Exclude it
            # to avoid transiently double-counting during concurrent requests.
            outstanding = 0
            if self._reservations:
                async with self.sessions() as session:
                    committed = set(await session.scalars(select(AnalysisJob.job_id).where(
                        AnalysisJob.job_id.in_(self._reservations))))
                outstanding = len(self._reservations - committed)
            if (pending or 0) + outstanding >= self.max_workers + self.max_queue:
                raise QueueFull("analysis queue is full")
            self._reservations.add(job_id)

    async def release_reservation(self, job_id: str) -> None:
        async with self._lock:
            self._reservations.discard(job_id)
        self._wake.set()

    def notify(self) -> None:
        self._wake.set()

    async def recover(self) -> int:
        """Reconcile interrupted running jobs; called only for one process."""
        count = 0
        now = self.clock()
        async with self.sessions() as session:
            await session.execute(select(AnalysisAttemptRecord.attempt_id).limit(1))
            await session.execute(select(AnalysisReportRecord.report_id).limit(1))
            await session.execute(select(SubmissionRecord.submission_id).limit(1))
            from .models import TeacherDecisionRecord
            await session.execute(select(TeacherDecisionRecord.decision_id).limit(1))
            rows = await session.scalars(select(AnalysisJob).where(AnalysisJob.status == "running").with_for_update())
            for job in rows:
                count += 1
                existing = await session.scalar(select(AnalysisReportRecord).where(AnalysisReportRecord.job_id == job.job_id))
                attempt = await session.scalar(select(AnalysisAttemptRecord).where(
                    AnalysisAttemptRecord.job_id == job.job_id, AnalysisAttemptRecord.attempt_no == job.attempt_no))
                if existing:
                    job.status, job.error, job.finished_at = "succeeded", None, now
                    if attempt is not None and attempt.status == "running":
                        attempt.status, attempt.finished_at = "succeeded", now
                        attempt.duration_ms = duration_ms(attempt.started_at, now)
                else:
                    if attempt is not None and attempt.status == "running":
                        attempt.status, attempt.error_code, attempt.finished_at = "interrupted", "process_interrupted", now
                        attempt.duration_ms = duration_ms(attempt.started_at, now)
                    job.error = "process_interrupted"
                    if job.attempt_no >= job.max_attempts:
                        job.status, job.finished_at = "failed", now
                    else:
                        job.status, job.next_attempt_at = "queued", now
                job.updated_at = now
                job.correlation_id = job.correlation_id or job.job_id
                log_event(correlation_id=job.correlation_id, job_id=job.job_id,
                          attempt_no=job.attempt_no, status=job.status, error_code=job.error)
            await session.commit()
        return count

    async def _dispatch_loop(self) -> None:
        while not self._closed:
            try:
                if self._recovery_needed:
                    # Never mark another still-executing local task interrupted.
                    if self._tasks:
                        await asyncio.sleep(self.poll_seconds)
                        continue
                    await self.recover()
                    self._recovery_needed = False
                self.ready = True
                slots = self.max_workers - len(self._tasks)
                if slots > 0:
                    async with self.sessions() as session:
                        excluded = set(self._tasks) | self._reservations
                        query = select(AnalysisJob.job_id).where(
                            AnalysisJob.status == "queued",
                            or_(AnalysisJob.next_attempt_at.is_(None), AnalysisJob.next_attempt_at <= self.clock()),
                            AnalysisJob.job_id.not_in(excluded),
                        ).order_by(AnalysisJob.created_at, AnalysisJob.job_id).limit(slots)
                        ids = list(await session.scalars(query))
                    for job_id in ids:
                        if len(self._tasks) >= self.max_workers:
                            break
                        if job_id in self._tasks or job_id in self._reservations:
                            continue
                        task = asyncio.create_task(self._run(job_id), name=f"analysis-{job_id}")
                        self._tasks[job_id] = task
                        task.add_done_callback(lambda _task, key=job_id: self._task_done(key, _task))
            except (SQLAlchemyError, OSError):
                self.ready = False
            except Exception:
                # The dispatcher must continue, without exposing exception contents.
                self.ready = False
                logger.error('dispatch_error')
            self._wake.clear()
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=self.poll_seconds)
            except TimeoutError:
                pass

    def _task_done(self, job_id: str, task: asyncio.Task[None]) -> None:
        self._tasks.pop(job_id, None)
        if not task.cancelled():
            error = task.exception()
            if error is not None:
                self.ready = False
                self._recovery_needed = True
                logger.error('worker_persistence_error')
        self._wake.set()

    async def _claim(self, job_id: str) -> tuple[int, str, Any, str | None] | None:
        now = self.clock()
        async with self.sessions() as session:
            job = await session.scalar(select(AnalysisJob).where(AnalysisJob.job_id == job_id).with_for_update())
            if job is None or job.status != "queued":
                return None
            existing = await session.scalar(select(AnalysisReportRecord).where(AnalysisReportRecord.job_id == job_id))
            if existing is not None:
                job.status, job.error, job.finished_at, job.updated_at = "succeeded", None, now, now
                await session.commit()
                return None
            if job.next_attempt_at is not None:
                due = job.next_attempt_at
                if due.tzinfo is None:
                    due = due.replace(tzinfo=timezone.utc)
                if due > now:
                    return None
            if job.attempt_no >= job.max_attempts:
                job.status, job.error, job.finished_at, job.updated_at = "failed", "attempts_exhausted", now, now
                await session.commit()
                return None
            submission = await session.get(SubmissionRecord, job.submission_id)
            if submission is None:
                job.status, job.error, job.finished_at, job.updated_at = "failed", "submission_missing", now, now
                await session.commit()
                return None
            job.attempt_no += 1
            job.correlation_id = job.correlation_id or job.job_id
            job.status, job.started_at, job.updated_at = "running", now, now
            job.next_attempt_at = None
            session.add(AnalysisAttemptRecord(job_id=job_id, attempt_no=job.attempt_no,
                                               status="running", started_at=now))
            attempt_no, analyzer_id, payload, correlation_id = job.attempt_no, job.analyzer_id, submission.payload, job.correlation_id
            await session.commit()
        log_event(correlation_id=correlation_id or job_id, job_id=job_id, attempt_no=attempt_no, status="running")
        return attempt_no, analyzer_id, payload, correlation_id

    async def _run(self, job_id: str) -> None:
        claimed = None
        try:
            claimed = await self._claim(job_id)
            if claimed is None:
                return
            attempt_no, analyzer_id, payload, correlation_id = claimed
            submission = decode_submission(payload)
            task = asyncio.create_task(self.adapter(AnalysisRequest(analyzer_id, submission)))
            try:
                report = await asyncio.wait_for(asyncio.shield(task), timeout=self.timeout_seconds)
            except TimeoutError:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                raise
            except asyncio.CancelledError:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                raise
        except asyncio.CancelledError:
            # User cancellation has already committed; shutdown leaves the row
            # running so startup can record an interruption and retry it.
            raise
        except SQLAlchemyError as error:
            if claimed is None:
                # The claim commit may have succeeded; recover it from DB.
                raise
            code, transient = classify_error(error)
            await self._failure(job_id, attempt_no, code, transient)
            return
        except Exception as error:
            if claimed is None:
                raise
            code, transient = classify_error(error)
            await self._failure(job_id, attempt_no, code, transient)
            return
        try:
            await self._success(job_id, attempt_no, report)
        except (SQLAlchemyError, OSError):
            # Connection may be lost before or after commit: inspect afresh.
            await self._reconcile(job_id, attempt_no)

    async def _success(self, job_id: str, attempt_no: int, report: Any) -> None:
        now = self.clock()
        async with self.sessions() as session:
            job = await session.scalar(select(AnalysisJob).where(AnalysisJob.job_id == job_id).with_for_update())
            if job is None or job.status != "running" or job.attempt_no != attempt_no:
                return
            existing = await session.scalar(select(AnalysisReportRecord).where(AnalysisReportRecord.job_id == job_id))
            if existing is None:
                session.add(AnalysisReportRecord(job_id=job_id, analyzer_id=report.analyzer_id,
                    analyzer_version=report.analyzer_version, score=report.score,
                    rubric_feedback=report.rubric_feedback, report_json=report_payload(report)))
            with session.no_autoflush:
                attempt = await session.scalar(select(AnalysisAttemptRecord).where(
                    AnalysisAttemptRecord.job_id == job_id, AnalysisAttemptRecord.attempt_no == attempt_no))
            if attempt is not None and attempt.status == "running":
                attempt.status, attempt.finished_at, attempt.analyzer_version = "succeeded", now, report.analyzer_version
                attempt.duration_ms = duration_ms(attempt.started_at, now)
            job.status, job.error, job.finished_at, job.updated_at = "succeeded", None, now, now
            await session.commit()
        log_event(correlation_id=job.correlation_id, job_id=job_id, attempt_no=attempt_no,
                  status="succeeded", elapsed=duration_ms(attempt.started_at, now) if attempt else None,
                  analyzer_version=report.analyzer_version)

    async def _failure(self, job_id: str, attempt_no: int, code: str, transient: bool) -> None:
        now = self.clock()
        async with self.sessions() as session:
            job = await session.scalar(select(AnalysisJob).where(AnalysisJob.job_id == job_id).with_for_update())
            if job is None or job.status != "running" or job.attempt_no != attempt_no:
                return
            attempt = await session.scalar(select(AnalysisAttemptRecord).where(
                AnalysisAttemptRecord.job_id == job_id, AnalysisAttemptRecord.attempt_no == attempt_no))
            elapsed = None
            if attempt is not None and attempt.status == "running":
                attempt.status, attempt.error_code, attempt.finished_at = "failed", code, now
                attempt.duration_ms = elapsed = duration_ms(attempt.started_at, now)
            job.error, job.updated_at = code, now
            if transient and attempt_no < job.max_attempts:
                delay = self.backoff_seconds * 2 ** (attempt_no - 1) * (1 + self.random_fn())
                job.status, job.next_attempt_at = "queued", now + timedelta(seconds=delay)
            else:
                job.status = "timed_out" if code == "analysis_timeout" else "failed"
                job.finished_at = now
            await session.commit()
        log_event(correlation_id=job.correlation_id, job_id=job_id, attempt_no=attempt_no,
                  status=job.status, elapsed=elapsed, error_code=code)

    async def _reconcile(self, job_id: str, attempt_no: int) -> None:
        async with self.sessions() as session:
            job = await session.get(AnalysisJob, job_id)
            if job is None or job.status != "running" or job.attempt_no != attempt_no:
                return
        await self._failure(job_id, attempt_no, "persistence_unavailable", True)

    async def cancel(self, job_id: str) -> bool:
        cancelled = await self._cancel_record(job_id)
        task = self._tasks.get(job_id)
        if cancelled and task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        self._wake.set()
        return cancelled

    async def _cancel_record(self, job_id: str) -> bool:
        now = self.clock()
        async with self.sessions() as session:
            job = await session.scalar(select(AnalysisJob).where(AnalysisJob.job_id == job_id).with_for_update())
            if job is None or job.status not in {"queued", "running"}:
                return False
            attempt = await session.scalar(select(AnalysisAttemptRecord).where(
                AnalysisAttemptRecord.job_id == job_id, AnalysisAttemptRecord.attempt_no == job.attempt_no))
            if attempt is not None and attempt.status == "running":
                attempt.status, attempt.finished_at, attempt.error_code = "cancelled", now, "user_cancelled"
                attempt.duration_ms = duration_ms(attempt.started_at, now)
            job.status, job.finished_at, job.updated_at = "cancelled", now, now
            await session.commit()
        return True

    async def shutdown(self, *, cancel_pending: bool = False) -> None:
        self.ready = False
        self._closed = True
        self._wake.set()
        if self._loop_task:
            await self._loop_task
        tasks = tuple(self._tasks.values())
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
