import json
import struct
import unittest

import numpy as np

from gma_emulator.engine import DeviceError, Engine
from gma_emulator.models import Profile, Source, Timing, preset
from gma_emulator.protocol import ProtocolError, receive, send


class Clock:
    def __init__(self): self.ns = 0
    def __call__(self): return self.ns
    def advance(self, seconds): self.ns += round(seconds*1e9)


class EngineTests(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.engine = Engine(clock=self.clock)
        self.handle = self.call('FDwfDeviceOpen', [-1])[0]['value']

    def call(self, name, args=None):
        return self.engine.invoke('client', name, args if args is not None else [self.handle])

    def configure(self, channel=0):
        for stem, args in (
            ('FrequencySet', [100e6]), ('BufferSizeSet', [500]),
            ('ChannelEnableSet', [channel, 1]), ('TriggerSourceSet', [2]),
            ('TriggerChannelSet', [channel]), ('TriggerLevelSet', [.15])):
            self.call('FDwfAnalogIn'+stem, [self.handle, *args])
        self.call('FDwfAnalogInConfigure', [self.handle, 1, 1])

    def advance(self, seconds):
        self.clock.advance(seconds)
        self.engine.advance()

    def test_periodic_half_open_count_and_continuous_closed_source(self):
        self.engine.release('client')
        self.advance(1)
        self.assertEqual(self.engine.counts['generated_pulses'], 100)
        self.advance(1)
        self.assertEqual(self.engine.counts['generated_pulses'], 200)
        self.assertEqual(sum(self.engine.exposure_ns.values()), 2_000_000_000)

    def test_manual_8500_pulses_one_second(self):
        engine = Engine(preset('manual-pulser'), self.clock)
        self.clock.advance(1)
        engine.advance()
        self.assertEqual(engine.counts['generated_pulses'], 8500)
        self.assertLessEqual(len(engine.pulses), 1100)
        self.assertLessEqual(len(engine.ledger), 1024)

    def test_readback_and_reset_source_preservation(self):
        self.call('FDwfAnalogInChannelRangeSet', [self.handle, 0, 2.5])
        self.call('FDwfAnalogInChannelOffsetSet', [self.handle, 0, .25])
        self.advance(.1)
        before = self.engine.counts['generated_pulses']
        self.call('FDwfAnalogInReset')
        self.assertEqual(self.call('FDwfAnalogInChannelRangeGet', [self.handle, 0])[0]['value'], 5)
        self.assertEqual(self.call('FDwfAnalogInChannelOffsetGet', [self.handle, 0])[0]['value'], 0)
        self.assertEqual(self.engine.counts['generated_pulses'], before)

    def test_configure_once_preserves_settings(self):
        self.configure()
        self.call('FDwfAnalogInChannelRangeSet', [self.handle, 0, .4])
        self.call('FDwfAnalogInConfigure', [self.handle, 0, 1])
        self.advance(.02)
        frame, data = self.call('FDwfAnalogInStatus', [self.handle, 1])
        values = np.frombuffer(data, dtype='<f8')
        self.assertEqual(frame['state'], 2)
        self.assertAlmostEqual(float(values.max()), .2)

    def test_exact_frame_and_snapshot_cache_metadata(self):
        self.configure()
        self.advance(.02)
        response, data = self.call('FDwfAnalogInStatus', [self.handle, 1])
        self.assertEqual(len(data), 4000)
        self.assertEqual(response['frame']['sample_count'], 500)
        expected = -2.5+round((.5+2.5)/(5/(2**14-1)))*(5/(2**14-1))
        self.assertAlmostEqual(float(np.frombuffer(data, dtype='<f8').max()), expected)
        repeated, repeated_data = self.call('FDwfAnalogInStatus', [self.handle, 1])
        self.assertEqual(response['frame']['id'], repeated['frame']['id'])
        self.assertTrue(repeated['frame']['cached'])
        self.assertEqual(repeated_data, b'')
        self.assertEqual(self.engine.counts['snapshots_prepared'], 1)

    def test_status_false_does_not_prepare_samples(self):
        self.configure()
        self.advance(.02)
        response, data = self.call('FDwfAnalogInStatus', [self.handle, 0])
        self.assertEqual(response['state'], 2)
        self.assertNotIn('frame', response)
        self.assertFalse(data)
        self.assertEqual(self.engine.counts['snapshots_prepared'], 0)

    def test_done_never_implicitly_rearms(self):
        self.configure()
        self.advance(.02)
        self.advance(1)
        self.assertEqual(self.engine.counts['triggered_frames'], 1)
        self.assertGreater(self.engine.counts['missed_unarmed'], 90)

    def test_wrong_channel_and_threshold_rejection(self):
        self.configure(channel=1)
        self.advance(.02)
        self.assertEqual(self.engine.counts['triggered_frames'], 0)
        self.assertGreater(self.engine.counts['unrouted_or_disabled'], 0)
        self.configure()
        self.call('FDwfAnalogInTriggerLevelSet', [self.handle, 1.5])
        self.call('FDwfAnalogInConfigure', [self.handle, 0, 1])
        self.advance(.02)
        self.assertGreater(self.engine.counts['trigger_ineligible'], 0)

    def test_delayed_prefill_does_not_queue_old_pulses(self):
        self.configure()
        self.call('FDwfAnalogInConfigure', [self.handle, 1, 1])
        self.engine.config_ready_ns = 30_000_000
        self.engine.arm_at_ns = 30_002_500
        self.advance(.03)
        self.assertEqual(self.engine.counts['triggered_frames'], 0)
        self.advance(.02)
        self.assertEqual(self.engine.counts['triggered_frames'], 1)
        self.assertGreaterEqual(self.engine.frame['trigger_ns'], 40_000_000)

    def test_frozen_frame_not_changed_by_late_gain_change(self):
        self.configure()
        self.advance(.02)
        before = self.engine.frame['samples'].copy()
        self.engine.set_source({'gain': 3})
        np.testing.assert_array_equal(before, self.engine.frame['samples'])

    def test_seed_and_snapshot_cadence_do_not_change_source_events(self):
        sequences=[]
        for frequent in (True, False):
            clock=Clock()
            engine=Engine(Profile(source=Source(mode='poisson', rate_hz=100)),clock)
            for _ in range(10):
                clock.advance(.01)
                if frequent: engine.snapshot()
            engine.advance()
            sequences.append(list(engine.ledger))
        self.assertEqual(*sequences)

    def test_control_changes_validate_atomically(self):
        original = self.engine.source
        with self.assertRaises(ValueError): self.engine.set_source({'rate_hz': -1})
        self.assertIs(self.engine.source, original)

    def test_exclusive_ownership_and_stale_handles(self):
        with self.assertRaises(DeviceError): self.engine.invoke('other','FDwfDeviceOpen',[-1])
        self.engine.release('client')
        other = self.engine.invoke('other','FDwfDeviceOpen',[-1])[0]['value']
        self.assertNotEqual(other, self.handle)
        with self.assertRaises(DeviceError): self.call('FDwfAnalogInStatus',[self.handle,1])

    def test_presence_change_invalidates_owner_without_resetting_source(self):
        self.engine.set_present(False)
        self.assertIsNone(self.engine.owner)
        with self.assertRaises(DeviceError): self.call('FDwfDeviceOpen',[-1])
        self.advance(.5)
        self.assertEqual(self.engine.counts['generated_pulses'], 50)
        self.engine.set_present(True)
        self.assertNotEqual(self.call('FDwfDeviceOpen',[-1])[0]['value'], self.handle)

    def test_normal_wait_and_automatic_trigger(self):
        self.engine.set_source({'enabled':False})
        self.configure()
        self.advance(.1)
        self.assertEqual(self.engine.state(), 1)
        self.call('FDwfAnalogInTriggerAutoTimeoutSet',[self.handle,.01])
        self.call('FDwfAnalogInConfigure',[self.handle,0,1])
        self.advance(.02)
        self.assertEqual(self.engine.state(), 2)
        self.assertEqual(self.engine.counts['automatic_frames'], 1)

    def test_unsupported_modes_and_functions_fail(self):
        for name,args in [('FDwfAnalogOutCount',[self.handle]),
                          ('FDwfAnalogInAcquisitionModeSet',[self.handle,3]),
                          ('FDwfAnalogInTriggerHysteresisSet',[self.handle,.1])]:
            with self.assertRaises(DeviceError): self.call(name,args)

    def test_rearm_does_not_charge_full_configuration_delay(self):
        engine=Engine(Profile(timing=Timing(call_ms=1,configure_ms=9)),self.clock)
        self.assertAlmostEqual(engine.latency_s('FDwfAnalogInConfigure',[1,1,1]),.010)
        self.assertAlmostEqual(engine.latency_s('FDwfAnalogInConfigure',[1,0,1]),.001)
        self.assertAlmostEqual(engine.latency_s('FDwfAnalogInChannelRangeSet'),.010)
        engine.auto_configure=0
        self.assertAlmostEqual(engine.latency_s('FDwfAnalogInChannelRangeSet'),.001)

    def test_autoconfigure_delay_has_configuration_exposure_and_loss_category(self):
        self.engine.invoke('client','FDwfAnalogInChannelRangeSet',[self.handle,0,2.5],ready_delay_s=.03)
        self.advance(.02)
        self.assertEqual(self.engine.state(),4)
        self.assertEqual(self.engine.counts['missed_unarmed_state_4'],2)
        self.advance(.02)
        self.assertEqual(self.engine.state(),0)
        self.assertEqual(self.engine.exposure_ns['4'],30_000_000)


class Buffer:
    def __init__(self, data=b''): self.data=bytearray(data)
    def recv(self, size):
        chunk=self.data[:min(size,3)]
        del self.data[:len(chunk)]
        return bytes(chunk)
    def sendall(self, data): self.data.extend(data)


class ProtocolTests(unittest.TestCase):
    def test_fragmented_round_trip(self):
        buffer=Buffer()
        send(buffer, {'request_id':1},b'waveform')
        metadata,data=receive(buffer)
        self.assertEqual(metadata['request_id'],1)
        self.assertEqual(data,b'waveform')

    def test_truncated_and_unbounded_packets_fail(self):
        for packet in (b'\0\0',struct.pack('!I',1000000)):
            with self.assertRaises((EOFError,ProtocolError)): receive(Buffer(packet))

    def test_nan_and_bad_payload_lengths_rejected(self):
        for metadata in (b'{"x":NaN}',b'{"payload_bytes":-1}',b'{"payload_bytes":true}'):
            with self.assertRaises(ProtocolError):
                receive(Buffer(struct.pack('!I',len(metadata))+metadata))

    def test_profile_roundtrip_and_invalid_settings(self):
        profile=preset('manual-pulser')
        self.assertEqual(Profile.from_dict(json.loads(json.dumps(profile.to_dict()))),profile)
        for settings in ({'rate_hz':-1},{'wired_channel':2},{'rise_s':1},{'enabled':1}):
            with self.assertRaises(ValueError): Source(**settings)


if __name__=='__main__': unittest.main()
