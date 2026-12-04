"""Validated configuration and immutable public records. All times are seconds."""

from dataclasses import dataclass, field
from enum import StrEnum
import math

import numpy as np


def positive(value: float, name: str) -> None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
        raise ValueError(f"{name} must be finite and positive")


def integer(value: int, name: str, minimum: int = 1) -> None:
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise ValueError(f"{name} must be an integer >= {minimum}")


def regular_histogram_edges(minimum_v: float, maximum_v: float, bins: int) -> tuple[float, ...]:
    integer(bins, "histogram bins")
    if bins > 10000:
        raise ValueError("histogram supports at most 10000 bins")
    if not math.isfinite(minimum_v) or not math.isfinite(maximum_v) or maximum_v <= minimum_v:
        raise ValueError("histogram maximum must exceed finite minimum")
    if not math.isfinite(maximum_v - minimum_v):
        raise ValueError("histogram span exceeds floating-point range")
    edges = tuple(float(value) for value in np.linspace(minimum_v, maximum_v, bins + 1))
    if any(a >= b for a, b in zip(edges, edges[1:])):
        raise ValueError("histogram bins are narrower than floating-point resolution")
    return edges


@dataclass(frozen=True)
class AcquisitionConfig:
    channel: int = 0
    sample_rate_hz: float = 100_000_000.0
    buffer_samples: int = 500
    range_v: float = 5.0
    offset_v: float = 0.0
    trigger_level_v: float = 0.1
    trigger_slope: str = "rise"
    capture_timeout_s: float = 0.25

    def __post_init__(self):
        integer(self.channel, "channel", 0)
        integer(self.buffer_samples, "buffer_samples", 2)
        positive(self.sample_rate_hz, "sample_rate_hz")
        positive(self.range_v, "range_v")
        positive(self.capture_timeout_s, "capture_timeout_s")
        if not all(map(math.isfinite, (self.offset_v, self.trigger_level_v))):
            raise ValueError("offset and trigger level must be finite")
        if self.trigger_slope not in ("rise", "fall"):
            raise ValueError("trigger_slope must be rise or fall")


@dataclass(frozen=True)
class ProcessingConfig:
    height_mode: str = "maximum"
    polarity: int = 1
    baseline_samples: int = 32
    bandpass_hz: tuple[float, float] | None = None
    filter_order: int = 2

    def __post_init__(self):
        if self.height_mode not in ("maximum", "baseline"):
            raise ValueError("height_mode must be maximum or baseline")
        if self.polarity not in (-1, 1) or isinstance(self.polarity, bool):
            raise ValueError("polarity must be -1 or 1")
        integer(self.baseline_samples, "baseline_samples")
        integer(self.filter_order, "filter_order")
        if self.bandpass_hz is not None:
            object.__setattr__(self, "bandpass_hz", tuple(self.bandpass_hz))
            if len(self.bandpass_hz) != 2:
                raise ValueError("bandpass_hz needs two cutoffs")
            low, high = self.bandpass_hz
            if not (math.isfinite(low) and math.isfinite(high) and 0 < low < high):
                raise ValueError("bandpass cutoffs must satisfy 0 < low < high")


@dataclass(frozen=True)
class RunConfig:
    acquisition: AcquisitionConfig = field(default_factory=AcquisitionConfig)
    processing: ProcessingConfig = field(default_factory=ProcessingConfig)
    histogram_edges_v: tuple[float, ...] = tuple(index / 100 for index in range(101))
    rate_bin_s: float = 1.0
    rate_history_bins: int = 120
    preview_samples: int = 500
    queue_captures: int = 32
    queue_bytes: int = 8_000_000
    delivery_timeout_s: float = 1.0
    retain_waveforms: bool = True

    def __post_init__(self):
        edges = tuple(self.histogram_edges_v)
        object.__setattr__(self, "histogram_edges_v", edges)
        if len(edges) < 2 or not all(map(math.isfinite, edges)):
            raise ValueError("histogram needs at least two finite edges")
        if len(edges) > 10001:
            raise ValueError("histogram supports at most 10000 bins")
        if any(a >= b for a, b in zip(edges, edges[1:])):
            raise ValueError("histogram edges must increase strictly")
        positive(self.rate_bin_s, "rate_bin_s")
        positive(self.delivery_timeout_s, "delivery_timeout_s")
        for name in ("rate_history_bins", "preview_samples", "queue_captures", "queue_bytes"):
            integer(getattr(self, name), name)
        if type(self.retain_waveforms) is not bool:
            raise ValueError("retain_waveforms must be a boolean")
        if self.queue_bytes < self.acquisition.buffer_samples * 8:
            raise ValueError("queue_bytes cannot hold a single float64 capture")
        if self.processing.height_mode == "baseline" and self.processing.baseline_samples >= self.acquisition.buffer_samples:
            raise ValueError("baseline window must leave samples for pulse measurement")
        self.validate_effective(self.acquisition)

    def validate_effective(self, effective: AcquisitionConfig) -> None:
        if self.processing.bandpass_hz and self.processing.bandpass_hz[1] >= effective.sample_rate_hz / 2:
            raise ValueError("upper cutoff must be below effective Nyquist frequency")
        if self.processing.height_mode == "baseline" and self.processing.baseline_samples >= effective.buffer_samples:
            raise ValueError("effective buffer is too short for the baseline window")
        if effective.buffer_samples * 8 > self.queue_bytes:
            raise ValueError("effective capture exceeds queue memory budget")


def samples_for_duration(sample_rate_hz, duration_s):
    """Nearest whole sample count, with positive half-sample ties rounded up."""
    positive(sample_rate_hz, 'sample_rate_hz')
    positive(duration_s, 'duration_s')
    value = sample_rate_hz*duration_s
    if not math.isfinite(value):
        raise ValueError('time base exceeds the supported sample count')
    count = math.floor(value+.5)
    integer(count, 'buffer_samples', 2)
    return count


@dataclass(frozen=True)
class DeviceCapture:
    samples: np.ndarray
    received_monotonic_s: float
    # Host receipt only. Simulator truth must never be substituted here.
    timestamp_source: str = "host_receipt"


class RunState(StrEnum):
    CREATED = "created"
    STARTING = "starting"
    RUNNING = "running"
    STOPPING = "stopping"
    COMPLETED = "completed"
    FAILED = "failed"


@dataclass(frozen=True)
class Event:
    sequence: int
    elapsed_time_s: float
    host_received_utc: str
    timestamp_source: str
    pulse_height_v: float | None
    quality_flags: tuple[str, ...]


@dataclass(frozen=True)
class SessionStatus:
    run_id: str
    state: RunState
    received: int
    processed: int
    committed: int
    accepted: int
    rejected: int
    pending_recovery: int
    queue_high_water: int
    errors: tuple[str, ...]


@dataclass(frozen=True)
class RateBin:
    start_s: float
    exposure_s: float
    count: int
    cps: float
    provisional: bool


@dataclass(frozen=True)
class Snapshot:
    status: SessionStatus
    elapsed_time_s: float | None
    histogram_edges_v: tuple[float, ...]
    histogram_counts: tuple[int, ...]
    underflow: int
    overflow: int
    rate_bins: tuple[RateBin, ...]
    waveform_v: tuple[float, ...]
    waveform_sample_indices: tuple[int, ...]
    sample_interval_s: float | None
    waveform_samples: int | None = None
    source_kind: str = "recording"
