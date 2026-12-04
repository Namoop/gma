"""Headless response-kernel build, warm waveform, and comparator timing."""
from dataclasses import replace
from pathlib import Path
import sys
import time
ROOT=Path(__file__).resolve().parents[2]
sys.path.insert(0,str(ROOT));sys.path.insert(0,str(ROOT/'src'))
import numpy as np
from benchmarks.gma.common import environment, measure, save
from gma_emulator.models import preset
from gma_emulator.sources import SourceScheduler
from gma_emulator.electronics import evaluate_tap
from gma_emulator.digitizer import check_trigger_crossing
from gma_emulator.response import clear_cache,cache_info


def main():
    import argparse
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output',type=Path,required=True)
    args=parser.parse_args()
    eq=preset('scintillation-demo').equipment
    source=SourceScheduler(42,eq.pulser,eq.noise,eq.detector,eq.amplifier.response)
    ev=source.make_event(1,0,'detector')
    times=np.arange(800)*10.-2000
    clear_cache();start=time.perf_counter()
    values,_=evaluate_tap(times,[ev],eq,'adc_c1',include_noise=False)
    cold=time.perf_counter()-start
    result={'environment':environment(),'model':'effective-scintillation-rc-v1',
            'cold_kernel_build_plus_render_wall_s':cold,'profile':preset('scintillation-demo').to_dict(),
            'warm_800_sample_waveform':measure(lambda:evaluate_tap(times,[ev],eq,'adc_c1',include_noise=False)),
            'warm_rising_trigger':measure(lambda:check_trigger_crossing(ev,0,[ev],eq,0,.12,0,1e8,0,5)),
            'maximum_v':float(values.max()),'minimum_v':float(values.min()),
            'cache':cache_info()._asdict(),
            'limits':'Single isolated pulse, no sockets/storage/GUI; not hardware performance or a high-rate envelope'}
    save(args.output,result)
    print({key:value['median_wall_s']*1000 for key,value in result.items() if key.startswith('warm_')})

if __name__=='__main__':main()
