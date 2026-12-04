"""Independent reference scope with bounded overlays of recent previews."""
from collections import deque
import tkinter as tk
from tkinter import ttk
from matplotlib.backends.backend_tkagg import FigureCanvasTkAgg
from matplotlib.figure import Figure


class ReferenceScopePanel(ttk.LabelFrame):
    def __init__(self, parent, on_request_preview):
        super().__init__(parent, text='Independent Reference Scope · recent previews')
        self.on_request_preview = on_request_preview
        self.frozen = False
        self.last_preview = None
        self._history = deque(maxlen=5)
        self._history_view = None
        bar = ttk.Frame(self)
        bar.pack(fill='x', padx=6, pady=3)
        bar.columnconfigure(6, weight=1)
        ttk.Label(bar, text='Tap').grid(row=0, column=0, padx=3)
        self.tap_var = tk.StringVar(value='adc_c1')
        box = ttk.Combobox(bar, textvariable=self.tap_var, state='readonly', width=10,
                          values=('pulser', 'attenuator', 'amp', 'adc_c1', 'adc_c2'))
        box.grid(row=0, column=1, padx=3, pady=3)
        box.bind('<<ComboboxSelected>>', lambda _e: self.request_once())
        ttk.Label(bar, text='Window (us)').grid(row=0, column=2, padx=3)
        self.window_var = tk.StringVar(value='8.0')
        ttk.Entry(bar, textvariable=self.window_var, width=6).grid(row=0, column=3, padx=3)
        ttk.Label(bar, text='Traces').grid(row=0, column=4, padx=3)
        self.trace_var = tk.StringVar(value='5')
        trace_box = ttk.Combobox(bar, textvariable=self.trace_var, values=('1','2','3','4','5'), state='readonly', width=3)
        trace_box.grid(row=0, column=5, padx=3)
        trace_box.bind('<<ComboboxSelected>>', lambda _e: self._redraw())
        buttons = ttk.Frame(self)
        buttons.pack(fill='x', padx=6)
        self.freeze_btn = ttk.Button(buttons, text='Freeze', command=self._toggle_freeze)
        self.freeze_btn.pack(side='left', padx=2)
        ttk.Button(buttons, text='Single', command=self.request_once).pack(side='left', padx=2)
        ttk.Button(buttons, text='Clear traces', command=self.clear_traces).pack(side='left', padx=2)
        self.overlay_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(buttons, text='Client range / trigger', variable=self.overlay_var, command=self._redraw).pack(side='left', padx=5)
        self.badge_var = tk.StringVar(value='Waiting for a preview')
        badge = ttk.Label(self, textvariable=self.badge_var, foreground='#0f766e', wraplength=600)
        badge.pack(fill='x', padx=8, pady=3)
        self.bind('<Configure>', lambda event: badge.configure(wraplength=max(200,event.width-20)))
        self.fig = Figure(figsize=(6.2, 3), dpi=95, layout='constrained')
        self.ax = self.fig.add_subplot(111)
        self.canvas = FigureCanvasTkAgg(self.fig, master=self)
        self.canvas.get_tk_widget().pack(fill='both', expand=True, padx=4, pady=2)

    def _toggle_freeze(self):
        self.frozen = not self.frozen
        self.freeze_btn.configure(text='Unfreeze' if self.frozen else 'Freeze')
        self._update_badge()

    def _update_badge(self):
        p = self.last_preview or {}
        flags = p.get('flags', {})
        markers = [name for key,name in (('analog_clipped','ANALOG CLIP'),('undershoot_present','UNDERSHOOT')) if flags.get(key)]
        age_ms = p.get('trace_age_ns',0)/1e6
        self.badge_var.set(f"{'FROZEN' if self.frozen else 'LIVE'} · {self.tap_var.get()} (V) · "
                           f"trace age {age_ms:.1f} ms" + (' · '+' / '.join(markers) if markers else ''))

    def current_params(self):
        try: win_us = max(.05, min(100000., float(self.window_var.get())))
        except ValueError: win_us = 8.
        return self.tap_var.get(), win_us*1e-6

    def request_once(self):
        self.on_request_preview(*self.current_params())

    def clear_traces(self):
        self._history.clear()
        self.last_preview = None
        self.ax.clear()
        self.canvas.draw_idle()

    def update_preview(self, preview):
        view = (preview['tap'], round(preview['end_ns']-preview['start_ns']))
        if view != self._history_view:
            self._history.clear()
            self._history_view = view
        key = (preview.get('reference_pulse_id'), preview['start_ns'], preview['end_ns'])
        if not self._history or self._history[-1][0] != key:
            self._history.append((key,preview))
        self.last_preview = preview
        self._redraw()

    def _redraw(self):
        if self.last_preview is None: return
        self.ax.clear()
        p = self.last_preview
        for index,(_,trace) in enumerate(list(self._history)[-int(self.trace_var.get()):]):
            x = [(t-trace.get('pulse_offset_s',0))*1e6 for t in trace['times_s']]
            self.ax.plot(x,trace['voltages_v'],linewidth=1.2,label=f'Preview {index+1}')
        if self.overlay_var.get() and p['tap'] in ('adc_c1','adc_c2') and p.get('client_open'):
            ch = 0 if p['tap']=='adc_c1' else 1
            rng,off = p['client_ranges_v'][ch],p['client_offsets_v'][ch]
            for i,level in enumerate((off-rng/2,off+rng/2)):
                self.ax.axhline(level,color='#94a3b8',linestyle='--',linewidth=.8,label='ADC range' if not i else None)
            if p['client_trigger_channel']==ch:
                self.ax.axhline(p['client_trigger_level_v'],color='#dc2626',linestyle=':',label='Client trigger')
        self.ax.set_xlabel('Time from pulse onset (us)' if p.get('reference_pulse_id') is not None else 'Time in window (us)')
        self.ax.set_ylabel('Voltage (V)')
        self.ax.grid(True,alpha=.3)
        self.ax.legend(loc='upper right',fontsize=7)
        self.canvas.draw_idle()
        self._update_badge()
