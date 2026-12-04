"""Preferences use plain shared state; QSettings instances belong to I/O workers."""

import threading
from pathlib import Path
from .binding import QtCore, QtWidgets as W


class Preferences:
    def __init__(self, path=None):
        self.path = str(path) if path else None
        self.settings = self
        self._values = {}
        self._dirty = set()
        self._lock = threading.RLock()

    def _store(self):
        return (QtCore.QSettings(self.path, QtCore.QSettings.Format.IniFormat) if self.path else
                QtCore.QSettings('GMA', 'GMA'))

    def read(self):
        store = self._store()
        result = {key: store.value(key) for key in ('geometry', 'splitter', 'theme', 'last_directory', 'waveform_hz')}
        for key in ('geometry', 'splitter'):
            if isinstance(result.get(key), QtCore.QByteArray):
                result[key] = bytes(result[key])
            if not isinstance(result.get(key), bytes) or len(result[key]) > 16384:
                result.pop(key, None)
        try:
            result['waveform_hz'] = int(result.get('waveform_hz'))
            if result['waveform_hz'] not in (10, 20, 30):
                result.pop('waveform_hz')
        except (TypeError, ValueError):
            result.pop('waveform_hz', None)
        if result.get('theme') not in ('system', 'light', 'dark'):
            result.pop('theme', None)
        directory = result.get('last_directory')
        try:
            if not isinstance(directory, str) or not Path(directory).is_dir():
                result.pop('last_directory', None)
        except (OSError, ValueError):
            result.pop('last_directory', None)
        return {key: value for key, value in result.items() if value is not None}

    def adopt(self, values):
        with self._lock:
            for key, value in values.items():
                if key not in self._dirty:
                    self._values[key] = value

    def value(self, key, default=None):
        with self._lock:
            return self._values.get(key, default)

    def setValue(self, key, value):
        with self._lock:
            self._values[key] = value
            self._dirty.add(key)

    def restore(self, window):
        geometry = self.value('geometry')
        if isinstance(geometry, bytes):
            window.restoreGeometry(QtCore.QByteArray(geometry))
        splitter = self.value('splitter')
        if isinstance(splitter, bytes):
            window.splitter.restoreState(QtCore.QByteArray(splitter))
        if not any(screen.availableGeometry().intersects(window.frameGeometry()) for screen in W.QApplication.screens()):
            screen = W.QApplication.primaryScreen().availableGeometry()
            window.move(screen.topLeft() + QtCore.QPoint(30, 30))

    def capture(self, window):
        self.setValue('geometry', bytes(window.saveGeometry()))
        self.setValue('theme', window.theme_name)
        self.setValue('splitter', bytes(window.splitter.saveState()))
        self.setValue('waveform_hz', window.bridge.waveform_hz)

    def write(self):
        store = self._store()
        with self._lock:
            values = dict(self._values)
        for key, value in values.items():
            store.setValue(key, QtCore.QByteArray(value) if isinstance(value, bytes) else value)
        store.sync()
        if store.status() != QtCore.QSettings.Status.NoError:
            raise OSError('Could not save application preferences')
