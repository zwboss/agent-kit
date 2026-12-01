"""One parser for shell commands, shared by every check that reads a command (read-only, write protection,
push and force-push detection, test pipes, governance commands). `bash -c`, `eval` and the remote command of
`ssh host '...'` are parsed too.

`commands(cmd)` splits a command line into simple commands: each has its words (`argv`, wrappers such as
`env X=1`, `nohup`, `timeout 5` or `sudo` taken off), its redirections, the operator that follows it, and
its raw text (heredoc bodies included, so a path mentioned only inside a heredoc still counts). `bash -c`
scripts are parsed as well. Anything it cannot read safely is marked `opaque`, and checks treat opaque as
"may do anything".
"""
import glob
import os
import re
from pathlib import Path
import shlex

OPS = set('();<>|&')
SEPARATORS = {';', '&&', '||', '|', '&', '|&', '(', ')'}
HEREDOC = re.compile(r'<<-?\s*([\'"]?)([A-Za-z_][\w.-]*)\1')
WRAPPERS = {'nohup', 'time', 'nice', 'exec', 'builtin', 'stdbuf', 'caffeinate', 'chronic', 'unbuffer'}
SHELLS = {'bash', 'sh', 'zsh', 'dash', 'ksh'}


DATA_READERS = {'cat', 'tee'}  # a here-document they are given is text they copy, never something they run


class Cmd:
    def __init__(self, argv, redirects, sep, raw, opaque=False, bodies=(), original=None):
        self.argv, self.redirects, self.sep, self.raw, self.opaque = argv, redirects, sep, raw, opaque
        self.original = argv if original is None else original
        self.bodies = list(bodies)  # its here-documents
        self.remote = ''  # the host, for a command an ssh line runs there

    def code_text_without_bodies(self):
        text = self.raw
        for b in self.bodies:
            text = text.replace(b, ' ')
        return text

    @property
    def code_text(self):
        """The text a command may act on: its words, and its here-documents unless it only copies them."""
        if self.name not in DATA_READERS:
            return self.raw
        text = self.raw
        for b in self.bodies:
            text = text.replace(b, ' ')
        return text

    @property
    def name(self):
        return os.path.basename(self.argv[0]) if self.argv else ''

    def __repr__(self):
        return f'Cmd({self.argv!r}, {self.redirects!r}, sep={self.sep!r}{", opaque" if self.opaque else ""})'


def _heredocs(cmd):
    """Take heredoc bodies out of the command line: (text without bodies, [bodies in order])."""
    lines = cmd.split('\n')
    out, bodies, i = [], [], 0
    while i < len(lines):
        line = lines[i]
        out.append(line)
        i += 1
        for m in HEREDOC.finditer(_strip_comments(line)):
            body = []
            while i < len(lines) and lines[i].strip() != m.group(2):
                body.append(lines[i])
                i += 1
            i += 1
            bodies.append('\n'.join(body))
    return '\n'.join(out), bodies


def _strip_comments(text):
    """Drop `# ...` comments (a # that starts a word, outside quotes)."""
    out, quote, i = [], '', 0
    while i < len(text):
        ch = text[i]
        if quote:
            out.append(ch)
            if ch == '\\' and quote == '"' and i + 1 < len(text):
                out.append(text[i + 1])
                i += 1
            elif ch == quote:
                quote = ''
        elif ch in '\'"':
            quote = ch
            out.append(ch)
        elif ch == '\\' and i + 1 < len(text):
            out.append(ch + text[i + 1])
            i += 1
        elif ch == '#' and (i == 0 or text[i - 1] in ' \t\n;|&('):
            while i < len(text) and text[i] != '\n':
                i += 1
            continue
        else:
            out.append(ch)
        i += 1
    return ''.join(out)


def substitutes(text):
    """Command or process substitution outside single quotes (inside double quotes it still runs)."""
    quote, i = '', 0
    while i < len(text):
        ch = text[i]
        if quote == "'":
            if ch == "'":
                quote = ''
        elif ch == '\\':
            i += 2
            continue
        elif ch == "'" and not quote:
            quote = "'"
        elif ch == '"':
            quote = '' if quote == '"' else '"'
        elif ch == '`' or (ch in '$<>' and text[i + 1:i + 2] == '('):
            return True
        i += 1
    return False


def substitution_bodies(text):
    """The command lines inside $(...), <(...), >(...) and backticks, outside single quotes."""
    return [body for _, _, body in substitution_spans(text)]


SUBST = '__agent_kit_substitution__'


def masked(text):
    """The line with each substitution replaced by a placeholder: the commands around one are read as they
    are, and only a command that takes a substitution's output is opaque."""
    for a, b, _ in reversed(substitution_spans(text)):
        text = text[:a] + SUBST + text[b:]
    return text


def substitution_spans(text):
    """(start, end, body) of each substitution outside single quotes."""
    out, quote, i = [], '', 0
    while i < len(text):
        ch = text[i]
        if quote == "'":
            quote = '' if ch == "'" else quote
        elif ch == '\\':
            i += 2
            continue
        elif ch == "'" and quote != '"':
            quote = "'"
        elif ch == '"':
            quote = '' if quote == '"' else '"'
        elif ch == '`':
            j = text.find('`', i + 1)
            if j > i:
                out.append((i, j + 1, text[i + 1:j]))
                i = j + 1
                continue
        elif ch in '$<>' and text[i + 1:i + 2] == '(' and text[i + 2:i + 3] != '(':
            depth, j = 1, i + 2
            while j < len(text) and depth:
                depth += {'(': 1, ')': -1}.get(text[j], 0)
                j += 1
            out.append((i, j, text[i + 2:j - 1]))
            i = j
            continue
        i += 1
    return out


KEYWORDS = {'if', 'then', 'elif', 'else', 'do', 'while', 'until', '!', '{', '}', 'fi', 'done', 'esac'}


