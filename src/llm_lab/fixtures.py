"""Deterministic HTTP providers with bounded, fixture-only request capture."""

import asyncio
import json
import re
from collections import OrderedDict
from collections.abc import AsyncIterator

from fastapi import FastAPI, HTTPException
from fastapi.responses import JSONResponse, StreamingResponse

from .adapters import Wire
from .models import Dialect

MARKER = re.compile(r"\[lab:([a-z0-9_-]+):([a-f0-9]+)\]")
TRACE_LIMIT = 512
MODEL = "fixture"
CALL = "call_lab_weather"
ARGUMENTS = {"city": "São Paulo"}
USAGE = {"input_tokens": 12, "output_tokens": 4}
CHAT_USAGE = {"prompt_tokens": 12, "completion_tokens": 4, "total_tokens": 16}

app = FastAPI(title="Deterministic Lab Fixtures")
traces: OrderedDict[str, list[Wire]] = OrderedDict()


def _chat_call() -> Wire:
    return {
        "id": CALL,
        "type": "function",
        "function": {
            "name": "weather",
            "arguments": json.dumps(ARGUMENTS, ensure_ascii=False),
        },
    }


def reply(dialect: Dialect, feature: str, model: str = MODEL) -> Wire:
    """Generate the reference fixture response for a supported feature."""
    text = '{"status":"ok"}' if feature in {"schema", "bad_schema"} else "fixture-ok"
    if feature == "bad_schema":
        text = '{"status":0}'
    tool = feature in {"tool_call", "tool_stream"}
    limit = feature == "length"
    if dialect == Dialect.CHAT:
        message: Wire = {"role": "assistant", "content": None if tool else text}
        if tool:
            message["tool_calls"] = [_chat_call()]
        return {
            "id": "chatcmpl_lab",
            "object": "chat.completion",
            "created": 1730000000,
            "model": model,
            "usage": CHAT_USAGE,
            "choices": [
                {
                    "index": 0,
                    "message": message,
                    "finish_reason": "tool_calls" if tool else "length" if limit else "stop",
                }
            ],
        }
    if dialect == Dialect.RESPONSES:
        item: Wire = {
            "id": "msg_lab",
            "type": "message",
            "role": "assistant",
            "status": "completed",
            "content": [
                {"type": "output_text", "text": text, "annotations": []},
            ],
        }
        if tool:
            item = {
                "id": "fc_lab",
                "type": "function_call",
                "call_id": CALL,
                "name": "weather",
                "arguments": json.dumps(ARGUMENTS, ensure_ascii=False),
                "status": "completed",
            }
        if feature == "unknown_item":
            item = {"type": "lab_unknown"}
        return {
            "id": "resp_lab",
            "object": "response",
            "created_at": 1730000000,
            "model": model,
            "status": "incomplete" if limit else "completed",
            "output": [item],
            "incomplete_details": {"reason": "max_output_tokens"} if limit else None,
            "parallel_tool_calls": False,
            "tool_choice": "auto",
            "tools": [],
            "usage": {
                **USAGE,
                "total_tokens": 16,
                "input_tokens_details": {"cached_tokens": 0},
                "output_tokens_details": {"reasoning_tokens": 0},
            },
        }
    block: Wire = {"type": "text", "text": text}
    if tool:
        block = {"type": "tool_use", "id": CALL, "name": "weather", "input": ARGUMENTS}
    if feature == "unknown_item":
        block = {"type": "lab_unknown"}
    return {
        "id": "msg_lab",
        "type": "message",
        "model": model,
        "role": "assistant",
        "content": [block],
        "stop_sequence": None,
        "stop_reason": "tool_use" if tool else "max_tokens" if limit else "end_turn",
        "usage": USAGE,
    }


