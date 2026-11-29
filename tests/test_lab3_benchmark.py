from __future__ import annotations

import asyncio
import concurrent.futures
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "examples"))
import lab3_benchmark as benchmark


def test_workload_is_deterministic_and_failure_count_is_stable():
    first = benchmark.make_workload(20, 71)
    assert first == benchmark.make_workload(20, 71)
    assert first != benchmark.make_workload(20, 72)
    assert sum(work.should_fail for work in first) == sum(work.should_fail for work in benchmark.make_workload(20, 71))


def test_sequential_and_threaded_collect_same_job_failures():
    workload = benchmark.make_workload(15, 8)
    task = lambda work: benchmark.io_task_sync(work, 0)
    sequential = benchmark.measure_sync(workload, task)
    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
        parallel = benchmark.measure_executor(workload, task, pool, 3)
    assert sequential.jobs == parallel.jobs == len(workload)
    assert sequential.failures == parallel.failures == sum(work.should_fail for work in workload)


def test_async_model_collects_same_job_failures():
    workload = benchmark.make_workload(14, 9)
    result = asyncio.run(benchmark.measure_async(workload, 0, 2))
    assert result.jobs == len(workload)
    assert result.failures == sum(work.should_fail for work in workload)


def test_cli_validates_positive_counts():
    parser = benchmark.build_parser()
    with pytest.raises(SystemExit):
        parser.parse_args(["--jobs", "0"])
