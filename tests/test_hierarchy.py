import json
import os
import shlex
import shutil
import subprocess
import threading
from concurrent.futures import ThreadPoolExecutor
from unittest import mock

from helpers import Home, load
from agentkit import (adopt, builtin, config, dispatch, govern, hook, journal, memory, norms,
                      seats, session, shell, store, todo)
from agentkit.i18n import t


class SetupDepth(Home):
    def test_lead_without_children_is_reported_at_depth_two(self):
        seats.set_governance('name:control')
        seats.admit('name:lead', lead=True)
        code, out, err = self.cli('setup', '--json')
        self.assertEqual(code, 0, err)
        report = json.loads(out)
        self.assertEqual((report['depth'], report['max_depth']), (2, 3))
        self.assertEqual(report['domains'], [{'id': seats.domain('name:lead'), 'lead': 'lead', 'seats': 0}])
        self.assertFalse(store.path('domains').exists())

    def test_setup_reports_one_two_and_three_levels_without_creating_domains(self):
        for depth in (1, 2, 3):
            if depth == 2:
                seats.set_governance('name:control')
            if depth == 3:
                seats.admit('name:lead', lead=True, name='榜单主管')
                seats.admit('name:work', parent='name:lead')
            for language, marker in (('en_US.UTF-8', f'Level {depth}'), ('zh_CN.UTF-8', f'当前 {depth} 级')):
                with self.subTest(depth=depth, language=language):
                    env = {'LANG': language}
                    code, out, err = self.cli('setup', '--json', env=env)
                    self.assertEqual(code, 0, err)
                    report = json.loads(out)
                    self.assertEqual((report['depth'], report['max_depth']), (depth, 3))
                    self.assertEqual(len(report['domains']), int(depth == 3))
                    if depth == 3:
                        self.assertEqual(report['domains'][0]['seats'], 1)
                        self.assertIn('榜单主管', report['domains'][0]['lead'])
                    code, out, err = self.cli('setup', env=env)
                    self.assertEqual(code, 0, err)
                    self.assertIn(marker, out)
                    if depth == 1:
                        self.assertIn('3 levels' if language.startswith('en') else '3 级（总控 + 业务主管', out)
                        self.assertEqual(self.cli('doctor', env=env)[0], 0)
                        self.assertFalse(self.home().exists())
                    self.assertFalse(store.path('domains').exists())

    def test_level_switch_preview_in_both_languages_is_read_only(self):
        from agentkit import shell

        def snapshot():
            return {p.relative_to(self.home()): (p.stat().st_mtime_ns, p.read_bytes() if p.is_file() else None)
                    for p in self.home().rglob('*')}

        for current in (1, 2, 3):
            if current == 2:
                seats.set_governance('name:control')
                seats.admit('name:direct')
                seats.admit('name:review', tags_=['journal'])
            if current == 3:
                seats.admit('name:lead', lead=True, adopt=['name:direct'])
                seats.admit('name:empty-lead', lead=True)
            before = snapshot()
            for target in (1, 2, 3):
                for language, marker in (('en_US.UTF-8', 'Level switch preview'), ('zh_CN.UTF-8', '级别切换预览')):
                    with self.subTest(current=current, target=target, language=language):
                        args = ('setup', '--level', str(target))
                        code, out, err = self.cli(*args, env={'LANG': language})
                        self.assertEqual(code, 0, err)
                        self.assertIn(marker, out)
                        code, out_json, err = self.cli(*args, '--json', env={'LANG': language})
                        self.assertEqual(code, 0, err)
                        plan = json.loads(out_json)
                        self.assertEqual((plan['level'], plan['target_level']), (current, target))
                        self.assertEqual(plan['tier'], int(current > 1))
                        self.assertEqual(plan['governance_id'], 'name:control' if current > 1 else None)
                        commands = [cmd for step in plan['steps'] for cmd in step['commands']]
                        if current == target:
                            self.assertEqual(commands, [])
                            self.assertIn('Already at level' if language.startswith('en') else '已处于', out)
                        elif target == 1:
                            self.assertEqual(commands, ['agent-kit seat governance --clear --quote "..."'])
                        elif current == 3:
                            self.assertIn('agent-kit seat flatten', commands)
                            self.assertIn('agent-kit seat demote name:empty-lead', commands)
                            self.assertEqual({d['seat_id']: d['seats'] for d in plan['domains']},
                                             {'name:lead': 1, 'name:empty-lead': 0})
                        elif current == 2:
                            self.assertEqual([seat['id'] for seat in plan['direct_work_seats']], ['name:direct'])
                            self.assertEqual(len([c for c in commands if '--adopt' in c]), 2)
                        else:
                            self.assertIn('agent-kit seat governance --quote "..."', commands)
                            self.assertTrue(any('--tags journal' in c for c in commands))
                        self.assertTrue(shell.read_only(f'agent-kit setup --level {target} --json'))
                        self.assertTrue(shell.read_only(f'agent-kit setup --json --level={target}'))
            self.assertEqual(snapshot(), before)
            if current == 1:
                self.assertFalse(self.home().exists())
        for option in ('--done', '--skip', '--reset'):
            self.assertEqual(self.cli('setup', '--level', '2', option)[0], 2)
            self.assertFalse(shell.read_only(f'agent-kit setup --level 2 {option}'))

    def test_setup_preview_does_not_create_bytecode_in_a_fresh_checkout(self):
        checkout = self.tmp / 'checkout'
        for part in ('agentkit', 'bin', 'policy'):
            shutil.copytree(store.REPO / part, checkout / part, ignore=shutil.ignore_patterns('__pycache__'))
        result = subprocess.run([str(checkout / 'bin' / 'agent-kit'), 'setup', '--level', '3', '--json'],
                                capture_output=True, text=True, cwd=self.project)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(list(checkout.rglob('__pycache__')), [])
        self.assertFalse(self.home().exists())


class LevelSwitches(Home):
    def start(self, name):
        with mock.patch.dict(os.environ, {'AGENT_KIT_SEAT': name}):
            self.assertEqual(self.run_hook('claude', self.claude('SessionStart', name, source='startup'))[2], 0)

    def say(self, name, words):
        self.run_hook('claude', self.claude('UserPromptSubmit', name, prompt=words))

    def seat(self, *args, sid='control', code=0):
        result, out, err = self.cli('seat', *args, env={'CLAUDE_CODE_SESSION_ID': sid})
        self.assertEqual(result, code, out + err)
        return out + err

    def appoint_governance(self):
        words = 'Make this the governance window'
        self.say('control', words)
        self.seat('governance', '--quote', words)
        self.assertEqual(seats.governance(), 'name:control')
        self.assertEqual(seats.tier(), 1)

    def test_scope_exemptions_ignore_unset_and_relative_paths(self):
        scratch, extra = self.tmp / 'scratch', self.tmp / 'extra'
        self.policy(scope_temp=['$TMPDIR', str(self.project / '${TMPDIR}'), 'relative', str(scratch)],
                    scope_extra=['relative-extra', str(extra)])
        cwd = os.getcwd()
        with mock.patch.dict(os.environ):
            os.environ.pop('TMPDIR', None)
            os.chdir(self.project)
            try:
                self.assertEqual(seats._scope_conflicts({'scope': [str(self.project)]},
                                                       {'scope': [str(self.project)]}), [])
                allowed = builtin.scope_allowed({'seat': 'name:work'})
                for directory in (scratch, extra):
                    self.assertIn(str(directory) + '/', allowed)
                    self.assertNotEqual(seats._scope_conflicts({'scope': [str(directory)]}, {}), [])
                self.assertTrue(journal.temporary(scratch / 'file'))
                self.assertFalse(journal.temporary(extra / 'file'))
                self.assertFalse(journal.temporary(self.project / '${TMPDIR}' / 'file'))
                self.assertFalse(journal.temporary('relative/file'))
                self.assertFalse(builtin.under(self.project / 'relative' / 'file', allowed))
                self.assertFalse(builtin.under(self.project / 'relative-extra' / 'file', allowed))
            finally:
                os.chdir(cwd)

    def test_other_policy_paths_keep_their_relative_bases(self):
        self.policy(seat_registry_import='$AGENT_KIT_TEST_REGISTRY/seats.json', norms_fixed=['*/AGENTS.md'],
                    todo_files_extra=['tasks.md'], durable_paths_extra=['notes/'], seat_session_files='sessions/*.id',
                    ephemeral_paths=['*/proj'], adopt={'todos': ['tasks.md']})
        cwd = os.getcwd()
        with mock.patch.dict(os.environ, {'AGENT_KIT_TEST_REGISTRY': 'imports'}):
            os.chdir(self.project)
            try:
                (self.project / 'sessions').mkdir()
                (self.project / 'sessions' / 'work.id').write_text('session')
                self.assertEqual(seats.import_source(), (self.home() / 'imports' / 'seats.json').resolve())
                self.assertTrue(norms.fixed(self.project / 'AGENTS.md'))
                self.assertTrue(config.extra_match(self.project / 'tasks.md', 'todo_files_extra'))
                self.assertTrue(config.extra_match(self.project / 'notes' / 'entry.md', 'durable_paths_extra'))
                self.assertEqual(seats.seat_name('session'), 'work')
                self.assertTrue(seats.ephemeral({'cwd': str(self.project)}))
                self.assertEqual([p.resolve() for p in adopt.todo_files()], [(self.project / 'tasks.md').resolve()])
                os.environ.pop('AGENT_KIT_TEST_REGISTRY')
                self.assertIsNone(seats.import_source())
            finally:
                os.chdir(cwd)

    def test_all_transitions_keep_data_and_allow_reupgrade(self):
        names = ('control', 'work-a', 'work-b', 'lead-b', 'review')
        for name in names:
            self.start(name)
        self.assertEqual(seats.tier(), 0)
        self.appoint_governance()  # 1 -> 2
        self.seat('admit', 'review', '--tags', 'journal')
        self.seat('new', 'lead-a', '--lead', '--name', 'Lead A', '--duty', 'Review supplies', '--adopt', 'work-a')
        self.start('lead-a')
        self.seat('admit', 'lead-b', '--lead', '--adopt', 'work-b')  # 2 -> 3
        domain_a, domain_b = (seats.lead_domain(f'name:lead-{letter}') for letter in ('a', 'b'))
        old_epoch = seats.membership('name:work-a')[1]
        self.assertEqual(session.load('work-a')['domain_epoch'], old_epoch)
        self.assertEqual(session.load('work-b')['domain'], domain_b)
        self.assertEqual({seats.domain('name:work-a'), seats.domain('name:work-b')}, {domain_a, domain_b})

        saved = [norms.global_file(), memory.global_dir() / 'fact.md']
        for name in (*names, 'lead-a'):
            saved.extend([memory.seat_dir('name:' + name) / 'fact.md', todo.file_of('name:' + name)])
        saved.extend(memory.domain_home(domain_id) / filename for domain_id in (domain_a, domain_b)
                     for filename in ('norms.md', 'memory/fact.md', 'rules/check.py'))
        for p in saved:
            store.write_text(p, f'Fixture for {p.name}\n')
        contents = {p: p.read_bytes() for p in saved}
        inbox_a = govern.add('proposal', 'Open in domain A', 'name:work-a')
        inbox_b = govern.add('proposal', 'Open in domain B', 'name:work-b')
        confirmation = govern.add('confirm', 'Pending rule approval', 'name:lead-a')
        closed = govern.add('proposal', 'Already closed', 'name:work-a')
        govern.close(closed, 'reason', 'already resolved')

        self.seat('demote', 'lead-a', sid='lead-b', code=1)
        self.seat('flatten', sid='work-a', code=1)
        self.seat('demote', 'lead-a')
        self.assertEqual(seats.membership('name:work-a'), ('', ''))
        self.assertNotEqual(seats.registry()['seats']['name:work-a']['domain_epoch'], old_epoch)
        self.assertEqual(session.load('work-a')['domain'], '')
        self.assertEqual(session.load('lead-a')['domain'], '')
        self.assertEqual(seats.domain('name:work-b'), domain_b)
        lead_a = seats.registry()['seats']['name:lead-a']
        self.assertEqual((lead_a['name'], lead_a['duty']), ('Lead A', 'Review supplies'))
        routes = {item['id']: item['handler'] for item in govern.inbox()['items']}
        self.assertEqual((routes[inbox_a], routes[inbox_b], routes[closed]), ('governance', domain_b, domain_a))
        self.assertEqual(routes[confirmation], 'governance')
        self.assertEqual(govern.close(confirmation, 'done', 'The domain has been archived.',
                                      actor=('name:control', 'control')), '')

        self.seat('admit', 'lead-a', '--lead', '--adopt', 'work-a')
        new_a = seats.domain('name:work-a')
        self.assertNotEqual(new_a, domain_a)
        inbox_new = govern.add('proposal', 'Open in the new domain', 'name:work-a')
        self.seat('flatten')  # 3 -> 2 with both leads active
        reg = seats.registry()
        self.assertFalse(any(v.get('leads_domain') or v.get('parent_domain') for v in reg['seats'].values()))
        self.assertEqual(set(reg['retired_domains']), {domain_a, domain_b, new_a})
        self.assertEqual(seats.reviewer(reg), 'name:review')
        routes = {item['id']: item['handler'] for item in govern.open_items()}
        self.assertEqual([routes[i] for i in (inbox_a, inbox_b, inbox_new)], ['governance'] * 3)

        words = '退回单窗口'
        self.say('control', words + '？请先解释影响。')
        self.seat('governance', '--clear', '--quote', words, code=1)
        for other in ('Please downgrade to level 2', '我们不取消总控'):
            self.say('control', other)
            self.seat('governance', '--clear', '--quote', other, code=1)
        self.say('work-a', words)
        self.seat('governance', '--clear', '--quote', words, sid='work-a', code=1)
        self.say('control', words)
        self.seat('governance', '--clear', '--quote', words)  # 2 -> 1
        reg = seats.registry()
        self.assertEqual((reg['governance'], reg['governance_sessions'], seats.tier()), ('', [], 0))
        self.assertTrue(reg['tier0_cleared'])
        self.appoint_governance()
        self.assertNotIn('tier0_cleared', seats.registry())
        self.seat('admit', 'lead-a', '--lead', '--adopt', 'work-a,work-b')
        domain_last = seats.domain('name:work-b')
        self.assertNotIn(domain_last, {domain_a, domain_b, new_a})
        inbox_last = govern.add('proposal', 'Pending during clear', 'name:work-b')
        words = 'Please clear governance and return to single-window use'
        self.say('control', words)
        self.seat('governance', '--clear', '--quote', words)  # 3 -> 1
        self.assertEqual(seats.tier(), 0)
        self.assertIn(domain_last, seats.registry()['retired_domains'])
        self.assertEqual(session.load('work-b')['domain'], '')
        self.assertEqual(next(item['handler'] for item in govern.open_items() if item['id'] == inbox_last), 'governance')
        self.assertEqual({p: p.read_bytes() for p in saved}, contents)
        self.appoint_governance()
        self.seat('admit', 'lead-b', '--lead', '--adopt', 'work-b')
        self.assertEqual(self.cli('doctor')[0], 0)

    def test_adopt_rolls_back_every_change_for_an_invalid_target(self):
        self.start('control')
        self.appoint_governance()
        self.seat('new', 'journal', '--tags', 'journal')
        self.seat('new', 'other-lead', '--lead')
        self.seat('new', 'other-child', '--parent', 'other-lead')
        self.seat('new', 'work-a', '--scope', str(self.project))
        self.seat('new', 'work-b', '--scope', str(self.tmp / 'elsewhere'))
        self.seat('new', 'lead', '--name', 'Original', '--duty', 'Original duty')
        self.start('work-a')
        path = store.path(seats.REGISTRY)
        before, membership = path.read_bytes(), session.load('work-a')
        for bad in ('work-b', 'control', 'journal', 'other-lead', 'other-child', 'lead', 'missing'):
            with self.subTest(target=bad):
                out = self.seat('admit', 'lead', '--lead', '--name', 'New name', '--scope', str(self.project),
                                '--adopt', f'work-a,{bad}', code=1)
                self.assertIn(f'cannot adopt name:{bad}', out)
                self.assertEqual(path.read_bytes(), before)
                self.assertEqual(session.load('work-a'), membership)
        self.seat('new', 'new-lead', '--lead', '--adopt', 'work-a,missing', code=1)
        self.seat('admit', 'lead', '--adopt', 'work-a', code=1)
        self.assertEqual(path.read_bytes(), before)
        self.seat('admit', 'lead', '--lead', '--adopt', 'work-a')
        self.seat('admit', 'lead', '--lead', '--adopt', 'work-b')
        self.assertEqual(seats.domain('name:work-a'), seats.domain('name:work-b'))

    def test_policy_blockers_leave_governance_and_domains_unchanged(self):
        self.start('control')
        self.appoint_governance()
        self.seat('new', 'lead', '--lead')
        words = 'Please return to single-window use'
        self.say('control', words)
        path = store.path(seats.REGISTRY)
        before = path.read_bytes()
        for values, keys in (({'strict': True}, ['strict']),
                             ({'governance_seat': 'control'}, ['governance_seat', 'strict']),
                             ({'strict': False}, ['governance_seat'])):
            self.policy(**values)
            out = self.seat('governance', '--clear', '--quote', words, code=1)
            self.assertIn(', '.join(keys), out)
            code, out, err = self.cli('setup', '--level', '1', '--json')
            self.assertEqual(code, 0, err)
            self.assertEqual(json.loads(out)['blockers'], keys)
            self.assertEqual(path.read_bytes(), before)

    def test_human_clear_preserves_an_empty_intentionally_cleared_registry(self):
        from agentkit import cli
        # Historical governance evidence can outlive the last registered seat.
        store.ensure_repo()
        store.write_json(store.path(seats.REGISTRY), {'governance': 'name:old', 'seats': {}})
        store.commit('fixture', paths=[store.path(seats.REGISTRY)])
        with mock.patch.object(cli, 'human', return_value=True), mock.patch('builtins.print'):
            self.assertEqual(cli.main(['seat', 'governance', '--clear']), 0)
        self.assertEqual(seats.registry()['seats'], {})
        self.assertEqual(seats.tier(), 0)
        self.start('control')
        self.appoint_governance()


