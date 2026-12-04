"""Versioned, bounded raw-pulser fixtures and experiment-time control schedules."""
from collections import deque
from dataclasses import replace
import hashlib
import json
from .models import Equipment
from .sources import PulseEvent, SourceScheduler

MAX_BYTES = 48 * 1024


def equipment_patch(equipment, patch):
    from .models import patch_equipment
    return patch_equipment(equipment, patch)


class Scenario:
    def __init__(self, data, equipment, seed):
        encoded=json.dumps(data,allow_nan=False,sort_keys=True,separators=(',',':')).encode()
        if len(encoded)>MAX_BYTES:raise ValueError('Scenario exceeds 48 KiB')
        # Own immutable-by-convention input, not the caller's mutable dictionaries.
        data=json.loads(encoded)
        if not isinstance(data,dict) or set(data)-{'version','seed','stage','pulses','actions','initial'}:
            raise ValueError('Unknown scenario fields')
        if type(data.get('version')) is not int or data['version']!=1:raise ValueError('Scenario version must be 1')
        if type(data.get('seed')) is not int or data['seed']!=seed:raise ValueError('Scenario seed must match service seed')
        if data.get('stage')!='pulser_output':raise ValueError('Scenario stage must be pulser_output')
        initial=data.get('initial',{})
        equipment=equipment_patch(equipment,initial)
        actions=data.get('actions',[])
        if not isinstance(actions,list) or len(actions)>128:raise ValueError('At most 128 actions allowed')
        previous=-1
        for action in actions:
            if not isinstance(action,dict) or set(action)-{'at_ns','op','patch','present','label'}:raise ValueError('Unknown action fields')
            at=action.get('at_ns')
            if type(at) is not int or not previous<=at<=10**15:raise ValueError('Action times must be ordered nonnegative integer ns')
            previous=at
            op=action.get('op')
            required={'equipment':{'patch'},'present':{'present'},'marker':{'label'}}.get(op)
            if required is None or set(action)!={'at_ns','op'}|required:raise ValueError('Invalid scenario action')
            if op=='equipment':equipment=equipment_patch(equipment,action['patch'])
            elif op=='present' and type(action['present']) is not bool:raise ValueError('present must be bool')
            elif op=='marker' and (not isinstance(action['label'],str) or len(action['label'])>128):raise ValueError('Invalid marker label')
        pulses=data.get('pulses')
        self.pulses=None
        if pulses is not None:
            if not isinstance(pulses,list) or len(pulses)>256:raise ValueError('At most 256 scripted pulses allowed')
            self.pulses=[];previous=-1
            for index,row in enumerate(pulses):
                if not isinstance(row,dict) or set(row)!={'id','time_ns','amplitude_v','width_ns','rise_ns','fall_ns'}:raise ValueError('Invalid pulse fields')
                if type(row['id']) is not int or row['id']!=index+1:raise ValueError('Pulse IDs must start at 1 and be consecutive')
                at=row['time_ns']
                if type(at) is not int or not previous<=at<=10**15:raise ValueError('Pulse times must be ordered nonnegative integer ns')
                previous=at
                for key in ('width_ns','rise_ns','fall_ns'):
                    if type(row[key]) is not int or not 1<=row[key]<=10**7:raise ValueError('Invalid pulse shape')
                if row['rise_ns']+row['fall_ns']>row['width_ns']:raise ValueError('Pulse edges exceed width')
                amp=row['amplitude_v']
                if type(amp) not in (int,float) or not -100<=amp<=100:raise ValueError('Invalid pulse amplitude')
                self.pulses.append(PulseEvent(index+1,at,amp,row['width_ns'],row['rise_ns'],row['fall_ns']))
        self.data=data;self.sha256=hashlib.sha256(encoded).hexdigest()
        self.initial=initial;self.actions=deque(actions);self.status='running';self.executed=0;self.error=None

    def snapshot(self):
        return {'sha256':self.sha256,'status':self.status,'executed_actions':self.executed,
                'pending_actions':len(self.actions),'scripted_pulses':None if self.pulses is None else len(self.pulses),
                'error':self.error,'stage':'pulser_output'}


class ScriptedScheduler(SourceScheduler):
    """Finite raw pulses override periodic/noise-event arrivals, not ADC noise.

    Pulse amplitudes are specified at pulser output, independent of knob edits;
    downstream attenuation/amplification/routing remain active. No implicit loop.
    """
    def __init__(self,seed,pulser,noise,pulses):
        super().__init__(seed,pulser,noise)
        self.script=tuple(pulses);self.cursor=0;self.stopped=False
    def next_event_time(self):
        return (self.script[self.cursor].time_ns,'signal') if not self.stopped and self.cursor<len(self.script) else (None,None)
    def make_event(self,event_id,when_ns,kind):
        return replace(self.script[self.cursor],id=event_id)
    def advance_signal(self,current_ns):self.cursor+=1
