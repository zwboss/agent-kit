"""Inspect local Git evidence before committing or pushing to a configured public host."""
import fnmatch
import re
import subprocess
from pathlib import Path
from urllib.parse import urlsplit

from agentkit import config, shell
from agentkit.git_inspect import git_reader


def repository_id(url):
    if '://' in url:
        try:
            parsed = urlsplit(url)
            host, path = parsed.hostname, parsed.path
            port = parsed.port
            if host and port and port != {'https': 443, 'http': 80, 'ssh': 22, 'git': 9418}.get(parsed.scheme):
                host += f':{port}'
        except ValueError:
            return None
    else:
        match = re.fullmatch(r'(?:[^/@:]+@)?([^/:]+):(.+)', url)
        if not match:
            return None
        host, path = match.groups()
    if host and path:
        return host.casefold(), path.strip('/').removesuffix('.git')


def public_url(url, hosts):
    identity = repository_id(url)
    if not identity:
        return False
    host = identity[0].split(':')[0].removesuffix('.')
    return any(host == h or host.endswith('.' + h) for h in hosts)


def patterns(entries):
    for entry in entries:
        pattern = entry.get('pattern') if isinstance(entry, dict) else entry
        yield re.compile(pattern, re.I | re.M), entry.get('label') if isinstance(entry, dict) else ''


def identity_issue(name, email, blocked, settings):
    if any(p.search(value) for p, _ in blocked for value in (name, email)):
        return 'Git identity matches a blocked identity pattern.'
    local, at, domain = email.casefold().rpartition('@')
    if settings.get('require_noreply_email', True) and not (
            at and local and domain and ('noreply' in local or domain.startswith('users.noreply.'))):
        return 'Use a noreply email for public commits.'


def content_patterns(settings):
    yield from patterns(settings.get('sensitive_patterns', []))
    if settings.get('scan_home_path', True):
        home = re.escape(str(Path.home()))
        yield re.compile(r'''(?:(?<![\w./~-])|(?<=file://))''' + home +
                         r'''(?=$|[/\s"'():,;\]}]|\.(?![\w.-]))'''), ''


def added_lines(diff):
    in_hunk = False
    for line in diff.splitlines():
        if line.startswith('diff --git '):
            in_hunk = False
        elif line.startswith('@@'):
            in_hunk = True
        elif line.startswith('+') and (in_hunk or not line.startswith('+++ ')):
            yield line[1:]


def content_issue(messages, diff, sensitive):
    for text in [*messages, '\n'.join(added_lines(diff))]:
        for pattern, label in sensitive:
            if pattern.search(text):
                message = 'The commit message or added lines contain content restricted on public remotes.'
                return f'{message} ({label})' if label else message


COMMIT_VALUES = {
    '-m': 'message', '-F': 'file', '-C': 'reuse-message', '-c': 'reedit-message', '-t': 'template',
    '--author': 'author', '--date': 'date', '--cleanup': 'cleanup', '--trailer': 'trailer',
    '--fixup': 'fixup', '--squash': 'squash', '--pathspec-from-file': 'pathspec-from-file',
}
COMMIT_VALUES.update({'--' + name: name for name in list(COMMIT_VALUES.values())})


def commit_options(args):
    values, modes, paths = {}, set(), []
    words = iter(args)
    for arg in words:
        if arg == '--':
            paths.extend(words)
            break
        if arg.startswith('--'):
            option, sep, value = arg.partition('=')
            if option in COMMIT_VALUES:
                values.setdefault(COMMIT_VALUES[option], []).append(value if sep else next(words, ''))
            else:
                modes.add(option)
        elif arg.startswith('-') and arg != '-':
            for i, flag in enumerate(arg[1:], 2):
                option = '-' + flag
                if option in COMMIT_VALUES:
                    values.setdefault(COMMIT_VALUES[option], []).append(arg[i:] or next(words, ''))
                    break
                modes.add(option)
                if flag in 'Su':  # optional attached signing key or untracked-files mode
                    break
        else:
            paths.append(arg)
    return values, modes, paths


def push_options(args):
    remote, operands, modes = '', [], set()
    words = iter(args)
    for arg in words:
        option, sep, value = arg.partition('=')
        if arg == '--':
            operands.extend(words)
            break
        if option in ('--repo', '--receive-pack', '--exec', '--push-option', '-o'):
            value = value if sep else next(words, '')
            if option == '--repo':
                remote = value
        elif arg.startswith('-'):
            modes.add(arg)
        else:
            operands.append(arg)
    if operands:
        remote = operands.pop(0)
    return remote, operands, modes


OID_RE = re.compile(r'[0-9a-f]{40}|[0-9a-f]{64}')


