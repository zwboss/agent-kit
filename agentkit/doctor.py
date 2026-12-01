"""`agent-kit doctor`: is everything installed and alive (with how long each hook event takes), how each rule
takes effect on each harness, and how much of each size budget is used."""
import difflib
import os
import platform
import sys
import time

from . import config, govern, memory, norms, onboarding, rules, seats, store, todo, transcripts
from .i18n import scope_policy_lines, t


def missing_claude_work_hooks():
    from . import install

    return [f'{event}/{tool}' for event, tool in install.missing_claude_hook_matchers(install.claude_settings())]


def structural_issues(reg, actor=None):
    issues = list(getattr(reg, 'import_issues', ()))
    entries = reg['seats']
    conflicts = []
    for seat, child in entries.items():
        if child.get('parent_domain') and seats.authorize_actor(actor, 'todo_read', seat, reg=reg):
            lead = seats.lead_of(child['parent_domain'], reg)
            conflicts.extend(f'{seat} {p}' for p in seats._scope_conflicts(child, entries[lead]))
    if conflicts:
        issues.append(f'{seats.REGISTRY}: domain scope exceeds the lead ceiling: ' + ', '.join(conflicts))
    if not seats.authorize_actor(actor, 'hierarchy', reg=reg):
        return issues
    journals = sorted(s for s, v in reg['seats'].items() if 'journal' in v.get('tags', []))
    if len(journals) > 1:
        issues.append(t('doctor.duplicate-journal', seats=', '.join(journals)))
    active = set(rules.active_domains(reg))
    for item in govern.open_items():
        handler = item.get('handler')
        if handler and handler not in {'governance', 'review', *active}:
            issues.append(t('doctor.dangling-handler', id=item['id'], handler=handler))
    return issues


