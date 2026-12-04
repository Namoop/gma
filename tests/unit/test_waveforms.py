"""Independent DWF-shaped oracle; never delegates to the production adapter."""

from collections import Counter, deque
import ctypes as C
from dataclasses import replace
import threading

import numpy as np
import pytest

from gma.devices.waveforms import DwfError, WaveFormsDevice
from gma.errors import CaptureCancelled
from gma.models import AcquisitionConfig


def value(arg):
    return arg.value if hasattr(arg, "value") else arg


class SdkOracle:
    """Small explicit SDK model with settings loss on reset and snapshot caching."""

    def __init__(self, frames=(), *, clamp=False):
        self.calls = []
        self.counts = Counter()
        self.frames = deque(np.asarray(f, dtype=np.float64) for f in frames)
        self.settings = {}
        self.enabled = {}
        self.cache = None
        self.armed = False
        self.opened = False
        self.transport_closed = False
        self.clamp = clamp
        self.fail = set()
        self.override = {}

    def __getattr__(self, name):
        if not name.startswith("FDwf"):
            raise AttributeError(name)

        def call(*args):
            converted = tuple(value(a) for a in args)
            self.calls.append((name, converted))
            self.counts[name] += 1
            if name in self.fail:
                return 0
            if name == "FDwfGetLastErrorMsg":
                args[0].value = b"injected SDK failure"
            elif name == "FDwfGetVersion":
                args[0].value = b"oracle-1"
            elif name == "FDwfEnum":
                args[-1]._obj.value = 1
            elif name == "FDwfEnumDeviceName":
                args[-1].value = b"independent-sdk-oracle"
            elif name == "FDwfEnumSN":
                args[-1].value = b"TEST-001"
            elif name == "FDwfEnumDeviceIsOpened":
                args[-1]._obj.value = int(self.opened)
            elif name == "FDwfDeviceOpen":
                self.opened = True
                args[-1]._obj.value = 17
            elif name == "FDwfDeviceClose":
                self.opened = False
            elif name == "FDwfAnalogInReset":
                policy = self.settings.get("FDwfDeviceAutoConfigure", 1)
                self.settings = {"FDwfAnalogInChannelRange": 5.0, "FDwfAnalogInChannelOffset": 0.0,
                                 "FDwfDeviceAutoConfigure": policy}
            elif name == "FDwfAnalogInChannelCount":
                args[-1]._obj.value = 2
            elif name == "FDwfAnalogInConfigure":
                self.armed = bool(converted[-1])
                self.cache = None
            elif name == "FDwfAnalogInStatus":
                if self.armed and self.frames:
                    self.cache = self.frames.popleft().copy()
                    self.armed = False
                    args[-1]._obj.value = 2
                else:
                    args[-1]._obj.value = 1
            elif name == "FDwfAnalogInStatusData":
                assert self.cache is not None
                assert converted[-1] == len(self.cache)
                C.memmove(args[-2], self.cache.ctypes.data, self.cache.nbytes)
            elif name == "FDwfAnalogInChannelEnableSet":
                self.enabled[converted[1]] = converted[2]
            elif name == "FDwfAnalogInChannelEnableGet":
                args[-1]._obj.value = self.enabled[converted[1]]
            elif name.endswith("Set"):
                key = name[:-3]
                self.settings[key] = converted[-1]
                if self.clamp and key == "FDwfAnalogInFrequency":
                    self.settings[key] = 500.0
                if self.clamp and key == "FDwfAnalogInChannelRange":
                    self.settings[key] = 2.0
            elif name.endswith("Get"):
                key = name[:-3]
                args[-1]._obj.value = self.override.get(key, self.settings[key])
            else:
                raise AssertionError(f"unexpected SDK call {name}")
            return 1

        return call

    def close_transport(self):
        self.transport_closed = True


def settings():
    return AcquisitionConfig(sample_rate_hz=1000, buffer_samples=4, range_v=2.5, offset_v=0.2)


