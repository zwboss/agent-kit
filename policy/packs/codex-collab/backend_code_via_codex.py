"""Route direct backend code edits from an Antigravity coordinator through Codex."""
import fnmatch
import os
import re
import shlex
import subprocess
from pathlib import Path

from agentkit import config, shell, store
from agentkit.adapters import patch_paths, tool


CODE_EXTENSIONS = {
    '.py', '.swift', '.go', '.java', '.rs', '.sh', '.mjs', '.sql',
    '.c', '.cc', '.cpp', '.cxx', '.h', '.hh', '.hpp', '.hxx',
}
BACKEND_DIRS = {'server', 'backend', 'cli', 'scripts', 'bin', 'api', 'worker', 'daemon', 'services'}
TEMP_ROOTS = {Path(p).resolve() for p in ('/tmp', '/private/tmp', '/var/tmp', '/private/var/tmp')}
TOOL_COMMANDS = {
    'pytest', 'py.test', 'unittest', 'codex-task', 'agent-kit', 'npm', 'npx',
    'swiftc', 'swift', 'go', 'cargo', 'rustc', 'javac', 'java', 'make',
}
GIT_READ_COMMANDS = {
    'status', 'diff', 'log', 'show', 'branch', 'rev-parse', 'ls-files', 'grep', 'fetch', 'remote',
    'tag', 'config', 'describe', 'shortlog', 'blame', 'check-ignore', 'check-attr',
}
GIT_WORKTREE_WRITES = {'restore', 'checkout', 'apply', 'reset', 'mv', 'rm'}
GIT_WORKTREE_WIDE = {'switch', 'merge', 'pull', 'rebase', 'cherry-pick', 'revert'}
NODE_WRITE_PATH = re.compile(
    r'''\b(?:writeFile(?:Sync)?|appendFile(?:Sync)?|createWriteStream|truncate(?:Sync)?)'''
    r'''\s*\(\s*(['"])([^'"\n]+)\1'''
)
NODE_OPEN_PATH = re.compile(
    r'''\bopen(?:Sync)?\s*\(\s*(['"])([^'"\n]+)\1\s*,\s*(['"])[rbt]*[wax+][rbt+]*\3'''
)
NODE_MUTATION = re.compile(
    r'\bchild_process\b|\b(?:execSync|execFile(?:Sync)?|spawn(?:Sync)?)\s*\('
    r'|\b(?:writeFile|appendFile|createWriteStream|truncate|unlink|rm|rmdir|'
    r'rename|copyFile|cp|mkdir|chmod|chown|link|symlink)(?:Sync)?\s*\('
    # Skip commas inside a path helper before checking the explicit read mode.
    r'''|\bopen(?:Sync)?\s*\((?!(?:[^(),\n]|\([^()\n]*\))+,\s*(['"])rb?\1\s*[,)])'''
)
FIND_PATTERNS = {'-name', '-iname', '-path', '-ipath', '-wholename', '-iwholename'}
FIND_VALUE_FLAGS = shell.FIND_FILTERS | FIND_PATTERNS | {
    '-regex', '-iregex', '-lname', '-ilname', '-xtype', '-perm', '-size', '-user', '-group',
    '-uid', '-gid', '-inum', '-links', '-samefile',
    '-newer', '-anewer', '-cnewer', '-atime', '-ctime', '-mtime', '-amin', '-cmin', '-mmin',
    '-printf', '-fstype', '-context', '-regextype', '-files0-from',
    '-xattrname', '-mnewer', '-Bnewer', '-Btime', '-Bmin', '-flags',
}


def scratch_path(target):
    """Treat temporary files inside a Git worktree as project files."""
    for root in TEMP_ROOTS:
        if target != root and root not in target.parents:
            continue
        for directory in target.parents:
            if (directory / '.git').exists():
                return False
            if directory == root:
                break
        return True
    return False


