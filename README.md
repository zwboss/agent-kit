# agent-kit

[中文](README.zh-CN.md)

Make your coding agent **remember what you told it once, and not repeat a mistake twice** — in Claude Code,
Codex and Antigravity, from one install.

- **Norms** (what to always or never do) live in one file and are rendered into each harness's own
  instruction file. What code can check becomes a hook that blocks; only judgment stays as text.
- **Memory** is one fact per file, global or per project, checked on every write (format, size, no
  secrets, no rules hiding in memory, and *what would make this note wrong*), indexed and committed to git.
- **To-dos** say how to tell they are done (a read-only command, a date, or "waiting for the user") and are
  checked every day. A promise in a reply ("after the build I'll check…") cannot end the turn unrecorded.
- **Mistakes feed back.** Corrections, blocks, retractions, reverts and repeated work are recorded; a
  governance session finds the root cause, lands a rule with tests, and escalates a mistake that recurs
  (text → reminder → block).
- **One governance session over the rest** when you run several sessions or projects. It does governance
  only; work sessions propose rules. With one session you never see any of this.

Pure Python standard library (3.9+), macOS and Linux. All data stays on your machine in `~/.agent-kit`
(a git repository).

![architecture](docs/architecture.png)

## Install

```sh
git clone https://github.com/zwboss/agent-kit ~/.agent-kit-src
~/.agent-kit-src/bin/agent-kit init
```

`init` finds which of Claude Code, Codex and Antigravity you have and installs the plugin into each. It
asks at most three things:

1. **Take over existing norms and memory?** (only if you have some) — it snapshots them first; you can undo.
2. **When should the daily check run?** — installs one scheduled job (launchd, systemd user timer or cron), or none.
3. **What must the agent ask you before doing?** — defaults: irreversible deletion, publishing anything,
   money or trading accounts, production systems.

Then:

- **Codex** asks you once to trust the plugin's hooks ("Hooks need review" → trust, or `/hooks`).
- `agent-kit doctor` shows every rule and how it takes effect on each harness, and how much of each
  size budget is used.

You can also ask your agent to set it up: the bundled skill runs `agent-kit init --plan`, asks you the
questions with the harness's own question tool, and applies the answers.

Per harness, without `init`:

| Harness | Commands |
|---|---|
| Claude Code | `claude plugin marketplace add ~/.agent-kit-src && claude plugin install agent-kit@agent-kit` |
| Codex | `codex plugin marketplace add ~/.agent-kit-src && codex plugin add agent-kit@agent-kit`, then trust the hooks once |
| Antigravity | link the repository as a plugin: `ln -s ~/.agent-kit-src ~/.gemini/config/plugins/agent-kit` |

## How it works

| | Norms | Memory | To-dos |
|---|---|---|---|
| Where | `~/.agent-kit/norms.md`, the project's `AGENTS.md` | `~/.agent-kit/global/memory/`, `~/.agent-kit/projects/<project>/memory/` | `global/todo.md`, `projects/<project>/todo.md` |
| Read | every session, in full (size-capped) | the index; full notes on demand; a note that mentions a path you are about to touch is recalled | your seat's open items at session start |
| Written by | the governance session only | any session, checked on write | any session, in its own section |
| Kept true by | hooks for what code can see; corrections for the rest | daily: expired, contradicting, duplicate notes go to governance | daily: verify commands, due dates, stale items |

**Tiers unfold as you use it.** Tier 0: one session — everything runs in the background. Tier 1: a second
session or project appears — it is admitted automatically and reviewed later. Tier 2 (opt-in, `"strict":
true` in your policy): new sessions are read-only until admitted, and you can name seats that alone hold a
permission (for example the one session allowed to touch production).

**Rules** come from three places: built-in rules that hold for anyone (never skip commit hooks, never
force-push, never print private keys, never hide a test's exit code behind a pipe, never edit a running
shell script in place, promises become to-dos, standing instructions get written down), declarative rules
in your `policy.json`, and your own Python rule scripts in `~/.agent-kit/rules/`. Each rule records whether
a mistake can be undone, the evidence that it happens, and how it is detected, and carries examples that
must block or pass; the daily run self-tests all of them. Optional packs add ready-made rules:
`"packs": ["coding"]` (no staged secrets, no `curl | sh`, a push is done only when CI passes), `"research"`
(raw data is read-only, claims name their result files), `"ops"` (production commands only from the seat
holding the ops permission).

**The governance inbox.** Code files anything that needs judgment: new seats, proposed rules,
corrections, failed self-tests, suspected false blocks, work for another seat, daily memory review,
the weekly digest. An item closes only by naming what it left behind (a registered seat, a rule with
tests, a changed norm or note, a to-do, or a written reason). The governance session cannot loosen its
own constraints without your words (`agent-kit grant "<what you said>"`).

Details: [DESIGN.md](DESIGN.md) (Chinese), [governance](docs/governance.png), [the three loops](docs/loops.png).

## Harness support

All three harnesses were tested live (block, startup context, feedback after a bad write, the stop check).

| | Claude Code | Codex | Antigravity |
|---|---|---|---|
| Block a tool call | ✓ | ✓ | ✓ |
| Feedback after a write | ✓ | ✓ (also for files written from the shell) | at the next step (its PostToolUse cannot reach the model) |
| Stop check, at most once per rule per turn | ✓ | ✓ | ✓ (reply text read from its transcript) |
| Context after compaction | ✓ | ✓ | no compaction event |

## Commands

```
agent-kit doctor                 installation, rules per harness, budgets
agent-kit propose "<rule>"       a work session hands a rule to governance (--kind crossseat for work for another seat)
agent-kit inbox [show|close]     the governance inbox
agent-kit seat [list|admit|...]  seats and duties
agent-kit rules [list|test]      rules and their self-test
agent-kit todo [lint|check]      to-dos
agent-kit memory [lint|index]    memory
agent-kit daily                  what the scheduled job runs
agent-kit off / on               pause or resume for this project (the user's words are required when an agent runs it)
agent-kit uninstall              remove the plugin and the schedule; your data stays
```

## Development

```sh
python3 -m unittest discover -s tests
```

## License

MIT
