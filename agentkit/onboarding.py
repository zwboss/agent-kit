"""Post-install checklist. Store only the user's choice and its timestamp."""
import json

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
    registry = seats.registry()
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


def main(action, as_json):
    if action:
        set_status(action)
        if not as_json:
            print(t(f'setup.status-{action}'))
            return 0
    report = progress()
    print(json.dumps(report, ensure_ascii=False, indent=1) if as_json else '\n'.join(lines(report)))
    return 0
