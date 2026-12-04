"""Isolated headless DWF acquisition/polling benchmark; never native hardware."""
import argparse
from collections import deque
from contextlib import contextmanager
from dataclasses import asdict
import os
import resource
from pathlib import Path
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from unittest.mock import patch
ROOT=Path(__file__).resolve().parents[2]
sys.path.insert(0,str(ROOT));sys.path.insert(0,str(ROOT/'src'));sys.path.insert(0,str(ROOT/'legacy'))
import numpy as np
from benchmarks.gma.common import environment, save
from gma.devices.waveforms import WaveFormsDevice
from gma.models import AcquisitionConfig, RunConfig
from gma.cli import record
from gma_emulator.control import command
from gma_emulator.dwf_adapter import connect


@contextmanager
def isolated_service():
    with tempfile.TemporaryDirectory(prefix='gma-perf-') as tmp:
        endpoint=str(Path(tmp)/'bench.sock')
        with tempfile.TemporaryFile(mode='w+') as log:
            proc=subprocess.Popen([sys.executable,'-m','gma_emulator.server','--endpoint',endpoint],
                env={**os.environ,'PYTHONPATH':str(ROOT/'src')},stdout=log,stderr=log)
            try:
                deadline=time.monotonic()+5
                while not Path(endpoint).is_socket():
                    if proc.poll() is not None or time.monotonic()>deadline:
                        log.seek(0);raise RuntimeError('Service failed: '+log.read())
                    time.sleep(.01)
                yield endpoint,Path(tmp)
            finally:
                proc.terminate()
                try:proc.wait(5)
                except subprocess.TimeoutExpired:proc.kill();proc.wait()


def delta(after,before):
    return {key:after.get(key,0)-before.get(key,0) for key in set(before)|set(after)}


