# Meeting Minutes Bot

Meeting Minutes Bot turns a meeting recording of up to 3 minutes into decisions and action items with owners and due dates. Teams can review the results, hear a spoken recap, and export Markdown or calendar (.ics) files.

## Architecture

```text
Browser mic or upload
  -> ffmpeg (16 kHz mono WAV)
  -> Azure AI Speech (continuous recognition)
  -> Azure AI Language (key phrases, entities, sentiment)
  -> Minutes extraction (decisions, tasks, owners, due dates)
  -> Azure Cosmos DB (30-day meeting history)
  -> Azure Neural TTS (spoken recap)
  -> Results page, Markdown export, .ics export

Application Insights records traces and metrics for every stage.
```

## Part I extensions

- **Track 1: Action item tracker with calendar export.** The app extracts owners and due dates, flags incomplete tasks, saves history in Cosmos DB, and exports Markdown and .ics files.
- **Track 2: CI/CD.** GitHub Actions runs the tests on every push and deploys `main` to App Service using OpenID Connect.

## Project layout

```text
app.py               entry point (gunicorn app:app)
minutes_bot/         application package: routes, services, storage, telemetry, static UI
tests/               pytest suite and recording fixtures
scripts/             provision, deploy, GitHub OIDC setup, azure.sh status|pause|resume
docs/                system design and sequence diagrams
```

See [docs/system-design.md](docs/system-design.md) for the architecture and sequence diagrams.

## Run locally

You need Python 3.11 or newer and the Azure CLI. ffmpeg comes from the `imageio-ffmpeg` package, and a system ffmpeg is used if one is installed.

```bash
brew install azure-cli
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements-dev.txt
pytest -q
```

Create the Azure resources. This also writes your `.env` file:

```bash
az login
./scripts/provision.sh <globally-unique-app-name>
PORT=5001 python app.py
```

Open http://localhost:5001. Port 5001 avoids the macOS AirPlay service, which often uses port 5000.

The resources use `northcentralus` because this Azure for Students subscription does not allow `eastus`. Set `AZURE_LOCATION` before running the script to use another allowed region.

## Deploy

```bash
./scripts/deploy.sh <globally-unique-app-name>
```

To turn on automatic deployment after the repository is on GitHub:

```bash
./scripts/setup-github-deploy.sh <globally-unique-app-name> <github-owner/repo>
```

## API

| Endpoint | Purpose |
| --- | --- |
| `POST /auth/signup` | Create an account from JSON `{ "name", "email", "password" }` |
| `POST /auth/signin` | Sign in with JSON `{ "email", "password" }` |
| `POST /auth/signout` | Sign out this device |
| `POST /auth/signout-all` | Sign out every device (revokes all sessions) |
| `POST /auth/password` | Change password, or add one to a Google/Microsoft account |
| `POST /auth/forgot` | Email a 30-minute, single-use reset link (same answer for unknown emails) |
| `POST /auth/reset/check` | Check a reset link before showing the form (`valid`, masked email, minutes left) |
| `POST /auth/reset` | Set a new password from the reset link |
| `GET /auth/google/start`, `GET /auth/microsoft/start` | Sign in with Google or Microsoft (OIDC code flow + PKCE) |
| `GET /auth/me` | Get the signed-in user and which providers are configured |
| `POST /process` | Run the full pipeline. Form fields: `audio`, `title`, `meeting_date` (today or up to 30 days ago, never in the future), `voice` |
| `POST /transcribe` | Transcribe an `audio` upload |
| `POST /analyze` | Analyze JSON `{ "text": "..." }` |
| `GET /meetings?q=&from=&to=` | List saved meetings; `q` searches titles, transcripts, notes, decisions and tasks; `from`/`to` (YYYY-MM-DD) filter by meeting date |
| `GET /meetings/{id}` | Get saved minutes |
| `PATCH /meetings/{id}` | Update `title`, `notes` or `action_items` (task, owner, due_date, done) |
| `GET /meetings/{id}/export?format=md` | Download Markdown |
| `GET /meetings/{id}/export?format=ics&items=a1,a2` | Download calendar events (only the listed items, if given) |
| `DELETE /meetings/{id}` | Delete a meeting |
| `POST /meetings/{id}/share` | Email the decisions and action items to up to 10 people (`emails`, optional `note`); replies go to you |
| `POST /process` + `progress_id` → `GET /process/progress/{id}` | The page polls which step is running (transcribing, analyzing, extracting, saving, recap) |
| `GET /speech/token` | 10-minute Azure Speech token for live captions while recording (the key stays on the server; 30/hour) |
| `GET /tasks` | Every action item from all your meetings, with the meeting it came from |
| `PATCH /tasks/{meeting_id}/{item_id}` | Tick a task done or not done (`{"done": true}`) |
| `POST /account/preferences` | Turn the day-before reminder emails on or off (`{"reminders": false}`) |
| `GET /account/export` | Download everything stored about you as JSON |
| `DELETE /account` | Delete your account, meetings and log rows (`confirm` = your email, plus your `password` if you have one) |
| `POST /internal/reminders` | Daily job (GitHub Actions cron, bearer `REMINDER_SECRET`): emails open tasks due tomorrow, once per account per day |
| `GET /telemetry-summary` | View session health |
| `GET /stats` | Part H: confidence and retry statistics from the SQLite log (`?scope=mine` for your own) |
| `GET /version` | Commit and time of the running deploy (also the uptime-check target) |
| `POST /client-errors` | The page reports its own JavaScript errors (rate-limited) |

Every meeting endpoint requires sign-in, and each account sees only its own meetings. With curl, keep the session in a cookie jar:

```bash
curl -c jar -H "Content-Type: application/json" -d '{"email":"you@example.com","password":"..."}' http://localhost:5001/auth/signin
curl -b jar -X POST http://localhost:5001/process \
  -F "audio=@recording.wav" -F "title=Sprint planning" -F "meeting_date=2026-11-18"
```

### Accounts and security

- Sessions are signed cookies with a 2-hour idle timeout and a 7-day limit. Each carries a session version; "sign out everywhere", a password change or a reset bumps it, which revokes every other session immediately (this plays the role of refresh-token rotation).
- Google and Microsoft use the OpenID Connect code flow with PKCE, `state` and `nonce`. Work or school Microsoft accounts never take over an email account.
- Rate limits on sign-in, sign-up, reset and `/process`; cross-site writes are refused; CSP, HSTS and frame-blocking headers are set.

### In the app

Search your history, edit or add action items, tick them done, keep quick notes (autosaved), and use **Add to calendar**: a dialog lists each dated task so you can fix the date first, then add it straight to Google Calendar or Outlook, or download only the confirmed events as `.ics`.

### Speaker labels and live captions

- **Speaker labels.** Transcription uses Azure Speech's `ConversationTranscriber`, which separates voices
  (diarization) and works on the free F0 tier. The transcript is shown as turns ("Speaker 1", "Speaker 2"),
  and a task said in the first person ("I will send the report") is owned by whoever said it. Naming a
  speaker on the meeting page (`PATCH /meetings/{id}` with `{"speakers": {"Speaker 2": "Maya"}}`) renames
  their turns and tasks; giving two voices the same name merges them.
- **Live captions.** While recording, the page shows a live preview using the Azure Speech browser SDK,
  served from `/static/vendor/speech-sdk/` (MIT) so the CSP can stay `script-src 'self'`. The browser
  gets a short-lived token from `/speech/token`, reuses the recorder's microphone stream, and the CSP's
  `connect-src` allows only `wss://<region>.stt.speech.microsoft.com`. The saved transcript is still made
  on the server after you stop. Captions use F0 speech minutes too (about one extra minute per minute
  recorded); they can be switched off on the page.

## Observability

Each `/process` call creates these spans: `stage.speech_to_text`, `stage.language_analysis`, `stage.minutes_extraction`, `stage.meeting_storage`, and `stage.text_to_speech`.

The domain metric is `action_items_per_meeting`. Because it is a histogram, use `valueSum / valueCount` in KQL:

```kusto
customMetrics
| where timestamp > ago(24h)
| where name == "action_items_per_meeting"
| summarize meetings = sum(valueCount), avg_action_items = sum(valueSum) / sum(valueCount)
```

Per-stage latency and confidence:

```kusto
customMetrics
| where timestamp > ago(1h)
| where name in ("stt_confidence", "stage_stt_ms", "stage_language_ms", "stage_extraction_ms", "stage_storage_ms", "stage_tts_ms")
| summarize avg_value = sum(valueSum) / sum(valueCount), min_value = min(valueMin), max_value = max(valueMax), samples = sum(valueCount) by name
| order by name asc
```

### Part H: confidence-aware retry

Words below **0.70** confidence are flagged and highlighted in the transcript. A transcript below **0.85**
is sent to Azure Speech again with the `en-GB` model hint **on a cleaned-up copy of the audio** (ffmpeg:
high-pass 80 Hz, low-pass 7.6 kHz, noise reduction, volume levelling), and the attempt with the higher
confidence is kept.

Overall confidence is the word-weighted average of Azure's segment confidences. Empty segments, which
Azure returns for trailing silence with confidence 0.0, are skipped. Before this fix they halved the score
of clean recordings. Measured on 9 test clips (clean, noisy, phone-quality): average **0.572 → 0.712**. Every
decision is logged to SQLite (`/home/data/confidence.db` on App Service) and summarized by `GET /stats`.

### Logs, alert and dashboard

`minutes_bot/events.py` writes structured logs (`pipeline.completed`, `pipeline.failed`, `auth.*`,
`meeting.exported`, `meeting.deleted`) to the `traces` table with their fields in `customDimensions`.
Users appear only as a short hash; emails and transcript text are never logged.

```bash
./scripts/monitoring.sh   # action group + low-stt-confidence alert + workbook (idempotent)
```

- **Alert `server-errors`:** more than 3 failed requests in 15 minutes. About $0.10 a month.
- **Uptime check `site-up` + alert `site-down`:** `GET /version` every 15 minutes from Chicago. About $3.50 a month while enabled; `./scripts/azure.sh pause` turns it off and `resume` turns it on.
- **Browser errors:** the page reports JavaScript errors to `POST /client-errors`, logged as `client.error`.
- **Alert `low-stt-confidence` (G7):** average `stt_confidence` below 0.80 over 15 minutes, checked every 5 minutes, emails the owner. About $0.10 a month.
- **Workbook "Meeting Minutes Bot — operations"** (`infra/monitoring-workbook.json`): overview tiles, confidence vs. the 0.80 threshold, Part H retry outcomes, the `/process` SLO (95% within 8 s) with error budget, latency per stage, failures by stage, sign-in activity, uptime, account security events, sign-ins by method, Part H retry gains, browser errors and recent meetings.

```kusto
traces
| where message == "pipeline.completed"
| extend d = customDimensions
| project timestamp, meeting = tostring(d.meeting_id), confidence = todouble(d.confidence),
          retried = tostring(d.retried), action_items = toint(d.action_items), total_ms = todouble(d.total_ms)
```

## Cost check

```bash
./scripts/azure.sh status   # tiers, free-tier limits, meters used this month
./scripts/azure.sh pause    # stop the web app when you are not working on it
./scripts/azure.sh resume
```

## Cleanup

After grading:

```bash
az group delete --name cs345-speech-rg --yes --no-wait
```
