---
name: PK-commit-secrets
description: Do not stage secrets (.env, keys, credentials). Add them to .gitignore; ask th
metadata:
  type: rule
when:
  event: shell
  pattern: \bgit\s+add\b[^;&|\n]*(?:\.env(?![\w.])|\.pem\b|\bid_(?:rsa|ed25519|ecdsa)(?![\w.])|credentials\.json|\.p12\b)
action: block
fields:
  reversible: "no: a pushed secret is leaked"
  evidence: secrets committed by mistake
  detect: git add of secret file names
examples:
  block: ["git add .env", "git add config/credentials.json"]
  pass: ["git add .env.example", "git add src/app.py"]
---

Do not stage secrets (.env, keys, credentials). Add them to .gitignore; ask the user if a file must be shared.
