"""What a window said. Governance does not put questions to a window: it reads the window's conversation
itself, from each harness's own record, so nothing reaches the window and nobody is interrupted.

    agent-kit transcript <window> [--tail N] [--paths]

prints the latest user and assistant messages of the window's recent sessions (Claude Code's session
.jsonl, Codex's rollout-*-<thread>.jsonl, Antigravity's transcript_full.jsonl), or only where they are.
"""
import json
import os
import re
from datetime import datetime
from pathlib import Path

from . import seats, store, wildcards


def scoped_session(s, domain, reg):
    # A harness's raw transcript can contain the whole conversation, including older turns.
    # A mixed or legacy session is never exposed through a domain lead's transcript view.
    seat, sid = s.get('seat', ''), s.get('sid', '')
    return bool(domain and s.get('transcript_domain') == domain and not s.get('transcript_mixed') and
                seats.domain(seat, sid, reg) == domain and
                s.get('transcript_epoch', '') == reg['seats'].get(seat, {}).get('domain_epoch', ''))


def readable_session(s, actor, reg):
    seat, recorded = s.get('seat', ''), s.get('transcript_domain', '')
    if not seats.authorize(*actor, 'history', (seat, recorded, s.get('transcript_epoch', '')), reg=reg):
        return False
    lead = seats.lead_domain(*actor, reg=reg)
    if lead:
        return scoped_session(s, lead, reg)
    # An ordinary session in a directory lead's seat cannot open the lead's mixed transcript.
    if (actor[0] == seat and seat.startswith('dir:') and reg['seats'].get(seat, {}).get('leads_domain')
            and actor[1] != s.get('sid')):
        return not s.get('transcript_mixed') and not seats.lead_domain(seat, s.get('sid', ''), reg)
    return True


def sessions_of(seat, n=3, *, actor=None):
    """The seat's most recently active sessions, newest first."""
    d = store.state('sessions')
    rows = [store.read_json(f, {}) for f in d.glob('*.json')] if d.exists() else []
    rows = [s for s in rows if s.get('seat') == seat and s.get('sid')]
    if actor is not None:
        reg = seats.registry()
        rows = [s for s in rows if readable_session(s, actor, reg)]
    return sorted(rows, key=lambda s: -s.get('touched', 0))[:n]


def path_of(s):
    """Where a session's conversation is kept ('' when the harness gave no record and none can be found)."""
    if s.get('transcript') and Path(s['transcript']).exists():
        return s['transcript']
    if s.get('harness') == 'codex':
        home = Path(os.environ.get('CODEX_HOME') or Path.home() / '.codex')
        root = wildcards.escape(str(home / 'sessions'))
        sid = wildcards.escape(s['sid'])
        found = sorted(wildcards.expand(f"{root}/*/*/*/rollout-*{sid}.jsonl"))
        return str(found[-1]) if found else ''
    return ''


def known_paths():
    paths = {}
    for f in store.state('sessions').glob('*.json'):
        s = store.read_json(f, {})
        if s.get('sid'):
            path = path_of(s)
            if path:
                paths.setdefault(str(Path(path).resolve()), []).append(s)
    return paths


def text_of(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return '\n'.join(str(x.get('text', '')) for x in content if isinstance(x, dict) and
                         x.get('type') in ('text', 'input_text', 'output_text'))
    return ''


def bootstrap_path(harness, sid):
    """Locate the native session record before a hook has reported its path."""
    if not re.fullmatch(r'[a-zA-Z0-9_-]+', sid):
        return None
    if harness == 'antigravity':
        root = Path.home() / '.gemini' / 'antigravity' / 'brain'
        pattern = f'{sid}/.system_generated/logs/transcript_full.jsonl'
    elif harness == 'claude':
        root = Path(os.environ.get('CLAUDE_CONFIG_DIR') or Path.home() / '.claude') / 'projects'
        pattern = f'*/{sid}.jsonl'
    elif harness == 'codex':
        root = Path(os.environ.get('CODEX_HOME') or Path.home() / '.codex') / 'sessions'
        pattern = f'*/*/*/rollout-*-{sid}.jsonl'
    else:
        return None
    matches = [p for p in root.glob(pattern) if p.is_file() and p.resolve() == root.resolve() / p.relative_to(root)]
    return matches[0] if len(matches) == 1 else None


def _bootstrap_user_text(row, harness, sid):
    if harness == 'antigravity' and row.get('type') == 'USER_INPUT' and row.get('source') == 'USER_EXPLICIT':
        return re.sub(r'^\s*<USER_REQUEST>\s*|\s*</USER_REQUEST>\s*$', '', text_of(row.get('content')))
    if harness == 'claude' and row.get('type') == 'user' and row.get('sessionId') == sid:
        if not (row.get('isMeta') or row.get('isSidechain') or 'toolUseResult' in row):
            return text_of((row.get('message') or {}).get('content'))
    if harness == 'codex' and row.get('type') == 'event_msg':
        payload = row.get('payload') or {}
        if payload.get('type') == 'user_message':
            return text_of(payload.get('message'))
        item = payload.get('item') or {}
        if payload.get('type') == 'item_completed' and payload.get('thread_id') == sid and item.get('type') == 'UserMessage':
            return text_of(item.get('content'))
    return ''


def bootstrap_prompts(harness, path, sid):
    """Yield timestamped user prompts from the exact session, excluding assistant and tool output."""
    if path is None:
        return
    try:
        with path.open(errors='replace') as f:
            if harness == 'codex':
                header = json.loads(f.readline())
                if header.get('type') != 'session_meta' or (header.get('payload') or {}).get('id') != sid:
                    return
            for line in f:
                try:
                    row = json.loads(line)
                    text = _bootstrap_user_text(row, harness, sid).strip()
                    if text and not text.startswith('<'):
                        stamp = row.get('created_at' if harness == 'antigravity' else 'timestamp', '')
                        date = datetime.fromisoformat(stamp.replace('Z', '+00:00'))
                        if date.tzinfo is not None:
                            yield date.timestamp(), text
                except (AttributeError, TypeError, ValueError, OverflowError):
                    continue
    except (OSError, AttributeError, ValueError):
        return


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


def render(seat, tail=40, paths_only=False, *, actor=None):
    rows = []
    for s in sessions_of(seat, actor=actor):
        p = path_of(s)
        rows.append(f"## {seats.label(seat)} · {s.get('harness', '?')} · {s.get('sid')} · {p or '-'}")
        if paths_only or not p:
            continue
        for role, text in messages(p)[-tail:]:
            rows.append(f"[{role}] {text[:1500]}")
    return '\n'.join(rows)
