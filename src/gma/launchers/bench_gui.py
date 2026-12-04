"""Separate Tk equipment window attached to the launcher's shared service."""

import argparse
import json
import os
from pathlib import Path
import signal
import threading


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--endpoint', required=True)
    parser.add_argument('--ready-file', required=True, type=Path)
    args = parser.parse_args(argv)
    # Qt and Tk each own their own process and main event loop.
    import tkinter as tk
    from gma_emulator.gui.app import BenchApp
    stopping = threading.Event()
    for number in (signal.SIGTERM, signal.SIGINT):
        signal.signal(number, lambda *_: stopping.set())
    root = tk.Tk()
    bench = BenchApp(root, args.endpoint, managed_proc=None)
    root.protocol('WM_DELETE_WINDOW', bench.close_gui_only)
    announced = False

    def poll():
        nonlocal announced
        if stopping.is_set():
            bench.close_gui_only()
            return
        if not announced and bench.last_snapshot is not None:
            args.ready_file.write_text(json.dumps({'pid': os.getpid(), 'endpoint': args.endpoint,
                'experiment_id': bench.last_snapshot['experiment_id']}))
            announced = True
        if not bench._destroyed:
            root.after(75, poll)
    root.after(75, poll)
    try:
        root.mainloop()
    finally:
        bench.stopping.set()
        bench.worker.join(timeout=2.5)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
