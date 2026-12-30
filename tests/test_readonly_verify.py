"""Opt-in verification policy, static command checks and daily approval records."""
import json
import os
import subprocess
import unittest
from unittest.mock import patch

if __package__:
    from .helpers import Home
else:
    from helpers import Home

from agentkit import config, daily, govern, memory, shell, store, todo


OPTION = 'auto_approve_readonly_verify'


class VerifyPolicy(Home):
    def test_revoke_with_trailing_newline_keeps_normalized_command_pending(self):
        self.policy(auto_approve_readonly_verify=True)
        seat = f'dir:{self.project.resolve()}'
        todo.file_of(seat).write_text('- [ ] changes\n  verify:   git diff  \n')
        (memory.seat_dir(seat) / 'changes.md').write_text(
            '---\nname: changes\nverify: "  git diff  "\n---\n\nExample.\n')
        self.assertEqual(todo.approval_source('  git diff  '), 'auto_readonly')
        self.assertEqual(todo.approval_source('git diff\n'), '')
        todo.approve('git diff')
        self.assertEqual(todo.approval_source('  git diff  '), 'manual')
        self.assertEqual(todo.pending(), [])
        self.assertTrue(todo.revoke('git diff\n'))
        self.assertEqual(todo.approval_source('git diff'), '')
        self.assertEqual(todo.approval_source('  git diff  '), '')
        self.assertEqual(todo.pending(), ['git diff'])

    def test_manual_revocation_overrides_auto_approval_in_todos_and_memory(self):
        self.policy(auto_approve_readonly_verify=True)
        seat = f'dir:{self.project.resolve()}'
        todo.file_of(seat).write_text('- [ ] check location\n  verify: pwd\n')
        (memory.seat_dir(seat) / 'location.md').write_text(
            '---\nname: location\ndescription: Check location\nmetadata:\n  type: fact\nverify: pwd\n---\n\nExample.\n')
        todo.approve('pwd')
        self.assertEqual(todo.approval_source('pwd'), 'manual')
        self.assertTrue(todo.revoke('  pwd  '))
        self.assertEqual(todo.approval_source('pwd'), '')
        self.assertFalse(todo.approved('pwd'))
        self.assertEqual(todo.pending(), ['pwd'])
        self.assertTrue(todo.approved('pwd -P'))
        with patch.object(todo, 'run_verify') as run:
            daily.run()
            run.assert_not_called()
        result = store.read_json(store.state('daily.json'))
        self.assertEqual([r['state'] for r in result['todo']], ['unapproved', 'unapproved'])
        self.assertEqual(result['memory_verify'], [])
        [reminder] = [i for i in govern.open_items() if i['kind'] == 'unapproved']
        self.assertIn('require user approval', reminder['text'])

    def test_auto_only_revocation_and_reapproval(self):
        self.policy(auto_approve_readonly_verify=True)
        self.assertEqual(todo.approval_source('pwd'), 'auto_readonly')
        self.assertTrue(todo.revoke('pwd'))
        self.assertFalse(todo.revoke('pwd'))
        self.assertFalse(todo.revoke('find .'))
        self.assertFalse(todo.approved('pwd'))
        self.assertEqual(len(config.config()['revoked_commands']), 1)
        todo.approve('pwd')
        self.assertEqual(todo.approval_source('pwd'), 'manual')
        self.assertFalse(config.config().get('revoked_commands'))

    def test_manual_revocation_survives_enabling_auto_approval(self):
        self.assertFalse(todo.revoke('pwd'))
        todo.approve('pwd')
        todo.approve('find .')
        self.assertTrue(todo.revoke('pwd'))
        self.assertTrue(todo.revoke('find .'))
        self.assertFalse(todo.revoke('find .'))
        self.assertEqual(len(config.config()['revoked_commands']), 1)
        self.policy(auto_approve_readonly_verify=True)
        self.assertFalse(todo.approved('pwd'))
        self.assertFalse(todo.approved('find .'))
        self.assertFalse(todo.revoke('pwd'))

    def test_manual_by_default(self):
        self.assertIs(config.default_policy()[OPTION], False)
        self.assertIs(config.policy()[OPTION], False)
        cmd = 'test -f /tmp/x'
        with patch.object(shell, 'safe_readonly_verify') as check:
            self.assertFalse(todo.approved(cmd))
            self.assertEqual(todo.approval_source(cmd), '')
            todo.approve(cmd)
            self.assertEqual(todo.approval_source(f'  {cmd}  '), 'manual')
            check.assert_not_called()

    def test_grant_required_even_when_numbers_compare_equal_to_booleans(self):
        self.assertIn(OPTION, govern.PROTECTED_KEYS)
        path = store.path('policy.json')
        for old in ({}, {OPTION: False}, {OPTION: 1}, {OPTION: 1.0}):
            with self.subTest(old=old):
                store.write_json(path, {OPTION: True})
                self.assertTrue(govern.guard_policy_write(path, json.dumps(old)))
                self.assertEqual(store.read_json(path), old)
                self.assertIs(config.policy()[OPTION], False)

        with patch.object(govern, 'granted', return_value=True):
            store.write_json(path, {OPTION: True})
            self.assertEqual(govern.guard_policy_write(path, '{}'), [])
            self.assertIs(config.policy()[OPTION], True)
        store.write_json(path, {OPTION: False})
        self.assertTrue(govern.guard_policy_write(path, json.dumps({OPTION: True})))
        self.assertIs(config.policy()[OPTION], True)

    def test_only_boolean_user_settings(self):
        for value in (1, 0, 1.0, 'true', ['true'], {}, None):
            with self.subTest(value=value):
                self.policy(auto_approve_readonly_verify=value)
                self.assertIs(config.policy()[OPTION], False)
                self.assertFalse(todo.approved('pwd'))
                self.assertTrue(any(OPTION in w and 'bool' in w for w in config.policy_warnings()))
        for value in (True, False):
            self.policy(auto_approve_readonly_verify=value)
            self.assertIs(todo.approved('pwd'), value)
            self.assertEqual(config.policy_warnings(), [])

    def test_packs_cannot_set_approval_policy(self):
        with patch.object(config, 'PACKS', self.tmp / 'packs'):
            settings = config.PACKS / 'sample' / 'settings.json'
            store.write_json(settings, {OPTION: True, 'read_commands_extra': ['inspect-example']})
            self.policy(packs=['sample'])
            self.assertFalse(todo.approved('ls'))
            self.assertIs(config.policy()[OPTION], False)
            self.assertEqual(config.policy()['read_commands_extra'], ['inspect-example'])
            self.assertTrue(any(OPTION in w and 'sample' in w for w in config.policy_warnings()))
            store.write_json(settings, {OPTION: False})
            self.policy(auto_approve_readonly_verify=True)
            self.assertTrue(todo.approved('ls'))
            self.assertTrue(any(OPTION in w and 'sample' in w for w in config.policy_warnings()))

    def test_interactive_policy_cannot_extend_verify_commands(self):
        self.policy(auto_approve_readonly_verify=True, read_commands_extra=['inspect-example', 'sleep'])
        for cmd in ('inspect-example data', 'sleep 1'):
            self.assertTrue(shell.read_only(cmd, config.policy()['read_commands_extra']))
            self.assertFalse(shell.safe_readonly_verify(cmd))
            self.assertFalse(todo.approved(cmd))
        with patch.object(shell, 'read_only', side_effect=AssertionError), \
                patch.object(shell, 'git_read_only', side_effect=AssertionError):
            self.assertTrue(todo.approved('ls && git status'))


