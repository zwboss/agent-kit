"""Contract tests: each harness's payload becomes the right unified event, and each reply uses only what the
harness accepts (Codex rejects unknown keys; Antigravity's PostToolUse must answer {})."""
import json
import unittest

from helpers import Home, load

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
        e = codex.parse(load('codex/pre_tool_patch.json'))
        self.assertEqual(e['tool']['kind'], 'write')
        self.assertEqual(e['tool']['paths'], ['src/a.py', 'docs/b.md'])
        e = codex.parse(load('codex/stop.json'))
        self.assertEqual(e['reply'], '跑完后我会再核对结果。')

    def test_antigravity_parse(self):
        from agentkit.adapters import antigravity
        e = antigravity.parse(load('antigravity/pre_tool.json'))
        self.assertEqual((e['event'], e['tool']['kind'], e['tool']['command']), ('before_tool', 'shell', 'git push --force'))
        e = antigravity.parse(load('antigravity/pre_invocation.json'))
        self.assertEqual(e['event'], 'pre_invocation')
        e = antigravity.parse({'hookEventName': 'PreToolUse', 'toolCall': {'name': 'write_to_file', 'args': {'TargetFile': '/x/y.md', 'CodeContent': 'z'}}})
        self.assertEqual((e['tool']['kind'], e['tool']['paths']), ('write', ['/x/y.md']))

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
