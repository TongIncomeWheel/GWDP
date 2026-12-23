#!/usr/bin/env bash
# Puts the Garmin MCP server on Google Cloud Run. Run it in Google Cloud Shell. Safe to run again.
cd "$(dirname "${BASH_SOURCE[0]}")" || exit 1
# shellcheck source=lib.sh
source ./lib.sh

find_project
command -v docker >/dev/null || die "Docker was not found. Run this in Google Cloud Shell."

# ---- Look only. Nothing is changed until you type yes. ----
billing=$(gcloud billing projects describe "$PROJECT" --format='value(billingEnabled)' 2>/dev/null || echo unknown)
case ${billing,,} in
  true) ;;
  false) die "Billing is off for $PROJECT. This script never turns billing on. Do it yourself in the console, then run this again." ;;
  *) say "Note: could not check whether billing is on. Google will refuse a step below if it is off." ;;
esac

cat <<PLAN

Garmin MCP server
  Project:  $PROJECT (number $PROJECT_NUMBER)
  Region:   $REGION
  Address:  $BASE_URL

This will create, or update if it is already there:
  1. Google services switched on: Cloud Run, Artifact Registry, Secret Manager, Firestore, IAM
  2. Service account  $RUN_ACCOUNT, allowed to use only its own database and secrets
  3. Docker storage   $REPOSITORY, which keeps the newest 3 images
  4. Firestore database  $DATABASE, for encrypted sign-in records. No health data.
  5. Six secrets in Secret Manager, all named garmin-mcp-...
  6. Cloud Run service   $SERVICE: 0 to 1 instances, 1 CPU, 1 GB memory.
     It is reachable from the internet, but refuses anyone who is not on your email list.

This computer's Docker is also set up to send images to $REGION-docker.pkg.dev.
Google may charge for these. For one person's use it should be within or close to the free amounts,
but that is not a promise. Set a budget alert: https://console.cloud.google.com/billing/budgets

Address you will need for Google sign-in:
  $BASE_URL/auth/callback
PLAN
confirm yes "Create or update all of this in project $PROJECT?"

set -E
trap 'say ""; say "Something failed above. Read the message, fix it, and run ./deploy.sh again. That is safe."' ERR

step "Switching on Google services (can take a minute)"
gcloud services enable run.googleapis.com artifactregistry.googleapis.com secretmanager.googleapis.com \
  firestore.googleapis.com iam.googleapis.com

step "Service account"
# Google can need a minute after switching a service on, so each of these is tried more than once.
retry ensure account_exists "$RUN_EMAIL" \
  gcloud iam service-accounts create "$RUN_ACCOUNT" --display-name="Garmin MCP server"

step "Docker storage"
retry ensure repository_exists "" \
  gcloud artifacts repositories create "$REPOSITORY" --location="$REGION" --repository-format=docker \
    --description="Garmin MCP server images"
policy=$(mktemp)
cat >"$policy" <<'JSON'
[{"name": "keep-newest", "action": {"type": "Keep"}, "mostRecentVersions": {"keepCount": 3}},
 {"name": "delete-old", "action": {"type": "Delete"}, "condition": {"tagState": "any", "olderThan": "1d"}}]
JSON
gcloud artifacts repositories set-cleanup-policies "$REPOSITORY" --location="$REGION" --policy="$policy" \
  --no-dry-run >/dev/null || say "    Could not set the clean-up rule. Old images will stay until you delete them."
rm -f "$policy"

step "Firestore database"
retry ensure database_exists "" \
  gcloud firestore databases create --database="$DATABASE" --location="$REGION" --type=firestore-native
retry gcloud projects add-iam-policy-binding "$PROJECT" --member="serviceAccount:$RUN_EMAIL" \
  --role=roles/datastore.user --condition="$DB_CONDITION" --format=none
gcloud firestore fields ttls update expires_at --collection-group=oauth-state --enable-ttl \
  --database="$DATABASE" --async --format=none ||
  say "    Could not set automatic clean-up of old sign-in records. The server works without it."

step "Secrets"
for name in "${SECRETS[@]}"; do
  retry ensure secret_exists "$name" \
    gcloud secrets create "$name" --replication-policy=user-managed --locations="$REGION" --format=none
  retry gcloud secrets add-iam-policy-binding "$name" --member="serviceAccount:$RUN_EMAIL" \
    --role=roles/secretmanager.secretAccessor --format=none
done

# These two are made here, once, and never shown. Changing them would sign everybody out.
for name in garmin-mcp-jwt-key garmin-mcp-storage-key; do
  secret_has_value "$name" || openssl rand -base64 48 | tr -d '\n' | save_secret "$name"
done

