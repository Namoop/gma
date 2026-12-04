# GMA

GMA is a pulse-height acquisition, analysis, and recording toolkit for Digilent WaveForms instruments. It provides a headless Python API, transactional SQLite storage, atomic CSV export and strict CSV import, a command-line interface (`gma`), an optional Qt desktop application (PySide6 and PyQtGraph), and a standalone virtual hardware emulator (`gma_emulator`).

## Quick Setup

Requires **Python 3.11 or later**. Hardware acquisition uses the Digilent WaveForms SDK (`dwf`); the headless tools, desktop GUI with the emulator, and test suites work without physical hardware.

### 1. Create and activate a virtual environment

```bash
python3 -m venv .venv
source .venv/bin/activate
```

On Windows PowerShell, activate with:

```powershell
.venv\Scripts\Activate.ps1
```

### 2. Install dependencies

Choose either the headless installation or the full desktop installation (pinned GUI dependencies are stored in [gui-constraints.txt](gui-constraints.txt)):

```bash
# Headless core and test runner (NumPy, SciPy, pytest)
python -m pip install -e '.[test]'

# Full desktop GUI, emulator plotting, and GUI test dependencies
python -m pip install -c gui-constraints.txt -e '.[gui,test,gui-test]'
```

> [!NOTE]
> The emulator's interactive equipment window (`gma gui --emulator` and `python -m gma_emulator`) also requires Python's standard-library `tkinter` package on your system.

## Basic Usage

### Run the offline demo (no hardware required)

Record three deterministic synthetic captures (`0.2`, `0.7`, and `0.8` V at `0.1`, `0.2`, and `1.0` s on a virtual clock ending at `3.0` s), inspect the resulting SQLite recording, and export events to CSV:

```bash
gma demo /tmp/gma-demo.sqlite --export /tmp/gma-demo.csv
gma inspect /tmp/gma-demo.sqlite
gma export /tmp/gma-demo.sqlite /tmp/gma-copy.csv
```

Always pass an unused file path when creating a recording: existing SQLite recordings are never overwritten.

### Launch the desktop GUI

```bash
# Launch the Qt GUI for hardware acquisition and offline file review
gma gui

# Launch both the Qt analysis GUI and the virtual equipment/scope bench (Linux/macOS)
gma gui --emulator
```

### Acquire from WaveForms hardware

```bash
# List connected WaveForms devices without opening them
gma devices

# Generate an editable default configuration file
gma config > /tmp/gma-settings.json

# Record for 10 seconds to a new SQLite file
gma record /tmp/gma-run.sqlite --config /tmp/gma-settings.json --seconds 10
```

From a source checkout with dependencies installed, you can also invoke the module directly via `PYTHONPATH=src python3 -m gma ...`.

---

## Desktop GUI

The Qt workspace (`gma gui`) runs acquisition, analysis, and storage off the UI thread while keeping controls responsive:

- **Workspace tabs**: **Waveform** (overlays 1–16 recent raw/processed captures, 5 by default), **Histogram** (with latest-pulse preview), **Rate** (numeric CPS/CPM readout and history), and **Events** (paged event table with per-event retained waveform inspection).
- **Concurrent acquisition and review**: Open existing SQLite recordings or import supported CSV files in the source selector while hardware acquisition continues in the background. **Stop** (`Ctrl+.`) always targets the active acquisition.
- **Settings and readback**: Acquisition parameters lock during a run while display binning and rate settings remain editable. Accepted instrument settings (`sample_rate_hz`, `buffer_samples`, `range_v`, `offset_v`) are shown separately from requested values.
- **Plot and view controls**: **Freeze view** (`Space`), **Fit** (`F`), **Autoscale**, **Clear traces**, **Latest capture**, **Appearance** (`System`, `Light`, `Dark`), **Waveform refresh** (`10`, `20`, `30` Hz), and a **Diagnostics** dock.
- **Exports**: Export bounded data CSVs and PNG/SVG plots (with source and view metadata) via nonmodal file dialogs. Enable **Live CSV exports** in the sidebar to write successive, non-overlapping sequence files on a configurable interval (default `120` s) without interrupting acquisition.
- **Pending capture protection**: On storage or overload errors, or if unpersisted captures remain on close, **Recover pending** retries persistence into the authoritative SQLite recording before exit or requires an explicit audited discard.

