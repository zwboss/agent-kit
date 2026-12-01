"""Post-install checklist. Store only the user's choice and its timestamp."""
import json
import shlex

from . import config, store
from .i18n import t

HARNESSES = ('claude', 'codex', 'antigravity')


def status():
    data = store.read_json(store.state('onboarding.json'))
    value = data.get('status') if isinstance(data, dict) else None
    return value if value in ('pending', 'done', 'skipped') else None


def set_status(value, if_missing=False):
    path = store.state('onboarding.json')
    with store.locked(path):
        current = status()
        if current == value or (if_missing and current is not None):
            return
        store.write_json(path, {'status': value, 'updated': store.now()})


def initialize(governed):
    if governed:
        set_status('done')
    else:
        set_status('pending', if_missing=True)


MAX_DEPTH = 3


def domain_summary(reg):
    from . import seats
    entries = reg['seats']
    domains = []
    for seat, entry in sorted(entries.items()):
        domain = entry.get('leads_domain')
        if domain:
            domains.append({'id': domain, 'lead': seats.label(seat, entries),
                            'seats': sum(v.get('parent_domain') == domain for v in entries.values())})
    return domains


def progress():
    from . import seats
    configured = config.config().get('harnesses') or []
    harnesses = [name for name in HARNESSES if name in configured]
    beat = store.read_json(store.state('heartbeat.json'))
    registry = seats.registry(cache_import=False)
    gov = seats.governance_of(registry)
    tier = 2 if seats.strict() else int(bool(gov))
    reg = registry['seats']
    domains = domain_summary(registry)
    depth = 3 if any(domain['seats'] for domain in domains) else 2 if gov or domains else 1
    report = {'status': status() or ('done' if gov else None),
              'installed': {'data_dir': str(store.home()), 'present': store.path('.git').exists(),
                            'harnesses': harnesses},
              'hooks': {name: any(v.get('at') if isinstance(v, dict) else v for v in beat.get(name, {}).values())
                        for name in harnesses},
              'tier': tier, 'governance': seats.label(gov, reg) if gov else None,
              'max_depth': MAX_DEPTH, 'depth': depth, 'domains': domains}
    if tier >= 1:
        reporter = seats.reviewer(registry)
        journals = [reporter] if reporter else []
        report['journal'] = [seats.label(seat, reg) for seat in journals]
        report['seats'] = sum(seat != gov and seat not in journals for seat in reg)
    return report


def lines(report):
    installed = report['installed']
    tier = report['tier']
    gov = report['governance']
    out = [t(f"setup.status-{report['status'] or 'new'}")]
    out.append(t('setup.data' if installed['present'] else 'setup.no-data', path=installed['data_dir']))
    if installed['harnesses']:
        out.append(t('setup.installed', names=', '.join(installed['harnesses'])))
    elif installed['present']:
        out.append(t('setup.no-harness'))
    for name, heard in report['hooks'].items():
        out.append(t('setup.heard' if heard else 'setup.no-hook-codex' if name == 'codex' else 'setup.no-hook',
                     name=name))
    out.append(t(f'setup.tier-{tier}'))
    out.append(t('setup.depth', depth=report['depth'], maximum=report['max_depth']))
    if gov:
        out.append(t('setup.governance', name=gov))
    else:
        if tier == 0:
            out.append(t('setup.single'))
            out.extend(t(f'setup.level-{depth}') for depth in range(1, MAX_DEPTH + 1))
        out.append(t('setup.choose-governance'))
    if tier >= 1:
        if report['journal']:
            out.append(t('setup.journal', names=', '.join(report['journal'])))
        else:
            out.extend([t('setup.no-journal'), t('setup.journal-name'), t('setup.journal-defer')])
        out.append(t('setup.seats', n=report['seats']))
        if gov and not report['domains']:
            out.append(t('setup.optional-domains'))
    out.extend(t('setup.domain', **domain) for domain in report['domains'])
    return out


