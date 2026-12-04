import os

# Deterministic CPU rendering in CI; never load the host's GTK display theme.
os.environ['QT_QPA_PLATFORM'] = 'offscreen'
os.environ['QT_QPA_PLATFORMTHEME'] = ''
os.environ['QT_QPA_PLATFORMTHEME_QT6'] = ''
os.environ['QT_STYLE_OVERRIDE'] = 'Fusion'
os.environ['PYTEST_QT_API'] = 'pyside6'
os.environ['PYQTGRAPH_QT_LIB'] = 'PySide6'

import time
import numpy as np
import pytest

from gma.errors import CaptureCancelled, EndOfStream
from gma.models import DeviceCapture


class PulseDevice:
    def __init__(self, count=6):
        self.count = count
        self.sent = 0
        self.closed = False

    def configure(self, requested):
        self.config = requested
        return requested

    def capture(self, cancel, timeout_s):
        if self.count is not None and self.sent >= self.count:
            raise EndOfStream()
        if cancel.wait(.005):
            raise CaptureCancelled()
        self.sent += 1
        samples = np.zeros(self.config.buffer_samples)
        samples[len(samples)//2] = .75
        return DeviceCapture(samples, time.monotonic())

    def close(self):
        self.closed = True


@pytest.fixture
def pulse_device():
    return PulseDevice


@pytest.fixture
def window(qtbot, qapp, tmp_path, request):
    from gma.gui.qt.window import MainWindow
    qapp.setQuitOnLastWindowClosed(False)
    count = getattr(request, 'param', 6)
    widget = MainWindow(device_factory=lambda: PulseDevice(count), backend_label='MOCK',
                        preferences_path=tmp_path / 'preferences.ini')
    def close_window(widget):
        if not widget._closed:
            widget.close()
            qtbot.waitUntil(lambda: widget._closed or (widget.controller.session is not None
                             and widget.controller.session.done() and widget.controller.session.status().pending_recovery > 0), timeout=7000)
            if not widget._closed:
                for dialog in tuple(widget._dialogs):
                    dialog.close()
                widget.controller.begin_shutdown(discard=True).result(5)
                widget._allow_close = True
                widget.close()
    # pytest-qt otherwise schedules deleteLater immediately after close(), before
    # an asynchronous scientific shutdown has had a chance to finish.
    qtbot.addWidget(widget, before_close_func=close_window)
    widget.output_path.setText(str(tmp_path / 'run.sqlite'))
    widget.show()
    yield widget
    close_window(widget)
