#!/usr/bin/env bash
# Deploy Ustaad to Cloud Run. Run it in Google Cloud Shell from the repository folder:
#   bash deploy.sh
# If the build is refused because the project's build account has no rights, run it once with:
#   bash deploy.sh --grant-build-permissions
# Another region or service name:  REGION=us-central1 SERVICE=ustaad bash deploy.sh
set -euo pipefail
cd "$(dirname "$0")"

REGION="${REGION:-asia-south1}"
SERVICE="${SERVICE:-ustaad}"
GRANT=0
for ARG in "$@"; do
  case "$ARG" in
    --grant-build-permissions) GRANT=1 ;;
    *) echo "Unknown option: $ARG"; exit 2 ;;
  esac
done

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

# Cloud Build runs the container build as the project's default build account. In some projects (the ones
# AI Studio creates, for example) that account starts with no rights and the build is refused.
NUMBER="$(gcloud projects describe "$PROJECT" --format='value(projectNumber)')"
BUILD_SA="$(gcloud builds get-default-service-account --format='value(serviceAccountEmail)' 2>/dev/null | sed 's|.*/||' || true)"
case "$BUILD_SA" in
  *@*.gserviceaccount.com) ;;
  *) BUILD_SA="$NUMBER-compute@developer.gserviceaccount.com" ;;
esac
if [ "$GRANT" = 1 ]; then
  echo "Giving the build account $BUILD_SA the roles Cloud Run Builder and Service Usage Consumer..."
  for ROLE in roles/run.builder roles/serviceusage.serviceUsageConsumer; do
    gcloud projects add-iam-policy-binding "$PROJECT" --member="serviceAccount:$BUILD_SA" --role="$ROLE" \
      --condition=None --quiet >/dev/null
  done
  echo "Done. Waiting 20 seconds for the new rights to take effect..."
  sleep 20
fi

LOG="$(mktemp)"
trap 'rm -f "$LOG"' EXIT

# --timeout 3600: a voice session is one long WebSocket request, so it may last up to an hour.
# --max-instances 1: the demo work-order store and the measurements live inside the one instance.
deploy() {
  gcloud run deploy "$SERVICE" --source . --region "$REGION" --allow-unauthenticated \
    --timeout 3600 --max-instances 1 --memory 1Gi \
    --set-env-vars "GEMINI_API_KEY=$GEMINI_API_KEY" --quiet 2>&1 | tee "$LOG"
}

echo "Building and deploying (three to five minutes)..."
ATTEMPT=1
until deploy; do
  if grep -qiE 'missing required IAM permissions|permission_denied' "$LOG"; then
    if [ "$GRANT" = 1 ] && [ "$ATTEMPT" -lt 5 ]; then
      ATTEMPT=$((ATTEMPT + 1))
      echo
      echo "The new rights have not reached the build service yet. Waiting 30 seconds, then attempt $ATTEMPT of 5..."
      sleep 30
      continue
    fi
    if [ "$GRANT" = 1 ]; then
      echo
      echo "The build is still refused after $ATTEMPT attempts. The message above has the details."
    else
      cat <<EOF

The build account $BUILD_SA is not allowed to build in project $PROJECT.
This gives it the roles Cloud Run Builder and Service Usage Consumer and deploys again:
  bash deploy.sh --grant-build-permissions
EOF
    fi
    exit 1
  fi
  cat <<EOF

The deploy did not finish. The usual causes:
1. Billing is not enabled: link a billing account (or your credits) to project $PROJECT.
2. The region is not allowed for this project: REGION=us-central1 bash deploy.sh
EOF
  exit 1
done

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
