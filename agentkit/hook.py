"""The one hook entry point: `agent-kit hook --harness <name>` reads the harness payload on stdin,
turns it into a unified event, runs the core, and answers in the harness's own format.

Every event of a session runs under that session's lock, with tool paths made absolute against the session's
working directory, and everything it wrote that passed its checks is committed once at the end.

What a session is given, and when (windows are expected to stay open for a long time):
  session start   the full picture: duty, norms (only where the harness does not load them itself), memory
                  index, to-dos, messages, and for governance the inbox;
  after compaction what the harness does not restore by itself: duty, memory index, a pointer to the
                  to-dos (norms come back natively);
  every message   only what changed: norms, global memory, this window's memory, to-dos or duty changed
                  by anyone but this session (each session compares the files with what it was shown), new
                  messages.
Before each user message the core checks that the base picture was given since the last start or
compaction, and gives it then if not (a hook that failed, a harness without that event).

The core fails open: any internal error lets the agent continue and is written to state/hook-errors.log,
so a bug in agent-kit never stops someone's work. `agent-kit off` pauses everything except logging.
"""
import contextlib
import hashlib
import io
import json
import os
import re
import sys
import time
import traceback
from pathlib import Path

from . import activity, adapters, builtin, config, govern, journal, memory, norms, onboarding, rules, seats, session, store, todo
from .i18n import t

NO_COMPACT_EVENT = ('antigravity',)
QUESTION_TOOLS = ('AskUserQuestion', 'request_user_input', 'ask_question', 'ask_user')


def paused(project_root, sid):
    p = store.read_json(store.state('paused.json'), {})
    return bool(p.get('all') or project_root in p.get('projects', []) or sid in p.get('sessions', []))


def heartbeat(harness, event, ms):
    with store.update_json(store.state('heartbeat.json')) as h:
        h.setdefault(harness, {})[event or 'unknown'] = {'at': store.now(), 'ms': round(ms)}


def context(e, s):
    seat = seats.identify(e, s)
    eph = bool(s.get('ephemeral'))
    tier = seats.tier()
    gov = not eph and (seats.is_governance(seat, e.get('session', '')) or tier == 0)
    return {'seat': seat, 'tier': tier, 'tags': seats.tags(seat) if seat else [], 'governance': gov,
            'registered': eph or seats.registered(seat, e.get('session', '')), 'project': s.get('project', ''),
            'state': s, 'harness': e['harness'], 'ephemeral': eph, 'cwd': e.get('cwd', ''), 'commit': []}


def judge(seat, cwd, command='', write='', text='', harness='claude'):
    """What the rules say to a command or a write from a window, before it runs: the hook's own judgement
    (the same event, the same context, the same rules), with nothing recorded. No block line, no mistake
    signal, no session state, no heartbeat: governance tries a rule without leaving traces in a window's name.
    Returns (blocks, reminders, trials)."""
    ad = adapters.get(harness)
    data = {'hook_event_name': 'PreToolUse', 'session_id': '', 'cwd': cwd, 'transcript_path': ''}
    data.update({'tool_name': 'Bash', 'tool_input': {'command': command}} if command else
                {'tool_name': 'Write', 'tool_input': {'file_path': write, 'content': text}})
    e = ad.parse(data)
    adapters.normalize(e)
    s = {k: (v if not isinstance(v, (list, dict)) else type(v)()) for k, v in session.TURN_FIELDS.items()}
    s.update(seat=seat, project=seats.project_root(cwd))
    return rules.run(e, context(e, s))


def who(ctx):
    return seats.label(ctx['seat']) if ctx.get('seat') else 'unknown'


def keep(ctx, path, message):
    """Commit `path` at the end of this event (its checks passed)."""
    ctx['commit'].append((str(path), message))


# ------------------------------------------------------------------ what a session is given

def base_parts(e, s, ctx, full):
    """The base picture, most important first. `full` at session start, short after compaction."""
    parts = []
    if ctx['tier'] >= 1 and (config.feature('session_context') or not ctx['registered']):
        parts.append(seat_line(ctx, s.get('seat_status', '')) if full else t('seat.short', seat=who(ctx),
                                                                               duty=seats.duty(ctx['seat']) or t('seat.no-duty')))
    if config.feature('norms'):
        parts += norms.session_text(e['harness'], ctx['project'])
        if full:
            parts.append(t('session.precedence'))
    if full:
        if ctx['tier'] == 0 and e.get('reason') != 'compact' and onboarding.status() == 'pending' and \
                session.once(s, 'onboarding-hint'):
            parts.append(t('setup.hint'))
        parts.append(MESSAGES)  # taken out of the box in give_base, with the room that is left
    if config.feature('memory'):
        parts.append(memory_line(ctx, e['harness']))
    if config.feature('todo'):
        parts += todo_lines(ctx, full)
    if ctx['tier'] >= 1 and (ctx['governance'] or 'journal' in ctx['tags']):
        parts += inbox_lines(ctx) if full else inbox_pointer(ctx)
        s['inbox_told'] = inbox_key(ctx)
    if full:
        parts += mine_pending(ctx)
        parts += duty_question(ctx)
    return parts


