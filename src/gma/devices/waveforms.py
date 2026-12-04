"""Narrow Single-mode DWF adapter, accepting a library or transport factory.

    Native DWF loading is lazy and never a fallback for a failed injected factory.
    SDK reference: https://digilent.com/reference/_media/waveforms_sdk_reference_manual.pdf
"""

import ctypes as C
import ctypes.util
from dataclasses import replace
import math
import sys
import threading
import time

import numpy as np

from gma.errors import CaptureCancelled
from gma.models import AcquisitionConfig, DeviceCapture


class DwfError(RuntimeError):
    """SDK failure including the function name and SDK last-error message."""


_I, _D, _B = C.c_int, C.c_double, C.c_ubyte
_PI, _PD, _PB, _PC = C.POINTER(_I), C.POINTER(_D), C.POINTER(_B), C.POINTER(C.c_char)
_SIGNATURES = {
    "FDwfGetVersion": [_PC], "FDwfGetLastErrorMsg": [_PC],
    "FDwfEnum": [_I, _PI], "FDwfEnumDeviceName": [_I, _PC],
    "FDwfEnumSN": [_I, _PC], "FDwfEnumDeviceIsOpened": [_I, _PI],
    "FDwfDeviceOpen": [_I, _PI], "FDwfDeviceClose": [_I],
    "FDwfDeviceAutoConfigureSet": [_I, _I], "FDwfDeviceAutoConfigureGet": [_I, _PI],
    "FDwfAnalogInReset": [_I], "FDwfAnalogInConfigure": [_I, _I, _I],
    "FDwfAnalogInStatus": [_I, _I, _PB],
    "FDwfAnalogInStatusData": [_I, _I, _PD, _I],
    "FDwfAnalogInChannelCount": [_I, _PI],
    "FDwfAnalogInFrequencySet": [_I, _D], "FDwfAnalogInFrequencyGet": [_I, _PD],
    "FDwfAnalogInBufferSizeSet": [_I, _I], "FDwfAnalogInBufferSizeGet": [_I, _PI],
    "FDwfAnalogInAcquisitionModeSet": [_I, _I], "FDwfAnalogInAcquisitionModeGet": [_I, _PI],
    "FDwfAnalogInTriggerSourceSet": [_I, _B], "FDwfAnalogInTriggerSourceGet": [_I, _PB],
}
for _name in ("Enable", "Range", "Offset"):
    _type = _I if _name == "Enable" else _D
    _SIGNATURES[f"FDwfAnalogInChannel{_name}Set"] = [_I, _I, _type]
    _SIGNATURES[f"FDwfAnalogInChannel{_name}Get"] = [_I, _I, C.POINTER(_type)]
for _name in ("Channel", "Type", "Condition", "Level", "Position", "AutoTimeout"):
    _type = _I if _name in ("Channel", "Type", "Condition") else _D
    _SIGNATURES[f"FDwfAnalogInTrigger{_name}Set"] = [_I, _type]
    _SIGNATURES[f"FDwfAnalogInTrigger{_name}Get"] = [_I, C.POINTER(_type)]


def load_native_dwf():
    """Load and type only the native SDK surface used here. Never opens a device."""
    if sys.platform == "darwin":
        path = "/Library/Frameworks/dwf.framework/dwf"
    else:
        path = ctypes.util.find_library("dwf") or ("dwf.dll" if sys.platform == "win32" else "libdwf.so")
    library = C.CDLL(path)
    for name, arguments in _SIGNATURES.items():
        function = getattr(library, name)
        function.argtypes = arguments
        function.restype = None if name == "FDwfDeviceClose" else _I
    return library


def _call(library, name, *args):
    result = getattr(library, name)(*args)
    # Native DeviceClose is void; Python facades may return BOOL to report faults.
    if result is None and name == "FDwfDeviceClose":
        return
    if not result:
        message = C.create_string_buffer(512)
        try:
            library.FDwfGetLastErrorMsg(message)
            detail = message.value.decode("utf-8", errors="replace")
        except Exception as error:
            detail = f"last-error retrieval failed: {error}"
        raise DwfError(f"{name}: {detail or 'SDK returned failure'}")


def _get(library, name, value_type, *args):
    value = value_type()
    _call(library, name, *args, C.byref(value))
    return value.value


