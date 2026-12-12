#!/usr/bin/env bash
# Delete everything. AI deployments and databases keep costing money after you stop looking.
set -euo pipefail
cd "$(dirname "$0")/.."
source infra/.env.deployed
az group delete -n "$RG" --yes --no-wait
echo "deleting $RG"; az group list --query "[].name" -o tsv
