# agent-kit

[中文](README.zh-CN.md)

Make your coding agent **remember what you told it once, and not repeat a mistake twice** — in Claude Code,
Codex and Antigravity, from one install.

- **Norms** (what to always or never do) live in one file and are rendered into each harness's own
  instruction file. What code can check becomes a hook that blocks; only judgment stays as text.
- **Memory** has two layers: each session (seat) keeps its own, and a governance session curates global
  memory that holds everywhere — including the rules. One fact per file, checked on every write (format,
  size, no secrets, and *what would make this note wrong*), indexed and committed to git.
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

Three layers, highest first; on a conflict the higher one wins and governance fixes the lower one.

| | Norms | Global memory | Seat memory |
|---|---|---|---|
| Where | `~/.agent-kit/norms.md` (rendered into CLAUDE.md, AGENTS.md, GEMINI.md), the project's `AGENTS.md` | `~/.agent-kit/global/memory/` | `~/.agent-kit/seats/<seat>/memory/` |
| Written by | the governance session | the governance session | that seat |
| Holds for | every seat | every seat | that seat |
| Shows up | every session, in full | entries without a trigger in the startup index; entries with a trigger when it fires — as a reminder or a block | in that seat's startup index |
| Kept true by | daily review: what enforces each norm, text-only norms | daily review: expired, failed verify, rules that never fire, rules waiting for your OK | daily review: expired, rule-like lines, facts several seats share (promoted to global) |

**Rules are global memory with a trigger.** One Markdown file each, Hookify-style: `when` (an event plus a
regex, conditions or paths), `action` (`remind` or `block`), the three registry fields, examples that must
block or pass, and the message as the body. A norm names the rules that enforce it — `(rules: no-force-push)`
— so `agent-kit norms list` shows each norm's real strength. Built-in rules hold for anyone (never skip
commit hooks, never force-push, never print private keys, never hide a test's exit code behind a pipe,
never edit a running shell script in place, promises become to-dos, standing instructions get written
down); complex checks are Python scripts in `~/.agent-kit/rules/`; the daily run self-tests every example.
With `"confirm_new_rules": true` a new rule runs as a trial until you agree. Optional packs add ready-made
rules: `"packs": ["coding"]` (no staged secrets, no `curl | sh`, a push is done only when CI passes),
`"research"` (raw data is read-only, claims name their result files), `"ops"` (production commands only
from the seat holding the ops permission).

**To-dos** are per seat (`~/.agent-kit/seats/<seat>/todo.md`); each says how to tell it is done and is
checked daily.

**Tiers unfold as you use it.** Tier 0: one session — everything runs in the background. Tier 1: a second
session or project appears — it is admitted automatically and reviewed later. Tier 2 (opt-in, `"strict":
true` in your policy): new sessions are read-only until admitted, and you can name seats that alone hold a
permission (for example the one session allowed to touch production).

**The governance inbox.** Code files anything that needs judgment: new seats, proposed rules,
corrections, failed self-tests, suspected false blocks, work for another seat, rules waiting for your OK,
seats' answers, the daily review (norms, global memory, every seat's memory, and a look-back over
yesterday's corrections), the weekly digest. An item closes only by naming what it left behind. Only the
governance session reviews, and it works with the seats: a seat whose memory or to-dos it changes is told
at its next message, it can ask a seat (`agent-kit ask <seat> "…"`; the seat answers with `agent-kit reply`),
and a seat hears how its proposals were landed. The governance session cannot loosen its own constraints
without your words (`agent-kit grant "<what you said>"`).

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

In Claude Code: `/agent-kit:memory` (show and manage memory), `/agent-kit:learn` (look back over the
conversation and keep what matters, after you pick), `/agent-kit:todo`, `/agent-kit:review` (governance).
In Codex and Antigravity ask for the same; the bundled skill has the steps.

```
agent-kit doctor                      installation, rules per harness, what enforces each norm, budgets
agent-kit memory list [--all|--json]  memory with status: expiry, last use, pending rules
agent-kit memory promote <file>       move a seat's entry into global memory (governance)
agent-kit memory confirm <name>       let a trial rule take effect, with the user's words (--quote)
agent-kit norms list                  each norm and its real strength
agent-kit propose "<what and why>"    a seat hands something to governance (--kind crossseat: work for another seat)
agent-kit ask|tell <seat> "<text>"    governance asks or tells a seat; the seat answers with agent-kit reply <id>
agent-kit inbox [show|close]          the governance inbox
agent-kit todo [list|check]           to-dos
agent-kit rules [list|test]           rules with hits, and their self-test
agent-kit daily                       what the scheduled job runs
agent-kit off / on                    pause or resume for this project (the user's words are required when an agent runs it)
agent-kit uninstall                   remove the plugin and the schedule; your data stays
```

## Development

```sh
python3 -m unittest discover -s tests
```

## License

MIT
