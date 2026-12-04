"""One Qt scheduler; queued completions never touch widgets on a worker."""

from concurrent.futures import CancelledError
import time
import weakref

from .binding import QtCore, assert_gui_thread


class Bridge(QtCore.QObject):
    view_ready = QtCore.Signal(object)
    source_changed = QtCore.Signal(object)
    operation_ready = QtCore.Signal(str, object)
    error = QtCore.Signal(str)
    status_tick = QtCore.Signal()
    _completion = QtCore.Signal(object, object, object)

    def __init__(self, controller, parent=None):
        super().__init__(parent)
        self.controller = controller
        self.kind = 'waveform'
        self.preview_points = 2048
        self.waveform_hz = 30
        self.frozen = {}
        self._closed = self._closing = False
        self._inflight = None
        self._last_source = None
        self._last_request = self._last_status = 0.0
        self._last_error = ''
        self.latencies = []
        self.ticks = 0
        self._last_tick = None
        self._completion.connect(self._receive, QtCore.Qt.ConnectionType.QueuedConnection)
        self.timer = QtCore.QTimer(self)
        self.timer.setTimerType(QtCore.Qt.TimerType.PreciseTimer)
        self.timer.setInterval(16)
        self.timer.timeout.connect(self._tick)
        self.timer.start()

    def set_kind(self, kind):
        if kind != self.kind:
            source, previous = self.controller.selected_source, self.kind
            self.kind = kind
            self._inflight = None
            if source is not None:
                self.controller.service.views.cancel(lambda key: key == (source.source_id, previous))
        self._last_request = 0

    def observe(self, future, channel='view'):
        ref = weakref.ref(self)
        def complete(done):
            owner = ref()
            if owner is None or owner._closed:
                return
            try:
                value, error = done.result(), None
            except BaseException as exception:
                value, error = None, exception
            try:
                owner._completion.emit((channel, done), value, error)
            except RuntimeError:
                pass  # Window has already been disposed; no scientific work here.
        future.add_done_callback(complete)

    @QtCore.Slot(object, object, object)
    def _receive(self, context, value, error):
        assert_gui_thread()
        if self._closed:
            return
        channel, future = context
        if channel == 'view':
            current = future is self._inflight
            if current:
                self._inflight = None
            if error is not None:
                if current and not isinstance(error, CancelledError) and not self._closing and str(error) != self._last_error:
                    self._last_error = str(error)
                    self.error.emit(str(error))
            elif (current and self.controller.is_current(value.token) and not self._closing
                  and not self.frozen.get((value.token.source_id, value.token.kind), False)):
                self._last_error = ''
                self.view_ready.emit(value)
        else:
            self.operation_ready.emit(channel, (value, error))

    @QtCore.Slot()
    def _tick(self):
        assert_gui_thread()
        if self._closed or self.controller._disposed:
            return
        now = time.monotonic()
        self.ticks += 1
        if self._last_tick is not None:
            self.latencies.append(max(0.0, now - self._last_tick - .016))
            if len(self.latencies) > 4096:
                del self.latencies[:1024]
        self._last_tick = now
        source = self.controller.selected_source
        key = (source, self.controller.generation)
        if key != self._last_source:
            previous = self._last_source
            self._last_source = key
            self._last_error = ''
            if previous and previous[0] is not None:
                self.controller.service.views.cancel(lambda key_: key_[0] == previous[0].source_id)
            self._inflight = None
            self.source_changed.emit(source)
        if now - self._last_status >= .1:
            self._last_status = now
            for name, future in self.controller.completed_operations():
                try:
                    value, error = future.result(), None
                except BaseException as exception:
                    value, error = None, exception
                self.operation_ready.emit(name, (value, error))
            self.status_tick.emit()
        if self._closing or source is None or self.kind == 'events':
            return
        if self.frozen.get((source.source_id, self.kind), False):
            return
        period = 1/self.waveform_hz if self.kind == 'waveform' else .1
        if self._inflight is None and now - self._last_request >= period:
            self._last_request = now
            try:
                self._inflight = self.controller.request_view(self.kind, self.preview_points)
                self.observe(self._inflight)
            except (ValueError, RuntimeError) as error:
                if str(error) != self._last_error:
                    self._last_error = str(error)
                    self.error.emit(str(error))

    def close(self):
        self._closed = True
        self.timer.stop()