def _unwrap(argv):
    """The command a wrapper runs: `env A=1 x` -> x, `timeout 5 x` -> x, `sudo -u u x` -> x, `command x` -> x."""
    while argv:
        while argv and (re.fullmatch(r'[A-Za-z_]\w*=.*', argv[0]) or argv[0] in KEYWORDS):
            argv = argv[1:]
        if not argv or argv[0] == 'for':
            return []
        if argv[0] == 'case':
            return ['case']  # a case statement is not parsed: treated as anything
        name = os.path.basename(argv[0])
        if name == 'env':
            argv = argv[1:]
            while argv and (argv[0].startswith('-') or re.fullmatch(r'[A-Za-z_]\w*=.*', argv[0])):
                a = argv[0]
                split = a[2:] if a.startswith('-S') and len(a) > 2 else \
                    a.split('=', 1)[1] if a.startswith('--split-string=') else None
                if a in ('-S', '--split-string'):
                    split, argv = (argv[1] if len(argv) > 1 else ''), argv[1:]
                if split is not None:  # `env -S "cmd args"`: the string is the command line
                    argv = words(split) + argv[1:]
                    break
                argv = argv[2:] if a in ('-u', '-C', '--unset', '--chdir') else argv[1:]
            continue
        if name == 'command':
            if len(argv) > 1 and argv[1] in ('-v', '-V'):
                return argv
            argv = argv[1:]
            continue
        if name in WRAPPERS:
            argv = argv[1:]
            while argv and argv[0].startswith('-'):
                argv = argv[2:] if argv[0] in ('-n', '-o', '-e', '-i') else argv[1:]
            continue
        if name == 'timeout':
            argv = [a for a in argv[1:]]
            while argv and argv[0].startswith('-'):
                argv = argv[2:] if argv[0] in ('-s', '-k', '--signal', '--kill-after') else argv[1:]
            argv = argv[1:]  # the duration
            continue
        if name in ('sudo', 'doas'):
            argv = argv[1:]
            while argv and argv[0].startswith('-'):
                argv = argv[2:] if argv[0] in ('-u', '-g', '-C', '-D', '-h', '-p', '-U', '-r', '-t') else argv[1:]
            continue
        if name == 'xargs':
            argv = argv[1:]
            while argv and argv[0].startswith('-'):
                argv = argv[2:] if argv[0] in ('-I', '-L', '-n', '-P', '-s', '-d', '-E', '-a') else argv[1:]
            continue
        return argv
    return argv


REDIRECTS = {'<', '>', '>>', '>&', '&>', '&>>', '<<', '<<<', '>|', '<>', '<&'}


def commands(cmd, depth=0):
    """[Cmd] for a command line; `bash -c '<script>'` and `eval` add the commands they run."""
    text, bodies = _heredocs(cmd or '')
    text = _strip_comments(text)
    opaque = substitutes(text)
    lex = shlex.shlex(masked(text) if opaque else text, posix=True, punctuation_chars=''.join(OPS) + '\n')
    lex.whitespace = ' \t\r'
    lex.whitespace_split = True
    lex.commenters = ''
    try:
        tokens = list(lex)
    except ValueError:
        return [Cmd(text.split(), [], ';', cmd or '', opaque=True)]
    out, argv, redirects, extra = [], [], [], []
    i = 0

    def flush(sep):
        if argv or redirects:
            raw = ' '.join(argv + [t for _, t in redirects] + extra)
            out.append(Cmd(_unwrap(list(argv)), list(redirects), sep, raw, SUBST in raw, extra, argv))

    while i < len(tokens):
        tok = tokens[i]
        if tok in ('(', ')'):
            unwrapped = _unwrap(argv)
            if unwrapped and os.path.basename(unwrapped[0]) == 'find':
                argv.append(tok)  # quoted or escaped grouping in a find expression
                i += 1
                continue
        if tok and set(tok) <= OPS | {'\n'}:
            op = tok.replace('\n', '')
            if op in REDIRECTS:
                fd = argv.pop() if argv and argv[-1].isdigit() else ''
                target = tokens[i + 1] if i + 1 < len(tokens) else ''
                redirects.append((fd + op, target))
                if op == '<<' and bodies:
                    extra.append(bodies.pop(0))
                i += 2
                continue
            flush(op or ';')
            argv, redirects, extra = [], [], []
            i += 1
            continue
        argv.append(tok)
        i += 1
    flush(';')
    if depth < 3:
        for body in substitution_bodies(text) if opaque else []:
            out += commands(body, depth + 1)  # what a substitution runs is checked as a command of its own
        for c in list(out):
            if c.name in SHELLS:
                j = next((k for k, a in enumerate(c.argv) if k and re.fullmatch(r'-\w*c\w*', a)), None)
                if j is not None and j + 1 < len(c.argv):
                    out += commands(c.argv[j + 1], depth + 1)
                elif len(c.argv) == 1 or c.argv[1:] == ['-s']:
                    for body in c.bodies:
                        out += commands(body, depth + 1)
            elif c.name == 'eval' and len(c.argv) > 1:
                out += commands(' '.join(c.argv[1:]), depth + 1)
            elif c.name == 'ssh':
                remote = ssh_command(c.argv)
                if remote:
                    there = commands(remote, depth + 1)
                    for r in there:
                        r.remote = r.remote or ssh_host(c.argv)
                    out += there
    return out


SSH_VALUE = set('bcDEeFIiJLlmOopQRSWwB')


def ssh_host(argv):
    i = 1
    while i < len(argv) and argv[i].startswith('-'):
        i += 2 if len(argv[i]) == 2 and argv[i][1] in SSH_VALUE else 1
    return argv[i] if i < len(argv) else ''


def ssh_command(argv):
    """The command an `ssh [options] host command...` line runs on the other side ('' for a login)."""
    i = 1
    while i < len(argv) and argv[i].startswith('-'):
        a = argv[i]
        i += 2 if len(a) == 2 and a[1] in SSH_VALUE else 1
    return ' '.join(argv[i + 1:]) if i < len(argv) else ''


# ------------------------------------------------------------------ read-only

