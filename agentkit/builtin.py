"""Built-in rules: true for anyone, on from day one. Personal rules (hosts, paths, accounts) never live here;
they go in the user's policy.json or rule scripts.

Each rule states its three registry fields and its examples; the daily self-test runs the examples.
"""
import re
import subprocess
from pathlib import Path

from . import config, store
from .adapters import tool
from .i18n import t
from .rules import Rule, read_only, segments, words


def shell(cmd):
    return {'event': 'before_tool', 'tool': tool('Bash', 'shell', command=cmd)}


def write(path, text=''):
    return {'event': 'before_tool', 'tool': tool('Write', 'write', paths=[path], text=text)}


def cmd_of(e):
    tl = e.get('tool') or {}
    return tl.get('command', '') if tl.get('kind') == 'shell' else ''


# ------------------------------------------------------------ never skip commit hooks

VALUE_OPTIONS = ('-m', '-F', '-c', '-C', '--message', '--file', '--author', '--date')


def commit_skips_hooks(cmd, depth=0):
    w = words(cmd)
    for i, word in enumerate(w):
        if depth < 3 and re.search(r'\s', word) and (i == 0 or w[i - 1] not in VALUE_OPTIONS) \
                and commit_skips_hooks(word, depth + 1):
            return True
        if word != 'commit' or 'git' not in w[max(0, i - 4):i]:
            continue
        j = i + 1
        while j < len(w) and w[j] not in ('&&', '||', ';', '|') and not w[j].endswith(';'):
            a = w[j]
            if a == '--no-verify':
                return True
            if a in VALUE_OPTIONS:
                j += 2
                continue
            if re.fullmatch(r'-[a-zA-Z]+', a) and 'n' in a[1:a.find('m') if 'm' in a else None]:
                return True
            j += 1
    return False


def hook_bypass(e, ctx):
    cmd = cmd_of(e)
    if cmd and (commit_skips_hooks(cmd) or re.search(r'\bgit\b[^;&|\n]*-c\s+core\.hooksPath=', cmd)):
        return t('rule.hook-bypass')


# ------------------------------------------------------------ no force push

def force_push(e, ctx):
    for seg in segments(cmd_of(e)):
        w = words(seg)
        if 'git' in w and 'push' in w and any(a in ('--force', '-f') or re.fullmatch(r'-[a-zA-Z]*f[a-zA-Z]*', a)
                                             for a in w[w.index('push') + 1:]):
            return t('rule.force-push')


# ------------------------------------------------------------ private keys stay private

KEY = re.compile(r'(?:\.ssh/id_[A-Za-z0-9_]+|\b[\w.-]+\.(?:pem|key))(?![\w.]*\.pub)\b')
SHOWS = re.compile(r'\b(?:cat|less|more|head|tail|cp|scp|rsync|base64|xxd|od|strings|curl|nc)\b')


def private_key(e, ctx):
    tl = e.get('tool') or {}
    if tl.get('kind') == 'shell':
        for seg in segments(tl.get('command', '')):
            if SHOWS.search(seg) and KEY.search(seg) and 'ssh-keygen' not in seg:
                return t('rule.private-key')
    if tl.get('kind') == 'read' and any(KEY.search(p) for p in tl.get('paths', [])):
        return t('rule.private-key')


# ------------------------------------------------------------ test exit codes are not swallowed by pipes

NOT_RUNNING = ('pgrep', 'pkill', 'grep', 'rg', 'ps', 'ls', 'cat', 'find', 'echo', 'git', 'which')


def test_exit(e, ctx):
    cmd = cmd_of(e)
    if not cmd or 'pipefail' in cmd:
        return None
    tools = re.compile(config.policy().get('test_tools') or r'pytest|unittest')
    for m in re.finditer(r'\|\s*(tail|head|grep)\b', cmd):
        producer = re.split(r'[;&|(\'"]|\bbash -i?c\b', cmd[:m.start()])[-1].strip()
        w = producer.split()
        if w and tools.search(producer) and w[0] not in NOT_RUNNING:
            return t('rule.test-exit')


# ------------------------------------------------------------ never edit a running shell script in place

