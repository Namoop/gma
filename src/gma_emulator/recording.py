"""Bounded asynchronous experiment bundle recorder and manifest publisher."""

from datetime import datetime, timezone
import json
from pathlib import Path
import platform
import queue
import sys
import threading
import time

import numpy as np

BUNDLE_FILES = (
    'manifest.json',
    'profile.json',
    'final_summary.json',
    'control_events.jsonl',
    'frame_index.jsonl',
    'errors.jsonl',
    'source_events.jsonl',
)
MAX_RECORDING_ERRORS = 32


class ExperimentRecorder:
    """Writes versioned experiment truth bundles asynchronously off the engine lock."""

    def __init__(
        self,
        output_dir: Path,
        experiment_id: str,
        profile_dict: dict,
        trace_level: str = 'standard',
        max_queue: int = 4096,
        _base_root: Path | None = None,
    ):
        if trace_level not in ('summary', 'standard', 'full'):
            raise ValueError('trace_level must be summary, standard, or full')
        if type(max_queue) is not int or max_queue < 1:
            raise ValueError('max_queue must be a positive integer')
        self.root = Path(output_dir)
        self.base_root = Path(_base_root) if _base_root is not None else self.root
        self.experiment_id = experiment_id
        self.trace_level = trace_level
        self.max_queue = max_queue

        if self.root.exists():
            conflicts = [name for name in BUNDLE_FILES if (self.root / name).exists()]
            wf_dir = self.root / 'waveforms'
            if wf_dir.exists() and any(wf_dir.iterdir()):
                conflicts.append('waveforms/')
            if conflicts:
                raise FileExistsError(
                    f'Recording directory {self.root} already contains experiment files: {", ".join(conflicts)}'
                )

        self._err_lock = threading.Lock()
        self.incomplete = False
        self.dropped_records = 0
        self.error_count = 0
        self.recording_errors: list[str] = []
        self._closed = False
        self._files = {}

        self.root.mkdir(parents=True, exist_ok=True)
        if trace_level == 'full':
            (self.root / 'waveforms').mkdir(exist_ok=True)

        self._write_json(self.root / 'profile.json', {**profile_dict, 'experiment_id': experiment_id})
        self._manifest = {
            'schema_version': 1,
            'experiment_id': experiment_id,
            'created_utc': datetime.now(timezone.utc).isoformat(),
            'python_version': sys.version,
            'platform': platform.platform(),
            'numpy_version': np.__version__,
            'trace_level': trace_level,
            'max_queue': max_queue,
            'incomplete_recording': False,
            'dropped_records': 0,
            'error_count': 0,
            'recording_errors': [],
            'limitations': [
                'Synthetic uncalibrated equipment model; not calibrated hardware.',
            ],
        }
        self._write_json(self.root / 'manifest.json', self._manifest)

        names = ['control_events.jsonl', 'frame_index.jsonl', 'errors.jsonl']
        if trace_level in ('standard', 'full'):
            names.append('source_events.jsonl')
        try:
            for name in names:
                self._files[name] = open(self.root / name, 'x', encoding='utf-8')
        except Exception:
            for fh in self._files.values():
                try:
                    fh.close()
                except OSError:
                    pass
            self._files.clear()
            raise

        self._queue: queue.Queue = queue.Queue(maxsize=max_queue)
        self._stop_requested = threading.Event()
        self._state_lock = threading.Lock()
        self._close_done = threading.Event()
        self._final_snapshot = None
        self._thread = threading.Thread(target=self._writer_loop, name=f'rec-{experiment_id[:8]}', daemon=True)
        self._thread.start()

    def _record_failure(self, message: str):
        with self._err_lock:
            self.incomplete = True
            self.error_count += 1
            if len(self.recording_errors) < MAX_RECORDING_ERRORS and message not in self.recording_errors:
                self.recording_errors.append(message)

    def _write_json(self, path: Path, data: dict):
        tmp = path.with_suffix(path.suffix + '.tmp')
        tmp.write_text(json.dumps(data, indent=2) + '\n', encoding='utf-8')
        tmp.replace(path)

    def _write_jsonl_sync(self, filename: str, record: dict):
        fh = self._files.get(filename)
        if fh is None:
            return
        fh.write(json.dumps(record, separators=(',', ':')) + '\n')

    def _write_waveform_sync(self, frame_id: str, samples: np.ndarray):
        safe_id = frame_id.replace('/', '_')
        np.save(self.root / 'waveforms' / f'{safe_id}.npy', samples)

    def _writer_loop(self):
        while True:
            try:
                item = self._queue.get(timeout=.02)
            except queue.Empty:
                # Enqueue and stop are serialized, so no accepted item can
                # appear after this drain check.
                with self._state_lock:
                    if self._stop_requested.is_set() and self._queue.empty():
                        break
                continue
            kind = item[0]
            try:
                if kind == 'jsonl':
                    _, filename, record = item
                    try:
                        self._write_jsonl_sync(filename, record)
                    except OSError as exc:
                        self._record_failure(f'{filename}: {exc}')
                elif kind == 'waveform':
                    _, frame_id, samples = item
                    try:
                        self._write_waveform_sync(frame_id, samples)
                    except OSError as exc:
                        self._record_failure(f'waveform {frame_id}: {exc}')
                elif kind == 'flush':
                    _, done, err_box = item
                    try:
                        for fh in self._files.values():
                            fh.flush()
                    except OSError as exc:
                        self._record_failure(f'flush: {exc}')
                        err_box.append(exc)
                    finally:
                        done.set()
            finally:
                self._queue.task_done()
        try:
            self._finalize()
        finally:
            self._closed = True
            self._close_done.set()

    def _enqueue(self, item):
        with self._state_lock:
            if self._stop_requested.is_set():
                return
            try:
                self._queue.put_nowait(item)
            except queue.Full:
                with self._err_lock:
                    self.dropped_records += 1
                self._record_failure('Recording queue full; truth records dropped')

    def queue_depth(self) -> int:
        return self._queue.qsize()

    def record_source_event(self, event_dict: dict):
        if self.trace_level in ('standard', 'full'):
            self._enqueue(('jsonl', 'source_events.jsonl', {'experiment_id': self.experiment_id, **event_dict}))

    def record_control(self, control_dict: dict):
        self._enqueue(('jsonl', 'control_events.jsonl', {'experiment_id': self.experiment_id, **control_dict}))

    def record_frame(self, frame_meta: dict, samples: np.ndarray | None = None):
        self._enqueue(('jsonl', 'frame_index.jsonl', {'experiment_id': self.experiment_id, **frame_meta}))
        if self.trace_level == 'full' and samples is not None:
            self._enqueue(('waveform', frame_meta['id'], samples.copy()))

    def record_error(self, error_dict: dict):
        self._enqueue(('jsonl', 'errors.jsonl', {'experiment_id': self.experiment_id, **error_dict}))

    def flush(self, timeout: float = 5.0):
        deadline = time.monotonic() + max(0.0, timeout)
        done = threading.Event()
        err_box: list[OSError] = []
        with self._state_lock:
            closing = self._stop_requested.is_set()
            if not closing:
                try:
                    self._queue.put_nowait(('flush', done, err_box))
                except queue.Full as exc:
                    raise TimeoutError('Recording queue full during flush') from exc
        if closing:
            done = self._close_done
        if not done.wait(max(0.0, deadline - time.monotonic())):
            raise TimeoutError('Recording flush timed out')
        if err_box:
            raise err_box[0]

    @property
    def finalizing(self) -> bool:
        return self._stop_requested.is_set() and not self._close_done.is_set()

    def close(self, final_snapshot: dict | None = None, timeout: float = 5.0) -> bool:
        """Request drain/finalization; return whether it finished within timeout.

        Only the writer touches files. A timeout exposes finalizing=True,
        leaves finalization running, and permits another close() to wait again.
        It cannot cancel a filesystem operation blocked in the OS.
        """
        deadline = time.monotonic() + max(0.0, timeout)
        with self._state_lock:
            if not self._stop_requested.is_set():
                self._final_snapshot = final_snapshot
                self._stop_requested.set()
        if not self._close_done.wait(max(0.0, deadline - time.monotonic())):
            return False
        return True

    def _finalize(self):
        """Writer-only final file operations, after every accepted record."""
        for fh in self._files.values():
            try:
                fh.flush()
            except OSError as exc:
                self._record_failure(f'close flush: {exc}')
            try:
                fh.close()
            except OSError as exc:
                self._record_failure(f'close: {exc}')
        self._files.clear()
        with self._err_lock:
            self._manifest['incomplete_recording'] = self.incomplete
            self._manifest['dropped_records'] = self.dropped_records
            self._manifest['error_count'] = self.error_count
            self._manifest['recording_errors'] = list(self.recording_errors)
        self._manifest['closed_utc'] = datetime.now(timezone.utc).isoformat()
        if self._final_snapshot is not None:
            try:
                summary = {
                    **self._final_snapshot,
                    'incomplete_recording': self.incomplete,
                    'dropped_records': self.dropped_records,
                    'recording_errors': list(self.recording_errors),
                }
                self._write_json(self.root / 'final_summary.json', summary)
            except OSError as exc:
                self._record_failure(f'final_summary: {exc}')
        # Publish the manifest last, including errors from summary publication.
        with self._err_lock:
            self._manifest.update(
                incomplete_recording=self.incomplete,
                dropped_records=self.dropped_records,
                error_count=self.error_count,
                recording_errors=list(self.recording_errors),
            )
        try:
            self._write_json(self.root / 'manifest.json', self._manifest)
        except OSError as exc:
            self._record_failure(f'manifest: {exc}')

    def rotate(self, new_experiment_id: str, profile_dict: dict, final_snapshot: dict | None = None) -> 'ExperimentRecorder':
        """Finalize current bundle without overwriting it, and start a fresh sibling bundle."""
        if not self.close(final_snapshot):
            raise TimeoutError('Recording finalization pending; rotation aborted')
        parent = self.base_root.parent
        stem = self.base_root.name
        index = 2
        while True:
            candidate = parent / f'{stem}-r{index}'
            if not candidate.exists():
                break
            index += 1
        return ExperimentRecorder(
            candidate,
            new_experiment_id,
            profile_dict,
            trace_level=self.trace_level,
            max_queue=self.max_queue,
            _base_root=self.base_root,
        )
