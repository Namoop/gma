"""Small headless client. Demo data is an analytic software fixture only."""

import argparse
from contextlib import contextmanager
from dataclasses import asdict
import json
from pathlib import Path
import signal
import sqlite3
import threading
import time

import numpy as np

from gma.api import AcquisitionConfig, RunConfig, Session, open_recording
from gma.config import config_json, load_config
from gma.devices.waveforms import WaveFormsDevice, discover, load_native_dwf
from gma.errors import EndOfStream
from gma.models import DeviceCapture
from gma.storage.csv import export_csv
from gma.models import positive


class _DemoClock:
    def __init__(self):
        self.now = 100.0

    def __call__(self):
        return self.now


class _DemoDevice:
    """Three exact peaks and host-receipt times on an injected test clock.

    This does not model detector/ADC timing or emulator transport.
    """

    def __init__(self, clock):
        self.clock = clock
        self.frames = iter(((0.1, 0.2), (0.2, 0.7), (1.0, 0.8)))

    def configure(self, requested):
        return requested

    def capture(self, cancel, timeout_s):
        try:
            elapsed, height = next(self.frames)
        except StopIteration:
            self.clock.now = 103.0
            raise EndOfStream()
        self.clock.now = 100.0 + elapsed
        return DeviceCapture(np.array([0.0, height, 0.0, 0.0]), self.clock())

    def close(self):
        pass


@contextmanager
def _termination_signals(stop):
    previous = {}
    if threading.current_thread() is threading.main_thread():
        for signum in (signal.SIGINT, signal.SIGTERM):
            previous[signum] = signal.signal(signum, lambda *_: stop.set())
    try:
        yield
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, handler)


def record(config, device, destination, duration_s):
    """Blocking CLI/harness workflow. Always stops and joins before returning.

    Emulator launchers can call this with a WaveFormsDevice whose library factory
    connects to their service. GMA itself neither selects nor imports emulator IPC.
    """
    positive(duration_s, "duration_s")
    stop = threading.Event()
    session = Session(config, device, destination)
    with _termination_signals(stop):
        try:
            session.start().result()
            deadline = time.monotonic() + duration_s
            while not stop.is_set() and time.monotonic() < deadline:
                try:
                    session.wait(timeout=min(0.1, max(0, deadline - time.monotonic())))
                    break
                except TimeoutError:
                    continue
        finally:
            session.request_stop()
            session.wait()
    return session


def main(argv=None, *, device_factory=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    demo = commands.add_parser("demo", help="Record three deterministic test captures; no hardware")
    demo.add_argument("recording", type=Path)
    demo.add_argument("--export", type=Path, dest="csv_path")
    commands.add_parser("config", help="Print a versioned default configuration as JSON")
    gui = commands.add_parser("gui", help="Open the optional Qt desktop client")
    gui.add_argument('--emulator', action='store_true', help='Open analysis and emulator equipment GUIs on one shared service')
    gui.add_argument('--no-controls', action='store_true', help='With --emulator, open only the analysis GUI')
    gui.add_argument('--endpoint', help='Attach to an existing emulator and leave it running on close')
    gui.add_argument('--preset', help='Preset for a new private emulator (default: pulser-fixture)')
    gui.add_argument('--seed', type=int, help='Seed for a new private emulator (default: 42)')
    commands.add_parser("devices", help="List native WaveForms devices without opening them")
    acquire = commands.add_parser("record", help="Record WaveForms hardware (or an explicitly injected device)")
    acquire.add_argument("recording", type=Path)
    acquire.add_argument("--config", type=Path)
    acquire.add_argument("--seconds", type=float, default=10)
    acquire.add_argument("--device-index", type=int, default=-1)
    acquire.add_argument("--settle-s", type=float, default=2.0)
    acquire.add_argument("--export", type=Path, dest="csv_path")
    inspect = commands.add_parser("inspect", help="Read recording metadata and counters")
    inspect.add_argument("recording", type=Path)
    export = commands.add_parser("export", help="Atomically export a committed recording snapshot")
    export.add_argument("recording", type=Path)
    export.add_argument("destination", type=Path)
    args = parser.parse_args(argv)
    if args.command == 'gui':
        if not args.emulator and (args.no_controls or any(value is not None for value in (args.endpoint, args.preset, args.seed))):
            parser.error('--endpoint, --preset, --seed, and --no-controls require --emulator')
        if args.emulator and device_factory is not None:
            parser.error('--emulator cannot be combined with an injected device factory')
        if args.endpoint is not None and (args.preset is not None or args.seed is not None):
            parser.error('--preset and --seed apply only when starting a new emulator')
    try:
        if args.command == "devices":
            print(json.dumps(discover(load_native_dwf()), indent=2))
        elif args.command == "gui":
            try:
                from gma.gui.app import main as gui_main
            except ModuleNotFoundError as error:
                if error.name in ('PySide6', 'pyqtgraph'):
                    parser.exit(1, 'gma: From the project directory, install desktop dependencies with pip install ".[gui]"\n')
                raise
            if args.emulator:
                from gma.launchers.emulator import launch_gui
                return launch_gui(endpoint=args.endpoint, preset=args.preset, seed=args.seed, gui_main=gui_main,
                                  controls=not args.no_controls)
            return gui_main(device_factory=device_factory)
        elif args.command == "config":
            print(config_json(RunConfig()))
        elif args.command == "record":
            positive(args.seconds, "seconds")
            config = load_config(args.config) if args.config else RunConfig()
            device = device_factory() if device_factory else WaveFormsDevice(
                device_index=args.device_index, settle_s=args.settle_s)
            session = record(config, device, args.recording, args.seconds)
            print(json.dumps(asdict(session.snapshot()), indent=2))
            if session.status().errors:
                return 1
            if args.csv_path:
                session.export_csv(args.csv_path).result()
        elif args.command == "demo":
            clock = _DemoClock()
            config = RunConfig(acquisition=AcquisitionConfig(buffer_samples=4, sample_rate_hz=1000))
            session = Session(config, _DemoDevice(clock), args.recording, clock=clock)
            session.start().result()
            status = session.wait()
            print(json.dumps(asdict(session.snapshot()), indent=2))
            if status.errors:
                return 1
            if args.csv_path:
                session.export_csv(args.csv_path).result()
        elif args.command == "inspect":
            summary = open_recording(args.recording).summary()
            print(json.dumps({**asdict(summary), "record_count": summary.committed}, indent=2))
        else:
            print(json.dumps({"exported_records": export_csv(args.recording, args.destination)}))
        return 0
    except (OSError, ValueError, RuntimeError, sqlite3.Error) as error:
        parser.exit(1, f"gma: {error}\n")


if __name__ == "__main__":
    raise SystemExit(main())
