# Garmin MCP server

Your own private server that lets Claude or Gemini read your Garmin data, through Garmin's official
Personal API. It only reads. It runs on Google Cloud Run, and only your Google account can use it.

For one person and one Garmin account. Personal, non-commercial use.

**Tested only with made-up data so far.** It has not yet been run against the real Garmin, Google Cloud, Claude
or Gemini. See [MORNING.md](MORNING.md) for what to do first.

## What Garmin does not offer here

- Stress through the day (only daily figures)
- A sleep-stage timeline (only total minutes per stage)
- Breathing rate through the day or night
- ECG
- Training readiness

The tools say so too, so the assistant should not guess. This server gives no scores, advice or diagnosis.

## What you need

- A Garmin Personal API key. On Garmin Connect in a web browser: Settings, then Personal API Key, then Create
  Key. Garmin shows it once. It expires after at most one year, so note the date.
- A Google Cloud project with billing on. The script never turns billing on.
- A budget alert is wise: <https://console.cloud.google.com/billing/budgets>

## Set up

Open [Google Cloud Shell](https://shell.cloud.google.com), get this folder, and choose your project:

```bash
gcloud config set project YOUR_PROJECT_ID
```

```bash
./deploy.sh
```

It shows its plan and waits for you to type `yes`. It then prints the exact redirect address and the steps for
the Google sign-in client, and asks for your keys. Keys you paste stay hidden and go straight into Secret
Manager. You can run it again at any time; press Enter to keep a saved value.

```bash
./smoke_test.sh
```

This calls every Garmin endpoint once. It shows statuses and field names, never your values.

## Connect Claude

1. In Claude on the web: Customize, then Connectors, then Add, then **Add custom connector**.
2. Paste the address that `deploy.sh` printed. It ends in `/mcp`.
3. Click Connect and sign in with the Google account you allowed.

It then works in the Claude phone app too. The free plan allows one custom connector.

## Connect Gemini

**Google limits this.** Its
[help page](https://support.google.com/gemini/answer/17209137) says you must be 18 or over, **in the US**, use a
personal Google account, have activity history on, and use English.

1. On the web at gemini.google.com: Settings, then Connected Apps, then **Add a custom app**.
2. Paste the same address ending in `/mcp`, and sign in.

After that it also works in the Gemini phone app.

## Things to ask

- "How did I sleep this week compared with last week?"
- "Show my heart rate between 14:00 and 16:00 yesterday."
- "Is my Garmin connection working, and how new is the data?"

## The 29 tools

| Area | Tools |
|---|---|
| Activity | `get_activity_types` `search_activities` `get_activity` `get_activity_workouts` `get_activity_file` `get_wellness_activity_summaries` |
| Day totals | `get_daily_summary` `get_daily_summaries` `get_daily_steps` `get_daily_stress` `get_daily_hydration` |
| Sleep and heart | `get_daily_sleep` `get_sleep_summaries` `get_hrv` `get_hrv_daily_summaries` `get_daily_heart_rate` `get_heart_rate_zones` `get_daily_spo2` |
| Energy and fitness | `get_body_battery` `get_vo2_max` `get_fitness_age` |
| Weight and food | `get_weigh_ins` `get_weight_range` `get_weight_goals` `get_food_log` |
| Women's health | `get_menstrual_cycle_summary` `get_menstrual_cycle_day` |
| Other | `get_profile_settings` `get_connection_status` |

Every reply says where the data came from, the dates, the time zone, and whether there is data. **null means not
recorded. It never means zero.** Ranges can cover up to 366 days; the server splits them to fit Garmin's limits.

## Settings

Change one like this:

```bash
gcloud run services update garmin-mcp --region=asia-southeast1 --update-env-vars=TIMEZONE=Asia/Tokyo
```

| Setting | Meaning |
|---|---|
| `TIMEZONE` | Your time zone. Default `Asia/Singapore`. |
| `DISABLED_TOOLS` | Tools to switch off, separated by commas. For two or more, start the value with `^;^`: `--update-env-vars='^;^DISABLED_TOOLS=get_food_log,get_menstrual_cycle_day'` |
| `GARMIN_RANGE_LIMITS` | Longest range per request, if Garmin changes it. Example: `{"get_daily_steps":14}` |
| `ALLOWED_REDIRECT_URIS` | Where sign-in may return to. The default covers Claude and Gemini. |

To change who may sign in, run `./deploy.sh` again and type the new email. An empty list lets nobody in.

## Sheet sync (optional, off)

```bash
./enable_sync.sh
```

Every 6 hours this copies the last 3 days into one Google Sheet: daily totals, heart rate and Body Battery
through the day, and a log. **It stores health data in that Sheet.** Blank means no data. Rows are updated, never
repeated. You may move columns or add your own, but do not rename the headings.

Women's health data is left out. To include five cycle fields, without notes:

```bash
gcloud run services update garmin-mcp --region=asia-southeast1 --update-env-vars=SYNC_INCLUDE_WOMENS_HEALTH=true
```

To stop:

```bash
./enable_sync.sh off
```

If the tabs do not appear, check that the Sheet is shared as Editor with the address the script showed. Then look
at the log of `garmin-mcp` in Cloud Run: `Google Sheets answered 403` means it is not shared, 404 means the wrong
Sheet.

## When something is wrong

- **"Garmin key is invalid or expired"**: make a new key in Garmin Connect, run `./deploy.sh`, paste it.
- **Google says access is blocked**: add your email under Test users in Google Auth Platform, Audience.
- **`redirect_uri_mismatch`**: the redirect address in the Google client must match the one from `deploy.sh`
  exactly.
- **Sign-in works but the assistant is refused**: that Google account is not on the allowed list.
- **Data looks old**: sync your watch with your phone first.

### Garmin refuses the server

Since 4 December 2026 many people report that Garmin's token service answers "500" to some cloud servers, while
the same key works from home. Garmin has given no reason
([forum thread](https://forums.garmin.com/apps-software/mobile-apps-web/f/garmin-connect-web/449469/personal-api-token-endpoint-returns-http-500-empty-body-depending-on-the-client-ip-address-since-dec-4-2026)).
Two reports say Google's servers still work, but none names Singapore. `smoke_test.sh` tests this from Cloud Run
itself.

If it fails there, your key is probably fine. Ask Garmin whether cloud servers are allowed. If they are, another
region may work. It gets a new address, so the Google redirect address must be changed too:

```bash
./teardown.sh
```

```bash
REGION=us-east1 ./deploy.sh
```

Then put `REGION=us-east1` in front of the other scripts as well.

## Privacy and safety

- Health data passes through and is not stored, except in the optional Sheet. Sign-in records are kept in
  Firestore, encrypted.
- What a tool returns goes to Claude or Gemini, under their privacy rules.
- Anyone can reach the address, but every request without your Google sign-in is refused. Your verified email is
  checked on every request.
- Logs hold tool names, outcomes and times. Never values, keys, tokens or emails.
- Google's own request log shows web addresses, including a sign-in code that works only once.
- Keep the Google sign-in app in "Testing" with only yourself as a test user. That is a second lock.
- To cut off access at once: delete the key in Garmin Connect, or run `./teardown.sh`.

## Remove everything

```bash
./teardown.sh
```

## For developers

```bash
uv sync && uv run ruff check . && uv run pytest -n auto
```

After changing a dependency, refresh the locked list:

```bash
uv pip compile pyproject.toml --generate-hashes --python-version 3.12 --python-platform x86_64-manylinux_2_28 --no-header -o requirements.txt
```

`DECISIONS.md` explains each choice. Test samples come from
[Fayorg/swift-garmin-personal-api](https://github.com/Fayorg/swift-garmin-personal-api) (MIT).
