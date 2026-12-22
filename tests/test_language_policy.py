import json
import os
from pathlib import Path
from unittest.mock import patch

from helpers import Home
from agentkit import builtin, config, dispatch, govern, i18n, install, seats, session, store


class LanguagePolicy(Home):
    def setUp(self):
        locale = patch.dict(os.environ, LC_MESSAGES='')
        locale.start()
        self.addCleanup(locale.stop)
        super().setUp()
        config.set_config(language='auto')

    def test_explicit_policy_wins_and_edits_take_effect_immediately(self):
        self.assertNotIn('language', govern.PROTECTED_KEYS)
        for policy, machine, locale in (('zh', 'auto', 'en_US'), ('zh', 'en', 'en_US'), ('en', 'zh', 'zh_CN')):
            with self.subTest(policy=policy, machine=machine):
                os.environ['LANG'] = locale + '.UTF-8'
                config.set_config(language=machine)
                self.policy(language=policy)
                self.assertEqual(config.policy()['language'], policy)
                self.assertEqual(config.language(), policy)
                self.assertEqual(config.policy_warnings(), [])
        path = store.path('policy.json')
        before = path.stat()
        store.write_json(path, {'language': 'zh'})
        os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
        with patch.object(config, 'policy', side_effect=AssertionError), patch.object(i18n, 't', side_effect=AssertionError):
            self.assertEqual(config.language(), 'zh')

    def test_fallback_to_machine_then_locale(self):
        for values in ({}, {'language': ''}, {'language': 'auto'}, {'language': 'fr'}):
            with self.subTest(values=values):
                self.policy(**values)
                config.set_config(language='zh')
                self.assertEqual(config.language(), 'zh')
                config.set_config(language='en')
                with patch.dict(os.environ, LC_ALL='zh_CN.UTF-8'):
                    self.assertEqual(config.language(), 'en')
                for machine in ('auto', '', 'fr', True, ['zh']):
                    config.set_config(language=machine)
                    with patch.dict(os.environ, LC_ALL='C', LC_MESSAGES='zh_TW.UTF-8', LANG='en_US.UTF-8'):
                        self.assertEqual(config.language(), 'en')
                        os.environ['LC_ALL'] = ''
                        self.assertEqual(config.language(), 'zh')
                        os.environ['LC_MESSAGES'] = ''
                        self.assertEqual(config.language(), 'en')
                        os.environ['LANG'] = 'ZH_CN.UTF-8'
                        self.assertEqual(config.language(), 'zh')
                        os.environ['LANG'] = ''
                        self.assertEqual(config.language(), 'en')

    def test_preview_uses_only_preview_policy(self):
        self.policy(language='zh')
        live = store.path('policy.json').read_bytes()
        preview = self.project / 'policy.json'
        with patch.dict(config.PREVIEW, dir=str(self.project)), \
                patch.object(config, 'committed_policy', side_effect=AssertionError), \
                patch.object(i18n, 't', side_effect=AssertionError):
            self.assertEqual(config.language(), 'en')
            store.write_json(preview, {'language': 'zh'})
            self.assertEqual(config.language(), 'zh')
            preview.write_text('{')
            self.assertEqual(config.language(), 'en')
            store.write_json(self.project / 'config.json', {'language': 'zh'})
            store.write_json(preview, {'language': 'en'})
            self.assertEqual(config.language(), 'en')
        self.assertEqual(store.path('policy.json').read_bytes(), live)
        self.assertEqual(config.language(), 'zh')

    def test_invalid_language_warns_without_recursion(self):
        for value in ('fr', 123, True, None, ['zh'], {'language': 'en'}):
            with self.subTest(value=value):
                self.policy(language=value)
                self.assertEqual(config.policy()['language'], '')
                self.assertEqual(config.language(), 'en')
                self.assertEqual(config.policy_warnings(), [
                    i18n.t('policy.bad-override', key='language', field='language', expected='one of "", auto, zh, en')])

    def test_broken_preview_never_loads_live_policy_or_adoption_plan(self):
        self.policy(language='zh', strict=True, adopt={'checks': ['check-live']})
        store.ensure_repo()
        store.commit('policy baseline', 'test', [store.path('policy.json')])
        self.assertTrue(config.committed_policy()['strict'])
        self.assertIn('adopt', install.plan([]))
        for failure in ('malformed', 'unreadable'):
            profile = self.project / failure
            profile.mkdir()
            path = profile / 'policy.json'
            if failure == 'malformed':
                path.write_text('{')
            else:
                path.mkdir()
            with self.subTest(failure=failure), patch.dict(config.PREVIEW, dir=str(profile)), \
                    patch.object(config, 'committed_policy', side_effect=AssertionError):
                self.assertEqual(config.language(), 'en')
                self.assertEqual(config.policy()['language'], '')
                self.assertFalse(config.policy()['strict'])
                warning, = config.policy_warnings()
                self.assertIn('policy.json', warning)
                self.assertNotIn('last committed', warning)
                plan = install.plan([])
                self.assertEqual(plan['language'], 'en')
                self.assertNotIn('adopt', plan)
        self.assertEqual(config.language(), 'zh')
        self.assertTrue(config.policy()['strict'])

    def test_missing_and_unreadable_policy(self):
        path = store.path('policy.json')
        with patch.object(config, 'committed_policy', return_value={'language': 'zh'}) as committed:
            self.assertEqual(config.language(), 'en')
            committed.assert_not_called()
            path.write_text('{')
            self.assertEqual(config.policy()['language'], 'zh')
            self.assertEqual(config.language(), 'zh')
            warning, = config.policy_warnings()
            self.assertIn('policy.json 读取失败', warning)
            path.unlink()
            path.mkdir()
            with patch.object(i18n, 't', side_effect=AssertionError):
                self.assertEqual(config.language(), 'zh')

    def test_preview_permission_changes_invalidate_cached_policy_without_a_write(self):
        path = self.project / 'policy.json'
        store.write_json(path, {'language': 'zh', 'strict': True})
        before = path.stat()
        read_text = Path.read_text

        def read_as_user(file, *args, **kwargs):
            text = read_text(file, *args, **kwargs)
            # Privileged test runners can read a mode-000 file.
            if file == path and not file.stat().st_mode & 0o444:
                raise PermissionError('preview file is unreadable')
            return text

        with patch.dict(config.PREVIEW, dir=str(self.project)), patch.object(Path, 'read_text', read_as_user), \
                patch.object(config, 'committed_policy', side_effect=AssertionError):
            self.assertTrue(config.policy()['strict'])
            try:
                path.chmod(0)
                self.assertEqual(path.stat().st_mtime_ns, before.st_mtime_ns)
                self.assertFalse(config.policy()['strict'])
                self.assertEqual(config.policy()['language'], '')
                self.assertEqual(config.language(), 'en')
                self.assertIn('policy.json', config.policy_warnings()[0])
            finally:
                path.chmod(before.st_mode)
            self.assertTrue(config.policy()['strict'])
            self.assertEqual(config.language(), 'zh')
            self.assertEqual(config.policy_warnings(), [])

    def test_policy_language_applies_to_other_warnings(self):
        self.policy(language='zh', test_tools='[')
        self.assertEqual(config.policy()['language'], 'zh')
        warning, = config.policy_warnings()
        self.assertIn('策略项 test_tools 无效', warning)

    def test_only_user_policy_can_set_language(self):
        with patch.object(config, 'PACKS', self.tmp / 'packs'):
            settings = config.PACKS / 'sample' / 'settings.json'
            for lang, machine in (('zh', 'en'), ('en', 'zh')):
                with self.subTest(lang=lang):
                    store.write_json(settings, {'language': lang})
                    config.set_config(language=machine)
                    self.policy(packs=['sample'])
                    self.assertEqual(config.policy()['language'], '')
                    self.assertEqual(config.language(), machine)
                    self.assertEqual(config.policy_warnings(), [
                        i18n.t('policy.user-only', pack='sample', key='language')])

    def test_reply_language_exempts_subagents_only(self):
        self.policy(language='zh')
        event = dict(reply='The requested changes have been implemented and verified successfully.')
        self.assertTrue(builtin.reply_language(event, {}))
        self.assertIsNone(builtin.reply_language(dict(event, is_subagent=True), {}))
        self.assertIsNone(builtin.reply_language(event, dict(is_subagent=True)))

    def test_antigravity_stop_language_for_parent_and_subagents(self):
        self.policy(language='zh')
        seats.set_governance('name:control')
        seats.admit('name:control', session_id='control')
        tr = self.tmp / 'transcript.jsonl'
        tr.write_text('{"type":"PLANNER_RESPONSE","content":"All requested checks have passed successfully."}\n')
        payload = dict(hookEventName='Stop', cwd=str(self.project), transcriptPath=str(tr))
        for child in (dict(conversationId='child', rootConversationId='control'),
                      dict(conversationId='worker', isSubagent=True)):
            with self.subTest(child=child):
                self.assertEqual(self.run_hook('antigravity', dict(payload, **child)), ('{}', '', 0))
        out, _, _ = self.run_hook('antigravity', dict(payload, conversationId='control', rootConversationId='control'))
        self.assertIn('[AK-reply-language]', json.loads(out)['reason'])

    def test_background_wakeup_does_not_inherit_request_for_english(self):
        self.policy(language='zh')
        seats.set_governance('name:control')
        seats.admit('name:control', session_id='control')
        tr = self.tmp / 'transcript.jsonl'
        tr.write_text('{"type":"USER_INPUT","step_index":0,"content":"reply in English"}\n')
        payload = dict(conversationId='control', cwd=str(self.project), lastUserInput='reply in English',
                       transcriptPath=str(tr), invocationNum=0)
        for auto in (False, True):
            self.run_hook('antigravity', dict(payload, hookEventName='PreInvocation'))
            with tr.open('a') as f:
                f.write('{"type":"PLANNER_RESPONSE","content":"All requested checks have passed successfully."}\n')
            out, _, _ = self.run_hook('antigravity', dict(payload, hookEventName='Stop'))
            if auto:
                self.assertIn('[AK-reply-language]', json.loads(out)['reason'])
            else:
                self.assertEqual(out, '{}')
        blocked = session.load('control')
        self.assertTrue(blocked['continuing'])
        with tr.open('a') as f:
            f.write('{"type":"USER_INPUT","step_index":3,"content":"reply in English"}\n')
        self.run_hook('antigravity', dict(payload, hookEventName='PreInvocation'))
        state = session.load('control')
        self.assertNotEqual(state['turn_start'], blocked['turn_start'])
        self.assertEqual((state['prompt'], state['last_user_input_step']), ('reply in English', '3'))
        self.assertNotIn('bg_wakeup_pending_step', state)
        self.assertFalse(state['j']['auto'])
        self.assertEqual(state['stop_blocked'], [])
        with tr.open('a') as f:
            f.write('{"type":"PLANNER_RESPONSE","content":"All requested checks have passed successfully."}\n')
        self.assertEqual(self.run_hook('antigravity', dict(payload, hookEventName='Stop')), ('{}', '', 0))

    def test_external_wakeup_does_not_inherit_request_for_english(self):
        self.policy(language='zh')
        seats.set_governance('name:control')
        seats.admit('name:control', session_id='control')
        transcript = self.tmp / 'transcript.jsonl'
        payload = dict(conversationId='control', cwd=str(self.project), lastUserInput='reply in English',
                       transcriptPath=str(transcript))
        dispatch.record_external_wakeup('control', 'Check the inbox')
        self.run_hook('antigravity', dict(payload, hookEventName='PreInvocation', invocationNum=0))
        state = session.load('control')
        self.assertGreater(state['turn_start'], 0)
        self.assertEqual(state['prompt'], '')
        reply = 'The requested changes have been implemented and verified successfully.'
        transcript.write_text('{"type":"SYSTEM_MESSAGE","step_index":7,"content":"[Message] content=Check the inbox"}\n'
                              + json.dumps(dict(type='PLANNER_RESPONSE', content=reply)) + '\n')
        out, _, _ = self.run_hook('antigravity', dict(payload, hookEventName='Stop'))
        result = json.loads(out)
        self.assertEqual(result.get('decision'), 'continue')
        self.assertIn('[AK-reply-language]', result['reason'])
        self.assertIn('请用中文重写', result['reason'])
        blocked = session.load('control')
        self.assertEqual(blocked['last_external_step'], '7')
        self.run_hook('antigravity', dict(payload, hookEventName='PreInvocation', invocationNum=0))
        continued = session.load('control')
        self.assertEqual(continued['turn_start'], state['turn_start'])
        self.assertEqual(continued['stop_blocked'], ['AK-reply-language'])
        self.assertEqual(continued['j']['prompt'], 'Check the inbox')

    def test_desktop_second_external_message_flushed_at_blocked_stop(self):
        self.policy(language='zh')
        seats.set_governance('name:control')
        seats.admit('name:control', session_id='control')
        tr = self.tmp / 'transcript.jsonl'
        tr.write_text('{"type":"SYSTEM_MESSAGE","step_index":2,"content":"[Message] content=First"}\n')
        payload = dict(hookEventName='PreInvocation', conversationId='control', cwd=str(self.project),
                       lastUserInput='Check the build', invocationNum=0, transcriptPath=str(tr))
        stop = dict(payload, hookEventName='Stop')
        self.run_hook('antigravity', payload)
        self.assertEqual(self.run_hook('antigravity', stop), ('{}', '', 0))
        dispatch.record_external_wakeup('control', 'Second')
        self.run_hook('antigravity', payload)
        state = session.load('control')
        self.assertFalse(state['external_wakeup_cli'])
        self.assertEqual((state['last_external_step'], state['j']['prompt']), ('2', 'Second'))
        with tr.open('a') as f:
            f.write('{"type":"SYSTEM_MESSAGE","step_index":7,"content":"[Message] content=Second"}\n'
                    '{"type":"PLANNER_RESPONSE","content":"All requested checks have passed successfully."}\n')
        self.assertIn('[AK-reply-language]', self.run_hook('antigravity', stop)[0])
        self.assertEqual(session.load('control')['last_external_step'], '7')
        self.run_hook('antigravity', payload)
        continued = session.load('control')
        self.assertEqual(continued['turn_start'], state['turn_start'])
        self.assertEqual(continued['stop_blocked'], ['AK-reply-language'])

    def test_technical_replies_and_explicit_english_requests(self):
        self.policy(language='zh')
        seats.set_governance('name:control')
        english = ('Received N-0123 from the reviewer. Inspected /workspace/src/engine_main.cpp and build_book.py. '
                   'All 42 tests passed with zero warnings and the replay completed.')
        code = 'print("All checks passed and the replay completed without any warnings.")'
        for prompt, reply, blocked in (
                ('检查结果', english, True),
                ('检查结果', 'Checked [engine_main.cpp](/workspace/src/engine_main.cpp) for N-0123. '
                         'All 42 tests passed with `build_book`.', True),
                ('检查结果', 'Fixed `build_book` in [src/main.py](https://example.org/src/main.py). All tests passed.', True),
                ('检查结果', 'Fixed [build_book.py](/src/build_book.py) for N-0123 and verified all tests', True),
                ('检查结果', 'All tests passed.', True),
                ('检查结果', 'OK', False),
                ('检查结果', 'python -m unittest discover -s tests', False),
                ('检查结果', f'``{code}``', False),
                ('检查结果', f'```python\n{code}\n```', False),
                ('检查结果', f'~~~python\n{code}\n~~~', False),
                ('检查结果', 'git status --short\n\n```sh\necho "All tests passed. Replay complete."\n```', False),
                ('检查结果', '已检查 [parseInputRecord](/src/util.py)、buildMessageFromRecord 和 updateRecordCache，测试通过。', False),
                ('检查结果', '已修复 N-0123，修改 /src/build_book.py 和 `build_book`。\n```python\n' + code + '\n```', False),
                ('用英文回复', english, False),
                ('reply in English', english, False)):
            with self.subTest(prompt=prompt, reply=reply):
                self.run_hook('claude', self.claude('UserPromptSubmit', prompt=prompt))
                _, err, status = self.run_hook('claude', self.claude('Stop', last_assistant_message=reply))
                self.assertEqual(status, 2 if blocked else 0, err)
                if blocked:
                    self.assertIn('[AK-reply-language]', err)
                    self.assertIn('请用中文重写', err)

    def test_plain_command_lines_are_not_english_prose(self):
        self.policy(language='zh')
        for line in (
                'npm run build && npm run test',
                'python -m unittest discover -s tests -t .',
                'kubectl get pods -n default -o wide',
                'docker compose logs --tail 50 api worker',
                'python -m unittest discover -s tests',
                'kubectl get pods | grep Running | sort | head -n 10',
                'CI=true NODE_ENV=test npm run integration',
                'PYTHONPATH=tests python3 -m unittest tests/test_language_policy.py',
                'uv run python -m pytest -q tests',
                'poetry run python -m unittest discover -s tests -t .',
                'go test ./... -run TestCheckout -count 1 -v',
                'make clean build lint test',
                'git show HEAD --format=fuller --stat',
                'report-tool --include passed failed',
                'report-tool --output summary --format json --include passed failed',
                'echo "All tests have passed and the replay completed successfully"',
                'printf "%s" the service is healthy',
                'git log --grep "failed because the database was unavailable"',
                'python -c "print(\'All tests passed. Good job\')"',
                'node -e "console.log(\'the service is healthy\')"',
                'npm run build\nnpm run test\ngit status --short',
                'make clean\nmake build\nmake test',
                'docker compose logs \\\n  --tail 50 api worker | grep ready',
                '$ git log --oneline | head -n 5',
                'OK', 'Done', '收到 N-0729，Done.', '已同步 CI',
                '已更新 [文档](https://example.org/a(b)?section=installation&version=latest&format=html)。'):
            with self.subTest(line=line):
                self.assertIsNone(builtin.reply_language({'reply': line}, {'state': {'prompt': ''}}))

    def test_chinese_technical_updates_are_not_english_sentences(self):
        self.policy(language='zh')
        for reply in (
                '已更新 GitHub Actions 和 TypeScript。',
                '已通过 GitHub Actions、TypeScript 检查。',
                '已运行 npm run build 和 npm run test。',
                '已执行 kubectl get pods -n default -o wide。',
                '已修复 __getattr__、__setattr__ 和 __delattr__。',
                '已更新 _parse、_validate 和 _normalize。'):
            with self.subTest(reply=reply):
                self.assertIsNone(builtin.reply_language({'reply': reply}, {'state': {'prompt': ''}}))
        self.assertEqual(builtin.language_prose('__getattr__ _parse _validate _private_').strip(), '')

    def test_english_status_reports_survive_formatting_and_command_lines(self):
        self.policy(language='zh')
        for reply in (
                'All tests passed for src/main.py.',
                'All tests passed for `src/main.py`.',
                'All tests passed for build_book.py.',
                '**All tests passed.**', '*All tests passed.*', '_All tests passed._', '__All tests passed.__',
                '“All tests passed.”', '"All tests passed."',
                '「All tests passed.」', '『All tests passed.』',
                '收到 N-0729. Implemented and verified.',
                '好。The requested change has been verified.',
                '已修复。All tests passed and the build succeeded online.',
                'Updated GitHub Actions and TypeScript dependencies',
                'npm run build && npm run test\nAll tests passed.',
                'npm run test passed and all checks succeeded',
                'CI=true was set and all checks completed successfully.',
                '$ npm test failed because a required dependency was missing.',
                'git status shows there are no uncommitted changes',
                'pytest -q failed because the required database was unavailable',
                'docker compose logs show that the service is healthy',
                'pytest -q failed during integration testing',
                '$ npm test failed because a required dependency was missing',
                'if the tests pass I will send the result',
                'for the first time all tests are passing',
                'make sure all tests pass before continuing',
                'docker compose logs reported a deployment failure.',
                'The build passed with --verbose and all checks completed successfully.'):
            with self.subTest(reply=reply):
                self.assertEqual(builtin.reply_language({'reply': reply}, {'state': {'prompt': ''}}),
                                 i18n.t('rule.reply-language'))
