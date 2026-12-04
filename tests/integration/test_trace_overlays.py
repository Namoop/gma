from dataclasses import replace

import numpy as np
import pytest

from gma.api import Session
from gma.models import AcquisitionConfig, RunConfig
from gma.views.models import RequestToken, ViewSpec
from gma.views.service import ViewService


@pytest.mark.parametrize('retain', [True, False])
def test_recent_overlays_are_exact_and_independent_of_raw_retention(tmp_path, config, fixture_device, clock, retain):
    config = replace(config, retain_waveforms=retain)
    frames = [(i/100, [0, i/10, 0, 0]) for i in range(1, 7)]
    session = Session(config, fixture_device(clock, frames), tmp_path/'run.sqlite', clock=clock)
    service = ViewService()
    try:
        source = service.register_live(session)
        session.start().result(2)
        session.wait(2)
        token = RequestToken(source.source_id, 'waveform')
        spec = ViewSpec(trace_count=4, preview_points=128)
        payload = service.request_view(source, spec, token).result(3)
        assert [trace.sequence for trace in payload.waveforms] == [3, 4, 5, 6]
        assert [max(trace.raw_v) for trace in payload.waveforms] == [.3, .4, .5, .6]
        assert all(trace.raw_v == trace.processed_v and trace.persisted for trace in payload.waveforms)
        assert payload.waveform == payload.waveforms[-1]
        assert session.status().committed == 6
        cleared = service.request_view(source, replace(spec, after_sequence=6), token).result(3)
        assert cleared.waveforms == () and cleared.waveform is None
        selected = service.request_view(source, replace(spec, after_sequence=6, sequence=2), token).result(3)
        assert len(selected.waveforms) == 1 and selected.waveform.sequence == 2
        opened = service.open_source(session.destination).result(3).source
        offline = service.request_view(opened, spec, RequestToken(opened.source_id, 'waveform')).result(3)
        if retain:
            assert offline.waveforms == payload.waveforms
        else:
            assert offline.waveforms == ()
    finally:
        service.shutdown()


def test_large_trace_history_and_combined_preview_are_bounded(tmp_path, fixture_device, clock):
    config = RunConfig(acquisition=AcquisitionConfig(buffer_samples=65536), retain_waveforms=False)
    frames = []
    for i in range(1, 21):
        samples = np.zeros(65536)
        samples[10001] = i/20
        frames.append((i/100, samples))
    session = Session(config, fixture_device(clock, frames), tmp_path/'large.sqlite', clock=clock)
    service = ViewService()
    try:
        source = service.register_live(session)
        session.start().result(2)
        session.wait(3)
        assert session._recent_frame_bytes <= 16*1024*1024
        assert len(session.preview_frames(20)) == 16
        assert all(not item[0].samples.flags.writeable for item in session.preview_frames(20))
        payload = service.request_view(source, ViewSpec(trace_count=16, preview_points=8192),
                                       RequestToken(source.source_id, 'waveform')).result(3)
        assert [trace.sequence for trace in payload.waveforms] == list(range(5, 21))
        assert sum(len(trace.raw_v) for trace in payload.waveforms) <= 8192
        assert sum(len(trace.processed_v) for trace in payload.waveforms) <= 8192
        assert [max(trace.raw_v) for trace in payload.waveforms] == [i/20 for i in range(5, 21)]
        assert session.status().received == session.status().committed == 20
    finally:
        service.shutdown()


def test_histogram_preview_is_latest_capture_without_changing_counts(tmp_path, config, fixture_device, clock):
    session = Session(config, fixture_device(clock, [(i/10, [0, .25 if i%2 else .75, 0, 0])
                      for i in range(1, 5)]), tmp_path/'run.sqlite', clock=clock)
    service = ViewService()
    try:
        source = service.register_live(session)
        session.start().result(2)
        session.wait(2)
        spec = ViewSpec(kind='histogram', sequence=1, trace_count=4, after_sequence=4,
                        histogram_edges_v=(0, .5, 1))
        payload = service.request_view(source, spec, RequestToken(source.source_id, 'histogram')).result(3)
        assert payload.snapshot.histogram_counts == (2, 2)
        assert payload.waveform.sequence == 4 and max(payload.waveform.raw_v) == .75
    finally:
        service.shutdown()
