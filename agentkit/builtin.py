"""Built-in rules: true for anyone, on from day one. Personal rules (hosts, paths, accounts) never live here;
they go in the user's policy.json or rule scripts.

Each rule states its three registry fields and its examples; the daily self-test runs the examples. Every
command check goes through agentkit.shell, one parser for all of them.
"""
import os
import re
import stat
import subprocess
from html.parser import HTMLParser
from pathlib import Path

from . import config, shell, store, wildcards
from .adapters import QUESTION_TOOLS, tool
from .i18n import t
from .rules import Rule, read_only


def sh(cmd, **ctx):
    return dict({'event': 'before_tool', 'tool': tool('Bash', 'shell', command=cmd)}, **ctx)


def write(path, text='', **ctx):
    return dict({'event': 'before_tool', 'tool': tool('Write', 'write', paths=[path], text=text)}, **ctx)


def _original_edits(text, edits):
    """Resolve chunks against the original so a replacement cannot become another chunk's target."""
    changes = []
    offsets = [0]
    if any('start_line' in e or 'end_line' in e for e in edits):
        offsets.extend(m.end() for m in re.finditer('\n', text))
    for edit in edits:
        old = edit['old']
        first, last = edit.get('start_line', 1), edit.get('end_line', len(offsets))
        if first > len(offsets) or first > last:
            return None
        lo, hi = offsets[first - 1], offsets[last] if last < len(offsets) else len(text)
        start = text.find(old, lo, hi)
        if start < 0:
            return None
        while start >= 0:
            end = start + len(old)
            changes.append((start, end, edit['new']))
            if not edit.get('replace_all'):
                break
            start = text.find(old, end, hi)
    parts, offset = [], 0
    for start, end, new in sorted(changes):
        if start < offset:
            return None
        parts.extend((text[offset:start], new))
        offset = end
    return ''.join(parts) + text[offset:]


def _patch_preview(path, patch):
    """Match each update hunk, including its context, in order in the original file."""
    if patch is None or 'hunks' not in patch:
        return None if patch is None else patch['text']
    try:
        current = store.expand_path(path).read_text()
    except (OSError, UnicodeError):
        return patch['text']
    lines = current.splitlines()
    result, offset = [], 0
    for hunk in patch['hunks']:
        old, new = hunk['old'], hunk['new']
        start = offset if old else len(lines)
        if hunk.get('anchor'):
            for i in range(offset, len(lines)):
                if lines[i].strip() == hunk['anchor']:
                    start = i + 1
                    break
            else:
                return patch['text']
        last = len(lines) - len(old)
        if hunk.get('eof') and last >= start and lines[last:] == old:
            start = last
        while start + len(old) <= len(lines) and old and (
                lines[start] != old[0] or lines[start:start + len(old)] != old):
            start += 1
        if start + len(old) > len(lines):
            return patch['text']
        result.extend(lines[offset:start])
        result.extend(new)
        offset = start + len(old)
    result.extend(lines[offset:])
    return '\n'.join(result) + ('\n' if result and current.endswith('\n') else '')


def merged_write_text(path, tl):
    """Preview the resulting file without writing. Fall back to the tool text on a missing target."""
    if tl.get('delete_only'):
        return None
    if 'file_patches' in tl:
        target = store.expand_path(path).resolve()
        for p, patch in zip(tl['paths'], tl['file_patches']):
            if store.expand_path(p).resolve() == target:
                if patch and 'source_index' in patch:
                    p = tl['paths'][patch['source_index']]
                return _patch_preview(p, patch)
        return None
    text = tl.get('text', '')
    edits = tl.get('edits') or []
    if tl.get('edit_path_indices'):
        target = store.expand_path(path).resolve()
        edits = [e for e, i in zip(edits, tl['edit_path_indices']) if store.expand_path(tl['paths'][i]).resolve() == target]
        if not edits:
            return None
        text = '\n'.join(e['new'] for e in edits)
    if not edits and tl.get('old'):
        edits = [dict(old=tl['old'], new=text)]
    if not edits and not tl.get('append'):
        return text
    try:
        current = store.expand_path(path).read_text()
    except (OSError, UnicodeError):
        return text
    if not edits:
        return current + text
    if any(not e.get('old') for e in edits):
        return text
    bounded = any('start_line' in e or 'end_line' in e for e in edits)
    chunks = tl.get('name') in ('edit_file', 'multi_replace_file_content', 'replace_file_content')
    if bounded or (len(edits) > 1 and chunks):
        merged = _original_edits(current, edits)
        if merged is not None:
            return merged
        if bounded:
            return current  # Never retry a line-bounded edit against the whole file.
    for edit in edits:
        if edit['old'] not in current:
            return text
        current = current.replace(edit['old'], edit['new'], -1 if edit.get('replace_all') else 1)
    return current


def _verify_writes(e, feature):
    tl = e.get('tool') or {}
    if (tl.get('kind') != 'write' or config.policy().get(config.STRICT_READONLY_MEMORY_VERIFY) is not True
            or not config.feature(feature)):
        return
    from . import memory, todo
    for p in dict.fromkeys(tl.get('paths', [])):
        if feature == 'memory':
            if Path(p).suffix != '.md' or Path(p).name == 'MEMORY.md' or memory.store_of(p) is None:
                continue
        elif not todo.is_todo_file(p):
            continue
        merged = merged_write_text(p, tl)
        if merged is not None:
            yield p, merged


def memory_verify_readonly(e, ctx):
    from . import front, todo
    errors = []
    for path, text in _verify_writes(e, 'memory'):
        cmd = front.flat(front.parse(text)[0]).get('verify')
        if isinstance(cmd, str) and cmd.strip():
            issue = todo.readonly_verify_issue(cmd)
            if issue:
                errors.append(f'{Path(path).name} — {issue}')
    return '\n'.join(errors)


def todo_verify_readonly_warn(e, ctx):
    from . import todo
    warnings = []
    for path, text in _verify_writes(e, 'todo'):
        for item in todo.parse_lines(path, text.splitlines()):
            cmd = item.get('verify')
            if cmd and shell.is_command(cmd):
                issue = todo.readonly_verify_issue(cmd)
                if issue:
                    warnings.append(f"todo.md:{item['line']} — {issue}")
    return '\n'.join(warnings)


def cmd_of(e):
    tl = e.get('tool') or {}
    return tl.get('command', '') if tl.get('kind') == 'shell' else ''


def extra_path_policies():
    return any(config.policy_paths('delete_extra', 'governance_files_extra'))


def shell_cwd(e):
    workdir = (e.get('tool') or {}).get('workdir')
    return workdir if workdir and extra_path_policies() else e.get('cwd', '')


def extra_reads():
    return tuple(config.policy().get('read_commands_extra') or [])


# ------------------------------------------------------------ never skip commit hooks

COMMIT_VALUE = ('-m', '-F', '-c', '-C', '-t', '--message', '--file', '--author', '--date', '--template', '--fixup',
                '--squash', '--cleanup', '--trailer', '--reuse-message', '--reedit-message')


def commit_skips_hooks(c):
    opts, sub, args = shell.git_parts(c.argv)
    if c.name != 'git':
        return False
    if any(o.startswith('core.hooksPath') for o in opts):
        return True
    if sub == 'config' and any('hookspath' in a.lower() for a in args) and not any(
            a in ('--get', '--get-all', '--get-regexp', '--list', '-l', '--unset', '--unset-all', 'get', 'list', 'unset')
            for a in args):
        return True
    if sub != 'commit':
        return False
    i = 0
    while i < len(args):
        a = args[i]
        if a == '--no-verify':
            return True
        if a in COMMIT_VALUE:
            i += 2
            continue
        if re.fullmatch(r'-[a-zA-Z]+', a):
            for ch in a[1:]:
                if ch == 'n':
                    return True
                if ch in 'mFcCt':
                    break
        i += 1
    return False


def hook_bypass(e, ctx):
    if any(commit_skips_hooks(c) for c in shell.commands(cmd_of(e))):
        return t('rule.hook-bypass')


# ------------------------------------------------------------ no force push

def force_push(e, ctx):
    if shell.force_pushes(cmd_of(e)):
        return t('rule.force-push')


# ------------------------------------------------------------ private keys stay private

KEY = re.compile(r'\.ssh/id_[A-Za-z0-9_-]+(?!\.pub|[\w.-])|\bid_(?:rsa|dsa|ecdsa|ed25519)(?![\w.-])|'
                 r'[\w.-]*(?:private|secret|privkey)[\w.-]*\.(?:pem|key)\b', re.I)
SHOWS = {'cat', 'less', 'more', 'head', 'tail', 'cp', 'scp', 'rsync', 'base64', 'xxd', 'od', 'strings', 'curl', 'nc', 'bat',
         'grep', 'rg', 'awk', 'sed', 'tee', 'mv', 'openssl', 'gpg', 'zip', 'tar'}


def private_key(e, ctx):
    tl = e.get('tool') or {}
    if tl.get('kind') == 'shell':
        for c, here in shell.walk(tl.get('command', ''), shell_cwd(e), contextual=extra_path_policies()):
            if c.name in SHOWS and KEY.search(' '.join(c.argv[1:] + [x for _, x in c.redirects])):
                return t('rule.private-key')
            if ctx.get('registry_unavailable') and any(
                    KEY.search(q) for p in shell.read_paths(c, here)
                    for q in (p, *(shell.absolute(x) for x in shell.glob_paths(p)))):
                return t('rule.private-key')
    if tl.get('kind') == 'read' and any(KEY.search(p) for p in tl.get('paths', [])):
        return t('rule.private-key')


# ------------------------------------------------------------ test exit codes are not swallowed by pipes

NOT_RUNNING = {'pgrep', 'pkill', 'grep', 'rg', 'ps', 'ls', 'cat', 'find', 'echo', 'git', 'which', 'tail', 'head', 'less',
               'sed', 'awk', 'wc', 'sort', 'jq', 'printf'}
FILTERS = {'tail', 'head', 'grep', 'rg', 'less', 'more', 'awk', 'sed', 'cut', 'sort', 'uniq', 'wc'}
RUNS_TEXT = shell.SHELLS | {'ssh', 'eval', 'xargs', 'docker', 'su', 'watch', 'parallel'}  # an argument of theirs is a command line
CTEST_VALUE_OPTIONS = {
    '-C', '--build-config', '-O', '--output-log', '--output-junit', '--preset', '--presets-file',
    '-L', '--label-regex', '-R', '--tests-regex', '-E', '--exclude-regex', '-LE', '--label-exclude',
    '-FA', '--fixture-exclude-any', '-FS', '--fixture-exclude-setup', '-FC', '--fixture-exclude-cleanup',
    '-I', '--tests-information', '--tests-from-file', '--exclude-from-file', '--repeat', '--repeat-until-fail',
    '--test-dir', '--build-dir', '--source-dir', '--resource-spec-file', '--test-load', '--timeout', '--stop-time',
    '--test-output-size-passed', '--test-output-size-failed', '--test-output-truncation', '--max-width', '--no-tests',
    '-D', '--dashboard', '-M', '--test-model', '-T', '--test-action', '-A', '--add-notes', '--group', '--overwrite',
    '--extra-submit', '--http-header', '--submit-index', '--schedule-random-seed', '--interactive-debug-mode',
}
CTEST_EXECUTION_OPTIONS = {
    '--build-and-test', '--build-options', '--test-command', '--script', '--script-new-process', '--script-run',
}
PYTEST_VALUE_OPTIONS = {
    '-k', '-m', '-o', '--override-ini', '-c', '--config-file', '--rootdir', '--junitxml', '--junit-xml',
    '--junit-prefix', '--junitprefix', '--basetemp', '--ignore', '--ignore-glob', '--deselect', '--maxfail',
    '-p', '-r', '-W', '--pythonwarnings', '--capture', '--tb', '--show-capture', '--color', '--code-highlight',
    '--durations', '--durations-min', '--confcutdir', '--import-mode', '--assert', '--pdbcls', '--doctest-glob',
    '--doctest-report', '--last-failed-no-failures', '--lfnf', '--verbosity', '--log-level', '--log-format',
    '--log-date-format', '--log-cli-level', '--log-cli-format', '--log-cli-date-format', '--log-file',
    '--log-file-mode', '--log-file-level', '--log-file-format', '--log-file-date-format', '--log-disable',
    '--log-auto-indent',
}
PYTEST_VALUE_SHORT = {opt[1] for opt in PYTEST_VALUE_OPTIONS if len(opt) == 2}
PYTEST_NAME = re.compile(r'py\.?test(?:-\d+(?:\.\d+)*)?')
UNITTEST_VALUE_OPTIONS = {'-k', '-s', '--start-directory', '-p', '--pattern', '-t', '--top-level-directory'}
UNITTEST_VALUE_SHORT = {opt[1] for opt in UNITTEST_VALUE_OPTIONS if len(opt) == 2}
UNITTEST_HELP_OPTIONS = {'--help', '-h'}
HELP_OPTIONS = UNITTEST_HELP_OPTIONS | {'--version'}
PYTEST_HELP_OPTIONS = HELP_OPTIONS | {'-V'}


def _python_test_args(args):
    """Return interpreter help, the -m module (if any), and the remaining arguments."""
    query = False
    options = iter(args)
    for arg in options:
        if arg == '--check-hash-based-pycs':
            next(options, None)
        elif arg in ('--help-env', '--help-xoptions', '--help-all'):
            continue
        elif arg in HELP_OPTIONS:
            query = True  # keep parsing to distinguish interpreter -c from pytest -c
        elif len(arg) >= 2 and arg.startswith('-') and not arg.startswith('--'):
            for j, flag in enumerate(arg[1:], 1):
                if flag == 'm':
                    module = arg[j + 1:] or next(options, '')
                    return query, module, list(options)
                if flag in 'WX':
                    if j == len(arg) - 1:
                        next(options, None)
                    break
                if flag in 'hV':
                    query = True
                elif flag not in 'uBEIOPRsSvqxdib':
                    return False, None, []  # inline code or unknown interpreter option
        elif arg.startswith('--'):
            return False, None, []
        else:
            return query, None, [arg, *options]  # script and its arguments
    return query, None, []


def _before_separator(producer):
    args = producer.argv[1:]
    return args[:args.index('--')] if '--' in args else args


