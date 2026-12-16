"""HTTP execution against LiteLLM or a configured provider endpoint."""

import asyncio
import time
from dataclasses import dataclass, field

import httpx

from .adapters import ProtocolError, Wire, encode, normalize, normalize_error
from .models import APIError, Dialect, Reply, Request
from .retry import TRANSIENT, RetryPolicy
from .streaming import Stream, frames
from .telemetry import ATTEMPTS


class ProviderError(Exception):
    """A provider returned an HTTP error."""

    def __init__(self, error: APIError, retry_after: str | None = None) -> None:
        super().__init__(error.message)
        self.error = error
        self.retry_after = retry_after


class CircuitOpen(Exception):
    """The target is in its circuit-breaker cooldown."""


@dataclass
class Circuit:
    failures: int = 0
    open_until: float = 0
    probing: bool = False


@dataclass(frozen=True)
class Execution:
    reply: Reply
    events: tuple[str, ...] = ()


@dataclass
class Gateway:
    client: httpx.AsyncClient
    base_url: str
    api_key: str | None = None
    timeout: float = 10
    retry: RetryPolicy = field(default_factory=RetryPolicy)
    breaker_threshold: int = 0
    cooldown: float = 30
    circuits: dict[tuple[Dialect, str], Circuit] = field(default_factory=dict, init=False)

    async def _send(self, dialect: Dialect, body: Wire, request_id: str) -> Execution:
        headers = {"x-request-id": request_id}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        if dialect == Dialect.MESSAGES:
            headers["anthropic-version"] = "2023-06-01"
        async with (
            asyncio.timeout(self.timeout),
            self.client.stream(
                "POST",
                self.base_url.rstrip("/") + dialect.endpoint,
                json=body,
                headers=headers,
                timeout=self.timeout,
            ) as response,
        ):
            if response.is_error:
                await response.aread()
                try:
                    error = response.json()
                except ValueError:
                    error = {"message": response.text[:500]}
                if not isinstance(error, dict):
                    error = {"message": str(error)[:500]}
                raise ProviderError(
                    normalize_error(response.status_code, error),
                    response.headers.get("retry-after"),
                )
            if body["stream"]:
                if "text/event-stream" not in response.headers.get("content-type", ""):
                    raise ProtocolError("Expected text/event-stream")
                stream = Stream(dialect)
                count = 0
                async for event, data in frames(response.aiter_lines()):
                    count += 1
                    if count > 20_000 or len(data) > 2_000_000:
                        raise ProtocolError("SSE safety limit exceeded")
                    stream.add(event, data)
                return Execution(stream.reply(), tuple(stream.events))
            await response.aread()
            try:
                payload = response.json()
            except ValueError as exc:
                raise ProtocolError("Expected a JSON object") from exc
            if not isinstance(payload, dict):
                raise ProtocolError("Expected a JSON object")
            return Execution(normalize(payload, dialect))

    async def _attempts(self, dialect: Dialect, body: Wire, request_id: str) -> Execution:
        for attempt in range(self.retry.attempts):
            retry_after = None
            try:
                result = await self._send(dialect, body, request_id)
                ATTEMPTS.labels(dialect, "success").inc()
                return result
            except ProviderError as exc:
                ATTEMPTS.labels(dialect, str(exc.error.status)).inc()
                if exc.error.status not in TRANSIENT or attempt + 1 == self.retry.attempts:
                    raise
                retry_after = exc.retry_after
            except (TimeoutError, httpx.TransportError):
                ATTEMPTS.labels(dialect, "transport_error").inc()
                if attempt + 1 == self.retry.attempts:
                    raise
            except ProtocolError:
                ATTEMPTS.labels(dialect, "protocol_error").inc()
                raise
            await asyncio.sleep(self.retry.delay(attempt, retry_after))
        raise AssertionError("Retry policy must allow at least one attempt")

    async def execute(self, dialect: Dialect, request: Request, request_id: str) -> Execution:
        """Execute a bounded probe. Retries can repeat a submitted provider operation."""
        body = encode(request, dialect)
        if not self.breaker_threshold:
            return await self._attempts(dialect, body, request_id)
        key = (dialect, request.model)
        circuit = self.circuits.setdefault(key, Circuit())
        if circuit.probing or circuit.open_until > time.monotonic():
            raise CircuitOpen(f"Circuit open for {request.model}/{dialect}")
        circuit.probing = bool(circuit.open_until)
        try:
            result = await self._attempts(dialect, body, request_id)
        except (ProviderError, TimeoutError, httpx.TransportError) as exc:
            if not isinstance(exc, ProviderError) or exc.error.status in TRANSIENT:
                circuit.failures += 1
                if circuit.failures >= self.breaker_threshold:
                    circuit.open_until = time.monotonic() + self.cooldown
            else:
                circuit.failures = 0
                circuit.open_until = 0
            raise
        else:
            circuit.failures = 0
            circuit.open_until = 0
            return result
        finally:
            circuit.probing = False

    async def fallback(
        self, dialect: Dialect, request: Request, request_id: str, alternate: str
    ) -> Execution:
        """Probe an explicitly named fallback for a stateless request."""
        if request.previous_response_id:
            raise ValueError("Provider-scoped response IDs cannot cross fallbacks")
        try:
            return await self.execute(dialect, request, request_id)
        except ProviderError as exc:
            if exc.error.status not in TRANSIENT:
                raise
        except (CircuitOpen, TimeoutError, httpx.TransportError):
            pass
        return await self.execute(
            dialect, request.model_copy(update={"model": alternate}), request_id
        )
