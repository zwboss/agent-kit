# agent-kit

[中文](README.zh-CN.md)

[Local terminal desks for Antigravity and Codex on macOS](sidecars/terminal_desk/README.md)

Make your coding agent **remember what you told it once, and not repeat a mistake twice**, in Claude Code,
Codex and Antigravity, with one shared memory.

- **It grows from one norm.** Whatever you ask once, and every mistake made once, becomes something you
  never have to mention again; what a program can check is left to the program, only judgment stays as
  text. Everything else grows from your requests and corrections.
- **Norms** (what to always or never do) live in one file and are rendered into each harness's own
  instruction file, so they come back after compaction by themselves.
- **Memory** can be private to a window, shared within a domain, or global. A governance window curates global memory that
  holds everywhere, including the rules. One fact per file, checked on every write (format, size, no
  secrets, where it came from and *what would make it wrong*), indexed and committed to git. agent-kit
  replaces the harnesses' own memory (it switches off Claude Code's auto memory, with your yes, and puts it
  back on uninstall), so there is one memory, not two.
- **To-dos** say how to tell they are done (an approved command, a date, or "waiting for the user") and
  are checked every day. If `due:` is later than the day after tomorrow, use `after: <dependency>` or
  `waiting: user` to say what the item is waiting for. Start promised work this turn when possible and
  set up a background wait for pending results. Record a to-do when the work has to be deferred.
- **Mistakes feed back.** Corrections, blocks, retractions, reverts and repeated work are recorded; a
  governance window finds the root cause, lands a rule with tests, and escalates a mistake that recurs
  (text → reminder → block).
- **Governance stays out of your way.** Nothing is typed into a working window; notices reach the agent
  quietly before your next message, and when governance needs to know something about a window it reads
  that window's conversation instead of asking it. You look when you want to (`agent-kit activity`, `agent-kit watch`, `/agent-kit-pane`).
- **A work log nobody writes.** Each turn is recorded by the hooks as it ends: what you asked, the files it
  changed, commits, pushes, tests and CI, what was blocked, your answers, memory and to-do changes, the start
  of the reply. `agent-kit journal` shows a day on one page (what needs attention first, then each window's
  stretches of work); the daily run writes yesterday's page, the look-back reads from it, and a new session
  of a window sees its last turns. On this machine only, secrets masked, 30 days (pages 180).

Pure Python standard library (3.9+), macOS and Linux. All data stays on your machine in `~/.agent-kit`
(a git repository).

![architecture](docs/architecture.png)

## Install

```sh
git clone https://github.com/zwboss/agent-kit ~/.agent-kit-src
~/.agent-kit-src/bin/agent-kit init
```

Or tell your agent "install agent-kit": the bundled skill shows you the plan (`init --plan`), asks the two
questions with the harness's own question tool, and runs it. Run from inside a harness, `init` installs that
harness only (each one installs its own shell; they share one data directory); from a terminal, every harness
it finds, or the ones you name with `--harness`. It asks two things:

1. **Let agent-kit look after norms and memory?** It snapshots what you have first (undo any time), takes it
   over, and switches off Claude Code's own auto memory. No keeps memory with the harnesses; rules, to-dos
   and norms still work.
2. **When should the daily check run?** Installs one scheduled job (launchd, systemd user timer or cron), or none.

Then:

- **Claude Code** gets its hooks in `~/.claude/settings.json`, which running sessions read again: every open
  window uses agent-kit from its next action, no restart. The plugin carries the skill, the commands and the pane.
- **Codex** asks you once to trust the plugin's hooks ("Hooks need review" → trust, or `/hooks`).
- `agent-kit doctor` shows each harness's hooks and how long they take, every rule and how it takes effect,
  what each recent session was given, and how much of each size budget is used. It also reports missing
  Claude Code hook subscriptions for background monitors and failed Bash commands.
  `agent-kit refresh-claude-hooks` adds the missing subscriptions and preserves existing hook settings, the installation record and the daily schedule.

Run `agent-kit setup` to check hook heartbeats and choose up to three levels.

