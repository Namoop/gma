from dataclasses import replace
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import threading

import numpy as np
import pytest

from gma.api import Session, import_csv
from gma.models import RunState
from gma.storage.csv import export_csv
from gma.storage.run_store import RunStore


def rows(path, query):
    with sqlite3.connect(path) as connection:
        result = connection.execute(query).fetchall()
    connection.close()
    return result


def test_finite_run_results_and_roundtrip(tmp_path, config, fixture_device, clock):
    frames = [(0.1, [0, 0.2, 0, 0]), (0.2, [0, 0.7, 0, 0]), (1.0, [0, 0.8, 0, 0])]
    device = fixture_device(clock, frames)
    path = tmp_path / "run.sqlite"
    session = Session(config, device, path, clock=clock)
    session.start().result(2)
    status = session.wait(2)
    assert status.state == RunState.COMPLETED
    assert (status.received, status.processed, status.committed, status.accepted) == (3, 3, 3, 3)
    assert status.pending_recovery == status.rejected == 0
    assert device.closed and device.configured == 1
    snapshot = session.snapshot()
    assert snapshot.histogram_counts == (1, 2)
    assert [(b.start_s, b.count, b.cps) for b in snapshot.rate_bins] == [(0, 2, 2), (1, 1, 1), (2, 0, 0)]
    assert snapshot.waveform_v == (0, 0.8, 0, 0)
    assert snapshot.sample_interval_s == 0.001
    assert rows(path, "SELECT state FROM run") == [("completed",)]
    stored = rows(path, "SELECT sequence,pulse_height_v,samples_f64 FROM events ORDER BY sequence")
    assert [(r[0], r[1]) for r in stored] == [(1, 0.2), (2, 0.7), (3, 0.8)]
    np.testing.assert_array_equal(np.frombuffer(stored[1][2], dtype="<f8"), frames[1][1])
    destination = tmp_path / "events.csv"
    assert session.export_csv(destination).result(2) == 3
    imported = import_csv(destination)
    assert [event.pulse_height_v for event in imported] == [0.2, 0.7, 0.8]
    assert [event.elapsed_time_s for event in imported] == pytest.approx([0.1, 0.2, 1.0])
    assert session.snapshot() == snapshot


def test_invalid_capture_is_recorded_as_rejected(tmp_path, config, fixture_device, clock):
    device = fixture_device(clock, [(0.1, [0, float("nan"), 0, 0])])
    session = Session(config, device, tmp_path / "run.sqlite", clock=clock)
    session.start().result(2)
    status = session.wait(2)
    assert status.state == RunState.COMPLETED
    assert (status.received, status.processed, status.committed, status.rejected) == (1, 1, 1, 1)
    assert rows(session.destination, "SELECT pulse_height_v,quality_flags FROM events") == [(None, '["nonfinite_samples"]')]


def test_stop_during_no_trigger_and_fresh_run_identity(tmp_path, config, fixture_device, clock):
    ids = []
    for i in range(2):
        device = fixture_device(clock, idle=True)
        session = Session(config, device, tmp_path / f"run{i}.sqlite", clock=clock)
        session.start().result(2)
        assert device.entered_idle.wait(2)
        session.request_stop()
        status = session.wait(2)
        assert status.state == RunState.COMPLETED
        assert status.received == 0
        assert device.closed
        ids.append(status.run_id)
        with pytest.raises(RuntimeError, match="only be started once"):
            session.start()
    assert ids[0] != ids[1]


def test_disconnect_retains_error_and_drains(tmp_path, config, fixture_device, clock):
    device = fixture_device(clock, [(0.1, [0, 1, 0, 0])], fail=ConnectionError("disconnected"))
    session = Session(config, device, tmp_path / "run.sqlite", clock=clock)
    session.start().result(2)
    status = session.wait(2)
    assert status.state == RunState.FAILED
    assert status.committed == status.received == 1
    assert any("disconnected" in error for error in status.errors)
    assert device.closed
    assert rows(session.destination, "SELECT state FROM run") == [("failed",)]


def test_existing_recording_is_never_overwritten(tmp_path, config, fixture_device, clock):
    path = tmp_path / "existing"
    path.write_bytes(b"original")
    device = fixture_device(clock)
    session = Session(config, device, path, clock=clock)
    with pytest.raises(RuntimeError, match="FileExistsError"):
        session.start().result(2)
    assert session.wait(2).state == RunState.FAILED
    assert path.read_bytes() == b"original"
    assert not device.closed and device.configured == 0


def test_failed_export_preserves_source_and_destination(tmp_path, config, fixture_device, clock, monkeypatch):
    session = Session(config, fixture_device(clock, [(0.1, [0, 0.5, 0, 0])]),
                      tmp_path / "run.sqlite", clock=clock)
    session.start().result(2)
    session.wait(2)
    target = tmp_path / "events.csv"
    target.write_text("existing export")

    def fail_replace(*args):
        raise OSError("injected publish failure")

    monkeypatch.setattr(os, "replace", fail_replace)
    with pytest.raises(OSError, match="publish failure"):
        session.export_csv(target).result(2)
    assert target.read_text() == "existing export"
    assert rows(session.destination, "SELECT COUNT(*) FROM events") == [(1,)]
    assert sorted(p.name for p in tmp_path.iterdir()) == ["events.csv", "run.sqlite"]


