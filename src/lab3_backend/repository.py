"""SQLAlchemy adapter implementing the executor JobRepository hooks."""
from __future__ import annotations
from typing import Any
from sqlalchemy import select
from datetime import datetime, timezone
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from lab1_backend.domain import AnalysisReport
from .executor import AnalysisJob, JobStatus
from .models import AnalysisJob as JobRecord, AnalysisReportRecord


class SQLAlchemyJobRepository:
    def __init__(self, sessions: async_sessionmaker[AsyncSession]) -> None:
        self.sessions = sessions

    async def save_job(self, job: AnalysisJob) -> None:
        async with self.sessions() as session:
            record = await session.scalar(select(JobRecord).where(JobRecord.job_id == job.job_id).with_for_update())
            if record is None:
                # Normally API jobs are created durably before scheduling. This path
                # supports executor use without inventing invalid hash placeholders.
                raise LookupError(f"durable job does not exist: {job.job_id}")
            if record.status == "cancelled" and job.status == JobStatus.QUEUED:
                job.status = JobStatus.CANCELLED
                job.finished_at = record.finished_at
            if job.status != JobStatus.SUCCEEDED:
                record.status = job.status.value
            record.updated_at, record.error = job.updated_at, job.error
            record.attempt_no = job.attempt
            record.started_at = job.started_at
            record.finished_at = job.finished_at
            await session.commit()

    async def get_job(self, job_id: str) -> Any:
        async with self.sessions() as session:
            record = await session.get(JobRecord, job_id)
            return record

    async def save_report(self, job_id: str, report: AnalysisReport) -> None:
        """The API owns atomic report persistence and terminal transition."""
        return None