class VerifyCommands(unittest.TestCase):
    def check_commands(self, expected, *commands):
        for cmd in commands:
            with self.subTest(cmd=cmd):
                self.assertIs(shell.safe_readonly_verify(cmd), expected)
                self.assertIs(shell.explain_verify_rejection(cmd) is None, expected)

    def test_static_commands(self):
        self.check_commands(True,
            'test -f foo', '/bin/test -f foo', '/usr/bin/grep -q ok f', '! test -f lock',
            'ls -la dir 2>/dev/null | wc -l', 'grep -q foo bar 2>&1 >/dev/null', 'true 1>/dev/null',
            'rg -n pattern src', 'tail -n 20 app.log', 'sort -u list.txt | uniq -c', 'file -b bin',
            'test -f a && echo ok || echo missing', 'cd dir; [ -r file ] && cat file',
            'jq -f filter data', 'jq --from-file filter data', 'date +%F', 'hostname -s',
            'tail -- -f', 'rg -- --pre', 'sort -u -- -o', 'tree -- -o', 'file -- -C', 'date -- -s',
            'date -r 1234 +%F', 'test ! -f lock', 'rg -n -- --pre', 'sort -- -o',
            'uniq -cf 2 -s 1 -w 4 input', 'uniq --skip-fields 2 --skip-chars 3 --check-chars 1 input',
            'uniq -f1 --check-chars=4 -- -name', 'uniq -- input', "grep 'a|b' file")

    def test_reject_paths_and_prefixes(self):
        self.check_commands(False,
            './git status', '../bin/ls', '/tmp/evil/ls', '~/bin/cat foo', '/usr/local/bin/rg foo',
            '/opt/homebrew/bin/rg foo', '/bin/../tmp/evil', '/bin/../bin/ls', '/usr/bin/sub/ls',
            'FOO=1 ls', 'env ls', 'sudo ls', 'doas ls', 'xargs ls', 'nohup ls', 'timeout 5 ls',
            'command ls', 'command -v ls', '!! ls', '! ! ls', '! env ls', 'nice ls', 'time ls',
            'exec ls', 'if ls', 'then ls', 'while ls', 'for ls', '{ ls; }', 'ls | env cat',
            "'!' ls", '>/dev/null ! ls')

    def test_reject_dynamic_or_malformed_shell(self):
        self.check_commands(False,
            None, 1, b'ls', '', '  ', '# empty', 'ls\nrm -rf /', 'ls\rrm', 'ls\n', 'ls\0',
            "echo '", 'echo $(whoami)', 'echo `id`', 'cat <(ls)', 'cat >(tee x)', 'echo $((1+1))',
            '(( 1 + 1 ))', '[[ -f foo ]]', 'ls &', 'ls |& cat', '(ls)', 'ls && (pwd)', 'ls ||',
            '; ls', 'ls ;; pwd', 'ls | | cat', 'ls && touch x', 'cat __agent_kit_substitution__',
            'uniq *', 'uniq {in,out}', 'sort "$options" input', 'git $action', 'ls && > /dev/null')

    def test_reject_redirects(self):
        self.check_commands(False,
            'cat <<EOF', 'cat <<-EOF', 'cat <<< hi', 'ls > out.txt', 'ls >> out.txt', 'ls <> out.txt',
            'cat < file', 'ls 2> err.txt', 'ls >| /dev/null', 'ls &> /dev/null', 'ls &>> /dev/null',
            'ls >>/dev/null', 'cat </dev/null', 'ls 3>/dev/null', 'ls 1>&2', 'ls 2>&3', 'ls 2>&-',
            'ls >&1', 'ls 2> >(cat)', 'ls >', 'ls 2>/dev/null | cat > out')

    def test_reject_commands_outside_fixed_set(self):
        self.check_commands(False,
            'sleep 1', 'wait', 'less foo', 'more foo', 'printenv', 'ldd /bin/ls', "sqlite3 db 'select 1'",
            'agent-kit status', 'defaults read', 'plutil -p f', "find . -name '*.py'", "sed -n '1p' f",
            "python3 -c 'print(1)'", "sh -c 'ls'", 'bash', 'zsh', 'node', 'awk', 'perl', 'ruby')

    def test_reject_unsafe_options_and_operands(self):
        self.check_commands(False,
            'tail -f log', 'tail -F log', 'tail --follow log', 'tail --follow=name log', 'tail -nf log',
            'tail -qF log', 'rg --pre cat foo', 'rg --pre=cat foo', 'rg --pre-glob foo', 'rg --pre-glob=x',
            'sort -o out in', 'sort --output out', 'sort --output=out in', 'sort -uo out in', 'sort -ofile',
            'sort --compress-program=tool', 'uniq in out', 'uniq -f 1 in out', 'uniq -- in out',
            'uniq -s 2 -- in out', 'uniq -w1 in out', 'uniq --skip-fields=1 in out', 'uniq - out',
            'uniq --skip-chars 1 --check-chars 4 in out', 'uniq -- in -out', 'uniq in -out',
            'file -C foo', 'file --compile foo', 'file -bC foo', 'tree -o out', 'tree -aoout',
            'tree --output=out', 'date -s 2026-01-01', 'date --set=now', 'date -us now',
            'date 01011200', 'hostname evil', 'hostname -- -name', 'hostname -Fdata', 'arch sh',
            'sort --out=out in', 'rg -e -- --pre=tool', 'tree -P -- -o out', 'file -m -- -C',
            'rg --hostname-bin=tool', 'tail +10f log', 'zstdcat -o out', 'nm --plugin=tool')

    def test_git_queries(self):
        self.check_commands(True,
            'git log --format=%h', 'git diff -- -h',
            'git status --short', 'git -C /repo --no-pager -P log -n 5 --oneline', '/usr/bin/git rev-parse HEAD',
            'git log -p', 'git branch', 'git branch -avv', "git branch --list 'feature-*'",
            'git branch --show-current', 'git branch --merged HEAD', 'git branch --contains=HEAD',
            'git tag', 'git tag -n', 'git tag -l v1', 'git tag --list', 'git worktree list --porcelain',
            'git stash list', 'git stash show -p', 'git reflog show HEAD', 'git diff --stat', 'git grep word')

    def test_git_restrictions(self):
        self.check_commands(False,
            'git help', 'git help status', 'git help -w status', 'git status --help',
            'git status -h', 'git status --short --help', 'git diff --help', 'git log --hel',
            'git log -h', 'git diff -h', 'git diff -- --help',
            'git', 'git config --list', 'git remote -v', 'git -c core.pager=evil status', 'git -cx=y status',
            'git --config-env=X=Y status', 'git --exec-path=/tmp status', 'git --git-dir=/tmp status',
            'git --work-tree=/tmp status', 'git -p log', 'git --paginate log', 'git log --paginate',
            'git --namespace=example log', 'git -C', "git -C '' status", 'git -C=/repo status',
            'git -C/repo status', 'git diff --ext-diff', 'git show --textconv HEAD:a', 'git diff --output=out',
            'git grep -O vim foo', 'git grep --open-files-in-pager=tool word', 'git grep -nOtool word',
            'git log ext::sh', 'git -C ExT::tool status', 'git log -- ext::tool', 'git log -- --output=out',
            'git branch newbranch', 'git branch -v newbranch', 'git branch -D old', 'git branch -m a b',
            'git branch --force a', 'git branch --set-upstream-to=other', 'git branch --edit-description',
            'git branch --list -d old', 'git branch --contains -D old', "git branch --merged '' -D old",
            'git tag v1', 'git tag -l -d v1', 'git tag -f v1', 'git diff --out=out',
            'git worktree add x', 'git worktree prune', 'git stash', 'git stash pop',
            'git reflog expire', 'git reflog delete', 'git reflog drop', 'git reflog write')


