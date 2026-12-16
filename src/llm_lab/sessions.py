"""Redis-backed sessions with atomic revision checks and request replay."""

import hashlib
import json
from uuid import uuid4

from redis.asyncio import Redis
from redis.exceptions import WatchError

from .models import Message, Session, SessionCreate, SessionUpdate, ToolCall, ToolResult
from .telemetry import CACHE


class Missing(Exception):
    """The requested state does not exist or has expired."""


class Conflict(Exception):
    """The request conflicts with existing state."""


def fingerprint(value: object) -> str:
    """Hash a JSON request with a stable object-key order."""
    data = json.dumps(value, separators=(",", ":"), sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(data.encode()).hexdigest()


def _relationships(history: list[Message]) -> tuple[dict[str, int], dict[str, int]]:
    calls: dict[str, int] = {}
    results: dict[str, int] = {}
    for position, message in enumerate(history):
        for part in message.parts:
            if isinstance(part, ToolCall):
                if part.id in calls:
                    raise ValueError(f"Duplicate tool call ID: {part.id}")
                calls[part.id] = position
            elif isinstance(part, ToolResult):
                if part.id not in calls or part.id in results:
                    raise ValueError(f"Tool result has no unmatched preceding call: {part.id}")
                results[part.id] = position
    return calls, results


def compact(history: list[Message], keep_last_turns: int) -> list[Message]:
    """Trim old turns, retaining instructions and complete or outstanding tool exchanges."""
    calls, results = _relationships(history)
    turns = [index for index, message in enumerate(history) if message.role == "user"]
    if len(turns) <= keep_last_turns:
        return history.copy()
    cutoff = turns[-keep_last_turns]
    while True:
        start = min(
            (
                position
                for call, position in calls.items()
                if call not in results or results[call] >= cutoff
            ),
            default=cutoff,
        )
        if start >= cutoff:
            break
        cutoff = max((turn for turn in turns if turn <= start), default=0)
    return [
        message for message in history[:cutoff] if message.role in {"system", "developer"}
    ] + history[cutoff:]


class Sessions:
    def __init__(self, redis: Redis, *, namespace: str = "llm-lab:v1") -> None:
        self.redis = redis
        self.namespace = namespace

    def _key(self, session_id: str) -> str:
        return f"{self.namespace}:session:{{{session_id}}}"

    async def create(self, body: SessionCreate) -> Session:
        """Create a session with a fixed expiry and optional metadata."""
        result = Session(id=uuid4().hex, ttl=body.ttl, metadata=body.metadata)
        await self.redis.set(self._key(result.id), result.model_dump_json(), ex=body.ttl)
        return result

    async def get(self, session_id: str) -> Session:
        """Recover the latest committed revision by session ID."""
        value = await self.redis.get(self._key(session_id))
        CACHE.labels("session_get", "hit" if value is not None else "miss").inc()
        if value is None:
            raise Missing("Session not found or expired")
        return Session.model_validate_json(value)

    async def update(self, session_id: str, body: SessionUpdate, idem: str) -> Session:
        """Apply an update exactly once per live session and return its original revision."""
        key = self._key(session_id)
        replay_key = f"{key}:update:{hashlib.sha256(idem.encode()).hexdigest()}"
        digest = fingerprint(body.model_dump(mode="json"))
        for _ in range(8):
            try:
                async with self.redis.pipeline(transaction=True) as pipe:
                    await pipe.watch(key, replay_key)
                    stored = await pipe.get(key)
                    if stored is None:
                        raise Missing("Session not found or expired")
                    saved = await pipe.get(replay_key)
                    CACHE.labels("session_replay", "hit" if saved is not None else "miss").inc()
                    if saved:
                        previous = json.loads(saved)
                        if previous["fingerprint"] != digest:
                            raise Conflict(
                                "Idempotency key already used for a different session update"
                            )
                        return Session.model_validate(previous["response"])
                    current = Session.model_validate_json(stored)
                    if current.revision != body.revision:
                        raise Conflict(f"Revision mismatch: current revision is {current.revision}")
                    history = current.history + body.messages
                    if body.keep_last_turns is not None:
                        history = compact(history, body.keep_last_turns)
                    else:
                        _relationships(history)
                    if len(history) > 500:
                        raise ValueError(
                            "Session history exceeds 500 messages; compact the history"
                        )
                    result = Session(
                        id=current.id,
                        ttl=current.ttl,
                        history=history,
                        revision=current.revision + 1,
                        metadata=current.metadata,
                        previous_response_ids={
                            **current.previous_response_ids,
                            **body.previous_response_ids,
                        },
                    )
                    payload = result.model_dump_json()
                    if len(payload.encode()) > 512_000:
                        raise ValueError("Session exceeds 512 KB")
                    ttl = await pipe.pttl(key)
                    if ttl <= 0:
                        raise Missing("Session expired")
                    pipe.multi()  # type: ignore[no-untyped-call]
                    pipe.set(key, payload, xx=True, keepttl=True)
                    pipe.set(
                        replay_key,
                        json.dumps(
                            {"fingerprint": digest, "response": result.model_dump(mode="json")}
                        ),
                        px=ttl,
                    )
                    written, _ = await pipe.execute()
                    if not written:
                        raise Missing("Session expired")
                    return result
            except WatchError:
                continue
        raise Conflict("Concurrent session writes exceeded the retry budget")
