"""`agent-kit init`: set up the data directory, install the three plugin shells, render the norms, schedule
the daily run, and (only with the user's yes) take over existing norms and memory after a snapshot.

What the user decides at init (everything else has a default and is changed later through governance):
  1. consolidate  — take over the existing norms and memory (snapshot first, undo any time)? Asked only
                    when something exists.
  2. daily        — the time of the daily check (installs a scheduled job), or no schedule.
  3. must_ask     — what the agent must ask before doing (defaults: irreversible deletion, publishing,
                    money or trading accounts, production systems).
Harnesses found on the machine are all installed; the language follows the system locale.
"""
import os
import platform
import re
import shutil
import subprocess
from pathlib import Path

from . import config, memory, norms, store
from .i18n import t

LAUNCHD_LABEL = 'dev.agent-kit.daily'


def detect():
    found = {}
    found['claude'] = bool(shutil.which('claude')) or (Path.home() / '.claude').exists()
    found['codex'] = bool(shutil.which('codex')) or Path(os.environ.get('CODEX_HOME') or Path.home() / '.codex').exists()
    found['antigravity'] = bool(shutil.which('agy')) or (Path.home() / '.gemini').exists()
    return [k for k, v in found.items() if v]


def existing():
    """Norms and memory the user already has, outside agent-kit."""
    out = {'norms': [], 'memory': []}
    for name, f in norms.native_targets().items():
        try:
            text = norms.BLOCK.sub('', f.read_text()).strip() if f.exists() else ''
        except OSError:
            text = ''
        if text:
            out['norms'].append(str(f))
    for d in claude_memory_dirs():
        if any(d.glob('*.md')):
            out['memory'].append(str(d))
    return out


def claude_memory_dirs():
    dirs = []
    settings = store.read_json(Path.home() / '.claude' / 'settings.json', {})
    auto = settings.get('autoMemoryDirectory')
    if auto:
        dirs.append(config.expand(auto))
    proj = Path.home() / '.claude' / 'projects'
    if proj.exists():
        dirs += sorted(p / 'memory' for p in proj.iterdir() if (p / 'memory').is_dir())
    seen, out = set(), []
    for d in dirs:
        r = d.resolve() if d.exists() else d
        if r not in seen and d.exists():
            seen.add(r)
            out.append(d)
    return out


def plan():
    ex = existing()
    qs = []
    if ex['norms'] or ex['memory']:
        qs.append({'id': 'consolidate', 'question': t('init.q-consolidate', norms=len(ex['norms']), memory=len(ex['memory'])),
                   'options': [{'value': 'yes', 'label': t('init.yes-recommended'), 'description': t('init.consolidate-yes')},
                               {'value': 'no', 'label': t('init.no'), 'description': t('init.consolidate-no')}]})
    qs.append({'id': 'daily', 'question': t('init.q-daily'),
               'options': [{'value': '09:00', 'label': t('init.daily-default'), 'description': t('init.daily-desc')},
                           {'value': 'none', 'label': t('init.daily-none'), 'description': t('init.daily-none-desc')}]})
    defaults = config.policy().get('must_ask', [])
    qs.append({'id': 'must_ask', 'question': t('init.q-must-ask'), 'multi': True,
               'options': [{'value': x, 'label': x} for x in defaults]})
    return {'harnesses': detect(), 'data_dir': str(store.home()), 'repo': str(store.REPO), 'existing': ex, 'questions': qs,
            'language': config.language()}


def run(cmd, dry):
    if dry:
        return 0, ' '.join(cmd)
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
        return p.returncode, (p.stdout + p.stderr).strip()[-400:]
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 1, str(exc)


