"""Real Unix socket and separate service process; needs local IPC permissions."""

from contextlib import contextmanager
import ctypes
from dataclasses import asdict
import importlib.util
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

from gma_emulator.control import command
from gma_emulator.dwf_adapter import connect
from gma_emulator.models import Profile, Source, Timing
from gma_emulator.protocol import Connection

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "legacy"))
if not (ROOT / "legacy/waveforms_ads.py").is_file():
    raise unittest.SkipTest("Optional legacy archive is not available")
import waveforms_ads as driver


@contextmanager
def service(profile=None):
    with tempfile.TemporaryDirectory(prefix='gma-ipc-') as directory:
        directory=Path(directory)
        endpoint=str(directory/'device.sock')
        config=directory/'profile.json'
        config.write_text(json.dumps((profile or Profile()).to_dict()))
        environment={**os.environ, 'PYTHONPATH':str(ROOT/'src')}
        with (directory/'stderr.log').open('w+') as log:
            process=subprocess.Popen([sys.executable,'-B','-m','gma_emulator.server',
                '--endpoint',endpoint,'--profile',str(config)],cwd=ROOT,env=environment,
                stdout=log,stderr=log)
            try:
                deadline=time.monotonic()+5
                while time.monotonic()<deadline:
                    if process.poll() is not None:
                        log.seek(0)
                        raise RuntimeError(log.read())
                    if Path(endpoint).exists(): break
                    time.sleep(.01)
                else: raise RuntimeError('Emulator did not start')
                yield endpoint
            finally:
                process.terminate()
                try: process.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=2)


def configure(device, channel=0):
    device.analog_in_set_sample_rate(100e6)
    device.analog_in_set_buffer_size(500)
    device.analog_in_channel_enable(channel)
    device.analog_in_set_trigger_source(driver.trigsrcDetectorAnalogIn)
    device.analog_in_set_trigger_channel(channel)
    device.analog_in_set_trigger_level(.15)
    device.analog_in_set_trigger_auto_timeout(0)
    device.analog_in_configure()


def done(device):
    deadline=time.monotonic()+1
    while device.analog_in_status(read_data=False)!=driver.DwfStateDone:
        if time.monotonic()>deadline: raise AssertionError('Capture not done')
        time.sleep(.001)


class IntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.service_context=service()
        cls.endpoint=cls.service_context.__enter__()

    @classmethod
    def tearDownClass(cls): cls.service_context.__exit__(None,None,None)

    def setUp(self):
        command(self.endpoint,'set_present',present=True)
        command(self.endpoint,'set_source',patch=asdict(Source()))
        self.library=connect(self.endpoint)
        self.loader=patch.object(driver,'_load_dwf',return_value=self.library)
        self.loader.start()
        self.device=driver.WaveFormsADS()

    def tearDown(self):
        self.device.close()
        self.library.close_transport()
        self.loader.stop()

    def test_native_shapes_enumeration_and_readback(self):
        info=driver.WaveFormsADS.enumerate()
        self.assertEqual(info[0]['serial'],'MOCK0001')
        self.assertTrue(info[0]['is_open'])
        self.device.analog_in_set_sample_rate(1e9)
        self.device.analog_in_set_buffer_size(1000000)
        self.assertEqual(self.device.analog_in_get_sample_rate(),100e6)
        self.assertEqual(self.device.analog_in_get_buffer_size(),65536)

    def test_real_capture_wrapper_and_local_cached_copy(self):
        self.device.analog_in_set_range(0,2.5)
        data=self.device.analog_in_capture(channel=0,sample_rate_hz=100e6,buffer_size=500,
            trigger_level_v=.15,auto_timeout_s=0,timeout_s=1)
        expected=-2.5+round(3/(5/(2**14-1)))*(5/(2**14-1))
        self.assertEqual(data.shape,(500,))
        self.assertAlmostEqual(float(data.max()),expected)
        self.assertEqual(self.device.analog_in_get_range(0),5)
        rpc=self.library.metrics['rpc_calls']
        again=self.device.analog_in_get_data(0,500)
        self.assertEqual(self.library.metrics['rpc_calls'],rpc)
        np.testing.assert_array_equal(data,again)
        data[:]=-99
        self.assertGreater(again.max(),.4)

    def test_status_false_requires_explicit_snapshot(self):
        configure(self.device)
        done(self.device)
        with self.assertRaisesRegex(driver.DWFError,'NO_SNAPSHOT'):
            self.device.analog_in_get_data(0,500)
        self.device.analog_in_status(read_data=True)
        self.assertGreater(self.device.analog_in_get_data(0,500).max(),.4)
        received=self.library.metrics['frames_received']
        self.device.analog_in_status(read_data=True)
        self.assertEqual(self.library.metrics['frames_received'],received)

    def test_disconnect_error_and_reconnect_have_new_handle(self):
        old=self.device._hdwf.value
        command(self.endpoint,'set_present',present=False)
        with self.assertRaisesRegex(driver.DWFError,'disconnected'):
            self.device.analog_in_status()
        self.assertEqual(driver.WaveFormsADS.enumerate(),[])
        command(self.endpoint,'set_present',present=True)
        replacement=driver.WaveFormsADS()
        try: self.assertNotEqual(old,replacement._hdwf.value)
        finally: replacement.close()

    def test_close_transport_releases_busy_lease(self):
        second=connect(self.endpoint)
        try:
            handle=ctypes.c_int()
            self.assertEqual(second.FDwfDeviceOpen(-1,ctypes.byref(handle)),0)
            self.library.close_transport()
            deadline=time.monotonic()+1
            while command(self.endpoint)['device_open']:
                if time.monotonic()>deadline: self.fail('Dead client lease was not released')
                time.sleep(.005)
            self.assertEqual(second.FDwfDeviceOpen(-1,ctypes.byref(handle)),1)
            self.assertEqual(second.FDwfDeviceClose(handle),1)
        finally: second.close_transport()

    def test_sdk_client_cannot_change_source(self):
        connection=Connection(self.endpoint,'sdk')
        try:
            reply,_=connection.request('set_source',patch={'rate_hz':0})
            self.assertFalse(reply['ok'])
            self.assertEqual(reply['error']['code'],'FORBIDDEN')
            self.assertEqual(command(self.endpoint)['source']['rate_hz'],100)
        finally: connection.close()

    def test_no_signal_uses_original_timeout(self):
        command(self.endpoint,'set_source',patch={'enabled':False})
        with self.assertRaises(TimeoutError):
            self.device.analog_in_capture(channel=0,sample_rate_hz=100e6,buffer_size=500,
                trigger_level_v=.15,auto_timeout_s=0,timeout_s=.03)

    def test_separate_clients_do_not_restart_source(self):
        before=command(self.endpoint)
        self.device.close()
        time.sleep(.025)
        after=command(self.endpoint)
        self.assertEqual(before['experiment_id'],after['experiment_id'])
        self.assertGreater(after['counts']['generated_pulses'],before['counts']['generated_pulses'])

    def test_long_source_history_keeps_snapshot_under_protocol_limit(self):
        command(self.endpoint,'set_source',patch={'rate_hz':100000})
        deadline=time.monotonic()+1
        baseline=command(self.endpoint)['counts']['generated_pulses']
        while True:
            snapshot=command(self.endpoint)
            if snapshot['counts']['generated_pulses']-baseline>2500: break
            if time.monotonic()>deadline: self.fail('Source did not advance')
            time.sleep(.005)
        self.assertLessEqual(len(snapshot['recent_source_events']),64)

    def test_real_legacy_worker_acquires_through_ipc(self):
        import matplotlib
        matplotlib.use('Agg')
        spec=importlib.util.spec_from_file_location('gma_emulator_legacy_test',ROOT/'legacy/pulse_height_analyzer_rate_count.py')
        app=importlib.util.module_from_spec(spec)
        with patch.object(matplotlib,'use'): spec.loader.exec_module(app)
        parameters=dict(channel=0,sample_rate=100e6,buffer_size=500,trigger_level=.15,
            slope=0,y_range=2.5,y_offset=0,invert=False,filter_enable=False)
        captures=queue.Queue(maxsize=20)
        worker=app.AcqWorker(self.device,parameters,captures)
        worker.start()
        try:
            for _ in range(3):
                frame=captures.get(timeout=2)
                self.assertIsInstance(frame,np.ndarray)
                self.assertEqual(frame.shape,(500,))
                self.assertGreater(frame.max(),.4)
        finally:
            worker.stop()
            worker._thread.join(.5)
        self.assertFalse(worker._thread.is_alive())


