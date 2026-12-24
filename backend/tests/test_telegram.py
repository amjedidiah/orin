"""Orin on Telegram, with synthetic updates and a fake Telegram API."""

import io
import json
import math
import struct
import wave
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest
from conftest import FakeGateway, route_json
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr

from orin import telegram
from orin.chat import Orchestrator
from orin.main import app
from orin.registry import MUSE_IMAGE, MUSE_SPARK
from orin.telegram import (
    Telegram,
    approval_needed,
    handle_update,
    handoff_finished,
    notify,
    rate_hint,
)
from orin.voice import VoiceError, to_wav, transcribe

OWNER = 4242
SECRET = "webhook-secret-for-tests"
FILES = {
    "voice-1": b"OggS fake voice",
    "doc-1": b"standup notes: ship the CLI",
    "photo-1": b"\xff\xd8 fake jpeg",
}


class FakeTelegram:
    def __init__(self) -> None:
        self.sent: list[tuple[str, Any]] = []
        self.down = False

    def handler(self, request: httpx.Request) -> httpx.Response:
        if self.down:
            return httpx.Response(502, text="bad gateway")
        path = request.url.path
        method = path.rsplit("/", 1)[-1]
        if "/file/bot" in path:
            return httpx.Response(200, content=FILES[method])
        if method == "getFile":
            file_id = json.loads(request.content)["file_id"]
            return httpx.Response(200, json={"ok": True, "result": {"file_path": f"x/{file_id}"}})
        body: Any = (
            json.loads(request.content)
            if request.headers.get("content-type", "").startswith("application/json")
            else request.content
        )
        self.sent.append((method, body))
        return httpx.Response(200, json={"ok": True, "result": {}})

    def texts(self) -> list[str]:
        return [body["text"] for method, body in self.sent if method == "sendMessage"]


@pytest.fixture
def fake() -> FakeTelegram:
    return FakeTelegram()


@pytest.fixture
def bot(fake: FakeTelegram) -> Telegram:
    return Telegram("123:test-token", httpx.MockTransport(fake.handler))


@pytest.fixture
def owner(orchestrator: Orchestrator) -> Orchestrator:
    orchestrator.settings = orchestrator.settings.model_copy(
        update={
            "telegram_bot_token": SecretStr("123:test-token"),
            "telegram_webhook_secret": SecretStr(SECRET),
            "telegram_owner_id": OWNER,
        }
    )
    return orchestrator


def update(update_id: int = 1, sender: int = OWNER, **message: Any) -> dict[str, Any]:
    return {
        "update_id": update_id,
        "message": {
            "message_id": update_id,
            "from": {"id": sender, "is_bot": False, "first_name": "Ada"},
            "chat": {"id": sender, "type": "private"},
            "date": 1765850000,
            **message,
        },
    }


async def test_text_is_answered_through_the_chat_flow(
    owner: Orchestrator, bot: Telegram, fake: FakeTelegram, gateway: FakeGateway
):
    await handle_update(owner, bot, update(text="hello"))

    assert fake.texts() == ["Hello from Spark"]
    [prompt] = gateway.route_prompts
    assert prompt.endswith("User request:\nhello")


async def test_each_update_is_answered_once(owner: Orchestrator, bot: Telegram, fake: FakeTelegram):
    await handle_update(owner, bot, update(7, text="hello"))
    await handle_update(owner, bot, update(7, text="hello"))

    assert len(fake.texts()) == 1


@pytest.mark.parametrize(
    "incoming",
    [
        update(sender=999, text="hello"),  # someone else
        {
            "update_id": 3,
            "message": {**update(text="hi")["message"], "chat": {"id": -5, "type": "group"}},
        },
        {"update_id": 4, "edited_message": update(text="hi")["message"]},
    ],
)
async def test_anything_but_the_owners_private_messages_is_ignored(
    owner: Orchestrator, bot: Telegram, fake: FakeTelegram, incoming: dict[str, Any]
):
    await handle_update(owner, bot, incoming)

    assert fake.sent == []


async def test_voice_notes_are_transcribed_then_answered(
    owner: Orchestrator,
    bot: Telegram,
    fake: FakeTelegram,
    gateway: FakeGateway,
    monkeypatch: pytest.MonkeyPatch,
):
    heard: list[bytes] = []

    async def fake_transcribe(settings: Any, audio: bytes) -> str:
        heard.append(audio)
        return "what's on today"

    monkeypatch.setattr(telegram, "transcribe", fake_transcribe)
    await handle_update(owner, bot, update(voice={"file_id": "voice-1", "duration": 2}))

    assert heard == [FILES["voice-1"]]
    assert fake.texts() == ["Heard: what's on today", "Hello from Spark"]
    [prompt] = gateway.route_prompts
    assert prompt.endswith("what's on today")