MESSAGES = object()


def give_base(e, s, ctx, full, budget=None):
    budget = budget or config.budget('session_total') or 10000
    out, used = [], 0
    for part in base_parts(e, s, ctx, full):
        if part is MESSAGES:
            room = min(2000, budget - used)
            part = '\n'.join(seat_messages(ctx, room)) if room > 200 else ''
        if not part:
            continue
        if used + len(part) > budget:
            out.append(t('session.cut'))
            break
        out.append(part)
        used += len(part)
    s['base_at'] = time.time()
    s['turns_since_base'] = 0
    return '\n'.join(out)


def seat_line(ctx, status):
    if ctx['tier'] == 0:
        return ''
    entries = seats.registry()['seats']
    me = ctx['seat']
    gov = seats.governance()
    gov_label = seats.label(gov, entries) if gov else '-'
    if status == 'pending' or not ctx['registered']:
        return t('seat.pending-line', seat=seats.label(me, entries), gov=gov_label)
    others = '; '.join(f"{seats.label(k, entries)}: {v.get('duty') or t('seat.no-duty')}" for k, v in sorted(entries.items()) if k != me)
    role = 'work'
    if ctx['governance']:
        role = 'governance'
    elif 'journal' in ctx['tags']:
        role = 'journal'
    reads = seats.read_scope(me)
    return t('seat.line', seat=seats.label(me, entries), role=t(f'seat.role-{role}'), duty=seats.duty(me) or t('seat.no-duty'),
             others=others or '-', gov=gov_label) + (t('seat.read-scope', dirs=', '.join(reads)) if reads else '')