---

## CLI Reference

### `gma` commands

```text
gma [-h] {demo,config,gui,devices,record,inspect,export} ...
```

| Command | Arguments & Options | Description |
| :--- | :--- | :--- |
| `demo` | `recording` `[--export CSV_PATH]` | Record three deterministic analytic captures without hardware; optionally export to CSV. |
| `config` | *(none)* | Print the default `schema_version: 1` configuration as JSON to stdout. |
| `devices` | *(none)* | Enumerate native WaveForms devices (`FDwfEnum`) without opening an instrument. |
| `record` | `recording` `[--config CONFIG]` `[--seconds SECONDS]` `[--device-index DEVICE_INDEX]` `[--settle-s SETTLE_S]` `[--export CSV_PATH]` | Acquire from WaveForms hardware (or an injected device) and print the final snapshot JSON. |
| `inspect` | `recording` | Print recording metadata, run configuration, and diagnostic counters as JSON. |
| `export` | `recording` `destination` | Atomically export a committed recording snapshot to a CSV file. |
| `gui` | `[--emulator]` `[--no-controls]` `[--endpoint ENDPOINT]` `[--preset PRESET]` `[--seed SEED]` | Launch the Qt desktop application. |

#### `record` options

- `recording`: Destination SQLite file path (must not already exist).
- `--config CONFIG`: Path to a `schema_version: 1` JSON configuration file (defaults to `RunConfig()`).
- `--seconds SECONDS`: Acquisition duration in seconds (default: `10`).
- `--device-index DEVICE_INDEX`: Native WaveForms device index (default: `-1`, auto-select).
- `--settle-s SETTLE_S`: Analog settling wait after configuration in seconds (default: `2.0`).
- `--export CSV_PATH`: Export committed captures to CSV after the recording completes cleanly.

#### `gui` options

- `--emulator`: Start a private `gma_emulator` service and connect the Qt GUI (`MOCK · <preset>`) alongside the emulator's equipment/scope window. Uses Unix domain sockets (Linux/macOS) and never falls back to physical hardware.
- `--no-controls`: With `--emulator`, open only the Qt analysis window without the Tk equipment/scope window.
- `--endpoint ENDPOINT`: With `--emulator`, attach to an already-running emulator socket instead of spawning a private service, and leave it running when the GUI closes.
- `--preset PRESET`: Emulator profile preset for a newly started private service (default: `pulser-fixture`). Cannot be combined with `--endpoint`.
- `--seed SEED`: PRNG seed for a newly started private service (default: `42`). Cannot be combined with `--endpoint`.

### Emulator CLI (`gma_emulator`)

The virtual WaveForms bench can also be run and controlled independently via `python3 -m gma_emulator`:

```bash
# Launch the standalone equipment GUI (spawns its own server)
python3 -m gma_emulator --preset manual-linear

# Run only the headless simulation service and write an experiment bundle
python3 -m gma_emulator --headless --preset manual-pulser --record /tmp/bench-run
```

#### `python3 -m gma_emulator` options

- `--headless`: Run the simulation service without Tkinter/Matplotlib.
- `--endpoint ENDPOINT`: Unix socket path (defaults to `$XDG_RUNTIME_DIR/gma-emulator.sock` or a per-user `/tmp` path).
- `--preset PRESET`: Simulation profile preset (default: `pulser-fixture`). Available presets:
  - `pulser-fixture`, `manual-pulser`, `manual-linear`, `legacy-c2`, `quiet`, `amplifier-saturation`, `adc-overrange`, `threshold-overload`, `bipolar-demo`, `scintillation-demo`
- `--seed SEED`: Simulation PRNG seed (default: `42`).
- `--record RECORD`: Output directory for the emulator's truth-recording bundle (`manifest.json`, `profile.json`, JSONL logs, optional waveforms).

