"""Governance asks a seat something without disturbing it: a background fork of the seat's latest session
reads the question with that session's full context and answers; the answer goes to the governance inbox.
The window itself never sees the question, and its own conversation is not touched.

Only harnesses that can fork a session non-interactively are used (Claude Code: `claude -p --resume <id>
--fork-session`). Elsewhere `start` returns False and the question goes to the user in the weekly digest.
The fork runs as an ephemeral session (AGENT_KIT_EPHEMERAL=1) with file-changing tools switched off.
"""
import os
import shutil
import subprocess
import sys
import time

from . import config, store
from .i18n import t

FORKABLE = ('claude',)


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
    if not s or s.get('harness') not in FORKABLE or not shutil.which('claude'):
        return False
    exe = str(store.REPO / 'bin' / 'agent-kit')
    with open(store.state('fork.log'), 'a') as log:
        subprocess.Popen([exe, 'fork-answer', seat, qid, s['sid']], stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                         start_new_session=True, env=dict(os.environ, AGENT_KIT_EPHEMERAL='1'))
    return True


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
    cmd = ['claude', '-p', '--resume', s['sid'], '--fork-session', '--output-format', 'text',
           '--disallowedTools', 'Bash,Edit,Write,NotebookEdit,MultiEdit', '--', prompt]
    started = time.time()
    try:
        p = subprocess.run(cmd, cwd=s.get('cwd') or None, capture_output=True, text=True, timeout=900,
                           stdin=subprocess.DEVNULL, env=dict(os.environ, AGENT_KIT_EPHEMERAL='1'))
        text = p.stdout.strip() if p.returncode == 0 else ''
        err = '' if text else (p.stderr.strip()[-300:] or f'exit {p.returncode}')
    except (OSError, subprocess.TimeoutExpired) as exc:
        text, err = '', str(exc)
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
