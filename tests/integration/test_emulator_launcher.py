"""Launch the real separate emulator through the same DWF boundary as hardware."""

from pathlib import Path
import sys
import signal
import time
from types import SimpleNamespace

import pytest

from gma.api import RunConfig, Session
from gma.cli import main
from gma.launchers import emulator


@pytest.fixture
def children(monkeypatch):
    processes = []
    original = emulator.subprocess.Popen
    def spawn(*args, **kwargs):
        process = original(*args, **kwargs)
        processes.append(process)
        return process
    monkeypatch.setattr(emulator.subprocess, 'Popen', spawn)
    yield processes
    for process in processes:
        if process.poll() is None:
            process.kill()
            process.wait(3)


def test_owned_service_acquires_and_exits_after_gui_cleanup(tmp_path, monkeypatch, children):
    monkeypatch.setattr('gma.devices.waveforms.load_native_dwf', lambda: pytest.fail('native fallback'))
    def gui(**options):
        assert options['backend_label'] == 'MOCK · pulser-fixture'
        session = Session(RunConfig(), options['device_factory'](), tmp_path/'run.sqlite')
        session.start().result(4)
        try:
            deadline = time.monotonic()+4
            while session.status().committed < 3 and time.monotonic() < deadline:
                time.sleep(.01)
        finally:
            session.request_stop()
            status = session.wait(4)
        assert status.received == status.committed >= 3
        assert status.errors == () and status.pending_recovery == 0
        assert children[0].poll() is None
        return 17
    assert emulator.launch_gui(gui_main=gui, controls=False) == 17
    assert len(children) == 1 and children[0].poll() == 0
    endpoint = children[0].args[children[0].args.index('--endpoint')+1]
    assert not Path(endpoint).parent.exists()


def test_attach_leaves_existing_service_and_settings_intact(children):
    with emulator.emulator_service(preset='manual-linear', seed=99) as (address, before):
        previous_signal = signal.getsignal(signal.SIGTERM)
        def gui(**options):
            assert options['backend_label'] == 'MOCK · manual-linear'
            assert signal.getsignal(signal.SIGTERM) is not previous_signal
            return 0
        assert emulator.launch_gui(endpoint=address, gui_main=gui, controls=False) == 0
        assert signal.getsignal(signal.SIGTERM) is previous_signal
        after = emulator._request(address)
        assert after['experiment_id'] == before['experiment_id']
        assert after['profile'] == before['profile']
        assert after['profile']['seed'] == 99
        assert children[0].poll() is None
        assert len(children) == 1
    assert children[0].poll() == 0


def test_gui_exception_cleans_up_owned_service(children):
    def gui(**_):
        raise RuntimeError('failed to construct window')
    with pytest.raises(RuntimeError, match='construct window'):
        emulator.launch_gui(gui_main=gui, controls=False)
    assert len(children) == 1 and children[0].poll() == 0


def test_missing_existing_service_never_starts_one_or_calls_gui(tmp_path, children):
    with pytest.raises(RuntimeError, match='Cannot connect'):
        emulator.launch_gui(endpoint=tmp_path/'missing.sock', gui_main=lambda **_: pytest.fail('GUI started'))
    assert children == []


def test_startup_timeout_reaps_child(monkeypatch, children):
    def missing(*args, **kwargs):
        raise FileNotFoundError('not ready')
    monkeypatch.setattr(emulator, '_request', missing)
    with pytest.raises(RuntimeError, match='startup timed out'):
        with emulator.emulator_service(startup_timeout_s=.1):
            pytest.fail('service became ready')
    assert len(children) == 1 and children[0].poll() is not None


@pytest.mark.parametrize('arguments', [
    ['--endpoint', '/tmp/bench.sock'], ['--preset', 'quiet'], ['--seed', '42'],
    ['--emulator', '--endpoint', '/tmp/bench.sock', '--preset', 'quiet'],
])
def test_cli_rejects_ambiguous_backend_options(arguments):
    with pytest.raises(SystemExit) as error:
        main(['gui', *arguments])
    assert error.value.code == 2


def test_cli_routes_explicit_emulator_options_without_importing_qt(monkeypatch):
    gui = lambda **_: None
    monkeypatch.setitem(sys.modules, 'gma.gui.app', SimpleNamespace(main=gui))
    calls = []
    def launch(**kwargs):
        calls.append(kwargs)
        return 23
    monkeypatch.setattr(emulator, 'launch_gui', launch)
    assert main(['gui', '--emulator', '--preset', 'quiet', '--seed', '7']) == 23
    assert calls == [dict(endpoint=None, preset='quiet', seed=7, gui_main=gui, controls=True)]


def test_native_gui_route_remains_explicit_factory_compatible(monkeypatch):
    calls = []
    monkeypatch.setitem(sys.modules, 'gma.gui.app', SimpleNamespace(main=lambda **kwargs: calls.append(kwargs) or 0))
    factory = lambda: None
    assert main(['gui'], device_factory=factory) == 0
    assert calls == [dict(device_factory=factory)]


def test_invalid_preset_does_not_spawn_a_child(children):
    with pytest.raises(ValueError, match='Unknown preset'):
        with emulator.emulator_service(preset='missing-preset'):
            pytest.fail('invalid preset accepted')
    assert children == []


def test_controls_startup_failure_reaps_both_children(monkeypatch, children):
    original = emulator.subprocess.Popen
    def spawn(arguments, **kwargs):
        if 'gma.launchers.bench_gui' in arguments:
            arguments = [sys.executable, '-c', 'raise RuntimeError("controls unavailable")']
        return original(arguments, **kwargs)
    monkeypatch.setattr(emulator.subprocess, 'Popen', spawn)
    with pytest.raises(RuntimeError, match='controls could not open'):
        emulator.launch_gui(gui_main=lambda **_: pytest.fail('analysis opened before controls'))
    assert len(children) == 2
    assert children[0].poll() == 0 and children[1].poll() is not None


def test_no_controls_cli_option_keeps_explicit_analysis_only_mode(monkeypatch):
    monkeypatch.setitem(sys.modules, 'gma.gui.app', SimpleNamespace(main=lambda **_: 0))
    calls = []
    monkeypatch.setattr(emulator, 'launch_gui', lambda **kwargs: calls.append(kwargs) or 0)
    assert main(['gui', '--emulator', '--no-controls']) == 0
    assert calls[0]['controls'] is False


def test_controls_timeout_reaps_child_without_stopping_existing_service(monkeypatch, children):
    with emulator.emulator_service() as (address, before):
        original = emulator.subprocess.Popen
        def spawn(arguments, **kwargs):
            if 'gma.launchers.bench_gui' in arguments:
                arguments = [sys.executable, '-c', 'import time; time.sleep(30)']
            return original(arguments, **kwargs)
        monkeypatch.setattr(emulator.subprocess, 'Popen', spawn)
        with pytest.raises(RuntimeError, match='controls startup timed out'):
            with emulator.equipment_controls(address, before['experiment_id'], startup_timeout_s=.1):
                pytest.fail('unready controls accepted')
        assert children[1].poll() is not None
        assert children[0].poll() is None
        assert emulator._request(address)['experiment_id'] == before['experiment_id']
