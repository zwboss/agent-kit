"""Select configured models for implementation and review tasks."""
import os

from agentkit import config, shell
from agentkit.adapters import tool


VALUE_OPTIONS = {
    '--cwd', '--prompt-file', '--task', '--fork', '--role', '--engine', '--model', '--effort', '--browser',
    '--label', '--verify-cmd', '--verify-timeout', '--add-dir', '--cursor',
}
FLAG_OPTIONS = {'--new', '--readonly', '--confirm', '--allow-concurrent', '--deep-research', '--watch', '--help'}


def options(argv):
    """Follow argparse's long-option abbreviations and last-value-wins behavior."""
    available = VALUE_OPTIONS | FLAG_OPTIONS
    parsed = {}
    i = 0
    while i < len(argv):
        arg = argv[i]
        i += 1
        if arg == '--':
            break
        if arg == '-h':
            parsed['--help'] = True
            continue
        name, separator, value = arg.partition('=')
        matches = [name] if name in available else [candidate for candidate in available if candidate.startswith(name)]
        if not name.startswith('--') or len(matches) != 1:
            continue
        name = matches[0]
        if name in FLAG_OPTIONS:
            parsed[name] = True
            continue
        if not separator:
            value = argv[i] if i < len(argv) else ''
            i += 1
        if name in ('--verify-cmd', '--add-dir'):
            parsed.setdefault(name, []).append(value)
        else:
            parsed[name] = value
    return parsed


def enabled(name, part, environment):
    return shell.command_assignments(part).get(name, environment.get(name)) == '1'


def codex_starts(e):
    tl = e.get('tool') or {}
    if tl.get('kind') != 'shell':
        return
    for part, _ in shell.walk(tl.get('command', ''), tl.get('workdir') or e.get('cwd', '')):
        args = part.argv
        if part.name != 'codex-task' or not args[1:] or args[1] != 'start':
            continue
        parsed = options(args[2:])
        if parsed.get('--help'):
            continue
        engine = parsed.get('--engine', '').lower()
        model = parsed.get('--model', '')
        if engine in ('gemini', 'claude', 'gemini-app') or model.lower().startswith(('gemini-', 'claude-')):
            continue
        yield part, parsed


def check(e, ctx):
    environment = {} if ctx.get('self_test') else os.environ
    settings = config.policy().get('codex_collab') or {}
    work_model = settings.get('work_model', 'gpt-6.2-astra')
    review_model = settings.get('review_model', 'gpt-6.2-sol')
    for part, parsed in codex_starts(e):
        if enabled('CODEX_ALLOW_MODEL_OVERRIDE', part, environment):
            continue
        model = parsed.get('--model', '')
        role = parsed.get('--role', '').lower()
        if role == 'review':
            if model != review_model and not enabled('CODEX_ALLOW_ASTRA_REVIEW', part, environment):
                return f'Review tasks require --model {review_model}, or CODEX_ALLOW_MODEL_OVERRIDE=1.'
        elif parsed.get('--readonly'):
            if model and model != work_model and not enabled('CODEX_ALLOW_SOL', part, environment):
                return f'Read-only tasks require --model {work_model} (or omitting --model), or CODEX_ALLOW_MODEL_OVERRIDE=1.'
        elif model != work_model and not enabled('CODEX_ALLOW_SOL', part, environment):
            return f'Implementation tasks require --model {work_model}, or CODEX_ALLOW_MODEL_OVERRIDE=1.'
    return None


def verify_reminder(e, ctx):
    if e.get('harness') == 'antigravity':
        for _, parsed in codex_starts(e):
            checks = parsed.get('--verify-cmd', [])
            if (parsed.get('--role', '').lower() != 'review' and not parsed.get('--readonly')
                    and (not checks or not all(cmd.strip() for cmd in checks))):
                return 'Include --verify-cmd so the implementation task runs its acceptance check.'
    return None


def command(text):
    return {'event': 'before_tool', 'harness': 'antigravity', 'cwd': '/workspace',
            'tool': tool('run_command', 'shell', command=text)}


settings = config.policy().get('codex_collab') or {}
work_model = settings.get('work_model', 'gpt-6.2-astra')
review_model = settings.get('review_model', 'gpt-6.2-sol')
RULES = [dict(
    id='PK-codex-model-routing', on=['before_tool'], check=check, action='block',
    fields={'reversible': 'yes, by starting another task with the configured model',
            'evidence': 'implementation and review tasks use different configured models',
            'detect': 'codex-task start options and explicit model overrides'},
    examples=[
        (command('codex-task start --prompt-file implement'), 'block'),
        (command('codex-task start --role review --prompt-file review'), 'block'),
        (command("codex-task start --prompt-file 'CODEX_ALLOW_MODEL_OVERRIDE=1'"), 'block'),
        (command('CODEX_ALLOW_MODEL_OVERRIDE=1 codex-task start; codex-task start'), 'block'),
        (command(f'codex-task start --model {work_model} --prompt-file implement'), 'pass'),
        (command(f'codex-task start --role review --model {review_model} --prompt-file review'), 'pass'),
        (command('codex-task start --readonly --prompt-file inspect'), 'pass'),
        (command(f'codex-task start --readonly --model {work_model} --prompt-file inspect'), 'pass'),
        (command('codex-task start --readonly --model wrong-model --prompt-file inspect'), 'block'),
        (command('CODEX_ALLOW_MODEL_OVERRIDE=1 codex-task start --readonly --model wrong-model --prompt-file inspect'), 'pass'),
        (command('codex-task start --engine gemini --prompt-file inspect'), 'pass'),
        (command('codex-task start --model claude-example --prompt-file inspect'), 'pass'),
        (command('CODEX_ALLOW_MODEL_OVERRIDE=1 codex-task start --prompt-file implement'), 'pass'),
        (command('CODEX_ALLOW_MODEL_OVERRIDE=1 sh -c "codex-task start"'), 'pass'),
        (command('CODEX_ALLOW_SOL=1 codex-task start --prompt-file implement'), 'pass'),
        (command('CODEX_ALLOW_ASTRA_REVIEW=1 codex-task start --role review --prompt-file review'), 'pass'),
        (command('codex-task start --help'), 'pass'),
    ],
), dict(
    id='PK-codex-work-verify-remind', on=['before_tool'], check=verify_reminder, action='remind',
    fields={'reversible': 'yes, a verification command can be run later',
            'evidence': 'an implementation task has no verification command',
            'detect': 'Antigravity codex-task start options, engine and task role'},
    examples=[
        (command('codex-task start --task implement'), 'block'),
        (command('codex-task start --verify-cmd="" --verify-cmd "pytest -q"'), 'block'),
        (command('codex-task start --verify-cmd "pytest -q"'), 'pass'),
        (command('codex-task start --role review'), 'pass'),
        (command('codex-task start --readonly'), 'pass'),
    ],
)]
