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

A rule that fails to load produces a reminder. A block rule that fails during before_tool denies the tool
call. Other rule failures and after_tool hits produce reminders. Audit writes are best-effort. The CLI
entry point logs unhandled exceptions to state/hook-errors.log when possible and returns success.
Project pauses keep audit logging. Session pauses also keep the built-in boundary rules enforced.
"""
import contextlib
import hashlib
import io
import json
import os
import re
import shutil
import sys
import time
import traceback
from pathlib import Path

from . import activity, adapters, builtin, ci, config, govern, journal, memory, norms, onboarding, redact, rules, seats, session, store, todo
from .i18n import scope_policy_lines, t

NO_COMPACT_EVENT = ('antigravity',)
ERRORS_NOTICE_TTL = 86400


def paused(project_root, sid):
    p = store.read_json(store.state('paused.json'), {})
    if p.get('all') or project_root in p.get('projects', []):
        return 'project'
    return 'session' if sid in p.get('sessions', []) else ''


def heartbeat(harness, event, ms):
    with store.update_json(store.state('heartbeat.json')) as h:
        h.setdefault(harness, {})[event or 'unknown'] = {'at': store.now(), 'ms': round(ms)}


def unseated_context(e, s):
    """Keep managed-file protections for events with no trusted seat identity."""
    return {'seat': '', 'session': e.get('session', ''), 'registry': {'governance': '', 'seats': {}},
            'domain': '', 'domain_epoch': '', 'tier': 2 if seats.strict() else 1, 'tags': [], 'governance': False,
            'registered': True, 'project': s.get('project', ''), 'state': s, 'harness': e['harness'],
            'ephemeral': True, 'cwd': e.get('cwd', ''), 'commit': [],
            'is_subagent': bool(e.get('is_subagent') or e.get('agent_id')), 'agent_id': e.get('agent_id') or ''}


def context(e, s, *, reg=None, resolve_identity=True):
    if s.get('ephemeral') or (resolve_identity and seats.identify_ephemeral(e, s)):
        return unseated_context(e, s)
    sid = e.get('session', '')
    reg = seats.registry() if reg is None else reg
    session.follow_rename(s, reg)
    if resolve_identity:
        seats.identify(e, s, reg=reg)
    seat = s['seat']
    tier = 2 if seats.strict() else int(bool(seats.governance_of(reg)))
    gov = seats.authorize(seat, sid, 'govern', reg=reg)
    domain, epoch = seats.membership(seat, sid, reg)
    return {'seat': seat, 'session': sid, 'registry': reg, 'domain': domain, 'domain_epoch': epoch, 'tier': tier,
            'tags': reg['seats'].get(seat, {}).get('tags', []), 'governance': gov,
            'registered': seats._registered(reg, seat, sid), 'project': s.get('project', ''),
            'state': s, 'harness': e['harness'], 'ephemeral': False, 'cwd': e.get('cwd', ''), 'commit': [],
            'is_subagent': bool(e.get('is_subagent') or e.get('agent_id')), 'agent_id': e.get('agent_id') or ''}


def judge(seat, cwd, command='', write='', text='', harness='claude', session_id=''):
    """What the rules say to a command or a write from a window, before it runs: the hook's own judgement
    (the same event, the same context, the same rules), with nothing recorded. No block line, no mistake
    signal, no session state, no heartbeat: governance tries a rule without leaving traces in a window's name.
    Returns (blocks, reminders, trials)."""
    adapters.get(harness)
    shell_tool, write_tool = {'codex': ('exec_command', 'apply_patch'),
                              'antigravity': ('run_command', 'write_to_file')}.get(harness, ('Bash', 'Write'))
    tool = (adapters.tool(shell_tool, 'shell', command=command) if command else
            adapters.tool(write_tool, 'write', paths=[write], text=text))
    e = {'event': 'before_tool', 'session': session_id, 'cwd': cwd, 'harness': harness, 'tool': tool}
    adapters.normalize(e)
    s = {k: (v if not isinstance(v, (list, dict)) else type(v)()) for k, v in session.TURN_FIELDS.items()}
    s.update(seat=seat, project=seats.project_root(cwd))
    return rules.run(e, context(e, s, resolve_identity=False))


def who(ctx):
    return seats.label(ctx['seat']) if ctx.get('seat') else 'unknown'


def keep(ctx, path, message):
    """Commit `path` at the end of this event (its checks passed)."""
    ctx['commit'].append((str(path), message))


def log_activity(ctx, kind, text):
    activity.log(ctx['seat'], kind, text, membership=(ctx['domain'], ctx['domain_epoch']))


# ------------------------------------------------------------------ what a session is given

def give_base(e, s, ctx, full, budget=None, delivery=None):
    """The base picture, most important first. `full` at session start, short after compaction."""
    d = delivery if delivery is not None else session.Delivery(budget or session_budget())
    base_parts(e, s, ctx, full, d)
    s['base_at'] = time.time()
    s['turns_since_base'] = 0
    return '\n'.join(d.parts)


def base_parts(e, s, ctx, full, d):
    if config.feature('norms'):
        seen = s.setdefault('norms_seen', {})
        for f, part in norms.session_parts(e['harness'], ctx['project']):
            key = norms.key(f)
            if part is None:
                if not s.get('norms_started'):
                    seen[key] = norms.digest(f)
            elif d.add(part):
                seen[key] = norms.digest(f)
        s['norms_started'] = True
        if full:
            d.add(t('session.precedence'))
    deliver_domain(s, ctx, d, base=True)
    if ctx['tier'] >= 1 and (config.feature('session_context') or not ctx['registered']):
        d.add(seat_line(ctx, s.get('seat_status', '')) if full else t('seat.short', seat=who(ctx),
                                                                   duty=seats.duty(ctx['seat']) or t('seat.no-duty')))
    if config.feature('memory'):
        idx = memory_index(ctx, e['harness'], d.remaining - bool(d.parts))
        if d.add(idx):
            saw_domain_index(s, ctx, idx)
        clear_empty_domain_index(s, ctx)
        if idx:
            d.add(t('memory.starting-point'))
        if ctx['seat']:
            d.add(t('memory.how-governance' if ctx['governance'] else 'memory.how',
                    glob=memory.global_dir(), mine=memory.seat_dir(ctx['seat'])))
    if config.feature('todo'):
        d.extend(todo_lines(ctx, full))
    if d.add('\n'.join(inbox_lines(ctx) if full else inbox_pointer(ctx))):
        s['inbox_told'] = inbox_key(ctx)
    if full:
        if ctx['tier'] == 0 and e.get('reason') != 'compact' and onboarding.status() == 'pending' and \
                session.once(s, 'onboarding-hint'):
            d.add(t('setup.hint'))
        d.extend(mine_pending(ctx))
        d.extend(duty_question(ctx))


def session_budget():
    return config.budget('session_total') or 10000


def deliver_domain(s, ctx, delivery, base=False):
    domain = ctx.get('domain', '')
    lead = seats.lead_of(domain, ctx.get('registry')) if domain else ''
    identity = [domain, s.get('domain_epoch', ''), lead]
    before = s.get('domain_told', ['', '', ''])
    if identity != before and (domain or before[0]):
        text = t('session.domain', domain=domain, lead=seats.label(lead)) if domain else t('session.direct')
        if delivery.add(text):
            s['domain_told'] = identity
    if not domain or not config.feature('norms'):
        return
    f = memory.domain_norms_file(domain)
    seen = s.setdefault('norms_seen', {})
    text = f.read_text(errors='replace') if memory.domain_of(f) == domain and not f.is_symlink() and f.is_file() else ''
    digest = hashlib.sha256(text.encode()).hexdigest() if text.strip() else ''
    if digest and (base or seen.get(domain) != digest):
        heading = t('norms.changed' if not base and domain in seen else 'norms.domain-inject', f=f)
        cap = config.budget('domain_norms') or 1000
        if len(text) <= cap:
            if delivery.add(heading + '\n' + text.strip()):
                seen[domain] = digest
                s.get('norms_partial', {}).pop(domain, None)
        else:
            partial = s.setdefault('norms_partial', {})
            body = full_lines(text, cap)
            summary = body + '\n' + t('session.cut') if body else t('session.cut')
            rendered = hashlib.sha256(summary.encode()).hexdigest()
            if (base or partial.get(domain) != rendered) and delivery.add(heading + '\n' + summary):
                partial[domain] = rendered
    elif not digest and seen.get(domain) and delivery.add(t('norms.domain-removed', f=f)):
        seen[domain] = ''
        s.get('norms_partial', {}).pop(domain, None)


def full_lines(text, limit):
    lines = []
    for line in text.splitlines():
        limit -= len(line) + bool(lines)
        if limit < 0:
            break
        lines.append(line)
    return '\n'.join(lines)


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
    elif builtin.reviewer(ctx):
        role = 'journal'
    elif seats.lead_domain(me, ctx.get('session', ''), ctx.get('registry')):
        role = 'lead'
    reads = seats.read_scope(me)
    line = t('seat.line', seat=seats.label(me, entries), role=t(f'seat.role-{role}'), duty=seats.duty(me) or t('seat.no-duty'),
             others=others or '-', gov=gov_label)
    if reads:
        line += t('seat.read-scope', dirs=', '.join(reads))
    readonly = seats.scope_readonly(me, ctx.get('registry'))
    return '\n'.join([line, *scope_policy_lines(ctx['tier'], readonly=readonly)])


def memory_index(ctx, harness, room, domain_only=False):
    return memory.index_text('' if domain_only else ctx['seat'], min(session_budget() // 3, room),
                             with_global=not domain_only and not norms.rendered(harness), domain=ctx.get('domain', ''))


def saw_domain_index(s, ctx, text):
    domain = ctx.get('domain')
    if not domain:
        return
    d = memory.domain_dir(domain)
    heading = t('memory.index-domain', dir=d)
    if heading not in text:
        return
    body = text.split(heading, 1)[1].split(t('memory.index-seat', dir=memory.seat_dir(ctx['seat'])), 1)[0]
    files = s.setdefault('view', {'files': {}, 'todo': [], 'duty': ''}).setdefault('domains', {}).setdefault(domain, {})
    for f in memory.notes(d):
        if f']({f.name})' in body:
            files.setdefault(os.path.realpath(f), fingerprint(f))
    s.pop('domain_index_pending', None)


def clear_empty_domain_index(s, ctx):
    domain = ctx.get('domain')
    if domain and s.get('domain_index_pending') and not memory.notes(memory.domain_dir(domain)):
        s.pop('domain_index_pending', None)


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


def seat_messages(ctx, delivery):
    """Show incoming messages with their senders. Only messages that fit are marked delivered."""
    if not ctx['seat']:
        return
    reg = ctx.get('registry') or seats.registry()
    gov = seats.governance_of(reg)

    def line(m):
        sender = m.get('from')
        tag = t('seatbox.from', sender=sender) + ' ' if sender and sender != 'system' else ''
        return f"\n- {m['id']} {tag}{m['text']}"

    def format_messages(msgs):
        dispatches = [m for m in msgs if m.get('kind') == 'dispatch']
        notices = [m for m in msgs if m.get('kind') != 'dispatch']
        parts = []
        if dispatches:
            parts.append(t('seatbox.dispatch-head', n=len(dispatches)) + ''.join(map(line, dispatches)))
        if notices:
            peer = any(m.get('from') and m['from'] not in (gov, 'system') for m in notices)
            head = 'seatbox.peer-head' if peer else 'seatbox.head'
            parts.append(t(head, n=len(notices)) + ''.join(map(line, notices)))
        return '\n'.join(parts)

    box = store.read_json(govern.seatbox(ctx['seat']), {})
    has_dispatch = any(isinstance(m, dict) and not m.get('delivered') and m.get('kind') == 'dispatch'
                       for m in (box.get('items') or ()))
    cap = 4000 if has_dispatch else 2000
    msgs = govern.deliver(ctx['seat'], min(cap, delivery.remaining - bool(delivery.parts)),
                          format_messages=format_messages, session_id=ctx['session'])
    for m in msgs:
        log_activity(ctx, 'message', m['text'][:300])
    if msgs:
        delivery.add(format_messages(msgs))


def inbox_lines(ctx):
    items = inbox_items(ctx)
    if not items:
        return []
    blocking = [x for x in items if x.get('blocking')]
    return [t('inbox.line', n=len(items), b=len(blocking)) +
            ''.join(f"\n- {x['id']} [{x['kind']}] {x['text'][:90]}" for x in (blocking + [y for y in items if not y.get('blocking')])[:8])]


def inbox_items(ctx):
    return govern.items_for(ctx['seat'], ctx.get('session', '')) if ctx['tier'] >= 1 else []


def inbox_key(ctx):
    items = inbox_items(ctx)
    return f"{len(items)}|{','.join(x['id'] for x in items[-3:])}"


def inbox_pointer(ctx):
    items = inbox_items(ctx)
    return [t('inbox.pointer', n=len(items))] if items else []


def mine_pending(ctx):
    actor = (ctx['seat'], ctx.get('session', ''))
    mine = [x for x in govern.open_items() if x['kind'] == 'proposal' and x.get('seat') == ctx['seat']
            and govern.allowed(actor, x)]
    return [t('proposal.pending', ids=', '.join(x['id'] for x in mine), text='; '.join(x['text'][:60] for x in mine[:3]))] if mine else []


def duty_question(ctx):
    """A new seat without a duty: draft one from the user's first request and confirm it once."""
    if ctx['tier'] < 1 or ctx['governance'] or not ctx['seat'] or seats.duty(ctx['seat']):
        return []
    if config.policy().get('strict_scope') == 'named' and ctx['seat'].startswith('dir:'):
        return []  # only named windows are governed: a session opened ad hoc is not asked for a duty
    return [t('seat.ask-duty', seat=who(ctx))]


