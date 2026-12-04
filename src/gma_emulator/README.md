# Standalone emulator: Stages 1–4 (signal chain, bounded recording, and equipment GUI)

Implemented under [the shared contract](../../agent/specs/PARALLEL_BUILD_CONTRACT.md) and [the specification](../../agent/specs/EMULATOR_SPEC.md) through Stage 4 (DG645-like pulser, attenuator, TC 248-like shaping amplifier, bounded async truth recording, and separate-process equipment GUI + independent reference scope). Stage 5 (PMT/HV/isotopes, empirical CSV importer, scenario automation) and Stage 6 (calibrated hardware profiles) remain pending.

From the repository root, without installing or editing shared packaging:

```bash
# Terminal 1: launch equipment GUI (spawns and manages gma_emulator.server)
PYTHONPATH=src python3 -m gma_emulator --preset manual-linear

# Or run the headless service directly (no Tk/Matplotlib imported)
PYTHONPATH=src python3 -m gma_emulator --headless --preset manual-pulser --record ./bench-run

# Terminal 2: original GUI, using mock SDK only
PYTHONPATH=src python3 -m gma_emulator.client --app legacy/pulse_height_analyzer_rate_count.py

# Terminal 3: inspect or change the bench without touching GMA
PYTHONPATH=src python3 -m gma_emulator.control status
PYTHONPATH=src python3 -m gma_emulator.control equipment '{"attenuator":{"attenuation_db":10}}'
PYTHONPATH=src python3 -m gma_emulator.control scope --tap amp --window-us 5
PYTHONPATH=src python3 -m gma_emulator.control observe-start --label window-1
PYTHONPATH=src python3 -m gma_emulator.control observe-end
PYTHONPATH=src python3 -m gma_emulator.control present off
PYTHONPATH=src python3 -m gma_emulator.control present on
PYTHONPATH=src python3 -m gma_emulator.control shutdown
```

Default routing is **C1 / SDK index 0**. The old application defaults to index 1; use `--preset legacy-c2` if retaining that default. Available presets: `pulser-fixture`, `manual-pulser`, `manual-linear`, `legacy-c2`, `quiet`, `amplifier-saturation`, `adc-overrange`, and `threshold-overload`.

Use `--endpoint /path/bench.sock` on all commands for a nondefault socket. The default is `$XDG_RUNTIME_DIR/gma-emulator.sock`, or a per-user directory under `/tmp`. Existing socket paths are never unlinked blindly.

## Injection API for the rebuild agent

```python
from gma_emulator.dwf_adapter import connect

library = connect(endpoint, timeout_s=2.0)  # No device opened yet.
# Inject library or a factory returning it into the WaveForms device adapter.
# Its FDwf* callables accept the ctypes arguments used by the original wrapper.
# Close native-shaped handles first, then:
library.close_transport()
```

The adapter is serialized per connection; use one for the single acquisition owner. Discovery calls do not take ownership. SDK errors return 0 with text available through `FDwfGetLastErrorMsg`; initial connection failure raises an ordinary socket/protocol exception. There is no native SDK fallback.

## Signal chain, recording, and GUI

- **Signal chain** ([models.py](models.py), [sources.py](sources.py), [electronics.py](electronics.py), [digitizer.py](digitizer.py)): Pulser (`periodic`/`poisson`/`off`, phase, bounded jitter, `high_z`/`50_ohm` load) -> switched dB attenuator -> shaping amplifier (input polarity, coarse/fine gain, undershoot tail, analog rail clipping applied to summed contributions before ADC sampling) -> per-channel routing (`C1`/`C2`) + distinct baseline RMS noise and explicit synthetic noise-trigger events -> ADC range clipping and quantization. Comparator crossings and waveform rendering share `channel_signal_spec` and `evaluate_tap`, with chunked ADC-clock evaluation for overlapping pulses, undershoot, and long pulses.
- **Bounded async truth recording** ([recording.py](recording.py)): Writes `manifest.json`, `profile.json`, `source_events.jsonl`, `control_events.jsonl`, `frame_index.jsonl`, `errors.jsonl`, optional `waveforms/*.npy`, and atomic `final_summary.json` via a bounded background queue (`max_queue=4096`) off the engine lock. Refuses directory reuse (`FileExistsError`), rotates cleanly to `-r2`, `-r3`, ... on `reset_experiment()`, and bounds error lists while marking `incomplete_recording=True` on overflow or I/O failure.
- **Equipment GUI & Reference Scope** ([gui/app.py](gui/app.py), [gui/equipment.py](gui/equipment.py), [gui/scope.py](gui/scope.py), [gui/diagnostics.py](gui/diagnostics.py)): Separate Tk/ttk + Matplotlib client process (`Close GUI Only` vs. non-blocking `Quit (Stop Service)`). Main-thread-only Tk variable access, draft/apply/revert tracking reconciled against server-acknowledged snapshots, historical `equip_history` reference scope previews with trace age/clipping badges, and accounting/readback diagnostics.

