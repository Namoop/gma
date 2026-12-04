from dataclasses import replace
import json
import sqlite3
import threading
import time

import numpy as np
import pytest

from gma.api import Session
from gma.config import config_json
from gma.gui.qt.binding import QtCore, QtGui, QtWidgets as W
from gma.gui.qt.window import atomic_bytes
from gma.models import DeviceCapture
from gma.storage.run_store import RunStore


def test_pending_shutdown_requires_explicit_resolution_and_audits_discard(window, qtbot):
    class InvalidDevice:
        def configure(self, requested):
            return requested
        def capture(self, cancel, timeout_s):
            return DeviceCapture(np.array([0, 1, 0]), time.monotonic())
        def close(self):
            pass
    window.controller.device_factory = InvalidDevice
    window.start()
    qtbot.waitUntil(lambda: window.controller.session is not None and window.controller.session.done(), timeout=5000)
    assert window.controller.session.status().pending_recovery == 1
    window.close()
    qtbot.waitUntil(lambda: bool(window._dialogs), timeout=3000)
    dialog = window._dialogs[-1]
    assert not window._closed
    cancel = next(button for button in dialog.buttons() if dialog.buttonRole(button) == W.QMessageBox.ButtonRole.RejectRole)
    cancel.click()
    window.close()
    qtbot.waitUntil(lambda: bool(window._dialogs), timeout=3000)
    dialog = window._dialogs[-1]
    discard = next(button for button in dialog.buttons() if dialog.buttonRole(button) == W.QMessageBox.ButtonRole.DestructiveRole)
    discard.click()
    qtbot.waitUntil(lambda: window._closed, timeout=5000)
    assert window.controller.session.status().pending_recovery == 0
    with sqlite3.connect(window.controller.session.destination) as db:
        state, diagnostics = db.execute('SELECT state,diagnostics_json FROM run').fetchone()
    db.close()
    assert state == 'failed'
    assert json.loads(diagnostics)['explicitly_discarded_sequences'] == [1]


def test_plot_exports_freeze_metadata_and_write_in_background(window, qtbot, tmp_path):
    window.start()
    qtbot.waitUntil(lambda: window.plots[0].payload is not None, timeout=5000)
    source_id = window.plots[0].payload.token.source_id
    for extension in ('png', 'svg'):
        value = window.capture_plot_export(window.plots[0], extension)
        target = tmp_path / f'plot.{extension}'
        future = window.controller.background('test plot export', lambda cancel, value=value, target=target: atomic_bytes(target, value, cancel))
        qtbot.waitUntil(future.done, timeout=5000)
        future.result()
        assert target.stat().st_size > 100
        if extension == 'png':
            image = QtGui.QImage(str(target))
            assert json.loads(image.text('GMA view'))['source_id'] == source_id
        else:
            assert source_id in target.read_text()


def test_events_table_pages_a_million_rows_without_materializing_them(window, qtbot, tmp_path, config):
    path = tmp_path / 'million.sqlite'
    store = RunStore(path, 'million', config, config.acquisition, '2026-12-04T00:00:00+00:00')
    try:
        with store.connection:
            store.connection.executemany('INSERT INTO events VALUES (?,?,?,?,?,?,?)',
                ((i, i/1000, '2026-12-04T00:00:00+00:00', 'host_receipt', .75 if i%2 else .25, '[]', None)
                 for i in range(1, 1_000_001)))
            store.connection.execute("UPDATE run SET state='completed',elapsed_time_s=1001")
    finally:
        store.close()
    future = window.controller.load(path)
    qtbot.waitUntil(future.done, timeout=20000)
    future.result()
    window.tabs.setCurrentIndex(3)
    qtbot.waitUntil(lambda: window.events_model.rowCount() == 1_000_000, timeout=5000)
    # Jump directly to the final page; no intermediate rows/widgets are created.
    window.events_model.event_row(999999)
    qtbot.waitUntil(lambda: window.events_model.event_row(999999) is not None, timeout=5000)
    assert window.events_model.event_row(999999).sequence == 1_000_000
    assert len(window.events_model._cache) <= 5
    assert window.events_model._bytes <= 32*1024*1024


@pytest.mark.parametrize('window', [None], indirect=True)
def test_file_chooser_does_not_block_stop(window, qtbot):
    window.start()
    qtbot.waitUntil(lambda: window.controller.session is not None and window.controller.session.status().committed >= 2, timeout=5000)
    window.open_action.trigger()
    assert window._dialogs
    dialog = window._dialogs[-1]
    assert dialog.windowModality() == QtCore.Qt.WindowModality.NonModal
    assert window.stop_action.isEnabled()
    window.stop_action.trigger()
    qtbot.waitUntil(window.controller.session.done, timeout=5000)
    dialog.reject()


