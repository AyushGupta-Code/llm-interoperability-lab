import asyncio
import json

import httpx
import pytest

from llm_lab.fixtures import app
from llm_lab.models import Dialect, Report
from llm_lab.retry import RetryPolicy
from llm_lab.sdk import Client, RateLimitError, TransportError
from llm_lab.suite import ROUTES, probe_request
from llm_lab.telemetry import cost_usd
from llm_lab.transport import CircuitOpen, Gateway, ProviderError


async def test_fallback_routes_only_transient_errors() -> None:
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app)) as client:
        gateway = Gateway(client, "http://fixture")
        route = ROUTES[0]
        request = probe_request(route, "fallback", "ff111").model_copy(
            update={"model": "fail-route"}
        )
        outcome = await gateway.fallback(Dialect.CHAT, request, "ff111", "healthy-route")
        assert outcome.reply.model == "healthy-route"
        captured = (await client.get("http://fixture/trace/ff111")).json()
        assert [row["body"]["model"] for row in captured] == ["fail-route", "healthy-route"]
        invalid = probe_request(route, "bad_request", "ff112")
        with pytest.raises(ProviderError):
            await gateway.fallback(Dialect.CHAT, invalid, "ff112", "healthy-route")
        assert len((await client.get("http://fixture/trace/ff112")).json()) == 1


async def test_circuit_opens_and_allows_one_half_open_probe() -> None:
    calls = 0

    async def handler(_: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx.Response(503, json={"error": {"message": "unavailable"}})
        await asyncio.sleep(0.02)
        return httpx.Response(
            200,
            json={
                "id": "reply",
                "model": "mock",
                "choices": [
                    {"message": {"content": "ok"}, "finish_reason": "stop"},
                ],
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        gateway = Gateway(client, "http://fixture", breaker_threshold=1, cooldown=0.015)
        request = probe_request(ROUTES[0], "text", "abc")
        with pytest.raises(ProviderError):
            await gateway.execute(Dialect.CHAT, request, "abc")
        with pytest.raises(CircuitOpen):
            await gateway.execute(Dialect.CHAT, request, "abc")
        await asyncio.sleep(0.02)
        selected = asyncio.create_task(gateway.execute(Dialect.CHAT, request, "abc"))
        await asyncio.sleep(0)
        with pytest.raises(CircuitOpen):
            await gateway.execute(Dialect.CHAT, request, "abc")
        assert (await selected).reply.finish == "stop"
        assert (await gateway.execute(Dialect.CHAT, request, "abc")).reply.finish == "stop"
        assert calls == 3


@pytest.mark.parametrize("failure", ["rate_limit", "timeout"])
def test_sdk_retries_reads_with_authentication(failure: str) -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        assert request.headers["Authorization"] == "Bearer lab-test"
        assert request.extensions["timeout"]["read"] == 3
        if calls == 1:
            if failure == "timeout":
                raise httpx.ReadTimeout("testing deadline")
            return httpx.Response(429, headers={"retry-after": "0"}, json={"detail": "slow"})
        return httpx.Response(200, json={"id": "run", "created_at": "test", "results": []})

    with Client(
        "http://test",
        token="lab-test",
        timeout=3,
        retry=RetryPolicy(attempts=2),
        transport=httpx.MockTransport(handler),
    ) as client:
        assert client.report("run") == Report(id="run", created_at="test", results=[])
    assert calls == 2


def test_sdk_does_not_repeat_run_post() -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        assert json.loads(request.content) == {"cases": []}
        return httpx.Response(429, json={"detail": "capacity"})

    with Client(
        "http://test", retry=RetryPolicy(attempts=2), transport=httpx.MockTransport(handler)
    ) as client:
        with pytest.raises(RateLimitError):
            client.run()
    assert calls == 1


def test_sdk_raises_typed_transport_error() -> None:
    def handler(_: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("isolated")

    with Client("http://test", transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(TransportError, match="isolated"):
            client.report("run")


def test_retry_after_is_bounded_and_cost_requires_rates() -> None:
    policy = RetryPolicy(attempts=5, backoff=0.1, max_delay=2)
    assert policy.delay(0, "90") == 2
    assert policy.delay(1, "invalid") == 0.2
    assert policy.delay(0, "Wed, 21 Oct 2015 07:28:00 GMT") == 0
    assert cost_usd(1_000, 500, (2.0, 10.0)) == 0.007