def fetched_tips(read, remote, urls):
    """Only exclude cached tips whose object IDs FETCH_HEAD attributes to this destination."""
    refs = read('for-each-ref', '--format=%(objectname)', 'refs/remotes/' + remote + '/').splitlines()
    destinations = {repository_id(url) for url in urls}
    if not refs or len(destinations) != 1 or None in destinations:
        return set()
    fetch_head = read('rev-parse', '--path-format=absolute', '--git-path', 'FETCH_HEAD').strip()
    try:
        records = Path(fetch_head).read_text(errors='replace').splitlines()
    except FileNotFoundError:
        return set()
    proven = set()
    for line in records:
        fields = line.split('\t', 2)
        if (len(fields) != 3 or not OID_RE.fullmatch(fields[0])
                or ' of ' not in fields[2]
                or repository_id(fields[2].rsplit(' of ', 1)[-1]) not in destinations):
            continue
        proven.add(fields[0])
    matched = proven.intersection(refs)
    for oid in proven - matched:
        try:
            contained = read('for-each-ref', f'--contains={oid}', '--count=1',
                             '--format=%(objectname)', 'refs/remotes/' + remote + '/', optional=True).strip()
        except ValueError:
            continue
        if contained:
            matched.add(oid)
    return matched


def destination(read, args, push, hosts):
    remotes = read('remote').splitlines()
    remote, specs, modes = push_options(args) if push else ('', [], set())
    if push and not remote:
        branch = read('symbolic-ref', '--short', '-q', 'HEAD', optional=True).strip()
        for key in (f'branch.{branch}.pushRemote', 'remote.pushDefault', f'branch.{branch}.remote'):
            remote = read('config', '--get', key, optional=True).strip()
            if remote:
                break
        remote = remote or (remotes[0] if len(remotes) == 1 else 'origin')
    for name in ([remote] if push else remotes):
        if name in remotes:
            urls = read('remote', 'get-url', '--push', '--all', '--', name).splitlines()
            fetch = read('remote', 'get-url', '--', name).strip()
            if any(public_url(u, hosts) for u in (urls if push else [*urls, fetch])):
                tips = fetched_tips(read, name, [fetch, *urls]) if push else set()
                return name, specs, modes, tips
        else:
            url = read('ls-remote', '--get-url', '--', name).strip()
            if public_url(url, hosts):
                return name, specs, modes, set()
    return None


PATCH_OPTIONS = ['--no-color', '--no-ext-diff', '--no-textconv', '--no-relative', '--unified=0']


def push_objects(read, specs, modes):
    """Select the source objects, including annotated tags."""
    records = read('for-each-ref', '--format=%(refname) %(objectname) %(objecttype)').splitlines()
    refs = {}
    types = {}
    for record in records:
        name, oid, kind = record.split()
        refs[name] = oid
        types[oid] = kind
    selected = set()
    if '--mirror' in modes:
        selected.update(refs.values())
    if modes & {'--all', '--branches'}:
        selected.update(oid for ref, oid in refs.items() if ref.startswith('refs/heads/'))
    if '--tags' in modes:
        selected.update(oid for ref, oid in refs.items() if ref.startswith('refs/tags/'))
    words = iter(specs)
    for spec in words:
        if spec == 'tag':
            spec = 'refs/tags/' + next(words, '')
        src = spec.lstrip('+').partition(':')[0]
        if '*' in src:
            selected.update(oid for ref, oid in refs.items() if fnmatch.fnmatchcase(ref, src))
        elif src:
            selected.add(refs.get(src) or read('rev-parse', '--verify', '--end-of-options', src + '^{object}').strip())
    return selected, types


