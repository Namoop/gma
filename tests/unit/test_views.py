from concurrent.futures import CancelledError
import threading

import numpy as np
import pytest

from gma.views.models import ViewSpec
from gma.views.preview import preview
from gma.views.tasks import Cancellation, CoalescingExecutor


def test_envelope_keeps_narrow_peaks_extrema_order_and_endpoints():
    samples = np.zeros(65536)
    samples[10001] = 7
    samples[10003] = -3
    samples[50013] = 4
    values, indices = preview(samples, 128)
    assert len(indices) <= 128
    assert indices[0] == 0 and indices[-1] == len(samples)-1
    assert all(a < b for a, b in zip(indices, indices[1:]))
    assert {10001, 10003, 50013}.issubset(indices)
    assert max(values) == 7 and min(values) == -3


def test_envelope_preserves_missing_data_markers_and_both_polarities():
    samples = np.zeros(2000)
    samples[200:205] = np.nan
    samples[210] = 10
    samples[220] = -7
    values, indices = preview(samples, 32)
    assert len(indices) <= 32
    assert any(np.isnan(values))
    assert np.nanmax(values) == 10 and np.nanmin(values) == -7


def test_admission_replaces_pending_jobs_without_an_unbounded_queue():
    executor = CoalescingExecutor(workers=1)
    entered, release = threading.Event(), threading.Event()
    try:
        def first(cancel):
            entered.set()
            assert release.wait(2)
            return 1
        running = executor.submit(("source", "view"), first)
        assert entered.wait(1)
        queued = [executor.submit(("source", "view"), lambda cancel, value=i: value) for i in range(100)]
        assert executor.busy() == (1, 1)
        assert executor.high_water == 1
        assert all(future.cancelled() for future in queued[:-1])
        release.set()
        assert running.result(2) == 1
        assert queued[-1].result(2) == 99
    finally:
        release.set()
        executor.shutdown()


@pytest.mark.parametrize("kwargs", [{"rate_bin_s": 1e-20}, {"rate_history_bins": 10001},
                                    {"preview_points": 10000}, {"kind": "unknown"},
                                    {'trace_count': 17}, {'trace_count': True},
                                    {'preview_points': 4, 'trace_count': 2}, {'after_sequence': -1}])
def test_view_resource_limits_are_validated_before_allocation(kwargs):
    with pytest.raises(ValueError):
        ViewSpec(**kwargs)


def test_time_base_maps_to_nearest_sample_without_silent_clamping():
    from gma.models import samples_for_duration
    assert samples_for_duration(100e6, 5e-6) == 500
    assert samples_for_duration(1000, .0025) == 3
    for rate, duration in ((0, 1), (1000, 0), (1000, 1e-9), (1e300, 1e300)):
        with pytest.raises(ValueError):
            samples_for_duration(rate, duration)
