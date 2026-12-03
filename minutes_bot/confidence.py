"""Part H (Option 2): confidence-aware transcription.

- Words below LOW_WORD_CONFIDENCE are flagged so the UI can highlight them.
- A transcript below RETRY_BELOW is sent to Azure Speech again with RETRY_LANGUAGE
  (a different language-model hint) on a cleaned-up copy of the audio, and the attempt
  with the higher overall confidence is kept.
- Every transcription and retry decision is logged to SQLite; GET /stats aggregates it.
"""
from __future__ import annotations

import os
import re
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

LOW_WORD_CONFIDENCE = 0.70
RETRY_BELOW = 0.85
PRIMARY_LANGUAGE = "en-US"
RETRY_LANGUAGE = "en-GB"

_lock = threading.Lock()
_NON_WORD = re.compile(r"[^\w']+")


# ---------------------------------------------------------------- word flags

def _normalize(token: str) -> str:
    return _NON_WORD.sub("", token.lower())


def flag_low_confidence(stt: dict) -> dict:
    """Mark low-confidence words and map them onto the display transcript.

    Azure returns lexical words ("december", "tenth") while the transcript is display
    text ("December 10th."), so the mapping walks both in order and only marks a display
    token when its normalized form matches the flagged word.
    """
    words = stt.get("words") or []
    low = [w for w in words
           if w.get("confidence") is not None and w["confidence"] < LOW_WORD_CONFIDENCE]

    tokens = stt.get("transcript", "").split()
    flagged_tokens: list[int] = []
    cursor = 0
    for word in low:
        target = _normalize(word["word"])
        for index in range(cursor, len(tokens)):
            if _normalize(tokens[index]) == target:
                flagged_tokens.append(index)
                cursor = index + 1
                break

    return {
        **stt,
        "low_confidence_words": [
            {"word": w["word"], "confidence": round(w["confidence"], 3), "offset": w.get("offset")}
            for w in low
        ],
        "low_confidence_tokens": flagged_tokens,
    }


# ---------------------------------------------------------------- retry

def transcribe_with_retry(wav_path: str, transcribe: Callable[..., dict],
                          enhance: Callable[[str], str] | None = None,
                          parallel: bool = False) -> dict:
    """Run STT; if overall confidence is below RETRY_BELOW, retry with RETRY_LANGUAGE.

    When `enhance` is given, the retry uses the cleaned-up audio it returns. If the
    clean-up fails, the retry still runs on the original audio.

    With `parallel=True` the retry pass starts at the same time as the first pass
    (speech-to-text is ~90% of a meeting's processing time, and most real recordings
    score below 0.85). Its result is still only used when the first pass is below
    RETRY_BELOW, so the decision is exactly the sequential one, about twice as fast.
    """
    def retry_pass() -> tuple[dict | None, str, Exception | None]:
        path, audio = wav_path, "original"
        if enhance is not None:
            try:
                path, audio = enhance(wav_path), "enhanced"
            except Exception:  # noqa: BLE001 - fall back to the original audio
                pass
        try:
            return transcribe(path, language=RETRY_LANGUAGE), audio, None
        except Exception as error:  # noqa: BLE001 - a failed retry must not fail the meeting
            return None, audio, error

    pool = ThreadPoolExecutor(max_workers=1) if parallel else None
    try:
        early = pool.submit(retry_pass) if pool else None
        first = transcribe(wav_path)
        first.setdefault("language", PRIMARY_LANGUAGE)
        retry = {
            "attempted": False,
            "threshold": RETRY_BELOW,
            "first_language": first["language"],
            "first_confidence": first["confidence"],
            "retry_language": None,
            "retry_confidence": None,
            "chosen_language": first["language"],
            "reason": f"confidence {first['confidence']:.2f} >= {RETRY_BELOW}",
            "retry_audio": None,
            "parallel": parallel,
        }
        chosen = first

        if first["transcript"] and first["confidence"] < RETRY_BELOW:
            retry["attempted"] = True
            retry["retry_language"] = RETRY_LANGUAGE
            second, retry["retry_audio"], error = early.result() if early else retry_pass()
            if second is None:
                retry["reason"] = f"retry failed ({type(error).__name__}); kept {first['language']}"
            else:
                second.setdefault("language", RETRY_LANGUAGE)
                retry["retry_confidence"] = second["confidence"]
                if second["transcript"] and second["confidence"] > first["confidence"]:
                    chosen = second
                    retry["reason"] = (f"{RETRY_LANGUAGE} scored {second['confidence']:.2f} "
                                       f"> {first['confidence']:.2f}")
                else:
                    retry["reason"] = (f"{RETRY_LANGUAGE} scored {second['confidence']:.2f}, "
                                       f"not better than {first['confidence']:.2f}")
            retry["chosen_language"] = chosen["language"]
        elif early:
            early.result()  # the pass ran alongside; wait so its audio file is not removed under it
    finally:
        if pool:
            pool.shutdown(wait=False)

    return {**flag_low_confidence(chosen), "retry": retry}


# ---------------------------------------------------------------- SQLite log

def db_path() -> Path:
    configured = os.environ.get("CONFIDENCE_DB_PATH")
    if configured:
        return Path(configured)
    # /home survives restarts on App Service; locally keep it next to the project.
    if os.environ.get("WEBSITE_SITE_NAME"):
        return Path("/home/data/confidence.db")
    return Path(__file__).resolve().parent.parent / "instance" / "confidence.db"


