---
name: PK-raw-data
description: "Raw data is read-only: write derived data elsewhere, so every result can be re"
metadata:
  type: rule
when:
  event: write
  paths: ["*/data/raw/*", "*/raw_data/*"]
action: block
fields:
  reversible: "no: originals are lost"
  evidence: cleaned files overwrote raw inputs
  detect: writes under data/raw
examples:
  block: ["/work/proj/data/raw/prices.csv"]
  pass: ["/work/proj/data/derived/prices.csv"]
---

Raw data is read-only: write derived data elsewhere, so every result can be reproduced from the originals.
