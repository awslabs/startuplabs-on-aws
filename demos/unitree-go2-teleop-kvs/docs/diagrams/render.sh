#!/usr/bin/env bash
# Render the sequence and flow diagrams to PNG. Needs PlantUML (brew install plantuml) and internet for the icons.
set -euo pipefail
cd "$(dirname "$0")"
for f in seq-*.puml flow-*.puml; do
  plantuml -tpng "$f"
done
