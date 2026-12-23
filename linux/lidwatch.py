#!/usr/bin/env python3
"""Watches the lid on a Linux laptop and runs "warpdrive lid closed" and "warpdrive lid open".

DESIGN.md "Linux lid watcher" is the spec. warpdrive.service runs this. It keeps logind from acting on the lid until
the sessions have moved, then lets go, so logind does what the user set. It never puts the machine to sleep itself.
"--check" prints what doctor reports: [[good, what, fix], ...].
"""
import glob
import json
import os
import select
import shutil
import socket
import subprocess
import sys
import time

POLL = 2  # seconds between looks at the lid; older versions of logind do not signal a change of LidClosed
HOLD = 28  # seconds the lid lock outlasts a lid close at most: keep equal to LID_HOLD in warpdrive
BLIND = 10  # seconds logind may fail to answer (it restarts on an update) before we let go of the lock
REFUSED_WAIT = 30  # seconds before asking again for a lock logind refused
DESKTOP_WAIT = 10  # seconds a desktop may hold the lid too before we leave it to it: GNOME does for 8 s after an undock
RETRY, RETRIES = 60, 15  # lid open exits 3 while the remote cannot be reached
WARPDRIVE = os.path.expanduser('~/.local/bin/warpdrive')
MANAGER = ['org.freedesktop.login1', '/org/freedesktop/login1', 'org.freedesktop.login1.Manager']
PROPS = ['LidClosed', 'PreparingForSleep', 'Docked', 'OnExternalPower', 'HandleLidSwitch',
         'HandleLidSwitchExternalPower', 'HandleLidSwitchDocked']


def log(msg):
    print(msg, flush=True)  # the journal adds the time


def busctl(verb, *args):
    """The "data" of each line busctl answers with, or None."""
    try:
        p = subprocess.run(['busctl', '--json=short', verb, *MANAGER, *args], stdin=subprocess.DEVNULL,
                           capture_output=True, text=True, timeout=5)
        return [json.loads(line)['data'] for line in p.stdout.splitlines()] if p.returncode == 0 else None
    except (OSError, ValueError, KeyError, subprocess.TimeoutExpired):
        return None


def properties():
    vals = busctl('get-property', *PROPS)
    return dict(zip(PROPS, vals)) if vals and len(vals) == len(PROPS) else None


def lid_action(p):
    """What logind does with a shut lid now, picked in its own order."""
    if p['Docked']:  # logind counts an external display as docked
        return p['HandleLidSwitchDocked']
    return p['OnExternalPower'] and p['HandleLidSwitchExternalPower'] or p['HandleLidSwitch']


def lid_locks():
    """[(who, uid)] of everything that keeps logind from acting on the lid; None when logind does not answer."""
    rows = busctl('call', 'ListInhibitors')
    return None if rows is None else [(who, uid) for what, who, why, mode, uid, pid in rows[0][0]
                                      if 'handle-lid-switch' in what.split(':') and mode == 'block']


