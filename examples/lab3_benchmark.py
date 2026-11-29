"""Deterministic standalone benchmark for Lab 3 sequential vs concurrent work.

Examples:
  python examples/lab3_benchmark.py --mode io --jobs 20 --concurrency 4
  python examples/lab3_benchmark.py --mode cpu --jobs 20 --concurrency 4

IO uses asyncio + semaphore and a fixed async delay (or ThreadPoolExecutor via
--parallel-model thread); CPU uses ProcessPoolExecutor. The sequential baseline
runs the exact same deterministic job inputs, adapter, and failure policy. This
is a microbenchmark of execution models, independent of the evolving app API.
"""
from __future__ import annotations

import argparse
import asyncio
import concurrent.futures
import hashlib
import json
import os
import time
from dataclasses import asdict, dataclass
from typing import Callable


@dataclass(frozen=True)
class Workload:
    job_id: int
    payload: int
    should_fail: bool


@dataclass(frozen=True)
class Measurement:
    wall_time_seconds: float
    throughput_jobs_per_second: float
    failures: int
    succeeded: int
    jobs: int


def make_workload(jobs: int, seed: int) -> list[Workload]:
    """Build a reproducible workload; a stable 1-in-10 of jobs fails."""
    result = []
    for job_id in range(jobs):
        digest = hashlib.sha256(f"{seed}:{job_id}".encode()).digest()
        result.append(Workload(job_id, int.from_bytes(digest[:4], "big"), digest[4] % 10 == 0))
    return result


def cpu_task(work: Workload, iterations: int) -> int:
    """CPU-bound deterministic hashing adapter with a deterministic failure."""
    if work.should_fail:
        raise ValueError(f"synthetic failure for job {work.job_id}")
    value = work.payload.to_bytes(4, "big")
    for _ in range(iterations):
        value = hashlib.sha256(value).digest()
    return value[0]


def io_task_sync(work: Workload, delay_seconds: float) -> int:
    """Blocking I/O stand-in for thread-pool measurement."""
    time.sleep(delay_seconds)
    if work.should_fail:
        raise ValueError(f"synthetic failure for job {work.job_id}")
    return work.payload


async def io_task_async(work: Workload, delay_seconds: float) -> int:
    """Non-blocking I/O stand-in for asyncio/semaphore measurement."""
    await asyncio.sleep(delay_seconds)
    if work.should_fail:
        raise ValueError(f"synthetic failure for job {work.job_id}")
    return work.payload


def measure_sync(workload: list[Workload], task: Callable[[Workload], int]) -> Measurement:
    start = time.perf_counter()
    failures = 0
    for work in workload:
        try:
            task(work)
        except Exception:
            failures += 1
    return _measurement(len(workload), failures, time.perf_counter() - start)


def _measurement(jobs: int, failures: int, elapsed: float) -> Measurement:
    return Measurement(elapsed, jobs / elapsed if elapsed else 0.0, failures, jobs - failures, jobs)


async def measure_async(workload: list[Workload], delay_seconds: float, concurrency: int) -> Measurement:
    semaphore = asyncio.Semaphore(concurrency)
    async def run(work: Workload) -> bool:
        async with semaphore:
            try:
                await io_task_async(work, delay_seconds)
            except Exception:
                return False
            return True
    start = time.perf_counter()
    outcomes = await asyncio.gather(*(run(work) for work in workload))
    return _measurement(len(workload), outcomes.count(False), time.perf_counter() - start)


def measure_executor(workload: list[Workload], task: Callable[[Workload], int], executor: concurrent.futures.Executor, concurrency: int) -> Measurement:
    start = time.perf_counter()
    failures = 0
    # Bound submitted futures too, rather than buffering the entire input in the executor.
    iterator = iter(workload)
    pending: set[concurrent.futures.Future[int]] = set()
    for _ in range(min(concurrency, len(workload))):
        try:
            pending.add(executor.submit(task, next(iterator)))
        except StopIteration:
            break
    while pending:
        done, pending = concurrent.futures.wait(pending, return_when=concurrent.futures.FIRST_COMPLETED)
        for future in done:
            try:
                future.result()
            except Exception:
                failures += 1
            try:
                pending.add(executor.submit(task, next(iterator)))
            except StopIteration:
                pass
    return _measurement(len(workload), failures, time.perf_counter() - start)


