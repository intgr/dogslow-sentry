from collections.abc import Callable
from functools import partial
import logging
import threading
import time
from typing import Any, Optional, TypeVar

_T = TypeVar("_T")


class TimerTask:
    def __init__(self, callable_: Callable[..., Any], *args: Any, **kwargs: Any) -> None:
        self._callable = partial(callable_, *args, **kwargs)
        self._finished = False

    def is_finished(self) -> bool:
        return self._finished

    def run(self) -> None:
        try:
            self._callable()
        except:
            logging.exception("TimerTask failed")
        finally:
            self._finished = True


class Timer(threading.Thread):
    """
    An alternative to threading.Timer. Where threading.Timer spawns a
    dedicated thread for each job, this class uses a single, long-lived thread
    to process multiple jobs.

    Jobs are scheduled with a delay value in seconds.
    """

    def __init__(
        self,
        group: Optional[str] = None,
        target: Optional[Callable[..., Any]] = None,
        name: Optional[str] = None,
        args: tuple[Any, ...] = (),
        kwargs: Optional[dict[str, Any]] = None,
        verbose: Optional[Any] = None,
    ) -> None:
        # threading.Thread types the deprecated `group` parameter as None;
        # this class historically accepted and forwarded it unchanged.
        super().__init__(group, target, name, args, kwargs)  # type: ignore[arg-type]

        self.lock = threading.Condition()
        self._jobs: list[tuple[TimerTask, float]] = []
        self.die = False

    def run_later(
        self,
        callable_: Callable[..., _T],
        timeout: float,
        *args: Any,
        **kwargs: Any,
    ) -> TimerTask:
        """
        Schedules the specified callable for delayed execution.

        Returns a TimerTask instance that can be used to cancel pending
        execution.
        """

        self.lock.acquire()
        try:
            if self.die:
                raise RuntimeError(
                    "This timer has been shut down and " "does not accept new jobs."
                )

            job = TimerTask(callable_, *args, **kwargs)
            self._jobs.append((job, time.time() + timeout))
            self._jobs.sort(key=lambda job: job[1])  # sort on time
            self.lock.notify()

            return job
        finally:
            self.lock.release()

    def cancel(self, timer_task: TimerTask) -> None:
        self.lock.acquire()
        try:
            self._jobs = [job for job in self._jobs if job[0] is not timer_task]
            self.lock.notify()
        finally:
            self.lock.release()

    def shutdown(self, cancel_jobs: bool = False) -> None:
        self.lock.acquire()
        try:
            self.die = True
            if cancel_jobs:
                # NB! pre-existing bug: assigns `self.jobs` (no underscore)
                # instead of clearing `self._jobs`; kept as-is to avoid a
                # behavior change in this PR.
                self.jobs: list[Any] = []
            self.lock.notify()
        finally:
            self.lock.release()

    def _get_sleep_time(self) -> float:
        if not self._jobs:
            return 0
        else:
            job, scheduled_at = self._jobs[0]
            return scheduled_at - time.time()

    def run(self) -> None:
        while True:
            self.lock.acquire()
            job = None
            try:
                if not self._jobs:
                    if self.die:
                        break
                    else:
                        self.lock.wait()
                elif self._get_sleep_time() > 0:
                    self.lock.wait(self._get_sleep_time())
                else:
                    job, timeout = self._jobs.pop(0)
            finally:
                self.lock.release()

            if job:
                # invoke the task without holding the lock
                job.run()
