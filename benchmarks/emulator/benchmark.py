"""Small declared source-envelope benchmark, optionally using a running service."""

import argparse
from dataclasses import replace
import json
from pathlib import Path
import platform
import sys
import time
import tracemalloc
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "legacy"))

from gma_emulator.engine import Engine
from gma_emulator.models import Source, preset


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--seconds',type=float,default=60,help='Virtual source interval')
    parser.add_argument('--rate',type=float,default=8500)
    parser.add_argument('--trace-memory',action='store_true',help='Adds instrumentation overhead')
    parser.add_argument('--endpoint',help='Also acquire for two wall-clock seconds from this service')
    parser.add_argument('--channel',type=int,choices=[0,1],default=0)
    parser.add_argument('--compare-overhead',action='store_true',help='Measure recording-off/on and GUI-off/on overhead')
    parser.add_argument('--output',type=Path)
    args=parser.parse_args()
    if args.compare_overhead:
        import tempfile
        from gma_emulator.recording import ExperimentRecorder
        cases = {}
        for label, trace_level in (('recording_off', None), ('recording_standard', 'standard'), ('recording_full', 'full')):
            now = [0]
            profile = replace(preset('manual-pulser'), source=Source(rate_hz=args.rate))
            with tempfile.TemporaryDirectory() as tmp:
                rec = ExperimentRecorder(Path(tmp) / 'bundle', f'bench-{label}', profile.to_dict(), trace_level=trace_level) if trace_level else None
                eng = Engine(profile, clock=lambda: now[0], recorder=rec)
                t0 = time.perf_counter()
                now[0] = round(args.seconds * 1e9)
                eng.advance()
                adv_wall = time.perf_counter() - t0
                if rec is not None:
                    rec.close(eng.snapshot())
                total_wall = time.perf_counter() - t0
                cases[label] = {
                    'generated_pulses': eng.counts['generated_pulses'],
                    'advance_wall_s': adv_wall,
                    'total_including_flush_s': total_wall,
                    'recorder_incomplete': rec.incomplete if rec is not None else False,
                }
        gui_cases = {}
        root_dir = Path(__file__).resolve().parents[2]
        sys.path.insert(0, str(root_dir))
        import threading
        import waveforms_ads
        from gma_emulator.dwf_adapter import connect
        from gma_emulator.server import Service
        for gui_on in (False, True):
            with tempfile.TemporaryDirectory(prefix='gma-bench-') as tmp:
                ep = str(Path(tmp) / 'bench.sock')
                svc = Service(ep, replace(preset('manual-pulser'), source=Source(rate_hz=args.rate)))
                ready = threading.Event()
                st = threading.Thread(target=svc.serve, args=(ready,), daemon=True)
                st.start()
                ready.wait(timeout=3.0)
                gui_proc = None
                gui_active = False
                if gui_on:
                    import os, subprocess
                    env = {**os.environ, 'PYTHONPATH': str(root_dir / 'src')}
                    gui_proc = subprocess.Popen(
                        [sys.executable, '-m', 'gma_emulator.gui.app', '--endpoint', ep, '--attach'],
                        env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    )
                    time.sleep(0.4)
                    gui_active = gui_proc.poll() is None
                lib = connect(ep)
                try:
                    with patch.object(waveforms_ads, '_load_dwf', return_value=lib):
                        with waveforms_ads.WaveFormsADS() as dev:
                            t0 = time.perf_counter()
                            frames = 0
                            while time.perf_counter() - t0 < 1.0:
                                dev.analog_in_capture(channel=args.channel, sample_rate_hz=100e6,
                                                      buffer_size=500, trigger_level_v=0.15, auto_timeout_s=0, timeout_s=1)
                                frames += 1
                            elapsed = time.perf_counter() - t0
                    gui_cases['gui_on' if gui_on else 'gui_off'] = {
                        'frames': frames,
                        'wall_seconds': elapsed,
                        'captures_per_s': frames / elapsed,
                        'gui_active': gui_active,
                    }
                finally:
                    if gui_proc is not None and gui_proc.poll() is None:
                        gui_proc.terminate()
                        try:
                            gui_proc.wait(timeout=2.0)
                        except subprocess.TimeoutExpired:
                            gui_proc.kill()
                    lib.close_transport()
                    svc.stop()
                    st.join(timeout=2.0)
        print(json.dumps({'schema_version': 1, 'seconds': args.seconds, 'rate_hz': args.rate,
                          'recording_overhead': cases, 'gui_overhead': gui_cases}, indent=2))
        return
    if args.seconds<=0 or args.seconds>3600: parser.error('seconds must be in (0, 3600]')
    now=[0]
    profile=replace(preset('manual-pulser'),source=Source(rate_hz=args.rate))
    engine=Engine(profile,clock=lambda:now[0])
    if args.trace_memory: tracemalloc.start()
    started=time.perf_counter()
    now[0]=round(args.seconds*1e9)
    engine.advance()
    wall=time.perf_counter()-started
    result=dict(schema_version=1,python=sys.version,platform=platform.platform(),
                source_virtual_seconds=args.seconds,configured_rate_hz=args.rate,
                generated_pulses=engine.counts['generated_pulses'],wall_seconds=wall,
                retained_pulses=len(engine.pulses),retained_ledger=len(engine.ledger),
                memory_instrumentation=args.trace_memory,
                limitations=['Source-accounting workload only; not continuous ADC sampling or hardware throughput.'])
    if args.trace_memory:
        result['tracemalloc_current_peak_bytes']=tracemalloc.get_traced_memory()
        tracemalloc.stop()
    if args.endpoint:
        root=Path(__file__).resolve().parents[2]
        sys.path.insert(0,str(root))
        import waveforms_ads
        from gma_emulator.dwf_adapter import connect
        from gma_emulator.control import command
        library=connect(args.endpoint)
        before=command(args.endpoint)
        durations=[]
        try:
            with patch.object(waveforms_ads,'_load_dwf',return_value=library):
                with waveforms_ads.WaveFormsADS() as device:
                    started=time.perf_counter()
                    while time.perf_counter()-started<2:
                        tick=time.perf_counter()
                        device.analog_in_capture(channel=args.channel,sample_rate_hz=100e6,
                            buffer_size=500,trigger_level_v=.15,auto_timeout_s=0,timeout_s=1)
                        durations.append(time.perf_counter()-tick)
                    elapsed=time.perf_counter()-started
            after=command(args.endpoint)
            result['service_capture']=dict(frames=len(durations),wall_seconds=elapsed,
                captures_per_s=len(durations)/elapsed,adapter_metrics=library.metrics,
                start_source_count=before['counts'].get('generated_pulses',0),
                end_source_count=after['counts'].get('generated_pulses',0),
                observation_note='Source snapshots bracket connection/open/close; not an exact capture-only exposure.')
        finally: library.close_transport()
    text=json.dumps(result,indent=2)+'\n'
    if args.output:
        args.output.parent.mkdir(parents=True,exist_ok=True)
        args.output.write_text(text)
    print(text,end='')


if __name__=='__main__': main()
