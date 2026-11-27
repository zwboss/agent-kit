"""The one hook entry point: `agent-kit hook --harness <name>` reads the harness payload on stdin,
turns it into a unified event, runs the core, and answers in the harness's own format.

The core fails open: any internal error lets the agent continue and is written to state/hook-errors.log,
so a bug in agent-kit never stops someone's work. `agent-kit off` pauses everything except logging.
"""
import json
import os
import re
import sys
import time
import traceback
from pathlib import Path

from . import adapters, config, govern, memory, norms, rules, seats, session, store, todo
from .i18n import t


def paused(project_root, sid):
    p = store.read_json(store.state('paused.json'), {})
    return bool(p.get('all') or project_root in p.get('projects', []) or sid in p.get('sessions', []))


def heartbeat(harness, event):
    with store.update_json(store.state('heartbeat.json')) as h:
        h.setdefault(harness, {})[event or 'unknown'] = store.now()


def context(e, s):
    seat = seats.identify(e, s)
    gov = seats.is_governance(seat)
    return {'seat': seat, 'tier': seats.tier(), 'tags': seats.tags(seat), 'governance': gov or seats.tier() == 0,
            'registered': seats.registered(seat, e.get('session', '')), 'project': s.get('project', ''),
            'state': s, 'harness': e['harness']}


def who(ctx):
    return seats.label(ctx['seat']) if ctx.get('seat') else 'unknown'


# ------------------------------------------------------------------ events

