"""Own a private emulator, or attach to an existing bench without modifying it."""

from contextlib import contextmanager
import os
import json
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import threading
import time


def _request(endpoint, operation='snapshot', timeout_s=.5):
    from gma_emulator.protocol import Connection
    connection = Connection(endpoint, 'control', timeout_s=timeout_s)
    try:
        reply, payload = connection.request(operation)
        if not reply.get('ok') or payload:
            raise RuntimeError(f'Emulator {operation} failed: {reply.get("error")}')
        return reply['snapshot']
    finally:
        connection.close()


def _stop(process, endpoint):
    if process.poll() is not None:
        process.wait()
        return
    try:
        _request(endpoint, 'shutdown')
    except Exception:
        process.terminate()
    try:
        process.wait(timeout=3)
    except subprocess.TimeoutExpired:
        process.terminate()
        try:
            process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=2)


@contextmanager
def _startup_signals():
    """Qt replaces these while its window is open; startup still cleans up."""
    previous = {}
    def interrupted(*_):
        raise KeyboardInterrupt()
    if threading.current_thread() is threading.main_thread():
        for number in (signal.SIGINT, signal.SIGTERM):
            previous[number] = signal.signal(number, interrupted)
    try:
        yield
    finally:
        for number, handler in previous.items():
            signal.signal(number, handler)


@contextmanager
def emulator_service(*, endpoint=None, preset=None, seed=None, startup_timeout_s=5):
    """Yield (endpoint, snapshot). Only a child created here is ever stopped."""
    if os.name != 'posix':
        raise RuntimeError('The current emulator transport requires Linux or macOS')
    from gma_emulator.models import preset as make_profile
    if endpoint is not None:
        if preset is not None or seed is not None:
            raise ValueError('--preset and --seed cannot modify an existing --endpoint')
        endpoint = str(Path(endpoint).expanduser().absolute())
        try:
            snapshot = _request(endpoint)
        except Exception as error:
            raise RuntimeError(f'Cannot connect to emulator at {endpoint}: {error}') from error
        with _startup_signals():
            yield endpoint, snapshot
        return

    profile = make_profile(preset or 'pulser-fixture', 42 if seed is None else seed)
    if startup_timeout_s <= 0:
        raise ValueError('startup timeout must be positive')
    import gma_emulator
    # Also supports source checkouts whose src directory was added to sys.path.
    root = str(Path(gma_emulator.__file__).resolve().parent.parent)
    paths = [root]
    if os.environ.get('PYTHONPATH'):
        paths.append(os.environ['PYTHONPATH'])
    environment = {**os.environ, 'PYTHONPATH': os.pathsep.join(paths)}
    with _startup_signals(), tempfile.TemporaryDirectory(prefix='gma-bench-', dir='/tmp') as directory:
        endpoint = str(Path(directory)/'bench.sock')
        with tempfile.TemporaryFile(mode='w+b') as log:
            process = subprocess.Popen([sys.executable, '-m', 'gma_emulator.server',
                '--endpoint', endpoint, '--preset', profile.name, '--seed', str(profile.seed)],
                env=environment, stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
            try:
                deadline = time.monotonic()+startup_timeout_s
                last_error = None
                while True:
                    if process.poll() is not None:
                        log.seek(0, os.SEEK_END)
                        log.seek(max(0, log.tell()-8192))
                        detail = log.read().decode(errors='replace').strip()
                        raise RuntimeError(f'Emulator exited during startup: {detail}')
                    remaining = deadline-time.monotonic()
                    if remaining <= 0:
                        raise RuntimeError(f'Emulator startup timed out: {last_error}')
                    try:
                        snapshot = _request(endpoint, timeout_s=min(.2, remaining))
                        break
                    except (OSError, EOFError) as error:
                        last_error = error
                        time.sleep(min(.02, remaining))
                yield endpoint, snapshot
            finally:
                _stop(process, endpoint)


@contextmanager
def equipment_controls(endpoint, experiment_id, *, startup_timeout_s=10):
    """Open the existing bench GUI in its own process, without service ownership."""
    root = str(Path(__file__).resolve().parents[2])
    paths = [root]
    if os.environ.get('PYTHONPATH'):
        paths.append(os.environ['PYTHONPATH'])
    environment = {**os.environ, 'PYTHONPATH': os.pathsep.join(paths)}
    with tempfile.TemporaryDirectory(prefix='gma-controls-') as directory, tempfile.TemporaryFile(mode='w+b') as log:
        ready = Path(directory)/'ready.json'
        process = subprocess.Popen([sys.executable, '-m', 'gma.launchers.bench_gui',
            '--endpoint', endpoint, '--ready-file', str(ready)], env=environment,
            stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
        try:
            deadline = time.monotonic()+startup_timeout_s
            while True:
                if process.poll() is not None:
                    log.seek(0, os.SEEK_END)
                    log.seek(max(0, log.tell()-8192))
                    detail = log.read().decode(errors='replace').strip()
                    raise RuntimeError(f'Emulator controls could not open. Check Tkinter, Matplotlib, and display access. {detail}')
                if ready.exists():
                    try:
                        value = json.loads(ready.read_text())
                    except (OSError, ValueError):
                        value = None  # Child may still be writing its small handshake.
                    if value is not None:
                        if value != dict(pid=process.pid, endpoint=endpoint, experiment_id=experiment_id):
                            raise RuntimeError('Emulator controls connected to a different experiment')
                        break
                if time.monotonic() >= deadline:
                    raise RuntimeError('Emulator controls startup timed out')
                time.sleep(.02)
            yield process
        finally:
            if process.poll() is None:
                process.terminate()  # Wrapper handles SIGTERM as Close GUI Only.
                try:
                    process.wait(timeout=4)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=2)
            else:
                process.wait()


def launch_gui(*, endpoint=None, preset=None, seed=None, gui_main=None, controls=True):
    from gma.devices.waveforms import WaveFormsDevice
    from gma_emulator.dwf_adapter import connect
    if gui_main is None:
        from gma.gui.app import main as gui_main
    with emulator_service(endpoint=endpoint, preset=preset, seed=seed) as (address, snapshot):
        label = f'MOCK · {snapshot["profile"]["name"]}'
        print(f'{label} · {address}', flush=True)
        def analysis():
            return gui_main(device_factory=lambda: WaveFormsDevice(
                library_factory=lambda: connect(address, timeout_s=.5), settle_s=0),
                backend_label=label)
        if controls:
            with equipment_controls(address, snapshot['experiment_id']):
                return analysis()
        return analysis()
