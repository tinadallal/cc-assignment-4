#!/usr/bin/env bash
# Upload ticket documents into incoming/ with your Entra ID login (the account refuses keys).
#   tools/upload.sh data/tickets/T-00001.json [more files...]
set -euo pipefail
cd "$(dirname "$0")/.."
source infra/.env.deployed
for f in "$@"; do
  az storage blob upload --account-name "$ST" -c incoming -f "$f" -n "$(basename "$f")" \
    --auth-mode login --overwrite -o none --only-show-errors
  echo "$(date -u +%T) uploaded $(basename "$f")"
done
