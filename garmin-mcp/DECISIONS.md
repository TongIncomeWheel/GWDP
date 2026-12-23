# Decisions

Choices made while building without asking. Newest topics are at the end.

## Where the code lives
- This repository already holds an unrelated web app with its own `Dockerfile`. The Garmin server is
  self-contained in `garmin-mcp/`, and nothing outside that folder was changed.

## Sources, and what could not be read
- `developers.google.com` and `gofastmcp.com` were blocked from the build machine. `developer.garmin.com` was
  opened at the end, so everything was then checked against Garmin's own specification (24 December 2026):
  - All 28 paths match, and so does every option the tools send.
  - Garmin documents 31 days for sleep (your list: 32), 364 for weigh-ins (365) and one year for daily summaries
    (366). The documented, smaller limits are used. Both work if the larger ones are right.
  - Garmin says weights are in **kilograms**; your brief says grams. Both are handled: under 1000 means kilograms.
    Weight goals are in grams in both.
  - The daily summary no longer lists `consumedInMl`, so the Sheet uses `consumedInFractionalMl`.
  - Garmin's FAQ allows processing your own data with an AI service, for personal, non-commercial use.
- **Garmin**: used your endpoint list plus the MIT-licensed reference project
  [Fayorg/swift-garmin-personal-api](https://github.com/Fayorg/swift-garmin-personal-api) (commit `b02ddbc`),
  whose models are generated from Garmin's own OpenAPI file. Its 28 paths and its measured range limits
  match your list exactly.
- **FastMCP**: read the docs at tag `v4.2.11` on GitHub and the source of the installed package.
- **Google**: read through search results limited to Google's own sites, not the full pages.

## Differences from your endpoint list
- `fitnessage/v2/{date}`: the reference says Garmin's spec describes a list but the live reply is one object.
  Either is passed through.
- Activity search has about 20 more filters in Garmin's spec (distance, elevation, location and so on). Only
  the nine you listed are exposed. No data is hidden by this, only extra ways to filter.
- The reference reports that activity search accepted `limit=500`. The tool stops at 100 per page to keep
  replies readable, and says how to get the next page.

## Garmin client
- One request per second covers everything, including token calls and retries.
- Up to 3 retries. If Garmin asks for a wait longer than 60 seconds, the tool reports the wait instead of
  hanging.
- Redirects are not followed, so a token can never travel to another host.
- The Garmin address cannot be changed by an environment variable, so a bad setting cannot leak the key.
- When a long range is split, lists are joined. Values Garmin calculates per request (such as an average)
  cannot be combined honestly, so they are listed under `per_period` with a warning.

## Tools
- Optional settings use an empty value instead of "null" and schemas have no references, because Gemini has
  been reported to refuse schemas with `$ref`. A test checks this.
- For heart rate, Body Battery and HRV, the raw list is replaced by `time_series`, which holds the same
  readings. If Garmin sends a column this server does not know, the raw list is kept as well.
- `has_data` ignores labels such as dates and IDs. Zero counts as real data; null does not.
- Times are shown in the configured time zone. If the watch was in another zone that day, a warning says so.
- Epoch-millisecond times are kept, and a readable time is added beside them.
- A `units` field is added to weight replies, because grams are easily misread.
- Large replies are never cut silently. A warning suggests a shorter range.
- A misspelt name in `DISABLED_TOOLS` stops the server from starting. Otherwise a tool you meant to switch off
  would quietly stay on.
- `get_connection_status` asks Garmin for a new token each time, because an old token can outlive its key.
- FIT files are read with Garmin's official Python FIT SDK (its FIT Protocol License covers use, and it is
  installed as a dependency, not copied here). Limits: 10 MB zipped and unzipped, 20 entries, never written to
  disk.

## Sign-in and the public edge
- Google returns `email_verified` as text, and the text `"false"` counts as true in Python. Only the exact
  value true or `"true"` is accepted. A test covers this.
- The allowlist is checked twice: before a sign-in is stored, and on every request. FastMCP remembers Google's
  answer about a token for up to 60 seconds; the allowlist check itself is never skipped.
- Allowed return addresses are the six in Google's guide plus Claude's. Gemini registers all six at once, so
  refusing the "test" and "sandbox" ones would refuse Gemini. All are https with an exact host.
