"""The installer in a throwaway HOME: what it asks, what it writes, and how it takes over existing files."""
import json
import os
import shutil
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from helpers import Home


class Install(Home):
    def fake_claude(self):
        h = Path(self.tmp / 'home')
        (h / '.claude').mkdir()
        (h / '.claude' / 'CLAUDE.md').write_text('# My rules\n- Reply in Chinese.\n')
        proj = h / '.claude' / 'projects' / '-tmp-proj'
        (proj / 'memory').mkdir(parents=True)
        (proj / 's.jsonl').write_text(json.dumps({'type': 'user', 'cwd': str(self.project)}) + '\n')
        (proj / 'memory' / 'deploy.md').write_text('---\nname: deploy\ndescription: Where releases go\nmetadata:\n  type: project\n---\n\nStaging first.\n')
        (proj / 'memory' / 'style.md').write_text('---\nname: style\ndescription: Code style the user wants\nmetadata:\n  type: feedback\n---\n\nAlways use tabs.\n')
        (proj / 'memory' / 'MEMORY.md').write_text('- [deploy](deploy.md)\n')

    def test_plan_asks_at_most_two_questions_and_writes_nothing(self):
        from agentkit import install, store
        p = install.plan()
        self.assertEqual([q['id'] for q in p['questions']], ['manage', 'daily'])
        self.fake_claude()
        p = install.plan()
        self.assertEqual([q['id'] for q in p['questions']], ['manage', 'daily'])
        self.assertIn('claude', p['harnesses'])
        code, out, _ = self.cli('init', '--plan')
        self.assertEqual(code, 0)
        code, out, _ = self.cli('init', '--dry-run', '--yes', '--harness', '', '--daily', 'none')
        self.assertEqual(code, 0, out)
        self.assertFalse(store.home().exists())
        code, out, _ = self.cli('init', '--yes', '--harness', '', '--daily', '25:99')
        self.assertEqual(code, 2)
        self.assertFalse(store.home().exists())

    def test_apply_fresh_writes_the_seed_norm(self):
        from agentkit import config, install, norms, store
        out = install.apply(harnesses=[], manage=True, daily='none')
        self.assertTrue((store.home() / '.git').exists())
        text = norms.global_file().read_text()
        self.assertIn('Whatever I ask of you once', text)
        self.assertNotIn('Ask the user before', text)
        self.assertEqual(config.config()['harnesses'], [])
        self.assertTrue((Path(self.tmp / 'home' / '.local' / 'bin' / 'agent-kit')).is_symlink())
        self.assertTrue(any('no scheduled job' in x for x in out))
        state = store.read_json(store.state('onboarding.json'))
        self.assertEqual(set(state), {'status', 'updated'})
        self.assertEqual(state['status'], 'pending')
        self.assertTrue(state['updated'])
        self.assertIn('agent-kit setup', out[-1])
        self.assertIn('agent-kit setup --skip', out[-1])

    def test_fresh_init_and_setup_from_unregistered_harnesses(self):
        from agentkit import seats, store

        bin_dir = self.tmp / 'bin'
        bin_dir.mkdir()
        # Exercise the installer without installing a real plugin or scheduler job.
        for name in ('codex', 'launchctl', 'systemctl', 'crontab'):
            (bin_dir / name).symlink_to(shutil.which('true'))
        for var in ('ANTIGRAVITY_CONVERSATION_ID', 'CLAUDE_CODE_SESSION_ID', 'CODEX_THREAD_ID'):
            with self.subTest(harness=var):
                home = self.tmp / var
                home.mkdir()
                data = home / '.agent-kit'
                sid = 'fresh-session'
                env = {var: sid, 'HOME': str(home), 'AGENT_KIT_HOME': str(data),
                       'PATH': str(bin_dir) + os.pathsep + os.environ['PATH']}
                code, out, err = self.cli('init', '--plan', env=env)
                self.assertEqual(code, 0, out + err)
                self.assertFalse(data.exists())
                code, out, err = self.cli('init', '--yes', '--harness', 'antigravity,codex',
                                          '--manage', '--daily', '08:00', env=env)
                self.assertEqual(code, 0, out + err)
                self.assertEqual(store.read_json(data / 'config.json')['daily'], '08:00')
                self.assertFalse((data / seats.REGISTRY).exists())
                self.assertFalse((data / 'state' / 'sessions').exists())
                for flag, expected in (('--done', 'done'), ('--skip', 'skipped'), ('--reset', 'pending')):
                    code, out, err = self.cli('setup', flag, '--json', env=env)
                    self.assertEqual(code, 0, out + err)
                    self.assertEqual(json.loads(out)['status'], expected)
                self.assertFalse((data / seats.REGISTRY).exists())
                self.assertFalse((data / 'state' / 'sessions').exists())

    def test_first_governance_uses_actual_session_transcript_before_hooks(self):
        from agentkit import seats, session

        sid = 'first-governance'
        quote = '把这个窗口设为总控窗口'
        args = ('seat', 'governance', '--name', 'CEO', '--quote', quote)
        env = {'ANTIGRAVITY_CONVERSATION_ID': sid}
        code, out, err = self.cli('init', '--yes', '--harness', 'antigravity', '--daily', 'none', env=env)
        self.assertEqual(code, 0, out + err)
        self.assertEqual(seats.registry()['seats'], {})
        self.assertFalse(session._file(sid).exists())

        transcript = self.home().parent / '.gemini' / 'antigravity' / 'brain' / sid / (
            '.system_generated/logs/transcript_full.jsonl')
        transcript.parent.mkdir(parents=True)
        now = datetime.now(timezone.utc)
        user_row = {'type': 'USER_INPUT', 'source': 'USER_EXPLICIT', 'content': '<USER_REQUEST>' + quote + '</USER_REQUEST>',
                    'created_at': now.isoformat()}
        stale_row = dict(user_row, created_at=(now - timedelta(hours=1)).isoformat())
        model_row = dict(user_row, type='PLANNER_RESPONSE', source='MODEL')
        transcript.write_text('\n'.join(map(json.dumps, (stale_row, model_row))) + '\n')
        code, out, err = self.cli(*args, env=env)
        self.assertEqual(code, 1, out + err)
        self.assertIn('quote', out)
        transcript.write_text(json.dumps(dict(user_row, content='不要' + quote)) + '\n')
        code, out, err = self.cli(*args, env=env)
        self.assertEqual(code, 1, out + err)
        self.assertIn('quote', out)
        transcript.write_text(json.dumps(user_row) + '\n')
        code, out, err = self.cli(*args, env={'ANTIGRAVITY_CONVERSATION_ID': 'unknown'})
        self.assertEqual(code, 1, out + err)
        self.assertIn('quote', out)
        for invalid in ({'CLAUDECODE': '1'}, dict(env, AGENT_KIT_EPHEMERAL='1')):
            code, out, err = self.cli(*args, env=invalid)
            self.assertEqual(code, 1, out + err)
            self.assertIn('no registered seat', err)
        self.assertFalse(session._file(sid).exists())
        self.assertFalse(session._file('unknown').exists())
        self.assertEqual(seats.registry()['seats'], {})

        code, out, err = self.cli(*args, env=env)
        self.assertEqual(code, 0, out + err)
        seat = f'dir:{self.project.resolve()}'
        reg = seats.registry()
        self.assertEqual((reg['governance'], reg['governance_sessions']), (seat, [sid]))
        self.assertEqual(reg['seats'][seat]['name'], 'CEO')
        state = session.load(sid)
        self.assertEqual((state['sid'], state['seat']), (sid, seat))
        code, out, err = self.cli('seat', 'list', env=env)
        self.assertEqual(code, 0, out + err)
        self.assertIn('CEO', out)
        code, out, err = self.cli('seat', 'new', 'ranklist-lead', '--lead', '--name', '榜单主管', env=env)
        self.assertEqual(code, 0, out + err)
        self.assertEqual(seats.registry()['seats']['name:ranklist-lead']['name'], '榜单主管')
        code, out, err = self.cli('setup', '--done', env=env)
        self.assertEqual(code, 0, out + err)

    def test_first_governance_reads_codex_and_claude_user_records(self):
        from agentkit import session

        sid = 'named-session'
        quote = 'Set this as the governance seat'
        args = ('seat', 'governance', '--quote', quote)
        stamp = datetime.now(timezone.utc).isoformat()
        for var, relative, prefix, untrusted, user in (
                ('CODEX_THREAD_ID', f'.codex/sessions/2026/11/30/rollout-fixture-{sid}.jsonl',
                 [{'type': 'session_meta', 'payload': {'id': sid}}],
                 {'type': 'response_item', 'payload': {'type': 'message', 'role': 'user',
                                                       'content': [{'type': 'input_text', 'text': quote}]}},
                 {'type': 'event_msg', 'payload': {'type': 'item_completed', 'thread_id': sid,
                                                   'item': {'type': 'UserMessage', 'content': [{'type': 'text', 'text': quote}]}}}),
                ('CLAUDE_CODE_SESSION_ID', f'.claude/projects/-fixture/{sid}.jsonl', [],
                 {'type': 'user', 'sessionId': sid, 'isMeta': True, 'message': {'content': quote}},
                 {'type': 'user', 'sessionId': sid, 'message': {'content': quote}})):
            with self.subTest(harness=var):
                home = self.tmp / var
                path = home / relative
                path.parent.mkdir(parents=True)
                env = {var: sid, 'HOME': str(home), 'AGENT_KIT_HOME': str(home / '.agent-kit'),
                       'AGENT_KIT_SEAT': 'control', 'CLAUDE_CONFIG_DIR': ''}
                rows = prefix + [dict(untrusted, timestamp=stamp)]
                path.write_text('\n'.join(map(json.dumps, rows)) + '\n')
                code, out, err = self.cli(*args, env=env)
                self.assertEqual(code, 1, out + err)
                self.assertFalse((home / '.agent-kit').exists())
                with path.open('a') as f:
                    f.write(json.dumps(dict(user, timestamp=stamp)) + '\n')
                code, out, err = self.cli(*args, env=env)
                self.assertEqual(code, 0, out + err)
                data = home / '.agent-kit'
                self.assertEqual(json.loads((data / 'seats.json').read_text())['governance'], 'name:control')
                state = json.loads((data / 'state' / 'sessions' / session._file(sid).name).read_text())
                self.assertEqual(state['seat'], 'name:control')

    def test_bootstrap_keeps_other_unauthenticated_commands_closed(self):
        from agentkit import seats

        cmds = (('init', '--yes'), ('setup', '--done'), ('setup', '--skip'), ('setup', '--reset'),
                ('seat', 'governance', '--quote', 'Set this as the governance seat'))
        always_closed = (('uninstall',), ('daily',), ('journal',), ('activity',), ('watch',),
                         ('transcript', 'CEO'), ('seat', 'new', 'spoof', '--lead'))
        for mode in ('tier0', 'strict-only', 'tier1', 'tier2'):
            if mode == 'strict-only':
                self.policy(strict=True)
            elif mode == 'tier1':
                self.policy(strict=False)
                seats.set_governance('name:control')
            elif mode == 'tier2':
                self.policy(strict=True)
            for env in ({'ANTIGRAVITY_CONVERSATION_ID': 'unknown'}, {'CLAUDECODE': '1'}):
                for args in always_closed + (cmds if mode != 'tier0' else ()):
                    with self.subTest(mode=mode, env=env, args=args):
                        code, out, err = self.cli(*args, env=env)
                        self.assertEqual(code, 1, out + err)
                        self.assertIn('no registered seat', err)

    def test_setup_reads_an_uninstalled_home_without_creating_it(self):
        code, out, err = self.cli('setup')
        self.assertEqual(code, 0, err)
        self.assertIn('agent-kit init', out)
        code, out, err = self.cli('setup', '--json')
        self.assertEqual(code, 0, err)
        report = json.loads(out)
        self.assertEqual(report['installed'], {'data_dir': str(self.home()), 'present': False, 'harnesses': []})
        self.assertEqual(report['hooks'], {})
        self.assertFalse(self.home().exists())

    def test_setup_reads_live_hook_and_seat_progress_in_english_and_chinese(self):
        from agentkit import config, hook, install, seats, store
        install.apply(harnesses=['claude', 'codex', 'antigravity'], daily='none', shells=False)
        state_file = store.state('onboarding.json')
        before = state_file.read_bytes(), state_file.stat().st_mtime_ns
        hook.heartbeat('claude', 'user_turn', 2)
        code, out, err = self.cli('setup')
        self.assertEqual(code, 0, err)
        self.assertIn('✓ Hook heartbeat received from claude', out)
        self.assertIn('→ In Codex, run `/hooks`', out)
        self.assertIn('Tier 0 · Single-window use', out)
        self.assertIn('agent-kit setup --done', out)
        self.assertIn('agent-kit seat governance --quote "..."', out)
        code, out, err = self.cli('setup', '--json')
        self.assertEqual(code, 0, err)
        report = json.loads(out)
        self.assertEqual(report['status'], 'pending')
        self.assertEqual(report['installed']['harnesses'], ['claude', 'codex', 'antigravity'])
        self.assertTrue(report['installed']['present'])
        self.assertEqual(report['hooks'], {'claude': True, 'codex': False, 'antigravity': False})
        self.assertEqual(report['tier'], 0)
        self.assertNotIn('journal', report)
        self.assertNotIn('seats', report)
        self.assertEqual((state_file.read_bytes(), state_file.stat().st_mtime_ns), before)
        config.set_config(language='zh')
        code, out, err = self.cli('setup')
        self.assertEqual(code, 0, err)
        self.assertIn('✓ 已收到 claude 的钩子心跳', out)
        self.assertIn('→ 在 Codex 运行 `/hooks`', out)
        self.assertIn('Tier 0 · 单窗口使用', out)
        hook.heartbeat('codex', 'user_turn', 4)
        seats.set_governance('name:boss')
        config.set_config(language='en')
        code, out, err = self.cli('setup')
        self.assertEqual(code, 0, err)
        self.assertIn('→ Recommended: register a memory-review window (tag `journal`)', out)
        self.assertIn('skip this step and let the governance window handle the daily review', out)
        config.set_config(language='zh')
        code, out, err = self.cli('setup')
        self.assertEqual(code, 0, err)
        self.assertIn('✓ 已收到 claude 的钩子心跳', out)
        self.assertIn('Tier 1 · 多窗口治理', out)
        self.assertIn('✓ 总控窗口 · boss', out)
        self.assertIn('✓ 已收到 codex 的钩子心跳', out)
        self.assertIn('→ 建议登记一个记忆巡检窗口（带 `journal` 标签）', out)
        self.assertIn('→ 也可以暂缓，由总控窗口负责每日巡检。', out)
        self.assertNotIn('/hooks', out)
        seats.admit('name:daily', tags_=['journal'])
        seats.admit('name:builder')
        config.set_config(language='en')
        code, out, err = self.cli('setup')
        self.assertEqual(code, 0, err)
        self.assertIn('✓ Memory-review window (journal) · daily', out)
        self.assertNotIn('Recommended: register a memory-review window', out)
        config.set_config(language='zh')
        self.policy(strict=True)
        code, out, err = self.cli('setup', '--json')
        self.assertEqual(code, 0, err)
        report = json.loads(out)
        self.assertEqual(report['status'], 'done')
        self.assertEqual(report['tier'], 2)
        self.assertEqual(report['governance'], 'boss')
        self.assertEqual(report['journal'], ['daily'])
        self.assertEqual(report['seats'], 1)
        code, out, err = self.cli('setup')
        self.assertEqual(code, 0, err)
        self.assertIn('Tier 2 · 严格模式', out)
        self.assertIn('✓ 记忆巡检窗口（带 `journal` 标签） · daily', out)
        self.assertIn('✓ 已登记工作窗口 · 1', out)

    def test_governance_setup_accepts_the_new_chinese_window_name(self):
        from agentkit import config, seats
        config.set_config(language='zh')
        env = {'CLAUDE_CODE_SESSION_ID': 's1'}
        for quote, expected in [('先不要把这个窗口设为总控窗口', 1), ('把这个窗口设为总控窗口', 0)]:
            with self.subTest(quote=quote):
                self.run_hook('claude', self.claude('UserPromptSubmit', cwd=self.project, prompt=quote))
                code, out, err = self.cli('seat', 'governance', '--quote', quote, env=env)
                self.assertEqual(code, expected, out + err)
        self.assertEqual(seats.tier(), 1)

    def test_setup_choices_survive_reinstall_and_reset(self):
        from agentkit import config, install, store
        install.apply(harnesses=[], daily='none')
        path = store.state('onboarding.json')
        code, out, err = self.cli('setup', '--done')
        self.assertEqual(code, 0, err)
        self.assertIn('✓ Setup complete', out)
        self.assertEqual(store.read_json(path)['status'], 'done')
        install.apply(harnesses=[], daily='none')
        self.assertEqual(store.read_json(path)['status'], 'done')
        config.set_config(language='zh')
        code, out, err = self.cli('setup', '--skip')
        self.assertEqual(code, 0, err)
        self.assertIn('✓ 已跳过安装引导', out)
        self.assertEqual(store.read_json(path)['status'], 'skipped')
        install.apply(harnesses=[], daily='none')
        self.assertEqual(store.read_json(path)['status'], 'skipped')
        self.assertEqual(self.cli('setup', '--done', '--reset')[0], 2)
        self.assertEqual(store.read_json(path)['status'], 'skipped')
        code, out, err = self.cli('setup', '--reset', '--json')
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)['status'], 'pending')
        self.assertEqual(store.read_json(path)['status'], 'pending')

    def test_someone_elses_program_is_left_alone(self):
        from agentkit import install
        target = Path(self.tmp / 'home' / '.local' / 'bin' / 'agent-kit')
        target.parent.mkdir(parents=True)
        target.write_text('#!/bin/sh\necho other\n')
        out = install.apply(harnesses=[], daily='none')
        self.assertEqual(target.read_text(), '#!/bin/sh\necho other\n')
        self.assertTrue(any('left alone' in x for x in out))

    def test_claude_memory_is_switched_off_and_restored(self):
        from agentkit import install
        self.fake_claude()
        settings = Path(self.tmp / 'home' / '.claude' / 'settings.json')
        settings.write_text(json.dumps({'theme': 'dark', 'autoMemoryEnabled': True}))
        install.apply(harnesses=['claude'], manage=True, daily='none', shells=False)
        d = json.loads(settings.read_text())
        self.assertEqual((d['autoMemoryEnabled'], d['autoDreamEnabled'], d['theme']), (False, False, 'dark'))
        install.uninstall(shells=False)
        d = json.loads(settings.read_text())
        self.assertEqual(d, {'theme': 'dark', 'autoMemoryEnabled': True})

    def test_no_means_memory_stays_with_the_harnesses(self):
        from agentkit import config, install
        self.fake_claude()
        install.apply(harnesses=['claude'], manage=False, daily='none', shells=False)
        config._cache.clear()
        self.assertFalse(config.feature('memory'))
        self.assertFalse(Path(self.tmp / 'home' / '.claude' / 'settings.json').exists())
        self.assertIn('Reply in Chinese', Path(self.tmp / 'home' / '.claude' / 'CLAUDE.md').read_text())

    def test_norms_untouched_when_the_norms_feature_is_off(self):
        from agentkit import install, norms, store
        self.fake_claude()
        store.ensure_repo()
        self.policy(features={'norms': False})
        install.apply(harnesses=[], manage=False, daily='none')
        self.assertFalse(norms.global_file().exists())
        self.assertNotIn('agent-kit:begin', Path(self.tmp / 'home' / '.claude' / 'CLAUDE.md').read_text())

    def test_consolidate_takes_over_with_a_snapshot(self):
        from agentkit import govern, install, memory, norms, store
        self.fake_claude()
        codex = Path(self.tmp / 'home' / '.codex')
        codex.mkdir()
        (codex / 'AGENTS.md').write_text('codex only\n')
        store.ensure_repo()
        report = install.consolidate(['claude'])
        self.assertIn('Reply in Chinese.', norms.global_file().read_text())
        self.assertEqual(Path(self.tmp / 'home' / '.claude' / 'CLAUDE.md').read_text().strip(), '')
        self.assertEqual((codex / 'AGENTS.md').read_text(), 'codex only\n')  # not installed there: untouched
        snap = list(store.path('import').rglob('CLAUDE.md'))
        self.assertTrue(snap and 'Reply in Chinese.' in snap[0].read_text())
        d = memory.seat_dir(f'dir:{self.project.resolve()}')
        self.assertTrue((d / 'deploy.md').exists())
        fm, _ = memory.parse(d / 'style.md')
        self.assertEqual(fm['type'], 'decision')
        review = [x for x in govern.open_items() if x['kind'] == 'proposal']
        self.assertTrue(review and 'style.md' in review[0]['text'])
        self.assertTrue(any('imported 2 notes' in x for x in report))
        norms.render(['claude'])
        self.assertIn('Reply in Chinese.', Path(self.tmp / 'home' / '.claude' / 'CLAUDE.md').read_text())
        # a second take-over the same day keeps the first snapshot and imports nothing twice
        install.consolidate(['claude'])
        self.assertEqual(len(list(store.path('import').iterdir())), 2)
        self.assertFalse((d / 'deploy-2.md').exists())

    def test_memory_of_an_unknown_project_stays_in_the_snapshot(self):
        from agentkit import govern, install, memory, store
        h = Path(self.tmp / 'home')
        proj = h / '.claude' / 'projects' / '-gone'
        (proj / 'memory').mkdir(parents=True)
        (proj / 'memory' / 'x.md').write_text('---\nname: x\ndescription: d\nmetadata:\n  type: fact\n---\n\nb\n')
        store.ensure_repo()
        install.consolidate(['claude'])
        self.assertEqual(memory.notes(memory.global_dir()), [])
        self.assertTrue(any('belong to no project' in x['text'] for x in govern.open_items()))

    def test_uninstall_leaves_data_and_user_text(self):
        from agentkit import install, norms
        self.fake_claude()
        install.apply(harnesses=[], daily='none')
        norms.render(['claude'])
        f = Path(self.tmp / 'home' / '.claude' / 'CLAUDE.md')
        self.assertTrue(norms.BLOCK.search(f.read_text()))
        install.uninstall(shells=False)
        self.assertFalse(norms.BLOCK.search(f.read_text()))
        self.assertTrue(norms.global_file().exists())
        self.assertFalse(Path(self.tmp / 'home' / '.local' / 'bin' / 'agent-kit').exists())

    def test_reinstall_does_not_import_unchanged_restored_norms_twice(self):
        from agentkit import config, install, norms
        originals = {'claude': '# Claude rules\nUse the existing test runner.\n',
                     'codex': '# Codex rules\nKeep review notes short.\n'}
        files = {name: norms.native_targets()[name] for name in originals}
        for name, native in files.items():
            native.parent.mkdir(parents=True)
            native.write_text(originals[name])

        harnesses = list(files)
        install.apply(harnesses=harnesses, manage=True, daily='none', shells=False)
        snapshots = dict(config.config()['taken_over'])
        imported = norms.global_file().read_text()
        install.uninstall(shells=False)
        for name, native in files.items():
            self.assertEqual(native.read_text(), originals[name])

        install.apply(harnesses=harnesses, manage=True, daily='none', shells=False)
        self.assertEqual(norms.global_file().read_text(), imported)
        self.assertEqual(config.config()['taken_over'], snapshots)
        for name, native in files.items():
            with self.subTest(harness=name):
                self.assertEqual(imported.count(originals[name].strip()), 1)
                self.assertEqual(native.read_text(), norms.block_text() + '\n')

    def test_reinstall_imports_only_the_suffix_appended_to_restored_norms(self):
        from agentkit import install, norms
        native = norms.native_targets()['codex']
        original = '# My rules\nUse the existing test runner.\n'
        extra = 'Document the exact test command.\n'
        native.parent.mkdir(parents=True)
        native.write_text(original)

        install.apply(harnesses=['codex'], manage=True, daily='none', shells=False)
        install.uninstall(shells=False)
        native.write_text(native.read_text() + '\n' + extra)
        install.apply(harnesses=['codex'], manage=True, daily='none', shells=False)

        imported = norms.global_file().read_text()
        self.assertEqual(imported.count(original.strip()), 1)
        self.assertEqual(imported.count(extra.strip()), 1)
        self.assertEqual(native.read_text(), norms.block_text() + '\n')
        install.uninstall(shells=False)
        self.assertEqual(native.read_text(), original)

    def test_reinstall_preserves_substantially_edited_restored_norms(self):
        from agentkit import install, norms
        native = norms.native_targets()['codex']
        original = '# My rules\nUse the existing test runner.\n'
        edited = '# Testing policy\nRun isolated tests before the full suite.\n'
        native.parent.mkdir(parents=True)
        native.write_text(original)

        install.apply(harnesses=['codex'], manage=True, daily='none', shells=False)
        install.uninstall(shells=False)
        native.write_text(edited)
        install.apply(harnesses=['codex'], manage=True, daily='none', shells=False)

        imported = norms.global_file().read_text()
        self.assertEqual(imported.count(edited.strip()), 1)
        self.assertEqual(native.read_text(), norms.block_text() + '\n')

    def test_takeover_skips_a_verbatim_duplicate_without_a_prior_snapshot(self):
        from agentkit import config, install, norms, store
        native = norms.native_targets()['codex']
        original = 'Use the existing test runner.\n'
        native.parent.mkdir(parents=True)
        native.write_text(original)
        store.ensure_repo()
        norms.global_file().write_text('# Norms\n\n' + original)

        install.consolidate(['codex'])

        self.assertEqual(norms.global_file().read_text().count(original.strip()), 1)
        self.assertEqual(native.read_text(), '')
        self.assertEqual(Path(config.config()['taken_over'][str(native)]).read_text(), original)


    # ------------------------------------------------------------------ one-command install on a machine with its own setup

    FAKE_CLAUDE = """#!/usr/bin/env python3
import json, os, sys
f = os.path.join(os.environ['HOME'], '.claude', 'settings.json')
d = json.load(open(f)) if os.path.exists(f) else {}
a = sys.argv[1:]
if a[:3] == ['plugin', 'marketplace', 'add']:
    d.setdefault('extraKnownMarketplaces', {})['agent-kit'] = {'source': {'source': 'directory', 'path': a[3]}}
elif a[:2] == ['plugin', 'install']:
    d.setdefault('enabledPlugins', {})[a[2]] = True
elif a[:2] == ['plugin', 'uninstall']:
    d.setdefault('enabledPlugins', {}).pop(a[2], None)
json.dump(d, open(f, 'w'), indent=2)
"""

    def machine(self, acceptance=None):
        """A machine with its own hooks, a shared memory folder holding a sectioned to-do file, and a profile."""
        import os
        h = Path(self.tmp / 'home')
        (h / '.claude' / 'memory').mkdir(parents=True)
        (h / '.claude' / 'CLAUDE.md').write_text('# Norms\n- Reply in Chinese.\n')
        settings = h / '.claude' / 'settings.json'
        settings.write_text(json.dumps({
            'theme': 'dark', 'autoMemoryDirectory': '~/.claude/memory',
            'hooks': {'PreToolUse': [{'matcher': 'Bash', 'hooks': [{'type': 'command', 'command': '/usr/bin/python3 ~/hooks/old-guard.sh'},
                                                                   {'type': 'command', 'command': '~/bin/lint-hook'}]}],
                      'SessionStart': [{'hooks': [{'type': 'command', 'command': '/usr/bin/python3 ~/tools/notes-hook session'}]}]}},
            indent=2) + '\n')
        mem = h / '.claude' / 'memory'
        (mem / 'deploy.md').write_text('---\nname: deploy\ndescription: Where releases go\nmetadata:\n  type: project\n---\n\nStaging first.\n')
        (mem / 'todos.md').write_text('---\nname: todos\ndescription: to-dos\nmetadata:\n  type: project\n---\n\n'
                                           '## builder\n- [ ] ship the parser\n  verify: test -f /tmp/parser\n  waiting: user\n\n'
                                           '## ghost\n- [ ] an item of a window nobody registered\n  due: 2099-01-01\n')
        (h / 'windows.json').write_text(json.dumps({'builder': {'duty': 'builds'}, 'boss': {'duty': 'governs'}}))
        prof = self.tmp / 'profile'
        (prof / 'rules').mkdir(parents=True)
        (prof / 'rules' / 'mine.py').write_text('RULES = []\n')
        (prof / 'policy.json').write_text(json.dumps({
            'governance_seat': 'boss', 'seat_registry_import': str(h / 'windows.json'),
            'adopt': {'hooks': ['old-guard.sh', 'notes-hook'], 'todos': ['~/.claude/memory/todos.md'],
                      'acceptance': acceptance or []}}))
        (prof / 'config.json').write_text(json.dumps({'language': 'en', 'init': {'manage': True, 'daily': 'none'}}))
        bin_ = self.tmp / 'bin'
        bin_.mkdir()
        (bin_ / 'claude').write_text(self.FAKE_CLAUDE)
        (bin_ / 'claude').chmod(0o755)
        (bin_ / 'codex').write_text('#!/bin/sh\ntouch "$HOME/codex-called"\n')   # installed here, never set up by agent-kit
        (bin_ / 'codex').chmod(0o755)
        os.environ['PATH'] = f'{bin_}:{os.environ["PATH"]}'
        return settings, prof

    def test_installed_from_a_harness_only_that_one(self):
        import os
        from agentkit import install
        os.environ['CLAUDECODE'] = '1'
        self.assertEqual(install.default_harnesses(), ['claude'])
        os.environ.pop('CLAUDECODE')
        os.environ['CODEX_THREAD_ID'] = 't'
        self.assertEqual(install.default_harnesses(), ['codex'])
        os.environ.pop('CODEX_THREAD_ID')
        self.assertEqual(install.default_harnesses(), install.detect())

    def test_one_command_takes_over_and_uninstall_puts_every_byte_back(self):
        import os
        from agentkit import install, memory, seats, store, todo
        settings, prof = self.machine()
        before = settings.read_bytes()
        os.environ['CLAUDECODE'] = '1'
        code, out, _ = self.cli('init', '--plan', '--profile', str(prof))
        self.assertEqual(code, 0, out)
        plan = json.loads(out)
        self.assertEqual(plan['harnesses'], ['claude'])
        self.assertEqual(plan['questions'], [])                          # the profile answered both
        self.assertEqual(len(plan['adopt']['replace_hooks']), 2)
        self.assertEqual(plan['adopt']['todos'], {'name:builder': 1, 'name:boss': 1})
        self.assertFalse(store.home().exists())                          # a preview writes nothing
        self.assertEqual(settings.read_bytes(), before)
        os.environ.pop('CLAUDECODE')
        code, out, _ = self.cli('init', '--yes', '--harness', 'claude', '--profile', str(prof))
        self.assertEqual(code, 0, out)
        self.assertEqual(store.read_json(store.state('onboarding.json'))['status'], 'done')
        d = json.loads(settings.read_text())
        commands = [h['command'] for es in d['hooks'].values() for e in es for h in e['hooks']]
        self.assertFalse(any('old-guard.sh' in c or 'notes-hook' in c for c in commands))
        self.assertIn('~/bin/lint-hook', commands)                       # the user's other hook stays
        self.assertEqual(sorted(ev for ev, es in d['hooks'].items() if any(install.is_ours(h['command']) for e in es for h in e['hooks'])),
                         ['PostToolUse', 'PostToolUseFailure', 'PreToolUse', 'SessionStart', 'Stop',
                          'SubagentStart', 'SubagentStop', 'UserPromptSubmit'])
        self.assertEqual((d['theme'], d['autoMemoryEnabled']), ('dark', False))
        self.assertTrue(d['enabledPlugins']['agent-kit@agent-kit'])
        self.assertTrue(store.path('rules', 'mine.py').exists())          # the profile came in
        self.assertEqual([x['title'] for x in todo.parse(todo.file_of('name:builder'))], ['ship the parser'])
        self.assertEqual(todo.parse(todo.file_of('name:builder'))[0]['verify'], 'test -f /tmp/parser')
        self.assertEqual([x['title'] for x in todo.parse(todo.file_of('name:boss'))], ['[ghost] an item of a window nobody registered'])
        names = [p.stem for p in memory.notes(memory.global_dir())]
        self.assertIn('deploy', names)
        self.assertNotIn('todos', names)                            # a to-do file is not a memory note
        code, out, _ = self.cli('uninstall')
        self.assertEqual(code, 0, out)
        self.assertEqual(settings.read_bytes(), before)                  # exactly as before, plugins and all
        self.assertFalse((Path(self.tmp / 'home') / 'codex-called').exists())  # a shell it never installed is not touched

    def test_reinit_updates_tool_and_subagent_hooks_on_an_existing_install(self):
        from unittest.mock import patch
        from agentkit import install, store

        settings, _ = self.machine()
        custom = {'matcher': 'Bash', 'hooks': [{'type': 'command', 'command': '~/bin/failure-hook'}]}
        data = json.loads(settings.read_text())
        data['hooks']['PostToolUseFailure'] = [custom]
        settings.write_text(json.dumps(data))
        before = settings.read_bytes()

        lifecycle = ('SubagentStart', 'SubagentStop')
        old_events = tuple((event, matcher.replace('|Monitor', '') if event == 'PostToolUse' else matcher, timeout)
                           for event, matcher, timeout in install.HOOK_EVENTS
                           if event not in ('PostToolUseFailure', *lifecycle))
        with patch.object(install, 'HOOK_EVENTS', old_events):
            install.apply(harnesses=['claude'], manage=False, daily='none')
        self.assertEqual(json.loads(settings.read_text())['hooks']['PostToolUseFailure'], [custom])
        self.assertNotIn('Monitor', json.loads(settings.read_text())['hooks']['PostToolUse'][0]['matcher'])

        for _ in range(2):
            code, out, err = self.cli('init', '--yes', '--harness', 'claude', '--no-manage', '--daily', 'none')
            self.assertEqual(code, 0, out + err)
            hooks = json.loads(settings.read_text())['hooks']
            command = {'type': 'command', 'command': install.hook_command(), 'timeout': 15}
            self.assertEqual(hooks['PostToolUseFailure'], [custom, {'matcher': 'AskUserQuestion|Bash', 'hooks': [command]}])
            self.assertIn('Monitor', hooks['PostToolUse'][0]['matcher'].split('|'))
            for event in lifecycle:
                self.assertEqual(hooks[event], [{'matcher': '*', 'hooks': [command]}])
            self.assertEqual(store.state('claude-settings.before').read_bytes(), before)

        code, out, err = self.cli('uninstall')
        self.assertEqual(code, 0, out + err)
        self.assertEqual(settings.read_bytes(), before)

    def test_doctor_detects_old_claude_hook_matchers_without_writing(self):
        from agentkit import config, install, store

        self.fake_claude()
        config.set_config(harnesses=['claude'])
        store.write_json(store.state('heartbeat.json'), {'claude': {'turn_stop': {'at': '2025-01-01', 'ms': 3}}})
        settings = install.settings_file()
        command = {'type': 'command', 'command': install.hook_command()}
        other = {'type': 'command', 'command': '~/bin/other-hook'}
        for post, failure, missing in (
                ([{'matcher': 'Edit|Bash', 'hooks': [command]}, {'matcher': 'Monitor', 'hooks': [other]}],
                 [{'matcher': 'AskUserQuestion', 'hooks': [command]}], ('PostToolUse/Monitor', 'PostToolUseFailure/Bash')),
                ([{'matcher': 'Edit|Monitor', 'hooks': [command]}],
                 [{'matcher': 'AskUserQuestion', 'hooks': [command]}], ('PostToolUseFailure/Bash',)),
                ([{'matcher': '*', 'hooks': [command]}],
                 [{'matcher': 'AskUserQuestion', 'hooks': [command]}, {'matcher': 'Bash', 'hooks': [command]}], ()),
                ([{'matcher': '^Mon', 'hooks': [command]}],
                 [{'matcher': 'AskUserQuestion, Bash', 'hooks': [command]}], ())):
            with self.subTest(missing=missing):
                settings.write_text(json.dumps({'hooks': {'PostToolUse': post, 'PostToolUseFailure': failure}}))
                before = settings.read_bytes()
                code, out, err = self.cli('doctor')
                self.assertEqual(code, 0, err)
                self.assertIn('OK claude', out)
                self.assertEqual('agent-kit refresh-claude-hooks' in out, bool(missing))
                self.assertNotIn('agent-kit init --harness claude', out)
                for subscription in ('PostToolUse/Monitor', 'PostToolUseFailure/Bash'):
                    self.assertEqual(subscription in out, subscription in missing)
                self.assertEqual(settings.read_bytes(), before)

    def test_refresh_claude_hooks_preserves_other_installations_and_user_settings(self):
        from agentkit import config, doctor, install, store

        self.fake_claude()
        settings = install.settings_file()
        ours = {'type': 'command', 'command': install.hook_command()}
        custom = {'type': 'command', 'command': '~/bin/other-hook'}
        old_settings = {'hooks': {'PreToolUse': [{'matcher': 'Bash', 'hooks': [dict(ours, timeout=90, **{'if': 'Bash(git *)'})]}],
                                  'PostToolUse': [{'matcher': 'Bash', 'hooks': [ours, custom]}],
                                  'PostToolUseFailure': [{'matcher': 'AskUserQuestion', 'hooks': [ours]}]},
                        'theme': 'dark', 'enabledPlugins': {'another-plugin': True}}
        self.policy(adopt={'hooks': ['other-hook']})
        backup = store.state('claude-settings.before')
        store.write_text(backup, '{"theme":"dark"}\n')
        saved = backup.read_bytes()
        for changed_since_install in (False, True):
            with self.subTest(changed_since_install=changed_since_install):
                settings.write_text(json.dumps(old_settings))
                config.set_config(harnesses=['claude', 'codex', 'antigravity'], daily='07:50', installed='2025-01-01',
                                  legacy_hooks=[['Stop', {'hooks': [custom]}]], claude_settings_after=install.settings_digest())
                before = config.config()
                if changed_since_install:
                    settings.write_text(json.dumps(dict(old_settings, model='example-model')))
                code, out, err = self.cli('refresh-claude-hooks')
                self.assertEqual(code, 0, out + err)
                self.assertEqual(doctor.missing_claude_work_hooks(), [])
                if not changed_since_install:
                    before['claude_settings_after'] = install.settings_digest()
                self.assertEqual(config.config(), before)
                result = json.loads(settings.read_text())
                for event, entries in old_settings['hooks'].items():
                    self.assertEqual(result['hooks'][event][:len(entries)], entries)
                self.assertEqual(result['hooks']['PreToolUse'], old_settings['hooks']['PreToolUse'])
                self.assertEqual([entry['matcher'] for entry in result['hooks']['PostToolUse']], ['Bash', 'Monitor'])
                self.assertEqual([entry['matcher'] for entry in result['hooks']['PostToolUseFailure']],
                                 ['AskUserQuestion', 'Bash'])
                self.assertEqual(result['theme'], 'dark')
                self.assertEqual(result['enabledPlugins'], old_settings['enabledPlugins'])
                self.assertEqual(result.get('model'), 'example-model' if changed_since_install else None)
                self.assertEqual(backup.read_bytes(), saved)
                refreshed = settings.read_bytes()
                self.assertEqual(self.cli('refresh-claude-hooks')[0], 0)
                self.assertEqual(settings.read_bytes(), refreshed)

    def test_a_settings_file_changed_since_gets_only_agent_kits_part_undone(self):
        from agentkit import install
        settings, prof = self.machine()
        self.assertEqual(self.cli('init', '--yes', '--harness', 'claude', '--profile', str(prof))[0], 0)
        d = json.loads(settings.read_text())
        d['model'] = 'opus'
        settings.write_text(json.dumps(d))
        self.assertEqual(self.cli('uninstall')[0], 0)
        d = json.loads(settings.read_text())
        self.assertEqual(d['model'], 'opus')                             # the user's later change stays
        commands = [h['command'] for es in d['hooks'].values() for e in es for h in e['hooks']]
        self.assertFalse(any(install.is_ours(c) for c in commands))
        self.assertIn('/usr/bin/python3 ~/hooks/old-guard.sh', commands)  # the replaced hooks are back
        self.assertNotIn('enabledPlugins', d)
        self.assertNotIn('extraKnownMarketplaces', d)
        self.assertNotIn('autoMemoryEnabled', d)

    def test_failed_acceptance_undoes_the_install(self):
        from agentkit import store
        settings, prof = self.machine(acceptance=['exit 3'])
        before = settings.read_bytes()
        claude_md = Path(self.tmp / 'home' / '.claude' / 'CLAUDE.md')
        norms_before = claude_md.read_text()
        code, out, _ = self.cli('init', '--yes', '--harness', 'claude', '--profile', str(prof))
        self.assertEqual(code, 1)
        self.assertIn('Acceptance failed: exit 3', out)
        self.assertIn('Undone automatically', out)
        self.assertNotIn('agent-kit setup', out)
        self.assertFalse(store.state('onboarding.json').exists())
        self.assertEqual(settings.read_bytes(), before)
        self.assertEqual(claude_md.read_text(), norms_before)


    def test_the_preview_names_what_needs_care_and_a_second_install_keeps_done_items_done(self):
        import os
        from agentkit import todo
        settings, prof = self.machine()
        before = settings.read_bytes()
        os.environ['CLAUDECODE'] = '1'
        plan = json.loads(self.cli('init', '--plan', '--profile', str(prof))[1])
        self.assertIsNone(plan['data_dir_exists'])
        self.assertEqual(plan['adopt']['todos_without_done_when'], {})
        q = Path(self.tmp / 'home' / '.claude' / 'memory' / 'todos.md')
        q.write_text(q.read_text() + '- [ ] an item that says nothing about done\n')
        plan = json.loads(self.cli('init', '--plan', '--profile', str(prof))[1])
        self.assertEqual(plan['adopt']['todos_without_done_when'], {'name:boss': ['[ghost] an item that says nothing about done']})
        os.environ.pop('CLAUDECODE')
        code, out, _ = self.cli('init', '--yes', '--harness', 'claude', '--profile', str(prof))
        self.assertIn('say neither verify, due nor waiting', out)
        f = todo.file_of('name:builder')
        f.write_text('')                                                # done and deleted
        plan = json.loads(self.cli('init', '--plan', '--harness', 'claude', '--profile', str(prof))[1])
        self.assertTrue(plan['data_dir_exists']['installed'])
        self.assertEqual(plan['adopt']['todos'], {})                     # a second install shows only what it would do
        code, out, _ = self.cli('init', '--yes', '--harness', 'claude', '--profile', str(prof))
        self.assertEqual(code, 0, out)
        self.assertIn('exists already', out)
        self.assertEqual(todo.parse(f), [])                             # not taken over a second time
        from agentkit import config
        cfg = config.config()
        cfg.pop('todos_adopted')                                        # an install from before the record existed
        from agentkit import store
        store.write_json(store.path('config.json'), cfg)
        self.assertEqual(self.cli('init', '--yes', '--harness', 'claude', '--profile', str(prof))[0], 0)
        self.assertEqual(todo.parse(f), [])                             # it took them all then
        self.assertEqual(self.cli('uninstall')[0], 0)
        self.assertEqual(settings.read_bytes(), before)                  # two installs, still back to every byte


    def test_a_window_renamed_after_the_first_install_does_not_bring_its_old_items_back(self):
        """The items of a window that was registered at the first install were taken over as they were; once it
        is renamed, its old section is unknown and the items would carry a '[old name]' note. They were taken
        over already and must not come back to governance's to-dos."""
        from agentkit import todo
        settings, prof = self.machine()
        self.assertEqual(self.cli('init', '--yes', '--harness', 'claude', '--profile', str(prof))[0], 0)
        builder = todo.file_of('name:builder')
        self.assertEqual([it['title'] for it in todo.parse(builder)], ['ship the parser'])
        builder.write_text('')                                          # done and deleted
        reg = self.tmp / 'home' / 'windows.json'
        reg.write_text(json.dumps({'maker': {'duty': 'builds'}, 'boss': {'duty': 'governs'}}))   # builder renamed
        before = [it['title'] for it in todo.parse(todo.file_of('name:boss'))]
        self.assertEqual(self.cli('init', '--yes', '--harness', 'claude', '--profile', str(prof))[0], 0)
        after = [it['title'] for it in todo.parse(todo.file_of('name:boss'))]
        self.assertEqual(after, before)
        self.assertFalse(any('ship the parser' in x for x in after))

if __name__ == '__main__':
    unittest.main()
