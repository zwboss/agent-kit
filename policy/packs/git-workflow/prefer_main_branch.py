"""Keep development on configured main branches unless the command opts out."""
from pathlib import Path

from agentkit import config, shell
from agentkit.git_inspect import git_reader


BRANCH_ACTIONS = {
    '--list', '--show-current', '--all', '--remotes', '--contains', '--no-contains', '--merged',
    '--no-merged', '--points-at', '--delete', '--move', '--copy', '--edit-description',
    '--set-upstream-to', '--set-upstream', '--unset-upstream',
}


def created_branch(sub, args, read):
    flags = args[:args.index('--')] if '--' in args else args
    if '-h' in flags or '--help' in flags:
        return None
    if sub == 'branch':
        operands = []
        options = iter(flags)
        for arg in options:
            if arg.partition('=')[0] in BRANCH_ACTIONS or (
                    arg.startswith('-') and not arg.startswith('--') and
                    any(c in 'alrdDmMcCu' for c in arg[1:])):
                return None
            if arg in ('--format', '--sort'):
                next(options, None)
                continue
            if not arg.startswith('-'):
                operands.append(arg)
        if '--' in args:
            operands.extend(args[len(flags) + 1:])
        return next(iter(operands), None)
    if sub == 'worktree':
        if flags[:1] != ['add']:
            return None
    elif sub not in ('checkout', 'switch'):
        return None
    short = 'cC' if sub == 'switch' else 'bB'
    for i, arg in enumerate(flags):
        name, sep, value = arg.partition('=')
        if (sub == 'switch' and name in ('--create', '--force-create') or
                sub in ('switch', 'checkout') and name == '--orphan'):
            return value if sep else next(iter(flags[i + 1:]), None)
        if arg.startswith('-') and not arg.startswith('--'):
            for j, flag in enumerate(arg[1:], 2):
                if flag in short:
                    return arg[j:] or next(iter(flags[i + 1:]), None)
    if {'--no-guess', '--detach', '-d', '--patch', '-p'}.intersection(flags):
        return None
    if sub != 'worktree' and '--' in args and (sub == 'checkout' or flags):
        return None
    operands = []
    options = iter(flags[1:] if sub == 'worktree' else flags)
    for arg in options:
        if arg in ('--reason', '--conflict', '--pathspec-from-file'):
            next(options, None)
        elif not arg.startswith('-'):
            operands.append(arg)
    if '--' in args:
        operands.extend(args[len(flags) + 1:])
    implicit_name = sub == 'worktree' and len(operands) == 1
    if sub == 'worktree' and len(operands) == 2:
        branch = operands[1]
    elif len(operands) == 1:
        branch = Path(operands[0]).name if implicit_name else operands[0]
    else:
        return None
    if branch == '-':
        return None
    refs = read('for-each-ref', '--format=%(refname)', 'refs/heads', 'refs/remotes', 'refs/tags').splitlines()
    if 'refs/heads/' + branch in refs:
        return None
    if implicit_name:
        return branch
    if 'refs/tags/' + branch in refs:
        return None
    matches = [r for r in refs if r.startswith('refs/remotes/') and r.split('/', 3)[-1] == branch]
    if len(matches) == 1:
        return branch
    default = read('config', '--get', 'checkout.defaultRemote', optional=True).strip()
    return branch if default and f'refs/remotes/{default}/{branch}' in refs else None


def check(e, ctx):
    tool = e.get('tool') or {}
    if tool.get('kind') != 'shell':
        return None
    settings = {} if ctx.get('self_test') else config.policy().get('git_workflow', {})
    main = settings.get('main_branches', ['main', 'master'])
    cwd = tool.get('workdir') or e.get('cwd', '')
    for part, here in shell.walk(tool.get('command', ''), cwd, contextual=True):
        if part.name != 'git' or shell.command_assignments(part).get('AGENT_KIT_ALLOW_BRANCH') == '1':
            continue
        _, sub, args = shell.git_parts(part.argv)
        branch = created_branch(sub, args, git_reader(part, here))
        if branch and branch not in main:
            return 'Use a configured main branch or prefix this command with AGENT_KIT_ALLOW_BRANCH=1.'
    return None


def command(text):
    return {'event': 'before_tool', 'tool': {'kind': 'shell', 'command': text}}


RULES = [dict(
    id='PK-prefer-main-branch', on=['before_tool'], check=check, action='block',
    fields={'reversible': 'yes, branch creation can be retried with an explicit override',
            'evidence': 'the command requests creation of a branch outside the configured main branches',
            'detect': 'Git subcommand, creation options, branch name and command assignments'},
    examples=[
        (command('git switch -c topic'), 'block'),
        (command('git branch --list topic'), 'pass'),
        (command('git checkout -B master'), 'pass'),
        (command('AGENT_KIT_ALLOW_BRANCH=1 git worktree add -b topic ../topic'), 'pass'),
    ],
)]
