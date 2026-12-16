"""Typed synchronous and asynchronous HTTP clients."""

import asyncio
import time
from collections.abc import Mapping
from types import TracebackType
from typing import Self
from urllib.parse import quote

import httpx

from .models import (
    BatchResult,
    BatchSubmit,
    Contract,
    Report,
    RunRequest,
    Session,
    SessionCreate,
    SessionUpdate,
)
from .retry import TRANSIENT, RetryPolicy


class LabError(Exception):
    """Base exception for SDK request and protocol errors."""


class TransportError(LabError):
    """A connection or timeout failed after the configured retry budget."""


class HTTPError(LabError):
    """The Lab returned a non-success HTTP status."""

    def __init__(self, response: httpx.Response) -> None:
        self.status_code = response.status_code
        self.request_id = response.headers.get("x-request-id")
        try:
            self.detail = response.json()
        except ValueError:
            self.detail = response.text[:1000]
        super().__init__(f"HTTP {self.status_code}: {self.detail}")


class AuthenticationError(HTTPError):
    """The Lab rejected the configured credentials."""


class NotFoundError(HTTPError):
    """The resource does not exist or has expired."""


class ConflictError(HTTPError):
    """The request conflicts with the resource's current state."""


class RateLimitError(HTTPError):
    """The Lab rejected the request due to capacity or rate limits."""


def _check(response: httpx.Response) -> httpx.Response:
    if not response.is_success:
        kind = {
            401: AuthenticationError,
            403: AuthenticationError,
            404: NotFoundError,
            409: ConflictError,
            429: RateLimitError,
        }.get(response.status_code, HTTPError)
        raise kind(response)
    return response


def _headers(token: str | None) -> Mapping[str, str]:
    return {"Authorization": f"Bearer {token}"} if token else {}


def _path(prefix: str, resource: str) -> str:
    return f"{prefix}/{quote(resource, safe='')}"


class Client:
    """Synchronous client. Only reads and explicitly replayable writes retry."""

    def __init__(
        self,
        base_url: str,
        *,
        token: str | None = None,
        timeout: float | httpx.Timeout = 30,
        retry: RetryPolicy | None = None,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self._http = httpx.Client(
            base_url=base_url, headers=_headers(token), timeout=timeout, transport=transport
        )
        self.retry = retry or RetryPolicy()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_: type[BaseException] | BaseException | TracebackType | None) -> None:
        self.close()

    def close(self) -> None:
        """Close the underlying connection pool."""
        self._http.close()

    def _request(
        self, method: str, path: str, body: Contract | None = None, idem: str | None = None
    ) -> httpx.Response:
        attempts = self.retry.attempts if method == "GET" or idem else 1
        for attempt in range(attempts):
            retry_after = None
            try:
                response = self._http.request(
                    method,
                    path,
                    json=body.model_dump(mode="json", by_alias=True) if body else None,
                    headers={"Idempotency-Key": idem} if idem else None,
                )
            except httpx.TransportError as exc:
                if attempt + 1 == attempts:
                    raise TransportError(str(exc)) from exc
            else:
                if response.status_code not in TRANSIENT or attempt + 1 == attempts:
                    return _check(response)
                retry_after = response.headers.get("retry-after")
            time.sleep(self.retry.delay(attempt, retry_after))
        raise AssertionError("Retry policy must allow at least one attempt")

    def run(self, body: RunRequest | None = None) -> Report:
        """Execute selected compatibility cases, or the full mock suite."""
        return Report.model_validate_json(
            self._request("POST", "/runs", body or RunRequest()).content
        )

    def report(self, report_id: str) -> Report:
        """Retrieve a persisted report."""
        return Report.model_validate_json(self._request("GET", _path("/runs", report_id)).content)

    def report_markdown(self, report_id: str) -> str:
        """Retrieve a report as Markdown."""
        return self._request("GET", _path("/runs", report_id) + "/markdown").text

    def create_session(self, body: SessionCreate | None = None) -> Session:
        return Session.model_validate_json(
            self._request("POST", "/sessions", body or SessionCreate()).content
        )

    def session(self, session_id: str) -> Session:
        return Session.model_validate_json(
            self._request("GET", _path("/sessions", session_id)).content
        )

    def update_session(
        self, session_id: str, body: SessionUpdate, *, idempotency_key: str
    ) -> Session:
        return Session.model_validate_json(
            self._request("PATCH", _path("/sessions", session_id), body, idempotency_key).content
        )

    def submit_batch(self, body: BatchSubmit, *, idempotency_key: str) -> BatchResult:
        return BatchResult.model_validate_json(
            self._request("POST", "/batches", body, idempotency_key).content
        )

    def batch(self, batch_id: str) -> BatchResult:
        return BatchResult.model_validate_json(
            self._request("GET", _path("/batches", batch_id)).content
        )

    def cancel_batch(self, batch_id: str) -> BatchResult:
        return BatchResult.model_validate_json(
            self._request("POST", _path("/batches", batch_id) + "/cancel").content
        )