def level_plan(target):
    from . import seats
    reg = seats.registry(cache_import=False)
    entries = reg['seats']
    gov = seats.governance_of(reg)
    leads = {entry['leads_domain']: seat for seat, entry in entries.items() if entry.get('leads_domain')}
    domains = [dict(domain, seat_id=leads[domain['id']]) for domain in domain_summary(reg)]
    direct = [{'id': seat, 'name': seats.label(seat, entries)} for seat in sorted(seats.direct_work_seats(reg))]
    review = next((seat for seat, entry in sorted(entries.items())
                   if seat != gov and 'journal' in entry.get('tags', [])), '')
    current = 3 if domains else 2 if gov else 1
    blockers = seats.tier0_blockers() if target == 1 else []
    steps = []

    def step(key, *commands, **values):
        steps.append({'message': t(f'setup.{key}', **values), 'commands': list(commands)})

    if current == target and not blockers:
        step('already-level', level=target)
    elif target == 1:
        if blockers:
            step('clear-blocked', keys=', '.join(blockers))
        step('clear-plan-domains' if domains else 'clear-plan', 'agent-kit seat governance --clear --quote "..."')
        step('keep-data')
    elif target == 2 and domains:
        step('flatten-plan', 'agent-kit seat flatten')
        for domain in domains:
            step('demote-plan', 'agent-kit seat demote ' + shlex.quote(domain['seat_id']), lead=domain['lead'])
        step('keep-data')
    else:
        if not gov:
            step('appoint-governance', 'agent-kit seat governance --quote "..."')
            if review:
                step('journal', names=seats.label(review, entries))
            else:
                step('appoint-journal', 'agent-kit seat new "<journal-seat>" --tags journal')
        if target == 3:
            if direct:
                step('adopt-plan',
                     'agent-kit seat new "<lead>" --lead --adopt "<work-seat-id>"',
                     'agent-kit seat admit "<lead-id>" --lead --adopt "<work-seat-id>"')
            if not direct or not gov:
                step('new-lead-plan', 'agent-kit seat new "<lead>" --lead',
                     'agent-kit seat admit "<lead-id>" --lead',
                     'agent-kit seat new "<work-seat>" --parent "<lead-id>"')
        elif not direct or not gov:
            step('new-work-plan', 'agent-kit seat new "<work-seat>"')
    return {'level': current, 'target_level': target, 'depth': 3 if any(d['seats'] for d in domains) else 2 if gov else 1,
            'tier': 2 if seats.strict() else int(bool(gov)), 'governance': seats.label(gov, entries) if gov else None,
            'governance_id': gov or None, 'domains': domains, 'direct_work_seats': direct,
            'blockers': blockers, 'steps': steps}


def level_lines(plan):
    out = [t('setup.switch-levels', current=plan['level'], target=plan['target_level']),
           t(f"setup.tier-{plan['tier']}"),
           t('setup.governance', name=plan['governance']) if plan['governance'] else t('setup.no-governance')]
    if plan['depth'] != plan['level']:
        out.append(t('setup.actual-depth', depth=plan['depth']))
    out.extend(t('setup.domain', **domain) for domain in plan['domains'])
    direct = ', '.join(seat['id'] for seat in plan['direct_work_seats'])
    out.append(t('setup.direct-work', seats=direct) if direct else t('setup.no-direct-work'))
    for i, step in enumerate(plan['steps'], 1):
        out.append(f"{i}. {step['message']}")
        out.extend(f'   {command}' for command in step['commands'])
    return out


def main(action, as_json, level=None):
    if level is not None:
        plan = level_plan(level)
        print(json.dumps(plan, ensure_ascii=False, indent=1) if as_json else '\n'.join(level_lines(plan)))
        return 0
    if action:
        set_status(action)
        if not as_json:
            print(t(f'setup.status-{action}'))
            return 0
    report = progress()
    print(json.dumps(report, ensure_ascii=False, indent=1) if as_json else '\n'.join(lines(report)))
    return 0