def test_storage_failure_retains_every_uncommitted_frame(tmp_path, config, fixture_device, clock):
    class BrokenStore(RunStore):
        def append(self, event, samples):
            if event.sequence == 2:
                raise OSError("disk full")
            super().append(event, samples)

    frames = [(i / 10, [0, i / 10, 0, 0]) for i in range(1, 8)]
    device = fixture_device(clock, frames)
    session = Session(config, device, tmp_path / "run.sqlite", clock=clock, store_factory=BrokenStore)
    session.start().result(2)
    status = session.wait(2)
    assert status.state == RunState.FAILED
    assert any("disk full" in error for error in status.errors)
    assert status.committed == 1
    pending = session.recovery_captures()
    assert status.received == status.committed + len(pending)
    assert [p.sequence for p in pending] == list(range(2, status.received + 1))
    assert device.closed


def test_full_queue_stop_drains_and_joins(tmp_path, config, fixture_device, clock):
    entered, release, third = threading.Event(), threading.Event(), threading.Event()

    class SlowStore(RunStore):
        def append(self, event, samples):
            if event.sequence == 1:
                entered.set()
                assert release.wait(3)
            super().append(event, samples)

    class Device(fixture_device):
        def capture(self, cancel, timeout_s):
            result = super().capture(cancel, timeout_s)
            if self.clock.now >= 100.3:
                third.set()
            return result

    frames = [(i / 10, [0, 0.2, 0, 0]) for i in range(1, 20)]
    session = Session(replace(config, queue_captures=1, delivery_timeout_s=2),
                      Device(clock, frames), tmp_path / "run.sqlite", clock=clock,
                      store_factory=SlowStore)
    session.start().result(2)
    try:
        assert entered.wait(2) and third.wait(2)
        session.request_stop()
    finally:
        release.set()
    status = session.wait(3)
    assert status.state == RunState.COMPLETED
    assert status.received == status.committed
    assert status.pending_recovery == 0
    assert status.queue_high_water == 1


def test_full_queue_overload_preserves_inflight_capture(tmp_path, config, fixture_device, clock):
    release = threading.Event()

    class SlowStore(RunStore):
        def append(self, event, samples):
            assert release.wait(3)
            super().append(event, samples)

    frames = [(i / 10, [0, 0.2, 0, 0]) for i in range(1, 20)]
    session = Session(replace(config, queue_captures=1, delivery_timeout_s=0.05),
                      fixture_device(clock, frames), tmp_path / "run.sqlite", clock=clock,
                      store_factory=SlowStore)
    session.start().result(2)
    try:
        # Cancellation is also signalled by overload; the blocked writer is
        # released only after that explicit state transition.
        assert session._cancel.wait(2)
    finally:
        release.set()
    status = session.wait(3)
    assert status.state == RunState.FAILED
    assert any("PipelineOverload" in error for error in status.errors)
    assert status.received == status.committed + status.pending_recovery
    assert status.pending_recovery == 1


def test_import_height_only_and_reject_mixed_schema(tmp_path):
    path = tmp_path / "heights.csv"
    path.write_text("pulse_height_V\n0.25\n0.75\n")
    imported = import_csv(path)
    assert [event.elapsed_time_s for event in imported] == [None, None]
    assert [event.pulse_height_v for event in imported] == [0.25, 0.75]
    path.write_text("elapsed_time_s,pulse_height_V\n0.1,0.2\n2026-12-03T00:00:00,0.2,0.3\n")
    with pytest.raises(ValueError, match="line 3.*mixed schema"):
        import_csv(path)


