import importlib.machinery
import importlib.util
import json
import io
import os
from contextlib import redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
import shutil
import sqlite3
import subprocess
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

loader = importlib.machinery.SourceFileLoader(
    'aitop', str(Path(__file__).resolve().parents[1] / 'aitop'))
spec = importlib.util.spec_from_loader(loader.name, loader)
status = importlib.util.module_from_spec(spec)
loader.exec_module(status)


def bus(*items, warnings=()):
    return subprocess.CompletedProcess([], 0, json.dumps(dict(
        aibus='0.1.0', schema=1, now=2000, items=list(items), warnings=list(warnings))))


class AibusTests(unittest.TestCase):
    def read(self, listing):
        with patch.object(status.shutil, 'which', return_value='/bin/aibus'), \
             patch.object(status.subprocess, 'run', return_value=listing) as call:
            result = status.aibus_rows(2000)
        self.assertEqual(call.call_args.args[0], ['/bin/aibus', 'ls', '--json', '--reader', 'aitop'])
        return result

    def test_missing_aibus_is_silent(self):
        with patch.object(status.shutil, 'which', return_value=None), \
             patch.object(status.subprocess, 'run') as call:
            self.assertEqual(status.aibus_rows(0), ([], []))
        call.assert_not_called()

    def test_ok_entries_wait_behind_l(self):
        # A daily check that reported ok stayed on screen all day with that morning's text.
        rows, _ = self.read(bus(dict(source='mac', id='todo-due', state='ok', status='ok', updated=1990),
                                dict(source='mac', id='slow-log', state='warn', status='warn', updated=1990),
                                dict(source='mac', id='stuck', state='ok', status='late', updated=1000)))
        shown = lambda v: sorted(r['id'] for r in status.tui_visible(rows, v))
        self.assertEqual(shown(view()), ['slow-log', 'stuck'])
        self.assertEqual(shown(view(show_all=True)), ['slow-log', 'stuck', 'todo-due'])
        out = io.StringIO()
        with redirect_stdout(out):
            status.render(rows, False, False, 2000)
        self.assertIn('| 2 shown | 1 hidden (-l) ===', out.getvalue())
        self.assertNotIn('todo-due', out.getvalue())

    def test_entries_become_rows_by_source(self):
        rows, warnings = self.read(bus(
            dict(source='mcp', id='m1', ai='claude', title='wiki MCP', state='running',
                 status='running', pid=10, started=1000, updated=1000),
            dict(source='xverify', id='run-1', ai='codex', state='running', status='running',
                 pid=11, started=1900, updated=1990, progress=[3, 4], now='codex exec',
                 links=dict(report='/tmp/r.md'), host='mac'),
            dict(source='mac', id='slow-log', state='warn', status='late', interval=300,
                 started=0, updated=1000, now='swap 1G'),
            dict(source='mac', id='todo', state='running', status='stopped', pid=12, started=10, updated=10),
            dict(source='xverify', id='run-0', state='finished', status='finished', exit_code=0,
                 started=100, updated=200, now='done'),
            dict(source='task', id='clash', status='ok'),
            dict(source='mcp', title='no id'),
            'not an object',
            warnings=['unreadable: /x.json']))
        by_id = {r['id']: r for r in rows}
        self.assertEqual(sorted(by_id), ['clash', 'm1', 'run-0', 'run-1', 'slow-log', 'todo'])
        self.assertEqual((by_id['m1']['kind'], by_id['m1']['state'], by_id['m1']['uptime']), ('mcp', 'running', 1000))
        self.assertTrue(by_id['m1']['quiet'])
        run = by_id['run-1']
        self.assertEqual((run['ai'], run['bus_ai'], run['progress'], run['progress_label']),
                         ('aibus', 'codex', 75.0, '3/4'))
        self.assertEqual((run['last_line'], run['links'], run['host']), ('codex exec', 'report /tmp/r.md', 'mac'))
        self.assertFalse(run['quiet'])
        self.assertEqual((by_id['slow-log']['state'], by_id['slow-log']['uptime']), ('late', None))
        self.assertEqual(by_id['todo']['state'], 'gone')  # a dead process stays in view
        self.assertEqual((by_id['run-0']['state'], by_id['run-0']['exit_code'], by_id['run-0']['uptime']),
                         ('finished', 0, None))
        self.assertEqual((by_id['clash']['kind'], by_id['clash']['ai'], by_id['clash']['bus_ai']),
                         ('aibus:task', 'aibus', ''))
        # The AI filter goes by the AI the entry reported.
        self.assertEqual([r['id'] for r in status.tui_visible(rows, view(ai='codex'))], ['run-1'])
        self.assertEqual(status.tui_detail(run, 120)[0][0][0].split()[:6], ['id', 'run-1', 'kind', 'xverify', 'ai', 'codex'])
        self.assertEqual(warnings, ['aibus: unreadable: /x.json'])

    def test_failures_are_one_warning_not_a_crash(self):
        for listing in [FileNotFoundError(), subprocess.TimeoutExpired('aibus', 3),
                        subprocess.CalledProcessError(1, 'aibus'),
                        subprocess.CompletedProcess([], 0, 'not json'),
                        subprocess.CompletedProcess([], 0, '[]')]:
            with self.subTest(listing=listing), \
                 patch.object(status.shutil, 'which', return_value='/bin/aibus'), \
                 patch.object(status.subprocess, 'run', side_effect=[listing]
                              if isinstance(listing, Exception) else None, return_value=listing):
                rows, warnings = status.aibus_rows(0)
                self.assertEqual(rows, [])
                self.assertEqual(len(warnings), 1)

    def test_odd_values_are_skipped_not_shown_or_raised(self):
        rows, warnings = self.read(bus(
            dict(source='mcp', id='big', status='running', started=10 ** 400, pid=10 ** 400),
            dict(source='mcp', id='huge', status='running', progress=[10 ** 400, 1]),
            dict(source='mcp', id='bools', now=[], progress=[True, True], exit_code=True, status=True),
            dict(source='mcp', id='esc', status='\x1b[2J\x1b[Hrunning', host='a\x1b[2Jb'),
            dict(source='\x1b[2J', id='bad-source', status='running'),
            dict(source='mcp', id='gone', status='stopped', pid=99, started=1000),
            dict(source='mcp', id='zero', status='running', started=0, updated=0, now='hello'),
            warnings=[]))
        by_id = {r['id']: r for r in rows}
        self.assertEqual(sorted(by_id), ['big', 'bools', 'esc', 'gone', 'huge', 'zero'])
        self.assertEqual((by_id['zero']['uptime'], by_id['zero']['updated']), (2000, 0))  # 0 is a time, not missing
        self.assertIsNone(by_id['big']['uptime'])
        self.assertNotIn('progress', by_id['huge'])
        bools = by_id['bools']
        self.assertEqual((bools['state'], bools['exit_code'], bools.get('progress')), ('unknown', None, None))
        self.assertEqual((by_id['esc']['state'], by_id['esc']['host']), ('[2J[Hrunning', 'a[2Jb'))
        self.assertIsNone(by_id['gone']['uptime'])  # its process ended, so no uptime
        for listing in ['{"items":[],"warnings":null}', '{"items":[],"warnings":{}}']:
            with self.subTest(listing=listing):
                self.assertEqual(self.read(subprocess.CompletedProcess([], 0, listing)), ([], []))

    def test_sources_keep_their_names_and_filters(self):
        rows, _ = self.read(bus(dict(source='task', id='a', status='warn'),
                                dict(source='bus-task', id='b', status='warn'),
                                dict(source='bus-foo', id='c', status='warn'),
                                dict(source='bg-task', id='d', status='running')))
        self.assertEqual(len({r['kind'] for r in rows}), 4)
        lines = status.tui_screen(rows, [], 2000, view(), 120, 30)
        groups = [text(line).strip() for line in lines if line[0][0][1] == 'group']
        self.assertEqual(sorted(groups), ['bg-task', 'bus-foo', 'bus-task', 'task'])
        shown = status.tui_visible(rows, view(kind='bg-task'))
        self.assertEqual([r['id'] for r in shown], ['d'])
        with tempfile.TemporaryDirectory() as home, \
             patch.dict(os.environ, CLAUDE_CONFIG_DIR=home, CODEX_HOME=home), \
             patch.object(status, 'aibus_rows', return_value=(rows, [])):
            for kind, ids in [('bg-task', ['d']), ('task', ['a']), ('bus-foo', ['c'])]:
                with self.subTest(kind=kind):
                    _, found, _ = status.collect('both', Path('/x'), True, False, True, kind)
                    self.assertEqual([r['id'] for r in found], ids)

    def test_aibus_sources_sit_under_mcp_above_agent_work(self):
        rows = [status.row('claude', 'task', 'b1', 'p', 1990, 'running', 'cmd', mode='bg'),
                status.row('codex', 'xverify', 'r1', '', 1990, 'running', 'verify', source='xverify'),
                status.row('-', 'mac', 'slow', '', 1990, 'warn', 'slow-log', source='mac'),
                status.row('-', 'aibus:task', 'c', '', 1990, 'ok', 'clash', source='task'),
                status.row('claude', 'mcp', 'm1', '', 0, 'running', 'wiki', quiet=True, source='mcp'),
                status.row('claude', 'session', 's1', 'p', 1999, 'recent-output', 'work')]
        lines = status.tui_screen(rows, [], 2000, view(), 120, 30)
        groups = [text(line).strip() for line in lines if line[0][0][1] == 'group']
        self.assertEqual(groups, ['MCP', 'mac', 'task', 'xverify', 'Background Tasks', 'Sessions'])
        texts = [text(line) for line in lines]
        self.assertTrue(any(t[2:].startswith('! warn') for t in texts), texts)

    def test_the_table_lists_aibus_rows_first_like_the_live_view(self):
        rows = [status.row('claude', 'session', 's1', 'p', 1999, 'recent-output', 'work'),
                status.row('aibus', 'xverify', 'r1', '', 1990, 'running', 'verify', source='xverify'),
                status.row('claude', 'task', 'b1', 'p', 1990, 'running', 'cmd', mode='bg'),
                status.row('aibus', 'mcp', 'm1', '', 0, 'running', 'wiki', quiet=True, source='mcp'),
                status.row('aibus', 'mac', 'slow', '', 1990, 'warn', 'slow-log', source='mac')]
        output = io.StringIO()
        with redirect_stdout(output):
            status.render(rows, False, False, 2000)
        listed = [line.split()[2] for line in output.getvalue().splitlines()[3:]]
        self.assertEqual(listed, ['m1', 'slow', 'r1', 's1', 'b1'])


