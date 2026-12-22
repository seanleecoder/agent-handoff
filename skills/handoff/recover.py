#!/usr/bin/env python3
"""Find a session that ended without a handoff, and print a digest of it.

Reads Claude Code and Codex transcripts on this device, for sessions that worked in the
current repository. Prints only: it stores and sends nothing. The digest can contain
anything said in that session, secrets included. Standard library only, Python 3.9+.
"""
import argparse
import json
import mmap
import os
from pathlib import Path
import re
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parent))  # python3 -I leaves it out
from handoff import Problem, commit_at, git, out, uncommitted  # noqa: E402

# Text the harness puts in a user message; not something the user said.
INJECTED = re.compile(r'\s*(# AGENTS\.md|<(environment_context|user_instructions|user_action|task-notification|'
                      r'system-reminder|command-name|command-message|local-command-[a-z]+)>)')
CONTROL = re.compile(r'\x1b\[[0-9;?]*[A-Za-z]|[\x00-\x08\x0b-\x1f\x7f-\x9f]')


def clean(text, limit):
    text = CONTROL.sub('', text).strip()
    return text if len(text) <= limit else text[:limit].rstrip() + ' [... %d more characters]' % (len(text) - limit)


def texts(content):
    if isinstance(content, str):
        return content
    return '\n'.join(part['text'] for part in content or () if isinstance(part, dict)
                     and part.get('type') in ('text', 'input_text', 'output_text', 'Text') and part.get('text'))


class Session:
    def __init__(self, harness, path):
        self.harness, self.path = harness, path
        self.id = self.cwd = self.branch = self.last = ''
        self.users, self.replies, self.commands = [], [], []
        self.summary, self.automated, self.child, self.unreadable = '', False, False, 0
        self.open_turn = False
        self.pending = {}
        lines = path.read_text(encoding='utf-8', errors='replace').splitlines()
        for number, line in enumerate(lines, 1):
            try:
                record = json.loads(line)
                if not isinstance(record, dict):
                    raise ValueError
            except ValueError:
                # A crash can cut the last line short; anywhere else is damage worth reporting.
                self.unreadable += number < len(lines)
                continue
            self.last = max(self.last, str(record.get('timestamp') or ''))
            (self.claude if harness == 'claude' else self.codex)(record)

    def said(self, text):
        if text.strip() and not INJECTED.match(text):
            self.users.append(text)
            self.open_turn = True

    def claude(self, record):
        self.id = self.path.stem
        self.cwd = record.get('cwd') or self.cwd
        self.branch = record.get('gitBranch') or self.branch
        self.automated |= str(record.get('entrypoint') or '').startswith('sdk')
        kind = record.get('type')
        if kind not in ('user', 'assistant') or record.get('isSidechain') or record.get('isMeta'):
            return
        message = record.get('message') or {}
        content = message.get('content')
        blocks = [part for part in content if isinstance(part, dict)] if isinstance(content, list) else []
        if kind == 'assistant':
            for part in blocks:
                if part.get('type') == 'tool_use':
                    command = (part.get('input') or {}).get('command')
                    if isinstance(command, str):
                        self.commands.append([command, 'no result recorded'])
                        self.pending[part.get('id')] = self.commands[-1]
            if texts(content).strip():
                self.replies.append(texts(content))
            self.open_turn = message.get('stop_reason') not in ('end_turn', 'stop_sequence')
            return
        results = [part for part in blocks if part.get('type') == 'tool_result']
        for part in results:
            if part.get('tool_use_id') in self.pending:
                self.pending[part['tool_use_id']][1] = 'failed' if part.get('is_error') else 'ok'
        if record.get('isCompactSummary'):
            self.summary = texts(content)
        elif not results and (record.get('origin') or {}).get('kind') in (None, 'human'):
            self.said(texts(content))

    def codex(self, record):
        data = record.get('payload')
        if not isinstance(data, dict):
            return
        kind = data.get('type')
        if record.get('type') == 'session_meta' and not self.id:
            self.id = str(data.get('id') or '')
            self.branch = (data.get('git') or {}).get('branch') or ''
            self.child = bool(data.get('parent_thread_id')) or isinstance(data.get('source'), dict)
            self.automated = data.get('source') == 'exec'
        if record.get('type') in ('session_meta', 'turn_context'):
            self.cwd = data.get('cwd') or self.cwd
        elif record.get('type') == 'response_item' and kind == 'message':
            text = texts(data.get('content'))
            if data.get('role') == 'user':
                self.said(text)
            elif data.get('role') == 'assistant' and text.strip():
                self.replies.append(text)
        elif record.get('type') == 'event_msg' and kind == 'task_started':
            self.open_turn = True
        elif record.get('type') == 'event_msg' and kind == 'task_complete':
            self.open_turn = False
        elif kind == 'item_completed' and (data.get('item') or {}).get('type') == 'CommandExecution':
            item = data['item']
            command = item.get('command') or ['?']
            code = item.get('exit_code')
            self.commands.append([command if isinstance(command, str) else str(command[-1]),
                                  'no result recorded' if code is None else 'exit %s' % code])

    def current(self):
        name = 'CLAUDE_CODE_SESSION_ID' if self.harness == 'claude' else 'CODEX_THREAD_ID'
        return bool(self.id) and os.environ.get(name) == self.id


def stores():
    claude = Path(os.environ.get('CLAUDE_CONFIG_DIR') or Path.home() / '.claude') / 'projects'
    codex = Path(os.environ.get('CODEX_HOME') or Path.home() / '.codex') / 'sessions'
    return (('claude', claude, '*/*.jsonl'), ('codex', codex, '**/*.jsonl'))


