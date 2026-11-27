"""User settings (config.json) and the policy (built-in default, optional packs, the user's policy.json).

config.json holds machine settings the installer writes (language, harnesses, daily time). policy.json is
the user's personal policy: only the governance session changes it. Packs are optional bundles of rules
shipped with the plugin (policy/packs/*.json) that a user switches on by name.
"""
import json
import os
from pathlib import Path

from . import store

DEFAULT_POLICY = store.REPO / 'policy' / 'default.json'
PACKS = store.REPO / 'policy' / 'packs'


def config():
    return store.read_json(store.path('config.json'), {})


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
    user_file = store.path('policy.json')
    key = (str(user_file), user_file.stat().st_mtime if user_file.exists() else 0)
    if _cache.get('key') == key:
        return _cache['value']
    merged = json.loads(DEFAULT_POLICY.read_text())
    user = store.read_json(user_file, {})
    for name in user.get('packs', merged.get('packs', [])):
        settings = PACKS / name / 'settings.json'
        if settings.exists():
            merged = _merge(merged, json.loads(settings.read_text()))
    merged = _merge(merged, user)
    _cache.update(key=key, value=merged)
    return merged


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
        pat = os.path.realpath(expand(g.rstrip('/'))) if not any(c in g for c in '*?[') else str(expand(g))
        if (g.endswith('/') and (p + '/').startswith(pat + '/')) or fnmatch.fnmatch(p, pat) or p == pat:
            return True
    return False


def budget(name):
    return int(policy().get('budgets', {}).get(name, 0)) or None


def user_rules_dir():
    return store.path('rules')


def expand(p):
    return Path(os.path.expandvars(os.path.expanduser(p)))
