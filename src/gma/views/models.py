from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

from gma.models import AcquisitionConfig, RunConfig, Snapshot, integer, positive


class SourceKind(StrEnum):
    LIVE = "live"
    RECORDING = "recording"
    CSV = "csv"


@dataclass(frozen=True)
class SourceRef:
    source_id: str
    kind: SourceKind


@dataclass(frozen=True)
class SourceDescriptor:
    source: SourceRef
    name: str
    path: Path
    run_id: str | None
    config: RunConfig
    effective: AcquisitionConfig | None
    duration_s: float | None
    has_timing: bool
    has_waveforms: bool
    rows: int
    software_version: str | None
    backend_label: str = ""


@dataclass(frozen=True)
class ViewSpec:
    kind: str = "waveform"
    histogram_edges_v: tuple[float, ...] = RunConfig().histogram_edges_v
    rate_bin_s: float = 1.0
    rate_history_bins: int = 120
    preview_points: int = 2048
    sequence: int | None = None
    trace_count: int = 1
    after_sequence: int = 0

    def __post_init__(self):
        if self.kind not in ("waveform", "histogram", "rate"):
            raise ValueError("unknown view kind")
        object.__setattr__(self, "histogram_edges_v", tuple(self.histogram_edges_v))
        RunConfig(histogram_edges_v=self.histogram_edges_v, rate_bin_s=self.rate_bin_s)
        if self.rate_bin_s < 1e-9:
            raise ValueError("display rate intervals must be at least 1 ns")
        integer(self.rate_history_bins, "rate_history_bins")
        if self.rate_history_bins > 10000:
            raise ValueError("rate history supports at most 10000 bins")
        integer(self.preview_points, "preview_points", 4)
        if self.preview_points > 8192:
            raise ValueError("preview supports at most 8192 points")
        if self.sequence is not None:
            integer(self.sequence, "sequence")
        integer(self.trace_count, 'trace_count')
        if self.trace_count > 16:
            raise ValueError('waveform overlays support at most 16 traces')
        if self.preview_points < 4*self.trace_count:
            raise ValueError('preview budget must allow four points per trace')
        integer(self.after_sequence, 'after_sequence', 0)


@dataclass(frozen=True)
class RequestToken:
    source_id: str
    kind: str
    generation: int = 0
    revision: int = 0
    request_id: int = 0


@dataclass(frozen=True)
class WaveformPreview:
    sequence: int
    raw_v: tuple[float, ...]
    raw_indices: tuple[int, ...]
    processed_v: tuple[float, ...]
    processed_indices: tuple[int, ...]
    sample_interval_s: float
    original_samples: int
    quality_flags: tuple[str, ...]
    persisted: bool


@dataclass(frozen=True)
class ViewSnapshot:
    token: RequestToken
    watermark: int
    snapshot: Snapshot
    waveform: WaveformPreview | None = None
    waveforms: tuple[WaveformPreview, ...] = ()


@dataclass(frozen=True)
class EventRow:
    row_number: int
    sequence: int | None
    elapsed_time_s: float | None
    host_received_utc: str | None
    pulse_height_v: float | None
    quality_flags: tuple[str, ...]
    has_waveform: bool


@dataclass(frozen=True)
class PageCursor:
    source_id: str
    offset: int
    watermark: int


@dataclass(frozen=True)
class EventPage:
    token: RequestToken
    rows: tuple[EventRow, ...]
    next_cursor: PageCursor
    total_rows: int
    finished: bool


@dataclass(frozen=True)
class ExportResult:
    source: SourceRef
    destination: Path
    rows: int
    watermark: int
