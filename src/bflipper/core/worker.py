"""A single background thread that runs jobs one at a time, in order.

The Flipper firmware aborts a running multi-part upload when any other storage request
arrives in the same session (critic F1), so every device job goes through one
:class:`OrderedWorker`. Urgent jobs (button presses, cancel, unlock) run before normal jobs
that are still waiting, but never interrupt the job that is running.
"""

from __future__ import annotations

import itertools
import logging
import queue
import threading
import time
from collections.abc import Callable
from typing import Any, Generic, TypeVar

from bflipper.flipper.errors import FlipperCancelled

__all__ = ["Job", "JobContext", "OrderedWorker", "ProgressFn"]

logger = logging.getLogger(__name__)

T = TypeVar("T")
ProgressFn = Callable[[int, int], None]
_FIRST, _URGENT, _NORMAL = 0, 1, 2


class JobContext:
    """Passed to every job: progress reporting and cancellation.

    The context is itself a ``progress(done, total)`` callable, so it can be handed straight to
    device calls that take a ``progress`` argument.
    """

    def __init__(self, cancel_event: threading.Event, progress: ProgressFn | None) -> None:
        self.cancel_event = cancel_event
        self._progress = progress

    def __call__(self, done: int, total: int) -> None:
        self.progress(done, total)

    @property
    def cancelled(self) -> bool:
        """``True`` once :meth:`Job.cancel` was called."""
        return self.cancel_event.is_set()

    def check_cancelled(self) -> None:
        """Raise :class:`FlipperCancelled` if the job was cancelled."""
        if self.cancel_event.is_set():
            raise FlipperCancelled("cancelled")

    def progress(self, done: int, total: int) -> None:
        """Report progress (for example bytes done and total bytes)."""
        if self._progress is not None:
            try:
                self._progress(done, total)
            except Exception:
                logger.exception("progress callback failed")


class Job(Generic[T]):
    """Handle of a submitted job: cancel it or wait for its result."""

    def __init__(
        self,
        fn: Callable[[JobContext], T],
        on_done: Callable[[T], None] | None,
        on_error: Callable[[BaseException], None] | None,
        on_progress: ProgressFn | None,
        on_left: Callable[[], None] | None = None,
    ) -> None:
        self.on_left = on_left
        self._fn = fn
        self._on_done = on_done
        self._on_error = on_error
        self._cancel = threading.Event()
        self._finished = threading.Event()
        self._start_lock = threading.Lock()
        self._started = False
        self._result: Any = None
        self._error: BaseException | None = None
        self.context = JobContext(self._cancel, on_progress)

    def cancel(self) -> None:
        """Ask the job to stop. A job that has not started yet will not run."""
        self._cancel.set()

    def withdraw(self) -> bool:
        """Take the job back if it has not started; ``True`` when it will not run.

        Unlike :meth:`cancel` this never touches a job that runs. It is for what the user wanted
        to happen now and no longer waits for, such as an infrared signal behind a long upload.
        """
        with self._start_lock:
            if self._started:
                return False
            self._cancel.set()
            return True

    @property
    def done(self) -> bool:
        """``True`` once the job finished (with a result or an error)."""
        return self._finished.is_set()

    def wait(self, timeout: float | None = None) -> T:
        """Block until the job finished and return its result or raise its error.

        Raises:
            TimeoutError: the job did not finish within ``timeout`` seconds.
        """
        if not self._finished.wait(timeout):
            raise TimeoutError("job still running")
        if self._error is not None:
            raise self._error
        return self._result

    def run(self) -> None:
        """Run the job on the current thread (the worker calls this)."""
        with self._start_lock:
            self._started = True
        try:
            if self._cancel.is_set():
                raise FlipperCancelled("cancelled")
            self._result = self._fn(self.context)
        except BaseException as exc:  # noqa: BLE001 - every failure goes to on_error
            self._error = exc
        self._finished.set()
        if self._error is None:
            self._notify(self._on_done, self._result)
        elif self._on_error is not None:
            self._notify(self._on_error, self._error)
        elif not isinstance(self._error, FlipperCancelled):
            logger.error("job failed", exc_info=self._error)
        del self  # the traceback of the error keeps this frame: without this the job would hold itself

    @staticmethod
    def _notify(callback: Callable[[Any], None] | None, value: Any) -> None:
        if callback is None:
            return
        try:
            callback(value)
        except Exception:
            logger.exception("job callback failed")


