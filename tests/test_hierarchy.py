import json
import os
import shlex
import shutil
import subprocess
import threading
from concurrent.futures import ThreadPoolExecutor
from unittest import mock

from helpers import Home
from agentkit import adopt, builtin, config, govern, journal, memory, norms, seats, session, store, todo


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
                                 ('{}', 'empty seat registry'), ('\n', 'empty seat registry'),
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
