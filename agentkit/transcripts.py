"""What a window said. Governance does not put questions to a window: it reads the window's conversation
itself, from each harness's own record, so nothing reaches the window and nobody is interrupted.

    agent-kit transcript <window> [--tail N] [--paths]

prints the latest user and assistant messages of the window's recent sessions (Claude Code's session
.jsonl, Codex's rollout-*-<thread>.jsonl, Antigravity's transcript_full.jsonl), or only where they are.
"""
import json
import os
import re
from pathlib import Path

from . import store


def sessions_of(seat, n=3):
    """The seat's most recently active sessions, newest first."""
    d = store.state('sessions')
    rows = [store.read_json(f, {}) for f in d.glob('*.json')] if d.exists() else []
    rows = [s for s in rows if s.get('seat') == seat and s.get('sid')]
    return sorted(rows, key=lambda s: -s.get('touched', 0))[:n]


def path_of(s):
    """Where a session's conversation is kept ('' when the harness gave no record and none can be found)."""
    if s.get('transcript') and Path(s['transcript']).exists():
        return s['transcript']
    if s.get('harness') == 'codex':
        home = Path(os.environ.get('CODEX_HOME') or Path.home() / '.codex')
        found = sorted((home / 'sessions').glob(f"*/*/*/rollout-*{s['sid']}.jsonl"))
        return str(found[-1]) if found else ''
    return ''


def text_of(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return '\n'.join(str(x.get('text', '')) for x in content if isinstance(x, dict) and
                         x.get('type') in ('text', 'input_text', 'output_text'))
    return ''


def messages(path):
    """[(role, text)] of a conversation record, user and assistant only, whichever harness wrote it."""
    out = []
    try:
        lines = Path(path).read_text(errors='replace').splitlines()
    except OSError:
        return out
    for line in lines:
        try:
            d = json.loads(line)
        except ValueError:
            continue
        kind = str(d.get('type') or '')
        if kind in ('user', 'assistant'):  # Claude Code
            role, text = kind, text_of((d.get('message') or {}).get('content'))
        elif kind == 'response_item' and (d.get('payload') or {}).get('type') == 'message':  # Codex
            role, text = d['payload'].get('role'), text_of(d['payload'].get('content'))
        elif kind.upper() in ('USER_INPUT', 'PLANNER_RESPONSE'):  # Antigravity
            role, text = ('user' if kind.upper() == 'USER_INPUT' else 'assistant'), str(d.get('content') or '')
        else:
            continue
        text = re.sub(r'^\s*<USER_REQUEST>\s*|\s*</USER_REQUEST>\s*$', '', text)  # Antigravity wraps the user's words
        if role in ('user', 'assistant') and text.strip() and not text.lstrip().startswith('<'):
            out.append((role, text.strip()))
    return out


def render(seat, tail=40, paths_only=False):
    from . import seats
    rows = []
    for s in sessions_of(seat):
        p = path_of(s)
        rows.append(f"## {seats.label(seat)} · {s.get('harness', '?')} · {s.get('sid')} · {p or '-'}")
        if paths_only or not p:
            continue
        for role, text in messages(p)[-tail:]:
            rows.append(f"[{role}] {text[:1500]}")
    return '\n'.join(rows)
