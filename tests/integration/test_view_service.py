from concurrent.futures import CancelledError
from dataclasses import replace
import json
import threading

import pytest

from gma.api import Session
from gma.storage.run_store import RunStore
from gma.views.models import RequestToken, SourceKind, ViewSpec
from gma.views.service import ViewService
from gma.views.tasks import Cancellation
from gma.storage.csv import export_csv


def token(ref, kind="histogram", revision=0):
    return RequestToken(ref.source_id, kind, 0, revision, revision)


def test_live_rebin_and_offline_views_agree_with_analytic_results(tmp_path, config, fixture_device, clock):
    frames = [(0.1, [0, 0.25, 0, 0]), (0.2, [0, 0.75, 0, 0]), (1.0, [0, 0.75, 0, 0])]
    session = Session(config, fixture_device(clock, frames), tmp_path / "run.sqlite", clock=clock)
    service = ViewService()
    try:
        ref = service.register_live(session)
        session.start().result(2)
        session.wait(2)
        spec = ViewSpec(kind="histogram", histogram_edges_v=(0, .5, 1), rate_history_bins=5)
        result = service.request_view(ref, spec, token(ref)).result(3)
        assert result.watermark == 3
        assert result.snapshot.histogram_counts == (1, 2)
        assert [b.count for b in result.snapshot.rate_bins] == [2, 1, 0]
        other = replace(spec, histogram_edges_v=(0, .3, .6, 1))
        rebuilt = service.request_view(ref, other, token(ref, revision=1)).result(3)
        assert rebuilt.snapshot.histogram_counts == (1, 0, 2)
        opened = service.open_source(session.destination).result(3).source
        offline = service.request_view(opened, other, token(opened)).result(3)
        assert offline.snapshot.histogram_counts == rebuilt.snapshot.histogram_counts
        waveform = service.request_view(ref, replace(spec, kind="waveform"), token(ref, "waveform")).result(3).waveform
        assert waveform.raw_v == (0, .75, 0, 0)
        assert waveform.processed_v == waveform.raw_v
        assert waveform.persisted
    finally:
        service.shutdown()


def test_statistics_publish_only_after_commit_acknowledgement(tmp_path, config, fixture_device, clock):
    entered, release = threading.Event(), threading.Event()

    class SlowStore(RunStore):
        def append(self, event, samples):
            entered.set()
            assert release.wait(3)
            super().append(event, samples)

    session = Session(config, fixture_device(clock, [(0.1, [0, .75, 0, 0])]),
                      tmp_path / "run.sqlite", clock=clock, store_factory=SlowStore)
    service = ViewService()
    try:
        ref = service.register_live(session)
        session.start().result(2)
        assert entered.wait(2)
        assert sum(session.snapshot().histogram_counts) == 0
        result = service.request_view(ref, ViewSpec(kind="histogram"), token(ref)).result(2)
        assert result.watermark == result.snapshot.status.committed == 0
        raw = service.request_view(ref, ViewSpec(), token(ref, "waveform")).result(2).waveform
        assert raw is not None and not raw.persisted
    finally:
        release.set()
        session.wait(3)
        service.shutdown()


def test_csv_metadata_duration_and_stable_pages(tmp_path):
    source = tmp_path / "data.csv"
    source.write_text('schema_version,run_id,sequence,elapsed_time_s,host_received_utc,timestamp_source,pulse_height_V,quality_flags\n'
                      '1,original,101,0.1,2026-12-03T00:00:00,host_receipt,0.25,[]\n'
                      '1,original,105,0.2,2026-12-03T00:00:01,host_receipt,0.75,[]\n')
    service = ViewService()
    try:
        ref = service.open_source(source).result(3).source
        page = service.request_events(ref, token(ref, "events"), limit=1).result(3)
        assert page.rows[0].sequence == 101
        assert page.rows[0].row_number == 1
        assert page.rows[0].host_received_utc == "2026-12-03T00:00:00"
        next_page = service.request_events(ref, token(ref, "events"), cursor=page.next_cursor).result(3)
        assert next_page.rows[0].sequence == 105 and next_page.finished
        service.set_duration(ref, 3).result(2)
        result = service.request_view(ref, ViewSpec(kind="rate"), token(ref, "rate")).result(2)
        assert [b.count for b in result.snapshot.rate_bins] == [2, 0, 0]
        assert service.export_source(ref, tmp_path / "copied.csv").result(3).rows == 2
        assert source.read_bytes() == (tmp_path / "copied.csv").read_bytes()
    finally:
        service.shutdown()


def test_cancelled_export_does_not_replace_previous_destination(tmp_path, config, fixture_device, clock):
    session = Session(config, fixture_device(clock, [(0.1, [0, .25, 0, 0])]),
                      tmp_path / "run.sqlite", clock=clock)
    session.start().result(2)
    session.wait(2)
    destination = tmp_path / "export.csv"
    destination.write_text("previous")
    cancel = Cancellation()
    cancel.cancel()
    with pytest.raises(CancelledError):
        export_csv(session.destination, destination, cancel=cancel)
    assert destination.read_text() == "previous"
    assert not [p for p in tmp_path.iterdir() if p.name.startswith("tmp")]
