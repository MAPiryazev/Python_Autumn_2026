"""Application services for durable submission intake and analysis jobs."""
from __future__ import annotations

import hashlib
import json
import uuid
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from lab1_backend.domain import AnalysisReport, Submission
from lab1_backend.intake import SubmissionPayload, submission_from_payload
from .models import AnalysisJob, AnalysisReportRecord, SubmissionRecord


def _hash(payload: Any) -> str:
    return hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()


def submission_payload(submission: Submission) -> dict[str, Any]:
    return {
        "submission_id": submission.submission_id,
        "assignment_id": submission.assignment_id,
        "student_id": submission.student_id,
        "submitted_at": submission.submitted_at.isoformat(),
        "text_answer": submission.text_answer,
        "code": submission.code,
        "language": submission.language,
        "ai_declaration": {"used": submission.ai_declaration.used, "details": submission.ai_declaration.details},
    }


def report_payload(report: AnalysisReport) -> dict[str, Any]:
    return {
        "analyzer_id": report.analyzer_id,
        "analyzer_version": report.analyzer_version,
        "score": report.score,
        "rubric_feedback": report.rubric_feedback,
        "similarity": report.similarity,
        "evidence": [{"source": e.source, "line_start": e.line_start, "line_end": e.line_end, "excerpt": e.excerpt} for e in report.evidence],
        "metadata": dict(report.metadata),
    }


async def accept_submission(session: AsyncSession, payload: SubmissionPayload) -> tuple[Submission, str]:
    submission = submission_from_payload(payload)
    existing = await session.get(SubmissionRecord, submission.submission_id)
    if existing:
        if existing.content_hash == submission.content_hash:
            return submission, "duplicate"
        raise ValueError("submission_id already exists with different content")
    session.add(SubmissionRecord(
        submission_id=submission.submission_id, assignment_id=submission.assignment_id,
        student_id=submission.student_id, submitted_at=submission.submitted_at,
        payload=submission_payload(submission), content_hash=submission.content_hash,
    ))
    try:
        await session.commit()
    except IntegrityError:
        await session.rollback()
        existing = await session.get(SubmissionRecord, submission.submission_id)
        if existing and existing.content_hash == submission.content_hash:
            return submission, "duplicate"
        raise ValueError("submission_id conflicts with an existing record")
    return submission, "accepted"


async def find_idempotent_job(session: AsyncSession, *, submission_id: str, analyzer_id: str,
                              owner_id: str, idempotency_key: str | None,
                              config: dict[str, Any] | None = None) -> AnalysisJob | None:
    if idempotency_key is None:
        return None
    record = await session.get(SubmissionRecord, submission_id)
    request_hash = _hash({"submission_hash": record.content_hash, "analyzer_id": analyzer_id,
                          "config_hash": _hash({} if config is None else config)})
    existing = await session.scalar(select(AnalysisJob).where(
        AnalysisJob.owner_id == owner_id, AnalysisJob.idempotency_key == idempotency_key
    ))
    if existing and existing.request_hash != request_hash:
        raise ValueError("idempotency key was already used for a different request")
    return existing


async def create_job(session: AsyncSession, *, submission_id: str, analyzer_id: str,
                     owner_id: str, idempotency_key: str | None,
                     config: dict[str, Any] | None = None,
                     job_id: str | None = None, correlation_id: str | None = None,
                     max_attempts: int = 3) -> tuple[AnalysisJob, bool]:
    record = await session.get(SubmissionRecord, submission_id)
    if record is None:
        raise LookupError("submission not found")
    config_hash = _hash({} if config is None else config)
    submission_hash = record.content_hash
    request_hash = _hash({"submission_hash": submission_hash, "analyzer_id": analyzer_id,
                          "config_hash": config_hash})
    existing = await find_idempotent_job(session, submission_id=submission_id,
        analyzer_id=analyzer_id, owner_id=owner_id, idempotency_key=idempotency_key, config=config)
    if existing:
        return existing, False
    now = datetime.now(timezone.utc)
    job = AnalysisJob(job_id=job_id or str(uuid.uuid4()), owner_id=owner_id,
                      idempotency_key=idempotency_key, request_hash=request_hash,
                      config_hash=config_hash, submission_hash=submission_hash,
                      attempt_no=0, submission_id=submission_id, analyzer_id=analyzer_id,
                      status="queued", created_at=now, updated_at=now,
                      correlation_id=correlation_id or str(uuid.uuid4()), max_attempts=max_attempts)
    session.add(job)
    try:
        await session.commit()
    except IntegrityError:
        await session.rollback()
        existing = await session.scalar(select(AnalysisJob).where(
            AnalysisJob.owner_id == owner_id, AnalysisJob.idempotency_key == idempotency_key
        )) if idempotency_key is not None else None
        if existing:
            if existing.request_hash == request_hash:
                return existing, False
            raise ValueError("idempotency key was already used for a different request")
        raise
    await session.refresh(job)
    return job, True


async def set_job_status(session: AsyncSession, job_id: str, status: str, *, error: str | None = None) -> None:
    job = await session.scalar(select(AnalysisJob).where(AnalysisJob.job_id == job_id).with_for_update())
    if job and job.status not in {"succeeded", "failed", "cancelled", "timed_out"}:
        job.status = status
        job.error = error
        job.updated_at = datetime.now(timezone.utc)
        if status in {"succeeded", "failed", "cancelled", "timed_out"}:
            job.finished_at = job.updated_at
        await session.commit()


async def store_report(session: AsyncSession, job_id: str, report: AnalysisReport) -> None:
    """Persist report and succeeded status as one idempotent transaction."""
    job = await session.scalar(select(AnalysisJob).where(AnalysisJob.job_id == job_id).with_for_update())
    if job is None:
        raise LookupError("job not found")
    existing = await session.scalar(select(AnalysisReportRecord).where(AnalysisReportRecord.job_id == job_id))
    if job.status not in {"running", "succeeded"}:
        return
    if existing is None:
        payload = report_payload(report)
        session.add(AnalysisReportRecord(job_id=job_id, analyzer_id=report.analyzer_id,
            analyzer_version=report.analyzer_version, score=report.score,
            rubric_feedback=report.rubric_feedback, report_json=payload))
    job.status = "succeeded"
    job.error = None
    job.finished_at = datetime.now(timezone.utc)
    job.updated_at = job.finished_at
    await session.commit()


def decode_submission(payload: dict[str, Any]) -> Submission:
    return submission_from_payload(SubmissionPayload.model_validate(payload))
