#!/usr/bin/env bash
# Call the query API with the function key (fetched at run time, never stored).
#   tools/query.sh "tickets?customer=c-0008"
#   tools/query.sh "tickets?category=billing&sentiment=negative"
#   tools/query.sh "tickets/c-0008/T-00001"
set -euo pipefail
cd "$(dirname "$0")/.."
source infra/.env.deployed
KEY=$(az functionapp keys list -g "$RG" -n "$APP" --query functionKeys.default -o tsv)
SEP=$([[ "$1" == *\?* ]] && echo "&" || echo "?")
curl -s -D /tmp/a4-headers -w "\n(HTTP %{http_code}, %{time_total}s)\n" \
  "https://$APP.azurewebsites.net/api/$1${SEP}code=$KEY"
grep -i x-request-charge /tmp/a4-headers || true
