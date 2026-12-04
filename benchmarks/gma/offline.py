"""Headless CSV/API/ViewService timings with an explicit scalar reference."""
import argparse
from pathlib import Path
import sys
import tempfile
import tracemalloc
import csv
import numpy as np
ROOT=Path(__file__).resolve().parents[2]
sys.path.insert(0,str(ROOT));sys.path.insert(0,str(ROOT/'src'))
from benchmarks.gma.common import environment, measure, save
from gma.api import open_csv
from gma.analysis.statistics import Statistics
from gma.models import RunConfig
from gma.views.models import ViewSpec, RequestToken
from gma.views.service import ViewService


def reference(dataset, config, duration):
    stats=Statistics(config)
    for row in dataset.events:
        if row.accepted:
            if row.pulse_height_v is not None: stats.add_height(row.pulse_height_v)
            if duration is not None: stats.add_time(row.elapsed_time_s)
    return tuple(map(int,stats.counts)),stats.underflow,stats.overflow,stats.rate_snapshot(duration or 0)


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('files',nargs='*',type=Path);p.add_argument('--repeats',type=int,default=11)
    p.add_argument('--generate-rows',type=int,nargs='*',default=[],help='Temporary seeded scaling fixtures, max 250000 rows each')
    p.add_argument('--duration',type=float,help='Known exposure; omitted means histogram-only')
    p.add_argument('--output',type=Path,required=True);a=p.parse_args()
    if a.repeats<1 or any(not 1<=n<=250000 for n in a.generate_rows):p.error('Invalid repetitions or generated row count')
    if not a.files and not a.generate_rows:p.error('Provide files or --generate-rows')
    temporary=tempfile.TemporaryDirectory(prefix='gma-offline-scale-')
    for rows in a.generate_rows:
        path=Path(temporary.name)/f'seed42-{rows}.csv'
        rng=np.random.default_rng(42)
        with path.open('w',newline='') as handle:
            writer=csv.writer(handle);writer.writerow(['elapsed_time_s','pulse_height_V'])
            writer.writerows((i*.001,float(h)) for i,h in enumerate(rng.uniform(-.1,1.1,rows)))
        a.files.append(path)
    report={'environment':environment(),'benchmark':'offline','warmup_excluded':True,'files':[]}
    for path in a.files:
        dataset=open_csv(path);cfg=RunConfig()
        expected=reference(dataset,cfg,a.duration)
        snap=dataset.snapshot(cfg,duration_s=a.duration)
        assert (snap.histogram_counts,snap.underflow,snap.overflow,snap.rate_bins)==expected
        service=ViewService()
        entry={'path':str(path),'sha256':dataset.sha256,'rows':len(dataset.events),'duration_s':a.duration}
        try:
            desc=service.open_source(path).result(30)
            if a.duration is not None:service.set_duration(desc.source,a.duration).result(10)
            spec=ViewSpec(kind='histogram')
            def view():return service.request_view(desc.source,spec,RequestToken(desc.source.source_id,'histogram')).result(30)
            def fresh_view():
                fresh=ViewService()
                try:
                    d=fresh.open_source(path).result(30)
                    if a.duration is not None:fresh.set_duration(d.source,a.duration).result(10)
                    return fresh.request_view(d.source,spec,RequestToken(d.source.source_id,'histogram')).result(30)
                finally:fresh.shutdown()
            entry.update(parse=measure(lambda:open_csv(path),a.repeats),
                         scalar_reference=measure(lambda:reference(dataset,cfg,a.duration),a.repeats),
                         batch_snapshot=measure(lambda:dataset.snapshot(cfg,duration_s=a.duration),a.repeats),
                         source_open_and_first_view=measure(fresh_view,a.repeats),
                         cached_view=measure(view,a.repeats))
            assert view().snapshot.histogram_counts==snap.histogram_counts
            rate_spec=ViewSpec(kind='rate')
            def rate_view():return service.request_view(desc.source,rate_spec,RequestToken(desc.source.source_id,'rate')).result(30)
            entry['cached_rate_view']=measure(rate_view,a.repeats)
            assert rate_view().snapshot.rate_bins==snap.rate_bins
            revision=0
            def changed_view():
                nonlocal revision
                revision+=1
                changed=ViewSpec(kind='histogram',histogram_edges_v=tuple(np.linspace(0,1,101+revision)))
                token=RequestToken(desc.source.source_id,'histogram',revision=revision)
                return service.request_view(desc.source,changed,token).result(30)
            entry['changed_bin_uncached_view']=measure(changed_view,a.repeats)
            tracemalloc.start()
            dataset.snapshot(cfg,duration_s=a.duration)
            _,entry['snapshot_traced_peak_bytes']=tracemalloc.get_traced_memory()
            tracemalloc.stop()
            entry['memory_note']='Separate untimed trace; excludes source bytes/events already retained and may exclude native allocations'
            entry['generated_seed']=42 if path.parent==Path(temporary.name) else None
            service.release_source(desc.source)
        finally:service.shutdown()
        report['files'].append(entry)
    save(a.output,report)
    temporary.cleanup()
    for e in report['files']:
        print(e['path'],{k:round(e[k]['median_wall_s']*1000,3) for k in ('parse','scalar_reference','batch_snapshot','source_open_and_first_view','cached_view')})

if __name__=='__main__':main()
