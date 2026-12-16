"""Submit an application batch and poll for correlated results."""

import asyncio
import os
from uuid import uuid4

from llm_lab.models import BatchItem, BatchSubmit
from llm_lab.retry import RetryPolicy
from llm_lab.sdk import AsyncClient


async def main() -> None:
    async with AsyncClient(
        "http://localhost:8000", token=os.environ["LAB_API_KEY"], retry=RetryPolicy(attempts=3)
    ) as client:
        request = BatchSubmit(
            items=[
                BatchItem(id="openai-stream", case="responses-openai.stream"),
                BatchItem(id="anthropic-tool", case="messages-anthropic.tool_call"),
            ]
        )
        batch = await client.submit_batch(request, idempotency_key=uuid4().hex)
        async with asyncio.timeout(60):
            while batch.status in {"queued", "running"}:
                await asyncio.sleep(0.5)
                batch = await client.batch(batch.id)
        print(batch.model_dump_json(indent=2))


if __name__ == "__main__":
    asyncio.run(main())
