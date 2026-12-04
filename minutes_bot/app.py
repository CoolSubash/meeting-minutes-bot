# Application Insights must be initialized before Flask and the Azure SDKs load.
from dotenv import load_dotenv

load_dotenv()

from .telemetry import init_telemetry

init_telemetry()

import logging
import copy
import os
import re
import secrets
import tempfile
import threading
import time
import uuid
from contextlib import contextmanager
from functools import lru_cache
from datetime import date, datetime, timedelta, timezone

from flask import Flask, Response, jsonify, request
from opentelemetry import trace
from werkzeug.exceptions import HTTPException, RequestEntityTooLarge

from . import security
from .auth import auth_bp, current_user_id, load_session_user, require_user
from .build_info import build_info
from .confidence import confidence_stats, log_transcription, transcribe_with_retry
from .errors import PipelineError
from .features import features_bp
from .events import log_event, user_ref
from .exports import dated_items, to_ics, to_markdown
from .language_service import analyze_text
from .minutes import build_summary, extract_minutes, needs_review
from .pipeline_metrics import (
    emit_pipeline_event,
    emit_pipeline_metrics,
    log_pipeline_call,
    telemetry_summary,
)
from .speech_service import (
    ALLOWED_EXTENSIONS,
    DEFAULT_VOICE,
    VOICES,
    enhance_audio,
    prepare_audio,
    synthesize,
    transcribe,
    speech_token,
)
from .storage import MAX_QUERY, get_store

app = Flask(__name__, static_folder="static", static_url_path="/static")
app.config.update(
    MAX_CONTENT_LENGTH=25 * 1024 * 1024,
    # Without a configured key, sessions last only until the app restarts.
    SECRET_KEY=os.environ.get("FLASK_SECRET_KEY") or secrets.token_hex(32),
    PERMANENT_SESSION_LIFETIME=timedelta(days=7),
    SESSION_COOKIE_SAMESITE="Lax",
    # App Service sets WEBSITE_SITE_NAME and serves the site over HTTPS.
    SESSION_COOKIE_SECURE=bool(os.environ.get("WEBSITE_SITE_NAME")),
)
app.register_blueprint(auth_bp)
app.register_blueprint(features_bp)
security.install(app)
app.before_request(load_session_user)

PRIVATE_MEETING_FIELDS = {"id", "owner_id"}

logger = logging.getLogger(__name__)
tracer = trace.get_tracer("meeting-minutes-bot")


@app.errorhandler(PipelineError)
def handle_pipeline_error(error: PipelineError):
    return jsonify({"error": error.message}), error.status


@app.errorhandler(RequestEntityTooLarge)
def handle_too_large(_error):
    return jsonify({"error": "Audio files must be 25 MB or smaller."}), 413


@app.errorhandler(HTTPException)
def handle_http_error(error: HTTPException):
    return jsonify({"error": error.description}), error.code


@app.errorhandler(Exception)
def handle_unexpected_error(error: Exception):
    logger.exception("Unexpected server error", exc_info=error)
    return jsonify({"error": "Something went wrong on the server."}), 500


@contextmanager
def stage(span_name: str, key: str, timings: dict):
    """Run one pipeline stage inside its own span and record its duration."""
    started = time.perf_counter()
    try:
        with tracer.start_as_current_span(span_name) as span:
            yield span
    except PipelineError as error:
        error.stage = error.stage or key
        raise
    finally:
        timings[f"{key}_ms"] = (time.perf_counter() - started) * 1000


def audio_upload() -> tuple:
    upload = request.files.get("audio")
    if upload is None or not upload.filename:
        raise PipelineError("Attach an audio file in the 'audio' field.", 400)
    extension = upload.filename.rsplit(".", 1)[-1].lower() if "." in upload.filename else ""
    if extension not in ALLOWED_EXTENSIONS:
        allowed = ", ".join(sorted(ALLOWED_EXTENSIONS))
        raise PipelineError(f"Unsupported audio format. Use one of: {allowed}.", 415)
    return upload, extension


MAX_MEETING_AGE_DAYS = 30  # meetings are kept for 30 days, so older dates make no sense


def today() -> date:
    return datetime.now(timezone.utc).date()


def _iso_date(value: str, name: str) -> date:
    try:
        return date.fromisoformat(value)
    except ValueError as error:
        raise PipelineError(f"{name} must use the format YYYY-MM-DD.", 400) from error