class AsyncClient:
    """Asynchronous client with the same operations and retry semantics."""

    def __init__(
        self,
        base_url: str,
        *,
        token: str | None = None,
        timeout: float | httpx.Timeout = 30,
        retry: RetryPolicy | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._http = httpx.AsyncClient(
            base_url=base_url, headers=_headers(token), timeout=timeout, transport=transport
        )
        self.retry = retry or RetryPolicy()

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self, *_: type[BaseException] | BaseException | TracebackType | None
    ) -> None:
        await self.close()

    async def close(self) -> None:
        """Close the underlying connection pool."""
        await self._http.aclose()

    async def _request(
        self, method: str, path: str, body: Contract | None = None, idem: str | None = None
    ) -> httpx.Response:
        attempts = self.retry.attempts if method == "GET" or idem else 1
        for attempt in range(attempts):
            retry_after = None
            try:
                response = await self._http.request(
                    method,
                    path,
                    json=body.model_dump(mode="json", by_alias=True) if body else None,
                    headers={"Idempotency-Key": idem} if idem else None,
                )
            except httpx.TransportError as exc:
                if attempt + 1 == attempts:
                    raise TransportError(str(exc)) from exc
            else:
                if response.status_code not in TRANSIENT or attempt + 1 == attempts:
                    return _check(response)
                retry_after = response.headers.get("retry-after")
            await asyncio.sleep(self.retry.delay(attempt, retry_after))
        raise AssertionError("Retry policy must allow at least one attempt")

    async def run(self, body: RunRequest | None = None) -> Report:
        """Execute selected compatibility cases, or the full mock suite."""
        response = await self._request("POST", "/runs", body or RunRequest())
        return Report.model_validate_json(response.content)

    async def report(self, report_id: str) -> Report:
        """Retrieve a persisted report."""
        response = await self._request("GET", _path("/runs", report_id))
        return Report.model_validate_json(response.content)

    async def report_markdown(self, report_id: str) -> str:
        """Retrieve a report as Markdown."""
        response = await self._request("GET", _path("/runs", report_id) + "/markdown")
        return response.text

    async def create_session(self, body: SessionCreate | None = None) -> Session:
        response = await self._request("POST", "/sessions", body or SessionCreate())
        return Session.model_validate_json(response.content)

    async def session(self, session_id: str) -> Session:
        response = await self._request("GET", _path("/sessions", session_id))
        return Session.model_validate_json(response.content)

    async def update_session(
        self, session_id: str, body: SessionUpdate, *, idempotency_key: str
    ) -> Session:
        response = await self._request(
            "PATCH", _path("/sessions", session_id), body, idempotency_key
        )
        return Session.model_validate_json(response.content)

    async def submit_batch(self, body: BatchSubmit, *, idempotency_key: str) -> BatchResult:
        response = await self._request("POST", "/batches", body, idempotency_key)
        return BatchResult.model_validate_json(response.content)

    async def batch(self, batch_id: str) -> BatchResult:
        response = await self._request("GET", _path("/batches", batch_id))
        return BatchResult.model_validate_json(response.content)

    async def cancel_batch(self, batch_id: str) -> BatchResult:
        response = await self._request("POST", _path("/batches", batch_id) + "/cancel")
        return BatchResult.model_validate_json(response.content)
