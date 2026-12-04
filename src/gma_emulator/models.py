"""Versioned synthetic profiles and equipment models. Numeric limits are model assumptions."""

from dataclasses import asdict, dataclass, field, replace
import math


def finite(value, name, minimum=None, maximum=None):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError(f'{name} must be a finite number')
    if minimum is not None and value < minimum or maximum is not None and value > maximum:
        raise ValueError(f'{name} outside [{minimum}, {maximum}]')
    return value


@dataclass(frozen=True)
class Source:
    mode: str = 'periodic'
    enabled: bool = True
    rate_hz: float = 100.0
    amplitude_v: float = 0.5
    polarity: int = 1
    width_s: float = 1e-6
    rise_s: float = 50e-9
    fall_s: float = 50e-9
    baseline_v: float = 0.0
    noise_rms_v: float = 0.0
    wired_channel: int = 0
    gain: float = 1.0
    analog_rail_v: float = 2.5

    def __post_init__(self):
        if self.mode not in ('periodic', 'poisson', 'off'):
            raise ValueError('Source mode must be periodic, poisson, or off')
        if type(self.enabled) is not bool or type(self.polarity) is not int or self.polarity not in (-1, 1):
            raise ValueError('Invalid enabled/polarity')
        if type(self.wired_channel) is not int or self.wired_channel not in (0, 1):
            raise ValueError('wired_channel must be 0 (C1) or 1 (C2)')
        for name in ('amplitude_v', 'noise_rms_v', 'gain'):
            finite(getattr(self, name), name, 0, 1e6)
        finite(self.rate_hz, 'rate_hz', 0, 100000)
        finite(self.width_s, 'width_s', 1e-9, .01)
        finite(self.rise_s, 'rise_s', 1e-9, self.width_s)
        finite(self.fall_s, 'fall_s', 1e-9, self.width_s)
        finite(self.baseline_v, 'baseline_v', -100, 100)
        finite(self.analog_rail_v, 'analog_rail_v', .001, 100)
        if self.rise_s + self.fall_s > self.width_s:
            raise ValueError('rise_s + fall_s must not exceed width_s')
        if self.mode == 'periodic' and self.rate_hz and self.width_s * self.rate_hz > 1:
            raise ValueError('Periodic pulse width exceeds period')


@dataclass(frozen=True)
class Pulser:
    """DG645-like pulse generator model (synthetic parameters)."""
    enabled: bool = True
    mode: str = 'periodic'
    rate_hz: float = 100.0
    width_s: float = 1e-6
    rise_s: float = 50e-9
    fall_s: float = 50e-9
    active_level_v: float = 0.5
    idle_level_v: float = 0.0
    polarity: int = 1
    phase_s: float = 0.0
    jitter_rms_s: float = 0.0
    jitter_max_s: float = 0.0
    load_mode: str = 'high_z'
    amplitude_rms_fraction: float = 0.0  # seeded Gaussian spread, clipped at zero

    def __post_init__(self):
        if self.mode not in ('periodic', 'poisson', 'off'):
            raise ValueError('Pulser mode must be periodic, poisson, or off')
        if type(self.enabled) is not bool or type(self.polarity) is not int or self.polarity not in (-1, 1):
            raise ValueError('Invalid pulser enabled/polarity')
        if self.load_mode not in ('high_z', '50_ohm'):
            raise ValueError('load_mode must be high_z or 50_ohm')
        finite(self.rate_hz, 'rate_hz', 0, 100000)
        finite(self.width_s, 'width_s', 1e-9, .01)
        finite(self.rise_s, 'rise_s', 1e-9, self.width_s)
        finite(self.fall_s, 'fall_s', 1e-9, self.width_s)
        finite(self.active_level_v, 'active_level_v', 0, 100)
        finite(self.amplitude_rms_fraction, 'amplitude_rms_fraction', 0, 1)
        finite(self.idle_level_v, 'idle_level_v', -100, 100)
        finite(self.phase_s, 'phase_s', -0.1, 0.1)
        finite(self.jitter_rms_s, 'jitter_rms_s', 0, 1e-3)
        finite(self.jitter_max_s, 'jitter_max_s', 0, 1e-2)
        if self.rise_s + self.fall_s > self.width_s:
            raise ValueError('rise_s + fall_s must not exceed width_s')
        if self.mode == 'periodic' and self.rate_hz and self.width_s * self.rate_hz > 1:
            raise ValueError('Periodic pulse width exceeds period')