def daily_lines(ctx, s, delivery):
    st = store.read_json(store.state('daily.json'), {})
    rows = [x for x in st.get('todo', []) if x['state'] in ('invalid', 'changed', 'due', 'stale', 'unapproved')
            and x.get('seat') == ctx['seat']]
    run = st.get('run')
    if not rows or s.get('daily_told') == run:
        return
    progress = s.get('daily_partial', {})
    start = progress.get('next', 0) if progress.get('run') == run else 0
    lines = [t('daily.todo-changed')]
    room = delivery.remaining - bool(delivery.parts)
    size = len(lines[0])
    for row in rows[start:]:
        line = f"- [{row['state']}] {row['title']} ({row['output'] or '-'})"
        if size + len(line) + 1 > room:
            break
        lines.append(line)
        size += len(line) + 1

    def accepted():
        end = start + len(lines) - 1
        if end == len(rows):
            s['daily_told'] = run
            s.pop('daily_partial', None)
        else:
            s['daily_partial'] = {'run': run, 'next': end}

    if len(lines) > 1:
        delivery.add('\n'.join(lines), on_accept=accepted)


def view(ctx):
    """What this session has been shown of the shared files: a fingerprint per global and own memory entry,
    its to-do fields and its duty. Compared before each user message, whoever changed them and however
    (another session's tool, a shell command, an editor, the daily run)."""
    files = {}
    if config.feature('memory'):
        for d in memory.stores(ctx['seat'] or None):
            for f in memory.notes(d):
                files[os.path.realpath(f)] = fingerprint(f)
    return {'files': files, 'domains': {}, 'todo': todo_view(ctx['seat']), 'duty': seats.duty(ctx['seat']) if ctx['seat'] else ''}


def todo_view(seat):
    """Snapshot each to-do's title and fields, independent of its position in the file."""
    if not seat:
        return []
    return [{k: v for k, v in it.items() if k not in ('line', 'file')} for it in todo.mine(seat)]


def legacy_todo_view(rows):
    """Best-effort conversion of saved snapshots that used field names as delimiters."""
    items = []
    for row in rows:
        parts = re.split(r' \| (verify|open_if|due|after|waiting): ', row)
        items.append(dict(zip(parts[1::2], parts[2::2]), title=parts[0]))
    return items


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


def view_changes(s, ctx, delivery):
    """One line per kind of change since this session last looked; nothing on the first look."""
    now = view(ctx)
    before = s.setdefault('view', now)
    if config.feature('memory'):
        glob = os.path.realpath(memory.global_dir())
        old, new = before['files'], now['files']
        for label, directory, domain in [('global', memory.global_dir(), ''), ('domain', None, ctx.get('domain')),
                                         ('mine', memory.seat_dir(ctx['seat']), '')]:
            if label == 'domain':
                if not domain:
                    continue
                directory = memory.domain_dir(domain)
                changes = {os.path.realpath(f): fingerprint(f) for f in memory.notes(directory)}
                previous = before.setdefault('domains', {}).setdefault(domain, {})
                memory_changes(delivery, ctx, directory, label, previous, changes, 600)
            else:
                files = {f for f in old.keys() | new.keys() if f.startswith(glob + '/') == (label == 'global')}
                memory_changes(delivery, ctx, directory, label, old, new, 1500, files)
    old_todos = before.get('todo', [])
    if old_todos and isinstance(old_todos[0], str):
        old_todos = before['todo'] = legacy_todo_view(old_todos)
    new_todos = now['todo']
    added = [item['title'] for item in new_todos if item not in old_todos]
    gone = [item['title'] for item in old_todos if item not in new_todos]
    same_titles = set(added) & set(gone)
    changed = sorted(same_titles)
    added = [title for title in added if title not in same_titles]
    gone = [title for title in gone if title not in same_titles]
    if added or gone or changed:
        text = t('view.todo', added='; '.join(added) or '-', changed='; '.join(changed) or '-', gone='; '.join(gone) or '-',
                 file=todo.file_of(ctx['seat']))
        if delivery.add(text):
            before['todo'] = now['todo']
            log_activity(ctx, 'changed', text)
    if now['duty'] != before.get('duty', '') and now['duty']:
        text = t('view.duty', duty=now['duty'])
        if delivery.add(text):
            before['duty'] = now['duty']
            log_activity(ctx, 'changed', text)


def memory_changes(delivery, ctx, directory, label, old, new, cap, files=None):
    def render(groups):
        return t(f'view.{label}', added='; '.join(groups['added']) or '-', changed='; '.join(groups['changed']) or '-',
                 gone=', '.join(groups['gone']) or '-', dir=directory)

    room = min(cap, delivery.remaining - bool(delivery.parts))
    groups = {'added': [], 'changed': [], 'gone': []}
    picked = []
    for f in sorted(files if files is not None else old.keys() | new.keys()):
        if old.get(f) == new.get(f):
            continue
        kind = 'gone' if f not in new else 'changed' if f in old else 'added'
        name = Path(f).stem
        groups[kind].append(name if kind == 'gone' else about(f))
        if len(render(groups)) > room:
            groups[kind][-1] = name
            if len(render(groups)) > room:
                groups[kind].pop()
                continue
        picked.append(f)
    text = render(groups)
    if picked and delivery.add(text):
        for f in picked:
            if f in new:
                old[f] = new[f]
            else:
                old.pop(f, None)
        log_activity(ctx, 'changed', text)


def saw_own_write(s, ctx, p):
    """This session wrote `p` itself: it already knows, so the next comparison does not report it."""
    v = s.get('view')
    key = os.path.realpath(p)
    if norms.kind(p, ctx['project']) in ('global', 'project'):
        s.setdefault('norms_seen', {})[norms.key(p)] = norms.digest(p)
    domain = ctx.get('domain')
    if domain and memory.domain_of(p) == domain and norms.kind(p) == 'domain':
        s.setdefault('norms_seen', {})[domain] = norms.digest(p)
    if v is None or not ctx['seat']:
        return
    store_dir = memory.store_of(p)
    if store_dir is not None and domain and memory.domain_of(store_dir) == domain:
        files = v.setdefault('domains', {}).setdefault(domain, {})
    elif store_dir is not None and os.path.realpath(store_dir) in (os.path.realpath(memory.global_dir()),
                                                                 os.path.realpath(memory.seat_dir(ctx['seat']))):
        files = v['files']
    else:
        files = None
    if files is not None:
        if Path(p).exists():
            files[key] = fingerprint(p)
        else:
            files.pop(key, None)
    if key == os.path.realpath(todo.file_of(ctx['seat'])):
        v['todo'] = todo_view(ctx['seat'])


