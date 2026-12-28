"""The ordered job worker."""

from __future__ import annotations

import threading
import time
import weakref
from collections.abc import Iterator

import pytest

from bflipper.core.worker import JobContext, OrderedWorker
from bflipper.flipper.errors import FlipperCancelled


@pytest.fixture
def worker() -> Iterator[OrderedWorker]:
    w = OrderedWorker("test-worker")
    yield w
    w.stop()


def test_jobs_run_in_order_and_urgent_jumps_the_queue(worker: OrderedWorker) -> None:
    gate = threading.Event()
    order: list[str] = []
    worker.submit(lambda _ctx: gate.wait(5))
    jobs = [worker.submit(lambda _ctx, n=n: order.append(n)) for n in ("a", "b")]
    jobs.append(worker.submit(lambda _ctx: order.append("urgent"), urgent=True))
    gate.set()
    for job in jobs:
        job.wait(5)
    assert order == ["urgent", "a", "b"]


def test_result_error_and_progress(worker: OrderedWorker) -> None:
    progress: list[tuple[int, int]] = []
    done: list[int] = []

    def job(ctx: JobContext) -> int:
        ctx(1, 2)
        ctx.progress(2, 2)
        return 42

    assert worker.submit(job, on_done=done.append, on_progress=lambda d, t: progress.append((d, t))).wait(5) == 42
    assert progress == [(1, 2), (2, 2)]
    assert done == [42]
    errors: list[BaseException] = []
    failing = worker.submit(lambda _ctx: 1 / 0, on_error=errors.append)
    with pytest.raises(ZeroDivisionError):
        failing.wait(5)
    assert isinstance(errors[0], ZeroDivisionError)


def test_cancel_before_start_skips_the_job(worker: OrderedWorker) -> None:
    gate = threading.Event()
    ran: list[bool] = []
    worker.submit(lambda _ctx: gate.wait(5))
    job = worker.submit(lambda _ctx: ran.append(True))
    job.cancel()
    gate.set()
    with pytest.raises(FlipperCancelled):
        job.wait(5)
    assert ran == []


def test_withdraw_takes_back_only_a_job_that_has_not_started(worker: OrderedWorker) -> None:
    gate, started = threading.Event(), threading.Event()
    ran: list[bool] = []

    def running(ctx: JobContext) -> bool:
        started.set()
        gate.wait(5)
        return ctx.cancelled

    first = worker.submit(running)
    second = worker.submit(lambda _ctx: ran.append(True))
    assert started.wait(5)
    assert not first.withdraw()  # runs: it is not even asked to stop
    assert second.withdraw()
    gate.set()
    assert first.wait(5) is False
    with pytest.raises(FlipperCancelled):
        second.wait(5)
    assert ran == [] and not first.withdraw()


def test_cancel_while_running(worker: OrderedWorker) -> None:
    started = threading.Event()

    def loop(ctx: JobContext) -> None:
        started.set()
        while True:
            ctx.check_cancelled()
            ctx.cancel_event.wait(0.01)

    job = worker.submit(loop)
    started.wait(5)
    job.cancel()
    with pytest.raises(FlipperCancelled):
        job.wait(5)


def test_submit_after_stop_fails_fast() -> None:
    worker = OrderedWorker()
    worker.stop()
    with pytest.raises(FlipperCancelled):
        worker.submit(lambda _ctx: 1).wait(1)


def test_stop_runs_queued_jobs_before_ending() -> None:
    worker = OrderedWorker()
    gate = threading.Event()
    order: list[str] = []
    worker.submit(lambda _ctx: gate.wait(5))
    release = worker.submit(lambda _ctx: order.append("release"))
    stop = worker.submit(lambda _ctx: order.append("stop"), urgent=True)
    skipped = worker.submit(lambda _ctx: order.append("skipped"))
    skipped.cancel()
    threading.Timer(0.1, gate.set).start()
    worker.stop()
    assert order == ["stop", "release"]
    assert release.done and stop.done
    with pytest.raises(FlipperCancelled):
        skipped.wait(0)


def test_stop_cancels_jobs_still_waiting_after_the_timeout() -> None:
    worker = OrderedWorker()
    gate = threading.Event()
    ran: list[bool] = []
    worker.submit(lambda _ctx: gate.wait(5))
    late = worker.submit(lambda _ctx: ran.append(True))
    worker.stop(timeout=0.1)
    gate.set()
    with pytest.raises(FlipperCancelled):
        late.wait(1)
    assert ran == []


def test_cancel_running_cancels_only_the_running_job() -> None:
    worker = OrderedWorker()
    started = threading.Event()

    def running(ctx: JobContext) -> None:
        started.set()
        ctx.cancel_event.wait(5)
        ctx.check_cancelled()

    first = worker.submit(running)
    second = worker.submit(lambda _ctx: "ran")
    assert started.wait(5)
    worker.cancel_running()
    with pytest.raises(FlipperCancelled):
        first.wait(5)
    assert second.wait(5) == "ran"
    worker.stop()


def test_stop_without_wait_returns_at_once_and_join_waits() -> None:
    worker = OrderedWorker()
    gate = threading.Event()
    worker.submit(lambda _ctx: gate.wait(5))
    queued = worker.submit(lambda _ctx: "ran")
    begin = time.monotonic()
    worker.stop(wait=False)
    assert time.monotonic() - begin < 0.5
    assert not queued.done
    gate.set()
    assert worker.join(5)
    assert queued.wait(0) == "ran"


def test_join_gives_up_at_the_timeout_and_fails_waiting_jobs() -> None:
    worker = OrderedWorker()
    gate = threading.Event()
    worker.submit(lambda _ctx: gate.wait(5))
    queued = worker.submit(lambda _ctx: "ran")
    worker.stop(wait=False)
    assert not worker.join(0.05)
    with pytest.raises(FlipperCancelled):
        queued.wait(0)
    gate.set()


def test_a_finished_job_is_let_go_at_once() -> None:
    """Not only when the next job comes: it holds its result, and what its functions refer to."""

    class Data:
        pass

    worker = OrderedWorker()
    left = threading.Event()
    seen: list[object] = []
    data = Data()
    alive = weakref.ref(data)
    worker.submit(lambda _ctx, data=data: data, on_left=lambda: (seen.append(alive()), left.set()))
    del data
    assert left.wait(10)
    assert seen == [None]
    worker.stop()
