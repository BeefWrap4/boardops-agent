#!/usr/bin/env bash
set -euo pipefail

# Public Cloud Run deployment is temporarily PAUSED.
if [[ "${ALLOW_CLOUDRUN_DEPLOY:-false}" != "true" ]]; then
  echo "ERROR: Public Cloud Run deployment is currently PAUSED for security hardening." >&2
  echo "Rotate secrets in GCP Secret Manager and pass ALLOW_CLOUDRUN_DEPLOY=true with GOOGLE_CLOUD_PROJECT to deploy privately." >&2
  exit 1
fi

PROJECT_ID="${GOOGLE_CLOUD_PROJECT:?GOOGLE_CLOUD_PROJECT must be set}"
REGION="${CLOUDRUN_REGION:-us-central1}"
SERVICE_NAME="${CLOUDRUN_SERVICE_NAME:-boardops-agent}"

echo ">>> [1/2] Preparing Dockerfile.cloudrun (with automatic restore on exit)..."
BACKUP_DOCKERFILE="$(mktemp)"
cp Dockerfile "${BACKUP_DOCKERFILE}"
trap 'mv -f "${BACKUP_DOCKERFILE}" Dockerfile' EXIT
cp Dockerfile.cloudrun Dockerfile

echo ">>> [2/2] Deploying ${SERVICE_NAME} to Cloud Run (${REGION}, authenticated + Secret Manager)..."
gcloud run deploy "${SERVICE_NAME}" \
  --project="${PROJECT_ID}" \
  --source . \
  --region "${REGION}" \
  --no-allow-unauthenticated \
  --memory 1Gi \
  --cpu 1 \
  --min-instances 0 \
  --max-instances 1 \
  --concurrency 20 \
  --timeout 120 \
  --set-env-vars "DEMO_MODE=false,AUTH_MODE=required,TRUST_MANAGED_PROXY=true,SANDBOX_BACKEND=ast,WORKSPACE_SANDBOX_DIR=/tmp/boardops_workspaces,DEFAULT_LLM_PROVIDER=gemini,BOOTSTRAP_ADMIN_USERNAME=admin" \
  --set-secrets "GEMINI_API_KEY=boardops-gemini-api-key:latest,JWT_SECRET=boardops-jwt-secret:latest,SECRET_ENCRYPTION_KEY=boardops-secret-enc-key:latest,MCP_APPROVAL_SECRET=boardops-mcp-approval-secret:latest,BOOTSTRAP_ADMIN_PASSWORD=boardops-bootstrap-admin-password:latest" \
  --quiet