def code_path(path, cwd):
    """Classify a destination after resolving relative paths and explicit exclusions."""
    target = (Path(cwd) / store.expand_path(path)).resolve()
    parts = target.parts
    home = store.expand_path(store.home()).resolve()
    if target == home or home in target.parents:
        return False
    if scratch_path(target):
        return False
    if any(parts[i].lower().lstrip('.') in ('antigravity', 'antigravity-cli')
           and parts[i + 1].lower() in ('brain', 'scratch')
           for i in range(len(parts) - 1)):
        return False
    suffix = target.suffix.lower()
    if suffix in CODE_EXTENSIONS:
        return True
    dirs = {part.lower() for part in parts[:-1]}
    return (suffix in ('.js', '.ts') and bool(dirs & BACKEND_DIRS)) or (not suffix and 'bin' in dirs)


def node_script(part):
    args = part.argv[1:]
    if '--' in args:
        args = args[:args.index('--')]
    inline = any(arg in ('--eval', '--print') or arg.startswith(('--eval=', '--print='))
                 or re.fullmatch(r'-[a-zA-Z]*[ep][a-zA-Z]*', arg)
                 for arg in args)
    return '\n'.join([*args, *part.bodies]) if inline or part.bodies else ''


def node_targets(part, cwd):
    text = node_script(part)
    return [shell.absolute(match[1], cwd) for expression in (NODE_WRITE_PATH, NODE_OPEN_PATH)
            for match in expression.findall(text)]


def git_patch_targets(text, cwd):
    paths = []
    for line in text.splitlines():
        if line.startswith('diff --git '):
            try:
                names = shlex.split(line)[2:4]
            except ValueError:
                continue
        elif line.startswith(('--- ', '+++ ')):
            names = [line[4:].split('\t', 1)[0]]
        else:
            continue
        for name in names:
            if name != '/dev/null':
                paths.append(shell.absolute(name.removeprefix('a/').removeprefix('b/'), cwd))
    return paths


def git_paths(root, *, untracked=False, include_ignored=False):
    command = ['git', '-C', root, 'ls-files', '-z']
    if untracked:
        command.append('--others')
        if not include_ignored:
            command.append('--exclude-standard')
    try:
        result = subprocess.run(command, capture_output=True, text=True, check=False, timeout=1)
    except (OSError, subprocess.TimeoutExpired):
        return []
    return [shell.absolute(path, root) for path in result.stdout.split('\0') if path] if result.returncode == 0 else []


def patch_input_file(path):
    try:
        return path.read_text(errors='replace') if path.is_file() and path.stat().st_size <= 2_000_000 else ''
    except OSError:
        return ''


def restore_index_only(args):
    staged = worktree = False
    options = iter(args)
    for arg in options:
        if arg == '--':
            break
        if arg in ('--source', '--conflict', '--pathspec-from-file', '--unified', '--inter-hunk-context'):
            next(options, None)
        elif arg in ('--staged', '--no-staged'):
            staged = arg == '--staged'
        elif arg in ('--worktree', '--no-worktree'):
            worktree = arg == '--worktree'
        elif arg.startswith('-') and not arg.startswith('--'):
            for i, flag in enumerate(arg[1:], 1):
                if flag in 'sU':  # the rest of the token (or the next token) is the option value
                    if i == len(arg) - 1:
                        next(options, None)
                    break
                if flag == 'S':
                    staged = True
                elif flag == 'W':
                    worktree = True
    return staged and not worktree


def git_targets(part, cwd):
    _, subcommand, args = shell.git_parts(part.argv)
    root = shell.git_locations(part, cwd)[0]
    outputs = []
    options = iter(args)
    for arg in options:
        if arg == '--':
            break
        if arg == '--output':
            out = next(options, '')
        elif arg.startswith('--output='):
            out = arg.partition('=')[2]
        else:
            continue
        if out:
            outputs.append(shell.absolute(out, root))
            if cwd != root:
                outputs.append(shell.absolute(out, cwd))
    if subcommand in GIT_READ_COMMANDS or '--help' in args or '-h' in args:
        return outputs
    return outputs + git_worktree_targets(part, cwd, root, subcommand, args)