def positive_int(value: str) -> int:
    parsed = int(value)
    if parsed <= 0:
        raise argparse.ArgumentTypeError("must be a positive integer")
    return parsed


def nonnegative_float(value: str) -> float:
    parsed = float(value)
    if parsed < 0:
        raise argparse.ArgumentTypeError("must be non-negative")
    return parsed


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Compare a sequential baseline with bounded concurrency on identical deterministic jobs.",
        epilog=("io + asyncio: asyncio tasks guarded by a semaphore, non-blocking fixed-delay I/O stand-in. "
                "io + thread: ThreadPoolExecutor for blocking fixed-delay I/O. "
                "cpu: ProcessPoolExecutor for deterministic CPU-bound SHA-256 work; this avoids the GIL. "
                "Sequential baseline always runs inline. Failures are collected and do not stop later jobs."),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--mode", choices=("io", "cpu"), default="io", help="Workload adapter: fixed-delay I/O or CPU hashing (default: io).")
    parser.add_argument("--parallel-model", choices=("asyncio", "thread"), default="asyncio", help="I/O concurrency model: asyncio/semaphore (default) or threads; CPU always uses processes.")
    parser.add_argument("--concurrency", type=positive_int, default=4, help="Maximum concurrent parallel jobs (default: 4).")
    parser.add_argument("--jobs", type=positive_int, default=20, help="Number of identical jobs in each run (default: 20).")
    parser.add_argument("--seed", type=int, default=20261129, help="Seed for stable job payloads and failure placement (default: 20261129).")
    parser.add_argument("--io-delay", type=nonnegative_float, default=0.05, help="Fixed simulated I/O delay per job in seconds (default: 0.05).")
    parser.add_argument("--cpu-iterations", type=positive_int, default=10000, help="SHA-256 rounds per successful CPU job (default: 10000).")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    workload = make_workload(args.jobs, args.seed)
    if args.mode == "io":
        delay = args.io_delay
        sequential = measure_sync(workload, lambda work: io_task_sync(work, delay))
        if args.parallel_model == "thread":
            with concurrent.futures.ThreadPoolExecutor(max_workers=args.concurrency) as pool:
                parallel = measure_executor(workload, lambda work: io_task_sync(work, delay), pool, args.concurrency)
            model = "ThreadPoolExecutor (blocking I/O)"
        else:
            parallel = asyncio.run(measure_async(workload, delay, args.concurrency))
            model = "asyncio + Semaphore (non-blocking I/O)"
        workload_description = {"kind": "fixed-delay I/O stand-in", "delay_seconds_per_job": delay}
    else:
        rounds = args.cpu_iterations
        sequential = measure_sync(workload, lambda work: cpu_task(work, rounds))
        with concurrent.futures.ProcessPoolExecutor(max_workers=args.concurrency) as pool:
            parallel = measure_executor(workload, cpu_task_with_iterations(rounds), pool, args.concurrency)
        model = "ProcessPoolExecutor (CPU-bound; avoids GIL)"
        workload_description = {"kind": "SHA-256 CPU-bound stand-in", "iterations_per_successful_job": rounds}

    output = {
        "workload": workload_description,
        "jobs": args.jobs,
        "seed": args.seed,
        "failure_policy": "collect-errors; all jobs attempted",
        "parallel_model": model,
        "concurrency": args.concurrency,
        "sequential": asdict(sequential),
        "parallel": asdict(parallel),
    }
    print(json.dumps(output, indent=2, ensure_ascii=False))
    return 0


def cpu_task_with_iterations(iterations: int) -> Callable[[Workload], int]:
    # Keep the worker top-level/picklable for ProcessPoolExecutor.
    return _CpuTask(iterations)


@dataclass(frozen=True)
class _CpuTask:
    iterations: int

    def __call__(self, work: Workload) -> int:
        return cpu_task(work, self.iterations)


if __name__ == "__main__":
    raise SystemExit(main())