- **1 level** is the recommended starting point (Tier 0). Each window keeps its own memory and to-dos.
- **2 levels** put work windows directly under a governance window, which sets norms, rules, and scopes.
- **3 levels** add domain leads named after your project’s business lines (for example, “Frontend Lead”, “Backend Lead”, or “Data Lead”). Work windows may also report directly to governance.

With two or three levels, we recommend one global memory-review window
(tag `journal`). It reads the daily logs, gives you a short brief, tidies stale or conflicting memory, and
sends short norm and rule proposals to the governance window. You can also defer setup and leave the
daily review with the governance window.

You can give any window a display name. Try “CEO” and “CEO Assistant”, “Control” and “Memory Review”,
or any names you like. The window ID in `agent-kit seat list` is the reference to use in commands.

- In the window you choose for governance, run
  `agent-kit seat governance --name "CEO" --quote "<your exact words confirming governance>"`.
- In Antigravity, open a dedicated sidebar conversation in the same workspace. From governance, run
  `agent-kit seat new ceo-assistant --name "CEO Assistant" --duty "Daily memory review" --tags journal --session <conversation-id>`.
  For a domain lead, open another conversation and run
  `agent-kit seat new backend-lead --lead --name "Backend Lead" --session <conversation-id>`
  (inside tmux this also opens a matching named tmux window running `agy --conversation <conversation-id>`; pass `--task "<initial task>"` to start executing immediately, or `--no-tmux` to skip opening a window).
  Bind a conversation to an already registered named seat with `agent-kit seat admit name:<slug> --session <conversation-id>`.
  The seat takes effect on the conversation's next message.
- In Claude Code or Codex, get a launch command from governance with
  `agent-kit seat new memory-review --name "CEO Assistant" --duty "Daily memory review" --tags journal`
  (add `--harness codex` for Codex). For an existing window, use
  `agent-kit seat admit <window> --name "CEO Assistant" --duty "Daily memory review" --tags journal`.
- To change an existing window's display name, run
  `agent-kit seat admit <window-id> --name "<new display name>"` from governance.
- To start a domain, governance runs `agent-kit seat new backend-lead --lead --name "Backend Lead"` or
  `agent-kit seat admit <window> --lead`. Add an optional `--scope <directories>` to limit writes.
  Register work with `seat new <window> --parent <lead>` or `seat admit <window> --parent <lead>`.
  Governance can move a registered work window with `seat move <window> --parent <lead|governance>`.
  See the hierarchy with `agent-kit seat list --tree`, or open the interactive clickable CLI + tmux
  collaboration graph with `agent-kit org` (`--popup`, `--sidebar`, `--install-tmux`).
- For bidirectional cross-seat messaging, `agent-kit tell <seat> "<msg>"` (downstream) and `agent-kit propose "<text>"`
  (upstream) are passive by default; use `agent-kit dispatch <seat> "<task>"` (or `tell --now`) and
  `agent-kit propose "<text>" --wakeup [--reply-to <N-xxxx>]` for state-aware tmux wakeup (wakes when idle,
  queues without interrupting when busy, with single-shot, `max_hops=3`, and `30s` same-pair cooldown guardrails).

For a guided walkthrough, use `/agent-kit:setup` in Claude Code or ask your agent to guide you. To skip the guide, run `agent-kit setup --skip`.

### Switching levels anytime (1 ↔ 2 ↔ 3)

Ask your agent to upgrade to level 3, go back to level 2, or return to single-window use.
Run `agent-kit setup --level <1|2|3>` with the target number to preview the switch. Add `--json`
for structured output.

| Switch | Command |
| --- | --- |
| 1 → 2 | In the chosen governance window, run `agent-kit seat governance --quote "..."` with your exact words. We recommend one global `journal` window for memory review. |
| 2 → 3 | From governance, run `agent-kit seat new <lead> --lead --adopt <work1,work2>` or use `seat admit` to appoint an existing window. |
| 3 → 2 | From governance, run `agent-kit seat flatten` to demote every lead, or `agent-kit seat demote <lead>` to demote one. |
| 2 → 1 or 3 → 1 | Run `agent-kit seat governance --clear --quote "..."` from governance, or confirm in a human terminal. The command also demotes any active leads. The preview identifies any `policy.json` settings that pin governance. |

