"""Speaker labels (diarization), naming speakers, and the live-caption token."""
import io
from datetime import date

import pytest

from minutes_bot import app as app_module
from minutes_bot import security, speech_service, storage
from minutes_bot.minutes import extract_minutes
from minutes_bot.speech_service import speaker_turns

SEGMENTS = [
    {"text": "We decided to launch on Friday.", "speaker": "Guest-1", "offset": 0},
    {"text": "Sounds good.", "speaker": "Guest-1", "offset": 30_000_000},
    {"text": "I will finish the login page by Thursday.", "speaker": "Guest-2", "offset": 50_000_000},
    {"text": "Maya will write the notes by Monday.", "speaker": "Unknown", "offset": 90_000_000},
    {"text": "", "speaker": "Guest-1", "offset": 120_000_000},
    {"text": "I will send the budget tomorrow.", "speaker": "Guest-1", "offset": 130_000_000},
]
TRANSCRIPT = " ".join(s["text"] for s in SEGMENTS if s["text"])


def test_turns_group_voices_in_order_and_join_unknown_to_the_previous_turn():
    turns = speaker_turns(SEGMENTS)
    assert [(t["speaker"], t["at"]) for t in turns] == [("Speaker 1", 0.0), ("Speaker 2", 5.0), ("Speaker 1", 13.0)]
    assert turns[1]["text"] == "I will finish the login page by Thursday. Maya will write the notes by Monday."
    for turn in turns:  # `start` points at the turn's first character in the transcript
        assert TRANSCRIPT[turn["start"]:].startswith(turn["text"].split(".")[0])


def test_build_result_reports_turns_and_speaker_count():
    segments = [{**s, "best": {"Confidence": 0.9, "Words": []}} for s in SEGMENTS]
    result = speech_service._build_result(segments)
    assert result["speakers"] == 2 and len(result["turns"]) == 3


def test_i_will_is_owned_by_whoever_said_it():
    items = extract_minutes(TRANSCRIPT, [], date(2026, 12, 3), speaker_turns(SEGMENTS))["action_items"]
    owners = {item["task"]: (item["owner"], item["needs_review"]) for item in items}
    assert owners["Finish the login page"] == ("Speaker 2", True)     # a voice label still needs a name
    assert owners["Write the notes"] == ("Maya", False)
    assert owners["Send the budget"] == ("Speaker 1", True)
    # Without speaker labels "I" stays unassigned, as before.
    plain = extract_minutes(TRANSCRIPT, [], date(2026, 12, 3))["action_items"]
    assert plain[0]["owner"] is None


@pytest.fixture
def client(monkeypatch, signed_in):
    storage.reset_store()
    monkeypatch.setattr(app_module, "prepare_audio", lambda source, output: output)
    monkeypatch.setattr(app_module, "transcribe", lambda path, language="en-US": {
        "transcript": TRANSCRIPT, "language": language, "duration_seconds": 16.0, "confidence": 0.95,
        "words": [], "turns": speaker_turns(SEGMENTS), "speakers": 2})
    monkeypatch.setattr(app_module, "analyze_text", lambda text: {
        "key_phrases": [], "entities": [], "sentiment": {"label": "neutral", "score": 0.9}})
    monkeypatch.setattr(app_module, "synthesize", lambda text, voice: {
        "summary_audio": "QUJD", "char_count": len(text), "voice": voice})
    return signed_in(app_module.app.test_client())


def make_meeting(client):
    data = {"audio": (io.BytesIO(b"audio"), "m.wav"), "title": "Launch", "meeting_date": "2026-12-03"}
    return client.post("/process", data=data, content_type="multipart/form-data").get_json()


def test_meeting_keeps_turns_and_renaming_a_speaker_renames_their_tasks(client):
    meeting = make_meeting(client)
    assert meeting["speakers"] == 2 and meeting["turns"][0]["speaker"] == "Speaker 1"
    updated = client.patch(f"/meetings/{meeting['meeting_id']}", json={"speakers": {"Speaker 2": "Jordan"}}).get_json()
    assert [t["speaker"] for t in updated["turns"]] == ["Speaker 1", "Jordan", "Speaker 1"]
    jordan = next(i for i in updated["action_items"] if i["task"] == "Finish the login page")
    assert jordan["owner"] == "Jordan" and jordan["needs_review"] is False
    markdown = client.get(f"/meetings/{meeting['meeting_id']}/export?format=md").get_data(as_text=True)
    assert "**Jordan:** I will finish the login page" in markdown


def test_same_name_twice_merges_two_voices(client):
    meeting = make_meeting(client)
    updated = client.patch(f"/meetings/{meeting['meeting_id']}",
                           json={"speakers": {"Speaker 1": "Sam", "Speaker 2": "Sam"}}).get_json()
    assert updated["speakers"] == 1 and len(updated["turns"]) == 1
    assert updated["turns"][0]["text"].startswith("We decided") and updated["turns"][0]["text"].endswith("tomorrow.")