def test_api_import_does_not_load_gui_or_hardware():
    root = Path(__file__).resolve().parents[2]
    code = "import gma.api,gma.views,gma.gui.controller,sys; assert not any(x in sys.modules for x in ['PySide6','pyqtgraph','tkinter','matplotlib','waveforms_ads','gma_emulator'])"
    result = subprocess.run([sys.executable, "-c", code], cwd=root,
                            env={**os.environ, "PYTHONPATH": str(root / "src")},
                            capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


def test_configuration_failure_closes_on_owner_thread(tmp_path, config, fixture_device, clock):
    class Device(fixture_device):
        def configure(self, settings):
            super().configure(settings)
            raise ConnectionError("open failed")

    device = Device(clock)
    session = Session(config, device, tmp_path / "run.sqlite", clock=clock)
    with pytest.raises(RuntimeError, match="open failed"):
        session.start().result(2)
    status = session.wait(2)
    assert status.state == RunState.FAILED
    assert device.closed
    assert not session.destination.exists()


def test_effective_settings_are_validated_before_processing(tmp_path, config, fixture_device, clock):
    from gma.models import ProcessingConfig

    class Device(fixture_device):
        def configure(self, settings):
            super().configure(settings)
            return replace(settings, sample_rate_hz=100)

    settings = replace(config, processing=ProcessingConfig(bandpass_hz=(10, 100)))
    device = Device(clock)
    session = Session(settings, device, tmp_path / "run.sqlite", clock=clock)
    with pytest.raises(RuntimeError, match="Nyquist"):
        session.start().result(2)
    assert session.wait(2).received == 0
    assert device.closed
    assert not session.destination.exists()


@pytest.mark.parametrize("timestamp", [float("nan"), float("inf"), 99.0, 999.0])
def test_bad_device_timestamp_is_explicit_and_frame_is_retained(tmp_path, config, fixture_device, clock, timestamp):
    from gma.models import DeviceCapture

    class Device(fixture_device):
        def capture(self, cancel, timeout_s):
            return DeviceCapture(np.array([0, 0.2, 0, 0]), timestamp)

    device = Device(clock)
    session = Session(config, device, tmp_path / "run.sqlite", clock=clock)
    session.start().result(2)
    status = session.wait(2)
    assert status.state == RunState.FAILED
    assert status.received == status.pending_recovery == 1
    assert status.committed == 0
    assert len(session.recovery_captures()[0].samples) == 4


def test_close_failure_is_persisted_without_losing_capture(tmp_path, config, fixture_device, clock):
    class Device(fixture_device):
        def close(self):
            super().close()
            raise OSError("close failure")

    session = Session(config, Device(clock, [(0.1, [0, 0.2, 0, 0])]),
                      tmp_path / "run.sqlite", clock=clock)
    session.start().result(2)
    status = session.wait(2)
    assert status.state == RunState.FAILED
    assert status.committed == status.received == 1
    metadata = rows(session.destination, "SELECT state,errors_json,diagnostics_json FROM run")[0]
    assert metadata[0] == "failed"
    assert "close failure" in metadata[1]
    assert json.loads(metadata[2])["committed"] == 1


def test_prestart_operations_do_not_wait_forever(tmp_path, config, fixture_device, clock):
    session = Session(config, fixture_device(clock), tmp_path / "run.sqlite", clock=clock)
    with pytest.raises(RuntimeError, match="not been started"):
        session.wait()
    with pytest.raises(RuntimeError, match="not been started"):
        session.request_stop()


def test_live_export_sees_committed_snapshot_without_stopping(tmp_path, config, fixture_device, clock):
    committed = threading.Event()

    class ObservedStore(RunStore):
        def append(self, event, samples):
            super().append(event, samples)
            committed.set()

    device = fixture_device(clock, [(0.1, [0, 0.25, 0, 0])], idle=True)
    session = Session(config, device, tmp_path / "run.sqlite", clock=clock, store_factory=ObservedStore)
    session.start().result(2)
    try:
        assert committed.wait(2) and device.entered_idle.wait(2)
        assert session.export_csv(tmp_path / "live.csv").result(2) == 1
        assert session.status().state == RunState.RUNNING
        assert not device.closed
    finally:
        session.request_stop()
        status = session.wait(2)
    assert status.committed == 1


def test_cli_demo_and_inspect(tmp_path):
    from gma.cli import main

    recording, destination = tmp_path / "demo.sqlite", tmp_path / "demo.csv"
    assert main(["demo", str(recording), "--export", str(destination)]) == 0
    assert len(import_csv(destination)) == 3
    assert main(["inspect", str(recording)]) == 0


def test_finite_backlog_preserves_all_records(tmp_path, config, fixture_device, clock):
    frames = [(i / 1000, [0, 0.25 if i % 2 else 0.75, 0, 0]) for i in range(1, 257)]
    device = fixture_device(clock, frames)
    session = Session(replace(config, queue_captures=4, retain_waveforms=False),
                      device, tmp_path / "run.sqlite", clock=clock)
    session.start().result(2)
    status = session.wait(10)
    assert status.state == RunState.COMPLETED
    assert status.received == status.processed == status.committed == 256
    assert status.pending_recovery == 0
    assert session.snapshot().histogram_counts == (128, 128)
    assert rows(session.destination, "SELECT COUNT(*) FROM events WHERE samples_f64 IS NOT NULL") == [(0,)]


def test_duplicate_record_is_rejected_without_corrupting_committed_data(tmp_path, config):
    from gma.models import Event

    path = tmp_path / "run.sqlite"
    store = RunStore(path, "fixture-run", config, config.acquisition, "2026-12-03T00:00:00+00:00")
    event = Event(1, 0.1, "2026-12-03T00:00:00.100000+00:00", "host_receipt", 0.5, ())
    try:
        store.append(event, None)
        with pytest.raises(sqlite3.IntegrityError):
            store.append(event, None)
    finally:
        store.close()
    assert rows(path, "SELECT COUNT(*) FROM events") == [(1,)]
    # An unfinalized/crashed run must not masquerade as completed.
    assert rows(path, "SELECT state FROM run") == [("running",)]
