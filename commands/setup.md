---
description: Check the installation and guide the user through setup one choice at a time
---

# Set up agent-kit

1. Run `agent-kit setup --json`. Use the checklist to pick the next step. If the user opened a new
   window with no concrete task (for example, only a greeting like “你好” or “hi”), proactively start
   step 1 right away instead of waiting passively.
   **Interactive question tool is mandatory on every decision step**: ask one question at a time in the
   user's language using the harness's interactive question tool (`ask_question` in Antigravity,
   `AskUserQuestion` in Claude Code, `request_user_input` in Codex), with the recommended option first
   and a skip option. Never fall back to plain-text bullet options or trailing text questions. If the
   user chooses to skip, run `agent-kit setup --skip` and end the guide.
2. Use the client the user is in for setup and for each new window, unless they ask for another client.
   If the data directory or the current client's hooks need installing, follow the install steps in the
   agent-kit skill. If the current client has yet to send a hook heartbeat, ask the user to send a
   message there. In Codex, have them trust the hooks once with `/hooks` first. Re-run
   `agent-kit setup --json` after the user acts.
3. At Tier 0, offer these three choices. Use the user's language.

   - **1 level · Single-window use** (**1 级 · 单窗口**), recommended to start. Each window keeps its memory and to-dos. Go to the final check.
   - **2 levels · Governance and work windows** (**2 级 · 总控 + 工作窗口**). One governance window sets norms, rules, and scopes. Work windows handle project tasks. Recommend one global memory-review assistant, such as “CEO Assistant” (“CEO 助理”).
   - **3 levels · Governance, domain leads, and work windows** (**3 级 · 总控 + 业务主管 + 工作窗口，最多三级**). Name leads after the current project's business lines or modules—such as “Frontend Lead” (“前端主管”), “Backend Lead” (“后端主管”), or “Data Lead” (“数据主管”)—to manage their domain's norms, memory, rules, and work windows. One global assistant handles memory review. Work windows can also report directly to governance.

   For 2 or 3 levels, ask which window should govern and what to call it. Suggest “CEO” or “Control”
   (“总控窗口”). Have the user confirm the role in that window with wording such as “Make this the
   governance window” or “把这个窗口设为总控窗口”. Quote their exact words (at least six characters) in
   `agent-kit seat governance --name "<chosen name>" --quote "<the user's exact words>"`. Omit
   `--name` if they keep the existing name. If governance is already set up, continue with that window.
4. Once governance is active, run `agent-kit setup --json` again and check `journal`. If it is empty,
   offer these options in order. Keep one global memory-review window and proceed to the domain step if it already exists.

   1. **Set up a memory-review window (recommended).** It reads the daily logs, gives the user a short
      brief, updates stale or conflicting memory, and sends short proposals for changes to norms and
      rules to the governance window. Its work is recorded in files.
   2. **Skip for now.** The governance window handles daily review.

   If the user picks the first option, ask what to call the review window. Suggest “CEO Assistant” or
   “Memory Review” (“CEO 助理” or “记忆巡检窗口” in Chinese). Any custom name works, such as “整理助手”.
   Register it from the governance window. Omit `--name` if they keep the existing name.

   - **Antigravity.** Open a dedicated sidebar conversation in the current workspace. If
     `ConversationService/CreateConversation` is available and the user agrees, create the conversation
     with the chosen title, pin it, and use the returned `conversationId`. From governance, run
     `agent-kit seat new ceo-assistant --name "CEO 助理" --duty "每日看日志整理记忆并提优化建议" --tags journal --session <conversation-id>`.
     In CLI + tmux (`$TMUX` is set), `agent-kit seat new` automatically opens a matching named tmux
     window in the current session and launches `agy --conversation <conversation-id>` (pass
     `--task "<initial task>"` to start executing immediately, or `--no-tmux` to skip window creation).
     For an already registered named seat, use `agent-kit seat admit name:<slug> --session <conversation-id>`.
   - **Claude Code or Codex.** For an existing window, run
     `agent-kit seat admit <window> --name "<chosen name>" --duty "Daily memory review" --tags journal`.
     For a new window, run
     `agent-kit seat new memory-review --name "<chosen name>" --duty "Daily memory review" --tags journal`
     and give the user the printed launch command. Add `--harness codex` for Codex.

   Any window can keep its existing name or get a display name. To change just the display name later,
   use `agent-kit seat admit <window-id> --name "<new display name>"` from the governance window.
5. If the user chose 3 levels or wants to add a domain, use the interactive question tool to ask which
   business line and lead to register, suggesting names that match the current project's business lines
   (for example, “Frontend Lead” / “前端主管”, “Backend Lead” / “后端主管”, “Data Lead” / “数据主管”).
   In Antigravity, open a dedicated sidebar conversation as above. From governance, run
   `agent-kit seat new backend-lead --lead --name "后端主管" --session <conversation-id>` (inside tmux
   this also opens the named tmux window running `agy --conversation <conversation-id>`).
   In Claude Code or Codex, run `agent-kit seat new backend-lead --lead --name "后端主管"` and use
   the printed launch command (or pass `--tmux` to open a tmux window directly). Add `--harness codex`
   for Codex. To appoint an existing window, use
   `agent-kit seat admit <window> --lead --name "<chosen name>"`. Add `--session <id>` to bind a named
   seat or to select a session for a directory lead when several share the directory.
   Offer an optional `--scope <directories>` to limit writes for the lead and its children. Register a work
   window with `agent-kit seat new <work> --parent <lead>` and add `--session <conversation-id>` for a sidebar
   conversation. For an already registered work window, use `agent-kit seat move <work> --parent <lead>` from
   governance. Check the result with `agent-kit seat list --tree` (or `agent-kit org` in tmux).
6. Run `agent-kit doctor` and check the data directory, hook heartbeats, and any issues it reports.
   Tell the user what passed and what still needs attention. When the chosen setup checks out, run
   `agent-kit setup --done`. The user can revisit the checklist at any time with `agent-kit setup` or
   mark the guide pending again with `agent-kit setup --reset`.

## Switching levels anytime (1 ↔ 2 ↔ 3)

When the user says “帮我升级成三级”, “降回二级”, or “退回单窗口”, run
`agent-kit setup --level <1|2|3>` with the requested number. Add `--json` for the same read-only plan
as structured data. Use the preview to identify the windows and commands for the switch.

| Switch | What to run |
| --- | --- |
| 1 → 2 | In the chosen governance window, run `agent-kit seat governance --quote "..."` with the user's exact words. Recommend one global window tagged `journal` for memory review. |
| 2 → 3 | From governance, run `agent-kit seat new <lead> --lead --adopt <work1,work2>`, or use `seat admit` for an existing lead candidate. Use the current client's instructions above to open or bind each window. |
| 3 → 2 | From governance, run `agent-kit seat flatten`. To demote only one lead, run `agent-kit seat demote <lead>`. |
| 2 → 1 or 3 → 1 | From governance, run `agent-kit seat governance --clear --quote "..."` with the user's exact request. Level 3 domains are retired in the same registry update. The preview identifies any `policy.json` settings that block the return to Tier 0. |

Downgrading keeps seat memories, to-dos and global norms. Retired domain files stay in their
original directories, and open domain items move to the governance inbox. Check the result with
`agent-kit setup --level <number>`.
