"""pickup.py between two simulated devices, with real tmux and Git and a stand-in for ssh and the agents."""
import io
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'poc'))
import two_devices  # noqa: E402

# Behaves like an agent: each line typed is a turn. It writes a transcript and calls the hooks it was given.
AGENT = r'''#!%s
import json, os, subprocess, sys, uuid
from pathlib import Path
harness, args, cwd = Path(sys.argv[0]).name, sys.argv[1:], os.getcwd()
def value(flag):
    return args[args.index(flag) + 1] if flag in args else None
if harness == 'claude':
    session = value('--session-id') or value('--resume')
    folder = Path.home() / '.claude/projects' / ''.join(c if c.isalnum() else '-' for c in cwd)
    path = folder / (session + '.jsonl')
    hooks = json.loads(value('--settings'))['hooks']
else:
    session = args[-1] if 'resume' in args else str(uuid.uuid4())
    folder = Path.home() / '.codex/sessions/2026/01/02'
    found = list(Path.home().glob('.codex/sessions/*/*/*/*%%s.jsonl' %% session))
    path = found[0] if found else folder / ('rollout-x-%%s.jsonl' %% session)
path.parent.mkdir(parents=True, exist_ok=True)
def call(event, kind='permission_prompt'):
    if harness == 'claude':
        for hook in hooks.get(event, []):
            subprocess.run(hook['hooks'][0]['command'], shell=True, text=True,
                           input=json.dumps({'session_id': session, 'notification_type': kind}))
    elif event == 'Stop':
        for ident in (session, str(uuid.uuid4())):  # The second is an internal helper without a saved session.
            subprocess.run([*json.loads(value('-c').split('=', 1)[1]),
                            json.dumps({'type': 'agent-turn-complete', 'thread-id': ident})])
def record(text):
    new = not path.exists()
    with open(path, 'a') as stream:
        if harness == 'codex' and new:
            stream.write(json.dumps({'type': 'session_meta', 'payload': {'id': session, 'cwd': cwd}}) + '\n')
        stream.write(json.dumps({'type': 'user', 'cwd': cwd, 'sessionId': session, 'text': text}) + '\n')
assert 'resume' not in args or value('-C') == cwd
print('READY', path.read_text().count('"text"') if path.exists() else 0, flush=True)
for line in sys.stdin:
    call('UserPromptSubmit')
    if line.strip() == 'ask':
        call('Notification')
        print('ALLOW?', flush=True)
        print('ANSWER', sys.stdin.readline().strip(), flush=True)
    record(line.strip())
    print('DID', line.strip(), flush=True)
    call('Stop')
    call('Notification', 'idle_prompt')
    print('IDLE', flush=True)
''' % sys.executable