def errors_notice(s, delivery):
    f = store.state('hook-errors.log')
    try:
        m = f.stat().st_mtime
    except OSError:
        return
    if m <= s.get('errors_told', 0):
        return
    if time.time() - m > ERRORS_NOTICE_TTL:
        s['errors_told'] = m
        return
    delivery.add(t('hook.errors', f=f), on_accept=lambda: s.update(errors_told=m))


def _log_hook_error(source):
    try:
        store.append_line(store.state('hook-errors.log'), f'{time.strftime("%F %T")} {source}\n{traceback.format_exc()}')
    except (OSError, store.LockTimeout):
        pass


def jot(fn, *args, **kw):
    """Write to the journal; a failure there is logged and never changes what the hook decides."""
    try:
        return fn(*args, **kw)
    except Exception:
        _log_hook_error('journal')
        return None


# ------------------------------------------------------------------ events

def register_session(e, s, ctx):
    if e.get('agent_id'):
        return ''  # a Codex subagent shares the parent session's registration
    sid = e.get('session', '')
    status = seats.on_session_start(ctx['seat'], sid)
    s['seat_status'] = status
    fresh = context(e, s)
    fresh['commit'] = ctx['commit']
    ctx.update(fresh)
    return status


def on_session_start(e, s, ctx):
    status = register_session(e, s, ctx)
    if status == 'pending' or (status == 'admitted' and ctx['tier'] >= 1):
        kind, message = ('admit', 'seat.waiting') if status == 'pending' else ('admit-review', 'seat.admitted-auto')
        iid, created = govern.add(
            kind, t(message, seat=who(ctx)), ctx['seat'], ctx['project'], ref=ctx['seat'],
            dedupe=f"admit:{ctx['seat']}", session=e.get('session', ''), return_created=True, notify=False,
        )
        if created and not ctx.get('governance') and not ctx.get('ephemeral'):
            try:
                from . import dispatch
                dispatch.enqueue_upstream_debounced(iid, source_seat='system:admit', delay_seconds=5.0,
                                                    reason='admit_debounce')
            except Exception:
                _log_hook_error('admit wakeup')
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
    delivery = session.Delivery(session_budget())
    give_base(e, s, ctx, full=not compact, delivery=delivery)
    if compact:
        delivery.add(t('session.after-compact', seat=who(ctx)))
        if config.language() == 'zh':
            delivery.add(t('reply.reminder'))
    else:
        daily_lines(ctx, s, delivery)
    if e.get('reason') not in ('resume', 'compact'):  # a new session of the window: what it did last
        membership = (ctx['domain'], ctx['domain_epoch']) if seats.has_domains(ctx['registry']) else None
        delivery.add(jot(journal.recap, ctx['seat'], membership=membership))
    seat_messages(ctx, delivery)
    deliver_pending(s, delivery)
    return {'inject': delivery.parts}


def needs_base(e, s):
    if not s.get('base_at'):
        return True
    if s.get('compacted_at', 0) > s['base_at']:
        return True
    every = config.budget('reinject_turns') or 30
    return e['harness'] in NO_COMPACT_EVENT and s.get('turns_since_base', 0) >= every


def begin_turn(e, s):
    turn_id = e.get('turn_id') or s.get('turn_id')
    if turn_id and turn_id == s.get('turn_id'):
        session.remember_prompt(s, e.get('prompt', ''))  # Codex can receive another user message in this turn
        return False
    jot(journal.close, s, 'interrupted')
    session.new_turn(s, e.get('prompt', ''))
    if turn_id:
        s['turn_id'] = turn_id
    return True


def on_user_turn(e, s, ctx):
    if not s.get('seat_status') and ctx['seat']:  # no session start came: register the window now
        register_session(e, s, ctx)
    if begin_turn(e, s):
        s['turns_since_base'] = s.get('turns_since_base', 0) + 1
    delivery = session.Delivery(session_budget())
    if ctx.get('seat') and not e.get('self_todo_wakeup'):
        if store.state('dispatch-queue.json').exists() or store.state('self-todo-guard.json').exists():
            def _cancel_self_todo():
                from . import dispatch
                dispatch.cancel_self_todo(ctx['seat'], reason='user_or_external_turn', reset_streak=True)
            store.audit(_cancel_self_todo)
    said = e.get('prompt', '')
    is_ext = bool(e.get('external_wakeup'))
    flags = None if is_ext else prompt_flags(s, ctx, said)
    j_prompt = e.get('external_prompt', '') if is_ext else (said if flags is not None else '')
    if not s.get('j'):
        jot(journal.start, s, ctx, j_prompt, flags or [], auto=flags is None)
    elif flags:
        s['j']['flags'] = list(dict.fromkeys(s['j']['flags'] + flags))
    start = needs_base(e, s)
    if start:
        compacted = bool(s.get('base_at')) and s.get('compacted_at', 0) > s['base_at']
        s.setdefault('view', view(ctx))
        give_base(e, s, ctx, full=not s.get('base_at'), delivery=delivery)
        if compacted:
            delivery.add(t('session.after-compact', seat=who(ctx)))
            if config.language() == 'zh':
                delivery.add(t('reply.reminder'))
    if config.feature('norms'):
        for f, _ in norms.changes(s, ctx['project'], deliver=lambda f, text: delivery.add(
                t('norms.changed', f=f) + f'\n<updated-norms path="{f}">\n{text}\n</updated-norms>')):
            log_activity(ctx, 'norms', str(f))
    if not start:
        deliver_domain(s, ctx, delivery)
        if config.feature('memory') and s.get('domain_index_pending') and ctx['domain']:
            idx = memory_index(ctx, e['harness'], delivery.remaining - bool(delivery.parts), domain_only=True)
            if delivery.add(idx):
                saw_domain_index(s, ctx, idx)
            clear_empty_domain_index(s, ctx)
    view_changes(s, ctx, delivery)
    deliver_pending(s, delivery)
    key = inbox_key(ctx)
    if key != s.get('inbox_told'):
        if key == '0|' or delivery.add('\n'.join(inbox_lines(ctx))):
            s['inbox_told'] = key
    daily_lines(ctx, s, delivery)
    seat_messages(ctx, delivery)
    ext_txt = str(e.get('external_prompt') or '')
    is_bg_task_msg = ext_txt.startswith(('Task id ', 'Background command is still running'))
    if e.get('harness') == 'antigravity' and is_ext:
        from . import antigravity_api
        if antigravity_api.is_antigravity_cli(e, session_state=s):
            s['external_wakeup_cli'] = True
            delivery.add(t('wakeup.cli-no-ask-question'))
        if not e.get('self_todo_wakeup') and not is_bg_task_msg:
            delivery.add(t('wakeup.source-line-hint'))
    errors_notice(s, delivery)
    if s.get('tmux_window_id') and os.environ.get('TMUX') and not os.environ.get('AGENT_KIT_NO_TMUX'):
        def _mark_running():
            from . import tmux
            tmux.set_window_status(s['tmux_window_id'], 'running', '▶', seat_id=ctx['seat'], session_id=ctx['session'])
        store.audit(_mark_running)
    blocks, reminders, trials = rules.run(e, ctx)
    for rule, msg in blocks + reminders:  # a user's message is never refused: prompt rules remind
        rules.log_block(e, ctx, rule, 'remind', msg)
        delivery.add(f'[{rule}] {msg}')
    for rule, msg in trials:
        rules.log_block(e, ctx, rule, 'trial', msg)
    return {'inject': delivery.parts}


def deliver_pending(s, delivery):
    for line in session.take(s):
        if not delivery.add(line):
            session.queue(s, line)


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
                store.audit(govern.record_error, 'correction', ctx['seat'], ctx['project'], said=said, session=ctx['session'])
                break
    if builtin.standing_instruction(said):
        flags.append('standing')
    if pats.get('approval') and re.search(pats['approval'], said, re.I):
        flags.append('approval')  # an approach the user confirmed is worth keeping too
    return flags


def shell_tool_key(e):
    tool = e['tool']
    return e.get('tool_use_id') or hashlib.sha256((e['cwd'] + '\0' + tool['command']).encode()).hexdigest()


_SUBAGENT_CID_RE = re.compile(
    r'(?:conversationId|conversation_id)["\'\s:=]+([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})',
    re.I,
)
_ANY_UUID_RE = re.compile(r'\b([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\b', re.I)


def _extract_subagent_conv_id(response):
    """Extract a child subagent conversationId UUID from an invoke_subagent toolResponse."""
    if isinstance(response, dict):
        for k in ('conversationId', 'conversation_id', 'subagentConversationId', 'id'):
            val = response.get(k)
            if isinstance(val, str) and _ANY_UUID_RE.fullmatch(val.strip()):
                return val.strip().lower()
        for sub in ('data', 'result', 'output'):
            if sub in response:
                found = _extract_subagent_conv_id(response[sub])
                if found:
                    return found
        try:
            blob = json.dumps(response, ensure_ascii=False)
        except (TypeError, ValueError):
            return ''
    elif isinstance(response, str):
        blob = response
    else:
        return ''
    m = _SUBAGENT_CID_RE.search(blob)
    if m:
        return m.group(1).lower()
    m2 = _ANY_UUID_RE.search(blob)
    return m2.group(1).lower() if m2 else ''