def parse_meeting_date(value: str | None) -> date:
    """A meeting date must be today or up to 30 days ago, never in the future.

    One day of slack after today: the server runs on UTC, so a US evening is already
    tomorrow here, and the browser's "today" must still be accepted.
    """
    if not value:
        return today()
    meeting_date = _iso_date(value, "meeting_date")
    if meeting_date > today() + timedelta(days=1):
        raise PipelineError("The meeting date can't be in the future.", 400)
    if meeting_date < today() - timedelta(days=MAX_MEETING_AGE_DAYS):
        raise PipelineError(f"The meeting date must be within the last {MAX_MEETING_AGE_DAYS} days.", 400)
    return meeting_date


def transcribe_upload(upload, extension: str, folder: str) -> dict:
    source = os.path.join(folder, f"upload.{extension}")
    upload.save(source)
    wav_path = prepare_audio(source, os.path.join(folder, "audio.wav"))
    # Part H: low-confidence transcripts are retried with en-GB. transcribe is passed in
    # (not imported inside confidence.py) so tests can monkeypatch minutes_bot.app.transcribe.
    result = transcribe_with_retry(wav_path, transcribe, enhance_audio, parallel=True)
    if not result["transcript"]:
        raise PipelineError("No speech was recognized in this recording.", 422)
    return result


@lru_cache(maxsize=1)
def _index_html() -> str:
    # The build id in the CSS/JS links makes browsers fetch the new files after each deploy.
    with open(os.path.join(app.static_folder, "index.html"), encoding="utf-8") as page:
        return page.read().replace("{{BUILD}}", build_info().get("commit", "local"))


@app.get("/")
def index():
    return Response(_index_html(), mimetype="text/html", headers={"Cache-Control": "no-cache"})


@app.post("/transcribe")
def transcribe_endpoint():
    require_user()
    upload, extension = audio_upload()
    with tempfile.TemporaryDirectory() as folder:
        return jsonify(transcribe_upload(upload, extension, folder))


@app.post("/analyze")
def analyze_endpoint():
    require_user()
    body = request.get_json(silent=True) or {}
    text = body.get("text")
    if not isinstance(text, str) or not text.strip():
        raise PipelineError("Send JSON with a non-empty 'text' field.", 400)
    return jsonify(analyze_text(text))


# ---------------------------------------------------------------- live progress
# The page sends a random progress_id with /process and polls GET /process/progress/<id>.
# Kept in memory: the app runs as one gunicorn process (with threads), see startup.sh.
PROGRESS_ID = re.compile(r"[A-Za-z0-9_-]{16,64}")
PROGRESS_TTL_SECONDS = 600
_progress: dict[str, dict] = {}
_progress_lock = threading.Lock()


def set_progress(progress_id: str | None, owner_id: str, step: str) -> None:
    if not progress_id:
        return
    now = time.monotonic()
    with _progress_lock:
        for key in [k for k, v in _progress.items() if now - v["at"] > PROGRESS_TTL_SECONDS]:
            del _progress[key]
        _progress[progress_id] = {"owner": owner_id, "step": step, "at": now}


@app.get("/speech/token")
def live_caption_token():
    """Short-lived token so the browser can show live captions while recording."""
    user = require_user()
    security.check_and_hit("speech_token_user", user["id"])
    return jsonify(speech_token())


@app.get("/process/progress/<progress_id>")
def process_progress(progress_id: str):
    user = require_user()
    with _progress_lock:
        entry = _progress.get(progress_id)
    if entry is None or entry["owner"] != user["id"]:
        return jsonify({"step": "waiting"})
    return jsonify({"step": entry["step"]})


