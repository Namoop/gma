"""Read-only, bounded-page access to recordings, including incomplete runs."""

from contextlib import closing
from dataclasses import dataclass
import json
from pathlib import Path

import numpy as np

from gma.analysis.pipeline import waveform_preview
from gma.analysis.statistics import Statistics
from gma.config import config_from_dict
from gma.models import Event, RunConfig, RunState, SessionStatus, Snapshot, integer
from gma.storage.csv import export_csv
from gma.storage.run_store import open_readonly


@dataclass(frozen=True)
class RecordingSummary:
    run_id: str
    state: str
    schema_version: int
    software_version: str
    requested: dict
    effective: dict
    device_identity: dict | None
    started_utc: str
    elapsed_time_s: float | None
    errors: tuple[str, ...]
    diagnostics: dict
    committed: int
    accepted: int
    rejected: int


class Recording:
    """No persistent connection or write methods. Every read closes its connection.

    A summary is a transactionally consistent committed snapshot, including during
    acquisition. A running state on a file left by a terminated process means
    incomplete; opening it never changes it to completed.
    """

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.summary()  # Validate format immediately, without modifying the file.

    def summary(self) -> RecordingSummary:
        with closing(open_readonly(self.path)) as connection, connection:
            connection.execute("BEGIN")
            return self._summary(connection)

    @staticmethod
    def _summary(connection):
        row = connection.execute("SELECT * FROM run").fetchone()
        if row is None:
            raise ValueError("recording has no run metadata")
        columns = [item[1] for item in connection.execute("PRAGMA table_info(run)")]
        meta = dict(zip(columns, row))
        if meta["schema_version"] != 1:
            raise ValueError(f"unsupported recording schema {meta['schema_version']}")
        committed, accepted = connection.execute("SELECT COUNT(*),COUNT(pulse_height_v) FROM events").fetchone()
        device = None
        if connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='device_info'").fetchone():
            identity = connection.execute("SELECT identity_json FROM device_info").fetchone()
            if identity:
                device = json.loads(identity[0])
        return RecordingSummary(meta["run_id"], meta["state"], 1, meta["software_version"],
                                json.loads(meta["requested_json"]), json.loads(meta["effective_json"]),
                                device, meta["started_utc"], meta["elapsed_time_s"],
                                tuple(json.loads(meta["errors_json"])),
                                json.loads(meta["diagnostics_json"]), committed, accepted, committed - accepted)

    def snapshot(self, view_config: RunConfig | None = None) -> Snapshot:
        """Rebuild a bounded display snapshot in one read transaction.

        This explicit offline operation is O(record count) and belongs on a
        client's background worker, never a periodic GUI redraw callback.
        """
        with closing(open_readonly(self.path)) as connection, connection:
            connection.execute("BEGIN")
            summary = self._summary(connection)
            config = view_config or config_from_dict(summary.requested)
            stats = Statistics(config)
            for elapsed, height in connection.execute(
                    "SELECT elapsed_time_s,pulse_height_v FROM events ORDER BY sequence"):
                if height is not None:
                    stats.add(elapsed, height)
            elapsed = summary.elapsed_time_s
            latest = connection.execute("SELECT samples_f64 FROM events ORDER BY sequence DESC LIMIT 1").fetchone()
            preview, indices = (), ()
            if latest and latest[0] is not None:
                preview, indices = waveform_preview(np.frombuffer(latest[0], dtype="<f8"), config.preview_samples)
            diagnostic = summary.diagnostics
            status = SessionStatus(summary.run_id, RunState(summary.state),
                                   diagnostic.get("received", summary.committed),
                                   diagnostic.get("processed", summary.committed), summary.committed,
                                   summary.accepted, summary.rejected, diagnostic.get("pending_recovery", 0),
                                   diagnostic.get("queue_high_water", 0), summary.errors)
            return Snapshot(status, elapsed, config.histogram_edges_v, tuple(map(int, stats.counts)),
                            stats.underflow, stats.overflow,
                            () if elapsed is None else stats.rate_snapshot(elapsed), preview, indices,
                            1 / summary.effective["sample_rate_hz"], summary.effective["buffer_samples"])

    def events(self, *, after_sequence: int = 0, limit: int = 1000) -> tuple[Event, ...]:
        integer(after_sequence, "after_sequence", 0)
        integer(limit, "limit")
        if limit > 10000:
            raise ValueError("page size must not exceed 10000 events")
        with closing(open_readonly(self.path)) as connection:
            rows = connection.execute("""SELECT sequence,elapsed_time_s,host_received_utc,
                timestamp_source,pulse_height_v,quality_flags FROM events
                WHERE sequence>? ORDER BY sequence LIMIT ?""", (after_sequence, limit)).fetchall()
        return tuple(Event(*row[:5], tuple(json.loads(row[5]))) for row in rows)

    def waveform(self, sequence: int) -> np.ndarray | None:
        integer(sequence, "sequence")
        with closing(open_readonly(self.path)) as connection:
            row = connection.execute("SELECT samples_f64 FROM events WHERE sequence=?", (sequence,)).fetchone()
        if row is None:
            raise KeyError(f"no capture with sequence {sequence}")
        return None if row[0] is None else np.frombuffer(row[0], dtype="<f8").copy()

    def export_csv(self, destination: str | Path) -> int:
        return export_csv(self.path, destination)


def open_recording(path: str | Path) -> Recording:
    return Recording(path)
