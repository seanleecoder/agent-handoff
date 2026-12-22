#!/usr/bin/env python3
"""Save, list and show work briefs kept as commits under refs/handoff/.

A brief is the message of a commit with HEAD's own tree and HEAD as parent, so the
branch, index and working tree stay untouched. Standard library only, Python 3.9+.
"""
import argparse
import datetime
import os
import platform
import re
import secrets
import shlex
import subprocess
import sys

PREFIX = 'refs/handoff/'
SECTIONS = ('Goal', 'State', 'Decisions', 'Checks', 'Next step')
HARNESSES = ('claude', 'codex', 'antigravity', 'grok')
SHOWN = 20
ID = re.compile(r'[0-9]{8}-[0-9]{6}-[0-9a-f]{4}')


class Problem(Exception):
    pass


def git(*args, stdin=None, ok=(0,)):
    """Run git; an unexpected exit is an error, never an empty answer."""
    done = subprocess.run(['git', '-c', 'core.quotePath=false', *args], input=stdin,
                          capture_output=True, text=True, encoding='utf-8', errors='replace')
    if done.returncode not in ok:
        raise Problem('git %s failed (exit %d): %s' % (args[0], done.returncode, done.stderr.strip()))
    return done.returncode, done.stdout.rstrip('\n')


def out(*args, **kwargs):
    return git(*args, **kwargs)[1]


def head():
    code, sha = git('rev-parse', '--verify', '--quiet', 'HEAD^{commit}', ok=(0, 1))
    if code:
        raise Problem('this repository has no commit yet; make one first')
    return sha


def branch():
    return git('symbolic-ref', '--quiet', '--short', 'HEAD', ok=(0, 1))[1]


def uncommitted():
    return out('status', '--porcelain=v1', '--untracked-files=all').splitlines()


def pick_remote(asked=None):
    """The asked, tracked or only remote; None when the choice is the user's."""
    remotes = out('remote').splitlines()
    if asked:
        if asked not in remotes:
            raise Problem('no remote named %s' % asked)
        return asked
    name = branch()
    tracked = git('config', '--get', 'branch.%s.remote' % name, ok=(0, 1))[1] if name else ''
    if tracked in remotes:
        return tracked
    return remotes[0] if len(remotes) == 1 else None


def check_brief(text):
    if '\0' in text:
        raise Problem('the brief contains a NUL byte')
    parts = re.split(r'(?m)^##[ \t]+(.+?)[ \t]*$', text)
    found = {title.lower(): body.strip() for title, body in zip(parts[1::2], parts[2::2])}
    missing = [name for name in SECTIONS if not found.get(name.lower())]
    if missing:
        raise Problem('missing or empty section: ' + ', '.join(missing))
    return ' '.join(found['goal'].split())


def file_list(lines):
    shown = ['- `%s`' % line for line in lines[:SHOWN]]
    if len(lines) > SHOWN:
        shown.append('- and %d more' % (len(lines) - SHOWN))
    return shown


def save(args):
    base = head()
    text = sys.stdin.read().strip()
    goal = check_brief(text)
    dirty = uncommitted()
    now = datetime.datetime.now(datetime.timezone.utc)
    device = 'android' if hasattr(sys, 'getandroidapilevel') or 'ANDROID_ROOT' in os.environ \
        else {'Darwin': 'macos'}.get(platform.system(), platform.system().lower())
    facts = ['## Recorded by handoff.py', '',
             '- Saved: %s on %s with %s' % (now.strftime('%Y-%m-%d %H:%M UTC'), device, args.harness),
             '- Branch: %s' % (branch() or '(detached HEAD)'), '- Commit: %s' % base,
             '- Uncommitted files left behind: %d' % len(dirty), *file_list(dirty)]
    subject = 'handoff: ' + (goal if len(goal) <= 60 else goal[:57].rstrip() + '...')
    message = '\n'.join([subject, '', text, '', *facts, ''])
    ident = '%s-%s' % (now.strftime('%Y%m%d-%H%M%S'), secrets.token_hex(2))
    commit = out('commit-tree', base + '^{tree}', '-p', base, '-F', '-', stdin=message)
    # The zero old value makes Git refuse to replace an existing brief.
    out('update-ref', PREFIX + ident, commit, '0' * len(commit))
    print('saved %s on this device only' % ident)
    if dirty:
        print('WARNING: %d uncommitted file(s) are not included:' % len(dirty))
        print('\n'.join(file_list(dirty)))
    remote = pick_remote(args.remote)
    if remote:
        print('to share it (also sends commits not yet on the remote):')
        print('  git push %s %s%s' % (shlex.quote(remote), PREFIX, ident))
    else:
        print('no single remote to suggest; to share it: git push REMOTE %s%s' % (PREFIX, ident))