@app.post("/process")
def process():
    audio_format = "unknown"
    try:
        user = require_user()
        security.check_and_hit("process_user", user["id"])
        progress_id = request.form.get("progress_id") or ""
        progress_id = progress_id if PROGRESS_ID.fullmatch(progress_id) else None
        upload, audio_format = audio_upload()
        title = (request.form.get("title") or "Untitled meeting").strip()[:120]
        meeting_date = parse_meeting_date(request.form.get("meeting_date"))
        voice = request.form.get("voice") or DEFAULT_VOICE
        if voice not in VOICES:
            raise PipelineError("Choose a supported voice.", 400)

        timings: dict = {}
        with tracer.start_as_current_span("pipeline.process") as root_span:
            root_span.set_attribute("audio.format", audio_format)

            set_progress(progress_id, user["id"], "transcribing")
            with stage("stage.speech_to_text", "stt", timings) as span:
                with tempfile.TemporaryDirectory() as folder:
                    stt = transcribe_upload(upload, audio_format, folder)
                span.set_attribute("stt.confidence", stt["confidence"])
                span.set_attribute("stt.word_count", len(stt["transcript"].split()))
                span.set_attribute("stt.language", stt["language"])
                span.set_attribute("stt.retried", stt["retry"]["attempted"])
                span.set_attribute("stt.retry_reason", stt["retry"]["reason"])
                span.set_attribute("stt.low_confidence_word_count", len(stt["low_confidence_words"]))
                span.set_attribute("stt.speakers", stt.get("speakers") or 0)

            set_progress(progress_id, user["id"], "analyzing")
            with stage("stage.language_analysis", "language", timings) as span:
                analysis = analyze_text(stt["transcript"])
                span.set_attribute("entity_count", len(analysis["entities"]))
                span.set_attribute("sentiment", analysis["sentiment"]["label"])

            set_progress(progress_id, user["id"], "extracting")
            with stage("stage.minutes_extraction", "extraction", timings) as span:
                minutes = extract_minutes(stt["transcript"], analysis["entities"], meeting_date,
                                          stt.get("turns"))
                span.set_attribute("decision_count", len(minutes["decisions"]))
                span.set_attribute("action_item_count", len(minutes["action_items"]))

            meeting_id = f"m-{meeting_date:%Y%m%d}-{uuid.uuid4().hex[:8]}"
            summary_text = build_summary(minutes, analysis)
            owner_id = current_user_id()
            meeting = {
                **({"owner_id": owner_id} if owner_id else {}),
                "id": meeting_id,
                "meeting_id": meeting_id,
                "title": title,
                "meeting_date": meeting_date.isoformat(),
                "transcript": stt["transcript"],
                "language": stt["language"],
                "duration_seconds": stt["duration_seconds"],
                "confidence": stt["confidence"],
                "low_confidence_words": stt["low_confidence_words"],
                "low_confidence_tokens": stt["low_confidence_tokens"],
                "retry": stt["retry"],
                "turns": stt.get("turns") or [],
                "speakers": stt.get("speakers") or 0,
                **minutes,
                "decision_count": len(minutes["decisions"]),
                "action_item_count": len(minutes["action_items"]),
                "key_phrases": analysis["key_phrases"],
                "entities": analysis["entities"],
                "sentiment": analysis["sentiment"],
                "summary_text": summary_text,
            }

            set_progress(progress_id, user["id"], "saving")
            with stage("stage.meeting_storage", "storage", timings):
                try:
                    get_store().save(meeting)
                except PipelineError:
                    raise
                except Exception as error:
                    raise PipelineError("The meeting could not be saved.", 502) from error

            set_progress(progress_id, user["id"], "recap")
            with stage("stage.text_to_speech", "tts", timings) as span:
                tts = synthesize(summary_text, voice)
                span.set_attribute("char_count", tts["char_count"])

            emit_pipeline_metrics(stt, analysis, minutes, tts, timings, audio_format)

        emit_pipeline_event(stt, analysis, minutes, audio_format)
        log_pipeline_call(stt, analysis, minutes, timings)
        retry = stt["retry"]
        log_event(
            "pipeline.completed",
            meeting_id=meeting_id, user=user_ref(owner_id), audio_format=audio_format,
            language=stt["language"], confidence=stt["confidence"],
            duration_seconds=stt["duration_seconds"],
            retried=retry["attempted"],
            retry_improved=retry["chosen_language"] != retry["first_language"],
            retry_audio=retry.get("retry_audio"), retry_confidence=retry.get("retry_confidence"),
            first_confidence=retry["first_confidence"],
            confidence_gain=round(stt["confidence"] - retry["first_confidence"], 3),
            low_confidence_words=len(stt["low_confidence_words"]),
            decisions=len(minutes["decisions"]), action_items=len(minutes["action_items"]),
            needs_review=sum(1 for item in minutes["action_items"] if item["needs_review"]),
            **{key: round(value, 1) for key, value in timings.items()},
            total_ms=round(sum(timings.values()), 1),
        )
        try:
            log_transcription(stt, meeting_id, owner_id)
        except Exception:  # noqa: BLE001 - the stats log must never fail a meeting
            logger.exception("Could not write the confidence log")
        return jsonify({**public_meeting(meeting), "summary_audio": tts["summary_audio"], "voice": tts["voice"]})
    except PipelineError as error:
        emit_pipeline_event(audio_format=audio_format, error_stage=error.stage or "request",
                            error_message=error.message)
        log_event("pipeline.failed", logging.WARNING, stage=error.stage or "request",
                  status=error.status, error=error.message, audio_format=audio_format,
                  user=user_ref(current_user_id()))
        raise