def git_worktree_targets(part, cwd, root, subcommand, args):
    if subcommand == 'clean':
        if '--dry-run' in args or any(arg.startswith('-') and not arg.startswith('--') and 'n' in arg for arg in args):
            return []
        return git_paths(root, untracked=True, include_ignored=any(
            arg.startswith('-') and not arg.startswith('--') and ('x' in arg or 'X' in arg) for arg in args))
    if subcommand == 'stash':
        action = next((arg for arg in args if not arg.startswith('-')), 'push')
        if action not in ('push', 'save', 'apply', 'pop', 'branch'):
            return []
        return git_paths(root)
    if subcommand in GIT_WORKTREE_WIDE:
        return [] if '--dry-run' in args else git_paths(root)
    if subcommand not in GIT_WORKTREE_WRITES:
        return []
    if subcommand == 'apply' and '--apply' not in args and any(
            arg in ('--check', '--stat', '--numstat', '--summary') for arg in args):
        return []
    if subcommand == 'restore' and restore_index_only(args):
        return []
    tracked = git_paths(root)
    if subcommand == 'apply':
        inputs = list(part.stdin_scripts())
        if literal := shell.literal_pipe_input(part):
            inputs.append(literal)
        if part.pipe_source and part.pipe_source.name == 'cat':
            inputs.extend(patch_input_file(Path(cwd) / name) for name in part.pipe_source.argv[1:]
                          if not name.startswith('-'))
        inputs.extend(patch_input_file(Path(cwd) / name) for operator, name in part.redirects
                      if shell.redirection_parts(operator)[1] == '<')
        inputs.extend(patch_input_file(Path(root) / arg) for arg in args if not arg.startswith('-'))
        paths = [path for text in inputs for path in git_patch_targets(text, root)]
        return paths or tracked

    if subcommand == 'reset':
        return tracked if any(arg in ('--hard', '--merge', '--keep') for arg in args) else []

    has_separator = '--' in args
    if has_separator:
        specs = args[args.index('--') + 1:]
    else:
        specs = []
        skip = False
        for arg in args:
            if skip:
                skip = False
            elif arg in ('--source', '-s', '--conflict', '--pathspec-from-file'):
                skip = True
            elif not arg.startswith('-'):
                specs.append(arg)
    if subcommand == 'checkout' and not has_separator:
        # A checkout target may be a branch; tracked paths establish actual file operands.
        specs = [arg for arg in specs if any(
            fnmatch.fnmatchcase(str(path), shell.absolute(arg, root)) or
            str(path).startswith(shell.absolute(arg, root).rstrip('/') + '/') for path in tracked)]
        if not specs:
            return tracked
    paths = [shell.absolute(spec, root) for spec in specs]
    matches = []
    for path in tracked:
        for spec in paths:
            if fnmatch.fnmatchcase(str(path), str(spec)) or str(path).startswith(str(spec).rstrip('/') + '/'):
                matches.append(path)
                break
    return paths + matches


def python_test_runner(part):
    if not re.fullmatch(r'python[\d.]*', part.name):
        return False
    args = iter(part.argv[1:])
    for arg in args:
        if arg == '-m':
            return next(args, None) in ('pytest', 'unittest')
        if not arg.startswith('-') or arg in ('-', '--') or arg.startswith('-c'):
            break  # A script's own arguments cannot select the interpreter's module.
    return False


