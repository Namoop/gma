import hashlib

import pytest

from gma.api import open_csv


def test_height_only_import_export_preserves_every_row_and_source(tmp_path, config):
    source = tmp_path / "source.csv"
    raw = b"pulse_height_V\r\n0.25\r\n0.75\r\n"
    source.write_bytes(raw)
    dataset = open_csv(source)
    snapshot = dataset.snapshot(config)
    assert snapshot.histogram_counts == (1, 1)
    assert snapshot.elapsed_time_s is None
    assert snapshot.rate_bins == ()
    assert dataset.sha256 == hashlib.sha256(raw).hexdigest()
    assert snapshot.status.committed == 2
    assert dataset.export_csv(tmp_path / "export.csv") == 2
    assert (tmp_path / "export.csv").read_bytes() == raw
    with pytest.raises(ValueError, match="per-event"):
        dataset.snapshot(config, duration_s=10)


def test_csv_rates_require_explicit_exposure_and_advance_through_silence(tmp_path, config):
    path = tmp_path / "rate.csv"
    path.write_text("elapsed_time_s\n0.1\n0.2\n1.0\n")
    dataset = open_csv(path)
    assert dataset.snapshot(config).rate_bins == ()
    snapshot = dataset.snapshot(config, duration_s=3)
    assert [(b.count, b.cps) for b in snapshot.rate_bins] == [(2, 2), (1, 1), (0, 0)]
    with pytest.raises(ValueError, match="last event"):
        dataset.snapshot(config, duration_s=0.5)


def test_csv_analysis_size_limit_and_no_source_overwrite(tmp_path):
    path = tmp_path / "source.csv"
    path.write_text("pulse_height_V\n0.5\n")
    with pytest.raises(ValueError, match="input limit"):
        open_csv(path, max_bytes=10)
    dataset = open_csv(path)
    with pytest.raises(ValueError, match="different from the source"):
        dataset.export_csv(path)


def test_malformed_csv_quoting_is_rejected(tmp_path):
    path = tmp_path / "malformed.csv"
    path.write_text('pulse_height_V\n"0.5\n')
    with pytest.raises(ValueError, match="malformed CSV"):
        open_csv(path)


def test_empty_timed_csv_with_known_exposure_has_zero_rate(tmp_path, config):
    path = tmp_path / "silent.csv"
    path.write_text("elapsed_time_s\n")
    snapshot = open_csv(path).snapshot(config, duration_s=3)
    assert snapshot.status.accepted == 0
    assert [(b.count, b.cps) for b in snapshot.rate_bins] == [(0, 0), (0, 0), (0, 0)]


@pytest.mark.parametrize('name', ['B_2026-11-03.csv','C_2026-11-05.csv','D_2026-11-12.csv'])
def test_real_co60_batch_counts_match_independent_histogram_and_rate_reference(name):
    from collections import Counter
    import math
    from pathlib import Path
    import numpy as np
    from gma.models import RunConfig
    path=Path(__file__).resolve().parents[2]/'legacy/rate_count/analysis/corrected_sessions'/name
    if not path.exists():pytest.skip('Optional real-data fixture is absent')
    dataset=open_csv(path)
    cfg=RunConfig(rate_bin_s=30,rate_history_bins=100)
    duration=dataset.events[-1].elapsed_time_s
    snapshot=dataset.snapshot(cfg,duration_s=duration)
    heights=np.array([event.pulse_height_v for event in dataset.events])
    expected=np.histogram(heights[(heights>=0)&(heights<1)],bins=cfg.histogram_edges_v)[0]
    assert snapshot.histogram_counts==tuple(expected)
    counts=Counter(math.floor(event.elapsed_time_s/30) for event in dataset.events)
    assert snapshot.status.accepted==len(dataset.events)
    for bin_ in snapshot.rate_bins:
        assert bin_.count==counts[math.floor(bin_.start_s/30)]
        assert bin_.cps==bin_.count/bin_.exposure_s
