"""Tests for CLI+tmux seat window creation, two-tier state-aware dispatch, and 3A org graph."""
import http.server
import io
import json
import os
import stat
import subprocess
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path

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
    if fmt == '#{session_name}':
        print(st['session'])
    else:
        w = st['windows'][0] if st['windows'] else {'window_id': '@0', 'window_index': 0, 'window_name': 'main', 'pane_id': '%0'}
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
            '999999',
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

    def teardown_fake_tmux(self):
        os.environ['PATH'] = self.old_path
        for k in ('TMUX', 'TMUX_PANE', 'FAKE_TMUX_STATE', 'FAKE_TMUX_LOG'):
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
        # 1. Default propose is strictly passive (no send-keys, no queue entry)
        code, out, err = self.cli('propose', '--kind', 'policy', '--target', 'global', '被动提案测试', cwd=str(self.project), env=lead_env)
        self.assertEqual(code, 0, err)
        self.assertIn('I-0001', out)
        self.assertFalse(any(c[:1] == ['send-keys'] for c in self.tmux_calls()))
        self.assertEqual(dispatch.queue_items('queued'), [])

        # 2. Active propose --wakeup while upstream CEO is IDLE -> sends short trigger immediately
        code, out, err = self.cli(
            'propose', '--kind', 'policy', '--target', 'global', '--wakeup', '--json', '主动唤醒提案一',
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

if __name__ == '__main__':
    unittest.main()
