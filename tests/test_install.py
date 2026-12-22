"""install.py against a disposable home directory."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
SKILL = ROOT / 'skills/handoff'


class Install(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix='install test ')
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        self.links = [self.home / folder / 'skills/handoff' for folder in ('.agents', '.claude')]

    def install(self, *args, code=0):
        done = subprocess.run([sys.executable, '-B', str(ROOT / 'install.py'), *args], capture_output=True,
                              text=True, timeout=30, env=dict(PATH=os.environ['PATH'], HOME=str(self.home)))
        self.assertEqual(done.returncode, code, done.stdout + done.stderr)
        return done.stdout + done.stderr

    def test_install_repeat_and_uninstall(self):
        self.install()
        for link in self.links:
            self.assertTrue((link / 'SKILL.md').samefile(SKILL / 'SKILL.md'))
        self.assertEqual(self.install().count('already linked'), 2)
        self.install('--uninstall')
        self.assertFalse(any(os.path.lexists(link) for link in self.links))
        self.assertTrue((SKILL / 'SKILL.md').is_file())

    def test_foreign_link_blocks_everything_until_replace(self):
        self.links[1].parent.mkdir(parents=True)
        self.links[1].symlink_to(self.home / 'gone')
        self.assertIn('--replace', self.install(code=1))
        self.assertFalse(os.path.lexists(self.links[0]))
        self.assertIn('left alone', self.install('--uninstall'))
        self.assertTrue(self.links[1].is_symlink())
        self.install('--replace')
        self.assertTrue(all(link.resolve() == SKILL for link in self.links))

    def test_uninstall_when_one_folder_links_to_the_other(self):
        self.links[0].parent.mkdir(parents=True)
        (self.home / '.claude').mkdir()
        self.links[1].parent.symlink_to(self.links[0].parent)
        self.install()
        self.assertTrue(self.links[1].samefile(SKILL))
        self.install('--uninstall')
        self.assertFalse(os.path.lexists(self.links[0]))

    def test_unusable_skill_folder_is_found_before_anything_changes(self):
        folder = self.links[1].parent
        folder.parent.mkdir()
        for block in (lambda: folder.symlink_to(self.home / 'gone'), lambda: folder.write_text('a file')):
            block()
            self.assertIn('nothing was changed', self.install(code=1))
            self.assertFalse(os.path.lexists(self.links[0]))
            folder.unlink()

    def test_real_folder_is_never_replaced(self):
        self.links[1].mkdir(parents=True)
        (self.links[1] / 'mine').write_text('keep')
        for args in ((), ('--replace',)):
            self.assertIn('nothing was changed', self.install(*args, code=1))
        self.install('--uninstall')
        self.assertEqual((self.links[1] / 'mine').read_text(), 'keep')
        self.assertFalse(os.path.lexists(self.links[0]))


if __name__ == '__main__':
    unittest.main()
