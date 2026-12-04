"""Exercise the installed Qt entry point, high DPI, and clean termination.

Contains no source-path injection: run from outside the checkout after installing
the wheel. POSIX sends SIGTERM during acquisition; Windows uses window close.
"""
import argparse
import json
import os
from pathlib import Path
import signal
import sqlite3
import tempfile
import time

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument('--scale', default='2')
args = parser.parse_args()
os.environ['QT_QPA_PLATFORM'] = 'offscreen'
os.environ['QT_QPA_PLATFORMTHEME'] = ''
os.environ['QT_QPA_PLATFORMTHEME_QT6'] = ''
os.environ['QT_STYLE_OVERRIDE'] = 'Fusion'
os.environ['QT_SCALE_FACTOR'] = args.scale

import numpy as np
from gma.errors import CaptureCancelled
from gma.gui.app import MainWindow, main
from gma.gui.qt.binding import QtCore, QtWidgets as W
from gma.models import DeviceCapture


class Device:
    def configure(self, config):
        self.config = config
        return config

    def capture(self, cancel, timeout_s):
        if cancel.wait(.01):
            raise CaptureCancelled()
        samples = np.zeros(self.config.buffer_samples)
        samples[len(samples)//2] = .75
        return DeviceCapture(samples, time.monotonic())

    def close(self):
        pass


app = W.QApplication([])
windows = []
with tempfile.TemporaryDirectory(prefix='gma-installed-qt-') as temporary:
    directory = Path(temporary)
    recording = directory/'signal.sqlite'

    def start():
        window = next(w for w in app.topLevelWidgets() if isinstance(w, MainWindow))
        windows.append(window)
        window.resize(1024, 700)
        window.output_path.setText(str(recording))
        window.start_action.trigger()

    def stop():
        if os.name == 'posix':
            os.kill(os.getpid(), signal.SIGTERM)
        else:
            windows[0].close()

    QtCore.QTimer.singleShot(100, start)
    QtCore.QTimer.singleShot(600, stop)
    assert main(device_factory=Device, backend_label='MOCK', preferences_path=directory/'preferences.ini') == 0
    window = windows[0]
    assert window._closed and window.controller._disposed
    status = window.controller.session.status()
    assert status.received > 0 and status.received == status.committed and not status.errors
    assert window.devicePixelRatioF() >= float(args.scale)
    with sqlite3.connect(recording) as db:
        assert db.execute('SELECT COUNT(*) FROM events').fetchone()[0] == status.committed
        assert db.execute('SELECT state FROM run').fetchone()[0] == 'completed'
    print(json.dumps({'module': main.__module__, 'scale': window.devicePixelRatioF(),
                      'received': status.received, 'committed': status.committed, 'closed': window._closed}))