Additional options are forwarded to `gma_emulator.server`, which can also be invoked directly:

```bash
python3 -m gma_emulator.server \
  --endpoint /tmp/gma-bench.sock \
  --preset pulser-fixture \
  --seed 42 \
  --trace-level standard
```

`gma_emulator.server` additionally accepts:
- `--profile PROFILE`: Path to a JSON profile file (overrides `--preset` and `--seed`).
- `--output OUTPUT`: Write a final summary JSON file on graceful shutdown.
- `--trace-level {summary,standard,full}`: Truth-recording detail level (default: `standard`).
- `--call-ms CALL_MS`, `--configure-ms CONFIGURE_MS`, `--transfer-ms TRANSFER_MS`: Synthetic IPC/SDK latency parameters in milliseconds (default: `0`).

#### Controlling a running emulator (`gma_emulator.control`)

```bash
python3 -m gma_emulator.control [--endpoint ENDPOINT] <action>
```

Supported actions:
- `status`: Print the current server snapshot JSON.
- `source '<json>'`: Patch source settings (for example `'{"rate_hz":100,"wired_channel":0}'`).
- `equipment '<json>'`: Patch equipment settings (for example `'{"attenuator":{"attenuation_db":10}}'`).
- `present {on,off}`: Simulate device connect/disconnect.
- `observe-start [--label LABEL]` / `observe-end`: Mark an observation window.
- `scope [--tap {pulser,attenuator,amp,adc_c1,adc_c2}] [--window-us US]`: Capture a reference scope preview (default window: `5.0` µs).
- `apply <file>`: Load a scenario JSON file (up to 48 KiB) with an explicit experiment reset.
- `reset-experiment`: Reset the experiment state and rotate the recording bundle.
- `shutdown`: Stop the emulator service gracefully.

To inject the emulator directly into Python code or test harnesses without native hardware fallback:

```python
from gma.cli import main
from gma.devices.waveforms import WaveFormsDevice
from gma_emulator.dwf_adapter import connect

main(
    ["record", "/tmp/gma-mock.sqlite", "--seconds", "5"],
    device_factory=lambda: WaveFormsDevice(
        library_factory=lambda: connect("/tmp/gma-bench.sock", timeout_s=0.5),
        settle_s=0,
    ),
)
```

---

## Headless API, Configuration, and Data Formats

### Python API (`gma.api`)

`gma.api` exports `Session`, `AcquisitionConfig`, `ProcessingConfig`, `RunConfig`, `create_session`, `open_recording`, `open_csv`, `export_csv`, `import_csv`, `Recording`, and `CsvDataset` without loading Qt, Tkinter, Matplotlib, or the WaveForms SDK.

- **Session lifecycle**: Each `Session` owns one injected `Device` (implementing `gma.devices.interface.Device`) on a dedicated owner thread. `start()` and `request_stop()` return futures; `wait()` joins the owner thread and returns the run status. `session.effective_config` exposes the immutable accepted settings, and `session.snapshot()` returns an immutable display snapshot.
- **Failure recovery**: On overload or storage failure, valid captures remain in bounded in-memory recovery state (`session.recovery_captures()`). Calling `session.retry_persistence()` performs an idempotent retry into the original SQLite recording.

### Default Configuration (`RunConfig`)

- **Acquisition (`AcquisitionConfig`)**: `channel=0` (physical `C1`), `sample_rate_hz=100_000_000.0`, `buffer_samples=500`, `range_v=5.0`, `offset_v=0.0`, `trigger_level_v=0.1`, `trigger_slope="rise"`, `capture_timeout_s=0.25`.
- **Processing (`ProcessingConfig`)**: `height_mode="maximum"` (`"maximum"` or `"baseline"`), `polarity=1` (`1` or `-1`), `baseline_samples=32`, `bandpass_hz=None`, `filter_order=2`. Optional causal Butterworth filtering designs SOS coefficients once per run and initializes zero filter state per capture. Nonfinite captures are recorded as rejected; rail contact is flagged as possible clipping while remaining accepted.
- **Histogram, rates, and buffering (`RunConfig`)**: 100 half-open histogram bins over `[0, 1)` V (configurable up to 10,000 bins; underflow and overflow tracked explicitly), `rate_bin_s=1.0`, `rate_history_bins=120`, `preview_samples=500`, `queue_captures=32`, `queue_bytes=8_000_000`, `delivery_timeout_s=1.0`, `retain_waveforms=True`.