def public_meeting(meeting: dict) -> dict:
    return {key: value for key, value in meeting.items() if key not in PRIVATE_MEETING_FIELDS}


def require_meeting(meeting_id: str) -> dict:
    """Return a meeting only to its owner; other callers see it as missing."""
    user = require_user()
    meeting = get_store().get(meeting_id)
    if meeting is None or meeting.get("owner_id") != user["id"]:
        raise PipelineError("Meeting not found.", 404)
    return meeting


@app.get("/meetings")
def list_meetings():
    user = require_user()
    query = (request.args.get("q") or "").strip()[:MAX_QUERY] or None
    date_from = request.args.get("from") or None
    date_to = request.args.get("to") or None
    if date_from:
        date_from = _iso_date(date_from, "from").isoformat()
    if date_to:
        date_to = _iso_date(date_to, "to").isoformat()
    if date_from and date_to and date_from > date_to:
        raise PipelineError("The start date must be on or before the end date.", 400)
    meetings = get_store().list(user["id"], query, date_from, date_to)
    filters = {key: value for key, value in (("query", query), ("from", date_from), ("to", date_to)) if value}
    return jsonify({"meetings": meetings, **filters})


MAX_NOTES = 5000


def _clean_items(raw, existing: list[dict]) -> list[dict]:
    if not isinstance(raw, list) or len(raw) > 50:
        raise PipelineError("action_items must be a list of at most 50 items.", 400)
    known = {item["id"] for item in existing}
    used, cleaned = set(), []
    for entry in raw:
        if not isinstance(entry, dict):
            raise PipelineError("Each action item must be an object.", 400)
        task = str(entry.get("task") or "").strip()[:300]
        if not task:
            raise PipelineError("Every action item needs a task.", 400)
        owner = str(entry.get("owner") or "").strip()[:80] or None
        due = entry.get("due_date") or None
        if due is not None:
            try:
                due = date.fromisoformat(str(due)).isoformat()
            except ValueError as error:
                raise PipelineError("due_date must use the format YYYY-MM-DD.", 400) from error
        item_id = entry.get("id") if entry.get("id") in known and entry.get("id") not in used else None
        if item_id is None:
            item_id = next(f"a{n}" for n in range(1, 1000) if f"a{n}" not in known | used)
        used.add(item_id)
        cleaned.append({"id": item_id, "task": task, "owner": owner, "due_date": due,
                        "needs_review": needs_review(owner, due), "done": bool(entry.get("done"))})
    return cleaned


