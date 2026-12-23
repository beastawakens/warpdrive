"""windows/install.sh and lid.sh, run against a temp HOME with fake powershell.exe, wslpath and getent."""
import os
import shutil
import subprocess
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def write(path, text, mode=0o755):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, 'w') as f:
        f.write(text)
    os.chmod(path, mode)


def read(path):
    if not os.path.exists(path):
        return ''
    with open(path) as f:
        return f.read()


class WindowsInstallTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix='wd-windows-')
        self.addCleanup(shutil.rmtree, self.tmp)
        self.home = os.path.join(self.tmp, 'home dir')
        os.makedirs(self.home)
        self.fake = os.path.join(self.tmp, 'fakebin')
        self.calls = os.path.join(self.tmp, 'powershell.log')
        # Logs the action and its arguments, one call a line; FAIL names an action that fails.
        write(os.path.join(self.fake, 'powershell.exe'), f'''#!/bin/sh
while [ "$1" != -File ]; do shift; done
[ "$2" = 'W:{ROOT}/windows/helper.ps1' ] || exit 9
shift 2
(IFS='|'; echo "$*") >> {self.calls}
[ "$1" != "${{FAIL:-}}" ] || {{ echo "$1 failed" >&2; exit 1; }}
[ "$1" != show ] || printf 'plugged in: sleep; on battery: hibernate\\r\\n'
''')
        write(os.path.join(self.fake, 'wslpath'), '#!/bin/sh\necho "W:$2"\n')
        self.lid = os.path.join(self.home, '.local/share/warpdrive/windows/lid.sh')

    def install(self, *args, **env):
        # A session of its own has no terminal to ask in.
        env = dict(os.environ, HOME=self.home, PATH=self.fake + ':' + os.environ['PATH'],
                   WSL_DISTRO_NAME='My Distro', **env)
        return subprocess.run(['sh', os.path.join(ROOT, 'windows/install.sh'), *args], capture_output=True, text=True,
                              env=env, start_new_session=True, stdin=subprocess.DEVNULL)

    def test_yes_installs_and_starts_the_helper(self):
        p = self.install('--yes')
        self.assertEqual(p.returncode, 0, p.stderr)
        user = subprocess.run(['id', '-un'], capture_output=True, text=True).stdout.strip()
        self.assertEqual(read(self.calls).splitlines(), ['show', f'install|My Distro|{user}|{self.lid}', 'restart'])
        self.assertIn('Windows does this: plugged in: sleep; on battery: hibernate.', p.stdout)
        self.assertTrue(os.access(self.lid, os.X_OK))

    def test_without_a_yes_nothing_changes(self):
        p = self.install()
        self.assertEqual(p.returncode, 1)
        self.assertIn('--yes', p.stderr)
        self.assertEqual((read(self.calls), os.path.exists(self.lid)), ('show\n', False))

    def test_a_group_policy_stops_the_install(self):
        p = self.install('--yes', FAIL='show')
        self.assertEqual((p.returncode, read(self.calls)), (1, 'show\n'), p.stderr)

    def test_a_helper_that_does_not_start_fails_the_install(self):
        self.assertEqual(self.install('--yes', FAIL='restart').returncode, 1)

    def test_update_leaves_the_running_helper_alone(self):
        write(self.lid, 'old\n')
        p = self.install(WARPDRIVE_NO_RELOAD='1')
        self.assertEqual((p.returncode, read(self.calls), p.stderr), (0, 'files\n', ''))
        self.assertIn('exec warpdrive', read(self.lid))

    def test_update_without_the_helper_does_nothing(self):
        p = self.install(WARPDRIVE_NO_RELOAD='1', FAIL='files')
        self.assertEqual((p.returncode, read(self.calls), p.stderr), (0, '', ''))
        self.assertFalse(os.path.exists(self.lid))

    def test_a_helper_that_cannot_be_updated_does_not_stop_the_update(self):
        write(self.lid, 'old\n')
        for broken in ('files', 'wslpath', 'powershell.exe'):  # the build, then WSL interop
            with self.subTest(broken):
                if broken != 'files':
                    os.remove(os.path.join(self.fake, broken))
                p = self.install(WARPDRIVE_NO_RELOAD='1', FAIL='files')
                self.assertEqual(p.returncode, 0)
                self.assertIn('was not updated, so the old one stays; run install.sh again', p.stderr)

    def test_uninstall(self):
        self.install('--yes')
        self.assertEqual(self.install('--uninstall', FAIL='uninstall').returncode, 1)
        self.assertTrue(os.path.exists(self.lid))
        self.assertEqual(self.install('--uninstall').returncode, 0)
        self.assertTrue(read(self.calls).endswith('uninstall\n'))
        self.assertFalse(os.path.exists(self.lid))

    def test_lid_sh_runs_warpdrive_through_the_login_shell(self):
        write(os.path.join(self.home, '.local/bin/warpdrive'), '#!/bin/sh\necho "$@" "$FROM_PROFILE"\nexit 3\n')
        write(os.path.join(self.home, '.profile'), 'export FROM_PROFILE=agent PATH=/usr/bin:/bin\n')
        for shell, said in (('/bin/sh', 'agent'), ('/usr/bin/fish', '')):  # fish would not read the command
            with self.subTest(shell):
                write(os.path.join(self.fake, 'getent'), f'#!/bin/sh\necho "me:x:1:1::/home/me:{shell}"\n')
                p = subprocess.run(['sh', os.path.join(ROOT, 'windows/lid.sh'), 'lid', 'open'],
                                   capture_output=True, text=True,
                                   env={'HOME': self.home, 'PATH': self.fake + ':/usr/bin:/bin'})
                self.assertEqual((p.returncode, p.stdout.split()), (3, ['lid', 'open'] + said.split()), p.stderr)


if __name__ == '__main__':
    unittest.main()
