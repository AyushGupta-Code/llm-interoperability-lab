"""FastAPI control plane for compatibility reports, sessions, and batches."""

import asyncio
import os
import secrets
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from typing import Annotated
from uuid import uuid4

import httpx
from fastapi import Depends, FastAPI, Header, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from .models import (
    BatchResult,
    BatchSubmit,
    Report,
    RunRequest,
    Session,
    SessionCreate,
    SessionUpdate,
)
from .reports import markdown
from .sessions import Conflict, Missing, Sessions
from .storage import Storage
from .suite import CASES, Runner
from .telemetry import configure_logging
from .transport import Gateway
from .worker import Worker

Idempotency = Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=128)]


@dataclass(frozen=True)
class Settings:
    token: str | None = None
    gateway_url: str = "http://localhost:4000"
    gateway_token: str | None = None
    openai_fixture: str = "http://localhost:8081"
    anthropic_fixture: str = "http://localhost:8082"
    redis_url: str = "redis://localhost:6379/0"
    database_url: str = "postgresql+asyncpg://lab@localhost/lab"

    @classmethod
    def from_env(cls) -> "Settings":
        defaults = cls()
        return cls(
            token=os.getenv("LAB_API_KEY"),
            gateway_token=os.getenv("LITELLM_MASTER_KEY"),
            gateway_url=os.getenv("LAB_GATEWAY_URL", defaults.gateway_url),
            openai_fixture=os.getenv("LAB_OPENAI_FIXTURE", defaults.openai_fixture),
            anthropic_fixture=os.getenv("LAB_ANTHROPIC_FIXTURE", defaults.anthropic_fixture),
            redis_url=os.getenv("LAB_REDIS_URL", defaults.redis_url),
            database_url=os.getenv("LAB_DATABASE_URL", defaults.database_url),
        )


def create_app(
    settings: Settings | None = None,
    *,
    storage: Storage | None = None,
    redis: Redis | None = None,
    runner: Runner | None = None,
) -> FastAPI:
    """Create the lab API with injectable transports and stores for offline tests."""
    config = settings or Settings.from_env()
    store = storage or Storage(config.database_url)
    cache = redis if redis is not None else Redis.from_url(config.redis_url, socket_timeout=5)
    sessions = Sessions(cache)
    active: Worker | None = None
    runs = asyncio.Semaphore(4)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        nonlocal active
        if runner is None:
            configure_logging()
        async with httpx.AsyncClient() as client:
            backend = runner or Runner(
                Gateway(client, config.gateway_url, config.gateway_token),
                config.openai_fixture,
                config.anthropic_fixture,
            )
            active = Worker(store, cache, backend)
            task = asyncio.create_task(active.run())
            try:
                yield
            finally:
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task
                active = None
                if redis is None:
                    await cache.aclose()
                if storage is None:
                    await store.engine.dispose()

    app = FastAPI(title="LLM Interoperability Lab", version="0.1.0", lifespan=lifespan)

    def authorize(authorization: Annotated[str | None, Header()] = None) -> None:
        if config.token and not secrets.compare_digest(
            (authorization or "").encode(), f"Bearer {config.token}".encode()
        ):
            raise HTTPException(status_code=401, detail="Invalid lab API key")

    protected = [Depends(authorize)]

    def worker() -> Worker:
        if active is None:
            raise HTTPException(503, "Application startup has not completed")
        return active

    @app.middleware("http")
    async def correlation(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        candidate = request.headers.get("x-request-id", "")
        request_id = (
            candidate
            if len(candidate) <= 128 and candidate.isascii() and candidate.isalnum()
            else uuid4().hex
        )
        response = await call_next(request)
        response.headers["x-request-id"] = request_id
        return response

    @app.exception_handler(Missing)
    async def missing(_: Request, exc: Missing) -> JSONResponse:
        return JSONResponse({"detail": str(exc)}, status_code=404)

    @app.exception_handler(Conflict)
    async def conflict(_: Request, exc: Conflict) -> JSONResponse:
        return JSONResponse({"detail": str(exc)}, status_code=409)

    @app.get("/health")
    async def health() -> dict[str, str]:
        try:
            async with store.engine.connect() as connection:
                await connection.execute(text("SELECT id FROM runs LIMIT 1"))
            await cache.execute_command("PING")
        except (RedisError, SQLAlchemyError, OSError) as exc:
            raise HTTPException(503, "Storage unavailable or migrations pending") from exc
        return {"status": "ok"}

    @app.get("/metrics", dependencies=protected)
    async def metrics() -> Response:
        return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)

    @app.get("/cases", dependencies=protected)
    async def cases() -> dict[str, str]:
        return {case.id: case.expected for case in CASES.values()}

    @app.post("/runs", dependencies=protected, status_code=201)
    async def run(body: RunRequest) -> Report:
        ids = body.cases or list(CASES)
        invalid = [case for case in ids if case not in CASES]
        if invalid:
            raise HTTPException(422, f"Unknown cases: {', '.join(invalid)}")
        if runs.locked():
            raise HTTPException(429, "Too many pending runs", headers={"Retry-After": "1"})
        async with runs:
            report = await worker().runner.run([CASES[case] for case in ids])
            await store.save_report(report)
            return report

    @app.get("/runs/{report_id}", dependencies=protected)
    async def get_run(report_id: str) -> Report:
        return await store.report(report_id)

    @app.get("/runs/{report_id}/markdown", dependencies=protected)
    async def get_markdown(report_id: str) -> Response:
        return Response(markdown(await store.report(report_id)), media_type="text/markdown")

    @app.post("/sessions", dependencies=protected, status_code=201)
    async def create_session(body: SessionCreate) -> Session:
        return await sessions.create(body)

    @app.get("/sessions/{session_id}", dependencies=protected)
    async def get_session(session_id: str) -> Session:
        return await sessions.get(session_id)

    @app.patch("/sessions/{session_id}", dependencies=protected)
    async def update_session(session_id: str, body: SessionUpdate, idem: Idempotency) -> Session:
        try:
            return await sessions.update(session_id, body, idem)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc

    @app.post("/batches", dependencies=protected, status_code=202)
    async def submit(body: BatchSubmit, idem: Idempotency) -> BatchResult:
        batch = await store.submit(body, idem)
        if batch.status == "queued":
            await worker().wake(batch.id)
        return batch

    @app.get("/batches/{batch_id}", dependencies=protected)
    async def get_batch(batch_id: str) -> BatchResult:
        return await store.batch(batch_id)

    @app.post("/batches/{batch_id}/cancel", dependencies=protected)
    async def cancel(batch_id: str) -> BatchResult:
        return await store.cancel(batch_id)

    return app
