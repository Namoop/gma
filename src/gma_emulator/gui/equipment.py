"""Scrollable equipment control panel with draft/apply tracking and acknowledged sync."""

import tkinter as tk
from tkinter import ttk
from dataclasses import asdict
from ..models import Detector, Wiring, preset


class EquipmentPanel(ttk.Frame):
    """Controls for Pulser, Attenuator, Amplifier, Wiring, Noise, ADS Presence, and Observations."""

    PULSER_KEYS = {
        'pulser.enabled', 'pulser.mode', 'pulser.rate_hz', 'pulser.width_us',
        'pulser.active_level_v', 'pulser.polarity', 'pulser.phase_ns',
        'pulser.jitter_rms_ns', 'pulser.load_mode',
        'pulser.rise_us', 'pulser.fall_us', 'pulser.amplitude_rms_pct',
    }
    DETECTOR_KEYS_FIELDS = ('enabled','mode','rate_hz','energy_distribution','energy_kev','energy_min_kev','energy_max_kev','photoelectron_statistics','hv_enabled','hv_v')
    DETECTOR_KEYS = {'detector.'+key for key in DETECTOR_KEYS_FIELDS}
    ATT_KEYS = {'att.enabled', 'att.db'}
    AMP_KEYS = {
        'amp.enabled', 'amp.polarity', 'amp.coarse_gain', 'amp.fine_gain',
        'amp.undershoot_fraction', 'amp.rail_v', 'amp.baseline_v', 'amp.undershoot_tau_us',
        'response.model', 'response.shaping_us', 'response.order', 'response.ac_coupled', 'response.coupling_us',
    }
    WIRE_KEYS = {'wire.amp_input', 'wire.c1_input', 'wire.c2_input'}
    NOISE_KEYS = {'noise.rms_v', 'noise.events_enabled', 'noise.rate_hz', 'noise.amp_v'}

    def __init__(self, parent, on_command):
        super().__init__(parent)
        self.on_command = on_command
        self.status_var = tk.StringVar(value='Ready (synthetic uncalibrated model)')
        self._draft_var = tk.StringVar(value='All controls match acknowledged state')
        self._vars = {}
        self._acknowledged = {}
        self._dirty: set[str] = set()
        self._syncing = False

        canvas = tk.Canvas(self, borderwidth=0, highlightthickness=0, width=360)
        scrollbar = ttk.Scrollbar(self, orient='vertical', command=canvas.yview)
        self.inner = ttk.Frame(canvas)
        self.inner.bind('<Configure>', lambda _e: canvas.configure(scrollregion=canvas.bbox('all')))
        window = canvas.create_window((0, 0), window=self.inner, anchor='nw')
        canvas.bind('<Configure>', lambda event: canvas.itemconfigure(window, width=event.width))
        canvas.configure(yscrollcommand=scrollbar.set)
        canvas.pack(side='left', fill='both', expand=True)
        scrollbar.pack(side='right', fill='y')

        self._build_sections()
        self._update_control_states()
        def scroll(event):
            canvas.yview_scroll(-1 if getattr(event, 'num', None) == 4 or getattr(event, 'delta', 0) > 0 else 1, 'units')
            return 'break'
        def bind_scroll(widget):
            widget.bind('<MouseWheel>', scroll, add='+')
            widget.bind('<Button-4>', scroll, add='+')
            widget.bind('<Button-5>', scroll, add='+')
            for child in widget.winfo_children(): bind_scroll(child)
        bind_scroll(self.inner)

    def _bind_var(self, key: str, var):
        self._vars[key] = var
        if hasattr(var, 'trace_add'):
            var.trace_add('write', lambda *_args, k=key: self._on_var_edit(k))

    def _on_var_edit(self, key: str):
        if not getattr(self, '_syncing', False):
            if not hasattr(self, '_draft_generations'):
                self._draft_generations = {}
            self._draft_generations[key] = self._draft_generations.get(key, 0) + 1
            self._dirty.add(key)
            self._update_draft_label()
            self._update_control_states()

    def _update_draft_label(self):
        if not hasattr(self, '_draft_var'):
            return
        dirty = getattr(self, '_dirty', set())
        if dirty:
            self._draft_var.set(f'Unapplied draft edits ({len(dirty)}): {", ".join(sorted(dirty)[:4])}')
        else:
            self._draft_var.set('All controls match acknowledged state')

    def _add_entry(self, parent, row, label, key, default, on_enter=None):
        parent.columnconfigure(0, weight=1)
        ttk.Label(parent, text=label, wraplength=170).grid(row=row, column=0, sticky='w', padx=4, pady=2)
        var = tk.StringVar(value=str(default))
        entry = ttk.Entry(parent, textvariable=var, width=12)
        entry.grid(row=row, column=1, sticky='ew', padx=4, pady=2)
        if on_enter is not None:
            entry.bind('<Return>', lambda _e: on_enter())
        self._bind_var(key, var)
        return entry

    def _add_combo(self, parent, row, label, key, values, default):
        parent.columnconfigure(0, weight=1)
        ttk.Label(parent, text=label, wraplength=170).grid(row=row, column=0, sticky='w', padx=4, pady=2)
        var = tk.StringVar(value=str(default))
        box = ttk.Combobox(parent, textvariable=var, values=values, state='readonly', width=11)
        box.grid(row=row, column=1, sticky='ew', padx=4, pady=2)
        self._bind_var(key, var)
        return box

    def _add_check(self, parent, row, text, key, default):
        var = tk.BooleanVar(value=bool(default))
        chk = ttk.Checkbutton(parent, text=text, variable=var)
        chk.grid(row=row, column=0, columnspan=2, sticky='w', padx=4)
        self._bind_var(key, var)
        return chk

    def _build_sections(self):
        ttk.Button(self.inner, text='Use scintillation demo settings', command=self._apply_demo).pack(fill='x', padx=6, pady=6)
        detector_f = ttk.LabelFrame(self.inner, text='Detector / PMT (synthetic)')
        detector_f.pack(fill='x', padx=6, pady=4)
        self._add_check(detector_f, 0, 'Detector enabled', 'detector.enabled', False)
        self._add_combo(detector_f, 1, 'Arrivals', 'detector.mode', ('periodic','poisson'), 'poisson')
        self._add_entry(detector_f, 2, 'Interactions / s', 'detector.rate_hz', 25, self._apply_detector)
        self._add_combo(detector_f, 3, 'Deposited energy', 'detector.energy_distribution', ('mono','uniform'), 'mono')
        self._energy_mono = self._add_entry(detector_f, 4, 'Energy (keV)', 'detector.energy_kev', 1000, self._apply_detector)
        self._energy_bounds = [self._add_entry(detector_f, 5, 'Minimum (keV)', 'detector.energy_min_kev', 50, self._apply_detector),
                               self._add_entry(detector_f, 6, 'Maximum (keV)', 'detector.energy_max_kev', 1500, self._apply_detector)]
        self._add_check(detector_f, 7, 'Photoelectron statistics', 'detector.photoelectron_statistics', True)
        self._add_check(detector_f, 8, 'Virtual HV enabled', 'detector.hv_enabled', True)
        self._hv_entry = self._add_entry(detector_f, 9, 'Virtual HV (V)', 'detector.hv_v', 700, self._apply_detector)
        self._pmt_gain_var = tk.StringVar(value='Detector off')
        ttk.Label(detector_f, textvariable=self._pmt_gain_var, wraplength=280).grid(row=10,column=0,columnspan=2,sticky='w',padx=4)
        ttk.Button(detector_f, text='Apply Detector', command=self._apply_detector).grid(row=11,column=0,columnspan=2,sticky='ew',padx=4,pady=4)
        # Pulser
        pulser_f = ttk.LabelFrame(self.inner, text='DG645-like Pulser (Synthetic)')
        pulser_f.pack(fill='x', padx=6, pady=4)
        self._add_check(pulser_f, 0, 'Enabled', 'pulser.enabled', True)
        self._add_combo(pulser_f, 1, 'Mode', 'pulser.mode', ('periodic', 'poisson', 'off'), 'periodic')
        self._add_entry(pulser_f, 2, 'Rate (Hz)', 'pulser.rate_hz', 100.0, self._apply_pulser)
        self._add_entry(pulser_f, 3, 'Width (us)', 'pulser.width_us', 1.0, self._apply_pulser)
        self._add_entry(pulser_f, 4, 'Active (V)', 'pulser.active_level_v', 0.5, self._apply_pulser)
        self._add_combo(pulser_f, 5, 'Polarity', 'pulser.polarity', ('1', '-1'), '1')
        self._add_entry(pulser_f, 6, 'Phase (ns)', 'pulser.phase_ns', 0.0, self._apply_pulser)
        self._add_entry(pulser_f, 7, 'Jitter RMS (ns)', 'pulser.jitter_rms_ns', 0.0, self._apply_pulser)
        self._add_combo(pulser_f, 8, 'Load', 'pulser.load_mode', ('high_z', '50_ohm'), 'high_z')
        self._add_entry(pulser_f, 9, 'Rise (us)', 'pulser.rise_us', .05, self._apply_pulser)
        self._add_entry(pulser_f, 10, 'Fall (us)', 'pulser.fall_us', .05, self._apply_pulser)
        self._add_entry(pulser_f, 11, 'Amplitude RMS (%)', 'pulser.amplitude_rms_pct', 0, self._apply_pulser)
        ttk.Button(pulser_f, text='Apply Pulser', command=self._apply_pulser).grid(
            row=12, column=0, columnspan=2, sticky='ew', padx=4, pady=4)

        # Attenuator
        att_f = ttk.LabelFrame(self.inner, text='Switched Attenuator')
        att_f.pack(fill='x', padx=6, pady=4)
        self._add_check(att_f, 0, 'Enabled', 'att.enabled', True)
        self._add_entry(att_f, 1, 'Attenuation (dB)', 'att.db', 0.0, self._apply_attenuator)
        btn_row = ttk.Frame(att_f)
        btn_row.grid(row=2, column=0, columnspan=2, sticky='ew', padx=4, pady=2)
        for db in (0, 6, 10, 20):
            ttk.Button(btn_row, text=f'{db} dB', width=5,
                       command=lambda v=db: self._set_att_db(v)).pack(side='left', padx=2)
        ttk.Button(att_f, text='Apply Attenuator', command=self._apply_attenuator).grid(
            row=3, column=0, columnspan=2, sticky='ew', padx=4, pady=4)

        # Amplifier
        amp_f = ttk.LabelFrame(self.inner, text='TC 248-like Amplifier (Uncalibrated)')
        amp_f.pack(fill='x', padx=6, pady=4)
        self._add_check(amp_f, 0, 'Enabled', 'amp.enabled', True)
        self._add_combo(amp_f, 1, 'Input Polarity', 'amp.polarity', ('1', '-1'), '1')
        self._add_entry(amp_f, 2, 'Coarse Gain', 'amp.coarse_gain', 1.0, self._apply_amp)
        self._add_entry(amp_f, 3, 'Fine Gain', 'amp.fine_gain', 1.0, self._apply_amp)
        legacy_fraction = self._add_entry(amp_f, 4, 'Undershoot frac', 'amp.undershoot_fraction', 0.0, self._apply_amp)
        self._add_entry(amp_f, 5, 'Rail (V)', 'amp.rail_v', 2.5, self._apply_amp)
        self._add_entry(amp_f, 6, 'Baseline (V)', 'amp.baseline_v', 0.0, self._apply_amp)
        legacy_tau = self._add_entry(amp_f, 7, 'Tail decay (us)', 'amp.undershoot_tau_us', 2, self._apply_amp)
        self._legacy_tail_widgets = (legacy_fraction, legacy_tau)
        self._add_combo(amp_f, 8, 'Response model', 'response.model', ('legacy','rc'), 'legacy')
        shaping = self._add_entry(amp_f, 9, 'Shaping time (us)', 'response.shaping_us', .3, self._apply_amp)
        order = self._add_combo(amp_f, 10, 'RC poles', 'response.order', ('2','3','4','5','6'), '3')
        coupled = self._add_check(amp_f, 11, 'AC coupling', 'response.ac_coupled', True)
        self._coupling_entry = self._add_entry(amp_f, 12, 'Coupling time (us)', 'response.coupling_us', .3, self._apply_amp)
        self._response_widgets = (shaping, order, coupled)
        self._eff_gain_var = tk.StringVar(value='Effective gain: +1.00x')
        ttk.Label(amp_f, textvariable=self._eff_gain_var, wraplength=280).grid(row=13, column=0, columnspan=2, sticky='w', padx=4)
        ttk.Button(amp_f, text='Apply Amplifier', command=self._apply_amp).grid(
            row=14, column=0, columnspan=2, sticky='ew', padx=4, pady=4)

        # Wiring & ADS Presence
        wire_f = ttk.LabelFrame(self.inner, text='Routing & Virtual ADS')
        wire_f.pack(fill='x', padx=6, pady=4)
        self._add_combo(wire_f, 0, 'Amp Input', 'wire.amp_input', Wiring.VALID_AMP_INPUTS, 'attenuator')
        self._add_combo(wire_f, 1, 'C1 (SDK idx 0)', 'wire.c1_input', Wiring.VALID_ADC_INPUTS, 'amp')
        self._add_combo(wire_f, 2, 'C2 (SDK idx 1)', 'wire.c2_input', Wiring.VALID_ADC_INPUTS, 'none')
        ttk.Button(wire_f, text='Apply Routing', command=self._apply_wiring).grid(
            row=3, column=0, columnspan=2, sticky='ew', padx=4, pady=4)
        self._mismatch_var = tk.StringVar(value='')
        ttk.Label(wire_f, textvariable=self._mismatch_var, foreground='#b45309', wraplength=320).grid(
            row=4, column=0, columnspan=2, sticky='w', padx=4)

        # Noise
        noise_f = ttk.LabelFrame(self.inner, text='Noise & Synthetic Triggers')
        noise_f.pack(fill='x', padx=6, pady=4)
        self._add_entry(noise_f, 0, 'Baseline RMS (V)', 'noise.rms_v', 0.0, self._apply_noise)
        self._add_check(noise_f, 1, 'Noise Trigger Events', 'noise.events_enabled', False)
        self._add_entry(noise_f, 2, 'Event Rate (Hz)', 'noise.rate_hz', 0.0, self._apply_noise)
        self._add_entry(noise_f, 3, 'Event Amp (V)', 'noise.amp_v', 0.05, self._apply_noise)
        ttk.Button(noise_f, text='Apply Noise', command=self._apply_noise).grid(
            row=4, column=0, columnspan=2, sticky='ew', padx=4, pady=4)

        # Bench / Observation / Faults
        bench_f = ttk.LabelFrame(self.inner, text='ADS Presence, Observations & Reset')
        bench_f.pack(fill='x', padx=6, pady=4)
        row1 = ttk.Frame(bench_f)
        row1.pack(fill='x', padx=4, pady=2)
        ttk.Button(row1, text='ADS Connect', command=lambda: self.on_command('set_present', present=True)).pack(
            side='left', expand=True, fill='x', padx=2)
        ttk.Button(row1, text='ADS Disconnect', command=lambda: self.on_command('set_present', present=False)).pack(
            side='left', expand=True, fill='x', padx=2)
        row2 = ttk.Frame(bench_f)
        row2.pack(fill='x', padx=4, pady=2)
        ttk.Button(row2, text='Begin Obs', command=lambda: self.on_command('begin_observation', label='gui')).pack(
            side='left', expand=True, fill='x', padx=2)
        ttk.Button(row2, text='End Obs', command=lambda: self.on_command('end_observation')).pack(
            side='left', expand=True, fill='x', padx=2)
        row3 = ttk.Frame(bench_f)
        row3.pack(fill='x', padx=4, pady=2)
        ttk.Button(row3, text='Revert Drafts', command=self.revert_drafts).pack(
            side='left', expand=True, fill='x', padx=2)
        ttk.Button(row3, text='Reset Experiment', command=lambda: self.on_command('reset_experiment')).pack(
            side='left', expand=True, fill='x', padx=2)

        ttk.Label(self.inner, textvariable=self._draft_var, foreground='#1d4ed8', wraplength=330).pack(
            fill='x', padx=6, pady=2)
        ttk.Label(self.inner, textvariable=self.status_var, wraplength=330).pack(fill='x', padx=6, pady=4)

    def _update_control_states(self):
        if not hasattr(self, '_response_widgets'): return
        rc = self._vars['response.model'].get() == 'rc'
        for widget in self._legacy_tail_widgets: widget.configure(state='disabled' if rc else 'normal')
        for widget in self._response_widgets:
            widget.configure(state=('readonly' if isinstance(widget, ttk.Combobox) else 'normal') if rc else 'disabled')
        self._coupling_entry.configure(state='normal' if rc and self._vars['response.ac_coupled'].get() else 'disabled')
        mono = self._vars['detector.energy_distribution'].get() == 'mono'
        self._energy_mono.configure(state='normal' if mono else 'disabled')
        for widget in self._energy_bounds: widget.configure(state='disabled' if mono else 'normal')
        self._hv_entry.configure(state='normal' if self._vars['detector.hv_enabled'].get() else 'disabled')

    def _apply_detector(self):
        try:
            patch = {'detector': {
                'enabled': bool(self._vars['detector.enabled'].get()),
                'mode': self._vars['detector.mode'].get(),
                'rate_hz': self._float('detector.rate_hz'),
                'energy_distribution': self._vars['detector.energy_distribution'].get(),
                'energy_kev': self._float('detector.energy_kev'),
                'energy_min_kev': self._float('detector.energy_min_kev'),
                'energy_max_kev': self._float('detector.energy_max_kev'),
                'photoelectron_statistics': bool(self._vars['detector.photoelectron_statistics'].get()),
                'hv_enabled': bool(self._vars['detector.hv_enabled'].get()),
                'hv_v': self._float('detector.hv_v'),
            }}
            self._submit_equipment(patch, self.DETECTOR_KEYS, 'Detector')
        except ValueError as exc:
            self.status_var.set(f'Invalid detector draft (not applied): {exc}')

    def _apply_demo(self):
        equipment = asdict(preset('scintillation-demo').equipment)
        values = self._extract_acknowledged({'equipment': equipment})
        # Set drafts first so request generations protect edits made in flight.
        for key, value in values.items():
            if key in self._vars: self._vars[key].set(value)
        self._submit_equipment(equipment, set(self._vars), 'Scintillation demo')

    def _float(self, key):
        return float(str(self._vars[key].get()).strip())

    def _set_att_db(self, db):
        self._vars['att.db'].set(str(db))
        self._apply_attenuator()

    def _submit_equipment(self, patch: dict, section_keys: set[str], label: str):
        # Plain submission metadata travels through IPC without reading Tk in
        # the worker. A later edit (even back to the same text) has a new ID.
        generations = getattr(self, '_draft_generations', {})
        submission = {key: generations.get(key, 0) for key in section_keys}
        try:
            self.on_command('set_equipment', patch=patch, _section_keys=submission)
            if hasattr(self, 'status_var'):
                self.status_var.set(f'{label} update sent (pending acknowledgement)...')
        except TypeError:
            # Support direct two-arg test callbacks like lambda op, **kw: ...
            self.on_command('set_equipment', patch=patch)

    def _apply_pulser(self):
        try:
            patch = {'pulser': {
                'enabled': bool(self._vars['pulser.enabled'].get()),
                'mode': self._vars['pulser.mode'].get(),
                'rate_hz': self._float('pulser.rate_hz'),
                'width_s': self._float('pulser.width_us') * 1e-6,
                'rise_s': self._float('pulser.rise_us') * 1e-6,
                'fall_s': self._float('pulser.fall_us') * 1e-6,
                'amplitude_rms_fraction': self._float('pulser.amplitude_rms_pct') / 100,
                'active_level_v': self._float('pulser.active_level_v'),
                'polarity': int(self._vars['pulser.polarity'].get()),
                'phase_s': self._float('pulser.phase_ns') * 1e-9,
                'jitter_rms_s': self._float('pulser.jitter_rms_ns') * 1e-9,
                'load_mode': self._vars['pulser.load_mode'].get(),
            }}
            self._submit_equipment(patch, self.PULSER_KEYS, 'Pulser')
        except ValueError as exc:
            if hasattr(self, 'status_var'):
                self.status_var.set(f'Invalid pulser draft (not applied): {exc}')

    def _apply_attenuator(self):
        try:
            patch = {'attenuator': {
                'enabled': bool(self._vars['att.enabled'].get()),
                'attenuation_db': self._float('att.db'),
            }}
            self._submit_equipment(patch, self.ATT_KEYS, 'Attenuator')
        except ValueError as exc:
            if hasattr(self, 'status_var'):
                self.status_var.set(f'Invalid attenuator draft (not applied): {exc}')

    def _apply_amp(self):
        try:
            patch = {'amplifier': {
                'enabled': bool(self._vars['amp.enabled'].get()),
                'input_polarity': int(self._vars['amp.polarity'].get()),
                'coarse_gain': self._float('amp.coarse_gain'),
                'fine_gain': self._float('amp.fine_gain'),
                'undershoot_fraction': 0.0 if self._vars['response.model'].get() == 'rc' else self._float('amp.undershoot_fraction'),
                'response': {
                    'model': self._vars['response.model'].get(),
                    'shaping_tau_s': self._float('response.shaping_us') * 1e-6,
                    'order': int(self._vars['response.order'].get()),
                    'ac_coupled': bool(self._vars['response.ac_coupled'].get()),
                    'coupling_tau_s': self._float('response.coupling_us') * 1e-6,
                },
                'undershoot_tau_s': self._float('amp.undershoot_tau_us') * 1e-6,
                'rail_v': self._float('amp.rail_v'),
                'baseline_v': self._float('amp.baseline_v'),
            }}
            self._submit_equipment(patch, self.AMP_KEYS, 'Amplifier')
        except ValueError as exc:
            if hasattr(self, 'status_var'):
                self.status_var.set(f'Invalid amplifier draft (not applied): {exc}')

    def _apply_wiring(self):
        patch = {'wiring': {
            'amp_input': self._vars['wire.amp_input'].get(),
            'c1_input': self._vars['wire.c1_input'].get(),
            'c2_input': self._vars['wire.c2_input'].get(),
        }}
        self._submit_equipment(patch, self.WIRE_KEYS, 'Routing')

    def _apply_noise(self):
        try:
            patch = {'noise': {
                'baseline_rms_v': self._float('noise.rms_v'),
                'noise_events_enabled': bool(self._vars['noise.events_enabled'].get()),
                'noise_event_rate_hz': self._float('noise.rate_hz'),
                'noise_event_amplitude_v': self._float('noise.amp_v'),
            }}
            self._submit_equipment(patch, self.NOISE_KEYS, 'Noise')
        except ValueError as exc:
            if hasattr(self, 'status_var'):
                self.status_var.set(f'Invalid noise draft (not applied): {exc}')

    def mark_applied(self, section_keys: set[str] | dict | None, snap: dict):
        if section_keys:
            if isinstance(section_keys, dict):
                generations = getattr(self, '_draft_generations', {})
                resolved = {key for key, generation in section_keys.items()
                            if generations.get(key, 0) == generation}
            else:
                # Compatibility for direct callers without submission tokens:
                # only reconcile fields already matching acknowledged values.
                ack = self._extract_acknowledged(snap)
                resolved = {key for key in section_keys if key in self._vars
                            and str(self._vars[key].get()) == str(ack.get(key))}
            self._dirty.difference_update(resolved)
        self.sync_from_snapshot(snap)
        if hasattr(self, 'status_var'):
            self.status_var.set(f'Applied (revision {snap.get("source_revision", "?")})')

    def mark_rejected(self, section_keys: set[str] | None, message: str):
        if section_keys:
            generations = getattr(self, '_draft_generations', {})
            self._dirty.update(key for key in section_keys
                               if not isinstance(section_keys, dict)
                               or generations.get(key, 0) == section_keys[key])
        self._update_draft_label()
        if hasattr(self, 'status_var'):
            self.status_var.set(f'Rejected by server (draft preserved): {message}')

    def revert_drafts(self):
        if not hasattr(self, '_draft_generations'):
            self._draft_generations = {}
        for key in self._vars:
            self._draft_generations[key] = self._draft_generations.get(key, 0) + 1
        self._dirty.clear()
        ack = getattr(self, '_acknowledged', {})
        self._syncing = True
        try:
            for key, val in ack.items():
                if key in self._vars:
                    self._vars[key].set(val)
        finally:
            self._syncing = False
        self._update_draft_label()
        self._update_control_states()
        if hasattr(self, 'status_var'):
            self.status_var.set('Reverted draft edits to server-acknowledged values')

    @staticmethod
    def _extract_acknowledged(snap: dict) -> dict:
        eq = snap.get('equipment', {})
        p = eq.get('pulser', {})
        att = eq.get('attenuator', {})
        amp = eq.get('amplifier', {})
        w = eq.get('wiring', {})
        n = eq.get('noise', {})
        d = eq.get('detector', {})
        response = amp.get('response', {})
        detector_defaults = asdict(Detector())
        return {
            **{'detector.'+key: d.get(key,detector_defaults[key]) for key in EquipmentPanel.DETECTOR_KEYS_FIELDS},
            'response.model': response.get('model','legacy'),
            'response.shaping_us': f"{response.get('shaping_tau_s', .3e-6)*1e6:g}",
            'response.order': str(response.get('order',3)),
            'response.ac_coupled': bool(response.get('ac_coupled',True)),
            'response.coupling_us': f"{response.get('coupling_tau_s', .3e-6)*1e6:g}",
            'pulser.enabled': bool(p.get('enabled', True)),
            'pulser.mode': str(p.get('mode', 'periodic')),
            'pulser.rate_hz': f"{p.get('rate_hz', 100.0):g}",
            'pulser.rise_us': f"{p.get('rise_s', 50e-9) * 1e6:g}",
            'pulser.fall_us': f"{p.get('fall_s', 50e-9) * 1e6:g}",
            'pulser.amplitude_rms_pct': f"{p.get('amplitude_rms_fraction', 0) * 100:g}",
            'pulser.width_us': f"{p.get('width_s', 1e-6) * 1e6:g}",
            'pulser.active_level_v': f"{p.get('active_level_v', 0.5):g}",
            'pulser.polarity': str(p.get('polarity', 1)),
            'pulser.phase_ns': f"{p.get('phase_s', 0.0) * 1e9:g}",
            'pulser.jitter_rms_ns': f"{p.get('jitter_rms_s', 0.0) * 1e9:g}",
            'pulser.load_mode': str(p.get('load_mode', 'high_z')),
            'att.enabled': bool(att.get('enabled', True)),
            'att.db': f"{att.get('attenuation_db', 0.0):g}",
            'amp.enabled': bool(amp.get('enabled', True)),
            'amp.polarity': str(amp.get('input_polarity', 1)),
            'amp.coarse_gain': f"{amp.get('coarse_gain', 1.0):g}",
            'amp.fine_gain': f"{amp.get('fine_gain', 1.0):g}",
            'amp.undershoot_tau_us': f"{amp.get('undershoot_tau_s', 2e-6) * 1e6:g}",
            'amp.undershoot_fraction': f"{amp.get('undershoot_fraction', 0.0):g}",
            'amp.rail_v': f"{amp.get('rail_v', 2.5):g}",
            'amp.baseline_v': f"{amp.get('baseline_v', 0.0):g}",
            'wire.amp_input': str(w.get('amp_input', 'attenuator')),
            'wire.c1_input': str(w.get('c1_input', 'amp')),
            'wire.c2_input': str(w.get('c2_input', 'none')),
            'noise.rms_v': f"{n.get('baseline_rms_v', 0.0):g}",
            'noise.events_enabled': bool(n.get('noise_events_enabled', False)),
            'noise.rate_hz': f"{n.get('noise_event_rate_hz', 0.0):g}",
            'noise.amp_v': f"{n.get('noise_event_amplitude_v', 0.05):g}",
        }

    def sync_from_snapshot(self, snap: dict):
        """Update non-dirty controls, gain label, and routing mismatch warning from acknowledged snapshot."""
        if not hasattr(self, '_dirty'):
            self._dirty = set()
        if not hasattr(self, '_acknowledged'):
            self._acknowledged = {}
        ack = self._extract_acknowledged(snap)
        self._acknowledged = ack

        self._syncing = True
        try:
            for key, val in ack.items():
                if key in self._vars and key not in self._dirty:
                    self._vars[key].set(val)
        finally:
            self._syncing = False
        self._update_draft_label()
        self._update_control_states()
        if hasattr(self, '_pmt_gain_var'):
            detector = Detector(**snap.get('equipment', {}).get('detector', {}))
            self._pmt_gain_var.set(f'Acknowledged PMT gain: {detector.gain:.3g}' if detector.enabled else 'Detector off')

        eq = snap.get('equipment', {})
        amp = eq.get('amplifier', {})
        eff = amp.get('input_polarity', 1) * amp.get('coarse_gain', 1.0) * amp.get('fine_gain', 1.0)
        self._eff_gain_var.set(f'Effective gain: {eff:+.2f}x (rail +/-{amp.get("rail_v", 2.5):.2f} V)')

        wire = eq.get('wiring', {})
        cfg = snap.get('effective_settings', {})
        trig_ch = cfg.get('trigger_channel', 0)
        ch_route = wire.get('c1_input' if trig_ch == 0 else 'c2_input', 'none')
        if snap.get('device_open') and ch_route == 'none':
            self._mismatch_var.set(
                f'WARNING: Client triggers on C{trig_ch + 1} (SDK idx {trig_ch}), which is wired to NONE!'
            )
        else:
            self._mismatch_var.set('')