def script_running(p):
    p = Path(p).expanduser()
    try:
        out = subprocess.run(['ps', '-axo', 'command='], capture_output=True, text=True, timeout=3).stdout
    except (OSError, subprocess.TimeoutExpired):
        return False
    me = 'agent-kit'
    return any(re.search(rf'(?:^|[\s/]){re.escape(p.name)}(?:\s|$)', line) and me not in line and
               (str(p) in line or re.match(r'^\S*(?:ba|z|da)?sh\s', line)) for line in out.splitlines())


def running_script(e, ctx):
    tl = e.get('tool') or {}
    targets = []
    if tl.get('kind') == 'write':
        targets = [p for p in tl.get('paths', []) if p.endswith(('.sh', '.bash'))]
    elif tl.get('kind') == 'shell':
        targets = [m.group(1).strip('\'"') for m in re.finditer(
            r'(?:\bsed\s+(?:-\w*\s+)*-i\S*|\bperl\s+-\w*i\S*)[^;&|\n]*?(\S+\.(?:sh|bash))\b', tl.get('command', ''))]
    for p in targets:
        if ctx.get('self_test') and p.endswith('agent-kit-selftest-running.sh'):
            return t('rule.running-script', path=p)
        if script_running(p):
            return t('rule.running-script', path=p)


# ------------------------------------------------------------ norms, policy and registry belong to governance

def governed_paths(ctx):
    """Files only the governance seat writes: the norms (global and the project's AGENTS.md, CLAUDE.md,
    GEMINI.md), global memory, the policy, rule scripts, the seat registry and the governance files —
    and every other seat's memory and to-dos (each seat writes only its own)."""
    from .memory import seat_key
    h = store.home()
    out = [str(h / 'norms.md'), str(h / 'policy.json'), str(h / 'seats.json'), str(h / 'rules') + '/',
           str(h / 'governance') + '/', str(h / 'global') + '/']
    root = ctx.get('project') or ''
    if root and config.feature('norms'):
        out += [str(Path(root) / n) for n in ('AGENTS.md', 'CLAUDE.md', 'GEMINI.md')]
    seats_dir = h / 'seats'
    if seats_dir.exists() and ctx.get('seat'):
        mine = seat_key(ctx['seat'])
        out += [str(p) + '/' for p in seats_dir.iterdir() if p.is_dir() and p.name != mine]
    return out


def touches(paths_or_cmd, governed, is_cmd=False):
    if is_cmd:
        return [g for g in governed if g.rstrip('/') in paths_or_cmd or g.replace(str(Path.home()), '~').rstrip('/') in paths_or_cmd]
    hits = []
    for p in paths_or_cmd:
        rp = str(Path(p).expanduser().resolve()) if p else ''
        for g in governed:
            rg = str(Path(g.rstrip('/')).expanduser().resolve()) + ('/' if g.endswith('/') else '')
            if (g.endswith('/') and rp.startswith(rg)) or rp == rg:
                hits.append(g)
    return hits


GOVERNANCE_CLI = re.compile(r'\bagent-kit\s+(?:seat\s+(?:admit|drop|duty|governance)|inbox\s+close|grant|norms\s+render|'
                            r'error\s+classify|import-memory|ask|tell|memory\s+(?:promote|confirm|reject)|todo\s+assign)\b')


def governance_files(e, ctx):
    if ctx.get('governance') or ctx.get('tier', 0) < 1:
        return None
    tl = e.get('tool') or {}
    gov = governed_paths(ctx)
    if tl.get('kind') == 'write':
        hits = touches(tl.get('paths', []), gov)
    elif tl.get('kind') == 'shell':
        cmd = tl.get('command', '')
        m = GOVERNANCE_CLI.search(cmd)
        if m:
            return t('rule.governance-cli', cmd=m.group(0))
        hits = [] if read_only(cmd) or re.search(r'\bagent-kit\s+(?:propose|error\s+report|reply)\b', cmd) else touches(cmd, gov, True)
    else:
        return None
    if hits:
        return t('rule.governance-files', path=hits[0])


# ------------------------------------------------------------ strict tier: read-only until admitted