### SQLite Recordings and CSV Datasets

- **SQLite (`schema_version = 1`)**: Uses WAL mode with `FULL` synchronous commits per capture, storing requested/effective configuration, event records, optional little-endian `float64` waveform blobs, device identity, and diagnostic counters. Host monotonic receipt time determines elapsed time, with UTC labels derived from the initial UTC/monotonic correlation. Keep database and `-wal`/`-shm` sidecar files together when backing up or inspecting an active or crashed recording.
- **CSV export (`schema_version = 1`)**: Atomic temporary-file write + `fsync` + `os.replace` over a consistent committed SQLite snapshot. Columns: `schema_version`, `run_id`, `sequence`, `elapsed_time_s`, `host_received_utc`, `timestamp_source`, `pulse_height_V`, `quality_flags`.
- **CSV import (`import_csv` / `open_csv`)**: Strictly validates supported schemas without inferring columns: `("pulse_height_V",)`, `("elapsed_time_s",)`, `("elapsed_time_s", "pulse_height_V")`, `("timestamp", "elapsed_time_s")`, `("timestamp", "elapsed_time_s", "pulse_height_V")`, and full `gma` CSV exports. `open_csv` enforces a 50 MiB default size limit and retains validated bytes and SHA-256 identity.

---

## Testing and Benchmarks

### Running tests

```bash
# Core unit and integration tests (no GUI, native SDK, or socket service required)
python -m pytest tests/unit tests/integration \
  --ignore=tests/integration/test_waveforms_service.py \
  --ignore=tests/integration/test_headless_tools.py \
  --ignore=tests/integration/test_emulator_launcher.py -q

# Emulator-backed integration tests (spawns local Unix-socket emulator processes)
python -m pytest \
  tests/integration/test_waveforms_service.py \
  tests/integration/test_headless_tools.py \
  tests/integration/test_emulator_launcher.py -q

# Qt GUI test suite (offscreen rendering)
python -m pytest tests/gui -q

# Emulator unit tests
python -m unittest discover -s tests/emulator -v

# Opt-in desktop smoke checks (requires a display)
python tests/desktop/smoke.py --preview /tmp/gma-desktop.png
python tests/desktop/package_smoke.py --scale 2
python tests/desktop/emulator_smoke.py
```

### Running benchmarks

```bash
python3 benchmarks/gma/headless.py --events 1000 --repeats 7 --output /tmp/gma-benchmark.json
python3 benchmarks/gma/gui.py --seconds 1800 --report /tmp/gma-gui-endurance.json
```

Additional storage, acquisition polling, offline CSV scaling, and emulator benchmarks live under `benchmarks/gma/` and `benchmarks/emulator/` (see [benchmarks/gma/README.md](benchmarks/gma/README.md)).

---

## Repository Layout

- `src/gma/`: Core acquisition, analysis, SQLite/CSV storage, CLI (`gma.cli`), public headless API (`gma.api`), device adapters (`gma.devices`), launchers (`gma.launchers`), and optional Qt desktop GUI (`gma.gui`).
- `src/gma_emulator/`: Standalone WaveForms/pulser/amplifier simulation service, DWF ctypes adapter, equipment GUI, and control CLI (see [src/gma_emulator/README.md](src/gma_emulator/README.md)).
- `tests/`: Unit, integration, Qt GUI, emulator, and desktop smoke test suites.
- `benchmarks/`: Headless, GUI, storage, acquisition, and emulator benchmark scripts and fixtures.
- `pyproject.toml` & `gui-constraints.txt`: Package metadata, optional extras, and pinned GUI dependency versions.
