"""Joint DWF-boundary checks against a separately running emulator service.

These tests are application-owned. Emulator code remains untouched and can be
absent from a rebuild-only checkout; all independent SDK-oracle tests still run.
"""

from contextlib import closing
from dataclasses import replace
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time

import numpy as np
import pytest

pytest.importorskip("gma_emulator.server")
from gma_emulator.control import command
from gma_emulator.dwf_adapter import connect

from gma.api import AcquisitionConfig, RunConfig, Session
from gma.devices.waveforms import WaveFormsDevice
from gma.models import RunState


def eventually(predicate, timeout=4):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        result = predicate()
        if result:
            return result
        time.sleep(0.01)
    raise AssertionError("service/application condition did not complete before deadline")


@pytest.fixture
def service():
    root = Path(__file__).resolve().parents[2]
    with tempfile.TemporaryDirectory(prefix="gma-joint-") as temporary:
        endpoint = str(Path(temporary) / "bench.sock")
        process = subprocess.Popen(
            [sys.executable, "-m", "gma_emulator.server", "--endpoint", endpoint],
            env={**os.environ, "PYTHONPATH": str(root / "src")},
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            def ready():
                if process.poll() is not None:
                    raise AssertionError(process.communicate()[1])
                return Path(endpoint).is_socket()
            eventually(ready)
            yield endpoint
        finally:
            process.terminate()
            try:
                process.communicate(timeout=4)
            except subprocess.TimeoutExpired:
                process.kill()
                process.communicate()


def make_session(endpoint, path):
    device = WaveFormsDevice(library_factory=lambda: connect(endpoint, timeout_s=0.5), settle_s=0)
    config = RunConfig(acquisition=AcquisitionConfig(range_v=2.5, offset_v=0.25, capture_timeout_s=0.02))
    return Session(config, device, path), device


def test_joint_capture_configuration_identity_and_accounting(service, tmp_path):
    session, device = make_session(service, tmp_path / "run.sqlite")
    session.start().result(4)
    try:
        eventually(lambda: session.status().committed >= 5)
    finally:
        session.request_stop()
        status = session.wait(4)
    assert status.state == RunState.COMPLETED, status.errors
    assert status.received == status.processed == status.committed
    assert status.pending_recovery == 0
    assert device.metrics["configuration_calls"] == 1
    with closing(sqlite3.connect(session.destination)) as db:
        effective = json.loads(db.execute("SELECT effective_json FROM run").fetchone()[0])
        assert (effective["range_v"], effective["offset_v"]) == (2.5, 0.25)
        identity = json.loads(db.execute("SELECT identity_json FROM device_info").fetchone()[0])
        assert identity["serial"] == "MOCK0001"
        assert identity["sdk_version"].startswith("MOCK")
        events = db.execute("SELECT pulse_height_v,timestamp_source,samples_f64 FROM events").fetchall()
    step = 2.5 / (2**14 - 1)
    expected = -1.0 + round((0.5 + 1.0) / step) * step
    for height, source, blob in events:
        assert height == pytest.approx(expected, abs=step)
        assert source == "host_receipt"
        assert len(np.frombuffer(blob, dtype="<f8")) == 500
    truth = command(service)
    assert truth["sdk_calls"]["FDwfAnalogInReset"] == 1
    assert truth["counts"]["generated_pulses"] >= status.received


def test_joint_quiet_timeout_cancellation_and_fresh_lease(service, tmp_path):
    command(service, "set_source", patch={"enabled": False})
    run_ids = []
    for index in range(2):
        session, device = make_session(service, tmp_path / f"quiet{index}.sqlite")
        session.start().result(4)
        try:
            eventually(lambda: device.metrics["no_trigger_timeouts"] >= 2)
        finally:
            session.request_stop()
            status = session.wait(4)
        assert status.state == RunState.COMPLETED, status.errors
        assert status.received == 0
        assert device.metrics["rearms"] == 1
        run_ids.append(status.run_id)
    assert run_ids[0] != run_ids[1]


def test_joint_disconnect_preserves_original_error_and_committed_events(service, tmp_path):
    session, device = make_session(service, tmp_path / "disconnect.sqlite")
    session.start().result(4)
    try:
        eventually(lambda: session.status().committed >= 2)
        command(service, "set_present", present=False)
        status = session.wait(4)
    finally:
        session.request_stop()
        session.wait(4)
    assert status.state == RunState.FAILED
    assert any("DISCONNECTED" in error or "ABSENT" in error for error in status.errors)
    assert status.received == status.committed


def test_joint_second_owner_is_rejected_without_interrupting_first(service, tmp_path):
    first, _ = make_session(service, tmp_path / "first.sqlite")
    first.start().result(4)
    try:
        eventually(lambda: first.status().committed >= 2)
        second, _ = make_session(service, tmp_path / "second.sqlite")
        with pytest.raises(RuntimeError, match="no available device"):
            second.start().result(4)
        assert second.wait(4).state == RunState.FAILED
        committed = first.status().committed
        eventually(lambda: first.status().committed > committed)
    finally:
        first.request_stop()
        assert first.wait(4).state == RunState.COMPLETED


def test_legacy_and_rebuilt_clients_sequentially_use_same_bench(service, tmp_path):
    import ast
    import queue
    import threading
    from unittest.mock import patch
    root = Path(__file__).resolve().parents[2]
    if not (root / "legacy/pulse_height_analyzer_rate_count.py").is_file():
        pytest.skip("Optional legacy archive is not available")
    sys.path.insert(0, str(root / "legacy"))
    waveforms_ads = pytest.importorskip("waveforms_ads", reason="Optional legacy archive is not available")

    root = Path(__file__).resolve().parents[2]
    source = ast.parse((root / "legacy/pulse_height_analyzer_rate_count.py").read_text())
    worker_class = next(node for node in source.body if isinstance(node, ast.ClassDef) and node.name == "AcqWorker")
    namespace = {"WaveFormsADS": waveforms_ads.WaveFormsADS, "queue": queue,
                 "threading": threading, "time": time, "np": np}
    exec(compile(ast.Module(body=[worker_class], type_ignores=[]), "legacy_worker", "exec"), namespace)
    before = command(service)
    library = connect(service)
    instrument = None
    worker = None
    q = queue.Queue(maxsize=8)
    consumed = []
    observation_start = time.monotonic_ns()
    try:
        with patch.object(waveforms_ads, "_load_dwf", return_value=library):
            instrument = waveforms_ads.WaveFormsADS()
        params = dict(channel=0, sample_rate=100e6, buffer_size=500, trigger_level=0.1,
                      slope=0, y_range=2.5, y_offset=0.25, invert=False, filter_enable=False)
        worker = namespace["AcqWorker"](instrument, params, q)
        worker.start()
        for _ in range(3):
            result = q.get(timeout=3)
            assert not isinstance(result, Exception), result
            consumed.append(result)
    finally:
        if worker is not None:
            worker.stop()
            worker._thread.join(4)
            assert not worker._thread.is_alive()
            while not q.empty():
                consumed.append(q.get_nowait())
        if instrument is not None:
            instrument.close()
        library.close_transport()
    observation_end = time.monotonic_ns()
    after_legacy = command(service)
    # This reproduces the documented reset bug through the unchanged SDK path.
    assert after_legacy["effective_settings"]["ranges"][0] == 5.0
    assert after_legacy["effective_settings"]["offsets"][0] == 0.0
    legacy_resets = after_legacy["sdk_calls"]["FDwfAnalogInReset"] - before["sdk_calls"].get("FDwfAnalogInReset", 0)
    assert legacy_resets >= len(consumed)
    session, device = make_session(service, tmp_path / "rebuilt.sqlite")
    session.start().result(4)
    try:
        eventually(lambda: session.status().committed >= 3)
    finally:
        session.request_stop()
        status = session.wait(4)
    after_rebuilt = command(service)
    assert status.state == RunState.COMPLETED, status.errors
    assert after_rebuilt["experiment_id"] == before["experiment_id"]
    assert after_rebuilt["profile"] == before["profile"]
    assert after_rebuilt["time_ns"] > after_legacy["time_ns"] > before["time_ns"]
    assert after_rebuilt["sdk_calls"]["FDwfAnalogInReset"] - after_legacy["sdk_calls"]["FDwfAnalogInReset"] == 1
    assert (after_rebuilt["effective_settings"]["ranges"][0],
            after_rebuilt["effective_settings"]["offsets"][0]) == (2.5, 0.25)
    # A diagnostic sidecar records observation intervals and truth separately
    # from GMA's host-timestamped scientific recording.
    sidecar = {"schema_version": 1, "legacy_host_interval_ns": [observation_start, observation_end],
               "legacy_received": len(consumed), "rebuilt": dict(received=status.received, committed=status.committed),
               "truth_before": before, "truth_after_legacy": after_legacy, "truth_after_rebuilt": after_rebuilt}
    (tmp_path / "comparison.json").write_text(json.dumps(sidecar, indent=2))
