"""Tests for CLI+tmux seat window creation, two-tier state-aware dispatch, and 3A org graph."""
import http.server
import io
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from helpers import Home, REPO

from agentkit import antigravity_api, builtin, cli, config, dispatch, govern, hook, org_tui, seats, session, store, tmux
from agentkit.i18n import t


class MockLSServer:
    """Loopback mock for Antigravity /product.v1.ConversationService/*."""

    def __init__(self, token='test-csrf-token'):
        self.token = token
        self.conversations = {}
        self.calls = []
        parent = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                pass

            def do_POST(self):
                length = int(self.headers.get('Content-Length') or 0)
                body = json.loads(self.rfile.read(length).decode('utf-8') or '{}') if length else {}
                if self.headers.get('x-antigravity-csrf-token') != parent.token:
                    self.send_response(403)
                    self.end_headers()
                    return
                parent.calls.append((self.path, body))
                if self.path == '/product.v1.ConversationService/GetConversation':
                    cid = body.get('conversationId', '')
                    conv = parent.conversations.get(cid)
                    if not conv:
                        self.send_response(404)
                        self.end_headers()
                        return
                    payload = json.dumps(conv).encode('utf-8')
                elif self.path == '/product.v1.ConversationService/ListConversations':
                    payload = json.dumps({'conversations': list(parent.conversations.values())}).encode('utf-8')
                else:
                    self.send_response(404)
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.end_headers()
                self.wfile.write(payload)

        self.server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.address = f'127.0.0.1:{self.server.server_address[1]}'
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def start(self):
        self.thread.start()
        return self

    def stop(self):
        self.server.shutdown()
        self.server.server_close()

    def set_conv(self, cid, *, title='', summary='', run_state='RUN_STATE_IDLE'):
        self.conversations[cid] = {
            'id': cid,
            'annotations': {'title': title},
            'state': {'summary': summary, 'runState': run_state, 'updateTime': '2026-12-08T12:00:00Z'},
        }


FAKE_TMUX_SCRIPT = r"""#!/usr/bin/env python3
import json
import os
import sys
from pathlib import Path

state_path = Path(os.environ['FAKE_TMUX_STATE'])
log_path = Path(os.environ['FAKE_TMUX_LOG'])

def load():
    if state_path.exists():
        return json.loads(state_path.read_text())
    return {'session': 'test-sess', 'next_win': 1, 'next_pane': 1, 'windows': [], 'options': {}}

def save(st):
    state_path.write_text(json.dumps(st, ensure_ascii=False, indent=1))

argv = sys.argv[1:]
with log_path.open('a') as fh:
    fh.write(json.dumps(argv, ensure_ascii=False) + '\n')

st = load()
if not argv:
    sys.exit(0)
cmd = argv[0]

def find_win(target):
    for w in st['windows']:
        if target in (w['window_id'], str(w['window_index']), w['window_name']):
            return w
    return None

if cmd == 'display-message':
    fmt = argv[-1]
    target = argv[argv.index('-t') + 1] if '-t' in argv else ''
    w = None
    if target:
        for cand in st['windows']:
            if target in (cand['pane_id'], cand['window_id'], str(cand['window_index']), cand['window_name']):
                w = cand
                break
    if w is None:
        w = st['windows'][0] if st['windows'] else {'window_id': '@0', 'window_index': 0, 'window_name': 'main', 'pane_id': '%0', 'opts': {}}
    if fmt == '#{session_name}':
        print(st['session'])
    elif fmt == '#{window_id}\t#{pane_pid}\t#{@agent_kit_session}':
        opts = w.get('opts', {})
        print(f"{w['window_id']}\t{w.get('pane_pid', '999999')}\t{opts.get('@agent_kit_session', '')}")
    else:
        print(f"{st['session']}\t{w['window_id']}\t{w['window_index']}\t{w['window_name']}\t{w['pane_id']}")
elif cmd == 'list-windows':
    for w in st['windows']:
        opts = w.get('opts', {})
        print('\t'.join([
            st['session'],
            str(w['window_index']),
            w['window_id'],
            w['window_name'],
            '1' if w.get('active') else '0',
            opts.get('@agent_kit_seat', ''),
            opts.get('@agent_kit_session', ''),
            opts.get('@agent_kit_status', ''),
        ]))
elif cmd == 'list-panes':
    for w in st['windows']:
        opts = w.get('opts', {})
        print('\t'.join([
            str(w['window_index']),
            w['window_id'],
            w['window_name'],
            w['pane_id'],
            str(w.get('pane_pid', '999999')),
            'zsh',
            w.get('cwd', '/tmp'),
            opts.get('@agent_kit_seat', ''),
            opts.get('@agent_kit_session', ''),
        ]))
elif cmd == 'new-window':
    name = 'win'
    cwd = '/tmp'
    focus = True
    i = 1
    while i < len(argv):
        if argv[i] == '-d':
            focus = False
            i += 1
        elif argv[i] == '-n' and i + 1 < len(argv):
            name = argv[i + 1]
            i += 2
        elif argv[i] == '-c' and i + 1 < len(argv):
            cwd = argv[i + 1]
            i += 2
        elif argv[i] in ('-F', '-t') and i + 1 < len(argv):
            i += 2
        else:
            i += 1
    wid = f"@{st['next_win']}"
    widx = st['next_win']
    pid = f"%{st['next_pane']}"
    st['next_win'] += 1
    st['next_pane'] += 1
    if focus:
        for w in st['windows']:
            w['active'] = False
    st['windows'].append({
        'window_id': wid,
        'window_index': widx,
        'window_name': name,
        'pane_id': pid,
        'cwd': cwd,
        'active': focus,
        'opts': {},
    })
    save(st)
    print(f'{wid}\t{widx}\t{pid}')
elif cmd == 'list-clients':
    for cl in (st.get('clients') or ()):
        print('\t'.join([
            str(cl.get('session', st['session'])),
            str(cl.get('window_id', '')),
            str(cl.get('activity', 0)),
        ]))
elif cmd == 'capture-pane':
    target = ''
    i = 1
    while i < len(argv):
        if argv[i] == '-t' and i + 1 < len(argv):
            target = argv[i + 1]
            i += 2
        else:
            i += 1
    text = (st.get('pane_text') or {}).get(target, '')
    if text:
        print(text)
elif cmd == 'set-window-option':
    target = ''
    rest = []
    i = 1
    while i < len(argv):
        if argv[i] == '-t' and i + 1 < len(argv):
            target = argv[i + 1]
            i += 2
        else:
            rest.append(argv[i])
            i += 1
    if target:
        w = find_win(target)
        if w is not None and len(rest) >= 2:
            w.setdefault('opts', {})[rest[0]] = rest[1]
            save(st)
elif cmd == 'select-window':
    target = argv[argv.index('-t') + 1] if '-t' in argv else ''
    for w in st['windows']:
        w['active'] = (w['window_id'] == target)
    save(st)
elif cmd == 'show-option':
    key = argv[-1]
    val = st.get('options', {}).get(key, '')
    if val:
        print(val)
elif cmd == 'set-option':
    key = argv[-2]
    val = argv[-1]
    st.setdefault('options', {})[key] = val
    save(st)
elif cmd in ('send-keys', 'bind-key', 'display-popup', 'split-window', 'kill-pane'):
    pass
sys.exit(0)
"""


class FakeTmuxMixin:
    def setup_fake_tmux(self):
        self.tmux_dir = Path(tempfile.mkdtemp(prefix='ak-fake-tmux-'))
        self.tmux_bin = self.tmux_dir / 'tmux'
        self.tmux_bin.write_text(FAKE_TMUX_SCRIPT)
        self.tmux_bin.chmod(0o755)
        self.tmux_state = self.tmux_dir / 'state.json'
        self.tmux_log = self.tmux_dir / 'log.jsonl'
        self.old_path = os.environ.get('PATH', '')
        os.environ['PATH'] = f'{self.tmux_dir}:{self.old_path}'
        os.environ['TMUX'] = '/tmp/fake-tmux,123,0'
        os.environ['TMUX_PANE'] = '%0'
        os.environ['FAKE_TMUX_STATE'] = str(self.tmux_state)
        os.environ['FAKE_TMUX_LOG'] = str(self.tmux_log)
        os.environ.pop('AGENT_KIT_NO_TMUX', None)
        os.environ['AGENT_KIT_DISABLE_AGENTAPI'] = '1'

    def teardown_fake_tmux(self):
        os.environ['PATH'] = self.old_path
        for k in ('TMUX', 'TMUX_PANE', 'FAKE_TMUX_STATE', 'FAKE_TMUX_LOG', 'AGENT_KIT_DISABLE_AGENTAPI', 'AGENT_KIT_AGENTAPI_CMD'):
            os.environ.pop(k, None)

    def tmux_calls(self):
        if not self.tmux_log.exists():
            return []
        return [json.loads(line) for line in self.tmux_log.read_text().splitlines() if line.strip()]

    def tmux_windows(self):
        if not self.tmux_state.exists():
            return []
        return json.loads(self.tmux_state.read_text()).get('windows', [])


class TestOnboardingAndGenericExamples(Home):
    def test_no_hardcoded_business_examples(self):
        forbidden = ('榜单主管', 'Ranklist Lead', 'Agent 主管', 'Agent Lead')
        files = [
            REPO / 'agentkit' / 'i18n.py',
            REPO / 'commands' / 'setup.md',
            REPO / 'skills' / 'agent-kit' / 'SKILL.md',
            REPO / 'README.md',
            REPO / 'README.zh-CN.md',
        ]
        for path in files:
            text = path.read_text(encoding='utf-8')
            for bad in forbidden:
                self.assertNotIn(bad, text, f'{bad} should be removed from {path}')

    def test_setup_prompts_mandate_question_tool_and_proactive_greeting(self):
        for lang, locale in (('zh', 'zh_CN.UTF-8'), ('en', 'en_US.UTF-8')):
            os.environ['LANG'] = locale
            config._cache.clear()
            hint = t('setup.hint')
            lvl3 = t('setup.level-3')
            if lang == 'zh':
                self.assertIn('打招呼', hint)
                self.assertIn('交互式选项工具', hint)
                self.assertIn('纯文字', hint)
                self.assertIn('等当前任务结束', hint)
                self.assertIn('前端主管', lvl3)
            else:
                self.assertIn('greeting', hint)
                self.assertIn('interactive question tool', hint)
                self.assertIn('when the current task is finished', hint.lower())
                self.assertIn('Frontend Lead', lvl3)


class TestConfirmationWakeups(Home):
    def setUp(self):
        super().setUp()
        self.gov = 'name:governance'
        seats.set_governance(self.gov)

    def test_created_flag_for_reused_and_expired_approvals(self):
        options = dict(dedupe='approval', fingerprint='first', return_created=True)
        iid, created = govern.add('unapproved', 'check', **options)
        self.assertIs(created, True)
        self.assertEqual(govern.add('unapproved', 'check', **options), (iid, False))
        self.assertEqual(govern.add('unapproved', 'check', dedupe='approval', fingerprint='first'), iid)
        self.assertEqual(govern.close(iid, govern.AUTO_EXPIRED, 'Expired approval list'), '')
        self.assertEqual(govern.add('unapproved', 'check', **options), (iid, False))
        options['fingerprint'] = 'second'
        new_id, created = govern.add('unapproved', 'check', **options)
        self.assertIs(created, True)
        self.assertNotEqual(iid, new_id)

    def test_upstream_debounce_cap_and_independent_batches(self):
        def queue(now, **kwargs):
            iid = govern.add('admit-review', 'review')
            return dispatch.enqueue_upstream_debounced(iid, now=now, start_watcher=False, **kwargs)

        queue(0)
        queue(1, source_seat='other')
        queue(2, reason='other')
        queue(4)
        last = queue(8)
        self.assertEqual(last['not_before'], 10)
        queued = dispatch.queued_for(self.gov)
        self.assertEqual([q['created_unix'] for q in queued], [0, 1, 2, 4, 8])
        self.assertEqual([q['not_before'] for q in queued], [10, 6, 7, 10, 10])
        self.assertEqual(queue(10)['not_before'], 15)
        self.assertEqual(dispatch.queue_items()[0]['not_before'], 10)

    def test_upstream_excludes_self_and_watches_only_live_targets(self):
        enqueue = dispatch.enqueue_upstream_debounced
        own = govern.add('admit-review', 'own', self.gov)
        other = govern.add('admit-review', 'other', reply_to='N-0001')
        with patch.object(dispatch, 'ensure_watcher') as watch:
            self.assertEqual(enqueue('missing')['action'], 'already-closed')
            self.assertEqual(enqueue(own)['action'], 'no-window')
            self.assertEqual(enqueue(other, source_seat=self.gov)['action'], 'no-window')
            self.assertEqual(dispatch.queue_items(), [])
            watch.assert_not_called()
            with patch.object(dispatch, 'has_multi_window_upstream', return_value=True):
                env = {}
                self.assertEqual(enqueue(other, env=env, now=10, guard_key='change')['action'], 'queued')
                watch.assert_called_once_with(env=env)
            self.assertEqual(dispatch.queue_items()[0]['chain_id'], 'N-0001')

    def test_desktop_global_ls_requires_configured_reachable_endpoint(self):
        sid = '11111111-1111-1111-1111-111111111111'
        seats.set_governance(f'dir:{self.project}', session_id=sid)
        iid = govern.add('admit-review', 'review')
        endpoint = dict(address='127.0.0.1:12345', token='test-token')
        env = dict(ANTIGRAVITY_LS_ADDRESS=endpoint['address'], ANTIGRAVITY_CSRF_TOKEN=endpoint['token'])
        with patch.object(antigravity_api, 'resolve_agentapi_cmd', return_value=['agentapi']), \
                patch.object(antigravity_api, '_address_reachable', return_value=True) as probe, \
                patch.object(dispatch, 'ensure_watcher') as watch:
            store.write_json(store.state(antigravity_api.LS_CACHE), {})
            dispatch.enqueue_upstream_debounced(iid, env={})
            self.assertFalse(dispatch.has_multi_window_upstream(iid, env=dict(env, ANTIGRAVITY_LS_VERSION='cli-1')))
            self.assertFalse(dispatch.has_multi_window_upstream(iid, env=dict(env, AGENT_KIT_NO_TMUX='1')))
            probe.assert_not_called()
            watch.assert_not_called()
            self.assertTrue(dispatch.has_multi_window_upstream(iid, env=env))
            store.write_json(store.state(antigravity_api.LS_CACHE), endpoint)
            probe.return_value = False
            self.assertFalse(dispatch.has_multi_window_upstream(iid, env={}))
            probe.return_value = True
            dispatch.enqueue_upstream_debounced(iid, env={})
            watch.assert_called_once_with(env={})

    def _drain_approval(self, now, **response):
        with patch.object(dispatch, '_seat_run_state_detail', return_value=('session', 'idle', False, False, {})), \
                patch.object(dispatch, '_can_use_agentapi', return_value=True), \
                patch.object(antigravity_api, 'send_agentapi_message', return_value=response):
            event, = dispatch.drain_queue(now=now, env={})
        return event['action']

    def test_daily_restarts_watcher_for_offline_queue_without_requeueing(self):
        from agentkit import daily
        iid = govern.add('unapproved', 'check')
        env = {}
        with patch.object(dispatch, 'has_multi_window_upstream', side_effect=[False, True]) as live, \
                patch.object(dispatch, 'ensure_watcher') as watch:
            first = daily._wake_inbox_item(iid, now=100, env=env)
            self.assertEqual(first['action'], 'queued')
            watch.assert_not_called()
            self.assertEqual(daily._wake_inbox_item(iid, now=120, env=env)['action'], 'deduped')
            live.assert_called_with(iid, source_seat='system', env=env)
            watch.assert_called_once_with(env=env)
        pending, = dispatch.queue_items()
        self.assertEqual((pending['id'], pending['not_before']), (first['queue_id'], 105))

    def test_daily_retries_historical_failed_wakeups(self):
        from agentkit import daily
        for action in ('ls-offline', 'no-window'):
            with self.subTest(action=action):
                iid = govern.add('unapproved', 'check')
                fp = daily._item_digest(daily._inbox_item_by_id(iid))
                daily._record_daily_wakeup('inbox', iid, dict(fp=fp, action=action), now=100)
                retry = daily._wake_inbox_item(iid, now=120, start_watcher=False)
                self.assertEqual(retry['action'], 'queued')
                self.assertEqual(daily._read_daily_wakeup()['inbox'][iid]['action'], 'queued')

    def test_daily_requeues_after_async_ls_failure(self):
        from agentkit import daily
        iid = govern.add('unapproved', 'check', fingerprint='first')
        first = daily._wake_inbox_item(iid, now=100, start_watcher=False)
        self.assertEqual(first['action'], 'queued')
        self.assertEqual(self._drain_approval(105, ok=False, reason='ls_offline'), 'ls-offline')
        retry = daily._wake_inbox_item(iid, now=140, start_watcher=False)
        self.assertEqual(retry['action'], 'queued')
        self.assertNotEqual(retry['queue_id'], first['queue_id'])
        self.assertEqual(self._drain_approval(145, ok=True), 'woken')
        self.assertEqual(daily._wake_inbox_item(iid, now=180, start_watcher=False)['action'], 'deduped')

    def test_daily_fingerprints_have_independent_hop_limits(self):
        from agentkit import daily
        for index, fp in enumerate('ABCDE'):
            iid = govern.add('unapproved', 'check', dedupe='approval', fingerprint=fp)
            start = 100 + index * 40
            self.assertEqual(daily._wake_inbox_item(iid, now=start, start_watcher=False)['action'], 'queued')
            self.assertEqual(self._drain_approval(start + 5, ok=True), 'woken')
        self.assertEqual(len(govern.open_items()), 1)

    def test_expired_debounce_restarts_on_fingerprint_change(self):
        from agentkit import daily
        iid = govern.add('unapproved', 'check', dedupe='approval', fingerprint='first')
        first = daily._wake_inbox_item(iid, now=100, start_watcher=False)
        self.assertEqual(govern.add('unapproved', 'check', dedupe='approval', fingerprint='second'), iid)
        next_wake = daily._wake_inbox_item(iid, now=120, start_watcher=False)
        self.assertEqual(next_wake['queue_id'], first['queue_id'])
        self.assertEqual(next_wake['not_before'], 125)
        pending, = dispatch.queue_items()
        self.assertEqual(pending['chain_id'], pending['guard_key'])

    def test_cooldown_does_not_join_new_debounce_batch(self):
        dispatch._record_wakeup(['previous'], source_seat='system:admit', target_seat=self.gov, now=105)
        old = govern.add('admit-review', 'old')
        dispatch.enqueue_upstream_debounced(old, now=126, start_watcher=False)
        self.assertEqual(dispatch.drain_queue(now=131), [])
        new = govern.add('admit-review', 'new')
        dispatch.enqueue_upstream_debounced(new, now=132, start_watcher=False)
        self.assertEqual([(q['reason'], q['not_before']) for q in dispatch.queue_items()],
                         [('cooldown', 135), ('admit_debounce', 137)])

    def test_drain_sees_wakeups_recorded_while_waiting_for_queue_lock(self):
        iid = govern.add('admit-review', 'review')
        dispatch.enqueue_upstream_debounced(iid, now=100, start_watcher=False)
        dispatch.enqueue('name:worker', '', 'todo', direction='self_todo', guard_key='todo')
        locked = store.locked

        def after_other_drain(path, *args, **kwargs):
            if path == store.state(dispatch.QUEUE_FILE):
                dispatch._record_wakeup([iid], now=104)
                dispatch._record_self_todo_wakeup('name:worker', 'todo', 'todo', now=104)
            return locked(path, *args, **kwargs)

        with patch.object(store, 'locked', side_effect=after_other_drain):
            events = dispatch.drain_queue(now=105, env={})
        self.assertEqual([e['action'] for e in events], ['already-woken', 'already-woken'])

    def test_daily_retry_and_fingerprint_change(self):
        from agentkit import daily
        iid = govern.add('unapproved', 'check', dedupe='approval', fingerprint='first')
        with patch.object(dispatch, 'resolve_upstream_seat', return_value=''):
            self.assertEqual(daily._wake_inbox_item(iid, now=100)['action'], 'no-window')
        self.assertFalse(store.state(daily.DAILY_WAKEUP_FILE).exists())
        first = daily._wake_inbox_item(iid, now=101, start_watcher=False)
        self.assertEqual((first['action'], first['not_before']), ('queued', 106))
        self.assertEqual(daily._wake_inbox_item(iid, now=102)['action'], 'deduped')
        initial, = dispatch.queue_items()
        self.assertEqual((initial['source_seat'], initial['reason']), ('system', 'daily_debounce'))
        self.assertEqual(initial['not_before'], 106)
        self.assertEqual(govern.add('unapproved', 'check', dedupe='approval', fingerprint='second'), iid)
        updated = daily._wake_inbox_item(iid, now=103, start_watcher=False)
        self.assertEqual((updated['action'], updated['not_before']), ('queued', 108))
        latest, = dispatch.queue_items()
        self.assertNotEqual(initial['guard_key'], latest['guard_key'])
        self.assertEqual(latest['guard_key'], iid + ':' + daily._read_daily_wakeup()['inbox'][iid]['fp'][:12])
        other = govern.add('confirm', 'check rule')
        with patch.object(dispatch, 'wake_upstream', return_value={'action': 'ls-offline'}):
            daily._wake_inbox_item(other)
        self.assertNotIn(other, daily._read_daily_wakeup()['inbox'])

    def test_confirmation_badge_excludes_waiting_todos(self):
        from agentkit import todo
        reg = seats.registry()
        for kind in ('admit-review', 'admit', 'unapproved', 'confirm'):
            with self.subTest(kind=kind):
                item = dict(id='I-0001', kind=kind, status='open', blocking=False)
                row = antigravity_api.seat_live_state(self.gov, reg, open_inbox=[item], brain_dirs=[])
                self.assertEqual(row['status'], 'confirm')
                self.assertEqual(row['badge'], '?·1')
                self.assertEqual(row['confirm_inbox'], [item])
        todo.file_of(self.gov).write_text('- [ ] Choose a date\n  waiting: user\n')
        row = antigravity_api.seat_live_state(self.gov, reg, open_inbox=[], brain_dirs=[])
        self.assertEqual(len(row['waiting_todos']), 1)
        self.assertNotEqual(row['status'], 'confirm')
        self.assertNotIn('?', row['badge'])


