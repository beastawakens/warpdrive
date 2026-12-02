"""Run every test in its own process, several at once. Most of the suite's time is spent waiting on git,
rsync and child processes, so it finishes in a fraction of the serial time. JOBS sets how many run at once,
TEST_TIMEOUT the seconds one test may take."""
import os
import subprocess
import sys
import time
import unittest
from concurrent.futures import ThreadPoolExecutor


def flat(suite):
    for x in suite:
        yield from flat(x) if isinstance(x, unittest.TestSuite) else [x]


def run(test):
    if isinstance(test, unittest.loader._FailedTest):  # a module that did not import: show its own error
        r = unittest.TextTestRunner(stream=sys.stdout).run(test)
        return 0 if r.wasSuccessful() else 1, ''
    try:
        p = subprocess.run([sys.executable, '-m', 'unittest', test.id()], cwd=HERE, capture_output=True,
                           text=True, timeout=LIMIT)
        return p.returncode, p.stdout + p.stderr
    except subprocess.TimeoutExpired as e:
        return 1, f'{test.id()} did not finish in {LIMIT} s\n{e.stdout or ""}{e.stderr or ""}'


HERE = os.path.dirname(os.path.abspath(__file__))
LIMIT = int(os.environ.get('TEST_TIMEOUT') or 300)
tests = list(flat(unittest.defaultTestLoader.discover(HERE)))
jobs = int(os.environ.get('JOBS') or os.cpu_count() or 4)
t0, failed = time.time(), 0
with ThreadPoolExecutor(jobs) as ex:
    for code, out in ex.map(run, tests):
        if code:
            failed += 1
            print(out, flush=True)
verdict = f'{failed} FAILED' if failed else 'OK' if tests else 'no tests found'
print(f'Ran {len(tests)} tests in {time.time() - t0:.1f}s, {jobs} at once: {verdict}')
sys.exit(0 if tests and not failed else 1)
