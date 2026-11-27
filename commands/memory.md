---
description: Show and manage agent-kit memory — global and this window's — with status, expiry and last use; delete, merge, promote or confirm entries
---

# Manage memory

1. Run `agent-kit memory list --json` (the governance window adds `--all` to see every window), and
   `agent-kit rules list` for rules that wait for the user (action `trial`).
2. Show the user a short table: store, name, type or action, what makes it stale (expires / verify / source),
   last used, description. Mark entries that are expired, never used, duplicated across windows, or
   waiting for confirmation.
3. Ask with your question tool (multi-select, recommended first) what to do with the marked entries:
   delete, merge into one, rewrite as the final state, promote a window's fact to global memory, confirm or
   reject a waiting rule. Offer only what this window may do: a work window edits its own memory; global
   memory, promotion and confirmation belong to the governance window (a work window uses `agent-kit propose`).
4. Apply the choices: edit or delete the files (the index regenerates itself), `agent-kit memory promote <file>`,
   `agent-kit memory confirm <name> --quote "<the user's words>"` or `reject`.
5. Report what changed in one or two lines.