SCHEMA = """
CREATE TABLE IF NOT EXISTS transcriptions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL,
    meeting_id TEXT,
    owner_id TEXT,
    word_count INTEGER NOT NULL,
    low_word_count INTEGER NOT NULL,
    first_language TEXT NOT NULL,
    first_confidence REAL NOT NULL,
    retried INTEGER NOT NULL,
    retry_language TEXT,
    retry_confidence REAL,
    chosen_language TEXT NOT NULL,
    final_confidence REAL NOT NULL,
    reason TEXT NOT NULL
)
"""


def _connect() -> sqlite3.Connection:
    path = db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path, timeout=10)
    connection.row_factory = sqlite3.Row
    connection.execute(SCHEMA)
    return connection


def log_transcription(stt: dict, meeting_id: str | None = None, owner_id: str | None = None) -> None:
    retry = stt["retry"]
    row = (
        datetime.now(timezone.utc).isoformat(timespec="seconds"),
        meeting_id, owner_id,
        len(stt.get("words") or []), len(stt.get("low_confidence_words") or []),
        retry["first_language"], retry["first_confidence"],
        int(retry["attempted"]), retry["retry_language"], retry["retry_confidence"],
        retry["chosen_language"], stt["confidence"], retry["reason"],
    )
    with _lock, closing(_connect()) as connection, connection:
        connection.execute(
            "INSERT INTO transcriptions (created_at, meeting_id, owner_id, word_count, low_word_count,"
            " first_language, first_confidence, retried, retry_language, retry_confidence,"
            " chosen_language, final_confidence, reason) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            row,
        )


def confidence_stats(owner_id: str | None = None) -> dict:
    where, params = ("WHERE owner_id = ?", (owner_id,)) if owner_id else ("", ())
    with _lock, closing(_connect()) as connection:
        summary = connection.execute(f"""
            SELECT COUNT(*) AS total,
                   AVG(final_confidence) AS avg_final, MIN(final_confidence) AS min_final,
                   MAX(final_confidence) AS max_final, AVG(first_confidence) AS avg_first,
                   SUM(retried) AS retries,
                   SUM(CASE WHEN retried = 1 AND chosen_language != first_language THEN 1 ELSE 0 END)
                       AS retries_improved,
                   AVG(CASE WHEN retried = 1 AND retry_confidence IS NOT NULL
                            THEN retry_confidence - first_confidence END) AS avg_retry_gain,
                   SUM(low_word_count) AS low_words, SUM(word_count) AS words,
                   SUM(CASE WHEN final_confidence < ? THEN 1 ELSE 0 END) AS below_threshold
            FROM transcriptions {where}""", (RETRY_BELOW, *params)).fetchone()
        by_language = connection.execute(f"""
            SELECT chosen_language AS language, COUNT(*) AS count,
                   AVG(final_confidence) AS avg_confidence
            FROM transcriptions {where} GROUP BY chosen_language ORDER BY count DESC""",
            params).fetchall()
        recent = connection.execute(f"""
            SELECT created_at, first_language, first_confidence, retried, retry_language,
                   retry_confidence, chosen_language, final_confidence, low_word_count, reason
            FROM transcriptions {where} ORDER BY id DESC LIMIT 10""", params).fetchall()

    total = summary["total"] or 0

    def r(value):
        return round(value, 3) if value is not None else None

    return {
        "scope": "user" if owner_id else "all",
        "thresholds": {"low_word_confidence": LOW_WORD_CONFIDENCE, "retry_below": RETRY_BELOW,
                       "retry_language": RETRY_LANGUAGE},
        "total_transcriptions": total,
        "avg_confidence": r(summary["avg_final"]),
        "avg_first_attempt_confidence": r(summary["avg_first"]),
        "min_confidence": r(summary["min_final"]),
        "max_confidence": r(summary["max_final"]),
        "below_retry_threshold": summary["below_threshold"] or 0,
        "retries": summary["retries"] or 0,
        "retry_rate": r((summary["retries"] or 0) / total) if total else 0.0,
        "retries_that_improved": summary["retries_improved"] or 0,
        "avg_retry_confidence_change": r(summary["avg_retry_gain"]),
        "low_confidence_words": summary["low_words"] or 0,
        "low_confidence_word_rate": r((summary["low_words"] or 0) / summary["words"])
        if summary["words"] else 0.0,
        "by_language": [{"language": row["language"], "count": row["count"],
                         "avg_confidence": r(row["avg_confidence"])} for row in by_language],
        "recent": [dict(row) for row in recent],
    }


def rows_for_owner(owner_id: str) -> list[dict]:
    """Every logged transcription of one account (for "download my data")."""
    with _lock, closing(_connect()) as db:
        db.row_factory = sqlite3.Row
        rows = db.execute("SELECT * FROM transcriptions WHERE owner_id = ? ORDER BY id", (owner_id,)).fetchall()
    return [dict(row) for row in rows]


def delete_owner_rows(owner_id: str) -> int:
    with _lock, closing(_connect()) as db:
        deleted = db.execute("DELETE FROM transcriptions WHERE owner_id = ?", (owner_id,)).rowcount
        db.commit()
    return deleted
