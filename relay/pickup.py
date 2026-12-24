#!/usr/bin/env python3
"""See and continue agent sessions on two devices.

    pickup.py                       list the sessions of both devices, then choose one
    pickup.py new claude [ARGS]     start an agent here, in a session the other device can open
    pickup.py open NAME             open a session: live if its device is on, else from the last copy
    pickup.py setup --name phone --peer laptop --remote "python3 -I -B PATH/pickup.py"
    pickup.py add --scope personal  let the sessions of this repository be copied to the other device
    pickup.py sync                  send copies that could not be sent earlier
    pickup.py sync --rebind ID      send one that was meant for another device or connection

A session has one home. The other device attaches to it through ssh and tmux. After each turn of
Claude Code or Codex a copy goes to the other device. Opening a copy always makes a new session.
Only repositories that both devices allow with the same scope are shown, opened or copied between
them. Standard library only, Python 3.9+.
"""
import argparse
import contextlib
import fcntl
import hashlib
import io
import json
import os
from pathlib import Path
import re
import secrets
import shlex
import shutil
import signal
import subprocess
import sys
import tarfile
import threading
import time
from urllib.parse import quote, unquote
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parent))
import relay  # noqa: E402
from relay import Problem, one_line  # noqa: E402

SELF = [sys.executable, '-I', '-B', str(Path(__file__).resolve())]
RELAY = [sys.executable, '-I', '-B', str(Path(__file__).resolve().parent / 'relay.py')]
PROGRAMS = {'claude': 'claude', 'codex': 'codex', 'antigravity': 'agy', 'grok': 'grok'}
COPIED = ('claude', 'codex')
PROTOCOL = '3'  # Of what two devices say to each other. Both need the same.
NAME = re.compile(r'[A-Za-z0-9][A-Za-z0-9_-]{0,80}')
INSTANCE = re.compile(r'[0-9a-f]{16}')
FIELDS = ('name', 'harness', 'session', 'state', 'folder', 'repo', 'scope', 'instance')
# Where agents, tmux and this script keep their things. None of these is a secret.
PLACES = ('XDG_CONFIG_HOME', 'XDG_STATE_HOME', 'TMUX_TMPDIR', 'CLAUDE_CONFIG_DIR', 'CODEX_HOME')
# Options of an agent that "new" refuses, because without a word they would take something away from this script.
ELSEWHERE = {'codex': r'-C|--cd(=|$)', 'grok': r'--cwd(=|$)', 'antigravity': r'--?project(=|$)'}
NO_HOOKS = {'claude': r'--(settings|safe-mode|bare)(=|$)'}
KEEP = 14 * 86400  # Seconds a received copy is kept.
LARGEST = 2 * 1024 ** 3
DETAILS = 'pickup.json'  # Travels beside a pack: what to show, never where it was meant to go.
DETAILS_LARGEST = 64 * 1024
SETTLE = 2  # Seconds for the agent to finish writing its transcript.
ANSWER = 12  # Seconds for a short question to the other device.
SLOWEST = 64 * 1024  # Bytes per second. A slower transfer is given up, after two minutes at least.
INTERRUPT = (2, 1, 335)  # The first Claude Code with a hook for interrupted turns.
NEEDS_YOU = ('', 'permission_prompt', 'elicitation_dialog', 'elicitation_url_dialog', 'agent_needs_input')
PARTIAL = {'StopFailure': 'stopped by an error', 'Interrupt': 'interrupted', 'idle_prompt': 'idle, not confirmed'}


# --- storage ---------------------------------------------------------------

def state(*parts):
    folder = relay.state_folder().joinpath('pickup', *parts)
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    return folder


def read(path, default):
    try:
        return json.loads(path.read_text(encoding='utf-8'))
    except FileNotFoundError:
        return default
    except (OSError, ValueError, RecursionError) as error:
        raise Problem('cannot read %s: %s' % (path, error))


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    partial = path.with_name('.%s-%s' % (path.name, secrets.token_hex(4)))
    partial.write_text(json.dumps(value, indent=2) + '\n', encoding='utf-8')
    partial.chmod(0o600)
    partial.replace(path)


def config_path():
    return relay.config_path().with_name('pickup.json')


def config():
    return read(config_path(), {})


def log(text):
    with open(state() / 'log', 'a', encoding='utf-8') as stream:
        stream.write('%s %s\n' % (time.strftime('%Y-%m-%d %H:%M:%S'), one_line(text)))


@contextlib.contextmanager
def locked(name):
    with open(state('locks') / name, 'w') as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
        yield


def folders(root):
    return sorted(path for path in root.iterdir() if path.is_dir() and relay.PACK.fullmatch(path.name))


def beside(pack):
    """The notes about a pack. Outside of it, because relay.py accepts no unknown file in a pack."""
    return pack.with_name(pack.name + '.json')


def drop(pack):
    shutil.rmtree(pack)
    with contextlib.suppress(FileNotFoundError):
        beside(pack).unlink()


# --- repositories ----------------------------------------------------------

@contextlib.contextmanager
def inside(folder):
    before = os.getcwd()
    os.chdir(folder)
    try:
        yield
    finally:
        os.chdir(before)


def chosen(folder):
    """(repository, remote) that "add" was told for this checkout. A linked worktree counts as its main one."""
    with inside(folder):
        top, settings = str(relay.main_checkout()), config()
        kept = settings.get('checkouts', {}).get(top)
        repo, remote = relay.this_repo(kept and kept['remote'])
    if kept and repo != kept['repo']:
        raise Problem('the address of its remote %s changed; run "pickup.py add" there again' % one_line(remote))
    # An earlier version noted only the folder, and always used the default remote.
    if not kept and settings.get('clones', {}).get(repo) != top:
        raise Problem('run "pickup.py add --scope ..." there first')
    return repo, remote


