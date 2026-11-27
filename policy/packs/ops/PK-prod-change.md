---
name: PK-prod-change
description: Production changes run only from the seat that holds the ops permission; hand 
metadata:
  type: rule
when:
  event: shell
  pattern: \b(?:kubectl\s+(?:apply|delete|scale|rollout)|terraform\s+(?:apply|destroy)|helm\s+(?:install|upgrade|uninstall)|systemctl\s+(?:stop|restart|disable))\b
action: block
fields:
  reversible: "no: production changes reach users"
  evidence: changes made from the wrong session
  detect: deploy and service commands
examples:
  block: ["kubectl apply -f deploy.yaml", "terraform apply"]
  pass: ["kubectl get pods", "terraform plan"]
permission: ops
---

Production changes run only from the seat that holds the ops permission; hand it over with agent-kit propose --kind crossseat.
