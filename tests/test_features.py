"""My tasks, sharing minutes, reminder emails, export and account deletion."""
import io
from datetime import date

import pytest

from minutes_bot import app as app_module
from minutes_bot import confidence, features, mailer, storage

TRANSCRIPT = ("We decided to launch on Friday. Maya will finish the login page by Thursday. "
              "Jordan will write the API tests by next Monday.")


@pytest.fixture
def client(monkeypatch, signed_in):
    storage.reset_store()
    monkeypatch.setattr(app_module, "prepare_audio", lambda source, output: output)
    monkeypatch.setattr(app_module, "transcribe", lambda path, language="en-US": {
        "transcript": TRANSCRIPT, "language": language, "duration_seconds": 9.0, "confidence": 0.95, "words": []})
    monkeypatch.setattr(app_module, "analyze_text", lambda text: {
        "key_phrases": [], "entities": [], "sentiment": {"label": "neutral", "score": 0.9}})
    monkeypatch.setattr(app_module, "synthesize", lambda text, voice: {
        "summary_audio": "QUJD", "char_count": len(text), "voice": voice})
    return signed_in(app_module.app.test_client())


@pytest.fixture
def emails(monkeypatch):
    sent = []
    monkeypatch.setattr(mailer, "email_configured", lambda: True)
    monkeypatch.setattr(mailer, "send_minutes", lambda to, name, sender, meeting, note: sent.append(
        {"kind": "minutes", "to": to, "reply_to": sender, "title": meeting["title"], "note": note}) or True)
    monkeypatch.setattr(mailer, "send_task_reminder", lambda to, name, tasks, link: sent.append(
        {"kind": "reminder", "to": to, "tasks": [t["task"] for t in tasks], "link": link}) or True)
    return sent


def make_meeting(client, title="Sprint planning"):
    data = {"audio": (io.BytesIO(b"audio"), "m.wav"), "title": title, "meeting_date": "2026-12-02"}
    return client.post("/process", data=data, content_type="multipart/form-data").get_json()


# ---------------------------------------------------------------- tasks

def test_tasks_list_every_meeting_and_can_be_ticked_done(client):
    first, second = make_meeting(client, "Sprint"), make_meeting(client, "Retro")
    body = client.get("/tasks").get_json()
    assert body["open"] == 4 and body["done"] == 0
    assert {t["meeting_title"] for t in body["tasks"]} == {"Sprint", "Retro"}
    task = body["tasks"][0]
    assert client.patch(f"/tasks/{task['meeting_id']}/{task['id']}", json={"done": True}).get_json()["done"] is True
    body = client.get("/tasks").get_json()
    assert body["open"] == 3 and body["tasks"][-1]["done"] is True        # done items sort last
    meeting = client.get(f"/meetings/{task['meeting_id']}").get_json()
    assert next(i for i in meeting["action_items"] if i["id"] == task["id"])["done"] is True
    assert first and second


def test_tasks_are_private(client, signed_in):
    task = (make_meeting(client) and client.get("/tasks").get_json()["tasks"][0])
    other = signed_in(app_module.app.test_client(), email="other@example.com")
    assert other.get("/tasks").get_json()["tasks"] == []
    assert other.patch(f"/tasks/{task['meeting_id']}/{task['id']}", json={"done": True}).status_code == 404
    assert app_module.app.test_client().get("/tasks").status_code == 401


@pytest.mark.parametrize("body", [{}, {"done": "yes"}])
def test_task_update_needs_a_boolean(client, body):
    task = (make_meeting(client) and client.get("/tasks").get_json()["tasks"][0])
    assert client.patch(f"/tasks/{task['meeting_id']}/{task['id']}", json=body).status_code == 400


# ---------------------------------------------------------------- share

def test_share_emails_the_minutes_with_reply_to_the_sender(client, emails):
    meeting = make_meeting(client)
    response = client.post(f"/meetings/{meeting['meeting_id']}/share",
                           json={"emails": "maya@example.com, Jordan@Example.com", "note": "Notes from today"})
    assert response.get_json() == {"sent": True, "recipients": 2}
    assert emails == [{"kind": "minutes", "to": ["jordan@example.com", "maya@example.com"],
                       "reply_to": "tester@example.com", "title": "Sprint planning", "note": "Notes from today"}]


