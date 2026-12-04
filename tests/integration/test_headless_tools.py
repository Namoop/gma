"""Exercise actual harness isolation and additive scenario control over IPC."""
import json
from pathlib import Path
import subprocess
import sys
import time
from unittest.mock import patch
import pytest
from benchmarks.gma.acquisition import isolated_service, run
from gma_emulator.control import command


def test_scenario_protocol_reset_validation_and_completion():
    path=Path(__file__).resolve().parents[2]/'benchmarks/emulator/scenarios/pulse_disconnect.json'
    with isolated_service() as (endpoint,_):
        previous=command(endpoint)['experiment_id']
        with pytest.raises(RuntimeError):command(endpoint,'start_scenario',scenario=None)
        assert command(endpoint)['experiment_id']==previous
        result=command(endpoint,'start_scenario',scenario=json.loads(path.read_text()))
        assert result['experiment_id']!=previous
        deadline=time.monotonic()+3
        while result['scenario']['status']!='completed' and time.monotonic()<deadline:
            time.sleep(.03);result=command(endpoint)
        assert result['scenario']['status']=='completed'
        assert result['scenario']['executed_actions']==4
        assert result['counts']['generated_pulses']==2
        assert result['present']


def test_headless_harness_never_loads_native_and_drains_workflow():
    with patch('gma.devices.waveforms.load_native_dwf',side_effect=AssertionError('native fallback')):
        result=run('rebuilt',25,.001,.2,'workflow')
    assert not result.get('error')
    assert result['received']>0
    assert result['status']['committed']==result['received']
    assert result['status']['pending_recovery']==0
    assert result['source_outcome_residual']==0
    assert result['truth_after']['device_open'] is False


def test_headless_tools_import_no_gui_modules():
    code=('import sys; import benchmarks.gma.offline, benchmarks.gma.acquisition, benchmarks.gma.storage; '
          'assert "tkinter" not in sys.modules; assert "matplotlib" not in sys.modules')
    completed=subprocess.run([sys.executable,'-c',code],capture_output=True,text=True)
    assert completed.returncode==0,completed.stderr