def outgoing(read, target, blocked, sensitive, settings):
    remote, specs, modes, proven = target
    if modes & {'--delete', '-d'}:
        return None
    if not specs and read('config', '--bool', '--get', f'remote.{remote}.mirror', optional=True).strip() == 'true':
        modes = modes | {'--mirror'}
    if not specs and not modes.intersection({'--mirror', '--all', '--branches', '--tags'}):
        specs = read('config', '--get-all', f'remote.{remote}.push', optional=True).splitlines()
        if not specs:
            matching = read('config', '--get', 'push.default', optional=True).strip() == 'matching'
            specs = [':' if matching else 'HEAD']
    if any(spec in (':', '+:') for spec in specs):
        return 'Use an explicit refspec such as git push <remote> <branch> so the public push can be checked locally.'
    selected, types = push_objects(read, specs, modes)
    revisions, seen = set(), set()
    follow = ('--follow-tags' in modes or '--no-follow-tags' not in modes and
              read('config', '--bool', '--get', 'push.followTags', optional=True).strip() == 'true')
    while selected:
        oid = selected.pop()
        if oid in seen:
            continue
        seen.add(oid)
        kind = types.get(oid) or read('cat-file', '-t', oid).strip()
        if kind == 'commit':
            revisions.add(oid)
            if follow:
                tags = read('for-each-ref', '--merged=' + oid, '--format=%(objectname) %(objecttype)', 'refs/tags')
                selected.update(line.split()[0] for line in tags.splitlines() if line.endswith(' tag'))
        elif kind == 'tag':
            headers, _, message = read('cat-file', '-p', oid).partition('\n\n')
            tagger = re.search(r'^tagger (.*) <([^<>]*)> \d+ [+-]\d+$', headers, re.M)
            if not tagger:
                raise ValueError('Unknown tagger')
            issue = identity_issue(*tagger.groups(), blocked, settings) or content_issue([message], '', sensitive)
            if issue:
                return issue
            selected.add(headers.splitlines()[0].removeprefix('object '))
    if not revisions:
        return None
    revisions.update('^' + tip for tip in proven)
    # NUL delimiters keep multiline messages and patch text separate from identity fields.
    log = read('log', '--format=%x00%an%x00%ae%x00%cn%x00%ce%x00%B%x00', '--no-notes',
               '--no-show-signature', '--root', '--diff-merges=first-parent', '-p', *PATCH_OPTIONS, *revisions, '--')
    fields = log.split('\0')[1:]
    for i in range(0, len(fields), 6):
        author, email, committer, committer_email, message, diff = fields[i:i + 6]
        issue = (identity_issue(author, email, blocked, settings) or
                 identity_issue(committer, committer_email, blocked, settings) or
                 content_issue([message], diff, sensitive))
        if issue:
            return issue


def stdin_message(part, cwd):
    value = shell.literal_pipe_input(part) or None
    bodies = iter(part.bodies)
    for op, target in part.redirects:
        fd, operator = shell.redirection_parts(op)
        body = next(bodies, None) if operator in shell.HEREDOC_OPS else None
        if fd != 0:
            continue
        if operator in shell.HEREDOC_OPS:
            value = body
        elif operator == '<<<':
            value = target
        elif operator == '<':
            path = Path(shell.absolute(target, cwd))
            value = path.read_text(errors='replace') if path.is_file() else None
        else:
            value = None
    if value is None:
        raise ValueError('Unknown message input')
    return value


def pending_commit(read, part, cwd, args, blocked, sensitive, settings):
    values, modes, paths = commit_options(args)
    messages = values.get('message', []) + values.get('trailer', [])
    for filename in values.get('file', []) + values.get('template', []):
        if filename == '-':
            messages.append(stdin_message(part, cwd))
        else:
            path = read.cwd / filename
            if not path.is_file():
                raise ValueError('Unknown message file')
            messages.append(path.read_text(errors='replace'))
    if 'pathspec-from-file' in values:
        path = read.cwd / values['pathspec-from-file'][-1]
        if not path.is_file() or '--pathspec-file-nul' not in modes:
            raise ValueError('Cannot determine literal pathspecs')
        paths.extend(path.read_bytes().decode().rstrip('\0').split('\0'))
    reuse = values.get('reuse-message') or values.get('reedit-message')
    original = reuse[-1] if reuse else 'HEAD' if '--amend' in modes else ''
    author = ''
    if original:
        oid = read('rev-parse', '--verify', '--end-of-options', original + '^{commit}').strip()
        author, message = read('show', '-s', '--no-notes', '--no-show-signature',
                               '--format=%an <%ae>%x00%B', oid).split('\0', 1)
        if reuse or not (values.get('message') or values.get('file')):
            messages.append(message)
    if '--reset-author' in modes:
        author = ''
    if 'author' in values:
        author = values['author'][-1]
        if not re.fullmatch(r'.* <[^<>]+>', author):
            author = read('log', '-1', '--all', '-i', '--author=' + author, '--format=%an <%ae>').strip()
            if not author:
                raise ValueError('Unknown author')
    for ident in (author or read('var', 'GIT_AUTHOR_IDENT'), read('var', 'GIT_COMMITTER_IDENT')):
        match = re.fullmatch(r'(.*) <([^<>]*)>(?: \d+ [+-]\d+)?\s*', ident)
        if not match:
            raise ValueError('Unknown identity')
        issue = identity_issue(*match.groups(), blocked, settings)
        if issue:
            return issue

    # An unborn branch or a root amend uses the empty tree in the repository's hash format.
    rev = 'HEAD^1' if '--amend' in modes else 'HEAD'
    base = read('rev-parse', '--verify', '--quiet', rev, optional=True).strip() or read(
        'hash-object', '-t', 'tree', '--stdin').strip()
    if paths or modes & {'-a', '--all'}:
        diff = read('diff', *PATCH_OPTIONS, base, '--', *paths)
        if modes & {'-i', '--include'}:
            # The named working files replace their index versions. Only other index entries survive.
            staged = read('diff', '--cached', '--no-renames', '--no-relative', '--name-only', '-z', base, '--', *paths)
            excluded = [':(top,exclude,literal)' + p for p in staged.split('\0') if p]
            diff += read('diff', '--cached', *PATCH_OPTIONS, base, '--', *excluded)
    elif '--amend' in modes and modes & {'-o', '--only'}:
        diff = read('diff', *PATCH_OPTIONS, base, 'HEAD', '--')
    else:
        diff = read('diff', '--cached', *PATCH_OPTIONS, base, '--')
    return content_issue(messages, diff, sensitive)