def count_live_subagents(s, *, env=None):
    """Query LS GetConversation for tracked child subagent CIDs and return live RUN_STATE_RUNNING IDs.

    Prunes finished non-running CIDs from `s['spawned_subagents']`. Fail-open (returns []) when LS is unreachable.
    """
    from . import antigravity_api
    tracked = [str(c).strip().lower() for c in (s.get('spawned_subagents') or ()) if _ANY_UUID_RE.fullmatch(str(c or '').strip())]
    if not tracked:
        return []
    live = []
    keep = []
    for cid in dict.fromkeys(tracked):
        conv = antigravity_api.get_conversation(cid, env=env, forbid_global=False)
        if conv is None:
            # LS unreachable or transient lookup failure -> fail-open (never count as running).
            keep.append(cid)
            continue
        rs = str(conv.get('runState') or '').upper()
        if rs == 'RUN_STATE_RUNNING':
            live.append(cid)
            keep.append(cid)
        elif 'WAITING' in rs:
            keep.append(cid)
    s['spawned_subagents'] = keep[-20:]
    return live


def on_before_tool(e, s, ctx):
    s['tool_started'] = time.time()
    tl = e.get('tool') or {}
    if tl.get('name') == 'invoke_subagent':
        live = count_live_subagents(s)
        ctx['live_subagents'] = live
        ctx['live_subagent_count'] = len(live)
    pol = store.path('policy.json')
    if any(store.rel(p) == 'policy.json' for p in tl.get('paths', [])) or 'policy.json' in tl.get('command', ''):
        s['policy_before'] = pol.read_text(errors='replace') if pol.exists() else None
    todo_paths = [p for p in tl.get('paths', []) if todo.is_todo_file(p)]
    if todo_paths:
        snap = s.setdefault('todo_after_before', {})
        for tp in todo_paths:
            snap[os.path.realpath(tp)] = [
                [it['title'], it.get('after', '')]
                for it in todo.parse(Path(tp))
                if it.get('after') and not it.get('waiting')
            ]
    blocks, reminders, trials = rules.run(e, ctx)
    if (e.get('harness') == 'antigravity'
            and s.get('external_wakeup_cli')
            and tl.get('name') in adapters.QUESTION_TOOLS['antigravity']):
        blocks.append(('AK-cli-external-ask-question', t('rule.cli-external-ask-question')))
    if not blocks and tl.get('kind') == 'shell' and tl.get('name') != 'Monitor':
        from . import shell
        prompt = re.sub(r'<[a-z-]+[^>]*>.*?</[a-z-]+>', ' ', s.get('prompt', ''), flags=re.S)
        if builtin.norm_landing_request(prompt):
            s['rule_write_snapshots'][shell_tool_key(e)] = {
                'started': s['tool_started'],
                'files': {str(p): file_signature(p) for p in writable(ctx)
                          if (store.rel(p) or '').startswith('rules/') or memory.store_of(p) is not None}}
        if shell.pushes(tl.get('command', '')):
            s['push_started'][shell_tool_key(e)] = {'at': s['tool_started'], 'runs': s.get('ci_seen_runs', [])}
        elif ci.checks(tl.get('command', '')):
            s['ci_check_started'][shell_tool_key(e)] = s['tool_started']
            if e.get('harness') == 'antigravity' and s.get('pushed') and ci.is_wait_command(tl.get('command', '')):
                s['ci_wait_started'][shell_tool_key(e)] = s['tool_started']
    for rule, msg in blocks:
        rules.log_block(e, ctx, rule, 'block', msg)
    for rule, msg in reminders:
        rules.log_block(e, ctx, rule, 'remind', msg)
        session.queue(s, f'[{rule}] {msg}')
    for rule, msg in trials:
        rules.log_block(e, ctx, rule, 'trial', msg)
    for rule, msg in blocks:
        jot(journal.blocked, s, ctx, rule)
        if rule == builtin.DIAGRAM_RULE and tl.get('publication'):
            ctx.get('diagram_turn', s)['diagram_blocked'].append(builtin.diagram_target(tl))
            continue  # a block for a different file is expected
        n = s['blocks'].get(rule, 0) + 1
        s['blocks'][rule] = n
        if n == 2 and ctx['seat']:  # the same rule twice in one turn: the agent is trying another way round it
            store.audit(govern.record_error, 'repeated-block', ctx['seat'], ctx['project'],
                        context=f'{rule}: {msg[:200]}', key=rule, session=ctx['session'])
    if not blocks and tl.get('name') in adapters.QUESTION_TOOLS[e['harness']]:
        s['asked_user'] = True
        s['question_in_flight'] = True
    if not blocks and ctx['seat']:
        for st, f, name, desc in memory.recall(e.get('tool'), ctx['seat'], ctx['domain']):
            if session.once(s, f'recall:{st}/{f}'):
                session.queue(s, t('memory.recall', name=name, desc=desc, path=Path(st) / f))
                store.audit(memory.mark_used, Path(st) / f)
    tl = e.get('tool') or {}
    if tl.get('kind') == 'read':
        for p in tl.get('paths', []):
            if memory.store_of(p):
                store.audit(memory.mark_used, p)
    return {'block': blocks}


def writable(ctx):
    """The agent-kit files this session may write, so a shell command is checked against those only (what
    another session wrote meanwhile is that session's business)."""
    files = []
    if ctx['seat']:
        files += memory.notes(memory.seat_dir(ctx['seat'])) + [todo.file_of(ctx['seat'])]
    domain = ctx.get('domain', '')
    if domain and seats.authorize(ctx['seat'], ctx['session'], 'domain_write', domain):
        files += [memory.domain_norms_file(domain)] + memory.notes(memory.domain_dir(domain))
    if ctx['governance']:
        files += [norms.global_file(), store.path('policy.json')] + memory.notes(memory.global_dir())
        if ctx['tier'] >= 1:  # the governance window tends every window's memory and to-dos
            for d in memory.all_stores()[1:]:
                files += memory.notes(d) + [d.parent / 'todo.md']
            for entry in ctx['registry']['seats'].values():
                if entry.get('leads_domain'):
                    domain = entry['leads_domain']
                    files += [memory.domain_norms_file(domain)] + memory.notes(memory.domain_dir(domain))
        d = config.user_rules_dir()
        files += sorted(d.glob('*.py')) if d.exists() else []
    files += norms.project_files(ctx['project'])
    return files


def file_signature(path):
    try:
        stat = Path(path).stat()
        return [stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size, stat.st_ino]
    except OSError:
        return None


def changed_since(since, ctx):
    """This session's files modified since `since`: writes made by shell commands (printf > file, sed -i, mv)
    never show up as a file-write tool."""
    out = []
    own = (str(memory.seat_home(ctx['seat'])) + '/') if ctx['seat'] else None
    named = ctx.get('command', '')
    for f in writable(ctx):
        if f == store.path('policy.json') and f.name not in named:
            continue
        try:
            if f.stat().st_mtime < since - 1:
                continue
        except OSError:
            continue
        mine = own and str(f).startswith(own)
        if mine or f.name in named or str(f.parent) in named or f.parent.name in named:
            out.append(str(f))  # another window's file changed at the same moment is that window's business
    dirs = memory.all_stores() if ctx['governance'] and ctx['tier'] >= 1 else memory.stores(ctx['seat'] or None)
    domain = ctx.get('domain', '')
    if ctx['governance']:
        dirs += [memory.domain_dir(d) for d in rules.active_domains(ctx['registry'])]
    elif domain and seats.authorize(ctx['seat'], ctx['session'], 'domain_write', domain, reg=ctx['registry']):
        dirs.append(memory.domain_dir(domain))
    for d in dirs:  # notes removed by the command
        if not d.exists():
            continue
        tracked = store.git('ls-files', '--', store.rel(d) or '.').stdout.splitlines()
        out += [str(store.home() / x) for x in tracked if x.endswith('.md') and not (store.home() / x).exists()
                and Path(x).name != 'MEMORY.md']
    return out


def help_requested(command):
    for arg in command.argv[1:]:
        if arg == '--':
            break
        if arg in ('-h', '--help'):
            return True
    return False


GH_QUERIES = {('run', 'view'), ('run', 'list'), ('pr', 'view'), ('pr', 'list'), ('pr', 'checks'), ('pr', 'status')}


def gh_query(command):
    if command.name != 'gh':
        return False
    args = command.argv[1:]
    while args:
        if args[0] in ('-R', '--repo'):
            args = args[2:]
        elif args[0].startswith(('-R=', '--repo=')):
            args = args[1:]
        else:
            break
    return tuple(args[:2]) in GH_QUERIES


def work_command(command, extra_reads):
    """Apply the turn-stop evidence threshold without changing shell permission checks."""
    from . import shell
    if shell.simple_read_only(command, extra_reads):
        return False
    if any(shell.redirects_to_file(op, target) for op, target in command.redirects):
        return True
    return not (help_requested(command) or gh_query(command) or shell.shell_script_arg(command) is not None)


def background_wait(tl):
    from . import shell
    if tl.get('exit_code') not in (None, 0):
        return False
    pats = config.policy().get('patterns', {})
    command = tl.get('command', '')
    commands = [c for c in shell.commands(command)
                if c.name and not help_requested(c) and shell.shell_script_arg(c) is None]
    if (command or tl.get('kind') == 'shell') and not commands:
        return False
    if tl.get('run_in_background') or any(re.search(p, tl.get('name', ''), re.I)
                                          for p in pats.get('background_wait_tools', [])):
        return True
    return any(re.search(p, ' '.join([c.name, *c.argv[1:]]), re.I)
               for c in commands for p in pats.get('background_wait_commands', []))


def record_turn_progress(s, ctx, field):
    s[field] = True
    ctx.setdefault('turn_progress', set()).add(field)


def record_ci_tool(e, s, ctx):
    tl = e['tool']
    command, exit_code = tl['command'], tl.get('exit_code')
    ctx['response'] = tl.get('response')
    ctx['shell_cwd'] = tl.get('workdir') or ctx['cwd']
    pushes, updated, unchanged, exact = ci.observed_pushes(command, ctx['shell_cwd'], exit_code, ctx['response'])
    ctx['pushed_repos'] = [root for _, root, _, _ in pushes]
    key = shell_tool_key(e)
    before = s['push_started'].pop(key, {})
    pushed_now = ci.record_pushes(s, pushes, updated, unchanged, before, exact=exact)
    s['ci_wait_started'].pop(key, None)
    if pushed_now:
        s['ci_watch_bg'] = False
        s['ci_wait_started'] = {}
        if s.get('j'):
            s['j']['ci'] = ''
    bg = bool(tl.get('run_in_background'))
    if (not pushed_now and s.get('pushed') and bg and not tl.get('execution_unconfirmed')
            and exit_code in (None, 0) and ci.is_wait_command(command)):
        s['ci_watch_bg'] = True
    allow_missing_output = (e['event'] == 'after_tool' and 'response' not in tl
                            and not tl.get('execution_unconfirmed') and not bg)
    verdict = ci.record_check(s, command, ctx['shell_cwd'], ctx['response'], exit_code=exit_code,
                              started=s['ci_check_started'].pop(key, None), pushed_now=pushed_now,
                              allow_missing_output=allow_missing_output)
    if verdict is not None:
        jot(journal.ci, s, ctx, verdict)
    return pushed_now


