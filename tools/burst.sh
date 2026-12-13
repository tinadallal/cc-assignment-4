#!/usr/bin/env bash
# Rate-limit test: upload N new tickets at once. At ~190 tokens per ticket, the 1K TPM
# deployment admits about 5 tickets a minute, so most of a burst of 30 gets HTTP 429.
#   tools/burst.sh 30
set -euo pipefail
cd "$(dirname "$0")/.."
source infra/.env.deployed
N=${1:-30}
DIR=$(mktemp -d)
python3 data/make_tickets.py --n "$N" --seed 99 --prefix B --out "$DIR" >/dev/null
rm -f "$DIR/bad.json"
az storage blob upload-batch --account-name "$ST" -d incoming -s "$DIR" --auth-mode login \
  --overwrite -o none --only-show-errors
echo "$(date -u +%T) uploaded $N tickets in one batch"
rm -rf "$DIR"
