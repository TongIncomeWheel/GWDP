# Good morning

The server is built and tested, but **only with made-up data**. Nothing has touched your real Garmin account,
Google Cloud, Claude or Gemini. Nothing was deployed and nothing was billed.

## Read these first

1. **Garmin may refuse cloud servers.** Since 4 December many people report that Garmin gives no sign-in token to
   some cloud servers. Two reports say Google's servers still work; none is about Singapore. `smoke_test.sh`
   tells you for certain. Until it passes, do not count on this working.
2. **Gemini custom apps are US-only**, says Google's help page. If you are not in the US, start with Claude.
3. **This GitHub repository is public.** There are no keys or personal details in the code. Keep it that way.
4. **taxuspt/garmin_mcp is not a replacement.** It uses your Garmin password and an unofficial API, can change and
   delete your data, and has no sign-in on its web mode.

## Next steps, in order

1. Make a Personal API key in Garmin Connect on the web: Settings, Personal API Key. Copy it somewhere safe.
2. Open [Google Cloud Shell](https://shell.cloud.google.com). Run these one at a time, with your own project ID:

   ```bash
   git clone -b claude/practical-archimedes-7znmty https://github.com/TongIncomeWheel/GWDP
   ```

   ```bash
   cd GWDP/garmin-mcp
   ```

   ```bash
   gcloud config set project YOUR_PROJECT_ID
   ```

   ```bash
   ./deploy.sh
   ```

3. Read its plan, type `yes`, and follow the steps it prints. Allow about 20 minutes, mostly for the Google
   sign-in client.
4. Run the check. Look first at the line about Cloud Run and the Garmin token:

   ```bash
   ./smoke_test.sh
   ```

5. If it passes, connect Claude with the address ending in `/mcp` (steps in [README.md](README.md)). Ask it:
   "Is my Garmin connection working?" Compare one day's steps and sleep with the Garmin app.
6. Try to sign in with a different Google account. It must be refused.
7. Only if you want it: `./enable_sync.sh` for the Google Sheet. This stores health data in the Sheet.

## What is done

| Part | Tested with |
|---|---|
| Garmin client, 28 endpoint tools and a status tool | Fake Garmin |
| Google sign-in, your email only | Fake Google; storage also on Google's own Firestore emulator |
| Docker image | Built and started here; refused callers without sign-in |
| `deploy.sh`, `smoke_test.sh`, `teardown.sh`, `enable_sync.sh` | Stand-in for `gcloud`, never the real one |
| Google Sheet sync (off) | Fake Sheet |

304 tests: 302 pass, 2 are skipped in a normal run. One needs the Firestore emulator and passed when run with it.
The other is a case the 366-day limit rules out. Lint, secret scan and dependency check are clean.

## What failed or is unfinished

- Garmin's developer pages were blocked from the build machine. Endpoints come from your list and an open-source
  copy of Garmin's specification. Field names, range limits and Garmin's codes for "not measured" need a real check.
- The deploy script's first real run will be yours. If a step fails, fix what it says and run it again.
- Menu names in Claude, Gemini and Google may differ slightly from the steps.
