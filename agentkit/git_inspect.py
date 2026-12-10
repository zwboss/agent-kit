"""Local read-only Git queries in the directory and environment of a shell command."""
import os
import subprocess
from pathlib import Path

from . import shell


def git_reader(part, cwd, inherited=None):
    """Run only local inspection commands, in the repository and identity context of the event."""
    opts, _, _ = shell.git_parts(part.argv)
    prefix = ['git']
    words = iter(opts)
    for arg in words:
        key, sep, value = arg.partition('=')
        if key in shell.GIT_VALUE_OPTIONS and not sep:
            value = next(words, '')
        if key == '-C' and value:
            cwd = shell.absolute(value, cwd)
        elif key in ('--git-dir', '--work-tree', '-c'):
            prefix.extend([key, value])
    assignments = {**(inherited or {}), **shell.command_assignments(part)}
    environment = dict(os.environ, **{k: v for k, v in assignments.items() if k in (
        'GIT_AUTHOR_NAME', 'GIT_AUTHOR_EMAIL', 'GIT_COMMITTER_NAME', 'GIT_COMMITTER_EMAIL',
        'GIT_DIR', 'GIT_WORK_TREE', 'GIT_INDEX_FILE')})
    environment = {k: v for k, v in environment.items() if v is not None}
    environment['GIT_NO_LAZY_FETCH'] = '1'
    environment['GIT_OPTIONAL_LOCKS'] = '0'

    def read(*args, optional=False):
        result = subprocess.run([*prefix, '-c', 'core.fsmonitor=false', *args], cwd=cwd or None,
                                env=environment, stdin=subprocess.DEVNULL, capture_output=True,
                                text=True, errors='replace', timeout=1)
        missing = (optional and
                   (result.returncode == 1 and
                    (args[0] == 'config' and any(flag in args for flag in ('--get', '--get-all')) or
                     args[0] == 'symbolic-ref' and '-q' in args or
                     args[0] == 'rev-parse' and '--quiet' in args) or
                    result.returncode in (1, 128, 129) and
                    args[0] == 'for-each-ref' and any(flag.startswith('--contains=') for flag in args)))
        if result.returncode and not missing:
            raise ValueError('Git inspection failed')
        return result.stdout if result.returncode == 0 else ''
    read.cwd = Path(cwd or '.').resolve()
    return read