READ_COMMANDS = set('''ls cat head tail grep egrep fgrep rg wc sort uniq cut tr pwd echo printf date which file stat du df
jq tree basename dirname true false test [ cd diff cmp column nl less more tac realpath readlink ps uname whoami id
hostname type fold paste comm expand unexpand rev seq sleep wait
shasum sha1sum sha224sum sha256sum sha384sum sha512sum md5 md5sum cksum sum b2sum b3sum xxhsum crc32
hexdump od strings nm otool ldd printenv uptime nproc sw_vers arch groups tty getconf look
zcat gzcat bzcat xzcat zstdcat zgrep'''.split())
GIT_READ = {'status', 'log', 'diff', 'show', 'branch', 'rev-parse', 'ls-files', 'blame', 'grep', 'remote', 'describe',
            'rev-list', 'cat-file', 'shortlog', 'reflog', 'ls-tree', 'merge-base', 'tag', 'name-rev', 'config', 'worktree',
            'stash', 'version', 'help'}
GIT_VALUE_OPTIONS = ('-C', '-c', '--git-dir', '--work-tree', '--namespace', '--exec-path', '--config-env')
SED_SCRIPT = re.compile(r'''^\s*(?:(?:\d+|\$|/(?:[^/\\]|\\.)*/)(?:\s*,\s*(?:\d+|\$|/(?:[^/\\]|\\.)*/|\+\d+))?\s*!?\s*)?
    (?:[pl=dq]|s(.)(?:(?!\1)[^\\]|\\.)*\1(?:(?!\1)[^\\]|\\.)*\1[gpiImM0-9]*)?\s*$''', re.X)


def git_parts(argv):
    """(global options, subcommand, its arguments) of a git command line."""
    i, opts = 1, []
    while i < len(argv) and argv[i].startswith('-'):
        a = argv[i]
        opts.append(a)
        if a in GIT_VALUE_OPTIONS:
            opts.append(argv[i + 1] if i + 1 < len(argv) else '')
            i += 2
        else:
            i += 1
    return opts, (argv[i] if i < len(argv) else ''), argv[i + 1:]


def git_locations(c, cwd=''):
    """Git's effective working directory and any explicit repository or work tree."""
    opts, _, _ = git_parts(c.argv)
    here = absolute('.', cwd)
    paths = []
    i = 0
    while i < len(opts):
        option, _, value = opts[i].partition('=')
        i += 1
        if option in GIT_VALUE_OPTIONS and '=' not in opts[i - 1] and i < len(opts):
            value = opts[i]
            i += 1
        if value and option == '-C':
            here = absolute(value, here) or here
        elif value and option in ('--git-dir', '--work-tree'):
            paths.append(value)
    for name in ('GIT_DIR', 'GIT_WORK_TREE', 'GIT_COMMON_DIR'):
        paths.extend(re.findall(r'(?:^|\s)' + name + r'=([^\s]+)', c.raw.split(c.argv[0], 1)[0]))
    out = [here] + [absolute(p, here) for p in paths]
    for path in out[:]:
        repo = repo_of(path) if path else ''
        gitfile = Path(repo) / '.git' if repo else None
        if gitfile and gitfile.is_file():
            try:
                target = gitfile.read_text().partition('gitdir: ')[2].strip()
            except OSError:
                continue
            if target:
                out.append(absolute(target, repo))
    return [p for p in out if p]


def git_read_only(argv):
    opts, sub, args = git_parts(argv)
    if any(o == '-c' or o.startswith(('-c', '--config-env', '--exec-path')) for o in opts):
        return False  # -c can define aliases and helpers that run anything
    if sub not in GIT_READ or any(a.startswith(('--output', '--ext-diff', '-O', '--open-files-in-pager')) for a in args):
        return False
    if sub == 'branch' and any(a in ('-d', '-D', '-m', '-M', '-c', '-C', '-f', '-u', '--delete', '--move', '--copy', '--force',
                                     '--set-upstream-to', '--unset-upstream', '--edit-description') or
                               re.fullmatch(r'-[a-zA-Z]*[dDmMcCfu][a-zA-Z]*', a) for a in args):
        return False
    if sub == 'branch' and [a for a in args if not a.startswith('-')] and not any(
            a in ('-l', '--list', '-a', '-r', '--contains', '--merged', '--no-merged', '--points-at', '--show-current',
                  '-v', '-vv') for a in args):
        return False  # `git branch name` creates a branch
    if sub == 'remote' and args[:1] and args[0] not in ('-v', 'show', 'get-url', '--verbose'):
        return False
    if sub == 'tag' and (args and not set(args) <= {'-l', '--list', '-n'} and not any(a in ('-l', '--list') for a in args)):
        return False
    if sub == 'config':
        if any(a.startswith(('--add', '--replace-all', '--unset', '--rename-section', '--remove-section', '--edit'))
               or a == '-e' for a in args):
            return False
        legacy_read = any(a in ('--get', '--get-all', '--list', '-l', '--get-regexp', '--get-urlmatch') for a in args)
        modern_read = next((a for a in args if not a.startswith('-')), '') in ('get', 'list')
        if not legacy_read and not modern_read:
            return False
    if sub == 'worktree' and args[:1] != ['list']:
        return False
    if sub == 'stash' and args[:1] not in (['list'], ['show']):
        return False
    if sub == 'reflog' and args[:1] and args[0] in ('expire', 'delete', 'drop', 'write'):
        return False
    return True


def sed_read_only(argv):
    """sed only prints: no in-place edit, no script file, and every script is printing or substituting
    without the w/e flags (combined flags like -ni and attached scripts like -e's/a/b/e' included)."""
    scripts, rest, i = [], [], 1
    while i < len(argv):
        a = argv[i]
        if a.startswith('--'):
            if a.startswith(('--in-place', '--file')):
                return False
            if a.startswith('--expression='):
                scripts.append(a.split('=', 1)[1])
            elif a == '--expression':
                scripts.append(argv[i + 1] if i + 1 < len(argv) else '')
                i += 1
            i += 1
            continue
        if a.startswith('-') and len(a) > 1:
            flags = a[1:]
            for k, ch in enumerate(flags):
                if ch in 'if':
                    return False
                if ch == 'e':
                    script = flags[k + 1:]
                    if not script:
                        script, i = (argv[i + 1] if i + 1 < len(argv) else ''), i + 1
                    scripts.append(script)
                    break
            i += 1
            continue
        rest.append(a)
        i += 1
    if not scripts and rest:
        scripts = [rest[0]]
    if not scripts:
        return False
    return all(SED_SCRIPT.match(part) for s in scripts for part in re.split(r';|\n', s) if part.strip())