@dataclass(frozen=True)
class Attenuator:
    """Switched dB attenuator model."""
    enabled: bool = True
    attenuation_db: float = 0.0

    def __post_init__(self):
        if type(self.enabled) is not bool:
            raise ValueError('Attenuator enabled must be boolean')
        finite(self.attenuation_db, 'attenuation_db', 0.0, 80.0)


@dataclass(frozen=True)
class PulseResponse:
    model: str = 'legacy'
    shaping_tau_s: float = .3e-6
    order: int = 3
    ac_coupled: bool = True
    coupling_tau_s: float = .3e-6
    step_s: float = 1e-9

    def __post_init__(self):
        if self.model not in ('legacy', 'rc'): raise ValueError('Response model must be legacy or rc')
        if type(self.order) is not int or not 2 <= self.order <= 6: raise ValueError('RC order must be 2..6')
        if type(self.ac_coupled) is not bool: raise ValueError('ac_coupled must be bool')
        finite(self.shaping_tau_s, 'shaping_tau_s', 20e-9, 2e-6)
        finite(self.coupling_tau_s, 'coupling_tau_s', 20e-9, 2e-6)
        finite(self.step_s, 'response step_s', .25e-9, 10e-9)
        if self.model == 'rc' and self.step_s > min(self.shaping_tau_s,self.coupling_tau_s)/20:
            raise ValueError('RC response needs at least 20 grid steps per time constant')


@dataclass(frozen=True)
class Detector:
    """Effective deposited-energy -> light -> photoelectron -> PMT charge model.

    rate_hz is detected interactions before trigger losses, not source activity.
    No gamma transport, isotope branching, temperature law or calibration implied.
    """
    enabled: bool = False
    mode: str = 'poisson'
    rate_hz: float = 25.0
    energy_kev: float = 1000.0
    energy_distribution: str = 'mono'
    energy_min_kev: float = 50.0
    energy_max_kev: float = 1500.0
    photons_per_kev: float = 40.0
    collection_efficiency: float = .1
    quantum_efficiency: float = .25
    photoelectron_statistics: bool = True
    hv_enabled: bool = True
    hv_v: float = 700.0
    reference_hv_v: float = 700.0
    reference_gain: float = 1e6
    gain_exponent: float = 6.0
    gain_rms_fraction: float = 0.0
    pmt_rise_s: float = 20e-9
    pmt_decay_s: float = 230e-9
    load_ohm: float = 50.0

    def __post_init__(self):
        for key in ('enabled','photoelectron_statistics','hv_enabled'):
            if type(getattr(self,key)) is not bool: raise ValueError(f'{key} must be bool')
        if self.mode not in ('periodic','poisson'): raise ValueError('Detector mode must be periodic or poisson')
        if self.energy_distribution not in ('mono','uniform'): raise ValueError('Energy distribution must be mono or uniform')
        finite(self.rate_hz,'detector rate_hz',0,100000)
        for key in ('energy_kev','energy_min_kev','energy_max_kev'): finite(getattr(self,key),key,0,10000)
        if self.energy_min_kev > self.energy_max_kev: raise ValueError('Energy bounds are reversed')
        finite(self.photons_per_kev,'photons_per_kev',0,100)
        for key in ('collection_efficiency','quantum_efficiency','gain_rms_fraction'): finite(getattr(self,key),key,0,1)
        finite(self.hv_v,'hv_v',0,800)
        finite(self.reference_hv_v,'reference_hv_v',300,800)
        finite(self.reference_gain,'reference_gain',1,1e8)
        finite(self.gain_exponent,'gain_exponent',1,12)
        finite(self.pmt_rise_s,'pmt_rise_s',5e-9,1e-6)
        finite(self.pmt_decay_s,'pmt_decay_s',10e-9,2e-6)
        if self.pmt_rise_s >= self.pmt_decay_s: raise ValueError('PMT rise must be shorter than decay')
        finite(self.load_ohm,'load_ohm',1,10000)
        if self.gain > 1e9: raise ValueError('Derived PMT gain exceeds model limit')

    @property
    def gain(self):
        return self.reference_gain*(self.hv_v/self.reference_hv_v)**self.gain_exponent if self.hv_enabled else 0.0


