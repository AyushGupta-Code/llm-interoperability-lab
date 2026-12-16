import asyncio
import os
from collections.abc import AsyncIterator
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
from fakeredis.aioredis import FakeRedis
from redis.asyncio import Redis

from llm_lab.api import Settings, create_app
from llm_lab.fixtures import app as fixtures
from llm_lab.models import (
    BatchItem,
    BatchSubmit,
    Message,
    RunRequest,
    SessionCreate,
    SessionUpdate,
    Text,
    ToolCall,
    ToolResult,
)
from llm_lab.retry import RetryPolicy
from llm_lab.sdk import AsyncClient, AuthenticationError, ConflictError, NotFoundError
from llm_lab.sessions import Conflict, Missing, Sessions, compact
from llm_lab.storage import Base, Storage
from llm_lab.suite import CASES, Runner
from llm_lab.transport import Gateway
from llm_lab.worker import Worker


def message(role: str, text: str) -> Message:
    return Message.model_validate({"role": role, "parts": [Text(text=text)]})


async def exercise_session(cache: Redis) -> None:
    sessions = Sessions(cache, namespace=uuid4().hex)
    session = await sessions.create(SessionCreate(metadata={"scope": "deployment-a"}))
    body = SessionUpdate(
        revision=0,
        messages=[message("user", "first")],
        previous_response_ids={"deployment-a/responses": "resp_" + "z" * 200},
    )
    first, second = await asyncio.gather(
        sessions.update(session.id, body, "once"), sessions.update(session.id, body, "once")
    )
    assert first == second
    assert first.revision == 1
    with pytest.raises(Conflict, match="Idempotency key"):
        await sessions.update(session.id, SessionUpdate(revision=1), "once")
    update = SessionUpdate(revision=1, messages=[message("assistant", "reply")])
    changes = await asyncio.gather(
        sessions.update(session.id, update, "a"),
        sessions.update(session.id, update, "b"),
        return_exceptions=True,
    )
    assert sum(isinstance(result, Conflict) for result in changes) == 1
    recovered = await Sessions(cache, namespace=sessions.namespace).get(session.id)
    assert recovered.history == [message("user", "first"), message("assistant", "reply")]
    assert recovered.revision == 2
    assert len(recovered.previous_response_ids["deployment-a/responses"]) == 205
    assert (await sessions.update(session.id, body, "once")).revision == 1


async def test_redis_session_replay_and_revision() -> None:
    async with FakeRedis() as cache:
        await exercise_session(cache)


async def test_session_ttl() -> None:
    async with FakeRedis() as cache:
        sessions = Sessions(cache)
        session = await sessions.create(SessionCreate(ttl=1))
        await asyncio.sleep(1.03)
        with pytest.raises(Missing):
            await sessions.get(session.id)
        with pytest.raises(Missing):
            await sessions.update(session.id, SessionUpdate(revision=0), "after-expiry")


def test_tool_aware_compaction_crosses_cutoff() -> None:
    history = [
        message("system", "guard"),
        message("user", "drop me"),
        message("assistant", "drop me"),
        message("user", "needs weather"),
        Message(role="assistant", parts=[ToolCall(id="call", name="weather", arguments={})]),
        Message(role="tool", parts=[ToolResult(id="call", content="sunny")]),
        message("assistant", "sunny"),
        message("user", "follow-up"),
    ]
    assert compact(history, 2) == [history[0], *history[3:]]
    assert compact(history, 1) == [history[0], history[-1]]
    assert compact(history[:5] + [history[-1]], 1) == [
        history[0],
        history[3],
        history[4],
        history[-1],
    ]


def test_compaction_rejects_orphan_results() -> None:
    with pytest.raises(ValueError, match="no unmatched preceding call"):
        compact([Message(role="tool", parts=[ToolResult(id="absent", content="sunny")])], 1)


@pytest.fixture
async def local_store(tmp_path: Path) -> AsyncIterator[Storage]:
    store = Storage(f"sqlite+aiosqlite:///{tmp_path / 'test.sqlite'}")
    async with store.engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    yield store
    await store.engine.dispose()


async def exercise_storage(store: Storage, cache: Redis) -> None:
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=fixtures)) as provider:
        runner = Runner(Gateway(provider, "http://provider"), "http://provider", "http://provider")
        body = BatchSubmit(
            items=[
                BatchItem(id="valid", case="chat-openai.text"),
                BatchItem(id="invalid", case="unknown-case"),
            ]
        )
        idem = uuid4().hex
        batch = await store.submit(body, idem)
        assert (await store.submit(body, idem)).id == batch.id
        with pytest.raises(Conflict):
            await store.submit(BatchSubmit(items=[body.items[0]]), idem)
        stale = await store.claim(0.001)
        assert stale is not None and stale.id == batch.id
        await asyncio.sleep(0.02)
        assert await Worker(store, cache, runner).once()
        assert not await store.finish(stale)
        done = await store.batch(batch.id)
        assert done.status == "completed"
        assert done.results["valid"].status == "pass"
        assert done.errors == {"invalid": "Unknown case: unknown-case"}
        cancelled = await store.submit(body, uuid4().hex)
        assert (await store.cancel(cancelled.id)).status == "cancelled"
        assert (await store.cancel(cancelled.id)).status == "cancelled"
        assert await store.claim(60) is None
        report = await runner.run([CASES["chat-openai.text"]])
        await store.save_report(report)
        assert await store.report(report.id) == report


async def test_batch_and_report_storage(local_store: Storage) -> None:
    async with FakeRedis() as cache:
        await exercise_storage(local_store, cache)


