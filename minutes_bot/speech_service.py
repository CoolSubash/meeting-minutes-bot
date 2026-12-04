"""Audio conversion, speech-to-text, and text-to-speech."""
from __future__ import annotations

import base64
import json
import os
import shutil
import subprocess
import threading
import wave

import azure.cognitiveservices.speech as speechsdk

from .errors import PipelineError

ALLOWED_EXTENSIONS = {"wav", "mp3", "webm", "ogg", "m4a", "aac"}
MAX_AUDIO_SECONDS = 180
RECOGNITION_TIMEOUT_SECONDS = 200
TICKS_PER_SECOND = 10_000_000
VOICES = {"en-US-JennyNeural", "en-US-GuyNeural", "en-US-AriaNeural"}
DEFAULT_VOICE = "en-US-JennyNeural"


def _speech_config() -> speechsdk.SpeechConfig:
    key, region = os.environ.get("AZURE_SPEECH_KEY"), os.environ.get("AZURE_SPEECH_REGION")
    if not key or not region:
        raise PipelineError("Azure Speech is not configured on the server.", 500)
    return speechsdk.SpeechConfig(subscription=key, region=region)


def ffmpeg_path() -> str | None:
    """Use a system ffmpeg if there is one, otherwise the binary bundled by imageio-ffmpeg.

    The bundled binary means App Service does not have to apt-get ffmpeg on every start,
    which used up the F1 plan's daily CPU quota.
    """
    found = shutil.which("ffmpeg")
    if found:
        return found
    try:
        import imageio_ffmpeg

        return imageio_ffmpeg.get_ffmpeg_exe()
    except (ImportError, RuntimeError):
        return None


def prepare_audio(source_path: str, output_path: str) -> str:
    """Convert any supported upload to 16 kHz, 16-bit, mono WAV."""
    ffmpeg = ffmpeg_path()
    if not ffmpeg:
        raise PipelineError("ffmpeg is not installed on the server.", 500)
    command = [
        ffmpeg, "-y", "-loglevel", "error", "-i", source_path,
        "-vn", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", output_path,
    ]
    try:
        subprocess.run(command, check=True, capture_output=True, timeout=60)
    except subprocess.CalledProcessError as exc:
        raise PipelineError("The audio file is damaged or in an unsupported format.", 415) from exc
    except subprocess.TimeoutExpired as exc:
        raise PipelineError("Audio conversion took too long.", 504) from exc

    with wave.open(output_path, "rb") as wav:
        seconds = wav.getnframes() / wav.getframerate()
    if seconds > MAX_AUDIO_SECONDS:
        raise PipelineError("Recordings must be 3 minutes or shorter.", 413)
    return output_path


# Used for the Part H retry: cut rumble below 80 Hz and hiss above 7.6 kHz, reduce
# steady background noise, and even out quiet and loud passages.
ENHANCE_FILTER = "highpass=f=80,lowpass=f=7600,afftdn=nf=-25,dynaudnorm=f=150:g=15"


def enhance_audio(wav_path: str) -> str:
    """Write a cleaned-up copy of a prepared WAV next to it and return its path."""
    ffmpeg = ffmpeg_path()
    if not ffmpeg:
        raise PipelineError("ffmpeg is not installed on the server.", 500)
    output_path = os.path.splitext(wav_path)[0] + "-enhanced.wav"
    command = [
        ffmpeg, "-y", "-loglevel", "error", "-i", wav_path, "-af", ENHANCE_FILTER,
        "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", output_path,
    ]
    try:
        subprocess.run(command, check=True, capture_output=True, timeout=60)
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
        raise PipelineError("Audio clean-up failed.", 500) from exc
    return output_path


def transcribe(wav_path: str, language: str = "en-US") -> dict:
    """Transcribe a WAV file in the given locale, labelling who spoke each sentence.

    ConversationTranscriber is continuous recognition plus speaker separation
    ("diarization"); it works on the free F0 tier and returns the same detailed
    JSON (confidence, word timings) as SpeechRecognizer.
    """
    config = _speech_config()
    config.speech_recognition_language = language
    config.output_format = speechsdk.OutputFormat.Detailed
    config.request_word_level_timestamps()

    try:
        audio = speechsdk.audio.AudioConfig(filename=wav_path)
        recognizer = speechsdk.transcription.ConversationTranscriber(speech_config=config, audio_config=audio)
    except RuntimeError as exc:
        raise PipelineError("The audio format is not supported.", 415) from exc

    done = threading.Event()
    segments: list[dict] = []
    errors: list[str] = []

    def on_recognized(event) -> None:
        if event.result.reason == speechsdk.ResultReason.RecognizedSpeech:
            detail = json.loads(event.result.json)
            best = (detail.get("NBest") or [{}])[0]
            segments.append({"text": event.result.text, "best": best,
                             "speaker": getattr(event.result, "speaker_id", None),
                             "offset": detail.get("Offset", 0), "duration": detail.get("Duration", 0)})

    def on_canceled(event) -> None:
        if event.cancellation_details.reason == speechsdk.CancellationReason.Error:
            errors.append(event.cancellation_details.error_details)
        done.set()

    recognizer.transcribed.connect(on_recognized)
    recognizer.canceled.connect(on_canceled)
    recognizer.session_stopped.connect(lambda _event: done.set())

    recognizer.start_transcribing_async().get()
    finished = done.wait(RECOGNITION_TIMEOUT_SECONDS)
    recognizer.stop_transcribing_async().get()

    if not finished:
        raise PipelineError("Transcription timed out.", 504)
    if errors:
        status = 415 if "SPXERR_INVALID_HEADER" in errors[0] else 502
        raise PipelineError("Azure Speech could not transcribe this audio.", status)
    return _build_result(segments, language)