@dataclass(frozen=True)
class Amplifier:
    """TC 248-like shaping amplifier model (synthetic uncalibrated parameters)."""
    enabled: bool = True
    input_polarity: int = 1
    coarse_gain: float = 1.0
    fine_gain: float = 1.0
    undershoot_fraction: float = 0.0
    undershoot_tau_s: float = 2e-6
    baseline_v: float = 0.0
    rail_v: float = 2.5
    response: PulseResponse = field(default_factory=PulseResponse)

    def __post_init__(self):
        if isinstance(self.response, dict): object.__setattr__(self, 'response', PulseResponse(**self.response))
        if not isinstance(self.response, PulseResponse): raise ValueError('Invalid pulse response')
        if self.response.model == 'rc' and self.undershoot_fraction:
            raise ValueError('RC coupling replaces the legacy undershoot; use undershoot_fraction=0')
        if type(self.enabled) is not bool:
            raise ValueError('Amplifier enabled must be boolean')
        if type(self.input_polarity) is not int or self.input_polarity not in (-1, 1):
            raise ValueError('input_polarity must be -1 or 1')
        finite(self.coarse_gain, 'coarse_gain', 0.0, 1000.0)
        finite(self.fine_gain, 'fine_gain', 0.0, 10.0)
        finite(self.undershoot_fraction, 'undershoot_fraction', 0.0, 0.8)
        finite(self.undershoot_tau_s, 'undershoot_tau_s', 1e-8, 1e-2)
        finite(self.baseline_v, 'baseline_v', -100.0, 100.0)
        finite(self.rail_v, 'rail_v', 0.001, 100.0)


@dataclass(frozen=True)
class Wiring:
    """Explicit virtual cable routing and reference scope tap."""
    c1_input: str = 'amp'
    c2_input: str = 'none'
    amp_input: str = 'attenuator'
    scope_tap: str = 'adc_c1'

    VALID_ADC_INPUTS = ('amp', 'pulser', 'attenuator', 'pmt', 'none')
    VALID_AMP_INPUTS = ('attenuator', 'pulser', 'pmt', 'none')
    VALID_TAPS = ('pulser', 'attenuator', 'pmt', 'amp', 'adc_c1', 'adc_c2')

    def __post_init__(self):
        if self.c1_input not in self.VALID_ADC_INPUTS:
            raise ValueError(f'c1_input must be one of {self.VALID_ADC_INPUTS}')
        if self.c2_input not in self.VALID_ADC_INPUTS:
            raise ValueError(f'c2_input must be one of {self.VALID_ADC_INPUTS}')
        if self.amp_input not in self.VALID_AMP_INPUTS:
            raise ValueError(f'amp_input must be one of {self.VALID_AMP_INPUTS}')
        if self.scope_tap not in self.VALID_TAPS:
            raise ValueError(f'scope_tap must be one of {self.VALID_TAPS}')


@dataclass(frozen=True)
class Noise:
    """Separate baseline RMS noise and explicit synthetic noise-trigger events."""
    baseline_rms_v: float = 0.0
    noise_events_enabled: bool = False
    noise_event_rate_hz: float = 0.0
    noise_event_amplitude_v: float = 0.05

    def __post_init__(self):
        if type(self.noise_events_enabled) is not bool:
            raise ValueError('noise_events_enabled must be boolean')
        finite(self.baseline_rms_v, 'baseline_rms_v', 0.0, 10.0)
        finite(self.noise_event_rate_hz, 'noise_event_rate_hz', 0.0, 100000.0)
        finite(self.noise_event_amplitude_v, 'noise_event_amplitude_v', 0.0, 10.0)


