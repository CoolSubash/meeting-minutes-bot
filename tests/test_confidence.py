"""Part H (Option 2): confidence-aware retry pipeline."""
import io

import pytest

from minutes_bot import app as app_module
from minutes_bot import confidence, pipeline_metrics, storage

TRANSCRIPT = "We decided to launch on Friday. Maya will finish the login page by Thursday."


def stt(confidence_value, language="en-US", words=None, transcript=TRANSCRIPT):
    return {"transcript": transcript, "language": language, "duration_seconds": 6.0,
            "confidence": confidence_value, "words": words or []}


@pytest.fixture(autouse=True)
def isolated_db(monkeypatch, tmp_path):
    monkeypatch.setenv("CONFIDENCE_DB_PATH", str(tmp_path / "confidence.db"))


# ---------------------------------------------------------------- word flags

def test_words_below_070_are_flagged_and_mapped_to_display_tokens():
    words = [
        {"word": "we", "confidence": 0.95, "offset": 0.1},
        {"word": "decided", "confidence": 0.62, "offset": 0.4},
        {"word": "maya", "confidence": 0.55, "offset": 2.0},
        {"word": "login", "confidence": 0.70, "offset": 3.0},  # exactly 0.70 is not flagged
    ]
    result = confidence.flag_low_confidence(stt(0.9, words=words))
    assert [w["word"] for w in result["low_confidence_words"]] == ["decided", "maya"]
    tokens = TRANSCRIPT.split()
    assert [tokens[i] for i in result["low_confidence_tokens"]] == ["decided", "Maya"]


def test_flagged_word_missing_from_display_text_is_listed_but_not_mapped():
    words = [{"word": "tenth", "confidence": 0.4, "offset": 1.0}]
    result = confidence.flag_low_confidence(stt(0.9, words=words, transcript="By December 10th."))
    assert result["low_confidence_words"][0]["word"] == "tenth"
    assert result["low_confidence_tokens"] == []


# ---------------------------------------------------------------- retry decision

def test_no_retry_when_confidence_is_at_or_above_085():
    calls = []

    def fake(path, language="en-US"):
        calls.append(language)
        return stt(0.85, language)

    result = confidence.transcribe_with_retry("a.wav", fake)
    assert calls == ["en-US"]
    assert result["retry"]["attempted"] is False
    assert result["language"] == "en-US"


def test_low_confidence_retries_with_en_gb_and_keeps_the_better_result():
    calls = []

    def fake(path, language="en-US"):
        calls.append(language)
        return stt(0.62 if language == "en-US" else 0.81, language)

    result = confidence.transcribe_with_retry("a.wav", fake)
    assert calls == ["en-US", "en-GB"]
    assert result["language"] == "en-GB"
    assert result["confidence"] == 0.81
    assert result["retry"]["attempted"] is True
    assert result["retry"]["first_confidence"] == 0.62
    assert result["retry"]["retry_confidence"] == 0.81
    assert result["retry"]["chosen_language"] == "en-GB"


def test_retry_that_is_not_better_keeps_the_first_result():
    def fake(path, language="en-US"):
        return stt(0.70 if language == "en-US" else 0.66, language)

    result = confidence.transcribe_with_retry("a.wav", fake)
    assert result["retry"]["attempted"] is True
    assert result["language"] == "en-US"
    assert result["confidence"] == 0.70
    assert "not better" in result["retry"]["reason"]


def test_failed_retry_does_not_fail_the_meeting():
    def fake(path, language="en-US"):
        if language == "en-GB":
            raise RuntimeError("Speech F0 allows one request at a time")
        return stt(0.5, language)

    result = confidence.transcribe_with_retry("a.wav", fake)
    assert result["language"] == "en-US"
    assert result["retry"]["attempted"] is True
    assert result["retry"]["retry_confidence"] is None
    assert "retry failed" in result["retry"]["reason"]


# ---------------------------------------------------------------- SQLite log and /stats

@pytest.fixture
def client(monkeypatch, signed_in):
    monkeypatch.delenv("COSMOS_ENDPOINT", raising=False)
    monkeypatch.delenv("COSMOS_KEY", raising=False)
    storage.reset_store()
    pipeline_metrics.session_log.clear()
    monkeypatch.setattr(app_module, "prepare_audio", lambda source, output: output)
    monkeypatch.setattr(app_module, "analyze_text", lambda text: {
        "key_phrases": [], "entities": [], "sentiment": {"label": "neutral", "score": 0.9}})
    monkeypatch.setattr(app_module, "synthesize", lambda text, voice: {
        "summary_audio": "QUJD", "char_count": len(text), "voice": voice})
    return signed_in(app_module.app.test_client())


def post_audio(client):
    data = {"audio": (io.BytesIO(b"audio"), "m.wav"), "title": "Sprint", "meeting_date": "2026-12-02"}
    return client.post("/process", data=data, content_type="multipart/form-data")


def test_process_returns_retry_details_and_flags(client, monkeypatch):
    words = [{"word": "maya", "confidence": 0.41, "offset": 2.0}]
    monkeypatch.setattr(app_module, "transcribe", lambda path, language="en-US": stt(
        0.39 if language == "en-US" else 0.72, language, words=words))

    body = post_audio(client).get_json()
    assert body["language"] == "en-GB"
    assert body["confidence"] == 0.72
    assert body["retry"]["attempted"] is True
    assert body["low_confidence_words"] == [{"word": "maya", "confidence": 0.41, "offset": 2.0}]
    assert TRANSCRIPT.split()[body["low_confidence_tokens"][0]] == "Maya"


