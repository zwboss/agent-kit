import re

from helpers import Home
from agentkit import builtin, config, govern, memory, rules, seats, session


GUIDE = 'AK-norm-landing-guide'
LANDED = 'AK-rule-landed'
PROMPT = '把这个落成规范。'
CONTROL = 'name:control'
LEAD = 'name:domain-lead'
WORK = 'name:worker-a'


class NormLanding(Home):
    def test_standing_policy_recognizes_norms_but_not_generic_rules(self):
        standing = re.compile(config.default_policy()['patterns']['standing'], re.I)
        phrases = (
            '落成规范', '落到规范', '落进规范', '落规范', '落成规则', '落到规则',
            '写成规范', '写进规范', '写成规则', '写进规则', '沉淀成规范', '沉淀为规范',
            '固化成规范', '固化为规范', '固化成规则', '固化为规则', '定成规范', '定为规范',
            '做成规范', '收进规范', '纳入规范', '加个规范', '加条规范', '补一条规范',
            '提个规范', '设为规范', '立个规矩', '立规矩', '作为规范',
            '落成全局规范', '写进领域规范', '固化为长期规范', '作为默认规范', '加个守卫规则',
            'make this a norm', 'turn this into a standing rule', 'save this as a guard rule',
            'add a norm', 'codify this as a norm', 'record this as a norm',
        )
        for phrase in phrases:
            with self.subTest(phrase=phrase):
                self.assertIsNotNone(standing.fullmatch(phrase))
                self.assertEqual(builtin.norm_landing_request(phrase), phrase)
        for phrase in ('以后', '每次都', 'always', 'from now on'):
            with self.subTest(legacy=phrase):
                self.assertIsNotNone(standing.fullmatch(phrase))
        for phrase in ('add a validation rule for SQL queries', '给数据监控加个规则'):
            with self.subTest(business=phrase):
                self.assertIsNone(standing.search(phrase))

    def test_explicit_requests_and_polite_imperatives(self):
        for prompt in ('能不能把这个落成规范？', '可以把这个写成规范吗？', '把这个写成规范好吗？', '加个 hook 吧。',
                       'Can you make this a norm?', 'Could you please turn that into a standing rule?',
                       'Codify this as a rule.', 'Make this a rule.',
                       'Add a validation rule for SQL queries. Make this a norm.'):
            with self.subTest(prompt=prompt):
                self.assertTrue(builtin.norm_landing_request(prompt))
                self.assertTrue(builtin.standing_instruction(prompt))
                self.assertTrue(builtin.rule_landed({'prompt': prompt}, {'tier': 1}))

    def test_guide_and_stop_ignore_business_requests_questions_and_notices(self):
        prompts = (
            '', '   ', '  <notice>把这个落成规范。</notice>', '<notice/> make this a norm',
            '给数据质量校验加个规则。', '给数据监控加个规则。',
            '把 SQL 校验写成规则。', '把限流条件固化为规则。', '把过滤条件写进规则。',
            'Add a validation rule for SQL queries.', 'Codify this routing change as a rule.',
            'Save the new rate-limit policy as a rule.', 'Add a rule.', 'Run the tests.',
            '不用把这个落成规范。', "Don't make this a norm.",
            '怎么落成规范？', '这个应该如何写成规范', '请解释一下怎么把它写成规范。',
            'How do norms work?', 'How do I make this a norm?', 'Should we make this a norm?',
            'Can you explain how to make this a norm?', 'I read the docs. How do I make this a norm?',
        )
        ctx = {'tier': 1, 'seat': WORK}
        for prompt in prompts:
            with self.subTest(prompt=prompt):
                self.assertFalse(builtin.norm_landing_request(prompt))
                self.assertIsNone(builtin.norm_landing_guide({'prompt': prompt}, ctx))
                self.assertIsNone(builtin.rule_landed({'reply': 'OK'}, dict(ctx, state={'prompt': prompt})))

    def test_guide_is_injected_on_user_turn_for_every_window_role(self):
        def prompt(sid):
            out, err, code = self.run_hook('claude', self.claude('UserPromptSubmit', sid, prompt=PROMPT))
            self.assertEqual((err, code), ('', 0))
            return next(line for line in out.splitlines() if f'[{GUIDE}]' in line)

        single = prompt('single')
        for command in ('agent-kit norms check', 'agent-kit rules test'):
            self.assertIn(command, single)
        seats.set_governance(CONTROL)
        seats.admit(CONTROL, session_id='control')
        seats.admit(LEAD, lead=True, session_id='lead')
        seats.admit(WORK, parent=LEAD, session_id='worker')
        seats.admit('name:worker-b', session_id='direct-worker')
        self.assertIn('agent-kit norms check', prompt('control'))
        self.assertIn('domain’s `norms.md`', prompt('lead'))
        self.assertIn('agent-kit propose --kind norm --target global', prompt('lead'))
        self.assertIn('agent-kit propose --kind norm --target domain', prompt('worker'))
        self.assertIn('agent-kit propose --kind norm "<content>"', prompt('direct-worker'))
        config.set_config(language='zh')
        self.assertIn('窗口记忆', prompt('worker'))
        self.assertIn('--kind rule --target global', prompt('lead'))

    def test_stop_requires_work_proposal_even_after_a_durable_write(self):
        result = {'prompt': PROMPT, 'reply': 'OK'}
        ctx = {'tier': 1, 'seat': WORK, 'domain': 'domain-a'}
        for durable in (False, True):
            state = {'touched_durable': durable, 'proposed': False}
            with self.subTest(state=state):
                msg = builtin.rule_landed(result, dict(ctx, state=state))
                self.assertIn('Local window memory alone does not land a norm', msg)
                self.assertIn('agent-kit propose --kind norm --target domain', msg)
        self.assertIsNone(builtin.rule_landed(result, dict(ctx, state={'proposed': True})))
        config.set_config(language='zh')
        self.assertIn('单写窗口记忆不能落成规范', builtin.rule_landed(result, ctx))

    def test_stop_detects_explicit_requests_in_long_prompts_only(self):
        ctx = {'tier': 1, 'seat': WORK}
        background = 'This is background for the requested change. ' * 30
        for prompt in (background + PROMPT, PROMPT + '\n' + background,
                       background + 'Could you make this a norm?'):
            with self.subTest(prompt=prompt[-80:]):
                self.assertIn('agent-kit propose', builtin.rule_landed({'prompt': prompt}, ctx))
        self.assertIsNone(builtin.rule_landed({'prompt': background + '以后都要跑测试。'}, ctx))
        self.assertIsNone(builtin.rule_landed({'prompt': background + '怎么落成规范？'}, ctx))
        self.assertIsNone(builtin.rule_landed({'prompt': '以后都要跑测试。'},
                                             dict(ctx, state={'touched_durable': True})))

    def test_stop_accepts_durable_write_or_proposal_from_lead(self):
        registry = {'seats': {LEAD: {'leads_domain': 'domain-a'}}}
        ctx = {'tier': 1, 'seat': LEAD, 'domain': 'domain-a', 'registry': registry}
        event = {'prompt': PROMPT}
        self.assertIn('domain’s `norms.md`', builtin.rule_landed(event, ctx))
        for state in ({'touched_durable': True}, {'proposed': True}):
            with self.subTest(state=state):
                self.assertIsNone(builtin.rule_landed(event, dict(ctx, state=state)))

    def test_directory_lead_role_only_applies_to_its_bound_session(self):
        seat = 'dir:/repo'
        registry = {'seats': {seat: {'leads_domain': 'domain-a', 'lead_sessions': ['lead']}}}
        ctx = {'tier': 1, 'seat': seat, 'registry': registry, 'state': {'touched_durable': True}}
        event = {'prompt': PROMPT}
        self.assertIsNone(builtin.rule_landed(event, dict(ctx, session='lead', domain='domain-a')))
        self.assertIn('agent-kit propose', builtin.rule_landed(event, dict(ctx, session='other')))

    def test_stop_honors_escape_phrases(self):
        ctx = {'tier': 1, 'seat': WORK, 'state': {'prompt': PROMPT, 'touched_durable': True}}
        for reply in ('不用落到文件，因为现有规范已经覆盖。', 'This is not a standing rule.',
                      'This is already covered by the test norm.'):
            with self.subTest(reply=reply):
                self.assertIsNone(builtin.rule_landed({'reply': reply}, ctx))

    def test_hook_blocks_local_memory_and_accepts_a_domain_proposal(self):
        seats.set_governance(CONTROL)
        seats.admit(LEAD, lead=True)
        seats.admit(WORK, parent=LEAD, session_id='worker')

        def hook(event, **kwargs):
            return self.run_hook('claude', self.claude(event, 'worker', **kwargs))

        hook('UserPromptSubmit', prompt=PROMPT)
        path = memory.seat_dir(WORK) / 'test-before-publish.md'
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('---\nname: test-before-publish\ndescription: Run tests before publishing\n'
                        'metadata:\n  type: user\nsource: the user\n---\nRun tests before publishing.\n')
        hook('PostToolUse', tool_name='Write', tool_input={'file_path': str(path)})
        self.assertTrue(session.load('worker')['touched_durable'])
        self.assertFalse(session.load('worker')['proposed'])
        _, err, code = hook('Stop', last_assistant_message='Saved to window memory.')
        self.assertEqual(code, 2)
        self.assertIn(f'[{LANDED}]', err)

        hook('UserPromptSubmit', prompt=PROMPT)
        text = 'Run tests before publishing.'
        args = ('propose', '--kind', 'norm', '--target', 'domain', text)
        code, out, err = self.cli(*args, env={'CLAUDE_CODE_SESSION_ID': 'worker'})
        self.assertEqual(code, 0, err)
        item, = govern.open_items()
        self.assertEqual(item['handler'], seats.domain(WORK))
        hook('PostToolUse', tool_name='Bash', tool_input={'command': f'agent-kit propose --kind norm --target domain "{text}"'},
             tool_response=out)
        self.assertTrue(session.load('worker')['proposed'])
        _, err, code = hook('Stop', last_assistant_message='Submitted the domain proposal.')
        self.assertEqual((err, code), ('', 0))

    def test_rule_catalog_examples(self):
        guide = next(rule for rule in rules.builtin() if rule.id == GUIDE)
        self.assertEqual((guide.on, guide.action), ({'user_turn'}, 'remind'))
        self.assertFalse(rules.missing_fields({'fields': guide.fields}))
        self.assertEqual(rules.self_test(only={GUIDE, LANDED}), [])