@dataclass(frozen=True)
class Equipment:
    """Full Stage 3 equipment bench state."""
    pulser: Pulser = field(default_factory=Pulser)
    attenuator: Attenuator = field(default_factory=Attenuator)
    amplifier: Amplifier = field(default_factory=Amplifier)
    wiring: Wiring = field(default_factory=Wiring)
    noise: Noise = field(default_factory=Noise)
    detector: Detector = field(default_factory=Detector)

    def __post_init__(self):
        if not isinstance(self.detector, Detector): raise ValueError('Invalid detector model')
        response = self.amplifier.response
        if response.model == 'rc':
            from .response import response_tail_ns, MAX_KERNEL_POINTS
            raw = 32*self.detector.pmt_decay_s if self.wiring.amp_input == 'pmt' else self.pulser.width_s
            if raw + response_tail_ns(response)*1e-9 > (MAX_KERNEL_POINTS-2)*response.step_s:
                raise ValueError('Input and RC response exceed bounded kernel size')
            if self.wiring.amp_input == 'pmt' and response.step_s > self.detector.pmt_rise_s/10:
                raise ValueError('Response grid needs at least 10 steps per PMT rise constant')

    @classmethod
    def from_dict(cls, values):
        values = dict(values)
        if 'detector' in values and isinstance(values['detector'], dict):
            values['detector'] = Detector(**values['detector'])
        if 'pulser' in values and isinstance(values['pulser'], dict):
            values['pulser'] = Pulser(**values['pulser'])
        if 'attenuator' in values and isinstance(values['attenuator'], dict):
            values['attenuator'] = Attenuator(**values['attenuator'])
        if 'amplifier' in values and isinstance(values['amplifier'], dict):
            values['amplifier'] = Amplifier(**values['amplifier'])
        if 'wiring' in values and isinstance(values['wiring'], dict):
            values['wiring'] = Wiring(**values['wiring'])
        if 'noise' in values and isinstance(values['noise'], dict):
            values['noise'] = Noise(**values['noise'])
        return cls(**values)


def patch_equipment(equipment, patch):
    if not isinstance(patch, dict) or set(patch)-{'pulser','attenuator','amplifier','wiring','noise','detector'}:
        raise ValueError('Unknown equipment section')
    changes = {}
    for key, fields in patch.items():
        if not isinstance(fields, dict): raise ValueError('Equipment patch sections must be objects')
        fields = dict(fields)
        if key == 'amplifier' and isinstance(fields.get('response'), dict):
            fields['response'] = replace(equipment.amplifier.response, **fields['response'])
        changes[key] = replace(getattr(equipment,key), **fields)
    return replace(equipment, **changes)


@dataclass(frozen=True)
class Timing:
    call_ms: float = 0.0
    configure_ms: float = 0.0
    arm_ms: float = 0.0
    transfer_ms: float = 0.0

    def __post_init__(self):
        for key, value in asdict(self).items():
            finite(value, key, 0, 60000)


