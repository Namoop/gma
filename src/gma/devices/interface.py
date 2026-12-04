from threading import Event
from typing import Protocol

from gma.models import AcquisitionConfig, DeviceCapture


class Device(Protocol):
    """All methods run on one acquisition-owner thread.

    configure opens resources and returns effective settings. capture must
    respect timeout/cancellation and return independently owned float64 samples.
    TimeoutError means no trigger; other failures terminate the run. close must
    be safe after a partially failed configure. No caller closes concurrently.
    """

    def configure(self, requested: AcquisitionConfig) -> AcquisitionConfig: ...

    def capture(self, cancel: Event, timeout_s: float) -> DeviceCapture: ...

    def close(self) -> None: ...
