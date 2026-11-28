"""`agent-kit init`: set up the data directory, install the three plugin shells, write the seed norm, schedule
the daily run, and (with the user's yes) take over existing norms and memory after a snapshot.

At most two questions:
  1. manage   — let agent-kit look after norms and memory? Yes takes over what exists (snapshot first, undo
                any time) and switches off Claude Code's own auto memory (one memory, not two side by side);
                no leaves memory to the harnesses and keeps agent-kit to rules, to-dos and norms.
  2. daily    — the time of the daily check (installs a scheduled job), or no schedule.
Everything else starts from a default and grows from what the user asks for and corrects later. Harnesses
found on the machine are all installed; the language follows the system locale. `--dry-run` and `--plan`
write nothing.
"""
import hashlib
import json
import os
import platform
import re
import shlex
import shutil
import subprocess
from pathlib import Path

from . import config, memory, norms, store
from .i18n import t

LAUNCHD_LABEL = 'dev.agent-kit.daily'
CLAUDE_SETTINGS = ('.claude', 'settings.json')


def detect():
    found = {}
    found['claude'] = bool(shutil.which('claude')) or (Path.home() / '.claude').exists()
    found['codex'] = bool(shutil.which('codex')) or Path(os.environ.get('CODEX_HOME') or Path.home() / '.codex').exists()
    found['antigravity'] = bool(shutil.which('agy')) or (Path.home() / '.gemini').exists()
    return [k for k, v in found.items() if v]


def existing(harnesses=None):
    """Norms and memory the user already has, outside agent-kit (norm files only of the given harnesses)."""
    out = {'norms': [], 'memory': []}
    for name, f in norms.native_targets().items():
        if harnesses is not None and name not in harnesses:
            continue
        try:
            text = norms.BLOCK.sub('', f.read_text()).strip() if f.exists() else ''
        except OSError:
            text = ''
        if text:
            out['norms'].append(str(f))
    if harnesses is None or 'claude' in harnesses:
        for d in claude_memory_dirs():
            if any(d.glob('*.md')):
                out['memory'].append(str(d))
    return out


def claude_memory_dirs():
    dirs = []
    auto = claude_settings().get('autoMemoryDirectory')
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


def claude_settings():
    return store.read_json(Path.home().joinpath(*CLAUDE_SETTINGS), {})


def valid_time(hhmm):
    return hhmm in (None, '', 'none') or bool(re.fullmatch(r'([01]?\d|2[0-3]):[0-5]\d', hhmm))


def plan(harnesses=None):
    hs = harnesses if harnesses is not None else detect()
    ex = existing(hs)
    qs = [{'id': 'manage', 'question': t('init.q-manage', norms=len(ex['norms']), memory=len(ex['memory'])),
           'options': [{'value': 'yes', 'label': t('init.yes-recommended'), 'description': t('init.manage-yes')},
                       {'value': 'no', 'label': t('init.no'), 'description': t('init.manage-no')}]},
          {'id': 'daily', 'question': t('init.q-daily'),
           'options': [{'value': '09:00', 'label': t('init.daily-default'), 'description': t('init.daily-desc')},
                       {'value': 'none', 'label': t('init.daily-none'), 'description': t('init.daily-none-desc')}]}]
    return {'harnesses': hs, 'data_dir': str(store.home()), 'repo': str(store.REPO), 'existing': ex, 'questions': qs,
            'language': config.language()}


def run(cmd, dry):
    if dry:
        return 0, ' '.join(cmd)
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=180, stdin=subprocess.DEVNULL)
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
            code, out = run(['claude', 'plugin', 'install', 'agent-kit-pane@agent-kit'], dry)
            report.append(('claude pane', code == 0, (out + '\n' + t('init.pane')).strip()))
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
        ok, msg = True, t('init.agy-linked', target=target)
        if target.is_symlink() and (target.parent / os.readlink(target)).resolve() != store.REPO.resolve() and not ours(target):
            ok, msg = False, t('init.not-ours', target=target)
        elif target.exists() and not target.is_symlink():
            ok, msg = False, t('init.not-ours', target=target)
        elif not dry:
            target.parent.mkdir(parents=True, exist_ok=True)
            if target.is_symlink():
                target.unlink()
            target.symlink_to(repo)
        report.append(('antigravity', ok, msg))
    return report