class LidLock:
    """logind's lock on the lid switch, held by a child that ends with our end of its stdin: a crash drops it."""
    child = None
    refused_at = None

    def held(self):
        return self.child is not None and self.child.poll() is None

    def take(self):
        if self.held() or self.refused_at and time.monotonic() - self.refused_at < REFUSED_WAIT:
            return
        self.release()
        try:
            self.child = subprocess.Popen(
                ['systemd-inhibit', '--what=handle-lid-switch', '--who=warpdrive', '--why=Moves agent sessions first',
                 '--mode=block', 'sh', '-c', 'echo held; exec cat >/dev/null'],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
            ready = select.select([self.child.stdout], [], [], 10)[0]
            said = self.child.stdout.readline().strip() if ready else 'no answer in 10 s'
        except OSError as e:
            said = str(e)
        if said == 'held':
            log('holding the lid lock')
            self.refused_at = None
            return
        if not self.refused_at:
            log(f'cannot hold the lid lock, so closing the lid moves nothing: {said}. systemd gives it only to '
                'someone logged in at the laptop itself, not over ssh. Trying again until it works')
        self.refused_at = time.monotonic()
        self.release()

    def release(self):
        if not self.child:
            return
        if self.held() and not self.refused_at:
            log('letting go of the lid lock')
        self.child.stdin.close()
        try:
            self.child.wait(timeout=3)
        except subprocess.TimeoutExpired:
            self.child.kill()
            self.child.wait()
        self.child.stdout.close()
        self.child = None


class Watcher:
    def __init__(self):
        self.lock = LidLock()
        self.seen, self.last = time.monotonic(), None  # logind's last answer
        self.shut = None
        self.handed = False  # we are done with this lid close, so the lock stays free until the lid opens
        self.since = None  # when logind would first have put the machine to sleep for this lid close
        self.deadline = 0
        self.child = self.action = None  # never two lid commands at once; a newer request replaces a waiting one
        self.pending = None
        self.retry_at, self.retries = None, 0

    def tick(self):
        now, p = time.monotonic(), properties()
        if p:
            self.seen, self.last = now, p
        elif self.last and now - self.seen < BLIND:
            p = self.last
        else:
            self.lock.release()
            return
        shut, asleep, action = p['LidClosed'], p['PreparingForSleep'], lid_action(p)
        sleeps = action not in ('ignore', 'lock')
        if not (shut and sleeps):
            self.since = None
        if self.shut is None:
            # Started with the lid shut, after a crash say: logind may be putting the machine to sleep right now.
            self.handed = shut and sleeps
        elif not shut and not asleep and self.shut:
            log('lid open')
            self.handed = False
            self.retry_at, self.retries = None, 0
            self.pending = ['open']
        elif shut and not asleep and not self.handed and (sleeps or not self.shut):
            self.close(now, p['Docked'], sleeps)
        if self.shut is None or not asleep:
            self.shut = shut
        self.pump(now, asleep)
        if self.handed:
            if now >= self.deadline or not self.child and not self.pending:
                self.pending = None
                self.lock.release()  # logind looks at the lid again now, and does what the user set
        elif not asleep:
            # "lock" acts only at the moment the lid shuts, not when we let go. Nothing sleeps then, so stay out of it.
            if shut or action != 'lock':
                self.lock.take()
            else:
                self.lock.release()

    def close(self, now, docked, sleeps):
        self.retry_at = None
        if docked and not sleeps:
            log('lid closed, docked or with an external display')
            self.pending = ['closed', '--external-display']  # handed stays False: an undock may still sleep
            return
        if sleeps:
            self.since = self.since or now
        others = [who for who, _ in lid_locks() or [] if who != 'warpdrive']
        if sleeps and others and self.lock.held() and now - self.since < DESKTOP_WAIT:
            self.pending = None
            return  # handed stays False, so the next tick looks again
        if sleeps and (others or not self.lock.held()):
            # The machine is going to sleep already, and a move cut off half way is worse than none.
            log('lid closed, but nothing moves: ' + (f'{", ".join(others)} handles the lid' if others else
                                                    'warpdrive does not hold the lid lock'))
            self.handed, self.deadline, self.pending = True, now, None
            return
        log('lid closed')
        self.handed, self.deadline, self.pending = True, (self.since or now) + HOLD, ['closed']

    def pump(self, now, asleep):
        if self.child:
            rc = self.child.poll()
            if rc is None:
                return
            log(f'warpdrive lid {self.action} ended with exit code {rc}')
            if self.action == 'open' and rc == 3 and self.retries < RETRIES and not self.shut:
                self.retries += 1
                self.retry_at = now + RETRY
                log(f'remote not reachable: trying again in {RETRY} s ({self.retries} of {RETRIES})')
            self.child = None
        if asleep:
            return  # a command started now would hang half way until the machine wakes
        if self.retry_at and now >= self.retry_at and not self.pending:
            self.retry_at, self.pending = None, ['open']
        if self.pending:
            args, self.pending = self.pending, None
            self.action = args[0]
            if self.action == 'closed' and self.since and now > self.since:
                args.append(f'--waited={now - self.since:.0f}')  # the move has that much less time
            log('run: warpdrive lid ' + ' '.join(args))
            # In a unit of its own it gets the session's environment as it is now, with an ssh agent that started
            # after us, and a restart of this service does not cut a move short.
            self.child = subprocess.Popen(['systemd-run', '--user', '--quiet', '--collect', '--wait', '--pipe',
                                           '--property=KillMode=process', WARPDRIVE, 'lid', *args],
                                          stdin=subprocess.DEVNULL)


def alive():
    """Tell systemd we still run: it restarts a watcher that hangs, which drops the lock (WatchdogSec)."""
    addr = os.environ.get('NOTIFY_SOCKET')
    if addr:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as s:
            s.sendto(b'WATCHDOG=1', '\0' + addr[1:] if addr[0] == '@' else addr)


def has_lid(sys_input='/sys/class/input'):
    for path in glob.glob(sys_input + '/event*/device/capabilities/sw'):
        with open(path) as f:
            if int(f.read().split()[-1], 16) & 1:  # SW_LID is switch 0
                return True
    return False


def check():
    if not shutil.which('systemctl'):
        return [[False, 'this machine runs systemd', 'the lid watcher needs it; use warpdrive go and warpdrive back']]
    rows = [[has_lid(), 'this machine has a lid switch', 'without one, use warpdrive go and warpdrive back']]
    running = subprocess.run(['systemctl', '--user', 'is-active', '--quiet', 'warpdrive.service']).returncode == 0
    rows.append([running, 'lid watcher running', 'systemctl --user enable --now warpdrive.service, or see why not: '
                                                 'journalctl --user -u warpdrive'])
    p, locks = properties(), lid_locks()
    if p is None or locks is None:
        return rows + [[False, 'logind answers', 'the lid watcher needs systemd-logind and busctl']]
    if running and not p['LidClosed'] and lid_action(p) != 'lock':
        rows.append([('warpdrive', os.getuid()) in locks, 'lid watcher holds the lid lock',
                     'log in at the laptop itself, not only over ssh; then: journalctl --user -u warpdrive'])
    others = [who for who, _ in locks if who != 'warpdrive']
    if others and not p['Docked']:
        rows.append([False, f'closing the lid moves sessions ({", ".join(others)} handles the lid here)',
                     'run warpdrive go before you close the lid'])
    return rows


def main():
    if sys.argv[1:] == ['--check']:
        print(json.dumps(check()))
        return
    log('watching the lid')
    w = Watcher()
    while True:
        w.tick()
        alive()
        try:
            w.child.wait(timeout=POLL) if w.child else time.sleep(POLL)
        except subprocess.TimeoutExpired:
            pass


if __name__ == '__main__':
    main()