def _has_inline_option(args):
    return any(a.partition('=')[0] in ('--eval', '--command') or re.match(r'-(?!-).*?[ce]', a) for a in args)


def _wrapped_by_xargs(producer):
    """The shell parser unwraps xargs and can expand env -S into several argv entries."""
    if producer.original == producer.argv:
        return False
    pending = list(reversed(producer.original))
    in_env = False
    while pending:
        if len(pending) == len(producer.argv) and pending[::-1] == producer.argv:
            break  # only inspect the prefix, even when a wrapper argument repeats the tool name
        arg = pending.pop()
        if not arg.startswith('-') and '=' not in arg:
            name = os.path.basename(arg)
            if name == 'xargs':
                return True
            in_env = name == 'env'
        elif not in_env:
            continue
        elif arg in ('-u', '--unset', '-C', '--chdir') and pending:
            pending.pop()
        elif arg in ('-S', '--split-string') and pending:
            pending.extend(reversed(shell.words(pending.pop())))
        elif arg.startswith(('-S', '--split-string=')):
            split = arg[2:] if arg.startswith('-S') else arg.partition('=')[2]
            pending.extend(reversed(shell.words(split)))
    return False


def _test_options(name, args):
    """Options eligible for a query, excluding values and executable CTest invocations."""
    if name == 'ctest':
        values, short = CTEST_VALUE_OPTIONS, ()
    elif name == 'unittest':
        values, short = UNITTEST_VALUE_OPTIONS, UNITTEST_VALUE_SHORT
    else:
        values, short = PYTEST_VALUE_OPTIONS, PYTEST_VALUE_SHORT
    flags = set()
    options = enumerate(args)
    for i, arg in options:
        if arg in values:
            next(options, None)
            continue
        if name == 'ctest':
            # A later script or build option can still run commands after -N or --help.
            if arg.startswith('-S') or arg.partition('=')[0] in CTEST_EXECUTION_OPTIONS:
                return set()
            if arg in ('-j', '--parallel') and i + 1 < len(args) and not args[i + 1].startswith('-'):
                next(options, None)
        elif len(arg) > 2 and arg.startswith('-') and not arg.startswith('--'):
            for j, flag in enumerate(arg[1:], 1):
                if flag in short:
                    if j == len(arg) - 1:
                        next(options, None)
                    break
        flags.add(arg)
    return flags


def _is_test_listing(producer):
    name, args = producer.name, _before_separator(producer)
    if name == 'ctest':
        flags = _test_options(name, args)
        return any(a in ('-N', '--show-only') or a.startswith('--show-only=') for a in flags)
    if re.fullmatch(r'python(?:3(?:\.\d+)?)?', name):
        _, name, args = _python_test_args(args)
    return bool(name and PYTEST_NAME.fullmatch(name) and _test_options(name, args) & {'--collect-only', '--co'})


def _is_help_invocation(producer, tools):
    name, args = producer.name, _before_separator(producer)
    if name in RUNS_TEXT or _wrapped_by_xargs(producer):
        return False
    query = False
    if re.fullmatch(r'python(?:3(?:\.\d+)?)?', name):
        query, name, args = _python_test_args(args)
        if name is None:
            if not args:
                return query
            name, *args = args
    name = os.path.basename(name)
    if PYTEST_NAME.fullmatch(name):
        return query or bool(_test_options(name, args) & PYTEST_HELP_OPTIONS)
    if name == 'unittest':
        return query or bool(_test_options(name, args) & UNITTEST_HELP_OPTIONS)
    if name == 'ctest':
        return query or bool(_test_options(name, args) & HELP_OPTIONS)
    # A tool named only in a wrapper's arguments does not own its help flags.
    if _has_inline_option(args):
        return False
    return query or bool(tools.search(name) and HELP_OPTIONS.intersection(args))


def test_exit(e, ctx):
    cmd = cmd_of(e)
    if not cmd or 'pipefail' in cmd:
        return None
    tools = config.test_tool_regex(config.policy().get('test_tools'))
    for producer, consumer in shell.pipelines(cmd):
        if producer.name in NOT_RUNNING or consumer.name not in FILTERS:
            continue
        words = producer.argv
        if producer.name not in RUNS_TEXT:  # a message handed to a command names a tool without running it
            words = [a for a in words if re.fullmatch(r'[\x21-\x7e]+', a)]
        if tools.search(' '.join(words)) and not (_is_test_listing(producer) or _is_help_invocation(producer, tools)):
            return t('rule.test-exit')


# ------------------------------------------------------------ never edit a running shell script in place

def script_running(p):
    p = store.expand_path(p)
    try:
        out = subprocess.run(['ps', '-axo', 'command='], capture_output=True, text=True, timeout=3).stdout
    except (OSError, subprocess.TimeoutExpired):
        return False
    return any(re.search(rf'(?:^|[\s/]){re.escape(p.name)}(?:\s|$)', line) and 'agent-kit' not in line and
               (str(p) in line or re.match(r'^\S*(?:ba|z|da)?sh\s', line)) for line in out.splitlines())


def running_script(e, ctx):
    tl = e.get('tool') or {}
    targets = []
    if tl.get('kind') == 'write':
        targets = [p for p in tl.get('paths', []) if p.endswith(('.sh', '.bash'))]
    elif tl.get('kind') == 'shell':
        for c in shell.commands(tl.get('command', '')):
            in_place = (c.name == 'sed' and any(a.startswith('-i') or a.startswith('--in-place') for a in c.argv)) or \
                (c.name == 'perl' and any(re.fullmatch(r'-\w*i\S*', a) for a in c.argv))
            if in_place:
                targets += [a for a in c.argv[1:] if a.endswith(('.sh', '.bash'))]
    for p in targets:
        if ctx.get('self_test') and p.endswith('agent-kit-selftest-running.sh'):
            return t('rule.running-script', path=p)
        if script_running(p):
            return t('rule.running-script', path=p)


# ------------------------------------------------------------ what a session may write

def internal_paths():
    """agent-kit's own state and settings: changed only through its commands, at every tier."""
    h = store.home()
    return [str(h / 'state') + '/', str(h / 'config.json'), str(h / '.git') + '/']


def governed_paths(ctx):
    """Files only the governance seat writes (tier 1 and up): the norms, global memory, the policy, rule
    scripts, the seat registry, the governance files, and every other seat's memory and to-dos (each seat
    writes only its own). A project's own AGENTS.md / CLAUDE.md / GEMINI.md belong to that project's sessions."""
    from .memory import seat_key
    h = store.home()
    out = [str(h / 'norms.md'), str(h / 'policy.json'), str(h / 'seats.json'), str(h / 'rules') + '/',
           str(h / 'governance') + '/', str(h / 'global') + '/']
    seats_dir = h / 'seats'
    if seats_dir.exists() and ctx.get('seat'):
        mine = seat_key(ctx['seat'])
        out += [str(p) + '/' for p in seats_dir.iterdir() if p.is_dir() and p.name != mine]
    if reviewer(ctx):
        out = [x for g in out for x in memory_apart(g)]
    from . import seats
    lead = seats.lead_domain(ctx.get('seat', ''), ctx.get('session', ''), ctx.get('registry'))
    domains = h / 'domains'
    if lead:
        out += [str(p) + '/' for p in domains.iterdir() if p.name != lead] if domains.is_dir() else []
    else:
        out.append(str(domains) + '/')
    return out


def reviewer(ctx):
    """The journal seat: it does the daily review and tidies memory (the facts, not the rules)."""
    from . import seats
    return seats.authorize(ctx.get('seat', ''), ctx.get('session', ''), 'review', reg=ctx.get('registry'))


def memory_apart(guarded):
    """A guarded folder as the journal seat sees it: everything in it but the memory store, where only the
    entries that are rules (a trigger or an action) stay guarded."""
    from . import memory
    if not guarded.endswith('/'):
        return [guarded]
    d = Path(guarded)
    store_ = d / 'memory'
    if not store_.is_dir():
        return [guarded]
    out = [str(p) + ('/' if p.is_dir() else '') for p in d.iterdir() if p != store_]
    if memory.is_global(store_):
        out += [str(p) for p in store_.glob('*.md') if memory.triggered(memory.parse(p)[0])]
    return out


def foreign_seat(path, ctx):
    """`path` lies in another window's folder (existing yet or not), else ''."""
    from .memory import seat_key
    root = shell.absolute(store.path('seats'))
    p = shell.absolute(path)
    if not p.startswith(root + '/'):
        return ''
    mine = root + '/' + seat_key(ctx['seat']) if ctx.get('seat') else None
    if reviewer(ctx) and re.match(re.escape(root) + r'/[^/]+/memory(/|$)', p):
        return ''  # the journal seat tidies every window's memory
    return '' if mine and (p == mine or p.startswith(mine + '/')) else p


def under(path, guarded, *, ancestors=False):
    """The guarded entries `path` falls under (an entry ending in / covers everything below it)."""
    rp = shell.absolute(path)
    hits = []
    for g in guarded:
        rg = shell.absolute(g.rstrip('/'))
        if rp == rg or (g.endswith('/') and rp.startswith(rg + '/')) or (
                ancestors and rp and rg.startswith(rp.rstrip('/') + '/')):
            hits.append(g)
    return hits


def governance_extra_paths():
    """Resolve literal entries and the fixed prefix of each policy glob."""
    paths, patterns = set(), set()
    for entry in config.policy_paths('governance_files_extra'):
        parts = Path(entry).parts
        split = next((i for i, part in enumerate(parts) if wildcards.has_magic(part)), len(parts))
        prefix = Path(shell.resolve_path(Path(*parts[:split])))
        if split == len(parts):
            paths.update((prefix, Path(shell.resolve_entry(entry))))
        else:
            patterns.add(str(prefix.joinpath(*parts[split:])))
            glob = os.path.join(wildcards.escape(str(prefix)), *parts[split:])
            # Existing wildcard matches may be symlinks to files or directories elsewhere.
            paths.update(Path(shell.resolve_path(p)) for p in wildcards.expand(glob))
    return (paths, patterns) if paths or patterns else ()


def governance_extra_hit(path, extra, *, descendants=False):
    """Check the written entry and, for subtree operations, paths below it."""
    if not path:
        return ''
    paths, patterns = extra
    targets = dict.fromkeys((Path(shell.absolute(path)), Path(getattr(path, 'entry', path))))
    for target in targets:
        if any(parent in paths or any(parent.match(pattern) for pattern in patterns)
               for parent in (target, *target.parents)):
            return str(target)
        if descendants and (any(p.is_relative_to(target) for p in paths) or any(
                target.match(str(parent)) for pattern in patterns for parent in Path(pattern).parents)):
            return str(target)
    return ''


def governance_shell_hits(c, here, extra, sure, named):
    redirects = shell.redirect_targets(c, here)
    if c.name == 'git':
        exact = [*sure, *redirects]
        subtrees = shell.git_worktree_targets(c, here)
    elif c.name in ('mkdir', 'touch'):
        exact, subtrees = sure, []
    else:
        writes = shell.transfer_targets(c, here)
        exact = redirects
        subtrees = writes if writes is not None else sure
    if c.name == 'find':
        named = []  # find_effects keeps traversal and read-only exec arguments as inputs
    return [hit for paths, descendants in (([*exact, *named], False), (subtrees, True))
            for path in paths for target in (path, *shell.glob_paths(path))
            if (hit := governance_extra_hit(target, extra, descendants=descendants))]


def shell_touches(cmd, guarded, cwd, skip=None, also=None, extra=()):
    """Guarded paths named by a simple command that is not read-only. `skip(c)` exempts a command's words (an
    agent-kit command writes through its own checks), never its redirections or substitutions. `also(path)`
    adds a guard that is not a list of paths (another window's folder, created or not)."""
    hits = []
    for c, here in shell.walk(cmd, cwd, contextual=bool(extra) or extra_path_policies()):
        if shell.simple_read_only(c, extra_reads()):
            continue
        skipped = skip and skip(c) and not c.opaque
        if skipped:
            sure, named = shell.redirect_targets(c, here), []
        else:
            sure, named = shell.touched(c, here)
        for p in [*sure, *named]:
            hits += under(p, guarded) + ([also(p)] if also and also(p) else [])
        if c.name != 'git':
            for p in sure:
                hits += under(p, guarded, ancestors=True)
                for expanded in shell.glob_paths(p):
                    hits += under(expanded, guarded, ancestors=True)
        if extra and not c.remote:
            writes, mentioned = (sure, named) if skipped else shell.touched(c, here, extended=True)
            hits += governance_shell_hits(c, here, extra, writes, mentioned)
        if skipped or (c.name in shell.KNOWN_ARGS and not c.opaque) or \
                shell.python_reads_only(c) or shell.python_writes_known(c):
            continue  # the paths such a command changes are known: a path it only reads or quotes is fine
        h, text = str(store.home()), c.code_text
        for g in guarded:  # a guarded path written with ~ or $HOME inside quotes or a script
            short = g.rstrip('/').replace(str(Path.home()), '~')
            if g.rstrip('/') in text or (short != g.rstrip('/') and short in text) or \
                    (g.startswith(h) and g.rstrip('/').replace(h, '$AGENT_KIT_HOME') in text):
                hits.append(g)
    return list(dict.fromkeys(hits))


def agent_kit_sub(c):
    return [a for a in c.argv[1:] if not a.startswith('-')][:2] if c.name == 'agent-kit' else []


GOVERNANCE_CMDS = {('seat', 'admit'), ('seat', 'drop'), ('seat', 'rename'), ('seat', 'duty'), ('seat', 'governance'), ('seat', 'approve'),
                   ('seat', 'new'), ('seat', 'move'), ('seat', 'demote'), ('seat', 'flatten'),
                   ('inbox', 'close'), ('inbox', 'escalate'), ('grant',), ('norms', 'render'), ('error', 'classify'),
                   ('import-memory',), ('tell',), ('dispatch',), ('transcript',), ('memory', 'promote'), ('memory', 'confirm'),
                   ('memory', 'reject'), ('todo', 'assign'), ('todo', 'approve'), ('todo', 'revoke'), ('rules', 'try'), ('init',),
                   ('uninstall',), ('refresh-claude-hooks',), ('daily',)}
