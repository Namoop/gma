"""Analog signal chain: attenuator, shaping amplifier with undershoot/rails, and routing."""

import math
import numpy as np

from .models import Equipment
from .response import pmt_shape, shaped_signal, support_ns


def _trapezoid_shape(age_ns: np.ndarray, width_ns: int, rise_ns: int, fall_ns: int) -> np.ndarray:
    return np.minimum(
        np.clip(age_ns / rise_ns, 0.0, 1.0),
        np.clip((width_ns - age_ns) / fall_ns, 0.0, 1.0),
    )


def _undershoot_shape(age_ns: np.ndarray, width_ns: int, fall_ns: int, tau_ns: float) -> np.ndarray:
    post = age_ns - width_ns
    mask = post > 0.0
    out = np.zeros_like(age_ns, dtype=np.float64)
    if not np.any(mask):
        return out
    p = post[mask]
    rise_tail = 1.0 - np.exp(-p / max(1.0, float(fall_ns)))
    out[mask] = -np.exp(-p / max(1.0, tau_ns)) * rise_tail
    return out


def channel_signal_spec(equip: Equipment, channel: int, event_kind: str) -> tuple[float, float, float]:
    """Gain/baseline/rails at the selected ADC input; noise events enter at ADC."""
    route = equip.wiring.c1_input if channel == 0 else equip.wiring.c2_input
    if route == 'none': return 0.0, equip.amplifier.baseline_v, math.inf
    att = 10**(-equip.attenuator.attenuation_db/20) if equip.attenuator.enabled else 1.0
    if route == 'amp':
        amp = equip.amplifier
        src = equip.wiring.amp_input
        scale = att if src == 'attenuator' else 1.0
        idle = equip.pulser.idle_level_v if src in ('pulser','attenuator') else 0.0
        if amp.response.model == 'rc' and amp.response.ac_coupled: idle = 0.0
        gain = amp.input_polarity*amp.coarse_gain*amp.fine_gain
        baseline = np.clip(amp.baseline_v + idle*scale*gain if amp.enabled else amp.baseline_v,-amp.rail_v,amp.rail_v)
        if event_kind == 'noise': return 1.0,float(baseline),math.inf
        eligible = src != 'none' and event_kind == ('detector' if src == 'pmt' else 'signal')
        return (scale*gain if amp.enabled and eligible else 0.0),float(baseline),amp.rail_v
    idle = 0.0 if route == 'pmt' else equip.pulser.idle_level_v
    scale = att if route == 'attenuator' else 1.0
    expected = 'detector' if route == 'pmt' else 'signal'
    return (1.0 if event_kind == 'noise' else scale if event_kind == expected else 0.0),idle*scale,math.inf


