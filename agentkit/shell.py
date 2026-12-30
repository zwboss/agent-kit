"""One parser for shell commands, shared by every check that reads a command (read-only, write protection,
push and force-push detection, test pipes, governance commands). `bash -c`, `eval` and the remote command of
`ssh host '...'` are parsed too.

`commands(cmd)` splits a command line into simple commands: each has its words (`argv`, wrappers such as
`env X=1`, `nohup`, `timeout 5` or `sudo` taken off), its redirections, the operator that follows it, and
its raw text (heredoc bodies included, so a path mentioned only inside a heredoc still counts). `bash -c`
scripts are parsed as well. Anything it cannot read safely is marked `opaque`, and checks treat opaque as
"may do anything".
"""
import os
import re
import shlex
import stat
from pathlib import Path
from typing import NamedTuple

from . import wildcards

WRAPPERS = {'nohup', 'time', 'nice', 'exec', 'builtin', 'stdbuf', 'caffeinate', 'chronic', 'unbuffer'}
SHELLS = {'bash', 'sh', 'zsh', 'dash', 'ksh'}


DATA_READERS = {'cat', 'tee'}  # a here-document they are given is text they copy, never something they run


class ShellFrame:
    """A shell's directory and variables are inherited at entry."""
    def __init__(self, parent=None, caller=None, unknown=False, substitution=False, assignment=None):
        self.parent, self.caller, self.unknown = parent, caller, unknown
        self.substitution = substitution
        self.assignment = assignment
        self.background_cd = False
        outer = caller.frame if caller else parent
        self.in_substitution = substitution or bool(outer and outer.in_substitution)


class Cmd:
    def __init__(self, argv, redirects, sep, raw, opaque=False, bodies=(), original=None, piped_input=False):
        self.argv, self.redirects, self.sep, self.raw, self.opaque = argv, redirects, sep, raw, opaque
        self.original = argv if original is None else original
        self.bodies = list(bodies)  # its here-documents
        self.piped_input = piped_input
        self.pipe_source = None
        self.remote = ''  # the host, for a command an ssh line runs there
        self.cwd_known = True
        self.frame = None
        self.parsed_script = False
        self.incomplete = False
        self.conditional = False
        self.in_pipeline = False
        self.uncertain_expansion = False

    def code_text_without_bodies(self):
        return self.raw.removesuffix(' ' + ' '.join(self.bodies)) if self.bodies else self.raw

    def stdin_scripts(self):
        """Literal scripts supplied on stdin by here-documents or here-strings."""
        bodies = iter(self.bodies)
        for op, target in self.redirects:
            fd, operator = redirection_parts(op)
            if operator in HEREDOC_OPS:
                body = next(bodies, '')
                if fd == 0:
                    yield body
            elif operator == '<<<' and fd == 0:
                yield target

    @property
    def code_text(self):
        """The text a command may act on: its words, and its here-documents unless it only copies them."""
        return self.code_text_without_bodies() if self.name in DATA_READERS else self.raw

    @property
    def name(self):
        return os.path.basename(self.argv[0]) if self.argv else ''

    def __repr__(self):
        return f'Cmd({self.argv!r}, {self.redirects!r}, sep={self.sep!r}{", opaque" if self.opaque else ""})'


SUBST = '__agent_kit_substitution__'
REDIRECTS = {'<', '>', '>>', '>&', '&>', '&>>', '<<', '<<-', '<<<', '>|', '<>', '<&'}
OPERATOR = re.compile(r'&>>|<<<|<<-|&&|\|\||\|&|>>|>&|&>|<<|>\||<>|<&|[();<>|&\n]')
HEREDOC_OPS = {'<<', '<<-'}


class ShellWord(str):
    """A decoded shell word with a mask for quoted or escaped characters."""
    def __new__(cls, text, quoted=None, *, process=False):
        word = super().__new__(cls, text)
        word.quoted = quoted if quoted is not None else (True,) * len(text)
        word.process = process
        return word

    def __getitem__(self, index):
        value = super().__getitem__(index)
        return ShellWord(value, self.quoted[index]) if isinstance(index, slice) else value

    def first_glob(self):
        return next((i for i, ch in enumerate(self) if ch in '*?[' and not self.quoted[i]), None)


class ShellPath(str):
    """A literal path and its optional shell expansion pattern."""
    def __new__(cls, text, pattern, entry=None, *, cwd_known=True):
        path = super().__new__(cls, text)
        path.pattern = pattern
        path.entry = entry if entry is not None else text
        path.cwd_known = cwd_known and getattr(text, 'cwd_known', True)
        return path


class Token(NamedTuple):
    value: str
    start: int
    end: int
    operator: bool = False
    substitutions: tuple = ()


def _parenthesized(text, start):
    depth, end, quote = 1, start + 1, ''
    while end < len(text):
        ch = text[end]
        if ch == '\\' and quote != "'":
            end += 2
            continue
        if quote == ch:
            quote = ''
        elif not quote and ch in "'\"":
            quote = ch
        elif not quote and ch in '()':
            depth += 1 if ch == '(' else -1
            if not depth:
                return end + 1, text[start + 1:end]
        end += 1
    return None


def _substitution(text, i, quote):
    """End and body of a command or process substitution starting at i."""
    ch = text[i]
    if ch == '`':
        end = i + 1
        while end < len(text) and text[end] != '`':
            end += 2 if text[end] == '\\' else 1
        if end < len(text):
            return end + 1, text[i + 1:end]
    elif (ch == '$' or (not quote and ch in '<>')) and text[i + 1:i + 2] == '(':
        return _parenthesized(text, i + 1)
    return None


def _word(text, i, *, delimiter=False):
    value, quoted, start, quote, process = [], [], i, '', False
    substitutions = []

    def add(part, protected):
        value.append(part)
        quoted.extend([protected] * len(part))

    while i < len(text):
        ch = text[i]
        if ch == quote:
            quote = ''
        elif quote == "'":
            add(ch, True)
        elif ch in "'\"" and not quote:
            quote = ch
        elif ch == '\\' and (not quote or text[i + 1:i + 2] in ('$', '`', '"', '\\', '\n')):
            i += 1
            if i == len(text):
                raise ValueError('incomplete escape')
            if text[i] != '\n':
                add(text[i], True)
        else:
            sub = _substitution(text, i, quote) if not delimiter else None
            if sub:
                end, body = sub
                if i == start and ch in '<>':
                    process = True
                add(SUBST, bool(quote))
                if text.startswith('$((', i):
                    _arithmetic_substitutions(body, substitutions)
                else:
                    substitutions.append(body)
                i = end
                continue
            if not quote and ch in ' \t\r\n();<>|&':
                break
            add(ch, bool(quote))
        i += 1
    if quote or i == start:
        raise ValueError('unclosed quote')
    decoded = ''.join(value)
    word = ShellWord(decoded, tuple(quoted), process=process and decoded == SUBST)
    return Token(word, start, i, substitutions=tuple(substitutions))


def _arithmetic_substitutions(text, substitutions):
    """Arithmetic operators are data, but shell substitutions in the expression still run."""
    i = 0
    while i < len(text):
        sub = _substitution(text, i, '') if text[i] in '$`' else None
        if not sub:
            i += 2 if text[i] == '\\' else 1
            continue
        end, body = sub
        if text.startswith('$((', i):
            _arithmetic_substitutions(body, substitutions)
        else:
            substitutions.append(body)
        i = end


def _expression(text, i):
    """A conditional or arithmetic command at the start of a simple command."""
    substitutions = []
    if text.startswith('((', i):
        group = _parenthesized(text, i)
        if group and group[1].startswith('(') and group[1].endswith(')'):
            end, body = group
            _arithmetic_substitutions(body, substitutions)
            return Token('((', i, end, substitutions=tuple(substitutions))
    elif text.startswith('[[', i) and text[i + 2:i + 3] in (' ', '\t', '\n', '\r'):
        pos = i + 2
        while pos < len(text):
            if text[pos] == '#':
                end = text.find('\n', pos)
                pos = len(text) if end < 0 else end
                continue
            if text[pos] in ' \t\n\r' or (text[pos] in '();<>|&' and text[pos:pos + 2] not in ('<(', '>(')):
                pos += 1
                continue
            part = _word(text, pos)
            substitutions.extend(part.substitutions)
            if text[pos:part.end] == ']]':
                return Token('[[', i, part.end, substitutions=tuple(substitutions))
            pos = part.end
        raise ValueError('unclosed conditional')
    return None


def _lex(text):
    """Keep operators distinct from words, and take heredoc bodies out before reading more shell syntax."""
    tokens, substitutions, bodies, pending = [], [], {}, []
    i, command_start, redirect_operand = 0, True, False
    while i < len(text):
        if text[i] in ' \t\r':
            i += 1
            continue
        if text.startswith('\\\n', i):
            i += 2
            continue
        if text[i] == '#':
            end = text.find('\n', i)
            i = len(text) if end < 0 else end
            continue
        op = OPERATOR.match(text, i)
        previous = tokens[-1] if tokens else None
        delimiter = previous and previous.operator and previous.value in HEREDOC_OPS
        token = _expression(text, i) if command_start and not redirect_operand else None
        if token is None:
            if op and (delimiter or text[i:i + 2] not in ('<(', '>(')):
                token = Token(op[0], i, op.end(), True)
            else:
                token = _word(text, i, delimiter=delimiter)
        substitutions.extend(token.substitutions)
        if token.operator:
            redirect_operand = token.value in REDIRECTS
            if not redirect_operand:
                command_start = True
        elif redirect_operand:
            redirect_operand = False
        elif text[token.start:token.end] not in EXPRESSION_PREFIXES:
            command_start = False
        i = token.end
        tokens.append(token)
        if delimiter and not token.operator:
            pending.append((previous, token.value))
        if token.operator and token.value == '\n' and pending:
            for redirect, marker in pending:
                start = i
                while i < len(text):
                    end = text.find('\n', i)
                    end = len(text) if end < 0 else end
                    line = text[i:end]
                    if (line.lstrip('\t') if redirect.value == '<<-' else line) == marker:
                        break
                    i = min(end + 1, len(text))
                bodies[redirect.start] = text[start:i].removesuffix('\n')
                i = min(end + 1, len(text)) if i < len(text) else len(text)
            pending.clear()
    return tokens, substitutions, bodies