def test_configure_once_rearm_preserves_settings_and_snapshot_order():
    sdk = SdkOracle([[0, 0.2, 0, 0], [0, 0.7, 0, 0]])
    device = WaveFormsDevice(library=sdk, settle_s=0)
    effective = device.configure(settings())
    try:
        first = device.capture(threading.Event(), 0.1)
        second = device.capture(threading.Event(), 0.1)
        assert effective == settings()
        assert sdk.settings["FDwfAnalogInChannelRange"] == 2.5
        assert sdk.settings["FDwfAnalogInChannelOffset"] == 0.2
        assert sdk.counts["FDwfAnalogInReset"] == 1
        assert sdk.counts["FDwfAnalogInFrequencySet"] == 1
        configurations = [args[-2:] for name, args in sdk.calls if name == "FDwfAnalogInConfigure"]
        assert configurations == [(1, 0), (0, 1), (0, 1)]
        np.testing.assert_array_equal(first.samples, [0, 0.2, 0, 0])
        np.testing.assert_array_equal(second.samples, [0, 0.7, 0, 0])
        assert first.samples.dtype == np.float64 and first.samples.flags.writeable
        first.samples[1] = 99
        assert second.samples[1] == 0.7
        assert device.identity["serial"] == "TEST-001"
        assert sdk.enabled == {0: 1, 1: 0}
    finally:
        device.close()
    assert not sdk.opened
    assert not sdk.transport_closed  # Injected external library remains caller-owned.


def test_effective_readback_does_not_repeat_requested_values():
    sdk = SdkOracle(clamp=True)
    device = WaveFormsDevice(library=sdk, settle_s=0)
    try:
        effective = device.configure(settings())
        assert effective.sample_rate_hz == 500
        assert effective.range_v == 2.0
        assert effective.offset_v == 0.2
    finally:
        device.close()


def test_timeout_keeps_device_armed_and_cancel_does_not_rearm():
    sdk = SdkOracle()
    device = WaveFormsDevice(library=sdk, settle_s=0)
    device.configure(settings())
    try:
        for _ in range(2):
            with pytest.raises(TimeoutError):
                device.capture(threading.Event(), 0.005)
        assert device.metrics["rearms"] == 1
        cancelled = threading.Event()
        cancelled.set()
        with pytest.raises(CaptureCancelled):
            device.capture(cancelled, 0.005)
        assert device.metrics["rearms"] == 1
    finally:
        device.close()


def test_pre_cancel_does_not_start_an_acquisition():
    sdk = SdkOracle()
    device = WaveFormsDevice(library=sdk, settle_s=0)
    device.configure(settings())
    cancelled = threading.Event()
    cancelled.set()
    try:
        with pytest.raises(CaptureCancelled):
            device.capture(cancelled, 1)
        assert device.metrics["rearms"] == 0
    finally:
        device.close()


def test_sdk_failure_includes_original_function_and_message():
    sdk = SdkOracle()
    device = WaveFormsDevice(library=sdk, settle_s=0)
    device.configure(settings())
    sdk.fail.add("FDwfAnalogInStatus")
    try:
        with pytest.raises(DwfError, match="FDwfAnalogInStatus: injected SDK failure"):
            device.capture(threading.Event(), 0.1)
    finally:
        device.close()


def test_bad_fixed_trigger_readback_is_rejected_and_partial_open_closes():
    sdk = SdkOracle()
    sdk.override["FDwfAnalogInTriggerPosition"] = 1.0
    device = WaveFormsDevice(library=sdk, settle_s=0)
    try:
        with pytest.raises(DwfError, match="effective trigger Position"):
            device.configure(settings())
    finally:
        device.close()
    assert not sdk.opened


def test_factory_failure_never_loads_native_sdk(monkeypatch):
    import gma.devices.waveforms as module

    def forbidden():
        raise AssertionError("native loading must not occur")

    def failed_factory():
        raise ConnectionError("emulator unavailable")

    monkeypatch.setattr(module, "load_native_dwf", forbidden)
    device = WaveFormsDevice(library_factory=failed_factory, settle_s=0)
    try:
        with pytest.raises(ConnectionError, match="emulator unavailable"):
            device.configure(settings())
    finally:
        device.close()


def test_factory_transport_closes_even_when_stop_fails():
    sdk = SdkOracle()
    device = WaveFormsDevice(library_factory=lambda: sdk, settle_s=0)
    device.configure(settings())
    sdk.fail.add("FDwfAnalogInConfigure")
    with pytest.raises(ExceptionGroup, match="shutdown failed"):
        device.close()
    assert not sdk.opened and sdk.transport_closed
    device.close()  # Idempotent after cleanup failure.


def test_calls_from_another_thread_are_rejected():
    sdk = SdkOracle()
    device = WaveFormsDevice(library=sdk, settle_s=0)
    device.configure(settings())
    errors = []

    def other_thread():
        try:
            device.capture(threading.Event(), 0.01)
        except RuntimeError as error:
            errors.append(str(error))

    thread = threading.Thread(target=other_thread)
    thread.start()
    thread.join(1)
    device.close()
    assert errors == ["device calls must remain on the acquisition owner thread"]
