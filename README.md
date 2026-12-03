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
| `POST /auth/signout` | Sign out |
| `GET /auth/me` | Get the signed-in user |
| `POST /process` | Run the full pipeline. Form fields: `audio`, `title`, `meeting_date`, `voice` |
| `POST /transcribe` | Transcribe an `audio` upload |
| `POST /analyze` | Analyze JSON `{ "text": "..." }` |
| `GET /meetings` | List saved meetings |
| `GET /meetings/{id}` | Get saved minutes |
| `GET /meetings/{id}/export?format=md` | Download Markdown |
| `GET /meetings/{id}/export?format=ics` | Download calendar events |
| `DELETE /meetings/{id}` | Delete a meeting |
| `GET /telemetry-summary` | View session health |
| `GET /stats` | Part H: confidence and retry statistics from the SQLite log (`?scope=mine` for your own) |
| `GET /version` | Commit and time of the running deploy |

```bash
curl -X POST http://localhost:5001/process \
  -F "audio=@recording.wav" -F "title=Sprint planning" -F "meeting_date=2026-11-18"
```

The web page requires an account, and each account sees only its own meetings. The API also accepts calls without a session, and those meetings are kept separate from every account.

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
is sent to Azure Speech again with `en-GB`, and the attempt with the higher confidence is kept. Every
decision is logged to SQLite (`/home/data/confidence.db` on App Service) and summarized by `GET /stats`.

### Logs, alert and dashboard

`minutes_bot/events.py` writes structured logs (`pipeline.completed`, `pipeline.failed`, `auth.*`,
`meeting.exported`, `meeting.deleted`) to the `traces` table with their fields in `customDimensions`.
Users appear only as a short hash; emails and transcript text are never logged.

```bash
./scripts/monitoring.sh   # action group + low-stt-confidence alert + workbook (idempotent)
```

- **Alert `low-stt-confidence` (G7):** average `stt_confidence` below 0.80 over 15 minutes, checked every 5 minutes, emails the owner. About $0.10 a month.
- **Workbook "Meeting Minutes Bot — operations"** (`infra/monitoring-workbook.json`): overview tiles, confidence vs. the 0.80 threshold, Part H retry outcomes, the `/process` SLO (95% within 8 s) with error budget, latency per stage, failures by stage, sign-in activity and recent meetings.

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
