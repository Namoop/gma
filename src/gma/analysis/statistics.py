"""Incremental, bounded display statistics. Call under the session lock."""

from collections import deque
import math

import numpy as np

from gma.models import RateBin, RunConfig


class Statistics:
    def __init__(self, config: RunConfig):
        self.config = config
        self.edges = np.asarray(config.histogram_edges_v)
        self.counts = np.zeros(len(self.edges) - 1, dtype=np.int64)
        self.underflow = self.overflow = 0
        self.rates: deque[tuple[int, int]] = deque(maxlen=config.rate_history_bins)
        self.last_elapsed = 0.0

    def add(self, elapsed: float, height: float):
        self.add_time(elapsed)
        self.add_height(height)

    def add_height(self, height: float):
        # Every histogram bin is half-open, including the last bin.
        index = int(np.searchsorted(self.edges, height, side="right")) - 1
        if index < 0:
            self.underflow += 1
        elif index >= len(self.counts):
            self.overflow += 1
        else:
            self.counts[index] += 1

    def add_time(self, elapsed: float):
        if elapsed < self.last_elapsed:
            raise ValueError("event times must be nondecreasing")
        self.last_elapsed = elapsed
        bin_id = math.floor(elapsed / self.config.rate_bin_s)
        if self.rates and self.rates[-1][0] == bin_id:
            self.rates[-1] = (bin_id, self.rates[-1][1] + 1)
        else:
            self.rates.append((bin_id, 1))

    def rate_snapshot(self, elapsed: float) -> tuple[RateBin, ...]:
        if elapsed <= 0:
            return ()
        width = self.config.rate_bin_s
        current = math.floor(elapsed / width)
        first = max(0, current - self.config.rate_history_bins + 1)
        counts = dict(self.rates)
        result = []
        for bin_id in range(first, current + 1):
            start = bin_id * width
            exposure = min(width, elapsed - start)
            if exposure <= 0:
                continue
            count = counts.get(bin_id, 0)
            result.append(RateBin(start, exposure, count, count / exposure, exposure < width))
        return tuple(result)
