import asyncio

import pytest
from sqlalchemy import select

from lab3_backend.durable import TransientAnalysisError, classify_error
from lab3_backend.models import AnalysisAttemptRecord
from test_lab4_reliability import add_job, db, dispatcher, report, wait_status


def test_timeout_and_unexpected_errors_have_explicit_classification():
    assert classify_error(TimeoutError()) == ("analysis_timeout", True)
    assert classify_error(TransientAnalysisError()) == ("dependency_unavailable", True)
    assert classify_error(RuntimeError("sensitive")) == ("analysis_error", False)


@pytest.mark.asyncio
async def test_timeout_is_retried_after_old_task_drains(db):
    await add_job(db, maximum=2)
    active = 0
    peak = 0
    calls = 0
    async def adapter(_):
        nonlocal active, peak, calls
        active += 1
        peak = max(peak, active)
        calls += 1
        try:
            await asyncio.Event().wait()
        finally:
            # Model a synchronous adapter that needs time to drain.
            await asyncio.sleep(0.01)
            active -= 1
    runner = dispatcher(db, adapter, max_workers=1, timeout_seconds=0.02)
    await runner.start()
    try:
        job = await wait_status(db, "j1", {"timed_out"})
        assert (job.attempt_no, calls, peak) == (2, 2, 1)
        async with db() as session:
            attempts = list(await session.scalars(select(AnalysisAttemptRecord).order_by(AnalysisAttemptRecord.attempt_no)))
            assert [a.error_code for a in attempts] == ["analysis_timeout", "analysis_timeout"]
    finally:
        await runner.shutdown()
