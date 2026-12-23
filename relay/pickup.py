#!/usr/bin/env python3
"""See and continue agent sessions on two devices.

    pickup.py                       list the sessions of both devices, then choose one
    pickup.py new claude [ARGS]     start an agent here, in a session the other device can open
    pickup.py open NAME             open a session: live if its device is on, else from the last copy
    pickup.py setup --name phone --peer laptop --remote "python3 -I -B PATH/pickup.py"
    pickup.py add --scope personal  let the sessions of this repository be copied to the other device
    pickup.py sync                  send copies that could not be sent earlier

A session has one home. The other device attaches to it through ssh and tmux. After each turn of
Claude Code or Codex a copy goes to the other device. Opening a copy always makes a new session.
relay.py decides what may be copied. Standard library only, Python 3.9+.
"""
import argparse
import contextlib
import fcntl
import io
import json
import os
from pathlib import Path
import re
import secrets
import shlex
import shutil
import subprocess
import sys
import tarfile
import time
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parent))
import relay  # noqa: E402
from relay import Problem, one_line  # noqa: E402

SELF = [sys.executable, '-I', '-B', str(Path(__file__).resolve())]
RELAY = [sys.executable, '-I', '-B', str(Path(__file__).resolve().parent / 'relay.py')]
PROGRAMS = {'claude': 'claude', 'codex': 'codex', 'antigravity': 'agy', 'grok': 'grok'}
COPIED = ('claude', 'codex')
NAME = re.compile(r'[A-Za-z0-9][A-Za-z0-9_-]{0,80}')
KEEP = 14 * 86400  # Seconds a received copy is kept.
LARGEST = 2 * 1024 ** 3
SETTLE = 2  # Seconds for the agent to finish writing its transcript.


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
    except (OSError, ValueError) as error:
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
        stream.write('%s %s\n' % (time.strftime('%Y-%m-%d %H:%M:%S'), text))


@contextlib.contextmanager
def locked(name):
    with open(state('locks') / name, 'w') as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
        yield


# --- the other device ------------------------------------------------------

def ssh(settings, *args, terminal=False):
    if not settings.get('peer'):
        raise Problem('no other device is set up; see pickup.py setup --help')
    options = ['-t'] if terminal else ['-o', 'BatchMode=yes']
    return [*shlex.split(settings.get('ssh', 'ssh')), *options, '-o', 'ConnectTimeout=3', settings['peer'],
            '%s %s' % (settings['remote'], shlex.join(args))]


def ask_peer(settings):
    """(sessions, None) or (None, why not)."""
    try:
        done = subprocess.run(ssh(settings, 'sessions'), stdin=subprocess.DEVNULL, capture_output=True, timeout=12)
    except subprocess.TimeoutExpired:
        return None, 'no answer'
    if done.returncode:
        lines = done.stderr.decode('utf-8', 'replace').strip().split('\n')
        return None, one_line(lines[-1]) or 'exit %d' % done.returncode
    try:
        found = [{key: one_line(str(row[key])) for key in ('name', 'harness', 'session', 'state', 'folder')}
                 for row in json.loads(done.stdout)]
    except (ValueError, KeyError, TypeError):
        return None, 'its answer was not understood; is pickup.py the same version there?'
    return [row for row in found if NAME.fullmatch(row['name'])], None


# --- live sessions ---------------------------------------------------------

def tmux(*args, ok=(0,)):
    try:
        done = subprocess.run(['tmux', *args], capture_output=True, encoding='utf-8', errors='replace')
    except FileNotFoundError:
        raise Problem('tmux is not installed')
    if done.returncode not in ok:
        raise Problem('tmux %s failed: %s' % (args[0], done.stderr.strip()))
    return done


def live():
    fields = ('name', 'harness', 'session', 'state', 'folder')
    done = tmux('list-sessions', '-F', '#{session_name}|#{@pickup_harness}|#{@pickup_session}|#{@pickup_state}|'
                '#{session_path}', ok=(0, 1))
    if done.returncode and 'no server' not in done.stderr and 'error connecting' not in done.stderr:
        raise Problem('tmux list-sessions failed: %s' % done.stderr.strip())
    rows = [dict(zip(fields, line.split('|', 4))) for line in done.stdout.split('\n') if line.count('|') >= 4]
    return [row for row in rows if row['harness']]


