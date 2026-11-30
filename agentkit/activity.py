"""What happened in the background for each seat: messages it was given, changes others made to its memory
or to-dos, global memory and norm changes. Nothing here is shown
in the conversation; `agent-kit activity` lists it, `agent-kit watch` follows it in a terminal of its own,
and with config "show_background" a turn that had background activity ends with a one-line summary.

Kept in state/activity.jsonl (not in git), two weeks.
"""
import json
import time

from . import store

FILE = ('activity.jsonl',)


def log(seat, kind, text, *, membership=None):
    from . import seats
    domain, epoch = membership if membership is not None else seats.membership(seat or '')
    try:
        store.append_line(store.state(*FILE), json.dumps({'t': store.now(), 'unix': time.time(), 'seat': seat or '',
                                                           'domain': domain, 'domain_epoch': epoch,
                                                           'kind': kind, 'text': str(text)[:400]}, ensure_ascii=False))
    except OSError:
        pass


def visible(r, actor, reg):
    from . import seats
    return seats.authorize_actor(actor, 'history', (r.get('seat', ''), r.get('domain', ''),
                                                    r.get('domain_epoch', '')), reg=reg)


def rows(seat=None, since=0.0):
    out = []
    f = store.state(*FILE)
    if not f.exists():
        return out
    for line in f.read_text(errors='replace').splitlines():
        try:
            r = json.loads(line)
        except ValueError:
            continue
        if r.get('unix', 0) >= since and (seat is None or r.get('seat') in (seat, '')):
            out.append(r)
    return out


def summary(seat, since):
    from .i18n import t
    rs = [r for r in rows(seat, since) if r.get('seat') == seat]
    if not rs:
        return ''
    counts = {}
    for r in rs:
        counts[r['kind']] = counts.get(r['kind'], 0) + 1
    return t('activity.summary', parts=', '.join(f'{t("activity.kind-" + k)} {n}' for k, n in sorted(counts.items())))


def prune(days=14):
    f = store.state(*FILE)
    if not f.exists():
        return
    cutoff = time.time() - days * 86400
    with store.locked(f):
        keep = []
        for line in f.read_text(errors='replace').splitlines():
            try:
                if json.loads(line).get('unix', 0) >= cutoff:
                    keep.append(line)
            except ValueError:
                continue
        store.write_text(f, '\n'.join(keep) + ('\n' if keep else ''))


def fmt(r):
    from . import seats
    who = seats.label(r['seat']) if r.get('seat') else '*'
    return f"{r['t'][5:16]} {who:>16} {r['kind']:13} {r['text']}"


def watch(seat=None, interval=1.0, *, actor=None):
    """Follow the activity file like `tail -f` (Ctrl-C to stop)."""
    f = store.state(*FILE)
    pos = f.stat().st_size if f.exists() else 0
    ino = f.stat().st_ino if f.exists() else None
    try:
        while True:
            now = f.stat() if f.exists() else None
            if now and (now.st_ino != ino or now.st_size < pos):
                pos, ino = 0, now.st_ino  # replaced by the daily trim: read the new file from its start
            if f.exists() and f.stat().st_size > pos:
                with open(f, errors='replace') as fh:
                    fh.seek(pos)
                    chunk = fh.read()
                    pos = fh.tell()
                from . import seats
                viewer = actor() if actor else None
                reg = seats.registry() if viewer else None
                for line in chunk.splitlines():
                    try:
                        r = json.loads(line)
                    except ValueError:
                        continue
                    if (seat is None or r.get('seat') in (seat, '')) and visible(r, viewer, reg):
                        print(fmt(r), flush=True)
            time.sleep(interval)
    except KeyboardInterrupt:
        return 0
