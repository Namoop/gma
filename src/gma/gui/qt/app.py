"""Explicit Qt application entry point; importing headless APIs never loads it."""

import sys
import signal
import threading

from .binding import QtWidgets as W
from .window import MainWindow


def main(*, device_factory=None, backend_label=None, preferences_path=None):
    application = W.QApplication.instance() or W.QApplication(sys.argv[:1])
    application.setApplicationName('GMA')
    application.setOrganizationName('GMA')
    window = MainWindow(device_factory=device_factory, backend_label=backend_label,
                        preferences_path=preferences_path)
    window.show()
    previous = {}
    if threading.current_thread() is threading.main_thread():
        for signum in (signal.SIGINT, signal.SIGTERM):
            previous[signum] = signal.signal(signum, lambda *_: window.close())
    try:
        return application.exec()
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, handler)


if __name__ == '__main__':
    raise SystemExit(main())
