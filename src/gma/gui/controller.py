"""Toolkit-free client state. Acquisition and reviewed sources are independent."""

from concurrent.futures import CancelledError, Future
from dataclasses import replace
from pathlib import Path
import threading
from uuid import uuid4

from gma.api import Session
from gma.devices.waveforms import WaveFormsDevice
from gma.models import RunState
from gma.views.models import RequestToken, SourceKind, ViewSpec
from gma.views.service import ViewService
from gma.views.tasks import Cancellation
from gma.gui.exports import PeriodicExports


class Controller:
    def __init__(self, device_factory=WaveFormsDevice, *, backend_label="", session_factory=Session):
        self.device_factory, self.session_factory = device_factory, session_factory
        self.backend_label = backend_label
        self.session = None
        self.live_source = self.selected_source = None
        self.service = ViewService()
        self._lock = threading.RLock()
        self._operations = []
        self._known = []
        self._snapshots = {}
        self._specs = {}
        self.generation = self.revision = self._request = self._load_version = 0
        self._closing = self._disposed = False
        self._shutdown_future = None
        self.auto_exports = PeriodicExports(self)

    def active(self):
        return (self.session is not None and self.session.status().state != RunState.CREATED
                and not self.session.done())

    @property
    def effective_config(self):
        with self._lock:
            source = self.selected_source
        return self.service.describe_cached(source).effective if source else None

    def _check_open(self):
        if self._closing or self._disposed:
            raise RuntimeError("application is closing")

    def _track(self, name, future):
        with self._lock:
            self._operations.append((name, future))
        return future

    def sources(self):
        with self._lock:
            return tuple(self._known)

    def select(self, source):
        if source is not None:
            self.service.describe_cached(source)
        with self._lock:
            self._load_version += 1
            self.selected_source = source
            self.generation += 1

    def start(self, config, destination):
        with self._lock:
            self._check_open()
            if self.active():
                raise RuntimeError("stop the current acquisition first")
            if self.session and self.session.status().pending_recovery:
                raise RuntimeError("recover pending captures before starting another run")
            session = self.session_factory(config, self.device_factory(), destination)
            source = self.service.register_live(session, backend_label=self.backend_label)
            self.session, self.live_source = session, source
            self._known.append(source)
            self.select(source)
            self.auto_exports.run_started(source, session)
        return self._track("Start", session.start())

    def stop(self):
        if self.session is None:
            raise RuntimeError("there is no acquisition session")
        return self._track("Stop", self.session.request_stop())

    def _open(self, path, kind=None, duration_s=None, config=None):
        with self._lock:
            self._check_open()
            self._load_version += 1
            version = self._load_version
        opened = self.service.open_source(path, kind)
        result = Future()
        result.set_running_or_notify_cancel()
        stages = [opened]
        cancellation = Cancellation()
        def cancel_operation():
            cancellation.cancel()
            for future in tuple(stages):
                self.service.files.cancel_future(future)
                self.service.views.cancel_future(future)
        result.cancel_operation = cancel_operation

        def failed(source, error):
            if source is not None:
                self.service.discard_unpublished(source)
            result.set_exception(error)

        def describe_done(future):
            source = None
            try:
                descriptor = future.result()
                source = descriptor.source
                cancellation.check()
                cfg = config or descriptor.config
                spec = ViewSpec(kind="histogram", trace_count=5, histogram_edges_v=cfg.histogram_edges_v,
                                rate_bin_s=cfg.rate_bin_s, rate_history_bins=cfg.rate_history_bins)

                def view():
                    request = self.service.request_view(source, spec, RequestToken(source.source_id, "histogram"))
                    stages.append(request)

                    def ready(done):
                        try:
                            payload = done.result()
                            with self._lock:
                                cancellation.check()
                                self._known.append(source)
                                self._snapshots[source.source_id] = payload.snapshot
                                self._specs[source.source_id] = replace(spec, kind="waveform")
                                if version == self._load_version and not self._closing:
                                    self.selected_source = source
                                    self.generation += 1
                            result.set_result(payload.snapshot)
                        except BaseException as error:
                            failed(source, error)
                    request.add_done_callback(ready)

                if duration_s is not None:
                    changed = self.service.set_duration(source, duration_s)
                    stages.append(changed)
                    def duration_ready(done):
                        try:
                            done.result()
                            view()
                        except BaseException as error:
                            failed(source, error)
                    changed.add_done_callback(duration_ready)
                else:
                    view()
            except BaseException as error:
                failed(source, error)
        opened.add_done_callback(describe_done)
        return self._track("Import CSV" if kind == SourceKind.CSV else "Open", result)

    def load(self, path):
        return self._open(path, SourceKind.RECORDING)

    def import_csv(self, path, *, config=None, duration_s=None):
        return self._open(path, SourceKind.CSV, duration_s, config)

    def set_duration(self, duration_s):
        if self.selected_source is None:
            raise RuntimeError("open a CSV first")
        return self._track("Duration", self.service.set_duration(self.selected_source, duration_s))

    def view_spec(self, kind="waveform", preview_points=2048):
        with self._lock:
            source = self.selected_source
            if source is None:
                raise ValueError("no selected source")
            spec = self._specs.get(source.source_id)
        if spec is None:
            config = self.service.describe_cached(source).config
            spec = ViewSpec(trace_count=5, histogram_edges_v=config.histogram_edges_v, rate_bin_s=config.rate_bin_s,
                            rate_history_bins=config.rate_history_bins)
        return replace(spec, kind=kind, preview_points=preview_points)

    def set_view(self, **changes):
        with self._lock:
            spec = self.view_spec()
            self._specs[self.selected_source.source_id] = replace(spec, **changes)
            self.revision += 1

    def new_token(self, kind):
        with self._lock:
            if self.selected_source is None:
                raise ValueError("no selected source")
            self._request += 1
            return RequestToken(self.selected_source.source_id, kind, self.generation, self.revision, self._request)

    def is_current(self, token):
        with self._lock:
            return (not self._disposed and self.selected_source is not None
                    and token.source_id == self.selected_source.source_id and token.generation == self.generation
                    and (token.kind == "events" or token.revision == self.revision))

    def request_view(self, kind, preview_points=2048):
        with self._lock:
            source = self.selected_source
            spec = self.view_spec(kind, preview_points)
            token = self.new_token(kind)
        return self.service.request_view(source, spec, token)

    def snapshot(self):
        with self._lock:
            source = self.selected_source
            if source is None:
                return None
            if source == self.live_source:
                return self.session.snapshot()
            return self._snapshots.get(source.source_id)

    def export(self, destination, *, source=None, watermark=None, create_parent=False, operation_name=None,
               after_sequence=0):
        with self._lock:
            source = source or self.selected_source
        if source is None:
            raise RuntimeError("start or open a recording before exporting")
        exported = self.service.export_source(source, destination, watermark=watermark,
            create_parent=create_parent, after_sequence=after_sequence)
        result = Future()
        def completed(done):
            try:
                result.set_result(done.result().rows)
            except BaseException as error:
                result.set_exception(error)
        exported.add_done_callback(completed)
        result.cancel_operation = lambda: self.service.files.cancel_future(exported)
        return self._track(operation_name or f"Export {Path(destination).name}", result)

    def background(self, name, function):
        self._check_open()
        future = self.service.files.submit(("client", str(uuid4())), lambda cancel: function(cancel))
        return self._track(name, future)

    def recover(self):
        if self.session is None:
            raise RuntimeError("there is no acquisition session")
        return self._track("Recover", self.session.retry_persistence())

    def close_source(self, source=None):
        source = source or self.selected_source
        if source is None:
            return
        if self.auto_exports.pending(source):
            raise RuntimeError('finish, retry, or disable automatic exports before closing this source')
        self.service.release_source(source)
        self.auto_exports.release(source)
        with self._lock:
            self._known.remove(source)
            self._specs.pop(source.source_id, None)
            self._snapshots.pop(source.source_id, None)
            if self.selected_source == source:
                self.selected_source = self._known[-1] if self._known else None
                self.generation += 1

    def completed_operations(self):
        with self._lock:
            completed = [(name, future) for name, future in self._operations if future.done()]
            self._operations = [(name, future) for name, future in self._operations if not future.done()]
        return completed

    def pending_files(self):
        with self._lock:
            return tuple((name, future) for name, future in self._operations
                if name not in ('Start', 'Stop', 'Recover', 'Preferences', 'Devices') and not future.done())

    def cancel_files(self):
        for _, future in self.pending_files():
            cancel = getattr(future, 'cancel_operation', None)
            if cancel:
                cancel()
            else:
                self.service.files.cancel_future(future)

    def can_close(self):
        with self._lock:
            return not self.active() and all(future.done() for _, future in self._operations)

    def begin_shutdown(self, *, discard=False, finalize=None):
        with self._lock:
            if self._shutdown_future and not self._shutdown_future.done():
                return self._shutdown_future
            self._closing = True
            result = self._shutdown_future = Future()
            original_errors = self.session.status().errors if self.session else ()

        def finish():
            try:
                if self.session is not None:
                    self.session.request_stop()
                    self.session.wait()
                self.auto_exports.finish()
                with self._lock:
                    operations = tuple(self._operations)
                file_errors = []
                for name, future in operations:
                    try:
                        future.result()
                    except CancelledError:
                        pass
                    except Exception as error:
                        if name not in ('Start', 'Stop', 'Recover', 'Preferences', 'Devices'):
                            file_errors.append(f'{name}: {error}')
                            # The shutdown result reports this failure. Retire
                            # its operation so a second, deliberate close can
                            # proceed after the user has seen the error.
                            with self._lock:
                                self._operations = [(n, f) for n, f in self._operations if f is not future]
                if self.session and self.session.status().pending_recovery:
                    if not discard:
                        with self._lock:
                            self._closing = False
                        result.set_result(False)
                        return
                    self.session.discard_pending()
                if file_errors:
                    raise RuntimeError('; '.join(file_errors))
                if self.session:
                    new_errors = self.session.status().errors[len(original_errors):]
                    if new_errors:
                        raise RuntimeError('; '.join(new_errors))
                if finalize is not None:
                    finalize()
                self.service.shutdown()
                self._disposed = True
                result.set_result(True)
            except BaseException as error:
                with self._lock:
                    self._closing = False
                result.set_exception(error)
        threading.Thread(target=finish, name="gma-client-shutdown").start()
        return result

    def shutdown(self):
        """Blocking harness-only cleanup. Qt must use begin_shutdown()."""
        if self._disposed:
            return
        if not self.can_close():
            raise RuntimeError("stop acquisition and finish operations before closing")
        self.service.shutdown()
        self._disposed = True