@pytest.mark.parametrize("speakers,message", [
    ({"Speaker 9": "Ann"}, "no speaker"),
    ({"Speaker 1": "   "}, "1 to 60"),
    ({"Speaker 1": "x" * 61}, "1 to 60"),
    ("Ann", "Send speakers"),
])
def test_bad_speaker_names_are_refused(client, speakers, message):
    meeting = make_meeting(client)
    response = client.patch(f"/meetings/{meeting['meeting_id']}", json={"speakers": speakers})
    assert response.status_code == 400 and message in response.get_json()["error"]


# ---------------------------------------------------------------- live captions

class FakeTokenResponse:
    text = "short-lived-token"

    def raise_for_status(self):
        pass


def test_speech_token_needs_sign_in_and_hides_the_key(client, monkeypatch):
    import requests
    calls = []
    monkeypatch.setenv("AZURE_SPEECH_KEY", "secret-key")
    monkeypatch.setenv("AZURE_SPEECH_REGION", "eastus")
    monkeypatch.setattr(requests, "post", lambda url, headers, timeout: calls.append((url, headers)) or FakeTokenResponse())
    assert app_module.app.test_client().get("/speech/token").status_code == 401
    response = client.get("/speech/token")
    assert response.get_json() == {"token": "short-lived-token", "region": "eastus", "expires_in": 540}
    assert "secret-key" not in response.get_data(as_text=True)
    assert response.headers["Cache-Control"] == "no-store"
    assert calls[0][0] == "https://eastus.api.cognitive.microsoft.com/sts/v1.0/issueToken"


def test_speech_token_is_rate_limited_and_503_when_not_configured(client, monkeypatch):
    monkeypatch.delenv("AZURE_SPEECH_KEY", raising=False)
    assert client.get("/speech/token").status_code == 503
    security.reset_limits()
    for _ in range(30):
        client.get("/speech/token")
    assert client.get("/speech/token").status_code == 429


def test_csp_allows_only_our_speech_region_websocket(client, monkeypatch):
    monkeypatch.setenv("AZURE_SPEECH_REGION", "eastus")
    assert "connect-src 'self' wss://eastus.stt.speech.microsoft.com;" in client.get("/").headers["Content-Security-Policy"]
    monkeypatch.setenv("AZURE_SPEECH_REGION", "evil.com; script-src *")
    csp = client.get("/").headers["Content-Security-Policy"]
    assert "evil" not in csp and "connect-src 'self';" in csp


def test_auth_me_says_whether_live_captions_work(client, monkeypatch):
    monkeypatch.setenv("AZURE_SPEECH_KEY", "k")
    monkeypatch.setenv("AZURE_SPEECH_REGION", "eastus")
    assert client.get("/auth/me").get_json()["live_captions"] is True
    monkeypatch.delenv("AZURE_SPEECH_KEY")
    assert client.get("/auth/me").get_json()["live_captions"] is False


def test_failed_patch_changes_nothing_and_combined_patch_renames_supplied_owners(client):
    meeting = make_meeting(client)
    url = f"/meetings/{meeting['meeting_id']}"
    bad = client.patch(url, json={"speakers": {"Speaker 2": "Jordan"}, "action_items": "nope"})
    assert bad.status_code == 400
    assert client.get(url).get_json()["turns"][1]["speaker"] == "Speaker 2"      # untouched
    items = client.get(url).get_json()["action_items"]
    updated = client.patch(url, json={"speakers": {"Speaker 2": "Jordan"}, "action_items": items}).get_json()
    assert "Speaker 2" not in [i["owner"] for i in updated["action_items"]]
    assert "Jordan" in [i["owner"] for i in updated["action_items"]]


def test_retried_rename_succeeds_and_search_finds_speaker_names(client):
    meeting = make_meeting(client)
    url = f"/meetings/{meeting['meeting_id']}"
    for _ in range(2):
        assert client.patch(url, json={"speakers": {"Speaker 2": "Jordan"}}).status_code == 200
    assert [m["meeting_id"] for m in client.get("/meetings?q=jordan").get_json()["meetings"]] == [meeting["meeting_id"]]


def test_whitespace_around_segments_keeps_offsets_in_line():
    segments = [{"text": " We will ship it. ", "speaker": "Guest-1"}, {"text": "  I will write the docs. ", "speaker": "Guest-2"}]
    result = speech_service._build_result([{**s, "best": {}} for s in segments])
    second = result["turns"][1]
    assert result["transcript"][second["start"]:] == "I will write the docs."