def on_session_start(e, s, ctx):
    r = {'inject': []}
    status = seats.on_session_start(ctx['seat'], e['session'])
    ctx.update(governance=seats.is_governance(ctx['seat']) or seats.tier() == 0, tier=seats.tier(),
               registered=seats.registered(ctx['seat'], e['session']))
    if status == 'admitted' and seats.tier() >= 1:
        govern.add('admit-review', t('seat.admitted-auto', seat=seats.label(ctx['seat'])), ctx['seat'], ctx['project'],
                   ref=ctx['seat'], dedupe=f"admit:{ctx['seat']}")
    elif status == 'pending':
        govern.add('admit', t('seat.waiting', seat=seats.label(ctx['seat'])), ctx['seat'], ctx['project'],
                   ref=ctx['seat'], dedupe=f"admit:{ctx['seat']}")
    norms.changes(s, ctx['project'], record_only=True)
    lines = []
    if (ctx['tier'] >= 1 and config.feature('session_context')) or status == 'pending':
        lines.append(seat_line(ctx, status))
    if config.feature('norms'):
        lines += norms.session_text(e['harness'], ctx['project'])
        lines.append(t('session.precedence'))
    budget = config.budget('session_total') or 10000
    if config.feature('memory'):
        lines.append(memory_line(ctx, budget // 3))
    if config.feature('todo'):
        lines += todo_lines(ctx)
    if ctx['governance']:
        lines += inbox_lines()
    lines += mine_pending(ctx)
    lines += seat_messages(ctx)
    if e.get('reason') == 'compact':
        lines.append(t('session.after-compact', seat=who(ctx)))
    lines += daily_lines(ctx, s)
    text = '\n'.join(x for x in lines if x)
    if len(text) > budget:
        text = text[:budget].rsplit('\n', 1)[0] + '\n' + t('session.cut')
    r['inject'].append(text)
    return r


def seat_line(ctx, status):
    reg = seats.registry()
    me = ctx['seat']
    if status == 'pending':
        return t('seat.pending-line', seat=seats.label(me), gov=seats.label(seats.governance()))
    others = '; '.join(f"{seats.label(k)}: {v.get('duty') or t('seat.no-duty')}" for k, v in sorted(reg['seats'].items()) if k != me)
    role = t('seat.role-governance') if seats.is_governance(me) else t('seat.role-work')
    return t('seat.line', seat=seats.label(me), role=role, duty=seats.duty(me) or t('seat.no-duty'),
             others=others or '-', gov=seats.label(seats.governance()))


def memory_line(ctx, budget):
    idx = memory.index_text(ctx['seat'], budget)
    key = 'memory.how-governance' if ctx['governance'] else 'memory.how'
    how = t(key, glob=memory.global_dir(), mine=memory.seat_dir(ctx['seat']))
    return (idx + '\n' + how) if idx else how


def todo_lines(ctx):
    items = todo.mine(ctx['seat'])
    head = t('todo.how', file=todo.file_of(ctx['seat']))
    if not items:
        return [head]
    return [head, t('todo.mine', n=len(items)) + ''.join(f"\n- {it['title'][:100]}" for it in items[:10])]


def seat_messages(ctx):
    """What governance told or asked this seat since its last message."""
    msgs = govern.deliver(ctx['seat'])
    if not msgs:
        return []
    return [t('seatbox.head', n=len(msgs)) + ''.join(
        f"\n- {m['id']} " + (t('seatbox.question') if m['kind'] == 'question' else '') + m['text'] for m in msgs)]


def inbox_lines():
    items = govern.open_items()
    if not items:
        return []
    blocking = [x for x in items if x.get('blocking')]
    return [t('inbox.line', n=len(items), b=len(blocking)) +
            ''.join(f"\n- {x['id']} [{x['kind']}] {x['text'][:90]}" for x in (blocking + [y for y in items if not y.get('blocking')])[:8])]


def mine_pending(ctx):
    mine = [x for x in govern.open_items() if x['kind'] == 'proposal' and x.get('seat') == ctx['seat']]
    return [t('proposal.pending', ids=', '.join(x['id'] for x in mine), text='; '.join(x['text'][:60] for x in mine[:3]))] if mine else []


def daily_lines(ctx, s):
    st = store.read_json(store.state('daily.json'), {})
    rows = [x for x in st.get('todo', []) if x['state'] in ('changed', 'due', 'stale', 'unapproved')
            and x.get('seat') == ctx['seat']]
    if not rows or s.get('daily_told') == st.get('checked'):
        return []
    s['daily_told'] = st.get('checked')
    return [t('daily.todo-changed') + ''.join(f"\n- [{x['state']}] {x['title']} ({x['output'] or '-'})" for x in rows)]


def on_user_turn(e, s, ctx):
    session.new_turn(s, e.get('prompt', ''))
    r = {'inject': []}
    pats = config.policy().get('patterns', {})
    said = e.get('prompt', '')
    flags = []
    if said and not said.lstrip().startswith('<'):
        if pats.get('correction') and re.search(pats['correction'], said, re.I):
            flags.append('correction')
            govern.record_error('correction', ctx['seat'], ctx['project'], said=said)
        if pats.get('standing') and re.search(pats['standing'], said, re.I):
            flags.append('standing')
        store.append_line(store.state('prompts.jsonl'), json.dumps(
            {'t': store.now(), 'seat': ctx['seat'], 'flags': flags, 'prompt': said[:600]}, ensure_ascii=False))
    for f, text in norms.changes(s, ctx['project']):
        r['inject'].append(t('norms.changed', f=f) + f'\n<updated-norms path="{f}">\n{text}\n</updated-norms>')
    r['inject'] += session.take(s)
    if ctx['governance'] and ctx['tier'] >= 1:
        items = govern.open_items()
        key = f"{len(items)}|{','.join(x['id'] for x in items[-3:])}"
        if items and s.get('inbox_told') != key:
            s['inbox_told'] = key
            r['inject'] += inbox_lines()
    r['inject'] += daily_lines(ctx, s)
    r['inject'] += seat_messages(ctx)
    return r


def on_before_tool(e, s, ctx):
    s['tool_started'] = time.time()
    blocks, reminders, trials = rules.run(e, ctx)
    for rule, msg in blocks + reminders + trials:
        action = 'block' if (rule, msg) in blocks else 'remind' if (rule, msg) in reminders else 'trial'
        rules.log_block(e, ctx, rule, action, msg)
    for rule, msg in blocks:
        n = s['blocks'].get(rule, 0) + 1
        s['blocks'][rule] = n
        if n == 2:  # the same rule twice in one turn: the agent is trying another way round it
            govern.record_error('repeated-block', ctx['seat'], ctx['project'], context=f'{rule}: {msg[:200]}', key=rule)
    for rule, msg in reminders:
        session.queue(s, f'[{rule}] {msg}')
    if not blocks:
        for st, f, name, desc in memory.recall(e.get('tool'), ctx['seat']):
            if session.once(s, f'recall:{st}/{f}'):
                session.queue(s, t('memory.recall', name=name, desc=desc, path=Path(st) / f))
                memory.mark_used(Path(st) / f)
    tl = e.get('tool') or {}
    if tl.get('kind') == 'read':
        for p in tl.get('paths', []):
            if memory.store_of(p):
                memory.mark_used(p)
    return {'block': blocks}


def changed_since(since, project_root):
    """Memory, to-do, norm and policy files modified since `since`: writes made by shell commands
    (printf > file, sed -i, mv) never show up as a file-write tool."""
    files = [norms.global_file(), store.path('policy.json')] + norms.project_files(project_root) + todo.all_files()
    files += [p for p in store.path('seats').glob('*/todo.md')] if store.path('seats').exists() else []
    for d in memory.all_stores():
        files += memory.notes(d)
    out = []
    for f in files:
        try:
            if f.stat().st_mtime >= since - 1:
                out.append(str(f))
        except OSError:
            continue
    return out


def on_after_tool(e, s, ctx):
    tl = e.get('tool') or {}
    feedback = []
    me = who(ctx)
    paths = list(tl.get('paths', []))
    if tl.get('kind') in ('shell', 'other') and not rules.read_only(tl.get('command', '')):
        paths += [p for p in changed_since(s.get('tool_started') or time.time(), ctx['project']) if p not in paths]
    else:
        base = e.get('cwd') or ctx['project'] or '.'
        paths = [p if Path(p).expanduser().is_absolute() else str(Path(base) / p) for p in paths]
    for p in paths:
        if config.extra_match(p, 'todo_files_extra'):
            s['touched_todo'] = True
        if config.extra_match(p, 'durable_paths_extra'):
            s['touched_durable'] = True
        if memory.store_of(p):
            s['touched_durable'] = True
            if config.feature('memory'):
                feedback += memory.after_write(p, me)
                if memory.is_global(memory.store_of(p)):
                    feedback += govern.hold_new_rule(p)
            tell_owner(p, ctx)
        elif todo.is_todo_file(p):
            s['touched_todo'] = True
            if config.feature('todo'):
                feedback += todo.after_write(p, me)
            tell_owner(p, ctx)
        else:
            k = norms.kind(p, ctx['project']) if config.feature('norms') else None
            if k:
                s['touched_durable'] = True
                feedback += norms.problems(p, k)
                if k == 'global' and not feedback:
                    norms.render(config.config().get('harnesses'))
                    store.commit('norms: global', me)
            elif Path(p).expanduser().resolve() == store.path('policy.json').resolve():
                s['touched_durable'] = True
                feedback += govern.guard_policy_write(p)
                store.commit('policy', me)
            elif str(Path(p).expanduser().resolve()).startswith(str(store.path('rules').resolve())):
                s['touched_durable'] = True
                store.commit(f'rules: {Path(p).name}', me)
        if tl.get('kind') == 'write':
            s['edits'][p] = s['edits'].get(p, 0) + 1
            if s['edits'][p] == 4:
                govern.record_error('rework', ctx['seat'], ctx['project'], context=t('error.rework', f=p), key=f'rework:{Path(p).name}')
    cmd = tl.get('command', '') if tl.get('kind') == 'shell' else ''
    if cmd:
        shell_effects(cmd, s, ctx)
    r = {'feedback': feedback}
    if e['harness'] == 'antigravity':  # PostToolUse cannot reach the model: hold for the next step
        for f in feedback:
            session.queue(s, f)
        return {}
    r['inject'] = session.take(s)
    return r


def tell_owner(p, ctx):
    """Governance changed a seat's own memory or to-dos: that seat hears about it at its next message."""
    own = memory.owner(p)
    if own and own not in ('global', ctx['seat']) and not own.startswith('seat-dir:'):
        govern.tell(own, t('seatbox.changed', f=Path(p).name, by=who(ctx)), ref=str(p))


def shell_effects(cmd, s, ctx):
    pats = config.policy().get('patterns', {})
    if re.search(r'\bgit\b[^;&|\n]*\bpush\b(?![^;&|\n]*--dry-run)', cmd):
        s['pushed'], s['ci_checked'] = True, False
    if re.search(r'\bgh run (?:watch|view|list)\b|\bgh pr checks\b|\bci-status\b', cmd):
        s['ci_checked'] = True
    if re.search(r'\bagent-kit\s+todo\b', cmd) or 'todo.md' in cmd and not rules.read_only(cmd):
        s['touched_todo'] = True
    if not rules.read_only(cmd):
        for w in rules.words(cmd):
            if config.extra_match(w, 'todo_files_extra'):
                s['touched_todo'] = True
            if config.extra_match(w, 'durable_paths_extra'):
                s['touched_durable'] = True
    if re.search(r'\bagent-kit\s+(?:propose|memory|norms|rules|seat|error)\b', cmd):
        s['touched_durable'] = True
        if 'propose' in cmd:
            s['proposed'] = True
    if pats.get('revert') and re.search(pats['revert'], cmd):
        govern.record_error('revert', ctx['seat'], ctx['project'], context=cmd[:300])
    # Bash edits to memory, to-do or norm files bypass the write hook: check those stores now.
    if not rules.read_only(cmd) and str(store.home()) in cmd.replace('~', str(Path.home())):
        for d in memory.all_stores():
            if str(d) in cmd.replace('~', str(Path.home())) or d.parent.name in cmd:
                memory.index(d)
        store.commit('sync: changes made from the shell', who(ctx))


def on_turn_stop(e, s, ctx):
    pats = config.policy().get('patterns', {})
    reply = e.get('reply', '')
    if reply and pats.get('retraction') and re.search(pats['retraction'], reply, re.I) and session.once(s, f"retract:{s.get('turn_start')}"):
        govern.record_error('retraction', ctx['seat'], ctx['project'], said=s.get('prompt', '')[:200], context=reply[:400])
    blocks, reminders, trials = rules.run(e, ctx)
    out = []
    for rule, msg in blocks:
        if rule in s['stop_blocked']:  # each stop rule sends the agent back at most once per turn
            continue
        s['stop_blocked'].append(rule)
        rules.log_block(e, ctx, rule, 'block', msg)
        out.append((rule, msg))
    for rule, msg in reminders:
        session.queue(s, f'[{rule}] {msg}')
    s['continuing'] = bool(out)  # Antigravity: the continuation after a stop block is the same turn
    return {'block': out}


def on_pre_invocation(e, s, ctx):
    """Antigravity: a new user turn, or the next step of the same turn."""
    new = e.get('prompt', '') != s.get('prompt', '') or (e.get('invocation', 0) == 0 and not s.get('continuing'))
    if new:
        s['continuing'] = False
        e['event'] = 'user_turn'
        return on_user_turn(e, s, ctx)
    e['event'] = 'step'
    return {'inject': session.take(s)}


HANDLERS = {'session_start': on_session_start, 'user_turn': on_user_turn, 'before_tool': on_before_tool,
            'after_tool': on_after_tool, 'turn_stop': on_turn_stop, 'pre_invocation': on_pre_invocation,
            'step': lambda e, s, ctx: {'inject': session.take(s)}}


def handle(harness, data):
    """Run the core on one payload. Returns (stdout, stderr, exit code)."""
    ad = adapters.get(harness)
    e = ad.parse(data)
    if not e.get('event'):
        return ('{}' if harness == 'antigravity' else ''), '', 0
    sid = e.get('session', '')
    s = session.load(sid)
    store.ensure_repo()
    heartbeat(harness, e['event'])
    ctx = context(e, s)
    if paused(ctx['project'], sid):
        if e['event'] == 'before_tool':  # what would have been blocked is still recorded
            for rule, msg in rules.run(e, ctx)[0]:
                rules.log_block(e, ctx, rule, 'paused', msg)
        session.save(sid, s)
        return ad.render(e, {})
    r = HANDLERS[e['event']](e, s, ctx)
    session.save(sid, s)
    return ad.render(e, r)


def main(harness):
    try:
        raw = sys.stdin.read()
        data = json.loads(raw) if raw.strip() else {}
    except ValueError:
        return 0
    capture = os.environ.get('AGENT_KIT_CAPTURE')  # contract work: keep the raw payloads a harness really sends
    if capture:
        try:
            with open(capture, 'a') as f:
                f.write(json.dumps({'harness': harness, 'payload': data}, ensure_ascii=False) + '\n')
        except OSError:
            pass
    try:
        out, err, code = handle(harness, data)
    except Exception:  # fail open
        try:
            store.append_line(store.state('hook-errors.log'), f'{time.strftime("%F %T")} {harness}\n{traceback.format_exc()}')
        except OSError:
            pass
        return 0
    if out:
        sys.stdout.write(out + ('\n' if not out.endswith('\n') else ''))
    if err:
        sys.stderr.write(err + '\n')
    return code
