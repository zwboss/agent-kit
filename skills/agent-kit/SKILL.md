---
name: agent-kit
description: How to work under agent-kit — writing memory and to-dos, proposing rules, running the governance inbox, and setting agent-kit up for a new user. Use when agent-kit messages appear, when the user states a standing instruction or corrects you, when you are the governance session, or when the user asks to install or configure agent-kit.
---

# Working under agent-kit

agent-kit keeps three things for the user, shared by Claude Code, Codex and Antigravity, under
`~/.agent-kit/`: **norms** (what to always or never do), **memory** (facts from working together) and
**to-dos** (unfinished work with a way to tell it is done). Hooks enforce what code can check. Reply in the
user's language.

## Norms — only the governance session changes them

- Global norms: `~/.agent-kit/norms.md` (rendered into each harness's own instruction file inside an
  agent-kit block; never edit the block). Project norms: the project's `AGENTS.md`. The upper level wins;
  a project may add or tighten, never relax.
- A work session that hears a standing instruction ("from now on…", "never again…") submits it:
  `agent-kit propose "<the rule, the user's words, why>"`. The governance session lands it. Work for
  another seat goes the same way: `agent-kit propose --kind crossseat "<what, for whom>"`.
- Keep norms short: no dates, commit hashes or history ("used to…"); background goes to memory.

## Memory — one fact per file

Write to `~/.agent-kit/global/memory/` (true across projects: who the user is, their machines) or the
project store shown at session start. Format:

```markdown
---
name: deploy-target                  # equals the file name
description: Where releases go and why   # short, shown in the index
metadata:
  type: decision                     # user | decision | project | reference
source: the user, 2026-11-28         # what would make this wrong — at least one of:
                                     #   verify: <read-only command>  expires: YYYY-MM-DD
                                     #   source: <who decided, when>  evidence: <path>
---
The final conclusion only. No "was changed to…", no to-do lists, no rules.
```

Write only what the next session needs, cannot find in code, git or the environment, and would get
wrong or spend effort rediscovering. State that a command can show is not memory. The index
(`MEMORY.md`) is generated; never edit it.

## To-dos

`~/.agent-kit/global/todo.md` and the project's `todo.md`, under `## <your seat>`:

```markdown
## my-seat
- [ ] Re-run the release job after the quota resets
  verify: gh run list --limit 1 --json conclusion -q '.[0].conclusion'
  open-if: failure
```

Every item says how to tell it is done: `verify:` (+ `open-if:` = the output while still open), `due:`, or
`waiting: user`. Delete an item when done. A promise in your reply ("after X I will…") must become a
to-do in the same turn, or say "no to-do needed, because …".

## Being corrected

When the user corrects you, the mistake is recorded automatically. Fix the work; if the correction is a
rule for the future, `agent-kit propose` it (work seat) or land it (governance seat).

## The governance session

The first session after install governs; it does governance only, no project work. Each message shows
the open inbox. Work through it (`agent-kit inbox`, `agent-kit inbox show <id>`), blocking items first,
and close each by naming what it left behind:

| kind | do | close with `--left` |
|---|---|---|
| admit / admit-review | set the seat's duty: `agent-kit seat admit <seat> --duty "…"` | `seat:<seat id>` |
| proposal / error | find the root cause; decide the layer by three questions: can the mistake be undone? will it recur? can code see it? Not undoable or recurring + visible → a rule with examples; judgment → a norm line; a missing fact → memory | `rule:<id>`, `norm:<path>`, `memory:<path>` or `reason` + `--note` |
| escalate | the same mistake again: move it up a layer (text → reminder → block) | `rule:<id>` |
| selfcheck | a rule stopped working: fix, retire, or hand to the owning seat | `rule:`, `fix:<path>`, `retire`, `todo:<file>#<text>` |
| memory-daily | go through all memory: contradictions, duplicates, stale notes, project notes that are general | `done` + `--note` |
| digest | tell the user the weekly digest; ask about to-dos waiting for the user with options | `relayed` + `--note` |
| crossseat | a seat asked another to do something: put it in the leading seat's to-do section | `todo:<file>#<text>` |

Rules live in `~/.agent-kit/policy.json` (`rules`: `id`, `on`: shell/write/reply/prompt, `match`,
`unless`, `paths`, `action`: block/remind/trial, `message`, `fields`: reversible/evidence/detect,
`examples`: block/pass) or as Python in `~/.agent-kit/rules/*.py`. Every rule needs the three fields
and a "should block" example; the daily self-test runs the examples. Changing what constrains the
governance session itself (strict, permissions, governance seat, built-in rule switches) needs the
user's words first: `agent-kit grant "<what the user said>"`.

## Setting agent-kit up for a user

1. `agent-kit init --plan` prints what was found and the questions (JSON).
2. Ask the user those questions with your harness's question tool, recommended option first:
   take over existing norms and memory (snapshot first)? daily check time? what must be asked first?
3. `agent-kit init --yes [--consolidate|--no-consolidate] --daily 09:00 --must-ask "a;b;c"`
4. Tell the user what was installed; for Codex they trust the hooks once (`/hooks`).
5. `agent-kit doctor` shows how every rule takes effect on each harness and the size budgets.

`agent-kit off --quote "<user's words>"` pauses agent-kit for the project; only on the user's request.