Downgrading keeps seat memories, to-dos and global norms. Retired domain files stay in their
original directories, and open domain items move to the governance inbox.

`init --plan` and `init --dry-run` write nothing; outside a terminal `init` needs `--yes` with explicit answers, and
it exits non-zero when a step failed. Taking over twice imports nothing twice. `agent-kit uninstall` puts
`~/.claude/settings.json` back byte for byte when nobody changed it since (otherwise it takes out only what
agent-kit put in), and the norm files it took over as they were, with anything you added since.

**A machine with its own setup** (its own hook scripts, a shared to-do file, scheduled checks) moves over in the
same command: keep a profile directory with your `policy.json`, `config.json` and `rules/`, and run
`agent-kit init --profile DIR`. The policy's `adopt` section names what agent-kit takes over:

| `adopt` key | What happens at install | At uninstall |
|---|---|---|
| `hooks` | Claude hook commands containing these strings come out of settings.json in the same write that puts agent-kit's in: no window is ever without hooks, none runs both | they go back |
| `todos` | The importer splits to-dos by `## <window>` and sends unknown sections to governance. Each `verify` command needs manual approval by default. Enabling `auto_approve_readonly_verify` allows automatic approval for checks that pass the static read-only test. | the windows' files stay in the data directory |
| `jobs` | `launchd:<label>` or `systemd:<unit>` scheduled jobs the daily run replaces are stopped | started again |
| `checks` | commands the daily run executes as self-checks; a failure lands in the governance inbox with the lines that do not say OK, the whole output kept in a file | – |
| `acceptance` | commands run right after the install; if one fails, the install is undone at once | – |

A profile's `config.json` can answer the two questions (`"init": {"manage": true, "daily": "07:50"}`), and
`init --plan --profile DIR` shows everything above before anything is written. `agent-kit doctor` lists every
registered window and whether a hook has come from it since the install.

Per harness, without `init`:

| Harness | Commands |
|---|---|
| Claude Code | `claude plugin marketplace add ~/.agent-kit-src && claude plugin install agent-kit@agent-kit` (and `agent-kit-pane@agent-kit` for the pane), then `agent-kit init --harness claude` for the hooks |
| Codex | `codex plugin marketplace add ~/.agent-kit-src && codex plugin add agent-kit@agent-kit`, then trust the hooks once |
| Antigravity | link the repository as a plugin: `ln -s ~/.agent-kit-src ~/.gemini/config/plugins/agent-kit` |

## How it works

Context takes this order: global and project norms, domain norms, global memory, domain memory,
window memory, then to-dos. A lead manages its domain's `norms.md` and `memory/` under
`~/.agent-kit/domains/<id>/`. Lead and work windows in the domain can use `agent-kit memory list --domain` to see shared entries.

| | Norms | Global memory | Window memory |
|---|---|---|---|
| Where | `~/.agent-kit/norms.md` (rendered into CLAUDE.md, AGENTS.md, GEMINI.md), the project's own `AGENTS.md` / `CLAUDE.md` | `~/.agent-kit/global/memory/` | `~/.agent-kit/seats/<window>/memory/` |
| Written by | the governance window (a project's own file: that project's windows) | the governance window | that window |
| Holds for | every window | every window | that window |
| Shows up | loaded by the harness itself, in full | the index next to the norms; entries with a trigger when it fires, as a reminder or a block | that window's index, at start and after compaction |
| Kept true by | daily review: what enforces each norm, text-only norms when that set changes | daily review: expired, failed verify, rules that never fire, rules waiting for your OK | daily review: expired, rule-like lines, facts several windows share (promoted to global) |

**Declarative rules live in global or domain memory.** One Markdown file each, Hookify-style: `when` (an event plus a
regex, conditions or paths), `action` (`remind` or `block`), the three registry fields, examples that must
block or pass, and the message as the body. Domain rules apply only to their lead and work seats, alongside
built-in and global rules. Governance can turn off a domain rule with `action: off` or a policy
`rule_overrides` entry keyed by `<domain-id>:<rule>`. A rule names the norm it enforces (`norm: Never force-push`),
so `agent-kit norms list` shows each norm's real strength without ids cluttering the norms. Built-in rules
hold for anyone (never skip commit hooks, never force-push, never print private keys, never hide a test's
exit code behind a pipe, never edit a running shell script in place, deliver diagrams as image files,
change agent-kit's own state through its commands, record standing instructions, and reply in the user's language).