class SessionBindings(Home):
    def setUp(self):
        super().setUp()
        self.directory = f'dir:{self.project.resolve()}'
        quote = 'Make this the governance window'
        self.prompt('cid-ceo', quote)
        self.ok('cid-ceo', 'seat', 'governance', '--name', 'CEO', '--quote', quote)

    def prompt(self, sid, text='Continue in this conversation'):
        out, err, code = self.run_hook('antigravity', {
            'hookEventName': 'PreInvocation', 'conversationId': sid, 'cwd': str(self.project),
            'lastUserInput': text, 'invocationNum': 0,
        })
        self.assertEqual(code, 0, out + err)
        return out

    def command(self, sid, *args):
        return self.cli(*args, env={'ANTIGRAVITY_CONVERSATION_ID': sid})

    def ok(self, sid, *args):
        code, out, err = self.command(sid, *args)
        self.assertEqual(code, 0, out + err)
        return out

    def denied(self, sid, *args):
        code, out, err = self.command(sid, *args)
        self.assertEqual(code, 1, out + err)
        return err

    def snapshot(self):
        return {p.relative_to(self.home()): (p.stat().st_mtime_ns, p.read_bytes() if p.is_file() else None)
                for p in self.home().rglob('*')}

    def test_shared_cwd_conversations_have_separate_roles_and_inboxes(self):
        assistant = 'name:ceo-assistant'
        lead = 'name:ranklist-lead'
        out = self.ok('cid-ceo', 'seat', 'new', 'ceo-assistant', '--name', 'CEO 助理',
                      '--duty', 'Review shared memory', '--tags', 'journal', '--session', 'cid-assistant')
        self.assertIn('bound to session cid-assistant', out)
        self.assertNotIn('AGENT_KIT_SEAT', out)
        self.ok('cid-ceo', 'seat', 'new', 'ranklist-lead', '--lead', '--name', '榜单主管',
                '--session', 'cid-ranklist')
        self.ok('cid-ceo', 'seat', 'new', 'agent-lead', '--lead', '--session', 'cid-agent')
        reg = seats.registry()
        self.assertEqual(reg['governance_sessions'], ['cid-ceo'])
        self.assertEqual(reg['seats'][assistant]['bound_sessions'], ['cid-assistant'])
        self.assertEqual(reg['seats'][assistant]['sessions'], ['cid-assistant'])
        self.assertEqual(reg['seats'][lead]['bound_sessions'], ['cid-ranklist'])
        item = govern.add('daily-review', 'Review marker for the assistant', dedupe='daily-review')
        for sid, seat in (('cid-ceo', self.directory), ('cid-other', self.directory),
                          ('cid-assistant', assistant), ('cid-ranklist', lead)):
            with self.subTest(sid=sid):
                if sid == 'cid-assistant':
                    with mock.patch.dict(os.environ, {'AGENT_KIT_SEAT': 'ranklist-lead'}):
                        out = self.prompt(sid)
                else:
                    out = self.prompt(sid)
                self.assertEqual(item in out, sid == 'cid-assistant')
                state = store.read_json(session._file(sid))
                self.assertEqual((state['seat'], state['cwd']), (seat, str(self.project)))
                self.assertEqual(seats.authorize(seat, sid, 'hierarchy'), sid == 'cid-ceo')
                self.assertEqual(seats.authorize(seat, sid, 'review'), sid == 'cid-assistant')
                self.assertEqual(bool(seats.lead_domain(seat, sid)), sid == 'cid-ranklist')

        rank_domain = seats.lead_domain(lead, 'cid-ranklist')
        agent_domain = seats.lead_domain('name:agent-lead', 'cid-agent')
        self.assertTrue(seats.authorize(lead, 'cid-ranklist', 'domain_write', rank_domain))
        self.assertFalse(seats.authorize(lead, 'cid-ranklist', 'domain_read', agent_domain))
        self.assertFalse(seats.authorize(lead, 'cid-ranklist', 'domain_write', agent_domain))
        self.assertIn(item, self.ok('cid-assistant', 'inbox'))
        self.assertNotIn(item, self.ok('cid-other', 'inbox'))
        self.denied('cid-other', 'seat', 'new', 'other-work', '--session', 'cid-new')

        before = self.snapshot()
        report = json.loads(self.ok('cid-ceo', 'setup', '--json'))
        self.assertEqual(report['depth'], 2)
        self.assertEqual(len(report['domains']), 2)
        self.assertEqual(report['journal'], ['CEO 助理 (ceo-assistant)'])
        diagnostics = self.ok('cid-ceo', 'doctor')
        self.assertIn('CEO 助理', diagnostics)
        self.assertNotRegex(diagnostics, r'(?m)^\s*!! ')
        self.assertEqual(before, self.snapshot())

    def test_binds_an_existing_conversation_before_its_next_hook(self):
        self.prompt('cid-existing', 'Original directory-seat message')
        path = session._file('cid-existing')
        self.assertEqual(store.read_json(path)['seat'], self.directory)
        self.ok('cid-ceo', 'seat', 'new', 'ceo-assistant', '--tags', 'journal',
                '--duty', 'Review shared memory', '--session', 'cid-existing')
        saved = store.read_json(path)
        self.assertEqual(saved['seat'], 'name:ceo-assistant')
        self.assertEqual(saved['prompt'], 'Original directory-seat message')
        self.assertIn('Review shared memory', self.prompt('cid-existing', 'Next message'))
        self.assertEqual(session.load('cid-existing')['seat'], 'name:ceo-assistant')

    def test_collision_and_domain_authority_checks(self):
        for slug, sid, opts in (('rank', 'cid-rank', ('--lead',)), ('agent', 'cid-agent', ('--lead',)),
                                ('review', 'cid-review', ('--tags', 'journal'))):
            self.ok('cid-ceo', 'seat', 'new', slug, *opts, '--session', sid)
            self.prompt(sid)
        self.ok('cid-agent', 'seat', 'new', 'agent-child', '--session', 'cid-agent-child')
        self.prompt('cid-existing')
        self.assertIn('bound to governance', self.denied('cid-ceo', 'seat', 'new', 'collision',
                                                         '--session', 'cid-ceo'))
        self.assertIn('already bound', self.denied('cid-ceo', 'seat', 'new', 'collision',
                                                   '--session', 'cid-rank'))
        other = self.tmp / 'directory-lead'
        other.mkdir()
        self.run_hook('antigravity', {'hookEventName': 'SessionStart', 'conversationId': 'cid-dir-lead',
                                      'cwd': str(other)})
        self.ok('cid-ceo', 'seat', 'admit', str(other), '--lead', '--session', 'cid-dir-lead')
        self.assertIn('lead seat', self.denied('cid-ceo', 'seat', 'new', 'collision', '--session', 'cid-dir-lead'))
        self.ok('cid-rank', 'seat', 'new', 'rank-child')
        before = store.read_json(store.path(seats.REGISTRY))
        for target, sid in (('name:review', 'cid-free'), ('name:agent-child', 'cid-free'),
                            (self.directory, 'cid-ceo'), ('name:rank-child', 'cid-agent-child'),
                            ('name:rank-child', 'cid-existing')):
            with self.subTest(target=target, sid=sid):
                self.denied('cid-rank', 'seat', 'admit', target, '--session', sid)
        self.denied('cid-rank', 'seat', 'new', 'extra-review', '--tags', 'journal', '--session', 'cid-free')
        self.denied('cid-rank', 'seat', 'new', 'extra-lead', '--lead', '--session', 'cid-free')
        self.assertEqual(store.read_json(store.path(seats.REGISTRY)), before)
        self.assertIn('bound to session', self.ok('cid-rank', 'seat', 'admit', 'name:rank-child',
                                                 '--session', 'cid-free'))
        self.prompt('cid-free')
        entry = seats.registry()['seats']['name:rank-child']
        self.assertEqual(entry['parent_domain'], seats.lead_domain('name:rank', 'cid-rank'))
        self.assertEqual(session.load('cid-free')['seat'], 'name:rank-child')

    def test_rename_keeps_binding_and_drop_releases_it(self):
        self.ok('cid-ceo', 'seat', 'new', 'review', '--tags', 'journal', '--session', 'cid-review')
        self.prompt('cid-review')
        self.ok('cid-ceo', 'seat', 'rename', 'review', '--to', 'assistant')
        self.assertEqual(seats.registry()['seats']['name:assistant']['bound_sessions'], ['cid-review'])
        self.assertEqual(store.read_json(session._file('cid-review'))['seat'], 'name:assistant')
        self.ok('cid-ceo', 'seat', 'drop', 'name:assistant')
        self.assertEqual(store.read_json(session._file('cid-review'))['seat'], self.directory)
        self.prompt('cid-review')
        self.assertFalse(seats.authorize(self.directory, 'cid-review', 'review'))
        self.assertFalse(seats.is_governance(self.directory, 'cid-review'))
        self.ok('cid-ceo', 'seat', 'admit', 'name:work', '--session', 'cid-review')
        self.assertEqual(store.read_json(session._file('cid-review'))['seat'], 'name:work')

    def test_registry_rejects_invalid_or_conflicting_bindings(self):
        self.ok('cid-ceo', 'seat', 'new', 'work', '--session', 'cid-work')
        path = store.path(seats.REGISTRY)
        for seat, value in ((self.directory, ['cid-other']), ('name:other', ['cid-work']),
                            ('name:other', ['cid-ceo']), ('name:other', ['cid-other', 'cid-other']),
                            ('name:other', ['']), ('name:other', ['../escape']), ('name:other', 'cid-other')):
            with self.subTest(seat=seat, value=value):
                raw = store.read_json(path)
                raw['seats'].setdefault(seat, {})['bound_sessions'] = value
                with self.assertRaisesRegex(ValueError, r'bound_sessions|bound to'):
                    seats._validate(raw)
        self.denied('cid-ceo', 'seat', 'new', 'invalid', '--session', '../escape')

    def test_binding_waits_for_an_in_progress_hook_save(self):
        sid = 'cid-existing'
        self.prompt(sid)
        saving, binding, release = (threading.Event() for _ in range(3))
        save, lock = session.save, session.lock

        def pause_first_save(key, state):
            if not saving.is_set():
                saving.set()
                if not release.wait(10):
                    raise TimeoutError('test hook was not released')
            return save(key, state)

        def watch_binding_lock(key):
            if saving.is_set():
                binding.set()
            return lock(key)

        with mock.patch.object(session, 'save', side_effect=pause_first_save), \
                mock.patch.object(session, 'lock', side_effect=watch_binding_lock), \
                ThreadPoolExecutor(max_workers=2) as pool:
            running = pool.submit(self.prompt, sid, 'Message from the running hook')
            try:
                self.assertTrue(saving.wait(5))
                mutate = pool.submit(seats.admit, 'name:work', session_id=sid, actor=(self.directory, 'cid-ceo'))
                self.assertTrue(binding.wait(5))
                self.assertFalse(mutate.done())
            finally:
                release.set()
            running.result(timeout=10)
            mutate.result(timeout=10)
        saved = store.read_json(session._file(sid))
        self.assertEqual(saved['seat'], 'name:work')
        self.assertEqual(saved['prompt'], 'Message from the running hook')