def evaluate_tap(
    times_ns: np.ndarray,
    pulses: list,
    equip: Equipment,
    tap: str,
    seed: int = 42,
    frame_seq: int = 0,
    when_ns: int = 0,
    include_noise: bool = True,
) -> tuple[np.ndarray, dict]:
    """Evaluate voltage array at a specific tap ('pulser', 'attenuator', 'amp', 'adc_c1', 'adc_c2').

    Returns (voltage_array, flags_dict) where flags_dict reports analog_clipped and undershoot_present.
    """
    n = len(times_ns)
    t0, t1 = times_ns[0], times_ns[-1]
    flags = {'analog_clipped': False, 'undershoot_present': False}

    def raw_shape(ev, age):
        if ev.kind == 'detector':
            return pmt_shape(age, ev.rise_ns, ev.decay_ns)*(age <= ev.width_ns)
        return _trapezoid_shape(age, ev.width_ns, ev.rise_ns, ev.fall_ns)

    def sum_signal_pulses(idle_v: float, scale: float, kind='signal') -> np.ndarray:
        arr = np.full(n, idle_v * scale, dtype=np.float64)
        for ev in pulses:
            if ev.kind != kind:
                continue
            if ev.time_ns > t1 or ev.time_ns + ev.width_ns < t0:
                continue
            age = times_ns - ev.time_ns
            arr += (ev.amplitude * scale) * raw_shape(ev, age)
        return arr

    def sum_noise_events() -> np.ndarray:
        arr = np.zeros(n, dtype=np.float64)
        for ev in pulses:
            if ev.kind != 'noise':
                continue
            if ev.time_ns > t1 or ev.time_ns + ev.width_ns < t0:
                continue
            age = times_ns - ev.time_ns
            arr += ev.amplitude * _trapezoid_shape(age, ev.width_ns, ev.rise_ns, ev.fall_ns)
        return arr

    if tap == 'pmt':
        return sum_signal_pulses(0.0, 1.0, 'detector'), flags

    if tap == 'pulser':
        return sum_signal_pulses(equip.pulser.idle_level_v, 1.0), flags

    att_factor = 10.0 ** (-equip.attenuator.attenuation_db / 20.0) if equip.attenuator.enabled else 1.0
    if tap == 'attenuator':
        return sum_signal_pulses(equip.pulser.idle_level_v, att_factor), flags

    def eval_amp() -> np.ndarray:
        amp = equip.amplifier
        if not amp.enabled:
            v_off = np.full(n, amp.baseline_v, dtype=np.float64)
            if np.any(np.abs(v_off) > amp.rail_v):
                flags['analog_clipped'] = True
            return np.clip(v_off, -amp.rail_v, amp.rail_v)
        gain = amp.input_polarity * amp.coarse_gain * amp.fine_gain
        src_route = equip.wiring.amp_input
        if src_route == 'none':
            raw = np.zeros(n, dtype=np.float64)
        else:
            scale = att_factor if src_route == 'attenuator' else 1.0
            idle = equip.pulser.idle_level_v if src_route != 'pmt' else 0.0
            if amp.response.model == 'rc' and amp.response.ac_coupled: idle = 0.0
            raw = np.full(n, idle * scale, dtype=np.float64)
            tau_ns = amp.undershoot_tau_s * 1e9
            max_tail_ns = 6.0 * tau_ns if amp.undershoot_fraction > 0 else 0.0
            for ev in pulses:
                if ev.kind != ('detector' if src_route == 'pmt' else 'signal'):
                    continue
                if ev.time_ns > t1 or ev.time_ns + support_ns(ev, amp) < t0:
                    continue
                age = times_ns - ev.time_ns
                response = ev.response or amp.response
                if response.model == 'rc':
                    shape = shaped_signal(age, ev, amp)
                    flags['undershoot_present'] |= bool(response.ac_coupled and np.any(shape < -1e-9))
                else:
                    shape = raw_shape(ev, age)
                if response.model == 'legacy' and amp.undershoot_fraction > 0:
                    us = _undershoot_shape(age, ev.width_ns, ev.fall_ns, tau_ns)
                    if np.any(us != 0.0):
                        flags['undershoot_present'] = True
                    shape = shape + amp.undershoot_fraction * us
                raw += (ev.amplitude * scale) * shape
        v = amp.baseline_v + raw * gain
        if np.any(np.abs(v) > amp.rail_v):
            flags['analog_clipped'] = True
        return np.clip(v, -amp.rail_v, amp.rail_v)

    if tap == 'amp':
        return eval_amp(), flags

    # adc_c1 or adc_c2
    channel = 0 if tap == 'adc_c1' else 1
    route = equip.wiring.c1_input if channel == 0 else equip.wiring.c2_input
    if route == 'amp':
        v = eval_amp() + sum_noise_events()
    elif route == 'pmt':
        v = sum_signal_pulses(0.0, 1.0, 'detector') + sum_noise_events()
    elif route == 'attenuator':
        v = sum_signal_pulses(equip.pulser.idle_level_v, att_factor) + sum_noise_events()
    elif route == 'pulser':
        v = sum_signal_pulses(equip.pulser.idle_level_v, 1.0) + sum_noise_events()
    else:
        v = np.full(n, equip.amplifier.baseline_v, dtype=np.float64)

    if include_noise and equip.noise.baseline_rms_v > 0:
        rng = np.random.default_rng(
            np.random.SeedSequence([seed, frame_seq, channel, when_ns & 0xFFFFFFFF, when_ns >> 32, 2])
        )
        v = v + rng.normal(0.0, equip.noise.baseline_rms_v, n)
    return v, flags


def evaluate_tap_history(
    times_ns: np.ndarray,
    pulses: list,
    history: list[tuple[int, Equipment]],
    tap: str,
    seed: int,
    frame_seq: int,
    include_noise: bool = True,
) -> tuple[np.ndarray, dict]:
    """Evaluate voltage at any tap across piecewise-constant Equipment history."""
    voltage = np.zeros(len(times_ns), dtype=np.float64)
    combined_flags = {'analog_clipped': False, 'undershoot_present': False}
    for index, (when, equip) in enumerate(history):
        end = history[index + 1][0] if index + 1 < len(history) else math.inf
        mask = (times_ns >= when) & (times_ns < end)
        if not np.any(mask):
            continue
        sub_v, sub_flags = evaluate_tap(
            times_ns[mask], pulses, equip, tap, seed=seed, frame_seq=frame_seq,
            when_ns=when, include_noise=include_noise,
        )
        voltage[mask] = sub_v
        combined_flags['analog_clipped'] |= sub_flags['analog_clipped']
        combined_flags['undershoot_present'] |= sub_flags['undershoot_present']
    return voltage, combined_flags


def evaluate_channel_history(
    times_ns: np.ndarray,
    pulses: list,
    history: list[tuple[int, Equipment]],
    channel: int,
    seed: int,
    frame_seq: int,
) -> tuple[np.ndarray, dict]:
    """Evaluate analog voltage at ADC channel input across piecewise-constant Equipment history."""
    tap = 'adc_c1' if channel == 0 else 'adc_c2'
    return evaluate_tap_history(times_ns, pulses, history, tap, seed, frame_seq, include_noise=True)
