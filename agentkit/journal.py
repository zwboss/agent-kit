"""What each window did, day by day, written by the hooks themselves: no window writes a word of it.

A turn (a user message up to the reply that ends it) is gathered in the session state while it runs: the
user's words, the files it wrote, the commands that changed something and what came of them (commits,
pushes, tests, CI), what was blocked, the user's answers to questions, memory and to-do changes. When the
turn ends the record is appended to state/journal/<day>.jsonl, one line, once. A turn that never saw its
end (interrupted, the window closed) is written when the next one starts or the session starts again;
one that is still running is read from its session state.

Kept on this machine only (state/ is not in git), secrets masked before anything is written (redact),
the user's words and the reply cut to a few hundred characters, 30 days of records and 180 of pages.

Read by: the day page (`agent-kit journal [day]`, written for yesterday by the daily run), the daily
look-back (every turn since the last run, corrections and standing instructions first), the weekly
digest (each window's week), a new session of a window (its last turns), and the window whose seat has
the tag `journal`, which the daily run hands the page and the look-back to.
"""
import json
import os
import re
import time
from pathlib import Path

from . import config, redact, session, store
from .i18n import t

PROMPT, REPLY, CMD, ANSWER = 400, 400, 160, 300
MAX_WRITES, MAX_CMDS, MAX_ANSWERS = 15, 12, 6
GAP = 25 * 60  # a pause this long starts a new stretch of work on the page
TEST_PROGRAMS = {'pytest', 'py.test', 'tox', 'nox', 'ctest', 'jest', 'vitest', 'mocha', 'phpunit', 'rspec'}
TEST_FAIL = re.compile(r'\bFAILED\b|\b[1-9]\d* (?:failed|errors?)\b|^FAIL\b|Traceback \(most recent', re.M)
TEST_OK = re.compile(r'^OK\b|\b\d+ passed\b|\ball (?:\w+ )?passed\b|^PASS(?:ED)?\b', re.M)
FENCE = re.compile(r'```.*?```', re.S)


def day_file(day):
    return store.state('journal', f'{day}.jsonl')


def page_file(day):
    return store.state('journal', f'{day}.md')


def iso(ts):
    return time.strftime('%Y-%m-%dT%H:%M:%S', time.localtime(ts))


# ------------------------------------------------------------------ gathering (inside the hooks)

def start(s, ctx, prompt, flags=(), auto=False):
    s['j'] = dict(start=time.time(), seat=ctx.get('seat', ''), project=ctx.get('project', ''),
                  domain=ctx.get('domain', ''), domain_epoch=ctx.get('domain_epoch', ''),
                  prompt=redact.clean(prompt, PROMPT), flags=list(flags), auto=auto, writes=[], nwrites=0, cmds=[],
                  ncmds=0, tests={}, commits=0, pushed=False, ci='', blocks={}, stop_blocks=[], answers=[], memory=[], compact=False)


def current(s, ctx):
    """The turn being gathered; work after a turn ended (a background notice woke the agent) is a turn too."""
    if not s.get('j'):
        start(s, ctx, '', auto=True)
    return s['j']


def where(p, project):
    p = str(p)
    if project and p.startswith(project.rstrip('/') + '/'):
        return p[len(project.rstrip('/')) + 1:]
    home = str(Path.home())
    return '~' + p[len(home):] if p.startswith(home + '/') else p


def same_path(left, right):
    """Compare case variants using the filesystem that contains the path."""
    left, right = str(left), str(right)
    if left == right:
        return True
    if left.casefold() != right.casefold():
        return False
    try:
        return os.path.samefile(left, right)
    except FileNotFoundError:
        if os.path.exists(left) or os.path.exists(right):
            return False
        # Hooks can name a missing file. Test a real entry on the directory's own volume.
        parent = next((p for p in Path(left).parents if p.is_dir()), None)
        if parent is not None:
            try:
                with os.scandir(parent) as entries:
                    for entry in entries:
                        if entry.name != entry.name.swapcase():
                            return os.path.samefile(entry.path, parent / entry.name.swapcase())
                if parent.name != parent.name.swapcase() and parent.stat().st_dev == parent.parent.stat().st_dev:
                    return os.path.samefile(parent, parent.with_name(parent.name.swapcase()))
            except OSError:
                pass
    except OSError:
        pass
    return False


def under_path(path, root):
    root = Path(root)
    prefix = Path(*path.parts[:len(root.parts)])
    return same_path(prefix, root)


