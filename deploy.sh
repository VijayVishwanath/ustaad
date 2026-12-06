#!/usr/bin/env bash
# Deploy Ustaad to Cloud Run. Run it in Google Cloud Shell from the repository folder:
#   bash deploy.sh
# Another region or service name:  REGION=us-central1 SERVICE=ustaad bash deploy.sh
set -euo pipefail
cd "$(dirname "$0")"

REGION="${REGION:-asia-south1}"
SERVICE="${SERVICE:-ustaad}"

PROJECT="$(gcloud config get-value project 2>/dev/null || true)"
if [ -z "$PROJECT" ] || [ "$PROJECT" = "(unset)" ]; then
  echo "No Google Cloud project is selected in this shell. Your projects:"
  gcloud projects list --format="table(projectId,name)"
  read -r -p "Type the project ID to deploy into, then press Enter: " PROJECT
  gcloud config set project "$PROJECT"
fi
echo "Project: $PROJECT   Region: $REGION   Service: $SERVICE"

# The key is typed here, kept out of the repository and the image, and stored only as an
# environment variable of the Cloud Run service.
if [ -z "${GEMINI_API_KEY:-}" ]; then
  read -r -s -p "Paste your Gemini API key (nothing is shown while you paste), then press Enter: " GEMINI_API_KEY
  echo
fi
GEMINI_API_KEY="$(printf '%s' "$GEMINI_API_KEY" | tr -d '[:space:]')"
if [ -z "$GEMINI_API_KEY" ]; then
  echo "No key entered, so nothing was deployed."
  exit 1
fi

echo "Turning on Cloud Run, Cloud Build and Artifact Registry (about a minute the first time)..."
gcloud services enable run.googleapis.com cloudbuild.googleapis.com artifactregistry.googleapis.com

# --timeout 3600: a voice session is one long WebSocket request, so it may last up to an hour.
# --max-instances 1: the demo work-order store and the measurements live inside the one instance.
echo "Building and deploying (three to five minutes)..."
if ! gcloud run deploy "$SERVICE" --source . --region "$REGION" --allow-unauthenticated \
    --timeout 3600 --max-instances 1 --memory 1Gi \
    --set-env-vars "GEMINI_API_KEY=$GEMINI_API_KEY" --quiet; then
  NUMBER="$(gcloud projects describe "$PROJECT" --format='value(projectNumber)' 2>/dev/null || true)"
  cat <<EOF

The deploy did not finish. The usual causes:

1. The message says the default service account is missing required IAM permissions.
   Run this line, then "bash deploy.sh" again:
   gcloud projects add-iam-policy-binding $PROJECT --member=serviceAccount:$NUMBER-compute@developer.gserviceaccount.com --role=roles/run.builder

2. The message says billing is not enabled: link a billing account (or your credits) to project $PROJECT.

3. The region is not allowed for this project: REGION=us-central1 bash deploy.sh
EOF
  exit 1
fi

URL="$(gcloud run services describe "$SERVICE" --region "$REGION" --format='value(status.url)')"
CODE="$(curl -s -o /dev/null -w '%{http_code}' "$URL/api/health" || true)"
echo
echo "Ustaad is live at: $URL"
if [ "$CODE" = "200" ]; then
  echo "Health check passed ($URL/api/health)."
else
  echo "Health check returned HTTP $CODE. If it is 403, the project blocks public access; run:"
  echo "  gcloud run services update $SERVICE --region $REGION --no-invoker-iam-check"
fi
