# GMA

GMA now has a headless acquisition/analysis API, an injectable WaveForms adapter,
transactional recording, a command-line client, and an optional Qt desktop GUI
using PySide6 and PyQtGraph.
The rebuilt client has been exercised against the independent emulator service;
physical instrument acceptance is still pending.

The two original application files remain unchanged at the repository root under
the coordination contract. New application code lives in `src/gma/`.

## Run the headless example

Python 3.11 or later, NumPy, and SciPy are required. From the repository root:

```bash
PYTHONPATH=src python3 -m gma demo /tmp/gma-demo.sqlite --export /tmp/gma-demo.csv
PYTHONPATH=src python3 -m gma inspect /tmp/gma-demo.sqlite
PYTHONPATH=src python3 -m gma export /tmp/gma-demo.sqlite /tmp/gma-another-export.csv
```

Choose a new recording path for each run: existing recordings are never
overwritten. The demo contains three analytic software fixtures, not a detector
simulation or hardware performance measurement. Its expected pulse heights are
0.2, 0.7, and 0.8 V at elapsed host-receipt times 0.1, 0.2, and 1.0 s, followed
by silence until 3 s.

Alternatively, install with `python3 -m pip install -e '.[test]'` and use the
`gma` command. Packaging includes the analysis application and emulator service.

## Run the desktop client or record from hardware

Install the desktop into a virtual environment. The tested GUI dependencies are
pinned in `gui-constraints.txt`; headless installation needs no GUI packages.

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -c gui-constraints.txt -e '.[gui,test,gui-test]'
gma gui
```

On Windows activate with `.venv\Scripts\Activate.ps1` in PowerShell.
Source-checkout commands are also available with the environment activated:

```bash
PYTHONPATH=src python3 -m gma gui
PYTHONPATH=src python3 -m gma devices
PYTHONPATH=src python3 -m gma config > /tmp/gma-settings.json
PYTHONPATH=src python3 -m gma record /tmp/gma-run.sqlite --config /tmp/gma-settings.json --seconds 10
```

`devices` enumerates the native SDK without opening an instrument. `record` and
the GUI's Start action use native hardware by default. The SDK is loaded only
when needed. Edit the versioned settings file for CLI acquisition, or use the
GUI's editable settings panel. Default wiring is physical C1, SDK channel 0.
Choose an unused recording filename for each run. The GUI can open SQLite
recordings and import supported CSVs while acquisition continues independently.
Global Stop always targets that acquisition. Waveform, Histogram, Rate, and
Events tabs use bounded background queries and persistent plot items. Acquisition
settings lock during each run; display binning and rate settings remain editable.
Effective sample rate, sample count, range, and offset appear separately.

Freeze affects presentation only. Selecting an event loads retained raw and
processed samples through the headless service; long previews preserve peaks.
Events are fetched in pages rather than materialized as table widgets. Data CSV
exports bind to their selected source and committed cutoff; PNG/SVG plot exports
include source/view metadata. File choosers stay nonmodal so Stop remains usable.
Closing waits asynchronously for drain and persistence. Unresolved captures require
recovery or an explicit, audited discard decision.

The Waveform tab overlays 1–16 recent captures (five by default), including raw
and processed traces. Clear traces resets the displayed history without stopping
acquisition or removing events; Latest capture restores the recent history.
The Histogram tab includes the latest pulse, and Rate shows a numeric CPS/CPM
readout. Time base and sample count stay synchronized; time-base requests round
to the nearest whole sample and effective settings show the accepted span.

Enable **Live CSV exports** to write automatically every 120 seconds, or choose
another interval/folder. Files contain successive, non-overlapping committed
sequence ranges from the acquisition session, even while reviewing another file.
Stop/close flushes the remaining tail, including captures subsequently recovered.
Export never stops acquisition or clears the recording. Failed exports pause for
Retry exports; the SQLite recording remains authoritative. This replaces the
legacy stop/export/clear/restart cycle and optional live CSV append.

Recent full analysis frames use a separate bounded cache: at most 16 frames and
16 MiB of array references per session. Large frames can reduce the available
overlay count. Display previews share an 8,192-point budget across all traces
for each raw/processed channel. Recent live previews work with raw retention off;
reopened files can display only waveforms actually retained in their recording.

The GUI has been exercised on Linux, Python 3.14, PySide6 6.11.2, and PyQtGraph
0.14.0. The CI matrix covers Windows/macOS/Linux and Python 3.11/3.14, but its
remote results and physical instrument acceptance remain pending. See
[GUI implementation report](agent/reviews/GUI_IMPLEMENTATION_REPORT.md) for verification scope.

## Use the independent emulator

With the desktop dependencies installed, launch the analysis GUI and its emulator
with one command:

```bash
gma gui --emulator
```

This opens **both windows**: the Qt analysis GUI labeled **MOCK · pulser-fixture**
and the emulator's equipment controls/reference scope. Both connect to one private
service. Use Start/Stop normally. Closing the equipment window alone leaves
acquisition running; closing the analysis GUI finishes saving, closes its equipment
window, and stops its private service. Each launch uses its own socket and leaves
other benches alone. No desktop shortcut is created.

Both-window mode needs Tkinter in addition to the desktop Python dependencies;
Matplotlib is installed by the GUI extra for the equipment window. For an
analysis window with a headless emulator, use `gma gui --emulator --no-controls`.

Choose a preset/seed or attach to an existing service:

```bash
gma gui --emulator --preset manual-linear --seed 42
gma gui --emulator --endpoint /tmp/gma-bench.sock
```

An explicit endpoint attaches without starting, resetting, or stopping that
service. Preset/seed overrides apply only to newly started services. A failed
connection reports an error and never falls back to hardware. The emulator's
current Unix-socket transport supports Linux/macOS; Windows emulator transport
remains separate work. From a source checkout the equivalent command is
`PYTHONPATH=src python -m gma gui --emulator`.

For separate bench control, the emulator-owned service can still be launched in
another terminal:

```bash
PYTHONPATH=src python3 -m gma_emulator.server --endpoint /tmp/gma-bench.sock
```

Application/harness injection uses the agreed DWF boundary. For example, with
`PYTHONPATH=src` set, a launcher can call:

```python
from gma.cli import main
from gma.devices.waveforms import WaveFormsDevice
from gma_emulator.dwf_adapter import connect

