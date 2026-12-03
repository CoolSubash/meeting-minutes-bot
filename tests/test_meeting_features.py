"""Search, quick notes, editing action items, and choosing which items go to the calendar."""
import io

import pytest

from minutes_bot import app as app_module
from minutes_bot import storage

TRANSCRIPT = ("We decided to launch on Friday. Maya will finish the login page by Thursday. "
              "Jordan will write the API tests by next Monday.")


@pytest.fixture
def client(monkeypatch, signed_in):
    storage.reset_store()
    monkeypatch.setattr(app_module, "prepare_audio", lambda source, output: output)
    monkeypatch.setattr(app_module, "transcribe", lambda path, language="en-US": {
        "transcript": TRANSCRIPT, "language": language, "duration_seconds": 9.0,
        "confidence": 0.95, "words": []})
    monkeypatch.setattr(app_module, "analyze_text", lambda text: {
        "key_phrases": [], "entities": [], "sentiment": {"label": "neutral", "score": 0.9}})
    monkeypatch.setattr(app_module, "synthesize", lambda text, voice: {
        "summary_audio": "QUJD", "char_count": len(text), "voice": voice})
    return signed_in(app_module.app.test_client())


def make_meeting(client, title="Sprint planning"):
    data = {"audio": (io.BytesIO(b"audio"), "m.wav"), "title": title, "meeting_date": "2026-12-02"}
    return client.post("/process", data=data, content_type="multipart/form-data").get_json()


def test_search_finds_title_owner_task_and_notes(client):
    sprint = make_meeting(client, "Sprint planning")
    retro = make_meeting(client, "Retro")
    client.patch(f"/meetings/{retro['meeting_id']}", json={"notes": "Budget follow-up with finance"})

    def ids(q):
        return [m["meeting_id"] for m in client.get(f"/meetings?q={q}").get_json()["meetings"]]

    assert ids("sprint") == [sprint["meeting_id"]]
    assert set(ids("jordan")) == {sprint["meeting_id"], retro["meeting_id"]}   # owner
    assert set(ids("LOGIN PAGE")) == {sprint["meeting_id"], retro["meeting_id"]}  # task, any case
    assert ids("finance") == [retro["meeting_id"]]                              # notes
    assert ids("nothing-matches") == []
    listed = client.get("/meetings").get_json()["meetings"]
    assert next(m for m in listed if m["meeting_id"] == retro["meeting_id"])["has_notes"] is True


def test_search_is_private_to_the_owner(client, signed_in):
    make_meeting(client, "Secret roadmap")
    stranger = signed_in(app_module.app.test_client(), email="stranger@example.com")
    assert stranger.get("/meetings?q=roadmap").get_json()["meetings"] == []


def test_edit_items_recomputes_review_and_keeps_ids(client):
    meeting = make_meeting(client)
    items = meeting["action_items"]
    items[0]["owner"] = None
    items[1]["due_date"] = "2026-12-09"
    items[1]["done"] = True
    items.append({"task": "Book the demo room", "owner": "Alex", "due_date": "2026-12-08"})
    updated = client.patch(f"/meetings/{meeting['meeting_id']}", json={"action_items": items}).get_json()

    first, second, added = updated["action_items"]
    assert first["id"] == items[0]["id"] and first["needs_review"] is True
    assert second["due_date"] == "2026-12-09" and second["done"] is True
    assert added["id"] not in {first["id"], second["id"]} and added["needs_review"] is False
    assert updated["action_item_count"] == 3
    saved = client.get(f"/meetings/{meeting['meeting_id']}").get_json()
    assert saved["action_items"] == updated["action_items"]


@pytest.mark.parametrize("body", [
    {}, {"title": "  "}, {"notes": "x" * 5001}, {"action_items": "nope"},
    {"action_items": [{"task": ""}]}, {"action_items": [{"task": "x", "due_date": "Friday"}]},
])
def test_invalid_edits_are_rejected(client, body):
    meeting = make_meeting(client)
    assert client.patch(f"/meetings/{meeting['meeting_id']}", json=body).status_code == 400


def test_only_the_owner_can_edit(client, signed_in):
    meeting = make_meeting(client)
    stranger = signed_in(app_module.app.test_client(), email="stranger@example.com")
    assert stranger.patch(f"/meetings/{meeting['meeting_id']}", json={"notes": "hi"}).status_code == 404


def test_calendar_export_includes_only_confirmed_items(client):
    meeting = make_meeting(client)
    first = meeting["action_items"][0]
    ics = client.get(f"/meetings/{meeting['meeting_id']}/export?format=ics&items={first['id']}").get_data(as_text=True)
    assert ics.count("BEGIN:VEVENT") == 1
    assert "Finish the login page" in ics


def test_markdown_export_includes_notes_and_done(client):
    meeting = make_meeting(client)
    items = meeting["action_items"]
    items[0]["done"] = True
    client.patch(f"/meetings/{meeting['meeting_id']}", json={"notes": "Ask about staging", "action_items": items})
    md = client.get(f"/meetings/{meeting['meeting_id']}/export?format=md").get_data(as_text=True)
    assert "## Notes" in md and "Ask about staging" in md and "| Done |" in md
