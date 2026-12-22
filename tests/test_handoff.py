"""handoff.py across two real clones of one bare remote."""
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest

SCRIPT = Path(__file__).resolve().parents[1] / 'skills/handoff/handoff.py'
BRIEF = '## Goal\nShip it\n## State\nHalf\n## Decisions\nNone\n## Checks\nNot run\n## Next step\nTest\n'


class Handoff(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix='handoff test ')
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        self.env = dict(PATH=os.environ['PATH'], HOME=str(self.home), GIT_CONFIG_NOSYSTEM='1',
                        GIT_AUTHOR_NAME='Test', GIT_AUTHOR_EMAIL='test@example.org',
                        GIT_COMMITTER_NAME='Test', GIT_COMMITTER_EMAIL='test@example.org',
                        GIT_ALLOW_PROTOCOL='file')
        self.remote, self.laptop, self.phone = (self.home / name for name in ('origin.git', 'laptop', 'phone'))
        self.git(self.home, 'init', '--bare', '-b', 'main', self.remote)
        self.git(self.home, 'clone', self.remote, self.laptop)
        self.commit(self.laptop, 'a.txt', 'one')
        self.git(self.laptop, 'push', 'origin', 'main')
        self.git(self.home, 'clone', self.remote, self.phone)

    def git(self, cwd, *args):
        return subprocess.run(['git', *map(str, args)], cwd=cwd, env=self.env, check=True, capture_output=True,
                              text=True, timeout=30).stdout.strip()

    def commit(self, cwd, name, text):
        (cwd / name).write_text(text)
        self.git(cwd, 'add', name)
        self.git(cwd, 'commit', '-m', name)
        return self.git(cwd, 'rev-parse', 'HEAD')

    def run_script(self, cwd, *args, stdin='', code=0):
        done = subprocess.run([sys.executable, '-I', '-B', str(SCRIPT), *args], cwd=cwd, env=self.env,
                              input=stdin, capture_output=True, text=True, timeout=60)
        self.assertEqual(done.returncode, code, done.stdout + done.stderr)
        return done.stderr if code else done.stdout

    def save(self, cwd, *args, stdin=BRIEF):
        output = self.run_script(cwd, 'save', '--harness', 'claude', *args, stdin=stdin)
        return re.search(r'saved (\S+)', output).group(1), output

    def test_brief_and_unpushed_commit_reach_the_other_clone_only_after_the_push(self):
        unpushed = self.commit(self.laptop, 'b.txt', 'two')
        ident, output = self.save(self.laptop)
        self.assertIn('no briefs', self.run_script(self.phone, 'list', '--fetch'))
        command = re.search(r'git push origin (refs/handoff/\S+)', output)
        self.git(self.laptop, 'push', 'origin', command.group(1))
        self.assertIn(ident, self.run_script(self.phone, 'list', '--fetch'))
        shown = self.run_script(self.phone, 'show')
        self.assertIn('Ship it', shown)
        self.assertIn('this checkout is behind it', shown)
        self.git(self.phone, *re.search(r'git (worktree add .*)', shown).group(1).split())
        self.assertEqual((self.home / ('phone-handoff-' + ident) / 'b.txt').read_text(), 'two')
        self.assertIn(unpushed, shown)
        self.assertEqual(self.git(self.remote, 'for-each-ref', '--format=%(refname)', 'refs/heads'), 'refs/heads/main')

    def test_save_leaves_branch_index_and_files_alone_and_names_what_stays(self):
        (self.laptop / 'a.txt').write_text('staged')
        self.git(self.laptop, 'add', 'a.txt')
        (self.laptop / 'a.txt').write_text('unstaged')
        (self.laptop / 'new é.txt').write_text('x')

        def state():
            return (self.git(self.laptop, 'rev-parse', 'HEAD'), self.git(self.laptop, 'diff'),
                    self.git(self.laptop, 'diff', '--cached'), self.git(self.laptop, 'status', '--porcelain'))
        before = state()
        ident, output = self.save(self.laptop)
        self.assertEqual(state(), before)
        self.assertIn('2 uncommitted file(s) are not included', output)
        for text in (output, self.run_script(self.laptop, 'show', ident)):
            self.assertIn('MM a.txt', text)
            self.assertIn('new é.txt', text)
        self.assertEqual(self.git(self.laptop, 'diff', 'HEAD', 'refs/handoff/' + ident, '--stat'), '')

    def test_incomplete_brief_is_refused_and_stores_nothing(self):
        for bad in ('', BRIEF.replace('## Checks\nNot run\n', ''), BRIEF.replace('Not run', ' ')):
            with self.subTest(brief=bad):
                self.assertRegex(self.run_script(self.laptop, 'save', '--harness', 'grok', stdin=bad, code=1),
                                 'missing or empty section')
        self.assertEqual(self.git(self.laptop, 'for-each-ref', 'refs/handoff'), '')

    def test_comparison_reports_newer_and_diverged_checkouts(self):
        self.commit(self.laptop, 'b.txt', 'two')
        ident, _ = self.save(self.laptop)
        self.assertIn('at the same commit', self.run_script(self.laptop, 'show', ident))
        self.commit(self.laptop, 'c.txt', 'three')
        self.assertIn('has newer commits', self.run_script(self.laptop, 'show', ident))
        self.git(self.laptop, 'reset', '--hard', 'origin/main')
        self.commit(self.laptop, 'd.txt', 'four')
        self.assertIn('has diverged', self.run_script(self.laptop, 'show', ident))

    def test_failures_are_not_reported_as_no_briefs(self):
        self.git(self.laptop, 'remote', 'set-url', 'origin', self.home / 'gone.git')
        self.assertIn('git fetch failed', self.run_script(self.laptop, 'list', '--fetch', code=1))
        self.assertIn('not inside a Git', self.run_script(self.home, 'list', code=1))
        self.assertIn('no brief', self.run_script(self.laptop, 'show', '20260101-000000-abcd', code=1))
        self.assertIn('not a brief ID', self.run_script(self.laptop, 'show', '../heads/main', code=1))

    def test_several_remotes_leave_the_choice_to_the_user(self):
        self.git(self.laptop, 'remote', 'add', 'other', self.remote)
        self.git(self.laptop, 'checkout', '--detach')
        self.assertIn('git push REMOTE', self.save(self.laptop)[1])
        self.assertIn('git push other', self.save(self.laptop, '--remote', 'other')[1])
        self.assertIn('pass --remote', self.run_script(self.laptop, 'list', '--fetch', code=1))


if __name__ == '__main__':
    unittest.main()