KEYWORDS = {'if', 'then', 'elif', 'else', 'do', 'while', 'until', '!', '{', '}', 'fi', 'done', 'esac'}
EXPRESSION_PREFIXES = KEYWORDS | {'for'}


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


def _shell_script_index(c):
    if c.name in SHELLS:
        flag = next((i for i, arg in enumerate(c.argv[1:], 1) if re.fullmatch(r'-\w*c\w*', arg)), None)
        if flag is not None and flag + 1 < len(c.argv):
            return flag + 1
    return None


def shell_script_arg(c):
    index = _shell_script_index(c)
    return c.argv[index] if index is not None else None


DIRECTORY_COMMANDS = {'cd', 'pushd', 'popd'}
CONTROL_START = {'if', 'while', 'until', 'for', 'case'}


def _control_words(c):
    for word in c.original:
        if word not in KEYWORDS and word not in CONTROL_START:
            break
        yield word


def _background_lists(parent, steps, flows):
    """An ampersand backgrounds a complete AND-OR list, including child groups."""
    start, blocks, result = 0, [], []
    for c, sep in steps:
        if isinstance(c, Cmd):
            for word in _control_words(c):
                if word in CONTROL_START or word == '{':
                    blocks.append(start)
                    start = len(result)
                elif word in ('fi', 'done', 'esac', '}') and blocks:
                    start = blocks.pop()
        result.append((c, sep))
        if sep == '&':
            child = ShellFrame(parent=parent)
            child.background_cd = isinstance(c, Cmd) and c.name in DIRECTORY_COMMANDS
            flows[child] = result[start:]
            for item, _ in flows[child]:
                if isinstance(item, ShellFrame):
                    item.parent = child
                else:
                    item.frame = child
            result[start:] = [(child, '&')]
        if sep not in ('&&', '||', '|', '|&') and sep not in REDIRECTS:
            start = len(result)
    flows[parent] = result


def _directory_flow(steps):
    """Mark uncertain entries within one shell. A parenthesized group is one step in its parent."""
    # A branch or loop can take another path through the entire construct.
    # Locate the first such construct that can change this shell's directory.
    blocks, braces = [], []
    uncertain_from = len(steps)
    previous = ''
    for index, (c, sep) in enumerate(steps):
        if isinstance(c, ShellFrame):
            previous = sep
            continue
        for keyword in _control_words(c):
            if keyword in CONTROL_START:
                blocks.append(index)
            elif keyword in ('fi', 'done', 'esac') and blocks:
                blocks.pop()
            elif keyword == '{':
                braces.append((index, previous in ('&&', '||', '|', '|&')))
            elif keyword == '}' and braces:
                start, _ = braces.pop()
                if sep in ('|', '|&'):
                    for member, _ in steps[start:index]:
                        if isinstance(member, Cmd):
                            member.conditional = True
        c.conditional = bool(blocks) or any(guarded for _, guarded in braces) or previous in ('&&', '||')
        c.in_pipeline = previous in ('|', '|&') or sep in ('|', '|&')
        previous = sep
        if c.name in DIRECTORY_COMMANDS and blocks:
            uncertain_from = min(uncertain_from, blocks[0])

    previous, guarded, known = '', False, True
    for index, (c, sep) in enumerate(steps):
        known = known and index < uncertain_from
        if isinstance(c, ShellFrame):
            c.unknown = not known
            if c.background_cd:
                known = False  # retain the conservative boundary after a trailing cd &
        else:
            c.cwd_known = known
            if c.name in DIRECTORY_COMMANDS:
                if c.piped_input or previous in ('||', '|', '|&', '&') or sep in ('||', '|', '|&', '&'):
                    known = False
                if previous == '&&':
                    guarded = True
        # Only another && successor implies that the guarded cd actually ran.
        if guarded and sep != '&&':
            known = False
        previous = sep


