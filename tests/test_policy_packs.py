import io
import json
import os
import shlex
import shutil
import subprocess
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from helpers import Home
from agentkit import cli, config, rules, seats, shell
from agentkit.git_inspect import git_reader
from agentkit.adapters import antigravity


PACKS = ['multi-window', 'codex-collab', 'git-workflow']
PACK_IDS = {
    'multi-window': {'PK-seat-reuse-guard', 'PK-tell-must-wakeup', 'PK-ceo-no-hands-on-work',
                     'PK-prefer-structured-seat-inspect', 'PK-governance-precheck'},
    'codex-collab': {'PK-backend-code-via-codex', 'PK-codex-model-routing', 'PK-browser-via-codex',
                     'PK-codex-work-verify-remind'},
    'git-workflow': {'PK-prefer-main-branch', 'PK-github-privacy-guard'},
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
        self.assertNotIn('FAIL', out)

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

    def test_workflow_settings_fall_back_per_field(self):
        defaults = config.policy()
        self.policy(git_workflow=None, github_privacy={'require_noreply_email': 'false',
                    'sensitive_patterns': [42], 'scan_home_path': False}, ceo_guard={'allowed_write_paths': 'wrong'})
        result = config.policy()
        self.assertEqual(result['git_workflow'], defaults['git_workflow'])
        self.assertEqual(result['ceo_guard'], defaults['ceo_guard'])
        self.assertEqual(result['github_privacy'], dict(defaults['github_privacy'], scan_home_path=False))
        self.assertEqual(len(config.policy_warnings()), 4)

    def test_prefer_main_branch(self):
        rid = 'PK-prefer-main-branch'
        for command in ('checkout -b topic', 'checkout -Btopic', 'switch -c topic', 'switch -Ctopic',
                        'switch --create topic', 'switch --force-create=topic',
                        'worktree add -b topic ../work', 'worktree add -Btopic ../work',
                        'branch topic', 'branch -- topic HEAD', 'branch --track topic origin/main',
                        'checkout -b mAiN', 'switch -C MASTER', 'checkout --orphan topic', 'switch --orphan=topic'):
            self.shell(rid, 'git -C /workspace ' + command, 'block')
        for command in ('checkout -b main', 'switch -C master', 'switch --help', 'branch -h',
                        'worktree add --detach ../work', 'branch', 'branch -avv', 'branch --list topic',
                        'branch --merged HEAD', 'branch --contains=HEAD', 'branch --points-at HEAD',
                        'branch --format "%(refname)"', 'branch --sort refname',
                        'branch -D topic', 'branch -m old new', 'branch --set-upstream-to=origin/main topic',
                        'branch -uorigin/main topic', 'branch --unset-upstream topic', 'checkout -- -b'):
            self.shell(rid, 'git ' + command, 'pass')
        self.shell(rid, 'env AGENT_KIT_ALLOW_BRANCH=1 sh -c "git switch -c topic"', 'pass')
        self.shell(rid, 'git commit -m AGENT_KIT_ALLOW_BRANCH=1 && git switch -c topic', 'block')
        self.shell(rid, 'AGENT_KIT_ALLOW_BRANCH=1 git branch one; git branch two', 'block')
        self.policy(git_workflow={'main_branches': ['Trunk']})
        self.shell(rid, 'git branch Trunk', 'pass')
        self.shell(rid, 'git branch TRUNK', 'block')
        self.shell(rid, 'git branch main', 'block')

    def test_prefer_main_branch_remote_and_missing_directories(self):
        rid = 'PK-prefer-main-branch'
        missing = shlex.quote(str(self.tmp / 'not-created-yet-dir'))
        regular = self.tmp / 'file'
        regular.touch()
        for command in (
                "ssh build-host 'git clone https://example.com/repo.git /tmp/new-clone && "
                "git -C /tmp/new-clone checkout deadbeef'",
                "ssh build-host 'git -C /nonexistent checkout deadbeef'",
                f'git clone https://example.com/repo.git {missing} && git -C {missing} checkout deadbeef',
                f'git -C {missing} checkout deadbeef',
                f'git -C {shlex.quote(str(regular))} checkout deadbeef',
                "ssh build-host 'git worktree add --orphan ../main'",
                "ssh build-host 'git worktree add --orphan -b main ../topic'",
                "ssh build-host 'AGENT_KIT_ALLOW_BRANCH=1 git worktree add --orphan ../topic'",
                "ssh build-host 'git checkout -b main'"):
            with self.subTest(command=command):
                self.shell(rid, command, 'pass')
        for command in (
                f'git -C {missing} checkout -b topic',
                "ssh build-host 'git -C /tmp/new-clone checkout -b topic'",
                "ssh build-host 'git worktree add --orphan ../topic'",
                "ssh build-host 'git worktree add --orphan -b custom ../main'",
                "ssh build-host 'git switch -c topic'",
                "ssh build-host 'git branch topic'"):
            with self.subTest(command=command):
                self.assertIn('configured main branch', self.shell(rid, command, 'block'))

    def test_prefer_main_branch_after_clone_and_cd(self):
        cwd = self.tmp / 'outside'
        cwd.mkdir()
        prefix = 'git clone https://example.com/repo.git new-clone && cd new-clone && git '
        for command, expect in (('checkout deadbeef', 'pass'), ('checkout -b topic', 'block'),
                                ('worktree add --orphan ../topic', 'block')):
            with self.subTest(command=command):
                message = self.check('PK-prefer-main-branch', {
                    'event': 'before_tool', 'cwd': str(cwd),
                    'tool': {'kind': 'shell', 'command': prefix + command}}, expect)
                if expect == 'block':
                    self.assertIn('configured main branch', message)

    def test_workflow_settings_drop_only_invalid_entries(self):
        marker = {'label': 'example', 'pattern': r'acme-\w+'}
        self.policy(git_workflow={'main_branches': [False, 'Trunk']},
                    github_privacy={'public_remotes': ['example.com', {}],
                                    'sensitive_patterns': ['[', marker, {'pattern': 2}, 'allowed'],
                                    'blocked_identity_patterns': ['Example', '(', 42]},
                    ceo_guard={'blocked_commands': [None, 'example-cli']})
        settings = config.policy()
        self.assertEqual(settings['git_workflow']['main_branches'], ['Trunk'])
        self.assertEqual(settings['github_privacy']['public_remotes'], ['example.com'])
        self.assertEqual(settings['github_privacy']['blocked_identity_patterns'], ['Example'])
        self.assertEqual(settings['github_privacy']['sensitive_patterns'], [marker, 'allowed'])
        self.assertEqual(settings['ceo_guard']['blocked_commands'], ['example-cli'])
        warnings = '\n'.join(config.policy_warnings())
        for field in ('main_branches[0]', 'public_remotes[1]', 'sensitive_patterns[0]', 'sensitive_patterns[2]',
                      'blocked_identity_patterns[1]', 'blocked_identity_patterns[2]', 'blocked_commands[0]'):
            self.assertIn(field, warnings)

    def test_implicit_branches_from_worktrees_and_remote_refs(self):
        git = ['git', '-C', str(self.project)]
        tree = subprocess.check_output([*git, 'write-tree'], text=True).strip()
        oid = subprocess.check_output([*git, '-c', 'user.email=noreply@example.com', '-c', 'user.name=Example',
                                       'commit-tree', tree, '-m', 'base'], text=True).strip()
        def ref(name):
            subprocess.run([*git, 'update-ref', 'refs/' + name, oid], check=True)

        def check(cmd, expected):
            self.shell('PK-prefer-main-branch', shlex.join(git) + ' ' + cmd, expected)

        ref('heads/existing')
        for remote in ('public', 'second'):
            subprocess.run([*git, 'remote', 'add', remote, f'https://example.com/{remote}.git'], check=True)
        ref('remotes/public/topic')
        checkout = shlex.join([*git, 'checkout', 'topic'])
        self.shell('PK-prefer-main-branch', shlex.join(['ssh', 'build-host', checkout]), 'pass')
        missing = shlex.quote(str(self.tmp / 'missing'))
        message = self.shell('PK-prefer-main-branch', f'cd {missing} && {checkout}', 'block')
        self.assertIn('configured main branch', message)
        for command in ('cd . && git checkout topic && git log | head',
                        'cd . || exit 1; git checkout topic',
                        'cd . && git worktree add ../topic && git log | head'):
            with self.subTest(command=command):
                message = self.check('PK-prefer-main-branch', {
                    'event': 'before_tool', 'cwd': str(self.project),
                    'tool': {'kind': 'shell', 'command': command}}, 'block')
                self.assertIn('configured main branch', message)
        for command in ('git -C . checkout topic',
                        'git -C /tmp/$UNRESOLVED_DIR checkout topic',
                        shlex.join([*git, '-C', '../nonexistent', 'checkout', 'topic'])):
            with self.subTest(command=command), patch('agentkit.git_inspect.subprocess.run') as run:
                self.check('PK-prefer-main-branch', {
                    'event': 'before_tool', 'cwd': str(self.project),
                    'tool': {'kind': 'shell', 'command': f'cd {missing} && {command}'}}, 'pass')
                run.assert_not_called()
        ref('remotes/public/main')
        ref('tags/release')
        ref('remotes/public/release')
        check('worktree add ../topic', 'block')
        check('worktree add ../existing', 'pass')
        check('worktree add ../main', 'pass')
        check('worktree add --detach ../topic', 'pass')
        check('worktree add ../topic existing', 'pass')
        check('worktree add --orphan -b topic ../wt', 'block')
        check('worktree add --orphan -b main ../wt', 'pass')
        check('worktree add ../wt topic', 'block')
        check('worktree add ../wt main', 'pass')
        check('worktree add ../wt release', 'pass')
        check('worktree add --detach ../wt topic', 'pass')
        for sub in ('switch', 'checkout'):
            check(sub + ' existing', 'pass')
            check(sub + ' topic', 'block')
            check(sub + ' --no-guess topic', 'pass')
        check('checkout -- topic', 'pass')
        ref('remotes/second/topic')
        check('switch topic', 'pass')
        check('worktree add ../wt topic', 'pass')
        subprocess.run([*git, 'config', 'checkout.defaultRemote', 'second'], check=True)
        for cmd in ('switch topic', 'checkout topic', 'worktree add ../wt topic'):
            check(cmd, 'block')
        subprocess.run([*git, 'config', 'checkout.defaultRemote', 'unconfigured'], check=True)
        check('switch topic', 'pass')

    def test_governance_write_destinations(self):
        rid = 'PK-ceo-no-hands-on-work'
        root = Path.home()
        self.policy(ceo_guard={'allowed_write_paths': ['$HOME/extra']})
        target = self.project / 'edit'
        link = root / 'extra' / 'linked'
        link.parent.mkdir()
        link.symlink_to(self.project, target_is_directory=True)
        for path, expected in [(self.home() / 'notes', 'pass'), (root / '.codex/agent-kit/notes', 'pass'),
                               (root / '.agents/skills/task', 'pass'), (root / '.gemini/GEMINI.md', 'pass'),
                               (root / '.gemini/antigravity/brain/plan', 'pass'), (root / '.claude/plan', 'pass'),
                               (root / 'extra/file', 'pass'), (self.tmp / 'scratch', 'pass'),
                               (target, 'block'), (self.tmp / '.git/config', 'block'), (link / 'edit', 'block')]:
            event = {'event': 'before_tool', 'cwd': str(self.project), 'tool': {'kind': 'write', 'paths': [str(path)]}}
            self.check(rid, event, expected, {'governance': True})
            self.check(rid, event, 'pass', {'governance': 1})
        event['tool']['paths'] = [str(self.home() / 'notes'), 'edit']
        self.check(rid, event, 'block', {'governance': True})

    def test_governance_shell_commands(self):
        rid = 'PK-ceo-no-hands-on-work'
        self.policy(ceo_guard={'allowed_git_repos': ['$HOME/extra'], 'blocked_commands': ['example-cli run']})

        def check(command, expected):
            event = {'event': 'before_tool', 'cwd': str(self.project), 'tool': {'kind': 'shell', 'command': command}}
            self.check(rid, event, expected, {'governance': True})
            self.check(rid, event, 'pass', {'governance': False})

        for sub in ('commit', 'push', 'worktree add', 'apply', 'am', 'cherry-pick', 'merge', 'rebase', 'reset',
                    'restore', 'checkout', 'switch', 'add', 'rm', 'mv', 'clean', 'revert'):
            check('git ' + sub, 'block')
            check(f'git -C {shlex.quote(str(self.home()))} {sub}', 'pass')
        for command in ('codex-task start', 'codex-task send', 'gemini-app-task start', 'gemini-app-task send',
                        'gemini-app-task wait', 'gemini-app-ask', '/bin/example-cli run',
                        'git commit -m AGENT_KIT_CEO_HANDS_ON=1', 'git commit -m --help',
                        'git add -- --help', 'codex-task start --task "--version"'):
            check(command, 'block')
        for command in ('git status', 'git worktree list', 'codex-task start --help', 'gemini-app-ask -h',
                        'example-cli run --version', 'example-cli inspect', 'echo gemini-app-ask',
                        'AGENT_KIT_CEO_HANDS_ON=1 git add file', 'git -C ~/.codex/agent-kit add file',
                        'git -C ~/extra commit'):
            check(command, 'pass')
        check('AGENT_KIT_CEO_HANDS_ON=1 git add file && git commit', 'block')
        linked = Path.home() / 'extra'
        subprocess.run(['git', 'init', '-q', '--separate-git-dir', str(self.tmp / 'metadata'), str(linked)], check=True)
        check('git -C ~/extra add file', 'pass')
        check(f'git -C ~/extra --git-dir {shlex.quote(str(self.project / ".git"))} add file', 'block')
        subprocess.run(['git', 'init', '-q', str(linked / 'nested')], check=True)
        check('git -C ~/extra/nested add file', 'block')
        for sub in ('pull', 'stash', 'stash push', 'stash pop', 'tag v1', 'tag -d v1',
                    'commit -F --help', 'commit -qF --help', 'commit --author --help',
                    'merge -m --help topic', 'merge --strategy-option --help topic'):
            check('git ' + sub, 'block')
        for sub in ('tag', 'tag -l pattern', 'tag --verify v1', 'tag -v v1', 'stash list', 'stash show',
                    'merge --help'):
            check('git ' + sub, 'pass')
        path = shlex.quote(str(self.project))
        for sub in (f'add -b topic {path}', f'remove --force {path}', f'move {path} ~/extra/dest',
                    f'move ~/extra/src {path}'):
            check('git -C ~/extra worktree ' + sub, 'block')
        check('git -C ~/extra worktree add --detach ~/extra/new', 'pass')
        for cmd in ('echo yes > project.txt', 'sed -i s/x/y/ project.txt', 'cp ~/scratch project.txt',
                    'mv project.txt ~/scratch', 'rm project.txt', 'git status --help > project.txt',
                    'sort -o result.txt input.txt', 'find . -name generated -delete',
                    'sort -o --help input.txt', 'sort --output=result.txt input.txt', 'sort -uoresult.txt input.txt',
                    'find . -name --help -delete'):
            check(cmd, 'block')
        check('cp project.txt ~/scratch', 'pass')
        check('sort -o ~/scratch project.txt', 'pass')
        check('find . -name generated -print', 'pass')
        bare = self.tmp / 'bare'
        subprocess.run(['git', 'init', '--bare', '-q', str(bare)], check=True)
        check('echo yes > ' + shlex.quote(str(bare / 'config')), 'block')

    def test_verify_command_reminder(self):
        rid = 'PK-codex-work-verify-remind'
        for args in ('', '--task "--verify-cmd"', '-- --verify-cmd true', '--verify-timeout 10',
                     '--engine gemini --engine codex', '--role review --role work', '--verify-cmd=""'):
            self.shell(rid, 'codex-task start ' + args, 'remind')
        for args in ('--verify-cmd="pytest -q"', '--verify-c "pytest -q"', '--role review', '--read',
                     '-h', '--help', '--engine gemini', '--engine claude', '--eng=gemini-app'):
            self.shell(rid, 'codex-task start ' + args, 'pass')
        self.shell(rid, 'codex-task start', 'pass', harness='codex')
        self.shell(rid, 'codex-task send', 'pass')
        self.shell(rid, 'codex-task start --verify-cmd true && codex-task start', 'remind')
        for options in ('--verify-cmd="" --verify-cmd=ok', '--verify-cmd ok --verify-cmd "  "'):
            self.shell(rid, 'codex-task start ' + options, 'remind')
        self.shell(rid, 'codex-task start --verify-cmd first --verify-cmd second', 'pass')
        rule = next(r for r in rules.pack_rules() if r.id == rid)
        parse = rule.check.__globals__['options']
        self.assertEqual(parse(shlex.split('--add-dir a --add-dir=b --verify-cmd x --verify-cmd=y')),
                         {'--add-dir': ['a', 'b'], '--verify-cmd': ['x', 'y']})

    def test_pack_skips_only_settings_with_wrong_container_types(self):
        root = self.tmp / 'packs'
        sample = root / 'sample'
        sample.mkdir(parents=True)
        invalid = dict(features=True, budgets=[], patterns=None, permissions=0, rule_overrides=[],
                       codex_collab='invalid', read_commands_extra={}, packs='sample',
                       git_workflow='invalid', github_privacy=[], ceo_guard=False)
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
            failed = [line.split()[1] for line in output.getvalue().splitlines() if line.startswith('FAIL ')]
            self.assertCountEqual(failed, ['pack:sample:example.py', 'script:example.py:example'])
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
                     'query.sql', 'bin/check', 'api/route.ts', 'services/worker.js',
                     'src/main.c', 'src/main.cc', 'src/main.cpp', 'src/main.cxx', 'src/main.CPP',
                     'include/api.h', 'include/api.hh', 'include/api.hpp', 'include/api.hxx', 'include/api.Hpp',
                     '/workspace/antigravity-cli/src/main.cpp', '/workspace/antigravity-cli/src/app.py'):
            event = {'event': 'before_tool', 'cwd': '/workspace/project', 'harness': 'antigravity',
                     'tool': {'kind': 'write', 'paths': [path]}}
            with self.subTest(path=path):
                self.check(rid, event, 'block')
                self.check(rid, dict(event, harness='codex'), 'pass')
        for path in ['ui/view.tsx', 'ui/app.js', 'style.css', 'README.md', 'page.html', 'settings.json',
                     '/workspace/.antigravity/brain/plan.py', '/workspace/antigravity/scratch/main.swift',
                     '/workspace/antigravity-cli/brain/session-1/scratch/helper.py',
                     '/workspace/.antigravity-cli/brain/plan.py', '/workspace/antigravity-cli/scratch/tool.cpp',
                     '/tmp/job/main.py', '/private/tmp/job/main.py', '/var/tmp/build/main.go',
                     '/private/var/tmp/build/main.go', str(self.home() / 'rules' / 'example.py')]:
            self.check(rid, {'event': 'before_tool', 'cwd': '/workspace/project', 'harness': 'antigravity',
                             'tool': {'kind': 'write', 'paths': [path]}}, 'pass')

    def test_backend_shell_write_targets(self):
        rid = 'PK-backend-code-via-codex'
        for cmd, expect in [('echo ready > server/ready.ts', 'block'), ('cp ui/app.js server/app.js', 'block'),
                            ('echo "int main() {}" > src/main.cpp', 'block'),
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

    def test_backend_find_safe_commands(self):
        for cmd in (
            'find . -maxdepth 3 -name "*.test.mjs" -exec node --test {} +',
            r'find tests -name "*.test.mjs" -execdir node --test {} \;',
            'find . -name "test_*.py" -exec pytest {} +',
            'find . -name "*.py" -exec git diff -- {} +',
            'find . -name "*.py" -exec cat {} +',
            'find . -name "*.py" -exec grep -n "def " {} +',
            "find tests -name '*.py' -exec grep -F -e + -e -delete {} +",
            r"find tests -name '*.py' -ok grep {} + -e -delete \;",
            r"find tests -name '*.py' -okdir grep {} + -e -delete \;",
            r"find tests -name '*.py' -exec node -p '/test/.exec(process.argv[1])' {} \;",
            r"""find tests -name '*.py' -exec node -p "require('fs').openSync(process.argv[1], 'r')" {} \;""",
            "find tests -name '*.py' -exec node -p "
            r'''"require('fs').openSync(path.resolve(process.argv[1]), 'r')" {} \;''',
            r"""find tests -name '*.py' -exec node -p 'fs.open(path.join(dir, name), "rb", cb)' {} \;""",
            r"""find tests -name '*.py' -exec node -p 'fs.open(path, "rb", callback)' {} \;""",
            """find tests -name '*.py' -exec node --test -- -pe "fs.writeFileSync(path, data)" {} +""",
            "find tests -name 'test_*.py' -exec python3 -m pytest {} +",
            "find tests -name 'test_*.py' -exec python3 -m unittest {} +",
            "find tests -name 'test_*.py' -exec python3 -m pytest -c pytest.ini {} +",
            "find tests -name 'test_*.py' -exec python3 -m unittest -c {} +",
            "find server -name '*.ts' -exec git diff -- {} +",
            "find ui -name '*.ts' -delete",
            "find tests -name '*.py' -exec git check-ignore -- {} +",
            "find tests -name '*.py' -exec git check-attr text -- {} +",
            'find tests/test_policy_packs.py -xattrname -exec -print',
            'find tests/test_policy_packs.py -mnewer -exec -Bnewer -delete -Btime -exec -Bmin -ok -flags -fls',
            r'find . -name "*.test.mjs" -ok node --test {} \;',
            r'find . -name "*.mjs" -okdir env node --check {} \;',
            'find . -name "*.mjs" -exec node runner.mjs {} +',
            'find . -name "*.mjs" -exec node -p "process.argv[1]" {} +',
            'find . -name "-delete" -exec node --test {} +',
            'find . -name "*.py" -iname -delete -path -exec -neweram -fls -exec pytest {} +',
            'find . -name "*.py" -fprint results.txt -exec pytest {} +',
            'find . -name "*.py" -fprintf results.txt -delete -exec pytest {} +',
            'find server/app.py -exec cat {} + -exec git diff -- {} + > results.txt',
        ):
            with self.subTest(cmd=cmd):
                self.shell('PK-backend-code-via-codex', cmd, 'pass')

    def test_backend_find_writes_and_incomplete_actions(self):
        for cmd in (
            "find server -name '*.ts' -delete",
            r"""find server -name '*.ts' -exec node -e "require('fs').writeFileSync(process.argv[1], 'x')" {} \;""",
            "find server -name '*.ts' -exec git restore {} +",
            "find ui server -exec git restore {} + -iname '*.js'",
            "find bin -name tool -delete",
            "find server -path 'src/*.ts' -delete",
            "find server -ipath 'src/*.js' -delete",
            "find server -wholename 'src/*.ts' -delete",
            "find server -iwholename 'src/*.js' -delete",
            'find . -name "*.py" -delete',
            'find server/app.py -delete',
            'find . -name "*.py" -fprint server/out.py',
            r'find . -name "*.py" -fprintf server/out.py "%p\n"',
            'find . -name "*.py" -fls server/out.py',
            'find . -fprint results.txt -exec pytest {} + -fprint0 server/out.py',
            'find . -maxdepth 3 -name "*.test.mjs" -exec node --test {} + > server/out.py',
            """find . -name "*.py" -exec sed -i '' 's/a/b/' {} +""",
            'find . -name "*.py" -exec python3 -c "from pathlib import Path; '
            """Path('server/app.py').write_text('x')" {} +""",
            r"""find . -name "*.py" -exec python3 -c "import sys; open(sys.argv[1], 'w').write('x')" {} \;""",
            """find . -name "*.mjs" -exec node -e "require('fs').writeFileSync('server/app.py', 'x')" {} +""",
            r"""find . -name "*.mjs" -exec node -e "require('fs').writeFileSync(process.argv[1], 'x')" {} \;""",
            r"""find . -name "*.py" -exec sh -c 'echo x > "$1"' _ {} \;""",
            """find . -name "*.py" -exec node --test {} + -exec sed -i '' 's/a/b/' {} +""",
            'find . -name "*.py" -exec node --test {} + -delete',
            'find . -name "*.py" -exec git checkout -- {} +',
            """find . -name '*.py' -exec python3 -c "open('server/app.py', 'w').write('x')" -m pytest {} +""",
            r"""find . -name '*.mjs' -exec node -pe "require('fs').writeFileSync(process.argv[1], 'x')" {} \;""",
            r"""find tests -name '*.py' -exec node -p "require('fs').openSync(process.argv[1], 'w')" {} \;""",
            "find tests -name '*.py' -exec node -p "
            r'''"require('fs').openSync(path.resolve(process.argv[1]), 'w')" {} \;''',
            r"""find tests -name '*.py' -exec node -p "fs.openSync(path.join(dir, 'r'), flags)" {} \;""",
            r"""find server -name '*.txt' -execdir node -e "require('fs').writeFileSync('app.ts', 'x')" \;""",
            r'find docs server -name "*.txt" -okdir cp {} app.ts \;',
            r'find server -name "*.txt" -execdir git restore -- app.ts \;',
            r'find server -name "*.txt" -okdir tee app.ts \;',
            'find . -name "*.txt" -exec git restore -- out.go {} +',
            r'find . -name "*.txt" -execdir cp {} out.go \;',
            """find . -name "*.txt" -exec python3 -c "open('out.py', 'w')" {} +""",
            """find . -name "*.txt" -exec node -e "fs.writeFileSync('out.mjs', 'x')" {} +""",
            r'find . -name "*.py" -okdir rm {} \;',
            'find . -name "*.py" -exec',
            'find . -name "*.py" -exec +',
            'find . -name "*.py" -exec node --test {}',
            'find . -type f -exec cat {}',
            'find . -name "*.py" -exec env -i +',
            'find . -name "*.py" -exec $(echo rm) {} +',
            'find . -name "*.py" -exec pytest {} + -fprint',
            'find . -name "*.py" -fprintf results.txt',
            'find . -fprint',
        ):
            with self.subTest(cmd=cmd):
                self.shell('PK-backend-code-via-codex', cmd, 'block')

    def test_backend_git_outputs_and_find_options(self):
        rid = 'PK-backend-code-via-codex'
        for cmd in (
            'git diff --output=server/app.py',
            'git diff --output server/app.py',
            'git -C server diff --output=app.ts',
            "find . -name '*.py' -exec git diff --output=server/app.py {} +",
            "find . -name '*.py' -exec git diff --output server/app.py {} +",
            "find . -name '*.py' -exec git diff --output={} {} +",
            r"find . -name '*.py' -exec git diff --output={} \;",
            "find . -name '*.py' -exec git diff --ext-diff {} +",
            r"find . -name '*.py' -exec git -c color.ui=false diff \;",
            "find . -name '*.py' -exec git -ccolor.ui=false diff {} +",
            "find . -name '*.py' -exec git --config-env=color.ui=COLOR check-ignore -- {} +",
            "find . -name '*.py' -exec git --exec-path=tools check-attr text -- {} +",
        ):
            with self.subTest(cmd=cmd):
                self.shell(rid, cmd, 'block')
        self.check(rid, {'event': 'before_tool', 'harness': 'antigravity', 'cwd': '/workspace/project/server',
                         'tool': {'kind': 'shell', 'command': 'git -C .. diff --output app.ts'}}, 'block')
        self.shell(rid, 'git diff --output=changes.txt -- server/app.py', 'pass')
        self.shell(rid, 'git diff -- --output=server/app.py', 'pass')

    def test_backend_find_nested_commands(self):
        for nested in ('env pytest', 'python -m pytest', 'python3.12 -I -m unittest',
                       'npm test', 'npx jest', 'go test', 'cargo test', 'make',
                       'agent-kit rules test', 'codex-task status', 'rg pattern', 'shasum', 'stat'):
            with self.subTest(nested=nested):
                self.shell('PK-backend-code-via-codex', f'find . -name "*.py" -exec {nested} {{}} +', 'pass')
        for nested in ('git restore', 'git rm', 'git apply', 'git clean -f', 'git reset --hard',
                       'env sed -i s/a/b/', 'mv src.txt', 'tee', 'perl -i', 'apply_patch', 'unknown',
                       'node --eval "fs.unlinkSync(process.argv[1])"', 'node --print="fs.rmSync(path)"',
                       'node --eval="fs.rename(a, b)"', 'node -p "spawnSync(cmd)"',
                       'node -p "execSync(cmd)"', 'node -p "fs.open(path, mode)"',
                       'node -p "fs.openSync(path, \'r+\')"', 'node -p "require(\'child_process\').exec(cmd)"',
                       'python3 -m other -m pytest', 'python3 runner.py -m unittest'):
            with self.subTest(nested=nested):
                self.shell('PK-backend-code-via-codex', f'find . -name "*.py" -exec {nested} {{}} +', 'block')

    def test_backend_node_inline_flags(self):
        for flag in ('-pe', '-ep'):
            with self.subTest(flag=flag):
                cmd = f"node {flag} \"require('fs').writeFileSync('server/app.py', 'x')\""
                self.shell('PK-backend-code-via-codex', cmd, 'block')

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
                             ('--readonly', 'pass'), ('--readonly --model gpt-6.2-astra', 'pass'),
                             ('--readonly --model gpt-6.2-sol', 'block'), ('--help', 'pass'), ('--engine gemini-app', 'pass'),
                             ('--engine claude', 'pass'), ('--model gemini-example', 'pass')]:
            with self.subTest(args=args):
                self.shell(rid, 'codex-task start ' + args, expect)
        self.shell(rid, 'CODEX_ALLOW_MODEL_OVERRIDE=1 codex-task start --role review', 'pass')
        self.shell(rid, 'CODEX_ALLOW_MODEL_OVERRIDE=1 codex-task start --readonly --model gpt-6.2-sol', 'pass')
        self.shell(rid, 'CODEX_ALLOW_SOL=1 codex-task start', 'pass')
        self.shell(rid, 'CODEX_ALLOW_SOL=1 codex-task start --readonly --model gpt-6.2-sol', 'pass')
        self.shell(rid, 'CODEX_ALLOW_ASTRA_REVIEW=1 codex-task start --role review', 'pass')
        self.shell(rid, 'CODEX_ALLOW_SOL=1 codex-task start --role review', 'block')
        self.shell(rid, 'codex-task start --prompt-file "CODEX_ALLOW_MODEL_OVERRIDE=1"', 'block')
        with patch.dict(os.environ, CODEX_ALLOW_SOL='1'):
            self.shell(rid, 'codex-task start --model other', 'pass')
        self.policy(codex_collab={'work_model': 'work-custom', 'review_model': 'review-custom'})
        self.shell(rid, 'codex-task start --model work-custom', 'pass')
        self.shell(rid, 'codex-task start --readonly', 'pass')
        self.shell(rid, 'codex-task start --readonly --model work-custom', 'pass')
        self.assertIn('work-custom', self.shell(rid, 'codex-task start --readonly --model wrong-model', 'block'))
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
            ('--read --mod=gpt-6.2-astra', 'pass'),
            ('--read --mod=gpt-6.2-sol', 'block'),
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


