"""Behaviour of the core through the hook entry point, on Claude Code payloads (the other two are covered by
the contract tests)."""
import json
import os
import shlex
import subprocess
import time
import unittest
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from helpers import REPO, Home

NOTE = '''---
name: {name}
description: {desc}
metadata:
  type: {type}
{extra}
---

{body}
'''


class Core(Home):
    def start(self, sid='s1', cwd=None, seat_env=None, source='startup'):
        if seat_env:
            os.environ['AGENT_KIT_SEAT'] = seat_env
        else:
            os.environ.pop('AGENT_KIT_SEAT', None)
        return self.run_hook('claude', self.claude('SessionStart', sid, cwd, source=source))

    def bash(self, cmd, sid='s1', cwd=None, post=False):
        return self.run_hook('claude', self.claude('PostToolUse' if post else 'PreToolUse', sid, cwd, tool_name='Bash',
                                                   tool_input={'command': cmd}))

    def write(self, path, sid='s1', cwd=None, post=True):
        return self.run_hook('claude', self.claude('PostToolUse' if post else 'PreToolUse', sid, cwd, tool_name='Write',
                                                   tool_input={'file_path': str(path), 'content': ''}))

    def prompt(self, text, sid='s1', cwd=None):
        return self.run_hook('claude', self.claude('UserPromptSubmit', sid, cwd, prompt=text))

    def stop(self, reply, sid='s1', cwd=None, active=False):
        return self.run_hook('claude', self.claude('Stop', sid, cwd, last_assistant_message=reply, stop_hook_active=active))

    def me(self):
        return f'dir:{self.project.resolve()}'

    def govern_here(self):
        """The user names this project's session the governance window: tier 1."""
        from agentkit import seats
        seats.set_governance(self.me())

    def other(self, name='other'):
        d = self.tmp / name
        d.mkdir(exist_ok=True)
        return d

    def rule_file(self, name, body, **fm):
        from agentkit import front, memory
        data = {'name': name, 'description': body[:60], 'metadata': {'type': 'rule'}}
        data.update(fm)
        p = memory.global_dir() / f'{name}.md'
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text('---\n' + front.dump(data) + '\n---\n\n' + body + '\n')
        return p

    # ------------------------------------------------------------------ tiers and seats

    def test_first_session_is_tier_zero_and_gets_context(self):
        out, _, _ = self.start()
        from agentkit import seats
        self.assertEqual(seats.governance(), '')
        self.assertEqual(seats.tier(), 0)
        self.assertIn('one fact per file', out.lower())
        self.assertNotIn('This session:', out)  # tier 0: no seat talk

    def test_tier_one_only_when_the_user_names_governance(self):
        self.start()
        other = self.other()
        self.start('s2', other)
        from agentkit import govern, seats
        self.assertEqual(seats.tier(), 0)  # a second project changes nothing by itself
        (other / 'CLAUDE.md').write_text('# project norms\n')
        _, _, code = self.write(other / 'CLAUDE.md', 's2', other, post=False)
        self.assertEqual(code, 0)
        code, out, _ = self.cli('seat', 'governance', '--quote', 'this window is the governance window')
        self.assertEqual(code, 1)  # the user did not say it
        self.prompt('make this window the governance window please')
        code, out, err = self.cli('seat', 'governance', '--quote', 'this is the governance window',
                                  env={'CLAUDE_CODE_SESSION_ID': 's1'})
        self.assertEqual(code, 1, out)  # the quote is not in the user's words
        code, out, err = self.cli('seat', 'governance', '--quote', 'make this window the governance window')
        self.assertEqual(code, 0, out + err)
        self.assertEqual(seats.tier(), 1)
        out, _, _ = self.start('s3', other)
        self.assertIn('This session:', out)
        self.assertIn('no registered duty', out)  # a new window is asked to confirm its duty once
        # a work seat may not write the global norms or the policy, nor run governance commands
        _, err, code = self.write(self.home() / 'norms.md', 's3', other, post=False)
        self.assertEqual(code, 2)
        self.assertIn('AK-governance-files', err)
        _, err, code = self.bash('agent-kit seat admit other --duty x', 's3', other)
        self.assertEqual(code, 2)
        _, _, code = self.write(other / 'CLAUDE.md', 's3', other, post=False)
        self.assertEqual(code, 0)  # the project's own norms belong to the project
        _, _, code = self.write(self.home() / 'norms.md', 's1', post=False)
        self.assertEqual(code, 0)
        _, _, code = self.bash('agent-kit propose "always run tests"', 's3', other)
        self.assertEqual(code, 0)

    def test_seat_is_fixed_and_worktrees_belong_to_their_repository(self):
        from agentkit import seats
        subprocess.run(['git', '-C', str(self.project), 'commit', '-q', '--allow-empty', '-m', 'x'],
                       env=dict(os.environ, GIT_AUTHOR_NAME='t', GIT_AUTHOR_EMAIL='t@t', GIT_COMMITTER_NAME='t',
                                GIT_COMMITTER_EMAIL='t@t'))
        wt = self.tmp / 'wt'
        subprocess.run(['git', '-C', str(self.project), 'worktree', 'add', '-q', str(wt)], capture_output=True)
        self.assertEqual(seats.project_root(str(wt)), str(self.project.resolve()))
        self.start()
        other = self.other()
        self.bash('ls', cwd=other)  # cd into another repository: still the same seat
        from agentkit import session
        self.assertEqual(session.load('s1')['seat'], self.me())

    def test_admission_burst_wakes_once_after_last_start(self):
        from agentkit import antigravity_api, dispatch, govern, tmux
        self.start()
        self.govern_here()
        with mock.patch.object(dispatch, 'has_multi_window_upstream', return_value=False), \
                mock.patch.object(dispatch, 'ensure_watcher') as watcher, \
                mock.patch.object(tmux, 'find_seat_window') as find, \
                mock.patch.object(antigravity_api, 'get_conversation') as lookup, \
                mock.patch.object(antigravity_api, 'send_agentapi_message', return_value={'ok': True}) as send:
            for n in range(6):
                with mock.patch.object(time, 'time', return_value=100 + n / 8):
                    self.start(f'worker-{n}', self.other(f'worker-{n}'))
            ids = [it['id'] for it in govern.open_items() if it['kind'] == 'admit-review']
            self.assertEqual(len(ids), 6)
            queued = dispatch.queued_for(self.me())
            self.assertEqual([q['item_id'] for q in queued], ids)
            self.assertEqual({q['not_before'] for q in queued}, {105.625})
            self.assertEqual(dispatch.drain_queue(now=104.99), [])
            self.assertEqual(dispatch.drain_queue(now=105.5), [])
            watcher.assert_not_called()
            lookup.assert_not_called()
            find.assert_not_called()
            send.assert_not_called()
            with mock.patch.object(dispatch, '_can_use_agentapi', return_value=True), \
                    mock.patch.object(dispatch, '_seat_run_state_detail', return_value=('s1', 'idle', False, False, {})):
                event, = dispatch.drain_queue(now=105.625)
                self.assertEqual(event['action'], 'woken')
                self.assertEqual(dispatch.drain_queue(now=200), [])
            send.assert_called_once()
            self.assertIn(', '.join(ids), send.call_args.args[1])
            self.assertEqual(dispatch.enqueue_upstream_debounced(ids[0])['action'], 'already-woken')

    def test_admission_dedupe_and_close_before_wake(self):
        from agentkit import antigravity_api, dispatch, govern
        self.start()
        self.govern_here()
        with mock.patch.object(dispatch, 'wake_upstream') as immediate, \
                mock.patch.object(dispatch, 'has_multi_window_upstream', return_value=False), \
                mock.patch.object(dispatch, 'enqueue_upstream_debounced', wraps=dispatch.enqueue_upstream_debounced) as enqueue, \
                mock.patch.object(antigravity_api, 'send_agentapi_message') as send:
            self.start()
            with mock.patch.dict(os.environ, AGENT_KIT_EPHEMERAL='1'):
                self.start('temporary', self.other('temporary'))
            enqueue.assert_not_called()
            self.start('auto', self.other('auto'))
            self.policy(strict=True)
            pending = self.other('pending')
            self.start('pending', pending)
            self.start('pending', pending)
            self.assertEqual(enqueue.call_count, 2)
            immediate.assert_not_called()
            items = govern.open_items()
            self.assertEqual([it['kind'] for it in items], ['admit-review', 'admit'])
            self.assertEqual(items[1]['count'], 2)
            for it in items:
                self.assertEqual(govern.close(it['id'], 'reason', 'Handled during admission'), '')
            deadline = max(q['not_before'] for q in dispatch.queue_items())
            events = dispatch.drain_queue(now=deadline)
            self.assertEqual([(e['item_id'], e['action']) for e in events],
                             [(it['id'], 'already-closed') for it in items])
            self.assertEqual(dispatch.queue_items(), [])
            send.assert_not_called()

    def test_admission_queue_failure_keeps_session_start_context(self):
        from agentkit import dispatch, store
        self.start()
        self.govern_here()
        with mock.patch.object(dispatch, 'enqueue_upstream_debounced', side_effect=RuntimeError('queue unavailable')):
            out, _, code = self.start('worker', self.other())
        self.assertEqual(code, 0)
        self.assertIn('This session:', out)
        self.assertIn('queue unavailable', store.state('hook-errors.log').read_text())

    def test_admission_error_log_lock_timeout_keeps_session_start_context(self):
        from agentkit import dispatch, store
        self.start()
        self.govern_here()
        with mock.patch.object(dispatch, 'enqueue_upstream_debounced', side_effect=RuntimeError), \
                mock.patch.object(store, 'append_line', side_effect=store.LockTimeout):
            out, _, code = self.start('worker', self.other())
        self.assertEqual(code, 0)
        self.assertIn('This session:', out)

    def test_strict_admission_notifies_in_background_only_without_active_wakeup(self):
        from agentkit import dispatch, govern, seats
        seats.set_governance('name:governance')
        self.policy(strict=True, notify_command='notify {seat} {text}')
        with mock.patch.object(dispatch, 'has_multi_window_upstream', side_effect=[False, True]), \
                mock.patch.object(dispatch, 'ensure_watcher') as watcher, \
                mock.patch.object(govern, 'push', wraps=govern.push) as push, \
                mock.patch.object(govern, 'subprocess') as process:
            self.start('offline', self.other('offline'))
            push.assert_called_once_with('name:governance', mock.ANY, background=True)
            process.Popen.assert_called_once_with('notify governance ' + shlex.quote(push.call_args.args[1]),
                                                  shell=True, stdin=process.DEVNULL, stdout=process.DEVNULL,
                                                  stderr=process.DEVNULL, start_new_session=True)
            process.run.assert_not_called()
            watcher.assert_not_called()
            self.start('online', self.other('online'))
            watcher.assert_called_once()
            push.assert_called_once()
            process.Popen.assert_called_once()

    def _check_admission_fallback(self, started):
        from agentkit import dispatch, govern, seats, tmux
        from agentkit.i18n import t
        target = 'name:governance'
        seats.set_governance(target)
        self.policy(strict=True)
        with mock.patch.dict(os.environ, TMUX='test'), \
                mock.patch.object(dispatch, 'ensure_watcher', return_value=started) as watch, \
                mock.patch.object(tmux, 'find_seat_window', return_value=None), \
                mock.patch.object(dispatch, '_can_use_agentapi', return_value=False), \
                mock.patch.object(govern, 'push') as push:
            self.start('worker')
            watch.assert_called_once()
            item, = govern.open_items()
            self.assertEqual(item['kind'], 'admit')
            pending, = dispatch.queued_for(target)
            self.assertEqual(push.call_count, 0 if started else 1)
            self.assertEqual(bool(pending.get('notify_pushed')), not started)
            for delay in (0, 1):
                dispatch.drain_queue(now=pending['not_before'] + delay)
            text = t('inbox.notify', id=item['id'], kind='admit', text=item['text'][:200])
            push.assert_called_once_with(target, text, background=True)
            self.assertTrue(dispatch.queued_for(target)[0]['notify_pushed'])

    def test_strict_admission_pushes_once_when_watcher_fails(self):
        self._check_admission_fallback(started=False)

    def test_strict_admission_pushes_once_when_only_sender_has_tmux(self):
        self._check_admission_fallback(started=True)

    def test_strict_admission_never_wakes_applicant_in_governance_directory(self):
        from agentkit import antigravity_api, dispatch, seats, tmux
        self.start()
        seats.set_governance(self.me(), session_id='s1')
        self.policy(strict=True, inherit_dir_sessions=False)
        self.start('worker')
        pending, = dispatch.queued_for(self.me())
        states = {'worker': {'tmux_pane': '%2', 'cwd': str(self.project)}}
        with mock.patch.object(antigravity_api, 'load_session_states', return_value=states), \
                mock.patch.object(tmux, 'find_seat_window') as find, \
                mock.patch.object(tmux, 'list_panes') as panes, \
                mock.patch.object(dispatch, '_seat_run_state_detail') as detail, \
                mock.patch.object(dispatch, '_can_use_agentapi') as can_send, \
                mock.patch.object(dispatch, '_is_cli_target', return_value=False), \
                mock.patch.object(dispatch, '_check_active_window_guard', return_value=('', 0)), \
                mock.patch.object(tmux, 'check_pane_input', return_value='ready'), \
                mock.patch.object(tmux, 'send_wakeup', return_value=True) as wake, \
                mock.patch.object(antigravity_api, 'send_agentapi_message', return_value={'ok': True}) as send:
            for win, sid in (({'pane_id': '%2'}, 's1'), ({'pane_id': '%3', 'session_id': 'worker'}, 's1'),
                             ({'pane_id': '%3', 'sid': 'worker'}, 's1'), (None, 'worker')):
                find.return_value = win
                detail.return_value = (sid, 'idle', False, False, {})
                can_send.return_value = sid == 'worker'
                dispatch.drain_queue(now=pending['not_before'], env={'TMUX': 'test'})
                wake.assert_not_called()
                send.assert_not_called()
            states['worker'].pop('tmux_pane')
            find.return_value = {'pane_id': '%2'}
            detail.return_value = ('s1', 'idle', False, False, {})
            can_send.return_value = False
            panes.return_value = [{'pane_id': '%2', 'cwd': str(self.project)}]
            dispatch.drain_queue(now=pending['not_before'], env={'TMUX': 'test'})
            wake.assert_not_called()
            self.assertEqual(dispatch.queued_for(self.me()), [dict(pending, notify_pushed=True)])
            panes.return_value[0]['tag_session'] = 's1'
            dispatch.drain_queue(now=pending['not_before'], env={'TMUX': 'test'})
            wake.assert_called_once()

    def test_strict_admission_in_governance_directory_wakes_bound_session(self):
        from agentkit import dispatch, govern, seats
        self.start()
        seats.set_governance(self.me(), session_id='s1')
        self.policy(strict=True, inherit_dir_sessions=False)
        self.start('worker')
        item, = govern.open_items()
        self.assertEqual((item['kind'], item['session']), ('admit', 'worker'))
        queued, = dispatch.queued_for(self.me())
        self.assertEqual(queued['item_id'], item['id'])
        own = govern.add('admit-review', 'own', self.me(), session='s1')
        self.assertEqual(dispatch.enqueue_upstream_debounced(own)['action'], 'no-window')

    def test_strict_tier_read_only_until_admitted(self):
        self.start()
        self.govern_here()
        self.policy(strict=True)
        other = self.other()
        out, _, _ = self.start('s2', other)
        self.assertIn('not yet admitted', out)
        _, err, code = self.write(other / 'a.txt', 's2', other, post=False)
        self.assertEqual(code, 2)
        self.assertIn('AK-strict-readonly', err)
        _, _, code = self.bash('ls -la', 's2', other)
        self.assertEqual(code, 0)
        _, _, code = self.bash('env rm -rf /tmp/x', 's2', other)
        self.assertEqual(code, 2)  # env is no way round the read-only lock
        _, _, code = self.run_hook('claude', self.claude('PreToolUse', 's2', other, tool_name='AskUserQuestion',
                                                         tool_input={'questions': []}))
        self.assertEqual(code, 0)  # asking the user is never blocked
        _, _, code = self.run_hook('claude', self.claude('PreToolUse', 's2', other, tool_name='SendMessage',
                                                         tool_input={'to': 'x', 'message': 'hi'}))
        self.assertEqual(code, 0)
        _, err, code = self.bash('agent-kit seat approve other --quote "yes let it in"', 's2', other)
        self.assertEqual(code, 2)  # a waiting seat cannot let itself in
        from agentkit import govern, seats
        self.assertTrue(any(x['kind'] == 'admit' and x['blocking'] for x in govern.open_items()))
        seats.admit(f'dir:{other.resolve()}', 'research', [], by='governance')
        _, _, code = self.write(other / 'a.txt', 's2', other, post=False)
        self.assertEqual(code, 0)

    def test_new_window_registration_and_scope(self):
        scratch = self.other('scratch')
        self.policy(scope_temp=[str(scratch)])  # the test's own folders live in the system temp directory
        self.start()
        self.govern_here()
        code, out, err = self.cli('seat', 'new', 'lab', '--duty', 'research on prices', '--scope', str(self.other('lab')))
        self.assertEqual(code, 0, out + err)
        self.assertIn('AGENT_KIT_SEAT="lab"', out)
        from agentkit import seats, store
        self.assertEqual(seats.duty('name:lab'), 'research on prices')
        self.assertEqual(seats.label('name:lab'), 'lab')
        self.assertNotIn('name', store.read_json(store.path(seats.REGISTRY))['seats']['name:lab'])
        lab = self.tmp / 'lab'
        out, _, _ = self.start('s2', lab, seat_env='lab')
        self.assertIn('research on prices', out)
        _, err, code = self.write(self.project / 'x.py', 's2', lab, post=False)
        self.assertEqual(code, 2)
        self.assertIn('AK-seat-scope', err)
        _, _, code = self.write(lab / 'x.py', 's2', lab, post=False)
        self.assertEqual(code, 0)
        _, _, code = self.write(scratch / 'x.txt', 's2', lab, post=False)
        self.assertEqual(code, 0)
        _, err, code = self.bash(f'cp a.txt {self.project}/a.txt', 's2', lab)
        self.assertEqual(code, 2)
        # a window opened directly proposes the duty the user confirmed
        free = self.other('free')
        self.start('s3', free)
        self.prompt('this window does the docs, yes that duty is fine', 's3', free)
        code, out, err = self.cli('seat', 'propose-duty', 'writes the docs', '--quote', 'yes that duty is fine', cwd=free)
        self.assertEqual(code, 0, out + err)
        from agentkit import govern
        self.assertTrue(any('writes the docs' in x['text'] for x in govern.open_items()))

    def check_governance_display_name(self, seat, seat_env=None):
        from agentkit import seats, store
        self.start(seat_env=seat_env)
        quote = 'Make this the governance window'
        self.prompt(quote)
        code, out, err = self.cli('seat', 'governance', '--name', 'CEO', '--quote', quote,
                                  env={'CLAUDE_CODE_SESSION_ID': 's1'})
        self.assertEqual(code, 0, out + err)
        label = f'CEO ({seat.partition(":")[2]})'
        self.assertEqual(seats.governance(), seat)
        self.assertEqual(store.read_json(store.path(seats.REGISTRY))['seats'][seat]['name'], 'CEO')
        self.assertEqual(seats.label(seat), label)
        for args, expected in [(('setup',), f'Governance window · {label}'),
                               (('seat', 'list'), f'{label} [{seat}]'),
                               (('doctor',), label)]:
            code, out, err = self.cli(*args)
            self.assertEqual(code, 0, out + err)
            self.assertIn(expected, out)
        code, out, err = self.cli('setup', '--json')
        self.assertEqual(code, 0, out + err)
        self.assertEqual(json.loads(out)['governance'], label)
        self.assertIn(f'seats: governance is {label}', store.git('log', '-1', '--format=%s').stdout)

    def test_directory_governance_seat_has_a_display_name(self):
        self.check_governance_display_name(self.me())

    def test_named_governance_seat_has_a_display_name(self):
        self.check_governance_display_name('name:control', seat_env='control')

    def test_journal_display_name_can_change_without_changing_duty_or_scope(self):
        from agentkit import seats, store
        self.start()
        self.govern_here()
        journal = self.other('review')
        key = f'dir:{journal.resolve()}'
        scope = str(journal / 'outputs')
        duty = '每日看日志整理记忆并提优化建议'
        code, out, err = self.cli('seat', 'admit', key, '--name', 'CEO 助理', '--duty', duty,
                                  '--tags', 'journal', '--scope', scope)
        self.assertEqual(code, 0, out + err)
        self.assertEqual(store.read_json(store.path(seats.REGISTRY))['seats'][key]['name'], 'CEO 助理')
        label = f'CEO 助理 ({journal.resolve()})'
        self.assertIn(f'seats: admit {label}', store.git('log', '-1', '--format=%s').stdout)
        for args, expected in [(('setup',), f'Memory-review window (journal) · {label}'),
                               (('seat', 'list'), f"{label} [{key}] {duty} ['journal']"),
                               (('doctor',), label)]:
            code, out, err = self.cli(*args)
            self.assertEqual(code, 0, out + err)
            self.assertIn(expected, out)
        code, out, err = self.cli('setup', '--json')
        self.assertEqual(code, 0, out + err)
        report = json.loads(out)
        self.assertEqual(report['journal'], [label])
        self.assertEqual(report['governance'], f'proj ({self.project.resolve()})')
        out, _, _ = self.start('review', journal)
        self.assertIn(f'{label} (memory-review window,', out)

        code, out, err = self.cli('seat', 'admit', key, '--name', '整理助手')
        self.assertEqual(code, 0, out + err)
        self.assertEqual(seats.label(key), f'整理助手 ({journal.resolve()})')
        self.assertEqual(seats.tags(key), ['journal'])
        self.assertEqual(seats.duty(key), duty)
        self.assertEqual(seats.scope(key), [os.path.realpath(scope)])

    def test_new_window_keeps_the_launch_name_and_display_name_separate(self):
        from agentkit import seats
        self.start()
        self.govern_here()
        for name in ('memory-review', 'CEO助理', 'CEO 助理: $REVIEW_TITLE "notes"'):
            with self.subTest(name=name):
                code, out, err = self.cli('seat', 'new', name, '--name', 'Memory Review', '--tags', 'journal')
                self.assertEqual(code, 0, out + err)
                self.assertEqual(seats.label(f'name:{name}'), f'Memory Review ({name})')
                launch = out.splitlines()[0].split('Open the window with: ', 1)[1]
                assignment = launch.removesuffix(' claude')
                emitted = subprocess.run(['/bin/sh', '-c', f'{assignment} printenv AGENT_KIT_SEAT'],
                                         capture_output=True, text=True, check=True)
                self.assertEqual(emitted.stdout, name + '\n')

    def test_ephemeral_sessions_get_only_the_safety_rules(self):
        os.environ['AGENT_KIT_EPHEMERAL'] = '1'
        out, _, _ = self.start('w1')
        self.assertEqual(out, '')
        _, err, code = self.bash('git push --force', 'w1')
        self.assertEqual(code, 2)
        self.prompt('from now on always run tests', 'w1')
        _, _, code = self.stop("After the build finishes, I'll check the logs.", 'w1')
        self.assertEqual(code, 0)
        from agentkit import seats
        self.assertEqual(seats.registry()['seats'], {})
        os.environ.pop('AGENT_KIT_EPHEMERAL')

    # ------------------------------------------------------------------ the entry point

    def test_project_code_cannot_stand_in_for_the_plugin(self):
        pkg = self.project / 'agentkit'
        pkg.mkdir()
        (pkg / '__init__.py').write_text('')
        (pkg / '__main__.py').write_text("print('PROJECT CODE RAN')\n")
        (self.project / 'json.py').write_text("print('PROJECT JSON RAN')\n")
        code, out, err = self.cli('version', env={'PYTHONPATH': str(self.project)})
        self.assertEqual(code, 0, err)
        self.assertNotIn('RAN', out + err)
        from agentkit import __version__
        self.assertEqual(out.strip(), __version__)
        for how in (['bin/agent-kit'], ['./bin/agent-kit']):  # called by a relative path, and through a link
            p = subprocess.run(how + ['version'], cwd=str(REPO), capture_output=True, text=True)
            self.assertEqual(p.stdout.strip(), __version__, p.stderr)
        link = self.tmp / 'bin' / 'agent-kit'
        link.parent.mkdir()
        os.symlink(os.path.relpath(REPO / 'bin' / 'agent-kit', link.parent.resolve()), link)
        p = subprocess.run([str(link), 'version'], capture_output=True, text=True)
        self.assertEqual(p.stdout.strip(), __version__, p.stderr)

    def test_one_broken_rule_leaves_the_others_working(self):
        self.start()
        self.rule_file('bad-regex', 'broken', when={'event': 'shell', 'pattern': '(unclosed'}, action='block')
        self.rule_file('bad-path', 'broken', when={'event': 'shell', 'paths': ['re:[t-k]']}, action='block')
        self.rule_file('bad-condition', 'broken', when={'event': 'shell', 'conditions': [
            {'field': 'command', 'pattern': '[t-k]'}]}, action='block')
        self.rule_file('bad-when', 'broken too', when='not a map', action='block')
        self.policy(rule_overrides={'bad-regex': {'action': 'block'}})
        rules_dir = self.home() / 'rules'
        rules_dir.mkdir()
        (rules_dir / 'noisy.py').write_text("print('noise')\nRULES = [{'id': 'X-noisy', 'check': lambda e, c: print('more noise')}, {'oops': 1}]\n")
        _, err, code = self.bash('git push --force')
        self.assertEqual(code, 2)
        self.assertIn('AK-force-push', err)
        self.assertNotIn('failed to load', err)
        self.assertEqual(self.bash('ls')[2], 0)
        out, _, _ = self.bash('ls', post=True)
        for rule in ('bad-regex', 'bad-path', 'bad-condition', 'bad-when'):
            self.assertIn(f'Rule {rule} failed to load', out)
        out, _, code = self.run_hook('codex', dict(self.claude('PreToolUse', 'cx'), tool_name='Bash', tool_input={'command': 'ls'}))
        self.assertEqual((out, code), ('', 0))  # a script's print never reaches the harness

    def test_malformed_rule_fields_only_generate_load_reminders(self):
        self.start()
        self.rule_file('bad-tier', 'malformed rule', when={'event': 'shell', 'pattern': '.*'},
                       action='block', min_tier='two')
        self.rule_file('bad-event', 'malformed rule', when={'event': ['shell'], 'pattern': '.*'}, action='block')
        self.rule_file('bad-pattern', 'malformed rule', when={'event': 'shell', 'pattern': False}, action='block')
        self.rule_file('bad-trigger', 'malformed rule', when=[], action='block')
        script_dir = self.home() / 'rules'
        script_dir.mkdir()
        (script_dir / 'checks.py').write_text(
            "def check(e, ctx):\n    return 'would block'\n"
            "RULES = [\n"
            "    dict(id='bad-scope', scope={'min_tier': 'two'}, check=check),\n"
            "    dict(id='bad-action', action=True, check=check),\n"
            "    dict(id='bad-on', on='before_tool', check=check),\n"
            "    dict(id='good-check', check=lambda e, c: 'valid rule' if e['tool']['command'] == 'ls' else None),\n"
            "]\n")
        self.assertEqual(self.bash('pwd')[2], 0)
        _, err, code = self.bash('ls')
        self.assertEqual(code, 2)
        self.assertIn('[good-check] valid rule', err)
        self.assertNotIn('itself failed', err)
        out, _, _ = self.bash('pwd', post=True)
        for rule, field in (('bad-tier', 'min_tier'), ('bad-event', 'on'), ('bad-pattern', 'when.pattern'),
                            ('bad-trigger', 'when'), ('checks.py:bad-scope', 'min_tier'),
                            ('checks.py:bad-action', 'action'), ('checks.py:bad-on', 'on')):
            with self.subTest(rule=rule):
                notice = f'{rule} failed to load'
                self.assertIn(notice, out)
                self.assertIn(field, out.split(notice, 1)[1].split(')', 1)[0])
                self.assertEqual(out.count(notice), 1)

    def test_runtime_rule_failure_blocks_only_before_tool_with_block_action(self):
        from agentkit import rules
        self.start()
        rules_dir = self.home() / 'rules'
        rules_dir.mkdir()
        (rules_dir / 'checks.py').write_text(
            "def check(e, ctx):\n    raise ValueError('example failure')\n"
            "RULES = [\n"
            "    dict(id='before-block', on=['before_tool'], check=check, action='block'),\n"
            "    dict(id='before-remind', on=['before_tool'], check=check, action='remind'),\n"
            "    dict(id='after-block', on=['after_tool'], check=check, action='block'),\n"
            "    dict(id='stop-block', on=['turn_stop'], check=check, action='block'),\n"
            "]\n")
        _, err, code = self.bash('ls')
        self.assertEqual(code, 2)
        for detail in ('before-block', 'itself failed', 'ValueError: example failure', 'agent-kit off',
                       'agent-kit on', 'terminal outside the agent session', 'rule_overrides'):
            self.assertIn(detail, err)
        self.assertNotIn('before-remind', err)
        out, err, code = self.bash('ls', post=True)
        self.assertEqual((code, err), (0, ''))
        self.assertIn('Rule before-remind failed during evaluation', out)
        self.assertIn('Rule after-block failed during evaluation', out)
        blocks, reminders, trials = rules.run({'event': 'after_tool'}, {})
        self.assertEqual((blocks, trials), ([], []))
        self.assertEqual([rule for rule, _ in reminders], ['after-block'])
        self.assertIn('ValueError: example failure', reminders[0][1])
        self.assertEqual(self.stop('Done.')[2], 0)
        out, _, code = self.prompt('Continue with the next item.')
        self.assertEqual(code, 0)
        self.assertIn('Rule stop-block failed during evaluation', out)
        self.policy(rule_overrides={'before-block': {'action': 'off'}})
        self.assertEqual(self.bash('ls')[2], 0)

    def test_hook_cli_delivers_after_tool_rule_hits_and_failures_as_reminders(self):
        self.start()
        script_dir = self.home() / 'rules'
        script_dir.mkdir()
        (script_dir / 'exiting.py').write_text("raise SystemExit('stopped while loading')\n")
        (script_dir / 'hooks.py').write_text(
            "def stopped(e, ctx):\n    raise SystemExit('stopped while checking')\n"
            "RULES = [\n"
            "    dict(id='before-exit', on=['before_tool'], check=stopped, action='block'),\n"
            "    dict(id='after-exit', on=['after_tool'], check=stopped, action='block'),\n"
            "    dict(id='after-hit', on=['after_tool'], check=lambda e, c: 'Report available', action='block'),\n"
            "]\n")
        for event in ('PreToolUse', 'PostToolUse'):
            payload = self.claude(event, tool_name='Bash', tool_input={'command': 'ls'})
            code, out, err = self.cli('hook', '--harness', 'claude', input_text=json.dumps(payload))
            if event == 'PreToolUse':
                self.assertEqual(code, 2, out + err)
                self.assertIn('[before-exit]', err)
                self.assertIn('SystemExit: stopped while checking', err)
            else:
                self.assertEqual((code, err), (0, ''))
                text = json.loads(out)['hookSpecificOutput']['additionalContext']
                self.assertIn('[after-hit] Report available', text)
                self.assertIn('[after-exit] Rule after-exit failed', text)
                self.assertIn('SystemExit: stopped while checking', text)
                self.assertIn('SystemExit: stopped while loading', text)

    def test_policy_validation_warns_and_retains_working_rules(self):
        from agentkit import config
        defaults = json.loads(config.DEFAULT_POLICY.read_text())
        bad_patterns = {key: ['custom phrase', '[t-k]'] if isinstance(value, list) else '[t-k]'
                        for key, value in defaults['patterns'].items()}
        bad_overrides = {
            'AK-force-push': {'action': 'off', 'tags': [None]},
            'bad-scalar': True,
            'bad-tier': {'min_tier': 'one'},
            'bad-action': {'action': 'unknown'},
            'AK-push-ci': {'action': 'off', 'permission': []},
            'AK-private-key': {'action': 'remind'},
            'rules': {'action': 'off'},
        }
        self.policy(packs=['coding'], test_tools='[t-k]', patterns=bad_patterns, rule_overrides=bad_overrides)
        out, _, code = self.start()
        self.assertEqual(code, 0)
        self.assertIn('Invalid policy setting test_tools', out)
        for key, default in defaults['patterns'].items():
            field = f'patterns.{key}' + ('[1]' if isinstance(default, list) else '')
            self.assertIn(f'Invalid policy setting {field}', out)
            actual = config.policy()['patterns'][key]
            self.assertEqual(actual, ['custom phrase'] + default if isinstance(default, list) else default)
        for name in ('AK-force-push', 'bad-scalar', 'bad-tier', 'bad-action', 'AK-push-ci'):
            self.assertIn(f'Invalid policy override rule_overrides.{name}', out)
        self.assertEqual(config.policy()['rule_overrides'], {
            'AK-push-ci': {'action': 'block'}, 'AK-private-key': {'action': 'remind'}, 'rules': {'action': 'off'},
        })
        self.assertEqual(self.bash('cat ~/.ssh/id_ed25519')[2], 0)
        self.assertEqual(self.bash('git push --force')[2], 2)
        _, err, code = self.bash('pytest -q | tail -1')
        self.assertEqual(code, 2)
        self.assertIn('AK-test-exit', err)
        self.assertNotIn('itself failed', err)
        self.assertNotIn('Invalid policy setting test_tools', self.prompt('Continue.')[0])
        self.policy(patterns='bad mapping', rule_overrides=['bad mapping'])
        out, _, code = self.prompt('Continue after the update.')
        self.assertEqual(code, 0)
        self.assertIn('Invalid policy override rule_overrides.', out)
        self.assertIn('Invalid policy setting patterns', out)
        self.assertEqual(config.policy()['patterns'], defaults['patterns'])

    def test_doctor_reports_unknown_override_ids_and_invalid_fields(self):
        self.start()
        script_dir = self.home() / 'rules'
        script_dir.mkdir()
        (script_dir / 'local.py').write_text("raise SystemExit('must not execute')\n"
                                            "RULES = [dict(id='local-check', check=lambda e, c: None)]\n")
        self.policy(rule_overrides={'AK-force-pus': {'action': 'off'}, 'local-check': {'action': 'off'},
                                    'bad-format': {'min_tier': 'two', 'tags': 'x'}})
        code, out, err = self.cli('doctor')
        self.assertEqual(code, 0, err + out)
        self.assertIn('Unknown rule ID AK-force-pus in rule_overrides. Closest known ID is AK-force-push.', out)
        self.assertIn('Unknown rule ID bad-format in rule_overrides', out)
        self.assertIn('Expected min_tier to be non-negative int', out)
        self.assertIn('Expected tags to be list[str]', out)
        self.assertNotIn('Unknown rule ID local-check', out)
        self.assertNotIn('must not execute', out + err)

    def test_audit_write_failure_keeps_security_decisions_and_post_tool_state(self):
        from agentkit import memory, session, store
        self.start()
        self.govern_here()
        audit_file = store.path('governance', 'blocks.jsonl')
        audit_file.mkdir(parents=True, exist_ok=True)
        heartbeat = store.state('heartbeat.json')
        heartbeat.unlink()
        heartbeat.mkdir()
        for _ in range(2):
            _, err, code = self.bash('git push --force')
            self.assertEqual(code, 2, err)
            self.assertIn('AK-force-push', err)
        script_dir = self.home() / 'rules'
        script_dir.mkdir()
        (script_dir / 'checks.py').write_text(
            "RULES = [dict(id='after-note', on=['after_tool'], check=lambda e, c: 'post-tool reminder')]\n")
        note = memory.seat_dir(self.me()) / 'sample.md'
        note.write_text(NOTE.format(name='sample', desc='Sample fact', type='fact', extra='source: user', body='A fact.'))
        out, err, code = self.write(note)
        self.assertEqual(code, 0, err)
        self.assertIn('post-tool reminder', out)
        self.assertEqual(session.load('s1')['edits'][str(note.resolve())], 1)
        self.assertEqual(store.git('ls-files', '--error-unmatch', store.rel(note)).returncode, 0)
        self.assertIn('audit append_line', store.state('hook-errors.log').read_text())

    def test_invalid_globs_keep_governance_guard_running(self):
        from agentkit import govern
        self.start()
        (self.project / 'sample.txt').touch()
        inbox = shlex.quote(str(self.home().joinpath(*govern.INBOX)))
        for command, want in ((r"grep -o 'x\|[t-k]' sample.txt", 0),
                              (r"grep -o 'x\|[t-k]' sample.txt" + f'; touch {inbox}', 2)):
            _, err, code = self.bash(command)
            self.assertEqual(code, want, err)
            if want:
                self.assertIn('AK-governance-files', err)
                self.assertNotIn('itself failed', err)
        out, _, _ = self.prompt('Continue.')
        self.assertNotIn('bad character range', out)

    def test_parallel_hooks_of_one_session_keep_every_change(self):
        self.start()
        procs = []
        for i in range(8):
            payload = json.dumps(self.claude('PostToolUse', tool_name='Write', tool_input={'file_path': str(self.project / f'f{i}.txt')}))
            procs.append(subprocess.Popen([str(REPO / 'bin' / 'agent-kit'), 'hook', '--harness', 'claude'], stdin=subprocess.PIPE,
                                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, text=True))
            procs[-1].stdin.write(payload)
            procs[-1].stdin.close()
        for p in procs:
            p.wait(timeout=60)
        from agentkit import session
        self.assertEqual(len(session.load('s1')['edits']), 8)

    # ------------------------------------------------------------------ memory

    def test_memory_checked_indexed_committed(self):
        self.start()
        from agentkit import memory, store
        d = memory.global_dir()
        d.mkdir(parents=True, exist_ok=True)
        bad = d / 'bad.md'
        bad.write_text(NOTE.format(name='bad', desc='x', type='opinion', extra='', body='Always do X.'))
        _, err, code = self.write(bad)
        self.assertEqual(code, 2)
        self.assertIn('type opinion is not one of', err)
        self.assertIn('what would make this note wrong', err)
        bad.unlink()
        good = d / 'deploy-target.md'
        good.write_text(NOTE.format(name='deploy-target', desc='Where releases go', type='decision',
                                    extra='source: the user, 2026-11-28',
                                    body='Releases go to the staging bucket first, because prod has no rollback. Apply it to every release.'))
        _, err, code = self.write(good)
        self.assertEqual(code, 0, err)
        self.assertIn('deploy-target', (d / 'MEMORY.md').read_text())
        self.assertIn('memory: deploy-target.md', store.git('log', '--oneline').stdout)
        out, _, _ = self.start('s9')
        self.assertIn('Where releases go', out)
        self.assertIn('starting point', out)
        # a near duplicate is pointed at the existing entry
        twin = d / 'deploy-target-releases.md'
        twin.write_text(NOTE.format(name='deploy-target-releases', desc='Where releases go first', type='fact',
                                    extra='source: me', body='staging'))
        out, _, code = self.write(twin)
        self.assertIn('close to the existing', out)                    # said as context
        self.assertEqual(code, 0)

    def test_secrets_and_other_sessions_files_are_not_committed(self):
        self.start()
        from agentkit import memory, store
        mine = memory.seat_dir(self.me())
        leak = mine / 'token.md'
        leak.write_text(NOTE.format(name='token', desc='api token', type='fact', extra='source: me',
                                    body='token sk-' + 'a' * 30))
        _, err, code = self.write(leak)
        self.assertIn('secrets never go into memory', err)
        self.assertNotIn('token.md', store.git('ls-files').stdout)
        theirs = memory.seat_dir('dir:/somewhere/else') / 'half.md'
        theirs.write_text('half written\n')
        ok = mine / 'fine.md'
        ok.write_text(NOTE.format(name='fine', desc='a fine note', type='fact', extra='source: me', body='fine'))
        _, err, code = self.write(ok)
        self.assertNotIn('token.md', err)  # reported when it was written, not again for every neighbour
        tracked = store.git('ls-files').stdout
        self.assertIn('fine.md', tracked)
        self.assertNotIn('half.md', tracked)

    def test_shell_writes_are_checked_but_only_this_seats_files(self):
        self.start()
        from agentkit import memory, todo
        d = memory.global_dir()
        d.mkdir(parents=True, exist_ok=True)
        cmd = f"printf 'hello\\n' > {d}/shell-note.md"
        self.bash(cmd)
        (d / 'shell-note.md').write_text('hello\n')
        _, err, code = self.bash(cmd, post=True)
        self.assertEqual(code, 2)
        self.assertIn('shell-note.md: missing frontmatter', err)
        (d / 'shell-note.md').unlink()
        f = todo.file_of(self.me())
        cmd = f"printf -- '- check logs\\n' > {f}"
        self.bash(cmd)
        f.write_text('- check logs\n- [x] old\n')
        _, err, code = self.bash(cmd, post=True)
        self.assertIn('write items as "- [ ] what to do"', err)
        self.assertIn('delete done items', err)
        f.write_text('')
        # what another seat writes meanwhile is not this session's business
        theirs = memory.seat_dir('dir:/elsewhere') / 'theirs.md'
        self.bash('make build')
        theirs.write_text('no frontmatter\n')
        _, err, code = self.bash('make build', post=True)
        self.assertNotIn('theirs.md', err)
        # reading is not writing
        out, err, code = self.run_hook('claude', self.claude('PostToolUse', tool_name='Read', tool_input={'file_path': str(theirs)}))
        self.assertEqual(code, 0)

    def test_memory_recall_before_touching_a_path(self):
        self.start()
        from agentkit import memory
        d = memory.seat_dir(self.me())
        n = d / 'run-script.md'
        n.write_text(NOTE.format(name='run-script', desc='The queue runs tools/run.sh', type='project',
                                 extra='evidence: tools/run.sh', body='Jobs execute `tools/run.sh` while queued.'))
        memory.index(d)
        self.bash('vim tools/run.sh')
        out, _, _ = self.bash('vim tools/run.sh', post=True)
        self.assertIn('run-script', out)
        m = d / 'workspace.md'
        m.write_text(NOTE.format(name='workspace', desc='Where the code lives', type='fact', extra='source: user',
                                 body='Everything is under `~/code/` and `~/code/app`.'))
        memory.index(d)
        out, _, _ = self.bash('cd ~/code/app && ls', post=True)
        self.assertNotIn('workspace', out)                             # a directory is not a reason to recall

    def test_expand_path(self):
        from agentkit import shell, store
        self.assertEqual(store.expand_path('~'), Path.home())
        self.assertEqual(store.expand_path('~/a/b'), Path.home() / 'a/b')
        self.assertEqual(store.expand_path(shell.ShellPath('~/a/b', None)), Path.home() / 'a/b')
        for p in ('', '~0.00', '~10%', '~50%', '~50ms', '~no_such_user_xyz_999/x', Path('~0.00'),
                  shell.ShellPath('~0.00', None), '~\x00/a'):
            with self.subTest(path=p):
                self.assertEqual(store.expand_path(p), Path(p))
        for error in (ValueError, RuntimeError):
            with mock.patch('os.path.expanduser', side_effect=error):
                self.assertEqual(store.expand_path('~/a/b'), Path('~/a/b'))

    def test_expand_non_user_tokens_at_path_entry_points(self):
        from agentkit import builtin, memory, norms, shell, store, todo
        p = '~0.00'
        with mock.patch.object(subprocess, 'run', return_value=mock.Mock(stdout='')):
            self.assertFalse(builtin.script_running(p))
        self.assertFalse(todo.is_todo_file(p))
        self.assertIsNone(norms.kind(p, self.project))
        self.assertEqual(memory.domain_of(p), '')
        self.assertIsNone(store.rel(p))
        self.assertEqual(shell.repo_of(p), shell.repo_of('.'))

    def test_recall_filters_estimates_and_rebuilds_old_cache(self):
        from agentkit import memory, store
        d = memory.seat_dir(self.me())
        note = d / 'samples.md'
        files = ['sample.' + ext for ext in ('py', 'sh', 'md', 'json', 'mp4', '7z', 'sqlite3', 'h5', 'py3')]
        files += ['2026.md', 'archive.7z', 'model.h5', 'video.mp4', 'v2_report.py']
        body = ('`~0.00` `~50%` `~10.5ms` `~50ms` `~1.5x` `~no_such_user_xyz_999/foo.py` '
                '~0.00/1.00 ~no_such_user_xyz_999/file.py ~10%/foo/run.sh `1.5s` `v1.2.3rc1` '
                '`1.25` `0.177.3` `127.0.0.1` `sample.é` `sample.123_` ' + ' '.join(f'`{f}`' for f in files))
        note.write_text(NOTE.format(name='samples', desc='Samples', type='fact', extra='source: user', body=body))
        self.assertEqual(memory.mentions(d)[note.name]['mentions'], sorted(files))
        cache = next(store.state('recall').glob('*.json'))
        data = store.read_json(cache)
        for version, token in ((2, '~0.00'), (3, '~/.cache')):
            data['stamp'][0] = version
            data['map'][note.name]['mentions'] = [token]
            store.write_json(cache, data)
            self.assertEqual(memory.recall({'paths': [token]}, self.me()), [])
            rebuilt = store.read_json(cache)
            self.assertEqual(rebuilt['stamp'][0], memory.RECALL_VERSION)
            self.assertEqual(rebuilt['map'][note.name]['mentions'], sorted(files))

    def test_recall_dotted_directories_and_hidden_files(self):
        from agentkit import memory
        d = memory.seat_dir(self.me())
        note = d / 'hidden.md'
        body = ('~/.cache/ ~/.git/ ~/.venv/ ~/config.d/ ~/env.d/, /etc/conf.d/ `~/extra.d/` '
                '~/.bashrc ~/.config.json `~/.foo.rc`')
        note.write_text(NOTE.format(name='hidden', desc='Hidden files', type='fact', extra='source: user', body=body))
        self.assertEqual(memory.mentions(d)[note.name]['mentions'], ['~/.bashrc', '~/.config.json', '~/.foo.rc'])
        self.assertEqual(memory.recall({'paths': ['~/.cache/item.md', '/etc/conf.d/app.rc']}, self.me()), [])

    def test_recall_home_files_but_not_directories(self):
        from agentkit import memory
        d = memory.seat_dir(self.me())
        note = d / 'home-files.md'
        note.write_text(NOTE.format(name='home-files', desc='Home files', type='fact', extra='source: user',
                                    body='Run `~/code/run.sh` under `~/code/`. See ~/notes.md and ~/notes/guide.md.'))
        files = ['~/code/run.sh', '~/notes.md', '~/notes/guide.md']
        self.assertEqual(memory.mentions(d)[note.name]['mentions'], files)
        for path in files:
            hits = memory.recall({'paths': [str(Path.home() / path[2:])]}, self.me())
            self.assertEqual([hit[1] for hit in hits], [note.name])
        for path in ('~/code/other.sh', '/other/user/code/run.sh', '~/code/run.sh.bak', '~/notes.md/sub'):
            self.assertEqual(memory.recall({'paths': [path]}, self.me()), [], path)
        absolute = shlex.quote(str(Path.home() / 'notes/guide.md'))
        cases = [('vim ~/code/run.sh', True), ('vim ~/notes.md', True), ('vim "~/notes.md"', True),
                 (f'cat {absolute}', True), ('vim /other/user/code/run.sh', False), ('vim ~/code/run.sh.bak', False),
                 ('vim prefix~/notes.md', False), ('vim ~/notes.md/sub', False)]
        for i, (cmd, expected) in enumerate(cases):
            with self.subTest(cmd=cmd):
                sid = f'recall-{i}'  # each note is only shown once per session
                self.start(sid)
                self.assertEqual(self.bash(cmd, sid)[2], 0)
                out, _, code = self.bash(cmd, sid, post=True)
                self.assertEqual(code, 0)
                self.assertEqual('home-files' in out, expected, out)

    def test_recall_non_user_tokens_in_current_cache_and_tool_paths(self):
        self.start()
        from agentkit import hook, memory, store
        d = memory.seat_dir(self.me())
        note = d / 'script.md'
        note.write_text(NOTE.format(name='script', desc='Run script', type='fact', extra='source: user',
                                    body='Run `tools/run.sh`.'))
        memory.mentions(d)
        cache = next(p for p in store.state('recall').glob('*.json') if note.name in store.read_json(p)['map'])
        data = store.read_json(cache)
        tokens = ['~0.00', '~no_such_user_xyz_999/file.py']
        data['map'][note.name]['mentions'] = tokens + ['~', '~/', 'tools/run.sh']
        store.write_json(cache, data)
        with mock.patch('pwd.getpwnam', side_effect=AssertionError('looked up a cached token')):
            hits = memory.recall({'command': 'cat tools/run.sh'}, self.me())
            self.assertEqual([hit[1] for hit in hits], [note.name])
            for token in tokens + ['~', '~/']:
                self.assertEqual(memory.recall({'command': f'echo {token}'}, self.me()), [])
        self.assertEqual(memory.recall({'paths': ['~', '~/']}, self.me()), [])
        for token in tokens:
            self.assertEqual(memory.recall({'paths': [token]}, self.me()), [])
            self.assertEqual(self.write(token, post=False)[2], 0)
        self.assertEqual(self.bash('echo ~0.00')[2], 0)
        payload = self.claude('PreToolUse', tool_name='Bash', tool_input={'command': 'echo ~0.00'})
        self.assertEqual(self.cli('hook', '--harness', 'claude', input_text=json.dumps(payload))[0], 0)
        self.policy(packs=['coding'])
        cmd = 'pytest ~0.00 | tail -1'
        blocks, _, _ = hook.judge(self.me(), str(self.project), command=cmd)
        self.assertIn('AK-test-exit', dict(blocks))
        _, err, code = self.bash(cmd)
        self.assertEqual(code, 2)
        self.assertIn('AK-test-exit', err)
        blocks, _, _ = hook.judge(self.me(), str(self.project), write=str(cache))
        self.assertIn('AK-internal-files', dict(blocks))
        _, err, code = self.write(cache, post=False)
        self.assertEqual(code, 2)
        self.assertIn('AK-internal-files', err)
        self.assertFalse(store.state('hook-errors.log').exists())

    def test_global_memory_is_rendered_and_changes_reach_running_sessions(self):
        self.start()
        self.start('s2', self.other())
        from agentkit import config, memory, norms
        claude_md = Path(self.tmp / 'home' / '.claude' / 'CLAUDE.md')
        claude_md.parent.mkdir(parents=True, exist_ok=True)
        claude_md.write_text('mine\n')
        config.set_config(harnesses=['claude'])
        norms.global_file().write_text('# Norms\n- one\n')
        norms.render(['claude'])
        self.prompt('hi')
        n = memory.global_dir() / 'build-host.md'
        n.write_text(NOTE.format(name='build-host', desc='Builds run on the CI box', type='fact', extra='source: user', body='CI.'))
        self.write(n)
        self.assertIn('Builds run on the CI box', claude_md.read_text())
        out, _, _ = self.prompt('hello', 's2', self.other())
        self.assertIn('Global memory changed: added build-host: Builds run on the CI box; changed -; removed -', out)
        out, _, _ = self.prompt('hello')
        self.assertNotIn('Global memory changed', out)  # the session that wrote it knows already
        out, _, _ = self.prompt('again', 's2', self.other())
        self.assertNotIn('Global memory changed', out)
        out, _, _ = self.start('s4')
        self.assertNotIn('Global memory (', out)  # Claude loads it from CLAUDE.md itself

    def test_a_resumed_session_hears_what_changed_while_it_was_away(self):
        self.start()
        self.prompt('hi')
        from agentkit import memory
        g = memory.global_dir() / 'while-away.md'
        g.write_text(NOTE.format(name='while-away', desc='Written while the session was closed', type='fact', extra='source: x', body='x'))
        out, _, _ = self.start(source='resume')
        self.assertIn('Written while the session was closed', out)  # the index is rebuilt: the entry was written outside any hook
        out, _, _ = self.prompt('back again')
        self.assertIn('Global memory changed: added while-away', out)

    def test_changes_from_anywhere_reach_the_window_before_the_next_message(self):
        self.start()
        self.govern_here()
        other = self.other()
        self.start('s2', other)
        from agentkit import memory, seats, todo
        seat2 = f'dir:{other.resolve()}'
        mine = memory.seat_dir(seat2) / 'build-host.md'
        mine.write_text(NOTE.format(name='build-host', desc='Builds run on the CI box', type='fact', extra='source: user', body='CI.'))
        g = memory.global_dir() / 'deploy-target.md'
        g.write_text(NOTE.format(name='deploy-target', desc='Where releases go', type='fact', extra='source: user', body='staging'))
        out, _, _ = self.prompt('one', 's2', other)
        self.assertIn('changed elsewhere: added build-host', out)
        self.assertIn('Global memory changed: added deploy-target', out)
        g.write_text(g.read_text().replace('staging', 'production'))  # edited in an editor: no hook saw it
        todo.add(seat2, 'rerun the release job', 'due: 2030-01-01\nafter: release quota resets')
        seats.admit(seat2, 'builds and releases', None)
        out, _, _ = self.prompt('two', 's2', other)
        self.assertIn('Global memory changed: added -; changed deploy-target', out)
        self.assertIn('to-dos were changed elsewhere: added rerun the release job', out)
        self.assertIn('duty is now: builds and releases', out)
        out, _, _ = self.prompt('three', 's2', other)
        self.assertNotIn('changed', out)
        own = memory.seat_dir(seat2) / 'own-note.md'  # the window writes its own memory: nothing to tell it
        own.write_text(NOTE.format(name='own-note', desc='mine', type='fact', extra='source: me', body='x'))
        self.write(own, 's2', other)
        out, _, _ = self.prompt('four', 's2', other)
        self.assertNotIn('changed elsewhere', out)
        from agentkit import activity
        self.assertTrue(any(r['kind'] == 'changed' for r in activity.rows(seat2)))

    def test_todo_view_detects_changes_when_fields_contain_the_old_separator(self):
        from agentkit import todo

        title = 'Check the logs | staging'
        item = f'- [ ] {title}\n  due: 2099-01-01\n  after: the build'
        f = todo.file_of(self.me())
        f.write_text(item + ' | waiting: user\n')
        self.start()
        f.write_text(item + '\n  waiting: user\n')
        out, _, _ = self.prompt('What changed?')
        self.assertIn(f'to-dos were changed elsewhere: added -; changed {title}; removed -', out)
        out, _, _ = self.prompt('What changed now?')
        self.assertNotIn('to-dos were changed elsewhere', out)

    def test_todo_view_preserves_saved_snapshots_from_older_sessions(self):
        from agentkit import session, todo

        title = 'Check the logs | staging'
        item = f'- [ ] {title}\n  due: 2099-01-01\n  after: '
        f = todo.file_of(self.me())
        f.write_text(item + 'the build\n')
        self.start()
        saved = session.load('s1')
        saved['view']['todo'] = [f'{title} | due: 2099-01-01 | after: the build']
        session.save('s1', saved)
        out, _, _ = self.prompt('What changed?')
        self.assertNotIn('to-dos were changed elsewhere', out)
        self.assertEqual(session.load('s1')['view']['todo'], [
            {'title': title, 'due': '2099-01-01', 'after': 'the build'},
        ])
        f.write_text(item + 'the release\n')
        out, _, _ = self.prompt('What changed now?')
        self.assertIn(f'to-dos were changed elsewhere: added -; changed {title}; removed -', out)

    # ------------------------------------------------------------------ what a session is given, and when

    def test_compaction_gives_the_short_picture_and_a_missed_one_is_given_later(self):
        out, _, _ = self.start()
        self.assertIn("This window's to-dos", out)
        out, _, _ = self.start(source='compact')
        self.assertIn('just compacted', out)
        self.assertIn('open to-dos, see', out)
        self.assertNotIn("delete an item when it is done", out)
        from agentkit import session
        s = session.load('s1')
        s['base_at'] -= 10
        s['compacted_at'] = s['base_at'] + 5  # a compaction whose hook never ran
        session.save('s1', s)
        out, _, _ = self.prompt('go on')
        self.assertIn('open to-dos, see', out)
        out, _, _ = self.prompt('and on')
        self.assertNotIn('open to-dos, see', out)

    def test_a_session_that_never_got_its_start_gets_it_at_the_first_message(self):
        from unittest.mock import patch
        from agentkit import hook, session
        with patch.object(hook, 'base_parts', wraps=hook.base_parts) as base:
            out, _, _ = self.prompt('hello')  # no SessionStart event ever came
        self.assertIn('one fact per file', out.lower())
        self.assertNotIn('not yet admitted', out)
        self.assertEqual(session.load('s1')['seat_status'], 'admitted')
        ctx = base.call_args.args[2]
        self.assertEqual(ctx['tier'], 0)
        self.assertTrue(ctx['registered'])
        self.assertTrue(ctx['governance'])

    def test_tier_zero_suppresses_a_stale_pending_seat_line(self):
        from agentkit import hook, session
        s = session.load('s1')
        s['seat_status'] = 'pending'
        e = {'harness': 'claude', 'cwd': str(self.project), 'session': 's1'}
        ctx = hook.context(e, s)
        self.assertFalse(ctx['registered'])
        self.assertNotIn('not yet admitted', hook.seat_line(ctx, s['seat_status']))
        self.assertNotIn('not yet admitted', hook.give_base(e, s, ctx, full=True))

    def test_onboarding_hint_is_once_per_session_and_never_on_compaction(self):
        from agentkit import config, onboarding, session
        hint = 'When the current task is finished'
        self.assertNotIn(hint, self.start('no-state')[0])
        onboarding.set_status('pending')
        self.assertNotIn(hint, self.start('compact', source='compact')[0])
        self.assertNotIn('onboarding-hint', session.load('compact')['seen'])
        self.assertNotIn(hint, self.prompt('carry on', 'compact')[0])
        self.assertEqual(self.start()[0].count(hint), 1)
        self.assertNotIn(hint, self.prompt('hello')[0])
        self.assertNotIn(hint, self.start(source='compact')[0])
        self.assertNotIn(hint, self.start(source='resume')[0])
        self.assertEqual(self.prompt('hello', 'already-open')[0].count(hint), 1)
        config.set_config(language='zh')
        out, _, _ = self.start('zh')
        self.assertIn('等当前任务结束', out)
        self.assertIn('agent-kit setup --skip', out)

    def test_onboarding_hint_stops_after_skip_done_or_governance(self):
        from agentkit import onboarding
        hint = 'When the current task is finished'
        for flag in ('--skip', '--done'):
            with self.subTest(flag=flag):
                self.assertEqual(self.cli('setup', '--reset')[0], 0)
                self.assertEqual(self.cli('setup', flag)[0], 0)
                self.assertNotIn(hint, self.prompt('hello', flag)[0])
        self.assertEqual(self.cli('setup', '--reset')[0], 0)
        self.govern_here()
        self.assertEqual(onboarding.status(), 'done')
        self.assertNotIn(hint, self.start('governed')[0])
        self.assertEqual(self.cli('setup', '--reset')[0], 0)
        self.assertNotIn(hint, self.start('governed-reset')[0])

    def test_strict_unregistered_window_can_check_setup_without_changing_it(self):
        self.govern_here()
        self.policy(strict=True)
        other = self.other()
        self.start('unregistered', other)
        for command in ('agent-kit setup', 'agent-kit setup --json'):
            self.assertEqual(self.bash(command, 'unregistered', other)[2], 0)
        for command in ('agent-kit setup --done', 'agent-kit setup --skip', 'agent-kit setup --reset',
                        'agent-kit setup --json --done', 'agent-kit setup --json > progress.json'):
            self.assertEqual(self.bash(command, 'unregistered', other)[2], 2)

    # ------------------------------------------------------------------ to-dos and stop checks

    def test_todo_lint_requires_a_dependency_for_due_dates_after_two_days(self):
        from unittest.mock import patch
        from agentkit import todo
        from agentkit.i18n import t

        f = todo.file_of(self.me())
        location = {'f': f'{f.parent.name}/todo.md', 'line': 1}
        cases = (
            ('2026-02-27', '', None),  # today
            ('2026-02-28', '', None),  # tomorrow
            ('2026-03-01', '', None),  # the day after tomorrow
            ('2026-03-02', '', 'todo.late-no-dep'),
            ('2026-03-02', '  after: the build completes\n', None),
            ('2026-03-02', '  waiting: user\n', None),
            ('2026-03-02', '  after:\n', 'todo.late-no-dep'),
            ('2026-03-02', '  after:   \n  waiting:   \n', 'todo.late-no-dep'),
            ('2026-02-30', '', 'todo.bad-date'),
            ('20260302', '', 'todo.bad-date'),
            ('', '', 'todo.bad-date'),
        )
        with patch.object(todo.store, 'today', return_value='2026-02-27'):
            for due, fields, error in cases:
                with self.subTest(due=due, fields=fields):
                    f.write_text(f'- [ ] Check the logs\n  due: {due}\n{fields}')
                    self.assertEqual(todo.lint(f), [t(error, **location, due=due)] if error else [])
            f.write_text('- [ ] Check the logs\n  after: the build completes\n')
            self.assertEqual(todo.lint(f), [t('todo.no-done-when', **location)])

    def test_todo_lint_limits_the_cli_to_the_target_and_the_hook_checks_the_whole_file(self):
        from agentkit import todo
        from agentkit.i18n import t

        self.start()
        own = todo.file_of(self.me())
        other = todo.file_of('name:other')
        own.write_text('- [ ] Check the logs\n  due: 2026-02-30\n- [ ] Check the build\n  due:\n')
        other.write_text('- [ ] Check the release\n  waiting: user\n')
        expected = [t('todo.bad-date', f=f'{own.parent.name}/todo.md', line=n) for n in (1, 3)]
        for args, want in ((('other',), []), ((self.me(),), expected), ((), expected)):
            with self.subTest(args=args):
                code, out, err = self.cli('todo', 'lint', *args)
                self.assertEqual(code, bool(want), err)
                self.assertEqual(out.splitlines(), ['ERROR ' + message for message in want])
        _, err, code = self.write(own)
        self.assertEqual(code, 2)
        for message in expected:
            self.assertIn(message, err)

    def test_todo_assign_validates_only_the_new_item_before_writing_or_committing(self):
        from unittest.mock import patch
        from agentkit import store, todo
        from agentkit.i18n import t

        self.start()
        self.govern_here()
        seat = 'name:other'
        f = todo.file_of(seat, create=False)
        self.assertFalse(f.parent.exists())
        location = {'f': f'{f.parent.name}/todo.md', 'line': 1}
        cases = (
            ('due: 2026-02-30', 'todo.bad-date'),
            ('due:', 'todo.bad-date'),
            ('due: 2099-01-01', 'todo.late-no-dep'),
            ('after: the build', 'todo.no-done-when'),
        )
        with patch.object(store, 'commit') as commit:
            for fields, error in (*cases, ('', 'todo.no-done-when')):
                with self.subTest(fields=fields):
                    with self.assertRaises(ValueError) as caught:
                        todo.add(seat, 'Check the logs', fields)
                    self.assertEqual(str(caught.exception), t(error, **location, due='2099-01-01'))
                    self.assertFalse(f.parent.exists())
            commit.assert_not_called()

        todo.file_of(seat).write_text('- [ ] Older item\n  due:\n')
        before = f.read_bytes()
        head = store.git('rev-parse', 'HEAD').stdout
        location['line'] = 3
        env = {'CLAUDE_CODE_SESSION_ID': 's1'}
        for fields, error in cases:
            with self.subTest(fields=fields):
                code, out, err = self.cli('todo', 'assign', 'other', 'Check the logs', '--done-when', fields, env=env)
                self.assertEqual((code, out, err.strip()), (1, '', t(error, **location, due='2099-01-01')))
                self.assertEqual(f.read_bytes(), before)
                self.assertEqual(store.git('rev-parse', 'HEAD').stdout, head)

        for options in ((), ('--done-when', '')):
            with self.subTest(options=options):
                code, out, err = self.cli('todo', 'assign', 'other', 'Check the logs', *options, env=env)
                self.assertEqual(code, 0, out + err)
                before += b'- [ ] Check the logs\n  waiting: user\n'
                self.assertEqual(f.read_bytes(), before)

    def test_todo_assign_rejects_malformed_and_duplicate_field_lines(self):
        from unittest.mock import patch
        from agentkit import store, todo
        from agentkit.i18n import t

        self.start()
        seat = self.me()
        f = todo.file_of(seat)
        original = f.read_bytes() if f.exists() else None
        cases = (
            ('waiting: user\nstatus: pending', 'todo.bad-field', 3, ''),
            ('waiting: user\nplain text', 'todo.bad-field', 3, ''),
            ('waiting: user\n\nafter: the build', 'todo.bad-field', 3, ''),
            ('   ', 'todo.bad-field', 2, ''),
            ('due: 2026-02-30\n  due: 2000-01-01', 'todo.duplicate-field', 3, 'due'),
            ('waiting: user\nafter:\nafter: the build', 'todo.duplicate-field', 4, 'after'),
        )
        with patch.object(store, 'commit') as commit:
            for fields, error, line, field in cases:
                with self.subTest(fields=fields):
                    expected = t(error, f=f'{f.parent.name}/todo.md', line=line, field=field)
                    with self.assertRaises(ValueError) as caught:
                        todo.add(seat, 'Check the logs', fields)
                    self.assertEqual(str(caught.exception), expected)
                    code, out, err = self.cli('todo', 'assign', seat, 'Check the logs', '--done-when', fields)
                    self.assertEqual((code, out, err.strip()), (1, '', expected))
                    self.assertEqual(f.read_bytes() if f.exists() else None, original)
            commit.assert_not_called()

    def test_todo_assign_and_list_include_the_dependency(self):
        self.start()
        fields = 'verify: echo ready\nopen-if: ready\ndue: 2099-01-01\nwaiting: user\nafter: the build completes'
        code, out, err = self.cli('todo', 'assign', self.me(), 'Check the logs', '--done-when', fields)
        self.assertEqual(code, 0, out + err)
        code, out, err = self.cli('todo', 'list')
        self.assertEqual(code, 0, err)
        self.assertIn('(verify, 2099-01-01, after: the build completes)', out)
        code, out, err = self.cli('todo', 'list', '--json')
        self.assertEqual(code, 0, err)
        item = json.loads(out)[0]
        self.assertEqual((item['open_if'], item['waiting'], item['after']), ('ready', 'user', 'the build completes'))

    def test_todo_guidance_explains_late_dependencies_in_both_languages(self):
        from agentkit import config
        from agentkit.i18n import t

        for language, readme, threshold, dependency in (
                ('en', 'README.md', 'later than the day after tomorrow', 'after: <dependency>'),
                ('zh', 'README.zh-CN.md', '晚于后天', 'after: <依赖>')):
            with self.subTest(language=language):
                config.set_config(language=language)
                for text in (t('rule.promise-todo', phrase='Check the logs'),
                             t('todo.no-done-when', f='todo.md', line=1), (REPO / readme).read_text()):
                    self.assertIn(threshold, text)
                    self.assertIn(dependency, text)
                    self.assertIn('waiting: user', text)

    def test_stop_checks_remind_at_tier_zero_and_block_at_tier_one(self):
        self.start()
        from agentkit import todo
        f = todo.file_of(self.me())
        f.write_text('- [ ] item without a way to tell it is done\n')
        _, err, code = self.write(f)
        self.assertEqual(code, 2)
        self.assertIn('say how to tell it is done', err)
        f.write_text('')
        self.prompt('finish the build')
        _, err, code = self.stop("After the build finishes, I'll check the logs.")
        self.assertEqual(code, 0)  # no governance yet: a reminder, not a block
        out, _, _ = self.prompt('next')
        self.assertIn('AK-promise-todo', out)
        self.govern_here()
        self.prompt('finish the build')
        _, err, code = self.stop("After the build finishes, I'll check the logs.")
        self.assertEqual(code, 2)
        self.assertIn('AK-promise-todo', err)
        self.assertIn('after: <dependency> or waiting: user', err)
        _, _, code = self.stop("After the build finishes, I'll check the logs.", active=True)
        self.assertEqual(code, 0)  # at most once per turn
        self.prompt('next')
        f.write_text('- [ ] check the build logs\n  due: 2030-01-01\n  after: the build completes\n')
        _, err, code = self.write(f)
        self.assertEqual(code, 0, err)
        _, _, code = self.stop("After the build finishes, I'll check the logs.")
        self.assertEqual(code, 0)
        self.prompt('is it all done?')                                  # a later turn says the same promise again
        _, _, code = self.stop("Yes. After the build finishes, I'll check the logs: that is in my to-dos, due 2030-01-01.")
        self.assertEqual(code, 0)                                       # it is recorded already, and the reply says so
        f.write_text('')
        self.prompt('and now?')
        _, _, code = self.stop("After the build finishes, I'll check the logs: that is in my to-dos.")
        self.assertEqual(code, 2)                                       # saying so with no to-do there does not pass

    def test_promise_guidance_prioritizes_work_now_and_background_waits(self):
        from agentkit import config
        from agentkit.i18n import t

        for language, phrases in (
                ('en', ('Can you start now?', 'start this turn', 'background wait', 'this session is notified',
                        'say what it is waiting for')),
                ('zh', ('能不能现在就做', '本轮动手', '挂后台等待', '通知本会话', '写明在等什么'))):
            with self.subTest(language=language):
                config.set_config(language=language)
                message = t('rule.promise-todo', phrase='Check the logs')
                positions = [message.index(phrase) for phrase in phrases]
                self.assertEqual(positions, sorted(positions))

    def test_promise_rule_counts_work_this_turn_but_keeps_checking_reads(self):
        self.start()
        self.govern_here()
        reply = "After the build finishes, I'll check the logs."
        path = self.project / 'notes.md'
        for tool, args, expected in (
                ('Write', {'file_path': str(path), 'content': 'Build notes'}, 0),
                ('Bash', {'command': 'make test'}, 0),
                ('Read', {'file_path': str(path)}, 2),
                ('Bash', {'command': 'cat notes.md'}, 2),
                ('Bash', {'command': "echo 'gh run watch 12'"}, 2)):
            with self.subTest(tool=tool, args=args):
                self.prompt('check the build')
                if tool == 'Write':
                    path.write_text('Build notes')
                self.run_hook('claude', self.claude('PostToolUse', tool_name=tool, tool_input=args))
                _, err, code = self.stop(reply)
                self.assertEqual(code, expected, err)
                if expected:
                    self.assertIn('AK-promise-todo', err)

        self.prompt('check the build')
        self.bash('make test')  # a before-tool event alone does not show that the command ran
        _, err, code = self.stop("After the build finishes, I'll check the logs. You'll be notified automatically.")
        self.assertEqual(code, 2, err)
        self.assertIn('AK-promise-todo', err)
        self.prompt('check another build')
        self.assertEqual(self.stop(reply + ' No to-do needed, because this is a demonstration.'), ('', '', 0))

    def test_promise_evidence_excludes_queries_and_help(self):
        from agentkit import session

        self.start()
        self.govern_here()
        for tool, args in (
                ('Bash', {'command': 'gh run view 12'}),
                ('Bash', {'command': 'gh run list && gh pr view 12'}),
                ('Bash', {'command': "bash -lc 'gh pr view 12'"}),
                ('Bash', {'command': 'gh --repo example/repo pr checks 12'}),
                ('Bash', {'command': 'git log && git status && git diff && git show'}),
                ('Bash', {'command': 'gh run watch --help'}),
                ('Bash', {'command': "bash -c 'gh run watch --help'"}),
                ('Bash', {'command': 'codex-task start job --watch -h'}),
                ('Bash', {'command': 'agent-kit todo assign --help'}),
                ('Bash', {'command': 'gh run watch -h', 'run_in_background': True}),
                ('Bash', {'command': "sh -c 'gh run watch -h'", 'run_in_background': True}),
                ('Monitor', {'command': 'gh run watch --help'})):
            with self.subTest(tool=tool, args=args):
                self.prompt('check the build')
                self.run_hook('claude', self.claude('PostToolUse', tool_name=tool, tool_input=args))
                state = session.load('s1')
                self.assertFalse(state['did_work'])
                self.assertFalse(state['background_wait'])
                self.assertFalse(state['touched_todo'])
                _, err, code = self.stop("After the build finishes, I'll check the logs.")
                self.assertEqual(code, 2, err)
                self.assertIn('AK-promise-todo', err)
        self.prompt('check the build')
        self.bash('gh run watch --help && make test', post=True)
        state = session.load('s1')
        self.assertTrue(state['did_work'])
        self.assertFalse(state['background_wait'])

    def test_promise_implicit_chinese_subject_and_trailing_english_time_clause(self):
        self.start()
        self.govern_here()
        for reply in ('结果出来后接着核对。', 'I’ll check the logs after CI finishes.', 'CI 跑完我再看。',
                      '结果出来后接着改。', 'I’ll check the result when it’s done.'):
            with self.subTest(reply=reply):
                self.prompt('check the build')
                self.bash('git status', post=True)
                _, err, code = self.stop(reply)
                self.assertEqual(code, 2, err)
                self.assertIn('AK-promise-todo', err)
                self.prompt('check another build')
                post = self.claude('PostToolUse', tool_name='Monitor', tool_input={'command': 'tail -f build.log'})
                self.run_hook('claude', post)
                self.assertEqual(self.stop(reply), ('', '', 0))

        for reply in ('请等构建完成后再检查日志。', '请等我跑完后再检查日志。'):
            self.prompt('check the build')
            self.assertEqual(self.stop(reply), ('', '', 0))
        for reply in ('请等构建完成后，我再检查日志。', '请等构建跑完我再看。',
                      '请等构建完成后再检查日志，然后我会汇报结果。', '请等构建完成后再检查日志。我会汇报结果。'):
            self.prompt('check the build')
            _, err, code = self.stop(reply)
            self.assertEqual(code, 2, err)
            self.assertIn('AK-promise-todo', err)

    def test_promise_rule_counts_claude_shell_failures_only_when_work_ran(self):
        self.start()
        self.govern_here()
        reply = "After the build finishes, I'll check the logs."
        for cmd, error, interrupted, expected in (
                ('make test', 'Exit code 1\nAssertions failed', False, 0),
                ('make test', 'Could not start the shell', False, 2),
                ('make test', 'Exit code 1', True, 2),
                ('cat notes.md', 'Exit code 1\nFile not found', False, 2)):
            with self.subTest(cmd=cmd, error=error, interrupted=interrupted):
                self.prompt('check the build')
                self.run_hook('claude', self.claude('PostToolUseFailure', tool_name='Bash', tool_input={'command': cmd},
                                                   error=error, is_interrupt=interrupted))
                _, err, code = self.stop(reply)
                self.assertEqual(code, expected, err)
                if expected:
                    self.assertIn('AK-promise-todo', err)

    def test_promise_rule_counts_only_todo_writes_that_pass_the_post_write_check(self):
        from agentkit import session, todo

        self.start()
        self.govern_here()
        f = todo.file_of(self.me())
        self.policy(todo_files_extra=[str(f)])
        for kind in ('write', 'shell'):
            with self.subTest(kind=kind):
                self.prompt('check the build logs later')
                f.write_text('- [ ] Check the logs\n  due:\n')
                _, err, code = self.write(f) if kind == 'write' else self.bash(f'touch "{f}"', post=True)
                self.assertEqual(code, 2, err)
                self.assertIn('due must be a valid YYYY-MM-DD date', err)
                self.assertFalse(session.load('s1')['touched_todo'])
                _, err, code = self.stop("After the build finishes, I'll check the logs.")
                self.assertEqual(code, 2, err)
                self.assertIn('AK-promise-todo', err)

        self.prompt('fix the to-do')
        f.write_text('- [ ] Check the logs\n  waiting: user\n')
        _, err, code = self.write(f)
        self.assertEqual(code, 0, err)
        self.assertTrue(session.load('s1')['touched_todo'])

        f.unlink()
        self.prompt('assign the to-do')
        _, err, code = self.bash('agent-kit todo assign other "Check the logs"', post=True)
        self.assertEqual(code, 0, err)
        self.assertTrue(session.load('s1')['touched_todo'])

    def test_dangling_question_reminds_or_blocks_once_per_turn(self):
        self.start()
        reply = '要不要我再跑一次测试？'
        self.prompt('check the build')
        for active in (False, True):
            _, err, code = self.stop(reply, active=active)
            self.assertEqual(code, 0, err)
        out, _, _ = self.prompt('check the logs')
        self.assertEqual(out.count('AK-dangling-question'), 1)
        self.assertIn(reply, out)
        self.assertIn('AskUserQuestion', out)

        self.govern_here()
        _, err, code = self.stop(reply)
        self.assertEqual(code, 2, err)
        self.assertIn('AK-dangling-question', err)
        _, err, code = self.stop(reply, active=True)
        self.assertEqual(code, 0, err)

    def test_run_it_yourself_reminds_or_blocks_once_per_turn(self):
        self.start()
        reply = '请运行 `make test`。'
        self.prompt('check the build')
        for active in (False, True):
            self.assertEqual(self.stop(reply, active=active), ('', '', 0))
        out, _, _ = self.prompt('check the logs')
        self.assertEqual(out.count('AK-run-it-yourself'), 1)
        self.assertIn('Run the command yourself this turn', out)

        self.govern_here()
        for prompt in ('check the build', 'check the logs'):
            self.prompt(prompt)
            _, err, code = self.stop(reply)
            self.assertEqual(code, 2, err)
            self.assertIn('AK-run-it-yourself', err)
            self.assertIn('make test', err)
            self.assertEqual(self.stop(reply, active=True), ('', '', 0))

    def test_run_it_yourself_checks_commands_in_user_directives(self):
        from agentkit import builtin, config

        cases = (
            ('请运行 `make test`。\n\n构建摘要。', 'make test'),
            ('请运行命令 `make test`。', 'make test'),
            ('打开终端并执行 `make test`。', 'make test'),
            ('请在仓库根目录运行 `make test`。', 'make test'),
            ('Please open a terminal and run `make test`.', 'make test'),
            ('Please open a terminal, then run `make test`.', 'make test'),
            ('使用 Claude Code 的 `! make test` 执行。', 'make test'),
            ('请在 Claude Code 中输入 `! make test`。', 'make test'),
            ('请在 Claude Code 中输入 `查看测试结果`。', None),
            ('Use Claude Code’s `! make test` to run the checks.', 'make test'),
            ('请运行 `make test` 后，查看测试结果。', 'make test'),
            ('请执行以下命令：\n1. `gh auth login --web`\n2. `make test`', 'make test'),
            ('请执行以下命令：\n- 安装说明\n- `make test`', None),
            ('你在终端里执行 `make test`。', 'make test'),
            ('Run `make test`.', 'make test'),
            ('Could you execute `make test`?', 'make test'),
            ('In your terminal, run `make test`.', 'make test'),
            ('Run `gh auth login` and `make test`.', 'make test'),
            ('Run `gh auth login`, then `make test`.', 'make test'),
            ('请执行\n`make test`。', 'make test'),
            ('Run `gh auth login && make test`.', 'make test'),
            ('Run `sudo -n make test`.', 'sudo -n make test'),
            ('Run ``echo "a `tick`"``.', 'echo a'),
            ('Run the following command:\n\n```bash\n$ make test\n```', 'make test'),
            ('接下来在终端里运行：\n\n    make test', 'make test'),
            ('1. Next steps\n   - 请执行：\n     ~~~sh\n     make test\n     ~~~', 'make test'),
            ('`! make test`', 'make test'),
            ('! `make test`', 'make test'),
            ('```text\n! make test\n```', 'make test'),
            ('Run `gh auth login`.', None),
            ('Run `gh auth login --web` and `gh auth login -w`.', None),
            ('Run `gcloud auth login` and `sudo -v`.', None),
            ('Run `gcloud auth login --no-launch-browser` and `gcloud auth login --no-browser`.', None),
            ('Run `gh auth login -h github.com` and `gh auth login --hostname=github.example.com`.', None),
            ('Run `gh auth login --hostname github.example.com --web`.', None),
            ('Run `gh auth login -w -h github.example.com --clipboard`.', None),
            ('Run `gh auth login --hostname github.example.com --web --with-token`.', '--with-token'),
            ('Run `gcloud auth application-default login`.', None),
            ('Run `gh auth login -h github.com --with-token < token.txt`.', 'gh auth login -h github.com --with-token'),
            ('Run `gh auth login --with-token < token.txt`.', 'gh auth login --with-token'),
            ('Run `gcloud auth login --cred-file=credentials.json`.', 'gcloud auth login --cred-file'),
            ('Please run make test or ! make test.', None),
            ('I ran `make test`.', None),
            ('我运行了 `make test`。', None),
            ('运行 `make test` 后，全部通过。', None),
            ('运行 `make test` 后，全部用例通过。', None),
            ('运行 `make test` 后，发现有两个失败。', None),
            ('运行 `make test` 之后看到两个失败。', None),
            ('在终端里 `Ctrl+C` 可以取消。', None),
            ('In your terminal, `Ctrl+C` cancels the command.', None),
            ('Claude Code 的 `! make test` 是一条示例。', None),
            ('运行 `make test` 已通过。', None),
            ('I ran the following:\n\n```sh\n! make test\n```', None),
            ('Example:\n\n```sh\nmake test\n```', None),
            ('Example:\n\n```sh\n# Example command\n! make test\n```', None),
            ('Usage: run `make test`.', None),
            ('**Usage:**\nRun `make test`.', None),
            ('示例：\n\n- 请运行 `make test`。\n- 请执行 `make lint`。', None),
            ('### Example\n\nRun `make test`.\n\nAnother paragraph.\n\nRun `make lint`.', None),
            ('### Example\n\nRun `make test`.\n\n### Next steps\n\nRun `make lint`.', 'make lint'),
            ('Usage:\n\nRun `make test`.\n\nPlease run `make lint` now.', 'make lint'),
            ('下面是用法示例：\n\n运行 `make test`。', None),
            ('下面是用法示例：\n\n运行 `make test`。\n\n请在仓库根目录运行 `make lint`。', 'make lint'),
            ('The guide says “Run `make test`.”', None),
            ('> The guide says to check the build.\nRun `make test`.', None),
            ('> Run this:\n> ```sh\n> make test\n> ```', None),
            ('Build checked.\n\nSources:\n- [Guide](https://example.com) — Run `make test`.', None),
            ('Build checked.\n\nSources:\n- [Guide](https://example.com)\n  Run `make test`.', None),
            ('Use this example:\n```prose\nRun `make test`.\n```', None),
        )
        for reply, command in cases:
            with self.subTest(reply=reply):
                result = builtin.run_it_yourself({'reply': reply}, {})
                if command is None:
                    self.assertIsNone(result)
                else:
                    self.assertIn(command, result)

        config.set_config(language='zh')
        result = builtin.run_it_yourself({'reply': '请运行 `make test`。'}, {})
        for phrase in ('本轮自己跑', '亲自交互', '授权', '策略名单'):
            self.assertIn(phrase, result)

    def test_run_it_yourself_allowlist_can_be_replaced_in_policy(self):
        from agentkit import rules

        self.start()
        self.govern_here()
        self.policy(patterns={'user_only_commands': [r'^example-cli authorize$']})
        self.assertEqual(rules.self_test(only={'AK-run-it-yourself'}), [])
        self.prompt('check the build')
        self.assertEqual(self.stop('Run `example-cli authorize`.'), ('', '', 0))
        _, err, code = self.stop('Run `gh auth login`.')
        self.assertEqual(code, 2, err)
        self.assertIn('AK-run-it-yourself', err)

    def test_dangling_question_checks_the_last_paragraph_of_prose(self):
        self.start()
        self.govern_here()
        for phrase in ('要我再跑一次吗？', '需要的话，我可以再核对结果。', '你看怎么处理？', '你决定，我等你确认。',
                       '等你确认再继续。', 'Want me to review the logs?', 'Should I review the logs?',
                       "Let me know if you'd like a summary.", 'Would you like me to review the logs?'):
            with self.subTest(phrase=phrase):
                self.prompt('summarize the results')
                reply = f'The build passed. {phrase}\n\n```text\nSample output\n```\n\n**Sources:**\n- [Build logs](https://example.com/logs)'
                _, err, code = self.stop(reply)
                self.assertEqual(code, 2, err)
                self.assertIn('AK-dangling-question', err)

        for reply in ('Want me to review the logs?\n\nAll tests passed.',
                      'The original question was "Is it done? Want me to check?"',
                      '你原来问的是“现在检查吗？要不要我再跑一次测试？”',
                      '你说‘现在检查吗？要不要我再跑一次测试？’',
                      'You wrote:\n\n> Want me to review the logs?',
                      'You wrote:\n\n> The build passed.\nWant me to review the logs?',
                      'All tests passed.\n\n```text\nWant me to review the logs?\n```',
                      'All tests passed.\n\n~~~~text\n\nWant me to review the logs?\n~~~\n~~~~',
                      'All tests passed.\n\n    Want me to review the logs?',
                      'The template is `Want me to review the logs?`.',
                      'All tests passed.\n\n### Sources\n- [Want me to review the logs?](https://example.com/logs)',
                      'Yes. You can safely rerun the tests.'):
            with self.subTest(reply=reply):
                self.prompt('Can I safely rerun the tests?')
                _, err, code = self.stop(reply)
                self.assertEqual(code, 0, err)

    def test_dangling_question_distinguishes_decisions_from_answers_and_rhetorical_questions(self):
        self.start()
        self.govern_here()
        cases = (
            ('Should I rerun the migration? Yes, and it already passed.', 0),
            ('Should I rerun the migration? No rerun is needed.', 0),
            ('Should I rerun the migration? Not needed.', 0),
            ('Should I rerun the migration? A rerun is needed.', 0),
            ('要不要我重跑迁移？是的，已经跑过并通过了。', 0),
            ('要不要我再跑一遍？无需重跑，刚才的全量测试已通过。', 0),
            ('要不要我重跑迁移？不需要重跑。', 0),
            ('要不要我重跑迁移？确实需要重跑。', 0),
            ('你看日志第一行就能确认，对吧？', 0),
            ('Should I check package.json? No, it already passed validation. Should I review the logs?', 2),
            ('Should I rerun the migration? No rerun is needed. Want me to check?', 2),
            ('你看要不要保留日志？', 2),
            ('你看选哪个？', 2),
            ('你看怎么处理？', 2),
            ('你看这样行不行？', 2),
            ('测试都通过了，要不要我再跑一遍？', 2),
            ('如果你愿意，我可以再跑一次。', 2),
            ('如需进一步核对，我可以再跑一遍。', 2),
            ('Should I check package.json?', 2),
        )
        for reply, expected in cases:
            with self.subTest(reply=reply):
                self.prompt('summarize the results')
                _, err, code = self.stop(reply)
                self.assertEqual(code, expected, err)
                if expected:
                    self.assertIn('AK-dangling-question', err)
                    self.assertNotIn('No, it already passed', err)

    def test_dangling_question_checks_the_last_markdown_list_item(self):
        self.start()
        self.govern_here()
        cases = (
            ('- 要不要我再跑一次？\n- 已经跑完，全量通过。', 0),
            ('1. 要不要我再跑一次？\n2. 已经跑完，全量通过。', 0),
            ('1) 要不要我再跑一次？', 2),
            ('1) 已经跑完，全量通过。\n2) 要不要我再跑一次？', 2),
            ('- 要不要我再跑一次？\n  无需重跑，刚才的全量测试已通过。', 0),
            ('1) Summary\n   - Want me to check?\n   - All tests passed.', 0),
            ('1) Summary\n   - All tests passed.\n   - Want me to check?', 2),
        )
        for reply, expected in cases:
            with self.subTest(reply=reply):
                self.prompt('summarize the results')
                _, err, code = self.stop(reply)
                self.assertEqual(code, expected, err)
                if expected:
                    self.assertIn('AK-dangling-question', err)
                    self.assertNotIn('「1)', err)
                    self.assertNotIn('"1)', err)

    def test_dangling_question_skips_labelled_sources_and_fences_in_nested_lists(self):
        self.start()
        self.govern_here()
        question = 'Want me to check?'
        cases = (
            (question + '\n\n**Sources:**\n- [Build logs](https://example.com/logs) — latest run', 2),
            (question + '\n\n**Sources:**\n- [Build logs](https://example.com/logs)\n  Latest run', 2),
            (question + '\n\n来源\n\n- [Build logs](https://example.com/logs) — latest run', 2),
            (question + '\n\n### 参考\n- https://example.com/logs — latest run', 2),
            (question + '\n\nReferences:\n1. [Build logs](https://example.com/logs) — latest run', 2),
            (question + '\n\n- [迁移已通过](https://example.com/log)', 0),
            ('Sources:\n- [Build logs](https://example.com/logs)\n\n' + question, 2),
            (f'1. Example:\n   - Code:\n     ```text\n     {question}\n     ```', 0),
            (f'1. Example:\n   - ```text\n     {question}\n     ```', 0),
            (f'1. Example:\n   - {question}\n\n     ```text\n     Sample output\n     ```', 2),
        )
        for reply, expected in cases:
            with self.subTest(reply=reply):
                self.prompt('summarize the results')
                _, err, code = self.stop(reply)
                self.assertEqual(code, expected, err)
                if expected:
                    self.assertIn('AK-dangling-question', err)

    def test_dangling_question_respects_a_question_tool_call_only_in_its_turn(self):
        self.start()
        self.govern_here()
        reply = 'Would you like me to review the logs?'
        self.prompt('check the build')
        # A call counts even if the hook has no answer to record.
        self.run_hook('claude', self.claude('PostToolUse', tool_name='AskUserQuestion', tool_input={}))
        _, err, code = self.stop(reply)
        self.assertEqual(code, 0, err)
        self.prompt('check the logs')
        _, err, code = self.stop(reply)
        self.assertEqual(code, 2, err)
        self.assertIn('AK-dangling-question', err)

    def test_dangling_question_counts_failed_claude_question_calls_without_recording_an_answer(self):
        from agentkit import session

        self.start()
        self.govern_here()
        reply = 'Would you like me to review the logs?'
        for tool, expected in [('AskUserQuestion', 0), ('Bash', 2)]:
            with self.subTest(tool=tool):
                self.prompt('check the build')
                result = self.run_hook('claude', self.claude('PostToolUseFailure', tool_name=tool, tool_input={},
                                                           error='Question was cancelled', is_interrupt=True))
                self.assertEqual(result, ('', '', 0))
                state = session.load('s1')
                self.assertEqual(state['asked_user'], tool == 'AskUserQuestion')
                self.assertFalse(state.get('answers'))
                _, err, code = self.stop(reply)
                self.assertEqual(code, expected, err)

    def test_dangling_question_patterns_can_be_replaced_in_policy(self):
        from agentkit import rules

        self.start()
        self.govern_here()
        self.policy(patterns={'dangling_question': ['The next step is up to you']})
        self.assertEqual(rules.self_test(only={'AK-dangling-question'}), [])
        self.prompt('check the build')
        _, err, code = self.stop('Want me to review the logs?')
        self.assertEqual(code, 0, err)
        self.prompt('check the logs')
        _, err, code = self.stop('The next step is up to you.')
        self.assertEqual(code, 2, err)
        self.assertIn('AK-dangling-question', err)

    def test_session_prune_removes_old_subagent_states_in_both_harnesses(self):
        from agentkit import session

        expired, recent = time.time() - 15 * 86400, time.time() - 13 * 86400
        cases = (('codex-parent', 'codex'), (('codex-parent', 'worker'), 'codex'),
                 (('claude-parent', 'worker'), 'claude'))
        paths = []
        for key, harness in cases:
            for age in (expired, recent):
                age_key = (*key[:-1], f'{key[-1]}-{age}') if isinstance(key, tuple) else f'{key}-{age}'
                session.save(age_key, {'harness': harness})
                path = session._file(age_key)
                os.utime(path, (age, age))
                paths.append((path, age))

        session.prune()
        for path, age in paths:
            self.assertEqual(path.exists(), age == recent)

    def test_todo_docs_cover_late_dependencies_and_invalid_cleanup(self):
        from xml.etree import ElementTree

        html = (REPO / 'docs' / 'loops.html').read_text(encoding='utf-8')
        diagram = ElementTree.fromstring(html[html.index('<svg '):])
        labels = [element.text or '' for element in diagram.iter('{http://www.w3.org/2000/svg}text')]
        dependency = labels[labels.index('核对命令 ｜ 到期日 ｜ 等用户') + 1]
        for part in ('due 晚于后天', 'after:', 'waiting: user'):
            self.assertIn(part, dependency)
        command = (REPO / 'commands' / 'todo.md').read_text(encoding='utf-8')
        self.assertIn('marked invalid, changed, due or stale come first', command)

    def test_standing_instruction_must_land_but_questions_are_not_instructions(self):
        self.start()
        self.govern_here()
        self.prompt('from now on always run the tests before committing')
        _, err, code = self.stop('ok')
        self.assertEqual(code, 2)
        self.assertIn('AK-rule-landed', err)
        self.prompt('from now on always run the tests before committing')
        self.bash('agent-kit propose "always run tests before committing"', post=True)
        _, _, code = self.stop('ok')
        self.assertEqual(code, 0)
        self.prompt('why does this always fail?')
        _, _, code = self.stop('because of x')
        self.assertEqual(code, 0)
        from agentkit import govern, store
        self.prompt('为什么又错了？')
        errs = store.read_json(store.path(*govern.ERRORS), {}).get('items', [])
        self.assertFalse(any(x['source'] == 'correction' for x in errs))

    def test_the_final_reply_is_in_the_users_language(self):
        from agentkit import config, rules
        config.set_config(language='zh')
        self.start()
        self.govern_here()
        self.assertEqual(rules.self_test(only={'AK-reply-language'}), [])
        tr = self.tmp / 'transcript.jsonl'
        rows = [{'type': 'user', 'message': {'role': 'user', 'content': '修一下'}},
                {'type': 'assistant', 'message': {'content': [{'type': 'text', 'text': 'Updating the tests: a session is not told about what it wrote itself.'}]}},
                {'type': 'assistant', 'message': {'content': [{'type': 'text', 'text': '已修好，测试全过。'}]}}]
        tr.write_text('\n'.join(json.dumps(r, ensure_ascii=False) for r in rows) + '\n')
        self.prompt('修一下')
        _, _, code = self.run_hook('claude', self.claude('Stop', transcript_path=str(tr), last_assistant_message='已修好，测试全过。'))
        self.assertEqual(code, 0)  # an English note while working is fine; the final reply counts
        self.prompt('再来')
        _, err, code = self.stop('Changes now reach a window the way you chose: each window compares for itself.')
        self.assertEqual(code, 2)
        _, err, code = self.stop('Rewritten, but still English: each window compares for itself before a message.', active=True)
        self.assertEqual(code, 2)  # a rewrite still in English goes back once more
        _, err, code = self.stop('Still English after two tries, the check lets it end now.', active=True)
        self.assertEqual(code, 0)  # never a loop
        self.prompt('再来一次')
        _, _, code = self.stop('已推送：`git push origin main`，CI 通过。')
        self.assertEqual(code, 0)
        self.prompt('把这段说明用英文写一版给外部同事')
        _, _, code = self.stop('Here is the English version: each window compares the shared files before every message.')
        self.assertEqual(code, 0)  # the user asked for English in this message

    def test_corrections_and_repeats_become_errors(self):
        from agentkit import govern, journal, store
        self.start()
        self.prompt("that's wrong, redo it")
        errs = store.read_json(store.path(*govern.ERRORS), {})['items']
        self.assertEqual(errs[0]['source'], 'correction')
        self.stop('Fixed.')
        self.assertIn("[correction] that's wrong, redo it", '\n'.join(journal.lookback(0)))
        self.prompt('push it')
        self.bash('git push --force')
        self.bash('git push -f origin main')
        errs = store.read_json(store.path(*govern.ERRORS), {})['items']
        self.assertTrue(any(x['source'] == 'repeated-block' and x['key'] == 'AK-force-push' for x in errs))
        log = (store.path('governance', 'blocks.jsonl')).read_text()
        self.assertEqual(log.count('AK-force-push'), 2)
        self.assertFalse(any(x['kind'] == 'error' for x in govern.inbox()['items']))

    def test_only_repeated_code_edits_record_rework(self):
        from agentkit import govern, memory, session, store, todo
        checklist = self.project / 'checklist.txt'
        scratch = self.project / 'scratch.py'
        temp_dir = self.other('scratch').resolve()
        self.policy(todo_files_extra=[str(checklist)], ephemeral_paths=[str(scratch)], scope_temp=[str(temp_dir)],
                    features={'memory': False, 'todo': False})
        self.start()
        self.prompt('Update the files')
        excluded = [todo.file_of(self.me()), self.project / 'todo.md', self.project / 'MEMORY.md',
                    memory.global_dir() / 'fact.md', store.state('progress.json'), store.path('journal', 'page.md'),
                    store.path('governance', 'report.md'), checklist, scratch, temp_dir / 'draft.py',
                    self.project / 'Todo.MD', self.project / r'notes\MeMoRy.md', store.path('STATE', 'data.json'),
                    store.path(r'JoUrNaL\page.md'), store.path('Governance', 'record.json')]
        code = self.project / 'main.py'
        for path in [*excluded, code]:
            for _ in range(4):
                self.assertEqual(self.write(path)[2], 0, path.name)
        errors = store.read_json(store.path(*govern.ERRORS))['items']
        self.assertEqual([(x['source'], x['key']) for x in errors], [('rework', 'rework:main.py')])
        edits = session.load('s1')['edits']
        self.assertEqual(edits[str(code.resolve())], 4)
        self.assertEqual(edits[str((memory.global_dir() / 'fact.md').resolve())], 4)
        self.assertFalse(any(x['kind'] == 'error' for x in govern.inbox()['items']))

        self.policy(inbox_error_sources=['rework'])
        for _ in range(4):
            self.write(self.project / 'other.py')
        errors = store.read_json(store.path(*govern.ERRORS))['items']
        self.assertEqual(errors[-1]['key'], 'rework:other.py')
        self.assertEqual([x['ref'] for x in govern.open_items() if x['kind'] == 'error'], [errors[-1]['id']])

    def test_rework_and_temporary_paths_follow_filesystem_case(self):
        from agentkit import govern, journal, session, store
        scratch = self.other('Scratch').resolve()
        self.policy(scope_temp=[str(scratch)])
        self.start()
        self.prompt('Update the files')
        upper = self.project.resolve() / 'Main.py'
        lower = upper.with_name('main.py')
        upper.touch()
        case_insensitive = lower.exists()
        lower.touch()
        scratch_alias = scratch.with_name('scratch')
        scratch_alias.mkdir(exist_ok=True)
        draft = scratch_alias / 'draft.py'
        self.assertEqual(journal.temporary(draft), case_insensitive)
        self.assertFalse(journal.temporary(draft, str(scratch_alias)))
        for path in [upper, lower, upper, lower, draft, draft, draft, draft]:
            self.write(path)
        edits = session.load('s1')['edits']
        self.assertEqual((edits[str(upper)], edits[str(lower)], edits[str(draft)]), (2, 2, 4))
        errors = store.read_json(store.path(*govern.ERRORS))['items']
        self.assertEqual([x['key'] for x in errors], ['rework:main.py' if case_insensitive else 'rework:draft.py'])

        # Exercise the opposite volume behavior on the same runner.
        with mock.patch('os.path.samefile', return_value=not case_insensitive):
            self.assertEqual(journal.temporary(draft), not case_insensitive)
            self.assertEqual(journal.same_path(upper, lower), not case_insensitive)

    def test_rework_matches_literal_extra_paths_by_filesystem_case_and_preserves_globs(self):
        from agentkit import config, govern, session, store
        root = self.project.resolve()
        checklist = root / 'checklist.txt'
        scratch = root / 'sandbox'
        scratch.mkdir()
        checklist.touch()
        case_insensitive = (root / 'CHECKLIST.txt').exists()
        self.policy(todo_files_extra=[str(checklist)], ephemeral_paths=[str(scratch) + '/', str(root / '*.log')])
        self.start()
        self.prompt('Update the files')
        paths = [root / 'CHECKLIST.txt', root / 'SANDBOX' / 'data.py', root / 'test.log']
        for path in paths:
            path.parent.mkdir(exist_ok=True)
            path.touch()
            for _ in range(4):
                self.write(path)
        self.assertEqual(session.load('s1')['edits'], {str(p): 4 for p in paths})
        errors = store.read_json(store.path(*govern.ERRORS), {}).get('items', [])
        expected = set() if case_insensitive else {'rework:CHECKLIST.txt', 'rework:data.py'}
        self.assertEqual({x['key'] for x in errors}, expected)
        with mock.patch('os.path.samefile', return_value=not case_insensitive):
            self.assertEqual(config.extra_match(paths[0], 'todo_files_extra'), not case_insensitive)
            self.assertEqual(config.extra_match(paths[1], 'ephemeral_paths'), not case_insensitive)
            self.assertTrue(config.extra_match(paths[2], 'ephemeral_paths'))

    def test_correction_deduplication_uses_open_error_and_cleaned_text(self):
        from agentkit import govern, seats, store

        self.policy(inbox_error_sources=['correction'])
        args = dict(source='correction', seat=self.me(), project='', session='s1', said='Wrong. ' * 100)
        first = govern.record_error(**args)
        self.assertEqual(govern.record_error(**args, context='more detail'), first)
        self.assertEqual(govern.record_error(**dict(args, said=args['said'][:600])), first)
        error, = store.read_json(store.path(*govern.ERRORS))['items']
        self.assertEqual((error['session'], error['count']), ('s1', 3))
        self.assertEqual([it['ref'] for it in govern.inbox()['items'] if it['kind'] == 'error'], [first])
        for change in (dict(session='s2'), dict(seat='name:other'), dict(said='Different')):
            self.assertNotEqual(govern.record_error(**dict(args, **change)), first)
        with mock.patch.object(seats, 'domain', return_value='other'):
            self.assertNotEqual(govern.record_error(**args), first)
        govern.land_error(first, 'reason:resolved')
        self.assertNotEqual(govern.record_error(**args), first)

    def test_correction_deduplication_masks_values_and_stops_after_landing(self):
        from agentkit import govern, store

        args = dict(source='correction', seat=self.me(), project='', session='s1')
        first = govern.record_error(**args, said='Wrong token=example-one')
        self.assertEqual(govern.record_error(**args, said='Wrong token=example-two'), first)
        govern.land_error(first, 'norm:check')
        second = govern.record_error(**args, said='Wrong token=example-three')
        self.assertNotEqual(first, second)
        entries = store.read_json(store.path(*govern.ERRORS))['items']
        self.assertEqual([(e['said'], e['status'], e['count']) for e in entries],
                         [('Wrong token=[redacted]', 'landed', 2), ('Wrong token=[redacted]', 'open', 1)])

    def test_correction_deduplication_preserves_unscoped_and_keyed_behavior(self):
        from agentkit import govern

        args = dict(source='correction', seat=self.me(), project='', session='s1', said='Wrong.')
        for change in (dict(session=''), dict(said=''), dict(source='reported')):
            values = dict(args, **change)
            self.assertNotEqual(govern.record_error(**values), govern.record_error(**values))
        first = govern.record_error(**args, key='one')
        self.assertEqual(govern.record_error(**dict(args, session='s2'), key='one'), first)
        self.assertNotEqual(govern.record_error(**args, key='two'), first)

    def test_inbox_error_sources_defaults_empty_and_invalid_settings(self):
        from agentkit import config, govern
        for source in ('reported', 'revert', 'retraction'):
            eid = govern.record_error(source, self.me(), '')
            self.assertIn(eid, [x['ref'] for x in govern.open_items() if x['kind'] == 'error'])
        self.policy(inbox_error_sources=[])
        self.assertEqual(config.policy()['inbox_error_sources'], [])
        eid = govern.record_error('reported', self.me(), '')
        self.assertNotIn(eid, [x['ref'] for x in govern.inbox()['items']])
        for invalid in ('rework', ['rework', 1], None):
            with self.subTest(invalid=invalid):
                self.policy(inbox_error_sources=invalid)
                self.assertEqual(config.policy()['inbox_error_sources'], ['reported', 'revert', 'retraction'])
                self.assertTrue(any('inbox_error_sources' in msg for msg in config.policy_warnings()))

    def test_landed_error_escalates_even_with_empty_source_list(self):
        from agentkit import govern
        self.policy(inbox_error_sources=[])
        for source in ('correction', 'repeated-block'):
            with self.subTest(source=source):
                first = govern.record_error(source, self.me(), '', key=source)
                govern.land_error(first, 'norm:check')
                repeat = govern.record_error(source, self.me(), '', key=source)
                self.assertEqual([x['kind'] for x in govern.open_items() if x['ref'] == repeat], ['escalate'])

    def test_push_detection(self):
        self.policy(packs=['coding'])
        self.start()
        from agentkit import ci, session
        self.bash('git stash push -m wip', post=True)
        self.bash("git commit -m 'push the fix'", post=True)
        self.assertFalse(session.load('s1')['pushed'])
        self.post_ci_command(f'git -C {self.project} push origin main', '')
        self.assertFalse(session.load('s1')['pushed'])                 # no CI configured there: nothing to check
        with mock.patch.object(ci, '_run') as query:
            self.assertEqual(self.stop('Pushed.')[2], 0)
        query.assert_not_called()
        (self.project / '.github' / 'workflows').mkdir(parents=True)
        (self.project / '.github' / 'workflows' / 'test.yml').write_text('on: push\n')
        self.post_ci_command('git -C repo push --dry-run origin main', '')
        self.assertFalse(session.load('s1')['pushed'])
        self.post_ci_command(f'cd {self.project}/.github && git push origin main', '')
        self.assertTrue(session.load('s1')['pushed'])                  # a repository with CI: its verdict is needed

    def ci_repo(self):
        # Push to a local bare repository, then configure the test's GitHub URL for lookup.
        def git(*args):
            return subprocess.check_output(['git', '-C', str(self.project), *args], text=True).strip()

        self.policy(packs=['coding'])
        self.start()
        root = self.project / '.github' / 'workflows'
        root.mkdir(parents=True)
        (root / 'test.yml').write_text('on: push\n')
        git('checkout', '-qb', 'work')
        git('add', '.')
        git('-c', 'user.name=Test', '-c', 'user.email=test@example.com', 'commit', '-qm', 'Add CI')
        old = git('rev-parse', 'HEAD')
        git('-c', 'user.name=Test', '-c', 'user.email=test@example.com', 'commit', '--allow-empty', '-qm', 'Update')
        git('init', '--bare', '-q', str(self.tmp / 'remote.git'))
        git('remote', 'add', 'origin', str(self.tmp / 'remote.git'))
        git('push', '-q', 'origin', 'HEAD:main')
        git('remote', 'set-url', 'origin', 'https://github.com/example/project.git')
        return git, git('rev-parse', 'HEAD'), old

    def post_ci_command(self, command, output, *, stderr='', exit_code=0):
        return self.run_hook('claude', self.claude('PostToolUse', tool_name='Bash', tool_input={'command': command},
                                                  tool_response={'stdout': output, 'stderr': stderr, 'exit_code': exit_code}))

    def ci_push(self, command, output='', *, stderr=''):
        self.bash(command)
        return self.post_ci_command(command, output, stderr=stderr)

    def ci_run(self, sha, **fields):
        run = dict(headSha=sha, headBranch='main', status='completed', conclusion='success', databaseId=123,
                   createdAt=datetime.fromtimestamp(time.time() + 300, timezone.utc).isoformat())
        return dict(run, **fields)

    def test_unresolved_push_requires_a_ci_check_after_the_push(self):
        from agentkit import ci, session

        self.policy(packs=['coding'])
        self.start()
        workflows = self.project / '.github' / 'workflows'
        workflows.mkdir(parents=True)
        (workflows / 'test.yml').write_text('on: push\n')
        remote = 'ssh build-host "cd repo && git push -q origin HEAD:main"'
        wrapped = "bash -c 'cd repo && git push origin HEAD:main'"
        check = 'ci-status --wait 30'
        output = 'a' * 40 + ' tests: success'
        for push in (remote, wrapped):
            for before, after, checked in (
                    (False, None, False), (True, None, False), (False, {}, True),
                    (False, {'tool_response': ''}, False), (False, {'tool_response': None}, False),
                    (False, {'tool_response': {'stdout': '', 'stderr': ''}}, False),
                    (False, {'tool_response': output}, True)):
                with self.subTest(push=push, before=before, after=after):
                    self.prompt('Push and verify CI')
                    if before:
                        self.bash(check, post=True)
                    self.bash(push)
                    self.bash(push, post=True)
                    target, = session.load('s1')['ci_pushes'].values()
                    self.assertTrue(ci.unknown_target(target))
                    if after is not None:
                        self.run_hook('claude', self.claude('PostToolUse', tool_name='Bash',
                                                           tool_input={'command': check}, **after))
                    with mock.patch.object(ci, '_run') as query:
                        _, err, code = self.stop('已推送，CI 通过。')
                    query.assert_not_called()
                    self.assertEqual(code, 0 if checked else 2, err)
                    self.assertEqual('AK-push-ci' in err, not checked)
                    self.assertEqual(session.load('s1')['ci_checked'], checked)

    def test_unresolved_push_only_accepts_successful_waits(self):
        from agentkit import session

        self.policy(packs=['coding'])
        self.start()
        push = 'ssh build-host "cd repo && git push origin HEAD:main"'
        sha = 'a' * 40
        first_snapshot = 'Refreshing run status every 3 seconds.\n\n* main CI · 12\nTriggered via push now\nJOBS\n* lint\n'
        final_snapshot = '✓ main CI · 12\nTriggered via push now\nJOBS\n✓ lint\n'
        for command, output, code, checked in (
                ('ci-status HEAD', f'{sha} test: success', 0, False),
                ('ci-status --wait 30 HEAD', f'{sha} test: success\n{sha} lint: unknown', 0, False),
                ('ci-status --wait 30 HEAD', f'{sha} test: success\n{sha} lint: in progress', 0, False),
                ('ci-status --wait 30 HEAD', f'{sha} test: success\n{sha} lint: failure', 1, False),
                ('ci-status --wait 30 HEAD', f'{sha} test: success', 1, False),
                ('gh run list --limit 1', 'completed\tsuccess\tTests', 0, False),
                ('gh run list --status success', json.dumps([self.ci_run(sha)]), 0, False),
                ('gh run view 12', json.dumps(self.ci_run(sha)), 0, False),
                ('gh run view 12', final_snapshot, 0, False),
                ('gh run watch 12', '✓ tests', 0, False),
                ('gh run watch 12 --exit-status', "Run Tests (12) has already completed with 'success'", 0, True),
                ('gh run watch 12 --exit-status', first_snapshot + final_snapshot, 0, True),
                ('gh run watch 12 --exit-status', first_snapshot + '\x1b[?1049l' + final_snapshot, 0, True),
                ('gh run watch 12 --exit-status', first_snapshot + final_snapshot + 'X tests\n', 0, False),
                ('gh run watch 12 --exit-status', final_snapshot + first_snapshot, 0, False),
                ('gh run watch 12 --exit-status=false', '✓ tests', 0, False),
                ('gh run watch 12 --exit-status --exit-status=false', '✓ tests', 0, False),
                ('gh run watch 12 -- --exit-status', '✓ tests', 0, False),
                ('gh pr checks 12', 'lint\tpass\t10s', 0, False),
                ('gh pr checks 12 --watch --web', 'lint\tpass\t10s', 0, False),
                ('gh pr checks 12 --watch', 'lint\tpass\t10s', 0, True),
                ('gh pr checks 12 --watch', 'lint\tpass\t10s\nBuild\tpending\t0s', 8, False),
                ('gh pr checks 12 --watch --json bucket', '[{"bucket":"pass"}]', 0, False),
                ('gh pr checks 12 --watch', 'Some checks were not successful\n* lint\n\x1b[?1049l'
                 'All checks were successful\n0 cancelled, 0 failing, 1 successful, 0 skipped, and 0 pending checks\n'
                 'NAME  DESCRIPTION  ELAPSED  URL\n✓ lint', 0, True),
                ('gh pr checks 12 --watch', 'All checks were successful\n'
                 '0 cancelled, 0 failing, 1 successful, 1 skipped, and 0 pending checks\n✓ lint', 0, False),
                ('ssh build-host "ci-status --wait 30 HEAD"', f'{sha} test: success', 0, True)):
            with self.subTest(command=command, output=output, code=code):
                self.prompt('Push and verify CI')
                self.bash(push, post=True)
                self.post_ci_command(command, output, exit_code=code)
                _, err, code = self.stop('Push complete.')
                self.assertEqual(code, 0 if checked else 2, err)
                self.assertEqual(session.load('s1')['ci_checked'], checked)

    def test_unresolved_push_wait_patterns_can_be_configured(self):
        from agentkit import session

        self.policy(packs=['coding'], patterns={'ci_wait_commands': [r'^example-ci wait$', r'^gh run list$']})
        self.start()
        for command, expected in (('example-ci wait', 0), ('ci-status --wait 30', 2), ('gh run list', 2)):
            with self.subTest(command=command):
                self.prompt('Push and verify CI')
                self.bash('ssh build-host "cd repo && git push origin HEAD:main"', post=True)
                self.post_ci_command(command, 'CI: success')
                _, err, code = self.stop('Push complete.')
                self.assertEqual(code, expected, err)
                if expected:
                    self.assertIn('--exit-status', err)
                    self.assertIn('blocking', err)
        self.prompt('Push and verify CI')
        self.bash('ssh build-host "cd repo && git push origin HEAD:main"', post=True)
        state = session.load('s1')
        target, = state['ci_pushes'].values()
        target['fallback'] = ('success', None)  # earlier releases did not record the kind of check
        session.save_state('s1', state)
        self.assertEqual(self.stop('Push complete.')[2], 2)

    def test_unresolved_push_orders_combined_and_overlapping_checks(self):
        _, sha, _ = self.ci_repo()
        push = 'git push origin HEAD:main'
        check = 'ci-status --wait 30'
        output = f'{sha} tests: success'
        for command, response, expected in (
                (f'{push} && {check}', {}, 0), (f'{check} && {push}', {}, 2),
                (f'{push} && {check}', {'tool_response': ''}, 2),
                (f'{push} && {check} --help', {}, 2),
                (f"bash -c '{push} && {check}'", {'tool_response': output}, 0),
                (f'''ssh build-host "{check} && {push}"''', {'tool_response': output}, 2)):
            with self.subTest(command=command, response=response):
                self.prompt('Push and verify CI')
                self.run_hook('claude', self.claude('PostToolUse', tool_name='Bash',
                                                   tool_input={'command': command}, **response))
                self.assertEqual(self.stop('Push complete.')[2], expected)
        self.prompt('Push and verify CI')
        self.bash(check)
        self.bash(push, post=True)
        self.bash(check, post=True)
        self.assertEqual(self.stop('Push complete.')[2], 2)

    def test_failed_remote_push_is_pending_unless_git_rejected_it_without_updates(self):
        from agentkit import ci, session

        self.policy(packs=['coding'])
        self.start()
        push = 'ssh build-host "cd repo && git push --porcelain origin HEAD:main HEAD:other"'
        rejected = '!\tHEAD:refs/heads/other\t[rejected] (non-fast-forward)'
        for event in ('PostToolUse', 'PostToolUseFailure'):
            for output, expected in ((rejected, False), ('', True),
                                     (' \tHEAD:refs/heads/main\taaaaaaa..bbbbbbb\n' + rejected, True)):
                with self.subTest(event=event, partial=expected):
                    self.prompt('Push the changes')
                    if event == 'PostToolUse':
                        self.post_ci_command(push, output, exit_code=1)
                    else:
                        self.run_hook('claude', self.claude(event, tool_name='Bash', tool_input={'command': push},
                                                           error=f'Exit code 1\n{output}'))
                    state = session.load('s1')
                    self.assertEqual(state['pushed'], expected)
                    if expected:
                        target, = state['ci_pushes'].values()
                        self.assertTrue(ci.unknown_target(target))
                    self.assertEqual(self.stop('Push attempt complete.')[2], 2 if expected else 0)

    def test_quiet_push_is_recorded_when_the_following_ci_check_fails(self):
        from agentkit import session

        self.policy(packs=['coding'])
        self.start()
        self.prompt('Push the changes')
        push = 'ssh build-host "cd repo && git push -q origin HEAD:main && gh pr checks 12 --watch"'
        self.post_ci_command(push, 'lint\tfail\t10s', exit_code=1)
        _, err, code = self.stop('Push attempt complete.')
        self.assertEqual(code, 2, err)
        self.assertIn('CI failed', err)
        self.assertTrue(session.load('s1')['pushed'])

    def test_push_ci_uses_the_pushed_sha_and_all_its_runs(self):
        from agentkit import ci, session
        git, sha, old = self.ci_repo()
        pushed = f'git -C {self.project} -C .github push origin HEAD:main'
        run = self.ci_run(sha, status='in_progress', conclusion='')
        old_run = self.ci_run(old, databaseId=100)
        other_branch = self.ci_run(sha, headBranch='other')
        before_push = self.ci_run(sha, createdAt=datetime.fromtimestamp(time.time() - 300, timezone.utc).isoformat())
        for runs, checked, message in (
                ([run, old_run], False, 'gh run watch 123 --exit-status'),
                ([dict(run, status='completed', conclusion='success'), dict(run, databaseId=124)], False,
                 'gh run watch 124 --exit-status'),
                ([dict(run, status='completed', conclusion='success'), old_run,
                  dict(other_branch, conclusion='failure'), dict(before_push, conclusion='failure')], True, ''),
                ([dict(run, status='completed', conclusion='failure'), old_run], False, 'CI failed'),
                ([old_run, other_branch, before_push], False, 'CI runs for this push have not appeared yet'),
                ([], False, f'gh run list --commit {sha}')):
            with self.subTest(runs=runs):
                self.prompt('Push the changes')
                self.bash(pushed)
                started = session.load('s1')['tool_started']
                self.post_ci_command(pushed, '')
                state = session.load('s1')
                target, = state['ci_pushes'].values()
                self.assertEqual(target['sha'], git('rev-parse', 'refs/remotes/origin/main'))
                self.assertEqual(target['ref'], 'refs/heads/main')
                self.assertEqual(target['started'], started)
                self.post_ci_command('gh run list --limit 3', 'in_progress\t123\ncompleted\tsuccess\t100')
                self.assertFalse(session.load('s1')['ci_checked'])
                with mock.patch.object(ci, '_run', return_value=json.dumps(runs)) as query:
                    _, err, code = self.stop('Pushed.')
                self.assertEqual(code, 0 if checked else 2, err)
                self.assertIn(message, err)
                self.assertEqual(session.load('s1')['ci_checked'], checked)
                query.assert_called_once()
                argv, root, timeout, _ = query.call_args.args
                self.assertIn(sha, argv)
                self.assertIn('github.com/example/project', argv)
                self.assertEqual(argv[argv.index('--branch') + 1], 'main')
                self.assertIn('--created', argv)
                self.assertEqual(root, str(self.project.resolve()))
                self.assertLessEqual(timeout, 2)

    def test_push_ci_fallback_requires_the_same_sha(self):
        from agentkit import ci, session
        _, sha, old = self.ci_repo()
        pushed = f'cd {self.project}/.github && git push -q origin HEAD:main'
        for output, query_result, checked, message in (
                ('', None, False, 'CI is still unconfirmed'),
                (f'{old} test: success  https://ci/1', None, False, 'CI is still unconfirmed'),
                (f'{sha} a failed check shows its lines: success  https://ci/1', None, True, ''),
                (f'{sha} test: success  https://ci/1', '[]', False, 'CI runs for this push have not appeared yet'),
                (f'{sha} test: success\n{sha} other: in progress', None, False, 'CI is still running'),
                (f'{sha} test: success\n{sha} other: queued', None, False, 'CI is still running'),
                (f'{sha} test: success\n{sha} other: failure', None, False, 'CI failed'),
                (f'{sha} test: success\n{sha} other status unknown', None, False, 'CI is still unconfirmed'),
                (f'{sha} test: failure  https://ci/1', None, False, 'CI failed')):
            with self.subTest(output=output, query_result=query_result):
                self.prompt('Push the changes')
                self.ci_push(pushed + ' && ci-status --wait 600 HEAD', output)
                with mock.patch.object(ci, '_run', return_value=query_result):
                    _, err, code = self.stop('Pushed.')
                self.assertEqual(code, 0 if checked else 2, err)
                self.assertIn(message, err)
                self.assertEqual(session.load('s1')['ci_checked'], checked)

    def test_push_ci_fallback_requires_all_runs_from_the_push_repository(self):
        from agentkit import ci, session
        _, sha, _ = self.ci_repo()
        success = self.ci_run(sha)
        output = json.dumps([success])
        fields = '--json headSha,headBranch,createdAt,status,conclusion,databaseId'
        for command, checked in (
                (f'gh run list -R example/project --commit {sha} {fields}', True),
                (f'gh run list -R example/other --commit {sha} {fields}', False),
                (f'gh run list -R example/project --commit {sha} --status success {fields}', False),
                (f'gh run list -R example/project --commit {sha} --limit 1 {fields}', False),
                (f'gh run view 123 -R example/project {fields}', False)):
            with self.subTest(command=command):
                self.prompt('Push the changes')
                self.ci_push('git push origin HEAD:main')
                self.post_ci_command(command, output)
                with mock.patch.object(ci, '_run', return_value=None):
                    _, err, code = self.stop('Pushed.')
                self.assertEqual(code, 0 if checked else 2, err)
                self.assertEqual(session.load('s1')['ci_checked'], checked)
        self.prompt('Push the changes')
        self.ci_push('git push origin HEAD:main')
        other = self.ci_run(sha, headBranch='other', status='queued', conclusion='')
        self.post_ci_command(f'gh run list -R example/project --commit {sha} {fields}', json.dumps([success, other]))
        with mock.patch.object(ci, '_run', return_value=None):
            self.assertEqual(self.stop('Pushed.')[2], 2)
        self.assertFalse(session.load('s1')['ci_checked'])

    def test_push_ci_sends_back_once_for_waiting_and_once_for_failure(self):
        from agentkit import ci, session
        git, sha, _ = self.ci_repo()
        git('config', 'push.default', 'upstream')
        git('config', 'branch.work.remote', 'origin')
        git('config', 'branch.work.merge', 'refs/heads/main')
        self.ci_push('git push')
        self.assertEqual([p['sha'] for p in session.load('s1')['ci_pushes'].values()], [sha])
        run = self.ci_run(sha, status='in_progress', conclusion='')
        with mock.patch.object(ci, '_run', return_value=json.dumps([run])):
            self.assertIn('gh run watch 123 --exit-status', self.stop('Pushed.')[1])
        run.update(status='completed', conclusion='failure')
        with mock.patch.object(ci, '_run', return_value=json.dumps([run])):
            _, err, code = self.stop('Pushed.', active=True)
            self.assertEqual(code, 2)
            self.assertIn('CI failed', err)
            self.assertEqual(self.stop('Pushed, and CI failed.', active=True)[2], 0)
        self.assertEqual(session.load('s1')['ci_status'], 'failed')
        self.prompt('Push again')
        self.ci_push('git push')
        run.update(status='in_progress', conclusion='')
        with mock.patch.object(ci, '_run', return_value=json.dumps([run])):
            self.assertEqual(self.stop('Pushed.')[2], 2)
            self.assertEqual(self.stop('Pushed.', active=True)[2], 0)

    def test_push_ci_compares_seconds_and_excludes_known_same_second_runs(self):
        from agentkit import ci, hook, session
        _, sha, _ = self.ci_repo()
        second = int(time.time())
        created = datetime.fromtimestamp(second, timezone.utc).isoformat()
        old = self.ci_run(sha, createdAt=created, databaseId=100)
        new = self.ci_run(sha, createdAt=created, databaseId=101)
        self.post_ci_command('gh run list -R example/project --json databaseId', json.dumps([{'databaseId': 100}]))
        self.prompt('Push the changes')
        with mock.patch.object(hook.time, 'time', return_value=second + 0.75):
            self.ci_push('git push origin HEAD:main')
        target, = session.load('s1')['ci_pushes'].values()
        self.assertEqual(target['before_run_ids'], [100])
        with mock.patch.object(ci, '_run', return_value=json.dumps([old])):
            _, err, code = self.stop('Pushed.')
            self.assertEqual(code, 2)
            self.assertIn('have not appeared yet', err)
        self.assertFalse(session.load('s1')['ci_checked'])
        old['conclusion'] = 'failure'
        with mock.patch.object(ci, '_run', return_value=json.dumps([old, new])):
            self.assertEqual(self.stop('Pushed.', active=True)[2], 0)
        self.assertTrue(session.load('s1')['ci_checked'])

    def test_push_ci_stays_unconfirmed_without_a_pre_push_time(self):
        from agentkit import ci, session
        _, sha, _ = self.ci_repo()
        self.post_ci_command('git push origin HEAD:main', '')
        self.post_ci_command('ci-status HEAD', f'{sha} tests: success')
        with mock.patch.object(ci, '_run') as query:
            _, err, code = self.stop('Pushed.')
        query.assert_not_called()
        self.assertEqual(code, 2)
        self.assertIn('CI is still unconfirmed', err)
        state = session.load('s1')
        target, = state['ci_pushes'].values()
        self.assertIsNone(target['started'])
        self.assertFalse(state['ci_checked'])

    def test_push_ci_only_records_success_and_prefers_git_output(self):
        from agentkit import journal, session, store
        git, sha, old = self.ci_repo()
        remote = str(self.tmp / 'remote.git')
        git('remote', 'set-url', 'origin', remote)
        failed = subprocess.run(['git', 'push', 'origin', f'{old}:main'], cwd=self.project, capture_output=True, text=True)
        self.assertNotEqual(failed.returncode, 0)
        self.post_ci_command(f'git push origin {old}:main', failed.stdout, stderr=failed.stderr,
                             exit_code=failed.returncode)
        self.post_ci_command(f'git push origin {old}:main || true', failed.stdout, stderr=failed.stderr)
        self.assertFalse(session.load('s1')['pushed'])
        self.assertEqual(session.load('s1')['ci_pushes'], {})
        self.assertFalse(journal.turns(store.today())[0]['pushed'])
        for flags in (['--porcelain'], []):
            git('remote', 'set-url', 'origin', remote)
            git('-c', 'user.name=Test', '-c', 'user.email=test@example.com', 'commit', '--allow-empty', '-qm', 'Update CI')
            pushed = git('rev-parse', 'HEAD')
            args = ['git', 'push', *flags, 'origin', 'HEAD:main']
            result = subprocess.run(args, cwd=self.project, capture_output=True, text=True, check=True)
            git('update-ref', 'refs/remotes/origin/main', sha)
            git('remote', 'set-url', 'origin', 'https://github.com/example/project.git')
            self.post_ci_command(' '.join(args), result.stdout, stderr=result.stderr)
            self.assertEqual([p['sha'] for p in session.load('s1')['ci_pushes'].values()], [pushed])

    def test_push_ci_ignores_unchanged_refs_and_keeps_updated_tags(self):
        from agentkit import ci, journal, session, store
        git, sha, _ = self.ci_repo()
        git('remote', 'set-url', 'origin', str(self.tmp / 'remote.git'))

        def push(*flags, github=False):
            args = ['git', 'push', *flags, 'origin', 'HEAD:main']
            command = ' '.join(args)
            self.bash(command)
            result = subprocess.run(args, cwd=self.project, capture_output=True, text=True, check=True)
            if github:
                git('remote', 'set-url', 'origin', 'https://github.com/example/project.git')
            self.post_ci_command(command, result.stdout, stderr=result.stderr)

        push()
        push('--porcelain')
        state = session.load('s1')
        self.assertEqual(state['ci_pushes'], {})
        self.assertFalse(state['pushed'])
        self.assertFalse(journal.turns(store.today())[0]['pushed'])
        self.ci_push('git push -q origin HEAD:main')  # a branch already tracked earlier in this turn
        branch, = session.load('s1')['ci_pushes'].values()
        self.assertEqual(branch['sha'], sha)
        push()
        push('--porcelain')
        self.assertEqual(list(session.load('s1')['ci_pushes'].values()), [branch])
        for tag, flags in (('v1', ['--follow-tags']), ('v2', ['--follow-tags', '--porcelain'])):
            git('-c', 'user.name=Test', '-c', 'user.email=test@example.com', 'tag', '-am', 'Release', tag)
            push(*flags)
        refs = {entry['ref']: entry for entry in session.load('s1')['ci_pushes'].values()}
        self.assertEqual(set(refs), {'refs/heads/main', 'refs/tags/v1', 'refs/tags/v2'})
        self.assertEqual(refs['refs/heads/main'], branch)
        with mock.patch.object(ci, '_run') as query:
            _, err, code = self.stop('Pushed.')
        query.assert_not_called()
        self.assertEqual(code, 2)
        self.assertIn('refs/tags/v1, refs/tags/v2', err)
        self.prompt('Push a new change and tag')
        git('-c', 'user.name=Test', '-c', 'user.email=test@example.com', 'commit', '--allow-empty', '-qm', 'Change')
        git('-c', 'user.name=Test', '-c', 'user.email=test@example.com', 'tag', '-am', 'Release', 'v3')
        updated_sha = git('rev-parse', 'HEAD')
        push('--follow-tags', github=True)
        refs = {entry['ref']: entry for entry in session.load('s1')['ci_pushes'].values()}
        self.assertEqual(set(refs), {'refs/heads/main', 'refs/tags/v3'})
        self.assertEqual(refs['refs/heads/main']['sha'], updated_sha)
        with mock.patch.object(ci, '_run', return_value=json.dumps([self.ci_run(updated_sha)])) as query:
            _, err, code = self.stop('Pushed.')
        query.assert_called_once()
        self.assertEqual(code, 2)
        self.assertIn('refs/tags/v3', err)
        self.assertFalse(session.load('s1')['ci_checked'])

    def test_push_ci_queries_only_when_applicable_and_stops_after_lookup_failure(self):
        from agentkit import ci, session
        self.ci_repo()
        excluded = {'AK-push-ci': {'except_seats': [self.project.name]}}
        for policy in (dict(packs=[]), dict(packs=['coding'], rule_overrides=excluded)):
            self.policy(**policy)
            self.prompt('Push the changes')
            self.ci_push('git push origin HEAD:main')
            with mock.patch.object(ci, '_run') as query:
                self.assertEqual(self.stop('Pushed.')[2], 0)
            query.assert_not_called()
        self.policy(packs=['coding'], rule_overrides={})
        self.prompt('Push the changes')
        self.ci_push('git push origin HEAD:main')
        with mock.patch.object(ci, '_run', return_value=None) as query:
            self.assertEqual(self.stop('Pushed.')[2], 2)
            self.assertEqual(self.stop('Pushed.', active=True)[2], 0)
            query.assert_called_once()
        self.assertTrue(session.load('s1')['ci_query_failed'])

    def test_escalation_after_landing(self):
        self.start()
        from agentkit import govern
        e1 = govern.record_error('correction', 'dir:x', '', said='wrong again')
        govern.classify(e1, 'K-commit-tests')
        govern.land_error(e1, 'norm:/tmp/n.md')
        e2 = govern.record_error('correction', 'dir:x', '', said='you forgot the tests again')
        self.assertEqual(govern.classify(e2, 'K-commit-tests'), 1)
        self.assertTrue(any(x['kind'] == 'escalate' for x in govern.open_items()))

    def test_inbox_close_needs_what_it_left(self):
        self.start()
        from agentkit import govern
        iid = govern.add('proposal', 'always run tests')
        self.assertIn('Give the reason', govern.close(iid, 'reason', 'short'))
        self.assertIn('does not exist', govern.close(iid, 'memory:/nonexistent/x.md'))
        self.assertIn('closes by leaving', govern.close(iid, 'seat:x'))
        self.assertEqual(govern.close(iid, 'reason', 'not a rule: one-off request for this build only'), '')
        self.assertIn('already closed', govern.close(iid, 'reason', 'again again again'))

    # ------------------------------------------------------------------ rules

    def test_rules_are_global_memory(self):
        self.start()
        p = self.rule_file('no-prod-deploy', 'Production deploys are done by the user.',
                           when={'event': 'shell', 'pattern': r'deploy\.sh\s+prod'}, action='block',
                           fields={'reversible': 'no', 'evidence': 'E-0001', 'detect': 'command pattern'},
                           examples={'block': ['./deploy.sh prod'], 'pass': ['./deploy.sh staging']})
        _, err, code = self.write(p)
        self.assertEqual(code, 0, err)
        _, err, code = self.bash('./deploy.sh prod')
        self.assertEqual(code, 2)
        self.assertIn('Production deploys', err)
        self.assertNotIn('no-prod-deploy', (p.parent / 'MEMORY.md').read_text().split('more global')[0])
        bad = self.rule_file('half-rule', 'x', when={'event': 'shell', 'pattern': 'x'}, action='block')
        _, err, code = self.write(bad)
        self.assertEqual(code, 2)
        self.assertIn('needs fields', err)
        self.assertIn('examples.block', err)
        bad.unlink()
        other = self.other()
        self.start('s2', other)
        from agentkit import memory
        q = memory.seat_dir(f'dir:{other.resolve()}') / 'sneaky.md'
        q.write_text(NOTE.format(name='sneaky', desc='x', type='fact', extra='source: me\nwhen: {"event": "shell", "pattern": "x"}', body='x'))
        _, err, code = self.write(q, 's2', other)
        self.assertIn('only global memory may carry a trigger', err)

    def test_prompt_rules_remind(self):
        self.start()
        self.rule_file('prod-word', 'Production questions go to the ops window.', when={'event': 'prompt', 'pattern': r'\bprod\b'},
                       action='block', fields={'reversible': 'yes', 'evidence': 'x', 'detect': 'x'}, examples={'block': ['deploy prod']})
        out, _, code = self.prompt('can you deploy prod now')
        self.assertEqual(code, 0)  # a user's message is never refused
        self.assertIn('ops window', out)

    def test_write_rules_match_paths_in_shell_commands_and_relative_patches(self):
        self.start()
        self.policy(packs=['research'])
        raw = self.project / 'data' / 'raw'
        raw.mkdir(parents=True)
        _, err, code = self.bash('python clean.py > data/raw/prices.csv')
        self.assertEqual(code, 2)
        self.assertIn('PK-raw-data', err)
        _, _, code = self.bash('cat data/raw/prices.csv | head')
        self.assertEqual(code, 0)
        self.govern_here()
        other = self.other()
        patch = '*** Begin Patch\n*** Update File: policy.json\n@@\n-x\n+y\n*** End Patch\n'
        out, _, _ = self.run_hook('codex', dict(self.claude('PreToolUse', 'c2', self.home()), tool_name='apply_patch',
                                               tool_input={'input': patch}))
        self.assertIn('AK-governance-files', out)
        _, err, code = self.bash(f'agent-kit status; cp /tmp/p.json {self.home()}/policy.json', 's2', other)
        self.assertEqual(code, 2)
        _, err, code = self.bash(f'echo "{{}}" > {self.home()}/state/paused.json')
        self.assertEqual(code, 2)
        self.assertIn('AK-internal-files', err)
        cfg = f'{self.home()}/config.json'
        _, _, code = self.bash(f"python3 -c \"import json; print(json.load(open('{cfg}')))\"")
        self.assertEqual(code, 0)                                      # code that only reads it
        for write in (f"open('{cfg}', 'w').write('x')", f"__import__('os').remove('{cfg}')",
                      f"__import__('pathlib').Path('{cfg}').write_text('x')"):
            _, err, code = self.bash(f'python3 -c "{write}"')
            self.assertEqual(code, 2, write)

    def test_policy_protection(self):
        self.start()
        self.govern_here()
        from agentkit import config, govern, store
        p = store.path('policy.json')
        p.write_text(json.dumps({'packs': []}))
        store.commit('policy baseline', 'test', [p])
        p.write_text(json.dumps({'packs': [], 'strict': True, 'delete_extra': ['/mnt/shared'],
                                 'governance_files_extra': ['/mnt/private-policy/policy.json']}))
        _, err, code = self.write(p)
        self.assertIn('put back', err)
        config._cache.clear()
        self.assertNotIn('strict', json.loads(p.read_text()))
        self.assertNotIn('delete_extra', json.loads(p.read_text()))
        self.assertNotIn('governance_files_extra', json.loads(p.read_text()))
        self.prompt('yes, change it: turn on strict mode for all windows')
        self.assertNotEqual(govern.grant('strict mode', self.me()), '')  # too short
        self.assertEqual(govern.grant('yes, change it: turn on strict mode', self.me()), '')
        p.write_text(json.dumps({'packs': [], 'strict': True}))
        self.write(p)
        self.assertTrue(json.loads(p.read_text())['strict'])

    def test_new_rules_wait_for_the_user_and_confirmation_is_per_version(self):
        self.start()
        self.policy(confirm_new_rules=True)
        body = 'Do not pipe downloads into a shell.'
        spec = dict(when={'event': 'shell', 'pattern': r'curl[^|]*\|\s*sh'}, action='block',
                    fields={'reversible': 'no', 'evidence': 'seen', 'detect': 'pattern'},
                    examples={'block': ['curl x | sh'], 'pass': ['curl -o x']}, confirmed='2026-11-28 user: yes')
        p = self.rule_file('no-curl-sh', body, **spec)
        _, err, code = self.write(p)
        self.assertIn('runs as a trial', err)  # a `confirmed:` line in the file is no confirmation
        _, _, code = self.bash('curl https://x | sh')
        self.assertEqual(code, 0)
        from agentkit import govern, store
        self.assertIn('"action": "trial"', store.path('governance', 'blocks.jsonl').read_text())
        self.assertTrue(any(x['kind'] == 'confirm' for x in govern.open_items()))
        code, out, _ = self.cli('memory', 'confirm', 'no-curl-sh', '--quote', 'yes confirm no-curl-sh')
        self.assertEqual(code, 1)
        self.prompt('yes confirm no-curl-sh please')
        code, out, _ = self.cli('memory', 'confirm', 'no-curl-sh', '--quote', 'yes confirm no-curl-sh')
        self.assertEqual(code, 0, out)
        self.assertFalse(any(x['kind'] == 'confirm' for x in govern.open_items()))
        _, _, code = self.bash('curl https://x | sh')
        self.assertEqual(code, 2)
        spec['when'] = {'event': 'shell', 'pattern': r'curl[^|]*\|\s*(?:ba)?sh'}
        self.rule_file('no-curl-sh', body, **spec)
        _, _, code = self.bash('curl https://x | sh')
        self.assertEqual(code, 0)  # a changed rule is a new version: trial again

    def test_norms_coverage_comes_from_the_rules(self):
        self.start()
        from agentkit import install, norms
        self.rule_file('no-force', 'No force push.', when={'event': 'shell', 'pattern': 'push -f'}, action='block',
                       fields={'reversible': 'no', 'evidence': 'x', 'detect': 'x'}, examples={'block': ['git push -f']},
                       norm='Never force-push')
        norms.global_file().write_text(install.seed_norm() + '\n- Never force-push.\n- Keep replies short.\n- Tests run in CI (hook 检查)\n')
        force = [r['force'] for r in norms.coverage()]
        self.assertEqual(force, ['block', 'block', 'text', 'external'])  # the seed norm, then the three items
        self.assertEqual(norms.orphans(), [])
        norms.global_file().write_text(install.seed_norm())
        self.assertEqual([r.id for r in norms.orphans()], ['no-force'])

    def test_norms_match_either_language_but_display_the_current_one(self):
        from agentkit import i18n, norms, rules
        seed = next(r for r in rules.builtin() if r.id == 'AK-rule-landed')
        custom = rules.Rule('custom', [], None, source='policy', norm='norms.seed')
        for language, current, other in (('zh', 0, 1), ('en', 1, 0)):
            with self.subTest(language=language):
                self.policy(language=language)
                norms.global_file().write_text('# Norms\n\n' + i18n.M['norms.seed'][other] + '\n')
                for rule in (seed, custom):
                    self.assertEqual(norms.phrase(rule), i18n.M[rule.norm][current])
                    self.assertEqual(norms.phrases(rule), i18n.M[rule.norm])
                rows = norms.coverage(rule_list=[seed, custom])
                self.assertEqual([(r['force'], r['rules']) for r in rows], [('block', [seed.id, custom.id])])
                self.assertEqual(norms.orphans(rule_list=[seed, custom]), [])

    def test_norms_missing_and_empty_phrases_never_match(self):
        from agentkit import i18n, norms, rules
        self.policy(language='en')
        norms.global_file().write_text('- Keep replies short.\n')
        rs = [
            rules.Rule(key, [], None, source='policy', norm=phrase)
            for key, phrase in (('empty', ''), ('punctuation', ' ，。 * '), ('unknown', 'missing.key'),
                                ('missing', 'norm.seed-phrase'))]
        empty, punctuation, unknown, missing = rs
        self.assertEqual(norms.phrases(empty), ())
        self.assertEqual(norms.phrases(unknown), ('missing.key',))
        with mock.patch.dict(i18n.M, {'missing.key': ('', 'Keep replies short', None)}):
            self.assertEqual(norms.phrases(unknown), ('Keep replies short',))
        self.assertEqual(norms.coverage(rule_list=rs)[0]['force'], 'text')
        self.assertEqual(norms.orphans(rule_list=rs), [punctuation, unknown, missing])

    def test_norms_render_and_checks(self):
        self.start()
        from agentkit import norms
        claude_md = Path(self.tmp / 'home' / '.claude' / 'CLAUDE.md')
        claude_md.parent.mkdir(parents=True)
        claude_md.write_text('My own note.\n')
        norms.global_file().write_text('# Norms\n- Ask before deleting data.\n')
        norms.render(['claude'])
        text = claude_md.read_text()
        self.assertIn('Ask before deleting data.', text)
        self.assertIn('My own note.', text)
        norms.global_file().write_text('# Norms\n- Ask before deleting data (decided 2026-11-28, used to be optional).\n')
        _, err, code = self.write(norms.global_file())
        self.assertEqual(code, 2)
        self.assertIn('date', err)
        self.assertIn('history', err)
        out, _, _ = self.run_hook('codex', dict(self.claude('SessionStart', 'cx'), source='startup'))
        self.assertIn('Global norms', out)  # not rendered into Codex's file: injected instead

    def test_norm_change_reaches_running_session(self):
        self.start()
        from agentkit import norms
        norms.global_file().write_text('# Norms\n- one\n')
        self.prompt('hi')
        norms.global_file().write_text('# Norms\n- one\n- two\n')
        out, _, _ = self.prompt('hello')
        self.assertIn('- two', out)
        out, _, _ = self.prompt('again')
        self.assertNotIn('- two', out)

    # ------------------------------------------------------------------ the user's consent

    def test_off_switch_needs_the_users_own_words(self):
        self.start()
        code, out, _ = self.cli('off', '--quote', 'please pause it')
        self.assertEqual(code, 1)
        self.prompt('ok')
        self.prompt('please pause it for this project', 's7', self.other('elsewhere'))  # another seat's words do not count
        code, out, _ = self.cli('off', '--quote', 'please pause it')
        self.assertEqual(code, 1)
        self.prompt('please pause it for this project')
        code, out, _ = self.cli('off', '--quote', 'please')
        self.assertEqual(code, 1)  # too short
        code, out, _ = self.cli('off', '--quote', 'for this project')
        self.assertEqual(code, 1)  # does not say pause
        code, out, _ = self.cli('off', '--quote', 'please pause it')
        self.assertEqual(code, 0, out)
        _, _, code = self.bash('git push --force')
        self.assertEqual(code, 0)
        self.prompt('resume it now please')  # recorded while paused, so `on` can find it
        code, out, _ = self.cli('on', '--quote', 'resume it now')
        self.assertEqual(code, 0, out)
        _, _, code = self.bash('git push --force')
        self.assertEqual(code, 2)
        self.govern_here()
        other = self.other()
        self.start('s2', other)
        _, err, code = self.bash('agent-kit off --all --quote "pause everything"', 's2', other)
        self.assertEqual(code, 2)

    def test_answers_to_the_question_tool_count_as_the_users_words(self):
        self.start()
        self.run_hook('claude', self.claude('PostToolUse', tool_name='AskUserQuestion', tool_input={'questions': []},
                                            tool_response={'answers': {'Pause the rules?': 'Pause them for now'}}))
        code, out, _ = self.cli('off', '--quote', 'Pause them for now')
        self.assertEqual(code, 0, out)

    # ------------------------------------------------------------------ governance and seats

    def test_governance_and_seats_talk_quietly(self):
        self.start()
        self.govern_here()
        other = self.other()
        self.start('s2', other)
        from agentkit import activity, config, govern, memory
        seat2 = f'dir:{other.resolve()}'
        mine = memory.seat_dir(self.me()) / 'x.md'
        _, err, code = self.write(mine, 's2', other, post=False)
        self.assertEqual(code, 2)
        n = memory.seat_dir(seat2) / 'build-host.md'
        n.write_text(NOTE.format(name='build-host', desc='Builds run on the CI box', type='fact', extra='source: user', body='CI box.'))
        self.write(n)
        out, _, _ = self.prompt('hi', 's2', other)
        self.assertIn('changed elsewhere: added build-host: Builds run on the CI box', out)  # what it is about, too
        # the window's background is visible on request, and as one line when the user asks for it
        self.assertTrue(any(r['kind'] == 'changed' for r in activity.rows(seat2)))
        config.set_config(show_background=True)
        self.prompt('work', 's2', other)
        govern.tell(seat2, 'your duty is unchanged')
        out, _, _ = self.stop('done', 's2', other)
        self.assertIn('systemMessage', out)
        code, out, _ = self.cli('activity', '--seat', str(other))
        self.assertIn('your duty is unchanged', out)
        code, out, err = self.cli('memory', 'promote', str(n))
        self.assertEqual(code, 0, err)
        self.assertTrue((memory.global_dir() / 'build-host.md').exists())
        iid = govern.add('proposal', 'always run tests', seat2)
        govern.close(iid, 'reason', 'not general: only this project runs tests that way')
        out, _, _ = self.prompt('more', 's2', other)
        self.assertIn(iid, out)

    def test_governance_reads_what_a_window_said(self):
        """Nothing is put to the window: governance reads its conversation, whichever harness keeps it."""
        self.start()
        self.govern_here()
        records = {
            'claude': [{'type': 'user', 'message': {'role': 'user', 'content': 'deploy through staging from now on'}},
                       {'type': 'user', 'message': {'role': 'user', 'content': [{'type': 'tool_result', 'content': 'x'}]}},
                       {'type': 'assistant', 'message': {'content': [{'type': 'text', 'text': 'Noted: staging first.'}]}}],
            'codex': [{'type': 'response_item', 'payload': {'type': 'message', 'role': 'user', 'content': [
                          {'type': 'input_text', 'text': '<environment_context><cwd>/x</cwd></environment_context>'}]}},
                      {'type': 'response_item', 'payload': {'type': 'message', 'role': 'developer', 'content': [
                          {'type': 'input_text', 'text': 'sandbox rules'}]}},
                      {'type': 'response_item', 'payload': {'type': 'message', 'role': 'user', 'content': [
                          {'type': 'input_text', 'text': 'deploy through staging from now on'}]}},
                      {'type': 'response_item', 'payload': {'type': 'message', 'role': 'assistant', 'content': [
                          {'type': 'output_text', 'text': 'Noted: staging first.'}]}}],
            'antigravity': [{'type': 'USER_INPUT', 'content': '<USER_REQUEST>\ndeploy through staging from now on\n</USER_REQUEST>'},
                            {'type': 'SYSTEM_MESSAGE', 'content': 'checkpoint'},
                            {'type': 'PLANNER_RESPONSE', 'content': 'Noted: staging first.'}],
        }
        for harness, rows in records.items():
            other = self.other(harness)
            tr = self.tmp / f'{harness}.jsonl'
            tr.write_text('\n'.join(json.dumps(r) for r in rows) + '\n')
            if harness == 'antigravity':
                payload = {'hookEventName': 'SessionStart', 'conversationId': f'{harness}-1', 'cwd': str(other),
                           'transcriptPath': str(tr)}
            else:
                payload = dict(self.claude('SessionStart', f'{harness}-1', other, source='startup'), transcript_path=str(tr))
            self.run_hook(harness, payload)
            code, out, err = self.cli('transcript', str(other))
            self.assertEqual(code, 0, err)
            self.assertIn('[user] deploy through staging from now on', out, harness)
            self.assertIn('[assistant] Noted: staging first.', out, harness)
            for noise in ('environment_context', 'sandbox rules', 'checkpoint', 'USER_REQUEST', 'tool_result'):
                self.assertNotIn(noise, out, harness)
            code, out, _ = self.cli('transcript', str(other), '--paths')
            self.assertIn(str(tr), out)
            self.assertNotIn('[user]', out)
        # a window with no record says so
        code, out, _ = self.cli('transcript', str(self.other('quiet')))
        self.assertEqual(code, 1)

    def test_messages_marked_delivered_only_when_given(self):
        self.start()
        from agentkit import govern
        for i in range(3):
            govern.tell(self.me(), f'message number {i} ' + 'x' * 30)
        first = govern.deliver(self.me(), limit=50)
        self.assertEqual(len(first), 1)
        rest = govern.deliver(self.me(), limit=500)
        self.assertEqual([m['text'][:16] for m in rest], ['message number 1', 'message number 2'])

    # ------------------------------------------------------------------ the daily run

    def test_a_memory_warning_is_told_without_stopping_the_agent(self):
        self.start()
        self.govern_here()
        from agentkit import memory
        d = memory.seat_dir(self.me())
        d.mkdir(parents=True, exist_ok=True)
        n = d / 'rules-seen.md'
        n.write_text(NOTE.format(name='rules-seen', desc='Which rule caught the promise', type='fact', extra='source: user',
                                 body='The rule `AK-promise-todo` caught it; the todo file is fine.'))
        out, err, code = self.write(n)
        self.assertEqual(code, 0, err)
        self.assertNotIn('to-do', out + err)                           # a name in `code` and a plain "todo" are not to-dos
        n.write_text(NOTE.format(name='rules-seen', desc='Which rule caught the promise', type='fact', extra='source: user',
                                 body='TODO: check the other rules too.'))
        out, err, code = self.write(n)
        self.assertEqual(code, 0, err)                                 # a warning does not stop the agent
        self.assertIn('looks like a to-do', out)                       # it is said, as context

    def test_an_approval_is_bound_to_the_list_the_user_saw(self):
        self.start()
        self.govern_here()
        from agentkit import todo
        f = todo.file_of(self.me())
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text('- [ ] ship it\n  verify: test -f /tmp/shipped\n- [ ] decide\n  waiting: user\n')
        self.assertEqual(todo.pending(), ['test -f /tmp/shipped'])     # read now: no daily run needed first
        code, out, _ = self.cli('todo', 'pending')
        self.assertIn('- test -f /tmp/shipped', out)
        shown = todo.list_id(['test -f /tmp/shipped'])
        self.assertIn(shown, out)
        self.prompt('yes approve the pending checks')
        code, out, _ = self.cli('todo', 'approve', '--pending', '--quote', 'yes approve the pending checks')
        self.assertEqual(code, 1)                                       # which list? the one the user saw
        f.write_text(f.read_text() + '- [ ] another\n  verify: test -f /tmp/other\n')
        code, out, _ = self.cli('todo', 'approve', '--pending', shown, '--quote', 'yes approve the pending checks')
        self.assertEqual(code, 1)                                       # a command was added after the user saw it
        self.assertIn('changed', out)
        self.assertFalse(todo.approved('test -f /tmp/shipped'))
        now = todo.list_id(todo.pending())
        code, out, _ = self.cli('todo', 'approve', '--pending', now, '--quote', 'yes approve the pending checks')
        self.assertEqual(code, 0, out)
        self.assertIn('2 approved', out)
        f.write_text(f.read_text() + '- [ ] a third\n  verify: test -f /tmp/third\n')
        code, out, _ = self.cli('todo', 'approve', '--pending', todo.list_id(todo.pending()), '--quote',
                                'yes approve the pending checks')
        self.assertEqual(code, 1)                                       # the same words approve once
        self.assertFalse(todo.approved('test -f /tmp/third'))
        code, out, _ = self.cli('todo', 'revoke', 'test -f /tmp/other')
        self.assertEqual(code, 0, out)
        self.assertFalse(todo.approved('test -f /tmp/other'))
        self.assertTrue(todo.approved('test -f /tmp/shipped'))

    def test_a_sentence_in_verify_is_never_run_nor_listed_for_approval(self):
        self.start()
        self.govern_here()
        from agentkit import memory, todo
        d = memory.seat_dir(self.me())
        n = d / 'speed.md'
        n.write_text(NOTE.format(name='speed', desc='How fast the offline run is', type='fact',
                                 extra='verify: the numbers hold for this build; re-measure after the engine changes',
                                 body='About 40 s a day.'))
        out, err, code = self.write(n)
        self.assertEqual(code, 2)
        self.assertIn('verify must be a read-only command', err)
        self.assertEqual(memory.verify_commands(d), [])
        f = todo.file_of(self.me())
        f.write_text('- [ ] measure again\n  verify: when the engine changes, measure again\n')
        self.assertTrue(any('not a sentence' in x for x in todo.lint(f)))
        self.assertEqual(todo.pending(), [])                           # never put to the user as a command
        rows = [r for r in todo.check_all() if r['title'] == 'measure again']
        self.assertEqual(rows[0]['state'], 'invalid')                  # and never run

    def test_a_norm_file_fixed_elsewhere_is_not_checked(self):
        self.start()
        from agentkit import norms
        big = self.project / 'AGENTS.md'
        big.write_text('# Contract\n- agreed on 2031-02-03, see commit 0123abcd\n' + '- a line of the contract\n' * 300)
        found = norms.problems(big, 'project')
        self.assertTrue(any('over the limit' in x for x in found) and len(found) > 1)   # too big, a date in it
        code, out, _ = self.cli('norms', 'check')
        self.assertEqual(code, 1, out)
        self.policy(norms_fixed=[str(big)])
        self.assertEqual(norms.problems(big, 'project'), [])              # nobody here can change it: nothing to report
        code, out, _ = self.cli('norms', 'check')
        self.assertEqual((code, out.strip()), (0, ''))
        self.assertIn('not checked', self.cli('doctor')[1])

    def test_the_daily_review_says_text_only_norms_once_and_shows_failing_checks(self):
        self.start()
        self.govern_here()
        from agentkit import daily, govern, norms, store
        norms.global_file().write_text('# Norms\n- Think about the real need first.\n- Ask before deleting data.\n')
        first = daily.review()['norms']
        self.assertTrue(any('2 now, 2 added' in x for x in first))
        self.assertFalse([x for x in daily.review()['norms'] if 'only as text' in x])   # the same set: not again
        norms.global_file().write_text(norms.global_file().read_text() + '- Keep the change small.\n')
        again = [x for x in daily.review()['norms'] if 'only as text' in x]
        self.assertTrue(again and '+ Keep the change small.' in again[0] and '1 added' in again[0])
        script = self.tmp / 'checks.sh'
        script.write_text('echo "OK   first"\n' + ''.join(f'echo "OK   check {i}"\n' for i in range(80))
                          + 'echo "FAIL disk mount: not mounted"\necho "OK   last"\nexit 1\n')
        self.policy(adopt={'checks': [f'bash {script}']})
        daily.run()
        item = next(x for x in govern.open_items() if x['kind'] == 'selfcheck' and 'adopt.checks' in x['text'])
        self.assertIn('FAIL disk mount: not mounted', item['text'])     # the failing line, however long the output
        self.assertNotIn('OK   check 5', item['text'])
        log = store.state('checks', f'{store.today()}.log')
        self.assertIn(str(log), item['text'])
        self.assertIn('OK   check 79', log.read_text())                  # the whole output is kept

    def test_daily_todo_check_marks_invalid_dates_and_keeps_checking(self):
        from unittest.mock import patch
        from agentkit import daily, store, todo
        from agentkit.i18n import t

        self.start()
        f = todo.file_of(self.me())
        todo.file_of('name:other').write_text('- [ ] Other window item\n  due:\n')
        f.write_text('- [ ] Impossible date\n  due: 2026-02-30\n  verify: echo broken\n'
                     '- [ ] Empty date\n  due:\n'
                     '- [ ] Noncanonical date\n  due: 20260227\n'
                     '- [ ] Due now\n  due: 2026-02-27\n'
                     '- [ ] Due tomorrow\n  due: 2026-02-28\n'
                     '- [ ] Check the build\n  verify: echo ready\n  open-if: ready\n')
        todo.approve('echo broken')
        todo.approve('echo ready')
        with patch.object(store, 'today', return_value='2026-02-27'), \
                patch.object(todo, 'run_verify', return_value=(0, 'ready')) as verify:
            daily.run()
        verify.assert_called_once_with('echo ready', self.me())
        rows = {row['title']: row for row in store.read_json(store.state('daily.json'))['todo']}
        self.assertEqual({title: row['state'] for title, row in rows.items()}, {
            'Impossible date': 'invalid', 'Empty date': 'invalid', 'Noncanonical date': 'invalid',
            'Due now': 'due', 'Due tomorrow': 'open', 'Check the build': 'open', 'Other window item': 'invalid',
        })
        for title, line in (('Impossible date', 1), ('Empty date', 4), ('Noncanonical date', 6)):
            self.assertEqual(rows[title]['output'], t('todo.bad-date', f=f'{f.parent.name}/todo.md', line=line))
        out, _, _ = self.prompt('What needs attention?')
        for title in ('Impossible date', 'Empty date', 'Noncanonical date'):
            self.assertIn(f"- [invalid] {title} ({rows[title]['output']})", out)
        self.assertNotIn('Other window item', out)
        out, _, _ = self.prompt('Anything else?')
        self.assertNotIn('[invalid]', out)

    def test_daily_expires_only_errors_and_approval_reminders_before_review(self):
        from agentkit import daily, govern, store, todo
        self.govern_here()
        gone = 'name:retired'
        active = self.me()
        offline_error = govern.record_error('reported', gone, '')
        stale_error = govern.record_error('reported', active, '')
        offline_check = govern.add('unapproved', 'offline check', gone)
        todo_file = todo.file_of(active)
        todo_file.write_text('- [ ] check build\n  verify: echo ready\n')
        daily.run()
        stale_check = next(x['id'] for x in govern.open_items() if x['dedupe'] == 'unapproved')
        todo.approve('echo ready')
        protected = ('proposal', 'crossseat', 'escalate', 'admit', 'admit-review', 'selfcheck', 'confirm',
                     'daily-review', 'digest')
        protected_ids = {govern.add(kind, 'still needs attention', gone) for kind in protected}
        old = time.time() - 100 * 86400
        with store.update_json(store.path(*govern.INBOX)) as data:
            for item in data['items']:
                if item['id'] in protected_ids or item['id'] == stale_check or item['ref'] == stale_error:
                    item['created_unix'] = old
        with store.update_json(store.path(*govern.ERRORS)) as data:
            data['items'][-1]['at'] = datetime.fromtimestamp(old).isoformat()
        daily.run()
        items = govern.inbox()['items']
        by_id = {x['id']: x for x in items}
        by_ref = {x['ref']: x for x in items if x['ref']}
        self.assertTrue(all(by_id[i]['status'] == 'open' for i in protected_ids))
        overdue = '\n'.join(store.read_json(store.state('daily.json'))['review']['inbox'])
        self.assertTrue(all(i in overdue for i in protected_ids))
        for item, reason in ((by_ref[offline_error], f'source seat offline: {gone}'),
                             (by_id[offline_check], f'source seat offline: {gone}'),
                             (by_ref[stale_error], 'auto-expired after 7 days without action'),
                             (by_id[stale_check], 'auto-expired after 7 days without action')):
            with self.subTest(item=item['id']):
                self.assertEqual((item['status'], item['left'], item['note'], item['by']),
                                 ('closed', 'reason:auto-expired', reason, 'agent-kit'))
                self.assertTrue(item['closed'])
                self.assertNotIn(item['id'], overdue)
        self.assertFalse(any(x['kind'] == 'unapproved' for x in govern.open_items()))
        self.assertEqual({(x['id'], x['status'], x['landed_as']) for x in store.read_json(store.path(*govern.ERRORS))['items']},
                         {(ref, 'closed', 'reason:auto-expired') for ref in (offline_error, stale_error)})

    def test_inbox_expiry_uses_policy_and_respects_cutoff_and_missing_dates(self):
        from agentkit import govern, store
        self.govern_here()
        now = int(time.time())
        self.policy(budgets={'inbox_auto_expire_days': 0})
        ids = [govern.add('unapproved', 'check') for _ in range(3)]
        with store.update_json(store.path(*govern.INBOX)) as data:
            for item, age in zip(data['items'], (3 * 86400 + 1, 3 * 86400, None)):
                if age is None:
                    del item['created_unix']
                else:
                    item['created_unix'] = now - age
        offline = govern.add('unapproved', 'check', 'name:gone')
        with mock.patch.object(time, 'time', return_value=now):
            govern.prune_inbox()
            self.assertEqual({x['id'] for x in govern.open_items()}, set(ids))
            self.assertEqual(govern.inbox()['items'][-1]['id'], offline)
            self.policy(budgets={'inbox_auto_expire_days': 3})
            govern.prune_inbox()
            self.assertEqual({x['id'] for x in govern.open_items()}, set(ids[1:]))
            self.assertEqual(govern.inbox()['items'][0]['note'], 'auto-expired after 3 days without action')
            govern.prune_inbox(auto_expire_days=2)
            self.assertEqual([x['id'] for x in govern.open_items()], ids[2:])

    def test_named_strict_scope_directory_report_expires_only_by_age(self):
        from agentkit import daily, govern, seats, store
        seats.set_governance('name:control')
        self.policy(strict=True, strict_scope='named')
        self.assertEqual(self.start()[2], 0)
        code, out, err = self.cli('error', 'report', 'sample mistake', env={'CLAUDE_CODE_SESSION_ID': 's1'})
        self.assertEqual(code, 0, err)
        ref = out.strip()
        item, = [x for x in govern.open_items() if x.get('ref') == ref]
        self.assertEqual(item['seat'], self.me())
        reg = seats.registry()
        self.assertNotIn(self.me(), reg['seats'].keys() | reg['pending'].keys())
        daily.run()
        self.assertIn(item['id'], [x['id'] for x in govern.open_items()])
        with store.update_json(store.path(*govern.INBOX)) as data:
            next(x for x in data['items'] if x['id'] == item['id'])['created_unix'] -= 8 * 86400
        daily.run()
        closed = next(x for x in govern.inbox()['items'] if x['id'] == item['id'])
        self.assertEqual((closed['status'], closed['note']), ('closed', 'auto-expired after 7 days without action'))

    def test_offline_expiry_requires_a_usable_nonempty_registry(self):
        from agentkit import govern, seats, store
        pending = 'name:waiting'
        waiting = govern.add('unapproved', 'check', pending)
        gone = govern.add('unapproved', 'check', 'name:gone')
        stale = govern.add('unapproved', 'old check', pending)
        with store.update_json(store.path(*govern.INBOX)) as data:
            data['items'][-1]['created_unix'] -= 8 * 86400
        with mock.patch.object(seats, 'registry', side_effect=seats.RegistryError('seats.json', 'invalid')):
            govern.prune_inbox()
        self.assertEqual({x['id'] for x in govern.open_items()}, {waiting, gone})
        self.assertEqual(next(x for x in govern.inbox()['items'] if x['id'] == stale)['left'], 'reason:auto-expired')
        govern.prune_inbox()  # an empty registry gives no evidence that a seat was retired
        self.assertEqual({x['id'] for x in govern.open_items()}, {waiting, gone})
        with mock.patch.object(seats, 'registry', return_value=dict(seats={}, pending={pending: {}}, governance='')):
            govern.prune_inbox()
        self.assertEqual([x['id'] for x in govern.open_items()], [waiting])

    def test_tier_zero_only_expires_errors_and_approval_reminders_after_thirty_days(self):
        from agentkit import govern, store
        protected = ('proposal', 'crossseat', 'escalate', 'admit', 'admit-review', 'selfcheck', 'confirm',
                     'daily-review', 'digest')
        for kind in (*protected, 'error', 'unapproved'):
            govern.add(kind, 'review this')
        old = govern.add('proposal', 'already handled')
        self.assertEqual(govern.close(old, 'reason', 'already resolved'), '')
        with store.update_json(store.path(*govern.INBOX)) as data:
            for item in data['items']:
                item['created_unix'] -= (91 if item['id'] == old else 31) * 86400
        govern.prune_inbox(auto_expire_days=0)
        self.assertEqual({x['kind'] for x in govern.open_items()}, set(protected))
        closed = [x for x in govern.inbox()['items'] if x['status'] == 'closed']
        self.assertEqual([(x['kind'], x['left']) for x in closed],
                         [('error', 'reason:expired'), ('unapproved', 'reason:expired')])

    def test_offline_expiry_resolves_aliases_policy_and_invalid_imports(self):
        from agentkit import govern, seats
        self.policy(permissions={'review': ['policy-holder']})
        reg = seats.EffectiveRegistry(dict(seats={'name:current': {}}, pending={'name:pending': {}}, governance='',
                                           renamed={'name:old': 'name:middle', 'name:middle': 'name:current'}))
        reg.invalid_imports.add('name:imported')
        active = ('name:current', 'name:pending', 'name:policy-holder', 'name:imported', 'name:old')
        for seat in (*active, 'name:gone'):
            govern.add('unapproved', 'check', seat)
        with mock.patch.object(seats, 'registry', return_value=reg):
            govern.prune_inbox(auto_expire_days=0)
        self.assertEqual({x['seat'] for x in govern.open_items()}, set(active))
        self.policy(permissions={})
        with mock.patch.object(seats, 'registry', return_value=dict(seats={}, pending={}, governance='',
                                                                    retired_domains=['d-old'])):
            govern.prune_inbox(auto_expire_days=0)
        self.assertFalse(govern.open_items())

    def test_shared_error_reference_survives_until_no_open_item_references_it(self):
        from agentkit import govern, store
        ref = govern.record_error('reported', self.me(), '')
        with store.update_json(store.path(*govern.INBOX)) as data:
            data['items'][0]['created_unix'] -= 8 * 86400
        escalation = govern.add('escalate', 'follow up', self.me(), ref=ref)
        with mock.patch.object(govern, 'land_error', wraps=govern.land_error) as land:
            govern.prune_inbox()
            govern.prune_inbox()  # also covers retrying a previously expired reference
            land.assert_not_called()
        self.assertEqual([x['id'] for x in govern.open_items()], [escalation])
        self.assertEqual(store.read_json(store.path(*govern.ERRORS))['items'][0]['status'], 'open')
        self.assertEqual(govern.inbox()['items'][0]['left'], govern.AUTO_EXPIRED)
        self.assertEqual(govern.close(escalation, 'reason', 'resolved after review'), '')
        govern.prune_inbox()
        self.assertEqual(store.read_json(store.path(*govern.ERRORS))['items'][0]['landed_as'], 'reason')

    def test_escalation_between_expiry_and_ledger_sync_keeps_error_open(self):
        from agentkit import govern, store
        inbox = store.path(*govern.INBOX)
        ref = govern.record_error('reported', self.me(), '')
        other = govern.record_error('reported', self.me(), '')
        with store.update_json(inbox) as data:
            for item in data['items']:
                item['created_unix'] -= 8 * 86400
        update = store.update_json
        inserted = False

        @contextmanager
        def update_then_escalate(path, *args, **kwargs):
            nonlocal inserted
            with update(path, *args, **kwargs) as data:
                yield data
            if path == inbox and not inserted:
                inserted = True
                govern.add('escalate', 'inspect this report', ref=ref)

        land = govern.land_error

        def check_lock(eid, left):
            with self.assertRaises(store.LockTimeout), store.locked(inbox, timeout=0):
                pass
            land(eid, left)

        with mock.patch.object(store, 'update_json', update_then_escalate), mock.patch.object(govern, 'land_error', check_lock):
            govern.prune_inbox()
        self.assertTrue(inserted)
        self.assertEqual({e['id']: e['status'] for e in store.read_json(store.path(*govern.ERRORS))['items']},
                         {ref: 'open', other: 'closed'})
        self.assertEqual([x['ref'] for x in govern.open_items()], [ref])

    def test_open_errors_share_escalation_but_a_reopened_error_keeps_its_reference(self):
        from agentkit import govern, store
        prior = govern.record_error('correction', self.me(), '', key='repeat')
        govern.land_error(prior, 'norm:check')
        first = govern.record_error('reported', self.me(), '')
        second = govern.record_error('reported', self.me(), '')
        self.assertNotEqual(first, second)
        for ref in (first, second):
            self.assertEqual(govern.classify(ref, 'repeat'), 1)
        merged, = [x for x in govern.open_items() if x['kind'] == 'escalate']
        self.assertEqual((merged['ref'], merged['count']), (first, 2))

        expired = govern.record_error('reported', self.me(), '')
        with store.update_json(store.path(*govern.INBOX)) as data:
            next(x for x in data['items'] if x['ref'] == expired)['created_unix'] -= 8 * 86400
        govern.prune_inbox()
        self.assertEqual(govern.classify(expired, 'repeat'), 1)
        self.assertEqual([x['ref'] for x in govern.open_items() if x['kind'] == 'escalate'], [first, expired])
        govern.prune_inbox()
        self.assertEqual(store.read_json(store.path(*govern.ERRORS))['items'][-1]['status'], 'open')

    def test_classifying_expired_error_reopens_ledger_for_escalation(self):
        from agentkit import govern, store
        prior = govern.record_error('correction', self.me(), '', key='repeat')
        govern.land_error(prior, 'norm:check')
        ref = govern.record_error('reported', self.me(), '')
        with store.update_json(store.path(*govern.INBOX)) as data:
            data['items'][-1]['created_unix'] -= 8 * 86400
        govern.prune_inbox()
        self.assertEqual(store.read_json(store.path(*govern.ERRORS))['items'][-1]['landed_as'], govern.AUTO_EXPIRED)
        self.assertEqual(govern.classify(ref, 'repeat'), 1)
        govern.prune_inbox()
        self.assertEqual([(x['kind'], x['ref']) for x in govern.open_items()], [('escalate', ref)])
        reopened = store.read_json(store.path(*govern.ERRORS))['items'][-1]
        self.assertEqual(reopened['status'], 'open')
        self.assertNotIn('closed', reopened)
        self.assertNotIn('landed_as', reopened)

    def test_expiry_days_reject_invalid_arguments_and_fall_back_for_invalid_policy(self):
        from agentkit import config, govern, store
        govern.add('unapproved', 'check')
        with store.update_json(store.path(*govern.INBOX)) as data:
            data['items'][0]['created_unix'] -= 8 * 86400
        for invalid in (-1, 1.5, '3', True):
            with self.subTest(invalid=invalid):
                with self.assertRaises(ValueError):
                    govern.prune_inbox(auto_expire_days=invalid)
                self.policy(budgets={'inbox_auto_expire_days': invalid})
                self.assertEqual(config.policy()['budgets']['inbox_auto_expire_days'], 7)
                self.assertTrue(any('inbox_auto_expire_days' in msg for msg in config.policy_warnings()))
        self.assertEqual(len(govern.open_items()), 1)
        govern.prune_inbox()
        self.assertEqual(govern.inbox()['items'][0]['note'], 'auto-expired after 7 days without action')

    def test_daily_keeps_expired_approval_list_closed_until_commands_change(self):
        from agentkit import daily, govern, store, todo
        todo_file = todo.file_of(self.me())
        first = '- [ ] check build\n  verify: echo ready\n'
        second = '- [ ] check tests\n  verify: echo passed\n'
        todo_file.write_text(first + second)
        daily.run()
        with store.update_json(store.path(*govern.INBOX)) as data:
            reminder = next(x for x in data['items'] if x['kind'] == 'unapproved')
            reminder['created_unix'] -= 8 * 86400
        todo_file.write_text(second + first)
        daily.run()
        daily.run()
        closed, = [x for x in govern.inbox()['items'] if x['kind'] == 'unapproved']
        self.assertEqual((closed['id'], closed['status'], closed['left']),
                         (reminder['id'], 'closed', govern.AUTO_EXPIRED))
        todo_file.write_text(second + first + '- [ ] check docs\n  verify: echo checked\n')
        daily.run()
        new, = [x for x in govern.open_items() if x['kind'] == 'unapproved']
        self.assertNotEqual(closed['fingerprint'], new['fingerprint'])
        self.assertIn('check docs', new['text'])

        todo_file.write_text('- [ ] check release\n  verify: echo released\n')
        daily.run()
        updated, = [x for x in govern.open_items() if x['kind'] == 'unapproved']
        self.assertEqual(updated['id'], new['id'])
        self.assertNotEqual(updated['fingerprint'], new['fingerprint'])
        with store.update_json(store.path(*govern.INBOX)) as data:
            reminder = next(x for x in data['items'] if x['id'] == updated['id'])
            del reminder['fingerprint']  # reminder written before fingerprints were recorded
            reminder['created_unix'] -= 8 * 86400
        daily.run()
        replacement, = [x for x in govern.open_items() if x['kind'] == 'unapproved']
        self.assertNotEqual(replacement['id'], updated['id'])
        self.assertNotIn('fingerprint', next(x for x in govern.inbox()['items'] if x['id'] == updated['id']))
        todo_file.write_text(first + second)  # these commands are new again relative to the latest reminder
        daily.run()
        renewed, = [x for x in govern.open_items() if x['kind'] == 'unapproved']
        self.assertEqual(renewed['fingerprint'], closed['fingerprint'])
        self.assertNotEqual(renewed['id'], closed['id'])

    def test_approval_fingerprint_uses_the_complete_command(self):
        from agentkit import daily, govern, store, todo
        todo_file = todo.file_of(self.me())
        prefix = '- [ ] check build\n  verify: echo ' + 'x' * 200
        todo_file.write_text(prefix + 'first\n')
        daily.run()
        with store.update_json(store.path(*govern.INBOX)) as data:
            old = next(x for x in data['items'] if x['kind'] == 'unapproved')
            old['created_unix'] -= 8 * 86400
        todo_file.write_text(prefix + 'second\n')
        daily.run()
        new, = [x for x in govern.open_items() if x['kind'] == 'unapproved']
        self.assertEqual(old['text'], new['text'])
        self.assertNotEqual(old['id'], new['id'])
        self.assertNotEqual(old['fingerprint'], new['fingerprint'])

    def test_open_legacy_approval_reminder_keeps_its_age_and_replacement_gets_full_ttl(self):
        from agentkit import daily, govern, store, todo
        f = todo.file_of(self.me())
        f.write_text('- [ ] inspect\n  verify: echo first\n')
        daily.run()
        with store.update_json(store.path(*govern.INBOX)) as data:
            legacy = next(x for x in data['items'] if x['kind'] == 'unapproved')
            del legacy['fingerprint'], legacy['command_digests']
            legacy['created_unix'] -= 5 * 86400
        f.write_text('- [ ] inspect\n  verify: echo second\n')
        daily.run()
        old, new = [x for x in govern.open_items() if x['kind'] == 'unapproved']
        self.assertEqual(old, legacy)
        self.assertNotEqual(new['id'], old['id'])
        self.assertGreaterEqual(new['created_unix'], old['created_unix'] + 5 * 86400)
        self.assertTrue(new['fingerprint'])
        self.assertIn('echo second', new['text'])
        with mock.patch.object(time, 'time', return_value=new['created_unix'] + 2 * 86400 + 1):
            daily.run()
        remaining, = [x for x in govern.open_items() if x['kind'] == 'unapproved']
        self.assertEqual((remaining['id'], remaining['created_unix']), (new['id'], new['created_unix']))
        self.assertEqual(next(x for x in govern.inbox()['items'] if x['id'] == old['id'])['left'], govern.AUTO_EXPIRED)

    def test_approving_a_subset_keeps_remaining_commands_original_expiry(self):
        from agentkit import daily, govern, store, todo
        f = todo.file_of(self.me())
        f.write_text('- [ ] build\n  verify: echo build\n- [ ] test\n  verify: echo test\n')
        daily.run()
        with store.update_json(store.path(*govern.INBOX)) as data:
            old = next(x for x in data['items'] if x['kind'] == 'unapproved')
            old['created_unix'] -= 6 * 86400
            old['created'] = datetime.fromtimestamp(old['created_unix']).isoformat()
        self.assertEqual(old['command_digests'], sorted(old['command_digests']))
        self.assertEqual(len(old['command_digests']), 2)
        todo.approve('echo build')
        daily.run()
        updated, = [x for x in govern.open_items() if x['kind'] == 'unapproved']
        for key in ('id', 'created', 'created_unix'):
            self.assertEqual(updated[key], old[key])
        self.assertEqual(updated.get('count'), old.get('count'))
        self.assertNotIn('echo build', updated['text'])
        self.assertIn('echo test', updated['text'])
        self.assertNotEqual(updated['fingerprint'], old['fingerprint'])
        self.assertEqual(len(updated['command_digests']), 1)
        self.assertIn(updated['command_digests'][0], old['command_digests'])
        with mock.patch.object(time, 'time', return_value=old['created_unix'] + 7 * 86400 + 1):
            daily.run()
        self.assertFalse(any(x['kind'] == 'unapproved' for x in govern.open_items()))
        self.assertEqual(next(x for x in govern.inbox()['items'] if x['id'] == old['id'])['left'], govern.AUTO_EXPIRED)

    def test_new_approval_command_gets_the_full_ttl(self):
        from agentkit import daily, govern, store, todo
        todo_file = todo.file_of(self.me())
        todo_file.write_text('- [ ] check build\n  verify: echo ready\n')
        daily.run()
        with store.update_json(store.path(*govern.INBOX)) as data:
            old = next(x for x in data['items'] if x['kind'] == 'unapproved')
            old['created_unix'] -= 6 * 86400
            old['created'] = datetime.fromtimestamp(old['created_unix']).isoformat()
        todo_file.write_text(todo_file.read_text() + '- [ ] check docs\n  verify: echo checked\n')
        daily.run()
        updated, = [x for x in govern.open_items() if x['kind'] == 'unapproved']
        self.assertEqual(old['id'], updated['id'])
        self.assertGreaterEqual(updated['created_unix'], old['created_unix'] + 6 * 86400)
        self.assertNotEqual(updated['created'], old['created'])
        with mock.patch.object(time, 'time', return_value=updated['created_unix'] + 86401):
            daily.run()
        next_day, = [x for x in govern.open_items() if x['kind'] == 'unapproved']
        self.assertEqual((next_day['id'], next_day['created_unix']), (updated['id'], updated['created_unix']))

    def test_daily_run(self):
        self.start()
        from agentkit import daily, govern, store, todo
        f = todo.file_of(self.me())
        f.write_text('- [ ] wait for release\n  verify: echo done\n  open-if: pending\n'
                     '- [ ] clean caches\n  verify: rm -rf /tmp/nothing-here\n  open-if: x\n'
                     '- [ ] renew cert\n  due: 2000-01-01\n'
                     '- [ ] pick a name\n  waiting: user\n')
        self.prompt('from now on always ask before deleting')
        self.stop('Noted.')                                            # the look-back reads ended turns
        msg = daily.run()
        self.assertIn('Daily run done', msg)
        st = store.read_json(store.state('daily.json'))
        states = {r['title']: r['state'] for r in st['todo']}
        self.assertEqual(states, {'wait for release': 'unapproved', 'clean caches': 'unapproved', 'renew cert': 'due'})
        kinds = {x['kind'] for x in govern.open_items()}
        self.assertTrue({'daily-review', 'unapproved', 'digest'} <= kinds)
        digest = next(x for x in govern.open_items() if x['kind'] == 'digest')['text']
        self.assertIn('pick a name', digest)
        review = next(x for x in govern.open_items() if x['kind'] == 'daily-review')['text']
        self.assertIn('always ask before deleting', review)
        self.prompt('yes approve that check')
        code, out, _ = self.cli('todo', 'approve', 'echo done', '--quote', 'yes approve that check')
        self.assertEqual(code, 0, out)
        daily.run()
        states = {r['title']: r['state'] for r in store.read_json(store.state('daily.json'))['todo']}
        self.assertEqual(states['wait for release'], 'changed')
        out, _, _ = self.prompt('morning')
        self.assertIn('renew cert', out)
        out, _, _ = self.prompt('again')
        self.assertNotIn('renew cert', out)

    # ------------------------------------------------------------------ the journal
    def test_journal_records_each_turn(self):
        from agentkit import journal, store
        self.start()
        self.prompt('ship the fix, the token is password=hunter2x and ghp_' + 'a' * 36)
        self.write(self.project / 'src' / 'a.py')
        (self.project / '.github' / 'workflows').mkdir(parents=True)       # a repository with CI
        (self.project / '.github' / 'workflows' / 'test.yml').write_text('on: push\n')
        self.run_hook('claude', self.claude('PostToolUse', tool_name='Bash', tool_input={
            'command': "git commit -qm fix && git push -q origin main && python3 -m pytest tests"},
            tool_response={'stdout': '3 passed in 0.2s', 'stderr': ''}))
        self.run_hook('claude', self.claude('PostToolUse', tool_name='Bash', tool_input={
            'command': 'watch -n 5 "tail -8 /tmp/t.log" > /dev/null'}, tool_response={'stdout': '', 'stderr': ''}))
        self.run_hook('claude', self.claude('PostToolUse', tool_name='Bash', tool_input={'command': 'ls -la'},
                                            tool_response={'stdout': 'x', 'stderr': ''}))
        self.run_hook('claude', self.claude('PostToolUse', tool_name='AskUserQuestion', tool_input={},
                                            tool_response={'answers': {'Which way?': 'the small one'}}))
        self.stop('Done: fixed and pushed.\n```\ncode here\n```')
        self.stop('Done again', active=True)                           # a second stop of the same turn adds nothing
        rows = journal.records(store.today())
        self.assertEqual(len(rows), 1)
        r = rows[0]
        self.assertEqual(r['status'], 'done')
        self.assertEqual(r['writes'], ['src/a.py'])                      # not a quoted command, not /dev/null
        self.assertEqual((r['commits'], r['pushed'], r['tests']), (1, True, {'ok': 1}))
        self.assertEqual(r['ncmds'], 2)                                 # what only read is not a step
        self.assertIn('the small one', r['answers'][0])
        self.assertNotIn('hunter2x', json.dumps(r))                     # secrets are masked before anything is written
        self.assertNotIn('ghp_', json.dumps(r))
        self.assertNotIn('code here', r['reply'])
        self.assertEqual(oct(journal.day_file(store.today()).stat().st_mode & 0o777), '0o600')
        page = journal.render(store.today())
        self.assertIn('src/a.py', page)
        self.assertIn('pushed', page)
        self.assertIn('[pushed, CI not checked]', page)                 # what needs attention comes first

    def test_journal_turn_cut_off_and_sent_back(self):
        from agentkit import journal, store
        self.start()
        self.prompt('change b')
        self.write(self.project / 'b.py')
        self.assertEqual(journal.turns(store.today())[0]['status'], 'open')   # read live from the session state
        self.assertIn('(1 running, 0 cut off)', journal.render(store.today()))   # running is not cut off
        self.prompt('and now c')                                        # no stop came: the turn was cut off
        self.policy(patterns={'retraction': 'zzz'})
        rows = journal.records(store.today())
        self.assertEqual([r['status'] for r in rows], ['interrupted'])
        self.assertIn('[cut off]', journal.render(store.today()))
        self.start(source='startup')                                    # a new session: the open turn is closed
        self.assertEqual([r['status'] for r in journal.records(store.today())], ['interrupted', 'interrupted'])
        out, _, _ = self.start(source='startup')
        self.assertIn('change b', out)                                  # a new session of the window sees its last turns

    def test_journal_lookback_and_reader(self):
        from agentkit import daily, govern, journal, store
        self.start()
        self.prompt('from now on keep replies short')
        self.stop('Will do.')
        review = daily.review()['lookback']
        self.assertTrue(any('keep replies short' in x for x in review))
        self.assertFalse((store.path('governance') / 'lookback').exists())   # the user's words stay out of git

    def test_the_journal_window_does_the_daily_review_and_tidies_memory(self):
        """One writer each: the journal window reads the day, reviews and tidies memory (the facts); the norms,
        the rules, the registry and the policy stay governance's, which no longer gets the daily review."""
        from agentkit import daily, govern, journal, memory, seats, store
        self.policy(scope_temp=['~/.claude/jobs/'])  # the test's folders live in the system temp directory
        self.start()
        self.govern_here()
        self.prompt('we decided to keep the cache for a week')
        self.stop('Noted.')
        reader, lab = self.other('reader'), self.other('lab')
        seats.admit(f'dir:{reader.resolve()}', 'daily journal and review', tags_=['journal', 'readonly'])
        seats.admit(f'dir:{lab.resolve()}', 'lab')
        me = f'dir:{reader.resolve()}'
        self.assertEqual(journal.reporter(), me)
        yesterday = journal.days_back(2)[1]
        journal.append(dict(journal.records(store.today())[0], start=f'{yesterday}T10:00:00'), yesterday)
        self.start('s3', lab)
        code, out, err = self.cli('propose', 'the cache is kept for a week', '--kind', 'memory', cwd=lab,
                                  env={'CLAUDE_CODE_SESSION_ID': 's3'})
        self.assertEqual(code, 0, out + err)
        daily.run()
        review = next(x for x in govern.open_items() if x['kind'] == 'daily-review')
        self.assertIn('keep the cache for a week', review['text'])         # the whole look-back is in its review
        mine = {x['kind'] for x in govern.items_for(me, False)}
        self.assertEqual(mine, {'daily-review', 'digest', 'proposal'})     # the review, the digest, memory proposals
        theirs = {x['kind'] for x in govern.items_for(self.me(), True)}
        self.assertFalse(theirs & {'daily-review', 'digest'})              # governance gets no daily routine
        box = store.read_json(govern.seatbox(me))
        self.assertTrue(any(review['id'] in x['text'] and str(journal.page_file(yesterday)) in x['text'] for x in box['items']))
        out, _, _ = self.start('s2', reader)
        self.assertIn(review['id'], out)                                   # it sees its items when it starts
        # memory: every window's and the global facts, written directly
        fact = 'see the note\n'
        lab_note = memory.seat_dir(f'dir:{lab.resolve()}') / 'cache.md'
        for path, text, want in (
                (lab_note, fact, 0),
                (memory.global_dir() / 'cache.md', fact, 0),
                (memory.global_dir() / 'never.md', '---\nname: never\nwhen:\n  event: shell\naction: block\n---\nno\n', 2),
                (store.path('norms.md'), fact, 2), (store.path('policy.json'), '{}', 2), (store.path('seats.json'), '{}', 2),
                (memory.seat_home(f'dir:{lab.resolve()}') / 'todo.md', fact, 2),    # a window's to-dos are its own
                (self.project / 'x.py', fact, 2)):                                  # and no project work
            _, err, code = self.run_hook('claude', self.claude('PreToolUse', 's2', reader, tool_name='Write',
                                                               tool_input={'file_path': str(path), 'content': text}))
            self.assertEqual(code, want, f'{path} {err}')
        rule = memory.global_dir() / 'held.md'
        rule.write_text('---\nname: held\ndescription: a rule\nwhen:\n  event: shell\n  pattern: zzz\naction: remind\n---\nno\n')
        _, _, code = self.run_hook('claude', self.claude('PreToolUse', 's2', reader, tool_name='Write',
                                                         tool_input={'file_path': str(rule), 'content': fact}))
        self.assertEqual(code, 2)                                          # an entry that is a rule is governance's
        for cmd, want in ((f'agent-kit inbox close {review["id"]} --left done --note tidied', 0),
                          ('agent-kit memory promote cache.md', 0), ('agent-kit transcript lab', 0),
                          ('agent-kit propose "the norm on replies is too long"', 0),
                          ('agent-kit seat admit lab', 2), ('agent-kit tell lab hi', 2), ('agent-kit todo approve x', 2),
                          (f'rm {rule}', 2), (f'rm {lab_note}', 0)):
            _, err, code = self.bash(cmd, 's2', reader)
            self.assertEqual(code, want, cmd + err)
        other = govern.add('selfcheck', 'a rule no longer blocks')
        _, _, code = self.bash(f'agent-kit inbox close {other} --left reason --note x', 's2', reader)
        self.assertEqual(code, 2)                                          # the rest of the inbox is governance's

    def test_journal_window_reads_its_own(self):
        self.start()
        self.prompt('hello')
        self.stop('hi')
        code, out, _ = self.cli('journal', env={'CLAUDE_CODE_SESSION_ID': 's1'})
        self.assertEqual(code, 0, out)
        self.assertIn('hello', out)
        code, out, _ = self.cli('journal', '--seat', 'someone-else', env={'CLAUDE_CODE_SESSION_ID': 's1'})
        self.assertEqual(code, 1)
        code, out, _ = self.cli('journal', '--since', '2000-01-01')     # the user, outside any window: everything
        self.assertIn('hello', out)

    def test_packs_load_and_self_test(self):
        from agentkit import config, memory, rules
        for f in sorted(Path(config.PACKS).glob('*/*.md')):
            fm, _ = memory.parse(f)
            self.assertEqual(memory.rule_problems(f, fm), [], f.name)
            self.assertLessEqual(len(fm['description']), 80, f.name)
        self.policy(packs=['coding', 'research', 'ops'])
        ids = {r.id for r in rules.all_rules()}
        self.assertTrue({'PK-commit-secrets', 'PK-raw-data', 'PK-prod-change'} <= ids)
        self.assertEqual(rules.self_test(), [])
        self.start()
        _, err, code = self.bash('git add .env')
        self.assertEqual(code, 2)

    def test_features_hand_areas_to_existing_tools(self):
        """Stage-one use: agent-kit enforces rules, memory/to-dos/norms stay with the user's own tools."""
        legacy = self.tmp / 'legacy'
        (legacy / 'memory').mkdir(parents=True)
        (legacy / 'windows.json').write_text(json.dumps({'ops-seat': {'duty': 'ops', 'research': False},
                                                          'lab': {'duty': 'research', 'research': True}}))
        self.policy(features={'memory': False, 'todo': False, 'norms': False, 'session_context': False},
                    todo_files_extra=[str(legacy / 'memory' / 'queue.md')], durable_paths_extra=[str(legacy / 'memory') + '/'],
                    seat_registry_import=str(legacy / 'windows.json'), strict=True, strict_scope='named', governance_seat='gov')
        from agentkit import seats
        self.assertEqual(seats.tags('name:lab'), ['research'])
        out, _, _ = self.start()
        self.assertNotIn('one fact per file', out.lower())
        self.prompt('when is the gate ready')
        self.run_hook('claude', self.claude('PostToolUse', tool_name='Edit', tool_input={'file_path': str(legacy / 'memory' / 'queue.md')}))
        _, _, code = self.stop("After the build finishes, I'll check the logs.")
        self.assertEqual(code, 0)
        self.prompt('from now on always ask me first')
        self.run_hook('claude', self.claude('PostToolUse', tool_name='Write', tool_input={'file_path': str(legacy / 'memory' / 'x.md')}))
        _, _, code = self.stop('ok')
        self.assertEqual(code, 0)

    def test_a_window_is_renamed_with_everything_it_has(self):
        from agentkit import govern, journal, memory, seats, session, store, todo
        reg = self.tmp / 'windows.json'
        reg.write_text(json.dumps({'ops': {'duty': 'engine and machine work', 'scope': [str(self.project)]}}))
        self.policy(seat_registry_import=str(reg), governance_seat='gov', permissions={'ops': ['ops']})
        self.start('s2', self.project, seat_env='ops')
        self.prompt('keep the engine running', 's2')
        self.stop('ok', 's2')
        (memory.seat_dir('name:ops') / 'engine.md').write_text('---\nname: engine\ndescription: x\nmetadata:\n  type: fact\n---\nfact\n')
        todo.file_of('name:ops').write_text('- [ ] restart the feed\n  waiting: user\n')
        iid = govern.add('proposal', 'from ops', 'name:ops')
        with store.update_json(store.path(seats.REGISTRY)) as r:   # what the registry kept before
            r.setdefault('seats', {})['name:ops'] = {'duty': 'engine and machine work'}
        os.environ['AGENT_KIT_SEAT'] = 'gov'
        self.start('s9', self.other('gov'), seat_env='gov')
        code, out, err = self.cli('seat', 'rename', 'ops', '--to', 'engine', env={'CLAUDE_CODE_SESSION_ID': 's9'})
        self.assertEqual(code, 0, out + err)
        self.assertIn(str(reg), out)                                       # the imported registry still says ops
        self.assertTrue((memory.seat_dir('name:engine') / 'engine.md').exists())
        self.assertIn('restart the feed', todo.file_of('name:engine').read_text())
        self.assertFalse(store.path('seats', memory.seat_key('name:ops')).exists())
        self.assertEqual(session.load('s2')['seat'], 'name:engine')       # the running window is the new one at once
        self.assertEqual(next(x for x in govern.open_items() if x['id'] == iid)['seat'], 'name:engine')
        self.assertEqual(store.read_json(store.path('policy.json'))['permissions'], {'ops': ['engine']})
        self.assertEqual({r['seat'] for r in journal.records(store.today())} & {'name:ops'}, set())
        code, out, _ = self.cli('seat', 'rename', 'gov', '--to', 'engine', env={'CLAUDE_CODE_SESSION_ID': 's9'})
        self.assertEqual(code, 1, out)                                      # a name that is taken
        # the imported registry renamed first: the rename still moves everything
        reg.write_text(json.dumps({'ops2': {'duty': 'x'}, 'lab': {'duty': 'lab'}}))
        with store.update_json(store.path(seats.REGISTRY)) as r:
            r['seats']['name:lab-old'] = {'duty': 'lab'}
        todo.file_of('name:lab-old').write_text('- [ ] old work\n  waiting: user\n')
        code, out, err = self.cli('seat', 'rename', 'lab-old', '--to', 'lab', env={'CLAUDE_CODE_SESSION_ID': 's9'})
        self.assertEqual(code, 0, out + err)
        self.assertIn('old work', todo.file_of('name:lab').read_text())
        self.start('s3', self.project, seat_env='lab')
        _, err, code = self.bash('agent-kit seat rename engine --to x', 's3')
        self.assertEqual(code, 2)                                          # governance's command

    def test_an_agent_kit_command_changing_the_policy_is_not_put_back(self):
        from agentkit import store
        self.start()
        self.govern_here()
        self.policy(permissions={'ops': ['ops']})
        store.commit('policy', 'test', [store.path('policy.json')])
        # a governance command moves a permission; the hook sees policy.json changed after it
        data = store.read_json(store.path('policy.json'))
        data['permissions'] = {'ops': ['engine']}
        store.write_json(store.path('policy.json'), data)
        self.run_hook('claude', self.claude('PostToolUse', tool_name='Bash', tool_input={'command': 'agent-kit seat rename ops --to engine'},
                                            tool_response={'stdout': 'done', 'stderr': ''}))
        self.assertEqual(store.read_json(store.path('policy.json'))['permissions'], {'ops': ['engine']})
        # an edit by hand is still put back without the user's grant
        data['permissions'] = {'ops': ['someone']}
        store.write_json(store.path('policy.json'), data)
        self.run_hook('claude', self.claude('PostToolUse', tool_name='Bash', tool_input={
            'command': f"sed -i '' 's/engine/someone/' {store.path('policy.json')}"}, tool_response={'stdout': '', 'stderr': ''}))
        self.assertNotEqual(store.read_json(store.path('policy.json'))['permissions'], {'ops': ['someone']})

    def test_governance_keeps_to_its_scope_once_it_has_one(self):
        """Governance sets direction and hands work out: with a scope registered (the agent-kit data, the rules) it
        does not do a window's work itself; without one nothing changes."""
        from agentkit import seats, store
        self.policy(scope_temp=['~/.claude/jobs/'])
        self.start()
        self.govern_here()
        tool = self.other('tool')
        for path, want in ((tool / 'x.py', 0), (store.path('norms.md'), 0)):
            _, _, code = self.write(path, post=False)
            self.assertEqual(code, want, path)
        seats.admit(self.me(), 'governance', [], scope_=[str(store.home())])
        for path, want in ((store.path('norms.md'), 0), (store.path('global', 'memory', 'a.md'), 0),
                           (tool / 'x.py', 2), (self.project / 'x.py', 2)):
            _, err, code = self.write(path, post=False)
            self.assertEqual(code, want, (path, err))
        _, err, code = self.bash(f'cp a.txt {tool}/a.txt')
        self.assertEqual(code, 2, err)
        self.assertIn('AK-seat-scope', err)
        _, _, code = self.bash(f'agent-kit todo assign tool "fix the build" --done-when "make passes"')
        self.assertNotEqual(code, 2)                                      # handing the work out is its job

    def test_delete_extra_only_exempts_known_removals_through_pre_tool_use(self):
        from agentkit import seats
        shared, outside = self.other('shared'), self.other('outside')
        sub, protected = shared / 'old', shared / 'keep'
        sub.mkdir()
        protected.mkdir()
        (outside / 'link').symlink_to(sub)
        self.policy(governance_seat='control', scope_temp=[],
                    delete_extra=['$AGENT_KIT_TEST_SHARED', str(protected), 'outside',
                                  '/mnt/${AGENT_KIT_TEST_UNDEFINED}'])
        seats.admit('name:work', scope_=[str(self.project)], read_scope_=[str(shared)])
        with mock.patch.dict(os.environ, {'AGENT_KIT_TEST_SHARED': str(shared)}):
            os.environ.pop('AGENT_KIT_TEST_UNDEFINED', None)
            self.start(seat_env='work')
            for command, want in (
                    (f'rm -rf {sub}', 0),
                    (f'/bin/rm -f -- {sub}/old.txt', 0),
                    (f'rmdir {sub}', 0),
                    (f'unlink {sub}/old.txt', 0),
                    (f'cd {shared} && rm -rf old', 0),
                    (f'find {sub} -delete', 0),
                    (f'find {sub} -delete -fprint {self.project}/removed.txt', 0),
                    (f'mv {sub} {self.project}/old', 0),
                    (f'rm -rf {shared}', 2),
                    (f'rm -rf {shared.parent}', 2),
                    (f'rm -rf {protected}', 2),
                    (f'rm -rf {shared}/*', 2),
                    (f'rm -rf {outside}/anything', 2),
                    (f'rm -rf {outside}/link', 2),
                    (f'rm -W {sub}/old.txt', 2),
                    (f'rmdir -p {sub}', 2),
                    (f'find {shared} -delete', 2),
                    (f'find -L {sub} -delete', 2),
                    (f"find {sub} -exec rm -f '{{}}' +", 2),
                    (f"find {self.project} -delete -exec touch {sub}/new.txt ';'", 2),
                    (f'find {sub} -delete -fprint {sub}/new.txt', 2),
                    (f'rm -rf {sub} > {sub}', 2),
                    (f'echo hello > {sub}/new.txt', 2),
                    (f'touch {sub}/new.txt', 2),
                    (f'cp a.txt {sub}/new.txt', 2),
                    (f'cp --target-directory={sub} a.txt', 2),
                    (f'mv a.txt {sub}/new.txt', 2),
                    (f'mv --target-directory={sub} a.txt', 2),
                    (f'mv {sub}/old.txt {outside}/new.txt', 2),
                    (f'mv --exchange {sub}/old.txt {self.project}/old.txt', 2)):
                with self.subTest(command=command):
                    _, err, code = self.bash(command)
                    self.assertEqual(code, want, err)
                    if want:
                        self.assertIn('AK-seat-scope', err)

            self.assertEqual(self.write(sub / 'new.txt', post=False)[2], 2)
            for workdir, want in ((shared, ''), (outside, 'AK-seat-scope'), (self.home(), 'AK-internal-files')):
                name = 'state' if workdir == self.home() else 'old'
                out, err, code = self.run_hook('codex', self.claude(
                    'PreToolUse', 'codex-work', tool_name='exec_command',
                    tool_input={'cmd': f'rm -rf {name}', 'workdir': str(workdir)}))
                self.assertEqual(code, 0, err)
                if want:
                    self.assertIn(want, out)
                else:
                    self.assertEqual(out, '')
            for args in (('doctor',), ('seat', 'list'), ('seat', 'list', '--tree')):
                code, out, err = self.cli(*args)
                self.assertEqual(code, 0, err)
                line = next(line for line in out.splitlines() if 'delete_extra' in line)
                self.assertIn(str(shared), line)
                self.assertIn(str(protected), line)
                self.assertNotIn('UNDEFINED', line)
                self.assertNotIn('outside', line)

            for path, want in ((sub / 'old.txt', ''), (shared, 'AK-seat-scope'), (outside / 'link', 'AK-seat-scope')):
                code, out, err = self.cli('hook', '--harness', 'antigravity', input_text=json.dumps({
                    'hookEventName': 'PreToolUse', 'conversationId': 'agy', 'cwd': str(self.project),
                    'toolCall': {'name': 'delete_file', 'args': {'TargetFile': str(path)}},
                }))
                self.assertEqual(code, 0, err)
                if want:
                    self.assertIn(want, out)
                else:
                    self.assertEqual(out, '')

            self.policy(delete_extra=str(shared))
            _, err, code = self.bash(f'rm -rf {sub}')
            self.assertEqual(code, 2, err)
            self.assertIn('AK-seat-scope', err)

    def test_delete_extra_preserves_other_pre_tool_use_guards(self):
        from agentkit import seats, store
        self.policy(governance_seat='control', scope_temp=[], delete_extra=[str(self.home().parent)])
        seats.admit('name:work', scope_=[str(self.project)])
        self.start(seat_env='work')
        for command, rule in (
                (f'rm -rf {self.home()}', 'AK-internal-files'),
                (f'rm -rf {store.path("state", "journal")}', 'AK-internal-files'),
                (f'rm -f {store.path("norms.md")}', 'AK-governance-files'),
                (f'mv {self.home().parent}/id_ed25519 {self.project}/key', 'AK-private-key')):
            with self.subTest(command=command):
                _, err, code = self.bash(command)
                self.assertEqual(code, 2, err)
                self.assertIn(rule, err)

    def test_find_read_only_exec_retains_head_input_semantics(self):
        from agentkit import seats
        shared, outside = self.other('shared'), self.other('outside')
        self.policy(governance_seat='control', scope_temp=[], delete_extra=[], governance_files_extra=[])
        seats.admit('name:work', scope_=[str(self.project)], read_scope_=[str(shared)])
        self.start(seat_env='work')
        read = f"find {shared} -name '*.log' -exec wc -l '{{}}' +"
        for options in ('', f' -fprint {self.project}/list.txt'):
            _, err, code = self.bash(read + options)
            self.assertEqual(code, 0, err)
        for command in (f'{read} -fprint {outside}/list.txt', f'{read} > {outside}/list.txt'):
            _, err, code = self.bash(command)
            self.assertEqual(code, 2, err)
            self.assertIn('AK-seat-scope', err)

        self.policy(governance_files_extra=[str(shared / 'protected.log')])
        self.assertEqual(self.bash(read)[2], 0)
        _, err, code = self.bash(f'{read} -fprint {shared}/list.txt')
        self.assertEqual(code, 2, err)
        self.assertIn('AK-seat-scope', err)

    def test_delete_extra_checks_filtered_find_and_relative_glob_candidates(self):
        from agentkit import seats
        shared = self.other('shared')
        (shared / 'nested').mkdir()
        for name in ('old.log', 'restricted.log', 'nested/old.log'):
            (shared / name).touch()
        self.policy(governance_seat='control', scope_temp=[], delete_extra=[str(shared)])
        seats.admit('name:work', scope_=[str(self.project)])
        self.start(seat_env='work')
        for command, rule in (
                (f"find {shared} -mindepth 1 -maxdepth 1 -type f -name 'old.log' -delete", ''),
                (f"find {shared} -mindepth 1 -path '{shared}/old.log' -delete", ''),
                (f"find {shared} -type f -name 'missing.log' -delete", ''),
                (f"find {shared} -type f -name 'old.log' -delete", ''),
                (f"find {shared} -maxdepth 1 -type f -name '[^x]*.log' -delete", 'AK-seat-scope'),
                (f"find {shared} -maxdepth 1 -type f -name 'old.[l]og' -delete", 'AK-seat-scope'),
                (f"find {shared} ! -name 'missing.log' -delete", 'AK-seat-scope'),
                (f'find {shared} -delete', 'AK-seat-scope'),
                (f'cd {shared} && rm old*.log', ''),
                (f'cd {shared} && rm ./old*.log', '')):
            with self.subTest(command=command):
                _, err, code = self.bash(command)
                self.assertEqual(code, 2 if rule else 0, err)
                if rule:
                    self.assertIn(rule, err)

        self.policy(governance_files_extra=[str(shared / 'restricted.log')])
        for command in (f"find {shared} -mindepth 1 -maxdepth 1 -type f -name 'old.log' -delete",
                        f"find {shared} -maxdepth 1 -type f -name '[^x]*.log' -delete",
                        f'cd {shared} && rm restricted*.log',
                        f'cd {shared} && rm ./restricted*.log'):
            with self.subTest(command=command):
                _, err, code = self.bash(command)
                self.assertEqual(code, 2, err)
                self.assertIn('AK-governance-files', err)

    def test_filtered_find_keeps_original_internal_and_governance_write_targets(self):
        from agentkit import seats
        self.policy(governance_seat='control', scope_temp=[], delete_extra=[str(self.other('shared'))])
        seats.admit('name:work', scope_=[str(self.project)])
        self.start(seat_env='work')
        for pattern in ('missing.log', '[^x]*.md'):
            with self.subTest(pattern=pattern):
                _, err, code = self.bash(f"find {self.home()} -maxdepth 1 -type f -name '{pattern}' -delete")
                self.assertEqual(code, 2, err)
                self.assertIn('AK-internal-files', err)
                self.assertIn('AK-governance-files', err)

    def test_delete_extra_preserves_logical_pwd_and_subshell_entry_directories(self):
        from agentkit import seats
        shared, outside = self.other('shared'), self.other('outside')
        sub = shared / 'sub'
        sub.mkdir()
        (outside / 'link').symlink_to(sub)
        self.policy(governance_seat='control', scope_temp=[], delete_extra=[str(shared)])
        seats.admit('name:work', scope_=[str(self.project)])
        self.start(seat_env='work')
        for command, want in (
                (f'cd {shared} && rm -rf old', 0),
                (f'cd {outside}/link/.. && rm -rf old', 2),
                (f'cd {outside}/link && cd .. && rm -rf old', 2),
                (f'cd {shared} && cd -P {outside} && rm -rf old', 2),
                (f'cd {shared} && cd - && rm -rf old', 2),
                (f'cd {shared} && cd - && rm -rf {shared}/old', 0),
                (f"(rm -f old.log); cd {shared}", 2),
                (f'(cd {shared} && pwd); rm -rf old', 2),
                (f'cd {shared} && (rm -f old.log); cd {outside}', 0),
                (f'(cd {shared} && (rm -f old.log)); cd {outside}', 0),
                (f"bash -c 'rm -f old.log'; cd {shared}", 2),
                (f"sh -c 'rm -f old.log'; cd {shared}", 2),
                (f"cd {shared} && bash -c 'rm -f old.log'; cd {outside}", 0),
                (f"cd {outside}/link && sh -c 'cd .. && rm -f old.log'", 2),
                (f"bash -c 'cd {shared} && rm -f old.log'; cd {outside}", 0),
                (f"cd {shared} && bash -c 'cd - && rm -f old.log'", 2)):
            with self.subTest(command=command):
                _, err, code = self.bash(command, cwd=outside)
                self.assertEqual(code, want, err)
                if want:
                    self.assertIn('AK-seat-scope', err)

    def test_readonly_session_shows_path_policies_but_gets_no_delete_exception(self):
        from agentkit import seats
        shared = self.other('shared')
        protected = self.project / 'policy.json'
        self.policy(governance_seat='control', scope_temp=[], delete_extra=[str(shared)],
                    governance_files_extra=[str(protected)])
        seats.admit('name:reader', tags_=['readonly'])
        seats.admit('name:work', scope_=[str(self.project)])
        out, err, code = self.start('reader', seat_env='reader')
        self.assertEqual(code, 0, err)
        self.assertIn('delete_extra (inactive for this read-only window)', out)
        self.assertIn(str(shared), out)
        self.assertIn('governance_files_extra', out)
        self.assertIn(str(protected), out)
        _, err, code = self.bash(f'rm -f {shared}/old.log', 'reader')
        self.assertEqual(code, 2, err)
        self.assertIn('AK-seat-scope', err)
        out, err, code = self.run_hook('antigravity', {
            'hookEventName': 'PreToolUse', 'conversationId': 'reader-agy', 'cwd': str(self.project),
            'toolCall': {'name': 'delete_file', 'args': {'TargetFile': str(shared / 'old.log')}},
        })
        self.assertEqual(code, 0, err)
        self.assertIn('AK-seat-scope', out)
        out, err, code = self.start('work', seat_env='work')
        self.assertEqual(code, 0, err)
        self.assertIn('delete_extra allows deletion', out)
        self.assertIn('governance_files_extra', out)
        self.assertEqual(self.bash(f'rm -f {shared}/old.log', 'work')[2], 0)

    def test_extra_path_policy_displays_show_inactive_status_at_tier_zero(self):
        self.policy(delete_extra=['/mnt/shared'], governance_files_extra=['/mnt/private-policy/rules/*.py'])
        for args in (('doctor',), ('seat', 'list'), ('seat', 'list', '--tree')):
            with self.subTest(args=args):
                code, out, err = self.cli(*args, env={'LANG': 'zh_CN.UTF-8'})
                self.assertEqual(code, 0, err)
                for key in ('delete_extra', 'governance_files_extra'):
                    self.assertIn(f'{key}（已配置、当前档位未启用）', out)

    def test_governance_files_extra_protects_only_listed_paths_through_pre_tool_use(self):
        from agentkit import seats
        repo = self.project
        for directory in ('rules/tests', 'tests', 'managed', 'staging'):
            (repo / directory).mkdir(parents=True)
        for name in ('policy.json', 'rules/check.py', 'staging/check.py', 'staging/notes.txt'):
            (repo / name).touch()
        (repo / 'policy-link.json').symlink_to('policy.json')
        self.policy(governance_seat='control', scope_temp=[], delete_extra=[str(repo)],
                    governance_files_extra=['$AGENT_KIT_TEST_PRIVATE/policy.json', '$AGENT_KIT_TEST_PRIVATE/rules/*.py',
                                            '$AGENT_KIT_TEST_PRIVATE/managed', 'relative.txt',
                                            '/mnt/${AGENT_KIT_TEST_UNDEFINED}/settings.json'])
        seats.admit('name:work', scope_=[str(repo)])
        seats.admit('name:limited', scope_=[str(self.other('limited'))])
        with mock.patch.dict(os.environ, {'AGENT_KIT_TEST_PRIVATE': str(repo)}):
            os.environ.pop('AGENT_KIT_TEST_UNDEFINED', None)
            self.start('work', seat_env='work')
            for name, path, want in (
                    ('Write', 'policy.json', 2), ('Edit', 'rules/check.py', 2),
                    ('Write', 'rules/new.py', 2), ('Write', 'managed/new.txt', 2),
                    ('Write', 'policy-link.json', 2), ('Write', 'tests/test_check.py', 0),
                    ('Edit', 'rules/tests/test_check.py', 0), ('Write', 'relative.txt', 0),
                    ('Read', 'policy.json', 0), ('Read', 'rules/check.py', 0)):
                with self.subTest(tool=name, path=path):
                    _, err, code = self.run_hook('claude', self.claude(
                        'PreToolUse', 'work', tool_name=name, tool_input={'file_path': str(repo / path)}))
                    self.assertEqual(code, want, err)
                    if want:
                        self.assertIn('AK-governance-files', err)
                        self.assertIn('agent-kit propose', err)
                        self.assertNotIn('AK-seat-scope', err)

            for command, want in (
                    ('printf text > policy.json', 2),
                    ('touch rules/new.py', 2),
                    ("sed -i 's/old/new/' rules/check.py", 2),
                    ('cp staging/notes.txt rules/new.py', 2),
                    ('cp staging/check.py rules/', 2),
                    ('cp -R staging/ rules/', 2),
                    ('cp -R staging rules/', 0),
                    ('cp --target-directory=rules staging/check.py', 2),
                    ('mv staging/check.py rules/', 2),
                    ('mv --target-directory=rules staging/check.py', 2),
                    ('mv rules/check.py tests/', 2),
                    ('rm -f rules/*.py', 2),
                    ('rm -rf rules', 2),
                    ('find rules -delete', 2),
                    ('git restore -- rules/check.py', 2),
                    ('git checkout-index -f -a', 2),
                    ('git checkout-index -f -- rules/check.py', 2),
                    ('git reset --hard', 2),
                    ('cat policy.json', 0),
                    ('cat policy.json > tests/policy-copy.json', 0),
                    ('cp policy.json tests/policy-copy.json', 0),
                    ('cp staging/notes.txt rules/', 0),
                    ('cp --target-directory=rules staging/notes.txt', 0),
                    ('mv staging/notes.txt rules/', 0),
                    ('mv --target-directory=rules staging/notes.txt', 0),
                    ('git restore -- tests/test_check.py', 0),
                    ('git checkout-index -- tests/test_check.py', 0),
                    ('git apply --stat tests/test.patch', 0),
                    ('git commit -m "test change"', 0),
                    ('rm -rf rules/tests', 0),
                    ('printf text > tests/test_check.py', 0)):
                with self.subTest(command=command):
                    _, err, code = self.bash(command, 'work')
                    self.assertEqual(code, want, err)
                    if want:
                        self.assertIn('AK-governance-files', err)
                        self.assertIn('agent-kit propose', err)

            self.start('limited', seat_env='limited')
            _, err, code = self.bash('rm -f policy.json', 'limited')
            self.assertEqual(code, 2, err)
            self.assertIn('AK-governance-files', err)
            self.assertNotIn('AK-seat-scope', err)
            self.assertEqual(self.bash('rm -f tests/test_check.py', 'limited')[2], 0)
            self.start('control', seat_env='control')
            self.assertEqual(self.write(repo / 'policy.json', 'control', post=False)[2], 0)
            self.assertEqual(self.bash('printf text > rules/check.py', 'control')[2], 0)

            code, out, err = self.cli('doctor')
            self.assertEqual(code, 0, err)
            line = next(line for line in out.splitlines() if 'governance_files_extra' in line)
            for entry in ('policy.json', 'rules/*.py', 'managed'):
                self.assertIn(str(repo / entry), line)
            self.assertNotIn('relative.txt', line)
            self.assertNotIn('UNDEFINED', line)

    def test_a_read_only_window_and_a_registered_one_no_longer_waits(self):
        reg = self.tmp / 'windows.json'
        reader = self.other('reader')
        reg.write_text(json.dumps({'reader': {'duty': 'reads the journal', 'tags': ['journal', 'readonly']}}))
        self.policy(seat_registry_import=str(reg), governance_seat='gov', scope_temp=['~/.claude/jobs/'])
        from agentkit import seats, store
        with store.update_json(store.path(seats.REGISTRY)) as r:
            r.setdefault('pending', {})['name:reader'] = {'since': 'x'}   # it was waiting before it was registered
        self.assertNotIn('name:reader', seats.registry()['pending'])
        self.start('s2', reader, seat_env='reader')
        _, err, code = self.write(reader / 'x.md', 's2', reader, post=False)
        self.assertEqual(code, 2)                                          # an empty scope is no scope; readonly is
        self.assertIn('read-only window', err)
        _, _, code = self.write(self.tmp / 'home' / '.claude' / 'jobs' / 'a.txt', 's2', reader, post=False)
        self.assertEqual(code, 0)
        for cmd in ('agent-kit journal --detail', 'plutil -p ~/Library/LaunchAgents/x.plist', 'plutil -lint a.plist',
                    'defaults read /Applications/Some.app/Contents/Info.plist CFBundleIdentifier',
                    'defaults -currentHost read com.example.app', 'defaults domains'):
            _, err, code = self.bash(cmd, 's2', reader)
            self.assertEqual(code, 0, cmd + err)
        for cmd in (f'plutil -convert xml1 {reader}/a.plist', f'defaults write {reader}/a.plist key -bool true',
                    f'defaults export com.example.app {reader}/a.plist', f'defaults -host read write {reader}/a.plist k v'):
            _, _, code = self.bash(cmd, 's2', reader)
            self.assertEqual(code, 2, cmd)

    def test_a_scope_written_through_a_link_is_the_directory_it_names(self):
        """A tree moved to another disk with a link left at its old place: the scope may be written either way."""
        disk = self.other('disk')
        real = disk / 'code'
        real.mkdir()
        subprocess.run(['git', 'init', '-q', str(real)], check=True)
        subprocess.run(['git', '-C', str(real), '-c', 'user.name=t', '-c', 'user.email=t@t', 'commit', '-q', '--allow-empty', '-m', 'x'], check=True)
        link = self.tmp / 'home' / 'code'
        link.symlink_to(real)
        reg = self.tmp / 'windows.json'
        reg.write_text(json.dumps({'lab': {'duty': 'x', 'scope': [str(link)]}}))
        self.policy(seat_registry_import=str(reg), governance_seat='gov', scope_temp=['~/.claude/jobs/'])
        subprocess.run(['git', '-C', str(real), 'worktree', 'add', '-q', str(disk / 'wt'), '-b', 'wt'], check=True)
        self.start('s2', link, seat_env='lab')
        for path, cwd, want in ((link / 'a.py', link, 0), (real / 'a.py', link, 0),             # the link or the disk
                                (disk / 'wt' / 'b.py', disk / 'wt', 0),                           # its worktree
                                (disk / 'other.py', link, 2)):
            _, err, code = self.write(path, 's2', cwd, post=False)
            self.assertEqual(code, want, (path, err))

    def test_governance_tries_a_rule_without_leaving_a_record(self):
        from agentkit import govern, store
        self.policy(scope_temp=['~/.claude/jobs/'])
        self.start()
        self.govern_here()
        lab = self.other('lab')
        code, out, err = self.cli('seat', 'new', 'lab', '--duty', 'research', '--scope', str(lab))
        self.assertEqual(code, 0, out + err)
        before = (store.path('governance', 'blocks.jsonl').read_text() if store.path('governance', 'blocks.jsonl').exists() else '',
                  len(govern.inbox()['items']), sorted(p.name for p in store.state('sessions').glob('*')),
                  store.read_json(store.state('heartbeat.json'), {}))
        for args, want, said in (
                (['--seat', 'lab', '--cwd', str(lab), f'cp a.txt {self.project}/a.txt'], 2, 'block  AK-seat-scope'),
                (['--seat', 'lab', '--cwd', str(lab), f'cp a.txt {self.project}/a.txt'], 2, 'AK-seat-scope'),   # twice: no "repeated block"
                (['--seat', 'lab', '--cwd', str(lab), f'cp a.txt {lab}/b.txt'], 0, 'Passes'),
                (['--seat', 'lab', '--cwd', str(lab), '--write', str(self.project / 'x.py')], 2, 'AK-seat-scope'),
                (['--seat', 'lab', '--cwd', str(lab), '--write', str(lab / 'x.py')], 0, 'Passes'),
                (['--seat', 'lab', 'git push --force origin main'], 2, 'AK-force-push')):
            code, out, err = self.cli('rules', 'try', *args)
            self.assertEqual(code, want, out + err)
            self.assertIn(said, out)
        script = self.tmp / 'cmd.txt'
        script.write_text(f'rm -rf {self.project}/build')
        code, out, _ = self.cli('rules', 'try', '--seat', 'lab', '--cwd', str(lab), '--from', str(script))
        self.assertEqual(code, 2, out)
        after = (store.path('governance', 'blocks.jsonl').read_text() if store.path('governance', 'blocks.jsonl').exists() else '',
                 len(govern.inbox()['items']), sorted(p.name for p in store.state('sessions').glob('*')),
                 store.read_json(store.state('heartbeat.json'), {}))
        self.assertEqual(before, after)                                    # no block line, no item, no session, no heartbeat
        self.start('s2', lab, seat_env='lab')
        _, err, code = self.bash('agent-kit rules try "rm -rf /"', 's2', lab)
        self.assertEqual(code, 2)                                          # governance's tool
        self.assertIn('governance command', err)

    def test_test_output_piped_into_a_filter(self):
        self.start()
        for cmd, want in (
                ('python3 -m pytest tests | tail -1', 2),
                ("ssh build-box 'cd r && python3 -m unittest discover' | tail -3", 2),   # the text is what runs there
                ('bash -c "pytest -q tests" | grep -c passed', 2),
                ('set -o pipefail; pytest tests | tail -1', 0),
                ('pytest tests > log 2>&1; tail -1 log', 0),
                # words in a message are not a test run
                ('python3 -c "print(\'all pytest done\')" | head', 0),
                ('node -e "console.log(\'run pytest now\')" | head', 0),
                ('perl -e "print \'run pytest now\'" | head', 0),
                ('python3 send.py -c dev "please run pytest later" | head', 0),
                ('python3 -c "print(1)" -- "run pytest tomorrow" | head', 0),
                ('some-tool send r1 "the build host is free now: go on and run pytest and the unittest suite there" 2>&1 | tail -3', 0),
                ('some-tool send r1 "请接着跑 pytest，结果告诉我" | tail -3', 0)):
            _, err, code = self.bash(cmd)
            self.assertEqual(code, want, cmd + err)

    def test_test_exit_allows_readonly_test_listing_and_blocks_real_runs(self):
        self.start()
        for cmd in (
                'ctest -N | grep foo',
                'ctest --test-dir build -N | grep foo',
                'ctest --show-only | head',
                'ctest --show-only=json-v1 | jq .',  # jq is outside FILTERS, grep below exercises the listing check.
                'ctest --show-only=json-v1 | grep foo',
                'ctest -j -N | head',
                'ctest -j 4 -N | head',
                'ctest --parallel --show-only=json-v1 | head',
                'pytest --collect-only | grep foo',
                'pytest -qkfoo --co | head',
                'python3 -m pytest --co | head',
                'python3 -u -m pytest --co | head',
                'python3 -um pytest --co | head',
                'python3 -uWignore -m pytest --co | head',
                'python3 -uX dev -m pytest --co | head',
                'python3 -W ignore -m pytest --collect-only | grep foo',
                'python3.12 -uB -X dev -Wignore -X=utf8 -m pytest --co | head',
                'python -m pytest -q --collect-only | grep foo',
                'env MODE=ci python3.12 -m pytest -k smoke --co | head',
                'MODE=ci ctest -R smoke -N | grep foo'):
            with self.subTest(cmd=cmd):
                _, err, code = self.bash(cmd)
                self.assertEqual(code, 0, err)

        for cmd in (
                'ctest | grep foo',
                'ctest --test-dir build | grep foo',
                'pytest | tail -5',
                'python3 -m pytest | tail',
                'ctest -R -N | grep foo',
                'ctest -E -N | grep foo',
                'ctest --test-dir -N | grep foo',
                'ctest --build-and-test src build --test-command runner -N | head',
                'ctest -N -S script.cmake | head',
                'ctest --show-only=json-v1 --build-and-test src build --build-generator Ninja | head',
                'ctest -N --test-command runner | head',
                'ctest -N --test-command=runner | head',
                'ctest --script=script.cmake -N | head',
                'ctest -SR script.cmake -N | head',
                'ctest -N -Sscript.cmake | head',
                'ctest -N --script-run=script.cmake | head',
                'ctest -N --script-new-process=script.cmake | head',
                'ctest -- --show-only | grep foo',
                'pytest -k --collect-only | tail',
                'pytest -qk --co | head',
                'python3 -m pytest -m --co | head',
                'pytest --rootdir --co | tail',
                'pytest -- --co | head',
                'python3 runner.py -m pytest --co | tail',
                'python3 -c "print(1)" -m pytest --co | head',
                'python3 -W -m pytest --co | head',
                'python3 -uW -m pytest --co | head',
                'python3 -uc "print(1)" -m pytest --co | head',
                'python3 -m ctest -N | head',
                'ctest -N | grep foo && pytest | tail'):
            with self.subTest(cmd=cmd):
                _, err, code = self.bash(cmd)
                self.assertEqual(code, 2, err)
                self.assertIn('AK-test-exit', err)
                self.assertNotIn('itself failed', err)

    def test_test_exit_unittest_help_and_option_values(self):
        self.start()
        for args, want in (
                ('--help', 0),
                ('discover --help', 0),
                ('-c --help', 0),
                ('-c code --help', 0),
                ('--catch -h', 0),
                ('discover -s tests -p test*.py -t . --help', 0),
                ('-k --help', 2),
                ('-ck -h', 2),
                ('discover -p --help', 2),
                ('discover --pattern -h', 2),
                ('discover -s --help', 2),
                ('discover --start-directory -h', 2),
                ('discover -t --help', 2),
                ('discover --top-level-directory -h', 2),
                ('--version', 2),
                ('-V', 2)):
            with self.subTest(args=args):
                _, err, code = self.bash(f'python3 -m unittest {args} | head')
                self.assertEqual(code, want, err)
                if want:
                    self.assertIn('AK-test-exit', err)

    def test_test_exit_allows_help_and_version_queries(self):
        self.start()
        for cmd in (
                'pytest --help | head',
                'pytest -h | tail',
                'pytest --version | head',
                'pytest -V | head',
                'pytest -c foo.ini --help | head',
                'pytest -cfoo.ini --help | head',
                'pytest -qc foo.ini --help | head',
                'pytest --color yes --help | head',
                'pytest -qksmoke --help | head',
                'pytest --help -- -e | head',
                'env -S "pytest -k xargs --help" | head',
                'env TOOL=tools/xargs pytest --help | head',
                'env -u xargs pytest --help | head',
                'env --unset xargs pytest --help | head',
                'env -C ./xargs pytest --help | head',
                'env --chdir ./xargs pytest --help | head',
                'python3 -m pytest --help | head',
                'python3 -m pytest -c pytest.ini --help | head',
                'python3 -m pytest -V | head',
                'python3 .venv/bin/pytest -c foo.ini --help | head',
                'python3 .venv/bin/pytest -V | head',
                'pytest-3.12 -c foo.ini --help | head',
                'python3 -V -m pytest | head',
                'python3 -uh -m pytest | head',
                'python3 -h -m pytest -c foo.ini | head',
                'python3 -h -m pytest -c foo.ini --co | head',
                'python3 --help -m pytest -c foo.ini | head',
                'python3 --version -m unittest | head',
                'python3 -uWignore -Xdev -m pytest --help | head',
                'python3.12 -W ignore -X dev -m pytest --version | head',
                'python3 --check-hash-based-pycs always -m pytest -h | head',
                'ctest --help | head',
                'ctest -R smoke --version | head'):
            with self.subTest(cmd=cmd):
                _, err, code = self.bash(cmd)
                self.assertEqual(code, 0, err)

    def test_test_exit_blocks_runs_with_help_as_data_or_with_execution_options(self):
        self.start()
        for cmd in (
                'pytest -q | head',
                'pytest -- --help | head',
                'pytest -k --help | head',
                'python3 .venv/bin/pytest -k --help | head',
                'pytest-3 -k --help | head',
                'pytest-3.12 -k --help | head',
                'pytest -k -V | head',
                'pytest -c --help | head',
                'pytest -qc --help | head',
                'python3 -m pytest -c --help | head',
                'pytest -qk --help | head',
                'pytest --color --version | head',
                'python -m pytest -qk -h | head',
                'python3 -uW --help -m pytest | head',
                'python3 -X --version -m pytest | head',
                'python3 --check-hash-based-pycs -h -m pytest | head',
                'python3 -c "pytest.main([\'--help\'])" | head',
                'python3 -c "print(1)" -m pytest --help | head',
                'python3 -uc "print(1)" -m pytest --help | head',
                'python3 -h -c "print(1)" -m pytest | head',
                'python3 -uh -c "pytest" | head',
                'python3 --help -ue code -m pytest | head',
                'python3 -m runner pytest --help | head',
                'python3 runner.py pytest --help | head',
                './pytest-env/bin/uv run python3 -X --help -m unittest | head',
                './pytest/bin/uv run ctest --build-and-test src build --test-command runner --help | head',
                './pytest/bin/podman run --rm -h ci image pytest | head',
                'python3 ./pytest/bin/runner.py pytest --help | head',
                'podman run --rm -h ci image pytest | head',
                'uv run python3 -X --help -m unittest | head',
                'uv run ctest --build-and-test src build --test-command runner --help | head',
                'bash -c "pytest" --help | head',
                'ssh host "pytest" --help | head',
                'xargs pytest --help | head',
                'env MODE=ci xargs -n 1 pytest --version | head',
                'env -u pytest xargs pytest --help | head',
                'env -u xargs xargs pytest --help | head',
                'env -C ./xargs -S "xargs pytest" --help | head',
                'env -S "xargs -n 1 pytest" --help | head',
                'xargs env -S "python3 -u -m pytest --help" | head',
                'env --split-string="xargs pytest --help" | head',
                'ctest -V | head',
                'ctest -R --help | head',
                'ctest -S script.cmake --help | head',
                'ctest --help -Sscript.cmake | head',
                'ctest --script=script.cmake -h | head',
                'ctest --build-and-test src build --test-command runner --help | head',
                'pytest --help | head && pytest -q | tail'):
            with self.subTest(cmd=cmd):
                _, err, code = self.bash(cmd)
                self.assertEqual(code, 2, err)
                self.assertIn('AK-test-exit', err)

    def test_test_exit_help_with_configured_tool(self):
        self.policy(test_tools='check_suite')
        self.start()
        for cmd, want in (
                ('check_suite.py --help 2>&1 | head -n 20', 0),
                ('./scripts/check_suite.py --help 2>&1 | head -n 20', 0),
                ('python3 check_suite.py --help 2>&1 | head -n 20', 0),
                ('python3 -u check_suite.py -h | head', 0),
                ('python3 -m check_suite --help | head', 0),
                ('env MODE=ci check_suite.py --version | head', 0),
                ('check_suite.py --config settings --help | head', 0),
                ('python3 check_suite.py | head -n 20', 2),
                ('python3 -W --help check_suite.py | head', 2),
                ('python3 -c "x" check_suite.py --help | head', 2),
                ('python3 -m check_suite -e code --help | head', 2),
                ('python3 check_suite.py -c code --help | head', 2),
                ('check_suite.py -c code --help | head', 2),
                ('check_suite.py -e code --help | head', 2),
                ('check_suite.py -V | head', 2),
                ('check_suite.py -- -h | head', 2),
                ('check_suite.py -- --version | head', 2),
                ('check_suite.py --help -e code | head', 2),
                ('check_suite.py -ce code --help | head', 2),
                ('check_suite.py -ccode --version | head', 2),
                ('check_suite.py -ecode --help | head', 2),
                ('check_suite.py --eval code --help | head', 2),
                ('check_suite.py --eval=code --help | head', 2),
                ('check_suite.py --command code -h | head', 2)):
            with self.subTest(cmd=cmd):
                _, err, code = self.bash(cmd)
                self.assertEqual(code, want, err)
                if want:
                    self.assertIn('AK-test-exit', err)

    def test_test_exit_pytest_alias_when_configured(self):
        self.policy(test_tools=r'py\.test')
        self.start()
        self.assertEqual(self.bash('python3 .venv/bin/py.test -c foo.ini -V | head')[2], 0)
        self.assertEqual(self.bash('python3 .venv/bin/py.test -k --help | head')[2], 2)
        for tool in ('py.test', 'python3 -m py.test', 'python3 -uB -m py.test', 'py.test-3'):
            self.assertEqual(self.bash(tool + ' --co | head')[2], 0)
            self.assertEqual(self.bash(tool + ' --help | head')[2], 0)
            self.assertEqual(self.bash(tool + ' -c foo.ini -V | head')[2], 0)
            self.assertEqual(self.bash(tool + ' -k -V | head')[2], 2)
            self.assertEqual(self.bash(tool + ' -qk --help | head')[2], 2)
            _, err, code = self.bash(tool + ' | head')
            self.assertEqual(code, 2, err)
            self.assertIn('AK-test-exit', err)
            self.assertNotIn('itself failed', err)

    def test_a_script_quoting_an_internal_path_is_not_writing_it(self):
        self.start()
        state = '~/.agent-kit/state/journal'
        for cmd, want in (
                (f"python3 - <<'EOF'\nfrom pathlib import Path\np = Path('src/x.py'); s = p.read_text()\n"
                 f"p.write_text(s.replace('a', '{state}'))\nEOF", 0),          # every write names its target
                (f"python3 - <<'EOF'\nwith open('notes.md', 'w') as f:\n    f.write('see {state}')\nEOF", 0),
                (f"python3 - <<'EOF'\nfrom pathlib import Path\nimport os\np = Path(os.path.expanduser('{state}/x'))\np.write_text('')\nEOF", 2),  # a target it cannot tell
                (f"python3 - <<'EOF'\nimport json\njson.dump({{}}, open(make('{state}'), 'w'))\nEOF", 2),
                (f'readlink -f $(which agent-kit); ls {state}', 0),                # a substitution earlier on the line
                (f"python3 - <<'EOF'\nfrom pathlib import Path\np = Path.home() / '.agent-kit' / 'state' / 'x'\np.write_text('')\nEOF", 2),
                (f"cat > notes.md <<'EOF'\nthe pages live in {state} and the policy in ~/.agent-kit/policy.json\nEOF", 0),
                (f"bash <<'EOF'\nrm -rf {state}\nEOF", 2)):                    # a here-document a shell runs is code
            _, err, code = self.bash(cmd)
            self.assertEqual(code, want, cmd + err)

    def test_an_imported_registry_gives_each_window_its_scope(self):
        import os
        reg = self.tmp / 'windows.json'
        lab, ops = self.other('lab'), self.other('ops')
        reg.write_text(json.dumps({'lab': {'duty': 'research', 'scope': [str(lab)]}, 'ops': {'duty': 'machine work'}}))
        # the test's folders live in the system temp directory, which every scope may write: name the allowed ones
        self.policy(seat_registry_import=str(reg), strict=True, strict_scope='named', governance_seat='gov',
                    scope_temp=['~/.claude/jobs/', '~/.claude/plans/', '~/.claude/projects/'])
        defaults = json.loads((Path(__file__).resolve().parents[1] / 'policy' / 'default.json').read_text())['scope_temp']
        self.assertTrue({'~/.claude/jobs/', '~/.claude/plans/', '~/.claude/projects/'} <= set(defaults))
        from agentkit import seats
        self.assertEqual(seats.scope('name:lab'), [str(lab)])
        reg.write_text(json.dumps({'lab': {'duty': 'research and notes', 'scope': [str(lab), str(ops)]}, 'ops': {'duty': 'x'}}))
        self.assertEqual(seats.scope('name:lab'), [str(lab), str(ops)])  # the registry is the truth, changes and all
        self.assertEqual(seats.duty('name:lab'), 'research and notes')
        models = self.other('models')                                     # another window's output this one reads
        reg.write_text(json.dumps({'lab': {'duty': 'research', 'scope': [str(lab)], 'read_scope': [str(models)]},
                                   'ops': {'duty': 'x'}}))
        self.assertEqual(seats.read_scope('name:lab'), [str(models)])
        out, _, _ = self.start('s2', lab, seat_env='lab')
        self.assertIn(str(models), out)                                   # it is told where it may take inputs from
        for cmd, want in (
                (f'E={models}; B=$E/bin/simulate; C=$E/data/batch-a; $B describe --data $C; '
                 f'$B run --data $C --verify auto --out results-a --threads 12', 0),   # a program reads its input there
                (f'{models}/bin/simulate run --data {models}/data --out {lab}/out', 0),
                (f'{models}/bin/simulate run --data {self.project}/data', 2),           # not an input directory
                (f'{lab}/venv/bin/python {lab}/check.py {models}/results/batch-a {lab}/report', 0),   # a script's inputs
                (f'python3 {lab}/check.py {models}/results {self.project}/report', 2),
                (f'cp x {models}/y', 2), (f'echo 1 > {models}/y', 2), (f'E={models}; cp x $E/y', 2),   # a certain write
                (f'E={models}; echo 1 > $E/y', 2), (f'rm -rf {models}/cache', 2), (f'tar -xf a.tar -C {models}', 2),
                (f'tar -tf {models}/a.tar', 0), (f'tar -xf {models}/a.tar', 0), (f'unzip -o {models}/a.zip -d {models}', 2),
                (f"python3 - <<'EOF'\nopen('{models}/y', 'w').write('x')\nEOF", 2)):
            _, err, code = self.bash(cmd, 's2', lab)
            self.assertEqual(code, want, (cmd, err))
        _, _, code = self.write(models / 'y.txt', 's2', lab, post=False)
        self.assertEqual(code, 2)
        code, out, _ = self.cli('seat', 'list')
        self.assertIn(f'read_scope={models}', out)
        _, err, code = self.write(self.project / 'x.py', 's2', lab, post=False)
        self.assertEqual(code, 2)
        self.assertIn('ask governance to widen', err)                    # it says who can widen it
        jobs = self.tmp / 'home' / '.claude' / 'jobs' / 'j1' / 'tmp'
        for cmd, want in (
                ("ssh build-box 'rm -rf /home/someone/build && touch /home/someone/x'", 0),  # a path over there
                (f'echo x > {jobs}/notes.txt', 0),                         # the harness's own working folder
                (f'agent-kit propose "move {self.project}/x.py"', 0),      # agent-kit writes only its own state
                (f'agy-ask --name a --prompt-file q.md {self.project}', 0),
                (f'codex-task start --task t --new --readonly --cwd {self.project} --prompt-file q.md', 0),
                (f'codex-task start --task t --new --engine gemini --cwd {self.project} --prompt-file q.md', 0),
                (f'codex-task start --task t --new --cwd {self.project} --prompt-file q.md', 2),  # a work run there writes there
                (f'git -C {self.project} commit -m "fix"', 2),
                (f'git -C {self.project} worktree add -q -b topic {lab}/.worktrees/topic main', 0),   # the directory it makes
                (f'git -C {lab} worktree add -b topic {self.project}/wt main', 2),
                (f'cd {self.project} && git worktree remove {lab}/.worktrees/topic', 0),
                (f'git -C {self.project} worktree add -f -B old {lab}/wt2 HEAD~3', 2),   # resets a branch there
                (f'git -C {self.project} worktree add -fB old {lab}/wt3 HEAD~3', 2),
                (f'cd {lab} && git -C {self.project} worktree remove topic', 2),          # a name, not a path
                (f'git -C {lab} commit -m "see https://example.com/{self.project}"', 0),   # a message is text
                (f"cd {lab} && python3 - <<'EOF'\nimport pandas as pd\nx = a/b.W\nprint(x)\nEOF", 0),  # reading code
                (f"cd {lab} && python3 - <<'EOF'\nopen('{self.project}/x.txt', 'w').write('x')\nEOF", 2),
                (f"cd {lab} && PY=/usr/bin/python3; $PY - <<'EOF'\nimport json\nprint(json.load(open('{self.project}/a.json')))\nEOF", 0),
                (f'cat > {lab}/brief.md <<\'EOF\'\nsee {self.project}/a.py and /other/b\nEOF', 0),  # heredoc text is data
                (f'diff <(git show HEAD:a.py) {self.project}/a.py', 0),
                (f'echo $(rm -rf {self.project}/build)', 2),                 # what a substitution runs is checked
                (f'cd {lab} && cmake -G Ninja -DCMAKE_CXX_COMPILER=/usr/bin/c++ {self.project}', 0),  # a build writes here
                (f"sed -i '' 's/a/b/' {self.project}/a.py", 2),
                # a doc rewritten in this window's repository: read from elsewhere, a path from another machine in
                # its text; only the file opened for writing is where it writes
                (f"cd {lab} && python3 -I - <<'EOF'\nsrc=open('{self.project}/design.md').read()\n"
                 f"src=src.replace('draft', 'final') + '''\n| advisers | `/home/someone/research/design/advisers/` |\n'''\n"
                 f"open('docs/design.md','w').write(src)\nEOF", 0),
                (f"cd {lab} && python3 -I - <<'EOF'\nout = '{self.project}/copy.md'\nwith open(out, 'w') as f: f.write('x')\nEOF", 2),
                (f"cd {lab} && python3 - <<'EOF'\nfrom pathlib import Path\np = Path('{self.project}/n.md'); p.write_text('x')\nEOF", 2),
                (f'export X={self.project}/y', 0),
                (f'touch {lab}/ok.txt', 0),
                # a path built from the home directory is where it writes, not the directory it runs in
                (f"cd {self.project} && python3 - <<'EOF'\nfrom pathlib import Path\np = Path.home() / 'n.md'\np.write_text('x')\nEOF", 2),
                (f"cd {self.project} && python3 - <<'EOF'\nimport os\nopen(os.path.expanduser('~/n.md'), 'w').write('x')\nEOF", 2),
                (f"cd {self.project} && python3 - <<'EOF'\nopen('{lab}/n.md', 'w').write('x')\nEOF", 0),
                # a here-document a program reads as data names no path it writes; one a shell runs does
                (f"cd {lab} && some-cli register --json - <<'EOF'\n{{\"scope\": [\"{self.project}/data\"]}}\nEOF", 0),
                (f"cd {lab} && bash <<'EOF'\nrm -rf {self.project}/data\nEOF", 2),
                (f'TMUX_TMPDIR={self.project}/state some-launcher ls', 0),         # its environment, not a target
                (f'python3 {lab}/registry.py register x --scope {self.project}/data', 2),
                (f'python3 {lab}/registry.py register x --scope {self.project}/data > {self.project}/o', 2)):
            _, err, code = self.bash(cmd, 's2', lab)
            self.assertEqual(code, want, (cmd, err))
        for cmd, want in (                                                  # run from a directory outside the scope
                ('shasum -a 256 data/sums.txt', 0), ('sha256sum data/sums.txt 2>/dev/null', 0),
                ('md5 data/sums.txt', 0), ('shasum -a 256 -c sums.txt | head -3', 0),
                (f'shasum -a 256 x.bin > {self.project}/sums.txt', 2),       # written where it is redirected
                (f'OUT={lab}/o; ./simulate --out $OUT/x', 0),              # a variable set on the line is put in
                (f'OUT={lab}/o && ./simulate --out ${{OUT}}/x.bin --log $OUT/run.log', 0),
                (f'export OUT={lab}/o; ./simulate --out $OUT/x', 0),
                (f'OUT={self.project}/o; ./simulate --out $OUT/x', 2),
                (f'A={lab}; OUT=$A/o; cp a.txt $OUT/', 0),
                (f'OUT={lab}/o; OUT=$(mktemp -d); ./simulate --out $OUT/x', 0),   # set again from what cannot be read
                ('./simulate --out $NOT_SET_ANYWHERE/x', 0),               # nothing resolves it: no path to judge
                (f'./simulate --out {self.project}/o/x', 2)):
            _, err, code = self.bash(cmd, 's2', self.project)
            self.assertEqual(code, want, (cmd, err))
        self.policy(arguments_not_written=['registry.py'])                   # a tool whose arguments are not targets
        for cmd, want in ((f'python3 {lab}/registry.py register x --scope {self.project}/data', 0),
                          (f'python3 {lab}/registry.py register x --scope {self.project}/data > {self.project}/o', 2)):
            _, err, code = self.bash(cmd, 's2', lab)
            self.assertEqual(code, want, (cmd, err))
        code, out, _ = self.cli('doctor')
        self.assertIn(f'scope: {lab}; inputs read from: {models}', out)
        self.assertIn('scope: any', out)

    def test_a_revert_is_a_command_that_reverts(self):
        self.start()
        from agentkit import govern
        for cmd in ('git commit -m "a git revert of the old guard is not needed"', 'agent-kit inbox close E-1 memory "git revert was planned"',
                    "echo 'git reset --hard'"):
            self.bash(cmd, post=True)
        self.assertFalse([x for x in govern.open_items() if x['kind'] == 'error' and 'revert' in x['text']])
        self.bash('git revert --no-edit HEAD', post=True)
        self.assertTrue([x for x in govern.open_items() if x['kind'] == 'error'])

    def test_import_names_stay_inside(self):
        self.start()
        src = self.tmp / 'notes'
        src.mkdir()
        (src / 'x.md').write_text('---\nname: ../../evil\ndescription: d\nmetadata:\n  type: fact\n---\n\nbody\n')
        code, out, err = self.cli('import-memory', str(src))
        self.assertEqual(code, 0, err)
        from agentkit import memory
        self.assertFalse((self.home() / 'evil.md').exists())
        self.assertTrue(any(p.name.endswith('evil.md') for p in memory.notes(memory.global_dir())))

    # ------------------------------------------------------------------ second review

    def test_a_second_session_in_the_governance_project_is_a_work_window(self):
        self.start('gov')
        self.prompt('make this window the governance window please', 'gov')
        code, out, err = self.cli('seat', 'governance', '--quote', 'make this window the governance window',
                                  env={'CLAUDE_CODE_SESSION_ID': 'gov'})
        self.assertEqual(code, 0, out + err)
        self.start('other-session')  # same project, another window
        _, err, code = self.write(self.home() / 'norms.md', 'other-session', post=False)
        self.assertEqual(code, 2)
        self.assertIn('AK-governance-files', err)
        _, _, code = self.write(self.home() / 'norms.md', 'gov', post=False)
        self.assertEqual(code, 0)

    def test_redirecting_agent_kit_output_is_still_a_write(self):
        self.start()
        _, err, code = self.bash(f'agent-kit status > {self.home()}/state/paused.json')
        self.assertEqual(code, 2)
        self.govern_here()
        other = self.other()
        self.start('s2', other)
        _, err, code = self.bash(f'agent-kit status > {self.home()}/policy.json', 's2', other)
        self.assertEqual(code, 2)
        _, err, code = self.write(self.home() / 'seats' / 'someone-new' / 'todo.md', 's2', other, post=False)
        self.assertEqual(code, 2)  # another window's folder, created or not

    def test_reading_and_copying_from_protected_places_is_allowed(self):
        self.start()
        self.govern_here()
        other = self.other()
        self.start('s2', other)
        for cmd in ('git config --get core.hooksPath', 'git push --force --dry-run',
                    f'cp {self.home()}/norms.md ./reference.md', 'grep -n "case" app.py'):
            _, err, code = self.bash(cmd, 's2', other)
            self.assertEqual(code, 0, cmd + err)
        self.policy(packs=['research'])
        _, err, code = self.bash('cp data/raw/example.csv data/derived/example.csv', 's2', other)
        self.assertEqual(code, 0, err)

    def test_a_broken_entry_does_not_take_its_neighbours_down(self):
        self.start()
        self.rule_file('hello-reminder', 'Say hello.', when={'event': 'shell', 'pattern': 'hello-world'}, action='block',
                       fields={'reversible': 'yes', 'evidence': 'x', 'detect': 'x'}, examples={'block': ['echo hello-world']})
        self.rule_file('bad-when', 'broken', when='not a map', action='block')
        _, err, code = self.bash('echo hello-world')
        self.assertEqual(code, 2)
        self.assertIn('Say hello', err)

    def test_a_rule_that_fails_its_examples_runs_as_a_trial(self):
        self.start()
        p = self.rule_file('wrong-examples', 'Never run deploy.', when={'event': 'shell', 'pattern': 'deploy-now'}, action='block',
                           fields={'reversible': 'no', 'evidence': 'x', 'detect': 'x'}, examples={'block': ['something else']})
        _, err, code = self.write(p)
        self.assertIn('wrong-examples', err)
        _, _, code = self.bash('deploy-now')
        self.assertEqual(code, 0)  # its own examples fail: recorded as a trial, blocks nothing

    def test_quotes_come_from_this_session_and_never_negate(self):
        self.start('a')
        self.start('b')
        self.prompt('please pause it for this project', 'a')
        code, out, _ = self.cli('off', '--quote', 'please pause it', env={'CLAUDE_CODE_SESSION_ID': 'b'})
        self.assertEqual(code, 1)  # the same project, another window: not its user's words
        self.prompt('do not pause it, keep the rules on', 'b')
        code, out, _ = self.cli('off', '--quote', 'do not pause it', env={'CLAUDE_CODE_SESSION_ID': 'b'})
        self.assertEqual(code, 1)
        self.prompt('ok', 'a')  # a later message does not erase the earlier one
        code, out, _ = self.cli('off', '--quote', 'please pause it', env={'CLAUDE_CODE_SESSION_ID': 'a'})
        self.assertEqual(code, 0, out)

    def test_a_policy_that_does_not_parse_is_not_committed_and_the_last_one_holds(self):
        self.start()
        self.govern_here()
        from agentkit import config, store
        p = store.path('policy.json')
        p.write_text(json.dumps({'packs': [], 'strict': True}))
        store.commit('policy', 'test', [p])
        p.write_text('{"packs": [], "strict": true,')
        _, err, code = self.write(p)
        self.assertEqual(code, 2)
        self.assertIn('"strict": true', store.git('show', 'HEAD:policy.json').stdout)
        config._cache.clear()
        self.assertTrue(config.policy().get('strict'))  # the last version that parsed stays in force

    def test_non_object_policy_falls_back_and_reports_to_hook_and_doctor(self):
        from agentkit import config, store
        self.start()
        self.govern_here()
        policy = store.path('policy.json')
        store.write_json(policy, {'strict': True})
        store.commit('policy', 'test', [policy])
        for value in ([], None, 'wrong shape'):
            with self.subTest(value=value):
                store.write_json(policy, value)
                config._cache.clear()
                _, err, code = self.write(policy)
                self.assertEqual(code, 2, err)
                self.assertIn('expected a JSON object', err)
                self.assertTrue(config.policy()['strict'])
        out, _, code = self.start('new-session')
        self.assertEqual(code, 0)
        self.assertIn('Falling back to the last committed object', out)
        code, out, err = self.cli('doctor')
        self.assertEqual(code, 0, err + out)
        self.assertIn('expected a JSON object', out)
        self.assertEqual(json.loads(store.git('show', 'HEAD:policy.json').stdout), {'strict': True})

    def test_notices_beyond_the_budget_wait_for_the_next_time(self):
        self.start()
        from agentkit import govern
        self.policy(budgets={'session_total': 100})
        govern.tell(self.me(), 'NOTICE-MARKER important')
        out, _, _ = self.start('s2')
        if 'NOTICE-MARKER' not in out:
            self.assertTrue(govern.deliver(self.me()))  # not given, so still waiting

    def test_one_inbox_item_per_window_for_the_same_kind_of_mistake(self):
        self.policy(inbox_error_sources=['rework'])
        self.start()
        from agentkit import govern
        govern.record_error('rework', 'dir:/a', '', key='rework:main.py')
        govern.record_error('rework', 'dir:/b', '', key='rework:main.py')
        self.assertEqual(len([x for x in govern.open_items() if x['kind'] == 'error']), 2)

    def test_listing_is_not_landing(self):
        self.start()
        self.govern_here()
        self.prompt('from now on always run the tests before committing')
        self.bash('agent-kit memory list', post=True)
        self.bash('agent-kit todo list', post=True)
        _, _, code = self.stop('ok')
        self.assertEqual(code, 2)

    def test_project_norms_each_harness_does_not_load_itself(self):
        (self.project / 'CLAUDE.md').write_text('# project\n- PROJECT-MARKER\n')
        out, _, _ = self.run_hook('codex', dict(self.claude('SessionStart', 'cx'), source='startup'))
        self.assertIn('PROJECT-MARKER', out)
        out, _, _ = self.start('cl')
        self.assertNotIn('PROJECT-MARKER', out)  # Claude loads CLAUDE.md itself

    # ------------------------------------------------------------------ parsers

    def test_path_wildcards_treat_bad_ranges_safely(self):
        from agentkit import config, norms, rules, seats, shell
        folder = self.project.resolve() / '[t-k]'
        folder.mkdir()
        item = folder / 'report-1.md'
        item.write_text('a-session')
        bad = str(folder / 'report-[0-9].md')
        good = str(folder.parent / '*' / 'report-[0-9].md')
        self.policy(norms_fixed=[bad], durable_paths_extra=[bad], ephemeral_paths=[str(folder)],
                    seat_session_files=bad)
        self.assertTrue(config.extra_match(item, 'durable_paths_extra'))
        self.assertTrue(norms.fixed(item))
        self.assertTrue(rules.path_matches(str(item), bad))
        self.assertFalse(rules.path_matches(str(item).replace('[t-k]', 't'), bad))
        self.assertTrue(seats.matches('name:[t-k]-1', ['[t-k]-[0-9]']))
        self.assertTrue(seats.ephemeral({'cwd': str(folder)}))
        self.assertEqual(seats.seat_name('a-session'), item.stem)
        self.assertEqual(list(shell.glob_paths(bad)), [])
        self.assertEqual(list(shell.glob_paths(good)), [str(item)])
        with mock.patch.dict(os.environ):
            os.environ.pop('AGENT_KIT_TEST_UNSET_PATH', None)
            unresolved = str(folder.parent / '${AGENT_KIT_TEST_UNSET_PATH}' / 'report-1.md')
            self.assertFalse(rules.shell_path_matches(good, unresolved))

    def test_shell_globs_expand_only_unquoted_metacharacters(self):
        from agentkit import rules, shell
        root = self.project.resolve()
        for dir_name in ('[data]', 'd'):
            folder = root / dir_name
            folder.mkdir()
            for name in ('a.csv', '-.csv', 'z.csv', 'b.csv', 'x*.csv', 'xy.csv'):
                (folder / name).touch()
        for arg, paths in (
                ("'[data]/*.csv'", []),
                (r'\[data\]/\*.csv', []),
                ('"[data]/"*".csv"', ['a.csv', '-.csv', 'z.csv', 'b.csv', 'x*.csv', 'xy.csv']),
                ("'[data]/x*'.c?v", ['x*.csv']),
                ("""'[data]/'[a"-"z].csv""", ['a.csv', '-.csv', 'z.csv']),
                ('"[data]/?"*.csv', [])):
            with self.subTest(arg=arg):
                cmd, here = shell.walk('cat ' + arg, str(root))[0]
                named, = shell.read_paths(cmd, here)
                self.assertEqual(set(shell.glob_paths(named)), {str(root / '[data]' / path) for path in paths})
                future = str(root / '[data]' / 'future.csv')
                self.assertEqual(rules.shell_path_matches(named, future), arg == '"[data]/"*".csv"')
        self.start()
        prefix = str(self.home() / 'governance' / 'blocks')
        self.assertEqual(self.bash('cat ' + shlex.quote(prefix + '*'))[2], 0)
        _, err, code = self.bash('cat ' + shlex.quote(prefix + '*') + ' ' + shlex.quote(prefix) + '*')
        self.assertEqual(code, 2, err)
        self.assertIn('AK-governance-files', err)

    def test_shell_comparisons_and_process_substitution_keep_real_redirections(self):
        from agentkit import shell
        cwd = str(self.project.resolve())
        target = self.project / 'output.txt'
        cmd_path = shlex.quote(str(target))

        def writes(command):
            return [p for c, here in shell.walk(command, cwd) for p in shell.redirect_targets(c, here)]

        for command in ("[[ 'x' > '/outside/file' && 'y' < 'z' ]]", '(( x > y && y < z ))',
                        'if [[ x > y ]]; then true; fi', 'for ((i=0; i < 1; i++)); do true; done',
                        'printf x > >(cat)'):
            self.assertEqual(writes(command), [], command)
        for command in (f'[[ x > y ]] > {cmd_path}', f'(( x < y )) > {cmd_path}',
                        f'echo [[ > {cmd_path}', f'printf x > >(cat > {cmd_path})',
                        f'[[ "$(printf x > {cmd_path})" > y ]]'):
            self.assertEqual(writes(command), [str(target.resolve())], command)

    def test_substitution_directories_and_seat_scope(self):
        from agentkit import seats, shell
        work, outside = self.project.resolve(), self.other('outside').resolve()
        temp = Path('/tmp').resolve()
        self.policy(governance_seat='control', scope_temp=[])
        seats.admit('name:work', scope_=[str(work)])
        self.start(cwd=outside, seat_env='work')
        write = """python3 -c 'open("a","w")'"""
        sub = f'$({write})'
        cd = f'cd {shlex.quote(str(work))}'
        hosts = (
            f'X={sub}', f'export X={sub}', f'X=`{write}`', f'echo {sub}', f'echo hi > {sub}', sub,
            f'echo $(( {sub} ))', f'(( {sub} ))', f'[[ -n {sub} ]]', f'cat <({write})', f'echo hi > >({write})',
            f'echo $(echo {sub})', f'bash -c "echo {sub}"', 'bash -c ' + shlex.quote(f'X={sub}'),
            f'echo $(bash -c {shlex.quote(write)})',
            f'echo $(cd /tmp && pwd) && {write}', f'echo $(cd /tmp && pwd) {sub}',
        )
        uncertain = (
            f'{cd} || X={sub}', f'{cd} | X={sub}', f'{cd} & X={sub}',
            f'if true; then {cd}; fi; X={sub}', f'while true; do {cd}; done; X={sub}',
            f'for x in a; do {cd}; done; X={sub}', f'case x in x) {cd};; esac; X={sub}',
            f'cd "$UNRESOLVED_DIR" && X={sub}', f'{cd} || echo $(bash -c {shlex.quote(write)})',
        )
        cases = [(f'{cd} && {host}', outside, work, True) for host in hosts]
        cases += [
            (f'cd {shlex.quote(str(outside))} && X={sub}', work, outside, True),
            (f'X={sub} && {cd}', outside, outside, True),
            (f'bash -c {shlex.quote("X=" + sub)} && {cd}', outside, outside, True),
            (f'{cd} && echo $(cd /tmp && {write}) && pwd', outside, temp, True),
            (f'{cd} && echo $(cd /tmp && echo {sub})', outside, temp, True),
            (f'{cd} && X={sub} && cd /tmp', outside, work, True),
            (f'cd "$UNRESOLVED_DIR" && X={sub}', work, None, False),
        ]
        cases += [(cmd, outside, None, False) for cmd in uncertain]
        for contextual in (False, True):
            self.policy(delete_extra=[str(self.other('shared'))] if contextual else [])
            for cmd, cwd, expected, known in cases:
                with self.subTest(contextual=contextual, command=cmd, cwd=cwd):
                    walked = shell.walk(cmd, str(cwd), contextual=contextual)
                    writers = [(here, c.cwd_known) for c, here in walked if c.name == 'python3']
                    self.assertEqual([flag for _, flag in writers], [known])
                    if known:
                        self.assertEqual(writers[0][0], str(expected))
                    _, err, code = self.bash(cmd, cwd=cwd)
                    self.assertEqual(code, 0 if expected == work else 2, err)
                    if expected != work:
                        self.assertIn('AK-seat-scope', err)
                        if known:
                            self.assertIn(str(expected), err)
            for target, want in (('file.txt', 2), (work / 'file.txt', 0), (outside / 'file.txt', 2)):
                cmd = f'{cd} || echo $(touch {shlex.quote(str(target))})'
                with self.subTest(contextual=contextual, command=cmd):
                    _, err, code = self.bash(cmd, cwd=outside)
                    self.assertEqual(code, want, err)
                    if want:
                        self.assertIn('AK-seat-scope', err)
            _, err, code = self.bash(f'ssh host {shlex.quote("echo " + sub)}', cwd=outside)
            self.assertEqual(code, 0, err)
            _, err, code = self.bash(f'ssh host "echo {sub}"', cwd=outside)
            self.assertEqual(code, 2, err)
            self.assertIn('AK-seat-scope', err)

    def test_substitution_tokens_and_sibling_frames(self):
        from agentkit import shell
        tokens, bodies, heredocs = shell._lex('echo $(one)`two` > $(three); [[ $(four) ]]')
        self.assertEqual([t.substitutions for t in tokens if t.substitutions],
                         [('one', 'two'), ('three',), ('four',)])
        self.assertEqual(bodies, ['one', 'two', 'three', 'four'])
        self.assertEqual(heredocs, {})
        cwd, temp = str(self.project.resolve()), str(Path('/tmp').resolve())
        for contextual in (False, True):
            cmd = 'echo $(pwd); cd /tmp && echo $(cd / && echo $(pwd))$(pwd) && pwd'
            walked = shell.walk(cmd, cwd, contextual=contextual)
            dirs = [(here, c.cwd_known) for c, here in walked if c.name == 'pwd']
            self.assertEqual(dirs, [(temp, True), (cwd, True), ('/', True), (temp, True)])
        # Adding a substitution cannot make a pipeline's cd affect the outer shell.
        for contextual in (False, True):
            for cmd in ('cd /tmp | echo $(pwd); pwd', 'true | cd /tmp; echo $(pwd); pwd',
                        'cd /tmp |& echo $(pwd); pwd', 'cd /tmp & echo $(pwd); pwd'):
                walked = shell.walk(cmd, cwd, contextual=contextual)
                self.assertEqual([(here, c.cwd_known) for c, here in walked if c.name == 'pwd'],
                                 [(cwd, False), (cwd, False)], cmd)
        # A host's command prefix is applied only after its arguments expand.
        pwd = shell.commands('X=outer echo $(pwd)')[-1]
        self.assertEqual(shell.command_assignments(pwd), {})

    def test_substitution_inherits_entry_variables_and_remote_context(self):
        from agentkit import shell
        for contextual in (False, True):
            with self.subTest(contextual=contextual):
                command = ('X=before; X=$(echo "$X"); X=after; '
                           'env bash -c "echo $(echo $X)" $(X=inner; echo $X) $(echo $X)')
                walked = shell.walk(command, str(self.project), contextual=contextual)
                echoes = [(c.argv[1], c.cwd_known) for c, _ in walked if c.name == 'echo' and not c.opaque]
                self.assertEqual(echoes, [('before', True), ('after', True), ('inner', True), ('after', True)])
                remote = shell.walk("ssh host 'echo $(pwd)'", str(self.project), contextual=contextual)
                self.assertEqual([(c.remote, c.cwd_known) for c, _ in remote if c.name == 'pwd'], [('host', False)])

    def substitution_scope_modes(self):
        from agentkit import seats
        self.policy(governance_seat='control', scope_temp=[])
        seats.admit('name:work', scope_=[str(self.project)])
        self.start(seat_env='work')
        for contextual in (False, True):
            self.policy(delete_extra=[str(self.other('shared'))] if contextual else [])
            yield contextual

    def check_substitution_scope(self, command, cwd, allowed):
        _, err, code = self.bash(command, cwd=cwd)
        self.assertEqual(code, 0 if allowed else 2, err)
        if not allowed:
            self.assertIn('AK-seat-scope', err)

    def test_substitution_forward_directory_flow(self):
        from agentkit import shell
        work, outside = self.project.resolve(), self.other('outside').resolve()
        cd, write = f'cd {shlex.quote(str(work))}', 'X=$(touch marker)'
        uncertain = (
            f'test -f opt-in && {cd}; {write}', f'test -f opt-in && {cd}\n{write}',
            f'test -f opt-in && {cd} && echo ok; {write}', f'test -f opt-in && {cd} && (true); {write}',
            f'test -f opt-in && {cd}; ({write})', f'false || {cd} && {write}',
            f'{cd} || {write}', f'{cd} | {write}', f'true | {cd} && {write}', f'{cd} & {write}',
            f'if true; then {cd}; fi; {write}', f'if true; then {write}; {cd}; fi',
            f'{cd} && if true; then {write}; else {cd}; fi', f'cd $(pwd) && {write}',
        )
        known = (
            f'test -f opt-in && {cd} && {write}', f'{cd} && {write}; echo ok | cat',
            f'{cd} && {write}; other_command || true', f'{cd} && {write}; if true; then :; fi',
            f'{cd} && {write}; if true; then cd /tmp; fi', f'{cd} && {write}; cd /tmp | cat',
            f'{cd} && (test -f opt-in && cd /tmp); {write}', f'if true; then :; fi; {cd} && {write}',
            f'{cd} && PWD=/tmp {write}', f'{cd} && cd $(touch marker)',
        )
        for contextual in self.substitution_scope_modes():
            for cwd in (outside, work):
                for cmd in uncertain + known:
                    with self.subTest(contextual=contextual, command=cmd, cwd=cwd):
                        walked = shell.walk(cmd, str(cwd), contextual=contextual)
                        writers = [(here, c.cwd_known) for c, here in walked if c.name == 'touch']
                        self.assertEqual([flag for _, flag in writers], [cmd in known])
                        if cmd in known:
                            self.assertEqual(writers[0][0], str(work))
                        self.check_substitution_scope(cmd, cwd, cmd in known)

    def test_substitution_assignment_order(self):
        from agentkit import builtin, shell
        work, outside = self.project.resolve(), self.other('outside dir').resolve()
        old, new = shlex.quote(str(work)), shlex.quote(str(outside))
        sub = '$(touch "$D/a")'
        for contextual in self.substitution_scope_modes():
            for cmd, directory in (
                    (f'D={old}\nD={new} X={sub}', outside),
                    (f'D={old}; E={new} D="$E" X={sub}', outside),
                    (f'D={new}; D={old} X={sub}', work),
                    (f'D={old}; D={new} echo {sub}', work),
                    (f'D={old}; export D={new} X={sub}', work),
                    (f'D={new}; D={old} echo {sub}', outside),
                    (f'D={new}; export D={old} X={sub}', outside)):
                with self.subTest(contextual=contextual, command=cmd):
                    walked = shell.walk(cmd, str(work), contextual=contextual)
                    self.assertEqual([c.argv[1] for c, _ in walked if c.name == 'touch'], [str(directory / 'a')])
                    guarded = [str(outside / 'a')]
                    self.assertEqual(builtin.shell_touches(cmd, guarded, str(work)), guarded if directory == outside else [])
                    self.check_substitution_scope(cmd, work, directory == work)
            cmd = f'D={old}; A=$(echo "$D") D={new} B=$(echo "$D") D=$(echo "$D") C=$(echo "$D")'
            walked = shell.walk(cmd, str(work), contextual=contextual)
            self.assertEqual([c.argv[1] for c, _ in walked if c.name == 'echo'],
                             [str(work), str(outside), str(outside), '$D'])

    def test_substitution_conditional_and_pipeline_assignments(self):
        from agentkit import builtin, shell
        work, outside = self.project.resolve(), self.other('outside').resolve()
        inside, old = shlex.quote(str(work)), shlex.quote(str(outside))
        target, wrong = str(outside / 'a'), str(work / 'a')
        for contextual in self.substitution_scope_modes():
            for statement in (
                    f'if false; then D={inside}; fi', f'if true; then :; elif true; then D={inside}; fi',
                    f'if true; then :; else export D={inside}; fi', f'while false; do D={inside}; done',
                    f'until true; do D={inside}; done', f'for i in a; do D={inside}; done',
                    f'case x in y) D={inside};; esac', f'false && D={inside}', f'true || D={inside}',
                    f'false && {{ :; D={inside}; }}', f'echo hi | {{ :; D={inside}; }}',
                    f'{{ :; D={inside}; }} | cat', f'(echo hi) | D={inside}', f'echo hi | D={inside}',
                    f'echo hi |& export D={inside}', f'D={inside} | cat'):
                cmd = f'D={old}; {statement}; X=$(touch "$D/a")'
                with self.subTest(contextual=contextual, command=cmd):
                    walked = shell.walk(cmd, str(outside), contextual=contextual)
                    writer, = [c for c, _ in walked if c.name == 'touch']
                    self.assertIn(writer.argv[1], (target, '$D/a'))
                    hits = builtin.shell_touches(cmd, [target, wrong], str(outside))
                    self.assertNotIn(wrong, hits)
                    if '|' in statement and '||' not in statement and '{' not in statement:
                        self.assertEqual(hits, [target])
                    self.check_substitution_scope(cmd, outside, False)
            for prefix in (f'D={inside};', f'D={old}; false && D={old}; D={inside};'):
                self.check_substitution_scope(prefix + ' X=$(touch "$D/a")', outside, True)
            # Neither possible binding can be assumed, even in a writable cwd.
            self.check_substitution_scope(f'D={inside}; true && D={old}; X=$(touch "$D/a")', work, False)
            self.check_substitution_scope(f'D={inside}; for D in {old}; do :; done; X=$(touch "$D/a")', work, False)
            for mode, allowed in (('r', True), ('w', False)):
                cmd = f"""cd {inside} && PY=python3; $PY -c 'open("{target}", "{mode}")'"""
                self.check_substitution_scope(cmd, work, allowed)

    def test_substitution_background_lists(self):
        from agentkit import builtin, shell
        work, outside = self.project.resolve(), self.other('outside').resolve()
        inside, old = shlex.quote(str(work)), shlex.quote(str(outside))
        guarded = [str(outside / 'marker')]
        for contextual in self.substitution_scope_modes():
            for background in (f'cd {inside} && echo ok', f'cd {inside} && (echo ok)',
                               f'cd {inside} && (echo ok) > report', f'cd {inside} && (echo ok) 2> report',
                               f'cd {inside} && echo ok | cat', f'cd {inside} || echo failed',
                               f'cd {inside} &&\necho ok', f'cd {inside} && echo $(pwd)'):
                cmd = f'{background} & X=$(touch marker)'
                with self.subTest(contextual=contextual, command=cmd):
                    walked = shell.walk(cmd, str(outside), contextual=contextual)
                    self.assertEqual([here for c, here in walked if c.name == 'touch' or
                                      (c.original and c.original[0].startswith('X='))], [str(outside)] * 2)
                    self.assertEqual(builtin.shell_touches(cmd, guarded, str(outside)), guarded)
                    self.check_substitution_scope(cmd, outside, False)
            for background in (f'D={inside}', f'D={inside} && echo ok', f'D={inside} && (echo ok)',
                               f'if true; then D={inside}; fi'):
                cmd = f'D={old}; {background} & X=$(touch "$D/marker")'
                with self.subTest(contextual=contextual, command=cmd):
                    self.assertEqual(builtin.shell_touches(cmd, guarded, str(work)), guarded)
                    self.check_substitution_scope(cmd, work, False)
            cmd = f'cd {inside} && (touch child) & X=$(touch marker)'
            walked = shell.walk(cmd, str(outside), contextual=contextual)
            self.assertEqual([(c.argv[1], here) for c, here in walked if c.name == 'touch'],
                             [('child', str(work)), ('marker', str(outside))])

    def test_substitution_python_imports_and_script_arguments(self):
        from agentkit import shell
        work = self.project.resolve()
        log = work / 'log.txt'
        read = 'import sys; print(open(sys.argv[1]).read())'
        write = 'import sys; open(sys.argv[1], "w").write("x")'
        for contextual in self.substitution_scope_modes():
            for source, expected in (
                    ('from subprocess import run; run(["touch","marker"])', None),
                    ('import subprocess as sp; sp.call(["touch","marker"])', None),
                    ('from os import system as run; run("touch marker")', None),
                    ('from os import popen; popen("touch marker")', None),
                    ('import os as o; o.execvp("tool", ["tool"])', None),
                    ('from os import spawnv; spawnv(0, "tool", ["tool"])', None),
                    ('from builtins import eval as evaluate; evaluate("call()")', None),
                    ('exec("call()")', None), ('__import__("tool")', None),
                    ('from importlib import import_module as load; load("tool")', None),
                    ('from os import remove; remove("marker")', None),
                    ('from shutil import copy as cp; cp("a", "marker")', None),
                    ('from pathlib import Path as P; P("marker").touch()', None),
                    (f'from pathlib import Path as P; P("{log}").write_text("ok")', [str(log)]),
                    (f'from os import system, remove; remove("{log}")', [str(log)]),
                    (f'import shutil as s; s.copy("a", "{log}")', [str(log)]),
                    (f'from shutil import copy as cp; cp("a", "{log}")', [str(log)])):
                cmd = f'cd /missing || X=$(python3 -c {shlex.quote(source)})'
                with self.subTest(contextual=contextual, command=cmd):
                    self.assertEqual(shell.python_absolute_targets(source), expected)
                    self.check_substitution_scope(cmd, work, expected is not None)
            for source, arg in ((read, './input.txt'), (write, './out.txt')):
                for flag in ('-c ', '-c', '-uc '):
                    cmd = f'cd /missing || X=$(python3 {flag}{shlex.quote(source)} {arg})'
                    with self.subTest(contextual=contextual, command=cmd):
                        walked = shell.walk(cmd, str(work), contextual=contextual)
                        python, = [c for c, _ in walked if c.name == 'python3']
                        self.assertEqual(shell.python_code(python), source)
                        self.check_substitution_scope(cmd, work, source == read)

    def test_substitution_unknown_write_targets_and_literal_scripts(self):
        from agentkit import shell
        work = self.project.resolve()
        log = work / 'log.txt'
        for contextual in self.substitution_scope_modes():
            for script, allowed in (
                    ('echo $(cat ./input.txt)', True), ('echo $(pwd)', True),
                    ('printf "%s" $(pwd)', True), ('cat $(echo ./input.txt)', True),
                    ('echo $(touch marker)', False), ('echo $(pwd) > ./out.txt', False),
                    (f'echo $(pwd) > "{log}"', True), ('echo hi > "./report-$(date +%s).log"', False),
                    ('touch "./report-$(date +%s).log"', False), ('echo hi > "out-$(date +%s)"', False),
                    (f'touch "{work}/report-$(date +%s).log"', False), (f'touch "{log}"', True),
                    (f"""python3 -c 'open("{log}","w"); open("marker","w")'""", False),
                    (f"""python3 -c 'open("{log}","w"); open(target,"w")'""", False),
                    (f"""python3 -c 'open("{log}","w"); open(path(),"w")'""", False),
                    (f"""python3 -c 'open("{log}","w"); Path("{log}").rename("marker")'""", False),
                    (f"""python3 -c 'open("{log}","w",encoding="utf8").write("ok")'""", True),
                    (f"""python3 -c 'with open("{log}","w") as f: f.write("ok")'""", True),
                    (f"""python3 -c 'open("{work.parent}/outside","w")'""", False),
                    (f"""python3 -c 'open("{log}","w"); open("{work}/a","w")'""", True),
                    ("""python3 -c 'print("ok")'""", True),
                    ("bash -c 'cat ./input.txt'", True), ('eval "cat ./input.txt"', True),
                    ("bash -c 'touch ./out.txt'", False), ('eval "touch ./out.txt"', False),
                    ("bash -c 'cat ./input.txt' > ./out.txt", False)):
                cmd = f'cd {work}/missing || X=$({script})'
                with self.subTest(contextual=contextual, command=cmd):
                    walked = shell.walk(cmd, str(work), contextual=contextual)
                    self.assertFalse(walked[2][0].cwd_known)
                    self.check_substitution_scope(cmd, work, allowed)

    def test_substitution_deep_shell_commands_checked_once(self):
        from agentkit import builtin, shell
        outside = self.other('outside').resolve()
        script = """bash -c 'echo $(bash -c "touch marker")'"""
        for contextual in self.substitution_scope_modes():
            for extra in range(3):
                cmd = 'X=$(' + 'echo $(' * extra + script + ')' * (extra + 1)
                push = cmd.replace('touch marker', 'git push')
                with self.subTest(contextual=contextual, command=cmd):
                    self.assertTrue(shell.pushes(push))
                    pushed = shell.walk(push, str(outside), contextual=contextual)
                    self.assertEqual(sum(shell.is_push(c) for c, _ in pushed), 1)
                    walked = shell.walk(cmd, str(outside), contextual=contextual)
                    self.assertEqual([here for c, here in walked if c.name == 'touch'], [str(outside)])
                    guarded = [str(outside / 'marker')]
                    self.assertEqual(builtin.shell_touches(cmd, guarded, str(outside)), guarded)
                    self.check_substitution_scope(cmd, outside, False)
                    self.check_substitution_scope(cmd, self.project, True)
            for tail in ('echo $(touch marker)', 'bash -c "touch marker"', 'eval "touch marker"'):
                cmd = 'X=$(' + 'echo $(' * 5 + tail + ')' * 6
                with self.subTest(contextual=contextual, command=cmd):
                    host = shell.walk(cmd, str(self.project), contextual=contextual)[-1][0]
                    self.assertTrue(host.opaque and host.incomplete)
                    self.assertFalse(host.parsed_script)
                    self.check_substitution_scope(cmd, self.project, False)
                    self.check_substitution_scope('cd /missing || ' + cmd, self.project, False)

    def test_scope_uses_shell_words_and_real_redirections(self):
        from agentkit import seats
        self.start()
        self.govern_here()
        work, shared = self.other('Work Data'), self.other('Shared Data')
        seats.admit(f'dir:{work.resolve()}', 'work', [], scope_=[str(work)])
        self.policy(scope_temp=['~/scratch/'])
        self.start('work-session', work)
        db, keychain = shared / 'records.db', shared / 'keys.keychain'
        sql = f'sqlite3 -readonly "{db}" "select 1 > 0"'
        import_key = f'security import "{work}/certificate.pem" -T "{shared}/sign"'
        py = "python3 - <<'END'\nprint(a > b)\nEND"
        for command in (sql, f'{sql} > "{work}/report.txt"', f'{import_key} -k "{work}/keys.keychain"', py,
                        "grep 'a > b' sample.txt", "grep '>' /outside/sample.txt",
                        'echo "x > y"', 'echo ">" /outside/sample.txt', r'echo \> /outside/sample.txt',
                        f'echo "<<END"\n./tool --output "{work}/report.txt"'):
            with self.subTest(command=command):
                _, err, code = self.bash(command, 'work-session', work)
                self.assertEqual(code, 0, err)
        for command, target in (
                (f'{import_key} -k "{keychain}"', keychain),
                (f'sqlite3 "{db}" "create table items (id integer)"', db),
                (f'{sql} > "{shared}/report.txt"', shared / 'report.txt'),
                (f'echo ">" > "{shared}/report.txt"', shared / 'report.txt'),
                (f'echo "<<END"\nprintf x > "{shared}/report.txt"', shared / 'report.txt'),
                (f'./tool --output "{shared}/report.txt"', shared / 'report.txt'),
                (f"python3 - <<'END'\nprint(a > b)\nopen('{shared}/report.txt', 'w')\nEND", shared / 'report.txt'),
                (f"sh <<-'END'\n\tprintf x > '{shared}/report.txt'\n\tEND", shared / 'report.txt')):
            with self.subTest(command=command):
                _, err, code = self.bash(command, 'work-session', work)
                self.assertEqual(code, 2, err)
                self.assertIn('AK-seat-scope', err)
                self.assertIn(str(target.resolve()), err)

    def test_scope_checks_sqlite_dot_commands_and_security_writes_into_read_scope(self):
        from agentkit import seats
        self.start()
        self.govern_here()
        work, shared = self.other('workspace'), self.other('Shared Data')
        seats.admit(f'dir:{work.resolve()}', 'work', [], scope_=[str(work)], read_scope_=[str(shared)])
        self.policy(scope_temp=['~/scratch/'])
        self.start('work-session', work)
        db = shlex.quote(str(shared / 'records.db'))
        keychain = shlex.quote(str(shared / 'keys.keychain'))
        target = shared / 'report result.txt'
        export = f'security -q export -k {keychain}'
        import_key = f'security -v import fixture.pem -T {shlex.quote(str(shared / "sign"))}'
        commands = [
            f'sqlite3 -readonly {db} ' + shlex.quote(f"{dot} '{target}'")
            for dot in ('.output', '.once', '.backup main', '.save', '.clone', '.log', '.trace')
        ]
        commands.extend((
            f'sqlite3 -readonly -cmd {shlex.quote(f".output {str(target)!r}")} {db} .dump',
            f'sqlite3 -readonly {db} .dump > {shlex.quote(str(target))}',
            f'sqlite3 -readonly {db} <<< {shlex.quote(f".once {str(target)!r}")}',
            f'sqlite3 -readonly {db} <<\'SQL\'\n.output {str(target)!r}\n.dump\nSQL',
            f'printf "%s\\n" {shlex.quote(f".out {str(target)!r}")} .dump | sqlite3 -readonly {db}',
            f'{export} -o {shlex.quote(str(target))}',
            f'{export} -wo{shlex.quote(str(target))}',
            f'security exp -o {shlex.quote(str(target))}',
            f'sqlite3 -readonly {db} ' + shlex.quote(f"select writefile('{target}', 'data')"),
        ))
        for command in commands:
            with self.subTest(command=command):
                _, err, code = self.bash(command, 'work-session', work)
                self.assertEqual(code, 2, err)
                self.assertIn('AK-seat-scope', err)
                self.assertIn(str(target.resolve()), err)
        _, err, code = self.bash(f'{import_key} -k {keychain}', 'work-session', work)
        self.assertEqual(code, 2, err)
        self.assertIn(str((shared / 'keys.keychain').resolve()), err)
        _, err, code = self.bash(f'security create-keypair -k {keychain}', 'work-session', work)
        self.assertEqual(code, 2, err)
        self.assertIn(str((shared / 'keys.keychain').resolve()), err)
        for command in (export, f'{import_key} -k {work}/keys.keychain',
                        f'sqlite3 -readonly {db} "select 1"'):
            with self.subTest(command=command):
                _, err, code = self.bash(command, 'work-session', work)
                self.assertEqual(code, 0, err)

    def test_stdin_scripts_and_file_descriptor_redirections(self):
        from agentkit import shell
        db = shlex.quote(str(self.project / 'sample.db'))
        query = f'sqlite3 -readonly {db} "select 1"'
        self.assertTrue(shell.read_only(query))
        for command in (f'sqlite3 -readonly {db}', f'sqlite3 -readonly -cmd "select 1" {db}',
                        f'{query} < statements.sql', f'cat statements.sql | {query}',
                        f"cat statements.sql | sh -c '{query}'", f'{query} <<< "select 1"',
                        f'sqlite3 -readonly {db} "select 1; delete from items"'):
            with self.subTest(command=command):
                self.assertFalse(shell.read_only(command))
        target = self.project / 'output file.txt'
        for command in ("python3 - 0<<< " + shlex.quote(f"open('{target}', 'w')"),
                        "sh -s <<< " + shlex.quote(f"printf x > '{target}'")):
            with self.subTest(command=command):
                paths = [p for c, here in shell.walk(command, str(self.project)) for p in shell.touched(c, here)[0]]
                self.assertIn(str(target.resolve()), paths)
        for command in ('echo ok 2>&-', 'echo ok 3>&2-', 'echo ok 2>&1'):
            self.assertTrue(shell.read_only(command))
            self.assertEqual(shell.touched(shell.commands(command)[0], str(self.project)), ([], []))
        target_redirection = f'echo ok >& {shlex.quote(str(target))}'
        self.assertFalse(shell.read_only(target_redirection))
        self.assertEqual(shell.redirect_targets(shell.commands(target_redirection)[0]), [str(target.resolve())])
        for command, targets in (
                ('security import data.pem -P -T /outside/input.pem', ['/outside/input.pem']),
                ('security export -T /outside/item', ['/outside/item']),
                ('security import data.pem -- -T /outside/item', ['/outside/item']),
                ('security add-i -T /outside/signer', []),
                ('security cms -T /outside/item', ['/outside/item'])):
            self.assertEqual(shell.touched(shell.commands(command)[0])[1], targets)

    def test_read_only(self):
        from agentkit.rules import read_only
        self.assertTrue(read_only('ls -la && git -C x log --oneline | head -5'))
        self.assertFalse(read_only('echo x > f'))
        self.assertFalse(read_only('ls $(touch a)'))
        self.assertFalse(read_only('sed -i s/a/b/ f'))
        self.assertFalse(read_only("sed -n 'w out' f"))
        self.assertTrue(read_only("sed -n '1,80p' f"))
        self.assertFalse(read_only('env rm -rf x'))
        self.assertFalse(read_only('env -S "touch /tmp/x"'))
        self.assertFalse(read_only('env --split-string="rm -f x"'))
        self.assertFalse(read_only("env -S'touch x'"))
        self.assertTrue(read_only('env -S "ls -la"'))
        self.assertFalse(read_only('command rm x'))
        self.assertTrue(read_only('command -v git'))
        self.assertFalse(read_only('git -c alias.x=!rm x'))
        self.assertFalse(read_only('git branch -D old'))
        self.assertFalse(read_only('rg --pre cat x'))
        self.assertTrue(read_only('agent-kit inbox list'))
        self.assertFalse(read_only('agent-kit inbox close I-0001'))
        from agentkit import journal, shell
        # only the command that takes a substitution's output is opaque, not every command on the line
        cmds = {tuple(c.argv): c.opaque for c, _ in shell.walk('readlink -f $(which x); ls /a/b; cp $(ls /c) /d', '/r')}
        self.assertTrue(cmds[('readlink', '-f', shell.SUBST)])
        self.assertFalse(cmds[('ls', '/a/b')])
        self.assertTrue(cmds[('cp', shell.SUBST, '/d')])
        self.assertIn(('rm', '-rf', '/x'), [tuple(c.argv) for c, _ in shell.walk('echo "$(rm -rf /x)"', '/r')])
        # the journal counts a command that runs tests, not one that names a test file
        runs = lambda cmd: any(journal.runs_tests(c.name, c.argv) for c, _ in shell.walk(cmd, '/r'))
        self.assertTrue(runs('cd t && timeout 9 python3 -m unittest discover > log'))
        self.assertTrue(runs('python3 tests/test_parity.py') and runs('npm run test') and runs('make -C b check'))
        self.assertFalse(runs("python3 - <<'EOF'\nopen('tests/test_core.py', 'w')\nEOF") or runs('grep x test_a.py'))

    def test_sed_in_place_flags_share_read_only_and_write_targets(self):
        from agentkit import rules, shell

        for opts in ('-I.bak', '-I .bak', "-I ''", '-ni.bak', '-i', "-i ''", '--in-place', '--in-place=.bak', '--in-pla'):
            cmd = f"sed {opts} -e 's/a/b/' ordinary.txt"
            with self.subTest(cmd=cmd):
                self.assertFalse(rules.read_only(cmd))
                self.assertEqual(shell.write_targets(shell.commands(cmd)[0], str(self.project)),
                                 [str((self.project / 'ordinary.txt').resolve())])
        cmd = "sed -e's/a/inside/' ordinary.txt"
        self.assertTrue(rules.read_only(cmd))
        self.assertEqual(shell.write_targets(shell.commands(cmd)[0], str(self.project)), [])

    def test_frontmatter_comments_indentation_and_line_ends(self):
        from agentkit import front
        fm, body = front.parse('---\r\nname: x   # slug\r\nwhen:\r\n    event: shell\r\n    conditions:\r\n'
                               '        - field: command\r\n          pattern: rm   # what\r\naction: block # strength\r\n---\r\nbody\r\n')
        self.assertEqual(fm, {'name': 'x', 'when': {'event': 'shell', 'conditions': [{'field': 'command', 'pattern': 'rm'}]},
                              'action': 'block'})
        d = {'description': 'line one\nline two', 'x': 'a #b'}
        self.assertEqual(front.parse('---\n' + front.dump(d) + '\n---\n')[0], d)

    def test_daily_friction_sensor_and_review_text_layout(self):
        from agentkit import daily, govern, seats, store

        seats.set_governance('name:control')
        seats.admit('name:lead-a', lead=True)
        seats.admit('name:worker-a', parent='name:lead-a')
        seats.admit('name:worker-b', parent='name:lead-a')
        dom = seats.domain('name:lead-a')

        now = time.time()
        old_iso = time.strftime('%Y-%m-%dT%H:%M:%S', time.localtime(now - 5 * 86400))
        recent_iso = time.strftime('%Y-%m-%dT%H:%M:%S', time.localtime(now - 3600))

        # 1. Errors: repeated open key across seats + stale >3d open error; closed error excluded.
        store.write_json(store.path(*govern.ERRORS), {'next': 5, 'items': [
            {'id': 'E-0001', 'source': 'repeated-block', 'seat': 'name:worker-a', 'project': '', 'key': 'AK-seat-scope',
             'said': '', 'context': 'a', 'at': old_iso, 'status': 'open', 'count': 2, 'domain': dom},
            {'id': 'E-0002', 'source': 'repeated-block', 'seat': 'name:worker-b', 'project': '', 'key': 'AK-seat-scope',
             'said': '', 'context': 'b', 'at': recent_iso, 'status': 'open', 'count': 1, 'domain': dom},
            {'id': 'E-0003', 'source': 'rework', 'seat': 'name:worker-a', 'project': '', 'key': 'rework:old',
             'said': '', 'context': 'c', 'at': old_iso, 'status': 'closed', 'count': 3, 'domain': dom},
            {'id': 'E-0004', 'source': 'rework', 'seat': 'name:worker-a', 'project': '', 'key': 'single-key',
             'said': '', 'context': 'd', 'at': old_iso, 'status': 'open', 'count': 1, 'domain': dom},
        ]})

        # 2. Blocks (7d): only action=='block' and non-off rules counted.
        self.policy(rule_overrides={'AK-run-it-yourself': {'action': 'off'}})
        bl = store.path('governance', 'blocks.jsonl')
        bl.parent.mkdir(parents=True, exist_ok=True)
        bl.write_text('\n'.join(json.dumps(x) for x in [
            {'t': recent_iso, 'rule': 'AK-seat-scope', 'action': 'block', 'seat': 'name:worker-a'},
            {'t': recent_iso, 'rule': 'AK-seat-scope', 'action': 'block', 'seat': 'name:worker-b'},
            {'t': recent_iso, 'rule': 'AK-norm-landing-guide', 'action': 'remind', 'seat': 'name:worker-a'},
            {'t': recent_iso, 'rule': 'AK-run-it-yourself', 'action': 'block', 'seat': 'name:worker-a'},
        ]) + '\n')

        # 3. Inbox (24h): burst excludes distinct non-empty reply_to; captures domain->governance reason-closed.
        store.write_json(store.path(*govern.INBOX), {'next': 10, 'items': [
            # 3 proposals with DIFFERENT reply_to in 5m -> NOT a burst
            {'id': 'I-0001', 'kind': 'proposal', 'seat': 'name:worker-a', 'reply_to': 'N-0001',
             'created_unix': now - 600, 'status': 'open', 'handler': dom, 'origin_domain': dom, 'text': 'r1'},
            {'id': 'I-0002', 'kind': 'proposal', 'seat': 'name:worker-a', 'reply_to': 'N-0002',
             'created_unix': now - 580, 'status': 'open', 'handler': dom, 'origin_domain': dom, 'text': 'r2'},
            {'id': 'I-0003', 'kind': 'proposal', 'seat': 'name:worker-a', 'reply_to': 'N-0003',
             'created_unix': now - 560, 'status': 'open', 'handler': dom, 'origin_domain': dom, 'text': 'r3'},
            # 2 proposals without reply_to in 5m -> IS a burst
            {'id': 'I-0004', 'kind': 'proposal', 'seat': 'name:worker-b', 'reply_to': '',
             'created_unix': now - 300, 'status': 'open', 'handler': dom, 'origin_domain': dom, 'text': 'b1'},
            {'id': 'I-0005', 'kind': 'crossseat', 'seat': 'name:worker-b', 'reply_to': '',
             'created_unix': now - 240, 'status': 'open', 'handler': dom, 'origin_domain': dom, 'text': 'b2'},
            # domain item routed to governance and closed with reason -> abnormal signal
            {'id': 'I-0006', 'kind': 'crossseat', 'seat': 'name:worker-a', 'reply_to': '',
             'created_unix': now - 200, 'closed': recent_iso, 'status': 'closed', 'left': 'reason:misrouted',
             'handler': 'governance', 'origin_domain': dom, 'text': 'misrouted'},
            # domain item replying to a CEO dispatch (non-empty reply_to) and closed with reason -> normal receipt, NOT anomaly
            {'id': 'I-0007', 'kind': 'proposal', 'seat': 'name:lead-a', 'reply_to': 'N-0100',
             'created_unix': now - 180, 'closed': recent_iso, 'status': 'closed', 'left': 'reason:accepted',
             'handler': 'governance', 'origin_domain': dom, 'text': 'dispatch receipt'},
        ]})

        # Add 18 aged (>90d) zero-hit rules + 1 brand-new rule to verify compact 1-line summary & age filtering.
        rules_dir = self.home() / 'rules'
        rules_dir.mkdir(parents=True, exist_ok=True)
        old_script = rules_dir / 'aged_zero.py'
        old_script.write_text(
            'RULES = [' + ', '.join(
                f"dict(id='USR-old-{i:02d}', on=['before_tool'], action='block', check=lambda e, c: None)"
                for i in range(18)
            ) + ']\n'
        )
        old_ts = now - 95 * 86400
        os.utime(old_script, (old_ts, old_ts))
        (rules_dir / 'fresh_zero.py').write_text(
            "RULES = [dict(id='USR-fresh-01', on=['before_tool'], action='block', check=lambda e, c: None)]\n"
        )

        fdata = daily.collect_friction(now=now)
        self.assertEqual([x['key'] for x in fdata['repeated_errors']], ['AK-seat-scope'])
        self.assertEqual(fdata['repeated_errors'][0]['count'], 3)
        self.assertEqual(fdata['stale_open_errors']['count'], 2)
        self.assertEqual(sorted(fdata['stale_open_errors']['ids']), ['E-0001', 'E-0004'])
        self.assertEqual([x['rule'] for x in fdata['top_blocks_7d']], ['AK-seat-scope'])
        self.assertEqual(fdata['top_blocks_7d'][0]['count'], 2)
        self.assertEqual(len(fdata['inbox_anomalies_24h']['bursts']), 1)
        self.assertEqual(fdata['inbox_anomalies_24h']['bursts'][0]['seat'], 'name:worker-b')
        self.assertEqual([x['id'] for x in fdata['inbox_anomalies_24h']['domain_global_reason']], ['I-0006'])

        rev = daily.review()
        self.assertLessEqual(len(rev['friction']), 6)
        self.assertTrue(rev['friction'])
        # 18 aged zero-hit rules collapse into 1 compact summary line in global (fresh rule excluded).
        zero_lines = [line for line in rev['global'] if '0 hits in 90 days' in line]
        self.assertEqual(len(zero_lines), 1, rev['global'])
        self.assertIn('18 rules with 0 hits in 90 days', zero_lines[0])
        self.assertNotIn('USR-fresh-01', zero_lines[0])
        txt = daily.review_text(rev)
        self.assertLess(txt.index('AK-seat-scope'), txt.lower().index('look-back'))

        daily.run()
        saved_daily = store.read_json(store.state('daily.json'), {})
        self.assertEqual(saved_daily['friction']['top_blocks_7d'][0]['rule'], 'AK-seat-scope')
        saved_zero_ids = [x['id'] for x in saved_daily.get('zero_hit_rules', [])]
        self.assertEqual(len(saved_zero_ids), 18)
        self.assertIn('USR-old-00', saved_zero_ids)
        self.assertNotIn('USR-fresh-01', saved_zero_ids)
        # Stored daily-review inbox item (<=1500 chars) retains the friction section intact despite 18 zero-hit rules.
        review_items = [it for it in govern.open_items() if it.get('kind') == 'daily-review']
        self.assertEqual(len(review_items), 1)
        self.assertIn('AK-seat-scope', review_items[0]['text'])

    def test_error_close_cli_permissions_and_ledger_updates(self):
        from agentkit import govern, memory, seats, store

        seats.set_governance('name:control', session_id='gov-s')
        seats.admit('name:lead-a', lead=True)
        seats.admit('name:worker-a', parent='name:lead-a', session_id='worker-s')
        self.start('gov-s', seat_env='control')
        self.start('worker-s', seat_env='worker-a')

        e1 = govern.record_error('repeated-block', 'name:worker-a', str(self.project), context='blocked twice', key='AK-seat-scope')
        e2 = govern.record_error('rework', 'name:worker-a', str(self.project), context='4 edits', key='rework:tmp.py')

        # Non-governance work seat cannot close unlinked error ledger items.
        code, out, _ = self.cli('error', 'close', e1, '--left', 'reason', '--note', 'worker trying to close',
                                env={'CLAUDE_CODE_SESSION_ID': 'worker-s'})
        self.assertEqual(code, 1)

        # Short note rejected for --left reason.
        code, out, _ = self.cli('error', 'close', e1, '--left', 'reason', '--note', 'short',
                                env={'CLAUDE_CODE_SESSION_ID': 'gov-s'})
        self.assertEqual(code, 1)

        # Governance closes e1 with reason + note -> status=closed, closed timestamp & note recorded.
        code, out, _ = self.cli('error', 'close', e1, '--left', 'reason', '--note', 'Fixed root cause in dynamic scratch allowlist',
                                env={'CLAUDE_CODE_SESSION_ID': 'gov-s'})
        self.assertEqual(code, 0, out)
        # Re-closing returns already-closed error.
        code2, _, _ = self.cli('error', 'close', e1, '--left', 'reason', '--note', 'Trying to close twice here',
                               env={'CLAUDE_CODE_SESSION_ID': 'gov-s'})
        self.assertEqual(code2, 1)

        # Governance closes e2 with memory:<path> -> status=landed, closed timestamp set.
        note = memory.global_dir() / 'scratch-fix.md'
        note.parent.mkdir(parents=True, exist_ok=True)
        note.write_text('---\nname: scratch-fix\ndescription: scratch fix\n---\nbody\n')
        code3, out3, _ = self.cli('error', 'close', e2, '--left', f'memory:{note}', '--note', 'Landed as memory note',
                                  env={'CLAUDE_CODE_SESSION_ID': 'gov-s'})
        self.assertEqual(code3, 0, out3)

        ledger = {x['id']: x for x in store.read_json(store.path(*govern.ERRORS), {}).get('items', [])}
        self.assertEqual(ledger[e1]['status'], 'closed')
        self.assertTrue(ledger[e1].get('closed'))
        self.assertIn('dynamic scratch', ledger[e1].get('note', ''))
        self.assertEqual(ledger[e2]['status'], 'landed')
        self.assertTrue(ledger[e2].get('closed'))
        self.assertEqual(ledger[e2]['landed_as'], f'memory:{note}')

    def test_digest_splits_block_vs_remind_excludes_off_and_reports_zero_hit_rules(self):
        from agentkit import govern, store

        # Enable a pack + an aged (>90d) custom rule script + a fresh custom rule script, and disable one pack rule.
        rules_dir = self.home() / 'rules'
        rules_dir.mkdir(parents=True, exist_ok=True)
        old_script = rules_dir / 'custom_zero.py'
        old_script.write_text(
            "RULES = [dict(id='USR-zero-hit', on=['before_tool'], action='block', check=lambda e, c: None)]\n"
        )
        old_ts = time.time() - 95 * 86400
        os.utime(old_script, (old_ts, old_ts))
        (rules_dir / 'custom_fresh.py').write_text(
            "RULES = [dict(id='USR-fresh-rule', on=['before_tool'], action='block', check=lambda e, c: None)]\n"
        )
        self.policy(packs=['coding'], rule_overrides={'PK-pipe-to-shell': {'action': 'off'}})

        recent_iso = store.now()
        bl = store.path('governance', 'blocks.jsonl')
        bl.parent.mkdir(parents=True, exist_ok=True)
        bl.write_text('\n'.join(json.dumps(x) for x in [
            {'t': recent_iso, 'rule': 'PK-commit-secrets', 'action': 'block', 'seat': 'name:a'},
            {'t': recent_iso, 'rule': 'AK-norm-landing-guide', 'action': 'remind', 'seat': 'name:a'},
            {'t': recent_iso, 'rule': 'PK-pipe-to-shell', 'action': 'block', 'seat': 'name:a'},
        ]) + '\n')

        text = govern.digest()
        blocks_pos = text.index('Blocks by rule:')
        reminds_pos = text.index('Reminders by rule:')
        zero_pos = text.index('Rules with 0 hits in 90 days')
        blocks_sec = text[blocks_pos:reminds_pos]
        reminds_sec = text[reminds_pos:zero_pos]
        zero_sec = text[zero_pos:]

        self.assertIn('PK-commit-secrets: 1', blocks_sec)
        self.assertNotIn('AK-norm-landing-guide', blocks_sec)
        self.assertNotIn('PK-pipe-to-shell', blocks_sec)

        self.assertIn('AK-norm-landing-guide: 1', reminds_sec)
        self.assertNotIn('PK-commit-secrets', reminds_sec)
        self.assertNotIn('PK-pipe-to-shell', reminds_sec)

        # USR-zero-hit (aged script, enabled, 0 hits) appears; fresh rule, builtin, off, and hit rules do not!
        self.assertIn('USR-zero-hit', zero_sec)
        self.assertNotIn('USR-fresh-rule', zero_sec)
        self.assertNotIn('PK-commit-secrets', zero_sec)
        self.assertNotIn('PK-pipe-to-shell', zero_sec)
        self.assertNotIn('AK-force-push', zero_sec)

    def test_push_ci_allows_background_gh_run_watch_and_resets_on_new_push(self):
        from unittest import mock
        from agentkit import ci, session

        git, sha, _ = self.ci_repo()
        push = 'git push origin HEAD:main'
        pending_1 = json.dumps([self.ci_run(sha, databaseId=201, status='in_progress', conclusion='')])
        pending_2 = json.dumps([self.ci_run(sha, databaseId=202, status='in_progress', conclusion='')])
        failed_3 = json.dumps([self.ci_run(sha, databaseId=203, status='completed', conclusion='failure')])

        # 1. Push without CI watch (even with unrelated background sleep) -> still blocked.
        self.prompt('Push and wait')
        self.bash(push)
        self.post_ci_command(push, '')
        self.run_hook('claude', self.claude('PostToolUse', tool_name='Bash',
                                            tool_input={'command': 'sleep 60', 'run_in_background': True},
                                            tool_response={'backgroundTaskId': 'bg-1'}))
        self.assertFalse(session.load('s1')['ci_watch_bg'])
        with mock.patch.object(ci, '_run', return_value=pending_1):
            _, err, code = self.stop('Waiting on CI.')
        self.assertEqual(code, 2, err)
        self.assertIn('AK-push-ci', err)

        # 2. Push + background gh run watch --exit-status (Claude Code) while pending -> allowed.
        self.prompt('Push and watch CI')
        self.bash(push)
        self.post_ci_command(push, '')
        self.run_hook('claude', self.claude('PostToolUse', tool_name='Bash',
                                            tool_input={'command': 'gh run watch 202 --exit-status -R o/r',
                                                        'run_in_background': True},
                                            tool_response={'backgroundTaskId': 'bg-2'}))
        self.assertTrue(session.load('s1')['ci_watch_bg'])
        with mock.patch.object(ci, '_run', return_value=pending_2) as q2:
            _, err, code = self.stop('Watching CI in background.')
        self.assertTrue(q2.called)
        self.assertEqual(code, 0, err)

        # 3. Same background watch, but CI already FAILED -> still strictly blocked!
        self.prompt('Push and watch failing CI')
        self.bash(push)
        self.post_ci_command(push, '')
        self.run_hook('claude', self.claude('PostToolUse', tool_name='Bash',
                                            tool_input={'command': 'gh run watch 203 --exit-status -R o/r',
                                                        'run_in_background': True},
                                            tool_response={'backgroundTaskId': 'bg-3'}))
        self.assertTrue(session.load('s1')['ci_watch_bg'])
        with mock.patch.object(ci, '_run', return_value=failed_3) as q3:
            _, err, code = self.stop('Watching CI in background.')
        self.assertTrue(q3.called)
        self.assertEqual(session.load('s1')['ci_status'], 'failed')
        self.assertEqual(code, 2, err)
        self.assertIn('AK-push-ci', err)

        # 4. A subsequent push in the same turn resets old ci_watch_bg=False -> still blocked!
        self.prompt('Push twice')
        self.bash(push)
        self.post_ci_command(push, '')
        self.run_hook('claude', self.claude('PostToolUse', tool_name='Bash',
                                            tool_input={'command': 'gh run watch 204 --exit-status -R o/r',
                                                        'run_in_background': True},
                                            tool_response={'backgroundTaskId': 'bg-4'}))
        self.assertTrue(session.load('s1')['ci_watch_bg'])
        # Make a second commit and push again without starting a new watch.
        (self.project / 'second.txt').write_text('v2\n')
        git('add', 'second.txt')
        git('-c', 'user.name=Test', '-c', 'user.email=test@example.com', 'commit', '-q', '-m', 'second')
        sha2 = git('rev-parse', 'HEAD')
        self.bash(push)
        self.post_ci_command(push, '')
        self.assertFalse(session.load('s1')['ci_watch_bg'])
        with mock.patch.object(ci, '_run', return_value=json.dumps([self.ci_run(sha2, databaseId=205, status='in_progress', conclusion='')])):
            _, err, code = self.stop('Second push done.')
        self.assertEqual(code, 2, err)
        self.assertIn('AK-push-ci', err)

        # 5. Antigravity background run_command: both PostToolUse dict response AND in-flight PreToolUse-only wait pass.
        transcript = self.tmp / 'ag-ci-watch.jsonl'
        transcript.write_text(json.dumps({'type': 'PLANNER_RESPONSE', 'content': '后台监听 CI 中。'}) + '\n')
        ag_sid = 'ag-ci-watch-1'
        base = dict(conversationId=ag_sid, cwd=str(self.project), transcriptPath=str(transcript),
                    lastUserInput='Push and watch CI')
        self.run_hook('antigravity', dict(base, hookEventName='PreInvocation', invocationNum=0))
        self.run_hook('antigravity', dict(base, hookEventName='PreToolUse',
                                          toolCall={'name': 'run_command', 'args': {'CommandLine': push}}))
        self.run_hook('antigravity', dict(base, hookEventName='PostToolUse',
                                          toolCall={'name': 'run_command', 'args': {'CommandLine': push}},
                                          toolResponse={'output': 'Command exited with code 0.\n'}))
        watch_call = {'name': 'run_command', 'args': {'CommandLine': 'gh run watch 206 --exit-status -R o/r'}}
        self.run_hook('antigravity', dict(base, hookEventName='PreToolUse', toolCall=watch_call))
        # Even before PostToolUse fires (backgrounded in-flight run_command), ci_wait_started lets pending Stop pass.
        self.assertTrue(session.load(ag_sid)['ci_wait_started'])
        with mock.patch.object(ci, '_run', return_value=json.dumps([self.ci_run(sha2, databaseId=206, status='in_progress', conclusion='')])):
            out, _, code = self.run_hook('antigravity', dict(base, hookEventName='Stop'))
        self.assertEqual(code, 0)
        self.assertNotIn('AK-push-ci', out)
        # And when PostToolUse fires with background task output, ci_watch_bg takes over cleanly.
        self.run_hook('antigravity', dict(base, hookEventName='PostToolUse', toolCall=watch_call,
                                          toolResponse={'output': 'Tool is running as a background task with task id: ag/task-1\n'}))
        self.assertFalse(session.load(ag_sid)['ci_wait_started'])
        self.assertTrue(session.load(ag_sid)['ci_watch_bg'])
        with mock.patch.object(ci, '_run', return_value=json.dumps([self.ci_run(sha2, databaseId=207, status='in_progress', conclusion='')])):
            out, _, code = self.run_hook('antigravity', dict(base, hookEventName='Stop'))
        self.assertEqual(code, 0)
        self.assertNotIn('AK-push-ci', out)

    def test_governance_files_allows_readonly_help_and_blocks_bypass(self):
        from agentkit import seats

        seats.set_governance('name:control', session_id='gov-h')
        seats.admit('name:worker-h', session_id='work-h')
        self.start('work-h', seat_env='worker-h')
        gov_policy = self.home() / 'policy.json'

        for cmd in (
            'agent-kit tell --help',
            'agent-kit tell -h',
            'agent-kit inbox close --help',
            'agent-kit dispatch --help',
            'agent-kit off --all --help',
            'agent-kit tell --help 2>&1',
            'agent-kit tell --help > /dev/null',
        ):
            with self.subTest(allow=cmd):
                _, err, code = self.bash(cmd, sid='work-h')
                self.assertEqual(code, 0, f'{cmd}: {err}')

        for cmd in (
            'agent-kit tell name:control "hi"',
            'agent-kit inbox close I-0001 --left reason --note "see --help"',
            'agent-kit tell name:control -- --help',
            f'agent-kit tell --help > {gov_policy}',
            'agent-kit tell --help > /tmp/help.txt',
            'agent-kit tell $(echo --help)',
        ):
            with self.subTest(block=cmd):
                _, err, code = self.bash(cmd, sid='work-h')
                self.assertEqual(code, 2, f'{cmd}: expected block')
                self.assertIn('AK-governance-files', err)

    def test_antigravity_dynamic_scratch_allowlist_and_journal_temp(self):
        from unittest.mock import patch
        from agentkit import builtin, config, hook, journal, seats

        # Static default scope_temp must NOT contain Antigravity brain/scratch paths.
        static_temp = config.default_policy()['scope_temp']
        self.assertFalse(any('brain' in x or 'scratch' in x for x in static_temp))
        # Clear scope_temp in test because unittest's temporary HOME lives under $TMPDIR.
        self.policy(scope_temp=[])

        seats.set_governance('name:control')
        sid = 'sess-abc_123'
        sub_id = 'sub-agent_9'
        seats.admit('name:worker', scope_=[str(self.project)], session_id=sid)

        custom_app = self.tmp / 'custom-agy-app'
        cli_brain = Path.home() / '.gemini' / 'antigravity-cli' / 'brain'
        desk_brain = Path.home() / '.gemini' / 'antigravity' / 'brain'
        app_brain = custom_app / 'brain'

        with patch.dict(os.environ, {'ANTIGRAVITY_APP_DATA_DIR': str(custom_app)}):
            # Allowed: session's own scratch/ under all 3 brain roots even when scratch/ does not exist yet.
            for root in (cli_brain, desk_brain, app_brain):
                target = root / sid / 'scratch' / 'tmp_script.py'
                blocks, _, _ = hook.judge('name:worker', str(self.project), write=str(target),
                                          harness='antigravity', session_id=sid)
                self.assertEqual(blocks, [], f'should allow {target}')

            # Root artifacts are writable without becoming scratch space or a directory grant.
            agy_ctx = {'seat': 'name:worker', 'harness': 'antigravity', 'session': sid}
            notes = cli_brain / sid / 'notes.md'
            blocks, _, _ = hook.judge('name:worker', str(self.project), write=str(notes),
                                      harness='antigravity', session_id=sid)
            self.assertEqual(blocks, [])
            for path in (notes.parent, notes):
                self.assertFalse(builtin.under(path, builtin.antigravity_scratch_dirs(agy_ctx)))
                self.assertFalse(builtin.under(path, builtin.scope_allowed(agy_ctx)))
                self.assertFalse(journal.temporary(path, str(self.project), agy_ctx))

            # Blocked: hidden files, logs, sibling prefix scratch-evil, and another session's scratch/.
            for denied_path in (
                cli_brain / sid / '.hidden',
                cli_brain / sid / '.system_generated' / 'logs' / 'transcript.jsonl',
                cli_brain / sid / 'scratch-evil' / 'x.py',
                cli_brain / 'other-session-999' / 'scratch' / 'x.py',
            ):
                blocks, _, _ = hook.judge('name:worker', str(self.project), write=str(denied_path),
                                          harness='antigravity', session_id=sid)
                self.assertTrue(any(r == 'AK-seat-scope' for r, _ in blocks), f'must block {denied_path}')
                self.assertNotIn('itself failed', str(blocks))

            # Blocked: non-antigravity harness or invalid/traversal session IDs.
            blocks_claude, _, _ = hook.judge('name:worker', str(self.project),
                                             write=str(cli_brain / sid / 'scratch' / 'x.py'),
                                             harness='claude', session_id=sid)
            self.assertTrue(any(r == 'AK-seat-scope' for r, _ in blocks_claude))
            for bad_sid in ('', '../escape', 'a/b', 'bad sid'):
                self.assertEqual(builtin.antigravity_scratch_dirs({'harness': 'antigravity', 'session': bad_sid}), [])

            # Subagent: add scratch/ only for a valid agent_id.
            sub_ctx = {'harness': 'antigravity', 'session': sid, 'is_subagent': True, 'agent_id': sub_id}
            sub_dirs = builtin.antigravity_scratch_dirs(sub_ctx)
            self.assertIn(str(cli_brain / sub_id / 'scratch') + '/', sub_dirs)
            self.assertIn(str(cli_brain / sid / 'scratch') + '/', sub_dirs)
            bad_sub_dirs = builtin.antigravity_scratch_dirs({
                'harness': 'antigravity', 'session': sid, 'is_subagent': True, 'agent_id': '../escape',
            })
            self.assertFalse(any('escape' in d for d in bad_sub_dirs))

            # Symlinked scratch/ directory pointing outside is rejected!
            outside_dir = self.tmp / 'outside-secret'
            outside_dir.mkdir()
            (cli_brain / sid).mkdir(parents=True, exist_ok=True)
            (cli_brain / sid / 'scratch').symlink_to(outside_dir)
            blocks_sym, _, _ = hook.judge('name:worker', str(self.project),
                                          write=str(cli_brain / sid / 'scratch' / 'leak.py'),
                                          harness='antigravity', session_id=sid)
            self.assertTrue(any(r == 'AK-seat-scope' for r, _ in blocks_sym))
            (cli_brain / sid / 'scratch').unlink()

            # journal.temporary recognizes session's Antigravity scratch/ (and not root or other session).
            self.assertTrue(journal.temporary(cli_brain / sid / 'scratch' / 'tmp.py', str(self.project), agy_ctx))
            self.assertFalse(journal.temporary(cli_brain / 'other' / 'scratch' / 'tmp.py', str(self.project), agy_ctx))

    def assert_artifact_scope(self, result, allowed):
        blocks, reminders, _ = result
        for _, message in blocks + reminders:
            for failure in ('itself failed', 'failed during evaluation', '本身发生故障', '执行失败'):
                self.assertNotIn(failure, message)
        if allowed:
            self.assertEqual(blocks, [])
        else:
            self.assertIn('AK-seat-scope', dict(blocks), blocks)

    def test_antigravity_session_artifact_literal_brackets(self):
        from agentkit import hook, seats

        self.policy(scope_temp=[])
        seats.set_governance('name:control')
        sid = 'sess-1'
        seats.admit('name:worker', scope_=[str(self.project)], session_id=sid)
        app = self.tmp / 'Workspace [local]'
        os.environ['ANTIGRAVITY_APP_DATA_DIR'] = str(app)
        base = app / 'brain' / sid

        def check(allowed, **tool):
            with self.subTest(**tool):
                result = hook.judge('name:worker', str(self.project), harness='antigravity', session_id=sid, **tool)
                self.assert_artifact_scope(result, allowed)

        for name in ('report.md', '*.md', 'a?', 'a[1]'):
            path = base / name
            check(name == 'report.md', write=str(path))
            check(name == 'report.md', command=f'printf ok > "{path}"')
        check(False, command=f'rm -rf "{base}"/*')
        check(False, command=f'rm -rf "{base}/*"')
        # Only the bracket expression in the parent is unquoted.
        check(False, command=f'printf ok > "{self.tmp}/Workspace "[local]/brain/{sid}/report.md')

    def test_antigravity_session_root_artifacts_scope(self):
        from agentkit import adapters, builtin, hook, journal, rules, seats

        self.policy(scope_temp=[])  # The test HOME itself lives under the system temp directory.
        seats.set_governance('name:control')
        sid, aid = 'sess-abc_123', 'sub-agent_9'
        seats.admit('name:worker', scope_=[str(self.project)], session_id=sid)
        app = self.tmp / 'custom-app'
        os.environ['ANTIGRAVITY_APP_DATA_DIR'] = str(app)
        cli = Path.home() / '.gemini' / 'antigravity-cli' / 'brain'
        desktop = Path.home() / '.gemini' / 'antigravity' / 'brain'
        base = cli / sid
        other = cli / 'other-session-999'
        cwd = str(self.project)

        def check(path, allowed, *, command=None, seat='name:worker', **identity):
            # Exercise the same normalization and rules as judge(), including subagent identity.
            event = dict({'cwd': cwd, 'session': sid, 'harness': 'antigravity'}, **identity)
            events = [builtin.sh(command, **event)] if command else [
                builtin.write(str(path), **event), builtin.sh(f'printf ok > "{path}"', **event)]
            for e in events:
                with self.subTest(path=path, tool=e['tool'], seat=seat, identity=identity):
                    adapters.normalize(e)
                    ctx = hook.context(e, {'seat': seat, 'project': cwd}, resolve_identity=False)
                    self.assert_artifact_scope(rules.run(e, ctx), allowed)

        ctx = {'seat': 'name:worker', 'harness': 'antigravity', 'session': sid}
        for root in (cli, desktop, app / 'brain'):
            self.assertFalse(root.exists())
            for name in ('report.md', 'chart.png'):
                check(root / sid / name, True)
            self.assertFalse(builtin.under(root / sid, builtin.scope_allowed(ctx)))
            self.assertFalse(builtin.under(root / sid, builtin.antigravity_scratch_dirs(ctx)))
            self.assertFalse(journal.temporary(root / sid, cwd, ctx))

        report = base / 'report.md'
        for ident in (sid, aid):
            check(cli / ident / 'report.md', True, is_subagent=True, agent_id=aid)
        check(cli / aid / 'report.md', False)
        for harness in ('claude', 'codex'):
            check(report, False, harness=harness)
        for bad in ('../escape', 'a/b', '', 'bad sid', 'bad\n'):
            check(cli / bad / 'report.md', False, session=bad)
            check(cli / aid / 'report.md', False, session=bad, is_subagent=True, agent_id=aid)
            check(cli / bad / 'report.md', False, is_subagent=True, agent_id=bad)

        (base / 'sub').mkdir(parents=True)
        report.touch()
        check(report, True)
        check('report.md', True, cwd=str(base))
        check('.secret', False, cwd=str(base))

        reader = 'name:reader'
        reader_sid = 'reader-1'
        seats.admit(reader, tags_=['readonly'], scope_=[], session_id=reader_sid)
        reader_base = cli / reader_sid
        check(reader_base / 'report.md', True, seat=reader, session=reader_sid)
        for path in (self.project / 'report.md', reader_base / '.secret', reader_base / 'sub/file.md'):
            check(path, False, seat=reader, session=reader_sid)

        src_dir = self.project / 'images'
        src_dir.mkdir()
        src_file = src_dir / 'chart.png'
        src_file.touch()
        outside = self.other('outside')
        (outside / 'file').touch()
        for seat, session, dest in (('name:worker', sid, base), (reader, reader_sid, reader_base)):
            new = dest / 'new_sub'
            self.assertFalse(new.exists())
            for command in (
                f'mkdir "{new}"', f'mkdir -p "{new}"', f'mkdir "{new}/"', f'rmdir "{new}"',
                f'install -d "{new}"', f'install -vd "{new}"', f'install --directory "{new}"',
                f'cp -r "{src_dir}" "{new}"', f'cp -R "{src_dir}" "{new}"', f'cp -a "{src_dir}" "{new}"',
                f'cp -pR "{src_file}" "{new}"', f'cp --recursive "{src_file}" "{new}"',
                f'cp --archive "{src_file}" "{new}"', f'cp "{src_dir}" "{new}"',
                f'cp -s "{src_file}" "{new}"', f'cp --symbolic-link "{src_file}" "{new}"',
                f'cp "{src_dir}/missing/" "{new}"', f'mv "{src_dir}" "{new}"',
                f'rsync -a "{src_dir}/" "{new}"', f'ln -s "{outside}/file" "{dest}/new_link.md"',
                f'rm -rf "{new}"', f'rm -r "{dest}/report.md"', f'rm -d "{new}"',
                f'rm --dir "{new}"', f'rm --recursive "{new}"',
                f'cp "{src_file}" "{new}/"', f'touch "{new}/"', f'printf ok > "{new}/"',
                f'custom-tool "{new}/"', f'gtar -xf archive.tar -C "{new}"',
                f'tar -xf archive.tar -C "{new}"', f'unzip archive.zip -d "{new}"',
                f'7z x archive.7z -o"{new}"', f'git worktree add "{new}"',
            ):
                check(dest, False, command=command, seat=seat, session=session)
            for command in (
                f'cp "{src_file}" "{dest}/chart.png"', f'touch "{dest}/report.md"',
                f'install -m 644 "{src_file}" "{dest}/chart.png"', f'mkdir -p "{dest}/scratch/out"',
                f'rm "{dest}/report.md"', f'printf ok > "{dest}/report.md"',
                f'cp -- -r "{dest}/chart.png"', f'printf "%s" "data/" > "{dest}/report.md"',
            ):
                check(dest, True, command=command, seat=seat, session=session)

        check(report, True, command=f'mv "{src_file}" "{base}/chart.png"')
        check(report, True, command=f'touch "{src_dir}/" "{report}"')
        check(report, True, command=f'mkdir -p "{self.project}/out" && touch "{report}"')
        check(report, True, command=f'7z x archive.7z -o"{self.project}/out"')
        check(report, False, command=f'mkdir -p "{self.project}/out" "{base}/new_sub"')
        for name in ('.system_generated/logs/transcript.jsonl', '.system_generated', 'sub/file.md',
                     'artifacts/chart.png', '.secret', '.env', '.hidden.md', 'sub', '*', '*.md', 'a?', 'a[1]'):
            check(base / name, False)
        check(other / 'report.md', False)
        check(base, False)
        for operand in (f'"{base}"', f'"{base}/"', f'"{base}/sub"', f'"{base}"/*', f'"{base}"/*.md', f'"{base}/*"'):
            check(base, False, command=f'rm -rf {operand}')

        other.mkdir()
        (other / 'report.md').touch()
        link = base / 'link.md'
        for target in (outside / 'file', other / 'report.md', report, base / 'missing.md', link):
            with self.subTest(target=target):
                link.symlink_to(target)
                check(link, False)
                link.unlink()
        desktop.parent.mkdir(parents=True)
        desktop.symlink_to(outside)
        check(desktop / sid / 'report.md', False)
        (app / 'brain').mkdir(parents=True)
        linked = app / 'brain' / sid
        for target in (outside, other):
            linked.symlink_to(target)
            check(linked / 'report.md', False)
            linked.unlink()

        # With a separate deletion grant, rm operands go through removal_targets().
        self.policy(delete_extra=[str(outside)])
        check(report, False, command=f'rm -rf "{report}"')
        check(report, False, command=f'rm "{report}/"')
        check(report, True, command=f'rm -- "{report}"')

        # The artifact exception cannot override another seat's registered business scope.
        seats.admit('name:lead', lead=True)
        seats.move('name:worker', 'name:lead')
        check(report, True)
        seats.admit('name:other', scope_=[str(base)])
        check(report, False)

    def test_antigravity_session_artifact_paths(self):
        from agentkit import builtin, shell

        ctx = {'harness': 'antigravity', 'session': 'sess-1'}
        ids = builtin._antigravity_session_ids
        self.assertEqual(ids(None), [])
        self.assertEqual(ids(dict(ctx, agent_id='child')), ['sess-1'])
        self.assertEqual(ids(dict(ctx, is_subagent=True, agent_id='sess-1')), ['sess-1'])
        self.assertEqual(ids(dict(ctx, is_subagent=True, agent_id='../escape')), ['sess-1'])
        self.assertEqual(ids(dict(ctx, is_subagent=True, agent_id='child')), ['sess-1', 'child'])
        for bad in (123, True, None):
            self.assertEqual(ids(dict(ctx, session=bad, is_subagent=True, agent_id='child')), [])
            self.assertEqual(ids(dict(ctx, is_subagent=True, agent_id=bad)), ['sess-1'])

        env = {'ANTIGRAVITY_APP_DATA_DIR': str(self.tmp), 'NAME': 'report.md', 'DIR': 'sub/'}
        base = self.tmp / 'brain' / ctx['session']
        report = base / 'report.md'
        resolved = str(report.resolve())
        artifact = builtin._is_antigravity_session_artifact
        for path in (report, 'report.md', '$NAME', '${NAME}', '~/.gemini/antigravity/brain/sess-1/report.md',
                     shell.ShellPath(resolved, None)):
            self.assertTrue(artifact(path, ctx, cwd=base, env=env), path)
        for path in ('', 'sub/', '$DIR', '$MISSING', '${MISSING}', shell.ShellPath(resolved, '*.md'),
                     shell.ShellPath(resolved, None, ''), shell.ShellPath(resolved, None, resolved + '/'),
                     shell.ShellPath(resolved + '/', None)):
            self.assertFalse(artifact(path, ctx, cwd=base, env=env), path)

        app = self.tmp / 'Workspace [local]'
        path = str(app / 'brain' / ctx['session'] / 'report.md')
        env = {'ANTIGRAVITY_APP_DATA_DIR': str(app)}
        self.assertTrue(artifact(shell.ShellWord(path), ctx, env=env))
        self.assertFalse(artifact(shell.ShellWord(path, (False,) * len(path)), ctx, env=env))

    def test_messages_exist(self):
        import re
        from agentkit.i18n import M
        src = '\n'.join(p.read_text() for p in Path(__file__).resolve().parent.parent.joinpath('agentkit').rglob('*.py'))
        keys = set(re.findall(r"\bt\('([a-z0-9.-]+)'", src)) | {'memory.index-global', 'memory.index-seat', 'cli.off'}
        self.assertEqual(sorted(k for k in keys if k not in M), [])
        for k, (zh, en) in M.items():
            self.assertEqual(sorted(re.findall(r'{(\w+)}', zh)), sorted(re.findall(r'{(\w+)}', en)), k)


if __name__ == '__main__':
    unittest.main()