def test_stats_aggregates_every_logged_transcription(client, monkeypatch):
    assert client.get("/stats").get_json()["total_transcriptions"] == 0

    monkeypatch.setattr(app_module, "transcribe", lambda path, language="en-US": stt(0.93, language))
    post_audio(client)
    monkeypatch.setattr(app_module, "transcribe", lambda path, language="en-US": stt(
        0.60 if language == "en-US" else 0.80, language,
        words=[{"word": "maya", "confidence": 0.5, "offset": 1.0}]))
    post_audio(client)

    stats = client.get("/stats").get_json()
    assert stats["total_transcriptions"] == 2
    assert stats["retries"] == 1
    assert stats["retry_rate"] == 0.5
    assert stats["retries_that_improved"] == 1
    assert stats["avg_retry_confidence_change"] == 0.2
    assert stats["avg_confidence"] == round((0.93 + 0.80) / 2, 3)
    assert stats["min_confidence"] == 0.8
    assert stats["low_confidence_words"] == 1
    assert {row["language"] for row in stats["by_language"]} == {"en-US", "en-GB"}
    assert stats["recent"][0]["retried"] == 1


def test_stats_for_my_transcriptions_requires_sign_in(client):
    assert client.get("/stats?scope=mine").status_code == 200
    anonymous = app_module.app.test_client()
    assert anonymous.get("/stats?scope=mine").status_code == 401


# ---------------------------------------------------------------- scoring and audio clean-up

def test_empty_trailing_segment_does_not_drag_confidence_down():
    from minutes_bot.speech_service import _build_result
    word = {"Word": "go", "Offset": 0, "Duration": 1_000_000, "Confidence": 0.8}
    segments = [
        {"text": "We agreed to go.", "best": {"Confidence": 0.78, "Words": [word] * 4}},
        {"text": "", "best": {"Confidence": 0.0, "Words": []}},  # trailing silence
    ]
    assert _build_result(segments)["confidence"] == 0.78


def test_confidence_is_weighted_by_words_per_segment():
    from minutes_bot.speech_service import _build_result
    word = {"Word": "x", "Offset": 0, "Duration": 1, "Confidence": 0.9}
    segments = [
        {"text": "long sentence", "best": {"Confidence": 0.9, "Words": [word] * 9}},
        {"text": "Hm.", "best": {"Confidence": 0.3, "Words": [word]}},
    ]
    assert _build_result(segments)["confidence"] == 0.84  # (0.9*9 + 0.3*1) / 10


def test_retry_uses_cleaned_audio_with_the_en_gb_hint():
    seen = []

    def fake(path, language="en-US"):
        seen.append((path, language))
        return stt(0.6 if language == "en-US" else 0.8, language)

    result = confidence.transcribe_with_retry("a.wav", fake, enhance=lambda path: "a-enhanced.wav")
    assert seen == [("a.wav", "en-US"), ("a-enhanced.wav", "en-GB")]
    assert result["retry"]["retry_audio"] == "enhanced"
    assert result["confidence"] == 0.8


def test_failed_clean_up_still_retries_on_the_original_audio():
    seen = []

    def fake(path, language="en-US"):
        seen.append(path)
        return stt(0.6, language)

    def broken(path):
        raise RuntimeError("ffmpeg missing")

    result = confidence.transcribe_with_retry("a.wav", fake, enhance=broken)
    assert seen == ["a.wav", "a.wav"]
    assert result["retry"]["retry_audio"] == "original"


# ---------------------------------------------------------------- parallel retry

def test_parallel_passes_really_run_at_the_same_time():
    import threading
    both_started = threading.Barrier(2, timeout=5)  # fails unless both passes are in flight together

    def fake(path, language="en-US"):
        both_started.wait()
        return stt(0.6 if language == "en-US" else 0.8, language)

    result = confidence.transcribe_with_retry("a.wav", fake, enhance=lambda p: "a-enhanced.wav", parallel=True)
    assert result["retry"]["attempted"] and result["retry"]["parallel"]
    assert result["confidence"] == 0.8 and result["retry"]["retry_audio"] == "enhanced"


def test_parallel_retry_is_ignored_when_the_first_pass_is_good():
    def fake(path, language="en-US"):
        return stt(0.9 if language == "en-US" else 0.99, language)

    result = confidence.transcribe_with_retry("a.wav", fake, parallel=True)
    assert result["retry"]["attempted"] is False and result["retry"]["retry_confidence"] is None
    assert result["confidence"] == 0.9 and result["language"] == "en-US"


def test_parallel_retry_failure_keeps_the_first_pass():
    def fake(path, language="en-US"):
        if language == "en-GB":
            raise RuntimeError("network")
        return stt(0.6, language)

    result = confidence.transcribe_with_retry("a.wav", fake, parallel=True)
    assert result["retry"]["attempted"] and "retry failed" in result["retry"]["reason"]
    assert result["confidence"] == 0.6
