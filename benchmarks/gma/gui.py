"""CPU-rendered Qt endurance exercise. Synthetic input, never opens hardware.

Run with the GUI extra installed: python benchmarks/gma/gui.py --seconds 1800
"""

import argparse
from dataclasses import replace
import json
import os
from pathlib import Path
import platform
import sqlite3
import sys
import tempfile
import time

os.environ['QT_QPA_PLATFORM'] = 'offscreen'
os.environ['QT_QPA_PLATFORMTHEME'] = ''
os.environ['QT_QPA_PLATFORMTHEME_QT6'] = ''
os.environ['QT_STYLE_OVERRIDE'] = 'Fusion'
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'src'))

import numpy as np
from gma.errors import CaptureCancelled
from gma.gui.qt.binding import QtWidgets as W
from gma.gui.qt.window import MainWindow
from gma.models import AcquisitionConfig, DeviceCapture, RunConfig
from gma.storage.run_store import RunStore


class Device:
    def configure(self, config):
        self.config = config
        self.samples = np.zeros(config.buffer_samples)
        self.samples[len(self.samples)//2] = .75
        return config

    def capture(self, cancel, timeout_s):
        if cancel.wait(.02):
            raise CaptureCancelled()
        return DeviceCapture(self.samples.copy(), time.monotonic())

    def close(self):
        pass


class Distribution:
    """Fixed 10,001 counters: full-run percentiles without retaining samples."""
    def __init__(self):
        self.counts = np.zeros(10001, dtype=np.int64)
        self.maximum = 0.

    def add(self, values, scale=1):
        if values:
            values = np.asarray(values)*scale
            self.maximum = max(self.maximum, float(values.max()))
            self.counts += np.bincount(np.minimum(10000, (values*10).astype(int)), minlength=10001)

    def report(self):
        total = int(self.counts.sum())
        cumulative = self.counts.cumsum()
        return {'samples': total, 'p95_ms': float(np.searchsorted(cumulative, total*.95)/10),
                'p99_ms': float(np.searchsorted(cumulative, total*.99)/10), 'maximum_ms': self.maximum}


def pump(app, predicate, timeout=30):
    deadline = time.monotonic()+timeout
    while not predicate():
        app.processEvents()
        if time.monotonic() > deadline:
            raise TimeoutError('Qt benchmark operation timed out')
        time.sleep(.002)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--seconds', type=float, default=1800)
    parser.add_argument('--report', type=Path, default=Path('/tmp/gma-gui-endurance.json'))
    args = parser.parse_args()
    app = W.QApplication.instance() or W.QApplication([])
    app.setQuitOnLastWindowClosed(False)
    with tempfile.TemporaryDirectory(prefix='gma-qt-endurance-') as temporary:
        directory = Path(temporary)
        config = RunConfig(acquisition=AcquisitionConfig(buffer_samples=500), retain_waveforms=False)
        million = directory/'million.sqlite'
        store = RunStore(million, 'benchmark-million', config, config.acquisition, '2026-12-04T00:00:00+00:00')
        with store.connection:
            store.connection.executemany('INSERT INTO events VALUES (?,?,?,?,?,?,?)',
                ((i, i/1000, '2026-12-04T00:00:00+00:00', 'host_receipt', .75, '[]', None)
                 for i in range(1, 1_000_001)))
            store.connection.execute("UPDATE run SET state='completed',elapsed_time_s=1001")
        store.close()
        window = MainWindow(device_factory=Device, backend_label='MOCK', preferences_path=directory/'preferences.ini')
        window.show()
        opened = window.controller.load(million)
        pump(app, opened.done)
        opened.result()
        historical = window.controller.selected_source
        window.new_run()
        window.run_settings.load(config)
        window.output_path.setText(str(directory/'small.sqlite'))
        window.start()
        pump(app, lambda: window.controller.session is not None and window.controller.session.status().committed > 0)
        start = time.monotonic()
        next_sample = next_action = start
        phase = 0
        sessions = []
        rss = []
        distributions = {name: Distribution() for name in ('dispatch_delay', 'submission', 'paint')}
        export = None
        exports = 0
        action = 0
        try:
            while time.monotonic()-start < args.seconds:
                app.processEvents()
                now = time.monotonic()
                if now >= next_sample:
                    next_sample = now+1
                    distributions['dispatch_delay'].add(window.bridge.latencies, 1000)
                    window.bridge.latencies.clear()
                    for panel in [*window.plots, window.event_preview]:
                        distributions['submission'].add(panel.submission_ms)
                        distributions['paint'].add(panel.plot.paint_ms)
                        panel.submission_ms.clear()
                        panel.plot.paint_ms.clear()
                    if Path('/proc/self/statm').exists():
                        rss.append((now-start, int(Path('/proc/self/statm').read_text().split()[1])*os.sysconf('SC_PAGE_SIZE')))
                    if export is not None and export.done():
                        export.result()
                        exports += 1
                        export = None
                if phase == 0 and now-start >= args.seconds/2:
                    window.stop()
                    pump(app, window.controller.session.done)
                    sessions.append(window.controller.session)
                    window.new_run()
                    window.run_settings.load(replace(config, acquisition=replace(config.acquisition, buffer_samples=65536)))
                    window.output_path.setText(str(directory/'large.sqlite'))
                    window.start()
                    phase = 1
                if now >= next_action:
                    next_action = now+2
                    source = historical if action % 8 >= 4 else window.controller.live_source
                    window.controller.select(source)
                    tab = action % 4
                    window.tabs.setCurrentIndex(tab)
                    window.view_settings.bins.setValue((100, 1000, 10000)[action % 3])
                    if tab == 3 and window.events_model.rowCount():
                        row = (action*7919) % window.events_model.rowCount()
                        window.table.scrollTo(window.events_model.index(row, 0))
                    if action % 30 == 0 and export is None:
                        # Exercise an overlapping slow file job without delaying Qt.
                        def slow_export(cancel, source=source):
                            for _ in range(20):
                                cancel.check()
                                time.sleep(.05)
                            return window.controller.service.export_source(source, directory/'export.csv').result(30)
                        export = window.controller.background('benchmark slow export', slow_export)
                    action += 1
                    if action % 30 == 0:
                        print(json.dumps({'elapsed_s': round(now-start), 'phase': phase,
                            'committed': window.controller.session.status().committed,
                            'rss_mib': round(rss[-1][1]/2**20, 1) if rss else None}), flush=True)
                time.sleep(.002)
            window.stop()
            pump(app, window.controller.session.done)
            sessions.append(window.controller.session)
            if export:
                pump(app, export.done)
                export.result()
                exports += 1
            status = [s.status() for s in sessions]
            assert all(s.received == s.committed and not s.errors and s.pending_recovery == 0 for s in status)
            assert window.events_model._bytes <= 32*1024*1024
            assert len(window.events_model._cache) <= 5
            assert not window._error_history, window._error_history
            window.close()
            pump(app, lambda: window._closed)
        finally:
            if not window._closed:
                window.controller.shutdown()
        reports = {name: distribution.report() for name, distribution in distributions.items()}
        warmed = [value for elapsed, value in rss if elapsed >= min(120, args.seconds/4)]
        report = {'duration_s': time.monotonic()-start, 'platform': platform.platform(),
            'python': platform.python_version(), 'rendering': 'Qt offscreen, CPU, Fusion',
            'buffer_samples': [500, 65536], 'histogram_bins': [100, 1000, 10000], 'historical_rows': 1_000_000,
            'captures': [s.committed for s in status], 'exports': exports, 'metrics': reports,
            'rss_start_mib': rss[0][1]/2**20 if rss else None,
            'rss_warm_start_mib': warmed[0]/2**20 if warmed else None,
            'rss_final_mib': rss[-1][1]/2**20 if rss else None,
            'rss_peak_mib': max(warmed)/2**20 if warmed else None,
            'targets_met': reports['submission']['p95_ms'] < 16 and reports['dispatch_delay']['p95_ms'] < 50
                           and reports['dispatch_delay']['p99_ms'] < 100}
        args.report.write_text(json.dumps(report, indent=2)+'\n')
        print(json.dumps(report, indent=2), flush=True)


if __name__ == '__main__':
    main()
