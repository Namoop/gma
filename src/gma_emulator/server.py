"""Local simulator service. No native library or GUI dependencies are loaded."""

import argparse
from contextlib import contextmanager
from dataclasses import replace
import json
import os
from pathlib import Path
import select
import signal
import socket
import sys
import threading
import time
import uuid

from .engine import DeviceError, Engine
from .models import PRESET_NAMES, Profile, Timing, preset
from .protocol import VERSION, ProtocolError, default_endpoint, receive, send
from .recording import ExperimentRecorder


class Service:
    def __init__(self, endpoint, profile=None, recorder=None):
        self.endpoint = str(endpoint)
        self.recorder = recorder
        self.engine = Engine(profile, recorder=recorder)
        self.lock = threading.RLock()
        self.stopping = threading.Event()
        self.listener = None
        self.sockets = set()
        self.threads = []
        self.resetting = False

    @contextmanager
    def _device_lock(self):
        with self.lock:
            if self.resetting:
                raise DeviceError('Experiment reset in progress; retry after reset completes', 'RESET_IN_PROGRESS')
            yield

    def _reset_experiment(self, scenario_data=None):
        # Freeze the old experiment briefly, then release the engine lock for
        # all disk work. Other requests fail promptly rather than wait on I/O.
        with self._device_lock():
            scenario = None
            if scenario_data is not None:
                from .scenarios import Scenario
                scenario = Scenario(scenario_data, self.engine.equipment, self.engine.profile.seed)
            self.engine._disarm()
            previous = self.engine.snapshot()
            old_recorder = self.engine.recorder
            new_id = str(uuid.uuid4())
            profile = self.engine.recording_profile()
            self.resetting = True
        try:
            recorder = old_recorder.rotate(new_id, profile, previous) if old_recorder else None
        except Exception as exc:
            if old_recorder is not None:
                old_recorder.close(timeout=0)
            with self.lock:
                self.engine.recorder = None
                self.recorder = None
                self.engine._recorder_failed = True
                self.engine.record_error('control', 'RECORDING_ERROR', f'Recording rotation failed: {exc}')
                self.resetting = False
            raise DeviceError(f'Recording rotation failed: {exc}', 'RECORDING_ERROR') from exc
        with self.lock:
            try:
                self.engine.recorder = recorder
                self.recorder = recorder
                self.engine.reset_experiment(rotate_recording=False, new_id=new_id)
                self.engine._recorder_failed = False
                if scenario is not None:
                    self.engine.install_scenario(scenario)
                return dict(snapshot=self.engine.snapshot()), b''
            finally:
                self.resetting = False

    def _wait(self, peer, duration, owner, must_own=False):
        deadline = time.monotonic() + duration
        while not self.stopping.is_set():
            with self._device_lock():
                self.engine.advance()
                if must_own and (not self.engine.present or self.engine.owner != owner):
                    raise DeviceError('Device disconnected during operation', 'DISCONNECTED')
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            readable, _, _ = select.select([peer], [], [], min(.01, remaining))
            if readable and not peer.recv(1, socket.MSG_PEEK):
                raise EOFError('Client disconnected')
        raise EOFError('Service stopping')

    def _request(self, owner, role, request, peer):
        op = request.get('op')
        if role == 'control' and op == 'start_scenario':
            if not isinstance(request.get('scenario'), dict): raise ValueError('scenario must be an object')
            return self._reset_experiment(request['scenario'])
        if role == 'control' and op == 'reset_experiment':
            return self._reset_experiment()
        if op == 'snapshot':
            with self._device_lock():
                return dict(snapshot=self.engine.snapshot()), b''
        if role == 'control':
            with self._device_lock():
                if op == 'set_source':
                    self.engine.set_source(request.get('patch', {}))
                elif op == 'set_equipment':
                    self.engine.set_equipment(request.get('patch', {}))
                elif op == 'set_present':
                    self.engine.set_present(request.get('present'))
                elif op == 'begin_observation':
                    marker = self.engine.begin_observation(request.get('label', ''))
                    return dict(marker=marker, snapshot=self.engine.snapshot()), b''
                elif op == 'end_observation':
                    obs = self.engine.end_observation()
                    return dict(observation=obs, snapshot=self.engine.snapshot()), b''
                elif op == 'scope_preview':
                    preview = self.engine.scope_preview(
                        tap=request.get('tap'),
                        window_s=request.get('window_s', 5e-6),
                        num_samples=request.get('num_samples', 500),
                    )
                    return dict(preview=preview), b''
                elif op == 'shutdown':
                    pass
                else:
                    raise DeviceError(f'Unknown control operation {op}', 'UNSUPPORTED')
                return dict(snapshot=self.engine.snapshot()), b''
        if op != 'sdk':
            raise DeviceError('Operation not available to SDK role', 'FORBIDDEN')
        function, args = request.get('function'), request.get('args')
        if not isinstance(function, str) or len(function) > 128 or not isinstance(args, list) or len(args) > 8:
            raise DeviceError('Invalid SDK request', 'INVALID_ARGUMENT')
        start = time.monotonic_ns()
        with self._device_lock():
            delay = self.engine.latency_s(function, args)
        # Set/reset/start effects occur at issue; ready time is modeled separately.
        mutating = function.endswith('Set') or function in (
            'FDwfDeviceOpen', 'FDwfDeviceConfigOpen', 'FDwfDeviceClose',
            'FDwfAnalogInReset', 'FDwfAnalogInConfigure')
        if mutating:
            with self._device_lock():
                output, payload = self.engine.invoke(owner, function, args, delay)
            self._wait(peer, delay, owner, must_own=function != 'FDwfDeviceClose')
        else:
            self._wait(peer, delay, owner, must_own=bool(args) and function.startswith('FDwfAnalogIn'))
            with self._device_lock():
                output, payload = self.engine.invoke(owner, function, args)
        if payload:
            self._wait(peer, self.engine.profile.timing.transfer_ms / 1000, owner, must_own=True)
        output['server_wall_ns'] = time.monotonic_ns() - start
        return output, payload

    def _peer(self, peer):
        owner = str(uuid.uuid4())
        try:
            peer.settimeout(2)
            hello, payload = receive(peer)
            if payload or hello.get('protocol') != VERSION or hello.get('role') not in ('sdk', 'control'):
                send(peer, dict(ok=False, protocol=VERSION, error='Invalid handshake'))
                return
            role = hello['role']
            send(peer, dict(
                ok=True, protocol=VERSION, experiment_id=self.engine.id,
                capabilities=[
                    'single', 'centered-edge', 'status-cache', 'periodic', 'poisson',
                    'source-control', 'equipment-control', 'scope-preview', 'observations',
                ],
            ))
            # Idle clients are allowed; stop() shuts their sockets to wake reads.
            peer.settimeout(None)
            last_request_id = 0
            while not self.stopping.is_set():
                request, payload = receive(peer)
                request_id = request.get('request_id')
                if type(request_id) is not int or request_id <= last_request_id or payload:
                    raise ProtocolError('Invalid request identifier/payload')
                last_request_id = request_id
                try:
                    output, data = self._request(owner, role, request, peer)
                    send(peer, dict(ok=True, request_id=request_id, **output), data)
                    if role == 'control' and request.get('op') == 'shutdown':
                        self.stop()
                except (DeviceError, ValueError, TypeError, IndexError, KeyError) as exc:
                    code = getattr(exc, 'code', 'INVALID_ARGUMENT')
                    with self.lock:
                        if not self.resetting:
                            self.engine.record_error(role, code, str(exc))
                    send(peer, dict(ok=False, request_id=request_id, error=dict(code=code, message=str(exc))))
        except (EOFError, OSError, ProtocolError):
            pass
        finally:
            with self.lock:
                self.engine.release(owner, advance=not self.resetting)
                self.sockets.discard(peer)
            peer.close()

    def serve(self, ready=None):
        path = Path(self.endpoint)
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.listener = listener
        bound = False
        try:
            listener.bind(str(path))  # Never unlink an existing socket blindly.
            bound = True
            os.chmod(path, 0o600)
            listener.listen(8)
            listener.settimeout(.02)
            if ready:
                ready.set()
            while not self.stopping.is_set():
                try:
                    peer, _ = listener.accept()
                    with self.lock:
                        allowed = len(self.sockets) < 16
                        if allowed:
                            self.sockets.add(peer)
                    if not allowed:
                        peer.settimeout(.1)
                        try:
                            send(peer, dict(ok=False, protocol=VERSION, error='Too many emulator clients'))
                        except OSError:
                            pass
                        peer.close()
                        continue
                    thread = threading.Thread(target=self._peer, args=(peer,), daemon=True)
                    self.threads = [t for t in self.threads if t.is_alive()]
                    self.threads.append(thread)
                    thread.start()
                except socket.timeout:
                    pass
                except OSError:
                    if not self.stopping.is_set():
                        raise
                with self.lock:
                    if not self.resetting:
                        self.engine.advance()
        finally:
            self.stop()
            listener.close()
            for thread in self.threads:
                thread.join(2)
            if bound:
                path.unlink(missing_ok=True)

    def stop(self):
        self.stopping.set()
        with self.lock:
            for peer in tuple(self.sockets):
                try:
                    peer.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--endpoint', default=default_endpoint())
    parser.add_argument('--preset', choices=list(PRESET_NAMES), default='pulser-fixture')
    parser.add_argument('--profile', type=Path)
    parser.add_argument('--seed', type=int, default=42)
    parser.add_argument('--output', type=Path, help='Write final summary JSON on graceful shutdown')
    parser.add_argument('--record', type=Path, help='Write full experiment bundle directory')
    parser.add_argument('--trace-level', choices=['summary', 'standard', 'full'], default='standard')
    parser.add_argument('--call-ms', type=float, default=0)
    parser.add_argument('--configure-ms', type=float, default=0)
    parser.add_argument('--transfer-ms', type=float, default=0)
    args = parser.parse_args(argv)
    profile = Profile.from_dict(json.loads(args.profile.read_text())) if args.profile else replace(
        preset(args.preset, args.seed),
        timing=Timing(call_ms=args.call_ms, configure_ms=args.configure_ms, transfer_ms=args.transfer_ms),
    )
    exp_id = str(uuid.uuid4())
    recorder = ExperimentRecorder(args.record, exp_id, profile.to_dict(), args.trace_level) if args.record else None
    service = Service(args.endpoint, profile, recorder=recorder)
    if recorder is not None:
        service.engine.id = exp_id

    def stop(*unused):
        service.stop()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    print(f'MOCK DWF service: {args.endpoint}; profile={profile.name}; C{profile.source.wired_channel + 1}', flush=True)
    exit_status = 0
    try:
        service.serve()
    finally:
        snap = service.engine.snapshot()
        active_recorder = service.engine.recorder
        if active_recorder is not None:
            if not active_recorder.close(snap):
                print('Recording finalization timed out; bundle may be unfinished.', file=sys.stderr)
                exit_status = 2
            snap['recording_finalizing'] = active_recorder.finalizing
        if args.output:
            args.output.parent.mkdir(parents=True, exist_ok=True)
            temporary = args.output.with_suffix(args.output.suffix + '.tmp')
            temporary.write_text(json.dumps(snap, indent=2) + '\n')
            temporary.replace(args.output)
    return exit_status


if __name__ == '__main__':
    raise SystemExit(main())