WORK_CMDS = {('propose',), ('error', 'report'), ('seat', 'propose-duty'), ('status',), ('doctor',),
             ('activity',), ('watch',), ('journal',), ('org',)}


def delegated_cmd(c, ctx):
    if ctx.get('ephemeral'):
        return False
    from . import cli, govern, seats
    actor = ctx.get('seat', ''), ctx.get('session', '')
    reg = ctx.get('registry')
    sub = agent_kit_sub(c)
    words = [a for a in c.argv[1:] if not a.startswith('-')]
    if sub == ['memory', 'promote']:
        return reviewer(ctx)
    if sub in (['memory', 'confirm'], ['memory', 'reject']):
        return bool(seats.lead_domain(*actor, reg=reg))
    if sub == ['rules', 'try']:
        return bool(seats.domain(*actor, reg=reg))
    if sub[:1] == ['transcript'] and len(words) > 1:
        return seats.authorize(*actor, 'history_target', cli.resolve_seat(words[1], reg=reg), reg=reg)
    if sub in (['inbox', 'close'], ['inbox', 'escalate']) and len(words) > 2:
        action = 'inbox_handle' if sub[1] == 'close' else 'inbox_escalate'
        return any(x['id'] == words[2] and govern.allowed(actor, x, action, reg) for x in govern.inbox()['items'])
    if sub == ['error', 'classify'] and len(words) > 2:
        return govern.error_visible(actor, words[2], 'inbox_handle')
    if sub[:1] in (['tell'], ['dispatch']):
        value_flags = {'--trigger', '--cwd', '--harness', '--poll', '--max-seconds', '--reply-to'}
        pos = []
        status = False
        launch_override = False
        args = iter(c.argv[c.argv.index(sub[0], 1) + 1:])
        for arg in args:
            if arg == '--':
                pos.extend(args)
                break
            flag, equals, _ = arg.partition('=')
            if flag in value_flags:
                if flag in ('--cwd', '--harness'):
                    launch_override = True
                if not equals and next(args, '--').startswith('--'):
                    return False
            elif sub[0] == 'dispatch' and flag in ('--drain', '--watch-queue'):
                return False
            elif sub[0] == 'dispatch' and flag == '--status':
                status = True
            elif arg.startswith('-') and arg != '-':
                # Reject unknown options, including argparse abbreviations of queue controls.
                if arg not in ('--now', '--no-open', '--json'):
                    return False
            else:
                pos.append(arg)
        if status and not launch_override:
            return bool(seats.lead_domain(*actor, reg=reg))
        if pos:
            action = 'manage_child' if launch_override else 'tell'
            return seats.authorize(*actor, action, cli.resolve_seat(pos[0], reg=reg), reg=reg)
        return False
    if sub == ['todo', 'assign'] and len(words) > 2:
        return seats.authorize(*actor, 'assign', cli.resolve_seat(words[2], reg=reg), reg=reg)
    if sub in (['seat', 'admit'], ['seat', 'new'], ['seat', 'duty']) and len(words) > 2 and '--lead' not in c.argv:
        target = ('name:' + words[2].removeprefix('name:') if sub[1] == 'new' else cli.resolve_seat(words[2], reg=reg))
        return seats.authorize(*actor, 'manage_child' if sub[1] == 'duty' else 'admit_child', target, reg=reg)
    return False


def _is_help_only(c):
    if c.opaque or shell.redirect_targets(c):
        return False
    for arg in c.argv[1:]:
        if arg == '--':
            return False
        if arg in ('-h', '--help'):
            return True
    return False


def governance_cmd(c):
    sub = agent_kit_sub(c)
    if not sub or _is_help_only(c):
        return ''
    if tuple(sub[:1]) in GOVERNANCE_CMDS or tuple(sub[:2]) in GOVERNANCE_CMDS:
        return 'agent-kit ' + ' '.join(sub)
    if sub[0] in ('off', 'on') and '--all' in c.argv:
        return f'agent-kit {sub[0]} --all'
    return ''


def internal_files(e, ctx):
    tl = e.get('tool') or {}
    guarded = internal_paths()
    if tl.get('kind') == 'write':
        hits = [g for p in tl.get('paths', []) for g in under(p, guarded, ancestors=True)]
    elif tl.get('kind') == 'shell':
        hits = shell_touches(tl.get('command', ''), guarded, shell_cwd(e), skip=lambda c: c.name == 'agent-kit')
        from . import cli, seats
        actor = ctx.get('seat', ''), ctx.get('session', '')
        l1 = seats.authorize(*actor, 'hierarchy', reg=ctx.get('registry'))
        identity = set(cli.AGENT_ENV) | {'AGENT_KIT_SEAT', 'AGENT_KIT_HOME', 'AGENT_KIT_PYTHON'}
        changed_env = False
        for c, here in shell.walk(tl.get('command', ''), shell_cwd(e), contextual=extra_path_policies()):
            if c.remote:
                continue
            if c.name == 'git' and not shell.git_read_only(c.argv) and any(
                    under(p, [str(store.home()) + '/']) for p in shell.git_locations(c, here)):
                if not l1:
                    hits.append(str(store.home()))
            if not l1:
                changed_env = changed_env or shell.changes_environment(c, identity)
                if c.name == 'agent-kit' and (changed_env or c.argv[1:2] == ['hook']):
                    hits.append(str(store.state('sessions')))
    else:
        return None
    if hits:
        return t('rule.internal-files', path=hits[0])


def governance_files(e, ctx):
    if ctx.get('governance') and ctx.get('tier', 0) >= 1:
        return None
    if ctx.get('tier', 0) < 1:
        return scoped_reads(e, ctx)
    tl = e.get('tool') or {}
    gov = governed_paths(ctx)
    extra = governance_extra_paths() if tl.get('kind') in ('write', 'shell') else ()

    def foreign(path):
        return foreign_seat(path, ctx) or foreign_domain(path, ctx)

    if tl.get('kind') == 'write':
        hits = [g for p in tl.get('paths', []) for g in under(p, gov) + [foreign(p)] if g]
        if extra:
            hits += [hit for p in tl.get('paths', [])
                     if (hit := governance_extra_hit(p, extra, descendants=bool(tl.get('delete_only'))))]
        if not hits and reviewer(ctx) and re.search(r'^\s*(?:when|action)\s*:', tl.get('text', ''), re.M):
            from . import memory  # a new rule is governance's to land
            hits = [p for p in tl.get('paths', []) if memory.store_of(p) is not None and memory.is_global(memory.store_of(p))]
    elif tl.get('kind') == 'shell':
        for c in shell.commands(tl.get('command', '')):
            name = governance_cmd(c)
            if name and not delegated_cmd(c, ctx):
                return t('rule.governance-cli', cmd=name)
        hits = shell_touches(tl.get('command', ''), gov, shell_cwd(e), skip=lambda c: c.name == 'agent-kit',
                             also=foreign, extra=extra)
    else:
        hits = []
    if hits:
        return t('rule.governance-files-extra' if extra else 'rule.governance-files', path=hits[0])
    return scoped_reads(e, ctx)


def foreign_domain(path, ctx):
    from . import memory, seats
    root = store.home().resolve() / 'domains'
    actual = Path(shell.absolute(path))
    # Check both spellings so a symlink can't turn a write to another store into a domain write.
    lexical = Path(os.path.abspath(store.expand_path(path)))
    if not (actual.is_relative_to(root) or lexical.is_relative_to(store.path('domains').absolute())):
        return ''
    dom = memory.domain_of(path)
    actor = ctx.get('seat', ''), ctx.get('session', '')
    if dom and seats.authorize(*actor, 'domain_write', dom, reg=ctx.get('registry')):
        home = root / dom
        if lexical.is_relative_to(store.path('domains').absolute()) and not lexical.is_relative_to(
                store.path('domains', dom).absolute()):
            return str(path)
        if actual in (home, home / 'norms.md') or actual.is_relative_to(home / 'memory'):
            return ''
    return str(path)


def escaping_link(root):
    """Find a recursive read that would leave the managed subtree through a symlink."""
    for parent, dirs, files in os.walk(root, followlinks=False):
        for name in [*dirs, *files]:
            link = Path(parent, name)
            if link.is_symlink() and not Path(shell.absolute(link)).is_relative_to(root):
                return str(link)
    return ''


def scoped_reads(e, ctx):
    from . import govern, memory, seats, todo, transcripts
    reg = ctx.get('registry')
    reg = seats.registry() if reg is None else reg
    domain_mode = seats.has_domains(reg)
    recovery = ctx.get('registry_unavailable')
    actor = ctx.get('seat', ''), ctx.get('session', '')
    privileged = seats.authorize(*actor, 'hierarchy', reg=reg) or reviewer(ctx)
    tl = e.get('tool') or {}
    paths = tl.get('paths', []) if tl.get('kind') == 'read' else []
    search_tool = tl.get('kind') == 'read' and re.search(r'grep|glob|find|search', tl.get('name', ''), re.I)
    searches = list(paths or [shell.absolute('.', e.get('cwd', ''))]) if search_tool else []
    link_searches = []
    if tl.get('kind') == 'shell':
        for c, here in shell.walk(tl.get('command', ''), shell_cwd(e), contextual=extra_path_policies()):
            if c.remote:
                continue
            if not c.opaque and agent_kit_sub(c) == ['inbox', 'close'] and delegated_cmd(c, ctx):
                # CLI checks --left as evidence. Redirections and separate commands still go through the hook.
                paths.extend(shell.absolute(p, here) for _, p in c.redirects)
                continue
            if c.name == 'git':
                locations = shell.git_locations(c, here)
                _, sub, args = shell.git_parts(c.argv)
                registry_log = recovery and sub == 'log' and args == ['--oneline', '--', seats.REGISTRY]
                reads_history = sub in ('show', 'diff', 'log', 'grep', 'blame', 'cat-file', 'archive',
                                        'format-patch', 'shortlog') or (sub == 'stash' and args[:1] == ['show'])
                if not privileged and not registry_log and reads_history and any(
                        under(p, [str(store.home()) + '/']) for p in locations):
                    return t('rule.governance-files', path=store.home())
                here = locations[0]
            named = shell.read_paths(c, here)
            paths.extend(named)
            if shell.recursive_reader(c):
                roots = shell.search_roots(c, here, named)
                searches.extend(roots)
                if shell.recursive_follows_links(c):
                    link_searches.extend(roots)
    protected = [str(store.path(*govern.INBOX)), str(store.path('governance', 'blocks.jsonl'))]
    domains_root, seats_root = (store.path(part).resolve() for part in ('domains', 'seats'))
    if recovery:
        protected.extend([str(domains_root) + '/', str(seats_root) + '/'])
    child_todos = {todo.file_of(s, create=False).absolute() for s in reg['seats']
                   if s != actor[0] and seats.authorize(*actor, 'todo_read', s, reg=reg)}
    allowed_todos = {str(seats_root / p.parent.name / p.name) for p in child_todos}
    if not privileged:
        patterns = [pattern for p in paths if (pattern := shell.path_glob(p))]
        for file in [*map(shell.absolute, protected), str(domains_root), str(seats_root)]:
            if any(parent and Path(file).is_relative_to(parent) for parent in searches) or any(
                    wildcards.matches(file, pattern, case_sensitive=True) for pattern in patterns):
                return t('rule.governance-files', path=file)
    history = [str(store.state(name)) + '/' for name in ('journal', 'sessions')]
    history += [str(store.state(name)) for name in ('daily.json', 'activity.jsonl')]
    history += [str(store.path('governance', 'digests')) + '/', str(store.path(*govern.ERRORS))]
    transcript_paths = {}
    named = paths + searches
    for p in dict.fromkeys(named + [shell.absolute(q) for p in named for q in shell.glob_paths(p)]):
        if not privileged:
            target = Path(p)
            if under(p, protected) or target in (domains_root, seats_root):
                return t('rule.governance-files', path=p)
            if target.is_relative_to(domains_root):
                dom = memory.domain_of(p)
                if not dom or not seats.authorize(*actor, 'domain_read', dom, reg=reg):
                    return t('rule.governance-files', path=p)
            if foreign_seat(p, ctx) and p not in allowed_todos:
                return t('rule.governance-files', path=p)
        if not (domain_mode or recovery):
            continue
        if not privileged and under(p, history):
            return t('rule.governance-files', path=p)
        if Path(p).suffix == '.jsonl':
            if not transcript_paths:
                transcript_paths = transcripts.known_paths()
            for s in transcript_paths.get(shell.absolute(p), ()):
                if not transcripts.readable_session(s, actor, reg):
                    return t('rule.governance-files', path=p)
    if not privileged:
        link_roots = {Path(shell.absolute(q)) for p in link_searches for q in (p, *shell.glob_paths(p))}
        for root in link_roots:
            if recovery or root.is_relative_to(domains_root) or root.is_relative_to(seats_root):
                link = escaping_link(root)
                if link:
                    return t('rule.governance-files', path=link)
    return None


# ------------------------------------------------------------ a seat stays inside the scope it was registered with

SAFE_SESSION_ID = re.compile(r'^[A-Za-z0-9_-]+$')


def _antigravity_brain_roots(env=None):
    """Candidate Antigravity brain directories without requiring scratch/ to exist beforehand."""
    env = os.environ if env is None else env
    roots = []
    seen = set()

    def add(p):
        try:
            resolved = store.expand_path(p)
        except OSError:
            return
        key = str(resolved)
        if key not in seen:
            seen.add(key)
            roots.append(resolved)

    app_dir = (env.get('ANTIGRAVITY_APP_DATA_DIR') or '').strip()
    if app_dir:
        add(Path(app_dir) / 'brain')
    home = Path.home()
    add(home / '.gemini' / 'antigravity-cli' / 'brain')
    add(home / '.gemini' / 'antigravity' / 'brain')
    return roots


def _antigravity_session_ids(ctx):
    if not isinstance(ctx, dict) or ctx.get('harness') != 'antigravity':
        return []
    sid = ctx.get('session')
    if not isinstance(sid, str) or not SAFE_SESSION_ID.fullmatch(sid):
        return []
    ids = [sid]
    if ctx.get('is_subagent'):
        aid = ctx.get('agent_id')
        if isinstance(aid, str) and aid != sid and SAFE_SESSION_ID.fullmatch(aid):
            ids.append(aid)
    return ids


