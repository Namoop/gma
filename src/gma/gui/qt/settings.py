"""Precision-preserving unit inputs bound to validated headless configuration."""

from dataclasses import replace
from decimal import Decimal
import math

from gma.models import AcquisitionConfig, ProcessingConfig, RunConfig, regular_histogram_edges, samples_for_duration
from gma.views.models import ViewSpec
from .binding import QtCore, QtGui, QtWidgets as W


class FocusCombo(W.QComboBox):
    def wheelEvent(self, event):
        if self.hasFocus():
            super().wheelEvent(event)
        else:
            event.ignore()


class FocusSpin(W.QSpinBox):
    def wheelEvent(self, event):
        if self.hasFocus():
            super().wheelEvent(event)
        else:
            event.ignore()


class NumberEdit(W.QWidget):
    changed = QtCore.Signal()
    committed = QtCore.Signal()

    def __init__(self, units=(('', 1.0),), parent=None):
        super().__init__(parent)
        self.units = units
        self._scale = units[0][1]
        self._canonical = None
        self._formatting = False
        layout = W.QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(4)
        self.edit = W.QLineEdit()
        self.edit.setMinimumWidth(65)
        self.unit = FocusCombo()
        self.unit.setFocusPolicy(QtCore.Qt.FocusPolicy.StrongFocus)
        self.unit.addItems([label for label, scale in units])
        self.unit.setMaximumWidth(66)
        layout.addWidget(self.edit, 1)
        if len(units) > 1 or units[0][0]:
            layout.addWidget(self.unit)
        self.edit.textChanged.connect(self._text_changed)
        self.edit.editingFinished.connect(self.committed)
        self.unit.currentIndexChanged.connect(self._unit_changed)

    def _unit_changed(self, index):
        new_scale = self.units[index][1]
        try:
            value = self.value()
        except ValueError:
            value = None
        self._scale = new_scale
        if value is not None:
            self.setValue(value)
        self.changed.emit()
        self.committed.emit()

    def value(self):
        value = self._canonical if self._canonical is not None else float(self.edit.text()) * self._scale
        if not math.isfinite(value):
            raise ValueError("enter a finite number")
        return value

    def setValue(self, value):
        self._canonical = float(value)
        self._formatting = True
        # SI prefixes are decimal powers. Avoid displaying conversion artifacts
        # such as 4000.0000000000005 µs while retaining the exact canonical float.
        scaled = (Decimal(str(float(value))) / Decimal(str(float(self._scale)))).normalize()
        self.edit.setText(format(scaled, 'f') if scaled.is_zero() or -4 <= scaled.adjusted() <9 else str(scaled))
        self._formatting = False

    def _text_changed(self):
        if not self._formatting:
            self._canonical = None
        self.changed.emit()

    def choose_unit(self, label):
        self.unit.setCurrentText(label)


HZ = (("Hz", 1), ("kHz", 1e3), ("MHz", 1e6))
VOLTS = (("V", 1), ("mV", 1e-3))
SECONDS = (("s", 1), ("ms", 1e-3), ("µs", 1e-6), ("ns", 1e-9))


def spin(minimum, maximum):
    widget = FocusSpin()
    widget.setRange(minimum, maximum)
    widget.setKeyboardTracking(False)
    widget.setFocusPolicy(QtCore.Qt.FocusPolicy.StrongFocus)
    return widget


def combo(items):
    widget = FocusCombo()
    widget.addItems(items)
    widget.setFocusPolicy(QtCore.Qt.FocusPolicy.StrongFocus)
    return widget