def on_after_tool(e, s, ctx):
    tl = e.get('tool') or {}
    execution_confirmed = not tl.get('execution_unconfirmed')
    feedback = []
    me = who(ctx)
    name = tl.get('name')
    if name in adapters.QUESTION_TOOLS[e['harness']]:
        s['asked_user'] = True
        if name != 'request_user_input_async':  # the async tool returns a request receipt, not the user's answer
            s['question_in_flight'] = False
            before = len(s.get('answers', []))
            session.remember_answers(s, tl.get('response'))
            if len(s.get('answers', [])) > before:
                jot(journal.answered, s, ctx, s['answers'][-1]['text'])
    paths = list(tl.get('paths', [])) if tl.get('kind') == 'write' else []
    from . import shell
    walked = shell.walk(tl['command'], e.get('cwd', '')) if tl.get('kind') == 'shell' else []
    ran = [c for c, _ in walked]
    extra_reads = builtin.extra_reads()
    shell_work = any(not shell.simple_read_only(c, extra_reads) for c in ran)
    work_observed = execution_confirmed and (tl.get('kind') == 'write' or any(work_command(c, extra_reads) for c in ran))
    snapshot = s['rule_write_snapshots'].pop(shell_tool_key(e), {}) if tl.get('kind') == 'shell' else {}
    if shell_work:
        ctx['rule_files_before'] = snapshot.get('files')
        ctx['command'] = tl.get('command', '').replace('~', str(Path.home())).replace('$AGENT_KIT_HOME', str(store.home()))
        ctx['by_agent_kit'] = bool(ran) and all(c.name == 'agent-kit' and not c.opaque and not c.redirects or
                                                shell.simple_read_only(c) for c in ran) and \
            any(c.name == 'agent-kit' for c in ran)
        started = snapshot.get('started') or s.get('tool_started') or time.time()
        paths += [p for p in changed_since(started, ctx) if p not in paths]
        for command, cwd in walked:
            # Moving a rule can preserve its mtime, so inspect named writes even when no timestamp changed.
            for path in shell.touched(command, cwd)[0]:
                if Path(path).suffix == '.md' and memory.rule_domain(path) and path not in paths:
                    paths.append(path)
    rejected_paths = set()
    for p in paths:
        domain = memory.domain_of(p)
        if domain and not seats.authorize(ctx['seat'], ctx['session'], 'domain_write', domain, reg=ctx['registry']):
            feedback.append(t('rule.governance-files', path=p))
            rejected_paths.add(os.path.realpath(p))
            continue
        problems = after_write(p, s, ctx, me, tl, work_observed=work_observed)
        if problems:
            rejected_paths.add(os.path.realpath(p))
            feedback.extend(problems)
        elif work_observed:
            record_turn_progress(s, ctx, 'did_work')
        saw_own_write(s, ctx, p)
        jot(journal.wrote, s, ctx, p)
    if execution_confirmed and tl.get('name') == 'invoke_subagent':
        child_cid = _extract_subagent_conv_id(tl.get('response'))
        if child_cid:
            tracked = [c for c in (s.get('spawned_subagents') or ()) if c != child_cid]
            tracked.append(child_cid)
            s['spawned_subagents'] = tracked[-20:]
    if (execution_confirmed and s.get('pushed') and tl.get('name') == 'Monitor' and tl.get('command')
            and tl.get('exit_code') in (None, 0) and ci.is_wait_command(tl['command'])):
        s['ci_watch_bg'] = True
    if execution_confirmed and (not s['background_wait'] or e.get('agent_id')) and background_wait(tl):
        record_turn_progress(s, ctx, 'background_wait')
    if tl.get('kind') == 'shell' and work_observed and not rejected_paths:
        record_turn_progress(s, ctx, 'did_work')
    if tl.get('kind') == 'shell':
        record_ci_tool(e, s, ctx)
        shell_effects(tl['command'], s, ctx, rejected_paths, execution_confirmed=execution_confirmed,
                      successful=tl.get('exit_code') in (None, 0) and not tl.get('run_in_background'))
        if shell_work:
            jot(journal.ran, s, ctx, tl.get('command', ''), tl.get('response'))
    blocks, reminders, trials = rules.run(e, ctx)
    for rule, msg in blocks + reminders:
        rules.log_block(e, ctx, rule, 'remind', msg)
        session.queue(s, f'[{rule}] {msg}')
    for rule, msg in trials:
        rules.log_block(e, ctx, rule, 'trial', msg)
    if ctx.get('policy_rollback_msgs'):
        feedback.extend(ctx.pop('policy_rollback_msgs'))
    told = s.pop('notes', [])  # warnings: said, without stopping the agent
    if e['harness'] == 'antigravity':  # PostToolUse cannot reach the model: hold for the next step
        for f in feedback + told:
            session.queue(s, f)
        return {}
    delivery = session.Delivery(session_budget())
    for line in told:
        session.queue(s, line)
    deliver_pending(s, delivery)
    return {'feedback': feedback, 'inject': delivery.parts}


def after_write(p, s, ctx, me, tl, *, work_observed):
    out = []
    is_todo = todo.is_todo_file(p)
    if config.extra_match(p, 'durable_paths_extra'):
        s['touched_durable'] = True
    d = memory.store_of(p)
    if d is not None:
        s['touched_durable'] = True
        if config.feature('memory'):
            problems, told, ok = memory.after_write(p)
            out += problems
            s.setdefault('notes', []).extend(told)
            if memory.rule_domain(p):
                out += govern.confirm_needed(p)
            if ok:
                keep(ctx, p, f'memory: {Path(p).name}')
                keep(ctx, d / 'MEMORY.md', 'memory index')
                if memory.is_global(d):
                    out += govern.confirm_needed(p)
                    if not ctx['governance'] and memory.triggered(memory.parse(p)[0]):  # the journal seat tidies facts
                        out.append(t('rule.governance-files', path=p))
                        govern.add('proposal', t('review.rule-written', f=Path(p).name, seat=me), ctx['seat'], ctx['project'],
                                   ref=Path(p).stem, dedupe=f'rule-written:{Path(p).name}', target='global')
                    if config.feature('norms'):
                        for f in norms.render(config.config().get('harnesses') or []):
                            activity.log('', 'render', f)
    elif is_todo:
        if config.feature('todo'):
            problems = todo.lint(p)
            out += problems
            if not problems:
                keep(ctx, p, f'todo: {Path(p).parent.name}')
                before_after = (s.get('todo_after_before') or {}).pop(os.path.realpath(p), [])
                before_set = {tuple(x) for x in before_after if isinstance(x, (list, tuple)) and len(x) == 2}
                new_after = [
                    it for it in todo.parse(Path(p))
                    if it.get('after') and not it.get('waiting')
                    and (it['title'], it['after']) not in before_set
                ]
                if new_after and not s.get('background_wait'):
                    s.setdefault('notes', []).append(
                        t('todo.after-no-trigger', title=new_after[0]['title'][:60], after=new_after[0]['after'][:40])
                    )
    else:
        k = norms.kind(p, ctx['project']) if config.feature('norms') else None
        if k:
            s['touched_durable'] = True
            problems = norms.problems(p, k)
            out += problems
            if k == 'global' and not problems:
                norms.render(config.config().get('harnesses') or [])
                keep(ctx, p, 'norms')
            elif k == 'domain' and not problems:
                keep(ctx, p, 'domain norms')
        elif store.rel(p) == 'policy.json':
            s['touched_durable'] = True
            if ctx.get('policy_rollback_msgs'):
                out += ctx.pop('policy_rollback_msgs')
            else:
                # agent-kit's own commands (a rename, a grant) check their change themselves: only edits are put back
                problems = [] if ctx.get('by_agent_kit') else govern.guard_policy_write(p, s.get('policy_before'))
                out += problems
                bad_prefix = t('policy.bad-json', err='').split('（')[0].split('(')[0]
                reg_prefix = t('policy.registry-invalid', err='').split('（')[0].split('(')[0]
                if not any(x.startswith((bad_prefix, reg_prefix)) for x in problems):
                    keep(ctx, p, 'policy')
        elif (store.rel(p) or '').startswith('rules/'):
            s['touched_durable'] = True
            keep(ctx, p, f'rules: {Path(p).name}')
    before = ctx.get('rule_files_before')
    observed_write = tl.get('kind') == 'write' or (tl.get('kind') == 'shell' and before is not None
                                                   and before.get(str(p)) != file_signature(p))
    if work_observed and observed_write and not out and Path(p).is_file():
        if (store.rel(p) or '').startswith('rules/') or (d is not None and memory.triggered(memory.parse(p)[0])):
            s['touched_rule'] = True
    tracks_todo = is_todo or config.extra_match(p, 'todo_files_extra')
    if work_observed and not out and tracks_todo:
        record_turn_progress(s, ctx, 'touched_todo')
    if tl.get('kind') == 'write' or (config.feature('norms') and norms.kind(p, ctx['project'])):
        edits = s['edits']
        edits[p] = edits.get(p, 0) + 1
        normalized = str(p).replace('\\', '/')
        if (ctx['seat'] and not tracks_todo and d is None
                and Path(normalized).name.lower() not in ('todo.md', 'memory.md')
                and not (store.rel(normalized) or '').replace('\\', '/').lower().startswith(('state/', 'journal/', 'governance/'))
                and not journal.temporary(normalized, ctx.get('project', ''), ctx)
                and not config.extra_match(p, 'ephemeral_paths')):
            count = sum(n for path, n in edits.items() if journal.same_path(path, p))
            if count == 4:
                store.audit(govern.record_error, 'rework', ctx['seat'], ctx['project'], context=t('error.rework', f=p),
                            key=f'rework:{Path(p).name}', session=ctx['session'])
    return out


