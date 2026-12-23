"""Tests for ./warpdrive. No network: the remote is a temp dir ("local remote" mode)."""
import argparse
import base64
import contextlib
import datetime
import fcntl
import functools
import glob
import hashlib
import http.server
import importlib.machinery
import collections
import io
import importlib.util
import itertools
import json
import os
import select
import signal
import shlex
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import types
import threading
import time
import _thread
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.path.join(ROOT, 'warpdrive')


def load():
    loader = importlib.machinery.SourceFileLoader('warpdrive', SCRIPT)
    spec = importlib.util.spec_from_loader('warpdrive', loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


wd = load()
SID = '11111111-2222-3333-4444-555555555555'
CODEX_ID = '01a21299-db9c-7450-b56d-08a329065b26'


def sh(cwd, *args):
    return subprocess.run(args, cwd=cwd, check=True, capture_output=True, text=True).stdout


def g(repo, *args):
    return sh(repo, 'git', *args)


def write(path, data, mode=None):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, 'wb' if isinstance(data, bytes) else 'w') as f:
        f.write(data)
    if mode is not None:
        os.chmod(path, mode)


def read(path):
    with open(path, 'rb') as f:
        return f.read()


def repo_state(repo):
    """Everything git shows about a repo: HEAD, branch, status, staged and unstaged diffs, file bytes and modes."""
    files = {}
    for rel in g(repo, 'ls-files', '-z', '-co', '--exclude-standard').split('\0'):
        if not rel:
            continue
        p = os.path.join(repo, rel)
        if os.path.islink(p):
            files[rel] = ('link', os.readlink(p))
        elif os.path.exists(p):
            files[rel] = (read(p), bool(os.stat(p).st_mode & 0o111))
        else:
            files[rel] = None
    head = subprocess.run(['git', '-C', repo, 'rev-parse', '-q', '--verify', 'HEAD'], capture_output=True, text=True)
    branch = subprocess.run(['git', '-C', repo, 'symbolic-ref', '-q', 'HEAD'], capture_output=True, text=True)
    return {'head': head.stdout.strip(), 'branch': branch.stdout.strip(), 'files': files,
            'status': g(repo, 'status', '--porcelain=v1', '-z', '--untracked-files=all'),
            'staged': g(repo, 'diff', '--cached', '--binary'), 'unstaged': g(repo, 'diff', '--binary')}


def fingerprint(repo):
    """Bytes and mtimes of every file outside .git, plus the index, HEAD and refs (not refs/warpdrive)."""
    out = {}
    for d, dirs, files in os.walk(repo):
        dirs[:] = [x for x in dirs if x != '.git']
        for f in files:
            p = os.path.join(d, f)
            st = os.lstat(p)
            out[os.path.relpath(p, repo)] = (st.st_mtime_ns, st.st_mode,
                                             os.readlink(p) if os.path.islink(p) else read(p))
    idx = g(repo, 'rev-parse', '--git-path', 'index').strip()
    idx = os.path.join(repo, idx)
    out['<index>'] = read(idx) if os.path.exists(idx) else None
    out['<head>'] = g(repo, 'symbolic-ref', '-q', 'HEAD') if subprocess.run(
        ['git', '-C', repo, 'symbolic-ref', '-q', 'HEAD'], capture_output=True).returncode == 0 else \
        g(repo, 'rev-parse', 'HEAD')
    out['<refs>'] = [r for r in g(repo, 'for-each-ref', '--format=%(refname) %(objectname)').splitlines()
                     if not r.startswith(('refs/warpdrive/', 'refs/heads/warpdrive/'))]
    return out


class FakeHc(wd.HerdrHarness):
    """Stands in for hc: terminals are dicts; launched agents come up idle unless start_state says otherwise.
    Only hc run goes through the real HerdrHarness, which builds its argv."""

    def __init__(self):
        super().__init__()
        self.terms, self.calls, self.n = {}, [], 100
        self.lock = threading.Lock()  # go starts agents from several threads
        self.start_state = 'live'
        self.start_status = 'idle'  # status.state a launched agent shows
        self.on_attach = None
        self.machine_state = {}  # hc machine ls; a machine not in it is unknown, so go asks ssh

    def machines(self, timeout=None):
        self.calls.append(('machines',))
        return [{'name': n, 'state': s} for n, s in self.machine_state.items()]

    def add(self, addr, **kw):
        self.terms[addr] = dict({'address': addr, 'state': 'live', 'keep': True, 'status': None,
                                 'pid': 1, 'name': None}, **kw)

    def get(self, t):
        self.calls.append(('get', t))
        x = self.terms.get(t)
        x = json.loads(json.dumps(x)) if x else None
        if x and (x.get('foreground') or {}).get('pid') and not wd.pid_alive(x['foreground']['pid']):
            x['foreground'] = None  # the program ended: the shell is back in front
        return x

    def ls(self):
        return [{'address': a, 'agent': (x.get('status') or {}).get('app'), 'name': x.get('name'),
                 'status': (x.get('status') or {}).get('state'), 'where': x.get('where'), 'cwd': x.get('cwd')}
                for a, x in self.terms.items() if x['state'] == 'live']

    def call(self, sub, *args, timeout=30):
        assert sub == 'run', sub
        args = list(args)
        self.calls.append(('run', args))
        m = args[args.index('--on') + 1] if '--on' in args else None
        name = args[args.index('--name') + 1] if '--name' in args else None
        with self.lock:
            self.n += 1
            addr = f't{self.n}'
        full = f'{m}/{addr}' if m else addr
        labels = dict(args[i + 1].split('=', 1) for i, a in enumerate(args) if a == '--label')
        agent = name and name.startswith('wd-') and not name.startswith('wd-deps')
        app = 'codex' if '--agent codex' in args[-1] else 'claude-code'
        self.add(full, name=name, state=self.start_state, argv=args[-1], keep='--keep' in args, labels=labels,
                 status={'app': app, 'state': self.start_status} if agent else None)
        return {'address': addr}

    def interrupt(self, t):
        self.calls.append(('interrupt', t))

    def kill(self, t):
        self.calls.append(('kill', t))
        self.terms[t]['state'] = 'finished'

    def keep(self, t, on=True):
        self.calls.append(('keep', t, on))
        if self.terms[t]['state'] != 'live':  # as real hc does
            raise wd.HcError('only live terminals can be kept')

    def send(self, t, text):
        self.calls.append(('send', t, text))

    def rm(self, t):
        self.calls.append(('rm', t))
        self.terms.pop(t, None)

    def read(self, t):
        self.calls.append(('read', t))
        if t not in self.terms:
            raise wd.HcError(f'hc read {t}: no terminal')
        return self.terms[t].get('screen') or f'screen of {t}\n\n'

    def label(self, t, labels):
        self.calls.append(('label', t, labels))
        self.terms[t].setdefault('labels', {}).update(labels)

    def attach(self, t, keep_status=True):
        self.calls.append(('attach', t))
        self.attach_keep_status = keep_status
        if self.on_attach:
            self.on_attach(t)
        return 0


class Base(unittest.TestCase):
    extra_config = {}

    def setUp(self):
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix='wdtest-'))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.lhome = os.path.join(self.tmp, 'local')
        self.rhome = os.path.join(self.tmp, 'remote')
        self.work = os.path.join(self.lhome, 'work')
        self.mirror = os.path.join(self.rhome, 'mirror')
        for d in (self.work, self.mirror):
            os.makedirs(d)
        env = {'HOME': self.lhome, 'GIT_CONFIG_GLOBAL': '/dev/null', 'GIT_CONFIG_NOSYSTEM': '1',
               'GIT_AUTHOR_NAME': 'Test', 'GIT_AUTHOR_EMAIL': 'test@example.com',
               'GIT_COMMITTER_NAME': 'Test', 'GIT_COMMITTER_EMAIL': 'test@example.com'}
        p = mock.patch.dict(os.environ, env)
        p.start()
        self.addCleanup(p.stop)
        p = mock.patch.object(wd, 'HOLD_START_WAIT', 0)  # no hold ever starts here: waiting for one only costs time
        p.start()
        self.addCleanup(p.stop)
        p = mock.patch.object(wd, 'RSYNC_RETRY_WAIT', 0)
        p.start()
        self.addCleanup(p.stop)
        cfg = {'remote': {'name': 'spark', 'ssh': 'local', 'hc_machine': 'spark', 'local_home': self.rhome},
               'path_map': [[self.work, self.mirror]],
               'accounts': [{'name': 'default', 'local_dir': '~/.claude', 'local_json': '~/.claude.json'},
                            {'name': 'personal', 'local_dir': '~/.claude-personal',
                             'local_json': '~/.claude-personal/.claude.json'}],
               'notify': False, 'install_deps': False, 'max_ignored_file_mb': 1}
        cfg.update(self.extra_config)
        write(os.path.join(self.lhome, '.config/warpdrive/config.json'), json.dumps(cfg))
        self.cfg = wd.load_config()
        self.remote = wd.Remote(self.cfg)
        self.hc = FakeHc()
        # A fake Herdr app that records what it was asked; never the real one, which would rename real spaces.
        self.herdr_log = os.path.join(self.tmp, 'herdr-app.log')
        write(os.path.join(self.tmp, 'herdr-app'), f'#!/bin/sh\necho "$@" >> {self.herdr_log}\n', 0o755)
        p = mock.patch.object(wd, 'HERDR_APP', os.path.join(self.tmp, 'herdr-app'))
        p.start()
        self.addCleanup(p.stop)
        self.quiet = mock.patch('sys.stdout', new_callable=io.StringIO)
        self.quiet.start()
        self.addCleanup(self.quiet.stop)

    def make_repo(self, name='proj'):
        repo = os.path.join(self.work, name)
        os.makedirs(repo)
        g(repo, 'init', '-q', '-b', 'main')
        write(os.path.join(repo, 'a.txt'), 'one\n')
        write(os.path.join(repo, 'b.txt'), 'two\n')
        write(os.path.join(repo, 'bin.dat'), bytes(range(256)))
        write(os.path.join(repo, 'run.sh'), '#!/bin/sh\necho hi\n', 0o755)
        write(os.path.join(repo, '.gitignore'), 'node_modules/\n.env\n*.log\nbig.bin\n')
        g(repo, 'add', '-A')
        g(repo, 'commit', '-q', '-m', 'init')
        return repo

    def mirror_of(self, path):
        return wd.map_path(path, self.cfg['path_map'])

    def agent_process(self):
        p = subprocess.Popen(['sleep', '300'])
        self.addCleanup(lambda: (p.kill(), p.wait()))
        return p

    SID2 = '22222222-2222-3333-4444-555555555555'
    SID3 = '33333333-2222-3333-4444-555555555555'

    def claude_session(self, cwd, account_dir='.claude', working=True, extra_lines=(), sid=SID, term='t1'):
        agent = self.agent_process()
        ldir = os.path.join(self.lhome, account_dir)
        write(os.path.join(ldir, 'sessions', f'{agent.pid}.json'), json.dumps(
            {'pid': agent.pid, 'sessionId': sid, 'cwd': cwd, 'procStart': wd.pid_started(agent.pid)}))
        lines = [{'type': 'user', 'cwd': cwd, 'sessionId': sid, 'message': {'content': 'hi'}}] + list(extra_lines)
        sfile = os.path.join(ldir, 'projects', wd.slug(cwd), f'{sid}.jsonl')
        write(sfile, ''.join(json.dumps(x) + '\n' for x in lines))
        write(os.path.join(ldir, 'projects', wd.slug(cwd), 'memory', 'MEMORY.md'), 'remember\n')
        write(os.path.join(ldir, 'file-history', sid, 'v1'), 'history\n')
        self.hc.add(term, pid=999999, foreground={'pid': agent.pid, 'cwd': cwd}, cwd=cwd,
                    status={'app': 'claude-code', 'state': 'working' if working else 'idle'})
        return agent, sfile

    def live_agents(self, sid):
        return [a for a, x in self.hc.terms.items() if (x.get('labels') or {}).get('warpdrive') == sid
                and x['state'] == 'live']

    def two_remotes(self):
        """A second local remote, mini, with its own mirror: code that still reads the first remote
        through a view puts files in the wrong mirror."""
        self.rhome2 = os.path.join(self.tmp, 'remote2')
        self.mirror2 = os.path.join(self.rhome2, 'mirror')
        os.makedirs(self.mirror2)
        p = wd.config_path()
        cfg = json.loads(read(p))
        cfg['remotes'] = [cfg.pop('remote'),
                          {'name': 'mini', 'ssh': 'local', 'hc_machine': 'mini', 'local_home': self.rhome2,
                           'path_map': [[self.work, self.mirror2]]}]
        write(p, json.dumps(cfg))
        self.cfg = wd.load_config()
        self.remote = wd.Remote(self.cfg)


# ---------------------------------------------------------------- paths


class StatusFilterTests(unittest.TestCase):
    REPORT = b'\x1b]7501;state=working\x07'

    def feed(self, chunks):
        out, carry = b'', b''
        for c in chunks:
            o, carry = wd.strip_status(carry + c)
            out += o
        return out + carry

    def test_reports_go_with_either_terminator(self):
        for end in (b'\x07', b'\x1b\\'):
            self.assertEqual(self.feed([b'a\x1b]7501;state=working:msg=x' + end + b'b']), b'ab')

    def test_a_report_cut_at_any_position_still_goes(self):
        data = b'one' + self.REPORT + b'two\x1b]7501;state=idle\x1b\\three'
        for i in range(len(data) + 1):
            self.assertEqual(self.feed([data[:i], data[i:]]), b'onetwothree', i)
        self.assertEqual(self.feed([bytes([b]) for b in data]), b'onetwothree')

    def test_other_sequences_and_text_stay(self):
        keep = b'plain \x1b[1;31mred\x1b[0m \x1b]0;title\x07 \x1b]7500;x\x07 \x1b]7502;y\x1b\\ end'
        self.assertEqual(self.feed([keep]), keep)
        self.assertEqual(wd.strip_status(b'abc'), (b'abc', b''))
        for i in range(len(keep) + 1):
            self.assertEqual(self.feed([keep[:i], keep[i:]]), keep, i)

    def test_a_cut_start_waits_in_the_carry(self):
        self.assertEqual(wd.strip_status(b'a\x1b]75'), (b'a', b'\x1b]75'))
        self.assertEqual(wd.strip_status(b'a\x1b]7501;state=wor'), (b'a', b'\x1b]7501;state=wor'))

    def test_a_long_unended_report_is_let_through(self):
        junk = b'\x1b]7501;' + b'x' * 2000
        out, carry = wd.strip_status(b'a' + junk)
        self.assertEqual((out, carry), (b'a' + junk, b''))


class RunWithoutStatusTests(unittest.TestCase):
    def proxy(self, argv, during=None):
        """Output of run_without_status(argv) as seen on the outer terminal, and its exit code."""
        import pty
        pid, master = pty.fork()
        if pid == 0:
            code = 99
            try:
                code = wd.run_without_status(argv)
            finally:
                os._exit(code)
        out = b''
        if during:
            out += during(master)
        while True:
            try:
                data = os.read(master, 4096)
            except OSError:
                break
            if not data:
                break
            out += data
        _, status = os.waitpid(pid, 0)
        return out, os.waitstatus_to_exitcode(status)

    def test_a_report_ended_late_still_goes(self):
        out, code = self.proxy(['sh', '-c', r"printf '\033]7501;state=working'; sleep 0.4; printf '\007ok'"])
        self.assertEqual((out, code), (b'ok', 0))

    def test_keys_do_not_hold_back_a_lone_escape(self):
        def type_keys(master):
            time.sleep(0.1)  # let the proxy go raw
            seen, end = b'', time.monotonic() + 0.5
            while time.monotonic() < end and b'\x1b' not in seen:
                os.write(master, b'k')
                if select.select([master], [], [], 0.02)[0]:
                    seen += os.read(master, 4096)
            self.seen = seen
            return seen
        self.proxy(['sh', '-c', r"stty -echo; sleep 0.2; printf '\033'; sleep 1"], during=type_keys)
        self.assertIn(b'\x1b', self.seen)  # before the keys stopped

    def test_a_missing_program_says_so(self):
        out, code = self.proxy(['warpdrive-no-such-program'])
        self.assertEqual(code, 127)
        self.assertIn(b'warpdrive: cannot run warpdrive-no-such-program', out)

    def test_a_key_after_the_child_closes_its_end_ends_cleanly(self):
        import pty
        pid, master = pty.fork()
        if pid == 0:
            code = 99
            real, calls = wd.select.select, []

            def late(w, *a):  # the key comes in after the child has gone, before the loop looks at the child
                if calls:
                    return real(w, *a)
                calls.append(1)
                time.sleep(0.5)
                return [0], [], []
            wd.select.select = late
            try:
                code = wd.run_without_status(['true'])
            finally:
                os._exit(code)
        time.sleep(0.2)
        os.write(master, b'x')
        _, status = os.waitpid(pid, 0)
        self.assertEqual(os.waitstatus_to_exitcode(status), 0)


class PathTests(unittest.TestCase):
    def test_account_prefs(self):
        j = {'codeModeCaveatsAcceptedV1': True, 'hasCompletedOnboarding': True, 'autoModeEnvSetup': 'x',
             'numStartups': 9, 'userID': 'u', 'cachedFeatureFlags': {}, 'hasSeenTasksHint': True, 'oauthAccount': {}}
        self.assertEqual(wd.account_prefs(j), {'codeModeCaveatsAcceptedV1': True, 'hasCompletedOnboarding': True,
                                               'autoModeEnvSetup': 'x', 'hasSeenTasksHint': True})

    def test_pid_started_ignores_locale(self):
        with mock.patch.dict(os.environ, {'LANG': 'en_GB.UTF-8', 'LC_ALL': 'en_GB.UTF-8', 'LC_TIME': 'en_GB.UTF-8'}):
            out = wd.pid_started(os.getpid())
        self.assertRegex(out, r'^[A-Z][a-z]{2} [A-Z][a-z]{2} +\d+ \d\d:\d\d:\d\d \d{4}$')

    def test_split_links(self):
        with tempfile.TemporaryDirectory() as d:
            d = os.path.realpath(d)
            cfgdir, outside = os.path.join(d, 'cfg'), os.path.join(d, 'repo', 'skill')
            write(os.path.join(cfgdir, 'CLAUDE.md'), 'x')
            write(os.path.join(outside, 'SKILL.md'), 'y')
            os.makedirs(os.path.join(cfgdir, 'skills'))
            os.symlink(outside, os.path.join(cfgdir, 'skills', 'out'))
            os.symlink(os.path.join(d, 'gone'), os.path.join(cfgdir, 'skills', 'dangling'))
            os.symlink(os.path.join(cfgdir, 'CLAUDE.md'), os.path.join(cfgdir, 'skills', 'inside'))
            rels = ['CLAUDE.md', 'skills/out', 'skills/dangling', 'skills/inside']
            with mock.patch.object(wd, 'say'):
                as_is, followed = wd.split_links(cfgdir, rels, [cfgdir], [])
            self.assertEqual(as_is, ['CLAUDE.md', 'skills/inside'])
            self.assertEqual(followed, ['skills/out/SKILL.md'])

    def test_slug(self):
        self.assertEqual(wd.slug('/Users/ed/.claude/handoffs/x'), '-Users-ed--claude-handoffs-x')

    def test_map_path_first_match_wins_and_reverse(self):
        pm = [['/Users/ed/src', '/srv/src'], ['/Users/ed', '/home/me/wd']]
        self.assertEqual(wd.map_path('/Users/ed/src/a', pm), '/srv/src/a')
        self.assertEqual(wd.map_path('/Users/ed/notes', pm), '/home/me/wd/notes')
        self.assertEqual(wd.map_path('/Users/ed', pm), '/home/me/wd')
        self.assertIsNone(wd.map_path('/Users/edward/x', pm))
        self.assertEqual(wd.map_path('/home/me/wd/x', pm, reverse=True), '/Users/ed/x')

    def test_map_text(self):
        pm = [['/Users/ed', '/home/me/wd']]
        text = '{"cwd":"/Users/ed/src/x","other":"/Users/edward/y","home":"/Users/ed"}'
        out = wd.map_text(text, pm)
        self.assertEqual(out, '{"cwd":"/home/me/wd/src/x","other":"/Users/edward/y","home":"/home/me/wd"}')
        self.assertEqual(wd.map_text(out, pm, reverse=True), text)
        self.assertEqual(wd.map_text(text, [['/Users/ed', '/Users/ed']]), text)

    def test_map_slug(self):
        pm = [['/Users/ed', '/home/me/wd']]
        self.assertEqual(wd.map_slug('-Users-ed-src-x', pm), '-home-me-wd-src-x')
        self.assertIsNone(wd.map_slug('-Users-edward-x', pm))
        self.assertEqual(wd.map_slug('-home-me-wd-src-x', pm, reverse=True), '-Users-ed-src-x')

    def test_https_url(self):
        self.assertEqual(wd.https_url('git@github.com:o/r.git'), 'https://github.com/o/r.git')
        self.assertEqual(wd.https_url('https://github.com/o/r'), 'https://github.com/o/r')
        self.assertEqual(wd.https_url('/srv/repo.git'), '/srv/repo.git')

    def test_extract_paths(self):
        with tempfile.TemporaryDirectory() as td:
            f = os.path.join(td, 's.jsonl')
            lines = [
                {'type': 'assistant', 'message': {'content': [
                    {'type': 'tool_use', 'input': {'file_path': '/w/a/x.py'}},
                    {'type': 'tool_use', 'input': {'command': 'cd /w/b && make; cd "/w/c d"'}},
                    {'type': 'tool_use', 'input': {'notebook_path': '/elsewhere/n.ipynb'}}]}},
                {'type': 'response_item', 'payload': {'type': 'function_call',
                                                      'arguments': json.dumps({'workdir': '/w/e', 'cmd': ['bash', '-lc', 'cd /w/f']})}},
                'not json /w/zzz',
            ]
            write(f, '\n'.join(x if isinstance(x, str) else json.dumps(x) for x in lines) + '\n')
            self.assertEqual(sorted(wd.extract_paths(f, ['/w'])), ['/w/a/x.py', '/w/b', '/w/e', '/w/f'])


# ---------------------------------------------------------------- snapshot and checkout


def case_modified(repo):
    write(os.path.join(repo, 'a.txt'), 'one changed\n')


def case_staged(repo):
    write(os.path.join(repo, 'b.txt'), 'staged\n')
    g(repo, 'add', 'b.txt')
    write(os.path.join(repo, 'b.txt'), 'staged then edited\n')


def case_untracked(repo):
    write(os.path.join(repo, 'new.txt'), 'new\n')
    write(os.path.join(repo, 'dir/deep/new2.txt'), 'new2\n')


def case_deleted(repo):
    os.remove(os.path.join(repo, 'a.txt'))
    g(repo, 'rm', '-q', 'b.txt')


def case_renamed(repo):
    g(repo, 'mv', 'a.txt', 'renamed.txt')


def case_binary(repo):
    write(os.path.join(repo, 'bin.dat'), bytes(reversed(range(256))) + b'\0\0')


def case_exec_bit(repo):
    os.chmod(os.path.join(repo, 'a.txt'), 0o755)
    os.chmod(os.path.join(repo, 'run.sh'), 0o644)
    write(os.path.join(repo, 'tool.sh'), '#!/bin/sh\n', 0o755)


def case_symlink(repo):
    os.symlink('a.txt', os.path.join(repo, 'link'))


def case_detached(repo):
    write(os.path.join(repo, 'a.txt'), 'second\n')
    g(repo, 'commit', '-q', '-am', 'second')
    g(repo, 'checkout', '-q', '--detach', 'HEAD~1')
    write(os.path.join(repo, 'b.txt'), 'edited while detached\n')


def case_mixed(repo):
    case_modified(repo)
    case_staged(repo)
    case_untracked(repo)
    case_binary(repo)
    os.remove(os.path.join(repo, 'run.sh'))


CASES = {'modified': case_modified, 'staged': case_staged, 'untracked': case_untracked,
         'deleted': case_deleted, 'renamed': case_renamed, 'binary': case_binary,
         'exec_bit': case_exec_bit, 'symlink': case_symlink, 'detached': case_detached, 'mixed': case_mixed}


def remote_edit(rpath):
    """What an agent on the remote might do: edit, stage, add and delete files."""
    write(os.path.join(rpath, 'remote_new.txt'), 'from the remote\n')
    write(os.path.join(rpath, 'remote_staged.txt'), 'staged on the remote\n')
    g(rpath, 'add', 'remote_staged.txt')
    tracked = [f for f in g(rpath, 'ls-files').split() if os.path.isfile(os.path.join(rpath, f))]
    if 'a.txt' in tracked:
        write(os.path.join(rpath, 'a.txt'), 'remote edit of a\n')
    if 'bin.dat' in tracked:
        os.remove(os.path.join(rpath, 'bin.dat'))


class HumanPromptTests(Base):
    def write_rows(self, rows):
        p = os.path.join(self.tmp, 's.jsonl')
        write(p, ''.join(json.dumps(r) + '\n' for r in rows) + '{"cut off')
        return p

    def test_claude_code(self):
        def user(at, content, **kw):
            return dict({'type': 'user', 'timestamp': at, 'message': {'role': 'user', 'content': content}}, **kw)
        since = datetime.datetime(2026, 11, 30, 20, 44, 3, tzinfo=datetime.timezone.utc).timestamp()
        notes = [user('2026-11-30T20:44:03.500Z', 'warpdrive moved this session from mac to spark ...'),
                 user('2026-11-30T20:50:00.000Z', [{'type': 'tool_result', 'content': 'ok'}]),
                 user('2026-11-30T20:51:00.000Z', '<task-notification>x</task-notification>'),
                 user('2026-11-30T20:52:00.000Z', [{'type': 'text', 'text': '[Request interrupted by user]'}]),
                 user('2026-11-30T20:53:00.000Z', 'caveat', isMeta=True),
                 user('2026-11-30T20:40:00.000Z', 'typed before the handover')]
        self.assertFalse(wd.human_prompt_since(self.write_rows(notes), since))
        for text in ('approve both, include nits', '[P1] fix the login', '<task>Fix the tests</task>',
                     '[this file](src/main.py) needs fixing'):
            typed = notes + [user('2026-11-30T21:00:39.740Z', text)]
            self.assertTrue(wd.human_prompt_since(self.write_rows(typed), since), text)
        self.assertFalse(wd.human_prompt_since(os.path.join(self.tmp, 'missing.jsonl'), since))

    def test_codex(self):
        msg = lambda at, text: {'timestamp': at, 'type': 'response_item', 'payload': {  # noqa: E731
            'type': 'message', 'role': 'user', 'content': [{'type': 'input_text', 'text': text}]}}
        since = 1796000000.0
        at = '2026-12-01T11:28:55.686Z'  # after since
        self.assertFalse(wd.human_prompt_since(self.write_rows([msg(at, '# AGENTS.md instructions ...'),
                                                                msg(at, '<environment_context>...')]), since))
        self.assertTrue(wd.human_prompt_since(self.write_rows([msg(at, 'fix the flaky test')]), since))
        ev = {'timestamp': at, 'type': 'event_msg', 'payload': {'type': 'user_message', 'message': 'go on'}}
        self.assertTrue(wd.human_prompt_since(self.write_rows([ev]), since))


class HerdrPlaceTests(Base):
    def test_sessions_from_one_space_share_a_remote_space(self):
        a = self.hc.place(self.cfg, {'id': 'a', 'space': 'daily', 'tab': 'one'})
        b = self.hc.place(self.cfg, {'id': 'b', 'space': 'daily', 'tab': 'two'})
        self.assertEqual(a['space'], b['space'])
        self.assertNotEqual(a['tab'], b['tab'])
        self.assertRegex(a['space'], r'^sp[0-9a-f]{32}$')
        self.assertEqual((a['space_name'], a['tab_name']), ('daily', 'one'))
        self.assertIsNone(self.hc.place(self.cfg, {'id': 'c', 'space': None, 'tab': None}))

    def test_a_bad_template_falls_back_to_the_local_names(self):
        self.cfg['remote_space'] = '{nope}'
        self.assertEqual(self.hc.place(self.cfg, {'id': 'a', 'space': 'daily', 'tab': 't'})['space_name'], 'daily')


