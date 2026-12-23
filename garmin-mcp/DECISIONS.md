# Decisions

Choices made while building without asking. Newest topics are at the end.

## Where the code lives
- This repository already holds an unrelated web app with its own `Dockerfile`. The Garmin server is
  self-contained in `garmin-mcp/`, and nothing outside that folder was changed.

## Sources, and what could not be read
- `developer.garmin.com`, `developers.google.com` and `gofastmcp.com` were blocked from the build machine.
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