class RunSettings(W.QWidget):
    changed = QtCore.Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        layout = W.QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        self.fields = {}
        self.groups = []
        for title, definitions in (
            ("Acquisition", (("channel", "Channel", combo(["C1", "C2"])),
                ("sample_rate", "Sample rate", NumberEdit(HZ)),
                ("samples", "Samples", spin(2, 10_000_000)),
                ("time_base", "Time base", NumberEdit(SECONDS)),
                ("range", "Range, p-p", NumberEdit(VOLTS)), ("offset", "Offset", NumberEdit(VOLTS)))),
            ("Trigger", (("trigger", "Level", NumberEdit(VOLTS)),
                ("slope", "Edge", combo(["rise", "fall"])))),
            ("Processing", (("polarity", "Polarity", combo(["positive", "negative"])),
                ("height_mode", "Height", combo(["maximum", "baseline"])),
                ("baseline", "Baseline samples", spin(1, 10_000_000)),
                ("filter", "Bandpass", W.QCheckBox()),
                ("low", "Low cutoff", NumberEdit(HZ)), ("high", "High cutoff", NumberEdit(HZ)),
                ("order", "Filter order", spin(1, 32)))),
            ("Recording", (("retain", "Raw captures", W.QCheckBox()),)),
        ):
            group = W.QGroupBox(title)
            form = W.QFormLayout(group)
            form.setFieldGrowthPolicy(W.QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
            for key, label, widget in definitions:
                self.fields[key] = widget
                widget.setObjectName(f"run_{key}")
                widget.setAccessibleName(label)
                form.addRow(label, widget)
                if isinstance(widget, NumberEdit):
                    widget.changed.connect(self._changed)
                elif isinstance(widget, W.QComboBox):
                    widget.currentIndexChanged.connect(self._changed)
                elif isinstance(widget, W.QCheckBox):
                    widget.toggled.connect(self._changed)
                else:
                    widget.valueChanged.connect(self._changed)
            layout.addWidget(group)
            self.groups.append(group)
        self.error = W.QLabel()
        self.error.setWordWrap(True)
        self.error.setStyleSheet("color: #d34b45")
        layout.addWidget(self.error)
        self._loading = False
        self._syncing_duration = False
        self._duration_dirty = False
        self.base = RunConfig()
        self.fields['sample_rate'].choose_unit('MHz')
        self.fields['low'].choose_unit('MHz')
        self.fields['high'].choose_unit('MHz')
        self.fields['time_base'].choose_unit('µs')
        self.fields['time_base'].changed.connect(self._duration_edited)
        self.fields['time_base'].committed.connect(self.commit_duration)
        self.fields['sample_rate'].changed.connect(self._sync_duration)
        self.fields['samples'].valueChanged.connect(self._sync_duration)
        self.load(self.base)

    def load(self, config):
        # A preset must never be silently clamped by a Qt editor's bounds.
        for key, value in (("samples", config.acquisition.buffer_samples),
                           ("baseline", config.processing.baseline_samples),
                           ("order", config.processing.filter_order)):
            if not self.fields[key].minimum() <= value <= self.fields[key].maximum():
                raise ValueError(f'{key} is outside this editor\'s supported range')
        self._loading = True
        self.base = config
        a, p = config.acquisition, config.processing
        for key, value in {"sample_rate": a.sample_rate_hz, "range": a.range_v, "offset": a.offset_v,
                           "trigger": a.trigger_level_v, "low": (p.bandpass_hz or (1e6, 10e6))[0],
                           "high": (p.bandpass_hz or (1e6, 10e6))[1], "samples": a.buffer_samples,
                           "baseline": p.baseline_samples, "order": p.filter_order}.items():
            self.fields[key].setValue(value)
        for key, value in {"channel": f"C{a.channel+1}", "slope": a.trigger_slope,
                           "polarity": "positive" if p.polarity == 1 else "negative", "height_mode": p.height_mode}.items():
            if self.fields[key].findText(value) < 0:
                self.fields[key].addItem(value)
            self.fields[key].setCurrentText(value)
        self.fields['filter'].setChecked(p.bandpass_hz is not None)
        self.fields['retain'].setChecked(config.retain_waveforms)
        self._loading = False
        self._sync_duration()
        self._changed()

    def _duration_edited(self):
        if not self._loading and not self._syncing_duration:
            self._duration_dirty = True
            self._changed()

    def _sync_duration(self, *_):
        if self._loading:
            return
        try:
            rate = self.fields['sample_rate'].value()
            if rate <= 0:
                return
        except ValueError:
            return
        self._syncing_duration = True
        self._duration_dirty = False
        self.fields['time_base'].setValue(self.fields['samples'].value()/rate)
        self._syncing_duration = False

    def commit_duration(self):
        if not self._duration_dirty:
            return
        try:
            count = samples_for_duration(self.fields['sample_rate'].value(), self.fields['time_base'].value())
            editor = self.fields['samples']
            if not editor.minimum() <= count <= editor.maximum():
                raise ValueError('time base is outside this editor\'s supported sample range')
            editor.setValue(count)
            self._sync_duration()
        except ValueError as error:
            self.error.setText(str(error))
            self.changed.emit()

    def configuration(self):
        f = self.fields
        duration = f['time_base'].value()
        count = samples_for_duration(f['sample_rate'].value(), duration) if self._duration_dirty else f['samples'].value()
        if not f['samples'].minimum() <= count <= f['samples'].maximum():
            raise ValueError('time base is outside this editor\'s supported sample range')
        a = replace(self.base.acquisition, channel=int(f['channel'].currentText()[1:])-1,
            sample_rate_hz=f['sample_rate'].value(), buffer_samples=count,
            range_v=f['range'].value(), offset_v=f['offset'].value(),
            trigger_level_v=f['trigger'].value(), trigger_slope=f['slope'].currentText())
        p = ProcessingConfig(height_mode=f['height_mode'].currentText(),
            polarity=1 if f['polarity'].currentText() == 'positive' else -1,
            baseline_samples=f['baseline'].value(), filter_order=f['order'].value(),
            bandpass_hz=(f['low'].value(), f['high'].value()) if f['filter'].isChecked() else None)
        return replace(self.base, acquisition=a, processing=p, retain_waveforms=f['retain'].isChecked())

    def _changed(self, *args):
        if self._loading:
            return
        enabled = self.fields['filter'].isChecked()
        for key in ('low', 'high', 'order'):
            self.fields[key].setEnabled(enabled)
        self.fields['baseline'].setEnabled(self.fields['height_mode'].currentText() == 'baseline')
        try:
            self.configuration()
            self.error.clear()
        except (ValueError, TypeError) as error:
            self.error.setText(str(error))
        self.changed.emit()


class ViewSettings(W.QGroupBox):
    changed = QtCore.Signal()
    duration_changed = QtCore.Signal(object)

    def __init__(self, parent=None):
        super().__init__("Display", parent)
        form = W.QFormLayout(self)
        self.minimum, self.maximum = NumberEdit(VOLTS), NumberEdit(VOLTS)
        self.bins, self.history = spin(1, 10000), spin(1, 10000)
        self.interval = NumberEdit(SECONDS)
        self.duration = NumberEdit(SECONDS)
        self.duration.edit.setPlaceholderText("Unknown")
        self.duration_label = W.QLabel("CSV duration")
        self.error = W.QLabel()
        self.error.setWordWrap(True)
        self.error.setStyleSheet("color: #d34b45")
        for label, widget in (("Histogram min", self.minimum), ("Histogram max", self.maximum),
                              ("Bins", self.bins), ("Rate interval", self.interval), ("Rate history", self.history)):
            form.addRow(label, widget)
            (widget.committed if isinstance(widget, NumberEdit) else widget.valueChanged).connect(self._changed)
        form.addRow(self.duration_label, self.duration)
        form.addRow(self.error)
        self.duration.committed.connect(self._duration_changed)
        self._loading = False
        self.edges = RunConfig().histogram_edges_v
        self.load(ViewSpec(), False, None)

    def load(self, spec, csv, duration, has_timing=True):
        self._loading = True
        self.edges = spec.histogram_edges_v
        self.minimum.setValue(self.edges[0])
        self.maximum.setValue(self.edges[-1])
        self.bins.setValue(len(self.edges)-1)
        self.history.setValue(spec.rate_history_bins)
        self.interval.setValue(spec.rate_bin_s)
        self.duration_label.setVisible(csv)
        self.duration.setVisible(csv)
        self.duration.setEnabled(has_timing)
        self.duration.edit.setPlaceholderText('Unknown' if has_timing else 'Unavailable')
        if duration is None:
            self.duration.edit.clear()
        else:
            self.duration.setValue(duration)
        self.error.clear()
        self._loading = False

    def values(self):
        low, high, bins = self.minimum.value(), self.maximum.value(), self.bins.value()
        edges = self.edges if (low, high, bins) == (self.edges[0], self.edges[-1], len(self.edges)-1) else regular_histogram_edges(low, high, bins)
        spec = ViewSpec(histogram_edges_v=edges, rate_bin_s=self.interval.value(), rate_history_bins=self.history.value())
        return {"histogram_edges_v": spec.histogram_edges_v, "rate_bin_s": spec.rate_bin_s,
                "rate_history_bins": spec.rate_history_bins}

    def _changed(self, *args):
        if not self._loading:
            try:
                self.values()
                self.error.clear()
                self.changed.emit()
            except (ValueError, TypeError) as error:
                self.error.setText(str(error))

    def _duration_changed(self):
        if not self._loading:
            try:
                value = None if not self.duration.edit.text().strip() else self.duration.value()
                self.duration_changed.emit(value)
            except ValueError as error:
                self.error.setText(str(error))