def stream_events(dialect: Dialect, feature: str, body: Wire) -> list[tuple[str, Wire | str]]:
    """Produce protocol-specific SSE events with deliberately split deltas."""
    if feature == "stream_error":
        return [("error", {"type": "error", "error": {"message": "simulated stream error"}})]
    if feature == "malformed_sse":
        return [("", "{bad")]
    tool = feature == "tool_stream"
    if dialect == Dialect.CHAT:
        chunk: Wire = {k: body[k] for k in ("id", "model", "created")}
        chunk["object"] = "chat.completion.chunk"
        changes: list[Wire] = [{"role": "assistant", "content": ""}]
        if tool:
            call = _chat_call()
            args = call["function"].pop("arguments")
            changes.extend(
                [
                    {
                        "tool_calls": [
                            {
                                "index": 0,
                                **call,
                                "function": {
                                    **call["function"],
                                    "arguments": args[:8],
                                },
                            }
                        ]
                    },
                    {"tool_calls": [{"index": 0, "function": {"arguments": args[8:]}}]},
                ]
            )
        else:
            changes.extend([{"content": "fixture-"}, {"content": "ok"}])
        events: list[tuple[str, Wire | str]] = [
            ("", {**chunk, "choices": [{"index": 0, "delta": delta, "finish_reason": None}]})
            for delta in changes
        ]
        events.append(
            (
                "",
                {
                    **chunk,
                    "choices": [
                        {
                            "index": 0,
                            "delta": {},
                            "finish_reason": body["choices"][0]["finish_reason"],
                        }
                    ],
                },
            )
        )
        events.append(("", {**chunk, "choices": [], "usage": CHAT_USAGE}))
        if feature != "truncated":
            events.append(("", "[DONE]"))
        return events
    if dialect == Dialect.RESPONSES:
        item = body["output"][0]
        start_item = {**item, "status": "in_progress"}
        if tool:
            start_item["arguments"] = ""
            delta_kind = "response.function_call_arguments.delta"
            deltas: list[Wire] = [
                {"delta": item["arguments"][:8]},
                {"delta": item["arguments"][8:]},
            ]
        else:
            start_item["content"] = []
            delta_kind = "response.output_text.delta"
            deltas = [
                {"delta": "fixture-", "content_index": 0},
                {"delta": "ok", "content_index": 0},
            ]
        events = [
            ("response.created", {"response": {**body, "status": "in_progress", "output": []}}),
            ("response.output_item.added", {"output_index": 0, "item": start_item}),
        ]
        events.extend(
            (delta_kind, {**delta, "item_id": item["id"], "output_index": 0}) for delta in deltas
        )
        events.append(("response.output_item.done", {"output_index": 0, "item": item}))
        if feature != "truncated":
            events.append(("response.completed", {"response": body}))
        return [
            (kind, {**payload, "type": kind, "sequence_number": i})
            for i, (kind, payload) in enumerate(events)
            if isinstance(payload, dict)
        ]
    first = body["content"][0]
    block = {**first, **({"input": {}} if tool else {"text": ""})}
    if tool:
        args = json.dumps(ARGUMENTS, ensure_ascii=False)
        deltas = [
            {"type": "input_json_delta", "partial_json": args[:7]},
            {"type": "input_json_delta", "partial_json": args[7:]},
        ]
    else:
        deltas = [{"type": "text_delta", "text": text} for text in ("fixture-", "ok")]
    events = [
        (
            "message_start",
            {
                "message": {
                    **body,
                    "content": [],
                    "stop_reason": None,
                    "usage": {**USAGE, "output_tokens": 0},
                }
            },
        ),
        ("content_block_start", {"index": 0, "content_block": block}),
    ]
    events.extend(("content_block_delta", {"index": 0, "delta": delta}) for delta in deltas)
    events.extend(
        [
            ("content_block_stop", {"index": 0}),
            (
                "message_delta",
                {
                    "delta": {"stop_reason": body["stop_reason"], "stop_sequence": None},
                    "usage": {"output_tokens": 4},
                },
            ),
        ]
    )
    if feature != "truncated":
        events.append(("message_stop", {}))
    return [
        (kind, {"type": kind, **payload}) for kind, payload in events if isinstance(payload, dict)
    ]