def commands(cmd, depth=0, *, piped_input=False, descend=True, frame=None):
    """[Cmd] for a command line; bash -c scripts and eval add the commands they run."""
    text = cmd or ''
    try:
        tokens, _, bodies = _lex(text)
    except ValueError:
        c = Cmd(text.split(), [], ';', text, opaque=True)
        c.frame = frame
        return [c]
    frame = current = frame or ShellFrame()
    flows = {current: []}
    out, argv, redirects, extra = [], [], [], []
    substitutions, pending = [], []
    previous_word = None
    i = 0

    def flush(sep):
        if argv or redirects:
            raw = ' '.join(argv + [t for _, t in redirects] + extra)
            source = out[-1] if out and out[-1].sep in ('|', '|&') else None
            c = Cmd(_unwrap(list(argv)), list(redirects), sep, raw, SUBST in raw, extra, argv,
                    piped_input=bool(source) or (not out and piped_input))
            c.pipe_source = source
            c.frame = current
            out.append(c)
            flows[current].append((c, sep))
            substitutions.extend((c, index, body) for index, body in pending)
            pending.clear()

    while i < len(tokens):
        token = tokens[i]
        tok = token.value
        if not token.operator:
            argv.append(tok)
            pending.extend((len(argv) - 1, body) for body in token.substitutions)
            previous_word = token
        elif tok in REDIRECTS:
            fd = ''
            if (previous_word and tok not in ('&>', '&>>') and previous_word.end == token.start
                    and argv[-1] == text[previous_word.start:previous_word.end]
                    and argv[-1].isascii() and argv[-1].isdigit()):
                fd = argv.pop()
            target = tokens[i + 1] if i + 1 < len(tokens) else None
            if target and not target.operator:
                pending.extend((None, body) for body in target.substitutions)
                i += 1
            redirects.append((fd + tok, target.value if target and not target.operator else ''))
            if token.start in bodies:
                extra.append(bodies[token.start])
            previous_word = None
        else:
            flush(';' if tok == '\n' else tok)
            if tok == '(':
                current = ShellFrame(parent=current)
                flows[current] = []
            elif tok == ')' and current is not frame:
                following = tokens[i + 1] if i + 1 < len(tokens) else None
                sep = following.value if following and following.operator else ';'
                if (following and following.value.isdigit() and i + 2 < len(tokens)
                        and following.end == tokens[i + 2].start and tokens[i + 2].operator
                        and tokens[i + 2].value in REDIRECTS):
                    sep = tokens[i + 2].value
                flows[current.parent].append((current, sep))
                current = current.parent
            argv, redirects, extra = [], [], []
            previous_word = None
        i += 1
    flush(';')
    for parent, steps in list(flows.items()):
        if any(sep == '&' for _, sep in steps):
            _background_lists(parent, steps, flows)
    for steps in flows.values():
        _directory_flow(steps)
    if descend and depth >= 6:
        for host, _, _ in substitutions:
            host.incomplete = host.opaque = True
        for c in out:
            if (shell_script_arg(c) is not None or (c.name in SHELLS and any(c.stdin_scripts()))
                    or (c.name == 'eval' and len(c.argv) > 1)):
                c.incomplete = c.opaque = True
    elif descend:
        hosts = list(out)
        for host, index, body in substitutions:
            child = ShellFrame(caller=host, substitution=True, assignment=index if not host.argv else None)
            out += commands(body, depth + 1, frame=child)
        for c in hosts:
            if c.name in SHELLS:
                index = _shell_script_index(c)
                if index is not None:
                    script = c.argv[index]
                    c.parsed_script = '$' not in script and not c.opaque
                    alternate_mode = any(re.fullmatch(r'-[a-zA-Z]*[lP][a-zA-Z]*', a) for a in c.argv[1:index])
                    out += commands(script, depth + 1, piped_input=has_stdin_source(c),
                                    frame=ShellFrame(caller=c, unknown=alternate_mode))
                elif len(c.argv) == 1 or c.argv[1:] == ['-s']:
                    for body in c.stdin_scripts():
                        out += commands(body, depth + 1, frame=ShellFrame(caller=c))
            elif c.name == 'eval' and len(c.argv) > 1:
                script = ' '.join(c.argv[1:])
                c.parsed_script = '$' not in script and not c.opaque
                out += commands(script, depth + 1, piped_input=has_stdin_source(c), frame=ShellFrame(caller=c))
            elif c.name == 'ssh':
                remote = ssh_command(c.argv)
                if remote:
                    there = commands(remote, depth + 1, frame=ShellFrame(unknown=True))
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
[[ ((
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


def git_locations(c, cwd='', *, include_linked=True):
    """Git's working directory and explicit locations, optionally including linked metadata."""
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
    if not include_linked:
        return [p for p in out if p]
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


def git_worktree_targets(c, cwd):
    """Pathspecs or the whole working tree for Git commands that may change checked-out files."""
    _, sub, args = git_parts(c.argv)
    path_commands = {'restore', 'checkout', 'checkout-index', 'rm', 'mv', 'clean'}
    if sub == 'worktree' and args[:1] in (['add'], ['remove'], ['move']):
        operands = []
        options = iter(args[1:])
        for arg in options:
            if arg == '--':
                operands.extend(options)
                break
            if arg in ('-b', '-B', '--reason') or re.fullmatch(r'-[qf]*[bB]', arg):
                next(options, None)
            elif not arg.startswith('-'):
                operands.append(arg)
        here = git_locations(c, cwd)[0]
        paths = [absolute(p, here) for p in operands[:2 if args[0] == 'move' else 1]]
        if paths and args[0] != 'add' and not os.path.isabs(operands[0]):
            # A relative source can also name a registered worktree by a unique path suffix.
            from .git_inspect import git_reader
            records = git_reader(c, cwd)('worktree', 'list', '--porcelain', '-z').split('\0')
            suffix = Path(operands[0]).parts
            matches = [r[9:] for r in records if r.startswith('worktree ') and suffix
                       and Path(r[9:]).parts[-len(suffix):] == suffix]
            if len(matches) == 1 and matches[0] != paths[0]:
                paths.extend(matches)
        return paths
    if sub == 'reset' and not {'--hard', '--keep', '--merge'}.intersection(args):
        return []
    if sub not in path_commands | {'reset', 'switch', 'pull', 'merge', 'rebase', 'cherry-pick',
                                   'revert', 'am', 'apply', 'stash'}:
        return []
    options = args[:args.index('--')] if '--' in args else args
    flags = set(options)
    if (sub == 'stash' and args[:1] and args[0] in ('list', 'show', 'drop', 'clear', 'store', 'create')
            or sub == 'apply' and {'--check', '--stat', '--numstat', '--summary'}.intersection(flags)
            and '--apply' not in flags
            or sub in ('rm', 'clean') and ('--dry-run' in flags or short_flag(options, 'n'))
            or sub == 'rm' and '--cached' in flags
            or sub == 'restore' and ('--staged' in flags or short_flag(options, 'S'))
            and not ('--worktree' in flags or short_flag(options, 'W'))):
        return []
    words = args[args.index('--') + 1:] if sub in path_commands and '--' in args else []
    if sub in ('rm', 'mv', 'clean', 'checkout-index') and '--' not in args:
        words = [a for a in args if not a.startswith('-')]
    if sub == 'checkout-index' and ('--all' in flags or short_flag(options, 'a')):
        words = []
    if sub == 'restore' and '--' not in args:
        words = [a for i, a in enumerate(args) if not a.startswith('-') and
                 (i == 0 or args[i - 1] not in ('-s', '--source', '--conflict'))]
    locations = git_locations(c, cwd)
    here = locations[0]
    if words and not any(word.startswith(':') or wildcards.has_magic(word) for word in words):
        return [absolute(word, location) for location in locations for word in words]
    return [repo_of(here) or here, *locations[1:]]


def short_flag(args, flag):
    return any(re.fullmatch(r'-[a-zA-Z]+', a) and flag in a[1:] for a in args)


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
    if sub == 'remote':
        operation = next((a for a in args if a not in ('-v', '--verbose')), '')
        if operation not in ('', 'show', 'get-url'):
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


def _sed_args(argv, *, bsd=False):
    scripts, operands, i = [], [], 1
    inplace = script_file = False
    while i < len(argv):
        a = argv[i]
        if a == '--':
            operands.extend(argv[i + 1:])
            break
        if a.startswith('--'):
            option, attached, value = a.partition('=')
            inplace |= '--in-place'.startswith(option)
            if '--expression'.startswith(option) or '--file'.startswith(option):
                if not attached:
                    i += 1
                    value = argv[i] if i < len(argv) else ''
                if '--file'.startswith(option):
                    script_file = True
                else:
                    scripts.append(value)
        elif a.startswith('-') and a != '-':
            flag = re.search(r'[iIef]', a[1:])
            if flag:
                option, value = flag.group(), a[flag.end() + 1:]
                if not value and (option != 'i' or bsd or argv[i + 1:i + 2] == ['']):
                    i += 1
                    value = argv[i] if i < len(argv) else ''
                if option in 'iI':
                    inplace = True
                elif option == 'f':
                    script_file = True
                else:
                    scripts.append(value)
        else:
            operands.append(a)
        i += 1
    if not (scripts or script_file) and operands:
        scripts.append(operands.pop(0))
    return inplace, script_file, scripts, operands


def sed_read_only(argv):
    """sed only prints if it has no in-place edit, script file, or script with side effects."""
    inplace, script_file, scripts, _ = _sed_args(argv)
    return not (inplace or script_file) and bool(scripts) and all(
        SED_SCRIPT.match(part) for script in scripts for part in re.split(r';|\n', script) if part.strip())


def redirection_parts(op):
    operator = op.lstrip('0123456789')
    fd = op[:-len(operator)]
    return int(fd) if fd else int('>' in operator and operator != '<>'), operator


def has_stdin_source(c):
    return c.piped_input or any(redirection_parts(op)[0] == 0 for op, _ in c.redirects)


def redirects_to_file(op, target):
    return ('>' in op and bool(target) and target not in ('/dev/null', '/dev/stderr', '/dev/stdout')
            and not getattr(target, 'process', False)
            and not (op.endswith('>&') and re.fullmatch(r'(?:[0-9]+-?|-)', target)))


def redirect_targets(c, cwd=''):
    return [absolute(target, cwd) for op, target in c.redirects if redirects_to_file(op, target)]


def simple_read_only(c, extra=()):
    if c.opaque:
        return False
    if any(redirects_to_file(op, target) for op, target in c.redirects):
        return False
    return read_only_arguments(c, extra)


def read_only_arguments(c, extra=()):
    """Check only the command and its arguments, excluding redirects and substitutions."""
    w = c.argv
    if not w:
        return True
    name = c.name
    if name == 'git':
        return git_read_only(w)
    if name == 'sed':
        return sed_read_only(w)
    if name == 'find':
        return not (FIND_EXEC | FIND_OUTPUT | {'-delete'}).intersection(w[1:])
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
    if name == 'sqlite3':
        return sqlite_read_only(c)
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
    if name in READ_COMMANDS:
        return True
    for entry in extra:
        parts = entry.split() if isinstance(entry, str) else []
        if parts == [name] or (len(parts) == 2 and parts[0] == name and len(w) > 1 and w[1]
                               and w[1] in parts[1].split('|')):
            return True
    return False


def sqlite_args(c):
    """Connection flags, initial commands (-cmd), and commands after the database operand."""
    options = {'ascii', 'bail', 'batch', 'box', 'column', 'csv', 'echo', 'header', 'html', 'ifexists',
               'json', 'line', 'list', 'markdown', 'noheader', 'nofollow', 'noinit', 'quote',
               'readonly', 'safe', 'table', 'tabs'}
    args = iter(c.argv[1:])
    readonly, standard, database, parse_options = False, True, False, True
    initial, statements = [], []
    for arg in args:
        if parse_options and arg == '--':
            parse_options = False
        elif parse_options and arg.startswith('-') and arg != '-':
            flag = arg.removeprefix('-').removeprefix('-')
            if flag == 'cmd':
                initial.append(next(args, ''))
            elif flag in ('newline', 'nullvalue', 'separator'):
                next(args, None)
            elif flag not in options:
                standard = False
                if flag in ('alg', 'escape', 'hexkey', 'init', 'key', 'maxsize', 'nonce',
                            'screenwidth', 'textkey', 'vfs'):
                    next(args, None)
                elif flag in ('lookaside', 'pagecache'):
                    next(args, None)
                    next(args, None)
            readonly |= flag == 'readonly'
        elif not database:
            database = True
        else:
            statements.append(arg)
    return readonly and standard, initial, statements


SQLITE_QUERY = re.compile(r'\s*(?:(?:explain(?:\s+query\s+plan)?)\s+)?(?:select|with|values)\b', re.I)
SQLITE_WRITE = re.compile(r'\b(?:attach|vacuum|insert|update|delete|replace|create|drop|alter)\b', re.I)
SQLITE_GAP = r'(?:\s|--[^\n]*(?:\n|$)|/\*[\s\S]*?\*/)*'
SQLITE_LITERAL = r'''(?:'(?:''|[^'])*'|"(?:""|[^"])*")'''
SQLITE_SQL_TEXT = re.compile(r'--[^\n]*|/\*[\s\S]*?\*/|' + SQLITE_LITERAL + r'|\x60[^\x60]*\x60|\[[^\]]*\]')
SQLITE_FUNCTION = re.compile(r'(?P<function>(?<![\w$])(?:writefile|"writefile"|\x60writefile\x60|\[writefile\])'
                             + SQLITE_GAP + r'\()|' + SQLITE_SQL_TEXT.pattern, re.I)
SQLITE_FILE_ARG = re.compile(SQLITE_GAP + '(' + SQLITE_LITERAL + ')' + SQLITE_GAP + r'(?=[,)])')


def sqlite_writefile_calls(sql):
    return (m for m in SQLITE_FUNCTION.finditer(sql) if m['function'])


def sqlite_file_targets(commands):
    for sql in commands:
        for call in sqlite_writefile_calls(sql):
            match = SQLITE_FILE_ARG.match(sql, call.end())
            if match:
                literal = match[1]
                yield ShellWord(literal[1:-1].replace(literal[0] * 2, literal[0]))


def sqlite_query(sql):
    if next(sqlite_writefile_calls(sql), None) or re.search(r'\b(?:load_extension|edit)\b', sql, re.I):
        return False
    text = SQLITE_SQL_TEXT.sub(' ', sql)
    parts = [p for p in text.split(';') if p.strip()]
    return bool(parts) and all(SQLITE_QUERY.match(p) and not SQLITE_WRITE.search(p) for p in parts)


def sqlite_read_only(c, parsed=None):
    """Only explicit queries with a read-only connection and no input stream qualify."""
    readonly, initial, statements = sqlite_args(c) if parsed is None else parsed
    return readonly and not has_stdin_source(c) and bool(statements) and all(
        sqlite_query(sql) for sql in initial + statements)


SQLITE_DOT_OUTPUTS = (('backup', 3), ('save', 3), ('clone', 2), ('output', 1), ('once', 2),
                      ('log', 3), ('trace', 2), ('session', 3))


def sqlite_outputs(commands):
    """Read file destinations in the CLI's dot commands. A .dump uses .output, .once or a shell redirect."""
    for command in commands:
        for line in command.splitlines():
            if not line.lstrip().startswith('.'):
                continue
            args = words(line)
            prefix = args[0][1:]
            name = next((cmd for cmd, minimum in SQLITE_DOT_OUTPUTS
                         if len(prefix) >= minimum and cmd.startswith(prefix)), '')
            if not name:
                continue
            args = iter(args[1:])
            operands = []
            for arg in args:
                if arg in ('--error-prefix', '-error-prefix') and name in ('output', 'once'):
                    next(args, None)
                elif not arg.startswith('-'):
                    operands.append(arg)
            if not operands:
                continue
            if name in ('backup', 'save', 'clone'):
                yield operands[-1]
            elif name in ('output', 'once', 'log', 'trace'):
                special = {'stdout', 'stderr', 'off'}
                if name == 'log':
                    special.add('on')
                if name in ('output', 'once'):
                    special.add('memory')
                for target in operands if name == 'trace' else operands[:1]:
                    if target not in special and not target.startswith('|'):
                        yield target
            elif name == 'session' and len(operands) > 1 and operands[-2] in ('changeset', 'patchset'):
                yield operands[-1]


def literal_pipe_input(c):
    """Input from a pipe when the producer plainly emits literal text."""
    source = c.pipe_source
    if not source or source.opaque or any(redirection_parts(op)[0] == 1 for op, _ in source.redirects):
        return ''
    args = source.argv[1:]
    if source.name == 'cat' and args in ([], ['-']):
        return '\n'.join(source.stdin_scripts())
    if source.name == 'echo' and args and not any(a.startswith('-') or '\\' in a or '$' in a for a in args):
        return ' '.join(args)
    if source.name == 'printf' and args and args[0] in ('%s', r'%s\n', '%s\n'):
        return ('' if args[0] == '%s' else '\n').join(args[1:])
    return ''


def read_only(cmd, extra=()):
    """True when every simple command only reads and nothing is redirected into a file. Anything it cannot
    parse counts as not read-only. This judgment is for interactive checks only."""
    cs = commands(cmd)
    return all(simple_read_only(c, extra) for c in cs)


# Unattended checks have their own fixed command set, independent of interactive policy.
SAFE_READONLY_VERIFY_COMMANDS = frozenset('''
ls cat head tail grep egrep fgrep rg wc sort uniq cut tr pwd echo printf date which file stat du df jq tree
basename dirname true false test [ cd diff cmp column nl tac realpath readlink ps uname whoami id hostname
type fold paste comm expand unexpand rev seq shasum sha1sum sha224sum sha256sum sha384sum sha512sum md5
md5sum cksum sum b2sum b3sum xxhsum crc32 hexdump od strings nm otool uptime nproc sw_vers arch groups
tty getconf look zcat gzcat bzcat xzcat zstdcat zgrep git
'''.split())
_VERIFY_GIT = frozenset('''
status log diff show branch rev-parse ls-files blame grep describe rev-list cat-file shortlog reflog
ls-tree merge-base tag name-rev worktree stash version
'''.split())
_VERIFY_REDIRECTS = {('2>', '/dev/null'), ('2>&', '1'), ('>', '/dev/null'), ('1>', '/dev/null')}
_VERIFY_SEPARATORS = {'|', '&&', '||', ';'}


def _verify_git_listing(sub, args):
    """Require explicit list mode before accepting a name as a pattern."""
    listing = False
    required = {'--sort', '--format', '--points-at'}
    refs = {'--contains', '--no-contains', '--merged', '--no-merged'}
    i = 0
    while i < len(args):
        arg = args[i]
        i += 1
        if arg in ('-l', '--list'):
            listing = True
        elif arg == '--':
            return listing
        elif not arg.startswith('-'):
            if not listing:
                return False
        elif sub == 'tag':
            if not re.fullmatch(r'-n[0-9]*', arg):
                return False
        elif re.fullmatch(r'-[arvl]+', arg):
            listing = listing or 'l' in arg
        elif arg in ('--all', '--remotes', '--verbose', '--show-current', '--no-color', '--no-column'):
            continue
        elif arg in required or arg in refs:
            if i < len(args) and args[i] and not args[i].startswith('-'):
                i += 1
            elif arg in required:
                return False
        elif arg.partition('=')[0] not in required | refs | {'--color', '--column'}:
            return False
    return True


def _blocked_verify_option(arg, blocked):
    """Include abbreviated long options accepted by some argument parsers."""
    if not arg.startswith('--'):
        return False
    option = arg.partition('=')[0]
    return arg.startswith(blocked) or (len(option) > 2 and any(flag.startswith(option) for flag in blocked))


def _verify_git(args):
    blocked = ('--textconv', '--ext-diff', '--output', '--open-files-in-pager', '--paginate', '--filters', '--help')
    if any('ext::' in a.lower() or a.startswith('-O') or _blocked_verify_option(a, blocked) for a in args):
        return False
    i = 0
    while i < len(args) and args[i].startswith('-'):
        if args[i] == '-C' and i + 1 < len(args) and args[i + 1] not in ('', '-h'):
            i += 2
        elif args[i] in ('--no-pager', '-P'):
            i += 1
        else:
            return False
    if i == len(args) or args[i] not in _VERIFY_GIT:
        return False
    sub, rest = args[i], args[i + 1:]
    for arg in rest:
        if arg == '--':
            break
        if arg == '-h':
            return False
    if sub in ('branch', 'tag'):
        return _verify_git_listing(sub, rest)
    if sub == 'worktree':
        return rest[:1] == ['list']
    if sub == 'stash':
        return rest[:1] in (['list'], ['show'])
    if sub == 'reflog':
        return not {'expire', 'delete', 'drop', 'write'}.intersection(rest)
    if sub == 'grep':
        return not any(re.match(r'-[^-]*O', a) for a in rest)
    return True


def _verify_uniq(args):
    """The first operand is input. Any further operand can be an output path."""
    i = 0
    while i < len(args):
        arg = args[i]
        i += 1
        if arg == '--':
            return len(args) - i <= 1
        if arg == '-' or not arg.startswith('-'):
            return i == len(args)
        if re.fullmatch(r'-[cdiuzD]*[fsw]|--(?:skip-fields|skip-chars|check-chars)', arg):
            if i == len(args) or not re.fullmatch(r'[0-9]+', args[i]):
                return False
            i += 1
    return True


_VERIFY_BLOCKED_FLAGS = {
    'tail': ('fF', ('--follow',)),
    'rg': ('', ('--pre', '--hostname-bin')),
    'sort': ('o', ('--output', '--compress-program')),
    'file': ('C', ('--compile',)),
    'tree': ('o', ('--output',)),
    'date': ('s', ('--set',)),
    'hostname': ('Fb', ('--file', '--boot')),
    'diff': ('l', ('--paginate',)),
    'printf': ('v', ()),
    'zstdcat': ('o', ('--output',)),
    'nm': ('', ('--plugin',)),
    'strings': ('', ('--plugin',)),
}

# Immediately after a value-taking option, "--" may be its value. Only trust
# the marker after an operand or a known group of switches that take no value.
_VERIFY_SWITCHES = {
    'tail': 'qv', 'rg': 'nqiIlLuvwsF', 'sort': 'ubdfinr', 'file': 'bikLr',
    'tree': 'adflp', 'date': 'uR', 'hostname': 'adfis', 'diff': 'qruw',
}


def _verify_args(name, args):
    if name == 'git':
        return _verify_git(args)
    if name == 'uniq':
        return _verify_uniq(args)
    if name == 'arch':
        return not args  # some implementations run the supplied command
    if name not in _VERIFY_BLOCKED_FLAGS:
        return True
    short, long = _VERIFY_BLOCKED_FLAGS[name]
    options = True
    for i, arg in enumerate(args):
        if options and arg == '--':
            if i and args[i - 1].startswith('-') and not set(args[i - 1][1:]) <= set(_VERIFY_SWITCHES.get(name, '')):
                return False
            options = False
        elif options and arg.startswith('--'):
            if _blocked_verify_option(arg, long):
                return False
        elif options and arg.startswith('-') and arg != '-':
            if any(flag in arg[1:] for flag in short):
                return False
        elif name == 'hostname':
            return False
        elif name == 'date' and not arg.startswith(('+', '-')):
            if not (options and i and args[i - 1] in ('-r', '--reference', '-d', '--date')):
                return False  # a positional time can set the clock
        elif name == 'tail' and options and re.fullmatch(r'\+[0-9]+[a-zA-Z]*[fF]', arg):
            return False
    return True


def _simple_verify_rejection(c, first):
    for op, target in c.redirects:
        if (op, target) not in _VERIFY_REDIRECTS or getattr(target, 'process', False):
            return 'disallowed_operator', op.lstrip('0123456789')
    if c.opaque or c.bodies:
        return 'shell_expansion', 'substitution'
    if not c.argv:
        return 'syntax_error', 'empty command'
    if c.original != c.argv and not (first == '!' and c.original == ['!', *c.argv]):
        return 'disallowed_command', c.name
    if c.name not in SAFE_READONLY_VERIFY_COMMANDS:
        if INTERPRETERS.fullmatch(c.name) or c.name in SHELLS or c.name in ('awk', 'sed'):
            return 'inline_interpreter', c.name
        return 'disallowed_command', c.name
    prog = c.argv[0]
    if '/' in prog and prog not in (f'/bin/{c.name}', f'/usr/bin/{c.name}'):
        return 'disallowed_command', c.name
    if not _verify_args(c.name, c.argv[1:]):
        return 'disallowed_flag_or_arg', c.name
    return None


def _verify_rejection(cmd):
    """The single decision for unattended checks. Keep operands and script text out of diagnostics."""
    if not isinstance(cmd, str) or not cmd.strip() or any(ch in cmd for ch in ('\n', '\r', '\0')):
        return 'invalid_command', 'command'
    for marker in ('$', '`', '<(', '>('):
        if marker in cmd:
            return 'shell_expansion', marker
    try:
        tokens, substitutions, bodies = _lex(cmd)
    except ValueError:
        return 'syntax_error', 'quoting'
    if substitutions or bodies:
        return 'shell_expansion', 'substitution'
    # Keep the raw start of each segment. A quoted "!" is a command, not negation.
    starts = [0]
    for i, token in enumerate(tokens):
        word = token.value
        if token.operator:
            if word in _VERIFY_SEPARATORS:
                starts.append(i + 1)
            elif word not in ('>', '>&'):
                return 'disallowed_operator', word
        elif word in ('((', '[['):
            return 'disallowed_operator', word
        elif word != '[':
            for ch, quoted in zip(word, word.quoted):
                if ch in '*?[{' and not quoted:
                    return 'unquoted_glob', ch
    parsed = commands(cmd, descend=False)
    if len(parsed) != len(starts):
        return 'syntax_error', 'empty segment'
    for c, i in zip(parsed, starts):
        reason = _simple_verify_rejection(c, cmd[tokens[i].start:tokens[i].end])
        if reason:
            return reason
    return None


def safe_readonly_verify(cmd):
    """Accept only static, simple commands suitable for opt-in unattended verification."""
    return _verify_rejection(cmd) is None


def explain_verify_rejection(cmd):
    """Explain a static check without running the command or echoing its arguments."""
    from . import redact
    from .i18n import t
    reason = _verify_rejection(cmd)
    if reason is None:
        return None
    code, detail = reason
    if code == 'disallowed_command':
        detail = redact.clean(detail, 48) if re.fullmatch(r'[a-zA-Z][\w.+-]{0,47}', detail) else 'command'
    return dict(code=code, detail=detail, risk=t(f'verify.{code}.risk'),
                suggestion=t(f'verify.{code}.suggestion'))


# ------------------------------------------------------------------ what a command does

def git_subcommand(c):
    return git_parts(c.argv)[1] if c.name == 'git' else ''


def is_push(c):
    return git_subcommand(c) == 'push' and not any(
        a in ('--dry-run', '-n') or re.fullmatch(r'-[a-zA-Z]*n[a-zA-Z]*', a) for a in git_parts(c.argv)[2])


def pushes(cmd):
    """The command runs `git push` (not a dry run)."""
    return any(is_push(c) for c in commands(cmd))


CI_FILES = ('.github/workflows/*.yml', '.github/workflows/*.yaml', '.gitlab-ci.yml', '.circleci/config.yml',
            'azure-pipelines.yml', 'bitbucket-pipelines.yml', '.travis.yml', 'Jenkinsfile', '.buildkite/pipeline.yml')


def repo_of(path):
    """The working tree a path is in (the directory holding .git), or ''."""
    p = Path(os.path.expanduser(os.fspath(path or '.')))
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
        if not is_push(c):
            continue
        opts, _, args = git_parts(c.argv)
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


def command_assignments(command):
    """Literal environment assignments prefixed to a command or its enclosing shell invocation."""
    frames = []
    frame = command.frame
    while frame:
        if frame.caller:
            if not frame.substitution:  # prefix assignments apply after argument expansion
                frames.append(frame.caller)
            frame = frame.caller.frame
        else:
            frame = frame.parent
    values = {}
    for part in [*reversed(frames), command]:
        if not part.argv or part.argv[0] not in part.original:
            continue
        prefix = part.original[:part.original.index(part.argv[0])]
        for word in prefix:
            name, equal, value = word.partition('=')
            if equal and re.fullmatch(r'[A-Za-z_]\w*', name):
                values[name] = value
    return values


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


def path_glob(path):
    if isinstance(path, ShellPath):
        return path.pattern
    if isinstance(path, ShellWord):
        return encode_glob(path) if path.first_glob() is not None else None
    return path if wildcards.has_magic(path) else None


def glob_paths(path):
    """Existing targets of a shell glob. Literal paths are handled by the caller."""
    pattern = path_glob(path)
    return [ShellPath(resolve_path(p), None, resolve_entry(p))
            for p in wildcards.expand(pattern, literal_bad_ranges=False)] if pattern else ()


def unique_paths(paths):
    return list({(str(p), path_glob(p)): p for p in paths if p}.values())


FILE_READERS = {'cat', 'head', 'tail', 'less', 'more', 'ls', 'find', 'rg', 'ag', 'ack', 'grep', 'egrep',
                'fgrep', 'tree', 'du', 'stat', 'file'}
DEFAULT_READ_CWD = {'ls', 'find', 'rg', 'ag', 'ack', 'tree', 'du'}
EMBEDDED_PATH = re.compile(r"""(['"])([~\w.@+ -]*/[^'"\n]+)\1|([~\w./-]*/[\w.@+-]+(?:/[\w.@+-]*)*)""")


def mentioned_paths(c, cwd='', *, args=None):
    """Paths a simple command names (arguments with a slash, dot-name or glob, and redirection targets; not the
    program itself), made absolute against `cwd`. Heredoc text counts too: a script fed to python or a shell may
    write anything it names."""
    args = c.argv[1:] if args is None else args
    executable_input = runs_input(c)
    tokens, code = [], list(c.stdin_scripts()) if executable_input else []
    for i, word in enumerate(args):
        if executable_input and i and args[i - 1] in ('-c', '-e', '-cmd'):
            code.append(word)
        elif not word.startswith(('/', './', '../', '~/')) and re.search(r"""\s/|["{}`]""", word):
            code.append(word)
        else:
            tokens.append(word)
    tokens.extend(target for op, target in c.redirects if redirection_parts(op)[1] != '<<<')
    for text in code:
        raw = re.sub(r'\w+://\S+', ' ', os.path.expandvars(text))
        raw = re.sub(r'\S*\$\{?\w\S*', ' ', raw)
        tokens.extend(ShellWord(m[2] or m[3]) for m in EMBEDDED_PATH.finditer(raw))
    found = []
    for word in tokens:
        if '://' in word or SUBST in word:
            continue
        parts = [word]
        if not word.startswith(('/', './', '../', '~/')):
            starts, positions = 0, []
            for split in re.finditer('[=:,]', word):
                positions.append(word[starts:split.start()])
                starts = split.end()
            parts = positions + [word[starts:]]
        for part in parts:
            if '/' in part or wildcards.has_magic(part) or re.fullmatch(r'\.?[\w-]+\.(?:md|jsonl?|py|toml|ya?ml|txt|sh)', part):
                found.append(absolute(part, cwd))
    return unique_paths(found)


def read_paths(c, cwd):
    paths = mentioned_paths(c, cwd)
    if c.name in FILE_READERS:
        for word in c.argv[1:]:
            if not word.startswith('-') and '://' not in word:
                p = absolute(word, cwd)
                if p and (word in ('.', '..', '~', 'domains', 'seats')
                          or '/' in word or wildcards.has_magic(word) or os.path.exists(p)):
                    paths.append(p)
    if not paths and c.name in DEFAULT_READ_CWD:
        paths.append(absolute('.', cwd))
    return unique_paths(paths)


def recursive_reader(c):
    args = c.argv[1:]
    if c.name in ('rg', 'ag', 'ack', 'find', 'tree', 'du', 'tar', 'rsync'):
        return True
    if c.name not in ('grep', 'egrep', 'fgrep', 'ls', 'cp', 'scp', 'zip'):
        return False
    recursive = 'R' if c.name == 'ls' else '[rR]'
    return any(a == '--recursive' or re.fullmatch(r'-[a-zA-Z]*' + recursive + r'[a-zA-Z]*', a) for a in args)


def find_parts(c):
    roots = []
    args = iter(c.argv[1:])
    for word in args:
        if word == '-f':  # BSD find: an explicit starting point
            roots.append(next(args, ''))
        elif not roots and word == '-D':  # GNU find: debugging options
            next(args, None)
        elif not roots and (word in ('--', '-H', '-L', '-P', '-E', '-X', '-d', '-s', '-x')
                            or re.fullmatch(r'-O\d+', word)):
            continue
        elif word.startswith('-') or word in ('!', '(', ')', ','):
            return roots or [ShellWord('.')], [word, *args]
        else:
            roots.append(word)
    return roots or [ShellWord('.')], []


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


VARIABLE = re.compile(r'\$\{([^}]+)\}|\$(\w+)', re.ASCII)


class ConditionalValue(NamedTuple):
    """An uncertain binding, optionally with a single possible nonempty value."""
    candidate: str = ''


def expand_variables(word, env):
    def binding(m):
        value = env.get(m[1] or m[2])
        return None if isinstance(value, ConditionalValue) else value

    if not isinstance(word, ShellWord):
        return VARIABLE.sub(lambda m: m[0] if (value := binding(m)) is None else value, word)
    if '$' not in word:
        return word
    parts, quoted, start = [], [], 0
    for m in VARIABLE.finditer(word):
        value = binding(m)
        if value is None:
            continue
        parts.extend((word[start:m.start()], value))
        quoted.extend(word.quoted[start:m.start()] + (word.quoted[m.start()],) * len(value))
        start = m.end()
    parts.append(word[start:])
    quoted.extend(word.quoted[start:])
    return ShellWord(''.join(parts), tuple(quoted), process=word.process)


def encode_glob(word):
    """Encode quoted metacharacters for Python's glob syntax."""
    parts, i = [], 0
    while i < len(word):
        ch = word[i]
        if word.quoted[i]:
            parts.append(wildcards.escape(ch))
        elif ch == '[':
            end, bracket = glob_bracket(word, i)
            if bracket is not None:
                parts.append(bracket)
                i = end
            else:
                parts.append('[[]')
        else:
            parts.append(ch)
        i += 1
    return ''.join(parts)


def glob_bracket(word, start):
    first = start + 1
    negate = first < len(word) and word[first] in '!^' and not word.quoted[first]
    first += negate
    end = first + (word[first:first + 1] == ']')
    while end < len(word) and (word[end] != ']' or word.quoted[end]):
        end += 1
    if end == len(word):
        return start, None
    chars = [(word[i], word.quoted[i]) for i in range(first, end)]
    if not any(quoted for _, quoted in chars):
        return end, '[' + ('!' if negate else '') + str(word[first:end]) + ']'
    front = ']' if any(ch == ']' for ch, _ in chars) else ''
    tail = '-' if ('-', True) in chars else ''
    inside = ''.join(ch for ch, quoted in chars if ch != ']' and (ch != '-' or not quoted))
    if not negate and not front and inside.startswith('!'):
        rest = inside.lstrip('!')
        if not rest and not tail:
            return end, '!'
        if rest:
            inside = rest + '!'
        else:
            inside, tail = '-!', ''
    return end, '[' + ('!' if negate else '') + front + inside + tail + ']'


def resolve_path(p):
    try:
        return os.path.realpath(p)
    except OSError:
        return os.path.normpath(p)


def resolve_entry(p):
    """Resolve the parent of a directory entry without following a final symlink."""
    parent, name = os.path.split(p.rstrip('/'))
    return os.path.join(resolve_path(parent), name) if name not in ('', '.', '..') else resolve_path(p)


def absolute(p, cwd=''):
    if isinstance(p, ShellPath):
        return p
    if isinstance(p, ShellWord):
        word = expand_variables(p, os.environ)
        expanded = os.path.expanduser(word) if word and not word.quoted[0] else word
        if expanded != word:
            suffix = len(word) - word.find('/') if '/' in word else 0
            leading = len(expanded) - suffix
            word = ShellWord(expanded, (True,) * leading + word.quoted[len(word) - suffix:])
        p = word
    else:
        p = os.path.expandvars(os.path.expanduser(str(p).strip('\'"')))
    if not p or re.search(r'\$\{?\w', p):
        return ''  # a variable nothing here resolves: no path to judge
    base = cwd or os.getcwd()
    path = p if os.path.isabs(p) else os.path.join(base, p)
    full = resolve_path(path)
    if not getattr(base, 'cwd_known', True) and not os.path.isabs(p):
        return ShellPath(full, None, cwd_known=False)
    if not isinstance(p, ShellWord):
        return full
    magic = p.first_glob()
    pattern = None
    if magic is not None:
        split = p.rfind('/', 0, magic) + 1
        directory = wildcards.escape(resolve_path(os.path.join(base, p[:split])))
        pattern = os.path.join(directory, encode_glob(p[split:]))
    return ShellPath(full, pattern, resolve_entry(path) if os.path.islink(path.rstrip('/')) else full)


class ShellState(NamedTuple):
    here: str
    pwd: str
    known: bool
    last: str
    env: dict


def logical_cd(c, state):
    """Use the logical PWD for a plain cd, retaining the prior estimate if cd is ambiguous."""
    if c.name in ('eval', 'source', '.', 'set', 'setopt', 'unsetopt') or 'PWD' in state.env:
        return state._replace(known=False)
    if c.name not in DIRECTORY_COMMANDS:
        return state
    if c.piped_input or c.sep in ('|', '|&', '&'):
        return state._replace(known=False)
    if c.name != 'cd' or c.opaque or c.original[0] != 'cd' or len(c.argv) != 2:
        return state._replace(known=False)
    word = c.argv[1]
    if not word or word.startswith('-') or not literal_operand(word) or word.first_glob() is not None:
        return state._replace(known=False)
    target = os.path.expanduser(word) if not word.quoted[0] else word
    if (not target.startswith(('/', './', '../')) and target not in ('.', '..')
            and (state.env.get('CDPATH') or os.environ.get('CDPATH'))):
        return state._replace(known=False)
    path = os.path.join(state.pwd, target)
    pwd = os.path.normpath(path)
    if not os.path.isdir(path) or not os.path.isdir(pwd):
        return state._replace(known=False)
    known = state.known and c.sep in (';', '&&', ')')
    return state._replace(here=resolve_path(pwd), pwd=pwd, known=known)


def walk(cmd, cwd='', *, contextual=False):
    """Return commands with their working directories in the applicable shell."""
    out = []
    base = cwd or os.getcwd()
    state = initial = ShellState(base, base, True, '', {})
    frames, entered, assignment_env = {}, {}, {}
    parsed = commands(cmd)
    # Substitutions are visited after their hosts. Even the basic walk needs entry
    # snapshots for them and for any enclosing shell scripts or groups.
    track_frames = contextual or any(c.frame and (c.frame.in_substitution or c.frame.parent) for c in parsed)

    def frame_state(frame):
        if frame not in frames:
            if frame and frame.parent:
                parent = frame_state(frame.parent)
                parent = parent._replace(known=parent.known and not frame.unknown)
            elif frame and frame.caller:
                parent = entered[frame.caller]
                if frame.substitution:
                    env = assignment_env.get((frame.caller, frame.assignment), parent.env)
                    parent = parent._replace(known=parent.known and not frame.unknown, env=env)
                elif frame.caller.name in SHELLS:
                    # Assignments in the calling shell may not be exported to a new shell.
                    known = (parent.known and not frame.unknown and
                             frame.caller.original[0] == frame.caller.argv[0] and 'PWD' not in parent.env)
                    parent = parent._replace(env={}, last='')
                    parent = parent._replace(known=known)
            else:
                parent = initial._replace(known=not frame or not frame.unknown)
            frames[frame] = parent._replace(env=parent.env.copy())
        return frames[frame]

    for c in parsed:
        if track_frames:
            state = frame_state(c.frame)
            state = state._replace(known=state.known and c.cwd_known)
            c.cwd_known = state.known
            entered[c] = state._replace(env=state.env.copy())
        here, _, _, last, env = state

        def uncertain(text):
            return any(isinstance(env.get(m[1] or m[2]), ConditionalValue) for m in VARIABLE.finditer(text))

        def put(text):
            return expand_variables(text, env)

        # If an unset interpreter variable would leave only a flag as the
        # command, check the sole possible interpreter. Never guess a path.
        if len(c.argv) > 1 and c.argv[1].startswith('-') and (match := VARIABLE.fullmatch(c.argv[0])):
            value = env.get(match[1] or match[2])
            if isinstance(value, ConditionalValue) and re.fullmatch(r'python[\d.]*', os.path.basename(value.candidate)):
                c.argv[0] = value.candidate
        c.uncertain_expansion = any(uncertain(a) for a in c.argv) or any(uncertain(t) for _, t in c.redirects)
        c.argv, c.raw = [put(a) for a in c.argv], put(c.raw)  # OUT=/somewhere; tool --to $OUT/x writes there
        c.redirects = [(op, put(target)) for op, target in c.redirects]
        c.bodies = [put(body) for body in c.bodies]
        # Pure assignments expand left to right. Export arguments and command
        # arguments have already expanded against the entry environment.
        assignments = c.argv[1:] if c.name == 'export' else ()
        if not c.argv and all(w in KEYWORDS or re.match(r'[A-Za-z_]\w*=', w) for w in c.original):
            assignments = c.original
        # Pipeline stages have their own environments. A conditional assignment
        # is visible to later words in the same command, but may never run.
        if c.in_pipeline or c.conditional:
            env = env.copy()
        changed = set()
        for index, w in enumerate(assignments):
            if not re.match(r'[A-Za-z_]\w*=', w):
                continue
            if not c.argv:
                if SUBST in w:
                    assignment_env[c, index] = env.copy()
                w = put(w)
            name, _, value = w.partition('=')
            changed.add(name)
            if uncertain(value):
                env[name] = ConditionalValue()
            elif '$' in value or SUBST in value:
                env.pop(name, None)  # set from something this cannot read: unknown from here on
            else:
                env[name] = value
        if c.conditional and not c.in_pipeline:
            for name in changed:
                value = env.get(name)
                if value != state.env.get(name) or value is None:
                    unbound = name not in state.env and name not in os.environ
                    candidate = value if unbound and isinstance(value, str) else ''
                    state.env[name] = ConditionalValue(candidate)
        if c.original[:1] == ['for'] and len(c.original) > 1:
            state.env[c.original[1]] = ConditionalValue()
        out.append((c, here))
        if track_frames:
            state = logical_cd(c, state)
        # Keep the basic walk's best estimate (including pushd and $_) when
        # logical_cd cannot establish a directory. It remains untrusted.
        if not contextual and (not track_frames or not state.known) and c.name in ('cd', 'pushd'):
            if not c.piped_input and c.sep in (';', '&&', '\n') and len(c.argv) > 1 and not c.argv[1].startswith('-'):
                here = absolute(last if c.argv[1] == '$_' and last else c.argv[1], here) or here
            state = state._replace(here=here)
        state = state._replace(last=c.argv[-1] if c.argv else last)
        if track_frames:
            frames[c.frame] = state
    return out


WRITERS_LAST = {'cp', 'mv', 'install', 'ln', 'rsync', 'scp'}
WRITERS_ALL = {'touch', 'mkdir', 'rm', 'rmdir', 'truncate', 'chmod', 'chown', 'tee', 'unlink', 'shred'}
KNOWN_ARGS = WRITERS_LAST | WRITERS_ALL | {'dd'}  # commands whose written paths their arguments tell
FIND_EXEC = {'-exec', '-execdir', '-ok', '-okdir'}
FIND_OUTPUT = {'-fprint', '-fprint0', '-fprintf', '-fls'}


FIND_FILTERS = {'-name', '-path', '-type', '-mindepth', '-maxdepth'}


def find_effects(c, cwd):
    """Check file outputs separately from traversal and the commands run by find."""
    roots, expr = find_parts(c)
    traversal = [absolute(word, cwd) for word in roots]
    writes, mutating_exec, at_cwd = [], False, False
    args = iter(expr)
    for word in args:
        if word in FIND_FILTERS:
            next(args, None)
        elif word in FIND_OUTPUT:
            writes.append(absolute(next(args, ''), cwd))
            if word == '-fprintf':
                next(args, None)
        elif word in FIND_EXEC:
            argv = []
            for arg in args:
                if arg in (';', '+'):
                    break
                argv.append(arg)
            nested = Cmd(_unwrap(argv), [], ';', ' '.join(argv))
            if not argv or not simple_read_only(nested):
                mutating_exec = True
                at_cwd |= word in ('-exec', '-ok')
    named = mentioned_paths(c, cwd)
    if mutating_exec:
        writes += traversal + named + ([absolute('.', cwd)] if at_cwd else [])
        named = []
    return writes, named


FIND_TYPES = dict(f=stat.S_IFREG, d=stat.S_IFDIR, l=stat.S_IFLNK, b=stat.S_IFBLK,
                  c=stat.S_IFCHR, p=stat.S_IFIFO, s=stat.S_IFSOCK)


def find_delete_candidates(c, cwd):
    """Existing entries removed by a conjunction of supported predicates, or None if unclear."""
    roots, expr = find_parts(c)
    if c.opaque or any(a in ('-H', '-L', '-x', '-follow') for a in c.argv[1:]):
        return None
    filters, depths, deletes = [], {}, False
    args = iter(expr)
    for flag in args:
        if flag == '-delete' and not deletes:
            deletes = True
        elif flag in FIND_OUTPUT:
            next(args, None)
            if flag == '-fprintf':
                next(args, None)
        elif flag in FIND_FILTERS and not deletes:
            value = next(args, None)
            if (not isinstance(value, ShellWord) or value.first_glob() is not None or '$' in value or
                    any(ch in '{}' and not q for ch, q in zip(value, value.quoted))):
                return None
            if flag in ('-name', '-path') and any(token in value for token in ('\\', '[', ']')):
                return None  # libc find variants disagree on bracket expressions and escapes
            if flag in ('-mindepth', '-maxdepth'):
                if flag in depths or not re.fullmatch(r'[0-9]{1,9}', value):
                    return None
                depths[flag] = int(value)
            elif flag == '-type' and value not in FIND_TYPES:
                return None
            else:
                filters.append((flag, value))
        else:
            return None
    if not deletes or not (filters or depths):
        return None
    for word in roots:
        if (not literal_operand(word) or word.first_glob() is not None
                or (not c.cwd_known and not os.path.isabs(word)) or any(part == '..' for part in word.split('/'))):
            return None
    deleted = []
    budget = 20_000
    minimum, maximum = depths.get('-mindepth', 0), depths.get('-maxdepth', float('inf'))

    def visit(display, depth):
        nonlocal budget
        budget -= 1
        if budget < 0:
            raise OverflowError
        path = os.path.join(cwd, display)
        mode = stat.S_IFMT(os.lstat(path).st_mode)
        empty = True
        if mode == stat.S_IFDIR:
            with os.scandir(path) as children:
                for child in children:
                    if depth >= maximum:
                        empty = False
                        break
                    empty = visit(os.path.join(display, child.name), depth + 1) and empty
        name = os.path.basename(display.rstrip('/'))
        matched = minimum <= depth <= maximum and all(
            mode == FIND_TYPES[value] if flag == '-type' else
            wildcards.matches(name if flag == '-name' else display, value, case_sensitive=True)
            for flag, value in filters)
        if matched and empty:
            deleted.append(ShellPath(resolve_path(path), None, resolve_entry(path)))
            return True
        return False

    try:
        for word in roots:
            display = os.path.expanduser(str(word)) if word and not word.quoted[0] else str(word)
            if not absolute(word, cwd):
                return None
            visit(display, 0)
    except (OSError, OverflowError, RecursionError):
        return None
    return deleted


DELETE_FLAGS = {
    'rm': ('dfiIRrvx', {'--dir', '--force', '--interactive', '--interactive=always', '--interactive=once',
                        '--interactive=never', '--one-file-system', '--preserve-root', '--no-preserve-root',
                        '--recursive', '--verbose'}),
    'rmdir': ('v', {'--verbose', '--ignore-fail-on-non-empty'}),
    'unlink': ('', set()),
    'mv': ('fhinTv', {'--force', '--interactive', '--no-clobber', '--no-target-directory', '--verbose'}),
}


def removal_targets(c, cwd):
    """(deletions, writes) for command forms whose deletion effects are known."""
    if c.opaque or not c.argv or not c.original or c.original[0] != c.argv[0]:
        return None  # wrappers can change argv, the environment or the working directory
    if c.argv[0] not in (c.name, f'/bin/{c.name}', f'/usr/bin/{c.name}'):
        return None
    args = c.argv[1:]
    if c.name == 'find':
        if '-delete' not in args or FIND_EXEC.intersection(args) or any(
                '$' in a or a in ('-H', '-L', '-follow', '-files0-from') or a.startswith('-files0-from=') for a in args):
            return None
        operands, _ = find_parts(c)
        writes, _ = find_effects(c, cwd)
    elif c.name in DELETE_FLAGS:
        short, long = DELETE_FLAGS[c.name]
        operands, options = [], True
        for arg in args:
            if options and arg == '--':
                options = False
            elif options and arg.startswith('-') and arg != '-':
                if arg not in long and (arg.startswith('--') or any(flag not in short for flag in arg[1:])):
                    return None
            else:
                operands.append(arg)
        writes = []
        if c.name == 'mv':
            if len(operands) < 2:
                return None
            target = operands.pop()
            if not c.cwd_known and not os.path.isabs(target):
                return None
            writes = [absolute(target, cwd)]
            if not writes[0] or not literal_operand(target):
                return None
    else:
        return None
    if not c.cwd_known and any(not os.path.isabs(word) for word in operands):
        return None
    deletes = [absolute(word, cwd) for word in operands]
    if not deletes or not all(deletes) or not all(map(literal_operand, operands)):
        return None
    for word, path in zip(operands, deletes):
        if '/' not in word and any(os.path.basename(p.entry).startswith('-') for p in glob_paths(path)):
            return None  # a bare glob can contribute options as well as path operands
    if c.name == 'find':
        candidates = find_delete_candidates(c, cwd)
        if candidates is not None:
            deletes = candidates
    writes += redirect_targets(c, cwd)
    return (deletes, writes) if all(writes) else None


def literal_operand(word):
    """Shell syntax whose expansion the path checker can account for."""
    if not isinstance(word, ShellWord):
        return False
    glob = word.first_glob()
    if glob is not None and '/' in word[glob:]:
        return False
    for i, (ch, quoted) in enumerate(zip(word, word.quoted)):
        if ch == '$' or (not quoted and (ch in '{}' or ch.isspace() or (ch == '~' and i != 0))):
            return False
    return True


def path_operands(args):
    if '--' not in args:
        return [a for a in args if not a.startswith('-')]
    end = args.index('--')
    return [a for a in args[:end] if not a.startswith('-')] + args[end + 1:]


def target_directory_option(option):
    """Value attached to a cp/mv target-directory flag, or an empty string for the next argument."""
    flag = option.split('=', 1)[0]
    if flag.startswith('--ta') and '--target-directory'.startswith(flag):
        return option[len(flag) + 1:] if '=' in option else ''
    if short := re.match(r'^-[finRrvp]*t', option):
        return option[short.end():]
    return None


def transfer_targets(c, cwd):
    """Local cp/mv changes, including the per-source destination inside an existing directory."""
    if c.name not in ('cp', 'mv') or c.opaque:
        return None
    operands, directory, exact, recursive = [], None, False, False
    args = iter(c.argv[1:])
    for option in args:
        if option == '--':
            operands.extend(args)
            break
        if option == '--parents':
            return None  # cp preserves source path components under the destination
        recursive |= option in ('--recursive', '--archive') or any(
            short_flag([option], flag) for flag in 'Rra')
        value = target_directory_option(option)
        if value is not None:
            directory = value or next(args, '')
        elif option in ('-S', '--suffix'):
            next(args, None)
        elif option == '--no-target-directory' or re.fullmatch(r'-[a-zA-Z]*T[a-zA-Z]*', option):
            exact = True
        elif not option.startswith('-'):
            operands.append(option)
    if len(operands) < (1 if directory else 2):
        return None
    target = absolute(directory or operands.pop(), cwd)
    if not target:
        return None
    sources = []
    names = set()
    for word in operands:
        source = absolute(word, cwd)
        if not source:
            return None
        resolved = glob_paths(source) or [source]
        sources.extend(resolved)
        # BSD cp -R src/ copies the contents of src into the destination.
        if word.rstrip('/').split('/')[-1] == '.' or c.name == 'cp' and recursive and word.endswith('/'):
            names.add('.')
        else:
            names.update(os.path.basename(getattr(p, 'entry', p)) for p in resolved)
    writes = []
    for path in (glob_paths(target) or [target]):
        if not exact and (directory or os.path.isdir(path)):
            writes += [absolute(ShellWord(os.path.join(getattr(path, 'entry', path), name)), cwd)
                       for name in sorted(names)]
        else:
            writes.append(path)
    return writes + (sources if c.name == 'mv' else [])


def touched_paths(c, cwd=''):
    """The paths a simple command may change: for the commands whose arguments are known (cp, mv, rm, tee, sed -i...)
    their targets (and a move's sources, which disappear), for anything else every path it names."""
    sure, named = touched(c, cwd)
    return sure + named


def touched(c, cwd='', *, extended=False):
    """(the paths a simple command certainly writes, the paths it names and may write). The first: redirections,
    the targets of commands whose arguments are known, what python code opens for writing, a repository git
    changes, where an inline script runs. The second: every path named by a program whose arguments are not
    known, which may just as well be its input."""
    redirected = redirect_targets(c, cwd)
    if not getattr(cwd, 'cwd_known', True) and (code := python_code(c)) is not None:
        targets = python_absolute_targets(code)
        return (targets if targets is not None else [cwd]) + redirected, []
    if python_reads_only(c) or all(re.fullmatch(r'\w+=.*', a) for a in c.argv) or c.name in ('export', 'local', 'declare',
                                                                                            'readonly', 'unset'):
        return redirected, []  # reading code, a variable assignment: nothing written but by redirection
    if c.name == 'git':
        return write_targets(c, cwd) + redirected, []  # its repository; a commit message is text
    if c.name == 'find':
        if not extended and '-delete' in c.argv[1:]:
            return search_roots(c, cwd, []) + redirected, []
        if extended:
            writes, named = find_effects(c, cwd)
            if '-delete' in c.argv[1:]:
                roots, _ = find_parts(c)
                return [absolute(word, cwd) for word in roots] + writes + redirected, []
            return writes + redirected, named
    named = python_targets(c, cwd)
    if named is not None:
        return named + redirected, []
    if inline_script(c) and not any(a.startswith('-i') for a in c.argv):
        return [absolute('.', cwd)] + redirected, []  # where it runs: the paths in its text are not told apart
    if c.name in READ_COMMANDS and c.name != 'sort':
        return redirected, []  # cat, echo, grep... write only where redirected; heredoc text is data, a substitution is its own command
    if c.name == 'sqlite3':
        parsed = sqlite_args(c)
        if not c.opaque and sqlite_read_only(c, parsed):
            return redirected, []
        sqlite_input = parsed[1] + parsed[2] + list(c.stdin_scripts()) + [literal_pipe_input(c)]
        sure = [absolute(target, cwd) for target in sqlite_file_targets(sqlite_input)]
        sure.extend(absolute(ShellWord(target), cwd) for target in sqlite_outputs(sqlite_input))
        return redirected + sure, mentioned_paths(c, cwd)
    if c.name == 'security':
        sure, args = security_targets(c, cwd)
        return redirected + sure, mentioned_paths(c, cwd, args=args)
    if c.opaque:
        return redirected, mentioned_paths(c, cwd)
    if c.name == 'sort':
        args = iter(c.argv[1:])
        for arg in args:
            if arg == '--':
                break
            if arg in ('--output', '-o'):
                target = next(args, '')
            elif arg.startswith('--output='):
                target = arg.partition('=')[2]
            elif match := re.fullmatch(r'-[bdfghimnrsuVMRz]*o(.*)', arg):
                target = match[1] or next(args, '')
            else:
                continue
            if target:
                redirected.append(absolute(target, cwd))
        return redirected, []
    if c.name in ('sed', 'awk', 'gawk') and not any(a.startswith(('-i', '--in-place')) for a in c.argv):
        program = ' '.join(c.argv[1:])
        if not re.search(r'(?:^|[;{\s])w\s+\S|print[f]?\b[^;}]*>\s*\S|system\s*\(|\|\s*"', program):
            return redirected, []  # a filter: no w command, no print > file, no system()
    if c.name in WRITERS_LAST | WRITERS_ALL | {'dd', 'sed', 'perl'}:
        out = write_targets(c, cwd, extended=extended)
        if c.name == 'mv':
            operands = path_operands(c.argv[1:]) if extended else [a for a in c.argv[1:] if not a.startswith('-')]
            out += [absolute(a, cwd) for a in operands]
        if c.name in ('sed', 'perl') and not out:
            return redirected, mentioned_paths(c, cwd)
        return out + redirected, []
    unpacked = archive_targets(c, cwd)
    if unpacked is not None:
        return unpacked + redirected, []
    if not_written(c):
        return redirected, []
    return redirected, mentioned_paths(c, cwd)


SECURITY_OPTIONS = {
    'import': (1, 'ktfPaT', 'Awx', 'k'),
    'export': (1, 'ktfPo', 'wp', 'o'),
    'add-generic-password': (1, 'acCDGjlspwXT', 'hAU', ''),
    'add-internet-password': (5, 'acdDjlprstPwXT', 'hAU', ''),
    'create-keypair': (11, 'asftdkT', 'hA', 'k'),
}


def security_targets(c, cwd):
    """Known destinations and remaining path arguments of security's keychain subcommands."""
    args = iter(c.argv[1:])
    for subcommand in args:
        if subcommand == '-p':
            next(args, None)
        elif subcommand not in ('-h', '-i', '-l', '-q', '-v', '--'):
            break
    else:
        return [], []
    # The CLI accepts abbreviated subcommands. Shorter create-key prefixes select create-keychain.
    name = next((n for n, (minimum, _, _, _) in SECURITY_OPTIONS.items()
                 if len(subcommand) >= minimum and n.startswith(subcommand)), '')
    if not name:
        return [], list(args)
    _, values, switches, written = SECURITY_OPTIONS[name]
    sure, named = [], []
    for arg in args:
        if arg == '--':
            named.extend(args)
            break
        flags = arg[1:] if arg.startswith('-') else ''
        option = next((i for i, flag in enumerate(flags) if flag not in switches), len(flags))
        if option == len(flags) or flags[option] not in values:
            named.append(arg)
            continue
        flag = flags[option]
        value = flags[option + 1:] or next(args, '')
        if flag == written and value:
            sure.append(absolute(value, cwd))
        elif flag != 'T':  # trusted application on the subcommands that accept -T
            named.append(value)
        if name == 'import' and flag == 'a':
            named.append(next(args, ''))  # the attribute value follows the name
    return sure, named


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
            [x[len('--directory='):] for x in a if x.startswith('--directory=')]
        if 'x' in flags or '--extract' in a or '--get' in a:
            return [absolute(d, cwd) for d in dirs or ['.']]
        if 'c' in flags or 'r' in flags or 'u' in flags or '--create' in a:
            files = [a[i + 1] for i, x in enumerate(a[:-1]) if x == '--file' or (not x.startswith('--') and
                     (x.startswith('-') or i == 0) and x.endswith('f'))] + [x[len('--file='):] for x in a if x.startswith('--file=')]
            return [absolute(f, cwd) for f in files if f != '-']
        return []
    if c.name == 'unzip':
        if any(re.fullmatch(r'-[a-zA-Z]*[ltpZv][a-zA-Z]*', x) for x in a):
            return []
        dirs = [a[i + 1] for i, x in enumerate(a[:-1]) if x == '-d']
        return [absolute(d, cwd) for d in dirs or ['.']]
    return None


SHELL_BUILTINS = {'cd', 'test', '[', '[[', '((', 'true', 'false', 'echo', 'printf', 'command', 'type', 'exit', 'export',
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
    options = iter(c.argv[1:])
    for arg in options:
        if arg in ('-', '--') or not arg.startswith('-') or arg.startswith('-m'):
            break
        if arg in ('-W', '-X', '--check-hash-based-pycs'):
            next(options, None)
        elif match := re.match(r'^-[bBdEiIOPqRsSuvVx]*c', arg):
            return arg[match.end():] or next(options, '')
    rest = [a for a in c.argv[1:] if a != '-']
    inputs = list(c.stdin_scripts())
    if inputs and all(a.startswith('-') and a != '-m' for a in rest):
        return '\n'.join(inputs)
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


def python_absolute_targets(code):
    """With no trusted cwd, require every detected write to name a literal absolute path.
    Return None on uncertainty, including a single unresolved write among known ones."""
    import ast
    try:
        tree = ast.parse(code)
    except (SyntaxError, ValueError, RecursionError):
        return None

    aliases = {}
    for node in ast.walk(tree):
        if not isinstance(node, (ast.Import, ast.ImportFrom)):
            continue
        for alias in node.names:
            if isinstance(node, ast.ImportFrom):
                if alias.name == '*' or node.level:
                    return None
                local, full = alias.asname or alias.name, node.module + '.' + alias.name
            else:
                local = alias.asname or alias.name.split('.')[0]
                full = alias.name if alias.asname else local
            if aliases.setdefault(local, full) != full:
                return None  # different bindings in separate branches or scopes

    def qualified(node):
        parts = []
        while isinstance(node, ast.Attribute):
            parts.append(node.attr)
            node = node.value
        if isinstance(node, ast.Name):
            parts.append(aliases.get(node.id, node.id))
        return '.'.join(reversed(parts))

    def literal(node):
        return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None

    def is_open(node):
        return isinstance(node, ast.Call) and qualified(node.func).split('.')[-1] == 'open'

    handles = {item.optional_vars.id for item in ast.walk(tree) if isinstance(item, ast.withitem)
               and isinstance(item.optional_vars, ast.Name) and is_open(item.context_expr)}
    targets = []
    for call in ast.walk(tree):
        if not isinstance(call, ast.Call):
            continue
        func, args = call.func, call.args
        full = qualified(func)
        module, _, name = full.rpartition('.')
        if (full.startswith(('subprocess.', 'importlib.', 'os.exec', 'os.spawn', 'os.posix_spawn', 'runpy.'))
                or full in ('os.system', 'os.popen', 'os.startfile', 'os.fork')
                or name in ('exec', 'eval', '__import__')):
            return None
        owner = func.value if isinstance(func, ast.Attribute) else None
        path_method = isinstance(owner, ast.Call) and qualified(owner.func) in ('Path', 'pathlib.Path')
        if name == 'open':
            if not path_method and full not in ('open', 'io.open', 'builtins.open'):
                return None
            pos = 0 if path_method else 1
            mode = next((kw.value for kw in call.keywords if kw.arg == 'mode'),
                        args[pos] if len(args) > pos else None)
            if any(kw.arg is None for kw in call.keywords) or any(isinstance(a, ast.Starred) for a in args):
                return None
            if mode is None or literal(mode) in ('r', 'rt', 'rb'):
                continue
            paths = owner.args if path_method else [args[0] if args else next(
                (kw.value for kw in call.keywords if kw.arg == 'file'), None)]
        elif path_method and name in ('write_text', 'write_bytes', 'touch', 'mkdir', 'unlink', 'rmdir'):
            paths = owner.args
        elif name in ('rename', 'move') or (name == 'replace' and (path_method or module == 'os')):
            paths = owner.args + args[:1] if path_method else args[:2]
            if len(paths) != 2:
                return None
        elif name in ('remove', 'unlink', 'rmdir', 'rmtree', 'mkdir', 'makedirs', 'save', 'savefig',
                      'savez', 'savez_compressed', 'to_csv', 'to_parquet', 'to_json', 'to_excel', 'to_hdf', 'to_sql'):
            paths = args[:1]
        elif name in ('copy', 'copy2', 'copyfile', 'copytree', 'copymode', 'copystat') and module == 'shutil':
            paths = args[1:2]
        elif name in ('write', 'writelines') and (is_open(owner) or getattr(owner, 'id', '') in handles):
            continue  # ast.walk also checks the open call itself
        elif PY_WRITES.search((full if module else '.' + name) + '('):
            return None
        else:
            continue
        if not paths or (path_method and len(owner.args) != 1):
            return None
        for arg in paths:
            path = literal(arg)
            if not path or not os.path.isabs(path) or '\0' in path:
                return None
            targets.append(ShellPath(resolve_path(path), None))
    return targets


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
    return [ShellPath(absolute(m, cwd), None) for m in dict.fromkeys(found)] or [absolute('.', cwd)]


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
            and ('-e' in c.argv or any(True for _ in c.stdin_scripts())))


PY_WRITES = re.compile(r"open\([^)]*,\s*(?:mode\s*=\s*)?['\"][rbt]*[wax+]|\.write\(|write_(?:text|bytes)|\bunlink\(|os\.remove|"
                       r'\brename\(|os\.replace|rmtree|mkdir|makedirs|\btouch\(|json\.dump\(|pickle\.dump\(|shutil\.|'
                       r'chmod|chown|symlink|link_to|subprocess|os\.system|popen|\bexec\s*\(|truncate|set_config|update_json|'
                       r'__import__|importlib|to_(?:csv|parquet|pickle|json|excel|feather|hdf|sql)\(|savefig|savez?\(|\.save\(', re.I)


def write_targets(c, cwd='', *, extended=False):
    """Paths a simple command writes, as far as its words tell (redirections are listed separately)."""
    args = [a for a in c.argv[1:] if not a.startswith('-')]
    name = c.name
    if extended and name in ('cp', 'mv', 'rm', 'rmdir', 'unlink'):
        args = path_operands(c.argv[1:])
    explicit = []
    if extended and name in ('cp', 'mv'):
        options = iter(c.argv[1:])
        for option in options:
            if option == '--':
                break
            target = target_directory_option(option)
            if target is not None:
                explicit.append(absolute(target or next(options, ''), cwd))
    if name in WRITERS_LAST and args:
        last = args[-1]
        return explicit if ':' in last.split('/')[0] else explicit + [absolute(last, cwd)]
    if explicit:
        return explicit
    if name in WRITERS_ALL:
        return [absolute(a, cwd) for a in args if not (name in ('chmod', 'chown') and a is args[0])]
    if name == 'sed':
        # BSD accepts a separated backup suffix after -i. GNU interprets it as an operand.
        files = [p for bsd in (False, True) for inplace, _, _, operands in [_sed_args(c.argv, bsd=bsd)]
                 if inplace for p in operands if p and p != '-']
        return list(dict.fromkeys(absolute(p, cwd) for p in files))
    if name == 'perl' and any(a.startswith('-i') or a.startswith('--in-place') for a in c.argv):
        args = [a for a in args if a]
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