@pytest.mark.storage
async def test_real_redis_postgres() -> None:
    db_url = os.getenv("LAB_TEST_DATABASE_URL")
    redis_url = os.getenv("LAB_TEST_REDIS_URL")
    if not db_url or not redis_url:
        pytest.skip("Set the database and Redis test URLs")
    store = Storage(db_url)
    try:
        async with Redis.from_url(redis_url) as cache:
            await exercise_session(cache)
            await exercise_storage(store, cache)
    finally:
        await store.engine.dispose()


async def test_sdk_against_api(local_store: Storage) -> None:
    async with (
        FakeRedis() as cache,
        httpx.AsyncClient(transport=httpx.ASGITransport(app=fixtures)) as provider,
    ):
        runner = Runner(Gateway(provider, "http://provider"), "http://provider", "http://provider")
        api = create_app(
            Settings(token="test-token"), storage=local_store, redis=cache, runner=runner
        )
        async with api.router.lifespan_context(api):
            transport = httpx.ASGITransport(app=api)
            async with AsyncClient("http://lab", transport=transport) as anonymous:
                with pytest.raises(AuthenticationError):
                    await anonymous.report("missing")
            async with AsyncClient(
                "http://lab", token="test-token", transport=transport, retry=RetryPolicy(attempts=2)
            ) as client:
                with pytest.raises(NotFoundError):
                    await client.report("missing")
                first = await client.run(RunRequest(cases=["chat-openai.text"]))
                assert first.results[0].status == "pass"
                assert await client.report(first.id) == first
                assert first.results[0].endpoint == "/v1/chat/completions"
                assert "/v1/chat/completions" in await client.report_markdown(first.id)
                session = await client.create_session()
                update = SessionUpdate(revision=0, messages=[message("user", "hello")])
                applied = await client.update_session(session.id, update, idempotency_key="1")
                assert applied == await client.session(session.id)
                with pytest.raises(ConflictError):
                    await client.update_session(session.id, update, idempotency_key="2")
                result = await client.submit_batch(
                    BatchSubmit(items=[BatchItem(id="request-a", case="chat-openai.text")]),
                    idempotency_key="batch-1",
                )
                async with asyncio.timeout(5):
                    while result.status != "completed":
                        await asyncio.sleep(0.01)
                        result = await client.batch(result.id)
                assert result.results["request-a"].status == "pass"


async def test_history_continues_through_http_after_fallback_compaction() -> None:
    from llm_lab.models import Dialect, Request

    history = [
        message("system", "lab-system-instruction"),
        message("user", "remove this historical turn"),
        message("assistant", "old answer"),
        message("user", "lookup the weather"),
        Message(
            role="assistant", parts=[ToolCall(id="call_weather", name="weather", arguments={})]
        ),
        Message(role="tool", parts=[ToolResult(id="call_weather", content="sunny")]),
        message("assistant", "It is sunny."),
        message("user", "Where was it sunny?"),
    ]
    async with (
        FakeRedis() as cache,
        httpx.AsyncClient(transport=httpx.ASGITransport(app=fixtures)) as provider,
    ):
        sessions = Sessions(cache)
        session = await sessions.create(SessionCreate())
        before = await sessions.update(
            session.id, SessionUpdate(revision=0, messages=history), "init"
        )
        after = await sessions.update(
            session.id, SessionUpdate(revision=1, keep_last_turns=2), "trim"
        )
        assert len(after.history) == len(history) - 2
        gateway = Gateway(provider, "http://provider")
        for source, marker in ((before, "bdf0"), (after, "bdf1")):
            wire_history = [*source.history, message("user", f"[lab:text:{marker}] Continue.")]
            request = Request(model="fixture", messages=wire_history)
            assert (await gateway.execute(Dialect.CHAT, request, marker)).reply.finish == "stop"
            response = await provider.get(f"http://provider/trace/{marker}")
            wire = response.json()[0]["body"]["messages"]
            assert wire[0] == {"role": "system", "content": "lab-system-instruction"}
            call = next(row["tool_calls"][0] for row in wire if "tool_calls" in row)
            result = next(row for row in wire if row["role"] == "tool")
            assert call["id"] == result["tool_call_id"] == "call_weather"
            assert result["content"] == "sunny"
            assert ("remove this historical turn" in str(wire)) == (source is before)


@pytest.mark.storage
async def test_postgres_workers_claim_once_and_cancel_preserves_checkpoint() -> None:
    db_url = os.getenv("LAB_TEST_DATABASE_URL")
    if not db_url:
        pytest.skip("Set a PostgreSQL test URL")
    store = Storage(db_url)
    try:
        body = BatchSubmit(
            items=[
                BatchItem(id="first", case="chat-openai.text"),
                BatchItem(id="second", case="chat-openai.stream"),
            ]
        )
        batch = await store.submit(body, uuid4().hex)
        first, second = await asyncio.gather(store.claim(60), store.claim(60))
        claimed = first or second
        assert claimed is not None and claimed.id == batch.id
        assert (first is None) != (second is None)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=fixtures)) as client:
            runner = Runner(Gateway(client, "http://fixture"), "http://fixture", "http://fixture")
            result = await runner.observe(CASES[body.items[0].case])
        assert await store.record(claimed, "first", result, 60)
        cancelled = await store.cancel(batch.id)
        assert cancelled.status == "cancelled"
        assert cancelled.results == {"first": result}
        assert not await store.record(claimed, "second", result, 60)
        assert not await store.finish(claimed)
    finally:
        await store.engine.dispose()
