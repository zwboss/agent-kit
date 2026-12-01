"""Track commits pushed this turn and look up their CI verdicts at Stop."""
import json
import os
import re
import subprocess
import time
from datetime import datetime, timezone
from urllib.parse import urlsplit

from . import adapters, shell

SHA = re.compile(r'(?:[0-9a-f]{40}|[0-9a-f]{64})')
RUN_LIMIT = 1000
QUERY_TIMEOUT = 2


def _run(argv, root, timeout, env=None):
    try:
        p = subprocess.run(argv, cwd=root, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                           errors='replace', timeout=timeout, env=env)
        return p.stdout.strip() if p.returncode == 0 else None
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None


def _git(root, *args):
    return _run(['git', *args], root, 0.5) or ''


def _github_repo(url):
    if '://' not in url:
        m = re.fullmatch(r'(?:[^@/]+@)?([^:/]+):([^:]+)', url)
        if not m:
            return ''
        host, path = m.groups()
    else:
        try:
            parsed = urlsplit(url)
            host, path = parsed.hostname, parsed.path
        except ValueError:
            return ''
        if parsed.scheme not in ('http', 'https', 'ssh', 'git'):
            return ''
    host = (host or '').lower()
    if host == 'ssh.github.com':
        host = 'github.com'
    if not host or host not in ('github.com', os.environ.get('GH_HOST', '').lower()):
        return ''
    path = path.strip('/').removesuffix('.git')
    return f'{host}/{path}' if re.fullmatch(r'[\w.-]+/[\w.-]+', path, re.ASCII) else ''


def _push_args(args):
    """The remote and refspecs for a push with individually identifiable destinations."""
    remote, words = '', []
    bulk = False
    args = iter(args)
    for arg in args:
        flag, eq, value = arg.partition('=')
        if arg == '--':
            words.extend(args)
            break
        if flag in ('--all', '--branches', '--mirror', '--tags', '--prune', '--delete', '-d'):
            bulk = True
        if flag in ('--repo', '--receive-pack', '--exec', '--push-option', '-o'):
            value = value if eq else next(args, '')
            if flag == '--repo':
                remote = value
        elif not arg.startswith('-'):
            words.append(arg)
    if not remote and words:
        remote = words.pop(0)
    return remote, None if bulk else words


def _default_remote(root, branch):
    name = branch.removeprefix('refs/heads/')
    remotes = _git(root, 'remote').splitlines()
    fetch = _git(root, 'config', '--get', f'branch.{name}.remote') or (remotes[0] if len(remotes) == 1 else 'origin')
    push = (_git(root, 'config', '--get', f'branch.{name}.pushRemote') or
            _git(root, 'config', '--get', 'remote.pushDefault') or fetch)
    return push, fetch


def _default_spec(root, branch, remote, fetch):
    if not branch:
        return ''
    mode = _git(root, 'config', '--get', 'push.default') or 'simple'
    if mode == 'current' or (mode == 'simple' and remote != fetch):
        return branch
    if mode in ('simple', 'upstream', 'tracking') and remote == fetch:
        name = branch.removeprefix('refs/heads/')
        merge = _git(root, 'config', '--get-all', f'branch.{name}.merge')
        if merge.startswith('refs/heads/') and '\n' not in merge and (mode != 'simple' or merge == branch):
            return f'{branch}:{merge}'
    return ''


def _tracking_ref(specs, branch):
    refs = set()
    for spec in specs:
        source, _, target = spec.lstrip('+^').partition(':')
        prefix, star, suffix = source.partition('*')
        if star and branch.startswith(prefix) and branch.endswith(suffix) and len(branch) >= len(prefix) + len(suffix):
            middle = branch[len(prefix):len(branch) - len(suffix)]
            target = target.replace('*', middle)
        elif source != branch:
            continue
        if spec.startswith('^'):
            return ''
        if target.startswith('refs/'):
            refs.add(target)
    return refs.pop() if len(refs) == 1 else ''


