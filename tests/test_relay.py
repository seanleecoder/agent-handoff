"""relay.py between two devices: two homes, two clones, one bare remote."""
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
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

    def git(self, home, cwd, *args, code=0):
        done = subprocess.run(['git', *map(str, args)], cwd=home / cwd, env=self.env(home),
                              capture_output=True, encoding='utf-8', timeout=30)
        self.assertEqual(done.returncode, code, done.stdout + done.stderr)
        return done.stdout.strip()

    def commit(self, home, cwd, **files):
        for name, text in files.items():
            (home / cwd / name).write_text(text)
        self.git(home, cwd, 'add', '--force', *files)
        self.git(home, cwd, 'commit', '-q', '-m', ' '.join(files))
        return self.git(home, cwd, 'rev-parse', 'HEAD')

    def relay(self, home, *args, code=0, cwd='repo', **env):
        done = subprocess.run([sys.executable, '-I', '-B', str(SCRIPT), *map(str, args)], cwd=home / cwd,
                              env=dict(self.env(home), **env), capture_output=True, encoding='utf-8', timeout=60)
        self.assertEqual(done.returncode, code, done.stdout + done.stderr)
        return done.stderr if code else done.stdout

    def shim(self, script):
        """A PATH on which "git" first runs this shell script."""
        path = self.root / 'shim' / 'git'
        path.parent.mkdir(exist_ok=True)
        path.write_text('#!%s\n%s\nexec %s "$@"\n' % (shutil.which('sh'), script, shlex.quote(shutil.which('git'))))
        path.chmod(0o700)
        return '%s%s%s' % (path.parent, os.pathsep, os.environ['PATH'])

    def session(self, harness='claude'):
        """A session on the Mac that worked in its clone, cut off while writing its last record."""
        record = json.dumps({'cwd': str(self.mac / 'repo'), 'sessionId': CLAUDE_ID, 'id': CODEX_ID,
                             'text': 'HERON'}, separators=(',', ':'))
        if harness == 'claude':
            path = self.mac / '.claude/projects/any' / (CLAUDE_ID + '.jsonl')
            for name in ('subagents/a.jsonl', 'tool-results/b.txt', 'memory/private.md', 'subagents/c.token'):
                extra = path.with_suffix('') / name
                extra.parent.mkdir(parents=True, exist_ok=True)
                extra.write_text(json.dumps({'type': name}) + '\n')
            (path.with_suffix('') / 'tool-results/link.txt').symlink_to(self.mac / 'login.json')
            (self.mac / 'login.json').write_text('LOGIN')
        else:
            path = self.mac / ('.codex/sessions/2026/01/02/rollout-x-%s.jsonl' % CODEX_ID)
            path.parent.mkdir(parents=True)
            (self.mac / '.codex/auth.json').write_text('LOGIN')
            record = json.dumps({'type': 'session_meta', 'payload': json.loads(record)}, separators=(',', ':'))
        path.write_text(record + '\n{"cut')
        return path

    def pack(self, harness='claude', code=0, notes=False, args=(), **options):
        output = self.relay(self.mac, 'pack', '--harness', harness, '--session', CLAUDE_ID if harness == 'claude'
                            else CODEX_ID, '--to', self.packs, *args, code=code, **options)
        pack = output if code else Path(output.strip().splitlines()[-1])
        return (pack, output) if notes else pack

    def unpack(self, pack, home=None, **options):
        """(new worktree, new session ID, output)"""
        home = home or self.phone
        output = self.relay(home, 'unpack', pack, **options)
        return home / ('repo-relay-' + Path(pack).name), re.search(r'(?:--resume|-C .+) (\S+)\n', output)[1], output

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
        wrong = first.with_name(first.name.replace('rollout-', 'old-'))
        first.rename(wrong)
        self.assertIn('Move these back first: %s\n' % wrong, self.pack('codex', code=1))
        wrong.rename(first)
        paths[1].rename(self.root / 'away')
        self.assertIn('builds on another one, which would be missing: ' + parts[0], self.pack('codex', code=1))
        (self.root / 'away').rename(paths[1])
        first.write_text(first.read_text()[:-2])  # Now its last record is incomplete, and is left out.
        self.assertRegex(self.pack('codex', code=1), 'continues after byte [0-9]+ of a file that has only [0-9]+')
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
        # They have to agree, in both directions, also when both scopes are on.
        self.relay(self.phone, 'allow', '--scope', 'personal')
        self.assertIn('made as work, but', self.relay(self.phone, 'unpack', pack, code=1))
        self.relay(self.phone, 'allow', '--scope', 'work')
        self.relay(self.phone, 'unpack', pack)
        self.relay(self.mac, 'allow', '--scope', 'personal')
        self.assertIn('made as personal, but', self.relay(self.phone, 'unpack', self.pack(), code=1))
        self.relay(self.mac, 'deny')
        self.assertIn('is not allowed', self.pack(code=1))

    def test_unreadable_rules_allow_nothing(self):
        self.allowed()
        self.session()
        path = self.mac / '.config/agent-relay/repos.json'
        good = json.loads(path.read_text())
        for text in ('{', json.dumps(dict(good, scopes={'personal': True})), '[]',
                     json.dumps(dict(good, hosts={'a': 'b/c'})),
                     json.dumps(dict(good, forges=['a/b'])), json.dumps(dict(good, forges='a'))):
            path.write_text(text)
            self.assertRegex(self.pack(code=1), 'cannot read|unexpected shape')
        # Names from before could stand for several repositories.
        for old in (1, 2, 3):
            path.write_text(json.dumps(dict(good, format=old)))
            self.assertIn('move it away as a backup', self.pack(code=1))
            self.assertIn('move it away as a backup', self.relay(self.mac, 'allow', '--scope', 'personal', code=1))
            self.assertEqual(json.loads(path.read_text()), dict(good, format=old))

    def test_secret_looking_files_stop_the_pack(self):
        self.allowed()
        self.session()
        for name in ('.env', '.envrc', '.env.local', 'deploy.pem', 'sub/id_ed25519'):
            with self.subTest(name=name):
                path = self.mac / 'repo' / name
                path.parent.mkdir(exist_ok=True)
                path.write_text('secret of ' + name)
                self.assertIn(name, self.pack(code=1))
                # Git's own data has no copy of it either.
                self.git(self.mac, 'repo', 'cat-file', '-e', self.git(self.mac, 'repo', 'hash-object', name), code=1)
                path.unlink()
        (self.mac / 'repo/.env.example').write_text('x')
        self.commit(self.mac, 'repo', **{'old.pem': 'x'})
        (self.mac / 'repo/old.pem').write_text('changed')
        self.assertIn('old.pem', self.pack(code=1))
        self.git(self.mac, 'repo', 'cat-file', '-e', self.git(self.mac, 'repo', 'hash-object', 'old.pem'), code=1)
        (self.mac / 'repo/old.pem').unlink()
        self.pack()
        (self.mac / 'repo/.env').write_text('only staged')
        self.git(self.mac, 'repo', 'add', '.env')
        (self.mac / 'repo/.env').unlink()
        self.assertIn('.env', self.pack(code=1))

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
                ('format', edit(lambda manifest: manifest.update(format=5)), 'not a pack this version'),
                ('odd format', edit(lambda manifest: manifest.update(format=True)), 'not a pack this version'),
                ('old', edit(lambda manifest: manifest.update(format=3)), 'pack the work again'),
                ('older', edit(lambda manifest: manifest.update(format=1)), 'pack the work again'),
                ('no scope', edit(lambda manifest: manifest.pop('scope')), 'not a readable pack'),
                ('odd scope', edit(lambda manifest: manifest.update(scope='other')), 'not a pack this version'),
                ('bundle', lambda pack: (pack / 'code.bundle').open('ab').write(b'x'), 'damaged: code.bundle'),
                ('unsaved', edit(lambda manifest: manifest.pop('saved')), 'not a readable pack'),
                ('time', edit(lambda manifest: manifest.update(saved='2026-1-2T03:04:05Z')), 'not a pack this version'),
                ('branch', edit(lambda manifest: manifest.update(branch=None)), 'not a pack this version'),
                ('staged', edit(lambda manifest: manifest.update(staged=manifest['base'])), 'does not match its'),
                ('beside', edit(lambda manifest: manifest.update(beside=['/x/../' + CLAUDE_ID])), 'not a pack this')):
            with self.subTest(name=name):
                bad = self.root / ('bad ' + name)
                shutil.copytree(good, bad)
                change(bad)
                self.assertIn(message, self.relay(self.phone, 'unpack', bad, code=1))
                self.assertEqual(self.state(self.phone), before)
                self.assertFalse((self.phone / '.claude').exists())
        edit(lambda manifest: manifest.update(branch='x\x1b[2J\u202ey'))(good)
        self.assertIn('on branch x\\u001b[2J\\u202ey\n', self.unpack(good)[2])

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
        path = self.mac / '.config/agent-relay/repos.json'

        def name(url):
            self.git(self.mac, 'repo', 'remote', 'set-url', 'origin', url)
            return self.relay(self.mac, 'allow', '--scope', 'personal').strip().replace(': personal (on)', '')
        name('/start')
        rules = json.loads(path.read_text())
        path.write_text(json.dumps(dict(rules, forges=['Lab.example.org'], hosts={
            'work': 'github.com', 'box': 'git.example.org:2222', 'github.com': 'x', 'lab': 'lab.example.org'})))
        for expected, *urls in (
                ('github.com/me/tool', 'git@work:me/tool.git', 'ssh://git@work/me/tool'),
                ('ssh://work/me/tool', 'ssh://work:22/me/tool'),
                ('github.com/me/tool', 'https://user:to@ken@GitHub.com:443/me/tool', 'http://github.com/me/tool.git/'),
                ('ssh://git@x/~/me/tool', 'git@github.com:me/tool'), ('git.sr.ht/~me/tool', 'git@git.sr.ht:~me/tool'),
                ('lab.example.org/me/tool', 'git@lab:me/tool', 'ssh://git@LAB.example.org/me/tool.git',
                 'https://lab.example.org/me/tool'),
                ('ssh://alice@host/~/notes', 'alice@host:notes', 'alice@host:~/notes', 'alice@host:/~/notes',
                 'ssh://alice:PASSWORD@host/~/notes'),
                ('ssh://alice@host:2200/~/notes', '[alice@host:2200]:notes'),
                ('ssh://bob@host/~/notes', 'bob@host:notes'), ('ssh://host/~/notes', 'host:notes'),
                ('ssh://host/~bob/notes', 'alice@host:~bob/notes', 'ssh://host/~bob/notes'),
                ('ssh://host/notes', 'host:/notes', 'ssh://alice@host/notes'),
                ('ssh://host//~/notes', 'ssh://host//~/notes'),
                ('ssh://git.example.org:2222/srv/tool.git', 'box:/srv/tool.git'),
                ('ssh://git.example.org:2222/srv/tool', 'box:/srv/tool/', 'ssh://me@git.example.org:2222/srv/tool',
                 '[me@git.example.org:2222]:/srv/tool'),
                ('ssh://git.example.org:2223/srv/tool', 'ssh://git.example.org:2223/srv/tool'),
                ('ssh://git.example.org/srv/tool', 'me@git.example.org:/srv/tool'),
                ('https://box:22/me/tool', 'https://box:22/me/tool'),
                ('https://git.example.org/tool', 'https://me:TOKEN@git.example.org:443/tool/'),
                ('http://git.example.org/tool', 'http://git.example.org:80/tool'),
                ('git://git.example.org/tool', 'git://git.example.org/tool'),
                ('ssh://[::1]:2222/tool', 'ssh://me@[::1]:2222/tool'), ('ssh://me@[::1]/~/tool', 'me@[::1]:tool'),
                ('file:/srv/a@b:c/tool', '/srv/a@b:c/tool', 'file:///srv/a@b:c/tool/'),
                ('file:/srv/a@b:c/tool.git', '/srv/a@b:c/tool.git', 'file:///srv/a@b:c/tool.git/'),
                ('https://git.example.org/tool.git', 'https://git.example.org/tool.git/'),
                # Git decodes some of them.
                ('file:/srv/a b', 'file:///srv/a%20b', '/srv/a b'),
                ('file:/srv/a%20b', '/srv/a%20b', 'file:///srv/a%2520b'),
                ('ssh://host/a b', 'ssh://host/a%20b', 'host:/a b'), ('ssh://host/a%20b', 'host:/a%20b'),
                ('ssh://host/~bob/x', 'ssh://host/%7Ebob/x'), ('ssh://host/\\u001b[31m', 'ssh://host/%1b[31m'),
                ('git://host/a b', 'git://host/a%20b'),
                ('https://host/a%20b', 'https://host/a%20b')):
            for url in urls:
                with self.subTest(url=url):
                    self.assertEqual(name(url), expected)
        # An earlier version gave this name to all of them.
        path.write_text(json.dumps(dict(rules, repos={'host/notes': 'personal'})))
        self.session()
        for url in ('alice@host:notes', 'host:/notes', 'ssh://host/notes'):
            self.git(self.mac, 'repo', 'remote', 'set-url', 'origin', url)
            self.assertIn('is not allowed', self.pack(code=1))
        for url in ('odd::https://me:TOKEN@host/x', 'file://host/srv/TOKEN', 'file:///srv/TOKEN%00x'):
            self.git(self.mac, 'repo', 'remote', 'set-url', 'origin', url)
            error = self.relay(self.mac, 'allow', '--scope', 'personal', code=1)
            self.assertEqual(('not supported' in error, 'TOKEN' in error), (True, False), error)
        # Neither the branch nor push settings change which repository this is.
        self.git(self.mac, 'repo', 'remote', 'add', 'fork', 'https://github.com/fork/tool')
        self.git(self.mac, 'repo', 'config', 'remote.pushDefault', 'fork')
        self.assertEqual(name('https://github.com/me/tool'), 'github.com/me/tool')
        self.assertIn('github.com/fork/tool', self.relay(self.mac, 'allow', '--scope', 'work', '--remote', 'fork'))

    def test_same_relative_remote_can_mean_different_repositories(self):
        for name in ('one', 'two'):
            (self.mac / name).mkdir()
            self.git(self.mac, '.', 'clone', '-q', '--bare', self.root / 'origin.git', name + '/origin.git')
            self.git(self.mac, name, 'clone', '-q', 'origin.git', 'app')
            self.git(self.mac, name + '/app', 'remote', 'set-url', 'origin', '../origin.git')
            (self.mac / name / 'app/sub').mkdir()
        shown = self.relay(self.mac, 'allow', '--scope', 'personal', cwd='one/app/sub')
        self.assertEqual(shown, 'file:%s: personal (on)\n' % (self.mac / 'one/origin.git'))
        path = self.session()
        for name, code in (('two', 1), ('one', 0)):
            path.write_text(json.dumps({'cwd': str(self.mac / name / 'app')}) + '\n')
            self.pack(cwd=name + '/app', code=code)

    def test_old_git_is_refused(self):
        for version, code in (('2.30.9', 1), ('1.99.0', 1), ('2.31.0-rc0', 0), ('2.39.5 (Apple Git-154)', 0),
                              ('3.0.0', 0)):
            path = self.shim('[ "$1" = --version ] && echo "git version %s" && exit' % version)
            output = self.relay(self.mac, 'status', PATH=path, code=code)
            self.assertEqual('Git 2.31 or later is needed; this is: git version ' + version in output, bool(code))

    def test_inherited_git_variables_are_refused(self):
        self.allowed()
        self.session()
        pack, before = self.pack(), self.state(self.phone)
        for name, value in (('GIT_DIR', self.phone / 'repo/.git'), ('GIT_WORK_TREE', self.phone / 'repo'),
                            ('GIT_INDEX_FILE', 'x'), ('GIT_OBJECT_DIRECTORY', 'x'), ('GIT_NAMESPACE', 'x')):
            self.assertIn('unset ' + name, self.relay(self.phone, 'unpack', pack, code=1, **{name: str(value)}))
        self.assertEqual(self.state(self.phone), before)
        self.unpack(pack, GIT_PREFIX='docs/', GIT_CONFIG_COUNT='0')

    def test_unfinished_operations_are_refused_from_any_folder(self):
        self.allowed()
        self.session()
        repo = self.mac / 'repo'
        (repo / 'docs').mkdir()
        start = self.git(self.mac, 'repo', 'rev-parse', 'HEAD')
        self.git(self.mac, 'repo', 'checkout', '-q', '-b', 'side')
        side = self.commit(self.mac, 'repo', edited='side')
        self.git(self.mac, 'repo', 'checkout', '-q', 'main')
        self.commit(self.mac, 'repo', edited='main')
        for command in (['merge', side], ['cherry-pick', side], ['rebase', side], ['revert', '--no-edit', start]):
            with self.subTest(command=command[0]):
                if command[0] == 'revert':
                    command[-1] = self.commit(self.mac, 'repo', edited='a')
                    self.commit(self.mac, 'repo', edited='b')
                self.git(self.mac, 'repo', *command, code=1)
                self.assertIn('is unfinished here', self.pack(code=1, cwd='repo/docs'))
                (repo / 'edited').write_text('resolved')
                self.git(self.mac, 'repo', 'add', 'edited')
                before = self.state(self.mac)
                self.assertIn('is unfinished here', self.pack(code=1, cwd='repo/docs'))
                self.assertEqual(self.state(self.mac), before)
                self.git(self.mac, 'repo', command[0], '--abort')
        self.pack(cwd='repo/docs')

    def test_submodules(self):
        self.allowed()
        self.session()
        library, local = self.root / 'library', ('-c', 'protocol.file.allow=always')
        self.git(self.mac, '.', 'init', '-q', '-b', 'main', library)
        self.commit(self.mac, library, code='1')
        self.git(self.mac, 'repo', *local, 'submodule', '--quiet', 'add', library, 'lib')
        self.git(self.mac, 'repo', 'commit', '-q', '-m', 'lib')
        self.git(self.mac, 'repo', 'push', '-q', 'origin', 'main')
        self.git(self.phone, 'repo', *local, 'pull', '-q')
        self.git(self.phone, 'repo', *local, 'submodule', '--quiet', 'update', '--init')
        for name in ('code', 'new'):
            path = self.mac / 'repo/lib' / name
            old = path.read_text() if path.exists() else None
            path.write_text('changed')
            self.assertIn('submodules with changes cannot be packed: lib', self.pack(code=1))
            path.write_text(old) if old else path.unlink()
        # A commit moves the submodule to a state the phone does not have. Unpacking must not fetch it.
        moved = self.commit(self.mac, library, code='2')
        self.git(self.mac, 'repo/lib', 'fetch', '-q')
        self.git(self.mac, 'repo/lib', 'checkout', '-q', moved)
        self.git(self.mac, 'repo', 'add', 'lib')
        self.git(self.mac, 'repo', 'config', 'submodule.lib.ignore', 'all')
        self.assertIn('changed submodules or nested repositories cannot be packed: lib', self.pack(code=1))
        self.git(self.mac, 'repo', 'commit', '-q', '-m', 'move lib')
        self.assertIn('which are not in the pack. Push them from the submodules, or the other device cannot get '
                      'them: lib\n', self.pack(notes=True)[1])
        pack, notes = self.pack(notes=True, args=['--full-history'])
        self.assertIn('cannot get them: lib\n', notes)
        for key, value in (('protocol.file.allow', 'always'), ('fetch.recurseSubmodules', 'true'),
                           ('submodule.recurse', 'true')):
            self.git(self.phone, 'repo', 'config', key, value)
        self.unpack(pack)
        self.git(self.phone, 'repo/lib', 'cat-file', '-e', moved, code=1)
        # In a submodule, the new worktree would land inside the folder .git of the repository around it.
        self.git(self.phone, 'repo/lib', 'remote', 'set-url', 'origin', self.root / 'origin.git')
        self.assertIn('this is a submodule', self.relay(self.phone, 'unpack', pack, cwd='repo/lib', code=1))
        self.assertEqual([path.name for path in (self.phone / 'repo/.git/modules').iterdir()], ['lib'])

    def test_staged_and_unstaged_work_arrive_as_they_were(self):
        self.allowed()
        self.session()
        repo = self.unfinished()
        (repo / 'staged').write_text('staged, then edited again')
        self.git(self.mac, 'repo', 'rm', '-q', '--cached', '.gitignore')
        for name in ('kept', 'forced', 'planned'):
            (repo / name).write_text('new')
        (repo / '.gitignore').write_text('ignored\nforced\nplanned\n')
        (repo / 'committed').write_text('only staged')
        self.git(self.mac, 'repo', 'add', '--force', 'committed', 'kept', 'forced')
        self.git(self.mac, 'repo', 'add', '--force', '--intent-to-add', 'planned')
        (repo / 'committed').write_text('unpushed')

        def work(home, cwd):
            return [self.git(home, cwd, *args) for args in (
                ['diff', '--cached'], ['diff', '--', ':!planned'], ['status', '--porcelain', '--', ':!planned'])]
        pack, notes = self.pack(notes=True)
        warning = 'WARNING: ignored files, which Git does not show after unpacking: planned\n'
        self.assertIn(warning, notes)
        worktree, new, output = self.unpack(pack)
        self.assertIn(warning, output)
        self.assertEqual(work(self.phone, worktree), work(self.mac, 'repo'))
        self.assertEqual((worktree / 'planned').read_text(), 'new')
        self.assertIn('only staged', self.git(self.phone, worktree, 'show', ':committed'))

    def test_odd_file_names_are_shown_safely(self):
        self.allowed()
        self.session()
        repo = os.fsencode(self.mac / 'repo')
        with open(repo + b'/.git/info/exclude', 'w') as stream:
            stream.write('*.odd\n')
        shutil.copy(self.mac / 'repo/.git/info/exclude', self.phone / 'repo/.git/info/exclude')
        names = {b'a\x1b[2J.odd': 'a\\u001b[2J.odd', b'caf\xe9.odd': 'caf\\udce9.odd'}
        for name in list(names):
            try:
                open(repo + b'/' + name, 'w').close()
            except OSError:
                del names[name]  # On a Mac, names have to be UTF-8.
        self.git(self.mac, 'repo', 'add', '--force', '--intent-to-add', '--', '*.odd')
        if len(names) == 2:
            self.packs = self.root / os.fsdecode(b'p\xe9')
        output = self.pack(notes=True)[1]
        pack, = self.packs.iterdir()
        warning = 'after unpacking: %s\n' % ', '.join(names.values())
        self.assertIn(warning, output)
        self.assertIn(warning, self.unpack(pack)[2])

    def test_what_a_pack_builds_on(self):
        self.allowed()
        session = self.session()
        # A fork's commit cannot be fetched from origin, so it has to be in the pack.
        for name in ('fork', 'origin/fork'):
            self.git(self.mac, '.', 'clone', '-q', '--bare', self.root / 'origin.git', self.root / name.replace('/', '-'))
            # Not "remote add": newer Git refuses names like origin/fork, but older clones can have them.
            self.git(self.mac, 'repo', 'config', 'remote.%s.url' % name, self.root / name.replace('/', '-'))
            self.git(self.mac, 'repo', 'config', 'remote.%s.fetch' % name, '+refs/heads/*:refs/remotes/%s/*' % name)
            self.commit(self.mac, 'repo', **{name.replace('/', '-'): 'x'})
            self.git(self.mac, 'repo', 'push', '-q', name, 'main')
        pack, notes = self.pack(notes=True)
        self.assertIn('NOTE: commits already known from origin are not in the pack', notes)
        self.assertNotIn('look like secrets', notes)
        self.unpack(pack)
        # The branch was deleted on the server, but this clone still remembers it.
        self.git(self.mac, 'repo', 'checkout', '-q', '-b', 'topic')
        self.commit(self.mac, 'repo', **{'.env': 'x'})
        self.git(self.mac, 'repo', 'rm', '-q', '.env')
        self.git(self.mac, 'repo', 'commit', '-q', '-m', 'remove')
        self.assertIn("a later commit deletes them: .env\n", self.pack(notes=True)[1])
        self.git(self.mac, 'repo', 'push', '-q', 'origin', 'topic')
        self.git(self.mac, '.', '--git-dir', self.root / 'origin.git', 'branch', '-q', '-D', 'topic')
        self.git(self.phone, 'repo', 'fetch', '-q')
        self.assertIn('--full-history', self.relay(self.phone, 'unpack', self.pack(), code=1))
        pack, notes = self.pack(notes=True, args=['--full-history'])
        self.assertIn('the whole history of this branch', notes)
        self.assertIn("a later commit deletes them: .env\n", notes)
        self.unpack(pack)
        self.git(self.mac, '.', 'clone', '-q', '--depth', '1', 'file://%s' % (self.root / 'fork'), 'shallow')
        self.git(self.mac, 'shallow', 'remote', 'set-url', 'origin', self.root / 'origin.git')
        session.write_text(json.dumps({'cwd': str(self.mac / 'shallow')}) + '\n')
        self.pack(cwd='shallow')
        self.assertIn('git fetch --unshallow', self.pack(cwd='shallow', args=['--full-history'], code=1))
        self.git(self.mac, 'shallow', 'config', 'remote.origin.promisor', 'true')
        self.assertIn('partial clone', self.pack(cwd='shallow', code=1))

    def test_lfs_content_is_never_lost_silently(self):
        self.allowed()
        self.session()
        clean = self.root / 'clean.py'
        clean.write_text('import hashlib, sys\ndata = sys.stdin.buffer.read()\nprint("version https://git-lfs.github.com/'
                         'spec/v1\\noid sha256:%s\\nsize %d" % (hashlib.sha256(data).hexdigest(), len(data)))\n')
        for home in (self.mac, self.phone):
            self.git(home, 'repo', 'config', 'filter.lfs.clean', '"%s" "%s"' % (sys.executable, clean))
        repo = self.mac / 'repo'
        self.commit(self.mac, 'repo', **{'.gitattributes': '*.psd filter=lfs\n', 'logo.psd': 'one'})
        self.assertIn('new or changed, and a pack cannot carry their content: logo.psd', self.pack(code=1))
        self.git(self.mac, 'repo', 'push', '-q', 'origin', 'main')
        self.git(self.phone, 'repo', 'pull', '-q')
        self.git(self.mac, 'repo', 'mv', 'logo.psd', 'same.psd')
        for args in ([], ['--full-history']):
            pack, notes = self.pack(notes=True, args=args)
            self.assertIn('git lfs pull', notes)
        output = self.unpack(pack)[2]
        self.assertRegex(output, 'git lfs pull.*: same.psd\n')
        (repo / 'same.psd').write_text('two')
        self.assertIn('cannot carry their content: same.psd', self.pack(code=1, args=['--full-history']))
        # Back to a version that was pushed long ago.
        self.commit(self.mac, 'repo', **{'same.psd': 'two'})
        self.git(self.mac, 'repo', 'push', '-q', 'origin', 'main')
        (repo / 'same.psd').write_text('one')
        self.pack()
        (repo / 'same.psd').write_text('three')
        self.assertIn('cannot carry their content: same.psd', self.pack(code=1))
        self.git(self.mac, 'repo', 'add', 'same.psd')
        (repo / 'same.psd').write_text('one')
        self.assertIn('cannot carry their content: same.psd', self.pack(code=1))

    def test_many_small_files_are_scanned_quickly(self):
        count, filler = 20000, 'x' * 900
        rows = ['commit refs/heads/many\ncommitter T <t@example.org> 0 +0000\ndata 0\n']
        rows += ['M 100644 inline d%d/f%d\ndata 906\n%06d%s\n' % (n // 500, n, n, filler) for n in range(count)]
        subprocess.run(['git', 'fast-import', '--quiet'], input=''.join(rows).encode(), cwd=self.mac / 'repo',
                       env=self.env(self.mac), check=True, timeout=60)
        # Copying the rest of the data for each file would take several times as long as this.
        scan = 'import sys; sys.path.insert(0, sys.argv[1]); import relay; print(relay.lfs_files("refs/heads/many"))'
        done = subprocess.run([sys.executable, '-I', '-B', '-c', scan, SCRIPT.parent], cwd=self.mac / 'repo',
                              env=self.env(self.mac), capture_output=True, encoding='utf-8', timeout=20)
        self.assertEqual(done.stdout, 'set()\n', done.stderr)

    def test_whole_session_must_stay_in_this_checkout_also_when_it_returns(self):
        self.allowed()
        path = self.session()
        agent = path.with_suffix('') / 'subagents/a.jsonl'
        good = agent.read_text()
        for file in (path, agent):
            with self.subTest(file=file.name):
                old = file.read_text()
                file.write_text(old.split('\n')[0] + '\n' + json.dumps({'cwd': '/work/secret'}) + '\n')
                self.assertIn('also worked outside', self.pack(code=1))
                file.write_text(old.split('\n')[0] + '\n{"cut\n')
                self.assertRegex(self.pack(code=1), 'line 2 of .* is damaged')
                file.write_text(old)
        old = path.read_text()
        codex, inside, other = self.session('codex'), self.mac / 'repo/a b%', self.mac / 'other é'
        start = codex.read_text().split('\n')[0] + '\n'
        start += json.dumps({'type': 'turn_context', 'payload': {'cwd': str(self.mac / 'repo')}}) + '\n'

        def ran(place):
            return {'type': 'item_completed', 'item': {'type': 'CommandExecution', 'cwd': place}}

        def call(**given):
            return {'type': 'function_call', 'name': 'exec_command', 'arguments': json.dumps(given)}
        for record, error in (
                (ran(inside.as_uri()), None), (ran(str(inside)), None), (call(workdir='sub'), None), (call(), None),
                (dict(call(), arguments='{'), None), (dict(call(workdir='/work'), name='other'), None),
                (ran(other.as_uri()), 'also worked outside .*other é\n'), (ran(str(other)), 'also worked outside'),
                (ran('file://host/x'), 'no readable folder'), (ran('x'), 'no readable folder'),
                (ran(None), 'no readable folder'), (call(workdir=str(other)), 'also worked outside'),
                (call(workdir='../other'), 'also worked outside'), (call(workdir=5), 'no readable folder'),
                ({'type': 'local_shell_call', 'action': {'working_directory': str(other)}}, 'also worked outside')):
            with self.subTest(record=record):
                codex.write_text(start + json.dumps({'type': 'event_msg', 'payload': record}) + '\n')
                output = self.pack('codex', code=1 if error else 0)
                self.assertTrue(not error or re.search(error, output), output)
        # Complete, only without a line end.
        path.write_text(old.split('\n')[0] + '\n' + json.dumps({'cwd': '/work/secret'}))
        self.assertIn('also worked outside', self.pack(code=1))
        path.write_text(old.split('\n')[0])
        self.assertEqual((self.pack() / 'session/main.jsonl').read_text(), old.split('\n')[0] + '\n')
        path.write_text(old)
        agent.write_text(good)
        beside = path.with_suffix('')
        beside.rename(self.root / 'elsewhere')
        beside.symlink_to(self.root / 'elsewhere')
        self.assertIn('is a link to another place', self.pack(code=1))
        beside.unlink()
        # There, work goes on, and the session comes back. Its beginning names folders of the Mac.
        worktree, new, _ = self.unpack(self.pack())
        placed, = self.phone.glob('.claude/projects/*/%s.jsonl' % new)
        note, = (self.phone / '.local/state/agent-relay').glob('*.json')
        self.assertEqual((note.stat().st_mode & 0o777, note.parent.stat().st_mode & 0o777), (0o600, 0o700))
        back = ('pack', '--harness', 'claude', '--session', new, '--to', self.packs)
        self.relay(self.phone, *back, cwd=worktree)
        with placed.open('a') as stream:
            stream.write(json.dumps({'cwd': str(worktree)}) + '\n')
        output = self.relay(self.phone, *back, cwd=worktree)
        self.unpack(output.strip().splitlines()[-1], home=self.mac)
        text, saved = placed.read_text(), note.read_text()
        placed.write_text(text + json.dumps({'cwd': '/work/secret'}) + '\n')
        self.assertRegex(self.relay(self.phone, *back, cwd=worktree, code=1), 'also worked outside .*: /work/secret\n')
        placed.write_text(text.replace('HERON', 'OTTER'))
        self.assertIn('also worked outside', self.relay(self.phone, *back, cwd=worktree, code=1))
        placed.write_text(text)
        note.write_text(saved.replace('repo-relay', 'other'))
        self.assertIn('also worked outside', self.relay(self.phone, *back, cwd=worktree, code=1))

    def test_paths_of_saved_tool_results_are_updated(self):
        self.allowed()
        path = self.session()
        (path.with_suffix('') / 'tool-results/b.txt').write_text('RESULT')
        opaque = {'c.bin': b'\xff\x00' + CLAUDE_ID.encode(), 'd.jsonl': b'no JSON, ' + CLAUDE_ID.encode(),
                  'e': b'{"cut'}
        for name, data in opaque.items():
            (path.with_suffix('') / 'tool-results' / name).write_bytes(data)
        (path.with_suffix('') / 'folder').symlink_to(self.mac)
        # The store is reached through a link, so the folder has two spellings. JSON can escape any character.
        (self.mac / '.claude').rename(self.mac / 'störe "1"')
        (self.mac / '.claude').symlink_to(self.mac / 'störe "1"')
        shown = str(path.with_suffix('') / 'tool-results/b.txt')
        real = shown.replace('.claude', 'störe "1"')
        other = str(path.with_suffix('') / 'tool-results/missing.txt')
        first = '{"cwd":%s, "n": 1.0,"a":"\\"saved\\" to: %s.","b":"%s"}' % (
            json.dumps(str(self.mac / 'repo')), shown.replace('-results', '\\u002dresults'), other)
        first = first.replace('"n": 1.0', '"n": 1.0,"c":"%s"' % shown.replace('b.txt', 'c.bin'))
        plain = '{"z": 1e2,  "kept" : "\\u00e9 %s"}' % CLAUDE_ID
        path.write_text('%s\n%s\n' % (first, plain))
        (path.with_suffix('') / 'subagents/a.jsonl').write_text(json.dumps({'c': real}) + '\n')
        pack, output = self.pack(notes=True)
        self.assertIn('NOTE: not packed, from the folder of the session: folder, memory/private.md, '
                      'subagents/c.token, tool-results/link.txt\n', output)
        worktree, new, _ = self.unpack(pack)
        placed, = self.phone.glob('.claude/projects/*/%s.jsonl' % new)
        one, two, _ = placed.read_text().split('\n')
        found = json.loads(one)['a'][len('"saved" to: '):-1]
        self.assertEqual(Path(found).read_text(), 'RESULT')
        self.assertTrue(found.startswith(str(self.phone)))
        self.assertEqual(json.loads(one)['b'], other.replace(CLAUDE_ID, new))
        self.assertIn('"n": 1.0,', one)
        self.assertEqual(json.loads(one)['c'], found.replace('b.txt', 'c.bin'))
        for name, data in opaque.items():
            self.assertEqual((Path(found).parent / name).read_bytes(), data)
        self.assertEqual(two, plain.replace(CLAUDE_ID, new))
        agent = json.loads((placed.with_suffix('') / 'subagents/a.jsonl').read_text())
        self.assertEqual(agent['c'], found)

    def test_failed_unpack_leaves_nothing_and_can_be_repeated(self):
        self.allowed()
        self.session()
        self.unfinished()
        pack = self.pack()
        before = self.state(self.phone)
        state = self.phone / '.local/state/agent-relay'
        (state / 'running').mkdir(parents=True)
        for step in ('.claude', 'repo/.git/worktrees', 'ignored files', 'origin note'):
            with self.subTest(step=step):
                block, options = self.phone / step, {}
                if step == 'ignored files':
                    options['PATH'] = self.shim('case "$*" in *" check-ignore "*) echo STOP >&2; exit 128;; esac')
                elif step == 'origin note':
                    state.chmod(0o500)
                else:
                    block.write_text('x')  # A file where a folder is needed.
                output = self.relay(self.phone, 'unpack', pack, code=1, **options)
                self.assertNotIn('Cleaning up failed', output)
                self.assertEqual('STOP' in output, step == 'ignored files')
                state.chmod(0o700)
                if block.is_file():
                    block.unlink()
                self.assertEqual(self.state(self.phone), before)
                self.assertEqual(sorted(path.name for path in self.phone.iterdir()), ['.config', '.local', 'repo'])
                self.assertEqual([path for path in state.rglob('*') if path.is_file()], [])
        self.unpack(pack)

    def test_next_run_removes_what_a_killed_one_left(self):
        self.allowed()
        self.session()
        self.unfinished()
        (self.packs / '.partial-mine').mkdir(parents=True)
        self.git(self.mac, 'repo', 'update-ref', 'refs/relay/mine', 'HEAD')
        flag = self.root / 'flag'
        path = self.shim('case "$*" in *" bundle create "*) echo $$ > "%s.new"; mv "%s.new" "%s"; exec sleep 60;; esac'
                         % ((flag,) * 3))
        killed = subprocess.Popen([sys.executable, '-I', '-B', str(SCRIPT), 'pack', '--harness', 'claude', '--session',
                                   CLAUDE_ID, '--to', str(self.packs)], cwd=self.mac / 'repo',
                                  env=dict(self.env(self.mac), PATH=path), stdout=subprocess.DEVNULL)
        self.addCleanup(killed.wait)
        self.addCleanup(killed.kill)
        end = time.monotonic() + 30
        while not flag.exists() and time.monotonic() < end:
            time.sleep(0.05)
        child = int(flag.read_text())

        def left():
            return (len(list(self.packs.glob('.partial-2*/session/main.jsonl'))),
                    len(self.git(self.mac, 'repo', 'for-each-ref', 'refs/relay').split('\n')))
        try:
            self.assertNotIn('killed', self.pack(notes=True)[1])
            self.assertEqual(left(), (1, 2))
            killed.kill()
            killed.wait()
            self.assertNotIn('killed', self.pack(notes=True)[1])  # Its Git process still works on them.
            self.assertEqual(left(), (1, 2))
        finally:
            os.kill(child, signal.SIGKILL)
        end = time.monotonic() + 30
        while left() != (0, 1) and time.monotonic() < end:
            self.pack()
        self.assertEqual(left(), (0, 1))
        self.assertTrue((self.packs / '.partial-mine').is_dir())
        self.git(self.mac, 'repo', 'rev-parse', '--verify', 'refs/relay/mine')
        running = self.mac / '.local/state/agent-relay/running'
        self.assertEqual(list(running.iterdir()), [])
        # Unpacking does the same. What a record may name is limited.
        for ref, gone in (('refs/heads/main', False), ('refs/relay/mine', True)):
            pack, record = self.pack(), {'git': str(self.mac / 'repo/.git'), 'ref': ref, 'partial': None}
            (running / 'x.json').write_text(json.dumps(record))
            self.assertEqual('was not completely removed' in self.unpack(pack, home=self.mac)[2], not gone)
            self.assertEqual((running / 'x.json').exists(), not gone)
            self.assertEqual(self.git(self.mac, 'repo', 'for-each-ref', ref) == '', gone)
        # This record does not say which folder it means, so that nothing is there proves nothing.
        (running / 'x.json').write_text(json.dumps(record))
        self.assertIn('did not note which folder', self.pack(notes=True)[1])
        self.assertTrue((running / 'x.json').exists())

    def test_pack_does_not_land_in_any_checkout(self):
        self.allowed()
        path, repo, linked = self.session(), self.mac / 'repo', self.mac / 'linked one'
        self.git(self.mac, 'repo', 'worktree', 'add', '-q', '--detach', linked)
        (self.root / 'link').symlink_to(repo)
        for cwd in (repo, linked):
            path.write_text(json.dumps({'cwd': str(cwd)}) + '\n')
            for place in (repo / 'x', linked / 'x/y', linked, repo / '.git/x', self.root / 'link/x'):
                with self.subTest(cwd=cwd.name, place=place):
                    self.packs = place
                    self.assertIn('choose a folder outside', self.pack(cwd=cwd, code=1))
                    self.assertFalse((repo / 'x').exists() or (linked / 'x').exists() or (repo / '.git/x').exists())
            self.packs = self.mac / 'linked one else'
            self.pack(cwd=cwd)
        # Another repository could commit it or pack it, above all the one around a submodule.
        self.git(self.mac, '.', 'init', '-q', 'around')
        self.git(self.mac, 'around', '-c', 'protocol.file.allow=always', 'submodule', '--quiet', 'add',
                 self.root / 'origin.git', 'deep/lib')
        path.write_text(json.dumps({'cwd': str(self.mac / 'around/deep/lib')}) + '\n')
        for place in (self.mac / 'around/packs', repo / 'x'):
            self.packs = place
            self.assertIn('choose a folder outside', self.pack(cwd='around/deep/lib', code=1))
            self.assertFalse(place.exists())
        self.packs = self.mac / 'packs'
        self.pack(cwd='around/deep/lib')

    def test_two_runs_with_the_same_pack(self):
        self.allowed()
        self.session()
        pack, flag, go = self.pack(), self.root / 'flag', self.root / 'go'
        path = self.shim('case "$*" in *" update-ref refs/heads/"*) : > "%s"\n'
                         'while [ ! -e "%s" ]; do sleep 0.05; done;; esac' % (flag, go))

        def made():
            return [self.git(self.phone, 'repo', *args) for args in (
                ['worktree', 'list'], ['branch', '-v'], ['status', '--porcelain'])]
        slow = subprocess.Popen([sys.executable, '-I', '-B', str(SCRIPT), 'unpack', str(pack)], cwd=self.phone / 'repo',
                                env=dict(self.env(self.phone), PATH=path), stdout=subprocess.DEVNULL,
                                stderr=subprocess.PIPE, encoding='utf-8')
        try:
            end = time.monotonic() + 30
            while not flag.exists() and time.monotonic() < end:
                time.sleep(0.05)
            self.assertTrue(flag.exists())
            worktree, new, _ = self.unpack(pack)
            (worktree / 'edited').write_text('work of the first')
            before = made()
        finally:
            go.write_text('')
            error = slow.communicate(timeout=30)[1]
        self.assertEqual((slow.returncode, 'already unpacked' in error), (1, True), error)
        self.assertEqual(made(), before)
        self.assertEqual(self.git(self.phone, 'repo', 'for-each-ref', 'refs/relay'), '')
        self.assertEqual((worktree / 'edited').read_text(), 'work of the first')
        self.assertEqual(len(list(self.phone.glob('.claude/projects/*/%s.jsonl' % new))), 1)

    def test_worktree_that_was_stopped_halfway(self):
        self.allowed()
        self.session()
        pack, before = self.pack(), self.state(self.phone)
        half = ('case "$*" in *" worktree add "*) "%s" "$@"\ncd "%s" || exit\nprintf "%%s" > locked\n%%s\nexit 9;; esac'
                % (shutil.which('git'), self.phone / 'repo/.git/worktrees' / ('repo-relay-' + pack.name)))
        # Git translates the reason.
        german = '$([ "$LANGUAGE" = C ] && echo initializing || echo initialisiere)'
        for reason, more in ((german, ':'), (german, 'echo %s > HEAD' % ('0' * 40))):
            error = self.relay(self.phone, 'unpack', pack, code=1, PATH=self.shim(half % (reason, more)))
            self.assertNotIn('Cleaning up failed', error)
            self.assertEqual(self.state(self.phone), before)
        # Locks and branches of others stay.
        for reason, more, message in (
                ('mine', ':', 'was locked meanwhile'),
                ('initializing', 'echo ref: refs/heads/main > HEAD', 'is not from this run')):
            error = self.relay(self.phone, 'unpack', pack, code=1, PATH=self.shim(half % (reason, more)))
            self.assertIn(message, error)
            self.assertIn('--force is needed twice', error)
            worktree = self.phone / ('repo-relay-' + pack.name)
            self.assertTrue((worktree / 'edited').exists())
            self.git(self.phone, 'repo', 'worktree', 'remove', '--force', '--force', worktree)
            self.git(self.phone, 'repo', 'branch', '-q', '-D', 'relay-' + pack.name)
        # Git before 2.36 cannot list such a path clearly.
        self.git(self.phone, 'repo', 'worktree', 'add', '-q', '--detach', '../two\nbare')
        self.assertIn('cannot read the list of worktrees', self.relay(self.phone, 'unpack', pack, code=1))
        self.git(self.phone, 'repo', 'worktree', 'remove', '../two\nbare')
        self.git(self.phone, 'repo', 'worktree', 'add', '-q', '--detach', '../linked')
        self.assertTrue(self.unpack(pack, cwd='linked')[0].exists())  # Still beside the main checkout.

    def test_leftovers_on_storage_that_is_away(self):
        self.allowed()
        self.session()
        self.packs.mkdir()
        card, away, other = self.packs, self.root / 'away', self.root / 'other'
        path = self.shim('case "$*" in *" bundle create "*) mv "%s" "%s"; mkdir "%s"; exit 9;; esac'
                         % (card, away, card))
        self.pack(code=1, PATH=path)  # The card was changed for an empty one.
        running = self.mac / '.local/state/agent-relay/running'
        record, = running.iterdir()

        def left():
            self.packs = other
            notes = self.pack(notes=True)[1]
            self.assertEqual('was not completely removed' in notes, record.exists())
            self.assertEqual(str(record) in notes, record.exists())
            return record.exists(), len(list(self.root.glob('*/.partial-*/session/main.jsonl')))
        self.assertEqual(left(), (True, 1))
        card.rmdir()
        self.assertEqual(left(), (True, 1))
        away.rename(card)
        card.chmod(0)
        try:
            state = self.pack(notes=True)[1], record.exists()
        finally:
            card.chmod(0o700)
        self.assertEqual(('was not completely removed' in state[0], state[1]), (True, True))
        self.assertEqual(left(), (False, 0))

    def test_changes_that_git_was_told_to_overlook_are_named(self):
        self.allowed()
        self.session()
        repo = self.mac / 'repo'
        for name, mark in (('edited', '--assume-unchanged'), ('gone', '--skip-worktree'),
                           ('staged', '--skip-worktree')):
            self.git(self.mac, 'repo', 'update-index', mark, name)
        self.assertNotIn('told to overlook', self.pack(notes=True)[1])
        (repo / 'edited').write_text('hidden')
        (repo / 'gone').unlink()
        before = self.git(self.mac, 'repo', 'ls-files', '-v'), (repo / '.git/index').read_bytes()
        warning = '(assume-unchanged or skip-worktree): %s\n'
        self.assertIn(warning % 'edited, gone', self.pack(notes=True)[1])
        self.assertEqual((self.git(self.mac, 'repo', 'ls-files', '-v'), (repo / '.git/index').read_bytes()), before)

    def test_sparse_checkouts_are_refused(self):
        self.allowed()
        self.session()
        for name in ('in/file', 'out/file'):
            (self.mac / 'repo' / name).parent.mkdir()
            (self.mac / 'repo' / name).write_text('old')
        self.git(self.mac, 'repo', 'add', '.')
        self.git(self.mac, 'repo', 'commit', '-q', '-m', 'folders')
        for name in ('in/file', 'out/file'):
            (self.mac / 'repo' / name).write_text('new')
        pack = self.pack()
        for home in (self.mac, self.phone):
            # Git writes these settings itself, but some versions fail to when files have changes.
            (home / 'repo/.git/info/sparse-checkout').write_text('/in/\n')
            self.git(home, 'repo', 'config', 'core.sparseCheckout', 'true')
        before = self.state(self.phone)
        self.assertIn('git sparse-checkout disable', self.pack(code=1))
        self.assertIn('git sparse-checkout disable', self.relay(self.phone, 'unpack', pack, code=1))
        self.assertEqual(self.state(self.phone), before)
        # A linked worktree can turn it off for itself, but a new one would have it.
        self.git(self.phone, 'repo', 'config', 'extensions.worktreeConfig', 'true')
        self.git(self.phone, 'repo', 'config', '--worktree', 'core.sparseCheckout', 'false')
        self.assertIn('git sparse-checkout disable', self.relay(self.phone, 'unpack', pack, code=1))
        for home in (self.mac, self.phone):
            self.git(home, 'repo', 'config', 'core.sparseCheckout', 'false')
        self.pack()
        worktree = self.unpack(pack)[0]
        self.assertEqual([(worktree / name).read_text() for name in ('in/file', 'out/file')], ['new', 'new'])

    def test_claude_finds_the_session_at_unusual_paths(self):
        self.allowed()
        self.session()
        pack = self.pack()
        self.git(self.phone, '.', 'clone', '-q', self.root / 'origin.git', 'a\U0001f600é_b')
        self.relay(self.phone, 'unpack', pack, cwd='a\U0001f600é_b')
        found, = (self.phone / '.claude/projects').iterdir()
        self.assertTrue(found.name.endswith('-phone-a----b-relay-' + pack.name), found.name)
        room = 200 - len('%s/-relay-%s' % (self.phone, pack.name))
        for size, code in ((room + 1, 1), (room, 0)):
            self.git(self.phone, '.', 'clone', '-q', self.root / 'origin.git', 'x' * size)
            output = self.relay(self.phone, 'unpack', pack, cwd='x' * size, code=code)
            self.assertEqual('clone with a shorter path' in output, bool(code))
            self.assertEqual(self.git(self.phone, 'x' * size, 'branch', '--list', 'relay-*') == '', bool(code))

    def test_large_files_are_not_read_as_a_whole(self):
        script = '''
import hashlib, sys, tracemalloc
sys.path.insert(0, sys.argv[1])
import relay
for size in (0, 1, 1 << 20, (30 << 20) + 7):
    data = b'0123456789abcdef' * (size // 16) + b'x' * (size % 16)
    with open(sys.argv[2], 'wb') as stream:
        stream.write(data)
    expected = hashlib.sha256(data).hexdigest()
    del data
    tracemalloc.start()
    assert relay.digest(sys.argv[2]) == expected
    print(tracemalloc.get_traced_memory()[1] < 4 << 20)
    tracemalloc.stop()
'''
        done = subprocess.run([sys.executable, '-I', '-B', '-c', script, SCRIPT.parent, self.root / 'big'],
                              capture_output=True, encoding='utf-8', timeout=60)
        self.assertEqual(done.stdout, 'True\n' * 4, done.stderr)


if __name__ == '__main__':
    unittest.main()
