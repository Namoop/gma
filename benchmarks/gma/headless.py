"""Repeatable software benchmarks; no inference about physical detector capacity."""

import argparse
import ast
from dataclasses import asdict
import json
from pathlib import Path
import platform
import statistics
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

import numpy as np
import scipy
from scipy.signal import butter, sosfilt

from gma.api import AcquisitionConfig, ProcessingConfig, RunConfig, Session
from gma.analysis.pipeline import Analyzer
from gma.analysis.statistics import Statistics
from gma.errors import EndOfStream
from gma.models import DeviceCapture


def median_time(function, repetitions):
    function()  # Warm-up is excluded.
    values = []
    for _ in range(repetitions):
        start = time.perf_counter()
        function()
        values.append(time.perf_counter() - start)
    return statistics.median(values)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--events", type=int, default=1000)
    parser.add_argument("--repeats", type=int, default=5)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args(argv)
    if args.events < 1 or args.repeats < 1:
        parser.error("events and repeats must be positive")
    # Extract this one pure legacy helper without importing GUI code or hardware.
    source = ast.parse((ROOT / "legacy/pulse_height_analyzer_rate_count.py").read_text())
    helper = next(node for node in source.body if isinstance(node, ast.FunctionDef) and node.name == "apply_bandpass_filter")
    namespace = {"np": np, "butter": butter, "sosfilt": sosfilt}
    exec(compile(ast.Module(body=[helper], type_ignores=[]), "legacy_filter", "exec"), namespace)
    legacy = namespace["apply_bandpass_filter"]
    settings = ProcessingConfig(bandpass_hz=(1e6, 10e6), filter_order=2)
    acquisition = AcquisitionConfig()
    analyzer = Analyzer(settings, acquisition)
    samples = np.zeros(500)
    samples[240:260] = 0.5
    legacy_height = float(np.max(legacy(samples, 100e6, 1e6, 10e6, 2)))
    new_height = analyzer.measure(samples)[0]
    np.testing.assert_allclose(new_height, legacy_height, rtol=1e-12, atol=1e-12)
    legacy_filter_s = median_time(lambda: legacy(samples, 100e6, 1e6, 10e6, 2), args.repeats)
    new_measure_s = median_time(lambda: analyzer.measure(samples), args.repeats)
    heights = np.random.default_rng(42).uniform(0, 1, args.events)
    edges = tuple(np.linspace(0, 1, 101))
    config = RunConfig(histogram_edges_v=edges)
    stats = Statistics(config)
    for i, height in enumerate(heights):
        stats.add(i / 1000, float(height))
    np.testing.assert_array_equal(stats.counts, np.histogram(heights, bins=edges)[0])
    histogram_s = median_time(lambda: np.histogram(heights, bins=edges), args.repeats)
    counts_snapshot_s = median_time(lambda: tuple(map(int, stats.counts)), args.repeats)

    class Device:
        def __init__(self):
            self.remaining = args.events

        def configure(self, requested):
            return requested

        def capture(self, cancel, timeout_s):
            if not self.remaining:
                raise EndOfStream()
            self.remaining -= 1
            return DeviceCapture(samples.copy(), time.monotonic())

        def close(self):
            pass

    with tempfile.TemporaryDirectory(prefix="gma-benchmark-") as temporary:
        session = Session(config, Device(), Path(temporary) / "run.sqlite")
        started = time.perf_counter()
        session.start().result(5)
        status = session.wait(60)
        pipeline_s = time.perf_counter() - started
        if status.errors or status.committed != args.events:
            raise RuntimeError(f"benchmark failed accounting: {status}")
    result = {
        "kind": "synthetic_software_only",
        "environment": {"python": sys.version, "platform": platform.platform(),
                        "numpy": np.__version__, "scipy": scipy.__version__},
        "events": args.events, "repetitions": args.repeats, "warmup_excluded": True,
        "filter": {"legacy_design_and_filter_s": legacy_filter_s,
                   "new_cached_filter_and_measurement_s": new_measure_s,
                   "peak_difference_v": abs(legacy_height - new_height)},
        "histogram": {"legacy_full_history_computation_s": histogram_s,
                      "precomputed_counts_snapshot_s": counts_snapshot_s,
                      "note": "Snapshot timing excludes incremental accumulation and rendering."},
        "pipeline": {"elapsed_s": pipeline_s, "committed_records_per_s": args.events / pipeline_s,
                     "status": asdict(status), "filter_enabled": False,
                     "durability": "per-capture SQLite FULL synchronous commit"},
    }
    text = json.dumps(result, indent=2)
    if args.output:
        args.output.write_text(text + "\n", encoding="utf-8")
    print(text)


if __name__ == "__main__":
    main()
