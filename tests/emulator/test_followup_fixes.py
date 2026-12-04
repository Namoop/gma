"""Regression coverage for pending edits and storage-isolated recorder lifecycle."""
import json
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from gma_emulator.engine import DeviceError, Engine
from gma_emulator.models import preset
from gma_emulator.recording import ExperimentRecorder
from gma_emulator.server import Service


class Var:
    def __init__(self, value=''): self.value = value
    def get(self): return self.value
    def set(self, value): self.value = value


class PendingEditTests(unittest.TestCase):
    def test_queued_acknowledgements_and_rejection_preserve_new_drafts(self):
        from gma_emulator.gui.equipment import EquipmentPanel
        panel = object.__new__(EquipmentPanel)
        panel._vars = {'pulser.rate_hz': Var('100')}
        panel._eff_gain_var, panel._mismatch_var = Var(), Var()
        snapshot = Engine(clock=lambda: 0).snapshot()
        panel.sync_from_snapshot(snapshot)
        sent = []
        panel.on_command = lambda op, **kw: sent.append(kw['_section_keys'])
        for value in ('200', '300'):
            panel._vars['pulser.rate_hz'].set(value)
            panel._on_var_edit('pulser.rate_hz')
            panel._submit_equipment({}, panel.PULSER_KEYS, 'Pulser')
        panel._vars['pulser.rate_hz'].set('400')
        panel._on_var_edit('pulser.rate_hz')
        for token, value in zip(sent, (200, 300)):
            snapshot['equipment']['pulser']['rate_hz'] = value
            panel.mark_applied(token, snapshot)
            self.assertEqual(panel._vars['pulser.rate_hz'].get(), '400')
            self.assertIn('pulser.rate_hz', panel._dirty)
        panel.mark_rejected(sent[-1], 'rejected')
        self.assertEqual(panel._vars['pulser.rate_hz'].get(), '400')
        # A matching acknowledgement clears only its own generation.
        panel._submit_equipment({}, panel.PULSER_KEYS, 'Pulser')
        snapshot['equipment']['pulser']['rate_hz'] = 400
        panel.mark_applied(sent[-1], snapshot)
        self.assertNotIn('pulser.rate_hz', panel._dirty)
        # A late rejection must not re-dirty a deliberately reverted draft.
        panel.revert_drafts()
        panel.mark_rejected(sent[-1], 'late rejection')
        self.assertNotIn('pulser.rate_hz', panel._dirty)


class RecorderLifecycleTests(unittest.TestCase):
    def test_close_deadline_and_retry_during_write_flush_and_manifest(self):
        for stage in ('write', 'flush', 'manifest'):
            with self.subTest(stage=stage), tempfile.TemporaryDirectory() as tmp:
                rec = ExperimentRecorder(Path(tmp), 'old', preset().to_dict(), max_queue=2)
                entered, release = threading.Event(), threading.Event()
                writer_ids = []
                def stall():
                    writer_ids.append(threading.get_ident())
                    entered.set()
                    release.wait(3)
                if stage == 'write':
                    original = rec._write_jsonl_sync
                    def slow_write(*args): stall(); original(*args)
                    rec._write_jsonl_sync = slow_write
                elif stage == 'flush':
                    original_file = rec._files['source_events.jsonl']
                    class SlowFile:
                        def write(self, text): return original_file.write(text)
                        def flush(self): stall(); original_file.flush()
                        def close(self): original_file.close()
                    rec._files['source_events.jsonl'] = SlowFile()
                else:
                    original_json = rec._write_json
                    def slow_json(path, data):
                        if path.name == 'manifest.json': stall()
                        original_json(path, data)
                    rec._write_json = slow_json
                rec.record_source_event({'id': 1})
                if stage == 'write':
                    self.assertTrue(entered.wait(1))
                    # Fill the queue: close must not need a free queue slot.
                    rec.record_source_event({'id': 2})
                    rec.record_source_event({'id': 3})
                try:
                    start = time.monotonic()
                    self.assertFalse(rec.close({'experiment_id': 'old'}, timeout=.05))
                    self.assertLess(time.monotonic() - start, .3)
                    self.assertTrue(entered.wait(1))
                    self.assertTrue(rec.finalizing)
                    self.assertFalse(rec._closed)
                    self.assertTrue(rec._files or stage == 'manifest')
                finally:
                    release.set()
                    self.assertTrue(rec.close(timeout=2))
                    rec._thread.join(1)
                self.assertFalse(rec._thread.is_alive())
                self.assertFalse(rec.finalizing)
                self.assertEqual(set(writer_ids), {rec._thread.ident})
                manifest = json.loads((Path(tmp) / 'manifest.json').read_text())
                self.assertIn('closed_utc', manifest)
                self.assertFalse(manifest['incomplete_recording'])
                rows = [json.loads(line) for line in (Path(tmp) / 'source_events.jsonl').read_text().splitlines()]
                self.assertEqual([r['id'] for r in rows], [1, 2, 3] if stage == 'write' else [1])


