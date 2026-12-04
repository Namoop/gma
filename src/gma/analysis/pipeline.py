"""One candidate event per capture. No multipulse detection or calibration."""

import numpy as np
from dataclasses import dataclass
from scipy.signal import butter, sosfilt

from gma.models import AcquisitionConfig, ProcessingConfig


def waveform_preview(samples: np.ndarray, maximum: int):
    if maximum == 1:
        return (float(samples[0]),), (0,)
    from gma.views.preview import preview
    return preview(samples, min(maximum, 8192))


@dataclass(frozen=True)
class AnalysisResult:
    height_v: float | None
    flags: tuple[str, ...]
    processed: np.ndarray | None


class Analyzer:
    def __init__(self, settings: ProcessingConfig, effective: AcquisitionConfig):
        self.settings = settings
        self.effective = effective
        self.sos = None
        if settings.bandpass_hz:
            self.sos = butter(settings.filter_order, settings.bandpass_hz,
                              btype="bandpass", fs=effective.sample_rate_hz, output="sos")

    def measure(self, samples: np.ndarray) -> tuple[float | None, tuple[str, ...]]:
        result = self.process(samples)
        return result.height_v, result.flags

    def process(self, samples: np.ndarray) -> AnalysisResult:
        if not np.isfinite(samples).all():
            return AnalysisResult(None, ("nonfinite_samples",), None)
        flags = []
        lower = self.effective.offset_v - self.effective.range_v / 2
        upper = self.effective.offset_v + self.effective.range_v / 2
        if np.any(samples <= lower) or np.any(samples >= upper):
            flags.append("possible_clipping")
        data = samples * self.settings.polarity
        if self.settings.height_mode == "baseline":
            data = data - np.mean(data[:self.settings.baseline_samples])
        if self.sos is not None:
            # Each independent record starts with zero filter state. Its transient
            # affects measured peaks; no calibration correction is implied.
            data = sosfilt(self.sos, data)
        if not np.isfinite(data).all():
            raise ArithmeticError("signal processing produced nonfinite samples")
        data.setflags(write=False)
        return AnalysisResult(float(np.max(data)), tuple(flags), data)