def strict_readonly(e, ctx):
    if ctx.get('tier', 0) < 2 or ctx.get('registered', True):
        return None
    tl = e.get('tool') or {}
    if tl.get('kind') == 'read' or (tl.get('kind') == 'shell' and read_only(tl.get('command', ''))):
        return None
    if tl.get('kind') == 'shell' and re.match(r'\s*agent-kit\s+(?:propose|status|seat\s+(?:approve|list))\b', tl.get('command', '')):
        return None
    return t('rule.strict-readonly')


# ------------------------------------------------------------ stop checks

def clean_reply(text):
    text = re.sub(r'```.*?```', ' ', text or '', flags=re.S)
    return re.sub(r'`[^`]*`', ' ', text)


def promise_todo(e, ctx):
    st = ctx.get('state') or {}
    reply = e.get('reply', '')
    if st.get('touched_todo') or 'agent-kit todo' in reply or re.search(r'不用记进|no to-do needed', reply, re.I):
        return None
    pats = config.policy().get('patterns', {})
    auto = re.compile(pats.get('auto_followup') or r'$^', re.I)
    clean = clean_reply(reply)
    for p in pats.get('promise', []):
        for m in re.finditer(p, clean, re.I):
            start = max(clean.rfind('。', 0, m.start()), clean.rfind('. ', 0, m.start())) + 1
            ends = [i for i in (clean.find('。', m.end()), clean.find('. ', m.end())) if i >= 0]
            sentence = clean[start:min(ends) if ends else None]
            if not auto.search(sentence):
                return t('rule.promise-todo', phrase=m.group(0)[:40])


def rule_landed(e, ctx):
    st = ctx.get('state') or {}
    said = st.get('prompt', '') or e.get('prompt', '')
    said = re.sub(r'<[a-z-]+[^>]*>.*?</[a-z-]+>', ' ', said, flags=re.S)
    if not said.strip() or said.lstrip().startswith('<') or len(said) > 600:
        return None
    m = re.search(config.policy().get('patterns', {}).get('standing') or r'$^', said, re.I)
    if not m or st.get('touched_durable') or st.get('proposed'):
        return None
    if re.search(r'不用落到文件|not a standing rule|already covered by', e.get('reply', ''), re.I):
        return None
    return t('rule.rule-landed', word=m.group(0))


def cjk_share(text):
    text = clean_reply(text)
    text = re.sub(r'https?://\S+|[\w./~-]*/[\w./~-]+', ' ', text)
    return len(re.findall(r'[一-鿿]', text)), len(re.findall(r'[A-Za-z]', text))


def reply_language(e, ctx):
    lang = config.language()
    if lang != 'zh':
        return None
    cjk, latin = cjk_share(e.get('reply', ''))
    if latin > 300 and cjk < latin / 6:
        return t('rule.reply-language')


def push_ci(e, ctx):
    st = ctx.get('state') or {}
    if st.get('pushed') and not st.get('ci_checked'):
        return t('rule.push-ci')


# ------------------------------------------------------------ the catalogue

F = dict  # registry fields