def label(name, **values):
    for key, value in values.items():
        tmux('set-option', '-t', '=%s:' % name, '@pickup_' + key, value, ok=(0, 1))


def agent_command(harness, name, top, args):
    """The agent, told for this run only to call "hook". No settings file of the user is changed."""
    hook = [*SELF, 'hook', '--harness', harness, '--name', name, '--folder', top]
    if harness == 'claude':
        events = {'UserPromptSubmit': 'working', 'Notification': 'needs you', 'PostToolUse': 'working', 'Stop': 'done'}
        hooks = {event: [{'hooks': [{'type': 'command', 'timeout': 10,
                                     'command': shlex.join([*hook, '--state', text])}]}]
                 for event, text in events.items()}
        return ['claude', '--settings', json.dumps({'hooks': hooks}), *args]
    if harness == 'codex':
        return ['codex', '-c', 'notify=' + json.dumps([*hook, '--state', 'done', '--event']), *args]
    return [PROGRAMS[harness], *args]


def start(harness, top, args, session=''):
    if not shutil.which(PROGRAMS[harness]):
        raise Problem('%s is not installed here' % PROGRAMS[harness])
    base = re.sub(r'[^A-Za-z0-9_-]+', '-', '%s-%s' % (Path(top).name, harness)).strip('-_')[-70:]
    with locked('names'):
        used, name, number = {row['name'] for row in live()}, base, 2
        while name in used or not tmux('has-session', '-t', '=' + name, ok=(0, 1)).returncode:
            name, number = '%s-%d' % (base, number), number + 1
        tmux('new-session', '-d', '-s', name, '-c', top, '-x', '100', '-y', '40', '--',
             *agent_command(harness, name, top, args))
        tmux('set-option', '-t', '=%s:' % name, 'window-size', 'latest', ok=(0, 1))
        label(name, harness=harness, session=session, state='started')
    return name


def attach(name):
    sys.stdout.flush()
    if os.environ.get('TMUX'):
        os.execvp('tmux', ['tmux', 'switch-client', '-t', '=' + name])
    os.execvp('tmux', ['tmux', 'attach-session', '-t', '=' + name])


# --- copies ----------------------------------------------------------------

def folders(root):
    return [path for path in root.iterdir() if path.is_dir() and relay.PACK.fullmatch(path.name)]


def send(harness, session, top):
    """Pack one session and send it. Only the newest request for a session does the work."""
    settings, request = config(), secrets.token_hex(8)
    if not settings.get('peer'):
        return
    result, wanted = state('sent') / (session + '.json'), state('wanted') / session
    wanted.write_text(request)
    time.sleep(SETTLE)
    with locked(session):
        if wanted.read_text() != request:
            return
        outbox = state('outbox', session)
        done = subprocess.run([*RELAY, 'pack', '--harness', harness, '--session', session, '--to', str(outbox)],
                              cwd=top, stdin=subprocess.DEVNULL, capture_output=True, encoding='utf-8')
        if done.returncode:
            write(result, {'time': time.time(), 'problem': one_line(done.stderr)[:300]})
            log('not packed %s: %s' % (session, done.stderr.strip()))
            return
        newest = Path(done.stdout.rstrip('\n').split('\n')[-1])
        for old in folders(outbox):
            if old != newest:
                shutil.rmtree(old)
        deliver(settings, newest, session)


