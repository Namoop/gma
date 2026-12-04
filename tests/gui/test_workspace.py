from dataclasses import replace
from concurrent.futures import Future
from pathlib import Path
import threading

import numpy as np
import pytest

from gma.api import Session
from gma.gui.qt.binding import QtCore, QtGui, QtWidgets as W
from gma.gui.qt.settings import NumberEdit, HZ
from gma.models import RunState
from gma.views.models import ViewSnapshot


def start_finite(window, qtbot):
    window.start()
    qtbot.waitUntil(lambda: window.controller.session is not None and window.controller.session.done(), timeout=5000)
    assert window.controller.session.status().state == RunState.COMPLETED
    qtbot.waitUntil(lambda: window.plots[0].payload is not None, timeout=5000)


def test_unit_editor_preserves_exact_value_and_invalid_drafts(qtbot):
    widget = NumberEdit(HZ)
    qtbot.addWidget(widget)
    exact = float(np.nextafter(1.0, 2.0))
    widget.setValue(exact)
    widget.choose_unit('MHz')
    widget.choose_unit('Hz')
    assert widget.value() == exact
    widget.edit.setText('1e')
    with pytest.raises(ValueError):
        widget.value()
    assert widget.edit.text() == '1e'


def test_all_plots_and_effective_settings(window, qtbot):
    start_finite(window, qtbot)
    assert window.controller.session.status().committed == 6
    waveform = window.plots[0].payload.waveform
    assert max(waveform.raw_v) == .75
    assert waveform.raw_v == waveform.processed_v
    assert window.device_choice.currentText() == 'MOCK'
    assert 'Effective' in window.readback.text()
    window.tabs.setCurrentIndex(1)
    qtbot.waitUntil(lambda: window.plots[1].payload is not None, timeout=5000)
    assert sum(window.plots[1].payload.snapshot.histogram_counts) == 6
    window.log_counts.setChecked(True)
    assert sum(window.plots[1].payload.snapshot.histogram_counts) == 6
    window.tabs.setCurrentIndex(2)
    qtbot.waitUntil(lambda: window.plots[2].payload is not None, timeout=5000)
    assert window.plots[2].payload.snapshot.rate_bins[-1].provisional
    window.cpm.setChecked(True)
    assert window.plots[2].cpm


@pytest.mark.parametrize('window', [None], indirect=True)
def test_review_during_acquisition_and_global_stop(window, qtbot, tmp_path, config, fixture_device, clock):
    offline = Session(config, fixture_device(clock, [(0.1, [0, .25, 0, 0])]), tmp_path/'offline.sqlite', clock=clock)
    offline.start().result(2)
    offline.wait(2)
    window.start()
    qtbot.waitUntil(lambda: window.controller.session is not None and window.controller.session.status().committed >= 3, timeout=5000)
    acquisition = window.controller.session
    opened = window.controller.load(offline.destination)
    qtbot.waitUntil(opened.done, timeout=5000)
    opened.result()
    qtbot.waitUntil(lambda: window.recorded_group.isVisible(), timeout=2000)
    assert window.controller.session is acquisition
    assert window.controller.active()
    assert window.stop_action.isEnabled()
    window.stop_action.trigger()
    qtbot.waitUntil(acquisition.done, timeout=5000)
    assert acquisition.status().received == acquisition.status().committed
    assert acquisition.status().errors == ()


@pytest.mark.parametrize('window', [None], indirect=True)
def test_freeze_is_display_only_and_settings_lock(window, qtbot):
    window.start()
    qtbot.waitUntil(lambda: window.plots[0].payload is not None, timeout=5000)
    qtbot.waitUntil(lambda: not window.run_settings.isEnabled(), timeout=2000)
    assert window.view_settings.isEnabled()
    window.freeze_action.trigger()
    # Let any one already-issued view completion settle before comparing.
    qtbot.wait(100)
    sequence = window.plots[0].payload.waveform.sequence
    committed = window.controller.session.status().committed
    qtbot.waitUntil(lambda: window.controller.session.status().committed >= committed+5, timeout=3000)
    assert window.plots[0].payload.waveform.sequence == sequence
    window.freeze_action.trigger()
    qtbot.waitUntil(lambda: window.plots[0].payload.waveform.sequence > sequence, timeout=3000)


