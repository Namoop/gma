# Headless detector and pulse response

The `scintillation-demo` profile generates deposited-energy interactions,
photoelectrons and negative PMT signals, then passes them through an effective
inverting RC amplifier, analog rails and ADC quantization. The resulting smooth
positive pulse and negative recovery tail belong to one electrical event.

This is an uncalibrated software model. Its default uniform 50–1500 keV
**deposited-energy workload is not a Co-60 spectrum**. It does not simulate gamma
transport, geometry, temperature-dependent emission or the exact TC 248 circuit.
The existing electrical-pulser profiles retain their legacy trapezoid model.

## Generate files without a service or GUI

From the repository root:

```bash
PYTHONPATH=src python3 -m gma_emulator.response_demo \
  --output /tmp/gma-physical-pulses --events 5 --plot
```

The output directory must be new. Omit `--plot` to avoid importing Matplotlib.
No native SDK, instrument, service or GUI is opened by the generator.

- `profile.json`: complete model configuration and seed.
- `truth.json`: deposited energy, photoelectrons, charge, gain, peaks and clipping.
- `waveforms.csv`: onset-aligned PMT, amplifier, analog C1 and quantized C1 samples.
- `peaks.csv`: maximum quantized C1 height per trace, in GMA's supported height-only
  CSV format. It contains no invented event timestamps or count rate.
- `response.png`: optional static comparison of PMT and amplifier output.

`--sample-rate-hz 10000000` selects a 10 MHz output grid. The internal analog
response grid is independent of ADC sampling. Exports are reproducible with the
same profile, seed and numerical environment. The waveform CSV is a diagnostic
sample schema, not the peak-event schema used by GMA's CSV importer.

## Stream through the DWF interface

```bash
PYTHONPATH=src python3 -m gma_emulator.server \
  --preset scintillation-demo --endpoint /tmp/gma-physical-bench.sock
```

Connect an explicitly injected client to that endpoint. For example, construct
`WaveFormsDevice(library_factory=lambda: connect('/tmp/gma-physical-bench.sock'),
settle_s=0)`. C1 carries the amplifier output; a rising trigger at 0.12 V with a
5 V peak-to-peak range is an illustrative mock configuration. Use enough samples
to include the positive and negative lobes. Host receipt timestamps remain host
receipt timestamps; simulator truth is diagnostic sidecar data.

The service refuses an existing socket path rather than replacing another
bench. Headless changes use the explicit endpoint:

```bash
PYTHONPATH=src python3 -m gma_emulator.control --endpoint /tmp/gma-physical-bench.sock \
  equipment '{"detector":{"energy_distribution":"mono","energy_kev":1000}}'
PYTHONPATH=src python3 -m gma_emulator.control --endpoint /tmp/gma-physical-bench.sock \
  equipment '{"detector":{"hv_enabled":false}}'
PYTHONPATH=src python3 -m gma_emulator.control --endpoint /tmp/gma-physical-bench.sock \
  equipment '{"detector":{"hv_enabled":true}}'
PYTHONPATH=src python3 -m gma_emulator.control --endpoint /tmp/gma-physical-bench.sock \
  equipment '{"amplifier":{"response":{"shaping_tau_s":4e-7}}}'
PYTHONPATH=src python3 -m gma_emulator.control --endpoint /tmp/gma-physical-bench.sock \
  scope --tap pmt --window-us 8
```

Detector rate is the simulated interaction rate before trigger losses, not
source activity in becquerels. Detector disabled stops these arrivals. Virtual
HV disabled leaves arrivals running but gives zero multiplied PMT charge.
These settings do not operate any real high-voltage hardware.

## Minimal GUI controls

Restart the emulator service and GUI to load the new controls. Click
**Use scintillation demo settings** to apply the detector, RC amplifier and C1
routing together. The reference scope then shows recent bipolar pulse previews.

The Detector / PMT group exposes interaction rate/timing, deposited-energy
mode/value/bounds, photoelectron statistics and virtual HV. The amplifier group
adds response model, shaping time, pole count and AC-coupling time. Legacy
undershoot controls are disabled in RC mode; Apply submits zero legacy
undershoot atomically. PMT is available in routing and reference-scope choices.
Edits remain drafts until Apply and are reconciled with server acknowledgements.
Advanced calibration/grid parameters and full profile management remain
headless; ordinary Apply preserves their current values.

## Effective physics

For deposited energy E in keV:

```text
mean_photoelectrons = E * photons_per_keV * collection_efficiency * quantum_efficiency
N_pe ~ Poisson(mean_photoelectrons)
G = reference_gain * (HV/reference_HV)^gain_exponent
Q = N_pe * elementary_charge * G * event_gain_fluctuation
```

Photoelectron statistics can be disabled to use the exact mean for numerical
fixtures. Optional extra event gain fluctuations are positive lognormal with
unit mean and a specified relative RMS. Independent seeded streams control
arrival times, energies, photoelectrons and gain. Snapshot calls do not redraw
source randomness.

The causal effective PMT current is

```text
I(t) = -Q/(tau_decay-tau_rise) * [exp(-t/tau_decay)-exp(-t/tau_rise)]
V_pmt(t) = load_ohm * I(t)
```

Its current integral is -Q. Numerically stable exponential differences are used
when the two time constants are close. This envelope represents combined
scintillation/PMT behavior, not individual photon trajectories or a full PMT-base
circuit. Charge and PMT parameters latch at interaction time.

For response model `rc`, the effective amplifier transfer is

```text
H(s) = (1+s*tau_shaping)^(-order)
       * s*tau_coupling/(1+s*tau_coupling)   [optional AC coupling]
```

Orders 2–6 are supported. With coupling enabled, the return lobe emerges from
that transfer function rather than an independently appended negative pulse.
Disabling it gives a unipolar low-pass response. The amplifier's polarity/gain
and baseline are applied before its rails; ADC input clipping/quantization are
separate later operations. Superposition precedes clipping.

Demonstration defaults are assumptions: 40 photons/keV, collection 0.1, quantum
efficiency 0.25, virtual reference/current HV 700 V, reference gain 10^6, gain
exponent 6, effective PMT rise 20 ns/decay 230 ns and load 50 ohms. Shaping uses
three 0.3 us poles, 0.3 us coupling and amplifier gain 400. None is a calibration
of the user's apparatus or an operating recommendation for real equipment.

## Numerical and trigger behavior

Kernels use a fixed internal grid, causal convolution and interpolation onto the
requested sample grid. The cache holds 16 kernels of at most 131,072 points.
Insufficient grid resolution and excessive support are rejected before changing
live equipment. Energy/gain changes reuse shape kernels. Finite support retains
at least 32 dominant time constants, plus allowance for multi-pole shaping.

Each event retains its response parameters. Shaping changes affect future event
kernels; gain/polarity/routing follow piecewise equipment settings. The model is
not a circuit-state solver during control switching. Legacy undershoot must be
zero when selecting the RC model because AC coupling replaces it.

Comparator and readout evaluate the same signal response. RC crossings are
pending until their time is reached; an intervening pulse can revise a crossing.
A frame is not accepted in advance. Contributor IDs describe pile-up; the nominal
trigger parent is not a claim that only one interaction contributed.

Pending source outcomes resolve to `assigned_to_trigger` or
`trigger_candidate_cancelled`; overlapping arrivals can be `extra_pending_pulse`.
Recordings append `trigger_resolution` control events rather than rewriting
source rows. Disarm/reset/disconnect and analog-setting changes resolve or cancel
pending predictions. Detailed control-switch transient triggering is not modeled.

Gaussian baseline noise is currently readout noise and is excluded from the
comparator. Explicit ADC noise events support trigger-noise tests. The physical
demo defaults to zero baseline noise. The comparator uses the ADC clock grid;
this does not claim exact timing of the hardware's analog trigger circuitry.

Recent snapshots retain 32 source events and eight controls to stay within the
metadata limit. Aggregate counters are complete; full history requires recording.
Deposited energy, photoelectrons, charge and PMT gain are available in truth data
without modifying GMA scientific event records.

## Validation and limitations

Tests cover charge conservation, energy/HV scaling, finite close-time-constant
behavior, zero-light/HV suppression, bipolar area, low-pass DC gain, grid
convergence, pile-up, clipping, response history, seeded timing independence,
revised crossings and SDK capture. Run headlessly with:

```bash
PYTHONPATH=src python3 -m unittest discover -s tests/emulator -p test_response_model.py -v
PYTHONPATH=src python3 -m pytest tests/integration/test_scintillation_service.py -q
PYTHONPATH=src python3 benchmarks/emulator/response.py --output /tmp/gma-response-timing.json
```

Measured-waveform fitting/replay, isotope deposition spectra, HV warm-up,
continuous correlated noise, detailed control-switch transients and physical
calibration remain future work. A screenshot can guide an illustrative shape;
it cannot determine all detector/electronics parameters uniquely.