def proposal_args(command):
    """Read proposal options without treating proposal text as command flags."""
    if command.name != 'agent-kit' or command.argv[1:2] != ['propose']:
        return None
    args = iter(command.argv[2:])
    kind = ''
    text = []
    for arg in args:
        if arg == '--':
            text.extend(args)
            break
        if arg in ('--kind', '--target', '--seat', '--reply-to', '--trigger'):
            value = next(args, None)
            if value is None:
                return None
            if arg == '--kind':
                kind = value
        elif arg.startswith('--kind='):
            kind = arg.split('=', 1)[1]
        elif arg.startswith(('--target=', '--seat=', '--reply-to=', '--trigger=')):
            continue
        elif arg in ('--wakeup', '--no-wakeup', '--open', '--json'):
            continue
        elif arg.startswith('-'):
            return None
        else:
            text.append(arg)
    return (kind, text[0]) if len(text) == 1 else None


def proposal_recorded(details, s, ctx):
    kind, text = details
    kind = kind or ('proposal' if ctx.get('domain') else 'rule')
    expected = (f'[{kind}] ' + text)[:1500]
    started = max(s.get('tool_started') or 0, s.get('turn_start') or 0)
    response = ctx.get('response') or ''
    if isinstance(response, dict):
        response = response.get('stdout') or response.get('text') or response.get('content') or ''
    response = str(response)
    return any(item.get('kind') == 'proposal' and item.get('seat') == ctx.get('seat')
               and item.get('text') == expected and item.get('id') and item['id'] in response
               and item.get('created_unix', 0) >= started
               for item in govern.open_items())


def shell_effects(cmd, s, ctx, rejected_paths, *, execution_confirmed, successful=True):
    from . import shell
    pats = config.policy().get('patterns', {})
    cwd = ctx.get('shell_cwd') or ctx.get('cwd', '')
    extra_reads = builtin.extra_reads()
    walked = shell.walk(cmd, cwd)
    for index, (c, here) in enumerate(walked):
        if help_requested(c) or not work_command(c, extra_reads):
            continue
        sub = [a for a in c.argv[1:] if not a.startswith('-')][:2] if c.name == 'agent-kit' else []
        if execution_confirmed and sub[:1] == ['todo']:
            s['touched_todo'] = True
        if sub[:1] == ['propose'] or sub == ['seat', 'propose-duty']:
            details = proposal_args(c)
            direct = (index == len(walked) - 1 and c.sep != '&'
                      and all(previous.sep == '&&' for previous, _ in walked[:index]))
            if execution_confirmed and (successful and direct or details and proposal_recorded(details, s, ctx)):
                s['proposed'] = True
                s['touched_durable'] = True
                if details and details[0] == 'rule':
                    s['touched_rule'] = True
        elif sub[:1] == ['dispatch']:
            if execution_confirmed and successful and ctx.get('governance'):
                s['touched_rule'] = True
        elif sub[:1] in (['memory'], ['norms'], ['rules'], ['seat'], ['error']):
            s['touched_durable'] = True
        for w in shell.mentioned_paths(c, here):
            if execution_confirmed and config.extra_match(w, 'todo_files_extra') and os.path.realpath(w) not in rejected_paths:
                s['touched_todo'] = True
            if config.extra_match(w, 'durable_paths_extra'):
                s['touched_durable'] = True
    if pats.get('revert') and ctx['seat'] and not (ctx.get('tier', 0) >= 1 and ctx.get('governance')):  # governance undoing its own plan
        for c in shell.commands(cmd):
            if c.name != 'git':
                continue  # quoted text, a commit message, another tool's arguments are not a revert
            _, sub_, rest = shell.git_parts(c.argv)
            if re.match(pats['revert'], ' '.join(['git', sub_ or ''] + list(rest))):  # from the subcommand on
                store.audit(govern.record_error, 'revert', ctx['seat'], ctx['project'], context=cmd[:300], session=ctx['session'])
                break


def first_ci_notice(s):
    key = 'ci_failure_reported' if s['ci_status'] == 'failed' else 'ci_wait_reported'
    if s[key]:
        return False
    s[key] = True
    return True


def _step_matches_prompt(step_text, prompt):
    """Missing text leaves the step id usable. Different bodies identify separate requests."""
    prompt = prompt.strip()
    return not step_text or not prompt or step_text == prompt


def backfill_user_input_step(e, s, ctx=None, *, user_step=None):
    """Refresh the user step and recognize a delayed repeat without restarting the turn."""
    if e.get('harness') != 'antigravity':
        return
    restored = s.get('last_user_input') or ''
    pending = s.get('bg_wakeup_pending_step')
    has_pending = pending is not None  # An empty id means the prior user step was outside the tail or unknown.
    if has_pending:
        # Stop may already carry the next request. Leave its step for its own invocation.
        if e.get('prompt') and e['prompt'] != restored:
            s.pop('bg_wakeup_pending_step', None)
            return
    elif s.get('last_user_input_step') and not (s.get('prompt') and s.get('user_step_unconfirmed')):
        # A confirmed turn (including a Stop continuation) must not absorb a later input.
        return
    if not e.get('transcript'):
        return
    if user_step is None:
        from .adapters import antigravity as agy_ad
        user_step = agy_ad.last_user_input_step_and_text(e['transcript'])
    step, content_text = user_step
    if not step or (has_pending and step == pending) or step == s.get('stale_user_input_step'):
        return
    if not has_pending and step == s.get('last_user_input_step'):
        return
    # The next request can reach the transcript before lastUserInput. Leave it for its own turn,
    # including on later callbacks after this wakeup's pending id has been cleared.
    if not _step_matches_prompt(content_text, restored):
        s.pop('bg_wakeup_pending_step', None)
        return
    s['last_user_input_step'] = step
    s.pop('stale_user_input_step', None)
    if not has_pending:
        return  # An external wakeup can learn the historical step without replaying it.

    # A new USER_INPUT arrived after invocation 0. Keep any work already in the journal.
    s.pop('bg_wakeup_pending_step', None)
    session.remember_prompt(s, restored)
    if ctx is None:
        return
    flags = prompt_flags(s, ctx, restored)
    auto = flags is None
    j_prompt = '' if auto else restored
    if s.get('j'):
        j = s['j']
        j['auto'] = auto
        j['prompt'] = redact.clean(j_prompt, journal.PROMPT)
        j['flags'] = list(dict.fromkeys(j.get('flags', []) + (flags or [])))
    else:
        jot(journal.start, s, ctx, j_prompt, flags or [], auto=auto)


def on_turn_stop(e, s, ctx):
    backfill_user_input_step(e, s, ctx)
    if s.get('last_user_input_step'):
        s.pop('user_step_unconfirmed', None)
    if e.get('harness') == 'antigravity' and s.get('turn_start') and 'prompt' in s:
        # Stop can repeat the previous human's lastUserInput after a wakeup.
        e['prompt'] = s['prompt'] or ''
    pats = config.policy().get('patterns', {})
    reply = e.get('reply', '')
    if reply and pats.get('retraction') and re.search(pats['retraction'], reply, re.I) and \
            session.once(s, f"retract:{s.get('turn_start')}"):
        store.audit(govern.record_error, 'retraction', ctx['seat'], ctx['project'], said=(s.get('prompt') or '')[:200],
                    context=reply[:400], session=ctx['session'])
    domain = ctx.get('domain')
    catalog = rules.all_rules(domains=(domain,) if domain else ())
    if s.get('pushed') and any(r.id == 'AK-push-ci' and r.source == 'builtin' and r.action != 'off' and r.applies(ctx)
                               for r in catalog):
        ci.refresh(s)
        if s['ci_status'] in ('success', 'failed'):
            jot(journal.ci, s, ctx, s['ci_checked'])
        elif s.get('j'):
            s['j']['ci'] = ''
    blocks, reminders, trials = rules.run(e, ctx, rules=catalog)
    out = []
    for rule, msg in blocks:
        again = rule == 'AK-reply-language' and s['stop_blocked'].count(rule) == 1  # a rewrite still not in the user's language
        if rule == 'AK-push-ci':
            if not first_ci_notice(s):
                continue
        elif rule in s['stop_blocked'] and not again:
            continue
        s['stop_blocked'].append(rule)
        if ctx['tier'] == 0 and rule in builtin.SOFT_AT_TIER0:  # no governance yet: remind, do not send back
            rules.log_block(e, ctx, rule, 'remind', msg)
            session.queue(s, t('stop.soft', rule=rule, msg=msg))
            continue
        rules.log_block(e, ctx, rule, 'block', msg)
        out.append((rule, msg))
    for rule, msg in reminders:
        if rule == 'AK-push-ci' and not first_ci_notice(s):
            continue
        rules.log_block(e, ctx, rule, 'remind', msg)
        session.queue(s, f'[{rule}] {msg}')
    for rule, msg in trials:
        rules.log_block(e, ctx, rule, 'trial', msg)
    s['continuing'] = bool(out)  # Antigravity: the continuation after a stop block is the same turn
    s['continuing_at'] = time.time() if out else 0.0
    for rule, _ in out:
        jot(journal.blocked, s, ctx, rule, at_stop=True)
    # A delayed external delivery must not restart a continuation after a Stop block.
    if e.get('harness') == 'antigravity' and e.get('transcript'):
        from .adapters import antigravity as agy_ad
        ext_step_id, _ = agy_ad.last_external_message(e['transcript'])
        if ext_step_id:
            s['last_external_step'] = ext_step_id
    if not out:  # the turn ends here (sent back, it goes on and ends later)
        s.pop('bg_wakeup_pending_step', None)
        was_question = bool(s.get('question_in_flight'))
        has_bg_wait = bool(s.get('background_wait'))
        has_reply = bool(str(reply or '').strip())
        has_err = False
        if e.get('transcript') and has_reply and not was_question and not has_bg_wait:
            try:
                tp = Path(e['transcript'])
                if len(tp.parents) >= 4:
                    from . import antigravity_api
                    tr_info = antigravity_api._transcript_info(s.get('sid', ''), [tp.parents[3]])
                    if tr_info and (tr_info.get('model_error') or tr_info.get('tool_error') or tr_info.get('waiting_question')):
                        has_err = True
            except OSError:
                pass
        allow_self_todo = bool(has_reply and not was_question and not has_bg_wait and not has_err)
        s['question_in_flight'] = False
        s['last_turn_end'] = time.time()
        jot(journal.close, s, 'done', reply)
        in_tm = bool(os.environ.get('TMUX') and not os.environ.get('AGENT_KIT_NO_TMUX'))
        has_todo_file = bool(ctx.get('seat') and todo.file_of(ctx['seat'], create=False).is_file())
        if in_tm or store.state('dispatch-queue.json').exists() or has_todo_file:
            def _after_stop():
                from . import dispatch
                dispatch.on_turn_finished(
                    ctx['seat'],
                    session_id=ctx.get('session', ''),
                    allow_self_todo=allow_self_todo,
                )
            store.audit(_after_stop)
    r = {'block': out}
    if not out and config.config().get('show_background'):
        line = activity.summary(ctx['seat'], s.get('turn_start', 0))
        if line:
            r['notice'] = line
    return r


