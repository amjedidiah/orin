"""Synthetic A2A agents for tests: made-up cards on made-up hosts, served by a mock transport,
so no test reaches the network."""

import copy
import json
from collections.abc import Callable
from typing import Any, cast

import httpx
import pytest
from a2a.utils.signing import create_agent_card_signer
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from google.protobuf.json_format import MessageToDict
from jwt.algorithms import ECAlgorithm

from orin import agent_cards

CARD_URL = "https://atlas.example/.well-known/agent-card.json"
KEYS_URL = "https://atlas.example/keys.json"
# Where example.com points (IANA's example domains): public, and never contacted, since a mock
# transport answers every request.
PUBLIC = ["93.184.215.14"]


def card_json(**changes: Any) -> dict[str, Any]:
    card: dict[str, Any] = {
        "name": "Atlas Research",
        "description": "Finds and summarises papers on a topic.",
        "version": "1.0.0",
        "provider": {"organization": "Example Labs", "url": "https://labs.example"},
        "supportedInterfaces": [
            {
                "url": "https://atlas.example/a2a",
                "protocolBinding": "JSONRPC",
                "protocolVersion": "1.0",
            }
        ],
        "capabilities": {"streaming": False, "pushNotifications": True},
        "defaultInputModes": ["text/plain"],
        "defaultOutputModes": ["text/plain"],
        "skills": [
            {
                "id": "lit",
                "name": "Literature search",
                "description": "Searches papers.",
                "tags": ["research", "papers"],
            },
            {"id": "sum", "name": "Summaries", "description": "Summarises.", "tags": ["writing"]},
        ],
        "securitySchemes": {"bearer": {"httpAuthSecurityScheme": {"scheme": "Bearer"}}},
        "securityRequirements": [{"schemes": {"bearer": {"list": []}}}],
    }
    card.update(changes)
    return card


class SigningKey:
    """An EC key pair that signs cards, with its public half as a JWKS."""

    def __init__(self, kid: str = "k1") -> None:
        self.kid = kid
        self.private = ec.generate_private_key(ec.SECP256R1())

    def pem(self) -> bytes:
        return self.private.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )

    def jwks(self) -> dict[str, Any]:
        jwk = ECAlgorithm.to_jwk(self.private.public_key(), as_dict=True)
        return {"keys": [{**jwk, "kid": self.kid, "alg": "ES256", "use": "sig"}]}

    def sign(self, raw: dict[str, Any], jku: str = KEYS_URL) -> dict[str, Any]:
        card = agent_cards.parse(raw)
        signer = create_agent_card_signer(
            self.pem(), {"alg": "ES256", "typ": "JOSE", "kid": self.kid, "jku": jku}
        )
        return MessageToDict(signer(card))


Handler = Callable[[httpx.Request], httpx.Response]


class FakeWeb:
    """URL → reply for card and key reads; hosts resolve to `addresses` (public by default)."""

    def __init__(self) -> None:
        self.routes: dict[str, Handler | Any] = {}
        self.addresses: dict[str, list[str]] = {}
        self.requests: list[httpx.Request] = []

    def serve(self, url: str, body: Any) -> None:
        self.routes[url] = body

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        # Orin sends to the address it checked, naming the host in the Host header.
        url = request.url.copy_with(host=request.headers["host"].split(":")[0])
        reply = self.routes.get(str(url))
        if reply is None:
            return httpx.Response(404)
        if isinstance(reply, httpx.Response):
            return reply
        if callable(reply):
            return cast(Handler, reply)(request)
        return httpx.Response(200, json=copy.deepcopy(reply))

    async def resolve(self, host: str) -> list[str]:
        return self.addresses.get(host, PUBLIC)

    def client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(self.handle), follow_redirects=False)


@pytest.fixture
def web(monkeypatch: pytest.MonkeyPatch) -> FakeWeb:
    fake = FakeWeb()
    monkeypatch.setattr(agent_cards, "http_client", fake.client)
    monkeypatch.setattr(agent_cards, "resolve", fake.resolve)
    fake.serve(CARD_URL, card_json())
    return fake


def dumps(raw: dict[str, Any]) -> str:
    return json.dumps(raw)
