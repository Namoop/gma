"""Virtual ADS digitizer: ADC quantization, clipping flags, and trigger comparator."""

import math
import numpy as np

from .electronics import channel_signal_spec, evaluate_tap
from .models import Equipment
from .response import support_ns


def quantize_channel(
    voltage: np.ndarray, offset: float, range_v: float, adc_bits: int
) -> tuple[np.ndarray, bool]:
    """Clip to ADC input range and quantize to adc_bits. Returns (samples, adc_clipped)."""
    low = offset - range_v / 2.0
    high = low + range_v
    adc_clipped = bool(np.any((voltage < low) | (voltage > high)))
    step = range_v / (2**adc_bits - 1)
    clipped = np.clip(voltage, low, high)
    quantized = low + np.round((clipped - low) / step) * step
    return quantized, adc_clipped


def check_trigger_crossing(
    event,
    when_ns: int,
    pulses: list,
    equip: Equipment,
    channel: int,
    level: float,
    slope: int,
    fs: float,
    offset: float,
    range_v: float,
) -> tuple[int | None, str]:
    """Determine if a pulse event triggers the digitizer comparator.

    Uses the exact same signal-chain specification as electronics.evaluate_tap.
    Returns (trigger_ns_or_None, reason_code).
    """
    route = equip.wiring.c1_input if channel == 0 else equip.wiring.c2_input
    if route == 'none':
        return None, 'unrouted_or_disabled'

    low = offset - range_v / 2.0
    high = offset + range_v / 2.0
    if not (low <= level <= high):
        return None, 'trigger_ineligible'

    total_scale, baseline, rail = channel_signal_spec(equip, channel, event.kind)
    eff_amp = event.amplitude * total_scale
    if eff_amp == 0.0:
        return None, 'trigger_ineligible'

    # Check if any other pulse (or its undershoot tail) overlaps this event's evaluation window
    span_ns = support_ns(event, equip.amplifier)
    if equip.amplifier.response.model == 'rc' or event.kind == 'detector' or any(p.response is not None and p.response.model == 'rc' for p in pulses):
        span_ns = max([span_ns] + [p.time_ns + support_ns(p,equip.amplifier) - when_ns for p in pulses])
    overlaps = any(
        p.id != event.id
        and p.time_ns <= when_ns + span_ns
        and p.time_ns + support_ns(p, equip.amplifier) >= when_ns
        for p in pulses
    )
    use_analytic = (
        not overlaps
        and event.kind != 'detector'
        and (event.response or equip.amplifier.response).model == 'legacy'
        and equip.amplifier.undershoot_fraction == 0.0
        and (not math.isfinite(rail) or abs(baseline) < rail)
    )

    if use_analytic:
        sign = 1 if eff_amp > 0 else -1
        relative = (level - baseline) * sign
        abs_amp = abs(eff_amp)
        rail_amp = rail - baseline * sign if math.isfinite(rail) else math.inf
        if not (0 < relative <= min(abs_amp, rail_amp)):
            return None, 'trigger_ineligible'
        leading = slope == 2 or slope == (0 if sign > 0 else 1)
        delay = (
            event.rise_ns * relative / abs_amp
            if leading
            else event.width_ns - event.fall_ns * relative / abs_amp
        )
        crossing = when_ns + math.ceil(delay)
        tick = 1e9 / fs
        crossing = math.ceil(crossing / tick) * tick
        return round(crossing), 'assigned_to_trigger'

    # Chunked ADC-clock comparator for overlapping pulses, undershoot tails, or baseline clipping
    tick_ns = 1e9 / fs
    start_tick = (math.floor(when_ns / tick_ns) - 1) * tick_ns
    end_ns = when_ns + span_ns + 2 * tick_ns
    total_ticks = max(3, int(math.ceil((end_ns - start_tick) / tick_ns)) + 1)
    tap = 'adc_c1' if channel == 0 else 'adc_c2'
    chunk_size = 16384
    prev_v = None
    offset_idx = 0
    while offset_idx < total_ticks:
        count = min(chunk_size, total_ticks - offset_idx)
        times = start_tick + np.arange(offset_idx, offset_idx + count, dtype=np.float64) * tick_ns
        voltages, _ = evaluate_tap(times, pulses, equip, tap, include_noise=False)
        if prev_v is not None:
            v_curr = voltages[0]
            rising = prev_v < level <= v_curr
            falling = prev_v > level >= v_curr
            if (slope == 0 and rising) or (slope == 1 and falling) or (slope == 2 and (rising or falling)):
                return round(times[0]), 'assigned_to_trigger'
        for i in range(1, len(voltages)):
            v_prev, v_curr = voltages[i - 1], voltages[i]
            rising = v_prev < level <= v_curr
            falling = v_prev > level >= v_curr
            if (slope == 0 and rising) or (slope == 1 and falling) or (slope == 2 and (rising or falling)):
                return round(times[i]), 'assigned_to_trigger'
        prev_v = voltages[-1]
        offset_idx += count
    return None, 'trigger_ineligible'