@dataclass(frozen=True)
class Profile:
    schema_version: int = 1
    name: str = 'pulser-fixture'
    seed: int = 42
    source: Source = field(default_factory=Source)
    equipment: Equipment | None = None
    timing: Timing = field(default_factory=Timing)
    adc_bits: int = 14
    max_samples: int = 65536
    max_window_s: float = .1

    def __post_init__(self):
        if self.schema_version != 1:
            raise ValueError('Unsupported profile schema')
        if not isinstance(self.name, str) or not 1 <= len(self.name) <= 128:
            raise ValueError('Invalid profile name')
        if type(self.seed) is not int or not 0 <= self.seed < 2**63:
            raise ValueError('Invalid seed')
        if type(self.adc_bits) is not int or not 2 <= self.adc_bits <= 24:
            raise ValueError('Invalid ADC bits')
        if type(self.max_samples) is not int or not 64 <= self.max_samples <= 65536:
            raise ValueError('Invalid max_samples')
        finite(self.max_window_s, 'max_window_s', 1e-6, .1)

    def resolved_equipment(self) -> Equipment:
        """Return explicit Equipment, or derive one from legacy Source."""
        if self.equipment is not None:
            return self.equipment
        s = self.source
        return Equipment(
            pulser=Pulser(
                enabled=s.enabled, mode=s.mode, rate_hz=s.rate_hz,
                width_s=s.width_s, rise_s=s.rise_s, fall_s=s.fall_s,
                active_level_v=s.amplitude_v, idle_level_v=0.0, polarity=s.polarity,
            ),
            attenuator=Attenuator(enabled=True, attenuation_db=0.0),
            amplifier=Amplifier(
                enabled=True, input_polarity=1, coarse_gain=s.gain, fine_gain=1.0,
                undershoot_fraction=0.0, baseline_v=s.baseline_v, rail_v=s.analog_rail_v,
            ),
            wiring=Wiring(
                c1_input='amp' if s.wired_channel == 0 else 'none',
                c2_input='amp' if s.wired_channel == 1 else 'none',
                amp_input='attenuator',
                scope_tap='adc_c1' if s.wired_channel == 0 else 'adc_c2',
            ),
            noise=Noise(baseline_rms_v=s.noise_rms_v),
        )

    def to_dict(self):
        return asdict(self)

    @classmethod
    def from_dict(cls, values):
        values = dict(values)
        if 'source' in values and isinstance(values['source'], dict):
            values['source'] = Source(**values['source'])
        if 'equipment' in values and values['equipment'] is not None:
            values['equipment'] = Equipment.from_dict(values['equipment'])
        if 'timing' in values and isinstance(values['timing'], dict):
            values['timing'] = Timing(**values['timing'])
        return cls(**values)


PRESET_NAMES = (
    'pulser-fixture',
    'manual-pulser',
    'manual-linear',
    'legacy-c2',
    'quiet',
    'amplifier-saturation',
    'adc-overrange',
    'threshold-overload',
    'bipolar-demo',
    'scintillation-demo',
)