def temporary(p, project='', ctx=None):
    """Scratch space (scope_temp + session's Antigravity scratch/), unless it is the window's own project (a project may live under /tmp)."""
    path = Path(p)
    if project and under_path(path, project):
        return False
    roots = list(config.policy_paths('scope_temp'))
    if ctx:
        from . import builtin
        roots.extend(builtin.antigravity_scratch_dirs(ctx))
    return any(under_path(path, root) for root in roots)


def wrote(s, ctx, p):
    from . import memory, todo
    j = current(s, ctx)
    if temporary(p, j['project'], ctx) or str(p).startswith('/dev/'):
        return
    if memory.store_of(p) is not None:
        name = Path(p).name
        if name != 'MEMORY.md' and name not in j['memory']:
            j['memory'].append(name)
        return
    if todo.is_todo_file(p):
        return  # to-do changes come from the turn state (touched_todo)
    w = where(p, j['project'])
    if w in j['writes']:
        return
    j['nwrites'] += 1
    if len(j['writes']) < MAX_WRITES:
        j['writes'].append(w)


def ran(s, ctx, cmd, response):
    """A shell command that changed something: what it was, the files it wrote, commits, tests."""
    from . import shell
    j = current(s, ctx)
    said = response if isinstance(response, str) else json.dumps(response, ensure_ascii=False) if response else ''
    kind, testing = '', False
    cwd = ctx.get('shell_cwd') or ctx.get('cwd', '')
    for c, here in shell.walk(cmd, cwd):
        testing = testing or runs_tests(c.name, c.argv)
        if c.name == 'git' and shell.git_parts(c.argv)[1] == 'commit':
            j['commits'] += 1
            kind = kind or 'commit'
        elif c.name != 'git' and not shell.simple_read_only(c):
            for p in shell.touched_paths(c, here):
                if not os.path.isdir(p):
                    wrote(s, ctx, p)
    repos = ctx.get('pushed_repos') or []
    if repos:
        kind, j['pushed'] = 'push', True
        j['needs_ci'] = j.get('needs_ci', False) or any(shell.has_ci(r) for r in repos)
    if testing:
        kind = 'test'
        tail = said[-3000:].replace('\\n', '\n')
        result = 'fail' if TEST_FAIL.search(tail) else 'ok' if TEST_OK.search(tail) else 'unknown'
        j['tests'][result] = j['tests'].get(result, 0) + 1
    j['ncmds'] += 1
    if len(j['cmds']) < MAX_CMDS:
        j['cmds'].append(dict(cmd=redact.clean(' '.join(cmd.split()), CMD), kind=kind))


def runs_tests(name, argv):
    """A command that runs tests (not one that only names a test file)."""
    args = [a for a in argv[1:] if not a.startswith('-')]
    if name in TEST_PROGRAMS:
        return True
    if name.startswith('python'):
        m = argv[argv.index('-m') + 1] if '-m' in argv[:-1] else ''
        return m in ('pytest', 'unittest', 'tox', 'nox') or bool(args and re.search(r'(?:^|/)(?:test_\w+|\w+_test|tests?)\.py$', args[0]))
    if name in ('go', 'cargo', 'dotnet', 'mvn', 'gradle', './gradlew', 'swift'):
        return args[:1] == ['test']
    if name in ('npm', 'pnpm', 'yarn', 'bun'):
        return args[:1] == ['test'] or args[:2] == ['run', 'test']
    if name in ('make', 'gmake', 'ninja'):
        return bool({'test', 'check'} & set(args))
    return False


def ci(s, ctx, ok):
    current(s, ctx)['ci'] = 'ok' if ok else 'fail'


def blocked(s, ctx, rule, at_stop=False):
    j = current(s, ctx)
    if at_stop:
        j['stop_blocks'].append(rule)
    else:
        j['blocks'][rule] = j['blocks'].get(rule, 0) + 1


def answered(s, ctx, text):
    j = current(s, ctx)
    if text and len(j['answers']) < MAX_ANSWERS:
        j['answers'].append(redact.clean(text, ANSWER))


def compacted(s):
    if s.get('j'):
        s['j']['compact'] = True


def close(s, status, reply=''):
    """The turn's record, appended once. A turn the agent took up by itself with nothing done is left out."""
    j = s.pop('j', None)
    if not j:
        return None
    reply = ' '.join(FENCE.sub(' ', reply or '').split())
    own = not j['auto']  # the turn fields were reset for a user's turn, not for work the agent took up itself
    busy = j['nwrites'] or j['ncmds'] or j['blocks'] or j['memory']
    if j['auto'] and not busy and not reply:
        return None
    rec = dict(v=1, id=f"{(s.get('sid') or '-')[:12]}-{int(j['start'] * 1000000)}", start=iso(j['start']), end=store.now(),
               w=time.time(), status=status, harness=s.get('harness', ''), session=s.get('sid', ''),
               transcript=s.get('transcript', ''), reply=redact.clean(reply, REPLY),
               todo=own and bool(s.get('touched_todo')), proposed=own and bool(s.get('proposed')),
               errors=errors_since(j['seat'], iso(j['start']), j.get('domain', '')))
    rec.update({k: v for k, v in j.items() if k != 'start'})
    append(rec, time.strftime('%Y-%m-%d', time.localtime(j['start'])))
    return rec