def simple_read_only(c, extra=()):
    if c.opaque:
        return False
    for op, target in c.redirects:
        if '>' in op and target not in ('/dev/null', '/dev/stderr', '/dev/stdout') and not (op.endswith('&') and target.isdigit()):
            return False
    w = c.argv
    if not w:
        return True
    name = c.name
    if name == 'git':
        return git_read_only(w)
    if name == 'sed':
        return sed_read_only(w)
    if name == 'find':
        return not any(a in ('-delete', '-exec', '-execdir', '-ok', '-okdir', '-fprint', '-fprint0', '-fprintf', '-fls')
                       for a in w)
    if name == 'rg':
        return not any(a.startswith('--pre') for a in w)
    if name == 'sort':
        return not any(a.startswith('--output') or (re.fullmatch(r'-[a-zA-Z]+.*', a) and 'o' in a[1:].split('=')[0]
                                                    and not a.startswith('--')) for a in w[1:])
    if name == 'uniq':
        return len([a for a in w[1:] if not a.startswith('-')]) < 2
    if name == 'tree':
        return not any(re.fullmatch(r'-[a-zA-Z]+', a) and 'o' in a[1:] for a in w[1:])
    if name == 'date':
        return not any(a in ('-s', '--set') or a.startswith('--set') for a in w)
    if name == 'hostname':
        return not [a for a in w[1:] if not a.startswith('-')]
    if name == 'file':
        return not any(a in ('-C', '--compile') for a in w)
    if name == 'command':
        return True  # only `command -v|-V` reaches here
    if name == 'plutil':
        return bool({'-p', '-lint', '-help'} & set(w)) and not \
            {'-convert', '-insert', '-replace', '-remove', '-extract', '-o', '-create'} & set(w)
    if name == 'defaults':  # macOS settings: read, read-type, domains, find; `-currentHost` / `-host h` come first
        args = [a for i, a in enumerate(w[1:], 1) if not a.startswith('-') and w[i - 1] != '-host']
        return bool(args) and args[0] in ('read', 'read-type', 'domains', 'find', 'help')
    if name == 'case':
        return False
    if name == 'agent-kit':
        sub = w[1:3]
        if sub[:1] == ['setup']:
            args = [a for a in w[2:] if a not in ('--json', '-h', '--help')]
            return not args or args in (['--level', '1'], ['--level', '2'], ['--level', '3'],
                                        ['--level=1'], ['--level=2'], ['--level=3'])
        return (sub[:1] in (['status'], ['doctor'], ['rules'], ['help'], ['--help'], ['version'], ['activity'], ['watch'], ['journal'])
                or sub in (['inbox'], ['inbox', 'list'], ['inbox', 'show'], ['seat'], ['seat', 'list'], ['memory'],
                           ['memory', 'list'], ['memory', 'lint'], ['todo'], ['todo', 'list'], ['todo', 'lint'], ['norms'],
                           ['norms', 'list'], ['norms', 'check'], ['error'], ['error', 'list']))
    return name in READ_COMMANDS or name in extra


def read_only(cmd, extra=()):
    """True when every simple command only reads and nothing is redirected into a file. Anything it cannot
    parse counts as not read-only. This is a judgment for interactive checks only: nothing is ever run
    unattended because it looks read-only (verify commands need the user's approval)."""
    cs = commands(cmd)
    return all(simple_read_only(c, extra) for c in cs)


# ------------------------------------------------------------------ what a command does

def git_subcommand(c):
    return git_parts(c.argv)[1] if c.name == 'git' else ''


def pushes(cmd):
    """The command runs `git push` (not a dry run)."""
    for c in commands(cmd):
        if git_subcommand(c) == 'push':
            args = git_parts(c.argv)[2]
            if not any(a in ('--dry-run', '-n') or re.fullmatch(r'-[a-zA-Z]*n[a-zA-Z]*', a) for a in args):
                return True
    return False


CI_FILES = ('.github/workflows/*.yml', '.github/workflows/*.yaml', '.gitlab-ci.yml', '.circleci/config.yml',
            'azure-pipelines.yml', 'bitbucket-pipelines.yml', '.travis.yml', 'Jenkinsfile', '.buildkite/pipeline.yml')


def repo_of(path):
    """The working tree a path is in (the directory holding .git), or ''."""
    p = Path(path or '.').expanduser()
    for d in [p] + list(p.parents):
        if (d / '.git').exists():
            return str(d)
    return ''


def has_ci(root):
    """The repository has a CI configuration in its working tree (an unknown repository counts as having one)."""
    if not root:
        return True
    base = Path(root)
    return any(next(iter(base.glob(g)), None) is not None for g in CI_FILES)


def push_commands(walked):
    """Non-dry-run pushes and their working trees ('' when the tree cannot be told)."""
    for c, here in walked:
        if git_subcommand(c) != 'push':
            continue
        opts, _, args = git_parts(c.argv)
        if any(a in ('--dry-run', '-n') or re.fullmatch(r'-[a-zA-Z]*n[a-zA-Z]*', a) for a in args):
            continue
        where = git_locations(c, here) if not c.remote else []
        yield c, repo_of(where[0]) if where else '', opts, args


def pushed_repos(cmd, cwd=''):
    """The working trees each real `git push` on the line pushes from."""
    return [root for _, root, _, _ in push_commands(walk(cmd, cwd))]


def force_pushes(cmd):
    for c in commands(cmd):
        if git_subcommand(c) != 'push':
            continue
        args = git_parts(c.argv)[2]
        if any(a in ('--dry-run', '-n') for a in args):
            continue
        for a in args:
            if a in ('--force', '-f') or (re.fullmatch(r'-[a-zA-Z]+', a) and 'f' in a):
                return True
            if a.startswith('+') and len(a) > 1:
                return True
            if a.startswith('--force') and not a.startswith(('--force-with-lease', '--force-if-includes')):
                return True
    return False