def ours(link):
    """A link left by an earlier agent-kit install (it points at a checkout that has agentkit/)."""
    try:
        dest = Path(os.readlink(link))
    except OSError:
        return False
    if not dest.is_absolute():
        dest = Path(link).parent / dest
    root = dest.parent.parent if dest.name == 'agent-kit' and dest.parent.name == 'bin' else dest
    return (root / 'agentkit' / '__init__.py').exists() or not dest.exists() and 'agent-kit' in str(dest)


def link_cli(dry=False):
    """~/.local/bin/agent-kit -> this checkout. Something else already there is left alone."""
    target = Path.home() / '.local' / 'bin' / 'agent-kit'
    src = store.REPO / 'bin' / 'agent-kit'
    on_path = str(target.parent) in os.environ.get('PATH', '').split(':')
    if target.exists() and not target.is_symlink():
        return str(target), on_path, False
    if target.is_symlink() and not ours(target):
        return str(target), on_path, False
    if not dry:
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.is_symlink():
            target.unlink()
        target.symlink_to(src)
    return str(target), on_path, True


def schedule(hhmm, dry=False):
    """Install the daily job. Returns (ok, description)."""
    exe = str(store.REPO / 'bin' / 'agent-kit')
    if hhmm in (None, '', 'none'):
        unschedule(dry)
        if not dry:
            config.set_config(daily_via='')
        return True, t('init.no-schedule')
    h, m = (int(x) for x in hhmm.split(':'))
    if dry:
        return True, t('init.scheduled', how='(dry run)', at=hhmm)
    if platform.system() == 'Darwin':
        plist = Path.home() / 'Library' / 'LaunchAgents' / f'{LAUNCHD_LABEL}.plist'
        esc = lambda x: str(x).replace('&', '&amp;').replace('<', '&lt;')  # noqa: E731
        body = f'''<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
 <key>Label</key><string>{LAUNCHD_LABEL}</string>
 <key>ProgramArguments</key><array><string>{esc(exe)}</string><string>daily</string></array>
 <key>StartCalendarInterval</key><dict><key>Hour</key><integer>{h}</integer><key>Minute</key><integer>{m}</integer></dict>
 <key>EnvironmentVariables</key><dict><key>AGENT_KIT_HOME</key><string>{esc(store.home())}</string>
  <key>PATH</key><string>/usr/local/bin:/opt/homebrew/bin:/usr/bin:/bin:{esc(Path.home())}/.local/bin</string></dict>
 <key>StandardOutPath</key><string>{esc(store.state('daily.log'))}</string>
 <key>StandardErrorPath</key><string>{esc(store.state('daily.log'))}</string>
</dict></plist>
'''
        store.write_text(plist, body)
        uid = os.getuid()
        subprocess.run(['launchctl', 'bootout', f'gui/{uid}', str(plist)], capture_output=True)
        r = subprocess.run(['launchctl', 'bootstrap', f'gui/{uid}', str(plist)], capture_output=True, text=True)
        if r.returncode != 0:
            return False, t('init.schedule-failed', how='launchd', err=(r.stderr or r.stdout).strip()[-200:])
        config.set_config(daily_via='launchd')
        return True, t('init.scheduled', how=f'launchd {plist}', at=hhmm)
    if shutil.which('systemctl') and subprocess.run(['systemctl', '--user', 'is-system-running'], capture_output=True).returncode in (0, 1):
        d = Path.home() / '.config' / 'systemd' / 'user'
        store.write_text(d / 'agent-kit-daily.service', f'[Unit]\nDescription=agent-kit daily\n\n[Service]\nType=oneshot\n'
                                                        f'Environment="AGENT_KIT_HOME={store.home()}"\n'
                                                        f'Environment="PATH={Path.home()}/.local/bin:/usr/local/bin:/usr/bin:/bin"\n'
                                                        f'ExecStart="{exe}" daily\n')
        store.write_text(d / 'agent-kit-daily.timer', f'[Unit]\nDescription=agent-kit daily\n\n[Timer]\nOnCalendar=*-*-* {h:02d}:{m:02d}:00\n'
                                                      'Persistent=true\n\n[Install]\nWantedBy=timers.target\n')
        subprocess.run(['systemctl', '--user', 'daemon-reload'], capture_output=True)
        r = subprocess.run(['systemctl', '--user', 'enable', '--now', 'agent-kit-daily.timer'], capture_output=True, text=True)
        if r.returncode != 0:
            return False, t('init.schedule-failed', how='systemd', err=(r.stderr or r.stdout).strip()[-200:])
        config.set_config(daily_via='systemd')
        return True, t('init.scheduled', how='systemd --user agent-kit-daily.timer', at=hhmm)
    if not shutil.which('crontab'):
        return False, t('init.schedule-failed', how='cron', err='crontab not found')
    line = (f'{m} {h} * * * PATH={shlex.quote(str(Path.home()) + "/.local/bin")}:/usr/local/bin:/usr/bin:/bin '
            f'AGENT_KIT_HOME={shlex.quote(str(store.home()))} {shlex.quote(exe)} daily  # agent-kit')
    cur = subprocess.run(['crontab', '-l'], capture_output=True, text=True).stdout
    new = '\n'.join(x for x in cur.splitlines() if '# agent-kit' not in x) + '\n' + line + '\n'
    r = subprocess.run(['crontab', '-'], input=new.lstrip('\n'), text=True, capture_output=True)
    if r.returncode != 0:
        return False, t('init.schedule-failed', how='cron', err=r.stderr.strip()[-200:])
    config.set_config(daily_via='cron')
    return True, t('init.scheduled', how='crontab', at=hhmm)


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