ask_secret() { # ask_secret NAME LABEL PATTERN HINT [visible]
  local value="" keep=""
  secret_has_value "$1" && keep=" (press Enter to keep the saved one)"
  while true; do
    printf '%s%s: ' "$2" "$keep"
    if [[ ${5:-} == visible ]]; then
      read -r value || true
    else
      read -rs value || die "No value was given for: $2"
      printf '\n'
    fi
    value=${value//[[:space:]]/}
    if [[ -z $value && -n $keep ]]; then
      say "    Kept."
      return
    fi
    if [[ $value =~ $3 ]]; then
      printf '%s' "$value" | save_secret "$1"
      say "    Saved in Secret Manager."
      return
    fi
    [[ -t 0 ]] || die "Not accepted: $2. $4"
    say "    Not accepted. $4"
  done
}

if ! secret_has_value garmin-mcp-google-client-id || ! secret_has_value garmin-mcp-google-client-secret; then
  cat <<STEPS

Now make the Google sign-in. Keep this window open and do this in a new browser tab.

  1. Open  https://console.cloud.google.com/auth/overview?project=$PROJECT
  2. If it says "Get started": any app name, your own email as the support email,
     Audience = External, your own email as the contact. Create.
     Leave it in "Testing". Do not publish it.
  3. Open "Audience". Under "Test users", add your own Google email address.
  4. Open "Clients". Create client. Application type = Web application.
  5. Under "Authorized redirect URIs" (not "JavaScript origins"), add exactly:

       $BASE_URL/auth/callback

  6. Create. Copy the client ID and the client secret now. Google shows the secret only once.

STEPS
  printf 'Press Enter when you have both. '
  read -r _ || true
fi

say ""
say "What you type or paste for secrets stays hidden. That is normal."
ask_secret garmin-mcp-google-client-id "Google client ID" \
  '^[0-9A-Za-z_-]+\.apps\.googleusercontent\.com$' "It ends in .apps.googleusercontent.com" visible
ask_secret garmin-mcp-google-client-secret "Google client secret" '^[[:graph:]]{10,}$' "It looks too short."
ask_secret garmin-mcp-garmin-key "Garmin Personal API key" '^[[:graph:]]{8,}$' "It looks too short."
ask_secret garmin-mcp-allowed-emails "Google email that may use this server (commas between several)" \
  '^[^@,*]+@[^@,*]+\.[^@,*]+(,[^@,*]+@[^@,*]+\.[^@,*]+)*$' "It must be a plain email address." visible

step "Building the image (a few minutes the first time)"
registry="$REGION-docker.pkg.dev"
image="$registry/$PROJECT/$REPOSITORY/server"
tag=$(date -u +%Y%m%d-%H%M%S)
gcloud auth configure-docker "$registry" --quiet
# One plain image per build, so that "keep the newest 3" means 3 builds.
export BUILDX_NO_DEFAULT_ATTESTATIONS=1
docker build --platform=linux/amd64 --tag "$image:$tag" .
docker push "$image:$tag"

step "Starting the service"
# "update" and not "set", so that settings you added yourself stay as they are.
gcloud run deploy "$SERVICE" --image="$image:$tag" --region="$REGION" \
  --service-account="$RUN_EMAIL" --allow-unauthenticated --ingress=all \
  --min-instances=0 --max-instances=1 --cpu=1 --memory=1Gi --concurrency=20 --timeout=300 \
  --update-env-vars="BASE_URL=$BASE_URL,FIRESTORE_PROJECT=$PROJECT,FIRESTORE_DATABASE=$DATABASE" \
  --update-secrets="GARMIN_API_KEY=garmin-mcp-garmin-key:latest,GOOGLE_CLIENT_ID=garmin-mcp-google-client-id:latest,GOOGLE_CLIENT_SECRET=garmin-mcp-google-client-secret:latest,JWT_SIGNING_KEY=garmin-mcp-jwt-key:latest,STORAGE_ENCRYPTION_KEY=garmin-mcp-storage-key:latest,ALLOWED_EMAILS=garmin-mcp-allowed-emails:latest"

step "Checking"
status_of() { curl -s -o /dev/null -w '%{http_code}' --max-time 30 "$@" || true; }
healthy() { [[ $(status_of "$BASE_URL/health") == 200 ]]; }
retry healthy || die "The service is deployed but $BASE_URL/health does not answer. If your organisation blocks public services, Google said so above."
refused=$(status_of -X POST -H 'Content-Type: application/json' -d '{}' "$BASE_URL/mcp")
[[ $refused == 401 ]] || die "Expected /mcp to refuse a request without sign-in (401), but got $refused. Run ./teardown.sh or look into it before using this."

cat <<DONE

Deployed. It answers, and it refuses requests without sign-in.

  Address to give Gemini or Claude:   $BASE_URL/mcp
  Redirect address in Google sign-in: $BASE_URL/auth/callback

Next: ./smoke_test.sh
DONE