def pipelines(cmd):
    """Each simple command with the one it pipes into: [(producer, consumer)]."""
    cs = commands(cmd)
    return [(cs[i], cs[i + 1]) for i in range(len(cs) - 1) if cs[i].sep in ('|', '|&')]


def words(cmd):
    try:
        return shlex.split(cmd, posix=True)
    except ValueError:
        return cmd.split()


def changes_environment(c, names):
    """A wrapper or shell builtin changes identity inherited by a command."""
    if c.name in ('export', 'unset', 'local', 'declare', 'typeset', 'readonly'):
        prefix = c.argv[1:]
    elif c.argv and c.argv[0] in c.original:
        prefix = c.original[:c.original.index(c.argv[0])]
    else:
        prefix = c.original
    text = ' '.join(prefix)
    return any(re.search(r'(?<![\w-])' + name + r'(?![\w-])', text) for name in names) or (
        re.search(r'\benv\b.*(?:\s-i\b|\s--ignore-environment\b|\s-\s)', text) is not None)


def glob_paths(path):
    """Existing targets of a shell glob. Literal paths are handled by the caller."""
    return glob.iglob(path) if glob.has_magic(path) else ()


FILE_READERS = {'cat', 'head', 'tail', 'less', 'more', 'ls', 'find', 'rg', 'ag', 'ack', 'grep', 'egrep',
                'fgrep', 'tree', 'du', 'stat', 'file'}
DEFAULT_READ_CWD = {'ls', 'find', 'rg', 'ag', 'ack', 'tree', 'du'}


def mentioned_paths(c, cwd=''):
    """Paths a simple command names (arguments with a slash, dot-name or glob, and redirection targets; not the
    program itself), made absolute against `cwd`. Heredoc text counts too: a script fed to python or a shell may
    write anything it names."""
    found = []
    text = c.raw if runs_input(c) else c.code_text_without_bodies()
    text = re.sub(r'(?:^|(?<=\s))[A-Za-z_]\w*=\S*', ' ', text)  # VAR=value before the program: its environment
    raw = re.sub(r'\w+://\S+', ' ', text.replace(c.argv[0], ' ', 1) if c.argv else text)  # not the program, not a URL
    raw = re.sub(r'\$\([^)]*\)|`[^`]*`|[<>]\([^)]*\)', ' ', raw)  # a substitution is checked as a command of its own
    raw = re.sub(r'\S*\$\{?\w\S*', ' ', os.path.expandvars(raw))  # a word with a variable nothing resolves names no path
    # shlex keeps a quoted prefix and adjoining glob in one argument, even when the prefix contains spaces.
    tokens = [a for a in c.argv[1:] if '://' not in a and '$(' not in a and '`' not in a and '<(' not in a
              and (glob.has_magic(a) or not re.search(r'\s', a))] + \
        [t for _, t in c.redirects] + \
        re.findall(r'[~\w./-]*/[\w.@+-]+(?:/[\w.@+-]*)*', raw)
    for w in tokens:
        for part in re.split(r'[=:,]', w) if not w.startswith('/') else [w]:
            if '/' in part or glob.has_magic(part) or re.fullmatch(r'\.?[\w-]+\.(?:md|jsonl?|py|toml|ya?ml|txt|sh)', part):
                found.append(absolute(part, cwd))
    return [p for p in dict.fromkeys(found) if p]


def read_paths(c, cwd):
    paths = mentioned_paths(c, cwd)
    if c.name in FILE_READERS:
        for word in c.argv[1:]:
            if not word.startswith('-') and '://' not in word:
                p = absolute(word, cwd)
                if p and (word in ('.', '..', '~', 'domains', 'seats')
                          or '/' in word or glob.has_magic(word) or os.path.exists(p)):
                    paths.append(p)
    if not paths and c.name in DEFAULT_READ_CWD:
        paths.append(absolute('.', cwd))
    return list(dict.fromkeys(paths))


def recursive_reader(c):
    args = c.argv[1:]
    if c.name in ('rg', 'ag', 'ack', 'find', 'tree', 'du', 'tar', 'rsync'):
        return True
    if c.name not in ('grep', 'egrep', 'fgrep', 'ls', 'cp', 'scp', 'zip'):
        return False
    recursive = 'R' if c.name == 'ls' else '[rR]'
    return any(a == '--recursive' or re.fullmatch(r'-[a-zA-Z]*' + recursive + r'[a-zA-Z]*', a) for a in args)


def search_roots(c, cwd, named):
    """Where a recursive search walks. Search patterns and filters are not directory operands."""
    if c.name == 'find':
        roots = []
        for word in c.argv[1:]:
            if not roots and word in ('-H', '-L', '-P', '-O0', '-O1', '-O2', '-O3'):
                continue
            if word.startswith('-') or word in ('!', '(', ')'):
                break
            roots.append(absolute(word, cwd))
        return roots or [absolute('.', cwd)]
    if c.name not in ('rg', 'grep', 'egrep', 'fgrep', 'ag', 'ack'):
        return named or [cwd]

    pattern_flags = {'-e', '--regexp', '-f', '--file'}
    value_flags = pattern_flags | {
        '-g', '--glob', '--iglob', '--include', '--exclude', '--exclude-dir', '--exclude-from',
        '-t', '-T', '--type', '--type-not', '--type-add', '--type-clear', '--ignore-file', '--max-depth',
        '-A', '-B', '-C', '-m', '-j', '--after-context', '--before-context', '--context', '--max-count',
        '--threads', '--max-filesize', '--color', '--encoding', '--replace', '-r', '--pre', '--pre-glob',
    }
    operands = []
    has_pattern = False
    options = True
    args = iter(c.argv[1:])
    for arg in args:
        if options and arg == '--':
            options = False
        elif options and arg.startswith('-') and arg != '-':
            flag, assignment, _ = arg.partition('=')
            if flag in pattern_flags or flag in ('--files', '--type-list') or flag.startswith(('-e', '-f')) and not flag.startswith('--'):
                has_pattern = True
            if not assignment and flag in value_flags and not (flag == '-r' and c.name in ('grep', 'egrep', 'fgrep')):
                next(args, None)
        else:
            operands.append(arg)
    roots = operands if has_pattern else operands[1:]
    return [p for arg in roots if arg != '-' for p in [absolute(arg, cwd)] if p] if roots else [absolute('.', cwd)]


