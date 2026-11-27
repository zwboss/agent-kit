"""Behaviour of the core through the hook entry point, on Claude Code payloads (the other two are covered by
the contract tests)."""
import json
import time
import unittest
from pathlib import Path

from helpers import Home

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
    def start(self, sid='s1', cwd=None, seat_env=None):
        import os
        if seat_env:
            os.environ['AGENT_KIT_SEAT'] = seat_env
        else:
            os.environ.pop('AGENT_KIT_SEAT', None)
        return self.run_hook('claude', self.claude('SessionStart', sid, cwd, source='startup'))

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

    # --------------------------------------------------------------------------------------

    def test_first_session_governs_and_gets_context(self):
        out, _, _ = self.start()
        from agentkit import seats
        self.assertTrue(seats.governance().startswith('dir:'))
        self.assertIn('one fact per file', out)
        self.assertEqual(seats.tier(), 0)
        self.assertNotIn('This session:', out)  # tier 0: no seat talk

    def test_second_project_is_admitted_and_reviewed(self):
        self.start()
        other = self.tmp / 'other'
        other.mkdir()
        out, _, _ = self.start('s2', other)
        from agentkit import govern, seats
        self.assertEqual(seats.tier(), 1)
        self.assertIn('This session:', out)
        kinds = [x['kind'] for x in govern.open_items()]
        self.assertIn('admit-review', kinds)
        # a work seat may not write the global norms or the policy, the governance seat may
        _, err, code = self.write(self.home() / 'norms.md', 's2', other, post=False)
        self.assertEqual(code, 2)
        self.assertIn('AK-governance-files', err)
        _, err, code = self.bash('agent-kit seat admit other --duty x', 's2', other)
        self.assertEqual(code, 2)
        _, _, code = self.write(self.home() / 'norms.md', 's1', post=False)
        self.assertEqual(code, 0)
        _, _, code = self.bash('agent-kit propose "always run tests"', 's2', other)
        self.assertEqual(code, 0)

    def test_strict_tier_read_only_until_admitted(self):
        self.start()
        self.policy(strict=True)
        other = self.tmp / 'other'
        other.mkdir()
        out, _, _ = self.start('s2', other)
        self.assertIn('not yet admitted', out)
        _, err, code = self.write(other / 'a.txt', 's2', other, post=False)
        self.assertEqual(code, 2)
        self.assertIn('AK-strict-readonly', err)
        _, _, code = self.bash('ls -la', 's2', other)
        self.assertEqual(code, 0)
        from agentkit import govern, seats
        self.assertTrue(any(x['kind'] == 'admit' and x['blocking'] for x in govern.open_items()))
        seats.admit(f'dir:{other.resolve()}', 'research', [], by='governance')
        _, _, code = self.write(other / 'a.txt', 's2', other, post=False)
        self.assertEqual(code, 0)

    def test_memory_checked_indexed_committed(self):
        self.start()
        from agentkit import memory, store
        d = memory.global_dir()
        d.mkdir(parents=True, exist_ok=True)
        bad = d / 'bad.md'
        bad.write_text(NOTE.format(name='bad', desc='x', type='feedback', extra='', body='Always do X.'))
        _, err, code = self.write(bad)
        self.assertEqual(code, 2)
        self.assertIn('rules do not live in memory', err)
        self.assertIn('say what would make this note wrong', err)
        bad.unlink()
        good = d / 'deploy-target.md'
        good.write_text(NOTE.format(name='deploy-target', desc='Where releases go', type='decision',
                                    extra='source: the user, 2026-11-28', body='Releases go to the staging bucket first.'))
        _, err, code = self.write(good)
        self.assertEqual(code, 0, err)
        self.assertIn('deploy-target', (d / 'MEMORY.md').read_text())
        self.assertIn('memory: deploy-target.md', store.git('log', '--oneline').stdout)
        out, _, _ = self.start('s9')
        self.assertIn('Where releases go', out)

    def test_shell_writes_are_checked_too(self):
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
        f = todo.global_file()
        cmd = f"printf -- '- check logs\\n' > {f}"
        self.bash(cmd)
        f.write_text('## proj\n- check logs\n- [x] old\n')
        _, err, code = self.bash(cmd, post=True)
        self.assertIn('write items as "- [ ] what to do"', err)
        self.assertIn('delete done items', err)

    def test_memory_recall_before_touching_a_path(self):
        self.start()
        from agentkit import memory
        d = memory.project_dir(str(self.project.resolve()))
        d.mkdir(parents=True, exist_ok=True)
        n = d / 'run-script.md'
        n.write_text(NOTE.format(name='run-script', desc='The queue runs tools/run.sh', type='project',
                                 extra='evidence: tools/run.sh', body='Jobs execute `tools/run.sh` while queued.'))
        memory.index(d)
        self.bash('vim tools/run.sh')
        out, _, _ = self.bash('vim tools/run.sh', post=True)
        self.assertIn('run-script', out)

    def test_todo_lint_and_promise(self):
        self.start()
        from agentkit import todo
        f = todo.global_file()
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text('- [ ] orphan item\n')
        _, err, code = self.write(f)
        self.assertEqual(code, 2)
        self.assertIn('not under a seat section', err)
        self.prompt('finish the build')
        _, err, code = self.stop("After the build finishes, I'll check the logs.")
        self.assertEqual(code, 2)
        self.assertIn('AK-promise-todo', err)
        _, _, code = self.stop("After the build finishes, I'll check the logs.", active=True)
        self.assertEqual(code, 0)  # at most once per turn
        self.prompt('next')
        sec = todo.section_of(f'dir:{self.project.resolve()}')
        f.write_text(f'## {sec}\n- [ ] check the build logs\n  due: 2030-01-01\n')
        self.write(f)
        _, _, code = self.stop("After the build finishes, I'll check the logs.")
        self.assertEqual(code, 0)

    def test_standing_instruction_must_land(self):
        self.start()
        self.prompt('from now on always run the tests before committing')
        _, err, code = self.stop('ok')
        self.assertEqual(code, 2)
        self.assertIn('AK-rule-landed', err)
        self.prompt('from now on always run the tests before committing')
        self.bash('agent-kit propose "always run tests before committing"', post=True)
        _, _, code = self.stop('ok')
        self.assertEqual(code, 0)

    def test_corrections_and_repeats_become_errors(self):
        self.start()
        self.prompt("that's wrong, redo it")
        from agentkit import govern, store
        errs = store.read_json(store.path(*govern.ERRORS), {})['items']
        self.assertEqual(errs[0]['source'], 'correction')
        self.prompt('push it')
        self.bash('git push --force')
        self.bash('git push -f origin main')
        errs = store.read_json(store.path(*govern.ERRORS), {})['items']
        self.assertTrue(any(x['source'] == 'repeated-block' and x['key'] == 'AK-force-push' for x in errs))
        log = (store.path('governance', 'blocks.jsonl')).read_text()
        self.assertEqual(log.count('AK-force-push'), 2)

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
        self.assertIn('No rule', govern.close(iid, 'rule:R-none'))
        self.assertIn('closes by leaving', govern.close(iid, 'seat:x'))
        self.assertEqual(govern.close(iid, 'reason', 'not a rule: one-off request for this build only'), '')
        self.assertIn('already closed', govern.close(iid, 'reason', 'again again again'))

    def test_policy_rule_and_protection(self):
        self.start()
        from agentkit import config, govern, store
        rule = {'id': 'R-no-prod-deploy', 'on': 'shell', 'match': r'deploy\.sh\s+prod', 'action': 'block',
                'message': 'Production deploys are done by the user.',
                'fields': {'reversible': 'no', 'evidence': 'E-0001', 'detect': 'command pattern'},
                'examples': {'block': ['./deploy.sh prod'], 'pass': ['./deploy.sh staging']}}
        self.policy(rules=[rule])
        store.commit('policy baseline')
        _, err, code = self.bash('./deploy.sh prod')
        self.assertEqual(code, 2)
        self.assertIn('Production deploys', err)
        # a rule without its registry fields is refused when the policy is written
        p = store.path('policy.json')
        data = json.loads(p.read_text())
        data['rules'].append({'id': 'R-bad', 'on': 'shell', 'match': 'x'})
        p.write_text(json.dumps(data))
        _, err, code = self.write(p)
        self.assertIn('R-bad', err)
        # the governance seat cannot loosen its own constraints without the user's words
        data['rules'] = [rule]
        data['strict'] = True
        p.write_text(json.dumps(data))
        _, err, code = self.write(p)
        self.assertIn('put back', err)
        config._cache.clear()
        self.assertNotIn('strict', json.loads(p.read_text()))
        self.prompt('yes, turn on strict mode for all windows')
        self.assertEqual(govern.grant('turn on strict mode'), '')
        p.write_text(json.dumps(data))
        _, err, code = self.write(p)
        self.assertTrue(json.loads(p.read_text())['strict'])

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

    def test_off_switch_needs_the_user(self):
        self.start()
        code, out, _ = self.cli('off', '--quote', 'please pause it')
        self.assertEqual(code, 1)
        self.prompt('please pause it for this project')
        code, out, _ = self.cli('off', '--quote', 'please pause it')
        self.assertEqual(code, 0, out)
        _, _, code = self.bash('git push --force')
        self.assertEqual(code, 0)

    def test_daily_run(self):
        self.start()
        from agentkit import daily, govern, store, todo
        f = todo.global_file()
        f.parent.mkdir(parents=True, exist_ok=True)
        sec = todo.section_of(f'dir:{self.project.resolve()}')
        f.write_text(f'## {sec}\n- [ ] wait for release\n  verify: echo done\n  open-if: pending\n'
                     f'- [ ] clean caches\n  verify: rm -rf /tmp/nothing-here\n  open-if: x\n'
                     f'- [ ] renew cert\n  due: 2000-01-01\n')
        msg = daily.run()
        self.assertIn('Daily run done', msg)
        st = store.read_json(store.state('daily.json'))
        states = {r['title']: r['state'] for r in st['todo']}
        self.assertEqual(states, {'wait for release': 'changed', 'clean caches': 'unapproved', 'renew cert': 'due'})
        kinds = {x['kind'] for x in govern.open_items()}
        self.assertTrue({'memory-daily', 'unapproved', 'digest'} <= kinds)
        out, _, _ = self.prompt('morning')
        self.assertIn('renew cert', out)
        out, _, _ = self.prompt('again')
        self.assertNotIn('renew cert', out)

    def test_packs_load_and_self_test(self):
        import json
        from pathlib import Path
        from agentkit import config, govern, rules
        for pack in sorted(Path(config.PACKS).glob('*.json')):
            spec = json.loads(pack.read_text())
            self.assertEqual(govern.policy_problems({'rules': spec.get('rules', [])}), [], pack.name)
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
                    todo_files_extra=[str(legacy / 'memory' / 'open-queue.md')], durable_paths_extra=[str(legacy / 'memory') + '/'],
                    seat_registry_import=str(legacy / 'windows.json'), strict=True, strict_scope='named', governance_seat='gov')
        from agentkit import seats
        self.assertEqual(seats.tags('name:lab'), ['research'])
        out, _, _ = self.start()
        self.assertNotIn('one fact per file', out)
        self.prompt('when is the gate ready')
        self.run_hook('claude', self.claude('PostToolUse', tool_name='Edit', tool_input={'file_path': str(legacy / 'memory' / 'open-queue.md')}))
        _, _, code = self.stop("After the build finishes, I'll check the logs.")
        self.assertEqual(code, 0)
        self.prompt('from now on always ask me first')
        self.run_hook('claude', self.claude('PostToolUse', tool_name='Write', tool_input={'file_path': str(legacy / 'memory' / 'x.md')}))
        _, _, code = self.stop('ok')
        self.assertEqual(code, 0)

    def test_read_only(self):
        from agentkit.rules import read_only
        self.assertTrue(read_only('ls -la && git -C x log --oneline | head -5'))
        self.assertFalse(read_only('echo x > f'))
        self.assertFalse(read_only('ls $(touch a)'))
        self.assertFalse(read_only('sed -i s/a/b/ f'))
        self.assertTrue(read_only('agent-kit inbox list'))
        self.assertFalse(read_only('agent-kit inbox close I-0001'))

    def test_messages_exist(self):
        import re
        from agentkit.i18n import M
        src = '\n'.join(p.read_text() for p in Path(__file__).resolve().parent.parent.joinpath('agentkit').rglob('*.py'))
        keys = set(re.findall(r"\bt\('([a-z0-9.-]+)'", src)) | {'memory.index-global', 'memory.index-project', 'cli.off'}
        self.assertEqual(sorted(k for k in keys if k not in M), [])
        for k, (zh, en) in M.items():
            self.assertEqual(sorted(re.findall(r'{(\w+)}', zh)), sorted(re.findall(r'{(\w+)}', en)), k)


if __name__ == '__main__':
    unittest.main()