def _reported_refs(output):
    """Read changed and unchanged refs from existing Git output, with object IDs where available."""
    updates, unchanged = {}, set()
    for line in output.splitlines():
        fields = line.split('\t')
        if len(fields) == 3 and fields[0] in (' ', '+', '*', '='):
            source, _, ref = fields[1].partition(':')
            if not ref.startswith('refs/'):
                continue
            if fields[0] == '=':
                unchanged.add(ref)
                continue
            summary = fields[2]
            oid = source if fields[0] == '*' and SHA.fullmatch(source) else ''
        else:
            update = re.match(r'^\s*(?:([+*=])\s+)?(\[[^\]]+\]|[0-9a-f]+\.{2,3}[0-9a-f]+)\s+\S+\s+->\s+(\S+)', line)
            if not update:
                continue
            flag, summary, ref = update.groups()
            if flag == '=':
                unchanged.add(ref)
                continue
            if not ref.startswith('refs/'):
                if summary == '[new tag]':
                    ref = f'refs/tags/{ref}'
                elif summary == '[new branch]':
                    ref = f'refs/heads/{ref}'
            oid = ''
        new_oid = re.match(r'[0-9a-f]+\.{2,3}([0-9a-f]{4,64})(?:\s|$)', summary)
        updates.setdefault(ref, set()).add(new_oid[1] if new_oid else oid)
    return {ref: ids.pop() if len(ids) == 1 else '' for ref, ids in updates.items()}, unchanged


def _branch_pushes(root, args, reported, unchanged):
    remote, specs = _push_args(args)
    branch = _git(root, 'symbolic-ref', '-q', 'HEAD')
    fetch_remote = ''
    if not remote or not specs:
        default_remote, fetch_remote = _default_remote(root, branch)
        remote = remote or default_remote
    urls = _git(root, 'remote', 'get-url', '--push', '--all', '--', remote).splitlines()
    repo = _github_repo(urls[0]) if len(urls) == 1 else ''
    tags = {ref for ref in reported if ref.startswith('refs/tags/')}
    for ref in tags:
        yield dict(root=root, remote=remote, ref=ref, repo=repo, sha='')
    if specs is None or len(urls) != 1:
        if tags and set(reported) - tags:
            yield dict(root=root, remote='', ref='', repo='', sha='')
        return
    specs = specs or _git(root, 'config', '--get-all', f'remote.{remote}.push').splitlines()
    if not specs:
        spec = _default_spec(root, branch, remote, fetch_remote)
        if not spec:
            return
        specs = [spec]
    fetch_specs = _git(root, 'config', '--get-all', f'remote.{remote}.fetch').splitlines()
    for spec in specs:
        source, _, dest = spec.lstrip('+').partition(':')
        dest = dest or (branch if source == 'HEAD' else source)
        if dest.startswith('refs/tags/'):
            short = dest.removeprefix('refs/tags/')
            if dest not in tags and dest not in unchanged and (short in reported or not reported and short not in unchanged):
                yield dict(root=root, remote=remote, ref=dest, repo=repo, sha='')
            continue
        if not source or not dest or '*' in spec or (dest.startswith('refs/') and not dest.startswith('refs/heads/')):
            yield dict(root=root, remote='', ref='', repo='', sha='')
            continue
        ref = dest if dest.startswith('refs/heads/') else f'refs/heads/{dest}'
        short = ref.removeprefix('refs/heads/')
        if ref in unchanged or (ref not in reported and short not in reported and (reported or short in unchanged)):
            continue
        oid = reported.get(ref) or reported.get(short)
        sha = oid if oid and SHA.fullmatch(oid) else _git(root, 'rev-parse', '--verify', '--end-of-options',
                                                          f'{oid or source}^{{commit}}')
        if oid:
            confirmed = sha.startswith(oid)
        else:
            tracking = _tracking_ref(fetch_specs, ref)
            # A mismatched (or absent) tracking ref cannot establish which commit was pushed.
            confirmed = bool(tracking) and sha == _git(root, 'show-ref', '--verify', '--hash', tracking)
        yield dict(root=root, remote=remote, ref=ref, repo=repo, sha=sha if confirmed and SHA.fullmatch(sha) else '')


