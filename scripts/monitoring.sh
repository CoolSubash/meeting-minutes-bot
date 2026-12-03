#!/bin/bash
# Creates (or updates) the monitoring for the app:
#   - action group "cs345-alerts" that emails the signed-in Azure account
#   - G7 metric alert "low-stt-confidence": avg stt_confidence < 0.80 over 15 min (about $0.10/month)
#   - metric alert "server-errors": more than 3 failed requests in 15 min (about $0.10/month)
#   - availability (uptime) test "site-up": GET /version every 15 min from one location
#     (about $0.0012 per run, roughly $3.50/month) + alert "site-down" (about $0.10/month)
#   - Azure Monitor workbook "Meeting Minutes Bot — operations" from infra/monitoring-workbook.json (free)
# Usage: ./scripts/monitoring.sh [alert-email]
set -euo pipefail

RG="cs345-speech-rg"
INSIGHTS="cs345-insights"
EMAIL="${1:-$(az account show --query user.name --output tsv)}"
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
# Fixed GUID so rerunning updates the same workbook instead of creating another.
WORKBOOK_ID="6b1f3c2e-8d4a-4f6e-9a51-3c2d7e8f9a10"

AI_ID=$(az monitor app-insights component show -g "$RG" -a "$INSIGHTS" --query id --output tsv)
LOCATION=$(az monitor app-insights component show -g "$RG" -a "$INSIGHTS" --query location --output tsv)

az monitor action-group create -g "$RG" -n cs345-alerts --short-name cs345alert \
  --action email owner "$EMAIL" --output none
AG_ID=$(az monitor action-group show -g "$RG" -n cs345-alerts --query id --output tsv)

if az monitor metrics alert show -g "$RG" -n low-stt-confidence --output none 2>/dev/null; then
  az monitor metrics alert update -g "$RG" -n low-stt-confidence --enabled true --output none
else
  az monitor metrics alert create -g "$RG" -n low-stt-confidence --scopes "$AI_ID" \
    --condition "avg azure.applicationinsights.stt_confidence < 0.8" \
    --window-size 15m --evaluation-frequency 5m --severity 2 \
    --description "G7: average Azure Speech confidence below 0.80 over 15 minutes" \
    --action "$AG_ID" --output none
fi

# A metric alert is created once; reruns only make sure it is enabled.
ensure_alert() {  # name condition description
  if az monitor metrics alert show -g "$RG" -n "$1" --output none 2>/dev/null; then
    az monitor metrics alert update -g "$RG" -n "$1" --enabled true --output none
  else
    az monitor metrics alert create -g "$RG" -n "$1" --scopes "$AI_ID" --condition "$2" \
      --window-size 15m --evaluation-frequency 5m --severity 1 --description "$3" \
      --action "$AG_ID" --output none
  fi
}
ensure_alert server-errors "count requests/failed > 3" "More than 3 failed requests in 15 minutes"

APP_URL="https://$(az webapp list -g "$RG" --query "[0].defaultHostName" --output tsv)"
if ! az monitor app-insights web-test show -g "$RG" -n site-up --output none 2>/dev/null; then
  az monitor app-insights web-test create -g "$RG" -n site-up --location "$LOCATION" \
    --defined-web-test-name site-up --web-test-kind standard --enabled true --frequency 900 \
    --timeout 30 --retry-enabled true --ssl-check true --locations Id="us-il-ch1-azr" \
    --request-url "$APP_URL/version" --http-verb GET --expected-status-code 200 \
    --tags "hidden-link:$AI_ID=Resource" --output none
fi
ensure_alert site-down "avg availabilityResults/availabilityPercentage < 100" "The site did not answer the uptime check"

python3 - "$ROOT/infra/monitoring-workbook.json" "$AI_ID" "$LOCATION" "$WORKBOOK_ID" > "$ROOT/.workbook-body.json" <<'PY'
import json, sys
path, source_id, location, _ = sys.argv[1:]
content = json.load(open(path))
content["fallbackResourceIds"] = [source_id]
print(json.dumps({"location": location, "kind": "shared", "properties": {
    "displayName": "Meeting Minutes Bot — operations", "category": "workbook",
    "sourceId": source_id, "serializedData": json.dumps(content), "version": "Notebook/1.0"}}))
PY
SUB=$(az account show --query id --output tsv)
az rest --method put \
  --url "https://management.azure.com/subscriptions/$SUB/resourceGroups/$RG/providers/Microsoft.Insights/workbooks/$WORKBOOK_ID?api-version=2022-04-01" \
  --body @"$ROOT/.workbook-body.json" --output none
rm -f "$ROOT/.workbook-body.json"

echo "Alerts low-stt-confidence, server-errors and site-down email $EMAIL."
echo "Uptime check site-up pings $APP_URL/version every 15 minutes."
echo "Workbook: Azure Portal > $INSIGHTS > Workbooks > Meeting Minutes Bot — operations"
