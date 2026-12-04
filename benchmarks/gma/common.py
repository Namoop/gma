"""Shared headless benchmark metadata and raw timing samples."""
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import platform
import statistics
import sys
import time
import numpy as np

ROOT = Path(__file__).resolve().parents[2]


def environment():
    return {'schema_version':1, 'utc':datetime.now(timezone.utc).isoformat(),
            'python':sys.version, 'platform':platform.platform(), 'numpy':np.__version__,
            'module_sha256':{str(p.relative_to(ROOT)):hashlib.sha256(p.read_bytes()).hexdigest()
                             for package in ('gma','gma_emulator')
                             for p in sorted((ROOT/'src'/package).rglob('*.py'))},
            'benchmark_sha256':{p.name:hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted((ROOT/'benchmarks/gma').glob('*.py'))}}


def measure(fn, repeats=11):
    fn()
    samples=[]
    for repetition in range(repeats):
        wall,cpu=time.perf_counter(),time.process_time()
        fn()
        samples.append({'repetition':repetition,'wall_s':time.perf_counter()-wall,
                        'cpu_s':time.process_time()-cpu})
    values=[s['wall_s'] for s in samples]
    return {'samples':samples,'median_wall_s':statistics.median(values),
            'p95_wall_s':float(np.percentile(values,95)),
            'median_cpu_s':statistics.median(s['cpu_s'] for s in samples)}


def save(path, report):
    path=Path(path);path.parent.mkdir(parents=True,exist_ok=True)
    path.write_text(json.dumps(report,indent=2,allow_nan=False)+'\n')