def install_shells(harnesses, dry=False):
    repo = str(store.REPO)
    report = []
    if 'claude' in harnesses:
        if shutil.which('claude'):
            run(['claude', 'plugin', 'marketplace', 'add', repo], dry)
            code, out = run(['claude', 'plugin', 'install', 'agent-kit@agent-kit'], dry)
            report.append(('claude', code == 0, out))
        else:
            report.append(('claude', False, t('init.manual-claude', repo=repo)))
    if 'codex' in harnesses:
        if shutil.which('codex'):
            run(['codex', 'plugin', 'marketplace', 'add', repo], dry)
            code, out = run(['codex', 'plugin', 'add', 'agent-kit@agent-kit'], dry)
            report.append(('codex', code == 0, (out + '\n' + t('init.codex-trust')).strip()))
        else:
            report.append(('codex', False, t('init.manual-codex', repo=repo)))
    if 'antigravity' in harnesses:
        target = Path.home() / '.gemini' / 'config' / 'plugins' / 'agent-kit'
        if not dry:
            target.parent.mkdir(parents=True, exist_ok=True)
            if target.is_symlink() or target.exists():
                if target.is_symlink():
                    target.unlink()
            if not target.exists():
                target.symlink_to(repo)
        report.append(('antigravity', True, t('init.agy-linked', target=target)))
    return report


def link_cli(dry=False):
    target = Path.home() / '.local' / 'bin' / 'agent-kit'
    src = store.REPO / 'bin' / 'agent-kit'
    if not dry:
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.is_symlink() or target.exists():
            target.unlink()
        target.symlink_to(src)
    on_path = str(target.parent) in os.environ.get('PATH', '').split(':')
    return str(target), on_path


def schedule(hhmm, dry=False):
    """Install the daily job. Returns a description of what was installed."""
    exe = str(store.REPO / 'bin' / 'agent-kit')
    if hhmm in (None, '', 'none'):
        unschedule(dry)
        config.set_config(daily_via='')
        return t('init.no-schedule')
    h, m = (int(x) for x in hhmm.split(':'))
    if platform.system() == 'Darwin':
        plist = Path.home() / 'Library' / 'LaunchAgents' / f'{LAUNCHD_LABEL}.plist'
        body = f'''<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
 <key>Label</key><string>{LAUNCHD_LABEL}</string>
 <key>ProgramArguments</key><array><string>{exe}</string><string>daily</string></array>
 <key>StartCalendarInterval</key><dict><key>Hour</key><integer>{h}</integer><key>Minute</key><integer>{m}</integer></dict>
 <key>EnvironmentVariables</key><dict><key>AGENT_KIT_HOME</key><string>{store.home()}</string>
  <key>PATH</key><string>/usr/local/bin:/opt/homebrew/bin:/usr/bin:/bin:{Path.home()}/.local/bin</string></dict>
 <key>StandardOutPath</key><string>{store.state('daily.log')}</string>
 <key>StandardErrorPath</key><string>{store.state('daily.log')}</string>
</dict></plist>
'''
        if not dry:
            store.write_text(plist, body)
            uid = os.getuid()
            subprocess.run(['launchctl', 'bootout', f'gui/{uid}', str(plist)], capture_output=True)
            subprocess.run(['launchctl', 'bootstrap', f'gui/{uid}', str(plist)], capture_output=True)
            config.set_config(daily_via='launchd')
        return t('init.scheduled', how=f'launchd {plist}', at=hhmm)
    if shutil.which('systemctl') and subprocess.run(['systemctl', '--user', 'is-system-running'], capture_output=True).returncode in (0, 1):
        d = Path.home() / '.config' / 'systemd' / 'user'
        if not dry:
            store.write_text(d / 'agent-kit-daily.service', f'[Unit]\nDescription=agent-kit daily\n\n[Service]\nType=oneshot\n'
                                                            f'Environment=AGENT_KIT_HOME={store.home()}\nExecStart={exe} daily\n')
            store.write_text(d / 'agent-kit-daily.timer', f'[Unit]\nDescription=agent-kit daily\n\n[Timer]\nOnCalendar=*-*-* {h:02d}:{m:02d}:00\n'
                                                          'Persistent=true\n\n[Install]\nWantedBy=timers.target\n')
            subprocess.run(['systemctl', '--user', 'daemon-reload'], capture_output=True)
            subprocess.run(['systemctl', '--user', 'enable', '--now', 'agent-kit-daily.timer'], capture_output=True)
            config.set_config(daily_via='systemd')
        return t('init.scheduled', how='systemd --user agent-kit-daily.timer', at=hhmm)
    line = f'{m} {h} * * * AGENT_KIT_HOME={store.home()} {exe} daily  # agent-kit'
    if not dry:
        cur = subprocess.run(['crontab', '-l'], capture_output=True, text=True).stdout
        new = '\n'.join(x for x in cur.splitlines() if '# agent-kit' not in x) + '\n' + line + '\n'
        subprocess.run(['crontab', '-'], input=new.lstrip('\n'), text=True)
        config.set_config(daily_via='cron')
    return t('init.scheduled', how='crontab', at=hhmm)


