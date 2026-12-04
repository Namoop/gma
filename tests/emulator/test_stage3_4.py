"""Stage 3 & 4 tests: signal chain, comparator consistency, bounded async recording, and live GUI."""

import json
import os
from pathlib import Path
import queue
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

import numpy as np

from gma_emulator.digitizer import check_trigger_crossing
from gma_emulator.electronics import evaluate_tap
from gma_emulator.engine import DeviceError, Engine
from gma_emulator.models import (
    Amplifier, Attenuator, Equipment, Noise, Profile, Pulser, Wiring, preset,
)
from gma_emulator.recording import ExperimentRecorder
from gma_emulator.server import Service
from gma_emulator.sources import PulseEvent


class _FakeVar:
    def __init__(self, value):
        self.value = value

    def get(self):
        return self.value

    def set(self, value):
        self.value = value


class Stage3SignalChainTests(unittest.TestCase):
    def setUp(self):
        self.now = 0
        self.clock = lambda: self.now

    def _open_and_arm(self, engine, ch=0, level=0.1, range_v=5.0, fs=10e6, size=256, slope=0):
        h = engine.invoke('owner', 'FDwfDeviceOpen', [0])[0]['value']
        engine.invoke('owner', 'FDwfAnalogInChannelEnableSet', [h, ch, 1])
        engine.invoke('owner', 'FDwfAnalogInChannelRangeSet', [h, ch, range_v])
        engine.invoke('owner', 'FDwfAnalogInFrequencySet', [h, fs])
        engine.invoke('owner', 'FDwfAnalogInBufferSizeSet', [h, size])
        engine.invoke('owner', 'FDwfAnalogInTriggerSourceSet', [h, 2])
        engine.invoke('owner', 'FDwfAnalogInTriggerChannelSet', [h, ch])
        engine.invoke('owner', 'FDwfAnalogInTriggerLevelSet', [h, level])
        engine.invoke('owner', 'FDwfAnalogInTriggerConditionSet', [h, slope])
        engine.invoke('owner', 'FDwfAnalogInConfigure', [h, 0, 1])
        return h

    # --- R01: Live pulser parameter synchronization ---
    def test_r01_live_pulser_patch_reaches_future_events_and_preserves_arrival_phase(self):
        engine = Engine(clock=self.clock)
        self.now = 1_000_000  # 1 ms (pulse #1 at t=0; next periodic at 10 ms)
        engine.advance()
        expected_next = engine.scheduler.next_signal_ns
        self.assertEqual(expected_next, 10_000_000)

        engine.set_equipment({'pulser': {
            'active_level_v': 1.5, 'polarity': -1, 'width_s': 2e-6,
            'rise_s': 100e-9, 'fall_s': 200e-9, 'load_mode': '50_ohm',
        }})
        # Non-timing edit must preserve exact next arrival time!
        self.assertEqual(engine.scheduler.next_signal_ns, expected_next)

        self.now = 12_000_000
        engine.advance()
        ev = engine.pulses[-1]
        self.assertEqual(ev.time_ns, 10_000_000)
        self.assertAlmostEqual(ev.amplitude, -0.75)  # 1.5 * -1 * 0.5 (50 ohm)
        self.assertEqual(ev.width_ns, 2000)
        self.assertEqual(ev.rise_ns, 100)
        self.assertEqual(ev.fall_ns, 200)

        # Legacy set_source must also reach future events while preserving arrival phase
        engine.set_source({'amplitude_v': 2.0, 'polarity': 1, 'width_s': 1.5e-6})
        self.assertEqual(engine.scheduler.next_signal_ns, 20_000_000)
        self.now = 22_000_000
        engine.advance()
        ev2 = engine.pulses[-1]
        self.assertEqual(ev2.time_ns, 20_000_000)
        self.assertAlmostEqual(ev2.amplitude, 1.0)  # 2.0 * +1 * 0.5 (load_mode still 50_ohm)
        self.assertEqual(ev2.width_ns, 1500)

    def test_r01_live_jitter_edit_reaches_subsequent_pulses(self):
        engine = Engine(Profile(seed=9), clock=self.clock)
        self.now = 1_000_000
        engine.advance()
        engine.set_equipment({'pulser': {'jitter_rms_s': 50e-6, 'jitter_max_s': 80e-6}})
        self.now = 35_000_000
        engine.advance()
        # Pulse at index 1 was scheduled before jitter was enabled; index >= 2 must include jitter
        offsets = [rec['time_ns'] - i * 10_000_000 for i, rec in enumerate(engine.ledger)]
        self.assertTrue(any(o != 0 for o in offsets[2:]))
        self.assertTrue(all(abs(o) <= 80_000 for o in offsets[2:]))

    # --- R08: Atomic validation on rejected patches ---
    def test_r08_rejected_source_and_equipment_patches_do_not_mutate_state(self):
        engine = Engine(clock=self.clock)
        orig_source = engine.source
        orig_equip = engine.equipment
        orig_rev = engine.revision
        with self.assertRaises(ValueError):
            engine.set_source({'gain': 5000})
        self.assertIs(engine.source, orig_source)
        self.assertIs(engine.equipment, orig_equip)
        self.assertEqual(engine.revision, orig_rev)
        self.assertEqual(len(engine.controls), 0)

        with self.assertRaises((ValueError, TypeError)):
            engine.set_equipment({'amplifier': {'coarse_gain': -1.0}})
        self.assertIs(engine.source, orig_source)
        self.assertIs(engine.equipment, orig_equip)
        self.assertEqual(engine.revision, orig_rev)

        with self.assertRaises(ValueError):
            engine.set_equipment({'unknown_section': {}})
        self.assertEqual(engine.revision, orig_rev)

    # --- R02: Comparator and renderer coherence ---
    def test_r02_comparator_agrees_with_rendered_waveform_across_routes_and_kinds(self):
        cases = [
            # Noise event on attenuator route: noise is NOT attenuated by DG645 attenuator
            (PulseEvent(1, 0, 0.3, 100, 20, 20, 'noise'),
             Equipment(pulser=Pulser(enabled=False), attenuator=Attenuator(attenuation_db=40),
                       wiring=Wiring(c1_input='attenuator')),
             0.15, 0, True),
            # Signal event on attenuator route with 40 dB attenuation: 0.3 * 0.01 = 0.003 V < 0.15 V -> ineligible
            (PulseEvent(1, 0, 0.3, 100, 20, 20, 'signal'),
             Equipment(pulser=Pulser(enabled=True), attenuator=Attenuator(attenuation_db=40),
                       wiring=Wiring(c1_input='attenuator')),
             0.15, 0, False),
            # Signal event through attenuator (6 dB -> ~0.501 V) + inverting amp (-4x -> -2.005 V)
            (PulseEvent(1, 0, 1.0, 1000, 50, 50, 'signal'),
             Equipment(attenuator=Attenuator(attenuation_db=6.0),
                       amplifier=Amplifier(input_polarity=-1, coarse_gain=4.0, rail_v=5.0),
                       wiring=Wiring(amp_input='attenuator', c1_input='amp')),
             -1.0, 1, True),
            # Analog rail clipped below trigger level -> must reject
            (PulseEvent(1, 0, 1.0, 1000, 50, 50, 'signal'),
             Equipment(amplifier=Amplifier(coarse_gain=10.0, rail_v=2.0),
                       wiring=Wiring(amp_input='pulser', c1_input='amp')),
             2.5, 0, False),
            # Negative baseline clipped at negative rail (-2.5 V), pulse +1.0 V -> peaks at -1.5 V
            (PulseEvent(1, 0, 1.0, 1000, 50, 50, 'signal'),
             Equipment(amplifier=Amplifier(coarse_gain=1.0, baseline_v=-3.0, rail_v=2.5),
                       wiring=Wiring(amp_input='pulser', c1_input='amp')),
             -2.0, 0, True),
        ]
        for idx, (ev, eq, level, slope, expect_trigger) in enumerate(cases):
            with self.subTest(case=idx):
                crossing, _ = check_trigger_crossing(ev, ev.time_ns, [ev], eq, 0, level, slope, 100e6, 0.0, 20.0)
                times = np.arange(-20, ev.width_ns + 40, 10.0)
                waveform, _ = evaluate_tap(times, [ev], eq, 'adc_c1', include_noise=False)
                if expect_trigger:
                    self.assertIsNotNone(crossing)
                    if slope == 0:
                        self.assertGreaterEqual(waveform.max(), level)
                    else:
                        self.assertLessEqual(waveform.min(), level)
                else:
                    self.assertIsNone(crossing)

    def test_r02_comparator_handles_undershoot_and_long_pulses_past_65536_ticks(self):
        # 1) Undershoot trigger after main pulse ends
        eq_us = Equipment(
            pulser=Pulser(enabled=True, width_s=500e-9, active_level_v=2.0),
            amplifier=Amplifier(coarse_gain=1.0, undershoot_fraction=0.4, undershoot_tau_s=1e-6),
        )
        ev_us = PulseEvent(1, 0, 2.0, 500, 50, 50, 'signal')
        crossing, _ = check_trigger_crossing(ev_us, 0, [ev_us], eq_us, 0, -0.2, 1, 50e6, 0.0, 10.0)
        self.assertIsNotNone(crossing)
        self.assertGreater(crossing, 500)

        # 2) Long pulse (5 ms at 20 MHz = 100,000 ticks > 65,536) falling-edge trigger
        eq_long = Equipment(pulser=Pulser(enabled=True, rate_hz=10.0, width_s=5e-3, active_level_v=1.0))
        ev_long = PulseEvent(1, 0, 1.0, 5_000_000, 1000, 1000, 'signal')
        crossing_long, _ = check_trigger_crossing(ev_long, 0, [ev_long], eq_long, 0, 0.5, 1, 20e6, 0.0, 5.0)
        self.assertIsNotNone(crossing_long)
        self.assertGreater(crossing_long, 4_998_000)

    def test_attenuator_db_and_analog_vs_adc_clipping(self):
        equip = Equipment(
            pulser=Pulser(enabled=True, mode='periodic', rate_hz=100.0, active_level_v=1.0, polarity=-1),
            attenuator=Attenuator(enabled=True, attenuation_db=20.0),
            amplifier=Amplifier(enabled=True, input_polarity=-1, coarse_gain=5.0, fine_gain=1.2, rail_v=5.0),
            wiring=Wiring(amp_input='attenuator', c1_input='amp', c2_input='none'),
        )
        engine = Engine(Profile(equipment=equip), clock=self.clock)
        h = self._open_and_arm(engine, ch=0, level=0.2, range_v=5.0)
        self.now = 12_000_000
        status = engine.invoke('owner', 'FDwfAnalogInStatus', [h, 1])
        self.assertEqual(status[0]['state'], 2)
        self.assertAlmostEqual(float(np.max(np.frombuffer(status[1], dtype='<f8'))), 0.6, delta=0.01)

        # Analog saturation vs ADC overrange
        self.now = 0
        e1 = Engine(preset('amplifier-saturation'), clock=self.clock)
        h1 = self._open_and_arm(e1, ch=0, level=0.5, range_v=10.0)
        self.now = 2_000_000
        st1 = e1.invoke('owner', 'FDwfAnalogInStatus', [h1, 1])
        self.assertTrue(st1[0]['frame']['analog_clipped'])
        self.assertFalse(st1[0]['frame']['adc_clipped'])

        self.now = 0
        e2 = Engine(preset('adc-overrange'), clock=self.clock)
        h2 = self._open_and_arm(e2, ch=0, level=0.5, range_v=5.0)
        self.now = 2_000_000
        st2 = e2.invoke('owner', 'FDwfAnalogInStatus', [h2, 1])
        self.assertFalse(st2[0]['frame']['analog_clipped'])
        self.assertTrue(st2[0]['frame']['adc_clipped'])

    def test_noise_events_and_observation_markers(self):
        equip = Equipment(
            pulser=Pulser(enabled=False),
            noise=Noise(noise_events_enabled=True, noise_event_rate_hz=5000.0, noise_event_amplitude_v=0.3),
        )
        engine = Engine(Profile(seed=7, equipment=equip), clock=self.clock)
        h = self._open_and_arm(engine, ch=0, level=0.15, range_v=5.0)
        self.now = 5_000_000
        st = engine.invoke('owner', 'FDwfAnalogInStatus', [h, 1])
        self.assertEqual(st[0]['state'], 2)
        self.assertGreaterEqual(engine.counts['noise_triggers'], 1)

        self.now = 0
        e_obs = Engine(preset('manual-pulser'), clock=self.clock)
        self.now = 1_000_000
        m = e_obs.begin_observation('win-1')
        self.assertEqual(m['start_ns'], 1_000_000)
        self.now = 2_000_000
        obs = e_obs.end_observation()
        self.assertEqual(obs['duration_ns'], 1_000_000)
        self.assertIn(obs['delta_counts']['generated_pulses'], (8, 9))

    # --- R06: Historical reference scope preview ---
    def test_r06_reference_scope_preserves_signal_history_and_matches_adc_tap(self):
        engine = Engine(clock=self.clock)
        self.now = 10_000  # 10 us: pulse at t=0
        before = engine.scope_preview(tap='amp')
        self.now = 1_000_000  # 1 ms: gain change long after t=0 pulse ended
        engine.set_equipment({'amplifier': {'coarse_gain': 2.0}})
        counts_before = dict(engine.counts)
        after = engine.scope_preview(tap='amp')
        self.assertEqual(before['start_ns'], after['start_ns'])
        self.assertLess(after['end_ns'], 1_000_000)
        self.assertGreater(after['trace_age_ns'], 900_000)
        np.testing.assert_allclose(before['voltages_v'], after['voltages_v'])
        self.assertEqual(dict(engine.counts), counts_before)


