---
description: Show this window's to-dos with their state from the daily check, and clean them up with the user
---

# To-dos

1. Run `agent-kit todo list --json` and show the items with how each one is checked (verify, due, waiting)
   and any dependency named in `after:`.
2. Items the daily check marked invalid, changed, due or stale come first. Ask the user with your question tool
   which to delete (done), rewrite, or give a way to tell they are done.
3. Edit this window's `todo.md` accordingly (done items are deleted, not ticked). A `verify:` command runs
   in the daily check only after the user approved it: offer `agent-kit todo approve "<command>" --quote "<their words>"`.