def _text(library, name, *args):
    buffer = C.create_string_buffer(256)
    _call(library, name, *args, buffer)
    return buffer.value.decode("utf-8", errors="replace")


def discover(library) -> tuple[dict, ...]:
    """Enumerate before opening a device. The caller owns the library transport."""
    count = _get(library, "FDwfEnum", _I, _I(0))
    return tuple({"index": index,
                  "name": _text(library, "FDwfEnumDeviceName", _I(index)),
                  "serial": _text(library, "FDwfEnumSN", _I(index)),
                  "opened": bool(_get(library, "FDwfEnumDeviceIsOpened", _I, _I(index)))}
                 for index in range(count))


class WaveFormsDevice:
    """Single-mode, centered normal-edge triggering with configure-once rearming.

    Inject a DWF-like `library` or zero-argument `library_factory`. A factory is
    invoked on the SDK owner and its optional close_transport() is owned here.
    An already connected library's transport remains the caller's responsibility.
    close() always releases the device lease, including after partial setup.
    The native default allows 2 s for analog offset settling after configuration;
    synthetic tests may explicitly use settle_s=0.
    """

    def __init__(self, *, library=None, library_factory=None, device_index=-1,
                 poll_interval_s=0.001, settle_s=2.0, clock=time.monotonic):
        if library is not None and library_factory is not None:
            raise ValueError("provide either library or library_factory")
        if type(device_index) is not int or device_index < -1:
            raise ValueError("device_index must be -1 or a nonnegative integer")
        if not math.isfinite(poll_interval_s) or poll_interval_s <= 0:
            raise ValueError("poll interval must be finite and positive")
        if not math.isfinite(settle_s) or settle_s < 0:
            raise ValueError("settle_s must be finite and nonnegative")
        self._library = library
        self._factory = library_factory or load_native_dwf
        self._owns_transport = library is None
        self._index, self._poll, self._settle = device_index, poll_interval_s, settle_s
        self._clock = clock
        self._handle = _I(0)
        self._owner = None
        self._configured = False
        self._armed = False
        self._closed = False
        self.identity = None
        self.metrics = {"configuration_calls": 0, "rearms": 0, "status_polls": 0,
                        "received_captures": 0, "no_trigger_timeouts": 0,
                        "sdk_wall_s": 0.0, "readout_wall_s": 0.0}

    def _assert_owner(self):
        if self._owner != threading.get_ident():
            raise RuntimeError("device calls must remain on the acquisition owner thread")

    def _call(self, name, *args):
        start = time.perf_counter()
        try:
            return _call(self._library, name, self._handle, *args)
        finally:
            self.metrics["sdk_wall_s"] += time.perf_counter() - start

    def _get(self, name, value_type, *args):
        value = value_type()
        self._call(name, *args, C.byref(value))
        return value.value

    def configure(self, requested: AcquisitionConfig) -> AcquisitionConfig:
        if self._owner is not None or self._closed:
            raise RuntimeError("device configuration is single-use")
        self._owner = threading.get_ident()
        if self._library is None:
            self._library = self._factory()
        devices = discover(self._library)
        available = [item for item in devices if not item["opened"]]
        if self._index == -1:
            if not available:
                raise DwfError("no available device")
            chosen = available[0]
        else:
            chosen = next((item for item in devices if item["index"] == self._index), None)
            if chosen is None:
                raise DwfError(f"device index {self._index} is unavailable")
        _call(self._library, "FDwfDeviceOpen", _I(chosen["index"]), C.byref(self._handle))
        if not self._handle.value:
            raise DwfError("FDwfDeviceOpen returned an invalid handle")
        self.identity = {**chosen, "sdk_version": _text(self._library, "FDwfGetVersion"),
                         "adapter": "gma.waveforms.single.v1"}
        self._call("FDwfDeviceAutoConfigureSet", _I(0))
        self._call("FDwfAnalogInReset")
        count = self._get("FDwfAnalogInChannelCount", _I)
        if requested.channel >= count:
            raise ValueError(f"channel {requested.channel} exceeds device channel count {count}")
        for channel in range(count):
            self._call("FDwfAnalogInChannelEnableSet", _I(channel), _I(channel == requested.channel))
        ch = _I(requested.channel)
        self._call("FDwfAnalogInFrequencySet", _D(requested.sample_rate_hz))
        self._call("FDwfAnalogInBufferSizeSet", _I(requested.buffer_samples))
        self._call("FDwfAnalogInAcquisitionModeSet", _I(0))
        self._call("FDwfAnalogInChannelRangeSet", ch, _D(requested.range_v))
        self._call("FDwfAnalogInChannelOffsetSet", ch, _D(requested.offset_v))
        trigger = {"Source": (_B, 2), "Channel": (_I, requested.channel),
                   "Type": (_I, 0), "Condition": (_I, int(requested.trigger_slope == "fall")),
                   "Level": (_D, requested.trigger_level_v), "Position": (_D, 0),
                   "AutoTimeout": (_D, 0)}
        for name, (kind, value) in trigger.items():
            self._call(f"FDwfAnalogInTrigger{name}Set", kind(value))
        self._call("FDwfAnalogInConfigure", _I(1), _I(0))
        self.metrics["configuration_calls"] += 1
        if self._get("FDwfDeviceAutoConfigureGet", _I) != 0:
            raise DwfError("device did not disable AutoConfigure")
        if self._get("FDwfAnalogInAcquisitionModeGet", _I) != 0:
            raise DwfError("device did not accept Single acquisition mode")
        if not self._get("FDwfAnalogInChannelEnableGet", _I, ch):
            raise DwfError("selected channel is not enabled")
        read_trigger = {name: self._get(f"FDwfAnalogInTrigger{name}Get", kind)
                        for name, (kind, _) in trigger.items()}
        for name in ("Source", "Channel", "Type", "Condition", "Position", "AutoTimeout"):
            if read_trigger[name] != trigger[name][1]:
                raise DwfError(f"unsupported effective trigger {name}: {read_trigger[name]}")
        effective = replace(requested,
                            sample_rate_hz=self._get("FDwfAnalogInFrequencyGet", _D),
                            buffer_samples=self._get("FDwfAnalogInBufferSizeGet", _I),
                            range_v=self._get("FDwfAnalogInChannelRangeGet", _D, ch),
                            offset_v=self._get("FDwfAnalogInChannelOffsetGet", _D, ch),
                            trigger_level_v=read_trigger["Level"])
        if self._settle:
            time.sleep(self._settle)
        self._effective = effective
        self._configured = True
        return effective

    def capture(self, cancel: threading.Event, timeout_s: float) -> DeviceCapture:
        self._assert_owner()
        if not self._configured or self._closed:
            raise RuntimeError("device is not configured")
        if not math.isfinite(timeout_s) or timeout_s <= 0:
            raise ValueError("timeout_s must be finite and positive")
        if not self._armed:
            if cancel.is_set():
                raise CaptureCancelled()
            self._call("FDwfAnalogInConfigure", _I(0), _I(1))
            self.metrics["rearms"] += 1
            self._armed = True
        deadline = time.monotonic() + timeout_s
        while True:
            state = self._get("FDwfAnalogInStatus", _B, _I(1))
            self.metrics["status_polls"] += 1
            if state == 2:  # Done. Read the snapshot before any new configure.
                buffer = (_D * self._effective.buffer_samples)()
                start = time.perf_counter()
                self._call("FDwfAnalogInStatusData", _I(self._effective.channel), buffer,
                           _I(self._effective.buffer_samples))
                received = self._clock()
                self.metrics["readout_wall_s"] += time.perf_counter() - start
                self._armed = False
                self.metrics["received_captures"] += 1
                return DeviceCapture(np.ctypeslib.as_array(buffer).copy(), received)
            if cancel.is_set():
                raise CaptureCancelled()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                # Keep the device armed across ordinary idle timeout windows.
                self.metrics["no_trigger_timeouts"] += 1
                raise TimeoutError("no completed trigger in this host wait interval")
            cancel.wait(min(self._poll, remaining))

    def close(self):
        if self._closed:
            return
        if self._owner is not None:
            self._assert_owner()
        errors = []
        if self._handle.value:
            try:
                self._call("FDwfAnalogInConfigure", _I(0), _I(0))
            except Exception as error:
                errors.append(error)
            try:
                self._call("FDwfDeviceClose")
            except Exception as error:
                errors.append(error)
            self._handle = _I(0)
        if self._owns_transport and self._library is not None:
            close = getattr(self._library, "close_transport", None)
            if close:
                try:
                    close()
                except Exception as error:
                    errors.append(error)
        self._closed = True
        if errors:
            raise ExceptionGroup("device shutdown failed", errors)
