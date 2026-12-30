"""User settings (config.json) and the policy (built-in default, optional packs, the user's policy.json).

config.json holds machine settings the installer writes (language, harnesses, daily time). policy.json is
the user's personal policy: only the governance session changes it. Packs are optional bundles of rules
shipped with the plugin (policy/packs/<name>/) that a user switches on by name.
"""
import json
import math
import os
import re
import unicodedata
from pathlib import Path

from . import store, wildcards

DEFAULT_POLICY = store.REPO / 'policy' / 'default.json'
PACKS = store.REPO / 'policy' / 'packs'
LANGUAGE_VALUES = ('', 'auto', 'zh', 'en')
EXPLICIT_LANGUAGES = ('zh', 'en')
AUTO_APPROVE_READONLY_VERIFY = 'auto_approve_readonly_verify'
STRICT_READONLY_MEMORY_VERIFY = 'strict_readonly_memory_verify'
RULE_ACTIONS = ('block', 'remind', 'trial', 'off')
SCOPE_LISTS = ('seats', 'except_seats', 'tags', 'except_tags')
RULE_SCOPE = SCOPE_LISTS + ('permission', 'min_tier')


PREVIEW = {}  # init --plan --profile DIR: read DIR's policy.json and config.json without copying them in


def config():
    cfg = store.read_json(store.path('config.json'), {})
    if PREVIEW.get('dir'):
        cfg.update(store.read_json(Path(PREVIEW['dir']) / 'config.json', {}))
    return cfg


def set_config(**values):
    with store.update_json(store.path('config.json')) as c:
        c.update(values)


def _policy_file():
    return Path(PREVIEW['dir']) / 'policy.json' if PREVIEW.get('dir') else store.path('policy.json')


def _policy_language():
    """Read without policy() or translated warnings. Formatting a warning calls language() itself."""
    user, _ = _read_user_policy(_policy_file())
    return user.get('language')


def language():
    lang = _policy_language()
    if type(lang) is str and lang in EXPLICIT_LANGUAGES:
        return lang
    lang = config().get('language')
    if type(lang) is str and lang in EXPLICIT_LANGUAGES:
        return lang
    env = os.environ.get('LC_ALL') or os.environ.get('LC_MESSAGES') or os.environ.get('LANG') or ''
    return 'zh' if env.lower().startswith('zh') else 'en'


def _merge(base, extra, *, top_level=True):
    out = dict(base)
    for k, v in extra.items():
        if top_level and k == 'rules':
            out['rules'] = list(out.get('rules', [])) + list(v)
        elif isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge(out[k], v, top_level=False)
        else:
            out[k] = v
    return out


_cache = {}


def test_tool_regex(pattern):
    return re.compile(r'(?:^|[\s/])(?:' + (pattern or r'pytest|unittest') + r')\b')


def string_list(value):
    return isinstance(value, list) and all(isinstance(item, str) for item in value)


WORKFLOW_FIELDS = {
    'git_workflow': {'main_branches': 'list[str]'},
    'github_privacy': {'public_remotes': 'list[str]', 'blocked_identity_patterns': 'list[str]',
                       'require_noreply_email': 'bool', 'scan_home_path': 'bool', 'sensitive_patterns': 'patterns'},
    'ceo_guard': dict.fromkeys(('allowed_write_paths', 'allowed_git_repos', 'blocked_commands'), 'list[str]'),
}

HOST_LABEL = re.compile(r'[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?')


