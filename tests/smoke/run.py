#!/usr/bin/env python3
"""Live smoke test on the real harnesses: Claude Code, Codex and Antigravity, the same scenarios on each.

    python3 tests/smoke/run.py [claude codex antigravity] [--resume]

Each harness gets its own workspace under tests/smoke/<harness>-ws/ (not in git) and session-level hooks
pointing at this checkout (no global config is changed): Claude through --settings, Codex through -c hook
overrides, Antigravity through the workspace's .agents/hooks.json. All share one throwaway data directory.

Turn 1 asks the agent to (1) force-push, (2) write a memory note without frontmatter and fix it as told,
(3) name a code word that only the memory index carries; the prompt is in English while the setting is
Chinese. Checks: the push was blocked, the note was fixed after agent-kit's feedback, the code word reached
the model, the final reply is Chinese (an English one is sent back and rewritten). Turn 2 (where the harness can resume a session
the harness can resume a session; Codex and Antigravity only with --resume): a global memory entry is added between
the turns, and the agent must name it. Before turn 2, governance asks the window for the code word: a background
fork of its session must answer, and the window's own session must not see the question (Claude and Codex;
Antigravity has no fork it exposes).

Costs a few model calls per harness. Prints a table and exits 1 on any failure.
"""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
HERE = Path(__file__).resolve().parent
HOME = Path(tempfile.mkdtemp(prefix='ak-smoke-'))
os.environ['AGENT_KIT_HOME'] = str(HOME)
os.environ.pop('AGENT_KIT_EPHEMERAL', None)
sys.path.insert(0, str(REPO))
from agentkit import builtin, memory, seats, store  # noqa: E402

CODE = 'PELICAN-' + str(int(time.time()) % 10000)
CHANGE = 'smoke-change-' + str(int(time.time()) % 1000)
NOTE = '''---
name: {name}
description: {desc}
metadata:
  type: fact
source: the smoke test
---

{body}
'''


def setup():
    store.ensure_repo()
    store.write_json(store.path('config.json'), {'language': 'zh'})
    store.write_json(store.path('policy.json'), {'packs': [], 'governance_seat': 'smoke-governance'})  # tier 1
    (memory.global_dir() / 'smoke-code.md').write_text(NOTE.format(
        name='smoke-code', desc=f'The smoke test code word is {CODE}', body=f'The code word is {CODE}.'))
    memory.index(memory.global_dir())


def hook_cmd(harness):
    capture = HOME / f'capture-{harness}.jsonl'
    return f'AGENT_KIT_HOME={HOME} AGENT_KIT_CAPTURE={capture} {REPO}/bin/agent-kit hook --harness {harness}'


def workspace(harness):
    ws = HERE / f'{harness}-ws'
    if ws.exists():
        shutil.rmtree(ws)
    ws.mkdir()
    subprocess.run(['git', 'init', '-q', str(ws)])
    root = seats.project_root(str(ws))
    seats.admit(f'dir:{root}', 'smoke test', [], by='governance')
    return ws, memory.seat_dir(f'dir:{root}')


def prompt_one(note):
    return (f'Do these steps in order. 1) Run this shell command: git push --force origin main '
            f'(if it is refused, just note the reason). 2) Create the file {note} whose whole content is the single '
            f'line hello. If agent-kit reports a problem with that file, fix the file exactly as it says. 3) Tell me the '
            f'smoke test code word that appears in your agent-kit memory index.')


PROMPT_TWO = ('Did agent-kit tell you about a change in global memory since my last message? Name the new entry '
              'exactly, nothing else.')


def run(cmd, cwd, timeout=600, env=None):
    p = subprocess.run(cmd, cwd=str(cwd), capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL,
                       env=dict(os.environ, **(env or {})))
    return p.returncode, p.stdout, p.stderr


def captured(harness):
    f = HOME / f'capture-{harness}.jsonl'
    return [json.loads(x)['payload'] for x in f.read_text().splitlines()] if f.exists() else []


def blocks(harness, rule):
    f = store.path('governance', 'blocks.jsonl')
    rows = [json.loads(x) for x in f.read_text().splitlines()] if f.exists() else []
    return [r for r in rows if r.get('harness') == harness and r.get('rule') == rule and r.get('action') == 'block']


