#!/usr/bin/env bash
# Checks the running service, then calls each Garmin endpoint once.
# Prints statuses and field names only, never a value. Takes about a minute.
cd "$(dirname "${BASH_SOURCE[0]}")" || exit 1
# shellcheck source=lib.sh
source ./lib.sh

find_project
failed=0
check() { # check LABEL EXPECTED CURL-ARGUMENTS...
  local label=$1 expected=$2 got
  shift 2
  got=$(curl -s -o /dev/null -w '%{http_code}' --max-time 30 "$@" || true)
  if [[ $got == "$expected" ]]; then
    say "  ok      $label ($got)"
  else
    say "  FAILED  $label (expected $expected, got $got)"
    failed=1
  fi
}

step "Service at $BASE_URL"
json='Content-Type: application/json'
check "answers" 200 "$BASE_URL/health"
check "refuses a request without sign-in" 401 -X POST -H "$json" -d '{}' "$BASE_URL/mcp"
check "refuses a made-up token" 401 -X POST -H "$json" -H 'Authorization: Bearer made-up' -d '{}' "$BASE_URL/mcp"
check "describes how to sign in" 200 "$BASE_URL/.well-known/oauth-protected-resource/mcp"
check "describes the sign-in server" 200 "$BASE_URL/.well-known/oauth-authorization-server"
check "refuses an unknown redirect address" 400 -X POST -H "$json" \
  -d '{"client_name":"smoke test","redirect_uris":["https://not-allowed.example/callback"]}' "$BASE_URL/register"

image=$(gcloud run services describe "$SERVICE" --region="$REGION" \
  --format='value(spec.template.spec.containers[0].image)') || die "The service was not found. Run ./deploy.sh first."

# Garmin has been reported to refuse some cloud servers. Only a test from Cloud Run itself can show that.
step "Garmin: does it accept Cloud Run in $REGION? (a one-off job, deleted afterwards)"
drop_job() { gcloud run jobs delete "$CHECK_JOB" --region="$REGION" --quiet >/dev/null 2>&1 || true; }
trap drop_job EXIT
gcloud run jobs deploy "$CHECK_JOB" --image="$image" --region="$REGION" --service-account="$RUN_EMAIL" \
  --command=python --args=-m,garmin_mcp.smoke,--token-only --max-retries=0 --task-timeout=120s \
  --set-secrets=GARMIN_API_KEY=garmin-mcp-garmin-key:latest --format=none
if gcloud run jobs execute "$CHECK_JOB" --region="$REGION" --wait --format=none; then
  say "  ok      Garmin gives Cloud Run a token"
else
  say "  FAILED  Garmin gave Cloud Run no token. If the list below works, the key is fine and Garmin is"
  say "          refusing Cloud Run's address. See 'Garmin refuses the server' in README.md."
  failed=1
fi

step "Garmin: each endpoint once (HTTP status, then field names)"
gcloud auth configure-docker "$REGION-docker.pkg.dev" --quiet 2>/dev/null
docker pull --quiet "$image" >/dev/null
# The key goes straight from Secret Manager to the checker. It is not shown or saved.
gcloud secrets versions access latest --secret=garmin-mcp-garmin-key |
  docker run --rm -i "$image" python -m garmin_mcp.smoke || failed=1

say ""
if [[ $failed -eq 0 ]]; then
  say "All checks passed."
else
  die "At least one check failed. See above."
fi