- `AK-promise-todo` asks the agent to start promised work this turn when possible. For a pending result,
  set up a background wait that notifies the session. When work has to be deferred, record a to-do
  and its dependency. A tool event showing work started or a background wait was set up satisfies the check.
  Read-only queries and help output leave the check active.
  Configure wait tool names and commands in `patterns.background_wait_tools` and `patterns.background_wait_commands`.
- `AK-dangling-question` checks the last paragraph for decisions left to the user without a question-tool
  call in that turn. Override its phrases with `patterns.dangling_question`.
- `AK-run-it-yourself` asks the agent to run commands it gives the user in inline code or shell code blocks.
  Command examples and reports of commands already run are skipped. Set `patterns.user_only_commands` to
  exempt commands that require the user's participation. The defaults cover interactive logins such as `gh auth login`.

These three reply checks remind once per turn at Tier 0 and send the reply back once per turn at Tier 1 or higher.

Set `"language": "zh"` or `"language": "en"` in your `policy.json` to choose the language of hook messages.
With `zh`, `AK-reply-language` also checks final replies for English unless you request English that turn.
An omitted, empty (`""`), or `"auto"` policy value defers to `config.json`. If neither file selects `zh` or
`en`, the first nonempty value of `LC_ALL`, `LC_MESSAGES`, and `LANG` selects Chinese when it starts with
`zh` and English otherwise. Invalid policy values and language settings in packs trigger a warning and are ignored.

`AK-diagram-as-image` checks Claude Code's `Artifact` before publishing, including calls that omit the action.
It blocks once per file per turn and asks you to send the diagram directly as PNG or SVG with `SendUserFile`.
It looks for a case-insensitive `patterns.diagram_words` regex match in the title or filename
(for example, 架构图, 流程图, 系统架构, diagram, architecture, flowchart and flow chart). The default
English names use word boundaries. Titles such as Architecture Decision Records, Diagram API Reference
and 系统架构说明 are checked by content. For local `.html` and `.htm` files, the check reads up to 512 KiB
and applies any publish edits to an in-memory copy under the same limit. The body check looks for one
prominent SVG with at most one short text block outside it. `budgets.diagram_visible_text` sets the
non-whitespace character limit for that block (120 by default). The last explicit delivery instruction in
the current user prompt determines whether publication is allowed. Configure page and image requests with
the case-insensitive regex lists `patterns.diagram_page_ok` and `patterns.diagram_image_request`.
The rule examples use the default policy.
This rule currently covers Claude Code. The Codex and Antigravity adapters have no mapped equivalent
publication tool.

Set the patterns in your `policy.json`. Complex checks are
Python scripts in `~/.agent-kit/rules/`; the daily run self-tests every example. Every command check goes
through one shell parser (pipes, `&&`, `bash -c`, `ssh host '…'`, `env`/`sudo`/`timeout` wrappers, heredocs).
Rules that fail to load are skipped with a reminder, and the other rules still run.
If a `block` rule fails during a `before_tool` check, agent-kit blocks the tool call and reports the rule ID
and error. Failures at other events or in rules with other actions produce a reminder. Rule hits after a tool
call are delivered as reminders, with trial hits recorded as usual. Invalid policy regexes trigger a warning
and fall back to the built-in defaults. Invalid `rule_overrides` entries are skipped individually.
To pause the project temporarily, open its directory in a terminal outside the agent session, run
`agent-kit off`, and confirm. Run `agent-kit on` there after the fix. To disable just one rule, set its `action` to `off` in the policy's
`rule_overrides`. With `"confirm_new_rules": true` a new or changed rule runs
as a trial until you confirm that version. Optional packs add ready-made rules: `"packs": ["coding"]` (no
staged secrets, no `curl | sh`, confirm CI after pushing), `"research"` (raw data is read-only,
claims name their result files), `"ops"` (production commands only from the window holding the ops permission).

