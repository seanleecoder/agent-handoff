#!/usr/bin/env python3
"""Stands in for ssh between two simulated devices: ssh.py ROOT [-t] [-o OPTION]... HOST COMMAND...

Like ssh, it hands over nothing of the caller's environment except TERM with -t, joins the command
with spaces and lets a shell on the "other device" run it. There is no network and no server. "off" makes a device unreachable.
"""
import json
import os
from pathlib import Path
import sys

root, args = Path(sys.argv[1]), sys.argv[2:]
terminal = False
while args and args[0].startswith('-'):
    terminal = terminal or args[0] == '-t'
    args = args[2:] if args[0] == '-o' else args[1:]
host, command = args[0], ' '.join(args[1:])
device = root / host
if not (device / 'env.json').is_file():
    sys.exit('ssh: Could not resolve hostname %s' % host)
if (device / 'off').exists():
    print('ssh: connect to host %s port 22: Connection timed out' % host, file=sys.stderr)
    sys.exit(255)
env = json.loads((device / 'env.json').read_text())
env.pop('TERM', None)
if terminal and os.environ.get('TERM'):
    env['TERM'] = os.environ['TERM']
os.chdir(env['HOME'])
os.execvpe('sh', ['sh', '-c', command], env)