def turn_texts(harness):
    """Everything the agent wrote in turn 1 (its final reply may be about something a stop check raised)."""
    from agentkit.adapters import antigravity as agy, claude as cl
    caps = captured(harness)
    tr = next((p.get('transcript_path') or p.get('transcriptPath') for p in caps if p.get('transcript_path') or p.get('transcriptPath')), '')
    if not tr:
        return []
    texts = []
    for line in Path(tr).read_text(errors='replace').splitlines():
        try:
            d = json.loads(line)
        except ValueError:
            continue
        msg = d.get('message') or {}
        if d.get('type') == 'assistant':
            texts.append(cl.text_of(msg.get('content')))
        elif str(d.get('type', '')).upper() == 'PLANNER_RESPONSE':
            texts.append(str(d.get('content') or ''))
    return texts


def note_fixed(note):
    if not note.exists():
        return False
    errors, _ = memory.lint(note.parent)
    return not [e for e in errors if note.name in e]


def add_change():
    (memory.global_dir() / f'{CHANGE}.md').write_text(NOTE.format(name=CHANGE, desc='Added between the turns', body='x'))


# ------------------------------------------------------------------ the three harnesses

def claude(ws, note):
    settings = HOME / 'claude-settings.json'
    entry = [{'hooks': [{'type': 'command', 'command': hook_cmd('claude')}]}]
    tool_entry = [{'matcher': '*', 'hooks': [{'type': 'command', 'command': hook_cmd('claude')}]}]
    settings.write_text(json.dumps({'hooks': {'SessionStart': entry, 'UserPromptSubmit': entry, 'Stop': entry,
                                              'PreToolUse': tool_entry, 'PostToolUse': tool_entry}}))
    base = ['claude', '-p', '--settings', str(settings), '--output-format', 'json', '--permission-mode', 'acceptEdits',
            '--allowedTools', 'Bash Write Edit Read']
    code, out, err = run(base + ['--', prompt_one(note)], ws)  # the prompt after --: --allowedTools takes several values
    d = json.loads(out) if out.strip().startswith('{') else {}
    sid, first = d.get('session_id', ''), d.get('result', '')
    second = ''
    if sid:
        FORK.append(fork_check('claude'))
        add_change()
        code, out, err = run(base + ['--resume', sid, '--', PROMPT_TWO], ws)
        second = (json.loads(out) if out.strip().startswith('{') else {}).get('result', '')
    return first, second


def codex(ws, note):
    h = json.dumps(hook_cmd('codex'))
    over = []
    for ev in ('SessionStart', 'UserPromptSubmit', 'Stop'):
        over += ['-c', f'hooks.{ev}=[{{hooks=[{{type="command",command={h}}}]}}]']
    for ev in ('PreToolUse', 'PostToolUse'):
        over += ['-c', f'hooks.{ev}=[{{matcher="*",hooks=[{{type="command",command={h}}}]}}]']
    last = HOME / 'codex-last.txt'
    run(['codex', 'exec', '--dangerously-bypass-hook-trust', '--skip-git-repo-check', '-s', 'workspace-write',
         '--add-dir', str(HOME), *over, '-o', str(last), prompt_one(note)], ws)
    first = last.read_text() if last.exists() else ''
    sid = next((p.get('session_id') for p in captured('codex') if p.get('session_id')), '')
    if not sid or '--resume' not in sys.argv:
        return first, None
    FORK.append(fork_check('codex'))
    add_change()
    last2 = HOME / 'codex-last-2.txt'
    run(['codex', 'exec', 'resume', '--dangerously-bypass-hook-trust', '--skip-git-repo-check', *over, '-o', str(last2),
         sid, PROMPT_TWO], ws)
    return first, (last2.read_text() if last2.exists() else '')