def _build_result(segments: list[dict], language: str = "en-US") -> dict:
    """Combine recognized segments into one result.

    Overall confidence is the average of segment confidences weighted by word count.
    Empty segments (Azure often returns one for trailing silence, with confidence 0.0)
    are skipped: averaging them in used to halve the score of a clean recording.
    """
    words = []
    weighted, weight = 0.0, 0
    duration = 0.0
    for segment in segments:
        best = segment["best"]
        segment_words = best.get("Words", [])
        if not (segment.get("text") or "").strip():
            continue
        if "Confidence" in best:
            count = max(len(segment_words), 1)
            weighted += best["Confidence"] * count
            weight += count
        for word in segment_words:
            offset = word["Offset"] / TICKS_PER_SECOND
            length = word["Duration"] / TICKS_PER_SECOND
            duration = max(duration, offset + length)
            words.append({
                "word": word["Word"],
                "offset": round(offset, 2),
                "duration": round(length, 2),
                "confidence": word.get("Confidence"),
            })
    turns = speaker_turns(segments)
    return {
        "transcript": " ".join(s["text"] for s in segments if s["text"]).strip(),
        "language": language,
        "duration_seconds": round(duration, 2),
        "confidence": round(weighted / weight, 3) if weight else 0.0,
        "words": words,
        "turns": turns,
        "speakers": len({turn["speaker"] for turn in turns}),
    }


def speaker_turns(segments: list[dict]) -> list[dict]:
    """Group consecutive sentences by the same voice into turns.

    Azure names voices "Guest-1", "Guest-2"... (or "Unknown" when it can't tell yet).
    They become "Speaker 1", "Speaker 2" in order of first appearance; an unknown voice
    is joined to the turn before it. `start` is the turn's character offset in the
    transcript (segments joined by single spaces), so sentences can be traced to a speaker.
    """
    names: dict[str, str] = {}
    turns: list[dict] = []
    position = 0
    for segment in segments:
        text = (segment.get("text") or "").strip()
        if not segment.get("text"):
            continue
        raw = segment.get("speaker")
        if raw and raw != "Unknown":
            names.setdefault(raw, f"Speaker {len(names) + 1}")
        speaker = names.get(raw) if raw else None
        if speaker is None:
            speaker = turns[-1]["speaker"] if turns else "Speaker 1"
        seconds = round(segment.get("offset", 0) / TICKS_PER_SECOND, 1)
        if turns and turns[-1]["speaker"] == speaker:
            turns[-1]["text"] += " " + text
        else:
            turns.append({"speaker": speaker, "start": position, "at": seconds, "text": text})
        position += len(segment["text"]) + 1
    return turns


def synthesize(text: str, voice: str = DEFAULT_VOICE) -> dict:
    """Create the spoken recap as base64-encoded MP3."""
    config = _speech_config()
    config.speech_synthesis_voice_name = voice
    config.set_speech_synthesis_output_format(
        speechsdk.SpeechSynthesisOutputFormat.Audio16Khz32KBitRateMonoMp3
    )
    synthesizer = speechsdk.SpeechSynthesizer(speech_config=config, audio_config=None)
    result = synthesizer.speak_text_async(text).get()
    if result.reason != speechsdk.ResultReason.SynthesizingAudioCompleted:
        raise PipelineError("Azure Text-to-Speech could not create the recap.", 502)
    return {
        "summary_audio": base64.b64encode(result.audio_data).decode("ascii"),
        "char_count": len(text),
        "voice": voice,
    }


def speech_token() -> dict:
    """A 10-minute Speech token for live captions in the browser (the key never leaves the server)."""
    import requests

    key, region = os.environ.get("AZURE_SPEECH_KEY"), os.environ.get("AZURE_SPEECH_REGION")
    if not key or not region:
        raise PipelineError("Live captions aren't set up on this server.", 503)
    try:
        response = requests.post(f"https://{region}.api.cognitive.microsoft.com/sts/v1.0/issueToken",
                                 headers={"Ocp-Apim-Subscription-Key": key}, timeout=10)
        response.raise_for_status()
    except requests.RequestException as exc:
        raise PipelineError("Live captions are unavailable right now.", 502) from exc
    return {"token": response.text, "region": region, "expires_in": 540}