def preset(name='pulser-fixture', seed=42):
    if name not in PRESET_NAMES:
        raise ValueError(f'Unknown preset: {name}')
    if name in ('pulser-fixture', 'manual-pulser', 'legacy-c2', 'quiet'):
        source = Source(
            rate_hz=8500 if name == 'manual-pulser' else 100,
            wired_channel=1 if name == 'legacy-c2' else 0,
            enabled=name != 'quiet',
        )
        return Profile(name=name, seed=seed, source=source)

    if name == 'scintillation-demo':
        equip = Equipment(
            pulser=Pulser(enabled=False),
            detector=Detector(enabled=True, energy_distribution='uniform'),
            amplifier=Amplifier(input_polarity=-1, coarse_gain=400, rail_v=5,
                                response=PulseResponse(model='rc')),
            wiring=Wiring(amp_input='pmt',c1_input='amp',c2_input='none',scope_tap='adc_c1'),
        )
        source = Source(enabled=False,gain=400,analog_rail_v=5)
        return Profile(name=name,seed=seed,source=source,equipment=equip)

    if name == 'bipolar-demo':
        equip = Equipment(
            pulser=Pulser(rate_hz=100, active_level_v=1.15, width_s=1.3e-6,
                          rise_s=.9e-6, fall_s=.4e-6, amplitude_rms_fraction=.3),
            attenuator=Attenuator(attenuation_db=0),
            amplifier=Amplifier(undershoot_fraction=.8, undershoot_tau_s=3e-6, rail_v=5),
            wiring=Wiring(c1_input='amp', c2_input='none', amp_input='attenuator'),
            noise=Noise(baseline_rms_v=.008),
        )
        source = Source(rate_hz=100, amplitude_v=1.15, width_s=1.3e-6,
                        rise_s=.9e-6, fall_s=.4e-6, analog_rail_v=5, noise_rms_v=.008)
        return Profile(name=name, seed=seed, source=source, equipment=equip)

    if name == 'manual-linear':
        # 8.5 kHz, 1 us negative pulser, 10 dB attenuation, inverting amplifier -> positive ~1.58 V
        equip = Equipment(
            pulser=Pulser(enabled=True, mode='periodic', rate_hz=8500.0, width_s=1e-6,
                          rise_s=50e-9, fall_s=50e-9, active_level_v=1.0, polarity=-1),
            attenuator=Attenuator(enabled=True, attenuation_db=10.0),
            amplifier=Amplifier(enabled=True, input_polarity=-1, coarse_gain=5.0, fine_gain=1.0,
                                undershoot_fraction=0.12, undershoot_tau_s=2e-6, rail_v=5.0),
            wiring=Wiring(c1_input='amp', c2_input='none', amp_input='attenuator', scope_tap='adc_c1'),
            noise=Noise(baseline_rms_v=0.002),
        )
        source = Source(rate_hz=8500.0, amplitude_v=1.0, polarity=-1, gain=5.0, analog_rail_v=5.0, noise_rms_v=0.002)
        return Profile(name=name, seed=seed, source=source, equipment=equip)

    if name == 'amplifier-saturation':
        equip = Equipment(
            pulser=Pulser(enabled=True, mode='periodic', rate_hz=8500.0, width_s=1e-6,
                          active_level_v=1.0, polarity=-1),
            attenuator=Attenuator(enabled=True, attenuation_db=0.0),
            amplifier=Amplifier(enabled=True, input_polarity=-1, coarse_gain=10.0, fine_gain=1.0,
                                undershoot_fraction=0.15, rail_v=2.5),
            wiring=Wiring(c1_input='amp', c2_input='none', amp_input='attenuator', scope_tap='amp'),
        )
        source = Source(rate_hz=8500.0, amplitude_v=1.0, polarity=-1, gain=10.0, analog_rail_v=2.5)
        return Profile(name=name, seed=seed, source=source, equipment=equip)

    if name == 'adc-overrange':
        equip = Equipment(
            pulser=Pulser(enabled=True, mode='periodic', rate_hz=1000.0, width_s=1e-6,
                          active_level_v=4.0, polarity=1),
            attenuator=Attenuator(enabled=True, attenuation_db=0.0),
            amplifier=Amplifier(enabled=True, input_polarity=1, coarse_gain=1.0, fine_gain=1.0,
                                rail_v=10.0),
            wiring=Wiring(c1_input='amp', c2_input='none', amp_input='attenuator', scope_tap='adc_c1'),
        )
        source = Source(rate_hz=1000.0, amplitude_v=4.0, polarity=1, gain=1.0, analog_rail_v=10.0)
        return Profile(name=name, seed=seed, source=source, equipment=equip)

    # threshold-overload
    equip = Equipment(
        pulser=Pulser(enabled=True, mode='poisson', rate_hz=500.0, width_s=1e-6,
                      active_level_v=0.5, polarity=1),
        attenuator=Attenuator(enabled=True, attenuation_db=0.0),
        amplifier=Amplifier(enabled=True, input_polarity=1, coarse_gain=1.0, fine_gain=1.0, rail_v=2.5),
        wiring=Wiring(c1_input='amp', c2_input='none', amp_input='attenuator', scope_tap='adc_c1'),
        noise=Noise(baseline_rms_v=0.005, noise_events_enabled=True,
                    noise_event_rate_hz=2000.0, noise_event_amplitude_v=0.12),
    )
    source = Source(mode='poisson', rate_hz=500.0, amplitude_v=0.5, noise_rms_v=0.005)
    return Profile(name=name, seed=seed, source=source, equipment=equip)
