---
name: agent-kit
description: How to work under agent-kit — the norms, the two layers of memory (global and per seat), to-dos, proposing to governance, answering governance, and the governance seat's daily review. Use when agent-kit messages appear, when the user states a standing instruction or corrects you, when you are the governance seat, or when the user asks to install or configure agent-kit.
---

# Working under agent-kit

Everything lives in `~/.agent-kit/` and is shared by Claude Code, Codex and Antigravity. Reply in the
user's language. Precedence, highest first — on a conflict the higher one wins and governance fixes the
lower one:

1. **Norms** — `~/.agent-kit/norms.md` (rendered into each harness's own instruction file inside an agent-kit
   block) and the project's `AGENTS.md`. Always read in full. Only the governance seat changes them. A norm
   that code can enforce names its rule: `- Never force-push. (rules: no-force-push)`.
2. **Global memory** — `~/.agent-kit/global/memory/`, curated by the governance seat, true for every seat. An
   entry may carry a trigger and an action: that is a rule.
3. **Seat memory** — `~/.agent-kit/seats/<this seat>/memory/`, this seat's own facts.
4. **To-dos** — `~/.agent-kit/seats/<this seat>/todo.md`.

## Writing memory

One fact per file, the final state only (no "was changed to…", no to-do lists). Write only what the next
session needs, cannot find in code, git or the environment, and would get wrong or spend effort
rediscovering. Every entry says what would make it wrong.

```markdown
---
name: deploy-target                  # equals the file name
description: Where releases go and why
metadata:
  type: decision                     # user | fact | decision | reference | rule
source: the user, 2026-11-28         # or verify: <read-only command> | expires: YYYY-MM-DD | evidence: <path>
---
Releases go to the staging bucket first.
```

A seat writes only its own memory. Anything that should hold for every seat goes to governance:
`agent-kit propose "<what, the user's words, why>"`.

## Global entries that act (governance seat)

```markdown
---
name: no-force-push
description: Force push overwrites published history
metadata:
  type: rule
when:
  event: shell                       # shell | write | reply | prompt | all
  pattern: git\s+push\s+(-f|--force)\b   # or conditions: [{field, operator, pattern}], paths: [...]
action: block                        # remind (default) | block
fields:
  reversible: "no: overwrites history"
  evidence: two lost commits
  detect: git push flags
examples: {"block": ["git push -f"], "pass": ["git push --force-with-lease"]}
---
Do not force-push; use --force-with-lease, or ask the user.
```

Decide the strength with three questions: can the mistake be undone? will it recur? can code see it in
the action? Not undoable or recurring, and visible → `block`; visible but noisy → `remind`; needs judgment →
a norm line instead. The daily self-test runs every example. With `confirm_new_rules` on, a new rule runs
as a trial until the user agrees: ask with options, then `agent-kit memory confirm <name> --quote "<their words>"`.

## To-dos

```markdown
- [ ] Re-run the release job after the quota resets
  verify: gh run list --limit 1 --json conclusion -q '.[0].conclusion'
  open-if: failure
```

Every item says how to tell it is done: `verify:` (+ `open-if:`), `due:`, or `waiting: user`. Delete done
items. A promise in your reply ("after X I'll…") becomes a to-do in the same turn, or say "no to-do needed,
because …". Work for another seat: `agent-kit propose --kind crossseat "<what, for whom>"`.

## Talking with governance

Messages from governance appear at your next message. A question asks for an answer:
`agent-kit reply <id> "<answer>"`. When governance changes your memory or to-dos you are told; the file is
the reference from then on.

## The governance seat

It governs only — no project work. Its inbox is shown at each message (`agent-kit inbox`); blocking items
first; each closes by naming what it left behind (`--left memory:<file> | norm:<file> | seat:<id> | todo:<file>#<text> | reason --note …`).

- **daily-review** (once a day, or `/agent-kit:review`): norms, global memory, every seat's memory, and a
  look-back over yesterday's corrections and standing instructions. Promote facts several seats share
  (`agent-kit memory promote <file>`); ask a seat when unsure (`agent-kit ask <seat> "…"`).
- **proposal / error / escalate**: find the root cause and land it at the right layer; a mistake that
  recurs moves up a layer (text → remind → block).
- **admit / admit-review**: set a seat's duty (`agent-kit seat admit <seat> --duty "…"`).
- **confirm**: a new rule waits for the user. **digest**: relay the weekly digest to the user.
- Loosening the governance seat's own constraints needs the user's words first: `agent-kit grant "<…>"`.

## Commands for the user

`/agent-kit:memory` (show and manage memory), `/agent-kit:learn` (look back over this conversation and
keep what matters, after the user picks), `/agent-kit:todo`, `/agent-kit:review` (governance). In Codex and
Antigravity, follow the same steps when the user asks for them.

## Setting agent-kit up for a user

1. `agent-kit init --plan` prints what was found and the questions (JSON).
2. Ask them with your question tool, recommended option first: take over existing norms and memory
   (snapshot first)? daily check time? what must be asked first?
3. `agent-kit init --yes [--consolidate|--no-consolidate] --daily 09:00 --must-ask "a;b;c"`
4. Tell the user what was installed; Codex needs one trust of the hooks (`/hooks`).
5. `agent-kit doctor` shows how each rule takes effect, what enforces each norm, and the size budgets.

`agent-kit off --quote "<user's words>"` pauses agent-kit for the project; only on the user's request.