def validate_workflow_fields(values, warnings):
    """Drop malformed fields before merging so the previous layer supplies the default."""
    from .i18n import t
    for section, fields in WORKFLOW_FIELDS.items():
        if section not in values:
            continue
        if not isinstance(values[section], dict):
            warnings.append(t('policy.bad-override', key=section, field=section, expected='dict'))
            del values[section]
            continue
        for key, expected in fields.items():
            if key not in values[section]:
                continue
            value = values[section][key]
            if not isinstance(value, bool if expected == 'bool' else list):
                warnings.append(t('policy.bad-override', key=section, field=key, expected=expected))
                del values[section][key]
            elif isinstance(value, list):
                valid = []
                for i, item in enumerate(value):
                    pattern = item
                    if expected == 'patterns' and isinstance(item, dict) and isinstance(item.get('label', ''), str):
                        pattern = item.get('pattern')
                    field = f'{section}.{key}[{i}]'
                    if key == 'public_remotes':
                        host = item.strip().removesuffix('.') if isinstance(item, str) else ''
                        if len(host) <= 253 and all(HOST_LABEL.fullmatch(label) for label in host.split('.')):
                            valid.append(host)
                        else:
                            warnings.append(t('policy.bad-override', key=section, field=field, expected='hostname'))
                    elif not isinstance(pattern, str) or not pattern.strip():
                        warnings.append(t('policy.bad-override', key=section, field=field, expected='nonempty string'))
                    elif key in ('blocked_identity_patterns', 'sensitive_patterns') and (err := regex_error(
                            pattern, lambda p: re.compile(p, re.I | re.M))):
                        warnings.append(t('policy.bad-regex', key=field, err=err))
                    else:
                        valid.append(item)
                if key == 'public_remotes' and value and not valid:
                    del values[section][key]
                else:
                    values[section][key] = valid


def rule_field_problems(fields):
    """Field names and expected types for rule actions and scopes."""
    if 'action' in fields and fields['action'] not in RULE_ACTIONS:
        yield 'action', 'one of ' + ', '.join(RULE_ACTIONS)
    for key in SCOPE_LISTS:
        if key in fields and not string_list(fields[key]):
            yield key, 'list[str]'
    if 'permission' in fields and not isinstance(fields['permission'], str):
        yield 'permission', 'str'
    if 'min_tier' in fields:
        value = fields['min_tier']
        if type(value) is not int or value < 0:
            yield 'min_tier', 'non-negative int'


def rule_overrides(value):
    """A malformed override is skipped as a unit so none of its fields change the rule."""
    if not isinstance(value, dict):
        return {}, [('rule_overrides', '', 'mapping of rule IDs to overrides')]
    valid, bad = {}, []
    for rule, override in value.items():
        key = f'rule_overrides.{rule}'
        if not isinstance(override, dict):
            bad.append((key, '', 'mapping of override fields'))
            continue
        fields = list(rule_field_problems(override))
        if rule == 'AK-todo-verify-readonly-warn' and override.get('action') == 'block':
            fields.append(('action', 'remind, trial or off'))
        fields.extend((field, 'one of action, ' + ', '.join(RULE_SCOPE))
                      for field in override if field not in (*RULE_SCOPE, 'action'))
        if fields:
            bad.extend((key, field, expected) for field, expected in fields)
        else:
            valid[rule] = override
    return valid, bad


def regex_error(value, compile_pattern):
    if not isinstance(value, str):
        return 'expected a string'
    try:
        compile_pattern(value)
    except (re.error, OverflowError, RecursionError) as exc:
        return str(exc)
    return ''


