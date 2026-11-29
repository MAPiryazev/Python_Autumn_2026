"""FastAPI endpoints for durable submission analysis jobs."""
from __future__ import annotations

import asyncio
import hmac
import os
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from typing import Any

from fastapi import Depends, FastAPI, Header, HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from lab1_backend.analysis import AIDeclarationAnalyzer, AnalysisService, JsonAssignmentSource, LengthAnalyzer, TemplateAnalyzer
from lab1_backend.intake import SubmissionPayload
from .database import SessionFactory, engine, get_session
from .executor import AnalysisJobService, AnalysisJob as RuntimeJob, JobStatus, QueueFull
from .repository import SQLAlchemyJobRepository
from .models import AnalysisJob, AnalysisReportRecord, SubmissionRecord
from .service import accept_submission, create_job, decode_submission, find_idempotent_job, set_job_status, store_report


def _build_service() -> AnalysisService:
    source = JsonAssignmentSource(os.getenv("ASSIGNMENTS_PATH", "examples/assignments.json"))
    analyzers = (LengthAnalyzer(), TemplateAnalyzer(), AIDeclarationAnalyzer())
    return AnalysisService({analyzer.analyzer_id: analyzer for analyzer in analyzers}, source)


class AnalysisRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    analyzer_id: str = Field(min_length=1, max_length=100)
    config: dict[str, Any] = Field(default_factory=dict)


@asynccontextmanager
async def lifespan(app: FastAPI):
    app.state.executor = AnalysisJobService(_build_service(), repository=SQLAlchemyJobRepository(SessionFactory),
        max_workers=int(os.getenv("ANALYSIS_WORKERS", "3")),
        max_queue=int(os.getenv("ANALYSIS_QUEUE", "16")),
        timeout_seconds=float(os.getenv("ANALYSIS_TIMEOUT_SECONDS", "30")))
    app.state.tasks = set()
    await recover_stale_jobs(app.state.executor)
    yield
    await app.state.executor.shutdown(cancel_pending=False)
    tasks = tuple(app.state.tasks)
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)
    await engine.dispose()


app = FastAPI(title="Lab 3 Analysis API", version="1.0.0", lifespan=lifespan)


def _tokens() -> dict[str, tuple[str, str]]:
    result: dict[str, tuple[str, str]] = {}
    for entry in os.getenv("API_TOKENS", "dev-token:student:student").split(","):
        parts = entry.strip().split(":")
        if len(parts) == 2 and all(parts):
            result[parts[0]] = (parts[1], "student")
        elif len(parts) == 3 and all(parts):
            result[parts[0]] = (parts[1], parts[2])
    return result


def current_user(authorization: str | None = Header(default=None)) -> tuple[str, str]:
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Unauthorized", headers={"WWW-Authenticate": "Bearer"})
    candidate = authorization[7:]
    for token, identity in _tokens().items():
        if hmac.compare_digest(candidate, token):
            return identity
    raise HTTPException(status_code=401, detail="Unauthorized", headers={"WWW-Authenticate": "Bearer"})


def _teacher_assignments() -> dict[str, set[str]]:
    result: dict[str, set[str]] = {}
    for entry in os.getenv("TEACHER_ASSIGNMENTS", "").split(","):
        teacher, separator, assignments = entry.partition(":")
        if separator and teacher and assignments:
            result[teacher] = {value for value in assignments.split("|") if value}
    return result


async def _can_access_submission(session: AsyncSession, submission_id: str,
                                 user: str, role: str) -> bool:
    record = await session.get(SubmissionRecord, submission_id)
    if record is None:
        return False
    if role == "teacher":
        return record.assignment_id in _teacher_assignments().get(user, set())
    return role == "student" and record.student_id == user


async def recover_stale_jobs(executor: AnalysisJobService | None = None,
                             *, stale_after_seconds: int | None = None) -> int:
    """Fail interrupted running work and reschedule every durable queued job."""
    cutoff = datetime.now(timezone.utc) - timedelta(seconds=stale_after_seconds or 0)
    async with SessionFactory() as session:
        rows = await session.execute(select(AnalysisJob).where(
            AnalysisJob.status == "running", AnalysisJob.updated_at < cutoff))
        interrupted = rows.scalars().all()
        for job in interrupted:
            job.status = "failed"
            job.error = "analysis interrupted by process restart"
            job.updated_at = datetime.now(timezone.utc)
            job.finished_at = job.updated_at
        queued_result = await session.execute(select(AnalysisJob).where(AnalysisJob.status == "queued")
                                               .order_by(AnalysisJob.created_at))
        queued = list(queued_result.scalars().all())
        await session.commit()
    if executor is not None:
        for job in queued:
            _schedule(job.job_id)
    return len(interrupted)


@app.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok"}


@app.post("/submissions", status_code=201)
async def submit(payload: SubmissionPayload, identity: tuple[str, str] = Depends(current_user),
                 session: AsyncSession = Depends(get_session)) -> dict[str, str]:
    user, role = identity
    if role != "student" or payload.student_id != user:
        raise HTTPException(status_code=404, detail="submission not found")
    try:
        submission, result = await accept_submission(session, payload)
    except ValueError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    return {"submission_id": submission.submission_id, "status": result}


