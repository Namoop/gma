"""Bounded headless read services. Acquisition never waits for these workers."""

from collections import OrderedDict
from concurrent.futures import Future
from contextlib import closing, contextmanager
from dataclasses import dataclass, field, replace
import json
from pathlib import Path
import threading
from uuid import uuid4

import numpy as np

from gma import __version__
from gma.analysis.pipeline import Analyzer
from gma.config import config_from_dict
from gma.models import AcquisitionConfig, RunConfig, RunState, SessionStatus, Snapshot, integer, positive
from gma.storage.csv import export_csv
from gma.storage.dataset import CsvDataset, open_csv
from gma.storage.recording import Recording
from gma.storage.run_store import open_readonly
from gma.views.aggregation import Aggregate
from gma.views.models import (EventPage, EventRow, ExportResult, PageCursor, RequestToken,
                             SourceDescriptor, SourceKind, SourceRef, ViewSnapshot, ViewSpec,
                             WaveformPreview)
from gma.views.preview import preview
from gma.views.tasks import CoalescingExecutor


@dataclass
class Entry:
    descriptor: SourceDescriptor
    source: object
    watermark: int = 0
    accepted: int = 0
    rejected: int = 0
    state: RunState = RunState.COMPLETED
    errors: tuple = ()
    caches: OrderedDict = field(default_factory=OrderedDict)
    lock: object = field(default_factory=threading.RLock)


