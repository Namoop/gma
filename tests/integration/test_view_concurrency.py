from concurrent.futures import CancelledError
from dataclasses import replace
from pathlib import Path
import sqlite3
import threading
import time

import numpy as np
import pytest

from gma.api import Session
from gma.errors import CaptureCancelled
from gma.models import DeviceCapture
from gma.views.models import RequestToken, ViewSpec
from gma.views.service import ViewService


def test_rebins_during_commits_match_independent_watermark_query(tmp_path, config):
    class Device:
        sent = 0
        def configure(self, requested):
            return requested
        def capture(self, cancel, timeout_s):
            if cancel.wait(.002):
                raise CaptureCancelled()
            self.sent += 1
            return DeviceCapture(np.array([0, .25 if self.sent%2 else .75, 0, 0]), time.monotonic())
        def close(self):
            pass
    session = Session(config, Device(), tmp_path/'run.sqlite')
    service = ViewService()
    try:
        ref = service.register_live(session)
        session.start().result(2)
        for revision in range(8):
            spec = ViewSpec(kind='histogram', histogram_edges_v=(0, .3, .6, 1))
            payload = service.request_view(ref, spec, RequestToken(ref.source_id, 'histogram', 0, revision, revision)).result(3)
            with sqlite3.connect(session.destination) as db:
                heights = [row[0] for row in db.execute('SELECT pulse_height_v FROM events WHERE sequence<=?', (payload.watermark,))]
            db.close()
            expected = np.histogram(heights, bins=spec.histogram_edges_v)[0]
            assert tuple(expected) == payload.snapshot.histogram_counts
            assert payload.snapshot.status.committed == payload.watermark
    finally:
        session.request_stop()
        session.wait(3)
        service.shutdown()


def test_failed_csv_open_does_not_leak_the_only_csv_slot(tmp_path):
    from gma.gui.controller import Controller
    path = tmp_path/'heights.csv'
    path.write_text('pulse_height_V\n0.5\n')
    controller = Controller()
    try:
        with pytest.raises(ValueError, match='per-event'):
            controller.import_csv(path, duration_s=3).result(3)
        assert controller.import_csv(path).result(3).status.accepted == 1
    finally:
        controller.shutdown()


def test_obsolete_rebin_is_cancelled_between_bounded_chunks(tmp_path, config, monkeypatch):
    from gma.storage.run_store import RunStore
    from gma.views.aggregation import Aggregate
    path = tmp_path/'many.sqlite'
    store = RunStore(path, 'many', config, config.acquisition, '2026-12-04T00:00:00+00:00')
    with store.connection:
        store.connection.executemany('INSERT INTO events VALUES (?,?,?,?,?,?,?)',
            ((i, i/1000, '', 'host_receipt', .25 if i%2 else .75, '[]', None) for i in range(1, 10001)))
        store.connection.execute("UPDATE run SET state='completed',elapsed_time_s=11")
    store.close()
    entered, release = threading.Event(), threading.Event()
    original = Aggregate.add
    calls = []
    def held(aggregate, records):
        calls.append(len(records))
        if len(calls) == 1:
            entered.set()
            assert release.wait(5)
        original(aggregate, records)
    monkeypatch.setattr(Aggregate, 'add', held)
    service = ViewService()
    try:
        source = service.open_source(path).result(3).source
        old = service.request_view(source, ViewSpec(kind='histogram', histogram_edges_v=(0, .3, .6, 1)),
                                   RequestToken(source.source_id, 'histogram', 0, 0, 1))
        assert entered.wait(3)
        latest = service.request_view(source, ViewSpec(kind='histogram', histogram_edges_v=(0, .5, 1)),
                                      RequestToken(source.source_id, 'histogram', 0, 1, 2))
        release.set()
        with pytest.raises(CancelledError):
            old.result(3)
        payload = latest.result(3)
        assert payload.snapshot.histogram_counts == (5000, 5000)
        assert max(calls) <= 1000
        assert service.views.high_water <= 1
    finally:
        release.set()
        service.shutdown()


def test_export_cannot_replace_another_opened_recording(tmp_path, config, fixture_device, clock):
    from gma.gui.controller import Controller
    session = Session(config, fixture_device(clock, [(0.1, [0, .25, 0, 0])]), tmp_path/'saved.sqlite', clock=clock)
    session.start().result(3)
    session.wait(3)
    original = session.destination.read_bytes()
    other = tmp_path/'other.csv'
    other.write_text('pulse_height_V\n0.5\n')
    controller = Controller()
    try:
        controller.load(session.destination).result(3)
        controller.import_csv(other).result(3)
        with pytest.raises(ValueError, match='opened source'):
            controller.export(session.destination).result(3)
        assert session.destination.read_bytes() == original
    finally:
        controller.shutdown()
