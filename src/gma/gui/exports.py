"""Toolkit-free periodic committed snapshots, independent of reviewed sources."""

from dataclasses import dataclass
from pathlib import Path
import threading
import time

from gma.models import positive


@dataclass
class RunExports:
    source: object
    session: object
    directory: Path
    interval_s: float
    due: float
    enabled: bool = True
    failed: bool = False
    final_done: bool = False
    last_watermark: int = 0
    serial: int = 0


class PeriodicExports:
    """One in-flight export; run metadata bounded by the source registry (8).

    Ticks do no filesystem work. An export captures the live source and its
    acknowledged cutoff before dispatch. Missed deadlines coalesce. Final stop
    exports include the last committed tail; failures pause that run for Retry.
    """
    def __init__(self, controller, clock=time.monotonic):
        self.controller, self.clock = controller, clock
        self.enabled = False
        self.directory = Path('data_exports')
        self.interval_s = 120.
        self._runs = {}
        self._inflight = None
        self._lock = threading.RLock()

    def configure(self, enabled, directory, interval_s=120):
        positive(interval_s, 'export interval')
        if interval_s < 1:
            raise ValueError('export interval must be at least 1 second')
        if enabled and not str(directory).strip():
            raise ValueError('choose an export folder')
        with self._lock:
            self.enabled, self.directory, self.interval_s = bool(enabled), Path(directory).expanduser(), interval_s
            if not enabled:
                for run in self._runs.values():
                    run.enabled = False
            elif self.controller.session is not None:
                source = self.controller.live_source
                previous = self._runs.get(source.source_id)
                if self.controller.active() or (previous and previous.failed):
                    self.run_started(source, self.controller.session)

    def run_started(self, source, session):
        with self._lock:
            if self.enabled:
                previous = self._runs.get(source.source_id)
                if previous:
                    previous.directory, previous.interval_s = self.directory, self.interval_s
                    previous.due = self.clock()+self.interval_s
                    previous.enabled, previous.failed = True, False
                else:
                    self._runs[source.source_id] = RunExports(source, session, self.directory,
                        self.interval_s, self.clock()+self.interval_s)

    def _settle(self):
        if self._inflight is not None:
            run, cutoff, final, future = self._inflight
            if not future.done():
                return False
            try:
                future.result()
            except Exception:
                run.failed = True
            else:
                run.last_watermark = cutoff
                run.final_done = final
            self._inflight = None
        return True

    def tick(self, *, finishing=False):
        with self._lock:
            if (self.controller._closing and not finishing) or self.controller._disposed:
                return
            if not self._settle():
                return
            now = self.clock()
            # Complete stopped runs first, including a previous run after New.
            runs = sorted(self._runs.values(), key=lambda run: not run.session.done())
            for run in runs:
                if not run.enabled or run.failed:
                    continue
                if run.final_done:
                    if run.session.view_state()[1] <= run.last_watermark:
                        continue
                    run.final_done = False  # Recovery acknowledged a new tail.
                final = run.session.done()
                if not final and now < run.due:
                    continue
                if run.session.effective_config is None or (final and not run.session.view_state()[-1]):
                    run.final_done = final
                    continue
                cutoff = self.controller.service.current_watermark(run.source)
                run.due = now+run.interval_s
                if cutoff == run.last_watermark:
                    run.final_done = final
                    continue
                run.serial += 1
                filename = (f'{run.session.run_id}_{run.serial:06d}_from_{run.last_watermark+1:09d}'
                            f'_through_{cutoff:09d}.csv')
                try:
                    future = self.controller.export(run.directory/filename, source=run.source,
                        watermark=cutoff, create_parent=True, operation_name='Auto export',
                        after_sequence=run.last_watermark)
                except Exception:
                    run.failed = True
                    raise
                self._inflight = (run, cutoff, final, future)
                break

    def finish(self):
        """Shutdown-worker only: finish pending work and final committed tails."""
        while True:
            self.tick(finishing=True)
            with self._lock:
                item = self._inflight
            if item is None:
                return
            try:
                item[-1].result()
            except Exception:
                pass  # Controller operation registry reports failures on close.

    def retry(self):
        with self._lock:
            for run in self._runs.values():
                if run.failed and run.enabled:
                    run.failed = False
                    run.due = self.clock()

    def pending(self, source):
        with self._lock:
            run = self._runs.get(source.source_id)
            return bool(run and run.enabled and not run.failed and
                        (not run.final_done or run.session.view_state()[1] > run.last_watermark))

    def release(self, source):
        with self._lock:
            self._runs.pop(source.source_id, None)

    def status(self):
        with self._lock:
            if any(run.enabled and run.failed for run in self._runs.values()):
                return 'Failed · retry available'
            if self._inflight:
                return 'Exporting'
            return 'Enabled' if self.enabled else 'Off'
