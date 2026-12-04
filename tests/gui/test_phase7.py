import csv

import pytest


def completed(window, qtbot):
    window.start()
    qtbot.waitUntil(lambda: window.controller.session is not None and window.controller.session.done(), timeout=5000)
    qtbot.waitUntil(lambda: window.plots[0].payload is not None
                   and window.plots[0].payload.waveform.sequence == window.controller.session.status().committed,
                   timeout=5000)


def test_overlay_controls_reuse_bounded_items(window, qtbot):
    completed(window, qtbot)
    assert [item.sequence for item in window.plots[0].payload.waveforms] == [2, 3, 4, 5, 6]
    assert len(window.plots[0].overlays) == 4
    identities = [id(curve) for pair in window.plots[0].overlays for curve in pair]
    window.trace_count.setValue(2)
    qtbot.waitUntil(lambda: len(window.plots[0].payload.waveforms) == 2, timeout=5000)
    assert identities == [id(curve) for pair in window.plots[0].overlays for curve in pair]
    assert all(not curve.isVisible() for pair in window.plots[0].overlays[1:] for curve in pair)
    assert window.controller.session.status().committed == 6


def test_histogram_shows_latest_pulse_and_processed_toggle(window, qtbot):
    completed(window, qtbot)
    window.tabs.setCurrentIndex(1)
    qtbot.waitUntil(lambda: window.histogram_preview.payload is not None, timeout=5000)
    assert window.histogram_preview.payload.waveform.sequence == 6
    assert sum(window.plots[1].payload.snapshot.histogram_counts) == 6
    window.processed.setChecked(False)
    assert not window.histogram_preview.secondary.isVisible()


def test_time_base_updates_samples_and_preserves_invalid_draft(window, qtbot):
    editor = window.run_settings
    editor.fields['time_base'].edit.setText('10')  # µs
    assert editor.configuration().acquisition.buffer_samples == 1000
    editor.commit_duration()
    assert editor.fields['samples'].value() == 1000
    editor.fields['samples'].setValue(2000)
    assert editor.fields['time_base'].value() == 20e-6
    assert editor.fields['time_base'].edit.text() == '20'
    editor.fields['time_base'].edit.setText('1e')
    qtbot.waitUntil(lambda: not window.start_action.isEnabled(), timeout=2000)
    assert editor.fields['time_base'].edit.text() == '1e'
    window.start()
    assert window.controller.session is None
    from dataclasses import replace
    editor.base = replace(editor.base, queue_bytes=1_000_000_000)
    editor.fields['time_base'].edit.setText('120000')
    with pytest.raises(ValueError, match='supported sample range'):
        editor.configuration()


def test_numeric_rate_matches_backend_and_cpm_conversion(window, qtbot):
    completed(window, qtbot)
    window.tabs.setCurrentIndex(2)
    qtbot.waitUntil(lambda: window.plots[2].payload is not None, timeout=5000)
    rate = window.plots[2].payload.snapshot.rate_bins[-1].cps
    assert float(window.plots[2].current_rate.text().split()[0]) == pytest.approx(rate, rel=1e-7)
    window.cpm.setChecked(True)
    assert window.plots[2].current_rate.text().endswith(' CPM')
    assert float(window.plots[2].current_rate.text().split()[0]) == pytest.approx(rate*60, rel=1e-7)


@pytest.mark.parametrize('window', [None], indirect=True)
def test_clear_traces_keeps_acquisition_and_statistics(window, qtbot):
    window.start()
    qtbot.waitUntil(lambda: window.plots[0].payload is not None, timeout=5000)
    window.clear_traces_action.trigger()
    cutoff = window.controller.view_spec().after_sequence
    qtbot.waitUntil(lambda: window.plots[0].payload is not None
                   and window.plots[0].payload.waveforms[0].sequence > cutoff, timeout=5000)
    assert not window.freeze_action.isChecked()
    assert window.controller.session.status().committed > cutoff


@pytest.mark.parametrize('window', [None], indirect=True)
def test_periodic_ui_exports_live_ranges_while_reviewing_csv(window, qtbot, tmp_path):
    now = [0.]
    window.controller.auto_exports.clock = lambda: now[0]
    folder = tmp_path/'automatic'
    window.periodic_directory.setText(str(folder))
    window.periodic_enabled.setChecked(True)
    window.start()
    qtbot.waitUntil(lambda: window.controller.session is not None and window.controller.session.status().committed >= 3, timeout=5000)
    other = tmp_path/'other.csv'
    other.write_text('pulse_height_V\n0.1\n')
    opened = window.controller.import_csv(other)
    qtbot.waitUntil(opened.done, timeout=3000)
    opened.result()
    now[0] = 120
    qtbot.waitUntil(lambda: folder.exists() and bool(list(folder.glob('*.csv'))), timeout=5000)
    window.stop_action.trigger()
    qtbot.waitUntil(window.controller.session.done, timeout=5000)
    qtbot.waitUntil(lambda: not window.controller.auto_exports.pending(window.controller.live_source), timeout=5000)
    rows = []
    for path in sorted(folder.glob('*.csv')):
        with path.open(newline='') as handle:
            rows.extend(csv.DictReader(handle))
    assert [int(row['sequence']) for row in rows] == list(range(1, window.controller.session.status().committed+1))
    assert all(row['run_id'] == window.controller.session.run_id for row in rows)


def test_disabling_automatic_exports_works_with_invalid_interval_draft(window, qtbot, tmp_path):
    window.periodic_directory.setText(str(tmp_path/'exports'))
    window.periodic_enabled.setChecked(True)
    window.periodic_interval.edit.setText('1e')
    window.periodic_enabled.setChecked(False)
    assert not window.controller.auto_exports.enabled


def test_failed_final_export_keeps_recording_and_can_retry_new_folder(window, qtbot, tmp_path):
    blocked = tmp_path/'blocked'
    blocked.write_text('fixture')
    window.periodic_directory.setText(str(blocked))
    window.periodic_enabled.setChecked(True)
    window.start()
    qtbot.waitUntil(lambda: window.controller.session is not None and window.controller.session.done(), timeout=5000)
    qtbot.waitUntil(lambda: window.periodic_status.text().startswith('Failed'), timeout=5000)
    assert window.controller.session.status().committed == 6
    assert window.controller.session.status().errors == ()
    replacement = tmp_path/'corrected'
    window.periodic_directory.setText(str(replacement))
    window.periodic_directory.editingFinished.emit()
    qtbot.waitUntil(lambda: not window.controller.auto_exports.pending(window.controller.live_source), timeout=5000)
    rows = []
    for path in replacement.glob('*.csv'):
        with path.open(newline='') as handle:
            rows.extend(csv.DictReader(handle))
    assert [int(row['sequence']) for row in rows] == [1, 2, 3, 4, 5, 6]