- The consent page stays on, so another website cannot silently sign you in to its own client.
- Fetching client documents from the web (CIMD) is off. Neither client needs it, and it makes the server fetch
  addresses chosen by strangers.
- Sign-in pages share a small limit per minute and accept small forms only. A stranger could use up that limit
  and delay a new sign-in, but not a session that is already signed in, until its token needs renewing.
- OAuth state is one encrypted Firestore collection. Each record has an `expires_at` time for Firestore's own
  clean-up. No health data is stored there.
- `/health` is used because Cloud Run reserves `/healthz`.
- The app does not log addresses. Cloud Run's own request log does, including the one-time code in
  `/auth/callback`. That code works once and is useless without the client secret.

## Why not use taxuspt/garmin_mcp
You asked whether [taxuspt/garmin_mcp](https://github.com/taxuspt/garmin_mcp) already does this. Checked at commit
`479a332`. It is an active project with more data, but it breaks three of your rules:
- It signs in with your Garmin email and password through the unofficial `garminconnect` library. It never uses
  the Personal API.
- It can change and delete data (activities, workouts, courses, heart rate zones).
- Its web mode has no sign-in. Its own code says "the HTTP transport performs no authentication".

It does offer things the Personal API does not. If you ever want those, that is the trade.

## Deployment
- The service address is worked out from the project number (`https://SERVICE-NUMBER.REGION.run.app`), so the
  Google redirect address is known before anything is deployed.
- The image is built with Docker inside Cloud Shell, not Cloud Build, so one less service is switched on.
- Python packages are locked by hash and the base image by digest.
- 1 GB of memory: normal use is near 100 MB, but reading a very large FIT file needs more.
- The service account can read its six secrets and use its own Firestore database, and nothing else.
- The allowed email and the client ID are stored as secrets too, so they are not visible in the service settings.
- `deploy.sh` only reads until you type `yes`. It checks billing but never changes it.
- `teardown.sh` asks you to type the project ID, because it deletes your saved key and database.
- `smoke_test.sh` hands the Garmin key from Secret Manager straight to a checker in the deployed image. It never
  prints a value, only names that look like field names.

## Sheet sync
- Off unless `SYNC_ENABLED` is true. While off, the `/sync` address does not exist.
- It uses the same functions as the tools, so a tool you switch off is left out of the Sheet too.
- A cell is emptied when Garmin says there is no data. It is left alone when Garmin could not be read.
- Columns are found by their heading, so you may move them or add your own. Do not rename them.
- Text is stored as plain text, so nothing from Garmin can run as a formula.
- Every 6 hours, last 3 days, 5-minute steps: about 9 requests to Garmin each time.
- Women's health is a separate tab with five fields and no notes, only when `SYNC_INCLUDE_WOMENS_HEALTH` is true.
- Writing to your Sheet is the one exception to "read-only". Garmin itself is still only read.
- `/sync` checks the token's signature, expiry, address, verified email and exact account.

## Garmin and cloud servers (found late, matters most)
- Many developers report that since 4 December 2026 Garmin's token service answers "500" to some cloud servers
  (AWS Tokyo, Azure, Render and others). Two reports say Google's servers still work, one of them a Cloud Run job; none names Singapore. The forum
  thread itself could not be opened from the build machine, so this comes from search results.
- So `smoke_test.sh` asks for a token from a one-off Cloud Run job. A test from Cloud Shell alone would use a
  different address and could pass while the real server fails.
- The error message says the key may be fine. `REGION` can be set, with Singapore as the default.
- No relay or other way around Garmin was built. If Garmin blocks cloud servers on purpose, that is its decision.

## Gemini
- Google's help page limits custom apps to people in the US. Nothing here tries to get around that.

## Security review
Read the code once as an attacker and sent hostile requests to the running app. Refused as intended: lookalike and
`..` redirect addresses, wrong host or origin, a raw Google token, oversized and batched requests, and nine kinds of
false scheduler token. `pip-audit`: no known vulnerabilities. `bandit`: four notes, all false alarms (binding to
all addresses, which Cloud Run needs; the word "token" in a path; retry timing; empty test values).
`detect-secrets`: only secret names and made-up test values.

Known and accepted:
- A stranger can fill the sign-in rate limit and delay a new sign-in for a while.
- A stranger can register an unused app record. These are small, limited per minute, and expire.
- Removing an email takes effect when the service restarts, which `deploy.sh` does.