class RegistryRecovery(Home):
    def start(self, name):
        with mock.patch.dict(os.environ, {'AGENT_KIT_SEAT': name}):
            self.assertEqual(self.run_hook('claude', self.claude('SessionStart', name, source='startup'))[2], 0)

    def tool(self, tool, sid='control', **args):
        payload = self.claude('PreToolUse', sid, tool_name=tool, tool_input=args)
        code, out, err = self.cli('hook', '--harness', 'claude', input_text=json.dumps(payload))
        return out, err, code

    def test_drop_last_local_seat_keeps_imported_governance(self):
        source = self.tmp / 'windows.json'
        imported = {'control': {}, 'work': {'scope': [str(self.project)]}}
        store.write_json(source, imported)
        self.policy(governance_seat='control', seat_registry_import=str(source), scope_temp=[])
        path = store.path(seats.REGISTRY)
        directory_seat = f'dir:{self.tmp / "old-project"}'
        pending = {'name:waiting': {'session': 'waiting'}}
        store.write_json(path, {'seats': {directory_seat: {}}, 'pending': pending})
        store.write_json(store.path(*govern.INBOX), {'items': [
            {'id': 'I-0001', 'kind': 'admit-review', 'status': 'closed', 'ref': directory_seat}]})
        self.assertFalse(seats._registry_expected())
        self.start('control')
        self.start('work')

        code, out, err = self.cli('seat', 'drop', directory_seat, env={'CLAUDE_CODE_SESSION_ID': 'control'})
        self.assertEqual(code, 0, out + err)
        self.assertEqual(seats._load(path)['seats'], {})
        self.assertEqual(store.read_json(path)['pending'], pending)
        self.assertEqual(set(seats.registry()['seats']), {'name:control', 'name:work'})
        self.assertEqual(seats.governance(), 'name:control')
        self.assertEqual(self.tool('Read', 'work', file_path=str(self.project / 'input'))[2], 0)
        code, out, err = self.cli('seat', 'list', env={'CLAUDE_CODE_SESSION_ID': 'control'})
        self.assertEqual(code, 0, out + err)
        self.assertIn('name:work', out)
        self.assertEqual(self.tool('Bash', 'work', command='ls')[2], 0)
        self.assertEqual(self.tool('Write', 'work', file_path=str(self.project / 'allowed'))[2], 0)
        _, err, code = self.tool('Write', 'work', file_path=str(self.tmp / 'outside'))
        self.assertEqual(code, 2, err)
        self.assertIn('AK-seat-scope', err)

        # Imports for unrelated seats cannot stand in for a missing governance seat.
        store.write_json(source, {'work': imported['work']})
        with self.assertRaisesRegex(seats.RegistryError, 'wiped registry'):
            seats.registry()
        store.write_json(source, imported)
        saved = path.read_bytes()
        path.write_text('{}')
        with self.assertRaisesRegex(seats.RegistryError, 'pending name:waiting'):
            seats.registry()
        path.unlink()
        with self.assertRaisesRegex(seats.RegistryError, 'pending name:waiting'):
            seats.registry()
        memory.domain_home('d-lost').mkdir(parents=True)
        with self.assertRaisesRegex(seats.RegistryError, 'missing registry'):
            seats.registry()
        path.write_text('{}')
        with self.assertRaisesRegex(seats.RegistryError, 'wiped registry'):
            seats.registry()
        memory.domain_home('d-lost').rmdir()
        path.write_bytes(saved)
        self.assertEqual(set(seats.registry()['seats']), {'name:control', 'name:work'})

    def test_cannot_drop_governance_or_write_an_unreadable_candidate(self):
        store.ensure_repo()
        seats.set_governance('name:control')
        self.start('control')
        path = store.path(seats.REGISTRY)
        before = path.read_bytes()

        code, out, err = self.cli('seat', 'drop', 'control', env={'CLAUDE_CODE_SESSION_ID': 'control'})
        self.assertEqual(code, 1, out + err)
        self.assertIn('cannot drop the governance seat', err)
        with self.assertRaisesRegex(ValueError, 'wiped registry'):
            with seats._edit() as (raw, _):
                raw.clear()
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(seats.governance(), 'name:control')

    def test_empty_or_missing_registry_ignores_invalid_history_and_review_items(self):
        store.ensure_repo()
        path = store.path(seats.REGISTRY)
        store.write_json(store.path(*govern.INBOX), {'items': [{'kind': 'admit-review', 'status': 'closed'}]})
        for contents in ('{', '{"governance":"name:control","governance":""}', '{"seats":{"name:work":0}}',
                         '[' * 2000 + ']' * 2000):
            with self.subTest(contents=contents[:80]):
                path.write_text(contents)
                store.commit('fixture', paths=[path])
                path.write_text('{}')
                self.assertEqual(seats.registry()['seats'], {})
                path.unlink()
                self.assertEqual(seats.registry()['seats'], {})

    def test_registry_skips_history_with_invalid_utf8(self):
        store.ensure_repo()
        path = store.path(seats.REGISTRY)
        healthy = {'seats': {'name:work': {}}}
        store.write_json(path, healthy)
        store.commit('valid registry fixture', paths=[path])
        path.write_bytes(b'{"seats": {"name:work": {"duty": "\xff"}}}')
        store.commit('invalid UTF-8 registry fixture', paths=[path])

        store.write_json(path, healthy)
        code, out, err = self.cli('doctor')
        self.assertEqual(code, 0, out + err)
        path.write_text('{}')
        with self.assertRaisesRegex(seats.RegistryError, 'missing local registry entries: seat name:work'):
            seats.registry()

    def test_upgrade_detects_an_empty_legacy_import_install(self):
        from agentkit import config

        # Captured from SessionStart using git archive HEAD before the upgrade.
        legacy = load('legacy-import-registry.json')
        source = self.tmp / 'windows.json'
        store.write_json(source, {'control': {}, 'work': {}})
        self.policy(governance_seat='control', seat_registry_import=str(source))
        store.ensure_repo()
        store.write_json(store.path('config.json'), legacy['config'])
        path = store.path(seats.REGISTRY)
        registry = legacy['registry']
        directory = f'dir:{self.project.resolve()}'
        registry['seats'][directory] = registry['seats'].pop('dir:PROJECT')
        store.write_json(path, registry)
        store.commit('legacy fixture', paths=[path])
        self.assertIn(directory, seats.registry()['seats'])
        self.assertFalse(config.config().get('seat_registry_required'))
        store.write_json(source, {})
        path.write_text('{}')
        with self.assertRaisesRegex(seats.RegistryError, 'wiped registry'):
            seats.registry()
        path.unlink()
        with self.assertRaisesRegex(seats.RegistryError, 'missing registry'):
            seats.registry()

    def test_legacy_history_detects_independent_losses_without_required_flag(self):
        source = self.tmp / 'windows.json'
        self.policy(governance_seat='control', seat_registry_import=str(source))
        store.ensure_repo()
        directory = f'dir:{self.project.resolve()}'
        local = {'seats': {directory: {'scope': [str(self.project)]}},
                 'pending': {'name:waiting': {'session': 'waiting'}}}
        path = store.path(seats.REGISTRY)
        store.write_json(path, local)
        store.commit('last usable fixture', paths=[path])
        store.write_json(path, {'seats': {directory: {'unknown': True}}})
        store.commit('malformed fixture', paths=[path])
        self.assertFalse(config.config().get('seat_registry_required'))
        self.assertFalse(store.state(seats.IMPORT_CACHE).exists())

        store.write_json(source, {'work': {}})
        path.write_text('{}')
        with self.assertRaisesRegex(seats.RegistryError, 'missing or invalid imported governance seat name:control') as err:
            seats.registry()
        self.assertEqual(err.exception.path, source.resolve())

        store.write_json(source, {'control': {}, 'work': {}})
        for raw, lost in (({'pending': local['pending']}, f'seat {directory}'),
                          ({'seats': local['seats']}, 'pending name:waiting')):
            with self.subTest(lost=lost):
                store.write_json(path, raw)
                with self.assertRaises(seats.RegistryError) as err:
                    seats.registry()
                self.assertIn(lost, str(err.exception))
        store.write_json(path, local)
        self.assertIn(directory, seats.registry()['seats'])
        store.write_json(source, {'work': {}})
        with_local_governance = dict(local, seats={**local['seats'], 'name:control': {}})
        for raw in (local, with_local_governance):
            store.write_json(path, raw)
            with self.assertRaisesRegex(seats.RegistryError, 'imported governance seat name:control'):
                seats.registry()

    def test_bad_import_keeps_cached_scope_and_reports_the_source(self):
        source = self.tmp / 'windows.json'
        data = {'control': {}, 'work': {'scope': [str(self.project)]}}
        store.write_json(source, data)
        self.policy(governance_seat='control', seat_registry_import=str(source), scope_temp=[])
        store.write_json(store.path(seats.REGISTRY), {'seats': {f'dir:{self.tmp / "other"}': {}}})
        self.start('work')
        outside = str(self.tmp / 'outside')
        for contents in ('{', '[]', None):
            with self.subTest(contents=contents):
                if contents is None:
                    source.unlink()
                else:
                    source.write_text(contents)
                _, err, code = self.tool('Write', 'work', file_path=outside)
                self.assertEqual(code, 2, err)
                self.assertIn('AK-seat-scope', err)
                self.assertEqual(self.tool('Write', 'work', file_path=str(self.project / 'allowed'))[2], 0)
                code, out, err = self.cli('doctor')
                self.assertEqual(code, 1, out + err)
                self.assertIn(str(source.resolve()), out)
                self.assertIn('using the last valid import', out)

        replacement = self.tmp / 'replacement.json'
        self.policy(seat_registry_import=str(replacement))
        replacement.write_text('[]')
        with self.assertRaises(seats.RegistryError) as raised:
            seats.registry()
        self.assertEqual(raised.exception.path, replacement.resolve())
        _, err, code = self.tool('Write', 'work', file_path=outside)
        self.assertEqual(code, 2, err)
        self.assertIn('AK-seat-registry', err)
        self.assertIn(f'json.tool {replacement.resolve()}', err)
        self.assertNotIn('restore --source=', err)

    def test_invalid_imported_window_is_skipped_and_other_windows_keep_working(self):
        source = self.tmp / 'windows.json'
        store.write_json(source, {'control': {}, 'bad': {'scope': [False]}, 'work': {'scope': [str(self.project)]}})
        self.policy(governance_seat='control', seat_registry_import=str(source), scope_temp=[])
        self.start('work')
        self.start('bad')
        self.assertEqual(set(seats.registry()['seats']), {'name:control', 'name:work'})
        path = str(self.project / 'ordinary')
        self.assertEqual(self.tool('Write', 'work', file_path=path)[2], 0)
        _, err, code = self.tool('Write', 'bad', file_path=path)
        self.assertEqual(code, 2, err)
        self.assertIn('invalid registry import', err)
        code, out, err = self.cli('doctor')
        self.assertEqual(code, 1, out + err)
        self.assertIn(f'{source.resolve()}: name:bad: invalid scope', out)

    def test_import_cache_keeps_last_jointly_valid_snapshot(self):
        seats.set_governance('name:control')
        seats.admit('name:lead', lead=True)
        source = self.tmp / 'windows.json'
        self.policy(seat_registry_import=str(source))
        store.write_json(source, {'lead': {'duty': 'valid duty'}})
        self.assertEqual(seats.registry()['seats']['name:lead']['duty'], 'valid duty')
        cache = store.state(seats.IMPORT_CACHE)
        previous = cache.read_bytes()

        store.write_json(source, {'lead': {'tags': ['journal']}})
        with self.assertRaisesRegex(seats.RegistryError, 'name:lead: journal must be directly under governance') as err:
            seats.registry()
        self.assertEqual(err.exception.path, source.resolve())
        self.assertTrue(err.exception.imported)
        self.assertEqual(cache.read_bytes(), previous)

        store.write_json(source, {'lead': {'scope': [False]}})
        self.assertIn('name:lead', seats.registry().invalid_imports)
        self.assertEqual(cache.read_bytes(), previous)
        source.write_text('{')
        recovered = seats.registry()
        self.assertEqual(recovered['seats']['name:lead']['duty'], 'valid duty')
        self.assertIn('using the last valid import', recovered.import_issues[0])

    def test_recovery_checks_read_subcommands_and_local_rules_at_pre_tool_use(self):
        self.start('work')
        self.policy(read_commands_extra=['pair ls', 'window_registry.py list|check|pending', 'legacy-pair'])
        store.write_text(store.path('rules', 'legacy.py'), """
def check(event, ctx):
    if event['tool'].get('command') == 'legacy-pair change' and not ctx['governance']:
        return 'legacy change needs governance'

RULES = [dict(id='LOCAL-legacy', check=check)]
""")
        store.write_text(store.path('rules', 'private.md'), """---
name: LOCAL-private
when:
  event: shell
  match: ^pair ls private$
action: block
---
Private window list.
""")
        store.path(seats.REGISTRY).write_text('{')
        for command in ('pair ls', 'window_registry.py list', 'window_registry.py check item',
                        'window_registry.py pending', 'legacy-pair ls', 'git remote -v',
                        'git remote --verbose get-url origin'):
            with self.subTest(command=command):
                self.assertEqual(self.tool('Bash', 'work', command=command), ('', '', 0))
        for command, rule in (('pair change', 'AK-seat-registry'), ('pair', 'AK-seat-registry'),
                              ('window_registry.py update item', 'AK-seat-registry'),
                              ('git remote -v add x url', 'AK-seat-registry'),
                              ('legacy-pair change', 'LOCAL-legacy'), ('pair ls private', 'LOCAL-private')):
            with self.subTest(command=command):
                _, err, code = self.tool('Bash', 'work', command=command)
                self.assertEqual(code, 2, err)
                self.assertIn(rule, err)

    def test_unreadable_registry_allows_diagnosis_and_blocks_writes(self):
        self.start('control')
        seats.set_governance('name:control')
        self.policy(read_commands_extra=['touch', 'custom-inspect'])
        path = store.path(seats.REGISTRY)
        target = shlex.quote(str(self.project / 'outside'))
        home = shlex.quote(str(self.home()))
        for contents, reason in (('{', 'Expecting property name'),
                                 ('{"seats": []}', 'invalid seats'),
                                 ('{"seats": {}, "pending": {}}', 'wiped registry')):
            with self.subTest(reason=reason):
                path.write_text(contents)
                self.assertEqual(self.tool('Read', file_path=str(path)), ('', '', 0))
                self.assertEqual(self.tool('AskUserQuestion', questions=[]), ('', '', 0))
                for read in (f'cat {shlex.quote(str(path))}', f'git -C {home} log --oneline -- seats.json | head -5',
                             'agent-kit seat list', 'agent-kit inbox list', 'agent-kit inbox show I-0001',
                             'agent-kit off --all', 'agent-kit on --all', 'custom-inspect input.txt', 'LC_ALL=C sort input.txt',
                             'env LC_ALL=C sort input.txt', 'command cat input.txt',
                             'agent-kit doctor && agent-kit status', f'{shlex.quote(str(store.REPO / "bin/agent-kit"))} status'):
                    self.assertEqual(self.tool('Bash', command=read), ('', '', 0), read)
                for write in (f'touch {target}', f'sed -i.bak s/a/b/ {target}', f'sed -I.bak s/a/b/ {target}',
                              f'agent-kit seat list > {target}', 'sudo cat input.txt', 'env PATH=/tmp sort input.txt',
                              f'agent-kit doctor && touch {target}', f'agent-kit status | tee {target}',
                              f'git -C {home} restore --source=HEAD --worktree -- seats.json',
                              f'agent-kit off --all > {target}', 'agent-kit seat admit worker',
                              'agent-kit seat governance --clear', 'agent-kit inbox close I-0001',
                              'env AGENT_KIT_HOME=/tmp/other agent-kit seat list'):
                    _, err, code = self.tool('Bash', command=write)
                    self.assertEqual(code, 2, write)
                    self.assertIn('AK-seat-registry', err)
                _, err, code = self.tool('Write', file_path=str(self.project / 'outside'))
                self.assertEqual(code, 2, err)
                for part in (reason, 'agent-kit doctor', 'agent-kit status', 'git -C', 'restore --source=REVISION',
                             'agent-kit seat list'):
                    self.assertIn(part, err)
                for command in (('doctor',), ('status',), ('seat', 'admit', 'worker')):
                    code, out, err = self.cli(*command, env={'CLAUDE_CODE_SESSION_ID': 'control'})
                    self.assertEqual(code, 1, out + err)
                    self.assertIn(reason, out + err)
                self.assertEqual(path.read_text(), contents)

    def test_unreadable_registry_keeps_private_reads_blocked(self):
        store.write_text(store.path(seats.REGISTRY), '{')
        for target, rule in ((store.path('domains', 'd-other', 'note.md'), 'AK-governance-files'),
                             (store.path('seats', 'other', 'note.md'), 'AK-governance-files'),
                             (self.project / 'private-key.pem', 'AK-private-key')):
            store.write_text(target, 'fixture')
            alias = self.project / 'alias.txt'
            alias.symlink_to(target)
            for path in (target, alias):
                with self.subTest(path=path):
                    for tool, args in (('Read', {'file_path': str(path)}),
                                       ('Bash', {'command': f'cat {shlex.quote(str(path))}'})):
                        _, err, code = self.tool(tool, **args)
                        self.assertEqual(code, 2, err)
                        self.assertIn(rule, err)
            alias.unlink()
        for part in ('domains', 'seats'):
            _, err, code = self.tool('Grep', path=str(self.home()), pattern='fixture')
            self.assertEqual(code, 2, err)
            self.assertIn('AK-governance-files', err)
            _, err, code = self.tool('Bash', command=f'ls {shlex.quote(str(self.home() / part))}')
            self.assertEqual(code, 2, err)
            self.assertIn('AK-governance-files', err)
        _, err, code = self.tool('Bash', command=f'git -C {shlex.quote(str(self.home()))} stash show -p')
        self.assertEqual(code, 2, err)
        self.assertIn('AK-governance-files', err)

    def test_cli_recovery_lists_available_data_and_requires_governance_to_pause(self):
        store.ensure_repo()
        seats.set_governance('name:control')
        self.start('control')
        self.start('work')
        own = govern.add('proposal', 'own item', 'name:work')
        other = govern.add('proposal', 'private item', 'name:other')
        path = store.path(seats.REGISTRY)
        path.write_text('{')
        work = {'CLAUDE_CODE_SESSION_ID': 'work'}
        control = {'CLAUDE_CODE_SESSION_ID': 'control'}
        store.write_json(store.state('paused.json'), {'sessions': ['control']})
        for args, env, marker in ((('seat', 'list'), work, 'name:work'), (('inbox', 'list'), work, own),
                                  (('inbox', 'show', own), work, 'own item'),
                                  (('inbox', 'show', other), control, 'private item')):
            code, out, err = self.cli(*args, env=env)
            self.assertEqual(code, 0, out + err)
            self.assertIn(marker, out)
            self.assertIn('registry is unavailable', err)
            if env == work:
                self.assertNotIn('private item', out)
        self.assertEqual(self.cli('inbox', 'show', other, env=work)[0], 1)
        quote = 'Please pause all rules now'
        self.run_hook('claude', self.claude('UserPromptSubmit', 'work', prompt=quote))
        self.assertEqual(self.cli('off', '--all', '--quote', quote, env=work)[0], 1)
        self.assertEqual(self.cli('off', '--all', '--quote', quote, env=control)[0], 1)
        self.run_hook('claude', self.claude('UserPromptSubmit', 'control', prompt=quote))
        for kind, args, expected in (('Read', {'file_path': 'ordinary'}, 0), ('Write', {'file_path': 'ordinary'}, 2),
                                     ('Read', {'file_path': str(self.home() / 'seats/other/note.md')}, 2)):
            self.assertEqual(self.tool(kind, **args)[2], expected)
        self.assertEqual(self.cli('off', '--all', '--quote', quote, env=control)[0], 0)
        resume = 'Please resume all rules now'
        self.run_hook('claude', self.claude('UserPromptSubmit', 'control', prompt=resume))
        self.assertEqual(self.cli('on', '--all', '--quote', resume, env=control)[0], 0)
        self.assertFalse(store.read_json(store.state('paused.json'))['all'])
        self.assertEqual(path.read_text(), '{')

    def test_terminal_pause_resume_and_uninstall_are_independent_of_registry(self):
        from agentkit import cli, install

        self.start('control')
        store.write_text(store.path(seats.REGISTRY), '{')
        with mock.patch.object(cli, 'human', return_value=True), mock.patch('builtins.print'), \
                mock.patch.object(install, 'uninstall', return_value=[]) as uninstall, \
                mock.patch.object(seats, 'registry', side_effect=AssertionError('registry must not be read')), \
                mock.patch.object(seats, '_load', side_effect=AssertionError('registry must not be read')):
            self.assertEqual(cli.main(['off', '--all']), 0)
            self.assertTrue(store.read_json(store.state('paused.json'))['all'])
            before = self.claude('PreToolUse', 'control', tool_name='Write', tool_input={'file_path': 'file'})
            self.assertEqual(self.run_hook('claude', before)[2], 0)
            self.assertEqual(cli.main(['on', '--all']), 0)
            self.assertFalse(store.read_json(store.state('paused.json'))['all'])
            self.assertEqual(cli.main(['uninstall']), 0)
            uninstall.assert_called_once_with()
        _, err, code = self.tool('Write', file_path='file')
        self.assertEqual(code, 2, err)
        self.assertIn('AK-seat-registry', err)

    def test_cli_recovery_pause_and_resume_only_the_session_quoting_the_user(self):
        seats.set_governance('name:control')
        self.start('control')
        self.start('work')
        path = store.state('paused.json')
        original = {'all': False, 'projects': [str(self.tmp / 'unrelated')], 'sessions': ['other']}
        store.write_json(path, original)
        store.path(seats.REGISTRY).write_text('{')
        quote = 'Please pause this session now'
        env = {'CLAUDE_CODE_SESSION_ID': 'control'}
        self.run_hook('claude', self.claude('UserPromptSubmit', 'work', prompt=quote))
        self.assertEqual(self.cli('off', '--quote', quote, env=env)[0], 1)
        self.assertEqual(self.cli('off', '--quote', quote, env={'CLAUDE_CODE_SESSION_ID': 'unknown'})[0], 1)
        self.assertEqual(store.read_json(path), original)
        self.run_hook('claude', self.claude('UserPromptSubmit', 'control', prompt=quote))
        code, out, err = self.cli('off', '--quote', quote, env=env)
        self.assertEqual(code, 0, out + err)
        self.assertEqual(store.read_json(path), dict(original, sessions=['other', 'control']))
        resume = 'Please resume this session now'
        self.assertEqual(self.cli('on', '--quote', resume, env=env)[0], 1)
        self.run_hook('claude', self.claude('UserPromptSubmit', 'control', prompt=resume))
        code, out, err = self.cli('on', '--quote', resume, env=env)
        self.assertEqual(code, 0, out + err)
        self.assertEqual(store.read_json(path), original)

    def test_named_strict_scope_does_not_register_directory_sessions(self):
        self.policy(strict=True, strict_scope='named', governance_seat='control')
        for event, sid in (('SessionStart', 'directory-start'), ('UserPromptSubmit', 'directory-prompt')):
            self.assertEqual(self.run_hook('claude', self.claude(event, sid, prompt='Hello'))[2], 0)
            state = session.load(sid)
            self.assertEqual(state['seat'], f'dir:{self.project.resolve()}')
            self.assertEqual(state['seat_status'], 'known')
            self.assertEqual(self.tool('Write', sid, file_path=str(self.project / 'file'))[2], 0)
        self.assertFalse(store.path(seats.REGISTRY).exists())
        self.assertFalse(govern.inbox()['items'])

    def test_named_scope_without_strict_still_auto_registers_directory_sessions(self):
        self.policy(strict=False, strict_scope='named')
        for tier, cwd in ((0, self.project), (1, self.tmp / 'other-project')):
            if tier:
                seats.set_governance('name:control')
                cwd.mkdir()
            sid = f'directory-{tier}'
            self.assertEqual(self.run_hook('claude', self.claude('SessionStart', sid, cwd, source='startup'))[2], 0)
            self.assertIn(f'dir:{cwd.resolve()}', seats.registry()['seats'])
        self.assertEqual([it['kind'] for it in govern.open_items()], ['admit-review'])

    def test_ephemeral_paths_resolve_aliases_before_registry_reads(self):
        real = self.tmp / 'real'
        directory = real / 'worker-1'
        directory.mkdir(parents=True)
        alias = self.tmp / 'alias'
        alias.symlink_to(real, target_is_directory=True)
        store.write_text(store.path(seats.REGISTRY), '{')
        with mock.patch.object(seats, 'registry', side_effect=AssertionError('ephemeral reads no registry')), \
                mock.patch.object(seats, '_load', side_effect=AssertionError('ephemeral reads no registry')):
            for sid, cwd, pattern in (('worker-a', alias / directory.name, real / 'worker-*'),
                                      ('worker-b', directory, alias / 'worker-*')):
                self.policy(strict=True, ephemeral_paths=[str(pattern)])
                start = self.claude('SessionStart', sid, cwd, source='startup')
                self.assertEqual(self.run_hook('claude', start), ('', '', 0))
                self.assertTrue(session.load(sid)['ephemeral'])
                before = self.claude('PreToolUse', sid, cwd, tool_name='Bash', tool_input={'command': 'git push --force'})
                _, err, code = self.run_hook('claude', before)
                self.assertEqual(code, 2, err)
                self.assertIn('AK-force-push', err)