class FaultIntegrationTests(unittest.TestCase):
    def test_transport_deadline_and_power_control_interrupt_long_delay(self):
        profile=Profile(timing=Timing(configure_ms=1000))
        with service(profile) as endpoint:
            library=connect(endpoint,timeout_s=.05)
            try:
                handle=ctypes.c_int()
                self.assertEqual(library.FDwfDeviceOpen(-1,ctypes.byref(handle)),1)
                before=time.monotonic()
                self.assertEqual(library.FDwfAnalogInChannelRangeSet(handle,0,ctypes.c_double(2.5)),0)
                self.assertLess(time.monotonic()-before,.5)
                message=ctypes.create_string_buffer(512)
                library.FDwfGetLastErrorMsg(message)
                self.assertIn(b'timed out',message.value)
                deadline=time.monotonic()+1
                while command(endpoint)['device_open']:
                    if time.monotonic()>deadline: self.fail('Timed-out lease not released')
                    time.sleep(.005)
            finally: library.close_transport()

    def test_server_exit_has_useful_local_error_without_native_fallback(self):
        with service() as endpoint:
            library=connect(endpoint)
            command(endpoint,'shutdown')
            time.sleep(.03)
            result=library.FDwfGetVersion(ctypes.create_string_buffer(32))
            self.assertEqual(result,0)
            message=ctypes.create_string_buffer(512)
            self.assertEqual(library.FDwfGetLastErrorMsg(message),1)
            self.assertIn(b'MOCK_CONNECTION',message.value)
            library.close_transport()

    def test_disconnect_interrupts_configuration_without_holding_engine_lock(self):
        with service(Profile(timing=Timing(configure_ms=1000))) as endpoint:
            library=connect(endpoint)
            handle=ctypes.c_int()
            library.FDwfDeviceOpen(-1,ctypes.byref(handle))
            result=[]
            worker=threading.Thread(target=lambda: result.append(
                library.FDwfAnalogInChannelRangeSet(handle,0,ctypes.c_double(2.5))))
            worker.start()
            try:
                deadline=time.monotonic()+1
                while command(endpoint)['sdk_calls'].get('FDwfAnalogInChannelRangeSet',0)==0:
                    if time.monotonic()>deadline: self.fail('Configuration did not reach service')
                    time.sleep(.002)
                start=time.monotonic()
                command(endpoint,'set_present',present=False)
                worker.join(.5)
                self.assertFalse(worker.is_alive())
                self.assertLess(time.monotonic()-start,.5)
                self.assertEqual(result,[0])
            finally:
                library.close_transport()
                worker.join(2)


if __name__=='__main__': unittest.main()
