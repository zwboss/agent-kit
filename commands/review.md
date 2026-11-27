---
description: Run the daily review now (governance seat) — norms, global memory, every seat's memory, the look-back — and work through it with the seats
---

# Daily review

1. Run `agent-kit daily`, then `agent-kit inbox show <id>` for the `daily-review` item.
2. Norms: fix size and cleanliness; for norms that exist only as text, decide whether code can see a
   violation — if so, write a global entry with `when` and `action` and mark the norm `(rules: <name>)`.
3. Global memory: renew or delete expired entries; ask the user about rules waiting for confirmation
   (show their trial hits); question rules that never fire.
4. Seat memory: fix format; promote facts several seats share (`agent-kit memory promote <file>`); move
   anything that reads like a rule to the right layer. When you cannot tell whether a seat's fact still
   holds, ask that seat: `agent-kit ask <seat> "<question>"` — its answer comes back to your inbox.
   A seat whose files you change is told automatically.
5. Look-back: make sure each listed correction or standing instruction has landed somewhere.
6. Close the item: `agent-kit inbox close <id> --left done --note "<what changed>"`.