async def _run_job(job_id: str, app_: FastAPI) -> None:
    try:
        async with SessionFactory() as session:
            record = await session.get(AnalysisJob, job_id)
            if record is None or record.status != "queued":
                await app_.state.executor.release_reservation(job_id)
                return
            submission_record = await session.get(SubmissionRecord, record.submission_id)
            if submission_record is None:
                await set_job_status(session, job_id, "failed", error="submission not found")
                return
            try:
                await app_.state.executor.reserve(job_id)
                runtime = await app_.state.executor.submit(record.analyzer_id,
                    decode_submission(submission_record.payload), owner_id=record.owner_id, job_id=job_id)
            except QueueFull:
                return
        while runtime.status in {JobStatus.QUEUED, JobStatus.RUNNING}:
            await asyncio.sleep(0.01)
        async with SessionFactory() as session:
            record = await session.get(AnalysisJob, job_id)
            if record is None:
                return
            if runtime.status == JobStatus.SUCCEEDED and runtime.report is not None:
                await store_report(session, job_id, runtime.report)
            elif runtime.status in {JobStatus.FAILED, JobStatus.TIMED_OUT}:
                await set_job_status(session, job_id, runtime.status.value, error=runtime.error)
            elif runtime.status == JobStatus.CANCELLED:
                await set_job_status(session, job_id, "cancelled")
    except asyncio.CancelledError:
        # Shutdown preserves queued/running durability for recovery; it is not user cancellation.
        raise
    except Exception as error:
        async with SessionFactory() as session:
            await set_job_status(session, job_id, "failed", error=str(error))


def _schedule(job_id: str) -> None:
    tasks = getattr(app.state, "tasks", set())
    if any(not task.done() and getattr(task, "job_id", None) == job_id for task in tasks):
        return
    task = asyncio.create_task(_run_job(job_id, app))
    task.job_id = job_id
    tasks.add(task)
    task.add_done_callback(tasks.discard)


@app.post("/submissions/{submission_id}/analysis", status_code=202)
async def submit_analysis(submission_id: str, body: AnalysisRequest,
                          identity: tuple[str, str] = Depends(current_user),
                          session: AsyncSession = Depends(get_session),
                          idempotency_key: str | None = Header(default=None, alias="Idempotency-Key")) -> dict[str, Any]:
    user, role = identity
    if idempotency_key is not None and (not idempotency_key.strip() or len(idempotency_key) > 200):
        raise HTTPException(status_code=422, detail="invalid Idempotency-Key")
    if not await _can_access_submission(session, submission_id, user, role):
        raise HTTPException(status_code=404, detail="submission not found")
    try:
        existing = await find_idempotent_job(session, submission_id=submission_id,
            analyzer_id=body.analyzer_id, owner_id=user, idempotency_key=idempotency_key,
            config=body.config)
    except ValueError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    if existing is not None:
        return {"job_id": existing.job_id, "status": existing.status, "created": False}
    job_id = str(uuid.uuid4())
    try:
        await app.state.executor.reserve(job_id)
    except QueueFull as error:
        raise HTTPException(status_code=429, detail="analysis queue is full",
                            headers={"Retry-After": "1"}) from error
    except RuntimeError as error:
        raise HTTPException(status_code=503, detail="analysis service unavailable") from error
    try:
        job, created = await create_job(session, submission_id=submission_id,
            analyzer_id=body.analyzer_id, owner_id=user, idempotency_key=idempotency_key,
            config=body.config, job_id=job_id)
    except ValueError as error:
        await app.state.executor.release_reservation(job_id)
        raise HTTPException(status_code=409, detail=str(error)) from error
    except BaseException:
        await app.state.executor.release_reservation(job_id)
        raise
    if created:
        _schedule(job.job_id)
    else:
        await app.state.executor.release_reservation(job_id)
    return {"job_id": job.job_id, "status": job.status, "created": created}


@app.get("/jobs/{job_id}")
async def get_job(job_id: str, identity: tuple[str, str] = Depends(current_user),
                  session: AsyncSession = Depends(get_session)) -> dict[str, Any]:
    user, role = identity
    job = await session.get(AnalysisJob, job_id)
    if job is None or not await _can_access_submission(session, job.submission_id, user, role):
        raise HTTPException(status_code=404, detail="job not found")
    report = await session.scalar(select(AnalysisReportRecord).where(AnalysisReportRecord.job_id == job_id))
    if job.status == "queued" and job_id not in {getattr(t, "job_id", None) for t in app.state.tasks}:
        _schedule(job_id)
    return {"job_id": job.job_id, "submission_id": job.submission_id,
        "analyzer_id": job.analyzer_id, "status": job.status, "error": job.error,
        "report": report.report_json if report else None}


@app.get("/submissions/{submission_id}/reports")
async def get_reports(submission_id: str, identity: tuple[str, str] = Depends(current_user),
                      session: AsyncSession = Depends(get_session)) -> dict[str, Any]:
    user, role = identity
    if not await _can_access_submission(session, submission_id, user, role):
        raise HTTPException(status_code=404, detail="submission not found")
    rows = await session.execute(select(AnalysisReportRecord, AnalysisJob)
        .join(AnalysisJob).where(AnalysisJob.submission_id == submission_id,
                                 AnalysisJob.status == "succeeded")
        .order_by(AnalysisJob.created_at))
    return {"submission_id": submission_id,
            "reports": [{"job_id": job.job_id, **report.report_json} for report, job in rows.all()]}


@app.post("/jobs/{job_id}/cancel", status_code=202)
async def cancel_job(job_id: str, identity: tuple[str, str] = Depends(current_user),
                     session: AsyncSession = Depends(get_session)) -> dict[str, str]:
    user, role = identity
    job = await session.get(AnalysisJob, job_id)
    if job is None or not await _can_access_submission(session, job.submission_id, user, role):
        raise HTTPException(status_code=404, detail="job not found")
    if job.status in {"queued", "running"}:
        cancelled = await app.state.executor.cancel(job_id)
        if cancelled or job.status == "queued":
            await set_job_status(session, job_id, "cancelled")
            await app.state.executor.release_reservation(job_id)
            job.status = "cancelled"
    return {"job_id": job_id, "status": job.status}
