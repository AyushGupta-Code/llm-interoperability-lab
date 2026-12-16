"""Batch worker with Redis wakeups and PostgreSQL recovery polling."""

import asyncio
import logging
from collections.abc import Awaitable
from dataclasses import dataclass
from typing import cast

from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy.exc import SQLAlchemyError

from .models import BatchSubmit
from .storage import Storage
from .suite import CASES, Runner

logger = logging.getLogger(__name__)


@dataclass
class Worker:
    storage: Storage
    redis: Redis
    runner: Runner
    queue: str = "llm-lab:v1:batch-wakeup"
    poll: float = 1
    lease: float = 60

    async def wake(self, batch_id: str) -> None:
        try:
            async with self.redis.pipeline(transaction=True) as pipe:
                pipe.lpush(self.queue, batch_id)
                pipe.ltrim(self.queue, 0, 999)
                await pipe.execute()
        except RedisError:
            logger.warning(
                "Redis queue notification failed for %s; SQL polling remains active", batch_id
            )

    async def once(self) -> bool:
        row = await self.storage.claim(self.lease)
        if row is None:
            return False
        batch = BatchSubmit.model_validate(row.payload)
        for item in batch.items:
            if item.id in row.results or item.id in row.errors:
                continue
            state = await self.storage.batch(row.id)
            if state.status != "running":
                return True
            case = CASES.get(item.case)
            outcome = await self.runner.observe(case) if case else f"Unknown case: {item.case}"
            if not await self.storage.record(row, item.id, outcome, self.lease):
                return True
        await self.storage.finish(row)
        return True

    async def run(self) -> None:
        while True:
            try:
                if not await self.once():
                    try:
                        await cast(
                            Awaitable[object], self.redis.blpop([self.queue], timeout=self.poll)
                        )
                    except RedisError:
                        logger.warning("Redis queue unavailable; using SQL polling")
                        await asyncio.sleep(self.poll)
            except SQLAlchemyError:
                logger.exception("Batch storage unavailable or claim failed")
                await asyncio.sleep(self.poll)
