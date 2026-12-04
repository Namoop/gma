"""Deterministic event-driven signal and noise-event source schedulers."""

from dataclasses import dataclass
import math
import numpy as np

from .models import Detector, Noise, Pulser, PulseResponse
from .response import pmt_peak_v


@dataclass(frozen=True)
class PulseEvent:
    id: int
    time_ns: int
    amplitude: float
    width_ns: int
    rise_ns: int
    fall_ns: int
    kind: str = 'signal'  # electrical signal, detector interaction, or ADC noise event
    decay_ns: float = 0.0
    deposited_energy_kev: float | None = None
    photoelectrons: float | None = None
    charge_c: float | None = None
    pmt_gain: float | None = None
    response: PulseResponse | None = None


class SourceScheduler:
    """Schedules primary pulser/Poisson arrivals and optional synthetic noise events."""

    def __init__(self, seed: int, pulser: Pulser, noise: Noise, detector: Detector | None = None, response: PulseResponse | None = None):
        self.arrivals_rng = np.random.default_rng(np.random.SeedSequence([seed, 1]))
        self.jitter_rng = np.random.default_rng(np.random.SeedSequence([seed, 3]))
        self.noise_rng = np.random.default_rng(np.random.SeedSequence([seed, 4]))
        self.amplitude_rng = np.random.default_rng(np.random.SeedSequence([seed, 5]))
        self.response = response
        self.detector = detector or Detector()
        self.detector_arrivals_rng = np.random.default_rng(np.random.SeedSequence([seed, 6]))
        self.energy_rng = np.random.default_rng(np.random.SeedSequence([seed, 7]))
        self.photoelectron_rng = np.random.default_rng(np.random.SeedSequence([seed, 8]))
        self.gain_rng = np.random.default_rng(np.random.SeedSequence([seed, 9]))
        self.pulser = pulser
        self.noise = noise
        self.signal_epoch_ns = 0
        self.signal_index = 0
        self.next_signal_ns: int | None = None
        self.next_noise_ns: int | None = None
        self.reschedule_signal(0, pulser)
        self.reschedule_noise(0, noise)
        self.reschedule_detector(0, self.detector)

    def _apply_jitter(self, nominal_ns: int, min_ns: int) -> int:
        if self.pulser.jitter_rms_s <= 0:
            return max(min_ns, nominal_ns)
        jitter_ns = float(self.jitter_rng.normal(0.0, self.pulser.jitter_rms_s * 1e9))
        if self.pulser.jitter_max_s > 0:
            limit_ns = self.pulser.jitter_max_s * 1e9
            jitter_ns = max(-limit_ns, min(limit_ns, jitter_ns))
        return max(min_ns, nominal_ns + round(jitter_ns))

    def update_pulser(self, pulser: Pulser):
        """Update pulse parameters immediately without resetting the arrival phase/index."""
        self.pulser = pulser

    def update_noise(self, noise: Noise):
        """Update noise-event parameters immediately without resetting the noise stream."""
        self.noise = noise

    def reschedule_signal(self, at_ns: int, pulser: Pulser):
        self.pulser = pulser
        self.signal_epoch_ns = at_ns
        self.signal_index = 0
        if not pulser.enabled or not pulser.rate_hz or pulser.mode == 'off':
            self.next_signal_ns = None
        elif pulser.mode == 'periodic':
            period_ns = 1e9 / pulser.rate_hz
            phase_ns = round(pulser.phase_s * 1e9)
            if phase_ns < 0:
                phase_ns = round(phase_ns % period_ns)
            self.next_signal_ns = self._apply_jitter(at_ns + phase_ns, at_ns)
        else:
            dt = max(1, round(self.arrivals_rng.exponential(1e9 / pulser.rate_hz)))
            self.next_signal_ns = at_ns + dt

    def reschedule_noise(self, at_ns: int, noise: Noise):
        self.noise = noise
        if not noise.noise_events_enabled or not noise.noise_event_rate_hz or not noise.noise_event_amplitude_v:
            self.next_noise_ns = None
        else:
            dt = max(1, round(self.noise_rng.exponential(1e9 / noise.noise_event_rate_hz)))
            self.next_noise_ns = at_ns + dt

    def reschedule_detector(self, at_ns, detector):
        self.detector = detector
        self.detector_epoch_ns = at_ns
        self.detector_index = 0
        self.next_detector_ns = None
        if detector.enabled and detector.rate_hz:
            self.next_detector_ns = at_ns if detector.mode == 'periodic' else at_ns + max(1,round(self.detector_arrivals_rng.exponential(1e9/detector.rate_hz)))

    def advance_detector(self, current_ns):
        d = self.detector
        self.detector_index += 1
        if d.mode == 'periodic':
            self.next_detector_ns = self.detector_epoch_ns + round(self.detector_index*1e9/d.rate_hz)
        else:
            self.next_detector_ns = current_ns + max(1,round(self.detector_arrivals_rng.exponential(1e9/d.rate_hz)))

    def next_event_time(self) -> tuple[int | None, str | None]:
        candidates = []
        if self.next_signal_ns is not None:
            candidates.append((self.next_signal_ns, 'signal'))
        if self.next_detector_ns is not None:
            candidates.append((self.next_detector_ns, 'detector'))
        if self.next_noise_ns is not None:
            candidates.append((self.next_noise_ns, 'noise'))
        if not candidates:
            return None, None
        return min(candidates, key=lambda item: item[0])

    def advance_signal(self, current_ns: int):
        self.signal_index += 1
        if self.pulser.mode == 'periodic':
            period_ns = 1e9 / self.pulser.rate_hz
            phase_ns = round(self.pulser.phase_s * 1e9)
            if phase_ns < 0:
                phase_ns = round(phase_ns % period_ns)
            nominal = self.signal_epoch_ns + phase_ns + round(self.signal_index * period_ns)
            self.next_signal_ns = self._apply_jitter(nominal, current_ns + 1)
        else:
            dt = max(1, round(self.arrivals_rng.exponential(1e9 / self.pulser.rate_hz)))
            self.next_signal_ns = current_ns + dt

    def advance_noise(self, current_ns: int):
        if not self.noise.noise_events_enabled or not self.noise.noise_event_rate_hz:
            self.next_noise_ns = None
        else:
            dt = max(1, round(self.noise_rng.exponential(1e9 / self.noise.noise_event_rate_hz)))
            self.next_noise_ns = current_ns + dt

    def make_event(self, event_id: int, when_ns: int, kind: str) -> PulseEvent:
        if kind == 'detector':
            d = self.detector
            energy = d.energy_kev if d.energy_distribution == 'mono' else float(self.energy_rng.uniform(d.energy_min_kev,d.energy_max_kev))
            mean = energy*d.photons_per_kev*d.collection_efficiency*d.quantum_efficiency
            electrons = int(self.photoelectron_rng.poisson(mean)) if d.photoelectron_statistics else mean
            sigma = math.sqrt(math.log1p(d.gain_rms_fraction**2))
            gain = d.gain * float(self.gain_rng.lognormal(-.5*sigma*sigma,sigma)) if sigma else d.gain
            charge = electrons * 1.602176634e-19 * gain
            rise_ns, decay_ns = d.pmt_rise_s*1e9,d.pmt_decay_s*1e9
            return PulseEvent(event_id,when_ns,pmt_peak_v(charge,d.load_ohm,rise_ns,decay_ns),
                              round(32*decay_ns),rise_ns,1,'detector',decay_ns,
                              energy,electrons,charge,gain,self.response)
        if kind == 'noise':
            return PulseEvent(

                id=event_id,
                time_ns=when_ns,
                amplitude=self.noise.noise_event_amplitude_v,
                width_ns=100,
                rise_ns=20,
                fall_ns=20,
                kind='noise', response=PulseResponse(),
            )
        p = self.pulser
        load_factor = 0.5 if p.load_mode == '50_ohm' else 1.0
        factor = max(0.0, float(self.amplitude_rng.normal(1.0, p.amplitude_rms_fraction))) if p.amplitude_rms_fraction else 1.0
        amp = p.active_level_v * p.polarity * load_factor * factor
        return PulseEvent(
            id=event_id,
            time_ns=when_ns,
            amplitude=amp,
            width_ns=round(p.width_s * 1e9),
            rise_ns=round(p.rise_s * 1e9),
            fall_ns=round(p.fall_s * 1e9),
            kind='signal', response=self.response,
        )