def recursive_follows_links(c):
    args = c.argv[1:]
    if c.name in ('grep', 'egrep', 'fgrep'):
        flag, long_flag = 'R', '--dereference-recursive'
    elif c.name == 'tar':
        flag, long_flag = 'h', '--dereference'
    elif c.name == 'find' and '-follow' in args:
        return True
    elif c.name in ('rg', 'find', 'ls', 'du', 'cp', 'rsync'):
        flag, long_flag = 'L', '--follow' if c.name == 'rg' else '--dereference'
    else:
        return False
    return any(a == long_flag or re.fullmatch(r'-[a-zA-Z]*' + flag + r'[a-zA-Z]*', a) for a in args)


def absolute(p, cwd=''):
    p = os.path.expandvars(os.path.expanduser(str(p).strip('\'"')))
    if not p or re.search(r'\$\{?\w', p):
        return ''  # a variable nothing here resolves: no path to judge
    if not os.path.isabs(p):
        p = os.path.join(cwd or os.getcwd(), p)
    try:
        return os.path.realpath(p)
    except OSError:
        return os.path.normpath(p)


def walk(cmd, cwd=''):
    """[(simple command, the directory it runs in)], following `cd` through the command line."""
    out, here = [], cwd or os.getcwd()
    last, env = '', {}

    def put(text):
        return re.sub(r'\$\{(\w+)\}|\$(\w+)', lambda m: env.get(m.group(1) or m.group(2), m.group(0)), text)

    for c in commands(cmd):
        c.argv, c.raw = [put(a) for a in c.argv], put(c.raw)  # OUT=/somewhere; tool --to $OUT/x writes there
        c.redirects = [(op, put(target)) for op, target in c.redirects]
        sets = c.raw.split() if not c.argv and re.fullmatch(r'(?:\w+=\S*\s*)+', c.raw.strip()) else \
            [a for a in c.argv[1:] if '=' in a] if c.name == 'export' else []
        for w in sets:
            name, _, value = w.partition('=')
            if '$' in value or SUBST in value:
                env.pop(name, None)  # set from something this cannot read: unknown from here on
            else:
                env[name] = value
        out.append((c, here))
        if c.name in ('cd', 'pushd') and c.sep in (';', '&&', '\n') and len(c.argv) > 1 and not c.argv[1].startswith('-'):
            here = absolute(last if c.argv[1] == '$_' and last else c.argv[1], here) or here  # $_: the last word before
        last = c.argv[-1] if c.argv else last
    return out


WRITERS_LAST = {'cp', 'mv', 'install', 'ln', 'rsync', 'scp'}
WRITERS_ALL = {'touch', 'mkdir', 'rm', 'rmdir', 'truncate', 'chmod', 'chown', 'tee', 'unlink', 'shred'}
KNOWN_ARGS = WRITERS_LAST | WRITERS_ALL | {'dd'}  # commands whose written paths their arguments tell


def touched_paths(c, cwd=''):
    """The paths a simple command may change: for the commands whose arguments are known (cp, mv, rm, tee, sed -i...)
    their targets (and a move's sources, which disappear), for anything else every path it names."""
    sure, named = touched(c, cwd)
    return sure + named


def touched(c, cwd=''):
    """(the paths a simple command certainly writes, the paths it names and may write). The first: redirections,
    the targets of commands whose arguments are known, what python code opens for writing, a repository git
    changes, where an inline script runs. The second: every path named by a program whose arguments are not
    known, which may just as well be its input."""
    redirected = [absolute(t, cwd) for op, t in c.redirects if '>' in op and t not in ('/dev/null', '/dev/stderr', '/dev/stdout')
                  and not (op.endswith('&') and t.isdigit())]
    if python_reads_only(c) or all(re.fullmatch(r'\w+=.*', a) for a in c.argv) or c.name in ('export', 'local', 'declare',
                                                                                            'readonly', 'unset'):
        return redirected, []  # reading code, a variable assignment: nothing written but by redirection
    if c.name == 'git':
        return write_targets(c, cwd) + redirected, []  # its repository; a commit message is text
    if c.name == 'find' and '-delete' in c.argv[1:]:
        return search_roots(c, cwd, []) + redirected, []  # any entry under the search roots may be removed
    named = python_targets(c, cwd)
    if named is not None:
        return named + redirected, []
    if inline_script(c) and not any(a.startswith('-i') for a in c.argv):
        return [absolute('.', cwd)] + redirected, []  # where it runs: the paths in its text are not told apart
    if c.name in READ_COMMANDS and c.name != 'sort':
        return redirected, []  # cat, echo, grep... write only where redirected; heredoc text is data, a substitution is its own command
    if c.opaque:
        return redirected, mentioned_paths(c, cwd)
    if c.name == 'sort':
        return [absolute(c.argv[i + 1], cwd) for i, a in enumerate(c.argv[:-1]) if a == '-o'] + redirected, []
    if c.name in ('sed', 'awk', 'gawk') and not any(a.startswith(('-i', '--in-place')) for a in c.argv):
        program = ' '.join(c.argv[1:])
        if not re.search(r'(?:^|[;{\s])w\s+\S|print[f]?\b[^;}]*>\s*\S|system\s*\(|\|\s*"', program):
            return redirected, []  # a filter: no w command, no print > file, no system()
    if c.name in WRITERS_LAST | WRITERS_ALL | {'dd', 'sed', 'perl'}:
        out = write_targets(c, cwd)
        if c.name == 'mv':
            out += [absolute(a, cwd) for a in c.argv[1:] if not a.startswith('-')]
        if c.name in ('sed', 'perl') and not out:
            return redirected, mentioned_paths(c, cwd)
        return out + redirected, []
    unpacked = archive_targets(c, cwd)
    if unpacked is not None:
        return unpacked + redirected, []
    if not_written(c):
        return redirected, []
    return redirected, mentioned_paths(c, cwd)


