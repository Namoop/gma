"""Main Tk/ttk + Matplotlib bench GUI application."""

import argparse
import os
from pathlib import Path
import queue
import subprocess
import sys
import threading
import time
import tkinter as tk
from tkinter import ttk

from ..control import command
from ..models import PRESET_NAMES
from ..protocol import default_endpoint
from .diagnostics import DiagnosticsPanel
from .equipment import EquipmentPanel
from .scope import ReferenceScopePanel


class BenchApp:
    """Equipment bench GUI acting as a control/snapshot client of gma_emulator.server."""

    def __init__(self, root: tk.Tk, endpoint: str, managed_proc: subprocess.Popen | None = None):
        self.root = root
        self.endpoint = endpoint
        self.managed_proc = managed_proc
        self.cmd_queue: queue.Queue = queue.Queue()
        self.ui_queue: queue.Queue = queue.Queue()
        self.stopping = threading.Event()
        self._destroyed = False
        self._closing = False
        self._scope_params = (False, 'adc_c1', 5e-6)
        self.last_snapshot = None

        self.root.title('GMA Virtual Equipment Bench (SYNTHETIC)')
        self.root.geometry('1280x820')
        self.root.minsize(1024, 680)
        self.root.protocol('WM_DELETE_WINDOW', self.quit_stop_service)

        self._build_ui()
        self.worker = threading.Thread(target=self._ipc_loop, daemon=True)
        self.worker.start()
        self.root.after(100, self._drain_ui_queue)
        self.root.after(250, self._schedule_poll)

    def _build_ui(self):
        # Top banner
        banner = ttk.Frame(self.root, padding=(8, 4))
        banner.pack(fill='x')
        self.banner_var = tk.StringVar(value=f'VIRTUAL BENCH (SYNTHETIC) | endpoint: {self.endpoint}')
        banner.columnconfigure(0, weight=1)
        banner_label = ttk.Label(banner, textvariable=self.banner_var, font=('TkDefaultFont', 10, 'bold'), wraplength=900)
        banner_label.grid(row=0, column=0, sticky='ew')
        banner.bind('<Configure>', lambda event: banner_label.configure(wraplength=max(200, event.width - 20)))

        btn_box = ttk.Frame(banner)
        btn_box.grid(row=1, column=0, sticky='e', pady=(4, 0))
        ttk.Button(btn_box, text='Close GUI Only', command=self.close_gui_only).pack(side='left', padx=4)
        ttk.Button(btn_box, text='Quit (Stop Service)', command=self.quit_stop_service).pack(side='left', padx=4)

        # Main paned area
        paned = ttk.PanedWindow(self.root, orient='horizontal')
        paned.pack(fill='both', expand=True, padx=6, pady=4)

        self.equip_panel = EquipmentPanel(paned, self._enqueue_command)
        paned.add(self.equip_panel, weight=0)
        self.root.after_idle(lambda: paned.sashpos(0, 365))

        right_paned = ttk.PanedWindow(paned, orient='vertical')
        paned.add(right_paned, weight=3)

        self.scope_panel = ReferenceScopePanel(right_paned, self._enqueue_preview)
        right_paned.add(self.scope_panel, weight=2)

        self.diag_panel = DiagnosticsPanel(right_paned)
        right_paned.add(self.diag_panel, weight=1)

        # Footer
        self.footer_var = tk.StringVar(value='Connecting to simulation service...')
        footer = ttk.Label(self.root, textvariable=self.footer_var, padding=(8, 3), wraplength=1000)
        footer.pack(fill='x')
        self.root.bind('<Configure>', lambda event: footer.configure(wraplength=max(200, event.width - 20)) if event.widget is self.root else None)

    def _enqueue_command(self, op: str, _section_keys=None, **kwargs):
        self.cmd_queue.put(('cmd', op, kwargs, _section_keys))

    def _enqueue_preview(self, tap: str, window_s: float):
        self.cmd_queue.put(('preview', tap, window_s))

    def _ipc_loop(self):
        while not self.stopping.is_set():
            try:
                item = self.cmd_queue.get(timeout=0.1)
            except queue.Empty:
                continue
            kind = item[0]
            try:
                if kind == 'cmd':
                    if len(item) == 4:
                        _, op, kwargs, section_keys = item
                    else:
                        _, op, kwargs = item
                        section_keys = None
                    try:
                        res = command(self.endpoint, op, **kwargs)
                        if op in ('begin_observation', 'end_observation'):
                            res = command(self.endpoint, 'snapshot')
                        self.ui_queue.put(('cmd_ok', op, section_keys, res))
                    except Exception as exc:
                        self.ui_queue.put(('cmd_err', op, section_keys, str(exc)))
                elif kind == 'preview':
                    _, tap, window_s = item
                    prev = command(self.endpoint, 'scope_preview', tap=tap, window_s=window_s)
                    self.ui_queue.put(('preview', prev))
                elif kind == 'poll':
                    if len(item) == 4:
                        _, frozen, tap, window_s = item
                    else:
                        frozen, tap, window_s = getattr(self, '_scope_params', (False, 'adc_c1', 5e-6))
                    snap = command(self.endpoint, 'snapshot')
                    self.ui_queue.put(('snapshot', snap))
                    if not frozen:
                        prev = command(self.endpoint, 'scope_preview', tap=tap, window_s=window_s)
                        self.ui_queue.put(('preview', prev))
            except Exception as exc:
                self.ui_queue.put(('error', str(exc)))

    def _drain_ui_queue(self):
        if self._destroyed:
            return
        while True:
            try:
                item = self.ui_queue.get_nowait()
            except queue.Empty:
                break
            kind = item[0]
            if kind == 'cmd_ok':
                _, _op, section_keys, snap = item
                self.last_snapshot = snap
                self.equip_panel.mark_applied(section_keys, snap)
                self._apply_snapshot(snap, sync_equipment=False)
            elif kind == 'cmd_err':
                _, op, section_keys, msg = item
                self.equip_panel.mark_rejected(section_keys, msg)
                self.footer_var.set(f'Command {op} rejected: {msg}')
            elif kind == 'snapshot':
                _, payload = item
                self.last_snapshot = payload
                self._apply_snapshot(payload, sync_equipment=True)
            elif kind == 'preview':
                _, payload = item
                self.scope_panel.update_preview(payload)
            elif kind == 'error':
                _, msg = item
                self.footer_var.set(f'Service error: {msg}')
        if not self.stopping.is_set() or not self._closing:
            self.root.after(80, self._drain_ui_queue)

    def _schedule_poll(self):
        if self.stopping.is_set() or self._destroyed:
            return
        # Read all Tk variables strictly on Tk's main thread and enqueue plain values.
        frozen = bool(self.scope_panel.frozen)
        tap, window_s = self.scope_panel.current_params()
        self._scope_params = (frozen, tap, window_s)
        if self.cmd_queue.qsize() < 4:
            self.cmd_queue.put(('poll', frozen, tap, window_s))
        self.root.after(250, self._schedule_poll)

    def _apply_snapshot(self, snap: dict, sync_equipment: bool = True):
        prof = snap.get('profile', {})
        eq = snap.get('equipment', {})
        pulser = eq.get('pulser', {})
        src_state = f"{pulser.get('mode', '?')}@{pulser.get('rate_hz', 0):.0f}Hz" if pulser.get('enabled') else 'OFF'
        detector = eq.get('detector', {})
        if detector.get('enabled'):
            src_state = f"detector {detector.get('mode')}@{detector.get('rate_hz', 0):g}Hz" + (' (HV off)' if not detector.get('hv_enabled', True) else '')
        ads = 'PRESENT' if snap.get('present') else 'ABSENT'
        client = 'OPEN' if snap.get('device_open') else 'IDLE'
        self.banner_var.set(
            f"VIRTUAL BENCH (SYNTHETIC) | profile={prof.get('name')} | seed={prof.get('seed')} | "
            f"source={src_state} | ADS={ads} | client={client}"
        )
        t_ms = snap.get('time_ns', 0) / 1e6
        rev = snap.get('source_revision', 0)
        rec = 'REC-INCOMPLETE' if snap.get('recorder_incomplete') else 'OK'
        self.footer_var.set(f'Model time: {t_ms:.1f} ms | Applied revision: {rev} | Recording: {rec}')
        if sync_equipment:
            self.equip_panel.sync_from_snapshot(snap)
        self.diag_panel.update_from_snapshot(snap)

    def _destroy_root(self):
        if not self._destroyed:
            self._destroyed = True
            try:
                self.root.destroy()
            except tk.TclError:
                pass

    def close_gui_only(self):
        self.stopping.set()
        self._closing = True
        self._destroy_root()

    def quit_stop_service(self):
        if self._closing:
            return
        self._closing = True
        self.stopping.set()
        proc = self.managed_proc
        if proc is None:
            self._destroy_root()
            return
        self.footer_var.set('Stopping simulation service...')
        endpoint = self.endpoint

        def stop_in_background():
            try:
                command(endpoint, 'shutdown')
            except Exception:
                pass
            try:
                proc.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                proc.terminate()
                try:
                    proc.wait(timeout=1.0)
                except subprocess.TimeoutExpired:
                    proc.kill()
            try:
                self.root.after(0, self._destroy_root)
            except tk.TclError:
                pass

        threading.Thread(target=stop_in_background, daemon=True).start()
        self.root.after(2500, self._destroy_root)