def unschedule(dry=False):
    """Remove the daily job this installer put in place (and nothing else)."""
    via = config.config().get('daily_via') or ''
    if dry or not via:
        return
    if via == 'launchd':
        plist = Path.home() / 'Library' / 'LaunchAgents' / f'{LAUNCHD_LABEL}.plist'
        if plist.exists():
            subprocess.run(['launchctl', 'bootout', f'gui/{os.getuid()}', str(plist)], capture_output=True)
            plist.unlink()
    elif via == 'systemd':
        d = Path.home() / '.config' / 'systemd' / 'user'
        subprocess.run(['systemctl', '--user', 'disable', '--now', 'agent-kit-daily.timer'], capture_output=True)
        for n in ('agent-kit-daily.timer', 'agent-kit-daily.service'):
            if (d / n).exists():
                (d / n).unlink()
    elif via == 'cron' and shutil.which('crontab'):
        cur = subprocess.run(['crontab', '-l'], capture_output=True, text=True).stdout
        if '# agent-kit' in cur:
            subprocess.run(['crontab', '-'], input='\n'.join(x for x in cur.splitlines() if '# agent-kit' not in x) + '\n', text=True)
    config.set_config(daily_via='')


def starter_norms(must_ask):
    lines = [t('norms.starter-title'), '', t('norms.starter-note'), '', t('norms.ask-first')]
    lines += [f'- {x}' for x in must_ask]
    return '\n'.join(lines) + '\n'


def transcript_cwd(project_dir):
    """The working directory recorded in one of a Claude project's transcripts."""
    for f in sorted(Path(project_dir).glob('*.jsonl'))[:3]:
        try:
            with open(f) as fh:
                for line in fh:
                    m = re.search(r'"cwd"\s*:\s*"([^"]+)"', line)
                    if m:
                        return m.group(1)
        except OSError:
            continue
    return ''


TYPE_MAP = {'user': 'user', 'project': 'fact', 'fact': 'fact', 'reference': 'reference', 'feedback': 'decision',
            'decision': 'decision', 'rule': 'decision'}