The `multi-window` pack requires a reuse check before creating a conversation or seat, caps the
number of work seats per lead, and asks for wake-up evidence when handing work to an existing window.
For a shell command, provide `AGENT_KIT_REUSE_CHECKED` with a reason of at least eight characters.
For an MCP conversation call, include `reuse_reason`, `reuse_checked`, or `AGENT_KIT_REUSE_CHECKED`
in its arguments. If the tool does not accept such an argument, use `agentapi new-conversation` with
the shell variable instead. `PK-ceo-no-hands-on-work` reserves project edits, task execution and Git
changes outside governance repositories for workers. Extend the governance exceptions with
`ceo_guard.allowed_write_paths` and `allowed_git_repos`. Add executable names or command prefixes
to `ceo_guard.blocked_commands`.

The `git-workflow` pack keeps development on `git_workflow.main_branches` (default `main` and
`master`, case-sensitive) with `PK-prefer-main-branch`. Its `PK-github-privacy-guard` checks identities, messages and
added lines before commits and pushes involving `github_privacy.public_remotes` (default `github.com`).
It also checks outgoing annotated tags. A push scans the full candidate history unless local
`FETCH_HEAD` evidence confirms that the destination already has a cached tip.
For a public remote, replace a matching push (`:` or `push.default=matching`) with an explicit
refspec such as `git push origin main` so the guard can identify the outgoing branch locally.
Within `github_privacy`, configure `blocked_identity_patterns` and `sensitive_patterns` with regexes.
Content patterns also accept objects with `label` and `pattern`. Both lists start empty.
`require_noreply_email` and `scan_home_path` default to true.

The `codex-collab` pack routes backend edits from Antigravity to Codex, reminds Antigravity to use
Codex for browser tasks, and checks the model on `codex-task start` for implementation and review.
`PK-codex-work-verify-remind` reminds Antigravity to include `--verify-cmd` for implementation tasks.
Enable these packs in `policy.json` as shown below. The seat limit and model names shown are the defaults.
You can override each setting independently.

```json
{
  "packs": ["git-workflow", "multi-window", "codex-collab"],
  "max_l3_per_lead": 4,
  "codex_collab": {
    "work_model": "gpt-6.2-astra",
    "review_model": "gpt-6.2-sol"
  }
}
```

The coding pack's `AK-push-ci` records updated branches and their head SHAs after a successful push.
Push calls with incomplete tool results or unresolved targets, including pushes over SSH, remain pending.
At the end of the turn it queries the destination repository's GitHub Actions for that branch and SHA,
starting with the second in which the push began. It excludes same-second runs already seen before the
push. It confirms CI when at least one run matches and every visible matching run has completed
successfully. An empty result prompts a later `gh run list --commit <sha>` check. Running checks prompt
`gh run watch <id> --exit-status`, and failures must be reported. If the lookup is unavailable, tool output
must tie the verdict to the same SHA when it is known. For unresolved targets, CI confirmation requires
a blocking wait after the push, configured through `patterns.ci_wait_commands`. Use lists and snapshots
to find the corresponding run. A successful completion event can confirm a wait when it has no response
field. When the field is present, the last `gh run watch` snapshot or the other wait's output must show
at least one successful check and every reported check must be successful. A nonzero exit from a compound
push command with no ref-update output still leaves CI pending unless Git explicitly rejected the push.
Repositories without CI configuration are exempt. The hook lists
updated tags for manual confirmation. Bulk pushes may also require manual confirmation. For a push to a
fork, automatic lookup covers the fork's own GitHub Actions. Confirm upstream pull request checks and CI
outside the destination repository's GitHub Actions manually.

**What a window is given, and when.** Windows are expected to stay open for a long time. At start: the full
picture (duty, memory index, to-dos, messages; norms only where the harness does not load them itself).
After each compaction: what the harness does not restore by itself (duty, memory index, a pointer to the
to-dos). Before every message: only what changed. Each session compares the shared files with what it was
last shown (norms, every global and own memory entry, its to-dos and duty), so a change reaches it whoever
made it and however (another window, a shell command, an editor, the daily run), and what it wrote itself is
not reported back. If a start or compaction was missed (a hook failed, a harness has no such event), it is
given at the next message.

