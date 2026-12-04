"""Bounded batch aggregation shared by CSV snapshots and headless views."""
import math
import numpy as np
from gma.analysis.statistics import Statistics
from gma.models import RunConfig


class Aggregate:
    def __init__(self, spec):
        self.stats = Statistics(RunConfig(histogram_edges_v=spec.histogram_edges_v,
                                         rate_bin_s=spec.rate_bin_s,
                                         rate_history_bins=spec.rate_history_bins))
        self.watermark = self.rows = self.accepted = self.rejected = 0

    def add(self, records):
        """Add ordered (sequence, elapsed or None, height or None, accepted) rows.

        Callers bound chunk size. Workspace depends on this chunk, never on the
        largest timestamp. All numeric validation precedes state mutation.
        """
        if not records:
            return
        valid = [row for row in records if row[3]]
        heights = np.asarray([r[2] for r in valid if r[2] is not None], dtype=float)
        times = np.asarray([r[1] for r in valid if r[1] is not None], dtype=float)
        self._add_values(heights, times)
        self._account(len(records), len(valid), records[-1][0])

    def add_events(self, events, watermark, *, timed=False):
        """CSV event objects without constructing a second tuple per row."""
        if not events:
            return
        if timed and any(event.elapsed_time_s is None for event in events):
            raise ValueError('rate analysis requires per-event elapsed timestamps')
        valid = [event for event in events if event.accepted]
        heights = np.fromiter((e.pulse_height_v for e in valid if e.pulse_height_v is not None), dtype=float)
        times = np.fromiter((e.elapsed_time_s for e in valid), dtype=float) if timed else np.empty(0)
        self._add_values(heights, times)
        self._account(len(events), len(valid), watermark)

    def _add_values(self, heights, times):
        if not np.isfinite(heights).all() or not np.isfinite(times).all():
            raise ValueError('batch values must be finite')
        stats = self.stats
        ids = counts = ()
        if times.size:
            if times[0] < stats.last_elapsed or np.any(times[1:] < times[:-1]):
                raise ValueError('event times must be nondecreasing')
            with np.errstate(over='ignore'):
                ratios = times / stats.config.rate_bin_s
            if not np.isfinite(ratios).all():
                raise ValueError('rate bin index exceeds finite floating-point range')
            # Avoid int64 wrap for otherwise valid large finite timestamps.
            if ratios[-1] < 2**63:
                ids, counts = np.unique(np.floor(ratios).astype(np.int64), return_counts=True)
            else:
                grouped = {}
                for ratio in ratios:
                    key = math.floor(float(ratio))
                    grouped[key] = grouped.get(key, 0) + 1
                ids, counts = tuple(grouped), tuple(grouped.values())
        if heights.size:
            stats.underflow += int(np.count_nonzero(heights < stats.edges[0]))
            stats.overflow += int(np.count_nonzero(heights >= stats.edges[-1]))
            inside = heights[(heights >= stats.edges[0]) & (heights < stats.edges[-1])]
            stats.counts += np.histogram(inside, bins=stats.edges)[0]
        for index, count in zip(ids, counts):
            index, count = int(index), int(count)
            if stats.rates and stats.rates[-1][0] == index:
                stats.rates[-1] = (index, stats.rates[-1][1] + count)
            else:
                stats.rates.append((index, count))
        if times.size:
            stats.last_elapsed = float(times[-1])

    def _account(self, rows, accepted, watermark):
        self.rows += rows
        self.accepted += accepted
        self.rejected += rows - accepted
        self.watermark = watermark