class PublicGitPrivacy(Home):
    def setUp(self):
        super().setUp()
        self.policy(packs=['git-workflow'], github_privacy={
            'blocked_identity_patterns': ['[', 'acme-corp'],
            'sensitive_patterns': ['[', {'label': 'example', 'pattern': r'acme-\w+'}, '/Users/alice'],
        })
        self.rule = next(r for r in rules.pack_rules() if r.id == 'PK-github-privacy-guard')
        self.git('symbolic-ref', 'HEAD', 'refs/heads/main')
        self.git('config', 'user.name', 'Example')
        self.git('config', 'user.email', 'example@users.noreply.example.com')
        self.git('remote', 'add', 'public', 'git@github.com:example/project.git')
        self.git('remote', 'add', 'private', 'https://git.example.com/example/project')

    def git(self, *args):
        return subprocess.run(['git', '-C', str(self.project), *args], check=True, capture_output=True,
                              text=True).stdout.strip()

    def stage(self, text):
        (self.project / 'file').write_text(text)
        self.git('add', 'file')

    def snapshot(self, message, parent=None, branch='main'):
        tree = self.git('write-tree')
        oid = self.git('commit-tree', tree, *(['-p', parent] if parent else []), '-m', message)
        self.git('update-ref', 'refs/heads/' + branch, oid)
        return oid

    def check(self, args, expected='', *, prefix='', **extra):
        command = f'{prefix}git -C {shlex.quote(self.project.name)} {args}'
        event = {'event': 'before_tool', 'cwd': str(self.tmp), 'tool': {'kind': 'shell', 'command': command}, **extra}
        blocks, reminders, trials = rules.run(event, {}, rules=[self.rule])
        self.assertEqual((bool(blocks), reminders, trials), (bool(expected), [], []), command)
        if expected:
            self.assertIn(expected, blocks[0][1], command)

    def test_commit_identity_and_messages(self):
        self.check('commit -m ready')
        self.git('config', 'user.name', 'ACME-CORP contributor')
        self.check('commit', 'identity pattern')
        self.git('config', 'user.name', 'Example')
        self.git('config', 'user.email', 'example@example.com')
        self.check('commit', 'noreply')
        self.check('-c user.email=my-noreply@example.com commit -m ready')
        self.policy(github_privacy={'require_noreply_email': False, 'sensitive_patterns': ['acme-corp']})
        self.check('commit -m ready')
        for args in ('-m acme-corp', '--message acme-corp', '--message=acme-corp',
                     '-m ready -macme-corp', '-am "mention acme-corp"'):
            self.check('commit ' + args, 'content')
        self.check('commit -- --message=acme-corp')
        self.check('commit -m "AGENT_KIT_ALLOW_GITHUB_SENSITIVE=1 acme-corp"', 'content')
        self.check('commit -m acme-corp', prefix='AGENT_KIT_ALLOW_GITHUB_SENSITIVE=1 ')
        self.check('commit -m acme-corp', 'content', _test_github=False, _test_policy={})

    def test_added_lines_home_boundary_and_unstaged_changes(self):
        self.stage('++ acme-corp\n')
        self.check('commit', 'content')
        self.snapshot('base')
        self.stage('ordinary replacement\n')
        (self.project / 'file').write_text('/Users/alice/file\n')
        self.check('commit')
        for suffix in ('', '/src', '")'):
            self.stage('path="' + str(Path.home()) + suffix)
            self.check('commit', 'content')
        for path in (str(Path.home()) + '-backup/file', str(Path.home()) + '.other', '/other' + str(Path.home())):
            self.stage(path)
            self.check('commit')
        self.policy(github_privacy={'scan_home_path': False})
        self.stage(str(Path.home()) + '/file')
        self.check('commit')

    def test_host_matching_and_private_push_destination(self):
        self.git('config', 'user.email', 'author@example.com')
        self.snapshot('example')
        self.check('push --push-option example private main')
        self.git('remote', 'add', 'github', 'https://github.com/example/project')
        self.check('push --repo=private github main', 'noreply')
        self.check('push --repo=github private main')
        self.check('push --repo=github', 'noreply')
        self.check('push --repo=private')
        self.check('push https://github.com.example.com/example/project main')
        self.check('push https://github.com@example.com/example/project main')
        self.check('push public main', 'noreply')
        self.check('push ssh://git@github.com/example/project main', 'noreply')
        self.git('config', 'remote.pushDefault', 'private')
        self.check('push')
        self.git('config', 'branch.main.pushRemote', 'public')
        self.check('push', 'noreply')
        self.policy(github_privacy={'public_remotes': ['git.example.com']})
        self.check('push public main')
        self.check('push private main', 'noreply')
        self.policy(github_privacy={'public_remotes': []})
        self.check('commit')

    def test_outgoing_messages_patches_and_per_remote_history(self):
        self.stage('acme-corp removed later\n')
        base = self.snapshot('old acme-corp')
        self.git('update-ref', 'refs/remotes/public/main', base)
        self.fetch_evidence(base)
        self.stage('clean\n')
        clean = self.snapshot('clean', base)
        self.check('push public HEAD:main')
        self.stage('clean\n++ acme-corp\n')
        dirty = self.snapshot('next', clean, 'topic')
        self.git('update-ref', 'refs/remotes/private/topic', dirty)
        self.check('push public main')
        self.check('push private topic')
        self.check('push public +topic:published', 'content')
        self.check('push public --all', 'content')
        self.git('update-ref', 'refs/tags/clean', clean)
        self.check('push public --tags')
        self.check('push public topic', prefix='AGENT_KIT_ALLOW_GITHUB_SENSITIVE=1 ')
        self.stage('clean\n')
        self.snapshot('clean again', dirty, 'topic')
        self.check('push public topic', 'content')
        self.snapshot('acme-corp in message', clean)
        self.check('push public main', 'content')
        self.check('push public :topic')
        self.git('remote', 'set-url', '--push', 'private', 'https://github.com/example/other')
        self.check('push private topic', 'content')

    def fetch_evidence(self, oid, url='https://github.com/example/project.git'):
        (self.project / '.git/FETCH_HEAD').write_text(f"{oid}\t\tbranch 'main' of {url}\n")

    def test_tracking_requires_matching_repository_and_tip(self):
        dirty = self.snapshot('acme-corp')
        self.git('update-ref', 'refs/remotes/public/main', dirty)
        self.check('push public main', 'content')
        self.git('remote', 'set-url', 'public', 'https://git.example.com/example/project.git')
        self.fetch_evidence(dirty, 'https://git.example.com/example/project.git')
        self.git('remote', 'set-url', 'public', 'git@github.com:example/empty.git')
        self.check('push public main', 'content')
        self.fetch_evidence(dirty, 'https://GITHUB.COM/example/empty')
        self.git('remote', 'set-url', '--push', 'public', 'ssh://git@github.com/example/empty.git')
        self.check('push public main')
        self.git('update-ref', '-d', 'refs/remotes/public/main')
        self.check('push public main', 'content')

    def test_consecutive_pushes_without_intermediate_fetch(self):
        self.git('config', 'user.email', 'author@example.com')
        old = self.snapshot('historical commit')
        self.git('update-ref', 'refs/remotes/public/main', old)
        self.fetch_evidence(old)
        self.git('config', 'user.email', 'example@users.noreply.example.com')
        first = self.snapshot('first compliant commit', old)
        self.check('push public main')
        # First git push advances refs/remotes/public/main without touching FETCH_HEAD.
        self.git('update-ref', 'refs/remotes/public/main', first)
        second = self.snapshot('second compliant commit', first)
        self.check('push public main')
        self.snapshot('acme-corp leak', second)
        self.check('push public main', 'content')

    def test_deleted_or_rolled_back_tracking_ref_still_blocks(self):
        parent = self.snapshot('clean base')
        dirty = self.snapshot('old acme-corp', parent)
        self.git('update-ref', 'refs/remotes/public/main', dirty)
        self.fetch_evidence(dirty)
        self.check('push public main')
        # Rolling back the remote tracking ref means FETCH_HEAD tip is no longer an ancestor.
        self.git('update-ref', 'refs/remotes/public/main', parent)
        self.check('push public main', 'content')
        # Deleting main while leaving an unrelated remote tracking ref still blocks.
        self.git('update-ref', '-d', 'refs/remotes/public/main')
        self.git('update-ref', 'refs/remotes/public/other', parent)
        self.check('push public main', 'content')

    def test_forged_remote_tracking_ref_to_dirty_commit_still_blocks(self):
        base = self.snapshot('clean base')
        self.git('update-ref', 'refs/remotes/public/main', base)
        self.fetch_evidence(base)
        dirty = self.snapshot('acme-corp leak', base)
        # Advancing refs/remotes directly without fetching dirty must not trust dirty.
        self.git('update-ref', 'refs/remotes/public/main', dirty)
        self.check('push public main', 'content')
        self.snapshot('clean follow-up', dirty)
        self.check('push public main', 'content')

    def test_mixed_multi_remote_fetch_head_trusts_only_matching_destination(self):
        public_base = self.snapshot('old acme-corp')
        private_dirty = self.snapshot('acme-corp private', None, 'topic')
        self.git('update-ref', 'refs/remotes/public/main', public_base)
        self.git('update-ref', 'refs/remotes/public/topic', private_dirty)
        (self.project / '.git/FETCH_HEAD').write_text(
            f"{private_dirty}\t\tbranch 'topic' of https://git.example.com/example/project\n"
            f"{private_dirty}\t\thttps://github.com/example/project.git\n"
            "not-a-valid-oid\t\tbranch 'main' of https://github.com/example/project.git\n"
            f"{public_base}\t\tbranch 'main' of https://github.com/example/project.git\n"
        )
        first = self.snapshot('clean first', public_base)
        self.git('update-ref', 'refs/remotes/public/main', first)
        self.snapshot('clean second', first)
        self.check('push public main')
        self.check('push public topic', 'content')

    def test_fetch_head_missing_or_gc_oid_degrades_safely(self):
        missing = '0' * 40
        clean_root = self.snapshot('clean root', None, 'clean-branch')
        self.git('update-ref', 'refs/remotes/public/clean-branch', clean_root)
        self.fetch_evidence(missing)
        self.check('push public clean-branch')
        old = self.snapshot('old acme-corp')
        first = self.snapshot('clean first', old)
        self.git('update-ref', 'refs/remotes/public/main', first)
        self.snapshot('clean second', first)
        (self.project / '.git/FETCH_HEAD').write_text(
            f"{missing}\t\tbranch 'gone' of https://github.com/example/project.git\n"
            f"{old}\t\tbranch 'main' of https://github.com/example/project.git\n"
        )
        self.check('push public main')
        self.fetch_evidence(missing)
        self.check('push public main', 'content')

    def test_public_matching_push_requires_an_explicit_refspec(self):
        base = self.snapshot('base')
        self.git('update-ref', 'refs/remotes/public/main', base)
        self.snapshot('acme-corp', base, 'local-only')
        self.git('config', 'push.default', 'matching')
        self.check('push public', 'explicit refspec')
        self.check('push public :', 'explicit refspec')
        self.check('push public main +:', 'explicit refspec')
        self.check('push private :')
        self.git('update-ref', 'refs/remotes/public/local-only', base)
        self.check('push public', 'explicit refspec')
        self.check('push public main')
        self.check('push public local-only', 'content')
        self.git('config', 'push.default', 'simple')
        self.git('config', 'remote.public.push', ':')
        self.check('push public', 'explicit refspec')

    def test_public_host_normalization_and_invalid_override_fallback(self):
        self.git('config', 'user.email', 'author@example.com')
        self.policy(github_privacy={'public_remotes': ['  GITHUB.com\t', 'bad host', 'https://example.com',
                                                       'example.com/path', 'bad..host', '-invalid', 'invalid-']})
        self.assertEqual(config.policy()['github_privacy']['public_remotes'], ['GITHUB.com'])
        warnings = config.policy_warnings()
        self.assertEqual(len(warnings), 6)
        for i in range(1, 7):
            self.assertTrue(any(f'public_remotes[{i}]' in w for w in warnings))
        self.check('commit -m ready', 'noreply')
        self.policy(github_privacy={'public_remotes': ['  ', 'example.com:443', None]})
        self.assertEqual(config.policy()['github_privacy']['public_remotes'], ['github.com'])
        self.check('commit -m ready', 'noreply')
        self.policy(github_privacy={'public_remotes': []})
        self.assertEqual(config.policy()['github_privacy']['public_remotes'], [])
        self.check('commit -m ready')

    def test_subdirectory_diff_includes_added_lines_at_repository_root(self):
        (self.project / 'subdir').mkdir()
        self.git('config', 'diff.relative', 'true')
        self.stage('acme-corp\n')
        self.check('-C subdir commit -m ready', 'content')
        self.stage('clean\n')
        self.check('-C subdir commit -m ready')

    def test_inspection_disables_optional_locks_even_if_inherited(self):
        part, = shell.commands('git diff')
        with patch.dict(os.environ, GIT_OPTIONAL_LOCKS='1'), patch.object(
                subprocess, 'run', wraps=subprocess.run) as run:
            git_reader(part, str(self.project))('diff', '--cached')
        self.assertEqual(run.call_args.kwargs['env']['GIT_OPTIONAL_LOCKS'], '0')

    def test_governance_resolves_registered_worktree_suffixes(self):
        oid = self.snapshot('base')
        outside = self.tmp / 'other' / 'team' / 'topic'
        self.git('worktree', 'add', '-q', '--detach', str(outside), oid)
        # A directory with the same relative spelling is not a registered worktree.
        (self.project / 'team/topic').mkdir(parents=True)
        self.policy(packs=['multi-window'], ceo_guard={'allowed_git_repos': [str(self.project)]})
        rule = next(r for r in rules.pack_rules() if r.id == 'PK-ceo-no-hands-on-work')
        for args in ('remove --force team/topic', 'move team/topic inside', f'remove --force {shlex.quote(str(outside))}'):
            event = {'event': 'before_tool', 'cwd': str(self.project),
                     'tool': {'kind': 'shell', 'command': 'git worktree ' + args}}
            blocks, _, _ = rules.run(event, {'governance': True}, rules=[rule])
            self.assertEqual(blocks, [(rule.id, 'Assign Git changes outside governance repositories to a worker window.')])
        self.policy(ceo_guard={'allowed_git_repos': [str(self.project), str(outside)]})
        event['tool']['command'] = 'git worktree remove --force team/topic'
        self.assertEqual(rules.run(event, {'governance': True}, rules=[rule]), ([], [], []))

    def test_mirror_and_tag_objects(self):
        base = self.snapshot('base')
        topic = self.snapshot('topic', base, 'topic')
        self.git('tag', '-a', 'marked', '-m', 'acme-corp', topic)
        self.check('push public main --follow-tags')
        self.check('push public topic')
        for args in ('--follow-tags public topic', 'public --tags', 'public refs/tags/marked', '--mirror public',
                     'public refs/tags/*:refs/tags/*', 'public tag marked'):
            self.check('push ' + args, 'content')
        self.git('config', 'remote.public.push', 'refs/tags/marked:refs/tags/marked')
        self.check('push public', 'content')
        self.git('config', '--unset', 'remote.public.push')
        self.git('tag', '-d', 'marked')
        self.git('-c', 'user.email=tagger@example.com', 'tag', '-a', 'identity', '-m', 'ok', base)
        self.check('push public --tags', 'noreply')
        self.git('tag', '-d', 'identity')
        self.git('-c', 'user.name=acme-corp', 'tag', '-a', 'identity', '-m', 'ok', base)
        self.check('push public --follow-tags main', 'identity pattern')
        self.git('tag', '-d', 'identity')
        self.snapshot('acme-corp', base, 'topic')
        self.git('config', 'remote.public.mirror', 'true')
        self.check('push public', 'content')
        self.check('push public main')

    def test_commit_selection_paths_and_index(self):
        self.stage('clean\n')
        other = self.project / 'other'
        other.write_text('unchanged\n')
        self.git('add', 'other')
        self.snapshot('base')
        (self.project / 'file').write_text('acme-corp\n')
        self.check('commit')
        for flags in ('-a', '--all', '-am ready', '-i file', '--include -- file', '-o file', '--only -- file',
                      '-- file', 'file'):
            self.check('commit ' + flags, 'content')
        self.check('commit other')
        self.git('add', 'file')
        self.check('commit --only other')
        self.check('commit --include other', 'content')
        (self.project / 'file').write_text('clean again\n')
        self.check('commit --include file')

    def test_commit_message_sources_and_identity(self):
        self.snapshot('acme-corp')
        (self.project / 'message file').write_text('acme-corp\n')
        for args in ('-F "message file"', '--file="message file"', '-C HEAD', '--reuse-message=HEAD',
                     '-c HEAD', '--reedit-message HEAD', '--amend', '--amend --no-edit'):
            self.check('commit ' + args, 'content')
        self.check('commit -F -', 'Could not inspect')
        self.check('commit -F -', 'content', prefix='echo acme-corp | ')
        message = shlex.quote(str(self.project / 'message file'))
        self.check(f'commit -F - < {message}', 'content', prefix='echo clean | ')
        self.check('commit --amend --no-edit -m safe')
        for prefix, expected in [('export GIT_AUTHOR_NAME="Example acme-corp"; ', 'identity pattern'),
                                 ('GIT_COMMITTER_EMAIL=writer@example.com; ', 'noreply'),
                                 ('export GIT_AUTHOR_EMAIL=writer@example.com; ', 'noreply'),
                                 ('export GIT_AUTHOR_EMAIL=writer@example.com; unset GIT_AUTHOR_EMAIL; ', ''),
                                 ('(export GIT_COMMITTER_NAME=acme-corp); ', '')]:
            self.check('commit -m ready', expected, prefix=prefix)
        self.check('commit --author="Example <author@example.com>"', 'noreply')
        self.check('commit --author "acme-corp <noreply@example.com>"', 'identity pattern')
        self.git('config', 'user.email', 'old@example.com')
        self.snapshot('original')
        self.git('config', 'user.email', 'noreply@example.com')
        self.check('commit --amend -m updated', 'noreply')
        self.check('commit --reuse-message HEAD', 'noreply')
        self.check('commit --amend --reset-author --no-edit')
        self.check('commit --amend --author="New <noreply@example.com>"')

    def test_git_inspection_errors_block(self):
        self.snapshot('base')
        self.check('push private main')
        self.git('config', 'remote.public.mirror', 'invalid')
        self.check('push public', 'Could not inspect')
        (self.project / '.git/config').write_text('[invalid\n')
        self.check('commit', 'Could not inspect')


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
