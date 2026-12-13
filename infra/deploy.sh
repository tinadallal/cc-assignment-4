#!/usr/bin/env bash
# Provision and deploy the whole pipeline. Keyless throughout: the storage account refuses
# shared keys, Cosmos DB and the AI resource have local (key) auth disabled, and the
# Function App reaches all three with its system-assigned managed identity.
#
#   OWNER=tinadallal ./infra/deploy.sh          # from the repository root
#
# Re-runnable: every step either creates or confirms. Writes the names it chose to
# infra/.env.deployed (git-ignored; names only, no secrets) for teardown and tools/.
set -euo pipefail
cd "$(dirname "$0")/.."

: "${OWNER:?set OWNER, e.g. OWNER=tinadallal}"
REGION=${REGION:-francecentral}            # storage, Cosmos DB, Functions
AI_REGION=${AI_REGION:-$REGION}            # where the model is offered to the subscription
MODEL=${MODEL:-gpt-4.1-mini}
MODEL_VERSION=${MODEL_VERSION:-2025-04-14}
MODEL_SKU=${MODEL_SKU:-GlobalStandard}
TPM_THOUSANDS=${TPM_THOUSANDS:-1}          # capacity 1 = 1,000 tokens/min: deliberately tiny
RG=${RG:-rg-cc-a4-$OWNER}

SUB=$(az account show --query id -o tsv)
SUFFIX=${SUFFIX:-$(printf '%s' "$SUB$RG" | shasum | cut -c1-6)}   # stable per subscription+RG
ST=stcca4$SUFFIX
COSMOS=cosmos-cc-a4-$SUFFIX
AI=ai-cc-a4-$SUFFIX
APP=func-cc-a4-$SUFFIX
DEPLOYMENT=triage
ME=$(az ad signed-in-user show --query id -o tsv)
TAGS="course=cloud-computing assignment=4 owner=$OWNER"

step() { printf '\n==> %s\n' "$*"; }

step "resource group $RG ($REGION)"
az group create -n "$RG" -l "$REGION" --tags $TAGS -o none

step "storage account $ST - Hot tier, shared keys off, no public blobs"
az storage account create -g "$RG" -n "$ST" -l "$REGION" --sku Standard_LRS --kind StorageV2 \
  --access-tier Hot --allow-shared-key-access false --allow-blob-public-access false \
  --min-tls-version TLS1_2 --tags $TAGS -o none
ST_ID=$(az storage account show -g "$RG" -n "$ST" --query id -o tsv)
# You, too, need a data role: Owner has no dataActions (Session 12).
az role assignment create --assignee-object-id "$ME" --assignee-principal-type User \
  --role "Storage Blob Data Contributor" --scope "$ST_ID" -o none 2>/dev/null || true
az storage account management-policy create -g "$RG" --account-name "$ST" \
  --policy @infra/lifecycle.json -o none
# Containers: incoming/ for documents, app-package/ for the Function App's deployment
# package. Created with your login; retried while your new data role propagates.
for C in incoming app-package; do
  for i in 1 2 3 4 5 6 7 8; do
    az storage container create --account-name "$ST" -n "$C" --auth-mode login -o none \
      --only-show-errors 2>/dev/null && break
    echo "waiting for the Storage Blob Data Contributor role to propagate..."; sleep 20
  done
done

step "Cosmos DB $COSMOS - serverless, Entra ID only"
if ! az cosmosdb show -g "$RG" -n "$COSMOS" -o none 2>/dev/null; then
  az cosmosdb create -g "$RG" -n "$COSMOS" --locations regionName="$REGION" \
    --capabilities EnableServerless --disable-local-auth true --tags $TAGS -o none
fi
az cosmosdb sql database create -g "$RG" -a "$COSMOS" -n support -o none 2>/dev/null || true
az cosmosdb sql container create -g "$RG" -a "$COSMOS" -d support -n tickets \
  --partition-key-path /customerId --idx @infra/cosmos-index.json -o none 2>/dev/null || true
az cosmosdb sql role assignment create -g "$RG" -a "$COSMOS" --scope "/" \
  --role-definition-name "Cosmos DB Built-in Data Contributor" --principal-id "$ME" \
  -o none 2>/dev/null || true
COSMOS_ENDPOINT=$(az cosmosdb show -g "$RG" -n "$COSMOS" --query documentEndpoint -o tsv)

step "Azure AI Foundry resource $AI ($AI_REGION) + $MODEL deployment at ${TPM_THOUSANDS}K TPM"
if ! az cognitiveservices account show -g "$RG" -n "$AI" -o none 2>/dev/null; then
  az cognitiveservices account create -g "$RG" -n "$AI" -l "$AI_REGION" --kind AIServices \
    --sku S0 --custom-domain "$AI" --tags $TAGS --yes -o none
fi
az resource update --ids "$(az cognitiveservices account show -g "$RG" -n "$AI" --query id -o tsv)" \
  --set properties.disableLocalAuth=true -o none                      # keys off
