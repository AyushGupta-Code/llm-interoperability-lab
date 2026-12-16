"""Repeatable feature probes and independent upstream wire assertions."""

import asyncio
import json
import logging
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Literal
from uuid import uuid4

import httpx
from jsonschema import Draft202012Validator

from .adapters import ProtocolError, Unsupported, Wire
from .models import (
    Dialect,
    Message,
    Observation,
    OutputSchema,
    Report,
    Request,
    Text,
    Tool,
    ToolCall,
    ToolResult,
    Usage,
)
from .retry import RetryPolicy
from .telemetry import LATENCY, RESULTS, TOKENS, cost_usd
from .transport import Execution, Gateway, ProviderError

logger = logging.getLogger(__name__)

SCHEMA = {
    "type": "object",
    "properties": {"status": {"type": "string"}},
    "required": ["status"],
    "additionalProperties": False,
}
TOOL_SCHEMA = {
    "type": "object",
    "properties": {"city": {"type": "string"}},
    "required": ["city"],
    "additionalProperties": False,
}
CALL_ID = "call_lab_weather"
CITY = "São Paulo"


@dataclass(frozen=True)
class Route:
    label: str
    provider: str
    model: str
    dialect: Dialect
    upstream: Dialect


ROUTES = (
    Route("chat-openai", "openai", "fixture-openai", Dialect.CHAT, Dialect.CHAT),
    Route("responses-openai", "openai", "fixture-openai", Dialect.RESPONSES, Dialect.RESPONSES),
    Route(
        "messages-anthropic", "anthropic", "fixture-anthropic", Dialect.MESSAGES, Dialect.MESSAGES
    ),
    Route("chat-anthropic", "anthropic", "fixture-anthropic", Dialect.CHAT, Dialect.MESSAGES),
    Route("responses-chat", "openai", "fixture-bridge", Dialect.RESPONSES, Dialect.CHAT),
)

FEATURES = {
    "text": "Assistant text and stop reason survive the route",
    "system": "System instructions are visible on the provider wire",
    "history": "Prior user and assistant turns appear in order upstream",
    "tool_call": "Function schema, call ID, and Unicode arguments survive",
    "tool_result": "Function call and its correlated result appear upstream",
    "schema": "Schema reaches the provider and output validates",
    "stream": "Text deltas reconstruct a complete assistant response",
    "tool_stream": "Stream reconstructs a correlated tool call with JSON arguments",
    "usage": "Provider input and output tokens normalize to 12 and 4",
    "length": "Token limit is forwarded and finish normalizes to length",
}


@dataclass(frozen=True)
class Case:
    route: Route
    feature: str
    expected: str
    status_code: int | None = None
    direct_fixture: bool = False

    @property
    def id(self) -> str:
        return f"{self.route.label}.{self.feature}"


CASES = {
    case.id: case
    for route in ROUTES
    for feature, expected in FEATURES.items()
    if (case := Case(route, feature, expected))
}
for feature, status in (
    ("bad_request", 400),
    ("unauthorized", 401),
    ("forbidden", 403),
    ("missing", 404),
    ("too_large", 413),
    ("rate_limit", 429),
    ("internal", 500),
    ("overloaded", 503),
):
    case = Case(
        ROUTES[0],
        feature,
        f"Normalize upstream HTTP {status} and its error body",
        status_code=status,
        direct_fixture=True,
    )
    CASES[case.id] = case
for feature, expected in (
    ("timeout", "Deadline bounds an unresponsive upstream"),
    ("retry_once", "Retry a transient 429 exactly once before receiving a reply"),
    ("invalid_reply", "Reject malformed JSON reply objects"),
    ("stream_error", "Reject a provider error inside an SSE stream"),
    ("truncated", "Reject SSE without a terminal event"),
    ("malformed_sse", "Reject invalid JSON inside an SSE frame"),
    ("unknown_item", "Explicitly flag an unsupported reply block"),
    ("bad_schema", "Detect a reply that violates its requested schema"),
):
    route = ROUTES[1] if feature == "unknown_item" else ROUTES[0]
    case = Case(route, feature, expected, direct_fixture=True)
    CASES[case.id] = case
for feature, code in (("bad_request", 400), ("rate_limit", 429), ("overloaded", 503)):
    route = ROUTES[2]
    case = Case(route, feature, f"Preserve HTTP {code} through the gateway", status_code=code)
    CASES[case.id] = case

