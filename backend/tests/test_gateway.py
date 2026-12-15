"""ModelGateway against a fake OpenAI-compatible server: the real SDK calls, no network."""

import json
from typing import Any

import httpx2
import pytest
from pydantic import SecretStr

from orin.config import Settings
from orin.gateway import ModelGateway, ProviderError
from orin.registry import BYOK, MUSE_SPARK_OPEN

BYOK_URL = "https://byok.example/v1"


class FakeChatServer:
    """Answers `POST /chat/completions` with a stream, or with an error status per host."""

    def __init__(self) -> None:
        self.requests: list[tuple[str, dict[str, Any], str]] = []
        self.failing_hosts: dict[str, int] = {}

    def handle(self, request: httpx2.Request) -> httpx2.Response:
        host = request.url.host
        body = json.loads(request.content)
        self.requests.append((host, body, request.headers["authorization"]))
        if host in self.failing_hosts:
            return httpx2.Response(self.failing_hosts[host], json={"error": {"message": "no"}})
        # Reasoning models send deltas with empty content first; those must not reach the user.
        deltas = [{"role": "assistant", "content": "", "reasoning": "thinking"}]
        deltas += [{"content": "Hello"}, {"content": f" from {host}"}]
        lines = [
            "data: "
            + json.dumps(
                {
                    "id": "1",
                    "object": "chat.completion.chunk",
                    "created": 0,
                    "model": body["model"],
                    "choices": [{"index": 0, "delta": d, "finish_reason": None}],
                }
            )
            for d in deltas
        ]
        text = "\n\n".join([*lines, "data: [DONE]"]) + "\n\n"
        return httpx2.Response(200, text=text, headers={"content-type": "text/event-stream"})


@pytest.fixture
def server() -> FakeChatServer:
    return FakeChatServer()


def make_gateway(server: FakeChatServer, **overrides: Any) -> ModelGateway:
    settings = Settings(_env_file=None, **overrides)  # pyright: ignore[reportCallIssue]
    client = httpx2.AsyncClient(transport=httpx2.MockTransport(server.handle))
    return ModelGateway(settings, http_client=client)


def byok_settings(**overrides: Any) -> dict[str, Any]:
    return {
        "byok_base_url": BYOK_URL,
        "byok_api_key": SecretStr("synthetic-byok-key"),
        "byok_model": "vendor-model-1",
        **overrides,
    }


async def read(gateway: ModelGateway, target_id: str) -> tuple[str, str]:
    stream = await gateway.open_text_stream(target_id, "be brief", "hi")
    return stream.served_by, "".join([chunk async for chunk in stream.chunks])


async def test_byok_streams_from_the_vendor_on_the_chat_completions_path(server: FakeChatServer):
    gateway = make_gateway(server, **byok_settings())

    assert gateway.configured(BYOK)
    assert await read(gateway, BYOK) == ("byok.example", "Hello from byok.example")
    [(host, body, auth)] = server.requests
    assert (host, body["model"], body["stream"], auth) == (
        "byok.example",
        "vendor-model-1",
        True,
        "Bearer synthetic-byok-key",
    )
    assert body["messages"] == [
        {"role": "system", "content": "be brief"},
        {"role": "user", "content": "hi"},
    ]


@pytest.mark.parametrize("missing", ["byok_base_url", "byok_api_key", "byok_model"])
async def test_byok_needs_all_three_settings(server: FakeChatServer, missing: str):
    gateway = make_gateway(server, **byok_settings(**{missing: None}))

    assert not gateway.configured(BYOK)
    with pytest.raises(ProviderError) as error:
        await gateway.open_text_stream(BYOK, "be brief", "hi")
    assert error.value.kind == "not_configured"
    assert server.requests == []


@pytest.mark.parametrize("url", ["not a url", "ftp://byok.example/v1", "https://", "byok.example"])
async def test_a_malformed_byok_url_leaves_byok_off(server: FakeChatServer, url: str):
    gateway = make_gateway(server, **byok_settings(byok_base_url=url))

    # The gateway still builds (Orin starts); only BYOK is off.
    assert not gateway.configured(BYOK)
    with pytest.raises(ProviderError) as error:
        await gateway.open_text_stream(BYOK, "be brief", "hi")
    assert error.value.kind == "not_configured"
    assert server.requests == []


async def test_byok_rejected_key_is_reported_for_the_fallback_chain(server: FakeChatServer):
    server.failing_hosts["byok.example"] = 401
    gateway = make_gateway(server, **byok_settings())

    with pytest.raises(ProviderError) as error:
        await gateway.open_text_stream(BYOK, "be brief", "hi")
    assert error.value.kind == "auth"


async def test_open_weights_falls_through_to_the_next_host(server: FakeChatServer):
    server.failing_hosts["baseten.example"] = 401
    gateway = make_gateway(
        server,
        baseten_base_url="https://baseten.example/v1",
        baseten_api_key=SecretStr("synthetic-baseten-key"),
        modal_base_url="https://modal.example/v1",
        modal_api_key=SecretStr("synthetic-modal-key"),
    )

    assert await read(gateway, MUSE_SPARK_OPEN) == ("Modal", "Hello from modal.example")
    assert [host for host, _, _ in server.requests] == ["baseten.example", "modal.example"]
    assert not gateway.configured(BYOK)
