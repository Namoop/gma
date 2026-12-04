"""Persistent PyQtGraph items consuming already-calculated view payloads."""

import time
import numpy as np

from .binding import QtCore, QtGui, QtWidgets as W, pg, assert_gui_thread


class TimedPlotWidget(pg.PlotWidget):
    def __init__(self, *args, **kwargs):
        self.paint_ms = []
        self.paint_count = 0
        super().__init__(*args, **kwargs)

    def paintEvent(self, event):
        start = time.perf_counter()
        super().paintEvent(event)
        self.paint_ms.append((time.perf_counter() - start)*1000)
        self.paint_count += 1
        if len(self.paint_ms) > 4096:
            del self.paint_ms[:1024]


class PlotPanel(W.QWidget):
    def __init__(self, kind, parent=None):
        super().__init__(parent)
        self.kind = kind
        self.plot = TimedPlotWidget()
        self.plot.setObjectName(f"plot_{kind}")
        self.plot.showGrid(x=True, y=True, alpha=.15)
        self.plot.setMenuEnabled(False)
        self.plot.setClipToView(True)
        self.plot.setLabel('bottom', {'waveform': 'Buffer-relative time', 'histogram': 'Pulse height', 'rate': 'Elapsed time'}[kind],
                           units={'waveform': 's', 'histogram': 'V', 'rate': 's'}[kind])
        self.plot.setLabel('left', {'waveform': 'Voltage', 'histogram': 'Counts', 'rate': 'Capture rate'}[kind],
                           units='V' if kind == 'waveform' else None)
        self.notice = W.QLabel()
        self.notice.setMinimumHeight(20)
        layout = W.QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self.plot, 1)
        footer = W.QHBoxLayout()
        footer.addWidget(self.notice, 1)
        self.cursor_label = W.QLabel()
        footer.addWidget(self.cursor_label)
        layout.addLayout(footer)
        if kind == 'waveform':
            self.plot.addLegend(offset=(-12, 12))
        self.curve = self.plot.plot(pen=pg.mkPen('#3b82f6', width=1), connect='finite',
                                   name='Raw' if kind == 'waveform' else None)
        self.secondary = self.plot.plot(pen=pg.mkPen('#e6a23c', width=1), connect='finite',
                                       name='Processed' if kind == 'waveform' else None)
        self.secondary.setVisible(kind != 'histogram')
        self._last = None
        self.payload = None
        self.logarithmic = False
        self.cpm = False
        self.show_processed = True
        self.overlays = []
        self.current_rate = W.QLabel()
        self.current_rate.setAccessibleName('Current capture rate')
        self.current_rate.setStyleSheet('font-size: 18px; font-weight: 600')
        if kind == 'rate':
            layout.insertWidget(0, self.current_rate)
        self.submission_ms = []
        self.submission_count = 0
        if kind == 'waveform':
            self.cross_x = pg.InfiniteLine(angle=90, movable=False, pen=pg.mkPen('#8b95a5', style=QtCore.Qt.PenStyle.DotLine))
            self.cross_y = pg.InfiniteLine(angle=0, movable=False, pen=pg.mkPen('#8b95a5', style=QtCore.Qt.PenStyle.DotLine))
            self.plot.addItem(self.cross_x, ignoreBounds=True)
            self.plot.addItem(self.cross_y, ignoreBounds=True)
            self.trigger_line = pg.InfiniteLine(angle=0, movable=False, label='Trigger',
                labelOpts={'position': .92}, pen=pg.mkPen('#c87575', style=QtCore.Qt.PenStyle.DashLine))
            self.plot.addItem(self.trigger_line, ignoreBounds=True)
            self.trigger_line.hide()
            self._mouse_proxy = pg.SignalProxy(self.plot.scene().sigMouseMoved, rateLimit=30, slot=self._mouse)

    def _mouse(self, event):
        if self.plot.sceneBoundingRect().contains(event[0]):
            point = self.plot.getViewBox().mapSceneToView(event[0])
            self.cross_x.setPos(point.x())
            self.cross_y.setPos(point.y())
            self.cursor_label.setText(f"Cursor {point.x()*1e6:.6g} µs · {point.y():.8g} V")

    def clear(self):
        self.curve.setData([], [])
        self.secondary.setData([], [])
        for pair in self.overlays:
            for curve in pair:
                curve.setData([], [])
                curve.hide()
        self.current_rate.clear()
        self._last = None
        self.payload = None
        self.notice.clear()
        self.cursor_label.clear()
        if self.kind == 'waveform':
            self.trigger_line.hide()

    def set_trigger(self, level):
        if self.kind == 'waveform':
            self.trigger_line.setVisible(level is not None)
            if level is not None:
                self.trigger_line.setValue(level)

    def fit(self):
        self.plot.getViewBox().autoRange()

    def autoscale(self, enabled):
        self.plot.enableAutoRange(x=enabled, y=enabled)

    def render(self, payload, *, force=False):
        assert_gui_thread()
        self.payload = payload
        snapshot = payload.snapshot
        start = time.perf_counter()
        if self.kind == 'waveform':
            waveform = payload.waveform
            if waveform is None:
                self.clear()
                self.notice.setText('Waveform unavailable')
                return
            traces = payload.waveforms or (waveform,)
            key = (payload.token.source_id, tuple((trace.sequence, trace.raw_indices,
                   trace.processed_indices) for trace in traces), self.show_processed)
            self.notice.setText(' · '.join(filter(None, (
                f"Capture {waveform.sequence}", 'Pending save' if not waveform.persisted else '',
                f'{len(traces)} traces' if len(traces) > 1 else '',
                'Reduced preview' if len(waveform.raw_v) < waveform.original_samples else '',
                'Processed unavailable' if self.show_processed and not waveform.processed_v else '',
                ', '.join(waveform.quality_flags)))))
            if force or key != self._last:
                while len(self.overlays) < len(traces)-1:
                    self.overlays.append(tuple(self.plot.plot(pen=pg.mkPen(color, width=1), connect='finite')
                        for color in ('#3b82f6', '#e6a23c')))
                for index, pair in enumerate(self.overlays):
                    if index >= len(traces)-1:
                        for curve in pair:
                            curve.setData([], [])
                            curve.hide()
                        continue
                    trace = traces[index]
                    for curve, values, indices, color in zip(pair,
                            (trace.raw_v, trace.processed_v), (trace.raw_indices, trace.processed_indices),
                            ('#3b82f6', '#e6a23c')):
                        tint = QtGui.QColor(color)
                        tint.setAlphaF(.15+.55*(index+1)/len(traces))
                        curve.setPen(pg.mkPen(tint, width=1))
                        curve.setData((np.asarray(indices)-trace.original_samples//2)*trace.sample_interval_s,
                                      np.asarray(values))
                        curve.setVisible(bool(values) and (curve is pair[0] or self.show_processed))
                x = (np.asarray(waveform.raw_indices) - waveform.original_samples // 2) * waveform.sample_interval_s
                self.curve.setData(x, np.asarray(waveform.raw_v))
                xp = (np.asarray(waveform.processed_indices) - waveform.original_samples // 2) * waveform.sample_interval_s
                self.secondary.setData(xp, np.asarray(waveform.processed_v))
                self.secondary.setVisible(self.show_processed and bool(waveform.processed_v))
        elif self.kind == 'histogram':
            key = (payload.token.source_id, snapshot.histogram_edges_v, snapshot.histogram_counts, self.logarithmic)
            self.notice.setText(f"Underflow {snapshot.underflow:,} · Overflow {snapshot.overflow:,}")
            if force or key != self._last:
                values = np.asarray(snapshot.histogram_counts, dtype=float)
                if self.logarithmic:
                    values[values == 0] = np.nan
                self.plot.setLogMode(y=self.logarithmic)
                self.curve.setData(np.asarray(snapshot.histogram_edges_v), values, stepMode='center',
                                   fillLevel=None if self.logarithmic else 0,
                                   brush=None if self.logarithmic else pg.mkBrush(59, 130, 246, 70))
        else:
            bins = snapshot.rate_bins
            key = (payload.token.source_id, bins, self.cpm)
            self.plot.setLabel('left', 'Capture rate', units='CPM' if self.cpm else 'CPS')
            self.current_rate.setText(f'{bins[-1].cps*(60 if self.cpm else 1):.8g} '
                f'{"CPM" if self.cpm else "CPS"}' if bins else '—')
            self.notice.setText('Exposure unavailable' if snapshot.elapsed_time_s is None else
                                'Partial bin' if bins and bins[-1].provisional else '')
            if force or key != self._last:
                factor = 60 if self.cpm else 1
                if bins:
                    x = [b.start_s for b in bins] + [bins[-1].start_s + bins[-1].exposure_s]
                    y = [b.cps*factor for b in bins]
                    self.curve.setData(x, [*y, y[-1]], stepMode='left')
                    if bins[-1].provisional:
                        self.secondary.setData(x[-2:], [y[-1], y[-1]])
                    else:
                        self.secondary.setData([], [])
                else:
                    self.curve.setData([], [])
                    self.secondary.setData([], [])
        self._last = key
        self.submission_ms.append((time.perf_counter() - start)*1000)
        self.submission_count += 1
        if len(self.submission_ms) > 4096:
            del self.submission_ms[:1024]

    def theme(self, palette):
        self.plot.setBackground(palette.color(QtGui.QPalette.ColorRole.Base))
        color = palette.color(QtGui.QPalette.ColorRole.Text)
        for name in ('bottom', 'left'):
            self.plot.getAxis(name).setTextPen(color)
            self.plot.getAxis(name).setPen(color)
