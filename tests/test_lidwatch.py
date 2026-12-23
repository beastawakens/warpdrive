"""Tests for linux/lidwatch.py, with fake busctl, systemd-inhibit, systemd-run and warpdrive programs, so they run on a
Mac too. What real logind does with the lock is in DESIGN.md "Linux lid watcher"."""
import importlib.util
import io
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import types
import unittest
from unittest import mock

SCRIPT = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'linux', 'lidwatch.py')
spec = importlib.util.spec_from_file_location('lidwatch', SCRIPT)
lw = importlib.util.module_from_spec(spec)
spec.loader.exec_module(lw)

BUSCTL = '''#!/bin/sh
[ -e "$T/no-logind" ] && exit 1
case "$*" in *ListInhibitors*) cat "$T/locks" ;; *) cat "$T/props" ;; esac
'''
INHIBIT = '''#!/bin/sh
[ -e "$T/refuse" ] && { echo "Failed to inhibit: Access denied" >&2; exit 1; }
while [ "${1#--}" != "$1" ]; do shift; done
touch "$T/locked"; "$@"; rm "$T/locked"
'''
RUN = '''#!/bin/sh
while [ "${1#--}" != "$1" ]; do shift; done
exec "$@"
'''
# Runs until the test writes its exit code.
CLI = '''#!/bin/sh
echo "$*" >> "$T/calls"
while [ ! -e "$T/exit" ]; do sleep 0.02; done
exit "$(cat "$T/exit")"
'''


class LidWatchTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix='wd-lid-')
        self.addCleanup(shutil.rmtree, self.tmp)
        for name, text in (('busctl', BUSCTL), ('systemd-inhibit', INHIBIT), ('systemd-run', RUN), ('cli', CLI)):
            self.put(name, text)
            os.chmod(self.path(name), 0o755)
        self.locks()
        self.now = 1000.0
        self.out = io.StringIO()
        for p in (mock.patch.dict(os.environ, {'T': self.tmp, 'PATH': self.tmp + ':' + os.environ['PATH']}),
                  mock.patch.object(lw, 'WARPDRIVE', self.path('cli')), mock.patch('sys.stdout', self.out),
                  mock.patch.object(lw, 'time', types.SimpleNamespace(monotonic=lambda: self.now))):
            p.start()
            self.addCleanup(p.stop)
        self.w = lw.Watcher()
        self.addCleanup(self.stop)

    def stop(self):
        self.finish(0)
        self.w.lock.release()

    def path(self, name):
        return os.path.join(self.tmp, name)

    def put(self, name, text):
        with open(self.path(name) + '.new', 'w') as f:
            f.write(text)
        os.replace(self.path(name) + '.new', self.path(name))

    def drop(self, name):
        if os.path.exists(self.path(name)):
            os.remove(self.path(name))

    def locks(self, *who):
        rows = [['handle-power-key:handle-lid-switch', w, 'why', 'block', 1000, 1] for w in who]
        self.put('locks', json.dumps({'type': 'a(ssssuu)', 'data': [rows]}) + '\n')

    def tick(self, shut=False, asleep=False, docked=False, power=False, lid='suspend', on_power='', dock='ignore'):
        self.put('props', ''.join(json.dumps({'type': 'x', 'data': v}) + '\n'
                                  for v in (shut, asleep, docked, power, lid, on_power, dock)))
        self.now += lw.POLL
        self.w.tick()

    def finish(self, code):
        """Let the running command end."""
        self.put('exit', str(code))
        if self.w.child:
            self.w.child.wait(timeout=10)

    def calls(self):
        """The lid commands so far. Each writes its line soon after it starts, so wait for the one that runs."""
        n = self.out.getvalue().count('run: ')
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if os.path.exists(self.path('calls')):
                with open(self.path('calls')) as f:
                    got = f.read().splitlines()
                if len(got) == n:
                    return got
            elif not n:
                return []
            time.sleep(0.02)
        self.fail(f'{n} commands did not start')

    def test_a_lid_close_moves_then_lets_go(self):
        self.tick()
        self.assertTrue(self.w.lock.held())
        self.tick(shut=True)
        self.tick(shut=True)
        self.assertEqual(self.calls(), ['lid closed'])
        self.assertTrue(self.w.lock.held(), 'the machine must stay awake during the move')
        self.finish(0)
        self.tick(shut=True)
        self.assertFalse(self.w.lock.held())
        self.tick(shut=True)
        self.assertFalse(self.w.lock.held(), 'taking it again would keep a shut laptop awake')
        self.tick()
        self.assertEqual(self.calls(), ['lid closed', 'lid open'])
        self.assertTrue(self.w.lock.held())

    def test_a_long_move_holds_the_lock_no_longer_than_the_limit(self):
        self.tick()
        self.tick(shut=True)
        self.now += lw.HOLD - 2 * lw.POLL
        self.tick(shut=True)
        self.assertTrue(self.w.lock.held())
        self.tick(shut=True)
        self.assertFalse(self.w.lock.held())
        self.assertIsNone(self.w.child.poll(), 'the move itself is left alone')

    def test_the_hold_matches_the_cli(self):
        with open(os.path.join(os.path.dirname(os.path.dirname(SCRIPT)), 'warpdrive')) as f:
            self.assertIn(f'\nLID_HOLD = {lw.HOLD}\n', f.read())

    def test_one_command_at_a_time_and_the_newest_request_wins(self):
        self.tick()
        for shut in (True, False, True, False):
            self.tick(shut=shut)
        self.assertEqual(self.calls(), ['lid closed'])
        self.finish(0)
        self.tick()
        self.assertEqual(self.calls(), ['lid closed', 'lid open'])

    def test_a_waiting_close_is_dropped_at_the_limit(self):
        self.tick()
        self.tick(shut=True)
        self.tick()  # lid open waits
        self.tick(shut=True)  # and a new close replaces it
        self.now += lw.HOLD
        self.tick(shut=True)
        self.assertFalse(self.w.lock.held())
        self.finish(0)
        self.tick(shut=True)
        self.assertEqual(self.calls(), ['lid closed'], 'the machine is going to sleep')

    def test_docked_says_so_and_an_undock_hands_over(self):
        self.tick(docked=True)
        self.tick(shut=True, docked=True)
        self.assertEqual(self.calls(), ['lid closed --external-display'])
        self.finish(0)
        self.tick(shut=True, docked=True)
        self.assertTrue(self.w.lock.held())
        self.tick(shut=True)
        self.assertEqual(self.calls(), ['lid closed --external-display', 'lid closed'])
        self.w.child.wait(timeout=10)
        self.tick(shut=True)
        self.assertFalse(self.w.lock.held())

    def test_docked_but_set_to_sleep_is_a_plain_close(self):
        self.tick(docked=True, dock='suspend')
        self.tick(shut=True, docked=True, dock='suspend')
        self.assertEqual(self.calls(), ['lid closed'])

    def test_the_action_that_applies(self):
        def action(**p):
            return lw.lid_action(dict(dict.fromkeys(lw.PROPS), HandleLidSwitch='suspend',
                                      HandleLidSwitchDocked='ignore', HandleLidSwitchExternalPower='', **p))
        self.assertEqual(action(), 'suspend')
        self.assertEqual(action(OnExternalPower=True), 'suspend')  # not set: the plain one applies
        self.assertEqual(action(OnExternalPower=True, Docked=True), 'ignore')
        self.assertEqual(lw.lid_action({'Docked': False, 'OnExternalPower': True, 'HandleLidSwitch': 'suspend',
                                        'HandleLidSwitchExternalPower': 'lock'}), 'lock')

    def test_no_lock_where_the_lid_only_locks_the_screen(self):
        self.tick(lid='lock')
        self.assertFalse(self.w.lock.held())
        self.tick(shut=True, lid='lock')
        self.assertEqual(self.calls(), ['lid closed'])
        self.assertFalse(self.w.lock.held())

    def test_a_refused_lock_moves_nothing_and_is_asked_for_again(self):
        self.put('refuse', '')
        self.tick()
        self.assertIn('Access denied', self.out.getvalue())
        self.tick(shut=True)
        self.assertEqual(self.calls(), [])
        self.drop('refuse')
        self.now += lw.REFUSED_WAIT
        self.tick(shut=True)
        self.assertFalse(self.w.lock.held(), 'a lock taken now would keep a shut laptop awake')
        self.tick()
        self.assertTrue(self.w.lock.held())

    def test_nothing_moves_when_a_desktop_handles_the_lid(self):
        self.locks('warpdrive', 'PowerDevil')
        self.tick()
        self.tick(shut=True)
        self.assertTrue(self.w.lock.held(), 'it may let go soon')
        self.now += lw.DESKTOP_WAIT - lw.POLL
        self.tick(shut=True)
        self.assertEqual(self.calls(), [])
        self.assertIn('PowerDevil handles the lid', self.out.getvalue())
        self.assertFalse(self.w.lock.held())

    def test_a_desktop_that_holds_the_lid_for_a_while_after_an_undock(self):
        for shut_first in (False, True):
            with self.subTest(shut_first=shut_first):
                self.drop('calls')
                self.drop('exit')
                self.out.truncate(0)
                self.locks('warpdrive', 'gnome')
                self.w = lw.Watcher()
                self.tick(docked=True)
                if shut_first:
                    self.tick(shut=True, docked=True)
                    self.finish(0)
                    self.tick(shut=True, docked=True)
                    self.drop('exit')
                else:
                    self.tick()
                before = self.calls()
                for _ in range(4):
                    self.tick(shut=True)
                self.assertEqual(self.calls(), before)
                self.assertTrue(self.w.lock.held(), 'the machine must stay awake during the wait')
                self.locks('warpdrive')
                self.tick(shut=True)
                self.assertEqual(self.calls(), before + ['lid closed --waited=8'])
                self.now += lw.HOLD - 8 - 2 * lw.POLL
                self.tick(shut=True)
                self.assertTrue(self.w.lock.held())
                self.tick(shut=True)
                self.assertFalse(self.w.lock.held(), 'the wait counts towards the limit')
                self.stop()

    def test_a_lid_opened_or_docked_during_the_wait_starts_it_afresh(self):
        self.locks('warpdrive', 'gnome')
        self.tick()
        self.tick(shut=True)
        self.tick(shut=True, docked=True)
        self.now += lw.DESKTOP_WAIT
        self.tick(shut=True)
        self.assertTrue(self.w.lock.held())
        self.tick()
        self.assertEqual(self.calls(), ['lid open'])
        self.now += lw.DESKTOP_WAIT
        self.tick(shut=True)
        self.assertTrue(self.w.lock.held())

    def test_check_without_systemd_says_so(self):
        with mock.patch.dict(os.environ, {'PATH': self.tmp}):
            self.assertEqual([row[:2] for row in lw.check()], [[False, 'this machine runs systemd']])

    def test_started_with_the_lid_shut(self):
        self.tick(shut=True)
        self.assertFalse(self.w.lock.held())
        self.assertEqual(self.calls(), [])
        self.tick()
        self.assertEqual(self.calls(), ['lid open'])

    def test_nothing_starts_as_the_machine_goes_to_sleep(self):
        self.tick()
        self.tick(shut=True)
        self.finish(0)
        self.tick(shut=True, asleep=True)
        self.tick(asleep=True)  # opened, but logind has not said it is awake
        self.assertEqual(self.calls(), ['lid closed'])
        self.tick()
        self.assertEqual(self.calls(), ['lid closed', 'lid open'])

    def test_lid_open_tries_again_while_the_remote_is_down(self):
        self.tick()
        self.tick(shut=True)
        self.finish(3)
        self.tick()
        for n in range(lw.RETRIES + 2):
            self.w.child and self.w.child.wait(timeout=10)
            self.tick()
            self.now += lw.RETRY
            self.tick()
        self.assertEqual(self.calls(), ['lid closed'] + ['lid open'] * (1 + lw.RETRIES))

    def test_a_lid_close_ends_the_retries(self):
        self.tick(shut=True)
        self.tick()
        self.finish(3)
        self.tick()
        self.assertIsNotNone(self.w.retry_at)
        self.drop('exit')
        self.tick(shut=True)
        self.now += lw.RETRY
        self.finish(0)
        self.tick(shut=True)
        self.tick(shut=True)
        self.assertEqual(self.calls(), ['lid open', 'lid closed'])

    def test_a_logind_that_stops_answering_frees_the_lock(self):
        self.tick()
        self.put('no-logind', '')
        self.tick()
        self.assertTrue(self.w.lock.held(), 'logind restarts on an update')
        self.now += lw.BLIND
        self.tick()
        self.assertFalse(self.w.lock.held())
        self.drop('no-logind')
        self.tick()
        self.assertTrue(self.w.lock.held())

    def test_a_killed_watcher_drops_the_lock(self):
        self.tick()
        self.w.lock.release()  # leaves the props of an open lid for the real process
        p = subprocess.Popen([sys.executable, SCRIPT], stdout=subprocess.DEVNULL)
        try:
            self.wait_for(lambda: os.path.exists(self.path('locked')))
        finally:
            p.send_signal(signal.SIGKILL)
            p.wait()
        self.wait_for(lambda: not os.path.exists(self.path('locked')))

    def wait_for(self, cond):
        deadline = time.monotonic() + 20
        while not cond():
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.02)

    def test_has_lid(self):
        for name, bits, lid in (('event0', '0', False), ('event1', '20 0', False), ('event2', '21', True)):
            os.makedirs(self.path(f'input/{name}/device/capabilities'))
            self.put(f'input/{name}/device/capabilities/sw', bits + '\n')
            self.assertEqual(lw.has_lid(self.path('input')), lid, bits)


if __name__ == '__main__':
    unittest.main()