@unittest.skipUnless(shutil.which('tmux'), 'tmux is not installed')
class Pickup(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix='pk')
        self.addCleanup(tmp.cleanup)
        self.root, home, programs = Path(tmp.name, 'd').resolve(), Path(tmp.name, 'home'), Path(tmp.name, 'bin')
        for folder in (home, programs):
            folder.mkdir()
        for name in ('claude', 'codex'):
            (programs / name).write_text(AGENT)
            (programs / name).chmod(0o700)
        self.home = home
        self.env = two_devices.up(self.root, home, '%s%s%s' % (programs, os.pathsep, os.environ['PATH']))
        self.addCleanup(self.settle)
        self.addCleanup(two_devices.down, self.root)

    def settle(self):
        """Copies are sent in the background: let the last ones end before the folder goes."""
        self.until(lambda: not subprocess.run(['pgrep', '-f', 'pickup.py send .*--folder ' + str(self.root)],
                                              capture_output=True).stdout, 'the last copy to end')

    def until(self, ready, what):
        for _ in range(200):
            found = ready()
            if found:
                return found
            time.sleep(0.1)
        logs = '\n'.join(path.read_text() for path in self.root.glob('*/state/agent-relay/pickup/log'))
        self.fail('waited in vain for %s\n%s' % (what, logs))

    def pickup(self, device, *args, code=0, **options):
        done = subprocess.run([str(self.root / device / 'pickup'), *args], capture_output=True, encoding='utf-8',
                              timeout=60, **options)
        self.assertEqual(done.returncode, code, done.stdout + done.stderr)
        return done.stdout + done.stderr

    def new(self, device, harness='claude'):
        name = re.search(r'session (\S+)', self.pickup(device, 'new', '--detached', harness))[1]
        self.sees(device, name, 'READY 0')
        return name

    def screen(self, device, name):
        return subprocess.run(['tmux', 'capture-pane', '-p', '-t', '=%s:' % name], env=self.env[device],
                              capture_output=True, encoding='utf-8').stdout

    def sees(self, device, name, text):
        self.until(lambda: text in self.screen(device, name), '%r in %s' % (text, name))

    def say(self, device, name, text):
        subprocess.run(['tmux', 'send-keys', '-t', '=%s:' % name, text, 'Enter'], env=self.env[device], check=True)

    def packs(self, device):
        return sorted(path for path in self.root.glob(device + '/state/agent-relay/pickup/inbox/*/*')
                      if not path.name.startswith('.'))

    def git(self, device, *args, cwd='demo'):
        return subprocess.run(['git', *args], cwd=self.root / device / cwd, env=self.env[device], check=True,
                              capture_output=True, encoding='utf-8').stdout

    def test_attaching_shows_the_live_session_and_answers_its_question(self):
        name = self.new('laptop')
        self.say('laptop', name, 'ask')
        self.sees('laptop', name, 'ALLOW?')
        self.assertRegex(self.pickup('phone'), r'1  laptop: demo-claude  \[needs you\]')
        # The phone's own terminal is a tmux pane here, so that the test can type into it.
        viewer = dict(self.env['phone'], TMUX_TMPDIR=str(self.root))
        self.addCleanup(subprocess.run, ['tmux', 'kill-server'], env=viewer)
        subprocess.run(['tmux', 'new-session', '-d', '-s', 'viewer', 'env -u TMUX %s open %s'
                        % (self.root / 'phone/pickup', name)], env=viewer, check=True)

        def viewed():
            return subprocess.run(['tmux', 'capture-pane', '-p', '-t', 'viewer'], env=viewer, capture_output=True,
                                  encoding='utf-8').stdout
        self.until(lambda: 'ALLOW?' in viewed(), 'the question on the phone')
        subprocess.run(['tmux', 'send-keys', '-t', 'viewer', 'yes', 'Enter'], env=viewer, check=True)
        self.sees('laptop', name, 'ANSWER yes')
        self.sees('laptop', name, 'IDLE')
        self.assertIn('[done', self.pickup('laptop'))

    def test_a_sleeping_laptop_is_continued_from_its_copy_claude(self):
        self.continued('claude')

    def test_a_sleeping_laptop_is_continued_from_its_copy_codex(self):
        self.continued('codex')

    def continued(self, harness):
        name, demo = self.new('laptop', harness), self.root / 'laptop/demo'
        (demo / 'calc.py').write_text('staged ' + harness)
        self.git('laptop', 'add', 'calc.py')
        (demo / 'notes').write_text('untracked ' + harness)
        status = self.git('laptop', 'status', '--porcelain')
        self.say('laptop', name, 'one')
        pack = self.until(lambda: self.packs('phone'), 'the copy')[-1]
        self.assertNotIn('copy', self.pickup('phone'))  # Its original can be opened.
        (self.root / 'laptop/off').touch()
        listed = self.pickup('phone')
        self.assertIn('demo %s  [copy, 0 min old]' % harness, listed)
        self.assertIn('laptop is not reachable', listed)
        here = re.search(r'session (\S+)', self.pickup('phone', 'open', '--detached', pack.name))[1]
        self.sees('phone', here, 'READY 1')
        work = 'demo-relay-' + pack.name
        self.assertEqual(self.git('phone', 'status', '--porcelain', cwd=work), status)
        self.assertEqual((self.root / 'phone' / work / 'notes').read_text(), 'untracked ' + harness)
        self.assertEqual(self.git('laptop', 'status', '--porcelain'), status)
        # Opening it twice gives the same session, not a second one.
        self.assertNotIn('[copy', self.pickup('phone'))
        # The laptop is away, so the phone keeps its own copy until the laptop is back.
        self.say('phone', here, 'two')
        self.until(lambda: 'waiting to be sent' in self.pickup('phone'), 'a failed delivery')
        (self.root / 'laptop/off').unlink()
        had = len(self.packs('laptop'))
        self.assertIn('1 sent, 0 still waiting', self.pickup('phone', 'sync'))
        self.assertEqual(len(self.packs('laptop')), had + 1)

    def test_only_allowed_repositories_are_copied_and_received(self):
        name = self.new('laptop')
        relay = [sys.executable, '-I', '-B', str(ROOT / 'relay/relay.py')]
        demo = self.root / 'laptop/demo'
        subprocess.run([*relay, 'allow', '--scope', 'work'], cwd=demo, env=self.env['laptop'], check=True,
                       capture_output=True)
        self.say('laptop', name, 'secret work')
        self.until(lambda: 'switched off' in self.pickup('laptop'), 'the refusal to pack')
        subprocess.run([*relay, 'scope', 'work', 'on'], cwd=demo, env=self.env['laptop'], check=True,
                       capture_output=True)
        self.say('laptop', name, 'more')
        self.until(lambda: 'another scope' in self.pickup('laptop'), 'the refusal to receive')
        self.assertEqual(self.packs('phone'), [])

    def test_only_the_newest_copy_is_kept_and_a_bad_one_is_refused(self):
        name = self.new('laptop')
        self.say('laptop', name, 'one')
        first = self.until(lambda: self.packs('phone'), 'the first copy')
        self.say('laptop', name, 'two')
        self.until(lambda: self.packs('phone') not in ([], first), 'the second copy')
        self.assertEqual(len(self.packs('phone')), 1)
        kept = self.packs('phone')
        for entry in ('../x', kept[0].name + '/../../x', 'other/manifest.json', kept[0].name + '/manifest.json'):
            stream = io.BytesIO()
            with tarfile.open(fileobj=stream, mode='w') as archive:
                info = tarfile.TarInfo(entry)
                info.size = 2
                archive.addfile(info, io.BytesIO(b'{}'))
            done = subprocess.run([str(self.root / 'phone/pickup'), 'receive', '--from', 'laptop'],
                                  input=stream.getvalue(), capture_output=True)
            self.assertEqual(done.returncode, 1, entry)
        self.assertEqual(self.packs('phone'), kept)
        self.assertEqual(list(self.root.rglob('.partial-*')), [])


if __name__ == '__main__':
    unittest.main()