def run(client,rate,poll,duration,mode,scenario=None):
    row={'client':client,'rate_hz':rate,'poll_interval_s':poll,'mode':mode,'seconds':duration,
         'latency_note':'ready-to-receipt uses emulator monotonic truth on the same host; capture calls also include trigger waiting',
         'cpu_note':'process CPU is client only; service runs in a separate process',
         'timing_sample_policy':'last 10000 captures, bounded; not an unbiased reservoir'}
    child_before=resource.getrusage(resource.RUSAGE_CHILDREN)
    with isolated_service() as (endpoint,tmp):
        command(endpoint,'set_source',patch={'rate_hz':rate,'enabled':rate>0})
        if scenario is not None:
            command(endpoint,'start_scenario',scenario=scenario)
        before=command(endpoint)
        device=library=None;count=timeouts=0;samples=deque(maxlen=10000);ready_samples=deque(maxlen=10000)
        def factory():
            nonlocal library
            library=connect(endpoint,timeout_s=1)
            return library
        try:
            if client=='legacy':
                import waveforms_ads
                library=connect(endpoint,timeout_s=1)
                with patch.object(waveforms_ads,'_load_dwf',return_value=library):device=waveforms_ads.WaveFormsADS()
                device.analog_in_set_range(0,5)
                device.analog_in_set_offset(0,0)
            else:
                device=WaveFormsDevice(library_factory=factory,
                                       poll_interval_s=poll,settle_s=0)
            if mode=='workflow' and client=='rebuilt':
                start,cpu=time.perf_counter(),time.process_time()
                session=record(RunConfig(acquisition=AcquisitionConfig(capture_timeout_s=.05)),device,tmp/'run.sqlite',duration)
                row['status']=asdict(session.status());count=row['status']['received']
                row['storage_policy']='SQLite WAL/FULL, commit every capture, raw waveforms retained'
            else:
                setup=time.perf_counter()
                if client=='rebuilt':row['effective_settings']=asdict(device.configure(AcquisitionConfig(capture_timeout_s=.05)))
                row['configure_wall_s']=time.perf_counter()-setup
                writer_handle=None
                if mode=='workflow':
                    import csv
                    writer_handle=(tmp/'legacy.csv').open('w',newline='')
                    writer=csv.writer(writer_handle);writer.writerow(['elapsed_time_s','pulse_height_V'])
                    row['storage_policy']='buffered legacy-shaped CSV, no fsync; not durability-equivalent'
                start,cpu=time.perf_counter(),time.process_time();deadline=start+duration
                try:
                    while time.perf_counter()<deadline:
                        tick=time.perf_counter()
                        try:
                            if client=='legacy':
                                data=device.analog_in_capture(channel=0,sample_rate_hz=100e6,buffer_size=500,
                                                              trigger_level_v=.1,timeout_s=.05)
                            else:data=device.capture(threading.Event(),.05).samples
                            count+=1
                            if library.frame and 'ready_monotonic_ns' in library.frame:
                                ready_samples.append((time.monotonic_ns()-library.frame['ready_monotonic_ns'])/1e9)
                            if writer_handle:writer.writerow([time.perf_counter()-start,float(np.max(data))])
                        except TimeoutError:timeouts+=1
                        samples.append(time.perf_counter()-tick)
                finally:
                    if writer_handle:writer_handle.close()
            row['ready_to_receipt_tail_samples_s']=list(ready_samples)
            if ready_samples:row['p95_ready_to_receipt_s']=float(np.percentile(ready_samples,95))
            row.update(wall_s=time.perf_counter()-start,cpu_s=time.process_time()-cpu,
                       received=count,timeouts=timeouts,capture_call_tail_samples_s=list(samples))
        except Exception as exc:
            row['error']=f'{type(exc).__name__}: {exc}'
        finally:
            if device is not None:
                try:device.close()
                except Exception as exc:row['cleanup_error']=str(exc)
            if library is not None:library.close_transport()
        after=command(endpoint)
        row['truth_before']=before;row['truth_after']=after
        row['counts_delta']=delta(after['counts'],before['counts'])
        row['sdk_calls_delta']=delta(after['sdk_calls'],before['sdk_calls'])
        if hasattr(device,'metrics'):row['device_metrics']=dict(device.metrics)
        generated=row['counts_delta'].get('generated_pulses',0)
        # Every generated pulse has one source-outcome category, independent of
        # capture count. Exclude breakdown counters and frame/noise totals.
        outcomes=('missed_unarmed','extra_pulses_in_frame','assigned_to_trigger',
                  'unrouted_or_disabled','trigger_ineligible','pending_trigger',
                  'extra_pending_pulse','trigger_candidate_cancelled')
        row['source_outcome_residual']=generated-sum(row['counts_delta'].get(k,0) for k in outcomes)
        if row['source_outcome_residual'] != 0:row['accounting_error']='Unclassified source outcomes'
        row['source_outcomes_note']='Residual must be reviewed; truth contains complete counters. Interval includes setup/cleanup; not all generated pulses were exposed to acquisition.'
        if row.get('wall_s'):row['received_per_s']=count/row['wall_s']
        if row.get('status',{}).get('errors'):row['error']=str(row['status']['errors'])
    child_after=resource.getrusage(resource.RUSAGE_CHILDREN)
    row['service_child_cpu_s']=(child_after.ru_utime+child_after.ru_stime-child_before.ru_utime-child_before.ru_stime)
    return row


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--rates',type=float,nargs='+',default=[25,100,8500])
    p.add_argument('--poll-ms',type=float,nargs='+',default=[1,.5,.2])
    p.add_argument('--seconds',type=float,default=2)
    p.add_argument('--repeats',type=int,default=3)
    p.add_argument('--mode',choices=['capture','workflow'],default='capture')
    p.add_argument('--scenario',type=Path,help='Optional versioned scenario; faults may deliberately fail captures')
    p.add_argument('--output',type=Path,required=True);a=p.parse_args()
    if not 0<a.seconds<=3600 or a.repeats<1 or any(not 0<=r<=100000 for r in a.rates) or any(not 0<p<=1000 for p in a.poll_ms):p.error('Invalid bounds')
    import json
    scenario=json.loads(a.scenario.read_text()) if a.scenario else None
    report={'environment':environment(),'benchmark':'isolated_acquisition','runs':[]}
    try:
        for repetition in range(a.repeats):
            order=['legacy','rebuilt'] if repetition%2==0 else ['rebuilt','legacy']
            for rate in a.rates:
                for client in order:
                    for poll in ([1.] if client=='legacy' else a.poll_ms):
                        row=run(client,rate,poll/1000,a.seconds,a.mode,scenario)
                        row['repetition']=repetition;report['runs'].append(row)
                        save(a.output,report)
                        print(client,rate,poll,row.get('received_per_s'),row.get('error',''),flush=True)
    finally:save(a.output,report)
    return int(any(r.get('error') or r.get('cleanup_error') or r.get('accounting_error') for r in report['runs']))

if __name__=='__main__':raise SystemExit(main())
