"""User settings (config.json) and the policy (built-in default, optional packs, the user's policy.json).

config.json holds machine settings the installer writes (language, harnesses, daily time). policy.json is
the user's personal policy: only the governance session changes it. Packs are optional bundles of rules
shipped with the plugin (policy/packs/*.json) that a user switches on by name.
"""
import json
import os
import re
from pathlib import Path

from . import store

DEFAULT_POLICY = store.REPO / 'policy' / 'default.json'
PACKS = store.REPO / 'policy' / 'packs'


PREVIEW = {}  # init --plan --profile DIR: read DIR's policy.json and config.json without copying them in


def config():
    cfg = store.read_json(store.path('config.json'), {})
    if PREVIEW.get('dir'):
        cfg.update(store.read_json(Path(PREVIEW['dir']) / 'config.json', {}))
    return cfg


def set_config(**values):
    with store.update_json(store.path('config.json')) as c:
        c.update(values)


def language():
    lang = config().get('language') or 'auto'
    if lang == 'auto':
        env = os.environ.get('LC_ALL') or os.environ.get('LC_MESSAGES') or os.environ.get('LANG') or ''
        lang = 'zh' if env.lower().startswith('zh') else 'en'
    return lang


def _merge(base, extra):
    out = dict(base)
    for k, v in extra.items():
        if k == 'rules':
            out['rules'] = list(out.get('rules', [])) + list(v)
        elif isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge(out[k], v)
        else:
            out[k] = v
    return out


_cache = {}


def policy():
    """Default policy, then each enabled pack, then the user's policy.json; later wins, rule lists add up."""
    user_file = Path(PREVIEW['dir']) / 'policy.json' if PREVIEW.get('dir') else store.path('policy.json')
    key = (str(user_file), user_file.stat().st_mtime if user_file.exists() else 0)
    if _cache.get('key') == key:
        return _cache['value']
    merged = json.loads(DEFAULT_POLICY.read_text())
    user = user_policy(user_file)
    for name in user.get('packs', merged.get('packs', [])):
        settings = PACKS / name / 'settings.json'
        if settings.exists():
            merged = _merge(merged, json.loads(settings.read_text()))
    merged = _merge(merged, user)
    _cache.update(key=key, value=merged)
    return merged


def user_policy(f):
    """policy.json; while it does not parse (a write in progress, a typo), the last committed version, so
    strict mode or the governance seat never switch off by accident."""
    try:
        return json.loads(f.read_text()) if f.exists() else {}
    except ValueError:
        pass
    try:
        return json.loads(store.git('show', 'HEAD:policy.json').stdout or '{}')
    except ValueError:
        return {}


def feature(name):
    """features.memory / todo / norms / session_context: false hands that area to tools the user already
    has (agent-kit then only recognises their files, see todo_files_extra and durable_paths_extra)."""
    return bool((policy().get('features') or {}).get(name, True))


def extra_match(path, key):
    """Is `path` one of the policy's extra paths (globs; a trailing / means everything below)?"""
    import fnmatch
    if not path:
        return False
    p = os.path.realpath(expand(path))
    for g in policy().get(key) or []:
        pattern = expanded_path(g)
        if not pattern:
            continue
        pat = str(Path(pattern)) if any(c in g for c in '*?[') else os.path.realpath(pattern)
        if (g.endswith('/') and (p + '/').startswith(pat.rstrip('/') + '/')) or fnmatch.fnmatch(p, pat) or p == pat:
            return True
    return False


def budget(name):
    return int(policy().get('budgets', {}).get(name, 0)) or None


def user_rules_dir():
    return store.path('rules')


def expand(p):
    return Path(os.path.expandvars(os.path.expanduser(p)))


def expanded_path(value):
    """Expand home and environment variables. An unresolved variable names no path."""
    if not isinstance(value, str) or not value:
        return ''
    path = os.path.expandvars(os.path.expanduser(value))
    return '' if re.search(r'\$(?:\w|\{)', path) else path


def policy_path(value):
    """An absolute configured path or glob, with no dependence on the hook's cwd."""
    path = expanded_path(value)
    return path if os.path.isabs(path) else ''


def policy_paths(*keys):
    pol = policy()
    for key in keys:
        for entry in pol.get(key) or []:
            path = policy_path(entry)
            if path:
                yield path
