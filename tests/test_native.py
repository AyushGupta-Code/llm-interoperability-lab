import json

import httpx
import pytest

from llm_lab.adapters import ProtocolError
from llm_lab.native import Native, Provider

OPAQUE = {"type": "compaction", "encrypted_content": "opaque-fixture", "id": "cmp_mock"}


async def test_openai_native_compact_replays_every_returned_item() -> None:
    retained = {"role": "user", "content": "TUNDRA"}
    retained_call = {"type": "function_call", "call_id": "c", "arguments": "{}", "name": "lookup"}
    retained_result = {"type": "function_call_output", "call_id": "c", "output": "TUNDRA"}
    output = [retained, OPAQUE, retained_call, retained_result]
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.path)
        body = json.loads(request.content)
        assert request.headers["Authorization"] == "Bearer offline"
        if request.url.path.endswith("/compact"):
            assert body["input"][0]["role"] == "user"
            return httpx.Response(200, json={"output": output})
        assert body["input"][:-1] == output
        return httpx.Response(200, json={"output_text": "TUNDRA"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        reply = await Native(client, "https://mock", "openai", "offline").compact_and_replay("test")
        assert reply["output_text"] == "TUNDRA"
    assert seen == ["/v1/responses/compact", "/v1/responses"]


async def test_openai_compaction_requires_an_actual_opaque_item() -> None:
    transport = httpx.MockTransport(lambda _: httpx.Response(200, json={"output": []}))
    async with httpx.AsyncClient(transport=transport) as client:
        with pytest.raises(ProtocolError, match="No opaque compaction item"):
            await Native(client, "https://mock", "openai", "offline").compact_and_replay("test")


@pytest.mark.parametrize("provider", ["openai", "anthropic"])
async def test_provider_native_batch_contract(provider: Provider) -> None:
    batch_path = "/v1/batches" if provider == "openai" else "/v1/messages/batches"
    batch_id = "batch_demo"
    status = (
        {"status": "completed", "output_file_id": "file_out", "error_file_id": "file_error"}
        if provider == "openai"
        else {"processing_status": "ended"}
    )

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if provider == "anthropic":
            assert request.headers["x-api-key"] == "offline"
        elif path == "/v1/files":
            assert b"requests.jsonl" in request.content
            assert b'"custom_id": "second"' in request.content
            return httpx.Response(200, json={"id": "file_in"})
        if path == batch_path:
            body = json.loads(request.content)
            if provider == "openai":
                assert body["input_file_id"] == "file_in"
            else:
                assert [item["custom_id"] for item in body["requests"]] == ["first", "second"]
            return httpx.Response(200, json={"id": batch_id})
        if path == f"{batch_path}/{batch_id}":
            return httpx.Response(200, json=status)
        if path.endswith("/cancel"):
            return httpx.Response(200, json={"id": batch_id})
        good = '{"custom_id":"first","result":{"type":"succeeded"}}\n'
        bad = '{"custom_id":"second","result":{"type":"errored"}}\n'
        if path.endswith("/results"):
            return httpx.Response(200, text=bad + good)
        return httpx.Response(200, text=good if "file_out" in path else bad)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        native = Native(client, "https://mock", provider, "offline")
        await native.submit("test-model", {"first": "prompt", "second": "prompt"})
        assert await native.status(batch_id) == status
        assert (await native.cancel(batch_id))["id"] == batch_id
        results = await native.results(batch_id)
        assert {key: row["result"]["type"] for key, row in results.items()} == {
            "first": "succeeded",
            "second": "errored",
        }


async def test_native_batch_rejects_duplicate_result_correlation() -> None:
    row = '{"custom_id":"duplicated","result":{"type":"succeeded"}}\n'
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: httpx.Response(200, text=row + row))
    ) as client:
        with pytest.raises(ProtocolError, match="duplicate custom_id"):
            await Native(client, "https://mock", "anthropic", "offline").results("batch_demo")


@pytest.mark.gateway
async def test_openai_compaction_through_litellm() -> None:
    import os

    gateway = os.getenv("LAB_TEST_GATEWAY")
    if not gateway:
        pytest.skip("Set LAB_TEST_GATEWAY for pinned gateway tests")
    async with httpx.AsyncClient() as client:
        reply = await Native(
            client, gateway, "openai", os.environ["LITELLM_MASTER_KEY"], gateway=True
        ).compact_and_replay("fixture-openai")
    assert reply["output"][0]["content"][0]["text"] == "TUNDRA"


async def test_anthropic_on_demand_compaction_replays_signed_block() -> None:
    block = {
        "type": "compaction",
        "content": "User's codename is TUNDRA",
        "signature": "fixture-signed",
    }

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/messages"
        assert request.headers["anthropic-beta"] == "compact-2026-09-04"
        assert request.headers["x-api-key"] == "offline"
        body = json.loads(request.content)
        if "compaction" in body:
            assert body["compaction"] == {"type": "summarize"}
            return httpx.Response(200, json={"stop_reason": "compaction", "content": [block]})
        assert body["messages"][0] == {"role": "assistant", "content": [block]}
        return httpx.Response(
            200,
            json={
                "stop_reason": "end_turn",
                "content": [
                    {"type": "text", "text": "TUNDRA"},
                ],
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        reply = await Native(client, "https://mock", "anthropic", "offline").compact_and_replay(
            "test"
        )
    assert reply["content"][0]["text"] == "TUNDRA"
