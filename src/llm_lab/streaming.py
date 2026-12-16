"""Parse SSE framing and reconstruct supported stream replies."""

import json
from collections.abc import AsyncIterable, AsyncIterator

from .adapters import ProtocolError, Unsupported, Wire, normalize
from .models import Dialect, Reply


async def frames(lines: AsyncIterable[str]) -> AsyncIterator[tuple[str, str]]:
    """Yield complete SSE frames, joining multiple data lines."""
    event = ""
    data: list[str] = []
    async for line in lines:
        if not line:
            if data:
                yield event, "\n".join(data)
            event, data = "", []
            continue
        field, _, value = line.partition(":")
        value = value.removeprefix(" ")
        if field == "event":
            event = value
        if field == "data":
            data.append(value)
    if data:
        raise ProtocolError("SSE frame ended without a delimiter")


class Stream:
    """Track stream reconstruction and keep the observed event sequence."""

    def __init__(self, dialect: Dialect) -> None:
        self.dialect = dialect
        self.events: list[str] = []
        self.body: Wire = {}
        self.calls: dict[int, Wire] = {}
        self.fragments: dict[int, str] = {}
        self.done = False
        self.response_items: dict[int, str] = {}
        self.response_deltas: dict[tuple[int, int], str] = {}
        self.closed_blocks: set[int] = set()

    def _chat(self, payload: Wire) -> None:
        self.body.update(id=payload["id"], model=payload["model"])
        if payload.get("usage"):
            self.body["usage"] = payload["usage"]
        for choice in payload["choices"]:
            if choice["index"] != 0:
                raise Unsupported("Only one chat choice is supported")
            message = self.body.setdefault("message", {"content": None})
            delta = choice["delta"]
            if delta.get("refusal"):
                raise Unsupported("Chat refusal stream is outside the canonical subset")
            if delta.get("content") is not None:
                message["content"] = (message["content"] or "") + delta["content"]
            for call in delta.get("tool_calls") or []:
                if call.get("type", "function") != "function":
                    raise Unsupported("Only function tool calls are supported")
                current = self.calls.setdefault(
                    call["index"], {"type": "function", "function": {"arguments": ""}}
                )
                if call.get("id"):
                    current["id"] = call["id"]
                function = call.get("function") or {}
                if function.get("name"):
                    current["function"]["name"] = function["name"]
                current["function"]["arguments"] += function.get("arguments") or ""
            if choice["finish_reason"] is not None:
                self.body["finish_reason"] = choice["finish_reason"]

    def _messages(self, event: str, payload: Wire) -> None:
        if event == "message_start":
            if self.body:
                raise ProtocolError("Duplicate message_start")
            self.body = payload["message"]
        elif event == "content_block_start":
            if payload["index"] != len(self.body["content"]):
                raise ProtocolError("Unexpected Messages block index")
            self.body["content"].append(payload["content_block"])
        elif event == "content_block_delta":
            index = payload["index"]
            if index in self.closed_blocks:
                raise ProtocolError("Messages delta followed a closed content block")
            block = self.body["content"][index]
            delta = payload["delta"]
            if delta["type"] == "text_delta":
                block["text"] += delta["text"]
            elif delta["type"] == "input_json_delta":
                self.fragments[index] = self.fragments.get(index, "") + delta["partial_json"]
            else:
                raise Unsupported(f"Messages delta: {delta['type']}")
        elif event == "content_block_stop":
            index = payload["index"]
            if index >= len(self.body["content"]) or index in self.closed_blocks:
                raise ProtocolError("Messages stop referenced an unopened or closed block")
            self.closed_blocks.add(index)
            if index in self.fragments:
                self.body["content"][index]["input"] = json.loads(self.fragments.pop(index))
        elif event == "message_delta":
            self.body.update(payload["delta"])
            self.body["usage"].update(payload.get("usage") or {})
        elif event == "message_stop":
            if len(self.closed_blocks) != len(self.body["content"]) or not self.body.get(
                "stop_reason"
            ):
                raise ProtocolError("Messages stream ended before all blocks or stop reason")
            self.done = True
        elif event != "ping":
            raise Unsupported(f"Messages event: {event}")

    def _responses(self, event: str, payload: Wire) -> None:
        if event == "response.output_item.added":
            index = payload["output_index"]
            if index in self.response_items:
                raise ProtocolError("Responses item announced twice")
            self.response_items[index] = payload["item"]["id"]
        elif event in {"response.output_text.delta", "response.function_call_arguments.delta"}:
            index = payload["output_index"]
            if (
                self.response_items.get(index) != payload["item_id"]
                or index not in self.response_items
            ):
                raise ProtocolError("Responses delta references an unannounced output item")
            slot = (
                index,
                payload["content_index"] if event == "response.output_text.delta" else -1,
            )
            self.response_deltas[slot] = self.response_deltas.get(slot, "") + payload["delta"]
        elif event in {"response.completed", "response.incomplete"}:
            self.body = payload["response"]
            outputs = self.body["output"]
            for (index, content_index), value in self.response_deltas.items():
                item = outputs[index]
                final = (
                    item["arguments"]
                    if content_index == -1
                    else item["content"][content_index]["text"]
                )
                if value != final:
                    raise ProtocolError("Responses terminal output disagrees with streamed deltas")
            self.done = True

    def add(self, event: str, data: str) -> None:
        """Consume a frame, retaining protocol failures as explicit exceptions."""
        if self.done:
            raise ProtocolError("Unexpected SSE data after the terminal event")
        if data == "[DONE]" and self.dialect == Dialect.CHAT:
            self.events.append("[DONE]")
            self.done = True
            return
        try:
            payload = json.loads(data)
            kind = payload.get("type") or event or "chat.completion.chunk"
            self.events.append(kind)
            if kind in {"error", "response.failed"} or "error" in payload:
                error = payload.get("error") or payload.get("response", {}).get("error")
                raise ProtocolError(f"Provider stream error: {error or payload}")
            if self.dialect == Dialect.CHAT:
                self._chat(payload)
            elif self.dialect == Dialect.MESSAGES:
                if event and event != kind:
                    raise ProtocolError(f"SSE event {event} differs from payload type {kind}")
                self._messages(kind, payload)
            else:
                if event and event != kind:
                    raise ProtocolError(f"SSE event {event} differs from payload type {kind}")
                self._responses(kind, payload)
        except (ProtocolError, Unsupported):
            raise
        except (KeyError, IndexError, TypeError, ValueError, AttributeError) as exc:
            raise ProtocolError(f"Malformed {self.dialect} SSE event: {exc}") from exc

    def reply(self) -> Reply:
        """Normalize a complete stream, rejecting truncated streams."""
        if not self.done:
            raise ProtocolError(f"No terminal {self.dialect} event")
        if self.dialect == Dialect.CHAT:
            if "finish_reason" not in self.body or "message" not in self.body:
                raise ProtocolError("Chat stream missing choice or finish reason")
            message = self.body["message"]
            message["tool_calls"] = [self.calls[index] for index in sorted(self.calls)]
            self.body["choices"] = [
                {
                    "message": message,
                    "finish_reason": self.body["finish_reason"],
                }
            ]
        return normalize(self.body, self.dialect)
