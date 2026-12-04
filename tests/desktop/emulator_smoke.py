"""Installed `gma gui --emulator` smoke: real Qt, service, SDK adapter, and storage.

Run with an installed wheel; this script never inserts checkout paths.
"""
import json
import argparse
import os
from pathlib import Path
import sqlite3
import tempfile
import time
from unittest.mock import patch

os.environ['QT_QPA_PLATFORM'] = 'offscreen'
os.environ['QT_QPA_PLATFORMTHEME'] = ''
os.environ['QT_QPA_PLATFORMTHEME_QT6'] = ''
os.environ['QT_STYLE_OVERRIDE'] = 'Fusion'

from gma.cli import main
from gma.gui.app import main as gui_main, MainWindow
from gma.gui.qt.binding import QtCore, QtWidgets as W
from gma.launchers import emulator

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument('--close-controls-first', action='store_true')
args = parser.parse_args()
app = W.QApplication([])
children = []
windows = []
errors = []
controls_cutoff = []
original_spawn = emulator.subprocess.Popen
deadline = time.monotonic()+15
with tempfile.TemporaryDirectory(prefix='gma-emulator-gui-') as temporary:
    directory = Path(temporary)
    recording = directory/'run.sqlite'
    def spawn(*args, **kwargs):
        child = original_spawn(*args, **kwargs)
        children.append(child)
        return child
    def gui(**options):
        return gui_main(**options, preferences_path=directory/'preferences.ini')
    def tick():
        window = next((w for w in app.topLevelWidgets() if isinstance(w, MainWindow)), None)
        if window is None:
            return
        if not windows:
            windows.append(window)
            window.output_path.setText(str(recording))
            window.start_action.trigger()
        session = window.controller.session
        if session and session.status().committed >= 5:
            if args.close_controls_first and not controls_cutoff:
                controls_cutoff.append(session.status().committed)
                children[1].terminate()
            elif not args.close_controls_first or (children[1].poll() is not None
                    and session.status().committed >= controls_cutoff[0]+3):
                assert children[0].poll() is None
                window.close()
        elif time.monotonic() > deadline:
            errors.append('timed out waiting for emulator captures')
            window.close()
    timer = QtCore.QTimer()
    timer.setInterval(30)
    timer.timeout.connect(tick)
    timer.start()
    with patch('gma.gui.app.main', gui), patch.object(emulator.subprocess, 'Popen', spawn), \
         patch('gma.devices.waveforms.load_native_dwf', side_effect=AssertionError('native SDK fallback')):
        result = main(['gui', '--emulator'])
    timer.stop()
    assert result == 0 and not errors, errors
    window = windows[0]
    status = window.controller.session.status()
    assert window._closed and not status.errors
    assert status.received == status.committed >= 5
    assert window.device_choice.currentText() == 'MOCK · pulser-fixture'
    assert len(children) == 2 and all(child.poll() == 0 for child in children)
    with sqlite3.connect(recording) as db:
        assert db.execute('SELECT COUNT(*) FROM events').fetchone()[0] == status.committed
    print(json.dumps({'received': status.received, 'committed': status.committed,
                      'label': window.device_choice.currentText(), 'service_exit': children[0].returncode,
                      'controls_exit': children[1].returncode, 'controls_closed_first': args.close_controls_first}))
