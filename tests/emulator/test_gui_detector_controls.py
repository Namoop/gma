"""Minimal detector/RC controls exercise the existing atomic equipment API."""
import tkinter as tk
import unittest
from gma_emulator.engine import Engine
from gma_emulator.gui.equipment import EquipmentPanel


class DetectorControlTests(unittest.TestCase):
    def test_demo_apply_units_modes_and_preserved_advanced_settings(self):
        try:root=tk.Tk()
        except tk.TclError:self.skipTest('Display unavailable')
        root.withdraw()
        engine=Engine(clock=lambda:0)
        submitted=[]
        panel=None
        def command(op,**kwargs):
            self.assertEqual(op,'set_equipment')
            submitted.append(kwargs['patch'])
            engine.set_equipment(kwargs['patch'])
            panel.mark_applied(kwargs['_section_keys'],engine.snapshot())
        try:
            panel=EquipmentPanel(root,command)
            panel.pack();panel.sync_from_snapshot(engine.snapshot())
            panel._apply_demo()
            self.assertTrue(engine.equipment.detector.enabled)
            self.assertFalse(engine.equipment.pulser.enabled)
            self.assertEqual(engine.equipment.wiring.amp_input,'pmt')
            self.assertEqual(engine.equipment.amplifier.response.model,'rc')
            self.assertEqual(str(panel._legacy_tail_widgets[0].cget('state')),'disabled')
            self.assertIn('PMT gain',panel._pmt_gain_var.get())
            engine.set_equipment({'detector':{'quantum_efficiency':.13},'amplifier':{'response':{'step_s':2e-9}}})
            panel.sync_from_snapshot(engine.snapshot())
            panel._vars['detector.hv_enabled'].set(False)
            panel._apply_detector()
            self.assertEqual(engine.equipment.detector.gain,0)
            self.assertEqual(engine.equipment.detector.quantum_efficiency,.13)
            panel._vars['response.shaping_us'].set('.5')
            panel._vars['amp.undershoot_fraction'].set('.7')
            panel._apply_amp()
            self.assertAlmostEqual(engine.equipment.amplifier.response.shaping_tau_s,.5e-6)
            self.assertEqual(engine.equipment.amplifier.undershoot_fraction,0)
            self.assertEqual(engine.equipment.amplifier.response.step_s,2e-9)
            panel._vars['detector.energy_distribution'].set('mono')
            panel._vars['detector.energy_kev'].set('800')
            panel._apply_detector()
            self.assertEqual(engine.equipment.detector.energy_kev,800)
            self.assertEqual(str(panel._energy_bounds[0].cget('state')),'disabled')
            self.assertEqual(len(submitted),4)
        finally:root.destroy()

if __name__=='__main__':unittest.main()
