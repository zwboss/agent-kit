---
name: PK-results-claims
description: A claim of improvement should name the result file or run it comes from, and t
metadata:
  type: rule
when:
  event: reply
  pattern: (?:显著|大幅|明显)(?:提升|改善|优于)|\bsignificantly (?:better|improves?)\b
action: remind
fields:
  reversible: yes
  evidence: claims without the run behind them
  detect: improvement words in the reply
examples:
  block: ["新方法显著提升了收益"]
  pass: ["收益见 runs/2026-11-28/summary.json"]
---

A claim of improvement should name the result file or run it comes from, and the period it was measured on.
