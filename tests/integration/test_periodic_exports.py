import csv
from concurrent.futures import CancelledError
from contextlib import contextmanager
import queue
import threading
import time

import numpy as np
import pytest

from gma.errors import CaptureCancelled
from gma.gui.controller import Controller
from gma.models import DeviceCapture


class Device:
    def __init__(self):
        self.frames = queue.Queue()
        self.configurations = 0
        for height in (.25, .75, .25):
            self.frames.put(height)

    def configure(self, requested):
        self.configurations += 1
        return requested

    def capture(self, cancel, timeout_s):
        deadline = time.monotonic()+timeout_s
        while not cancel.is_set():
            try:
                height = self.frames.get(timeout=.005)
                return DeviceCapture(np.array([0, height, 0, 0]), time.monotonic())
            except queue.Empty:
                if time.monotonic() >= deadline:
                    raise TimeoutError()
        raise CaptureCancelled()

    def close(self):
        pass


def eventually(predicate, timeout=3):
    deadline = time.monotonic()+timeout
    while not predicate():
        if time.monotonic() >= deadline:
            raise AssertionError('periodic export condition timed out')
        time.sleep(.005)


def settle(controller):
    for _ in range(4):
        item = controller.auto_exports._inflight
        if item:
            try:
                item[-1].result(3)
            except (OSError, CancelledError):
                pass
        controller.auto_exports.tick()
        if controller.auto_exports._inflight is None:
            return
    raise AssertionError('exports did not coalesce')


@contextmanager
def running(tmp_path, config, folder=None):
    device = Device()
    controller = Controller(lambda: device)
    now = [0.]
    controller.auto_exports.clock = lambda: now[0]
    folder = folder or tmp_path/'exports'
    controller.auto_exports.configure(True, folder, 120)
    controller.start(config, tmp_path/'run.sqlite').result(3)
    eventually(lambda: controller.session.status().committed == 3)
    try:
        yield controller, device, now, folder
    finally:
        controller.auto_exports.configure(False, folder)
        controller.stop().result(3)
        controller.session.wait(3)
        for _, future in tuple(controller._operations):
            try:
                future.result(3)
            except Exception:
                pass
        controller.completed_operations()
        controller.shutdown()


def exported(folder):
    result = []
    for path in sorted(folder.glob('*.csv')):
        with path.open(newline='') as handle:
            result.extend(csv.DictReader(handle))
    return result


def test_periodic_ranges_follow_live_source_and_flush_stop_tail(tmp_path, config):
    with running(tmp_path, config) as (controller, device, now, folder):
        other = tmp_path/'review.csv'
        other.write_text('pulse_height_V\n0.5\n')
        controller.import_csv(other).result(3)
        now[0] = 120
        controller.auto_exports.tick()
        settle(controller)
        assert controller.active() and device.configurations == 1
        assert [int(row['sequence']) for row in exported(folder)] == [1, 2, 3]
        device.frames.put(.75)
        device.frames.put(.25)
        eventually(lambda: controller.session.status().committed == 5)
        controller.stop().result(3)
        controller.session.wait(3)
        controller.auto_exports.tick()  # Final tail, without another 120 s.
        settle(controller)
        rows = exported(folder)
        assert [int(row['sequence']) for row in rows] == [1, 2, 3, 4, 5]
        assert all(row['run_id'] == controller.session.run_id for row in rows)
        assert len(list(folder.glob('*.csv'))) == 2
        assert controller.session.status().received == controller.session.status().committed == 5
        assert not controller.auto_exports.pending(controller.live_source)


def test_failure_pauses_then_retry_exports_all_unacknowledged_rows(tmp_path, config):
    blocked = tmp_path/'blocked'
    blocked.write_text('fixture')
    with running(tmp_path, config, blocked) as (controller, device, now, folder):
        now[0] = 120
        controller.auto_exports.tick()
        settle(controller)
        assert controller.auto_exports.status().startswith('Failed')
        run = controller.auto_exports._runs[controller.live_source.source_id]
        assert run.last_watermark == 0 and run.serial == 1
        now[0] = 10000
        for _ in range(20):
            controller.auto_exports.tick()
        assert run.serial == 1 and controller.active()
        blocked.unlink()  # Remove this test's deliberately blocking fixture.
        blocked.mkdir()
        controller.auto_exports.retry()
        controller.auto_exports.tick()
        settle(controller)
        assert [int(row['sequence']) for row in exported(folder)] == [1, 2, 3]
        assert run.last_watermark == 3 and run.serial == 2


