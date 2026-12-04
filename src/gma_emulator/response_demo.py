"""Export isolated headless detector/PMT/RC/ADC pulses and their input truth.

No service or hardware is opened. Optional --plot writes an Agg PNG, never a GUI.
"""
import argparse
import csv
from dataclasses import asdict
import hashlib
import json
import math
from pathlib import Path
import numpy as np
from .models import Profile, preset
from .sources import SourceScheduler
from .electronics import evaluate_tap
from .digitizer import quantize_channel


def generate(profile, output, events=5, sample_rate_hz=100e6, window_us=8, plot=False):
    if type(events) is not int or not 1<=events<=100: raise ValueError('events must be 1..100')
    if not math.isfinite(sample_rate_hz) or not 1e6<=sample_rate_hz<=100e6: raise ValueError('sample rate must be 1..100 MHz')
    if not math.isfinite(window_us) or not 1<=window_us<=100: raise ValueError('window must be 1..100 us')
    count=round(window_us*1e-6*sample_rate_hz)
    if not 16<=count<=65536: raise ValueError('sample count must be 16..65536')
    eq=profile.resolved_equipment()
    if not eq.detector.enabled: raise ValueError('Select a detector-enabled profile')
    output=Path(output)
    output.mkdir(parents=True,exist_ok=False)
    profile_bytes=(json.dumps(profile.to_dict(),indent=2)+'\n').encode()
    (output/'profile.json').write_bytes(profile_bytes)
    times=(np.arange(count)-count//4)*1e9/sample_rate_hz
    scheduler=SourceScheduler(profile.seed,eq.pulser,eq.noise,eq.detector,eq.amplifier.response)
    summary={'schema_version':1,'model':'effective-scintillation-rc-v1','calibrated':False,
             'timing':'Independent pulses aligned at onset, not an acquisition event stream',
             'profile_sha256':hashlib.sha256(profile_bytes).hexdigest(),
             'seed':profile.seed,'sample_rate_hz':sample_rate_hz,'adc_bits':profile.adc_bits,
             'adc_range_v_peak_to_peak':5.0,'adc_offset_v':0.0,'traces':[]}
    plotted=[]
    with (output/'waveforms.csv').open('x',newline='') as handle:
        writer=csv.writer(handle)
        writer.writerow(['trace_id','sample','time_from_onset_s','pmt_v','amplifier_v','adc_c1_analog_v','adc_c1_quantized_v'])
        for index in range(events):
            ev=scheduler.make_event(index+1,0,'detector')
            pmt,_=evaluate_tap(times,[ev],eq,'pmt',seed=profile.seed,frame_seq=index,include_noise=False)
            amp,flags=evaluate_tap(times,[ev],eq,'amp',seed=profile.seed,frame_seq=index,include_noise=False)
            analog,_=evaluate_tap(times,[ev],eq,'adc_c1',seed=profile.seed,frame_seq=index)
            adc,clipped=quantize_channel(analog,0,5,profile.adc_bits)
            writer.writerows((index+1,j,t*1e-9,float(a),float(b),float(c),float(d))
                             for j,(t,a,b,c,d) in enumerate(zip(times,pmt,amp,analog,adc)))
            truth=asdict(ev)
            truth.update(amplifier_peak_v=float(amp.max()),amplifier_min_v=float(amp.min()),
                         adc_peak_v=float(adc.max()),
                         peak_time_s=float(times[np.argmax(amp)]*1e-9),
                         negative_min_time_s=float(times[np.argmin(amp)]*1e-9),
                         analog_clipped=flags['analog_clipped'],adc_clipped=clipped)
            summary['traces'].append(truth)
            plotted.append((ev.deposited_energy_kev,pmt,amp))
    with (output/'peaks.csv').open('x',newline='') as handle:
        writer=csv.writer(handle);writer.writerow(['pulse_height_V'])
        writer.writerows((trace['adc_peak_v'],) for trace in summary['traces'])
    summary['peaks_note']='Maximum of each quantized C1 waveform; height-only CSV, no invented event timing'
    summary['waveforms_sha256']=hashlib.sha256((output/'waveforms.csv').read_bytes()).hexdigest()
    (output/'truth.json').write_text(json.dumps(summary,indent=2,allow_nan=False)+'\n')
    if plot:
        import matplotlib
        matplotlib.use('Agg')
        from matplotlib import pyplot as plt
        fig,axes=plt.subplots(2,1,figsize=(9,6),sharex=True,layout='constrained')
        for energy,raw,shaped in plotted:
            axes[0].plot(times/1000,raw,label=f'{energy:.0f} keV deposited')
            axes[1].plot(times/1000,shaped)
        axes[0].set(title='Synthetic detector/PMT output',ylabel='Voltage (V)')
        axes[0].legend(fontsize=8)
        axes[1].set(title='Effective inverting RC amplifier output',ylabel='Voltage (V)',xlabel='Time from interaction onset (us)')
        for ax in axes: ax.axhline(0,color='gray',linewidth=.5);ax.grid(alpha=.2)
        fig.savefig(output/'response.png',dpi=160);plt.close(fig)
    return summary


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output',type=Path,required=True,help='New directory; existing directories are refused')
    parser.add_argument('--profile',type=Path)
    parser.add_argument('--seed',type=int,default=42)
    parser.add_argument('--events',type=int,default=5)
    parser.add_argument('--sample-rate-hz',type=float,default=100e6)
    parser.add_argument('--window-us',type=float,default=8)
    parser.add_argument('--plot',action='store_true')
    args=parser.parse_args(argv)
    profile=Profile.from_dict(json.loads(args.profile.read_text())) if args.profile else preset('scintillation-demo',args.seed)
    summary=generate(profile,args.output,args.events,args.sample_rate_hz,args.window_us,args.plot)
    print(json.dumps({'directory':str(args.output),'traces':len(summary['traces']),
                      'peaks_v':[round(row['amplifier_peak_v'],4) for row in summary['traces']]},indent=2))

if __name__=='__main__':main()
