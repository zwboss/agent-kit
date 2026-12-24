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

    def claude_artifact_hook(self, event, **data):
        payload = self.claude(event, **data)
        return self.cli('hook', '--harness', 'claude', input_text=json.dumps(payload))

    def publish_artifact(self, **tool_input):
        return self.claude_artifact_hook('PreToolUse', tool_name='Artifact', tool_input=tool_input)

    def test_claude_diagram_title_and_filename_block_once_per_file_per_turn(self):
        self.claude_artifact_hook('UserPromptSubmit', prompt='画出系统设计。')
        result = self.publish_artifact(file_path='overview.html', title='系统架构图')
        self.assertEqual(result[0], 2, result)
        for hint in ('AK-diagram-as-image', 'PNG', 'SVG', 'SendUserFile',
                     '`sips -s format png x.svg --out x.png`', 'marker', 'polygon'):
            self.assertIn(hint, result[2])
        result = self.publish_artifact(file_path='overview.html', title='系统架构图', action='update')
        self.assertEqual(result, (0, '', ''))
        result = self.publish_artifact(file_path=str(self.project / 'overview.html'), title='New Architecture',
                                       action='publish')
        self.assertEqual(result, (0, '', ''))
        self.assertEqual(self.publish_artifact(file_path='architecture.html', title='Overview', action='publish')[0], 2)
        self.claude_artifact_hook('UserPromptSubmit', prompt='画出系统设计。')
        result = self.publish_artifact(file_path='overview.html', title='系统架构图')
        self.assertEqual(result[0], 2, result)

    def test_claude_diagram_names_skip_broad_title_and_filename_matches(self):
        for name, title, expected in (
                ('overview.html', '系统架构', 2),
                ('request_flow_chart.html', 'Overview', 2),
                ('sequence.html', 'Sequence diagram', 2),
                ('cash.html', 'Cash flow report', 0),
                ('workflow.html', '工作流程说明', 0),
                ('books.html', '图书清单', 0),
                ('usage.html', 'Stack Overflow Usage', 0),
                ('cash-flow-report.html', 'Overview', 0),
                ('architectures.html', 'Diagramming library', 0)):
            with self.subTest(name=name, title=title):
                (self.project / name).write_text('<p>Quarterly results.</p>' * 20, encoding='utf-8')
                result = self.publish_artifact(file_path=name, title=title)
                self.assertEqual(result[0], expected, result)
                self.assertEqual('AK-diagram-as-image' in result[2], expected == 2)

    def test_claude_diagram_document_titles_defer_to_html_content(self):
        report = '<h1>Overview</h1><p>Reference material for project maintainers.</p>'
        drawing = '<h1>Overview</h1><svg width="800" height="400"><rect width="100" height="100"/></svg>'
        for name, title, body, expected in (
                ('records.html', 'Architecture Decision Records', report, 0),
                ('overview.html', '系统架构说明', report, 0),
                ('summary.html', '系统架构指南', report, 0),
                ('decisions.html', '系统架构决策记录', report, 0),
                ('reference.html', 'Diagram API Reference', report, 0),
                ('architecture-decision-records.html', 'Overview', report, 0),
                ('diagram_api_reference.html', 'Overview', report, 0),
                ('overview-figure.html', '系统架构说明', drawing, 2),
                ('figure.html', '架构图说明', report, 2),
                ('sequence.html', 'Sequence diagram guide', report, 2)):
            with self.subTest(name=name, title=title):
                (self.project / name).write_text(body, encoding='utf-8')
                result = self.publish_artifact(file_path=name, title=title)
                self.assertEqual(result[0], expected, result)
                self.assertEqual('AK-diagram-as-image' in result[2], expected == 2)

    def test_claude_diagram_body_and_report_through_hook(self):
        from agentkit.builtin import DIAGRAM_HTML_MAX_BYTES

        labels = ''.join(f'<text>Service {number} API</text>' for number in range(1, 18))
        svg = f'<svg viewBox="0 0 100 100"><rect width="100" height="100"/>{labels}</svg>'
        long_copy = 'Overview of the quarterly results. ' * 20
        diagram = (f'<html><head><title>{long_copy}</title></head><body>Overview'
                   f'<script>const description = "{long_copy}";</script><style>/* {long_copy} */</style>'
                   f'{svg}</body></html>')
        for name, body, expected in (
                ('overview.html', diagram, 2),
                ('sketch.HTM', f'<!doctype html>{svg}', 2),
                ('implicit-head.html', f'<!doctype html><head><title>Overview</title><body><h1>Overview</h1>{svg}</body>', 2),
                ('report.html', f'<html><body>{long_copy}{svg}</body></html>', 0),
                ('details.html', f'<body>{svg}{svg}</body>', 0),
                ('dashboard.html', f'<h1>Revenue</h1><p>Q4 · $3.2M · +12%</p>{svg}', 0),
                ('cards.html', f'{svg}<aside><div>Revenue 3M</div><div>Growth 12%</div></aside>', 0),
                ('metrics.html', f'{svg}<section class="metrics"><span>Users 20</span><span>Growth 2%</span></section>', 0),
                ('icon.html', '<h1>Status</h1><svg width="24" height="24"><path d="M0 0"/></svg>', 0),
                ('icon-style.html', '<h1>Status</h1><svg style="width: 1em; height: 1em"><circle r="6"/></svg>', 0),
                ('decorative.html', f'<small>{svg}</small><h1>Incident Report</h1>', 0),
                ('usage.md', f'Use this example:\n\n```html\n{svg}\n```', 0),
                ('large.html', f'<body>{svg}<!--{" " * DIAGRAM_HTML_MAX_BYTES}--></body>', 0)):
            with self.subTest(name=name):
                (self.project / name).write_text(body, encoding='utf-8')
                result = self.publish_artifact(file_path=name, title='Summary', action='publish')
                self.assertEqual(result[0], expected, result)
                self.assertEqual('AK-diagram-as-image' in result[2], expected == 2)
        self.assertEqual(self.publish_artifact(file_path='missing.html', title='Summary'), (0, '', ''))

    def test_claude_diagram_page_request_checks_the_current_user_prompt(self):
        for prompt, expected in (
                ('请把架构图做成网页。', 0),
                ('做成页面。', 0),
                ('请做一个展示系统架构的网页。', 0),
                ('Please make it a web page.', 0),
                ('Please build a website for the diagram.', 0),
                ('Can you create an interactive web page for this diagram?', 0),
                ('Please create a simple static site.', 0),
                ('Please publish an artifact for the diagram.', 0),
                ('Put the diagram on a web page.', 0),
                ('Show the diagram in an HTML page.', 0),
                ('请把流程图放在网页上。', 0),
                ('用网页展示流程图。', 0),
                ('Please create an artifact for the diagram.', 0),
                ('不用 PNG，做成网页。', 0),
                ('请画网站架构图。', 2),
                ('请画一张流程图，说明怎么创建网页。', 2),
                ('画个示意图说明如何把图片做成网页。', 2),
                ('Draw a flowchart to explain how to create a website.', 2),
                ('Create a diagram of a web page.', 2),
                ('请把上次做成网页的方案画成图。', 2),
                ('不要做成网页，直接发图片。', 2),
                ('不要，做成网页会很麻烦，请直接发图。', 2),
                ('No, make it a website would take too long. Send a PNG.', 2)):
            with self.subTest(prompt=prompt):
                self.claude_artifact_hook('UserPromptSubmit', prompt=prompt)
                result = self.publish_artifact(file_path='overview.html', title='系统架构图')
                self.assertEqual(result[0], expected, result)

    def test_claude_diagram_delivery_uses_the_latest_explicit_format(self):
        for prompt, expected in (
                ('The previous version was published as an artifact.', 2),
                ('Please send a PNG. The previous version was published as an artifact.', 2),
                ('请直接发 PNG。上次做成网页了。', 2),
                ('请做成网页。不，还是直接发 PNG。', 2),
                ('请做成网页，还是直接发 SVG。', 2),
                ('Please make it a web page. Please send a PNG.', 2),
                ('Please make it a web page but send me a PNG instead.', 2),
                ('Please send a PNG. Actually, create an interactive web page.', 0),
                ('请直接发 PNG。不，还是做成网页。', 0),
                ('Please make it a web page. The previous version was sent as a PNG.', 0)):
            with self.subTest(prompt=prompt):
                self.claude_artifact_hook('UserPromptSubmit', prompt=prompt)
                result = self.publish_artifact(file_path='overview.html', title='Flowchart')
                self.assertEqual(result[0], expected, result)
                self.assertEqual('AK-diagram-as-image' in result[2], expected == 2)

    def test_claude_diagram_policy_overrides_and_chinese_message(self):
        from agentkit import config

        config.set_config(language='zh')
        self.policy(patterns={'diagram_words': 'schematic', 'diagram_page_ok': ['^外部预览$']},
                    budgets={'diagram_visible_text': 0})
        self.assertEqual(self.publish_artifact(file_path='overview.html', title='系统架构图'), (0, '', ''))
        result = self.publish_artifact(file_path='overview.html', title='Schematic')
        self.assertEqual(result[0], 2, result)
        self.assertIn('直接发给用户', result[2])
        self.assertIn('请用 polygon 画箭头', result[2])
        (self.project / 'caption.html').write_text('<svg><circle r="10"/></svg>A', encoding='utf-8')
        (self.project / 'overview.html').write_text('<svg><circle r="10"/></svg> ', encoding='utf-8')
        self.assertEqual(self.publish_artifact(file_path='caption.html'), (0, '', ''))
        self.claude_artifact_hook('UserPromptSubmit', prompt='外部预览')
        self.assertEqual(self.publish_artifact(file_path='overview.html'), (0, '', ''))
        self.claude_artifact_hook('UserPromptSubmit', prompt='画图')
        self.assertEqual(self.publish_artifact(file_path='overview.html')[0], 2)
        result = self.cli('rules', 'test')
        self.assertEqual(result[0], 0, result)

    def test_claude_diagram_publish_classifies_edited_html_in_memory(self):
        page = self.project / 'update.html'
        report = '<p>Quarterly results. ' + 'Revenue rose. ' * 16 + '</p>'
        drawing = '<h1>Overview</h1><svg viewBox="0 0 20 20"><rect width="20" height="20"/></svg>'
        source = f'<body>\r\n{report}\r\n</body>'.encode()
        page.write_bytes(source)
        url = 'https://example.com/artifact/overview'
        edits = [{'old_str': f'<body>\n{report}', 'new_str': '<body>\n<!--placeholder-->'},
                 {'old_str': '<!--placeholder-->', 'new_str': drawing}]
        self.assertEqual(self.publish_artifact(file_path=page.name, title='Summary', url=url), (0, '', ''))
        result = self.publish_artifact(file_path=page.name, action='publish', title='Summary', url=url, edits=edits)
        self.assertEqual(result[0], 2, result)
        self.assertIn('AK-diagram-as-image', result[2])
        self.assertEqual(page.read_bytes(), source)

        page = self.project / 'revision.htm'
        page.write_text(drawing, encoding='utf-8')
        edits = [{'old_str': drawing, 'new_str': report}]
        self.assertEqual(self.publish_artifact(file_path=page.name, url=url, edits=edits), (0, '', ''))
        self.assertEqual(page.read_text(encoding='utf-8'), drawing)
        edits.append({'old_str': 'missing', 'new_str': drawing})
        self.assertEqual(self.publish_artifact(file_path=page.name, url=url, edits=edits), (0, '', ''))

    def test_claude_diagram_applies_size_limit_to_edited_html(self):
        from agentkit.builtin import DIAGRAM_HTML_MAX_BYTES

        drawing = '<svg><circle r="10"/></svg>'
        pad = 'x' * (DIAGRAM_HTML_MAX_BYTES - len(drawing) - len('<!---->'))
        for name, trailing, expected in (('at-limit.html', '', 2), ('over-limit.html', ' ', 0)):
            with self.subTest(name=name):
                source = f'<!--{pad}-->insert'
                (self.project / name).write_text(source, encoding='utf-8')
                edits = [{'old_str': 'insert', 'new_str': drawing + trailing}]
                result = self.publish_artifact(file_path=name, edits=edits)
                self.assertEqual(result[0], expected, result)
                self.assertEqual((self.project / name).read_text(encoding='utf-8'), source)

    def test_claude_diagram_subagent_uses_parent_turn(self):
        tool_input = {'file_path': 'overview.html', 'title': 'Flowchart'}
        for prompt, expected in (('Please make it as a web page.', 0), ('Draw the diagram.', 2)):
            self.claude_artifact_hook('UserPromptSubmit', prompt=prompt)
            self.claude_artifact_hook('SubagentStart', agent_id='worker')
            result = self.claude_artifact_hook('PreToolUse', agent_id='worker', tool_name='Artifact',
                                              tool_input=tool_input)
            self.assertEqual(result[0], expected, result)
            self.assertEqual(self.publish_artifact(**tool_input), (0, '', ''))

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

    def test_antigravity_last_user_input_step(self):
        from agentkit.adapters.antigravity import last_user_input_step, last_user_input_step_and_text, user_input_tail

        tr = self.tmp / 'transcript.jsonl'
        for path in ('', tr, self.tmp):
            self.assertEqual(last_user_input_step(path), '')
            self.assertEqual(last_user_input_step_and_text(path), ('', ''))
        for text in ('', 'broken\n[]\nnull\n', '{"type":"GENERIC"}\n'):
            tr.write_text(text)
            self.assertEqual(last_user_input_step(tr), '')
            self.assertEqual(last_user_input_step_and_text(tr), ('', ''))
            self.assertEqual(user_input_tail(tr), ('', 'GENERIC' in text))
        for fields, expected in (
                (dict(step_index=0, stepIndex=1, created_at='first'), '0:first'),
                (dict(stepIndex=0, created_at='second'), '0:second'),
                (dict(step_index=0), '0'),
                (dict(step_index=2), '2'),
                (dict(step_index='', stepIndex=0), '0'),
                (dict(step_index=None, stepIndex='4'), '4'),
                (dict(created_at='later'), 'later'),
                (dict(), '')):
            with tr.open('a') as f:
                f.write(json.dumps(dict(type='USER_INPUT', **fields)) + '\n')
                f.write('{"type":"PLANNER_RESPONSE"}\nbroken\n')
            self.assertEqual(last_user_input_step(tr), expected)
            self.assertEqual(last_user_input_step_and_text(tr), (expected, ''))
            self.assertEqual(user_input_tail(tr), (expected, False))

    def test_antigravity_user_input_text_belongs_to_latest_step(self):
        from agentkit.adapters.antigravity import last_user_input_step_and_text

        tr = self.tmp / 'transcript.jsonl'
        for content, expected in (
                ('  Check again  ', 'Check again'), ('<USER_REQUEST>Check</USER_REQUEST>', 'Check'),
                ([{'type': 'input_text', 'text': 'Next request'}], 'Next request'),
                ([{'type': 'text', 'text': 'Next request'}, {'text': None}], 'Next request'),
                ([None, {'content': '<USER_REQUEST> First'}, {'type': 'image', 'text': 'ignore'},
                  {'type': 'input_text', 'text': None, 'content': 'Second </USER_REQUEST>'}], 'First\nSecond'),
                ([{'type': 'text', 'text': 'Check'}], 'Check'), (None, ''), ('', ''), ([{'text': None}], '')):
            with self.subTest(content=content):
                tr.write_text('{"type":"USER_INPUT","step_index":9,"content":"Earlier"}\n'
                              + json.dumps(dict(type='USER_INPUT', stepIndex=0, created_at='later', content=content))
                              + '\n{"type":"SYSTEM_MESSAGE","content":"Timer fired"}\n')
                self.assertEqual(last_user_input_step_and_text(tr), ('0:later', expected))

    def test_antigravity_ended_wakeup_cannot_confirm_the_next_turn(self):
        from agentkit import session

        for sid, invocation in (('normal', 0), ('leftover', 0), ('expired', 0), ('mid-turn', 1)):
            with self.subTest(sid=sid, invocation=invocation):
                tr = self.tmp / f'{sid}.jsonl'
                tr.write_text('{"type":"SYSTEM_MESSAGE","content":"Timer fired"}\n')
                payload = dict(hookEventName='PreInvocation', conversationId=sid, cwd=str(self.project),
                               lastUserInput='First request', invocationNum=0, transcriptPath=str(tr))
                state = session.load(sid)
                state['last_user_input'] = payload['lastUserInput']
                session.save(sid, state)
                self.run_hook('antigravity', payload)
                self.assertEqual(session.load(sid)['bg_wakeup_pending_step'], '')
                self.assertEqual(self.run_hook('antigravity', dict(payload, hookEventName='Stop')), ('{}', '', 0))
                state = session.load(sid)
                self.assertNotIn('bg_wakeup_pending_step', state)
                if sid in ('leftover', 'expired'):
                    # Older saved sessions may still have a pending id after Stop or a timeout.
                    state.update(bg_wakeup_pending_step='', continuing=sid == 'expired', continuing_at=1.0)
                    session.save(sid, state)
                if invocation:
                    self.run_hook('antigravity', payload)
                    self.assertTrue(session.load(sid)['j']['auto'])
                payload['lastUserInput'] = 'Second request'
                # With no body, a leftover pending id must not confirm the provisional step either.
                old_text = '' if sid in ('leftover', 'expired') else 'First request'
                tr.write_text(json.dumps(dict(type='USER_INPUT', step_index=9, content=old_text)) + '\n')
                self.run_hook('antigravity', dict(payload, invocationNum=invocation))
                state = session.load(sid)
                self.assertTrue(state.get('user_step_unconfirmed'))
                self.assertEqual(state['prompt'], 'Second request')
                self.assertEqual(state['last_user_input_step'], '' if old_text else '9')
                if old_text:
                    self.assertEqual(state['stale_user_input_step'], '9')
                with tr.open('a') as f:
                    f.write('{"type":"USER_INPUT","step_index":12,"content":"Second request"}\n')
                if invocation == 0:
                    self.run_hook('antigravity', dict(payload, invocationNum=1))
                    self.assertEqual(session.load(sid)['last_user_input_step'], '12')
                self.run_hook('antigravity', dict(payload, hookEventName='Stop'))
                state = session.load(sid)
                self.assertEqual(state['last_user_input_step'], '12')
                self.assertNotIn('stale_user_input_step', state)
                self.assertNotIn('user_step_unconfirmed', state)
                self.run_hook('antigravity', payload)
                state = session.load(sid)
                self.assertTrue(state['j']['auto'])
                self.assertEqual((state['prompt'], state['last_user_input_step']), ('', '12'))

    def test_antigravity_external_wakeup_keeps_stale_step_until_a_matching_baseline(self):
        from agentkit import dispatch, govern, session, store

        prompt = '不对。把这个落成规范。'
        for sid, step, text in (('missing', None, ''), ('stale', 9, ''), ('different', 10, 'Other request'),
                                ('matching', 12, prompt)):
            with self.subTest(sid=sid):
                tr = self.tmp / f'{sid}.jsonl'
                if step is not None:
                    tr.write_text(json.dumps(dict(type='USER_INPUT', step_index=step, content=text)) + '\n')
                state = session.load(sid)
                state.update(last_user_input=prompt, last_user_input_step='', stale_user_input_step='9')
                session.save(sid, state)
                payload = dict(hookEventName='PreInvocation', conversationId=sid, cwd=str(self.project),
                               lastUserInput=prompt, invocationNum=0, transcriptPath=str(tr))
                dispatch.record_external_wakeup(sid, 'Check the inbox')
                self.run_hook('antigravity', payload)
                state = session.load(sid)
                self.assertEqual(state['j']['prompt'], 'Check the inbox')
                if sid == 'matching':
                    self.assertEqual(state['last_user_input_step'], '12')
                    self.assertNotIn('stale_user_input_step', state)
                    continue
                self.assertEqual(state['last_user_input_step'], '')
                self.assertEqual(state.get('stale_user_input_step'), '9')
                self.assertEqual(self.run_hook('antigravity', dict(payload, hookEventName='Stop')), ('{}', '', 0))
                tr.write_text('{"type":"USER_INPUT","step_index":9}\n')
                self.run_hook('antigravity', payload)
                state = session.load(sid)
                self.assertEqual((state['prompt'], state['j']['auto'], state['j']['flags']), ('', True, []))
                self.assertEqual(state['stale_user_input_step'], '9')
        self.assertFalse(store.read_json(store.path(*govern.ERRORS), {}).get('items'))

    def test_antigravity_repeated_text_with_new_step_is_user_input(self):
        from agentkit import journal, session, store

        tr = self.tmp / 'transcript.jsonl'
        payload = dict(conversationId='repeat', cwd=str(self.project), transcriptPath=str(tr),
                       lastUserInput='Check the build', invocationNum=0)
        for fields, expected in ((dict(step_index=0), '0'), (dict(step_index=1), '1'),
                                 (dict(step_index=1, created_at='first'), '1:first'),
                                 (dict(step_index=1, created_at='second'), '1:second')):
            with tr.open('a') as f:
                f.write(json.dumps(dict(type='USER_INPUT', content=payload['lastUserInput'], **fields)) + '\n')
            self.run_hook('antigravity', dict(payload, hookEventName='PreInvocation'))
            state = session.load('repeat')
            self.assertEqual(state['prompt'], payload['lastUserInput'])
            self.assertEqual(state['last_user_input_step'], expected)
            self.assertEqual(self.run_hook('antigravity', dict(payload, hookEventName='Stop')), ('{}', '', 0))
        self.assertEqual([r['auto'] for r in journal.records(store.today())], [False] * 4)

    def test_antigravity_refreshes_provisional_user_step_during_human_turn(self):
        from agentkit import session

        for sid, initial, middle, latest in (('upgrade', 1, 2, 2), ('empty', None, 0, 4)):
            with self.subTest(sid=sid):
                tr = self.tmp / f'{sid}.jsonl'
                tr.touch()
                payload = dict(hookEventName='PreInvocation', conversationId=sid, cwd=str(self.project),
                               lastUserInput='Check the build', invocationNum=0, transcriptPath=str(tr))

                def append(index):
                    with tr.open('a') as f:
                        f.write(json.dumps(dict(type='USER_INPUT', step_index=index)) + '\n')

                if initial is not None:
                    state = session.load(sid)
                    state.update(sid=sid, last_user_input=payload['lastUserInput'])
                    session.save(sid, state)
                    append(initial)
                self.run_hook('antigravity', payload)
                state = session.load(sid)
                self.assertFalse(state['j']['auto'])
                self.assertTrue(state['user_step_unconfirmed'])
                self.assertEqual(state['last_user_input_step'], '' if initial is None else str(initial))
                append(middle)
                self.run_hook('antigravity', dict(payload, invocationNum=1))
                self.assertEqual(session.load(sid)['last_user_input_step'], str(middle))
                if latest != middle:
                    append(latest)
                self.run_hook('antigravity', dict(payload, hookEventName='Stop'))
                self.assertEqual(session.load(sid)['last_user_input_step'], str(latest))
                self.assertNotIn('user_step_unconfirmed', session.load(sid))
                self.run_hook('antigravity', payload)
                self.assertTrue(session.load(sid)['j']['auto'])

    def test_antigravity_first_external_wakeup_seeds_user_step_without_replaying(self):
        from agentkit import dispatch, govern, session, store

        history = '{"type":"USER_INPUT","step_index":0}\n'
        for sid in ('initial', 'step', 'stop'):
            with self.subTest(flush=sid):
                tr = self.tmp / f'{sid}.jsonl'
                tr.write_text(history if sid == 'initial' else '')
                payload = dict(hookEventName='PreInvocation', conversationId=sid, cwd=str(self.project),
                               lastUserInput='不对。把这个落成规范。', invocationNum=0, transcriptPath=str(tr))
                dispatch.record_external_wakeup(sid, 'Check the inbox')
                out, _, _ = self.run_hook('antigravity', payload)
                self.assertNotIn('AK-norm-landing-guide', out)
                if sid != 'initial':
                    tr.write_text(history)
                if sid == 'step':
                    self.run_hook('antigravity', dict(payload, invocationNum=1))
                state = session.load(sid)
                if sid != 'stop':
                    self.assertEqual(state['last_user_input_step'], '0')
                self.assertEqual((state['prompt'], state['j']['auto'], state['j']['prompt']), ('', True, 'Check the inbox'))
                stop = dict(payload, hookEventName='Stop')
                self.assertEqual(self.run_hook('antigravity', stop), ('{}', '', 0))
                self.assertEqual(session.load(sid)['last_user_input_step'], '0')
                out, _, _ = self.run_hook('antigravity', payload)
                self.assertNotIn('AK-norm-landing-guide', out)
                state = session.load(sid)
                self.assertEqual((state['prompt'], state['j']['auto'], state['j']['prompt']), ('', True, ''))
                self.assertEqual(self.run_hook('antigravity', stop), ('{}', '', 0))
        self.assertFalse(store.read_json(store.path(*govern.ERRORS), {}).get('items'))

    def test_antigravity_latest_input_takes_precedence_over_pending_marker(self):
        from agentkit import dispatch, session

        user = dict(type='USER_INPUT', content='Check the build')
        message = dict(type='SYSTEM_MESSAGE', content='[Message] content=Check the inbox')
        for sid, tail, auto in (('human', (message, user), False), ('external', (user, message), True)):
            with self.subTest(latest=sid):
                tr = self.tmp / f'{sid}.jsonl'
                tr.write_text('{"type":"USER_INPUT","step_index":0}\n')
                payload = dict(hookEventName='PreInvocation', conversationId=sid, cwd=str(self.project),
                               lastUserInput='Check the build', invocationNum=0, transcriptPath=str(tr))
                self.run_hook('antigravity', payload)
                self.run_hook('antigravity', dict(payload, hookEventName='Stop'))
                dispatch.record_external_wakeup(sid, 'Check the inbox')
                with tr.open('a') as f:
                    for index, step in enumerate(tail, 1):
                        f.write(json.dumps(dict(step, step_index=index)) + '\n')
                self.run_hook('antigravity', payload)
                state = session.load(sid)
                self.assertEqual(state['prompt'], '' if auto else payload['lastUserInput'])
                self.assertEqual(state['j']['auto'], auto)
                self.assertEqual(state['j']['prompt'], 'Check the inbox' if auto else payload['lastUserInput'])
                self.assertEqual(state['last_external_step' if auto else 'last_user_input_step'], '2')
                self.assertIsNone(dispatch.consume_external_wakeup(sid))

    def test_antigravity_wakeup_requires_readable_steps(self):
        from agentkit import session

        tr = self.tmp / 'transcript.jsonl'
        invalid = self.tmp / 'invalid.jsonl'
        tr.write_text('{"type":"USER_INPUT","step_index":0}\n')
        for sid, path, content in (
                ('no-path', '', None), ('missing', self.tmp / 'missing', None), ('directory', self.tmp, None),
                ('empty', invalid, ''), ('broken', invalid, 'broken\n[]\n{}\n'),
                ('no-id', invalid, '{"type":"USER_INPUT"}\n')):
            with self.subTest(case=sid):
                if content is not None:
                    path.write_text(content)
                payload = dict(hookEventName='PreInvocation', conversationId=sid, cwd=str(self.project),
                               lastUserInput='Check the build', invocationNum=0, transcriptPath=str(tr))
                self.run_hook('antigravity', payload)
                # Fail open both with a known previous step and after losing it.
                for count in (2, 3):
                    self.run_hook('antigravity', dict(payload, transcriptPath=str(path)))
                    state = session.load(sid)
                    self.assertEqual(state['prompt'], payload['lastUserInput'])
                    self.assertEqual(state['last_user_input_step'], '')
                    self.assertFalse(state['j']['auto'])
                    self.assertEqual(len(state['prompts']), count)

    def test_antigravity_user_step_backfill_after_transcript_flush(self):
        from agentkit import session

        for event in ('PreInvocation', 'Stop'):
            with self.subTest(event=event):
                tr = self.tmp / f'{event}.jsonl'
                payload = dict(hookEventName='PreInvocation', conversationId=event, cwd=str(self.project),
                               lastUserInput='Check the build', invocationNum=0, transcriptPath=str(tr))
                self.run_hook('antigravity', payload)
                tr.write_text('{"type":"USER_INPUT","step_index":0}\n')
                self.run_hook('antigravity', dict(payload, hookEventName=event, invocationNum=1))
                self.assertEqual(session.load(event)['last_user_input_step'], '0')
                self.run_hook('antigravity', payload)
                self.assertTrue(session.load(event)['j']['auto'])

                payload['lastUserInput'] = 'Check again'
                self.run_hook('antigravity', payload)
                self.assertEqual(session.load(event)['last_user_input_step'], '')
                self.run_hook('antigravity', dict(payload, invocationNum=1))
                self.assertEqual(session.load(event)['last_user_input_step'], '')
                with tr.open('a') as f:
                    f.write('{"type":"USER_INPUT","step_index":2}\n')
                self.run_hook('antigravity', dict(payload, hookEventName=event, invocationNum=2))
                self.assertEqual(session.load(event)['last_user_input_step'], '2')
                self.run_hook('antigravity', payload)
                self.assertTrue(session.load(event)['j']['auto'])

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
