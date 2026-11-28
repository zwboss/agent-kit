"""Governance asks a seat something without disturbing it: a background fork of the seat's latest session
reads the question with that session's full context and answers; the answer goes to the governance inbox.
The window itself never sees the question, and its own conversation is not touched.

Each harness forks through its own interface: Claude Code `claude -p --resume <id> --fork-session`; Codex its
app-server's `thread/fork` (a new thread from the window's, read-only sandbox, every approval declined).
Antigravity forks only in its interactive interface (/fork): there `start` returns False and the question goes
to the user in the weekly digest. The fork runs as an ephemeral session (AGENT_KIT_EPHEMERAL=1) and changes no files.
"""
import json
import os
import queue
import shutil
import subprocess
import sys
import threading
import time

from . import config, store
from .i18n import t

FORKABLE = {'claude': 'claude', 'codex': 'codex'}  # harness: the program its fork needs


def latest_session(seat):
    """(state, file) of the seat's most recently active session, or (None, None)."""
    best, when = None, 0
    d = store.state('sessions')
    for f in d.glob('*.json') if d.exists() else []:
        s = store.read_json(f, {})
        if s.get('seat') == seat and s.get('sid') and s.get('touched', 0) > when:
            best, when = s, s['touched']
    return best


def start(seat, qid, question):
    """Launch the background answer. False when this seat's harness cannot fork or forking is switched off."""
    if not config.policy().get('fork_answers', True):
        return False
    s = latest_session(seat)
    if not s or s.get('harness') not in FORKABLE:
        return False
    if not shutil.which(os.environ.get('AGENT_KIT_CODEX', 'codex') if s['harness'] == 'codex' else 'claude'):
        return False
    exe = str(store.REPO / 'bin' / 'agent-kit')
    with open(store.state('fork.log'), 'a') as log:
        subprocess.Popen([exe, 'fork-answer', seat, qid, s['sid']], stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                         start_new_session=True, env=dict(os.environ, AGENT_KIT_EPHEMERAL='1'))
    return True


def claude_fork(s, prompt):
    cmd = ['claude', '-p', '--resume', s['sid'], '--fork-session', '--output-format', 'text',
           '--disallowedTools', 'Bash,Edit,Write,NotebookEdit,MultiEdit', '--', prompt]
    try:
        p = subprocess.run(cmd, cwd=s.get('cwd') or None, capture_output=True, text=True, timeout=900,
                           stdin=subprocess.DEVNULL, env=dict(os.environ, AGENT_KIT_EPHEMERAL='1'))
    except (OSError, subprocess.TimeoutExpired) as exc:
        return '', str(exc)
    text = p.stdout.strip() if p.returncode == 0 else ''
    return text, ('' if text else (p.stderr.strip()[-300:] or f'exit {p.returncode}'))


DECLINE = {'item/commandExecution/requestApproval': {'decision': 'decline'},
           'item/fileChange/requestApproval': {'decision': 'decline'},
           'execCommandApproval': {'decision': 'denied'}, 'applyPatchApproval': {'decision': 'denied'}}


class AppServer:
    """A JSON-RPC peer over the app-server's stdin/stdout, one line per message (a reader thread feeds a queue:
    several lines arriving at once never wait behind a select on a buffered pipe)."""

    def __init__(self, cmd, cwd, timeout):
        self.proc = subprocess.Popen(cmd, cwd=cwd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                     text=True, env=dict(os.environ, AGENT_KIT_EPHEMERAL='1'))
        self.deadline, self.seq, self.events = time.time() + timeout, 0, []
        self.lines = queue.Queue()
        threading.Thread(target=self.read, daemon=True).start()

    def read(self):
        for line in self.proc.stdout:
            self.lines.put(line)
        self.lines.put(None)

    def send(self, obj):
        self.proc.stdin.write(json.dumps(obj) + '\n')
        self.proc.stdin.flush()

    def next(self):
        try:
            line = self.lines.get(timeout=max(0.0, self.deadline - time.time()))
        except queue.Empty:
            raise TimeoutError('the forked thread did not answer in time')
        if line is None:
            raise RuntimeError(f'app-server ended (exit {self.proc.poll()})')
        obj = json.loads(line)
        if 'method' in obj and 'id' in obj:  # the server asks: never approve anything in a fork
            answer = DECLINE.get(obj['method'])
            self.send(dict(id=obj['id'], result=answer) if answer else
                      dict(id=obj['id'], error=dict(code=-32601, message='declined: a read-only fork')))
            return None
        return obj

    def rpc(self, method, **params):
        self.seq += 1
        self.send(dict(id=self.seq, method=method, params=params))
        while True:
            obj = self.next()
            if obj is None or 'method' in obj:
                if obj:
                    self.events.append(obj)
                continue
            if obj.get('id') == self.seq:
                if 'error' in obj:
                    raise RuntimeError(f"{method}: {obj['error']}")
                return obj.get('result') or {}

    def close(self):
        try:
            self.proc.stdin.close()
            self.proc.terminate()
            self.proc.wait(timeout=10)
        except (OSError, subprocess.TimeoutExpired):
            self.proc.kill()


def codex_fork(s, prompt, timeout=900):
    """Fork the window's Codex thread through the app-server, ask, and return (answer, error)."""
    server = AppServer([os.environ.get('AGENT_KIT_CODEX', 'codex'), 'app-server', '--listen', 'stdio://'],
                       s.get('cwd') or None, timeout)
    try:
        server.rpc('initialize', clientInfo=dict(name='agent-kit', title='agent-kit fork', version='1'))
        server.send(dict(method='initialized', params={}))
        thread = server.rpc('thread/fork', threadId=s['sid'], cwd=s.get('cwd') or os.getcwd(), approvalPolicy='never',
                            sandbox='read-only')['thread']['id']
        turn = server.rpc('turn/start', threadId=thread, input=[dict(type='text', text=prompt)])['turn']['id']
        answer, events = '', server.events
        while True:
            obj = events.pop(0) if events else server.next()
            if not obj:
                continue
            p = obj.get('params') or {}
            if p.get('threadId') not in (None, thread):
                continue
            if obj.get('method') == 'item/completed' and p.get('turnId') == turn and (p.get('item') or {}).get('type') == 'agentMessage':
                answer = p['item'].get('text', '')
            if obj.get('method') == 'turn/completed' and (p.get('turn') or {}).get('id') == turn:
                status = p['turn'].get('status')
                return (answer.strip(), '') if answer.strip() else ('', f'turn ended: {status}')
    except (OSError, RuntimeError, TimeoutError, ValueError, KeyError) as exc:
        return '', str(exc)
    finally:
        server.close()


def session_of(sid):
    from . import session
    s = session.load(sid)
    return s if s.get('sid') == sid else None


def answer(seat, qid, sid=''):
    """Run the fork of session `sid` (chosen when the question was asked) and record its answer."""
    from . import govern
    s = session_of(sid) if sid else latest_session(seat)
    q = next((x for x in store.read_json(govern.seatbox(seat), {}).get('items', []) if x['id'] == qid), None)
    if not s or not q:
        return 1
    prompt = t('fork.prompt', q=q['text'])
    started = time.time()
    text, err = (codex_fork if s.get('harness') == 'codex' else claude_fork)(s, prompt)
    if not text:
        with store.update_json(govern.seatbox(seat)) as d:
            for it in d.get('items', []):
                if it['id'] == qid:
                    it['for_user'] = True
                    it['fork_error'] = err
        sys.stderr.write(f'fork for {qid} failed: {err}\n')
        return 1
    govern.reply(seat, qid, text, by=f'fork {round(time.time() - started)}s')
    return 0
