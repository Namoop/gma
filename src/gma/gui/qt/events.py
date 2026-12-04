"""Virtual table: bounded asynchronous pages, no row widgets or full data copy."""

from collections import OrderedDict
from concurrent.futures import CancelledError
import sys
import weakref

from .binding import QtCore, assert_gui_thread


class EventsModel(QtCore.QAbstractTableModel):
    failed = QtCore.Signal(str)
    page_ready = QtCore.Signal()
    _ready = QtCore.Signal(object, object, object)
    headers = ('Row', 'Capture', 'Elapsed (s)', 'Receipt UTC', 'Height (V)', 'Quality', 'Waveform')

    def __init__(self, controller, parent=None):
        super().__init__(parent)
        self.controller = controller
        self.source = None
        self._rows = 0
        self._epoch = 0
        self._cache = OrderedDict()
        self._bytes = 0
        self._pending = {}
        self._failed_pages = set()
        self.page_size = 1000
        self.closed = False
        self._ready.connect(self._receive, QtCore.Qt.ConnectionType.QueuedConnection)

    def set_source(self, source):
        assert_gui_thread()
        self.beginResetModel()
        self._epoch += 1
        self.source = source
        self._rows = self.controller.service.describe_cached(source).rows if source else 0
        self._cache.clear()
        self._pending.clear()
        self._failed_pages.clear()
        self._bytes = 0
        self.endResetModel()

    def refresh(self):
        if self.source is None:
            return
        count = self.controller.service.describe_cached(self.source).rows
        if count > self._rows:
            self.beginInsertRows(QtCore.QModelIndex(), self._rows, count-1)
            self._rows = count
            self.endInsertRows()
            for page, (rows, size) in list(self._cache.items()):
                if len(rows) < self.page_size:
                    self._cache.pop(page)
                    self._bytes -= size
            if count:
                self.dataChanged.emit(self.index(0, 0), self.index(count-1, len(self.headers)-1))

    def rowCount(self, parent=QtCore.QModelIndex()):
        return 0 if parent.isValid() else self._rows

    def columnCount(self, parent=QtCore.QModelIndex()):
        return len(self.headers)

    def headerData(self, section, orientation, role=QtCore.Qt.ItemDataRole.DisplayRole):
        if role == QtCore.Qt.ItemDataRole.DisplayRole:
            return self.headers[section] if orientation == QtCore.Qt.Orientation.Horizontal else str(section+1)
        return None

    def event_row(self, row):
        if row < 0 or row >= self._rows or self.source != self.controller.selected_source:
            return None
        page, offset = divmod(row, self.page_size)
        cached = self._cache.get(page)
        if cached is None or offset >= len(cached[0]):
            self._fetch(page)
            return None
        self._cache.move_to_end(page)
        return cached[0][offset]

    def data(self, index, role=QtCore.Qt.ItemDataRole.DisplayRole):
        assert_gui_thread()
        if not index.isValid() or role not in (QtCore.Qt.ItemDataRole.DisplayRole, QtCore.Qt.ItemDataRole.ToolTipRole):
            return None
        row = self.event_row(index.row())
        if row is None:
            return '…' if role == QtCore.Qt.ItemDataRole.DisplayRole else None
        values = (row.row_number, row.sequence, row.elapsed_time_s, row.host_received_utc,
                  row.pulse_height_v, ', '.join(row.quality_flags), 'Yes' if row.has_waveform else '—')
        value = values[index.column()]
        if value is None:
            return '—'
        if isinstance(value, float):
            return repr(value) if role == QtCore.Qt.ItemDataRole.ToolTipRole else format(value, '.12g')
        return str(value)

    def _fetch(self, page):
        if (self.closed or self.controller._closing or self.controller._disposed or self.source is None
                or page in self._pending or page in self._failed_pages or len(self._pending) >= 2):
            return
        # Source loading completes on a worker. Qt can paint the old model in
        # the interval before the bridge installs its replacement source.
        with self.controller._lock:
            if self.source != self.controller.selected_source:
                return
            token = self.controller.new_token('events')
            epoch = self._epoch
            try:
                future = self.controller.service.request_events(self.source, token, offset=page*self.page_size, limit=self.page_size)
            except Exception as error:
                self._failed_pages.add(page)
                self.failed.emit(str(error))
                return
        self._pending[page] = future
        reference = weakref.ref(self)
        def complete(done):
            owner = reference()
            if owner is None or owner.closed:
                return
            try:
                payload, error = done.result(), None
            except BaseException as exception:
                payload, error = None, exception
            try:
                owner._ready.emit((page, epoch), payload, error)
            except RuntimeError:
                pass
        future.add_done_callback(complete)

    @QtCore.Slot(object, object, object)
    def _receive(self, context, payload, error):
        assert_gui_thread()
        page, epoch = context
        if self.closed or epoch != self._epoch:
            return
        self._pending.pop(page, None)
        if error is not None:
            if not isinstance(error, CancelledError):
                self._failed_pages.add(page)
                self.failed.emit(str(error))
        elif self.controller.is_current(payload.token):
            size = sum(sys.getsizeof(row) + sys.getsizeof(row.host_received_utc)
                       + sum(sys.getsizeof(flag) for flag in row.quality_flags) + 128 for row in payload.rows)
            if size > 32*1024*1024:
                self._failed_pages.add(page)
                self.failed.emit('Event page exceeds the 32 MiB cache limit')
            else:
                if page in self._cache:
                    self._bytes -= self._cache.pop(page)[1]
                self._cache[page] = (payload.rows, size)
                self._bytes += size
                while len(self._cache) > 5 or self._bytes > 32*1024*1024:
                    _, (_, old_size) = self._cache.popitem(last=False)
                    self._bytes -= old_size
        if self._rows:
            self.dataChanged.emit(self.index(0, 0), self.index(self._rows-1, len(self.headers)-1))
        self.page_ready.emit()