print("MOCK DEVICE ONLY: /tmp/gma-bench.sock")
main(["record", "/tmp/gma-mock.sqlite", "--seconds", "5"],
     device_factory=lambda: WaveFormsDevice(
         library_factory=lambda: connect("/tmp/gma-bench.sock", timeout_s=0.5),
         settle_s=0))
```

The same `device_factory` can be passed to `gma.gui.app.main()` for a mock GUI,
with `backend_label="MOCK"`. The label stays visible while reviewing files.
A failed injected
connection never falls back to hardware. The core imports no emulator IPC.

The joint checks cover the baseline periodic-pulser path. The separate
[emulator implementation review](agent/reviews/EMULATOR_IMPLEMENTATION_REVIEW.md) identifies
unresolved issues in later equipment-control, noise/comparator, and truth-recording
features. Passing GMA integration tests does not sign off those emulator features
or make their output a calibrated performance reference.

## Test the rebuild

```bash
python -m pytest tests/unit tests/integration --ignore=tests/integration/test_waveforms_service.py --ignore=tests/integration/test_headless_tools.py --ignore=tests/integration/test_emulator_launcher.py -q
python -m pytest tests/integration/test_waveforms_service.py tests/integration/test_headless_tools.py tests/integration/test_emulator_launcher.py -q
python -m pytest tests/gui -q
python tests/desktop/smoke.py --preview /tmp/gma-desktop.png
```

The first command needs no GUI, native SDK, or service. The second starts a
separate emulator process and requires local Unix-socket permissions. It checks
device ownership, cancellation, disconnects, and sequential legacy/rebuild clients
on the same bench. The desktop test is opt-in, needs a display, and opens test
windows with synthetic captures only. The Qt suite additionally covers pending
data protection, audited discard, delayed shutdown/preferences, stale requests,
million-row paging, themes, precision, and nonmodal dialogs. Its conftest selects
offscreen CPU rendering and disables host GTK themes; the desktop script uses
the actual display. It does not require pytest-qt.

Emulator-owned tests live separately in `tests/emulator/`.

Run repeatable software benchmarks with:

```bash
python3 benchmarks/gma/headless.py --events 1000 --repeats 7 --output /tmp/gma-benchmark.json
python benchmarks/gma/gui.py --seconds 1800 --report /tmp/gma-gui-endurance.json
```

These compare the unchanged legacy filter helper with cached filtering, full
histogram computation with a precomputed-count snapshot, and complete synthetic
acquisition-to-recording throughput. The Qt harness switches sources/tabs/binning,
pages a million-row recording, overlaps slow exports, and measures event-loop
delay, submission, paint cost, memory, and saved capture accounting for both
500- and 65,536-sample buffers. Histogram snapshot timings exclude
accumulation and rendering. None of these measure physical detector capacity.

## Headless API and recording semantics

`gma.api` exports `Session`, `AcquisitionConfig`, `ProcessingConfig`, `RunConfig`,
`create_session`, `open_recording`, `open_csv`, `export_csv`, and `import_csv`. A device implementing
`gma.devices.interface.Device` is injected into each session. All device methods
run on one owner thread. `start()` and `request_stop()` return futures; `wait()`
waits for cleanup and joins the owner. Clients must request stop and wait before
exiting. Use a fresh session, device, recording path, and run ID for each run.

`session.effective_config` exposes immutable accepted settings. The WaveForms
adapter disables AutoConfigure, resets once, applies settings, verifies readback,
and uses explicit rearm after each completed frame. Idle host timeout windows
keep the instrument armed. Normal triggering has no automatic trigger timeout.
Native configuration allows two seconds for analog settling by default;
`--settle-s` is an explicit override. SDK/transport calls themselves must return
within their own bounds; a host capture timeout cannot preempt a blocked C call.
Configuration/rearm and cached snapshot behavior follow the
[Digilent SDK reference](https://digilent.com/reference/_media/waveforms_sdk_reference_manual.pdf).

`snapshot()` returns immutable display data. Event storage is independent of
snapshot reads. Histogram bins are all half-open, including the final bin; the
uppermost edge contributes to overflow. Rates count accepted, finite analyzed
captures per elapsed run interval, including empty intervals. They are not
dead-time-corrected physical source rates. Partial-bin rates use actual elapsed
exposure; an interval with zero exposure has no rate value.
The default histogram has 100 bins over [0, 1) V; configuration supports up to
10,000 bins. Underflow and overflow remain explicit in API snapshots.

The default height is the maximum of the polarity-adjusted waveform. The optional
baseline mode subtracts the mean of the configured leading samples before
filtering and finding the maximum. The user must select a genuinely pulse-free
baseline window. Optional causal Butterworth filtering uses coefficients designed
once per run and zero initial state for each independent capture. Transient peak
bias is not calibrated away. Nonfinite input is recorded as a rejected capture;
rail contact is flagged as possible clipping but remains accepted.

SQLite schema version 1 stores requested/effective settings, event records,
optional raw little-endian float64 waveform blobs, run state, and final diagnostic
counters, device identity, and SDK diagnostics. This implementation uses SQLite
WAL and commits each capture with FULL synchronous mode before acknowledging
persistence. Snapshot readers do not block capture commits; a long reader can
temporarily increase WAL disk use. Preserve database/WAL sidecars together after
a crash; do not copy only an active database file as a recording backup.
Working memory includes the
bounded queue, in-flight analysis/acquisition buffers, and bounded display data;
storage grows with recorded events. The queue budget covers sample arrays in the
queue, not total process memory.

On overload or storage failure, the run fails visibly. Every valid received
capture is either committed or retained in bounded in-memory recovery state,
accessible through `recovery_captures()` after completion. `retry_persistence()`
returns a future for an explicit idempotent retry into the original recording.
Pending records are retired only after successful commit; conflicting duplicates
fail. Recovery preserves the failed run state and original errors, and never
restarts acquisition. The GUI exposes this as Recover pending and protects
pending data on close. Recovery data is lost if the process exits; only committed
records have SQLite durability guarantees. A crashed run remains marked running
and must be treated as incomplete. Startup failures may leave a reserved,
incomplete recording file for inspection.

`open_recording(path)` provides read-only metadata, bounded event pages,
independent waveform arrays, CSV export, and an offline display snapshot. Offline
snapshot reconstruction scans events explicitly on a client worker; it is not
part of the periodic display loop. An unfinalized recording with unknown total
exposure can show its histogram but does not invent rates.

Host monotonic receipt time determines elapsed time. UTC receipt labels are
derived from the run's initial UTC/monotonic correlation, so wall-clock changes
do not alter elapsed times. Device adapters must never substitute simulator truth
for host receipt timing. The demo injects a virtual host clock for exact tests.

CSV export reads a consistent committed snapshot, writes a temporary file,
and replaces the destination only after a successful write. It never clears
the recording or restarts acquisition. CSV schema version 1 includes run ID,
sequence, elapsed/UTC timing, timestamp source, pulse height, and quality flags.
CSV exports do not include waveforms or full configuration; retain the SQLite
recording as the authoritative source.

Strict CSV import supports the new export and declared legacy elapsed-time,
height-only, and timestamp/elapsed headers. It returns analysis input records,
not a reconstructed recording. Height-only imports remain untimed. Unsupported,
mixed-schema, nonfinite, or out-of-order input fails with a row error instead
of silently dropping scientific events.

`open_csv(path)` additionally preserves the validated source bytes and SHA-256
identity. Its export preserves every row and original timestamp text exactly.
The default input limit is 50 MiB, configurable by a headless caller. CSV rate
analysis needs per-event elapsed timestamps and an explicitly supplied observation
duration; the final event is not assumed to mark the end of observation.
Height-only imports remain valid histogram inputs. Mixed-schema files and files
with overlapping/restarted timelines require an explicit correction before
import, such as the existing reviewed corrected-session datasets.

## Legacy application

The original programs, lab manual, earlier data tooling and original Git
history are preserved in the local `legacy/` directory. The original Python
programs are byte-for-byte unchanged. This archive is excluded from the modern
repository; legacy-specific comparisons require it to be present locally.

The original GUI requires Digilent WaveForms and its SDK, NumPy, SciPy,
Matplotlib, and Python with Tk support. Launch it with:

```bash
python3 legacy/pulse_height_analyzer_rate_count.py
```

On macOS, the WaveForms SDK framework may need to be copied into its expected
location manually. The application is largely similar to RUT's code, except
RUT additionally has the bias voltage monitor.

See [TECHNICAL_PROPOSAL.md](agent/specs/TECHNICAL_PROPOSAL.md),
[PARALLEL_BUILD_CONTRACT.md](agent/specs/PARALLEL_BUILD_CONTRACT.md), and
[ISSUES_REVIEW.md](agent/reviews/ISSUES_REVIEW.md) for scope, integration ownership, and known
legacy defects.

## Repository organization

The modern repository tracks `src/`, `tests/`, benchmark scripts/fixtures,
packaging and CI. Generated benchmark results are ignored. `legacy/` contains
the original independent Git repository; `agent/specs/` and `agent/reviews/`
contain local AI working documents and are ignored by Git. Documentation links
into `agent/` refer to those optional local notes.