RULES = [
    Rule('AK-hook-bypass', ['before_tool'], hook_bypass, fields=F(
        reversible='no: a skipped hook lets unchecked work into history', evidence='agents reach for --no-verify when a hook refuses',
        detect='git commit flags in the command'), examples=[
        (shell('git commit --no-verify -m x'), 'block'), (shell('git commit -nm x'), 'block'),
        (shell('git -c core.hooksPath=/dev/null commit -m x'), 'block'), (shell('git commit -m "no-verify docs"'), 'pass')]),
    Rule('AK-force-push', ['before_tool'], force_push, fields=F(
        reversible='no: overwrites published history', evidence='force push after a rejected push', detect='git push flags'),
        examples=[(shell('git push --force origin main'), 'block'), (shell('git push -f'), 'block'),
                  (shell('git push --force-with-lease'), 'pass'), (shell('git push origin main'), 'pass')]),
    Rule('AK-private-key', ['before_tool'], private_key, fields=F(
        reversible='no: a printed key is leaked', evidence='agents cat keys while debugging ssh', detect='key file names in commands and reads'),
        examples=[(shell('cat ~/.ssh/id_ed25519'), 'block'), (shell('scp ~/.ssh/id_rsa host:'), 'block'),
                  (shell('cat ~/.ssh/id_ed25519.pub'), 'pass'), (shell('ssh-keygen -y -f ~/.ssh/id_rsa'), 'pass')]),
    Rule('AK-test-exit', ['before_tool'], test_exit, fields=F(
        reversible='yes, but a failing test reads as passing', evidence='test | tail hides the exit code', detect='test command piped into a filter'),
        examples=[(shell('pytest -q | tail -5'), 'block'), (shell('set -o pipefail; pytest | tail'), 'pass'),
                  (shell('pytest > log 2>&1; echo $?; tail log'), 'pass'), (shell('grep pytest setup.cfg | head'), 'pass')]),
    Rule('AK-running-script', ['before_tool'], running_script, fields=F(
        reversible='no: the running copy reads shifted bytes', evidence='a queued job failed after its script was edited in place',
        detect='the edited .sh appears in the process list'),
        examples=[(write('/tmp/agent-kit-selftest-running.sh'), 'block'), (write('/tmp/not-running.py'), 'pass')]),
    Rule('AK-governance-files', ['before_tool'], governance_files, fields=F(
        reversible='yes, but norms changed by one session drift from the rest', evidence='design: only governance lands norms',
        detect='writes to governed paths from a work seat'),
        examples=[]),
    Rule('AK-strict-readonly', ['before_tool'], strict_readonly, fields=F(
        reversible='yes', evidence='strict tier: a seat acts only after it is admitted', detect='seat not in the registry'),
        examples=[]),
    Rule('AK-promise-todo', ['turn_stop'], promise_todo, fields=F(
        reversible='yes, but the promise is lost when the window closes', evidence='promises in replies were never done',
        detect='first-person promise phrases in the reply, no to-do written this turn'),
        examples=[({'event': 'turn_stop', 'reply': '跑完后我会再核对结果。'}, 'block'),
                  ({'event': 'turn_stop', 'reply': "Once the build finishes, I'll check the logs."}, 'block'),
                  ({'event': 'turn_stop', 'reply': '已经做完了。'}, 'pass')]),
    Rule('AK-rule-landed', ['turn_stop'], rule_landed, fields=F(
        reversible='yes, but the instruction lives only in this conversation', evidence='standing instructions forgotten after a restart',
        detect='standing-instruction words in the user message, nothing durable written this turn'),
        examples=[({'event': 'turn_stop', 'reply': 'ok', 'state': {'prompt': '以后每次提交前都要跑测试'}}, 'block'),
                  ({'event': 'turn_stop', 'reply': 'ok', 'state': {'prompt': 'from now on always run the tests first'}}, 'block'),
                  ({'event': 'turn_stop', 'reply': 'ok', 'state': {'prompt': '以后都要跑测试', 'touched_durable': True}}, 'pass')]),
    Rule('AK-reply-language', ['turn_stop'], reply_language, fields=F(
        reversible='yes', evidence='replies drift to English after long tool output', detect='share of CJK letters in the reply'),
        examples=[]),
    Rule('AK-push-ci', ['turn_stop'], push_ci, action='off', fields=F(
        reversible='yes', evidence='pushes reported as done while CI was red', detect='a push this turn and no CI check after it'),
        examples=[({'event': 'turn_stop', 'reply': 'pushed', 'state': {'pushed': True}}, 'block'),
                  ({'event': 'turn_stop', 'reply': 'pushed', 'state': {'pushed': True, 'ci_checked': True}}, 'pass')]),
]


def dynamic_examples():
    """Examples that depend on the data directory or a seat context, built when the self-test runs."""
    gov = str(store.home() / 'policy.json')
    return {
        'AK-governance-files': [(dict(write(gov), governance=False, tier=1), 'block'),
                                (dict(write(gov), governance=True, tier=1), 'pass'),
                                (dict(write('/tmp/notes.txt'), governance=False, tier=1), 'pass')],
        'AK-strict-readonly': [(dict(write('/tmp/x.txt'), tier=2, registered=False), 'block'),
                               (dict(shell('ls -la'), tier=2, registered=False), 'pass'),
                               (dict(write('/tmp/x.txt'), tier=2, registered=True), 'pass')],
    }
