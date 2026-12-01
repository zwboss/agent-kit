"""Contract tests: each harness's payload becomes the right unified event, and each reply uses only what the
harness accepts (Codex rejects unknown keys; Antigravity's PostToolUse must answer {})."""
import json
import unittest

from helpers import REPO, Home, load

CODEX_TOP = {'continue', 'decision', 'hookSpecificOutput', 'reason', 'stopReason', 'suppressOutput', 'systemMessage'}
CODEX_SPECIFIC = {'PreToolUse': {'hookEventName', 'permissionDecision', 'permissionDecisionReason', 'additionalContext', 'updatedInput'},
                  'PostToolUse': {'hookEventName', 'additionalContext', 'updatedMCPToolOutput'},
                  'SessionStart': {'hookEventName', 'additionalContext'}, 'UserPromptSubmit': {'hookEventName', 'additionalContext'}}
CODEX_STOP = {'continue', 'decision', 'reason', 'stopReason', 'suppressOutput', 'systemMessage'}


class Adapters(Home):
    def fix(self, d):
        d = dict(d)
        if 'cwd' in d:
            d['cwd'] = str(self.project)
        if 'workspacePaths' in d:
            d['workspacePaths'] = [str(self.project)]
        return d

    def test_claude_parse(self):
        from agentkit.adapters import claude
        e = claude.parse(load('claude/pre_tool_bash.json'))
        self.assertEqual(e['event'], 'before_tool')
        self.assertEqual(e['tool']['kind'], 'shell')
        self.assertIn('--force', e['tool']['command'])
        e = claude.parse({'hook_event_name': 'PreToolUse', 'tool_name': 'MultiEdit',
                          'tool_input': {'file_path': '/a/b.md', 'edits': [{'new_string': 'x'}]}})
        self.assertEqual((e['tool']['kind'], e['tool']['paths'], e['tool']['text']), ('write', ['/a/b.md'], 'x'))

    def test_codex_parse(self):
        from agentkit.adapters import codex
        e = codex.parse(load('codex/pre_tool_shell.json'))
        self.assertEqual((e['tool']['kind'], e['tool']['command']), ('shell', 'git push -f'))
        payload = load('codex/pre_tool_shell.json')
        payload['tool_input']['workdir'] = 'checkout'
        self.assertEqual(codex.parse(payload)['tool']['workdir'], '/tmp/checkout')
        e = codex.parse(load('codex/pre_tool_patch.json'))
        self.assertEqual(e['tool']['kind'], 'write')
        self.assertEqual(e['tool']['paths'], ['src/a.py', 'docs/b.md'])
        e = codex.parse(dict(load('codex/stop.json'), agent_id='worker', agent_transcript_path='worker.jsonl'))
        self.assertEqual(e['reply'], '跑完后我会再核对结果。')
        self.assertEqual((e['turn_id'], e['agent_id'], e['transcript']), ('t-1', 'worker', 'worker.jsonl'))

    def test_claude_monitor_runs_shell_checks_before_start(self):
        from agentkit import session
        from agentkit.adapters import claude

        self.govern()
        self.run_hook('claude', self.claude('UserPromptSubmit', prompt='Check the build'))
        unsafe = self.claude('PreToolUse', tool_name='Monitor', tool_input={'command': 'make test | tail -20'})
        _, err, code = self.run_hook('claude', unsafe)
        self.assertEqual(code, 2, err)
        self.assertIn('AK-test-exit', err)
        self.policy(strict=True)
        unknown = self.tmp / 'unknown'
        unknown.mkdir()
        refused = self.claude('PreToolUse', 'unregistered', cwd=unknown, tool_name='Monitor',
                              tool_input={'command': 'touch build.log'})
        _, err, code = self.run_hook('claude', refused)
        self.assertEqual(code, 2, err)
        self.assertIn('AK-strict-readonly', err)

        websocket = self.claude('PreToolUse', tool_name='Monitor', tool_input={'ws': {'url': 'wss://example.com'}})
        self.assertEqual(claude.parse(websocket)['tool']['kind'], 'other')
        valid = self.claude('PreToolUse', tool_name='Monitor', tool_input={'command': 'tail -f build.log'})
        self.assertEqual(self.run_hook('claude', valid), ('', '', 0))
        self.assertFalse(session.load('s1')['background_wait'])
        post = dict(valid, hook_event_name='PostToolUse')
        self.assertEqual(claude.parse(post)['tool']['kind'], 'other')
        self.assertEqual(self.run_hook('claude', post), ('', '', 0))
        self.assertTrue(session.load('s1')['background_wait'])
        self.assertFalse(session.load('s1')['did_work'])

    def test_shell_exit_status_comes_from_the_tool_result(self):
        from agentkit.adapters import antigravity, claude, codex
        payload = dict(hook_event_name='PostToolUse', tool_name='Bash', tool_input={'command': 'git push'})
        response = {'stdout': '', 'stderr': ''}
        self.assertEqual(claude.parse(dict(payload, tool_response=response))['tool']['exit_code'], 0)
        self.assertIsNone(claude.parse(dict(payload, tool_response='Exit code 1'))['tool']['exit_code'])
        self.assertIsNone(codex.parse(dict(payload, tool_response=response))['tool']['exit_code'])
        for code in (0, 1):
            output = f'Chunk ID: example\nWall time: 0.1 seconds\nProcess exited with code {code}\nOutput:\n'
            self.assertEqual(codex.parse(dict(payload, tool_response=output))['tool']['exit_code'], code)
        data = dict(hookEventName='PostToolUse', toolCall={'name': 'run_command', 'args': {'command': 'git push'}},
                    toolResult={'exitCode': 1})
        self.assertEqual(antigravity.parse(data)['tool']['exit_code'], 1)

    def test_antigravity_parse(self):
        from agentkit.adapters import antigravity
        e = antigravity.parse(load('antigravity/pre_tool.json'))
        self.assertEqual((e['event'], e['tool']['kind'], e['tool']['command']), ('before_tool', 'shell', 'git push --force'))
        e = antigravity.parse(load('antigravity/pre_invocation.json'))
        self.assertEqual(e['event'], 'pre_invocation')
        e = antigravity.parse({'hookEventName': 'PreToolUse', 'toolCall': {'name': 'write_to_file', 'args': {'TargetFile': '/x/y.md', 'CodeContent': 'z'}}})
        self.assertEqual((e['tool']['kind'], e['tool']['paths']), ('write', ['/x/y.md']))

    def test_tool_response_field_is_optional_but_preserves_empty_responses(self):
        from agentkit.adapters import antigravity, claude, codex

        payload = dict(hook_event_name='PostToolUse', tool_name='Bash', tool_input={'command': 'ci-status'})
        antigravity_payload = dict(hookEventName='PostToolUse',
                                   toolCall={'name': 'run_command', 'args': {'CommandLine': 'ci-status'}})
        for adapter, event, fields in ((claude, payload, ('tool_response',)),
                                       (codex, payload, ('tool_response',)),
                                       (antigravity, antigravity_payload, ('toolResponse', 'toolResult', 'result'))):
            with self.subTest(harness=adapter.__name__):
                self.assertNotIn('response', adapter.parse(event)['tool'])
                for field in fields:
                    for empty in ('', None, {}, []):
                        self.assertIn('response', adapter.parse(dict(event, **{field: empty}))['tool'])

    def test_antigravity_outputless_ci_requires_successful_tool_completion(self):
        from agentkit import session

        self.policy(packs=['coding'])
        transcript = self.tmp / 'transcript.jsonl'
        transcript.write_text(json.dumps({'type': 'PLANNER_RESPONSE', 'content': 'Pushed.'}) + '\n')
        for i, (extra, checked) in enumerate((
                ({}, True), ({'toolResult': ''}, False), ({'error': 'exit status 1'}, False),
                ({'error': 'could not start process'}, False))):
            with self.subTest(extra=extra):
                sid = f'push-ci-{i}'
                payload = dict(conversationId=sid, cwd=str(self.project), transcriptPath=str(transcript),
                               lastUserInput='Push and check CI')
                self.run_hook('antigravity', dict(payload, hookEventName='PreInvocation', invocationNum=0))
                post = dict(payload, hookEventName='PostToolUse')
                push = 'ssh build-host "cd repo && git push origin HEAD:main"'
                self.run_hook('antigravity', dict(post, toolCall={'name': 'run_command', 'args': {'CommandLine': push}}))
                check = {'name': 'run_command', 'args': {'CommandLine': 'ci-status --wait 30'}}
                self.run_hook('antigravity', dict(post, toolCall=check, **extra))
                out, _, _ = self.run_hook('antigravity', dict(payload, hookEventName='Stop'))
                self.assertEqual('AK-push-ci' in out, not checked)
                self.assertEqual(session.load(sid)['ci_checked'], checked)

    def test_antigravity_reply_from_transcript(self):
        """Measured shape of Antigravity's transcript_full.jsonl: the reply is the last PLANNER_RESPONSE content."""
        from agentkit.adapters import antigravity
        tr = self.tmp / 'transcript_full.jsonl'
        rows = [{'step_index': '1', 'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'content': 'hi'},
                {'step_index': '2', 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'tool_calls': '[...]'},
                {'step_index': '3', 'source': 'MODEL', 'type': 'GENERIC', 'content': 'Created At: x'},
                {'step_index': '4', 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'content': 'Done. Later I will check.'}]
        tr.write_text('\n'.join(json.dumps(r) for r in rows) + '\n')
        self.assertEqual(antigravity.last_reply(str(tr)), 'Done. Later I will check.')

    def test_block_replies(self):
        out, err, code = self.run_hook('claude', self.fix(load('claude/pre_tool_bash.json')))
        self.assertEqual(code, 2)
        self.assertIn('AK-force-push', err)
        out, err, code = self.run_hook('codex', self.fix(load('codex/pre_tool_shell.json')))
        d = json.loads(out)
        self.assertEqual(code, 0)
        self.assertLessEqual(set(d), CODEX_TOP)
        self.assertLessEqual(set(d['hookSpecificOutput']), CODEX_SPECIFIC['PreToolUse'])
        self.assertEqual(d['hookSpecificOutput']['permissionDecision'], 'deny')
        out, err, code = self.run_hook('antigravity', self.fix(load('antigravity/pre_tool.json')))
        self.assertEqual(json.loads(out)['decision'], 'deny')

    def test_pass_replies(self):
        out, _, code = self.run_hook('antigravity', self.fix(dict(load('antigravity/pre_tool.json'),
                                                                 toolCall={'name': 'run_command', 'args': {'CommandLine': 'ls'}})))
        self.assertEqual((out, code), ('', 0))  # measured: Antigravity reads {} as a denial
        out, _, code = self.run_hook('codex', self.fix(dict(load('codex/pre_tool_shell.json'), tool_input={'command': 'ls'})))
        self.assertEqual((out, code), ('', 0))

    def test_codex_session_start_shape(self):
        out, _, _ = self.run_hook('codex', self.fix(load('codex/session_start.json')))
        d = json.loads(out)
        self.assertLessEqual(set(d), CODEX_TOP)
        self.assertEqual(set(d['hookSpecificOutput']), {'hookEventName', 'additionalContext'})
        self.assertEqual(d['hookSpecificOutput']['hookEventName'], 'SessionStart')

    def govern(self):
        from agentkit import seats
        seats.set_governance(f'dir:{self.project.resolve()}')

    def test_stop_replies(self):
        self.govern()  # stop checks send the agent back once a governance window exists
        self.run_hook('codex', self.fix(load('codex/session_start.json')))
        out, _, _ = self.run_hook('codex', self.fix(load('codex/stop.json')))
        d = json.loads(out)
        self.assertLessEqual(set(d), CODEX_STOP)
        self.assertEqual(d['decision'], 'block')
        out, err, code = self.run_hook('claude', self.fix(load('claude/stop.json')))
        self.assertEqual(code, 2)
        self.assertIn('AK-promise-todo', err)
        # Antigravity: no reply text in Stop; the standing instruction comes from the turn's user input.
        self.run_hook('antigravity', self.fix(load('antigravity/pre_invocation.json')))
        out, _, _ = self.run_hook('antigravity', self.fix(load('antigravity/stop.json')))
        self.assertEqual(json.loads(out)['decision'], 'continue')
        # the continuation it caused is the same turn: invocation 0 again must not reset the turn
        self.run_hook('antigravity', self.fix(dict(load('antigravity/pre_invocation.json'), invocationNum=0, initialNumSteps=7)))
        out, _, _ = self.run_hook('antigravity', self.fix(dict(load('antigravity/stop.json'), continuationActive=True)))
        self.assertEqual(json.loads(out), {})
        # the continuation counts once: the same words sent again start a new turn, checked again
        self.run_hook('antigravity', self.fix(dict(load('antigravity/pre_invocation.json'), invocationNum=0)))
        out, _, _ = self.run_hook('antigravity', self.fix(load('antigravity/stop.json')))
        self.assertEqual(json.loads(out)['decision'], 'continue')

    def test_promise_background_waits_use_tool_events_in_each_harness(self):
        from agentkit import session

        self.govern()
        self.policy(read_commands_extra=['codex-task', 'gh'])
        reply = "Once the build finishes, I'll check the logs."
        cases = (
            ('claude', 'Bash', {'command': 'sleep 5', 'run_in_background': True}, None),
            ('claude', 'Bash', {'command': 'sleep 5'}, {'backgroundTaskId': 'bg-1'}),
            ('claude', 'Monitor', {'command': 'tail -f build.log'}, None),
            ('codex', 'exec_command', {'cmd': ['bash', '-lc', 'codex-task wait job']}, None),
            ('codex', 'exec_command', {'cmd': 'codex-task start job --watch'}, None),
            ('antigravity', 'run_command', {'CommandLine': 'gh run watch 12'}, None),
        )
        for i, (harness, tool, args, response) in enumerate(cases):
            with self.subTest(harness=harness, tool=tool, args=args):
                sid = f'waiting-{i}'
                if harness == 'antigravity':
                    transcript = self.tmp / 'transcript.jsonl'
                    transcript.write_text(json.dumps({'type': 'PLANNER_RESPONSE', 'content': reply}) + '\n')
                    payload = dict(conversationId=sid, cwd=str(self.project), transcriptPath=str(transcript),
                                   lastUserInput='Check the build')
                    start = dict(payload, hookEventName='PreInvocation', invocationNum=0)
                    post = dict(payload, hookEventName='PostToolUse', toolCall={'name': tool, 'args': args})
                    stop = dict(payload, hookEventName='Stop')
                else:
                    turn = {'turn_id': 't-1'} if harness == 'codex' else {}
                    start = self.claude('UserPromptSubmit', sid, prompt='Check the build', **turn)
                    post = self.claude('PostToolUse', sid, tool_name=tool, tool_input=args, tool_response=response, **turn)
                    stop = self.claude('Stop', sid, last_assistant_message=reply, **turn)

                self.run_hook(harness, start)
                self.run_hook(harness, post)
                state = session.load(sid)
                self.assertTrue(state['background_wait'])
                self.assertFalse(state['did_work'])
                out, err, code = self.run_hook(harness, stop)
                self.assertEqual((out, err, code), ('{}' if harness == 'antigravity' else '', '', 0))
                if harness == 'codex':
                    start['turn_id'] = stop['turn_id'] = 't-2'
                self.run_hook(harness, start)
                out, err, _ = self.run_hook(harness, stop)
                self.assertIn('AK-promise-todo', out + err)

    def test_promise_background_wait_patterns_can_be_replaced_in_policy(self):
        from agentkit import session

        self.govern()
        self.policy(patterns={'background_wait_tools': ['^sample_watch$'],
                              'background_wait_commands': ['^example-cli follow$']},
                    read_commands_extra=['example-cli'])
        reply = "Once the build finishes, I'll check the logs."
        for i, (tool, args, waits) in enumerate((
                ('sample_watch', {}, True),
                ('Monitor', {}, False),
                ('exec_command', {'cmd': 'example-cli follow'}, True),
                ('exec_command', {'cmd': 'example-cli status'}, False))):
            with self.subTest(tool=tool, args=args):
                sid = f'policy-wait-{i}'
                self.run_hook('codex', self.claude('PostToolUse', sid, turn_id='t-1', tool_name=tool, tool_input=args))
                self.assertEqual(session.load(sid)['background_wait'], waits)
                out, err, code = self.run_hook('codex', self.claude('Stop', sid, turn_id='t-1', last_assistant_message=reply))
                self.assertEqual((err, code), ('', 0))
                self.assertEqual('AK-promise-todo' in out, not waits)

    def test_antigravity_counts_only_tool_work_that_started(self):
        from agentkit import session

        self.govern()
        transcript = self.tmp / 'transcript.jsonl'
        transcript.write_text(json.dumps({'type': 'PLANNER_RESPONSE',
                                          'content': "Once the build finishes, I'll check the logs."}) + '\n')
        for i, (tool, args, status, worked) in enumerate((
                ('run_command', {'CommandLine': 'gh run watch 12'}, {'error': 'could not start process'}, False),
                ('write_to_file', {'TargetFile': str(self.project / 'notes.md')},
                 {'error': 'permission denied'}, False),
                ('run_command', {'CommandLine': 'npm test'}, {'error': 'exit status 1'}, True),
                ('run_command', {'CommandLine': 'agent-kit todo assign other "Check the logs"'},
                 {'error': 'unknown execution outcome'}, False),
                ('run_command', {'CommandLine': 'make test'},
                 {'error': 'command failed', 'toolResult': {'exitCode': 1}}, True))):
            with self.subTest(tool=tool, status=status):
                sid = f'tool-{i}'
                payload = dict(conversationId=sid, cwd=str(self.project), transcriptPath=str(transcript),
                               lastUserInput='Check the build')
                self.run_hook('antigravity', dict(payload, hookEventName='PreInvocation', invocationNum=0))
                post = dict(payload, hookEventName='PostToolUse', toolCall={'name': tool, 'args': args}, **status)
                self.assertEqual(self.run_hook('antigravity', post), ('{}', '', 0))
                state = session.load(sid)
                self.assertEqual(state['did_work'], worked)
                self.assertFalse(state['background_wait'])
                self.assertFalse(state['touched_todo'])
                out, err, code = self.run_hook('antigravity', dict(payload, hookEventName='Stop'))
                self.assertEqual((err, code), ('', 0))
                self.assertEqual('AK-promise-todo' in out, not worked)

    def test_antigravity_post_tool_error_does_not_skip_write_checks_or_rules(self):
        from unittest.mock import patch
        from agentkit import rules, session, todo

        self.govern()
        path = todo.file_of(f'dir:{self.project.resolve()}')
        path.parent.mkdir(parents=True, exist_ok=True)
        for i, (tool, error) in enumerate((
                ('run_command', 'exit status 1'), ('run_command', 'unknown execution outcome'),
                ('write_to_file', 'permission denied'))):
            with self.subTest(tool=tool, error=error):
                sid = f'write-check-{i}'
                payload = dict(conversationId=sid, cwd=str(self.project), lastUserInput='Check the build')
                self.run_hook('antigravity', dict(payload, hookEventName='PreInvocation', invocationNum=0))
                args = {'CommandLine': f'touch "{path}" && make test'} if tool == 'run_command' else {
                    'TargetFile': str(path)}
                call = dict(payload, hookEventName='PreToolUse', toolCall={'name': tool, 'args': args})
                self.assertEqual(self.run_hook('antigravity', call), ('', '', 0))
                path.write_text('- [ ] Check the logs\n  due:\n')
                with patch.object(rules, 'run', return_value=([], [('example-rule', 'Inspect the result')], [])) as check:
                    post = dict(call, hookEventName='PostToolUse', error=error)
                    self.assertEqual(self.run_hook('antigravity', post), ('{}', '', 0))
                    self.assertEqual(check.call_args.args[0]['event'], 'after_tool')
                    self.assertEqual(check.call_args.args[0]['tool'].get('exit_code'), 1 if error == 'exit status 1' else None)
                state = session.load(sid)
                self.assertFalse(state['did_work'])
                self.assertFalse(state['touched_todo'])
                pending = '\n'.join(state['pending'])
                self.assertIn('due must be a valid YYYY-MM-DD date', pending)
                self.assertIn('[example-rule] Inspect the result', pending)

    def test_subagent_work_and_wait_belong_to_the_parent_dispatch_turn(self):
        from agentkit import session

        self.govern()
        path = self.project / 'notes.md'
        path.write_text('Build notes')
        reply = "Once the build finishes, I'll check the logs."
        cases = (('claude', 'Write', {'file_path': str(path)}, 'did_work'),
                 ('claude', 'Monitor', {'command': 'tail -f build.log'}, 'background_wait'),
                 ('codex', 'apply_patch', {'input': f'*** Add File: {path}'}, 'did_work'),
                 ('codex', 'exec_command', {'cmd': 'gh run watch 12'}, 'background_wait'))
        for i, (harness, tool, args, flag) in enumerate(cases):
            with self.subTest(harness=harness, tool=tool):
                sid = f'subagent-work-{i}'
                parent_turn = {'turn_id': 't-1'} if harness == 'codex' else {}
                child_turn = {'turn_id': 'child-turn'} if harness == 'codex' else {}
                start = self.claude('UserPromptSubmit', sid, prompt='Check the build', **parent_turn)
                stop = self.claude('Stop', sid, last_assistant_message=reply, **parent_turn)
                dispatch = self.claude('SubagentStart', sid, agent_id='worker', **parent_turn)
                post = self.claude('PostToolUse', sid, agent_id='worker', tool_name=tool, tool_input=args, **child_turn)

                self.run_hook(harness, start)
                self.run_hook(harness, dispatch)
                self.run_hook(harness, post)
                self.assertTrue(session.load((sid, 'worker'))[flag])
                self.assertTrue(session.load(sid)[flag])
                self.assertEqual(self.run_hook(harness, stop), ('', '', 0))

                self.run_hook(harness, dict(dispatch, agent_id='late-worker'))
                if harness == 'codex':
                    start['turn_id'] = stop['turn_id'] = 't-2'
                self.run_hook(harness, start)
                self.run_hook(harness, dict(post, agent_id='late-worker'))
                self.assertTrue(session.load((sid, 'late-worker'))[flag])
                self.assertFalse(session.load(sid)[flag])
                out, err, _ = self.run_hook(harness, stop)
                self.assertIn('AK-promise-todo', out + err)

                if harness == 'codex':
                    start['turn_id'] = dispatch['turn_id'] = 't-3'
                self.run_hook(harness, start)
                self.run_hook(harness, dispatch)
                self.run_hook(harness, post)  # a worker can report new work after being dispatched again
                self.assertTrue(session.load(sid)[flag])

    def test_codex_question_tools_survive_a_same_turn_followup(self):
        from agentkit import session

        self.govern()
        reply = 'Would you like me to review the logs?'
        for tool, response in (('request_user_input_async', '{"accepted":true}'),
                               ('request_user_input', {'answers': {'review': ['Review the logs']}})):
            with self.subTest(tool=tool):
                self.run_hook('codex', self.claude('UserPromptSubmit', tool, turn_id='t-1', prompt='Check the build'))
                self.run_hook('codex', self.claude('PostToolUse', tool, turn_id='t-1', tool_name=tool, tool_input={},
                                                 tool_response=response))
                self.run_hook('codex', self.claude('UserPromptSubmit', tool, turn_id='t-1', prompt='也列出目标平台'))
                out, err, code = self.run_hook('codex', self.claude('Stop', tool, turn_id='t-1', last_assistant_message=reply))
                self.assertEqual((out, err, code), ('', '', 0))
                state = session.load(tool)
                self.assertTrue(state['asked_user'])
                self.assertEqual([a['text'] for a in state.get('answers', [])],
                                 ['Review the logs'] if tool == 'request_user_input' else [])

                out, err, code = self.run_hook('codex', self.claude('Stop', tool, turn_id='t-2', last_assistant_message=reply))
                self.assertEqual(code, 0, err)
                feedback = json.loads(out)['reason']
                self.assertIn('AK-dangling-question', feedback)
                self.assertIn('request_user_input_async / request_user_input', feedback)
                self.assertNotIn('AskUserQuestion', feedback)

    def test_allowed_question_is_recorded_without_a_post_tool_event(self):
        from unittest.mock import patch
        from agentkit import rules, session

        self.govern()
        cases = (('claude', 'AskUserQuestion'), ('codex', 'request_user_input'),
                 ('codex', 'request_user_input_async'))
        for harness, tool in cases:
            with self.subTest(harness=harness, tool=tool):
                start = self.claude('UserPromptSubmit', tool, turn_id='t-1', prompt='Check the build')
                call = self.claude('PreToolUse', tool, turn_id='t-1', tool_name=tool, tool_input={})
                stop = self.claude('Stop', tool, turn_id='t-1', last_assistant_message='Want me to check?')
                self.run_hook(harness, start)
                with patch.object(rules, 'run', return_value=([('test-rule', 'Call refused')], [], [])):
                    out, err, _ = self.run_hook(harness, call)
                self.assertIn('Call refused', out + err)
                self.assertFalse(session.load(tool)['asked_user'])

                self.assertEqual(self.run_hook(harness, call), ('', '', 0))
                self.assertTrue(session.load(tool)['asked_user'])
                self.assertFalse(session.load(tool).get('answers'))
                self.assertEqual(self.run_hook(harness, stop), ('', '', 0))

    def test_claude_subagent_questions_cannot_exempt_the_parent_stop(self):
        from agentkit import session

        self.govern()
        for event in ('PreToolUse', 'PostToolUse', 'PostToolUseFailure'):
            with self.subTest(event=event):
                self.run_hook('claude', self.claude('UserPromptSubmit', prompt='Check the build'))
                parent = session.load('s1')
                payload = self.claude(event, agent_id=event, tool_name='AskUserQuestion', tool_input={},
                                      tool_response={'answers': {'Check the build?': 'Check it'}})
                self.assertEqual(self.run_hook('claude', payload), ('', '', 0))
                child = session.load(('s1', event))
                self.assertTrue(child['asked_user'])
                self.assertEqual([a['text'] for a in child.get('answers', [])],
                                 ['Check it'] if event == 'PostToolUse' else [])
                self.assertEqual(session.load('s1'), parent)
                _, err, code = self.run_hook('claude', self.claude('Stop', last_assistant_message='Want me to check?'))
                self.assertEqual(code, 2, err)
                self.assertIn('AK-dangling-question', err)

    def test_codex_stop_deduplication_uses_turn_ids_and_isolates_subagents(self):
        from agentkit import session

        self.govern()
        self.run_hook('codex', self.claude('UserPromptSubmit', turn_id='t-1', prompt='Check the build'))
        reply = "Once the build finishes, I'll check the logs.\n\nRun `make test`.\n\nWant me to check?"
        stop = self.claude('Stop', turn_id='t-1', last_assistant_message=reply)
        out, err, code = self.run_hook('codex', stop)
        self.assertEqual(code, 0, err)
        first = json.loads(out)['reason']
        for rule in ('AK-promise-todo', 'AK-dangling-question', 'AK-run-it-yourself'):
            self.assertIn(rule, first)
        start = session.load('s1')['turn_start']

        self.run_hook('codex', self.claude('UserPromptSubmit', turn_id='t-1', prompt='也列出目标平台'))
        parent = session.load('s1')
        self.assertEqual(parent['turn_start'], start)
        self.assertEqual([p['text'] for p in parent['prompts']], ['Check the build', '也列出目标平台'])

        child = {'agent_id': 'worker', 'turn_id': 'child-turn'}
        self.run_hook('codex', self.claude('UserPromptSubmit', **child, prompt='Read the worker log'))
        self.run_hook('codex', self.claude('PostToolUse', **child, tool_name='request_user_input_async', tool_input={}))
        self.run_hook('codex', dict(stop, **child))
        self.assertTrue(session.load(('s1', 'worker'))['asked_user'])
        self.assertEqual(session.load('s1'), parent)

        self.assertEqual(self.run_hook('codex', dict(stop, stop_hook_active=True)), ('', '', 0))
        self.run_hook('codex', self.claude('UserPromptSubmit', turn_id='t-2', prompt='也列出目标平台'))
        out, _, _ = self.run_hook('codex', dict(stop, turn_id='t-2'))
        self.assertEqual(json.loads(out)['reason'], first)

    def test_codex_subagent_todo_writes_belong_to_the_dispatch_turn(self):
        from agentkit import session, todo

        self.govern()
        path = todo.file_of(f'dir:{self.project.resolve()}')
        reply = "Once the build finishes, I'll check the logs."
        for tool in ('apply_patch', 'Bash'):
            with self.subTest(tool=tool):
                sid = f'session-{tool}'
                self.run_hook('codex', self.claude('UserPromptSubmit', sid, turn_id='t-1', prompt='Check the build'))
                start = self.claude('SubagentStart', sid, turn_id='t-1', agent_id='worker')
                self.run_hook('codex', start)
                inp = {'input': f'*** Begin Patch\n*** Update File: {path}\n*** End Patch'} if tool == 'apply_patch' else {
                    'command': f'touch "{path}"'}
                call = self.claude('PreToolUse', sid, turn_id='child-turn', agent_id='worker', tool_name=tool, tool_input=inp)
                self.assertEqual(self.run_hook('codex', call), ('', '', 0))
                path.write_text('- [ ] Check the logs\n  due:\n')
                post = dict(call, hook_event_name='PostToolUse')
                out, _, _ = self.run_hook('codex', post)
                self.assertIn('due must be a valid YYYY-MM-DD date', json.loads(out)['reason'])
                self.assertFalse(session.load(sid)['touched_todo'])

                self.run_hook('codex', call)
                path.write_text('- [ ] Check the logs\n  waiting: user\n')
                self.assertEqual(self.run_hook('codex', post), ('', '', 0))
                self.assertTrue(session.load(sid)['touched_todo'])
                stop = self.claude('Stop', sid, turn_id='t-1', last_assistant_message=reply)
                self.assertEqual(self.run_hook('codex', stop), ('', '', 0))

                self.run_hook('codex', dict(start, agent_id='late-worker'))
                self.run_hook('codex', self.claude('UserPromptSubmit', sid, turn_id='t-2', prompt='Check the next build'))
                self.run_hook('codex', dict(call, agent_id='late-worker'))
                path.write_text('- [ ] Check the archived logs\n  waiting: user\n')
                self.assertEqual(self.run_hook('codex', dict(post, agent_id='late-worker')), ('', '', 0))
                self.assertTrue(session.load((sid, 'late-worker'))['touched_todo'])
                self.assertFalse(session.load(sid)['touched_todo'])
                out, _, _ = self.run_hook('codex', dict(stop, turn_id='t-2'))
                self.assertIn('AK-promise-todo', json.loads(out)['reason'])

    def test_subagent_stop_archives_only_the_subagent_journal(self):
        from agentkit import journal, session, store

        self.govern()
        hooks = json.loads((REPO / 'plugins' / 'codex' / 'hooks.json').read_text())['hooks']
        for name in ('SubagentStart', 'SubagentStop'):
            self.assertIn('hook --harness codex', hooks[name][0]['hooks'][0]['command'])

        for harness in ('codex', 'claude'):
            with self.subTest(harness=harness):
                sid = f'{harness}-session'
                self.run_hook(harness, self.claude('UserPromptSubmit', sid, turn_id='t-1', prompt='Check the build'))
                parent_journal = session.load(sid)['j']
                self.run_hook(harness, self.claude('SubagentStart', sid, turn_id='t-1', agent_id='worker'))
                path = self.project / 'output.txt'
                path.write_text('Build passed.\n')
                self.run_hook(harness, self.claude('PostToolUse', sid, turn_id='child-turn', agent_id='worker',
                                                  tool_name='Write', tool_input={'file_path': str(path)}))
                self.assertIn('j', session.load((sid, 'worker')))
                parent = session.load(sid)
                self.assertTrue(parent['did_work'])
                self.assertEqual(parent['j'], parent_journal)

                stop = self.claude('SubagentStop', sid, turn_id='t-1', agent_id='worker', agent_transcript_path='worker.jsonl',
                                   last_assistant_message='Build passed. Want me to check?')
                self.assertEqual(self.run_hook(harness, dict(stop, agent_id=None)), ('', '', 0))
                for _ in range(2):
                    self.assertEqual(self.run_hook(harness, stop), ('', '', 0))
                self.assertNotIn('j', session.load((sid, 'worker')))
                self.assertEqual(session.load(sid), parent)
                records = [record for record in journal.records(store.today()) if record['session'] == sid]
                self.assertEqual(len(records), 1)
                record = records[0]
                self.assertEqual((record['status'], record['transcript'], record['reply'], record['writes']),
                                 ('done', 'worker.jsonl', 'Build passed. Want me to check?', ['output.txt']))

    def test_dangling_question_feedback_names_the_clients_question_tool(self):
        from agentkit import builtin, config

        for lang in ('en', 'zh'):
            config.set_config(language=lang)
            for harness, tool in (('claude', 'AskUserQuestion'), ('antigravity', 'ask_question'),
                                  ('codex', 'request_user_input_async / request_user_input')):
                with self.subTest(harness=harness, lang=lang):
                    message = builtin.dangling_question({'harness': harness, 'reply': 'Want me to check?'}, {})
                    self.assertIn(tool, message)
                    if harness != 'claude':
                        self.assertNotIn('AskUserQuestion', message)

    def test_antigravity_checkpoint_counts_as_compaction(self):
        tr = self.tmp / 'transcript_full.jsonl'
        tr.write_text(json.dumps({'step_index': '1', 'type': 'USER_INPUT', 'content': 'hi'}) + '\n')
        first = self.fix(dict(load('antigravity/pre_invocation.json'), transcriptPath=str(tr)))
        out, _, _ = self.run_hook('antigravity', first)
        self.assertIn('one fact per file', out.lower())
        with open(tr, 'a') as f:
            f.write(json.dumps({'step_index': '40', 'type': 'CHECKPOINT', 'content': 'summary'}) + '\n')
        out, _, _ = self.run_hook('antigravity', dict(first, lastUserInput='next thing', invocationNum=0))
        self.assertIn('open to-dos, see', out)

    def test_codex_relative_patch_paths_are_made_absolute(self):
        from agentkit import adapters
        from agentkit.adapters import codex
        e = adapters.normalize(dict(codex.parse(load('codex/pre_tool_patch.json')), cwd=str(self.project)))
        self.assertEqual(e['tool']['paths'], [str((self.project / 'src/a.py').resolve()), str((self.project / 'docs/b.md').resolve())])

    def test_antigravity_post_tool_is_empty_and_feedback_waits(self):
        from agentkit import memory
        d = memory.global_dir()
        d.mkdir(parents=True)
        bad = d / 'bad-note.md'
        bad.write_text('no frontmatter at all\n')
        payload = self.fix(dict(load('antigravity/pre_tool.json'), hookEventName='PostToolUse',
                                toolCall={'name': 'write_to_file', 'args': {'TargetFile': str(bad), 'CodeContent': 'x'}}))
        out, _, _ = self.run_hook('antigravity', payload)
        self.assertEqual(json.loads(out), {})
        self.run_hook('antigravity', self.fix(load('antigravity/pre_invocation.json')))  # new turn
        step = self.fix(dict(load('antigravity/pre_invocation.json'), invocationNum=2, initialNumSteps=9))
        out, _, _ = self.run_hook('antigravity', step)
        self.assertEqual(json.loads(out), {})  # the feedback was delivered with the turn start above
        self.run_hook('antigravity', payload)
        out, _, _ = self.run_hook('antigravity', step)
        self.assertIn('frontmatter', json.dumps(json.loads(out), ensure_ascii=False))

    def test_cli_entry_point(self):
        code, out, err = self.cli('hook', '--harness', 'claude', input_text=json.dumps(self.fix(load('claude/pre_tool_bash.json'))))
        self.assertEqual(code, 2, err)
        self.assertIn('AK-force-push', err)
        code, out, err = self.cli('hook', '--harness', 'claude', input_text='not json')
        self.assertEqual(code, 0)


if __name__ == '__main__':
    unittest.main()