def briefs():
    rows = out('for-each-ref', '--sort=-refname',
               '--format=%(refname)%09%(authorname)%09%(contents:subject)', PREFIX)
    parsed = [row.split('\t', 2) for row in rows.splitlines()]
    return [(ref[len(PREFIX):], author, subject) for ref, author, subject in parsed]


def listing(args):
    if args.remote and not args.fetch:
        raise Problem('--remote needs --fetch')
    if args.fetch:
        remote = pick_remote(args.remote)
        if not remote:
            raise Problem('no single remote to fetch from; pass --remote NAME')
        out('fetch', '--no-tags', remote, PREFIX + '*:' + PREFIX + '*')
    rows = briefs()
    if not rows:
        print('no briefs on this device' + ('' if args.fetch else '; try list --fetch'))
    for ident, author, subject in rows:
        print('%s  %s  (%s)' % (ident, subject, author))


def compare(source, here):
    if source == here:
        return 'this checkout is at the same commit'
    if git('merge-base', '--is-ancestor', source, here, ok=(0, 1))[0] == 0:
        return 'this checkout already contains it and has newer commits'
    if git('merge-base', '--is-ancestor', here, source, ok=(0, 1))[0] == 0:
        return 'this checkout is behind it'
    return 'this checkout has diverged from it'


def show(args):
    ident = args.id
    if ident is None:
        rows = briefs()
        if not rows:
            raise Problem('no briefs on this device; try list --fetch')
        ident = rows[0][0]
    if not ID.fullmatch(ident):
        raise Problem('not a brief ID: %s' % ident)
    ref = PREFIX + ident
    if git('rev-parse', '--verify', '--quiet', ref + '^{commit}', ok=(0, 1))[0]:
        raise Problem('no brief %s on this device; try list --fetch' % ident)
    print('Brief %s, by %s. Notes from another session: verify before relying on them.\n'
          % (ident, out('log', '-1', '--format=%an', ref)))
    print(out('log', '-1', '--format=%B', ref))
    source = out('rev-parse', ref + '^')
    print('\n## Compared with this checkout now\n')
    print('- Brief commit %s: %s' % (source[:12], compare(source, head())))
    print('- Uncommitted files here: %d' % len(uncommitted()))
    path = '../%s-handoff-%s' % (os.path.basename(out('rev-parse', '--show-toplevel')), ident)
    print('- Separate checkout of its code, from the repository root:\n  git worktree add -b handoff-%s %s %s'
          % (ident, shlex.quote(path), source))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    commands = parser.add_subparsers(dest='command', required=True)
    sub = commands.add_parser('save', help='store the brief on stdin')
    sub.add_argument('--harness', required=True, choices=HARNESSES)
    sub.add_argument('--remote', help='remote to name in the push command')
    sub.set_defaults(run=save)
    sub = commands.add_parser('list', help='list briefs, newest first')
    sub.add_argument('--fetch', action='store_true', help='first fetch briefs from the remote')
    sub.add_argument('--remote')
    sub.set_defaults(run=listing)
    sub = commands.add_parser('show', help='print a brief and compare it with this checkout')
    sub.add_argument('id', nargs='?')
    sub.set_defaults(run=show)
    args = parser.parse_args(argv)
    try:
        if git('rev-parse', '--is-inside-work-tree', ok=(0, 128))[1] != 'true':
            raise Problem('not inside a Git working tree')
        args.run(args)
    except (Problem, OSError) as error:
        print('handoff: %s' % error, file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
