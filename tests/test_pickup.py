"""pickup.py between two simulated devices, with real tmux and Git and a stand-in for ssh and the agents."""
import io
import json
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
from unittest import mock
import uuid

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / 'poc'), str(ROOT / 'relay')]
import pickup  # noqa: E402
import two_devices  # noqa: E402

# Behaves like an agent: each line typed is a turn. It writes a transcript and calls the hooks it was given.
AGENT = r'''#!%s
import json, os, subprocess, sys, uuid
from pathlib import Path
harness, args, cwd = Path(sys.argv[0]).name, sys.argv[1:], os.getcwd()
if args == ['--version']:
    old = Path.home() / 'old-version'
    if old.exists():
        import time
        time.sleep(60)  # Such as a wrapper that waits for something.
    sys.exit(print('2.1.400 (Claude Code)'))
def value(flag):
    return args[args.index(flag) + 1] if flag in args else None
if harness == 'claude':
    if value('--session-id') and ('--continue' in args or '--resume' in args):
        sys.exit('Error: --session-id cannot be used with --continue or --resume')
    session = value('--session-id') or value('--resume') or str(uuid.uuid4())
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
                            json.dumps({'type': 'agent-turn-complete', 'thread-id': ident, 'turn-id': turn})])
turn = ''
def note(kind):
    if harness == 'codex' and path.exists():
        with open(path, 'a') as stream:
            stream.write(json.dumps({'type': 'event_msg', 'payload': {'type': kind, 'turn_id': turn}}) + '\n')
def record(text):
    new = not path.exists()
    with open(path, 'a') as stream:
        if harness == 'codex' and new:
            stream.write(json.dumps({'type': 'session_meta', 'payload': {'id': session, 'cwd': cwd}}) + '\n')
        stream.write(json.dumps({'type': 'user', 'cwd': cwd, 'sessionId': session, 'text': text}) + '\n')
assert harness != 'codex' or value('-C') == cwd
print('READY', path.read_text().count('"text"') if path.exists() else 0, flush=True)
for line in sys.stdin:
    call('UserPromptSubmit')
    turn = str(uuid.uuid4())
    note('task_started')
    if line.strip() in ('stop', 'hang'):
        record(line.strip())
        call('Interrupt')
        call('Notification', 'idle_prompt')
        print('STOPPED', flush=True)
        continue
    if line.strip() == 'places':
        print('PLACES', *[os.environ.get(name, 'unset') for name in ('CLAUDE_CONFIG_DIR', 'CODEX_HOME')], flush=True)
    if line.strip() == 'ask':
        call('Notification')
        print('ALLOW?', flush=True)
        print('ANSWER', sys.stdin.readline().strip(), flush=True)
    record(line.strip())
    note('task_complete')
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

    def relay(self, device, *args):
        subprocess.run([sys.executable, '-I', '-B', str(ROOT / 'relay/relay.py'), *args],
                       cwd=self.root / device / 'demo', env=self.env[device], check=True, capture_output=True)

    def new(self, device, harness='claude', *args):
        name = re.search(r'session (\S+)', self.pickup(device, 'new', '--detached', harness, *args))[1]
        self.sees(device, name, 'READY 0')
        return name

    def rename(self, name, new):
        subprocess.run(['tmux', 'rename-session', '-t', '=' + name, new], env=self.env['laptop'], check=True)

    def screen(self, device, name):
        return subprocess.run(['tmux', 'capture-pane', '-p', '-t', '=%s:' % name], env=self.env[device],
                              capture_output=True, encoding='utf-8').stdout

    def sees(self, device, name, text):
        self.until(lambda: text in self.screen(device, name), '%r in %s' % (text, name))

    def say(self, device, name, text):
        subprocess.run(['tmux', 'send-keys', '-t', '=%s:' % name, text, 'Enter'], env=self.env[device], check=True)

    def packs(self, device):
        return sorted(path for path in self.root.glob(device + '/state/agent-relay/pickup/inbox/*/*')
                      if not path.name.startswith('.') and path.is_dir())

    def receive(self, pack, name=None, details=None, code=0):
        """Hand a pack to the phone, as the laptop would."""
        stream = io.BytesIO()
        with tarfile.open(fileobj=stream, mode='w') as archive:
            for text in details or ():
                info = tarfile.TarInfo('pickup.json')
                info.size = len(text)
                archive.addfile(info, io.BytesIO(text))
            for path in sorted(pack.rglob('*')):
                if path.is_file():
                    archive.add(path, '%s/%s' % (name or pack.name, path.relative_to(pack)))
        done = subprocess.run([str(self.root / 'phone/pickup'), 'receive', '--protocol', pickup.PROTOCOL, '--from',
                               'laptop'], input=stream.getvalue(), capture_output=True)
        self.assertEqual(done.returncode, code, done.stderr)
        return done.stderr.decode()

    def git(self, device, *args, cwd='demo'):
        return subprocess.run(['git', *args], cwd=self.root / device / cwd, env=self.env[device], check=True,
                              capture_output=True, encoding='utf-8').stdout

    def test_attaching_shows_the_live_session_and_answers_its_question(self):
        name = self.new('laptop')
        self.say('laptop', name, 'ask')
        self.sees('laptop', name, 'ALLOW?')
        self.assertRegex(self.pickup('phone'), r'1  laptop: demo-claude  \[needs you\]')
        self.rename(name, 'fix | login')
        name = 'fix | login'
        self.assertIn('1  laptop: fix | login  [needs you]', self.pickup('phone'))
        # The phone's own terminal is a tmux pane here, so that the test can type into it.
        viewer = dict(self.env['phone'], TMUX_TMPDIR=str(self.root))
        self.addCleanup(subprocess.run, ['tmux', 'kill-server'], env=viewer)
        subprocess.run(['tmux', 'new-session', '-d', '-s', 'viewer', 'env -u TMUX %s open "%s"'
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
        self.rename(name, 'x y')
        self.assertNotIn('copy', self.pickup('phone'))  # Its original can be opened.
        self.rename('x y', name)
        (self.root / 'laptop/off').touch()
        listed = self.pickup('phone')
        self.assertIn('laptop: %s  [copy, 0 min old]' % name, listed)
        self.assertIn('laptop is not reachable', listed)
        here = re.search(r'session (\S+)', self.pickup('phone', 'open', '--detached', name))[1]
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

    def test_only_repositories_allowed_on_both_devices_are_shown_and_copied(self):
        name = self.new('laptop')
        self.assertIn('laptop: %s  [' % name, self.pickup('phone'))
        repo, nonce = 'file:%s/demo.git' % self.root, 'ab' * 16
        ours, others = [json.dumps({'nonce': nonce, 'keys': [pickup.key(nonce, repo, scope)]})
                        for scope in ('personal', 'work')]
        self.assertNotEqual(pickup.key('cd' * 16, repo, 'personal'), pickup.key(nonce, repo, 'personal'))
        ask = ['sessions', '--protocol', pickup.PROTOCOL]
        self.assertEqual(json.loads(self.pickup('laptop', *ask, input=others)),
                         {'protocol': pickup.PROTOCOL, 'sessions': [], 'hidden': 1})
        for wrong in ('', '[]', '{"nonce": "x", "keys": []}', ours.replace(nonce, 'cd' * 8)):
            self.assertNotIn(name, self.pickup('laptop', *ask, input=wrong, code=1))
        self.pickup('laptop', 'sessions', '--protocol', '3', input=ours, code=2)
        with mock.patch.dict(os.environ, self.env['phone'], clear=True), \
                mock.patch.object(pickup.os, 'execvp', side_effect=SystemExit) as attached:
            shown = pickup.overview()[0][0]
            with self.assertRaises(SystemExit):
                pickup.go(shown, False)
            attached.assert_called_once()
            before = pickup.config()
            for changed in ({'peer': 'other'}, {'ssh': 'ssh -4'}):  # While the list was on the screen.
                pickup.write(pickup.config_path(), dict(before, **changed))
                with self.assertRaisesRegex(pickup.Problem, 'was changed'):
                    pickup.go(shown, False)
            pickup.write(pickup.config_path(), before)
            attached.assert_called_once()
        row = json.loads(self.pickup('laptop', 'sessions', '--protocol', pickup.PROTOCOL, input=ours))['sessions'][0]
        direct = ['attach', '--protocol', pickup.PROTOCOL, '--repo', row['repo'], '--scope', 'personal', '--instance']
        self.assertIn('that session has ended', self.pickup('laptop', *direct, '0' * 16, code=1))
        self.pickup('laptop', 'attach', name, code=2)
        self.pickup('laptop', 'sessions', code=2)
        # A session that pickup.py did not label may be anything.
        subprocess.run(['tmux', 'new-session', '-d', '-s', 'other', '-c', str(self.root / 'laptop/demo'), 'sleep 60',
                        ';', 'set-option', '-t', '=other:', '@pickup_harness', 'claude'], env=self.env['laptop'],
                       check=True)
        self.assertNotIn('other', self.pickup('laptop', 'sessions', '--protocol', pickup.PROTOCOL, input=ours))
        self.relay('laptop', 'allow', '--scope', 'work')
        self.say('laptop', name, 'secret work')
        self.assertIn('only on this device: ', self.pickup('laptop'))
        self.assertNotIn(name, self.pickup('phone'))
        self.assertIn('may not be opened', self.pickup('laptop', *direct, row['instance'], code=1))
        self.sees('laptop', name, 'IDLE')
        self.settle()  # Else a slow device packs that turn only after the next line.
        self.relay('laptop', 'scope', 'work', 'on')
        self.assertRegex(self.pickup('phone'), r'^1 session\(s\) of laptop not shown')
        # Everything that goes from the laptop to the phone is written down here.
        crossed = self.root / 'crossed'
        settings = json.loads((self.root / 'laptop/config/agent-relay/pickup.json').read_text())
        ssh = "sh -c 'echo \"$@\" >>%s; tee -a %s | %s \"$@\"' ssh" % (crossed, crossed, settings['ssh'])
        self.pickup('laptop', 'setup', '--name', 'laptop', '--peer', 'phone', '--remote', settings['remote'], '--ssh',
                    ssh)
        self.say('laptop', name, 'more')
        self.until(lambda: 'not allowed there with the same scope' in self.pickup('laptop'), 'the refusal to receive')
        self.assertEqual(self.packs('phone'), [])
        self.assertIn(' accept ', crossed.read_text())
        self.assertNotIn(' receive ', crossed.read_text())
        self.assertNotIn('demo.git', crossed.read_text())

    def test_the_remote_given_to_add_is_used_on_both_devices(self):
        shutil.copytree(self.root / 'demo.git', self.root / 'chosen.git')
        for device in two_devices.DEVICES:
            self.relay(device, 'deny')
            self.git(device, 'remote', 'add', 'chosen', str(self.root / 'chosen.git'))
            self.pickup(device, 'add', '--scope', 'personal', '--remote', 'chosen')
        # The laptop reaches the folder with its copies through a link.
        (self.root / 'laptop/state').rename(self.root / 'elsewhere')
        (self.root / 'laptop/state').symlink_to(self.root / 'elsewhere')
        name = self.new('laptop')
        self.say('laptop', name, 'one')
        pack = self.until(lambda: self.packs('phone'), 'the copy')[0]
        self.assertIn('chosen', json.loads((pack / 'manifest.json').read_text())['repo'])
        (self.root / 'laptop/off').touch()
        (self.root / 'chosen.git').rename(self.root / 'away')
        opened = self.pickup('phone', 'open', '--detached', name)
        self.assertRegex(opened, r'git fetch from chosen failed \(exit \d+\)')
        self.sees('phone', re.search(r'session (\S+)', opened)[1], 'READY 1')
        self.git('phone', 'remote', 'set-url', 'chosen', str(self.root / 'demo.git'))
        self.assertIn('the address of its remote chosen changed', self.pickup('phone'))

    def test_a_waiting_copy_is_checked_again_before_it_is_sent(self):
        used = self.root / 'ssh-was-used'
        settings = json.loads((self.root / 'laptop/config/agent-relay/pickup.json').read_text())
        ssh = ['setup', '--name', 'laptop', '--peer', 'phone', '--remote', settings['remote'], '--ssh']
        logged = "sh -c 'touch %s; exec %s \"$@\"' ssh" % (used, settings['ssh'])
        self.pickup('laptop', *ssh, logged)
        self.git('laptop', 'update-index', '--assume-unchanged', 'calc.py')
        (self.root / 'laptop/demo/calc.py').write_text('hidden edit')
        path = self.root / 'laptop/config/agent-relay/pickup.json'
        working = path.read_text()
        for wrong, why in (("ssh 'x", 'cannot read the ssh command'), ('/no/ssh', '/no/ssh is not installed here')):
            self.assertRegex(self.pickup('laptop', *ssh, wrong, code=1), '^pickup: ' + why)
            path.write_text(json.dumps(dict(json.loads(working), ssh=wrong)))  # Such as after ssh was removed.
            self.assertIn('phone is not reachable (cannot ', self.pickup('laptop'))
        name = self.new('laptop')
        self.say('laptop', name, 'one')
        self.until(lambda: 'waiting to be sent: cannot start ssh' in self.pickup('laptop'), 'a note of the failure')
        path.write_text(working)
        (self.root / 'phone/off').touch()
        self.say('laptop', name, 'two')
        self.until(lambda: re.search('waiting to be sent: (?!cannot)', self.pickup('laptop')), 'a failed delivery')
        self.assertRegex(self.pickup('laptop'), r'! changes to these files are not in the pack.*calc\.py')
        with mock.patch.dict(os.environ, self.env['laptop'], clear=True):
            pack = sorted(path for path in pickup.state('outbox').glob('*/*') if path.is_dir())[-1]
            rules, settings_before = pickup.relay.config_path(), pickup.config()
            allowed = rules.read_text()
            for change in (lambda: rules.write_text(allowed.replace('"personal": true', '"personal": false')),
                           lambda: pickup.write(pickup.config_path(), dict(settings_before, peer='other'))):
                asked = []

                def answer(_, limit, args, feed=None):
                    asked.append(args[0])
                    change()  # While the other device is thinking about its answer.
                    return b'', ''
                with mock.patch.object(pickup, 'told', answer):
                    self.assertRegex(pickup.deliver(pack, pack.parent.name), '^held back: ')
                self.assertEqual(asked, ['accept'])
                rules.write_text(allowed)
                pickup.write(pickup.config_path(), settings_before)
        # An ID that is none must not become part of a path.
        for ident in (str(self.root / 'kept'), '../../../../kept'):
            (self.root / 'kept').write_text('as it was')
            self.pickup('laptop', 'send', '--harness', 'claude', '--session', ident, '--folder', '/', '--name', 'x',
                        '--instance', 'x', '--after=', code=1)
            self.assertEqual((self.root / 'kept').read_text(), 'as it was')
        shutil.copytree(pack, pack.parents[1] / 'no-session' / pack.name)
        (self.root / 'phone/off').unlink()
        used.unlink()
        self.relay('laptop', 'deny')
        self.assertIn('is not allowed', self.pickup('laptop', 'sync', code=1))
        self.relay('laptop', 'allow', '--scope', 'personal')
        self.pickup('laptop', *ssh, settings['ssh'])
        held = self.pickup('laptop', 'sync', code=1)
        self.assertIn('meant for another connection', held)
        self.assertNotIn('not the pack', held)
        self.assertFalse(used.exists())
        ident = pickup.relay.PACK.search(held)[0]
        self.assertIn('1 sent', self.pickup('laptop', 'sync', '--rebind', ident))
        (self.root / 'laptop/off').touch()
        self.assertRegex(self.pickup('phone'), r'! changes to these files are not in the pack.*calc\.py')
        self.assertIn('WARNING: changes to these files', self.pickup('phone', 'open', '--detached', 'laptop:' + name))

    def test_a_transfer_that_hangs_is_ended(self):
        # The other side fills the error output, reads nothing, and leaves a process that ignores the first signal.
        script = "head -c 300000 /dev/zero >&2; sh -c 'trap \"\" TERM; echo $$ >%s; sleep 60' & sleep 60"
        noted, began = self.root / 'child', time.monotonic()
        code, _, errors, problem = pickup.supervised(['sh', '-c', script % noted], 2,
                                                     lambda stream: stream.write(b'x' * 10 ** 7))
        self.assertIn('no answer within 2 seconds', problem)
        self.assertLess(time.monotonic() - began, 15)
        self.assertLessEqual(len(errors), 1 << 14)
        self.until(lambda: subprocess.run(['kill', '-0', noted.read_text().strip()], capture_output=True).returncode,
                   'the end of what ssh started')

    def test_a_repeated_old_or_damaged_copy_does_no_harm(self):
        name = self.new('laptop')
        self.say('laptop', name, 'one')
        pack = self.until(lambda: self.packs('phone'), 'the copy')[0]
        source = Path(shutil.copytree(pack, self.root / 'again'))
        os.utime(pack, (time.time() - 10 * 86400,) * 2)
        arrived = pack.stat().st_mtime
        self.receive(source, pack.name)  # The answer to the first delivery was lost.
        self.assertEqual(pack.stat().st_mtime, arrived)
        manifest = json.loads((source / 'manifest.json').read_text())
        (source / 'manifest.json').write_text(json.dumps(dict(manifest, branch='other')))
        self.assertIn('another copy with the ID', self.receive(source, pack.name, code=1))
        for details in ([b'{}', b'{}'], [b'[]'], [b'{"name": "../x"}'], [b' ' * 70000]):
            self.receive(source, pack.name, details, code=1)
        damaged = pack.with_name('20260101-000000-abcd')
        shutil.copytree(pack, damaged)
        (damaged / 'code.bundle').write_text('damaged')
        # The clock of the laptop was set back, so the ID of a newer copy looks older.
        first, newer = json.loads(pickup.beside(pack).read_text())['number'], '20200101-000000-abcd'

        def arrives(ident, code=0, **notes):
            (source / 'manifest.json').write_text(json.dumps(dict(manifest, id=ident)))
            return self.receive(source, ident, [json.dumps(dict(notes, name='from-laptop')).encode()], code=code)
        arrives(newer, number=first + 2, partial=True)
        arrives('20990101-000000-abcd', number=first + 1)  # Had waited there, and was sent later.
        arrives('20990101-000000-abce')  # From an earlier version.
        self.assertIn('has the same number', arrives('20990101-000000-abcf', number=first + 2, code=1))
        arrives('20990101-000000-abcf', number=0, code=1)
        self.assertEqual([path.name for path in self.packs('phone')], [newer, damaged.name])
        with mock.patch.dict(os.environ, self.env['laptop'], clear=True):
            session = manifest['session']
            began = next(row['began'] for row in pickup.live())
            self.assertTrue(0 < int(began) < time.clock_gettime_ns(time.CLOCK_MONOTONIC))  # Not the time of day.
            with mock.patch.object(pickup.time, 'time', lambda: 5):
                self.assertEqual([pickup.next_number(session), pickup.next_number(session)], [first + 1, first + 2])
            (pickup.state('numbers') / (session + '.json')).write_text('"x"')
            with self.assertRaisesRegex(pickup.Problem, 'is damaged'):
                pickup.next_number(session)
        (self.root / 'laptop/off').touch()
        listed = self.pickup('phone')
        self.assertIn('ignored a damaged copy', listed)
        self.assertRegex(listed, r'from-laptop  \[copy.*\n +! it was made in the middle')
        for path in self.packs('phone'):
            os.utime(path, (time.time() - 15 * 86400,) * 2)
        self.assertIn('no sessions', self.pickup('phone'))
        self.assertEqual(list((self.root / 'phone/state/agent-relay/pickup/inbox/laptop').iterdir()), [])

    def test_a_removed_worktree_is_explained_and_can_be_restored(self):
        name = self.new('laptop')
        self.say('laptop', name, 'one')
        pack = self.until(lambda: self.packs('phone'), 'the copy')[0]
        (self.root / 'laptop/off').touch()
        work = self.root / 'phone' / ('demo-relay-' + pack.name)

        def leave():
            subprocess.run(['tmux', 'kill-server'], env=self.env['phone'], check=True)
        def agents():
            return subprocess.run(['tmux', 'list-sessions', '-F', '#{session_name}'], env=self.env['phone'],
                                  capture_output=True, encoding='utf-8').stdout.split()
        self.pickup('phone', 'open', '--detached', name)
        # After /clear the same agent has another conversation.
        subprocess.run(['tmux', 'set-option', '-t', '=%s:' % agents()[0], '@pickup_session', str(uuid.uuid4())],
                       env=self.env['phone'], check=True)
        self.assertNotIn('opened before', self.pickup('phone'))
        self.assertIn(agents()[0], self.pickup('phone', 'open', '--detached', name))
        self.assertEqual(len(agents()), 1)
        leave()
        both = [subprocess.Popen([str(self.root / 'phone/pickup'), 'open', '--detached', name],
                                 stdout=subprocess.DEVNULL) for _ in range(2)]
        self.assertEqual([one.wait(60) for one in both], [0, 0])
        self.assertEqual(len(agents()), 1)
        leave()
        with mock.patch.dict(os.environ, self.env['phone'], clear=True):
            pickup.start('claude', str(work), [])  # By hand, so it is not the agent of the copy.
        self.assertIn('already works in', self.pickup('phone', 'open', '--detached', name, code=1))
        self.assertEqual(len(agents()), 1)
        leave()
        self.relay('phone', 'deny')
        listed = self.pickup('phone')
        self.assertIn('1 received copies not shown', listed)
        self.assertNotIn(name, listed)
        self.pickup('phone', 'open', '--detached', name, code=1)
        with mock.patch.dict(os.environ, self.env['phone'], clear=True):
            copy = {'device': 'laptop', 'name': pack.name, 'harness': 'claude', 'scope': 'personal',
                    'repo': 'file:%s/demo.git' % self.root, 'warnings': []}
            with self.assertRaisesRegex(pickup.Problem, 'no longer allowed here'):  # While the list was shown.
                pickup.open_copy(copy, True)
        self.relay('phone', 'allow', '--scope', 'personal')
        self.git('phone', 'worktree', 'remove', '--force', str(work))
        told = self.pickup('phone', 'open', '--detached', name, code=1)
        for line in re.findall(r'^  (git .*)$', told, re.M):
            subprocess.run(line, shell=True, env=self.env['phone'], check=True, capture_output=True)
        self.sees('phone', re.search(r'session (\S+)', self.pickup('phone', 'open', '--detached', name))[1], 'READY 1')
        leave()
        self.git('phone', 'worktree', 'remove', '--force', str(work))
        self.git('phone', 'branch', '-D', 'relay-' + pack.name)
        self.sees('phone', re.search(r'session (\S+)', self.pickup('phone', 'open', '--detached', name))[1], 'READY 1')
        leave()
        shutil.rmtree(work)
        subprocess.run(['git', 'init', '-q', str(work)], check=True)
        self.assertIn('cannot tell whether', self.pickup('phone', 'open', '--detached', name, code=1))

    def test_an_interrupted_turn_is_copied_and_marked(self):
        for old, line, shown in ((False, 'stop', 'interrupted'), (True, 'hang', 'idle, not confirmed')):
            with self.subTest(shown):
                if old:
                    (self.home / 'old-version').touch()
                name, before = self.new('laptop'), self.packs('phone')
                self.say('laptop', name, line)
                self.until(lambda: [path for path in self.packs('phone') if path not in before], 'the copy')
                self.assertIn('%s  [%s; copied' % (name, shown), self.pickup('laptop'))
        (self.home / 'old-version').unlink()
        for harness in ('claude', 'codex'):  # The next turn begins before the copy of the one before is made.
            name, before = self.new('laptop', harness), self.packs('phone')
            self.say('laptop', name, 'one')
            self.sees('laptop', name, 'IDLE')
            self.say('laptop', name, 'ask')
            self.until(lambda: [path for path in self.packs('phone') if path not in before], 'the copy')
        (self.root / 'laptop/off').touch()
        self.assertEqual(self.pickup('phone').count('! it was made in the middle of a turn'), 4)
        self.assertEqual([pickup.next_state(*args) for args in (
            ('Notification', 'idle_prompt', 'done', True, True),
            ('Notification', 'idle_prompt', 'working', False, True),
            ('Notification', 'idle_prompt', 'working', True, False),
            ('Notification', 'auth_success', 'done', True, True),
            ('Interrupt', '', 'done', True, False), ('PostToolUse', '', 'interrupted', True, False),
            ('StopFailure', '', 'working', True, False), ('UserPromptSubmit', '', 'interrupted', True, False),
            ('Notification', 'idle_prompt', 'needs you', True, True))],
            [None] * 6 + ['stopped by an error', 'working', 'idle, not confirmed'])

    def test_an_agent_starts_with_any_name_options_and_places(self):
        demo = self.root / 'laptop/demo'
        # This name is cut to one that would start with a hyphen. It also has what TOML and tmux treat specially.
        odd = demo.with_name('#S#[x]#{x}' + '-' * 9 + 'y' * 61 + '\U0001f600\x7f')
        self.git('laptop', 'clone', '-q', str(self.root / 'demo.git'), str(odd))
        with mock.patch.dict(os.environ, self.env['laptop'], clear=True), pickup.inside(odd):
            row = pickup.start('claude', str(odd), ['--continue', 'fix this;'])
            pickup.tmux('kill-session', '-t', row['id'])
            self.assertRegex(row['name'], r'^y+--claude$')
            self.assertEqual(row['folder'].replace('\\177', '\x7f'), str(odd))  # Older tmux prints it like that.
            notify = pickup.agent_command('codex', 'n', 'i', str(odd), [])[2]
            with mock.patch.object(pickup, 'SELF', [sys.executable, str(self.root / 'gone.py')]):
                hooks = json.loads(pickup.agent_command('claude', 'n', 'i', str(odd), [])[2])['hooks']
        for event in hooks.values():  # Claude Code would take a failure as an order to stop.
            subprocess.run(event[0]['hooks'][0]['command'], shell=True, check=True, stderr=subprocess.DEVNULL)
        for harness, args, why in (
                ('claude', ['--settings', 'x'], 'no copies'), ('claude', ['-p', '--settings=x'], 'no copies'),
                ('claude', ['--safe-mode'], 'no copies'), ('claude', ['--bare'], 'no copies'),
                ('codex', ['-c', 'notify=[]'], 'no copies'), ('codex', ['-c "notify" = []'], 'no copies'),
                ('codex', ['--config=notify=[]'], 'no copies'), ('codex', ['resume', '-C', '/x'], 'another place'),
                ('codex', ['resume', '--all'], 'another repo'), ('codex', ['-m', 'x', 'fork', 'y'], 'another repo'),
                ('codex', ['agents'], 'another repo'), ('claude', ['--worktree'], 'another place'),
                ('claude', ['--worktree=x'], 'another place'), ('claude', ['-w', 'x'], 'another place'),
                ('claude', ['-wx'], 'another place'), ('claude', ['-pw'], 'another place'),
                ('codex', ['-C/x'], 'another place'), ('codex', ['--cd=/x'], 'another place'),
                ('grok', ['--cwd', '/x'], 'another place'), ('antigravity', ['--project', 'x'], 'another place')):
            with self.subTest(args), self.assertRaisesRegex(pickup.Problem, why):
                pickup.refuse(harness, args)
        for harness, args in (('claude', ['--', '--settings']), ('claude', ['-c', '--setting-sources', 'user']),
                              ('claude', ['-n', 'w', '-rw', 'resume']), ('codex', ['--', 'resume']),
                              ('codex', ['resume the work']), ('codex', ['-c', 'model=x', 'notify=1']),
                              ('codex', ['--color', 'x', '-c', 'x=notify='])):
            pickup.refuse(harness, args)
        self.assertIn('another place', self.pickup('laptop', 'new', 'codex', '-C', '/', code=1))
        self.assertIn('another repository', self.pickup('laptop', 'new', 'codex', 'resume', '--last', code=1))
        self.assertIn('no sessions', self.pickup('laptop'))
        usual, given = 'tmux-%d/default,1,0' % os.getuid(), {'TMUX_TMPDIR': str(self.root)}
        for env, fine in (({}, True), ({'TMUX': '/tmp/' + usual}, True), ({'TMUX': '/a,b/' + usual}, True),
                          (dict(given, TMUX='%s/%s' % (self.root, usual)), True),
                          (dict(given, TMUX='/tmp/' + usual), False), ({'TMUX': '/tmp/mine,1,0'}, False),
                          ({'TMUX': '/tmp/tmux-%d/work,1,0' % os.getuid()}, False)):
            with self.subTest(env), mock.patch.dict(os.environ, env, clear=True):
                self.assertEqual(pickup.own_socket() == '', fine)
        path = self.root / 'laptop/env.json'
        path.write_text(json.dumps(dict(self.env['laptop'], TMUX=str(self.root / 'mine') + ',1,0')))
        self.assertIn('a tmux with a socket of its own', self.pickup('laptop'))
        path.write_text(json.dumps(self.env['laptop']))
        self.assertIn('\U0001f600\\u007f', notify)
        if sys.version_info >= (3, 11):
            import tomllib
            self.assertIn(str(odd), tomllib.loads(notify)['notify'])
        for args, expected in ((['--resume', 'x'], 1), (['-c'], 1), (['--session-id=x'], 1), (['-rx'], 1),
                               (['-pc'], 1), (['--model', 'x'], 0), (['--', '--resume'], 0), (['-p', 'x'], 0)):
            self.assertEqual(pickup.picks_session(args), bool(expected), args)
        name = self.new('laptop', 'claude', '--continue')
        self.say('laptop', name, 'one')
        self.until(lambda: self.packs('phone'), 'a copy without a session ID from pickup.py')
        # The running tmux server has other places than the shell that starts the next agent.
        path = self.root / 'laptop/env.json'
        self.assertNotIn('CODEX_HOME', json.loads(path.read_text()))
        subprocess.run(['tmux', 'set-environment', '-g', 'CODEX_HOME', '/stale'], env=self.env['laptop'], check=True)
        path.write_text(json.dumps(dict(self.env['laptop'], CLAUDE_CONFIG_DIR='/given')))
        name = self.new('laptop')
        self.say('laptop', name, 'places')
        self.sees('laptop', name, 'PLACES /given unset')
        told = self.pickup('laptop', 'setup', '--name', 'laptop', '--peer', 'phone', '--remote', 'x')
        self.assertIn('XDG_STATE_HOME=%s' % self.env['laptop']['XDG_STATE_HOME'], told)

    def test_the_demo_stores_no_login(self):
        logins = dict(GITHUB_TOKEN='sentinel-1', ANTHROPIC_API_KEY='sentinel-2', MY_LOGIN='sentinel-3')
        with mock.patch.dict(os.environ, logins):
            two_devices.up(self.root / 'second', self.home)
        two_devices.down(self.root / 'second')
        files = [path for path in (self.root / 'second').rglob('*') if path.is_file()]
        self.assertTrue(any(path.name == 'env.json' for path in files))
        self.assertEqual([path for path in files if b'sentinel-' in path.read_bytes()], [])
        self.assertEqual({path.stat().st_mode & 0o777 for path in files if path.name == 'env.json'}, {0o600})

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
            done = subprocess.run([str(self.root / 'phone/pickup'), 'receive', '--protocol', pickup.PROTOCOL, '--from',
                                   'laptop'], input=stream.getvalue(), capture_output=True)
            self.assertEqual(done.returncode, 1, entry)
        self.assertEqual(self.packs('phone'), kept)
        self.assertEqual(list(self.root.rglob('.partial-*')), [])


if __name__ == '__main__':
    unittest.main()
