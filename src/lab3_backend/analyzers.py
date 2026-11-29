"""Adapters for the synchronous lab 1 analysis service."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class AnalysisRequest:
    analyzer_id: str
    submission: Any
    submission_source: Any = None


class SyncAnalysisAdapter:
    """Run AnalysisService.analyze in a thread without abandoning that thread.

    Cancellation waits for the synchronous call to return before propagating. Python
    cannot forcibly stop a running thread, so timeout and shutdown may take longer
    than their nominal deadline. The service and its sources must be thread-safe.
    """

    def __init__(self, service: Any) -> None:
        self.service = service

    async def __call__(self, request: AnalysisRequest) -> Any:
        task = asyncio.create_task(asyncio.to_thread(
            self.service.analyze, request.analyzer_id, request.submission,
            request.submission_source,
        ))
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            # Repeated cancellation must not detach the underlying thread either.
            while not task.done():
                try:
                    await asyncio.shield(task)
                except asyncio.CancelledError:
                    continue
                except Exception:
                    break
            if not task.cancelled():
                task.exception()  # retrieve any exception after cancellation
            raise
