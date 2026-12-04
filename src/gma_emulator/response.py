"""Causal effective PMT/RC response kernels; no GUI or SciPy dependency.

RC transfer: (1+s*tau_s)^(-n), optionally multiplied by
s*tau_c/(1+s*tau_c). Parameters describe an uncalibrated effective chain.
"""
from functools import lru_cache
import math
import numpy as np

MAX_KERNEL_POINTS = 131072


def _pmt_characteristics(rise_ns, decay_ns):
    delta = (decay_ns-rise_ns)/(rise_ns*decay_ns)
    peak_t = math.log1p((decay_ns-rise_ns)/rise_ns)/delta
    peak = math.exp(-peak_t/decay_ns)*(-math.expm1(-peak_t*delta))
    return delta, peak


def pmt_shape(age_ns, rise_ns, decay_ns):
    """Unit-peak positive double exponential; stable even for close constants."""
    age = np.asarray(age_ns,dtype=float)
    t = np.maximum(age,0.0)
    delta, peak = _pmt_characteristics(rise_ns,decay_ns)
    return np.exp(-t/decay_ns)*(-np.expm1(-t*delta))/peak*(age>=0)


def pmt_peak_v(charge_c, load_ohm, rise_ns, decay_ns):
    _,peak = _pmt_characteristics(rise_ns,decay_ns)
    return -charge_c*load_ohm/((decay_ns-rise_ns)*1e-9)*peak


def response_tail_ns(response):
    if response.model == 'legacy':
        return 0
    return math.ceil(max((32+2*response.order)*response.shaping_tau_s,
                         32*response.coupling_tau_s if response.ac_coupled else 0)*1e9)


def support_ns(event, amplifier):
    response = event.response or amplifier.response
    if response.model == 'rc':
        return event.width_ns + response_tail_ns(response)
    return event.width_ns + (round(6*amplifier.undershoot_tau_s*1e9)
                             if amplifier.undershoot_fraction else 0)


def _convolve(a, b, count):
    length = 1 << (len(a)+len(b)-2).bit_length()
    return np.fft.irfft(np.fft.rfft(a,length)*np.fft.rfft(b,length),length)[:count]


@lru_cache(maxsize=16)
def _kernel(kind, width_ns, rise_ns, fall_ns, decay_ns, response):
    dt = response.step_s
    stop = width_ns*1e-9 + response_tail_ns(response)*1e-9
    size = math.ceil(stop/dt)+1
    if size > MAX_KERNEL_POINTS:
        raise ValueError('RC response exceeds bounded kernel size; shorten support or select a valid coarser step')
    t = np.arange(size)*dt
    if kind == 'detector':
        raw = pmt_shape(t*1e9,rise_ns,decay_ns)
    else:
        raw = np.minimum(np.clip(t*1e9/rise_ns,0,1),np.clip((width_ns-t*1e9)/fall_ns,0,1))
    # Sample the causal n-pole RC impulse and normalize its discrete DC gain.
    scaled = t/response.shaping_tau_s
    weights = scaled**(response.order-1)*np.exp(-scaled)
    weights /= weights.sum()
    shaped = _convolve(raw,weights,size)
    if response.ac_coupled:
        # Cell-integrated exponential avoids a first-sample rectangular-rule
        # error in the high-pass subtraction. Its infinite sum is exactly one.
        decay = np.exp(-t/response.coupling_tau_s)*(-math.expm1(-dt/response.coupling_tau_s))
        shaped -= _convolve(shaped,decay,size)
    shaped[0] = 0.0  # remove FFT roundoff at the causal boundary
    shaped.setflags(write=False)
    return shaped


def shaped_signal(age_ns, event, amplifier):
    response = event.response or amplifier.response
    kernel = _kernel(event.kind,event.width_ns,event.rise_ns,event.fall_ns,
                     event.decay_ns,response)
    coordinates = np.asarray(age_ns,dtype=float)/(response.step_s*1e9)
    # No ADC-rate-dependent filter state; arbitrary readout grids sample the
    # same fixed analog kernel. Outside finite support the residual is zero.
    return np.interp(coordinates,np.arange(len(kernel)),kernel,left=0,right=0)


def clear_cache():
    _kernel.cache_clear()


def cache_info():
    return _kernel.cache_info()
