"""CSV analysis with preserved source bytes and explicitly known exposure."""

from dataclasses import dataclass
import csv
import hashlib
import io
import os
from pathlib import Path
import tempfile

from gma.analysis.aggregation import Aggregate
from gma.models import RunConfig, RunState, SessionStatus, Snapshot, positive
from gma.storage.csv import ImportedEvent, parse_csv


@dataclass(frozen=True)
class CsvDataset:
    source_path: Path
    sha256: str
    events: tuple[ImportedEvent, ...]
    has_elapsed_times: bool
    _source_bytes: bytes

    def snapshot(self, config: RunConfig | None = None, *, duration_s: float | None = None) -> Snapshot:
        """CSV event times alone do not establish the observation's end time.

        Rate bins require both per-event timestamps and a caller-supplied total
        duration. Height-only files never receive invented event times.
        """
        config = config or RunConfig()
        timed = self.has_elapsed_times
        if duration_s is not None:
            positive(duration_s, "duration_s")
            if not timed:
                raise ValueError("rate analysis requires per-event elapsed timestamps")
            if self.events and self.events[-1].elapsed_time_s is not None and self.events[-1].elapsed_time_s > duration_s:
                raise ValueError("observation duration ends before the last event")
        aggregate = Aggregate(config)
        for start in range(0, len(self.events), 4096):
            chunk = self.events[start:start + 4096]
            aggregate.add_events(chunk, start + len(chunk), timed=duration_s is not None)
        stats, accepted = aggregate.stats, aggregate.accepted
        status = SessionStatus(f"csv:{self.sha256}", RunState.COMPLETED, len(self.events),
                               len(self.events), len(self.events), accepted,
                               len(self.events) - accepted, 0, 0, ())
        return Snapshot(status, duration_s, config.histogram_edges_v, tuple(map(int, stats.counts)),
                        stats.underflow, stats.overflow,
                        () if duration_s is None else stats.rate_snapshot(duration_s),
                        (), (), None, None, "csv_import")

    def export_csv(self, destination: str | Path, *, cancel=None) -> int:
        """Export the exact validated source, preserving timestamps and provenance."""
        destination = Path(destination)
        if destination.resolve() == self.source_path.resolve():
            raise ValueError("choose a destination different from the source CSV")
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(dir=destination.parent, delete=False) as handle:
                temporary = Path(handle.name)
                for offset in range(0, len(self._source_bytes), 1024 * 1024):
                    if cancel is not None:
                        cancel.check()
                    handle.write(self._source_bytes[offset:offset+1024*1024])
                handle.flush()
                os.fsync(handle.fileno())
            if cancel is not None:
                cancel.check()
            os.replace(temporary, destination)
            temporary = None
            return len(self.events)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)


def open_csv(path: str | Path, *, max_bytes: int = 50 * 1024 * 1024) -> CsvDataset:
    from gma.models import integer
    integer(max_bytes, "max_bytes")
    path = Path(path)
    with path.open("rb") as handle:
        source = handle.read(max_bytes + 1)
    if len(source) > max_bytes:
        raise ValueError(f"CSV exceeds the {max_bytes}-byte analysis input limit")
    text = source.decode("utf-8-sig")
    events = parse_csv(text)
    header = next(csv.reader(io.StringIO(text)))
    return CsvDataset(path, hashlib.sha256(source).hexdigest(), events,
                      "elapsed_time_s" in header, source)