class Hierarchy(Home):
    def setUp(self):
        super().setUp()
        self.policy(scope_temp=[str(self.tmp / 'scratch')])
        self.rank = self.tmp / 'ranklist'
        self.agent = self.tmp / 'agent'
        self.reads = self.tmp / 'inputs'
        for path in (self.rank, self.agent, self.reads):
            path.mkdir()
        self.start('control', 'control')
        seats.set_governance('name:control')
        self.ok('control', 'seat', 'new', 'ranklist-lead', '--lead', '--scope', str(self.rank),
                '--read-scope', str(self.reads))
        self.ok('control', 'seat', 'new', 'agent-lead', '--lead', '--scope', str(self.agent))
        self.start('rl', 'ranklist-lead')
        self.start('al', 'agent-lead')
        self.rank_domain = seats.domain('name:ranklist-lead', 'rl')
        self.agent_domain = seats.domain('name:agent-lead', 'al')
        self.ok('rl', 'seat', 'new', 'rank-child')
        self.ok('al', 'seat', 'new', 'agent-child', '--parent', 'agent-lead')
        self.ok('control', 'seat', 'new', 'direct')
        for name in ('rank-child', 'agent-child', 'direct'):
            self.start(name, name)

    def start(self, sid, name=None, *, cwd=None, transcript=''):
        if name:
            os.environ['AGENT_KIT_SEAT'] = name
        try:
            return self.run_hook('claude', self.claude('SessionStart', sid, cwd, source='startup',
                                                       transcript_path=str(transcript)))[0]
        finally:
            os.environ.pop('AGENT_KIT_SEAT', None)

    def command(self, sid, *args):
        return self.cli(*args, env={'CLAUDE_CODE_SESSION_ID': sid})

    def ok(self, sid, *args):
        code, out, err = self.command(sid, *args)
        self.assertEqual(code, 0, out + err)
        return out

    def denied(self, sid, *args):
        code, out, err = self.command(sid, *args)
        self.assertEqual(code, 1, out + err)
        return out + err

    def prompt(self, sid, text='continue'):
        return self.run_hook('claude', self.claude('UserPromptSubmit', sid, prompt=text))[0]

    def turn(self, sid, text):
        self.prompt(sid, text)
        self.run_hook('claude', self.claude('Stop', sid, last_assistant_message='Done.'))

    def write(self, sid, path, content='', *, finish=False):
        args = dict(tool_name='Write', tool_input={'file_path': str(path), 'content': content})
        result = self.run_hook('claude', self.claude('PreToolUse', sid, **args))
        if finish and not result[2]:
            store.write_text(path, content)
            return self.run_hook('claude', self.claude('PostToolUse', sid, **args))
        return result

    def note(self, directory, name, desc='Shared fact', body='Read `/app/catalog.sql`.'):
        path = directory / (name + '.md')
        store.write_text(path, f'---\nname: {name}\ndescription: {desc}\nmetadata:\n  type: fact\nsource: user\n---\n{body}\n')
        return path

    def transcript(self, sid, name, text):
        f = self.tmp / (sid + '.jsonl')
        store.write_text(f, json.dumps({'type': 'user', 'message': {'content': text}}) + '\n')
        self.start(sid, name, transcript=f)
        return f

    def domain_rule(self, directory, name='no-drop', pattern='domain-demo', *, action='block', sample=None, note='Domain guard'):
        path = directory / f'{name}.md'
        sample = sample or f'echo {pattern}'
        content = (f'---\nname: {name}\ndescription: {note}\nmetadata:\n  type: rule\nsource: user\n'
                   f'when:\n  event: shell\n  pattern: {pattern}\naction: {action}\n'
                   'fields:\n  reversible: yes\n  evidence: user\n  detect: shell text\n'
                   f'examples: {json.dumps({"block": [sample], "pass": ["echo ordinary"]})}\n---\n{note}\n')
        return path, content

    def bash(self, sid, command, event='PreToolUse', *, cwd=None):
        return self.run_hook('claude', self.claude(event, sid, cwd, tool_name='Bash', tool_input={'command': command}))

    def test_domain_rule_runtime_and_try_use_the_seats_domain(self):
        path, content = self.domain_rule(memory.domain_dir(self.rank_domain))
        blocked = self.rank_domain + ':no-drop'
        self.ok('control', 'seat', 'new', 'review', '--tags', 'journal')
        self.start('review', 'review')
        self.assertEqual(self.write('rank-child', path, content)[2], 2)
        self.assertEqual(self.write('review', path, content)[2], 2)
        self.assertEqual(self.write('al', path, content)[2], 2)
        self.assertEqual(self.write('rl', store.path('rules', 'extra.py'))[2], 2)
        self.assertEqual(self.write('rl', store.path('policy.json'))[2], 2)
        self.assertEqual(self.write('rl', memory.global_dir() / path.name, content)[2], 2)
        self.assertEqual(self.write('rl', path, content, finish=True)[2], 0)
        for sid in ('rl', 'rank-child', 'control', 'review', 'direct', 'al', 'agent-child'):
            with self.subTest(sid=sid):
                _, err, code = self.bash(sid, 'echo domain-demo')
                expected = sid in ('rl', 'rank-child')
                self.assertEqual(code, 2 if expected else 0, err)
                self.assertEqual(blocked in err, expected)
        for harness in ('claude', 'codex', 'antigravity'):
            for seat in ('ranklist-lead', 'rank-child', 'agent-lead', 'agent-child', 'control', 'review', 'direct'):
                code, out, err = self.command('control', 'rules', 'try', '--harness', harness, '--seat', seat, 'echo domain-demo')
                expected = seat in ('ranklist-lead', 'rank-child')
                self.assertEqual(code, 2 if expected else 0, (harness, seat, out, err))
                self.assertEqual(blocked in out, expected)
        self.assertEqual(self.command('rl', 'rules', 'try', '--seat', 'rank-child', 'echo domain-demo')[0], 2)
        self.assertEqual(self.command('rank-child', 'rules', 'try', 'echo domain-demo')[0], 2)
        self.denied('rl', 'rules', 'try', '--seat', 'agent-child', 'echo domain-demo')
        self.assertIn(blocked, self.ok('control', 'rules', 'list'))
        self.ok('control', 'rules', 'test')

    def test_domain_confirmation_health_and_hits_are_independent(self):
        from agentkit.daily import rule_hits

        self.policy(confirm_new_rules=True)
        a, text = self.domain_rule(memory.domain_dir(self.rank_domain))
        b, failing = self.domain_rule(memory.domain_dir(self.agent_domain), sample='echo different')
        aid, bid = (f'{domain}:no-drop' for domain in (self.rank_domain, self.agent_domain))
        self.assertIn('runs as a trial', self.write('rl', a, text, finish=True)[1])
        self.assertIn('runs as a trial', self.write('al', b, failing, finish=True)[1])
        pending = {i['ref']: i for i in govern.open_items() if i['kind'] == 'confirm'}
        self.assertEqual(pending[aid]['handler'], self.rank_domain)
        self.assertEqual(pending[bid]['handler'], self.agent_domain)
        self.assertNotIn(pending[bid]['id'], self.ok('rl', 'inbox', 'list'))
        self.denied('rl', 'inbox', 'close', pending[aid]['id'], '--left', 'done', '--note', 'trying direct completion')
        self.assertEqual(self.bash('rank-child', 'echo domain-demo')[2], 0)
        self.assertEqual(self.bash('agent-child', 'echo domain-demo')[2], 0)
        quote = 'yes confirm no-drop'
        self.denied('rl', 'memory', 'confirm', 'no-drop', '--quote', quote)
        self.prompt('rl', quote)
        self.denied('rank-child', 'memory', 'confirm', 'no-drop', '--quote', quote)
        self.denied('rl', 'memory', 'confirm', 'no-drop', '--domain', 'agent-lead', '--quote', quote)
        self.ok('rl', 'memory', 'confirm', 'no-drop', '--quote', quote)
        self.assertEqual(self.bash('rank-child', 'echo domain-demo')[2], 2)
        self.assertEqual(self.bash('agent-child', 'echo domain-demo')[2], 0)
        confirmed = store.read_json(store.path(*govern.CONFIRMED))
        self.assertIn(aid, confirmed)
        self.assertNotIn(bid, confirmed)
        self.assertEqual((rule_hits()[aid], rule_hits()[bid]), (2, 2))
        self.prompt('control', quote)
        self.ok('control', 'memory', 'confirm', 'no-drop', '--domain', self.agent_domain, '--quote', quote)
        self.assertEqual(self.bash('agent-child', 'echo domain-demo')[2], 0)
        failures = self.denied('control', 'rules', 'test')
        self.assertIn(f'FAIL {bid}', failures)
        self.assertNotIn(f'FAIL {aid}', failures)
        health = store.read_json(store.state('rule-health.json'))
        self.assertIn(bid, health)
        self.assertNotIn(aid, health)
        edited = text.replace('description: Domain guard', 'description: Edited metadata')
        self.write('rl', a, edited, finish=True)
        self.assertEqual(self.bash('rank-child', 'echo domain-demo')[2], 0)
        self.write('rl', a, text, finish=True)
        self.assertEqual(self.bash('rank-child', 'echo domain-demo')[2], 0)

    def test_rule_move_and_disable_keep_global_and_builtin_rules_active(self):
        self.policy(confirm_new_rules=True)
        a, text = self.domain_rule(memory.domain_dir(self.rank_domain), name='moved-rule')
        b = memory.domain_dir(self.agent_domain) / a.name
        self.write('rl', a, text, finish=True)
        quote = 'yes confirm moved-rule'
        self.prompt('control', quote)
        self.ok('control', 'memory', 'confirm', 'moved-rule', '--domain', 'ranklist-lead', '--quote', quote)
        self.assertEqual(self.bash('rank-child', 'echo domain-demo')[2], 2)
        b.parent.mkdir(parents=True, exist_ok=True)
        self.policy(confirm_new_rules=True)  # A recent policy write is unrelated to moving the rule.
        command = f'mv "{a}" "{b}"'
        self.assertEqual(self.bash('control', command)[2], 0)
        a.rename(b)
        self.bash('control', command, 'PostToolUse')
        _, err, code = self.bash('agent-child', 'echo domain-demo')
        self.assertEqual(code, 0, err)
        self.assertTrue(any(i['ref'] == f'{self.agent_domain}:moved-rule' for i in govern.open_items()))
        self.assertNotIn(f'{self.rank_domain}:moved-rule', store.read_json(store.path(*govern.CONFIRMED)))
        self.ok('control', 'memory', 'confirm', 'moved-rule', '--domain', self.agent_domain, '--quote', quote)
        self.assertEqual(self.bash('agent-child', 'echo domain-demo')[2], 2)

        global_rule, global_text = self.domain_rule(memory.global_dir(), name='moved-rule')
        self.write('control', global_rule, global_text, finish=True)
        self.ok('control', 'memory', 'confirm', 'moved-rule', '--quote', quote)
        self.policy(rule_overrides={f'{self.agent_domain}:moved-rule': {'action': 'off'}})
        err = self.bash('agent-child', 'echo domain-demo')[1]
        self.assertIn('[moved-rule]', err)
        self.assertNotIn(f'{self.agent_domain}:moved-rule', err)
        builtin_copy, text = self.domain_rule(memory.domain_dir(self.agent_domain), name='AK-force-push',
                                              pattern='force', action='off')
        self.assertEqual(self.write('al', builtin_copy, text, finish=True)[2], 0)
        self.assertIn('[AK-force-push]', self.bash('agent-child', 'git push --force origin main')[1])
        self.assertNotIn(f'{self.agent_domain}:AK-force-push', self.bash('agent-child', 'git push --force origin main')[1])

    def test_doctor_reports_domain_budgets_and_structural_conflicts_without_writing(self):
        path, text = self.domain_rule(memory.domain_dir(self.rank_domain), sample='echo different')
        store.write_text(path, text)
        store.write_text(memory.domain_norms_file(self.rank_domain), 'domain norm')

        def snapshot():
            return {p.relative_to(self.home()): p.read_bytes() if p.is_file() else None for p in self.home().rglob('*')}

        before = snapshot()
        out = self.ok('control', 'doctor')
        self.assertIn(self.rank_domain, out)
        self.assertIn('domain_norms: 11/1000', out)
        self.assertIn('memory_notes: 0/30', out)
        self.assertIn('1 rules, 1 failures', out)
        self.assertEqual(snapshot(), before)
        self.ok('control', 'seat', 'new', 'first-review', '--tags', 'journal')
        self.ok('control', 'seat', 'new', 'second-review', '--tags', 'journal')
        with store.update_json(store.path(*govern.INBOX)) as data:
            data.setdefault('items', []).append({'id': 'I-stale', 'status': 'open', 'handler': 'd-missing'})
        imported = self.tmp / 'seats-import.json'
        store.write_json(imported, {'rank-child': {'scope': [str(self.agent)]}})
        self.policy(seat_registry_import=str(imported))
        before = snapshot()
        out = self.denied('control', 'doctor')
        self.assertIn('Duplicate journal', out)
        self.assertIn('I-stale', out)
        self.assertIn('rank-child', out)
        self.assertIn('exceeds the lead ceiling', out)
        self.assertEqual(snapshot(), before)

    def test_tree_and_atomic_appointments(self):
        tree = self.ok('control', 'seat', 'list', '--tree')
        self.assertIn('control [L1]', tree)
        self.assertIn('    - rank-child [name:rank-child] [L3]', tree)
        self.assertIn('  - direct [name:direct]', tree)
        self.denied('rl', 'seat', 'new', 'impostor', '--lead')
        self.denied('rank-child', 'seat', 'new', 'extra-level', '--parent', 'rank-child')
        self.denied('control', 'seat', 'move', 'ranklist-lead', '--parent', 'ranklist-lead')
        self.denied('control', 'seat', 'new', 'bad-parent', '--parent', 'rank-child')
        self.denied('control', 'seat', 'admit', 'control', '--lead')
        self.ok('control', 'seat', 'new', 'reviewer', '--tags', 'journal')
        self.denied('control', 'seat', 'admit', 'reviewer', '--lead')
        self.denied('control', 'seat', 'move', 'reviewer', '--parent', 'agent-lead')
        self.denied('rl', 'seat', 'new', 'another-journal', '--tags', 'journal')
        self.denied('rl', 'seat', 'admit', 'rank-child', '--scope', str(self.rank))
        self.ok('rl', 'seat', 'admit', 'rank-child', '--name', 'Ranking', '--duty', 'Review supplies')
        self.assertEqual(seats.duty('name:rank-child'), 'Review supplies')
        self.denied('rl', 'seat', 'rename', 'rank-child', '--to', 'renamed')
        self.denied('control', 'seat', 'drop', 'ranklist-lead')
        self.denied('control', 'seat', 'drop', 'control')
        self.ok('control', 'seat', 'new', 'replacement', '--lead', '--replace', 'ranklist-lead')
        self.assertEqual(seats.lead_of(self.rank_domain), 'name:replacement')
        self.ok('control', 'seat', 'drop', 'replacement', '--reassign', 'governance')
        self.assertIn(self.rank_domain, seats.registry()['retired_domains'])
        self.assertEqual(seats.domain('name:rank-child'), '')
        self.ok('control', 'seat', 'admit', 'replacement', '--lead')
        self.assertNotEqual(seats.domain('name:replacement'), self.rank_domain)
        self.policy(permissions={'custom-review': ['privileged-child']})
        self.denied('al', 'seat', 'new', 'privileged-child')
        self.denied('control', 'seat', 'new', 'privileged-child', '--parent', 'agent-lead')
        quote = 'Make direct the governance seat'
        self.prompt('control', quote)
        self.ok('control', 'seat', 'governance', 'direct', '--quote', quote)
        self.denied('control', 'seat', 'new', 'another-lead', '--lead')
        self.ok('direct', 'seat', 'new', 'another-lead', '--lead')

    def test_directory_lead_session_isolation(self):
        directory = self.tmp / 'domain-directory'
        directory.mkdir()
        self.start('directory-bound', cwd=directory)
        key = f'dir:{directory.resolve()}'
        self.ok('control', 'seat', 'admit', key, '--lead')
        self.start('directory-sibling', cwd=directory)
        dom = seats.domain(key, 'directory-bound')
        self.assertTrue(dom)
        self.assertEqual(seats.domain(key, 'directory-sibling'), '')
        self.ok('directory-bound', 'seat', 'new', 'directory-child')
        self.denied('directory-sibling', 'seat', 'new', 'unauthorized-child')
        self.assertEqual(self.write('directory-bound', memory.domain_norms_file(dom))[2], 0)
        self.assertEqual(self.write('directory-sibling', memory.domain_norms_file(dom))[2], 2)

    def test_scope_validation_and_runtime_intersection(self):
        sub = self.rank / 'owned'
        sub.mkdir()
        link = self.rank / 'outside-link'
        link.symlink_to(self.agent)
        self.denied('rl', 'seat', 'new', 'escape', '--scope', str(link))
        self.denied('rl', 'seat', 'new', 'escape', '--read-scope', str(self.agent))
        self.denied('rl', 'seat', 'new', 'escape', '--scope', str(self.home() / 'seats'))
        self.ok('rl', 'seat', 'new', 'narrow', '--scope', str(sub), '--read-scope', str(self.reads))
        self.start('narrow', 'narrow')
        self.assertIn('name:narrow', self.denied('control', 'seat', 'admit', 'ranklist-lead', '--scope',
                                                str(self.rank / 'other')))
        self.assertEqual(self.write('rank-child', self.rank / 'x')[2], 0)
        self.assertEqual(self.write('rank-child', self.agent / 'x')[2], 2)
        imported = self.tmp / 'imported.json'
        store.write_json(imported, {'narrow': {'scope': [str(self.tmp)]}})
        self.policy(seat_registry_import=str(imported))
        self.assertEqual(self.write('narrow', self.rank / 'x')[2], 0)
        self.assertEqual(self.write('narrow', self.agent / 'x')[2], 2)
        self.policy(seat_registry_import='')
        self.ok('control', 'seat', 'admit', 'ranklist-lead', '--tags', 'readonly')
        self.assertEqual(self.write('rank-child', self.rank / 'x')[2], 2)
        self.ok('control', 'seat', 'new', 'unscoped', '--lead')
        self.start('unscoped', 'unscoped')
        self.ok('unscoped', 'seat', 'new', 'flexible', '--scope', str(self.agent), '--read-scope', str(self.reads))

    def test_scope_maps_a_linked_worktree_without_losing_subdirectories(self):
        repo = self.rank
        subprocess.run(['git', 'init', '-q', str(repo)], check=True)
        subprocess.run(['git', '-C', str(repo), '-c', 'user.name=test', '-c', 'user.email=a@example.com',
                        'commit', '-q', '--allow-empty', '-m', 'base'], check=True)
        worktree = self.tmp / 'linked'
        subprocess.run(['git', '-C', str(repo), 'worktree', 'add', '-q', '--detach', str(worktree)], check=True)
        self.ok('control', 'seat', 'admit', 'ranklist-lead', '--scope', str(repo / 'owned'))
        self.ok('rl', 'seat', 'new', 'linked-child', '--scope', str(worktree / 'owned'))
        self.start('linked-child', 'linked-child')
        self.assertEqual(self.write('linked-child', worktree / 'owned' / 'ok')[2], 0)
        self.assertEqual(self.write('linked-child', worktree / 'other' / 'no')[2], 2)

    def test_domain_storage_budget_and_delivery(self):
        d = memory.domain_dir(self.rank_domain)
        nf = memory.domain_norms_file(self.rank_domain)
        self.assertFalse(d.parent.exists())
        self.ok('rank-child', 'memory', 'list', '--domain')
        self.ok('rank-child', 'setup', '--json')
        self.ok('rank-child', 'doctor')
        self.assertFalse(d.parent.exists())
        self.assertEqual(self.write('rl', nf, 'DOMAIN NORM', finish=True)[2], 0)
        self.assertEqual(norms.problems(nf, 'domain'), [])
        private = memory.seat_dir('name:ranklist-lead')
        self.note(private, 'private-work')
        self.note(memory.global_dir(), 'global-fact')
        self.note(memory.seat_dir('name:rank-child'), 'seat-fact')
        self.note(d, 'domain-fact')
        self.ok('rl', 'memory', 'index', '--domain')
        self.assertIn('domain-fact', (d / 'MEMORY.md').read_text())
        self.assertNotIn('private-work', self.ok('rank-child', 'memory', 'list', '--domain'))
        store.write_text(norms.global_file(), 'GLOBAL NORM')
        store.write_text(self.project / 'AGENTS.md', 'PROJECT NORM')
        for sid in ('child-a', 'child-b'):
            base = self.start(sid, 'rank-child')
            markers = ('GLOBAL NORM', 'PROJECT NORM', 'DOMAIN NORM', 'global-fact', 'domain-fact', 'seat-fact')
            positions = [base.index(marker) for marker in markers]
            self.assertEqual(positions, sorted(positions))
            self.assertNotIn('private-work', base)
        self.assertEqual(self.write('rank-child', nf)[2], 2)
        self.assertEqual(self.write('al', nf)[2], 2)
        self.policy(features={'memory': False})
        self.run_hook('claude', self.claude('PreToolUse', 'child-a', tool_name='Read',
                                            tool_input={'file_path': '/app/catalog.sql'}))
        self.assertFalse(any('recall:' in key for key in session.load('child-a')['seen']))
        self.policy(features={'memory': True})
        for i in range(12):
            self.note(d, f'update-{i:02d}', 'D' * 90)
        store.write_text(nf, 'UPDATED DOMAIN NORM')
        self.policy(budgets={'session_total': 100})
        for sid in ('child-a', 'child-b'):
            out = self.prompt(sid)
            self.assertLessEqual(len(out), 100)
            self.assertNotIn('UPDATED DOMAIN NORM', out)
            self.assertNotIn('update-00', out)
        self.policy(budgets={'session_total': 10000})
        for sid in ('child-a', 'child-b'):
            messages = [self.prompt(sid) for _ in range(5)]
            self.assertEqual(sum('UPDATED DOMAIN NORM' in msg for msg in messages), 1)
            for i in range(12):
                self.assertEqual(sum(f'update-{i:02d}' in msg for msg in messages), 1)
            self.assertTrue(all(len(line) <= 600 for msg in messages for line in msg.splitlines()
                                if line.startswith('Domain memory changed')))

    def test_inbox_escalation_routing_and_authority(self):
        def propose(sid, text, *options):
            self.ok(sid, 'propose', text, *options)
            return govern.open_items()[-1]

        item = propose('rank-child', 'rank-proposal')
        peer = propose('rank-child', 'coordinate', '--kind', 'crossseat', '--seat', 'rank-child')
        cross = propose('rank-child', 'coordinate elsewhere', '--kind', 'crossseat', '--seat', 'agent-child')
        global_item = propose('rank-child', 'global change', '--target', 'global')
        other = propose('agent-child', 'agent-proposal')
        self.assertEqual([i['handler'] for i in (item, peer, cross, global_item, other)],
                         [self.rank_domain, self.rank_domain, 'governance', 'governance', self.agent_domain])
        self.assertNotIn(other['id'], self.ok('rl', 'inbox', 'list'))
        self.denied('rl', 'inbox', 'show', other['id'])
        self.denied('rl', 'inbox', 'close', other['id'], '--left', 'reason', '--note', 'cannot do this')
        self.denied('rl', 'tell', 'agent-child', 'foreign notice')
        self.denied('rl', 'todo', 'assign', 'agent-child', 'foreign task')
        self.ok('rl', 'tell', 'rank-child', 'domain notice')
        self.ok('rl', 'todo', 'assign', 'rank-child', 'domain task')
        self.ok('rl', 'inbox', 'close', peer['id'], '--left', f"todo:{todo.file_of('name:rank-child')}#domain task")
        evidence = self.note(memory.domain_dir(self.agent_domain), 'foreign-evidence')
        self.assertIn('outside', self.denied('rl', 'inbox', 'close', item['id'], '--left', f'memory:{evidence}'))
        self.ok('rl', 'inbox', 'escalate', item['id'], '--note', 'requires a global decision')
        escalated = json.loads(self.ok('control', 'inbox', 'show', item['id']))
        self.assertEqual((escalated['id'], escalated['handler'], escalated['origin_domain'], escalated['text']),
                         (item['id'], 'governance', self.rank_domain, item['text']))
        self.assertEqual(escalated['history'][-1]['note'], 'requires a global decision')
        self.denied('rl', 'inbox', 'close', item['id'], '--left', 'reason', '--note', 'cannot do this')
        self.ok('control', 'inbox', 'close', item['id'], '--left', 'reason', '--note', 'already resolved globally')
        eid = govern.record_error('reported', 'name:agent-child', '', key='catalog-mistake')
        self.denied('rl', 'error', 'classify', eid, 'catalog-mistake')
        self.ok('al', 'error', 'classify', eid, 'catalog-mistake')
        eid2 = govern.record_error('reported', 'name:rank-child', '', key='catalog-mistake')
        self.assertTrue(all(i['handler'] == 'governance' for i in govern.open_items() if i['ref'] in (eid, eid2)))

    def test_crossseat_close_with_reason_notifies_source(self):
        self.ok('al', 'seat', 'new', 'peer')
        note = 'Task ended'
        for handler, target in (('control', 'direct'), ('al', 'peer')):
            with self.subTest(handler=handler):
                self.ok('agent-child', 'propose', 'Follow up', '--kind', 'crossseat', '--seat', target)
                iid = govern.open_items()[-1]['id']
                close = ('inbox', 'close', iid, '--left')
                for short in ('short', '   short   '):
                    err = self.denied(handler, *close, 'reason', '--note', short)
                    self.assertEqual(err.strip(), t('inbox.need-note'))
                err = self.denied(handler, *close, 'seat:x')
                self.assertEqual(err.strip(), t('inbox.bad-left', kind='crossseat', allowed='todo, reason'))
                self.ok(handler, *close, 'reason', '--note', note)
                item = json.loads(self.ok(handler, 'inbox', 'show', iid))
                self.assertEqual((item['status'], item['left'], item['note']), ('closed', 'reason', note))
                notice = t('seatbox.closed', id=iid, kind='crossseat', left='reason', note=note)
                self.assertIn(notice, self.prompt('agent-child'))

    def test_same_domain_crossseat_routing_guardrail_and_lead_close(self):
        from agentkit import dispatch

        def propose(sid, text, *options):
            self.ok(sid, 'propose', text, *options)
            return govern.open_items()[-1]

        # 1. L3 crossseat targeting its own domain lead (omitted --target and --target domain) routes to domain lead.
        to_lead = propose('rank-child', 'report status to lead', '--kind', 'crossseat', '--seat', 'ranklist-lead')
        to_lead_dom = propose('rank-child', 'follow up with lead', '--kind', 'crossseat', '--seat', 'ranklist-lead', '--target', 'domain')
        for item in (to_lead, to_lead_dom):
            self.assertEqual(item['handler'], self.rank_domain)
            self.assertEqual(item['ref'], 'name:ranklist-lead')
            self.assertEqual(dispatch.resolve_upstream_seat(item, seats.registry()), 'name:ranklist-lead')

        # 2. Same-domain crossseat (targeting own lead or sibling) with explicit --target global is blocked!
        before_ids = [x['id'] for x in govern.open_items()]
        for same_target in ('ranklist-lead', 'rank-child'):
            err = self.denied('rank-child', 'propose', 'wrong global bypass', '--kind', 'crossseat',
                              '--seat', same_target, '--target', 'global')
            self.assertIn('--target domain', err)
        self.assertEqual([x['id'] for x in govern.open_items()], before_ids)

        # 3. Cross-domain crossseat (to another domain's child or lead) still routes to global governance.
        cross_child = propose('rank-child', 'ask other child', '--kind', 'crossseat', '--seat', 'agent-child')
        cross_lead = propose('rank-child', 'ask other lead', '--kind', 'crossseat', '--seat', 'agent-lead', '--target', 'global')
        self.assertEqual(cross_child['handler'], 'governance')
        self.assertEqual(cross_lead['handler'], 'governance')

        # 4. Normal proposal --target global still routes to global governance.
        global_prop = propose('rank-child', 'global policy update', '--target', 'global')
        self.assertEqual(global_prop['handler'], 'governance')

        # 5. Domain lead closing a crossseat item whose ref is itself works with BOTH --left reason and --left todo (own todo.md),
        #    while foreign todo.md remains rejected.
        self.ok('rl', 'inbox', 'close', to_lead['id'], '--left', 'reason', '--note', 'Handled directly by domain lead')
        closed_reason = json.loads(self.ok('rl', 'inbox', 'show', to_lead['id']))
        self.assertEqual((closed_reason['status'], closed_reason['left']), ('closed', 'reason'))

        lead_todo = todo.file_of('name:ranklist-lead')
        lead_todo.write_text('- [ ] lead self follow-up\n')
        foreign_todo = todo.file_of('name:agent-lead')
        foreign_todo.write_text('- [ ] foreign lead task\n')
        self.assertIn('outside', self.denied('rl', 'inbox', 'close', to_lead_dom['id'],
                                             '--left', f'todo:{foreign_todo}#foreign lead task'))
        self.ok('rl', 'inbox', 'close', to_lead_dom['id'], '--left', f'todo:{lead_todo}#lead self follow-up')
        closed_todo = json.loads(self.ok('rl', 'inbox', 'show', to_lead_dom['id']))
        self.assertEqual(closed_todo['status'], 'closed')
        self.assertTrue(closed_todo['left'].startswith('todo:'))
        child_msg = self.prompt('rank-child')
        self.assertIn(to_lead['id'], child_msg)
        self.assertIn(to_lead_dom['id'], child_msg)

    def test_history_filters_and_seat_move(self):
        old = self.transcript('rank-live', 'rank-child', 'RANK PRIVATE HISTORY')
        remote = self.transcript('agent-live', 'agent-child', 'AGENT PRIVATE HISTORY')
        self.turn('rank-live', 'RANK PRE MOVE')
        self.turn('agent-live', 'AGENT HISTORY')
        self.turn('direct', 'DIRECT HISTORY')
        since = ('--since', '2000-01-01')
        for args in ((), ('--json',), since, since + ('--json',)):
            out = self.ok('rl', 'journal', *args)
            self.assertIn('RANK PRE MOVE', out)
            self.assertNotIn('AGENT HISTORY', out)
            self.assertNotIn('DIRECT HISTORY', out)
            self.denied('rl', 'journal', '--seat', 'agent-child', *args)
        for args in ((), ('--paths',)):
            self.denied('rl', 'transcript', 'agent-child', *args)
        self.assertIn('RANK PRIVATE HISTORY', self.ok('rl', 'transcript', 'rank-child'))
        self.assertIn(str(old), self.ok('rl', 'transcript', 'rank-child', '--paths'))
        self.assertIn(str(remote), self.ok('control', 'transcript', 'agent-child', '--paths'))
        self.assertNotIn('AGENT HISTORY', self.ok('rank-live', 'journal', *since))
        self.assertNotIn('RANK PRE MOVE', self.ok('control', 'journal', '--seat', 'direct', *since))
        self.note(memory.domain_dir(self.rank_domain), 'rank-recall')
        self.note(memory.domain_dir(self.agent_domain), 'agent-recall')
        self.prompt('rank-live')
        self.run_hook('claude', self.claude('PreToolUse', 'rank-live', tool_name='Read',
                                            tool_input={'file_path': '/app/catalog.sql'}))
        self.assertTrue(any('rank-recall' in x for x in session.load('rank-live')['pending']))
        self.ok('control', 'seat', 'move', 'rank-child', '--parent', 'agent-lead')
        self.assertEqual(self.write('rank-live', self.rank / 'x')[2], 2)
        self.assertEqual(self.write('rank-live', self.agent / 'x')[2], 0)
        state = session.load('rank-live')
        self.assertNotIn(self.rank_domain, state['view']['domains'])
        self.assertFalse(any(self.rank_domain in x for x in state['pending'] + list(state['seen'])))
        self.assertNotIn('RANK PRE MOVE', self.ok('al', 'journal', '--seat', 'rank-child', *since))
        self.denied('al', 'transcript', 'rank-child', '--paths')
        moved = self.prompt('rank-live')
        self.assertIn(self.agent_domain, moved)
        self.assertIn('agent-recall', moved)
        self.assertNotIn('rank-recall', moved)
        self.turn('rank-live', 'AFTER MOVE')
        self.assertIn('AFTER MOVE', self.ok('al', 'journal', '--seat', 'rank-child', *since))
        self.transcript('fresh-agent', 'rank-child', 'NEW DOMAIN SESSION')
        self.assertIn('NEW DOMAIN SESSION', self.ok('al', 'transcript', 'rank-child'))
        self.assertNotIn(str(old), self.ok('al', 'transcript', 'rank-child', '--paths'))
        self.assertIn('RANK PRIVATE HISTORY', self.ok('control', 'transcript', 'rank-child'))

    def test_only_the_effective_global_journal_can_read_all_history(self):
        self.ok('control', 'seat', 'new', 'first-review', '--tags', 'journal')
        self.ok('control', 'seat', 'new', 'second-review', '--tags', 'journal')
        self.start('first-review', 'first-review')
        self.start('second-review', 'second-review')
        self.assertEqual(journal.reporter(), 'name:first-review')
        self.turn('agent-child', 'DOMAIN WORK HISTORY')
        self.denied('al', 'daily')
        code, out, err = self.cli('daily', cwd=self.tmp)
        self.assertEqual(code, 0, out + err)
        iid = next(i['id'] for i in govern.open_items() if i['kind'] == 'daily-review')
        self.assertIn(iid, self.ok('first-review', 'inbox', 'list'))
        self.assertNotIn(iid, self.ok('second-review', 'inbox', 'list'))
        self.assertIn('DOMAIN WORK HISTORY', self.ok('first-review', 'journal', '--since', '2000-01-01'))
        self.assertNotIn('DOMAIN WORK HISTORY', self.ok('second-review', 'journal', '--since', '2000-01-01'))

    def test_corrupt_registry_fails_closed(self):
        path = store.path(seats.REGISTRY)
        original = path.read_text()
        for invalid in ('{broken', json.dumps({'seats': {'name:x': {'parent_domain': 'd-missing'}}})):
            with self.subTest(invalid=invalid):
                path.write_text(invalid)
                self.assertIn('seats.json', self.denied('control', 'seat', 'new', 'blocked'))
                self.assertIn('seats.json', self.denied('rl', 'propose', 'blocked'))
                self.assertIn('seats.json', self.denied('control', 'doctor'))
                out, err, code = self.write('rl', memory.global_dir() / 'blocked.md')
                self.assertEqual(code, 2, out + err)
                self.assertIn('seats.json', err)
                self.assertEqual(path.read_text(), invalid)
        path.write_text(original)
        self.assertEqual(journal.reporter(), '')

    def test_cli_ignores_spoofed_launcher_names_for_harness_sessions(self):
        for sid in ('unknown', 'rl', ''):
            with self.subTest(sid=sid):
                env = {'CLAUDE_CODE_SESSION_ID': sid, 'CLAUDECODE': '1', 'AGENT_KIT_SEAT': 'control'}
                self.assertEqual(self.cli('seat', 'new', 'fake-journal', '--tags', 'journal', env=env)[0], 1)
        self.assertEqual(self.bash('rl', 'CLAUDE_CODE_SESSION_ID=unknown AGENT_KIT_SEAT=control '
                                   'agent-kit seat new fake-journal --tags journal')[2], 2)
        self.assertNotIn('name:fake-journal', seats.registry()['seats'])
        self.assertEqual(session.load('rl')['seat'], 'name:ranklist-lead')
        self.assertEqual(self.cli('seat', 'new', 'terminal-child', env={'AGENT_KIT_SEAT': 'control'})[0], 0)

    def test_work_seat_cannot_mutate_the_data_git_repository(self):
        self.ok('control', 'seat', 'new', 'unscoped', '--lead')
        self.start('unscoped', 'unscoped')
        home = shlex.quote(str(self.home()))
        parent = shlex.quote(str(self.home().parent))
        for command in (f'git -C {home} restore --source=HEAD~ -- seats.json',
                        f'git -C {parent} -C .agent-kit checkout -- norms.md',
                        f'git --git-dir={home}/.git reset --hard',
                        f'cd {home} && git reset --hard'):
            with self.subTest(command=command):
                _, err, code = self.bash('unscoped', command)
                self.assertEqual(code, 2, err)
                self.assertIn('AK-internal-files', err)
        self.assertEqual(self.bash('unscoped', f'git -C {home} status --short')[2], 0)
        self.assertEqual(self.bash('control', f'git -C {home} restore --source=HEAD~ -- seats.json')[2], 0)

    def test_managed_memory_cannot_follow_a_symlink_or_leave_its_store(self):
        protected = norms.global_file()
        store.write_text(protected, 'original norms')
        for directory, args in ((memory.seat_dir('name:ranklist-lead'), ()),
                                (memory.domain_dir(self.rank_domain), ('--domain',))):
            with self.subTest(directory=directory):
                self.note(directory, 'local-fact')
                index = directory / 'MEMORY.md'
                index.unlink(missing_ok=True)
                index.symlink_to(protected)
                self.assertIn('unsafe managed path', self.denied('rl', 'memory', 'index', *args))
                with self.assertRaisesRegex(ValueError, 'unsafe managed path'):
                    memory.index(directory)
                self.assertTrue(index.is_symlink())
                aliased = directory / 'aliased.md'
                aliased.symlink_to(protected)
                for name in ('aliased', '../escaped'):
                    with self.assertRaisesRegex(ValueError, 'unsafe managed path'):
                        memory.write_note(directory, name, 'desc', 'fact', 'overwrite')
                self.assertEqual(protected.read_text(), 'original norms')
        d = memory.domain_dir(self.rank_domain)
        d.rename(d.with_name('saved-memory'))
        d.symlink_to(memory.global_dir())
        self.denied('rl', 'memory', 'index', '--domain')
        self.assertEqual(protected.read_text(), 'original norms')

    def test_readmitting_directory_lead_preserves_binding_until_explicit_rebind(self):
        self.policy(strict=True, inherit_dir_sessions=False)
        directory = self.tmp / 'strict-dir'
        directory.mkdir()
        key = f'dir:{directory.resolve()}'
        self.start('strict-a', cwd=directory)
        self.ok('control', 'seat', 'admit', key, '--lead')
        self.start('strict-b', cwd=directory)
        self.assertEqual(seats.registry()['pending'][key]['session'], 'strict-b')
        pending = next(i['id'] for i in govern.open_items() if i.get('ref') == key and i['kind'] == 'admit')
        self.ok('control', 'seat', 'admit', key, '--lead', '--scope', str(directory))
        self.assertEqual(seats.registry()['seats'][key]['lead_sessions'], ['strict-a'])
        self.assertEqual(seats.registry()['pending'][key]['session'], 'strict-b')
        self.assertIn(pending, {i['id'] for i in govern.open_items()})
        self.assertFalse(seats.registered(key, 'strict-b'))
        self.denied('strict-b', 'seat', 'new', 'unauthorized-child')
        self.ok('control', 'seat', 'admit', key, '--lead', '--session', 'strict-b')
        self.assertNotIn(pending, {i['id'] for i in govern.open_items()})
        self.assertEqual(seats.registry()['seats'][key]['lead_sessions'], ['strict-b'])
        self.assertFalse(seats.lead_domain(key, 'strict-a'))
        self.assertTrue(seats.lead_domain(key, 'strict-b'))

        another = self.tmp / 'ambiguous-dir'
        another.mkdir()
        self.start('ambiguous-a', cwd=another)
        self.start('ambiguous-b', cwd=another)
        key = f'dir:{another.resolve()}'
        self.assertIn('--session', self.denied('control', 'seat', 'admit', key, '--lead'))
        self.ok('control', 'seat', 'admit', key, '--lead', '--session', 'ambiguous-a')
        self.assertEqual(seats.registry()['seats'][key]['lead_sessions'], ['ambiguous-a'])
        raw = store.read_json(store.path(seats.REGISTRY))
        raw['seats'][key]['lead_sessions'].append('ambiguous-b')
        store.write_json(store.path(seats.REGISTRY), raw)
        self.assertIn('exactly one bound session', self.denied('control', 'doctor'))

    def test_rule_quote_uses_full_message_and_cannot_be_reused_for_version_or_action(self):
        self.policy(confirm_new_rules=True)
        p, text = self.domain_rule(memory.domain_dir(self.rank_domain), name='quote-rule')
        store.write_text(p, text)
        self.prompt('rl', 'Do not confirm quote-rule')
        self.denied('rl', 'memory', 'confirm', 'quote-rule', '--quote', 'confirm quote-rule')
        self.prompt('rl', 'Confirm quote-rule only after review. Do not confirm it now.')
        self.denied('rl', 'memory', 'confirm', 'quote-rule', '--quote', 'Confirm quote-rule')

        full = 'Yes, confirm quote-rule and reject quote-rule if needed'
        self.prompt('rl', full)
        self.ok('rl', 'memory', 'confirm', 'quote-rule', '--quote', 'confirm quote-rule')
        self.denied('rl', 'memory', 'reject', 'quote-rule', '--quote', 'reject quote-rule')
        store.write_text(p, text.replace('description: Domain guard', 'description: updated version'))
        self.denied('rl', 'memory', 'confirm', 'quote-rule', '--quote', full)
        self.assertEqual(self.bash('rank-child', 'echo domain-demo')[2], 0)
        self.prompt('rl', 'Please confirm quote-rule at this version')
        self.ok('rl', 'memory', 'confirm', 'quote-rule', '--quote', 'confirm quote-rule')
        self.assertEqual(self.bash('rank-child', 'echo domain-demo')[2], 2)
        self.prompt('rl', 'Please reject quote-rule now')
        self.ok('rl', 'memory', 'reject', 'quote-rule', '--quote', 'reject quote-rule')
        self.assertFalse(p.exists())

    def test_activity_all_is_scoped_to_seat_and_current_domain_epoch(self):
        from agentkit import activity
        activity.log('name:rank-child', 'changed', 'before moving')
        activity.log('name:agent-child', 'changed', 'other domain activity')
        activity.log('name:ranklist-lead', 'changed', 'rank lead activity')
        self.ok('control', 'seat', 'move', 'rank-child', '--parent', 'agent-lead')
        self.ok('control', 'seat', 'move', 'rank-child', '--parent', 'ranklist-lead')
        self.ok('rl', 'tell', 'rank-child', 'current rank activity')
        out = self.ok('rl', 'activity', '--all')
        self.assertIn('current rank activity', out)
        self.assertIn('rank lead activity', out)
        self.assertNotIn('before moving', out)
        self.assertNotIn('other domain activity', out)
        self.denied('rl', 'activity', '--seat', 'agent-child')
        self.denied('rl', 'activity', '--session', 'agent-child')
        own = self.ok('rank-child', 'activity', '--all')
        self.assertIn('current rank activity', own)
        self.assertNotIn('rank lead activity', own)
        self.assertNotIn('other domain activity', own)
        self.ok('control', 'seat', 'new', 'review', '--tags', 'journal')
        self.start('review', 'review')
        for out in (self.ok('control', 'activity', '--all'), self.ok('review', 'activity', '--all'),
                    self.cli('activity', '--all')[1]):
            self.assertIn('other domain activity', out)
            self.assertIn('before moving', out)

    def test_todo_check_only_executes_approved_commands_for_visible_seats(self):
        for seat, title, marker in (('ranklist-lead', 'lead task', 'lead-ran'),
                                    ('rank-child', 'rank task', 'rank-ran'),
                                    ('agent-child', 'agent task', 'agent-ran')):
            command = 'touch ' + shlex.quote(str(self.tmp / marker))
            todo.add('name:' + seat, title, 'verify: ' + command)
            todo.approve(command)
        self.assertIn('rank task', self.ok('rl', 'todo', 'list', 'rank-child'))
        self.denied('rl', 'todo', 'list', 'agent-child')
        self.denied('rank-child', 'todo', 'list', 'ranklist-lead')
        self.denied('rl', 'todo', 'check', 'agent-child')
        self.denied('rl', 'todo', 'lint', 'agent-child')
        self.assertIn('rank task', self.ok('rank-child', 'todo', 'check'))
        self.assertFalse((self.tmp / 'lead-ran').exists())
        checked = self.ok('rl', 'todo', 'check')
        self.assertIn('lead task', checked)
        self.assertIn('rank task', checked)
        self.assertNotIn('agent task', checked)
        self.assertTrue((self.tmp / 'rank-ran').exists())
        self.assertFalse((self.tmp / 'agent-ran').exists())
        self.assertIn('agent task', self.ok('control', 'todo', 'check'))
        self.assertTrue((self.tmp / 'agent-ran').exists())

    def test_rules_and_doctor_omit_sibling_domain_rules_and_examples(self):
        for domain, name, example in ((self.rank_domain, 'rank-rule', None),
                                      (self.agent_domain, 'sibling-rule', 'echo sibling-private-example'),
                                      ('', 'global-rule', None)):
            directory = memory.domain_dir(domain) if domain else memory.global_dir()
            p, text = self.domain_rule(directory, name=name, sample=example)
            store.write_text(p, text)
        for sid in ('rl', 'rank-child', 'direct', 'control'):
            for args in (('rules', 'list'), ('rules', 'test'), ('doctor',)):
                with self.subTest(sid=sid, args=args):
                    code, out, err = self.command(sid, *args)
                    if sid != 'control':
                        self.assertEqual(code, 0, out + err)
                        self.assertNotIn('sibling-rule', out)
                        self.assertNotIn('sibling-private-example', out)
                    else:
                        self.assertIn('sibling-rule', out)
                    if args != ('rules', 'test'):
                        self.assertIn('global-rule', out)
                        self.assertIn('AK-force-push', out)
                    if sid in ('rl', 'rank-child') and args != ('rules', 'test'):
                        self.assertIn('rank-rule', out)

    def test_raw_governance_logs_require_governance_or_the_global_reviewer(self):
        self.ok('control', 'seat', 'new', 'review', '--tags', 'journal')
        self.start('review', 'review')
        for file in (store.path(*govern.INBOX), store.path('governance', 'blocks.jsonl')):
            for sid in ('rl', 'rank-child', 'direct', 'control', 'review'):
                with self.subTest(file=file, sid=sid):
                    want = 0 if sid in ('control', 'review') else 2
                    read = self.claude('PreToolUse', sid, tool_name='Read', tool_input={'file_path': str(file)})
                    self.assertEqual(self.run_hook('claude', read)[2], want)
                    self.assertEqual(self.bash(sid, f'cd {shlex.quote(str(file.parent))} && cat {file.name}')[2], want)
        self.assertEqual(self.bash('rl', 'rg confidential ' + shlex.quote(str(store.path('governance'))))[2], 2)
        self.assertEqual(self.bash('rl', 'cat ' + shlex.quote(str(store.path('governance'))) + '/*.jsonl')[2], 2)
        stash = f'git -C {shlex.quote(str(self.home()))} stash show -p'
        self.assertEqual(self.bash('rl', stash)[2], 2)
        self.assertEqual(self.bash('control', stash)[2], 0)

    def test_work_pause_is_bound_to_its_session_even_from_another_project(self):
        self.prompt('rl', 'Please pause the rules for a moment')
        quote = 'Please pause the rules for a moment'
        env = {'CLAUDE_CODE_SESSION_ID': 'rl'}
        self.assertEqual(self.cli('off', '--quote', quote, cwd=self.agent, env=env)[0], 0)
        paused = store.read_json(store.state('paused.json'))
        self.assertEqual(paused['projects'], [])
        self.assertEqual(paused['sessions'], ['rl'])
        rank_push = f'git -C {shlex.quote(str(self.rank))} push --force origin main'
        agent_push = f'git -C {shlex.quote(str(self.agent))} push --force origin main'
        self.assertEqual(self.bash('rl', rank_push)[2], 0)
        self.assertEqual(self.bash('agent-child', agent_push)[2], 2)
        self.assertEqual(self.bash('rl', f'cat {store.path(*govern.INBOX)}')[2], 2)
        self.denied('rl', 'off', '--all', '--quote', quote)
        self.denied('control', 'off', '--all', '--quote', quote)
        self.prompt('rl', 'Please resume the rules now')
        self.ok('rl', 'on', '--quote', 'Please resume the rules now')
        self.assertEqual(self.bash('rl', rank_push)[2], 2)

    def test_relative_scope_and_read_scope_are_fixed_at_registration(self):
        business = self.rank / 'business'
        narrow = business / 'narrow'
        inputs = self.rank / 'inputs'
        narrow.mkdir(parents=True)
        inputs.mkdir()
        for sid, args in (('control', ('admit', 'ranklist-lead', '--scope', 'business', '--read-scope', 'inputs')),
                          ('rl', ('new', 'relative-child', '--scope', 'business/narrow', '--read-scope', 'inputs'))):
            code, out, err = self.cli('seat', *args, cwd=self.rank, env={'CLAUDE_CODE_SESSION_ID': sid})
            self.assertEqual(code, 0, out + err)
        self.start('relative-child', 'relative-child', cwd=self.agent)
        entry = seats.registry()['seats']['name:relative-child']
        self.assertEqual(entry['scope'], [str(narrow.resolve())])
        self.assertEqual(entry['read_scope'], [str(inputs.resolve())])
        self.assertEqual(self.write('relative-child', narrow / 'ok')[2], 0)
        self.assertEqual(self.write('relative-child', self.agent / 'business' / 'narrow' / 'no')[2], 2)

    def test_notices_and_journal_require_the_current_membership_epoch(self):
        self.turn('rank-child', 'FIRST RANK EPOCH')
        self.ok('rl', 'tell', 'rank-child', 'first epoch notice')
        self.ok('control', 'tell', 'rank-child', 'global notice before move')
        original = seats.membership('name:rank-child')
        first = next(row for row in journal.records(store.today()) if row['prompt'] == 'FIRST RANK EPOCH')
        self.assertEqual((first['domain'], first['domain_epoch']), original)
        self.assertIn('FIRST RANK EPOCH', self.ok('rl', 'journal', '--since', '2000-01-01'))
        self.ok('control', 'seat', 'move', 'rank-child', '--parent', 'agent-lead')
        out = self.prompt('rank-child', 'MIDDLE AGENT EPOCH')
        self.assertIn('global notice before move', out)
        self.assertNotIn('first epoch notice', out)
        self.run_hook('claude', self.claude('Stop', 'rank-child', last_assistant_message='Done.'))
        self.ok('al', 'tell', 'rank-child', 'agent epoch notice')
        self.ok('control', 'seat', 'move', 'rank-child', '--parent', 'ranklist-lead')
        self.ok('rl', 'tell', 'rank-child', 'current rank notice')
        out = self.prompt('rank-child', 'CURRENT RANK EPOCH')
        self.assertNotIn('agent epoch notice', out)
        self.assertIn('current rank notice', out)
        self.run_hook('claude', self.claude('Stop', 'rank-child', last_assistant_message='Done.'))
        self.assertNotEqual(original, seats.membership('name:rank-child'))
        for options in (('--since', '2000-01-01'), ('--since', '2000-01-01', '--json'), ('--json',)):
            out = self.ok('rl', 'journal', *options)
            self.assertIn('CURRENT RANK EPOCH', out)
            self.assertNotIn('FIRST RANK EPOCH', out)
            self.assertNotIn('MIDDLE AGENT EPOCH', out)
        self.assertIn('FIRST RANK EPOCH', self.ok('control', 'journal', '--since', '2000-01-01'))

    def test_hook_allows_domain_inbox_close_with_child_todo_evidence(self):
        self.ok('rank-child', 'propose', 'follow-up', '--kind', 'crossseat', '--seat', 'rank-child')
        item = govern.open_items()[-1]
        self.ok('rl', 'todo', 'assign', 'rank-child', 'record follow-up')
        f = todo.file_of('name:rank-child')
        args = ['inbox', 'close', item['id'], '--left', f'todo:{f}#record follow-up', '--note', 'closure for previous epoch']
        command = 'agent-kit ' + shlex.join(args)
        _, err, code = self.bash('rl', command)
        self.assertEqual(code, 0, err)
        self.assertEqual(self.bash('rl', command + ' > ' + shlex.quote(str(f)))[2], 2)
        private = self.note(memory.seat_dir('name:rank-child'), 'private-note')
        self.assertEqual(self.bash('rl', command + ' && cat ' + shlex.quote(str(private)))[2], 2)
        self.ok('rl', *args)
        self.assertEqual(json.loads(self.ok('rl', 'inbox', 'show', item['id']))['status'], 'closed')
        self.ok('control', 'seat', 'move', 'rank-child', '--parent', 'agent-lead')
        self.assertNotIn('closure for previous epoch', self.prompt('rank-child'))

    def test_declarative_shell_paths_require_a_matching_command_path(self):
        directory = memory.domain_dir(self.rank_domain)
        for name, pattern in (('paths-only', ''), ('paths-and-pattern', '  pattern: touch\n')):
            p, text = self.domain_rule(directory, name=name, sample='touch /private/foo')
            text = text.replace('  pattern: domain-demo\n', '  paths: ["/private/*"]\n' + pattern)
            self.assertEqual(self.write('rl', p, text, finish=True)[2], 0)
        self.ok('rl', 'rules', 'test')
        self.assertEqual(self.bash('rank-child', 'echo unrelated')[2], 0)
        self.assertEqual(self.bash('rank-child', 'echo touch unrelated')[2], 0)
        _, err, code = self.bash('rank-child', 'touch /private/foo')
        self.assertEqual(code, 2, err)
        self.assertIn('paths-only', err)
        self.assertIn('paths-and-pattern', err)
        _, err, code = self.bash('rank-child', 'cat /private/foo')
        self.assertEqual(code, 2, err)
        self.assertIn('paths-only', err)
        self.assertNotIn('paths-and-pattern', err)

    def test_unknown_duplicate_and_missing_registry_keys_fail_closed(self):
        path = store.path(seats.REGISTRY)
        original = path.read_text()
        for text, reason in (('{"governnance":"name:control"}', 'unknown registry keys'),
                             ('{"governance":"name:control","governance":""}', 'duplicate registry key'),
                             ('{"seats":{"name:work":{"duty":"old","duty":"new"}}}', 'duplicate registry key')):
            path.write_text(text)
            self.assertIn(reason, self.denied('control', 'doctor'))
            self.assertIn(reason, self.denied('rl', 'seat', 'new', 'bad'))
            self.assertEqual(self.write('rl', self.rank / 'bad')[2], 2)
        path.unlink()
        self.assertIn('missing registry', self.denied('control', 'doctor'))
        with store.update_json(store.path('config.json')) as cfg:
            cfg.pop('seat_registry_required', None)
        store.write_json(store.path(*govern.INBOX), {'items': [{'handler': self.rank_domain}]})
        self.assertIn('missing registry', self.denied('control', 'doctor'))
        path.write_text(original)

    def test_daily_and_error_watermarks_retry_after_budget_rejection(self):
        from agentkit.i18n import t
        rows = [dict(seat='name:rank-child', state='due', title=f'task-{i} ' + 'd' * 65, output='today')
                for i in range(3)]
        store.write_json(store.state('daily.json'), {'run': 'round-1', 'todo': rows})
        path = store.state('hook-errors.log')
        store.write_text(path, 'test error\n')
        self.policy(budgets={'session_total': 30})
        out = self.prompt('rank-child')
        self.assertNotIn('task-', out)
        self.assertNotIn(str(path), out)
        self.assertNotIn('daily_told', session.load('rank-child'))
        self.assertNotIn('errors_told', session.load('rank-child'))
        partial_budget = len(t('daily.todo-changed')) + len(f"\n- [due] {rows[0]['title']} (today)")
        self.policy(budgets={'session_total': partial_budget})
        for i in range(2):
            out = self.prompt('rank-child')
            self.assertIn(f'task-{i}', out)
            self.assertEqual(out.count('task-'), 1)
            self.assertNotIn('daily_told', session.load('rank-child'))
        self.policy(budgets={'session_total': 10000})
        out = self.prompt('rank-child')
        self.assertIn('task-2', out)
        self.assertEqual(out.count('task-'), 1)
        self.assertIn(str(path), out)
        self.assertEqual(session.load('rank-child')['daily_told'], 'round-1')
        self.assertEqual(session.load('rank-child')['errors_told'], path.stat().st_mtime)
        out = self.prompt('rank-child')
        self.assertNotIn('task-', out)
        self.assertNotIn(str(path), out)

    def test_error_notice_includes_exactly_24_hours(self):
        path = store.state('hook-errors.log')
        store.write_text(path, 'test error\n')
        m = path.stat().st_mtime
        with mock.patch.object(hook.time, 'time', return_value=m + 86400):
            self.assertIn(str(path), self.prompt('direct'))
            self.assertEqual(session.load('direct')['errors_told'], m)
            self.assertNotIn(str(path), self.prompt('direct'))

    def test_error_notice_skips_expired_log_then_reports_new_error_once(self):
        path = store.state('hook-errors.log')
        store.write_text(path, 'old error\n')
        old = int(path.stat().st_mtime) - 86401
        os.utime(path, (old, old))
        self.assertNotIn('errors_told', session.load('direct'))
        self.assertNotIn(str(path), self.prompt('direct'))
        self.assertEqual(session.load('direct')['errors_told'], old)

        store.append_line(path, 'new error')
        m = path.stat().st_mtime
        self.assertIn(str(path), self.prompt('direct'))
        self.assertEqual(session.load('direct')['errors_told'], m)
        self.assertNotIn(str(path), self.prompt('direct'))

    def test_concurrent_hook_save_preserves_seat_rename_and_move(self):
        old = 'name:rank-child'
        for mutate, new, domain in ((lambda: seats.move(old, 'name:agent-lead'), old, self.agent_domain),
                                    (lambda: seats.rename(old, 'name:renamed'), 'name:renamed', self.agent_domain)):
            hook_saving = threading.Event()
            mutation_updating = threading.Event()
            release = threading.Event()
            save = session.save
            update = session.update_seats

            def wait_before_save(sid, state):
                if not hook_saving.is_set():
                    hook_saving.set()
                    if not release.wait(10):
                        raise TimeoutError('test hook was not released')
                return save(sid, state)

            def update_after_registry(*args, **kwargs):
                mutation_updating.set()
                return update(*args, **kwargs)

            with mock.patch.object(session, 'save', side_effect=wait_before_save), \
                    mock.patch.object(session, 'update_seats', side_effect=update_after_registry), \
                    ThreadPoolExecutor(max_workers=2) as pool:
                hook_run = pool.submit(self.prompt, 'rank-child', 'hook was still running')
                try:
                    self.assertTrue(hook_saving.wait(5))
                    mutation = pool.submit(mutate)
                    self.assertTrue(mutation_updating.wait(5))
                    self.assertFalse(mutation.done())
                finally:
                    release.set()
                hook_run.result(timeout=10)
                mutation.result(timeout=10)
            saved = session.load('rank-child')
            self.assertEqual(saved['seat'], new)
            self.assertEqual((saved['domain'], saved['domain_epoch']), seats.membership(new, 'rank-child'))
            self.assertEqual(saved['domain'], domain)
            self.assertEqual(saved['prompt'], 'hook was still running')

    def test_bad_imported_scope_warns_without_bricking_unrelated_writes(self):
        external = self.tmp / 'imported-seats.json'
        store.write_json(external, {'rank-child': {'scope': [str(self.agent)]}})
        self.policy(seat_registry_import=str(external))
        out = self.denied('control', 'doctor')
        self.assertIn('rank-child', out)
        self.assertIn('exceeds the lead ceiling', out)
        self.assertEqual(self.write('rank-child', self.agent / 'no')[2], 2)
        self.ok('control', 'seat', 'new', 'unrelated-work')
        self.start('auto-seat', 'auto-seat')
        reg = seats.registry()
        self.assertIn('name:unrelated-work', reg['seats'])
        self.assertIn('name:auto-seat', reg['seats'])
        self.assertIn('exceeds the lead ceiling', self.denied('control', 'seat', 'admit', 'rank-child', '--name', 'changed'))

    def test_policy_scope_change_leaves_the_registry_readable(self):
        child_scope = self.rank / 'child' / 'work'
        child_scope.mkdir(parents=True)
        self.ok('control', 'seat', 'admit', 'rank-child', '--scope', str(child_scope))
        self.policy(scope_extra=[str(child_scope.parent)])
        path = store.path(seats.REGISTRY)
        self.assertIn('name:rank-child', seats._load(path)['seats'])
        self.assertEqual(self.bash('rank-child', 'ls')[2], 0)
        self.assertEqual(self.write('direct', self.project / 'ordinary')[2], 0)
        self.assertIn('exceeds the lead ceiling', self.denied('control', 'doctor'))
        self.assertIn('exceeds the lead ceiling', self.denied('control', 'seat', 'admit', 'rank-child', '--name', 'updated'))

    def test_unsessioned_daily_from_registered_work_directory(self):
        directory = self.tmp / 'cron-cwd'
        directory.mkdir()
        self.start('cron-work', cwd=directory)
        self.assertIn(f'dir:{directory.resolve()}', seats.registry()['seats'])
        self.denied('cron-work', 'daily')
        code, out, err = self.cli('daily', cwd=directory)
        self.assertEqual(code, 0, out + err)
        self.assertTrue(store.read_json(store.state('daily.json'))['checked'])

    def test_doctor_does_not_execute_scripts_or_write_rule_health(self):
        marker = store.state('executed')
        script = memory.domain_dir(self.rank_domain) / 'rule.py'
        body = f'from pathlib import Path\nPath({str(marker)!r}).write_text("executed")\nRULES = []\n'
        store.write_text(script, body)
        global_script = store.path('rules', 'global.py')
        store.write_text(global_script, body)
        store.path('rules', 'alias.py').symlink_to(script)

        def snapshot():
            return {p.relative_to(self.home()): p.read_bytes() if p.is_file() else None for p in self.home().rglob('*')}

        before = snapshot()
        for sid in ('control', 'rl', 'rank-child'):
            self.assertIn('OK rule self-test: 0 failures', self.ok(sid, 'doctor'))
        self.assertEqual(snapshot(), before)
        self.assertFalse(marker.exists())
        self.assertFalse(store.state('rule-health.json').exists())

    def test_rule_approval_rejects_questions_and_requires_every_batch_target_to_be_named(self):
        files = {}
        for name in ('rule-a', 'rule-b', 'rule-c'):
            p, text = self.domain_rule(memory.domain_dir(self.rank_domain), name=name)
            store.write_text(p, text)
            files[name] = p
        for message, quote in (('Should we reject rule-b?', 'reject rule-b'),
                               ('For rule-b, should we reject rule-b? Please explain the trade-offs.', 'reject rule-b'),
                               ('For rule-b, should we reject rule-b？ Please explain.', 'reject rule-b'),
                               ('Can we reject rule-b', 'reject rule-b'),
                               ('Will you reject rule-b', 'reject rule-b'),
                               ('是否驳回 rule-b', '驳回 rule-b'),
                               ('Reject rule-b？', 'Reject rule-b')):
            with self.subTest(message=message):
                self.prompt('rl', message)
                self.denied('rl', 'memory', 'reject', 'rule-b', '--quote', quote)
                self.assertTrue(files['rule-b'].is_file())
        message = 'Please reject RULE-A.md'
        self.prompt('rl', message)
        self.denied('rl', 'memory', 'reject', 'rule-b', 'rule-c', '--quote', message)
        self.denied('rl', 'memory', 'reject', 'rule-a', 'rule-b', '--quote', message)
        self.assertTrue(all(p.is_file() for p in files.values()))
        for message in ('Please reject rule-a and keep rule-b.', '请驳回 rule-a，并保留 rule-b。'):
            self.prompt('rl', message)
            self.denied('rl', 'memory', 'reject', 'rule-b', '--quote', message)
            self.denied('rl', 'memory', 'reject', 'rule-a', 'rule-b', '--quote', message)
            self.assertTrue(all(p.is_file() for p in files.values()))
        message = 'Please reject rule-a and keep rule-b.'
        self.prompt('rl', message)
        self.ok('rl', 'memory', 'reject', 'rule-a.md', '--quote', message)
        self.assertFalse(files['rule-a'].exists())
        self.assertTrue(files['rule-b'].exists())
        for action, message, quote in (('approve', 'Can we approve the check', 'approve the check'),
                                       ('governance', 'Should we set the governance seat?', 'governance seat'),
                                       ('confirm', 'Confirm rule-b, 可以吗', 'Confirm rule-b')):
            self.prompt('rl', message)
            self.assertFalse(govern.user_said(quote, 'name:ranklist-lead', action=action, session='rl'))
        message = 'Confirm rule-b and confirm RULE-C together'
        self.prompt('rl', message)
        self.ok('rl', 'memory', 'confirm', 'rule-b', 'rule-c', '--quote', message)
        confirmed = store.read_json(store.path(*govern.CONFIRMED))
        self.assertIn(f'{self.rank_domain}:rule-b', confirmed)
        self.assertIn(f'{self.rank_domain}:rule-c', confirmed)

    def test_read_guard_blocks_container_searches_and_allows_authorized_subpaths(self):
        own_domain = memory.domain_dir(self.rank_domain)
        sibling_domain = memory.domain_dir(self.agent_domain)
        own_memory = memory.seat_dir('name:ranklist-lead')
        peer_memory = memory.seat_dir('name:agent-child')
        child_todo = todo.file_of('name:rank-child')
        for directory in (own_domain, sibling_domain, own_memory, peer_memory):
            self.note(directory, 'read-guard')
        todo.add('name:rank-child', 'visible child task', 'waiting: user')
        self.ok('control', 'seat', 'new', 'global-review', '--tags', 'journal')
        self.start('global-review', 'global-review')
        for path in (store.path('domains'), store.path('seats'), sibling_domain, peer_memory):
            quote = shlex.quote(str(path))
            commands = [f'{cmd} {quote}' for cmd in ('rg secret', 'grep -R secret', 'find', 'ls', 'cat', 'head', 'tail')]
            for command in commands:
                self.assertEqual(self.bash('rl', command)[2], 2, command)
            for tool in ('Read', 'Grep', 'Glob', 'LS'):
                payload = self.claude('PreToolUse', 'rl', tool_name=tool, tool_input={'path': str(path)})
                self.assertEqual(self.run_hook('claude', payload)[2], 2, (path, tool))
            for sid in ('control', 'global-review'):
                self.assertEqual(self.bash(sid, f'rg secret {quote}')[2], 0, (path, sid))
        home = shlex.quote(str(self.home()))
        for command in (f'cd {home} && ls seats', f'cd {home} && rg secret .',
                        f'cd {home} && rg /path-shaped-pattern',
                        f"cd {home} && rg --glob '*.md' /path-shaped-pattern",
                        f"cd {home} && find -name '*.md'",
                        f'cd {home} && find domains', f'rg secret {home}/domains/*'):
            self.assertEqual(self.bash('rl', command)[2], 2, command)
        glob = self.claude('PreToolUse', 'rl', tool_name='Glob', tool_input={'pattern': str(sibling_domain / '*.md')})
        self.assertEqual(self.run_hook('claude', glob)[2], 2)
        for root, expected in ((sibling_domain, 2), (peer_memory, 2), (own_domain, 0), (own_memory, 0)):
            _, err, code = self.bash('rl', "rg '/internal/api'", cwd=root)
            self.assertEqual(code, expected, (root, err))
            payload = self.claude('PreToolUse', 'rl', root, tool_name='Glob', tool_input={'pattern': '**/*.md'})
            self.assertEqual(self.run_hook('claude', payload)[2], expected, root)
        for path in (own_domain, own_memory, memory.global_dir(), norms.global_file(), child_todo):
            _, err, code = self.bash('rl', f'rg phrase {shlex.quote(str(path))}')
            self.assertEqual(code, 0, err)
        self.assertEqual(self.bash('rl', f'rg phrase {shlex.quote(str(child_todo.parent))}')[2], 2)
        (own_domain / 'sibling-link').symlink_to(sibling_domain, target_is_directory=True)
        self.assertEqual(self.bash('rl', f'rg --follow secret {shlex.quote(str(own_domain))}')[2], 2)

    def test_registry_rejects_unknown_entry_keys_and_registry_wipes(self):
        path = store.path(seats.REGISTRY)
        original = path.read_text()
        registry = json.loads(original)
        child = registry['seats']['name:rank-child']
        child['parent_domian'] = child.pop('parent_domain')
        for contents, reason in ((json.dumps(registry), 'unknown seat entry keys: parent_domian'),
                                 ('{}', 'wiped registry'), ('\n', 'empty seat registry'),
                                 ('{"seats": {}, "governance": ""}', 'wiped registry')):
            with self.subTest(contents=contents):
                path.write_text(contents)
                self.assertIn(reason, self.denied('control', 'doctor'))
                self.assertIn(reason, self.denied('rl', 'propose', 'must remain blocked'))
                self.assertEqual(self.write('rl', self.agent / 'must-remain-blocked')[2], 2)
        path.unlink()
        store.path('config.json').unlink()
        store.path(*govern.INBOX).unlink(missing_ok=True)
        self.assertFalse(store.path('domains').exists())
        self.assertIn('missing registry', self.denied('control', 'doctor'))  # the local Git history proves governance
        path.write_text(original)

    def test_missing_registry_detects_domain_artifacts_without_git_or_config(self):
        path = store.path(seats.REGISTRY)
        original = path.read_text()
        path.unlink()
        store.path('config.json').unlink()
        store.path(*govern.INBOX).unlink(missing_ok=True)
        memory.domain_home(self.rank_domain).mkdir(parents=True)
        with mock.patch.object(store, 'git', side_effect=AssertionError('domain evidence should be sufficient')):
            with self.assertRaisesRegex(seats.RegistryError, 'missing registry'):
                seats.registry()
        path.write_text(original)

    def test_destructive_operations_cannot_target_the_data_home_or_its_ancestor(self):
        self.ok('control', 'seat', 'new', 'unscoped-ancestor', '--lead')
        self.start('unscoped-ancestor', 'unscoped-ancestor')
        home, parent, backup = (shlex.quote(str(p)) for p in (self.home(), self.home().parent, self.tmp / 'backup'))
        commands = (f'mv {home} {backup}', f'mv {parent} {backup}', f'rm -rf {home}',
                    f'rmdir {parent}', f'chmod 000 {home}', f'chown nobody {parent}',
                    f'ln -sfn {backup} {home}', f'rm -rf {parent}/.agent-*', f'find {home} -delete',
                    f'find {parent} -name "*.tmp" -delete', f'cd {home} && find . -delete',
                    f'find {home} "(" -name "*.tmp" -delete ")"')
        for sid in ('unscoped-ancestor', 'control'):
            for command in commands:
                _, err, code = self.bash(sid, command)
                self.assertEqual(code, 2, command)
                self.assertIn('AK-internal-files', err)
            self.assertEqual(self.bash(sid, f'ls {home}')[2], 0)
            self.assertNotIn('AK-internal-files', self.bash(sid, f'find {home} -print')[1])

    def test_non_governance_hook_blocks_forged_hooks_and_session_overrides(self):
        for command in ('cat fixture.json | agent-kit hook --harness claude',
                        'bash -c "agent-kit hook --harness codex"',
                        'CLAUDE_CODE_SESSION_ID=control agent-kit journal',
                        'env ANTIGRAVITY_CONVERSATION_ID=control agent-kit activity --all',
                        'env -u CODEX_SESSION_ID agent-kit daily',
                        'env -i AGENT_KIT_HOME=/tmp/fake agent-kit journal',
                        'export CODEX_SESSION_ID=control; agent-kit journal',
                        'unset CLAUDE_CODE_SESSION_ID; agent-kit journal',
                        'X=agent-kit CODEX_CI=1 agent-kit journal'):
            _, err, code = self.bash('rl', command)
            self.assertEqual(code, 2, command)
            self.assertIn('AK-internal-files', err)
        self.assertEqual(self.bash('rl', 'agent-kit seat new safe-launcher')[2], 0)
        self.assertIn('AGENT_KIT_SEAT="safe-launcher" claude', self.ok('rl', 'seat', 'new', 'safe-launcher'))

    def test_missing_or_unknown_harness_id_cannot_use_terminal_or_cron_authority(self):
        from agentkit import cli
        self.turn('agent-child', 'private domain journal entry')
        cwd = self.tmp / 'registered-cron-cwd'
        cwd.mkdir()
        self.start('registered-cron', cwd=cwd)
        for env in ({'CLAUDECODE': '1'}, {'CODEX_CI': '1'}, {'ANTIGRAVITY_LS_ADDRESS': 'present'},
                    {'CODEX_SESSION_ID': ''}, {'ANTIGRAVITY_CONVERSATION_ID': 'missing'}):
            with self.subTest(env=env):
                with mock.patch.dict(os.environ, env), mock.patch.object(cli.sys.stdin, 'isatty', return_value=True), \
                        mock.patch.object(cli.sys.stdout, 'isatty', return_value=True), mock.patch('builtins.input') as prompt:
                    self.assertFalse(cli.human())
                    prompt.assert_not_called()
                for args in (('daily',), ('journal', '--json'), ('activity', '--all'),
                             ('transcript', 'agent-child', '--paths'), ('seat', 'new', 'spoof', '--lead'),
                             ('uninstall',)):
                    code, out, err = self.cli(*args, env=env, cwd=cwd)
                    self.assertEqual(code, 1, (args, out, err))
                    self.assertIn('no registered seat', err)
        code, out, err = self.cli('journal', '--since', '2000-01-01', cwd=cwd)
        self.assertEqual(code, 0, err)
        self.assertIn('private domain journal entry', out)
        code, out, err = self.cli('daily', cwd=cwd)
        self.assertEqual(code, 0, out + err)
        code, out, err = self.cli('seat', 'new', 'agy-child', env={'ANTIGRAVITY_CONVERSATION_ID': 'al'})
        self.assertEqual(code, 0, out + err)
        self.assertEqual(seats.domain('name:agy-child'), self.agent_domain)

    def test_imported_relative_scopes_use_the_resolved_registry_file_directory(self):
        policy_dir, inputs = self.rank / 'policy', self.rank / 'inputs'
        policy_dir.mkdir()
        inputs.mkdir()
        source = self.rank / 'registry.json'
        store.write_json(source, {'rank-child': {'scope': ['policy'], 'read_scope': ['inputs']}})
        alias = self.agent / 'registry-link.json'
        alias.symlink_to(source)
        self.policy(seat_registry_import=str(alias))
        for cwd in (self.project, self.agent):
            code, out, err = self.cli('seat', 'list', cwd=cwd)
            self.assertEqual(code, 0, err)
            self.assertIn(f'scope={policy_dir.resolve()}', out)
            self.assertIn(f'read_scope={inputs.resolve()}', out)
        self.assertEqual(self.write('rank-child', policy_dir / 'allowed')[2], 0)
        self.assertEqual(self.write('rank-child', self.agent / 'policy' / 'denied')[2], 2)
        self.ok('control', 'doctor')
        alias.unlink()
        alias.symlink_to(self.agent / 'unavailable.json')
        self.assertEqual(self.write('rank-child', policy_dir / 'still-allowed')[2], 0)
        self.assertEqual(self.write('rank-child', self.agent / 'policy' / 'still-denied')[2], 2)
        self.assertIn('using the last valid import', self.denied('control', 'doctor'))

    def test_shell_path_rules_match_globs_with_existing_and_missing_targets(self):
        folder = self.rank / 'client records'
        folder.mkdir()
        match = (folder / 'only.csv').resolve()
        glob = shlex.quote(str(folder.resolve()) + '/') + '*.csv'
        p, text = self.domain_rule(memory.domain_dir(self.rank_domain), name='glob-record',
                                   sample=f'cat {glob}')
        text = text.replace('  pattern: domain-demo\n', f'  paths: {json.dumps([str(match)])}\n')
        self.write('rl', p, text, finish=True)
        for present in (False, True):
            if present:
                match.write_text('fixture')
            for command, cwd in ((f'cat {glob}', self.project), ('cat *.csv', folder),
                                 (f'cd {shlex.quote(str(folder))} && cat *.csv', self.project)):
                _, err, code = self.bash('rank-child', command, cwd=cwd)
                self.assertEqual(code, 2, err)
                self.assertIn('glob-record', err)
        self.assertEqual(self.bash('rank-child', 'cat *.csv', cwd=self.project)[2], 0)
        self.assertEqual(self.bash('rank-child', 'cat *.txt', cwd=folder)[2], 0)
        self.assertEqual(self.bash('rank-child', 'echo unrelated')[2], 0)

        regex_rule, text = self.domain_rule(memory.domain_dir(self.rank_domain), name='glob-regex', sample=f'cat {glob}')
        text = text.replace('  pattern: domain-demo\n', f'  paths: {json.dumps([r"re:/only[.]csv$"])}\n')
        self.write('rl', regex_rule, text, finish=True)
        self.assertIn('glob-regex', self.bash('rank-child', f'cat {glob}')[1])

    def test_first_hook_save_follows_concurrent_rename_chain(self):
        self.ok('rl', 'seat', 'new', 'first-race')
        sid = 'first-hook'
        saving = threading.Event()
        release = threading.Event()
        save = session.save

        def before_first_save(sid, state):
            self.assertEqual(state['seat'], 'name:first-race')
            self.assertFalse(session._file(sid).exists())
            saving.set()
            self.assertTrue(release.wait(10))
            save(sid, state)

        with mock.patch.object(session, 'save', side_effect=before_first_save), ThreadPoolExecutor(max_workers=1) as pool:
            first = pool.submit(self.start, sid, 'first-race')
            try:
                self.assertTrue(saving.wait(5))
                seats.rename('name:first-race', 'name:middle-race')
                seats.rename('name:middle-race', 'name:final-race')
                self.assertFalse(session._file(sid).exists())
            finally:
                release.set()
            first.result(timeout=10)
        raw = store.read_json(session._file(sid))
        self.assertEqual(raw['seat'], 'name:final-race')
        self.assertEqual((raw['domain'], raw['domain_epoch']), seats.membership('name:final-race', sid))
        self.assertNotIn('name:first-race', seats.registry()['seats'])
        store.write_json(session._file(sid), dict(raw, seat='name:first-race'))
        self.assertEqual(session.load(sid)['seat'], 'name:final-race')


