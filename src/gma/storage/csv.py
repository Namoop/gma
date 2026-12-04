"""Atomic CSV export and strict schema-aware import; no GUI or hardware access."""

import csv
from dataclasses import dataclass
import json
import io
import math
import os
from pathlib import Path
import tempfile

from gma.storage.run_store import open_readonly
from gma.models import integer


COLUMNS = ("schema_version", "run_id", "sequence", "elapsed_time_s",
           "host_received_utc", "timestamp_source", "pulse_height_V", "quality_flags")


def export_csv(recording: str | Path, destination: str | Path, *, cancel=None,
               watermark: int | None = None, expected_run_id: str | None = None,
               after_sequence: int = 0) -> int:
    recording, destination = Path(recording), Path(destination)
    integer(after_sequence, 'after_sequence', 0)
    if watermark is not None:
        integer(watermark, 'watermark', 0)
        if after_sequence > watermark:
            raise ValueError('invalid export sequence range')
    if recording.resolve() == destination.resolve():
        raise ValueError("export destination cannot be the recording")
    temporary = None
    try:
        with open_readonly(recording) as connection:
            connection.execute("BEGIN")  # Consistent snapshot during a live run.
            run_id, version = connection.execute("SELECT run_id,schema_version FROM run").fetchone()
            if version != 1:
                raise ValueError(f"unsupported recording schema {version}")
            if expected_run_id is not None and run_id != expected_run_id:
                raise ValueError("recording identity changed")
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", newline="",
                                             dir=destination.parent, delete=False) as handle:
                temporary = Path(handle.name)
                writer = csv.writer(handle)
                writer.writerow(COLUMNS)
                count = 0
                for row in connection.execute("""SELECT sequence,elapsed_time_s,host_received_utc,
                    timestamp_source,pulse_height_v,quality_flags FROM events
                    WHERE sequence>? AND (? IS NULL OR sequence<=?) ORDER BY sequence""",
                    (after_sequence, watermark, watermark)):
                    if cancel is not None:
                        cancel.check()
                    writer.writerow((1, run_id, *row))
                    count += 1
                handle.flush()
                os.fsync(handle.fileno())
        if cancel is not None:
            cancel.check()
        os.replace(temporary, destination)
        temporary = None
        return count
    finally:
        # sqlite's context manager commits/rolls back, but does not close.
        if "connection" in locals():
            connection.close()
        if temporary is not None:
            temporary.unlink(missing_ok=True)


@dataclass(frozen=True)
class ImportedEvent:
    elapsed_time_s: float | None
    pulse_height_v: float | None
    quality_flags: tuple[str, ...] = ()
    accepted: bool = True
    sequence: int | None = None
    host_received_utc: str | None = None
    timestamp_source: str | None = None


def import_csv(path: str | Path) -> tuple[ImportedEvent, ...]:
    """Import exact supported headers. Never infer columns from their values.

    Height-only files remain untimed. Legacy timestamp columns are preserved in
    the source file; this summary import uses only explicitly declared elapsed
    time. This function does not insert imported events into a live session.
    """
    return parse_csv(Path(path).read_text(encoding="utf-8-sig"))


def parse_csv(text: str) -> tuple[ImportedEvent, ...]:
    try:
        return _parse_csv(text)
    except csv.Error as error:
        raise ValueError(f"malformed CSV: {error}") from error


def _parse_csv(text: str) -> tuple[ImportedEvent, ...]:
    supported = {
        ("pulse_height_V",): (None, 0),
        ("elapsed_time_s",): (0, None),
        ("elapsed_time_s", "pulse_height_V"): (0, 1),
        ("timestamp", "elapsed_time_s"): (1, None),
        ("timestamp", "elapsed_time_s", "pulse_height_V"): (1, 2),
        COLUMNS: (3, 6),
    }
    events = []
    with io.StringIO(text, newline="") as handle:
        reader = csv.reader(handle, strict=True)
        header = tuple(next(reader, ()))
        if header not in supported:
            raise ValueError(f"unsupported CSV header: {header}")
        time_col, height_col = supported[header]
        previous_time = 0.0
        previous_sequence = 0
        run_id = None
        for line, row in enumerate(reader, start=2):
            try:
                if len(row) != len(header):
                    raise ValueError("row width differs from header (possible mixed schema)")
                if height_col is not None and row[height_col] == "" and header != COLUMNS:
                    raise ValueError("legacy pulse height must not be empty")
                elapsed = None if time_col is None else float(row[time_col])
                height = None if height_col is None or row[height_col] == "" else float(row[height_col])
                flags = ()
                if elapsed is not None:
                    if not math.isfinite(elapsed) or elapsed < previous_time:
                        raise ValueError("elapsed times must be finite, nonnegative and ordered")
                    previous_time = elapsed
                if height is not None and not math.isfinite(height):
                    raise ValueError("pulse height must be finite")
                if header == COLUMNS:
                    if row[0] != "1":
                        raise ValueError("unsupported CSV schema version")
                    sequence = int(row[2])
                    if sequence <= previous_sequence:
                        raise ValueError("sequences must increase strictly")
                    previous_sequence = sequence
                    if not row[1] or (run_id is not None and row[1] != run_id):
                        raise ValueError("CSV must contain one nonempty run identity")
                    run_id = row[1]
                    parsed = json.loads(row[7])
                    if not isinstance(parsed, list) or not all(isinstance(x, str) for x in parsed):
                        raise ValueError("quality_flags must be a JSON string array")
                    flags = tuple(parsed)
                utc = row[4] if header == COLUMNS else row[0] if header[0] == "timestamp" else None
                events.append(ImportedEvent(elapsed, height, flags, header != COLUMNS or height is not None,
                                            int(row[2]) if header == COLUMNS else None,
                                            utc, row[5] if header == COLUMNS else None))
            except (ValueError, TypeError) as error:
                raise ValueError(f"CSV line {line}: {error}") from error
    return tuple(events)
