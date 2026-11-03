"""Manual check: send one prompt to Muse Spark Open on the configured open-weights hosts.

Run from `backend/`: `uv run python scripts/smoke_open.py`
"""

import asyncio

from orin.config import get_settings
from orin.gateway import ModelGateway
from orin.registry import MUSE_SPARK_OPEN


async def main() -> None:
    gateway = ModelGateway(get_settings())
    print(f"hosts, in order: {', '.join(gateway.open_weights_host_names()) or 'none'}")
    stream = await gateway.open_text_stream(
        MUSE_SPARK_OPEN,
        "Answer in one short sentence.",
        "What is Orin's job as a personal AI router?",
    )
    async for chunk in stream.chunks:
        print(chunk, end="", flush=True)
    print(f"\n(served by {stream.served_by})")


if __name__ == "__main__":
    asyncio.run(main())