def find_exec_destinations(action, argv, here, traversal, matches):
    raw = ' '.join(argv)
    nested = shell.Cmd(shell._unwrap(list(argv)), [], ';', raw, opaque=shell.SUBST in raw, original=list(argv))
    cwds = [here]
    if action in ('-execdir', '-okdir'):
        # Relative outputs may be under any starting directory.
        cwds.extend(root for root in traversal if root and root != here)
    if not nested.argv or nested.opaque:
        yield from matches
        yield shell.absolute('.', here)
    elif nested.name == 'git':
        for cwd in cwds:
            yield from git_targets(nested, cwd)
        opts, subcommand, args = shell.git_parts(nested.argv)
        configured = any(opt.startswith(('-c', '--config-env', '--exec-path')) for opt in opts)
        external = any(arg in ('--output', '--ext-diff') or arg.startswith('--output=') for arg in args)
        read_only = (not configured and not external and
                     (shell.git_read_only(nested.argv) or subcommand in ('check-ignore', 'check-attr', 'fetch')))
        if not read_only and (configured or any('{}' in arg for arg in nested.argv)):
            yield from matches
    elif nested.name == 'node':
        for cwd in cwds:
            yield from node_targets(nested, cwd)
        # Inline code can write a matched path through process.argv without a literal filename.
        if NODE_MUTATION.search(node_script(nested)):
            yield from matches
    elif nested.name not in TOOL_COMMANDS and not python_test_runner(nested) and not shell.simple_read_only(nested):
        for cwd in cwds:
            yield from shell.touched(nested, cwd, extended=True)[0]
            yield from shell.transfer_targets(nested, cwd) or []
        yield from matches
        if action in ('-exec', '-ok'):
            yield shell.absolute('.', here)


def find_destinations(part, here):
    """Separate find's own outputs from the inputs passed to each command."""
    yield from shell.redirect_targets(part, here)
    if part.opaque:
        yield from shell.touched(part, here, extended=True)[0]
        if '-delete' in part.argv or shell.FIND_EXEC.intersection(part.argv):
            yield from shell.mentioned_paths(part, here)
        return

    roots, expr = shell.find_parts(part)
    traversal = [shell.absolute(word, here) for word in roots]
    matches = traversal + shell.mentioned_paths(part, here)
    commands = []
    args = iter(expr)
    delete = False
    for word in args:
        if word in FIND_VALUE_FLAGS or re.fullmatch(r'-newer..', word):
            value = next(args, None)
            if word in FIND_PATTERNS and value:
                matches.extend(shell.absolute(os.path.join(root, value), here) for root in traversal)
        elif word == '-delete':
            delete = True
        elif word in shell.FIND_OUTPUT:
            output = next(args, None)
            if output:
                yield shell.absolute(output, here)
            if not output or (word == '-fprintf' and next(args, None) is None):
                yield None  # An incomplete output action has no reliable destination.
                return
        elif word in shell.FIND_EXEC:
            argv = []
            for arg in args:
                if arg == ';' or (arg == '+' and word in ('-exec', '-execdir') and argv and argv[-1] == '{}'):
                    commands.append((word, argv))
                    break
                argv.append(arg)
            else:
                yield None
                return
    # A filename predicate can follow an action in the same expression.
    for action, argv in commands:
        yield from find_exec_destinations(action, argv, here, traversal, matches)
    if delete:
        yield from matches
        yield from shell.touched(part, here, extended=True)[0]


def shell_destinations(command, cwd, environment):
    for part, here in shell.walk(command, cwd, contextual=True):
        if part.remote:
            continue
        override = shell.command_assignments(part).get('AGENT_KIT_ALLOW_DIRECT_CODE',
                                                        environment.get('AGENT_KIT_ALLOW_DIRECT_CODE'))
        if override == '1':
            continue
        if part.name == 'find':
            yield from find_destinations(part, here)
            continue
        if part.name == 'git':
            yield from shell.redirect_targets(part, here)
            yield from git_targets(part, here)
            continue
        if part.name == 'node':
            yield from shell.redirect_targets(part, here)
            yield from node_targets(part, here)
            continue
        if part.name in TOOL_COMMANDS:
            yield from shell.redirect_targets(part, here)
            continue
        if shell.simple_read_only(part):
            continue
        # Positional inputs to arbitrary CLI tools are not evidence of an edit.
        writes, _ = shell.touched(part, here, extended=True)
        yield from writes
        yield from shell.transfer_targets(part, here) or []
        if part.name == 'apply_patch':
            for text in [*part.bodies, *part.argv[1:], *part.stdin_scripts()]:
                yield from (shell.absolute(path, here) for path in patch_paths(text))


