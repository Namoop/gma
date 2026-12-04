"""SQLite schema v1. Every capture record is committed before acknowledgement."""

from dataclasses import asdict
import json
from pathlib import Path
import sqlite3

import numpy as np

from gma import __version__
from gma.models import AcquisitionConfig, Event, RunConfig


def open_readonly(path: str | Path) -> sqlite3.Connection:
    return sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True)


class RunStore:
    """One connection, confined to the processing thread.

    A recording is a new file, never an append to an unrelated run. Existing
    destinations are rejected before SQLite opens them. FULL synchronous commits
    use SQLite's durability guarantees; filesystem/hardware faults remain outside
    the application's control. Unacknowledged in-memory captures are not durable.
    """

    def __init__(self, path: Path, run_id: str, config: RunConfig,
                 effective: AcquisitionConfig, started_utc: str):
        self.path = Path(path)
        # Exclusive creation prevents an existence-check/open race.
        with self.path.open("xb"):
            pass
        self.connection = sqlite3.connect(self.path)
        try:
            if self.connection.execute("PRAGMA journal_mode=WAL").fetchone()[0] != "wal":
                raise RuntimeError("recording filesystem does not support SQLite WAL")
            self.connection.executescript("""
                PRAGMA synchronous=FULL;
                PRAGMA user_version=1;
                CREATE TABLE run (
                    run_id TEXT PRIMARY KEY, schema_version INTEGER NOT NULL,
                    software_version TEXT NOT NULL, requested_json TEXT NOT NULL,
                    effective_json TEXT NOT NULL, started_utc TEXT NOT NULL,
                    state TEXT NOT NULL, elapsed_time_s REAL,
                    errors_json TEXT NOT NULL, diagnostics_json TEXT NOT NULL
                );
                CREATE TABLE events (
                    sequence INTEGER PRIMARY KEY, elapsed_time_s REAL NOT NULL,
                    host_received_utc TEXT NOT NULL, timestamp_source TEXT NOT NULL,
                    pulse_height_v REAL, quality_flags TEXT NOT NULL,
                    samples_f64 BLOB
                );
                CREATE TABLE device_info (identity_json TEXT NOT NULL);
            """)
            with self.connection:
                self.connection.execute(
                    "INSERT INTO run VALUES (?,1,?,?,?,?, 'running',NULL,'[]','{}')",
                    (run_id, __version__, json.dumps(asdict(config)),
                     json.dumps(asdict(effective)), started_utc))
        except BaseException:
            self.connection.close()
            raise

    def append(self, event: Event, samples: np.ndarray | None) -> None:
        blob = None if samples is None else samples.astype("<f8", copy=False).tobytes()
        with self.connection:
            self.connection.execute("INSERT INTO events VALUES (?,?,?,?,?,?,?)", (
                event.sequence, event.elapsed_time_s, event.host_received_utc,
                event.timestamp_source, event.pulse_height_v,
                json.dumps(event.quality_flags), blob))

    def set_device_identity(self, identity: dict | None) -> None:
        with self.connection:
            self.connection.execute("INSERT INTO device_info VALUES (?)", (json.dumps(identity),))

    def close(self) -> None:
        self.connection.close()
