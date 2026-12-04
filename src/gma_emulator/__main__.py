"""Entry point for `mock_device` (GUI or --headless simulation service)."""

import argparse
import sys

from .models import PRESET_NAMES
from .protocol import default_endpoint


def main(argv=None):
    parser = argparse.ArgumentParser(prog='mock_device', description=__doc__)
    parser.add_argument('--headless', action='store_true', help='Run headless simulation service without Tk/Matplotlib')
    parser.add_argument('--endpoint', default=default_endpoint())
    parser.add_argument('--preset', choices=list(PRESET_NAMES), default='pulser-fixture')
    parser.add_argument('--seed', type=int, default=42)
    parser.add_argument('--record', help='Experiment output bundle directory')
    args, remaining = parser.parse_known_args(argv)

    if args.headless:
        from .server import main as server_main
        forwarded = ['--endpoint', args.endpoint, '--preset', args.preset, '--seed', str(args.seed)]
        if args.record:
            forwarded.extend(['--record', args.record])
        forwarded.extend(remaining)
        return server_main(forwarded)

    from .gui.app import main as gui_main
    forwarded = ['--endpoint', args.endpoint, '--preset', args.preset, '--seed', str(args.seed)]
    if args.record:
        forwarded.extend(['--record', args.record])
    forwarded.extend(remaining)
    return gui_main(forwarded)


if __name__ == '__main__':
    sys.exit(main())