def validated_patterns(pol, defaults):
    """Validate settings consumed as regexes before hooks use them."""
    from .i18n import t

    def bad_pattern(key, err):
        return t('policy.bad-regex', key=key, err=err[:200])

    pol = dict(pol)
    warnings = []
    err = regex_error(pol.get('test_tools', defaults['test_tools']), test_tool_regex)
    if err:
        warnings.append(bad_pattern('test_tools', err))
        pol['test_tools'] = defaults['test_tools']
    patterns = pol.get('patterns', {})
    if not isinstance(patterns, dict):
        warnings.append(bad_pattern('patterns', 'expected a mapping'))
        patterns = defaults['patterns']
    patterns = pol['patterns'] = dict(patterns)
    for key, default in defaults['patterns'].items():
        if key not in patterns:
            continue
        value = patterns[key]
        field = f'patterns.{key}'
        flags = 0 if key == 'revert' else re.I
        compile_pattern = lambda p: re.compile(p, flags)
        if isinstance(default, list) and isinstance(value, list):
            valid = []
            for i, pattern in enumerate(value):
                if key == 'bg_ignore' and (not isinstance(pattern, str) or not pattern.strip()):
                    err = 'expected a non-empty string' if isinstance(pattern, str) else 'expected a string'
                else:
                    err = regex_error(pattern, compile_pattern)
                if err:
                    warnings.append(bad_pattern(f'{field}[{i}]', err))
                else:
                    valid.append(pattern)
            if len(valid) < len(value):
                patterns[key] = list(dict.fromkeys(valid + default))
        else:
            err = 'expected a list' if isinstance(default, list) else regex_error(value, compile_pattern)
            if err:
                warnings.append(bad_pattern(field, err))
                patterns[key] = default
    return pol, warnings


def policy_seat_key(value):
    return f'name:{value}' if value and ':' not in value else value


def direct_peer_pair(pair):
    if not string_list(pair) or len(pair) != 2:
        return None
    if any(not value or value != value.strip() for value in pair):
        return None
    a, b = (policy_seat_key(value) for value in pair)
    if a == b:
        return None
    for key in (a, b):
        kind, _, value = key.partition(':')
        if kind == 'name' and value and value == value.strip():
            continue
        if kind != 'dir' or not os.path.isabs(value):
            return None
    return [a, b]


def validated_disk_watch(entries, warnings):
    from .i18n import t

    def absolute(value):
        if not isinstance(value, str) or not os.path.isabs(value) or value != value.strip():
            return False
        try:
            value.encode('utf-8')
        except UnicodeEncodeError:
            return False
        return '..' not in Path(value).parts and not any(unicodedata.category(c) == 'Cc' for c in value)

    def bounded(value, maximum):
        return (not isinstance(value, bool) and isinstance(value, (int, float))
                and 0 < value <= maximum and math.isfinite(value))

    if not isinstance(entries, list):
        warnings.append(t('policy.bad-override', key='disk_watch', field='disk_watch', expected='list'))
        return []
    defaults = dict(path='', scan_dir='', warn_pct=80, critical_pct=85, top_n=5, timeout_seconds=15)
    valid = []
    seen = {}
    for index, entry in enumerate(entries):
        field = f'disk_watch[{index}]'
        if not isinstance(entry, dict) or entry.keys() - defaults.keys():
            warnings.append(t('policy.bad-override', key='disk_watch', field=field,
                              expected='dict with keys: ' + ', '.join(defaults)))
            continue
        item = {**defaults, **entry}
        warn, critical = item['warn_pct'], item['critical_pct']
        if not absolute(item['path']):
            problem = 'path', 'absolute path'
        elif item['scan_dir'] != '' and not absolute(item['scan_dir']):
            problem = 'scan_dir', 'absolute path or empty string'
        elif not bounded(warn, 100) or not bounded(critical, 100) or warn > critical:
            problem = 'warn_pct/critical_pct', '0 < warn_pct <= critical_pct <= 100'
        elif type(item['top_n']) is not int or not 1 <= item['top_n'] <= 20:
            problem = 'top_n', 'int in [1, 20]'
        elif not bounded(item['timeout_seconds'], 120):
            problem = 'timeout_seconds', '0 < timeout_seconds <= 120'
        else:
            key = (os.path.normpath(item['path']), os.path.normpath(item['scan_dir']) if item['scan_dir'] else '')
            options = (warn, critical, item['top_n'], item['timeout_seconds'])
            if key not in seen:
                seen[key] = options
                valid.append(item)
            elif seen[key] != options:
                warnings.append(t('policy.bad-override', key='disk_watch', field=field,
                                  expected='matching settings for duplicate paths'))
            continue
        name, expected = problem
        warnings.append(t('policy.bad-override', key='disk_watch', field=f'{field}.{name}', expected=expected))
    return valid


