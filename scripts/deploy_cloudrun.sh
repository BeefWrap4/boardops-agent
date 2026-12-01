#!/usr/bin/env bash
set -euo pipefail

PROJECT_ID="${GOOGLE_CLOUD_PROJECT:-gen-lang-client-0079435329}"
REGION="us-central1"
SERVICE_NAME="boardops-agent"
KEY_RESOURCE="projects/996595544232/locations/global/keys/b9e7c954-88de-442c-a179-b01d0b8246fc"

echo ">>> [1/3] Cloning latest BeefWrap4/boardops-agent..."
rm -rf ~/boardops-agent-deploy
git clone --depth 1 https://github.com/BeefWrap4/boardops-agent.git ~/boardops-agent-deploy
cd ~/boardops-agent-deploy
cp Dockerfile.cloudrun Dockerfile

echo ">>> [2/3] Fetching project Gemini API Key..."
GKEY="$(gcloud services api-keys get-key-string "${KEY_RESOURCE}" --project="${PROJECT_ID}" --format='value(keyString)')"

echo ">>> [3/3] Deploying ${SERVICE_NAME} to Cloud Run (${REGION}, scale-to-zero)..."
gcloud run deploy "${SERVICE_NAME}" \
  --project="${PROJECT_ID}" \
  --source . \
  --region "${REGION}" \
  --allow-unauthenticated \
  --memory 1Gi \
  --cpu 1 \
  --min-instances 0 \
  --max-instances 2 \
  --concurrency 20 \
  --timeout 120 \
  --set-env-vars "DEMO_MODE=true,AUTH_MODE=demo_impersonate,DEFAULT_LLM_PROVIDER=gemini,GEMINI_API_KEY=${GKEY}" \
  --quiet

URL="$(gcloud run services describe "${SERVICE_NAME}" --project="${PROJECT_ID}" --region="${REGION}" --format='value(status.url)')"
echo "=== DEPLOYED LIVE DEMO URL: ${URL} ==="
curl -sS "${URL}/health"; echo ""
curl -sS "${URL}/auth/me" | head -c 300; echo ""
curl -sS "${URL}/plugins" | head -c 350; echo ""
curl -sS -o /dev/null -w "GET / -> HTTP %{http_code}\n" "${URL}/"
curl -sS -o /dev/null -w "GET /admin -> HTTP %{http_code}\n" "${URL}/admin"