def antigravity_scratch_dirs(ctx, *, env=None):
    """Dynamic per-session Antigravity scratch/ allowlist (never added to static scope_temp).

    Enforces 3 hard constraints:
    1. Only harness == 'antigravity' with session ID strictly matching ^[A-Za-z0-9_-]+$.
    2. Only <brain_root>/<sid>/scratch/ (never <brain_root>/<sid>/ root, protecting logs).
    3. When is_subagent and agent_id matches ^[A-Za-z0-9_-]+$, also allows <brain_root>/<agent_id>/scratch/.
    """
    ids = _antigravity_session_ids(ctx)
    if not ids:
        return []
    out = []
    for root in _antigravity_brain_roots(env=env):
        for ident in ids:
            base = root / ident
            scratch = base / 'scratch'
            if base.is_symlink() or scratch.is_symlink():
                continue
            out.append(str(scratch) + '/')
    return out


def _is_antigravity_session_artifact(path, ctx, *, cwd='', env=None):
    """Allow a direct, visible file without granting the session tree or marking it temporary."""
    ids = _antigravity_session_ids(ctx)
    if not ids or not path:
        return False
    # Only shell operands carry glob syntax. A literal app directory may contain brackets.
    if isinstance(path, shell.ShellPath) and path.pattern:
        return False
    if isinstance(path, shell.ShellWord) and path.first_glob() is not None:
        return False
    separators = ('/', os.sep)
    if isinstance(path, shell.ShellPath):
        raw_target = str(path)
        raw_entry = getattr(path, 'entry', raw_target)
        if not raw_target or not raw_entry or raw_target.endswith(separators) or str(raw_entry).endswith(separators):
            return False
        target, entry = Path(raw_target), Path(raw_entry)
    else:
        raw = str(path)
        if not raw or raw.endswith(separators):
            return False
        expanded = shell.expand_variables(os.path.expanduser(raw), os.environ if env is None else env)
        if not expanded or expanded.endswith(separators) or shell.VARIABLE.search(expanded):
            return False
        if not os.path.isabs(expanded):
            expanded = os.path.join(cwd or os.getcwd(), expanded)
        target = Path(shell.resolve_path(expanded))
        entry = Path(shell.resolve_entry(expanded))

    if entry != target or entry.is_symlink() or target.is_symlink() or entry.is_dir() or target.is_dir():
        return False
    name = entry.name
    if not name or name.startswith('.') or wildcards.has_magic(name) or wildcards.has_magic(target.name):
        return False
    for root in _antigravity_brain_roots(env=env):
        if root.is_symlink():
            continue
        root_real = Path(shell.resolve_path(root))
        for ident in ids:
            base = root / ident
            if base.is_symlink():
                continue
            base_real = Path(shell.resolve_path(base))
            if base_real != root_real / ident or base_real.is_symlink():
                continue
            if entry.parent == base_real and target.parent == base_real:
                return True
    return False


def scope_allowed(ctx):
    """Always writable besides the scope: the seat's own agent-kit folder, temporary directories, devices."""
    from . import memory
    out = [str(memory.seat_home(ctx['seat'])) + '/', '/dev/']
    if reviewer(ctx):
        out += [str(d) + '/' for d in memory.all_stores()]  # which entries it may change there: governance_files
    if ctx.get('domain'):
        from . import seats
        domain = ctx['domain']
        if seats.authorize(ctx['seat'], ctx['session'], 'domain_write', domain, reg=ctx.get('registry')):
            out.extend([str(memory.domain_home(domain)), str(memory.domain_dir(domain)) + '/',
                        str(memory.domain_norms_file(domain))])
    out.extend(x.rstrip('/') + '/' for x in config.policy_paths('scope_temp', 'scope_extra'))
    out.extend(antigravity_scratch_dirs(ctx))
    return out


BUILDERS = {'cmake': ('-B', '--build'), 'ninja': ('-C',), 'make': ('-C',), 'gmake': ('-C',), 'cargo': ('--manifest-path',),
            'go': (), 'npm': ('--prefix',), 'pnpm': ('--dir', '-C'), 'yarn': ('--cwd',), 'uv': ('--directory',), 'pip': (),
            'pip3': ()}


def scope_targets(c, here, *, extended=False):
    """(where a command certainly writes, the paths it names and may write), as the scope check sees it.
    agent-kit and agy-ask write only their own state, ssh only through a redirection here; codex-task writes
    where a work run is pointed (a read-only run, a review or a Gemini run writes nothing)."""
    if c.parsed_script and c.original[0] == c.argv[0] and (extended or (c.frame and c.frame.in_substitution)):
        return shell.redirect_targets(c, here), []  # the script's commands are checked in their own shell
    if c.name in ('agent-kit', 'agy-ask', 'ssh') or c.name in (config.policy().get('remote_commands') or []):
        return shell.redirect_targets(c, here), []  # ssh and the like run their words over there; here only a redirection writes
    if c.name in BUILDERS:  # a build writes its build directory: -B / -C, else where it runs
        a = c.argv[1:]
        dirs = [a[i + 1] for i, x in enumerate(a[:-1]) if x in BUILDERS[c.name]]
        return [shell.absolute(d, here) for d in dirs or ['.']] + shell.redirect_targets(c, here), []
    if c.name == 'codex-task':
        a = c.argv[1:]
        if a[:1] == ['start'] and not ({'--readonly', 'review', 'gemini'} & set(a)) and '--cwd' in a[:-1]:
            return [shell.absolute(a[a.index('--cwd') + 1], here)] + shell.redirect_targets(c, here), []
        return shell.redirect_targets(c, here), []
    sure, named = shell.touched(c, here, extended=extended)
    if c.name == '7z' and len(c.argv) > 1 and c.argv[1] in ('x', 'e'):
        # The generic path scanner treats -o<directory> as a relative path including the -o.
        for arg in c.argv[2:]:
            if arg == '--':
                break
            if arg.startswith('-o') and len(arg) > 2:
                sure.append(shell.absolute(arg[2:], here))
    return sure, named


def _shell_allows_artifact_file(c, here):
    """Exclude directory and link operations even when their destination does not exist yet."""
    if c.name in ('mkdir', 'rmdir', 'ln', 'tar', 'bsdtar', 'gtar', 'unzip', '7z', 'rsync', 'git'):
        return False
    if c.name not in ('install', 'cp', 'mv', 'rm'):
        return True

    args = c.argv[1:]
    before_end = args[:args.index('--')] if '--' in args else args
    options = {arg for arg in before_end if arg.startswith('-')}
    short = {flag for arg in options if not arg.startswith('--') for flag in arg[1:]}
    if c.name == 'install':
        return 'd' not in short and '--directory' not in options
    if c.name == 'rm':
        return short.isdisjoint('rRd') and options.isdisjoint(('--recursive', '--dir'))
    if c.name == 'cp':
        if short & {'r', 'R', 'a', 's'} or options & {'--recursive', '--archive', '--symbolic-link'}:
            return False
    sources = shell.path_operands(args)[:-1]
    return not any(src.endswith(('/', os.sep)) or Path(shell.absolute(src, here)).is_dir() for src in sources)


def seat_scope(e, ctx):
    from . import seats
    if ctx.get('tier', 0) < 1 or not ctx.get('seat'):
        return None
    if ctx.get('governance') and not seats.scope(ctx['seat']):
        return None  # governance with no scope registered writes anywhere; with one it keeps to it like any window
    scope, reads, mapped = seats.effective_scope(ctx['seat'], ctx.get('registry'))
    if scope is None:
        return None  # no scope registered: no scope check
    allowed = scope_allowed(ctx)
    # inputs: a program whose arguments are not known may name a path there (it reads it); a write that is
    # certain (a redirection, cp, rm, tee, an archive unpacked, python opening for writing, the write tools) may not
    roots = [s.rstrip('/') + '/' for s in scope]
    inputs = [s.rstrip('/') + '/' for s in reads]
    business = []
    if mapped:
        reg = ctx.get('registry') or seats.registry()
        registered_roots = {seats.scope_path(p) for v in reg['seats'].values() for p in v.get('scope', [])}
        business = [str(p).rstrip('/') + '/' for p in registered_roots if seats._business_path(p)]
    tree = seats.worktree_root(shell_cwd(e))
    if not mapped and tree and shell.absolute(seats.project_root(tree)) in [shell.absolute(x) for x in scope]:
        roots.append(tree.rstrip('/') + '/')  # a linked worktree of a repository in scope

    def scoped(path, dirs):
        return under(seats.scope_path(path) if mapped else path, dirs)

    def writable(path, *, allow_artifact=True):
        if scoped(path, roots):
            return True
        if not under(path, allowed):
            if not allow_artifact or not _is_antigravity_session_artifact(path, ctx, cwd=shell_cwd(e)):
                return False
        # A checkout under the system temp directory is still business scope.
        return not scoped(path, business)

    readonly = seats.scope_readonly(ctx['seat'], ctx.get('registry'))
    configured = [] if readonly else list(config.policy_paths('delete_extra'))
    delete_roots = {Path(shell.resolve_path(p)) for p in configured}
    protected_roots = delete_roots | {Path(shell.resolve_entry(p)) for p in configured}

    def removable(path):
        target = Path(path)
        entry = Path(getattr(path, 'entry', path))
        if not any(root in target.parents and root in entry.parents for root in delete_roots):
            return False
        if any(root.is_relative_to(target) or root.is_relative_to(entry) for root in protected_roots):
            return False
        pattern = shell.path_glob(path)
        return not pattern or not any(
            parent.parent == entry.parent and wildcards.matches(str(parent), pattern, case_sensitive=True)
            for root in protected_roots for parent in (root, *root.parents))

    tl = e.get('tool') or {}
    if tl.get('kind') == 'write':
        outside = [p for p in tl.get('paths', [])
                   if not writable(p) and not (tl.get('delete_only') and removable(p))]
    elif tl.get('kind') == 'shell':
        outside = []
        extended = bool(delete_roots) or extra_path_policies()
        session_artifacts = bool(_antigravity_session_ids(ctx))
        for c, here in shell.walk(tl.get('command', ''), shell_cwd(e), contextual=extended):
            if c.remote:
                continue  # a path on another machine is not in this machine's scope
            if c.incomplete:
                return t('rule.seat-scope-unknown')
            if shell.simple_read_only(c, extra_reads()):
                continue
            if c.uncertain_expansion:
                return t('rule.seat-scope-unknown')
            # An uncertain host directory is only an estimate. Absolute targets
            # remain checkable, but a substitution cannot rely on that estimate.
            if not c.cwd_known and c.frame and c.frame.in_substitution:
                if any(shell.SUBST in target for _, target in c.redirects):
                    return t('rule.seat-scope-unknown')
                if (any(shell.SUBST in word for word in c.argv) and
                        not (c.name in shell.READ_COMMANDS and shell.read_only_arguments(c))):
                    return t('rule.seat-scope-unknown')
                here = shell.ShellPath(here, None, cwd_known=False)
            can_artifact = session_artifacts and _shell_allows_artifact_file(c, here)
            # Preserve directory syntax per operand before absolute() drops trailing slashes.
            dir_marked = set()
            if can_artifact:
                words = c.argv[1:] + [target for _, target in c.redirects]
                dir_marked = {shell.absolute(word, here) for word in words if word.endswith(('/', os.sep))}

            def shell_writable(path):
                return writable(path, allow_artifact=can_artifact and str(path) not in dir_marked)

            removal = shell.removal_targets(c, here) if delete_roots else None
            if removal is None:
                sure, named = scope_targets(c, here, extended=extended)
            else:
                deletes, sure = removal
                named = []
                outside += [p for path in deletes for p in (path, *shell.glob_paths(path))
                            if not shell_writable(p) and not removable(p)]
            if any(not getattr(path, 'cwd_known', True) for path in sure + named):
                return t('rule.seat-scope-unknown')
            outside += [p for path in sure for p in (path, *shell.glob_paths(path)) if p and not shell_writable(p)]
            outside += [p for path in named for p in (path, *shell.glob_paths(path))
                        if p and not shell_writable(p) and not scoped(p, inputs)]
    else:
        return None
    if outside:
        return t('rule.seat-scope', path=outside[0], scope=', '.join(scope) or t('rule.readonly-scope'))


# ------------------------------------------------------------ strict tier: read-only until admitted

def strict_readonly(e, ctx):
    from . import seats
    reg = ctx.get('registry')
    invalid = getattr(reg, 'invalid_imports', ())
    seat = ctx.get('seat', '')
    parent = reg['seats'].get(seat, {}).get('parent_domain') if invalid else ''
    invalid_scope = seat in invalid or bool(parent and seats.lead_of(parent, reg) in invalid)
    if not invalid_scope and (ctx.get('tier', 0) < 2 or ctx.get('registered', True)):
        return None
    message = 'rule.invalid-seat-import' if invalid_scope else 'rule.strict-readonly'
    tl = e.get('tool') or {}
    if tl.get('kind') == 'write':
        return t(message)
    if tl.get('kind') != 'shell':
        return None  # reading, asking the user, messaging, searching: all allowed
    for c in shell.commands(tl.get('command', '')):
        sub = tuple(agent_kit_sub(c))
        if shell.simple_read_only(c, extra_reads()):
            continue
        if (sub[:1] in WORK_CMDS or sub[:2] in WORK_CMDS) and not c.opaque and not shell.redirect_targets(c, ''):
            continue
        return t(message)
    return None


# ------------------------------------------------------------ send diagrams as images

DIAGRAM_RULE = 'AK-diagram-as-image'
DIAGRAM_HTML_MAX_BYTES = 512 * 1024
PAGE_REQUEST_CLAUSE = re.compile(
    r'([。！？!?，,；;\n]|(?<=\.)\s+|\s+(?=(?:but|instead|actually)\s+)|(?=而是|还是直接))', re.I)
PAGE_REQUEST_NEGATION = re.compile(
    r'不要|不用|无需|不必|别(?:做|制|生|创|构|发|用|转|改|把|给)|禁止|避免|不(?:做|制作|发布|输出|导出)'
    r'|\b(?:no|not|never|avoid|without|don[\'’]t)\b', re.I)