fallback_case = Case(
    Route("chat-fallback", "openai", "fixture-fail", Dialect.CHAT, Dialect.CHAT),
    "fallback",
    "LiteLLM retries on the configured alternate deployment after upstream 503",
)
CASES[fallback_case.id] = fallback_case


def probe_request(route: Route, feature: str, correlation: str, *, live: bool = False) -> Request:
    """Build a single feature-focused probe with a fixture-only correlation marker."""
    prompt = {
        "tool_call": "Call the weather function for São Paulo.",
        "tool_stream": "Call the weather function for São Paulo.",
        "tool_result": "Tell me the weather in São Paulo.",
        "schema": 'Reply with the JSON object {"status":"ok"}.',
        "length": "Write a long story about a lighthouse.",
    }.get(feature, "Reply with exactly fixture-ok.")
    marker = "" if live else f"[lab:{feature}:{correlation}] "
    messages = [Message(role="user", parts=[Text(text=marker + prompt)])]
    if feature in {"system", "history"}:
        messages.insert(0, Message(role="system", parts=[Text(text="lab-system-instruction")]))
    if feature == "history":
        messages.extend(
            [
                Message(role="assistant", parts=[Text(text="lab-prior-answer")]),
                Message(role="user", parts=[Text(text="lab-follow-up")]),
            ]
        )
    if feature == "tool_result":
        messages.extend(
            [
                Message(
                    role="assistant",
                    parts=[
                        ToolCall(id=CALL_ID, name="weather", arguments={"city": CITY}),
                    ],
                ),
                Message(role="tool", parts=[ToolResult(id=CALL_ID, content="lab-weather-result")]),
            ]
        )
    tools = []
    if feature.startswith("tool_"):
        tools.append(Tool.model_validate({"name": "weather", "schema": TOOL_SCHEMA}))
    output = None
    if feature in {"schema", "bad_schema"}:
        output = OutputSchema.model_validate({"name": "answer", "schema": SCHEMA})
    return Request(
        model=route.model,
        messages=messages,
        tools=tools,
        output_schema=output,
        max_tokens=16 if feature == "length" else 256,
        stream=feature in {"stream", "tool_stream", "stream_error", "truncated", "malformed_sse"},
    )


class ProbeMismatch(Exception):
    """A measured wire or reply assertion failed."""


def require(condition: object, message: str) -> None:
    if not condition:
        raise ProbeMismatch(message)


def assert_wire(case: Case, trace: list[Wire]) -> None:
    """Check provider egress without using the request serializer as the oracle."""
    require(bool(trace), "No provider egress observed")
    endpoint, wire = trace[-1]["endpoint"], trace[-1]["body"]
    upstream = case.route.upstream
    require(endpoint == upstream.endpoint, f"Expected {upstream.endpoint}, observed {endpoint}")
    feature = case.feature
    if feature in {"system", "history"}:
        if upstream == Dialect.MESSAGES:
            system = wire.get("system")
        else:
            system = [
                m
                for m in wire.get("input", wire.get("messages", []))
                if m.get("role") in {"system", "developer"}
            ]
            system = system or wire.get("instructions")
        require("lab-system-instruction" in json.dumps(system), "System instructions missing")
    if feature == "history":
        history = wire.get("input", wire.get("messages"))
        serialized = json.dumps(history)
        require(
            0 <= serialized.find("lab-prior-answer") < serialized.find("lab-follow-up"),
            "History missing or out of order",
        )
    if feature.startswith("tool_"):
        tools = wire.get("tools") or [{}]
        tool = tools[0].get("function", tools[0])
        require(tool.get("name") == "weather", "Function definition missing")
        schema = tool.get("parameters", tool.get("input_schema"))
        require(schema == TOOL_SCHEMA, "Function JSON Schema changed")
    if feature == "tool_result":
        messages = wire.get("input", wire.get("messages"))
        if upstream == Dialect.CHAT:
            calls = [call["id"] for message in messages for call in message.get("tool_calls") or []]
            results = [
                m["tool_call_id"] for m in messages if m.get("content") == "lab-weather-result"
            ]
        elif upstream == Dialect.RESPONSES:
            calls = [m["call_id"] for m in messages if m.get("type") == "function_call"]
            results = [m["call_id"] for m in messages if m.get("output") == "lab-weather-result"]
        else:
            blocks = [block for m in messages for block in m["content"] if isinstance(block, dict)]
            calls = [block["id"] for block in blocks if block.get("type") == "tool_use"]
            results = [
                block["tool_use_id"]
                for block in blocks
                if block.get("type") == "tool_result"
                and "lab-weather-result" in json.dumps(block.get("content"))
            ]
        require(len(calls) == 1 and results == calls, "Tool result correlation missing or changed")
    if feature == "schema":
        if upstream == Dialect.CHAT:
            schema = (wire.get("response_format") or {}).get("json_schema", {}).get("schema")
        elif upstream == Dialect.RESPONSES:
            schema = (wire.get("text") or {}).get("format", {}).get("schema")
        else:
            schema = (wire.get("output_config") or {}).get("format", {}).get("schema")
            if schema is None:
                schema = (wire.get("output_format") or {}).get("schema")
            if schema is None:
                forced = (wire.get("tool_choice") or {}).get("name")
                schema = next(
                    (
                        tool.get("input_schema")
                        for tool in wire.get("tools", [])
                        if forced and tool.get("name") == forced
                    ),
                    None,
                )
        require(schema == SCHEMA, "Structured output JSON Schema missing or changed")
    if feature in {"stream", "tool_stream"}:
        require(wire.get("stream") is True, "Upstream streaming flag missing")
    if feature == "length":
        max_tokens = {"max_completion_tokens", "max_tokens", "max_output_tokens"}
        require(any(wire.get(key) == 16 for key in max_tokens), "Upstream token limit changed")
    if feature in {"retry_once", "fallback"}:
        require(len(trace) == 2, f"Expected exactly two attempts, observed {len(trace)}")
    if feature == "fallback":
        models = [entry["body"]["model"] for entry in trace]
        require(
            models == ["gpt-4.1-mini-fail", "gpt-4.1-mini"],
            f"Unexpected fallback sequence: {models}",
        )