def consolidate(dry=False):
    """Snapshot, then take over: native norms text into norms.md, Claude memory notes into the stores.
    Notes that were guidance for the agent ('feedback') are imported as decisions and listed for governance,
    which moves the rules among them into the norms."""
    from . import govern, seats
    ex = existing()
    snap = store.path('import', store.today())
    report = []
    rules_like = []
    if dry:
        return ex
    for f in ex['norms']:
        src = Path(f)
        store.write_text(snap / 'norms' / src.parent.name / src.name, src.read_text())
    for d in ex['memory']:
        for p in Path(d).glob('*.md'):
            store.write_text(snap / 'memory' / Path(d).parent.name / p.name, p.read_text(errors='replace'))
    store.commit('import: snapshot of existing norms and memory before agent-kit took them over')
    gnorm = norms.global_file()
    parts = [gnorm.read_text().rstrip()] if gnorm.exists() else []
    for f in ex['norms']:
        src = Path(f)
        own = norms.BLOCK.sub('', src.read_text()).strip()
        parts.append(f'\n## {t("init.imported-from", f=src)}\n\n{own}\n')
        store.write_text(src, norms.BLOCK.search(src.read_text()).group(0) + '\n' if norms.BLOCK.search(src.read_text()) else '')
        report.append(t('init.norms-moved', f=src))
    store.write_text(gnorm, '\n'.join(parts).strip() + '\n')
    for d in ex['memory']:
        d = Path(d)
        root = ''
        if d.parent.parent == Path.home() / '.claude' / 'projects':
            cwd = transcript_cwd(d.parent)
            root = seats.project_root(cwd) if cwd and Path(cwd).exists() else ''
        # A Claude project's memory becomes that project's seat memory; a shared folder becomes global memory.
        target = memory.seat_dir(f'dir:{root}') if root else memory.global_dir()
        n = 0
        for p in sorted(d.glob('*.md')):
            if p.name == 'MEMORY.md':
                continue
            fm, body = memory.parse(p)
            fm = fm or {}
            name = re.sub(r'[^\w-]+', '-', str(fm.get('name') or p.stem)).strip('-') or p.stem
            typ = TYPE_MAP.get(fm.get('type', ''), 'fact')
            memory.write_note(target, name, str(fm.get('description', ''))[:300] or name, typ, body,
                              source=f'imported from {p} on {store.today()}')
            if fm.get('type') == 'feedback':
                rules_like.append(f'{target / (name + ".md")}')
            n += 1
        memory.index(target)
        report.append(t('init.memory-imported', n=n, src=d, dst=target))
    store.commit('import: existing norms and memory taken over')
    govern.add('proposal', t('init.review-import', n=len(rules_like)) + ''.join(f'\n- {x}' for x in rules_like[:20]),
               dedupe='import-review')
    return report


def apply(harnesses=None, consolidate_existing=False, daily='09:00', must_ask=None, dry=False):
    out = []
    store.ensure_repo()
    if not store.path('config.json').exists():
        store.write_json(store.path('config.json'), {'language': 'auto'})
    hs = harnesses if harnesses is not None else detect()
    config.set_config(harnesses=hs)
    if not store.path('policy.json').exists():
        store.write_json(store.path('policy.json'), {'packs': []})
    if config.feature('norms') and not norms.global_file().exists():
        store.write_text(norms.global_file(), starter_norms(must_ask if must_ask is not None else config.policy().get('must_ask', [])))
    for d in (memory.global_dir(),):
        d.mkdir(parents=True, exist_ok=True)
    if consolidate_existing:
        out += consolidate(dry)
    for name, ok, msg in install_shells(hs, dry):
        out.append(f"{'OK ' if ok else '!! '}{name}: {msg}")
    if config.feature('norms'):
        out += [t('init.rendered', f=f) for f in (norms.render(hs) if not dry else [])]
    exe, on_path = link_cli(dry)
    out.append(t('init.cli', path=exe) + ('' if on_path else ' ' + t('init.not-on-path')))
    out.append(schedule(daily, dry))
    config.set_config(daily=daily or 'none', installed=store.now(), repo=str(store.REPO))
    store.commit('init')
    return out


def uninstall(dry=False, shells=True):
    out = []
    unschedule(dry)
    if shells and shutil.which('claude'):
        out.append(run(['claude', 'plugin', 'uninstall', 'agent-kit@agent-kit'], dry)[1])
    if shells and shutil.which('codex'):
        out.append(run(['codex', 'plugin', 'remove', 'agent-kit@agent-kit'], dry)[1])
    link = Path.home() / '.gemini' / 'config' / 'plugins' / 'agent-kit'
    if link.is_symlink() and not dry:
        link.unlink()
    for f in norms.native_targets().values():
        if f.exists() and norms.BLOCK.search(f.read_text()) and not dry:
            store.write_text(f, norms.BLOCK.sub('', f.read_text()).lstrip('\n'))
    out.append(t('init.uninstalled', home=store.home()))
    return out