def clone_of(repo):
    """(folder, remote) in which copies of this repository are opened."""
    known = config().get('clones', {}).get(repo)
    folder, remote = (known['path'], known['remote']) if isinstance(known, dict) else (known, None)
    if not folder or not Path(folder).is_dir():
        raise Problem('no clone of %s is known here; run "pickup.py add --scope ..." in it' % one_line(repo))
    with inside(folder):
        now, remote = relay.this_repo(remote)
    if now != repo:
        raise Problem('%s is no clone of %s any more; run "pickup.py add --scope ..." in one'
                      % (folder, one_line(repo)))
    return folder, remote


# --- the other device ------------------------------------------------------

def words(command):
    try:
        found = shlex.split(command)
    except ValueError as error:
        raise Problem('cannot read the ssh command %s: %s' % (one_line(command), error))
    if not found:
        raise Problem('the ssh command is empty')
    return found


def ssh(settings, *args, terminal=False):
    if not settings.get('peer'):
        raise Problem('no other device is set up; see pickup.py setup --help')
    options = ['-t'] if terminal else ['-o', 'BatchMode=yes']
    return [*words(settings.get('ssh', 'ssh')), *options, '-o', 'ConnectTimeout=3', settings['peer'],
            '%s %s' % (settings['remote'], shlex.join([args[0], '--protocol', PROTOCOL, *args[1:]]))]


