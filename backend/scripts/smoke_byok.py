"""Manual check: send one prompt to the bring-your-own-key model (BYOK_* in `.env`).

Run from `backend/`: `uv run python scripts/smoke_byok.py`
"""

import asyncio

from orin.config import get_settings
from orin.gateway import ModelGateway
from orin.registry import BYOK


async def main() -> None:
    gateway = ModelGateway(get_settings())
    stream = await gateway.open_text_stream(
        BYOK,
        "Answer in one short sentence.",
        "What is Orin's job as a personal AI router?",
    )
    async for chunk in stream.chunks:
        print(chunk, end="", flush=True)
    print(f"\n(served by {stream.served_by})")


if __name__ == "__main__":
    asyncio.run(main())
