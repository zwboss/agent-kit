---
description: Run the daily review now (governance window) — norms, global memory, every window's memory, the look-back — and work through it with the windows
---

# Daily review

1. Run `agent-kit daily`, then `agent-kit inbox show <id>` for the `daily-review` item.
2. Norms: fix size and cleanliness; for norms that exist only as text, decide whether code can see a
   violation — if so, write a global entry with `when` and `action` whose `norm:` quotes that norm.
3. Global memory: renew or delete expired entries; ask the user about rules waiting for confirmation
   (show their trial hits); question rules that never fire.
4. Window memory: fix format; promote facts several windows share (`agent-kit memory promote <file>`); move
   anything that reads like a rule to the right layer. When you cannot tell whether a window's fact still
   holds, ask it: `agent-kit ask <window> "<question>"`: a background copy of its session answers into
   your inbox, the window itself is not disturbed. A window whose files you change sees it before its next message.
5. Look-back: read each window's user messages since the last review (the transcripts are listed); make
   sure each correction, standing instruction and confirmed approach has landed somewhere.
6. Inbox items older than a week: close them or say why they wait. Verify commands waiting for approval:
   ask the user once for all of them, then `agent-kit todo approve --pending --quote "<their words>"`.
7. Close the item: `agent-kit inbox close <id> --left done --note "<what changed>"`.
