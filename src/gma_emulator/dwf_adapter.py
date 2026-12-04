"""ctypes-shaped DWF facade for the unchanged WaveFormsADS wrapper."""

import ctypes
import math
import socket
import threading
import time

import numpy as np

from .protocol import Connection, ProtocolError


def _value(arg):
    value = arg.value if hasattr(arg, 'value') else arg
    return int(value) if isinstance(value, bool) else value


def _put(pointer, value):
    target = pointer._obj if hasattr(pointer, '_obj') else pointer.contents
    target.value = value


def _text(buffer, value):
    buffer.value = str(value).encode()[:max(0, len(buffer)-1)]


class DwfLibrary:
    def __init__(self, endpoint, timeout_s=2):
        if not isinstance(timeout_s, (int, float)) or not math.isfinite(timeout_s) or timeout_s <= 0:
            raise ValueError('timeout_s must be finite and positive')
        self.connection = Connection(endpoint, 'sdk', timeout_s)
        self.lock = threading.RLock()
        self.error = ''
        self.handle = None
        self.frame = None
        self.channels = {}
        self.metrics = dict(frames_received=0, data_copies=0, rpc_calls=0, rpc_wall_s=0.0)

    def __getattr__(self, name):
        if not name.startswith('FDwf'): raise AttributeError(name)
        return lambda *args: self._call(name, args)

    def close_transport(self):
        with self.lock:
            self.connection.close()
            self.handle, self.frame, self.channels = None, None, {}

    def _rpc(self, name, args):
        start = time.perf_counter()
        try:
            reply, payload = self.connection.request('sdk', function=name, args=args)
        finally:
            self.metrics['rpc_calls'] += 1
            self.metrics['rpc_wall_s'] += time.perf_counter()-start
        if not reply.get('ok'):
            error = reply.get('error', {})
            self.error = f"{error.get('code', 'ERROR')}: {error.get('message', 'Emulator call failed')}"
            return None, b''
        return reply, payload

    def _cache(self, reply, payload):
        frame = reply.get('frame')
        if frame is None: return
        if frame.get('cached'):
            if payload or self.frame is None or self.frame['id'] != frame.get('id'):
                raise ProtocolError('Snapshot cache identity mismatch')
            return
        size, channels = frame.get('sample_count'), frame.get('channels')
        if type(size) is not int or not 1 <= size <= 65536 or frame.get('dtype') != '<f8':
            raise ProtocolError('Invalid frame format')
        if not isinstance(channels, list) or not 1 <= len(channels) <= 2 or len(set(channels)) != len(channels) or any(type(i) is not int or i not in (0, 1) for i in channels):
            raise ProtocolError('Invalid channel mapping')
        if len(payload) != size*len(channels)*8: raise ProtocolError('Waveform payload size mismatch')
        samples = np.frombuffer(payload, dtype='<f8').reshape(len(channels), size).copy()
        self.channels = {channel: samples[index] for index, channel in enumerate(channels)}
        self.frame = frame
        self.metrics['frames_received'] += 1

    def _call(self, name, args):
        with self.lock:
            try:
                if name == 'FDwfGetLastErrorMsg':
                    _text(args[0], self.error)
                    return 1
                if name == 'FDwfGetLastError':
                    _put(args[0], int(bool(self.error)))
                    return 1
                if name == 'FDwfAnalogInStatusData':
                    handle, channel, buffer, count = args
                    handle, channel, count = _value(handle), _value(channel), _value(count)
                    if handle != self.handle or self.frame is None or channel not in self.channels:
                        self.error = 'NO_SNAPSHOT: call Status(read_data=True) on a completed frame first'
                        return 0
                    if type(count) is not int or not 0 <= count <= self.frame['sample_count']:
                        self.error = 'INVALID_ARGUMENT: requested samples exceed cached frame'
                        return 0
                    if isinstance(buffer, ctypes.Array) and len(buffer) < count:
                        self.error = 'INVALID_ARGUMENT: destination buffer too small'
                        return 0
                    data = np.ascontiguousarray(self.channels[channel][:count], dtype=np.float64)
                    ctypes.memmove(buffer, data.ctypes.data, data.nbytes)
                    self.metrics['data_copies'] += 1
                    return 1
                output_index = None
                text_index = None
                status = False
                if name == 'FDwfGetVersion': text_index = 0
                elif name in ('FDwfEnumDeviceName', 'FDwfEnumUserName', 'FDwfEnumSN'): text_index = 1
                elif name in ('FDwfEnum', 'FDwfEnumDeviceIsOpened'): output_index = 1
                elif name == 'FDwfDeviceOpen': output_index = 1
                elif name == 'FDwfDeviceConfigOpen': output_index = 2
                elif name == 'FDwfAnalogInStatus': output_index, status = 2, True
                elif name.endswith('Get') or name == 'FDwfAnalogInChannelCount': output_index = len(args)-1
                omitted = output_index if output_index is not None else text_index
                wire = [_value(value) for i, value in enumerate(args) if i != omitted]
                if any(type(value) not in (int, float, bool, str) for value in wire):
                    self.error = 'INVALID_ARGUMENT: unsupported SDK argument type'
                    return 0
                reply, payload = self._rpc(name, wire)
                if reply is None:
                    if name in ('FDwfAnalogInStatus', 'FDwfDeviceClose'):
                        self.frame, self.channels = None, {}
                    return 0
                if text_index is not None: _text(args[text_index], reply['text'])
                elif output_index is not None:
                    _put(args[output_index], reply['state'] if status else reply['value'])
                if name in ('FDwfDeviceOpen', 'FDwfDeviceConfigOpen'):
                    self.handle = reply['value']
                if status: self._cache(reply, payload)
                if name.endswith('Set') and name.startswith('FDwfAnalogIn') or name in (
                        'FDwfAnalogInReset', 'FDwfAnalogInConfigure', 'FDwfDeviceClose', 'FDwfDeviceOpen', 'FDwfDeviceConfigOpen'):
                    self.frame, self.channels = None, {}
                if name == 'FDwfDeviceClose': self.handle = None
                return 1
            except (OSError, EOFError, ProtocolError, ValueError, TypeError, KeyError, IndexError, AttributeError) as exc:
                self.error = f'MOCK_CONNECTION_OR_ARGUMENT_ERROR: {exc}'
                self.connection.close()
                self.frame, self.channels = None, {}
                return 0


def connect(endpoint: str, *, timeout_s: float = 2.0) -> DwfLibrary:
    """Open mock transport only. Device ownership starts at FDwfDeviceOpen."""
    return DwfLibrary(endpoint, timeout_s)
