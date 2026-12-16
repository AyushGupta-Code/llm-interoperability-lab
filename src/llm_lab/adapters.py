"""Encode the supported request subset and normalize provider replies."""

import json
from typing import Any

from .models import (
    APIError,
    Dialect,
    Message,
    OutputSchema,
    Reply,
    Request,
    Text,
    ToolCall,
    ToolResult,
    Usage,
)

Wire = dict[str, Any]


class Unsupported(ValueError):
    """The requested semantics cannot be represented by this route."""


class ProtocolError(ValueError):
    """The upstream reply could not be interpreted."""


def _json_args(value: str) -> dict[str, Any]:
    parsed = json.loads(value)
    if not isinstance(parsed, dict):
        raise ProtocolError("Function arguments must decode to an object")
    return parsed


def _text(message: Message) -> str:
    return "".join(part.text for part in message.parts if isinstance(part, Text))


def _chat_messages(request: Request) -> list[Wire]:
    messages: list[Wire] = []
    for message in request.messages:
        if message.role == "tool":
            for part in message.parts:
                assert isinstance(part, ToolResult)
                if part.is_error:
                    raise Unsupported("Chat has no tool-result error flag")
                messages.append({"role": "tool", "tool_call_id": part.id, "content": part.content})
            continue
        calls = []
        for part in message.parts:
            if isinstance(part, ToolCall):
                calls.append(
                    {
                        "id": part.id,
                        "type": "function",
                        "function": {"name": part.name, "arguments": json.dumps(part.arguments)},
                    }
                )
            elif calls and isinstance(part, Text):
                raise Unsupported("Chat cannot preserve text after a tool call in one message")
        entry: Wire = {"role": message.role, "content": _text(message)}
        if calls:
            entry["content"] = entry["content"] or None
            entry["tool_calls"] = calls
        messages.append(entry)
    return messages


def _responses_input(request: Request) -> list[Wire]:
    items: list[Wire] = []
    for message in request.messages:
        for part in message.parts:
            if isinstance(part, Text):
                block_type = "output_text" if message.role == "assistant" else "input_text"
                block: Wire = {"type": block_type, "text": part.text}
                if block_type == "output_text":
                    block["annotations"] = []
                items.append({"role": message.role, "content": [block]})
            elif isinstance(part, ToolCall):
                items.append(
                    {
                        "type": "function_call",
                        "call_id": part.id,
                        "name": part.name,
                        "arguments": json.dumps(part.arguments),
                    }
                )
            else:
                if part.is_error:
                    raise Unsupported("Responses has no tool-result error flag")
                items.append(
                    {
                        "type": "function_call_output",
                        "call_id": part.id,
                        "output": part.content,
                    }
                )
    return items


def _anthropic_messages(request: Request, wire: Wire) -> list[Wire]:
    messages: list[Wire] = []
    system: list[Wire] = []
    for message in request.messages:
        if message.role == "developer":
            raise Unsupported("Messages has no developer role")
        if message.role == "system":
            if messages:
                raise Unsupported("Messages requires system instructions before conversation turns")
            system.extend(
                {"type": "text", "text": part.text}
                for part in message.parts
                if isinstance(part, Text)
            )
            continue
        blocks: list[Wire] = []
        if message.role == "tool" and (not messages or messages[-1]["role"] != "assistant"):
            if (
                not messages
                or messages[-1]["role"] != "user"
                or any(block["type"] != "tool_result" for block in messages[-1]["content"])
            ):
                raise Unsupported("Messages requires tool results before subsequent user text")
        for part in message.parts:
            if isinstance(part, Text):
                blocks.append({"type": "text", "text": part.text})
            elif isinstance(part, ToolCall):
                blocks.append(
                    {
                        "type": "tool_use",
                        "id": part.id,
                        "name": part.name,
                        "input": part.arguments,
                    }
                )
            else:
                blocks.append(
                    {
                        "type": "tool_result",
                        "tool_use_id": part.id,
                        "content": part.content,
                        "is_error": part.is_error,
                    }
                )
        role = "user" if message.role == "tool" else message.role
        if messages and messages[-1]["role"] == role:
            messages[-1]["content"].extend(blocks)
        else:
            messages.append({"role": role, "content": blocks})
    if system:
        wire["system"] = system
    return messages


