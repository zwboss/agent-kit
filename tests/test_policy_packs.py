import io
import json
import os
import shutil
from contextlib import redirect_stdout
from unittest.mock import patch

from helpers import Home
from agentkit import cli, config, rules, seats
from agentkit.adapters import antigravity


PACKS = ['multi-window', 'codex-collab']
PACK_IDS = {
    'multi-window': {'PK-seat-reuse-guard', 'PK-tell-must-wakeup'},
    'codex-collab': {'PK-backend-code-via-codex', 'PK-codex-model-routing', 'PK-browser-via-codex'},
}


class PolicyPacks(Home):
    def setUp(self):
        env = patch.dict(os.environ, {key: '0' for key in (
            'AGENT_KIT_ALLOW_DIRECT_CODE', 'CODEX_ALLOW_MODEL_OVERRIDE', 'CODEX_ALLOW_SOL', 'CODEX_ALLOW_ASTRA_REVIEW')})
        env.start()
        self.addCleanup(env.stop)
        super().setUp()
        self.policy(packs=PACKS)

    def check(self, rid, event, expect, ctx=None):
        [rule] = [r for r in rules.pack_rules() if r.id == rid]
        blocks, reminders, trials = rules.run(event, ctx or {}, rules=[rule])
        self.assertEqual(([r for r, _ in blocks], [r for r, _ in reminders], trials),
                         ([rid] if expect == 'block' else [], [rid] if expect == 'remind' else [], []), event)
        return (blocks or reminders or [('', '')])[0][1]

    def shell(self, rid, command, expect, harness='antigravity'):
        return self.check(rid, {'event': 'before_tool', 'harness': harness, 'cwd': '/workspace/project',
                                'tool': {'kind': 'shell', 'command': command}}, expect)

    def test_pack_loading_and_self_test(self):
        self.policy(packs=[])
        self.assertFalse(any(r.source.startswith('pack:') for r in rules.all_rules()))
        self.policy(packs=['coding', *PACKS])
        with patch.object(rules, 'load_script', side_effect=AssertionError('executed a script')) as loader:
            catalog = rules.all_rules(executable=False)
            self.assertIn('PK-commit-secrets', {r.id for r in catalog})
            self.assertTrue(set.union(*PACK_IDS.values()).isdisjoint(r.id for r in catalog))
            self.assertTrue(set.union(*PACK_IDS.values()) <= set(rules.script_ids()))
            loader.assert_not_called()
        catalog = rules.all_rules()
        for pack, expected in PACK_IDS.items():
            loaded = [r for r in catalog if r.source == 'pack:' + pack]
            self.assertEqual({r.id for r in loaded}, expected)
            for rule in loaded:
                self.assertTrue(all(rule.fields.get(key) for key in rules.FIELDS))
                self.assertEqual({expect for _, expect in rule.examples}, {'block', 'pass'})
        self.policy(packs=PACKS)
        code, out, err = self.cli('rules', 'test')
        self.assertEqual(code, 0, out + err)
        self.assertIn('0', out)

    def test_pack_settings_merge(self):
        self.assertEqual(config.policy()['max_l3_per_lead'], 4)
        self.policy(max_l3_per_lead=2, codex_collab={'work_model': 'work-custom'})
        self.assertEqual(config.policy()['max_l3_per_lead'], 2)
        self.assertEqual(config.policy()['codex_collab'], {'work_model': 'work-custom', 'review_model': 'gpt-6.2-sol'})
        self.assertEqual(config.policy_warnings(), [])

    def test_only_installed_pack_directories_load(self):
        with patch.object(config, 'PACKS', self.tmp / 'packs'):
            installed = config.PACKS / 'sample'
            installed.mkdir(parents=True)
            (config.PACKS / 'linked').symlink_to(self.project, target_is_directory=True)
            names = [str(self.project), '../proj', '.', 'linked', 'sample', 'sample']
            self.assertEqual(list(config.pack_dirs(names)), [installed])

    def test_pack_skips_only_settings_with_wrong_container_types(self):
        root = self.tmp / 'packs'
        sample = root / 'sample'
        sample.mkdir(parents=True)
        invalid = dict(features=True, budgets=[], patterns=None, permissions=0, rule_overrides=[],
                       codex_collab='invalid', read_commands_extra={}, packs='sample')
        (sample / 'settings.json').write_text(json.dumps(dict(invalid, max_l3_per_lead=2)))
        with patch.object(config, 'PACKS', root):
            self.policy(packs=['sample'])
            policy = config.policy()
            self.assertTrue(config.feature('memory'))
            self.assertEqual(policy['max_l3_per_lead'], 2)
            defaults = config.default_policy()
            for key in invalid.keys() - {'packs'}:
                self.assertEqual(policy.get(key), defaults.get(key), key)
            warnings = config.policy_warnings()
            self.assertEqual(len(warnings), len(invalid))
            for key in invalid:
                self.assertTrue(any('sample/settings.json' in w and key in w for w in warnings), key)

    def test_invalid_pack_entries_preserve_other_packs_and_report_their_index(self):
        for bad in (None, '../outside', {}, 'absent'):
            for names, index in (([bad, 'multi-window'], 0), (['multi-window', bad], 1)):
                with self.subTest(names=names):
                    self.policy(packs=names)
                    self.assertEqual({r.id for r in rules.pack_rules()}, PACK_IDS['multi-window'])
                    self.assertEqual(config.policy()['max_l3_per_lead'], 4)
                    [warning] = config.policy_warnings()
                    self.assertIn(f'packs[{index}]', warning)

    def test_malformed_pack_settings_leave_other_settings_and_hooks_active(self):
        root = self.tmp / 'packs'
        shutil.copytree(config.PACKS / 'multi-window', root / 'multi-window')
        bad = root / 'invalid'
        bad.mkdir()
        with patch.object(config, 'PACKS', root):
            settings = bad / 'settings.json'
            for contents in ('{', 'null', '[]', '{"rules": 42}', None):
                with self.subTest(contents=contents):
                    if contents is None:
                        settings.unlink()
                        settings.mkdir()  # reading the settings now raises OSError
                    else:
                        settings.write_text(contents)
                    self.policy(packs=['invalid', 'multi-window'])
                    self.assertEqual(config.policy()['max_l3_per_lead'], 4)
                    [warning] = config.policy_warnings()
                    self.assertIn('invalid/settings.json', warning)
                    event = self.claude('PreToolUse', tool_name='Bash',
                                        tool_input={'command': 'agentapi new-conversation'})
                    _, err, code = self.run_hook('claude', event)
                    self.assertEqual(code, 2, err)
                    self.assertIn('PK-seat-reuse-guard', err)

    def test_rules_test_fails_for_broken_pack_and_user_scripts(self):
        root = self.tmp / 'packs'
        pack = root / 'sample'
        pack.mkdir(parents=True)
        (pack / 'example.py').write_text('RULES = [')
        user_rules = self.home() / 'rules'
        user_rules.mkdir()
        (user_rules / 'example.py').write_text('RULES = [dict(id="example", check=False)]')
        with patch.object(config, 'PACKS', root):
            self.policy(packs=['sample'])
            output = io.StringIO()
            with redirect_stdout(output):
                self.assertEqual(cli.main(['rules', 'test']), 1)
            self.assertIn('FAIL pack:sample:example.py', output.getvalue())
            self.assertIn('FAIL script:example.py:example', output.getvalue())
            self.assertIn('2 failures', output.getvalue())
            self.policy(rule_overrides={rid: {'action': 'off'} for rid in
                                        ('pack:sample:example.py', 'script:example.py:example')})
            with redirect_stdout(io.StringIO()):
                self.assertEqual(cli.main(['rules', 'test']), 0)

    def test_seat_reuse_and_limit(self):
        rid = 'PK-seat-reuse-guard'
        seats.set_governance('name:control')
        seats.admit('name:lead-a', lead=True)
        seats.admit('name:worker-a', parent='name:lead-a')
        new = 'agent-kit seat new worker-b --parent name:lead-a'
        checked = 'AGENT_KIT_REUSE_CHECKED="separate workspace" '
        self.assertIn('name:worker-a', self.shell(rid, new, 'block'))
        self.shell(rid, 'AGENT_KIT_REUSE_CHECKED="short" ' + new, 'block')
        self.shell(rid, checked + new, 'pass')
        self.policy(max_l3_per_lead=1)
        self.shell(rid, checked + new, 'block')
        self.shell(rid, checked + 'AGENT_KIT_ALLOW_OVER_LIMIT=1 ' + new, 'pass')
        self.shell(rid, checked + 'agentapi new-conversation', 'pass')
        self.shell(rid, 'agentapi new-conversation', 'block')
        self.shell(rid, 'agentapi ConversationService/CreateConversation', 'block')
        self.shell(rid, 'rg "agentapi new-conversation" docs', 'pass')
        self.shell(rid, 'git log -S "agent-kit seat new"', 'pass')

    def test_script_requires_list_or_tuple_export(self):
        directory = self.home() / 'rules'
        directory.mkdir()
        script = directory / 'sample.py'
        for contents in ('VALUE = []', 'RULES = {}', 'RULES = ""'):
            with self.subTest(contents=contents):
                script.write_text(contents)
                self.assertEqual(rules.self_test(rules.scripts()), [
                    ('script:sample.py', 'valid rule', 'ValueError: script must export RULES as a list')])
        for contents in ('RULES = []', 'RULES = ()'):
            script.write_text(contents)
            self.assertEqual(rules.scripts(), [])

    def test_handoff_wakeup(self):
        rid = 'PK-tell-must-wakeup'
        handoff = '请点进 name:worker-a 继续。'
        for reply, expect in [(handoff, 'block'), ('Click into the worker window to continue.', 'block'),
                              (handoff + ' 已执行 agentapi send-message。', 'pass'),
                              (handoff + ' RUN_STATE_RUNNING', 'pass'), ('The worker finished.', 'pass')]:
            with self.subTest(reply=reply):
                self.check(rid, {'event': 'turn_stop', 'reply': reply}, expect)

    def test_backend_write_paths(self):
        rid = 'PK-backend-code-via-codex'
        for path in ('main.py', 'tool.swift', 'main.go', 'Main.java', 'src/lib.rs', 'check.sh', 'cli.mjs',
                     'query.sql', 'bin/check', 'api/route.ts', 'services/worker.js'):
            event = {'event': 'before_tool', 'cwd': '/workspace/project', 'harness': 'antigravity',
                     'tool': {'kind': 'write', 'paths': [path]}}
            with self.subTest(path=path):
                self.check(rid, event, 'block')
                self.check(rid, dict(event, harness='codex'), 'pass')
        for path in ['ui/view.tsx', 'ui/app.js', 'style.css', 'README.md', 'page.html', 'settings.json',
                     '/workspace/.antigravity/brain/plan.py', '/workspace/antigravity/scratch/main.swift',
                     '/tmp/job/main.py', '/private/tmp/job/main.py', '/var/tmp/build/main.go',
                     '/private/var/tmp/build/main.go', str(self.home() / 'rules' / 'example.py')]:
            self.check(rid, {'event': 'before_tool', 'cwd': '/workspace/project', 'harness': 'antigravity',
                             'tool': {'kind': 'write', 'paths': [path]}}, 'pass')

    def test_backend_shell_write_targets(self):
        rid = 'PK-backend-code-via-codex'
        for cmd, expect in [('echo ready > server/ready.ts', 'block'), ('cp ui/app.js server/app.js', 'block'),
                            ('cat server/ready.ts', 'pass'), ('pytest main.py', 'pass'), ('node cli/task.js', 'pass'),
                            ('python -m pytest main.py', 'pass'), ('python cli/check.py', 'pass'),
                            ('tee main.py', 'block'), ('sed -i.bak s/old/new/ main.py', 'block'),
                            ('python -c "from pathlib import Path; Path(\'main.py\').write_text(\'data\')"', 'block'),
                            ('/workspace/project/bin/check main.py', 'pass'), ('cat main.py > log.txt', 'pass'),
                            ('AGENT_KIT_ALLOW_DIRECT_CODE=1 sh -c "echo ready > main.py"', 'pass'),
                            ('echo AGENT_KIT_ALLOW_DIRECT_CODE=1 && echo ready > main.py', 'block')]:
            with self.subTest(cmd=cmd):
                self.shell(rid, cmd, expect)
        self.policy(codex_collab={'work_model': 'work-custom'})
        self.assertIn('work-custom', self.shell(rid, 'echo ready > main.py', 'block'))
        self.shell(rid, 'echo ready > main.py', 'pass', harness='claude')

    def test_backend_shell_writes_in_temporary_git_repositories(self):
        import subprocess
        import tempfile
        from pathlib import Path

        rid = 'PK-backend-code-via-codex'
        with tempfile.TemporaryDirectory(prefix='agent-kit-pack-', dir='/tmp') as temporary:
            root = Path(temporary)
            repository = root / 'repository'
            worktree = root / 'worktree'
            subprocess.run(['git', 'init', '-q', str(repository)], check=True)
            subprocess.run(['git', 'init', '-q', '--separate-git-dir', str(root / 'git-metadata'),
                            str(worktree)], check=True)
            self.assertTrue((repository / '.git').is_dir())
            self.assertTrue((worktree / '.git').is_file())

            for project in (repository, worktree):
                target = project / 'server' / 'app.py'
                target.parent.mkdir()
                target.write_text('original\n')
                frontend = project / 'ui' / 'app.js'
                frontend.parent.mkdir()
                frontend.write_text('original\n')
                backend_patch = project / 'backend.patch'
                backend_patch.write_text('diff --git a/server/app.py b/server/app.py\n'
                                         '--- a/server/app.py\n+++ b/server/app.py\n')
                new_backend_patch = project / 'new-backend.patch'
                new_backend_patch.write_text('diff --git a/server/new.go b/server/new.go\n'
                                             '--- /dev/null\n+++ b/server/new.go\n')
                frontend_patch = project / 'frontend.patch'
                frontend_patch.write_text('diff --git a/ui/app.js b/ui/app.js\n'
                                          '--- a/ui/app.js\n+++ b/ui/app.js\n')
                subprocess.run(['git', '-C', str(project), 'add', 'server/app.py', 'ui/app.js'], check=True)
                (project / 'server' / 'untracked.py').write_text('untracked\n')
                event = {'event': 'before_tool', 'cwd': str(project), 'harness': 'antigravity'}
                self.check(rid, dict(event, tool={'kind': 'write', 'paths': [str(target)]}), 'block')
                commands = [
                    ('git restore server/app.py', 'block'),
                    ('git restore .', 'block'),
                    ('git restore ui/', 'pass'),
                    ('git restore --source feature.py ui/', 'pass'),
                    ('git checkout -- server/app.py', 'block'),
                    ('git checkout -- server/', 'block'),
                    ('git checkout -- ui/', 'pass'),
                    ('git checkout ui/', 'pass'),
                    ('git reset --hard HEAD', 'block'),
                    ('git switch other', 'block'),
                    ('git merge other', 'block'),
                    ('git pull', 'block'),
                    ('git rebase other', 'block'),
                    ('git cherry-pick other', 'block'),
                    ('git revert other', 'block'),
                    ('git stash push', 'block'),
                    ('git stash list', 'pass'),
                    ('git clean -fd', 'block'),
                    ('git clean -nd', 'pass'),
                    ('git restore --staged server/app.py', 'pass'),
                    ('git restore -S server/app.py', 'pass'),
                    ('git restore -W server/app.py', 'block'),
                    ('git restore -SW server/app.py', 'block'),
                    ('git restore --staged -W server/app.py', 'block'),
                    ('git restore -sSOURCE server/app.py', 'block'),
                    ('git restore -- -S server/app.py', 'block'),
                    ('git mv server/app.py server/next.py', 'block'),
                    ('git rm server/app.py', 'block'),
                    ('git diff -- server/app.py', 'pass'),
                    ('git status --short', 'pass'),
                    ('node -e "require(\'fs\').writeFileSync(\'server/app.py\', \'text\')"', 'block'),
                    ('node --eval "require(\'fs\').writeFile(\'server/app.py\', \'text\', () => {})"', 'block'),
                    ('node -e "require(\'fs\').openSync(\'server/app.py\', \'w\')"', 'block'),
                    ('node scripts/check.js', 'pass'),
                    ('python3 -c "open(\'server/app.py\', \'w\').write(\'text\')"', 'block'),
                    ('python3 -c "print(open(\'server/app.py\').read())"', 'pass'),
                    ("git apply <<'PATCH'\ndiff --git a/server/app.py b/server/app.py\n"
                     "--- a/server/app.py\n+++ b/server/app.py\nPATCH", 'block'),
                    ('git apply backend.patch', 'block'),
                    ('git apply new-backend.patch', 'block'),
                    ('git apply --check backend.patch', 'pass'),
                    ('git apply frontend.patch', 'pass'),
                    ('git apply < backend.patch', 'block'),
                    ('cat backend.patch | git apply', 'block'),
                    ('unknown-producer | git apply', 'block'),
                ]
                for command, expected in commands:
                    with self.subTest(project=project.name, command=command):
                        self.check(rid, dict(event, tool={'kind': 'shell', 'command': command}), expected)
            scratch = root / 'scratch.py'
            self.check(rid, {'event': 'before_tool', 'cwd': str(root), 'harness': 'antigravity',
                             'tool': {'kind': 'write', 'paths': [str(scratch)]}}, 'pass')
            self.check(rid, {'event': 'before_tool', 'cwd': str(root), 'harness': 'antigravity',
                             'tool': {'kind': 'shell', 'command': 'echo text > scratch.py'}}, 'pass')

            frontend_project = root / 'frontend-project'
            subprocess.run(['git', 'init', '-q', str(frontend_project)], check=True)
            (frontend_project / 'app.js').write_text('original\n')
            subprocess.run(['git', '-C', str(frontend_project), 'add', 'app.js'], check=True)
            self.check(rid, {'event': 'before_tool', 'cwd': str(frontend_project), 'harness': 'antigravity',
                             'tool': {'kind': 'shell', 'command': 'git checkout feature.py'}}, 'pass')

    def test_model_routing(self):
        rid = 'PK-codex-model-routing'
        for args, expect in [('', 'block'), ('--model gpt-6.2-astra', 'pass'), ('--model gpt-6.2-sol', 'block'),
                             ('--role review', 'block'), ('--role review --model gpt-6.2-sol', 'pass'),
                             ('--role review --model gpt-6.2-astra', 'block'), ('--role review --readonly', 'block'),
                             ('--readonly', 'pass'), ('--help', 'pass'), ('--engine gemini-app', 'pass'),
                             ('--engine claude', 'pass'), ('--model gemini-example', 'pass')]:
            with self.subTest(args=args):
                self.shell(rid, 'codex-task start ' + args, expect)
        self.shell(rid, 'CODEX_ALLOW_MODEL_OVERRIDE=1 codex-task start --role review', 'pass')
        self.shell(rid, 'CODEX_ALLOW_SOL=1 codex-task start', 'pass')
        self.shell(rid, 'CODEX_ALLOW_ASTRA_REVIEW=1 codex-task start --role review', 'pass')
        self.shell(rid, 'CODEX_ALLOW_SOL=1 codex-task start --role review', 'block')
        self.shell(rid, 'codex-task start --prompt "CODEX_ALLOW_MODEL_OVERRIDE=1"', 'block')
        with patch.dict(os.environ, CODEX_ALLOW_SOL='1'):
            self.shell(rid, 'codex-task start --model other', 'pass')
        self.policy(codex_collab={'work_model': 'work-custom', 'review_model': 'review-custom'})
        self.shell(rid, 'codex-task start --model work-custom', 'pass')
        self.shell(rid, 'codex-task start --role review --model review-custom', 'pass')
        self.assertIn('review-custom', self.shell(rid, 'codex-task start --role review', 'block'))

    def test_model_routing_repeated_and_abbreviated_options(self):
        rid = 'PK-codex-model-routing'
        cases = [
            ('--model=gpt-6.2-astra --model=gpt-6.2-sol', 'block'),
            ('--model=gpt-6.2-sol --model=gpt-6.2-astra', 'pass'),
            ('--role work --role review --model gpt-6.2-astra', 'block'),
            ('--role review --role work --model gpt-6.2-astra', 'pass'),
            ('--engine gemini --engine codex --model wrong', 'block'),
            ('--engine codex --engine gemini --model wrong', 'pass'),
            ('--model gemini-example --model wrong', 'block'),
            ('--mod=gpt-6.2-astra', 'pass'),
            ('--rol=review --mod=gpt-6.2-sol', 'pass'),
            ('--rol=review --mod=gpt-6.2-astra', 'block'),
            ('--eng=gemini --mod=wrong', 'pass'),
            ('--read', 'pass'),
            ('--read --rol review', 'block'),
        ]
        for args, expected in cases:
            with self.subTest(args=args):
                self.shell(rid, 'codex-task start ' + args, expected)

    def test_browser_reminder_uses_adapter_events(self):
        rid = 'PK-browser-via-codex'
        for tool, args, expect in [('invoke_subagent', {'TypeName': 'browser'}, 'remind'),
                                   ('call_mcp_tool', {'arguments': 'x' * 2500, 'ServerName': 'chrome-devtools'}, 'remind'),
                                   ('invoke_subagent', {'TypeName': 'research'}, 'pass'),
                                   ('call_mcp_tool', {'ServerName': 'other'}, 'pass')]:
            event = antigravity.parse({'hookEventName': 'PreToolUse', 'cwd': '/workspace/project',
                                       'toolCall': {'name': tool, 'args': args}})
            message = self.check(rid, event, expect)
            if expect == 'remind':
                self.assertIn('codex-task start --browser chrome', message)
            self.check(rid, dict(event, harness='codex'), 'pass')


