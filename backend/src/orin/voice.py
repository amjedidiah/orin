"""Speech in and out: Muse Voice Transcribe for voice notes and the web app's microphone, and an
optional OpenAI-compatible speech API for spoken replies."""

import io
import json
import wave
from typing import Any

import av
import httpx
from av.error import FFmpegError  # pyright: ignore[reportMissingModuleSource]

from orin.config import Settings

# Meta's file transcription takes WAV with mono 16-bit PCM at 16 or 24 kHz, at most 10 minutes.
SAMPLE_RATE = 16_000
MAX_SECONDS = 10 * 60
MAX_AUDIO_BYTES = 25 * 1024 * 1024
TIMEOUT = httpx.Timeout(120.0, connect=10.0)


class VoiceError(Exception):
    """Audio Orin couldn't read, or a speech service that failed."""


class NotConfigured(VoiceError):
    pass


def to_wav(audio: bytes) -> bytes:
    """Any audio container Orin is likely to get (Telegram's Ogg Opus, a browser's WebM, MP3,
    M4A, WAV) as the WAV the transcription API accepts."""
    pcm = bytearray()
    try:
        with av.open(io.BytesIO(audio), mode="r") as container:
            if not container.streams.audio:
                raise VoiceError("no audio in that file")
            resampler = av.AudioResampler(format="s16", layout="mono", rate=SAMPLE_RATE)
            for frame in container.decode(audio=0):
                for out in resampler.resample(frame):
                    pcm += bytes(out.planes[0])[: out.samples * 2]
                if len(pcm) > MAX_SECONDS * SAMPLE_RATE * 2:
                    raise VoiceError("voice notes can be 10 minutes at most")
            for out in resampler.resample(None):
                pcm += bytes(out.planes[0])[: out.samples * 2]
    except FFmpegError as error:
        raise VoiceError("that isn't audio Orin can read") from error
    if not pcm:
        raise VoiceError("the recording was empty")
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(SAMPLE_RATE)
        wav.writeframes(bytes(pcm))
    return buffer.getvalue()


async def transcribe(
    settings: Settings, audio: bytes, transport: httpx.AsyncBaseTransport | None = None
) -> str:
    """The words in `audio`, through Muse Voice Transcribe on the Meta Model API."""
    if settings.model_api_key is None:
        raise NotConfigured("MODEL_API_KEY is not set, so voice can't be transcribed")
    request: dict[str, Any] = {
        # Diarization mode is the documented file mode; its top-level transcript holds every word.
        "mode": "DIARIZATION",
        "model": settings.transcribe_model,
        "audioEncoding": "WAV",
    }
    files = {
        "request": (None, json.dumps(request), "application/json"),
        "audio": ("audio.wav", to_wav(audio), "audio/wav"),
    }
    url = settings.meta_api_base_url.rstrip("/") + "/asr/transcribe"
    headers = {"Authorization": f"Bearer {settings.model_api_key.get_secret_value()}"}
    try:
        async with httpx.AsyncClient(timeout=TIMEOUT, transport=transport) as http:
            response = await http.post(url, files=files, headers=headers)
            response.raise_for_status()
            text = response.json()["transcript"]
    except (httpx.HTTPError, KeyError, TypeError, ValueError) as error:
        raise VoiceError(f"transcription failed: {error}") from error
    if not isinstance(text, str):
        raise VoiceError("transcription failed: no transcript in the response")
    return text.strip()


def speech_configured(settings: Settings) -> bool:
    return bool(settings.speech_base_url and settings.speech_model)


async def speak(
    settings: Settings, text: str, transport: httpx.AsyncBaseTransport | None = None
) -> bytes:
    """`text` read aloud as Ogg Opus (what Telegram plays as a voice note), through any
    OpenAI-compatible /audio/speech API."""
    if not (settings.speech_base_url and settings.speech_model):
        raise NotConfigured("set SPEECH_BASE_URL and SPEECH_MODEL for spoken replies")
    key = settings.speech_api_key
    headers = {"Authorization": f"Bearer {key.get_secret_value()}"} if key else {}
    body = {
        "model": settings.speech_model,
        "voice": settings.speech_voice,
        "input": text[:4000],
        "response_format": "opus",
    }
    url = settings.speech_base_url.rstrip("/") + "/audio/speech"
    try:
        async with httpx.AsyncClient(timeout=TIMEOUT, transport=transport) as http:
            response = await http.post(url, json=body, headers=headers)
            response.raise_for_status()
    except httpx.HTTPError as error:
        raise VoiceError(f"speech failed: {error}") from error
    return response.content