def mentions(path, needles):
    """Whether the session ever worked in one of these folders, without parsing it."""
    with path.open('rb') as stream:
        if not os.fstat(stream.fileno()).st_size:
            return False
        with mmap.mmap(stream.fileno(), 0, access=mmap.ACCESS_READ) as data:
            return any(data.find(needle) >= 0 for needle in needles)


def search(days):
    """Matching files, newest first, for every worktree of this repository."""
    needles = []
    for line in out('worktree', 'list', '--porcelain').splitlines():
        if line.startswith('worktree '):
            folder = json.dumps(line[9:], ensure_ascii=False)[:-1]
            needles += [('"cwd":%s%s' % (folder, end)).encode() for end in ('"', '/')]
    since, found, seen = time.time() - days * 86400, [], []
    for harness, folder, pattern in stores():
        if not folder.is_dir():
            continue
        seen.append(harness)
        for path in folder.glob(pattern):
            modified = path.stat().st_mtime
            if modified >= since and mentions(path, needles):
                found.append((modified, harness, path))
    if not seen:
        raise Problem('no Claude Code or Codex sessions folder on this device')
    return seen, [(harness, path) for _, harness, path in sorted(found, reverse=True)]


def listing(args):
    seen, found = search(args.days)
    print('Looked at %s sessions of the last %d days that worked in this repository.' % (' and '.join(seen), args.days))
    shown = hidden = 0
    for harness, path in found:
        if shown == args.limit:
            print('Stopped at %d; use --limit for more.' % shown)
            break
        session = Session(harness, path)
        if session.child or not session.users:
            continue
        if session.automated and not args.all:
            hidden += 1
            continue
        shown += 1
        marks = [text for flag, text in ((session.current(), 'THIS SESSION'), (session.automated, 'automated'),
                                         (session.open_turn, 'stopped mid-turn')) if flag]
        print('\n%s %s%s\n  last active %s, folder %s\n  first: %s\n  last:  %s' % (
            harness, session.id, ' (%s)' % ', '.join(marks) if marks else '', session.last[:16], session.cwd,
            ' '.join(clean(session.users[0], 140).split()), ' '.join(clean(session.users[-1], 140).split())))
    if not shown:
        print('None found.')
    if hidden:
        print('\n%d automated session(s) not shown; use --all.' % hidden)


def section(title, items):
    print('\n## %s\n' % title)
    print('\n\n'.join(items) if items else 'None recorded.')


def show(args):
    if not re.fullmatch(r'[0-9a-fA-F-]{8,36}', args.id):
        raise Problem('not a session ID: %s' % args.id)
    paths = [(harness, path) for harness, folder, pattern in stores() if folder.is_dir()
             for path in folder.glob(pattern.replace('*.jsonl', '*%s*.jsonl' % args.id))]
    if len(paths) != 1:
        raise Problem('%d sessions match %s' % (len(paths), args.id))
    session = Session(*paths[0])
    print('# Digest of %s session %s\n' % (session.harness, session.id))
    print('Raw notes, not a brief: may contain secrets, abandoned ideas and wrong claims. Verify against the code.\n')
    print('- Last active: %s' % session.last)
    print('- Folder: %s\n- Branch: %s' % (session.cwd, session.branch or 'not recorded'))
    print('- Ended: %s' % ('in the middle of a turn' if session.open_turn else 'after a finished turn'))
    if session.unreadable:
        print('- WARNING: %d unreadable record(s) skipped; this digest is incomplete' % session.unreadable)
    print('- To continue the real conversation in the same agent: %s'
          % ('claude --resume ' if session.harness == 'claude' else 'codex resume ') + session.id)
    if session.summary:
        section('Summary the agent wrote when it compacted the conversation', [clean(session.summary, 4000)])
    section('First request', [clean(text, 1500) for text in session.users[:1]])
    section('Latest requests, oldest first', ['- ' + clean(text, 800) for text in session.users[1:][-5:]])
    section('Latest replies, oldest first', ['---\n' + clean(text, 2500) for text in session.replies[-3:]])
    section('Latest commands, oldest first', ['\n'.join(
        '- %s: `%s`' % (result, ' '.join(clean(command, 200).split())) for command, result in session.commands[-12:])]
        if session.commands else [])
    print('\n## This checkout now\n')
    here = commit_at('HEAD')
    print('- Commit: %s\n- Uncommitted files: %d' % (here or 'none yet', len(uncommitted())))
    if here and session.last:
        later = out('log', '--oneline', '--since=' + session.last, 'HEAD').splitlines()
        print('- Commits here since the session was last active: %d' % len(later))
        print('\n'.join('  - ' + line for line in later[:10]))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    commands = parser.add_subparsers(dest='command', required=True)
    sub = commands.add_parser('list', help='sessions that worked in this repository, newest first')
    sub.add_argument('--days', type=int, default=14)
    sub.add_argument('--limit', type=int, default=8)
    sub.add_argument('--all', action='store_true', help='include automated (non-interactive) sessions')
    sub.set_defaults(run=listing)
    sub = commands.add_parser('show', help='print a digest of one session')
    sub.add_argument('id')
    sub.set_defaults(run=show)
    args = parser.parse_args(argv)
    try:
        if git('rev-parse', '--is-inside-work-tree', ok=(0, 128))[1] != 'true':
            raise Problem('not inside a Git working tree')
        args.run(args)
    except (Problem, OSError) as error:
        print('recover: %s' % error, file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