@app.patch("/meetings/<meeting_id>")
def update_meeting(meeting_id: str):
    """Edit the title, quick notes, action items or speaker names of your meeting.

    Works on a copy, so a request that fails validation half-way changes nothing."""
    meeting = copy.deepcopy(require_meeting(meeting_id))
    body = request.get_json(silent=True)
    if not isinstance(body, dict) or not body:
        raise PipelineError("Send JSON with title, notes or action_items.", 400)
    changed = []
    if "title" in body:
        title = str(body["title"] or "").strip()[:120]
        if not title:
            raise PipelineError("The title can't be empty.", 400)
        meeting["title"] = title
        changed.append("title")
    if "notes" in body:
        notes = body["notes"] if isinstance(body["notes"], str) else ""
        if len(notes) > MAX_NOTES:
            raise PipelineError(f"Notes can be at most {MAX_NOTES} characters.", 400)
        meeting["notes"] = notes
        changed.append("notes")
    if "action_items" in body:
        meeting["action_items"] = _clean_items(body["action_items"], meeting.get("action_items", []))
        meeting["action_item_count"] = len(meeting["action_items"])
        changed.append("action_items")
    if "speakers" in body:  # after the items, so owners in a combined request are renamed too
        _rename_speakers(meeting, body["speakers"])
        changed.append("speakers")
    if not changed:
        raise PipelineError("Nothing to update.", 400)
    meeting["updated_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    get_store().save(meeting)
    log_event("meeting.updated", meeting_id=meeting_id, fields=",".join(changed),
              user=user_ref(current_user_id()))
    return jsonify(public_meeting(meeting))


def _rename_speakers(meeting: dict, names) -> None:
    """Rename voices, e.g. {"Speaker 2": "Maya"}: the transcript turns and every task
    owned by that voice change together. Giving two voices the same name merges them
    (Azure sometimes splits one person into two)."""
    current = {turn["speaker"] for turn in meeting.get("turns", [])}
    if not isinstance(names, dict) or not names or len(names) > 20:
        raise PipelineError("Send speakers as {\"Speaker 1\": \"Name\"}.", 400)
    renames = {}
    for old, new in names.items():
        new = " ".join(str(new or "").split())
        if old not in current and new in current:
            continue  # already renamed (a retried request)
        if old not in current:
            raise PipelineError(f"There is no speaker called {old!r} in this meeting.", 400)
        if not new or len(new) > 60:
            raise PipelineError("Speaker names must be 1 to 60 characters.", 400)
        renames[old] = new
    merged: list[dict] = []
    for turn in meeting["turns"]:
        turn["speaker"] = renames.get(turn["speaker"], turn["speaker"])
        if merged and merged[-1]["speaker"] == turn["speaker"]:
            merged[-1]["text"] += " " + turn["text"]
        else:
            merged.append(turn)
    meeting["turns"] = merged
    meeting["speakers"] = len({turn["speaker"] for turn in merged})
    for item in meeting.get("action_items", []):
        if item.get("owner") in renames:
            item["owner"] = renames[item["owner"]]
            item["needs_review"] = needs_review(item["owner"], item.get("due_date"))


@app.get("/meetings/<meeting_id>")
def get_meeting(meeting_id: str):
    return jsonify(public_meeting(require_meeting(meeting_id)))


@app.get("/meetings/<meeting_id>/export")
def export_meeting(meeting_id: str):
    meeting = require_meeting(meeting_id)
    export_format = request.args.get("format", "md")
    if export_format == "md":
        body, mimetype = to_markdown(meeting), "text/markdown"
    elif export_format == "ics":
        selected = {part for part in (request.args.get("items") or "").split(",") if part}
        if selected:  # only the items the user confirmed in the calendar dialog
            meeting = {**meeting, "action_items": [i for i in meeting.get("action_items", [])
                                                   if i["id"] in selected]}
        if not dated_items(meeting):
            raise PipelineError("This meeting has no action items with due dates.", 409)
        body, mimetype = to_ics(meeting), "text/calendar"
    else:
        raise PipelineError("format must be md or ics.", 400)
    headers = {"Content-Disposition": f'attachment; filename="{meeting_id}.{export_format}"'}
    log_event("meeting.exported", meeting_id=meeting_id, format=export_format,
              user=user_ref(current_user_id()))
    return Response(body, mimetype=mimetype, headers=headers)


@app.delete("/meetings/<meeting_id>")
def delete_meeting(meeting_id: str):
    require_meeting(meeting_id)
    if not get_store().delete(meeting_id):
        raise PipelineError("Meeting not found.", 404)
    log_event("meeting.deleted", meeting_id=meeting_id, user=user_ref(current_user_id()))
    return jsonify({"deleted": True, "meeting_id": meeting_id})


@app.get("/stats")
def stats():
    """Part H: aggregate confidence and retry statistics from the SQLite log.

    ?scope=mine limits it to the signed-in user's transcriptions.
    """
    owner_id = current_user_id() if request.args.get("scope") == "mine" else None
    if request.args.get("scope") == "mine" and owner_id is None:
        raise PipelineError("Sign in to see your own statistics.", 401)
    return jsonify(confidence_stats(owner_id))



@app.post("/client-errors")
def client_error():
    """The page reports its own JavaScript errors here so they show up in App Insights."""
    security.check_and_hit("client_error_ip", security.client_ip())
    body = request.get_json(silent=True) or {}

    def text(key, limit):
        value = body.get(key)
        return value[:limit] if isinstance(value, str) else ""

    log_event("client.error", logging.WARNING, error=text("message", 300),
              source=text("source", 200), line=body.get("line") if isinstance(body.get("line"), int) else None,
              page=text("page", 100), user=user_ref(current_user_id()))
    return "", 204

@app.get("/version")
def version():
    return jsonify(build_info())


@app.get("/telemetry-summary")
def telemetry_summary_endpoint():
    return jsonify(telemetry_summary())