def test_slow_exports_coalesce_deadlines_and_keep_fixed_cutoffs(tmp_path, config, monkeypatch):
    from gma.views import service
    original = service.export_csv
    entered, release = threading.Event(), threading.Event()
    def slow(*args, **kwargs):
        entered.set()
        assert release.wait(3)
        return original(*args, **kwargs)
    monkeypatch.setattr(service, 'export_csv', slow)
    with running(tmp_path, config) as (controller, device, now, folder):
        try:
            now[0] = 120
            controller.auto_exports.tick()
            assert entered.wait(2)
            for _ in range(30):
                now[0] += 120
                controller.auto_exports.tick()
            assert len(controller.pending_files()) == 1
            device.frames.put(.75)
            device.frames.put(.25)
            eventually(lambda: controller.session.status().committed == 5)
        finally:
            release.set()
        settle(controller)
        assert [int(row['sequence']) for row in exported(folder)] == [1, 2, 3, 4, 5]
        assert len(list(folder.glob('*.csv'))) == 2
        assert device.configurations == 1


def test_shutdown_flushes_a_short_run_without_waiting_for_deadline(tmp_path, config):
    with running(tmp_path, config) as (controller, device, now, folder):
        assert controller.begin_shutdown().result(4)
        assert [int(row['sequence']) for row in exported(folder)] == [1, 2, 3]
        assert controller.session.status().pending_recovery == 0


def test_disabled_policy_does_not_write_files(tmp_path, config):
    with running(tmp_path, config) as (controller, device, now, folder):
        controller.auto_exports.configure(False, folder)
        now[0] = 10000
        controller.auto_exports.tick()
        assert not folder.exists()


def test_final_failure_can_be_redirected_after_acquisition_stops(tmp_path, config):
    blocked = tmp_path/'blocked'
    blocked.write_text('fixture')
    with running(tmp_path, config, blocked) as (controller, device, now, folder):
        controller.stop().result(3)
        controller.session.wait(3)
        controller.auto_exports.tick()
        settle(controller)
        assert controller.auto_exports.status().startswith('Failed')
        replacement = tmp_path/'corrected'
        controller.auto_exports.configure(True, replacement)
        controller.auto_exports.tick()
        settle(controller)
        assert [int(row['sequence']) for row in exported(replacement)] == [1, 2, 3]


def test_recovered_tail_is_exported_after_the_initial_final_snapshot(tmp_path, config):
    from gma.api import Session
    from gma.storage.run_store import RunStore
    class FaultStore(RunStore):
        def append(self, event, samples):
            if event.sequence == 2:
                raise OSError('injected failure')
            super().append(event, samples)
    device = Device()
    controller = Controller(lambda: device, session_factory=lambda cfg, dev, path:
                            Session(cfg, dev, path, store_factory=FaultStore))
    folder = tmp_path/'exports'
    controller.auto_exports.configure(True, folder)
    try:
        controller.start(config, tmp_path/'run.sqlite').result(3)
        controller.session.wait(3)
        controller.auto_exports.tick()
        settle(controller)
        assert [int(row['sequence']) for row in exported(folder)] == [1]
        controller.recover().result(3)
        latest = controller.session.view_state()[4]
        assert latest[0].sequence == controller.session.status().received
        sequences = [item[0].sequence for item in controller.session.preview_frames(latest[0].sequence)]
        assert len(sequences) == len(set(sequences))
        assert controller.auto_exports.pending(controller.live_source)
        controller.auto_exports.tick()
        settle(controller)
        assert [int(row['sequence']) for row in exported(folder)] == list(range(1, controller.session.status().received+1))
    finally:
        controller.completed_operations()
        controller.shutdown()


def test_fresh_runs_keep_distinct_export_streams(tmp_path, config):
    controller = Controller(Device)
    now = [0.]
    controller.auto_exports.clock = lambda: now[0]
    folder = tmp_path/'exports'
    controller.auto_exports.configure(True, folder, 120)
    identities = []
    try:
        for i in range(2):
            controller.start(config, tmp_path/f'run{i}.sqlite').result(3)
            eventually(lambda: controller.session.status().committed == 3)
            identities.append(controller.session.run_id)
            now[0] += 120
            controller.auto_exports.tick()
            controller.stop().result(3)
            controller.session.wait(3)
        controller.auto_exports.tick()
        settle(controller)
        rows = exported(folder)
        assert len(rows) == 6
        for identity in identities:
            assert [int(row['sequence']) for row in rows if row['run_id'] == identity] == [1, 2, 3]
    finally:
        controller.completed_operations()
        controller.shutdown()
