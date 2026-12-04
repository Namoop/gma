"""Real Tk sizing and pulse-preview checks without a connected service."""
from pathlib import Path
import queue
import tkinter as tk
import unittest
from unittest.mock import patch
import numpy as np
from gma_emulator.engine import Engine
from gma_emulator.models import preset


class BipolarDemoTests(unittest.TestCase):
    def test_seeded_variable_heights_and_bipolar_waveforms(self):
        peaks=[]
        traces=[]
        for _ in range(2):
            now=[0];e=Engine(preset('bipolar-demo'),clock=lambda:now[0])
            series=[]
            for step in range(1,7):
                now[0]=step*10_000_000-1
                preview=e.scope_preview(window_s=8e-6)
                values=np.array(preview['voltages_v'])
                self.assertGreater(values.max(),.1)
                self.assertLess(values.min(),-.1)
                self.assertAlmostEqual(preview['pulse_offset_s'],2e-6,delta=1e-15)
                series.append(values)
            traces.append(series)
        for a,b in zip(*traces):np.testing.assert_array_equal(a,b)
        self.assertGreater(np.std([v.max() for v in traces[0]]),.05)

    def test_real_tk_layout_and_controls(self):
        from gma_emulator.gui.app import BenchApp
        try:root=tk.Tk()
        except tk.TclError:self.skipTest('Display unavailable')
        app=None
        try:
            # Keep networking out of this layout test and retain GUI callbacks.
            with patch.object(BenchApp,'_ipc_loop',return_value=None):
                app=BenchApp(root,'unused')
            root.geometry('1024x768')
            e=Engine(preset('bipolar-demo'),clock=lambda:0)
            app.equip_panel.sync_from_snapshot(e.snapshot())
            for step in range(1,7):
                e.clock=lambda step=step:step*10_000_000-1
                app.scope_panel.update_preview(e.scope_preview(window_s=8e-6))
            root.update()
            scope=app.scope_panel
            self.assertEqual(len(scope._history),5)
            self.assertEqual(len(scope.ax.lines),5)
            self.assertEqual(app.equip_panel._vars['pulser.amplitude_rms_pct'].get(),'30')
            self.assertEqual(app.equip_panel._vars['pulser.rise_us'].get(),'0.9')
            while not app.cmd_queue.empty(): app.cmd_queue.get_nowait()
            app.equip_panel._apply_pulser()
            command=app.cmd_queue.get_nowait()
            self.assertAlmostEqual(command[2]['patch']['pulser']['amplitude_rms_fraction'],.3)
            self.assertIn('pulser.rise_us',command[3])
            # Scope control widgets must remain inside their parent at minimum
            # supported width. Dedicated rows prevent badge/toolbar collisions.
            for frame in scope.winfo_children():
                if isinstance(frame,tk.ttk.Frame):
                    for widget in frame.winfo_children():
                        self.assertLessEqual(widget.winfo_x()+widget.winfo_width(),frame.winfo_width()+2)
            output=Path('/tmp/gma-bipolar-preview.png')
            scope.fig.savefig(output,dpi=140)
            app.close_gui_only();app=None
        finally:
            if app is not None:app.close_gui_only()
            else:
                try:root.destroy()
                except tk.TclError:pass

if __name__=='__main__':unittest.main()