class SnapshotTests(Base):
    def roundtrip(self, root):
        before = fingerprint(root)
        entry = wd.sync_repo(self.cfg, self.remote, self.hc, root)
        self.assertEqual(fingerprint(root), before, 'go must not touch the local repo')
        rpath = self.mirror_of(root)
        self.assertEqual(repo_state(rpath), repo_state(root))
        remote_edit(rpath)
        msgs = wd.back_repo(self.cfg, self.remote, root, entry, 'abcd1234')
        self.assertEqual(msgs, [])
        self.assertEqual(repo_state(root), repo_state(rpath))
        self.assertEqual(wd.snapshot(root)['head'], entry['baseline']['head'])
        return entry

    def test_cases(self):
        for name, fn in CASES.items():
            with self.subTest(name):
                root = self.make_repo(name)
                fn(root)
                self.roundtrip(root)

    def test_unborn_head(self):
        repo = os.path.join(self.work, 'unborn')
        os.makedirs(repo)
        g(repo, 'init', '-q', '-b', 'trunk')
        write(os.path.join(repo, 'staged.txt'), 'staged\n')
        g(repo, 'add', 'staged.txt')
        write(os.path.join(repo, 'loose.txt'), 'untracked\n')
        entry = self.roundtrip(repo)
        self.assertIsNone(entry['baseline']['head'])
        self.assertEqual(entry['baseline']['branch'], 'trunk')

    def test_remote_commits_come_back(self):
        root = self.make_repo()
        entry = wd.sync_repo(self.cfg, self.remote, self.hc, root)
        rpath = self.mirror_of(root)
        write(os.path.join(rpath, 'a.txt'), 'committed remotely\n')
        g(rpath, 'commit', '-q', '-am', 'remote commit')
        g(rpath, 'checkout', '-q', '-b', 'feature')
        write(os.path.join(rpath, 'f.txt'), 'feature\n')
        g(rpath, 'add', 'f.txt')
        g(rpath, 'commit', '-q', '-m', 'feature commit')
        write(os.path.join(rpath, 'wip.txt'), 'uncommitted\n')
        self.assertEqual(wd.back_repo(self.cfg, self.remote, root, entry, 'abcd1234'), [])
        self.assertEqual(repo_state(root), repo_state(rpath))
        self.assertEqual(g(root, 'rev-parse', 'feature'), g(rpath, 'rev-parse', 'feature'))

    def test_linked_worktree(self):
        root = self.make_repo()
        wt = os.path.join(self.work, 'proj-wt')
        g(root, 'worktree', 'add', '-q', wt, '-b', 'feature')
        write(os.path.join(wt, 'a.txt'), 'edited in the worktree\n')
        write(os.path.join(wt, 'wt-new.txt'), 'new\n')
        main_before = fingerprint(root)
        self.roundtrip(wt)
        self.assertEqual(fingerprint(root), main_before, 'the main checkout is untouched')
        self.assertEqual(g(wt, 'symbolic-ref', '--short', 'HEAD').strip(), 'feature')

    def test_ignored_files(self):
        root = self.make_repo()
        write(os.path.join(root, '.env'), 'SECRET=1\n')
        write(os.path.join(root, 'app.log'), 'log\n')
        write(os.path.join(root, 'node_modules/dep/index.js'), 'regenerable\n')
        write(os.path.join(root, 'big.bin'), b'x' * (1024 * 1024 + 1))
        entry = wd.sync_repo(self.cfg, self.remote, self.hc, root)
        rpath = self.mirror_of(root)
        self.assertEqual(read(os.path.join(rpath, '.env')), b'SECRET=1\n')
        self.assertTrue(os.path.exists(os.path.join(rpath, 'app.log')))
        self.assertFalse(os.path.exists(os.path.join(rpath, 'node_modules')))
        self.assertFalse(os.path.exists(os.path.join(rpath, 'big.bin')))
        self.assertEqual(sorted(entry['ignored']), ['.env', 'app.log'])
        # The remote installs its own node_modules; a second checkout keeps it.
        write(os.path.join(rpath, 'node_modules/dep/index.js'), 'installed remotely\n')
        write(os.path.join(root, 'a.txt'), 'second go\n')
        entry = wd.sync_repo(self.cfg, self.remote, self.hc, root)
        self.assertEqual(read(os.path.join(rpath, 'node_modules/dep/index.js')), b'installed remotely\n')
        self.assertEqual(g(rpath, 'for-each-ref', 'refs/warpdrive/saved'), '', 'nothing unreturned to save')
        # back: .env changed only remotely -> in place; app.log changed on both -> beside.
        write(os.path.join(rpath, '.env'), 'SECRET=2\n')
        write(os.path.join(rpath, 'app.log'), 'remote log\n')
        write(os.path.join(root, 'app.log'), 'local log\n')
        write(os.path.join(rpath, 'new.log'), 'new remote log\n')
        msgs = wd.back_repo(self.cfg, self.remote, root, entry, 'abcd1234')
        self.assertEqual(read(os.path.join(root, '.env')), b'SECRET=2\n')
        self.assertEqual(read(os.path.join(root, 'app.log')), b'local log\n')
        self.assertEqual(read(os.path.join(root, 'app.log.warpdrive-abcd1234')), b'remote log\n')
        self.assertEqual(read(os.path.join(root, 'new.log')), b'new remote log\n')
        self.assertEqual(read(os.path.join(root, 'node_modules/dep/index.js')), b'regenerable\n')
        self.assertEqual(len(msgs), 1)
        self.assertIn('app.log', msgs[0])

    def test_back_conflict_branch(self):
        root = self.make_repo()
        entry = wd.sync_repo(self.cfg, self.remote, self.hc, root)
        base = dict(entry['baseline'])
        rpath = self.mirror_of(root)
        remote_edit(rpath)
        remote_state = repo_state(rpath)
        write(os.path.join(root, 'b.txt'), 'edited on the Mac meanwhile\n')
        before = fingerprint(root)
        msgs = wd.back_repo(self.cfg, self.remote, root, entry, 'abcd1234')
        self.assertIn('warpdrive/abcd1234', msgs[0])
        self.assertIn('the copy here changed', msgs[0])
        self.assertEqual(fingerprint(root), before, 'the working tree, index and HEAD are untouched')
        self.assertEqual(entry['baseline'], base)
        self.assertEqual(g(root, 'show', 'warpdrive/abcd1234:a.txt'), 'remote edit of a\n')
        self.assertEqual(g(root, 'show', 'warpdrive/abcd1234:remote_new.txt'), 'from the remote\n')
        self.assertEqual(g(root, 'rev-parse', 'warpdrive/abcd1234^'), remote_state['head'] + '\n')
        msgs = wd.back_repo(self.cfg, self.remote, root, entry, 'abcd1234')
        self.assertIn('warpdrive/abcd1234-2', msgs[0])

    def test_back_refuses_to_overwrite_ignored_local_file(self):
        root = self.make_repo()
        write(os.path.join(root, 'keep.log'), 'local, ignored\n')
        entry = wd.sync_repo(self.cfg, self.remote, self.hc, root)
        rpath = self.mirror_of(root)
        write(os.path.join(rpath, '.gitignore'), 'node_modules/\n.env\nbig.bin\n')  # stops ignoring *.log
        write(os.path.join(rpath, 'keep.log'), 'remote, now tracked\n')
        before = fingerprint(root)
        msgs = wd.back_repo(self.cfg, self.remote, root, entry, 'abcd1234')
        self.assertTrue(any('could not fast-forward' in m and 'warpdrive/abcd1234' in m for m in msgs), msgs)
        self.assertEqual(fingerprint(root), before)
        self.assertEqual(g(root, 'show', 'warpdrive/abcd1234:keep.log'), 'remote, now tracked\n')

    def test_back_unchanged(self):
        root = self.make_repo()
        case_mixed(root)
        entry = wd.sync_repo(self.cfg, self.remote, self.hc, root)
        base = dict(entry['baseline'])
        before = fingerprint(root)
        self.assertEqual(wd.back_repo(self.cfg, self.remote, root, entry, 'abcd1234'), [])
        self.assertEqual(entry['baseline'], base)
        self.assertEqual(fingerprint(root), before)

    def test_unreturned_remote_changes_are_saved(self):
        root = self.make_repo()
        wd.sync_repo(self.cfg, self.remote, self.hc, root)
        rpath = self.mirror_of(root)
        write(os.path.join(rpath, 'lost.txt'), 'never brought back\n')
        write(os.path.join(root, 'a.txt'), 'second go\n')
        wd.sync_repo(self.cfg, self.remote, self.hc, root)
        saved = g(rpath, 'for-each-ref', '--format=%(refname)', 'refs/warpdrive/saved').split()
        self.assertEqual(len(saved), 1)
        self.assertEqual(g(rpath, 'show', saved[0] + ':lost.txt'), 'never brought back\n')
        self.assertFalse(os.path.exists(os.path.join(rpath, 'lost.txt')))
        self.assertEqual(repo_state(rpath), repo_state(root))

    def test_clone_from_origin(self):
        origin = os.path.join(self.tmp, 'origin.git')
        root = self.make_repo()
        g(self.tmp, 'clone', '-q', '--bare', root, origin)
        g(root, 'remote', 'add', 'origin', origin)
        case_mixed(root)
        wd.sync_repo(self.cfg, self.remote, self.hc, root)
        rpath = self.mirror_of(root)
        self.assertEqual(g(rpath, 'remote', 'get-url', 'origin').strip(), origin)
        self.assertEqual(repo_state(rpath), repo_state(root))

    def test_unmerged_index_is_refused(self):
        root = self.make_repo()
        g(root, 'checkout', '-q', '-b', 'other')
        write(os.path.join(root, 'a.txt'), 'other\n')
        g(root, 'commit', '-q', '-am', 'other')
        g(root, 'checkout', '-q', 'main')
        write(os.path.join(root, 'a.txt'), 'main\n')
        g(root, 'commit', '-q', '-am', 'main')
        subprocess.run(['git', '-C', root, 'merge', '-q', 'other'], capture_output=True)
        with self.assertRaisesRegex(wd.WdError, 'merge conflicts'):
            wd.snapshot(root)


    def test_remote_branch_commits_come_back(self):
        root = self.make_repo()
        H = g(root, 'rev-parse', 'HEAD').strip()
        g(root, 'branch', 'side')
        entry = wd.sync_repo(self.cfg, self.remote, self.hc, root)
        rpath = self.mirror_of(root)
        write(os.path.join(rpath, 'a.txt'), 'on main remotely\n')
        g(rpath, 'commit', '-q', '-am', 'remote main')
        c1 = g(rpath, 'rev-parse', 'HEAD').strip()
        g(rpath, 'checkout', '-q', '-b', 'side', H)  # the mirror only has the branches go checked out
        write(os.path.join(rpath, 's.txt'), 'side remotely\n')
        g(rpath, 'add', 's.txt')
        g(rpath, 'commit', '-q', '-m', 'remote side')
        g(rpath, 'checkout', '-q', '-b', 'fix', H)
        write(os.path.join(rpath, 'f.txt'), 'fix\n')
        g(rpath, 'add', 'f.txt')
        g(rpath, 'commit', '-q', '-m', 'fix')
        # Meanwhile the Mac moved side on its own.
        tree = g(root, 'rev-parse', 'HEAD^{tree}').strip()
        mine = sh(root, 'git', 'commit-tree', tree, '-p', H, '-m', 'local side').strip()
        g(root, 'update-ref', 'refs/heads/side', mine)
        msgs = wd.back_repo(self.cfg, self.remote, root, entry, 'abcd1234')
        self.assertEqual(g(root, 'symbolic-ref', '--short', 'HEAD').strip(), 'fix')
        self.assertEqual(g(root, 'rev-parse', 'main').strip(), c1, 'main fast-forwarded: no longer checked out')
        self.assertEqual(g(root, 'rev-parse', 'side').strip(), mine)
        self.assertEqual(len(msgs), 1, msgs)
        self.assertIn('warpdrive/abcd1234-side', msgs[0])
        self.assertEqual(g(root, 'show', 'warpdrive/abcd1234-side:s.txt'), 'side remotely\n')
        # The next go puts main back on the remote without losing anything.
        g(root, 'checkout', '-q', 'main')
        wd.sync_repo(self.cfg, self.remote, self.hc, root)
        self.assertEqual(g(rpath, 'rev-parse', 'main').strip(), c1)

    def test_go_saves_a_remote_branch_it_would_reset(self):
        root = self.make_repo()
        wd.sync_repo(self.cfg, self.remote, self.hc, root)
        rpath = self.mirror_of(root)
        write(os.path.join(rpath, 'a.txt'), 'never brought back\n')
        g(rpath, 'commit', '-q', '-am', 'remote only')
        lost = g(rpath, 'rev-parse', 'HEAD').strip()
        write(os.path.join(root, 'b.txt'), 'second go\n')
        wd.sync_repo(self.cfg, self.remote, self.hc, root)
        self.assertTrue(g(rpath, 'for-each-ref', '--contains', lost, 'refs/warpdrive/saved').strip())

    def test_gitignore_change_keeps_untracked_files(self):
        root = self.make_repo()
        write(os.path.join(root, 'out/report.pdf'), 'report\n')
        write(os.path.join(root, 'data.csv'), b'x' * (2 * 1024 * 1024))
        entry = wd.sync_repo(self.cfg, self.remote, self.hc, root)
        rpath = self.mirror_of(root)
        with open(os.path.join(rpath, '.gitignore'), 'a') as f:
            f.write('out/\n*.csv\n')
        msgs = wd.back_repo(self.cfg, self.remote, root, entry, 'abcd1234')
        self.assertTrue(any('could not fast-forward' in m for m in msgs), msgs)
        self.assertTrue(os.path.exists(os.path.join(root, 'out/report.pdf')))
        self.assertTrue(os.path.exists(os.path.join(root, 'data.csv')))

    def test_local_excludes_reach_the_remote(self):
        root = self.make_repo()
        write(os.path.join(root, '.git/info/exclude'), '.env.local\n')
        write(os.path.join(root, '.env.local'), 'SECRET=1\n')
        gx = os.path.join(self.tmp, 'global-ignore')
        write(gx, 'mine.txt\n')
        g(root, 'config', 'core.excludesFile', gx)
        write(os.path.join(root, 'mine.txt'), 'private\n')
        entry = wd.sync_repo(self.cfg, self.remote, self.hc, root)
        rpath = self.mirror_of(root)
        self.assertEqual(read(os.path.join(rpath, '.env.local')), b'SECRET=1\n')
        self.assertEqual(g(rpath, 'status', '--porcelain'), '', 'hidden there as here')
        remote_edit(rpath)
        g(rpath, 'add', '-A')
        self.assertEqual(wd.back_repo(self.cfg, self.remote, root, entry, 'abcd1234'), [])

    def test_fast_forward_refuses_a_branch_checked_out_elsewhere(self):
        root = self.make_repo()
        wt = os.path.join(self.work, 'proj-wt')
        g(root, 'worktree', 'add', '-q', wt, '-b', 'feature')
        entry = wd.sync_repo(self.cfg, self.remote, self.hc, root)
        rpath = self.mirror_of(root)
        g(rpath, 'checkout', '-q', '-b', 'feature')
        write(os.path.join(rpath, 'a.txt'), 'remote feature\n')
        g(rpath, 'commit', '-q', '-am', 'feature')
        before = fingerprint(wt)
        msgs = wd.back_repo(self.cfg, self.remote, root, entry, 'abcd1234')
        self.assertEqual(len(msgs), 1, msgs)
        self.assertIn('checked out in another worktree', msgs[0])
        self.assertEqual(g(root, 'symbolic-ref', '--short', 'HEAD').strip(), 'main')
        self.assertEqual(fingerprint(wt), before)

    def test_sparse_checkout_is_not_fast_forwarded(self):
        root = self.make_repo()
        write(os.path.join(root, 'sub/x.txt'), 'x\n')
        g(root, 'add', '-A')
        g(root, 'commit', '-q', '-m', 'sub')
        g(root, 'sparse-checkout', 'set', '--no-cone', '/*.txt', '/.gitignore')
        entry = wd.sync_repo(self.cfg, self.remote, self.hc, root)
        remote_edit(self.mirror_of(root))
        status = g(root, 'status', '--porcelain')
        msgs = wd.back_repo(self.cfg, self.remote, root, entry, 'abcd1234')
        self.assertTrue(any('sparse' in m for m in msgs), msgs)
        self.assertEqual(g(root, 'status', '--porcelain'), status)

    def test_merge_in_progress_is_refused(self):
        root = self.make_repo()
        g(root, 'checkout', '-q', '-b', 'other')
        write(os.path.join(root, 'a.txt'), 'other\n')
        g(root, 'commit', '-q', '-am', 'other')
        g(root, 'checkout', '-q', 'main')
        write(os.path.join(root, 'a.txt'), 'main\n')
        g(root, 'commit', '-q', '-am', 'main')
        subprocess.run(['git', '-C', root, 'merge', '-q', 'other'], capture_output=True)
        write(os.path.join(root, 'a.txt'), 'resolved\n')
        g(root, 'add', 'a.txt')
        with self.assertRaisesRegex(wd.WdError, 'in progress'):
            wd.sync_repo(self.cfg, self.remote, self.hc, root)

    def test_staging_done_here_blocks_the_fast_forward(self):
        root = self.make_repo()
        entry = wd.sync_repo(self.cfg, self.remote, self.hc, root)
        remote_edit(self.mirror_of(root))
        write(os.path.join(root, 'b.txt'), 'staged here\n')
        g(root, 'add', 'b.txt')
        write(os.path.join(root, 'b.txt'), 'two\n')  # the file is back as it was; only the index differs
        msgs = wd.back_repo(self.cfg, self.remote, root, entry, 'abcd1234')
        self.assertTrue(any('the copy here changed' in m for m in msgs), msgs)
        self.assertIn('staged here', g(root, 'diff', '--cached'))

    def test_baselines_are_pinned_per_worktree(self):
        root = self.make_repo()
        wt = os.path.join(self.work, 'proj-wt')
        g(root, 'worktree', 'add', '-q', wt, '-b', 'feature')
        write(os.path.join(root, 'only-main.txt'), 'main\n')
        write(os.path.join(wt, 'only-wt.txt'), 'wt\n')
        entry = wd.sync_repo(self.cfg, self.remote, self.hc, root)
        wd.sync_repo(self.cfg, self.remote, self.hc, wt)
        g(root, 'gc', '-q', '--prune=now')
        remote_edit(self.mirror_of(root))
        self.assertEqual(wd.back_repo(self.cfg, self.remote, root, entry, 'abcd1234'), [])
        self.assertEqual(read(os.path.join(root, 'remote_new.txt')), b'from the remote\n')

    def test_untracked_nested_repo_is_left_out(self):
        root = self.make_repo()
        lib = os.path.join(root, 'lib')
        os.makedirs(lib)
        g(lib, 'init', '-q')
        write(os.path.join(lib, 'x.c'), 'int x;\n')
        entry = wd.sync_repo(self.cfg, self.remote, self.hc, root)
        rpath = self.mirror_of(root)
        self.assertFalse(os.path.exists(os.path.join(rpath, 'lib')))
        remote_edit(rpath)
        self.assertEqual(wd.back_repo(self.cfg, self.remote, root, entry, 'abcd1234'), [])
        self.assertEqual(read(os.path.join(lib, 'x.c')), b'int x;\n')

    def test_ensure_repo_fetches_origin(self):
        origin = os.path.join(self.tmp, 'origin.git')
        root = self.make_repo()
        g(self.tmp, 'clone', '-q', '--bare', root, origin)
        g(root, 'remote', 'add', 'origin', origin)
        g(root, 'fetch', '-q', 'origin')
        wd.sync_repo(self.cfg, self.remote, self.hc, root)
        other = os.path.join(self.tmp, 'other')
        g(self.tmp, 'clone', '-q', origin, other)
        write(os.path.join(other, 'up.txt'), 'upstream\n')
        g(other, 'add', 'up.txt')
        g(other, 'commit', '-q', '-m', 'upstream')
        g(other, 'push', '-q', 'origin', 'HEAD:main')
        g(root, 'pull', '-q', 'origin', 'main')
        wd.sync_repo(self.cfg, self.remote, self.hc, root)
        rpath = self.mirror_of(root)
        self.assertEqual(g(rpath, 'rev-parse', 'refs/remotes/origin/main'), g(root, 'rev-parse', 'HEAD'),
                         'the remote fetched from origin itself')

    def test_foreign_repo_is_never_checked_out_over(self):
        root = self.make_repo()
        rpath = self.mirror_of(root)
        os.makedirs(rpath)
        g(rpath, 'init', '-q')
        write(os.path.join(rpath, 'theirs.txt'), 'the remote user\'s own work\n')
        with self.assertRaisesRegex(wd.WdError, 'did not create'):
            wd.sync_repo(self.cfg, self.remote, self.hc, root)
        self.assertTrue(os.path.exists(os.path.join(rpath, 'theirs.txt')))

    def test_plain_dir_deleted_file_stays_deleted(self):
        notes = os.path.join(self.work, 'notes')
        write(os.path.join(notes, 'keep.md'), 'keep\n')
        write(os.path.join(notes, 'secret.md'), 'secret\n')
        wd.sync_plain(self.cfg, self.remote, notes)
        os.remove(os.path.join(notes, 'secret.md'))
        manifest = wd.sync_plain(self.cfg, self.remote, notes)
        rnotes = self.mirror_of(notes)
        rfiles = self.remote.json(['manifest', rnotes], wd.ignored_payload(self.cfg))['files']
        self.assertEqual(wd.pull_changed(self.remote, notes, rnotes, rfiles, manifest, 'abcd1234', 'files'), [])
        self.assertFalse(os.path.exists(os.path.join(notes, 'secret.md')))
        write(os.path.join(rnotes, 'secret.md'), 'edited remotely\n')
        rfiles = self.remote.json(['manifest', rnotes], wd.ignored_payload(self.cfg))['files']
        wd.pull_changed(self.remote, notes, rnotes, rfiles, manifest, 'abcd1234', 'files')
        self.assertFalse(os.path.exists(os.path.join(notes, 'secret.md')))
        self.assertTrue(os.path.exists(os.path.join(notes, 'secret.md.warpdrive-abcd1234')))

    def test_conflict_copies_are_never_overwritten(self):
        notes = os.path.join(self.work, 'notes')
        write(os.path.join(notes, 'f'), 'local\n')
        manifest = wd.sync_plain(self.cfg, self.remote, notes)
        rnotes = self.mirror_of(notes)
        copy = os.path.join(notes, 'f.warpdrive-abcd1234')

        def pull(remote_text):
            write(os.path.join(rnotes, 'f'), remote_text)
            rfiles = self.remote.json(['manifest', rnotes], wd.ignored_payload(self.cfg))['files']
            return wd.pull_changed(self.remote, notes, rnotes, rfiles, manifest, 'abcd1234', 'files')

        write(os.path.join(notes, 'f'), 'changed here\n')
        msgs = pull('remote 1\n')
        self.assertEqual(read(copy), b'remote 1\n')
        self.assertTrue(msgs[0].endswith('the remote copy is f.warpdrive-abcd1234'), msgs)
        write(copy, 'my edits to the copy\n')
        msgs = pull('remote 2\n')  # a retry, or a later return
        self.assertEqual(read(copy), b'my edits to the copy\n')
        self.assertEqual(read(copy + '-2'), b'remote 2\n')
        self.assertTrue(msgs[0].endswith('the remote copy is f.warpdrive-abcd1234-2'), msgs)
        self.assertEqual(sorted(os.listdir(notes)), ['f', 'f.warpdrive-abcd1234', 'f.warpdrive-abcd1234-2'])


class ProgressTests(Base):
    def shown(self):
        return json.loads(read(wd.progress_path()))

    def test_progress_is_written_updated_and_removed_on_error(self):
        def move():
            wd.progress('step', 'Syncing to spark')
            wd.progress('/r', 'Syncing r')
            self.assertEqual(self.shown(), {'pid': os.getpid(), 'lines': ['Syncing to spark', 'Syncing r']})
            wd.progress('/r', 'Copying r: 1 of 2 files')
            self.assertEqual(self.shown()['lines'], ['Syncing to spark', 'Copying r: 1 of 2 files'])
            wd.progress('/r', None)
            self.assertEqual(self.shown()['lines'], ['Syncing to spark'])
            raise wd.WdError('cut off')
        with self.assertRaises(wd.WdError):
            wd.shows_progress(move)()
        self.assertFalse(os.path.exists(wd.progress_path()))

    def test_go_removes_progress_when_it_fails(self):
        def ls():
            self.assertEqual(self.shown()['lines'], ['Resolving sessions'])
            raise wd.HcError('hc is not running')
        self.hc.ls = ls
        with self.assertRaises(wd.HcError):
            wd.go(self.cfg, ['t1'], hc=self.hc)
        self.assertFalse(os.path.exists(wd.progress_path()))

    def test_threads_never_leave_a_broken_file(self):
        def churn(i):
            for n in range(30):
                wd.progress(i, f'{i}: {n}')
                self.assertIsInstance(self.shown()['lines'], list)  # whole JSON every time, never half a write
            wd.progress(i, None)
        res, crash = wd.in_parallel(churn, list(range(8)))
        self.assertEqual([e for _, _, e in res if e], [])
        self.assertEqual(self.shown()['lines'], [])

    def test_copy_batches(self):
        self.assertEqual(wd.copy_batches([('a', 1), ('b', 2)]), [['a', 'b']])  # small: one rsync
        self.assertEqual(wd.copy_batches([]), [[]])
        many = [(f'f{i}', 1000) for i in range(1200)]
        self.assertEqual([len(b) for b in wd.copy_batches(many)], [500, 500, 200])
        big = [(f'f{i}', 1 << 20) for i in range(100)]
        out = wd.copy_batches(big)
        self.assertEqual([len(b) for b in out], [8] * 12 + [4])
        self.assertEqual(sum(out, []), [r for r, _ in big])
        mixed = [(f'e{i}', 0) for i in range(10_000)] + [(f'b{i}', 10 << 20) for i in range(20)]
        self.assertLessEqual(len(wd.copy_batches(mixed)), 40)  # 20 by count, then 20 by bytes

    def test_copy_is_counted_in_batches(self):
        notes = os.path.join(self.work, 'notes')
        for i in range(1200):
            write(os.path.join(notes, f'n{i:04}.md'), 'note\n')
        seen, push = [], wd.push_files

        def counted(*a, **k):
            seen.append(self.shown()['lines'])
            return push(*a, **k)
        with mock.patch.object(wd, 'push_files', counted):
            manifest = wd.sync_plain(self.cfg, self.remote, notes)
        self.assertEqual(seen, [['Copying notes: 0 of 1200 files'], ['Copying notes: 500 of 1200 files'],
                                ['Copying notes: 1000 of 1200 files']])
        self.assertEqual(len(os.listdir(self.mirror_of(notes))), 1200)
        self.assertEqual(len(manifest), 1200)
        self.assertEqual(self.shown()['lines'], [])
        write(os.path.join(notes, 'n0001.md'), 'changed\n')
        seen.clear()
        with mock.patch.object(wd, 'push_files', counted):
            wd.sync_plain(self.cfg, self.remote, notes)
        self.assertEqual(seen, [['Copying notes: 0 of 1 files']])  # what the remote has rides along uncounted
        self.assertEqual(read(os.path.join(self.mirror_of(notes), 'n0001.md')), b'changed\n')

    def test_a_large_copy_notifies_once_per_move(self):
        a, b = self.make_repo('a'), self.make_repo('b')

        def move(fill, mb):
            for r in (a, b):
                write(os.path.join(r, '.env'), fill * 600_000)  # under max_ignored_file_mb (1) each
            self.cfg['large_copy_mb'] = mb
            with mock.patch.object(wd, 'notify') as n:
                wd.shows_progress(lambda: [wd.sync_repo(self.cfg, self.remote, self.hc, r) for r in (a, b)])()
            return [c.args[1] for c in n.call_args_list]
        self.assertEqual(move(b'x', 2), [])  # 1.2 MB is under 2 MB
        self.assertEqual(move(b'y', 1), ['Copying at least 1 MB to spark'])  # both repos, one notice
        self.assertEqual(move(b'y', 1), [])  # the remote has them: nothing to copy

    def test_large_copy_mb_must_be_a_number(self):
        cfgp = wd.config_path()
        good = json.loads(read(cfgp))
        self.assertEqual(wd.load_config()['large_copy_mb'], 100)
        write(cfgp, json.dumps(dict(good, large_copy_mb=0.5)))
        self.assertEqual(wd.load_config()['large_copy_mb'], 0.5)
        for bad in ('100', True, -1, None):
            write(cfgp, json.dumps(dict(good, large_copy_mb=bad)))
            with self.assertRaisesRegex(wd.WdError, 'large_copy_mb'):
                wd.load_config()

    def test_config_checks_keep_awake_and_space_remotes(self):
        cfgp = wd.config_path()
        base = json.loads(read(cfgp))
        write(cfgp, json.dumps(dict(base, keep_remotes_awake='yes')))
        with self.assertRaisesRegex(wd.WdError, 'keep_remotes_awake'):
            wd.load_config()
        write(cfgp, json.dumps(dict(base, space_remotes={'api': ['nope']})))
        with self.assertRaisesRegex(wd.WdError, 'space_remotes'):
            wd.load_config()
        write(cfgp, json.dumps(dict(base, space_remotes={'api': ['spark']})))
        self.assertEqual(wd.load_config()['space_remotes'], {'api': ['spark']})
        self.assertIs(wd.load_config()['keep_remotes_awake'], True)

    def test_config_checks_space_limits(self):
        cfgp = wd.config_path()
        base = json.loads(read(cfgp))
        for bad in (['api'], {'api': 2000}, {'api': {'max_plain_dir_mb': '2000'}}, {'api': {'max_plain_dir_mb': 0}},
                    {'api': {'max_ignored_file_mb': True}}, {'api': {'max_repos_per_session': 20}}):
            write(cfgp, json.dumps(dict(base, space_limits=bad)))
            with self.assertRaisesRegex(wd.WdError, 'space_limits'):
                wd.load_config()
        write(cfgp, json.dumps(dict(base, space_limits={'api': {'max_ignored_file_mb': 50}})))
        cfg = wd.load_config()
        self.assertEqual(wd.limits_for(cfg, ['api'])['max_ignored_file_mb'], 50)
        self.assertEqual(wd.limits_for(cfg, ['api'])['max_plain_dir_mb'], 200)  # not given: the global one
        self.assertEqual(wd.limits_for(cfg, [None])['max_ignored_file_mb'], 1)
        self.assertEqual(wd.limits_for(cfg, ['web', 'api'])['max_ignored_file_mb'], 50)  # shared: the largest

    def test_config_checks_checkpoint_every(self):
        cfgp = wd.config_path()
        base = json.loads(read(cfgp))
        for bad in ('soon', -5, True):
            write(cfgp, json.dumps(dict(base, checkpoint_every=bad)))
            with self.assertRaisesRegex(wd.WdError, 'checkpoint_every'):
                wd.load_config()
        write(cfgp, json.dumps(dict(base, checkpoint_every=0)))
        self.assertEqual(wd.load_config()['checkpoint_every'], 0)
        self.assertIs(wd.load_config()['checkpoint_public_repos'], False)
        write(cfgp, json.dumps(dict(base, checkpoint_public_repos='yes')))
        with self.assertRaisesRegex(wd.WdError, 'checkpoint_public_repos'):
            wd.load_config()

    def test_keep_awake_prefix_picks_the_tool_for_the_platform(self):
        with mock.patch.object(wd.sys, 'platform', 'darwin'), \
                mock.patch.object(wd.shutil, 'which', lambda x: '/usr/bin/' + x):
            self.assertEqual(wd.keep_awake_prefix(), ['caffeinate', '-i'])
        with mock.patch.object(wd.sys, 'platform', 'linux'), \
                mock.patch.object(wd.shutil, 'which', lambda x: '/u/' + x if x == 'systemd-inhibit' else None):
            self.assertEqual(wd.keep_awake_prefix()[0], 'systemd-inhibit')
        with mock.patch.object(wd.sys, 'platform', 'linux'), mock.patch.object(wd.shutil, 'which', lambda x: None):
            self.assertEqual(wd.keep_awake_prefix(), [])


class PlacementTests(Base):
    """The session's own files: counted, timed, gated on a lid close, seeded on the way back."""

    def big_session(self, mb=2, working=True):
        proj = self.make_repo('proj')
        agent, sfile = self.claude_session(proj, working=working)
        self.hc.terms['t1']['where'] = 'daily / reviews'
        write(os.path.join(os.path.dirname(sfile), SID, 'subagents', 'agent-1.jsonl'), b'x' * (mb << 20))
        return proj, agent, sfile

    def lid_close(self, **kw):
        with mock.patch.object(wd, 'notify') as n:
            rc = wd.lid(self.cfg, 'closed', False, hc=self.hc, **kw)
        return rc, [c.args[1] for c in n.call_args_list]

    def test_lid_gate_keeps_everything_here_and_interrupts_nobody(self):
        _, agent, _ = self.big_session()
        with mock.patch.object(wd, 'DEFAULT_RATE', 50_000):  # 2 MB at 50 kB/s: 40 s
            rc, notes = self.lid_close()
        self.assertEqual(rc, 0)
        self.assertEqual(len(notes), 1)
        self.assertRegex(notes[0], r'^reviews stays here: copying about 2\.0 MB to spark would take about \d+ s, '
                                   r'but this computer sleeps in \d+ s; move it by hand before closing the lid$')
        self.assertFalse([c for c in self.hc.calls if c[0] in ('interrupt', 'run', 'send')])
        self.assertIsNone(agent.poll())
        self.assertIsNone(wd.load_session(SID))
        self.assertIn('lid gate', read(os.path.join(wd.state_dir(), 'warpdrive.log')).decode())

    def test_lid_gate_counts_only_what_the_remote_lacks(self):
        proj, _, _ = self.big_session()
        self.assertEqual(wd.go(self.cfg, ['t1'], hc=self.hc), 0)  # by hand: never gated
        self.assertEqual(wd.back(self.cfg, [SID], hc=self.hc), 0)
        self.claude_session(proj)  # running here again, mid-task
        with mock.patch.object(wd, 'DEFAULT_RATE', 50_000):
            rc, notes = self.lid_close()
        self.assertEqual(rc, 0)
        self.assertEqual(wd.load_session(SID)['trigger'], 'lid')  # the remote had the 2 MB: it fitted
        self.assertIn(('interrupt', 't1'), self.hc.calls)

    def test_lid_gate_finds_the_files_under_a_link_on_the_remote(self):
        self.big_session()
        self.assertEqual(wd.go(self.cfg, ['t1'], hc=self.hc), 0)
        self.assertEqual(wd.back(self.cfg, [SID], hc=self.hc), 0)
        st = wd.load_session(SID)
        # As on spark, where ~/.claude is a link: the transcripts sit under the realpath's slug, not the cwd's.
        rproj = os.path.dirname(st['remote_session_file'])
        os.rename(rproj, os.path.join(os.path.dirname(rproj), wd.slug('/linked/proj')))
        wd.save_session(dict(st, remote_realpath='/linked/proj'))
        self.claude_session(st['local_cwd'])
        seen, real = [], wd.lid_fits
        with mock.patch.object(wd, 'DEFAULT_RATE', 50_000), \
                mock.patch.object(wd, 'lid_fits', lambda *a: seen.append(real(*a)) or seen[-1]):
            self.lid_close()
        self.assertLess(seen[0][1], 1 << 20)  # the 2 MB folder is there already
        self.assertEqual(wd.load_session(SID)['trigger'], 'lid')

    def test_lid_gate_counts_the_repos_and_folders_of_the_last_move(self):
        self.big_session(mb=0)
        wd.save_session(dict(id=SID, owner='local', history=[], repos=['/a', '/b'], plain_dirs=['/c']))
        with mock.patch.object(wd, 'lid_fits', wraps=wd.lid_fits) as gate:
            self.lid_close()
        self.assertEqual(gate.call_args.args[4], 4)  # the cwd's repo, /a, /b and /c

    def test_lid_gate_counts_the_time_already_used(self):
        self.big_session(mb=0)
        rc, notes = self.lid_close(started=time.time() - (wd.LID_HOLD - 5))
        self.assertEqual(len(notes), 1)
        self.assertIn('by hand before closing the lid', notes[0])
        self.assertFalse([c for c in self.hc.calls if c[0] == 'interrupt'])
        rc, notes = self.lid_close()
        self.assertEqual(wd.load_session(SID)['owner'], 'remote')

    def test_lid_takes_the_time_the_watcher_waited_off_the_budget(self):
        with mock.patch.object(wd, 'lid', return_value=0) as lid, mock.patch.object(wd, 'load_config'):
            t0 = time.time()
            self.assertEqual(wd.main(['lid', 'closed', '--waited=8']), 0)
        self.assertAlmostEqual(lid.call_args.kwargs['started'], t0 - 8, delta=2)

    def test_lid_gate_uses_the_overheads_measured_on_the_remote(self):
        self.big_session(mb=0)
        wd.save_session(dict(id=SID, owner='local', history=[], repos=['/a', '/b', '/c', '/d', '/e']))
        rc, notes = self.lid_close()  # no record: 5 + 7 + 3 for each of 6 repos is 30 s, more than 28
        self.assertIn('would take about 30 s', notes[0])
        self.assertFalse([c for c in self.hc.calls if c[0] == 'interrupt'])
        wd.write_json(wd.rates_path(), {'spark': {'bytes': 60 << 20, 'seconds': 1,  # a fast direct link
                                                  'moves': [{'overhead': 9, 'session': 6.5, 'repos': 5}]}})
        rc, notes = self.lid_close()
        self.assertEqual(wd.load_session(SID)['trigger'], 'lid')

    def test_lid_gate_refuses_a_large_copy_over_a_slow_measured_link(self):
        self.big_session(mb=2)
        wd.write_json(wd.rates_path(), {'spark': {'bytes': 1 << 20, 'seconds': 100,  # 0.01 MB/s: 200 s for 2 MB
                                                  'moves': [{'overhead': 9, 'session': 6.5, 'repos': 1}]}})
        rc, notes = self.lid_close()  # 9 + 6.5 + 5 to settle + 200 s: minutes, not seconds
        self.assertEqual(len(notes), 1)
        self.assertRegex(notes[0], r'^reviews stays here: copying about 2\.0 MB to spark would take about 4 min, '
                                   r'but this computer sleeps in 2\d s; move it by hand before closing the lid$')
        self.assertFalse([c for c in self.hc.calls if c[0] == 'interrupt'])

    def test_a_slow_measured_move_does_not_close_the_lid_gate(self):
        self.big_session(mb=0)
        wd.record_rate('spark', {'overhead': 25, 'session': 7, 'repos': 1})  # a first move: clone and a big push
        rc, notes = self.lid_close()  # the fixed costs, 5 + 7 + 3 = 15 s, still apply
        self.assertEqual(wd.load_session(SID)['trigger'], 'lid')

    def test_lid_gate_allows_for_settling_an_agent_it_interrupts(self):
        self.big_session(mb=1)
        wd.save_session(dict(id=SID, owner='local', history=[], repos=['/a', '/b', '/c', '/d', '/e']))
        wd.write_json(wd.rates_path(), {'spark': {'bytes': 1 << 20, 'seconds': 10,  # 0.1 MB/s: 10 s for 1 MB
                                                  'moves': [{'overhead': 9, 'session': 6.5, 'repos': 1}]}})
        rc, notes = self.lid_close()  # 9 + 6.5 + 5 to settle + 10 = 30.5 s; 25.5 s without settle would fit
        self.assertEqual(len(notes), 1)
        self.assertIn('copying about 1.0 MB to spark would take about 3', notes[0])

    def test_rsync_start_up_stays_in_the_measured_overhead(self):
        self.big_session(mb=0)
        calls, real = [], wd.Remote.rsync

        def slow(remote, args):  # a relay's round trips, for a copy of almost nothing
            calls.append(args)
            time.sleep(1.5)
            return real(remote, args)
        with mock.patch.object(wd.Remote, 'rsync', slow):
            self.assertEqual(wd.go(self.cfg, ['t1'], hc=self.hc), 0)
        self.assertGreaterEqual(wd.overheads('spark')[0], 1.5 * len(calls) - 0.2)

    def test_a_move_that_synced_no_repo_records_no_overheads(self):
        plain = os.path.join(self.work, 'notes')
        write(os.path.join(plain, 'a.md'), 'a\n')
        self.claude_session(plain, working=False)
        self.assertEqual(wd.go(self.cfg, ['t1'], hc=self.hc), 0)
        self.assertEqual(wd.load_session(SID)['owner'], 'remote')
        self.assertIsNone(wd.overheads('spark'))

    def test_a_move_records_its_overheads_and_keeps_the_last_3(self):
        self.big_session(mb=0)
        self.assertIsNone(wd.overheads('spark'))
        self.assertEqual(wd.go(self.cfg, ['t1'], hc=self.hc), 0)
        r = json.loads(read(wd.rates_path()))['spark']
        self.assertNotIn('bytes', r)  # too little copied to set a rate
        self.assertEqual(len(r['moves']), 1)
        m = r['moves'][0]
        self.assertEqual(m['repos'], 1)
        self.assertGreaterEqual(m['overhead'], 0)
        self.assertEqual(wd.overheads('spark'), (m['overhead'], m['session']))
        wd.record_rate('spark', {'overhead': 30, 'session': 7, 'repos': 1})  # a slow git push
        self.assertEqual(wd.overheads('spark'), (30, max(7, m['session'])))  # of 2, the larger
        for o in (5, 6):
            wd.record_rate('spark', {'overhead': o, 'session': 7, 'repos': 1})
        self.assertEqual([x['overhead'] for x in json.loads(read(wd.rates_path()))['spark']['moves']], [30, 5, 6])
        self.assertEqual(wd.overheads('spark'), (6, 7))

    def test_manual_moves_are_never_gated(self):
        _, agent, _ = self.big_session()
        with mock.patch.object(wd, 'DEFAULT_RATE', 1), mock.patch.object(wd, 'lid_fits') as gate:
            self.assertEqual(wd.go(self.cfg, ['t1'], hc=self.hc), 0)
            self.assertEqual(wd.go(self.cfg, all_=True, hc=self.hc), 0)  # nothing left, and no gate either
        gate.assert_not_called()
        self.assertEqual(wd.load_session(SID)['owner'], 'remote')

    def test_rate_is_recorded_after_a_move_and_a_back(self):
        _, _, sfile = self.big_session()
        self.assertEqual(wd.rate('spark'), wd.DEFAULT_RATE)
        self.assertFalse(wd.Remote(self.cfg).compress, 'never for a local folder')
        with mock.patch.object(wd, 'RATE_MIN', 1 << 20):
            self.assertEqual(wd.go(self.cfg, ['t1'], hc=self.hc), 0)
            after_go = json.loads(read(wd.rates_path()))['spark']
            self.assertGreaterEqual(after_go['bytes'], 2 << 20)
            self.assertGreater(after_go['seconds'], 0)
            self.assertEqual(wd.rate('spark'), after_go['bytes'] / after_go['seconds'])
            rfile = wd.load_session(SID)['remote_session_file']
            with open(os.path.join(os.path.dirname(rfile), SID, 'subagents', 'agent-1.jsonl'), 'ab') as f:
                f.write(b'y' * (2 << 20))
            self.assertEqual(wd.back(self.cfg, [SID], hc=self.hc), 0)
            after_back = json.loads(read(wd.rates_path()))['spark']
        self.assertEqual(after_back['bytes'], 2 << 20)  # only what the remote added
        self.assertNotEqual(after_back, after_go)

    def test_copies_at_once_count_their_time_once(self):
        spans = [(0, 1), (0, 1), (0.5, 2), (5, 6)]  # three at once for 2 s, then one for 1 s
        with mock.patch.object(wd, '_copying', dict(wd._copying, sent=90 << 20, spans=spans)):
            wd.record_rate('spark')
        self.assertEqual(json.loads(read(wd.rates_path()))['spark']['seconds'], 3)
        self.assertEqual(wd.rate('spark'), 30 << 20)  # 30 MB/s: fast enough to copy without -z

    def test_the_lid_gate_plans_with_the_slowest_of_the_last_three_rates(self):
        self.assertEqual(wd.gate_rate('spark'), wd.DEFAULT_RATE)  # nothing measured: as rate()
        for mb in (1, 40, 40, 40):  # a relay move at 1 MB/s, then three on a direct link at 40
            with mock.patch.object(wd, '_copying', dict(wd._copying, sent=mb * (10 << 20), spans=[(0, 10)])):
                wd.record_rate('spark')
            if mb == 1:
                self.assertEqual(wd.gate_rate('spark'), 1 << 20)
        self.assertEqual(len(json.loads(read(wd.rates_path()))['spark']['rates']), 3)
        self.assertEqual(wd.gate_rate('spark'), 40 << 20)  # the relay move has aged out
        with mock.patch.object(wd, '_copying', dict(wd._copying, sent=10 << 20, spans=[(0, 10)])):
            wd.record_rate('spark')
        self.assertEqual(wd.rate('spark'), 1 << 20)  # compression follows the latest
        self.assertEqual(wd.gate_rate('spark'), 1 << 20)  # and one slow move holds the gate for the next two
        with mock.patch.object(wd, '_copying', dict(wd._copying, sent=400 << 20, spans=[(0, 10)])):
            wd.record_rate('spark')
        self.assertEqual((wd.rate('spark'), wd.gate_rate('spark')), (40 << 20, 1 << 20))

    def test_small_copies_keep_the_last_rate(self):
        self.big_session(mb=0)
        self.assertEqual(wd.go(self.cfg, ['t1'], hc=self.hc), 0)
        self.assertNotIn('bytes', json.loads(read(wd.rates_path()))['spark'])  # its overheads only
        self.assertEqual(wd.rate('spark'), wd.DEFAULT_RATE)
        write(wd.rates_path(), 'not json')
        self.assertEqual(wd.rate('spark'), wd.DEFAULT_RATE)

    def test_rate_uses_the_sample_until_a_move_measures(self):
        self.assertEqual(wd.rate('spark'), wd.DEFAULT_RATE)
        wd.write_json(wd.rates_path(), {'spark': {'sample': {'bytes': 40 << 20, 'seconds': 2}}})
        self.assertEqual(wd.rate('spark'), (40 << 20) / 2)  # 20 MB/s from the setup sample
        wd.write_json(wd.rates_path(), {'spark': {'bytes': 100 << 20, 'seconds': 1,
                                                  'sample': {'bytes': 40 << 20, 'seconds': 2}}})
        self.assertEqual(wd.rate('spark'), 100 << 20)  # a measured move wins over the sample

    def test_sample_rate_measures_an_unmeasured_remote(self):
        cfg = json.loads(json.dumps(self.cfg))
        cfg['remote'].update(ssh='fakehost')
        remote = wd.Remote(cfg)
        remote._info = {'home': '/home/x', 'version': 'x'}  # skip the info round-trip expand() needs
        wd.rsync_splits_args()  # cache against the real rsync before run is mocked

        def fake(cmd, **k):
            if cmd[0] == 'rsync':
                time.sleep(0.02)
            return mock.Mock(returncode=0, stdout='', stderr='')
        with mock.patch.object(wd, 'SAMPLE_BYTES', 1 << 20), mock.patch.object(wd, 'run', side_effect=fake):
            wd.sample_rate(remote)
        s = json.loads(read(wd.rates_path()))['spark']['sample']
        self.assertEqual(s['bytes'], 1 << 20)
        self.assertGreater(s['seconds'], 0)
        self.assertEqual(wd.rate('spark'), s['bytes'] / s['seconds'])
        # a measured move already there: no remote touched
        wd.write_json(wd.rates_path(), {'spark': {'bytes': 60 << 20, 'seconds': 1}})
        with mock.patch.object(wd, 'run', side_effect=AssertionError('should not touch the remote')):
            wd.sample_rate(remote)
            wd.sample_rate(wd.Remote(self.cfg))  # a local-folder remote returns at once
        write(wd.rates_path(), 'not json')  # a broken file must not strand the remote on DEFAULT_RATE
        with mock.patch.object(wd, 'SAMPLE_BYTES', 1 << 20), mock.patch.object(wd, 'run', side_effect=fake):
            wd.sample_rate(remote)
        self.assertGreater(wd.rate('spark'), wd.DEFAULT_RATE)

    def test_compression_only_below_the_threshold_and_never_locally(self):
        cfg = json.loads(json.dumps(self.cfg))
        cfg['remote'].update(ssh='fakehost')
        seen = []
        with mock.patch.object(wd, 'run', side_effect=lambda cmd, **k: seen.append(cmd) or mock.Mock(returncode=0)):
            wd.Remote(cfg).rsync(['-t', 'a', 'fakehost:b'])  # no record yet: assume a slow link
            wd.write_json(wd.rates_path(), {'spark': {'bytes': 100 << 20, 'seconds': 1}})
            wd.Remote(cfg).rsync(['-t', 'a', 'fakehost:b'])
            wd.write_json(wd.rates_path(), {'spark': {'bytes': 5 << 20, 'seconds': 1}})
            wd.Remote(cfg).rsync(['-t', 'a', 'fakehost:b'])
            wd.Remote(self.cfg).rsync(['-t', 'a', 'b'])
        self.assertEqual([('-z' in c, f'--compress-level={wd.COMPRESS_LEVEL}' in c) for c in seen],
                         [(True, True), (False, False), (True, True), (False, False)])

    def test_compressed_copies_work_over_ssh(self):
        bin_dir = os.path.join(self.tmp, 'bin')  # as in test_rsync_paths_with_spaces_and_quotes
        write(os.path.join(bin_dir, 'ssh'), '#!/bin/sh\nwhile [ "$1" = -o ]; do shift 2; done\nshift\nexec sh -c "$*"\n', 0o755)
        cfg = json.loads(json.dumps(self.cfg))
        cfg['remote'].update(ssh='fakehost')
        remote = wd.Remote(cfg)
        self.assertTrue(remote.compress)
        src, dst = os.path.join(self.tmp, 'src'), os.path.join(self.tmp, 'dst')
        write(os.path.join(src, 'f.txt'), 'hello\n' * 1000)
        os.makedirs(dst)
        with mock.patch.dict(os.environ, {'PATH': bin_dir + ':' + os.environ['PATH']}):
            wd.push_files(remote, src, ['f.txt'], dst)
        self.assertEqual(read(os.path.join(dst, 'f.txt')), b'hello\n' * 1000)

    def test_placement_is_counted_in_progress_and_large_copy_mb(self):
        self.big_session()
        self.cfg['large_copy_mb'] = 1
        seen, rsync = [], wd.Remote.rsync

        def counted(remote, args):
            seen.append([l for l in json.loads(read(wd.progress_path()))['lines'] if l.startswith('Copying')])
            return rsync(remote, args)
        with mock.patch.object(wd.Remote, 'rsync', counted), mock.patch.object(wd, 'notify') as n:
            self.assertEqual(wd.go(self.cfg, ['t1'], hc=self.hc), 0)
        # The transcript, its folder (2 MB), file-history, memory.
        self.assertEqual(seen, [['Copying reviews: 0 of 2 MB']] * 2 + [['Copying reviews: 2 of 2 MB']] * 2)
        self.assertIn('Copying at least 2 MB to spark', [c.args[1] for c in n.call_args_list])

    def test_back_seeds_the_session_file_with_the_local_copy(self):
        _, _, sfile = self.big_session(mb=0)
        self.assertEqual(wd.go(self.cfg, ['t1'], hc=self.hc), 0)
        before = read(sfile)
        with open(wd.load_session(SID)['remote_session_file'], 'a') as f:
            f.write('{"type": "user"}\n')
        seeds, rsync = [], wd.Remote.rsync

        def seen(remote, args):
            if args[-1].endswith('session.jsonl'):
                seeds.append(read(args[-1]))
            return rsync(remote, args)
        with mock.patch.object(wd.Remote, 'rsync', seen):
            self.assertEqual(wd.back(self.cfg, [SID], hc=self.hc), 0)
        self.assertEqual(seeds, [before])
        self.assertEqual(read(sfile), before + b'{"type": "user"}\n')

    def test_a_failed_copy_names_what_it_was_copying(self):
        missing, dst = os.path.join(self.tmp, 'no-such-file'), os.path.join(self.tmp, 'dst')
        with self.assertRaises(wd.WdError) as cm:
            self.remote.rsync(['-t', missing, dst])
        self.assertTrue(str(cm.exception).startswith(f'copying {missing} to {dst} failed: '), str(cm.exception))

    def test_a_failed_move_tells_the_interrupted_agent_to_carry_on(self):
        proj = self.make_repo('proj')
        agent, _ = self.claude_session(proj, working=True)
        self.hc.start_state = 'finished'
        real = self.hc.interrupt

        def interrupt(t):
            real(t)
            self.hc.terms[t]['status']['state'] = 'idle'  # as Esc leaves it
        with mock.patch.object(self.hc, 'interrupt', interrupt):
            self.assertEqual(wd.go(self.cfg, ['t1'], hc=self.hc), 1)
        sent = [c for c in self.hc.calls if c[0] == 'send']
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0][1], 't1')
        self.assertIn('could not move this session to spark', sent[0][2])
        self.assertIsNone(agent.poll())

    def test_a_failed_handover_stops_the_checkpoint_loop(self):
        self.claude_session(self.make_repo('proj'), working=False)
        with mock.patch.object(wd, 'finish_local', side_effect=wd.NotStopped('stuck here')):
            self.assertEqual(wd.go(self.cfg, ['t1'], hc=self.hc), 1)
        started = [c for c in self.hc.calls if c[0] == 'run'
                   and any(isinstance(a, str) and a.startswith('wd-ckpt-') for a in c[1])]
        self.assertTrue(started)  # the loop was started during the handover
        live = [a for a, x in self.hc.terms.items() if (x.get('name') or '').startswith('wd-ckpt-')]
        self.assertFalse(live)  # and stopped in the rollback (kill_remote removes the terminal)
        self.assertIsNone(wd.load_session(SID).get('checkpoint_terminal'))

    def test_no_carry_on_while_the_remote_agent_may_still_run(self):
        proj = self.make_repo('proj')
        self.claude_session(proj, working=True)
        self.hc.start_state = 'finished'
        real = self.hc.interrupt

        def interrupt(t):
            real(t)
            self.hc.terms[t]['status']['state'] = 'idle'
        with mock.patch.object(self.hc, 'interrupt', interrupt), mock.patch.object(wd, 'notify') as n, \
                mock.patch.object(wd, 'kill_remote', side_effect=wd.WdError('did not stop')):
            self.assertEqual(wd.go(self.cfg, ['t1'], hc=self.hc), 1)
        self.assertFalse([c for c in self.hc.calls if c[0] == 'send'])
        self.assertTrue([c for c in n.call_args_list if 'so the agent here was left idle' in c.args[1]])

    def test_carry_on_leaves_an_agent_someone_prompted_since(self):
        proj = self.make_repo('proj')
        self.claude_session(proj, working=True)  # still working: someone else set it going
        self.hc.start_state = 'finished'
        self.assertEqual(wd.go(self.cfg, ['t1'], hc=self.hc), 1)
        self.assertFalse([c for c in self.hc.calls if c[0] == 'send'])