class Stage3RecordingTests(unittest.TestCase):
    # --- R03: Provenance, directory reuse refusal, and reset rotation ---
    def test_r03_directory_reuse_is_refused_and_preserves_original_bundle(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'bundle'
            first = ExperimentRecorder(path, 'exp-A', preset().to_dict())
            first.record_source_event({'id': 1})
            first.close()
            orig_manifest = (path / 'manifest.json').read_bytes()
            orig_events = (path / 'source_events.jsonl').read_bytes()

            with self.assertRaises(FileExistsError):
                ExperimentRecorder(path, 'exp-B', preset().to_dict())

            self.assertEqual((path / 'manifest.json').read_bytes(), orig_manifest)
            self.assertEqual((path / 'source_events.jsonl').read_bytes(), orig_events)

    def test_r03_reset_experiment_rotates_bundle_and_handles_rotation_failure(self):
        now = [0]
        with tempfile.TemporaryDirectory() as tmp:
            bundle = Path(tmp) / 'run'
            prof = preset('manual-linear')
            rec = ExperimentRecorder(bundle, 'exp-1', prof.to_dict(), trace_level='full')
            engine = Engine(prof, clock=lambda: now[0], recorder=rec)
            engine.id = 'exp-1'
            h = engine.invoke('owner', 'FDwfDeviceOpen', [0])[0]['value']
            now[0] = 500_000
            engine.advance()

            engine.reset_experiment()
            # Old handle is invalid, new ID created, rotated dir -r2 created
            with self.assertRaises(DeviceError):
                engine.invoke('owner', 'FDwfAnalogInChannelCount', [h])
            self.assertNotEqual(engine.id, 'exp-1')
            rot_dir = Path(tmp) / 'run-r2'
            self.assertTrue((bundle / 'final_summary.json').is_file())
            self.assertTrue((rot_dir / 'manifest.json').is_file())
            self.assertEqual(json.loads((bundle / 'manifest.json').read_text())['experiment_id'], 'exp-1')
            self.assertEqual(json.loads((rot_dir / 'manifest.json').read_text())['experiment_id'], engine.id)

            # Simulate rotation failure on next reset -> detaches recorder, sets incomplete, raises DeviceError
            with patch.object(engine.recorder, 'rotate', side_effect=OSError('disk full')):
                with self.assertRaises(DeviceError):
                    engine.reset_experiment()
            self.assertIsNone(engine.recorder)
            self.assertTrue(engine.snapshot()['recorder_incomplete'])

    # --- R04: Bounded async writer, slow writer, overflow, and failure handling ---
    def test_r04_slow_writer_does_not_block_engine_advance(self):
        now = [0]
        with tempfile.TemporaryDirectory() as tmp:
            rec = ExperimentRecorder(Path(tmp) / 'slow', 'exp-slow', preset().to_dict())
            orig_write = rec._write_jsonl_sync

            def slow_write(filename, record):
                if filename == 'source_events.jsonl':
                    time.sleep(0.005)
                orig_write(filename, record)

            rec._write_jsonl_sync = slow_write
            engine = Engine(preset('manual-pulser'), clock=lambda: now[0], recorder=rec)
            t0 = time.perf_counter()
            now[0] = 1_000_000  # 1 ms @ 8.5 kHz -> 9 pulses
            engine.advance()
            advance_wall = time.perf_counter() - t0
            self.assertEqual(engine.counts['generated_pulses'], 9)
            self.assertLess(advance_wall, 0.02, f'advance() blocked on slow I/O: {advance_wall:.4f}s')

            rec.close(engine.snapshot(), timeout=5.0)
            lines = (Path(tmp) / 'slow' / 'source_events.jsonl').read_text().strip().splitlines()
            self.assertEqual(len(lines), 9)
            self.assertFalse(rec.incomplete)

    def test_r04_queue_overflow_write_failure_and_flush_failure_bound_errors(self):
        with tempfile.TemporaryDirectory() as tmp:
            # 1) Queue overflow with blocked writer
            rec_ov = ExperimentRecorder(Path(tmp) / 'ov', 'exp-ov', preset().to_dict(), max_queue=4)
            gate = threading.Event()
            orig_write = rec_ov._write_jsonl_sync

            def blocked_write(filename, record):
                gate.wait(timeout=1.0)
                orig_write(filename, record)

            rec_ov._write_jsonl_sync = blocked_write
            for i in range(60):
                rec_ov.record_source_event({'id': i})
            gate.set()
            rec_ov.close()
            self.assertTrue(rec_ov.incomplete)
            self.assertGreater(rec_ov.dropped_records, 0)
            self.assertLessEqual(len(rec_ov.recording_errors), 32)

            # 2) Repeated write & flush OSErrors must mark incomplete and bound errors
            rec_err = ExperimentRecorder(Path(tmp) / 'err', 'exp-err', preset().to_dict())
            rec_err._write_jsonl_sync = lambda *_a: (_ for _ in ()).throw(OSError('I/O failure'))
            for i in range(100):
                rec_err.record_source_event({'id': i})

            class BrokenFile:
                def flush(self): raise OSError('flush failed')
                def close(self): pass
                def write(self, _s): raise OSError('write failed')

            # Wait briefly for writer to process items, then test flush failure
            time.sleep(0.05)
            rec_err._files['errors.jsonl'].close()
            rec_err._files['errors.jsonl'] = BrokenFile()
            with self.assertRaises(OSError):
                rec_err.flush(timeout=2.0)
            rec_err.close()
            manifest = json.loads((Path(tmp) / 'err' / 'manifest.json').read_text())
            self.assertTrue(manifest['incomplete_recording'])
            self.assertLessEqual(len(manifest['recording_errors']), 32)


class Stage4GuiAndThreadTests(unittest.TestCase):
    def test_headless_server_imports_no_tk_or_matplotlib(self):
        root = Path(__file__).resolve().parents[2]
        code = (
            'import sys, gma_emulator.server, gma_emulator.engine; '
            'assert "tkinter" not in sys.modules and "matplotlib" not in sys.modules'
        )
        res = subprocess.run(
            [sys.executable, '-c', code],
            env={**os.environ, 'PYTHONPATH': str(root / 'src')},
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(res.returncode, 0, res.stderr)

    # --- R05: EquipmentPanel initialization, draft isolation, apply & reject ---
    def test_r05_equipment_panel_sync_drafts_apply_reject_and_revert(self):
        from gma_emulator.gui.equipment import EquipmentPanel
        panel = object.__new__(EquipmentPanel)
        panel._vars = {
            'pulser.rate_hz': _FakeVar('100'),
            'amp.coarse_gain': _FakeVar('1'),
            'att.db': _FakeVar('0'),
        }
        panel._eff_gain_var = _FakeVar('')
        panel._mismatch_var = _FakeVar('')
        panel._draft_var = _FakeVar('')
        panel.status_var = _FakeVar('')

        snap = Engine(preset('manual-linear')).snapshot()
        panel.sync_from_snapshot(snap)
        self.assertEqual(float(panel._vars['pulser.rate_hz'].get()), 8500.0)
        self.assertEqual(float(panel._vars['amp.coarse_gain'].get()), 5.0)
        self.assertEqual(float(panel._vars['att.db'].get()), 10.0)

        # User edits rate draft -> periodic snapshot must NOT overwrite active draft
        panel._on_var_edit('pulser.rate_hz')
        panel._vars['pulser.rate_hz'].set('2500')
        ext_snap = Engine(preset('manual-linear')).snapshot()
        ext_snap['equipment']['amplifier']['coarse_gain'] = 2.0
        panel.sync_from_snapshot(ext_snap)
        self.assertEqual(panel._vars['pulser.rate_hz'].get(), '2500')  # draft preserved!
        self.assertEqual(float(panel._vars['amp.coarse_gain'].get()), 2.0)  # non-dirty synced!

        # Server rejection keeps draft dirty and distinct
        panel.mark_rejected(EquipmentPanel.PULSER_KEYS, 'rate out of range')
        self.assertIn('pulser.rate_hz', panel._dirty)
        self.assertEqual(panel._vars['pulser.rate_hz'].get(), '2500')

        # Revert discards draft back to acknowledged state
        panel.revert_drafts()
        self.assertEqual(float(panel._vars['pulser.rate_hz'].get()), 8500.0)
        self.assertEqual(len(panel._dirty), 0)

        # Successful apply clears dirty keys and reconciles
        panel._on_var_edit('att.db')
        panel._vars['att.db'].set('20')
        ext_snap['equipment']['attenuator']['attenuation_db'] = 20.0
        ext_snap['source_revision'] = 3
        panel.mark_applied(EquipmentPanel.ATT_KEYS, ext_snap)
        self.assertNotIn('att.db', panel._dirty)
        self.assertEqual(float(panel._vars['att.db'].get()), 20.0)

    # --- R07: IPC worker never reads Tk variables ---
    def test_r07_ipc_worker_never_reads_tk_variables(self):
        from gma_emulator.gui.app import BenchApp
        from gma_emulator.gui.scope import ReferenceScopePanel

        main_tid = threading.get_ident()
        observed = []

        class CheckedVar(_FakeVar):
            def get(self):
                observed.append(threading.get_ident() == main_tid)
                return self.value

        app = object.__new__(BenchApp)
        app.stopping = threading.Event()
        app.cmd_queue = queue.Queue()
        app.ui_queue = queue.Queue()
        app.endpoint = 'unused'
        app._scope_params = (False, 'adc_c1', 5e-6)
        scope = object.__new__(ReferenceScopePanel)
        scope.frozen = False
        scope.window_var = CheckedVar('5')
        scope.tap_var = CheckedVar('adc_c1')
        app.scope_panel = scope

        app.cmd_queue.put(('poll', False, 'adc_c1', 5e-6))

        def fake_command(_ep, op, **_kw):
            if op == 'scope_preview':
                app.stopping.set()
                return {'tap': 'adc_c1', 'times_s': [0], 'voltages_v': [0]}
            return {}

        with patch('gma_emulator.gui.app.command', side_effect=fake_command):
            thread = threading.Thread(target=app._ipc_loop)
            thread.start()
            thread.join(2.0)
        self.assertFalse(thread.is_alive())
        self.assertEqual(observed, [])

    # --- R07 + Stage 4: Real Tk event loop test against live service ---
    def test_real_tk_event_loop_polling_apply_freeze_and_nonblocking_close(self):
        import tkinter as tk
        from gma_emulator.gui.app import BenchApp

        try:
            root = tk.Tk()
        except tk.TclError:
            self.skipTest('No X/Wayland display available in test environment')

        with tempfile.TemporaryDirectory(prefix='gma-gui-') as tmp:
            endpoint = str(Path(tmp) / 'bench.sock')
            svc = Service(endpoint, preset('manual-linear'))
            ready = threading.Event()
            srv_thread = threading.Thread(target=svc.serve, args=(ready,), daemon=True)
            srv_thread.start()
            self.assertTrue(ready.wait(timeout=3.0))
            try:
                app = BenchApp(root, endpoint, managed_proc=None)
                # Drive real Tk event loop until snapshot + preview arrive
                deadline = time.monotonic() + 4.0
                while time.monotonic() < deadline and app.last_snapshot is None:
                    root.update()
                    time.sleep(0.02)
                self.assertIsNotNone(app.last_snapshot)
                self.assertEqual(float(app.equip_panel._vars['pulser.rate_hz'].get()), 8500.0)
                self.assertIsNotNone(app.scope_panel.last_preview)

                # Test live equipment Apply through the real Tk event loop
                app.equip_panel._vars['att.db'].set('20')
                app.equip_panel._apply_attenuator()
                deadline = time.monotonic() + 3.0
                while time.monotonic() < deadline and (app.last_snapshot or {}).get('source_revision', 0) < 1:
                    root.update()
                    time.sleep(0.02)
                self.assertEqual(app.last_snapshot['equipment']['attenuator']['attenuation_db'], 20.0)

                # Test Freeze + Single-shot
                app.scope_panel._toggle_freeze()
                self.assertTrue(app.scope_panel.frozen)
                app.scope_panel.tap_var.set('attenuator')
                app.scope_panel.request_once()
                deadline = time.monotonic() + 3.0
                while time.monotonic() < deadline and app.scope_panel.last_preview.get('tap') != 'attenuator':
                    root.update()
                    time.sleep(0.02)
                self.assertEqual(app.scope_panel.last_preview['tap'], 'attenuator')

                # Non-blocking close during outstanding/normal operation
                t_close = time.perf_counter()
                app.close_gui_only()
                self.assertLess(time.perf_counter() - t_close, 0.5)
            finally:
                svc.stop()
                srv_thread.join(timeout=3.0)


if __name__ == '__main__':
    unittest.main()
