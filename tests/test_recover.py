"""recover.py against synthetic Claude Code and Codex transcripts in a disposable home."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

SCRIPT = Path(__file__).resolve().parents[1] / 'skills/handoff/recover.py'
CLAUDE_ID, CODEX_ID = '11111111-1111-4111-8111-111111111111', '22222222-2222-7222-8222-222222222222'


class Recover(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix='recover test ')
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        self.repo = self.home / 'répo'
        self.env = dict(PATH=os.environ['PATH'], HOME=str(self.home), GIT_CONFIG_NOSYSTEM='1', PYTHONUTF8='1',
                        GIT_AUTHOR_NAME='Test', GIT_AUTHOR_EMAIL='test@example.org',
                        GIT_COMMITTER_NAME='Test', GIT_COMMITTER_EMAIL='test@example.org')
        for args in (['init', '-q', '-b', 'main', str(self.repo)],
                     ['-C', str(self.repo), 'commit', '-q', '--allow-empty', '-m', 'one']):
            subprocess.run(['git', *args], env=self.env, check=True, timeout=30)

    def run_script(self, *args, code=0, cwd=None, **env):
        done = subprocess.run([sys.executable, '-I', '-B', str(SCRIPT), *args], cwd=cwd or self.repo,
                              env=dict(self.env, **env), capture_output=True, encoding='utf-8', timeout=60)
        self.assertEqual(done.returncode, code, done.stdout + done.stderr)
        return done.stderr if code else done.stdout

    def write(self, path, records, tail=''):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(''.join(json.dumps(record, ensure_ascii=False, separators=(',', ':')) + '\n'
                                for record in records) + tail, encoding='utf-8')

    def claude(self, *extra, ident=CLAUDE_ID, cwd=None, entrypoint='cli', tail=''):
        def record(kind, content, **more):
            message = {'content': content, 'stop_reason': more.pop('stop', None)}
            return dict(type=kind, timestamp='2026-01-02T03:04:05Z', cwd=str(cwd or self.repo), gitBranch='topic',
                        entrypoint=entrypoint, message=message, **more)
        records = [
            record('user', '<system-reminder>injected</system-reminder>'),
            record('user', 'meta text', isMeta=True),
            record('user', 'side text', isSidechain=True),
            record('user', 'notice text', origin={'kind': 'task-notification'}),
            record('user', 'fix the parser', origin={'kind': 'human'}),
            record('assistant', [{'type': 'tool_use', 'id': 't1', 'name': 'Bash', 'input': {'command': 'make test'}},
                                 {'type': 'tool_use', 'id': 't2', 'name': 'Bash', 'input': {'command': 'make lint'}}],
                   stop='tool_use'),
            record('user', [{'type': 'tool_result', 'tool_use_id': 't1', 'is_error': True, 'content': 'boom'}]),
            record('user', [{'type': 'tool_result', 'tool_use_id': 't2', 'content': 'fine'}]),
            record('assistant', [{'type': 'text', 'text': 'Parser \x1b[31mfixed\x1b[0m'}], stop='end_turn'),
            *(record(*item[:2], **item[2]) for item in extra)]
        self.write(self.home / '.claude/projects/any' / (ident + '.jsonl'), records, tail)

    def codex(self, *extra, ident=CODEX_ID, **meta):
        def message(role, text):
            return {'type': 'response_item', 'payload': {'type': 'message', 'role': role,
                    'content': [{'type': 'input_text' if role == 'user' else 'output_text', 'text': text}]}}

        def ran(command, code):
            return {'type': 'event_msg', 'payload': {'type': 'item_completed', 'item': {
                    'type': 'CommandExecution', 'command': ['bash', '-lc', command], 'exit_code': code}}}
        head = {'id': ident, 'cwd': str(self.repo), 'source': 'cli', 'git': {'branch': 'topic'}, **meta}
        records = [{'type': 'session_meta', 'payload': head},
                   {'type': 'event_msg', 'payload': {'type': 'task_started'}},
                   message('user', '# AGENTS.md instructions'), message('user', 'write the docs'),
                   ran('make docs', 2), message('assistant', 'Docs half done'),
                   {'type': 'event_msg', 'payload': {'type': 'task_complete'}}, *extra]
        for record in records:
            record.setdefault('timestamp', '2026-01-02T03:04:05Z')
        self.write(self.home / ('.codex/sessions/2026/01/02/rollout-x-%s.jsonl' % ident), records)

    def test_claude_digest_keeps_what_was_said_and_how_commands_ended(self):
        self.claude()
        shown = self.run_script('show', CLAUDE_ID)
        for text in ('fix the parser', 'Parser fixed', 'failed: `make test`', 'ok: `make lint`', 'Branch: topic',
                     'after a finished turn', 'claude --resume ' + CLAUDE_ID):
            self.assertIn(text, shown)
        for text in ('injected', 'meta text', 'side text', 'notice text', '\x1b', 'boom', 'WARNING'):
            self.assertNotIn(text, shown)

    def test_codex_digest(self):
        self.codex()
        shown = self.run_script('show', CODEX_ID)
        for text in ('write the docs', 'Docs half done', 'exit 2: `make docs`', 'after a finished turn',
                     'codex resume ' + CODEX_ID):
            self.assertIn(text, shown)
        self.assertNotIn('AGENTS.md', shown)

    def test_interrupted_sessions_are_marked(self):
        self.claude(('user', 'now the lexer', {}))
        self.codex({'type': 'event_msg', 'payload': {'type': 'task_started'}})
        self.assertEqual(self.run_script('list').count('stopped mid-turn'), 2)
        self.assertIn('in the middle of a turn', self.run_script('show', CLAUDE_ID))

    def test_list_covers_this_repository_and_says_what_it_left_out(self):
        other = '33333333-3333-4333-8333-333333333333'
        self.claude(ident=other, cwd=str(self.repo) + '-other')
        self.codex(ident='44444444-4444-7444-8444-444444444444', source='exec')
        self.codex(ident='55555555-5555-7555-8555-555555555555', parent_thread_id=CODEX_ID)
        empty = self.run_script('list')
        self.assertIn('None found', empty)
        self.assertIn('1 automated session(s) not shown', empty)
        self.claude(cwd=self.repo / 'sub')
        listed = self.run_script('list', '--all', CLAUDE_CODE_SESSION_ID=CLAUDE_ID)
        self.assertIn(CLAUDE_ID + ' (THIS SESSION)', listed)
        self.assertIn('44444444', listed)
        self.assertNotIn(other, listed)
        self.assertNotIn('55555555', listed)

    def test_old_sessions_need_more_days(self):
        self.claude()
        path, = self.home.glob('.claude/projects/any/*')
        os.utime(path, (path.stat().st_mtime - 20 * 86400,) * 2)
        self.assertIn('None found', self.run_script('list'))
        self.assertIn(CLAUDE_ID, self.run_script('list', '--days', '30'))

    def test_damage_is_reported_but_a_cut_last_line_is_normal(self):
        self.claude(tail='{"type":"assist')
        self.assertNotIn('WARNING', self.run_script('show', CLAUDE_ID))
        self.claude(tail='broken\n{}\n')
        self.assertIn('1 unreadable record(s)', self.run_script('show', CLAUDE_ID))

    def test_failures_are_not_reported_as_none_found(self):
        self.assertIn('no Claude Code or Codex', self.run_script('list', code=1))
        self.claude()
        self.assertIn('0 sessions match', self.run_script('show', CODEX_ID, code=1))
        self.assertIn('not a session ID', self.run_script('show', '../../etc', code=1))
        self.assertIn('not inside a Git', self.run_script('list', code=1, cwd=self.home))


if __name__ == '__main__':
    unittest.main()
