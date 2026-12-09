"""Keep implementation and business operations in worker windows."""
import tempfile
from pathlib import Path

from agentkit import config, shell, store


GIT_CHANGES = {
    'commit', 'push', 'worktree', 'apply', 'am', 'cherry-pick', 'merge', 'rebase', 'reset',
    'restore', 'checkout', 'switch', 'add', 'rm', 'mv', 'clean', 'revert', 'pull', 'tag', 'stash',
}
TASK_COMMANDS = [
    ['codex-task', 'start'], ['codex-task', 'send'], ['gemini-app-task', 'start'],
    ['gemini-app-task', 'send'], ['gemini-app-task', 'wait'], ['gemini-app-ask'],
]


def configured_paths(settings, key):
    return [Path(path).resolve() for item in settings.get(key, []) if (path := config.policy_path(item))]


def inside(path, roots):
    return any(path == root or root in path.parents for root in roots)


def temporary(path):
    roots = [Path(p).resolve() for p in (tempfile.gettempdir(), '/tmp', '/var/tmp')]
    if not inside(path, roots) or '.git' in path.parts or shell.repo_of(path):
        return False
    return not any((p / 'HEAD').is_file() and (p / 'objects').is_dir() and (p / 'refs').is_dir()
                   for p in (path, *path.parents))


def allowed_repository(path, allowed):
    repo = shell.repo_of(path)
    return Path(repo).resolve() in allowed if repo else inside(Path(path).resolve(), allowed)


def option_flags(args, values):
    options = iter(args)
    for arg in options:
        if arg == '--':
            break
        if arg in values or (arg.startswith('-') and not arg.startswith('--') and '-' + arg[-1] in values):
            next(options, None)
        elif arg.startswith('-'):
            yield arg


TAG_VALUES = {'-m', '-F', '-u', '--message', '--file', '--local-user', '--sort', '--format',
              '--contains', '--no-contains', '--merged', '--no-merged', '--points-at', '--trailer'}


def asks_for_help(part):
    args = part.argv[1:]
    if part.name == 'find':
        # An expression can use --help as a filename pattern or an argument to -exec.
        return args in (['-h'], ['--help'], ['--version'])
    values = {'--task', '--cwd', '--model', '--role', '--engine', '--label', '--prompt-file', '--verify-cmd',
              '--verify-timeout', '--fork', '--effort', '--browser', '--add-dir', '--cursor'}
    if part.name == 'sort':
        values = {'-o', '--output', '-k', '--key', '-t', '--field-separator', '-T', '--temporary-directory'}
    elif part.name == 'git':
        _, sub, args = shell.git_parts(part.argv)
        values = {
            'commit': {'-F', '--file', '-m', '--message', '-C', '-c', '--reuse-message', '--reedit-message',
                       '--author', '--date', '--cleanup', '--trailer', '--fixup', '--squash', '-t', '--template',
                       '--pathspec-from-file'},
            'push': {'-o', '--push-option', '--repo', '--exec', '--receive-pack'},
            'worktree': {'-b', '-B', '--reason'}, 'tag': TAG_VALUES,
            'pull': {'-s', '--strategy', '-X', '--strategy-option', '--depth', '--upload-pack'},
            'merge': {'-m', '--message', '-F', '--file', '-s', '--strategy', '-X', '--strategy-option'},
            'stash': {'-m', '--message', '--pathspec-from-file'}, 'restore': {'-s', '--source', '--pathspec-from-file'},
            'switch': {'-c', '-C', '--create', '--force-create', '--orphan', '--conflict'},
            'checkout': {'-b', '-B', '--orphan', '--conflict', '--pathspec-from-file'},
        }.get(sub, set())
    return any(flag in ('--help', '-h', '--version') for flag in option_flags(args, values))


def check(e, ctx):
    if ctx.get('governance') is not True:
        return None
    tl = e.get('tool') or {}
    cwd = tl.get('workdir') or e.get('cwd') or '.'
    settings = {} if ctx.get('self_test') else config.policy().get('ceo_guard', {})
    home = Path.home()
    governance = [store.home().resolve(), (home / '.codex/agent-kit').resolve()]
    writes = governance + configured_paths(settings, 'allowed_write_paths')
    writes.extend((home / p).resolve() for p in ('.agents/skills', '.gemini/GEMINI.md',
                                                 '.gemini/antigravity/brain', '.claude'))
    if tl.get('kind') == 'write':
        paths = tl.get('paths') or []
        for item in paths:
            path = (Path(cwd) / Path(item).expanduser()).resolve()
            if not (inside(path, writes) or temporary(path)):
                return 'Assign this project edit to a worker window.'
        if not paths:
            return 'Provide a governance write destination or assign the edit to a worker window.'
    elif tl.get('kind') == 'shell':
        allowed = governance + configured_paths(settings, 'allowed_git_repos')
        blocked = TASK_COMMANDS + [shell.words(s) for s in settings.get('blocked_commands', [])]
        for part, here in shell.walk(tl.get('command', ''), cwd, contextual=True):
            args = part.argv[1:]
            if shell.command_assignments(part).get('AGENT_KIT_CEO_HANDS_ON') == '1':
                continue
            help_requested = asks_for_help(part)
            targets = shell.redirect_targets(part, here)
            if part.name != 'git' and not help_requested:
                transfers = shell.transfer_targets(part, here)
                if transfers is None:
                    targets, _ = shell.touched(part, here, extended=True)
                else:
                    targets.extend(transfers)
            for target in targets:
                for p in shell.glob_paths(target) or [target]:
                    path = Path(p).resolve()
                    if not (inside(path, writes) or temporary(path)):
                        return 'Assign this project edit to a worker window.'
            if help_requested:
                continue
            words = [part.name, *args]
            if any(prefix and words[:len(prefix)] == prefix for prefix in blocked):
                return 'Assign this command to a worker window.'
            if part.name == 'git':
                _, sub, operands = shell.git_parts(part.argv)
                if sub not in GIT_CHANGES or (sub == 'worktree' and operands[:1] == ['list']):
                    continue
                if sub == 'stash' and operands[:1] in (['list'], ['show']):
                    continue
                if sub == 'tag' and (not operands or {'-l', '--list', '-v', '--verify'}.intersection(
                        option_flags(operands, TAG_VALUES))):
                    continue
                locations = shell.git_locations(part, here, include_linked=False)
                if sub == 'worktree':
                    locations.extend(shell.git_worktree_targets(part, here))
                if part.remote or not locations or not all(allowed_repository(p, allowed) for p in locations):
                    return 'Assign Git changes outside governance repositories to a worker window.'
    return None


def command(text, governance=True):
    return {'event': 'before_tool', 'governance': governance, 'tool': {'kind': 'shell', 'command': text}}


RULES = [dict(
    id='PK-ceo-no-hands-on-work', on=['before_tool'], check=check, action='block',
    fields={'reversible': 'yes, the task can be assigned to a worker',
            'evidence': 'the governance window requested a project edit, a task command or a Git change',
            'detect': 'governance status, resolved destinations and shell command arguments'},
    examples=[
        (command('codex-task start'), 'block'),
        (command('gemini-app-task send'), 'block'),
        (command('codex-task start', governance=False), 'pass'),
        (command('AGENT_KIT_CEO_HANDS_ON=1 gemini-app-ask'), 'pass'),
        (command('git status'), 'pass'),
    ],
)]