def seed_norm():
    """The one norm everything else grows from."""
    return f"{t('norms.starter-title')}\n\n{t('norms.seed')}\n"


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


def safe_name(name, fallback):
    """A single file name: never a path."""
    n = re.sub(r'[^\w-]+', '-', str(name or '')).strip('-.')
    return n or re.sub(r'[^\w-]+', '-', fallback).strip('-.') or 'note'


def free_name(d, name):
    """`name`, or name-2, name-3... when an entry of that name exists already."""
    out, i = name, 2
    while (Path(d) / f'{out}.md').exists():
        out, i = f'{name}-{i}', i + 1
    return out


def snapshot_dir():
    base = store.path('import', store.today())
    out, i = base, 2
    while out.exists():
        out, i = base.with_name(f'{base.name}-{i}'), i + 1
    return out


def import_notes(src, target, source_note):
    """Copy the notes of one folder into a store. Returns (count, rule-like files)."""
    n, rules_like = 0, []
    done = set(config.config().get('imported') or [])
    for p in sorted(Path(src).glob('*.md')):
        if p.name == 'MEMORY.md':
            continue
        digest = hashlib.sha1(p.read_bytes()).hexdigest()
        if digest in done:
            continue  # taken over before
        done.add(digest)
        fm, body = memory.parse(p)
        fm = fm or {}
        name = free_name(target, safe_name(fm.get('name'), p.stem))
        typ = TYPE_MAP.get(fm.get('type', ''), 'fact')
        extra = {k: fm[k] for k in memory.STALE_KEYS if fm.get(k)} or {'source': f'{source_note} {p.name}'}
        cap = config.budget('memory_description') or 80
        desc = str(fm.get('description', '')) or name
        out = memory.write_note(target, name, desc if len(desc) <= cap else desc[:cap - 1] + '…', typ, body, **extra)
        if fm.get('type') == 'feedback':
            rules_like.append(str(out))
        n += 1
    memory.index(target)
    config.set_config(imported=sorted(done))
    return n, rules_like


MADE = []  # what this init wrote: the only paths it commits