az cognitiveservices account deployment create -g "$RG" -n "$AI" --deployment-name "$DEPLOYMENT" \
  --model-name "$MODEL" --model-version "$MODEL_VERSION" --model-format OpenAI \
  --sku-name "$MODEL_SKU" --sku-capacity "$TPM_THOUSANDS" -o none
AI_ENDPOINT=$(az cognitiveservices account show -g "$RG" -n "$AI" --query properties.endpoint -o tsv)
AI_ID=$(az cognitiveservices account show -g "$RG" -n "$AI" --query id -o tsv)

step "Function App $APP - Flex Consumption, Python 3.12, system-assigned identity"
if ! az functionapp show -g "$RG" -n "$APP" -o none 2>/dev/null; then
  # The deployment package store must use the identity *from creation*: switching it
  # afterwards (az functionapp deployment config set) left the deploy service still trying
  # the account key, which this storage account refuses.
  az functionapp create -g "$RG" -n "$APP" --storage-account "$ST" \
    --flexconsumption-location "$REGION" --runtime python --runtime-version 3.12 \
    --instance-memory 2048 --disable-app-insights --tags $TAGS \
    --deployment-storage-name "$ST" --deployment-storage-container-name app-package \
    --deployment-storage-auth-type SystemAssignedIdentity -o none
fi
PRINCIPAL=$(az functionapp identity assign -g "$RG" -n "$APP" --query principalId -o tsv)

step "data-plane roles for the app's identity (no keys anywhere)"
for ROLE in "Storage Blob Data Owner" "Storage Queue Data Contributor" \
            "Storage Table Data Contributor"; do
  az role assignment create --assignee-object-id "$PRINCIPAL" \
    --assignee-principal-type ServicePrincipal --role "$ROLE" --scope "$ST_ID" -o none
done
az role assignment create --assignee-object-id "$PRINCIPAL" \
  --assignee-principal-type ServicePrincipal --role "Cognitive Services OpenAI User" \
  --scope "$AI_ID" -o none
az cosmosdb sql role assignment create -g "$RG" -a "$COSMOS" --scope "/" \
  --role-definition-name "Cosmos DB Built-in Data Contributor" --principal-id "$PRINCIPAL" \
  -o none 2>/dev/null || true

step "app settings - endpoints and names only; host storage switched to the identity"
az functionapp config appsettings set -g "$RG" -n "$APP" -o none --settings \
  AzureWebJobsStorage__accountName="$ST" \
  AzureWebJobsStorage__credential=managedidentity \
  DataStorage__blobServiceUri="https://$ST.blob.core.windows.net" \
  DataStorage__queueServiceUri="https://$ST.queue.core.windows.net" \
  INCOMING_CONTAINER=incoming \
  COSMOS_ENDPOINT="$COSMOS_ENDPOINT" COSMOS_DATABASE=support COSMOS_CONTAINER=tickets \
  AI_ENDPOINT="$AI_ENDPOINT" AI_DEPLOYMENT="$DEPLOYMENT" AI_TIMEOUT_S=20 AI_MAX_ATTEMPTS=4 \
  AI_RETRY_SCHEDULE="0 */5 * * * *" AI_RETRY_BATCH=20
# The create command wrote key-based connection strings; they are now redundant - remove them.
az functionapp config appsettings delete -g "$RG" -n "$APP" \
  --setting-names AzureWebJobsStorage DEPLOYMENT_STORAGE_CONNECTION_STRING -o none 2>/dev/null || true
echo "waiting 60 s for the new role assignments to propagate"; sleep 60

step "publish code (remote build on Linux)"
for i in 1 2 3 4 5; do
  func azure functionapp publish "$APP" --python && break
  echo "publish failed (app not visible yet?) - retrying in 30 s"; sleep 30
done

step "Event Grid: BlobCreated on incoming/ -> ingest"
az provider register -n Microsoft.EventGrid --wait
for i in 1 2 3 4 5 6; do
  KEY=$(az functionapp keys list -g "$RG" -n "$APP" --query systemKeys.blobs_extension -o tsv)
  [ -n "$KEY" ] && break; echo "waiting for the blobs_extension key..."; sleep 20
done
az eventgrid event-subscription create --name incoming-tickets --source-resource-id "$ST_ID" \
  --endpoint "https://$APP.azurewebsites.net/runtime/webhooks/blobs?functionName=Host.Functions.ingest&code=$KEY" \
  --included-event-types Microsoft.Storage.BlobCreated \
  --subject-begins-with /blobServices/default/containers/incoming/ -o none

cat > infra/.env.deployed <<EOF
RG=$RG
ST=$ST
COSMOS=$COSMOS
COSMOS_ENDPOINT=$COSMOS_ENDPOINT
AI=$AI
AI_ENDPOINT=$AI_ENDPOINT
AI_DEPLOYMENT=$DEPLOYMENT
APP=$APP
EOF
step "done - names written to infra/.env.deployed"
cat infra/.env.deployed