def not_written(c):
    """A program the policy says writes none of the paths in its arguments (policy "arguments_not_written": names
    of programs or scripts, e.g. a registry tool taking --scope <dir>). Its redirections still count."""
    from . import config
    names = set(config.policy().get('arguments_not_written') or [])
    if not names or c.opaque:
        return False
    script = next((a for a in c.argv[1:] if not a.startswith('-')), '') if INTERPRETERS.fullmatch(c.name) else ''
    return c.name in names or (bool(script) and os.path.basename(script) in names)


def archive_targets(c, cwd):
    """Where tar and unzip write: the directory they unpack into, the archive they create; [] when they only
    list. None: not one of them."""
    a = c.argv[1:]
    if c.name in ('tar', 'bsdtar', 'gtar'):
        flags = ''.join(x.lstrip('-') for i, x in enumerate(a) if not x.startswith('--') and (x.startswith('-') or i == 0))
        dirs = [a[i + 1] for i, x in enumerate(a[:-1]) if x in ('-C', '--directory')] + \
            [x.split('=', 1)[1] for x in a if x.startswith('--directory=')]
        if 'x' in flags or '--extract' in a or '--get' in a:
            return [absolute(d, cwd) for d in dirs or ['.']]
        if 'c' in flags or 'r' in flags or 'u' in flags or '--create' in a:
            files = [a[i + 1] for i, x in enumerate(a[:-1]) if x == '--file' or (not x.startswith('--') and
                     (x.startswith('-') or i == 0) and x.endswith('f'))] + [x.split('=', 1)[1] for x in a if x.startswith('--file=')]
            return [absolute(f, cwd) for f in files if f != '-']
        return []
    if c.name == 'unzip':
        if any(re.fullmatch(r'-[a-zA-Z]*[ltpZv][a-zA-Z]*', x) for x in a):
            return []
        dirs = [a[i + 1] for i, x in enumerate(a[:-1]) if x == '-d']
        return [absolute(d, cwd) for d in dirs or ['.']]
    return None


SHELL_BUILTINS = {'cd', 'test', '[', '[[', 'true', 'false', 'echo', 'printf', 'command', 'type', 'exit', 'export',
                  'set', 'read', 'source', '.', 'eval', 'exec', 'if', 'then', 'else', 'fi', 'for', 'while', 'do', 'done',
                  'case', 'esac', '!', '{', '}', '(', ')', 'pwd', 'shift', 'unset', 'trap', 'wait', 'times'}


def is_command(text):
    """A text that reads as a shell command line: every simple command in it names something that runs (a shell
    builtin, a program on PATH, an executable path). A sentence put where a command belongs does not."""
    import shutil
    cmds = commands(text or '')
    if not cmds:
        return False
    for c in cmds:
        name = c.name
        if not name or name in SHELL_BUILTINS or shutil.which(name):
            continue
        path = os.path.expanduser(name)
        if '/' in name and os.path.isfile(path) and os.access(path, os.X_OK):
            continue
        return False
    return True


INTERPRETERS = re.compile(r'python[\d.]*|node|ruby|perl|php|Rscript|julia|osascript')


def python_code(c):
    """The code a python command runs from its command line: `-c CODE`, or a heredoc fed to the interpreter as its
    script (`python3 -`, `python3 -I -`, `python3 <<EOF`); else None."""
    if not re.fullmatch(r'python[\d.]*', c.name):
        return None
    if '-c' in c.argv:
        return ' '.join(c.argv[c.argv.index('-c') + 1:])
    rest = [a for a in c.argv[1:] if a != '-']
    if any(op.startswith('<<') for op, _ in c.redirects) and all(a.startswith('-') and a not in ('-m',) for a in rest):
        return c.raw  # a heredoc fed to the interpreter: its body is in the raw text
    return None


def python_reads_only(c):
    """Python code that opens nothing for writing and calls nothing that writes."""
    code = python_code(c)
    return code is not None and not PY_WRITES.search(code)


LIT = r"""[rbf]{0,2}['"]([^'"\n]+)['"]"""
WMODE = r"""\s*,\s*(?:mode\s*=\s*)?[rbf]?['"][rbt]*[wax+]"""
PATH_WRITE = r'\.(?:write_text|write_bytes|touch|mkdir|unlink|rmdir|rename|replace|symlink_to|hardlink_to|' \
             r"""open\(\s*['"][rbt]*[wax+])"""
PY_FIRST = re.compile(r'(?:os\.remove|os\.unlink|os\.rmdir|shutil\.rmtree|os\.makedirs|os\.mkdir|\.to_(?:csv|parquet|pickle|'
                      r'json|excel|feather|hdf)|savefig|np\.save|np\.savez\w*|\.save)\(\s*' + LIT)
PY_SECOND = re.compile(r'(?:shutil\.(?:copy\w*|move)|os\.(?:rename|replace))\([^,]+,\s*' + LIT)
PY_OPEN = re.compile(r'open\(\s*' + LIT + WMODE)
PY_PATH = re.compile(r'Path\(\s*' + LIT + r'\s*\)' + PATH_WRITE)
PY_VAR = re.compile(r'(\w+)\s*=\s*(?:Path\(\s*)?' + LIT)


HOME_PATH = re.compile(r"""Path\.home\(\)((?:\s*/\s*[rbf]{0,2}['"][^'"\n]+['"])+)""")
EXPANDED = re.compile(r"""os\.path\.expanduser\(\s*([rbf]{0,2}['"]~[^'"\n]*['"])\s*\)""")
EXPANDED_PATH = re.compile(r"""(Path\(\s*[rbf]{0,2}['"]~[^'"\n]*['"]\s*\))\.expanduser\(\)""")