class DirectPeers(Home):
    a, b, c = 'name:worker-a', 'name:worker-b', 'name:worker-c'
    lead = 'name:lead-a'

    def setUp(self):
        super().setUp()
        seats.set_governance('name:control')
        seats.admit(self.lead, lead=True)
        for seat in (self.a, self.b, self.c):
            sid = seat[5:]
            seats.admit(seat, parent=self.lead, session_id=sid)
            session.save(sid, {'sid': sid, 'seat': seat})

    def check_command(self, seat, args, allowed, sid=None):
        sid = sid or seat[5:]
        command = 'agent-kit ' + args
        ctx = dict(seat=seat, session=sid, registry=seats.registry())
        self.assertEqual(builtin.delegated_cmd(shell.commands(command)[0], ctx), allowed, command)
        blocks, _, _ = hook.judge(seat, str(self.project), command=command, session_id=sid)
        if allowed:
            self.assertEqual(blocks, [], command)
        else:
            self.assertIn('AK-governance-files', dict(blocks), command)

    def test_bidirectional_delivery_and_lead_authority(self):
        seats.admit('name:lead-b', lead=True)
        for parent_a, parent_b, pair in ((self.lead, self.lead, [self.a, self.b]),
                                         (self.lead, 'name:lead-b', ['worker-a', 'worker-b']),
                                         ('', '', ['worker-a', self.b])):
            with self.subTest(parents=(parent_a, parent_b)):
                self.policy(direct_peers=[pair])
                seats.move(self.a, parent_a)
                seats.move(self.b, parent_b)
                self.assertFalse({self.a, self.b} & seats.named_in_policy())
                for source, target, lead in ((self.a, self.b, parent_b), (self.b, self.a, parent_a)):
                    sid = source[5:]
                    self.assertTrue(seats.authorize(source, sid, 'tell', target))
                    if lead:
                        for action in ('manage_child', 'tell', 'assign'):
                            self.assertTrue(seats.authorize(lead, '', action, target))
                    for args in (f'tell {target[5:]} message', f'dispatch {target} message',
                                 f'tell --now --trigger wake --reply-to=ref {target[5:]} message',
                                 f'dispatch --trigger=wake --reply-to ref {target[5:]} message'):
                        self.check_command(source, args, True)
                    env = {'AGENT_KIT_SESSION': sid, 'AGENT_KIT_NO_TMUX': '1', 'AGENT_KIT_DISABLE_AGENTAPI': '1'}
                    for cmd in (['tell'], ['dispatch', '--json'], ['tell', '--now', '--json']):
                        code, out, err = self.cli(*cmd, target[5:], 'message', env=env)
                        self.assertEqual(code, 0, err)
                        mid = json.loads(out)['notice_id'] if '--json' in cmd else out.strip()
                        notice, = store.read_json(govern.seatbox(target), {})['items']
                        self.assertEqual((notice['id'], notice['from']), (mid, source))
                        self.assertEqual((notice['domain'], notice['domain_epoch']), seats.membership(target))
                        delivered, = govern.deliver(target, session_id=target[5:])
                        self.assertEqual((delivered['from'], delivered['text']), (source, 'message'))

    def test_unpaired_and_unadmitted_seats(self):
        pending, missing = 'name:seat-a', 'name:seat-b'
        self.policy(strict=True, direct_peers=[[self.a, peer] for peer in (self.b, pending, missing)])
        self.assertEqual(seats.on_session_start(pending, 'pending'), 'pending')
        for peer in (self.c, pending, missing):
            for source, target in ((self.a, peer), (peer, self.a)):
                with self.subTest(source=source, target=target):
                    actor = (source, source[5:])
                    self.assertFalse(seats.authorize(*actor, 'tell', target))
                    for cmd in ('tell', 'dispatch'):
                        self.check_command(source, f'{cmd} {target} message', False)
                    for send in (govern.tell, dispatch.dispatch):
                        with self.assertRaisesRegex(ValueError, 'seat authority denied: tell'):
                            send(target, 'message', actor=actor)
        self.assertFalse(seats.authorize(self.a, 'worker-a', 'tell', self.a))

    def test_sessions_need_a_registered_identity(self):
        directory = f'dir:{self.project}'
        seats.admit(directory, session_id='known')
        self.policy(strict=True, inherit_dir_sessions=False, direct_peers=[[directory, self.b], [self.a, self.b]])
        for sid, allowed in (('known', True), ('unknown', False)):
            self.assertEqual(seats.authorize(directory, sid, 'tell', self.b), allowed)
            self.check_command(directory, 'dispatch worker-b message', allowed, sid)
        with self.assertRaisesRegex(ValueError, 'seat authority denied: tell'):
            govern.tell(self.b, 'message', actor=(directory, 'unknown'))
        cmd = shell.commands('agent-kit tell worker-b message')[0]
        self.assertFalse(builtin.delegated_cmd(cmd, dict(ephemeral=True, seat=self.a, session='worker-a')))
        session.save('temporary', dict(sid='temporary', seat=self.a, ephemeral=True))
        code, _, err = self.cli('tell', self.b, 'message', env={'AGENT_KIT_SESSION': 'temporary'})
        self.assertNotEqual(code, 0)
        self.assertIn('no registered seat', err)
        self.assertFalse(govern.deliver(self.b))

    def test_direct_peers_grant_no_management_or_queue_controls(self):
        self.policy(direct_peers=[[self.a, self.b]])
        for action in ('admit_child', 'manage_child', 'assign', 'todo_read', 'history_target'):
            self.assertFalse(seats.authorize(self.a, 'worker-a', action, self.b))
        domain = seats.domain(self.b)
        self.assertFalse(seats.authorize(self.a, 'worker-a', 'domain_write', domain))
        self.assertFalse(seats.authorize(self.a, 'worker-a', 'inbox_handle', {'handler': domain}))
        item = govern.add('proposal', 'message', self.b, notify=False)
        for args in ('seat admit worker-b', 'seat new worker-b', 'seat duty worker-b',
                     'todo assign worker-b task', 'transcript worker-b', f'inbox close {item}',
                     f'inbox escalate {item}', 'dispatch --status', 'dispatch worker-b --status'):
            self.check_command(self.a, args, False)
        for source in (self.a, self.lead):
            for args in ('--drain name:worker-b', '--watch-queue name:worker-b', 'worker-b --drain',
                         '--status worker-b --watch-queue', '--drain --status worker-b',
                         '--poll=1 --watch-queue worker-b', 'worker-b --dra', '--trigger --drain worker-b'):
                self.check_command(source, 'dispatch ' + args, False)
            for args in ('-- worker-b --drain', 'worker-b -- --status', '--trigger=--watch-queue worker-b message'):
                self.check_command(source, 'dispatch ' + args, True)
        self.check_command(self.lead, 'dispatch --status', True)

    def test_launch_overrides_require_management_before_writing(self):
        self.policy(direct_peers=[[self.a, self.b]])
        env = {'AGENT_KIT_SESSION': 'worker-a', 'AGENT_KIT_NO_TMUX': '1', 'AGENT_KIT_DISABLE_AGENTAPI': '1'}
        for cmd in (['dispatch'], ['tell', '--now'], ['tell']):
            for option in (['--cwd', str(self.project)], ['--harness=codex'], ['--cwd='], ['--harness=']):
                args = [*cmd, 'worker-b', 'message', *option]
                self.check_command(self.a, shlex.join(args), False)
                self.check_command(self.lead, shlex.join(args), True)
                code, _, err = self.cli(*args, env=env)
                self.assertNotEqual(code, 0)
                reason = 'manage_child' if cmd == ['tell'] else 'dispatch launch override'
                self.assertIn('seat authority denied: ' + reason, err)
            self.check_command(self.a, shlex.join([*cmd, 'worker-b', '--', '--cwd']), True)
        for option in ('cwd', 'harness'):
            with self.assertRaisesRegex(ValueError, 'dispatch launch override'):
                dispatch.dispatch(self.b, 'message', actor=(self.a, 'worker-a'), **{option: ''})
        self.assertEqual(govern.deliver(self.b), [])
        with mock.patch.object(dispatch, '_attempt_wakeup') as wake:
            dispatch.dispatch(self.b, 'message', actor=(self.lead, ''), cwd=str(self.project), harness='codex')
            self.assertEqual(wake.call_args.kwargs['cwd'], str(self.project))
            self.assertEqual(wake.call_args.kwargs['harness'], 'codex')

    def test_queue_cli_authorizes_parsed_flags_and_requires_sessions(self):
        self.policy(direct_peers=[[self.a, self.b]])
        for sid, seat in (('control', 'name:control'), ('lead-a', self.lead)):
            session.save(sid, dict(sid=sid, seat=seat))
        for flags in (['--drain'], ['--watch-queue', '--max-seconds=0'], ['--status', '--drain'], ['--status']):
            status_only = flags == ['--status']
            for sid in ('', 'worker-a', 'lead-a', 'control'):
                with self.subTest(flags=flags, sid=sid):
                    code, _, err = self.cli('dispatch', *flags, env={'CODEX_CI': '1', 'AGENT_KIT_SESSION': sid})
                    if sid == 'control' or (sid == 'lead-a' and status_only):
                        self.assertEqual(code, 0, err)
                        continue
                    self.assertNotEqual(code, 0)
                    if not sid and not status_only:
                        self.assertIn('no registered seat', err)
                    else:
                        self.assertIn('seat authority denied: ' + ('dispatch status' if status_only else 'hierarchy'), err)

    def test_unbound_directory_sessions_cannot_consume_or_send_peer_messages(self):
        directory = f'dir:{self.project}'
        seats.admit(directory, session_id='known')
        self.policy(strict=True, inherit_dir_sessions=False, direct_peers=[[directory, self.a]])
        for pinned, sid in ((False, 'known'), (True, 'bound')):
            if pinned:
                seats.set_governance(directory, session_id=sid)
                self.policy(governance_seat=directory)
                self.assertIn(directory, seats.named_in_policy())
            self.assertFalse(seats.authorize(directory, 'unknown', 'tell', self.a))
            mid = govern.tell(directory, 'message', actor=(self.a, 'worker-a'))
            box = govern.seatbox(directory)
            before = box.read_bytes()
            self.assertEqual(govern.deliver(directory, session_id='unknown'), [])
            self.assertEqual(box.read_bytes(), before)
            self.assertEqual(govern.deliver(directory, session_id=sid)[0]['id'], mid)
        self.assertFalse(seats.session_registered(seats.registry(), 'name:missing', 'unknown'))

    def test_directory_governance_without_bindings_does_not_register_inbox_sessions(self):
        directory = f'dir:{self.project}'
        seats.admit(directory, session_id='known')
        self.policy(strict=True, inherit_dir_sessions=False, governance_seat=directory,
                    direct_peers=[[directory, self.a]])
        for registered in (False, True):
            if registered:
                seats.set_governance(directory)
            reg = seats.registry()
            self.assertTrue(seats._is_governance(reg, directory, 'unknown'))
            self.assertFalse(seats.session_registered(reg, directory, 'unknown'))
            mid = govern.tell(directory, 'message', actor=(self.a, 'worker-a'))
            self.assertEqual(govern.deliver(directory, session_id='unknown'), [])
            self.assertEqual(govern.deliver(directory, session_id='known')[0]['id'], mid)

    def test_only_virtual_named_governance_can_receive_without_registration(self):
        self.policy(strict=True, governance_seat='virtual')
        for seat in ('name:virtual', 'name:missing'):
            self.assertNotIn(seat, seats.registry()['seats'])
            mid = govern.tell(seat, 'message')
            received = govern.deliver(seat, session_id='caller')
            self.assertEqual([item['id'] for item in received], [mid] if seat == 'name:virtual' else [])

    def test_hook_distinguishes_peer_and_governance_messages_in_both_languages(self):
        self.policy(direct_peers=[[self.a, self.b]])
        domain, epoch = seats.membership(self.b)
        ctx = dict(seat=self.b, session='worker-b', registry=seats.registry(), domain=domain, domain_epoch=epoch)
        for language, prefix in (('zh', '来自'), ('en', 'from')):
            self.policy(language=language)
            for peer in (False, True):
                govern.tell(self.b, 'system message')
                govern.tell(self.b, 'control message', actor=('name:control', ''))
                govern.tell(self.b, 'task', actor=(self.a, 'worker-a'), kind='dispatch')
                if peer:
                    govern.tell(self.b, 'notice', actor=(self.a, 'worker-a'))
                    govern.tell(self.b, 'update', actor=(self.lead, ''))
                delivery = session.Delivery(4000)
                hook.seat_messages(ctx, delivery)
                text, = delivery.parts
                self.assertIn(f'[{prefix} {self.a}] task', text)
                self.assertIn(f'[{prefix} name:control] control message', text)
                self.assertNotIn(f'[{prefix} system]', text)
                if peer:
                    self.assertIn(t('seatbox.peer-head', n=4), text)
                    self.assertNotIn(t('seatbox.head', n=4), text)
                    self.assertIn(f'[{prefix} {self.a}] notice', text)
                    self.assertIn(f'[{prefix} {self.lead}] update', text)
                else:
                    self.assertIn(t('seatbox.head', n=2), text)

    def test_runtime_peer_keys_preserve_whitespace(self):
        self.policy(direct_peers=[[' worker-a ', self.b]])
        other = self.a + ' '
        seats.admit(other, parent=self.lead)
        reg = seats.registry()
        self.assertFalse(seats.are_direct_peers(self.a, self.b, reg=reg))
        self.assertEqual(config.policy_warnings(), [
            t('policy.bad-override', key='direct_peers', field='direct_peers[0]', expected='[seat_a, seat_b]')])
        self.policy(direct_peers=[['worker-a', self.b]])
        self.assertTrue(seats.are_direct_peers(self.a, self.b, reg=reg))
        for a, b in ((other, self.b), (self.b, other)):
            self.assertFalse(seats.are_direct_peers(a, b, reg=reg))
            self.assertFalse(seats.authorize(a, '', 'tell', b, reg=reg))

    def test_pair_validation_deduplicates_in_input_order(self):
        invalid = ['name: worker-b', 'dir:relative', 'dir:', 'unknown:worker-b',
                   ' worker-b', 'worker-b ', self.b + ' ', f'dir:{self.project} ']
        directory = f'dir:{self.project}/shared folder'
        self.policy(direct_peers=[[self.a, x] for x in invalid] +
                    [['worker-b', self.a], [self.a, self.b], [directory, self.c], ['worker-c', directory]])
        self.assertEqual(config.policy()['direct_peers'], [[self.b, self.a], [directory, self.c]])
        self.assertEqual(len(config.policy_warnings()), len(invalid))

    def test_rename_preserves_colons_and_does_not_rewrite_directory_keys(self):
        directory = f'dir:{self.project}'
        named = 'name:' + directory
        seats.admit(named)
        self.policy(direct_peers=[['worker-a', self.b], [directory, self.b], [named, self.c]])
        seats.rename(self.a, 'name:name:c')
        seats.rename(named, 'name:renamed')
        self.assertEqual(store.read_json(store.path('policy.json'))['direct_peers'],
                         [['name:name:c', self.b], [directory, self.b], ['name:renamed', self.c]])

    def test_only_user_policy_can_define_peers(self):
        self.assertEqual(config.policy()['direct_peers'], [])
        self.assertNotIn('direct_peers', govern.PROTECTED_KEYS)
        settings = {'direct_peers': [[self.a, self.b]]}
        path = store.path('policy.json')
        for seat in (self.a, self.lead):
            blocks, _, _ = hook.judge(seat, str(self.project), write=str(path), text=json.dumps(settings))
            self.assertIn('AK-governance-files', dict(blocks))
        store.write_json(self.tmp / 'packs' / 'example' / 'settings.json', settings)
        with mock.patch.object(config, 'PACKS', self.tmp / 'packs'):
            self.policy(packs=['example'])
            self.assertEqual(config.policy()['direct_peers'], [])
            self.assertEqual(config.policy_warnings(), [t('policy.user-only', pack='example', key='direct_peers')])
            self.assertFalse(seats.authorize(self.a, 'worker-a', 'tell', self.b))
            before = path.read_text()
            self.policy(**settings)
            self.assertEqual(govern.guard_policy_write(path, before), [])
            self.assertTrue(seats.authorize(self.a, 'worker-a', 'tell', self.b))

    def test_bad_entries_warn_and_only_valid_pairs_survive(self):
        self.policy(direct_peers={self.a: self.b})
        self.assertEqual(config.policy()['direct_peers'], [])
        self.assertEqual(config.policy_warnings(), [
            t('policy.bad-override', key='direct_peers', field='direct_peers', expected='list')])
        invalid = [None, self.b, [], [self.b], [self.a, self.b, self.c], [self.a, 1], [self.a, ' '],
                   [self.a, 'name:'], [self.a, ':worker-b'], [self.a, self.a], [' worker-a ', self.a]]
        invalid.append([' worker-a ', ' name:worker-c '])
        self.policy(direct_peers=invalid + [['worker-a', 'name:worker-c']])
        self.assertEqual(len(config.policy_warnings()), len(invalid))
        self.assertTrue(all('direct_peers' in msg for msg in config.policy_warnings()))
        self.assertFalse(seats.authorize(self.a, 'worker-a', 'tell', self.b))
        self.assertTrue(seats.authorize(self.a, 'worker-a', 'tell', self.c))

    def test_rename_does_not_transfer_peer_access_through_whitespace(self):
        malformed = ['worker-a ', self.c]
        self.policy(direct_peers=[malformed, [self.b, 'worker-a'], [self.b, self.c]])
        seats.rename(self.a, 'name:next')
        self.assertEqual(store.read_json(store.path('policy.json'))['direct_peers'],
                         [malformed, [self.b, 'next'], [self.b, self.c]])
        seats.admit('name:other')
        seats.rename('name:next', 'name:other ')
        self.assertEqual(store.read_json(store.path('policy.json'))['direct_peers'], [malformed, [self.b, self.c]])
        self.assertFalse(seats.are_direct_peers(self.b, 'name:other', reg=seats.registry()))

    def test_rename_preserves_spelling_and_resolves_old_keys(self):
        self.policy(direct_peers=[['worker-a', self.b], [self.c, self.a]])
        new = 'name:seat-a'
        seats.rename(self.a, new)
        self.assertEqual(store.read_json(store.path('policy.json'), {})['direct_peers'],
                         [['seat-a', self.b], [self.c, new]])
        reg = seats.registry()
        self.assertTrue(seats.are_direct_peers('worker-a', self.b, reg=reg))
        self.assertTrue(seats.authorize(new, 'worker-a', 'tell', self.b, reg=reg))
        self.policy(direct_peers=[[self.a, self.b], [self.a, new]])
        self.assertTrue(seats.are_direct_peers(self.b, new, reg=reg))
        self.assertFalse(seats.are_direct_peers(self.a, new, reg=reg))