def test_live_view_rebin_without_reconfiguration(window, qtbot):
    start_finite(window, qtbot)
    session = window.controller.session
    window.tabs.setCurrentIndex(1)
    window.view_settings.bins.setValue(4)
    qtbot.waitUntil(lambda: window.plots[1].payload is not None and len(window.plots[1].payload.snapshot.histogram_counts) == 4, timeout=5000)
    assert sum(window.plots[1].payload.snapshot.histogram_counts) == 6
    assert session.config.processing == window.run_settings.configuration().processing


def test_csv_import_rate_exposure_and_events(window, qtbot, tmp_path):
    path = tmp_path / 'peaks.csv'
    path.write_text('elapsed_time_s,pulse_height_V\n0.1,0.25\n0.2,0.75\n')
    opened = window.controller.import_csv(path)
    qtbot.waitUntil(opened.done, timeout=5000)
    opened.result()
    window.tabs.setCurrentIndex(2)
    qtbot.waitUntil(lambda: window.plots[2].payload is not None, timeout=5000)
    assert window.plots[2].payload.snapshot.elapsed_time_s is None
    changed = window.controller.set_duration(3)
    qtbot.waitUntil(changed.done, timeout=3000)
    qtbot.waitUntil(lambda: window.plots[2].payload.snapshot.elapsed_time_s == 3, timeout=5000)
    assert [b.count for b in window.plots[2].payload.snapshot.rate_bins] == [2, 0, 0]
    window.tabs.setCurrentIndex(3)
    qtbot.waitUntil(lambda: window.events_model.rowCount() == 2, timeout=3000)
    window.events_model.data(window.events_model.index(0, 0))
    qtbot.waitUntil(lambda: window.events_model.event_row(0) is not None, timeout=3000)
    assert window.events_model.event_row(0).sequence is None
    assert window.events_model.event_row(0).host_received_utc is None


def test_invalid_acquisition_does_not_open_device(window, qtbot):
    window.run_settings.fields['sample_rate'].edit.setText('1e')
    qtbot.waitUntil(lambda: not window.start_action.isEnabled(), timeout=2000)
    window.start()
    assert window.controller.session is None
    assert window.error_frame.isVisible()


def test_source_generation_rejects_stale_views(window, qtbot, tmp_path):
    start_finite(window, qtbot)
    old = window.plots[0].payload
    window.new_run()
    qtbot.waitUntil(lambda: window.plots[0].payload is None, timeout=3000)
    assert not window.controller.is_current(old.token)
    window.bridge._receive(('view', Future()), old, None)
    assert window.plots[0].payload is None


def test_close_waits_for_finalization_without_blocking_event_loop(window, qtbot, monkeypatch):
    entered, release = threading.Event(), threading.Event()
    original = Session._finalize_recording
    def held(session):
        entered.set()
        assert release.wait(5)
        original(session)
    monkeypatch.setattr(Session, '_finalize_recording', held)
    window.start()
    qtbot.waitUntil(entered.is_set, timeout=5000)
    ticks = []
    timer = QtCore.QTimer()
    timer.setInterval(5)
    timer.timeout.connect(lambda: ticks.append(1))
    timer.start()
    try:
        window.close()
        qtbot.waitUntil(lambda: len(ticks) >= 3, timeout=1500)
        assert not window._closed
    finally:
        release.set()
        timer.stop()
    qtbot.waitUntil(lambda: window._closed, timeout=5000)


@pytest.mark.parametrize('window', [None], indirect=True)
def test_tab_change_cancels_hidden_build_and_schedules_visible_view(window, qtbot, monkeypatch):
    window.start()
    qtbot.waitUntil(lambda: window.plots[0].payload is not None, timeout=5000)
    before = window.plots[0].payload.waveform.sequence
    entered, release = threading.Event(), threading.Event()
    original = window.controller.service._view
    def held(entry, spec, token, cancel):
        if spec.kind == 'histogram':
            entered.set()
            while not release.wait(.005):
                cancel.check()
        return original(entry, spec, token, cancel)
    monkeypatch.setattr(window.controller.service, '_view', held)
    window.tabs.setCurrentIndex(1)
    try:
        qtbot.waitUntil(entered.is_set, timeout=3000)
        window.tabs.setCurrentIndex(0)
        qtbot.waitUntil(lambda: window.plots[0].payload.waveform.sequence > before, timeout=1500)
    finally:
        release.set()
