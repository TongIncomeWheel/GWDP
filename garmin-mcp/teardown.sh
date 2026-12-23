#!/usr/bin/env bash
# Deletes everything deploy.sh and enable_sync.sh created. Safe to run again.
cd "$(dirname "${BASH_SOURCE[0]}")" || exit 1
# shellcheck source=lib.sh
source ./lib.sh

find_project
cat <<PLAN

This deletes from project $PROJECT, for good:
  - Cloud Run service   $SERVICE
  - Cloud Scheduler job $SCHEDULER_JOB, if there is one
  - Firestore database  $DATABASE (sign-in records)
  - the six secrets named garmin-mcp-..., including your saved Garmin key
  - Docker storage      $REPOSITORY and its images
  - service accounts    $RUN_ACCOUNT and $SCHEDULER_ACCOUNT, and their permissions

It does not touch your Garmin account, a Google Sheet, or anything else in the project.
PLAN
confirm "$PROJECT" "This cannot be undone. The word to type is your project ID."

failed=0
remove() { # remove LABEL COMMAND...
  local label=$1
  shift
  if "$@" >/dev/null; then say "  deleted  $label"; else
    say "  FAILED   $label"
    failed=1
  fi
}

step "Deleting"
if gcloud scheduler jobs describe "$SCHEDULER_JOB" --location="$REGION" >/dev/null 2>&1; then
  remove "scheduler job" gcloud scheduler jobs delete "$SCHEDULER_JOB" --location="$REGION" --quiet
fi
if service_exists; then
  remove "service" gcloud run services delete "$SERVICE" --region="$REGION" --quiet
fi
if database_exists; then
  remove "database" gcloud firestore databases delete --database="$DATABASE" --quiet
fi
for name in "${SECRETS[@]}"; do
  if secret_exists "$name"; then remove "secret $name" gcloud secrets delete "$name" --quiet; fi
done
if repository_exists; then
  remove "images" gcloud artifacts repositories delete "$REPOSITORY" --location="$REGION" --quiet
fi
if account_exists "$RUN_EMAIL"; then
  # Before the account itself, because a permission left behind for a deleted account is hard to read.
  gcloud projects remove-iam-policy-binding "$PROJECT" --member="serviceAccount:$RUN_EMAIL" \
    --role=roles/datastore.user --condition="$DB_CONDITION" --format=none >/dev/null 2>&1 || true
  remove "service account $RUN_ACCOUNT" gcloud iam service-accounts delete "$RUN_EMAIL" --quiet
fi
if account_exists "$SCHEDULER_EMAIL"; then
  remove "service account $SCHEDULER_ACCOUNT" gcloud iam service-accounts delete "$SCHEDULER_EMAIL" --quiet
fi

cat <<DONE

Do these by hand:
  - Delete the sign-in client: https://console.cloud.google.com/auth/clients?project=$PROJECT
  - Delete the Garmin API key in Garmin Connect if you no longer need it.
  - Remove the app from Gemini or Claude.
Google services that were switched on stay on. They cost nothing when unused.
DONE
[[ $failed -eq 0 ]] || die "Something above was not deleted. Run ./teardown.sh again."