class DailyVerify(Home):
    def test_verify_preserves_inherited_parameters_and_invalid_counts(self):
        params = "'status.showUntrackedFiles'='no'"
        for count in ('-1', 'invalid'):
            with self.subTest(count=count), patch.dict(os.environ, GIT_CONFIG_COUNT=count,
                                                       GIT_CONFIG_PARAMETERS=params):
                env = todo._verify_env()
                self.assertEqual(env['GIT_CONFIG_COUNT'], count)
                self.assertNotIn('GIT_CONFIG_KEY_-1', env)
                self.assertEqual(env['GIT_CONFIG_PARAMETERS'], params + " 'diff.autoRefreshIndex'='false'")
                self.assertEqual(os.environ['GIT_CONFIG_PARAMETERS'], params)

    def test_verify_disables_optional_git_locks_only_in_child(self):
        with patch.dict(os.environ, GIT_OPTIONAL_LOCKS='1', EXAMPLE_VALUE='kept'):
            result = todo.run_verify('echo "$GIT_OPTIONAL_LOCKS $EXAMPLE_VALUE"', '')
            self.assertEqual(result, (0, '0 kept'))
            self.assertEqual(os.environ['GIT_OPTIONAL_LOCKS'], '1')

    def test_git_checks_leave_index_unchanged_after_timestamp_change(self):
        self.check_git_index_unchanged()

    def test_inherited_git_parameters_cannot_enable_index_refresh(self):
        with patch.dict(os.environ, GIT_CONFIG_PARAMETERS="'diff.autoRefreshIndex'='true'"):
            self.check_git_index_unchanged()

    def check_git_index_unchanged(self):
        tracked = self.project / 'sample'
        tracked.write_text('example\n')
        subprocess.run(['git', 'add', 'sample'], cwd=self.project, check=True)
        index = self.project / '.git' / 'index'
        before = index.stat().st_mtime_ns, index.read_bytes()
        timestamp = tracked.stat().st_mtime - 10
        os.utime(tracked, (timestamp, timestamp))
        seat = f'dir:{self.project.resolve()}'
        with patch.dict(os.environ, GIT_OPTIONAL_LOCKS='1', GIT_CONFIG_COUNT='1',
                        GIT_CONFIG_KEY_0='status.showUntrackedFiles', GIT_CONFIG_VALUE_0='no'):
            (self.project / 'untracked').touch()
            for cmd in ('git status --short', 'git diff', 'git diff --stat'):
                with self.subTest(cmd=cmd):
                    code, output = todo.run_verify(cmd, seat)
                    self.assertEqual(code, 0, output)
                    self.assertNotIn('untracked', output)
                    self.assertEqual((index.stat().st_mtime_ns, index.read_bytes()), before)
            self.assertEqual(os.environ['GIT_CONFIG_COUNT'], '1')

    def test_verify_reports_subprocess_errors_and_timeouts(self):
        error = subprocess.SubprocessError('error ' + 'x' * 200)
        with patch.object(subprocess, 'run', side_effect=error):
            self.assertEqual(todo.run_verify('pwd', ''), (-1, 'x' * 200))
        with patch.object(subprocess, 'run', side_effect=subprocess.TimeoutExpired('pwd', 60)):
            self.assertEqual(todo.run_verify('pwd', ''), (-1, '(timeout)'))

    def test_daily_continues_after_manually_approved_command_with_nul(self):
        seat = f'dir:{self.project.resolve()}'
        cmd = 'echo bad\x00argument'
        todo.file_of(seat).write_text(
            f'- [ ] invalid argument\n  verify: {cmd}\n'
            '- [ ] final\n  verify: echo complete\n')
        todo.approve(cmd)
        todo.approve('echo complete')
        daily.run()
        failed, final = store.read_json(store.state('daily.json'))['todo']
        self.assertEqual((failed['cmd'], failed['approval'], failed['state'], failed['code']),
                         (cmd, 'manual', 'error', -1))
        self.assertTrue(failed['output'])
        self.assertEqual((final['cmd'], final['code'], final['output']), ('echo complete', 0, 'complete'))

    def test_daily_continues_after_os_error_and_binary_output(self):
        self.policy(auto_approve_readonly_verify=True)
        seat = f'dir:{self.project.resolve()}'
        (self.project / 'binary').write_bytes(b'a\xffb')
        todo.file_of(seat).write_text(
            '- [ ] unavailable\n  verify: pwd\n'
            '- [ ] binary\n  verify: cat binary\n'
            '- [ ] final\n  verify: echo complete\n')
        with patch.object(todo, 'workdir', side_effect=[OSError('unavailable'), self.project, self.project]):
            daily.run()
        failed, binary, final = store.read_json(store.state('daily.json'))['todo']
        self.assertEqual((failed['state'], failed['code'], failed['output']), ('error', -1, 'unavailable'))
        self.assertEqual((binary['code'], binary['output']), (0, 'a\ufffdb'))
        self.assertEqual((final['cmd'], final['code'], final['output']), ('echo complete', 0, 'complete'))

    def test_daily_records_only_executed_checks_and_keeps_other_commands_pending(self):
        self.policy(auto_approve_readonly_verify=True)
        seat = f'dir:{self.project.resolve()}'
        checks = {
            'automatic': 'test -d .',
            'failed': 'test -f missing',
            'manual': 'echo approved',
            'explicit': "python3 -c 'print(2)'",
            'search': 'find .',
            'script': "python3 -c 'print(1)'",
            'write': 'echo hi > output',
        }
        todo.file_of(seat).write_text(''.join(f'- [ ] {title}\n  verify: {cmd}\n' for title, cmd in checks.items()))
        for title, cmd in checks.items():
            directory = memory.global_dir() if title == 'automatic' else memory.seat_dir(seat)
            directory.mkdir(parents=True, exist_ok=True)
            (directory / f'{title}.md').write_text(
                f'---\nname: {title}\ndescription: Example check\nmetadata:\n  type: fact\nverify: {cmd}\n---\n\nExample.\n')
        todo.approve(checks['manual'])
        todo.approve(checks['explicit'])
        pending = [checks[k] for k in ('search', 'script', 'write')]
        self.assertCountEqual(todo.pending(), pending)
        with patch.object(todo, 'run_verify', wraps=todo.run_verify) as run:
            daily.run()
            self.assertCountEqual([call.args[0] for call in run.call_args_list],
                                  [cmd for cmd in checks.values() if cmd not in pending] * 2)
        self.assertFalse((self.project / 'output').exists())
        result = store.read_json(store.state('daily.json'))
        rows = result['todo']
        waiting = [row for row in rows if row['state'] == 'unapproved']
        self.assertCountEqual([row['cmd'] for row in waiting], pending * 2)
        self.assertTrue(all('approval' not in row for row in waiting))
        expected = {'automatic': 'auto_readonly', 'failed': 'auto_readonly', 'manual': 'manual', 'explicit': 'manual'}
        executed = {row['title']: row for row in rows if row['state'] != 'unapproved'}
        self.assertEqual({k: v['approval'] for k, v in executed.items()}, expected)
        for title, row in executed.items():
            self.assertEqual(row['cmd'], checks[title])
            self.assertEqual(row['code'], 1 if title == 'failed' else 0)
        self.assertEqual(executed['failed']['state'], 'error')
        self.assertEqual(executed['explicit']['output'], '2')
        audit = result['memory_verify']
        self.assertCountEqual([r['cmd'] for r in audit], [checks[k] for k in expected])
        for title, source in expected.items():
            record = next(r for r in audit if r['cmd'] == checks[title])
            self.assertTrue(record['title'].endswith(f'/{title}.md'))
            self.assertEqual(record['seat'], '' if title == 'automatic' else seat)
            self.assertEqual(record['code'], 1 if title == 'failed' else 0)
            self.assertEqual(record['approval'], source)
        [item] = [i for i in govern.open_items() if i['kind'] == 'unapproved']
        for cmd in checks.values():
            self.assertEqual(cmd in item['text'], cmd in pending)

        self.policy(auto_approve_readonly_verify=False)
        daily.run()
        second = store.read_json(store.state('daily.json'))
        self.assertCountEqual([r['cmd'] for r in second['memory_verify']], [checks['manual'], checks['explicit']])
        self.assertCountEqual(todo.pending(), pending + [checks['automatic'], checks['failed']])