def lines(cwd=None, registry=None, issues=None, *, actor=None):
    registry = seats.registry(cache_import=False) if registry is None else registry
    issues = structural_issues(registry, actor) if issues is None else issues
    visible_domains = rules.visible_domains(actor, registry)
    domain_mode = seats.has_domains(registry)
    out = []
    ok = sys.version_info >= (3, 9)
    out.append(('OK' if ok else '!!') + f' python {platform.python_version()}')
    h = store.home()
    out.append(('OK' if (h / '.git').exists() else '!!') + f' {t("doctor.data")} {h}')
    cfg = config.config()
    hs = cfg.get('harnesses') or []
    beat = store.read_json(store.state('heartbeat.json'), {})
    for name in ('claude', 'codex', 'antigravity'):
        if name not in hs:
            out.append(f'-- {name}: {t("doctor.not-installed")}')
            continue
        events = {k: (v if isinstance(v, dict) else {'at': v, 'ms': None}) for k, v in beat.get(name, {}).items()}
        last = max((v['at'] for v in events.values()), default='')
        rendered = norms.rendered(name)
        out.append(('OK' if last else '..') + f' {name}: ' + (t('doctor.last-hook', at=last) if last else t('doctor.no-hook-yet-codex' if name == 'codex' else 'doctor.no-hook-yet', name=name))
                   + '; ' + (t('doctor.norms-rendered') if rendered else t('doctor.norms-injected')))
        timing = ', '.join(f"{k}={v['ms']}ms" for k, v in sorted(events.items()) if v.get('ms') is not None)
        if timing:
            out.append(f'   {t("doctor.timing")}: {timing}')
        if name == 'claude' and (missing := missing_claude_work_hooks()):
            out.append('!! ' + t('doctor.claude-work-hooks', hooks=', '.join(missing)))
    daily = store.read_json(store.state('daily.json'), {})
    out.append(('OK' if daily.get('checked') else '..') + ' ' + t('doctor.daily', at=cfg.get('daily', 'none'), last=daily.get('checked', '-')))
    errs = store.state('hook-errors.log')
    if errs.exists() and errs.stat().st_size:
        out.append('!! ' + t('doctor.hook-errors', f=errs))
    out += ['!! ' + issue for issue in issues] if issues else ['OK ' + t('doctor.registry')]
    out.append('')
    out.append(t('doctor.rules'))
    out.extend('!! ' + warning for warning in config.policy_warnings())
    catalog = rules.all_rules(domains=visible_domains, executable=False)
    overrides = config.policy_override_ids()
    if overrides:
        known = {r.id for r in catalog} | set(rules.script_ids())
        hidden_domains = set(rules.active_domains(registry)) - set(visible_domains)
        for rule_id in sorted(overrides - known):
            if rule_id.partition(':')[0] in hidden_domains:
                continue
            closest = difflib.get_close_matches(rule_id, sorted(known), n=1, cutoff=0)
            out.append('.. ' + t('doctor.unknown-override', id=rule_id, suggestion=closest[0] if closest else '—'))
    for r in catalog:
        cover = ', '.join(f'{n}={rules.coverage(r, n)}' for n in hs) or rules.coverage(r, 'claude')
        out.append(f'  {r.id:24} {r.action:7} {r.source:16} {cover}')
    fails = rules.self_test(catalog, registry=registry)
    out.append(('OK ' if not fails else '!! ') + t('doctor.selftest', n=len(fails)))
    for r, e, ex in fails[:10]:
        out.append(f'   - {r} want={e} {ex}')
    gn = norms.global_file()
    out.append('')
    out.append(t('doctor.budgets'))
    cap = config.budget('global_norms')
    out.append(f'  norms.md: {len(gn.read_text()) if gn.exists() else 0}/{cap}')
    root = seats.project_root(cwd or os.getcwd())
    for f in norms.project_files(root):
        out.append(f'  {f}: {len(f.read_text())}/' + (t('doctor.norms-fixed') if norms.fixed(f) else str(config.budget('project_norms'))))
    for d in memory.all_stores():
        if not memory.is_global(d) and not seats.authorize_actor(actor, 'todo_read', memory.seat_of_home(d.parent), reg=registry):
            continue
        plain = [p for p in memory.notes(d) if not memory.triggered(memory.parse(p)[0])]
        out.append(f'  {d}: {len(plain)}/{config.budget("memory_notes")} {t("doctor.notes")}')
    for domain in onboarding.domain_summary(registry):
        domain_id = domain['id']
        if domain_id not in visible_domains:
            continue
        out.append(t('setup.domain', **domain))
        path = memory.domain_norms_file(domain_id)
        size = len(path.read_text(errors='replace')) if path.is_file() and not path.is_symlink() and memory.domain_of(path) == domain_id else 0
        d = memory.domain_dir(domain_id)
        plain = sum(not memory.triggered(memory.parse(p)[0]) for p in memory.notes(d))
        out.append(f'  domain_norms: {size}/{config.budget("domain_norms") or 1000}')
        out.append(f'  memory_notes: {plain}/{config.budget("memory_notes")}')
        n = sum(r.domain == domain_id for r in catalog)
        failed = sum(rule_id.partition(':')[0] == domain_id for rule_id, _, _ in fails)
        out.append(('!! ' if failed else 'OK ') + t('doctor.domain-selftest', n=n, failed=failed))
    for f in todo.all_files():
        if not seats.authorize_actor(actor, 'todo_read', todo.seat_of_file(f), reg=registry):
            continue
        out.append(f'  {f}: {len(todo.parse(f))}/{config.budget("todo_items")}')
    cov = norms.coverage(root, catalog)
    if cov:
        from collections import Counter
        c = Counter(r['force'] for r in cov)
        out.append(t('doctor.norm-force', counts=', '.join(f'{k}={v}' for k, v in sorted(c.items()))))
    gov = seats.governance_of(registry)
    tier = 2 if seats.strict() else int(bool(gov))
    path_policies = list(scope_policy_lines(tier))
    if path_policies:
        out.extend(['', *path_policies])
    reg = registry['seats']
    if reg:
        heard = {}
        d = store.state('sessions')
        for f in d.glob('*.json') if d.exists() else []:
            st = store.read_json(f, {})
            if st.get('seat') and st.get('harness') == 'claude':
                heard[st['seat']] = max(heard.get(st['seat'], 0), st.get('touched', 0))
        since = cfg.get('installed', '')
        out.append('')
        out.append(t('doctor.seats'))
        for seat in sorted(reg):
            if domain_mode and not seats.authorize_actor(actor, 'todo_read', seat, reg=registry):
                continue
            at = heard.get(seat, 0)
            stamp = time.strftime('%Y-%m-%dT%H:%M:%S', time.localtime(at)) if at else ''
            ok = bool(at) and stamp >= since
            entry = reg.get(seat, {})
            scope = entry.get('scope', [])
            read_scope = entry.get('read_scope', [])
            out.append(f"  {'OK' if ok else '..'} {seats.label(seat, reg):28} {stamp or '-':19} "
                       + (t('doctor.scope', dirs=', '.join(scope)) if scope else t('doctor.no-scope'))
                       + (t('doctor.read-scope', dirs=', '.join(read_scope)) if read_scope else ''))
    out.append('')
    out.append(t('doctor.sessions'))
    for s in recent_sessions(actor=actor, reg=registry):
        base = time.strftime('%m-%d %H:%M', time.localtime(s['base_at'])) if s.get('base_at') else '-'
        late = s.get('compacted_at', 0) > s.get('base_at', 0)
        mark = '--' if s.get('ephemeral') else '!!' if late or not s.get('base_at') else 'OK'
        out.append(f"  {mark} {s.get('harness', '?'):11} "
                   f"{seats.label(s['seat'], reg) if s.get('seat') else ('ephemeral' if s.get('ephemeral') else '-'):28} "
                   + t('doctor.session-row', base=base, turns=s.get('turns_since_base', 0)))
    items = [item for item in govern.open_items() if govern.allowed(actor, item, reg=registry)]
    out.append('')
    out.append(t('doctor.inbox', n=len(items), b=sum(1 for x in items if x.get('blocking'))))
    out.append(t('doctor.tier', tier=tier, gov=seats.label(gov, reg) if gov else '-'))
    return out


def recent_sessions(n=10, *, actor=None, reg=None):
    d = store.state('sessions')
    rows = [store.read_json(f, {}) for f in d.glob('*.json')] if d.exists() else []
    if actor is not None:
        rows = [s for s in rows if transcripts.readable_session(s, actor, reg)]
    return sorted(rows, key=lambda s: -s.get('touched', 0))[:n]


def main(cwd=None, *, actor=None):
    try:
        registry = seats.registry(cache_import=False)
    except seats.RegistryError as exc:
        print(f'!! {exc}\n{seats.recovery_message(exc)}')
        return 1
    if actor is not None:
        from . import session
        seat, sid = actor
        if seat and sid:
            state = session.load(sid, reg=registry)
            if state.get('sid') == sid and not state.get('ephemeral'):
                seat = state.get('seat', '')
        actor = seats.canonical_seat(seat, registry), sid
    issues = structural_issues(registry, actor)
    print('\n'.join(lines(cwd, registry, issues, actor=actor)))
    return int(bool(issues))