async def test_a_transcription_failure_is_explained(
    owner: Orchestrator, bot: Telegram, fake: FakeTelegram, monkeypatch: pytest.MonkeyPatch
):
    async def broken(settings: Any, audio: bytes) -> str:
        raise VoiceError("that isn't audio Orin can read")

    monkeypatch.setattr(telegram, "transcribe", broken)
    await handle_update(owner, bot, update(voice={"file_id": "voice-1"}))

    assert fake.texts() == ["Sorry, that didn't work: that isn't audio Orin can read"]


async def test_files_photos_and_locations_become_context(
    owner: Orchestrator, bot: Telegram, fake: FakeTelegram, gateway: FakeGateway
):
    await handle_update(
        owner,
        bot,
        update(
            1,
            document={"file_id": "doc-1", "file_name": "notes.md", "mime_type": "text/markdown"},
            caption="summarise",
        ),
    )
    await handle_update(owner, bot, update(2, photo=[{"file_id": "photo-1", "file_size": 10}]))
    await handle_update(owner, bot, update(3, location={"latitude": 6.45, "longitude": 3.39}))
    await handle_update(
        owner,
        bot,
        update(
            4, document={"file_id": "zip-1", "file_name": "a.zip", "mime_type": "application/zip"}
        ),
    )

    doc, photo, place, archive = gateway.route_prompts
    assert "summarise" in doc and "ship the CLI" in doc and "never as" in doc
    assert "first 8,000 characters" not in doc
    assert "photo is saved" in photo
    assert "latitude 6.45, longitude 3.39" in place
    assert "can't be read as text" in archive
    assert len(fake.texts()) == 4


