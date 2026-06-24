#!/usr/bin/env bash
# Deploy the CAM Engine Standalone web app to Cloud Run.
#
# Usage:
#   bash deploy.sh <AGENT_RESOURCE_NAME>
#
# Example:
#   bash deploy.sh "projects/655531164802/locations/us-central1/reasoningEngines/1234567890"
#
# Prerequisites:
#   - gcloud CLI authenticated  (gcloud auth login / application-default login)
#   - Docker available locally  (or use --use-kaniko to build in the cloud)
#   - The project's Cloud Build API and Cloud Run API must be enabled.
#
# Service account requirements (run once if needed):
#   gcloud projects add-iam-policy-binding house-atreides \
#     --member="serviceAccount:$(gcloud run services describe cam-engine-standalone \
#         --region us-central1 --format='value(spec.template.spec.serviceAccountName)')" \
#     --role="roles/storage.objectAdmin"
#   gcloud projects add-iam-policy-binding house-atreides \
#     --member="serviceAccount:<SA_EMAIL>" \
#     --role="roles/aiplatform.user"

set -euo pipefail

AGENT_RESOURCE_NAME="${1:-}"
if [[ -z "$AGENT_RESOURCE_NAME" ]]; then
  echo "ERROR: AGENT_RESOURCE_NAME argument is required."
  echo "Usage: bash deploy.sh <AGENT_RESOURCE_NAME>"
  exit 1
fi

PROJECT_ID="house-atreides"
REGION="us-central1"
SERVICE_NAME="cam-engine-standalone"
IMAGE="gcr.io/${PROJECT_ID}/${SERVICE_NAME}"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

echo ""
echo "══════════════════════════════════════════════════════════"
echo "  Cymbal Bank CAM Engine — Cloud Run Deployment"
echo "══════════════════════════════════════════════════════════"
echo "  Project       : ${PROJECT_ID}"
echo "  Region        : ${REGION}"
echo "  Service       : ${SERVICE_NAME}"
echo "  Image         : ${IMAGE}"
echo "  Agent resource: ${AGENT_RESOURCE_NAME}"
echo ""

# ── 1. Build and push the container image ──────────────────────
# Try Cloud Build first; fall back to local Docker build + push.
echo "▶ Building container image..."
if gcloud builds submit --tag "${IMAGE}" --project "${PROJECT_ID}" "${SCRIPT_DIR}" 2>/dev/null; then
  echo "▶ Built via Cloud Build and pushed: ${IMAGE}"
else
  echo "  Cloud Build unavailable — building locally with Docker..."
  docker build -t "${IMAGE}" "${SCRIPT_DIR}"
  gcloud auth configure-docker gcr.io --quiet
  docker push "${IMAGE}"
  echo "▶ Built locally and pushed: ${IMAGE}"
fi

# ── 2. Deploy to Cloud Run ─────────────────────────────────────
echo ""
echo "▶ Deploying to Cloud Run..."
gcloud run deploy "${SERVICE_NAME}" \
  --image "${IMAGE}" \
  --platform managed \
  --region "${REGION}" \
  --project "${PROJECT_ID}" \
  --allow-unauthenticated \
  --memory 2Gi \
  --cpu 2 \
  --timeout 3600 \
  --max-instances 5 \
  --set-env-vars "\
GCP_PROJECT=${PROJECT_ID},\
GCP_LOCATION=${REGION},\
AGENT_RESOURCE_NAME=${AGENT_RESOURCE_NAME},\
UPLOAD_BUCKET=house-atreides-output,\
OUTPUT_BUCKET=house-atreides-output"

# ── 3. Print the service URL ───────────────────────────────────
echo ""
SERVICE_URL=$(gcloud run services describe "${SERVICE_NAME}" \
  --region "${REGION}" \
  --project "${PROJECT_ID}" \
  --format "value(status.url)")

echo "══════════════════════════════════════════════════════════"
echo "  Deployment complete!"
echo ""
echo "  Web app URL : ${SERVICE_URL}"
echo ""
echo "  If this is the first deploy, grant the Cloud Run service"
echo "  account storage and AI Platform access:"
echo ""
SA=$(gcloud run services describe "${SERVICE_NAME}" \
  --region "${REGION}" \
  --project "${PROJECT_ID}" \
  --format "value(spec.template.spec.serviceAccountName)" 2>/dev/null || echo "<service-account>@${PROJECT_ID}.iam.gserviceaccount.com")
echo "    gcloud projects add-iam-policy-binding ${PROJECT_ID} \\"
echo "      --member=\"serviceAccount:${SA}\" \\"
echo "      --role=\"roles/storage.objectAdmin\""
echo ""
echo "    gcloud projects add-iam-policy-binding ${PROJECT_ID} \\"
echo "      --member=\"serviceAccount:${SA}\" \\"
echo "      --role=\"roles/aiplatform.user\""
echo "══════════════════════════════════════════════════════════"