def on_pre_invocation(e, s, ctx):
    """Antigravity: a new user turn, an external or background wakeup, or the next step of the same turn.
    A continuation after a stop check counts once (within 15s); stale `continuing` never swallows
    a new user turn or External Agent `agentapi send-message` wakeup."""
    from .adapters import antigravity as agy_ad

    continuing = bool(s.get('continuing'))
    cont_at = float(s.get('continuing_at') or 0.0)
    s['continuing'] = False
    s['continuing_at'] = 0.0
    if continuing and cont_at and (time.time() - cont_at > 15.0):
        continuing = False
    if e.get('checkpoint') and e['checkpoint'] != s.get('checkpoint_seen'):
        if s.get('checkpoint_seen') is not None or s.get('base_at'):
            s['compacted_at'] = time.time()  # the history was compacted: give the base picture again
        s['checkpoint_seen'] = e['checkpoint']
    raw_prompt = e.get('prompt', '')
    had_prev_prompt = ('last_user_input' in s) or bool(s.get('prompt'))
    prev_user_input = s['last_user_input'] if 'last_user_input' in s else s.get('prompt', '')
    prompt_changed = raw_prompt != prev_user_input
    inv0 = e.get('invocation', 0) == 0
    ext_marker = None
    ext_step_id, ext_tr_text = '', ''
    if inv0 and (not prompt_changed or not had_prev_prompt):
        from . import dispatch
        ext_marker = dispatch.consume_external_wakeup(s.get('sid', ''))
        ext_step_id, ext_tr_text = agy_ad.last_external_message(e.get('transcript', ''))
    is_new_ext_step = bool(ext_step_id and ext_step_id != s.get('last_external_step', ''))
    prev_user_step = s.get('last_user_input_step', '')
    user_step_id, user_step_text, only_other_steps = '', '', False
    if (inv0 or prompt_changed) and e.get('transcript'):
        user_step_id, user_step_text, only_other_steps = agy_ad.user_input_tail_with_text(e['transcript'])
    step_matches_prompt = _step_matches_prompt(user_step_text, raw_prompt)
    # A pending wakeup with an empty id still establishes a boundary for a Stop continuation.
    prior_step = prev_user_step or (s.get('bg_wakeup_pending_step') if continuing else None)
    stale_step = s.get('stale_user_input_step', '')
    is_new_user_step = bool(user_step_id and prior_step is not None and user_step_id != prior_step
                            and user_step_id != stale_step and step_matches_prompt)
    is_ext_wakeup = bool(inv0 and (not prompt_changed or not had_prev_prompt)
                         and (is_new_ext_step or (ext_marker and not is_new_user_step)))
    new = prompt_changed or (inv0 and (not continuing or is_ext_wakeup or is_new_user_step))
    if new:
        s['last_user_input'] = raw_prompt
        s.pop('bg_wakeup_pending_step', None)
        s.pop('user_step_unconfirmed', None)
        if is_ext_wakeup:
            if not prev_user_step and user_step_id and user_step_id != stale_step and step_matches_prompt:
                s['last_user_input_step'] = user_step_id
                s.pop('stale_user_input_step', None)
            if ext_step_id:
                s['last_external_step'] = ext_step_id
            ext_label = (ext_marker.get('trigger') if ext_marker else '') or ext_tr_text
            e['external_wakeup'] = True
            e['external_prompt'] = ext_label
            e['self_todo_wakeup'] = bool(
                (ext_marker and ext_marker.get('kind') == 'self_todo')
                or str(ext_label or '').startswith('【空闲待办接力】')
            )
            e['prompt'] = ''
        else:
            is_bg_wakeup = (inv0 and not prompt_changed and had_prev_prompt
                            and ((bool(prev_user_step) and user_step_id == prev_user_step)
                                 or (bool(stale_step) and user_step_id == stale_step)
                                 or (bool(user_step_id) and not step_matches_prompt)
                                 or only_other_steps))
            if is_bg_wakeup:
                s['bg_wakeup_pending_step'] = prev_user_step
                e['prompt'] = ''  # keep both last_user_input fields for subsequent wakeups
            else:
                if not is_new_user_step:
                    s['user_step_unconfirmed'] = True
                if prompt_changed and user_step_id and (not step_matches_prompt or user_step_id == stale_step):
                    s['stale_user_input_step'] = user_step_id
                    s['last_user_input_step'] = ''
                elif prompt_changed and prev_user_step and not is_new_user_step:
                    # Even the next step may still see the previous turn while the transcript flushes.
                    s['stale_user_input_step'] = prev_user_step
                    s['last_user_input_step'] = ''
                else:
                    s['last_user_input_step'] = user_step_id
                    s.pop('stale_user_input_step', None)
        e['event'] = 'user_turn'
        return on_user_turn(e, s, ctx)
    # A Stop continuation must use the same transcript snapshot that decided the turn boundary.
    backfill_user_input_step(e, s, ctx, user_step=(user_step_id, user_step_text) if inv0 else None)
    if e.get('transcript') and (s.get('external_wakeup_cli') or not s.get('last_external_step')):
        step_ext_id, _ = agy_ad.last_external_message(e.get('transcript', ''))
        if step_ext_id:
            s['last_external_step'] = step_ext_id
    e['event'] = 'step'
    delivery = session.Delivery(session_budget())
    if s.get('base_at') and s.get('compacted_at', 0) > s['base_at']:  # compacted in the middle of a turn
        give_base(e, s, ctx, full=False, delivery=delivery)
        delivery.add(t('session.after-compact', seat=who(ctx)))
        if config.language() == 'zh':
            delivery.add(t('reply.reminder'))
    deliver_pending(s, delivery)
    return {'inject': delivery.parts}


def on_step(e, s, ctx):
    delivery = session.Delivery(session_budget())
    deliver_pending(s, delivery)
    return {'inject': delivery.parts}


def on_tool_failure(e, s, ctx):
    tl = e['tool']
    if tl.get('kind') == 'shell':
        s['rule_write_snapshots'].pop(shell_tool_key(e), None)
    if tl['name'] in adapters.QUESTION_TOOLS[e['harness']]:
        s['asked_user'] = True
        s['question_in_flight'] = False
    elif tl['kind'] == 'shell':
        from . import shell
        extra_reads = builtin.extra_reads()
        if any(work_command(c, extra_reads) for c in shell.commands(tl['command'])):
            record_turn_progress(s, ctx, 'did_work')
        if (shell.pushes(tl['command']) or ci.checks(tl['command'])) and record_ci_tool(e, s, ctx):
            jot(journal.ran, s, ctx, tl['command'], tl.get('response'))
    return {}


HANDLERS = {'session_start': on_session_start, 'user_turn': on_user_turn, 'before_tool': on_before_tool,
            'after_tool': on_after_tool, 'turn_stop': on_turn_stop, 'pre_invocation': on_pre_invocation,
            'step': on_step, 'tool_failure': on_tool_failure}


def run_ephemeral(e, s, ctx):
    """A worker or a snapshot: the safety rules only."""
    if e['event'] == 'before_tool':
        blocks = rules.run(e, ctx)[0]
        for rule, msg in blocks:
            rules.log_block(e, ctx, rule, 'block', msg)
        return {'block': blocks}
    return {}


def recovery_shell_prefix_safe(c):
    from . import cli, shell
    if c.argv and c.original[-len(c.argv):] != c.argv:
        return False  # a wrapper can reinterpret the original arguments
    prefix = c.original[:-len(c.argv)] if c.argv else c.original
    sensitive = ('AGENT_KIT_', 'GIT_', 'LD_', 'DYLD_', 'PYTHON', 'PERL', 'RUBY', 'BASH_FUNC_')
    identity = {'PATH', 'HOME', 'USER', 'LOGNAME', 'SHELL', 'IFS', 'ENV', 'BASH_ENV', 'ZDOTDIR', 'CDPATH',
                'PAGER', 'LESSOPEN', 'LESSCLOSE', 'NODE_OPTIONS', 'RIPGREP_CONFIG_PATH', *cli.AGENT_ENV}
    for i, arg in enumerate(prefix):
        if re.match(r'^[A-Za-z_]\w*=', arg):
            name = arg.partition('=')[0]
            if name in identity or name.startswith(sensitive):
                return False
        elif arg in shell.KEYWORDS or arg in ('env', 'command', 'exec', 'builtin', 'time', 'nice', 'timeout'):
            continue
        elif i and ((prefix[i - 1] == 'env' and arg == '--') or
                    (prefix[i - 1] == 'timeout' and re.fullmatch(r'\d+(?:\.\d+)?[smhd]?', arg))):
            continue
        else:
            return False
    return True


