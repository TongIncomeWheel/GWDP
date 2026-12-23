# Shared by deploy.sh, smoke_test.sh, teardown.sh and enable_sync.sh. Not run on its own.
# shellcheck shell=bash
# shellcheck disable=SC2034  # the names below are used by the scripts that read this file

set -euo pipefail
set +x # never echo commands: some handle secrets

SERVICE=garmin-mcp
REGION=${REGION:-asia-southeast1} # Singapore
DATABASE=garmin-mcp
REPOSITORY=garmin-mcp
RUN_ACCOUNT=garmin-mcp-run
SCHEDULER_ACCOUNT=garmin-mcp-scheduler
SCHEDULER_JOB=garmin-mcp-sync
CHECK_JOB=garmin-mcp-check
SECRETS=(garmin-mcp-garmin-key garmin-mcp-google-client-id garmin-mcp-google-client-secret
  garmin-mcp-jwt-key garmin-mcp-storage-key garmin-mcp-allowed-emails)

# gcloud must fail instead of quietly answering its own questions or switching services on.
export CLOUDSDK_CORE_DISABLE_PROMPTS=1
export CLOUDSDK_CORE_SHOULD_PROMPT_TO_ENABLE_API=false

say() { printf '%s\n' "$*"; }
step() { printf '\n==> %s\n' "$*"; }
die() {
  printf '\nSTOPPED: %s\n' "$*" >&2
  exit 1
}

# New accounts and permissions can take a minute to be known everywhere at Google.
retry() {
  local try
  for try in 1 2 3 4 5 6; do
    if "$@"; then return 0; fi
    [[ $try -eq 6 ]] || {
      say "    Not ready yet. Trying again in ${RETRY_WAIT:-10} seconds."
      sleep "${RETRY_WAIT:-10}"
    }
  done
  return 1
}

# Finds the project and works out the address the service has, or will have.
find_project() {
  [[ $REGION =~ ^[a-z]+-[a-z]+[0-9]+$ ]] || die "REGION does not look like a Google region."
  command -v gcloud >/dev/null || die "gcloud was not found. Run this in Google Cloud Shell."
  PROJECT=${PROJECT:-$(gcloud config get-value project 2>/dev/null || true)}
  if [[ -z $PROJECT || $PROJECT == "(unset)" ]]; then
    die "No project is selected. Run: gcloud config set project YOUR_PROJECT_ID"
  fi
  export CLOUDSDK_CORE_PROJECT=$PROJECT
  PROJECT_NUMBER=$(gcloud projects describe "$PROJECT" --format='value(projectNumber)') ||
    die "Cannot read project $PROJECT. Check the project ID and the signed-in account."
  [[ $PROJECT_NUMBER =~ ^[0-9]+$ ]] || die "Google gave no project number for $PROJECT."
  BASE_URL="https://${SERVICE}-${PROJECT_NUMBER}.${REGION}.run.app"
  RUN_EMAIL="${RUN_ACCOUNT}@${PROJECT}.iam.gserviceaccount.com"
  SCHEDULER_EMAIL="${SCHEDULER_ACCOUNT}@${PROJECT}.iam.gserviceaccount.com"
  # Lets the service use its own database and no other one in the project.
  DB_CONDITION="expression=resource.name==\"projects/${PROJECT}/databases/${DATABASE}\",title=garmin-mcp-only"
}

service_exists() { gcloud run services describe "$SERVICE" --region="$REGION" --format='value(metadata.name)' >/dev/null 2>&1; }
account_exists() { gcloud iam service-accounts describe "$1" --format='value(email)' >/dev/null 2>&1; }
database_exists() { gcloud firestore databases describe --database="$DATABASE" --format='value(name)' >/dev/null 2>&1; }
repository_exists() { gcloud artifacts repositories describe "$REPOSITORY" --location="$REGION" --format='value(name)' >/dev/null 2>&1; }
secret_exists() { gcloud secrets describe "$1" --format='value(name)' >/dev/null 2>&1; }
secret_has_value() {
  [[ -n $(gcloud secrets versions list "$1" --filter='state=ENABLED' --limit=1 --format='value(name)' 2>/dev/null || true) ]]
}

# "ensure" is for retry: if a first try worked but reported an error, the second try sees that and moves on.
ensure() { # ensure EXISTS-CHECK ARGUMENT COMMAND...
  local check=$1 argument=$2
  shift 2
  "$check" "$argument" || "$@"
}

# Reads the value from standard input, so it never appears in a command line or a file.
save_secret() { gcloud secrets versions add "$1" --data-file=- >/dev/null; }

confirm() { # confirm WORD QUESTION
  local answer=""
  printf '\n%s\nType %s to continue, or anything else to stop: ' "$2" "$1"
  read -r answer || true
  [[ $answer == "$1" ]] || die "Nothing was changed."
}
