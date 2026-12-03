"""install.sh, run for real against a temp HOME with a fake launchctl and a fake app build."""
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
        self.path = fake + ':' + os.environ['PATH']
        self.cli = os.path.join(self.home, '.local/bin/warpdrive')
        self.app = os.path.join(self.home, 'Applications/WarpDrive.app/Contents/MacOS/WarpDrive')
        write(self.cli, 'old cli\n', 0o755)
        write(self.app, 'old app\n')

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


if __name__ == '__main__':
    unittest.main()
