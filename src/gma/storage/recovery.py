"""Idempotent retry of bounded pending records into their original recording."""

from contextlib import closing
import json
from pathlib import Path
import sqlite3

from gma.analysis.pipeline import Analyzer
from gma.models import Event


def recover_records(path, run_id, pending, config, effective):
    analyzer = Analyzer(config.processing, effective)
    records = []
    for capture in pending:
        if capture.samples.shape != (effective.buffer_samples,) or not capture.host_received_utc:
            raise ValueError("invalid device-contract captures require manual recovery")
        height, flags = analyzer.measure(capture.samples)
        event = Event(capture.sequence, capture.elapsed_time_s, capture.host_received_utc,
                      capture.timestamp_source, height, flags)
        blob = capture.samples.astype("<f8", copy=False).tobytes() if config.retain_waveforms else None
        records.append((event.sequence, event.elapsed_time_s, event.host_received_utc,
                        event.timestamp_source, event.pulse_height_v, json.dumps(flags), blob))
    uri = Path(path).resolve().as_uri() + "?mode=rw"
    with closing(sqlite3.connect(uri, uri=True)) as connection, connection:
        connection.execute("PRAGMA synchronous=FULL")
        connection.execute("BEGIN IMMEDIATE")
        metadata = connection.execute("SELECT run_id,schema_version,state FROM run").fetchone()
        if metadata is None or metadata[0] != run_id or metadata[1] != 1 or metadata[2] == "completed":
            raise ValueError("recovery destination is not this incomplete run")
        for record in records:
            existing = connection.execute("SELECT * FROM events WHERE sequence=?", (record[0],)).fetchone()
            if existing is None:
                connection.execute("INSERT INTO events VALUES (?,?,?,?,?,?,?)", record)
            elif existing != record:
                raise ValueError(f"conflicting committed capture {record[0]}")
        # Returning from this function means the transaction committed. No
        # in-memory pending record is retired before that acknowledgement.