def assert_reply(feature: str, result: Execution, *, live: bool = False) -> None:
    reply = result.reply
    if feature in {"schema", "bad_schema"}:
        text = "".join(part.text for part in reply.parts if isinstance(part, Text))
        try:
            parsed = json.loads(text)
        except ValueError as exc:
            raise ProbeMismatch("Structured output is invalid JSON") from exc
        require(
            Draft202012Validator(SCHEMA).is_valid(parsed), "Output failed JSON Schema validation"
        )
    elif feature in {"tool_call", "tool_stream"}:
        calls = [part for part in reply.parts if isinstance(part, ToolCall)]
        require(reply.finish == "tool_calls", f"Expected tool call finish, got {reply.finish}")
        require(len(calls) == 1 and calls[0].name == "weather", "Expected exactly one weather call")
        require(calls[0].arguments == {"city": CITY}, "Tool arguments changed")
        if not live:
            require(calls[0].id == CALL_ID, "Tool call ID changed")
    elif feature == "length":
        require(reply.finish == "length", f"Expected length finish, got {reply.finish}")
    else:
        text = "".join(part.text for part in reply.parts if isinstance(part, Text))
        if live:
            require(bool(text.strip()), "Expected nonempty assistant text")
        else:
            require(text == "fixture-ok", f"Unexpected text: {text[:100]!r}")
            require(reply.finish == "stop", f"Expected stop finish, got {reply.finish}")
    if feature in {"usage", "stream", "tool_stream"}:
        require(reply.usage is not None, "Usage missing from response")
        if not live:
            require(
                reply.usage is not None and (reply.usage.input, reply.usage.output) == (12, 4),
                f"Unexpected token usage: {reply.usage}",
            )
    if feature in {"stream", "tool_stream"}:
        require(len(result.events) >= 3, "Expected multiple stream events")


