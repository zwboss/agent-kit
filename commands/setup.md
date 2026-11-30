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
3. At Tier 0, ask the user whether to keep single-window use (recommended) or set up multi-window
   governance. For single-window use, go to the final check. For governance, ask which window the user
   wants to govern and have them confirm in that window. Run
   `agent-kit seat governance --quote "<the user's exact words>"` there, using at least six characters
   that expressly confirm the choice. If governance is already set up, continue with that window.
4. With governance in place, offer a journal window if one is missing. It handles daily review. If the
   user wants one, register their chosen window from governance with
   `agent-kit seat admit <window> --duty "Daily review" --tags journal`. To register a new named window,
   use `agent-kit seat new <name> --duty "Daily review" --tags journal` and give the user the launch command
   it prints. The work seat count in the checklist is informational.
5. Run `agent-kit doctor` and check the data directory, hook heartbeats, and any issues it reports.
   Tell the user what passed and what still needs attention. When the chosen setup checks out, run
   `agent-kit setup --done`. The user can revisit the checklist at any time with `agent-kit setup` or
   mark the guide pending again with `agent-kit setup --reset`.
