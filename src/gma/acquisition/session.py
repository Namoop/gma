"""Single-owner acquisition with a bounded, loss-accounted processing pipeline."""

from concurrent.futures import Future
from collections import deque
from contextlib import closing
from dataclasses import dataclass
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
import math
from pathlib import Path
import queue
import threading
import time
from uuid import uuid4

import numpy as np

from gma.analysis.pipeline import Analyzer, waveform_preview
from gma.analysis.statistics import Statistics
from gma.devices.interface import Device
from gma.errors import CaptureCancelled, EndOfStream, PipelineOverload
from gma.models import Event, RunConfig, RunState, SessionStatus, Snapshot
from gma.storage.csv import export_csv
from gma.storage.run_store import RunStore
from gma.storage.recording import open_recording
from gma.storage import recovery


@dataclass(frozen=True)
class PendingCapture:
    sequence: int
    elapsed_time_s: float
    host_received_utc: str
    timestamp_source: str
    samples: np.ndarray


class Session:
    """One run, one device owner. A new run requires a new Session and device.

    A failed storage operation leaves bounded in-memory recovery captures until
    the Session is released. They are exposed explicitly, never silently cleared.
    No guarantee of their survival across process termination is made.
    """

    def __init__(self, config: RunConfig, device: Device, destination: str | Path, *,
                 clock=time.monotonic, store_factory=RunStore):
        self.config, self.device = config, device
        self.destination = Path(destination)
        self.run_id = str(uuid4())
        self._clock, self._store_factory = clock, store_factory
        self._lock = threading.RLock()
        self._state = RunState.CREATED
        self._cancel = threading.Event()
        self._acquisition_done = threading.Event()
        self._processor_failed = threading.Event()
        self._storage_ready = threading.Event()
        self._started: Future = Future()
        self._finished: Future = Future()
        # Effective settings can change the sample count; resize after configure.
        self._queue = None
        self._received = self._processed = self._committed = 0
        self._accepted = self._rejected = self._high_water = 0
        self._errors: list[str] = []
        self._pending: list[PendingCapture] = []
        self._stats = Statistics(config)
        self._preview: tuple[float, ...] = ()
        self._preview_indices: tuple[int, ...] = ()
        self._preview_sequence = 0
        self._effective = None
        self._origin = self._end = None
        self._recovery_operation = None
        self._recovery_lock = threading.Lock()
        self._commit_sequence = 0
        self._latest_frame = None
        self._recent_frames = deque()
        self._recent_frame_bytes = 0
        self._discarded = 0

    @property
    def effective_config(self):
        with self._lock:
            return self._effective

    def status(self) -> SessionStatus:
        with self._lock:
            return SessionStatus(self.run_id, self._state, self._received,
                                 self._processed, self._committed, self._accepted,
                                 self._rejected, len(self._pending), self._high_water,
                                 tuple(self._errors))

    def _error(self, error: BaseException) -> None:
        with self._lock:
            self._errors.append(f"{type(error).__name__}: {error}")
        if isinstance(error, BaseExceptionGroup):
            for nested in error.exceptions:
                self._error(nested)
        self._cancel.set()

    def start(self) -> Future:
        with self._lock:
            if self._state != RunState.CREATED:
                raise RuntimeError("a Session can only be started once")
            self._started.set_running_or_notify_cancel()
            self._finished.set_running_or_notify_cancel()
            self._state = RunState.STARTING
            self._owner = threading.Thread(target=self._run, name=f"gma-acquire-{self.run_id}")
            self._owner.start()
        return self._started

    def request_stop(self) -> Future:
        with self._lock:
            if self._state == RunState.CREATED:
                raise RuntimeError("session has not been started")
            self._cancel.set()
            if self._state == RunState.RUNNING:
                self._state = RunState.STOPPING
        return self._finished

    def done(self) -> bool:
        """True only after final metadata, cleanup, and owner-thread termination."""
        return self._finished.done() and not self._owner.is_alive()

    def wait(self, timeout: float | None = None) -> SessionStatus:
        with self._lock:
            if self._state == RunState.CREATED:
                raise RuntimeError("session has not been started")
        deadline = None if timeout is None else time.monotonic() + timeout
        self._finished.result(timeout)
        # _finished is set at the end of _run; join guarantees owner termination.
        self._owner.join(None if deadline is None else max(0, deadline - time.monotonic()))
        if self._owner.is_alive():
            raise TimeoutError("acquisition owner has not exited")
        return self.status()

    def _elapsed(self) -> float:
        if self._origin is None:
            return 0.0
        return max(0.0, (self._end if self._end is not None else self._clock()) - self._origin)

    def snapshot(self) -> Snapshot:
        with self._lock:
            elapsed = self._elapsed()
            base = Snapshot(self.status(), elapsed, self.config.histogram_edges_v,
                            tuple(map(int, self._stats.counts)), self._stats.underflow,
                            self._stats.overflow, self._stats.rate_snapshot(elapsed),
                            self._preview, self._preview_indices,
                            None if self._effective is None else 1 / self._effective.sample_rate_hz,
                            None if self._effective is None else self._effective.buffer_samples)
            frame = self._latest_frame
            cached_sequence = self._preview_sequence
        if frame is not None and frame[0].sequence != cached_sequence:
            values, indices = waveform_preview(frame[0].samples, self.config.preview_samples)
            with self._lock:
                if self._latest_frame is frame:
                    self._preview, self._preview_indices = values, indices
                    self._preview_sequence = frame[0].sequence
            from dataclasses import replace
            return replace(base, waveform_v=values, waveform_sample_indices=indices)
        return base

    def view_state(self):
        """Atomic view watermark, run clock, and latest immutable analysis frame.

        This is a constant-size reference snapshot, with no database I/O or
        waveform copying under the lock. View workers reduce the read-only arrays.
        """
        with self._lock:
            return (self.status(), self._commit_sequence, self._elapsed(), self._effective,
                    self._latest_frame, getattr(self, "_recording_created", False))

    def recovery_captures(self) -> tuple[PendingCapture, ...]:
        if not self._finished.done():
            raise RuntimeError("recovery is available after session completion")
        with self._lock:
            # Independent arrays prevent callers from mutating recovery state.
            return tuple(PendingCapture(p.sequence, p.elapsed_time_s, p.host_received_utc,
                                        p.timestamp_source, p.samples.copy()) for p in
                         sorted(self._pending, key=lambda item: item.sequence))

    def preview_frames(self, through_sequence):
        """Read-only recent analysis frames; at most 16 and 16 MiB of arrays.

        References share the analysis arrays; no reduction or copying occurs on
        the capture path. This display history is independent of raw retention.
        """
        with self._lock:
            return tuple(frame for frame, _ in self._recent_frames if frame[0].sequence <= through_sequence)

    def _remember_frame(self, capture, processed, flags):
        """Caller holds _lock; retain references within fixed display bounds."""
        self._latest_frame = (capture, processed, flags)
        size = capture.samples.nbytes + (0 if processed is None else processed.nbytes)
        self._recent_frames.append((self._latest_frame, size))
        self._recent_frame_bytes += size
        while len(self._recent_frames) > 16 or self._recent_frame_bytes > 16*1024*1024:
            _, retired_size = self._recent_frames.popleft()
            self._recent_frame_bytes -= retired_size

    def export_csv(self, destination: str | Path) -> Future:
        future: Future = Future()

        def run():
            if not future.set_running_or_notify_cancel():
                return
            try:
                future.set_result(export_csv(self.destination, destination))
            except BaseException as error:
                future.set_exception(error)

        threading.Thread(target=run, name="gma-export").start()
        return future

    def retry_persistence(self) -> Future:
        """Retry retained records after failure; the interrupted run stays FAILED.

        No original error is cleared and acquisition is never restarted. Retries
        are idempotent even if an earlier commit succeeded but its acknowledgement
        failed. Keep the Session alive until recovery completes.
        """
        with self._lock:
            if not self._finished.done():
                raise RuntimeError("stop and wait before retrying persistence")
            if self._recovery_operation is not None and not self._recovery_operation.done():
                return self._recovery_operation
            future: Future = Future()
            self._recovery_operation = future

        def retry():
            if not future.set_running_or_notify_cancel():
                return
            try:
                self.wait()
                pending = self.recovery_captures()
                if pending:
                    recovery.recover_records(self.destination, self.run_id, pending,
                                             self.config, self._effective)
                    recording = open_recording(self.destination)
                    summary = recording.summary()
                    stats = Statistics(self.config)
                    after = 0
                    while events := recording.events(after_sequence=after):
                        for event in events:
                            if event.pulse_height_v is not None:
                                stats.add(event.elapsed_time_s, event.pulse_height_v)
                        after = events[-1].sequence
                    analyzer = Analyzer(self.config.processing, self._effective)
                    frames = []
                    candidates, preview_bytes = [], 0
                    for capture in reversed(pending[-16:]):
                        size = 2*capture.samples.nbytes
                        if candidates and preview_bytes+size > 16*1024*1024:
                            break
                        candidates.append(capture)
                        preview_bytes += size
                    for capture in reversed(candidates):
                        capture.samples.setflags(write=False)
                        result = analyzer.process(capture.samples)
                        frames.append((capture, result.processed, result.flags))
                    with self._lock:
                        self._stats = stats
                        self._committed = self._processed = summary.committed
                        self._accepted, self._rejected = summary.accepted, summary.rejected
                        self._pending.clear()
                        self._commit_sequence = summary.committed
                        # Replace any previously published but unacknowledged
                        # frame, then include captures first processed in recovery.
                        first = pending[0].sequence
                        while self._recent_frames and self._recent_frames[-1][0][0].sequence >= first:
                            _, size = self._recent_frames.pop()
                            self._recent_frame_bytes -= size
                        for capture, processed, flags in frames:
                            self._remember_frame(capture, processed, flags)
                    self._finalize_recording()
                future.set_result(self.status())
            except BaseException as error:
                self._error(error)
                self._finalize_recording()
                future.set_exception(error)

        def serialized_retry():
            with self._recovery_lock:
                retry()
        threading.Thread(target=serialized_retry, name="gma-recovery").start()
        return future

    def discard_pending(self) -> int:
        """Explicit operator discard after cleanup, with an audit before retirement.

        This may perform file I/O and must be called from a client worker. An
        audit failure preserves recovery buffers and propagates to the caller.
        """
        with self._recovery_lock:
            return self._discard_pending()

    def _discard_pending(self) -> int:
        self.wait()
        with self._lock:
            pending = tuple(self._pending)
        if not pending:
            return 0
        import json
        import sqlite3
        with closing(sqlite3.connect(self.destination)) as connection, connection:
            row = connection.execute("SELECT run_id,diagnostics_json FROM run").fetchone()
            if row is None or row[0] != self.run_id:
                raise ValueError("cannot audit discard in a different recording")
            diagnostics = json.loads(row[1])
            diagnostics["explicitly_discarded_sequences"] = (
                diagnostics.get("explicitly_discarded_sequences", []) + [p.sequence for p in pending])
            diagnostics["pending_recovery"] = 0
            connection.execute("UPDATE run SET diagnostics_json=?", (json.dumps(diagnostics),))
        with self._lock:
            self._pending.clear()
            self._discarded += len(pending)
        return len(pending)

    def _run(self):
        processor = None
        device_touched = False
        try:
            if self.destination.exists():
                raise FileExistsError(f"recording already exists: {self.destination}")
            if not self.destination.parent.is_dir():
                raise FileNotFoundError(f"recording directory does not exist: {self.destination.parent}")
            device_touched = True
            effective = self.device.configure(self.config.acquisition)
            self.config.validate_effective(effective)
            analyzer = Analyzer(self.config.processing, effective)
            with self._lock:
                self._effective = effective
                capacity = min(self.config.queue_captures,
                               self.config.queue_bytes // (effective.buffer_samples * 8))
                self._queue = queue.Queue(capacity)
                self._origin = self._clock()
                self._utc_origin = datetime.now(timezone.utc)
            processor = threading.Thread(target=self._process, args=(analyzer,),
                                         name=f"gma-record-{self.run_id}")
            processor.start()
            self._storage_ready.wait()
            if self._processor_failed.is_set():
                raise RuntimeError("recording initialization failed")
            with self._lock:
                self._state = RunState.STOPPING if self._cancel.is_set() else RunState.RUNNING
            self._started.set_result(self.status())
            previous = 0.0
            while not self._cancel.is_set():
                try:
                    raw = self.device.capture(self._cancel, effective.capture_timeout_s)
                except TimeoutError:
                    continue
                except EndOfStream:
                    break
                except CaptureCancelled:
                    if not self._cancel.is_set():
                        raise RuntimeError("device cancelled without a stop request")
                    break
                # Count every returned frame, including contract violations.
                with self._lock:
                    self._received += 1
                    sequence = self._received
                samples = np.array(raw.samples, dtype=np.float64, copy=True)
                elapsed = raw.received_monotonic_s - self._origin
                valid_time = math.isfinite(elapsed) and previous <= elapsed <= self._clock() - self._origin
                stamp = (self._utc_origin + timedelta(seconds=elapsed)).isoformat() if valid_time else ""
                pending = PendingCapture(sequence, elapsed, stamp, raw.timestamp_source, samples)
                if (samples.shape != (effective.buffer_samples,) or
                    not valid_time or
                    raw.timestamp_source != "host_receipt"):
                    with self._lock:
                        self._pending.append(pending)
                    raise ValueError("device violated sample shape or host timestamp contract")
                samples.setflags(write=False)
                previous = elapsed
                deadline = time.monotonic() + self.config.delivery_timeout_s
                while True:
                    if self._processor_failed.is_set():
                        with self._lock:
                            self._pending.append(pending)
                        raise RuntimeError("processing stopped before capture delivery")
                    try:
                        self._queue.put(pending, timeout=min(0.05, max(0, deadline - time.monotonic())))
                        with self._lock:
                            self._high_water = max(self._high_water, self._queue.qsize())
                        break
                    except queue.Full:
                        if time.monotonic() >= deadline:
                            with self._lock:
                                self._pending.append(pending)
                            raise PipelineOverload("capture delivery deadline exceeded; frame retained for recovery")
        except BaseException as error:
            self._error(error)
        finally:
            with self._lock:
                self._end = self._clock()
                self._state = RunState.STOPPING
            self._acquisition_done.set()
            if processor is not None:
                processor.join()
            # Close happens on the SDK owner only, after processing has drained.
            try:
                if device_touched:
                    self.device.close()
            except BaseException as error:
                self._error(error)
            # Final metadata includes device-close errors. A separate connection
            # is safe here because the recording owner has already exited.
            with self._lock:
                self._state = RunState.FAILED if self._errors else RunState.COMPLETED
            self._finalize_recording()
            if not self._started.done():
                self._started.set_exception(RuntimeError("; ".join(self.status().errors)))
            self._finished.set_result(self.status())

    def _process(self, analyzer: Analyzer):
        store = None
        current = None
        try:
            store = self._store_factory(self.destination, self.run_id, self.config,
                                        self._effective, self._utc_origin.isoformat())
            self._recording_created = True
            store.set_device_identity(getattr(self.device, "identity", None))
            self._storage_ready.set()
            while True:
                try:
                    current = self._queue.get(timeout=0.02)
                except queue.Empty:
                    if self._acquisition_done.is_set():
                        break
                    continue
                result = analyzer.process(current.samples)
                height, flags = result.height_v, result.flags
                event = Event(current.sequence, current.elapsed_time_s,
                              current.host_received_utc, current.timestamp_source, height, flags)
                with self._lock:
                    self._processed += 1
                    if height is None:
                        self._rejected += 1
                    else:
                        self._accepted += 1
                    self._remember_frame(current, result.processed, flags)
                store.append(event, current.samples if self.config.retain_waveforms else None)
                with self._lock:
                    if height is not None:
                        self._stats.add(event.elapsed_time_s, height)
                    self._committed += 1
                    self._commit_sequence = event.sequence
                current = None
        except BaseException as error:
            if current is not None:
                with self._lock:
                    self._pending.append(current)
            self._error(error)
            self._processor_failed.set()
        finally:
            self._storage_ready.set()
            if store is not None:
                try:
                    store.close()
                except BaseException as error:
                    self._error(error)
            # Producer may still be finishing a put. Owner drains leftovers after
            # joining us, in _finalize_recording.

    def _finalize_recording(self):
        if self._queue is not None:
            while True:
                try:
                    pending = self._queue.get_nowait()
                except queue.Empty:
                    break
                with self._lock:
                    self._pending.append(pending)
        if getattr(self, "_recording_created", False):
            import json
            import sqlite3
            try:
                with closing(sqlite3.connect(self.destination)) as connection, connection:
                    connection.execute("UPDATE run SET state=?,elapsed_time_s=?,errors_json=?,diagnostics_json=?",
                                       (self._state.value, self._elapsed(), json.dumps(self._errors),
                                        json.dumps({**asdict(self.status()),
                                                    "device_metrics": getattr(self.device, "metrics", {})})))
            except BaseException as error:
                self._error(error)
                with self._lock:
                    self._state = RunState.FAILED