def consolidate(harnesses):
    """Snapshot, then take over: native norms text into norms.md, Claude memory notes into the stores.
    A Claude project's memory becomes that project's seat memory; a folder the user shares across projects
    (autoMemoryDirectory) becomes global memory; memory of a project that cannot be found stays in the
    snapshot for governance. Notes that were guidance for the agent ('feedback') are listed for governance."""
    from . import govern, seats
    ex = existing(harnesses)
    snap = snapshot_dir()
    report, rules_like, unclaimed = [], [], []
    for f in ex['norms']:
        src = Path(f)
        store.write_text(snap / 'norms' / src.parent.name / src.name, src.read_text())
    for d in ex['memory']:
        for p in Path(d).glob('*.md'):
            store.write_text(snap / 'memory' / Path(d).parent.name / p.name, p.read_text(errors='replace'))
    store.commit('import: snapshot of existing norms and memory before agent-kit took them over', 'init', [snap])
    MADE.append(snap)
    gnorm = norms.global_file()
    parts = [gnorm.read_text().rstrip()] if gnorm.exists() else []
    for f in ex['norms']:
        src = Path(f)
        text = src.read_text()
        parts.append(f'\n## {t("init.imported-from", f=src)}\n\n{norms.BLOCK.sub("", text).strip()}\n')
        m = norms.BLOCK.search(text)
        store.write_text(src, m.group(0) + '\n' if m else '')  # rendered back right after
        taken = config.config().get('taken_over') or {}
        taken.setdefault(str(src), str(snap / 'norms' / src.parent.name / src.name))  # the first take-over is the original
        config.set_config(taken_over=taken)
        report.append(t('init.norms-moved', f=src))
    store.write_text(gnorm, '\n'.join(parts).strip() + '\n')
    shared = config.expand(claude_settings().get('autoMemoryDirectory') or '/nonexistent')
    for d in ex['memory']:
        d = Path(d)
        if shared.exists() and d.resolve() == shared.resolve():
            target = memory.global_dir()
        else:
            cwd = transcript_cwd(d.parent)
            root = seats.project_root(cwd) if cwd and Path(cwd).exists() else ''
            if not root:
                unclaimed.append(str(snap / 'memory' / d.parent.name))
                continue
            target = memory.seat_dir(f'dir:{root}')
        n, rl = import_notes(d, target, f'imported on {store.today()} from {d}')
        MADE.append(target)
        rules_like += rl
        report.append(t('init.memory-imported', n=n, src=d, dst=target))
    store.commit('import: existing norms and memory taken over', 'init', MADE + [norms.global_file(), memory.global_dir()])
    if rules_like or unclaimed:
        govern.add('proposal', t('init.review-import', n=len(rules_like)) + ''.join(f'\n- {x}' for x in rules_like[:20]) +
                   (('\n' + t('init.unclaimed') + ''.join(f'\n- {x}' for x in unclaimed)) if unclaimed else ''),
                   dedupe='import-review')
    return report


def claude_memory_off():
    """Switch off Claude Code's own auto memory (and its background consolidation); the previous values are
    kept in config.json so uninstall puts them back."""
    f = Path.home().joinpath(*CLAUDE_SETTINGS)
    with store.locked(f):
        try:
            cur = json.loads(f.read_text()) if f.exists() else {}
        except ValueError:
            return t('init.claude-settings-broken', f=f)  # left as it is: the user's file, being edited or broken
        before = {k: cur.get(k, '<unset>') for k in ('autoMemoryEnabled', 'autoDreamEnabled')}
        if cur.get('autoMemoryEnabled') is False and cur.get('autoDreamEnabled') is False:
            return ''
        cur['autoMemoryEnabled'] = False
        cur['autoDreamEnabled'] = False
        store.write_text(f, json.dumps(cur, ensure_ascii=False, indent=2) + '\n')
    if 'claude_memory_before' not in config.config():
        config.set_config(claude_memory_before=before)
    return t('init.claude-memory-off', f=f)