def supervised(command, limit, feed=None):
    """(exit code, output, errors, problem) of a command that may hang at any point. It never outlives the limit."""
    try:
        process = subprocess.Popen(command, stdin=subprocess.PIPE if feed else subprocess.DEVNULL,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
    except OSError as error:
        return 127, b'', '', 'cannot start ssh: %s' % error
    deadline, kept, failed = time.monotonic() + limit, {}, []

    def drain(name, stream, most):
        kept[name] = b''
        for chunk in iter(lambda: stream.read1(65536), b''):
            kept[name] = (kept[name] + chunk)[-most:]

    def write_all():
        try:
            if feed:
                feed(process.stdin)
        except Exception as error:  # Mostly that the other side hung up. Its own message says why.
            failed.append(str(error) or type(error).__name__)
        finally:
            if feed:
                with contextlib.suppress(OSError):
                    process.stdin.close()
    readers = [threading.Thread(target=drain, args=args, daemon=True)
               for args in (('out', process.stdout, 1 << 20), ('err', process.stderr, 1 << 14))]
    writer, late = threading.Thread(target=write_all, daemon=True), True
    for thread in (*readers, writer):
        thread.start()
    try:
        writer.join(max(0, deadline - time.monotonic()))
        with contextlib.suppress(subprocess.TimeoutExpired):
            process.wait(max(0, deadline - time.monotonic()))
            late = writer.is_alive()
    finally:
        if late:
            stop(process)
            writer.join(1)
        for thread in readers:  # A shared connection of ssh can stay in the background and keep these open.
            thread.join(1)
    return (process.returncode, kept.get('out', b''), kept.get('err', b'').decode('utf-8', 'replace').strip(),
            'no answer within %d seconds' % limit if late else failed[0] if failed else '')


def stop(process):
    """End ssh and what it started. It leads a process group of its own."""
    for number in (signal.SIGTERM, signal.SIGKILL):
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(process.pid, number)
        with contextlib.suppress(subprocess.TimeoutExpired):
            process.wait(3)


def told(settings, limit, args, feed=None):
    """(output, '') of a command on the other device, or ('', why it failed)."""
    code, output, errors, problem = supervised(ssh(settings, *args), limit, feed)
    if not code and not problem:
        return output, ''
    if problem.startswith('no answer'):
        return '', problem
    if code == 2:  # It did not know the protocol, the command or an option.
        return '', 'pickup.py there is another version; update both devices'
    return '', (one_line(errors.split('\n')[-1]) or problem or 'exit %d' % code)[:300]


def key(repo, scope):
    """Stands for a permission. A device that does not have the same one learns nothing from it but that."""
    return hashlib.sha256(('%s\0%s' % (scope, repo)).encode('utf-8', 'replace')).hexdigest()


def keys():
    """All that is allowed on this device now."""
    try:
        rules = relay.load()
    except Problem:
        return set()
    return {key(repo, scope) for repo, scope in rules['repos'].items() if rules['scopes'][scope]}


def ask_peer(settings):
    """(sessions, how many more it has that are not allowed here, '') or ([], 0, why not)."""
    try:
        mine = json.dumps(sorted(keys())).encode()
        output, problem = told(settings, ANSWER, ['sessions'], lambda stream: stream.write(mine))
        if problem:
            return [], 0, problem
        answer = json.loads(output)
        if answer['protocol'] != PROTOCOL:
            raise ValueError
        found = [{name: one_line(str(row[name])) for name in FIELDS} for row in answer['sessions']]
        hidden = int(answer['hidden'])
    except Problem as error:
        return [], 0, str(error)
    except (ValueError, KeyError, TypeError, RecursionError):
        return [], 0, 'its answer was not understood; is pickup.py the same version there?'
    return [row for row in found if NAME.fullmatch(row['name']) and INSTANCE.fullmatch(row['instance'])], hidden, ''


def accept(args):
    """Asked before a copy is sent, so that nothing of it leaves its device in vain."""
    if args.key not in keys():
        raise Problem('that repository is not allowed there with the same scope')


def allowed_here(repo, scope):
    try:
        return relay.permitted(repo) == scope
    except Problem:
        return False


def check_allowed(row):
    """The list can have been on the screen for a while."""
    if not allowed_here(row['repo'], row['scope']):
        raise Problem('%s is no longer allowed here as %s' % (one_line(row['repo']), row['scope']))


# --- live sessions ---------------------------------------------------------

def tmux(*args, ok=(0,), cwd=None):
    try:
        done = subprocess.run(['tmux', *args], cwd=cwd, capture_output=True, encoding='utf-8', errors='replace')
    except FileNotFoundError:
        raise Problem('tmux is not installed')
    if done.returncode not in ok:
        raise Problem('tmux %s failed: %s' % (args[0], done.stderr.strip()))
    return done


def live():
    labels = ('harness', 'session', 'state', 'instance', 'repo', 'time')
    done = tmux('list-sessions', '-F', '|'.join(['#{session_id}', '#{session_name}', *(
        '#{@pickup_%s}' % name for name in labels), '#{session_path}']), ok=(0, 1))
    if done.returncode and 'no server' not in done.stderr and 'error connecting' not in done.stderr:
        raise Problem('tmux list-sessions failed: %s' % done.stderr.strip())
    count = len(labels) + 2
    rows = [dict(zip(('id', 'name', *labels, 'folder'), line.split('|', count)))
            for line in done.stdout.split('\n') if line.count('|') >= count]
    return [dict(row, repo=unquote(row['repo'])) for row in rows if row['harness']]


def options(target, **values):
    """Arguments for tmux that label a session."""
    found = []
    for key, value in values.items():
        value = quote(value, safe='/:@~ ,') if key == 'repo' else value
        found += [';', 'set-option', '-t', target, '@pickup_' + key, value]
    return found


def label(target, **values):
    tmux(*options(target, **values)[1:], ok=(0, 1))


def shared(row):
    """(scope, '') if the other device may see and open this session, else ('', why not)."""
    try:
        if not INSTANCE.fullmatch(row['instance']):
            raise Problem('started by an earlier version')
        repo = chosen(row['folder'])[0]
        if row['repo'] and row['repo'] != repo:
            raise Problem('its repository is another one than when it started')
        scope = relay.permitted(repo)
        if not row['repo']:
            label(row['id'] + ':', repo=repo)
            row['repo'] = repo
        return scope, ''
    except (Problem, OSError) as error:
        return '', one_line(str(error))


def sessions(args):
    """Asked for by the other device. It is told only of repositories that it allows too, else just how many."""
    try:
        theirs = set(json.load(sys.stdin))
    except (ValueError, TypeError, RecursionError):
        theirs = set()
    rows = [dict(row, scope=shared(row)[0]) for row in live()]
    rows = [row for row in rows if row['scope']]
    found = [{name: row[name] for name in FIELDS} for row in rows if key(row['repo'], row['scope']) in theirs]
    print(json.dumps({'protocol': PROTOCOL, 'sessions': found, 'hidden': len(rows) - len(found)}))


def tells_interrupts():
    """Whether this Claude Code has a hook for interrupted turns. Unknown counts as no."""
    try:
        done = subprocess.run(['claude', '--version'], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL, timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        return False
    version = re.match(rb'(\d+)\.(\d+)\.(\d+)\b', done.stdout)
    return not done.returncode and bool(version) and tuple(map(int, version.groups())) >= INTERRUPT


def agent_command(harness, name, instance, top, args):
    """The agent, told for this run only to call "hook". No settings file of the user is changed."""
    hook = [*SELF, 'hook', '--harness', harness, '--name', name, '--instance', instance, '--folder', top]
    if harness == 'claude':
        events = ['UserPromptSubmit', 'Notification', 'PostToolUse', 'Stop']
        if tells_interrupts():
            events += ['StopFailure', 'Interrupt']
        else:
            hook.append('--idle-ends-turn')
        hooks = {event: [{'hooks': [{'type': 'command', 'timeout': 10,
                                     # A failure, as when this file is gone, would block the agent.
                                     'command': shlex.join([*hook, '--on', event]) + ' || true'}]}]
                 for event in events}
        return ['claude', '--settings', json.dumps({'hooks': hooks}), *args]
    if harness == 'codex':
        # TOML knows no surrogate escapes, and does not allow a plain DEL.
        notify = json.dumps([*hook, '--on', 'Stop', '--event'], ensure_ascii=False).replace('\x7f', '\\u007f')
        # Else "resume" offers the folder in which the session was before.
        return ['codex', '-c', 'notify=' + notify, '-C', top, *args]
    return [PROGRAMS[harness], *args]


def surroundings():
    """A running tmux server has the environment of whoever started it. Give the agent the one of this shell."""
    names = ('HOME', 'PATH', *PLACES)
    return [shutil.which('env') or '/usr/bin/env',
            *(word for name in names if name not in os.environ for word in ('-u', name)),
            *('%s=%s' % (name, os.environ[name]) for name in names if name in os.environ)]


def start(harness, top, args, session=''):
    """The row of the new session."""
    if not shutil.which(PROGRAMS[harness]):
        raise Problem('%s is not installed here' % PROGRAMS[harness])
    base = re.sub(r'[^A-Za-z0-9_-]+', '-', '%s-%s' % (Path(top).name, harness))[-70:].strip('-_')
    instance = secrets.token_hex(8)
    try:
        repo = chosen(top)[0]
    except Problem:
        repo = ''  # Stays on this device until "add" is run.
    with locked('names'):
        used, name, number = {row['name'] for row in live()}, base, 2
        while name in used or not tmux('has-session', '-t', '=' + name, ok=(0, 1)).returncode:
            name, number = '%s-%d' % (base, number), number + 1
        if not NAME.fullmatch(name):
            raise Problem('cannot make a session name from %s' % top)
        command = [*surroundings(), *agent_command(harness, name, instance, top, args)]
        # tmux takes a last ";" of any argument as the end of its own command.
        command = [word[:-1] + '\\;' if word.endswith(';') else word for word in command]
        target = '=%s:' % name
        # It starts where tmux is called. The option -c would expand a "#" in the path.
        tmux('new-session', '-d', '-s', name, '-x', '100', '-y', '40', '--', *command,
             *options(target, harness=harness, session=session, state='started', instance=instance, repo=repo,
                      time='0'),
             ';', 'set-option', '-t', target, 'window-size', 'latest', ok=(0, 1), cwd=top)
    for row in live():
        if row['instance'] == instance:
            return row
    raise Problem('%s ended at once; run it without pickup.py to see why' % PROGRAMS[harness])


def attach(ident):
    sys.stdout.flush()
    if os.environ.get('TMUX'):
        os.execvp('tmux', ['tmux', 'switch-client', '-t', ident])
    os.execvp('tmux', ['tmux', 'attach-session', '-t', ident])


# --- sending copies --------------------------------------------------------

def binding(settings):
    """A copy waits for one device and one way to reach it. After "setup" with others it is not sent by itself."""
    way = json.dumps([settings.get(key, '') for key in ('peer', 'ssh', 'remote')])
    return {'peer': settings.get('peer', ''), 'way': hashlib.sha256(way.encode()).hexdigest()}


def moved_on(args):
    """Whether the next turn has begun. Files are packed after the transcript, so only a look afterwards tells."""
    if args.harness != 'codex':
        times = [int(row['time'] or 0) for row in live() if row['instance'] == args.instance]
        return bool(args.after) and any(time > int(args.after) for time in times)
    turn = ''  # Codex reports only the end of a turn, but its transcript has the start too.
    with open(relay.session_files('codex', args.session)[0][-1][1], encoding='utf-8', errors='replace') as lines:
        for line in lines:
            if '"task_started"' in line:
                with contextlib.suppress(ValueError, KeyError, TypeError, AttributeError, RecursionError):
                    event = json.loads(line)['payload']
                    turn = event.get('turn_id') if event.get('type') == 'task_started' else turn
    return bool(args.after and turn) and turn != args.after


def send(args):
    """Pack one session and send it. Only the newest request for a session does the work."""
    settings, request, session = config(), secrets.token_hex(8), args.session
    if not settings.get('peer'):
        return
    result, wanted = state('sent') / (session + '.json'), state('wanted') / session
    wanted.write_text(request)
    time.sleep(SETTLE)
    with locked(session):
        if wanted.read_text() != request:
            return
        outbox = state('outbox', session)
        try:
            _, remote = chosen(args.folder)
            done = subprocess.run([*RELAY, 'pack', '--harness', args.harness, '--session', session, '--to', str(outbox),
                                   '--remote', remote], cwd=args.folder, stdin=subprocess.DEVNULL, capture_output=True,
                                  encoding='utf-8')
            if done.returncode:
                raise Problem(done.stderr.strip())
            partial = args.partial or moved_on(args) or wanted.read_text() != request
        except (Problem, OSError) as error:  # Earlier copies stay as they are.
            write(result, {'time': time.time(), 'problem': one_line(str(error))[:300], 'warnings': []})
            log('not packed %s: %s' % (session, error))
            return
        *lines, last = done.stdout.rstrip('\n').split('\n')
        newest = outbox / Path(last).name  # relay.py resolves links in the path.
        # Only that note is routine: the other device fetches those commits.
        warnings = [one_line(re.sub(r'^[A-Z]+: ', '', line))[:500] for line in lines
                    if line.startswith(('WARNING: ', 'NOTE: ')) and not line.startswith('NOTE: commits already known')]
        bound = binding(settings)
        write(beside(newest), {'binding': bound, 'name': args.name, 'warnings': warnings[:20], 'partial': partial})
        for old in folders(outbox):
            if old != newest and notes(old).get('binding') == bound:
                drop(old)
        deliver(newest, session)


def notes(pack):
    try:
        found = read(beside(pack), {})
    except Problem:
        found = {}
    return found if isinstance(found, dict) else {}


def details(value):
    """What is shown about a copy. It comes from the other device, so nothing else is taken over."""
    try:
        name, warnings, partial = value.get('name', ''), value.get('warnings', []), value.get('partial', False)
        if (isinstance(name, str) and (not name or NAME.fullmatch(name)) and isinstance(partial, bool)
                and isinstance(warnings, list) and len(warnings) <= 20
                and all(isinstance(text, str) and len(text) <= 500 for text in warnings)):
            return {'name': name, 'warnings': [one_line(text) for text in warnings], 'partial': partial}
    except AttributeError:
        pass
    raise Problem('the notes about the copy are not as expected')


def why_held(settings, pack, session):
    """Checked again right before every transfer, because a copy can have waited for days."""
    bound = notes(pack).get('binding')
    if bound != binding(settings):
        meant = one_line(str(bound.get('peer', ''))) if isinstance(bound, dict) else ''
        return ('it was meant for %s' % (meant if meant and meant != settings.get('peer') else 'another connection')
                if meant else 'it is not known for which device it was meant')
    try:
        manifest, _ = relay.read_pack(pack)
        if manifest['id'] != pack.name or manifest['session'] != session:
            return 'it is not the pack its name says'
        if relay.permitted(manifest['repo']) != manifest['scope']:
            return '%s has another scope now' % one_line(manifest['repo'])
    except (Problem, OSError) as error:
        return one_line(str(error))
    return ''


def deliver(pack, session):
    """'' if the other device has the copy now, else why it still waits here."""
    settings, about = config(), notes(pack)
    warnings = [text for text in about.get('warnings', []) if isinstance(text, str)]
    held = why_held(settings, pack, session)
    problem = 'held back: ' + held if held else ''
    if not held:
        manifest = read(pack / 'manifest.json', {})
        _, refused = told(settings, ANSWER, ['accept', '--key', key(manifest['repo'], manifest['scope'])])
        problem = refused and 'waiting to be sent: ' + refused
    if not problem:
        shown = json.dumps(details(about)).encode()
        files = [path for path in sorted(pack.rglob('*')) if path.is_file()]

        def feed(stream):
            with tarfile.open(fileobj=stream, mode='w|') as archive:
                item = tarfile.TarInfo(DETAILS)
                item.size = len(shown)
                archive.addfile(item, io.BytesIO(shown))
                for path in files:
                    archive.add(str(path), '%s/%s' % (pack.name, path.relative_to(pack).as_posix()), recursive=False)
        _, failed = told(settings, 120 + sum(path.stat().st_size for path in files) // SLOWEST,
                         ['receive', '--from', settings['name']], feed)
        problem = failed and 'waiting to be sent: ' + failed
    write(state('sent') / (session + '.json'), {'time': time.time(), 'problem': problem, 'warnings': warnings})
    log('%s %s as %s%s' % ('not sent' if problem else 'sent', session, pack.name, problem and ': ' + problem))
    if not problem:
        drop(pack)
    return problem


# --- receiving and opening copies ------------------------------------------

def tidy():
    """(readable copies, problems). Removes what is too old or replaced. The caller holds the lock "inbox".

    It never touches a worktree or a session of an agent, and one bad copy does not stop the others."""
    found, problems, opened, now = [], [], read(state() / 'opened.json', {}), time.time()
    for device in sorted(path for path in state('inbox').iterdir() if path.is_dir()):
        readable = []
        for pack in folders(device):
            try:
                if now - pack.stat().st_mtime > KEEP:  # Set when it arrived.
                    drop(pack)
                    continue
                manifest, saved = relay.read_pack(pack)
                readable.append((pack, manifest, saved))
            except (Problem, OSError) as error:
                problems.append('ignored a damaged copy: %s' % error)
        newest = {manifest['session']: pack for pack, manifest, _ in readable}
        for pack, manifest, saved in readable:
            try:
                if pack != newest[manifest['session']] and pack.name not in opened:
                    drop(pack)
                else:
                    found.append((pack, manifest, saved))
            except OSError as error:
                problems.append('could not remove an old copy: %s' % error)
        for path in device.iterdir():
            try:
                if path.name.startswith('.partial-') and now - path.stat().st_mtime > 86400:
                    shutil.rmtree(path)
                elif path.suffix == '.json' and not path.with_suffix('').exists():
                    path.unlink()
            except OSError as error:
                problems.append('could not remove %s: %s' % (path, error))
    return found, problems


def receive(args):
    """Take one pack from standard input. Nothing in it is trusted, and it shows up only when complete."""
    if not NAME.fullmatch(args.sender):
        raise Problem('not a device name: %s' % one_line(args.sender))
    inbox = state('inbox', args.sender)
    partial = inbox / ('.partial-' + secrets.token_hex(8))
    partial.mkdir(mode=0o700)
    try:
        ident, size, about = None, 0, None
        with tarfile.open(fileobj=sys.stdin.buffer, mode='r|') as stream:
            for item in stream:
                if item.name == DETAILS and item.isreg() and about is None and item.size <= DETAILS_LARGEST:
                    about = details(json.loads(stream.extractfile(item).read()))
                    continue
                first, _, rest = item.name.partition('/')
                size += item.size
                if (not item.isreg() or not relay.PACK.fullmatch(first) or first != (ident or first) or not rest
                        or os.path.normpath(rest) != rest or rest.startswith(('/', '..')) or size > LARGEST):
                    raise Problem('refused an entry of the pack: %s' % one_line(item.name))
                ident = first
                target = partial / rest
                target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                with open(target, 'xb', opener=lambda name, flags: os.open(name, flags, 0o600)) as output:
                    shutil.copyfileobj(stream.extractfile(item), output)
        while sys.stdin.buffer.read(65536):  # Else the sender could fail on the padding after the last file.
            pass
        if not ident:
            raise Problem('nothing arrived')
        manifest, _ = relay.read_pack(partial)
        if manifest['id'] != ident:
            raise Problem('the pack has another name than its manifest says')
        if relay.permitted(manifest['repo']) != manifest['scope']:
            raise Problem('%s has another scope on this device' % one_line(manifest['repo']))
        with locked('inbox'):
            target = inbox / ident
            if target.exists():
                # The answer to the first delivery can get lost. The files are compared through their digests.
                if relay.read_pack(target)[0] != manifest:
                    raise Problem('another copy with the ID %s is already here' % ident)
                return
            write(beside(target), about or {})
            try:
                partial.rename(target)
            except OSError:
                beside(target).unlink()
                raise
            try:
                for problem in tidy()[1]:
                    log(problem)
            except (Problem, OSError) as error:  # The new copy is complete, whatever happens to old ones.
                log('could not tidy up: %s' % error)
    except (tarfile.TarError, EOFError, OSError, ValueError, RecursionError) as error:
        raise Problem('the pack did not arrive complete: %s' % error)
    finally:
        shutil.rmtree(partial, ignore_errors=True)


def copies():
    with locked('inbox'):
        readable, problems = tidy()
    for problem in problems:
        print(one_line(problem), file=sys.stderr)
    opened, found, hidden = read(state() / 'opened.json', {}), [], 0
    for pack, manifest, saved in reversed(readable):
        if not allowed_here(manifest['repo'], manifest['scope']):
            hidden += 1
            continue
        try:
            about = details(notes(pack))
        except Problem:
            about = details({})
        age = time.time() - saved.replace(tzinfo=relay.datetime.timezone.utc).timestamp()
        warnings = (['it was made in the middle of a turn'] if about['partial'] else []) + about['warnings']
        found.append({'kind': 'copy', 'name': pack.name, 'pack': pack, 'device': pack.parent.name,
                      'source': about['name'], 'harness': manifest['harness'], 'repo': manifest['repo'],
                      'scope': manifest['scope'], 'session': manifest['session'], 'opened': opened.get(pack.name),
                      'warnings': warnings, 'folder': manifest['repo'],
                      'state': '%s, %s old' % ('opened before' if pack.name in opened else 'copy', ago(age))})
    if hidden:
        print('%d received copies not shown: their repository is not allowed here any more' % hidden, file=sys.stderr)
    return found


def unpacked_before(copy):
    """The worktree made from this copy earlier, or None if it is gone."""
    known = copy['opened']
    if not known or not Path(known['folder']).is_dir():
        return None
    try:
        repo = chosen(known['folder'])[0]
    except (Problem, OSError) as error:
        raise Problem('cannot tell whether %s still belongs to this copy: %s' % (known['folder'], error))
    if repo != copy['repo']:
        raise Problem('%s belongs to another repository now, so the copy is not continued there' % known['folder'])
    return known


def unpack(copy):
    clone, remote = clone_of(copy['repo'])
    try:
        code = subprocess.run(['git', 'fetch', '--quiet', remote], cwd=clone, stdin=subprocess.DEVNULL,
                              capture_output=True, timeout=60).returncode
        problem = 'exit %d' % code if code else ''
    except subprocess.TimeoutExpired:
        problem = 'no answer'
    if problem:  # Not Git's own message: it can have a login in an address.
        print('WARNING: git fetch from %s failed (%s), so newer commits there are missing. To see why, run it in %s'
              % (one_line(remote), problem, clone), file=sys.stderr)
    with locked('inbox'):  # So that it is not replaced or removed meanwhile.
        done = subprocess.run([*RELAY, 'unpack', str(copy['pack']), '--remote', remote], cwd=clone, capture_output=True,
                              encoding='utf-8')
    if done.returncode:
        text = done.stderr.strip().replace('relay: ', '', 1)
        if copy['opened']:
            place, name = shlex.quote(copy['opened']['folder']), 'relay-' + copy['name']
            text = ('the worktree of this copy was removed, but not all of it: %s\nTo continue with what was '
                    'committed there:\n  git -C %s worktree prune\n  git -C %s worktree add %s %s\nand open the copy '
                    'again. To start again from the copy, first remove what is left yourself.'
                    % (text, shlex.quote(clone), shlex.quote(clone), place, name))
        raise Problem(text)
    print(done.stdout.split('Continue with:')[0].strip())
    words = shlex.split(done.stdout.rstrip('\n').split('\n')[-1])
    known = {'folder': words[1] if copy['harness'] == 'claude' else words[3], 'session': words[-1]}
    with locked('opened'):
        write(state() / 'opened.json', dict(read(state() / 'opened.json', {}), **{copy['name']: known}))
    return known


def open_copy(copy, detached):
    """Unpack into a new worktree and continue there. The original stays valid on its own device."""
    known = unpacked_before(copy)
    if not known:
        for text in copy['warnings']:
            print('WARNING: ' + text)
        known = unpack(copy)
        if copy['warnings'] and not detached and sys.stdin.isatty() and sys.stdout.isatty():
            input('This copy is not complete, see above. Press Enter to continue. ')
    check_allowed(copy)
    for row in live():
        if row['session'] == known['session']:
            return row
    return start(copy['harness'], known['folder'],
                 ['--resume' if copy['harness'] == 'claude' else 'resume', known['session']], known['session'])


# --- commands --------------------------------------------------------------

def ago(seconds):
    minutes = max(0, int(seconds // 60))
    return '%d min' % minutes if minutes < 120 else '%d h' % (minutes // 60) if minutes < 2880 \
        else '%d days' % (minutes // 1440)


def overview():
    """(choices, hidden copies, remarks). A copy is hidden while its original can be opened."""
    settings, remarks = config(), []
    rows = [dict(row, kind='here', device=settings.get('name', 'here')) for row in live()]
    for row in rows:
        row['private'] = shared(row)[1]
    if settings.get('peer'):
        theirs, more, problem = ask_peer(settings)
        if problem:
            remarks.append('%s is not reachable (%s)' % (settings['peer'], problem))
        fits = [row for row in theirs if allowed_here(row['repo'], row['scope'])]
        more += len(theirs) - len(fits)
        if more:
            remarks.append('%d session(s) of %s not shown: their repository is not allowed here with the same scope'
                           % (more, settings['peer']))
        rows += [dict(row, kind='there', device=settings['peer']) for row in fits]
    running, hidden = {row['session'] for row in rows}, []
    for copy in copies():
        reachable = copy['session'] in running or (copy['opened'] or {}).get('session') in running
        (hidden if reachable else rows).append(copy)
    return rows, hidden, remarks


def title(row, rows):
    """A copy goes by the name its session had, plus its ID if that is not enough to tell it apart."""
    if row['kind'] != 'copy':
        return row['name']
    if row['source'] and [(other['device'], other.get('source') or other['name']) for other in rows].count(
            (row['device'], row['source'])) == 1:
        return row['source']
    return '%s %s' % (row['source'] or '%s %s' % (re.sub(r'\.git$', '', Path(row['repo']).name), row['harness']),
                      row['name'])


def show(rows, remarks):
    for number, row in enumerate(rows, 1):
        note, warnings = '', row.get('warnings', [])
        if row['kind'] == 'here':
            sent = read(state('sent') / (row['session'] + '.json'), None) if row['session'] else None
            if row['private']:
                note = '; only on this device: ' + row['private']
            elif sent:
                note = '; ' + (sent['problem'] or 'copied %s ago' % ago(time.time() - sent['time']))
            warnings = sent.get('warnings', []) if sent else []
        print('%2d  %s: %s  [%s%s]' % (number, *map(one_line, (row['device'], title(row, rows), row['state'])), note))
        for text in warnings:
            print('      ! ' + one_line(text))
    for remark in remarks:
        print(remark)
    if not rows:
        print('no sessions; start one with: pickup.py new claude')


def choose(args):
    rows, _, remarks = overview()
    show(rows, remarks)
    if rows and sys.stdin.isatty() and sys.stdout.isatty():
        answer = input('Open which number? ').strip()
        if answer:
            if not answer.isdigit() or not 0 < int(answer) <= len(rows):
                raise Problem('not a number from the list: %s' % one_line(answer))
            go(rows[int(answer) - 1], False)


def go(row, detached):
    if row['kind'] != 'here':
        check_allowed(row)
    if row['kind'] == 'there':
        if detached:
            raise Problem('a session on the other device can only be attached')
        sys.stdout.flush()
        command = ssh(config(), 'attach', '--repo', row['repo'], '--scope', row['scope'], '--instance', row['instance'],
                      terminal=True)
        os.execvp(command[0], command)
    if row['kind'] == 'copy':
        row = open_copy(row, detached)
    print('session ' + row['name'])
    if not detached:
        attach(row['id'])


def attach_shared(args):
    """Asked for by the other device. A name is not enough: it could be another session by now."""
    for row in live():
        if INSTANCE.fullmatch(args.instance) and row['instance'] == args.instance:
            scope, why = shared(row)
            if why or (row['repo'], scope) != (args.repo, args.scope):
                raise Problem('that session may not be opened from another device: '
                              + (why or 'other repository or scope'))
            attach(row['id'])
    raise Problem('that session has ended')


def open_named(args):
    rows, hidden, remarks = overview()

    def named(row):
        names = [row['name'], *([row['source']] if row.get('source') else [])]
        return args.name in names or args.name in ['%s:%s' % (row['device'], name) for name in names]
    found = [row for row in rows if row['kind'] != 'copy' and named(row)] or [
        row for row in [*rows, *hidden] if row['kind'] == 'copy' and named(row)]
    if len(found) != 1:
        show(rows, remarks)
        which = ''.join('\n  %s:%s' % (row['device'], row['name']) for row in found)
        raise Problem('%s session named %s%s' % ('more than one' if found else 'no', one_line(args.name), which))
    go(found[0], args.detached)


def picks_session(args):
    """Whether Claude Code is told which session to use. If in doubt yes: the hooks report the ID anyway."""
    args = args[:args.index('--')] if '--' in args else args
    return any(re.match(r'--(resume|continue|session-id|from-pr|fork-session)(=|$)|-[A-Za-z]*[cr]', word)
               for word in args)


def refuse(harness, args):
    args = args[:args.index('--')] if '--' in args else args
    for word, following in zip(args, [*args[1:], '']):
        if harness in ELSEWHERE and re.match(ELSEWHERE[harness], word):
            raise Problem('%s would make %s work in another place than the one that is shared; run "pickup.py new" '
                          'there instead' % (one_line(word), harness))
        setting = re.fullmatch(r'(?s)(?:--config(?:=(.*))?|-c=?(.*))', word) if harness == 'codex' else None
        value = setting and (setting[1] or setting[2] or following)
        if (harness in NO_HOOKS and re.match(NO_HOOKS[harness], word)
                or value and re.match(r'\s*["\']?notify["\']?\s*=', value)):
            raise Problem('with %s no copies would be made, because it turns off what tells pickup.py about each turn; '
                          'use the settings file of %s instead, or run it without pickup.py'
                          % ('notify' if value else one_line(word), harness))


def new(args):
    refuse(args.harness, args.args)
    top = relay.git('rev-parse', '--show-toplevel').rstrip('\n')
    session, extra = '', args.args
    if args.harness == 'claude' and not picks_session(extra):
        session = str(uuid.uuid4())
        extra = ['--session-id', session, *extra]
    row = start(args.harness, top, extra, session)
    print('session ' + row['name'])
    private = shared(row)[1]
    if private:
        print('Only on this device: ' + private)
    elif args.harness not in COPIED:
        print('The other device can attach to it, but no copy is made for %s.' % args.harness)
    if not args.detached:
        attach(row['id'])


def next_state(event, kind, before, same, idle_ends_turn):
    """The new state of a session, or None if the event changes nothing."""
    if event == 'Notification':
        if kind == 'idle_prompt':  # Without a hook for interrupts, this is the only sign of one.
            return PARTIAL[kind] if idle_ends_turn and before in ('working', 'needs you') and same else None
        return 'needs you' if kind in NEEDS_YOU else None
    if event in PARTIAL:
        return None if before == 'done' else PARTIAL[event]
    if event == 'PostToolUse' and before in PARTIAL.values():
        return None  # Of a tool that ended after the turn did.
    return 'done' if event == 'Stop' else 'working'


def saved_session(harness, session):
    folder = next(path for name, path, _ in relay.stores() if name == harness)
    return next(folder.rglob('*%s.jsonl' % session), None)


def hook(args):
    """Called by the agent. Must be fast, silent and never fail, so the agent is not disturbed."""
    began = time.time_ns()
    try:
        event = json.loads(args.event if args.event else sys.stdin.read())
        session = str(event.get('session_id') or event.get('thread-id') or '')
        if not relay.UUID.fullmatch(session):
            raise Problem('the agent sent no session ID')
        if args.harness == 'codex' and not saved_session(args.harness, session):
            return  # Codex also reports the turns of internal helpers, which have no session.
        with locked('hook-' + args.name):
            # Without a row the agent has just ended. Its last turn is copied all the same.
            row = next((row for row in live() if row['instance'] == args.instance), {})
            after = next_state(args.on, str(event.get('notification_type') or ''), row.get('state', ''),
                               row.get('session') == session, args.idle_ends_turn)
            if not after or began < int(row.get('time') or 0):  # A later event was faster.
                return
            if row:
                label(row['id'] + ':', session=session, state=after, time=str(began))
        if after == 'done' or after in PARTIAL.values():
            turn = str(event.get('turn-id') or '') if args.harness == 'codex' else str(began)
            subprocess.Popen([*SELF, 'send', '--harness', args.harness, '--session', session, '--folder', args.folder,
                              '--name', args.name, '--instance', args.instance, '--after=' + turn,
                              *([] if after == 'done' else ['--partial'])],
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             start_new_session=True)
    except Exception as error:
        log('hook %s: %s: %s' % (args.harness, type(error).__name__, error))


def send_one(args):
    try:
        send(args)
    except Exception as error:
        log('send %s: %s: %s' % (args.session, type(error).__name__, error))
        raise


def sync(args):
    waiting = [(folder.name, pack) for folder in sorted(state('outbox').iterdir()) for pack in folders(folder)]
    if args.rebind:
        waiting = [(session, pack) for session, pack in waiting if pack.name == args.rebind]
        if len(waiting) != 1:
            raise Problem('no copy with the ID %s is waiting' % one_line(args.rebind))
    sent, problems = 0, []
    for session, pack in waiting:
        with locked(session):
            if not pack.is_dir():
                continue
            if args.rebind:
                write(beside(pack), dict(notes(pack), binding=binding(config())))
            problem = deliver(pack, session)
        if problem:
            problems.append('%s: %s' % (pack.name, problem))
        else:
            sent += 1
    print('%d sent, %d still waiting' % (sent, len(problems)))
    if problems:
        raise Problem('\n  '.join(['some copies were not sent:', *problems])
                      + '\nTo send one that was meant for another device or connection: pickup.py sync --rebind ID')


def setup(args):
    for name in (args.name, args.peer):
        if not NAME.fullmatch(name):
            raise Problem('not a device name: %s' % one_line(name))
    if not shutil.which(words(args.ssh)[0]):
        raise Problem('%s is not installed here' % one_line(words(args.ssh)[0]))
    write(config_path(), dict(config(), name=args.name, peer=args.peer, remote=args.remote, ssh=args.ssh))
    print('%s now looks for sessions on %s' % (args.name, args.peer))
    # ssh starts this script without the profile of a login shell, so its places have to be in the command.
    places = ['%s=%s' % (name, os.environ[name]) for name in PLACES if os.environ.get(name)]
    here = shlex.join([*(['env', *places] if places else []), *SELF])
    print('On %s, set it up like this, with the path of its own pickup.py first:\n  python3 -I -B PATH/pickup.py %s'
          % (args.peer, shlex.join(['setup', '--name', args.peer, '--peer', args.name, '--remote', here])))


def add(args):
    done = subprocess.run([*RELAY, 'allow', '--scope', args.scope, *(['--remote', args.remote] if args.remote else [])])
    if done.returncode:
        raise Problem('nothing was changed')
    (repo, remote), top, settings = relay.this_repo(args.remote), str(relay.main_checkout()), config()
    write(config_path(), dict(
        settings, clones=dict(settings.get('clones', {}), **{repo: {'path': top, 'remote': remote}}),
        checkouts=dict(settings.get('checkouts', {}), **{top: {'repo': repo, 'remote': remote}})))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.set_defaults(run=choose)
    commands = parser.add_subparsers(dest='command', metavar='COMMAND')

    def command(name, run, *options, text=None):
        sub = commands.add_parser(name, **({'help': text} if text else {}))
        for flags, more in options:
            sub.add_argument(*flags, **more)
        sub.set_defaults(run=run)

    def need(*names):
        return [([name], dict(required=True)) for name in names]
    detached = (['--detached'], dict(action='store_true', help='do not attach'))
    command('new', new, detached, (['harness'], dict(choices=sorted(PROGRAMS))),
            (['args'], dict(nargs=argparse.REMAINDER)), text='start an agent in this repository')
    command('open', open_named, detached, (['name'], {}), text='open a session by name')
    command('setup', setup, *need('--name', '--peer', '--remote'), (['--ssh'], dict(default='ssh')),
            text='name this device and the other one')
    command('add', add, (['--scope'], dict(required=True, choices=relay.SCOPES)), (['--remote'], {}),
            text='let sessions of this repository be used from the other device')
    command('sync', sync, (['--rebind'], dict(metavar='ID', help='send only this copy, whatever it was meant for')),
            text='send waiting copies now')
    # Used by the other device and by the agents. An earlier version does not know --protocol, so it is refused.
    protocol = (['--protocol'], dict(required=True, choices=[PROTOCOL]))
    command('sessions', sessions, protocol)
    command('accept', accept, protocol, *need('--key'))
    command('attach', attach_shared, protocol, *need('--repo', '--scope', '--instance'))
    command('receive', receive, protocol, (['--from'], dict(required=True, dest='sender')))
    command('hook', hook, *need('--harness', '--name', '--instance', '--folder', '--on'), (['--event'], {}),
            (['--idle-ends-turn'], dict(action='store_true')))
    command('send', send_one, *need('--harness', '--session', '--folder', '--name', '--instance', '--after'),
            (['--partial'], dict(action='store_true')))
    args = parser.parse_args(argv)
    # Without a login shell, as over ssh, macOS does not look where Homebrew installs tmux.
    os.environ['PATH'] = os.pathsep.join([os.environ.get('PATH', os.defpath), '/opt/homebrew/bin', '/usr/local/bin'])
    for stream in (sys.stdout, sys.stderr):
        if isinstance(stream, io.TextIOWrapper):
            stream.reconfigure(encoding='utf-8', errors='backslashreplace')
    try:
        args.run(args)
    except (Problem, OSError) as error:
        print('pickup: ' + '\n'.join(map(relay.visible, str(error).split('\n'))), file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