async def _sse(dialect: Dialect, feature: str, body: Wire) -> AsyncIterator[str]:
    for kind, payload in stream_events(dialect, feature, body):
        event = f"event: {kind}\n" if kind else ""
        data = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)
        yield f"{event}data: {data}\n\n"


def _record(dialect: Dialect, request: Wire) -> tuple[str, int]:
    match = MARKER.search(json.dumps(request))
    if match is None:
        return "text", 1
    feature, request_id = match.groups()
    record = traces.setdefault(request_id, [])
    if len(record) < 20:
        record.append({"endpoint": dialect.endpoint, "body": request})
    traces.move_to_end(request_id)
    while len(traces) > TRACE_LIMIT:
        traces.popitem(last=False)
    return feature, len(record)


async def _route(dialect: Dialect, request: Wire) -> JSONResponse | StreamingResponse:
    feature, count = _record(dialect, request)
    status = {
        "bad_request": 400,
        "unauthorized": 401,
        "forbidden": 403,
        "missing": 404,
        "too_large": 413,
        "rate_limit": 429,
        "internal": 500,
        "overloaded": 503,
    }.get(feature)
    if feature == "retry_once" and count == 1:
        status = 429
    if feature == "fallback" and "fail" in request["model"]:
        status = 503
    if feature == "timeout":
        await asyncio.sleep(0.25)
    if status:
        code = "rate_limit_error" if status == 429 else "fixture_error"
        return JSONResponse(
            {"type": "error", "error": {"type": code, "message": f"fixture-{status}"}},
            status_code=status,
            headers={"retry-after": "0"} if status == 429 else None,
        )
    if feature == "invalid_reply":
        return JSONResponse({"malformed": True})
    model = request.get("model", MODEL)
    body = reply(dialect, feature, model=model)
    if dialect == Dialect.RESPONSES and "fictional project codename" in json.dumps(
        request["input"]
    ):
        incoming = request["input"]
        if not any(
            isinstance(item, dict)
            and item.get("type") == "compaction"
            and item.get("encrypted_content") == "fixture-tundra"
            for item in incoming
        ):
            return JSONResponse(
                {"error": {"message": "Opaque fixture context missing"}}, status_code=400
            )
        body["output"][0]["content"][0]["text"] = "TUNDRA"
    if dialect == Dialect.MESSAGES and feature == "schema":
        choice = request.get("tool_choice") or {}
        if choice.get("name") == "json_tool_call":
            body["content"] = [
                {
                    "type": "tool_use",
                    "id": CALL,
                    "name": "json_tool_call",
                    "input": {"status": "ok"},
                }
            ]
            body["stop_reason"] = "tool_use"
    if request.get("stream"):
        return StreamingResponse(_sse(dialect, feature, body), media_type="text/event-stream")
    return JSONResponse(body)


@app.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/trace/{request_id}")
async def trace(request_id: str) -> list[Wire]:
    if request_id not in traces:
        raise HTTPException(404, "Trace unavailable")
    return traces[request_id]


@app.post("/v1/chat/completions", response_model=None)
async def chat(body: Wire) -> JSONResponse | StreamingResponse:
    return await _route(Dialect.CHAT, body)


@app.post("/v1/responses", response_model=None)
async def responses(body: Wire) -> JSONResponse | StreamingResponse:
    return await _route(Dialect.RESPONSES, body)


@app.post("/v1/messages", response_model=None)
async def messages(body: Wire) -> JSONResponse | StreamingResponse:
    return await _route(Dialect.MESSAGES, body)


@app.post("/v1/responses/compact")
async def compact_response(body: Wire) -> JSONResponse:
    """Mock the native standalone operation with a reusable opaque item."""
    if "TUNDRA" not in json.dumps(body["input"]):
        return JSONResponse({"error": {"message": "Fixture context missing"}}, status_code=400)
    response = reply(Dialect.RESPONSES, "text", body["model"])
    response["output"] = [
        {"type": "compaction", "id": "cmp_demo", "encrypted_content": "fixture-tundra"},
    ]
    return JSONResponse(response)
