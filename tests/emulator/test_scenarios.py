import copy
import json
from pathlib import Path
import unittest
from unittest.mock import patch
from gma_emulator.engine import Engine
from gma_emulator.scenarios import Scenario
from gma_emulator.server import Service

FIXTURE=Path(__file__).resolve().parents[2]/'benchmarks/emulator/scenarios/pulse_disconnect.json'


class ScenarioTests(unittest.TestCase):
    def data(self):return json.loads(FIXTURE.read_text())
    def run_fixture(self,steps):
        engine=Engine(clock=lambda:0)
        data=self.data()
        data['actions'].insert(0,{'at_ns':100000000,'op':'equipment','patch':{'amplifier':{'coarse_gain':2}}})
        engine.install_scenario(Scenario(data,engine.equipment,engine.profile.seed))
        for t in steps:engine.advance(t)
        return engine
    def test_cadence_ties_finite_source_and_reset(self):
        a=self.run_fixture([600000000])
        b=self.run_fixture(list(range(1000000,600000001,1000000)))
        self.assertEqual(list(a.ledger),list(b.ledger))
        self.assertEqual(a.counts['generated_pulses'],2)
        self.assertEqual(a._scenario.status,'completed')
        self.assertEqual(a._scenario.executed,5)
        action=next(r for r in a.controls if r.get('op')=='scenario_action')
        self.assertEqual(action['effective_ns'],100000000)
        self.assertTrue(a.present)
        self.assertEqual(a.scheduler.cursor,2)
        a.advance(900000000)
        self.assertEqual(a.counts['generated_pulses'],2)
        a.clock=lambda:900000000
        a.reset_experiment()
        self.assertIsNone(a._scenario)
        self.assertFalse(hasattr(a.scheduler,'script'))
    def test_invalid_scenario_does_not_reset_service(self):
        service=Service('unused');old_id=service.engine.id
        variants=[]
        for key,val in [('version',True),('seed',43),('stage','adc'),('pulses',[{'id':1}]),('unknown',0)]:
            d=self.data();d[key]=val;variants.append(d)
        for data in variants:
            with self.assertRaises((ValueError,TypeError)):
                service._request('control','control',{'op':'start_scenario','scenario':data},None)
            self.assertEqual(old_id,service.engine.id)
        result=service._request('control','control',{'op':'start_scenario','scenario':self.data()},None)
        self.assertNotEqual(old_id,result[0]['snapshot']['experiment_id'])
    def test_dispatch_failure_is_visible_and_stops_pending_actions(self):
        engine=Engine(clock=lambda:0)
        scenario=Scenario(self.data(),engine.equipment,engine.profile.seed)
        engine.install_scenario(scenario)
        with patch.object(engine,'set_equipment',side_effect=ValueError('injected rejection')):
            engine.advance(600000000)
        self.assertEqual(scenario.status,'failed')
        self.assertEqual(scenario.error,'injected rejection')
        self.assertEqual(len(scenario.actions),0)
        self.assertTrue(engine.scheduler.stopped)
        self.assertEqual(engine.errors[-1]['code'],'SCENARIO_FAILED')

if __name__=='__main__':unittest.main()