class TestTmuxSeatAndDispatch(Home, FakeTmuxMixin):
    def setUp(self):
        super().setUp()
        self.setup_fake_tmux()
        self.ls = MockLSServer().start()
        os.environ['ANTIGRAVITY_LS_ADDRESS'] = self.ls.address
        os.environ['ANTIGRAVITY_CSRF_TOKEN'] = self.ls.token
        self.gov_sid = '11111111-1111-1111-1111-111111111111'
        self.lead_sid = '22222222-2222-2222-2222-222222222222'
        self.child_sid = '33333333-3333-3333-3333-333333333333'
        seats.set_governance(f'dir:{self.project}', session_id=self.gov_sid, name='CEO')
        seats.admit('name:frontend-lead', '前端研发', session_id=self.lead_sid, name='前端主管', lead=True)
        seats.admit('name:frontend-worker', '前端执行', session_id=self.child_sid, name='前端专员', parent='name:frontend-lead')
        # Save session states so caller_seat resolves when running as CEO or lead.
        session.save(self.gov_sid, {'sid': self.gov_sid, 'seat': f'dir:{self.project}', 'project': str(self.project), 'harness': 'antigravity'})
        session.save(self.lead_sid, {'sid': self.lead_sid, 'seat': 'name:frontend-lead', 'project': str(self.project), 'harness': 'antigravity'})
        session.save(self.child_sid, {'sid': self.child_sid, 'seat': 'name:frontend-worker', 'project': str(self.project), 'harness': 'antigravity'})
        self.ls.set_conv(self.gov_sid, title='CEO', summary='统筹', run_state='RUN_STATE_IDLE')
        self.ls.set_conv(self.lead_sid, title='前端主管', summary='研发中', run_state='RUN_STATE_IDLE')
        self.ls.set_conv(self.child_sid, title='前端专员', summary='待命', run_state='RUN_STATE_IDLE')

    def tearDown(self):
        self.ls.stop()
        os.environ.pop('ANTIGRAVITY_LS_ADDRESS', None)
        os.environ.pop('ANTIGRAVITY_CSRF_TOKEN', None)
        self.teardown_fake_tmux()
        super().tearDown()

    def test_seat_new_opens_tmux_window_and_avoids_duplicates(self):
        new_sid = 'aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee'
        env = {'ANTIGRAVITY_CONVERSATION_ID': self.gov_sid, 'ANTIGRAVITY_AGENT': '1'}
        code, out, err = self.cli(
            'seat', 'new', 'data-lead', '--name', '数据主管', '--duty', '数据管线',
            '--session', new_sid, '--task', '初始化数据管线',
            cwd=str(self.project), env=env,
        )
        self.assertEqual(code, 0, err)
        self.assertIn('数据主管', out)
        wins = self.tmux_windows()
        self.assertEqual(len(wins), 1)
        self.assertEqual(wins[0]['window_name'], '数据主管')
        self.assertEqual(wins[0]['opts'].get('@agent_kit_seat'), 'name:data-lead')
        self.assertEqual(wins[0]['opts'].get('@agent_kit_session'), new_sid)
        # Launch command sent to pane includes --conversation <sid> and -i prompt
        send_calls = [c for c in self.tmux_calls() if c[:1] == ['send-keys'] and '-l' in c]
        self.assertTrue(any(new_sid in ' '.join(c) and '-i' in ' '.join(c) for c in send_calls))
        # Task was also durably recorded in seatbox as dispatch
        box = store.read_json(govern.seatbox('name:data-lead'), {})
        self.assertEqual(len(box.get('items', [])), 1)
        self.assertEqual(box['items'][0]['kind'], 'dispatch')

        # Re-running seat new for same seat reuses existing tmux window instead of duplicating.
        code2, out2, _ = self.cli(
            'seat', 'new', 'data-lead', '--name', '数据主管', '--duty', '数据管线', '--session', new_sid,
            cwd=str(self.project), env=env,
        )
        self.assertEqual(code2, 0)
        self.assertEqual(len(self.tmux_windows()), 1)
        self.assertIn('数据主管', out2)
        self.assertIn('#1', out2)
        self.assertIn('already open', out2)

    def test_seat_new_no_tmux_skips_window(self):
        env = {'ANTIGRAVITY_CONVERSATION_ID': self.gov_sid, 'ANTIGRAVITY_AGENT': '1'}
        code, out, _ = self.cli(
            'seat', 'new', 'backend-lead', '--name', '后端主管', '--duty', '服务研发', '--no-tmux',
            cwd=str(self.project), env=env,
        )
        self.assertEqual(code, 0)
        self.assertEqual(len(self.tmux_windows()), 0)
        self.assertIn('AGENT_KIT_SEAT=', out)

    def test_tell_passive_vs_dispatch_idle_busy_and_drain(self):
        reg = seats.registry()
        # Open a tmux window for frontend-lead first
        opened = tmux.open_seat_window('name:frontend-lead', reg, session_id=self.lead_sid)
        self.assertTrue(opened['ok'])
        self.tmux_log.write_text('')

        # 1. Passive tell: writes notice only, NEVER calls send-keys
        env = {'ANTIGRAVITY_CONVERSATION_ID': self.gov_sid, 'ANTIGRAVITY_AGENT': '1'}
        code, out, err = self.cli('tell', 'frontend-lead', '顺手补充：保持 Python 3.9 兼容', cwd=str(self.project), env=env)
        self.assertEqual(code, 0, err)
        self.assertTrue(out.strip().startswith('N-'))
        self.assertFalse(any(c[:1] == ['send-keys'] for c in self.tmux_calls()))
        self.assertEqual(dispatch.queue_items('queued'), [])

        # 2. Active dispatch while IDLE -> sends short trigger immediately (does not type long body)
        long_body = '详细任务要求：' + ('实现状态感知唤醒与协作图 ' * 25)
        res_idle = dispatch.dispatch('name:frontend-lead', long_body, actor=(f'dir:{self.project}', self.gov_sid), start_watcher=False)
        self.assertEqual(res_idle['action'], 'woken')
        sent = [c for c in self.tmux_calls() if c[:1] == ['send-keys'] and '-l' in c]
        self.assertEqual(len(sent), 1)
        typed = sent[0][-1]
        self.assertIn(res_idle['notice_id'], typed)
        self.assertNotIn(long_body, typed)

        # 3. Active dispatch while RUNNING -> NEVER calls send-keys, enqueues instead
        self.tmux_log.write_text('')
        self.ls.set_conv(self.lead_sid, title='前端主管', summary='执行中', run_state='RUN_STATE_RUNNING')
        res_busy1 = dispatch.dispatch('name:frontend-lead', '排队任务一', actor=(f'dir:{self.project}', self.gov_sid), start_watcher=False)
        res_busy2 = dispatch.dispatch('name:frontend-lead', '排队任务二', actor=(f'dir:{self.project}', self.gov_sid), start_watcher=False)
        self.assertEqual(res_busy1['action'], 'queued')
        self.assertEqual(res_busy2['action'], 'queued')
        self.assertFalse(any(c[:1] == ['send-keys'] for c in self.tmux_calls()))
        self.assertEqual(len(dispatch.queued_for('name:frontend-lead')), 2)

        # Drain while still RUNNING does nothing
        self.assertEqual(dispatch.drain_queue(), [])
        self.assertFalse(any(c[:1] == ['send-keys'] for c in self.tmux_calls()))

        # Flip to IDLE (after cooldown window) -> drain sends ONE deduplicated wakeup covering both notice IDs
        self.ls.set_conv(self.lead_sid, title='前端主管', summary='完成', run_state='RUN_STATE_IDLE')
        events = dispatch.drain_queue(now=time.time() + 60)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]['action'], 'woken')
        self.assertIn(res_busy1['notice_id'], events[0]['notice_id'])
        self.assertIn(res_busy2['notice_id'], events[0]['notice_id'])
        sent2 = [c for c in self.tmux_calls() if c[:1] == ['send-keys'] and '-l' in c]
        self.assertEqual(len(sent2), 1)
        self.assertEqual(dispatch.queued_for('name:frontend-lead'), [])

    def _dispatch_with_window(self, run_state='RUN_STATE_RUNNING', *, use_agentapi=True, active=True, **kwargs):
        win = {'window_name': 'lead', 'window_id': '@1', 'pane_id': '%1', 'active': active}
        with patch.object(tmux, 'find_seat_window', return_value=win), \
                patch.object(antigravity_api, 'get_conversation', return_value={'runState': run_state}), \
                patch.object(dispatch, '_can_use_agentapi', return_value=use_agentapi), \
                patch.object(dispatch, '_best_effort_sync'):
            return dispatch.dispatch('name:frontend-lead', 'Review changes', start_watcher=False, **kwargs)

    def test_dispatch_running_requires_opt_in_and_agentapi_without_pending_question(self):
        cases = [
            ('RUN_STATE_RUNNING', True, False, {}, 'busy'),
            ('RUN_STATE_RUNNING', True, True, {}, 'busy'),
            ('RUN_STATE_WAITING_USER', True, False, {'inject_running': True}, 'waiting_user'),
            ('RUN_STATE_RUNNING', True, True, {'inject_running': True}, 'waiting_user'),
            ('RUN_STATE_RUNNING', False, False, {'inject_running': True}, 'busy'),
        ]
        for state, native, pending, options, reason in cases:
            with self.subTest(state=state, native=native, pending=pending, options=options), \
                    patch.object(antigravity_api, 'send_agentapi_message') as send, \
                    patch.object(tmux, 'send_wakeup') as keys:
                st = session.load(self.lead_sid)
                st['question_in_flight'] = pending
                session.save(self.lead_sid, st)
                result = self._dispatch_with_window(state, use_agentapi=native, **options)
                self.assertEqual((result['action'], result['reason']), ('queued', reason))
                self.assertEqual(dispatch.queued_for(result['seat'])[-1]['reason'], reason)
                send.assert_not_called()
                keys.assert_not_called()

    def test_dispatch_inject_running_idle_unfocused_waits_for_answer(self):
        st = session.load(self.lead_sid)
        st['question_in_flight'] = True
        session.save(self.lead_sid, st)
        with patch.object(antigravity_api, 'send_agentapi_message', return_value={'ok': True}) as send, \
                patch.object(tmux, 'check_pane_input', return_value='ready') as probe, \
                patch.object(tmux, 'send_wakeup', return_value=True) as keys:
            for native in (True, False):
                with self.subTest(native=native):
                    result = self._dispatch_with_window('RUN_STATE_IDLE', active=False,
                                                        use_agentapi=native, inject_running=True)
                    self.assertEqual((result['action'], result['reason']), ('queued', 'waiting_user'))
                    self.assertEqual(dispatch.queued_for(result['seat'])[-1]['reason'], 'waiting_user')
            send.assert_not_called()
            probe.assert_not_called()
            keys.assert_not_called()

            # A watcher can retry immediately, even without a focused window.
            with patch.object(dispatch, '_can_use_agentapi', return_value=True):
                self.assertEqual(dispatch.drain_queue(), [])
                send.assert_not_called()
                st['question_in_flight'] = False
                session.save(self.lead_sid, st)
                self.assertEqual(dispatch.drain_queue()[0]['action'], 'woken')
                send.assert_called_once()
                self.assertEqual(dispatch.queued_for(result['seat']), [])

    def test_dispatch_inject_running_retry_waits_for_new_question(self):
        with patch.object(antigravity_api, 'send_agentapi_message', side_effect=[{'ok': True}, {'ok': False}]):
            self._dispatch_with_window(inject_running=True, now=1000)
            delayed = self._dispatch_with_window(inject_running=True, now=1001)
            failed = self._dispatch_with_window(inject_running=True, now=1100)
        queued = dispatch.queued_for(delayed['seat'])
        self.assertEqual([(q['id'], q['reason']) for q in queued],
                         [(delayed['queue_id'], 'cooldown'), (failed['queue_id'], 'send_failed')])

        st = session.load(self.lead_sid)
        st['question_in_flight'] = True
        session.save(self.lead_sid, st)
        win = {'window_name': 'lead', 'pane_id': '%1', 'active': False}
        with patch.object(tmux, 'find_seat_window', return_value=win), \
                patch.object(antigravity_api, 'get_conversation', return_value={'runState': 'RUN_STATE_IDLE'}), \
                patch.object(dispatch, '_can_use_agentapi', return_value=True), \
                patch.object(antigravity_api, 'send_agentapi_message', return_value={'ok': True}) as send, \
                patch.object(tmux, 'send_wakeup') as keys:
            self.assertEqual(dispatch.drain_queue(now=1101), [])
            send.assert_not_called()
            keys.assert_not_called()
            self.assertEqual(len(dispatch.queued_for(delayed['seat'])), 2)
            st['question_in_flight'] = False
            session.save(self.lead_sid, st)
            self.assertEqual(dispatch.drain_queue(now=1102)[0]['action'], 'woken')
            send.assert_called_once()
            self.assertEqual(dispatch.queued_for(delayed['seat']), [])

    def test_dispatch_inject_running_pending_question_does_not_block_default_queue_entries(self):
        st = session.load(self.lead_sid)
        st['question_in_flight'] = True
        session.save(self.lead_sid, st)
        default = self._dispatch_with_window()
        guarded = self._dispatch_with_window('RUN_STATE_IDLE', active=False, inject_running=True)
        with patch.object(dispatch, '_can_use_agentapi', return_value=True), \
                patch.object(antigravity_api, 'send_agentapi_message', return_value={'ok': True}) as send:
            self.ls.set_conv(self.lead_sid, run_state='RUN_STATE_RUNNING')
            self.assertEqual(dispatch.drain_queue(), [])
            reasons = [q['reason'] for q in dispatch.queued_for(guarded['seat'])]
            self.assertEqual(reasons, ['busy', 'waiting_user'])
            self.ls.set_conv(self.lead_sid, run_state='RUN_STATE_IDLE')
            events = dispatch.drain_queue()
        self.assertEqual([event['notice_id'] for event in events], [default['notice_id']])
        self.assertEqual(send.call_args.args[1], dispatch.DEFAULT_TRIGGER.format(id=default['notice_id']))
        remaining = dispatch.queued_for(guarded['seat'])
        self.assertEqual([q['notice_id'] for q in remaining], [guarded['notice_id']])

    def test_dispatch_inject_running_no_transport_skips_auto_open(self):
        cases = [
            ('RUN_STATE_RUNNING', False, 'busy'),
            ('RUN_STATE_WAITING_USER', False, 'waiting_user'),
            ('RUN_STATE_IDLE', True, 'waiting_user'),
        ]
        seat = 'name:frontend-lead'
        with patch.object(tmux, 'open_seat_window', return_value={'ok': True}) as launch, \
                patch.object(tmux, 'send_wakeup') as keys, \
                patch.object(antigravity_api, 'send_agentapi_message') as send:
            for state, pending, reason in cases:
                with self.subTest(state=state, pending=pending):
                    self.ls.set_conv(self.lead_sid, run_state=state)
                    st = session.load(self.lead_sid)
                    st['question_in_flight'] = pending
                    session.save(self.lead_sid, st)
                    result = dispatch.dispatch(seat, 'Review', inject_running=True, start_watcher=False)
                    self.assertEqual((result['action'], result['reason']), ('queued', reason))
                    self.assertEqual(dispatch.queued_for(seat)[-1]['id'], result['queue_id'])
            launch.assert_not_called()
            keys.assert_not_called()
            send.assert_not_called()
            default = dispatch.dispatch(seat, 'Review', start_watcher=False)
            self.assertEqual(default['action'], 'launched')
            launch.assert_called_once()

    def test_dispatch_inject_running_preserves_inbox_and_guardrails(self):
        with patch.object(antigravity_api, 'send_agentapi_message', return_value={'ok': True}) as send, \
                patch.object(dispatch, '_check_active_window_guard') as quiet:
            result = self._dispatch_with_window(inject_running=True, now=1000)
            self.assertEqual((result['action'], result['transport']), ('woken', 'agentapi'))
            self.assertIs(result['injected'], True)
            self.assertFalse(store.state(dispatch.EXTERNAL_WAKEUP_FILE).exists())
            self.assertEqual(dispatch.queued_for(result['seat']), [])
            mid = result['notice_id']
            item = store.read_json(govern.seatbox(result['seat']), {})['items'][0]
            self.assertEqual((item['id'], item['kind'], item['text']), (mid, 'dispatch', 'Review changes'))
            self.assertEqual(result['hops'], 1)
            guard = store.read_json(store.state(dispatch.GUARD_FILE), {})
            self.assertEqual(guard['chains'][result['chain_id']]['hops'], 1)
            self.assertIn(mid, guard['woken_items'])

            second = self._dispatch_with_window(inject_running=True, now=1001)
            self.assertEqual(second['action'], 'cooldown')
            self.policy(dispatch_max_hops=1)
            capped = self._dispatch_with_window(inject_running=True, reply_to=mid, now=1100)
            self.assertEqual(capped['action'], 'degraded-max-hops')
            quiet.assert_not_called()
            send.assert_called_once()
            self.assertEqual(send.call_args.args, (self.lead_sid, dispatch.DEFAULT_TRIGGER.format(id=mid)))

    def test_dispatch_inject_running_failure_queues_without_tmux_or_marker_changes(self):
        with patch.object(antigravity_api, 'send_agentapi_message', return_value={'ok': False}) as send, \
                patch.object(tmux, 'check_pane_input', return_value='ready') as probe, \
                patch.object(tmux, 'send_wakeup') as keys, \
                patch.object(dispatch, 'record_external_wakeup') as record, \
                patch.object(dispatch, 'clear_external_wakeup') as clear:
            result = self._dispatch_with_window(inject_running=True)
        send.assert_called_once()
        probe.assert_not_called()
        keys.assert_not_called()
        record.assert_not_called()
        clear.assert_not_called()
        self.assertEqual(result['action'], 'queued')
        self.assertNotIn('injected', result)
        queued = dispatch.queued_for(result['seat'])
        self.assertEqual([(q['id'], q['reason']) for q in queued], [(result['queue_id'], 'send_failed')])

    def test_dispatch_inject_running_idle_keeps_quiet_guard_and_external_wakeup(self):
        now = time.time()
        with patch.object(antigravity_api, 'send_agentapi_message', return_value={'ok': True}) as send, \
                patch.object(tmux, 'focused_window_client_activity', return_value=now):
            quiet = self._dispatch_with_window('RUN_STATE_IDLE', inject_running=True, now=now + 1)
            self.assertEqual((quiet['action'], quiet['reason']), ('queued', 'active_quiet_wait'))
            send.assert_not_called()
            result = self._dispatch_with_window('RUN_STATE_IDLE', inject_running=True, now=now + 100)
        send.assert_called_once()
        self.assertEqual((result['action'], result['transport']), ('woken', 'agentapi'))
        self.assertNotIn('injected', result)
        marker = store.read_json(store.state(dispatch.EXTERNAL_WAKEUP_FILE), {})['items'][self.lead_sid]
        self.assertEqual(marker['ref'], result['notice_id'])

    def test_drain_cancels_already_delivered_dispatch(self):
        reg = seats.registry()
        tmux.open_seat_window('name:frontend-lead', reg, session_id=self.lead_sid)
        self.ls.set_conv(self.lead_sid, run_state='RUN_STATE_RUNNING')
        res = dispatch.dispatch('name:frontend-lead', '会被自然投递的任务', actor=(f'dir:{self.project}', self.gov_sid), start_watcher=False)
        self.assertEqual(res['action'], 'queued')
        self.tmux_log.write_text('')

        # Simulate hook delivering the seatbox message before drain runs
        delivered = govern.deliver('name:frontend-lead', 4000, session_id=self.lead_sid)
        self.assertEqual(len(delivered), 1)
        self.assertEqual(delivered[0]['kind'], 'dispatch')

        self.ls.set_conv(self.lead_sid, run_state='RUN_STATE_IDLE')
        events = dispatch.drain_queue()
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]['action'], 'already-delivered')
        self.assertFalse(any(c[:1] == ['send-keys'] for c in self.tmux_calls()))

    def test_dispatch_launches_unopened_seat_window(self):
        res = dispatch.dispatch('name:frontend-worker', '立刻启动并执行检查', actor=(f'dir:{self.project}', self.gov_sid), start_watcher=False)
        self.assertEqual(res['action'], 'launched')
        self.assertEqual(res['window'], '前端专员')
        wins = self.tmux_windows()
        self.assertEqual(len(wins), 1)
        self.assertEqual(wins[0]['window_name'], '前端专员')

    def test_hook_separates_dispatch_and_notice_and_caches_ls_env(self):
        govern.tell('name:frontend-lead', '被动背景通知', actor=(f'dir:{self.project}', self.gov_sid), kind='notice')
        govern.tell('name:frontend-lead', '主动派发任务', actor=(f'dir:{self.project}', self.gov_sid), kind='dispatch')
        payload = {
            'hookEventName': 'PreInvocation',
            'conversationId': self.lead_sid,
            'cwd': str(self.project),
            'lastUserInput': '请查收收件箱任务',
            'invocationNum': 0,
        }
        out, _, code = self.run_hook('antigravity', payload)
        self.assertEqual(code, 0)
        self.assertIn('Dispatched task', out)
        self.assertIn('主动派发任务', out)
        self.assertIn('被动背景通知', out)
        ls_file = store.state('antigravity-ls.json')
        self.assertTrue(ls_file.exists())
        mode = stat.S_IMODE(ls_file.stat().st_mode)
        self.assertEqual(mode, 0o600)
        # Non-loopback address is rejected
        self.assertFalse(antigravity_api.record_ls_env({'ANTIGRAVITY_LS_ADDRESS': 'evil.com:80', 'ANTIGRAVITY_CSRF_TOKEN': 'tok'}))

    def test_org_snapshot_statuses_cli_and_tmux_install(self):
        reg = seats.registry()
        tmux.open_seat_window('name:frontend-lead', reg, session_id=self.lead_sid)
        self.ls.set_conv(self.lead_sid, title='前端主管', summary='正在写代码', run_state='RUN_STATE_RUNNING')
        # Simulate ask_question waiting in child transcript
        brain = self.home() / 'brain'
        tpath = brain / self.child_sid / '.system_generated' / 'logs' / 'transcript.jsonl'
        tpath.parent.mkdir(parents=True, exist_ok=True)
        tpath.write_text(json.dumps({
            'type': 'PLANNER_RESPONSE',
            'tool_calls': [{'name': 'ask_question', 'args': {}}],
        }) + '\n')
        os.environ['ANTIGRAVITY_APP_DATA_DIR'] = str(self.home())
        try:
            snap = antigravity_api.collect_org_snapshot(include_tmux=True)
            by_id = {r['id']: r for r in snap['seats']}
            self.assertTrue(snap['ls_reachable'])
            self.assertEqual(by_id['name:frontend-lead']['status'], 'running')
            self.assertEqual(by_id['name:frontend-worker']['status'], 'confirm')
            self.assertEqual(by_id[f'dir:{self.project}']['status'], 'done')
            self.assertIsNotNone(by_id['name:frontend-lead']['tmux'])

            text = org_tui.render_text(snap)
            self.assertIn('前端主管', text)
            self.assertIn('运行中', text)
            self.assertIn('待确认', text)

            # CLI org --once / --json / --sync-tmux / --install-tmux
            code, out, err = self.cli('org', '--once', cwd=str(self.project))
            self.assertEqual(code, 0, err)
            self.assertIn('agent-kit 协作图', out)

            code, out, err = self.cli('org', '--json', cwd=str(self.project))
            self.assertEqual(code, 0, err)
            parsed = json.loads(out)
            self.assertEqual(len(parsed['seats']), 3)

            code, out, err = self.cli('org', '--install-tmux', cwd=str(self.project))
            self.assertEqual(code, 0, err)
            self.assertIn('prefix + g', out)
            self.assertTrue(any(c[:1] == ['bind-key'] and 'g' in c for c in self.tmux_calls()))
        finally:
            os.environ.pop('ANTIGRAVITY_APP_DATA_DIR', None)

    def test_authorization_for_org_and_dispatch(self):
        # Work seat can run `agent-kit org --once`
        blocks, _, _ = hook.judge('name:frontend-worker', str(self.project), command='agent-kit org --once', session_id=self.child_sid)
        self.assertEqual(blocks, [])
        # Work seat cannot run `agent-kit dispatch frontend-lead "hi"`
        blocks, _, _ = hook.judge('name:frontend-worker', str(self.project), command='agent-kit dispatch frontend-lead "hi"', session_id=self.child_sid)
        self.assertTrue(blocks)
        # Domain lead CAN dispatch to its own child (even with flags before seat)
        blocks, _, _ = hook.judge('name:frontend-lead', str(self.project), command='agent-kit dispatch --trigger wake frontend-worker "hi"', session_id=self.lead_sid)
        self.assertEqual(blocks, [])
        # Domain lead CAN run `tell --now` to its own child
        blocks, _, _ = hook.judge('name:frontend-lead', str(self.project), command='agent-kit tell --now frontend-worker "hi"', session_id=self.lead_sid)
        self.assertEqual(blocks, [])
        # Domain lead CANNOT dispatch to governance
        blocks, _, _ = hook.judge('name:frontend-lead', str(self.project), command=f'agent-kit dispatch dir:{self.project} "hi"', session_id=self.lead_sid)
        self.assertTrue(blocks)


    def test_propose_passive_default_vs_upstream_wakeup_idle_busy_and_closed(self):
        reg = seats.registry()
        gov_seat = f'dir:{self.project}'
        opened = tmux.open_seat_window(gov_seat, reg, session_id=self.gov_sid)
        self.assertTrue(opened['ok'])
        self.tmux_log.write_text('')

        lead_env = {'ANTIGRAVITY_CONVERSATION_ID': self.lead_sid, 'ANTIGRAVITY_AGENT': '1'}
        # 1. Explicit --no-wakeup is strictly passive (no send-keys, no queue entry)
        code, out, err = self.cli(
            'propose', '--kind', 'policy', '--target', 'global', '--no-wakeup', '被动提案测试',
            cwd=str(self.project), env=lead_env,
        )
        self.assertEqual(code, 0, err)
        self.assertIn('I-0001', out)
        self.assertFalse(any(c[:1] == ['send-keys'] for c in self.tmux_calls()))
        self.assertEqual(dispatch.queue_items('queued'), [])

        # 2. Default propose (without --wakeup / --no-wakeup, even omitting --kind) in tmux wakes IDLE upstream CEO
        code, out, err = self.cli(
            'propose', '--target', 'global', '--json', '默认唤醒提案一',
            cwd=str(self.project), env=lead_env,
        )
        self.assertEqual(code, 0, err)
        res_idle = json.loads(out)
        self.assertEqual(res_idle['action'], 'woken')
        self.assertEqual(res_idle['direction'], 'upstream')
        self.assertEqual(res_idle['seat'], gov_seat)
        sent = [c for c in self.tmux_calls() if c[:1] == ['send-keys'] and '-l' in c]
        self.assertEqual(len(sent), 1)
        self.assertIn(res_idle['item_id'], sent[0][-1])

        # 3. Active propose --wakeup while upstream CEO is RUNNING -> never interrupts, queues until idle
        self.tmux_log.write_text('')
        self.ls.set_conv(self.gov_sid, title='CEO', summary='忙碌中', run_state='RUN_STATE_RUNNING')
        iid_busy = govern.add('proposal', '[policy] 忙碌时提案', 'name:frontend-lead', str(self.project),
                              session=self.lead_sid, target='global')
        res_busy = dispatch.wake_upstream(iid_busy, source_seat='name:frontend-lead', start_watcher=False, now=time.time() + 40)
        self.assertEqual(res_busy['action'], 'queued')
        self.assertFalse(any(c[:1] == ['send-keys'] for c in self.tmux_calls()))

        # Still busy -> drain does nothing
        self.assertEqual(dispatch.drain_queue(now=time.time() + 45), [])
        # Flip CEO to IDLE -> drain wakes CEO once with iid_busy
        self.ls.set_conv(self.gov_sid, title='CEO', summary='空闲', run_state='RUN_STATE_IDLE')
        events = dispatch.drain_queue(now=time.time() + 80)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]['action'], 'woken')
        self.assertIn(iid_busy, events[0]['item_id'])
        sent_drain = [c for c in self.tmux_calls() if c[:1] == ['send-keys'] and '-l' in c]
        self.assertEqual(len(sent_drain), 1)

        # 4. If upstream closes the queued item before drain runs -> cancelled with ZERO wakeup
        self.tmux_log.write_text('')
        self.ls.set_conv(self.gov_sid, title='CEO', run_state='RUN_STATE_RUNNING')
        iid_close = govern.add('proposal', '[policy] 会提前关闭的提案', 'name:frontend-lead', str(self.project),
                               session=self.lead_sid, target='global')
        res_q = dispatch.wake_upstream(iid_close, source_seat='name:frontend-lead', start_watcher=False, now=time.time() + 120)
        self.assertEqual(res_q['action'], 'queued')
        err_close = govern.close(iid_close, 'reason', 'already handled by governance directly', actor=(gov_seat, self.gov_sid))
        self.assertEqual(err_close, '')
        # Closing writes passive seatbox.closed notice and MUST NEVER reverse-wake downstream
        self.assertFalse(any(c[:1] == ['send-keys'] for c in self.tmux_calls()))
        self.ls.set_conv(self.gov_sid, title='CEO', run_state='RUN_STATE_IDLE')
        events_closed = dispatch.drain_queue(now=time.time() + 160)
        self.assertEqual(len(events_closed), 1)
        self.assertEqual(events_closed[0]['action'], 'already-closed')
        self.assertFalse(any(c[:1] == ['send-keys'] for c in self.tmux_calls()))

    def test_propose_default_wakeup_explicit_flag_and_headless_fallback(self):
        reg = seats.registry()
        gov_seat = f'dir:{self.project}'
        lead_env = {'ANTIGRAVITY_CONVERSATION_ID': self.lead_sid, 'ANTIGRAVITY_AGENT': '1'}

        # 1. In tmux, when upstream window is NOT open:
        #    - default propose silently falls back to cli.proposed with exit 0 (never force-opens window)
        code, out, err = self.cli('propose', '--target', 'global', '未开窗默认提案', cwd=str(self.project), env=lead_env)
        self.assertEqual(code, 0, err)
        self.assertIn('I-0001', out)
        self.assertNotIn('no tmux window', out)
        self.assertEqual(len(self.tmux_windows()), 0)

        #    - explicit --wakeup preserves full original no-window output
        code, out, err = self.cli(
            'propose', '--target', 'global', '--wakeup', '--json', '未开窗显式唤醒提案',
            cwd=str(self.project), env=lead_env,
        )
        self.assertEqual(code, 0, err)
        res_explicit = json.loads(out)
        self.assertEqual(res_explicit['action'], 'no-window')

        # 2. Outside tmux (headless / non-tmux unit test environment) with no per-session LS:
        #    - default propose silently falls back to cli.proposed with exit 0 and zero tmux calls
        self.tmux_log.write_text('')
        no_tmux_env = dict(lead_env, TMUX='', AGENT_KIT_NO_TMUX='1')
        code, out, err = self.cli('propose', '--target', 'global', '无tmux默认提案', cwd=str(self.project), env=no_tmux_env)
        self.assertEqual(code, 0, err)
        self.assertIn('I-0003', out)
        self.assertFalse(self.tmux_calls())

        # 3. Outside tmux, if upstream target seat has a live reachable per-session LS + agentapi -> auto-wakes natively
        app_dir = self.tmp / 'app-propose-ls'
        (app_dir / 'bin').mkdir(parents=True)
        api_log = self.tmp / 'propose-agentapi.jsonl'
        fake_api = app_dir / 'bin' / 'agentapi'
        fake_api.write_text(
            '#!/usr/bin/env python3\n'
            'import json, sys\n'
            'from pathlib import Path\n'
            f'Path({str(api_log)!r}).write_text(json.dumps(sys.argv[1:], ensure_ascii=False), encoding="utf-8")\n',
            encoding='utf-8',
        )
        fake_api.chmod(0o755)
        store.write_json(store.state(antigravity_api.LS_CACHE), {
            'sessions': {
                self.gov_sid: {
                    'address': self.ls.address,
                    'token': self.ls.token,
                    'pid': os.getpid(),
                    'app_data_dir': str(app_dir),
                    'updated': time.time(),
                }
            }
        })
        ls_only_env = dict(
            lead_env,
            TMUX='',
            AGENT_KIT_DISABLE_AGENTAPI='',
            AGENT_KIT_AGENTAPI_CMD=str(fake_api),
            ANTIGRAVITY_APP_DATA_DIR=str(app_dir),
        )
        ls_only_env.pop('AGENT_KIT_NO_TMUX', None)
        code, out, err = self.cli(
            'propose', '--target', 'global', '--json', '非tmux直连LS默认唤醒',
            cwd=str(self.project), env=ls_only_env,
        )
        self.assertEqual(code, 0, err)
        res_ls = json.loads(out)
        self.assertEqual(res_ls['action'], 'woken')
        self.assertEqual(res_ls['seat'], gov_seat)
        self.assertTrue(api_log.exists())
        self.assertIn(res_ls['item_id'], api_log.read_text(encoding='utf-8'))

        # 4. Explicit --wakeup remains backward compatible when upstream window IS open
        store.write_json(store.state(dispatch.GUARD_FILE), {})
        opened = tmux.open_seat_window(gov_seat, reg, session_id=self.gov_sid)
        self.assertTrue(opened['ok'])
        self.tmux_log.write_text('')
        code, out, err = self.cli(
            'propose', '--kind', 'rule', '--target', 'global', '--wakeup', '--json', '显式唤醒向后兼容',
            cwd=str(self.project), env=lead_env,
        )
        self.assertEqual(code, 0, err)
        res_compat = json.loads(out)
        self.assertEqual(res_compat['action'], 'woken')
        self.assertEqual(res_compat['seat'], gov_seat)

    def test_upstream_wakeup_routes_domain_and_unopened_safe_default(self):
        reg = seats.registry()
        # Unopened upstream window defaults to safe passive no-window (does not force-spawn)
        iid_gov = govern.add('proposal', '[policy] 未开窗总控提案', 'name:frontend-lead', str(self.project),
                             session=self.lead_sid, target='global')
        res_no = dispatch.wake_upstream(iid_gov, source_seat='name:frontend-lead', start_watcher=False)
        self.assertEqual(res_no['action'], 'no-window')
        self.assertEqual(len(self.tmux_windows()), 0)

        # Domain-targeted proposal from L3 worker routes to L2 domain lead, NOT governance
        tmux.open_seat_window('name:frontend-lead', reg, session_id=self.lead_sid)
        self.tmux_log.write_text('')
        iid_dom = govern.add('proposal', '[proposal] 领域内提案', 'name:frontend-worker', str(self.project),
                             session=self.child_sid, target='domain')
        res_dom = dispatch.wake_upstream(iid_dom, source_seat='name:frontend-worker', start_watcher=False)
        self.assertEqual(res_dom['action'], 'woken')
        self.assertEqual(res_dom['seat'], 'name:frontend-lead')
        self.assertEqual(res_dom['window'], '前端主管')

    def test_anti_ping_pong_guardrails_single_shot_max_hops_and_cooldown(self):
        reg = seats.registry()
        gov_seat = f'dir:{self.project}'
        tmux.open_seat_window(gov_seat, reg, session_id=self.gov_sid)
        tmux.open_seat_window('name:frontend-lead', reg, session_id=self.lead_sid)
        self.tmux_log.write_text('')

        # Guardrail (a): single-shot per item + close receipt blocked
        t0 = 1000000.0
        iid_once = govern.add('proposal', '[policy] 单次触发测试', 'name:frontend-lead', str(self.project),
                              session=self.lead_sid, target='global')
        r1 = dispatch.wake_upstream(iid_once, source_seat='name:frontend-lead', start_watcher=False, now=t0)
        self.assertEqual(r1['action'], 'woken')
        r2 = dispatch.wake_upstream(iid_once, source_seat='name:frontend-lead', start_watcher=False, now=t0 + 100)
        self.assertEqual(r2['action'], 'already-woken')
        self.assertEqual(len([c for c in self.tmux_calls() if c[:1] == ['send-keys'] and '-l' in c]), 1)
        # Close receipt kind='closed' is explicitly refused from waking
        blocked = dispatch.dispatch('name:frontend-lead', 'closed', actor=(gov_seat, self.gov_sid), kind='closed', start_watcher=False)
        self.assertEqual(blocked['action'], 'blocked-close-receipt')

        # Guardrail (c): same-pair 30s cooldown coalesces rapid wakeups into one delayed drain
        self.tmux_log.write_text('')
        t1 = t0 + 200.0
        iid_cd1 = govern.add('proposal', '[policy] 冷却测试1', 'name:frontend-lead', str(self.project),
                             session=self.lead_sid, target='global')
        iid_cd2 = govern.add('proposal', '[policy] 冷却测试2', 'name:frontend-lead', str(self.project),
                             session=self.lead_sid, target='global')
        iid_cd3 = govern.add('proposal', '[policy] 冷却测试3', 'name:frontend-lead', str(self.project),
                             session=self.lead_sid, target='global')
        c1 = dispatch.wake_upstream(iid_cd1, source_seat='name:frontend-lead', start_watcher=False, now=t1)
        self.assertEqual(c1['action'], 'woken')
        c2 = dispatch.wake_upstream(iid_cd2, source_seat='name:frontend-lead', start_watcher=False, now=t1 + 5)
        c3 = dispatch.wake_upstream(iid_cd3, source_seat='name:frontend-lead', start_watcher=False, now=t1 + 10)
        self.assertEqual(c2['action'], 'cooldown')
        self.assertEqual(c3['action'], 'cooldown')
        # Still inside 30s cooldown -> drain does NOT send yet
        self.assertEqual(dispatch.drain_queue(now=t1 + 20), [])
        self.assertEqual(len([c for c in self.tmux_calls() if c[:1] == ['send-keys'] and '-l' in c]), 1)
        # Past 30s cooldown -> drain coalesces iid_cd2 & iid_cd3 into ONE single wakeup
        ev_cd = dispatch.drain_queue(now=t1 + 31)
        self.assertEqual(len(ev_cd), 1)
        self.assertEqual(ev_cd[0]['action'], 'woken')
        self.assertIn(iid_cd2, ev_cd[0]['item_id'])
        self.assertIn(iid_cd3, ev_cd[0]['item_id'])
        self.assertEqual(len([c for c in self.tmux_calls() if c[:1] == ['send-keys'] and '-l' in c]), 2)

        # Guardrail (b): chain hop cap (max_hops=3) degrades hop 4 to passive and logs warning
        self.tmux_log.write_text('')
        t2 = t1 + 200.0
        # Hop 1: CEO -> lead (N-xxxx)
        h1 = dispatch.dispatch('name:frontend-lead', '链任务第1跳', actor=(gov_seat, self.gov_sid),
                               start_watcher=False, now=t2)
        self.assertEqual(h1['action'], 'woken')
        self.assertEqual(h1['hops'], 1)
        # Hop 2: lead -> CEO (--reply-to N-xxxx)
        i2 = govern.add('proposal', '[policy] 链任务第2跳', 'name:frontend-lead', str(self.project),
                        session=self.lead_sid, target='global', reply_to=h1['notice_id'])
        h2 = dispatch.wake_upstream(i2, source_seat='name:frontend-lead', reply_to=h1['notice_id'],
                                    start_watcher=False, now=t2 + 40)
        self.assertEqual(h2['action'], 'woken')
        self.assertEqual(h2['chain_id'], h1['chain_id'])
        self.assertEqual(h2['hops'], 2)
        # Hop 3: CEO -> lead (--reply-to I-xxxx)
        h3 = dispatch.dispatch('name:frontend-lead', '链任务第3跳', actor=(gov_seat, self.gov_sid),
                               reply_to=i2, start_watcher=False, now=t2 + 80)
        self.assertEqual(h3['action'], 'woken')
        self.assertEqual(h3['chain_id'], h1['chain_id'])
        self.assertEqual(h3['hops'], 3)
        # Hop 4: lead -> CEO (--reply-to h3['notice_id']) -> exceeds max_hops=3 -> degraded to passive + warning!
        i4 = govern.add('proposal', '[policy] 链任务第4跳应降级', 'name:frontend-lead', str(self.project),
                        session=self.lead_sid, target='global', reply_to=h3['notice_id'])
        h4 = dispatch.wake_upstream(i4, source_seat='name:frontend-lead', reply_to=h3['notice_id'],
                                    start_watcher=False, now=t2 + 120)
        self.assertEqual(h4['action'], 'degraded-max-hops')
        self.assertEqual(h4['chain_id'], h1['chain_id'])
        self.assertEqual(h4['hops'], 3)
        self.assertEqual(len([c for c in self.tmux_calls() if c[:1] == ['send-keys'] and '-l' in c]), 3)
        # Activity warning logged for dispatch-guard
        act_log = store.state('activity.jsonl').read_text(encoding='utf-8')
        self.assertIn('dispatch-guard', act_log)
        self.assertIn('max_hops', act_log)

    def test_n0007_global_notice_seq_real_sender_and_24h_unified_timeline(self):
        gov_seat = f'dir:{self.project}'
        # 3(c) Global monotonic N-xxxx sequence across distinct seats (no per-seat N-0001 collisions)
        m1 = govern.tell('name:frontend-lead', '来自 CEO 的通知', actor=(gov_seat, self.gov_sid), kind='dispatch')
        m2 = govern.tell('name:frontend-worker', '来自主管的派单', actor=('name:frontend-lead', self.lead_sid), kind='dispatch')
        m3 = govern.tell('name:frontend-lead', '系统自动提醒', actor=None, kind='notice')
        self.assertEqual((m1, m2, m3), ('N-0001', 'N-0002', 'N-0003'))

        # 3(a) Real sender recorded on each notice (CEO, lead, system)
        box_lead = store.read_json(govern.seatbox('name:frontend-lead'), {})
        box_worker = store.read_json(govern.seatbox('name:frontend-worker'), {})
        senders = {it['id']: it.get('from') for it in box_lead['items'] + box_worker['items']}
        self.assertEqual(senders[m1], gov_seat)
        self.assertEqual(senders[m2], 'name:frontend-lead')
        self.assertEqual(senders[m3], 'system')

        # 1. Unified 24h timeline includes delivered notices AND closed inbox items with clear states
        delivered = govern.deliver('name:frontend-lead', 4000, session_id=self.lead_sid)
        self.assertEqual(len(delivered), 2)
        iid = govern.add('proposal', '[policy] 已完成的提案', 'name:frontend-lead', str(self.project),
                         session=self.lead_sid, target='global')
        self.assertEqual(govern.close(iid, 'reason', '已核对完成并正式关闭该提案', actor=(gov_seat, self.gov_sid)), '')
        # Mark frontend-lead running so its latest delivered dispatch shows state='running'
        self.ls.set_conv(self.lead_sid, title='前端主管', summary='你好', run_state='RUN_STATE_RUNNING')
        snap = antigravity_api.collect_org_snapshot(include_tmux=False)
        flows_by_id = {f['id']: f for f in snap['flows']}
        self.assertIn(m1, flows_by_id)
        self.assertIn(m2, flows_by_id)
        self.assertIn(m3, flows_by_id)
        self.assertIn(iid, flows_by_id)
        self.assertEqual(flows_by_id[m2]['from'], 'name:frontend-lead')
        self.assertEqual(flows_by_id[m2]['state'], 'pending')
        self.assertEqual(flows_by_id[m3]['from'], 'system')
        self.assertEqual(flows_by_id[iid]['state'], 'done')

    def test_n0007_seat_drop_auto_closes_admit_and_admit_accepts_reason(self):
        gov_seat = f'dir:{self.project}'
        # Register a temporary seat with an open admit-review item
        seats.admit('name:temp-seat', '临时任务', name='临时席位', actor=(gov_seat, self.gov_sid))
        iid1 = govern.add('admit-review', 'New window temp-seat auto-admitted', 'name:temp-seat',
                          str(self.project), ref='name:temp-seat')
        iid2 = govern.add('admit', 'New window ghost waiting', 'name:ghost-seat',
                          str(self.project), ref='name:ghost-seat')
        # Dropping temp-seat auto-closes iid1
        seats.drop('name:temp-seat', actor=(gov_seat, self.gov_sid))
        items_by_id = {it['id']: it for it in govern.inbox()['items']}
        self.assertEqual(items_by_id[iid1]['status'], 'closed')
        self.assertEqual(items_by_id[iid1]['left'], 'reason:seat-dropped')
        # Orphaned admit iid2 can also be closed explicitly with --left reason
        err = govern.close(iid2, 'reason', 'seat was already dropped earlier', actor=(gov_seat, self.gov_sid))
        self.assertEqual(err, '')
        items_by_id = {it['id']: it for it in govern.inbox()['items']}
        self.assertEqual(items_by_id[iid2]['status'], 'closed')

    def test_n0007_compact_34col_flow_format_and_non_greeting_seat_summary(self):
        gov_seat = f'dir:{self.project}'
        # 2. Compact 34-col labels: 2-char Chinese tags + short dir: basename + clean prefix stripping
        name_map = {gov_seat: 'CEO', 'name:frontend-lead': '前端主管'}
        fl_admit = {
            'id': 'I-0005', 'kind': 'admit-review', 'state': 'pending',
            'from': 'dir:/Users/example/sample-repo', 'to': gov_seat,
            'text': 'New window sample-repo auto admitted', 'blocking': False,
        }
        line_compact = org_tui.format_flow_line(fl_admit, name_map, compact=True, max_cols=32)
        self.assertIn('[准入]', line_compact)
        self.assertIn('sample-repo→CEO', line_compact)
        self.assertNotIn('admit-review', line_compact)
        self.assertNotIn('/Users/example', line_compact)
        self.assertLessEqual(org_tui.disp_width(line_compact), 32)

        fl_prop = {
            'id': 'I-0006', 'kind': 'proposal', 'state': 'done',
            'from': 'name:frontend-lead', 'to': gov_seat,
            'text': '[policy] 启用新规则包', 'blocking': False,
        }
        line_prop = org_tui.format_flow_line(fl_prop, name_map, compact=True, max_cols=32)
        self.assertTrue(line_prop.startswith('✓[提案] 前端主管→CEO: 启用新规'))
        self.assertLessEqual(org_tui.disp_width(line_prop), 32)
        line_prop_wide = org_tui.format_flow_line(fl_prop, name_map, compact=True, max_cols=36)
        self.assertTrue(line_prop_wide.startswith('✓[提案] 前端主管→CEO: 启用新规则包'))

        # 4. Seat summary must NOT stay stuck on first-turn greeting "你好"
        self.ls.set_conv(self.gov_sid, title='CEO', summary='你好', run_state='RUN_STATE_IDLE')
        today = store.today()
        jfile = store.state('journal', f'{today}.jsonl')
        jfile.parent.mkdir(parents=True, exist_ok=True)
        jfile.write_text(
            json.dumps({'seat': gov_seat, 'prompt': '你好', 'reply': '你好！'}) + '\n'
            + json.dumps({'seat': gov_seat, 'prompt': '评审并合入最新规则包', 'reply': '已完成'}) + '\n',
            encoding='utf-8',
        )
        snap = antigravity_api.collect_org_snapshot(include_tmux=False)
        by_id = {r['id']: r for r in snap['seats']}
        self.assertEqual(by_id[gov_seat]['summary'], '评审并合入最新规则包')

        # When only a greeting exists in LS and no journal turns exist, fall back to registered duty
        self.ls.set_conv(self.child_sid, title='前端专员', summary='你好', run_state='RUN_STATE_IDLE')
        snap2 = antigravity_api.collect_org_snapshot(include_tmux=False)
        by_id2 = {r['id']: r for r in snap2['seats']}
        self.assertEqual(by_id2['name:frontend-worker']['summary'], '前端执行')

    def test_n0014_policy_write_registry_error_auto_rolls_back(self):
        """Writing an L3 domain child into policy.json permissions must auto-rollback instead of locking out."""
        from agentkit import config, hook
        gov_seat = f'dir:{self.project}'
        seats.admit(
            'name:frontend-ui',
            '前端组件开发',
            name='前端组件',
            parent='name:frontend-lead',
            actor=(gov_seat, self.gov_sid),
        )
        store.ensure_repo()
        pol_path = store.path('policy.json')
        original = {'strict': True, 'permissions': {'ops': ['frontend-lead']}}
        store.write_json(pol_path, original)
        store.commit('test: seed valid policy', 'governance', [pol_path])
        config._cache.clear()
        self.assertIn('name:frontend-ui', seats.registry(cache_import=False)['seats'])

        # Grant policy write so protected_part allows permissions edits, then write a conflicting L3 child.
        store.write_json(store.state('grant.json'), {'until': time.time() + 1800, 'quote': 'approved policy edit'})
        before_text = pol_path.read_text(encoding='utf-8')
        broken = {'strict': True, 'permissions': {'ops': ['frontend-lead', 'frontend-ui']}}
        store.write_json(pol_path, broken)
        msgs = govern.guard_policy_write(pol_path, before_text)
        self.assertTrue(any('回滚' in m or 'rolled back' in m.lower() for m in msgs), msgs)
        # File is rolled back and registry stays valid (no AK-seat-registry lockout).
        self.assertEqual(json.loads(pol_path.read_text(encoding='utf-8')), original)
        self.assertIn('name:frontend-ui', seats.registry(cache_import=False)['seats'])

        # Also verify end-to-end through hook.handle before_tool + after_tool without committing the broken file.
        head_before = store.git('rev-parse', 'HEAD').stdout.strip()
        store.write_json(store.state('grant.json'), {'until': time.time() + 1800, 'quote': 'approved policy edit 2'})
        hook.handle('antigravity', {
            'hookEventName': 'PreToolUse',
            'conversationId': self.gov_sid,
            'cwd': str(self.project),
            'toolCall': {'name': 'write_file', 'args': {'Path': str(pol_path)}},
        })
        store.write_json(pol_path, broken)
        hook.handle('antigravity', {
            'hookEventName': 'PostToolUse',
            'conversationId': self.gov_sid,
            'cwd': str(self.project),
            'toolCall': {'name': 'write_file', 'args': {'Path': str(pol_path)}},
        })
        self.assertEqual(json.loads(pol_path.read_text(encoding='utf-8')), original)
        self.assertEqual(store.git('rev-parse', 'HEAD').stdout.strip(), head_before)
        pending_text = json.dumps(session.load(self.gov_sid).get('pending', []), ensure_ascii=False)
        self.assertTrue('回滚' in pending_text or 'rolled back' in pending_text.lower(), pending_text)
        # Subsequent tool call must NOT hit AK-seat-registry lockout.
        next_out = hook.handle('antigravity', {
            'hookEventName': 'PreToolUse',
            'conversationId': self.gov_sid,
            'cwd': str(self.project),
            'toolCall': {'name': 'run_command', 'args': {'CommandLine': 'echo ok'}},
        })
        self.assertNotIn('AK-seat-registry', json.dumps(next_out, ensure_ascii=False))

    def test_n0014_domain_lead_can_dispatch_and_tell_own_children_by_slug_or_display_name(self):
        """L2 domain lead can dispatch/tell its own L3 children directly (by slug, name:, or display name),
        while sibling domains and governance stay blocked by AK-governance-files."""
        from agentkit import cli, hook
        gov_seat = f'dir:{self.project}'
        child_sid = 'aaaaaaaa-1111-2222-3333-444444444444'
        sibling_sid = 'bbbbbbbb-1111-2222-3333-444444444444'
        seats.admit(
            'name:frontend-ui',
            '负责前端组件与页面落地',
            name='前端组件',
            session_id=child_sid,
            parent='name:frontend-lead',
            actor=(gov_seat, self.gov_sid),
        )
        seats.admit(
            'name:backend-lead',
            '负责后端服务开发',
            name='后端主管',
            session_id=sibling_sid,
            lead=True,
            actor=(gov_seat, self.gov_sid),
        )

        # Allowed: own L3 child via slug, name:<slug>, display name, name:<display>, and flags before/after seat.
        allowed_cmds = [
            'agent-kit dispatch frontend-ui "请实现按钮组件"',
            'agent-kit dispatch name:frontend-ui "请实现按钮组件"',
            'agent-kit dispatch 前端组件 "请实现按钮组件"',
            'agent-kit dispatch name:前端组件 "请实现按钮组件"',
            'agent-kit dispatch --no-open --trigger "请查收" 前端组件 "请实现按钮组件"',
            'agent-kit tell frontend-ui "同步设计稿"',
            'agent-kit tell 前端组件 "同步设计稿"',
            'agent-kit tell --now 前端组件 "立即处理"',
            'agent-kit dispatch --status',
        ]
        for cmd in allowed_cmds:
            blocks, _, _ = hook.judge(
                'name:frontend-lead',
                str(self.project),
                command=cmd,
                harness='antigravity',
                session_id=self.lead_sid,
            )
            self.assertEqual(blocks, [], f'unexpected block for {cmd!r}: {blocks}')

        # Blocked: sibling domain, governance seat, and global queue drain.
        blocked_cmds = [
            'agent-kit dispatch backend-lead "越权派单"',
            'agent-kit dispatch 后端主管 "越权派单"',
            'agent-kit tell 后端主管 "越权通知"',
            f'agent-kit dispatch {gov_seat} "越权给CEO"',
            'agent-kit dispatch CEO "越权给CEO"',
            'agent-kit dispatch --drain',
        ]
        for cmd in blocked_cmds:
            blocks, _, _ = hook.judge(
                'name:frontend-lead',
                str(self.project),
                command=cmd,
                harness='antigravity',
                session_id=self.lead_sid,
            )
            self.assertTrue(any(rule_id == 'AK-governance-files' for rule_id, _ in blocks),
                            f'expected AK-governance-files block for {cmd!r}, got {blocks}')

        # Runtime execution: cli.resolve_seat resolves display name and dispatch.dispatch succeeds for L2 lead.
        self.assertEqual(cli.resolve_seat('前端组件'), 'name:frontend-ui')
        self.assertEqual(cli.resolve_seat('name:前端组件'), 'name:frontend-ui')
        self.ls.set_conv(child_sid, title='前端组件', run_state='RUN_STATE_IDLE')
        res = dispatch.dispatch(
            cli.resolve_seat('前端组件'),
            '请完成表单组件单测',
            actor=('name:frontend-lead', self.lead_sid),
            auto_open=False,
        )
        self.assertEqual(res['seat'], 'name:frontend-ui')
        self.assertTrue(res['notice_id'].startswith('N-'))


    def test_n0031_inspect_pane_input_states(self):
        """Pure inspect_pane_input() distinguishes ready / user_typing / waiting_trust / ui_overlay."""
        rule = '─' * 40
        idle_with_quote = (
            '  Here is a summary:\n'
            '  > quoted markdown line above the box\n'
            f'{rule}\n'
            '>   \n'
            f'{rule}\n'
            '? for shortcuts        accept-edits · high'
        )
        self.assertEqual(tmux.inspect_pane_input(idle_with_quote), 'ready')

        # Reply discussing survey text above an empty prompt box must stay 'ready'.
        idle_discussing_survey = (
            "  Please disable How's the CLI experience so far? in settings.json\n"
            f'{rule}\n'
            '>   \n'
            f'{rule}\n'
            '? for shortcuts        accept-edits · high'
        )
        self.assertEqual(tmux.inspect_pane_input(idle_discussing_survey), 'ready')

        # Background task strip rendered below an empty prompt box must stay 'ready'.
        idle_with_bg_strip = (
            f'{rule}\n'
            '>   \n'
            f'{rule}\n'
            '  ● [00:41:43] worker task running\n'
            f'{rule}\n'
            '? for shortcuts        accept-edits · high'
        )
        self.assertEqual(tmux.inspect_pane_input(idle_with_bg_strip), 'ready')

        typing_single = (
            f'{rule}\n'
            '> 继续，怎么判断\n'
            f'{rule}\n'
            'accept-edits · high'
        )
        self.assertEqual(tmux.inspect_pane_input(typing_single), 'user_typing')

        typing_multi = (
            f'{rule}\n'
            '> 第一行草稿\n'
            '第二行还没发\n'
            f'{rule}\n'
        )
        self.assertEqual(tmux.inspect_pane_input(typing_multi), 'user_typing')

        typing_attach = (
            '  ▸ 📎 2 media attached  (ctrl+o to expand)\n'
            f'{rule}\n'
            '> \n'
            f'{rule}\n'
        )
        self.assertEqual(tmux.inspect_pane_input(typing_attach), 'user_typing')

        trust_prompt = (
            'Do you trust the files in this folder?\n'
            '  1. Yes, proceed\n'
            '  2. No, exit\n'
        )
        self.assertEqual(tmux.inspect_pane_input(trust_prompt), 'waiting_trust')

        perm_prompt = 'Yes, grant permission for run_command in this conversation'
        self.assertEqual(tmux.inspect_pane_input(perm_prompt), 'waiting_trust')

        survey_overlay = (
            "How's the CLI experience so far? Help us improve:\n"
            '  1: Bad   2: Fine   3: Good   0: Dismiss\n'
            'Press Esc to dismiss'
        )
        self.assertEqual(tmux.inspect_pane_input(survey_overlay), 'ui_overlay')

        modal_box = (
            f'{rule}\n'
            '  Choose model: flash / pro\n'
            f'{rule}\n'
            '? for shortcuts'
        )
        self.assertEqual(tmux.inspect_pane_input(modal_box), 'ui_overlay')

    def test_n0031_wakeup_blocks_on_non_ready_pane_marks_confirm_and_drains_independently(self):
        """Non-ready pane never receives send-keys, marks 3A sidebar as confirm, ignores inbox_told
        from unrelated user turns, and drains independently once IDLE + ready."""
        gov_seat = f'dir:{self.project}'
        reg = seats.registry()
        opened = tmux.open_seat_window(gov_seat, reg, session_id=self.gov_sid, focus=False, env=os.environ)
        self.assertTrue(opened['ok'])
        pane_id = opened['pane_id']
        self.ls.set_conv(self.gov_sid, title='CEO', run_state='RUN_STATE_IDLE')

        rule = '─' * 40
        def set_pane_text(text):
            st = json.loads(self.tmux_state.read_text())
            st.setdefault('pane_text', {})[pane_id] = text
            self.tmux_state.write_text(json.dumps(st, ensure_ascii=False))

        def wakeup_sends():
            return [a for a in self.tmux_calls() if a[:1] == ['send-keys'] and '-l' in a and '请查收' in a[-1]]

        set_pane_text(f'{rule}\n> 用户正在打字提问\n{rule}\naccept-edits · high')
        iid = govern.add('proposal', '[policy] 需要独立轮次处理', 'name:frontend-lead', str(self.project),
                         session=self.lead_sid, target='global')
        res = dispatch.wake_upstream(iid, source_seat='name:frontend-lead', env=os.environ, start_watcher=False)
        self.assertEqual(res['action'], 'queued')
        self.assertEqual(res['reason'], 'user_typing')
        self.assertEqual(wakeup_sends(), [])
        snap = antigravity_api.collect_org_snapshot(env=os.environ, include_tmux=True)
        ceo_row = next(r for r in snap['seats'] if r['id'] == gov_seat)
        self.assertNotEqual(ceo_row['status'], 'confirm')
        self.assertIn('用户输入中', org_tui.render_text(snap))

        set_pane_text("How's the CLI experience so far? Help us improve: 1: Bad 2: Fine 3: Good")
        self.assertEqual(dispatch.drain_queue(env=os.environ), [])
        self.assertEqual(wakeup_sends(), [])
        q = dispatch.queued_for(gov_seat)
        self.assertEqual(len(q), 1)
        self.assertEqual(q[0]['reason'], 'ui_overlay')
        snap_ov = antigravity_api.collect_org_snapshot(env=os.environ, include_tmux=True)
        ceo_ov = next(r for r in snap_ov['seats'] if r['id'] == gov_seat)
        self.assertEqual(ceo_ov['status'], 'confirm')

        s_gov = session.load(self.gov_sid)
        s_gov['inbox_told'] = f'open:{iid}'
        session.save(self.gov_sid, s_gov)
        self.ls.set_conv(self.gov_sid, title='CEO', run_state='RUN_STATE_RUNNING')
        self.assertEqual(dispatch.drain_queue(env=os.environ), [])
        self.assertEqual(len(dispatch.queued_for(gov_seat)), 1)
        self.assertEqual(wakeup_sends(), [])

        self.ls.set_conv(self.gov_sid, title='CEO', run_state='RUN_STATE_IDLE')
        set_pane_text(f'{rule}\n> \n{rule}\n? for shortcuts        accept-edits · high')
        drained = dispatch.drain_queue(env=os.environ)
        self.assertEqual(len(drained), 1)
        self.assertEqual(drained[0]['action'], 'woken')
        self.assertEqual(drained[0]['item_id'], iid)
        self.assertEqual(len(wakeup_sends()), 1)
        self.assertIn(iid, wakeup_sends()[0][-1])

        set_pane_text('Do you trust the files in this folder?\n1. Yes, proceed')
        iid2 = govern.add('proposal', '[policy] 第二个提案', 'name:frontend-lead', str(self.project),
                          session=self.lead_sid, target='global')
        res2 = dispatch.wake_upstream(iid2, source_seat='name:frontend-lead', env=os.environ, start_watcher=False,
                                      now=time.time() + 120)
        self.assertEqual(res2['action'], 'queued')
        self.assertEqual(res2['reason'], 'waiting_trust')
        self.assertEqual(govern.close(iid2, 'reason', '已由总控明确关闭该提案', actor=(gov_seat, self.gov_sid)), '')
        drained2 = dispatch.drain_queue(env=os.environ, now=time.time() + 180)
        self.assertEqual(len(drained2), 1)
        self.assertEqual(drained2[0]['action'], 'already-closed')
        self.assertEqual(len(wakeup_sends()), 1)


    def test_n0040_inspect_pane_input_edge_cases(self):
        """Verify all 4 N-0040 inspect_pane_input fixes: draft quoting overlay words, 15-line draft,
        startup mode placeholders, [Image #1]/[File #1] chips, and chat history non-misfire."""
        rule = '─' * 40
        # (a) User draft mentioning survey or trust words inside the box must stay 'user_typing', NOT ui_overlay/waiting_trust.
        draft_quoting_survey = (
            f'{rule}\n'
            "> 怎么关闭 How's the CLI experience so far? 问卷\n"
            f'{rule}\n'
            '? for shortcuts        accept-edits · high'
        )
        self.assertEqual(tmux.inspect_pane_input(draft_quoting_survey), 'user_typing')

        draft_quoting_trust = (
            f'{rule}\n'
            '> 处理 Do you trust the files in this folder 的提示\n'
            f'{rule}\n'
            '? for shortcuts        accept-edits · high'
        )
        self.assertEqual(tmux.inspect_pane_input(draft_quoting_trust), 'user_typing')

        # (a2) Chat history 12+ lines above without paired rules mentioning survey words must NOT misfire when bottom is plain prompt.
        history_no_rules = (
            "  We discussed How's the CLI experience so far? earlier.\n"
            + '  detail line\n' * 12
            + '> '
        )
        self.assertEqual(tmux.inspect_pane_input(history_no_rules), 'ready')

        # (b) 15-line multi-line user draft between horizontal rules must NOT be truncated/misclassified as ui_overlay.
        fifteen_line_draft = (
            f'{rule}\n'
            '> line 1 of long draft\n'
            + ''.join(f'line {i} of long draft\n' for i in range(2, 16))
            + f'{rule}\n'
            '? for shortcuts        accept-edits · high'
        )
        self.assertEqual(tmux.inspect_pane_input(fifteen_line_draft), 'user_typing')

        # (c) Startup mode placeholder hints must be treated as 'ready', not 'user_typing'.
        for placeholder in (
            'Accept-edits mode: file edits auto-approved (shift+tab to cycle)',
            'Auto mode: edits & safe commands auto-approved (shift+tab to cycle)',
            'Plan mode: research & plan only (shift+tab to cycle)',
        ):
            startup_pane = f'{rule}\n> {placeholder}\n{rule}\n? for shortcuts'
            self.assertEqual(tmux.inspect_pane_input(startup_pane), 'ready', placeholder)

        # (d) Antigravity CLI media chips ([Image #1], [File #1]) in box_lines or above -> 'user_typing'.
        chip_in_box = f'{rule}\n> [Image #1]\n{rule}\n? for shortcuts'
        self.assertEqual(tmux.inspect_pane_input(chip_in_box), 'user_typing')
        chip_above = f'  [File #1]\n{rule}\n> \n{rule}\n? for shortcuts'
        self.assertEqual(tmux.inspect_pane_input(chip_above), 'user_typing')

    def test_n0040_layer2_active_window_quiet_guard_multi_client_detached_and_double_anchor(self):
        """Layer 2 active-window quiet guard:
        - Detached or background window wakes immediately under Layer 1.
        - Active window with multiple clients uses max(client_activity) and double anchor max(client, last_turn_end).
        - Unanswered asked_user on active window queues with waiting_user.
        - Auto-drains once quiet period elapses (configurable via policy.json) or window becomes background."""
        gov_seat = f'dir:{self.project}'
        reg = seats.registry()
        opened = tmux.open_seat_window(gov_seat, reg, session_id=self.gov_sid, focus=True, env=os.environ)
        self.assertTrue(opened['ok'])
        win_id, pane_id = opened['window_id'], opened['pane_id']
        self.ls.set_conv(self.gov_sid, title='CEO', run_state='RUN_STATE_IDLE')

        rule = '─' * 40
        def update_tmux_state(**kwargs):
            st = json.loads(self.tmux_state.read_text())
            if 'pane_text' in kwargs:
                st.setdefault('pane_text', {})[pane_id] = kwargs['pane_text']
            if 'clients' in kwargs:
                st['clients'] = kwargs['clients']
            if 'active' in kwargs:
                for w in st['windows']:
                    if w['window_id'] == win_id:
                        w['active'] = kwargs['active']
            self.tmux_state.write_text(json.dumps(st, ensure_ascii=False))

        def wakeup_sends():
            return [a for a in self.tmux_calls() if a[:1] == ['send-keys'] and '-l' in a and '请查收' in a[-1]]

        update_tmux_state(pane_text=f'{rule}\n> \n{rule}\n? for shortcuts')
        base_t = 1_800_000_000.0

        # 1. Active window with NO attached clients (detached) -> background rule -> wakes immediately!
        update_tmux_state(active=True, clients=[])
        iid_det = govern.add('proposal', '[policy] detached wakeup', 'name:frontend-lead', str(self.project),
                             session=self.lead_sid, target='global')
        res_det = dispatch.wake_upstream(iid_det, source_seat='name:frontend-lead', env=os.environ,
                                         start_watcher=False, now=base_t)
        self.assertEqual(res_det['action'], 'woken')
        self.assertEqual(len(wakeup_sends()), 1)

        # 2. Active window with 2 clients: client A quiet (t-60), client B active (t-10) -> max(client_activity)=t-10 -> blocks!
        t2 = base_t + 100.0
        update_tmux_state(active=True, clients=[
            {'session': 'test-sess', 'window_id': win_id, 'activity': t2 - 60.0},
            {'session': 'test-sess', 'window_id': win_id, 'activity': t2 - 10.0},
            {'session': 'test-sess', 'window_id': '@other', 'activity': t2 - 1.0},  # ignored: other window
        ])
        iid_act = govern.add('proposal', '[policy] active quiet test', 'name:frontend-lead', str(self.project),
                             session=self.lead_sid, target='global')
        res_act = dispatch.wake_upstream(iid_act, source_seat='name:frontend-lead', env=os.environ,
                                         start_watcher=False, now=t2)
        self.assertEqual(res_act['action'], 'queued')
        self.assertEqual(res_act['reason'], 'active_quiet_wait')
        self.assertEqual(len(wakeup_sends()), 1)

        # Still only 20s since client B activity (< 25s default) -> remains queued.
        self.assertEqual(dispatch.drain_queue(env=os.environ, now=t2 + 10.0), [])
        self.assertEqual(len(wakeup_sends()), 1)

        # 3. Double anchor: client B is now 30s quiet, BUT assistant's previous turn ended only 5s ago -> still blocked!
        t3 = t2 + 20.0  # t2-10 was 30s ago, so client is quiet
        s_gov = session.load(self.gov_sid)
        s_gov['last_turn_end'] = t3 - 5.0
        session.save(self.gov_sid, s_gov)
        self.assertEqual(dispatch.drain_queue(env=os.environ, now=t3), [])
        self.assertEqual(len(wakeup_sends()), 1)

        # 4. Double anchor satisfied (26s after last_turn_end):
        #    question_in_flight=True blocks with waiting_user, while answered asked_user=True + question_in_flight=False does NOT!
        t4 = t3 + 21.0
        s_gov = session.load(self.gov_sid)
        s_gov['asked_user'] = True
        s_gov['question_in_flight'] = True
        session.save(self.gov_sid, s_gov)
        self.assertEqual(dispatch.drain_queue(env=os.environ, now=t4), [])
        self.assertEqual(dispatch.queued_for(gov_seat)[0]['reason'], 'waiting_user')
        self.assertEqual(len(wakeup_sends()), 1)

        # 5. Question answered (asked_user stays True for turn-stop audit, question_in_flight becomes False) -> drains & wakes!
        s_gov = session.load(self.gov_sid)
        s_gov['question_in_flight'] = False
        session.save(self.gov_sid, s_gov)
        drained = dispatch.drain_queue(env=os.environ, now=t4)
        self.assertEqual(len(drained), 1)
        self.assertEqual(drained[0]['action'], 'woken')
        self.assertEqual(drained[0]['item_id'], iid_act)
        self.assertEqual(len(wakeup_sends()), 2)

        # 6. Background window (window_active == 0) wakes immediately even with fresh client_activity & last_turn_end!
        t5 = t4 + 100.0
        update_tmux_state(active=False, clients=[
            {'session': 'test-sess', 'window_id': win_id, 'activity': t5 - 1.0},
        ])
        s_gov = session.load(self.gov_sid)
        s_gov['last_turn_end'] = t5 - 1.0
        session.save(self.gov_sid, s_gov)
        iid_bg = govern.add('proposal', '[policy] background immediate', 'name:frontend-lead', str(self.project),
                            session=self.lead_sid, target='global')
        res_bg = dispatch.wake_upstream(iid_bg, source_seat='name:frontend-lead', env=os.environ,
                                        start_watcher=False, now=t5)
        self.assertEqual(res_bg['action'], 'woken')
        self.assertEqual(len(wakeup_sends()), 3)

        # 7. Custom policy dispatch_active_quiet_seconds=10 is honored.
        store.write_json(store.path('policy.json'), {'dispatch_active_quiet_seconds': 10})
        config._cache.clear()
        self.assertEqual(dispatch.active_quiet_seconds(), 10.0)
        t6 = t5 + 100.0
        update_tmux_state(active=True, clients=[
            {'session': 'test-sess', 'window_id': win_id, 'activity': t6 - 12.0},
        ])
        s_gov = session.load(self.gov_sid)
        s_gov['last_turn_end'] = t6 - 15.0
        session.save(self.gov_sid, s_gov)
        iid_cfg = govern.add('proposal', '[policy] custom quiet 10s', 'name:frontend-lead', str(self.project),
                             session=self.lead_sid, target='global')
        res_cfg = dispatch.wake_upstream(iid_cfg, source_seat='name:frontend-lead', env=os.environ,
                                         start_watcher=False, now=t6)
        self.assertEqual(res_cfg['action'], 'woken')


    def test_n0054_question_in_flight_lifecycle_preserves_asked_user(self):
        """question_in_flight toggles on before_tool/after_tool/turn_stop without clearing asked_user."""
        gov_seat = f'dir:{self.project}'
        self.ls.set_conv(self.gov_sid, title='CEO', summary='核验问题', run_state='RUN_STATE_IDLE')

        hook.handle('antigravity', {
            'hookEventName': 'PreToolUse',
            'conversationId': self.gov_sid,
            'cwd': str(self.project),
            'toolCall': {'name': 'ask_question', 'args': {'questions': []}},
        })
        st1 = session.load(self.gov_sid)
        self.assertTrue(st1['asked_user'])
        self.assertTrue(st1['question_in_flight'])
        snap1 = antigravity_api.collect_org_snapshot(include_tmux=False)
        ceo1 = next(r for r in snap1['seats'] if r['id'] == gov_seat)
        self.assertEqual(ceo1['status'], 'confirm')

        hook.handle('antigravity', {
            'hookEventName': 'PostToolUse',
            'conversationId': self.gov_sid,
            'cwd': str(self.project),
            'toolCall': {'name': 'ask_question', 'args': {'questions': []}},
            'toolResult': {'answers': ['Option A']},
        })
        st2 = session.load(self.gov_sid)
        self.assertTrue(st2['asked_user'])
        self.assertFalse(st2['question_in_flight'])
        snap2 = antigravity_api.collect_org_snapshot(include_tmux=False)
        ceo2 = next(r for r in snap2['seats'] if r['id'] == gov_seat)
        self.assertEqual(ceo2['status'], 'done')

    def test_n0054_bg_tasks_detection_filters_zombies_and_infra_and_recovers_to_done(self):
        """extract_bg_tasks detects live worker processes, filters zombies/MCP/language_server/shells,
        and seat_live_state switches running -> done automatically when bg_tasks exits."""
        proc_by_pid = {
            '100': {'pid': '100', 'ppid': '1', 'stat': 'Ss', 'args': '-zsh'},
            '200': {'pid': '200', 'ppid': '100', 'stat': 'S+', 'args': '/usr/local/bin/agy --conversation abc'},
            '201': {'pid': '201', 'ppid': '200', 'stat': 'S', 'args': 'node /path/sidecars/org_pane/mcp_server.mjs --data_dir=/x'},
            '202': {'pid': '202', 'ppid': '200', 'stat': 'S', 'args': '/path/language_server --port 1234'},
            '203': {'pid': '203', 'ppid': '200', 'stat': 'Z+', 'args': 'gh run watch 99999'},
            '204': {'pid': '204', 'ppid': '200', 'stat': 'Ss+', 'args': 'zsh -c gh run watch 48355192961 --exit-status'},
            '205': {'pid': '205', 'ppid': '204', 'stat': 'S+', 'args': 'gh run watch 48355192961 --exit-status'},
            '206': {'pid': '206', 'ppid': '200', 'stat': 'Ss+', 'args': '/opt/homebrew/bin/python3.12 /path/codex_task.py wait 20261210-01'},
        }
        proc_by_ppid = {
            '100': ['200'],
            '200': ['201', '202', '203', '204', '206'],
            '204': ['205'],
        }
        tasks = tmux.extract_bg_tasks('100', proc_by_pid, proc_by_ppid)
        self.assertEqual(len(tasks), 2)
        self.assertTrue(any('gh run watch 48355192961' in t for t in tasks), tasks)
        self.assertTrue(any('codex_task.py wait 20261210-01' in t for t in tasks), tasks)
        self.assertFalse(any('mcp_server' in t or 'language_server' in t or '99999' in t for t in tasks), tasks)

        reg = seats.registry()
        gov_seat = f'dir:{self.project}'
        convs = {self.gov_sid: {'id': self.gov_sid, 'summary': '已完成本轮', 'runState': 'RUN_STATE_IDLE'}}
        s_running = antigravity_api.seat_live_state(
            gov_seat, reg, live_convs=convs, session_states={}, bg_tasks=tasks,
        )
        self.assertEqual(s_running['status'], 'running')
        self.assertEqual(s_running['bg_tasks'], tasks)
        self.assertIn('后台任务:', s_running['summary'])

        s_done = antigravity_api.seat_live_state(
            gov_seat, reg, live_convs=convs, session_states={}, bg_tasks=[],
        )
        self.assertEqual(s_done['status'], 'done')
        self.assertEqual(s_done['bg_tasks'], [])

    def test_n0054_waiting_todos_no_confirm_and_badge_excludes_passive_notices(self):
        """waiting_todos stays in detail without forcing '?'; passive kind='notice' receipts do not inflate '·N'."""
        gov_seat = f'dir:{self.project}'
        lead = 'name:frontend-lead'
        self.ls.set_conv(self.lead_sid, title='前端主管', summary='完成巡检', run_state='RUN_STATE_IDLE')

        from agentkit import todo
        tfile = todo.file_of(lead)
        tfile.parent.mkdir(parents=True, exist_ok=True)
        tfile.write_text('- [ ] 等待用户拍板方案\n  waiting: user\n', encoding='utf-8')

        govern.tell(lead, 'Your I-0001 (proposal) was handled.', kind='notice', actor=(gov_seat, self.gov_sid))
        govern.tell(lead, 'Your I-0002 (proposal) was handled.', kind='notice', actor=(gov_seat, self.gov_sid))

        snap1 = antigravity_api.collect_org_snapshot(include_tmux=False)
        lead_row1 = next(r for r in snap1['seats'] if r['id'] == lead)
        self.assertEqual(lead_row1['status'], 'done')
        self.assertEqual(lead_row1['badge'], '✓')
        self.assertEqual(len(lead_row1['waiting_todos']), 1)

        govern.tell(lead, '请立即处理新派单', kind='dispatch', actor=(gov_seat, self.gov_sid))
        snap2 = antigravity_api.collect_org_snapshot(include_tmux=False)
        lead_row2 = next(r for r in snap2['seats'] if r['id'] == lead)
        self.assertEqual(lead_row2['badge'], '✓·1')


    def test_n0067_unified_background_wait_todo_after_remind_and_tell_must_wakeup(self):
        """N-0067: schedule / dispatch / propose --wakeup / tell --now set background_wait;
        adding a new after: to-do without background_wait emits a gentle remind (never block);
        PK-tell-must-wakeup recognizes CLI+tmux wakeup commands."""
        from agentkit import todo
        gov_seat = f'dir:{self.project}'

        # 1. Unified background_wait recognition for schedule tool & dispatch/propose --wakeup/tell --now commands.
        self.assertTrue(hook.background_wait({'name': 'schedule', 'kind': 'other', 'exit_code': None}))
        self.assertTrue(hook.background_wait({'name': 'run_command', 'kind': 'shell',
                                              'command': 'agent-kit dispatch frontend-lead "执行任务"', 'exit_code': 0}))
        self.assertTrue(hook.background_wait({'name': 'run_command', 'kind': 'shell',
                                              'command': 'agent-kit propose --target global --wakeup "汇报完成"', 'exit_code': 0}))
        self.assertTrue(hook.background_wait({'name': 'run_command', 'kind': 'shell',
                                              'command': 'agent-kit propose --target global "默认唤醒提案"', 'exit_code': 0}))
        self.assertTrue(hook.background_wait({'name': 'run_command', 'kind': 'shell',
                                              'command': 'agent-kit tell --now frontend-lead "立即处理"', 'exit_code': 0}))
        # Read-only status or passive propose (--no-wakeup) / tell must NOT set background_wait.
        self.assertFalse(hook.background_wait({'name': 'run_command', 'kind': 'shell',
                                               'command': 'agent-kit dispatch --status', 'exit_code': 0}))
        self.assertFalse(hook.background_wait({'name': 'run_command', 'kind': 'shell',
                                               'command': 'agent-kit propose --target global --no-wakeup "被动提案"', 'exit_code': 0}))
        self.assertFalse(hook.background_wait({'name': 'run_command', 'kind': 'shell',
                                               'command': 'agent-kit tell frontend-lead "被动通知"', 'exit_code': 0}))

        # 2. Writing todo.md with a new after: item (no waiting: user) when background_wait=False emits gentle remind (no block).
        tfile = todo.file_of(gov_seat)
        tfile.parent.mkdir(parents=True, exist_ok=True)
        tfile.write_text('', encoding='utf-8')
        s0 = session.load(self.gov_sid)
        s0['background_wait'] = False
        s0['pending'] = []
        session.save(self.gov_sid, s0)

        hook.handle('antigravity', {
            'hookEventName': 'PreToolUse',
            'conversationId': self.gov_sid,
            'cwd': str(self.project),
            'toolCall': {'name': 'write_file', 'args': {'Path': str(tfile)}},
        })
        tfile.write_text('- [ ] 等待下游任务完成并验收\n  due: 2026-12-20\n  after: 下游构建完成\n', encoding='utf-8')
        hook.handle('antigravity', {
            'hookEventName': 'PostToolUse',
            'conversationId': self.gov_sid,
            'cwd': str(self.project),
            'toolCall': {'name': 'write_file', 'args': {'Path': str(tfile)}},
        })
        pending1 = json.dumps(session.load(self.gov_sid).get('pending', []), ensure_ascii=False)
        self.assertTrue('schedule' in pending1 and 'dispatch' in pending1, pending1)

        # 3. Calling `schedule` sets s['background_wait']=True, so adding another after: item emits ZERO reminder!
        s1 = session.load(self.gov_sid)
        s1['pending'] = []
        session.save(self.gov_sid, s1)
        hook.handle('antigravity', {
            'hookEventName': 'PostToolUse',
            'conversationId': self.gov_sid,
            'cwd': str(self.project),
            'toolCall': {'name': 'schedule', 'args': {'DurationSeconds': 60, 'Prompt': 'check'}},
        })
        self.assertTrue(session.load(self.gov_sid)['background_wait'])
        hook.handle('antigravity', {
            'hookEventName': 'PreToolUse',
            'conversationId': self.gov_sid,
            'cwd': str(self.project),
            'toolCall': {'name': 'write_file', 'args': {'Path': str(tfile)}},
        })
        tfile.write_text(
            '- [ ] 等待下游任务完成并验收\n  due: 2026-12-20\n  after: 下游构建完成\n'
            '- [ ] 定时复查第二项\n  due: 2026-12-21\n  after: 巡检完成\n',
            encoding='utf-8',
        )
        hook.handle('antigravity', {
            'hookEventName': 'PostToolUse',
            'conversationId': self.gov_sid,
            'cwd': str(self.project),
            'toolCall': {'name': 'write_file', 'args': {'Path': str(tfile)}},
        })
        pending2 = json.dumps(session.load(self.gov_sid).get('pending', []), ensure_ascii=False)
        self.assertNotIn('after', pending2)

        # 4. PK-tell-must-wakeup recognizes agent-kit dispatch / propose --wakeup / dispatch-queue.
        import importlib.util
        mod_path = REPO / 'policy/packs/multi-window/seat_reuse_guard.py'
        spec = importlib.util.spec_from_file_location('seat_reuse_guard_n0067', mod_path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        reg = seats.registry()
        self.assertIsNone(mod.tell_must_wakeup(
            {'event': 'turn_stop', 'reply': '已通过 agent-kit dispatch 唤醒 name:frontend-lead，请点进该窗口继续处理。'},
            {'registry': reg},
        ))
        self.assertIsNone(mod.tell_must_wakeup(
            {'event': 'turn_stop', 'reply': '已通过 agent-kit propose 唤醒 CEO，请点进总控窗口继续处理。'},
            {'registry': reg},
        ))
        self.assertIsNone(mod.tell_must_wakeup(
            {'event': 'turn_stop', 'reply': '已通过 agent-kit propose --wakeup 唤醒 CEO，请点进总控窗口继续处理。'},
            {'registry': reg},
        ))
        self.assertIsNotNone(mod.tell_must_wakeup(
            {'event': 'turn_stop', 'reply': '已通过 agent-kit propose --no-wakeup 提交给 CEO，请点进总控窗口继续处理。'},
            {'registry': reg},
        ))
        self.assertIsNotNone(mod.tell_must_wakeup(
            {'event': 'turn_stop', 'reply': '已通过 agent-kit propose --target global --no-wakeup 提交给 CEO，请点进总控窗口继续处理。'},
            {'registry': reg},
        ))
        self.assertIsNone(mod.tell_must_wakeup(
            {'event': 'turn_stop', 'reply': '已通过 dispatch-queue 入队等待 name:frontend-lead，请点进该窗口继续处理。'},
            {'registry': reg},
        ))
        blocked = mod.tell_must_wakeup(
            {'event': 'turn_stop', 'reply': '请点进 name:frontend-lead 窗口继续处理。'},
            {'registry': reg},
        )
        self.assertIsNotNone(blocked)
        self.assertIn('agent-kit dispatch', blocked)


    def test_n0082_agentapi_resolve_live_env_injection_and_native_wakeup(self):
        """N-0082: resolve_agentapi_cmd avoids ANTIGRAVITY_AGENTAPI_EXE=.../agy trap;
        native agentapi send-message injects live cached LS env, bypasses pane user_typing/ui_overlay
        without tmux send-keys, preserves RUN_STATE_RUNNING & active_quiet_wait, and degrades cleanly."""
        tmp = Path(tempfile.mkdtemp(prefix='ak-agentapi-test-'))
        self.addCleanup(lambda: __import__('shutil').rmtree(tmp, ignore_errors=True))

        # 1. Binary lookup avoids ANTIGRAVITY_AGENTAPI_EXE=/path/to/agy trap!
        fake_agy = tmp / 'agy'
        fake_agy.write_text('#!/bin/sh\nexit 0\n')
        fake_agy.chmod(0o755)
        empty_app = tmp / 'empty-app'
        empty_app.mkdir()
        cmd_from_agy = antigravity_api.resolve_agentapi_cmd(env={
            'PATH': '',
            'ANTIGRAVITY_APP_DATA_DIR': str(empty_app),
            'ANTIGRAVITY_AGENTAPI_EXE': str(fake_agy),
        })
        self.assertEqual(cmd_from_agy, [str(fake_agy), 'agentapi'])

        # Prefer app_data_dir/bin/agentapi wrapper when present.
        app_bin = tmp / 'app' / 'bin'
        app_bin.mkdir(parents=True)
        log_file = tmp / 'agentapi.jsonl'
        fail_flag = tmp / 'should_fail'
        fake_agentapi = app_bin / 'agentapi'
        fake_agentapi.write_text(
            '#!/usr/bin/env python3\n'
            'import json, os, sys\n'
            'from pathlib import Path\n'
            f'log = Path({str(log_file)!r})\n'
            f'fail = Path({str(fail_flag)!r})\n'
            'rec = {"argv": sys.argv[1:], "addr": os.environ.get("ANTIGRAVITY_LS_ADDRESS", ""), '
            '"tok": os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "")}\n'
            'with log.open("a") as fh: fh.write(json.dumps(rec, ensure_ascii=False) + "\\n")\n'
            'sys.exit(1 if fail.exists() else 0)\n',
            encoding='utf-8',
        )
        fake_agentapi.chmod(0o755)
        cmd_from_wrapper = antigravity_api.resolve_agentapi_cmd(env={
            'PATH': '',
            'ANTIGRAVITY_APP_DATA_DIR': str(tmp / 'app'),
            'ANTIGRAVITY_AGENTAPI_EXE': str(fake_agy),
        })
        self.assertEqual(cmd_from_wrapper, [str(fake_agentapi)])

        # 2. Native agentapi wakeup works even when pane has user_typing / ui_overlay (ZERO tmux send-keys!).
        gov_seat = f'dir:{self.project}'
        reg = seats.registry()
        opened = tmux.open_seat_window(gov_seat, reg, session_id=self.gov_sid, focus=True, env=os.environ)
        win_id, pane_id = opened['window_id'], opened['pane_id']
        self.ls.set_conv(self.gov_sid, title='CEO', run_state='RUN_STATE_IDLE')

        rule = '─' * 40
        st = json.loads(self.tmux_state.read_text())
        st.setdefault('pane_text', {})[pane_id] = f'{rule}\n> 用户正在打字草稿 [Image #1]\n{rule}\naccept-edits'
        st['clients'] = []  # detached so Layer 2 quiet guard doesn't block
        self.tmux_state.write_text(json.dumps(st, ensure_ascii=False))

        os.environ.pop('AGENT_KIT_DISABLE_AGENTAPI', None)
        os.environ['AGENT_KIT_AGENTAPI_CMD'] = str(fake_agentapi)
        base_t = 1_800_000_000.0
        iid = govern.add('proposal', '[policy] native agentapi test', 'name:frontend-lead', str(self.project),
                         session=self.lead_sid, target='global')
        res = dispatch.wake_upstream(iid, source_seat='name:frontend-lead', env=os.environ,
                                     start_watcher=False, now=base_t)
        self.assertEqual(res['action'], 'woken')
        self.assertEqual(res.get('transport'), 'agentapi')
        # Zero tmux send-keys wakeup calls!
        tmux_sends = [a for a in self.tmux_calls() if a[:1] == ['send-keys'] and '-l' in a and '请查收' in a[-1]]
        self.assertEqual(tmux_sends, [])
        calls = [json.loads(line) for line in log_file.read_text().splitlines()]
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]['argv'][0], 'send-message')
        self.assertEqual(calls[0]['argv'][1], '--title=agent-kit 回报')
        self.assertEqual(calls[0]['argv'][2], self.gov_sid)
        self.assertIn(iid, calls[0]['argv'][3])
        self.assertEqual(calls[0]['addr'], os.environ['ANTIGRAVITY_LS_ADDRESS'])
        self.assertEqual(calls[0]['tok'], os.environ['ANTIGRAVITY_CSRF_TOKEN'])

        # 3. Guardrails still hold under native agentapi: active_quiet_wait queues and detached watch_queue
        #    injects fresh cached LS env from state/antigravity-ls.json instead of stale inherited env!
        t2 = base_t + 100.0
        st = json.loads(self.tmux_state.read_text())
        st['clients'] = [{'session': 'test-sess', 'window_id': win_id, 'activity': t2 - 5.0}]
        self.tmux_state.write_text(json.dumps(st, ensure_ascii=False))
        iid2 = govern.add('proposal', '[policy] active quiet + fresh cache', 'name:frontend-lead', str(self.project),
                          session=self.lead_sid, target='global')
        res2 = dispatch.wake_upstream(iid2, source_seat='name:frontend-lead', env=os.environ,
                                      start_watcher=False, now=t2)
        self.assertEqual(res2['action'], 'queued')
        self.assertEqual(res2['reason'], 'active_quiet_wait')

        # Simulate LS restart cached in state/antigravity-ls.json while detached watcher holds stale env.
        antigravity_api.record_ls_env({
            'ANTIGRAVITY_LS_ADDRESS': os.environ['ANTIGRAVITY_LS_ADDRESS'],
            'ANTIGRAVITY_CSRF_TOKEN': os.environ['ANTIGRAVITY_CSRF_TOKEN'],
        })
        stale_env = dict(os.environ, ANTIGRAVITY_LS_ADDRESS='127.0.0.1:1', ANTIGRAVITY_CSRF_TOKEN='stale-tok')
        drained = dispatch.drain_queue(env=stale_env, now=t2 + 30.0)
        self.assertEqual(len(drained), 1)
        self.assertEqual(drained[0]['action'], 'woken')
        calls = [json.loads(line) for line in log_file.read_text().splitlines()]
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[1]['addr'], os.environ['ANTIGRAVITY_LS_ADDRESS'])
        self.assertEqual(calls[1]['tok'], os.environ['ANTIGRAVITY_CSRF_TOKEN'])

        # 4. When agentapi fails, fallback checks pane readiness and queues on user_typing (never corrupts draft).
        fail_flag.write_text('1')
        t3 = t2 + 120.0
        st = json.loads(self.tmux_state.read_text())
        st['clients'] = []
        self.tmux_state.write_text(json.dumps(st, ensure_ascii=False))
        iid3 = govern.add('proposal', '[policy] agentapi failure fallback', 'name:frontend-lead', str(self.project),
                          session=self.lead_sid, target='global')
        res3 = dispatch.wake_upstream(iid3, source_seat='name:frontend-lead', env=os.environ,
                                      start_watcher=False, now=t3)
        self.assertEqual(res3['action'], 'queued')
        self.assertEqual(res3['reason'], 'user_typing')

    def test_n0082_shared_ls_tmux_pane_contamination_guard_and_pass3_defense(self):
        """Shared LS inheriting another window's TMUX_PANE must NOT pollute a different session's state
        or hijack that window in map_seats_to_windows()."""
        gov_seat = f'dir:{self.project}'
        reg = seats.registry()
        opened_gov = tmux.open_seat_window(gov_seat, reg, session_id=self.gov_sid, focus=True, env=os.environ)
        gov_pane, gov_win = opened_gov['pane_id'], opened_gov['window_id']

        # Attach fake pane_pid for gov_pane running CEO's conversation UUID.
        st = json.loads(self.tmux_state.read_text())
        for w in st['windows']:
            if w['pane_id'] == gov_pane:
                w['pane_pid'] = '5001'
        self.tmux_state.write_text(json.dumps(st, ensure_ascii=False))

        proc_table = (
            {'5001': {'pid': '5001', 'ppid': '1', 'stat': 'S+', 'args': f'agy --conversation {self.gov_sid}'}},
            {'1': ['5001']},
        )
        # Positive match for CEO's own sid; rejected (foreign=True) for frontend-lead's sid!
        self.assertEqual(
            tmux.verify_pane_session(gov_pane, self.gov_sid, harness='antigravity', env=os.environ, proc_table=proc_table),
            (True, gov_win, False),
        )
        self.assertEqual(
            tmux.verify_pane_session(gov_pane, self.lead_sid, harness='antigravity', env=os.environ, proc_table=proc_table),
            (False, '', True),
        )

        # Defense-in-depth: even if lead's saved session state had stale polluted tmux_pane=gov_pane,
        # map_seats_to_windows Pass 3 refuses to steal CEO's window!
        from unittest import mock
        fake_states = {
            self.lead_sid: {'sid': self.lead_sid, 'seat': 'name:frontend-lead', 'tmux_pane': gov_pane, 'tmux_window_id': gov_win},
        }
        # Clear @agent_kit_seat on gov_win so Pass 3 is actually exercised.
        st = json.loads(self.tmux_state.read_text())
        for w in st['windows']:
            w['opts'] = {}
        self.tmux_state.write_text(json.dumps(st, ensure_ascii=False))
        with mock.patch.object(tmux, '_process_table', return_value=proc_table):
            mapped = tmux.map_seats_to_windows(reg, session_states=fake_states, env=os.environ)
        self.assertEqual(mapped.get(gov_seat, {}).get('window_id'), gov_win)
        self.assertNotIn('name:frontend-lead', mapped)

    def test_n0082_external_agent_turn_detection_and_stale_prompt_isolation(self):
        """External Agent wakeup (invocationNum=0 with stale lastUserInput) triggers on_user_turn even
        when continuing is stale, delivers unread notices, does NOT misfire AK-rule-landed on stale prompt,
        and keeps invocationNum=1 in step without resetting the turn."""
        gov_seat = f'dir:{self.project}'
        lead = 'name:frontend-lead'
        tr = self.home() / 'brain' / self.lead_sid / '.system_generated' / 'logs' / 'transcript.jsonl'
        tr.parent.mkdir(parents=True, exist_ok=True)

        # 1. Previous user turn had a standing instruction ("以后每次都要核对") and left a stale continuing=True.
        stale_prompt = '以后每次都要核对一遍再汇报'
        s_lead = session.load(self.lead_sid)
        s_lead.update(
            sid=self.lead_sid, seat=lead, prompt=stale_prompt, last_user_input=stale_prompt,
            continuing=True, continuing_at=time.time() - 60.0, turn_start=time.time() - 120.0,
        )
        session.save(self.lead_sid, s_lead)

        # Queue a dispatched task and record an external wakeup + [Message] transcript step.
        mid = govern.tell(lead, '请完成本次接口验收', kind='dispatch', actor=(gov_seat, self.gov_sid))
        trigger = f'请查收收件箱任务 {mid} 并按要求执行'
        dispatch.record_external_wakeup(self.lead_sid, trigger, ref=mid)
        tr.write_text(
            json.dumps({'step_index': 1, 'type': 'USER_INPUT', 'content': stale_prompt}) + '\n'
            + json.dumps({
                'step_index': 2,
                'type': 'SYSTEM_MESSAGE',
                'content': f'<SYSTEM_MESSAGE>\n[Message] timestamp=2026-12-10T02:30:00Z sender={self.gov_sid} content={trigger}\n</SYSTEM_MESSAGE>',
            }) + '\n',
            encoding='utf-8',
        )

        # 2. PreInvocation invocationNum=0 arrives with stale lastUserInput -> MUST trigger on_user_turn and deliver N-xxxx!
        out0, _, _ = hook.handle('antigravity', {
            'hookEventName': 'PreInvocation',
            'conversationId': self.lead_sid,
            'cwd': str(self.project),
            'invocationNum': 0,
            'lastUserInput': stale_prompt,
            'transcriptPath': str(tr),
        })
        self.assertIn(mid, out0)
        s_after0 = session.load(self.lead_sid)
        # Stale standing prompt must NOT be reused as s['prompt'] or journal prompt!
        self.assertEqual(s_after0['prompt'], '')
        self.assertEqual(s_after0['last_user_input'], stale_prompt)
        self.assertEqual((s_after0.get('j') or {}).get('prompt', ''), trigger)
        turn_start0 = s_after0['turn_start']

        # 3. Stop hook at end of External Agent turn must NOT misfire AK-rule-landed on stale "以后..."!
        stop_out, _, _ = hook.handle('antigravity', {
            'hookEventName': 'Stop',
            'conversationId': self.lead_sid,
            'cwd': str(self.project),
            'transcriptPath': str(tr),
        })
        self.assertNotIn('AK-rule-landed', stop_out)

        # 4. Follow-up step (invocationNum=1 with same stale lastUserInput) stays in step, does NOT start a new turn.
        hook.handle('antigravity', {
            'hookEventName': 'PreInvocation',
            'conversationId': self.lead_sid,
            'cwd': str(self.project),
            'invocationNum': 1,
            'lastUserInput': stale_prompt,
            'transcriptPath': str(tr),
        })
        self.assertEqual(session.load(self.lead_sid)['turn_start'], turn_start0)


    def _setup_direct_peers(self):
        peers = [('name:worker-a', 'aaaaaaaa-1111-2222-3333-444444444444'),
                 ('name:worker-b', 'bbbbbbbb-1111-2222-3333-444444444444')]
        for (seat, sid), lead in zip(peers, ('name:lead-a', 'name:lead-b')):
            seats.admit(lead, lead=True)
            seats.admit(seat, session_id=sid, parent=lead)
            session.save(sid, dict(sid=sid, seat=seat, harness='antigravity', project=str(self.project)))
            self.ls.set_conv(sid, run_state='RUN_STATE_IDLE')
        self.policy(direct_peers=[['worker-a', 'worker-b']])
        script, log, _ = self._make_fake_agentapi(self.tmp)
        os.environ.pop('AGENT_KIT_DISABLE_AGENTAPI', None)
        os.environ['AGENT_KIT_AGENTAPI_CMD'] = str(script)
        return peers, log

    def test_isolated_directory_ignores_unregistered_history_and_window_tags(self):
        target = f'dir:{self.project}'
        seats.set_governance(target)
        self.policy(strict=True, inherit_dir_sessions=False)
        with patch.object(tmux, 'open_seat_window') as launch, \
                patch.object(antigravity_api, 'get_conversation') as lookup:
            result = dispatch.dispatch(target, 'message', start_watcher=False)
            self.assertEqual(result['action'], 'no-window')
            launch.assert_not_called()
            lookup.assert_not_called()
        self.assertEqual(govern.deliver(target, session_id=self.gov_sid), [])
        seats.admit(target, session_id='known')
        self.assertEqual(govern.deliver(target, session_id='known')[0]['id'], result['notice_id'])
        opened = tmux.open_seat_window(target, seats.registry(), session_id=self.gov_sid)
        self.assertTrue(opened['ok'])
        with patch.object(tmux, 'open_seat_window') as launch, patch.object(tmux, 'send_wakeup') as send:
            result = dispatch.dispatch(target, 'message', start_watcher=False)
            self.assertEqual(result['action'], 'no-window')
            dispatch.enqueue(target, result['notice_id'], 'wake', session_id='known')
            self.assertEqual(dispatch.drain_queue(), [])
            launch.assert_not_called()
            send.assert_not_called()
        tmux.tag_window(opened['window_id'], target, 'known')
        with patch.object(tmux, 'check_pane_input', return_value='ready'), \
                patch.object(tmux, 'send_wakeup', return_value=True) as send:
            self.assertEqual(dispatch.drain_queue()[0]['action'], 'woken')
            send.assert_called_once()

    def test_peer_auto_open_uses_only_target_directories(self):
        actor = ('name:frontend-worker', self.child_sid)
        target, sid = 'name:worker-b', 'worker-b'
        seats.admit(target, session_id=sid, parent='name:frontend-lead')
        self.policy(direct_peers=[[actor[0], target]], dispatch_cooldown_seconds=0)
        with patch.object(tmux, 'open_seat_window', return_value={'ok': True}) as launch:
            for state in ({}, {'project': '.', 'cwd': str(self.tmp / 'missing')}):
                session.save(sid, dict(state, sid=sid, seat=target))
                result = dispatch.dispatch(target, 'message', actor=actor, start_watcher=False)
                self.assertEqual(result['action'], 'no-window')
                launch.assert_not_called()
            for manager in ((f'dir:{self.project}', self.gov_sid), ('name:frontend-lead', self.lead_sid)):
                result = dispatch.dispatch(target, 'message', actor=manager, start_watcher=False)
                self.assertEqual(result['action'], 'launched')
                self.assertEqual(launch.call_args.kwargs['cwd'], '')
            for key in ('project', 'cwd'):
                session.save(sid, {'sid': sid, 'seat': target, key: str(self.project)})
                result = dispatch.dispatch(target, 'message', actor=actor, start_watcher=False)
                self.assertEqual(result['action'], 'launched')
                self.assertEqual(launch.call_args.kwargs['cwd'], str(self.project))
            seats.move(target, '')
            seats.admit(target, scope_=[str(self.tmp)])
            result = dispatch.dispatch(target, 'message', actor=actor, start_watcher=False)
            self.assertEqual(result['action'], 'launched')
            self.assertEqual(launch.call_args.kwargs['cwd'], str(self.tmp.resolve()))

    def test_peer_cli_replies_share_one_downstream_hop_limit(self):
        peers, log = self._setup_direct_peers()
        self.policy(dispatch_max_hops=3, dispatch_cooldown_seconds=0)
        previous = ''
        for i in range(4):
            source, sid = peers[i % 2]
            target, recipient = peers[1 - i % 2]
            cmd = ['tell', '--now'] if i % 2 else ['dispatch']
            if previous:
                cmd.extend(['--reply-to', previous])
            code, out, err = self.cli(*cmd, '--json', '--trigger=wake', target[5:], 'message',
                                      env={'ANTIGRAVITY_CONVERSATION_ID': sid})
            self.assertEqual(code, 0, err)
            result = json.loads(out)
            if not previous:
                chain = result['notice_id']
            self.assertEqual((result['direction'], result['source_seat']), ('downstream', source))
            self.assertEqual(result['chain_id'], chain)
            self.assertEqual(result['action'], 'woken' if i < 3 else 'degraded-max-hops')
            self.assertEqual(result['hops'], min(i + 1, 3))
            notice, = govern.deliver(target, session_id=recipient)
            self.assertEqual((notice['kind'], notice['from'], notice['ref']), ('dispatch', source, previous))
            self.assertEqual(notice['id'], result['notice_id'])
            previous = notice['id']
        calls = [json.loads(line)['argv'][-2:] for line in log.read_text().splitlines()]
        self.assertEqual(calls, [[peers[i][1], 'wake'] for i in (1, 0, 1)])

    def test_peer_busy_queue_and_cooldown_use_the_actual_sender(self):
        (actor, (target, sid)), log = self._setup_direct_peers()
        source = actor[0]
        self.policy(dispatch_cooldown_seconds=30)
        govern.tell(target, 'message', actor=actor, sender='name:control')
        self.assertEqual(govern.deliver(target)[0]['from'], source)
        self.ls.set_conv(sid, run_state='RUN_STATE_RUNNING')
        busy = dispatch.dispatch(target, 'first', actor=actor, start_watcher=False, now=100)
        self.assertEqual((busy['action'], busy['reason']), ('queued', 'busy'))
        queued, = store.read_json(store.state(dispatch.QUEUE_FILE), {})['items']
        self.assertEqual((queued['source_seat'], queued['seat'], queued['direction']),
                         (source, target, 'downstream'))
        self.assertEqual(queued['notice_id'], busy['notice_id'])
        self.assertFalse(log.exists())
        self.ls.set_conv(sid, run_state='RUN_STATE_IDLE')
        event, = dispatch.drain_queue(now=101)
        self.assertEqual((event['action'], event['notice_id']), ('woken', busy['notice_id']))
        self.assertEqual(json.loads(log.read_text())['argv'][-2], sid)
        self.assertEqual(dispatch._read_guard()['pair_last_wake'][f'{source}->{target}'], 101)
        second = dispatch.dispatch(target, 'second', actor=actor, source_seat='name:control',
                                   start_watcher=False, now=102)
        self.assertEqual((second['action'], second['source_seat']), ('cooldown', source))
        self.assertEqual(dispatch.queued_for(target)[0]['reason'], 'cooldown')
        self.assertEqual(dispatch.drain_queue(now=130), [])
        event, = dispatch.drain_queue(now=132)
        self.assertEqual((event['action'], event['notice_id']), ('woken', second['notice_id']))
        self.assertEqual(len(log.read_text().splitlines()), 2)
        self.assertEqual([item['from'] for item in govern.deliver(target)], [source, source])

    def test_merged_peer_wakeup_preserves_each_sender(self):
        (actor, (target, sid)), log = self._setup_direct_peers()
        other = ('name:worker-c', 'worker-c')
        seats.admit(other[0], session_id=other[1])
        self.policy(direct_peers=[[actor[0], target], [other[0], target]])
        self.ls.set_conv(sid, run_state='RUN_STATE_RUNNING')
        notices = {dispatch.dispatch(target, 'message', actor=sender, start_watcher=False,
                                     now=100)['notice_id']: sender[0] for sender in (actor, other)}
        self.ls.set_conv(sid, run_state='RUN_STATE_IDLE')
        event, = dispatch.drain_queue(now=101)
        self.assertEqual(event['action'], 'woken')
        self.assertEqual(len(log.read_text().splitlines()), 1)
        guard = dispatch._read_guard()
        for mid, source in notices.items():
            self.assertEqual(guard['woken_items'][mid]['from'], source)
            self.assertEqual(guard['pair_last_wake'][f'{source}->{target}'], 101)
        self.assertEqual({item['id']: item['from'] for item in govern.deliver(target)}, notices)

    def test_watcher_runs_without_an_inherited_seat_or_session(self):
        env = dict(os.environ, AGENT_KIT_SEAT='worker-a')
        env.update(dict.fromkeys(cli.SESSION_ENV, 'caller'))
        with patch.object(subprocess, 'Popen') as spawn:
            self.assertTrue(dispatch.ensure_watcher(env=env))
        spawn.assert_called_once()
        argv, = spawn.call_args.args
        child = spawn.call_args.kwargs['env']
        self.assertEqual(child['AGENT_KIT_DISPATCH_WATCHER'], '1')
        self.assertEqual(argv[0], sys.executable)
        self.assertNotIn('--watch-queue', argv)
        for key in (*cli.SESSION_ENV, 'AGENT_KIT_SEAT'):
            self.assertIn(key, env)
            self.assertNotIn(key, child)
        for key in ('TMUX', 'AGENT_KIT_HOME', 'ANTIGRAVITY_LS_ADDRESS', 'PATH'):
            self.assertEqual(child[key], env[key])
        # The empty queue exits immediately even with harness markers in the environment.
        result = subprocess.run(argv, env=child, cwd=self.project, capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_windowless_watcher_skips_global_ls_only_for_cli_targets(self):
        reg = seats.registry()
        for version, forbidden in (('cli-test', True), ('desktop', False)):
            env = {'AGENT_KIT_DISPATCH_WATCHER': '1', 'ANTIGRAVITY_LS_VERSION': version}
            with patch.object(antigravity_api, 'get_conversation', return_value={'runState': 'RUN_STATE_IDLE'}) as get:
                dispatch._seat_run_state_detail('name:frontend-worker', reg, env=env)
                self.assertEqual(get.call_args.kwargs['forbid_global'], forbidden)

    def test_moved_recipient_cancels_pending_peer_wakeup_without_spending_guard(self):
        (actor, (target, sid)), log = self._setup_direct_peers()
        self.ls.set_conv(sid, run_state='RUN_STATE_RUNNING')
        queued = dispatch.dispatch(target, 'message', actor=actor, start_watcher=False)
        self.assertEqual(queued['action'], 'queued')
        seats.move(target, 'name:lead-a')
        self.ls.set_conv(sid, run_state='RUN_STATE_IDLE')
        before = dispatch._read_guard()
        self.assertFalse(dispatch._notice_still_pending(target, queued['notice_id']))
        with patch.object(tmux, 'send_wakeup') as send, patch.object(dispatch, '_seat_run_state_detail') as probe:
            event, = dispatch.drain_queue()
            send.assert_not_called()
            probe.assert_not_called()
        self.assertEqual((event['action'], event['notice_id']), ('expired', queued['notice_id']))
        self.assertFalse(log.exists())
        self.assertEqual(dispatch.queue_items(), [])
        self.assertEqual(dispatch._read_guard(), before)
        self.assertEqual(govern.deliver(target, session_id=sid), [])

    def test_shared_chain_stops_before_second_target_in_one_drain(self):
        (first, second), log = self._setup_direct_peers()
        self.policy(dispatch_max_hops=1)
        for _, sid in (first, second):
            self.ls.set_conv(sid, run_state='RUN_STATE_RUNNING')
        one = dispatch.dispatch(first[0], 'task', actor=second, start_watcher=False)
        two = dispatch.dispatch(second[0], 'reply', actor=first, reply_to=one['notice_id'], start_watcher=False)
        self.assertEqual([one['action'], two['action']], ['queued', 'queued'])
        for _, sid in (first, second):
            self.ls.set_conv(sid, run_state='RUN_STATE_IDLE')
        with patch.object(dispatch, '_log_guard_warning') as warn:
            events = dispatch.drain_queue()
            warn.assert_called_once()
        self.assertEqual([e['action'] for e in events], ['woken', 'degraded-max-hops'])
        self.assertEqual(events[1]['notice_id'], two['notice_id'])
        self.assertEqual(dispatch.queue_items('degraded')[0]['notice_id'], two['notice_id'])
        self.assertEqual(json.loads(log.read_text())['argv'][-2], first[1])
        guard = dispatch._read_guard()
        self.assertEqual(guard['chains'][one['chain_id']]['hops'], 1)
        self.assertNotIn(two['notice_id'], guard['woken_items'])
        self.assertEqual(govern.deliver(second[0])[0]['id'], two['notice_id'])

    def test_mixed_group_keeps_only_chains_with_hops_left(self):
        (first, second), log = self._setup_direct_peers()
        self.policy(dispatch_max_hops=1)
        for target, actor, chain in ((first, second, 'shared'), (second, first, 'shared'), (second, first, 'other')):
            mid = govern.tell(target[0], chain, actor=actor, kind='dispatch')
            dispatch.enqueue(target[0], mid, chain, source_seat=actor[0], chain_id=chain)
        events = dispatch.drain_queue()
        self.assertEqual([x['action'] for x in events], ['woken', 'degraded-max-hops', 'woken'])
        self.assertEqual([json.loads(row)['argv'][-1] for row in log.read_text().splitlines()], ['shared', 'other'])
        self.assertEqual({c: v['hops'] for c, v in dispatch._read_guard()['chains'].items()}, {'shared': 1, 'other': 1})

    def test_pending_peer_wakeup_and_cooldown_follow_both_renames(self):
        (actor, (target, sid)), log = self._setup_direct_peers()
        self.policy(dispatch_cooldown_seconds=30)
        self.ls.set_conv(sid, run_state='RUN_STATE_RUNNING')
        pending = dispatch.dispatch(target, 'message', actor=actor, start_watcher=False, now=100)
        self.assertEqual(pending['action'], 'queued')
        dispatch._record_wakeup(['earlier'], source_seat=actor[0], target_seat=target, now=101)
        source, recipient = 'name:source', 'name:recipient'
        seats.rename(actor[0], source)
        seats.rename(target, recipient)
        self.ls.set_conv(sid, run_state='RUN_STATE_IDLE')
        self.assertEqual(dispatch.queued_for(recipient)[0]['source_seat'], source)
        self.assertEqual(dispatch.drain_queue(seat=recipient, now=102), [])
        entry, = store.read_json(store.state(dispatch.QUEUE_FILE))['items']
        self.assertEqual((entry['seat'], entry['source_seat'], entry['reason']), (recipient, source, 'cooldown'))
        self.assertFalse(log.exists())
        event, = dispatch.drain_queue(now=132)
        self.assertEqual((event['seat'], event['action'], event['notice_id']), (recipient, 'woken', pending['notice_id']))
        self.assertEqual(json.loads(log.read_text())['argv'][-2], sid)
        self.assertEqual(dispatch._read_guard()['pair_last_wake'][f'{source}->{recipient}'], 132)

    def test_internal_sender_matches_notice_queue_and_cooldown(self):
        (_, (target, sid)), _ = self._setup_direct_peers()
        self.ls.set_conv(sid, run_state='RUN_STATE_RUNNING')
        expected = [seats.governance(), 'system']
        for sender, kwargs in zip(expected, ({}, {'source_seat': 'system'})):
            result = dispatch.dispatch(target, 'message', start_watcher=False, **kwargs)
            self.assertEqual((result['action'], result['source_seat']), ('queued', sender))
        self.assertEqual([it['source_seat'] for it in dispatch.queued_for(target)], expected)
        self.ls.set_conv(sid, run_state='RUN_STATE_IDLE')
        dispatch.drain_queue(now=200)
        self.assertEqual(dispatch._read_guard()['pair_last_wake'], {f'{src}->{target}': 200 for src in expected})
        self.assertEqual([it['from'] for it in govern.deliver(target)], expected)
        # The separate tmux badge refresh also looks up governance to display the tier.
        with patch.object(dispatch, '_best_effort_sync'), patch.object(seats, 'governance', return_value='') as governance:
            result = dispatch.dispatch(target, 'message', start_watcher=False, now=201)
            governance.assert_called_once()
        self.assertEqual((result['source_seat'], result['action']), ('system', 'cooldown'))
        self.assertEqual(govern.deliver(target)[0]['from'], 'system')

    def _make_fake_agentapi(self, tmp, *, fail_if_dead=False):
        app_bin = tmp / 'app' / 'bin'
        app_bin.mkdir(parents=True, exist_ok=True)
        log_file = tmp / 'agentapi.jsonl'
        fail_flag = tmp / 'should_fail'
        script = app_bin / 'agentapi'
        body = (
            '#!/usr/bin/env python3\n'
            'import json, os, socket, sys\n'
            'from pathlib import Path\n'
            f'log = Path({str(log_file)!r})\n'
            f'fail = Path({str(fail_flag)!r})\n'
            f'check_conn = {bool(fail_if_dead)!r}\n'
            'addr = os.environ.get("ANTIGRAVITY_LS_ADDRESS", "")\n'
            'tok = os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "")\n'
            'rec = {"argv": sys.argv[1:], "addr": addr, "tok": tok}\n'
            'with log.open("a") as fh: fh.write(json.dumps(rec, ensure_ascii=False) + "\\n")\n'
            'if fail.exists():\n'
            '    sys.stderr.write("connect: connection refused\\n")\n'
            '    sys.exit(1)\n'
            'if check_conn and ":" in addr:\n'
            '    host, _, port_s = addr.rpartition(":")\n'
            '    try:\n'
            '        with socket.create_connection((host, int(port_s)), timeout=0.5):\n'
            '            pass\n'
            '    except OSError as exc:\n'
            '        sys.stderr.write(f"dial tcp {addr}: connect: connection refused ({exc})\\n")\n'
            '        sys.exit(1)\n'
            'sys.exit(0)\n'
        )
        script.write_text(body, encoding='utf-8')
        script.chmod(0o755)
        return script, log_file, fail_flag

    def test_n0087_non_tmux_unopened_window_agentapi_and_system_source(self):
        """N-0087 (1a/1b/1c/1d):
        - (1a) Non-tmux on_turn_finished triggers ensure_watcher when queued_for(seat) is non-empty and agentapi exists.
        - (1b) Inside tmux when target has NO window (not win), use_agentapi=True wakes directly in both
          _attempt_wakeup and drain_queue; use_agentapi=False still returns no-window.
        - (1c) govern.add('escalate', ...) outside tmux still wakes upstream via agentapi.
        - (1d) dispatch(..., source_seat='system') uses system sender & cooldown bucket without polluting CEO cooldown."""
        from unittest import mock
        tmp = Path(tempfile.mkdtemp(prefix='ak-n0087-1-'))
        self.addCleanup(lambda: __import__('shutil').rmtree(tmp, ignore_errors=True))
        fake_agentapi, log_file, _ = self._make_fake_agentapi(tmp)

        gov_seat = f'dir:{self.project}'
        lead = 'name:frontend-lead'
        self.ls.set_conv(self.gov_sid, title='CEO', run_state='RUN_STATE_IDLE')
        self.ls.set_conv(self.lead_sid, title='Frontend Lead', run_state='RUN_STATE_IDLE')
        os.environ.pop('AGENT_KIT_DISABLE_AGENTAPI', None)
        os.environ['AGENT_KIT_AGENTAPI_CMD'] = str(fake_agentapi)

        # (1b) Inside tmux, NO tmux window opened for CEO at all: use_agentapi=True wakes directly!
        base_t = time.time() - 600.0
        iid1 = govern.add('proposal', '[policy] unopened-win agentapi', lead, str(self.project),
                          session=self.lead_sid, target='global')
        res1 = dispatch.wake_upstream(iid1, source_seat=lead, env=os.environ, start_watcher=False, now=base_t)
        self.assertEqual(res1['action'], 'woken')
        self.assertEqual(res1.get('transport'), 'agentapi')

        # (1b) Inside tmux, NO tmux window opened, busy -> queued -> becomes idle -> drain_queue wakes via agentapi!
        self.ls.set_conv(self.gov_sid, title='CEO', run_state='RUN_STATE_RUNNING')
        iid2 = govern.add('proposal', '[policy] unopened-win drain', lead, str(self.project),
                          session=self.lead_sid, target='global')
        res2 = dispatch.wake_upstream(iid2, source_seat=lead, env=os.environ, start_watcher=False, now=base_t + 60.0)
        self.assertEqual(res2['action'], 'queued')
        self.ls.set_conv(self.gov_sid, title='CEO', run_state='RUN_STATE_IDLE')
        drained = dispatch.drain_queue(env=os.environ, now=base_t + 70.0)
        self.assertEqual(len(drained), 1)
        self.assertEqual(drained[0]['action'], 'woken')

        # (1b) With agentapi disabled and no window, still returns no-window.
        os.environ['AGENT_KIT_DISABLE_AGENTAPI'] = '1'
        iid3 = govern.add('proposal', '[policy] no-agentapi no-win', lead, str(self.project),
                          session=self.lead_sid, target='global')
        res3 = dispatch.wake_upstream(iid3, source_seat=lead, env=os.environ, start_watcher=False, now=base_t + 120.0)
        self.assertEqual(res3['action'], 'no-window')
        os.environ.pop('AGENT_KIT_DISABLE_AGENTAPI', None)

        # (1d) source_seat='system' uses sender='system' and does NOT collide with CEO -> lead cooldown!
        sys_res = dispatch.dispatch(
            lead, 'daily system reminder', actor=None, source_seat='system',
            auto_open=False, start_watcher=False, env=os.environ, now=base_t + 200.0,
        )
        self.assertEqual(sys_res['action'], 'woken')
        box = store.read_json(govern.seatbox(lead), {})
        sys_item = next(x for x in box['items'] if x['id'] == sys_res['notice_id'])
        self.assertEqual(sys_item.get('from'), 'system')
        # Immediate CEO dispatch (5s later, well inside 30s cooldown) is NOT throttled by system's cooldown!
        ceo_res = dispatch.dispatch(
            lead, 'urgent ceo task', actor=(gov_seat, self.gov_sid),
            auto_open=False, start_watcher=False, env=os.environ, now=base_t + 205.0,
        )
        self.assertEqual(ceo_res['action'], 'woken')

        # (1a) Outside tmux, on_turn_finished triggers ensure_watcher when seat has queued wakeups and agentapi exists.
        no_tmux_env = {k: v for k, v in os.environ.items() if k != 'TMUX'}
        dispatch.enqueue(lead, 'N-9999', 'test trigger', session_id=self.lead_sid, reason='busy')
        with mock.patch.object(dispatch, 'ensure_watcher', return_value=True) as mock_watch:
            dispatch.on_turn_finished(lead, env=no_tmux_env)
            mock_watch.assert_called_once()

        # (1c) Outside tmux, govern.add('escalate', ...) invokes _wake_blocking -> wakes upstream via agentapi!
        saved_tmux = os.environ.pop('TMUX', None)
        try:
            before_calls = len(log_file.read_text().splitlines()) if log_file.exists() else 0
            esc_id = govern.add('admit', 'blocking seat admit outside tmux', lead, str(self.project), session=self.lead_sid, target='global')
            after_calls = len(log_file.read_text().splitlines()) if log_file.exists() else 0
            self.assertGreater(after_calls, before_calls)
            last_call = json.loads(log_file.read_text().splitlines()[-1])
            self.assertIn(esc_id, last_call['argv'][3])
            self.assertEqual(last_call['argv'][2], self.gov_sid)
        finally:
            if saved_tmux is not None:
                os.environ['TMUX'] = saved_tmux

    def test_n0087_daily_todo_waiting_filter_aggregation_brief_and_inbox_dedupe(self):
        """N-0087 (2a/2b/2c & 3a/3b/3c):
        - todo.check_all exposes waiting=bool(it.get('waiting')).
        - daily.run aggregates due/changed non-waiting todos into 1 system dispatch per seat per day,
          never wakes waiting: user items, and dedupes via state/daily-wakeup.json.
        - brief_reader wakes journal seat once with review+digest (no duplicate govern.tell notice).
        - unapproved / selfcheck / confirm wake upstream only when new or content/fingerprint changed,
          preserving govern.confirm_needed and govern.digest return signatures."""
        from agentkit import daily, journal, memory, todo as todo_mod
        from unittest import mock

        tmp = Path(tempfile.mkdtemp(prefix='ak-n0087-2-'))
        self.addCleanup(lambda: __import__('shutil').rmtree(tmp, ignore_errors=True))
        fake_agentapi, log_file, _ = self._make_fake_agentapi(tmp)
        os.environ.pop('AGENT_KIT_DISABLE_AGENTAPI', None)
        os.environ['AGENT_KIT_AGENTAPI_CMD'] = str(fake_agentapi)
        os.environ.pop('TMUX', None)  # simulate launchd outside tmux!

        gov_seat = f'dir:{self.project}'
        lead = 'name:frontend-lead'
        wait_seat = 'name:wait-worker'
        journal_seat = 'name:journal-reviewer'
        wait_sid = '44444444-4444-4444-4444-444444444444'
        journal_sid = '55555555-5555-5555-5555-555555555555'
        seats.admit(wait_seat, 'waiting worker', session_id=wait_sid)
        seats.admit(journal_seat, 'daily journal reviewer', session_id=journal_sid, tags_=['journal', 'readonly'])

        for sid, title in (
            (self.gov_sid, 'CEO'),
            (self.lead_sid, 'Frontend Lead'),
            (wait_sid, 'Waiting Worker'),
            (journal_sid, 'Journal Reviewer'),
        ):
            self.ls.set_conv(sid, title=title, run_state='RUN_STATE_IDLE')

        # 2(a/b/c): lead has 2 actionable items (due + changed) AND 1 waiting: user due item;
        # wait_seat has ONLY a waiting: user due item (must NOT be woken!).
        todo_mod.approve('echo changed-now')
        todo_mod.file_of(lead).write_text(
            '- [ ] Renew TLS cert\n  due: 2020-01-01\n'
            '- [ ] Build status changed\n  verify: echo changed-now\n  open-if: still-pending\n'
            '- [ ] Waiting for boss\n  due: 2020-01-01\n  waiting: user\n'
            '- [ ] Unapproved check\n  verify: echo needs-approval\n'
        )
        todo_mod.file_of(wait_seat).write_text(
            '- [ ] Blocked on human decision\n  due: 2020-01-01\n  waiting: user\n'
        )

        # Verify todo.check_all() exposes waiting bool accurately.
        checked_rows = todo_mod.check_all()
        by_title = {r['title']: r for r in checked_rows}
        self.assertIs(by_title['Renew TLS cert']['waiting'], False)
        self.assertIs(by_title['Build status changed']['waiting'], False)
        self.assertIs(by_title['Waiting for boss']['waiting'], True)
        self.assertIs(by_title['Blocked on human decision']['waiting'], True)

        # Verify return signatures of govern.digest and govern.confirm_needed remain compatible.
        self.assertIsInstance(govern.digest(), str)
        domain_id = seats.registry()['seats'][lead]['leads_domain']
        rule_file = memory.domain_dir(domain_id) / 'check-confirm.md'
        rule_file.parent.mkdir(parents=True, exist_ok=True)
        rule_file.write_text(
            '---\nname: dom-confirm-rule\ndescription: test rule\nwhen:\n  event: shell\n  pattern: zzz\naction: remind\n---\nno\n'
        )
        pol = config.policy()
        pol['confirm_new_rules'] = True
        store.write_json(store.path('policy.json'), pol)
        config._cache.clear()
        self.assertIsInstance(govern.confirm_needed(rule_file), list)

        # Run daily.run() #1
        with mock.patch.object(dispatch, 'ensure_watcher', return_value=True):
            daily.run()

        # Check lead received EXACTLY ONE aggregated daily-todo dispatch (not 2, and excludes waiting: user).
        lead_box = store.read_json(govern.seatbox(lead), {}).get('items', [])
        self.assertEqual(len(lead_box), 1)
        self.assertEqual(lead_box[0].get('from'), 'system')
        self.assertIn('Renew TLS cert', lead_box[0]['text'])
        self.assertIn('Build status changed', lead_box[0]['text'])
        self.assertNotIn('Waiting for boss', lead_box[0]['text'])

        # Check wait_seat received ZERO notices/wakeups!
        wait_box = store.read_json(govern.seatbox(wait_seat), {}).get('items', [])
        self.assertEqual(wait_box, [])

        # Check journal seat received EXACTLY ONE brief notice (no duplicate tell!) covering review + digest.
        journal_box = store.read_json(govern.seatbox(journal_seat), {}).get('items', [])
        self.assertEqual(len(journal_box), 1)
        self.assertEqual(journal_box[0].get('from'), 'system')

        # Check state/daily-wakeup.json recorded todo, brief, and inbox entries.
        dw = store.read_json(store.state('daily-wakeup.json'), {})
        self.assertIn(f"daily-todo:{store.today()}:{lead}", dw.get('todo', {}))
        self.assertNotIn(f"daily-todo:{store.today()}:{wait_seat}", dw.get('todo', {}))
        self.assertIn(journal_seat, dw.get('brief', {}))
        unapproved_item = next(x for x in govern.open_items() if x['kind'] == 'unapproved')
        self.assertIn(unapproved_item['id'], dw.get('inbox', {}))
        pending, = [q for q in dispatch.queued_for(gov_seat) if q['item_id'] == unapproved_item['id']]
        self.assertEqual(pending['reason'], 'daily_debounce')
        dispatch.drain_queue(now=pending['not_before'])

        calls_after_run1 = [json.loads(line) for line in log_file.read_text().splitlines()]
        woken_sids = {c['argv'][2] for c in calls_after_run1}
        self.assertIn(self.lead_sid, woken_sids)
        self.assertIn(journal_sid, woken_sids)
        self.assertIn(self.gov_sid, woken_sids)
        self.assertNotIn(wait_sid, woken_sids)

        # Run daily.run() #2 with NO changes -> deduped! ZERO additional notices or agentapi calls!
        with mock.patch.object(dispatch, 'ensure_watcher', return_value=True):
            daily.run()
        self.assertEqual(len(store.read_json(govern.seatbox(lead), {}).get('items', [])), 1)
        self.assertEqual(len(store.read_json(govern.seatbox(journal_seat), {}).get('items', [])), 1)
        calls_after_run2 = [json.loads(line) for line in log_file.read_text().splitlines()]
        self.assertEqual(len(calls_after_run2), len(calls_after_run1))

        # Mutate unapproved command list (fingerprint changes on the SAME open inbox item ID) -> wakes again!
        todo_mod.file_of(lead).write_text(
            todo_mod.file_of(lead).read_text() + '- [ ] Second unapproved\n  verify: echo second-unapproved\n'
        )
        # Clear the pair cooldown to isolate the new fingerprint's debounce deadline.
        with store.update_json(store.state(dispatch.GUARD_FILE), within=store.state()) as g:
            g['pair_last_wake'] = {}
        with mock.patch.object(dispatch, 'ensure_watcher', return_value=True):
            daily.run()
        pending, = [q for q in dispatch.queued_for(gov_seat) if q['item_id'] == unapproved_item['id']]
        dispatch.drain_queue(now=pending['not_before'])
        calls_after_run3 = [json.loads(line) for line in log_file.read_text().splitlines()]
        self.assertGreater(len(calls_after_run3), len(calls_after_run2))
        self.assertTrue(any(unapproved_item['id'] in c['argv'][3] for c in calls_after_run3[len(calls_after_run2):]))

    def test_n0087_ls_offline_anti_spin_protection(self):
        """N-0087 (4): When LS is offline/unreachable (dead cached port / connection refused) and no fallback
        tmux window exists, dispatch and wake_upstream degrade to passive on-disk notice/inbox without
        enqueueing or spawning watch_queue; drain_queue also degrades offline items cleanly."""
        from unittest import mock

        tmp = Path(tempfile.mkdtemp(prefix='ak-n0087-4-'))
        self.addCleanup(lambda: __import__('shutil').rmtree(tmp, ignore_errors=True))
        fake_agentapi, _, _ = self._make_fake_agentapi(tmp, fail_if_dead=True)

        # Simulate launchd outside tmux with a dead stale LS port cached in state/antigravity-ls.json.
        antigravity_api.record_ls_env({
            'ANTIGRAVITY_LS_ADDRESS': '127.0.0.1:1',
            'ANTIGRAVITY_CSRF_TOKEN': 'stale-dead-token',
        })
        offline_env = {
            k: v for k, v in os.environ.items()
            if k not in ('TMUX', 'ANTIGRAVITY_LS_ADDRESS', 'ANTIGRAVITY_CSRF_TOKEN', 'AGENT_KIT_DISABLE_AGENTAPI')
        }
        offline_env['AGENT_KIT_AGENTAPI_CMD'] = str(fake_agentapi)

        lead = 'name:frontend-lead'
        with mock.patch.object(dispatch, 'ensure_watcher', return_value=True) as mock_watch:
            res = dispatch.dispatch(
                lead, 'launchd daily notice while LS offline', actor=None,
                source_seat='system', auto_open=False, start_watcher=True, env=offline_env,
            )
            self.assertEqual(res['action'], 'ls-offline')
            self.assertEqual(res['queue_id'], '')
            self.assertEqual(dispatch.queue_items('queued'), [])
            mock_watch.assert_not_called()

        # Notice is still durably saved on disk in lead's seatbox!
        box = store.read_json(govern.seatbox(lead), {}).get('items', [])
        self.assertTrue(any(x['id'] == res['notice_id'] for x in box))

        # Upstream wakeup while LS is offline and no tmux fallback also degrades cleanly.
        iid = govern.add('unapproved', 'offline unapproved check', lead, str(self.project))
        with mock.patch.object(dispatch, 'ensure_watcher', return_value=True) as mock_watch:
            up = dispatch.wake_upstream(iid, source_seat='system', auto_open=False, start_watcher=True, env=offline_env)
            self.assertEqual(up['action'], 'ls-offline')
            self.assertEqual(dispatch.queue_items('queued'), [])
            mock_watch.assert_not_called()

        # Pre-existing queued item drains to degraded/ls_offline rather than spinning forever.
        dispatch.enqueue(lead, res['notice_id'], 'queued before LS died', session_id=self.lead_sid, reason='busy')
        drained = dispatch.drain_queue(env=offline_env)
        self.assertEqual(len(drained), 1)
        self.assertEqual(drained[0]['action'], 'ls-offline')
        self.assertEqual(dispatch.queue_items('queued'), [])


    def test_n0092_shared_ls_bg_task_reattribution_external_cid_and_unopened_owner(self):
        """N-0092 (1a/1c): Shared-LS child tasks under CEO's pane are re-attributed by
        ANTIGRAVITY_CONVERSATION_ID to their true owner seat (even when owner has no open tmux window),
        removed from CEO, and unregistered external CIDs are dropped from CEO."""
        from unittest import mock

        gov_seat = f'dir:{self.project}'
        lead = 'name:frontend-lead'
        reg = seats.registry()
        # Open ONLY CEO's tmux window (frontend-lead has NO open tmux window!).
        opened_gov = tmux.open_seat_window(gov_seat, reg, session_id=self.gov_sid, focus=True, env=os.environ)
        gov_pane = opened_gov['pane_id']
        st = json.loads(self.tmux_state.read_text())
        for w in st['windows']:
            if w['pane_id'] == gov_pane:
                w['pane_pid'] = '7000'
        self.tmux_state.write_text(json.dumps(st, ensure_ascii=False))

        # Both CEO and frontend-lead are RUN_STATE_IDLE on LS, with completed turns.
        self.ls.set_conv(self.gov_sid, title='CEO', summary='CEO finished', run_state='RUN_STATE_IDLE')
        self.ls.set_conv(self.lead_sid, title='Frontend Lead', summary='Lead finished', run_state='RUN_STATE_IDLE')

        ext_sid = '99999999-9999-9999-9999-999999999999'
        proc_table = (
            {
                '7000': {'pid': '7000', 'ppid': '1', 'stat': 'S', 'args': '-zsh'},
                '7001': {'pid': '7001', 'ppid': '7000', 'stat': 'S+', 'args': f'agy --conversation {self.gov_sid}'},
                '7002': {'pid': '7002', 'ppid': '7001', 'stat': 'S', 'args': 'gh run watch 12345 --exit-status'},
                '7003': {'pid': '7003', 'ppid': '7001', 'stat': 'S', 'args': 'python3 external_job.py'},
            },
            {
                '1': ['7000'],
                '7000': ['7001'],
                '7001': ['7002', '7003'],
            },
        )
        cid_map = {
            '7002': self.lead_sid,  # belongs to frontend-lead (who has NO open tmux window!)
            '7003': ext_sid,        # unregistered external session UUID
        }
        with mock.patch.object(tmux, '_process_table', return_value=proc_table), \
                mock.patch.object(tmux, 'read_pid_conversation_ids', return_value=cid_map) as mock_cids, \
                mock.patch.object(tmux, 'ls_listener_pids', return_value={'7001'}) as mock_lsof:
            snap = antigravity_api.collect_org_snapshot(env=os.environ, include_tmux=True)
            mock_cids.assert_called_once()
            # All candidates had CIDs -> lsof was NOT even needed!
            mock_lsof.assert_not_called()

        rows = {r['id']: r for r in snap['seats']}
        # CEO has ZERO bg_tasks and stays 'done' (no false running!).
        self.assertEqual(rows[gov_seat]['bg_tasks'], [])
        self.assertEqual(rows[gov_seat]['status'], 'done')
        # frontend-lead receives gh run watch even without an open tmux window and shows 'running'!
        self.assertEqual(rows[lead]['status'], 'running')
        self.assertTrue(any('gh run watch' in t for t in rows[lead]['bg_tasks']))
        # Unregistered external CID task is dropped from CEO AND not leaked to any seat.
        for r in snap['seats']:
            self.assertFalse(any('external_job.py' in t for t in r['bg_tasks']))

    def test_n0092_sip_fallback_normal_window_kept_vs_shared_ls_host_guarded(self):
        """N-0092 (2b): macOS SIP binary (CID=None):
        - Normal non-shared-LS window keeps its pane_pid ssh task (never falsely killed).
        - Shared-LS host window (holding LS port or having foreign CID in tree) drops unknown-CID tasks
          when host is NOT RUN_STATE_RUNNING, and keeps them when host IS RUN_STATE_RUNNING."""
        from unittest import mock

        gov_seat = f'dir:{self.project}'
        lead = 'name:frontend-lead'
        reg = seats.registry()
        opened_gov = tmux.open_seat_window(gov_seat, reg, session_id=self.gov_sid, focus=True, env=os.environ)
        opened_lead = tmux.open_seat_window(lead, reg, session_id=self.lead_sid, focus=False, env=os.environ)
        st = json.loads(self.tmux_state.read_text())
        for w in st['windows']:
            if w['pane_id'] == opened_gov['pane_id']:
                w['pane_pid'] = '8000'
            elif w['pane_id'] == opened_lead['pane_id']:
                w['pane_pid'] = '9000'
        self.tmux_state.write_text(json.dumps(st, ensure_ascii=False))

        self.ls.set_conv(self.gov_sid, title='CEO', summary='CEO idle', run_state='RUN_STATE_IDLE')
        self.ls.set_conv(self.lead_sid, title='Frontend Lead', summary='Lead idle', run_state='RUN_STATE_IDLE')

        proc_table = (
            {
                # Shared-LS host pane (CEO): agy pid 8001 holds LS port, has SIP ssh child 8002 (CID=None)
                '8000': {'pid': '8000', 'ppid': '1', 'stat': 'S', 'args': '-zsh'},
                '8001': {'pid': '8001', 'ppid': '8000', 'stat': 'S+', 'args': f'agy --conversation {self.gov_sid}'},
                '8002': {'pid': '8002', 'ppid': '8001', 'stat': 'S', 'args': '/usr/bin/ssh build-host remote-task'},
                # Normal non-shared-LS pane (lead): agy pid 9001 does NOT hold LS port, has SIP ssh child 9002 (CID=None)
                '9000': {'pid': '9000', 'ppid': '1', 'stat': 'S', 'args': '-zsh'},
                '9001': {'pid': '9001', 'ppid': '9000', 'stat': 'S+', 'args': f'agy --conversation {self.lead_sid}'},
                '9002': {'pid': '9002', 'ppid': '9001', 'stat': 'S', 'args': '/usr/bin/ssh build-host build-job'},
            },
            {
                '1': ['8000', '9000'],
                '8000': ['8001'],
                '8001': ['8002'],
                '9000': ['9001'],
                '9001': ['9002'],
            },
        )
        # Neither SIP ssh exposes CID.
        with mock.patch.object(tmux, '_process_table', return_value=proc_table), \
                mock.patch.object(tmux, 'read_pid_conversation_ids', return_value={}), \
                mock.patch.object(tmux, 'ls_listener_pids', return_value={'8001'}):
            snap_idle = antigravity_api.collect_org_snapshot(env=os.environ, include_tmux=True)
        rows_idle = {r['id']: r for r in snap_idle['seats']}
        # Shared-LS host (CEO, IDLE): unknown-CID SIP task dropped -> stays 'done'!
        self.assertEqual(rows_idle[gov_seat]['bg_tasks'], [])
        self.assertEqual(rows_idle[gov_seat]['status'], 'done')
        # Normal non-shared-LS window (lead): SIP ssh task KEPT -> 'running'!
        self.assertEqual(rows_idle[lead]['status'], 'running')
        self.assertTrue(any('ssh build-host build-job' in t for t in rows_idle[lead]['bg_tasks']))

        # When shared-LS host (CEO) IS actively RUN_STATE_RUNNING, its unknown-CID task is kept.
        self.ls.set_conv(self.gov_sid, title='CEO', summary='CEO working', run_state='RUN_STATE_RUNNING')
        with mock.patch.object(tmux, '_process_table', return_value=proc_table), \
                mock.patch.object(tmux, 'read_pid_conversation_ids', return_value={}), \
                mock.patch.object(tmux, 'ls_listener_pids', return_value={'8001'}):
            snap_busy = antigravity_api.collect_org_snapshot(env=os.environ, include_tmux=True)
        rows_busy = {r['id']: r for r in snap_busy['seats']}
        self.assertEqual(rows_busy[gov_seat]['status'], 'running')
        self.assertTrue(any('ssh build-host remote-task' in t for t in rows_busy[gov_seat]['bg_tasks']))

    def test_n0092_ancestor_wrapper_cid_inheritance_and_zero_syscall_fast_path(self):
        """N-0092 (1a/2a):
        - When pane has NO candidate bg tasks, extract_bg_tasks(..., include_meta=True) makes 0 CID calls.
        - When a SIP binary (CID=None) is spawned by a non-infra ancestor wrapper (e.g. zsh -c) inside the
          same pane subtree whose env carries ANTIGRAVITY_CONVERSATION_ID, the child inherits the wrapper's CID."""
        from unittest import mock

        # Zero-candidate fast path: only bare shell + agy + infra MCP -> 0 read_cids calls!
        idle_by_pid = {
            '100': {'pid': '100', 'ppid': '1', 'stat': 'S', 'args': '-zsh'},
            '101': {'pid': '101', 'ppid': '100', 'stat': 'S+', 'args': 'agy'},
            '102': {'pid': '102', 'ppid': '101', 'stat': 'S', 'args': 'node /app/sidecars/org_pane/mcp_server.mjs'},
        }
        idle_by_ppid = {'1': ['100'], '100': ['101'], '101': ['102']}
        spy = mock.MagicMock(return_value={})
        self.assertEqual(tmux.extract_bg_tasks('100', idle_by_pid, idle_by_ppid, include_meta=True, read_cids=spy), [])
        spy.assert_not_called()

        # Ancestor wrapper inheritance: agy(201) -> zsh -c(202, has lead_sid) -> /usr/bin/ssh(203, SIP CID=None)
        by_pid = {
            '200': {'pid': '200', 'ppid': '1', 'stat': 'S', 'args': '-zsh'},
            '201': {'pid': '201', 'ppid': '200', 'stat': 'S+', 'args': f'agy --conversation {self.gov_sid}'},
            '202': {'pid': '202', 'ppid': '201', 'stat': 'S', 'args': 'zsh -c ssh build-host run-tests'},
            '203': {'pid': '203', 'ppid': '202', 'stat': 'S', 'args': '/usr/bin/ssh build-host run-tests'},
        }
        by_ppid = {'1': ['200'], '200': ['201'], '201': ['202'], '202': ['203']}
        queried = []

        def fake_reader(pids):
            queried.append(list(pids))
            return {'202': self.lead_sid}  # 203 is SIP (absent), wrapper 202 has lead_sid!

        recs = tmux.extract_bg_tasks('200', by_pid, by_ppid, include_meta=True, read_cids=fake_reader)
        self.assertEqual(len(queried), 1)
        self.assertIn('203', queried[0])
        self.assertIn('202', queried[0])
        self.assertNotIn('201', queried[0])  # never crosses above root_pid into agy!
        self.assertEqual(len(recs), 1)
        self.assertEqual(recs[0]['pid'], '203')
        self.assertEqual(recs[0]['cid'], self.lead_sid.lower())
        self.assertIn('ssh build-host run-tests', recs[0]['label'])

    def test_n0092_privacy_never_leaks_csrf_or_raw_env(self):
        """N-0092 (1b): read_pid_conversation_ids extracts ONLY the UUID via narrow regex and discards raw env;
        ANTIGRAVITY_CSRF_TOKEN and arbitrary env secrets never appear in return value or org snapshot."""
        from unittest import mock

        fake_ps_stdout = (
            f"  4242 gh run watch 999 ANTIGRAVITY_CSRF_TOKEN=super-secret-csrf-token-999 "
            f"AWS_SECRET_ACCESS_KEY=topsecret-aws-key "
            f"ANTIGRAVITY_CONVERSATION_ID={self.lead_sid.upper()} PATH=/usr/bin\n"
            f"  4243 /usr/bin/ssh build-host ANTIGRAVITY_CSRF_TOKEN=another-secret-token\n"
        )
        fake_cp = mock.Mock(returncode=0, stdout=fake_ps_stdout)
        with mock.patch.object(tmux.sys, 'platform', 'darwin'), \
                mock.patch.object(tmux.subprocess, 'run', return_value=fake_cp) as mock_run:
            cids = tmux.read_pid_conversation_ids(['4242', '4243'])
            mock_run.assert_called_once()
            argv = mock_run.call_args[0][0]
            self.assertEqual(argv[:5], ['ps', 'eww', '-o', 'pid=', '-o'])
            self.assertEqual(argv[-2:], ['-p', '4242,4243'])

        self.assertEqual(cids, {'4242': self.lead_sid.lower()})
        dumped = json.dumps(cids)
        self.assertNotIn('super-secret-csrf-token-999', dumped)
        self.assertNotIn('topsecret-aws-key', dumped)
        self.assertNotIn('ANTIGRAVITY_CSRF_TOKEN', dumped)


    def test_n0096_self_todo_eligibility_priority_hook_guards_and_cancel_reset(self):
        """N-0096 (1a/1b/1c/1d):
        - todo.eligible_self_todos excludes waiting/after/verify (never runs verify) and future/invalid due,
          prioritizing due <= today before plain items.
        - hook.py on_turn_stop outside tmux with todo.md present skips self_todo on question_in_flight,
          background_wait, empty reply, or stop-block, and schedules 1 self_todo on normal finish without
          writing to inbox.json.
        - on_user_turn cancels queued self_todo and resets consecutive streak on real user / external turn,
          while preserving streak on self_todo's own wakeup."""
        from agentkit import hook, session, todo as todo_mod
        from unittest import mock

        tmp = Path(tempfile.mkdtemp(prefix='ak-n0096-1-'))
        self.addCleanup(lambda: __import__('shutil').rmtree(tmp, ignore_errors=True))
        fake_agentapi, _, _ = self._make_fake_agentapi(tmp)
        os.environ.pop('AGENT_KIT_DISABLE_AGENTAPI', None)
        os.environ['AGENT_KIT_AGENTAPI_CMD'] = str(fake_agentapi)
        os.environ.pop('TMUX', None)  # non-tmux first run!

        lead = 'name:frontend-lead'
        self.ls.set_conv(self.lead_sid, title='Frontend Lead', run_state='RUN_STATE_IDLE')
        todo_mod.file_of(lead).write_text(
            '- [ ] Waiting on human\n  waiting: user\n'
            '- [ ] Depends on another job\n  after: upstream deploy\n'
            '- [ ] Has verify command\n  verify: echo should-never-run\n'
            '- [ ] Future due task\n  due: 2099-12-31\n'
            '- [ ] Plain task first\n'
            '- [ ] Overdue task high priority\n  due: 2020-01-01\n'
        )
        with mock.patch.object(todo_mod, 'run_verify', side_effect=AssertionError('verify must never run in hook')):
            eligible = todo_mod.eligible_self_todos(lead, today='2026-12-10')
        self.assertEqual([x['title'] for x in eligible], ['Overdue task high priority', 'Plain task first'])

        tr = self.home() / 'brain' / self.lead_sid / '.system_generated' / 'logs' / 'transcript.jsonl'
        tr.parent.mkdir(parents=True, exist_ok=True)
        # Seed session state bound to lead.
        s = session.load(self.lead_sid)
        s.update(sid=self.lead_sid, seat=lead, prompt='hi', last_user_input='hi')
        session.save(self.lead_sid, s)

        def write_reply(text):
            tr.write_text(json.dumps({
                'type': 'PLANNER_RESPONSE', 'stepId': 'st-1', 'text': text,
            }) + '\n', encoding='utf-8')

        # 1a: question_in_flight / background_wait / empty reply must NOT schedule self_todo.
        with mock.patch.object(dispatch, 'ensure_watcher', return_value=True):
            for mut, reply_txt in (
                ({'question_in_flight': True, 'background_wait': False}, 'Waiting for your choice.'),
                ({'question_in_flight': False, 'background_wait': True}, 'Waiting on background job.'),
                ({'question_in_flight': False, 'background_wait': False}, ''),
            ):
                s = session.load(self.lead_sid)
                s.update(mut)
                session.save(self.lead_sid, s)
                write_reply(reply_txt)
                hook.handle('antigravity', {
                    'hookEventName': 'Stop', 'conversationId': self.lead_sid,
                    'cwd': str(self.project), 'transcriptPath': str(tr),
                })
                self.assertEqual([q for q in dispatch.queue_items('queued') if q.get('direction') == 'self_todo'], [])

            # Normal turn finish outside tmux (with todo.md present, no prior dispatch-queue.json!) schedules 1 self_todo.
            s = session.load(self.lead_sid)
            s.update(question_in_flight=False, background_wait=False)
            session.save(self.lead_sid, s)
            write_reply('All done cleanly.')
            hook.handle('antigravity', {
                'hookEventName': 'Stop', 'conversationId': self.lead_sid,
                'cwd': str(self.project), 'transcriptPath': str(tr),
            })

        queued = [q for q in dispatch.queue_items('queued') if q.get('direction') == 'self_todo']
        self.assertEqual(len(queued), 1)
        self.assertEqual(queued[0]['todo_title'], 'Overdue task high priority')
        self.assertIn('【空闲待办接力】', queued[0]['trigger'])
        self.assertIn('research', queued[0]['trigger'])
        self.assertIn('branch', queued[0]['trigger'])
        self.assertIn('todo.md', queued[0]['trigger'])
        # ZERO fake N-xxxx notices written to seat inbox.json!
        self.assertEqual(store.read_json(govern.seatbox(lead), {}).get('items', []), [])

        # 1c: Simulate self_todo wakeup -> streak stays intact; then real user turn -> cancels & resets streak to 0!
        dispatch._record_self_todo_wakeup(lead, 'self-todo:2026-12-10:k1', 'Overdue task high priority')
        self.assertEqual(dispatch._read_self_todo_guard()['consecutive'].get(lead), 1)
        # Self-todo's own wakeup arrives via PreInvocation (invocationNum=0, stale lastUserInput, kind='self_todo').
        dispatch.record_external_wakeup(self.lead_sid, queued[0]['trigger'], ref=queued[0]['guard_key'], kind='self_todo')
        hook.handle('antigravity', {
            'hookEventName': 'PreInvocation', 'conversationId': self.lead_sid,
            'cwd': str(self.project), 'invocationNum': 0, 'lastUserInput': 'hi', 'transcriptPath': str(tr),
        })
        self.assertEqual(dispatch._read_self_todo_guard()['consecutive'].get(lead), 1)

        # Real user prompt arrives -> cancels queued self_todo AND resets streak to 0!
        hook.handle('antigravity', {
            'hookEventName': 'PreInvocation', 'conversationId': self.lead_sid,
            'cwd': str(self.project), 'invocationNum': 0, 'lastUserInput': 'new real user task', 'transcriptPath': str(tr),
        })
        self.assertEqual([q for q in dispatch.queue_items('queued') if q.get('direction') == 'self_todo'], [])
        self.assertEqual(dispatch._read_self_todo_guard()['consecutive'].get(lead), 0)

    def test_n0096_self_todo_pitfalls_dedupe_yield_stale_bg_cap_policy_and_no_tmux_fallback(self):
        """N-0096 (2a/2b/2c/2d/2e/2f):
        - (2a) enqueue dedupes by guard_key and caps queued self_todo at 1 per seat.
        - (2b) external queued message cancels/yields self_todo (never mixed); stale todo cancels on re-verify;
          live bg_tasks blocks sending without degrading.
        - (2c) self-todo-guard.json enforces 1x/day per todo and max 3 consecutive independent of max_hops.
        - (2d) policy self_todo_idle_seconds=0 disables globally; self_todo_except_seats excludes seat.
        - (2e) agentapi failure / LS offline marks degraded and NEVER falls back to tmux.send_wakeup."""
        from agentkit import todo as todo_mod
        from unittest import mock

        tmp = Path(tempfile.mkdtemp(prefix='ak-n0096-2-'))
        self.addCleanup(lambda: __import__('shutil').rmtree(tmp, ignore_errors=True))
        fake_agentapi, log_file, fail_flag = self._make_fake_agentapi(tmp)
        os.environ.pop('AGENT_KIT_DISABLE_AGENTAPI', None)
        os.environ['AGENT_KIT_AGENTAPI_CMD'] = str(fake_agentapi)

        lead = 'name:frontend-lead'
        reg = seats.registry()
        opened = tmux.open_seat_window(lead, reg, session_id=self.lead_sid, focus=False, env=os.environ)
        self.ls.set_conv(self.lead_sid, title='Frontend Lead', run_state='RUN_STATE_IDLE')
        todo_mod.file_of(lead).write_text(
            '- [ ] Task Alpha\n'
            '- [ ] Task Beta\n'
            '- [ ] Task Gamma\n'
            '- [ ] Task Delta\n'
        )
        base_t = 1_820_000_000.0

        # (2a) Repeated schedule_self_todo keeps at most 1 queued self_todo per seat (updates in place).
        r1 = dispatch.schedule_self_todo(lead, session_id=self.lead_sid, env=os.environ, start_watcher=False, now=base_t)
        r2 = dispatch.schedule_self_todo(lead, session_id=self.lead_sid, env=os.environ, start_watcher=False, now=base_t + 5)
        self.assertEqual(r1['action'], 'queued')
        self.assertEqual(r1['queue_id'], r2['queue_id'])
        self.assertEqual(len([q for q in dispatch.queue_items('queued') if q.get('direction') == 'self_todo']), 1)

        # Before 60s idle buffer elapses, drain_queue does NOT send.
        self.assertEqual(dispatch.drain_queue(env=os.environ, now=base_t + 30.0), [])

        # (2b) Live bg_tasks holds self_todo without sending.
        with mock.patch.object(dispatch, '_live_bg_tasks_for_seats', return_value={lead: ['pytest tests/']}):
            ev_bg = dispatch.drain_queue(env=os.environ, now=base_t + 70.0)
        self.assertEqual(ev_bg, [])
        self.assertEqual(dispatch.queue_items('queued')[0]['reason'], 'bg_tasks')

        # (2b) External wakeup queued for same seat cancels/yields self_todo (never mixed in same group!).
        mid = govern.tell(lead, 'external task from CEO', kind='dispatch')
        dispatch.enqueue(lead, mid, f'请查收收件箱任务 {mid} 并按要求执行', session_id=self.lead_sid,
                         reason='busy', direction='downstream', not_before=base_t + 200.0)
        ev_yield = dispatch.drain_queue(env=os.environ, now=base_t + 75.0)
        self.assertTrue(any(e.get('action') == 'cancelled-yielded' and e.get('direction') == 'self_todo' for e in ev_yield))
        # Clear external queued item so subsequent checks test self_todo cleanly.
        with store.update_json(store.state(dispatch.QUEUE_FILE), within=store.state()) as d:
            d['items'] = [x for x in d['items'] if x.get('status') != 'queued']

        # (2b) Real-time todo.parse() re-verification marks stale if todo removed before drain.
        dispatch.schedule_self_todo(lead, session_id=self.lead_sid, env=os.environ, start_watcher=False, now=base_t + 100.0)
        todo_mod.file_of(lead).write_text('- [ ] Task Beta\n- [ ] Task Gamma\n- [ ] Task Delta\n')
        ev_stale = dispatch.drain_queue(env=os.environ, now=base_t + 170.0)
        self.assertTrue(any(e.get('action') == 'stale' and e.get('direction') == 'self_todo' for e in ev_stale))

        # (2c) Consecutive cap = 3 (and 1x/day per todo) independent of cross-seat max_hops!
        todo_mod.file_of(lead).write_text(
            '- [ ] Task 1\n- [ ] Task 2\n- [ ] Task 3\n- [ ] Task 4\n'
        )
        t_cur = base_t + 300.0
        for idx, expected_title in enumerate(('Task 1', 'Task 2', 'Task 3')):
            sr = dispatch.schedule_self_todo(lead, session_id=self.lead_sid, env=os.environ, start_watcher=False, now=t_cur)
            self.assertEqual(sr['action'], 'queued')
            self.assertEqual(sr['title'], expected_title)
            with mock.patch.object(dispatch, '_live_bg_tasks_for_seats', return_value={}):
                ev = dispatch.drain_queue(env=os.environ, now=t_cur + 65.0)
            self.assertEqual(len(ev), 1)
            self.assertEqual(ev[0]['action'], 'woken')
            t_cur += 100.0
        # 4th consecutive self_todo is blocked by consecutive cap 3!
        sr4 = dispatch.schedule_self_todo(lead, session_id=self.lead_sid, env=os.environ, start_watcher=False, now=t_cur)
        self.assertEqual(sr4['action'], 'max-consecutive')
        # Reset streak -> Task 1/2/3 are STILL blocked by 1x/day guard, so Task 4 is selected!
        dispatch.reset_self_todo_streak(lead)
        sr4_after = dispatch.schedule_self_todo(lead, session_id=self.lead_sid, env=os.environ, start_watcher=False, now=t_cur)
        self.assertEqual(sr4_after['action'], 'queued')
        self.assertEqual(sr4_after['title'], 'Task 4')

        # (2e) Strict NO tmux fallback on agentapi failure even when tmux window IS open & ready!
        fail_flag.write_text('1')
        before_tmux = [a for a in self.tmux_calls() if a[:1] == ['send-keys']]
        with mock.patch.object(dispatch, '_live_bg_tasks_for_seats', return_value={}):
            ev_fail = dispatch.drain_queue(env=os.environ, now=t_cur + 65.0)
        after_tmux = [a for a in self.tmux_calls() if a[:1] == ['send-keys']]
        self.assertEqual(before_tmux, after_tmux)  # ZERO tmux send-keys calls!
        self.assertEqual(len(ev_fail), 1)
        self.assertIn(ev_fail[0]['action'], ('degraded-agentapi-failed', 'degraded-ls-offline'))
        fail_flag.unlink()

        # (2d) Policy self_todo_idle_seconds=0 disables globally; self_todo_except_seats excludes seat.
        store.write_json(store.path('policy.json'), {'self_todo_idle_seconds': 0})
        config._cache.clear()
        self.assertEqual(
            dispatch.schedule_self_todo(lead, session_id=self.lead_sid, env=os.environ, start_watcher=False, now=t_cur)['action'],
            'disabled',
        )
        store.write_json(store.path('policy.json'), {'self_todo_idle_seconds': 60, 'self_todo_except_seats': [lead]})
        config._cache.clear()
        self.assertEqual(
            dispatch.schedule_self_todo(lead, session_id=self.lead_sid, env=os.environ, start_watcher=False, now=t_cur)['action'],
            'excluded',
        )


    def test_n0103_norms_edit_triggers_hook_first_even_on_short_affirmative(self):
        """N-0103 (1): Editing norms.md in state['edits'] triggers AK-rule-landed Hook-first check
        even when the user only replied with a short affirmative containing no norm-landing keywords."""
        from agentkit import builtin

        # Short affirmative prompt without any norm-landing keyword, but norms.md was edited!
        ev = {'event': 'turn_stop', 'reply': '好的，已更新 norms.md。'}
        ctx_block = {'tier': 1, 'governance': True, 'state': {'prompt': '好的', 'edits': {str(self.home() / 'norms.md'): 1}}}
        msg = builtin.rule_landed(ev, ctx_block)
        self.assertIsNotNone(msg)

        # Passes when a rule/Hook was touched this turn.
        ctx_rule = {'tier': 1, 'governance': True, 'state': {'prompt': '好的', 'edits': {str(self.home() / 'norms.md'): 1}, 'touched_rule': True}}
        self.assertIsNone(builtin.rule_landed(ev, ctx_rule))

        # Passes when reply gives HOOK_INFEASIBLE explanation.
        ev_infeasible = {'event': 'turn_stop', 'reply': '该约束涉及语义判断，无法用 Hook 校验，因此只更新了 norms.md。'}
        self.assertIsNone(builtin.rule_landed(ev_infeasible, ctx_block))

        # Regular non-norms edit with short affirmative does NOT trigger AK-rule-landed.
        ctx_other = {'tier': 1, 'governance': True, 'state': {'prompt': '好的', 'edits': {'/tmp/app.py': 1}}}
        self.assertIsNone(builtin.rule_landed(ev, ctx_other))

    def test_n0103_invoke_subagent_args_preserved_beyond_2000_chars(self):
        """N-0103 (2): Antigravity adapter extracts ('TypeName', 'Workspace', 'Role', 'Model') into tl['args']
        for invoke_subagent even when Prompt exceeds 2000 characters and truncates tl['text']."""
        from agentkit.adapters import antigravity as agy_ad

        long_prompt = 'A' * 4500
        tl = agy_ad.to_tool({
            'name': 'invoke_subagent',
            'args': {
                'Prompt': long_prompt,
                'TypeName': 'self',
                'Workspace': 'branch',
                'Role': 'Code Worker',
                'Model': 'inherit',
            },
        })
        self.assertLessEqual(len(tl['text']), 2000)
        self.assertNotIn('branch', tl['text'])  # truncated out of text preview!
        self.assertEqual(tl.get('args'), {
            'TypeName': 'self',
            'Workspace': 'branch',
            'Role': 'Code Worker',
            'Model': 'inherit',
        })

    def test_n0103_antigravity_subagent_detection_and_hard_block_todo_and_push(self):
        """N-0103 (3): Antigravity adapter detects subagent via payload rootConversationId != conversationId
        or ANTIGRAVITY_SOURCE_METADATA, sets is_subagent & agent_id, and AK-subagent-guard hard-blocks
        subagent edits to todo.md and git push while allowing read-only todo access and main-window edits."""
        from agentkit import hook, todo as todo_mod
        from agentkit.adapters import antigravity as agy_ad
        from unittest import mock

        store.write_json(store.path('policy.json'), {'packs': ['coding']})
        config._cache.clear()
        parent_sid = self.lead_sid
        child_sid = 'aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee'
        todo_path = str(todo_mod.file_of('name:frontend-lead'))

        # Detection via payload rootConversationId != conversationId
        parsed1 = agy_ad.parse({
            'hookEventName': 'PreToolUse',
            'conversationId': child_sid,
            'rootConversationId': parent_sid,
            'cwd': str(self.project),
            'toolCall': {'name': 'edit_file', 'args': {'Path': todo_path, 'Replacement': 'x'}},
        })
        self.assertTrue(parsed1.get('is_subagent'))
        self.assertEqual(parsed1.get('agent_id'), child_sid)
        self.assertEqual(parsed1.get('session'), parent_sid)

        # Detection via ANTIGRAVITY_SOURCE_METADATA JSON env var
        meta_json = json.dumps({'rootConversationId': parent_sid, 'conversationId': child_sid})
        with mock.patch.dict(os.environ, {'ANTIGRAVITY_SOURCE_METADATA': meta_json}):
            parsed2 = agy_ad.parse({
                'hookEventName': 'PreToolUse',
                'conversationId': child_sid,
                'cwd': str(self.project),
                'toolCall': {'name': 'run_command', 'args': {'CommandLine': 'git push origin feat'}},
            })
        self.assertTrue(parsed2.get('is_subagent'))
        self.assertEqual(parsed2.get('agent_id'), child_sid)
        self.assertEqual(parsed2.get('session'), parent_sid)

        # Hard-block subagent editing todo.md via edit_file
        out_todo, _, _ = hook.handle('antigravity', {
            'hookEventName': 'PreToolUse',
            'conversationId': child_sid,
            'rootConversationId': parent_sid,
            'cwd': str(self.project),
            'toolCall': {'name': 'edit_file', 'args': {'Path': todo_path, 'Replacement': '- [ ] fake'}},
        })
        res_todo = json.loads(out_todo)
        self.assertEqual(res_todo.get('decision'), 'deny')
        self.assertIn('PK-subagent-isolation', res_todo.get('reason', ''))

        # Hard-block subagent writing todo.md via shell redirection
        out_sh_todo, _, _ = hook.handle('antigravity', {
            'hookEventName': 'PreToolUse',
            'conversationId': child_sid,
            'rootConversationId': parent_sid,
            'cwd': str(self.project),
            'toolCall': {'name': 'run_command', 'args': {'CommandLine': f'echo x >> {todo_path}'}},
        })
        res_sh_todo = json.loads(out_sh_todo)
        self.assertEqual(res_sh_todo.get('decision'), 'deny')
        self.assertIn('PK-subagent-isolation', res_sh_todo.get('reason', ''))

        # Hard-block subagent running git push
        out_push, _, _ = hook.handle('antigravity', {
            'hookEventName': 'PreToolUse',
            'conversationId': child_sid,
            'rootConversationId': parent_sid,
            'cwd': str(self.project),
            'toolCall': {'name': 'run_command', 'args': {'CommandLine': 'git push origin feat/test'}},
        })
        res_push = json.loads(out_push)
        self.assertEqual(res_push.get('decision'), 'deny')
        self.assertIn('PK-subagent-isolation', res_push.get('reason', ''))

        # Read-only cat on todo.md by subagent is allowed!
        out_read, _, _ = hook.handle('antigravity', {
            'hookEventName': 'PreToolUse',
            'conversationId': child_sid,
            'rootConversationId': parent_sid,
            'cwd': str(self.project),
            'toolCall': {'name': 'run_command', 'args': {'CommandLine': f'cat {todo_path}'}},
        })
        self.assertEqual(out_read, '')

        # Main window (not a subagent) editing its own todo.md is allowed!
        out_main, _, _ = hook.handle('antigravity', {
            'hookEventName': 'PreToolUse',
            'conversationId': parent_sid,
            'cwd': str(self.project),
            'toolCall': {'name': 'edit_file', 'args': {'Path': todo_path, 'Replacement': '- [ ] real'}},
        })
        self.assertEqual(out_main, '')

    def test_n0103_live_subagents_concurrency_guard_prune_and_fail_open(self):
        """N-0103 (4): after_tool(invoke_subagent) records child conversationId from toolResponse;
        before_tool(invoke_subagent) queries LS GetConversation for live RUN_STATE_RUNNING count,
        blocks launching a 3rd concurrent subagent, allows once one finishes, and fails open when LS is unreachable."""
        from agentkit import hook, session
        from unittest import mock

        store.write_json(store.path('policy.json'), {'packs': ['coding']})
        config._cache.clear()
        parent_sid = self.lead_sid
        sub1 = '11111111-aaaa-bbbb-cccc-000000000001'
        sub2 = '11111111-aaaa-bbbb-cccc-000000000002'
        self.ls.set_conv(sub1, title='Sub 1', run_state='RUN_STATE_RUNNING')
        self.ls.set_conv(sub2, title='Sub 2', run_state='RUN_STATE_RUNNING')

        # Record 2 spawned subagents via PostToolUse(invoke_subagent)
        for sub_id, resp in (
            (sub1, {'conversationId': sub1, 'status': 'started'}),
            (sub2, f'Launched subagent conversationId={sub2} in background'),
        ):
            hook.handle('antigravity', {
                'hookEventName': 'PostToolUse',
                'conversationId': parent_sid,
                'cwd': str(self.project),
                'toolCall': {'name': 'invoke_subagent', 'args': {'TypeName': 'self', 'Workspace': 'branch', 'Role': 'W', 'Prompt': 'work'}},
                'toolResponse': resp,
            })
        self.assertEqual(session.load(parent_sid).get('spawned_subagents'), [sub1, sub2])

        # With 2 live RUN_STATE_RUNNING subagents -> 3rd invoke_subagent is BLOCKED!
        out_block, _, _ = hook.handle('antigravity', {
            'hookEventName': 'PreToolUse',
            'conversationId': parent_sid,
            'cwd': str(self.project),
            'toolCall': {'name': 'invoke_subagent', 'args': {'TypeName': 'self', 'Workspace': 'branch', 'Role': 'W3', 'Prompt': 'third'}},
        })
        res_block = json.loads(out_block)
        self.assertEqual(res_block.get('decision'), 'deny')
        self.assertIn('PK-subagent-isolation', res_block.get('reason', ''))

        # Once sub1 finishes (RUN_STATE_IDLE), live count drops to 1 and sub1 is pruned -> 3rd invoke_subagent ALLOWED!
        self.ls.set_conv(sub1, title='Sub 1', run_state='RUN_STATE_IDLE')
        out_allow, _, _ = hook.handle('antigravity', {
            'hookEventName': 'PreToolUse',
            'conversationId': parent_sid,
            'cwd': str(self.project),
            'toolCall': {'name': 'invoke_subagent', 'args': {'TypeName': 'self', 'Workspace': 'branch', 'Role': 'W3', 'Prompt': 'third'}},
        })
        self.assertEqual(out_allow, '')
        self.assertEqual(session.load(parent_sid).get('spawned_subagents'), [sub2])

        # Fail-open when LS is unreachable (GetConversation returns None): even with 2 tracked CIDs, never false-blocks!
        s = session.load(parent_sid)
        s['spawned_subagents'] = [sub1, sub2]
        session.save(parent_sid, s)
        with mock.patch.object(antigravity_api, 'get_conversation', return_value=None):
            out_open, _, _ = hook.handle('antigravity', {
                'hookEventName': 'PreToolUse',
                'conversationId': parent_sid,
                'cwd': str(self.project),
                'toolCall': {'name': 'invoke_subagent', 'args': {'TypeName': 'self', 'Workspace': 'branch', 'Role': 'W3', 'Prompt': 'offline'}},
            })
        self.assertEqual(out_open, '')


    def test_n0107_coding_and_multiwindow_packs_wakeup_hint_and_gov_dispatch_rule(self):
        """N-0107:
        - coding pack PK-subagent-isolation blocks unisolated `self` subagent (even with >2000 char Prompt),
          PK-subagent-workspace-remind reminds on custom non-readonly subagent.
        - multi-window pack PK-prefer-structured-seat-inspect reminds on tmux capture-pane;
          PK-governance-precheck self-activates only when governance has a reviewer seat and skips reviewer target.
        - hook.py injects wakeup.source-line-hint on Antigravity cross-window wakeups only.
        - governance running `agent-kit dispatch` marks touched_rule so editing norms.md + dispatching Hook passes."""
        from agentkit import hook, rules, session

        store.write_json(store.path('policy.json'), {'packs': ['coding', 'multi-window']})
        config._cache.clear()

        # 1. coding pack: unisolated `self` blocked even when Prompt > 2000 chars; branch allowed!
        long_prompt = 'X' * 3000
        out_uniso, _, _ = hook.handle('antigravity', {
            'hookEventName': 'PreToolUse',
            'conversationId': self.lead_sid,
            'cwd': str(self.project),
            'toolCall': {'name': 'invoke_subagent', 'args': {'Prompt': long_prompt, 'TypeName': 'self', 'Workspace': 'inherit'}},
        })
        self.assertEqual(json.loads(out_uniso).get('decision'), 'deny')
        self.assertIn('PK-subagent-isolation', out_uniso)

        out_iso, _, _ = hook.handle('antigravity', {
            'hookEventName': 'PreToolUse',
            'conversationId': self.lead_sid,
            'cwd': str(self.project),
            'toolCall': {'name': 'invoke_subagent', 'args': {'Prompt': long_prompt, 'TypeName': 'self', 'Workspace': 'branch'}},
        })
        self.assertEqual(out_iso, '')

        # Custom non-readonly subagent triggers remind (not block).
        ev_custom = {'event': 'before_tool', 'tool': {'name': 'invoke_subagent', 'kind': 'other', 'args': {'TypeName': 'custom-coder'}}}
        blocks, reminds, _ = rules.run(ev_custom, {'seat': 'name:frontend-lead'})
        self.assertEqual(blocks, [])
        self.assertIn('PK-subagent-workspace-remind', [r for r, _ in reminds])

        # 2. multi-window pack: PK-prefer-structured-seat-inspect (remind only) & PK-governance-precheck (dynamic).
        ev_cap = {'event': 'before_tool', 'tool': {'name': 'run_command', 'kind': 'shell', 'command': 'tmux capture-pane -pt %1'}}
        b_cap, r_cap, _ = rules.run(ev_cap, {'seat': 'name:frontend-lead'})
        self.assertEqual(b_cap, [])
        self.assertIn('PK-prefer-structured-seat-inspect', [r for r, _ in r_cap])

        # Without a reviewer seat registered, PK-governance-precheck is silent (zero noise!).
        gov_seat = f'dir:{self.project}'
        ev_disp = {'event': 'before_tool', 'tool': {'name': 'run_command', 'kind': 'shell', 'command': 'agent-kit dispatch name:frontend-lead "do work"'}}
        _, r_no_rev, _ = rules.run(ev_disp, {'seat': gov_seat, 'governance': True, 'registry': seats.registry()})
        self.assertNotIn('PK-governance-precheck', [r for r, _ in r_no_rev])

        # Once a reviewer/journal seat IS registered, PK-governance-precheck reminds for non-reviewer targets and skips reviewer itself!
        seats.admit('name:reviewer-seat', 'independent reviewer', tags_=['journal', 'readonly'])
        reg_with_rev = seats.registry()
        _, r_with_rev, _ = rules.run(ev_disp, {'seat': gov_seat, 'governance': True, 'registry': reg_with_rev})
        self.assertIn('PK-governance-precheck', [r for r, _ in r_with_rev])
        ev_to_rev = {'event': 'before_tool', 'tool': {'name': 'run_command', 'kind': 'shell', 'command': 'agent-kit dispatch name:reviewer-seat "check this"'}}
        _, r_to_rev, _ = rules.run(ev_to_rev, {'seat': gov_seat, 'governance': True, 'registry': reg_with_rev})
        self.assertNotIn('PK-governance-precheck', [r for r, _ in r_to_rev])

        # 3. Only cross-window messages should prompt a plain-language summary.
        tr = self.home() / 'brain' / self.lead_sid / '.system_generated' / 'logs' / 'transcript.jsonl'
        tr.parent.mkdir(parents=True, exist_ok=True)
        s = session.load(self.lead_sid)
        s.update(sid=self.lead_sid, seat='name:frontend-lead', prompt='old', last_user_input='old')
        session.save(self.lead_sid, s)

        def wakeup(trigger, **kwargs):
            dispatch.record_external_wakeup(self.lead_sid, trigger, **kwargs)
            out, err, code = hook.handle('antigravity', {
                'hookEventName': 'PreInvocation', 'conversationId': self.lead_sid,
                'cwd': str(self.project), 'invocationNum': 0, 'lastUserInput': 'old', 'transcriptPath': str(tr),
            })
            self.assertEqual(code, 0, err)
            self.assertEqual(session.load(self.lead_sid)['j']['prompt'], trigger)
            return [x['systemMessage']['systemMessage'] for x in json.loads(out).get('injectSteps', [])]

        for lang in ('en', 'zh'):
            with self.subTest(language=lang):
                config.set_config(language=lang)
                hint = t('wakeup.source-line-hint')
                messages = wakeup('请查收收件箱任务 N-0999 并按要求执行', ref='N-0999')
                self.assertIn(hint, messages)
                out_ext = '\n'.join(messages)
                if lang == 'en':
                    self.assertIn('brief plain-language summary of who sent what update and what you did', hint)
                    self.assertIn('without stacking internal ticket IDs or seat codes', hint)
                    self.assertNotIn('ticket ID on the first line', out_ext)
                    self.assertNotIn('Received <ticket> from <seat>', out_ext)
                else:
                    self.assertIn('简短白话说明收到谁的什么进展以及本窗口的处理结果', hint)
                    self.assertIn('无需在开头堆砌内部单号或英文席位代号', hint)
                    self.assertNotIn('首行注明', out_ext)
                    self.assertNotIn('收到 <来源席位> <单号>', out_ext)

                self.assertNotIn(hint, wakeup('【空闲待办接力】请处理本窗口待办：Task 1', kind='self_todo'))
                self.assertNotIn(hint, wakeup('Task id 1 completed'))
                self.assertNotIn(hint, wakeup('Background command is still running'))

        # 4. Governance running `agent-kit dispatch` marks touched_rule=True.
        s_gov = session.load(self.gov_sid)
        s_gov.update(sid=self.gov_sid, seat=gov_seat, touched_rule=False)
        session.save(self.gov_sid, s_gov)
        hook.handle('antigravity', {
            'hookEventName': 'PostToolUse',
            'conversationId': self.gov_sid,
            'cwd': str(self.project),
            'toolCall': {'name': 'run_command', 'args': {'CommandLine': 'agent-kit dispatch name:frontend-lead "add hook"'}},
            'toolResponse': {'exitCode': 0, 'stdout': 'N-0001 dispatched'},
        })
        self.assertTrue(session.load(self.gov_sid).get('touched_rule'))


    def test_n0111_cli_external_wakeup_blocks_ask_question_relaxes_dangling_and_preserves_desktop(self):
        """N-0111 (1 & 2):
        - is_antigravity_cli distinguishes CLI vs Desktop App accurately.
        - CLI external wakeup sets external_wakeup_cli=True, injects no-ask_question guidance,
          hard-blocks ask_question without setting asked_user/question_in_flight, and relaxes
          AK-dangling-question for numbered text options in that turn.
        - Next normal user turn auto-resets external_wakeup_cli=False; Desktop App external wakeup
          is never blocked."""
        from agentkit import hook, session
        from unittest import mock

        # (1a) CLI vs Desktop App detection
        self.assertTrue(antigravity_api.is_antigravity_cli(env={'ANTIGRAVITY_LS_VERSION': 'cli-1.2.0'}))
        self.assertTrue(antigravity_api.is_antigravity_cli(env={'ANTIGRAVITY_APP_DATA_DIR': '/opt/antigravity-cli'}))
        self.assertTrue(antigravity_api.is_antigravity_cli({'transcript': '/opt/antigravity-cli/brain/x/transcript.jsonl'}, env={}))
        self.assertFalse(antigravity_api.is_antigravity_cli(
            {'transcript': '/opt/antigravity/brain/x/transcript.jsonl'},
            env={'ANTIGRAVITY_LS_VERSION': 'desktop-1.2.0', 'ANTIGRAVITY_APP_DATA_DIR': '/opt/antigravity'},
        ))

        lead = 'name:frontend-lead'
        tr_cli = self.home() / 'antigravity-cli' / 'brain' / self.lead_sid / '.system_generated' / 'logs' / 'transcript.jsonl'
        tr_cli.parent.mkdir(parents=True, exist_ok=True)
        s = session.load(self.lead_sid)
        s.update(sid=self.lead_sid, seat=lead, prompt='prev', last_user_input='prev')
        session.save(self.lead_sid, s)

        # (1b/1c) CLI external wakeup sets external_wakeup_cli=True & injects guidance
        cli_env = {'ANTIGRAVITY_LS_VERSION': 'cli-2.0.0', 'ANTIGRAVITY_APP_DATA_DIR': str(self.home() / 'antigravity-cli')}
        dispatch.record_external_wakeup(self.lead_sid, '请查收收件箱任务 N-0900 并按要求执行', ref='N-0900')
        with mock.patch.dict(os.environ, cli_env):
            out_pre, _, _ = hook.handle('antigravity', {
                'hookEventName': 'PreInvocation', 'conversationId': self.lead_sid,
                'cwd': str(self.project), 'invocationNum': 0, 'lastUserInput': 'prev', 'transcriptPath': str(tr_cli),
            })
            self.assertIn('ask_question', out_pre)
            self.assertTrue(session.load(self.lead_sid).get('external_wakeup_cli'))

            # Calling ask_question during CLI external wakeup is hard-blocked AND does NOT set asked_user / question_in_flight!
            out_q, _, _ = hook.handle('antigravity', {
                'hookEventName': 'PreToolUse', 'conversationId': self.lead_sid,
                'cwd': str(self.project), 'transcriptPath': str(tr_cli),
                'toolCall': {'name': 'ask_question', 'args': {'questions': []}},
            })
            res_q = json.loads(out_q)
            self.assertEqual(res_q.get('decision'), 'deny')
            self.assertIn('AK-cli-external-ask-question', res_q.get('reason', ''))
            s_after_block = session.load(self.lead_sid)
            self.assertFalse(s_after_block.get('asked_user'))
            self.assertFalse(s_after_block.get('question_in_flight'))

            # (2) AK-dangling-question allows numbered options / question in reply text during external_wakeup_cli turn!
            tr_cli.write_text(json.dumps({
                'type': 'PLANNER_RESPONSE', 'stepId': 'st-1',
                'text': '1. 方案 A（推荐）\n2. 方案 B\n\n你看看，选哪一个？',
            }) + '\n', encoding='utf-8')
            out_stop, _, _ = hook.handle('antigravity', {
                'hookEventName': 'Stop', 'conversationId': self.lead_sid,
                'cwd': str(self.project), 'transcriptPath': str(tr_cli),
            })
            self.assertNotIn('AK-dangling-question', out_stop)

            # Next normal foreground user turn resets external_wakeup_cli=False -> ask_question allowed again!
            hook.handle('antigravity', {
                'hookEventName': 'PreInvocation', 'conversationId': self.lead_sid,
                'cwd': str(self.project), 'invocationNum': 0, 'lastUserInput': 'foreground user turn', 'transcriptPath': str(tr_cli),
            })
            self.assertFalse(session.load(self.lead_sid).get('external_wakeup_cli'))
            out_q_fg, _, _ = hook.handle('antigravity', {
                'hookEventName': 'PreToolUse', 'conversationId': self.lead_sid,
                'cwd': str(self.project), 'transcriptPath': str(tr_cli),
                'toolCall': {'name': 'ask_question', 'args': {'questions': []}},
            })
            self.assertEqual(out_q_fg, '')
            self.assertTrue(session.load(self.lead_sid).get('question_in_flight'))

        # Desktop App external wakeup is NEVER blocked!
        tr_desk = self.home() / 'antigravity' / 'brain' / self.gov_sid / '.system_generated' / 'logs' / 'transcript.jsonl'
        tr_desk.parent.mkdir(parents=True, exist_ok=True)
        sd = session.load(self.gov_sid)
        sd.update(sid=self.gov_sid, seat=f'dir:{self.project}', prompt='desk', last_user_input='desk')
        session.save(self.gov_sid, sd)
        dispatch.record_external_wakeup(self.gov_sid, '请查收治理收件箱 I-0099 并处理', ref='I-0099')
        desk_env = {k: v for k, v in os.environ.items() if k not in ('ANTIGRAVITY_LS_VERSION', 'ANTIGRAVITY_APP_DATA_DIR')}
        desk_env['ANTIGRAVITY_LS_VERSION'] = 'desktop-2.0.0'
        desk_env['ANTIGRAVITY_APP_DATA_DIR'] = str(self.home() / 'antigravity')
        with mock.patch.dict(os.environ, desk_env, clear=True):
            hook.handle('antigravity', {
                'hookEventName': 'PreInvocation', 'conversationId': self.gov_sid,
                'cwd': str(self.project), 'invocationNum': 0, 'lastUserInput': 'desk', 'transcriptPath': str(tr_desk),
            })
            self.assertFalse(session.load(self.gov_sid).get('external_wakeup_cli'))
            out_desk_q, _, _ = hook.handle('antigravity', {
                'hookEventName': 'PreToolUse', 'conversationId': self.gov_sid,
                'cwd': str(self.project), 'transcriptPath': str(tr_desk),
                'toolCall': {'name': 'ask_question', 'args': {'questions': []}},
            })
            self.assertEqual(out_desk_q, '')

    def test_n0111_transcript_external_vs_foreground_question_and_drain_self_heal(self):
        """N-0111 (3a/3b/3c):
        - _transcript_info distinguishes external [Message] ask_question (waiting_question_external=True)
          from foreground USER_INPUT ask_question (waiting_question_external=False).
        - CLI headless external ask_question self-heals immediately in seat_live_state & drain_queue.
        - Foreground USER_INPUT question_in_flight NEVER blind-clears on RUN_STATE_IDLE alone;
          only after >10s blocked does drain_queue probe tmux.check_pane_input once, staying blocked on
          ui_overlay and self-healing only when pane_state == 'ready'."""
        from agentkit import session
        from unittest import mock

        tmp = Path(tempfile.mkdtemp(prefix='ak-n0111-3-'))
        self.addCleanup(lambda: __import__('shutil').rmtree(tmp, ignore_errors=True))
        fake_agentapi, log_file, _ = self._make_fake_agentapi(tmp)

        brain_cli = self.home() / 'antigravity-cli' / 'brain'
        tr_lead = brain_cli / self.lead_sid / '.system_generated' / 'logs' / 'transcript.jsonl'
        tr_lead.parent.mkdir(parents=True, exist_ok=True)
        # (3a) External [Message] turn calling ask_question -> waiting_question_external=True!
        tr_lead.write_text(
            json.dumps({'type': 'SYSTEM_MESSAGE', 'content': '<SYSTEM_MESSAGE>\n[Message] content=wake\n</SYSTEM_MESSAGE>'}) + '\n'
            + json.dumps({'type': 'PLANNER_RESPONSE', 'tool_calls': [{'name': 'ask_question'}]}) + '\n',
            encoding='utf-8',
        )
        info_ext = antigravity_api._transcript_info(self.lead_sid, [brain_cli])
        self.assertTrue(info_ext['waiting_question'])
        self.assertTrue(info_ext['waiting_question_external'])

        # (3b) CLI seat_live_state does NOT report confirm for headless stuck external ask_question, and self-heals question_in_flight!
        lead = 'name:frontend-lead'
        s_lead = session.load(self.lead_sid)
        s_lead.update(sid=self.lead_sid, seat=lead, question_in_flight=True, transcript=str(tr_lead))
        session.save(self.lead_sid, s_lead)
        reg = seats.registry()
        self.ls.set_conv(self.lead_sid, title='Frontend Lead', summary='stuck ext q', run_state='RUN_STATE_IDLE')
        cli_env = dict(os.environ, ANTIGRAVITY_LS_VERSION='cli-2.0', ANTIGRAVITY_APP_DATA_DIR=str(self.home() / 'antigravity-cli'),
                       AGENT_KIT_AGENTAPI_CMD=str(fake_agentapi))
        cli_env.pop('AGENT_KIT_DISABLE_AGENTAPI', None)
        live = antigravity_api.seat_live_state(
            lead, reg, live_convs={self.lead_sid: {'id': self.lead_sid, 'summary': 'stuck ext q', 'runState': 'RUN_STATE_IDLE'}},
            session_states={self.lead_sid: dict(s_lead)}, brain_dirs=[brain_cli], env=cli_env,
        )
        self.assertNotEqual(live['status'], 'confirm')
        self.assertFalse(session.load(self.lead_sid).get('question_in_flight'))

        # (3c) Foreground USER_INPUT ask_question -> waiting_question_external=False; NEVER blind-cleared on RUN_STATE_IDLE!
        tr_lead.write_text(
            json.dumps({'type': 'USER_INPUT', 'content': 'please ask me'}) + '\n'
            + json.dumps({'type': 'PLANNER_RESPONSE', 'tool_calls': [{'name': 'ask_question'}]}) + '\n',
            encoding='utf-8',
        )
        info_fg = antigravity_api._transcript_info(self.lead_sid, [brain_cli])
        self.assertTrue(info_fg['waiting_question'])
        self.assertFalse(info_fg['waiting_question_external'])

        opened = tmux.open_seat_window(lead, reg, session_id=self.lead_sid, focus=True, env=cli_env)
        win_id, pane_id = opened['window_id'], opened['pane_id']
        s_lead = session.load(self.lead_sid)
        s_lead.update(sid=self.lead_sid, seat=lead, question_in_flight=True, transcript=str(tr_lead), last_turn_end=1_830_000_000.0 - 100.0)
        session.save(self.lead_sid, s_lead)

        base_t = 1_830_000_000.0
        st_tm = json.loads(self.tmux_state.read_text())
        st_tm['clients'] = [{'session': 'test-sess', 'window_id': win_id, 'activity': base_t - 60.0}]
        rule = '─' * 40
        # Real interactive modal on pane -> ui_overlay!
        st_tm.setdefault('pane_text', {})[pane_id] = f'{rule}\n>\n{rule}\nSelect an option · Esc to cancel'
        self.tmux_state.write_text(json.dumps(st_tm, ensure_ascii=False))

        mid = govern.tell(lead, 'queued task while fg ask_question open', kind='dispatch')
        dispatch.enqueue(lead, mid, f'请查收收件箱任务 {mid} 并按要求执行', session_id=self.lead_sid, reason='waiting_user')
        # Set waiting_user_since = base_t so <10s does NOT probe pane at all!
        with store.update_json(store.state(dispatch.QUEUE_FILE), within=store.state()) as qd:
            qd['items'][-1]['created_unix'] = base_t
            qd['items'][-1]['waiting_user_since'] = base_t

        with mock.patch.object(tmux, 'check_pane_input', wraps=tmux.check_pane_input) as spy_probe:
            ev_early = dispatch.drain_queue(env=cli_env, now=base_t + 5.0)
            self.assertEqual(ev_early, [])
            spy_probe.assert_not_called()  # <10s: zero pane probes!
            self.assertTrue(session.load(self.lead_sid).get('question_in_flight'))

            # >10s with real ui_overlay modal still visible -> probes ONCE, does NOT clear question_in_flight!
            ev_modal = dispatch.drain_queue(env=cli_env, now=base_t + 15.0)
            self.assertEqual(ev_modal, [])
            self.assertEqual(spy_probe.call_count, 1)
            self.assertTrue(session.load(self.lead_sid).get('question_in_flight'))

            # User dismissed modal -> pane is now clean 'ready' -> after another 10s, probes ONCE, self-heals & drains!
            st_tm = json.loads(self.tmux_state.read_text())
            st_tm['pane_text'][pane_id] = f'{rule}\n>\n{rule}\naccept-edits'
            self.tmux_state.write_text(json.dumps(st_tm, ensure_ascii=False))
            ev_healed = dispatch.drain_queue(env=cli_env, now=base_t + 30.0)
            self.assertEqual(len(ev_healed), 1)
            self.assertEqual(ev_healed[0]['action'], 'woken')
            self.assertFalse(session.load(self.lead_sid).get('question_in_flight'))


    def test_n0125_per_session_ls_cache_lock_mode_and_anti_poisoning(self):
        """N-0125 (1): state/antigravity-ls.json merges per-session entries via store.update_json (0o600),
        preserves global top-level fields, and rejects cross-window/remote-control poisoning."""
        import stat

        cli_dir = str(self.home() / 'antigravity-cli')
        ceo_env = {
            'ANTIGRAVITY_LS_ADDRESS': '127.0.0.1:61001',
            'ANTIGRAVITY_CSRF_TOKEN': 'tok-ceo',
            'ANTIGRAVITY_APP_DATA_DIR': cli_dir,
            'ANTIGRAVITY_LS_VERSION': 'cli-1.5.27',
        }
        lead_env = {
            'ANTIGRAVITY_LS_ADDRESS': '127.0.0.1:61002',
            'ANTIGRAVITY_CSRF_TOKEN': 'tok-lead',
            'ANTIGRAVITY_APP_DATA_DIR': cli_dir,
            'ANTIGRAVITY_LS_VERSION': 'cli-1.5.27',
        }
        ceo_proc = {
            '500': {'pid': '500', 'ppid': '400', 'args': 'python3 agent-kit hook antigravity'},
            '400': {'pid': '400', 'ppid': '1', 'args': f'/usr/local/bin/agy --conversation {self.gov_sid}'},
        }
        lead_proc = {
            '501': {'pid': '501', 'ppid': '401', 'args': 'python3 agent-kit hook antigravity'},
            '401': {'pid': '401', 'ppid': '1', 'args': f'agy --conversation={self.lead_sid}'},
        }
        # Matching hosts write their own sessions[sid] without clobbering each other.
        self.assertTrue(antigravity_api.record_ls_env(ceo_env, session_id=self.gov_sid, proc_table=ceo_proc, start_pid=500))
        self.assertTrue(antigravity_api.record_ls_env(lead_env, session_id=self.lead_sid, proc_table=lead_proc, start_pid=501))

        cache_path = store.state(antigravity_api.LS_CACHE)
        self.assertEqual(stat.S_IMODE(cache_path.stat().st_mode), 0o600)
        saved = store.read_json(cache_path, {})
        self.assertEqual(saved.get('address'), '127.0.0.1:61002')  # top-level preserved for Desktop compat
        self.assertEqual(saved['sessions'][self.gov_sid]['address'], '127.0.0.1:61001')
        self.assertEqual(saved['sessions'][self.gov_sid]['pid'], 400)
        self.assertEqual(saved['sessions'][self.lead_sid]['address'], '127.0.0.1:61002')
        self.assertEqual(saved['sessions'][self.lead_sid]['pid'], 401)

        # Anti-poisoning: hook for lead_sid running inside CEO's agy host MUST be rejected!
        self.assertFalse(antigravity_api.record_ls_env(ceo_env, session_id=self.lead_sid, proc_table=ceo_proc, start_pid=500))
        saved2 = store.read_json(cache_path, {})
        self.assertEqual(saved2['sessions'][self.lead_sid]['address'], '127.0.0.1:61002')
        self.assertEqual(saved2['sessions'][self.lead_sid]['pid'], 401)

        # Exclude remote-control serve daemon: must NOT write sessions[sid].
        rc_sid = 'aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa'
        rc_proc = {
            '502': {'pid': '502', 'ppid': '402', 'args': 'python3 agent-kit hook antigravity'},
            '402': {'pid': '402', 'ppid': '1', 'args': '/usr/local/bin/agy --csrf_token=xyz remote-control serve'},
        }
        self.assertTrue(antigravity_api.record_ls_env(ceo_env, session_id=rc_sid, proc_table=rc_proc, start_pid=502))
        self.assertNotIn(rc_sid, store.read_json(cache_path, {}).get('sessions', {}))

        # Newly launched agy without --conversation: first owner succeeds, second sid on same pid+address rejected.
        fresh_sid1 = 'bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb'
        fresh_sid2 = 'cccccccc-cccc-cccc-cccc-cccccccccccc'
        fresh_env = dict(ceo_env, ANTIGRAVITY_LS_ADDRESS='127.0.0.1:61009', ANTIGRAVITY_CSRF_TOKEN='tok-fresh')
        fresh_proc = {
            '503': {'pid': '503', 'ppid': '403', 'args': 'python3 agent-kit hook antigravity'},
            '403': {'pid': '403', 'ppid': '1', 'args': '/usr/local/bin/agy'},
        }
        self.assertTrue(antigravity_api.record_ls_env(fresh_env, session_id=fresh_sid1, proc_table=fresh_proc, start_pid=503))
        self.assertEqual(store.read_json(cache_path, {})['sessions'][fresh_sid1]['pid'], 403)
        self.assertTrue(antigravity_api.record_ls_env(fresh_env, session_id=fresh_sid2, proc_table=fresh_proc, start_pid=503))
        self.assertNotIn(fresh_sid2, store.read_json(cache_path, {}).get('sessions', {}))

        # Global-only record_ls_env(env) without session_id must NOT wipe existing sessions!
        self.assertTrue(antigravity_api.record_ls_env({
            'ANTIGRAVITY_LS_ADDRESS': '127.0.0.1:61099',
            'ANTIGRAVITY_CSRF_TOKEN': 'tok-global',
        }))
        after_global = store.read_json(cache_path, {})
        self.assertEqual(after_global['address'], '127.0.0.1:61099')
        self.assertIn(self.gov_sid, after_global['sessions'])
        self.assertIn(self.lead_sid, after_global['sessions'])

    def test_n0125_target_exclusive_routing_restart_invalidation_and_tmux_bootstrap(self):
        """N-0125 (2): CLI open tmux window with no valid sessions[sid] refuses global/sender LS and
        bootstraps via 1 safe tmux.send_wakeup; once sessions[sid] is recorded, routes exclusively to
        target's own LS port; pane agy PID change immediately invalidates stale cache; Desktop/unopened
        windows still allow global LS."""
        from unittest import mock

        lead = 'name:frontend-lead'
        lead_ls = MockLSServer(token='lead-secret-tok').start()
        self.addCleanup(lead_ls.stop)
        lead_ls.set_conv(self.lead_sid, title='Lead', run_state='RUN_STATE_IDLE')
        self.ls.set_conv(self.lead_sid, title='Lead (stale CEO view)', run_state='RUN_STATE_IDLE')

        tmp = Path(tempfile.mkdtemp(prefix='ak-n0125-route-'))
        self.addCleanup(lambda: __import__('shutil').rmtree(tmp, ignore_errors=True))
        fake_agentapi, log_file, _ = self._make_fake_agentapi(tmp)

        reg = seats.registry()
        opened = tmux.open_seat_window(lead, reg, session_id=self.lead_sid, focus=False, env=os.environ)
        lead_pane = opened['pane_id']

        live_pid = os.getpid()
        st = json.loads(self.tmux_state.read_text())
        for w in st['windows']:
            if w['pane_id'] == lead_pane:
                w['pane_pid'] = str(live_pid)
        st['clients'] = []
        self.tmux_state.write_text(json.dumps(st, ensure_ascii=False))

        cli_env = dict(
            os.environ,
            ANTIGRAVITY_LS_VERSION='cli-1.5.27',
            ANTIGRAVITY_APP_DATA_DIR=str(self.home() / 'antigravity-cli'),
            AGENT_KIT_AGENTAPI_CMD=str(fake_agentapi),
        )
        cli_env.pop('AGENT_KIT_DISABLE_AGENTAPI', None)

        proc_live = (
            {str(live_pid): {'pid': str(live_pid), 'ppid': '1', 'stat': 'S+', 'args': f'agy --conversation {self.lead_sid}'}},
            {'1': [str(live_pid)]},
        )

        # (a) Cold cache: no sessions[lead_sid]. Direct send_agentapi_message refuses global CEO LS!
        with mock.patch.object(tmux, '_process_table', return_value=proc_live):
            direct = antigravity_api.send_agentapi_message(
                self.lead_sid, 'hello', env=cli_env, pane_id=lead_pane, require_session_ls=True,
            )
            self.assertFalse(direct['ok'])
            self.assertEqual(direct['reason'], 'no_session_ls')
            self.assertFalse(log_file.exists())

            # Dispatch in CLI mode with user_typing on pane MUST queue safely (never hit CEO LS or corrupt draft).
            rule = '─' * 40
            st = json.loads(self.tmux_state.read_text())
            st.setdefault('pane_text', {})[lead_pane] = f'{rule}\n> drafting...\n{rule}\naccept-edits'
            self.tmux_state.write_text(json.dumps(st, ensure_ascii=False))
            q_res = dispatch.dispatch(lead, 'bootstrap while typing', env=cli_env, start_watcher=False, now=1_800_000_000.0)
            self.assertEqual(q_res['action'], 'queued')
            self.assertEqual(q_res['reason'], 'user_typing')
            self.assertFalse(log_file.exists())

            # Ready pane: degrades to 1 safe tmux.send_wakeup to bootstrap real TUI!
            st = json.loads(self.tmux_state.read_text())
            st.setdefault('pane_text', {})[lead_pane] = f'{rule}\n> \n{rule}\naccept-edits'
            self.tmux_state.write_text(json.dumps(st, ensure_ascii=False))
            boot_res = dispatch.dispatch(lead, 'first bootstrap task', env=cli_env, start_watcher=False, now=1_800_000_060.0)
            self.assertEqual(boot_res['action'], 'woken')
            self.assertEqual(boot_res['transport'], 'tmux')
            self.assertFalse(log_file.exists())

        # (b) Simulate target TUI PreInvocation recording verified sessions[lead_sid] -> lead_ls.
        lead_hook_env = dict(
            cli_env,
            ANTIGRAVITY_LS_ADDRESS=lead_ls.address,
            ANTIGRAVITY_CSRF_TOKEN='lead-secret-tok',
        )
        lead_hook_proc = {
            '999998': {'pid': '999998', 'ppid': str(live_pid), 'args': 'python3 agent-kit hook antigravity'},
            str(live_pid): {'pid': str(live_pid), 'ppid': '1', 'args': f'agy --conversation {self.lead_sid}'},
        }
        self.assertTrue(antigravity_api.record_ls_env(
            lead_hook_env, session_id=self.lead_sid, proc_table=lead_hook_proc, start_pid=999998,
        ))

        # 2nd wakeup automatically routes via native agentapi directly to lead_ls (even when pane has user_typing)!
        st = json.loads(self.tmux_state.read_text())
        st.setdefault('pane_text', {})[lead_pane] = f'{rule}\n> user draft\n{rule}\naccept-edits'
        self.tmux_state.write_text(json.dumps(st, ensure_ascii=False))
        with mock.patch.object(tmux, '_process_table', return_value=proc_live):
            res2 = dispatch.dispatch(lead, 'second task via exclusive LS', env=cli_env, start_watcher=False, now=1_800_000_120.0)
            self.assertEqual(res2['action'], 'woken')
            self.assertEqual(res2['transport'], 'agentapi')
            calls = [json.loads(line) for line in log_file.read_text().splitlines()]
            self.assertEqual(len(calls), 1)
            self.assertEqual(calls[0]['addr'], lead_ls.address)
            self.assertEqual(calls[0]['tok'], 'lead-secret-tok')

        # (c) Window restarts with a new agy PID (even while old live_pid is still alive): stale cache detected!
        restarted_pid = live_pid + 12345
        st = json.loads(self.tmux_state.read_text())
        for w in st['windows']:
            if w['pane_id'] == lead_pane:
                w['pane_pid'] = str(restarted_pid)
        st.setdefault('pane_text', {})[lead_pane] = f'{rule}\n> \n{rule}\naccept-edits'
        self.tmux_state.write_text(json.dumps(st, ensure_ascii=False))
        proc_restarted = (
            {str(restarted_pid): {'pid': str(restarted_pid), 'ppid': '1', 'stat': 'S+', 'args': f'agy --conversation {self.lead_sid}'}},
            {'1': [str(restarted_pid)]},
        )
        with mock.patch.object(tmux, '_process_table', return_value=proc_restarted):
            res3 = dispatch.dispatch(lead, 'after restart task', env=cli_env, start_watcher=False, now=1_800_000_180.0)
            self.assertEqual(res3['action'], 'woken')
            self.assertEqual(res3['transport'], 'tmux')  # degraded cleanly instead of hitting stale/global LS!
            self.assertEqual(len(log_file.read_text().splitlines()), 1)

        # (d) Unopened window in CLI mode (not in tmux) still allows global LS fallback.
        no_tmux_env = {k: v for k, v in cli_env.items() if k not in ('TMUX', 'TMUX_PANE')}
        res4 = antigravity_api.send_agentapi_message(self.gov_sid, 'unopened global ok', env=no_tmux_env)
        self.assertTrue(res4['ok'])
        self.assertEqual(res4['address'], self.ls.address)

    def test_n0125_get_conversation_and_list_conversations_override_stale_global_ls(self):
        """N-0125 (3): get_conversation and list_conversations unconditionally query verified per-session LS
        even when the global LS already returned a stale RUN_STATE_IDLE for that SID."""
        from unittest import mock

        lead = 'name:frontend-lead'
        lead_ls = MockLSServer(token='lead-tok-live').start()
        self.addCleanup(lead_ls.stop)

        # Global LS (CEO's LS) sees stale RUN_STATE_IDLE from shared SQLite; lead's own LS sees RUN_STATE_RUNNING!
        self.ls.set_conv(self.gov_sid, title='CEO', run_state='RUN_STATE_IDLE')
        self.ls.set_conv(self.lead_sid, title='Lead', summary='stale idle', run_state='RUN_STATE_IDLE')
        lead_ls.set_conv(self.lead_sid, title='Lead', summary='actively coding', run_state='RUN_STATE_RUNNING')

        live_pid = os.getpid()
        cli_env = dict(
            os.environ,
            ANTIGRAVITY_LS_VERSION='cli-1.5.27',
            ANTIGRAVITY_APP_DATA_DIR=str(self.home() / 'antigravity-cli'),
        )
        lead_proc = {
            '999997': {'pid': '999997', 'ppid': str(live_pid), 'args': 'python3 agent-kit hook antigravity'},
            str(live_pid): {'pid': str(live_pid), 'ppid': '1', 'args': f'agy --conversation {self.lead_sid}'},
        }
        self.assertTrue(antigravity_api.record_ls_env(
            dict(cli_env, ANTIGRAVITY_LS_ADDRESS=lead_ls.address, ANTIGRAVITY_CSRF_TOKEN='lead-tok-live'),
            session_id=self.lead_sid, proc_table=lead_proc, start_pid=999997,
        ))

        # get_conversation queries lead_ls directly -> RUN_STATE_RUNNING.
        conv = antigravity_api.get_conversation(self.lead_sid, env=cli_env)
        self.assertIsNotNone(conv)
        self.assertEqual(conv['runState'], 'RUN_STATE_RUNNING')
        self.assertEqual(conv['summary'], 'actively coding')

        # list_conversations unconditionally overrides out[lead_sid] despite global LS already returning it!
        convs, reachable = antigravity_api.list_conversations([self.gov_sid, self.lead_sid], env=cli_env)
        self.assertTrue(reachable)
        self.assertEqual(convs[self.gov_sid]['runState'], 'RUN_STATE_IDLE')
        self.assertEqual(convs[self.lead_sid]['runState'], 'RUN_STATE_RUNNING')

        # Org snapshot and dispatch busy-detection both see live RUN_STATE_RUNNING!
        snap = antigravity_api.collect_org_snapshot(env=cli_env, include_tmux=False)
        lead_row = next(r for r in snap['seats'] if r['id'] == lead)
        self.assertEqual(lead_row['status'], 'running')
        tmp_dir = Path(tempfile.mkdtemp(prefix='ak-n0125-busy-'))
        self.addCleanup(lambda: __import__('shutil').rmtree(tmp_dir, ignore_errors=True))
        fake_api, _, _ = self._make_fake_agentapi(tmp_dir)
        busy_env = {k: v for k, v in cli_env.items() if k not in ('TMUX', 'TMUX_PANE', 'AGENT_KIT_DISABLE_AGENTAPI')}
        busy_env['AGENT_KIT_AGENTAPI_CMD'] = str(fake_api)
        res = dispatch.dispatch(lead, 'should queue because truly busy', env=busy_env, start_watcher=False, auto_open=False)
        self.assertEqual(res['action'], 'queued')
        self.assertEqual(res['reason'], 'busy')

    def test_n0125_i0062_race_prewrite_nonce_rollback_and_hook_transcript_lag(self):
        """N-0125 (4): Merged I-0062 race fixes:
        - record_external_wakeup writes timestamp+nonce BEFORE send_agentapi_message executes (wake_seat,
          drain_queue external, drain_queue self_todo), and rolls back ONLY matching nonce on failure.
        - hook.py handles fresh-state external wakeup and syncs last_external_step on turn_stop/step so
          transcript flush lag never falsely re-triggers a new turn."""
        from agentkit import hook, session

        tmp = Path(tempfile.mkdtemp(prefix='ak-n0125-race-'))
        self.addCleanup(lambda: __import__('shutil').rmtree(tmp, ignore_errors=True))
        probe_log = tmp / 'probe.jsonl'
        fail_flag = tmp / 'fail'
        ext_file = store.state(dispatch.EXTERNAL_WAKEUP_FILE)
        probe_agentapi = tmp / 'agentapi'
        probe_agentapi.write_text(
            '#!/usr/bin/env python3\n'
            'import json, sys\n'
            'from pathlib import Path\n'
            f'ext_p = Path({str(ext_file)!r})\n'
            f'out_p = Path({str(probe_log)!r})\n'
            f'fail_p = Path({str(fail_flag)!r})\n'
            'data = json.loads(ext_p.read_text()) if ext_p.exists() else {}\n'
            'with out_p.open("a") as fh: fh.write(json.dumps({"items": data.get("items", {})}) + "\\n")\n'
            'sys.exit(1 if fail_p.exists() else 0)\n',
            encoding='utf-8',
        )
        probe_agentapi.chmod(0o755)

        lead = 'name:frontend-lead'
        self.ls.set_conv(self.lead_sid, title='Lead', run_state='RUN_STATE_IDLE')
        env_no_tm = {k: v for k, v in os.environ.items() if k not in ('TMUX', 'TMUX_PANE', 'AGENT_KIT_DISABLE_AGENTAPI')}
        env_no_tm['AGENT_KIT_AGENTAPI_CMD'] = str(probe_agentapi)

        # 1a. wake_seat writes external-wakeups.json BEFORE agentapi runs!
        res = dispatch.dispatch(lead, 'race check 1', env=env_no_tm, start_watcher=False, now=1_800_000_000.0)
        self.assertEqual(res['action'], 'woken')
        seen1 = json.loads(probe_log.read_text().splitlines()[-1])['items']
        self.assertIn(self.lead_sid, seen1)
        self.assertTrue(seen1[self.lead_sid].get('nonce'))

        # 1b. Failed send_agentapi_message rolls back its own nonce cleanly.
        dispatch.consume_external_wakeup(self.lead_sid)
        fail_flag.write_text('1')
        res_fail = dispatch.dispatch(lead, 'race check fail', env=env_no_tm, start_watcher=False, now=1_800_000_060.0)
        self.assertNotEqual(res_fail['action'], 'woken')
        seen_fail = json.loads(probe_log.read_text().splitlines()[-1])['items']
        self.assertIn(self.lead_sid, seen_fail)  # was present during send
        after_fail = store.read_json(ext_file, {}).get('items', {})
        self.assertNotIn(self.lead_sid, after_fail)  # rolled back on failure

        # 1c. Nonce-scoped rollback NEVER deletes a newer concurrent wakeup marker!
        n1 = dispatch.record_external_wakeup(self.lead_sid, 'first', now=1_800_000_100.0)
        n2 = dispatch.record_external_wakeup(self.lead_sid, 'second', now=1_800_000_101.0)
        self.assertNotEqual(n1, n2)
        self.assertFalse(dispatch.clear_external_wakeup(self.lead_sid, n1))
        cur = store.read_json(ext_file, {}).get('items', {}).get(self.lead_sid, {})
        self.assertEqual(cur.get('nonce'), n2)
        self.assertEqual(cur.get('trigger'), 'second')
        self.assertTrue(dispatch.clear_external_wakeup(self.lead_sid, n2))
        self.assertNotIn(self.lead_sid, store.read_json(ext_file, {}).get('items', {}))

        # 1d. drain_queue (external) & drain_queue (self_todo) both pre-write before agentapi runs!
        fail_flag.unlink()
        dispatch.enqueue(lead, 'N-0991', '请查收收件箱任务 N-0991 并按要求执行', session_id=self.lead_sid, reason='busy')
        # Patch _notice_still_pending so synthetic N-0991 drains.
        from unittest import mock
        with mock.patch.object(dispatch, '_notice_still_pending', return_value=True):
            ev_ext = dispatch.drain_queue(env=env_no_tm, now=1_800_000_200.0)
            self.assertTrue(any(e.get('action') == 'woken' for e in ev_ext))
            seen_dq = json.loads(probe_log.read_text().splitlines()[-1])['items']
            self.assertIn(self.lead_sid, seen_dq)
            self.assertTrue(seen_dq[self.lead_sid].get('nonce'))

        # 2a. hook.py fresh-state external wakeup (no prior last_user_input yet, stale lastUserInput present).
        fresh_sid = 'dddddddd-dddd-dddd-dddd-dddddddddddd'
        tr = self.home() / 'antigravity-cli' / 'brain' / fresh_sid / '.system_generated' / 'logs' / 'transcript.jsonl'
        tr.parent.mkdir(parents=True, exist_ok=True)
        tr.write_text('', encoding='utf-8')
        dispatch.record_external_wakeup(fresh_sid, '请查收收件箱任务 N-0992 并按要求执行', ref='N-0992')
        cli_hook_env = {'ANTIGRAVITY_LS_VERSION': 'cli-1.5.27', 'ANTIGRAVITY_APP_DATA_DIR': str(self.home() / 'antigravity-cli')}
        with mock.patch.dict(os.environ, cli_hook_env):
            hook.handle('antigravity', {
                'hookEventName': 'PreInvocation', 'conversationId': fresh_sid,
                'cwd': str(self.project), 'invocationNum': 0, 'lastUserInput': 'old human msg before hooks',
                'transcriptPath': str(tr),
            })
        st_fresh = session.load(fresh_sid)
        self.assertTrue(st_fresh.get('external_wakeup_cli'))
        self.assertEqual(st_fresh.get('last_user_input'), 'old human msg before hooks')

        # 2b. Transcript flush lag: [Message] step flushes AFTER inv0; Stop syncs last_external_step so a
        #     later Stop-block continuation inv0 does NOT falsely start a new turn.
        tr.write_text(
            json.dumps({
                'step_index': 7, 'type': 'SYSTEM_MESSAGE',
                'content': '<SYSTEM_MESSAGE>\n[Message] sender=ceo content=请查收收件箱任务 N-0992\n</SYSTEM_MESSAGE>',
            }) + '\n' +
            json.dumps({'step_index': 8, 'type': 'PLANNER_RESPONSE', 'content': '收到，已完成。'}) + '\n',
            encoding='utf-8',
        )
        with mock.patch.dict(os.environ, cli_hook_env):
            hook.handle('antigravity', {
                'hookEventName': 'Stop', 'conversationId': fresh_sid,
                'cwd': str(self.project), 'transcriptPath': str(tr),
            })
        st_after_stop = session.load(fresh_sid)
        self.assertEqual(st_after_stop.get('last_external_step'), '7')
        # Simulate Stop-block continuation inv0 with same step_index=7 and continuing=True -> stays step, not new turn!
        st_after_stop['continuing'] = True
        st_after_stop['continuing_at'] = time.time()
        turns_before = st_after_stop.get('turns_since_base', 0)
        session.save(fresh_sid, st_after_stop)
        with mock.patch.dict(os.environ, cli_hook_env):
            hook.handle('antigravity', {
                'hookEventName': 'PreInvocation', 'conversationId': fresh_sid,
                'cwd': str(self.project), 'invocationNum': 0, 'lastUserInput': 'old human msg before hooks',
                'transcriptPath': str(tr),
            })
        self.assertEqual(session.load(fresh_sid).get('turns_since_base', 0), turns_before)


    def test_n0128_record_ls_env_default_cid_and_cli_auto_register(self):
        """N-0128 (1): record_ls_env falls back to env['ANTIGRAVITY_CONVERSATION_ID'] (with anti-poisoning
        host-PID guard), and non-hook cli.run() auto-registers sessions[sid] on any regular command."""
        from unittest import mock

        lead_ls = MockLSServer(token='lead-cli-tok').start()
        self.addCleanup(lead_ls.stop)

        live_pid = os.getpid()
        cli_env = dict(
            os.environ,
            ANTIGRAVITY_LS_VERSION='cli-1.5.27',
            ANTIGRAVITY_APP_DATA_DIR=str(self.home() / 'antigravity-cli'),
            ANTIGRAVITY_LS_ADDRESS=lead_ls.address,
            ANTIGRAVITY_CSRF_TOKEN='lead-cli-tok',
            ANTIGRAVITY_CONVERSATION_ID=self.lead_sid,
        )
        lead_proc = {
            '888801': {'pid': '888801', 'ppid': str(live_pid), 'args': 'python3 agent-kit status'},
            str(live_pid): {'pid': str(live_pid), 'ppid': '1', 'args': f'agy --conversation {self.lead_sid}'},
        }

        # (a) record_ls_env without explicit session_id picks up ANTIGRAVITY_CONVERSATION_ID.
        self.assertTrue(antigravity_api.record_ls_env(cli_env, proc_table=lead_proc, start_pid=888801))
        saved = store.read_json(store.state(antigravity_api.LS_CACHE), {})
        entry = (saved.get('sessions') or {}).get(self.lead_sid)
        self.assertIsInstance(entry, dict)
        self.assertEqual(entry['address'], lead_ls.address)
        self.assertEqual(entry['token'], 'lead-cli-tok')
        self.assertEqual(entry['pid'], live_pid)

        # (b) Anti-poisoning still rejects mismatched host agy --conversation when using fallback CID.
        foreign_proc = {
            '888802': {'pid': '888802', 'ppid': str(live_pid), 'args': 'python3 agent-kit status'},
            str(live_pid): {'pid': str(live_pid), 'ppid': '1', 'args': f'agy --conversation {self.gov_sid}'},
        }
        poison_env = dict(cli_env, ANTIGRAVITY_LS_ADDRESS='127.0.0.1:59999', ANTIGRAVITY_CSRF_TOKEN='bad-tok')
        self.assertFalse(antigravity_api.record_ls_env(poison_env, proc_table=foreign_proc, start_pid=888802))
        saved_after = store.read_json(store.state(antigravity_api.LS_CACHE), {})
        self.assertEqual((saved_after.get('sessions') or {})[self.lead_sid]['address'], lead_ls.address)

        # (c) Regular non-hook cli.run(['status']) auto-registers sessions[sid] even when hooks lack LS env.
        import contextlib
        import io
        from agentkit import cli as ak_cli
        store.state(antigravity_api.LS_CACHE).unlink(missing_ok=True)
        with mock.patch.dict(os.environ, {
            'ANTIGRAVITY_LS_VERSION': 'cli-1.5.27',
            'ANTIGRAVITY_APP_DATA_DIR': str(self.home() / 'antigravity-cli'),
            'ANTIGRAVITY_LS_ADDRESS': lead_ls.address,
            'ANTIGRAVITY_CSRF_TOKEN': 'lead-cli-tok',
            'ANTIGRAVITY_CONVERSATION_ID': self.lead_sid,
        }):
            with mock.patch.object(antigravity_api, '_find_host_agy_process', return_value=(live_pid, self.lead_sid, f'agy --conversation {self.lead_sid}')):
                with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                    code = ak_cli.run(['status'])
        self.assertEqual(code, 0)
        saved_cli = store.read_json(store.state(antigravity_api.LS_CACHE), {})
        cli_entry = (saved_cli.get('sessions') or {}).get(self.lead_sid)
        self.assertIsInstance(cli_entry, dict)
        self.assertEqual(cli_entry['address'], lead_ls.address)
        self.assertEqual(cli_entry['pid'], live_pid)

        # (d) init --dry-run does NOT overwrite antigravity-ls.json with stale env.
        store.state(antigravity_api.LS_CACHE).unlink(missing_ok=True)
        with mock.patch.dict(os.environ, {
            'ANTIGRAVITY_LS_VERSION': 'cli-1.5.27',
            'ANTIGRAVITY_APP_DATA_DIR': str(self.home() / 'antigravity-cli'),
            'ANTIGRAVITY_LS_ADDRESS': '127.0.0.1:51111',
            'ANTIGRAVITY_CSRF_TOKEN': 'stale-tok',
            'ANTIGRAVITY_CONVERSATION_ID': self.lead_sid,
        }):
            with mock.patch.object(antigravity_api, '_find_host_agy_process', return_value=(live_pid, self.lead_sid, f'agy --conversation {self.lead_sid}')):
                with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                    code_dry = ak_cli.run(['init', '--dry-run', '--yes', '--harness', '', '--daily', 'none'])
        self.assertEqual(code_dry, 0)
        self.assertFalse(store.state(antigravity_api.LS_CACHE).exists())

    def test_n0128_cli_get_conversation_and_busy_fallback_no_stale_global_ls(self):
        """N-0128 (2): In Antigravity CLI mode, when target seat has an open tmux window (or differs from
        caller's CID) and no verified sessions[sid], get_conversation / list_conversations / _seat_run_state_detail
        refuse stale global/sender LS runState and fall back to local session/transcript state so tmux
        bootstrap is never deadlocked by stale RUN_STATE_RUNNING on another window's LS."""
        from unittest import mock

        lead = 'name:frontend-lead'
        reg = seats.registry()
        opened = tmux.open_seat_window(lead, reg, session_id=self.lead_sid, focus=False, env=os.environ)
        lead_pane = opened['pane_id']
        live_pid = os.getpid()
        rule = '─' * 40
        st = json.loads(self.tmux_state.read_text())
        for w in st['windows']:
            if w['pane_id'] == lead_pane:
                w['pane_pid'] = str(live_pid)
        st['clients'] = []
        st.setdefault('pane_text', {})[lead_pane] = f'{rule}\n> \n{rule}\naccept-edits'
        self.tmux_state.write_text(json.dumps(st, ensure_ascii=False))

        # Global/CEO LS holds stale RUN_STATE_RUNNING for lead_sid, while lead has NO sessions[lead_sid]!
        self.ls.set_conv(self.gov_sid, title='CEO', run_state='RUN_STATE_IDLE')
        self.ls.set_conv(self.lead_sid, title='Lead', summary='stale ghost run on CEO LS', run_state='RUN_STATE_RUNNING')

        cli_env = dict(
            os.environ,
            ANTIGRAVITY_LS_VERSION='cli-1.5.27',
            ANTIGRAVITY_APP_DATA_DIR=str(self.home() / 'antigravity-cli'),
        )
        ceo_cli_env = dict(cli_env, ANTIGRAVITY_CONVERSATION_ID=self.gov_sid)

        # (a) Open tmux window without verified sessions[lead_sid]: get_conversation returns None!
        self.assertIsNone(antigravity_api.get_conversation(self.lead_sid, env=cli_env, pane_id=lead_pane))
        # (b) Different CLI sender (CEO querying lead even without pane_id): also returns None!
        self.assertIsNone(antigravity_api.get_conversation(self.lead_sid, env=ceo_cli_env))
        # (c) Self-query in CLI mode (CEO querying its own gov_sid) still uses its own env LS!
        self_conv = antigravity_api.get_conversation(self.gov_sid, env=ceo_cli_env)
        self.assertIsNotNone(self_conv)
        self.assertEqual(self_conv['runState'], 'RUN_STATE_IDLE')
        # (d) Desktop App single-LS mode still uses global LS!
        desktop_env = {k: v for k, v in os.environ.items() if k not in ('ANTIGRAVITY_LS_VERSION', 'ANTIGRAVITY_APP_DATA_DIR', 'ANTIGRAVITY_CONVERSATION_ID')}
        desk_conv = antigravity_api.get_conversation(self.lead_sid, env=desktop_env, pane_id=lead_pane)
        self.assertIsNotNone(desk_conv)
        self.assertEqual(desk_conv['runState'], 'RUN_STATE_RUNNING')

        # (e) list_conversations strips stale global runState for CLI tmux windows lacking sessions[sid].
        convs, reachable = antigravity_api.list_conversations(
            [self.gov_sid, self.lead_sid], env=ceo_cli_env, pane_by_sid={self.lead_sid: (lead_pane, str(live_pid))},
        )
        self.assertTrue(reachable)
        self.assertIn(self.gov_sid, convs)
        self.assertNotIn(self.lead_sid, convs)

        # (f) Target's own transcript is completed (idle); dispatch + drain_queue (even after a prior user_typing
        #     queue entry!) must NOT be deadlocked by CEO's stale RUN_STATE_RUNNING -> 1 safe tmux bootstrap!
        tr = self.home() / 'antigravity-cli' / 'brain' / self.lead_sid / '.system_generated' / 'logs' / 'transcript.jsonl'
        tr.parent.mkdir(parents=True, exist_ok=True)
        tr.write_text(
            json.dumps({'step_index': 1, 'type': 'USER_INPUT', 'content': 'hi'}) + '\n' +
            json.dumps({'step_index': 2, 'type': 'PLANNER_RESPONSE', 'content': 'done.'}) + '\n',
            encoding='utf-8',
        )
        proc_live = (
            {str(live_pid): {'pid': str(live_pid), 'ppid': '1', 'stat': 'S+', 'args': f'agy --conversation {self.lead_sid}'}},
            {'1': [str(live_pid)]},
        )
        with mock.patch.object(tmux, '_process_table', return_value=proc_live):
            res = dispatch.dispatch(lead, 'bootstrap despite stale CEO LS', env=ceo_cli_env, start_watcher=False, now=1_800_000_000.0)
            self.assertEqual(res['action'], 'woken')
            self.assertEqual(res['transport'], 'tmux')

            # Detached watch_queue draining an existing queued item (reason='user_typing') once pane is ready:
            dispatch.enqueue(lead, 'N-0998', '请查收收件箱任务 N-0998 并按要求执行', session_id=self.lead_sid, reason='user_typing')
            with mock.patch.object(dispatch, '_notice_still_pending', return_value=True):
                drained = dispatch.drain_queue(env=cli_env, now=1_800_000_120.0)
            self.assertEqual(len(drained), 1)
            self.assertEqual(drained[0]['action'], 'woken')

            # (g) Conversely, when target's OWN local transcript IS genuinely mid-turn, fallback detects busy!
            tr.write_text(
                json.dumps({'step_index': 3, 'type': 'USER_INPUT', 'content': 'working'}) + '\n' +
                json.dumps({'step_index': 4, 'type': 'TOOL_CALL', 'content': 'running tests'}) + '\n',
                encoding='utf-8',
            )
            res_local_busy = dispatch.dispatch(lead, 'wait while locally active', env=ceo_cli_env, start_watcher=False, now=1_800_000_240.0)
            self.assertEqual(res_local_busy['action'], 'queued')
            self.assertEqual(res_local_busy['reason'], 'busy')

    def test_bg_ignore_custom_patterns_validation_and_subtree_pruning(self):
        """patterns.bg_ignore filters custom companion daemons (including child subtrees), rejects
        non-strings / empty / whitespace-only / invalid regexes with warnings without swallowing real
        background tasks, preserves built-in ignore patterns, and caches compiled regex tuples."""
        # Default policy ships patterns.bg_ignore as empty list without warnings.
        self.assertEqual(config.default_policy()['patterns']['bg_ignore'], [])
        self.assertEqual(config.policy()['patterns']['bg_ignore'], [])
        self.assertEqual(config.policy_warnings(), [])

        proc_by_pid = {
            '100': {'pid': '100', 'ppid': '1', 'stat': 'S', 'args': '-zsh'},
            '101': {'pid': '101', 'ppid': '100', 'stat': 'S+', 'args': 'agy --conversation ' + self.lead_sid},
            '102': {'pid': '102', 'ppid': '101', 'stat': 'S', 'args': 'node /opt/sidecars/org_pane/mcp_server.mjs'},
            '103': {'pid': '103', 'ppid': '101', 'stat': 'S', 'args': 'python3 /opt/tools/companion_watcher.py --daemon'},
            '104': {'pid': '104', 'ppid': '103', 'stat': 'S', 'args': 'sleep 60'},
            '105': {'pid': '105', 'ppid': '101', 'stat': 'R', 'args': 'python3 /work/build_runner.py --suite full'},
        }
        proc_by_ppid = {
            '1': ['100'],
            '100': ['101'],
            '101': ['102', '103', '105'],
            '103': ['104'],
        }

        # 1. Baseline (no custom bg_ignore): built-in MCP server is ignored, companion + child + worker appear.
        base_tasks = tmux.extract_bg_tasks('100', proc_by_pid, proc_by_ppid)
        self.assertIn('companion_watcher.py --daemon', base_tasks)
        self.assertIn('sleep 60', base_tasks)
        self.assertIn('build_runner.py --suite full', base_tasks)
        self.assertFalse(any('mcp_server' in x for x in base_tasks))

        # 2. Custom policy patterns.bg_ignore with mixed valid, empty, whitespace, non-string, and invalid regex:
        #    only valid non-empty regex takes effect; invalid entries record policy_warnings and never crash
        #    or swallow real tasks; companion daemon AND its child subtree (sleep 60) are pruned.
        self.policy(patterns={'bg_ignore': ['', '   \t\n ', 123, None, '[unclosed', r'companion_watcher\.py']})
        pol = config.policy()
        self.assertEqual(pol['patterns']['bg_ignore'], [r'companion_watcher\.py'])
        warnings = config.policy_warnings()
        self.assertEqual(len(warnings), 5)
        for idx in range(5):
            self.assertTrue(any(f'patterns.bg_ignore[{idx}]' in w for w in warnings), warnings)

        filtered = tmux.extract_bg_tasks('100', proc_by_pid, proc_by_ppid)
        self.assertEqual(filtered, ['build_runner.py --suite full'])

        # 3. Non-list patterns.bg_ignore falls back to [] with warning and preserves real tasks + built-in ignores.
        self.policy(patterns={'bg_ignore': 'companion_watcher'})
        self.assertEqual(config.policy()['patterns']['bg_ignore'], [])
        self.assertTrue(any('patterns.bg_ignore' in w for w in config.policy_warnings()))
        restored = tmux.extract_bg_tasks('100', proc_by_pid, proc_by_ppid)
        self.assertIn('companion_watcher.py --daemon', restored)
        self.assertIn('build_runner.py --suite full', restored)
        self.assertFalse(any('mcp_server' in x for x in restored))

        # 4. Direct extra_ignore injection (including empty, whitespace, invalid regex, non-string) is safe,
        #    preserves built-in _BG_IGNORE_PATTERNS, and uses tuple-keyed compiled regex cache.
        self.policy(patterns={'bg_ignore': []})
        injected = tmux.extract_bg_tasks(
            '100', proc_by_pid, proc_by_ppid,
            extra_ignore=['', '   ', 42, '[bad', r'COMPANION_WATCHER\.PY'],
        )
        self.assertEqual(injected, ['build_runner.py --suite full'])
        only_empty = tmux.extract_bg_tasks('100', proc_by_pid, proc_by_ppid, extra_ignore=['', '   \t '])
        self.assertIn('build_runner.py --suite full', only_empty)
        self.assertFalse(any('mcp_server' in x for x in only_empty))
        c1 = tmux._compile_bg_ignore((r'companion_watcher\.py',))
        c2 = tmux._compile_bg_ignore((r'companion_watcher\.py',))
        self.assertIs(c1, c2)
        self.assertEqual(len(c1), 1)
        self.assertTrue(bool(c1[0].flags & re.I))


if __name__ == '__main__':
    unittest.main()
