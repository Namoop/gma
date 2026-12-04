import math
import numpy as np
import pytest
from gma.analysis.aggregation import Aggregate
from gma.models import RunConfig


@pytest.mark.parametrize('chunk', [1, 2, 7, 1000, 4096])
def test_batch_matches_independent_reference(chunk):
    cfg = RunConfig(histogram_edges_v=(-1, 0, .1, 1), rate_bin_s=.5, rate_history_bins=5)
    heights = [-2, -1, np.nextafter(0., -1.), 0, .1, np.nextafter(1., 0.), 1, 2, None]
    rows = [(i+1, i//2*.5, h, i != 3) for i,h in enumerate(heights)]
    rows += [(10, 1e12, None, True), (11, 1e12+.25, .2, True)]
    agg = Aggregate(cfg)
    for i in range(0,len(rows),chunk): agg.add(rows[i:i+chunk])
    expected = [0,0,0]; under = over = accepted = 0; rates = {}
    for _,t,h,ok in rows:
        if not ok: continue
        accepted += 1
        if h is not None:
            if h < -1: under += 1
            elif h >= 1: over += 1
            else:
                for j,(a,b) in enumerate(zip(cfg.histogram_edges_v,cfg.histogram_edges_v[1:])):
                    if a <= h < b: expected[j] += 1; break
        k = math.floor(t/.5); rates[k] = rates.get(k,0)+1
    assert tuple(agg.stats.counts) == tuple(expected)
    assert (agg.stats.underflow,agg.stats.overflow,agg.accepted,agg.rejected) == (under,over,accepted,1)
    for b in agg.stats.rate_snapshot(1e12+.25):
        assert b.count == rates.get(math.floor(b.start_s/.5),0)
        assert b.cps == b.count / b.exposure_s
    assert len(agg.stats.rates) <= 5


def test_large_bin_ids_do_not_wrap_and_invalid_batches_are_atomic():
    agg=Aggregate(RunConfig())
    agg.add([(1,1e20,.5,True),(2,1e20,.5,True)])
    assert list(agg.stats.rates) == [(10**20,2)]
    before=agg.stats.counts.copy()
    with pytest.raises(ValueError,match='nondecreasing'): agg.add([(3,0,.3,True)])
    np.testing.assert_array_equal(before,agg.stats.counts)
    with pytest.raises(ValueError,match='finite'): agg.add([(3,1e20,float('nan'),True)])
    assert agg.rows == 2


def test_csv_event_adapter_keeps_missing_and_rejected_values_distinct():
    from gma.storage.csv import ImportedEvent
    agg=Aggregate(RunConfig(histogram_edges_v=(0,.5,1)))
    rows=[ImportedEvent(0,None),ImportedEvent(.1,.5),ImportedEvent(.2,None,accepted=False)]
    agg.add_events(rows,3,timed=True)
    assert (agg.rows,agg.accepted,agg.rejected)==(3,2,1)
    assert tuple(agg.stats.counts)==(0,1)
    assert agg.stats.rate_snapshot(1)[0].count==2
    with pytest.raises(ValueError,match='per-event'):
        agg.add_events([ImportedEvent(None,.5)],4,timed=True)
    assert agg.rows==3