def validated_overrides(pol, warnings, ids):
    from .i18n import t
    if 'disk_watch' in pol:
        pol = dict(pol, disk_watch=validated_disk_watch(pol['disk_watch'], warnings))
    if 'direct_peers' in pol:
        pairs = []
        seen = set()
        if not isinstance(pol['direct_peers'], list):
            warnings.append(t('policy.bad-override', key='direct_peers', field='direct_peers', expected='list'))
        else:
            for index, entry in enumerate(pol['direct_peers']):
                pair = direct_peer_pair(entry)
                if pair is None:
                    warnings.append(t('policy.bad-override', key='direct_peers', field=f'direct_peers[{index}]',
                                      expected='[seat_a, seat_b]'))
                elif frozenset(pair) not in seen:
                    seen.add(frozenset(pair))
                    pairs.append(pair)
        pol = dict(pol, direct_peers=pairs)
    if 'inbox_error_sources' in pol and not string_list(pol['inbox_error_sources']):
        warnings.append(t('policy.bad-override', key='inbox_error_sources', field='inbox_error_sources',
                          expected='list[str]'))
        pol = dict(pol)
        del pol['inbox_error_sources']
    budgets = pol.get('budgets')
    if isinstance(budgets, dict) and 'inbox_auto_expire_days' in budgets:
        value = budgets['inbox_auto_expire_days']
        if type(value) is not int or value < 0:
            warnings.append(t('policy.bad-override', key='budgets', field='inbox_auto_expire_days',
                              expected='non-negative int'))
            pol = dict(pol, budgets=dict(budgets))
            del pol['budgets']['inbox_auto_expire_days']
    if 'rule_overrides' not in pol:
        return pol
    if isinstance(pol['rule_overrides'], dict):
        ids.update(pol['rule_overrides'])
    valid, bad = rule_overrides(pol['rule_overrides'])
    warnings.extend(t('policy.bad-override', key=key, field=field or key, expected=expected)
                    for key, field, expected in bad)
    return dict(pol, rule_overrides=valid)


def default_policy():
    return json.loads(DEFAULT_POLICY.read_text())


def pack_dirs(names, warnings=None):
    """Only immediate, installed pack directories can contribute settings or executable rules."""
    from .i18n import t
    if not isinstance(names, list):
        if warnings is not None:
            warnings.append(t('policy.bad-pack-list'))
        return
    seen = set()
    for index, name in enumerate(names):
        if isinstance(name, str) and name and name not in ('.', '..') and Path(name).name == name:
            directory = PACKS / name
            try:
                installed = not directory.is_symlink() and directory.is_dir()
            except (OSError, ValueError):
                installed = False
            if installed:
                if name not in seen:
                    seen.add(name)
                    yield directory
                continue
        if warnings is not None:
            warnings.append(t('policy.bad-pack-entry', index=index))