# Multi-window regression tests.
class MultiWindowRegressions(Home):
    def setUp(self):
        super().setUp()
        self.policy(packs=['multi-window'], max_l3_per_lead=1)
        seats.set_governance('name:control')
        seats.admit('name:lead-a', lead=True)
        seats.admit('name:lead-b', lead=True)
        seats.admit('name:worker-a', parent='name:lead-a')
        self.registry = seats.registry(cache_import=False)

    def check(self, rid, event, *, registry=None, seat='name:lead-a'):
        [rule] = [rule for rule in rules.pack_rules() if rule.id == rid]
        ctx = {'registry': self.registry if registry is None else registry, 'seat': seat, 'session': 'session-a'}
        blocks, _, _ = rules.run(event, ctx, rules=[rule])
        return blocks[0][1] if blocks else ''

    def shell(self, command, *, seat='name:lead-a'):
        return self.check('PK-seat-reuse-guard', {'event': 'before_tool', 'cwd': '/workspace/project',
                                                  'tool': {'kind': 'shell', 'command': command}}, seat=seat)

    def test_registering_and_updating_seats(self):
        checked = 'AGENT_KIT_REUSE_CHECKED="checked existing windows" '
        for action in ('new', 'admit'):
            with self.subTest(action=action):
                self.assertTrue(self.shell(f'agent-kit seat {action} worker-b'))
                self.assertIn('limit 1', self.shell(checked + f'agent-kit seat {action} worker-b'))
                self.assertFalse(self.shell(checked + 'AGENT_KIT_ALLOW_OVER_LIMIT=1 '
                                            + f'agent-kit seat {action} worker-b'))
                self.assertFalse(self.shell(f'agent-kit seat {action} worker-a --duty review'))
                self.assertFalse(self.shell(checked + f'agent-kit seat {action} worker-b --parent name:lead-b'))
                self.assertFalse(self.shell(checked + f'agent-kit seat {action} worker-b --parent governance'))
        rule = next(rule for rule in rules.pack_rules() if rule.id == 'PK-seat-reuse-guard')
        self.assertEqual(rules.self_test([rule], registry=self.registry), [])

    def test_last_parent_and_abbreviated_parent_set_the_limit(self):
        command = 'AGENT_KIT_REUSE_CHECKED=checked-existing agent-kit seat new '
        for args in ('worker-b --parent governance --parent name:lead-a',
                     'worker-b --pa name:lead-a', '--par=name:lead-a worker-b',
                     'worker-b --parent governance --pare=name:lead-a',
                     '--pa name:lead-a -- worker-b'):
            with self.subTest(args=args):
                self.assertIn('limit 1', self.shell(command + args, seat='name:control'))
        self.assertFalse(self.shell(command + 'worker-b --parent name:lead-a --pa=governance'))

    def test_real_adapter_conversation_reuse_reason(self):
        base = {'ServerName': 'ConversationService', 'ToolName': 'CreateConversation'}
        payloads = [
            ({**base, 'arguments': {'text': 'x' * 3000, 'reuse_reason': 'checked existing windows'}}, False),
            ({**base, 'arguments': '{"reuse_checked":"checked existing windows"}'}, False),
            ({**base, 'AGENT_KIT_REUSE_CHECKED': 'checked existing windows'}, False),
            ({**base, 'arguments': {'reuse_reason': 'short'}}, True),
            ({**base, 'arguments': {'text': 'x' * 3000}}, True),
        ]
        for args, expected in payloads:
            with self.subTest(args=list(args)):
                event = antigravity.parse({'hookEventName': 'PreToolUse',
                                           'toolCall': {'name': 'call_mcp_tool', 'args': args}})
                result = self.check('PK-seat-reuse-guard', event)
                self.assertEqual(bool(result), expected)
                if expected:
                    self.assertIn('reuse_reason', result)
                    self.assertIn('agentapi new-conversation', result)
        direct = antigravity.parse({'hookEventName': 'PreToolUse',
                                    'toolCall': {'name': 'ConversationService/CreateConversation',
                                                 'args': {'text': 'x' * 3000,
                                                          'reuse_reason': 'checked existing windows'}}})
        self.assertFalse(self.check('PK-seat-reuse-guard', direct))

    def test_handoff_target_and_other_windows(self):
        registry = {'seats': {
            'name:worker-a': {'name': 'Worker Alpha', 'sessions': ['session-worker-a']},
            'name:worker-b': {'name': 'Worker Beta', 'sessions': ['00000000-0000-0000-0000-000000000001']},
        }}
        cases = [
            ('请打开终端窗口继续查看日志。', False),
            ('请打开浏览器窗口继续。', False),
            ('请点进浏览器窗口继续。', False),
            ('Click into the browser window to continue.', False),
            ('请点进工作窗口接着推进。', True),
            ('请去工作窗口继续处理。', True),
            ('请打开 Worker Beta 继续处理。', True),
            ('请点进 name:worker-b 窗口继续处理。', True),
            ('name:worker-a RUN_STATE_RUNNING; 请点进 name:worker-b 窗口继续处理。', True),
            ('worker-a is RUN_STATE_RUNNING. Please click into the worker-b window to continue.', True),
            ('worker-b is RUN_STATE_RUNNING. Please click into the worker-b window to continue.', False),
            ('worker-a 已唤醒，状态为 RUN_STATE_RUNNING。请点进 worker-b 窗口继续处理。', True),
            ('worker-b 已唤醒，状态为 RUN_STATE_RUNNING。请点进 worker-b 窗口继续处理。', False),
            ('已通过 send_message 唤醒 name:worker-a，请点进 name:worker-b 窗口继续处理。', True),
            ('name:worker-b RUN_STATE_RUNNING; 请点进 name:worker-b 窗口继续处理。', False),
            ('已通过 send_message 唤醒 Worker Beta，请点进 name:worker-b 窗口继续处理。', False),
            ('session-worker-a RUN_STATE_RUNNING; '
             '请点进 name:worker-b 窗口继续处理。', True),
            ('00000000-0000-0000-0000-000000000001 RUN_STATE_RUNNING; '
             '请点进 name:worker-b 窗口继续处理。', False),
        ]
        for reply, expected in cases:
            with self.subTest(reply=reply):
                result = self.check('PK-tell-must-wakeup', {'event': 'turn_stop', 'reply': reply}, registry=registry)
                self.assertEqual(bool(result), expected)
