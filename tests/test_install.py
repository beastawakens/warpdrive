"""install.sh, run for real against a temp HOME with a fake uname, launchctl, systemctl and app build."""
import os
import shutil
import subprocess
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def write(path, text, mode=0o644):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, 'w') as f:
        f.write(text)
    os.chmod(path, mode)


def read(path):
    with open(path) as f:
        return f.read()


class InstallShTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix='wd-install-')
        self.addCleanup(shutil.rmtree, self.tmp)
        self.home = os.path.join(self.tmp, 'home')
        self.src = os.path.join(self.tmp, 'src')
        os.makedirs(self.src)
        shutil.copy2(os.path.join(ROOT, 'install.sh'), self.src)
        shutil.copytree(os.path.join(ROOT, 'launchd'), os.path.join(self.src, 'launchd'))
        shutil.copytree(os.path.join(ROOT, 'herdr'), os.path.join(self.src, 'herdr'))
        write(os.path.join(self.src, 'warpdrive'), 'new cli\n', 0o755)
        write(os.path.join(self.src, 'app/build.sh'),
              '#!/bin/sh\n[ -z "$FAIL_BUILD" ] || exit 1\ncd "$(dirname "$0")/.."\n'
              'mkdir -p build/WarpDrive.app/Contents/MacOS\necho new app > build/WarpDrive.app/Contents/MacOS/WarpDrive\n', 0o755)
        fake = os.path.join(self.tmp, 'fakebin')
        self.calls = os.path.join(self.tmp, 'launchctl.log')
        write(os.path.join(fake, 'launchctl'), f'#!/bin/sh\necho "$*" >> {self.calls}\n', 0o755)
        self.uname('Darwin', '27.0.0')
        self.path = fake + ':' + os.environ['PATH']
        self.cli = os.path.join(self.home, '.local/bin/warpdrive')
        self.app = os.path.join(self.home, 'Applications/WarpDrive.app/Contents/MacOS/WarpDrive')
        write(self.cli, 'old cli\n', 0o755)
        write(self.app, 'old app\n')

    def uname(self, system, release):
        write(os.path.join(self.tmp, 'fakebin/uname'),
              f'#!/bin/sh\n[ "${{1:-}}" = -r ] && echo {release} || echo {system}\n', 0o755)

    def install(self, *args, **env):
        return subprocess.run(['sh', os.path.join(self.src, 'install.sh'), *args], capture_output=True, text=True,
                              env=dict(os.environ, HOME=self.home, PATH=self.path, **env))

    def launchctl(self):
        return read(self.calls) if os.path.exists(self.calls) else ''

    def test_no_reload_leaves_launchd_alone(self):
        p = self.install(WARPDRIVE_NO_RELOAD='1')
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(self.launchctl(), '')
        self.assertEqual((read(self.cli), read(self.app)), ('new cli\n', 'new app\n'))
        self.assertEqual(sorted(os.listdir(os.path.join(self.home, 'Applications'))), ['WarpDrive.app'])
        mod = os.path.join(self.home, '.local/share/warpdrive/herdr/warpdrive/main.js')
        self.assertEqual(read(mod), read(os.path.join(ROOT, 'herdr/warpdrive/main.js')))
        p = self.install('--uninstall')
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertFalse(os.path.exists(os.path.join(self.home, '.local/share/warpdrive/herdr')))

    def test_install_reloads_the_agent(self):
        p = self.install()
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn('bootstrap', self.launchctl())
        self.assertIn(self.home + '/Applications/WarpDrive.app',
                      read(os.path.join(self.home, 'Library/LaunchAgents/dev.warpdrive.app.plist')))

    def test_no_build_installs_the_app_already_built(self):
        write(os.path.join(self.src, 'build/WarpDrive.app/Contents/MacOS/WarpDrive'), 'prebuilt app\n')
        p = self.install('--no-build', FAIL_BUILD='1', WARPDRIVE_NO_RELOAD='1')  # a build would fail
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual((read(self.cli), read(self.app)), ('new cli\n', 'prebuilt app\n'))

    def test_no_build_without_a_built_app_changes_nothing(self):
        p = self.install('--no-build', WARPDRIVE_NO_RELOAD='1')
        self.assertEqual(p.returncode, 1)
        self.assertIn('missing', p.stderr)
        self.assertEqual((read(self.cli), read(self.app)), ('old cli\n', 'old app\n'))

    def test_a_failed_build_changes_nothing(self):
        p = self.install(FAIL_BUILD='1')
        self.assertEqual(p.returncode, 1)
        self.assertEqual((read(self.cli), read(self.app)), ('old cli\n', 'old app\n'))
        self.assertEqual(self.launchctl(), '')

    def test_linux_and_wsl_run_their_own_part(self):
        for part, release in (('linux', '6.12.0-generic'), ('windows', '6.6.87.2-microsoft-standard-WSL2')):
            with self.subTest(part):
                self.uname('Linux', release)
                write(self.cli, 'old cli\n', 0o755)
                write(os.path.join(self.src, part, 'install.sh'), f'echo part {part} "$@"\n')
                p = self.install(FAIL_BUILD='1')
                self.assertEqual((p.returncode, read(self.cli)), (0, 'new cli\n'), p.stderr)
                self.assertIn(f'part {part}', p.stdout)
                self.assertEqual((read(self.app), self.launchctl()), ('old app\n', ''))
                p = self.install('--uninstall')
                self.assertIn(f'part {part} --uninstall', p.stdout)
                self.assertFalse(os.path.exists(self.cli))

    def linux(self, *args, **env):
        """Runs the real linux/install.sh through install.sh; returns the systemctl calls it made."""
        self.uname('Linux', '6.12.0-generic')
        shutil.copytree(os.path.join(ROOT, 'linux'), os.path.join(self.src, 'linux'), dirs_exist_ok=True)
        log = os.path.join(self.tmp, 'systemctl.log')
        write(log, '')
        write(os.path.join(self.tmp, 'fakebin/systemctl'), f'#!/bin/sh\necho "$*" >> {log}\nexit $NO_SYSTEMD\n', 0o755)
        p = self.install(*args, **env)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.said = p.stdout
        return read(log).splitlines()

    def test_linux_installs_and_removes_the_lid_watcher(self):
        unit = os.path.join(self.home, '.config/systemd/user/warpdrive.service')
        watcher = os.path.join(self.home, '.local/share/warpdrive/lidwatch.py')
        self.assertEqual(self.linux(WARPDRIVE_NO_RELOAD='1'), [])  # warpdrive update: the running one is left alone
        self.assertTrue(os.access(watcher, os.X_OK))
        self.assertIn('/.local/share/warpdrive/lidwatch.py', read(unit))
        self.assertEqual(self.linux(), ['--user daemon-reload', '--user enable warpdrive.service',
                                        '--user restart warpdrive.service'])
        self.assertIn('--user disable --now warpdrive.service', self.linux('--uninstall'))
        self.assertFalse(os.path.exists(unit) or os.path.exists(watcher) or os.path.exists(self.cli))

    def test_linux_without_a_systemd_session_says_nothing_watches(self):
        self.assertEqual(self.linux(NO_SYSTEMD='1'), ['--user daemon-reload'])
        self.assertIn('nothing watches the lid', self.said)


if __name__ == '__main__':
    unittest.main()