def registry_recovery_allowed(e):
    """Use only recognized reads and the registry CLI when seat permissions are unavailable."""
    from . import shell
    tool = e.get('tool') or {}
    if tool.get('kind') == 'read' or tool.get('name') in adapters.QUESTION_TOOLS[e['harness']]:
        return True
    if tool.get('kind') != 'shell':
        return False
    extra_reads = builtin.extra_reads()
    for c in shell.commands(tool.get('command', '')):
        # Wrappers can replace the CLI's environment, and here-documents can execute substitutions.
        if c.opaque or c.bodies or not recovery_shell_prefix_safe(c):
            return False
        if c.argv and c.argv[0] != c.name:
            executable = str(store.REPO / 'bin' / 'agent-kit') if c.name == 'agent-kit' else shutil.which(c.name)
            if not os.path.isabs(c.argv[0]) or not executable or os.path.realpath(c.argv[0]) != os.path.realpath(executable):
                return False
        sub = c.argv[1:3] if c.name == 'agent-kit' else []
        if sub[:1] in (['off'], ['on']):
            if shell.redirect_targets(c, e.get('cwd', '')):
                return False
        elif (sub == ['rules', 'test'] or not shell.simple_read_only(c, extra_reads)
              or shell.write_targets(c, e.get('cwd', ''))):
            return False
    return True


def render_registry_failure(ad, e, exc, *, saved_state=None):
    if e['event'] == 'before_tool' and registry_recovery_allowed(e):
        ctx = unseated_context(e, {})
        ctx['registry_unavailable'] = True
        key = builtin.private_key(e, ctx)
        if key:
            return ad.render(e, {'block': [('AK-private-key', key)]})
        protected = builtin.scoped_reads(e, ctx)
        if protected:
            return ad.render(e, {'block': [('AK-governance-files', protected)]})
        catalog = [rule for rule in rules.all_rules() if rule.source != 'builtin']
        blocks, reminders, trials = rules.run(e, ctx, rules=catalog)
        for action, hits in (('block', blocks), ('remind', reminders), ('trial', trials)):
            for rule, msg in hits:
                rules.log_block(e, ctx, rule, action, msg)
        if saved_state is not None and reminders:
            state_key, s = saved_state
            for rule, msg in reminders:
                session.queue(s, f'[{rule}] {msg}')
            session.save_state(state_key, s)
        return ad.render(e, {'block': blocks})
    text = f'{exc}\n' + seats.recovery_message(exc)
    if e['event'] == 'before_tool':
        return ad.render(e, {'block': [('AK-seat-registry', text)]})
    if e['event'] in ('user_turn', 'session_start', 'pre_invocation', 'step'):
        if e['event'] == 'pre_invocation':
            e['event'] = 'user_turn'
        return ad.render(e, {'inject': [text]})
    return '', text + '\n', 0


def handle(harness, data):
    """Run the core on one payload. Returns (stdout, stderr, exit code)."""
    started = time.time()
    ad = adapters.get(harness)
    e = ad.parse(data)
    if not e.get('event'):
        return ad.render(e, {})
    try:
        return run_event(harness, ad, e, started)
    except seats.RegistryError as exc:
        return render_registry_failure(ad, e, exc)


def run_event(harness, ad, e, started):
    sid = e.get('session', '')
    agent_id = e.get('agent_id')
    event = e['event']
    state_key = (sid, agent_id) if agent_id else sid
    store.ensure_repo()
    with session.lock(sid):
        s = session._load_state(state_key)
        known_session = bool(sid and s.get('sid') == sid)
        parent = session._load_state(sid) if agent_id else {}
        parent_turn = parent.get('turn_id') or parent.get('turn_start')
        if agent_id:
            if not s.get('sid'):
                s.update({key: parent[key] for key in ('seat', 'project', 'ephemeral', 'seat_binding') if key in parent})
            if event == 'subagent_start' or 'parent_turn' not in s:
                s['parent_turn'] = parent_turn
        new = not s.get('sid') and event == 'session_start' and e.get('reason') not in ('resume', 'compact')
        s['sid'], s['harness'] = sid, harness
        s.setdefault('cwd', e.get('cwd', ''))
        if harness == 'antigravity' and os.environ.get('ANTIGRAVITY_LS_ADDRESS'):
            def _cache_ls():
                from . import antigravity_api
                antigravity_api.record_ls_env(session_id=sid)
            store.audit(_cache_ls)
        if not agent_id and os.environ.get('TMUX') and not os.environ.get('AGENT_KIT_NO_TMUX'):
            pane = os.environ.get('TMUX_PANE', '')
            if pane:
                try:
                    from . import tmux
                    if s.get('tmux_pane') != pane or not s.get('tmux_window_id'):
                        matched, wid, _ = tmux.verify_pane_session(pane, sid, harness=harness)
                        if matched:
                            s['tmux_pane'] = pane
                            if wid:
                                s['tmux_window_id'] = wid
                    if s.get('tmux_pane') and s.get('tmux_pane') != pane:
                        _, _, foreign = tmux.verify_pane_session(s['tmux_pane'], sid, harness=harness)
                        if foreign:
                            s.pop('tmux_pane', None)
                            s.pop('tmux_window_id', None)
                    elif s.get('tmux_pane') == pane:
                        _, _, foreign = tmux.verify_pane_session(pane, sid, harness=harness)
                        if foreign:
                            s.pop('tmux_pane', None)
                            s.pop('tmux_window_id', None)
                except Exception:
                    pass
        if e.get('transcript'):
            s['transcript'] = e['transcript']  # where governance reads what this window said
        adapters.normalize(e)
        if not s.get('project'):
            s['project'] = seats.project_root(e.get('cwd'))
        pause = paused(s['project'], sid)
        remember_consent = event in ('user_turn', 'pre_invocation') and (e.get('prompt') != s.get('prompt') or
                          e.get('turn_id') and e['turn_id'] != s.get('turn_id'))
        if pause and remember_consent:
            begin_turn(e, s)  # `agent-kit on --quote` must still find the user's words
        policy_rollback_msgs = []
        try:
            if pause == 'project':
                seats.identify_ephemeral(e, s)
                ctx = unseated_context(e, s)
            else:
                ctx = context(e, s)
        except seats.RegistryError as exc:
            pol = store.path('policy.json')
            tl = e.get('tool') or {}
            touched_pol = (
                event == 'after_tool'
                and 'policy_before' in s
                and (any(store.rel(p) == 'policy.json' for p in tl.get('paths', []))
                     or 'policy.json' in tl.get('command', ''))
                and pol.exists()
            )
            recovered = False
            if touched_pol:
                policy_rollback_msgs = govern.guard_policy_write(pol, s.pop('policy_before', None))
                try:
                    ctx = context(e, s)
                    recovered = True
                except seats.RegistryError as exc2:
                    exc = exc2
            if not recovered:
                if remember_consent and known_session:
                    if not pause:
                        begin_turn(e, s)
                    session.save_state(state_key, s)
                return render_registry_failure(ad, e, exc, saved_state=(state_key, s) if known_session else None)
        if policy_rollback_msgs:
            ctx['policy_rollback_msgs'] = list(policy_rollback_msgs)
        for warning in config.policy_warnings():
            if session.once(s, 'policy:' + warning):
                session.queue(s, warning)
        if not ctx['ephemeral']:
            if parent.get('sid') and not parent.get('ephemeral'):
                session.follow_rename(parent, ctx['registry'])
                session.follow_binding(parent, sid, ctx['registry'])
            epoch = ctx['domain_epoch']
            turn = s.get('j')
            if turn and (turn['seat'], turn.get('domain', ''), turn.get('domain_epoch', '')) != (
                    ctx['seat'], ctx['domain'], epoch):
                jot(journal.close, s, 'interrupted')
            session.update_domain(s, ctx['domain'], epoch, new=new)
            if event not in ('user_turn', 'subagent_start', 'subagent_stop') and e.get('turn_id') and e['turn_id'] != s.get('turn_id'):
                begin_turn(e, s)  # a tool or Stop can be the first event observed for this turn
        if agent_id and parent_turn and s.get('parent_turn') == parent_turn and harness == 'claude':
            ctx['diagram_turn'] = parent
        if event == 'subagent_stop':
            jot(journal.close, s, 'done', e.get('reply', ''))
            r = {}
        elif event == 'subagent_start':
            r = {}
        elif pause:
            r = {}
            if e['event'] == 'before_tool':  # what would have been blocked is still recorded
                boundaries = {'AK-internal-files', 'AK-governance-files', 'AK-seat-scope', 'AK-strict-readonly'}
                enforced = []
                catalog = [r for r in rules.builtin() if r.id not in boundaries] if pause == 'project' else None
                for rule, msg in rules.run(e, ctx, rules=catalog)[0]:
                    if pause == 'session' and rule in boundaries:
                        enforced.append((rule, msg))
                    rules.log_block(e, ctx, rule, 'block' if (rule, msg) in enforced else 'paused', msg)
                r = {'block': enforced}
        elif ctx['ephemeral']:
            r = run_ephemeral(e, s, ctx)
        else:
            r = HANDLERS[e['event']](e, s, ctx)
        rendered = ad.render(e, r)
        if pause == 'project':
            session.save_state(state_key, s)
        else:
            session.save(state_key, s)
        if agent_id and parent_turn and s.get('parent_turn') == parent_turn:
            progress = {field: True for field in ctx.get('turn_progress', ()) if not parent[field]}
            diagram_blocked = ctx.get('diagram_turn') is parent and any(
                rule == builtin.DIAGRAM_RULE for rule, _ in r.get('block', []))
            if progress or diagram_blocked:
                parent.update(progress)
                session.save(sid, parent)
        if ctx['commit']:
            msgs = list(dict.fromkeys(m for _, m in ctx['commit']))
            store.commit('; '.join(msgs)[:200], who(ctx), [p for p, _ in ctx['commit']])
    store.audit(heartbeat, harness, e['event'], (time.time() - started) * 1000)
    return rendered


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