def claude_memory_restore():
    before = config.config().get('claude_memory_before')
    if not before:
        return ''
    f = Path.home().joinpath(*CLAUDE_SETTINGS)
    with store.locked(f):
        cur = store.read_json(f, {})
        for k, v in before.items():
            if v == '<unset>':
                cur.pop(k, None)
            else:
                cur[k] = v
        store.write_text(f, json.dumps(cur, ensure_ascii=False, indent=2) + '\n')
    return t('init.claude-memory-restored', f=f)


def apply(harnesses=None, manage=True, daily='09:00', dry=False, shells=True):
    hs = harnesses if harnesses is not None else detect()
    if dry:
        out = [t('init.dry-run')]
        out += [f"{'OK ' if ok else '!! '}{name}: {msg}" for name, ok, msg in install_shells(hs, True)]
        out.append(schedule(daily, True)[1])
        return out
    out = []
    store.ensure_repo()
    if not store.path('config.json').exists():
        store.write_json(store.path('config.json'), {'language': 'auto'})
    config.set_config(harnesses=hs)
    if not store.path('policy.json').exists():
        store.write_json(store.path('policy.json'), {'packs': []})
    if not manage:
        with store.update_json(store.path('policy.json')) as pol:
            pol.setdefault('features', {})['memory'] = False
        config._cache.clear()
    if config.feature('norms') and not norms.global_file().exists():
        store.write_text(norms.global_file(), seed_norm())
    memory.global_dir().mkdir(parents=True, exist_ok=True)
    if manage:
        out += consolidate(hs) if (existing(hs)['norms'] or existing(hs)['memory']) else []
    shells_ok = {}
    for name, ok, msg in install_shells(hs) if shells else []:
        out.append(f"{'OK ' if ok else '!! '}{name}: {msg}")
        shells_ok[name] = ok
    if manage and 'claude' in hs and shells_ok.get('claude', True):
        line = claude_memory_off()  # only once agent-kit is in place to replace it
        if line:
            out.append(line)
    if config.feature('norms'):
        out += [t('init.rendered', f=f) for f in norms.render(hs)]
    exe, on_path, linked = link_cli()
    out.append((t('init.cli', path=exe) if linked else t('init.cli-left', path=exe)) + ('' if on_path else ' ' + t('init.not-on-path')))
    ok, msg = schedule(daily)
    out.append(('' if ok else '!! ') + msg)
    config.set_config(daily=daily or 'none', installed=store.now(), repo=str(store.REPO))
    store.commit('init', 'init', MADE + [store.path(x) for x in ('.gitignore', 'config.json', 'policy.json', 'norms.md')]
                 + [memory.global_dir()])
    return out


def uninstall(dry=False, shells=True):
    out = []
    unschedule(dry)
    if shells and shutil.which('claude'):
        out.append(run(['claude', 'plugin', 'uninstall', 'agent-kit@agent-kit'], dry)[1])
        out.append(run(['claude', 'plugin', 'uninstall', 'agent-kit-pane@agent-kit'], dry)[1])
    if shells and shutil.which('codex'):
        out.append(run(['codex', 'plugin', 'remove', 'agent-kit@agent-kit'], dry)[1])
    if dry:
        return out
    link = Path.home() / '.gemini' / 'config' / 'plugins' / 'agent-kit'
    if link.is_symlink() and ours(link):
        link.unlink()
    cli = Path.home() / '.local' / 'bin' / 'agent-kit'
    if cli.is_symlink() and ours(cli):
        cli.unlink()
    taken = config.config().get('taken_over') or {}
    for f in norms.native_targets().values():
        if not f.exists():
            continue
        rest = norms.BLOCK.sub('', f.read_text()).strip('\n')
        snap = Path(taken.get(str(f), '') or '/nonexistent')
        if snap.exists():  # the user's own text that was taken over goes back, with what they added since
            original = snap.read_text()
            store.write_text(f, original.rstrip('\n') + ('\n\n' + rest if rest.strip() else '') + '\n')
            out.append(t('init.norms-restored', f=f))
        elif norms.BLOCK.search(f.read_text()):
            store.write_text(f, rest + ('\n' if rest else ''))
    line = claude_memory_restore()
    if line:
        out.append(line)
    out.append(t('init.uninstalled', home=store.home()))
    return out
