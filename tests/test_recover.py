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

DENY = '''
import os, runpy, sys
real, denied = os.scandir, sys.argv[1]
def scandir(path='.'):
    if os.fspath(path) == denied:
        raise PermissionError(13, 'Permission denied', denied)
    return real(path)
os.scandir, sys.argv = scandir, sys.argv[2:]
runpy.run_path(sys.argv[0], run_name='__main__')
'''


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

    def run_script(self, *args, code=0, cwd=None, denied=None, **env):
        # Root ignores file modes, so a folder that cannot be opened is simulated.
        start = [str(SCRIPT)] if denied is None else ['-c', DENY, str(denied), str(SCRIPT)]
        done = subprocess.run([sys.executable, '-I', '-B', *start, *args], cwd=cwd or self.repo,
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
                   message('user', '# AGENTS.md instructions for /x\n\n<INSTRUCTIONS>\nrules\n</INSTRUCTIONS>'), message('user', 'write the docs'),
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
        shown = self.run_script('show', CLAUDE_ID)
        self.assertIn('1 unreadable record(s)', shown)
        self.assertEqual(shown.count('> fix the parser'), 1)
        self.claude(tail='{"cwd":"/cut\n{"type":"user"}\n')
        self.assertIn(CLAUDE_ID, self.run_script('list'))

    def test_failures_are_not_reported_as_none_found(self):
        self.assertIn('no Claude Code or Codex', self.run_script('list', code=1))
        self.claude()
        self.assertIn('0 sessions that worked in this repository match', self.run_script('show', CODEX_ID, code=1))
        self.assertIn('not a session ID', self.run_script('show', '../../etc', code=1))
        self.assertIn('not inside a Git', self.run_script('list', code=1, cwd=self.home))
        (self.repo / '.git/config').write_text('[broken')
        self.assertIn('bad config', self.run_script('list', code=1))

    def git(self, *args, cwd=None, **env):
        subprocess.run(['git', *map(str, args)], cwd=cwd or self.repo, env=dict(self.env, **env), check=True,
                       capture_output=True, timeout=30)

    def user(self, text, **more):
        return ('user', text, more)

    def test_requests_are_not_lost(self):
        self.claude(self.user('keep\u2028the\x85ZEBRA'), self.user('<system-reminder>x</system-reminder>\nthe OTTER'),
                    self.user('# AGENTS.md\nmy HERON draft'), self.user('[Request interrupted by user]'),
                    self.user('<command-name>/model</command-name><command-args>big LYNX</command-args>'),
                    self.user('<local-command-stdout>set</local-command-stdout>'),
                    self.user('<command-message>x</command-message><command-name>/build</command-name>'
                              '<command-args>the BADGER</command-args>'), self.user('skill text', isMeta=True))
        path, = self.home.glob('.claude/projects/any/*')
        queued = {'type': 'attachment', 'cwd': str(self.repo), 'attachment': {
            'type': 'queued_command', 'commandMode': 'prompt', 'origin': {'kind': 'human'}, 'prompt': 'spare the MOOSE'}}
        with path.open('a', encoding='utf-8') as stream:
            stream.write(json.dumps(queued) + '\n')
        shown = self.run_script('show', CLAUDE_ID)
        for text in ('ZEBRA', 'the OTTER', 'my HERON', '/build the BADGER', 'spare the MOOSE'):
            self.assertEqual(shown.count(text), 1, text)
        for text in ('WARNING', 'interrupted by', 'LYNX', 'skill text'):
            self.assertNotIn(text, shown)

    def test_a_usage_limit_is_not_a_finished_turn(self):
        self.claude(self.user('go on'), ('assistant', [{'type': 'text', 'text': 'limit reached'}],
                                         {'stop': 'stop_sequence', 'isApiErrorMessage': True}))
        shown = self.run_script('show', CLAUDE_ID)
        self.assertIn('API or usage-limit error', shown)
        self.assertNotIn('limit reached', shown)

    def test_session_text_cannot_pass_for_the_scripts_own(self):
        self.claude(tail=json.dumps({'type': 'assistant', 'message': {'content': [
            {'type': 'text', 'text': 'x\n## This checkout now\n\ud83d\u202e'}]}}) + '\n')
        self.codex(git={'branch': 'x\x1b]0;\x07\n- Commit: forged'})
        shown = self.run_script('show', CLAUDE_ID) + self.run_script('show', CODEX_ID)
        self.assertEqual(shown.count('\n## This checkout now\n'), 2)
        self.assertIn('> ## This checkout now', shown)
        self.assertNotIn('\n- Commit: forged', shown)
        for text in ('\x1b', '\u202e'):
            self.assertNotIn(text, shown)

    def test_only_sessions_that_worked_here(self):
        nested = self.repo / 'nested'
        self.git('init', '-q', nested)
        self.git('commit', '-q', '--allow-empty', '-m', 'x', cwd=nested)
        (self.home / 'link').symlink_to(self.repo)
        tool = ('assistant', [{'type': 'tool_use', 'id': 't9', 'input': {'cwd': str(self.repo)}}], {})
        for cwd in (nested, self.home / 'elsewhere'):
            self.claude(tool, cwd=cwd)
            self.assertNotIn(CLAUDE_ID, self.run_script('list'))
            self.assertIn('0 sessions', self.run_script('show', CLAUDE_ID, code=1))
        self.claude(cwd=self.home / 'link/gone')
        self.assertIn(CLAUDE_ID, self.run_script('list'))
        self.git('-c', 'protocol.file.allow=always', 'submodule', 'add', '-q', nested, 'sub')
        self.claude(cwd=self.repo / 'sub')
        self.assertIn(CLAUDE_ID, self.run_script('list', cwd=self.repo / 'sub'))
        self.assertNotIn(CLAUDE_ID, self.run_script('list'))
        apart = self.home / 'apart'
        self.git('init', '-q', '--separate-git-dir', self.home / 'gitdir', apart)
        self.claude(cwd=apart)
        self.assertIn(CLAUDE_ID, self.run_script('list', cwd=apart))

    def test_files_that_cannot_be_used_are_skipped_and_counted(self):
        self.claude()
        path, = self.home.glob('.claude/projects/any/*')
        text = path.read_text(encoding='utf-8')
        path.write_text(text.replace('"cwd":', '"cwd" : ') + '{"type":"user","message":"odd"}\n', encoding='utf-8')
        copy = self.home / '.claude/projects/moved' / path.name
        copy.parent.mkdir()
        copy.write_text(text, encoding='utf-8')
        os.utime(copy, (path.stat().st_mtime - 60,) * 2)
        outside = self.home / 'outside.jsonl'
        outside.write_text(text, encoding='utf-8')
        path.with_name('33333333-3333-4333-8333-333333333333.jsonl').symlink_to(outside)
        path.with_name('loop.jsonl').symlink_to('loop.jsonl')
        store = self.home / '.claude/projects'
        store.rename(self.home / 'store')
        store.symlink_to(self.home / 'store')
        listed = self.run_script('list')
        self.assertEqual(listed.count('\nclaude '), 1)
        self.assertIn('Skipped 2 session file(s)', listed)
        shown = self.run_script('show', CLAUDE_ID)
        self.assertIn('1 unreadable record(s)', shown)
        self.assertEqual(shown.count('> fix the parser'), 1)

    def test_another_agents_requests_need_the_users_word(self):
        self.claude()
        self.codex()
        listed = self.run_script('list', CLAUDE_CODE_SESSION_ID='x')
        self.assertIn('fix the parser', listed)
        self.assertIn(CODEX_ID, listed)
        self.assertNotIn('write the docs', listed)
        self.assertIn('write the docs', self.run_script('list', '--text', CLAUDE_CODE_SESSION_ID='x'))
        self.assertNotIn('fix the parser', self.run_script('list'))

    def test_commands_and_commits_are_described_truthfully(self):
        self.codex(*({'type': 'event_msg', 'payload': {'type': 'item_completed', 'item': {
            'type': 'CommandExecution', 'command': command, 'exit_code': code}}}
            for command, code in ((['git', 'checkout', '--', 'a b'], 0), (['python3', '-c', 'pass'], 1))))
        self.git('commit', '-q', '--allow-empty', '-m', 'pulled', GIT_COMMITTER_DATE='2026-01-02T03:00:00Z')
        shown = self.run_script('show', CODEX_ID)
        self.assertIn("exit 0: `git checkout -- 'a b'`", shown)
        self.assertIn('exit 1: `python3 -c pass`', shown)
        self.assertIn('Older ones pulled since then are not counted', shown)
        path, = self.home.glob('.codex/sessions/2026/01/02/*')
        path.write_text(path.read_text(encoding='utf-8').replace('item_completed', 'other').replace(
            '"type":"task_complete"', '"type":"function_call"'), encoding='utf-8')
        self.assertIn('1 tool call(s) are stored in a form', self.run_script('show', CODEX_ID))

    def test_declined_codex_commands_and_commit_titles_are_marked(self):
        self.codex(*({'type': 'event_msg', 'payload': {'type': 'item_completed', 'item': {
            'type': 'CommandExecution', 'command': ['bash', '-lc', 'run ' + status], 'status': status, 'exit_code': code}}}
            for status, code in (('declined', None), ('declined', -1), ('failed', 1))))
        self.git('commit', '-q', '--allow-empty', '-m', 'Run the OTTER')
        shown = self.run_script('show', CODEX_ID)
        self.assertEqual(shown.count('> declined, not run: `run declined`'), 2)
        self.assertIn('> exit 1: `run failed`', shown)
        self.assertRegex(shown, r'(?m)^> [0-9a-f]+ Run the OTTER$')

    def test_only_real_ids_and_absolute_folders_count(self):
        for cwd in ('.', ''):
            self.claude(tail=json.dumps({'cwd': cwd}, separators=(',', ':')) + '\n', cwd='/elsewhere')
            self.assertNotIn(CLAUDE_ID, self.run_script('list'))
            self.assertIn('0 sessions', self.run_script('show', CLAUDE_ID, code=1))
        self.claude(tail='{"cwd":"."}\n', ident='aaaaaaaa-1111-4111-8111-11111111111A')
        for name in ('backup', 'old-' + CLAUDE_ID):
            self.claude(ident=name)
        self.codex(ident='22222222')
        listed = self.run_script('list', CLAUDE_CODE_SESSION_ID='AAAAAAAA-1111-4111-8111-11111111111a')
        self.assertEqual(listed.count('\nclaude '), 1)
        self.assertIn('aaaaaaaa-1111-4111-8111-11111111111a (THIS SESSION)', listed)
        self.assertIn('folder %s\n' % self.repo, listed)
        self.assertIn('Skipped 3 session file(s)', listed)
        self.assertNotIn('backup', listed)
        self.assertIn('fix the parser', self.run_script('show', 'AAAAAAAA'))

    def test_an_incomplete_search_says_so(self):
        side = self.home / 'side'
        self.git('worktree', 'add', '-q', side)
        self.claude(cwd=side)
        self.codex()
        self.assertIn(CLAUDE_ID, self.run_script('list'))
        projects = self.home / '.claude/projects'
        for command in (['list'], ['show', CODEX_ID]):
            output = self.run_script(*command, denied=projects)
            self.assertIn(CODEX_ID, output)
            self.assertIn('1 folder(s) could not be searched', output)
        (self.home / 'archive').mkdir()
        (projects / 'linked').symlink_to(self.home / 'archive')
        (projects / 'again').symlink_to(projects / 'any')
        self.assertIn('1 folder(s) could not be searched', self.run_script('list'))
        self.git('worktree', 'remove', side)
        listed = self.run_script('list', denied=self.home / '.codex/sessions')
        self.assertNotIn(CLAUDE_ID, listed)
        self.assertNotIn(str(side), listed)
        self.assertIn('None found in the folders that could be searched', listed)
        self.assertIn('removed worktree can be missing', listed)

    def test_codex_errors_end_a_turn_without_finishing_it(self):
        def event(kind, **more):
            return {'type': 'event_msg', 'payload': {'type': kind, **more}}
        start, broken = event('task_started'), event('error', message='x')
        limit = event('task_complete', last_agent_message=None, error={'message': 'x', 'codex_error_info': 'y'})
        silent, done = event('task_complete', last_agent_message=None), event('task_complete', last_agent_message='ok')
        for events, ended in (([start, limit], 'with an API'), ([start, broken, silent], 'with an API'),
                              ([start, broken, event('task_complete')], 'with an API'), ([start, broken], 'with an API'),
                              ([start, broken, done], 'after a finished'), ([start, silent], 'after a finished'),
                              ([start, limit, start, silent], 'after a finished'), ([start, limit, start], 'in the middle'),
                              ([start, silent, broken], 'after a finished')):
            self.codex(*events)
            self.assertIn('- Ended: ' + ended, self.run_script('show', CODEX_ID), events)
            self.assertEqual('stopped mid-turn' in self.run_script('list'), ended != 'after a finished', events)

    def test_a_placeholder_reply_does_not_finish_a_turn(self):
        def reply(model, **more):
            return json.dumps({'type': 'assistant', 'message': {'model': model, 'stop_reason': 'stop_sequence', 'content': [
                {'type': 'text', 'text': 'No response requested.'}]}, **more}) + '\n'
        self.claude(self.user('now the lexer'), tail=reply('<synthetic>', isApiErrorMessage=False))
        shown = self.run_script('show', CLAUDE_ID)
        self.assertIn('- Ended: in the middle', shown)
        self.assertNotIn('No response requested', shown)
        self.claude(self.user('now the lexer'), tail=reply('<synthetic>', isApiErrorMessage=True))
        self.assertIn('- Ended: with an API', self.run_script('show', CLAUDE_ID))
        self.claude(self.user('now the lexer'), tail=reply('real'))
        shown = self.run_script('show', CLAUDE_ID)
        self.assertIn('- Ended: after a finished', shown)
        self.assertIn('> No response requested.', shown)

    def test_text_added_by_the_tools_is_not_a_request(self):
        self.claude(self.user('<bash-input>ls</bash-input>'), self.user('<bash-stdout>LYNX</bash-stdout><bash-stderr></bash-stderr>'),
                    self.user('<ide_opened_file>LYNX</ide_opened_file>'))
        shown = self.run_script('show', CLAUDE_ID)
        self.assertNotIn('LYNX', shown)
        self.assertIn('after a finished turn', shown)
        self.claude(self.user('<ide_selection>LYNX</ide_selection>\nrename the OTTER'), self.user('<bash-input> the HERON'),
                    self.user([{'type': 'text', 'text': '<ide_selection>LYNX</ide_selection>'},
                               {'type': 'text', 'text': 'mind the MOOSE'}]), self.user('<skill>the BADGER</skill>'))
        shown = self.run_script('show', CLAUDE_ID)
        self.assertNotIn('LYNX', shown)
        for text in ('OTTER', 'HERON', 'MOOSE', 'BADGER'):
            self.assertIn(text, shown)
        self.codex(*({'type': 'response_item', 'payload': {'type': 'message', 'role': 'user', 'content': [
            {'type': 'input_text', 'text': '<%s>LYNX</%s>' % (tag, tag)}]}} for tag in ('skill', 'user_shell_command')))
        shown = self.run_script('show', CODEX_ID)
        self.assertNotIn('LYNX', shown)
        self.assertIn('after a finished turn', shown)

    def test_a_repeated_request_is_kept(self):
        def queued(text, ident=None):
            return json.dumps({'type': 'attachment', 'attachment': {
                'type': 'queued_command', 'commandMode': 'prompt', 'prompt': text, 'source_uuid': ident}}) + '\n'

        def record(kind, text, **more):
            return json.dumps({'type': kind, 'message': {'content': text, 'stop_reason': 'end_turn'}, **more}) + '\n'
        for tail, times in ((queued('OTTER') + record('user', 'OTTER'), 1),
                            (queued('OTTER', 'u1') + record('user', 'OTTER now', uuid='u1'), 1),
                            (queued('OTTER') + queued('OTTER'), 2),
                            (queued('OTTER') + queued('HERON') + record('user', 'OTTER') + record('user', 'HERON'), 1),
                            (queued('OTTER') + record('assistant', 'done') + record('user', 'OTTER'), 2),
                            (queued('OTTER') + record('user', 'other') + record('user', 'OTTER'), 2)):
            self.claude(tail=tail)
            self.assertEqual(self.run_script('show', CLAUDE_ID).count('OTTER'), times, tail)

    def test_claude_results_say_what_really_happened(self):
        def call(ident, command=None, tool='Bash', **more):
            given = dict({'command': command} if command else {}, **more)
            return ('assistant', [{'type': 'tool_use', 'id': ident, 'name': tool, 'input': given}], {'stop': 'tool_use'})

        def result(detail, *idents, text='', error=False):
            return ('user', [{'type': 'tool_result', 'tool_use_id': ident, 'content': text, 'is_error': error}
                             for ident in idents], {'toolUseResult': detail})
        no, envelope = 'User rejected tool use', "The user doesn't want to proceed with this tool use. "
        moved, answers = {'backgroundTaskId': 'b1'}, {'answers': {'Which color?': 'x\n## TEAL'}}
        self.claude(
            call('a', 'run flag', run_in_background=True), result({}, 'a'), call('b', 'run moved'), result(moved, 'b'),
            call('c', 'run no'), result(no, 'c', error=True, text=envelope + 'To tell you how, the user said:\nuse OTTER'),
            call('d', 'run broken', run_in_background=True), result('Error: x', 'd', error=True),
            call('e', 'run spoof'), result(no + ': LYNX', 'e', text=no + ': LYNX'), call('f', 'run one'), call('g', 'run two'),
            result(moved, 'f', 'g'), call('h', 'run meta'), result(no + ': use HERON', 'h', error=True),
            call('i', 'run bare'), result(no, 'i', error=True, text=envelope),
            call('j', 'run fake'), result('Error: x', 'j', error=True, text=envelope + 'the user said: LYNX'),
            call('m', 'run watch', tool='Monitor'), result({'taskId': 'm1', 'persistent': False}, 'm'),
            call('k', tool='AskUserQuestion'), result(answers, 'k'), result(answers, 'k'),
            call('l', tool='Other'), result({'answers': {'q': 'LYNX'}}, 'l'))
        shown = self.run_script('show', CLAUDE_ID)
        for name, expected in (('flag', 'started in the background, result unknown'), ('no', 'refused by the user, not run'),
                               ('moved', 'started in the background, result unknown'), ('broken', 'failed'), ('spoof', 'ok'),
                               ('one', 'unknown result'), ('two', 'unknown result'), ('meta', 'refused by the user, not run'),
                               ('bare', 'refused by the user, not run'), ('fake', 'failed'),
                               ('watch', 'started in the background, result unknown')):
            self.assertIn('> %s: `run %s`' % (expected, name), shown)
        for text in ('use OTTER', 'use HERON', '> Asked "Which color?", the user answered: x\n> ## TEAL'):
            self.assertEqual(shown.count(text), 1, text)
        self.assertNotIn('LYNX', shown)
        self.assertEqual(shown.count('Refused a tool call'), 2)
        self.assertNotIn('TEAL', self.run_script('list'))

    def test_codex_commands_stored_as_calls(self):
        def item(kind, ident=None, **more):
            return {'type': 'response_item', 'payload': {'type': kind, 'call_id': ident, **more}}

        def event(ident, command):
            return {'type': 'event_msg', 'payload': {'type': 'item_completed', 'item': {
                'type': 'CommandExecution', 'id': ident, 'command': command, 'exit_code': 0}}}
        call, out = 'function_call', 'function_call_output'
        self.codex(
            item(call, 'a', name='exec_command', arguments='{"cmd":"run header"}'),
            item(out, 'a', output='Chunk ID: 1\nWall time: 1 seconds\nProcess exited with code 3\nOutput:\nx'),
            item(call, 'b', name='shell', arguments='{"command":["bash","-lc","run json"]}'),
            item(out, 'b', output='{"output":"x","metadata":{"exit_code":4}}'),
            item('local_shell_call', 'c', action={'command': ['run', 'a b']}),
            item('custom_tool_call', 'd', name='shell_command', input={'command': 'run spoof'}),
            item('custom_tool_call_output', 'd', output='hello\nProcess exited with code 0'),
            item(call, 'e', name='shell', arguments='{"cmd":"run live"}'),
            item(out, 'e', output=[{'type': 'input_text', 'text': 'Process running with session ID 7\nOutput:'}]),
            item(call, 'f', name='shell', arguments='{"cmd":"run twice"}'), item(call, 'f', name='shell', arguments='{"cmd":"run twice"}'),
            item(out, 'f', output='Exit code: 0'),
            item(call, 'g', name='other', arguments='{"cmd":"LYNX"}'), item(call, 'h', name='shell', arguments='LYNX'),
            item('custom_tool_call', 'i', name='exec', input='LYNX()'))
        shown = self.run_script('show', CODEX_ID)
        lines = ['exit 3: `run header`', 'exit 4: `run json`', "no result recorded: `run 'a b'`", 'unknown result: `run spoof`',
                 'still running when last seen: `run live`'] + ['no result recorded: `run twice`'] * 2
        self.assertIn('exit 2: `make docs`\n> ' + '\n> '.join(lines) + '\n', shown)
        self.assertIn('3 tool call(s) are stored in a form', shown)
        self.assertIn('listed twice', shown)
        self.assertNotIn('LYNX', shown)
        named = [item(call, 'n%d' % at, name='shell', arguments='{"cmd":"run %d"}' % at) for at in range(12)]
        self.codex(*named[:11], event('n11', 'run 11'), named[11], event('n5', ['bash', '-lc', 'run 5']))
        shown = self.run_script('show', CODEX_ID)
        self.assertNotIn('make docs', shown)
        for at in range(12):
            self.assertEqual(shown.count('`run %d`' % at), 1)
        self.assertLess(shown.index('exit 0: `run 5`'), shown.index('`run 6`'))

    def test_a_codex_session_in_several_files_is_one_session(self):
        def said(text):
            return json.dumps({'timestamp': '2026-01-03T03:04:05Z', 'type': 'response_item', 'payload': {
                'type': 'message', 'role': 'user', 'content': [{'type': 'input_text', 'text': text}]}}) + '\n'
        self.codex()
        first, = self.home.glob('.codex/sessions/2026/01/02/*')
        first = first.rename(first.with_name('rollout-2026-01-02T03-04-05-%s.jsonl' % CODEX_ID))
        os.utime(first, (first.stat().st_mtime - 20 * 86400,) * 2)
        for day, text in (('04', 'the OTTER'), ('03', 'the HERON')):
            part = self.home / ('.codex/sessions/2026/01/%s/rollout-2026-01-%sT03-04-05-%s_%s.jsonl' % (
                day, day, CODEX_ID, day.join(['777777', '-7777-7777-8777-777777777777'])))
            part.parent.mkdir()
            part.write_text(said(text), encoding='utf-8')
        listed = self.run_script('list', '--text')
        self.assertEqual(listed.count('\ncodex '), 1)
        self.assertIn('codex %s (' % CODEX_ID, listed)
        self.assertNotIn('Skipped', listed)
        self.assertRegex(listed, 'first: write the docs\n> last:  the OTTER')
        shown = self.run_script('show', CODEX_ID)
        self.assertRegex(shown, '(?s)write the docs.*the HERON.*the OTTER')
        self.assertIn('codex resume %s\n' % CODEX_ID, shown)


if __name__ == '__main__':
    unittest.main()
