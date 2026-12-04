"""Measure current WAL/FULL per-capture storage on an explicitly chosen filesystem."""
import argparse
from datetime import datetime,timezone
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import time
ROOT=Path(__file__).resolve().parents[2]
sys.path.insert(0,str(ROOT));sys.path.insert(0,str(ROOT/'src'))
import numpy as np
from benchmarks.gma.common import environment,save
from gma.models import RunConfig,AcquisitionConfig,Event
from gma.storage.run_store import RunStore


def mount_info(path):
    candidates=[]
    for line in Path('/proc/mounts').read_text().splitlines():
        fields=line.split();target=fields[1].replace('\\040',' ')
        if str(path)==target or str(path).startswith(target.rstrip('/')+'/'):
            candidates.append((len(target),{'device':fields[0],'mount':target,'type':fields[2],'options':fields[3]}))
    return max(candidates,key=lambda row:row[0])[1] if candidates else {}


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--directory',type=Path,required=True)
    p.add_argument('--events',type=int,default=1000);p.add_argument('--repeats',type=int,default=3)
    p.add_argument('--samples',type=int,nargs='+',default=[500,4096])
    p.add_argument('--output',type=Path,required=True);a=p.parse_args()
    if not 1<=a.events<=100000 or a.repeats<1 or any(not 2<=n<=65536 for n in a.samples):p.error('Invalid bounds')
    a.directory.mkdir(parents=True,exist_ok=True)
    report={'environment':environment(),'benchmark':'storage','filesystem':mount_info(a.directory.resolve()),
            'policy':'WAL/FULL, transaction per capture; no relaxed durability','runs':[]}
    try:
        for size in a.samples:
            for retain in (False,True):
                for repetition in range(-1,a.repeats):
                    with tempfile.TemporaryDirectory(prefix='gma-store-',dir=a.directory) as tmp:
                        cfg=RunConfig(acquisition=AcquisitionConfig(buffer_samples=size),retain_waveforms=retain)
                        path=Path(tmp)/'run.sqlite';stamp=datetime.now(timezone.utc).isoformat()
                        store=RunStore(path,f'storage-{repetition}',cfg,cfg.acquisition,stamp)
                        data=np.zeros(size);data[size//2]=.5
                        samples=[];wall,cpu=time.perf_counter(),time.process_time()
                        try:
                            for seq in range(1,a.events+1):
                                event=Event(seq,seq/1000,stamp,'host_receipt',.5,())
                                start=time.perf_counter();store.append(event,data if retain else None)
                                samples.append(time.perf_counter()-start)
                            elapsed=time.perf_counter()-wall;cpu_elapsed=time.process_time()-cpu
                            count=store.connection.execute('SELECT COUNT(*) FROM events').fetchone()[0]
                            assert count==a.events
                        finally:store.close()
                        with sqlite3.connect(path) as db:
                            assert db.execute('SELECT COUNT(*) FROM events').fetchone()[0]==a.events
                        if repetition>=0:
                            report['runs'].append({'repetition':repetition,'samples_per_capture':size,'retain_waveforms':retain,
                                'committed':count,'wall_s':elapsed,'cpu_s':cpu_elapsed,'committed_per_s':count/elapsed,
                                'append_samples_s':samples,'median_append_s':float(np.median(samples)),
                                'p95_append_s':float(np.percentile(samples,95))})
                            save(a.output,report)
                            print(size,retain,repetition,round(count/elapsed),flush=True)
    finally:save(a.output,report)

if __name__=='__main__':main()
