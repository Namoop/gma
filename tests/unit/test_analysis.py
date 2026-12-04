from dataclasses import replace
import math

import numpy as np
import pytest

from gma.analysis.pipeline import Analyzer
from gma.analysis.statistics import Statistics
from gma.models import AcquisitionConfig, ProcessingConfig, RunConfig
from gma.models import regular_histogram_edges


@pytest.mark.parametrize("changes", [
    {"sample_rate_hz": 0}, {"sample_rate_hz": math.nan}, {"buffer_samples": 1},
    {"buffer_samples": 2.5}, {"channel": -1}, {"channel": True},
    {"range_v": -1}, {"offset_v": math.inf}, {"trigger_slope": "either"},
    {"capture_timeout_s": 0},
    {"sample_rate_hz": True},
])
def test_invalid_acquisition_settings(changes):
    with pytest.raises(ValueError):
        AcquisitionConfig(**changes)


@pytest.mark.parametrize("changes", [
    {"histogram_edges_v": (0, 1, 1)}, {"histogram_edges_v": (0, math.nan)},
    {"queue_bytes": 1}, {"rate_bin_s": 0}, {"queue_captures": 0},
    {"processing": ProcessingConfig(bandpass_hz=(1, 500))},
    {"processing": ProcessingConfig(height_mode="baseline", baseline_samples=4)},
    {"retain_waveforms": "false"},
])
def test_invalid_run_settings(config, changes):
    with pytest.raises(ValueError):
        replace(config, **changes)


def test_independent_height_definitions(config):
    samples = np.array([0.2, 0.2, 0.9, 0.3])
    maximum = Analyzer(ProcessingConfig(), config.acquisition)
    baseline = Analyzer(ProcessingConfig(height_mode="baseline", baseline_samples=2), config.acquisition)
    assert maximum.measure(samples) == (0.9, ())
    assert baseline.measure(samples)[0] == pytest.approx(0.7)
    negative = Analyzer(ProcessingConfig(height_mode="baseline", baseline_samples=2, polarity=-1), config.acquisition)
    assert negative.measure(-samples)[0] == pytest.approx(0.7)
    np.testing.assert_array_equal(samples, [0.2, 0.2, 0.9, 0.3])


def test_rejection_and_clipping(config):
    analyzer = Analyzer(config.processing, config.acquisition)
    assert analyzer.measure(np.array([0, math.nan, 0, 0])) == (None, ("nonfinite_samples",))
    assert analyzer.measure(np.array([0, 2.5, 0, 0])) == (2.5, ("possible_clipping",))


def test_filter_matches_independent_first_order_recurrence(config):
    # For a first-order Butterworth bandpass, the bilinear-transform numerator
    # is [a, 0, -a], denominator [1,b,c]. Compute them independently of scipy.
    fs, low, high = 1000.0, 10.0, 100.0
    wl, wh = 2 * fs * np.tan(np.pi * np.array([low, high]) / fs)
    bandwidth, center_squared, k = wh - wl, wh * wl, 2 * fs
    denominator = k*k + bandwidth*k + center_squared
    a = bandwidth*k / denominator
    b = (-2*k*k + 2*center_squared) / denominator
    c = (k*k - bandwidth*k + center_squared) / denominator
    x = np.zeros(200)
    x[20:40] = 1
    y = np.zeros_like(x)
    for i in range(len(x)):
        y[i] = a*x[i]
        if i >= 1:
            y[i] -= b*y[i-1]
        if i >= 2:
            y[i] -= a*x[i-2] + c*y[i-2]
    analyzer = Analyzer(ProcessingConfig(bandpass_hz=(low, high), filter_order=1), config.acquisition)
    expected = float(max(y))
    assert analyzer.measure(x)[0] == pytest.approx(expected, rel=1e-12)
    # Independent captures do not inherit the preceding capture's filter state.
    assert analyzer.measure(x)[0] == pytest.approx(expected, rel=1e-12)


def test_histogram_boundaries_are_half_open(config):
    stats = Statistics(config)
    for height in [-0.1, 0, 0.49, 0.5, 0.99, 1, 2]:
        stats.add(0, height)
    assert tuple(stats.counts) == (2, 2)
    assert (stats.underflow, stats.overflow) == (1, 2)


def test_rate_partial_silence_and_boundaries(config):
    stats = Statistics(config)
    stats.add(0.1, 0.5)
    stats.add(0.2, 0.5)
    stats.add(1.0, 0.5)
    assert stats.rate_snapshot(0) == ()
    bins = stats.rate_snapshot(1.5)
    assert [(b.count, b.exposure_s, b.cps, b.provisional) for b in bins] == [
        (2, 1, 2, False), (1, 0.5, 2, True)]
    silent = stats.rate_snapshot(100)
    assert len(silent) <= config.rate_history_bins
    assert all(b.cps == 0 for b in silent)


def test_rate_storage_is_bounded(config):
    stats = Statistics(config)
    for i in range(1000):
        stats.add(float(i), 0.5)
    assert len(stats.rates) == config.rate_history_bins
    assert sum(stats.counts) == 1000


def test_regular_histogram_edges_and_resource_validation():
    assert regular_histogram_edges(0, 1, 4) == (0, 0.25, 0.5, 0.75, 1)
    for minimum, maximum, bins in ((0, 1, 0), (0, 1, 10001), (1, 0, 4),
                                   (0, math.inf, 4), (1e16, 1e16 + 2, 100)):
        with pytest.raises(ValueError):
            regular_histogram_edges(minimum, maximum, bins)
