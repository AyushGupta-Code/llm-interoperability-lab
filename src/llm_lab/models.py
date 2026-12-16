"""Canonical and HTTP service contracts shared with the SDK."""

from enum import StrEnum
from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, JsonValue, model_validator

JsonObject = dict[str, JsonValue]
Identifier = Annotated[str, Field(min_length=1, max_length=128)]
ProviderID = Annotated[str, Field(min_length=1, max_length=4096)]


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class Dialect(StrEnum):
    CHAT = "chat"
    RESPONSES = "responses"
    MESSAGES = "messages"

    @property
    def endpoint(self) -> str:
        return {
            self.CHAT: "/v1/chat/completions",
            self.RESPONSES: "/v1/responses",
            self.MESSAGES: "/v1/messages",
        }[self]


class Text(Contract):
    type: Literal["text"] = "text"
    text: str


class ToolCall(Contract):
    type: Literal["call"] = "call"
    id: Identifier
    name: Identifier
    arguments: JsonObject


class ToolResult(Contract):
    type: Literal["result"] = "result"
    id: Identifier
    content: str
    is_error: bool = False


Part = Annotated[Text | ToolCall | ToolResult, Field(discriminator="type")]


class Message(Contract):
    role: Literal["system", "developer", "user", "assistant", "tool"]
    parts: list[Part] = Field(min_length=1)

    @model_validator(mode="after")
    def validate_parts(self) -> Self:
        for part in self.parts:
            if isinstance(part, ToolCall) and self.role != "assistant":
                raise ValueError("Tool calls require the assistant role")
            if isinstance(part, ToolResult) != (self.role == "tool"):
                raise ValueError("Tool results require the tool role")
        return self


class Tool(Contract):
    name: Identifier
    description: str | None = None
    schema_: JsonObject = Field(alias="schema")


class OutputSchema(Tool):
    strict: bool = True


class Request(Contract):
    model: Identifier
    messages: list[Message] = Field(min_length=1)
    tools: list[Tool] = Field(default_factory=list)
    output_schema: OutputSchema | None = None
    max_tokens: int | None = Field(default=None, gt=0)
    temperature: float | None = Field(default=None, ge=0, le=2)
    stream: bool = False
    previous_response_id: ProviderID | None = None


class Usage(Contract):
    input: int = Field(ge=0)
    output: int = Field(ge=0)
    total: int | None = Field(default=None, ge=0)


class Reply(Contract):
    id: ProviderID
    model: Identifier
    parts: list[Part]
    finish: str
    provider_finish: str
    usage: Usage | None = None


class APIError(Contract):
    status: int
    message: str
    code: str | None = None


class RunRequest(Contract):
    cases: list[Identifier] = Field(default_factory=list, max_length=100)


class Observation(Contract):
    case: str
    provider: str
    model: str
    dialect: Dialect
    endpoint: str
    upstream_endpoint: str | None = None
    mode: Literal["mock", "live"]
    execution: Literal["gateway", "direct-fixture"] = "gateway"
    estimated_cost_usd: float | None = None
    feature: str
    expected: str
    observed: str
    status: Literal["pass", "fail", "unsupported"]
    latency_ms: float
    failure: str | None = None
    request_id: str | None = None
    usage: Usage | None = None


class Report(Contract):
    id: str
    created_at: str
    results: list[Observation]


class SessionCreate(Contract):
    ttl: int = Field(default=3600, ge=1, le=604800)
    metadata: JsonObject = Field(default_factory=dict)


class Session(Contract):
    id: str
    revision: int = 0
    ttl: int
    metadata: JsonObject
    history: list[Message] = Field(default_factory=list)
    previous_response_ids: dict[str, str] = Field(default_factory=dict)


class SessionUpdate(Contract):
    revision: int = Field(ge=0)
    messages: list[Message] = Field(default_factory=list, max_length=100)
    previous_response_ids: dict[Identifier, ProviderID] = Field(default_factory=dict)
    keep_last_turns: int | None = Field(default=None, ge=1, le=100)


class BatchItem(Contract):
    id: Identifier
    case: Identifier


class BatchSubmit(Contract):
    items: list[BatchItem] = Field(min_length=1, max_length=100)

    @model_validator(mode="after")
    def unique_items(self) -> Self:
        if len({item.id for item in self.items}) != len(self.items):
            raise ValueError("Batch item IDs must be unique")
        return self


class BatchResult(Contract):
    id: str
    status: Literal["queued", "running", "completed", "cancelled"]
    results: dict[str, Observation] = Field(default_factory=dict)
    errors: dict[str, str] = Field(default_factory=dict)