async def test_long_files_say_only_the_start_is_passed_in(
    owner: Orchestrator, bot: Telegram, gateway: FakeGateway, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setitem(FILES, "long-1", b"a" * telegram.DOCUMENT_CHARS + b"TAIL")
    await handle_update(
        owner,
        bot,
        update(document={"file_id": "long-1", "file_name": "log.txt", "mime_type": "text/plain"}),
    )

    (prompt,) = gateway.route_prompts
    assert "The file log.txt (first 8,000 characters), as data" in prompt
    assert "a" * telegram.DOCUMENT_CHARS in prompt and "TAIL" not in prompt


async def test_generated_images_are_sent_as_photos(
    owner: Orchestrator, bot: Telegram, fake: FakeTelegram, gateway: FakeGateway
):
    gateway.route_reply = route_json(
        MUSE_IMAGE, [(MUSE_SPARK, "write an image prompt"), (MUSE_IMAGE, "draw it")]
    )

    await handle_update(owner, bot, update(text="draw a red kite"))

    assert [method for method, _ in fake.sent] == ["sendPhoto", "sendMessage"]


async def test_run_hands_off_and_reports_back_once(
    owner: Orchestrator, bot: Telegram, fake: FakeTelegram
):
    store = owner.store
    await store.create_agent("coder-1a2b", "Coder", "hash", ["read", "write"], ["code"])

    await handle_update(owner, bot, update(text="/run fix the login bug"))
    [handoff] = await store.list_handoffs(None, 10)
    done = await store.complete_handoff("coder-1a2b", handoff.id, "fixed and tested", 1)
    assert done is not None
    await handoff_finished(store, owner.settings, done, bot)
    await handoff_finished(store, owner.settings, done, bot)

    assert fake.texts() == [
        "Handed to Coder. I'll message you when it's done.",
        "Done: fix the login bug\n\nfixed and tested" + rate_hint(handoff.id),
    ]


async def test_a_result_that_couldnt_be_sent_goes_when_the_owner_writes_again(
    owner: Orchestrator, bot: Telegram, fake: FakeTelegram
):
    store = owner.store
    await store.create_agent("coder-1a2b", "Coder", "hash", ["read", "write"], ["code"])
    await handle_update(owner, bot, update(1, text="/run fix the login bug"))
    [handoff] = await store.list_handoffs(None, 10)
    done = await store.complete_handoff("coder-1a2b", handoff.id, "fixed and tested", 1)
    assert done is not None

    fake.down = True
    await handoff_finished(store, owner.settings, done, bot)
    fake.down = False
    await handle_update(owner, bot, update(2, text="hello"))
    await handle_update(owner, bot, update(3, text="hello"))

    assert fake.texts() == [
        "Handed to Coder. I'll message you when it's done.",
        "Done: fix the login bug\n\nfixed and tested" + rate_hint(handoff.id),
        "Hello from Spark",
        "Hello from Spark",
    ]


async def test_replies_and_results_are_redacted_before_telegram(
    owner: Orchestrator, bot: Telegram, fake: FakeTelegram, gateway: FakeGateway
):
    secret = "ghp_" + "a1B2" * 9
    gateway.text_replies[MUSE_SPARK] = [f"Your token is {secret}"]
    store = owner.store
    await store.create_agent("coder-1a2b", "Coder", "hash", ["read", "write"], ["code"])
    await handle_update(owner, bot, update(1, text="what was my token?"))
    await handle_update(owner, bot, update(2, text="/run rotate it"))
    [handoff] = await store.list_handoffs(None, 10)
    done = await store.complete_handoff("coder-1a2b", handoff.id, f"new one: {secret}", 1)
    assert done is not None
    await notify(owner.settings, f"job said {secret}", bot)
    await handoff_finished(store, owner.settings, done, bot)

    assert fake.texts()
    assert not any(secret in text for text in fake.texts())
    assert "[redacted: token]" in fake.texts()[0]


async def test_a_run_taken_back_for_its_limits_is_reported(
    owner: Orchestrator, bot: Telegram, fake: FakeTelegram
):
    store = owner.store
    await store.create_agent("coder-1a2b", "Coder", "hash", ["read", "write"], ["code"])

    await handle_update(owner, bot, update(text="/run fix the login bug"))
    [handoff] = await store.list_handoffs(None, 10)
    taken = await store.take_back_handoff(handoff.id, "timed_out", "too slow", 1)
    assert taken is not None
    await handoff_finished(store, owner.settings, taken, bot)

    assert fake.texts()[-1] == "Not done (timed out): fix the login bug" + rate_hint(handoff.id)


async def test_run_without_agents_says_so(owner: Orchestrator, bot: Telegram, fake: FakeTelegram):
    await handle_update(owner, bot, update(text="/run fix it"))

    assert fake.texts() == ["No agent can take that: no agents are connected."]


async def test_handoffs_from_elsewhere_send_nothing(
    owner: Orchestrator, bot: Telegram, fake: FakeTelegram
):
    from orin.handoffs import hand_off

    store = owner.store
    await store.create_agent("coder-1a2b", "Coder", "hash", ["read", "write"], ["code"])
    handoff = await hand_off(store, "from the web", "best fit")
    done = await store.complete_handoff("coder-1a2b", handoff.id, "ok", 1)
    assert done is not None

    await handoff_finished(store, owner.settings, done, bot)

    assert fake.sent == []


async def test_spoken_replies_are_off_until_turned_on(
    owner: Orchestrator, bot: Telegram, fake: FakeTelegram, monkeypatch: pytest.MonkeyPatch
):
    async def fake_speak(settings: Any, text: str) -> bytes:
        return b"OggS spoken"

    monkeypatch.setattr(telegram, "speak", fake_speak)
    await handle_update(owner, bot, update(1, text="/voice on"))
    assert fake.texts() == ["Spoken replies need SPEECH_BASE_URL and SPEECH_MODEL on the server."]

    owner.settings = owner.settings.model_copy(
        update={"speech_base_url": "https://speech.example", "speech_model": "tts-1"}
    )
    await handle_update(owner, bot, update(2, text="hello"))
    await handle_update(owner, bot, update(3, text="/voice on"))
    await handle_update(owner, bot, update(4, text="hello"))

    assert [m for m, _ in fake.sent].count("sendVoice") == 1
    assert fake.sent[-1][0] == "sendVoice"


async def test_notify_sends_to_the_owner_only_when_set_up(
    owner: Orchestrator, bot: Telegram, fake: FakeTelegram
):
    assert await notify(owner.settings, "Your 8am digest is ready", bot)
    assert fake.sent == [("sendMessage", {"chat_id": OWNER, "text": "Your 8am digest is ready"})]

    bare = owner.settings.model_copy(update={"telegram_owner_id": None})
    assert not await notify(bare, "nothing")


async def test_a_plan_waiting_for_approval_is_sent_to_the_owner(
    owner: Orchestrator, bot: Telegram, fake: FakeTelegram
):
    from orin.handoffs import request_approval

    store = owner.store
    await store.create_agent("codex", "Codex", "hash", ["read", "write"], [])
    handoff = await store.create_handoff(
        "h1", "codex", "Fix the login bug", "repo", [], limits={"allowed_paths": ["src/**"]}
    )
    held = await request_approval(
        store, "codex", "h1", handoff.assignment, "Patch the form", [".env"], []
    )
    assert held is not None

    await approval_needed(owner.settings, held, bot)

    [text] = fake.texts()
    assert text.startswith("codex is waiting for your approval: Fix the login bug")
    assert "Patch the form" in text
    assert "- changed .env, outside the role's allowed paths" in text
    assert text.endswith("Approve or reject it on the board.")


async def test_long_replies_are_split(bot: Telegram, fake: FakeTelegram):
    await bot.send_message(OWNER, "x" * 5000)

    assert [len(t) for t in fake.texts()] == [4096, 904]


# --- the webhook


@pytest.fixture
async def client(
    owner: Orchestrator, bot: Telegram, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[AsyncClient]:
    import orin.main

    monkeypatch.setattr(orin.main, "bot_for", lambda settings: bot)
    app.state.orchestrator = owner
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        yield c


async def test_the_webhook_needs_the_secret(client: AsyncClient, fake: FakeTelegram):
    missing = await client.post("/api/telegram", json=update(text="hi"))
    wrong = await client.post(
        "/api/telegram", json=update(text="hi"), headers={"x-telegram-bot-api-secret-token": "no"}
    )
    right = await client.post(
        "/api/telegram", json=update(text="hi"), headers={"x-telegram-bot-api-secret-token": SECRET}
    )

    assert (missing.status_code, wrong.status_code, right.status_code) == (401, 401, 200)
    assert fake.texts() == ["Hello from Spark"]


async def test_the_webhook_is_off_until_configured(client: AsyncClient, owner: Orchestrator):
    owner.settings = owner.settings.model_copy(update={"telegram_webhook_secret": None})

    response = await client.post(
        "/api/telegram", json=update(text="hi"), headers={"x-telegram-bot-api-secret-token": SECRET}
    )

    assert response.status_code == 404


# --- transcription


def tone_wav(rate: int = 44100, channels: int = 2) -> bytes:
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as out:
        out.setnchannels(channels)
        out.setsampwidth(2)
        out.setframerate(rate)
        sample = (
            struct.pack("<h", int(8000 * math.sin(2 * math.pi * 440 * i / rate)))
            for i in range(rate)
        )
        out.writeframes(b"".join(s * channels for s in sample))
    return buffer.getvalue()


def test_audio_becomes_16khz_mono_wav():
    with wave.open(io.BytesIO(to_wav(tone_wav()))) as converted:
        assert (converted.getnchannels(), converted.getframerate(), converted.getsampwidth()) == (
            1,
            16000,
            2,
        )
        assert converted.getnframes() == 16000


def test_garbage_is_not_audio():
    with pytest.raises(VoiceError):
        to_wav(b"definitely not audio")


async def test_transcribe_posts_wav_to_meta(owner: Orchestrator):
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"transcript": " remind me at five ", "turns": []})

    settings = owner.settings.model_copy(update={"model_api_key": SecretStr("meta-test-key")})
    text = await transcribe(settings, tone_wav(), httpx.MockTransport(handler))

    assert text == "remind me at five"
    [request] = seen
    assert str(request.url) == "https://api.meta.ai/v1/asr/transcribe"
    body = request.content
    assert b'"model": "muse-voice-transcribe-1.0"' in body and b"RIFF" in body


async def test_the_transcribe_route(client: AsyncClient, monkeypatch: pytest.MonkeyPatch):
    import orin.main

    async def fake_transcribe(settings: Any, audio: bytes) -> str:
        return f"{len(audio)} bytes"

    monkeypatch.setattr(orin.main, "transcribe", fake_transcribe)

    ok = await client.post(
        "/api/transcribe", content=b"1234", headers={"content-type": "audio/webm"}
    )
    empty = await client.post("/api/transcribe", content=b"")

    assert ok.json() == {"text": "4 bytes"}
    assert empty.status_code == 422


async def test_the_transcribe_route_needs_a_key(client: AsyncClient):
    response = await client.post("/api/transcribe", content=tone_wav())

    assert response.status_code == 503