def test_settings_file_roundtrip_and_numeric_preset_is_not_clamped(window, qtbot, tmp_path):
    config = window.run_settings.configuration()
    unusual = replace(config, acquisition=replace(config.acquisition, channel=8, offset_v=float(np.nextafter(.1, .2))))
    window.run_settings.load(unusual)
    assert window.run_settings.configuration() == unusual
    too_large = replace(config, processing=replace(config.processing, filter_order=1000))
    with pytest.raises(ValueError, match='supported range'):
        window.run_settings.load(too_large)
    assert window.run_settings.configuration() == unusual


def test_complete_preset_restores_display_defaults(window, qtbot, tmp_path):
    config = replace(window.run_settings.configuration(), histogram_edges_v=(0., .5, 1.), rate_bin_s=3.)
    window.load_settings(config)
    window.output_path.setText(str(tmp_path/'preset.sqlite'))
    assert window.view_settings.values()['histogram_edges_v'] == (0., .5, 1.)
    assert window.view_settings.values()['rate_bin_s'] == 3.
    window.start()
    qtbot.waitUntil(lambda: window.controller.session is not None and window.controller.session.done(), timeout=5000)
    assert window.controller.session.config.histogram_edges_v == (0., .5, 1.)


def test_invalid_preferences_do_not_change_scientific_defaults(qtbot, tmp_path):
    from gma.gui.qt.preferences import Preferences
    store = QtCore.QSettings(str(tmp_path/'bad.ini'), QtCore.QSettings.Format.IniFormat)
    store.setValue('geometry', 'bad')
    store.setValue('theme', 123)
    store.setValue('last_directory', '\x00')
    store.sync()
    preferences = Preferences(tmp_path/'bad.ini')
    values = preferences.read()
    assert 'geometry' not in values and 'theme' not in values and 'last_directory' not in values


def test_light_and_dark_are_applied_to_controls_and_plots(window, qtbot):
    for name, dark in (('dark', True), ('light', False)):
        window.set_theme(name)
        qtbot.wait(20)
        assert (window.palette().color(QtGui.QPalette.ColorRole.Window).lightness() < 128) == dark
        assert (window.plots[0].plot.backgroundBrush().color().lightness() < 128) == dark
    window.set_theme('system')


def test_source_change_before_bridge_tick_cannot_query_old_model(window, qtbot, tmp_path):
    path = tmp_path/'one.csv'
    path.write_text('pulse_height_V\n0.5\n')
    opened = window.controller.import_csv(path)
    qtbot.waitUntil(opened.done, timeout=5000)
    opened.result()
    qtbot.waitUntil(lambda: window.events_model.rowCount() == 1, timeout=3000)
    # Simulate a worker selecting a new source before Qt's next bridge tick.
    window.controller.select(None)
    assert window.events_model.event_row(0) is None
    assert not window.events_model._pending


def test_slow_preference_write_runs_off_qt_thread(window, qtbot, monkeypatch):
    entered, release = threading.Event(), threading.Event()
    original = window.preferences.write
    main_thread = threading.get_ident()
    def slow_write():
        assert threading.get_ident() != main_thread
        entered.set()
        assert release.wait(5)
        original()
    monkeypatch.setattr(window.preferences, 'write', slow_write)
    window.close()
    qtbot.waitUntil(entered.is_set, timeout=3000)
    before = window.bridge.ticks
    try:
        qtbot.wait(80)
        assert window.bridge.ticks > before
        assert not window._closed
    finally:
        release.set()
    qtbot.waitUntil(lambda: window._closed, timeout=5000)


def test_plot_controls_follow_tab_and_wheel_requires_focus(window, qtbot):
    from gma.gui.qt.settings import FocusSpin
    window.tabs.setCurrentIndex(1)
    assert window.log_counts_action.isVisible()
    assert not window.cpm_action.isVisible() and window.processed_action.isVisible()
    editor = window.run_settings.fields['samples']
    assert isinstance(editor, FocusSpin)
    window.output_path.setFocus()
    qtbot.wait(20)
    before = editor.value()
    wheel = QtGui.QWheelEvent(QtCore.QPointF(4, 4), QtCore.QPointF(4, 4),
        QtCore.QPoint(), QtCore.QPoint(0, 120), QtCore.Qt.MouseButton.NoButton,
        QtCore.Qt.KeyboardModifier.NoModifier, QtCore.Qt.ScrollPhase.NoScrollPhase, False)
    W.QApplication.sendEvent(editor, wheel)
    assert editor.value() == before


