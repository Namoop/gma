"""Opt-in Qt desktop acceptance test. Synthetic device; never opens an SDK.

Run with a display: python tests/desktop/smoke.py --preview /tmp/gma-desktop.png
"""
import argparse
from pathlib import Path
import sys
import tempfile
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
import numpy as np
from gma.errors import EndOfStream
from gma.gui.qt.binding import QtWidgets as W
from gma.gui.qt.window import MainWindow
from gma.models import AcquisitionConfig, DeviceCapture, RunConfig


class FiniteDevice:
    def __init__(self):
        self.frames = iter((.2, .7, .8))

    def configure(self, requested):
        return requested

    def capture(self, cancel, timeout_s):
        try:
            height = next(self.frames)
        except StopIteration:
            raise EndOfStream()
        return DeviceCapture(np.array([0., height, 0., 0.]), time.monotonic())

    def close(self):
        pass


def pump(app, predicate, timeout=10):
    deadline = time.monotonic()+timeout
    while not predicate():
        app.processEvents()
        if time.monotonic() >= deadline:
            raise AssertionError("Qt desktop operation timed out")
        time.sleep(.005)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--preview", type=Path)
    args = parser.parse_args()
    app = W.QApplication([])
    app.setQuitOnLastWindowClosed(False)
    with tempfile.TemporaryDirectory(prefix="gma-desktop-") as temporary:
        directory = Path(temporary)
        window = MainWindow(device_factory=FiniteDevice, backend_label="MOCK",
                            preferences_path=directory/"preferences.ini")
        window.show()
        config = RunConfig(acquisition=AcquisitionConfig(buffer_samples=4, sample_rate_hz=1000),
                           histogram_edges_v=(0., .5, 1.))
        window.load_settings(config)
        window.output_path.setText(str(directory/"first.sqlite"))
        try:
            window.start()
            pump(app, lambda: window.controller.session is not None and window.controller.session.done())
            assert window.controller.session.status().committed == 3
            first_id = window.controller.session.status().run_id
            pump(app, lambda: window.plots[0].payload is not None)
            assert window.plots[0].payload.waveform.raw_v == (0., .8, 0., 0.)
            window.tabs.setCurrentIndex(1)
            pump(app, lambda: window.plots[1].payload is not None)
            assert window.plots[1].payload.snapshot.histogram_counts == (1, 2)
            if args.preview:
                for _ in range(10):
                    app.processEvents()
                    time.sleep(.02)
                assert window.grab().save(str(args.preview))
            window.tabs.setCurrentIndex(2)
            pump(app, lambda: window.plots[2].payload is not None)
            assert window.plots[2].payload.snapshot.rate_bins
            window.tabs.setCurrentIndex(3)
            pump(app, lambda: window.events_model.rowCount() == 3)
            exported = window.controller.export(directory/"events.csv")
            pump(app, exported.done)
            assert exported.result() == 3
            opened = window.controller.load(directory/"first.sqlite")
            pump(app, opened.done)
            opened.result()
            imported = window.controller.import_csv(directory/"events.csv", config=config, duration_s=3)
            pump(app, imported.done)
            imported.result()
            assert window.controller.snapshot().histogram_counts == (1, 2)
            window.new_run()
            window.output_path.setText(str(directory/"second.sqlite"))
            window.start()
            pump(app, lambda: window.controller.session.status().run_id != first_id and window.controller.session.done())
            assert window.controller.session.status().committed == 3
            assert not window._error_history, window._error_history
            window.close()
            pump(app, lambda: window._closed)
        finally:
            if not window._closed:
                window.controller.shutdown()
    print("Qt desktop passed: settings, capture, all tabs, CSV export/import, reopen, fresh run, asynchronous close.")


if __name__ == "__main__":
    main()
