"""Accounting, state exposure, and client readback diagnostics panel."""

import tkinter as tk
from tkinter import ttk


class DiagnosticsPanel(ttk.Frame):
    """Displays server-acknowledged event accounting, state exposures, and read-only client settings."""

    def __init__(self, parent):
        super().__init__(parent)
        notebook = ttk.Notebook(self)
        notebook.pack(fill='both', expand=True)

        self.acct_text = self._make_tab(notebook, 'Accounting & Losses')
        self.client_text = self._make_tab(notebook, 'Client Readback & Calls')
        self.error_text = self._make_tab(notebook, 'Errors & Controls')

    def _make_tab(self, notebook, title):
        frame = ttk.Frame(notebook)
        notebook.add(frame, text=title)
        text = tk.Text(frame, height=10, wrap='word', state='disabled', font=('TkFixedFont', 9))
        scroll = ttk.Scrollbar(frame, orient='vertical', command=text.yview)
        text.configure(yscrollcommand=scroll.set)
        text.pack(side='left', fill='both', expand=True)
        scroll.pack(side='right', fill='y')
        return text

    def _set_text(self, widget, content: str):
        widget.configure(state='normal')
        widget.delete('1.0', 'end')
        widget.insert('1.0', content)
        widget.configure(state='disabled')

    def update_from_snapshot(self, snap: dict):
        counts = snap.get('counts', {})
        exp = snap.get('state_exposure_ns', {})
        acct_lines = [
            f"Experiment ID: {snap.get('experiment_id')}  |  Revision: {snap.get('source_revision')}",
            f"Generated pulses: {counts.get('generated_pulses', 0)}  |  "
            f"Triggered frames: {counts.get('triggered_frames', 0)}  |  "
            f"Auto frames: {counts.get('automatic_frames', 0)}",
            f"Completed frames: {counts.get('completed_frames', 0)}  |  "
            f"Snapshots prepared: {counts.get('snapshots_prepared', 0)}  |  "
            f"Unread aborted: {counts.get('unread_frames_aborted', 0)}",
            f"Losses -> Unarmed: {counts.get('missed_unarmed', 0)}  |  "
            f"Extra in frame: {counts.get('extra_pulses_in_frame', 0)}  |  "
            f"Unrouted/disabled: {counts.get('unrouted_or_disabled', 0)}  |  "
            f"Ineligible: {counts.get('trigger_ineligible', 0)}",
            f"Clipping/Noise -> Analog clipped: {counts.get('analog_clipped_frames', 0)}  |  "
            f"ADC clipped: {counts.get('adc_clipped_frames', 0)}  |  "
            f"Noise triggers: {counts.get('noise_triggers', 0)}",
            'State exposure (ms): ' + ', '.join(f'state_{k}={v / 1e6:.2f}' for k, v in sorted(exp.items())),
            f"Engine advance wall time: total={snap.get('advance_wall_ns_total', 0) / 1e6:.2f} ms, "
            f"max={snap.get('advance_wall_ns_max', 0) / 1e6:.2f} ms  |  "
            f"Recorder queue: {snap.get('recording_queue_depth', 0)}, "
            f"dropped: {snap.get('recording_dropped_records', 0)}",
            'App telemetry: unavailable in SDK-only mode (client queue/persistence not observed).',
        ]
        self._set_text(self.acct_text, '\n'.join(acct_lines))

        cfg = snap.get('effective_settings', {})
        calls = snap.get('sdk_calls', {})
        client_lines = [
            f"ADS Present: {snap.get('present')}  |  Device Open: {snap.get('device_open')}  |  State: {snap.get('state')}",
            f"Sample Rate: {cfg.get('fs', 0):.1f} Hz  |  Buffer Size: {cfg.get('size', 0)}  |  "
            f"Enabled: {cfg.get('enabled')}  |  Ranges: {cfg.get('ranges')}  |  Offsets: {cfg.get('offsets')}",
            f"Trigger -> Source: {cfg.get('source')}  |  Ch: {cfg.get('trigger_channel')}  |  "
            f"Level: {cfg.get('level')} V  |  Slope: {cfg.get('slope')}  |  AutoTimeout: {cfg.get('auto_timeout')} s",
            'SDK Call Counts: ' + ', '.join(f'{k}={v}' for k, v in sorted(calls.items())),
        ]
        self._set_text(self.client_text, '\n'.join(client_lines))

        err_lines = ['Recent Errors:']
        for err in snap.get('recent_errors', [])[-8:]:
            err_lines.append(f"  [{err.get('time_ns', 0) / 1e6:.1f} ms] {err.get('origin')} {err.get('code')}: {err.get('message')}")
        err_lines.append('Recent Controls:')
        for ctl in snap.get('recent_controls', [])[-8:]:
            err_lines.append(f"  [rev {ctl.get('revision')} @ {ctl.get('time_ns', 0) / 1e6:.1f} ms] {ctl.get('patch')}")
        self._set_text(self.error_text, '\n'.join(err_lines))