def memory_line(ctx, harness):
    """The memory index this session needs from us (global memory comes natively where it is rendered)."""
    native = norms.rendered(harness)
    idx = memory.index_text(ctx['seat'], (config.budget('session_total') or 10000) // 3, with_global=not native)
    key = 'memory.how-governance' if ctx['governance'] else 'memory.how'
    how = t(key, glob=memory.global_dir(), mine=memory.seat_dir(ctx['seat'])) if ctx['seat'] else ''
    return '\n'.join(x for x in (idx, t('memory.starting-point') if idx else '', how) if x)


def todo_lines(ctx, full):
    if not ctx['seat']:
        return []
    items = todo.mine(ctx['seat'])
    f = todo.file_of(ctx['seat'])
    if not full:
        return [t('todo.pointer', n=len(items), file=f)]
    head = t('todo.how', file=f)
    if not items:
        return [head]
    return [head, t('todo.mine', n=len(items)) + ''.join(f"\n- {it['title'][:100]}" for it in items[:10])]


def seat_messages(ctx, limit=2000):
    """What governance told this seat since its last message (only what fits is marked delivered)."""
    if not ctx['seat']:
        return []
    msgs = govern.deliver(ctx['seat'], limit)
    if not msgs:
        return []
    for m in msgs:
        activity.log(ctx['seat'], 'message', m['text'][:300])
    return [t('seatbox.head', n=len(msgs)) + ''.join(f"\n- {m['id']} {m['text']}" for m in msgs)]


def inbox_lines(ctx):
    items = inbox_items(ctx)
    if not items:
        return []
    blocking = [x for x in items if x.get('blocking')]
    return [t('inbox.line', n=len(items), b=len(blocking)) +
            ''.join(f"\n- {x['id']} [{x['kind']}] {x['text'][:90]}" for x in (blocking + [y for y in items if not y.get('blocking')])[:8])]


def inbox_items(ctx):
    return govern.items_for(ctx['seat'], ctx['governance']) if ctx['tier'] >= 1 else []


def inbox_key(ctx):
    items = inbox_items(ctx)
    return f"{len(items)}|{','.join(x['id'] for x in items[-3:])}"


def inbox_pointer(ctx):
    items = inbox_items(ctx)
    return [t('inbox.pointer', n=len(items))] if items else []


def mine_pending(ctx):
    mine = [x for x in govern.open_items() if x['kind'] == 'proposal' and x.get('seat') == ctx['seat']]
    return [t('proposal.pending', ids=', '.join(x['id'] for x in mine), text='; '.join(x['text'][:60] for x in mine[:3]))] if mine else []


def duty_question(ctx):
    """A new seat without a duty: draft one from the user's first request and confirm it once."""
    if ctx['tier'] < 1 or ctx['governance'] or not ctx['seat'] or seats.duty(ctx['seat']):
        return []
    if config.policy().get('strict_scope') == 'named' and ctx['seat'].startswith('dir:'):
        return []  # only named windows are governed: a session opened ad hoc is not asked for a duty
    return [t('seat.ask-duty', seat=who(ctx))]


def daily_lines(ctx, s):
    st = store.read_json(store.state('daily.json'), {})
    rows = [x for x in st.get('todo', []) if x['state'] in ('changed', 'due', 'stale', 'unapproved')
            and x.get('seat') == ctx['seat']]
    if not rows or s.get('daily_told') == st.get('run'):
        return []
    s['daily_told'] = st.get('run')
    return [t('daily.todo-changed') + ''.join(f"\n- [{x['state']}] {x['title']} ({x['output'] or '-'})" for x in rows)]


def view(ctx):
    """What this session has been shown of the shared files: a fingerprint per global and own memory entry,
    the titles of its to-dos, its duty. Compared before each user message, whoever changed them and however
    (another session's tool, a shell command, an editor, the daily run)."""
    files = {}
    for d in [memory.global_dir()] + ([memory.seat_dir(ctx['seat'])] if ctx['seat'] else []):
        for f in memory.notes(d):
            files[os.path.realpath(f)] = fingerprint(f)
    return {'files': files, 'todo': todo_view(ctx['seat']), 'duty': seats.duty(ctx['seat']) if ctx['seat'] else ''}


def todo_view(seat):
    """Each to-do as one line: title and its fields (a changed due date is a change)."""
    if not seat:
        return []
    return [it['title'] + ''.join(f' | {k}: {it[k]}' for k in ('verify', 'open_if', 'due', 'waiting') if it.get(k))
            for it in todo.mine(seat)]


def fingerprint(f):
    try:
        return hashlib.sha1(Path(f).read_bytes()).hexdigest()[:12]
    except OSError:
        return ''


def about(f):
    """An entry as the notice names it: its name and the one line it says it is about."""
    try:
        fm, _ = memory.parse(f)
    except OSError:
        fm = None
    desc = ' '.join(str((fm or {}).get('description', '')).split())
    return f'{Path(f).stem}: {desc[:120]}' if desc else Path(f).stem


def view_changes(s, ctx):
    """One line per kind of change since this session last looked; nothing on the first look."""
    now, before = view(ctx), s.get('view')
    s['view'] = now
    if before is None:
        return []
    out = []
    glob = os.path.realpath(memory.global_dir())
    for label, inside in (('global', lambda f: f.startswith(glob + '/')), ('mine', lambda f: not f.startswith(glob + '/'))):
        old = {f: h for f, h in before.get('files', {}).items() if inside(f)}
        new = {f: h for f, h in now['files'].items() if inside(f)}
        added = [about(f) for f in sorted(new) if f not in old]
        changed = [about(f) for f in sorted(new) if f in old and new[f] != old[f]]
        gone = sorted(Path(f).stem for f in old if f not in new)
        if added or changed or gone:
            out.append(t(f'view.{label}', added='; '.join(added) or '-', changed='; '.join(changed) or '-',
                         gone=', '.join(gone) or '-', dir=memory.global_dir() if label == 'global' else memory.seat_dir(ctx['seat'])))
    added = [x for x in now['todo'] if x not in before.get('todo', [])]
    gone = [x for x in before.get('todo', []) if x not in now['todo']]
    titles = {x.split(' | ')[0] for x in added} & {x.split(' | ')[0] for x in gone}
    changed = sorted(titles)  # same title, other fields: changed, not removed and added
    added = [x.split(' | ')[0] for x in added if x.split(' | ')[0] not in titles]
    gone = [x.split(' | ')[0] for x in gone if x.split(' | ')[0] not in titles]
    if added or gone or changed:
        out.append(t('view.todo', added='; '.join(added) or '-', changed='; '.join(changed) or '-', gone='; '.join(gone) or '-',
                     file=todo.file_of(ctx['seat'])))
    if now['duty'] != before.get('duty', '') and now['duty']:
        out.append(t('view.duty', duty=now['duty']))
    for line in out:
        activity.log(ctx['seat'], 'changed', line)
    return out


def saw_own_write(s, ctx, p):
    """This session wrote `p` itself: it already knows, so the next comparison does not report it."""
    v = s.get('view')
    key = os.path.realpath(p)
    if norms.kind(p, ctx['project']) in ('global', 'project'):
        s.setdefault('norms_seen', {})[norms.key(p)] = norms.digest(p)
    if v is None or not ctx['seat']:
        return
    store_dir = memory.store_of(p)
    if store_dir is not None and os.path.realpath(store_dir) in (os.path.realpath(memory.global_dir()),
                                                                 os.path.realpath(memory.seat_dir(ctx['seat']))):
        if Path(p).exists():
            v['files'][key] = fingerprint(p)
        else:
            v['files'].pop(key, None)
    if key == os.path.realpath(todo.file_of(ctx['seat'])):
        v['todo'] = todo_view(ctx['seat'])


def errors_notice(s):
    f = store.state('hook-errors.log')
    try:
        m = f.stat().st_mtime
    except OSError:
        return []
    if m <= s.get('errors_told', 0):
        return []
    s['errors_told'] = m
    return [t('hook.errors', f=f)]


def jot(fn, *args, **kw):
    """Write to the journal; a failure there is logged and never changes what the hook decides."""
    try:
        return fn(*args, **kw)
    except Exception:
        try:
            store.append_line(store.state('hook-errors.log'), f'{time.strftime("%F %T")} journal\n{traceback.format_exc()}')
        except OSError:
            pass
        return None


# ------------------------------------------------------------------ events

def register_session(e, s, ctx):
    sid = e.get('session', '')
    status = seats.on_session_start(ctx['seat'], sid)
    s['seat_status'] = status
    ctx.update(tier=seats.tier(), registered=seats.registered(ctx['seat'], sid))
    ctx['governance'] = seats.is_governance(ctx['seat'], sid) or ctx['tier'] == 0
    return status


def on_session_start(e, s, ctx):
    status = register_session(e, s, ctx)
    if status == 'admitted' and ctx['tier'] >= 1:
        govern.add('admit-review', t('seat.admitted-auto', seat=who(ctx)), ctx['seat'], ctx['project'],
                   ref=ctx['seat'], dedupe=f"admit:{ctx['seat']}")
    elif status == 'pending':
        govern.add('admit', t('seat.waiting', seat=who(ctx)), ctx['seat'], ctx['project'], ref=ctx['seat'],
                   dedupe=f"admit:{ctx['seat']}")
    norms.changes(s, ctx['project'], record_only=True)
    if config.feature('norms'):
        old = norms.stale(config.config().get('harnesses') or [])
        if old:
            norms.render(old)  # norms.md was edited outside any hook: the harness loads the current text
    if e.get('reason') not in ('resume', 'compact') or 'view' not in s:
        s['view'] = view(ctx)  # a resumed or compacted session keeps its snapshot: the next message reports what changed meanwhile
    compact = e.get('reason') == 'compact'
    if compact:
        s['compacted_at'] = time.time()
        jot(journal.compacted, s)
    else:  # a new start or a resume: a turn left open was cut off
        jot(journal.close, s, 'interrupted')
    text = give_base(e, s, ctx, full=not compact)
    extra = [t('session.after-compact', seat=who(ctx))] + ([t('reply.reminder')] if config.language() == 'zh' else []) \
        if compact else daily_lines(ctx, s)
    if e.get('reason') not in ('resume', 'compact'):  # a new session of the window: what it did last
        extra.append(jot(journal.recap, ctx['seat']) or '')
    return {'inject': [x for x in [text] + extra if x]}


def needs_base(e, s):
    if not s.get('base_at'):
        return True
    if s.get('compacted_at', 0) > s['base_at']:
        return True
    every = config.budget('reinject_turns') or 30
    return e['harness'] in NO_COMPACT_EVENT and s.get('turns_since_base', 0) >= every


def on_user_turn(e, s, ctx):
    if not s.get('seat_status') and ctx['seat']:  # no session start came: register the window now
        register_session(e, s, ctx)
    jot(journal.close, s, 'interrupted')  # the last turn never reached its end
    session.new_turn(s, e.get('prompt', ''))
    s['turns_since_base'] = s.get('turns_since_base', 0) + 1
    r = {'inject': []}
    said = e.get('prompt', '')
    flags = prompt_flags(s, ctx, said)
    jot(journal.start, s, ctx, said if flags is not None else '', flags or [], auto=flags is None)
    if needs_base(e, s):
        compacted = bool(s.get('base_at')) and s.get('compacted_at', 0) > s['base_at']
        r['inject'].append(give_base(e, s, ctx, full=not s.get('base_at')))
        if compacted:
            r['inject'].append(t('session.after-compact', seat=who(ctx)))
            if config.language() == 'zh':
                r['inject'].append(t('reply.reminder'))
    for f, text in norms.changes(s, ctx['project']):
        r['inject'].append(t('norms.changed', f=f) + f'\n<updated-norms path="{f}">\n{text}\n</updated-norms>')
        activity.log(ctx['seat'], 'norms', str(f))
    r['inject'] += view_changes(s, ctx)
    r['inject'] += session.take(s)
    if ctx['tier'] >= 1 and (ctx['governance'] or 'journal' in ctx['tags']):
        key = inbox_key(ctx)
        if key != '0|' and s.get('inbox_told') != key:
            s['inbox_told'] = key
            r['inject'] += inbox_lines(ctx)
    r['inject'] += daily_lines(ctx, s)
    r['inject'] += seat_messages(ctx)
    r['inject'] += errors_notice(s)
    blocks, reminders, trials = rules.run(e, ctx)
    for rule, msg in blocks + reminders:  # a user's message is never refused: prompt rules remind
        rules.log_block(e, ctx, rule, 'remind', msg)
        r['inject'].append(f'[{rule}] {msg}')
    for rule, msg in trials:
        rules.log_block(e, ctx, rule, 'trial', msg)
    return r


def prompt_flags(s, ctx, said):
    """What the user's message is (a correction, a standing instruction, an approval); None when it is not the
    user's (empty, or a notice the harness put in their place)."""
    if not said or said.lstrip().startswith('<'):
        return None
    flags = []
    pats = config.policy().get('patterns', {})
    if pats.get('correction'):
        for m in re.finditer(pats['correction'], said, re.I):
            if not builtin.is_question(builtin.sentence_at(said, m.start(), m.end())):
                flags.append('correction')
                govern.record_error('correction', ctx['seat'], ctx['project'], said=said)
                break
    if builtin.standing_instruction(said):
        flags.append('standing')
    if pats.get('approval') and re.search(pats['approval'], said, re.I):
        flags.append('approval')  # an approach the user confirmed is worth keeping too
    return flags


def on_before_tool(e, s, ctx):
    s['tool_started'] = time.time()
    tl = e.get('tool') or {}
    pol = store.path('policy.json')
    if pol.exists() and (any(store.rel(p) == 'policy.json' for p in tl.get('paths', [])) or 'policy.json' in tl.get('command', '')):
        s['policy_before'] = pol.read_text(errors='replace')
    blocks, reminders, trials = rules.run(e, ctx)
    for rule, msg in blocks:
        rules.log_block(e, ctx, rule, 'block', msg)
    for rule, msg in reminders:
        rules.log_block(e, ctx, rule, 'remind', msg)
        session.queue(s, f'[{rule}] {msg}')
    for rule, msg in trials:
        rules.log_block(e, ctx, rule, 'trial', msg)
    for rule, msg in blocks:
        jot(journal.blocked, s, ctx, rule)
        n = s['blocks'].get(rule, 0) + 1
        s['blocks'][rule] = n
        if n == 2 and ctx['seat']:  # the same rule twice in one turn: the agent is trying another way round it
            govern.record_error('repeated-block', ctx['seat'], ctx['project'], context=f'{rule}: {msg[:200]}', key=rule)
    if not blocks and ctx['seat']:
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


def writable(ctx):
    """The agent-kit files this session may write, so a shell command is checked against those only (what
    another session wrote meanwhile is that session's business)."""
    files = []
    if ctx['seat']:
        files += memory.notes(memory.seat_dir(ctx['seat'])) + [todo.file_of(ctx['seat'])]
    if ctx['governance']:
        files += [norms.global_file(), store.path('policy.json')] + memory.notes(memory.global_dir())
        if ctx['tier'] >= 1:  # the governance window tends every window's memory and to-dos
            for d in memory.all_stores()[1:]:
                files += memory.notes(d) + [d.parent / 'todo.md']
        d = config.user_rules_dir()
        files += sorted(d.glob('*.py')) if d.exists() else []
    files += norms.project_files(ctx['project'])
    return files


def changed_since(since, ctx):
    """This session's files modified since `since`: writes made by shell commands (printf > file, sed -i, mv)
    never show up as a file-write tool."""
    out = []
    own = (str(memory.seat_home(ctx['seat'])) + '/') if ctx['seat'] else None
    named = ctx.get('command', '')
    for f in writable(ctx):
        try:
            if f.stat().st_mtime < since - 1:
                continue
        except OSError:
            continue
        mine = own and str(f).startswith(own)
        if mine or f.name in named or str(f.parent) in named or f.parent.name in named:
            out.append(str(f))  # another window's file changed at the same moment is that window's business
    dirs = memory.all_stores() if ctx['governance'] and ctx['tier'] >= 1 else memory.stores(ctx['seat'] or None)
    for d in dirs:  # notes removed by the command
        if not d.exists():
            continue
        tracked = store.git('ls-files', '--', store.rel(d) or '.').stdout.splitlines()
        out += [str(store.home() / x) for x in tracked if x.endswith('.md') and not (store.home() / x).exists()
                and Path(x).name != 'MEMORY.md']
    return out


def on_after_tool(e, s, ctx):
    tl = e.get('tool') or {}
    feedback = []
    me = who(ctx)
    if tl.get('name') in QUESTION_TOOLS:
        before = len(s.get('answers', []))
        session.remember_answers(s, tl.get('response'))
        if len(s.get('answers', [])) > before:
            jot(journal.answered, s, ctx, s['answers'][-1]['text'])
    paths = list(tl.get('paths', [])) if tl.get('kind') == 'write' else []
    if tl.get('kind') == 'shell' and not rules.read_only(tl.get('command', '')):
        ctx['command'] = tl.get('command', '').replace('~', str(Path.home())).replace('$AGENT_KIT_HOME', str(store.home()))
        from . import shell as _shell
        ran = [c for c, _ in _shell.walk(tl.get('command', ''), e.get('cwd', ''))]
        ctx['by_agent_kit'] = bool(ran) and all(c.name == 'agent-kit' and not c.opaque and not c.redirects or
                                                _shell.simple_read_only(c) for c in ran) and \
            any(c.name == 'agent-kit' for c in ran)
        paths += [p for p in changed_since(s.get('tool_started') or time.time(), ctx) if p not in paths]
    for p in paths:
        feedback += after_write(p, s, ctx, me, tl)
        saw_own_write(s, ctx, p)
        jot(journal.wrote, s, ctx, p)
    if tl.get('kind') == 'shell':
        ctx['response'] = tl.get('response')
        shell_effects(tl.get('command', ''), s, ctx)
        if not rules.read_only(tl.get('command', '')):
            jot(journal.ran, s, ctx, tl.get('command', ''), tl.get('response'))
    told = s.pop('notes', [])  # warnings: said, without stopping the agent
    if e['harness'] == 'antigravity':  # PostToolUse cannot reach the model: hold for the next step
        for f in feedback + told:
            session.queue(s, f)
        return {}
    return {'feedback': feedback, 'inject': told + session.take(s)}


def after_write(p, s, ctx, me, tl):
    out = []
    if config.extra_match(p, 'todo_files_extra'):
        s['touched_todo'] = True
    if config.extra_match(p, 'durable_paths_extra'):
        s['touched_durable'] = True
    d = memory.store_of(p)
    if d is not None:
        s['touched_durable'] = True
        if config.feature('memory'):
            problems, told, ok = memory.after_write(p)
            out += problems
            s.setdefault('notes', []).extend(told)
            if ok:
                keep(ctx, p, f'memory: {Path(p).name}')
                keep(ctx, d / 'MEMORY.md', 'memory index')
                if memory.is_global(d):
                    out += govern.confirm_needed(p)
                    if not ctx['governance'] and memory.triggered(memory.parse(p)[0]):  # the journal seat tidies facts
                        out.append(t('rule.governance-files', path=p))
                        govern.add('proposal', t('review.rule-written', f=Path(p).name, seat=me), ctx['seat'], ctx['project'],
                                   ref=Path(p).stem, dedupe=f'rule-written:{Path(p).name}')
                    if config.feature('norms'):
                        for f in norms.render(config.config().get('harnesses') or []):
                            activity.log('', 'render', f)
    elif todo.is_todo_file(p):
        s['touched_todo'] = True
        if config.feature('todo'):
            problems = todo.lint(p)
            out += problems
            if not problems:
                keep(ctx, p, f'todo: {Path(p).parent.name}')
    else:
        k = norms.kind(p, ctx['project']) if config.feature('norms') else None
        if k:
            s['touched_durable'] = True
            problems = norms.problems(p, k)
            out += problems
            if k == 'global' and not problems:
                norms.render(config.config().get('harnesses') or [])
                keep(ctx, p, 'norms')
        elif store.rel(p) == 'policy.json':
            s['touched_durable'] = True
            # agent-kit's own commands (a rename, a grant) check their change themselves: only edits are put back
            problems = [] if ctx.get('by_agent_kit') else govern.guard_policy_write(p, s.get('policy_before'))
            out += problems
            if not any(x.startswith(t('policy.bad-json', err='')[:12]) for x in problems):
                keep(ctx, p, 'policy')
        elif (store.rel(p) or '').startswith('rules/'):
            s['touched_durable'] = True
            keep(ctx, p, f'rules: {Path(p).name}')
    if tl.get('kind') == 'write':
        s['edits'][p] = s['edits'].get(p, 0) + 1
        if s['edits'][p] == 4 and ctx['seat']:
            govern.record_error('rework', ctx['seat'], ctx['project'], context=t('error.rework', f=p), key=f'rework:{Path(p).name}')
    return out


def shell_effects(cmd, s, ctx):
    from . import shell
    pats = config.policy().get('patterns', {})
    if any(shell.has_ci(r) for r in shell.pushed_repos(cmd, ctx.get('cwd', ''))):
        s['pushed'], s['ci_checked'] = True, False  # a repository with no CI configuration has nothing to check
    if re.search(r'\bgh run (?:watch|view|list)\b|\bgh pr checks\b|\bci-status\b', cmd):
        said = json.dumps(ctx.get('response'), ensure_ascii=False) if ctx.get('response') is not None else ''
        # a CI tool's verdict, not a word anywhere in the output (a commit message printed with it may say "failed")
        bad = r':\s*(?:failure|failed|cancelled|timed[_ ]out|action_required)\b|✗|\bX\s+\S+.*\bfailed\b|^\s*fail\b'
        failed = bool(said) and bool(re.search(bad, said, re.I | re.M))
        if not said or (re.search(r'\bsuccess|\bpass(?:ed)?\b|✓', said, re.I) and not failed):
            s['ci_checked'] = True  # without the command's answer (Antigravity) a check counts as done
            jot(journal.ci, s, ctx, True)
        elif failed:
            jot(journal.ci, s, ctx, False)
    for c, here in shell.walk(cmd, ctx.get('cwd', '')):
        sub = [a for a in c.argv[1:] if not a.startswith('-')][:2] if c.name == 'agent-kit' else []
        if sub and shell.simple_read_only(c):
            continue  # listing or checking writes nothing
        if sub[:1] == ['todo']:
            s['touched_todo'] = True
        if sub[:1] in (['propose'], ['memory'], ['norms'], ['rules'], ['seat'], ['error']):
            s['touched_durable'] = True
            if sub[:1] == ['propose'] or sub == ['seat', 'propose-duty']:
                s['proposed'] = True
        if shell.simple_read_only(c, tuple(config.policy().get('read_commands_extra') or [])):
            continue
        for w in shell.mentioned_paths(c, here):
            if config.extra_match(w, 'todo_files_extra'):
                s['touched_todo'] = True
            if config.extra_match(w, 'durable_paths_extra'):
                s['touched_durable'] = True
    if pats.get('revert') and ctx['seat'] and not (ctx.get('tier', 0) >= 1 and ctx.get('governance')):  # governance undoing its own plan
        for c in shell.commands(cmd):
            if c.name != 'git':
                continue  # quoted text, a commit message, another tool's arguments are not a revert
            _, sub_, rest = shell.git_parts(c.argv)
            if re.match(pats['revert'], ' '.join(['git', sub_ or ''] + list(rest))):  # from the subcommand on
                govern.record_error('revert', ctx['seat'], ctx['project'], context=cmd[:300])
                break


def on_turn_stop(e, s, ctx):
    pats = config.policy().get('patterns', {})
    reply = e.get('reply', '')
    if reply and pats.get('retraction') and re.search(pats['retraction'], reply, re.I) and \
            session.once(s, f"retract:{s.get('turn_start')}"):
        govern.record_error('retraction', ctx['seat'], ctx['project'], said=s.get('prompt', '')[:200], context=reply[:400])
    blocks, reminders, trials = rules.run(e, ctx)
    out = []
    for rule, msg in blocks:
        again = rule == 'AK-reply-language' and s['stop_blocked'].count(rule) == 1  # a rewrite still not in the user's language
        if rule in s['stop_blocked'] and not again:  # each stop rule sends the agent back at most once per turn
            continue
        s['stop_blocked'].append(rule)
        if ctx['tier'] == 0 and rule in builtin.SOFT_AT_TIER0:  # no governance yet: remind, do not send back
            rules.log_block(e, ctx, rule, 'remind', msg)
            session.queue(s, t('stop.soft', rule=rule, msg=msg))
            continue
        rules.log_block(e, ctx, rule, 'block', msg)
        out.append((rule, msg))
    for rule, msg in reminders:
        rules.log_block(e, ctx, rule, 'remind', msg)
        session.queue(s, f'[{rule}] {msg}')
    for rule, msg in trials:
        rules.log_block(e, ctx, rule, 'trial', msg)
    s['continuing'] = bool(out)  # Antigravity: the continuation after a stop block is the same turn
    for rule, _ in out:
        jot(journal.blocked, s, ctx, rule, at_stop=True)
    if not out:  # the turn ends here (sent back, it goes on and ends later)
        jot(journal.close, s, 'done', reply)
    r = {'block': out}
    if not out and config.config().get('show_background'):
        line = activity.summary(ctx['seat'], s.get('turn_start', 0))
        if line:
            r['notice'] = line
    return r


def on_pre_invocation(e, s, ctx):
    """Antigravity: a new user turn, or the next step of the same turn. A continuation after a stop check
    counts once; after that the same words start a new turn again."""
    continuing = s.get('continuing')
    s['continuing'] = False
    if e.get('checkpoint') and e['checkpoint'] != s.get('checkpoint_seen'):
        if s.get('checkpoint_seen') is not None or s.get('base_at'):
            s['compacted_at'] = time.time()  # the history was compacted: give the base picture again
        s['checkpoint_seen'] = e['checkpoint']
    new = e.get('prompt', '') != s.get('prompt', '') or (e.get('invocation', 0) == 0 and not continuing)
    if new:
        e['event'] = 'user_turn'
        return on_user_turn(e, s, ctx)
    e['event'] = 'step'
    extra = []
    if s.get('base_at') and s.get('compacted_at', 0) > s['base_at']:  # compacted in the middle of a turn
        extra = [give_base(e, s, ctx, full=False), t('session.after-compact', seat=who(ctx))]
        if config.language() == 'zh':
            extra.append(t('reply.reminder'))
    return {'inject': extra + session.take(s)}


HANDLERS = {'session_start': on_session_start, 'user_turn': on_user_turn, 'before_tool': on_before_tool,
            'after_tool': on_after_tool, 'turn_stop': on_turn_stop, 'pre_invocation': on_pre_invocation,
            'step': lambda e, s, ctx: {'inject': session.take(s)}}


def run_ephemeral(e, s, ctx):
    """A worker or a snapshot: the safety rules only."""
    if e['event'] == 'before_tool':
        blocks = rules.run(e, ctx)[0]
        for rule, msg in blocks:
            rules.log_block(e, ctx, rule, 'block', msg)
        return {'block': blocks}
    return {}


def handle(harness, data):
    """Run the core on one payload. Returns (stdout, stderr, exit code)."""
    started = time.time()
    ad = adapters.get(harness)
    e = ad.parse(data)
    if not e.get('event'):
        return ad.render(e, {})
    sid = e.get('session', '')
    store.ensure_repo()
    with store.locked(f'session:{sid}'):
        s = session.load(sid)
        s['sid'], s['harness'] = sid, harness
        s.setdefault('cwd', e.get('cwd', ''))
        if e.get('transcript'):
            s['transcript'] = e['transcript']  # where governance reads what this window said
        adapters.normalize(e)
        ctx = context(e, s)
        if paused(ctx['project'], sid):
            if e['event'] in ('user_turn', 'pre_invocation') and e.get('prompt') != s.get('prompt'):
                jot(journal.close, s, 'interrupted')  # paused: no journal until agent-kit is on again
                session.new_turn(s, e.get('prompt', ''))  # `agent-kit on --quote` must still find the user's words
            if e['event'] == 'before_tool':  # what would have been blocked is still recorded
                for rule, msg in rules.run(e, ctx)[0]:
                    rules.log_block(e, ctx, rule, 'paused', msg)
            r = {}
        elif ctx['ephemeral']:
            r = run_ephemeral(e, s, ctx)
        else:
            r = HANDLERS[e['event']](e, s, ctx)
        session.save(sid, s)
        if ctx['commit']:
            msgs = list(dict.fromkeys(m for _, m in ctx['commit']))
            store.commit('; '.join(msgs)[:200], who(ctx), [p for p, _ in ctx['commit']])
    heartbeat(harness, e['event'], (time.time() - started) * 1000)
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
    stray = io.StringIO()
    try:
        with contextlib.redirect_stdout(stray):  # nothing but the reply may reach the harness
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
