"""scripts/get.sh, run for real against a release in a temp folder, with only sha256sum, as on a Linux without Perl."""
import hashlib
import os
import shutil
import subprocess
import tarfile
import tempfile
import unittest

GET = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'scripts', 'get.sh')


@unittest.skipUnless(shutil.which('sha256sum') and shutil.which('curl'), 'needs sha256sum and curl')
class GetShTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix='wd-get-')
        self.addCleanup(shutil.rmtree, self.tmp)
        self.home, bin_ = os.path.join(self.tmp, 'home'), os.path.join(self.tmp, 'bin')
        src, self.rel = os.path.join(self.tmp, 'src'), os.path.join(self.tmp, 'releases/download/v9.9.9')
        for d in (self.home, bin_, src, self.rel):
            os.makedirs(d)
        for tool in ('sh', 'curl', 'sha256sum', 'grep', 'mktemp', 'mkdir', 'mv', 'rm', 'tar', 'gzip'):
            os.symlink(shutil.which(tool), os.path.join(bin_, tool))
        with open(os.path.join(src, 'install.sh'), 'w') as f:
            f.write('#!/bin/sh\necho installed\n')
        os.chmod(os.path.join(src, 'install.sh'), 0o755)
        self.tarball = os.path.join(self.rel, 'warpdrive-9.9.9.tar.gz')
        with tarfile.open(self.tarball, 'w:gz') as tf:
            tf.add(src, 'warpdrive-9.9.9')
        self.env = {'HOME': self.home, 'PATH': bin_, 'WARPDRIVE_VERSION': '9.9.9',
                    'WARPDRIVE_RELEASES_URL': 'file://' + os.path.join(self.tmp, 'releases')}

    def get(self, digest):
        with open(os.path.join(self.rel, 'SHA256SUMS'), 'w') as f:
            f.write(f'{digest}  warpdrive-9.9.9.tar.gz\n')
        return subprocess.run(['/bin/sh', GET], env=self.env, capture_output=True, text=True)

    def test_installs_a_release_whose_sum_matches(self):
        with open(self.tarball, 'rb') as f:
            p = self.get(hashlib.sha256(f.read()).hexdigest())
        self.assertEqual((p.returncode, p.stdout.splitlines()[-1]), (0, 'installed'), p.stderr)

    def test_refuses_a_release_whose_sum_does_not_match(self):
        p = self.get('0' * 64)
        self.assertEqual(p.returncode, 1)
        self.assertIn('checksum mismatch', p.stderr)
        self.assertEqual(os.listdir(self.home), [])


if __name__ == '__main__':
    unittest.main()
