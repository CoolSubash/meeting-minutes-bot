"""Task list, sharing minutes, reminder emails, and account data controls."""
from __future__ import annotations

import hmac
import json
import logging
import os
import re
from datetime import datetime, timedelta, timezone

from flask import Blueprint, Response, jsonify, request, session
from werkzeug.security import check_password_hash

from . import confidence, mailer, security
from .auth import _public_user, require_user
from .errors import PipelineError
from .events import log_event, user_ref
from .storage import get_store

features_bp = Blueprint("features", __name__)

EMAIL = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s]+")
MAX_SHARE_RECIPIENTS = 10


def _owned_meeting(meeting_id: str, user: dict) -> dict:
    meeting = get_store().get(meeting_id)
    if meeting is None or meeting.get("owner_id") != user["id"]:
        raise PipelineError("Meeting not found.", 404)
    return meeting


def _utc_today():
    return datetime.now(timezone.utc).date()


# ---------------------------------------------------------------- My tasks

@features_bp.get("/tasks")
def list_tasks():
    """Every action item from all of your meetings. The page groups them by your local date."""
    user = require_user()
    tasks = []
    for meeting in get_store().meetings_with_items(user["id"]):
        for item in meeting.get("action_items") or []:
            tasks.append({**item, "meeting_id": meeting["id"], "meeting_title": meeting["title"],
                          "meeting_date": meeting["meeting_date"]})
    tasks.sort(key=lambda t: (t.get("done", False), t.get("due_date") or "9999", t["task"].lower()))
    open_count = sum(1 for t in tasks if not t.get("done"))
    return jsonify({"tasks": tasks, "open": open_count, "done": len(tasks) - open_count})