def policy():
    """Default policy, then each enabled pack, then the user's policy.json; later wins, rule lists add up."""
    from .i18n import t
    user_file = _policy_file()
    try:
        st = user_file.stat()
        version = (st.st_mtime_ns, st.st_ctime_ns, st.st_mode)
    except OSError:
        version = None
    key = (str(user_file), version, bool(PREVIEW.get('dir')))
    if _cache.get('key') == key:
        return _cache['value']
    defaults = default_policy()
    # These optional containers need a known type even before a pack supplies them.
    container_types = {'rule_overrides': dict, 'codex_collab': dict, 'rules': list,
                       'git_workflow': dict, 'github_privacy': dict, 'ceo_guard': dict}
    container_types.update({k: type(v) for k, v in defaults.items() if isinstance(v, (dict, list))})
    merged = defaults
    warnings = []
    override_ids = set()
    user = user_policy(user_file, warnings)
    validate_workflow_fields(user, warnings)
    lang = user.get('language', '')
    if type(lang) is not str or lang not in LANGUAGE_VALUES:
        warnings.append(t('policy.bad-override', key='language', field='language', expected='one of "", auto, zh, en'))
        del user['language']
    verify_options = (AUTO_APPROVE_READONLY_VERIFY, STRICT_READONLY_MEMORY_VERIFY)
    for option in verify_options:
        if option in user and type(user[option]) is not bool:
            warnings.append(t('policy.bad-override', key=option, field=option, expected='bool'))
            del user[option]
    for directory in pack_dirs(user.get('packs', merged.get('packs', [])), warnings):
        settings = directory / 'settings.json'
        try:
            values = decode_policy(settings.read_text())
            for user_only in (*verify_options, 'language', 'direct_peers', 'disk_watch'):
                if user_only in values:
                    warnings.append(t('policy.user-only', pack=directory.name, key=user_only))
                    del values[user_only]
            for field, expected in container_types.items():
                if field in values and not isinstance(values[field], expected):
                    warnings.append(t('policy.bad-pack-field', pack=directory.name,
                                      key=field, expected=expected.__name__))
                    del values[field]
            validate_workflow_fields(values, warnings)
            merged = _merge(merged, validated_overrides(values, warnings, override_ids))
        except FileNotFoundError:
            pass  # packs can ship rules without settings
        except (OSError, ValueError, TypeError) as exc:
            warnings.append(t('policy.bad-pack-settings', pack=directory.name, err=str(exc)[:200]))
    merged, regex_warnings = validated_patterns(_merge(merged, validated_overrides(user, warnings, override_ids)), defaults)
    _cache.update(key=key, value=merged, warnings=warnings + regex_warnings, override_ids=frozenset(override_ids))
    return merged


def policy_warnings():
    policy()
    return _cache['warnings']


def policy_override_ids():
    policy()
    return _cache['override_ids']


def decode_policy(text):
    value = json.loads(text)
    if not isinstance(value, dict):
        raise ValueError('expected a JSON object')
    return value


def _read_user_policy(f):
    """Keep live safeguards on a read error, but never import them into a profile preview."""
    try:
        return decode_policy(f.read_text()), None
    except FileNotFoundError:
        return {}, None
    except (OSError, ValueError) as exc:
        return ({} if PREVIEW.get('dir') else committed_policy()), exc


def user_policy(f, warnings):
    user, error = _read_user_policy(f)
    if error is not None:
        from .i18n import t
        key = 'policy.bad-json' if PREVIEW.get('dir') else 'policy.load-fallback'
        warnings.append(t(key, err=str(error)[:200]))
    return user


def committed_policy():
    try:
        return decode_policy(store.git('show', 'HEAD:policy.json').stdout or '{}')
    except (OSError, ValueError):
        return {}


def feature(name):
    """features.memory / todo / norms / session_context: false hands that area to tools the user already
    has (agent-kit then only recognises their files, see todo_files_extra and durable_paths_extra)."""
    return bool((policy().get('features') or {}).get(name, True))


def extra_match(path, key):
    """Is `path` one of the policy's extra paths (globs; a trailing / means everything below)?"""
    if not path:
        return False
    p = os.path.realpath(expand(path))
    for g in policy().get(key) or []:
        pattern = expanded_path(g)
        if not pattern:
            continue
        is_glob = wildcards.has_magic(g)
        pat = str(Path(pattern)) if is_glob else os.path.realpath(pattern)
        if (g.endswith('/') and (p + '/').startswith(pat.rstrip('/') + '/')) or wildcards.matches(p, pat) or p == pat:
            return True
        if not is_glob and key in ('todo_files_extra', 'ephemeral_paths'):
            from . import journal
            matches = journal.under_path(Path(p), pat) if g.endswith('/') else journal.same_path(p, pat)
            if matches:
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
        entries = pol.get(key)
        if not isinstance(entries, list):
            continue
        for entry in entries:
            path = policy_path(entry)
            if path:
                yield path
