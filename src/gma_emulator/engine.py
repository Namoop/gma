"""Headless event-driven bench engine: source scheduler, signal chain, and Single-mode digitizer.

All public mutations are serialized by the service. Tests can inject a clock.
"""

from collections import Counter, deque
from dataclasses import asdict, replace
import time
import uuid

import numpy as np

from .digitizer import check_trigger_crossing, quantize_channel
from .electronics import channel_signal_spec, evaluate_channel_history, evaluate_tap_history
from .response import support_ns
from .models import patch_equipment, Amplifier, Attenuator, Equipment, Noise, Profile, Pulser, Source, Wiring, finite
from .sources import PulseEvent, SourceScheduler


class DeviceError(Exception):
    def __init__(self, message, code='DEVICE_ERROR'):
        super().__init__(message)
        self.code = code


class Engine:
    SCALARS = {'Frequency': 'fs', 'BufferSize': 'size', 'AcquisitionMode': 'mode',
               'TriggerSource': 'source', 'TriggerChannel': 'trigger_channel',
               'TriggerType': 'trigger_type', 'TriggerLevel': 'level',
               'TriggerCondition': 'slope', 'TriggerAutoTimeout': 'auto_timeout',
               'TriggerPosition': 'position', 'TriggerHysteresis': 'hysteresis'}
    CHANNELS = {'ChannelEnable': 'enabled', 'ChannelRange': 'ranges',
                'ChannelOffset': 'offsets', 'ChannelFilter': 'filters',
                'ChannelCoupling': 'coupling'}

    def __init__(self, profile=None, clock=time.monotonic_ns, recorder=None):
        self.profile = profile or Profile()
        self.clock, self.origin_ns = clock, clock()
        self.id = str(uuid.uuid4())
        self.time_ns = 0
        self.present = True
        self.owner = None
        self.handle = 0
        self.next_handle = 1
        self.auto_configure = 1
        self.source = self.profile.source
        self.equipment = self.profile.resolved_equipment()
        self.revision = 0
        self.equip_history = deque([(0, self.equipment)])
        self.pulses = deque()
        self.ledger = deque(maxlen=1024)
        self.controls = deque(maxlen=256)
        self.errors = deque(maxlen=128)
        self.counts, self.calls, self.exposure_ns = Counter(), Counter(), Counter()
        self.frame_sequence = 0
        self.recorder = recorder
        self._recorder_failed = False
        self.advance_wall_ns_total = 0
        self.advance_wall_ns_max = 0
        self.scheduler = SourceScheduler(self.profile.seed, self.equipment.pulser, self.equipment.noise, self.equipment.detector, self.equipment.amplifier.response)
        self.active_observation = None
        self.completed_observations = deque(maxlen=32)
        self._scenario = None
        self._scenario_dispatching = False
        self._reset_adc()

    def record_error(self, origin: str, code: str, message: str):
        rec = {'time_ns': self.time_ns, 'origin': origin, 'code': code, 'message': message}
        self.errors.append(rec)
        if self.recorder is not None:
            self.recorder.record_error(rec)

    def recording_profile(self):
        return replace(self.profile,source=self.source,equipment=self.equipment).to_dict()

    def reset_experiment(self, *, rotate_recording=True, new_id=None):
        """Explicit whole-experiment reset: new ID, rotates recorder, invalidates handles, resets counters."""
        self._disarm()
        prev_snapshot = self.snapshot()
        new_id = new_id or str(uuid.uuid4())
        if self.recorder is not None and rotate_recording:
            old_recorder = self.recorder
            try:
                self.recorder = old_recorder.rotate(new_id, self.recording_profile(), prev_snapshot)
            except Exception as exc:
                self.recorder = None
                self._recorder_failed = True
                self.record_error('control', 'RECORDING_ERROR', f'Recording rotation failed: {exc}')
                raise DeviceError(f'Recording rotation failed: {exc}', 'RECORDING_ERROR') from exc
        self._scenario = None
        self.pending_trigger = None
        self.id = new_id
        self.origin_ns = self.clock()
        self.time_ns = 0
        self.owner = None
        self.handle = 0
        self.auto_configure = 1
        self.revision = 0
        self.equip_history = deque([(0, self.equipment)])
        self.pulses.clear()
        self.ledger.clear()
        self.controls.clear()
        self.errors.clear()
        self.counts, self.calls, self.exposure_ns = Counter(), Counter(), Counter()
        self.advance_wall_ns_total = 0
        self.advance_wall_ns_max = 0
        self.frame_sequence = 0
        self.active_observation = None
        self.completed_observations.clear()
        self.scheduler = SourceScheduler(self.profile.seed, self.equipment.pulser, self.equipment.noise, self.equipment.detector, self.equipment.amplifier.response)
        self._reset_adc()

    def install_scenario(self, scenario):
        """Service calls this after an explicit whole-experiment reset."""
        from .scenarios import ScriptedScheduler
        self._scenario = scenario
        self._scenario_dispatching = True
        try:
            self.set_equipment(scenario.initial)
        finally:
            self._scenario_dispatching = False
        if scenario.pulses is not None:
            self.scheduler = ScriptedScheduler(self.profile.seed, self.equipment.pulser,
                                               self.equipment.noise, scenario.pulses)
        self.controls.append(dict(time_ns=0, op='scenario_start', sha256=scenario.sha256))
        if self.recorder is not None:
            self.recorder.record_control(dict(time_ns=0, op='scenario_start',
                                              sha256=scenario.sha256, scenario=scenario.data))

    def _scenario_action(self):
        action = self._scenario.actions.popleft()
        self._scenario_dispatching = True
        try:
            op = action['op']
            if op == 'equipment': self.set_equipment(action['patch'])
            elif op == 'present': self.set_present(action['present'])
            else:
                self.controls.append(dict(time_ns=self.time_ns, op='marker', label=action['label']))
            self._scenario.executed += 1
            rec = dict(op='scenario_action', requested_ns=action['at_ns'],
                       effective_ns=self.time_ns, host_dispatch_ns=self.clock(), action=action)
            self.controls.append(rec)
            if self.recorder is not None: self.recorder.record_control(rec)
        except Exception as exc:
            self._scenario.status = 'failed'
            self._scenario.error = str(exc)
            self._scenario.actions.clear()
            if hasattr(self.scheduler, 'stopped'): self.scheduler.stopped = True
            self.record_error('scenario', 'SCENARIO_FAILED', str(exc))
        finally:
            self._scenario_dispatching = False

    def now(self):
        return self.clock() - self.origin_ns

    def _resolve_pending_trigger(self, accepted):
        pending = getattr(self, 'pending_trigger', None)
        if pending is None: return
        self.pending_trigger = None
        outcome = 'assigned_to_trigger' if accepted else 'trigger_candidate_cancelled'
        self.counts['pending_trigger'] -= 1
        self.counts[outcome] += 1
        event = pending['event']
        for row in reversed(self.ledger):
            if row['id'] == event.id:
                row['outcome'] = outcome
                break
        if self.recorder is not None:
            self.recorder.record_control(dict(op='trigger_resolution',time_ns=self.time_ns,
                                              pulse_id=event.id,outcome=outcome))
        if accepted:
            self._frame_start(pending['time_ns'],event.id,pulse_kind=event.kind)

    def _reset_adc(self):
        self._resolve_pending_trigger(False)
        self.pending_trigger = None
        if getattr(self, 'frame', None) is not None and not self.frame['prepared']:
            self.counts['unread_frames_aborted'] += 1
        self.values = dict(fs=1e6, size=4096, mode=0, source=0, trigger_channel=0,
                           trigger_type=0, level=0.0, slope=0, auto_timeout=0.0,
                           position=0.0, hysteresis=0.0, enabled=[0, 0], ranges=[5., 5.],
                           offsets=[0., 0.], filters=[0, 0], coupling=[0, 0])
        self.frame = None
        self.config_ready_ns = None
        self.arm_at_ns = None
        self.busy_until_ns = None

    def _disarm(self):
        self._resolve_pending_trigger(False)
        if self.frame is not None and not self.frame['prepared']:
            self.counts['unread_frames_aborted'] += 1
        self.frame = None
        self.config_ready_ns = None
        self.arm_at_ns = None
        self.busy_until_ns = None

    def state(self, at=None):
        at = self.time_ns if at is None else at
        if self.frame is not None:
            if self.frame['samples'] is not None:
                return 2
            return 1 if at < self.frame['trigger_ns'] else 3
        if self.busy_until_ns is not None and at < self.busy_until_ns:
            return 4
        if self.arm_at_ns is None:
            return 0
        if at < self.config_ready_ns:
            return 4
        return 5 if at < self.arm_at_ns else 1

    def _frame_start(self, when, pulse_id=None, automatic=False, pulse_kind='signal'):
        self.frame_sequence += 1
        n_pre = self.values['size'] // 2
        before = round(n_pre / self.values['fs'] * 1e9)
        after = round((self.values['size'] - n_pre) / self.values['fs'] * 1e9)
        self.frame = dict(
            id=f'{self.id}/{self.frame_sequence}',
            trigger_ns=when,
            start_ns=when - before,
            end_ns=when + after,
            samples=None,
            trigger_event=pulse_id,
            trigger_kind=pulse_kind,
            automatic=automatic,
            prepared=False,
            settings={k: v.copy() if isinstance(v, list) else v for k, v in self.values.items()},
        )
        self.counts['automatic_frames' if automatic else 'triggered_frames'] += 1
        if not automatic and pulse_kind == 'noise':
            self.counts['noise_triggers'] += 1

    def _auto_time(self):
        if self.arm_at_ns is None or self.frame is not None:
            return None
        if self.values['source'] == 0:
            return self.arm_at_ns
        if self.values['auto_timeout'] > 0:
            return self.arm_at_ns + round(self.values['auto_timeout'] * 1e9)
        return None

    def _pulse(self, when, kind='signal'):
        input_state = self.state(when)
        self.counts['generated_pulses'] += 1
        if kind == 'noise':
            self.counts['generated_noise_events'] += 1
        event = self.scheduler.make_event(self.counts['generated_pulses'], when, kind)
        if event.response is None:
            event = replace(event, response=self.equipment.amplifier.response)
        if kind == 'detector': self.counts['generated_detector_events'] += 1
        self.pulses.append(event)
        self._prune(when)
        reason = 'missed_unarmed'
        if self.frame is not None and when < self.frame['end_ns']:
            reason = 'extra_pulses_in_frame'
        elif self.handle and self.present and self.arm_at_ns is not None and when >= self.arm_at_ns and self.frame is None:
            ch = self.values['trigger_channel']
            if not self.values['enabled'][ch]:
                reason = 'unrouted_or_disabled'
            else:
                pending = self.pending_trigger
                scale, _, _ = channel_signal_spec(self.equipment,ch,event.kind)
                crossing, reason = check_trigger_crossing(
                    event=event, when_ns=when, pulses=list(self.pulses),
                    equip=self.equipment, channel=ch, level=self.values['level'],
                    slope=self.values['slope'], fs=self.values['fs'],
                    offset=self.values['offsets'][ch], range_v=self.values['ranges'][ch],
                )
                if pending is not None and event.amplitude*scale != 0:
                    # A newly arriving contribution can advance, postpone or
                    # remove a future crossing. No frame is accepted in advance.
                    if crossing is None:
                        self._resolve_pending_trigger(False)
                    else:
                        pending['time_ns'] = crossing
                        if crossing <= when: self._resolve_pending_trigger(True)
                    reason = 'extra_pending_pulse'
                elif crossing is not None:
                    if crossing > when and ((event.response or self.equipment.amplifier.response).model == 'rc' or event.kind == 'detector'):
                        self.pending_trigger = dict(time_ns=crossing,event=event)
                        reason = 'pending_trigger'
                    else:
                        self._frame_start(crossing, event.id, pulse_kind=kind)
                        reason = 'assigned_to_trigger'
        self.counts[reason] += 1
        if reason == 'missed_unarmed':
            self.counts[f'missed_unarmed_state_{input_state}'] += 1
        record = dict(id=event.id, time_ns=when, kind=kind, outcome=reason, state=input_state)
        if kind == 'detector':
            record.update(source_revision=self.revision, pmt_rise_ns=event.rise_ns, pmt_decay_ns=event.decay_ns,
                          deposited_energy_kev=event.deposited_energy_kev, photoelectrons=event.photoelectrons,
                          charge_c=event.charge_c, pmt_gain=event.pmt_gain, pmt_peak_v=event.amplitude)
        self.ledger.append(record)
        if self.recorder is not None:
            self.recorder.record_source_event(record)

    def _advance_idle_periodic(self, target):
        """Exact bulk accounting for an unarmed deterministic electrical source.

        No recorded event may bypass the writer. Retain every pulse that can
        affect a future frame and the full bounded source ledger. No random
        stream is advanced by this optimization.
        """
        import math
        s = self.scheduler
        if (target >= 2**53 or type(s) is not SourceScheduler or self.recorder is not None or self._scenario is not None
                or self.arm_at_ns is not None or self.frame is not None or self.pending_trigger is not None
                or s.next_detector_ns is not None or s.next_noise_ns is not None
                or s.next_signal_ns is None or s.pulser.mode != 'periodic'
                or s.pulser.jitter_rms_s or s.pulser.amplitude_rms_fraction
                or self.equipment.amplifier.response.model != 'legacy'
                or any(t is not None and t > self.time_ns for t in (self.config_ready_ns,self.busy_until_ns))):
            return False
        period = 1e9/s.pulser.rate_hz
        phase = round(s.pulser.phase_s*1e9)
        if phase < 0: phase = round(phase % period)
        epoch = s.signal_epoch_ns + phase
        first = s.signal_index
        def at(index): return epoch + round(index*period)
        last = math.ceil((target-epoch)/period)-1
        while last >= first and at(last) >= target: last -= 1
        while at(last+1) < target: last += 1
        count = last-first+1
        if count < 512: return False
        first_id = self.counts['generated_pulses']+1
        template = s.make_event(first_id,at(first),'signal')
        span = support_ns(template,self.equipment.amplifier)
        keep = target-round((self.profile.max_window_s+.02)*1e9)
        retained = max(first,math.floor((keep-span-epoch)/period)-1)
        while retained <= last and at(retained)+span < keep: retained += 1
        for index in range(retained,last+1):
            self.pulses.append(PulseEvent(first_id+index-first,at(index),template.amplitude,
                              template.width_ns,template.rise_ns,template.fall_ns,
                              response=template.response))
        state = self.state()
        for index in range(max(first,last-self.ledger.maxlen+1),last+1):
            self.ledger.append(dict(id=first_id+index-first,time_ns=at(index),kind='signal',
                                    outcome='missed_unarmed',state=state))
        self.counts['generated_pulses'] += count
        self.counts['missed_unarmed'] += count
        self.counts[f'missed_unarmed_state_{state}'] += count
        self.exposure_ns[str(state)] += target-self.time_ns
        self.time_ns = target
        s.signal_index = last+1
        s.next_signal_ns = at(last+1)
        self._prune(target)
        return True

    def advance(self, target=None):
        if self._scenario_dispatching:
            return
        wall_start = time.monotonic_ns()
        target = self.now() if target is None else target
        if target < self.time_ns:
            raise ValueError('Simulator time cannot go backwards')
        if self._advance_idle_periodic(target):
            wall = time.monotonic_ns()-wall_start
            self.advance_wall_ns_total += wall
            self.advance_wall_ns_max = max(self.advance_wall_ns_max,wall)
            return
        while True:
            actions = []
            if self.pending_trigger is not None and self.pending_trigger['time_ns'] <= target:
                actions.append((self.pending_trigger['time_ns'], 3, 'trigger'))
            if self._scenario is not None and self._scenario.actions:
                action_time = self._scenario.actions[0]['at_ns']
                if action_time <= target:
                    actions.append((action_time, -1, 'scenario'))
            next_t, next_kind = self.scheduler.next_event_time()
            if next_t is not None and next_t < target:
                actions.append((next_t, 2, f'pulse:{next_kind}'))
            if self.frame is not None and self.frame['samples'] is None:
                if self.time_ns < self.frame['trigger_ns'] <= target:
                    actions.append((self.frame['trigger_ns'], 0, 'transition'))
                if self.frame['end_ns'] <= target:
                    actions.append((self.frame['end_ns'], 0, 'complete'))
            else:
                auto = self._auto_time()
                if auto is not None and auto <= target:
                    actions.append((auto, 1, 'auto'))
            if self.frame is None:
                for boundary in (self.config_ready_ns, self.arm_at_ns, self.busy_until_ns):
                    if boundary is not None and self.time_ns < boundary <= target:
                        actions.append((boundary, 0, 'transition'))
            if not actions:
                break
            when, _, action = min(actions)
            self.exposure_ns[str(self.state())] += when - self.time_ns
            self.time_ns = when
            if action == 'scenario':
                self._scenario_action()
            elif action == 'trigger':
                self._resolve_pending_trigger(True)
            elif action == 'complete':
                self._complete_frame()
            elif action == 'auto':
                self._frame_start(when, automatic=True)
            elif action.startswith('pulse:'):
                kind = action.split(':', 1)[1]
                self._pulse(when, kind=kind)
                if kind == 'detector':
                    self.scheduler.advance_detector(when)
                elif kind == 'signal':
                    self.scheduler.advance_signal(when)
                else:
                    self.scheduler.advance_noise(when)
        self.exposure_ns[str(self.state())] += target - self.time_ns
        self.time_ns = target
        self._prune(target)
        if self._scenario is not None and self._scenario.status == 'running' and not self._scenario.actions:
            if not hasattr(self.scheduler, 'script') or self.scheduler.cursor == len(self.scheduler.script):
                self._scenario.status = 'completed'
        wall = time.monotonic_ns() - wall_start
        self.advance_wall_ns_total += wall
        if wall > self.advance_wall_ns_max:
            self.advance_wall_ns_max = wall

    def _prune(self, at):
        keep = at - round((self.profile.max_window_s + .02) * 1e9)
        while self.pulses and self.pulses[0].time_ns + support_ns(self.pulses[0], self.equipment.amplifier) < keep:
            self.pulses.popleft()
        while len(self.equip_history) > 1 and self.equip_history[1][0] < keep:
            self.equip_history.popleft()

    def _complete_frame(self):
        frame, cfg = self.frame, self.frame['settings']
        times = frame['trigger_ns'] + (np.arange(cfg['size']) - cfg['size'] // 2) * 1e9 / cfg['fs']
        t0, t1 = times[0], times[-1]
        contributors = [
            ev.id for ev in self.pulses
            if not (ev.time_ns >= t1 or ev.time_ns + support_ns(ev, self.equipment.amplifier) < t0)
        ]
        history = list(self.equip_history)
        arrays = []
        analog_clipped = False
        adc_clipped = False
        for channel in (0, 1):
            analog_v, flags = evaluate_channel_history(
                times, list(self.pulses), history, channel, self.profile.seed, self.frame_sequence
            )
            analog_clipped |= flags['analog_clipped']
            quantized, ch_adc_clipped = quantize_channel(
                analog_v, cfg['offsets'][channel], cfg['ranges'][channel], self.profile.adc_bits
            )
            adc_clipped |= ch_adc_clipped
            arrays.append(quantized)
        samples = np.asarray(arrays, dtype='<f8')
        frame['samples'] = samples
        frame['contributors'] = contributors[:1024]
        frame['contributor_count'] = len(contributors)
        frame['analog_clipped'] = analog_clipped
        frame['adc_clipped'] = adc_clipped
        self.counts['completed_frames'] += 1
        if analog_clipped:
            self.counts['analog_clipped_frames'] += 1
        if adc_clipped:
            self.counts['adc_clipped_frames'] += 1
        if self.recorder is not None:
            meta = {
                'id': frame['id'],
                'trigger_ns': frame['trigger_ns'],
                'automatic': frame['automatic'],
                'trigger_kind': frame['trigger_kind'],
                'contributor_count': frame['contributor_count'],
                'analog_clipped': analog_clipped,
                'adc_clipped': adc_clipped,
                'settings': frame['settings'],
            }
            self.recorder.record_frame(meta, samples)

    def _handle(self, owner, handle):
        if not self.present:
            raise DeviceError('Virtual ADS disconnected', 'ABSENT')
        if self.owner != owner or not self.handle or handle != self.handle:
            raise DeviceError('Invalid, closed, or stale device handle', 'INVALID_HANDLE')

    def release(self, owner, *, advance=True):
        if advance:
            self.advance()
        if self.owner == owner:
            self._disarm()
            self.owner, self.handle = None, 0
            self.counts['closes'] += 1

    def set_present(self, value):
        if type(value) is not bool:
            raise ValueError('present must be boolean')
        self.advance()
        if not value and self.owner:
            self.release(self.owner)
        self.present = value
        self.revision += 1
        rec = dict(time_ns=self.time_ns, revision=self.revision, patch={'present': value})
        self.controls.append(rec)
        if self.recorder is not None:
            self.recorder.record_control(rec)

    def set_source(self, patch):
        """Legacy flat source patch; validates atomically before any mutation."""
        if not isinstance(patch, dict):
            raise TypeError('Source patch must be a mapping')
        e = self.equipment
        new_source = replace(self.source, **patch)
        new_pulser = replace(
            e.pulser,
            mode=new_source.mode,
            enabled=new_source.enabled,
            rate_hz=new_source.rate_hz,
            active_level_v=new_source.amplitude_v,
            polarity=new_source.polarity,
            width_s=new_source.width_s,
            rise_s=new_source.rise_s,
            fall_s=new_source.fall_s,
        )
        new_amp = replace(
            e.amplifier,
            coarse_gain=new_source.gain,
            fine_gain=1.0,
            baseline_v=new_source.baseline_v,
            rail_v=new_source.analog_rail_v,
        )
        new_wiring = replace(
            e.wiring,
            c1_input='amp' if new_source.wired_channel == 0 else 'none',
            c2_input='amp' if new_source.wired_channel == 1 else 'none',
        )
        new_noise = replace(e.noise, baseline_rms_v=new_source.noise_rms_v)
        new_equip = Equipment(
            pulser=new_pulser, attenuator=e.attenuator,
            amplifier=new_amp, wiring=new_wiring, noise=new_noise, detector=e.detector,
        )

        self.advance()
        prev_source = self.source
        if new_amp != e.amplifier or new_wiring != e.wiring:
            self._resolve_pending_trigger(False)
        self.source = new_source
        self.equipment = new_equip
        self.revision += 1
        self.equip_history.append((self.time_ns, new_equip))
        rec = dict(time_ns=self.time_ns, revision=self.revision, patch=patch)
        self.controls.append(rec)
        if self.recorder is not None:
            self.recorder.record_control(rec)
        self.scheduler.update_pulser(new_pulser)
        if any(getattr(prev_source, k) != getattr(new_source, k) for k in ('mode', 'rate_hz', 'enabled')):
            self.scheduler.reschedule_signal(self.time_ns, new_pulser)

    def set_equipment(self, patch: dict):
        """Atomic Equipment patch (pulser, attenuator, amplifier, wiring, noise)."""
        if not isinstance(patch, dict):
            raise TypeError('Equipment patch must be a mapping')
        e = self.equipment
        new_equip = patch_equipment(e, patch)
        new_pulser, new_att, new_amp = new_equip.pulser, new_equip.attenuator, new_equip.amplifier
        new_wiring, new_noise = new_equip.wiring, new_equip.noise
        wired_ch = 0 if new_wiring.c1_input != 'none' else (1 if new_wiring.c2_input != 'none' else 0)
        new_source = Source(
            mode=new_pulser.mode, enabled=new_pulser.enabled, rate_hz=new_pulser.rate_hz,
            amplitude_v=new_pulser.active_level_v, polarity=new_pulser.polarity,
            width_s=new_pulser.width_s, rise_s=new_pulser.rise_s, fall_s=new_pulser.fall_s,
            baseline_v=new_amp.baseline_v, noise_rms_v=new_noise.baseline_rms_v,
            wired_channel=wired_ch, gain=new_amp.coarse_gain * new_amp.fine_gain,
            analog_rail_v=new_amp.rail_v,
        )

        self.advance()
        prev_pulser, prev_noise = e.pulser, e.noise
        if new_amp != e.amplifier or new_wiring != e.wiring:
            self._resolve_pending_trigger(False)
        self.equipment = new_equip
        self.source = new_source
        self.revision += 1
        self.equip_history.append((self.time_ns, new_equip))
        rec = dict(time_ns=self.time_ns, revision=self.revision, patch=patch)
        self.controls.append(rec)
        if self.recorder is not None:
            self.recorder.record_control(rec)
        self.scheduler.update_pulser(new_pulser)
        self.scheduler.update_noise(new_noise)
        self.scheduler.response = new_amp.response
        self.scheduler.detector = new_equip.detector
        if any(getattr(e.detector,k) != getattr(new_equip.detector,k) for k in ('mode','enabled','rate_hz')):
            self.scheduler.reschedule_detector(self.time_ns,new_equip.detector)
        if any(getattr(prev_pulser, k) != getattr(new_pulser, k)
               for k in ('mode', 'rate_hz', 'enabled', 'phase_s')):
            self.scheduler.reschedule_signal(self.time_ns, new_pulser)
        if any(getattr(prev_noise, k) != getattr(new_noise, k)
               for k in ('noise_events_enabled', 'noise_event_rate_hz', 'noise_event_amplitude_v')):
            self.scheduler.reschedule_noise(self.time_ns, new_noise)

    def begin_observation(self, label: str = '') -> dict:
        self.advance()
        marker = {
            'label': str(label),
            'start_ns': self.time_ns,
            'start_counts': dict(self.counts),
            'start_exposure_ns': dict(self.exposure_ns),
        }
        self.active_observation = marker
        return marker

    def end_observation(self) -> dict:
        self.advance()
        if self.active_observation is None:
            raise DeviceError('No active observation interval', 'INVALID_STATE')
        start = self.active_observation
        end_counts = dict(self.counts)
        end_exp = dict(self.exposure_ns)
        delta_counts = {
            k: end_counts.get(k, 0) - start['start_counts'].get(k, 0)
            for k in set(end_counts) | set(start['start_counts'])
        }
        delta_exp = {
            k: end_exp.get(k, 0) - start['start_exposure_ns'].get(k, 0)
            for k in set(end_exp) | set(start['start_exposure_ns'])
        }
        summary = {
            'label': start['label'],
            'start_ns': start['start_ns'],
            'end_ns': self.time_ns,
            'duration_ns': self.time_ns - start['start_ns'],
            'delta_counts': delta_counts,
            'delta_exposure_ns': delta_exp,
        }
        self.active_observation = None
        self.completed_observations.append(summary)
        return summary

    def scope_preview(self, tap: str | None = None, window_s: float = 5e-6, num_samples: int = 500) -> dict:
        """Render an independent reference scope trace without advancing random streams or counters."""
        self.advance()
        tap = tap or self.equipment.wiring.scope_tap
        if tap not in Wiring.VALID_TAPS:
            raise ValueError(f'Invalid scope tap: {tap}')
        finite(window_s, 'window_s', 1e-8, 0.1)
        if type(num_samples) is not int or not 16 <= num_samples <= 4096:
            raise ValueError('num_samples must be in [16, 4096]')
        window_ns = round(window_s * 1e9)
        # Center around the most recent pulse in the window if available, else [time_ns - window_ns, time_ns]
        end_ns = self.time_ns
        start_ns = end_ns - window_ns
        reference = self.pulses[-1] if self.pulses else None
        if reference is not None:
            start_ns = reference.time_ns - window_ns // 4
            end_ns = start_ns + window_ns
        times_ns = np.linspace(start_ns, end_ns, num_samples, dtype=np.float64)
        voltages, flags = evaluate_tap_history(
            times_ns, list(self.pulses), list(self.equip_history), tap,
            seed=self.profile.seed, frame_seq=self.frame_sequence, include_noise=True,
        )
        return {
            'tap': tap,
            'reference_pulse_id': reference.id if reference is not None else None,
            'pulse_offset_s': (reference.time_ns - start_ns) * 1e-9 if reference is not None else 0.0,
            'units': 'V',
            'time_ns': self.time_ns,
            'trace_age_ns': max(0, self.time_ns - round(end_ns)),
            'start_ns': float(start_ns),
            'end_ns': float(end_ns),
            'times_s': ((times_ns - start_ns) * 1e-9).tolist(),
            'voltages_v': voltages.tolist(),
            'flags': flags,
            'client_open': bool(self.handle),
            'client_trigger_level_v': self.values['level'],
            'client_trigger_channel': self.values['trigger_channel'],
            'client_ranges_v': list(self.values['ranges']),
            'client_offsets_v': list(self.values['offsets']),
        }

    def latency_s(self, function, args=()):
        delay = self.profile.timing.call_ms
        full_configuration = function == 'FDwfAnalogInReset' or (
            function == 'FDwfAnalogInConfigure' and len(args) > 1 and args[1])
        if full_configuration or (
                function.startswith('FDwfAnalogIn') and function.endswith('Set') and self.auto_configure):
            delay += self.profile.timing.configure_ms
        return delay / 1000

    def invoke(self, owner, function, args, ready_delay_s=0):
        self.advance()
        self.calls[function if function in self.calls or len(self.calls) < 96 else 'other_functions'] += 1
        output, payload = {}, b''
        if function == 'FDwfGetVersion':
            return dict(text='MOCK-DWF/1'), payload
        if function == 'FDwfEnum':
            return dict(value=int(self.present)), payload
        if function in ('FDwfEnumDeviceName', 'FDwfEnumUserName', 'FDwfEnumSN'):
            return dict(text={
                'FDwfEnumDeviceName': 'Virtual Analog Discovery Studio',
                'FDwfEnumUserName': 'SYNTHETIC',
                'FDwfEnumSN': 'MOCK0001',
            }[function]), payload
        if function == 'FDwfEnumDeviceIsOpened':
            return dict(value=int(bool(self.handle))), payload
        if function in ('FDwfDeviceOpen', 'FDwfDeviceConfigOpen'):
            if not self.present:
                raise DeviceError('Virtual ADS not present', 'ABSENT')
            if self.owner is not None:
                raise DeviceError('Virtual ADS already open', 'BUSY')
            if args[0] not in (-1, 0) or function.endswith('ConfigOpen') and args[1] != 0:
                raise DeviceError('Unsupported device/configuration index', 'INVALID_ARGUMENT')
            self._reset_adc()
            self.owner, self.handle = owner, self.next_handle
            self.next_handle += 1
            self.auto_configure = 1
            self.counts['opens'] += 1
            return dict(value=self.handle), payload
        if not args:
            raise DeviceError('Missing handle', 'INVALID_ARGUMENT')
        self._handle(owner, args[0])
        if function == 'FDwfDeviceClose':
            self.release(owner)
        elif function == 'FDwfDeviceAutoConfigureSet':
            if args[1] not in (0, 1, 3):
                raise DeviceError('Invalid AutoConfigure value')
            self.auto_configure = args[1]
        elif function == 'FDwfDeviceAutoConfigureGet':
            output['value'] = self.auto_configure
        elif function == 'FDwfAnalogInChannelCount':
            output['value'] = 2
        elif function == 'FDwfAnalogInReset':
            self._reset_adc()
            self.busy_until_ns = self.time_ns + round(ready_delay_s * 1e9)
        elif function == 'FDwfAnalogInConfigure':
            if args[2]:
                if self.values['mode'] != 0 or not any(self.values['enabled']):
                    raise DeviceError('Only enabled-channel Single mode is supported')
                if self.values['size'] / self.values['fs'] > self.profile.max_window_s:
                    raise DeviceError('Capture window exceeds synthetic profile limit')
                self._disarm()
                self.config_ready_ns = self.time_ns + round(ready_delay_s * 1e9)
                self.arm_at_ns = self.config_ready_ns + round(
                    self.profile.timing.arm_ms * 1e6 + (self.values['size'] // 2) / self.values['fs'] * 1e9
                )
            else:
                self._disarm()
                if args[1]:
                    self.busy_until_ns = self.time_ns + round(ready_delay_s * 1e9)
        elif function == 'FDwfAnalogInStatus':
            output['state'] = self.state()
            if args[1] and self.frame is not None and self.frame['samples'] is not None:
                frame = self.frame
                channels = [i for i in (0, 1) if frame['settings']['enabled'][i]]
                output['frame'] = {
                    k: frame[k]
                    for k in ('id', 'trigger_ns', 'automatic', 'contributors', 'contributor_count',
                              'analog_clipped', 'adc_clipped')
                }
                output['frame'].update(
                    channels=channels, sample_count=frame['settings']['size'], dtype='<f8',
                    effective_sample_rate_hz=frame['settings']['fs'],
                    ready_monotonic_ns=self.origin_ns + frame['end_ns'],
                )
                payload = frame['samples'][channels].tobytes()
                if not frame['prepared']:
                    self.counts['snapshots_prepared'] += 1
                    frame['prepared'] = True
                else:
                    output['frame']['cached'] = True
                    payload = b''
        elif function.startswith('FDwfAnalogIn') and function[-3:] in ('Get', 'Set'):
            stem, action = function[len('FDwfAnalogIn'):-3], function[-3:]
            if stem in self.SCALARS:
                key = self.SCALARS[stem]
                if action == 'Get':
                    output['value'] = self.values[key]
                else:
                    value = finite(args[1], stem)
                    if key == 'fs':
                        value = min(100e6, max(1000., value))
                    elif key == 'size':
                        if value != int(value):
                            raise DeviceError('Integer sample count required')
                        value = min(self.profile.max_samples, max(64, int(value)))
                    elif key in ('mode', 'trigger_type', 'position', 'hysteresis') and value != 0:
                        raise DeviceError(f'Unsupported {stem}')
                    elif key in ('source',) and value not in (0, 2):
                        raise DeviceError('Unsupported trigger source')
                    elif key == 'trigger_channel' and value not in (0, 1):
                        raise DeviceError('Invalid trigger channel')
                    elif key == 'slope' and value not in (0, 1, 2):
                        raise DeviceError('Invalid trigger slope')
                    elif key == 'auto_timeout' and value < 0:
                        raise DeviceError('Negative trigger timeout')
                    if key in ('size', 'mode', 'source', 'trigger_type', 'trigger_channel', 'slope'):
                        if value != int(value):
                            raise DeviceError('Integer setting required')
                        value = int(value)
                    self.values[key] = value
            elif stem in self.CHANNELS:
                key, channel = self.CHANNELS[stem], args[1]
                if type(channel) is not int or channel not in (0, 1):
                    raise DeviceError('Invalid channel')
                if action == 'Get':
                    output['value'] = self.values[key][channel]
                else:
                    value = finite(args[2], stem)
                    if key == 'ranges':
                        value = min(50., max(.1, value))
                    elif key in ('filters', 'coupling') and value != 0:
                        raise DeviceError(f'Unsupported {stem}')
                    elif key == 'enabled' and value not in (0, 1):
                        raise DeviceError('Invalid channel enable')
                    if key in ('enabled', 'filters', 'coupling'):
                        value = int(value)
                    self.values[key][channel] = value
            else:
                raise DeviceError(f'Unsupported SDK function: {function}', 'UNSUPPORTED')
            if action == 'Set':
                self._disarm()
                if self.auto_configure:
                    self.busy_until_ns = self.time_ns + round(ready_delay_s * 1e9)
        else:
            raise DeviceError(f'Unsupported SDK function: {function}', 'UNSUPPORTED')
        return output, payload

    def snapshot(self):
        self.advance()
        return dict(
            schema_version=1,
            experiment_id=self.id,
            time_ns=self.time_ns,
            profile=self.profile.to_dict(),
            source=asdict(self.source),
            equipment=asdict(self.equipment),
            source_revision=self.revision,
            present=self.present,
            device_open=bool(self.handle),
            pending_trigger_ns=self.pending_trigger['time_ns'] if self.pending_trigger is not None else None,
            state=self.state(),
            effective_settings={k: v.copy() if isinstance(v, list) else v for k, v in self.values.items()},
            counts=dict(self.counts),
            sdk_calls=dict(self.calls),
            calls=dict(self.calls),
            state_exposure_ns=dict(self.exposure_ns),
            recent_source_events=list(self.ledger)[-32:],
            recent_controls=list(self.controls)[-8:],
            recent_errors=list(self.errors)[-32:],
            active_observation=self.active_observation,
            completed_observations=list(self.completed_observations)[-8:],
            advance_wall_ns_total=self.advance_wall_ns_total,
            advance_wall_ns_max=self.advance_wall_ns_max,
            recording_queue_depth=self.recorder.queue_depth() if self.recorder is not None else 0,
            recording_finalizing=self.recorder.finalizing if self.recorder is not None else False,
            recording_dropped_records=self.recorder.dropped_records if self.recorder is not None else 0,
            recorder_incomplete=self._recorder_failed or (
                self.recorder.incomplete if self.recorder is not None else False
            ),
            pulse_model='effective-scintillation-rc-v1' if self.equipment.detector.enabled else 'electrical-pulser',
            scenario=self._scenario.snapshot() if self._scenario is not None else None,
            application_processed_events=None,
            application_queue_occupancy=None,
            limitations=[
                'Synthetic uncalibrated equipment model (DG645/attenuator/TC 248-like); not calibrated hardware.',
                'Limits and latencies are synthetic, not calibrated device specifications.',
            ],
        )