def errors_since(seat, since, domain=''):
    items = store.read_json(store.path('governance', 'errors.json'), {}).get('items', [])
    return [x['id'] for x in items if x.get('seat') == seat and x.get('domain', '') == domain
            and x.get('at', '') >= since][:10]


def append(rec, day):
    f = day_file(day)
    if not f.parent.exists():
        f.parent.mkdir(parents=True, exist_ok=True)
        os.chmod(f.parent, 0o700)
    new = not f.exists()
    store.append_line(f, json.dumps(rec, ensure_ascii=False))
    if new:
        os.chmod(f, 0o600)


# ------------------------------------------------------------------ reading

def records(day):
    out = []
    f = day_file(day)
    if f.exists():
        for line in f.read_text(errors='replace').splitlines():
            try:
                out.append(json.loads(line))
            except ValueError:
                continue
    return out


def running():
    """Turns still being gathered, read from the session states (never written from here)."""
    out = []
    d = store.state('sessions')
    for f in d.glob('*.json') if d.exists() else []:
        s = store.read_json(f, {})
        j = s.get('j')
        if j and j.get('seat'):
            rec = dict(j, start=iso(j['start']), end='', w=time.time(), status='open', harness=s.get('harness', ''),
                       session=s.get('sid', ''), transcript=s.get('transcript', ''), reply='', errors=[],
                       id=f"{(s.get('sid') or '-')[:12]}-{int(j['start'] * 1000000)}",
                       day=time.strftime('%Y-%m-%d', time.localtime(j['start'])))
            if not j['auto'] or j['nwrites'] or j['ncmds']:
                out.append(rec)
    return out


def days_back(n, until=None):
    base = until or time.time()
    return [time.strftime('%Y-%m-%d', time.localtime(base - i * 86400)) for i in range(n)]


def _visible(rows, seat, actor):
    from . import seats, transcripts
    reg = seats.registry() if actor is not None else None
    scoped = actor is not None and (seats.lead_domain(*actor, reg=reg) or actor[0].startswith('dir:') and
                                    reg['seats'].get(actor[0], {}).get('leads_domain'))
    out = []
    for row in rows:
        if seat and seat != row.get('seat') or not seats.authorize_actor(
                actor, 'history', (row.get('seat', ''), row.get('domain', ''), row.get('domain_epoch', '')), reg=reg):
            continue
        if scoped and row.get('transcript') and not transcripts.readable_session(
                session.load(row.get('session', '')), actor, reg):
            row = dict(row, transcript='')
        out.append(row)
    return out


def turns(day, seat=None, live=True, *, actor=None):
    rows = records(day)
    if live:
        seen = {r['id'] for r in rows}
        rows += [r for r in running() if r['day'] == day and r['id'] not in seen]
    return sorted(_visible(rows, seat, actor), key=lambda r: r['start'])


def since(ts, seat=None, *, actor=None):
    """Turns written since `ts` (unix), across the days they started on: a turn that ran over the last
    run is read now, not lost between two."""
    rows = []
    n = max(2, int((time.time() - ts) / 86400) + 2)
    for day in days_back(min(n, 31)):
        rows += [r for r in records(day) if r.get('w', 0) >= ts]
    return sorted(_visible(rows, seat, actor), key=lambda r: r['start'])


def recent(seat, n=5, membership=None):
    rows = []
    for day in days_back(4):
        rows = [r for r in records(day) if r.get('seat') == seat and
                (membership is None or (r.get('domain', ''), r.get('domain_epoch', '')) == membership)] + rows
        if len([r for r in rows if r.get('seat') == seat]) >= n:
            break
    return [r for r in rows if r.get('seat') == seat and not r.get('auto')][-n:]


# ------------------------------------------------------------------ the page

def head(text, n):
    text = ' '.join((text or '').split())
    return text if len(text) <= n else text[:n - 1] + '…'


def hm(stamp):
    return stamp[11:16] if stamp else ''


