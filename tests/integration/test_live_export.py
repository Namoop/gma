"""A slow export must not hold up acquisition's scientific record commits."""

import importlib
import threading
import time

import numpy as np

from gma.api import Session
from gma.errors import EndOfStream
from gma.models import DeviceCapture, RunState
from gma.storage.run_store import RunStore


def test_slow_export_does_not_block_writer_and_uses_a_stable_snapshot(tmp_path, config, monkeypatch):
    go = threading.Event()
    first_committed = threading.Event()
    later_committed = threading.Event()
    export_holding = threading.Event()
    release_export = threading.Event()

    class Device:
        delivered = 0

        def configure(self, requested):
            return requested

        def capture(self, cancel, timeout_s):
            if self.delivered == 3:
                raise EndOfStream()
            if self.delivered and not go.wait(timeout_s):
                raise TimeoutError()
            self.delivered += 1
            return DeviceCapture(np.array([0, 0.25, 0, 0]), time.monotonic())

        def close(self):
            pass

    class Store(RunStore):
        def append(self, event, samples):
            super().append(event, samples)
            if event.sequence == 1:
                first_committed.set()
            else:
                later_committed.set()

    module = importlib.import_module("gma.storage.csv")
    writer = module.csv.writer

    class SlowWriter:
        def __init__(self, *args, **kwargs):
            self.writer = writer(*args, **kwargs)

        def writerow(self, row):
            if row == module.COLUMNS:
                export_holding.set()
                assert release_export.wait(4)
            self.writer.writerow(row)

    monkeypatch.setattr(module.csv, "writer", SlowWriter)
    session = Session(config, Device(), tmp_path / "run.sqlite", store_factory=Store)
    session.start().result(2)
    try:
        assert first_committed.wait(2)
        exporting = session.export_csv(tmp_path / "snapshot.csv")
        assert export_holding.wait(2)
        go.set()
        assert later_committed.wait(2), "snapshot reader blocked capture commits"
    finally:
        release_export.set()
        go.set()
        session.request_stop()
        status = session.wait(3)
    assert status.state == RunState.COMPLETED
    assert status.committed >= 2
    assert exporting.result(3) == 1
