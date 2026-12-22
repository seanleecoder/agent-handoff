#!/usr/bin/env python3
"""Link the handoff skill into the user-level skill folders.

    python3 -B install.py              # ~/.agents/skills and ~/.claude/skills
    python3 -B install.py --replace    # also repoint links that lead elsewhere
    python3 -B install.py --uninstall  # remove only links to this checkout

~/.agents/skills serves Codex, Antigravity and Grok Build; ~/.claude/skills serves
Claude Code. Real files and folders are never replaced, and every target is checked
before anything changes.
"""
import argparse
import os
from pathlib import Path
import sys

SOURCE = Path(__file__).resolve().parent / 'skills/handoff'
FOLDERS = ('.agents/skills', '.claude/skills')


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    action = parser.add_mutually_exclusive_group()
    action.add_argument('--replace', action='store_true', help='repoint existing links that lead elsewhere')
    action.add_argument('--uninstall', action='store_true', help='remove links to this checkout')
    args = parser.parse_args(argv)
    targets = [Path.home() / folder / 'handoff' for folder in FOLDERS]
    ours = {path: path.is_symlink() and path.resolve() == SOURCE for path in targets}

    if args.uninstall:
        for path in targets:
            if ours[path]:
                path.unlink(missing_ok=True)  # One skill folder may be a link to the other.
                print('removed %s' % path)
            else:
                print('left alone %s (not a link to this checkout)' % path)
        return 0

    problems = []
    for path in targets:
        above = next(folder for folder in path.parents if os.path.lexists(folder))
        if not above.is_dir():
            problems.append('%s is not a folder; repair or remove it first' % above)
        elif path.is_symlink() and not ours[path] and not args.replace:
            problems.append('%s links to %s; use --replace to repoint it' % (path, os.readlink(path)))
        elif not path.is_symlink() and path.exists():
            problems.append('%s is a real file or folder; move it away first' % path)
    if problems:
        print('\n'.join(['nothing was changed:', *problems]), file=sys.stderr)
        return 1
    for path in targets:
        if ours[path]:
            print('already linked %s' % path)
            continue
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.is_symlink():
            path.unlink()
        path.symlink_to(SOURCE)
        print('linked %s' % path)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
