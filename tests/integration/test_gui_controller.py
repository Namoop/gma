import time
import threading

import numpy as np
import pytest

from gma.config import config_json
from gma.api import Session
from gma.errors import EndOfStream
from gma.gui.controller import Controller
from gma.models import DeviceCapture


class FiniteDevice:
    def __init__(self):
        self.sent = False

    def configure(self, requested):
        return requested

    def capture(self, cancel, timeout_s):
        if self.sent:
            raise EndOfStream()
        self.sent = True
        return DeviceCapture(np.array([0, 0.75, 0, 0]), time.monotonic())

    def close(self):
        pass


def test_controller_records_exports_and_loads_without_gui_imports(tmp_path, config):
    controller = Controller(FiniteDevice)
    recording = tmp_path / "run.sqlite"
    try:
        controller.start(config, recording).result(2)
        controller.session.wait(2)
        snapshot = controller.snapshot()
        assert snapshot.histogram_counts == (0, 1)
        assert controller.export(tmp_path / "events.csv").result(2) == 1
        loaded = controller.load(recording).result(2)
        assert loaded.histogram_counts == snapshot.histogram_counts
        assert loaded.rate_bins == snapshot.rate_bins
        assert controller.snapshot() == loaded
        assert controller.session is not None  # Reviewing a source retains acquisition state.
        assert controller.can_close()
    finally:
        controller.shutdown()


def test_controller_rejects_export_without_a_recording():
    controller = Controller(FiniteDevice)
    try:
        with pytest.raises(RuntimeError, match="start or open"):
            controller.export("unused.csv")
    finally:
        controller.shutdown()


def test_controller_waits_for_finalization_without_blocking_gui(tmp_path, config, monkeypatch):
    entered, release = threading.Event(), threading.Event()
    original = Session._finalize_recording

    def finalize(session):
        entered.set()
        assert release.wait(3)
        original(session)

    monkeypatch.setattr(Session, "_finalize_recording", finalize)
    controller = Controller(FiniteDevice)
    try:
        controller.start(config, tmp_path / "run.sqlite").result(2)
        assert entered.wait(2)
        assert controller.active()
        assert not controller.can_close()
        with pytest.raises(RuntimeError, match="stop acquisition"):
            controller.shutdown()
    finally:
        release.set()
        controller.session.wait(3)
        controller.shutdown()
