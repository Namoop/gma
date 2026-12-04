"""Headless physical-response invariants; no GUI and no reference screenshots."""
from dataclasses import asdict, replace
import json
import math
import unittest
import numpy as np
from gma_emulator.models import Detector, Equipment, PulseResponse, preset, Profile, patch_equipment
from gma_emulator.sources import SourceScheduler
from gma_emulator.electronics import evaluate_tap, evaluate_tap_history
from gma_emulator.digitizer import check_trigger_crossing
from gma_emulator.engine import Engine
from gma_emulator.response import cache_info, clear_cache


def configuration(**detector):
    p=preset('scintillation-demo')
    return replace(p.equipment,detector=replace(p.equipment.detector,
                   energy_distribution='mono',photoelectron_statistics=False,**detector))


def event(equip,seed=42,when=0):
    return SourceScheduler(seed,equip.pulser,equip.noise,equip.detector,equip.amplifier.response).make_event(1,when,'detector')


class PhysicalResponseTests(unittest.TestCase):
    def test_charge_energy_hv_and_raw_pmt_area(self):
        eq=configuration();ev=event(eq)
        self.assertEqual(ev.photoelectrons,1000)
        self.assertAlmostEqual(ev.charge_c,1000*1.602176634e-19*1e6,delta=1e-24)
        self.assertLess(ev.amplitude,0)
        t=np.arange(-100,15000,dtype=float)
        raw,_=evaluate_tap(t,[ev],eq,'pmt',include_noise=False)
        self.assertEqual(float(raw[t<0].max()),0)
        # Independent charge conservation: integral of current is -Q.
        self.assertAlmostEqual(np.trapezoid(raw,t*1e-9)/(-ev.charge_c*eq.detector.load_ohm),1,delta=1e-4)
        twice=event(configuration(energy_kev=2000))
        self.assertAlmostEqual(twice.amplitude/ev.amplitude,2)
        high=event(configuration(hv_v=800))
        self.assertAlmostEqual(high.amplitude/ev.amplitude,(800/700)**6)
        self.assertEqual(event(configuration(hv_enabled=False)).amplitude,0)
        self.assertEqual(event(configuration(quantum_efficiency=0)).amplitude,0)

    def test_nearly_equal_pmt_constants_remain_finite(self):
        eq=configuration(pmt_rise_s=230e-9*(1-1e-10))
        ev=event(eq)
        t=np.arange(0,15000,dtype=float)
        raw,_=evaluate_tap(t,[ev],eq,'pmt',include_noise=False)
        self.assertTrue(np.isfinite(raw).all())
        self.assertLess(raw.min(),0)
        self.assertAlmostEqual(np.trapezoid(raw,t*1e-9)/(-ev.charge_c*eq.detector.load_ohm),1,delta=1e-4)

    def test_bipolar_area_dc_gain_and_grid_convergence(self):
        eq=configuration();ev=event(eq)
        t=np.arange(-100,25000,dtype=float)
        v,flags=evaluate_tap(t,[ev],eq,'amp',include_noise=False)
        self.assertGreater(v.max(),.1);self.assertLess(v.min(),-.1)
        self.assertTrue(flags['undershoot_present'])
        self.assertLess(abs(np.trapezoid(v,t)),1e-4*np.trapezoid(np.abs(v),t))
        lowpass=replace(eq,amplifier=replace(eq.amplifier,response=replace(eq.amplifier.response,ac_coupled=False)))
        lp,_=evaluate_tap(t,[event(lowpass)],lowpass,'amp',include_noise=False)
        raw,_=evaluate_tap(t,[ev],eq,'pmt',include_noise=False)
        self.assertAlmostEqual(np.trapezoid(lp,t)/np.trapezoid(raw,t),-400,delta=.01)
        coarse=replace(eq,amplifier=replace(eq.amplifier,response=replace(eq.amplifier.response,step_s=2e-9)))
        vc,_=evaluate_tap(t,[event(coarse)],coarse,'amp',include_noise=False)
        self.assertLess(np.max(np.abs(v-vc)),.01*np.max(v))
        clear_cache()
        evaluate_tap(t,[ev],eq,'amp',include_noise=False)
        evaluate_tap(t,[replace(ev,amplitude=ev.amplitude*2)],eq,'amp',include_noise=False)
        self.assertGreaterEqual(cache_info().hits,1)

    def test_trigger_matches_independent_adc_grid_scan_and_pileup(self):
        eq=configuration();first=event(eq,when=1000);second=replace(first,id=2,time_ns=1300,amplitude=first.amplitude*.5)
        ticks=np.arange(990,26000,10,dtype=float)
        for pulses in ([first],[first,second]):
            v,_=evaluate_tap(ticks,pulses,eq,'adc_c1',include_noise=False)
            for slope,level in ((0,.12),(1,-.12)):
                crossing,_=check_trigger_crossing(first,1000,pulses,eq,0,level,slope,1e8,0,5)
                mask=(v[:-1]<level)&(v[1:]>=level) if slope==0 else (v[:-1]>level)&(v[1:]<=level)
                expected=ticks[1:][np.flatnonzero(mask)[0]]
                self.assertEqual(crossing,expected)
            both,_=evaluate_tap(ticks,pulses,eq,'amp',include_noise=False)
            if len(pulses)==2:
                one,_=evaluate_tap(ticks,[first],eq,'amp',include_noise=False)
                two,_=evaluate_tap(ticks,[second],eq,'amp',include_noise=False)
                np.testing.assert_allclose(both,one+two,atol=1e-14)

    def test_raw_routing_and_clipping_follow_analog_superposition(self):
        from gma_emulator.digitizer import quantize_channel
        eq=configuration();ev=event(eq)
        t=np.arange(-100,10000,10,dtype=float)
        routed=replace(eq,wiring=replace(eq.wiring,c1_input='pmt'))
        raw,_=evaluate_tap(t,[ev],eq,'pmt',include_noise=False)
        direct,_=evaluate_tap(t,[ev],routed,'adc_c1',include_noise=False)
        np.testing.assert_array_equal(direct,raw)
        rail=replace(eq,amplifier=replace(eq.amplifier,rail_v=1.2))
        unclipped,_=evaluate_tap(t,[ev],eq,'amp',include_noise=False)
        both,flags=evaluate_tap(t,[ev,replace(ev,id=2)],rail,'amp',include_noise=False)
        np.testing.assert_allclose(both,np.clip(2*unclipped,-1.2,1.2),atol=1e-14)
        self.assertTrue(flags['analog_clipped'])
        adc,clipped=quantize_channel(both,0,.4,14)
        self.assertTrue(clipped)
        self.assertLessEqual(adc.max(),.2)
        self.assertGreaterEqual(adc.min(),-.2)

    def test_response_changes_only_future_event_kernels(self):
        eq=configuration();ev=event(eq)
        changed=patch_equipment(eq,{'amplifier':{'response':{'shaping_tau_s':.6e-6}}})
        t=np.arange(0,10000,10,dtype=float)
        old,_=evaluate_tap(t,[ev],eq,'amp',include_noise=False)
        continued,_=evaluate_tap_history(t,[ev],[(0,eq),(1500,changed)],'amp',42,0,include_noise=False)
        np.testing.assert_allclose(continued,old,atol=1e-12)
        new,_=evaluate_tap(t,[event(changed)],changed,'amp',include_noise=False)
        self.assertGreater(np.max(np.abs(new-old)),.1)
        gain=patch_equipment(eq,{'amplifier':{'coarse_gain':200}})
        scaled,_=evaluate_tap(t,[ev],gain,'amp',include_noise=False)
        np.testing.assert_allclose(scaled,old/2,atol=1e-12)

    def test_profile_validation_and_triggered_engine_frame(self):
        profile=preset('scintillation-demo')
        self.assertEqual(Profile.from_dict(profile.to_dict()),profile)
        with self.assertRaises(ValueError):patch_equipment(profile.equipment,{'detector':{'pmt_rise_s':1e-6}})
        with self.assertRaises(ValueError):patch_equipment(profile.equipment,{'amplifier':{'undershoot_fraction':.1}})
        now=[0];engine=Engine(replace(profile,equipment=configuration(mode='periodic',rate_hz=100)),clock=lambda:now[0])
        h=engine.invoke('test','FDwfDeviceOpen',[-1])[0]['value']
        for stem,args in (('FrequencySet',[1e8]),('BufferSizeSet',[1000]),('ChannelEnableSet',[0,1]),
                          ('TriggerSourceSet',[2]),('TriggerLevelSet',[.12])):
            engine.invoke('test','FDwfAnalogIn'+stem,[h,*args])
        engine.invoke('test','FDwfAnalogInConfigure',[h,1,1])
        now[0]=11_000_000;engine.advance()
        self.assertEqual(engine.state(),2)
        self.assertGreater(engine.frame['samples'][0].max(),.1)
        self.assertLess(engine.frame['samples'][0].min(),-.1)
        self.assertEqual(engine.counts['generated_detector_events'],2)
        self.assertIn('charge_c',engine.ledger[0])

    def test_second_arrival_revises_a_pending_rc_crossing(self):
        eq=configuration(mode='periodic',rate_hz=100)
        now=[0];engine=Engine(replace(preset('scintillation-demo'),equipment=eq),clock=lambda:now[0])
        h=engine.invoke('test','FDwfDeviceOpen',[-1])[0]['value']
        for stem,args in (('FrequencySet',[1e8]),('BufferSizeSet',[1000]),('ChannelEnableSet',[0,1]),
                          ('TriggerSourceSet',[2]),('TriggerLevelSet',[.5])):
            engine.invoke('test','FDwfAnalogIn'+stem,[h,*args])
        engine.invoke('test','FDwfAnalogInConfigure',[h,1,1])
        engine.scheduler.next_detector_ns=10000
        arrivals=iter([10100,None])
        engine.scheduler.advance_detector=lambda _time:setattr(engine.scheduler,'next_detector_ns',next(arrivals))
        now[0]=10100;engine.advance()
        original=engine.pending_trigger['time_ns']
        now[0]=20000;engine.advance()
        ticks=np.arange(9990,20000,10,dtype=float)
        v,_=evaluate_tap(ticks,list(engine.pulses),eq,'adc_c1',include_noise=False)
        expected=ticks[1:][np.flatnonzero((v[:-1]<.5)&(v[1:]>=.5))[0]]
        self.assertEqual(engine.frame['trigger_ns'],expected)
        self.assertLess(expected,original)
        self.assertEqual(engine.counts['assigned_to_trigger'],1)
        self.assertEqual(engine.counts['extra_pending_pulse'],1)
        self.assertEqual(engine.counts['pending_trigger'],0)
        self.assertEqual(engine.counts['completed_frames'],1)

    def test_control_validation_is_atomic_and_snapshot_truth_is_bounded(self):
        now=[0];e=Engine(preset('scintillation-demo'),clock=lambda:now[0])
        previous=e.equipment
        with self.assertRaises(ValueError):e.set_equipment({'detector':{'pmt_decay_s':1e-9}})
        self.assertIs(e.equipment,previous)
        for i in range(40):
            now[0]=(i+1)*100_000_000
            e.set_equipment(asdict(e.equipment))
        snapshot=e.snapshot()
        self.assertLess(len(json.dumps(snapshot).encode()),64*1024)
        self.assertEqual(len(snapshot['recent_controls']),8)
        self.assertLessEqual(len(snapshot['recent_source_events']),32)
        self.assertEqual(e.recording_profile()['equipment']['detector'],asdict(e.equipment.detector))

    def test_detector_seed_is_independent_of_snapshot_frequency(self):
        results=[]
        for steps in ([1_000_000_000],range(10_000_000,1_000_000_001,10_000_000)):
            now=[0];e=Engine(preset('scintillation-demo'),clock=lambda:now[0])
            for t in steps:now[0]=t;e.snapshot()
            results.append(list(e.ledger))
        self.assertEqual(results[0],results[1])

if __name__=='__main__':unittest.main()
