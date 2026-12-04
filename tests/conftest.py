import threading

import numpy as np
import pytest

from gma.errors import CaptureCancelled, EndOfStream
from gma.models import AcquisitionConfig, DeviceCapture, RunConfig


class Clock:
    def __init__(self):
        self.now = 100.0

    def __call__(self):
        return self.now


class FixtureDevice:
    """Analytic fixtures, not the independent emulator or its SDK adapter."""

    def __init__(self, clock, frames=(), *, end_s=3.0, idle=False, fail=None):
        self.clock = clock
        self.frames = iter(frames)
        self.end_s, self.idle, self.fail = end_s, idle, fail
        self.entered_idle = threading.Event()
        self.closed = False
        self.owner = None
        self.configured = 0

    def configure(self, settings):
        self.owner = threading.get_ident()
        self.configured += 1
        return settings

    def capture(self, cancel, timeout_s):
        assert threading.get_ident() == self.owner
        try:
            elapsed, samples = next(self.frames)
        except StopIteration:
            if self.fail:
                raise self.fail
            if self.idle:
                self.entered_idle.set()
                if cancel.wait(timeout_s):
                    raise CaptureCancelled()
                raise TimeoutError()
            self.clock.now = 100.0 + self.end_s
            raise EndOfStream()
        self.clock.now = 100.0 + elapsed
        return DeviceCapture(np.asarray(samples, dtype=float), self.clock())

    def close(self):
        assert threading.get_ident() == self.owner
        self.closed = True


@pytest.fixture
def config():
    return RunConfig(acquisition=AcquisitionConfig(buffer_samples=4, sample_rate_hz=1000),
                     histogram_edges_v=(0, 0.5, 1), rate_history_bins=5)


@pytest.fixture
def fixture_device():
    return FixtureDevice


@pytest.fixture
def clock():
    return Clock()