# ---------------------------------------------------------------- sessions, go and back end to end


class EndToEndTests(Base):
    extra_config = {'install_deps': True}

    def test_go_names_the_remote_space_after_the_local_one(self):
        proj = self.make_repo('proj')
        self.claude_session(proj)
        self.hc.terms['t1']['where'] = 'daily / reviews'
        self.cfg['remote_space'] = '{space} ({from})'

        self.assertEqual(wd.go(self.cfg, ['t1'], hc=self.hc), 0)

        place = self.hc.place(self.cfg, {'id': SID, 'space': 'daily', 'tab': 'reviews'})
        self.assertEqual(place['space_name'], f'daily ({wd.local_name()})')
        agent = self.hc.terms[self.live_agents(SID)[0]]
        self.assertEqual(agent['labels']['herdr.space'], place['space'])
        self.assertEqual(agent['labels']['herdr.tab'], place['tab'])
        deps = [a for a, x in self.hc.terms.items() if (x.get('name') or '').startswith('wd-deps')]
        self.assertTrue(deps)
        for d in deps:  # dependency installs sit in a tab of the session's space
            self.assertEqual(self.hc.terms[d]['labels']['herdr.tab'], place['deps_tab'])
        renames = read(self.herdr_log).decode().splitlines()
        self.assertIn(f'do space.rename --id spark/{place["space"]} --name daily ({wd.local_name()})', renames)
        self.assertIn(f'do tab.rename --id spark/{place["tab"]} --name reviews', renames)
        self.assertIn(f'do tab.rename --id spark/{place["deps_tab"]} --name deps', renames)

    def test_a_hung_herdr_app_does_not_hold_up_the_handover(self):
        proj = self.make_repo('proj')
        self.claude_session(proj)
        self.hc.terms['t1']['where'] = 'daily / reviews'
        write(wd.HERDR_APP, '#!/bin/sh\nsleep 30\n', 0o755)
        t = time.time()
        self.assertEqual(wd.go(self.cfg, ['t1'], hc=self.hc), 0)
        self.assertLess(time.time() - t, 30)  # retries without a deadline took minutes; CI runners are slow
        self.assertEqual(wd.load_session(SID)['owner'], 'remote')

    def test_naming_stops_at_its_deadline(self):
        write(wd.HERDR_APP, '#!/bin/sh\nsleep 30\n', 0o755)
        place = self.hc.place(self.cfg, {'id': SID, 'space': 'daily', 'tab': 'reviews'})
        t = time.time()
        self.hc.name_place(self.cfg, place, [], t + 1)
        self.assertLess(time.time() - t, 4)  # space and tab: one cut-off try each, at most

    def test_hold_goes_into_a_shell_nested_in_the_pane_shell(self):
        agent = self.agent_process()
        inner = self.agent_process()  # stands in for zsh -l run by the pane's zsh -lic
        self.hc.add('t9', pid=999999, foreground={'pid': inner.pid, 'name': 'zsh'})
        wd.finish_local(self.hc, {'id': SID, 'pid': agent.pid, 'local_terminal': 't9'})
        self.assertIn(('send', 't9', f'warpdrive hold {SID}'), self.hc.calls)

    def test_go_and_back(self):
        proj = self.make_repo('proj')
        lib = self.make_repo('lib')
        case_mixed(proj)
        write(os.path.join(proj, '.env'), 'TOKEN=x\n')
        agent, sfile = self.claude_session(proj, extra_lines=[
            {'type': 'assistant', 'message': {'content': [
                {'type': 'tool_use', 'name': 'Edit', 'input': {'file_path': os.path.join(lib, 'a.txt')}}]}}])
        before = fingerprint(proj)

        self.assertEqual(wd.go(self.cfg, ['t1'], hc=self.hc), 0)

        self.assertEqual(fingerprint(proj), before)
        rproj, rlib = self.mirror_of(proj), self.mirror_of(lib)
        self.assertEqual(repo_state(rproj), repo_state(proj))
        self.assertEqual(repo_state(rlib), repo_state(lib))
        self.assertEqual(read(os.path.join(rproj, '.env')), b'TOKEN=x\n')
        rfile = os.path.join(self.rhome, '.claude/projects', wd.slug(os.path.realpath(rproj)), f'{SID}.jsonl')
        self.assertEqual(read(rfile), read(sfile))
        self.assertTrue(os.path.exists(os.path.join(os.path.dirname(rfile), 'memory', 'MEMORY.md')))
        self.assertTrue(os.path.exists(os.path.join(self.rhome, '.claude/file-history', SID, 'v1')))
        trust = json.loads(read(os.path.join(self.rhome, '.claude.json')))
        self.assertTrue(trust['projects'][os.path.realpath(rproj)]['hasTrustDialogAccepted'])
        agent.wait(timeout=2)  # stopped
        self.assertIn(('interrupt', 't1'), self.hc.calls)
        self.assertIn(('send', 't1', f'warpdrive hold {SID}'), self.hc.calls)
        runs = [c[1] for c in self.hc.calls if c[0] == 'run']
        deps = [r for r in runs if 'install-deps' in r[-1]]
        self.assertEqual(len(deps), 2)
        launch = [r for r in runs if '--label' in r][0]
        self.assertIn(f'warpdrive={SID}', launch)
        self.assertNotIn('--keep', launch)  # hold must see the terminal finish when the agent exits
        self.assertEqual(launch[launch.index('--cwd') + 1], rproj)
        self.assertIn('--prompt', launch[-1])
        self.assertIn('hc wait spark/t', launch[-1])
        s = wd.load_session(SID)
        self.assertEqual(s['owner'], 'remote')
        self.assertEqual(s['repos'], [proj, lib])
        repos = wd.load_repos()
        self.assertEqual(repos[proj]['owner'], 'remote')
        self.assertEqual(repos[proj]['sessions'], [SID])
        logged = read(os.path.join(wd.state_dir(), 'warpdrive.log')).decode()
        for phase in ('go: planned', f'go: synced {proj}', 'placed', 'started on spark', 'stopped here'):
            self.assertIn(phase, logged)

        # A second go refuses: the remote owns it.
        agent2, _ = self.claude_session(proj)
        self.assertEqual(wd.go(self.cfg, ['t1'], hc=self.hc), 1)
        self.assertIsNone(agent2.poll())

        # The remote agent works, then we bring it back.
        remote_edit(rproj)
        with open(rfile, 'a') as f:
            f.write(json.dumps({'type': 'assistant', 'message': {'content': 'done on spark'}}) + '\n')
        write(os.path.join(os.path.dirname(rfile), 'memory', 'MEMORY.md'), 'remember more\n')
        rt = s['remote_terminal']
        self.hc.terms[rt]['status']['state'] = 'working'
        self.assertEqual(wd.back(self.cfg, [SID[:8]], hc=self.hc), 0)

        self.assertEqual(repo_state(proj), repo_state(rproj))
        self.assertEqual(read(sfile), read(rfile))
        self.assertEqual(read(os.path.join(os.path.dirname(sfile), 'memory', 'MEMORY.md')), b'remember more\n')
        self.assertTrue(os.listdir(os.path.join(self.lhome, '.local/state/warpdrive/backups')))
        self.assertIn(('kill', rt), self.hc.calls)
        # No hold ran in t1 (only a shell), so the session was started in a new local terminal.
        self.assertTrue(any(c[0] == 'run' and '--on' not in c[1] and f'claude --resume {SID}' in c[1][-1]
                            for c in self.hc.calls))
        s = wd.load_session(SID)
        self.assertEqual(s['owner'], 'local')
        local_run = [c[1] for c in self.hc.calls if c[0] == 'run' and '--on' not in c[1]][-1]
        self.assertIn('while you were working', local_run[-1])
        self.assertEqual(wd.load_repos()[proj]['owner'], 'local')
        # Bringing back a local session is refused.
        self.assertEqual(wd.back(self.cfg, [SID], hc=self.hc), 1)

    def test_back_waits_for_a_hold_that_starts_late(self):
        self.hc.add('t1', pid=999999)
        s = {'id': SID, 'local_terminal': 't1'}

        def start_hold():
            time.sleep(0.3)
            write(wd.hold_file(SID), f'{os.getpid()}\n{wd.pid_started(os.getpid())}\n')
        threading.Thread(target=start_hold).start()
        with mock.patch.object(wd, 'HOLD_START_WAIT', 3):
            wd.resume_here(wd.load_config(), self.hc, s, self.hc)
        self.assertFalse([c for c in self.hc.calls if c[0] == 'run'], 'the hold resumes it: no second agent')

    def test_launch_failure_rolls_back(self):
        proj = self.make_repo('proj')
        agent, _ = self.claude_session(proj, working=False)
        self.hc.start_state = 'finished'
        self.assertEqual(wd.go(self.cfg, ['t1'], hc=self.hc), 1)
        self.assertIsNone(agent.poll(), 'the local agent keeps running')
        self.assertFalse([c for c in self.hc.calls if c[0] == 'send'])
        self.assertEqual(wd.load_session(SID)['owner'], 'local')
        self.assertEqual(wd.load_repos(), {})
        # Both remote terminals (agent and deps) ended at start: removed, never kept or killed (hc refuses keep).
        self.assertEqual(sorted(c[1] for c in self.hc.calls if c[0] == 'rm'), ['spark/t101', 'spark/t102'])
        self.assertFalse([c for c in self.hc.calls if c[0] in ('keep', 'kill')])
        self.assertEqual(g(proj, 'for-each-ref', 'refs/warpdrive/base'), '', 'no pin left for a failed handover')

    def test_blocked_start_logs_the_screen_and_rolls_back(self):
        proj = self.make_repo('proj')
        agent, _ = self.claude_session(proj, working=False)
        self.hc.start_status = 'blocked'
        self.assertEqual(wd.go(self.cfg, ['t1'], hc=self.hc), 1)
        self.assertIsNone(agent.poll(), 'the local agent keeps running')
        self.assertEqual(wd.load_session(SID)['owner'], 'local')
        logged = read(os.path.join(wd.state_dir(), 'warpdrive.log')).decode()
        self.assertIn('spark/t102 was waiting for an answer at start (a trust, login or other dialog); its screen:\n'
                      'screen of spark/t102\n', logged)
        self.assertNotIn('hc attach', logged, 'the rollback removes the terminal, so nothing is left to attach to')
        self.assertLess(self.hc.calls.index(('read', 'spark/t102')), self.hc.calls.index(('rm', 'spark/t102')))

    def test_start_failed_keeps_the_last_30_lines_or_says_it_could_not_read(self):
        self.hc.add('spark/t9', screen='\n'.join(f'line {i}' for i in range(40)) + '\n\n')
        with self.assertRaisesRegex(wd.WdError, r'^spark/t9 broke; its screen is in the warpdrive log$'):
            wd.start_failed(self.hc, 'spark/t9', 'broke')
        logged = read(os.path.join(wd.state_dir(), 'warpdrive.log')).decode()
        self.assertIn('spark/t9 broke; its screen:\nline 10\n', logged)
        self.assertNotIn('line 9\n', logged)
        with self.assertRaisesRegex(wd.WdError, r'^spark/t8 ended; see the warpdrive log$'):
            wd.start_failed(self.hc, 'spark/t8', 'ended')
        self.assertIn('spark/t8 ended; could not read its screen: hc read spark/t8: no terminal',
                      read(os.path.join(wd.state_dir(), 'warpdrive.log')).decode())

    def probe(self, **hc_state):
        """doctor --launch's checks, with the fake hc starting agents as hc_state says."""
        for k, v in hc_state.items():
            setattr(self.hc, k, v)
        lines = []
        wd.probe_launch(self.cfg, self.remote, self.hc, {'claude': '1.0', 'codex': '1.0'},
                        lambda good, what, fix=None, warn=False: lines.append((good, what, fix)))
        return lines

    def test_launch_probe_starts_each_agent_fresh_in_one_trusted_folder_and_closes_it(self):
        self.assertEqual([(good, what) for good, what, _ in self.probe()],
                         [(True, 'claude starts cleanly on spark'), (True, 'codex starts cleanly on spark')])
        folder = os.path.join(self.rhome, '.local/state/warpdrive/probe')
        runs = [c[1] for c in self.hc.calls if c[0] == 'run']
        self.assertEqual([r[r.index('--cwd') + 1] for r in runs], [folder, folder])
        self.assertIn('--agent claude-code', runs[0][-1])
        self.assertIn('--agent codex', runs[1][-1])
        for r in runs:  # a fresh session, and no prompt: nothing costs tokens
            self.assertNotIn('--id', r[-1])
            self.assertNotIn('--prompt', r[-1])
        trust = json.loads(read(os.path.join(self.rhome, '.claude.json')))
        self.assertTrue(trust['projects'][folder]['hasTrustDialogAccepted'])
        self.assertEqual(self.hc.terms, {})
        self.assertEqual([c[1] for c in self.hc.calls if c[0] == 'kill'], ['spark/t101', 'spark/t102'])

    def test_launch_probe_reports_why_with_the_screen_and_closes_it(self):
        for state, status, why in (('live', 'blocked', 'was waiting for an answer at start'),
                                   ('finished', 'idle', 'ended at start'),
                                   ('live', 'starting', 'showed no running agent within 0 s')):
            with self.subTest(why), mock.patch.object(wd, 'START_WAIT', 0):
                lines = self.probe(start_state=state, start_status=status)
                self.assertEqual(len(lines), 2)
                for good, what, fix in lines:
                    self.assertFalse(good)
                    self.assertIn(why, what)
                    self.assertIn('\n      | screen of spark/t', what)
                    self.assertIn('answer what it asks', fix)
                self.assertEqual(self.hc.terms, {}, 'every probe terminal is removed')

    def test_launch_probe_closes_the_terminal_on_ctrl_c(self):
        with mock.patch.object(wd, 'wait_started', side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.probe()
        self.assertEqual(self.hc.terms, {})
        self.assertEqual([c[1] for c in self.hc.calls if c[0] == 'run'][1:], [], 'codex never starts')

    def test_plain_doctor_probes_launch_only_when_versions_changed_since_the_last_clean_check(self):
        r = {'version': wd.VERSION, 'versions': {'claude': '1.0', 'codex': None}}
        fail = lambda cfg, remote, hc, versions, check: check(False, 'claude starts cleanly on spark')
        with mock.patch.object(wd, 'doctor_remote', return_value=r), mock.patch.object(wd, 'probe_launch') as probe:
            wd.doctor(self.cfg, hc=self.hc, auto=False)  # the menu bar app: says it is due, starts nothing
            self.assertEqual(probe.call_count, 0)
            self.assertIn('the launch check is due on spark', sys.stdout.getvalue())
            wd.doctor(self.cfg, hc=self.hc)  # never checked: it checks
            self.assertEqual(probe.call_count, 1)
            self.assertIn('no launch check yet on spark, so doctor runs it', sys.stdout.getvalue())
            rec = json.loads(read(os.path.join(wd.state_dir(), 'launch.json')))['spark']
            seen = dict(r['versions'], config=[['claude-code', 'codex'], 'default', True])
            self.assertEqual((rec['versions'], rec['warpdrive']), (seen, wd.VERSION))
            wd.doctor(self.cfg, hc=self.hc)  # nothing changed: a note, no check
            self.assertEqual(probe.call_count, 1)
            self.assertIn(f'the launch check last passed on spark at {rec["at"]}', sys.stdout.getvalue())
            wd.doctor(self.cfg, hc=self.hc, launch=True)  # asked: it checks anyway
            self.assertEqual(probe.call_count, 2)
            r['versions'] = {'claude': '1.1', 'codex': None}  # Claude Code updated itself
            probe.side_effect = fail
            self.assertEqual(wd.doctor(self.cfg, hc=self.hc), 1)
            self.assertEqual(probe.call_count, 3)
            self.assertIn('versions changed since the launch check last passed', sys.stdout.getvalue())
            self.assertNotIn('spark', json.loads(read(os.path.join(wd.state_dir(), 'launch.json'))))
            wd.doctor(self.cfg, hc=self.hc)  # a failed check is not a pass: it checks again
            self.assertEqual(probe.call_count, 4)
            with mock.patch.object(wd, 'VERSION', '9.9.9'):  # a new warpdrive can bring a new prompt too
                r['version'] = '9.9.9'
                probe.side_effect = None
                wd.doctor(self.cfg, hc=self.hc)
                wd.doctor(self.cfg, hc=self.hc)
                self.assertEqual(probe.call_count, 5)
        self.assertNotIn('hint:', sys.stdout.getvalue())

    def test_doctor_on_linux_reports_what_the_lid_watcher_says(self):
        self.cfg['remotes'][0]['ssh'] = 'spark'  # with a "local" remote doctor skips this machine's checks
        with mock.patch.object(wd, 'doctor_remote', return_value=None), \
                mock.patch.object(wd, 'host_kind', return_value='linux'), mock.patch.object(wd.sys, 'platform', 'linux'):
            wd.doctor(self.cfg, hc=mock.MagicMock())
            self.assertIn('warn  lid watcher installed\n      fix: run ./install.sh', sys.stdout.getvalue())
            write(os.path.join(self.lhome, '.local/share/warpdrive/lidwatch.py'),
                  'print(\'[[true, "has a lid", "x"], [false, "holds the lock", "log in"]]\')')
            self.assertEqual(wd.doctor(self.cfg, hc=mock.MagicMock()), 0)
        self.assertIn('ok    has a lid\nwarn  holds the lock\n      fix: log in\n', sys.stdout.getvalue())

    def test_linux_notifications_do_not_hold_up_a_move(self):
        fake = os.path.join(self.tmp, 'fakenotify')
        write(os.path.join(fake, 'notify-send'), f'#!/bin/sh\necho "$*" > {self.tmp}/sent\nexec sleep 60\n', 0o755)
        t0 = time.time()
        with mock.patch.dict(os.environ, {'PATH': fake + ':' + os.environ['PATH']}), \
                mock.patch.object(wd.sys, 'platform', 'linux'):
            wd.notify({'notify': True}, 'moved')
        self.assertLess(time.time() - t0, 30)
        self.assertEqual(read(os.path.join(self.tmp, 'sent')), b'--app-name=warpdrive warpdrive moved\n')

    def test_dvc_cache_is_skipped_unless_tracked_files_link_into_it(self):
        repo = self.make_repo('dvc')
        write(os.path.join(repo, '.gitignore'), '/model.onnx\n')
        write(os.path.join(repo, '.dvc/.gitignore'), '/cache\n/tmp\n')
        write(os.path.join(repo, '.dvc/config'), "[core]\n    remote = s3\n")
        write(os.path.join(repo, '.dvc/cache/files/md5/ab/cdef'), 'weights')
        write(os.path.join(repo, 'model.onnx'), 'weights')
        files, dropped = wd.ignored_manifest(repo, wd.REGENERABLE, 10)
        self.assertEqual(sorted(files), ['model.onnx'])
        self.assertIn('.dvc/cache/', dropped)
        write(os.path.join(repo, '.dvc/config.local'), '[cache]\n    type = symlink\n')
        files, _ = wd.ignored_manifest(repo, wd.REGENERABLE, 10)
        self.assertIn('.dvc/cache/files/md5/ab/cdef', files)

    def test_account_detection_and_stale_pid(self):
        proj = self.make_repo('proj')
        agent, _ = self.claude_session(proj, account_dir='.claude-personal')
        s = wd.resolve(self.cfg, self.hc, 't1')
        self.assertEqual((s['id'], s['account'], s['pid']), (SID, 'personal', agent.pid))
        f = os.path.join(self.lhome, '.claude-personal/sessions', f'{agent.pid}.json')
        d = json.loads(read(f))
        d['procStart'] = 'Mon Jan  1 00:00:00 2001'
        write(f, json.dumps(d))
        with self.assertRaisesRegex(wd.WdError, 'no live Claude session'):
            wd.resolve(self.cfg, self.hc, 't1')

    def test_two_sessions_under_one_terminal_is_refused(self):
        shell = subprocess.Popen(['sh', '-c', 'sleep 300 & sleep 300 & wait'])
        deadline = time.time() + 5
        while len(wd.descendants(shell.pid)) < 2 and time.time() < deadline:
            time.sleep(0.05)
        kids = wd.descendants(shell.pid)
        self.addCleanup(lambda: (shell.kill(), shell.wait(), [os.kill(k, 9) for k in kids]))
        for i, pid in enumerate(wd.descendants(shell.pid)):
            write(os.path.join(self.lhome, '.claude/sessions', f'{pid}.json'),
                  json.dumps({'pid': pid, 'sessionId': f'{i}' * 8 + SID[8:], 'cwd': self.work}))
        self.hc.add('t1', pid=shell.pid, foreground={'pid': shell.pid}, status={'app': 'claude-code', 'state': 'idle'})
        with self.assertRaisesRegex(wd.WdError, 'several Claude sessions'):
            wd.resolve(self.cfg, self.hc, 't1')

    def test_placement_uses_remote_realpath(self):
        proj = self.make_repo('proj')
        os.makedirs(os.path.join(self.mirror, 'real'))
        os.symlink(os.path.join(self.mirror, 'real'), self.mirror_of(proj))
        self.claude_session(proj, working=False)
        self.assertEqual(wd.go(self.cfg, ['t1'], hc=self.hc), 0)
        real = os.path.join(self.mirror, 'real')
        self.assertTrue(os.path.exists(os.path.join(self.rhome, '.claude/projects', wd.slug(real), f'{SID}.jsonl')))
        self.assertTrue(os.path.exists(os.path.join(real, 'a.txt')))

    def test_codex_rollout_is_rewritten_both_ways(self):
        proj = self.make_repo('proj')
        agent = self.agent_process()
        rel = f'2026/11/30/rollout-2026-11-30T09-00-00-{CODEX_ID}.jsonl'
        lfile = os.path.join(self.lhome, '.codex/sessions', rel)
        lines = [{'type': 'session_meta', 'payload': {'id': CODEX_ID, 'cwd': proj}},
                 {'type': 'response_item', 'payload': {'type': 'function_call',
                                                       'arguments': json.dumps({'workdir': proj})}}]
        write(lfile, ''.join(json.dumps(x) + '\n' for x in lines))
        self.hc.add('t1', pid=999999, foreground={'pid': agent.pid, 'cwd': proj}, cwd=proj,
                    status={'app': 'codex', 'state': 'idle'})
        self.assertEqual(wd.go(self.cfg, ['t1'], hc=self.hc), 0)
        rfile = os.path.join(self.rhome, '.codex/sessions', rel)
        text = read(rfile).decode()
        self.assertNotIn(proj, text)
        self.assertIn(self.mirror_of(proj), text)
        with open(rfile, 'a') as f:
            f.write(json.dumps({'type': 'event', 'payload': {'cwd': self.mirror_of(proj)}}) + '\n')
        self.assertEqual(wd.back(self.cfg, [CODEX_ID], hc=self.hc), 0)
        back = read(lfile).decode()
        self.assertNotIn(self.mirror, back)
        self.assertEqual(back.count(proj), 3)

    def test_plain_dir_return_with_conflicts(self):
        notes = os.path.join(self.work, 'notes')
        for n in ('f1', 'f2', 'f4'):
            write(os.path.join(notes, n), f'{n} local\n')
        write(os.path.join(notes, 'node_modules/x'), 'junk\n')
        self.claude_session(notes, working=False)
        self.assertEqual(wd.go(self.cfg, ['t1'], hc=self.hc), 0)
        rnotes = self.mirror_of(notes)
        self.assertEqual(sorted(os.listdir(rnotes)), ['f1', 'f2', 'f4'])
        write(os.path.join(rnotes, 'f1'), 'f1 remote\n')
        write(os.path.join(rnotes, 'f2'), 'f2 remote\n')
        write(os.path.join(rnotes, 'f3'), 'f3 remote\n')
        os.remove(os.path.join(rnotes, 'f4'))
        write(os.path.join(notes, 'f2'), 'f2 changed here too\n')
        self.assertEqual(wd.back(self.cfg, [SID], hc=self.hc), 0)
        self.assertEqual(read(os.path.join(notes, 'f1')), b'f1 remote\n')
        self.assertEqual(read(os.path.join(notes, 'f2')), b'f2 changed here too\n')
        self.assertEqual(read(os.path.join(notes, f'f2.warpdrive-{SID[:8]}')), b'f2 remote\n')
        self.assertEqual(read(os.path.join(notes, 'f3')), b'f3 remote\n')
        self.assertEqual(read(os.path.join(notes, 'f4')), b'f4 local\n')

    def test_hold_brings_back_when_the_remote_agent_ends(self):
        proj = self.make_repo('proj')
        self.claude_session(proj, working=False)
        self.assertEqual(wd.go(self.cfg, ['t1'], hc=self.hc), 0)
        rt = wd.load_session(SID)['remote_terminal']
        self.addCleanup(os.chdir, os.getcwd())
        self.hc.on_attach = lambda t: self.hc.terms[t].update(state='finished')

        class Exec(Exception):
            pass

        with mock.patch.object(wd.os, 'execvpe', side_effect=Exec) as ex:
            with self.assertRaises(Exec):
                wd.hold(self.cfg, SID[:8], hc=self.hc)
        self.assertIn(('attach', rt), self.hc.calls)
        self.assertEqual(ex.call_args[0][1], ['claude', '--resume', SID])
        self.assertEqual(wd.load_session(SID)['owner'], 'local')
        self.assertFalse([c for c in self.hc.calls if c[0] == 'run' and '--on' not in c[1]], 'hold resumes it')

    def test_hold_waits_out_a_lock_held_by_another_back(self):
        proj = self.make_repo('proj')
        self.claude_session(proj, working=False)
        self.assertEqual(wd.go(self.cfg, ['t1'], hc=self.hc), 0)
        self.addCleanup(os.chdir, os.getcwd())
        self.hc.on_attach = lambda t: self.hc.terms[t].update(state='finished')

        real_locked, seen = wd.locked, []

        def busy(timeout=120):
            if seen:
                return real_locked(timeout)
            seen.append(1)
            # lid open's back --all holds the lock past the timeout, and brings the session back meanwhile
            wd.back(self.cfg, [SID], hc=self.hc)
            raise wd.WdError('another warpdrive command still holds the lock')

        class Exec(Exception):
            pass

        with mock.patch.object(wd, 'locked', side_effect=busy), \
                mock.patch.object(wd.os, 'execvpe', side_effect=Exec) as ex:
            with self.assertRaises(Exec):
                wd.hold(self.cfg, SID, hc=self.hc)
        self.assertEqual(ex.call_args[0][1], ['claude', '--resume', SID])

    def test_hold_resumes_only_under_the_lock(self):
        # back holds the lock while it decides whether to start a new local terminal; hold must decide
        # under the same lock, or both start the agent.
        proj = self.make_repo('proj')
        self.claude_session(proj, working=False)
        self.assertEqual(wd.go(self.cfg, ['t1'], hc=self.hc), 0)
        s = wd.load_session(SID)
        s['owner'] = 'local'
        wd.save_session(s)
        self.addCleanup(os.chdir, os.getcwd())

        class Exec(Exception):
            pass

        def at_exec(*a):
            with open(os.path.join(wd.state_dir(), 'lock'), 'a+') as f:
                try:
                    fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    fcntl.flock(f, fcntl.LOCK_UN)
                    held = False
                except BlockingIOError:
                    held = True
            raise Exec(held)

        with mock.patch.object(wd.os, 'execvpe', side_effect=at_exec):
            with self.assertRaises(Exec) as cm:
                wd.hold(self.cfg, SID, hc=self.hc)
        self.assertTrue(cm.exception.args[0], 'the lock is held when hold starts the agent')

    def test_lid(self):
        self.assertEqual(wd.lid(self.cfg, 'closed', True, hc=self.hc), 0)
        self.assertEqual(self.hc.calls, [])
        self.assertEqual(json.loads(read(os.path.join(wd.state_dir(), 'lid.json')))['state'], 'closed')
        proj = self.make_repo('proj')
        self.claude_session(proj, working=False)
        self.assertEqual(wd.lid(self.cfg, 'closed', False, hc=self.hc), 0)  # idle: stays here
        self.assertIsNone(wd.load_session(SID))
        next(x for x in self.hc.terms.values() if x.get('status'))['status']['state'] = 'working'
        self.assertEqual(wd.lid(self.cfg, 'closed', False, hc=self.hc), 0)
        self.assertEqual(wd.load_session(SID)['trigger'], 'lid')
        self.assertEqual(wd.lid(self.cfg, 'open', False, hc=self.hc), 0)
        self.assertEqual(wd.load_session(SID)['owner'], 'local')

    def lid_handover(self):
        proj = self.make_repo('proj')
        self.claude_session(proj)
        self.assertEqual(wd.lid(self.cfg, 'closed', False, hc=self.hc), 0)
        s = wd.load_session(SID)
        self.assertEqual(s['trigger'], 'lid')
        return s

    def typed_on_remote(self, s, text, delay=5):
        at = time.strftime('%Y-%m-%dT%H:%M:%S.000Z', time.gmtime(time.time() + delay))
        with open(s['remote_session_file'], 'a') as f:
            f.write(json.dumps({'type': 'user', 'timestamp': at, 'message': {'role': 'user', 'content': text}}) + '\n')

    def test_a_session_used_on_the_remote_stays_there_when_the_lid_opens(self):
        s = self.lid_handover()
        self.typed_on_remote(s, 'approve both')
        self.assertEqual(wd.lid(self.cfg, 'open', False, hc=self.hc), 0)
        s = wd.load_session(SID)
        self.assertEqual((s['owner'], s['trigger']), ('remote', 'manual'))  # later lid opens leave it too
        self.assertIn('stays on spark', s['history'][-1]['event'])
        self.assertEqual(wd.back(self.cfg, [SID], hc=self.hc), 0)  # the menu still brings it back
        self.assertEqual(wd.load_session(SID)['owner'], 'local')

    def test_harness_notes_on_the_remote_do_not_count_as_use(self):
        s = self.lid_handover()
        self.typed_on_remote(s, '<task-notification>done</task-notification>')
        self.assertEqual(wd.lid(self.cfg, 'open', False, hc=self.hc), 0)
        self.assertEqual(wd.load_session(SID)['owner'], 'local')

    def test_stay_if_used_remotely_off_brings_it_back(self):
        s = self.lid_handover()
        self.typed_on_remote(s, 'approve both')
        self.cfg['stay_if_used_remotely'] = False
        self.assertEqual(wd.lid(self.cfg, 'open', False, hc=self.hc), 0)
        self.assertEqual(wd.load_session(SID)['owner'], 'local')

    def test_waiting_for_the_remote_gives_each_try_only_the_time_left(self):
        calls = []

        def stalls(args, input=None, timeout=wd.NET_TIMEOUT):
            calls.append(timeout)
            raise wd.WdError('no answer')
        remote = wd.Remote(self.cfg)
        with mock.patch.object(remote, 'run', stalls):
            self.assertFalse(wd.wait_for_remote(remote, limit=0.3, every=0.1))
        self.assertTrue(calls and all(t <= 1 for t in calls))

    def test_a_remote_that_answers_but_fails_counts_as_reachable(self):
        e = wd.WdError('remote info on spark failed: python3: not found')
        e.exit = 127
        remote = wd.Remote(self.cfg)
        with mock.patch.object(remote, 'run', side_effect=e):
            self.assertTrue(wd.wait_for_remote(remote, limit=0.3, every=0.1))

    def test_lid_open_with_the_remote_unreachable_asks_to_try_again(self):
        self.lid_handover()
        quick = functools.partial(wd.wait_for_remote, limit=1.5, every=0.05)  # a reachable remote must answer in time on a busy machine
        with mock.patch.object(wd.Remote, 'run', side_effect=wd.WdError('ssh: connect timed out')), \
                mock.patch.object(wd, 'wait_for_remote', quick):
            self.assertEqual(wd.lid(self.cfg, 'open', False, hc=self.hc), wd.EXIT_RETRY)
        self.assertEqual(wd.load_session(SID)['owner'], 'remote')
        self.assertFalse([c for c in self.hc.calls if c[0] in ('interrupt', 'kill') and '/' in c[1]])



    def test_list(self):
        proj = self.make_repo('proj')
        self.claude_session(proj, working=False)
        self.claude_session(proj, working=False, sid=self.SID2, term='t2')
        self.hc.terms['t1']['where'] = 'daily / infosec'
        self.hc.terms['t2']['where'] = 'daily / pr-jump'
        self.hc.add('t3', status=None, where='daily / pr-jump')  # a plain shell
        self.hc.add('t4', name='wd-deps-x', status={'app': 'claude-code', 'state': 'idle'})
        self.assertEqual(wd.go(self.cfg, ['t1'], hc=self.hc), 0)
        out = wd.listing(self.cfg, hc=self.hc)
        self.assertEqual(out['remote'], {'name': 'spark', 'hc_machine': 'spark'})
        self.assertEqual(out['lid'], {'paused': False, 'state': 'unknown'})
        rt = wd.load_session(SID)['remote_terminal']
        self.assertEqual(out['away'], [{
            'id': SID, 'harness': 'herdr', 'agent': 'claude-code', 'account': 'default', 'space': 'daily', 'tab': 'infosec',
            'local_terminal': 't1', 'remote_terminal': rt, 'remote_status': 'idle',
            'handed_at': wd.load_session(SID)['handed_at'], 'trigger': 'manual', 'cwd': proj, 'remote': 'spark',
            'not_copied': []}])
        # t1 still shows claude-code in the fake, but its session is away; t3 runs no agent; t4 is ours
        self.assertEqual(out['here'], [{'space': 'daily', 'tab': 'pr-jump', 'terminal': 't2', 'agent': 'claude-code',
                                        'status': 'idle', 'cwd': proj}])
        self.assertIsNone(out['hc_error'])
        self.hc.terms[rt]['state'] = 'finished'
        self.assertIsNone(wd.listing(self.cfg, hc=self.hc)['away'][0]['remote_status'])

    def test_show_focuses_the_remote_terminal_in_herdr(self):
        s = {'id': SID, 'remote_terminal': 'spark/t5'}
        with mock.patch.object(wd, 'open_app') as opened:
            self.hc.show(s)
            self.assertEqual(read(self.herdr_log), b'do agent.focus --terminal spark/t5\n')
            write(wd.HERDR_APP, '#!/bin/sh\necho no running terminal; exit 1\n', 0o755)
            self.assertRaisesRegex(wd.HcError, 'did not show spark/t5: no running terminal', self.hc.show, s)
            os.unlink(wd.HERDR_APP)
            self.assertRaisesRegex(wd.WdError, 'not found on PATH', self.hc.show, s)
            self.assertEqual(opened.mock_calls, [mock.call('Herdr')] * 3, 'Herdr comes to the front all the same')
            self.assertRaisesRegex(wd.HcError, 'run warpdrive back', self.hc.show, dict(s, remote_terminal=None))

    def test_list_names_the_harness_of_each_session(self):
        wd.save_session({'id': SID, 'owner': 'remote', 'remote_terminal': 'spark/t5'})  # from before 0.19
        wd.save_session({'id': SID[:-1] + '0', 'owner': 'remote', 'remote_terminal': 'spark/wd-1', 'harness': 'rex'})
        out = wd.listing(self.cfg, hc=self.hc)
        self.assertEqual((out['harness'], sorted(a['harness'] for a in out['away'])), ('herdr', ['herdr', 'rex']))

    def test_list_gives_what_an_away_session_left_behind(self):
        notes = os.path.join(self.work, 'notes')
        write(os.path.join(notes, 'data.bin'), b'x' * (2 << 20))
        self.claude_session(notes, working=False)
        self.cfg['max_plain_dir_mb'] = 1
        self.assertEqual(wd.go(self.cfg, ['t1'], hc=self.hc), 0)
        self.assertEqual(wd.listing(self.cfg, hc=self.hc)['away'][0]['not_copied'], [notes])

    def test_list_without_hc_or_with_a_bad_session_file(self):
        proj = self.make_repo('proj')
        self.claude_session(proj, working=False)
        self.assertEqual(wd.go(self.cfg, ['t1'], hc=self.hc), 0)
        write(os.path.join(wd.sessions_dir(), self.SID2 + '.json'), '{"cut short')
        write(os.path.join(wd.sessions_dir(), self.SID3 + '.json'), 'null')
        with self.assertRaises(ValueError):
            wd.all_sessions()  # go and back still stop on a bad file
        with mock.patch.object(self.hc, 'ls', side_effect=wd.HcError('hc ls: daemon not running')):
            out = wd.listing(self.cfg, hc=self.hc)
        self.assertEqual(out['hc_error'], 'hc ls: daemon not running')
        self.assertEqual([(a['id'], a['remote_status']) for a in out['away']], [(SID, None)])
        self.assertEqual(out['here'], [])
        self.assertIn('unreadable, skipped', read(os.path.join(wd.state_dir(), 'warpdrive.log')).decode())

    def test_go_space(self):
        proj = self.make_repo('proj')
        for sid, t, where in ((SID, 't1', 'a / x'), (self.SID2, 't2', 'a / y'), (self.SID3, 't3', 'b / x')):
            self.claude_session(proj, working=False, sid=sid, term=t)
            self.hc.terms[t]['where'] = where
        with self.assertRaisesRegex(wd.WdError, 'no agent terminals here in space c'):
            wd.go(self.cfg, space='c', hc=self.hc)
        with self.assertRaises(wd.WdError):
            wd.go(self.cfg, ['t1'], space='a', hc=self.hc)
        self.assertEqual(wd.go(self.cfg, space='a', hc=self.hc), 0)
        self.assertEqual([(wd.load_session(x) or {}).get('owner') for x in (SID, self.SID2, self.SID3)],
                         ['remote', 'remote', None])
        self.assertEqual(wd.load_session(self.SID2)['tab'], 'y')

    def test_sessions_in_one_folder_copy_its_memory_one_at_a_time(self):
        proj = self.make_repo('proj')
        for sid, t in ((SID, 't1'), (self.SID2, 't2')):
            self.claude_session(proj, working=False, sid=sid, term=t)
        busy, worst, guard, real = collections.Counter(), [0], threading.Lock(), wd.Remote.rsync

        def slow_rsync(remote, args):
            dst = args[-1]
            with guard:
                busy[dst] += 1
                worst[0] = max(worst[0], busy[dst])
            try:
                time.sleep(0.3)
                return real(remote, args)
            finally:
                with guard:
                    busy[dst] -= 1
        with mock.patch.object(wd.Remote, 'rsync', slow_rsync):
            self.assertEqual(wd.go(self.cfg, ['t1', 't2'], hc=self.hc), 0)
        self.assertEqual(worst[0], 1)

    def test_events_hide_credentials(self):
        s = {'id': SID}
        wd.event(s, 'clone of https://me:tok3n@github.com/o/r failed')
        self.assertNotIn('tok3n', json.dumps(s))
        self.assertNotIn('tok3n', read(wd.events_path()).decode())

    def test_history(self):
        self.assertEqual(wd.history(5), [])
        proj = self.make_repo('proj')
        self.claude_session(proj, working=False)
        self.hc.terms['t1']['where'] = 'daily / infosec'
        self.assertEqual(wd.go(self.cfg, ['t1'], hc=self.hc), 0)
        with open(wd.events_path(), 'a') as f:
            f.write('{"cut short')
        self.assertEqual(wd.back(self.cfg, [SID], hc=self.hc), 0)
        h = wd.history(50)
        self.assertEqual([(e['id'], e['space'], e['tab']) for e in h], [(SID, 'daily', 'infosec')] * len(h))
        self.assertEqual([e['event'].split()[0] for e in h], ['resumed', 'brought', 'handed'], h)
        self.assertTrue(h[-1]['event'].startswith('handed over to spark'))
        self.assertEqual(set(h[0]), {'at', 'id', 'event', 'space', 'tab'})
        self.assertEqual(wd.history(1), h[:1])
        out = io.StringIO()
        with mock.patch('sys.stdout', out):
            self.assertEqual(wd.main(['history', '--json', '--limit', '1']), 0)
        self.assertEqual(json.loads(out.getvalue()), h[:1])
        with open(wd.events_path(), 'a') as f:
            f.write('null\n[1]\n')  # valid JSON but not an event: the app would drop the whole list
        self.assertEqual(wd.history(50), h)

    def test_events_file_rotates(self):
        s = {'id': SID}
        with mock.patch.object(wd, 'EVENTS_MAX', 300):
            for i in range(10):
                wd.event(s, f'event {i}')
        self.assertLessEqual(os.path.getsize(wd.events_path()), 300 + 200)
        self.assertTrue(os.path.exists(wd.events_path() + '.1'))
        self.assertFalse(os.path.exists(wd.events_path() + '.2'))
        self.assertEqual(wd.history(1)[0]['event'], 'event 9')

    def test_pause_stops_the_lid(self):
        proj = self.make_repo('proj')
        self.claude_session(proj, working=True)
        self.assertEqual(wd.main(['pause']), 0)
        self.assertEqual(wd.lid(self.cfg, 'closed', False, hc=self.hc), 0)
        self.assertIsNone(wd.load_session(SID))
        self.assertEqual(wd.listing(self.cfg, hc=self.hc)['lid'], {'paused': True, 'state': 'closed'})
        self.assertEqual(wd.main(['resume']), 0)
        self.assertEqual(wd.main(['resume']), 0)  # already on: still fine
        self.assertEqual(wd.lid(self.cfg, 'closed', False, hc=self.hc), 0)
        self.assertEqual(wd.load_session(SID)['owner'], 'remote')
        self.assertFalse(wd.listing(self.cfg, hc=self.hc)['lid']['paused'])

    def test_two_sessions_in_one_repo_back_all(self):
        proj = self.make_repo('proj')
        self.claude_session(proj, working=False)
        self.claude_session(proj, working=False, sid=self.SID2, term='t2')
        self.assertEqual(wd.go(self.cfg, ['t1', 't2'], hc=self.hc), 0)
        remote_edit(self.mirror_of(proj))
        self.assertEqual(wd.back(self.cfg, all_=True, hc=self.hc), 0)
        self.assertEqual([wd.load_session(x)['owner'] for x in (SID, self.SID2)], ['local', 'local'])
        self.assertEqual((wd.load_repos()[proj]['owner'], wd.load_repos()[proj]['sessions']), ('local', []))
        write(os.path.join(proj, 'b.txt'), 'newer here\n')
        self.claude_session(proj, working=False, sid=self.SID3, term='t3')
        self.assertEqual(wd.go(self.cfg, ['t3'], hc=self.hc), 0)
        self.assertEqual(read(os.path.join(self.mirror_of(proj), 'b.txt')), b'newer here\n')

    def test_go_interrupted_before_repos_are_saved(self):
        proj = self.make_repo('proj')
        agent, _ = self.claude_session(proj, working=False)
        with mock.patch.object(wd, 'save_repos', side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                wd.go(self.cfg, ['t1'], hc=self.hc)
        self.assertIsNone(agent.poll(), 'the local agent keeps running')
        self.assertFalse([c for c in self.hc.calls if c[0] == 'send'])
        self.assertEqual(wd.load_session(SID)['owner'], 'local')
        self.assertIn(('rm', 'spark/t102'), self.hc.calls)
        # A session whose repo has no record is not "brought back" silently.
        s = wd.load_session(SID)
        s.update(owner='remote', repos=[proj], remote_session_file=os.path.join(self.tmp, 'gone.jsonl'))
        write(s['remote_session_file'], '{}\n')
        wd.save_session(s)
        self.assertEqual(wd.back(self.cfg, [SID], hc=self.hc), 1)
        self.assertEqual(wd.load_session(SID)['owner'], 'remote')

    def test_same_session_from_two_terminals_is_skipped(self):
        proj = self.make_repo('proj')
        agent, _ = self.claude_session(proj, working=False)
        self.hc.add('t2', pid=999999, foreground={'pid': agent.pid, 'cwd': proj}, cwd=proj,
                    status={'app': 'claude-code', 'state': 'idle'})
        self.assertEqual(wd.go(self.cfg, ['t1', 't2'], hc=self.hc), 1)
        self.assertFalse([c for c in self.hc.calls if c[0] in ('run', 'send', 'interrupt')])
        self.assertIsNone(agent.poll())
        self.assertIsNone(wd.load_session(SID))

    def test_codex_fallback_does_not_guess(self):
        proj = self.make_repo('proj')
        agent = self.agent_process()
        time.sleep(1.1)  # rollouts written after the process started (ps start times are whole seconds)
        for n, cid in enumerate([CODEX_ID, CODEX_ID[:-1] + '7']):
            write(os.path.join(self.lhome, '.codex/sessions/2026/11/30', f'rollout-2026-11-30T09-00-0{n}-{cid}.jsonl'),
                  json.dumps({'type': 'session_meta', 'payload': {'id': cid, 'cwd': proj}}) + '\n')
        self.hc.add('t1', pid=999999, foreground={'pid': agent.pid, 'cwd': proj}, cwd=proj,
                    status={'app': 'codex', 'state': 'idle'})
        with self.assertRaisesRegex(wd.WdError, 'cannot tell which Codex rollout'):
            wd.resolve(self.cfg, self.hc, 't1')

    def test_report_dropped_counts_size_drops_with_decimal_caps(self):
        dropped = ['a.bin (over 0.5 MB)', 'b.bin (over 10 MB)', 'c (over the 150.5 MB total)', 'node_modules (regenerable)']
        self.assertEqual(wd.report_dropped('/r', dropped, 'files'), ['/r/a.bin', '/r/b.bin', '/r/c'])

    def test_main_appends_missing_system_dirs_to_path(self):
        with mock.patch.dict(os.environ, {'PATH': '/opt/x:/bin'}):
            with self.assertRaises(SystemExit):
                wd.main(['--version'])
            self.assertEqual(os.environ['PATH'], '/opt/x:/bin:/usr/bin:/usr/sbin:/sbin')
            with mock.patch('sys.stdout', new_callable=io.StringIO):
                wd.main(['remote', 'exists', '/'])
            self.assertEqual(os.environ['PATH'], '/opt/x:/bin:/usr/bin:/usr/sbin:/sbin', 'tool_path adds the rest there')
            with mock.patch('sys.stdout', new_callable=io.StringIO):
                wd.main(['history'])
            self.assertEqual(os.environ['PATH'], '/opt/x:/bin:/usr/bin:/usr/sbin:/sbin:' + wd.expand('~/.local/bin')
                             + ':/opt/homebrew/bin:/usr/local/bin')

    def test_run_names_a_missing_tool_instead_of_a_traceback(self):
        with self.assertRaisesRegex(wd.WdError, 'no-such-tool-xyz: not found on PATH'):
            wd.run(['no-such-tool-xyz'])

    def test_codex_resolves_when_lsof_is_not_on_path(self):
        # The shell that launched the move may lack /usr/sbin; a missing lsof must not crash resolve.
        proj = self.make_repo('proj')
        agent = self.agent_process()
        roll = os.path.join(self.lhome, '.codex/sessions/2026/12/15',
                            f'rollout-2026-12-15T09-00-00-{CODEX_ID}.jsonl')
        write(roll, json.dumps({'type': 'session_meta', 'payload': {'id': CODEX_ID, 'cwd': proj}}) + '\n')
        self.hc.add('t1', pid=999999, foreground={'pid': agent.pid, 'cwd': proj}, cwd=proj,
                    status={'app': 'codex', 'state': 'idle'})
        real_sub = subprocess.run

        def no_lsof(cmd, *a, **k):
            if cmd and cmd[0] == 'lsof':
                raise FileNotFoundError(2, 'No such file or directory', 'lsof')
            return real_sub(cmd, *a, **k)

        with mock.patch.object(subprocess, 'run', side_effect=no_lsof):
            s = wd.resolve(self.cfg, self.hc, 't1')
        self.assertEqual(s['id'], CODEX_ID)
        self.assertEqual(s['local_session_file'], roll)

    def test_codex_resolves_a_resumed_pane_from_the_index(self):
        # A resumed pane's rollout predates its start, so the mtime fallback drops it; the app-server
        # index (state_*.sqlite) still names the file.
        import sqlite3
        proj = self.make_repo('proj')
        roll = os.path.join(self.lhome, '.codex/sessions/2026/11/30', f'rollout-2026-11-30T09-00-00-{CODEX_ID}.jsonl')
        write(roll, json.dumps({'type': 'session_meta', 'payload': {'id': CODEX_ID, 'cwd': proj}}) + '\n')
        agent = self.agent_process()
        os.utime(roll, (1, 1))  # older than the pane's start, so the mtime fallback skips it
        db = os.path.join(self.lhome, '.codex/state_5.sqlite')
        con = sqlite3.connect(db)
        con.execute('CREATE TABLE threads (id TEXT, rollout_path TEXT, cwd TEXT, archived INT, updated_at INT)')
        con.execute('INSERT INTO threads VALUES (?, ?, ?, 0, 1)', (CODEX_ID, roll, proj))
        for n, meta in enumerate(({'thread_source': 'guardian_review'}, {'thread_source': 'subagent'}, {'source': 'exec'})):
            other = roll.replace(CODEX_ID, f'{n}' * 8 + CODEX_ID[8:])  # newer, but none is the terminal's
            write(other, json.dumps({'payload': dict(meta, cwd=proj)}) + '\n')
            os.utime(other, (1, 1))
            con.execute('INSERT INTO threads VALUES (?, ?, ?, 0, 2)', (other, other, proj))
        con.commit()
        con.close()
        self.hc.add('t1', pid=999999, foreground={'pid': agent.pid, 'cwd': proj}, cwd=proj,
                    status={'app': 'codex', 'state': 'idle'})
        s = wd.resolve(self.cfg, self.hc, 't1')
        self.assertEqual(s['id'], CODEX_ID)
        self.assertEqual(s['local_session_file'], roll)

    def test_codex_says_when_the_session_has_not_started(self):
        proj = self.make_repo('proj')
        agent = self.agent_process()
        self.hc.add('t1', pid=999999, foreground={'pid': agent.pid, 'cwd': proj}, cwd=proj,
                    status={'app': 'codex', 'state': 'idle'})
        with self.assertRaisesRegex(wd.WdError, 'no started Codex session'):
            wd.resolve(self.cfg, self.hc, 't1')

    def test_back_when_the_pane_is_not_holding(self):
        proj = self.make_repo('proj')
        self.claude_session(proj, working=False)
        self.assertEqual(wd.go(self.cfg, ['t1'], hc=self.hc), 0)
        real_get = self.hc.get

        def flaky(t):
            if t == 't1':
                raise wd.HcError('hc is restarting')
            return real_get(t)

        with mock.patch.object(self.hc, 'get', side_effect=flaky):
            self.assertEqual(wd.back(self.cfg, [SID], hc=self.hc), 0)
        self.assertEqual(wd.load_session(SID)['owner'], 'local')
        self.assertFalse([c for c in self.hc.calls if c[0] == 'run' and '--on' not in c[1]],
                         'hc could not tell: no second local agent')

    def test_back_leaves_a_terminal_that_is_not_ours(self):
        proj = self.make_repo('proj')
        self.claude_session(proj, working=True)
        self.assertEqual(wd.go(self.cfg, ['t1'], hc=self.hc), 0)
        rt = wd.load_session(SID)['remote_terminal']
        self.hc.terms[rt].update(name='users-own', labels={}, status={'app': 'claude-code', 'state': 'working'})
        self.assertEqual(wd.back(self.cfg, [SID], hc=self.hc), 1)
        self.assertFalse([c for c in self.hc.calls if c[0] in ('interrupt', 'kill', 'keep', 'rm') and c[1] == rt])
        self.assertEqual(wd.load_session(SID)['owner'], 'remote')

    def test_back_failing_after_the_stop_says_so(self):
        proj = self.make_repo('proj')
        self.claude_session(proj, working=False)
        self.assertEqual(wd.go(self.cfg, ['t1'], hc=self.hc), 0)
        shutil.rmtree(os.path.join(self.mirror_of(proj), '.git'))
        self.assertEqual(wd.back(self.cfg, [SID], hc=self.hc), 1)
        s = wd.load_session(SID)
        self.assertEqual((s['owner'], s['remote_terminal']), ('remote', None))
        self.assertTrue(any('stopped' in h['event'] for h in s['history']))
        self.assertIn('not brought back', sys.stdout.getvalue())

    def test_go_keeps_history(self):
        proj = self.make_repo('proj')
        self.claude_session(proj, working=False)
        self.assertEqual(wd.go(self.cfg, ['t1'], hc=self.hc), 0)
        self.assertEqual(wd.back(self.cfg, [SID], hc=self.hc), 0)
        n = len(wd.load_session(SID)['history'])
        self.claude_session(proj, working=False)
        self.assertEqual(wd.go(self.cfg, ['t1'], hc=self.hc), 0)
        self.assertGreater(len(wd.load_session(SID)['history']), n)

    def test_go_refuses_when_a_shared_repo_changed_here(self):
        proj = self.make_repo('proj')
        self.claude_session(proj, working=False)
        self.assertEqual(wd.go(self.cfg, ['t1'], hc=self.hc), 0)
        write(os.path.join(proj, 'a.txt'), 'edited here meanwhile\n')
        wd.save_session(dict(wd.load_session(SID), space='main'))
        agent2, _ = self.claude_session(proj, working=False, sid=self.SID2, term='t2')
        self.assertEqual(wd.go(self.cfg, ['t2'], hc=self.hc), 1)
        s = wd.load_session(self.SID2)
        self.assertEqual(s['owner'], 'local')
        self.assertIn(f'{proj} changed here while session {SID[:8]} (claude-code, space main) still has it on spark; '
                      f'bring it back first: warpdrive back {SID[:8]}', s['history'][-1]['event'])
        self.assertIsNone(agent2.poll())

    def test_go_says_a_folder_over_max_plain_dir_mb_was_not_copied(self):
        notes = os.path.join(self.work, 'notes')
        write(os.path.join(notes, 'data.bin'), b'x' * (2 << 20))
        self.claude_session(notes, working=False)
        self.cfg['max_plain_dir_mb'] = 1
        self.assertEqual(wd.go(self.cfg, ['t1'], hc=self.hc), 0)
        self.assertIn('Moved 1 session to spark; 1 folder not copied (see warpdrive status)', sys.stdout.getvalue())
        self.assertEqual(wd.load_session(SID)['not_copied'], [notes])
        wd.status(self.cfg, False)
        self.assertIn(f'not copied: {notes}', sys.stdout.getvalue())
        self.assertEqual(wd.back(self.cfg, [SID], hc=self.hc), 0)
        self.assertNotIn('not_copied', wd.load_session(SID))

    def test_space_limits_let_a_bigger_folder_through_for_that_space_only(self):
        notes, other = os.path.join(self.work, 'notes'), os.path.join(self.work, 'other')
        for d in (notes, other):
            for i in range(3):
                write(os.path.join(d, f'part{i}.bin'), b'x' * 800_000)  # 2.4 MB in all, each under 1 MB
        self.claude_session(notes, working=False)
        self.claude_session(other, working=False, sid=self.SID2, term='t2')
        self.hc.terms['t1']['where'], self.hc.terms['t2']['where'] = 'data / a', 'web / b'
        self.cfg.update(max_plain_dir_mb=1, space_limits={'data': {'max_plain_dir_mb': 5}})
        self.assertEqual(wd.go(self.cfg, ['t1', 't2'], hc=self.hc), 0)
        self.assertEqual(sorted(os.listdir(self.mirror_of(notes))), ['part0.bin', 'part1.bin', 'part2.bin'])
        self.assertFalse(os.path.exists(os.path.join(self.mirror_of(other), 'part0.bin')))
        self.assertEqual(wd.load_session(SID)['not_copied'], [])
        self.assertEqual(wd.load_session(self.SID2)['not_copied'], [other])
        self.assertIn(f'{other} is over max_plain_dir_mb (1 MB); not copied; raise max_plain_dir_mb, or set it per '
                      'space under space_limits', sys.stdout.getvalue())

    def test_a_plain_dir_comes_back_with_the_limits_it_went_with(self):
        notes = os.path.join(self.work, 'notes')
        write(os.path.join(notes, 'big.bin'), b'x' * 1_500_000)  # over the global max_ignored_file_mb (1)
        self.claude_session(notes, working=False)
        self.hc.terms['t1']['where'] = 'data / a'
        self.cfg['space_limits'] = {'data': {'max_ignored_file_mb': 2}}
        self.assertEqual(wd.go(self.cfg, ['t1'], hc=self.hc), 0)
        write(os.path.join(self.mirror_of(notes), 'big.bin'), b'y' * 1_500_000)
        self.cfg['space_limits'] = {}  # the config changed while the session was away
        self.assertEqual(wd.back(self.cfg, [SID], hc=self.hc), 0)
        self.assertEqual(read(os.path.join(notes, 'big.bin'))[:1], b'y')

    def test_space_limits_let_a_bigger_ignored_file_through_and_back(self):
        proj, web = self.make_repo('proj'), self.make_repo('web')
        for r in (proj, web):
            write(os.path.join(r, 'big.bin'), b'x' * 1_500_000)  # over the global max_ignored_file_mb (1)
        self.claude_session(proj, working=False)
        self.claude_session(web, working=False, sid=self.SID2, term='t2')
        self.hc.terms['t1']['where'], self.hc.terms['t2']['where'] = 'data / a', 'web / b'
        self.cfg['space_limits'] = {'data': {'max_ignored_file_mb': 2}}
        self.assertEqual(wd.go(self.cfg, ['t1', 't2'], hc=self.hc), 0)
        self.assertTrue(os.path.exists(os.path.join(self.mirror_of(proj), 'big.bin')))
        self.assertFalse(os.path.exists(os.path.join(self.mirror_of(web), 'big.bin')))
        self.assertEqual(wd.load_session(self.SID2)['not_copied'], [os.path.join(web, 'big.bin')])
        self.assertIn(f'{web}: ignored files not copied: big.bin (over 1 MB); raise max_ignored_file_mb, or set it '
                      'per space under space_limits', sys.stdout.getvalue())
        # Back reads the remote with the limits the repo went with, so an edit to the big file comes home.
        write(os.path.join(self.mirror_of(proj), 'big.bin'), b'y' * 1_500_000)
        self.assertEqual(wd.back(self.cfg, [SID], hc=self.hc), 0)
        self.assertEqual(read(os.path.join(proj, 'big.bin')), b'y' * 1_500_000)

    def test_go_counts_a_big_ignored_file_but_not_regenerable_ones(self):
        proj = self.make_repo('proj')
        write(os.path.join(proj, 'big.bin'), b'x' * (1024 * 1024 + 1))
        write(os.path.join(proj, 'node_modules/dep/index.js'), 'regenerable\n')
        self.claude_session(proj, working=False)
        self.assertEqual(wd.go(self.cfg, ['t1'], hc=self.hc), 0)
        out = sys.stdout.getvalue()
        self.assertIn(f'{proj}: ignored files not copied: big.bin (over 1 MB)', out)
        self.assertNotIn('node_modules', out)
        self.assertIn('Moved 1 session to spark; 1 file not copied (see warpdrive status)', out)
        self.assertEqual(wd.load_session(SID)['not_copied'], [os.path.join(proj, 'big.bin')])
        self.assertNotIn('not_copied', wd.load_repos()[proj])

    def test_go_and_back_update_the_remote_first(self):
        proj = self.make_repo('proj')
        self.claude_session(proj, working=False)
        rbin = os.path.join(self.rhome, '.local/bin/warpdrive')
        with mock.patch.object(wd, 'VERSION', '9.9.9'):  # the remote still reports the real one
            self.assertEqual(wd.go(self.cfg, ['t1'], hc=self.hc), 0)
            self.assertTrue(os.path.exists(rbin))
            os.remove(rbin)
            self.assertEqual(wd.back(self.cfg, [SID], hc=self.hc), 0)
            self.assertTrue(os.path.exists(rbin))

    def test_back_with_the_remote_unreachable_stops_nothing(self):
        proj, proj2 = self.make_repo('proj'), self.make_repo('proj2')
        self.claude_session(proj, working=False)
        self.claude_session(proj2, working=False, sid=self.SID2, term='t2')
        self.assertEqual(wd.go(self.cfg, ['t1', 't2'], hc=self.hc), 0)
        before = {sid: wd.load_session(sid) for sid in (SID, self.SID2)}
        n = len(self.hc.calls)
        with mock.patch.object(wd.Remote, 'info', side_effect=wd.WdError('ssh: connect timed out')):
            self.assertEqual(wd.back(self.cfg, all_=True, hc=self.hc), 1)
        self.assertEqual(self.hc.calls[n:], [])
        for sid in (SID, self.SID2):
            self.assertTrue(self.live_agents(sid))
            self.assertEqual(wd.load_session(sid), before[sid])  # still owned by the remote, no event added
            self.assertEqual(before[sid]['owner'], 'remote')
        self.assertIn('nothing was brought back', sys.stdout.getvalue())

    def test_finish_local_types_only_into_a_shell(self):
        agent = self.agent_process()
        wrapper = self.agent_process()  # op run -- claude: the wrapper keeps the foreground
        self.hc.add('t1', pid=999999, foreground={'pid': wrapper.pid})
        with self.assertRaisesRegex(wd.WdError, 'warpdrive hold'):
            wd.finish_local(self.hc, {'local_terminal': 't1', 'pid': agent.pid, 'id': SID})
        self.assertFalse([c for c in self.hc.calls if c[0] == 'send'])

    def test_offline_go_interrupts_nobody(self):
        proj = self.make_repo('proj')
        agent, _ = self.claude_session(proj, working=True)
        with mock.patch.object(wd.Remote, 'info', side_effect=wd.WdError('ssh: connect timed out')):
            self.assertEqual(wd.go(self.cfg, ['t1'], hc=self.hc), 1)
        self.assertFalse([c for c in self.hc.calls if c[0] in ('interrupt', 'run')])
        self.assertIsNone(agent.poll())

    def test_go_interrupted_while_saving_a_session(self):
        proj, proj2 = self.make_repo('proj'), self.make_repo('proj2')
        agent, _ = self.claude_session(proj, working=False)
        agent2, _ = self.claude_session(proj2, working=False, sid=self.SID2, term='t2')
        real_save = wd.save_session

        def save(s):
            if s['id'] == self.SID2 and s.get('owner') == 'remote':
                raise KeyboardInterrupt
            real_save(s)

        with mock.patch.object(wd, 'save_session', side_effect=save):
            with self.assertRaises(KeyboardInterrupt):
                wd.go(self.cfg, ['t1', 't2'], hc=self.hc)
        # The first handover was complete: it stands.
        self.assertEqual(wd.load_session(SID)['owner'], 'remote')
        agent.wait(timeout=2)
        self.assertEqual(wd.load_repos()[proj]['sessions'], [SID])
        # The second was not: its remote agent is stopped, its repo record and baseline pin are gone.
        self.assertTrue(any(f'warpdrive={self.SID2}' in c[1] for c in self.hc.calls if c[0] == 'run'))
        self.assertFalse(self.live_agents(self.SID2))
        self.assertTrue(self.live_agents(SID))
        self.assertIsNone(agent2.poll(), 'the local agent keeps running')
        self.assertEqual(wd.load_session(self.SID2)['owner'], 'local')
        self.assertNotIn(proj2, wd.load_repos())
        self.assertEqual(g(proj2, 'for-each-ref', 'refs/warpdrive/base'), '')

    def test_local_agent_not_stopped_rolls_back(self):
        proj = self.make_repo('proj')
        agent, _ = self.claude_session(proj, working=False)
        real_get = self.hc.get

        def flaky(t):  # hc fails once go starts stopping the local agent
            if t == 't1' and (wd.load_session(SID) or {}).get('owner') == 'remote':
                raise wd.HcError('hc is restarting')
            return real_get(t)

        with mock.patch.object(self.hc, 'get', side_effect=flaky):
            self.assertEqual(wd.go(self.cfg, ['t1'], hc=self.hc), 1)
        self.assertIsNone(agent.poll(), 'the local agent keeps running')
        s = wd.load_session(SID)
        self.assertEqual((s['owner'], s['remote_terminal']), ('local', None))
        self.assertTrue(any(f'warpdrive={SID}' in c[1] for c in self.hc.calls if c[0] == 'run'))
        self.assertFalse(self.live_agents(SID), 'the remote agent is stopped')
        self.assertEqual(wd.load_repos(), {})
        self.assertEqual(g(proj, 'for-each-ref', 'refs/warpdrive/base'), '')
        self.assertFalse([c for c in self.hc.calls if c[0] == 'send'])

    def test_hold_not_typed_keeps_the_handover(self):
        proj = self.make_repo('proj')
        agent, _ = self.claude_session(proj, working=False)
        with mock.patch.object(self.hc, 'send', side_effect=wd.HcError('hc is restarting')):
            self.assertEqual(wd.go(self.cfg, ['t1'], hc=self.hc), 0)
        agent.wait(timeout=2)
        self.assertEqual(wd.load_session(SID)['owner'], 'remote')
        self.assertIn('was not switched to hold', sys.stdout.getvalue())

    def test_go_skips_a_session_it_could_not_interrupt(self):
        proj = self.make_repo('proj')
        agent, _ = self.claude_session(proj, working=True)
        agent2, _ = self.claude_session(proj, working=False, sid=self.SID2, term='t2')
        with mock.patch.object(self.hc, 'interrupt', side_effect=wd.HcError('hc is restarting')):
            self.assertEqual(wd.go(self.cfg, ['t1', 't2'], hc=self.hc), 1)
        self.assertIsNone(agent.poll())
        self.assertIsNone(agent2.poll(), 'shares the repo with an agent still working: stays too')
        self.assertFalse([c for c in self.hc.calls if c[0] == 'run'])
        self.assertFalse(os.path.exists(self.mirror_of(proj)), 'the repo was never snapshotted')
        self.assertEqual([wd.load_session(x)['owner'] for x in (SID, self.SID2)], ['local', 'local'])

    def busy_and_unplanned(self, busy_cwd, other_cwd):
        agent, _ = self.claude_session(busy_cwd, working=True)
        self.claude_session(other_cwd, working=False, sid=self.SID2, term='t2')
        real_plan = wd.plan

        def plan(cfg, s):  # the working agent deleted a file while go walked its folder
            if s['id'] == SID:
                raise FileNotFoundError(2, 'No such file', os.path.join(busy_cwd, 'tmp.swp'))
            real_plan(cfg, s)

        with mock.patch.object(self.hc, 'interrupt', side_effect=wd.HcError('hc is restarting')), \
                mock.patch.object(wd, 'plan', side_effect=plan):
            self.assertEqual(wd.go(self.cfg, ['t1', 't2'], hc=self.hc), 1)
        self.assertFalse([c for c in self.hc.calls if c[0] == 'run'])
        self.assertFalse(os.path.exists(self.mirror_of(other_cwd)), 'snapshotted while an agent works in it')
        self.assertEqual(wd.load_session(self.SID2)['owner'], 'local')
        self.assertIsNone(agent.poll())

    def test_go_guards_the_repo_of_a_busy_session_it_could_not_plan(self):
        proj = self.make_repo('proj')
        os.makedirs(os.path.join(proj, 'src'))
        self.busy_and_unplanned(os.path.join(proj, 'src'), proj)

    def test_go_guards_the_plain_dir_of_a_busy_session_it_could_not_plan(self):
        notes = os.path.join(self.work, 'notes')
        write(os.path.join(notes, 'x.md'), 'hi\n')
        self.busy_and_unplanned(notes, notes)

    def test_go_interrupted_while_starting_on_the_remote(self):
        proj = self.make_repo('proj')
        agent, _ = self.claude_session(proj, working=False)
        real_launch = wd.launch

        def launch(*a, **k):  # Ctrl-C while go waits for the remote agent to start
            real_launch(*a, **k)
            _thread.interrupt_main()
            time.sleep(0.5)

        with mock.patch.object(wd, 'launch', side_effect=launch):
            with self.assertRaises(KeyboardInterrupt):
                wd.go(self.cfg, ['t1'], hc=self.hc)
        self.assertTrue(any(f'warpdrive={SID}' in c[1] for c in self.hc.calls if c[0] == 'run'))
        self.assertFalse(self.live_agents(SID), 'the remote agent is stopped')
        self.assertIsNone(agent.poll(), 'the local agent keeps running')
        self.assertEqual(wd.load_session(SID)['owner'], 'local')
        self.assertEqual(wd.load_repos(), {})
        self.assertEqual(g(proj, 'for-each-ref', 'refs/warpdrive/base'), '')

    def test_back_leaves_a_repo_another_running_session_uses(self):
        proj = self.make_repo('proj')
        self.claude_session(proj, working=False)
        self.claude_session(proj, working=False, sid=self.SID2, term='t2')
        self.assertEqual(wd.go(self.cfg, ['t1', 't2'], hc=self.hc), 0)
        rproj = self.mirror_of(proj)
        remote_edit(rproj)
        before = fingerprint(proj)
        self.assertEqual(wd.back(self.cfg, [SID], hc=self.hc), 0)
        self.assertEqual(wd.load_session(SID)['owner'], 'local')
        self.assertEqual(fingerprint(proj), before, 'SID2 may still be editing it there')
        self.assertEqual((wd.load_repos()[proj]['owner'], wd.load_repos()[proj]['sessions']), ('remote', [self.SID2]))
        self.assertIn('still runs', sys.stdout.getvalue())
        self.assertEqual(wd.back(self.cfg, [self.SID2], hc=self.hc), 0)
        self.assertEqual(repo_state(proj), repo_state(rproj))
        self.assertEqual(wd.load_repos()[proj]['owner'], 'local')

    def test_one_remote_goes_whatever_hc_says(self):
        # Nothing to fall back to, so as in 0.3.0: no hc machine filter and no short probe.
        proj = self.make_repo('proj')
        self.claude_session(proj, working=False)
        self.hc.machine_state = {'spark': 'connecting'}
        self.assertEqual(wd.go(self.cfg, ['t1'], hc=self.hc), 0)
        self.assertEqual(wd.load_session(SID)['remote'], 'spark')
        self.assertNotIn(('machines',), self.hc.calls)

# ---------------------------------------------------------------- remote helpers


class MultiRemoteTests(Base):
    """Two local remotes in priority order: spark (mirror) first, then mini (mirror2)."""

    def setUp(self):
        super().setUp()
        self.two_remotes()
        # Remote.run with some remotes down: ssh cannot connect (exit 255), after a stall if asked.
        self.runs, self.downs, self.stall, self.stalls = [], set(), False, []
        self.banner, self.broken = set(), set()  # names whose shell prints a banner; (name, cmd) that exit 1
        real = wd.Remote.run

        def run(rm, args, input=None, timeout=wd.NET_TIMEOUT):
            self.runs.append((rm.name, args[0]))
            if (rm.name, args[0]) in self.broken:
                e = wd.WdError(f'remote {args[0]} on {rm.name} failed: Traceback')
                e.exit = 1
                raise e
            if rm.name in self.downs:
                if self.stall:
                    self.stalls.append(timeout)
                    time.sleep(min(timeout, 30))
                e = wd.WdError(f'remote {args[0]} on {rm.name} failed: ssh: connect to host {rm.name}: timed out')
                e.exit = 255
                raise e
            return ('Welcome to spark!\n' if rm.name in self.banner else '') + real(rm, args, input, timeout)
        p = mock.patch.object(wd.Remote, 'run', run)
        p.start()
        self.addCleanup(p.stop)

    def down(self, *names, stall=False):
        self.downs, self.stall = set(names), stall

    def two_away(self, trigger='manual'):
        """SID in proj on spark, SID2 in proj2 on mini."""
        proj, proj2 = self.make_repo('proj'), self.make_repo('proj2')
        self.claude_session(proj, working=False)
        self.claude_session(proj2, working=False, sid=self.SID2, term='t2')
        self.assertEqual(wd.go(self.cfg, ['t1'], hc=self.hc, to='spark', trigger=trigger), 0)
        self.assertEqual(wd.go(self.cfg, ['t2'], hc=self.hc, to='mini', trigger=trigger), 0)
        return proj, proj2

    def test_waterfall_prefers_the_first_ready(self):
        proj = self.make_repo('proj')
        self.claude_session(proj, working=False)
        self.assertEqual(wd.go(self.cfg, ['t1'], hc=self.hc), 0)
        self.assertEqual(wd.load_session(SID)['remote'], 'spark')
        self.assertEqual(repo_state(os.path.join(self.mirror, 'proj')), repo_state(proj))
        self.assertEqual(os.listdir(self.mirror2), [])

    def test_waterfall_skips_a_remote_hc_says_is_down(self):
        proj = self.make_repo('proj')
        self.claude_session(proj, working=False)
        self.hc.machine_state = {'spark': 'unreachable', 'mini': 'connected'}
        self.assertEqual(wd.go(self.cfg, ['t1'], hc=self.hc), 0)
        self.assertEqual(wd.load_session(SID)['remote'], 'mini')
        launch = [c[1] for c in self.hc.calls if c[0] == 'run' and '--label' in c[1]][0]
        self.assertEqual(launch[launch.index('--on') + 1], 'mini')
        self.assertEqual(launch[launch.index('--cwd') + 1], os.path.join(self.mirror2, 'proj'))
        self.assertEqual(repo_state(os.path.join(self.mirror2, 'proj')), repo_state(proj))
        self.assertEqual([x for x in self.runs if x[0] == 'spark'], [])
        self.assertIn('Moved 1 session to mini (spark not ready)', sys.stdout.getvalue())

    def test_a_space_sends_work_to_its_own_remote_first(self):
        proj = self.make_repo('proj')
        self.claude_session(proj, working=False)
        self.hc.terms['t1']['where'] = 'api / main'
        cfg = dict(self.cfg, space_remotes={'api': ['mini']})  # mini leads for space api, spark leads globally
        self.assertEqual(wd.go(cfg, ['t1'], hc=self.hc), 0)
        self.assertEqual(wd.load_session(SID)['remote'], 'mini')
        self.assertEqual(os.listdir(self.mirror), [])

    def test_a_space_falls_back_to_the_global_order(self):
        proj = self.make_repo('proj')
        self.claude_session(proj, working=False)
        self.hc.terms['t1']['where'] = 'api / main'
        self.hc.machine_state = {'mini': 'unreachable', 'spark': 'connected'}
        cfg = dict(self.cfg, space_remotes={'api': ['mini']})
        self.assertEqual(wd.go(cfg, ['t1'], hc=self.hc), 0)
        self.assertEqual(wd.load_session(SID)['remote'], 'spark')  # its only listed remote is down

    def test_keep_awake_flag_follows_the_setting(self):
        proj = self.make_repo('proj')
        self.claude_session(proj, working=False)
        self.assertEqual(wd.go(self.cfg, ['t1'], hc=self.hc, to='spark'), 0)  # on by default
        launch = next(c[1][-1] for c in self.hc.calls if c[0] == 'run' and 'launch' in c[1][-1])
        self.assertIn('--keep-awake', launch)
        self.hc.calls.clear()
        proj2 = self.make_repo('proj2')
        self.claude_session(proj2, working=False, sid=self.SID2, term='t2')
        self.assertEqual(wd.go(dict(self.cfg, keep_remotes_awake=False), ['t2'], hc=self.hc, to='mini'), 0)
        launch = next(c[1][-1] for c in self.hc.calls if c[0] == 'run' and 'launch' in c[1][-1])
        self.assertNotIn('--keep-awake', launch)

    def test_go_starts_a_checkpoint_loop_when_configured(self):
        def ckpt_runs():
            return [c for c in self.hc.calls if c[0] == 'run'
                    and any(isinstance(a, str) and a.startswith('wd-ckpt-') for a in c[1])]
        self.claude_session(self.make_repo('proj'), working=False)
        self.assertEqual(wd.go(self.cfg, ['t1'], hc=self.hc, to='spark'), 0)  # default 15 min
        self.assertEqual(len(ckpt_runs()), 1)
        self.assertIn('remote checkpoint', ckpt_runs()[0][1][-1])
        self.assertIn('while :', ckpt_runs()[0][1][-1])
        self.assertNotIn('--public', ckpt_runs()[0][1][-1])
        self.hc.calls.clear()
        self.claude_session(self.make_repo('proj3'), working=False, sid=SID[:-4] + 'beef', term='t3')
        self.assertEqual(wd.go(dict(self.cfg, checkpoint_public_repos=True), ['t3'], hc=self.hc, to='spark'), 0)
        self.assertIn('--public', ckpt_runs()[0][1][-1])
        self.hc.calls.clear()
        self.claude_session(self.make_repo('proj2'), working=False, sid=self.SID2, term='t2')
        self.assertEqual(wd.go(dict(self.cfg, checkpoint_every=0), ['t2'], hc=self.hc, to='spark'), 0)
        self.assertEqual(ckpt_runs(), [])

    def test_waterfall_skips_a_remote_ssh_cannot_reach(self):
        proj = self.make_repo('proj')
        self.claude_session(proj, working=False)
        self.down('spark')
        self.assertEqual(wd.go(self.cfg, ['t1'], hc=self.hc), 0)
        self.assertEqual(wd.load_session(SID)['remote'], 'mini')
        self.assertIn('Moved 1 session to mini (spark not ready)', sys.stdout.getvalue())
        self.assertIn('spark: remote info on spark failed', read(os.path.join(wd.state_dir(), 'warpdrive.log')).decode())

    def test_waterfall_stops_probing_at_its_budget(self):
        self.down('spark', stall=True)
        budget = 3  # mini must answer inside it on a busy machine; spark stalls the whole time
        with mock.patch.object(wd, 'PROBE_BUDGET', budget):
            t = time.time()
            view, remote, skipped = wd.pick_remote(self.cfg, self.hc)
            self.assertLess(time.time() - t, budget + 3)
            self.assertEqual((view['remote']['name'], remote.name, [n for n, _ in skipped]), ('mini', 'mini', ['spark']))
            self.assertTrue(self.stalls and all(x <= budget for x in self.stalls))
            proj = self.make_repo('proj')
            self.claude_session(proj, working=False)
            self.assertEqual(wd.go(self.cfg, ['t1'], hc=self.hc), 0)
        self.assertEqual(wd.load_session(SID)['remote'], 'mini')

    def test_waterfall_falls_through_when_install_fails(self):
        proj = self.make_repo('proj')
        self.claude_session(proj, working=False)
        real = wd.install_self

        deadlines = []

        def install(remote, src=None, version=None, deadline=None):
            deadlines.append(deadline)
            if remote.name == 'spark':
                raise wd.WdError('scp: No space left on device')
            return real(remote, src, version, deadline)
        t = time.time()
        with mock.patch.object(wd, 'VERSION', '9.9.9'), mock.patch.object(wd, 'install_self', install):
            self.assertEqual(wd.go(self.cfg, ['t1'], hc=self.hc), 0)
        self.assertEqual(wd.load_session(SID)['remote'], 'mini')
        self.assertTrue(os.path.exists(os.path.join(self.rhome2, '.local/bin/warpdrive')))
        # The install is bounded too: a remote that connects and then stalls must not hold the lid past its sleep.
        self.assertEqual(len(deadlines), 2)
        self.assertTrue(all(d and d <= t + wd.PROBE_BUDGET + wd.INSTALL_BUDGET + 1 for d in deadlines))

    def test_waterfall_moves_on_from_a_remote_that_prints_a_banner(self):
        proj = self.make_repo('proj')
        self.claude_session(proj, working=False)
        self.banner = {'spark'}
        self.assertEqual(wd.go(self.cfg, ['t1'], hc=self.hc), 0)
        self.assertEqual(wd.load_session(SID)['remote'], 'mini')
        self.assertIn('did not print JSON', read(os.path.join(wd.state_dir(), 'warpdrive.log')).decode())

    def test_go_to_picks_the_named_remote(self):
        proj = self.make_repo('proj')
        agent, _ = self.claude_session(proj, working=True)
        self.assertEqual(wd.go(self.cfg, ['t1'], hc=self.hc, to='nope'), 1)
        self.assertIn('remotes: spark, mini', sys.stdout.getvalue())
        self.assertFalse([c for c in self.hc.calls if c[0] in ('interrupt', 'run')])
        self.assertIsNone(agent.poll())
        self.assertEqual(wd.go(self.cfg, ['t1'], hc=self.hc, to='mini'), 0)
        self.assertEqual(wd.load_session(SID)['remote'], 'mini')
        self.assertTrue(os.path.isdir(os.path.join(self.mirror2, 'proj')))

    def test_go_with_no_remote_ready_interrupts_nobody(self):
        proj = self.make_repo('proj')
        agent, _ = self.claude_session(proj, working=True)
        self.down('spark', 'mini')
        self.assertEqual(wd.go(self.cfg, ['t1'], hc=self.hc), 1)
        self.assertFalse([c for c in self.hc.calls if c[0] in ('interrupt', 'run')])
        self.assertIsNone(agent.poll())
        self.assertIn('no remote is ready', sys.stdout.getvalue())

    def held_elsewhere(self, cwd):
        self.claude_session(cwd, working=False)
        self.assertEqual(wd.go(self.cfg, ['t1'], hc=self.hc, to='spark'), 0)
        self.claude_session(cwd, working=False, sid=self.SID2, term='t2')
        self.down('spark')
        self.assertEqual(wd.go(self.cfg, ['t2'], hc=self.hc), 1)
        s = wd.load_session(self.SID2)
        self.assertEqual(s['owner'], 'local')
        self.assertIn(f'{cwd} is on spark with session {SID[:8]}', s['history'][-1]['event'])
        self.assertIn('go --to spark', s['history'][-1]['event'])
        self.assertFalse(os.path.exists(os.path.join(self.mirror2, os.path.basename(cwd))))
        self.assertFalse([c for c in self.hc.calls if c[0] == 'run' and 'mini' in c[1]])

    def test_go_refuses_a_repo_held_on_another_remote(self):
        proj = self.make_repo('proj')
        self.held_elsewhere(proj)
        self.assertEqual(wd.load_repos()[proj]['sessions'], [SID])

    def test_a_gated_lid_close_still_says_why_refused_sessions_stay(self):
        proj, proj3 = self.make_repo('proj'), self.make_repo('proj3')
        self.claude_session(proj, working=False)
        self.assertEqual(wd.go(self.cfg, ['t1'], hc=self.hc, to='mini'), 0)
        self.claude_session(proj, working=True, sid=self.SID2, term='t2')
        _, sfile = self.claude_session(proj3, working=True, sid=self.SID3, term='t3')
        write(os.path.join(os.path.dirname(sfile), self.SID3, 'subagents', 'a.jsonl'), b'x' * (2 << 20))
        self.down('mini')  # so the batch goes to spark, which cannot take t2
        with mock.patch.object(wd, 'DEFAULT_RATE', 50_000), mock.patch.object(wd, 'notify') as n:
            self.assertEqual(wd.go(self.cfg, ['t2', 't3'], trigger='lid', hc=self.hc), 1)
        notes = [c.args[1] for c in n.call_args_list]
        self.assertTrue([x for x in notes if 'by hand before closing the lid' in x])
        self.assertIn(f'{self.SID2[:8]} stays here: {proj} is on mini', '\n'.join(notes))
        self.assertIn(f'{proj} is on mini', wd.load_session(self.SID2)['history'][-1]['event'])
        self.assertFalse([c for c in self.hc.calls if c[0] == 'interrupt'])

    def test_go_sends_a_batch_to_the_remote_that_holds_its_repo(self):
        proj = self.make_repo('proj')
        self.claude_session(proj, working=False)
        self.assertEqual(wd.go(self.cfg, ['t1'], hc=self.hc, to='mini'), 0)
        self.claude_session(proj, working=True, sid=self.SID2, term='t2')
        self.assertEqual(wd.go(self.cfg, ['t2'], hc=self.hc), 0)  # spark is up and first, but mini has proj
        self.assertEqual(wd.load_session(self.SID2)['remote'], 'mini')
        self.assertEqual(wd.load_repos()[proj]['sessions'], sorted([SID, self.SID2]))

    def test_go_refuses_a_working_session_held_elsewhere_before_interrupting_it(self):
        proj = self.make_repo('proj')
        self.claude_session(proj, working=False)
        self.assertEqual(wd.go(self.cfg, ['t1'], hc=self.hc, to='mini'), 0)
        agent, _ = self.claude_session(proj, working=True, sid=self.SID2, term='t2')
        self.down('mini')  # so the batch goes to spark
        self.assertEqual(wd.go(self.cfg, ['t2'], hc=self.hc), 1)
        self.assertNotIn(('interrupt', 't2'), self.hc.calls)
        self.assertIsNone(agent.poll())
        s = wd.load_session(self.SID2)
        self.assertEqual(s['owner'], 'local')
        self.assertIn(f'{proj} is on mini with session {SID[:8]}', s['history'][-1]['event'])
        self.assertEqual(wd.go(self.cfg, ['t2'], hc=self.hc, to='spark'), 1)
        self.assertNotIn(('interrupt', 't2'), self.hc.calls)

    def edits(self, path):
        return [{'type': 'assistant', 'message': {'content': [
            {'type': 'tool_use', 'name': 'Edit', 'input': {'file_path': os.path.join(path, 'a.txt')}}]}}]

    def test_go_checks_every_repo_not_only_the_first_held_one(self):
        proj, proj2 = self.two_away()  # proj on spark, proj2 on mini
        before = wd.load_repos()[proj2]
        self.claude_session(proj, working=False, sid=self.SID3, term='t3', extra_lines=self.edits(proj2))
        self.assertEqual(wd.go(self.cfg, ['t3'], hc=self.hc), 1)  # spark holds proj, but proj2 is on mini
        self.assertEqual(wd.load_session(self.SID3)['owner'], 'local')
        self.assertIn(f'{proj2} is on mini', wd.load_session(self.SID3)['history'][-1]['event'])
        self.assertEqual(wd.load_repos()[proj2], before)

    def test_go_refuses_a_folder_inside_one_away_on_another_remote(self):
        notes = os.path.join(self.work, 'notes')
        write(os.path.join(notes, 'sub', 'n.md'), 'note\n')
        self.claude_session(notes, working=False)
        self.assertEqual(wd.go(self.cfg, ['t1'], hc=self.hc, to='spark'), 0)
        self.claude_session(os.path.join(notes, 'sub'), working=False, sid=self.SID2, term='t2')
        self.assertEqual(wd.go(self.cfg, ['t2'], hc=self.hc, to='mini'), 1)
        self.assertIn(f'{notes}/sub is on spark', wd.load_session(self.SID2)['history'][-1]['event'])

    def test_a_refused_working_session_still_guards_its_other_repos(self):
        proj, proj3 = self.make_repo('proj'), self.make_repo('proj3')
        self.claude_session(proj, working=False)
        self.assertEqual(wd.go(self.cfg, ['t1'], hc=self.hc, to='mini'), 0)
        agent, _ = self.claude_session(proj, working=True, sid=self.SID2, term='t2', extra_lines=self.edits(proj3))
        self.claude_session(proj3, working=False, sid=self.SID3, term='t3')
        self.down('mini')  # the batch goes to spark; SID2 is refused there and keeps editing proj3
        self.assertEqual(wd.go(self.cfg, ['t2', 't3'], hc=self.hc), 1)
        self.assertIsNone(agent.poll())
        self.assertEqual(wd.load_session(self.SID3)['owner'], 'local')
        self.assertIn('still working here', wd.load_session(self.SID3)['history'][-1]['event'])
        self.assertNotIn(proj3, wd.load_repos())

    def test_go_stops_on_a_bad_state_file_before_interrupting(self):
        proj = self.make_repo('proj')
        agent, _ = self.claude_session(proj, working=True)
        write(os.path.join(wd.sessions_dir(), 'x.json'), '{"id": "cut sh')
        with self.assertRaisesRegex(wd.WdError, 'cannot be read'):
            wd.go(self.cfg, ['t1'], hc=self.hc, to='mini')
        self.assertFalse([c for c in self.hc.calls if c[0] in ('interrupt', 'run')])
        self.assertIsNone(agent.poll())

    def test_lid_open_retries_only_the_remotes_that_were_down(self):
        self.two_away(trigger='lid')
        self.down('mini')
        brought = []
        quick = functools.partial(wd.wait_for_remote, limit=1.5, every=0.05)  # a reachable remote must answer in time on a busy machine
        with mock.patch.object(wd, 'wait_for_remote', quick), \
                mock.patch.object(wd, 'back', lambda cfg, ids, **kw: brought.append(ids) or 1):  # spark's back fails
            self.assertEqual(wd.lid(self.cfg, 'open', False, hc=self.hc), wd.EXIT_RETRY)
            self.assertEqual(wd.lid(self.cfg, 'open', False, hc=self.hc), wd.EXIT_RETRY)  # the app's retry
            self.down()
            self.assertEqual(wd.lid(self.cfg, 'open', False, hc=self.hc), 1)
            self.assertEqual(brought, [[SID], [self.SID2]])
            wd.write_json(os.path.join(wd.state_dir(), 'lid.json'), {'state': 'closed'})
            wd.lid(self.cfg, 'open', False, hc=self.hc)  # the next real open tries everything again
            self.assertEqual(brought[-1], [SID, self.SID2])

    def test_main_go_to_and_sync_config_remote(self):
        proj = self.make_repo('proj')
        self.claude_session(proj, working=False)
        write(os.path.join(self.lhome, '.claude/settings.json'), '{}')
        with mock.patch.object(wd, 'harness', return_value=self.hc):
            self.assertEqual(wd.main(['go', '--to=mini', 't1']), 0)
            self.assertEqual(wd.load_session(SID)['remote'], 'mini')
            self.assertEqual(wd.main(['sync-config', '--remote', 'mini']), 0)
        self.assertEqual([os.path.exists(os.path.join(h, '.claude/settings.json')) for h in (self.rhome, self.rhome2)],
                         [False, True])

    def test_doctor_checks_every_remote_and_fails_on_a_broken_one(self):
        self.broken = {('spark', 'doctor')}
        # never the real claude, codex or hc
        with mock.patch.object(wd.shutil, 'which', return_value=None), mock.patch.object(wd, 'probe_launch'):
            self.assertEqual(wd.main(['doctor']), 1)
            out = sys.stdout.getvalue()
            self.assertIn('== spark', out)
            self.assertIn('== mini', out)
            self.assertIn('FAIL  warpdrive runs on spark', out)
            self.assertIn(f'ok    remote warpdrive {wd.VERSION}', out)
            sys.stdout.truncate(0)
            sys.stdout.seek(0)
            wd.main(['doctor', '--remote', 'mini'])  # its exit code: the test logs no account in
        out = sys.stdout.getvalue()
        self.assertIn('ok    remote warpdrive', out)
        self.assertNotIn('spark', out)
        self.assertNotIn('== ', out)

    def test_go_refuses_a_plain_dir_held_on_another_remote(self):
        notes = os.path.join(self.work, 'notes')
        write(os.path.join(notes, 'f1'), 'one\n')
        self.held_elsewhere(notes)

    def test_back_all_brings_each_session_from_its_own_remote(self):
        proj, proj2 = self.two_away()
        rproj, rproj2 = os.path.join(self.mirror, 'proj'), os.path.join(self.mirror2, 'proj2')
        self.assertFalse(os.path.exists(os.path.join(self.mirror2, 'proj')))
        write(os.path.join(rproj, 'a.txt'), 'edited on spark\n')
        write(os.path.join(rproj2, 'a.txt'), 'edited on mini\n')
        self.assertEqual(wd.back(self.cfg, all_=True, hc=self.hc), 0)
        self.assertEqual([wd.load_session(x)['owner'] for x in (SID, self.SID2)], ['local', 'local'])
        self.assertEqual(read(os.path.join(proj, 'a.txt')), b'edited on spark\n')
        self.assertEqual(read(os.path.join(proj2, 'a.txt')), b'edited on mini\n')
        self.assertEqual(repo_state(proj), repo_state(rproj))
        self.assertEqual(repo_state(proj2), repo_state(rproj2))
        out = sys.stdout.getvalue()
        self.assertIn('Brought back 1 session from spark', out)
        self.assertIn('Brought back 1 session from mini', out)

    def test_back_with_one_remote_down_brings_the_others(self):
        self.two_away()
        before = wd.load_session(self.SID2)
        self.down('mini')
        self.assertEqual(wd.back(self.cfg, all_=True, hc=self.hc), 1)
        self.assertEqual(wd.load_session(SID)['owner'], 'local')
        self.assertEqual(wd.load_session(self.SID2), before)  # still on mini, no event added
        self.assertFalse([c for c in self.hc.calls if c[0] == 'kill' and c[1].startswith('mini/')])
        self.assertIn('nothing was brought back, because mini is not ready', sys.stdout.getvalue())

    def test_lid_open_with_one_remote_down_brings_the_rest_and_asks_to_retry(self):
        self.two_away(trigger='lid')
        self.down('mini')
        quick = functools.partial(wd.wait_for_remote, limit=1.5, every=0.05)  # a reachable remote must answer in time on a busy machine
        with mock.patch.object(wd, 'wait_for_remote', quick):
            self.assertEqual(wd.lid(self.cfg, 'open', False, hc=self.hc), wd.EXIT_RETRY)
        self.assertEqual(wd.load_session(SID)['owner'], 'local')
        self.assertEqual(wd.load_session(self.SID2)['owner'], 'remote')
        self.assertIn('mini is not reachable yet', sys.stdout.getvalue())

    def test_lid_open_waits_for_remotes_at_the_same_time(self):
        self.two_away(trigger='lid')
        brought = []

        def slow(remote, limit=45, every=5):
            time.sleep(1)
            return True
        with mock.patch.object(wd, 'wait_for_remote', slow), \
                mock.patch.object(wd, 'back', lambda cfg, ids, **kw: brought.extend(ids) or 0):
            t = time.time()
            self.assertEqual(wd.lid(self.cfg, 'open', False, hc=self.hc), 0)
            self.assertLess(time.time() - t, 1.8)
        self.assertEqual(sorted(brought), [SID, self.SID2])

    def test_old_state_comes_back_from_its_machine(self):
        proj = self.make_repo('proj')
        self.claude_session(proj, working=False)
        self.assertEqual(wd.go(self.cfg, ['t1'], hc=self.hc, to='mini'), 0)
        s = wd.load_session(SID)
        del s['remote']  # as 0.3.0 wrote it
        wd.save_session(s)
        write(os.path.join(self.mirror2, 'proj', 'a.txt'), 'edited on mini\n')
        self.assertEqual(wd.back(self.cfg, [SID], hc=self.hc), 0)
        self.assertEqual(read(os.path.join(proj, 'a.txt')), b'edited on mini\n')
        self.assertEqual(wd.load_session(SID)['remote'], 'mini')

    def test_list_gives_every_remote_and_each_sessions_remote(self):
        proj = self.make_repo('proj')
        self.claude_session(proj, working=False)
        self.assertEqual(wd.go(self.cfg, ['t1'], hc=self.hc, to='mini'), 0)
        out = wd.listing(self.cfg, hc=self.hc)
        self.assertEqual(out['remotes'], [{'name': 'spark', 'hc_machine': 'spark'}, {'name': 'mini', 'hc_machine': 'mini'}])
        self.assertEqual(out['remote'], {'name': 'spark', 'hc_machine': 'spark'})
        self.assertEqual([a['remote'] for a in out['away']], ['mini'])

    def test_hold_names_the_sessions_remote(self):
        proj = self.make_repo('proj')
        self.claude_session(proj, working=False)
        self.assertEqual(wd.go(self.cfg, ['t1'], hc=self.hc, to='mini'), 0)
        self.addCleanup(os.chdir, os.getcwd())
        self.hc.on_attach = lambda t: self.hc.terms[t].update(state='finished')

        class Exec(Exception):
            pass

        with mock.patch.object(wd.os, 'execvpe', side_effect=Exec):
            with self.assertRaises(Exec):
                wd.hold(self.cfg, SID, hc=self.hc)
        self.assertIn('Running on mini as mini/t', sys.stdout.getvalue())
        self.assertEqual(wd.load_session(SID)['owner'], 'local')

    def hold_attach_flag(self, **cfg):
        self.cfg.update(cfg)
        self.claude_session(self.make_repo('proj'), working=False)
        self.assertEqual(wd.go(self.cfg, ['t1'], hc=self.hc), 0)
        self.addCleanup(os.chdir, os.getcwd())
        self.hc.on_attach = lambda t: self.hc.terms[t].update(state='finished')

        class Exec(Exception):
            pass

        with mock.patch.object(wd.os, 'execvpe', side_effect=Exec):
            with self.assertRaises(Exec):
                wd.hold(self.cfg, SID, hc=self.hc)
        return self.hc.attach_keep_status

    def test_hold_strips_status_by_default(self):
        self.assertIs(self.hold_attach_flag(), False)

    def test_hold_shows_status_when_asked(self):
        self.assertIs(self.hold_attach_flag(hold_shows_status=True), True)

    def test_hold_shows_status_must_be_a_boolean(self):
        cfgp = wd.config_path()
        good = json.loads(read(cfgp))
        write(cfgp, json.dumps(dict(good, hold_shows_status=True)))
        self.assertIs(wd.load_config()['hold_shows_status'], True)
        write(cfgp, json.dumps(dict(good, hold_shows_status='yes')))
        with self.assertRaisesRegex(wd.WdError, 'hold_shows_status'):
            wd.load_config()

    def test_remote_launch_bypasses_codex_hook_trust(self):
        # The remote's Codex hooks are untrusted there, so resume must not block on their review prompt.
        class Exec(Exception):
            pass

        def argv_for(agent):
            a = types.SimpleNamespace(agent=agent, id=SID, prompt=None, keep_awake=False, config_dir=None)
            with mock.patch.object(wd.os, 'execvpe', side_effect=Exec) as ex:
                with self.assertRaises(Exec):
                    wd.r_launch(a)
            return ex.call_args[0][1][4:]  # after sh -c <script> sh

        self.assertEqual(argv_for('codex'), ['codex', 'resume', '--dangerously-bypass-hook-trust', SID])
        self.assertEqual(argv_for('claude-code'), ['claude', '--resume', SID])
        # doctor --launch starts a fresh session the same way: no --id, so no resume.
        self.assertEqual(wd.agent_argv('codex'), ['codex', '--dangerously-bypass-hook-trust'])
        self.assertEqual(wd.agent_argv('claude-code'), ['claude'])

    def test_remote_launch_trusts_the_codex_folder(self):
        # resume must not stop on Codex's folder-trust prompt either; r_launch pre-trusts the folder.
        class Exec(Exception):
            pass

        cwd0 = os.getcwd()
        os.chdir(self.work)
        self.addCleanup(os.chdir, cwd0)
        folder = os.getcwd()
        cfg = os.path.join(self.lhome, '.codex/config.toml')
        a = types.SimpleNamespace(agent='codex', id=SID, prompt=None, keep_awake=False, config_dir=None)
        with mock.patch.object(wd.os, 'execvpe', side_effect=Exec):
            with self.assertRaises(Exec):
                wd.r_launch(a)
        body = read(cfg).decode()
        self.assertIn(f'[projects."{folder}"]', body)
        self.assertIn('trust_level = "trusted"', body)
        os.remove(cfg)
        a.agent = 'claude-code'  # claude does not touch the Codex config
        with mock.patch.object(wd.os, 'execvpe', side_effect=Exec):
            with self.assertRaises(Exec):
                wd.r_launch(a)
        self.assertFalse(os.path.exists(cfg))

    def test_sync_config_and_setup_remote_reach_every_remote(self):
        write(os.path.join(self.lhome, '.claude/settings.json'), '{}')
        both = [os.path.join(h, '.claude/settings.json') for h in (self.rhome, self.rhome2)]
        self.assertEqual(wd.for_each_remote(self.cfg, None, lambda v: wd.sync_config(v, None)), 0)
        self.assertEqual([os.path.exists(p) for p in both], [True, True])
        for p in both:
            os.remove(p)
        self.assertEqual(wd.for_each_remote(self.cfg, 'mini', lambda v: wd.sync_config(v, None)), 0)
        self.assertEqual([os.path.exists(p) for p in both], [False, True])
        self.assertEqual(wd.for_each_remote(self.cfg, None, wd.setup_remote), 0)
        for h in (self.rhome, self.rhome2):
            self.assertIn('warpdrive/shell.sh', read(os.path.join(h, '.bashrc')).decode())

    def test_one_remote_failing_setup_does_not_stop_the_others(self):
        self.down('spark')
        self.assertEqual(wd.for_each_remote(self.cfg, None, wd.setup_remote), 1)
        self.assertIn('warpdrive/shell.sh', read(os.path.join(self.rhome2, '.bashrc')).decode())
        self.assertIn('spark: remote', sys.stdout.getvalue())

    def test_status_shows_the_remote(self):
        proj = self.make_repo('proj')
        self.claude_session(proj, working=False)
        self.assertEqual(wd.go(self.cfg, ['t1'], hc=self.hc, to='mini'), 0)
        self.assertEqual(wd.status(self.cfg, False), 0)
        self.assertRegex(sys.stdout.getvalue(), rf'{SID[:8]} .* remote +mini ')


class RemoteSideTests(Base):
    def test_install_deps(self):
        repo = self.make_repo()
        write(os.path.join(repo, 'package-lock.json'), '{}')
        write(os.path.join(repo, 'yarn.lock'), '')  # second JS lockfile in the same dir: ignored
        write(os.path.join(repo, 'svc/Cargo.lock'), '')
        bin_dir = os.path.join(self.tmp, 'bin')
        calls = os.path.join(self.tmp, 'calls')
        write(os.path.join(bin_dir, 'npm'), f'#!/bin/sh\necho "npm $*" >> {calls}\nmkdir -p node_modules\n', 0o755)
        with mock.patch.dict(os.environ, {'PATH': bin_dir + ':/usr/bin:/bin'}):
            self.assertEqual(wd.install_deps(repo, wd.REGENERABLE), 0)
            self.assertEqual(wd.install_deps(repo, wd.REGENERABLE), 0)
            self.assertEqual(read(calls).decode(), 'npm ci\n')
            write(os.path.join(repo, 'package-lock.json'), '{"changed": true}')
            wd.install_deps(repo, wd.REGENERABLE)
        self.assertEqual(read(calls).decode(), 'npm ci\nnpm ci\n')

    def test_checkpoint_pushes_head_and_tracked_wip_to_a_hidden_ref(self):
        repo = self.make_repo('proj')
        origin = os.path.join(self.tmp, 'github.com', 'proj.git')  # path holds github.com, so it counts as pushable
        os.makedirs(origin)
        g(origin, 'init', '-q', '--bare')
        g(repo, 'remote', 'add', 'origin', origin)
        g(repo, 'push', '-q', 'origin', 'main')
        write(os.path.join(repo, 'a.txt'), 'work in progress\n')  # tracked, uncommitted
        write(os.path.join(repo, 'junk.tmp'), 'noise\n')          # untracked: must not be swept in
        wd.r_checkpoint(argparse.Namespace(id=SID, public=True, repos=[repo]))
        ref = 'refs/warpdrive/checkpoints/' + SID
        self.assertEqual(g(origin, 'show', f'{ref}:a.txt'), 'work in progress\n')
        self.assertNotIn('junk.tmp', g(origin, 'ls-tree', '--name-only', ref).split())

    def test_checkpoint_pushes_head_when_the_wip_capture_fails(self):
        repo = self.make_repo('proj')
        origin = os.path.join(self.tmp, 'github.com', 'proj.git')
        os.makedirs(origin)
        g(origin, 'init', '-q', '--bare')
        g(repo, 'remote', 'add', 'origin', origin)
        g(repo, 'push', '-q', 'origin', 'main')
        write(os.path.join(repo, 'a.txt'), 'uncommitted\n')      # tracked WIP
        write(os.path.join(repo, '.git', 'index.lock'), '')      # blocks git stash create
        wd.r_checkpoint(argparse.Namespace(id=SID, public=True, repos=[repo]))
        ref = 'refs/warpdrive/checkpoints/' + SID
        self.assertEqual(g(origin, 'rev-parse', ref), g(repo, 'rev-parse', 'HEAD'))  # HEAD, not a WIP commit
        self.assertIn('could not capture uncommitted work', sys.stdout.getvalue())

    def test_checkpoint_skips_a_repo_without_a_github_origin(self):
        repo = self.make_repo('proj')
        origin = os.path.join(self.tmp, 'elsewhere', 'proj.git')
        os.makedirs(origin)
        g(origin, 'init', '-q', '--bare')
        g(repo, 'remote', 'add', 'origin', origin)
        g(repo, 'push', '-q', 'origin', 'main')
        wd.r_checkpoint(argparse.Namespace(id=SID, public=True, repos=[repo]))
        self.assertEqual(g(origin, 'for-each-ref', 'refs/warpdrive/').strip(), '')

    def test_checkpoint_goes_only_to_a_repo_github_hides(self):
        repo = self.make_repo('proj')
        origin = os.path.join(self.tmp, 'github.com', 'proj.git')
        os.makedirs(origin)
        g(origin, 'init', '-q', '--bare')
        g(repo, 'remote', 'add', 'origin', origin)
        a = argparse.Namespace(id=SID, public=False, repos=[repo])

        def refs(answer):
            with mock.patch.object(wd.urllib.request, 'urlopen', side_effect=answer):
                wd.r_checkpoint(a)
            return g(origin, 'for-each-ref', 'refs/warpdrive/').strip()

        def http(code):
            return wd.urllib.error.HTTPError('u', code, '', None, None)
        for answer in ([contextlib.nullcontext()], http(429), http(500), OSError('no network')):  # public, or not known
            self.assertEqual(refs(answer), '')
        self.assertIn('no checkpoint', sys.stdout.getvalue())
        self.assertIn(SID, refs(http(401)))

    def test_is_private_reads_every_kind_of_github_url(self):
        for url in ('https://github.com/o/r', 'https://github.com/o/r.git/', 'https://user@github.com/o/r.git',
                    'git@github.com:o/r.git', 'git@github.com-work:o/r', 'ssh://git@ssh.github.com:443/o/r.git'):
            with mock.patch.object(wd.urllib.request, 'urlopen', return_value=contextlib.nullcontext()) as get:
                self.assertFalse(wd.is_private(url))
            self.assertEqual(get.call_args[0][0], 'https://github.com/o/r.git/info/refs?service=git-upload-pack')

    def test_launch_sources_env_and_switches_account(self):
        bin_dir = os.path.join(self.tmp, 'bin')
        out = os.path.join(self.tmp, 'out')
        write(os.path.join(bin_dir, 'claude'),
              f'#!/bin/sh\n{{ echo "$@"; echo "dir=$CLAUDE_CONFIG_DIR"; echo "token=$CLAUDE_CODE_OAUTH_TOKEN"; '
              f'echo "foo=$FOO"; }} > {out}\n', 0o755)
        write(os.path.join(self.rhome, '.config/warpdrive/env.sh'), 'export FOO=bar\nexport CLAUDE_CODE_OAUTH_TOKEN=t\n')
        env = dict(os.environ, HOME=self.rhome, PATH=bin_dir + ':/usr/bin:/bin')
        subprocess.run([sys.executable, SCRIPT, 'remote', 'launch', '--agent', 'claude-code', '--id', SID,
                        '--config-dir', '~/.claude-personal', '--prompt', 'carry on'], env=env, check=True)
        self.assertEqual(read(out).decode().splitlines(),
                         [f'--resume {SID} carry on', f'dir={self.rhome}/.claude-personal', 'token=', 'foo=bar'])

    def test_setup_remote_without_a_keychain_says_where_the_token_goes(self):
        self.cfg['accounts'][0]['keychain_token'] = 'setup-token'
        real = shutil.which
        with mock.patch.object(wd.shutil, 'which', lambda x, **kw: None if x == 'security' else real(x, **kw)):
            self.assertEqual(wd.setup_remote(self.cfg), 0)
        self.assertIn('~/.config/warpdrive/tokens/default', sys.stdout.getvalue())

    def test_setup_remote_is_idempotent(self):
        self.cfg['env_vars'] = ['WD_TEST_VAR']
        with mock.patch.dict(os.environ, {'WD_TEST_VAR': "it's set"}):
            self.assertEqual(wd.setup_remote(self.cfg), 0)
            self.assertEqual(wd.setup_remote(self.cfg), 0)
        self.assertTrue(os.access(os.path.join(self.rhome, '.local/bin/warpdrive'), os.X_OK))
        rc = read(os.path.join(self.rhome, '.bashrc')).decode()
        self.assertEqual(rc.count('warpdrive/shell.sh'), 2)  # one line: the test and the source
        shell = read(os.path.join(self.rhome, '.config/warpdrive/shell.sh')).decode()
        self.assertIn("alias claude-personal='env -u CLAUDE_CODE_OAUTH_TOKEN", shell)
        env_sh = os.path.join(self.rhome, '.config/warpdrive/env.sh')
        self.assertEqual(stat.S_IMODE(os.stat(env_sh).st_mode), 0o600)
        out = subprocess.run(['sh', '-c', f'. {env_sh}; printf %s "$WD_TEST_VAR"'], capture_output=True, text=True)
        self.assertEqual(out.stdout, "it's set")

    def test_sync_config(self):
        ldir = os.path.join(self.lhome, '.claude')
        proj = os.path.join(self.work, 'proj')
        write(os.path.join(ldir, 'settings.json'), json.dumps({'statusLine': {'command': f'{self.work}/bin/sl.sh'}}))
        write(os.path.join(ldir, 'CLAUDE.md'), 'be nice\n')
        write(os.path.join(ldir, 'hooks/pre.sh'), '#!/bin/sh\n', 0o755)
        write(os.path.join(ldir, 'plugins/m/node_modules/x.js'), 'junk')
        write(os.path.join(ldir, 'plugins/installed_plugins.json'), '{"version": 2, "plugins": {}}')
        write(os.path.join(ldir, 'plugins/known_marketplaces.json'), json.dumps(
            {'gh': {'source': {'source': 'github', 'repo': 'o/r'}}, 'mine': {'source': {'source': 'directory', 'path': '/x'}}}))
        write(os.path.join(ldir, 'plugins/cache/gh/p/1.0/plugin.json'), '{}')
        write(os.path.join(ldir, 'plugins/cache/mine/p/1.0/plugin.json'), '{}')
        write(os.path.join(ldir, 'plugins/marketplaces/gh/README.md'), 'clone\n')
        write(os.path.join(self.tmp, 'shared-skill/SKILL.md'), 'skill\n')
        os.makedirs(os.path.join(ldir, 'skills'), exist_ok=True)
        os.symlink(os.path.join(self.tmp, 'shared-skill'), os.path.join(ldir, 'skills/linked'))
        write(os.path.join(ldir, 'projects', wd.slug(proj), 'memory/MEMORY.md'), 'local memory\n')
        write(os.path.join(ldir, 'projects', wd.slug(proj), f'{SID}.jsonl'), '{}\n')
        write(os.path.join(self.lhome, '.claude.json'), json.dumps(
            {'mcpServers': {'m': {'command': 'mcp-thing'}}, 'oauthAccount': 'local',
             'projects': {proj: {'hasTrustDialogAccepted': True, 'allowedTools': ['x'], 'history': ['secret']}}}))
        rdir = os.path.join(self.rhome, '.claude')
        rmem = os.path.join(rdir, 'projects', wd.slug(self.mirror_of(proj)), 'memory')
        write(os.path.join(rmem, 'remote-only.md'), 'from the remote\n')
        write(os.path.join(self.rhome, '.claude.json'), json.dumps({'oauthAccount': 'remote', 'userID': 'r'}))
        self.assertEqual(wd.sync_config(self.cfg), 0)
        self.assertIn(f'{self.mirror}/bin/sl.sh', read(os.path.join(rdir, 'settings.json')).decode())
        self.assertEqual(read(os.path.join(rdir, 'CLAUDE.md')), b'be nice\n')
        self.assertTrue(os.access(os.path.join(rdir, 'hooks/pre.sh'), os.X_OK))
        self.assertFalse(os.path.exists(os.path.join(rdir, 'plugins/m/node_modules')))
        # The remote installs plugins itself and keeps its own plugin lists.
        self.assertFalse(os.path.exists(os.path.join(rdir, 'plugins')))
        # A skill linked from outside the config dir arrives as files: its target is not on the remote.
        self.assertFalse(os.path.islink(os.path.join(rdir, 'skills/linked')))
        self.assertEqual(read(os.path.join(rdir, 'skills/linked/SKILL.md')), b'skill\n')
        self.assertEqual(read(os.path.join(rmem, 'MEMORY.md')), b'local memory\n')
        self.assertFalse(os.path.exists(os.path.join(os.path.dirname(rmem), f'{SID}.jsonl')))
        self.assertEqual(read(os.path.join(ldir, 'projects', wd.slug(proj), 'memory/remote-only.md')),
                         b'from the remote\n')
        rj = json.loads(read(os.path.join(self.rhome, '.claude.json')))
        self.assertEqual((rj['oauthAccount'], rj['userID']), ('remote', 'r'))
        self.assertEqual(rj['mcpServers'], {'m': {'command': 'mcp-thing'}})
        self.assertEqual(rj['projects'][self.mirror_of(proj)],
                         {'hasTrustDialogAccepted': True, 'allowedTools': ['x']})

    def test_sync_config_copies_links_when_paths_differ(self):
        ldir, rdir = os.path.join(self.lhome, '.claude'), os.path.join(self.rhome, '.claude')
        dot = os.path.join(self.tmp, 'dotfiles')
        write(os.path.join(ldir, 'CLAUDE.md'), 'be nice\n')
        write(os.path.join(dot, 'settings.json'), json.dumps({'statusLine': {'command': f'{self.work}/bin/sl.sh'}}))
        write(os.path.join(dot, 'style.md'), 'style\n')
        os.symlink(os.path.join(dot, 'settings.json'), os.path.join(ldir, 'settings.json'))
        os.makedirs(os.path.join(ldir, 'skills'))
        os.symlink(os.path.join(dot, 'style.md'), os.path.join(ldir, 'skills/style.md'))
        os.symlink('../CLAUDE.md', os.path.join(ldir, 'skills/rel.md'))
        os.symlink(os.path.join(ldir, 'CLAUDE.md'), os.path.join(ldir, 'skills/abs.md'))
        self.assertEqual(wd.sync_config(self.cfg), 0)
        self.assertFalse(os.path.islink(os.path.join(rdir, 'settings.json')))
        self.assertIn(f'{self.mirror}/bin/sl.sh', read(os.path.join(rdir, 'settings.json')).decode())
        self.assertFalse(os.path.islink(os.path.join(rdir, 'skills/style.md')))
        self.assertEqual(read(os.path.join(rdir, 'skills/style.md')), b'style\n')
        self.assertEqual(os.readlink(os.path.join(rdir, 'skills/rel.md')), '../CLAUDE.md')
        self.assertFalse(os.path.islink(os.path.join(rdir, 'skills/abs.md')), 'a local absolute path means nothing there')
        self.assertEqual(read(os.path.join(rdir, 'skills/abs.md')), b'be nice\n')

    def test_memory_pull_never_follows_links(self):
        ldir, rdir = os.path.join(self.lhome, '.claude'), os.path.join(self.rhome, '.claude')
        proj, proj2 = os.path.join(self.work, 'proj'), os.path.join(self.work, 'proj2')
        rmem = os.path.join(rdir, 'projects', wd.slug(self.mirror_of(proj)), 'memory')
        secret = os.path.join(self.tmp, 'id_ed25519')
        write(secret, 'PRIVATE KEY\n')
        write(os.path.join(rmem, 'ok.md'), 'fine\n')
        os.symlink(secret, os.path.join(rmem, 'leak.md'))
        # Here, a project dir that is a link to somewhere else.
        outside = os.path.join(self.tmp, 'outside')
        os.makedirs(outside)
        os.makedirs(os.path.join(ldir, 'projects'))
        os.symlink(outside, os.path.join(ldir, 'projects', wd.slug(proj2)))
        write(os.path.join(rdir, 'projects', wd.slug(self.mirror_of(proj2)), 'memory/x.md'), 'x\n')
        wd.sync_memory(self.cfg, self.remote, ldir, rdir)
        lmem = os.path.join(ldir, 'projects', wd.slug(proj), 'memory')
        self.assertEqual(read(os.path.join(lmem, 'ok.md')), b'fine\n')
        self.assertFalse(os.path.lexists(os.path.join(lmem, 'leak.md')), 'a remote link must not copy a local secret')
        self.assertFalse(os.path.exists(os.path.join(outside, 'memory/x.md')))

    def test_trust_keeps_entries_written_in_parallel(self):
        p = os.path.join(self.tmp, 'account.json')
        real_read = wd.read_json

        def slow(path, default=None):  # widen the read-modify-write window
            d = real_read(path, default)
            time.sleep(0.2)
            return d

        with mock.patch.object(wd, 'read_json', side_effect=slow):
            ts = [threading.Thread(target=wd.r_trust, args=(argparse.Namespace(json=p, path=f'/p{i}'),))
                  for i in range(4)]
            for t in ts:
                t.start()
            for t in ts:
                t.join()
        self.assertEqual(sorted(json.loads(read(p))['projects']), ['/p0', '/p1', '/p2', '/p3'])

    def test_trust_takes_claude_codes_config_lock(self):
        p = os.path.join(self.tmp, '.claude.json')
        os.mkdir(p + '.lock')  # Claude Code is saving its config (proper-lockfile makes this directory)
        threading.Timer(0.3, os.rmdir, [p + '.lock']).start()
        t = time.time()
        wd.r_trust(argparse.Namespace(json=p, path='/p'))
        self.assertGreater(time.time() - t, 0.25, 'waited for Claude to finish')
        self.assertFalse(os.path.lexists(p + '.lock'), 'leaves nothing that blocks the next Claude save')
        write(p + '.lock', '')  # left by an older warpdrive
        os.utime(p + '.lock', (time.time() - 60,) * 2)
        wd.r_trust(argparse.Namespace(json=p, path='/q'))
        self.assertEqual(sorted(json.loads(read(p))['projects']), ['/p', '/q'])
        self.assertFalse(os.path.lexists(p + '.lock'))

    def test_lock_is_exclusive(self):
        os.makedirs(wd.state_dir(), exist_ok=True)
        holder = subprocess.Popen([sys.executable, '-c', (
            'import fcntl,sys,time; f=open(sys.argv[1],"a+"); fcntl.flock(f, fcntl.LOCK_EX); '
            'print("held", flush=True); time.sleep(5)'), os.path.join(wd.state_dir(), 'lock')],
            stdout=subprocess.PIPE, text=True)
        self.addCleanup(lambda: (holder.kill(), holder.wait(), holder.stdout.close()))
        self.assertEqual(holder.stdout.readline().strip(), 'held')
        with self.assertRaisesRegex(wd.WdError, 'lock'):
            with wd.locked(timeout=0.5):
                pass
        holder.kill()
        holder.wait()
        with wd.locked(timeout=2):
            pass


# ---------------------------------------------------------------- checks on what comes from outside


class TrustTests(Base):
    def test_remote_snapshot_is_checked(self):
        root = self.make_repo()
        good = wd.snapshot(root)
        self.assertEqual(wd.checked_snapshot(root, good), good)
        for bad in ({'worktree': '--output=/tmp/x'}, {'head': 'HEAD'}, {'branch': 'a..b'}, {'branch': '-x'}):
            with self.subTest(bad), self.assertRaises(wd.WdError):
                wd.checked_snapshot(root, dict(good, **bad))

    def test_remote_paths_stay_inside(self):
        root = os.path.join(self.work, 'proj')
        staged = os.path.join(self.tmp, 'staged')
        write(os.path.join(staged, 'x'), 'x\n')
        for rel in ('../outside', '/etc/x', 'a/../../b', 'a\nb'):
            with self.subTest(rel), self.assertRaises(wd.WdError):
                wd.place_back(root, [rel], staged, {}, 'abcd1234')
        self.assertFalse(os.path.exists(os.path.join(self.work, 'outside')))
        # Nor through a symlinked directory.
        os.makedirs(root)
        os.symlink(self.tmp, os.path.join(root, 'link'))
        write(os.path.join(staged, 'link/evil'), 'x\n')
        self.assertEqual(wd.place_back(root, ['link/evil'], staged, {}, 'abcd1234'), ([], []))
        self.assertFalse(os.path.exists(os.path.join(self.tmp, 'evil')))

    def test_ignored_repos_and_worktrees_are_not_copied(self):
        repo = self.make_repo('proj')
        write(os.path.join(repo, '.gitignore'), '.claude/worktrees/\nlocal/\n')
        write(os.path.join(repo, '.claude/worktrees/wt1/.git'), 'gitdir: ../../../.git/worktrees/wt1\n')
        write(os.path.join(repo, '.claude/worktrees/wt1/app.rb'), 'x')
        write(os.path.join(repo, 'local/notes.txt'), 'keep me')
        write(os.path.join(repo, 'local/clone/.git/HEAD'), 'ref: refs/heads/main\n')
        write(os.path.join(repo, 'local/clone/src.py'), 'x')
        files, dropped = wd.ignored_manifest(repo, wd.REGENERABLE, 10)
        self.assertEqual(sorted(files), ['local/notes.txt'])
        self.assertIn('.claude/worktrees/wt1/ (a repo or worktree of its own)', dropped)
        self.assertIn('local/clone/ (a repo or worktree of its own)', dropped)
        files, dropped = wd.dir_manifest(os.path.join(repo, 'local'), wd.REGENERABLE, 10)
        self.assertEqual((sorted(files), dropped), (['notes.txt'], ['clone/ (a repo or worktree of its own)']))

    def test_ignored_repo_named_in_gitignore_and_symlink_to_repo(self):
        repo = self.make_repo('proj')
        write(os.path.join(repo, '.gitignore'), 'clone/\nlocal/\n')
        write(os.path.join(repo, 'clone/.git/HEAD'), 'ref: refs/heads/main\n')
        write(os.path.join(repo, 'clone/src.py'), 'x')
        write(os.path.join(repo, 'local/notes.txt'), 'keep me')
        os.symlink(os.path.join(repo, 'clone'), os.path.join(repo, 'local/link'))
        files, dropped = wd.ignored_manifest(repo, wd.REGENERABLE, 10)
        self.assertEqual(sorted(files), ['local/link', 'local/notes.txt'])
        self.assertEqual(dropped, ['clone/ (a repo or worktree of its own)'])

    def test_config_files_still_sync_cloned_skills_and_skills_repos(self):
        root = os.path.join(self.tmp, 'claude')
        write(os.path.join(root, 'skills/a.md'), 'x')
        write(os.path.join(root, 'skills/.git/HEAD'), 'ref: refs/heads/main\n')
        write(os.path.join(root, 'skills/foo/SKILL.md'), 'x')
        write(os.path.join(root, 'skills/foo/.git/HEAD'), 'ref: refs/heads/main\n')
        self.assertEqual(sorted(wd.config_files(root, wd.REGENERABLE, [], {'skills'})),
                         ['skills/a.md', 'skills/foo/SKILL.md'])

    def test_plan_gives_a_worktree_inside_a_counted_repo_its_own_entry(self):
        repo = self.make_repo('proj')
        write(os.path.join(repo, '.gitignore'), '.claude/worktrees/\n')
        wt = os.path.join(repo, '.claude/worktrees/wt1')
        write(os.path.join(wt, '.git'), 'gitdir: x\n')
        write(os.path.join(wt, 'app.rb'), 'x')
        with mock.patch.object(wd, 'toplevel', lambda p: wt if p.startswith(wt) else repo):
            f = os.path.join(self.tmp, 's.jsonl')
            lines = [{'type': 'assistant', 'message': {'content': [
                {'type': 'tool_use', 'input': {'file_path': os.path.join(repo, 'a.txt')}},
                {'type': 'tool_use', 'input': {'file_path': os.path.join(wt, 'app.rb')}}]}}]
            write(f, '\n'.join(json.dumps(x) for x in lines) + '\n')
            s = {'id': 'abcdef012', 'local_cwd': self.tmp, 'local_session_file': f}
            wd.plan(self.cfg, s)
        self.assertEqual(sorted(s['repos']), sorted([repo, wt]))

    def test_regenerable(self):
        names = wd.REGENERABLE
        for rel, want in (('pkg.egg-info/PKG-INFO', True), ('.yarn/cache/x.zip', True), ('.yarn/releases/y.js', False),
                          ('_build/dev/lib.beam', True), ('src/.env', False), ('deps/x', False)):
            with self.subTest(rel):
                self.assertEqual(wd.is_regenerable(rel, names), want)
        repo = self.make_repo()
        write(os.path.join(repo, '.gitignore'), 'deps/\n*.dat2\n')
        write(os.path.join(repo, 'mix.lock'), '')
        write(os.path.join(repo, 'deps/jason/mix.exs'), 'x')
        write(os.path.join(repo, 'small.dat2'), b'x' * 10)
        write(os.path.join(repo, 'large.dat2'), b'x' * 900000)
        write(os.path.join(repo, 'large2.dat2'), b'x' * 900000)
        with mock.patch.object(wd, 'file_sig', wraps=wd.file_sig) as sig:
            files, dropped = wd.ignored_manifest(repo, names, 1, total_mb=1)
        self.assertEqual(sorted(files), ['large.dat2', 'small.dat2'])
        self.assertTrue(any('large2.dat2' in d and 'total' in d for d in dropped), dropped)
        self.assertEqual(sorted(os.path.basename(c[0][0]) for c in sig.call_args_list), ['large.dat2', 'small.dat2'],
                         'files over the total are never read')

    def test_credentials_never_reach_logs(self):
        url = 'https://user:s3cr3t-token@127.0.0.1:9/x.git'
        out = self.remote.run(['ensure-repo', os.path.join(self.mirror, 'cloned'), url])
        self.assertIn('clone of https://127.0.0.1:9/x.git', out)
        rlog = read(os.path.join(self.rhome, '.local/state/warpdrive/warpdrive.log')).decode()
        self.assertIn('clone of https://127.0.0.1:9/x.git', rlog)
        with self.assertRaises(wd.WdError) as cm:
            wd.run(['git', 'ls-remote', url], env=wd.GIT_ENV)
        wd.say(f'origin {url}')
        for text in (out, rlog, str(cm.exception), sys.stdout.getvalue(),
                     read(os.path.join(wd.state_dir(), 'warpdrive.log')).decode()):
            self.assertNotIn('s3cr3t', text)

    def test_bad_session_id_and_config_values(self):
        agent = self.agent_process()
        write(os.path.join(self.lhome, '.claude/sessions', f'{agent.pid}.json'),
              json.dumps({'pid': agent.pid, 'sessionId': 'x; rm -rf ~', 'cwd': self.work}))
        self.hc.add('t1', foreground={'pid': agent.pid}, status={'app': 'claude-code', 'state': 'idle'})
        with self.assertRaisesRegex(wd.WdError, 'unexpected Claude session id'):
            wd.resolve(self.cfg, self.hc, 't1')
        cfgp = wd.config_path()
        good = read(cfgp)
        for patch in ({'env_vars': ['A;B']}, {'accounts': [{'name': 'x y', 'local_dir': '~/.c', 'local_json': '~/.j'}]}):
            with self.subTest(patch):
                write(cfgp, json.dumps(dict(json.loads(good), **patch)))
                with self.assertRaises(wd.WdError):
                    wd.load_config()
        write(cfgp, json.dumps({k: v for k, v in json.loads(good).items() if k != 'accounts'}))
        self.assertEqual(wd.load_config()['remote']['home_links'], ['.claude', '.codex'])

    def test_one_remote_config_is_a_one_item_list(self):
        self.assertEqual(len(self.cfg['remotes']), 1)
        self.assertIs(self.cfg['remotes'][0], self.cfg['remote'])
        self.assertIs(self.cfg['path_map'], self.cfg['remote']['path_map'])

    def test_remotes_config_is_checked(self):
        cfgp = wd.config_path()
        good = json.loads(read(cfgp))
        r = good['remote']
        rest = {k: v for k, v in good.items() if k != 'remote'}
        for patch in (dict(good, remotes=[r]), dict(rest, remotes=[]), dict(rest, remotes=[{'hc_machine': 'x'}]),
                      dict(rest, remotes=[r, dict(r, hc_machine='other')]),
                      dict(rest, remotes=[r, dict(r, name='other')]),
                      dict(rest, remotes=[dict(r, name='-x')]),
                      dict(rest, remotes=[dict(r, path_map=[['work', '/x']])])):
            with self.subTest(patch.get('remotes')):
                write(cfgp, json.dumps(patch))
                with self.assertRaises(wd.WdError):
                    wd.load_config()
        write(cfgp, json.dumps(dict(rest, remotes=[r, dict(r, name='b', hc_machine='b')])))
        self.assertEqual(wd.load_config()['remotes'][1]['path_map'], [[self.work, self.mirror]])

    def test_remote_view(self):
        self.two_remotes()
        v = wd.remote_view(self.cfg, 'mini')
        self.assertEqual((v['remote']['name'], v['path_map']), ('mini', [[self.work, self.mirror2]]))
        self.assertIs(v['remotes'], self.cfg['remotes'])
        self.assertEqual((self.cfg['remote']['name'], self.cfg['path_map']), ('spark', [[self.work, self.mirror]]))
        with self.assertRaisesRegex(wd.WdError, 'remotes: spark, mini'):
            wd.remote_view(self.cfg, 'nope')

    def test_remote_name_of_old_state(self):
        self.two_remotes()
        self.assertEqual(wd.remote_name(self.cfg, {'remote_terminal': 'mini/t5'}), 'mini')
        self.assertEqual(wd.remote_name(self.cfg, {'remote_terminal': None}), 'spark')
        self.assertEqual(wd.remote_name(self.cfg, {'remote': 'mini', 'remote_terminal': 'spark/t5'}), 'mini')

    def test_timeouts_and_missing_hc(self):
        with self.assertRaisesRegex(wd.WdError, 'no answer'):
            wd.run(['sleep', '5'], timeout=0.3)
        with mock.patch.dict(os.environ, {'PATH': self.tmp}):
            with self.assertRaisesRegex(wd.HcError, 'hc not found'):
                wd.HerdrHarness().get('t1')

    def test_herdr_run_argv(self):
        h = wd.HerdrHarness()
        with mock.patch.object(h, 'call', return_value={'address': 't7'}) as call:
            self.assertEqual(h.run('cmd', machine='spark', name='wd-x', cwd='/w',
                                   labels={'warpdrive': 'id', 'herdr.space': 'sp1'}), 'spark/t7')
            with mock.patch.dict(os.environ, {'SHELL': '/bin/zsh'}):
                self.assertEqual(h.run('cmd', cwd='/w'), 't7')
        self.assertEqual(call.call_args_list, [
            mock.call('run', '--on', 'spark', '--bg', '--name', 'wd-x', '--outlive-parent', '--no-parent',
                      '--cwd', '/w', '--label', 'warpdrive=id', '--label', 'herdr.space=sp1', 'cmd'),
            mock.call('run', '--bg', '--outlive-parent', '--no-parent', '--cwd', '/w',
                      "/bin/zsh -lic 'cmd; exec /bin/zsh -l'")])  # a shell stays after a local one

    def rsync_exits(self, *codes):
        """Remote.rsync with rsync exiting with codes in turn; returns the rsync calls."""
        calls = []

        def run(cmd, **kw):
            calls.append(cmd)
            return subprocess.CompletedProcess(cmd, codes[len(calls) - 1], '', 'rsync: connection unexpectedly closed')
        with mock.patch.object(wd, 'run', run):
            self.remote.rsync(['-t', 'src', 'dst'])
        return calls

    def test_rsync_retries_once_when_the_link_drops(self):
        self.assertEqual(len(self.rsync_exits(12, 0)), 2)
        self.assertIn('trying once more', read(os.path.join(wd.state_dir(), 'warpdrive.log')).decode())
        with self.assertRaisesRegex(wd.WdError, 'copying src to dst failed: rsync: connection unexpectedly closed'):
            self.rsync_exits(255, 255)  # only once

    def test_rsync_does_not_retry_what_a_retry_cannot_fix(self):
        with self.assertRaisesRegex(wd.WdError, 'copying src to dst failed'):
            self.rsync_exits(23, 0)  # partial transfer: a missing or unreadable file fails again

    def test_rsync_paths_with_spaces_and_quotes(self):
        bin_dir = os.path.join(self.tmp, 'bin')
        # Stands in for ssh as sshd runs it: the remote command goes through a shell.
        write(os.path.join(bin_dir, 'ssh'), '#!/bin/sh\nwhile [ "$1" = -o ]; do shift 2; done\nshift\nexec sh -c "$*"\n', 0o755)
        cfg = json.loads(json.dumps(self.cfg))
        cfg['remote'].update(ssh='fakehost')
        remote = wd.Remote(cfg)
        src = os.path.join(self.tmp, 'src')
        write(os.path.join(src, 'f.txt'), 'hello\n')
        dst = os.path.join(self.tmp, "my repo", "it's $(touch pwned)")
        os.makedirs(dst)
        back = os.path.join(self.tmp, 'back')
        with mock.patch.dict(os.environ, {'PATH': bin_dir + ':' + os.environ['PATH']}):
            wd.push_files(remote, src, ['f.txt'], dst)
            wd.pull_files(remote, dst, ['f.txt'], back)
        self.assertEqual(read(os.path.join(dst, 'f.txt')), b'hello\n')
        self.assertEqual(read(os.path.join(back, 'f.txt')), b'hello\n')
        self.assertFalse(os.path.exists(os.path.join(self.tmp, 'pwned')))


# ---------------------------------------------------------------- update


class QuietHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *args):
        pass


class UpdateTests(Base):
    """A fake GitHub on localhost: latest.json plays /releases/latest, beside the tarball and SHA256SUMS."""

    def setUp(self):
        super().setUp()
        self.site = os.path.join(self.tmp, 'site')
        os.makedirs(self.site)
        srv = http.server.ThreadingHTTPServer(('127.0.0.1', 0), functools.partial(QuietHandler, directory=self.site))
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        self.base = f'http://127.0.0.1:{srv.server_address[1]}'
        # This copy looks like an install.sh install, not the git checkout the tests run from.
        self.installed = os.path.join(self.lhome, '.local/bin/warpdrive')
        write(self.installed, read(SCRIPT), 0o755)
        for p in (mock.patch.dict(os.environ, {'WARPDRIVE_RELEASES_URL': self.base + '/latest.json'}),
                  mock.patch.object(wd, 'SCRIPT', self.installed)):
            p.start()
            self.addCleanup(p.stop)
        self.newer = f'{wd.semver(wd.VERSION)[0] + 1}.0.0'
        self.ran = os.path.join(self.lhome, 'install-ran')
        self.built = os.path.join(self.lhome, 'build-ran')
        self.rbin = os.path.join(self.rhome, '.local/bin/warpdrive')
        # A fake launchctl, so no test can restart a real WarpDrive; the job counts as loaded while self.loaded exists.
        fake = os.path.join(self.tmp, 'fakelaunchctl')
        self.launchctl_log, self.loaded = os.path.join(self.tmp, 'launchctl.log'), os.path.join(self.tmp, 'loaded')
        write(os.path.join(fake, 'launchctl'), f'#!/bin/sh\necho "$*" >> {self.launchctl_log}\n'
              f'[ "$1" != print ] || [ -e {self.loaded} ]\n', 0o755)
        write(self.loaded, '')
        p = mock.patch.dict(os.environ, {'PATH': fake + ':' + os.environ['PATH']})
        p.start()
        self.addCleanup(p.stop)

    def lock_state(self):
        os.makedirs(wd.state_dir(), exist_ok=True)
        with open(os.path.join(wd.state_dir(), 'lock'), 'a+') as f:
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return 'held'
            fcntl.flock(f, fcntl.LOCK_UN)
            return 'free'

    def launchctl(self):
        return read(self.launchctl_log).decode() if os.path.exists(self.launchctl_log) else ''

    def release(self, version, bad_sum=False, broken=False, bad_build=False, **fields):
        top = f'warpdrive-{version}'
        src = os.path.join(self.tmp, 'build', top)
        write(os.path.join(src, 'warpdrive'), self.script(version) + ('(' if broken else ''), 0o755)
        # Both record whether warpdrive's lock was held while they ran.
        lock = (f'$({sys.executable} -c "import fcntl, sys; fcntl.flock(open(sys.argv[1], \'a\'), fcntl.LOCK_EX | fcntl.LOCK_NB)" '
                '"$HOME/.local/state/warpdrive/lock" 2>/dev/null && echo free || echo held)')
        write(os.path.join(src, 'app/build.sh'), f'#!/bin/sh\necho {lock} > "$HOME/build-ran"\n'
              + ('exit 1\n' if bad_build else ''), 0o755)
        write(os.path.join(src, 'install.sh'), f'#!/bin/sh\necho "$WARPDRIVE_NO_RELOAD $1 {lock}" > "$HOME/install-ran"\necho a warning >&2\n', 0o755)
        name = top + '.tar.gz'
        with tarfile.open(os.path.join(self.site, name), 'w:gz') as tf:
            tf.add(src, top)
        digest = '0' * 64 if bad_sum else hashlib.sha256(read(os.path.join(self.site, name))).hexdigest()
        write(os.path.join(self.site, 'SHA256SUMS'), f'{digest}  {name}\n')
        assets = [{'name': n, 'browser_download_url': f'{self.base}/{n}'} for n in (name, 'SHA256SUMS')]
        write(os.path.join(self.site, 'latest.json'), json.dumps(dict(
            {'tag_name': 'v' + version, 'draft': False, 'prerelease': False, 'assets': assets}, **fields)))

    @staticmethod
    def script(version):
        # doctor records how it was run, and fails when ~/doctor-fails exists.
        return (f'#!/usr/bin/env python3\nimport os, sys\nif sys.argv[1:2] == ["doctor"]:\n'
                f'    open(os.path.expanduser("~/doctor-ran"), "a").write(" ".join(sys.argv[1:]) + "\\n")\n'
                f'    fails = os.path.exists(os.path.expanduser("~/doctor-fails"))\n'
                f'    print(("FAIL  " if fails else "ok    ") + "claude starts cleanly on " + sys.argv[-1])\n'
                f'    sys.exit(fails)\n'
                f'print("{version}")\n')

    def doctor_ran(self):
        p = os.path.join(self.lhome, 'doctor-ran')
        return read(p).decode() if os.path.exists(p) else ''

    def check(self):
        sys.stdout.truncate(0)
        sys.stdout.seek(0)
        self.assertEqual(wd.main(['update', '--check', '--json']), 0)
        return json.loads(sys.stdout.getvalue())

    def test_semver(self):
        self.assertEqual(wd.semver('v1.2.3'), (1, 2, 3))
        self.assertEqual(wd.semver('0.10.0'), (0, 10, 0))
        self.assertGreater(wd.semver('0.10.0'), wd.semver('0.9.9'))
        for bad in ('1.2', '01.2.3', '1.2.3-rc.1', '1.2.3\n', 'v', None):
            self.assertIsNone(wd.semver(bad), bad)

    def test_install_kind(self):
        cellar = os.path.join(self.tmp, 'brew/Cellar/warpdrive/0.1.0/bin/warpdrive')
        write(cellar, '')
        link = os.path.join(self.tmp, 'brew/bin/warpdrive')
        os.makedirs(os.path.dirname(link))
        os.symlink(cellar, link)
        checkout = os.path.join(self.tmp, 'checkout')
        os.makedirs(os.path.join(checkout, '.git'))
        self.assertEqual(wd.install_kind(link), 'brew')
        self.assertEqual(wd.install_kind(os.path.join(checkout, 'warpdrive')), 'git')
        self.assertEqual(wd.install_kind(), 'self')

    def test_check(self):
        self.release(self.newer)
        self.assertEqual(self.check(), {'current': wd.VERSION, 'latest': self.newer, 'update_available': True,
                                        'how': 'self'})
        self.assertFalse(os.path.exists(self.ran))

    def test_drafts_and_prereleases_do_not_count(self):
        for field in ('draft', 'prerelease'):
            self.release(self.newer, **{field: True})
            self.assertEqual((self.check()['latest'], self.check()['update_available']), (None, False))

    def test_update(self):
        self.release(self.newer)
        real_fetch, fetched = wd.fetch, []
        with mock.patch.object(wd, 'fetch', side_effect=lambda *a, **k: fetched.append(self.lock_state()) or real_fetch(*a, **k)):
            self.assertEqual(wd.main(['update', '--yes']), 0)
        # Download and build without the lock, so a lid close need not wait; install under it.
        self.assertEqual(fetched[1:], ['free', 'free'])  # [0] is the release lookup
        self.assertEqual(read(self.built), b'free\n')
        self.assertEqual(read(self.ran), b'1 --no-build held\n')  # WARPDRIVE_NO_RELOAD=1: install.sh leaves launchd alone
        self.assertIn('a warning\n', sys.stdout.getvalue())
        self.assertEqual(read(self.rbin), self.script(self.newer).encode())
        self.assertIn(f'updated warpdrive {wd.VERSION} to {self.newer}', sys.stdout.getvalue())
        # Run from a terminal: the old app would keep running, so update restarts its job.
        job = f'gui/{os.getuid()}/dev.warpdrive.app'
        self.assertEqual(self.launchctl(), f'print {job}\nkickstart -k {job}\n')

    def test_update_runs_the_launch_check_from_the_new_script_and_survives_its_failure(self):
        self.release(self.newer)
        self.assertEqual(wd.main(['update', '--yes']), 0)
        # The fake new script answered, not this process: the old code cannot match the remote's new copy.
        self.assertEqual(self.doctor_ran(), 'doctor --launch --remote spark\n')
        self.assertIn('ok    claude starts cleanly on spark', sys.stdout.getvalue())
        self.assertNotIn('needs attention', sys.stdout.getvalue())
        write(os.path.join(self.lhome, 'doctor-fails'), '')
        self.release(f'{wd.semver(wd.VERSION)[0] + 2}.0.0')
        self.assertEqual(wd.main(['update', '--yes']), 0)
        out = sys.stdout.getvalue()
        self.assertIn('FAIL  claude starts cleanly on spark', out)
        self.assertIn('then run: warpdrive doctor --launch --remote spark', out)
        self.assertEqual(read(self.rbin), self.script(f'{wd.semver(wd.VERSION)[0] + 2}.0.0').encode())  # kept

    def test_update_skips_the_launch_check_when_asked_and_from_the_app(self):
        self.release(self.newer)
        self.assertEqual(wd.main(['update', '--yes', '--no-launch-check']), 0)
        with mock.patch.dict(os.environ, {'WARPDRIVE_FROM_APP': '1'}):
            self.assertEqual(wd.main(['update', '--yes']), 0)
        self.assertTrue(os.path.exists(self.ran))
        self.assertEqual(self.doctor_ran(), '')

    def test_update_reaches_every_reachable_remote(self):
        self.two_remotes()
        self.release(self.newer)
        real = wd.install_self

        def install(remote, src=None, version=None):
            if remote.name == 'spark':
                raise wd.WdError('ssh: connect to host spark: timed out')
            return real(remote, src, version)
        with mock.patch.object(wd, 'install_self', install):
            self.assertEqual(wd.main(['update', '--yes']), 0)
        self.assertEqual(read(os.path.join(self.rhome2, '.local/bin/warpdrive')), self.script(self.newer).encode())
        self.assertFalse(os.path.exists(self.rbin))
        self.assertIn('spark was not updated', sys.stdout.getvalue())
        self.assertEqual(self.doctor_ran(), 'doctor --launch --remote mini\n')  # only the remote that took it

    def test_the_app_restarts_itself_after_its_own_update(self):
        self.release(self.newer)
        with mock.patch.dict(os.environ, {'WARPDRIVE_FROM_APP': '1'}):
            self.assertEqual(wd.main(['update', '--yes']), 0)
        self.assertTrue(os.path.exists(self.ran))
        self.assertEqual(self.launchctl(), '')  # a kickstart would kill the app mid-update; it exits 75 instead

    def test_update_without_the_app_loaded_restarts_nothing(self):
        os.remove(self.loaded)
        self.release(self.newer)
        self.assertEqual(wd.main(['update', '--yes']), 0)
        self.assertNotIn('kickstart', self.launchctl())

    def test_update_on_linux_restarts_the_lid_watcher(self):
        calls = []
        which = lambda x: '/usr/bin/systemctl' if x == 'systemctl' else None
        run = lambda cmd, **kw: calls.append(cmd) or types.SimpleNamespace(returncode=0, stdout='')
        with mock.patch.object(wd.shutil, 'which', which), mock.patch.object(wd, 'run', run):
            for kind in ('linux', 'wsl'):
                with mock.patch.object(wd, 'host_kind', return_value=kind):
                    wd.restart_app()
        self.assertEqual([c for c in calls if 'warpdrive.service' in c],
                         [['systemctl', '--user', 'try-restart', 'warpdrive.service']])

    def fake_windows(self, status, fail=''):
        """This machine is WSL, with a powershell.exe that answers status with these lines and fails the action fail."""
        log = os.path.join(self.tmp, 'powershell.log')
        write(os.path.join(self.tmp, 'fakelaunchctl/powershell.exe'), f'''#!/bin/sh
for a; do :; done
echo "$a" >> {log}
case "$a" in *" {fail or 'none'}"*) exit 1 ;; *" status") printf '%s\\r\\n' {status} ;; esac
''', 0o755)
        p = mock.patch.object(wd, 'host_kind', return_value='wsl')
        p.start()
        self.addCleanup(p.stop)
        return lambda: [x.split('" ', 1)[1] for x in read(log).decode().splitlines()]

    def test_update_restarts_the_windows_lid_helper(self):
        ran = self.fake_windows('installed=1 running=1')
        self.release(self.newer)
        self.assertEqual(wd.main(['update', '--yes']), 0)
        self.assertEqual((ran(), self.launchctl()), (['status', 'restart'], ''))
        self.assertNotIn('could not restart', sys.stdout.getvalue())
        self.fake_windows('installed=1', fail='restart')
        wd.restart_app()
        self.assertIn('could not restart the Windows lid helper', sys.stdout.getvalue())
        ran = self.fake_windows('installed=0')
        wd.restart_app()
        self.assertEqual(ran()[-1], 'status')
        write(os.path.join(self.tmp, 'fakelaunchctl/powershell.exe'), "#!/bin/sh\nprintf 'nicht verf\\374gbar'\n", 0o755)
        wd.restart_app()  # not UTF-8
        self.assertIn('Windows PowerShell failed', sys.stdout.getvalue())

    def test_doctor_checks_the_windows_lid_helper(self):
        good = 'installed=1 task=1 policy=0 running=1 holding=1 lid=0,0'
        for status, bad in ((good, []), ('installed=0', ['installed']),
                            (good.replace('running=1', 'running=0'), ['running']),
                            (good.replace('0,0', '1,0'), ['leaves the lid']),
                            (good.replace('holding=1', 'holding=0'), ['leaves the lid']),
                            (good.replace('policy=0', 'policy=1'), ['group policy'])):
            with self.subTest(status):
                self.fake_windows(status)
                failed = []
                wd.doctor_windows(lambda ok, what, fix=None, warn=False: ok or failed.append(what))
                self.assertEqual(len(failed), len(bad), failed)
                for what, want in zip(failed, bad):
                    self.assertIn(want, what)

    def test_notify_shows_a_windows_notification_from_wsl(self):
        ran = self.fake_windows('')
        wd.notify({'notify': True}, 'it\'s "$HOME" £5')
        name, text = ran()[0].split(' ')
        self.assertEqual((name, base64.b64decode(text).decode()), ('notify', 'it\'s "$HOME" £5'))
        wd.notify({'notify': False}, 'quiet')
        self.assertEqual(len(ran()), 1)

    def test_a_failed_build_installs_nothing(self):
        self.release(self.newer, bad_build=True)
        with mock.patch('sys.stderr', new_callable=io.StringIO) as err:
            self.assertEqual(wd.main(['update', '--yes']), 1)
        self.assertIn('did not build', err.getvalue())
        self.assertFalse(os.path.exists(self.ran))
        self.assertFalse(os.path.exists(self.rbin))
        self.assertEqual(self.launchctl(), '')

    def test_a_bad_checksum_installs_nothing(self):
        self.release(self.newer, bad_sum=True)
        with mock.patch('sys.stderr', new_callable=io.StringIO) as err:
            self.assertEqual(wd.main(['update', '--yes']), 1)
        self.assertIn('does not match its SHA256SUMS', err.getvalue())
        self.assertFalse(os.path.exists(self.ran))
        self.assertFalse(os.path.exists(self.rbin))

    def test_a_script_that_does_not_run_here_installs_nothing(self):
        self.release(self.newer, broken=True)
        with mock.patch('sys.stderr', new_callable=io.StringIO) as err:
            self.assertEqual(wd.main(['update', '--yes']), 1)
        self.assertIn('does not run on this Python', err.getvalue())
        self.assertFalse(os.path.exists(self.ran))
        self.assertFalse(os.path.exists(self.rbin))

    def test_a_version_that_is_not_semver_takes_any_release(self):
        self.release('0.0.1')
        with mock.patch.object(wd, 'VERSION', '0.2.0-rc.1'):
            self.assertTrue(self.check()['update_available'])

    def test_up_to_date_without_a_usable_release(self):
        self.release(self.newer, prerelease=True)
        self.assertEqual(wd.main(['update', '--yes']), 0)
        self.assertIn(f'warpdrive {wd.VERSION} is up to date\n', sys.stdout.getvalue())

    def test_never_downgrades(self):
        self.release('0.0.1')
        self.assertEqual(wd.main(['update', '--yes']), 0)
        self.assertFalse(os.path.exists(self.ran))
        self.assertFalse(self.check()['update_available'])

    def test_homebrew_and_git_copies_never_update_themselves(self):
        self.release(self.newer)
        for path, how in (('brew/Cellar/warpdrive/0.1.0/bin/warpdrive', 'brew upgrade warpdrive'),
                          ('checkout/warpdrive', 'pull')):
            path = os.path.join(self.tmp, path)
            write(path, read(SCRIPT))
            os.makedirs(os.path.join(self.tmp, 'checkout/.git'), exist_ok=True)
            with mock.patch.object(wd, 'SCRIPT', path):
                self.assertEqual(wd.main(['update', '--yes']), 1)
            self.assertIn(how, sys.stdout.getvalue())
        self.assertFalse(os.path.exists(self.ran))

    def test_asks_first(self):
        self.release(self.newer)
        with mock.patch('sys.stdin', io.StringIO()), mock.patch('sys.stderr', new_callable=io.StringIO) as err:
            self.assertEqual(wd.main(['update']), 1)
        self.assertIn('--yes', err.getvalue())
        self.assertFalse(os.path.exists(self.ran))

    def test_unpack_refuses_links_and_escapes(self):
        for name, kind in (('warpdrive-1.0.0/x', tarfile.SYMTYPE), ('warpdrive-1.0.0/../x', tarfile.REGTYPE),
                           ('other/x', tarfile.REGTYPE)):
            buf = io.BytesIO()
            with tarfile.open(fileobj=buf, mode='w:gz') as tf:
                ti = tarfile.TarInfo(name)
                ti.type, ti.linkname = kind, '/etc/passwd'
                tf.addfile(ti, io.BytesIO(b''))
            with self.assertRaises(wd.WdError):
                wd.unpack(buf.getvalue(), '1.0.0', os.path.join(self.tmp, 'out'))
        self.assertFalse(os.path.exists(os.path.join(self.tmp, 'x')))

    def ssh_remote(self, scp_bytes=None, ssh_exit=None):
        """A Remote over a fake ssh and scp that act on self.rhome; scp_bytes cuts the copy off there."""
        bin_dir = os.path.join(self.tmp, 'bin')
        run = f'exit {ssh_exit}' if ssh_exit else f'HOME={self.rhome} exec sh -c "$*"'
        write(os.path.join(bin_dir, 'ssh'), f'#!/bin/sh\nwhile [ "$1" = -o ]; do shift 2; done\nshift\n{run}\n', 0o755)
        copy = f'head -c {scp_bytes}' if scp_bytes else 'cat'
        write(os.path.join(bin_dir, 'scp'), '#!/bin/sh\nwhile [ "$1" = -q ] || [ "$1" = -o ]; do [ "$1" = -o ] && shift; shift; done\n'
              f'{copy} "$1" > "{self.rhome}/${{2#*:}}"\n' + ('exit 1\n' if scp_bytes else ''), 0o755)
        p = mock.patch.dict(os.environ, {'PATH': bin_dir + ':' + os.environ['PATH']})
        p.start()
        self.addCleanup(p.stop)
        cfg = json.loads(json.dumps(self.cfg))
        cfg['remote'].update(ssh='fakehost')
        return wd.Remote(cfg)

    def test_a_cut_off_push_leaves_the_old_remote_copy(self):
        old = read(SCRIPT).replace(f"VERSION = '{wd.VERSION}'".encode(), b"VERSION = '0.0.9'")
        write(self.rbin, old, 0o755)
        with self.assertRaises(wd.WdError):
            wd.remote_current(self.ssh_remote(scp_bytes=3000))
        self.assertEqual(read(self.rbin), old)

    def test_remote_current_replaces_a_broken_copy(self):
        write(self.rbin, read(SCRIPT)[:3000], 0o755)
        wd.remote_current(self.ssh_remote())
        self.assertEqual(read(self.rbin), read(SCRIPT))
        self.assertFalse(os.path.exists(os.path.join(self.rhome, '.local/bin/.warpdrive.new')))

    def test_remote_current_does_not_push_to_an_unreachable_remote(self):
        with self.assertRaises(wd.WdError):
            wd.remote_current(self.ssh_remote(ssh_exit=255))
        self.assertFalse(os.path.exists(self.rbin))

    def test_remote_current(self):
        wd.remote_current(self.remote)
        self.assertFalse(os.path.exists(self.rbin))  # same version: nothing pushed
        with mock.patch.object(wd, 'VERSION', '9.9.9'):
            wd.remote_current(wd.Remote(self.cfg))
        self.assertTrue(os.path.exists(self.rbin))


# ---------------------------------------------------------------- herdr-mod

class HerdrModTests(Base):
    def setUp(self):
        super().setUp()
        os.environ.pop('HERDR_APP_HOME', None)  # Base's patch.dict puts it back
        self.app_home = os.path.join(self.lhome, '.config/herdr-app')
        self.dst = os.path.join(self.app_home, 'mods/warpdrive')
        os.makedirs(self.app_home)

    def shipped(self, f):
        return read(os.path.join(ROOT, 'herdr/warpdrive', f))

    def test_install_without_herdr_app_copies_and_says_it_did_not_check(self):
        with mock.patch.object(wd, 'HERDR_APP', os.path.join(self.tmp, 'absent')):
            self.assertEqual(wd.main(['herdr-mod', 'install']), 0)
        for f in wd.HERDR_MOD_FILES:
            self.assertEqual(read(os.path.join(self.dst, f)), self.shipped(f))
        self.assertEqual(sorted(os.listdir(self.dst)), ['main.js', 'mod.json'])
        self.assertIn('not checked', sys.stdout.getvalue())
        self.assertFalse(os.path.exists(self.herdr_log))

    def test_install_runs_herdr_app_check(self):
        self.assertEqual(wd.main(['herdr-mod', 'install']), 0)
        self.assertEqual(read(self.herdr_log).decode().split(), ['check', self.dst])
        self.assertIn('check passed', sys.stdout.getvalue())

    def test_a_failed_check_fails_the_install(self):
        write(wd.HERDR_APP, '#!/bin/sh\necho "main.js:3: boom"\nexit 1\n', 0o755)
        with mock.patch('sys.stderr', new_callable=io.StringIO) as err:
            self.assertEqual(wd.main(['herdr-mod', 'install']), 1)
        self.assertIn('boom', err.getvalue())

    def test_uninstall_removes_it_and_install_again_is_fine(self):
        self.assertEqual(wd.main(['herdr-mod', 'install']), 0)
        self.assertEqual(wd.main(['herdr-mod', 'install']), 0)  # over its own copy
        self.assertEqual(wd.main(['herdr-mod', 'uninstall']), 0)
        self.assertFalse(os.path.exists(self.dst))
        self.assertEqual(wd.main(['herdr-mod', 'uninstall']), 0)
        self.assertTrue(os.path.isdir(self.app_home))

    def test_leaves_someone_elses_folder_alone(self):
        write(os.path.join(self.dst, 'main.js'), 'export default 1;\n')
        with mock.patch('sys.stderr', new_callable=io.StringIO):
            self.assertEqual(wd.main(['herdr-mod', 'install']), 1)
            self.assertEqual(wd.main(['herdr-mod', 'uninstall']), 1)
        self.assertEqual(read(os.path.join(self.dst, 'main.js')), b'export default 1;\n')

    def test_no_herdr_app_folder(self):
        shutil.rmtree(self.app_home)
        with mock.patch('sys.stderr', new_callable=io.StringIO) as err:
            self.assertEqual(wd.main(['herdr-mod', 'install']), 1)
        self.assertIn('install the Herdr app', err.getvalue())

    def test_finds_the_mod_in_share_after_install_sh_or_brew(self):
        share = os.path.join(self.tmp, 'prefix/share/warpdrive/herdr/warpdrive')
        for f in wd.HERDR_MOD_FILES:
            write(os.path.join(share, f), self.shipped(f))
        os.makedirs(os.path.join(self.tmp, 'prefix/bin'))
        with mock.patch.object(wd, 'SCRIPT', os.path.join(self.tmp, 'prefix/bin/warpdrive')):
            self.assertEqual(wd.herdr_mod_source(), share)
        with mock.patch.object(wd, 'SCRIPT', os.path.join(self.tmp, 'elsewhere/warpdrive')):
            self.assertRaises(wd.WdError, wd.herdr_mod_source)

    def test_stale_says_when_the_installed_copy_differs(self):
        self.assertIsNone(wd.herdr_mod_stale())
        wd.main(['herdr-mod', 'install'])
        self.assertFalse(wd.herdr_mod_stale())
        write(os.path.join(self.dst, 'main.js'), self.shipped('main.js') + b'// old\n')
        self.assertTrue(wd.herdr_mod_stale())

    @unittest.skipUnless(shutil.which('shasum'), 'build-tarball.sh needs shasum')
    def test_release_tarball_includes_the_mod(self):
        src = os.path.join(self.tmp, 'checkout')
        shutil.copytree(ROOT, src, ignore=shutil.ignore_patterns('.git', 'dist', 'build', 'gpui-kit.d.ts', 'jsconfig.json'))
        # build-tarball.sh runs python3: the Python running the tests, first on PATH.
        bindir = os.path.join(self.tmp, 'py')
        os.makedirs(bindir)
        os.symlink(sys.executable, os.path.join(bindir, 'python3'))
        subprocess.run(['sh', 'scripts/build-tarball.sh'], cwd=src, check=True, capture_output=True,
                       env=dict(os.environ, PATH=bindir + ':' + os.environ['PATH']))
        top = f'warpdrive-{wd.VERSION}'
        with tarfile.open(os.path.join(src, 'dist', top + '.tar.gz')) as t:
            self.assertEqual(sorted(m.name for m in t.getmembers() if '/herdr/' in m.name and m.isfile()),
                             [f'{top}/herdr/warpdrive/main.js', f'{top}/herdr/warpdrive/mod.json'])
            self.assertEqual(t.extractfile(f'{top}/herdr/warpdrive/main.js').read(), self.shipped('main.js'))

# ---------------------------------------------------------------- cmux harness


class FakeCmux(wd.CmuxHarness):
    """cmux faked at its one command runner, and the ps table it reads; the remote half is real tmux.
    A surface: {space, title, tty, shell pid, agent pid or None, names of the agent's process group}."""

    def __init__(self, remotes):
        super().__init__(remotes)
        self.surfaces, self.hook_records, self.calls, self.n, self.ping_error = {}, [], [], 0, None

    def surface(self, sid, space='daily', title='reviews', agent=None, names=('claude',)):
        self.n += 1
        self.surfaces[sid] = {'space': space, 'title': title, 'tty': f'ttys9{self.n:02d}', 'shell': 990000 + self.n,
                              'agent': agent, 'names': list(names)}

    def cmux(self, *args, json_out=False, timeout=30):
        self.calls.append(args)
        verb = args[0]
        if verb == 'ping' and self.ping_error:
            raise wd.HcError(f'cmux ping: {self.ping_error}')
        if verb == 'top':
            spaces = {}
            for sid, s in self.surfaces.items():
                spaces.setdefault(s['space'], []).append(
                    {'id': sid, 'title': s['title'], 'type': 'terminal', 'tty': s['tty'], 'processes': []})
            return {'windows': [{'workspaces': [{'id': 'ws-' + sp, 'title': sp, 'panes': [{'surfaces': ss}]}
                                                for sp, ss in spaces.items()]}]}
        if verb == 'sessions':
            return json.dumps({'sessions': self.hook_records})
        if verb in ('new-surface', 'new-workspace'):
            ws = args[args.index('--workspace') + 1][3:] if verb == 'new-surface' else args[args.index('--name') + 1]
            sid = f'S{len(self.surfaces) + 1}'
            self.surface(sid, space=ws, title='resumed')
            return {'surface_id': sid} if verb == 'new-surface' else f'OK workspace:{self.n}\n'
        if verb == 'tree':
            return {'windows': [{'workspaces': [{'panes': [{'surfaces': [
                {'id': list(self.surfaces)[-1], 'type': 'terminal'}]}]}]}]}
        return 'OK\n'

    def processes(self):
        procs = {}
        for s in self.surfaces.values():
            agent = s['agent'] if s['agent'] and wd.pid_alive(s['agent']) else None
            fg = agent or s['shell']
            procs[s['shell']] = {'pgid': s['shell'], 'tpgid': fg, 'stat': 'Ss', 'tty': s['tty'], 'name': 'zsh'}
            for i, n in enumerate(s['names'] if agent else []):  # the first is the group's leader
                procs[agent + i * 100000] = {'pgid': agent, 'tpgid': fg, 'stat': 'S+', 'tty': s['tty'], 'name': n}
        return procs


class TmuxRemoteTests(Base):
    """A harness with tmux on the remote: a private tmux server and a remote whose claude is sleep."""

    def setUp(self):
        super().setUp()
        tmux = ['tmux', '-S', os.path.join(self.tmp, 'tmux')]  # a private server, its socket gone with self.tmp
        p = mock.patch.object(wd, 'TMUX', tmux)
        p.start()
        self.addCleanup(p.stop)
        if shutil.which('tmux'):
            self.addCleanup(subprocess.run, tmux + ['kill-server'], capture_output=True)
        p = mock.patch.object(wd, 'TMUX_SETTLE', 0.5)
        p.start()
        self.addCleanup(p.stop)
        # bash under the agent's name: a started agent is a claude or codex process in the pane. Not a link to sleep:
        # where that is one coreutils binary (Ubuntu 26.04), it fails under another name.
        self.remote_agent('echo "agent up $*"; exec "$HOME/.local/bin/claude" -c "sleep 300; :"')
        os.symlink(shutil.which('bash'), os.path.join(self.rhome, '.local/bin/claude'))

    def remote_agent(self, launch):
        """The warpdrive a tmux session on the local remote runs: launch runs the given shell, the rest do nothing."""
        write(os.path.join(self.rhome, '.local/bin/warpdrive'),
              f'#!/bin/sh\ncase "$2" in launch) {launch};; esac\nexit 0\n', 0o755)


class CmuxTests(TmuxRemoteTests):
    extra_config = {'harness': 'cmux'}

    def setUp(self):
        super().setUp()
        self.cx = FakeCmux(self.cfg['remotes'])

    def test_listing_maps_surfaces_to_the_record_contract(self):
        agent = self.agent_process()
        codex = self.agent_process()
        self.cx.surface('S1', agent=agent.pid)
        self.cx.surface('S2', space='misc', title='wd-11111111', agent=self.agent_process().pid)
        self.cx.surface('S3', space='misc', title='shell')
        self.cx.surface('S4', space='misc', title='codex', agent=codex.pid, names=['node', 'codex'])
        ls = {t['address']: t for t in self.cx.ls()}
        self.assertEqual(set(ls), {'S1', 'S2', 'S3', 'S4'})
        self.assertEqual({k: v for k, v in ls['S1'].items() if k != 'cwd'},
                         {'address': 'S1', 'agent': 'claude-code', 'name': 'reviews', 'status': 'idle',
                          'where': ['daily', 'reviews']})
        self.assertIn('cwd', ls['S1'])
        self.assertEqual((ls['S3']['agent'], ls['S3']['status']), (None, None))
        self.assertEqual(ls['S4']['agent'], 'codex')
        info = self.cx.get('S1')
        self.assertEqual((info['state'], info['pid'], info['labels']), ('live', self.cx.surfaces['S1']['shell'], {}))
        self.assertEqual((info['foreground']['pid'], info['foreground']['name']), (agent.pid, 'claude'))
        self.assertEqual(info['status'], {'app': 'claude-code', 'state': 'idle'})
        self.assertIsNone(self.cx.get('S9'))
        # With the cmux hooks the state comes from them; a record whose agent is not on the surface is stale.
        self.cx.hook_records = [{'surface_id': 'S1', 'pid': agent.pid, 'agent': 'claude', 'agent_lifecycle': 'running',
                                 'updated_at_unix': 2},
                                {'surface_id': 'S4', 'pid': 1, 'agent': 'codex', 'agent_lifecycle': 'running'}]
        self.assertEqual(self.cx.get('S1')['status'], {'app': 'claude-code', 'state': 'working'})
        self.assertEqual(self.cx.get('S4')['status'], {'app': 'codex', 'state': 'idle'})
        out = wd.listing(self.cfg, hc=self.cx)  # what list --json prints
        self.assertEqual([(h['terminal'], h['space'], h['tab'], h['status']) for h in out['here']],
                         [('S1', 'daily', 'reviews', 'working'), ('S4', 'misc', 'codex', 'idle')])
        self.assertIsNone(out['hc_error'])
        json.dumps(out)

    @unittest.skipUnless(shutil.which('tmux'), 'tmux not installed')
    def test_go_and_back(self):
        proj = self.make_repo('proj')
        agent, sfile = self.claude_session(proj)
        self.cx.surface('S1', agent=agent.pid)

        self.assertEqual(wd.go(self.cfg, ['S1'], hc=self.cx), 0)

        s = wd.load_session(SID)
        rt = s['remote_terminal']
        self.assertEqual((s['owner'], rt, s['space'], s['tab']), ('remote', f'spark/wd-{SID[:8]}', 'daily', 'reviews'))
        self.assertEqual(repo_state(self.mirror_of(proj)), repo_state(proj))
        agent.wait(timeout=2)  # stopped here
        self.assertIn(('send', '--surface', 'S1', '--', f'warpdrive hold {SID}'), self.cx.calls)
        info = self.cx.get(rt)
        self.assertTrue(wd.is_ours(info, SID))
        self.assertEqual(info['status'], {'app': 'claude-code', 'state': 'idle'})
        self.assertIn(f'agent up remote launch --agent claude-code --id {SID}', self.cx.read(rt))
        self.assertEqual(self.cx.get(s['checkpoint_terminal'])['state'], 'live')

        self.assertEqual(wd.back(self.cfg, [SID[:8]], hc=self.cx), 0)

        self.assertIsNone(self.cx.get(rt))
        self.assertIsNone(self.cx.get(s['checkpoint_terminal']))
        s = wd.load_session(SID)
        self.assertEqual(s['owner'], 'local')
        new = [c for c in self.cx.calls if c[0] == 'new-surface'][-1]  # no hold ran in S1: a new surface, same space
        self.assertEqual(new[new.index('--workspace') + 1], 'ws-daily')
        self.assertIn(f'claude --resume {SID}', new[new.index('--command') + 1])
        self.assertEqual(s['local_terminal'], 'S2')

    @unittest.skipUnless(shutil.which('tmux'), 'tmux not installed')
    def test_launch_failure_when_the_tmux_pane_dies(self):
        self.remote_agent('echo boom; exit 3')
        proj = self.make_repo('proj')
        agent, _ = self.claude_session(proj, working=False)
        self.cx.surface('S1', agent=agent.pid)
        self.assertEqual(wd.go(self.cfg, ['S1'], hc=self.cx), 1)
        self.assertIsNone(agent.poll(), 'the local agent keeps running')
        self.assertEqual(wd.load_session(SID)['owner'], 'local')
        logged = read(os.path.join(wd.state_dir(), 'warpdrive.log')).decode()
        self.assertIn(f'spark/wd-{SID[:8]} ended at start (exit 3); its screen:\nboom\n', logged)
        self.assertIsNone(self.cx.get(f'spark/wd-{SID[:8]}'), 'the rollback closed it')

    @unittest.skipUnless(shutil.which('tmux'), 'tmux not installed')
    def test_ownership_send_read_and_close_through_tmux(self):
        t = self.cx.run('cat', machine='spark', name=f'wd-{SID[:8]}', cwd=self.tmp, labels={'warpdrive': SID})
        info = self.get_in(t, self.tmp)
        self.assertEqual((info['name'], info['labels'], info['state'], info['cwd']),
                         (f'wd-{SID[:8]}', {'warpdrive': SID}, 'live', self.tmp))
        self.assertTrue(wd.is_ours(info, SID))
        self.assertFalse(wd.is_ours(info, self.SID2))
        self.cx.send(t, 'hello there')
        time.sleep(0.3)
        self.assertIn('hello there', self.cx.read(t))
        self.cx.interrupt(t)
        self.assertRaisesRegex(wd.HcError, f'spark/wd-{SID[:8]} is already running', self.cx.run, 'cat',
                               machine='spark', name=f'wd-{SID[:8]}')
        self.assertEqual(self.cx.get(t)['state'], 'live', 'refusing the start left the running one alone')
        wd.kill_remote(self.cx, t)
        self.assertIsNone(self.cx.get(t))
        wd.kill_remote(self.cx, t)  # already gone: nothing to do
        # A session with warpdrive's name but another label is not ours: back leaves it alone.
        t = self.cx.run('cat', machine='spark', name=f'wd-{SID[:8]}', labels={'warpdrive': self.SID2})
        with self.assertRaisesRegex(wd.WdError, "is not warpdrive's terminal"):
            wd.stop_remote(self.cfg, self.remote, self.cx, {'id': SID, 'remote_terminal': t})
        self.assertEqual(self.cx.get(t)['state'], 'live')

    def get_in(self, t, cwd):
        deadline = time.time() + 5
        while (info := self.cx.get(t))['cwd'] != cwd and time.time() < deadline:
            time.sleep(0.05)  # the pane's cd may not have run yet
        return info

    def until_dead(self, t):
        deadline = time.time() + 5
        while (self.cx.get(t) or {}).get('state') == 'live' and time.time() < deadline:
            time.sleep(0.1)
        return self.cx.get(t)

    @unittest.skipUnless(shutil.which('tmux'), 'tmux not installed')
    def test_a_start_that_fails_part_way_leaves_nothing_running(self):
        self.cx.remain['spark'] = 'bogus'  # remain-on-exit, the part after new-session, fails
        with self.assertRaises(wd.HcError):
            self.cx.run('cat', machine='spark', name='wd-part', labels={'warpdrive': SID})
        self.assertIsNone(self.cx.get('spark/wd-part'), 'the session new-session made was killed')
        older = types.SimpleNamespace(stdout='tmux 3.2a\n', returncode=0)
        with mock.patch.object(self.cx, 'tmux', return_value=older):
            self.assertEqual(self.cx.remain_value('mini'), 'on', 'tmux before 3.3 has no remain-on-exit failed')

    @unittest.skipUnless(shutil.which('tmux'), 'tmux not installed')
    def test_a_lost_connection_during_a_start(self):
        cx, real = self.cx, self.cx.on
        lost = wd.HcError('ssh spark: connection lost')

        def drops_after(machine, argv, **kw):  # tmux starts the session, then nothing gets through
            real(machine, argv, **kw)
            cx.on = mock.Mock(side_effect=lost)
            raise lost
        s = {'id': SID, 'agent': 'codex', 'account': 'default', 'was_working': False, 'remote_cwd': self.tmp}
        cx.remain['spark'] = 'on'
        cx.on = drops_after
        with self.assertRaisesRegex(wd.HcError, 'connection lost'):
            wd.launch(self.cfg, cx, s, [])
        t = f'spark/wd-{SID[:8]}'
        self.assertEqual(s['remote_terminal'], t, 'the rollback must know it may run')
        self.assertRaises(wd.HcError, cx.close, t)
        cx.on = real
        self.assertEqual(cx.get(t)['state'], 'live')
        cx.close(t)
        self.assertIsNone(cx.get(t))
        # Dropped before tmux heard of it: a session of that name is someone else's, and stays.
        cx.run('cat', machine='spark', name='wd-other')

        def drops_before(machine, argv, **kw):
            cx.on = real
            raise lost
        cx.on = drops_before
        self.assertRaises(wd.HcError, cx.run, 'cat', machine='spark', name='wd-other')
        self.assertEqual(cx.get('spark/wd-other')['state'], 'live')
        self.assertFalse(cx.may_run('spark/wd-other'))

    @unittest.skipUnless(shutil.which('tmux'), 'tmux not installed')
    def test_a_renamed_session_is_not_gone(self):
        t = self.cx.run('cat', machine='spark', name='wd-named', labels={'warpdrive': SID})
        subprocess.run(wd.TMUX + ['rename-session', '-t', '=wd-named', 'mine'], check=True)
        self.assertRaisesRegex(wd.HcError, 'was renamed to mine; .* rename-session -t mine wd-named', self.cx.get, t)
        self.assertRaisesRegex(wd.HcError, 'was renamed', self.cx.close, t)
        subprocess.run(wd.TMUX + ['rename-session', '-t', '=mine', 'wd-named'], check=True)
        self.assertEqual(self.cx.get(t)['labels'], {'warpdrive': SID})

    @unittest.skipUnless(shutil.which('tmux'), 'tmux not installed')
    def test_close_waits_for_the_agent_to_finish_writing(self):
        out = os.path.join(self.tmp, 'last-words')
        t = self.cx.run(f"trap 'sleep 1; echo bye > {out}; exit' HUP; echo ready; while :; do sleep 0.1; done",
                        machine='spark', name='wd-slow')
        deadline = time.time() + 5
        while 'ready' not in self.cx.read(t) and time.time() < deadline:
            time.sleep(0.1)
        self.cx.close(t)
        self.assertEqual(read(out), b'bye\n')

    @unittest.skipUnless(shutil.which('tmux'), 'tmux not installed')
    def test_a_remote_agent_starts_only_once_claude_or_codex_runs(self):
        cx, claude = self.cx, '"$HOME/.local/bin/claude"'
        with mock.patch.object(wd, 'START_WAIT', 1.5):  # a wrapper with nothing under it never starts
            t = cx.run('sh -c "exec sleep 300" -- --agent claude-code', machine='spark', name='wd-wrap')
            self.assertRaisesRegex(wd.WdError, 'showed no running agent', wd.wait_started, self.cfg, cx, t)
        t = cx.run(f"sh -c '{claude} -c \"sleep 300; :\"; true' -- --agent claude-code", machine='spark', name='wd-under')
        wd.wait_started(self.cfg, cx, t)  # claude below the wrapper, as under caffeinate or systemd-inhibit
        self.assertEqual(cx.get(t)['status'], {'app': 'claude-code', 'state': 'idle'})
        t = cx.run(f"sh -c '{claude} -c \"sleep 0.2; :\"; exit 1' -- --agent claude-code", machine='spark', name='wd-dies')
        self.assertRaisesRegex(wd.WdError, r'ended at start \(exit 1\)', wd.wait_started, self.cfg, cx, t)

    @unittest.skipUnless(shutil.which('tmux'), 'tmux not installed')
    def test_remote_paths_and_labels_reach_tmux_unchanged(self):
        d = os.path.join(self.tmp, 'a#{session_name}##H b;')
        os.makedirs(d)
        t = self.cx.run('cat', machine='spark', name='wd-path', cwd=d, labels={'warpdrive': 'x;'})
        info = self.get_in(t, d)
        self.assertEqual((info['state'], info['cwd'], info['labels']), ('live', d, {'warpdrive': 'x;'}))
        t = self.cx.run(f'{shlex.quote(sys.executable)} -c "pass" -- --agent claude-code', machine='spark',
                        name='wd-nodir', cwd=os.path.join(self.tmp, 'not-there'))
        with self.assertRaisesRegex(wd.WdError, 'ended at start') as e:
            wd.wait_started(self.cfg, self.cx, t)
        self.assertIn('not-there', e.exception.screen, 'not started in $HOME instead')

    @unittest.skipUnless(shutil.which('tmux') and shutil.which('lsof'), 'tmux or lsof not installed')
    def test_tmux_whose_socket_was_deleted_is_not_gone(self):
        t = self.cx.run('cat', machine='spark', name='wd-sock')
        server = int(subprocess.run(wd.TMUX + ['display', '-p', '-t', '=wd-sock:', '#{pid}'],
                                    capture_output=True, text=True).stdout)
        os.unlink(wd.TMUX[2])
        try:
            self.assertRaisesRegex(wd.HcError, 'its socket .* was deleted', self.cx.get, t)
            self.assertRaisesRegex(wd.HcError, 'was deleted', wd.kill_remote, self.cx, t)
        finally:
            os.kill(server, signal.SIGUSR1)  # makes the socket again
            time.sleep(0.3)
        self.assertEqual(self.cx.get(t)['state'], 'live')
        with mock.patch.object(wd, 'TMUX', ['tmux', '-S', os.path.join(self.tmp, 'never')]):
            self.assertIsNone(self.cx.get(t), 'no tmux was ever started there')

    @unittest.skipUnless(shutil.which('tmux'), 'tmux not installed')
    def test_a_dead_leftover_of_the_same_name_does_not_block_a_start(self):
        t = self.cx.run('exit 3', machine='spark', name='wd-deps-1')
        self.assertEqual(self.until_dead(t)['state'], 'finished')  # remain-on-exit kept it
        self.assertEqual(self.cx.run('cat', machine='spark', name='wd-deps-1'), t)
        self.assertEqual(self.cx.get(t)['state'], 'live')

    def test_show_focuses_the_panel(self):
        self.cx.surface('S1')
        with mock.patch.object(wd, 'open_app') as opened:
            self.cx.show({'id': SID, 'local_terminal': 'S1'})
            self.assertRaisesRegex(wd.HcError, 'the cmux terminal that showed it is closed', self.cx.show,
                                   {'id': SID, 'local_terminal': None})
            opened.assert_called_once_with('cmux')
            self.assertIn(('focus-panel', '--panel', 'S1'), self.cx.calls)
            # hold runs in another terminal by now: that one shows it
            self.cx.surface('S2')
            self.cx.surfaces['S2']['shell'] = os.getppid()
            write(wd.hold_file(SID), f'{os.getpid()}\n{wd.pid_started(os.getpid())}\n')
            self.cx.show({'id': SID, 'local_terminal': 'S1'})
        self.assertEqual(self.cx.calls[-1], ('focus-panel', '--panel', 'S2'))

    def test_harness_comes_from_config_and_herdr_is_the_default(self):
        p = wd.config_path()
        cfg = json.loads(read(p))
        del cfg['harness']
        write(p, json.dumps(cfg))
        self.assertEqual(wd.load_config()['harness'], 'herdr')
        self.assertIsInstance(wd.harness(wd.load_config()), wd.HerdrHarness)
        del cfg['remote']['hc_machine']
        for harness, err in (('herdr', 'every remote needs ssh and hc_machine'), ('tmux', 'harness must be')):
            write(p, json.dumps(dict(cfg, harness=harness)))
            with self.assertRaisesRegex(wd.WdError, err):
                wd.load_config()
        write(p, json.dumps(dict(cfg, harness='cmux')))
        h = wd.harness(wd.load_config())
        self.assertIsInstance(h, wd.CmuxHarness)
        self.assertEqual(h.remotes['spark']['ssh'], 'local')
        self.assertEqual(wd.listing(wd.load_config(), hc=self.cx)['remotes'], [{'name': 'spark', 'hc_machine': None}])
        del cfg['remote']['name']
        write(p, json.dumps(dict(cfg, harness='cmux')))
        self.assertEqual(wd.load_config()['remote']['name'], 'local', 'the ssh target names a remote')
        cfg['remote']['name'] = 'a/b'
        write(p, json.dumps(dict(cfg, harness='cmux')))
        with self.assertRaisesRegex(wd.WdError, 'must not have a /'):
            wd.load_config()

    def test_doctor_says_how_to_let_warpdrive_in(self):
        lines = []
        check = lambda good, what, fix=None, warn=False: lines.append((good, what, fix))  # noqa: E731
        with mock.patch.object(wd, 'CMUX', sys.executable):
            self.cx.ping_error = 'Access denied: socket control mode does not allow this client'
            self.assertEqual(self.cx.check_installed(check), {'spark': {'name': 'spark', 'state': 'connected'}})
            self.cx.ping_error = None
            self.cx.check_installed(check)
        self.assertFalse(lines[0][0])
        self.assertIn('password mode', lines[0][2])
        self.assertEqual(lines[1], (True, 'cmux answers', None))


class FakeRex(wd.RexHarness):
    """Rex faked at its one command runner; the remote half is real tmux.
    A block: {space, window label, title, shell pid, agent pid or None, said (its status records), exited}."""

    def __init__(self, remotes):
        super().__init__(remotes)
        self.all, self.calls = {}, []

    def block(self, t, space='daily', window=None, title='reviews', agent=None, prog=None, said=(), exited=None):
        self.all[t] = {'space': space, 'window': window, 'title': title, 'shell': 990000 + len(self.all),
                       'agent': agent, 'prog': prog or {'name': '2.1.355', 'argv0': 'claude'}, 'said': list(said),
                       'exited': exited}

    def rex(self, *args, input=None, timeout=30):
        self.calls.append(args + ((input,) if input is not None else ()))
        if args[0] == 'ls':
            return json.dumps({'sessions': [{'session_id': 's-' + sp, 'label': sp}
                                            for sp in dict.fromkeys(b['space'] for b in self.all.values())]})
        if args[:2] == ('window', 'ls'):
            return json.dumps({'windows': [
                {'window_id': f'window:0000{i:08d}', 'label': b['window'] or f'Window {i:08d}', 'layers': [{'blocks': [
                    {'block_id': t, 'label': 'shell', 'creator_name': 'com.superlogical.terminal'},
                    {'block_id': 'web', 'label': 'web', 'creator_name': 'some.other.block'}]}]}
                for i, (t, b) in enumerate(self.all.items()) if 's-' + b['space'] == args[3]]})
        if args[:2] == ('block', 'call'):
            b = self.all.get(args[3])
            if not b:
                return None
            shell = {'pid': b['shell'], 'name': 'zsh', 'argv0': '-zsh', 'cwd': '/w'}
            up = b['agent'] and wd.pid_alive(b['agent'])
            return json.dumps({
                'process': {'child': shell, 'last_exit': b['exited'], 'ancestors': [shell] if up else [],
                            'foreground': dict(b['prog'], pid=b['agent'], cwd='/w') if up else shell},
                'program_status': {'records': b['said']}, 'title': {'title': b['title']}}[args[4]])
        if args[0] == 'new' or args[:2] == ('window', 'new'):
            t = f'block:{len(self.all) + 1}'
            self.block(t, space=args[1] if args[0] == 'new' else args[3][2:])
            made = {'window_id': 'w', 'block_ids': [t]}
            return json.dumps({'session_id': 's', 'initial_windows': [made]} if args[0] == 'new' else made)
        return ''


class RexTests(TmuxRemoteTests):
    extra_config = {'harness': 'rex'}

    def setUp(self):
        super().setUp()
        self.rx = FakeRex(self.cfg['remotes'])

    def test_listing_maps_blocks_to_the_record_contract(self):
        agent = self.agent_process().pid
        gone = self.agent_process()
        gone.kill()
        gone.wait()
        says = lambda state, pid, **k: dict({'state': state, 'effective_app': 'claude-code',  # noqa: E731
                                             'owner': {'pid': pid}}, **k)
        self.rx.block('block:1', agent=agent, said=[says('working', agent, id='sub'), says('blocked', agent)])
        self.rx.block('block:2', window='my tab', agent=agent)  # no report: found by its program, reads as idle
        self.rx.block('block:3', space='misc', title='', said=[says('done', gone.pid)])  # outlived its agent
        self.rx.block('block:4', space='misc', agent=agent,
                      prog={'name': 'node', 'script': '/opt/homebrew/bin/codex', 'argv0': 'node'})
        self.rx.block('block:5', space='misc', exited={'exit_code': 0})
        ls = {t['address']: t for t in self.rx.ls()}
        self.assertEqual(ls['block:1'], {'address': 'block:1', 'agent': 'claude-code', 'name': 'shell',
                                         'status': 'blocked', 'where': ['daily', 'reviews'], 'cwd': '/w'})
        self.assertEqual({t: (r['agent'], r['status'], r['where'][1]) for t, r in ls.items() if t != 'block:1'},
                         {'block:2': ('claude-code', 'idle', 'my tab'), 'block:3': (None, None, 'shell'),
                          'block:4': ('codex', 'idle', 'reviews')})
        info = self.rx.get('block:1')
        self.assertEqual((info['state'], info['pid'], info['foreground']['pid']), ('live', 990000, agent))
        self.assertEqual(self.rx.get('block:5')['state'], 'finished')
        # Through ssh the remote agent's report is owned by the ssh here; under a wrapper here, by the wrapper.
        ssh = self.agent_process().pid
        self.rx.block('block:6', agent=ssh, prog={'name': 'ssh', 'argv0': 'ssh'}, said=[says('working', ssh)])
        self.assertIsNone(self.rx.get('block:6')['status'])
        with mock.patch.object(wd, 'run', return_value=types.SimpleNamespace(
                stdout=f'{ssh} 1 /usr/bin/op\n{ssh + 1} {ssh} /opt/bin/claude\n')):
            self.assertEqual(self.rx.get('block:6')['status'], {'app': 'claude-code', 'state': 'working'})
        self.assertIsNone(self.rx.get('block:9'))

    @unittest.skipUnless(shutil.which('tmux'), 'tmux not installed')
    def test_go_and_back(self):
        proj = self.make_repo('proj')
        agent, _ = self.claude_session(proj)
        self.rx.block('block:1', agent=agent.pid,
                      said=[{'state': 'working', 'effective_app': 'claude-code', 'owner': {'pid': agent.pid}}])
        self.assertEqual(wd.go(self.cfg, ['block:1'], hc=self.rx), 0)
        s = wd.load_session(SID)
        rt = s['remote_terminal']
        self.assertEqual((s['owner'], rt, s['space'], s['tab']), ('remote', f'spark/wd-{SID[:8]}', 'daily', 'reviews'))
        agent.wait(timeout=2)  # stopped here
        esc = self.rx.calls.index(('send-key', '-b', 'block:1', 'escape'))  # it was working
        hold = self.rx.calls.index(('send', '-b', 'block:1', f'warpdrive hold {SID}'))
        self.assertLess(esc, hold)
        self.assertEqual(self.rx.calls[hold + 1], ('send-key', '-b', 'block:1', 'enter'))
        self.assertTrue(wd.is_ours(self.rx.get(rt), SID))

        self.assertEqual(wd.back(self.cfg, [SID[:8]], hc=self.rx), 0)
        self.assertIsNone(self.rx.get(rt))
        s = wd.load_session(SID)
        self.assertEqual((s['owner'], s['local_terminal']), ('local', 'block:2'))
        new = [c for c in self.rx.calls if c[:2] == ('window', 'new')][-1]  # no hold ran: a new window, same session
        self.assertEqual(new[new.index('-s') + 1], 's-daily')
        self.assertIn(f'env -uCLAUDE_CONFIG_DIR claude --resume {SID}', new[-1], 'the default account')
        self.assertRegex(new[-1], r'; exec \S+ -l$', 'a shell stays when the agent exits')

    @unittest.skipUnless(shutil.which('tmux'), 'tmux not installed')
    def test_a_block_that_closes_with_its_agent_gets_a_new_window_on_hold(self):
        agent, _ = self.claude_session(self.make_repo('proj'))
        self.rx.block('block:1', space='-daily', agent=agent.pid)
        real = self.rx.rex

        def rex(*args, **kw):
            if not wd.pid_alive(agent.pid):  # rex run -- claude: the block goes with its program
                self.rx.all.pop('block:1', None)
            return real(*args, **kw)
        with mock.patch.object(self.rx, 'rex', rex):
            self.assertEqual(wd.go(self.cfg, ['block:1'], hc=self.rx), 0)
        new = [c for c in self.rx.calls if c[0] == 'new'][-1]
        self.assertEqual(new[1], 'daily', 'a leading - would read as flags')
        self.assertIn(f'warpdrive hold {SID};', new[-1])
        self.assertEqual(new[new.index('--cwd') + 1], wd.load_session(SID)['local_cwd'])
        self.assertIn(wd.load_session(SID)['local_terminal'], self.rx.all)

    @unittest.skipUnless(shutil.which('tmux'), 'tmux not installed')
    def test_back_goes_on_when_no_terminal_opens(self):
        agent, _ = self.claude_session(self.make_repo('proj'))
        self.rx.block('block:1', agent=agent.pid)
        self.assertEqual(wd.go(self.cfg, ['block:1'], hc=self.rx), 0)
        with mock.patch.object(self.rx, 'run', side_effect=wd.HcError('rex new: Error: no')):
            self.assertEqual(wd.back(self.cfg, [SID[:8]], hc=self.rx), 1, 'no agent runs, so not a success')
        self.assertEqual(wd.load_session(SID)['owner'], 'local')
        self.assertTrue(all(r['owner'] == 'local' for r in wd.load_repos().values()), 'the end of back still ran')

    @unittest.skipUnless(shutil.which('tmux'), 'tmux not installed')
    def test_back_after_the_config_names_another_harness(self):
        agent, _ = self.claude_session(self.make_repo('proj'))
        self.rx.block('block:1', agent=agent.pid)
        self.assertEqual(wd.go(self.cfg, ['block:1'], hc=self.rx), 0)
        s = wd.load_session(SID)
        self.assertEqual(s['harness'], 'rex')
        cx = FakeCmux(self.cfg['remotes'])
        cfg = dict(self.cfg, harness='cmux')
        with mock.patch.object(wd, 'harness', return_value=self.rx) as made:
            self.assertEqual(wd.back(cfg, [SID[:8]], hc=cx), 0)
        self.assertEqual(made.call_args.args[0]['harness'], 'rex', 'the one it went with stops it')
        self.assertIsNone(self.rx.get(s['remote_terminal']))
        s = wd.load_session(SID)
        self.assertEqual((s['owner'], s['harness']), ('local', 'cmux'))
        self.assertIn(s['local_terminal'], cx.surfaces, 'it opens where the config says')
        self.assertIsInstance(wd.harness_of(self.cfg, {}, self.rx), wd.HerdrHarness, 'older state is Herdr\'s')

    def test_show_brings_the_hold_pane_to_the_front(self):
        wd.save_session({'id': SID, 'owner': 'remote', 'harness': 'rex', 'local_terminal': 'block:1',
                         'remote_terminal': f'spark/wd-{SID[:8]}'})
        cfg = wd.load_config()
        ran, ok = [], types.SimpleNamespace(returncode=0, stdout='', stderr='')
        with mock.patch.object(wd, 'harness', return_value=self.rx), \
                mock.patch.object(wd.sys, 'platform', 'darwin'), \
                mock.patch.object(wd, 'run', side_effect=lambda cmd, **kw: ran.append(cmd) or ok):
            self.assertRaisesRegex(wd.HcError, f'is closed; run warpdrive hold {SID[:8]}', wd.show, cfg, SID[:8])
            self.assertEqual(ran, [])
            self.rx.block('block:1')
            self.assertEqual(wd.show(cfg, SID[:8]), 0)
            self.assertIn(('focus', 'block:1'), self.rx.calls)
            self.assertEqual((ran[0][0], ran[0][-1], ran[1]), ('osascript', 's-daily', ['open', '-a', 'Rex']))
            ok.returncode, ok.stderr = 1, 'execution error: Not authorized to send Apple events to Rex. (-1743)\n'
            self.assertRaisesRegex(wd.HcError, 'Privacy & Security > Automation', wd.show, cfg, SID)
            self.assertEqual(ran[-1], ['open', '-a', 'Rex'], 'the app still comes to the front')
        s = wd.load_session(SID)
        s['owner'] = 'local'
        wd.save_session(s)
        self.assertRaisesRegex(wd.WdError, 'is not away', wd.show, cfg, SID)
        self.assertRaisesRegex(wd.WdError, 'no such handed-over session', wd.show, cfg, 'nope')

    def test_what_rex_itself_answers(self):
        fake = os.path.join(self.tmp, 'rex')
        write(fake, '#!/bin/sh\n[ "$2" = ls ] && echo new version\ncase "$2" in\n'
              'block) echo "Error: block target \\"x\\" not found" >&2; exit 3;;\n'
              'send) echo "Error: unknown flag: --submit" >&2; echo >&2; echo "Run rex send --help" >&2; exit 2;;\n'
              'esac\nexit 0\n', 0o755)
        h = wd.RexHarness(self.cfg['remotes'])
        with mock.patch.object(wd, 'REX', fake):
            self.assertIsNone(h.ask('block', 'x'), 'gone')
            self.assertRaisesRegex(wd.HcError, "rex ls did not answer in JSON: 'new version'", h.ask, 'ls')
            self.assertRaisesRegex(wd.HcError, 'rex send -b: Error: unknown flag', h.send, 'block:x', 'hi')
        with mock.patch.object(wd, 'REX', os.path.join(self.tmp, 'none')):
            self.assertRaisesRegex(wd.HcError, 'rex not found on PATH', h.ls)

    def test_config_names_it(self):
        p = wd.config_path()
        cfg = json.loads(read(p))
        del cfg['remote']['hc_machine']
        write(p, json.dumps(cfg))
        self.assertIsInstance(wd.harness(wd.load_config()), wd.RexHarness)


class MoveTests(Base):
    """move between two faked apps. The pane it opens is real: the hold it types runs as a process here, with a fake
    claude and codex on PATH that log how they were started and then stay up."""

    def setUp(self):
        super().setUp()
        self.log = os.path.join(self.tmp, 'agents.log')
        for a in ('claude', 'codex'):
            write(os.path.join(self.lhome, '.local/bin', a),
                  f'#!/bin/sh\necho "{a} $*|$PWD|${{CLAUDE_CONFIG_DIR-none}}" >> {self.log}\n[ -e {self.tmp}/fail ] && exit 1\nexec sleep 300\n', 0o755)
        p = mock.patch.dict(os.environ, {'PATH': os.path.join(self.lhome, '.local/bin') + os.pathsep + os.environ['PATH']})
        p.start()
        self.addCleanup(p.stop)
        for name, v in (('RESUME_CHECK', 0.3), ('HOLD_READY', 10), ('STOP_WAIT', 1)):
            p = mock.patch.object(wd, name, v)
            p.start()
            self.addCleanup(p.stop)
        self.apps = {'herdr': self.hc, 'cmux': FakeCmux(self.cfg['remotes']), 'rex': FakeRex(self.cfg['remotes'])}
        self.panes = []
        for h in self.apps.values():
            self.opens(h)

    def opens(self, h, ready=True):
        """h's new local terminals really run their command."""
        real = h.run

        def run(cmd, machine=None, **kw):
            t = real(cmd, machine=machine, **kw)
            if ready:
                p = subprocess.Popen(['sh', '-c', 'exec ' + cmd], cwd=kw['cwd'], stdout=subprocess.PIPE,
                                     stderr=subprocess.STDOUT, text=True)
                self.panes.append(p)
                self.addCleanup(lambda: (p.kill(), p.wait(), p.stdout.close()))
            return t
        h.run = run

    def source(self, app, cwd, sid=SID, term='t1', space='daily', tab='reviews', **kw):
        agent, _ = self.claude_session(cwd, sid=sid, term=term, **kw)
        if app == 'herdr':
            self.hc.terms[term].update(where=f'{space} / {tab}')
            return agent, term
        del self.hc.terms[term]
        t = {'cmux': 'S-', 'rex': 'block:src-'}[app] + term
        if app == 'cmux':
            self.apps['cmux'].surface(t, space=space, title=tab, agent=agent.pid)
        else:
            self.apps['rex'].block(t, space=space, window=tab, agent=agent.pid, said=[
                {'state': 'working' if kw.get('working', True) else 'idle', 'effective_app': 'claude-code',
                 'owner': {'pid': agent.pid}}])
        return agent, t

    def move(self, frm, to, *terms, **kw):
        return wd.move(self.cfg, to, list(terms), frm=frm, src=self.apps[frm], dst=self.apps[to], **kw)

    def started(self):
        return read(self.log).decode().splitlines() if os.path.exists(self.log) else []

    def status(self, agent, status, home='.claude'):
        p = os.path.join(self.lhome, home, 'sessions', f'{agent.pid}.json')
        write(p, json.dumps(dict(json.loads(read(p)), status=status)))

    def test_every_direction(self):
        for n, (frm, to) in enumerate(itertools.permutations(self.apps, 2)):
            with self.subTest(frm=frm, to=to):
                proj = self.make_repo(f'proj{n}')
                sid = f'{n}' * 8 + SID[8:]
                agent, t = self.source(frm, proj, sid=sid, term=f't{n + 1}', working=False, account_dir='.claude-personal')
                self.assertEqual(self.move(frm, to, t), 0, sys.stdout.getvalue())
                agent.wait(timeout=2)
                self.assertEqual(self.started()[-1],
                                 f'claude --resume {sid}|{proj}|{self.lhome}/.claude-personal', 'no prompt: it was idle')
                self.assertIsNone(self.panes[-1].poll())
                s = wd.load_session(sid)
                self.assertEqual((s['owner'], s['harness'], s['space']), ('local', to, 'daily'))
                self.assertEqual(s['tab'], None if frm == 'cmux' else 'reviews', 'cmux cannot say who named it')
                self.assertNotIn('moving', s)
                self.assertIsNotNone(self.apps[to].get(s['local_terminal']))
        self.assertEqual(len(self.started()), 6)

    def test_a_working_agent_is_interrupted_and_told_to_carry_on(self):
        agent, t = self.source('herdr', self.make_repo())
        self.assertEqual(self.move('herdr', 'rex', t), 0)
        self.assertIn(('interrupt', 't1'), self.hc.calls)
        self.assertRegex(self.started()[0], f'claude --resume {SID} warpdrive moved this session from Herdr to Rex .*Carry on')
        self.assertTrue(self.started()[0].endswith('|none'), 'the default account: no other account leaks in')
        self.assertNotIn('resume_prompt', wd.load_session(SID))

    def test_claude_says_it_is_busy_when_the_app_cannot_tell(self):
        agent, t = self.source('cmux', self.make_repo())  # no cmux hooks: reads as idle
        self.status(agent, 'busy')
        self.on_interrupt(self.apps['cmux'], lambda: self.status(agent, 'idle'))
        self.assertEqual(self.move('cmux', 'herdr', t), 0)
        self.assertIn(('send-key', '--surface', t, 'escape'), self.apps['cmux'].calls)
        self.assertIn('Carry on', self.started()[0])
        self.assertIn(('surface', 'resume', 'clear', '--workspace', 'ws-daily', '--surface', t, '--checkpoint', SID),
                      self.apps['cmux'].calls, 'cmux must not start it again')

    def on_interrupt(self, h, then):
        real = h.interrupt
        h.interrupt = lambda t: (real(t), then())

    def test_a_background_command_that_shows_after_the_interrupt_stops_the_move(self):
        for status, why in (('shell', 'background command'), ('busy', 'turn did not stop')):
            with self.subTest(status=status), mock.patch.object(wd, 'SETTLE_MAX', 0.3):
                agent, t = self.source('herdr', self.make_repo(status))
                self.status(agent, 'busy')

                def then():
                    self.status(agent, status)
                    self.hc.terms['t1']['status']['state'] = 'idle'
                with mock.patch.object(self.hc, 'interrupt'):
                    self.hc.interrupt.side_effect = lambda t: then()
                    self.assertEqual(self.move('herdr', 'rex', t), 1)
                self.assertIn(why, sys.stdout.getvalue())
                self.assertIsNone(agent.poll())
                self.assertIn('so it stays in Herdr', self.hc.calls[-1][2])
        self.assertEqual(self.started(), [])

    def test_an_agent_slow_to_die_is_waited_for(self):
        gone = []  # when the process goes: 0.3 s after SIGKILL
        alive = lambda pid: not gone or time.time() < gone[0]  # noqa: E731
        with mock.patch.object(wd, 'pid_alive', alive), mock.patch.object(
                os, 'kill', lambda pid, sig: gone.append(time.time() + 0.3) if sig == signal.SIGKILL else None):
            wd.stop_pid(1, grace=1)
        self.assertFalse(alive(1))

    def test_an_agent_that_never_dies_is_reported_once_the_new_pane_gave_up(self):
        agent, t = self.source('herdr', self.make_repo(), working=False)
        with mock.patch.object(wd, 'stop_pid'):
            self.assertEqual(self.move('herdr', 'cmux', t), 1)
        self.assertIsNotNone(self.panes[0].poll(), 'or a hold by hand would be a second one')
        self.assertIn(f'(process {agent.pid}) does not stop; kill it, then run', sys.stdout.getvalue())
        self.assertEqual(self.started(), [])
        self.assertFalse([c for c in self.hc.calls if c[0] == 'keep'])

    def test_ctrl_c_before_the_signal_undoes_the_move(self):
        agent, t = self.source('herdr', self.make_repo())
        self.hc.interrupt = lambda x: self.hc.terms['t1']['status'].update(state='idle')
        with mock.patch.object(self.hc, 'before_stop', side_effect=KeyboardInterrupt):
            self.assertRaises(KeyboardInterrupt, self.move, 'herdr', 'cmux', t)
        self.assertIsNone(agent.poll())
        self.assertIn('so it stays in Herdr', self.hc.calls[-1][2])
        self.assertNotIn('moving', wd.load_session(SID))

    def test_a_leftover_pane_leaves_the_hold_file_of_another(self):
        other = self.agent_process()
        mine = f'{other.pid}\n{wd.pid_started(other.pid)}\n'
        s = {'id': SID, 'agent': 'claude-code', 'account': 'default', 'local_cwd': self.work, 'owner': 'local',
             'moving': {'pid': other.pid, 'started': 'x'}}
        wd.save_session(s)
        write(wd.hold_file(SID), mine)
        self.assertEqual(wd.hold(self.cfg, SID, moved=True), 1, 'started late')
        self.assertEqual(read(wd.hold_file(SID)).decode(), mine)
        os.unlink(wd.hold_file(SID))

        def loop(*a):  # go won the lock, and the pane it typed into wrote its own
            write(wd.hold_file(SID), mine)
            return 1
        with mock.patch.object(wd, 'hold_loop', loop):
            wd.hold(self.cfg, SID, moved=True)
        self.assertTrue(wd.hold_running(SID))

    def test_refusals_leave_the_agent_alone(self):
        agent, t = self.source('herdr', self.make_repo(), working=False)

        def refused(why, app='rex'):
            sys.stdout.truncate(0)
            self.assertEqual(self.move('herdr', app, t), 1)
            self.assertRegex(sys.stdout.getvalue(), why)
            self.assertIsNone(agent.poll())
            self.assertEqual((self.panes, self.started()), ([], []))
        self.hc.terms['t1']['status']['state'] = 'blocked'
        refused('waiting for an answer')
        self.hc.terms['t1']['status']['state'] = 'idle'
        self.status(agent, 'shell')
        refused('background command')
        self.status(agent, 'idle')
        with mock.patch.object(wd, 'parents', return_value={agent.pid}):
            refused('runs inside it')
        wd.save_session({'id': SID, 'owner': 'remote', 'remote': 'spark'})
        refused('is on spark; run warpdrive back')
        self.assertEqual(wd.load_session(SID), {'id': SID, 'owner': 'remote', 'remote': 'spark'})
        self.assertRaisesRegex(wd.WdError, 'in Herdr already', self.move, 'herdr', 'herdr', t)

    def test_a_pane_that_never_answers_undoes_the_move(self):
        agent, t = self.source('herdr', self.make_repo())
        self.apps['rex'] = FakeRex(self.cfg['remotes'])
        self.opens(self.apps['rex'], ready=False)
        with mock.patch.object(wd, 'HOLD_READY', 0.3):
            self.assertEqual(self.move('herdr', 'rex', t), 1)
        self.assertIsNone(agent.poll())
        self.assertNotIn(('interrupt', 't1'), self.hc.calls)
        self.assertNotIn('moving', wd.load_session(SID))
        self.assertEqual(wd.hold(self.cfg, SID, moved=True), 1, 'the pane answers at last: it gives up')
        self.assertIn('did not go ahead', sys.stdout.getvalue())

    def test_an_error_after_the_interrupt_tells_the_agent_to_carry_on(self):
        agent, t = self.source('herdr', self.make_repo())
        real = self.hc.interrupt

        def interrupt(x):
            real(x)
            self.hc.terms['t1']['status']['state'] = 'idle'
        with mock.patch.object(self.hc, 'interrupt', interrupt), \
                mock.patch.object(self.hc, 'before_stop', side_effect=wd.HcError('hc is restarting')):
            self.assertEqual(self.move('herdr', 'cmux', t), 1)
        self.assertIsNone(agent.poll())
        self.assertIn('could not move this session to cmux, so it stays in Herdr', self.hc.calls[-1][2])
        self.panes[0].wait(timeout=5)
        self.assertEqual(self.started(), [], 'the new pane gave up')

    def test_a_move_that_dies_half_way_never_leaves_two_agents(self):
        agent = self.agent_process()
        proj = self.make_repo()
        s = {'id': SID, 'agent': 'claude-code', 'account': 'default', 'local_cwd': proj, 'owner': 'local',
             'moving': {'pid': agent.pid, 'started': wd.pid_started(agent.pid), 'stopping': True}}
        wd.save_session(s)
        for moved in (True, False):  # the pane move opened, and a hold typed by hand
            self.assertEqual(wd.hold(self.cfg, SID, moved=moved), 1)
        self.assertIn('still runs in its old terminal', sys.stdout.getvalue())
        self.assertIn('moving', wd.load_session(SID), 'kept, so a later hold checks again')
        agent.kill()
        with mock.patch.object(os, 'chdir'), mock.patch.object(os, 'execvpe', side_effect=SystemExit) as ex:
            self.assertRaises(SystemExit, wd.hold, self.cfg, SID, None, True)
        self.assertEqual(ex.call_args.args[1], ['claude', '--resume', SID])
        self.assertNotIn('moving', wd.load_session(SID))

    def test_an_agent_that_will_not_start_is_reported(self):
        agent, t = self.source('herdr', self.make_repo(), working=False)
        write(os.path.join(self.tmp, 'fail'), '')
        self.assertEqual(self.move('herdr', 'cmux', t), 1)
        self.assertIn(f'did not start in cmux (S1); run warpdrive hold {SID[:8]}', sys.stdout.getvalue())

    def test_a_space_moves_as_one_and_one_refusal_does_not_stop_the_rest(self):
        a1, _ = self.source('cmux', self.make_repo('a'), working=False)
        a2, t2 = self.source('cmux', self.make_repo('b'), sid=self.SID2, term='t2', tab='2', working=False)
        a3, _ = self.source('cmux', self.make_repo('c'), sid=self.SID3, term='t3', working=False)
        other, _ = self.source('cmux', self.make_repo('d'), sid='4' + SID[1:], term='t4', space='misc', working=False)
        self.status(a2, 'shell')
        self.hc.add('t9', where='daily / x', labels={'herdr.space': 'spdaily'})
        self.assertEqual(self.move('cmux', 'herdr', space='daily'), 1)
        self.assertEqual([p.poll() is None for p in (a1, a2, a3, other)], [False, True, False, True])
        new = [self.hc.terms[wd.load_session(s)['local_terminal']]['labels'] for s in (SID, self.SID3)]
        self.assertEqual([x['herdr.space'] for x in new], ['spdaily'] * 2, 'the space there is')
        self.assertNotEqual(new[0]['herdr.tab'], new[1]['herdr.tab'])
        self.assertFalse(os.path.exists(self.herdr_log), 'nothing renamed: the space has its name, and cmux knew none for the tab')
        self.assertRaisesRegex(wd.WdError, 'no agent terminals in cmux in space nope', self.move, 'cmux', 'herdr', space='nope')

    def test_a_new_herdr_space_is_made_once(self):
        self.source('rex', self.make_repo('a'), working=False)
        self.source('rex', self.make_repo('b'), sid=self.SID2, term='t2', working=False)
        self.assertEqual(self.move('rex', 'herdr', space='daily'), 0)
        ids = {self.hc.terms[wd.load_session(s)['local_terminal']]['labels']['herdr.space'] for s in (SID, self.SID2)}
        self.assertEqual(len(ids), 1)
        log = read(self.herdr_log).decode()
        self.assertIn(f'space.rename --id {ids.pop()} --name daily', log)
        self.assertIn('--name reviews', log, 'the tab, as named in Rex')

    def test_herdr_must_not_resume_an_agent_that_is_its_own_program(self):
        agent, t = self.source('herdr', self.make_repo(), working=False)
        self.hc.terms['t1']['pid'] = agent.pid
        self.assertEqual(self.move('herdr', 'cmux', t), 0)
        self.assertIn(('keep', 't1', False), self.hc.calls)

    def codex(self, cwd, **meta):
        write(os.path.join(self.lhome, '.codex/sessions/2026/12/22', f'rollout-2026-12-22T09-00-00-{CODEX_ID}.jsonl'),
              json.dumps({'type': 'session_meta', 'payload': dict({'id': CODEX_ID, 'cwd': cwd}, **meta)}) + '\n')
        agent = self.agent_process()
        os.utime(glob.glob(os.path.join(self.lhome, '.codex/sessions/2026/12/22/*'))[0])
        self.hc.add('t1', pid=999999, foreground={'pid': agent.pid, 'cwd': cwd}, cwd=cwd, where='daily / 1',
                    status={'app': 'codex', 'state': 'working'})
        return agent

    def test_codex_moves_without_an_interrupt(self):
        proj = self.make_repo()
        agent = self.codex(proj)
        reviewer = CODEX_ID[:-1] + ('0' if CODEX_ID[-1] != '0' else '1')
        write(os.path.join(self.lhome, '.codex/sessions/2026/12/22', f'rollout-2026-12-22T09-00-01-{reviewer}.jsonl'),
              json.dumps({'payload': {'id': reviewer, 'cwd': proj, 'thread_source': 'guardian_review'}}) + '\n')
        self.assertEqual(self.move('herdr', 'rex', 't1'), 0, sys.stdout.getvalue())
        agent.wait(timeout=2)
        self.assertNotIn(('interrupt', 't1'), self.hc.calls)
        self.assertTrue(self.started()[0].startswith(f'codex resume {CODEX_ID}|{proj}|'), 'no prompt')

    def test_codex_exec_in_the_folder_is_not_the_terminals_session(self):
        proj = self.make_repo()
        agent = self.codex(proj, source='exec')
        self.assertEqual(self.move('herdr', 'rex', 't1'), 1)
        self.assertIn('no started Codex session', sys.stdout.getvalue())
        self.assertIsNone(agent.poll())

    def test_codex_resumed_on_another_session_is_refused(self):
        agent = self.codex(self.make_repo())
        real = wd.run

        def run(cmd, **kw):
            if cmd[:2] == ['ps', '-ww']:
                return types.SimpleNamespace(stdout=f'codex resume {began}\n')
            return real(cmd, **kw)
        with mock.patch.object(wd, 'run', run):
            began = SID
            self.assertEqual(self.move('herdr', 'rex', 't1'), 1)
            self.assertIn('it was started on session 11111111', sys.stdout.getvalue())
            self.assertIsNone(agent.poll())
            began = CODEX_ID
            self.assertEqual(self.move('herdr', 'rex', 't1'), 0)

    def test_codex_beside_another_in_the_same_folder_is_refused(self):
        proj = self.make_repo()
        agent = self.codex(proj)
        real = wd.run

        def run(cmd, **kw):
            if cmd[0] == 'lsof' and '-c' in cmd:
                return types.SimpleNamespace(stdout=f'p{agent.pid}\nfcwd\nn{proj}\np777\nfcwd\nn{proj}\np778\nfcwd\nn{proj}\n')
            if cmd[:3] == ['ps', '-o', 'tty='] and cmd[-1] in ('777', '778'):
                return types.SimpleNamespace(stdout='ttys001\n' if cmd[-1] == tty else '??\n')
            return real(cmd, **kw)
        with mock.patch.object(wd, 'run', run):
            tty = '777'
            self.assertEqual(self.move('herdr', 'rex', 't1'), 1)
            self.assertIn('another Codex runs in', sys.stdout.getvalue())
            self.assertIsNone(agent.poll())
            tty = None  # the daemon has no terminal
            self.assertEqual(self.move('herdr', 'rex', 't1'), 0)

    def test_lost_flags_are_named(self):
        out = types.SimpleNamespace(stdout='claude --model haiku --settings x --allowed-tools a -c -r y -p\n')
        with mock.patch.object(wd, 'run', return_value=out):
            self.assertEqual(wd.lost_flags(1, 'claude-code', 'cmux'), ['--allowed-tools', '-p'])
            self.assertEqual(wd.lost_flags(1, 'claude-code', 'rex'), ['--allowed-tools', '--settings', '-p'])
            out.stdout = 'codex -a never -c model=x --model=y resume z\n'
            self.assertEqual(wd.lost_flags(1, 'codex', 'rex'), ['--model', '-a', '-c'])

    def test_what_changes_while_the_pane_opens_stops_the_move(self):
        def blocked(agent):
            self.hc.terms['t1']['status']['state'] = 'blocked'

        def cleared(agent):  # /clear: another session under the same process
            p = os.path.join(self.lhome, '.claude/sessions', f'{agent.pid}.json')
            write(p, json.dumps(dict(json.loads(read(p)), sessionId=self.SID2)))
            write(os.path.join(self.lhome, '.claude/projects/x', f'{self.SID2}.jsonl'), '')
        for n, (change, why) in enumerate(((blocked, 'waiting for an answer'), (cleared, 'session changed'))):
            with self.subTest(why):
                agent, t = self.source('herdr', self.make_repo(f'p{n}'), working=False)
                rx = self.apps['rex']
                real = rx.run
                with mock.patch.object(rx, 'run', lambda *a, **k: (real(*a, **k), change(agent))[0]):
                    self.assertEqual(self.move('herdr', 'rex', t), 1)
                self.assertIn(why, sys.stdout.getvalue())
                self.assertIsNone(agent.poll())
                self.assertNotIn('moving', wd.load_session(SID))
        self.assertEqual(self.started(), [])

    def test_the_state_says_stopping_before_the_signal(self):
        agent, t = self.source('herdr', self.make_repo(), working=False)
        seen, real = [], wd.stop_pid
        with mock.patch.object(wd, 'stop_pid', lambda pid: (seen.append(wd.load_session(SID)['moving']), real(pid))):
            self.assertEqual(self.move('herdr', 'rex', t), 0)
        self.assertTrue(seen[0]['stopping'])

    def test_only_a_name_someone_gave_a_tab_moves(self):
        proj = self.make_repo()
        renames = lambda app: [c for c in self.apps[app].calls if 'rename' in c or 'rename-tab' in c]  # noqa: E731
        _, t = self.source('herdr', proj, working=False)
        self.assertEqual(self.move('herdr', 'cmux', t), 0)
        self.assertEqual(renames('cmux'), [('rename-tab', '--workspace', 'ws-daily', '--surface', 'S1', '--', 'reviews')])
        cx, rx = self.apps['cmux'], self.apps['rex']
        cx.surface('S1', title='reviews', agent=self.claude_session(proj, working=False)[0].pid)
        self.assertEqual(self.move('cmux', 'rex', 'S1'), 0)
        self.assertEqual(renames('rex')[0][-1], 'reviews', 'as the first move named it')
        cx.surface('S1', title='Fix the login', agent=self.claude_session(proj, working=False)[0].pid)
        self.assertEqual(self.move('cmux', 'rex', 'S1'), 0)
        rx.block('block:1', title='Fix the login', agent=self.claude_session(proj, working=False)[0].pid)
        self.assertEqual(self.move('rex', 'cmux', 'block:1'), 0)
        self.assertEqual((len(renames('rex')), len(renames('cmux'))), (1, 1), 'titles the agent set stay live')
        self.assertIsNone(wd.load_session(SID)['tab'])

    def test_codex_without_its_daemon_is_interrupted_like_claude(self):
        self.codex(self.make_repo())
        roll = glob.glob(os.path.join(self.lhome, '.codex/sessions/2026/12/22/*'))[0]
        real = wd.run

        def run(cmd, **kw):
            if cmd[:2] == ['lsof', '-p']:  # its own process has the rollout open
                return types.SimpleNamespace(stdout=f'n{roll}\n')
            return real(cmd, **kw)
        with mock.patch.object(wd, 'run', run):
            self.assertEqual(self.move('herdr', 'rex', 't1'), 0)
        self.assertIn(('interrupt', 't1'), self.hc.calls)
        self.assertIn('Carry on', self.started()[0])


if __name__ == '__main__':
    unittest.main()