## Validation and benchmark

Apply acknowledgements carry per-field edit generations; edits made while a
request is pending remain drafts after its response. Revert also invalidates
pending responses for those drafts.

`ExperimentRecorder.close(snapshot, timeout=5.0)` returns `True` once the writer
has drained and finalized the bundle, or `False` when the waiting budget
expires. On timeout, `recorder.finalizing` (snapshot `recording_finalizing`)
stays true; call `close` again to wait further. Only the writer flushes/closes
files and publishes the final summary/manifest. A timeout alone does not imply
lost records. I/O failures and queue overflow still mark recording incomplete.
Filesystem operations cannot be forcibly cancelled in the writer thread;
terminating the process while finalization is pending can leave an unfinished
bundle. The service reports a shutdown finalization timeout on stderr and
exits with status 2.

Experiment reset performs recording rotation outside the device lock. While
rotation is pending, snapshot/control/SDK requests return `RESET_IN_PROGRESS`
promptly; retry after reset completes. A second reset is rejected during this
interval. On success the new experiment and bundle share a fresh identity,
and old handles become invalid. A rotation failure returns `RECORDING_ERROR`,
detaches recording and flags `recorder_incomplete`, then restores device access
with the old experiment identity.

```bash
PYTHONPATH=src python3 -B -m unittest discover -s tests/emulator -v
PYTHONPATH=src python3 -B -m pytest tests/integration/test_waveforms_service.py -q
PYTHONPATH=src python3 -B benchmarks/emulator/benchmark.py --seconds 60 --rate 8500
PYTHONPATH=src python3 -B benchmarks/emulator/benchmark.py --compare-overhead --seconds 0.4 --rate 8500
```

## Current limits

No PMT/HV/radioisotope presets, empirical voltage-peak CSV importer, scripted scenario runner (`apply scenario.json`), or calibrated hardware profiles yet (Stages 5–6). All numeric model values and latencies are synthetic assumptions.

## Headless finite streams and scheduled faults

Scenario version 1 supports finite raw pulses and timed equipment, presence and
marker actions. Start a separate service, then explicitly start/reset its
experiment with a fixture:

```bash
PYTHONPATH=src python3 -m gma_emulator.server --endpoint /tmp/gma-scenario-demo.sock
# Another terminal; apply resets the experiment and invalidates old handles:
PYTHONPATH=src python3 -m gma_emulator.control --endpoint /tmp/gma-scenario-demo.sock \
  apply benchmarks/emulator/scenarios/pulse_disconnect.json
```

The seed must match the service (default 42). Fixtures declare `pulser_output`
stage; downstream gain/attenuation/routing remain active. Scripted amplitudes
are independent of pulser knob edits. Explicit pulses override periodic and
noise-event arrivals, with no implicit loop. Omit `pulses` to schedule actions
around the normal source. ADC baseline noise is separate.

Actions run at experiment-relative integer nanoseconds; ties apply actions in
file order before a pulse at that time. Invalid scenarios do not reset the
experiment. Runtime rejection stops pending actions/scripted pulses and reports
`SCENARIO_FAILED`. Reset clears the schedule. Limits: 48 KiB canonical JSON,
256 pulses, 128 actions. Recorder controls preserve fixture/hash and effective
timing; the snapshot exposes bounded scenario status. The additional frame
`ready_monotonic_ns` field is emulator diagnostic truth, never an application
event timestamp or a physical latency guarantee.

See [headless implementation report](../../agent/reviews/HEADLESS_IMPLEMENTATION_REPORT.md)
for complete semantics, numerical results and remaining performance limits.

## Headless scintillation/PMT pulse response

The `scintillation-demo` preset now provides deposited-energy/photoelectron/PMT
charge generation followed by a causal, coupled RC amplifier response. It
produces smooth positive lobes and negative recovery tails through the same
signal evaluator used by the comparator and ADC. It is an uncalibrated effective
model; its uniform deposited-energy distribution is not a Co-60 spectrum.

```bash
# Independent isolated pulses; creates a NEW directory, opens no GUI/device:
PYTHONPATH=src python3 -m gma_emulator.response_demo --output /tmp/gma-pulses --plot
# Streaming service for an explicitly injected DWF client:
PYTHONPATH=src python3 -m gma_emulator.server --preset scintillation-demo \
  --endpoint /tmp/gma-physical-bench.sock
```

Omit `--plot` for NumPy-only exports. `peaks.csv` contains untimed quantized C1
heights; `waveforms.csv` contains diagnostic sample data at each stage. Source
truth records charge, deposited energy and PMT gain independently of GMA's
host-receipt event timing. Headless `equipment` patches can modify `detector`
and nested `amplifier.response` settings; `scope --tap pmt` exposes the raw PMT
voltage. Existing profiles default to the legacy response and detector disabled.

See [implementation and validation](PULSE_RESPONSE.md) for
commands, equations, timing/cohort semantics, examples and current limitations.
No additional GUI work is included in this headless delivery.
