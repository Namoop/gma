"""Desktop workspace. Widgets submit commands and render immutable headless data."""

from concurrent.futures import CancelledError
from dataclasses import asdict, replace
from datetime import datetime
import json
import os
from pathlib import Path
import tempfile
import time
from uuid import uuid4

from gma.config import config_json, load_config
from gma.devices.waveforms import WaveFormsDevice, discover, load_native_dwf
from gma.gui.controller import Controller
from gma.models import RunConfig
from gma.views.models import SourceKind, ViewSpec
from .binding import QtCore, QtGui, QtWidgets as W, assert_gui_thread
from .bridge import Bridge
from .events import EventsModel
from .plots import PlotPanel
from .preferences import Preferences
from .layout import build_actions, build_window
from .settings import RunSettings, ViewSettings
from .theme import palette_for


def atomic_bytes(path, value, cancel, destination_guard=None):
    path = Path(path)
    if destination_guard is not None:
        destination_guard(path)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as handle:
            temporary = Path(handle.name)
            if callable(value):
                handle.close()
                value(temporary)
                with temporary.open('ab') as written:
                    written.flush()
                    os.fsync(written.fileno())
            else:
                handle.write(value)
                handle.flush()
                os.fsync(handle.fileno())
        cancel.check()
        os.replace(temporary, path)
        temporary = None
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


