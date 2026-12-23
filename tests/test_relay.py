"""relay.py between two devices: two homes, two clones, one bare remote."""
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

SCRIPT = Path(__file__).resolve().parents[1] / 'relay/relay.py'
CLAUDE_ID, CODEX_ID = '11111111-1111-4111-8111-111111111111', '22222222-2222-7222-8222-222222222222'


class Relay(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix='relay test ')
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.mac, self.phone, self.packs = self.root / 'mac', self.root / 'phone', self.root / 'packs'
        remote = self.root / 'origin.git'
        for home in (self.mac, self.phone):
            home.mkdir()
        self.git(self.mac, '.', 'init', '-q', '--bare', '-b', 'main', remote)
        self.git(self.mac, '.', 'clone', '-q', remote, 'repo')
        for name in ('staged', 'edited', 'gone'):
            (self.mac / 'repo' / name).write_text('old')
        (self.mac / 'repo/.gitignore').write_text('ignored\n')
        self.git(self.mac, 'repo', 'add', '.')
        self.git(self.mac, 'repo', 'commit', '-q', '-m', 'one')
        self.git(self.mac, 'repo', 'push', '-q', 'origin', 'main')
        self.git(self.phone, '.', 'clone', '-q', remote, 'repo')

    def env(self, home):
        return dict(PATH=os.environ['PATH'], HOME=str(home), GIT_CONFIG_NOSYSTEM='1', PYTHONUTF8='1',
                    GIT_AUTHOR_NAME='Test', GIT_AUTHOR_EMAIL='test@example.org',
                    GIT_COMMITTER_NAME='Test', GIT_COMMITTER_EMAIL='test@example.org')

    def git(self, home, cwd, *args):
        return subprocess.run(['git', *map(str, args)], cwd=home / cwd, env=self.env(home), check=True,
                              capture_output=True, encoding='utf-8', timeout=30).stdout.strip()

    def relay(self, home, *args, code=0, cwd='repo'):
        done = subprocess.run([sys.executable, '-I', '-B', str(SCRIPT), *map(str, args)], cwd=home / cwd,
                              env=self.env(home), capture_output=True, encoding='utf-8', timeout=60)
        self.assertEqual(done.returncode, code, done.stdout + done.stderr)
        return done.stderr if code else done.stdout

    def session(self, harness='claude'):
        """A session on the Mac that worked in its clone, cut off while writing its last record."""
        record = json.dumps({'cwd': str(self.mac / 'repo'), 'sessionId': CLAUDE_ID, 'id': CODEX_ID,
                             'text': 'HERON'}, separators=(',', ':'))
        if harness == 'claude':
            path = self.mac / '.claude/projects/any' / (CLAUDE_ID + '.jsonl')
            for name in ('subagents/a.jsonl', 'tool-results/b.txt', 'memory/private.md', 'subagents/c.token'):
                extra = path.with_suffix('') / name
                extra.parent.mkdir(parents=True, exist_ok=True)
                extra.write_text(name + '\n')
            (path.with_suffix('') / 'tool-results/link.txt').symlink_to(self.mac / 'login.json')
            (self.mac / 'login.json').write_text('LOGIN')
        else:
            path = self.mac / ('.codex/sessions/2026/01/02/rollout-x-%s.jsonl' % CODEX_ID)
            path.parent.mkdir(parents=True)
            (self.mac / '.codex/auth.json').write_text('LOGIN')
            record = json.dumps({'type': 'session_meta', 'payload': json.loads(record)}, separators=(',', ':'))
        path.write_text(record + '\n{"cut')
        return path

    def pack(self, harness='claude', code=0):
        output = self.relay(self.mac, 'pack', '--harness', harness, '--session',
                            CLAUDE_ID if harness == 'claude' else CODEX_ID, '--to', self.packs, code=code)
        return output if code else Path(output.strip().splitlines()[-1])

    def allowed(self, scope='personal'):
        for home in (self.mac, self.phone):
            self.relay(home, 'allow', '--scope', scope)

    def unfinished(self):
        repo = self.mac / 'repo'
        (repo / 'committed').write_text('unpushed')
        self.git(self.mac, 'repo', 'add', 'committed')
        self.git(self.mac, 'repo', 'commit', '-q', '-m', 'two')
        (repo / 'staged').write_text('new staged')
        self.git(self.mac, 'repo', 'add', 'staged')
        (repo / 'edited').write_text('new edited')
        (repo / 'gone').unlink()
        (repo / 'untracked é').write_text('new file')
        (repo / 'ignored').write_text('stays')
        return repo

    def state(self, home):
        return [self.git(home, 'repo', *args) for args in (
            ['status', '--porcelain'], ['diff'], ['diff', '--cached'], ['log', '--oneline', '--all'],
            ['for-each-ref'], ['worktree', 'list'])]

    def test_unfinished_work_and_session_arrive_and_the_source_is_untouched(self):
        self.allowed()
        repo, original = self.unfinished(), self.session()
        before, transcript = self.state(self.mac), original.read_bytes()
        output = self.relay(self.phone, 'unpack', self.pack())
        self.assertEqual(self.state(self.mac), before)
        self.assertEqual(original.read_bytes(), transcript)
        worktree, = self.phone.glob('repo-relay-*')
        for name in ('committed', 'staged', 'edited', 'untracked é'):
            self.assertEqual((worktree / name).read_text(), (repo / name).read_text())
        self.assertFalse((worktree / 'gone').exists() or (worktree / 'ignored').exists())
        self.assertEqual(self.git(self.phone, worktree, 'rev-parse', 'HEAD'), self.git(self.mac, 'repo', 'rev-parse', 'HEAD'))
        self.assertEqual(len(self.git(self.phone, worktree, 'status', '--porcelain').splitlines()), 4)
        self.assertEqual(self.git(self.phone, 'repo', 'status', '--porcelain'), '')
        self.assertEqual(self.git(self.phone, 'repo', 'for-each-ref', 'refs/relay'), '')
        new = re.search(r'claude --resume (\S+)', output)[1]
        self.assertNotEqual(new, CLAUDE_ID)
        project = self.phone / '.claude/projects' / re.sub('[^A-Za-z0-9]', '-', str(worktree))
        placed = (project / (new + '.jsonl')).read_text()
        self.assertEqual((placed.count(new), placed.count(CLAUDE_ID), placed.count('HERON')), (1, 0, 1))
        self.assertTrue(placed.endswith('}\n'))
        self.assertEqual(sorted(path.name for path in (project / new).rglob('*') if path.is_file()), ['a.jsonl', 'b.txt'])

    def test_edit_of_equal_size_right_after_a_commit_is_not_lost(self):
        # Git notices such an edit only because the file is not older than the index.
        self.allowed()
        self.session()
        repo, path = self.mac / 'repo', self.mac / 'repo/edited'
        self.git(self.mac, 'repo', 'config', 'core.trustctime', 'false')
        moment = (path.stat().st_mtime_ns // 10**9 - 60) * 10**9
        os.utime(path, ns=(moment, moment))
        self.git(self.mac, 'repo', 'add', 'edited')
        path.write_text('new')
        os.utime(path, ns=(moment, moment))
        os.utime(repo / '.git/index', ns=(moment, moment))
        self.assertIn('edited', self.git(self.mac, 'repo', '--no-optional-locks', 'status', '--porcelain'))
        os.utime(repo / '.git/index', ns=(moment, moment))
        self.relay(self.phone, 'unpack', self.pack())
        worktree, = self.phone.glob('repo-relay-*')
        self.assertEqual((worktree / 'edited').read_text(), 'new')

    def test_codex_session_lands_where_codex_looks(self):
        self.allowed()
        self.session('codex')
        output = self.relay(self.phone, 'unpack', self.pack('codex'))
        new = re.search(r"codex resume -C .+ (\S+)", output)[1]
        placed, = (self.phone / '.codex/sessions/2026/01/02').iterdir()
        self.assertEqual(placed.name, 'rollout-x-%s.jsonl' % new)
        self.assertIn(new, placed.read_text())

    def test_codex_session_in_several_files_arrives_whole(self):
        self.allowed()
        first, parts = self.session('codex'), ['%d' % n * 8 + '-3333-7333-8333-333333333333' for n in (3, 4)]
        first.write_text(first.read_text().replace('{"cut', '{"text":"OTTER"}\n'))
        paths = [first]
        for part, before in zip(parts, (CODEX_ID, parts[0])):
            path = self.mac / ('.codex/sessions/2026/01/03/rollout-y-%s_%s.jsonl' % (CODEX_ID, part))
            path.parent.mkdir(exist_ok=True)
            path.write_text(json.dumps({'type': 'session_meta', 'payload': {'id': CODEX_ID, 'history_base': {
                'thread_id': before, 'end_byte_offset': paths[-1].stat().st_size}}}) + '\n')
            paths.append(path)
        sizes = [path.stat().st_size for path in paths]
        pack = self.pack('codex')
        new = re.search(r"codex resume -C .+ (\S+)", self.relay(self.phone, 'unpack', pack))[1]
        placed = sorted((self.phone / '.codex/sessions').rglob('*.jsonl'))
        self.assertEqual([path.stat().st_size for path in placed], sizes)
        self.assertEqual(placed[0].name, 'rollout-x-%s.jsonl' % new)
        fresh = [re.fullmatch('rollout-y-%s_(.+).jsonl' % new, path.name)[1] for path in placed[1:]]
        self.assertFalse(set(fresh) & set(parts))
        links = [json.loads(path.read_text())['payload']['history_base']['thread_id'] for path in placed[1:]]
        self.assertEqual(links, [new, fresh[0]])
        self.assertNotIn(CODEX_ID, ''.join(path.read_text() for path in placed))
        paths[1].rename(self.root / 'away')
        self.assertIn('builds on another one, which would be missing: ' + parts[0], self.pack('codex', code=1))
        (self.root / 'away').rename(paths[1])
        (first.parent / paths[1].name).write_bytes(paths[1].read_bytes())
        self.assertIn('several copies', self.pack('codex', code=1))

    def test_pack_is_private_and_holds_only_listed_files(self):
        self.allowed()
        self.session()
        pack = self.pack()
        names = sorted(path.relative_to(pack).as_posix() for path in pack.rglob('*') if path.is_file())
        self.assertEqual(names, ['code.bundle', 'manifest.json', 'session/beside/subagents/a.jsonl',
                                 'session/beside/tool-results/b.txt', 'session/main.jsonl'])
        for path in (pack, *pack.rglob('*')):
            self.assertEqual(path.stat().st_mode & 0o077, 0, path)
        self.assertNotIn('LOGIN', ''.join(path.read_text(errors='replace') for path in pack.rglob('*') if path.is_file()))

    def test_only_allowed_repositories_in_a_scope_that_is_on(self):
        self.session()
        self.assertIn('is not allowed', self.pack(code=1))
        self.allowed('work')
        self.assertIn('listed as work, and that scope is switched off', self.pack(code=1))
        self.assertFalse(self.packs.exists())
        self.relay(self.mac, 'scope', 'work', 'on')
        pack = self.pack()
        # Each device decides for itself.
        self.assertIn('switched off', self.relay(self.phone, 'unpack', pack, code=1))
        self.relay(self.phone, 'scope', 'work', 'on')
        self.relay(self.phone, 'unpack', pack)
        self.relay(self.mac, 'deny')
        self.assertIn('is not allowed', self.pack(code=1))

    def test_unreadable_rules_allow_nothing(self):
        self.allowed()
        self.session()
        path = self.mac / '.config/agent-relay/repos.json'
        for text in ('{', '{"format": 1, "scopes": {"personal": true}, "repos": {}}', '[]'):
            path.write_text(text)
            self.assertRegex(self.pack(code=1), 'cannot read|unexpected shape')

    def test_secret_looking_files_stop_the_pack(self):
        self.allowed()
        self.session()
        for name in ('.env', '.env.local', 'deploy.pem', 'sub/id_ed25519'):
            with self.subTest(name=name):
                path = self.mac / 'repo' / name
                path.parent.mkdir(exist_ok=True)
                path.write_text('x')
                self.assertIn(name, self.pack(code=1))
                path.unlink()
        (self.mac / 'repo/.env.example').write_text('x')
        self.pack()

    def test_tampered_or_foreign_packs_change_nothing(self):
        self.allowed()
        self.session()
        good = self.pack()
        before = self.state(self.phone)

        def edit(change):
            def apply(pack):
                manifest = json.loads((pack / 'manifest.json').read_text())
                change(manifest)
                (pack / 'manifest.json').write_text(json.dumps(manifest))
            return apply

        def escape(manifest):
            manifest['files']['session/beside/../../../x.txt'] = '0' * 64
        for name, change, message in (
                ('bytes', lambda pack: (pack / 'session/main.jsonl').write_text('{}\n'), 'damaged'),
                ('extra', lambda pack: (pack / 'extra').write_text(''), 'unexpected entry'),
                ('link', lambda pack: (pack / 'session/l').symlink_to('/'), 'unexpected entry'),
                ('path', edit(escape), 'should not have'),
                ('repo', edit(lambda manifest: manifest.update(repo='github.com/some/other')), 'this pack is for'),
                ('base', edit(lambda manifest: manifest.update(base='0' * 40)), 'does not match its manifest'),
                ('format', edit(lambda manifest: manifest.update(format=2)), 'not a pack this version')):
            with self.subTest(name=name):
                bad = self.root / ('bad ' + name)
                shutil.copytree(good, bad)
                change(bad)
                self.assertIn(message, self.relay(self.phone, 'unpack', bad, code=1))
                self.assertEqual(self.state(self.phone), before)
                self.assertFalse((self.phone / '.claude').exists())

    def test_unpacking_twice_and_missing_commits_are_explained(self):
        self.allowed()
        self.session()
        pack = self.pack()
        self.relay(self.phone, 'unpack', pack)
        self.assertIn('already unpacked', self.relay(self.phone, 'unpack', pack, code=1))
        (self.mac / 'repo/later').write_text('x')
        self.git(self.mac, 'repo', 'add', 'later')
        self.git(self.mac, 'repo', 'commit', '-q', '-m', 'later')
        self.git(self.mac, 'repo', 'push', '-q', 'origin', 'main')
        pack = self.pack()
        self.assertIn('run git fetch', self.relay(self.phone, 'unpack', pack, code=1))
        self.git(self.phone, 'repo', 'fetch', '-q')
        self.relay(self.phone, 'unpack', pack)

    def test_session_must_belong_to_the_repository(self):
        self.allowed()
        path = self.session()
        repo = self.mac / 'repo'
        self.git(self.mac, 'repo', 'worktree', 'add', '-q', 'linked')
        for record in ({'cwd': '%s-other' % repo}, {'cwd': str(repo / 'linked')}, {'input': {'cwd': str(repo)}}):
            with self.subTest(record=record):
                path.write_text(json.dumps(record, separators=(',', ':')) + '\n')
                self.assertIn('never worked in', self.pack(code=1))
        self.git(self.mac, 'repo', 'worktree', 'remove', 'linked')
        path.write_text(json.dumps({'cwd': str(repo / 'gone')}) + '\n')
        self.pack()
        copy = self.mac / '.claude/projects/moved' / path.name
        copy.parent.mkdir()
        copy.write_bytes(path.read_bytes())
        self.assertIn('several copies', self.pack(code=1))

    def test_same_repository_has_one_name_on_every_device(self):
        names = set()
        for url in ('git@GitHub.com:me/tool.git', 'https://user:token@github.com/me/tool', 'ssh://git@github.com:22/me/tool.git/'):
            self.git(self.mac, 'repo', 'remote', 'set-url', 'origin', url)
            names.add(self.relay(self.mac, 'allow', '--scope', 'personal'))
        self.assertEqual(names, {'github.com/me/tool: personal (on)\n'})


if __name__ == '__main__':
    unittest.main()