IDENTITY_VARS = {'GIT_AUTHOR_NAME', 'GIT_AUTHOR_EMAIL', 'GIT_COMMITTER_NAME', 'GIT_COMMITTER_EMAIL'}


def identity_environments(parts):
    frames, entered = {}, {}
    for part, cwd in parts:
        frame = part.frame
        if frame not in frames:
            inherited = entered.get(frame.caller, {}) if frame and frame.caller else frames.get(
                frame.parent if frame else None, {})
            frames[frame] = inherited.copy()
        env = frames[frame]
        if part.name == 'unset':
            env.update({k: None for k in part.argv[1:] if k in IDENTITY_VARS})
        assignments = part.argv[1:] if part.name == 'export' else part.original if not part.argv else ()
        for word in assignments:
            key, sep, value = word.partition('=')
            if sep and key in IDENTITY_VARS:
                env[key] = value
        entered[part] = dict(env)
        yield part, cwd, env


def check(e, ctx):
    tool = e.get('tool') or {}
    if tool.get('kind') != 'shell':
        return None
    fixture = e if ctx.get('self_test') else {}
    settings = fixture.get('_test_policy', config.policy().get('github_privacy', {}))
    hosts = {h.strip().casefold() for h in settings.get('public_remotes', ['github.com']) if h.strip()}
    parts = shell.walk(tool.get('command', ''), tool.get('workdir') or e.get('cwd', ''), contextual=True)
    for part, cwd, environment in identity_environments(parts):
        if part.name != 'git' or shell.command_assignments(part).get('AGENT_KIT_ALLOW_GITHUB_SENSITIVE') == '1':
            continue
        _, sub, args = shell.git_parts(part.argv)
        if sub not in ('commit', 'push') or args[:1] in (['-h'], ['--help']):
            continue
        blocked = list(patterns(settings.get('blocked_identity_patterns', [])))
        sensitive = list(content_patterns(settings))
        try:
            if '_test_github' in fixture:
                if not fixture['_test_github']:
                    continue
                issue = (identity_issue(*fixture['_test_ident'], blocked, settings) or
                         content_issue(commit_options(args)[0].get('message', []), fixture['_test_diff'], sensitive))
            else:
                read = git_reader(part, cwd, environment)
                target = destination(read, args, sub == 'push', hosts)
                if not target:
                    continue
                if sub == 'push':
                    issue = outgoing(read, target, blocked, sensitive, settings)
                else:
                    issue = pending_commit(read, part, cwd, args, blocked, sensitive, settings)
            if issue:
                return issue
        except (OSError, ValueError, subprocess.TimeoutExpired):
            return 'Could not inspect local Git evidence for the public-remote privacy check.'
    return None


def example(command, diff='', email='noreply@example.com', public=True):
    return {'event': 'before_tool', 'tool': {'kind': 'shell', 'command': command}, '_test_github': public,
            '_test_ident': ('Example', email), '_test_diff': diff,
            '_test_policy': {'sensitive_patterns': ['example-marker'], 'scan_home_path': False}}


RULES = [dict(
    id='PK-github-privacy-guard', on=['before_tool'], check=check, action='block',
    fields={'reversible': 'yes, edit the staged content or outgoing commits and retry',
            'evidence': 'public commits carry the recorded identities, messages and added lines',
            'detect': 'configured public remote hosts, identity and content patterns, and the current home path'},
    examples=[
        (example('git commit -m example-marker'), 'block'),
        (example('git push', diff='+example-marker'), 'block'),
        (example('git commit', email='author@example.com'), 'block'),
        (example('git commit -m ready', diff='-example-marker'), 'pass'),
        (example('git push', diff='+example-marker', public=False), 'pass'),
        (example('AGENT_KIT_ALLOW_GITHUB_SENSITIVE=1 git commit -m example-marker'), 'pass'),
    ],
)]