@dataclass
class Runner:
    gateway: Gateway
    openai_fixture: str
    anthropic_fixture: str
    concurrency: int = 4
    prices: dict[str, tuple[float, float]] = field(default_factory=dict)
    _limit: asyncio.Semaphore = field(init=False)

    def __post_init__(self) -> None:
        if not 1 <= self.concurrency <= 32:
            raise ValueError("concurrency must be between 1 and 32")
        self._limit = asyncio.Semaphore(self.concurrency)

    def fixture(self, route: Route) -> str:
        url = self.anthropic_fixture if route.provider == "anthropic" else self.openai_fixture
        return url.rstrip("/")

    async def observe(self, case: Case, *, live: bool = False) -> Observation:
        """Measure a probe under the shared process-wide concurrency budget."""
        async with self._limit:
            return await self._observe(case, live=live)

    async def _observe(self, case: Case, *, live: bool) -> Observation:
        start = time.perf_counter()
        request_id = uuid4().hex
        status: Literal["pass", "fail", "unsupported"] = "fail"
        observed = ""
        upstream_endpoint = None
        usage: Usage | None = None
        mode: Literal["mock", "live"] = "live" if live else "mock"
        dialect = case.route.dialect
        feature = case.feature
        gateway = self.gateway
        if case.direct_fixture:
            gateway = Gateway(
                gateway.client,
                self.fixture(case.route),
                timeout=0.05 if feature == "timeout" else gateway.timeout,
                retry=RetryPolicy(attempts=2, backoff=0)
                if feature == "retry_once"
                else RetryPolicy(),
            )
        try:
            request = probe_request(case.route, feature, request_id, live=live)
            result = await gateway.execute(dialect, request, request_id)
            elapsed = time.perf_counter() - start
            usage = result.reply.usage
            if case.status_code or feature in {
                "timeout",
                "invalid_reply",
                "unknown_item",
                "stream_error",
                "truncated",
                "malformed_sse",
            }:
                raise ProbeMismatch("Expected an error but received a reply")
            if not live:
                response = await gateway.client.get(
                    f"{self.fixture(case.route)}/trace/{request_id}"
                )
                response.raise_for_status()
                trace = response.json()
                upstream_endpoint = trace[-1]["endpoint"] if trace else None
                assert_wire(case, trace)
            assert_reply(feature, result, live=live)
            if feature == "bad_schema":
                raise ProbeMismatch("Fixture returned unexpectedly valid schema output")
            observed = f"finish={result.reply.finish}, parts={len(result.reply.parts)}, events={len(result.events)}"
            status = "pass"
        except ProviderError as exc:
            elapsed = time.perf_counter() - start
            observed = f"HTTP {exc.error.status}: {exc.error.message}"
            if (
                exc.error.status == case.status_code
                and f"fixture-{case.status_code}" in exc.error.message
            ):
                status = "pass"
        except Unsupported as exc:
            elapsed = time.perf_counter() - start
            observed = str(exc)
            status = "unsupported"
        except (TimeoutError, httpx.TimeoutException) as exc:
            elapsed = time.perf_counter() - start
            observed = f"Timed out after {elapsed:.3f}s ({type(exc).__name__})"
            if feature == "timeout":
                status = "pass"
        except (
            ProtocolError,
            ProbeMismatch,
            httpx.HTTPError,
            KeyError,
            TypeError,
            IndexError,
        ) as exc:
            elapsed = time.perf_counter() - start
            observed = str(exc)
            expected_error = {
                "stream_error": "simulated stream error",
                "invalid_reply": "Malformed chat reply",
                "truncated": "No terminal",
                "malformed_sse": "Malformed chat SSE event",
                "bad_schema": "failed JSON Schema validation",
            }.get(feature)
            if expected_error and expected_error in observed:
                status = "pass"
        LATENCY.labels(dialect, mode).observe(elapsed)
        RESULTS.labels(dialect, status, mode).inc()
        if usage:
            TOKENS.labels(dialect, "input", mode).inc(usage.input)
            TOKENS.labels(dialect, "output", mode).inc(usage.output)
        logger.info(
            "%s",
            json.dumps(
                {
                    "event": "probe",
                    "request_id": request_id,
                    "case": case.id,
                    "status": status,
                    "latency_ms": round(elapsed * 1000, 3),
                }
            ),
        )
        rates = self.prices.get(case.route.model)
        estimate = cost_usd(usage.input, usage.output, rates) if usage and rates else None
        return Observation(
            case=case.id,
            provider=case.route.provider,
            model=case.route.model,
            dialect=dialect,
            endpoint=dialect.endpoint,
            upstream_endpoint=upstream_endpoint,
            mode=mode,
            execution="direct-fixture" if case.direct_fixture else "gateway",
            estimated_cost_usd=estimate,
            feature=feature,
            expected=case.expected,
            observed=observed,
            status=status,
            latency_ms=round(elapsed * 1000, 3),
            request_id=request_id,
            usage=usage,
            failure=observed if status != "pass" else None,
        )

    async def run(self, cases: list[Case]) -> Report:
        """Run cases concurrently, returning results in input order."""
        return Report(
            id=uuid4().hex,
            created_at=datetime.now(UTC).isoformat(),
            results=await asyncio.gather(*(self.observe(case) for case in cases)),
        )