def successful_pushes(command, cwd, exit_code, response):
    """Only the status of a simple push or a shell chain known to have executed it is sufficient."""
    if exit_code != 0 or not shell.pushes(command):
        return [], {}, set()
    walked = shell.walk(command, cwd)
    for i, (cmd, _) in enumerate(walked):
        if cmd.opaque or (cmd.sep != '&&' and i < len(walked) - 1 and cmd.name not in ('cd', 'pushd')):
            return [], {}, set()  # later commands could mask failure or a skipped push
        if cmd.sep not in ('&&', ';') or cmd.name in ('exit', 'return', 'if', 'then', 'else', 'for', 'while', 'case'):
            return [], {}, set()
    output = _text(response)
    if isinstance(response, dict) and isinstance(response.get('stderr'), str):
        output += '\n' + response['stderr']
    if re.search(r'(?m)^\s*!\t|^\s*!\s+\[(?:remote )?(?:rejected|failure)\]|^error: failed to push some refs', output):
        return [], {}, set()
    pushes = list(shell.push_commands(walked))
    reported, unchanged = _reported_refs(output) if len(pushes) == 1 else ({}, set())
    if len(pushes) == 1 and not reported and (unchanged or any(line.strip() == 'Everything up-to-date'
                                                             for line in output.splitlines())):
        return [], {}, set()
    return pushes, reported, unchanged


def record_pushes(state, pushes, reported, unchanged, before):
    changed = False
    if isinstance(before, (int, float)):
        before = {'at': before}  # a pending PreToolUse recorded by the previous version
    for cmd, root, opts, args in pushes:
        if not shell.has_ci(root):
            continue
        entries = []
        if root and not cmd.opaque and len(opts) % 2 == 0 and all(opt == '-C' for opt in opts[::2]):
            entries = list(_branch_pushes(root, args, reported, unchanged))
        for push in entries or [dict(root=root, remote='', ref='', repo='', sha='')]:
            # A newer push to this branch supersedes the earlier head. Other branches still need a verdict.
            key = json.dumps([push['repo'].lower() or [push['root'], push['remote']], push['ref']])
            push['started'] = before.get('at')
            push['before_run_ids'] = [run_id for repo, run_id in before.get('runs', []) if repo == push['repo'].lower()]
            state['ci_pushes'][key] = push
        changed = True
    if changed:
        state.update(pushed=True, ci_checked=False, ci_status='', ci_run={})
    return changed


def _timestamp(value):
    try:
        parsed = datetime.fromisoformat(value.replace('Z', '+00:00')) if isinstance(value, str) else None
        return parsed.timestamp() if parsed and parsed.tzinfo else None
    except (ValueError, OverflowError, OSError):
        return None


def _succeeded(row):
    return row.get('status') == 'completed' and row.get('conclusion') == 'success'


def _remember_runs(state, repo, rows):
    """Keep recent run IDs observed in this session for the next push's time boundary."""
    if not repo:
        return
    repo = repo.lower()
    ids = {row.get('databaseId') for row in (rows if isinstance(rows, list) else [rows])
           if isinstance(row, dict) and type(row.get('databaseId')) is int and row['databaseId'] > 0}
    if not ids:
        return
    recent = [pair for pair in state.get('ci_seen_runs', []) if pair[0] != repo or pair[1] not in ids]
    state['ci_seen_runs'] = (recent + [[repo, run] for run in sorted(ids)])[-RUN_LIMIT:]


def _run_rows(rows, push, *, complete):
    """Classify runs for the pushed SHA and branch from the second in which the push began."""
    if isinstance(rows, dict):
        rows = [rows]
    if not isinstance(rows, list):
        return '', None
    complete = complete and all(isinstance(r, dict) and isinstance(r.get('headSha'), str) for r in rows)
    branch, started = push['ref'].removeprefix('refs/heads/'), push.get('started')
    if started is None:
        return '', None
    push_second = int(started)
    before_ids = set(push.get('before_run_ids', []))
    matched = []
    for row in rows:
        if not isinstance(row, dict) or row.get('headSha') != push['sha']:
            continue
        head = row.get('headBranch')
        if not isinstance(head, str) or not head:
            complete = False
            continue
        if head != branch:
            continue
        created = _timestamp(row.get('createdAt'))
        if created is None:
            complete = False
        elif int(created) > push_second:
            matched.append(row)
        elif int(created) == push_second:
            run_id = row.get('databaseId')
            if type(run_id) is not int or run_id <= 0:
                complete = False
            elif run_id not in before_ids:
                matched.append(row)
    if complete and not matched:
        return 'missing', None
    waiting = None
    for row in matched:
        status, conclusion = row.get('status'), row.get('conclusion')
        if status == 'completed' and conclusion and conclusion != 'success':
            return 'failed', None
        if status in ('queued', 'in_progress', 'requested', 'waiting', 'pending'):
            run_id = row.get('databaseId')
            waiting = run_id if type(run_id) is int and run_id > 0 else (waiting or 0)
    if waiting is not None:
        return 'pending', waiting
    if complete and matched and all(_succeeded(row) for row in matched):
        return 'success', None
    return '', None


