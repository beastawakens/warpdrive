"""Run every test in its own process, several at once. Most of the suite's time is spent waiting on git,
rsync and child processes, so it finishes in a fraction of the serial time. JOBS sets how many run at once."""
import os
import subprocess
import sys
import time
import unittest
from concurrent.futures import ThreadPoolExecutor


def ids(suite):
    for x in suite:
        yield from ids(x) if isinstance(x, unittest.TestSuite) else [x.id()]


def run(test):
    return subprocess.run([sys.executable, '-m', 'unittest', test], cwd=HERE, capture_output=True, text=True)


HERE = os.path.dirname(os.path.abspath(__file__))
tests = list(ids(unittest.defaultTestLoader.discover(HERE)))
jobs = int(os.environ.get('JOBS') or os.cpu_count() or 4)
t0, failed = time.time(), 0
with ThreadPoolExecutor(jobs) as ex:
    for p in ex.map(run, tests):
        if p.returncode:
            failed += 1
            print(p.stdout + p.stderr, flush=True)
print(f'Ran {len(tests)} tests in {time.time() - t0:.1f}s, {jobs} at once: {f"{failed} FAILED" if failed else "OK"}')
sys.exit(1 if failed else 0)