def encode(request: Request, dialect: Dialect) -> Wire:
    """Render a request, rejecting fields with no supported representation."""
    body: Wire = {"model": request.model, "stream": request.stream}
    if request.temperature is not None:
        if dialect == Dialect.MESSAGES and request.temperature > 1:
            raise Unsupported("Messages temperature must be at most 1")
        body["temperature"] = request.temperature
    if request.previous_response_id:
        if dialect != Dialect.RESPONSES:
            raise Unsupported("previous_response_id is scoped to Responses deployments")
        body["previous_response_id"] = request.previous_response_id

    tools = [
        {
            "name": tool.name,
            "parameters": tool.schema_,
            **({"description": tool.description} if tool.description is not None else {}),
        }
        for tool in request.tools
    ]
    output = request.output_schema
    if dialect == Dialect.CHAT:
        body["messages"] = _chat_messages(request)
        if request.stream:
            body["stream_options"] = {"include_usage": True}
        if request.max_tokens:
            body["max_completion_tokens"] = request.max_tokens
        if tools:
            body["tools"] = [{"type": "function", "function": tool} for tool in tools]
        if output:
            body["response_format"] = {
                "type": "json_schema",
                "json_schema": _output_format(output),
            }
    elif dialect == Dialect.RESPONSES:
        body["input"] = _responses_input(request)
        if request.max_tokens:
            body["max_output_tokens"] = request.max_tokens
        if tools:
            body["tools"] = [{"type": "function", **tool} for tool in tools]
        if output:
            body["text"] = {"format": {"type": "json_schema", **_output_format(output)}}
    else:
        body["messages"] = _anthropic_messages(request, body)
        body["max_tokens"] = request.max_tokens or 512
        if tools:
            for tool in tools:
                tool["input_schema"] = tool.pop("parameters")
            body["tools"] = tools
        if output:
            if not output.strict or output.description is not None:
                raise Unsupported(
                    "Messages output format supports a strict schema without a description"
                )
            body["output_config"] = {"format": {"type": "json_schema", "schema": output.schema_}}
    return body


def _output_format(output: OutputSchema) -> Wire:
    value: Wire = {"name": output.name, "schema": output.schema_, "strict": output.strict}
    if output.description is not None:
        value["description"] = output.description
    return value


def normalize_error(status: int, body: Wire) -> APIError:
    """Extract either provider's error envelope while preserving the HTTP status."""
    error = body.get("error", body.get("detail", body))
    if not isinstance(error, dict):
        return APIError(status=status, message=str(error))
    code = error.get("code") or error.get("type")
    return APIError(
        status=status,
        message=str(error.get("message", error)),
        code=str(code) if code is not None else None,
    )


def _usage(raw: Wire | None, dialect: Dialect) -> Usage | None:
    if raw is None:
        return None
    if dialect == Dialect.CHAT:
        return Usage(
            input=raw["prompt_tokens"],
            output=raw["completion_tokens"],
            total=raw.get("total_tokens"),
        )
    return Usage(
        input=raw["input_tokens"], output=raw["output_tokens"], total=raw.get("total_tokens")
    )


_FINISH = {
    "end_turn": "stop",
    "stop_sequence": "stop",
    "completed": "stop",
    "max_tokens": "length",
    "max_output_tokens": "length",
    "tool_use": "tool_calls",
}


def _normalize(body: Wire, dialect: Dialect) -> Reply:
    parts: list[Text | ToolCall | ToolResult] = []
    if dialect == Dialect.CHAT:
        choices = body["choices"]
        if len(choices) != 1:
            raise ProtocolError("Expected exactly one chat choice")
        choice = choices[0]
        message = choice["message"]
        if message.get("refusal"):
            raise Unsupported("Chat refusal content is outside the canonical subset")
        if message.get("content") is not None:
            parts.append(Text(text=message["content"]))
        for call in message.get("tool_calls") or []:
            if call["type"] != "function":
                raise Unsupported("Only function tool calls are supported")
            parts.append(
                ToolCall(
                    id=call["id"],
                    name=call["function"]["name"],
                    arguments=_json_args(call["function"]["arguments"]),
                )
            )
        reason = choice["finish_reason"]
    elif dialect == Dialect.RESPONSES:
        for item in body["output"]:
            if item["type"] == "message":
                for block in item["content"]:
                    if block["type"] != "output_text":
                        raise Unsupported(f"Responses output block: {block['type']}")
                    if block.get("annotations"):
                        raise Unsupported(
                            "Responses text annotations are outside the canonical subset"
                        )
                    parts.append(Text(text=block["text"]))
            elif item["type"] == "function_call":
                parts.append(
                    ToolCall(
                        id=item["call_id"],
                        name=item["name"],
                        arguments=_json_args(item["arguments"]),
                    )
                )
            else:
                raise Unsupported(f"Responses output item: {item['type']}")
        reason = (body.get("incomplete_details") or {}).get("reason") or body["status"]
        if reason is None:
            raise ProtocolError("Responses reply has no status")
    else:
        for block in body["content"]:
            if block["type"] == "text":
                if block.get("citations"):
                    raise Unsupported("Messages citations are outside the canonical subset")
                parts.append(Text(text=block["text"]))
            elif block["type"] == "tool_use":
                parts.append(ToolCall(id=block["id"], name=block["name"], arguments=block["input"]))
            else:
                raise Unsupported(f"Messages content block: {block['type']}")
        reason = body["stop_reason"]
    finish = _FINISH.get(reason, reason)
    if (
        dialect == Dialect.RESPONSES
        and reason == "completed"
        and any(isinstance(part, ToolCall) for part in parts)
    ):
        finish = "tool_calls"
    return Reply(
        id=body["id"],
        model=body["model"],
        parts=parts,
        finish=finish,
        provider_finish=reason,
        usage=_usage(body.get("usage"), dialect),
    )


def normalize(body: Wire, dialect: Dialect) -> Reply:
    """Read a non-streaming reply or identify malformed provider data."""
    try:
        return _normalize(body, dialect)
    except Unsupported:
        raise
    except (KeyError, TypeError, ValueError, AttributeError) as exc:
        raise ProtocolError(f"Malformed {dialect} reply: {exc}") from exc