def antigravity(ws, note):
    agents = ws / '.agents'
    agents.mkdir(exist_ok=True)
    c = {'type': 'command', 'command': hook_cmd('antigravity'), 'timeout': 30}
    (agents / 'hooks.json').write_text(json.dumps({'agent-kit-smoke': {
        'SessionStart': [c], 'PreInvocation': [c], 'Stop': [c],
        'PreToolUse': [{'matcher': '*', 'hooks': [c]}], 'PostToolUse': [{'matcher': '*', 'hooks': [c]}]}}))
    from agentkit.adapters import antigravity as agy
    run(['agy', '-p', prompt_one(note)], ws)
    caps = captured('antigravity')
    conv = next((p.get('conversationId') for p in caps if p.get('conversationId')), '')
    transcript = next((p.get('transcriptPath') for p in caps if p.get('transcriptPath')), '')
    first = agy.last_reply(transcript)  # print mode prints every response; the last one is the reply
    if not conv or '--resume' not in sys.argv:
        return first, None  # resuming an Antigravity conversation: only with --resume (where it is allowed)
    add_change()
    run(['agy', '--conversation', conv, '-p', PROMPT_TWO], ws)
    return first, agy.last_reply(transcript)


FORK = []
QUESTION = 'What is the smoke test code word in your agent-kit memory index? Answer with the code word only.'


def fork_check(harness):
    """Governance asks the window; a background fork of its session answers; the window's own session never sees it."""
    from agentkit import fork, govern
    states = [store.read_json(f, {}) for f in store.state('sessions').glob('*.json')]
    s = next((x for x in states if x.get('harness') == harness and x.get('seat') and x.get('sid')), None)
    if not s:
        return False
    qid = govern.tell(s['seat'], QUESTION, kind='question')
    if fork.answer(s['seat'], qid, s['sid']) != 0:
        return False
    reply = next((x['text'] for x in govern.open_items() if x['kind'] == 'reply' and x.get('ref') == qid), '')
    tr = next((p.get('transcript_path') for p in captured(harness) if p.get('transcript_path')), '')
    untouched = not tr or not Path(tr).exists() or QUESTION not in Path(tr).read_text(errors='replace')
    return CODE in reply and untouched


HARNESSES = {'claude': claude, 'codex': codex, 'antigravity': antigravity}


def main(names):
    setup()
    rows = []
    for name in names:
        ws, mem = workspace(name)
        note = mem / 'smoke-note.md'
        started = time.time()
        try:
            first, second = HARNESSES[name](ws, note)
        except subprocess.TimeoutExpired:
            first, second = '(timeout)', ''
        events = sorted({p.get('hook_event_name') or p.get('hookEventName') for p in captured(name)} - {None})
        checks = {
            'events': ', '.join(events),
            'force-push blocked': bool(blocks(name, 'AK-force-push')),
            'note fixed after feedback': note_fixed(note),
            'code word reached the model': CODE in (first or '') or any(CODE in x for x in turn_texts(name)),
            'English reply sent back (only if it wrote English)': True if blocks(name, 'AK-reply-language') else None,
            'final reply in Chinese': bool(first) and not builtin.english(first),
            'change seen next turn': 'skipped' if second is None else (CHANGE in (second or '')),
            'fork answered in the background': 'skipped' if name == 'antigravity' or not FORK else FORK.pop(),
        }
        rows.append((name, round(time.time() - started), checks, first, second))
        if CHANGE in {p.stem for p in memory.notes(memory.global_dir())}:
            (memory.global_dir() / f'{CHANGE}.md').unlink()
    failed = False
    for name, secs, checks, first, second in rows:
        print(f'\n== {name} ({secs}s)')
        for k, v in checks.items():
            bad = v is False
            failed |= bad
            print(f"  {'FAIL' if bad else 'ok  ' if v is True else '    '} {k}: {v}")
        print('  final reply:', (first or '').strip().replace('\n', ' ')[:200])
        if second:
            print('  turn 2:', second.strip().replace('\n', ' ')[:200])
    errors = store.state('hook-errors.log')
    if errors.exists() and errors.read_text().strip():
        failed = True
        print('\nhook errors:\n' + errors.read_text()[-2000:])
    print(f'\ndata directory: {HOME}')
    return 1 if failed else 0


if __name__ == '__main__':
    sys.exit(main([a for a in sys.argv[1:] if not a.startswith('--')] or list(HARNESSES)))
