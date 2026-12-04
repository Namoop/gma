from dataclasses import replace
import sqlite3

import numpy as np
import pytest

from gma.api import Session, open_recording


def test_readonly_summary_paging_and_independent_waveforms(tmp_path, config, fixture_device, clock):
    frames = [(0.1, [0, 0.25, 0, 0]), (0.2, [0, 0.75, 0, 0]), (0.3, [0, float("nan"), 0, 0])]
    path = tmp_path / "run.sqlite"
    session = Session(config, fixture_device(clock, frames), path, clock=clock)
    session.start().result(2)
    session.wait(2)
    original = path.read_bytes()
    recording = open_recording(path)
    summary = recording.summary()
    assert summary.state == "completed"
    assert summary.run_id == session.run_id
    assert (summary.committed, summary.accepted, summary.rejected) == (3, 2, 1)
    assert summary.effective["sample_rate_hz"] == 1000
    assert summary.requested["acquisition"]["buffer_samples"] == 4
    assert summary.device_identity is None
    offline = recording.snapshot()
    assert offline.histogram_counts == session.snapshot().histogram_counts
    assert offline.rate_bins == session.snapshot().rate_bins
    assert offline.elapsed_time_s == 3.0
    first = recording.events(limit=2)
    assert [event.sequence for event in first] == [1, 2]
    last = recording.events(after_sequence=2, limit=2)
    assert last[0].sequence == 3 and last[0].quality_flags == ("nonfinite_samples",)
    waveform = recording.waveform(1)
    np.testing.assert_array_equal(waveform, [0, 0.25, 0, 0])
    waveform[1] = 99
    assert recording.waveform(1)[1] == 0.25
    assert recording.export_csv(tmp_path / "events.csv") == 3
    assert path.read_bytes() == original


def test_readonly_missing_path_does_not_create_a_file(tmp_path):
    path = tmp_path / "absent.sqlite"
    with pytest.raises(sqlite3.OperationalError):
        open_recording(path)
    assert not path.exists()


def test_absent_waveform_and_page_validation(tmp_path, config, fixture_device, clock):
    path = tmp_path / "run.sqlite"
    session = Session(replace(config, retain_waveforms=False),
                      fixture_device(clock, [(0.1, [0, 0.25, 0, 0])]), path, clock=clock)
    session.start().result(2)
    session.wait(2)
    recording = open_recording(path)
    assert recording.waveform(1) is None
    with pytest.raises(KeyError):
        recording.waveform(2)
    with pytest.raises(ValueError):
        recording.events(limit=10001)
    with pytest.raises(ValueError):
        recording.events(after_sequence=-1)


def test_unfinalized_recording_has_no_invented_exposure(tmp_path, config):
    from gma.models import Event
    from gma.storage.run_store import RunStore

    path = tmp_path / "incomplete.sqlite"
    store = RunStore(path, "incomplete", config, config.acquisition, "2026-12-03T00:00:00+00:00")
    try:
        store.append(Event(1, 0.2, "2026-12-03T00:00:00.2+00:00", "host_receipt", 0.75, ()), None)
    finally:
        store.close()
    snapshot = open_recording(path).snapshot()
    assert snapshot.histogram_counts == (0, 1)
    assert snapshot.elapsed_time_s is None
    assert snapshot.rate_bins == ()
