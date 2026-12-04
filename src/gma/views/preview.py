"""Display-only vectorized min/max reduction; analysis uses complete records."""

import numpy as np


def envelope_indices(samples: np.ndarray, maximum: int) -> np.ndarray:
    if type(maximum) is not int or maximum < 2 or maximum > 8192:
        raise ValueError("preview point budget must be between 2 and 8192")
    size = len(samples)
    if size <= maximum:
        return np.arange(size, dtype=np.int64)
    if maximum < 4:
        return np.array([0, size - 1], dtype=np.int64)
    interior = np.asarray(samples[1:-1])
    has_missing = not np.isfinite(interior).all()
    budget = 3 if has_missing and maximum >= 5 else 2
    buckets = max(1, (maximum - 2) // budget)
    width = (len(interior) + buckets - 1) // buckets
    count = (len(interior) + width - 1) // width
    padded = np.full(count*width, np.nan)
    padded[:len(interior)] = interior
    blocks = padded.reshape(count, width)
    positions = np.arange(count*width).reshape(count, width)
    exists = positions < len(interior)
    finite = np.isfinite(blocks) & exists
    starts = np.arange(count)*width
    low = starts + np.argmin(np.where(finite, blocks, np.inf), axis=1)
    high = starts + np.argmax(np.where(finite, blocks, -np.inf), axis=1)
    selected = [low, high]
    if has_missing:
        missing = ~np.isfinite(blocks) & exists
        missing_rows = np.any(missing, axis=1)
        missing_indices = starts[missing_rows] + np.argmax(missing[missing_rows], axis=1)
        if maximum >= 5:
            selected.append(missing_indices)
        elif missing_indices.size:
            # A four-point budget can retain one gap and one extreme only.
            candidates = np.flatnonzero(np.isfinite(interior))
            extreme = candidates[np.argmax(np.abs(interior[candidates]))] if candidates.size else 0
            selected = [missing_indices[:1], np.array([extreme])]
    indices = np.unique(np.concatenate(selected))
    indices = indices[indices < len(interior)] + 1
    return np.concatenate(([0], indices, [size-1])).astype(np.int64)


def preview(samples: np.ndarray, maximum: int):
    indices = envelope_indices(samples, maximum)
    return tuple(map(float, samples[indices])), tuple(map(int, indices))