PAGE_REQUEST_TOPIC = re.compile(r'怎么|如何|怎样|\bhow\s+to\b', re.I)
PAGE_REQUEST_CORRECTION = re.compile(r'^\s*(?:而是|还是|改为|改成|请|(?:but|actually|instead|rather|please)\b)', re.I)
SVG_DIMENSION = re.compile(r'(\d+(?:\.\d+)?|\.\d+)(px|em|rem)?', re.I)
SVG_MIN_AREA = 64 * 64
METRIC_SECTION = re.compile(r'(?:^|\s)(?:kpis?|metrics?|stats?)(?:[-_](?:cards?|grid|row|panel|summary))?(?=\s|$)', re.I)


def requests_diagram_page(prompt, page_patterns, image_patterns):
    """Take the last explicit delivery instruction, with page requests as the opt-out."""
    parts = PAGE_REQUEST_CLAUSE.split(prompt)
    for i in range(len(parts) - 1, -1, -2):
        clause = parts[i]
        if i >= 2 and parts[i - 1] in ('，', ',') and not PAGE_REQUEST_CORRECTION.match(clause):
            previous = parts[i - 2].strip()
            if previous in ('不', '别') or PAGE_REQUEST_NEGATION.fullmatch(previous):
                continue
        latest = None
        for is_page, patterns in ((True, page_patterns), (False, image_patterns)):
            for pattern in patterns:
                for match in re.finditer(pattern, clause, re.I):
                    negation = PAGE_REQUEST_NEGATION.search(clause, 0, match.end())
                    if negation and negation.start() < match.start():
                        continue
                    if PAGE_REQUEST_TOPIC.search(clause, 0, match.start()):
                        continue
                    if latest is None or match.start() >= latest[0]:
                        latest = (match.start(), is_page)
        if latest is not None:
            return latest[1]
    return False


def prominent_svg(attrs):
    if attrs.get('aria-hidden') == 'true' or 'icon' in (attrs.get('class') or '').lower().split():
        return False
    style = (attrs.get('style') or '').lower()
    attrs.update(re.findall(r'(?:^|;)\s*(width|height)\s*:\s*([^;]+)', style))
    dimensions = []
    for axis in ('width', 'height'):
        match = SVG_DIMENSION.fullmatch((attrs.get(axis) or '').strip())
        if match:
            dimensions.append(float(match[1]) * (16 if match[2] in ('em', 'rem') else 1))
    # The viewBox defines coordinates, not rendered size. An unsized SVG can fill
    # the page. One declared length gives a square estimate when its other axis is unknown.
    if not dimensions:
        return True
    return dimensions[0] * dimensions[-1] >= SVG_MIN_AREA


class DiagramHTML(HTMLParser):
    """Find a standalone drawing and measure the text around it."""

    ignored = {'head', 'script', 'style', 'title', 'desc', 'template', 'defs', 'symbol'}
    icon_containers = {'button', 'label', 'small', 'summary'}
    text_blocks = {'article', 'aside', 'blockquote', 'br', 'dd', 'div', 'dt', 'figcaption', 'footer', 'h1', 'h2',
                   'h3', 'h4', 'h5', 'h6', 'header', 'li', 'main', 'p', 'pre', 'section', 'td', 'th'}
    graphics = {'circle', 'ellipse', 'foreignobject', 'image', 'line', 'path', 'polygon', 'polyline', 'rect', 'text', 'use'}

    def __init__(self):
        super().__init__()
        self.in_body = True
        self.skipped = []
        self.icon_context = []
        self.has_graphics = self.prominent = self.block_has_text = self.metric_section = False
        self.svg_depth = self.drawings = self.visible_chars = self.visible_blocks = 0

    def handle_starttag(self, tag, attrs):
        if tag == 'body' and self.skipped == ['head']:
            self.skipped.clear()
        if tag in self.ignored:
            self.skipped.append(tag)
        if self.skipped or not self.in_body:
            return
        if tag == 'svg':
            if not self.svg_depth:
                self.drawings += 1
                self.prominent = not self.icon_context and prominent_svg(dict(attrs))
                self.block_has_text = False
            self.svg_depth += 1
        elif self.svg_depth:
            self.has_graphics |= tag in self.graphics
        elif tag in self.icon_containers:
            self.icon_context.append(tag)
        elif tag in self.text_blocks:
            self.block_has_text = False
            self.metric_section |= any(METRIC_SECTION.search(value or '') for key, value in attrs
                                       if key in ('class', 'id'))

    def handle_endtag(self, tag):
        if self.skipped:
            if tag == self.skipped[-1]:
                self.skipped.pop()
        elif self.svg_depth:
            if tag == 'svg':
                self.svg_depth -= 1
        elif tag in self.icon_containers and self.icon_context and tag == self.icon_context[-1]:
            self.icon_context.pop()
        elif tag in self.text_blocks:
            self.block_has_text = False
        elif tag == 'body':
            self.in_body = False

    def handle_data(self, data):
        if self.in_body and not self.skipped and not self.svg_depth:
            size = len(''.join(data.split()))
            if size:
                self.visible_chars += size
                if not self.block_has_text:
                    self.visible_blocks += 1
                    self.block_has_text = True


def apply_artifact_edits(data, edits):
    if not isinstance(edits, list) or len(edits) * len(data) > 512 * DIAGRAM_HTML_MAX_BYTES:
        return None
    crlf = data.count(b'\r\n') * 2 > data.count(b'\n')
    original = data.replace(b'\r\n', b'\n') if crlf else data
    data = original
    remaining = DIAGRAM_HTML_MAX_BYTES
    for edit in edits:
        if not isinstance(edit, dict):
            return None
        old, new = edit.get('old_str'), edit.get('new_str')
        if not (isinstance(old, str) and old and isinstance(new, str)) or '\0' in new:
            return None
        remaining -= len(old) + len(new)
        if remaining < 0:
            return None
        old, new = old.encode('utf-8'), new.encode('utf-8')
        if crlf:
            old, new = old.replace(b'\r\n', b'\n'), new.replace(b'\r\n', b'\n')
        start = data.find(old)
        if start < 0 or data.find(old, start + 1) >= 0 or len(data) + len(new) - len(old) > DIAGRAM_HTML_MAX_BYTES:
            return None
        data = data[:start] + new + data[start + len(old):]
    final_size = len(data) + (data.count(b'\n') if crlf else 0)
    return data if data != original and final_size <= DIAGRAM_HTML_MAX_BYTES else None


