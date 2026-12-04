# Headless engine benchmarks

Run from the repository root. These tools do not import Tk or Matplotlib.
Results include raw repetitions, wall/CPU durations and source-module hashes.
Original measurement inputs are read-only. Run benchmarks separately from tests
for less noisy timing. Local Unix-socket access is required for acquisition.

## Offline analysis

```bash
PYTHONPATH=src python3 -B benchmarks/gma/offline.py \
  legacy/rate_count/analysis/corrected_sessions/D_2026-11-12.csv \
  --duration 2090.02 --generate-rows 1000 100000 --repeats 11 \
  --output benchmarks/results/headless/offline_full.json
```

Duration is explicit; the example uses the previously documented last-event
approximation, not a measured stop time. Omit it for histogram-only analysis.
Generated CSVs are seeded temporary scaling fixtures and are removed after use.
The report records their row count, seed and hash. Workspace tracing is separate
from timing and excludes already-retained source/event memory.

## Acquisition and polling

```bash
PYTHONPATH=src python3 -B benchmarks/gma/acquisition.py \
  --rates 0 25 8500 --poll-ms 1 0.5 0.2 --seconds 2 --repeats 3 \
  --output benchmarks/results/headless/polling.json

PYTHONPATH=src python3 -B benchmarks/gma/acquisition.py \
  --rates 25 8500 --poll-ms 1 --seconds 2 --repeats 3 --mode workflow \
  --output benchmarks/results/headless/workflow.json
```

Each case owns a fresh emulator process/socket. There is no native fallback and
no connection to your running bench. Legacy polling is fixed at 1 ms; the sweep
applies to the rebuild. Order alternates across repetitions. Capture mode uses
the actual legacy wrapper and rebuilt adapter, without plots/storage. Workflow
mode adds legacy-shaped buffered CSV or the rebuilt headless Session with
SQLite FULL commits; their durability guarantees differ.

Ready-to-return delay uses emulator monotonic truth and includes service/IPC
scheduling. Counts distinguish source outcomes, SDK frames, received captures
and committed records where observable. Source truth includes setup/cleanup;
its interval is wider than the capture timer. Latency samples retain only the
last 10,000 calls. These are software benchmarks, not physical dead time.

Optional `--scenario FILE` starts a validated scenario on each owned service.
Disconnect scenarios may deliberately produce failed captures and a nonzero
benchmark exit; partial results are retained. Use long enough scenarios to
allow configuration before their first pulse. The source rate argument is
superseded by an explicitly scripted pulse list.

## Recording filesystem

```bash
PYTHONPATH=src python3 -B benchmarks/gma/storage.py \
  --directory /path/on/recording/volume --events 1000 --repeats 3 \
  --samples 500 4096 --output benchmarks/results/headless/storage.json
```

The chosen directory holds temporary databases, removed after each case. The
report records the mount and retains append-latency samples. Input bounds limit
sample arrays; no existing recording is opened. Current WAL/FULL per-capture
commits are tested with raw waveforms retained and omitted. Temporary/tmpfs
results do not establish disk performance. This tool does not change commit
policy or simulate power-failure guarantees.

See [implementation results](../../agent/reviews/HEADLESS_IMPLEMENTATION_REPORT.md).

Legacy comparisons require the optional local `legacy/` archive. Its original
Git history and measurement data are intentionally outside the modern repository.
