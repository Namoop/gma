import time

import numpy as np

from gma.api import open_recording
from gma.cli import main
from gma.config import config_json
from gma.errors import EndOfStream
from gma.models import DeviceCapture


def test_record_command_uses_injected_device_and_finishes_early(tmp_path, config):
    class FiniteDevice:
        def __init__(self):
            self.delivered = self.closed = False

        def configure(self, requested):
            return requested

        def capture(self, cancel, timeout_s):
            if self.delivered:
                raise EndOfStream()
            self.delivered = True
            return DeviceCapture(np.array([0, 0.75, 0, 0]), time.monotonic())

        def close(self):
            self.closed = True

    config_path = tmp_path / "config.json"
    config_path.write_text(config_json(config))
    device = FiniteDevice()
    recording = tmp_path / "run.sqlite"
    assert main(["record", str(recording), "--config", str(config_path), "--seconds", "60"],
                device_factory=lambda: device) == 0
    assert device.closed
    summary = open_recording(recording).summary()
    assert summary.committed == 1 and summary.state == "completed"