def _json(output):
    try:
        return json.loads(output)
    except (TypeError, ValueError):
        return None


def _text(response):
    if isinstance(response, dict):
        for key in ('stdout', 'output', 'text'):
            if isinstance(response.get(key), str):
                return response[key]
        response = response.get('content')
    if isinstance(response, list):
        response = adapters.text_of(response)
    if isinstance(response, str) and response.startswith('Chunk ID: '):
        parts = re.split(r'\n(?:Final output|Output):\n', response, maxsplit=1)
        return parts[-1]
    return response if isinstance(response, str) else ''


def _cli_status(output, sha):
    # ci-status reports all checks as '<sha> <check>: <verdict>', sometimes followed by a URL.
    sha_token = re.compile(rf'(?<![0-9a-f]){re.escape(sha)}(?![0-9a-f])', re.I)
    verdict = re.compile(rf'{re.escape(sha)}\s+.+?:\s*([\w -]+|[✓✗])(?:\s+https?://\S+)?', re.I)
    statuses = set()
    for line in output.splitlines():
        if sha_token.search(line):
            match = verdict.fullmatch(line.strip())
            statuses.add('_'.join(match[1].lower().split()) if match else '')
    if statuses & {'failure', 'fail', 'failed', 'cancelled', 'timed_out', 'action_required', '✗'}:
        return 'failed', None
    if statuses & {'queued', 'pending', 'in_progress', 'running', 'waiting'}:
        return 'pending', None
    if statuses and statuses <= {'success', 'pass', 'passed', '✓'}:
        return 'success', None
    return ('', None) if statuses else None


def _gh_repo_arg(args):
    for i, arg in enumerate(args):
        flag, eq, value = arg.partition('=')
        if flag in ('-R', '--repo'):
            return value if eq else args[i + 1] if i + 1 < len(args) else ''
    return ''


def _check_repo(root, args):
    explicit = _gh_repo_arg(args) or os.environ.get('GH_REPO', '')
    if explicit:
        host = os.environ.get('GH_HOST') or 'github.com'
        return explicit if explicit.count('/') == 2 else f'{host}/{explicit}'
    remotes = _git(root, 'remote').splitlines() if root else []
    return _github_repo(_git(root, 'remote', 'get-url', '--', remotes[0])) if len(remotes) == 1 else ''


def _unfiltered_list(args, rows, push):
    """Only an unfiltered, uncapped list can confirm every run (filtering to the pushed SHA is fine)."""
    if not isinstance(rows, list):
        return False
    opts = iter(args)
    limit = 20
    for arg in opts:
        flag, eq, value = arg.partition('=')
        if flag in ('--repo', '-R', '--json', '--commit', '-c', '--branch', '-b', '--limit', '-L'):
            value = value if eq else next(opts, '')
            if flag in ('--commit', '-c') and value != push['sha']:
                return False
            if flag in ('--branch', '-b') and value != push['ref'].removeprefix('refs/heads/'):
                return False
            if flag in ('--limit', '-L'):
                if not value.isascii() or not value.isdecimal() or len(value) > 4:
                    return False
                limit = int(value)
        else:
            return False
    return len(rows) < min(limit, RUN_LIMIT)