def check(e, ctx):
    if e.get('harness') != 'antigravity':
        return None
    environment = {} if ctx.get('self_test') else os.environ
    tl = e.get('tool') or {}
    cwd = (tl.get('workdir') or e.get('cwd') or os.getcwd())
    if tl.get('kind') == 'write':
        if environment.get('AGENT_KIT_ALLOW_DIRECT_CODE') == '1':
            return None
        paths = tl.get('paths') or []
    elif tl.get('kind') == 'shell':
        command = tl.get('command', '')
        paths = shell_destinations(command, cwd, environment)
    else:
        return None
    if any(path is None or code_path(path, cwd) for path in paths):
        settings = config.policy().get('codex_collab') or {}
        model = settings.get('work_model', 'gpt-6.2-astra')
        return f'Route backend code edits through codex-task start --model {model}, or set AGENT_KIT_ALLOW_DIRECT_CODE=1.'
    return None


def write(path, harness='antigravity'):
    return {'event': 'before_tool', 'harness': harness, 'cwd': '/workspace',
            'tool': tool('write_file', 'write', paths=[path])}


def command(text, harness='antigravity'):
    return {'event': 'before_tool', 'harness': harness, 'cwd': '/workspace',
            'tool': tool('run_command', 'shell', command=text)}


RULES = [dict(
    id='PK-backend-code-via-codex', on=['before_tool'], check=check, action='block',
    fields={'reversible': 'yes, but a direct edit bypasses the collaboration workflow',
            'evidence': 'backend changes need an assigned implementation run',
            'detect': 'Antigravity write destinations and shell write targets'},
    examples=[
        (write('/workspace/server/app.py'), 'block'),
        (write('/workspace/src/main.c'), 'block'),
        (write('/workspace/include/api.hpp'), 'block'),
        (write('/workspace/antigravity-cli/src/app.py'), 'block'),
        (write('/workspace/api/routes.ts'), 'block'),
        (write('/workspace/bin/tool'), 'block'),
        (command('echo content > /workspace/server/app.py'), 'block'),
        (command('echo "int main() {}" > src/main.cpp'), 'block'),
        (command("apply_patch <<'PATCH'\n*** Begin Patch\n*** Update File: server/app.py\n*** End Patch\nPATCH"), 'block'),
        (command("git apply <<'PATCH'\ndiff --git a/server/app.py b/server/app.py\nPATCH"), 'block'),
        (command('node -e "require(\'fs\').writeFileSync(\'server/app.py\', \'content\')"'), 'block'),
        (command('find . -name "*.py" -exec git checkout -- {} +'), 'block'),
        (command('find . -name "*.py" -exec pytest {} + -delete'), 'block'),
        (command('find . -name "*.mjs" -exec node --test {} + > server/out.py'), 'block'),
        (command('echo AGENT_KIT_ALLOW_DIRECT_CODE=1; echo content > /workspace/server/app.py'), 'block'),
        (command('AGENT_KIT_ALLOW_DIRECT_CODE=1 echo content > /workspace/server/app.py; '
                 'echo content > /workspace/server/app.py'), 'block'),
        (write('/workspace/server/app.py', 'codex'), 'pass'),
        (write('/workspace/frontend/app.tsx'), 'pass'),
        (write('/workspace/frontend/app.ts'), 'pass'),
        (write('/workspace/.antigravity-cli/brain/plan.py'), 'pass'),
        (write('/workspace/antigravity-cli/scratch/tool.cpp'), 'pass'),
        (write('/tmp/scratch.py'), 'pass'),
        (command('pytest /workspace/server/test_app.py'), 'pass'),
        (command('find . -maxdepth 3 -name "*.test.mjs" -exec node --test {} +'), 'pass'),
        (command(r'find tests -name "*.py" -execdir pytest {} \;'), 'pass'),
        (command('git diff -- /workspace/server/app.py'), 'pass'),
        (command('/workspace/bin/tool --help'), 'pass'),
        (command('/workspace/bin/tool /workspace/server/app.py'), 'pass'),
        (command('AGENT_KIT_ALLOW_DIRECT_CODE=1 echo content > /workspace/server/app.py'), 'pass'),
        (command('AGENT_KIT_ALLOW_DIRECT_CODE=1 sh -c "echo content > /workspace/server/app.py"'), 'pass'),
    ],
)]