@features_bp.patch("/tasks/<meeting_id>/<item_id>")
def update_task(meeting_id: str, item_id: str):
    """Tick a task done (or not) from the task list without loading the meeting."""
    user = require_user()
    body = request.get_json(silent=True) or {}
    if not isinstance(body.get("done"), bool):
        raise PipelineError("Send JSON with done: true or false.", 400)
    meeting = _owned_meeting(meeting_id, user)
    item = next((i for i in meeting.get("action_items", []) if i["id"] == item_id), None)
    if item is None:
        raise PipelineError("Task not found.", 404)
    item["done"] = body["done"]
    meeting["updated_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    get_store().save(meeting)
    log_event("task.updated", meeting_id=meeting_id, done=item["done"], user=user_ref(user["id"]))
    return jsonify({**item, "meeting_id": meeting_id, "meeting_title": meeting["title"],
                    "meeting_date": meeting["meeting_date"]})


# ---------------------------------------------------------------- share minutes by email

@features_bp.post("/meetings/<meeting_id>/share")
def share_meeting(meeting_id: str):
    user = require_user()
    meeting = _owned_meeting(meeting_id, user)
    body = request.get_json(silent=True) or {}
    raw = body.get("emails")
    if isinstance(raw, str):
        raw = re.split(r"[,\s;]+", raw)
    emails = sorted({str(e).strip().lower() for e in raw or [] if str(e).strip()}) if isinstance(raw, (list, str)) else []
    if not emails:
        raise PipelineError("Add at least one email address.", 400)
    if len(emails) > MAX_SHARE_RECIPIENTS:
        raise PipelineError(f"Share with at most {MAX_SHARE_RECIPIENTS} people at a time.", 400)
    bad = [e for e in emails if not EMAIL.fullmatch(e) or len(e) > 254]
    if bad:
        raise PipelineError(f"This doesn't look like an email address: {bad[0]}", 400)
    note = body.get("note") if isinstance(body.get("note"), str) else ""
    if len(note) > 500:
        raise PipelineError("Keep the note under 500 characters.", 400)
    if not mailer.email_configured():
        raise PipelineError("Email isn't set up on this server.", 503)
    security.check_and_hit("share_user", user["id"])
    sent = mailer.send_minutes(emails, user["name"], user["email"], meeting, note.strip())
    log_event("meeting.shared", meeting_id=meeting_id, recipients=len(emails), sent=sent,
              user=user_ref(user["id"]))
    if not sent:
        raise PipelineError("The email could not be sent. Please try again.", 502)
    return jsonify({"sent": True, "recipients": len(emails)})


# ---------------------------------------------------------------- reminder emails

@features_bp.post("/account/preferences")
def update_preferences():
    user = require_user()
    body = request.get_json(silent=True) or {}
    if not isinstance(body.get("reminders"), bool):
        raise PipelineError("Send JSON with reminders: true or false.", 400)
    user["reminders"] = body["reminders"]
    get_store().save_user(user)
    log_event("account.preferences", reminders=user["reminders"], user=user_ref(user["id"]))
    return jsonify({"user": _public_user(user)})


@features_bp.post("/internal/reminders")
def send_reminders():
    """Called once a day by a scheduled GitHub Action with a shared secret.

    Emails each account (that hasn't turned reminders off) one message listing its open
    tasks due tomorrow. `last_reminder_on` makes a second call on the same day a no-op.
    """
    secret = os.environ.get("REMINDER_SECRET") or ""
    supplied = request.headers.get("Authorization", "").removeprefix("Bearer ")
    if not secret or not hmac.compare_digest(supplied.encode(), secret.encode()):
        raise PipelineError("Not found.", 404)
    dry_run = request.args.get("dry_run") == "1"
    today = _utc_today()
    tomorrow = (today + timedelta(days=1)).isoformat()

    due: dict[str, list[dict]] = {}
    for meeting in get_store().meetings_with_items():
        for item in meeting.get("action_items") or []:
            if item.get("due_date") == tomorrow and not item.get("done"):
                due.setdefault(meeting["owner_id"], []).append({**item, "meeting_title": meeting["title"]})

    link = (os.environ.get("PUBLIC_BASE_URL") or request.host_url).rstrip("/") + "/#/tasks"
    emailed = skipped = 0
    for owner_id, tasks in due.items():
        user = get_store().get_user(owner_id)
        if (user is None or not user.get("reminders", True)
                or user.get("last_reminder_on") == today.isoformat()):
            skipped += 1
            continue
        if not dry_run and mailer.send_task_reminder(user["email"], user["name"], tasks, link):
            user["last_reminder_on"] = today.isoformat()
            get_store().save_user(user)
        emailed += 1
    log_event("reminders.run", accounts=emailed, skipped=skipped, dry_run=dry_run,
              tasks=sum(len(t) for t in due.values()))
    return jsonify({"due_on": tomorrow, "accounts_emailed": emailed, "skipped": skipped, "dry_run": dry_run})


# ---------------------------------------------------------------- your data

@features_bp.get("/account/export")
def export_account():
    """Everything stored about you, as one JSON file."""
    user = require_user()
    meetings = [{k: v for k, v in m.items() if k != "owner_id"} for m in get_store().full_meetings(user["id"])]
    data = {
        "exported_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "account": _public_user(user),
        "meetings": sorted(meetings, key=lambda m: m.get("meeting_date", ""), reverse=True),
        "transcription_log": confidence.rows_for_owner(user["id"]),
    }
    log_event("account.exported", meetings=len(meetings), user=user_ref(user["id"]))
    return Response(json.dumps(data, indent=2, ensure_ascii=False), mimetype="application/json",
                    headers={"Content-Disposition": 'attachment; filename="meeting-minutes-bot-data.json"'})


@features_bp.delete("/account")
def delete_account():
    """Delete the account, every meeting and the transcription log. Needs the password (if any)
    and the email typed out, so it can't happen by accident or from a stolen session alone."""
    user = require_user()
    body = request.get_json(silent=True) or {}
    if str(body.get("confirm") or "").strip().lower() != user["email"]:
        raise PipelineError("Type your email address exactly to confirm.", 400)
    if user.get("password_hash"):
        security.check_and_hit("signin_account", user["id"])
        if not check_password_hash(user["password_hash"], str(body.get("password") or "")):
            log_event("account.delete_refused", logging.WARNING, user=user_ref(user["id"]))
            raise PipelineError("That password isn't right.", 401)
    store = get_store()
    meetings = store.delete_owner(user["id"])
    rows = confidence.delete_owner_rows(user["id"])
    store.delete_user(user["id"])
    session.clear()
    log_event("account.deleted", meetings=meetings, log_rows=rows, user=user_ref(user["id"]))
    return jsonify({"deleted": True, "meetings": meetings})