class ClaudeSessionTests(unittest.TestCase):
    def test_session_completion_survives_trailing_metadata_and_new_turn(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            project = Path('/work/project')
            logs = root / 'projects/-work-project'
            logs.mkdir(parents=True)
            path = logs / 'session-1.jsonl'
            entries = [dict(type='assistant', cwd=str(project), timestamp=100,
                            message=dict(stop_reason='end_turn')),
                       dict(type='custom-title', customTitle='Example'),
                       dict(type='system', subtype='stop_hook_summary')]
            path.write_text('\n'.join(map(json.dumps, entries)))
            reader = status.ClaudeReader(root)
            rows = reader.read(project, False, 110)
            self.assertEqual(len(rows), 1)
            self.assertEqual((rows[0]['kind'], rows[0]['state'], rows[0]['title']),
                             ('session', 'turn-complete', 'Example'))
            entries.append(dict(type='user', cwd=str(project), timestamp=111,
                                message=dict(content='Next turn')))
            path.write_text('\n'.join(map(json.dumps, entries)))
            rows = reader.read(project, False, 112)
            self.assertEqual(rows[0]['state'], 'recent-output')
            output = io.StringIO()
            with redirect_stdout(output):
                status.render(rows, False, False, 112)
            self.assertIn('\n\nAI ', output.getvalue())
            self.assertIn('NAME / TITLE', output.getvalue())
            self.assertIn('claude session', output.getvalue())


    def test_session_ended_by_api_error_is_failed_not_unknown(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            project = Path('/work/project')
            logs = root / 'projects/-work-project'
            logs.mkdir(parents=True)
            entries = [dict(type='user', cwd=str(project), timestamp=100, message=dict(content='Go')),
                       dict(type='assistant', timestamp=101, isApiErrorMessage=True,
                            message=dict(model='<synthetic>', stop_reason='refusal')),
                       dict(type='system', subtype='api_error')]
            (logs / 'session-1.jsonl').write_text('\n'.join(map(json.dumps, entries)))
            # Within a day: older ended sessions are left out before they are read.
            rows = status.ClaudeReader(root).read(project, False, 50000)
            self.assertEqual(rows[0]['state'], 'failed')
            output = io.StringIO()
            with redirect_stdout(output):
                status.render(rows, False, False, 50000)
            self.assertNotIn('claude session', output.getvalue())

    def test_session_the_user_stopped_is_stopped_until_they_write_again(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            project = Path('/work/project')
            logs = root / 'projects/-work-project'
            logs.mkdir(parents=True)

            def state(*contents):
                entries = [dict(type='user', cwd=str(project), timestamp=100 + n, message=dict(content=content))
                           for n, content in enumerate(('Go',) + contents)]
                (logs / 'session-1.jsonl').write_text('\n'.join(map(json.dumps, entries)))
                return status.ClaudeReader(root).read(project, False, 50000)[0]['state']

            stop = '[Request interrupted by user]'
            self.assertEqual(state([dict(type='text', text=stop)]), 'stopped')
            self.assertEqual(state(stop), 'stopped')
            self.assertEqual(state([dict(type='text', text='[Request interrupted by user for tool use]')]), 'stopped')
            self.assertEqual(state(stop, 'Go on'), 'unknown')
            self.assertEqual(state(stop + ' go on'), 'unknown')
            self.assertEqual(state([dict(type='text', text=stop), dict(type='text', text='Go on')]), 'unknown')
            self.assertEqual(state([]), 'unknown')

    def test_session_with_its_process_alive_and_turn_open_is_running(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            project = Path('/work/project')
            logs = root / 'projects/-work-project'
            logs.mkdir(parents=True)

            def read(last, now, live):
                entries = [dict(type='user', cwd=str(project), timestamp=100, message=dict(content='Go')), last]
                (logs / 'session-1.jsonl').write_text('\n'.join(map(json.dumps, entries)))
                with patch.object(status, 'claude_processes', return_value=live):
                    return status.ClaudeReader(root).read(project, False, now)[0]

            tool = dict(type='assistant', timestamp=101, message=dict(stop_reason='tool_use', content=[]))
            done = dict(type='assistant', timestamp=101, message=dict(stop_reason='end_turn', content=[]))
            # One long tool call keeps the transcript quiet past four minutes.
            row = read(tool, 1000, {'session-1': 50.0})
            self.assertEqual((row['state'], row['evidence']), ('running', 'local transcript + running session process'))
            self.assertEqual(read(tool, 120, {'session-1': 50.0})['state'], 'running')
            self.assertEqual(read(tool, 1000, {'other': 50.0})['state'], 'unknown')
            self.assertEqual(read(tool, 1000, None)['state'], 'unknown')
            self.assertEqual(read(done, 1000, {'session-1': 50.0})['state'], 'turn-complete')

    def test_session_ending_on_a_line_longer_than_the_tail_read_still_shows(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            project = Path('/work/project')
            logs = root / 'projects/-work-project'
            logs.mkdir(parents=True)

            def read(*entries, live=None):
                (logs / 'session-1.jsonl').write_text(''.join(
                    json.dumps(e, separators=(',', ':')) + '\n' for e in entries))
                with patch.object(status, 'claude_processes', return_value=live):
                    return [r for r in status.ClaudeReader(root).read(project, False, 400) if r['kind'] == 'session']

            user = dict(type='user', cwd=str(project), timestamp=100, slug='big-write', message=dict(content='Go'))
            # A Write call holding more than READ_CAP is the last record while the file is written.
            write = dict(isSidechain=False, message=dict(role='assistant', stop_reason='tool_use', content=[dict(
                type='tool_use', id='t1', name='Write', input=dict(file_path='/work/project/big.txt',
                                                                   content='x' * (status.READ_CAP + 1)))]),
                         type='assistant', timestamp=101, cwd=str(project))
            rows = read(user, write, live={'session-1': 50.0})
            self.assertEqual([(r['state'], r['title'], r['updated']) for r in rows], [('running', 'big-write', 101)])
            self.assertEqual([r['state'] for r in read(user, write)], ['unknown'])
            # A pasted image is followed by small records that are not messages.
            image = dict(type='user', timestamp=200, message=dict(role='user', content=[
                dict(type='image', source=dict(type='base64', data='A' * (status.READ_CAP + 1))),
                dict(type='text', text='look')]))
            done = dict(type='assistant', timestamp=101, message=dict(stop_reason='end_turn', content=[]))
            rows = read(user, done, image, dict(type='api-request', timestamp=201), live={'session-1': 50.0})
            self.assertEqual([(r['state'], r['updated']) for r in rows], [('running', 200)])

    def test_a_scheduled_prompt_starts_a_turn_and_other_meta_records_do_not(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            project = Path('/work/project')
            logs = root / 'projects/-work-project'
            logs.mkdir(parents=True)

            def state(*entries, now=320, live=None):
                (logs / 'session-1.jsonl').write_text('\n'.join(map(json.dumps, entries)))
                with patch.object(status, 'claude_processes', return_value=live):
                    return status.ClaudeReader(root).read(project, False, now)[0]['state']

            user = dict(type='user', cwd=str(project), timestamp=100, message=dict(content='Go'))
            done = dict(type='assistant', timestamp=101, message=dict(stop_reason='end_turn', content=[]))
            fired = ClaudeCronTests.fired(300, '예약')
            self.assertEqual(state(user, done, *fired, live={'session-1': 50.0}), 'running')
            self.assertEqual(state(user, done, *fired), 'recent-output')
            self.assertEqual(state(user, done, *fired, dict(type='assistant', timestamp=310, message=dict(
                stop_reason='end_turn', content=[])), live={'session-1': 50.0}), 'turn-complete')
            note = dict(type='user', timestamp=300, isMeta=True, message=dict(role='user', content='<note>'))
            self.assertEqual(state(user, done, note, live={'session-1': 50.0}), 'turn-complete')


class ClaudeAgentTests(unittest.TestCase):
    def agent(self, directory, lines, now=None, meta=None):
        path = Path(directory) / 'agent-a1.jsonl'
        path.write_text(''.join(json.dumps(line) + '\n' for line in lines))
        if meta:
            path.with_suffix('.meta.json').write_text(json.dumps(meta))
        os.utime(path, (1000, 1000))
        return status.ClaudeReader(Path(directory)).agent(path, 'cwd', now or 1100, 'parent')

    def use(self, name, **given):
        return dict(type='assistant', timestamp=950, message=dict(
            content=[dict(type='tool_use', name=name, input=given)]))

    def test_running_agent_counts_from_its_first_record_and_shows_its_latest_call(self):
        with tempfile.TemporaryDirectory() as directory:
            row = self.agent(directory, [
                dict(type='user', timestamp=900, message=dict(content='go')),
                self.use('Read', file_path='/a/first.md'),
                self.use('Bash', description='build it', command='make'),
            ])
        self.assertEqual(row['state'], 'recent-output')
        self.assertEqual(row['uptime'], 200)
        self.assertEqual(row['last_line'], 'build it')

    def test_tool_without_a_description_names_its_target(self):
        with tempfile.TemporaryDirectory() as directory:
            row = self.agent(directory, [self.use('Read', file_path='/a/b/notes.md')])
        self.assertEqual(row['last_line'], 'Read notes.md')

    def test_finished_agent_keeps_its_run_time_and_clears_activity(self):
        with tempfile.TemporaryDirectory() as directory:
            row = self.agent(directory, [
                dict(type='user', timestamp=900, message=dict(content='go')),
                self.use('Bash', description='build it'),
            ], now=5000, meta=dict(finished=True))
        self.assertEqual(row['state'], 'finished')
        self.assertEqual(row['uptime'], 100)
        self.assertEqual(row['last_line'], '')

    def test_agent_without_timestamps_has_no_uptime(self):
        with tempfile.TemporaryDirectory() as directory:
            row = self.agent(directory, [dict(type='user', message=dict(content='go'))])
        self.assertIsNone(row['uptime'])

    def notice(self, task, told, at=950):
        return json.dumps(dict(type='queue-operation', operation='enqueue', sessionId='s1', timestamp=at, content=(
            f'<task-notification>\n<task-id>{task}</task-id>\n<tool-use-id>t1</tool-use-id>\n'
            f'<status>{told}</status>\n<summary>Agent "x" ended</summary>\n</task-notification>')))

    def test_agent_stopped_by_its_session_reads_the_parent_notice(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            parent = root / 's1.jsonl'
            agents = root / 's1/subagents'
            agents.mkdir(parents=True)
            path = agents / 'agent-a1.jsonl'
            path.write_text(json.dumps(dict(type='user', timestamp=900, message=dict(content='go'))) + '\n')
            os.utime(path, (1000, 1000))
            read = lambda: status.ClaudeReader(root).agent(path, 'cwd', 5000, 's1')
            parent.write_text(json.dumps(dict(type='user', message=dict(content='start'))) + '\n')
            self.assertEqual(read()['state'], 'unknown')
            # A line still being written does not count until its newline lands.
            line = self.notice('a1', 'killed')
            with parent.open('a') as stream:
                stream.write(self.notice('a2', 'completed') + '\n' + line[:40])
            self.assertEqual(read()['state'], 'unknown')
            with parent.open('a') as stream:
                stream.write(line[40:] + '\n')
            row = read()
            self.assertEqual((row['state'], row['evidence']), ('stopped', 'parent session task notification'))
            self.assertEqual(row['last_line'], '')
            self.assertEqual(status.task_notices(parent), {'a2': ('completed', 950), 'a1': ('killed', 950)})
            # The record the stop leaves can land just after the notice; it is not a resume.
            with path.open('a') as stream:
                stream.write(json.dumps(dict(type='user', timestamp=950.003, message=dict(
                    content=[dict(type='text', text='[Request interrupted by user]')]))) + '\n')
            self.assertEqual(read()['state'], 'stopped')
            # Resumed five seconds later: the message it was sent puts it back to work.
            with path.open('a') as stream:
                stream.write(json.dumps(dict(type='user', timestamp=955, message=dict(
                    content='The coordinator sent a message: go on'))) + '\n')
                stream.write(json.dumps(self.use('Bash', description='again')) + '\n')
            os.utime(path, (4995, 4995))
            row = read()
            self.assertEqual((row['state'], row['last_line']), ('recent-output', 'again'))
            # Stopped again: the newer notice wins.
            with parent.open('a') as stream:
                stream.write(self.notice('a1', 'killed', at=4996) + '\n')
            self.assertEqual(read()['state'], 'stopped')

    def test_an_interrupted_agent_is_stopped_without_a_notice_until_it_resumes(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            agents = root / 's1/subagents'
            agents.mkdir(parents=True)
            path = agents / 'agent-a1.jsonl'
            path.write_text(json.dumps(self.use('Bash', description='lint')) + '\n' + json.dumps(
                dict(type='user', timestamp=950, message=dict(content=[
                    dict(type='text', text='[Request interrupted by user for tool use]')]))) + '\n')
            os.utime(path, (1000, 1000))
            read = lambda: status.ClaudeReader(root).agent(path, 'cwd', 5000, 's1')
            row = read()
            self.assertEqual((row['state'], row['last_line']), ('stopped', ''))
            with path.open('a') as stream:
                stream.write(json.dumps(dict(type='user', timestamp=960, message=dict(content='go on'))) + '\n')
            os.utime(path, (1000, 1000))
            self.assertEqual(read()['state'], 'unknown')

    def test_what_the_user_wrote_about_an_interrupt_is_no_interrupt(self):
        for text, stopped in (('[Request interrupted by user]', True), ('[Request interrupted by user for tool use]', True),
                              ('[Request interrupted, translate this]', False),
                              ('[Request interrupted by user] go on', False)):
            for content in (text, [dict(type='text', text=text)]):
                with self.subTest(content=content):
                    self.assertEqual(status.interrupted(dict(type='user', message=dict(content=content))), stopped)

    def test_attachments_that_fill_the_tail_do_not_hide_the_last_message(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            agents = root / 's1/subagents'
            agents.mkdir(parents=True)
            path = agents / 'agent-a1.jsonl'
            stop = json.dumps(dict(type='user', message=dict(content='[Request interrupted by user]'))) + '\n'
            for size, count in ((530, 2), (530, 5), (1500, 1), (100, 0)):
                extra = json.dumps(dict(type='attachment', attachment='x' * size)) + '\n'
                path.write_text('{"type": "system"}\n' * 200 + stop + extra * count)
                os.utime(path, (4990, 4990))
                status.CACHE.clear()
                with self.subTest(size=size, count=count), patch.object(status, 'READ_CAP', 1024), \
                        patch.object(status, 'LONG_LINE_CAP', 2048):
                    self.assertEqual(status.ClaudeReader(root).agent(path, 'cwd', 5000, 's1')['state'], 'stopped')

    def test_a_parent_notice_outranks_the_interrupt_record(self):
        for told, state in (('completed', 'finished'), ('failed', 'failed'), ('killed', 'stopped')):
            with self.subTest(told=told), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                agents = root / 's1/subagents'
                agents.mkdir(parents=True)
                path = agents / 'agent-a1.jsonl'
                path.write_text(json.dumps(dict(type='user', timestamp=940, message=dict(
                    content=[dict(type='text', text='[Request interrupted by user]')]))) + '\n')
                os.utime(path, (1000, 1000))
                (root / 's1.jsonl').write_text(self.notice('a1', told) + '\n')
                self.assertEqual(status.ClaudeReader(root).agent(path, 'cwd', 5000, 's1')['state'], state)

    def test_an_explicit_notice_outranks_a_completed_turn(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            agents = root / 's1/subagents'
            agents.mkdir(parents=True)
            path = agents / 'agent-a1.jsonl'
            path.write_text(json.dumps(dict(type='assistant', timestamp=900, message=dict(
                stop_reason='end_turn', content=[dict(type='text', text='done')]))) + '\n')
            os.utime(path, (1000, 1000))
            read = lambda: status.ClaudeReader(root).agent(path, 'cwd', 5000, 's1')
            self.assertEqual(read()['state'], 'turn-complete')
            (root / 's1.jsonl').write_text(self.notice('a1', 'killed') + '\n')
            self.assertEqual(read()['state'], 'stopped')

    def test_parent_notices_skip_other_records_and_restart_on_a_new_file(self):
        with tempfile.TemporaryDirectory() as directory:
            parent = Path(directory) / 's1.jsonl'
            quoted = dict(type='user', message=dict(content=self.notice('a1', 'killed')))
            parent.write_text(json.dumps(quoted) + '\n' + self.notice('a1', 'completed') + '\n')
            self.assertEqual(status.task_notices(parent), {'a1': ('completed', 950)})
            parent.unlink()
            parent.write_text(self.notice('a3', 'failed', at='2026-11-15T06:54:02.526Z') + '\n')
            self.assertEqual(status.task_notices(parent), {'a3': ('failed', 1794725642.526)})
            self.assertEqual(status.task_notices(Path(directory) / 'missing.jsonl'), {})

    def test_a_notice_time_too_large_for_a_float_reads_as_unknown(self):
        with tempfile.TemporaryDirectory() as directory:
            parent = Path(directory) / 's1.jsonl'
            parent.write_text(self.notice('a1', 'completed', at=10**400) + '\n')
            self.assertEqual(status.task_notices(parent), {'a1': ('completed', 0)})

    def test_a_line_still_being_written_is_read_again_only_once_the_file_grows(self):
        with tempfile.TemporaryDirectory() as directory:
            parent = Path(directory) / 's1.jsonl'
            line = self.notice('a1', 'killed')
            parent.write_text(self.notice('a2', 'completed') + '\n' + line[:40])
            self.assertEqual(status.task_notices(parent), {'a2': ('completed', 950)})
            with patch.object(Path, 'open', side_effect=AssertionError('read again')):
                self.assertEqual(status.task_notices(parent), {'a2': ('completed', 950)})
            with parent.open('a') as stream:
                stream.write(line[40:] + '\n')
            self.assertEqual(status.task_notices(parent), {'a2': ('completed', 950), 'a1': ('killed', 950)})


class MouseTests(unittest.TestCase):
    def test_old_mouse_abi_takes_wheel_down_from_position_reports(self):
        old = SimpleNamespace(BUTTON4_PRESSED=0x80000, ALL_MOUSE_EVENTS=0x7ffffff,
                              REPORT_MOUSE_POSITION=0x8000000)
        self.assertEqual(status.mouse_buttons(old), (0xfffffff, 0x80000, 0x8000000))

    def test_new_mouse_abi_keeps_button_five(self):
        new = SimpleNamespace(BUTTON4_PRESSED=0x10000, BUTTON5_PRESSED=0x200000,
                              ALL_MOUSE_EVENTS=0xfffffff, REPORT_MOUSE_POSITION=0x10000000)
        self.assertEqual(status.mouse_buttons(new), (0xfffffff, 0x10000, 0x200000))


class ClaudeTaskTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which('lsof'), 'lsof is unavailable')
    def test_live_lsof_does_not_count_a_reader_as_a_running_task(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / 'job.output'
            output.write_text('test output')
            with output.open('r'):
                with output.open('a'):
                    self.assertEqual(status.held_open([output.resolve()]), {str(output.resolve())})
                self.assertEqual(status.held_open([output.resolve()]), set())

    def test_states_titles_and_live_check(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            project = root / 'projects/-work-project'
            tasks = root / 'tmp/-work-project/session-1/tasks'
            project.mkdir(parents=True)
            tasks.mkdir(parents=True)
            outputs = {'done': 'ok\n\n[exited with code 0]\n', 'bad': 'x\n[exited with code 2]',
                       'cut': 'remove?\n[killed]\n', 'live': 'step 1\n', 'lost': 'step 1\n',
                       'fg': 'foreground\n'}
            for name, text in outputs.items():
                (tasks / (name + '.output')).write_text(text)
            entries = []
            for name in ['done', 'bad', 'cut', 'live', 'lost']:
                given = dict(command='sleep 9', run_in_background=True)
                if name == 'live':
                    given['description'] = '변환'
                entries += [dict(type='assistant', timestamp=1999999900, message=dict(content=[dict(
                                type='tool_use', id='t-' + name, name='Bash', input=given)])),
                            dict(type='user', message=dict(content=[dict(
                                type='tool_result', tool_use_id='t-' + name,
                                content=f'Command running in background with ID: {name}. Output is ...')]))]
            (project / 'session-1.jsonl').write_text('\n'.join(json.dumps(e, ensure_ascii=False) for e in entries))
            live = str((tasks / 'live.output').resolve())
            with patch.object(status, 'TASK_ROOT', root / 'tmp'), \
                 patch.object(status, 'held_open', return_value={live}) as held:
                rows = {r['id']: r for r in status.task_rows(project, 2000000000)}
            self.assertEqual(sorted(held.call_args.args[0]),
                             sorted((tasks / (n + '.output')).resolve() for n in ['fg', 'live', 'lost']))
            self.assertNotIn('fg', rows)
            self.assertEqual({k: r['state'] for k, r in rows.items()},
                             {'done': 'finished', 'bad': 'failed', 'cut': 'stopped',
                              'live': 'running', 'lost': 'stopped'})
            self.assertEqual((rows['live']['title'], rows['done']['title']), ('변환', '(no description)'))
            self.assertEqual(rows['live']['parent'], 'session-1')
            self.assertEqual(rows['live']['uptime'], 100)
            self.assertEqual((rows['done']['exit_code'], rows['bad']['exit_code']), (0, 2))
            self.assertIsNone(rows['cut']['exit_code'])
            output = io.StringIO()
            with redirect_stdout(output):
                status.render(list(rows.values()), False, True, 2000000000)
            self.assertIn('STATE ', output.getvalue())
            self.assertRegex(output.getvalue(), r'failed\(2\)\s+\S+\s+-\s+')
            self.assertRegex(output.getvalue(), r'finished\(0\)\s')
            self.assertRegex(output.getvalue(), r'stopped\s')
            output = io.StringIO()
            with redirect_stdout(output):
                status.render(list(rows.values()), False, False, 2000000000)
            self.assertIn('running', output.getvalue())
            self.assertNotIn('failed', output.getvalue())
            self.assertNotIn('finished', output.getvalue())
            with patch.object(status, 'TASK_ROOT', root / 'tmp'), \
                 patch.object(status, 'held_open', return_value=None):
                self.assertEqual(status.task_rows(project, 0, 'session-1')[3]['state'], 'unknown')

    def test_progress_marks_and_time_left(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            project = root / 'projects/-work-project'
            tasks = root / 'tmp/-work-project/session-1/tasks'
            project.mkdir(parents=True)
            tasks.mkdir(parents=True)
            outputs = {
                'count': '[1/4] a\n[2/4] b\n',
                'bar': 'pulling\r 10%\r 25.5%\r',
                'none': 'track 2/10, 11/04 at 90 % done\n',
                'over': '[5/4] x\n120%\n',
                'ended': '[3/4] c\n[exited with code 1]\n',
                'long': '[7/8] old\n' + 'x' * (status.PROGRESS_SPAN + 10) + '\n',
                'color': '\x1b[32mok\x1b[0m done\n\n',
            }
            for name, text in outputs.items():
                (tasks / (name + '.output')).write_text(text)
            entries = []
            for name in outputs:
                entries += [dict(type='assistant', timestamp=1999999900, message=dict(content=[dict(
                                type='tool_use', id='t-' + name, name='Bash',
                                input=dict(command='sleep 9', run_in_background=True))])),
                            dict(type='user', message=dict(content=[dict(
                                type='tool_result', tool_use_id='t-' + name,
                                content=f'Command running in background with ID: {name}. Output is ...')]))]
            (project / 'session-1.jsonl').write_text('\n'.join(map(json.dumps, entries)))
            live = {str((tasks / (n + '.output')).resolve()) for n in outputs if n != 'ended'}
            with patch.object(status, 'TASK_ROOT', root / 'tmp'), \
                 patch.object(status, 'held_open', return_value=live):
                rows = {r['id']: r for r in status.task_rows(project, 2000000000)}
            self.assertEqual((rows['count']['progress'], rows['count']['progress_label']), (50, '2/4'))
            self.assertEqual(rows['count']['left'], 100)
            self.assertEqual((rows['bar']['progress'], rows['bar']['progress_label']), (25.5, '25.5%'))
            for name in ['none', 'over', 'long']:
                self.assertIsNone(rows[name]['progress'], name)
            self.assertEqual((rows['ended']['state'], rows['ended']['progress'], rows['ended']['left']),
                             ('failed', 75, None))
            output = io.StringIO()
            with redirect_stdout(output):
                status.render(list(rows.values()), True, True, 2000000000)
            self.assertRegex(output.getvalue(), r'UPTIME\s+PROGRESS\s+LEFT\s+NAME')
            self.assertRegex(output.getvalue(), r'running\s+\S+\s+1m40s\s+50%\s+1m40s\s')
            self.assertRegex(output.getvalue(), r'failed\(1\)\s+\S+\s+-\s+75%\s+-\s')
            self.assertIn('progress=2/4', output.getvalue())
            # The last printed line skips blank lines, the end marker and colour codes.
            self.assertEqual(rows['count']['last_line'], '[2/4] b')
            self.assertEqual(rows['bar']['last_line'], '25.5%')
            self.assertEqual(rows['ended']['last_line'], '[3/4] c')
            self.assertEqual(rows['color']['last_line'], 'ok done')

    def test_lsof_distinguishes_writers_readers_and_failed_inspection(self):
        listing = 'p10\nf3\nar\nn/tmp/read-only.output\nf1\naw\nn/tmp/write.output\nf2\nau\nn/tmp/update.output\n'
        with patch.object(status.subprocess, 'run', return_value=
                          subprocess.CompletedProcess([], 0, listing, '')):
            self.assertEqual(status.held_open([Path('/tmp/write.output')]),
                             {'/tmp/write.output', '/tmp/update.output'})
        for result in [subprocess.CompletedProcess([], 2, '', ''),
                       subprocess.CompletedProcess([], 1, '', 'permission denied')]:
            with self.subTest(result=result), patch.object(status.subprocess, 'run', return_value=result):
                self.assertIsNone(status.held_open([Path('/tmp/write.output')]))
        with patch.object(status.subprocess, 'run', return_value=
                          subprocess.CompletedProcess([], 1, '', '')):
            self.assertEqual(status.held_open([Path('/tmp/write.output')]), set())
        with patch.object(status.subprocess, 'run', side_effect=FileNotFoundError()):
            self.assertIsNone(status.held_open([Path('/tmp/write.output')]))

    def test_lsof_network_mount_warning_is_not_a_failed_inspection(self):
        warning = ("lsof: WARNING: can't stat() smbfs file system /Volumes/share\n"
                   "      Output information may be incomplete.\n")
        with patch.object(status.subprocess, 'run', return_value=subprocess.CompletedProcess(
                [], 0, 'p10\nf1\naw\nn/tmp/write.output\n', warning)) as call:
            self.assertEqual(status.held_open([Path('/tmp/write.output')]), {'/tmp/write.output'})
        self.assertIn('-w', call.call_args.args[0])

    def test_task_description_does_not_fall_back_to_command_or_output(self):
        with tempfile.TemporaryDirectory() as directory:
            transcript = Path(directory) / 'session.jsonl'
            entries = [dict(type='assistant', timestamp=100, message=dict(content=[dict(
                           type='tool_use', id='t1', name='Bash',
                           input=dict(command='tool --password PRIVATE_VALUE', run_in_background=True))])),
                       dict(type='user', message=dict(content=[dict(
                           type='tool_result', tool_use_id='t1',
                           content='Command running in background with ID: job1. Output is ...')]))]
            transcript.write_text('\n'.join(map(json.dumps, entries)))
            detail = status.task_details(transcript)[0]['job1']
            # The command is kept for the details pane only; the title never uses it.
            self.assertEqual(detail, {'title': '(no description)', 'started': 100,
                                      'command': 'tool --password PRIVATE_VALUE'})

    def test_task_ids_come_from_the_result_field_or_either_message(self):
        def call(name, text, field=None):
            entries = [dict(type='assistant', timestamp=100, message=dict(content=[dict(
                           type='tool_use', id='t-' + name, name='Bash', input=dict(description=name))])),
                       dict(type='user', message=dict(content=[dict(
                           type='tool_result', tool_use_id='t-' + name, content=text)]))]
            if field is not None:
                entries[1]['toolUseResult'] = field
            return entries

        with tempfile.TemporaryDirectory() as directory:
            transcript = Path(directory) / 'session.jsonl'
            entries = (call('started', 'Command running in background with ID: job1. Output is ...')
                       + call('timeout', 'partial\nCommand did not complete within its 600s timeout '
                                         'and was moved to the background (ID: job2). Output is ...')
                       + call('field', 'Command running ...', dict(stdout='', backgroundTaskId='job3'))
                       # A foreground command that prints the message text is not a task.
                       + call('quote', 'log: moved to the background (ID: job4)', dict(stdout='...')))
            transcript.write_text('\n'.join(map(json.dumps, entries)))
            titles = status.task_details(transcript)[0]
            self.assertEqual({k: v['title'] for k, v in titles.items()},
                             {'job1': 'started', 'job2': 'timeout', 'job3': 'field'})

    def test_tasks_older_than_the_tail_are_found_near_their_start(self):
        with tempfile.TemporaryDirectory() as directory:
            transcript = Path(directory) / 'session.jsonl'
            filler = [dict(type='user', timestamp=t, message=dict(content='x' * 200))
                      for t in range(1000, 1100)]
            task = [dict(type='assistant', timestamp=1050, message=dict(content=[dict(
                        type='tool_use', id='t1', name='Bash', input=dict(description='빌드 대기'))])),
                    dict(type='user', timestamp=1050, toolUseResult=dict(backgroundTaskId='job1'),
                         message=dict(content=[dict(type='tool_result', tool_use_id='t1', content='...')]))]
            entries = filler[:50] + task + filler[50:]
            transcript.write_text('\n'.join(map(json.dumps, entries)))
            with patch.object(status, 'READ_CAP', 600), patch.object(status, 'LOOKUP_SPAN', 2):
                self.assertEqual(status.task_details(transcript)[0], {})
                self.assertEqual(status.older_tasks(transcript, {'job1': 1050, 'other': 1050}),
                                 {'job1': {'title': '빌드 대기', 'command': None, 'started': 1050}})
                # Only the span around the given time is read.
                self.assertEqual(status.older_tasks(transcript, {'job1': 1095}), {})

    def test_subagent_output_links_are_not_tasks(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            project = root / 'projects/-work-project'
            tasks = root / 'tmp/-work-project/session-1/tasks'
            agent = project / 'session-1/subagents/agent-a1.jsonl'
            agent.parent.mkdir(parents=True)
            tasks.mkdir(parents=True)
            agent.write_text('{}\n')
            (tasks / 'a1.output').symlink_to(agent)
            with patch.object(status, 'TASK_ROOT', root / 'tmp'), \
                 patch.object(status, 'held_open', return_value=set()):
                self.assertEqual(status.task_rows(project, 0), [])

    def test_foreground_and_background_tasks_are_told_apart(self):
        def use(call, description):
            return dict(type='assistant', timestamp=1999999900, message=dict(content=[dict(
                type='tool_use', id=call, name='Bash', input=dict(description=description))]))

        def answer(call, field):
            return dict(type='user', timestamp=1999999901, toolUseResult=field, message=dict(content=[dict(
                type='tool_result', tool_use_id=call, content='...')]))

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            project = root / 'projects/-work-project'
            tasks = root / 'tmp/-work-project/session-1/tasks'
            project.mkdir(parents=True)
            tasks.mkdir(parents=True)
            for name in ('bgjob', 'moved', 'fgjob'):
                (tasks / (name + '.output')).write_text('step 1\n')
            entries = [use('t1', '빌드 대기'), answer('t1', dict(stdout='', backgroundTaskId='bgjob')),
                       use('t2', '긴 테스트'),
                       answer('t2', dict(stdout='', backgroundTaskId='moved', timedOutAfterMs=120000)),
                       use('t3', '끝난 명령'), answer('t3', dict(stdout='done')),
                       # An api-request-blob record repeats calls after their results.
                       dict(type='api-request-blob', message=dict(content=[dict(
                           type='tool_use', id='t3', name='Bash', input=dict(description='끝난 명령'))])),
                       use('t4', '지금 도는 명령')]
            (project / 'session-1.jsonl').write_text('\n'.join(json.dumps(e, ensure_ascii=False) for e in entries))
            held = {str((tasks / (n + '.output')).resolve()) for n in ('bgjob', 'moved', 'fgjob')}
            with patch.object(status, 'TASK_ROOT', root / 'tmp'), \
                 patch.object(status, 'held_open', return_value=held):
                rows = {r['id']: r for r in status.task_rows(project, 2000000000)}
            self.assertEqual({k: (r['mode'], r['title']) for k, r in rows.items()},
                             {'bgjob': ('bg', '빌드 대기'), 'moved': ('bg', '긴 테스트 (timeout)'),
                              'fgjob': ('fg', '지금 도는 명령')})
            output = io.StringIO()
            with redirect_stdout(output):
                status.render(list(rows.values()), False, False, 2000000000)
            self.assertIn('fg-task', output.getvalue())
            self.assertIn('bg-task', output.getvalue())

    def test_monitor_tasks_run_until_their_end_marker_or_deadline(self):
        def use(call, name, description, when, **given):
            return dict(type='assistant', timestamp=when, message=dict(content=[dict(
                type='tool_use', id=call, name=name, input=dict(description=description, **given))]))

        def answer(call, when, field=None, text='...'):
            entry = dict(type='user', timestamp=when, message=dict(content=[dict(
                type='tool_result', tool_use_id=call, content=text)]))
            if field is not None:
                entry['toolUseResult'] = field
            return entry

        now = 2000000000
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            project = root / 'projects/-work-project'
            tasks = root / 'tmp/-work-project/session-1/tasks'
            project.mkdir(parents=True)
            tasks.mkdir(parents=True)
            (tasks / 'live.output').write_text('first event\n')
            (tasks / 'done.output').write_text('event\n\n[exited with code 0]\n')
            (tasks / 'expired.output').write_text('event\n')
            (tasks / 'texted.output').write_text('')
            (tasks / 'fgjob.output').write_text('step 1\n')
            entries = [
                use('m1', 'Monitor', '웹훅 감시', now - 60, command='watch.py', timeout_ms=1800000),
                answer('m1', now - 59, dict(taskId='live', timeoutMs=1800000, persistent=False)),
                use('m2', 'Monitor', '끝난 감시', now - 600, command='watch.py'),
                answer('m2', now - 599, dict(taskId='done', timeoutMs=300000, persistent=False)),
                use('m3', 'Monitor', '시간 지난 감시', now - 3600, command='watch.py'),
                answer('m3', now - 3599, dict(taskId='expired', timeoutMs=300000, persistent=False)),
                # An older record keeps only the message text; the deadline then comes from the input.
                use('m4', 'Monitor', '문구만 있는 감시', now - 30, command='tail.sh', timeout_ms=9999999),
                answer('m4', now - 29, text='Monitor started (task texted, expires in 30m ...)'),
                use('t1', 'Bash', '지금 도는 명령', now - 20),
                # A monitor call still waiting for its result must not take the shell command's title.
                use('m5', 'Monitor', '응답 없는 감시', now - 10, command='x')]
            (project / 'session-1.jsonl').write_text('\n'.join(json.dumps(e, ensure_ascii=False) for e in entries))
            held = {str((tasks / 'fgjob.output').resolve())}
            with patch.object(status, 'TASK_ROOT', root / 'tmp'), \
                 patch.object(status, 'held_open', return_value=held):
                rows = {r['id']: r for r in status.task_rows(project, now)}
            self.assertEqual({k: (r['mode'], r['state'], r['title']) for k, r in rows.items()},
                             {'live': ('bg', 'running', '웹훅 감시'),
                              'done': ('bg', 'finished', '끝난 감시'),
                              'expired': ('bg', 'stopped', '시간 지난 감시'),
                              'texted': ('bg', 'running', '문구만 있는 감시'),
                              'fgjob': ('fg', 'running', '지금 도는 명령')})
            self.assertEqual(rows['live']['uptime'], 60)
            self.assertEqual(rows['live']['command'], 'watch.py')
            self.assertIn('monitor deadline', rows['live']['evidence'])
            # The cap on the input deadline: 30 minutes, not the 9999999 ms asked for.
            with patch.object(status, 'TASK_ROOT', root / 'tmp'), \
                 patch.object(status, 'held_open', return_value=held):
                later = {r['id']: r for r in status.task_rows(project, now - 30 + 1801)}
            self.assertEqual(later['texted']['state'], 'stopped')

    def test_a_monitor_file_born_after_the_tail_start_finds_its_older_call(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            project = root / 'projects/-work-project'
            tasks = root / 'tmp/-work-project/session-1/tasks'
            project.mkdir(parents=True)
            tasks.mkdir(parents=True)
            filler = [dict(type='user', timestamp=t, message=dict(content='x' * 200))
                      for t in range(1000, 1100)]
            call = [dict(type='assistant', timestamp=1050, message=dict(content=[dict(
                        type='tool_use', id='m1', name='Monitor',
                        input=dict(description='늦게 생긴 감시', command='watch.py'))])),
                    dict(type='user', timestamp=1050,
                         toolUseResult=dict(taskId='mon', timeoutMs=300000, persistent=False),
                         message=dict(content=[dict(type='tool_result', tool_use_id='m1', content='...')]))]
            (project / 'session-1.jsonl').write_text(
                '\n'.join(map(json.dumps, filler[:50] + call + filler[50:])))
            # The monitor's first event made its file after the tail read starts.
            (tasks / 'mon.output').write_text('first event\n')
            # An unmarked file with no call anywhere stays out.
            (tasks / 'stray.output').write_text('')
            with patch.object(status, 'TASK_ROOT', root / 'tmp'), \
                 patch.object(status, 'READ_CAP', 600), patch.object(status, 'LOOKUP_SPAN', 2), \
                 patch.object(status, 'MONITOR_TIMEOUT_CAP', 60000), \
                 patch.object(status, 'birthtime', return_value=1098), \
                 patch.object(status, 'held_open', return_value=set()):
                self.assertEqual(status.task_details(project / 'session-1.jsonl')[0], {})
                rows = {r['id']: r for r in status.task_rows(project, 1100)}
            self.assertEqual((rows['mon']['state'], rows['mon']['title']), ('running', '늦게 생긴 감시'))
            # Whether a stray file shows at all depends on the platform's birth time;
            # either way it never takes the monitor's place.
            if 'stray' in rows:
                self.assertEqual((rows['stray']['state'], rows['stray']['title']), ('stopped', '(no description)'))

    def test_monitor_calls_far_before_their_file_are_found_ended_or_not(self):
        # A monitor that ended after a late first event, and a live one whose file
        # came long after the call and before the tail read starts.
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            project = root / 'projects/-work-project'
            tasks = root / 'tmp/-work-project/session-1/tasks'
            project.mkdir(parents=True)
            tasks.mkdir(parents=True)

            def call(task, call_id, description, when):
                return [dict(type='assistant', timestamp=when, message=dict(content=[dict(
                            type='tool_use', id=call_id, name='Monitor',
                            input=dict(description=description, command='watch.py'))])),
                        dict(type='user', timestamp=when,
                             toolUseResult=dict(taskId=task, timeoutMs=1800000, persistent=False),
                             message=dict(content=[dict(type='tool_result', tool_use_id=call_id, content='...')]))]

            filler = [dict(type='user', timestamp=t, message=dict(content='x' * 200))
                      for t in range(1000, 3000, 10)]
            # Calls at 1100 and 2000; files at 1950 (850 s later) and 2995 (995 s later).
            entries = filler[:10] + call('old', 'm2', '오래 기다린 감시', 1100) + filler[10:100] \
                + call('ended', 'm1', '끝난 감시', 2000) + filler[100:]
            (project / 'session-1.jsonl').write_text('\n'.join(map(json.dumps, entries)))
            (tasks / 'ended.output').write_text('event\n\n[exited with code 0]\n')
            (tasks / 'old.output').write_text('event\n')
            born = {'ended': 2995, 'old': 1950}
            # At this READ_CAP the 30 minutes before each file hold far more than 8 * READ_CAP.
            with patch.object(status, 'TASK_ROOT', root / 'tmp'), \
                 patch.object(status, 'READ_CAP', 600), patch.object(status, 'LOOKUP_SPAN', 2), \
                 patch.object(status, 'birthtime', side_effect=lambda path: born.get(path.stem)), \
                 patch.object(status, 'held_open', return_value=set()):
                since = status.task_details(project / 'session-1.jsonl')[1]
                self.assertTrue(born['old'] < since <= born['ended'])
                rows = {r['id']: r for r in status.task_rows(project, 2000)}
            self.assertEqual({k: (r['mode'], r['state'], r['title']) for k, r in rows.items()},
                             {'ended': ('bg', 'finished', '끝난 감시'),
                              'old': ('bg', 'running', '오래 기다린 감시')})

    def test_a_monitor_shows_before_its_first_event_makes_a_file(self):
        now = time.time()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            project = root / 'projects/-work-project'
            (root / 'tmp/-work-project/session-1/tasks').mkdir(parents=True)
            project.mkdir(parents=True)

            def monitor(task, call_id, description, when, timeout=1800000, persistent=False):
                return [dict(type='assistant', timestamp=when, message=dict(content=[dict(
                            type='tool_use', id=call_id, name='Monitor',
                            input=dict(description=description, command='watch.py'))])),
                        dict(type='user', timestamp=when,
                             toolUseResult=dict(taskId=task, timeoutMs=timeout, persistent=persistent),
                             message=dict(content=[dict(type='tool_result', tool_use_id=call_id, content='...')]))]

            entries = (monitor('waiting', 'm1', '첫 이벤트 기다리는 감시', now - 120)
                       + monitor('expired', 'm2', '시간 지난 감시', now - 900, timeout=300000)
                       + monitor('forever', 'm3', '세션 끝까지 감시', now - 60, persistent=True))
            (project / 'session-1.jsonl').write_text('\n'.join(map(json.dumps, entries)))
            # A transcript untouched for longer than the cap is not read for monitors.
            stale = project / 'session-2.jsonl'
            stale.write_text('\n'.join(map(json.dumps, monitor('stale', 'm4', '옛 감시', now - 60))))
            os.utime(stale, (now - 3600, now - 3600))
            with patch.object(status, 'TASK_ROOT', root / 'tmp'), \
                 patch.object(status, 'held_open', return_value=set()):
                rows = {r['id']: r for r in status.task_rows(project, now)}
            self.assertEqual({k: (r['mode'], r['state'], r['title']) for k, r in rows.items()},
                             {'waiting': ('bg', 'running', '첫 이벤트 기다리는 감시')})
            self.assertEqual(rows['waiting']['uptime'], 120)
            self.assertEqual(rows['waiting']['parent'], 'session-1')

    def test_a_waiting_monitor_pushed_out_of_the_tail_still_shows(self):
        now = time.time()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            project = root / 'projects/-work-project'
            (root / 'tmp/-work-project/session-1/tasks').mkdir(parents=True)
            project.mkdir(parents=True)
            call = [dict(type='assistant', timestamp=now - 600, message=dict(content=[dict(
                        type='tool_use', id='m1', name='Monitor',
                        input=dict(description='오래 기다리는 감시', command='watch.py'))])),
                    dict(type='user', timestamp=now - 600,
                         toolUseResult=dict(taskId='waiting', timeoutMs=1800000, persistent=False),
                         message=dict(content=[dict(type='tool_result', tool_use_id='m1', content='...')]))]
            # The conversation after the call fills more than the tail read.
            filler = [dict(type='user', timestamp=now - 590 + i, message=dict(content='x' * 200))
                      for i in range(100)]
            (project / 'session-1.jsonl').write_text('\n'.join(map(json.dumps, call + filler)))
            with patch.object(status, 'TASK_ROOT', root / 'tmp'), \
                 patch.object(status, 'READ_CAP', 600), \
                 patch.object(status, 'held_open', return_value=set()):
                self.assertNotIn('waiting', status.task_details(project / 'session-1.jsonl')[0])
                rows = {r['id']: r for r in status.task_rows(project, now)}
            self.assertEqual({k: (r['state'], r['title']) for k, r in rows.items()},
                             {'waiting': ('running', '오래 기다리는 감시')})

    def test_all_flag_reads_every_project(self):
        seen = []

        def claude(reader, project, all_projects, now):
            seen.append(('claude', all_projects))
            return []

        def codex(reader, project, all_projects, now, include_ended=False):
            seen.append(('codex', all_projects))
            return []

        with patch.object(status.ClaudeReader, 'read', claude), \
             patch.object(status.CodexReader, 'read', codex), \
             patch.object(status, 'aibus_rows', return_value=([], [])), \
             redirect_stdout(io.StringIO()):
            status.main(['-a'])
            status.main(['--ai', 'both'])
        self.assertEqual(seen, [('claude', True), ('codex', True), ('claude', False), ('codex', False)])

    def test_foreground_commands_hide_only_inside_the_read_window(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            project = root / 'projects/-work-project'
            tasks = root / 'tmp/-work-project/session-1/tasks'
            project.mkdir(parents=True)
            tasks.mkdir(parents=True)
            (tasks / 'old.output').write_text('step 1\n')
            transcript = project / 'session-1.jsonl'
            with patch.object(status, 'TASK_ROOT', root / 'tmp'), \
                 patch.object(status, 'held_open', return_value=set()):
                # No transcript: nothing proves the file is a foreground command.
                self.assertEqual([r['id'] for r in status.task_rows(project, 0)], ['old'])
                self.assertEqual(status.task_details(transcript), ({}, None, []))
                # A tail read that starts after the file was made cannot rule out an
                # older background task.
                entries = [dict(type='user', timestamp=t, message=dict(content='x' * 200))
                           for t in (1000, 4000000000, 4000000001)]
                transcript.write_text('\n'.join(map(json.dumps, entries)))
                with patch.object(status, 'READ_CAP', 600):
                    self.assertEqual(status.task_details(transcript), ({}, 4000000000, []))
                    self.assertEqual([r['id'] for r in status.task_rows(project, 0)], ['old'])
                self.assertEqual(status.task_details(transcript), ({}, 0, []))
                self.assertEqual(status.task_rows(project, 0), [])


def local(*parts):
    return datetime(*parts).timestamp()


CRON_EXPIRY = 30 * 86400


class ClaudeCronTests(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir)
        self.addCleanup(status.CACHE.clear)
        self.project = self.dir / 'projects/-work-project'
        self.project.mkdir(parents=True)
        self.transcript = self.project / 'session-1.jsonl'

    @staticmethod
    def call(name, call_id, when, given, result=None, error=False, text='ok'):
        return [dict(type='assistant', timestamp=when, message=dict(content=[dict(
                    type='tool_use', id=call_id, name=name, input=given)])),
                dict(type='user', timestamp=when + 1, toolUseResult=result, message=dict(content=[dict(
                    type='tool_result', tool_use_id=call_id, content=text, is_error=error)]))]

    def create(self, call_id, job, when, cron, first, recurring=False, prompt='예약'):
        return self.call('CronCreate', call_id, when, dict(cron=cron, recurring=recurring, prompt=prompt),
                         dict(id=job, humanSchedule=cron, recurring=recurring, durable=False,
                              nextFireAt=int(first * 1000)))

    @staticmethod
    def fired(when, prompt):
        # Claude Code sends the prompt with no job ID, after a queue record of the same text.
        return [dict(type='queue-operation', operation='enqueue', timestamp=when, content=prompt),
                dict(type='user', timestamp=when, isMeta=True, turnOrigin='scheduled', promptSource='system',
                     wakeupSource='schedule_wakeup', message=dict(role='user', content=prompt))]

    def write(self, entries, mode='w'):
        # Claude Code writes compact JSON with the text as it is.
        with self.transcript.open(mode) as stream:
            stream.write(''.join(json.dumps(e, separators=(',', ':'), ensure_ascii=False) + '\n'
                                 for e in entries))

    def test_jobs_follow_their_create_list_and_delete_results(self):
        now = local(2026, 11, 25, 11, 0)
        start = local(2026, 11, 25, 10, 40)
        self.write(
            self.create('c1', 'once', start, '7 14 25 11 *', local(2026, 11, 25, 14, 7),
                        prompt='\n첫 줄\n둘째 줄')
            # Every ten minutes, three minutes late: the first run says so.
            + self.create('c2', 'every', start + 60, '*/10 * * * *', local(2026, 11, 25, 10, 53),
                          recurring=True, prompt='매번')
            + self.create('c3', 'gone', start + 120, '9 9 * * *', local(2026, 11, 26, 9, 9))
            + self.call('CronDelete', 'd3', start + 180, dict(id='gone'), dict(id='gone'),
                        text='Cancelled job gone.')
            + self.create('c4', 'ran', start + 240, '45 10 25 11 *', local(2026, 11, 25, 10, 45))
            + self.call('CronCreate', 'c5', start + 300, dict(cron='bad', prompt='x'), error=True,
                        text='Error: invalid cron')
            + self.call('CronDelete', 'd6', start + 360, dict(id='once'), error=True, text='No job once')
            # A listing is the whole set: the one-shot job that ran is no longer in it.
            + self.call('CronList', 'l7', start + 420, {}, dict(jobs=[
                dict(id='once', cron='7 14 25 11 *', humanSchedule='7 14 25 11 *', prompt='\n첫 줄\n둘째 줄',
                     durable=False, nextFireAt=int(local(2026, 11, 25, 14, 7) * 1000)),
                dict(id='every', cron='*/10 * * * *', humanSchedule='*/10 * * * *', prompt='매번',
                     recurring=True, durable=False, nextFireAt=int(local(2026, 11, 25, 10, 53) * 1000))]))
            + self.fired(local(2026, 11, 25, 10, 53, 10), '매번'))
        rows = {r['id']: r for r in status.cron_rows(self.project, now, {'session-1': None})}
        self.assertEqual(sorted(rows), ['every', 'once'])
        once, every = rows['once'], rows['every']
        self.assertEqual((once['kind'], once.get('mode'), once['state'], once['parent']),
                         ('schedule', None, 'scheduled', 'session-1'))
        # The live view lists them apart from the commands that run now.
        self.assertEqual(status.tui_group(once), 'schedule')
        self.assertEqual([kind for kind, _ in status.tui_groups([once])][2:4], ['bg-task', 'schedule'])
        self.assertEqual((once['title'], once['task']), ('첫 줄', '\n첫 줄\n둘째 줄'))
        self.assertEqual(once['left'], local(2026, 11, 25, 14, 7) - now)
        self.assertEqual(once['last_line'], 'next 14:07, once, cron 7 14 25 11 *')
        self.assertEqual(once['uptime'], 1200)
        # The run at 11:00 goes at 11:03, three minutes late like the first one.
        self.assertEqual(every['next_run'], local(2026, 11, 25, 11, 3))
        self.assertEqual(every['last_line'], 'next 11:03, repeats, cron */10 * * * *')
        # Only running sessions hold jobs.
        self.assertEqual(status.cron_rows(self.project, now, {}), [])
        self.assertEqual(status.cron_rows(self.project, now, {'session-9': None}), [])
        # A one-shot job past its time waits for the session to go idle.
        late = {r['id']: r for r in status.cron_rows(self.project, local(2026, 11, 25, 14, 9),
                                                     {'session-1': None})}['once']
        self.assertEqual((late['state'], late['left']), ('due', None))
        self.assertEqual(late['last_line'], 'due 14:07, runs once the session is idle, cron 7 14 25 11 *')
        # A recurring job is gone 30 days after it was made.
        self.assertEqual([r['id'] for r in status.cron_rows(self.project, start + 32 * 86400,
                                                            {'session-1': None})], ['once'])

    def test_a_one_shot_job_that_ran_is_gone(self):
        start = local(2026, 11, 25, 10, 0)
        fired = self.fired
        self.write(self.create('c1', 'soon', start, '30 10 25 11 *', start + 1740, prompt='점검')
                   + self.create('c2', 'later', start + 60, '0 15 25 11 *', start + 18000, prompt='점검')
                   + self.create('c3', 'hourly', start + 120, '7 * * * *', start + 420, recurring=True,
                                 prompt='매시 점검')
                   # The :30 job ran a minute early; a wakeup with some other prompt matches nothing.
                   + fired(start + 1745 - 60, '점검') + fired(start + 1800, '다른 일')
                   + fired(start + 420, '매시 점검'))
        self.assertEqual(sorted(status.cron_jobs(self.transcript)), ['hourly', 'later'])
        # The same prompt again, hours before the other job is due, is not that job running.
        self.write(fired(start + 3600, '점검'), mode='a')
        self.assertEqual(sorted(status.cron_jobs(self.transcript)), ['hourly', 'later'])
        self.write(fired(start + 18000, '점검'), mode='a')
        self.assertEqual(sorted(status.cron_jobs(self.transcript)), ['hourly'])

    def test_a_recurring_run_stays_due_until_it_goes_in(self):
        start = local(2026, 11, 25, 10, 1)
        self.write(self.create('c1', 'ten', start, '*/10 * * * *', local(2026, 11, 25, 10, 10, 30),
                               recurring=True, prompt='점검')
                   + self.create('c2', 'once', start + 60, '11 10 25 11 *', local(2026, 11, 25, 10, 11),
                                 prompt='점검'))
        due = lambda job, now: status.cron_due(status.cron_jobs(self.transcript)[job], now)
        # The session was busy at 10:10:30, so that run has not gone in yet.
        self.assertEqual(due('ten', local(2026, 11, 25, 10, 10, 31)), local(2026, 11, 25, 10, 10, 30))
        # The recurring job sends the shared prompt at 10:10:40; the one-shot job still waits for 10:11.
        self.write(self.fired(local(2026, 11, 25, 10, 10, 40), '점검'), mode='a')
        self.assertEqual(sorted(status.cron_jobs(self.transcript)), ['once', 'ten'])
        self.assertEqual(due('ten', local(2026, 11, 25, 10, 10, 41)), local(2026, 11, 25, 10, 20, 30))
        self.write(self.fired(local(2026, 11, 25, 10, 11, 2), '점검'), mode='a')
        self.assertEqual(sorted(status.cron_jobs(self.transcript)), ['ten'])

    def test_a_recurring_job_shows_until_its_last_run(self):
        made = local(2026, 10, 26, 9, 59)
        self.write(self.create('c1', 'daily', made, '0 10 * * *', local(2026, 10, 26, 10, 0), recurring=True,
                               prompt='매일 점검')
                   + self.fired(local(2026, 10, 26, 10, 0, 5), '매일 점검'))
        rows = lambda now: [(r['id'], r['state']) for r in status.cron_rows(self.project, now, {'session-1': None})]
        # Thirty days on, the last run is waiting for the busy session.
        self.assertEqual(rows(made + 1 + CRON_EXPIRY), [('daily', 'due')])
        self.assertEqual(rows(made + CRON_EXPIRY + 86400 + 1), [])
        # It went in with a note added, and the job is gone.
        self.write(self.fired(made + CRON_EXPIRY + 600, '매일 점검\n\n(This is the last run.)'), mode='a')
        self.assertEqual(rows(made + CRON_EXPIRY + 601), [])

    def test_run_times_are_read_with_care(self):
        start = local(2026, 11, 25, 10, 0)
        # A run time past year 3000 is unknown, and the input's cron wins over the result's text.
        self.write(self.call('CronCreate', 'c1', start, dict(cron='7 14 25 11 *', recurring=False, prompt='p'),
                             dict(id='far', humanSchedule='at 2:07pm', recurring=False, nextFireAt=10 ** 17)))
        row = status.cron_rows(self.project, start + 60, {'session-1': None})[0]
        self.assertEqual((row['schedule'], row['next_run'], row['left']), ('7 14 25 11 *', None, None))

    @unittest.skipUnless(hasattr(time, 'tzset'), 'time.tzset is unavailable')
    def test_cron_meets_the_repeated_hour_when_clocks_go_back(self):
        old = os.environ.get('TZ')

        def restore():
            if old is None:
                os.environ.pop('TZ', None)
            else:
                os.environ['TZ'] = old
            time.tzset()
        self.addCleanup(restore)
        os.environ['TZ'] = 'America/New_York'
        time.tzset()
        # 2026-11-01 06:10 UTC is 01:10 EST, the second time 01:10 comes round.
        after = datetime(2026, 11, 1, 6, 10, tzinfo=timezone.utc).timestamp()
        self.assertEqual(status.cron_after('*/15 * * * *', after),
                         datetime(2026, 11, 1, 6, 15, tzinfo=timezone.utc).timestamp())
        # 05:50 UTC is 01:50 EDT: 01:55 EDT comes before 01:00 EST.
        after = datetime(2026, 11, 1, 5, 50, tzinfo=timezone.utc).timestamp()
        self.assertEqual(status.cron_after('*/5 * * * *', after),
                         datetime(2026, 11, 1, 5, 55, tzinfo=timezone.utc).timestamp())

    def test_later_lines_update_the_jobs_and_earlier_processes_do_not_count(self):
        start = local(2026, 11, 25, 10, 0)
        self.write(self.create('c1', 'old', start, '5 * * * *', start + 300, recurring=True)
                   + self.create('c2', 'new', start + 600, '7 * * * *', start + 4020, recurring=True))
        self.assertEqual(sorted(status.cron_jobs(self.transcript)), ['new', 'old'])
        # The process started after the first job was made, so that one died with the last process.
        self.assertEqual(sorted(status.cron_jobs(self.transcript, start + 300)), ['new'])
        jobs = status.cron_jobs(self.transcript)
        self.assertIs(status.cron_jobs(self.transcript), jobs)
        # A delete whose result lands after the read still takes the job away.
        self.write(self.call('CronDelete', 'd3', start + 900, dict(id='new'), dict(id='new')), mode='a')
        self.assertEqual(sorted(status.cron_jobs(self.transcript)), ['old'])
        self.assertEqual(sorted(status.cron_jobs(self.transcript, start + 300)), [])

    def test_cron_matches_minutes_and_days_like_cron(self):
        after = status.cron_after
        self.assertEqual(after('*/5 * * * *', local(2026, 11, 25, 11, 0, 30)), local(2026, 11, 25, 11, 5))
        # The next run is after the given time, never at it.
        self.assertEqual(after('*/5 * * * *', local(2026, 11, 25, 11, 5)), local(2026, 11, 25, 11, 10))
        self.assertEqual(after('7 14 25 11 *', local(2026, 11, 25, 11, 0)), local(2026, 11, 25, 14, 7))
        self.assertEqual(after('7 14 25 11 *', local(2026, 11, 25, 14, 7)), local(2027, 11, 25, 14, 7))
        self.assertEqual(after('30 9-17/4 * * 1-5', local(2026, 11, 28, 12, 0)), local(2026, 11, 30, 9, 30))
        # 2026-11-25 is a Wednesday. With both day fields set either one matches.
        self.assertEqual(after('0 9 1 * 1', local(2026, 11, 25, 12, 0)), local(2026, 11, 30, 9, 0))
        self.assertEqual(after('0 9 1 * *', local(2026, 11, 25, 12, 0)), local(2026, 12, 1, 9, 0))
        self.assertEqual(after('0 9 * * 7', local(2026, 11, 25, 12, 0)), local(2026, 11, 29, 9, 0))
        self.assertEqual(after('0 0 29 2 *', local(2026, 11, 25, 12, 0)), local(2028, 2, 29, 0, 0))
        for unknown in ('0 9 * * MON', '61 * * * *', '* * *', '*/0 * * * *', '5-1 * * * *'):
            with self.subTest(unknown=unknown):
                self.assertIsNone(after(unknown, local(2026, 11, 25, 12, 0)))
        # Without a known run there is no offset to keep.
        self.assertEqual(status.cron_due(dict(recurring=True, cron='*/10 * * * *', next=None),
                                         local(2026, 11, 25, 11, 1)), local(2026, 11, 25, 11, 10))

    def test_running_sessions_need_their_process_with_the_same_start(self):
        sessions = self.dir / 'sessions'
        sessions.mkdir()
        probe = subprocess.run(['ps', '-o', 'lstart=', '-p', str(os.getpid())], capture_output=True, text=True,
                               env=dict(os.environ, LC_ALL='C', TZ='UTC'))
        ended = subprocess.Popen(['true'])
        ended.wait()
        for pid, session, started in ((os.getpid(), 'me', probe.stdout.strip()),
                                      (os.getppid(), 'reused', 'Thu Jan  1 00:00:00 1970'),
                                      (ended.pid, 'ended', '')):
            (sessions / f'{pid}.json').write_text(json.dumps(dict(
                pid=pid, sessionId=session, procStart=started, startedAt=1795393589470,
                pidDomain=status.sys.platform)))
        (sessions / 'other.json').write_text(json.dumps(dict(pid=1, sessionId='vm', pidDomain='elsewhere')))
        self.assertEqual(status.claude_processes(self.dir), {'me': 1795393589.47})
        # A process that exited but was not reaped yet keeps its start time, not its jobs.
        exited = subprocess.Popen(['true'])
        self.addCleanup(exited.wait)
        # Linux lists it as Z with its start time; macOS may not list it at all.
        for _ in range(100):
            state = subprocess.run(['ps', '-o', 'stat=,lstart=', '-p', str(exited.pid)], capture_output=True,
                                   text=True, env=dict(os.environ, LC_ALL='C', TZ='UTC')).stdout.split(None, 1)
            if not state or state[0].startswith('Z'):
                break
            time.sleep(0.02)
        self.assertTrue(not state or state[0].startswith('Z'), state)
        (sessions / f'{exited.pid}.json').write_text(json.dumps(dict(
            pid=exited.pid, sessionId='zombie', procStart=state[1].strip() if state else '',
            pidDomain=status.sys.platform)))
        self.assertEqual(status.claude_processes(self.dir), {'me': 1795393589.47})
        with patch.object(status.subprocess, 'run', side_effect=OSError):
            self.assertIsNone(status.claude_processes(self.dir))
        self.assertEqual(status.claude_processes(self.dir / 'missing'), {})


class HistoryLimitTests(unittest.TestCase):
    def test_hidden_records_older_than_a_day_are_not_listed(self):
        now = time.time()
        rows = [status.row('aibus', 'xverify', 'old', '', now - status.HIDDEN_KEEP - 60, 'finished', 'old run',
                           source='xverify', bus_ai='codex'),
                status.row('aibus', 'xverify', 'new', '', now - 3600, 'finished', 'new run',
                           source='xverify', bus_ai='codex'),
                # Rows that stay in view keep showing however old they are.
                status.row('aibus', 'xverify', 'stuck', '', now - 3 * 86400, 'running', 'still running',
                           source='xverify', bus_ai='codex'),
                status.row('aibus', 'mac', 'odd', '', now - 3 * 86400, 'unknown', 'needs a look',
                           source='mac', bus_ai='-')]
        with tempfile.TemporaryDirectory() as home, \
             patch.dict(os.environ, CLAUDE_CONFIG_DIR=home, CODEX_HOME=home), \
             patch.object(status, 'aibus_rows', return_value=(rows, [])):
            _, found, _ = status.collect('both', Path('/x'), True, True, True)
        self.assertEqual(sorted(r['id'] for r in found), ['new', 'odd', 'stuck'])

    def test_codex_reads_only_the_latest_commands_of_each_thread(self):
        with tempfile.TemporaryDirectory() as root:
            db = sqlite3.connect(Path(root) / 'thread_history_1.sqlite')
            db.execute('CREATE TABLE thread_items (thread_id TEXT, item_id TEXT, item_type TEXT, '
                       'item_json TEXT, rollout_ordinal INTEGER)')
            item = json.dumps({'command': 'ls', 'status': 'completed', 'exitCode': 0})
            db.executemany('INSERT INTO thread_items VALUES (?, ?, ?, ?, ?)',
                           [(thread, f'{thread}-{i}', 'commandExecution', item, i)
                            for thread in ('t1', 't2') for i in range(30)])
            db.commit()
            db.close()
            found = status.CodexReader(Path(root)).command_history([{'id': 't1'}, {'id': 't2'}])
        self.assertEqual(status.CODEX_COMMANDS, 20)
        for thread in ('t1', 't2'):
            ids = [c['item_id'] for c in found if c['thread_id'] == thread]
            self.assertEqual(ids, [f'{thread}-{i}' for i in range(29, 9, -1)])


    def test_codex_commands_without_times_take_the_thread_time(self):
        now = time.time()
        with tempfile.TemporaryDirectory() as root:
            db = sqlite3.connect(Path(root) / 'thread_history_1.sqlite')
            # An older schema: no started_at_ms or completed_at_ms columns.
            db.execute('CREATE TABLE thread_items (thread_id TEXT, item_id TEXT, item_type TEXT, '
                       'item_json TEXT, rollout_ordinal INTEGER)')
            db.execute('INSERT INTO thread_items VALUES (?, ?, ?, ?, ?)',
                       ('t1', 'c1', 'commandExecution',
                        json.dumps({'command': 'ls', 'status': 'completed', 'exitCode': 0}), 1))
            db.commit()
            db.close()
            thread = dict(id='t1', cwd='/w', updated_at=now - 60)
            with patch.object(status, 'codex_processes', return_value=[]):
                found = status.CodexReader(Path(root)).tasks([thread], now, include_ended=True)
        self.assertEqual([(r['id'], r['state'], r['updated']) for r in found], [('c1', 'finished', now - 60)])


class Tty(io.StringIO):
    def isatty(self):
        return True


def view(**changes):
    return dict(dict(ai='both', kind=None, show_all=False, query='', typing=None,
                     selected=None, detail=False, offset=0), **changes)


def text(line):
    return ''.join(t for t, _ in line[0])


class MarksFileTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / 'state' / 'marked.json'

    def test_written_private_and_removed_only_by_its_owner(self):
        status.write_marks([{'id': 'b1'}], self.path)
        data = json.loads(self.path.read_text(encoding='utf-8'))
        self.assertEqual((data['pid'], data['rows']), (os.getpid(), [{'id': 'b1'}]))
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.path.parent.stat().st_mode & 0o777, 0o700)
        # Another live window's file stays when this one has no marks.
        other = subprocess.Popen(['sleep', '30'])
        self.addCleanup(other.wait)
        self.addCleanup(other.kill)
        self.path.write_text(json.dumps({'pid': other.pid, 'written': 1, 'rows': [{'id': 'x'}]}))
        status.write_marks([], self.path)
        self.assertTrue(self.path.exists())
        status.clear_dead_marks(self.path)
        self.assertTrue(self.path.exists())
        # A file from a dead or impossible pid goes at start.
        for pid in (2 ** 40, 0, 'x'):
            self.path.write_text(json.dumps({'pid': pid, 'rows': [{'id': 'x'}]}))
            status.clear_dead_marks(self.path)
            self.assertFalse(self.path.exists(), pid)
        status.write_marks([{'id': 'b1'}], self.path)
        status.write_marks([], self.path)
        self.assertFalse(self.path.exists())


class TuiTests(unittest.TestCase):
    def rows(self):
        return [
            status.row('claude', 'task', 'b1', 'p', 1990, 'running', '장르 조회', uptime=100,
                       progress=50, progress_label='2/4', left=100, parent='s1', mode='bg',
                       last_line='[2/4] 장르 조회'),
            status.row('claude', 'task', 'b2', 'p', 1980, 'failed', 'tests', exit_code=2),
            status.row('claude', 'session', 's1', 'p', 1999, 'recent-output', '홈 맥 남은 할일'),
            status.row('codex', 'session', 't1', 'p', 1995, 'in-progress', 'codex work'),
            status.row('claude', 'mcp', 'm1', 'p', 0, 'running', 'claude-wiki-mcp-1', uptime=3600, quiet=True),
        ]

    def test_width_counts_wide_characters_and_fit_pads_or_cuts(self):
        self.assertEqual(status.cell_width('홈 맥'), 5)
        self.assertEqual(status.fit('홈 맥 남은 할일', 6), '홈 맥…')
        self.assertEqual(status.cell_width(status.fit('홈 맥 남은 할일', 6)), 6)
        self.assertEqual(status.fit('ab', 4, '>'), '  ab')
        self.assertEqual(status.fit('anything', 0), '')

    def test_frame_groups_rows_and_keeps_every_line_inside_the_width(self):
        for width in (130, 90):
            with self.subTest(width=width):
                v = view(detail=True)
                lines = status.tui_screen(self.rows(), ['docker down'], 2000, v, width, 40)
                texts = [text(line) for line in lines]
                for t in texts:
                    self.assertLessEqual(status.cell_width(t), width, t)
                rows = [t for t in texts if t[2:4] in ('● ', '○ ', '◐ ', '✗ ')]
                self.assertTrue(all(status.cell_width(t) == width for t in rows), rows)
                groups = [text(line).strip() for line in lines if line[0][0][1] == 'group']
                self.assertEqual(groups, ['MCP', 'Background Tasks', 'Sessions'])
                self.assertEqual(v['selected'], ('claude', 'mcp', 'm1'))
                self.assertTrue(any(lit and t.startswith('▶ ● running') for (_, lit, _), t in zip(lines, texts)))
                # Each row line carries its key so a click can find it.
                self.assertEqual([line[2] for line in lines if line[2]],
                                 [('claude', 'mcp', 'm1'), ('claude', 'task', 'b1'),
                                  ('claude', 'session', 's1'), ('codex', 'session', 't1')])
                self.assertIn('NOW', texts[1])
                self.assertIn('now', texts[texts.index(next(t for t in texts if '홈 맥' in t))])
                self.assertIn('[2/4]', texts[5])
                self.assertNotRegex(texts[1], r'(?<!\()LEFT')  # the time left sits in LAST(LEFT)
                self.assertIn('1m40s left', texts[5])
                self.assertIn('2/4', '\n'.join(texts))
                self.assertIn('! docker down', '\n'.join(texts))
                # The hidden count sits next to the key that shows it.
                self.assertIn('l show 1 hidden', texts[-1])
                self.assertTrue(texts[-1].rstrip().endswith('4 shown'), texts[-1])
                # The key bar stays on the last line even when the list is short.
                self.assertEqual((len(lines), lines[-1][0][0][1]), (40, 'bar'))
                self.assertRegex(texts[1], r'^  STATE +NOW .*UPTIME +LAST\(LEFT\) +AI ')
                self.assertIn(' AI ', texts[1])  # both AIs are listed, so the AI column shows

    def test_last_shows_the_time_left_for_jobs_and_busy_commands(self):
        job = {'kind': 'schedule', 'updated': 0, 'left': 3600}
        # A job's own activity is its scheduling, however long ago.
        self.assertEqual(status.tui_last(job, 7500), '1h00m left')
        self.assertEqual(status.tui_last(dict(job, left=None), 7500), '2h05m ago')
        task = {'kind': 'task', 'updated': 1000, 'left': 720}
        self.assertEqual(status.tui_last(task, 1010), '12m00s left')
        # Quiet for over a minute: when it last printed says more than the old rate.
        self.assertEqual(status.tui_last(task, 1000 + status.LEFT_STALE), '12m00s left')
        self.assertEqual(status.tui_last(task, 1001 + status.LEFT_STALE), '1m01s ago')
        self.assertEqual(status.tui_last(dict(task, left=None), 1001), 'now')
        self.assertEqual(status.tui_last({'kind': 'session', 'updated': 0, 'quiet': True}, 50), '')
        # The longest cells fit the column.
        width = dict((name, w) for name, _, w, _ in status.tui_columns(200, True))['idle']
        for cell in ('59m59s left', '59m59s ago', '23h59m left'):
            self.assertLessEqual(len(cell), width, cell)

    def test_narrow_panes_cut_every_line_to_the_width(self):
        # A wide character that does not fit ends the line; later pieces do not slip in.
        self.assertEqual(status.clip([('가', 'ok'), ('X', 'bad')], 1), [('', 'ok')])
        # The fixed columns alone take 46 cells, so these widths used to overflow.
        for width in (40, 20, 5):
            with self.subTest(width=width):
                lines = status.tui_screen(self.rows(), ['docker down'], 2000, view(detail=True), width, 40)
                self.assertTrue(all(status.cell_width(text(line)) <= width for line in lines))
                self.assertEqual(len(lines), 40)
        # The other hints give way before l and the hidden count do.
        for show_all, toggle in ((False, 'l show 1 hidden'), (True, 'l hide 1 hidden')):
            with self.subTest(show_all=show_all):
                bar = text(status.tui_screen(self.rows(), [], 2000, view(show_all=show_all), 40, 24)[-1])
                self.assertIn(toggle, bar)
                self.assertIn('shown', bar)
                self.assertNotIn('…', bar)

    def test_the_title_line_shows_the_version(self):
        title = text(status.tui_screen(self.rows(), [], 2000, view(), 120, 24)[0])
        self.assertTrue(title.startswith(f' aitop v{status.__version__} '))

    def test_left_and_right_scroll_the_whole_list(self):
        rows = self.rows()
        rows[0]['last_line'] = '[2/4] ' + '조회하는 중 ' * 20 + 'now ends'
        rows[2]['title'] = '홈 맥 남은 할일 ' * 30 + 'title ends'
        v = view()

        def frame(width=120):
            lines = status.tui_screen(rows, [], 2000, v, width, 24)
            drawn = [text(lines[1])] + [text(line) for line in lines if line[2]]
            self.assertEqual({status.cell_width(t) for t in drawn}, {width}, drawn)
            return drawn, text(lines[-1])

        first, bar = frame()
        self.assertIn('⏎ details │ ←→ scroll │', bar)
        status.tui_handle(v, 'left', rows)  # nothing to the left yet
        self.assertEqual(frame()[0], first)
        # The header and every column move together; the arrow and the mark stay.
        v['step'] = 4
        status.tui_handle(v, 'right', rows)
        moved = frame()[0]
        self.assertTrue(moved[0].startswith('‹ E ') and moved[1].startswith('▶ nning'), moved[:2])
        self.assertEqual(moved[1].index('1h00m'), first[1].index('1h00m') - 4)
        self.assertEqual(moved[0].index('UPTIME'), moved[1].index('1h00m'))
        # The position stays when the selection moves.
        status.tui_handle(v, 'down', rows)
        self.assertEqual([t[1:] for t in frame()[0]], [t[1:] for t in moved])
        # Only the title, the last column, is written out in full: a long NOW keeps its width, so
        # every row's UPTIME stays under the header's at each step, and the end of the longest
        # row can be reached.
        seen = ''
        for _ in range(20):
            lines = status.tui_screen(rows, [], 2000, v, 120, 24)
            header = text(lines[1])
            if 'UPTIME' in header:
                for line in lines:
                    r = next((r for r in rows if line[2] == status.tui_key(r)), None)
                    if r and r.get('uptime') is not None:
                        # Screen cells, not characters: NOW holds wide Korean letters.
                        drawn = text(line)
                        cell = status.cell_width(drawn[:drawn.index(status.duration(r['uptime']))])
                        self.assertEqual(cell, header.index('UPTIME'), r['id'])
            seen += '\n'.join(frame()[0])
            status.tui_handle(v, 'right', rows)
        end, kept = frame()[0], v['shift']
        self.assertNotIn('now ends', seen)
        self.assertTrue(any(t.endswith('title ends') for t in end), end)
        # A row that gets shorter for a while does not take the position back.
        title, rows[2]['title'] = rows[2]['title'], 'short'
        frame()
        rows[2]['title'] = title
        self.assertEqual((frame()[0], v['shift']), (end, kept))
        # One step back from the end moves it at once.
        status.tui_handle(v, 'left', rows)
        self.assertFalse(any('title ends' in t for t in frame()[0]))
        # With nothing cut there is no hint, and while typing the arrows do nothing.
        self.assertNotIn('←→', text(status.tui_screen(self.rows(), [], 2000, view(), 130, 24)[-1]))
        v['typing'], kept = 'a', v['shift']
        status.tui_handle(v, 'right', rows)
        self.assertEqual((v['typing'], v['shift']), ('a', kept))
        v['typing'] = None
        for width in (70, 58, 40, 20, 5, 2, 1):
            for key in ('right', 'right', 'left'):
                lines = status.tui_screen(rows, [], 2000, v, width, 24)
                self.assertTrue(all(status.cell_width(text(line)) <= width for line in lines), width)
                status.tui_handle(v, key, rows)

    def test_scrolling_shows_every_part_of_the_title(self):
        words = ' '.join(f'{n:03d}' for n in range(70))
        for field in ('title',):
            for width in (80, 100, 120, 160, 200, 250):
                rows, v, seen = self.rows(), view(), set()
                rows[0][field] = words
                for _ in range(40):
                    lines = status.tui_screen(rows, [], 2000, v, width, 24)
                    row = next(text(line) for line in lines if line[2] == ('claude', 'task', 'b1'))
                    seen |= {n for n in words.split() if n in row}
                    status.tui_handle(v, 'right', rows)
                self.assertEqual(sorted(set(words.split()) - seen), [], (field, width))

    def test_slide_moves_colored_segments_and_keeps_the_width(self):
        line = [('예정 ', 's'), ('a가b나', ''), ('', 'x'), ('e\u0301nd', 'm')]
        for width in (1, 2, 5, 9, 14, 30):
            for shift in range(20):
                out = status.slide(line, shift, width)
                self.assertEqual(sum(status.cell_width(t) for t, _ in out), width, (shift, width, out))
        # 예 is gone, half of 정 is a blank, and the rest keeps its style.
        self.assertEqual(status.slide(line, 3, 20)[:2], [('  ', 's'), ('a가b나', '')])

    def test_hidden_records_and_filters_follow_the_view(self):
        rows = self.rows()
        shown = lambda v: [r['id'] for r in status.tui_visible(rows, v)]
        # MCP containers come first; a background command gets its own group after the foreground ones.
        self.assertEqual(shown(view()), ['m1', 'b1', 's1', 't1'])
        self.assertEqual(shown(view(show_all=True)), ['m1', 'b2', 'b1', 's1', 't1'])
        self.assertEqual(shown(view(ai='codex')), ['t1'])
        self.assertEqual(shown(view(query='할일')), ['s1'])
        lines = status.tui_screen(rows, [], 2000, view(show_all=True), 120, 30)
        self.assertEqual([text(line).strip() for line in lines if line[0][0][1] == 'group'],
                         ['MCP', 'Tasks', 'Background Tasks', 'Sessions'])
        texts = [text(line) for line in lines]
        self.assertTrue(any(t[2:].startswith('✗ failed(2)') for t in texts))
        # With hidden records on screen the bar still says how many of them there are.
        self.assertIn('l hide 1 hidden', texts[-1])
        self.assertTrue(texts[-1].rstrip().endswith('5 shown'), texts[-1])
        quiet = [r for r in rows if r['kind'] != 'task']
        self.assertIn('LAST(LEFT)', text(status.tui_screen(quiet, [], 2000, view(), 120, 30)[1]))
        empty = [text(line) for line in status.tui_screen([], [], 2000, view(), 80, 10)]
        self.assertTrue(any('Nothing to show' in t for t in empty))
        self.assertIn('l show 0 hidden', empty[-1])

    def test_keys_move_toggle_and_search(self):
        rows, v = self.rows(), view()
        status.tui_screen(rows, [], 2000, v, 120, 30)
        status.tui_handle(v, 'down', rows)
        self.assertEqual(v['selected'], ('claude', 'task', 'b1'))
        status.tui_handle(v, 'k', rows)
        status.tui_handle(v, 'up', rows)
        self.assertEqual(v['selected'], ('claude', 'mcp', 'm1'))
        status.tui_handle(v, 'enter', rows)
        status.tui_handle(v, 'l', rows)
        self.assertEqual((v['detail'], v['show_all']), (True, True))
        status.tui_handle(v, 'a', rows)
        self.assertEqual(v['ai'], 'claude')
        status.tui_handle(v, '/', rows)
        for key in ['할', '일', 'x', 'backspace', 'q', 'enter']:
            self.assertIsNone(status.tui_handle(v, key, rows))
        self.assertEqual((v['query'], v['typing']), ('할일q', None))
        status.tui_handle(v, 'esc', rows)
        self.assertEqual(v['query'], '')
        self.assertEqual(status.tui_handle(v, 'q', rows), 'quit')

    def test_space_marks_rows_and_esc_clears_the_search_then_the_marks(self):
        rows, v = self.rows(), view()
        status.tui_screen(rows, [], 2000, v, 120, 30)
        status.tui_handle(v, ' ', rows)
        status.tui_handle(v, 'down', rows)
        status.tui_handle(v, ' ', rows)
        self.assertEqual(v['marked'], {('claude', 'mcp', 'm1'), ('claude', 'task', 'b1')})
        status.tui_handle(v, ' ', rows)
        self.assertEqual(v['marked'], {('claude', 'mcp', 'm1')})
        lines = status.tui_screen(rows, [], 2000, v, 120, 30)
        texts = [text(line) for line in lines]
        mcp = next(line for line in lines if line[2] == ('claude', 'mcp', 'm1'))
        self.assertTrue(text(mcp).startswith('* ● '), text(mcp))
        # No background: the mark and the row's text take the mark color, the state keeps its own.
        self.assertEqual((mcp[1], mcp[0][0], mcp[0][-1][1]), (False, ('*', 'mark'), 'mark'))
        self.assertEqual(mcp[0][3][1], 'ok')
        self.assertTrue(text(next(line for line in lines if line[2] == ('claude', 'task', 'b1'))).startswith('▶ ● '))
        status.tui_handle(v, 'up', rows)
        lines = status.tui_screen(rows, [], 2000, v, 120, 30)
        both = next(line for line in lines if line[2] == ('claude', 'mcp', 'm1'))
        # The cursor on a marked row: the cursor's background, and the mark beside the arrow.
        self.assertEqual((text(both)[:4], both[1]), ('▶*● ', True))
        texts = [text(line) for line in lines]
        self.assertIn('space mark', texts[-1])
        self.assertIn('Esc clear marks', texts[-1])
        self.assertTrue(texts[-1].rstrip().endswith('1 marked  4 shown'), texts[-1])
        # Space while typing goes into the search, and the first Esc clears the search only.
        status.tui_handle(v, '/', rows)
        for key in ['a', ' ', 'b', 'enter']:
            status.tui_handle(v, key, rows)
        self.assertEqual((v['query'], len(v['marked'])), ('a b', 1))
        status.tui_handle(v, 'esc', rows)
        self.assertEqual((v['query'], len(v['marked'])), ('', 1))
        status.tui_handle(v, 'esc', rows)
        self.assertEqual(v['marked'], set())

    def test_a_mark_stays_through_filters_and_goes_with_its_record(self):
        rows, v = self.rows(), view()
        status.tui_screen(rows, [], 2000, v, 120, 30)
        status.tui_handle(v, ' ', rows)
        status.tui_screen(rows, [], 2000, dict(v, ai='codex'), 120, 30)
        self.assertEqual(v['marked'], {('claude', 'mcp', 'm1')})
        status.tui_screen([r for r in rows if r['id'] != 'm1'], [], 2000, v, 120, 30)
        self.assertEqual(v['marked'], set())

    def test_marked_rows_leave_out_what_changes_every_second(self):
        rows = self.rows()
        marked = {('claude', 'task', 'b1'), ('claude', 'task', 'b2')}
        out = status.marked_rows(rows, marked)
        self.assertEqual([r['id'] for r in out], ['b1', 'b2'])
        self.assertEqual(out[0]['kind'], 'bg-task')
        self.assertEqual(out[1]['state'], 'failed(2)')
        self.assertEqual(out[0]['parent'], 's1')
        for r in out:
            self.assertFalse({'now', 'last_line', 'uptime', 'idle', 'progress'} & set(r), r)
        # A long command is kept whole enough for a reader to cut it itself.
        long = [dict(rows[0], command='echo ' + 'x' * 600)]
        self.assertEqual(len(status.marked_rows(long, marked)[0]['command']), 605)
        # The same rows in another order and with new output write the same marks.
        moved = [dict(r, last_line='[3/4] next', updated=r['updated'] + 5) for r in reversed(rows)]
        self.assertEqual(status.marked_rows(moved, marked), out)

    def test_mouse_clicks_select_and_double_clicks_toggle_details(self):
        rows, v = self.rows(), view()
        status.tui_screen(rows, [], 2000, v, 120, 30)
        session = ('claude', 'session', 's1')
        status.tui_handle(v, ('click', session), rows)
        self.assertEqual((v['selected'], v['detail']), (session, False))
        # Whether ncurses sends a click first or not, one double click opens once.
        status.tui_handle(v, ('double', session), rows)
        self.assertTrue(v['detail'])
        status.tui_handle(v, ('click', ('claude', 'task', 'b1')), rows)
        status.tui_handle(v, ('double', ('claude', 'task', 'b1')), rows)
        self.assertEqual((v['selected'], v['detail']), (('claude', 'task', 'b1'), False))
        status.tui_handle(v, ('click', None), rows)
        self.assertEqual(v['selected'], ('claude', 'task', 'b1'))
        v['typing'] = 'ab'
        status.tui_handle(v, ('click', session), rows)
        self.assertEqual((v['selected'], v['typing']), (('claude', 'task', 'b1'), 'ab'))

    def test_long_lists_scroll_to_the_selected_row(self):
        rows = [status.row('claude', 'task', f'b{i}', 'p', 2000 - i, 'running', f'job {i}') for i in range(30)]
        v = view()
        for _ in range(25):
            status.tui_handle(v, 'down', rows)
        texts = [text(line) for line in status.tui_screen(rows, [], 2000, v, 100, 12)]
        self.assertEqual(len(texts), 12)
        self.assertTrue(any('job 25' in t and t.startswith('▶') for t in texts))

    def test_page_keys_move_a_screen_and_home_end_go_to_the_ends(self):
        rows = [status.row('claude', 'task', f'b{i}', 'p', 2000 - i, 'running', f'job {i}') for i in range(30)]
        v = view()
        selected = lambda: int(v['selected'][2][1:])
        # 12 lines leave 9 for rows (title, header and key bar take 3); a page is one less.
        status.tui_screen(rows, [], 2000, v, 100, 12)
        self.assertEqual(v['page'], 9)
        status.tui_handle(v, 'pgdn', rows)
        self.assertEqual(selected(), 8)
        status.tui_handle(v, 'pgdn', rows)
        texts = [text(line) for line in status.tui_screen(rows, [], 2000, v, 100, 12)]
        self.assertTrue(any('job 16' in t and t.startswith('▶') for t in texts))
        status.tui_handle(v, 'pgup', rows)
        self.assertEqual(selected(), 8)
        status.tui_handle(v, 'end', rows)
        self.assertEqual(selected(), 29)
        status.tui_handle(v, 'pgdn', rows)  # stops at the last row
        self.assertEqual(selected(), 29)
        status.tui_handle(v, 'home', rows)
        self.assertEqual(selected(), 0)
        status.tui_handle(v, 'pgup', rows)
        self.assertEqual(selected(), 0)

    def test_terminal_opens_the_live_view_and_plain_or_pipes_print_the_table(self):
        with patch.object(status, 'run_tui') as tui, patch.object(status.sys, 'stdin', Tty()), \
             patch.dict(os.environ, {'TERM': 'xterm-256color'}), redirect_stdout(Tty()):
            status.main(['-l', '--ai', 'codex'])
        self.assertEqual((tui.call_args.args[0]['show_all'], tui.call_args.args[0]['ai']), (True, 'codex'))
        for argv, out in ((['--plain'], Tty()), ([], io.StringIO())):
            with self.subTest(argv=argv), patch.object(status, 'run_tui') as tui, \
                 patch.object(status, 'collect', return_value=(0, [], [])), \
                 patch.object(status.sys, 'stdin', Tty()), \
                 patch.dict(os.environ, {'TERM': 'xterm-256color'}), redirect_stdout(out):
                status.main(argv)
            tui.assert_not_called()
            self.assertIn('No ongoing', out.getvalue())


class CommandDetailTests(unittest.TestCase):
    def test_shell_wrappers_open_to_the_script_they_run(self):
        self.assertEqual(status.command_body("/bin/zsh -lc 'cd /w && ls -la'"), 'cd /w && ls -la')
        self.assertEqual(status.command_body('git status'), 'git status')
        self.assertEqual(status.command_body("bash -c 'unclosed"), "bash -c 'unclosed")
        self.assertIsNone(status.command_body(None))
        self.assertIsNone(status.command_body('  '))
        # ps prints argv unquoted with control characters as octal escapes.
        self.assertEqual(status.command_body(r'/bin/zsh -lc cat <<EOF\012한글\011x \d\012EOF', quoted=False),
                         'cat <<EOF\n한글\tx \\d\nEOF')

    def test_command_wraps_and_stops_after_five_lines(self):
        lines = status.tui_command('echo 1\n' + 'x' * 50 + '\n\x1b[31mred\n4\n5\n6', 40)
        self.assertEqual(lines[0], 'command echo 1')
        self.assertTrue(all(status.cell_width(line) <= 39 for line in lines))
        self.assertEqual(len(lines), status.COMMAND_LINES)
        self.assertEqual(lines[-1].strip(), '(+3 more lines)')
        self.assertNotIn('\x1b', ''.join(lines))
        # Wide characters take two columns: 15 of them fill the 31 left after the label.
        self.assertEqual(status.tui_command('한글' * 30, 40)[1].strip(), '글' + '한글' * 7)

    def test_short_screen_keeps_the_key_bar(self):
        r = status.row('claude', 'task', 'job1', '/w', 0, 'running', '빌드', mode='bg',
                       command='\n'.join(f'step {i}' for i in range(9)), last_line='ok')
        view = dict(ai='both', kind=None, show_all=False, query='', typing=None,
                    selected=None, detail=True, offset=0)
        for height in (6, 8, 12):
            lines = status.tui_screen([r], [], 0, view, 80, height)
            self.assertLessEqual(len(lines), height)
            self.assertIn('q quit', ''.join(s for s, _ in lines[-1][0]))
            self.assertTrue(any(key for _, _, key in lines))

    def test_details_show_the_command_before_the_last_output(self):
        r = status.row('claude', 'task', 'job1', '/w', 0, 'running', '빌드', mode='bg',
                       command='make\nmake test', last_line='ok')
        text = [''.join(s for s, _ in line) for line in status.tui_detail(r, 80)]
        start = next(i for i, line in enumerate(text) if line.strip().startswith('command'))
        self.assertEqual([line.strip() for line in text[start:start + 3]],
                         ['command make', 'make test', 'output ok'])


class ReadCacheTests(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir)

    def counted(self):
        calls, real = [], status.parse

        def parse(data):
            calls.append(len(data))
            return real(data)
        return calls, patch.object(status, 'parse', parse)

    def test_unchanged_file_is_parsed_once(self):
        path = self.dir / 'a.jsonl'
        path.write_text('{"n": 1}\n')
        calls, patched = self.counted()
        with patched:
            first = status.records(path)
            # Within READ_CAP both ends are the same bytes, so they share one read.
            self.assertEqual(status.records(path, tail=True), first)
            self.assertEqual(len(calls), 1)
            with path.open('a') as stream:
                stream.write('{"n": 2}\n')
            self.assertEqual([r['n'] for r in status.records(path)], [1, 2])
        self.assertEqual(len(calls), 2)

    def test_head_of_a_long_file_is_kept_as_it_grows(self):
        path = self.dir / 'a.jsonl'
        line = json.dumps({'pad': 'x' * 1000}) + '\n'
        path.write_text(line * (status.READ_CAP // len(line) + 10))
        calls, patched = self.counted()
        with patched:
            status.records(path)
            status.records(path, tail=True)
            with path.open('a') as stream:
                stream.write('{"n": 2}\n')
            status.records(path)
            self.assertEqual(status.records(path, tail=True)[-1], {'n': 2})
        # The head once, the tail before and after the append.
        self.assertEqual(len(calls), 3)

    def test_tail_read_goes_on_before_a_line_too_long_for_it(self):
        path = self.dir / 'a.jsonl'

        def tail(*lines):
            path.write_text(''.join(lines))
            status.CACHE.clear()
            with patch.object(status, 'READ_CAP', 600), patch.object(status, 'LONG_LINE_CAP', 5000), \
                 patch.object(status, 'LONG_TEXT', 100), patch.object(status, 'LONG_LINES', 1):
                return status.records(path, tail=True)

        small = [json.dumps({'n': n, 'pad': 'x' * 80}) + '\n' for n in range(20)]
        long = json.dumps({'n': 'long', 'text': 'y' * 1000, 'keep': 'z' * 50}) + '\n'
        rows = tail(*small, long, small[0])
        # The long line keeps its short fields and does not use up the window before it.
        self.assertEqual(rows[-2], {'n': 'long', 'text': '', 'keep': 'z' * 50})
        self.assertEqual([r['n'] for r in rows[:-2]], list(range(16, 20)))
        self.assertEqual(rows[-1]['n'], 0)
        # Past LONG_LINE_CAP the read ends at the long line, and a final line still being written is skipped.
        self.assertEqual(tail(*small, json.dumps({'text': 'y' * 6000}) + '\n', small[0]), [rows[-1]])
        self.assertEqual([r['n'] for r in tail(*small, long[:-10])], list(range(15, 20)))
        # At most LONG_LINES long lines are read.
        self.assertEqual(tail(*small, long, long, small[0]), rows[-2:])

    def test_older_task_lookup_is_kept(self):
        transcript = self.dir / 's.jsonl'
        transcript.write_text('{"timestamp": "2026-11-09T00:00:00Z"}\n')
        births = {'job1': 1794182400.0}
        calls, patched = self.counted()
        with patched:
            status.older_tasks(transcript, births)
            status.older_tasks(transcript, births)
        self.assertEqual(len(calls), 1)

    def test_old_ended_transcripts_are_not_kept_parsed(self):
        self.addCleanup(status.CACHE.clear)
        status.CACHE.clear()
        now = time.time()
        old = now - 2 * status.HIDDEN_KEEP
        project = self.dir / 'projects/-work-project'
        agents = project / 'session-1/subagents'
        agents.mkdir(parents=True)
        stamp = datetime.fromtimestamp(old, timezone.utc).isoformat()
        done = [dict(type='user', timestamp=stamp, message=dict(content='go')),
                dict(type='assistant', timestamp=stamp, message=dict(content='ok', stop_reason='end_turn'))]

        def write(path, lines, when, meta=None):
            path.write_text(''.join(json.dumps(line) + '\n' for line in lines))
            if meta is not None:
                path.with_suffix('.meta.json').write_text(json.dumps(meta))
                os.utime(path.with_suffix('.meta.json'), (when, when))
            os.utime(path, (when, when))

        write(project / 'session-1.jsonl', done, old)
        write(agents / 'agent-meta.jsonl', done, old, dict(finished=True))
        write(agents / 'agent-turn.jsonl', done, old, dict(description='turn'))
        write(agents / 'agent-new.jsonl', done, now, dict(finished=True))
        calls, patched = self.counted()

        def ids():
            with patched, patch.dict(os.environ, {'CLAUDE_CONFIG_DIR': str(self.dir)}):
                return sorted(r['id'] for r in status.collect('claude', Path('/work/project'), False, False, False)[1])

        self.assertEqual(ids(), ['new'])
        # The finished agent is judged by its metadata; the session and the agent whose
        # transcript ended its turn are parsed once, then let go.
        parsed = len(calls)
        self.assertEqual(parsed, 3)
        self.assertFalse([k for k in status.CACHE if k[0] == 'records' and 'agent-new' not in k[1]])
        self.assertEqual(ids(), ['new'])
        self.assertEqual(len(calls), parsed)
        # A transcript that changes is read again.
        write(agents / 'agent-turn.jsonl', done[:1], now, dict(description='turn'))
        self.assertEqual(ids(), ['new', 'turn'])

    def test_a_settled_agent_follows_its_task_notice(self):
        self.addCleanup(status.CACHE.clear)
        status.CACHE.clear()
        old = time.time() - 2 * status.HIDDEN_KEEP
        project = self.dir / 'projects/-work-project'
        agents = project / 's1/subagents'
        agents.mkdir(parents=True)
        parent, path = project / 's1.jsonl', agents / 'agent-a1.jsonl'
        path.write_text(json.dumps(dict(type='user', timestamp=old - 100, message=dict(content='go'))) + '\n')
        os.utime(path, (old, old))

        def notify(at):
            with parent.open('a') as stream:
                stream.write(json.dumps(dict(type='queue-operation', operation='enqueue', timestamp=at, content=(
                    '<task-notification><task-id>a1</task-id><status>completed</status></task-notification>'))) + '\n')

        def ids():
            with patch.dict(os.environ, {'CLAUDE_CONFIG_DIR': str(self.dir)}):
                return [r['id'] for r in status.collect('claude', Path('/work/project'), False, False, False)[1]]

        notify(old - 50)
        self.assertEqual(ids(), [])
        self.assertEqual(ids(), [])
        # The parent's notices stay read up to where they were while its agents are settled.
        self.assertIn(('notices', str(parent)), status.CACHE)
        # A newer notice dated before the agent's last message no longer ends it.
        notify(old - 200)
        self.assertEqual(ids(), ['a1'])

    def test_a_clock_set_back_brings_a_settled_row_back(self):
        self.addCleanup(status.CACHE.clear)
        status.CACHE.clear()
        agents = self.dir / 'projects/-work-project/s1/subagents'
        agents.mkdir(parents=True)
        path = agents / 'agent-a1.jsonl'
        path.write_text(json.dumps(dict(type='user', timestamp=900, message=dict(content='go'))) + '\n')
        path.with_suffix('.meta.json').write_text(json.dumps(dict(finished=True)))
        os.utime(path, (1000, 1000))
        reader = status.ClaudeReader(self.dir)

        def ids(now):
            return [r['id'] for r in reader.read(Path('/work/project'), False, now) if r['kind'] == 'agent']

        self.assertEqual(ids(1000 + 2 * status.HIDDEN_KEEP), [])
        self.assertEqual(ids(1000 + 3600), ['a1'])

    def test_collect_drops_what_it_did_not_read(self):
        status.CACHE[('records', str(self.dir / 'gone.jsonl'), False)] = ((0, 0, 0), [])
        with patch.dict(os.environ, {'CLAUDE_CONFIG_DIR': str(self.dir)}):
            status.collect('claude', self.dir, False, False, False)
        self.assertNotIn(('records', str(self.dir / 'gone.jsonl'), False), status.CACHE)


if __name__ == '__main__':
    unittest.main()
