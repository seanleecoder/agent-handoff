#!/usr/bin/env python3
"""Try pickup.py with two simulated devices on one machine.

    two_devices.py up [FOLDER]      make "laptop" and "phone", each with its own clone, settings and tmux
    FOLDER/laptop/pickup ...        run pickup.py on one of them
    FOLDER/phone/pickup ...
    touch FOLDER/laptop/off         the laptop is asleep; delete the file to wake it
    two_devices.py down [FOLDER]    end the agents of both devices; the folder stays

What is real: tmux, the agents, their sessions, packing and unpacking. What is not: ssh (see ssh.py).
Both devices use your own home folder, so the agents are signed in and no login is copied. A login
in an environment variable, such as an API key, is left out: sign in to the agent itself instead.
"""
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys

HERE = Path(__file__).resolve().parent
PICKUP = [sys.executable, '-I', '-B', str(HERE.parent / 'relay/pickup.py')]
DEVICES = ('laptop', 'phone')
# Only what programs need to run goes into env.json. Anything else could be a login, such as a token.
NEEDED = re.compile(r'PATH|HOME|USER|LOGNAME|SHELL|LANG|LC_[A-Z]+|TZ|TMPDIR|PREFIX|LD_PRELOAD|LD_LIBRARY_PATH|'
                    r'BUN_OPTIONS|TERMUX_VERSION|TERMUX__(PREFIX|HOME|ROOTFS_DIR)|'
                    r'ANDROID_(DATA|ROOT|ART_ROOT|I18N_ROOT|TZDATA_ROOT)|(DEX2OAT)?BOOTCLASSPATH')


def run(env, cwd, *args):
    subprocess.run(args, cwd=cwd, env=env, check=True, stdout=subprocess.DEVNULL)


def private(path, text):
    """Nobody else can read the file at any moment, and it is never there half written."""
    partial = path.with_name('.' + path.name)
    with open(partial, 'x', opener=lambda name, flags: os.open(name, flags, 0o600)) as stream:
        stream.write(text)
    partial.replace(path)


def up(root, home=None, path=None):
    """Returns the environment of each device. Tests pass their own home, so no real agent is used."""
    root = Path(root).resolve()
    root.mkdir(parents=True, mode=0o700)
    plain = {name: value for name, value in os.environ.items() if NEEDED.fullmatch(name)}
    plain.update({'HOME': str(home)} if home else {}, PATH=path or os.environ['PATH'])
    who = {'GIT_AUTHOR_NAME': 'Demo', 'GIT_AUTHOR_EMAIL': 'demo@example.org',
           'GIT_COMMITTER_NAME': 'Demo', 'GIT_COMMITTER_EMAIL': 'demo@example.org'}
    run(plain, root, 'git', 'init', '-q', '--bare', '-b', 'main', 'demo.git')
    envs = {}
    for device, other in zip(DEVICES, reversed(DEVICES)):
        folder = root / device
        for name in ('config', 'state', 'tmux'):
            (folder / name).mkdir(parents=True, mode=0o700)
        env = envs[device] = dict(plain, XDG_CONFIG_HOME=str(folder / 'config'), XDG_STATE_HOME=str(folder / 'state'),
                                  TMUX_TMPDIR=str(folder / 'tmux'), **who)
        private(folder / 'env.json', json.dumps(env))
        run(env, folder, 'git', 'clone', '-q', str(root / 'demo.git'), 'demo')
        clone = folder / 'demo'
        if device == DEVICES[0]:
            (clone / 'calc.py').write_text('def add(a, b):\n    return a - b\n')
            run(env, clone, 'git', 'add', '.')
            run(env, clone, 'git', 'commit', '-q', '-m', 'Add calc')
            run(env, clone, 'git', 'push', '-q', 'origin', 'HEAD:main')
        run(env, clone, *PICKUP, 'setup', '--name', device, '--peer', other, '--remote', shlex.join(PICKUP),
            '--ssh', shlex.join([sys.executable, '-I', '-B', str(HERE / 'ssh.py'), str(root)]))
        run(env, clone, *PICKUP, 'add', '--scope', 'personal')
        script = folder / 'pickup'
        script.write_text('#!%s\n# Runs pickup.py as this device.\nimport json, os\nenv = json.load(open(%r))\n'
                          'env["TERM"] = os.environ.get("TERM", "xterm-256color")\nos.chdir(%r)\n'
                          'import sys\nos.execvpe(%r, %r + sys.argv[1:], env)\n'
                          % (sys.executable, str(folder / 'env.json'), str(clone), PICKUP[0], PICKUP))
        script.chmod(0o700)
    return envs


def down(root):
    for device in DEVICES:
        env = json.loads((Path(root) / device / 'env.json').read_text())
        subprocess.run(['tmux', 'kill-server'], env=env, stderr=subprocess.DEVNULL)


if __name__ == '__main__':
    if len(sys.argv) not in (2, 3) or sys.argv[1] not in ('up', 'down'):
        sys.exit(__doc__)
    place = Path(sys.argv[2] if len(sys.argv) == 3 else Path.home() / 'pickup-poc')
    if sys.argv[1] == 'down':
        down(place)
    elif place.exists():
        sys.exit('%s exists already' % place)
    else:
        up(place)
        print('Start an agent on the laptop:\n  %s/laptop/pickup new claude\n'
              'Then look from the phone:\n  %s/phone/pickup' % (place, place))