@pytest.mark.parametrize("payload,message", [
    ({"emails": ""}, "at least one"),
    ({"emails": "not-an-email"}, "doesn't look like"),
    ({"emails": [f"p{n}@example.com" for n in range(11)]}, "at most 10"),
    ({"emails": "a@example.com", "note": "x" * 501}, "500"),
])
def test_share_validates_input(client, emails, payload, message):
    meeting = make_meeting(client)
    response = client.post(f"/meetings/{meeting['meeting_id']}/share", json=payload)
    assert response.status_code == 400 and message in response.get_json()["error"]
    assert emails == []


def test_share_is_owner_only_and_rate_limited(client, emails, signed_in):
    meeting = make_meeting(client)
    other = signed_in(app_module.app.test_client(), email="other@example.com")
    assert other.post(f"/meetings/{meeting['meeting_id']}/share", json={"emails": "a@b.co"}).status_code == 404
    for _ in range(20):
        client.post(f"/meetings/{meeting['meeting_id']}/share", json={"emails": "a@b.co"})
    assert client.post(f"/meetings/{meeting['meeting_id']}/share", json={"emails": "a@b.co"}).status_code == 429


# ---------------------------------------------------------------- reminders

def test_reminders_email_tasks_due_tomorrow_once_a_day(client, emails, monkeypatch):
    monkeypatch.setenv("REMINDER_SECRET", "s3cret-value")
    monkeypatch.setattr(features, "_utc_today", lambda: date(2026, 12, 2))    # tomorrow = Dec 3
    make_meeting(client)  # "by Thursday" from Wed Dec 2 -> due Dec 3
    anonymous = app_module.app.test_client()
    assert anonymous.post("/internal/reminders").status_code == 404                       # no secret
    assert anonymous.post("/internal/reminders", headers={"Authorization": "Bearer wrong"}).status_code == 404
    auth = {"Authorization": "Bearer s3cret-value"}

    body = anonymous.post("/internal/reminders", headers=auth).get_json()
    assert body["due_on"] == "2026-12-03" and body["accounts_emailed"] == 1
    assert emails[0]["to"] == "tester@example.com" and emails[0]["tasks"] == ["Finish the login page"]
    assert emails[0]["link"].endswith("/#/tasks")
    assert anonymous.post("/internal/reminders", headers=auth).get_json()["accounts_emailed"] == 0  # same day
    assert len(emails) == 1


def test_reminders_respect_the_off_switch(client, emails, monkeypatch):
    monkeypatch.setenv("REMINDER_SECRET", "s3cret-value")
    monkeypatch.setattr(features, "_utc_today", lambda: date(2026, 12, 2))
    make_meeting(client)
    assert client.post("/account/preferences", json={"reminders": False}).get_json()["user"]["reminders"] is False
    body = app_module.app.test_client().post("/internal/reminders",
                                             headers={"Authorization": "Bearer s3cret-value"}).get_json()
    assert body["accounts_emailed"] == 0 and body["skipped"] == 1 and emails == []


# ---------------------------------------------------------------- export and delete

def test_export_contains_my_meetings_and_log_only(client, signed_in):
    meeting = make_meeting(client)
    other = signed_in(app_module.app.test_client(), email="other@example.com")
    make_meeting(other, "Not mine")
    response = client.get("/account/export")
    assert "attachment" in response.headers["Content-Disposition"]
    data = response.get_json()
    assert data["account"]["email"] == "tester@example.com"
    assert [m["id"] for m in data["meetings"]] == [meeting["meeting_id"]]
    assert all("owner_id" not in m for m in data["meetings"])
    log = data["transcription_log"]
    assert meeting["meeting_id"] in [row["meeting_id"] for row in log]
    assert len({row["owner_id"] for row in log}) == 1 and "Not mine" not in str(log)


def test_delete_account_needs_email_and_password_then_removes_everything(client):
    meeting = make_meeting(client)
    assert client.delete("/account", json={"confirm": "wrong@example.com", "password": "a-long-password"}).status_code == 400
    assert client.delete("/account", json={"confirm": "tester@example.com", "password": "nope"}).status_code == 401
    response = client.delete("/account", json={"confirm": "Tester@Example.com", "password": "a-long-password"})
    assert response.get_json() == {"deleted": True, "meetings": 1}
    assert client.get("/auth/me").get_json()["user"] is None
    assert storage.get_store().get(meeting["meeting_id"]) is None
    assert confidence.rows_for_owner(meeting.get("owner_id", "x")) == []
    assert client.post("/auth/signin", json={"email": "tester@example.com", "password": "a-long-password"}).status_code == 401