def segments(rows):
    out = []
    for r in rows:
        begin = time.mktime(time.strptime(r['start'], '%Y-%m-%dT%H:%M:%S'))
        last = out[-1][-1] if out else None
        end = last and time.mktime(time.strptime(last.get('end') or last['start'], '%Y-%m-%dT%H:%M:%S'))
        if last and last.get('session') == r.get('session') and begin - end <= GAP:
            out[-1].append(r)
        else:
            out.append([r])
    return out


def actions(rows):
    commits = sum(r.get('commits', 0) for r in rows)
    tests = {}
    for r in rows:
        for k, v in (r.get('tests') or {}).items():
            tests[k] = tests.get(k, 0) + v
    blocks = {}
    for r in rows:
        for k, v in (r.get('blocks') or {}).items():
            blocks[k] = blocks.get(k, 0) + v
    ci = [r['ci'] for r in rows if r.get('ci')]
    memory_ = sorted({m for r in rows for m in r.get('memory') or []})
    out = []
    if commits:
        out.append(t('journal.a-commit', n=commits))
    if any(r.get('pushed') for r in rows):
        out.append(t('journal.a-push'))
    if ci:
        out.append(t('journal.a-ci', r=t('journal.ok') if ci[-1] == 'ok' else t('journal.fail')))
    if tests:
        out.append(t('journal.a-test', ok=tests.get('ok', 0), fail=tests.get('fail', 0), unknown=tests.get('unknown', 0)))
    if memory_:
        out.append(t('journal.a-memory', x=', '.join(memory_[:5])))
    if any(r.get('todo') for r in rows):
        out.append(t('journal.a-todo'))
    if any(r.get('proposed') for r in rows):
        out.append(t('journal.a-propose'))
    if blocks:
        out.append(t('journal.a-blocks', x=', '.join(f'{k}×{v}' if v > 1 else k for k, v in blocks.items())))
    return out


def asked(r):
    return head(r['prompt'], 80) if r.get('prompt') else t('journal.auto')


def attention(rows):
    from . import seats
    out = []
    for r in rows:
        who = seats.label(r.get('seat', ''))
        if 'correction' in (r.get('flags') or []):
            out.append(t('journal.att-correction', seat=who, time=hm(r['start']), text=head(r['prompt'], 60),
                         err=' '.join(r.get('errors') or [])))
        if r.get('status') == 'interrupted' and (r.get('nwrites') or r.get('ncmds')):
            out.append(t('journal.att-open', seat=who, time=hm(r['start']), text=asked(r)))
        if (r.get('tests') or {}).get('fail') and not (r.get('tests') or {}).get('ok'):
            out.append(t('journal.att-test', seat=who, time=hm(r['start']), text=asked(r)))
        if r.get('ci') == 'fail':
            out.append(t('journal.att-ci', seat=who, time=hm(r['start']), text=asked(r)))
        if r.get('pushed') and r.get('needs_ci', True) and not r.get('ci'):
            out.append(t('journal.att-push', seat=who, time=hm(r['start']), text=asked(r)))
    return out


def render(day, seat=None, detail=False, *, actor=None):
    from . import seats
    rows = turns(day, seat, actor=actor)
    if not rows:
        return t('journal.none', day=day)
    by_seat = {}
    for r in rows:
        by_seat.setdefault(r.get('seat', ''), []).append(r)
    files = {(r.get('project'), w) for r in rows for w in r.get('writes') or []}
    lines = [t('journal.title', day=day), '',
             t('journal.totals', seats=len(by_seat), turns=len(rows), running=sum(1 for r in rows if r['status'] == 'open'),
               open=sum(1 for r in rows if r['status'] == 'interrupted'),
               files=len(files), commits=sum(r.get('commits', 0) for r in rows),
               pushes=sum(1 for r in rows if r.get('pushed')), blocks=sum(sum((r.get('blocks') or {}).values()) for r in rows),
               errors=len({e for r in rows for e in r.get('errors') or []}))]
    att = attention(rows)
    if att:
        lines += ['', t('journal.attention')] + [f'- {x}' for x in att[:30]]
    for s_, rs in sorted(by_seat.items(), key=lambda kv: kv[1][0]['start']):
        lines += ['', t('journal.seat', seat=seats.label(s_), harness=rs[-1].get('harness', ''), n=len(rs))]
        for seg in segments(rs):
            first = seg[0]
            lines.append(t('journal.segment', a=hm(first['start']), b=hm(seg[-1].get('end')) or t('journal.now'),
                           n=len(seg), prompt=asked(first)))
            later = [head(r['prompt'], 40) for r in seg[1:] if r.get('prompt')]
            if later and not detail:
                lines.append(t('journal.later', x=' / '.join(later[:4]) + (f' (+{len(later) - 4})' if len(later) > 4 else '')))
            writes = list(dict.fromkeys(w for r in seg for w in r.get('writes') or []))
            more = sum(r.get('nwrites', 0) for r in seg) - len(writes)
            if writes:
                lines.append(t('journal.writes', x=', '.join(writes[:6]) + (f' (+{len(writes) - 6 + max(more, 0)})'
                                                                             if len(writes) > 6 or more > 0 else '')))
            acts = actions(seg)
            if acts:
                lines.append(t('journal.actions', x=' · '.join(acts)))
            answers = [a for r in seg for a in r.get('answers') or []]
            if answers:
                lines.append(t('journal.decisions', x=' / '.join(head(a, 120) for a in answers[:4])))
            if detail:
                for r in seg:
                    lines.append(t('journal.turn', time=hm(r['start']), status=r['status'], flags=''.join(' ' + f for f in r.get('flags') or []),
                                   prompt=head(r.get('prompt') or t('journal.auto'), 160), reply=head(r.get('reply'), 200),
                                   id=r['id']))
            else:
                last = next((r for r in reversed(seg) if r.get('reply')), None)
                if last:
                    lines.append(t('journal.result', x=head(last['reply'], 160)))
    return '\n'.join(lines) + '\n'