def literal_paths(code):
    """Code with the paths it builds from the home directory written as the literal they make:
    Path.home() / 'a' / 'b' -> Path('~/a/b'), os.path.expanduser('~/x') -> '~/x'."""
    def joined(m):
        parts = re.findall(r"""['"]([^'"\n]+)['"]""", m.group(1))
        return "Path('~/" + '/'.join(x.strip('/') for x in parts) + "')"
    code = HOME_PATH.sub(joined, code)
    return EXPANDED_PATH.sub(lambda m: m.group(1), EXPANDED.sub(lambda m: m.group(1), code))


def python_targets(c, cwd):
    """Where writing python code writes: the paths its writing calls name, literally or through a variable set
    to a literal (an open for writing, a Path written to, to_csv, savefig, a removal, a copy's or move's
    destination). A path that is only read or only part of the text written is not one. When no target can be
    told, the directory it runs in. None: not python code given on the command line."""
    code = python_code(c)
    if code is None:
        return None
    code = literal_paths(code)
    found = [m for rx in (PY_OPEN, PY_PATH, PY_FIRST, PY_SECOND) for m in rx.findall(code)]
    for var, value in PY_VAR.findall(code):
        if re.search(r'open\(\s*' + re.escape(var) + WMODE, code) or \
                re.search(r'(?:\b' + re.escape(var) + r'|Path\(\s*' + re.escape(var) + r'\s*\))' + PATH_WRITE, code):
            found.append(value)
    found = [m for m in found if '/' in m or re.search(r'\.\w{1,6}$', m)]
    return [absolute(m, cwd) for m in dict.fromkeys(found)] or [absolute('.', cwd)]


PY_WITH = re.compile(r'open\(\s*' + LIT + WMODE + r"""[^)]*\)\s+as\s+(\w+)""")


def python_writes_known(c):
    """True when every place the python code writes names its target (a literal, or a variable set to one),
    so the paths python_targets gives are all it writes. A write through anything else (a computed path,
    json.dump into a handle, a subprocess) leaves it unknown."""
    code = python_code(c)
    if code is None:
        return False
    code = literal_paths(code)
    rest = code
    for rx in (PY_OPEN, PY_PATH, PY_FIRST, PY_SECOND):
        rest = re.sub(rx.pattern.replace(LIT, r"""[rbf]{0,2}['"][^'"\n]+['"]"""), ' ', rest)
    for handle in PY_WITH.findall(code):
        rest = re.sub(r'\b' + re.escape(handle[1]) + r'\.write(?:lines)?\(', ' ', rest)
    for var, _ in PY_VAR.findall(code):
        rest = re.sub(r'open\(\s*' + re.escape(var) + WMODE, ' ', rest)
        rest = re.sub(r'(?:\b' + re.escape(var) + r'|Path\(\s*' + re.escape(var) + r'\s*\))' + PATH_WRITE, ' ', rest)
    return not PY_WRITES.search(rest)


def runs_input(c):
    """A program that runs what it is given on stdin (a shell, an interpreter): its here-document is code."""
    return c.name in SHELLS or bool(INTERPRETERS.fullmatch(c.name)) or c.name in ('eval', 'xargs', 'sqlite3', 'psql', 'mysql')


def inline_script(c):
    """Another interpreter running code given on its command line (-e, or a heredoc): what it writes is not
    told by the words in it."""
    return (bool(INTERPRETERS.fullmatch(c.name)) and not c.name.startswith('python')
            and ('-e' in c.argv or any(op.startswith('<<') for op, _ in c.redirects)))


PY_WRITES = re.compile(r"open\([^)]*,\s*(?:mode\s*=\s*)?['\"][rbt]*[wax+]|\.write\(|write_(?:text|bytes)|\bunlink\(|os\.remove|"
                       r'\brename\(|os\.replace|rmtree|mkdir|makedirs|\btouch\(|json\.dump\(|pickle\.dump\(|shutil\.|'
                       r'chmod|chown|symlink|link_to|subprocess|os\.system|popen|\bexec\s*\(|truncate|set_config|update_json|'
                       r'__import__|importlib|to_(?:csv|parquet|pickle|json|excel|feather|hdf|sql)\(|savefig|savez?\(|\.save\(', re.I)


def write_targets(c, cwd=''):
    """Paths a simple command writes, as far as its words tell (redirections are listed separately)."""
    args = [a for a in c.argv[1:] if not a.startswith('-')]
    name = c.name
    if name in WRITERS_LAST and args:
        last = args[-1]
        return [] if ':' in last.split('/')[0] else [absolute(last, cwd)]
    if name in WRITERS_ALL:
        return [absolute(a, cwd) for a in args if not (name in ('chmod', 'chown') and a is args[0])]
    if name in ('sed', 'perl') and any(a.startswith('-i') or a.startswith('--in-place') for a in c.argv):
        args = [a for a in args if a]  # BSD sed -i '' takes an empty backup suffix
        scripted = any(a in ('-e', '-f') or a.startswith('--expression') for a in c.argv)
        return [absolute(a, cwd) for a in (args if scripted else args[1:])]
    if name == 'dd':
        return [absolute(a[3:], cwd) for a in c.argv if a.startswith('of=')]
    if name == 'git':
        opts, sub, rest = git_parts(c.argv)
        if not git_read_only(c.argv):
            where = git_locations(c, cwd)[0]
            if sub == 'worktree' and rest[:1] and rest[0] in ('add', 'remove', 'move'):
                # the directory it makes or takes away is what changes; the repository only records it, unless a
                # branch there is reset (-B) or a worktree is named by its last segment, not by a path
                words, skip, resets = [], False, False
                for a in rest[1:]:
                    if skip or a.startswith('-'):
                        resets = resets or a == '-B' or (re.fullmatch(r'-[a-zA-Z]+', a) is not None and 'B' in a)
                        skip = not skip and (a in ('-b', '-B', '--reason') or bool(re.fullmatch(r'-[a-zA-Z]*[bB]', a)))
                        continue
                    words.append(a)
                made = words[:2] if rest[0] == 'move' else words[:1]
                named = all('/' in w or os.path.isdir(absolute(w, where)) for w in made[:1])
                if made and named:
                    return [absolute(w, where) for w in made] + ([where] if resets else [])
            return [where]
    return []
