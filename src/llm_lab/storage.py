"""Durable reports and at-least-once, leased application batches."""

from datetime import UTC, datetime
from typing import cast
from uuid import uuid4

from sqlalchemy import JSON, Float, Integer, String, or_, select, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from .models import BatchResult, BatchSubmit, JsonObject, Observation, Report
from .sessions import Conflict, Missing, fingerprint


class Base(DeclarativeBase):
    pass


class RunRow(Base):
    __tablename__ = "runs"

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    created_at: Mapped[str] = mapped_column(String(40), nullable=False)
    payload: Mapped[JsonObject] = mapped_column(JSON, nullable=False)


class BatchRow(Base):
    __tablename__ = "batches"

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    created_at: Mapped[str] = mapped_column(String(40), nullable=False)
    idem: Mapped[str | None] = mapped_column(String(128), unique=True)
    fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(String(16), index=True)
    payload: Mapped[JsonObject] = mapped_column(JSON, nullable=False)
    results: Mapped[JsonObject] = mapped_column(JSON, nullable=False)
    errors: Mapped[JsonObject] = mapped_column(JSON, nullable=False)
    claim: Mapped[str | None] = mapped_column(String(32))
    lease_until: Mapped[float | None] = mapped_column(Float)
    attempts: Mapped[int] = mapped_column(Integer, default=0)


class Storage:
    def __init__(self, url: str) -> None:
        self.engine: AsyncEngine = create_async_engine(url, pool_pre_ping=True)
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)

    async def save_report(self, report: Report) -> None:
        async with self.sessions.begin() as db:
            db.add(
                RunRow(
                    id=report.id,
                    created_at=report.created_at,
                    payload=report.model_dump(mode="json"),
                )
            )

    async def report(self, report_id: str) -> Report:
        async with self.sessions() as db:
            row = await db.get(RunRow, report_id)
            if row is None:
                raise Missing("Report not found")
            return Report.model_validate(row.payload)

    @staticmethod
    def _result(row: BatchRow) -> BatchResult:
        return BatchResult.model_validate(
            {"id": row.id, "status": row.status, "results": row.results, "errors": row.errors}
        )

    async def submit(self, body: BatchSubmit, idem: str | None) -> BatchResult:
        payload = body.model_dump(mode="json")
        digest = fingerprint(payload)
        row = BatchRow(
            id=uuid4().hex,
            idem=idem,
            fingerprint=digest,
            status="queued",
            created_at=datetime.now(UTC).isoformat(),
            payload=payload,
            results={},
            errors={},
        )
        try:
            async with self.sessions.begin() as db:
                db.add(row)
            return self._result(row)
        except IntegrityError:
            if idem is None:
                raise
            async with self.sessions() as db:
                existing = await db.scalar(select(BatchRow).where(BatchRow.idem == idem))
                if existing is None:
                    raise
                if existing.fingerprint != digest:
                    raise Conflict("Idempotency key already used for a different batch") from None
                return self._result(existing)

    async def batch(self, batch_id: str) -> BatchResult:
        async with self.sessions() as db:
            row = await db.get(BatchRow, batch_id)
            if row is None:
                raise Missing("Batch not found")
            return self._result(row)

    async def cancel(self, batch_id: str) -> BatchResult:
        async with self.sessions.begin() as db:
            await db.execute(
                update(BatchRow)
                .where(BatchRow.id == batch_id, BatchRow.status.in_(["queued", "running"]))
                .values(status="cancelled", claim=None, lease_until=None)
            )
            row = await db.get(BatchRow, batch_id)
            if row is None:
                raise Missing("Batch not found")
            return self._result(row)

    async def claim(self, lease: float, max_attempts: int = 3) -> BatchRow | None:
        now = datetime.now(UTC).timestamp()
        available = or_(
            BatchRow.status == "queued",
            (BatchRow.status == "running") & (BatchRow.lease_until <= now),
        )
        async with self.sessions.begin() as db:
            row = await db.scalar(
                select(BatchRow)
                .where(available)
                .order_by(BatchRow.created_at, BatchRow.id)
                .limit(1)
                .with_for_update(skip_locked=True)
            )
            if row is None:
                return None
            if row.attempts >= max_attempts:
                body = BatchSubmit.model_validate(row.payload)
                row.errors = {
                    **row.errors,
                    **{
                        item.id: "Worker lease retries exhausted"
                        for item in body.items
                        if item.id not in row.results and item.id not in row.errors
                    },
                }
                row.status, row.claim, row.lease_until = "completed", None, None
                return None
            row.status = "running"
            row.claim = uuid4().hex
            row.lease_until = now + lease
            row.attempts += 1
            return row

    async def record(
        self, row: BatchRow, item_id: str, outcome: Observation | str, lease: float
    ) -> bool:
        """Store one correlated result and renew the claim if it still belongs to this worker."""
        if isinstance(outcome, Observation):
            row.results = {**row.results, item_id: outcome.model_dump(mode="json")}
        else:
            row.errors = {**row.errors, item_id: outcome}
        return await self._claimed_update(
            row,
            status="running",
            results=row.results,
            errors=row.errors,
            lease_until=datetime.now(UTC).timestamp() + lease,
        )

    async def finish(self, row: BatchRow) -> bool:
        return await self._claimed_update(row, status="completed", claim=None, lease_until=None)

    async def _claimed_update(self, row: BatchRow, **values: object) -> bool:
        assert row.claim is not None
        async with self.sessions.begin() as db:
            result = await db.execute(
                update(BatchRow)
                .where(
                    BatchRow.id == row.id,
                    BatchRow.claim == row.claim,
                    BatchRow.status == "running",
                    BatchRow.lease_until > datetime.now(UTC).timestamp(),
                )
                .values(**values)
            )
            return cast(CursorResult[object], result).rowcount == 1