class OrderedWorker:
    """One daemon thread that runs :class:`Job` objects in submit order.

    Args:
        name: thread name (shows up in logs).
    """

    def __init__(self, name: str = "bflipper-worker") -> None:
        self._queue: queue.PriorityQueue[tuple[int, int, Job[Any] | None]] = queue.PriorityQueue()
        self._seq = itertools.count()
        self._stopped = False
        self._deadline = 0.0
        self._current_lock = threading.Lock()
        self._current: Job[Any] | None = None
        self._thread = threading.Thread(target=self._run, name=name, daemon=True)
        self._thread.start()

    def submit(
        self,
        fn: Callable[[JobContext], T],
        *,
        on_done: Callable[[T], None] | None = None,
        on_error: Callable[[BaseException], None] | None = None,
        on_progress: ProgressFn | None = None,
        on_left: Callable[[], None] | None = None,
        urgent: bool = False,
        first: bool = False,
    ) -> Job[T]:
        """Queue ``fn(context)``. Callbacks run on the worker thread.

        ``on_left()`` comes last, when the worker no longer holds the job, its functions and its
        result; a job that never reached the worker goes without. ``first`` puts it before every
        job that waits, the urgent ones too. After :meth:`stop` the job fails at once with
        :class:`FlipperCancelled`.
        """
        job: Job[T] = Job(fn, on_done, on_error, on_progress, on_left)
        if self._stopped:
            job.cancel()
            job.run()
            return job
        self._queue.put((_FIRST if first else _URGENT if urgent else _NORMAL, next(self._seq), job))
        return job

    def is_worker_thread(self) -> bool:
        """``True`` when called from the worker thread itself."""
        return threading.current_thread() is self._thread

    def cancel_running(self) -> None:
        """Cancel the job running right now, if any (jobs still waiting are not touched)."""
        with self._current_lock:
            job = self._current
        if job is not None:
            job.cancel()

    def stop(self, timeout: float = 5.0, *, wait: bool = True) -> None:
        """Run the jobs already queued, then end the thread; new jobs fail at once.

        Queued jobs still run, so stop jobs submitted while shutting down (end an emulation,
        release an infrared button, close the link) reach the Flipper. Jobs cancelled earlier are
        skipped as usual. Jobs that have not started ``timeout`` seconds after this call are
        cancelled; the running job is not interrupted (see :meth:`cancel_running`).

        With ``wait=False`` this returns at once; call :meth:`join` later.
        """
        if self._stopped:
            return
        self._deadline = time.monotonic() + timeout
        self._stopped = True
        self._queue.put((_NORMAL, next(self._seq), None))
        if wait and not self.is_worker_thread():
            self.join()

    def join(self, timeout: float | None = None) -> bool:
        """Wait for the thread to end after :meth:`stop`; ``True`` if it ended.

        ``timeout`` defaults to the time left until the stop deadline. If the thread is still in a
        job afterwards, the jobs that still wait fail with :class:`FlipperCancelled`.
        """
        if not self._stopped or self.is_worker_thread():
            return False
        if timeout is None:
            timeout = max(0.0, self._deadline - time.monotonic())
        self._thread.join(timeout)
        if not self._thread.is_alive():
            return True
        while True:  # the worker is stuck in a job: fail what still waits
            try:
                _, _, job = self._queue.get_nowait()
            except queue.Empty:
                break
            if job is not None:
                job.cancel()
                job.run()
        return False

    def _run(self) -> None:
        while True:
            _, _, job = self._queue.get()
            if job is None:
                return
            if self._stopped and time.monotonic() >= self._deadline:
                job.cancel()
            with self._current_lock:
                self._current = job
            try:
                job.run()
            finally:
                with self._current_lock:
                    self._current = None
            left = job.on_left
            del job  # it holds its result and what its functions refer to: not until the next job comes
            if left is not None:
                try:
                    left()
                except Exception:
                    logger.exception("job callback failed")
            del left
