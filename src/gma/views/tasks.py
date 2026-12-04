"""Bounded workers with one running and one replaceable pending job per key."""

from collections import OrderedDict
from concurrent.futures import CancelledError, Future
from dataclasses import dataclass
import threading


class Cancellation:
    def __init__(self):
        self._event = threading.Event()

    def cancel(self):
        self._event.set()

    def check(self):
        if self._event.is_set():
            raise CancelledError()


@dataclass
class Job:
    key: tuple
    work: object
    future: Future
    cancel: Cancellation


class CoalescingExecutor:
    def __init__(self, workers=2, capacity=64, name="gma-views"):
        self._condition = threading.Condition()
        self._pending = OrderedDict()
        self._active = {}
        self._closing = False
        self._capacity = capacity
        self.high_water = 0
        self._threads = [threading.Thread(target=self._worker, name=f"{name}-{i}") for i in range(workers)]
        for thread in self._threads:
            thread.start()

    def submit(self, key, work):
        old = None
        with self._condition:
            if self._closing:
                raise RuntimeError("worker service is closed")
            if key not in self._pending and len(self._pending) >= self._capacity:
                raise RuntimeError("pending operation limit reached")
            old = self._pending.pop(key, None)
            job = Job(key, work, Future(), Cancellation())
            self._pending[key] = job
            self.high_water = max(self.high_water, len(self._pending))
            self._condition.notify_all()
        if old:
            old.cancel.cancel()
            old.future.cancel()
        return job.future

    def cancel(self, predicate=lambda key: True):
        with self._condition:
            pending = [self._pending.pop(key) for key in list(self._pending) if predicate(key)]
            active = [job for key, job in self._active.items() if predicate(key)]
            self._condition.notify_all()
        for job in pending:
            job.cancel.cancel()
            job.future.cancel()
        for job in active:
            job.cancel.cancel()

    def busy(self):
        with self._condition:
            return len(self._pending), len(self._active)

    def has_jobs(self, predicate):
        with self._condition:
            return any(predicate(key) for key in (*self._pending, *self._active))

    def cancel_future(self, future):
        with self._condition:
            keys = {key for key, job in (*self._pending.items(), *self._active.items()) if job.future is future}
        self.cancel(lambda key: key in keys)

    def _worker(self):
        while True:
            with self._condition:
                while True:
                    keys = [key for key in self._pending if key not in self._active]
                    if keys:
                        job = self._pending.pop(keys[0])
                        self._active[job.key] = job
                        break
                    if self._closing and not self._pending:
                        return
                    self._condition.wait()
            try:
                if job.future.set_running_or_notify_cancel():
                    try:
                        job.cancel.check()
                        result = job.work(job.cancel)
                    except BaseException as error:
                        job.future.set_exception(error)
                    else:
                        job.future.set_result(result)
            finally:
                with self._condition:
                    self._active.pop(job.key, None)
                    self._condition.notify_all()

    def shutdown(self):
        with self._condition:
            self._closing = True
            self._condition.notify_all()
        self.cancel()
        for thread in self._threads:
            thread.join()
