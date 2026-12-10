---
name: agent-kit
description: How to work under agent-kit with norms, global and domain memory, window memory, to-dos, proposals, and daily review. Use when agent-kit messages appear, when the user states a standing instruction, corrects you or confirms an approach, when you are the governance window, or when the user asks to install or configure agent-kit.
---

# Working under agent-kit

Everything lives in `~/.agent-kit/` and is shared by Claude Code, Codex and Antigravity. Reply in the
user's language. Precedence, highest first; on a conflict the higher one wins and governance fixes the
lower one:

1. **Norms**: `~/.agent-kit/norms.md` (rendered into each harness's own instruction file inside an
   agent-kit block, with the index of global memory below it) and the project's `AGENTS.md` / `CLAUDE.md`.
   Read in full. A norm carries no rule ids; a rule names the norm it enforces, and `agent-kit norms list`
   shows what each norm really has behind it (block, remind, trial, external, text).
2. **Domain norms**: `~/.agent-kit/domains/<id>/norms.md` applies to the lead and the domain's work seats.
3. **Global memory**: `~/.agent-kit/global/memory/`, curated by the governance window, true for every
   window. An entry with a trigger and an action is a rule.
4. **Domain memory**: `~/.agent-kit/domains/<id>/memory/` holds shared facts and declarative rules for the domain.
5. **This window's memory**: `~/.agent-kit/seats/<this window>/memory/`, its own facts.
6. **To-dos**: `~/.agent-kit/seats/<this window>/todo.md`.

Everything starts from one norm: what the user asks once, and every mistake made once, becomes something
they never have to mention again; what a program can check is left to the program, only what needs
judgment is written down.

## Writing memory

One fact per file, the final state only (no "was changed to…", no to-do lists). Write what the next
session needs, cannot find in code, git or the environment, and would get wrong or spend effort
rediscovering. Corrections are worth keeping, and so is an approach the user confirmed. Every entry says
where it came from and what would make it wrong; a decision says why, and how to apply it. Long material
goes in a folder named like the entry (`deploy-target/...`); the entry keeps a summary. When a close entry
exists, update it instead of adding one. Memory is a snapshot: check a path or command against the current
code before relying on it.

```markdown
---
name: deploy-target
description: Where releases go and why
metadata:
  type: decision
source: the user in the release window, 2026-11-28
---
Releases go to the staging bucket first, because production has no rollback.
Apply it to every release, including hotfixes.
```

`name` equals the file name; `type` is one of user, fact, decision, reference, rule; instead of `source`
an entry may say `verify: <command>`, `expires: YYYY-MM-DD` or `evidence: <path>`. Frontmatter takes
`# comments` after a value, but examples stay clearer without them.

A work window writes its own memory and proposes changes to shared facts or rules with
`agent-kit propose "<what, the user's words, why>"`. Domain proposals go to the lead by default.
Use `--target global` for governance. Leads can escalate an inbox item with
`agent-kit inbox escalate <id> --note "<reason>"`.

## Declarative rules

```markdown
---
name: no-force-push
description: Force push overwrites published history
metadata:
  type: rule
norm: Never force-push
when:
  event: shell
  pattern: git\s+push\s+(-f|--force)\b
action: block
fields:
  reversible: "no: overwrites history"
  evidence: two lost commits
  detect: git push flags
examples: {"block": ["git push -f"], "pass": ["git push --force-with-lease"]}
---
Do not force-push; use --force-with-lease, or ask the user.
```

Governance writes global rules. A domain lead can use this format in its domain's shared memory to add
constraints for that domain. Built-in and global rules still apply. When `confirm_new_rules` is enabled,
confirm from the lead's session with `agent-kit memory confirm <rule> --quote "<the user's exact words>"`.
Governance can select a domain with `--domain <domain-or-lead>` or disable a rule with `action: off`.

