import json
import re
import shlex
import subprocess
from itertools import product
from unittest.mock import patch

from helpers import Home
from agentkit import builtin, config, dispatch, govern, hook as hook_core, journal, memory, rules, seats, session, store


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
        for phrase in ('以后', '每次都', 'always', 'from now on', '后续都', '后续一律',
                       '后续统一', '后续全部', '后续不再', '后续不要', '后续别'):
            with self.subTest(legacy=phrase):
                self.assertIsNotNone(standing.fullmatch(phrase))
                self.assertEqual(builtin.standing_instruction(phrase), phrase)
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
        for command in ('agent-kit norms check', 'agent-kit rules test', 'before_tool', 'user_turn',
                        'turn_stop', 'Prefer a Hook guard', 'explain why'):
            self.assertIn(command, single)
        seats.set_governance(CONTROL)
        seats.admit(CONTROL, session_id='control')
        seats.admit(LEAD, lead=True, session_id='lead')
        seats.admit(WORK, parent=LEAD, session_id='worker')
        seats.admit('name:worker-b', session_id='direct-worker')
        self.assertIn('agent-kit norms check', prompt('control'))
        self.assertIn('domain’s `norms.md`', prompt('lead'))
        self.assertIn('agent-kit propose --kind norm --target global --wakeup', prompt('lead'))
        self.assertIn('agent-kit propose --kind rule --target global --wakeup', prompt('lead'))
        self.assertIn('include their quote so governance can land it without asking again', prompt('lead'))
        self.assertIn('agent-kit propose --kind norm --target domain --wakeup', prompt('worker'))
        self.assertIn('agent-kit propose --kind rule --target global --wakeup', prompt('worker'))
        self.assertIn('agent-kit propose --kind norm --wakeup "<content>"', prompt('direct-worker'))
        config.set_config(language='zh')
        self.assertIn('窗口记忆', prompt('worker'))
        self.assertIn('--kind rule --target global --wakeup', prompt('lead'))
        self.assertIn('若用户已在本窗口拍板确认，可附上用户原话以便总控免二次确认直接落地', prompt('lead'))

    def test_rule_landed_distinguishes_default_and_explicit_empty_prompts(self):
        event = {'prompt': PROMPT, 'reply': 'OK'}
        self.assertTrue(builtin.rule_landed(event, {}))
        self.assertTrue(builtin.rule_landed(event, {'state': {}}))
        self.assertTrue(builtin.rule_landed(event, {'state': {'turn_start': 0.0, 'prompt': ''}}))
        self.assertTrue(builtin.rule_landed({}, {'state': {'turn_start': 0.0, 'prompt': PROMPT}}))
        self.assertIsNone(builtin.rule_landed(event, {'state': {'turn_start': 1.0, 'prompt': ''}}))
        self.assertIsNone(builtin.rule_landed(event, {'state': {'prompt': ''}}))
        self.assertIsNone(builtin.rule_landed(event, {'state': {'prompt': None}}))

    def test_reply_language_handles_none_prompt(self):
        config.set_config(language='zh')
        event = {'reply': 'The requested changes have been implemented and verified successfully.'}
        self.assertTrue(builtin.reply_language(event, {'state': {'prompt': None}}))

    def test_turn_stop_logs_retraction_with_none_prompt(self):
        state = session.load('worker')
        state.update(turn_start=1.0, prompt=None)
        ctx = dict(state=state, seat=WORK, session='worker', project=str(self.project), tier=1)
        event = dict(harness='antigravity', event='turn_stop', prompt=PROMPT, reply='I was wrong.')
        self.assertEqual(hook_core.on_turn_stop(event, state, ctx)['block'], [])
        error, = store.read_json(store.path(*govern.ERRORS))['items']
        self.assertEqual((error['source'], error['said']), ('retraction', ''))

    def test_antigravity_stop_uses_current_prompt_after_external_wakeup(self):
        seats.set_governance(CONTROL)
        seats.admit(CONTROL, session_id='control')

        def hook(event, **kwargs):
            return self.run_hook('antigravity', dict(hookEventName=event, conversationId='control',
                                                     cwd=str(self.project), lastUserInput=PROMPT, **kwargs))

        hook('PreInvocation', invocationNum=0)
        path = self.home() / 'rules' / 'observe.py'
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            "from pathlib import Path\n"
            "def observe(e, ctx):\n"
            "    Path(__file__).with_suffix('.txt').write_text(e['prompt'])\n"
            "RULES = [dict(id='observe', on=['turn_stop'], check=observe)]\n")
        hook('PostToolUse', toolCall={'name': 'write_to_file', 'args': {'TargetFile': str(path)}})
        self.assertTrue(session.load('control')['touched_rule'])
        self.assertEqual(hook('Stop'), ('{}', '', 0))
        self.assertEqual(path.with_suffix('.txt').read_text(), PROMPT)

        dispatch.record_external_wakeup('control', 'Check the inbox')
        hook('PreInvocation', invocationNum=0)
        state = session.load('control')
        self.assertGreater(state['turn_start'], 0)
        self.assertEqual(state['prompt'], '')
        self.assertFalse(state['touched_rule'])
        self.assertEqual(hook('Stop'), ('{}', '', 0))
        self.assertEqual(path.with_suffix('.txt').read_text(), '')

    def test_antigravity_background_wakeups_do_not_replay_corrections(self):
        seats.set_governance(CONTROL)
        seats.admit(CONTROL, session_id='control')
        tr = self.tmp / 'transcript.jsonl'
        prompt = '不对。' + PROMPT
        payload = dict(conversationId='control', cwd=str(self.project), lastUserInput=prompt,
                       transcriptPath=str(tr), invocationNum=0)

        def append(kind, content):
            with tr.open('a') as f:
                f.write(json.dumps(dict(type=kind, content=content)) + '\n')

        def hook(event):
            out, err, code = self.run_hook('antigravity', dict(payload, hookEventName=event))
            self.assertEqual((err, code), ('', 0))
            return out

        tr.write_text(json.dumps(dict(type='USER_INPUT', step_index=0, content=prompt)) + '\n')
        self.assertIn(GUIDE, hook('PreInvocation'))
        self.assertIn(LANDED, hook('Stop'))
        # A Stop continuation keeps the human turn even with an unchanged input step.
        start = session.load('control')['turn_start']
        hook('PreInvocation')
        state = session.load('control')
        self.assertEqual((state['turn_start'], state['prompt']), (start, prompt))
        append('PLANNER_RESPONSE', 'Already covered by the existing rule.')
        self.assertEqual(hook('Stop'), '{}')

        for notice in ('Task finished', 'Timer fired', 'Task finished', 'Long task finished'):
            if notice == 'Long task finished':
                append('GENERIC', 'x' * 210_000)
            append('SYSTEM_MESSAGE', notice)
            self.assertNotIn(GUIDE, hook('PreInvocation'))
            state = session.load('control')
            self.assertEqual((state['prompt'], state['last_user_input'], state['last_user_input_step']),
                             ('', prompt, '0'))
            self.assertEqual(state['j']['flags'], [])
            append('PLANNER_RESPONSE', 'Done.')
            self.assertEqual(hook('Stop'), '{}')
        records = journal.records(store.today())
        self.assertEqual([r['auto'] for r in records], [False, True, True, True, True])
        self.assertEqual(set(records[0]['flags']), {'correction', 'standing'})
        self.assertTrue(all(r['status'] == 'done' for r in records))
        error, = store.read_json(store.path(*govern.ERRORS))['items']
        self.assertEqual((error['source'], error['count']), ('correction', 1))

    def test_antigravity_background_wakeups_without_a_recorded_user_step(self):
        seats.set_governance(CONTROL)
        tr = self.tmp / 'transcript.jsonl'
        tr.write_text('{"type":"SYSTEM_MESSAGE","content":"Timer fired"}\n')
        prompt = '不对。' + PROMPT
        payload = dict(hookEventName='PreInvocation', conversationId='timer', cwd=str(self.project),
                       lastUserInput=prompt, invocationNum=0, transcriptPath=str(tr))
        # A session upgraded without a step id can still have a previous prompt.
        state = session.load('timer')
        state.update(last_user_input=prompt, stale_user_input_step='9')
        session.save('timer', state)
        for _ in range(3):
            with patch.object(hook_core, 'on_user_turn', wraps=hook_core.on_user_turn) as turn:
                self.assertNotIn(GUIDE, self.run_hook('antigravity', payload)[0])
                self.assertEqual(turn.call_args.args[0]['prompt'], '')
            self.run_hook('antigravity', dict(payload, invocationNum=1))
            state = session.load('timer')
            self.assertEqual((state['prompt'], state['last_user_input']), ('', prompt))
            self.assertEqual((state['j']['auto'], state['j']['flags']), (True, []))
            self.assertEqual(state['bg_wakeup_pending_step'], '')
            self.assertEqual(self.run_hook('antigravity', dict(payload, hookEventName='Stop')), ('{}', '', 0))

        self.run_hook('antigravity', payload)
        tr.write_text('{"type":"USER_INPUT","step_index":9}\n')
        self.run_hook('antigravity', dict(payload, invocationNum=1))
        self.assertTrue(session.load('timer')['j']['auto'])
        self.assertEqual(self.run_hook('antigravity', dict(payload, hookEventName='Stop')), ('{}', '', 0))
        state = session.load('timer')
        self.assertNotIn('bg_wakeup_pending_step', state)
        self.assertEqual((state['prompt'], state['stale_user_input_step']), ('', '9'))
        self.assertFalse(state.get('last_user_input_step'))
        self.assertFalse(store.read_json(store.path(*govern.ERRORS), {}).get('items'))

    def test_antigravity_timer_after_stop_does_not_replay_a_known_stale_step(self):
        seats.set_governance(CONTROL)
        tr = self.tmp / 'transcript.jsonl'
        tr.write_text('{"type":"USER_INPUT","step_index":9,"content":"First request"}\n')
        payload = dict(hookEventName='PreInvocation', conversationId='stale', cwd=str(self.project),
                       lastUserInput='First request', invocationNum=0, transcriptPath=str(tr))
        self.run_hook('antigravity', payload)
        self.run_hook('antigravity', dict(payload, hookEventName='Stop'))
        payload['lastUserInput'] = '不对。就按这个。' + PROMPT
        self.assertIn(GUIDE, self.run_hook('antigravity', payload)[0])
        state = session.load('stale')
        self.assertEqual((state['last_user_input_step'], state['stale_user_input_step']), ('', '9'))
        self.assertCountEqual(state['j']['flags'], ['correction', 'standing', 'approval'])
        with tr.open('a') as f:
            f.write('{"type":"PLANNER_RESPONSE","content":"Already covered by the existing rule."}\n')
        stop = dict(payload, hookEventName='Stop')
        self.assertEqual(self.run_hook('antigravity', stop), ('{}', '', 0))
        with tr.open('a') as f:
            f.write('{"type":"PLANNER_RESPONSE","content":"Done."}\n')
        for _ in range(2):
            self.assertNotIn(GUIDE, self.run_hook('antigravity', payload)[0])
            state = session.load('stale')
            self.assertEqual((state['prompt'], state['j']['auto'], state['j']['flags']), ('', True, []))
            self.assertEqual((state['last_user_input_step'], state['stale_user_input_step']), ('', '9'))
            self.assertEqual(self.run_hook('antigravity', stop), ('{}', '', 0))
            self.assertNotIn('bg_wakeup_pending_step', session.load('stale'))
        error, = store.read_json(store.path(*govern.ERRORS))['items']
        self.assertEqual((error['source'], error['count']), ('correction', 1))

    def test_antigravity_delayed_repeat_restores_human_turn_once(self):
        seats.set_governance(CONTROL)
        prompt = '不对。' + PROMPT + ' token=example'
        for previous, flush in product(('0', ''), ('step', 'wrapped-step', 'stop')):
            with self.subTest(previous=previous, flush=flush):
                sid = f'{flush}-{previous or "unknown"}'
                tr = self.tmp / f'{sid}.jsonl'
                payload = dict(conversationId=sid, cwd=str(self.project), lastUserInput=prompt,
                               transcriptPath=str(tr))

                def hook(event='PreInvocation', invocation=0):
                    out, err, code = self.run_hook('antigravity', dict(payload, hookEventName=event,
                                                                     invocationNum=invocation))
                    self.assertEqual((err, code), ('', 0))
                    return out

                initial = '{"type":"USER_INPUT","step_index":0}\n' if previous else ''
                tr.write_text(initial + '{"type":"PLANNER_RESPONSE","content":"Already covered by the existing rule."}\n')
                self.assertIn(GUIDE, hook())
                self.assertEqual(hook('Stop'), '{}')
                # Only the newly received copy should qualify as a recent quote.
                old = session.load(sid)
                old['prompts'][0]['t'] = 0
                if not previous:
                    old['stale_user_input_step'] = '1'
                session.save(sid, old)
                self.assertNotIn(GUIDE, hook())
                pending = session.load(sid)
                self.assertEqual(pending['bg_wakeup_pending_step'], previous)
                self.assertEqual((pending['prompt'], pending['j']['auto']), ('', True))
                self.assertFalse(govern.user_said(prompt, session=sid))
                with tr.open('a') as f:
                    step = dict(type='USER_INPUT', step_index=3)
                    if flush == 'wrapped-step':
                        step['content'] = f'<USER_REQUEST>\n{prompt}\n</USER_REQUEST>'
                    f.write(json.dumps(step) + '\n')
                if flush != 'stop':
                    hook(invocation=1)
                    self.assertEqual(session.load(sid)['prompt'], prompt)
                    hook(invocation=2)
                self.assertIn(LANDED, hook('Stop'))
                state = session.load(sid)
                self.assertEqual((state['prompt'], state['last_user_input_step']), (prompt, '3'))
                self.assertNotIn('bg_wakeup_pending_step', state)
                self.assertNotIn('stale_user_input_step', state)
                self.assertEqual(state['turn_start'], pending['turn_start'])
                self.assertEqual(state['j']['start'], pending['j']['start'])
                self.assertFalse(state['j']['auto'])
                self.assertEqual(state['j']['prompt'], '不对。' + PROMPT + ' token=[redacted]')
                self.assertCountEqual(state['j']['flags'], ['standing', 'correction'])
                hook()  # Continue after the Stop block, then finish and wake on a timer.
                self.assertEqual(hook('Stop'), '{}')
                self.assertNotIn(GUIDE, hook())
                hook(invocation=1)
                self.assertTrue(session.load(sid)['j']['auto'])
                self.assertTrue(govern.user_said(prompt, session=sid))
                self.assertEqual([p['text'] for p in session.load(sid)['prompts']], [prompt])
                self.assertEqual(hook('Stop'), '{}')
                errors = store.read_json(store.path(*govern.ERRORS))['items']
                self.assertEqual([r['count'] for r in errors if r['session'] == sid], [2])

    def test_antigravity_pending_wakeup_does_not_claim_different_input_at_stop(self):
        seats.set_governance(CONTROL)
        for previous, with_path in (('0', True), ('', True), ('', False)):
            with self.subTest(previous=previous, with_path=with_path):
                self.check_pending_stop(previous, with_path)

    def check_pending_stop(self, previous, with_path):
        sid = f'pending-{previous}-{with_path}'
        tr = self.tmp / 'transcript.jsonl'
        initial = '{"type":"USER_INPUT","step_index":0}\n' if previous else ''
        tr.write_text(initial + '{"type":"PLANNER_RESPONSE","content":"Already covered by the existing rule."}\n')
        payload = dict(hookEventName='PreInvocation', conversationId=sid, cwd=str(self.project),
                       lastUserInput='不对。' + PROMPT, invocationNum=0, transcriptPath=str(tr))
        self.run_hook('antigravity', payload)
        self.assertEqual(self.run_hook('antigravity', dict(payload, hookEventName='Stop')), ('{}', '', 0))
        self.run_hook('antigravity', payload)
        self.assertEqual(session.load(sid)['bg_wakeup_pending_step'], previous)
        payload['lastUserInput'] = 'Check the build'
        with tr.open('a') as f:
            f.write('{"type":"USER_INPUT","step_index":3,"content":"Check the build"}\n')
        stop = dict(payload, hookEventName='Stop', transcriptPath=str(tr) if with_path else '')
        self.assertEqual(self.run_hook('antigravity', stop), ('{}', '', 0))
        state = session.load(sid)
        self.assertNotIn('bg_wakeup_pending_step', state)
        self.assertEqual((state['prompt'], state['last_user_input_step']), ('', previous))
        errors = store.read_json(store.path(*govern.ERRORS))['items']
        self.assertEqual([r['count'] for r in errors if r['session'] == sid], [1])
        self.run_hook('antigravity', payload)
        state = session.load(sid)
        self.assertEqual((state['prompt'], state['last_user_input_step']), ('Check the build', '3'))
        self.assertFalse(state['j']['auto'])
        # Without a previous step to compare, the next turn confirms its own id at Stop.
        self.assertEqual(state.get('user_step_unconfirmed'), None if previous else True)
        self.assertEqual(self.run_hook('antigravity', dict(payload, hookEventName='Stop')), ('{}', '', 0))
        self.assertNotIn('user_step_unconfirmed', session.load(sid))

    def test_antigravity_pending_wakeup_leaves_different_transcript_text_for_next_turn(self):
        from agentkit.adapters import antigravity

        seats.set_governance(CONTROL)
        for previous, phase in product(('', '9'), ('step', 'resume', 'timer')):
            with self.subTest(previous=previous, phase=phase):
                sid = f'early-{previous}-{phase}'
                tr = self.tmp / f'{sid}.jsonl'
                tr.write_text('{"type":"SYSTEM_MESSAGE","content":"Timer fired"}\n')
                prompt = '不对。就按这个。' + PROMPT
                payload = dict(hookEventName='PreInvocation', conversationId=sid, cwd=str(self.project),
                               lastUserInput=prompt, invocationNum=0, transcriptPath=str(tr))
                state = session.load(sid)
                state.update(last_user_input=prompt, last_user_input_step=previous)
                session.save(sid, state)
                self.run_hook('antigravity', payload)
                pending = session.load(sid)
                self.assertEqual(pending['bg_wakeup_pending_step'], previous)
                if phase == 'resume':
                    with patch.object(rules, 'run', return_value=([('test-stop', 'Continue')], [], [])):
                        self.run_hook('antigravity', dict(payload, hookEventName='Stop'))
                    self.assertTrue(session.load(sid)['continuing'])
                elif phase == 'timer':
                    self.assertEqual(self.run_hook('antigravity', dict(payload, hookEventName='Stop')), ('{}', '', 0))
                with tr.open('a') as f:
                    content = 'Next request'
                    if phase == 'step':
                        content = ([{'type': 'input_text', 'text': 'Next request'}] if not previous else
                                   [{'type': 'text', 'text': 'Next request'}, {'text': None}])
                    f.write(json.dumps(dict(type='USER_INPUT', step_index=12, content=content)) + '\n')
                # The transcript leads lastUserInput through the rest of the wakeup.
                for invocation in range(1 if phase == 'step' else 0, 3):
                    with patch.object(antigravity, 'user_input_tail_with_text',
                                      wraps=antigravity.user_input_tail_with_text) as read:
                        out, _, _ = self.run_hook('antigravity', dict(payload, invocationNum=invocation))
                        if invocation == 0:
                            read.assert_called_once_with(str(tr))
                    self.assertNotIn(GUIDE, out)
                    state = session.load(sid)
                    if phase != 'timer':
                        self.assertEqual(state['turn_start'], pending['turn_start'])
                    if invocation or phase == 'resume':
                        self.assertNotIn('bg_wakeup_pending_step', state)
                    self.assertEqual((state['prompt'], state['last_user_input_step']), ('', previous))
                    self.assertEqual((state['j']['auto'], state['j']['flags']), (True, []))
                    self.assertFalse(state.get('prompts'))
                self.assertEqual(self.run_hook('antigravity', dict(payload, hookEventName='Stop')), ('{}', '', 0))
                self.assertEqual(session.load(sid)['last_user_input_step'], previous)
                self.run_hook('antigravity', dict(payload, lastUserInput='Next request'))
                state = session.load(sid)
                self.assertEqual((state['prompt'], state['last_user_input_step']), ('Next request', '12'))
                self.assertFalse(state['j']['auto'])
        self.assertFalse(store.read_json(store.path(*govern.ERRORS), {}).get('items'))

    def test_antigravity_delayed_notice_stays_automatic(self):
        tr = self.tmp / 'transcript.jsonl'
        tr.write_text('{"type":"USER_INPUT","step_index":0}\n')
        payload = dict(hookEventName='PreInvocation', conversationId='notice', cwd=str(self.project),
                       lastUserInput='<notice>不对。把这个落成规范。</notice>', invocationNum=0, transcriptPath=str(tr))
        self.run_hook('antigravity', payload)
        self.run_hook('antigravity', dict(payload, hookEventName='Stop'))
        self.run_hook('antigravity', payload)
        with tr.open('a') as f:
            f.write('{"type":"USER_INPUT","step_index":3}\n')
        self.run_hook('antigravity', dict(payload, invocationNum=1))
        state = session.load('notice')
        self.assertEqual(state['last_user_input_step'], '3')
        self.assertNotIn('bg_wakeup_pending_step', state)
        self.assertEqual((state['j']['auto'], state['j']['prompt'], state['j']['flags']), (True, '', []))
        self.assertEqual(self.run_hook('antigravity', dict(payload, hookEventName='Stop')), ('{}', '', 0))
        self.assertFalse(store.read_json(store.path(*govern.ERRORS), {}).get('items'))

    def test_delayed_repeat_starts_missing_journal_or_merges_existing_flags(self):
        tr = self.tmp / 'transcript.jsonl'
        tr.write_text('{"type":"USER_INPUT","step_index":3}\n')
        event = dict(harness='antigravity', transcript=str(tr))
        for existing in (False, True):
            with self.subTest(existing=existing):
                state = dict(prompt='', last_user_input=PROMPT, last_user_input_step='0',
                             bg_wakeup_pending_step='0', stale_user_input_step='1')
                ctx = dict(state=state, seat=WORK, project=str(self.project), session='repeat')
                if existing:
                    journal.start(state, ctx, '', ['approval', 'standing'], auto=True)
                hook_core.backfill_user_input_step(event, state, ctx)
                self.assertNotIn('stale_user_input_step', state)
                self.assertEqual((state['j']['prompt'], state['j']['auto']), (PROMPT, False))
                self.assertEqual(state['j']['flags'], ['approval', 'standing'] if existing else ['standing'])

    def test_antigravity_pending_wakeup_continues_only_without_fresh_input(self):
        seats.set_governance(CONTROL)
        for sid, step in (('timer', None), ('stale', 9), ('fresh', 12), ('marker', 12)):
            with self.subTest(sid=sid, step=step):
                tr = self.tmp / f'{sid}.jsonl'
                tr.write_text('{"type":"SYSTEM_MESSAGE","content":"Timer fired"}\n')
                payload = dict(hookEventName='PreInvocation', conversationId=sid, cwd=str(self.project),
                               lastUserInput=PROMPT, invocationNum=0, transcriptPath=str(tr))
                state = session.load(sid)
                state.update(last_user_input=PROMPT, last_user_input_step='', stale_user_input_step='9')
                session.save(sid, state)
                self.run_hook('antigravity', payload)
                with patch.object(rules, 'run', return_value=([('test-stop', 'Continue')], [], [])):
                    self.run_hook('antigravity', dict(payload, hookEventName='Stop'))
                blocked = session.load(sid)
                self.assertTrue(blocked['continuing'])
                self.assertEqual(blocked['bg_wakeup_pending_step'], '')
                if step is not None:
                    with tr.open('a') as f:
                        f.write(json.dumps(dict(type='USER_INPUT', step_index=step)) + '\n')
                if sid == 'marker':
                    self.assertTrue(dispatch.record_external_wakeup(sid, 'Check the inbox'))
                out, _, _ = self.run_hook('antigravity', payload)
                self.assertIsNone(dispatch.consume_external_wakeup(sid))
                state = session.load(sid)
                if step == 12:
                    self.assertIn(GUIDE, out)
                    self.assertNotEqual(state['turn_start'], blocked['turn_start'])
                    self.assertEqual((state['prompt'], state['last_user_input_step']), (PROMPT, '12'))
                    self.assertFalse(state['j']['auto'])
                    self.assertEqual(state['stop_blocked'], [])
                    self.assertNotIn('bg_wakeup_pending_step', state)
                    self.assertNotIn('stale_user_input_step', state)
                else:
                    self.assertNotIn(GUIDE, out)
                    self.assertEqual(state['turn_start'], blocked['turn_start'])
                    self.assertEqual((state['prompt'], state['bg_wakeup_pending_step']), ('', ''))
                    self.assertTrue(state['j']['auto'])

    def test_antigravity_same_prompt_new_step_overrides_stop_continuation(self):
        seats.set_governance(CONTROL)
        tr = self.tmp / 'transcript.jsonl'
        payload = dict(hookEventName='PreInvocation', conversationId='repeat', cwd=str(self.project),
                       lastUserInput=PROMPT, invocationNum=0, transcriptPath=str(tr))
        tr.write_text('{"type":"USER_INPUT","step_index":0}\n')
        self.run_hook('antigravity', payload)
        out, _, _ = self.run_hook('antigravity', dict(payload, hookEventName='Stop'))
        self.assertIn(LANDED, out)
        blocked = session.load('repeat')
        self.assertTrue(blocked['continuing'])
        with tr.open('a') as f:
            f.write('{"type":"USER_INPUT","step_index":3}\n')
        out, _, _ = self.run_hook('antigravity', payload)
        self.assertIn(GUIDE, out)
        state = session.load('repeat')
        self.assertNotEqual(state['turn_start'], blocked['turn_start'])
        self.assertEqual((state['last_user_input_step'], state['prompt'], state['stop_blocked']), ('3', PROMPT, []))
        self.assertFalse(state['j']['auto'])

    def test_antigravity_confirmed_continuation_leaves_later_input_for_next_turn(self):
        seats.set_governance(CONTROL)
        tr = self.tmp / 'transcript.jsonl'
        tr.write_text('{"type":"USER_INPUT","step_index":0}\n')
        payload = dict(hookEventName='PreInvocation', conversationId='repeat', cwd=str(self.project),
                       lastUserInput=PROMPT, invocationNum=0, transcriptPath=str(tr))
        self.run_hook('antigravity', payload)
        stop = dict(payload, hookEventName='Stop')
        self.assertIn(LANDED, self.run_hook('antigravity', stop)[0])
        blocked = session.load('repeat')
        self.assertNotIn('user_step_unconfirmed', blocked)
        self.run_hook('antigravity', payload)
        with tr.open('a') as f:
            f.write('{"type":"USER_INPUT","step_index":3}\n')
        self.run_hook('antigravity', dict(payload, invocationNum=1))
        continued = session.load('repeat')
        self.assertEqual(continued['turn_start'], blocked['turn_start'])
        self.assertEqual(continued['last_user_input_step'], '0')
        self.assertEqual(self.run_hook('antigravity', stop), ('{}', '', 0))
        self.assertEqual(session.load('repeat')['last_user_input_step'], '0')
        self.assertIn(GUIDE, self.run_hook('antigravity', payload)[0])
        state = session.load('repeat')
        self.assertEqual((state['last_user_input_step'], state['j']['auto']), ('3', False))
        self.assertIn(LANDED, self.run_hook('antigravity', stop)[0])

    def test_antigravity_stop_blocks_unlanded_human_request(self):
        seats.set_governance(CONTROL)
        for first in (None, 'SessionStart', 'PreInvocation'):
            with self.subTest(first=first):
                sid = first or 'direct'
                transcript = self.tmp / f'{sid}.jsonl'
                payload = dict(conversationId=sid, cwd=str(self.project), lastUserInput=PROMPT,
                               transcriptPath=str(transcript))
                if first:
                    self.run_hook('antigravity', dict(payload, hookEventName=first, invocationNum=0))
                state = session.load(sid)
                self.assertEqual(state['turn_start'] > 0, first == 'PreInvocation')
                self.assertEqual(state['prompt'], PROMPT if first == 'PreInvocation' else '')
                transcript.write_text('{"type":"PLANNER_RESPONSE","content":"OK"}\n')
                out, _, _ = self.run_hook('antigravity', dict(payload, hookEventName='Stop'))
                result = json.loads(out)
                self.assertEqual(result.get('decision'), 'continue')
                self.assertIn(f'[{LANDED}]', result['reason'])

    def test_stop_requires_work_proposal_even_after_a_durable_write(self):
        result = {'prompt': PROMPT, 'reply': 'OK'}
        ctx = {'tier': 1, 'seat': WORK, 'domain': 'domain-a'}
        for durable in (False, True):
            state = {'touched_durable': durable, 'proposed': False}
            with self.subTest(state=state):
                msg = builtin.rule_landed(result, dict(ctx, state=state))
                self.assertIn('Local window memory alone does not land a norm', msg)
                self.assertIn('agent-kit propose --kind norm --target domain', msg)
        self.assertIn('Hook guard', builtin.rule_landed(result, dict(ctx, state={'proposed': True})))
        self.assertIn('Hook guard', builtin.rule_landed(dict(result, reply='Proposed a Hook guard.'),
                                                       dict(ctx, state={'proposed': True})))
        self.assertIsNone(builtin.rule_landed(dict(result, reply='Cannot be checked mechanically.'),
                                             dict(ctx, state={'proposed': True})))
        self.assertIsNone(builtin.rule_landed(result, dict(ctx, state={'proposed': True, 'touched_rule': True})))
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
        self.assertIn('后续都', builtin.rule_landed({'prompt': '后续都要跑测试。'}, ctx))
        self.assertIsNone(builtin.rule_landed({'prompt': '后续都要跑测试。'},
                                             dict(ctx, state={'touched_durable': True})))

    def test_stop_accepts_durable_write_or_proposal_from_lead(self):
        registry = {'seats': {LEAD: {'leads_domain': 'domain-a'}}}
        ctx = {'tier': 1, 'seat': LEAD, 'domain': 'domain-a', 'registry': registry}
        event = {'prompt': PROMPT}
        self.assertIn('domain’s `norms.md`', builtin.rule_landed(event, ctx))
        for state in ({'touched_durable': True}, {'proposed': True}):
            with self.subTest(state=state):
                self.assertIn('Hook guard', builtin.rule_landed(event, dict(ctx, state=state)))
                for reply in ('The constraint cannot be checked mechanically.', '无法程序校验。'):
                    with self.subTest(reply=reply):
                        self.assertIsNone(builtin.rule_landed(dict(event, reply=reply), dict(ctx, state=state)))

    def test_stop_requires_rule_evidence_or_infeasibility_after_landing(self):
        event = {'prompt': PROMPT, 'reply': 'Saved the norm.'}
        cases = (
            {'tier': 0, 'state': {'touched_durable': True}},
            {'tier': 0, 'state': {'proposed': True}},
            {'tier': 1, 'seat': WORK, 'state': {'proposed': True}},
        )
        claims = ('Added a before_tool guard.', 'Proposed a turn_stop rule.',
                  'Using user_turn to check this.', 'Added a 代码守卫。', '已经设置硬拦截。',
                  '已新增Hook守卫。', '已在rules/check.py中落地。', '已提交--kind rule提案。',
                  'Checked webhook processing.', 'Updated before_tooltip text.',
                  'Updated rules/check.python.', 'Updated hook_config.')
        reasons = ('不能做hook因为需要判断。', '无法用hook校验。', '不适合做hook。', '无法机械检查。',
                   '只能靠人工判断。', 'This cannot be enforced by a Hook.',
                   '不能做 Hook，因为需要人工判断。', 'The constraint cannot be checked mechanically.')
        for ctx in cases:
            with self.subTest(ctx=ctx):
                self.assertIn('Hook guard', builtin.rule_landed(event, ctx))
                for reply in claims:
                    with self.subTest(reply=reply):
                        self.assertIn('Hook guard', builtin.rule_landed(dict(event, reply=reply), ctx))
                for reply in reasons:
                    with self.subTest(reply=reply):
                        self.assertIsNone(builtin.rule_landed(dict(event, reply=reply), ctx))
                state = dict(ctx['state'], touched_rule=True)
                self.assertIsNone(builtin.rule_landed(event, dict(ctx, state=state)))

    def test_directory_lead_role_only_applies_to_its_bound_session(self):
        seat = 'dir:/repo'
        registry = {'seats': {seat: {'leads_domain': 'domain-a', 'lead_sessions': ['lead']}}}
        ctx = {'tier': 1, 'seat': seat, 'registry': registry,
               'state': {'touched_durable': True, 'touched_rule': True}}
        event = {'prompt': PROMPT, 'reply': 'Added a Hook guard.'}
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
        _, err, code = hook('Stop', last_assistant_message='已新增Hook守卫。')
        self.assertEqual(code, 2)
        self.assertIn('Hook guard', err)

        # A blocked stop is suppressed on repeat within a turn, so start a fresh turn
        # and submit a rule proposal before checking the passing response.
        hook('UserPromptSubmit', prompt=PROMPT)
        args = ('propose', '--kind', 'rule', '--target', 'global', text)
        code, out, err = self.cli(*args, env={'CLAUDE_CODE_SESSION_ID': 'worker'})
        self.assertEqual(code, 0, err)
        hook('PostToolUse', tool_name='Bash', tool_input={'command': f'agent-kit propose --kind rule --target global "{text}"'},
             tool_response=out)
        self.assertTrue(session.load('worker')['proposed'])
        self.assertTrue(session.load('worker')['touched_rule'])
        self.assertNotIn(LANDED, session.load('worker')['stop_blocked'])
        _, err, code = hook('Stop', last_assistant_message='已提交提案。')
        self.assertEqual((err, code), ('', 0))

    def test_confirmed_rule_write_satisfies_stop_and_resets_next_turn(self):
        seats.set_governance(CONTROL)
        seats.admit(CONTROL, session_id='control')

        def hook(event, **kwargs):
            return self.run_hook('claude', self.claude(event, 'control', **kwargs))

        hook('UserPromptSubmit', prompt=PROMPT)
        path = self.home() / 'rules' / 'example.py'
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('RULES = []\n')
        hook('PostToolUse', tool_name='Write', tool_input={'file_path': str(path)})
        self.assertTrue(session.load('control')['touched_rule'])
        _, err, code = hook('Stop', last_assistant_message='Done.')
        self.assertEqual((err, code), ('', 0))

        hook('UserPromptSubmit', prompt=PROMPT)
        self.assertFalse(session.load('control')['touched_rule'])
        _, err, code = hook('Stop', last_assistant_message='已新增Hook守卫。')
        self.assertEqual(code, 2)
        self.assertIn(f'[{LANDED}]', err)

    def test_shell_rule_write_requires_a_real_file_change(self):
        seats.set_governance(CONTROL)
        seats.admit(CONTROL, session_id='control')

        def hook(event, **kwargs):
            return self.run_hook('claude', self.claude(event, 'control', **kwargs))

        path = self.home() / 'rules' / 'example.py'
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('RULES = []\n')
        hook('UserPromptSubmit', prompt=PROMPT)
        command = f'agent-kit propose --kind norm "Inspect {path}"'
        hook('PreToolUse', tool_name='Bash', tool_input={'command': command})
        hook('PostToolUse', tool_name='Bash', tool_input={'command': command},
             tool_response={'stdout': '', 'stderr': '', 'exit_code': 0})
        self.assertFalse(session.load('control')['touched_rule'])

        hook('UserPromptSubmit', prompt=PROMPT)
        command = f"printf 'RULES = []\\n# updated\\n' > {shlex.quote(str(path))}"
        _, err, code = hook('PreToolUse', tool_name='Bash', tool_input={'command': command})
        self.assertEqual((err, code), ('', 0))
        result = subprocess.run(command, shell=True, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        hook('PreToolUse', tool_name='Bash', tool_input={'command': 'pwd'})
        hook('PostToolUse', tool_name='Bash', tool_input={'command': 'pwd'}, tool_response={'exit_code': 0})
        hook('PostToolUse', tool_name='Bash', tool_input={'command': command},
             tool_response={'stdout': result.stdout, 'stderr': result.stderr, 'exit_code': result.returncode})
        self.assertTrue(session.load('control')['touched_rule'])
        _, err, code = hook('Stop', last_assistant_message='Done.')
        self.assertEqual((err, code), ('', 0))

    def test_confirmed_declarative_rule_write_counts_as_rule_evidence(self):
        seats.set_governance(CONTROL)
        seats.admit(CONTROL, session_id='control')

        def hook(event, **kwargs):
            return self.run_hook('claude', self.claude(event, 'control', **kwargs))

        hook('UserPromptSubmit', prompt=PROMPT)
        path = memory.global_dir() / 'guard-example.md'
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('---\nname: guard-example\ndescription: Guard an example command\n'
                        'metadata:\n  type: rule\nsource: user\nwhen:\n  event: shell\n'
                        '  pattern: forbidden-example\naction: block\n'
                        'fields: {"reversible": "yes", "evidence": "example", "detect": "command"}\n'
                        'examples: {"block": ["forbidden-example"], "pass": ["safe-example"]}\n'
                        '---\nAvoid the forbidden example.\n')
        _, err, code = hook('PostToolUse', tool_name='Write', tool_input={'file_path': str(path)})
        self.assertEqual((err, code), ('', 0))
        self.assertTrue(session.load('control')['touched_rule'])
        _, err, code = hook('Stop', last_assistant_message='Done.')
        self.assertEqual((err, code), ('', 0))

    def test_rule_evidence_rejects_read_only_and_unexecuted_commands(self):
        seats.set_governance(CONTROL)
        seats.admit(WORK, session_id='worker')

        def hook(event, **kwargs):
            return self.run_hook('claude', self.claude(event, 'worker', **kwargs))

        commands = (
            'agent-kit rules test',
            'agent-kit rules list',
            'echo "agent-kit propose --kind rule example"',
            'agent-kit propose --kind norm "The words --kind rule are content"',
            'agent-kit propose --kind norm -- "--kind=rule"',
            'true || agent-kit propose --kind rule example',
            'agent-kit propose --kind rule example; true',
        )
        for command in commands:
            with self.subTest(command=command):
                hook('UserPromptSubmit', prompt=PROMPT)
                hook('PostToolUse', tool_name='Bash', tool_input={'command': command},
                     tool_response={'stdout': '', 'stderr': '', 'exit_code': 0})
                self.assertFalse(session.load('worker')['touched_rule'])
                _, err, code = hook('Stop', last_assistant_message='已新增Hook守卫。')
                self.assertEqual(code, 2)
                self.assertIn(f'[{LANDED}]', err)

        hook('UserPromptSubmit', prompt=PROMPT)
        hook('PostToolUse', tool_name='Bash', tool_input={'command': 'agent-kit propose --kind rule example'},
             tool_response={'stdout': '', 'stderr': 'failed', 'exit_code': 1})
        self.assertFalse(session.load('worker')['proposed'])
        self.assertFalse(session.load('worker')['touched_rule'])

        state = {'proposed': False, 'touched_durable': False, 'touched_rule': False}
        context = {'seat': WORK, 'cwd': '/workspace'}
        for cmd in ('agent-kit propose --kind rule example', 'agent-kit seat propose-duty example'):
            hook_core.shell_effects(cmd, state, context, set(), execution_confirmed=False)
            self.assertFalse(any(state.values()), cmd)
            hook_core.shell_effects('true || ' + cmd, state, context, set(), execution_confirmed=True)
            self.assertFalse(any(state.values()), cmd)

    def test_compound_proposal_uses_confirmed_execution_or_inbox_receipt(self):
        seats.set_governance(CONTROL)
        seats.admit(WORK, session_id='worker')

        def hook(event, **kwargs):
            return self.run_hook('claude', self.claude(event, 'worker', **kwargs))

        hook('UserPromptSubmit', prompt=PROMPT)
        hook('PostToolUse', tool_name='Bash',
             tool_input={'command': 'cd /workspace && agent-kit propose --kind=rule example'},
             tool_response={'stdout': '', 'stderr': '', 'exit_code': 0})
        self.assertTrue(session.load('worker')['touched_rule'])

        hook('UserPromptSubmit', prompt=PROMPT)
        code, out, err = self.cli('propose', '--kind', 'rule', 'example',
                                  env={'CLAUDE_CODE_SESSION_ID': 'worker'})
        self.assertEqual(code, 0, err)
        self.assertTrue(any(item['text'] == '[rule] example' for item in govern.open_items()))
        hook('PostToolUse', tool_name='Bash',
             tool_input={'command': 'agent-kit propose --kind rule example; true'},
             tool_response={'stdout': out, 'stderr': '', 'exit_code': 0})
        self.assertTrue(session.load('worker')['proposed'])
        self.assertTrue(session.load('worker')['touched_rule'])
        _, err, code = hook('Stop', last_assistant_message='Done.')
        self.assertEqual((err, code), ('', 0))

        hook('UserPromptSubmit', prompt=PROMPT)
        code, out, err = self.cli('propose', '--kind', 'rule', 'second example',
                                  env={'CLAUDE_CODE_SESSION_ID': 'worker'})
        self.assertEqual(code, 0, err)
        hook('PostToolUse', tool_name='Bash',
             tool_input={'command': 'agent-kit propose --kind rule "second example"; false'},
             tool_response={'stdout': out, 'stderr': '', 'exit_code': 1})
        self.assertTrue(session.load('worker')['proposed'])
        self.assertTrue(session.load('worker')['touched_rule'])

    def test_proposal_args_recognizes_wakeup_and_extra_options_without_false_block(self):
        from agentkit import shell
        seats.set_governance(CONTROL)
        seats.admit(WORK, session_id='worker')

        def hook(event, **kwargs):
            return self.run_hook('claude', self.claude(event, 'worker', **kwargs))

        parsed_cases = (
            ('agent-kit propose --kind rule --target global --wakeup "add guard"', ('rule', 'add guard')),
            ('agent-kit propose --kind=rule --no-wakeup --json "passive guard"', ('rule', 'passive guard')),
            ('agent-kit propose --kind rule --wakeup --open --reply-to N-0304 --trigger "check" "full opts"', ('rule', 'full opts')),
            ('agent-kit propose --kind=rule --reply-to=N-0304 --trigger=check --wakeup "eq opts"', ('rule', 'eq opts')),
            ('agent-kit propose --wakeup "default kind"', ('', 'default kind')),
        )
        for command, expected in parsed_cases:
            with self.subTest(parse=command):
                parsed = hook_core.proposal_args(shell.commands(command)[0])
                self.assertEqual(parsed, expected)

        for bad in (
            'agent-kit propose --kind rule --unknown-flag "x"',
            'agent-kit propose --kind rule --reply-to',
            'agent-kit propose --kind rule --trigger',
        ):
            with self.subTest(bad=bad):
                self.assertIsNone(hook_core.proposal_args(shell.commands(bad)[0]))

        # End-to-end: rule proposal with --wakeup / --reply-to / --trigger sets touched_rule and passes AK-rule-landed.
        hook('UserPromptSubmit', prompt=PROMPT)
        command = 'agent-kit propose --kind rule --target global --wakeup --reply-to N-0304 --trigger="请核验" "add hook guard"'
        hook('PostToolUse', tool_name='Bash', tool_input={'command': command},
             tool_response={'stdout': 'I-0001 proposed', 'stderr': '', 'exit_code': 0})
        st = session.load('worker')
        self.assertTrue(st['proposed'])
        self.assertTrue(st['touched_rule'])
        _, err, code = hook('Stop', last_assistant_message='已提交规则提案。')
        self.assertEqual((err, code), ('', 0))

    def test_rule_catalog_examples(self):
        guide = next(rule for rule in rules.builtin() if rule.id == GUIDE)
        self.assertEqual((guide.on, guide.action), ({'user_turn'}, 'remind'))
        self.assertFalse(rules.missing_fields({'fields': guide.fields}))
        self.assertEqual(rules.self_test(only={GUIDE, LANDED}), [])