class ResetIsolationTests(unittest.TestCase):
    def assert_busy(self, service):
        for role, request in (
            ('control', {'op': 'snapshot'}),
            ('control', {'op': 'set_present', 'present': False}),
            ('control', {'op': 'reset_experiment'}),
            ('sdk', {'op': 'sdk', 'function': 'FDwfAnalogInStatus', 'args': [1, 0]}),
        ):
            start = time.monotonic()
            with self.assertRaises(DeviceError) as caught:
                service._request('review', role, request, None)
            self.assertEqual(caught.exception.code, 'RESET_IN_PROGRESS')
            self.assertLess(time.monotonic() - start, .1)

    def test_reset_isolates_old_writer_and_new_bundle_creation(self):
        for stage in ('writer', 'new_bundle'):
            with self.subTest(stage=stage), tempfile.TemporaryDirectory() as tmp:
                rec = ExperimentRecorder(Path(tmp) / 'bundle', 'old', preset().to_dict())
                service = Service('unused', preset(), recorder=rec)
                service.engine.id = 'old'
                entered, release = threading.Event(), threading.Event()
                original_write = rec._write_jsonl_sync
                def delayed_write(*args):
                    entered.set(); release.wait(3); original_write(*args)
                original_json = ExperimentRecorder._write_json
                def delayed_json(instance, path, data):
                    if instance is not rec and path.name == 'profile.json':
                        entered.set(); release.wait(3)
                    original_json(instance, path, data)
                if stage == 'writer':
                    rec._write_jsonl_sync = delayed_write
                    rec.record_source_event({'id': 1})
                    self.assertTrue(entered.wait(1))
                results, failures = [], []
                def reset():
                    try: results.append(service._request('review', 'control', {'op': 'reset_experiment'}, None))
                    except Exception as exc: failures.append(exc)
                with patch.object(ExperimentRecorder, '_write_json', delayed_json):
                    worker = threading.Thread(target=reset)
                    worker.start()
                    try:
                        self.assertTrue(entered.wait(1))
                        deadline = time.monotonic() + 1
                        while not service.resetting and time.monotonic() < deadline: time.sleep(.001)
                        self.assertTrue(service.resetting)
                        self.assert_busy(service)
                    finally:
                        release.set()
                        worker.join(3)
                self.assertFalse(worker.is_alive())
                self.assertEqual(failures, [])
                new_rec = service.engine.recorder
                try:
                    new_id = results[0][0]['snapshot']['experiment_id']
                    self.assertNotEqual(new_id, 'old')
                    self.assertEqual(new_rec.experiment_id, new_id)
                    self.assertFalse(service.resetting)
                    service.engine.record_error('test', 'TEST', 'new experiment')
                finally:
                    self.assertTrue(new_rec.close())
                old_rows = (rec.root / 'source_events.jsonl').read_text().splitlines()
                self.assertTrue(all(json.loads(row)['experiment_id'] == 'old' for row in old_rows))
                new_rows = (new_rec.root / 'errors.jsonl').read_text().splitlines()
                self.assertTrue(all(json.loads(row)['experiment_id'] == new_id for row in new_rows))

    def test_rotation_failure_unfreezes_service_and_marks_recording_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            rec = ExperimentRecorder(Path(tmp), 'old', preset().to_dict())
            service = Service('unused', preset(), recorder=rec)
            old_id = service.engine.id
            try:
                with patch.object(rec, 'rotate', side_effect=OSError('disk full')):
                    with self.assertRaises(DeviceError) as caught:
                        service._request('review', 'control', {'op': 'reset_experiment'}, None)
                self.assertEqual(caught.exception.code, 'RECORDING_ERROR')
                self.assertFalse(service.resetting)
                snap = service._request('review', 'control', {'op': 'snapshot'}, None)[0]['snapshot']
                self.assertEqual(snap['experiment_id'], old_id)
                self.assertTrue(snap['recorder_incomplete'])
                self.assertIsNone(service.engine.recorder)
            finally:
                rec.close()


if __name__ == '__main__': unittest.main()