def test_export_chooser_binds_source_before_selection_changes(window, qtbot, tmp_path):
    import csv
    window.start()
    qtbot.waitUntil(lambda: window.controller.session is not None and window.controller.session.done(), timeout=5000)
    window._export_dialog()
    dialog = window._dialogs[-1]
    source = tmp_path/'other.csv'
    source.write_text('pulse_height_V\n0.1\n0.2\n')
    opened = window.controller.import_csv(source)
    qtbot.waitUntil(opened.done, timeout=5000)
    opened.result()
    target = tmp_path/'bound.csv'
    dialog.fileSelected.emit(str(target))
    dialog.reject()
    qtbot.waitUntil(target.exists, timeout=5000)
    with target.open(newline='') as handle:
        rows = list(csv.DictReader(handle))
    assert len(rows) == 6
    assert all(row['run_id'] == window.controller.session.run_id for row in rows)


def test_event_selection_and_latest_capture_use_retained_sequences(window, qtbot):
    window.start()
    qtbot.waitUntil(lambda: window.controller.session is not None and window.controller.session.done(), timeout=5000)
    window.tabs.setCurrentIndex(3)
    qtbot.waitUntil(lambda: window.events_model.rowCount() == 6, timeout=3000)
    window.table.setCurrentIndex(window.events_model.index(1, 0))
    qtbot.waitUntil(lambda: window.event_preview.payload is not None and window.event_preview.payload.waveform.sequence == 2, timeout=5000)
    window.return_live_action.trigger()
    qtbot.waitUntil(lambda: window.event_preview.payload is not None and window.event_preview.payload.waveform.sequence == 6, timeout=5000)
    assert window.controller.session.status().committed == 6


@pytest.mark.parametrize('window', [None], indirect=True)
def test_cancel_file_operation_preserves_destination_and_does_not_stop_capture(window, qtbot, tmp_path):
    window.start()
    qtbot.waitUntil(lambda: window.controller.session is not None and window.controller.session.status().committed > 0, timeout=5000)
    entered = threading.Event()
    target = tmp_path/'existing.txt'
    target.write_text('previous')
    def write(cancel):
        entered.set()
        while True:
            cancel.check()
            time.sleep(.005)
    operation = window.controller.background('Export slow', write)
    qtbot.waitUntil(entered.is_set, timeout=3000)
    qtbot.waitUntil(lambda: window.cancel_files_action.isEnabled(), timeout=3000)
    window.cancel_files_action.trigger()
    qtbot.waitUntil(operation.done, timeout=3000)
    from concurrent.futures import CancelledError
    with pytest.raises(CancelledError):
        operation.result()
    assert target.read_text() == 'previous'
    before = window.controller.session.status().committed
    qtbot.waitUntil(lambda: window.controller.session.status().committed > before, timeout=3000)


def test_preferences_roundtrip_layout_and_refresh(window, qtbot):
    window.splitter.setSizes([330, 850])
    window.set_refresh_rate(20)
    window.set_theme('dark')
    window.close()
    qtbot.waitUntil(lambda: window._closed, timeout=5000)
    values = window.preferences.read()
    assert values['waveform_hz'] == 20 and values['theme'] == 'dark'
    assert isinstance(values['splitter'], bytes)


def test_export_failure_during_close_is_visible_before_exit(window, qtbot):
    entered, release = threading.Event(), threading.Event()
    def fails(cancel):
        entered.set()
        assert release.wait(5)
        raise OSError('publication failed during close')
    window.controller.background('Export held', fails)
    qtbot.waitUntil(entered.is_set, timeout=3000)
    window.close()
    qtbot.wait(30)
    release.set()
    qtbot.waitUntil(lambda: not window._closing, timeout=5000)
    assert not window._closed
    assert 'publication failed during close' in window.error_label.text()


def test_new_finalization_error_during_close_keeps_window_open(window, qtbot, monkeypatch):
    entered, release = threading.Event(), threading.Event()
    original = Session._finalize_recording
    def fails(session):
        entered.set()
        assert release.wait(5)
        session._error(OSError('metadata failed during close'))
        original(session)
    monkeypatch.setattr(Session, '_finalize_recording', fails)
    window.start()
    qtbot.waitUntil(entered.is_set, timeout=5000)
    window.close()
    release.set()
    qtbot.waitUntil(lambda: not window._closing, timeout=5000)
    assert not window._closed
    assert 'metadata failed during close' in window.error_label.text()
