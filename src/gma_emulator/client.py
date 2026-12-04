"""Launch unchanged legacy GMA using a separately running mock DWF service."""

import argparse
from pathlib import Path
import runpy
import sys
from unittest.mock import patch

from .dwf_adapter import connect
from .protocol import default_endpoint


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--endpoint', default=default_endpoint())
    parser.add_argument('--app', type=Path, default=Path('legacy/pulse_height_analyzer_rate_count.py'))
    args = parser.parse_args(argv)
    target = args.app.resolve()
    if not target.is_file(): parser.error(f'Application not found: {target}')
    sys.path.insert(0, str(target.parent))
    import waveforms_ads
    library = None
    def load():
        nonlocal library
        if library is None or library.connection.closed:
            library = connect(args.endpoint)
        return library
    print(f'MOCK DEVICE ONLY: {args.endpoint}; native DWF loading disabled', flush=True)
    original_argv = sys.argv[:]
    try:
        sys.argv = [str(target)]
        with patch.object(waveforms_ads, '_load_dwf', side_effect=load):
            runpy.run_path(str(target), run_name='__main__')
    finally:
        sys.argv = original_argv
        if library is not None: library.close_transport()


if __name__ == '__main__': main()