`when.event` is shell, write, reply, prompt or all; besides `pattern` a rule may use `unless`, `paths`
(globs; for shell commands the paths a command names count) or `conditions: [{field, operator, pattern}]`.
A `write` rule matches the paths and the new text. A `prompt` rule never refuses the user's message: it
reminds. `norm` is a phrase of the norm the rule enforces.

Decide the strength with three questions: can the mistake be undone? will it recur? can code see it in
the action? Not undoable or recurring, and visible → `block`; visible but noisy → `remind`; needs judgment →
a norm line instead. The daily self-test runs every example; to see what the rules say to a command or a
write from some window, `agent-kit rules try --seat <window> [--cwd dir] "<command>"` (or `--from file`,
`--write path`) judges it as the hook would and records nothing. With policy `confirm_new_rules`, a new or
changed rule runs as a trial until the user confirms that version: ask with options, then
`agent-kit memory confirm <name> --quote "<their words>"`.

## To-dos

```markdown
- [ ] Re-run the release job after the quota resets
  verify: gh run list --limit 1 --json conclusion -q '.[0].conclusion'
  open-if: failure
  after: release quota resets
```

Every item says how to tell it is done: `verify:` (+ `open-if:`), `due:`, or `waiting: user`. Base `due:`
on measured time and use today's date if the work can finish today. For a `due:` later than the day after
tomorrow, name the actual dependency in `after:` or use `waiting: user` for a user decision. If the work
is queued in a window, name the task ahead of it in `after:`. Delete done items.
For work you promise in your reply, start this turn when possible. If you are waiting for a result,
set up a background wait that notifies this session. When you have to defer the work, add a to-do
and name what it is waiting for. If you have a reason to skip the to-do, say "no to-do needed,
because …". Run commands you can execute in this session before you reply. Leave commands that
require the user to interact or authorize the action for the user. The daily run executes a `verify:` command only after the user approved it
(`agent-kit todo approve "<command>" --quote "<their words>"`; for all of them, show the list `agent-kit todo pending`
prints and approve exactly it: `--pending <list id>`. One quote approves once; `agent-kit todo revoke "<command>"`
takes an approval back).
Work for another window: `agent-kit propose --kind crossseat "<what, for whom>"`.

## What governance does in the background

Nothing from governance is typed into your window or interrupts the user. Before each user message,
agent-kit compares the shared files with what this session was last shown and puts one line per change in
your context: norms (in full), global memory, this window's memory and to-dos, its duty; whoever changed
them and however. What this session wrote itself is never reported back. Take the lines in, and mention
them only when they affect the work at hand; the files are the reference. The user sees all of it with `agent-kit activity`,
`agent-kit watch` (a terminal of its own), `/agent-kit-pane` in Claude Code (a pane beside the chat), or one
line at the end of a turn when config `show_background` is on.

What each window did is in the journal, written by the hooks at the end of every turn (nothing to write
yourself): `agent-kit journal` (today; `yesterday`, a date, `--detail`, `--since <time>`). A work window
reads its own; governance and a window tagged `journal` read every window's.
The domain lead can read the journal entries and transcripts produced in that domain by its current work seats.

## The memory-review window (tag `journal`)

It takes what is daily and takes a lot of reading, so that governance's context stays small. Once a day
the daily run hands it the `daily-review` item and yesterday's page (`agent-kit inbox show <id>`):

