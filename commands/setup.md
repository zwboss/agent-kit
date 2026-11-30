---
description: Check the installation and guide the user through setup one choice at a time
---

# Set up agent-kit

1. Run `agent-kit setup --json`. Use the checklist to pick the next step. Ask one question at a time
   in the user's language with the harness's question tool. Offer to skip at each step. If the user
   chooses to skip, run `agent-kit setup --skip` and end the guide.
2. If the data directory or a client's hooks still need installing, follow the install steps in the
   agent-kit skill. If Codex has yet to send a hook heartbeat, ask the user to run `/hooks` in Codex,
   trust the hooks once, and send a message. For another client awaiting a heartbeat, ask the user to
   send a message there. Re-run `agent-kit setup --json` after the user acts.
3. At Tier 0, offer single-window use first (recommended), then multi-window governance. For single-window
   use, go to the final check. Explain that the governance window sets norms and rules and registers
   other windows and their scopes. Work windows do the project work, such as coding, analysis, or writing
   docs. If the user chooses multi-window governance, ask which window should take that role, then ask
   what to call it. Suggest “CEO” or “Control” (“总控窗口” in Chinese), and let them use any name or keep
   the existing one. Have the user confirm the role in that window with wording such as “Make this the
   governance window” or “把这个窗口设为总控窗口”. Quote their exact words (at least six characters) in
   `agent-kit seat governance --name "<chosen name>" --quote "<the user's exact words>"`. Omit
   `--name` if they keep the existing name. If governance is already set up, continue with that window.
4. Once Tier 1 is enabled, run `agent-kit setup --json` again and check `journal`. If it is empty, offer
   these options in order. If a memory-review window is already registered, go to the final check.

   1. **Set up a memory-review window (recommended).** It reads the daily logs, gives the user a short
      brief, updates stale or conflicting memory, and sends short proposals for changes to norms and
      rules to the governance window. It can start a fresh conversation every day because its work is
      recorded in files.
   2. **Skip for now.** The governance window handles daily review.

   If the user picks the first option, ask what to call the review window. Suggest “CEO Assistant” or
   “Memory Review” (“CEO 助理” or “记忆巡检窗口” in Chinese). Any custom name works, such as “整理助手”.
   Register it from the governance window. Omit `--name` if they keep the existing name.

   - **Claude Code or Codex.** For an existing window, run
     `agent-kit seat admit <window> --name "<chosen name>" --duty "Daily memory review" --tags journal`.
     For a new window, run
     `agent-kit seat new memory-review --name "<chosen name>" --duty "Daily memory review" --tags journal`
     and give the user the printed launch command. Add `--harness codex` for Codex.
   - **Antigravity.** Use a dedicated conversation in the sidebar. Admit an existing one or help the
     user open one and send a first message. Use the conversation’s agent-kit window ID or its project
     path as `<window>` in the same `seat admit` command. If conversations in the same project share a
     window ID, use a separate workspace for memory review.

   Any window can keep its existing name or get a display name. To change just the display name later,
   use `agent-kit seat admit <window-id> --name "<new display name>"` from the governance window.
5. Run `agent-kit doctor` and check the data directory, hook heartbeats, and any issues it reports.
   Tell the user what passed and what still needs attention. When the chosen setup checks out, run
   `agent-kit setup --done`. The user can revisit the checklist at any time with `agent-kit setup` or
   mark the guide pending again with `agent-kit setup --reset`.