def record_check(state, command, cwd, response):
    """Keep fallback evidence for a push, or return a standalone CI verdict for the journal."""
    if not (output := _text(response)):
        return
    for cmd, here in shell.walk(command, cwd):
        if cmd.remote or cmd.opaque:
            continue
        args = cmd.argv[1:]
        is_gh = cmd.name == 'gh' and (args[:2] == ['pr', 'checks'] or args[:1] == ['run'] and
                                     args[1:2] in (['list'], ['view'], ['watch']))
        if cmd.name != 'ci-status' and not is_gh:
            continue
        root = shell.repo_of(shell.absolute('.', here))
        rows, target = None, ''
        if is_gh and not re.search(r'\bGH_(?:HOST|REPO)=', command):
            rows = _json(output)
            if isinstance(rows, (list, dict)):
                target = _check_repo(root, args)
                _remember_runs(state, target, rows)
        if not state.get('pushed'):
            # A standalone CI check can still go in the journal without certifying a push.
            bad = r':\s*(?:failure|failed|cancelled|timed[_ ]out|action_required)\b|✗|\bX\s+\S+.*\bfailed\b|^\s*fail\b'
            if re.search(bad, output, re.I | re.M):
                return False
            if re.search(r'\bsuccess\b|\bpass(?:ed)?\b|✓', output, re.I):
                return True
            continue
        for push in state['ci_pushes'].values():
            sha, repo = push['sha'], push['repo']
            if not sha or root != push['root'] or push.get('started') is None:
                continue
            if is_gh:
                if not target or target.lower() != repo.lower():
                    continue
                complete = args[:2] == ['run', 'list'] and _unfiltered_list(args[2:], rows, push)
                status, run = _run_rows(rows, push, complete=complete)
                evidence = rows if isinstance(rows, list) else [rows]
                if any(isinstance(row, dict) and row.get('headSha') == sha and not _succeeded(row) for row in evidence):
                    push.pop('fallback', None)
                    if status == 'success':
                        continue
            else:
                result = _cli_status(output, sha)
                if result is None:
                    continue
                status, run = result
                if not status:
                    push.pop('fallback', None)
            if status and (status != 'success' or cmd.sep not in ('|', '|&')):
                push['fallback'] = (status, run)


def refresh(state):
    """One short budget for all repositories. A failed lookup ends automatic queries for this turn."""
    if not state.get('pushed'):
        return
    deadline = time.monotonic() + QUERY_TIMEOUT
    env = {**os.environ, 'GH_PROMPT_DISABLED': '1', 'GH_NO_UPDATE_NOTIFIER': '1'}
    statuses, queried, waiting, missing = [], {}, {}, {}
    for push in state['ci_pushes'].values():
        repo, sha = push['repo'], push['sha']
        branch, started = push['ref'].removeprefix('refs/heads/'), push.get('started')
        key = (repo.lower(), sha, branch, started)
        if key not in queried:
            left = deadline - time.monotonic()
            queried[key] = None
            if repo and sha and branch and started is not None and left > 0 and not state['ci_query_failed']:
                since = datetime.fromtimestamp(started, timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
                rows = _json(_run(['gh', 'run', 'list', '--repo', repo, '--commit', sha, '--branch', branch,
                                   '--created', f'>={since}', '--limit', str(RUN_LIMIT),
                                   '--json', 'headSha,headBranch,createdAt,status,conclusion,databaseId'],
                                  push['root'], left, env))
                if isinstance(rows, list):
                    _remember_runs(state, repo, rows)
                    queried[key] = _run_rows(rows, push, complete=len(rows) < RUN_LIMIT)
                else:
                    state['ci_query_failed'] = True
        fallback = push.get('fallback', ('', None)) if started is not None else ('', None)
        status, run = queried[key] if queried[key] is not None else fallback
        statuses.append(status)
        if status == 'pending' and (not waiting or (run and not waiting['id'])):
            waiting = dict(id=run, sha=sha, repo=repo)
        if status == 'missing' and not missing:
            missing = dict(sha=sha)
    checked = bool(statuses) and all(x == 'success' for x in statuses)
    status = 'failed' if 'failed' in statuses else 'pending' if waiting else 'missing' if missing else 'success' if checked else ''
    state.update(ci_checked=checked, ci_run=waiting or missing, ci_status=status)