def deliver(settings, pack, session):
    result = state('sent') / (session + '.json')
    process = subprocess.Popen(ssh(settings, 'receive', '--from', settings['name']), stdin=subprocess.PIPE,
                               stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    broken = None
    try:
        with tarfile.open(fileobj=process.stdin, mode='w|') as stream:
            for path in sorted(pack.rglob('*')):
                if path.is_file():
                    stream.add(str(path), '%s/%s' % (pack.name, path.relative_to(pack).as_posix()), recursive=False)
        process.stdin.close()
    except OSError as error:  # The other side hung up; its message says why.
        broken = error
        with contextlib.suppress(OSError):
            process.stdin.close()
    problem = process.stderr.read().decode('utf-8', 'replace').strip()
    if process.wait() or broken:
        problem = one_line(problem.split('\n')[-1]) or str(broken)
        write(result, {'time': time.time(), 'problem': 'waiting to be sent: ' + problem[:300]})
        log('not sent %s: %s' % (session, problem))
        return False
    shutil.rmtree(pack)
    write(result, {'time': time.time(), 'problem': ''})
    log('sent %s as %s' % (session, pack.name))
    return True


def receive(args):
    """Take one pack from standard input. Nothing in it is trusted, and it shows up only when complete."""
    if not NAME.fullmatch(args.sender):
        raise Problem('not a device name: %s' % one_line(args.sender))
    inbox = state('inbox', args.sender)
    partial = inbox / ('.partial-' + secrets.token_hex(8))
    partial.mkdir(mode=0o700)
    try:
        ident, size = None, 0
        with tarfile.open(fileobj=sys.stdin.buffer, mode='r|') as stream:
            for item in stream:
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
        if not ident:
            raise Problem('nothing arrived')
        manifest, _ = relay.read_pack(partial)
        if manifest['id'] != ident:
            raise Problem('the pack has another name than its manifest says')
        if relay.permitted(manifest['repo']) != manifest['scope']:
            raise Problem('%s has another scope on this device' % one_line(manifest['repo']))
        with locked('inbox'):
            if (inbox / ident).exists():
                raise Problem('this copy is already here')
            partial.rename(inbox / ident)
            opened = read(state() / 'opened.json', {})
            for pack in folders(inbox):
                old = pack != inbox / ident and pack.name not in opened
                if old and relay.read_pack(pack)[0]['session'] == manifest['session'] and pack.name < ident:
                    shutil.rmtree(pack)
                elif time.time() - pack.stat().st_mtime > KEEP:
                    shutil.rmtree(pack)
    except (tarfile.TarError, EOFError, OSError) as error:
        raise Problem('the pack did not arrive complete: %s' % error)
    finally:
        shutil.rmtree(partial, ignore_errors=True)


def copies():
    opened, found = read(state() / 'opened.json', {}), []
    for device in sorted(state('inbox').iterdir()):
        for pack in sorted(folders(device), reverse=True):
            try:
                manifest, saved = relay.read_pack(pack)
            except Problem as error:
                print('ignored a damaged copy: %s' % error, file=sys.stderr)
                continue
            age = time.time() - saved.replace(tzinfo=relay.datetime.timezone.utc).timestamp()
            found.append({'name': pack.name, 'pack': pack, 'device': device.name, 'harness': manifest['harness'],
                          'repo': manifest['repo'], 'session': manifest['session'], 'age': age,
                          'opened': opened.get(pack.name)})
    return found


def open_copy(copy):
    """Unpack into a new worktree and continue there. The original stays valid on its own device."""
    known = copy['opened']
    if not known:
        clone = config().get('clones', {}).get(copy['repo'])
        if not clone or not Path(clone).is_dir():
            raise Problem('no clone of %s is known here; run "pickup.py add --scope ..." in it'
                          % one_line(copy['repo']))
        fetched = subprocess.run(['git', 'fetch', '--quiet'], cwd=clone, stdin=subprocess.DEVNULL, capture_output=True)
        done = subprocess.run([*RELAY, 'unpack', str(copy['pack'])], cwd=clone, capture_output=True, encoding='utf-8')
        if done.returncode:
            raise Problem(done.stderr.strip().replace('relay: ', '', 1)
                          + ('\n(git fetch failed too)' if fetched.returncode else ''))
        print(done.stdout.split('Continue with:')[0].strip())
        words = shlex.split(done.stdout.rstrip('\n').split('\n')[-1])
        known = {'folder': words[1] if copy['harness'] == 'claude' else words[3], 'session': words[-1]}
        with locked('opened'):
            opened = read(state() / 'opened.json', {})
            write(state() / 'opened.json', dict(opened, **{copy['name']: known}))
    for row in live():
        if row['session'] == known['session']:
            return row['name']
    resume = ['--resume', known['session']] if copy['harness'] == 'claude' \
        else ['resume', '-C', known['folder'], known['session']]  # Else it offers the folder of the other device.
    return start(copy['harness'], known['folder'], resume, known['session'])


# --- commands --------------------------------------------------------------

def ago(seconds):
    minutes = max(0, int(seconds // 60))
    return '%d min' % minutes if minutes < 120 else '%d h' % (minutes // 60) if minutes < 2880 \
        else '%d days' % (minutes // 1440)


def overview():
    """Every choice, live ones first. A copy is hidden while its original can be opened."""
    settings, mine = config(), live()
    rows = [dict(row, kind='here', device=settings.get('name', 'here')) for row in mine]
    problem = None
    if settings.get('peer'):
        theirs, problem = ask_peer(settings)
        rows += [dict(row, kind='there', device=settings['peer']) for row in theirs or ()]
    running = {row['session'] for row in rows}
    for copy in copies():
        if copy['session'] not in running and (copy['opened'] or {}).get('session') not in running:
            rows.append(dict(copy, kind='copy', folder=copy['repo'],
                             state='%s, %s old' % ('opened before' if copy['opened'] else 'copy', ago(copy['age']))))
    return rows, settings.get('peer') and problem and '%s is not reachable (%s)' % (settings['peer'], problem)


def show(rows, problem):
    for number, row in enumerate(rows, 1):
        note = ''
        if row['kind'] == 'here' and row['session']:
            sent = read(state('sent') / (row['session'] + '.json'), None)
            note = '' if not sent else '; ' + (sent['problem'] or 'copied %s ago' % ago(time.time() - sent['time']))
        name = row['name']
        if row['kind'] == 'copy':
            name = '%s %s' % (re.sub(r'\.git$', '', Path(row['repo']).name), row['harness'])
        print('%2d  %s: %s  [%s%s]' % (number, *map(one_line, (row['device'], name, row['state'])), note))
    if problem:
        print(problem)
    if not rows:
        print('no sessions; start one with: pickup.py new claude')


def choose(args):
    rows, problem = overview()
    show(rows, problem)
    if rows and sys.stdin.isatty() and sys.stdout.isatty():
        answer = input('Open which number? ').strip()
        if answer:
            if not answer.isdigit() or not 0 < int(answer) <= len(rows):
                raise Problem('not a number from the list: %s' % one_line(answer))
            go(rows[int(answer) - 1], False)


def go(row, detached):
    if row['kind'] == 'there':
        if detached:
            raise Problem('a session on the other device can only be attached')
        sys.stdout.flush()
        command = ssh(config(), 'attach', row['name'], terminal=True)
        os.execvp(command[0], command)
    name = open_copy(row) if row['kind'] == 'copy' else row['name']
    print('session ' + name)
    if not detached:
        attach(name)


def open_named(args):
    rows, problem = overview()
    found = [row for row in rows if args.name in (row['name'], '%s:%s' % (row['device'], row['name']))]
    if len(found) != 1:
        show(rows, problem)
        raise Problem('%s session named %s' % ('more than one' if found else 'no', one_line(args.name)))
    go(found[0], args.detached)


def new(args):
    top = relay.git('rev-parse', '--show-toplevel').rstrip('\n')
    session, extra = '', args.args
    if args.harness == 'claude':
        session = str(uuid.uuid4())
        extra = ['--session-id', session, *extra]
    name = start(args.harness, top, extra, session)
    print('session ' + name)
    if args.harness not in COPIED:
        print('The other device can attach to it, but no copy is made for %s.' % args.harness)
    if not args.detached:
        attach(name)


def saved_session(harness, session):
    folder = next(path for name, path, _ in relay.stores() if name == harness)
    return next(folder.rglob('*%s.jsonl' % session), None)


def hook(args):
    """Called by the agent. Must be fast, silent and never fail, so the agent is not disturbed."""
    try:
        event = json.loads(args.event if args.event else sys.stdin.read())
        if event.get('notification_type') == 'idle_prompt':
            return  # It only waits for the next task.
        session = str(event.get('session_id') or event.get('thread-id') or '')
        if not relay.UUID.fullmatch(session):
            raise Problem('the agent sent no session ID')
        if args.harness == 'codex' and not saved_session(args.harness, session):
            return  # Codex also reports the turns of internal helpers, which have no session.
        label(args.name, session=session, state=args.state)
        if args.state == 'done':
            subprocess.Popen([*SELF, 'send', '--harness', args.harness, '--session', session, '--folder', args.folder],
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             start_new_session=True)
    except Exception as error:
        log('hook %s: %s: %s' % (args.harness, type(error).__name__, error))


def send_one(args):
    try:
        send(args.harness, args.session, args.folder)
    except Exception as error:
        log('send %s: %s: %s' % (args.session, type(error).__name__, error))
        raise


def sync(args):
    settings, failed = config(), 0
    waiting = [(folder.name, pack) for folder in state('outbox').iterdir() for pack in folders(folder)]
    for session, pack in waiting:
        with locked(session):
            if pack.is_dir() and not deliver(settings, pack, session):
                failed += 1
    print('%d sent, %d still waiting' % (len(waiting) - failed, failed))
    if failed:
        raise Problem('%s is not reachable or refused; see %s' % (settings.get('peer'), state() / 'log'))


def setup(args):
    for name in (args.name, args.peer):
        if not NAME.fullmatch(name):
            raise Problem('not a device name: %s' % one_line(name))
    write(config_path(), dict(config(), name=args.name, peer=args.peer, remote=args.remote, ssh=args.ssh))
    print('%s now looks for sessions on %s' % (args.name, args.peer))


def add(args):
    done = subprocess.run([*RELAY, 'allow', '--scope', args.scope, *(['--remote', args.remote] if args.remote else [])])
    if done.returncode:
        raise Problem('nothing was changed')
    repo, settings = relay.this_repo(args.remote)[0], config()
    clones = dict(settings.get('clones', {}), **{repo: str(relay.main_checkout())})
    write(config_path(), dict(settings, clones=clones))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.set_defaults(run=choose)
    commands = parser.add_subparsers(dest='command', metavar='COMMAND')

    def command(name, run, *options, text=None):
        sub = commands.add_parser(name, **({'help': text} if text else {}))
        for flags, more in options:
            sub.add_argument(*flags, **more)
        sub.set_defaults(run=run)
    needed, detached = dict(required=True), (['--detached'], dict(action='store_true', help='do not attach'))
    command('new', new, detached, (['harness'], dict(choices=sorted(PROGRAMS))),
            (['args'], dict(nargs=argparse.REMAINDER)), text='start an agent in this repository')
    command('open', open_named, detached, (['name'], {}), text='open a session by name')
    command('setup', setup, (['--name'], needed), (['--peer'], needed), (['--remote'], needed),
            (['--ssh'], dict(default='ssh')), text='name this device and the other one')
    command('add', add, (['--scope'], dict(required=True, choices=relay.SCOPES)), (['--remote'], {}),
            text='let sessions of this repository be copied')
    command('sync', sync, text='send waiting copies now')
    # Used by the other device and by the agents.
    command('sessions', lambda args: print(json.dumps(live())))
    command('attach', lambda args: attach(args.name), (['name'], {}))
    command('receive', receive, (['--from'], dict(required=True, dest='sender')))
    command('hook', hook, (['--harness'], needed), (['--name'], needed), (['--folder'], needed), (['--state'], needed),
            (['--event'], {}))
    command('send', send_one, (['--harness'], needed), (['--session'], needed), (['--folder'], needed))
    args = parser.parse_args(argv)
    # Without a login shell, as over ssh, macOS does not look where Homebrew installs tmux.
    os.environ['PATH'] = os.pathsep.join([os.environ.get('PATH', os.defpath), '/opt/homebrew/bin', '/usr/local/bin'])
    for stream in (sys.stdout, sys.stderr):
        if isinstance(stream, io.TextIOWrapper):
            stream.reconfigure(encoding='utf-8')
    try:
        args.run(args)
    except (Problem, OSError) as error:
        print('pickup: %s' % error, file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