**Tiers are your choice.** Tier 0 (default): no governance window, every window looks after itself, and
end-of-turn checks remind instead of sending the agent back. Tier 1: you name a governance window (say so
in that window; it runs `agent-kit seat governance`). It lands norms and rules and registers windows; the
daily review and the tidying of memory are the memory-review window's (tag `journal`; governance's when none is
registered) (when the governance window is a project directory rather than a named window, only the session you
named governs; another window opened in that project is a work window); a new window confirms its duty with you once, and governance can open windows with their duty and
scope set first (`agent-kit seat new`); a window with a scope cannot write outside it (it may also be given input directories, `read_scope`: a program may read there, nothing is written there), and one tagged `readonly` writes nowhere (no scope means no scope check) (temporary and the harness's own working folders aside; what runs on another machine over `ssh` is not judged against this one). Tier 2 (`"strict": true`): windows not yet admitted are read-only
(asking and messaging still work), and you can name windows that alone hold a permission.

Set `"delete_extra": ["/mnt/shared"]` in `policy.json` to let scoped windows delete entries inside
`/mnt/shared`. The default is an empty list. As with `scope_extra`, entries expand `~` and environment
variables and are skipped if a variable is undefined or the result is relative. The deletion exception
carries no permission for windows tagged `readonly`. For eligible windows, it
covers `rm`, `rmdir`, `unlink`, `find … -delete`, and Antigravity's `delete_file` when available.
It also covers the source of a positional `mv` to a writable location. The configured directory and
its ancestors receive no exception. The usual write checks apply to move destinations, copies, edits,
redirections, and `find -exec`. The other guards still apply. See the configured paths in
`agent-kit doctor`, `agent-kit seat list`, and the session duty summary.

Add `"governance_files_extra": ["/mnt/private-policy/policy.json", "/mnt/private-policy/rules/*.py"]`
to `policy.json` to reserve those source files for the governance window. The default is `[]`.
Entries use the same `~` and environment-variable expansion as `scope_extra`. Directory entries cover
their contents, and `*` matches within a single path component. Work windows can still read protected
files and edit other files in the same repository. The protection covers writes, moves and deletes,
including deletions allowed by `delete_extra`. Request changes with `agent-kit propose` and see the
configured paths and patterns in `agent-kit doctor`, `agent-kit seat list`, and the session duty summary.

**Daily verification.** By default, each `verify` command in a to-do or memory note needs manual approval.
With a user grant, set `"auto_approve_readonly_verify": true` in `policy.json` to allow a restricted set
of static checks such as `test -f ready` and `git status --short`. Use this only where you trust the
executables on `PATH` and local tool configuration. Packs cannot set this option, and `read_commands_extra`
cannot extend it. Other commands stay in `agent-kit todo pending`. In `state/daily.json`, the `todo` and
`memory_verify` rows record `manual` or `auto_readonly` for each execution. Manual approval takes precedence.
`agent-kit todo revoke "<command>"` blocks automatic approval for that exact command until you approve it again.

**The governance inbox.** Code files anything that needs judgment: new windows, proposed rules,
reported errors, reverts, retractions, failed self-tests, work for another window, rules and verify commands waiting for your OK,
the daily review (norms, global memory, every window's memory, inbox items older than a
week, and a look-back over every window's turns since the last review, from the journal), the weekly digest.
Daily closes open `error` and `unapproved` items when their source window leaves the registry or they are
more than seven days old. Each closure records the reason. **Two
windows, one writer each.** A window with the tag `journal` takes everything that is daily and takes a lot
of reading, so the governance window's context does not fill up with it: the daily run hands it the review
and yesterday's page, it briefs you, fixes memory itself (every window's, and the facts in global memory) and
closes the review; proposals about memory go to it too. What needs a change to the norms, the rules, the
registry or the policy it sends to governance as one short proposal each. Governance has no daily routine
left: it sets direction, hands work out and decides what arrives (proposals, new windows, mistakes to turn into
rules, what needs your words); once it has a scope registered, work outside it can only be handed out.
The memory-review window's work rests on the files, so its conversation can be cleared every day. An item
closes only by naming what it left behind. Governance reads what a window said with `agent-kit transcript
<window>` (each harness's own conversation record), so no window is interrupted to answer. Your own
words unlock pausing, approving and confirming (quoted from the same window, saying that action): a guard
against slips, not authentication.

Details: [DESIGN.md](DESIGN.md) (Chinese), [governance](docs/governance.png), [the three loops](docs/loops.png).

## Harness support

Tested live on each harness: a blocked tool call, startup context, the stop check, and, where the harness
has it, compaction.

| | Claude Code | Codex | Antigravity |
|---|---|---|---|
| Block a tool call | ✓ | ✓ | ✓ |
| Feedback after a write | ✓ | ✓ (also for files written from the shell) | at the next step (its PostToolUse cannot reach the model) |
| Stop check, at most once per rule per turn (the language check twice: once more if the rewrite is still not in your language) | ✓ | ✓ | ✓ (reply text read from its transcript) |
| Context after compaction | ✓ (its compact event) | ✓ (its compact event; in its protocol, not triggered in a test) | no compaction event: a checkpoint step in its transcript counts as one, and the picture is given again every 30 turns |
| One line about background activity at turn end (`show_background`) | ✓ | ✓ | – |
| Pane beside the chat | ✓ (`/agent-kit-pane`) | `agent-kit watch` in a terminal | `agent-kit watch` in a terminal |

## Commands

In Claude Code: `/agent-kit:memory` (show and manage memory), `/agent-kit:learn` (look back over the
conversation and keep what matters, after you pick), `/agent-kit:todo`, `/agent-kit:review` (governance),
`/agent-kit-pane` (the background pane). In Codex and Antigravity ask for the same; the bundled skill has the steps.

```
agent-kit doctor                      hooks and timings, rules per harness, sessions, what enforces each norm, budgets
agent-kit activity [--all]            what happened in the background for this window (watch: follow it live)
agent-kit journal [day] [--detail]    the work log of a day (today; yesterday; YYYY-MM-DD); --since: the turns since then
agent-kit memory list [--domain]     shared domain memory, with expiry and last use
agent-kit memory promote <file>       move a window's entry into global memory (governance)
agent-kit memory confirm <name> --quote "…"  confirm the current version (governance can add --domain <domain-or-lead>)
agent-kit norms list                  each norm and its real strength
agent-kit propose "<what and why>"    propose to the domain lead, or use --target global for governance
agent-kit seat governance             set this window's role to governance (tier 1), with the user's words
agent-kit seat new <slug> --duty …        register a named seat and get a launch command, or bind it with --session
agent-kit seat admit name:<slug> --session <id>  bind an existing conversation to a named seat
agent-kit seat list --tree           show the governance, domain, and work seats
agent-kit seat move <window> --parent <lead|governance>  move a registered work window
agent-kit seat rename <old> --to <new>  governance renames a window; its memory, to-dos, sessions and records move with it
agent-kit tell <window> "<text>"      governance tells a window (it hears before its next message)
agent-kit transcript <window>         governance reads what a window said (--paths: only where the records are)
agent-kit inbox [show|close]          view or handle authorized items
agent-kit inbox escalate <id> --note "…"  send a domain item to governance with its original ID
agent-kit todo [list|check|approve]   to-dos; approve lets a verify command run in the daily check
agent-kit rules [list|test]           rules with hits, and their self-test
agent-kit rules try --seat <w> "<cmd>"  evaluate a command or --write <path> using that window's rules
agent-kit daily                       what the scheduled job runs
agent-kit off / on                    pause or resume the current session (governance can pause a project or use --all)
agent-kit uninstall                   remove the shells it installed and the schedule, put settings.json back; your data stays
```

## Development

```sh
python3 -m unittest discover -s tests
claude plugin test plugins/claude-pane
python3 tests/smoke/run.py          # live, on Claude Code, Codex and Antigravity (a few model calls each)
```

Before pushing to a public fork, install the push check once per clone: `sh .githooks/install /path/to/denylist.txt`. The list (one extended regex per line, kept outside the repository) names what must never be published; a push is refused while the list is missing, differs from the sha256 in `.githooks/denylist.sha256`, or any commit pushed matches it.

## License

MIT