def lookback(ts, per_seat=12, *, seat=None, actor=None):
    """The look-back of the daily review: each window's turns since `ts`, corrections, standing instructions
    and approvals first, what came of them beside, where the conversation is."""
    from . import seats
    by_seat = {}
    for r in since(ts, seat, actor=actor):
        if r.get('prompt'):
            by_seat.setdefault(r['seat'], []).append(r)
    rows = []
    for seat, rs in sorted(by_seat.items()):
        rs.sort(key=lambda r: (not r.get('flags'), r['start']))
        files = sorted({r['transcript'] for r in rs if r.get('transcript')})
        rows.append(t('review.lookback-seat', seat=seats.label(seat), n=len(rs), files=', '.join(files[:3]) or '-'))
        for r in rs[:per_seat]:
            done = ' · '.join(actions([r]))
            rows.append(f"  [{','.join(r.get('flags') or []) or '-'}] {head(r['prompt'], 160)}" + (f'  → {done}' if done else ''))
    if rows:
        rows.insert(0, t('review.lookback-cmd', since=iso(ts)))
    return rows


def recap(seat, n=5, membership=None):
    rows = recent(seat, n, membership)
    if not rows:
        return ''
    return t('journal.recap') + ''.join(f"\n- {r['start'][5:16].replace('T', ' ')} {head(r['prompt'], 80)}"
                                        + (f" → {head(r['reply'], 80)}" if r.get('reply') else '') for r in rows)


def week(ts):
    """Each window's week, for the weekly digest."""
    from . import seats
    rows = since(ts)
    by = {}
    for r in rows:
        by.setdefault(r.get('seat', ''), []).append(r)
    return [t('journal.week-seat', seat=seats.label(s_), turns=len(rs), days=len({r['start'][:10] for r in rs}),
              files=len({w for r in rs for w in r.get('writes') or []}), commits=sum(r.get('commits', 0) for r in rs),
              open=sum(1 for r in rs if r['status'] == 'interrupted'), blocks=sum(sum((r.get('blocks') or {}).values()) for r in rs))
            for s_, rs in sorted(by.items(), key=lambda kv: -len(kv[1]))]


# ------------------------------------------------------------------ the daily run

def write_pages():
    """Pages for the days before today that have records but no page (yesterday, or days the run missed)."""
    written = []
    d = store.state('journal')
    today = store.today()
    for f in sorted(d.glob('*.jsonl')) if d.exists() else []:
        day = f.stem
        if day < today and (not page_file(day).exists() or page_file(day).stat().st_mtime < f.stat().st_mtime):
            store.write_text(page_file(day), render(day))
            os.chmod(page_file(day), 0o600)
            written.append(page_file(day))
    return written


def prune():
    keep = config.budget('journal_days') or 30
    pages = config.budget('journal_page_days') or 180
    d = store.state('journal')
    for f in d.glob('*') if d.exists() else []:
        age = (time.time() - time.mktime(time.strptime(f.stem[:10], '%Y-%m-%d'))) / 86400 if re.match(r'\d{4}-\d\d-\d\d', f.stem) else 0
        if (f.suffix == '.jsonl' and age > keep and page_file(f.stem).exists()) or (f.suffix == '.md' and age > pages):
            f.unlink()


def reporter():
    """The seat that reads the journal for the user (tag `journal`), if one is registered."""
    from . import seats
    return seats.reviewer()
