"""Physical pulse model through the unchanged DWF-shaped transport boundary."""
from dataclasses import asdict, replace
import json
from pathlib import Path
import subprocess
import sys
import threading
import numpy as np
import pytest
from benchmarks.gma.acquisition import isolated_service
from gma.devices.waveforms import WaveFormsDevice
from gma.models import AcquisitionConfig
from gma_emulator.control import command
from gma_emulator.dwf_adapter import connect
from gma_emulator.models import preset
from gma_emulator.response_demo import generate


def test_headless_pmt_hv_trigger_readout_and_live_gain():
    equipment=preset('scintillation-demo').equipment
    equipment=replace(equipment,detector=replace(equipment.detector,
        energy_distribution='mono',photoelectron_statistics=False,hv_enabled=False))
    with isolated_service() as (endpoint,_):
        command(endpoint,'set_equipment',patch=asdict(equipment))
        device=WaveFormsDevice(library_factory=lambda:connect(endpoint),settle_s=0)
        try:
            device.configure(AcquisitionConfig(buffer_samples=1000,capture_timeout_s=.1,trigger_level_v=.12))
            with pytest.raises(TimeoutError):device.capture(threading.Event(),.1)
            dark=command(endpoint)
            assert dark['counts'].get('generated_detector_events',0)>0
            assert dark['counts'].get('triggered_frames',0)==0
            command(endpoint,'set_equipment',patch={'detector':{'hv_enabled':True}})
            samples=device.capture(threading.Event(),.5).samples
            saved=samples.copy()
            assert samples.max()>.5
            assert samples.min()<-.2
            truth=command(endpoint)
            assert truth['pulse_model']=='effective-scintillation-rc-v1'
            assert any(row.get('charge_c',0)>0 for row in truth['recent_source_events'])
            command(endpoint,'set_equipment',patch={'amplifier':{'coarse_gain':200}})
            reduced=device.capture(threading.Event(),.5).samples
            assert reduced.max()==pytest.approx(saved.max()/2,abs=.002)
            np.testing.assert_array_equal(samples,saved)
        finally:device.close()


def test_reproducible_isolated_waveform_export(tmp_path):
    profile=preset('scintillation-demo')
    a,b=tmp_path/'a',tmp_path/'b'
    first=generate(profile,a,events=3,sample_rate_hz=10e6)
    second=generate(profile,b,events=3,sample_rate_hz=10e6)
    assert first['waveforms_sha256']==second['waveforms_sha256']
    assert (a/'waveforms.csv').read_bytes()==(b/'waveforms.csv').read_bytes()
    assert all(t['charge_c']>0 and t['amplifier_min_v']<0 for t in first['traces'])
    from gma.api import open_csv
    dataset=open_csv(a/'peaks.csv')
    assert len(dataset.events)==3
    assert not dataset.has_elapsed_times
    assert [event.pulse_height_v for event in dataset.events]==[trace['adc_peak_v'] for trace in first['traces']]
    assert not first['calibrated']
    with pytest.raises(FileExistsError):generate(profile,a)


def test_response_modules_do_not_import_gui():
    code=('import sys; import gma_emulator.response_demo, gma_emulator.response; '
          'assert "tkinter" not in sys.modules; assert "matplotlib" not in sys.modules')
    result=subprocess.run([sys.executable,'-c',code],capture_output=True,text=True)
    assert result.returncode==0,result.stderr
