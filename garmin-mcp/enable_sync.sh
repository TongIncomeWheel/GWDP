#!/usr/bin/env bash
# Optional. Copies recent Garmin days into one Google Sheet, every 6 hours.
#   ./enable_sync.sh        switch it on (safe to run again)
#   ./enable_sync.sh off    switch it off (the Sheet and its content stay)
cd "$(dirname "${BASH_SOURCE[0]}")" || exit 1
# shellcheck source=lib.sh
source ./lib.sh

find_project
service_exists || die "The service was not found. Run ./deploy.sh first."
job_exists() { gcloud scheduler jobs describe "$SCHEDULER_JOB" --location="$REGION" --format='value(name)' >/dev/null 2>&1; }

if [[ ${1:-} == off ]]; then
  confirm yes "Switch the Sheet sync off?"
  if job_exists; then gcloud scheduler jobs delete "$SCHEDULER_JOB" --location="$REGION" --quiet; fi
  gcloud run services update "$SERVICE" --region="$REGION" --update-env-vars=SYNC_ENABLED=false
  say "The sync is off. The Sheet is unchanged. Delete it yourself if you no longer want it."
  exit 0
fi
[[ $# -eq 0 ]] || die "Use ./enable_sync.sh or ./enable_sync.sh off"

cat <<PLAN

Google Sheet sync (optional)

This STORES health data in a Google Sheet that you own. Without it, this server stores none.
Anyone you share that Sheet with can read it. Cycle and pregnancy data is left out.

This will create, or update if it is already there, in project $PROJECT:
  1. Google services switched on: Google Sheets, Cloud Scheduler
  2. Service account  $SCHEDULER_ACCOUNT, with no permissions of its own
  3. Cloud Scheduler job  $SCHEDULER_JOB, every 6 hours, calling $BASE_URL/sync
  4. Settings on the service $SERVICE that switch the sync on
PLAN
confirm yes "Switch the Sheet sync on?"

cat <<STEPS

  1. Open  https://sheets.new  and give the new Sheet a name.
  2. Click Share. Add this address as an Editor (untick "Notify people"):

       $RUN_EMAIL

  3. Leave "General access" on Restricted.
  4. Copy the Sheet's address from the browser.

STEPS
printf "Paste the Sheet's address: "
read -r address || true
sheet_id=$(sed -nE 's#^.*/spreadsheets/d/([A-Za-z0-9_-]{20,100}).*$#\1#p' <<<"$address")
[[ -n $sheet_id ]] || die "That is not a Google Sheet address. It starts with https://docs.google.com/spreadsheets/d/"

trap 'say ""; say "Something failed above. Fix it and run ./enable_sync.sh again. That is safe."' ERR

step "Switching on Google services"
gcloud services enable sheets.googleapis.com cloudscheduler.googleapis.com iam.googleapis.com

step "Scheduler account"
retry ensure account_exists "$SCHEDULER_EMAIL" \
  gcloud iam service-accounts create "$SCHEDULER_ACCOUNT" --display-name="Garmin MCP sync scheduler"

step "Service settings"
gcloud run services update "$SERVICE" --region="$REGION" \
  --update-env-vars="SYNC_ENABLED=true,SYNC_SHEET_ID=$sheet_id,SYNC_SCHEDULER_EMAIL=$SCHEDULER_EMAIL"

step "Schedule"
verb=create
if job_exists; then verb=update; fi
retry gcloud scheduler jobs "$verb" http "$SCHEDULER_JOB" --location="$REGION" \
  --schedule="17 */6 * * *" --time-zone=Asia/Singapore --uri="$BASE_URL/sync" --http-method=POST \
  --oidc-service-account-email="$SCHEDULER_EMAIL" --oidc-token-audience="$BASE_URL/sync" \
  --attempt-deadline=300s --max-retry-attempts=2 --format=none

step "First run"
retry gcloud scheduler jobs run "$SCHEDULER_JOB" --location="$REGION" --format=none
cat <<DONE

Asked for a first run. In about a minute, look at the Sheet: it should have the tabs Daily, Intraday
and Sync Log. If it does not, see "Sheet sync" in README.md.
DONE