class ViewService:
    def __init__(self):
        self._sources = {}
        self._opening = {}
        self._revisions = {}
        self._lock = threading.RLock()
        self._heavy = threading.BoundedSemaphore(2)
        self.views = CoalescingExecutor(workers=2, capacity=64)
        self.files = CoalescingExecutor(workers=2, capacity=32, name="gma-files")

    @contextmanager
    def _heavy_job(self, cancel):
        while not self._heavy.acquire(timeout=0.02):
            cancel.check()
        try:
            cancel.check()
            yield
        finally:
            self._heavy.release()

    def _reserve(self, kind):
        with self._lock:
            if len(self._sources) + len(self._opening) >= 8:
                raise ValueError("close a source before opening another (limit: 8)")
            if kind == SourceKind.CSV and (
                    kind in self._opening.values() or any(ref.descriptor.source.kind == kind for ref in self._sources.values())):
                raise ValueError("close the existing CSV before opening another")
            ref = SourceRef(str(uuid4()), SourceKind(kind))
            self._opening[ref.source_id] = ref.kind
            return ref

    def register_live(self, session, *, backend_label=""):
        ref = self._reserve(SourceKind.LIVE)
        descriptor = SourceDescriptor(ref, session.destination.name, session.destination,
            session.run_id, session.config, None, None, True, True, 0, __version__, backend_label)
        with self._lock:
            self._sources[ref.source_id] = Entry(descriptor, session)
            self._opening.pop(ref.source_id)
        return ref

    def open_source(self, path, kind=None):
        path = Path(path)
        kind = SourceKind(kind or (SourceKind.CSV if path.suffix.lower() == ".csv" else SourceKind.RECORDING))
        if kind == SourceKind.LIVE:
            raise ValueError("use register_live for an acquisition source")
        ref = self._reserve(kind)

        def open_(cancel):
            try:
                with self._heavy_job(cancel):
                    if kind == SourceKind.CSV:
                        source = open_csv(path)
                        accepted = sum(event.accepted for event in source.events)
                        descriptor = SourceDescriptor(ref, path.name, path, None, RunConfig(), None,
                            None, source.has_elapsed_times, False, len(source.events), None)
                        entry = Entry(descriptor, source, len(source.events), accepted,
                                      len(source.events) - accepted)
                    else:
                        source = Recording(path)
                        with closing(open_readonly(path)) as db, db:
                            db.execute("BEGIN")
                            summary = Recording._summary(db)
                            watermark = db.execute("SELECT COALESCE(MAX(sequence),0) FROM events").fetchone()[0]
                        config = config_from_dict(summary.requested)
                        descriptor = SourceDescriptor(ref, path.name, path, summary.run_id, config,
                            AcquisitionConfig(**summary.effective), summary.elapsed_time_s, True,
                            config.retain_waveforms, summary.committed, summary.software_version)
                        entry = Entry(descriptor, source, watermark, summary.accepted, summary.rejected,
                                      RunState(summary.state), summary.errors)
                    cancel.check()
                    with self._lock:
                        self._sources[ref.source_id] = entry
                    return descriptor
            finally:
                with self._lock:
                    self._opening.pop(ref.source_id, None)

        future = self.files.submit((ref.source_id, "open"), open_)
        # A queued open can be cancelled before its work/finally executes.
        def release_reservation(done):
            if done.cancelled():
                with self._lock:
                    self._opening.pop(ref.source_id, None)
        future.add_done_callback(release_reservation)
        return future

    def _entry(self, source):
        with self._lock:
            entry = self._sources.get(source.source_id)
        if entry is None or entry.descriptor.source != source:
            raise ValueError("source is closed or its identity changed")
        return entry

    def sources(self):
        with self._lock:
            return tuple(entry.descriptor.source for entry in self._sources.values())

    def describe_cached(self, source):
        entry = self._entry(source)
        if source.kind == SourceKind.LIVE:
            status, watermark, elapsed, effective, _, _ = entry.source.view_state()
            return replace(entry.descriptor, effective=effective, duration_s=elapsed, rows=watermark)
        with entry.lock:
            return entry.descriptor

    def describe(self, source):
        return self.files.submit((source.source_id, "describe"), lambda cancel: self.describe_cached(source))

    def set_duration(self, source, duration_s):
        entry = self._entry(source)

        def set_(cancel):
            if source.kind != SourceKind.CSV:
                raise ValueError("observation duration is a CSV source property")
            if duration_s is not None:
                positive(duration_s, "observation duration")
                if not entry.source.has_elapsed_times:
                    raise ValueError("rate requires per-event elapsed timestamps")
                if entry.source.events and entry.source.events[-1].elapsed_time_s > duration_s:
                    raise ValueError("observation ends before the last event")
            cancel.check()
            with entry.lock:
                entry.descriptor = replace(entry.descriptor, duration_s=duration_s)
            return entry.descriptor
        return self.files.submit((source.source_id, "duration"), set_)

    def _bound(self, entry):
        if entry.descriptor.source.kind == SourceKind.LIVE:
            status, watermark, elapsed, effective, frame, ready = entry.source.view_state()
            return status, watermark, elapsed, effective, frame, ready
        d = entry.descriptor
        status = SessionStatus(d.run_id or f"csv:{entry.source.sha256}", entry.state, d.rows, d.rows,
                               d.rows, entry.accepted, entry.rejected, 0, 0, entry.errors)
        return status, entry.watermark, d.duration_s, d.effective, None, True

    @contextmanager
    def _database(self, entry):
        with closing(open_readonly(entry.descriptor.path)) as db, db:
            db.execute("BEGIN")
            row = db.execute("SELECT run_id FROM run").fetchone()
            if not row or row[0] != entry.descriptor.run_id:
                raise ValueError("recording identity changed; reopen the source")
            yield db

    def request_view(self, source, spec, token):
        entry = self._entry(source)
        if token.source_id != source.source_id or token.kind != spec.kind:
            raise ValueError("request token does not match source/view")
        key = (source.source_id, spec.kind)
        with self._lock:
            previous = self._revisions.get(key)
            self._revisions[key] = (token.generation, token.revision)
        if previous is not None and previous != (token.generation, token.revision):
            self.views.cancel(lambda key_: key_ == key)
        return self.views.submit(key, lambda cancel: self._view(entry, spec, token, cancel))

    def _view(self, entry, spec, token, cancel):
        with self._heavy_job(cancel):
            status, watermark, elapsed, effective, frame, ready = self._bound(entry)
            waveform = None
            waveforms = ()
            counts = (0,) * (len(spec.histogram_edges_v) - 1)
            under = over = 0
            rates = ()
            if spec.kind == "waveform":
                waveforms = self._waveforms(entry, spec, watermark, frame, effective, ready, cancel)
                waveform = waveforms[-1] if waveforms else None
            elif ready:
                key = (spec.kind, spec.histogram_edges_v, spec.rate_bin_s, spec.rate_history_bins)
                # Only one task for each source/kind runs concurrently. Different
                # kinds have separate aggregate caches and no acquisition lock.
                with entry.lock:
                    aggregate = entry.caches.pop(key, None) or Aggregate(spec)
                    entry.caches[key] = aggregate
                    while len(entry.caches) > 4:
                        entry.caches.popitem(last=False)
                if entry.descriptor.source.kind == SourceKind.CSV:
                    while aggregate.watermark < watermark:
                        cancel.check()
                        start = aggregate.watermark
                        rows = entry.source.events[start:min(start + 1000, watermark)]
                        aggregate.add([(start+i+1, row.elapsed_time_s, row.pulse_height_v, row.accepted)
                                       for i, row in enumerate(rows)])
                else:
                    with self._database(entry) as db:
                        cursor = db.execute("""SELECT sequence,elapsed_time_s,pulse_height_v FROM events
                            WHERE sequence>? AND sequence<=? ORDER BY sequence""", (aggregate.watermark, watermark))
                        while rows := cursor.fetchmany(1000):
                            cancel.check()
                            aggregate.add([(seq, time_, height, height is not None) for seq, time_, height in rows])
                counts = tuple(map(int, aggregate.stats.counts))
                under, over = aggregate.stats.underflow, aggregate.stats.overflow
                rates = () if elapsed is None else aggregate.stats.rate_snapshot(elapsed)
                # Data payload counters are verified through this view's watermark;
                # raw processing diagnostics remain on Session.status().
                status = replace(status, committed=aggregate.rows, accepted=aggregate.accepted,
                                 rejected=aggregate.rejected)
                if spec.kind == 'histogram':
                    waveforms = self._waveforms(entry, replace(spec, trace_count=1, sequence=None, after_sequence=0),
                                                watermark, frame, effective, ready, cancel)
                    waveform = waveforms[-1] if waveforms else None
            cancel.check()
            raw, indices = (waveform.raw_v, waveform.raw_indices) if waveform else ((), ())
            snapshot = Snapshot(status, elapsed, spec.histogram_edges_v, counts, under, over, rates,
                raw, indices, None if effective is None else 1/effective.sample_rate_hz,
                None if effective is None else effective.buffer_samples, entry.descriptor.source.kind.value)
            return ViewSnapshot(token, watermark, snapshot, waveform, waveforms)

    def _waveforms(self, entry, spec, watermark, frame, effective, ready, cancel):
        if entry.descriptor.source.kind == SourceKind.CSV or not ready or effective is None:
            return ()
        if spec.sequence is not None or spec.trace_count == 1:
            value = self._waveform(entry, spec, watermark, frame, effective, ready, cancel)
            if spec.sequence is None and value is not None and value.sequence <= spec.after_sequence:
                return ()
            return (value,) if value else ()
        budget = max(4, spec.preview_points // spec.trace_count)
        reduced = replace(spec, preview_points=budget, trace_count=1)
        if frame is not None:
            frames = tuple(item for item in entry.source.preview_frames(frame[0].sequence)
                           if item[0].sequence > spec.after_sequence)[-spec.trace_count:]
            if not frames and frame[0].sequence > spec.after_sequence:
                frames = (frame,)
            return tuple(self._waveform(entry, replace(reduced, sequence=item[0].sequence),
                         watermark, item, effective, ready, cancel) for item in frames)
        # Fetch only IDs first; process one retained blob at a time on the worker.
        with self._database(entry) as db:
            sequences = [row[0] for row in db.execute('SELECT sequence FROM events WHERE sequence<=? AND sequence>? '
                'ORDER BY sequence DESC LIMIT ?', (watermark, spec.after_sequence, spec.trace_count))]
        values = []
        for sequence in reversed(sequences):
            cancel.check()
            value = self._waveform(entry, replace(reduced, sequence=sequence), watermark,
                                   None, effective, ready, cancel)
            if value is not None:
                values.append(value)
        return tuple(values)

    def _waveform(self, entry, spec, watermark, frame, effective, ready, cancel):
        if entry.descriptor.source.kind == SourceKind.CSV or not ready or effective is None:
            return None
        if frame is not None and spec.sequence is not None and spec.sequence != frame[0].sequence:
            frame = next((item for item in entry.source.preview_frames(frame[0].sequence)
                          if item[0].sequence == spec.sequence), frame)
        if frame is not None and (spec.sequence is None or spec.sequence == frame[0].sequence):
            capture, processed, flags = frame
            sequence, samples = capture.sequence, capture.samples
        else:
            with self._database(entry) as db:
                if spec.sequence is None:
                    row = db.execute("SELECT sequence,samples_f64,quality_flags FROM events WHERE sequence<=? ORDER BY sequence DESC LIMIT 1",
                                     (watermark,)).fetchone()
                else:
                    row = db.execute("SELECT sequence,samples_f64,quality_flags FROM events WHERE sequence=? AND sequence<=?",
                                     (spec.sequence, watermark)).fetchone()
            if row is None or row[1] is None:
                return None
            sequence, blob, flags = row
            samples, flags = np.frombuffer(blob, dtype="<f8"), tuple(json.loads(flags))
            processed = None
            if entry.descriptor.software_version == __version__:
                processed = Analyzer(entry.descriptor.config.processing, effective).process(samples).processed
        cancel.check()
        raw, indices = preview(samples, spec.preview_points)
        proc, proc_indices = preview(processed, spec.preview_points) if processed is not None else ((), ())
        return WaveformPreview(sequence, raw, indices, proc, proc_indices, 1/effective.sample_rate_hz,
                               len(samples), flags, sequence <= watermark)

    def request_events(self, source, token, *, offset=0, limit=1000, cursor=None):
        entry = self._entry(source)
        integer(offset, "offset", 0)
        integer(limit, "limit")
        if limit > 10000 or token.source_id != source.source_id:
            raise ValueError("invalid event page request")
        if cursor is not None:
            if cursor.source_id != source.source_id:
                raise ValueError("page cursor belongs to another source")
            offset = cursor.offset

        def read(cancel):
            with self._heavy_job(cancel):
                _, current, _, _, _, ready = self._bound(entry)
                watermark = current if cursor is None else min(current, cursor.watermark)
                rows, total = [], 0
                if source.kind == SourceKind.CSV:
                    total = watermark
                    for number, row in enumerate(entry.source.events[offset:min(offset+limit, watermark)], offset+1):
                        rows.append(EventRow(number, row.sequence, row.elapsed_time_s, row.host_received_utc,
                                             row.pulse_height_v, row.quality_flags, False))
                elif ready:
                    with self._database(entry) as db:
                        total = db.execute("SELECT COUNT(*) FROM events WHERE sequence<=?", (watermark,)).fetchone()[0]
                        data = db.execute("""SELECT sequence,elapsed_time_s,host_received_utc,pulse_height_v,
                            quality_flags,samples_f64 IS NOT NULL FROM events WHERE sequence<=?
                            ORDER BY sequence LIMIT ? OFFSET ?""", (watermark, limit, offset)).fetchall()
                        for number, (seq, elapsed, utc, height, flags, has_waveform) in enumerate(data, offset+1):
                            rows.append(EventRow(number, seq, elapsed, utc, height, tuple(json.loads(flags)), bool(has_waveform)))
                cancel.check()
                return EventPage(token, tuple(rows), PageCursor(source.source_id, offset+len(rows), watermark),
                                 total, offset+len(rows) >= total)
        return self.views.submit((source.source_id, "events"), read)

    def current_watermark(self, source):
        return self._bound(self._entry(source))[1]

    def check_destination(self, destination):
        """Worker-only path check: never replace an opened scientific source."""
        target = Path(destination).resolve()
        with self._lock:
            paths = tuple(entry.descriptor.path for entry in self._sources.values())
        if any(target == path.resolve() for path in paths):
            raise ValueError('destination is an opened source; choose another file')

    def export_source(self, source, destination, *, watermark=None, create_parent=False, after_sequence=0):
        entry = self._entry(source)
        _, current, _, _, _, ready = self._bound(entry)
        if watermark is None:
            watermark = current
        integer(watermark, "export watermark", 0)
        integer(after_sequence, 'after_sequence', 0)
        if after_sequence > watermark or (source.kind == SourceKind.CSV and after_sequence):
            raise ValueError('invalid export sequence range')
        if watermark > current or (source.kind == SourceKind.CSV and watermark != current):
            raise ValueError("invalid export watermark")
        if not ready:
            raise ValueError("recording is not ready for export")
        destination = Path(destination)

        def export(cancel):
            self.check_destination(destination)
            if create_parent:
                destination.parent.mkdir(parents=True, exist_ok=True)
            if source.kind == SourceKind.CSV:
                rows = entry.source.export_csv(destination, cancel=cancel)
            else:
                rows = export_csv(entry.descriptor.path, destination, cancel=cancel, watermark=watermark,
                                  expected_run_id=entry.descriptor.run_id, after_sequence=after_sequence)
            return ExportResult(source, destination, rows, watermark)
        return self.files.submit((source.source_id, f"export:{uuid4()}"), export)

    def release_source(self, source):
        entry = self._entry(source)
        if source.kind == SourceKind.LIVE and (not entry.source.done() or entry.source.status().pending_recovery):
            raise RuntimeError("live source still owns acquisition or recovery data")
        if self.files.has_jobs(lambda key: key[0] == source.source_id):
            raise RuntimeError("finish file operations before closing this source")
        self.views.cancel(lambda key: key[0] == source.source_id)
        # Entry remains captured by any finishing job until it exits; no open
        # connection/buffer is destroyed beneath a reader.
        with self._lock:
            self._sources.pop(source.source_id)
            for key in [key for key in self._revisions if key[0] == source.source_id]:
                self._revisions.pop(key)

    def discard_unpublished(self, source):
        """Release a failed open before it becomes selectable; never an acquisition."""
        if source.kind == SourceKind.LIVE:
            raise RuntimeError("cannot discard a live acquisition source")
        self.views.cancel(lambda key: key[0] == source.source_id)
        with self._lock:
            self._sources.pop(source.source_id, None)
            for key in [key for key in self._revisions if key[0] == source.source_id]:
                self._revisions.pop(key)

    def shutdown(self):
        self.views.shutdown()
        self.files.shutdown()
        with self._lock:
            self._sources.clear()
            self._revisions.clear()
