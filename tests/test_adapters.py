from collections.abc import AsyncIterator

import pytest
from pydantic import ValidationError

from llm_lab.adapters import ProtocolError, Unsupported, encode, normalize_error
from llm_lab.models import Dialect, Message, OutputSchema, Request, Text, Tool, ToolCall, ToolResult
from llm_lab.streaming import Stream, frames

SCHEMA = {"type": "object", "additionalProperties": False}


def req(*messages: Message, **kwargs: object) -> Request:
    return Request.model_validate({"model": "test", "messages": list(messages), **kwargs})


@pytest.mark.parametrize("dialect", list(Dialect))
def test_system_and_history(dialect: Dialect) -> None:
    messages = [
        Message(role=role, parts=[Text(text=role)])
        for role in ("system", "user", "assistant", "user")
    ]
    wire = encode(req(*messages, max_tokens=42), dialect)
    if dialect == Dialect.CHAT:
        assert [m["role"] for m in wire["messages"]] == ["system", "user", "assistant", "user"]
        assert wire["max_completion_tokens"] == 42
    elif dialect == Dialect.RESPONSES:
        assert wire["input"][2]["content"][0]["type"] == "output_text"
        assert wire["max_output_tokens"] == 42
    else:
        assert wire["system"] == [{"type": "text", "text": "system"}]
        assert [m["role"] for m in wire["messages"]] == ["user", "assistant", "user"]
        assert wire["max_tokens"] == 42


@pytest.mark.parametrize("dialect", list(Dialect))
def test_tool_round_trip_request(dialect: Dialect) -> None:
    request = req(
        Message(role="user", parts=[Text(text="Compute")]),
        Message(role="assistant", parts=[ToolCall(id="call_1", name="lookup", arguments={"n": 1})]),
        Message(role="tool", parts=[ToolResult(id="call_1", content="one")]),
        tools=[Tool(name="lookup", schema=SCHEMA)],
        output_schema=OutputSchema(name="answer", schema=SCHEMA),
    )
    wire = encode(request, dialect)
    if dialect == Dialect.CHAT:
        assert wire["messages"][1]["tool_calls"][0]["id"] == wire["messages"][2]["tool_call_id"]
        assert wire["tools"][0]["function"]["parameters"] == SCHEMA
        assert wire["response_format"]["json_schema"]["schema"] == SCHEMA
    elif dialect == Dialect.RESPONSES:
        assert wire["input"][1]["call_id"] == wire["input"][2]["call_id"]
        assert wire["tools"][0]["parameters"] == SCHEMA
        assert wire["text"]["format"]["schema"] == SCHEMA
    else:
        assert (
            wire["messages"][1]["content"][0]["id"]
            == wire["messages"][2]["content"][0]["tool_use_id"]
        )
        assert wire["tools"][0]["input_schema"] == SCHEMA
        assert wire["output_config"]["format"]["schema"] == SCHEMA


@pytest.mark.parametrize(
    ("dialect", "field", "value"),
    [
        (Dialect.CHAT, "previous_response_id", "resp_123"),
        (Dialect.MESSAGES, "previous_response_id", "resp_123"),
        (Dialect.MESSAGES, "temperature", 1.4),
        (
            Dialect.MESSAGES,
            "output_schema",
            OutputSchema(name="answer", schema=SCHEMA, strict=False),
        ),
        (
            Dialect.MESSAGES,
            "output_schema",
            OutputSchema(name="answer", schema=SCHEMA, description="answer"),
        ),
    ],
)
def test_incompatible_fields_are_explicit(dialect: Dialect, field: str, value: object) -> None:
    with pytest.raises(Unsupported):
        encode(req(Message(role="user", parts=[Text(text="test")]), **{field: value}), dialect)


@pytest.mark.parametrize("dialect", [Dialect.CHAT, Dialect.RESPONSES])
def test_unrepresentable_is_error_flag(dialect: Dialect) -> None:
    with pytest.raises(Unsupported, match="error flag"):
        encode(
            req(Message(role="tool", parts=[ToolResult(id="c", is_error=True, content="oops")])),
            dialect,
        )


@pytest.mark.parametrize("field", ["parallel_tool_calls", "top_p", "modalities", "reasoning"])
def test_unknown_parameters_rejected(field: str) -> None:
    with pytest.raises(ValidationError, match=field):
        req(Message(role="user", parts=[Text(text="test")]), **{field: True})


def test_system_cannot_be_moved_across_messages() -> None:
    with pytest.raises(Unsupported, match="before conversation"):
        encode(
            req(
                Message(role="user", parts=[Text(text="U")]),
                Message(role="system", parts=[Text(text="S")]),
            ),
            Dialect.MESSAGES,
        )


def test_chat_cannot_reorder_tool_and_text() -> None:
    with pytest.raises(Unsupported, match="after a tool call"):
        encode(
            req(
                Message(
                    role="assistant",
                    parts=[ToolCall(id="c", name="x", arguments={}), Text(text="x")],
                )
            ),
            Dialect.CHAT,
        )


def test_messages_requires_tool_result_before_user_text() -> None:
    with pytest.raises(Unsupported, match="before subsequent user text"):
        encode(
            req(
                Message(role="user", parts=[Text(text="U")]),
                Message(role="tool", parts=[ToolResult(id="c", content="R")]),
            ),
            Dialect.MESSAGES,
        )


@pytest.mark.parametrize("dialect", list(Dialect))
def test_truncated_stream(dialect: Dialect) -> None:
    with pytest.raises(ProtocolError, match="No terminal"):
        Stream(dialect).reply()


@pytest.mark.parametrize("dialect", list(Dialect))
def test_midstream_error(dialect: Dialect) -> None:
    with pytest.raises(ProtocolError, match="overloaded"):
        Stream(dialect).add("error", '{"type":"error","error":{"message":"overloaded"}}')


async def test_sse_multiline_delimiter_and_comments() -> None:
    async def lines() -> AsyncIterator[str]:
        for line in [": heartbeat", "event: delta", "data: a", "data: b", ""]:
            yield line

    assert [frame async for frame in frames(lines())] == [("delta", "a\nb")]


def test_error_formats() -> None:
    assert (
        normalize_error(429, {"error": {"message": "slow", "type": "rate_limit"}}).code
        == "rate_limit"
    )
    assert normalize_error(403, {"detail": "Forbidden"}).message == "Forbidden"
