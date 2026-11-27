"""The daily run (scheduled by the installer): check to-dos, go through memory, self-test every rule,
and once a week write the digest for the user. Results wait in state/daily.json; sessions see what concerns
them on their next message, the governance seat gets inbox items."""
import subprocess
import time

from . import govern, memory, rules, session, store, todo
from .i18n import t


def memory_findings():
    lines = []
    for d in memory.all_stores():
        memory.index(d)
        errors, warnings = memory.lint(d)
        lines += [f'{d.parent.name}: {x}' for x in errors]
        lines += [f'{d.parent.name}: ' + t('memory.expired', f=p.name, date=date) for p, date in memory.expired(d)]
        for p, cmd in memory.verify_commands(d):
            if not todo.approved(cmd):
                continue
            try:
                r = subprocess.run(cmd, shell=True, capture_output=True, text=True, timeout=60)
                if r.returncode != 0:
                    lines.append(f'{d.parent.name}: ' + t('memory.verify-failed', f=p.name, out=(r.stdout + r.stderr).strip()[-150:]))
            except subprocess.TimeoutExpired:
                lines.append(f'{d.parent.name}: ' + t('memory.verify-failed', f=p.name, out='timeout'))
    return lines


def run(weekly_day=0):
    store.ensure_repo()
    from . import config
    rows = todo.check_all() if config.feature('todo') else []
    unapproved = [x for x in rows if x['state'] == 'unapproved']
    if unapproved:
        govern.add('unapproved', t('daily.unapproved') + ''.join(f"\n- {x['title']}: {x['output']}" for x in unapproved),
                   dedupe='unapproved')
    findings = memory_findings() if config.feature('memory') else []
    if config.feature('memory'):
        govern.add('memory-daily', t('daily.memory') + (''.join(f'\n- {x}' for x in findings[:20]) if findings else '\n' + t('daily.memory-clean')),
                   dedupe='memory-daily')
    fails = rules.self_test()
    if fails:
        govern.add('selfcheck', t('daily.selfcheck') + ''.join(f'\n- {r} (want {e}): {ex}' for r, e, ex in fails[:20]),
                   dedupe='selfcheck')
    last = store.read_json(store.state('daily.json'), {})
    if time.localtime().tm_wday == weekly_day or time.time() - last.get('digest_unix', 0) > 8 * 86400:
        govern.digest()
        digest_unix = time.time()
    else:
        digest_unix = last.get('digest_unix', 0)
    govern.rotate_blocks()
    govern.prune_errors()
    govern.prune_inbox()
    session.prune()
    store.write_json(store.state('daily.json'), {'checked': store.now(), 'todo': rows, 'selftest': fails,
                                                 'memory': findings, 'digest_unix': digest_unix})
    store.commit('daily')
    changed = [x for x in rows if x['state'] != 'open']
    return t('daily.summary', todo=len(changed), memory=len(findings), fails=len(fails))