def _wait_for_socket(endpoint: str, proc: subprocess.Popen, timeout_s: float = 5.0):
    deadline = time.monotonic() + timeout_s
    path = Path(endpoint)
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            stderr = proc.stderr.read() if proc.stderr else ''
            raise RuntimeError(f'Simulation service exited prematurely: {stderr}')
        if path.is_socket():
            return
        time.sleep(0.03)
    raise TimeoutError(f'Timed out waiting for service socket {endpoint}')


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--endpoint', default=default_endpoint())
    parser.add_argument('--preset', choices=list(PRESET_NAMES), default='pulser-fixture')
    parser.add_argument('--seed', type=int, default=42)
    parser.add_argument('--record', help='Experiment output bundle directory')
    parser.add_argument('--attach', action='store_true', help='Attach to an already-running service')
    args = parser.parse_args(argv)

    proc = None
    if not args.attach and not Path(args.endpoint).is_socket():
        cmd = [
            sys.executable, '-m', 'gma_emulator.server',
            '--endpoint', args.endpoint,
            '--preset', args.preset,
            '--seed', str(args.seed),
        ]
        if args.record:
            cmd.extend(['--record', args.record])
        env = dict(os.environ)
        src_root = str(Path(__file__).resolve().parents[2])
        env['PYTHONPATH'] = src_root + (os.pathsep + env['PYTHONPATH'] if 'PYTHONPATH' in env else '')
        proc = subprocess.Popen(cmd, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        _wait_for_socket(args.endpoint, proc)

    root = tk.Tk()
    BenchApp(root, args.endpoint, managed_proc=proc)
    root.mainloop()
    return 0


if __name__ == '__main__':
    sys.exit(main())