1. Brief the user in a few lines: what each window got done, their decisions, what needs attention
   (governance's backlog included).
2. Do the review. Memory is yours to fix on the spot: every window's entries and the facts in global memory
   (format, expired, duplicates, what disagrees with what the journal shows was done; promote a fact several
   windows share with `agent-kit memory promote <file>`; write down the facts and decisions of the look-back
   that should last). When unsure whether a window's fact holds, read what it said (`agent-kit transcript
   <window>`), then ask the user.
3. What needs a change to the norms, a rule (a global entry with a trigger is one), the registry or the
   policy is governance's: one short proposal each (`agent-kit propose "<what, why, where it came from>"`),
   never the journal text itself. Proposals windows make for memory (`--kind memory`) are yours.
4. Close the item saying what changed (`agent-kit inbox close <id> --left done --note …`); the weekly
   digest is yours to relay the same way.

No project work, no rules, no registering windows, no telling other windows. Each day's work rests on the
files, not on yesterday's conversation: the conversation can be cleared every day.

A new window without a duty (once there is a governance window): after the user's first request, draft one
line of duty, ask the user once with options, then `agent-kit seat propose-duty "<duty>" --quote "<their words>"`.

## Tiers

- **0** (the default, recommended when starting out): each window looks after itself. End-of-turn checks remind
  instead of sending you back.
- **1**: the user named a governance window (`agent-kit seat governance --quote "<their words>"` in that
  window). It lands norms and rules and registers windows; other windows propose. The daily review is the
  memory-review window's when one is registered (tag `journal`), else governance's. A governance
  window known by its project directory is that one session: another window in the project is a work window.
- **2**: policy `strict`: windows not yet admitted are read-only (asking, messaging and searching still work).

The user's own words unlock a few things (pausing, approving, confirming, naming governance): quote them
from this session (messages or answers to the question tool of the last half hour), at least six characters,
saying that action and not its opposite. This guards against slips; it is not authentication.

## The governance window

It governs only: no project work. Its inbox is shown at each message (`agent-kit inbox`); blocking items
first; each closes by naming what it left behind (`--left memory:<file> | norm:<file> | seat:<id> | todo:<file>#<text> | reason --note …`).

- **daily-review** (once a day, or `/agent-kit:review`; with a window tagged `journal` it is that window's
  and never shown here, and governance reads no journal: it decides the short proposals that window sends):
  norms, global memory, every window's memory, inbox items older than a week, and a look-back over every
  window's turns since the last review, from the journal (`agent-kit journal --since <time>`): turn what
  should outlive the conversation into memory, norms or rules. Promote
  facts several windows share (`agent-kit memory promote <file>`); when unsure whether a window's fact still
  holds, read what it said (`agent-kit transcript <window>`), and ask the user if that does not settle it.
- **error / escalate**: give each mistake its kind (`agent-kit error classify <id> <rule-or-key>`), find the
  root cause and land it at the right layer; a mistake that recurs moves up a layer (text → remind → block).
- **proposal**: land it, or close it with the reason.
- **admit / admit-review**: register a window's duty and scope (`agent-kit seat admit <window> --duty "…" [--scope <dirs>]`);
  `agent-kit seat new <name> --duty "…"` prints a launch command. Add `--session <id>` to bind it to a
  conversation that already exists, such as a new Antigravity sidebar conversation. In CLI + tmux
  (`$TMUX` is set), `agent-kit seat new ... --session <id>` automatically opens a matching named tmux
  window running `agy --conversation <id>` (add `--task "<initial task>"` to start executing immediately,
  or `--no-tmux` to skip opening a window).
- **cross-seat dispatch (bidirectional, state-aware)**:
  - Downstream: `agent-kit tell <seat> "<msg>"` queues a passive notice for the seat's next turn without
    interrupting it. For active task dispatch with state-aware wakeup in CLI + tmux, use
    `agent-kit dispatch <seat> "<task>" [--reply-to <I-xxxx>]` (or `agent-kit tell <seat> "<task>" --now`):
    if the seat is idle (`RUN_STATE_IDLE`), a short trigger wakes its tmux window so the hook injects the full
    task; if busy (`RUN_STATE_RUNNING`), it queues cleanly without interrupting and wakes once the turn finishes.
  - Upstream: `agent-kit propose "<text>"` passively writes to the upstream inbox by default. Pass `--wakeup`
    (and optionally `--reply-to <N-xxxx>` to link to a dispatched task) for state-aware upstream wakeup
    reusing the same idle/busy queue logic (`blocking` inbox items also support upstream wakeup in tmux).
  - Anti-ping-pong guardrails: (a) single-shot per `I-xxxx`/`N-xxxx` (and `inbox close` receipts never
    reverse-wake downstream); (b) chain hop limit (`dispatch_max_hops`, default `3`) degrades to passive with
    an activity warning; (c) same-pair cooldown (`dispatch_cooldown_seconds`, default `30s`) coalesces rapid
    wakeups into a single delayed drain.
- **CLI + tmux org chart**: run `agent-kit org` (interactive clickable TUI; `--popup` for tmux popup,
  `--sidebar` for a side pane, `--install-tmux` to add `prefix + g` and live status badges on tmux windows).
- **unapproved**: ask the user to approve the listed verify commands. **confirm**: a new rule waits for the
  user. **digest**: relay the weekly digest.
- Loosening the governance window's own constraints needs the user's words first: `agent-kit grant "<…>"`.

## Commands for the user

`/agent-kit:memory` (show and manage memory), `/agent-kit:learn` (look back over this conversation and
keep what matters, after the user picks), `/agent-kit:todo`, `/agent-kit:review` (governance),
`/agent-kit:setup` (guide the user through the checklist from `agent-kit setup`), and
`/agent-kit-pane` (background pane). In Codex and Antigravity, follow the same steps when the user asks.

## Setting agent-kit up for a user

Use the current client for setup and for new windows unless the user asks for another client.

1. `agent-kit init --plan` (with `--profile DIR` when the user keeps one) prints what it will do and the
   questions (JSON): at most two, none when the profile answers them. It installs only the harness you run in.
2. Show the user the plan in plain words (what is taken over, which hooks are replaced, how to-dos are split)
   and ask the questions with your question tool, recommended option first: let agent-kit look after norms and
   memory (snapshot first; switches off Claude Code's own auto memory, restored on uninstall)? daily check time?
3. `agent-kit init --yes [--profile DIR] [--manage|--no-manage] [--daily 09:00]`. If an acceptance command
   fails, the install undoes itself: report what failed.
4. Tell the user what was installed; open Claude Code windows use it from their next action; Codex needs one
   trust of the hooks (`/hooks`). Verify commands of imported to-dos wait for one approval by the user.
5. When the user opens a new window with no concrete task (only a greeting), proactively start step 1
   right away; otherwise wait until the current task finishes or the user asks about setup. Run
   `agent-kit setup --json` to check installation, hook heartbeats and the current number of levels.
   Ask one question at a time and **always use the harness's interactive question tool** (`ask_question` /
   `AskUserQuestion` / `request_user_input`) with the recommended option first and a skip option—never
   ask decision steps in plain text. Offer 1 level (single-window use, recommended to start), 2 levels
   (governance and work windows), or 3 levels (governance, domain leads, and work windows).
   For 2 or 3 levels, ask which window should govern and what to call it.
   Suggest “CEO” or “Control” (“总控窗口” in Chinese). The user can choose any name or keep the existing
   one. Have them confirm the role in that window, for example “Make this the governance window” or
   “把这个窗口设为总控窗口”, and run
   `agent-kit seat governance --name "<chosen name>" --quote "<their exact words>"`. Omit `--name` to
   keep the existing name. Once governance is active, run `agent-kit setup --json` again. If `journal` is empty,
   offer these options in order:

   1. **Set up a memory-review window (recommended).** It reads daily logs, gives the user a short brief,
      updates stale or conflicting memory, and sends short norm and rule proposals to governance. Its
      files carry the work forward.
   2. **Skip for now.** The governance window does the daily review.

   If the user wants a review window, ask for its display name. Suggest “CEO Assistant” or “Memory Review”
   (“CEO 助理” or “记忆巡检窗口” in Chinese). Any custom name works, including “整理助手”. Register
   the window from governance. Omit `--name` if they keep the existing name.

   - **Antigravity.** Open a dedicated sidebar conversation in the current workspace. If
     `ConversationService/CreateConversation` is available and the user agrees, create the conversation
     with the chosen title, pin it, and use the returned `conversationId`. Run
     `agent-kit seat new ceo-assistant --name "CEO 助理" --duty "每日看日志整理记忆并提优化建议" --tags journal --session <conversation-id>`.
     In CLI + tmux (`$TMUX` is set), this automatically opens a matching named tmux window and launches
     `agy --conversation <conversation-id>` (pass `--task "<initial task>"` to start executing right away,
     or `--no-tmux` to skip window creation).
     For an already registered named seat, use `agent-kit seat admit name:<slug> --session <conversation-id>`.
   - **Claude Code or Codex.** For an existing window, run
     `agent-kit seat admit <window> --name "<chosen name>" --duty "Daily memory review" --tags journal`.
     For a new window, run
     `agent-kit seat new memory-review --name "<chosen name>" --duty "Daily memory review" --tags journal`
     (add `--harness codex` for Codex, or `--tmux` to open a tmux window directly) and give the user the
     printed launch command.

   A display name applies to any registered window. Change it with
   `agent-kit seat admit <window-id> --name "<new display name>"`. Keep using the window ID in commands.

   For 3 levels, appoint a lead from governance and suggest names tailored to the current project's
   business lines or modules (for example, “Frontend Lead” / “前端主管”, “Backend Lead” / “后端主管”,
   “Data Lead” / “数据主管”). In Antigravity, open a dedicated sidebar conversation as above and run
   `agent-kit seat new backend-lead --lead --name "后端主管" --session <conversation-id>` (inside tmux
   this also opens the matching named tmux window running `agy --conversation <conversation-id>`).
   In Claude Code or Codex, run `agent-kit seat new backend-lead --lead --name "后端主管"` and use the
   printed launch command. Add `--harness codex` for Codex. Appoint an existing window with
   `agent-kit seat admit <window> --lead --name "数据主管"`. Offer `--scope <directories>` as an optional
   write limit. Register a work window below the lead with `seat new <work> --parent <lead>`. Add
   `--session <conversation-id>` for a sidebar conversation.
   Governance can move a registered window with `seat move <work> --parent <lead|governance>`.
   Use `seat list --tree` (or `agent-kit org` in CLI + tmux) to check the hierarchy. One global `journal`
   window serves all domains.

   If they want to stop the guide at any point, run `agent-kit setup --skip`.
6. Check the selected setup with `agent-kit doctor`, then run `agent-kit setup --done`. The user can view
   progress anytime with `agent-kit setup` or mark the guide pending again with `agent-kit setup --reset`.

## Switching levels anytime (1 ↔ 2 ↔ 3)

For a request such as “帮我升级成三级”, “降回二级”, or “退回单窗口”, read
`agent-kit setup --level <1|2|3> --json` with the requested number and follow the plan from the
appropriate window.

- **1 → 2.** In the chosen governance window, run `agent-kit seat governance --quote "..."` with
  the user's exact words. Recommend one global `journal` window for memory review.
- **2 → 3.** From governance, run `agent-kit seat new <lead> --lead --adopt <work1,work2>`.
  Use `seat admit` to appoint an existing window. Follow the current client's instructions above to open
  or bind the lead's conversation. Choose direct work seats within the lead's scope.
- **3 → 2.** From governance, use `agent-kit seat flatten` for all domains or
  `agent-kit seat demote <lead>` for one. A demoted lead and its work seats become direct work seats.
- **2 → 1 or 3 → 1.** From governance, run `agent-kit seat governance --clear --quote "..."` with
  the user's exact request to return to single-window use. This also demotes all active leads.
  The preview shows whether `policy.json` pins governance through `governance_seat` or `strict`.

Downgrading preserves seat memories, to-dos and global norms. Retired domain files stay under
`~/.agent-kit/domains/<id>/`, and open domain items move to the governance inbox.

`agent-kit off --quote "<user's words>"` pauses the current work session. The governance seat can pause
the current project or use `--all`. Run it on the user's request.
