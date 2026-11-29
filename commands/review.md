---
description: Run the daily review now (the journal window when one is registered, else governance) — norms, global memory, every window's memory, the look-back — and work through it
---

# Daily review

1. Run `agent-kit daily`, then `agent-kit inbox show <id>` for the `daily-review` item.
2. Norms: fix size and cleanliness; the review names text-only norms when that set changed (all of them:
   `agent-kit norms list`). For each new one, decide whether code can see a violation — if so, write a global
   entry with `when` and `action` whose `norm:` quotes that norm; one that needs judgment stays text.
3. Global memory: renew or delete expired entries; ask the user about rules waiting for confirmation
   (show their trial hits); question rules that never fire.
4. Window memory: fix format; promote facts several windows share (`agent-kit memory promote <file>`); move
   anything that reads like a rule to the right layer. When you cannot tell whether a window's fact still
   holds, read what it said: `agent-kit transcript <window>` (the window is not disturbed); ask the user if that
   does not settle it. A window whose files you change hears of it before its next message.
5. Look-back: read each window's turns since the last review (`agent-kit journal --since <time>`, the
   transcripts are listed); make sure each correction, standing instruction and confirmed approach has landed
   somewhere.

The journal window fixes memory itself (steps 3 to 5, the facts) and sends what is governance's (the norms of
step 2, rules, the registry, the policy, a verify command to approve) as one short proposal each with
`agent-kit propose`; governance does all of it when no journal window is registered.
6. Inbox items older than a week: close them or say why they wait. Verify commands waiting for approval:
   show the user the list `agent-kit todo pending` prints and ask once, then
   `agent-kit todo approve --pending <list id> --quote "<their words>"` (a command added since is not in it).
7. Close the item: `agent-kit inbox close <id> --left done --note "<what changed>"`.
