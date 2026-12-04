"""Control/inspect the independent bench without importing its GUI."""

import argparse
import json
from pathlib import Path
from .protocol import Connection, default_endpoint


def command(endpoint, op='snapshot', **values):
    connection = Connection(endpoint, 'control')
    try:
        reply, _ = connection.request(op, **values)
        if not reply.get('ok'):
            raise RuntimeError(reply.get('error'))
        if op == 'scope_preview':
            return reply['preview']
        if op == 'begin_observation':
            return reply['marker']
        if op == 'end_observation':
            return reply['observation']
        return reply['snapshot']
    finally:
        connection.close()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--endpoint', default=default_endpoint())
    sub = parser.add_subparsers(dest='action', required=True)
    scenario = sub.add_parser('apply', help='Start scenario with explicit experiment reset; invalidates handles')
    scenario.add_argument('file', type=Path)
    sub.add_parser('status')
    sub.add_parser('shutdown')
    sub.add_parser('reset-experiment')
    source = sub.add_parser('source')
    source.add_argument('patch', help='JSON object, e.g. {"rate_hz":100,"wired_channel":0}')
    equip = sub.add_parser('equipment')
    equip.add_argument('patch', help='JSON object, e.g. {"attenuator":{"attenuation_db":10}}')
    present = sub.add_parser('present')
    present.add_argument('value', choices=['on', 'off'])
    obs_start = sub.add_parser('observe-start')
    obs_start.add_argument('--label', default='')
    sub.add_parser('observe-end')
    scope = sub.add_parser('scope')
    scope.add_argument('--tap', choices=['pulser', 'attenuator', 'amp', 'adc_c1', 'adc_c2'])
    scope.add_argument('--window-us', type=float, default=5.0)
    args = parser.parse_args(argv)
    if args.action == 'apply':
        with args.file.open('rb') as handle:
            raw = handle.read(48 * 1024 + 1)
        if len(raw) > 48 * 1024: parser.error('Scenario exceeds 48 KiB')
        result = command(args.endpoint, 'start_scenario', scenario=json.loads(raw))
    elif args.action == 'status':
        result = command(args.endpoint)
    elif args.action == 'shutdown':
        result = command(args.endpoint, 'shutdown')
    elif args.action == 'reset-experiment':
        result = command(args.endpoint, 'reset_experiment')
    elif args.action == 'source':
        result = command(args.endpoint, 'set_source', patch=json.loads(args.patch))
    elif args.action == 'equipment':
        result = command(args.endpoint, 'set_equipment', patch=json.loads(args.patch))
    elif args.action == 'observe-start':
        result = command(args.endpoint, 'begin_observation', label=args.label)
    elif args.action == 'observe-end':
        result = command(args.endpoint, 'end_observation')
    elif args.action == 'scope':
        result = command(args.endpoint, 'scope_preview', tap=args.tap, window_s=args.window_us * 1e-6)
    else:
        result = command(args.endpoint, 'set_present', present=args.value == 'on')
    print(json.dumps(result, indent=2))


if __name__ == '__main__':
    main()