class MainWindow(W.QMainWindow):
    def __init__(self, *, device_factory=None, backend_label=None, preferences_path=None,
                 controller=None):
        super().__init__()
        application = W.QApplication.instance()
        if application.property('gmaOriginalPalette') is None:
            application.setProperty('gmaOriginalPalette', QtGui.QPalette(application.palette()))
        W.QApplication.instance().setStyle('Fusion')
        self.setWindowTitle('GMA')
        self.resize(1200, 800)
        self.setMinimumSize(1024, 700)
        self._native = device_factory is None and controller is None
        self._device_index = -1
        self._available = not self._native
        self._discovering = False
        self.backend_label = backend_label or ('Native' if self._native else 'External device')
        self.controller = controller or Controller(
            device_factory or (lambda: WaveFormsDevice(device_index=self._device_index)), backend_label=self.backend_label)
        self.preferences = Preferences(preferences_path)
        self.theme_name = 'system'
        self._closed = self._allow_close = self._closing = False
        self._draft_mode = True
        self._error_history = []
        self._seen_errors = set()
        self._dialogs = []
        self._last_sources = ()
        self._last_diagnostics = 0
        self._ranges = {}
        self._selected_event = None
        self._constructed_at = time.monotonic()
        self.bridge = Bridge(self.controller, self)
        self._build_actions()
        self._build_window()
        W.QApplication.instance().paletteChanged.connect(self._palette_changed)
        W.QApplication.styleHints().colorSchemeChanged.connect(self._system_scheme_changed)
        self.bridge.source_changed.connect(self._source_changed)
        self.bridge.view_ready.connect(self._render)
        self.bridge.error.connect(self._show_error)
        self.bridge.operation_ready.connect(self._operation)
        self.bridge.status_tick.connect(self._status)
        self.set_theme('system', persist=False)
        self.output_path.setText(self._suggest_path())
        self._initial_suggestion = self.output_path.text()
        preferences = self.preferences
        self._preferences_future = self.controller.background('Preferences', lambda cancel: preferences.read())
        if self._native:
            self.scan_devices()
        self._status()

    def _action(self, label, callback, shortcut=None, icon=None, checkable=False):
        action = QtGui.QAction(label, self)
        action.setCheckable(checkable)
        action.triggered.connect(lambda checked=False: self._command(
            lambda: callback(checked) if checkable else callback()))
        if shortcut:
            action.setShortcut(shortcut)
        if icon is not None:
            action.setIcon(self.style().standardIcon(icon))
        return action

    def _build_actions(self):
        build_actions(self)

    def _build_window(self):
        build_window(self)

    def _command(self, function):
        try:
            return function()
        except Exception as error:
            self._show_error(str(error))

    def _suggest_path(self):
        directory = self.preferences.settings.value('last_directory', str(Path.cwd()))
        return str(Path(directory) / f'gma_{datetime.now():%Y%m%d_%H%M%S}_{uuid4().hex[:6]}.sqlite')

    def new_run(self):
        if self.controller.active() or (self.controller.session and self.controller.session.status().pending_recovery):
            return
        self.output_path.setText(self._suggest_path())
        self.controller.select(None)
        self._draft_mode = True
        self.run_settings.show()
        self.output_group.show()
        self.recorded_group.hide()
        self.run_settings.setFocus()

    def start(self):
        def start_():
            if not self._available:
                raise ValueError('No available device')
            path = self.output_path.text().strip()
            if not path:
                raise ValueError('Choose a new recording path')
            self.run_settings.commit_duration()
            config = replace(self.run_settings.configuration(), **self.view_settings.values())
            # Validate display budgets before opening hardware as well.
            ViewSpec(histogram_edges_v=config.histogram_edges_v, rate_bin_s=config.rate_bin_s,
                     rate_history_bins=config.rate_history_bins)
            index = self.device_choice.currentData()
            self._device_index = int(index if index is not None else -1)
            self.controller.start(config, path)
            self.controller.set_view(trace_count=self.trace_count.value())
        self._command(start_)
        self._status()

    def stop(self):
        self._command(self.controller.stop)

    def recover(self):
        self._command(self.controller.recover)

    def _configure_periodic_exports(self, *_):
        enabled = self.periodic_enabled.isChecked()
        self._command(lambda: self.controller.auto_exports.configure(enabled, self.periodic_directory.text(),
            self.periodic_interval.value() if enabled else self.controller.auto_exports.interval_s))

    def _choose_export_folder(self):
        dialog = W.QFileDialog(self, 'Export folder')
        dialog.setAttribute(QtCore.Qt.WidgetAttribute.WA_DeleteOnClose)
        dialog.setWindowModality(QtCore.Qt.WindowModality.NonModal)
        dialog.setOption(W.QFileDialog.Option.DontUseNativeDialog, True)
        dialog.setFileMode(W.QFileDialog.FileMode.Directory)
        dialog.setDirectory(self.periodic_directory.text())
        self._dialogs.append(dialog)
        def selected(path):
            self.periodic_directory.setText(path)
            self._configure_periodic_exports()
        dialog.fileSelected.connect(selected)
        dialog.finished.connect(lambda _: self._dialogs.remove(dialog) if dialog in self._dialogs else None)
        dialog.show()

    def _change_trace_count(self, count):
        if self.controller.selected_source is not None:
            self._command(lambda: self.controller.set_view(trace_count=count))

    def clear_traces(self):
        # Clear only presentation; recording and statistical history are intact.
        source = self.controller.selected_source
        if source is None:
            return
        if source == self.controller.live_source:
            frame = self.controller.session.view_state()[4]
            cutoff = frame[0].sequence if frame is not None else 0
        else:
            cutoff = self.controller.service.current_watermark(source)
        self.controller.set_view(after_sequence=cutoff, sequence=None)
        self.plots[0].clear()

    def load_settings(self, config):
        """Load one complete next-run preset, including its display defaults."""
        if self.controller.active() or (self.controller.session and self.controller.session.status().pending_recovery):
            raise RuntimeError('Stop and resolve pending captures before loading settings')
        self.run_settings.load(config)
        self.new_run()
        self.view_settings.load(ViewSpec(histogram_edges_v=config.histogram_edges_v,
            rate_bin_s=config.rate_bin_s, rate_history_bins=config.rate_history_bins), False, None)

    def close_source(self):
        self._command(self.controller.close_source)

    def scan_devices(self):
        if not self._native or self._discovering or self.controller.active():
            return
        self._discovering = True
        self._command(lambda: self.controller.background('Devices', lambda cancel: discover(load_native_dwf())))

    def _dialog(self, title, filter_, callback, save=False):
        dialog = W.QFileDialog(self, title)
        dialog.setAttribute(QtCore.Qt.WidgetAttribute.WA_DeleteOnClose)
        dialog.setWindowModality(QtCore.Qt.WindowModality.NonModal)
        dialog.setOption(W.QFileDialog.Option.DontUseNativeDialog, True)
        dialog.setNameFilter(filter_)
        dialog.setAcceptMode(W.QFileDialog.AcceptMode.AcceptSave if save else W.QFileDialog.AcceptMode.AcceptOpen)
        dialog.setFileMode(W.QFileDialog.FileMode.AnyFile if save else W.QFileDialog.FileMode.ExistingFile)
        directory = self.preferences.settings.value('last_directory', str(Path.cwd()))
        dialog.setDirectory(directory)
        self._dialogs.append(dialog)
        def selected(path):
            self.preferences.settings.setValue('last_directory', str(Path(path).parent))
            self._command(lambda: callback(path))
        dialog.fileSelected.connect(selected)
        dialog.finished.connect(lambda _: self._dialogs.remove(dialog) if dialog in self._dialogs else None)
        dialog.show()

    def _choose_recording(self):
        self._dialog('New recording', 'GMA recording (*.sqlite)', self.output_path.setText, True)

    def _open_dialog(self, csv):
        self._dialog('Import CSV' if csv else 'Open recording', 'CSV (*.csv)' if csv else 'GMA recording (*.sqlite)',
                     self.controller.import_csv if csv else self.controller.load)

    def _export_dialog(self):
        source = self.controller.selected_source
        if source is None:
            return
        watermark = self.controller.service.current_watermark(source)
        self._dialog('Export data', 'CSV (*.csv)',
                     lambda path: self.controller.export(path, source=source, watermark=watermark), True)

    def _load_settings_dialog(self):
        def load(path):
            future = self.controller.background('Load settings', lambda cancel: load_config(path))
        self._dialog('Load settings', 'JSON (*.json)', load)

    def _save_settings_dialog(self):
        def save(path):
            text = config_json(replace(self.run_settings.configuration(), **self.view_settings.values())).encode()
            guard = self.controller.service.check_destination
            self.controller.background('Save settings', lambda cancel: atomic_bytes(path, text, cancel, guard))
        self._dialog('Save settings', 'JSON (*.json)', save, True)

    def _plot_export_dialog(self, extension):
        if self.tabs.currentIndex() > 2:
            return
        plot = self.plots[self.tabs.currentIndex()]
        if plot.payload is None:
            return
        value = self.capture_plot_export(plot, extension)
        def save(path):
            guard = self.controller.service.check_destination
            self.controller.background(f'Export plot {Path(path).name}', lambda cancel: atomic_bytes(path, value, cancel, guard))
        self._dialog('Export plot', f'{extension.upper()} (*.{extension})', save, True)

    def capture_plot_export(self, plot, extension):
        """Freeze the source/revision at invocation; all file writes run later."""
        from pyqtgraph import exporters
        payload = plot.payload
        metadata = json.dumps({'source_id': payload.token.source_id, 'watermark': payload.watermark,
                               'view': plot.kind, 'token': asdict(payload.token),
                               'histogram_edges_v': payload.snapshot.histogram_edges_v,
                               'rate_unit': 'CPM' if plot.cpm else 'CPS', 'log_counts': plot.logarithmic,
                               'waveform_sequences': [trace.sequence for trace in payload.waveforms]})
        if extension == 'png':
            image = exporters.ImageExporter(plot.plot.plotItem).export(toBytes=True).copy()
            image.setText('GMA view', metadata)
            def write(target):
                if not image.save(str(target), 'PNG'):
                    raise OSError('Could not encode plot image')
            return write
        # Qt 6.11 emits SVG coordinates that PyQtGraph 0.14's SVG postprocessor
        # cannot parse. Render the scene through Qt's supported vector device.
        from PySide6 import QtSvg
        from xml.dom import minidom
        buffer = QtCore.QBuffer()
        buffer.open(QtCore.QIODevice.OpenModeFlag.WriteOnly)
        generator = QtSvg.QSvgGenerator()
        generator.setOutputDevice(buffer)
        rectangle = plot.plot.plotItem.sceneBoundingRect()
        size = QtCore.QSize(max(1, int(rectangle.width())), max(1, int(rectangle.height())))
        generator.setSize(size)
        generator.setViewBox(QtCore.QRect(QtCore.QPoint(0, 0), size))
        painter = QtGui.QPainter(generator)
        try:
            plot.plot.scene().render(painter, QtCore.QRectF(0, 0, size.width(), size.height()), rectangle)
        finally:
            painter.end()
        value = bytes(buffer.data())
        document = minidom.parseString(value.encode() if isinstance(value, str) else bytes(value))
        element = document.createElement('metadata')
        element.appendChild(document.createTextNode(metadata))
        document.documentElement.appendChild(element)
        return document.toxml(encoding='utf-8')

    def _select_index(self, index):
        source = self.source_choice.itemData(index)
        if source is not None and source != self.controller.selected_source:
            self._command(lambda: self.controller.select(source))

    def _source_changed(self, source):
        assert_gui_thread()
        for plot in self.plots:
            if plot.payload is not None:
                key = (plot.payload.token.source_id, plot.kind)
                self._ranges[key] = (plot.plot.getViewBox().viewRange(), plot.plot.getViewBox().autoRangeEnabled())
        self._selected_event = None
        for plot in (*self.plots, self.event_preview, self.histogram_preview):
            plot.clear()
        self.events_model.set_source(source)
        self._draft_mode = source is None or source == self.controller.live_source
        self.run_settings.setVisible(self._draft_mode)
        self.output_group.setVisible(self._draft_mode)
        self.recorded_group.setVisible(not self._draft_mode)
        self.view_settings.setEnabled(source is not None or self._draft_mode)
        if source is None:
            self.setWindowTitle('GMA')
            return
        descriptor = self.controller.service.describe_cached(source)
        spec = self.controller.view_spec()
        self.trace_count.blockSignals(True)
        self.trace_count.setValue(spec.trace_count)
        self.trace_count.blockSignals(False)
        self.view_settings.load(spec, source.kind == SourceKind.CSV, descriptor.duration_s, descriptor.has_timing)
        self.recorded_group.setTitle('Source' if source.kind == SourceKind.CSV else 'Recorded acquisition')
        self.run_settings.setVisible(source == self.controller.live_source)
        self.output_group.setVisible(source == self.controller.live_source)
        self.recorded_group.setVisible(source != self.controller.live_source)
        if source.kind == SourceKind.CSV:
            self.recorded_text.setText(f'{descriptor.name}\n{descriptor.rows:,} rows\nCSV')
        elif descriptor.effective:
            a = descriptor.effective
            self.recorded_text.setText(f'C{a.channel+1}\n{a.sample_rate_hz:g} Hz\n{a.buffer_samples} samples\n'
                                       f'{a.range_v:g} V p-p\nOffset {a.offset_v:g} V')
        else:
            self.recorded_text.clear()
        self.setWindowTitle(f'GMA — {descriptor.name}')
        self._tab_changed(self.tabs.currentIndex())
        self._status()

    def _change_view(self):
        if self.controller.selected_source is not None:
            self._command(lambda: self.controller.set_view(**self.view_settings.values()))

    def _tab_changed(self, index):
        self.bridge.set_kind(('waveform', 'histogram', 'rate', 'events')[index])
        self.log_counts_action.setVisible(index == 1)
        self.cpm_action.setVisible(index == 2)
        self.processed_action.setVisible(index in (0, 1))
        self.trace_count_action.setVisible(index == 0)
        self.traces_label_action.setVisible(index == 0)
        self.clear_traces_action.setVisible(index == 0)
        self.return_live_action.setVisible(index in (0, 3))
        self.freeze_action.setEnabled(index != 3)
        source = self.controller.selected_source
        frozen = self.bridge.frozen.get((source.source_id, self.bridge.kind), False) if source else False
        self.freeze_action.blockSignals(True)
        self.freeze_action.setChecked(frozen)
        self.freeze_action.blockSignals(False)
        self.bridge._last_request = 0
        if source is not None and index < 3:
            state = self._ranges.get((source.source_id, self.bridge.kind))
            self.auto_action.blockSignals(True)
            self.auto_action.setChecked(bool(state[1][0] or state[1][1]) if state else True)
            self.auto_action.blockSignals(False)

    def _render(self, payload):
        index = self.tabs.currentIndex()
        if index < 3 and payload.token.kind == self.bridge.kind:
            plot = self.plots[index]
            first = plot.payload is None
            plot.render(payload)
            if index == 1:
                self.histogram_preview.render(payload)
                effective = self.controller.effective_config
                self.histogram_preview.set_trigger(effective.trigger_level_v if effective else None)
            if index == 0:
                effective = self.controller.effective_config
                plot.set_trigger(effective.trigger_level_v if effective else None)
            if first:
                state = self._ranges.get((payload.token.source_id, plot.kind))
                if state:
                    ranges, auto = state
                    plot.plot.setRange(xRange=ranges[0], yRange=ranges[1], padding=0)
                    plot.plot.enableAutoRange(x=bool(auto[0]), y=bool(auto[1]))
                else:
                    plot.autoscale(True)

    def _manual_range(self, plot):
        if plot.payload is not None:
            self._ranges[(plot.payload.token.source_id, plot.kind)] = (plot.plot.getViewBox().viewRange(), [False, False])
        if self.tabs.currentIndex() < 3 and self.plots[self.tabs.currentIndex()] is plot:
            self.auto_action.blockSignals(True)
            self.auto_action.setChecked(False)
            self.auto_action.blockSignals(False)

    def _plot_options(self):
        self.plots[1].logarithmic = self.log_counts.isChecked()
        self.plots[2].cpm = self.cpm.isChecked()
        self.plots[0].show_processed = self.processed.isChecked()
        self.histogram_preview.show_processed = self.processed.isChecked()
        index = self.tabs.currentIndex()
        if index < 3 and self.plots[index].payload is not None:
            self.plots[index].render(self.plots[index].payload, force=True)
            if index == 1:
                self.histogram_preview.render(self.plots[index].payload, force=True)

    def fit(self):
        (self.plots[self.tabs.currentIndex()] if self.tabs.currentIndex() < 3 else self.event_preview).fit()

    def autoscale(self, enabled):
        if self.tabs.currentIndex() < 3:
            plot = self.plots[self.tabs.currentIndex()]
            plot.autoscale(enabled)
            if plot.payload is not None:
                self._ranges[(plot.payload.token.source_id, plot.kind)] = (plot.plot.getViewBox().viewRange(), [enabled, enabled])

    def freeze(self, enabled):
        source = self.controller.selected_source
        if source is not None:
            self.bridge.frozen[(source.source_id, self.bridge.kind)] = enabled

    def latest_capture(self):
        if self.controller.selected_source:
            self._command(lambda: self.controller.set_view(sequence=None, after_sequence=0))
            self._selected_event = None
            if self.tabs.currentIndex() == 3:
                self.table.setCurrentIndex(QtCore.QModelIndex())
                self._command(lambda: self.bridge.observe(self.controller.request_view('waveform'), 'Event waveform'))

    def _event_selected(self, current, previous):
        row = self.events_model.event_row(current.row()) if current.isValid() else None
        if row is None:
            return
        key = (self.controller.selected_source, row.sequence, row.row_number)
        if key == self._selected_event:
            return
        self._selected_event = key
        if not row.has_waveform or row.sequence is None:
            self.event_preview.clear()
            self.event_preview.notice.setText('Waveform not retained')
            return
        self.controller.set_view(sequence=row.sequence)
        self.bridge.observe(self.controller.request_view('waveform'), 'Event waveform')

    def _show_error(self, message):
        scope = self.controller.session.run_id if self.controller.session else 'files'
        key = (scope, message)
        if key not in self._seen_errors:
            self._seen_errors.add(key)
            if len(self._seen_errors) > 100:
                self._seen_errors.pop()
            self._error_history.append(message)
            self._error_history = self._error_history[-50:]
            self.error_label.setText(message[:240])
            self.error_frame.show()

    def _operation(self, name, result):
        value, error = result
        if error is not None:
            if not isinstance(error, CancelledError):
                self._show_error(f'{name}: {error}')
            if name == 'Devices':
                self._discovering = False
                self._available = False
            if name in ('Shutdown', 'Recover'):
                self._closing = self.bridge._closing = False
            return
        if name == 'Devices':
            self._discovering = False
            self.device_choice.clear()
            for device in value:
                if not device['opened']:
                    self.device_choice.addItem(f"{device['name']} · {device['serial']}", device['index'])
            self._available = self.device_choice.count() > 0
            if not self._available:
                self.device_choice.addItem('No device', -1)
        elif name == 'Load settings':
            if not self.controller.active():
                self._command(lambda: self.load_settings(value))
        elif name == 'Preferences':
            self.preferences.adopt(value)
            if not self._closing:
                if time.monotonic() - self._constructed_at < 1:
                    self.preferences.restore(self)
                theme = self.preferences.value('theme', 'system')
                self.set_theme(theme if theme in ('system', 'light', 'dark') else 'system', persist=False)
                self.set_refresh_rate(self.preferences.value('waveform_hz', 30), persist=False)
                if self.output_path.text() == self._initial_suggestion:
                    directory = self.preferences.value('last_directory', str(Path.cwd()))
                    self.output_path.setText(str(Path(directory)/Path(self._initial_suggestion).name))
        elif name == 'Event waveform':
            if self.controller.is_current(value.token):
                self.event_preview.render(value)
                effective = self.controller.effective_config
                self.event_preview.set_trigger(effective.trigger_level_v if effective else None)
        elif name == 'Shutdown':
            if value:
                self._allow_close = True
                self.close()
            else:
                self._closing = self.bridge._closing = False
                self._pending_dialog()
        elif name == 'Recover' and self._closing:
            self._request_shutdown()
        elif name.startswith('Export') and isinstance(value, int):
            self.statusBar().showMessage(f'{name}: {value:,} records', 4000)
        elif name == 'Save settings':
            self.statusBar().showMessage('Settings saved', 3000)

    def _status(self):
        assert_gui_thread()
        if self.controller._disposed:
            return
        self._command(self.controller.auto_exports.tick)
        periodic_status = self.controller.auto_exports.status()
        self.periodic_status.setText(periodic_status)
        self.periodic_retry.setEnabled(periodic_status.startswith('Failed') and not self._closing)
        self.periodic_group.setEnabled(not self._closing)
        active = self.controller.active()
        session = self.controller.session
        status = session.status() if session else None
        pending = status.pending_recovery if status else 0
        try:
            self.run_settings.configuration()
            self.view_settings.values()
            valid = True
        except (ValueError, TypeError):
            valid = False
        self.run_settings.setEnabled(not active and not pending and not self._closing)
        self.output_group.setEnabled(not active and not self._closing)
        self.new_action.setEnabled(not active and not pending and not self._closing)
        self.start_action.setEnabled(not active and not pending and valid and self._available and self._draft_mode and not self._closing)
        self.stop_action.setEnabled(active and not self._closing)
        self.recover_action.setEnabled(bool(pending) and not active and not self._closing)
        self.open_action.setEnabled(not self._closing)
        self.import_action.setEnabled(not self._closing)
        self.load_settings_action.setEnabled(not active and not self._closing)
        self.device_choice.setEnabled(self._native and not active and not self._closing)
        self.scan_button.setEnabled(self._native and not active and not self._discovering and not self._closing)
        self.export_action.setEnabled(self.controller.selected_source is not None and not self._closing)
        self.close_source_action.setEnabled(self.controller.selected_source is not None and not self._closing)
        files = self.controller.pending_files()
        self.cancel_files_action.setEnabled(bool(files) and not self._closing)
        updating = (selected_payload := self.plots[self.tabs.currentIndex()].payload if self.tabs.currentIndex() < 3 else None)
        updating = updating is not None and updating.token.revision != self.controller.revision
        self.busy.setText(f'Files {len(files)}' if files else 'Updating' if updating else '')
        state = ('Closing' if self._closing else status.state.title() if status else
                 'Scanning' if self._discovering else 'Ready' if self._available else 'No device')
        self.state_label.setText(f' {state} ')
        known = self.controller.sources()
        known_ids = {source.source_id for source in known}
        self.bridge.frozen = {key: value for key, value in self.bridge.frozen.items() if key[0] in known_ids}
        self._ranges = {key: value for key, value in self._ranges.items() if key[0] in known_ids}
        selected = self.controller.selected_source
        if known != self._last_sources or self.source_choice.currentData() != selected:
            self._last_sources = known
            self.source_choice.blockSignals(True)
            self.source_choice.clear()
            for source in known:
                descriptor = self.controller.service.describe_cached(source)
                self.source_choice.addItem(('Live · ' if source == self.controller.live_source else '') + descriptor.name, source)
            self.source_choice.setCurrentIndex(next((i for i, source in enumerate(known) if source == selected), -1))
            self.source_choice.blockSignals(False)
        if selected is not None:
            descriptor = self.controller.service.describe_cached(selected)
            duration = '—' if descriptor.duration_s is None else f'{descriptor.duration_s:.1f} s'
            text = f'{descriptor.name}    Elapsed {duration}    Saved {descriptor.rows:,}'
            if session:
                text += f'    Captures {status.received:,}'
            if pending:
                text += f'    Pending {pending:,}'
            self.footer.setText(text)
            self.footer.setToolTip(str(descriptor.path))
        else:
            self.footer.clear()
            self.footer.setToolTip('')
        if session:
            for error in status.errors:
                self._show_error(error)
            effective = session.effective_config
            if effective:
                self.readback.setText(f'Effective: {effective.sample_rate_hz:g} Hz · {effective.buffer_samples} samples\n'
                                      f'{effective.range_v:g} V p-p · offset {effective.offset_v:g} V · '
                                      f'{effective.buffer_samples/effective.sample_rate_hz*1e6:g} µs')
        if self.tabs.currentIndex() == 3:
            self.events_model.refresh()
        self.bridge.preview_points = max(256, min(8192, int(self.plots[0].width()*self.devicePixelRatioF()*2)))
        if self.diagnostics.isVisible() and time.monotonic() - self._last_diagnostics > 1:
            self._last_diagnostics = time.monotonic()
            self.diagnostics_text.setPlainText(json.dumps({
                'session': asdict(status) if status else None,
                'view_jobs': self.controller.service.views.busy(),
                'file_jobs': self.controller.service.files.busy(),
                'event_cache_bytes': self.events_model._bytes,
                'errors': self._error_history}, indent=2))

    def set_refresh_rate(self, rate, *, persist=True):
        if rate not in (10, 20, 30):
            raise ValueError('Waveform refresh must be 10, 20, or 30 Hz')
        self.bridge.waveform_hz = rate
        if persist:
            self.preferences.setValue('waveform_hz', rate)

    def set_theme(self, name, *, persist=True):
        self.theme_name = name
        if persist:
            self.preferences.setValue('theme', name)
        scheme = {'system': QtCore.Qt.ColorScheme.Unknown, 'light': QtCore.Qt.ColorScheme.Light,
                  'dark': QtCore.Qt.ColorScheme.Dark}[name]
        W.QApplication.styleHints().setColorScheme(scheme)
        W.QApplication.setPalette(palette_for(name))
        self._palette_changed(W.QApplication.palette())

    def _system_scheme_changed(self, scheme):
        if not self._closed and self.theme_name == 'system':
            W.QApplication.setPalette(palette_for('system'))

    def _palette_changed(self, palette):
        if self._closed:
            return
        for plot in (*self.plots, self.event_preview, self.histogram_preview):
            plot.theme(palette)
        error_color = palette.color(QtGui.QPalette.ColorRole.BrightText).name()
        for label in (self.error_label, self.run_settings.error, self.view_settings.error):
            label.setStyleSheet(f'color: {error_color}')

    def _request_shutdown(self, *, discard=False):
        self._closing = self.bridge._closing = True
        self.preferences.capture(self)
        preferences, loaded = self.preferences, self._preferences_future
        def finalize():
            try:
                preferences.adopt(loaded.result())
            except Exception:
                pass  # Invalid old preferences must not prevent clean shutdown.
            preferences.write()
        self.bridge.observe(self.controller.begin_shutdown(discard=discard, finalize=finalize), 'Shutdown')

    def _pending_dialog(self):
        dialog = W.QMessageBox(self)
        dialog.setAttribute(QtCore.Qt.WidgetAttribute.WA_DeleteOnClose)
        dialog.setWindowTitle('Pending records')
        dialog.setText(f'{self.controller.session.status().pending_recovery} captures have not been acknowledged as saved.')
        recover = dialog.addButton('Recover and close', W.QMessageBox.ButtonRole.AcceptRole)
        cancel = dialog.addButton('Cancel close', W.QMessageBox.ButtonRole.RejectRole)
        discard = dialog.addButton('Discard and close', W.QMessageBox.ButtonRole.DestructiveRole)
        self._dialogs.append(dialog)
        def chosen(button):
            if button is recover:
                self._closing = True
                self._command(self.controller.recover)
            elif button is discard:
                self._request_shutdown(discard=True)
        dialog.buttonClicked.connect(chosen)
        dialog.finished.connect(lambda _: self._dialogs.remove(dialog) if dialog in self._dialogs else None)
        dialog.open()

    def closeEvent(self, event):
        if self._allow_close:
            self.bridge.close()
            self.events_model.closed = True
            for dialog in tuple(self._dialogs):
                dialog.close()
            self._closed = True
            event.accept()
        else:
            event.ignore()
            if not self._closing:
                self._request_shutdown()