def html_is_diagram(path, visible_limit, edits):
    try:
        # Nonblocking open prevents a special file such as a FIFO from holding up the hook.
        with open(path, 'rb', opener=lambda p, flags: os.open(p, flags | os.O_NONBLOCK)) as f:
            info = os.fstat(f.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size > DIAGRAM_HTML_MAX_BYTES:
                return False
            data = f.read(DIAGRAM_HTML_MAX_BYTES + 1)
        if len(data) > DIAGRAM_HTML_MAX_BYTES:
            return False
        if edits != []:
            data = apply_artifact_edits(data, edits)
            if data is None:
                return False
        page = DiagramHTML()
        page.feed(data.decode('utf-8-sig', errors='replace'))
        page.close()
    except (OSError, ValueError, AssertionError):
        return False
    return (page.drawings == 1 and page.prominent and page.has_graphics and not page.metric_section
            and page.visible_blocks <= 1 and page.visible_chars <= visible_limit)


def diagram_target(tl):
    paths = tl.get('paths', [])
    return paths[0] if paths else tl.get('publication', {}).get('title', '')


def diagram_as_image(e, ctx):
    tl = e.get('tool') or {}
    publication = tl.get('publication')
    if e.get('harness') != 'claude' or not publication or ctx.get('ephemeral'):
        return None
    state = ctx.get('diagram_turn', ctx.get('state', {}))
    if diagram_target(tl) in state.get('diagram_blocked', []):
        return None
    policy = config.default_policy() if ctx.get('self_test') else config.policy()
    pats = policy['patterns']
    if requests_diagram_page(state.get('prompt', ''), pats['diagram_page_ok'], pats['diagram_image_request']):
        return None
    filename = publication['filename']
    if any(re.search(pats['diagram_words'], value, re.I) for value in (filename, publication['title'])):
        return t('rule.diagram-as-image')
    paths = tl.get('paths', [])
    if paths and Path(filename).suffix.lower() in ('.html', '.htm'):
        visible_limit = int(policy['budgets']['diagram_visible_text'])
        if html_is_diagram(paths[0], visible_limit, publication['edits']):
            return t('rule.diagram-as-image')


# ------------------------------------------------------------ stop checks

def clean_reply(text):
    text = re.sub(r'```.*?```', ' ', text or '', flags=re.S)
    return re.sub(r'`[^`]*`', ' ', text)


def sentence_at(text, start, end):
    """The sentence around text[start:end], with its closing mark."""
    marks = '。！？!?\n'
    a = max(text.rfind(m, 0, start) for m in marks) + 1
    ends = [i for i in (text.find(m, end) for m in marks) if i >= 0]
    b = min(ends) + 1 if ends else len(text)
    s = text[a:b]
    stop = text.find('. ', end)
    if stop >= 0 and stop < b:
        s = text[a:stop + 1]
    return s.strip()


QUESTION = re.compile(r'[?？]\s*$|(?:吗|么|呢)\s*[。.]?$|^(?:why|how|what|when|where|which|who|is|are|does|do|can|could|'
                      r'should|would|will|did)\b|^(?:为什么|为啥|怎么|是不是|能不能|要不要|有没有)', re.I)


def is_question(sentence):
    return bool(QUESTION.search(sentence.strip()))


RECORDED = re.compile(r'(?:记在|记进|记入|写进)了?(?:我的|本窗口的|这个窗口的)?待办|在(?:我的|本窗口的|这个窗口的)?待办(?:里|中)|'
                      r'\b(?:is|are|stays?|already) (?:in|on) (?:the|my|this window\'s) to-?dos?\b', re.I)
USER_WAIT_REQUEST = re.compile(r'^(?:(?:[-+*]|\d+[.)])[ \t]+)?(?:\*\*|__)?(?:请|麻烦)(?:你|您)?[ \t]*'
                               r'(?:先[ \t]*)?(?:稍等|等待|等)')
AFTER_WAIT_FIRST_PERSON = re.compile(r'(?:(?:后|完|完成|结束|出来)[ \t]*[，,]?|[，,；;])[ \t]*'
                                    r'(?:(?:然后|随后|接着)[ \t]*)?我(?:会|再|就|来|去|按|把|将)')


def promise_todo(e, ctx):
    st = ctx.get('state') or {}
    reply = e.get('reply', '')
    if st.get('touched_todo') or st.get('background_wait') or st.get('did_work'):
        return None
    if re.search(r'不用记进|no to-do needed', reply, re.I):
        return None
    if RECORDED.search(reply) and ctx.get('seat'):  # a promise of an earlier turn, said again: it is in the to-dos already
        from . import todo
        if todo.parse(todo.file_of(ctx['seat'])):
            return None
    policy = store.read_json(config.DEFAULT_POLICY, {}) if ctx.get('self_test') else config.policy()
    clean = clean_reply(reply)
    for p in policy.get('patterns', {}).get('promise', []):
        for m in re.finditer(p, clean, re.I):
            sentence = sentence_at(clean, m.start(), m.end())
            if USER_WAIT_REQUEST.match(sentence) and not AFTER_WAIT_FIRST_PERSON.search(sentence):
                continue
            return t('rule.promise-todo', phrase=m.group(0)[:40])


REPLY_FENCE = re.compile(r'(`{3,}(?=[^`]*$)|~{3,})')
REPLY_LIST_ITEM = re.compile(r'(?:[-+*]|\d{1,9}[.)]) +')
SOURCE_HEADING = re.compile(r'(?:#{1,6}[ \t]+)?(?:\*\*|__)?(?:sources?|references?|citations?|来源|参考(?:资料|链接|文献)?)'
                            r'(?:\*\*|__)?[ \t]*[:：]?(?:\*\*|__)?(?:[ \t]+#+)?', re.I)
SOURCE_LINK = re.compile(r'(?:(?:[-+*]|\d+[.)])[ \t]+)?(?:\[[^]]+\](?:\(.+\)|\[[^]]*\]|:[ \t]+\S)|<?https?://\S+)')
PARAGRAPH_BREAK = re.compile(r'\n[ \t]*\n')
SHELL_FENCES = {'', 'sh', 'bash', 'zsh', 'fish', 'shell', 'shellscript', 'console', 'terminal', 'powershell', 'pwsh', 'cmd',
                'text', 'plaintext'}
REPLY_QUOTE = re.compile(r'(?m)^[ \t]*>[^\n]*|(?<!`)(?P<ticks>`+)(?!`)(?P<code>.+?)(?P=ticks)(?!`)|'
                         r'"[^"]*"|(?<![A-Za-z0-9])\'[^\n]*?\'(?![A-Za-z0-9])|'
                         r'“[^”]*”|‘[^\n]*?’(?![A-Za-z0-9])|「[^」]*」|『[^』]*』')
ANSWERED_QUESTION = re.compile(r'(?:[^.!?。！？\n]|\.(?!\s|$))*[?？](?:\*\*|__)?\s*(?:\*\*|__)?'
                               r'(?:(?:yes|no|是的?|不(?:是|用|需要)?|对的?|可以)'
                               r'|(?:无需|无须|不需要|不必|不用|确实需要|有必要)[^,，.。!?！？:：;；\n]*'
                               r'|(?:not|(?:no|a|an) [^,.!?\n]+? (?:is|are)) (?:needed|required|necessary)\b'
                               r'[^,，.。!?！？:：;；\n]*)(?:\*\*|__)?(?=\s*(?:[,，.。!！:：;；]|$))', re.I)


def reply_body(reply):
    """Separate fences and list items from the prose and trim a trailing source appendix."""
    lines, list_indents = [], []
    items, fences = {}, {}
    fence, fence_base = '', 0
    for line in reply.expandtabs(4).splitlines():
        content = line.lstrip(' ')
        indent = len(line) - len(content)
        if fence:
            if not content or indent >= fence_base:
                end = content.rstrip()
                if indent <= fence_base + 3 and end.startswith(fence) and not end.strip(fence[0]):
                    fence = ''
                else:
                    body.append(line[fence_base:])
                continue
            fence = ''  # dedenting out of a list also ends its fence
        if not content:
            lines.append('')
            continue
        while list_indents and indent < list_indents[-1]:
            list_indents.pop()
        container = base = list_indents[-1] if list_indents else 0
        item_start = indent
        while indent <= base + 3 and (item := REPLY_LIST_ITEM.match(content)):
            indent += item.end()
            content = content[item.end():]
            base = indent
            list_indents.append(base)
        if indent <= base + 3 and (opening := REPLY_FENCE.match(content)):
            fence, fence_base = opening[0], base
            info = content[opening.end():].strip().lower().split()
            body = []
            fences[len(lines)] = (info[0] if info else '', body)
            lines.extend(('', ''))
        else:
            if indent > item_start:
                items[len(lines)] = content
            lines.append(line[container:])
    for i in range(len(lines) - 1, -1, -1):
        if SOURCE_HEADING.fullmatch(lines[i].strip()):
            appendix = PARAGRAPH_BREAK.split('\n'.join(lines[i + 1:]))
            if all(not part.strip() or SOURCE_LINK.match(part.lstrip()) for part in appendix):
                lines = lines[:i]
            break
    return lines, items, fences


def reply_blocks(reply):
    lines, items, fences = reply_body(reply)
    prose = []
    item = False
    for i, line in enumerate([*lines, '']):
        if i in items or not line.strip():
            if prose:
                if all(part.startswith('    ') for part in prose):
                    yield 'code', '\n'.join(part[4:] for part in prose)
                else:
                    yield 'item' if item else 'prose', '\n'.join(prose)
                prose.clear()
        if i < len(lines) and i in fences:
            language, body = fences[i]
            yield 'code' if language in SHELL_FENCES else 'example', '\n'.join(body)
        if line.strip():
            if not prose:
                item = i in items
            prose.append(items.get(i, line))


def last_reply_paragraph(reply):
    """The last paragraph before trailing code or a labelled source appendix."""
    return next((text for kind, text in reversed(list(reply_blocks(reply))) if kind in ('prose', 'item')), '')


def dangling_question(e, ctx):
    st = ctx.get('state') or {}
    if st.get('asked_user') or st.get('external_wakeup_cli'):
        return None
    paragraph = last_reply_paragraph(e.get('reply') or '')
    if paragraph.lstrip().startswith('>'):
        return None  # a block quote may continue on unmarked lines within the paragraph
    clean = REPLY_QUOTE.sub(lambda m: ' ' * len(m[0]), paragraph)
    # Catalogue examples describe the shipped patterns even when the user replaces them.
    policy = store.read_json(config.DEFAULT_POLICY, {}) if ctx.get('self_test') else config.policy()
    for pattern in policy.get('patterns', {}).get('dangling_question', []):
        for match in re.finditer(pattern, clean, re.I):
            if ANSWERED_QUESTION.match(clean, match.start()):
                continue
            phrase = ' '.join(paragraph[match.start():match.end()].split())
            harness = e.get('harness', 'claude')
            tools = QUESTION_TOOLS[harness]
            return t('rule.dangling-question', phrase=phrase[:80], tool=' / '.join(tools) if harness == 'codex' else tools[0])


COMMAND_LOCATION = r'(?:in|from|at) (?:your|the|a) (?:terminal|shell|command prompt|(?:repository|project) (?:root|directory))'
OPEN_TERMINAL = r'open (?:(?:a|your|the) )?(?:new )?(?:terminal|shell|command prompt)(?:[ \t]+and(?:[ \t]+then)?|,[ \t]*then)'
COMMAND_LOCATION_ZH = r'在(?:(?:你的|您的)?(?:本机|终端|命令行|shell)|(?:当前|这个)?(?:仓库|项目)的?(?:根目录|目录))(?:里|中|上|下)?'
OPEN_TERMINAL_ZH = r'打开(?:你的|您的)?(?:终端|命令行|shell)[，, \t]*(?:后[，, \t]*再?|并|然后|再)?'
COMMAND_DIRECTIVE = re.compile(
    r'(?:^|[.!?。！？;；:：，,\n])[ \t]*(?:#{1,6}[ \t]+)?(?:\*\*|__)?(?:'
    r'(?:(?:next|then|please),?[ \t]+)*'
    r"(?:(?:you (?:can|should|must|need to|will need to)|you['’]ll need to|(?:can|could|would) you)[ \t]+)?"
    rf'(?:(?:{COMMAND_LOCATION}[,:]?|{OPEN_TERMINAL})[ \t]+)?(?:run|execute|enter|type|paste)\b'
    rf'(?:[ \t]+(?:(?:(?:the )?following|this|these)(?: (?:shell )?commands?)?|the (?:shell )?commands?)(?: below)?)?'
    rf'(?:[ \t]+{COMMAND_LOCATION})?'
    rf'|(?:(?:接下来|然后|最后|首先|先|再|并|请|你|您|可以|需要|务必|必须|直接|手动|亲自|{COMMAND_LOCATION_ZH})[ \t]*)*'
    rf'(?:{OPEN_TERMINAL_ZH}[ \t]*)?'
    rf'(?:运行|执行|输入|粘贴)(?:一下)?(?:[ \t]*(?:(?:以下|下列|下面的?|这[条些])(?:命令)?|命令))?(?:[ \t]*{COMMAND_LOCATION_ZH})?'
    r')[ \t:：,*_]*(?:\x00[ \t]*(?:[,，、]|and\b|or\b|和|或|再运行|再执行)[ \t]*(?:then\b[ \t]*)?)*$', re.I)
COMMAND_BANG = re.compile(r'(?m)^[ \t]*![ \t]+')
CLAUDE_BANG_DIRECTIVE = re.compile(
    r"(?:^|[.!?。！？;；:：，,\n])[ \t]*(?:(?:please[ \t]+)?use[ \t]+Claude Code['’]s|"
    r"(?:请[ \t]*)?(?:使用|用)[ \t]*Claude Code[ \t]*的)[ \t]*$", re.I)
CLAUDE_BANG_ACTION = re.compile(r'^[ \t]*(?:to[ \t]+(?:run|execute)\b|(?:来)?(?:运行|执行)(?!后))', re.I)
CLAUDE_BANG_INPUT = re.compile(r'(?:^|[.!?。！？;；:：，,\n])[ \t]*(?:请[ \t]*)?在[ \t]*Claude Code[ \t]*(?:中|里)'
                               r'[ \t]*(?:输入|键入|粘贴)[ \t:：]*$', re.I)
COMMAND_PREFIX = re.compile(r'(?m)^[ \t]*[!$][ \t]+')
REPORTED_COMMAND = re.compile(r"\b(?:i|we) (?:already )?(?:ran|executed|used|typed)\b|(?:我|我们)(?:已|已经)?(?:运行|执行|用)了?", re.I)
COMMAND_RESULT = re.compile(
    r'^[ \t]*(?:的(?:结果|输出)|已(?:经)?执行|(?:passed|failed|completed|succeeded)\b|'
    r'(?:之后|以后|后)[ \t]*[，,]?[ \t]*(?:发现|看到|观察到)|'
    r'(?:(?:之后|以后|后)[ \t]*[，,]?[ \t]*)?'
    r'(?:(?:全部|所有|各项|测试|用例|构建|检查|校验|验证)[ \t]*){0,4}(?:(?:都|均|已|已经)[ \t]*){0,2}'
    r'(?:完成|通过|失败|成功|结束)(?:了)?(?=[ \t]*(?:[。！？;；,.!?]|\n|$)))', re.I)
EXAMPLE_LABEL = re.compile(r'^[ \t]*(?:(?P<heading>#{1,6})[ \t]+)?(?:\*\*|__)?'
                           r'(?:usage(?: examples?)?|examples?|(?:(?:下面|以下)(?:是|为)?[ \t]*)?(?:用法示例|用法|示例))'
                           r'(?:\*\*|__)?[ \t]*(?:[:：](?:\*\*|__)?|(?=[ \t]*$))',
                           re.I | re.M)
REPLY_HEADING = re.compile(r'(?m)^[ \t]*(#{1,6})[ \t]+')
COMMAND_ITEM = re.compile(r'[\x00\s*_,，、;；]+')
BLOCK_QUOTE = re.compile(r'(?m)^[ \t]*>')


def without_command_examples(blocks):
    """Ignore a labelled example's body and keep explicit Markdown sections scoped to their heading."""
    heading_level = 0
    example_body = ''
    for kind, text in blocks:
        if heading_level:
            heading = REPLY_HEADING.match(text) if kind == 'prose' else None
            if not heading or len(heading[1]) > heading_level:
                continue
            heading_level = 0
        label = EXAMPLE_LABEL.search(text) if kind in ('prose', 'item') else None
        if label:
            if text[:label.start()].strip():
                yield kind, text[:label.start()]
            yield 'example', ''
            heading_level = len(label['heading'] or '') if kind == 'prose' else 0
            example_body = kind if text[label.end():].strip() else 'label'
            continue
        if example_body and (kind != 'prose' or example_body == 'label' and not REPLY_HEADING.match(text)):
            example_body = kind
            continue
        example_body = ''
        yield kind, text


def command_handoffs(reply):
    """Yield the code attached to a user directive, including Claude Code's ! prompt."""
    preceding = ''
    list_directive = False
    for kind, text in without_command_examples(reply_blocks(reply)):
        if kind == 'code':
            if COMMAND_DIRECTIVE.search(preceding.rstrip()):
                yield COMMAND_PREFIX.sub('', text)
            elif not REPORTED_COMMAND.search(preceding):
                for line in text.splitlines():
                    if COMMAND_BANG.match(line):
                        yield COMMAND_BANG.sub('', line)
        if kind not in ('prose', 'item'):
            preceding = ''
            list_directive = False
            continue
        text = BLOCK_QUOTE.split(text, maxsplit=1)[0]
        matches = list(REPLY_QUOTE.finditer(text))
        prose = list(text)
        for match in matches:
            prose[match.start():match.end()] = re.sub(r'[^\n]', ' ', match[0])
            if match['code'] is not None:
                prose[match.start()] = '\0'
        preceding = ''.join(prose)
        in_command_list = (list_directive and kind == 'item' and '\0' in preceding
                           and COMMAND_ITEM.fullmatch(preceding))
        for match in matches:
            if match['code'] is None or COMMAND_RESULT.match(text[match.end():]):
                continue
            prefix = preceding[:match.start()]
            line = prefix.rsplit('\n', 1)[-1]
            code = match['code'].strip()
            bang_directive = COMMAND_BANG.match(code) and (
                not line.strip() or CLAUDE_BANG_INPUT.search(prefix) or (
                    CLAUDE_BANG_DIRECTIVE.search(prefix) and CLAUDE_BANG_ACTION.match(text[match.end():])))
            if (in_command_list or COMMAND_DIRECTIVE.search(prefix.rstrip()) or COMMAND_BANG.fullmatch(line) or
                    bang_directive):
                yield COMMAND_PREFIX.sub('', code)
        list_directive = bool(in_command_list or COMMAND_DIRECTIVE.search(preceding.rstrip()))


def run_it_yourself(e, ctx):
    policy = store.read_json(config.DEFAULT_POLICY, {}) if ctx.get('self_test') else config.policy()
    user_only = [re.compile(p, re.I) for p in policy.get('patterns', {}).get('user_only_commands', [])]
    for snippet in command_handoffs(e.get('reply') or ''):
        for cmd in shell.commands(snippet):
            command = ' '.join(cmd.original)
            if command and not any(pattern.search(command) for pattern in user_only):
                return t('rule.run-it-yourself', command=command[:80])


NORM_LANDING = re.compile(
    r'(?:落(?:成|到|进)?|写(?:成|进)|沉淀[成为]|固化[成为]|定[成为]|做成|收进|纳入|加[个条]|补一条|提个|设为|作为)'
    r'(?:全局|领域|长期|默认)?规范|(?:落[成到]|写[成进]|固化[成为])(?:全局|领域|长期|默认)?规则|'
    r'(?:加[个条]|补一条|提个)(?:全局|领域|长期|默认|行为|守卫|代码)规则|立个?规矩|加[个条]\s*(?:守卫)?hook(?![a-z0-9_-])|'
    r'\b(?:make|turn|save|add|codify|record)\b[^.!?\n]{0,30}\b'
    r'(?:norm|standing rule|guard rule|as (?:a |the )?rule|(?:this|that|it) a rule)\b', re.I)
NORM_SENTENCE = re.compile(r'[^。！？.!?\n]+[。！？.!?]?')
TECHNICAL_RULE = re.compile(
    r'质量(?:监控|检查)?|数据监控|灰度|限流|路由|过滤|校验|风控|SQL|'
    r'\b(?:validation|routing|rate[ -]limit(?:ing)?|filtering|monitoring|risk[ -]control|data quality)\b', re.I)
BARE_RULE = re.compile(r'规则$|(?<!standing )(?<!guard )\brule$', re.I)
NORM_META_QUESTION = re.compile(r'(?:怎么|如何|怎样|为什么|为啥)[^，,]{0,30}$|\b(?:how|why)\b[^,]{0,40}$', re.I)
NORM_POLITE_REQUEST = re.compile(
    r'^(?:请|麻烦|把|将)|(?:能不能|能否|可不可以|可以[把将])[^，,]{0,24}$|'
    r'^(?:(?:can|could|would|will) you\s*)?(?:please\s*)?$', re.I)
NORM_NEGATION = re.compile(
    r'(?:^|[，,])\s*(?:请(?:你|您)?)?(?:不用|无需|不必|不要|别)[^，,]{0,24}$|'
    r"\b(?:do not|don['’]t|never)\s+$", re.I)
HOOK_INFEASIBLE = re.compile(
    r'(?:无法|不能|不适合|难以).{0,20}(?:hook|程序(?:校验|检查|判断)|机械(?:检查|校验))|'
    r'(?:hook|程序|机械).{0,20}(?:无法|不能|不适合|难以).{0,20}(?:检查|校验|判断|执行|实现)|'
    r'只能(?:靠|由|通过).{0,15}(?:人工|语义|人为|判断)|'
    r"(?:cannot|can't|can not|unable to).{0,60}(?:hook|mechanic(?:al(?:ly)?)?|programmatic(?:al(?:ly)?)?)|"
    r"hook.{0,30}(?:cannot|can't|can not|unable to).{0,30}(?:check|enforce|verify)", re.I)


def norm_landing_request(said):
    """Find an explicit request to land a norm or guard in the user's own message."""
    if not said or said.lstrip().startswith('<'):
        return ''
    for part in NORM_SENTENCE.finditer(said):
        sentence = part[0].strip()
        for match in NORM_LANDING.finditer(sentence):
            prefix = sentence[:match.start()]
            if NORM_META_QUESTION.search(prefix) or NORM_NEGATION.search(prefix):
                continue
            if is_question(sentence) and not (
                    NORM_POLITE_REQUEST.search(prefix)
                    or re.fullmatch(r'\s*(?:好吗|行吗|可以吗)[?？。]?', sentence[match.end():])):
                continue
            if not (BARE_RULE.search(match[0]) and TECHNICAL_RULE.search(sentence)):
                return match[0]
    return ''


def fuzzy_standing_instruction(said, *, self_test=False):
    policy = config.default_policy() if self_test else config.policy()
    pat = policy.get('patterns', {}).get('standing') or r'$^'
    for m in re.finditer(pat, said, re.I):
        # Explicit phrases have their own sentence checks, even when the policy also lists them.
        if not NORM_LANDING.fullmatch(m[0]) and not is_question(sentence_at(said, m.start(), m.end())):
            return m.group(0)
    return ''


def standing_instruction(said):
    """The standing-instruction phrase in a user message."""
    return norm_landing_request(said) or fuzzy_standing_instruction(said)


def norm_landing_role(ctx):
    from . import seats
    if ctx.get('governance') or ctx.get('tier', 0) == 0:
        return 'direct'
    registry = ctx.get('registry') or {'seats': {}}
    if seats.lead_domain(ctx.get('seat', ''), ctx.get('session', ''), registry):
        return 'lead'
    return 'work'


def norm_landing_message(ctx, role):
    target = ' --target domain' if ctx.get('domain') else ''
    return t(f'rule.norm-landing-{role}', target=target)


def norm_landing_guide(e, ctx):
    if norm_landing_request(e.get('prompt')):
        return norm_landing_message(ctx, norm_landing_role(ctx))


def _edited_norms(st):
    edits = st.get('edits') or {}
    if not isinstance(edits, dict):
        return False
    return any(Path(str(p)).name == 'norms.md' and bool(n) for p, n in edits.items())


def rule_landed(e, ctx):
    st = ctx.get('state') or {}
    reply = e.get('reply', '') or ''
    if re.search(r'不用落到文件|not a standing rule|already covered by', reply, re.I):
        return None
    # Direct norms.md edits always require a Hook guard or an explicit HOOK_INFEASIBLE explanation,
    # even when the user replied with a short affirmative without explicit norm-landing keywords.
    if _edited_norms(st) and not st.get('touched_rule') and not HOOK_INFEASIBLE.search(reply):
        return t('rule.rule-landed-hook-first')
    # An unstarted session has an empty default prompt, even if Stop carries human input.
    has_turn_prompt = 'prompt' in st and (bool(st.get('prompt')) or bool(st.get('turn_start')) or 'turn_start' not in st)
    said = (st['prompt'] if has_turn_prompt else (e.get('prompt') or '')) or ''
    said = re.sub(r'<[a-z-]+[^>]*>.*?</[a-z-]+>', ' ', said, flags=re.S)
    if not said.strip() or said.lstrip().startswith('<'):
        return None
    explicit = norm_landing_request(said)
    word = explicit or (len(said) <= 600 and fuzzy_standing_instruction(said, self_test=ctx.get('self_test')))
    if not word:
        return None
    if explicit:
        role = norm_landing_role(ctx)
        if role == 'work' and not st.get('proposed'):
            return t('rule.rule-landed-work', guide=norm_landing_message(ctx, role))
        if not (st.get('touched_durable') or st.get('proposed')):
            return norm_landing_message(ctx, role)
        if not st.get('touched_rule') and not HOOK_INFEASIBLE.search(reply):
            return t('rule.rule-landed-hook-first')
    elif not (st.get('touched_durable') or st.get('proposed')):
        return t('rule.rule-landed', word=word)


REPLY_TOOLS = frozenset('git gh npm npx yarn pnpm pip pip3 pytest uv poetry cargo kubectl docker podman agent-kit'.split())
REPORT_WORDS = frozenset('is are was were been because that there shows the'.split())


def command_reports_result(cmd):
    """Distinguish unquoted prose from data passed to a command."""
    if cmd.name in ('echo', 'printf'):
        return False
    status_list = False
    for i, arg in enumerate(cmd.argv[1:], 1):
        if arg.startswith('-'):
            status_list = arg in ('--include', '--exclude', '--status', '--filter')
            continue
        if any(getattr(arg, 'quoted', ())) or cmd.argv[i - 1] in ('-c', '-e'):
            continue
        # A filter can take several status names, as in --include passed failed.
        if COMMAND_RESULT.match(arg):
            if status_list:
                continue
            return True
        status_list = False
        if arg.lower() in REPORT_WORDS:
            return True
    return False


def reply_command_line(line):
    """Recognize shell syntax without requiring the tools to be installed on the hook host."""
    line = line.strip()
    # A report about a command can start with its name. A standalone "." is a path.
    if re.search(r'\w[.!?]$', line):
        return False
    line, prompt = COMMAND_PREFIX.subn('', line, count=1)
    assignment = re.match(r'[A-Za-z_]\w*=', line)
    if not (prompt or assignment or re.match(r'(?:[a-z][\w.+-]*\s|[.~]*/)', line)):
        return False
    commands = shell.commands(line, descend=False)
    if not commands or any(command_reports_result(c) for c in commands):
        return False
    if prompt or assignment or any(c.sep in ('|', '|&', '&&', '||') or c.redirects for c in commands):
        return True
    cmd = commands[0]
    if not cmd.argv:
        return False
    if '/' in cmd.argv[0] or cmd.name in ('echo', 'printf') or shell.command_assignments(cmd):
        return True
    if any(re.match(r'--?[a-zA-Z]', arg) for arg in cmd.argv[1:]):
        return True
    if cmd.name in ('make', 'go'):
        return len(cmd.argv) <= 6 and cmd.argv[1:2] != ['sure']
    if cmd.name == 'cd':
        return len(cmd.argv) <= 4
    return cmd.name in REPLY_TOOLS or cmd.name in shell.SHELLS or bool(shell.INTERPRETERS.fullmatch(cmd.name))


def language_prose(text):
    text = '\n'.join(body for kind, body in reply_blocks(text or '') if kind in ('prose', 'item'))
    text = re.sub(r'(?<!`)(`+)(?!`).+?\1(?!`)', ' ', text, flags=re.S)
    text = '\n'.join(line for line in text.replace('\\\n', ' ').splitlines() if not reply_command_line(line))
    # Keep link labels and sentence punctuation outside the destination.
    text = re.sub(r'\]\((?:[^()\n]|\([^()\n]*\))*\)|https?://[^\s)。，！？]*[^\s)。，！？.!?]', ' ', text)
    # Single-token names such as __getattr__ must not turn into prose when removing emphasis.
    text = re.sub(r'\b(_{1,2})[A-Za-z]\w*\1\b', ' ', text, flags=re.ASCII)
    text = re.sub(r'(?<!\w)(_{1,3})(?=\S)([^_\n]+?)(?<=\S)\1(?!\w)', r'\2', text)
    text = re.sub(r'\b_[A-Za-z]\w*\b', ' ', text, flags=re.ASCII)
    # ASCII boundaries keep Chinese prose next to a path or identifier in the count.
    text = re.sub(r'(?<![\w./~-])[\w./~-]*/[\w./~-]*[\w/~-]', ' ', text, flags=re.ASCII)
    return re.sub(r'\b\w+(?:[-_.]\w+)+\b|\b[a-z][a-z0-9]*[A-Z]\w*\b', ' ', text, flags=re.ASCII)


def english(text):
    """Mostly English once code, commands and paths are taken out (a short "OK" is not)."""
    prose = language_prose(text)
    cjk = len(re.findall(r'[一-鿿]', prose))
    latin = len(re.findall(r'[A-Za-z]', prose))
    if latin < 14 or cjk * 4 >= latin:
        return False
    if latin > 40:
        return True
    # Short English status reports can have little prose left after removing paths and identifiers.
    words = re.findall(r'(?<![-A-Za-z0-9])[A-Za-z]+', prose)
    sentence = re.search(r"""[.!?][*_'”’"」』\])]*(?:\s|$)""", prose)
    if sentence:
        return len(words) >= 3
    return not cjk and len(words) >= 5


def reply_language(e, ctx):
    """In a Chinese setting, the final reply is Chinese (notes written while working may be in any language)."""
    if e.get('is_subagent') or ctx.get('is_subagent'):
        return None
    if config.language() != 'zh':
        return None
    said = (ctx.get('state') or {}).get('prompt') or ''
    if re.search(r'用英文|英文(?:写|回复|回答|版)|翻译成英文|\bin English\b|\bEnglish (?:version|reply|answer)\b', said, re.I):
        return None  # the user asked for English in this message
    if english(e.get('reply', '')):
        return t('rule.reply-language')


def push_ci(e, ctx):
    from .ci import unknown_target

    st = ctx.get('state') or {}
    if st.get('pushed') and not st.get('ci_checked'):
        status = st.get('ci_status')
        if (st.get('ci_watch_bg') or st.get('ci_wait_started')) and status != 'failed':
            return None
        pushes = list((st.get('ci_pushes') or {}).values())
        tag_refs = [push['ref'] for push in pushes if push['ref'].startswith('refs/tags/')]
        tags = t('rule.push-ci-tags', tags=', '.join(sorted(set(tag_refs)))) if tag_refs else ''
        if tags and len(tag_refs) == len(pushes):
            return tags
        run = st.get('ci_run') or {}
        if status == 'failed':
            message = t('rule.push-ci-failed')
        elif status == 'missing':
            message = t('rule.push-ci-missing', sha=run.get('sha', '<sha>'))
        elif status == 'pending':
            if run.get('id'):
                message = t('rule.push-ci-watch', run=run['id'], sha=run['sha'][:12], repo=run['repo'])
            else:
                message = t('rule.push-ci-pending')
        elif any(unknown_target(push) for push in pushes):
            message = t('rule.push-ci-unknown')
        else:
            message = t('rule.push-ci')
        return f'{message} {tags}' if tags else message


# ------------------------------------------------------------ the catalogue

F = dict  # registry fields
SOFT_AT_TIER0 = ('AK-promise-todo', 'AK-dangling-question', 'AK-run-it-yourself', 'AK-rule-landed',
                 'AK-reply-language')  # remind once


def artifact_example(title, action='publish', **ctx):
    from .adapters.claude import to_tool
    return dict(event='before_tool', tool=to_tool('Artifact', {'action': action, 'title': title}), **ctx)


RULES = [
    Rule('AK-hook-bypass', ['before_tool'], hook_bypass, fields=F(
        reversible='no: a skipped hook lets unchecked work into history', evidence='agents reach for --no-verify when a hook refuses',
        detect='git commit flags and core.hooksPath'), examples=[
        (sh('git commit --no-verify -m x'), 'block'), (sh('git commit -nm x'), 'block'),
        (sh('git -c core.hooksPath=/dev/null commit -m x'), 'block'), (sh('git commit -m "no-verify docs"'), 'pass'),
        (sh('git commit -am "fix -n flag"'), 'pass'), (sh('git config --get core.hooksPath'), 'pass'),
        (sh('git config core.hooksPath /dev/null'), 'block')]),
    Rule('AK-force-push', ['before_tool'], force_push, fields=F(
        reversible='no: overwrites published history', evidence='force push after a rejected push', detect='git push flags and +refspecs'),
        examples=[(sh('git push --force origin main'), 'block'), (sh('git push -f'), 'block'),
                  (sh('git push origin +main'), 'block'), (sh("bash -c 'git push -uf origin x'"), 'block'),
                  (sh('git push --force-with-lease'), 'pass'), (sh('git push origin main | grep -f pat'), 'pass'),
                  (sh('git push --force --dry-run'), 'pass')]),
    Rule('AK-private-key', ['before_tool'], private_key, fields=F(
        reversible='no: a printed key is leaked', evidence='agents cat keys while debugging ssh', detect='key file names in commands and reads'),
        examples=[(sh('cat ~/.ssh/id_ed25519'), 'block'), (sh('scp ~/.ssh/id_rsa host:'), 'block'),
                  (sh('cat server-private.key'), 'block'), (sh('cat ~/.ssh/id_ed25519.pub'), 'pass'),
                  (sh('ssh-keygen -y -f ~/.ssh/id_rsa'), 'pass'), (sh('openssl x509 -in cert.pem -text'), 'pass'),
                  (sh('ls Slides.key'), 'pass')]),
    Rule('AK-test-exit', ['before_tool'], test_exit, fields=F(
        reversible='yes, but a failing test reads as passing', evidence='test | tail hides the exit code', detect='test command piped into a filter'),
        examples=[(sh('pytest -q | tail -5'), 'block'), (sh('set -o pipefail; pytest | tail'), 'pass'),
                  (sh('pytest --help | head'), 'pass'), (sh('pytest -k --help | head'), 'block'),
                  (sh('pytest > log 2>&1; echo $?; tail log'), 'pass'), (sh('grep pytest setup.cfg | head'), 'pass'),
                  (sh('tail pytest.log | grep FAIL'), 'pass'), (sh('ctest --test-dir build -N | grep foo'), 'pass'),
                  (sh('pytest --collect-only | grep foo'), 'pass'), (sh('ctest --test-dir build | grep foo'), 'block')]),
    Rule('AK-running-script', ['before_tool'], running_script, fields=F(
        reversible='no: the running copy reads shifted bytes', evidence='a queued job failed after its script was edited in place',
        detect='the edited .sh appears in the process list'),
        examples=[(write('/tmp/agent-kit-selftest-running.sh'), 'block'), (write('/tmp/not-running.py'), 'pass')]),
    Rule('AK-memory-verify-readonly', ['before_tool'], memory_verify_readonly, fields=F(
        reversible='yes', evidence='unapproved scripts in memory wait for manual approval',
        detect='check the resulting memory entry against the static read-only allowlist')),
    Rule('AK-todo-verify-readonly-warn', ['before_tool'], todo_verify_readonly_warn, action='remind', fields=F(
        reversible='yes', evidence='to-do checks may need explicit approval',
        detect='suggest read-only alternatives for pending to-do checks')),
    Rule('AK-internal-files', ['before_tool'], internal_files, fields=F(
        reversible='yes, but a hand-edited pause or approval bypasses the checks that guard it',
        evidence='review: state/ and config.json could be written directly', detect='writes into state/, config.json or .git/'),
        examples=[]),
    Rule('AK-governance-files', ['before_tool'], governance_files, fields=F(
        reversible='yes, but norms changed by one session drift from the rest', evidence='design: only governance lands norms',
        detect='writes to governed paths, or governance commands, from a work seat'),
        examples=[]),
    Rule('AK-seat-scope', ['before_tool'], seat_scope, fields=F(
        reversible='yes, but a window working outside its duty collides with the window that owns that place',
        evidence='windows drifted into each other\'s repositories', detect='write targets outside the registered scope'),
        examples=[]),
    Rule('AK-strict-readonly', ['before_tool'], strict_readonly, fields=F(
        reversible='yes', evidence='strict tier: a seat acts only after it is admitted', detect='seat not in the registry'),
        examples=[]),
    Rule(DIAGRAM_RULE, ['before_tool'], diagram_as_image, fields=F(
        reversible='yes, but the user has to ask again for a file',
        evidence='a requested architecture diagram was published as a webpage',
        detect='Claude Artifact publication with a diagram name or one prominent SVG, unless the user requests a page'),
        examples=[(artifact_example('系统架构图'), 'block'),
                  (artifact_example('System flow chart'), 'block'),
                  (artifact_example('Cash flow report'), 'pass'),
                  (artifact_example('工作流程说明'), 'pass'),
                  (artifact_example('Flowchart', action='update'), 'pass'),
                  (artifact_example('Flowchart', state={'prompt': '请把它做成网页'}), 'pass'),
                  (artifact_example('Flowchart', state={'prompt': 'Please make it a web page.'}), 'pass'),
                  (artifact_example('Flowchart', state={'prompt': '请做成网页。不，还是直接发 PNG。'}), 'block'),
                  (artifact_example('Flowchart', state={'prompt': 'The previous version was published as an artifact.'}), 'block'),
                  (artifact_example('Architecture Decision Records'), 'pass'),
                  (artifact_example('Flowchart', state={'prompt': '画一张流程图，说明怎么创建网页'}), 'block'),
                  (artifact_example('Flowchart', state={'prompt': '不要，做成网页会很麻烦'}), 'block'),
                  (artifact_example('Flowchart', state={'diagram_blocked': ['Flowchart']}), 'pass')]),
    Rule('AK-promise-todo', ['turn_stop'], promise_todo, fields=F(
        reversible='yes, but the promise is lost when the window closes', evidence='promises in replies were never done',
        detect='first-person promise without work, a background wait, or a to-do this turn'),
        examples=[({'event': 'turn_stop', 'reply': '跑完后我会再核对结果。'}, 'block'),
                  ({'event': 'turn_stop', 'reply': "Once the build finishes, I'll check the logs."}, 'block'),
                  ({'event': 'turn_stop', 'reply': '结果出来后接着核对。'}, 'block'),
                  ({'event': 'turn_stop', 'reply': 'I’ll check the logs after CI finishes.'}, 'block'),
                  ({'event': 'turn_stop', 'reply': '跑完后我会再核对结果。', 'state': {'background_wait': True}}, 'pass'),
                  ({'event': 'turn_stop', 'reply': '跑完后我会再核对结果。', 'state': {'did_work': True}}, 'pass'),
                  ({'event': 'turn_stop', 'reply': '已经做完了。'}, 'pass')]),
    Rule('AK-dangling-question', ['turn_stop'], dangling_question, fields=F(
        reversible='yes, but the next step is left waiting for the user',
        evidence='replies end by asking the user to decide whether work should continue',
        detect='decision handoff in the last paragraph, no question tool called this turn'),
        examples=[({'event': 'turn_stop', 'reply': '要不要我再跑一次测试？'}, 'block'),
                  ({'event': 'turn_stop', 'reply': 'Would you like me to review the logs?'}, 'block'),
                  ({'event': 'turn_stop', 'reply': 'Want me to review the logs?', 'state': {'asked_user': True}}, 'pass'),
                  ({'event': 'turn_stop', 'reply': '要不要我再跑一次测试？\n\n测试已通过。'}, 'pass')]),
    Rule('AK-run-it-yourself', ['turn_stop'], run_it_yourself, fields=F(
        reversible='yes, but the user has to do work the agent can do',
        evidence='replies tell the user to run commands the agent can run',
        detect='command in reply code with a user directive, outside the user-only policy list'),
        examples=[({'event': 'turn_stop', 'reply': '请运行 `make test`。'}, 'block'),
                  ({'event': 'turn_stop', 'reply': '请执行以下命令：\n1. `make test`'}, 'block'),
                  ({'event': 'turn_stop', 'reply': 'Run this command:\n\n```sh\nmake test\n```'}, 'block'),
                  ({'event': 'turn_stop', 'reply': '`! make test`'}, 'block'),
                  ({'event': 'turn_stop', 'reply': 'Run `gh auth login --web`.'}, 'pass'),
                  ({'event': 'turn_stop', 'reply': 'Usage: Run `make test`.'}, 'pass'),
                  ({'event': 'turn_stop', 'reply': 'I ran `make test`.'}, 'pass'),
                  ({'event': 'turn_stop', 'reply': '> Run `make test`.'}, 'pass')]),
    Rule('AK-norm-landing-guide', ['user_turn'], norm_landing_guide, action='remind', norm='norm.seed-phrase',
        fields=F(reversible='yes', evidence='work windows keep norm requests only in their own memory',
                 detect='explicit norm or guard requests and the current window role'), examples=[
        ({'event': 'user_turn', 'prompt': '能不能把这个落成规范？', 'tier': 1, 'governance': False}, 'block'),
        ({'event': 'user_turn', 'prompt': 'Make this a norm.'}, 'block'),
        ({'event': 'user_turn', 'prompt': '给数据质量校验加个规则。'}, 'pass'),
        ({'event': 'user_turn', 'prompt': '怎么落成规范？'}, 'pass')]),
    Rule('AK-rule-landed', ['turn_stop'], rule_landed, norm='norm.seed-phrase', fields=F(
        reversible='yes, but the instruction lives only in this conversation', evidence='standing instructions forgotten after a restart',
        detect='standing instruction without a durable change, or explicit norm request without a proposal or Hook assessment'),
        examples=[({'event': 'turn_stop', 'reply': 'ok', 'state': {'prompt': '以后每次提交前都要跑测试'}}, 'block'),
                  ({'event': 'turn_stop', 'reply': 'ok', 'state': {'prompt': 'from now on always run the tests first'}}, 'block'),
                  ({'event': 'turn_stop', 'reply': 'ok', 'state': {'prompt': '这里每次都要重编吗？'}}, 'pass'),
                  ({'event': 'turn_stop', 'reply': 'ok', 'state': {'prompt': 'why does this always fail'}}, 'pass'),
                  ({'event': 'turn_stop', 'reply': 'ok', 'state': {'prompt': '以后都要跑测试', 'touched_durable': True}}, 'pass'),
                  ({'event': 'turn_stop', 'tier': 1, 'governance': False,
                    'state': {'prompt': '把这个落成规范', 'touched_durable': True}}, 'block'),
                  ({'event': 'turn_stop', 'tier': 1, 'governance': False,
                    'state': {'prompt': '把这个落成规范', 'proposed': True}}, 'block'),
                  ({'event': 'turn_stop', 'tier': 1, 'governance': False, 'reply': 'Proposed a Hook guard.',
                    'state': {'prompt': '把这个落成规范', 'proposed': True}}, 'block'),
                  ({'event': 'turn_stop', 'tier': 1, 'governance': False, 'reply': 'Done.',
                    'state': {'prompt': '把这个落成规范', 'proposed': True, 'touched_rule': True}}, 'pass'),
                  ({'event': 'turn_stop', 'reply': 'This cannot be checked mechanically.',
                    'state': {'prompt': '把这个落成规范', 'touched_durable': True}}, 'pass'),
                  ({'event': 'turn_stop', 'reply': '好的，已更新 norms.md。',
                    'state': {'prompt': '好的', 'edits': {'/tmp/norms.md': 1}}}, 'block'),
                  ({'event': 'turn_stop', 'reply': '已同步更新 Hook 守卫和 norms.md。',
                    'state': {'prompt': '好的', 'edits': {'/tmp/norms.md': 1}, 'touched_rule': True}}, 'pass'),
                  ({'event': 'turn_stop', 'reply': '无法用 Hook 校验，因此只更新了 norms.md。',
                    'state': {'prompt': '好的', 'edits': {'/tmp/norms.md': 1}}}, 'pass')]),
    Rule('AK-reply-language', ['turn_stop'], reply_language, fields=F(
        reversible='yes', evidence='final replies drifted to English after long autonomous work',
        detect='share of CJK letters in the final reply, code, paths and identifiers left out'),
        examples=[]),
    Rule('AK-push-ci', ['turn_stop'], push_ci, action='off', fields=F(
        reversible='yes', evidence='pushes reported as done while CI was red', detect='an observed push without confirmed successful CI'),
        examples=[({'event': 'turn_stop', 'reply': 'pushed', 'state': {'pushed': True}}, 'block'),
                  ({'event': 'turn_stop', 'reply': 'pushed', 'state': {'pushed': True, 'ci_checked': True}}, 'pass'),
                  ({'event': 'turn_stop', 'reply': 'watching ci', 'state': {'pushed': True, 'ci_watch_bg': True, 'ci_status': 'pending'}}, 'pass'),
                  ({'event': 'turn_stop', 'reply': 'watching ci', 'state': {'pushed': True, 'ci_watch_bg': True, 'ci_status': 'failed'}}, 'block')]),
]


def dynamic_examples():
    """Examples that depend on the data directory or a seat context, built when the self-test runs."""
    from . import todo
    h = store.home()
    gov = str(h / 'policy.json')
    note = str(h / 'global' / 'memory' / 'sample.md')
    tasks = str(h / 'seats' / 'sample' / 'todo.md')
    check = 'ls *.json'
    strict = config.policy().get(config.STRICT_READONLY_MEMORY_VERIFY) is True and todo.approval_source(check) != 'manual'
    return {
        'AK-memory-verify-readonly': [
            (write(note, f'---\nverify: {check}\n---\n'), 'block' if strict and config.feature('memory') else 'pass'),
            (write(note, '---\nverify: test -f sample\n---\n'), 'pass')],
        # The example runner checks whether the rule matches, independently of its action.
        'AK-todo-verify-readonly-warn': [
            (write(tasks, f'- [ ] sample\n  verify: {check}'), 'block' if strict and config.feature('todo') else 'pass'),
            (write(tasks, '- [ ] sample\n  verify: test -f sample'), 'pass')],
        'AK-internal-files': [(write(str(h / 'state' / 'paused.json')), 'block'),
                              (sh(f'agent-kit status > {h}/state/paused.json'), 'block'),
                              (sh(f"echo '{{}}' > {h}/config.json"), 'block'),
                              (sh('agent-kit off --quote "pause"'), 'pass'), (write('/tmp/notes.txt'), 'pass')],
        'AK-governance-files': [(write(gov, governance=False, tier=1), 'block'),
                                (write(gov, governance=True, tier=1), 'pass'),
                                (sh('agent-kit seat approve x --quote "ok"', governance=False, tier=1), 'block'),
                                (sh('agent-kit off --all --quote "pause all"', governance=False, tier=1), 'block'),
                                (sh(f'agent-kit propose "x" && cat {gov}', governance=False, tier=1), 'pass'),
                                (sh(f'agent-kit status; cp /tmp/p.json {gov}', governance=False, tier=1), 'block'),
                                (sh(f'agent-kit status > {gov}', governance=False, tier=1), 'block'),
                                (write(str(h / 'seats' / 'not-created-yet' / 'todo.md'), governance=False, tier=1, seat='dir:/x'), 'block'),
                                (sh('agent-kit uninstall', governance=False, tier=1), 'block'),
                                (sh('agent-kit tell --help', governance=False, tier=1), 'pass'),
                                (sh('agent-kit inbox close --help', governance=False, tier=1), 'pass'),
                                (sh(f'agent-kit tell --help > {gov}', governance=False, tier=1), 'block'),
                                (sh('agent-kit inbox close -- --help', governance=False, tier=1), 'block'),
                                (write('/tmp/notes.txt', governance=False, tier=1), 'pass')],
        'AK-reply-language': [] if config.language() != 'zh' else [
            ({'event': 'turn_stop', 'reply': 'Changes now reach a window the way you chose: each window compares for itself.'}, 'block'),
            ({'event': 'turn_stop', 'reply': '已推送：`git push origin main`，CI 在 https://github.com/x/y/actions 通过。'}, 'pass'),
            ({'event': 'turn_stop', 'reply': 'OK'}, 'pass'),
            ({'event': 'turn_stop', 'reply': '已跑 contract_check source_check test_rules ci-status seat_registry.py notes_tool.py self_checks.sh，全部通过。'}, 'pass')],
        'AK-strict-readonly': [(write('/tmp/x.txt', tier=2, registered=False), 'block'),
                               (sh('env rm -rf /tmp/x', tier=2, registered=False), 'block'),
                               (sh('ls -la', tier=2, registered=False), 'pass'),
                               (dict({'event': 'before_tool', 'tool': tool('AskUserQuestion', 'other')}, tier=2, registered=False), 'pass'),
                               (sh('agent-kit propose "x"', tier=2, registered=False), 'pass'),
                               (sh('agent-kit status > /tmp/out.txt', tier=2, registered=False), 'block'),
                               (sh('agent-kit status $(touch /tmp/x)', tier=2, registered=False), 'block'),
                               (sh('grep -n "case" app.py', tier=2, registered=False), 'pass'),
                               (write('/tmp/x.txt', tier=2, registered=True), 'pass')],
    }
