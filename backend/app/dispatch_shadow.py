"""Read-only dispatch integration contract and durable dispatcher review journal."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Annotated, Literal, Protocol

from pydantic import AwareDatetime, BaseModel, Field, ValidationError

from backend.app.models import ActorContext, PourHoldError
from backend.app.repository import compute_payload_hash

Key = Annotated[str, Field(min_length=1, max_length=160)]
_SOURCE_STATUSES = {
    "READY": "QUEUED",
    "MIXING": "BATCHING",
    "OUT_FOR_DELIVERY": "IN_TRANSIT",
    "ON_HOLD": "HELD",
    "DELIVERED": "DELIVERED",
    "CANCELLED": "CANCELLED",
}


class DispatchLoad(BaseModel):
    """Normalized input contract. Provider-specific mapping belongs in the feed."""

    external_order_id: Key
    external_load_id: Key
    site_key: Key
    load_number: int = Field(gt=0, strict=True)
    source_status: Key
    batch_started_at: AwareDatetime | None
    source_updated_at: AwareDatetime
    version: Key
    provider_reference: Key | None = None

    @property
    def status(self) -> str:
        return _SOURCE_STATUSES.get(self.source_status, "UNKNOWN")


class DispatchSnapshot(BaseModel):
    event_id: Key
    observed_at: AwareDatetime
    loads: list[DispatchLoad]


class DispatchFeed(Protocol):
    """A feed instance is bound to exactly one authorized tenant and plant."""

    source: Literal["contract_fixture", "vendor_sandbox", "plant_shadow"]
    org_id: str
    plant_id: str

    def read(self) -> DispatchSnapshot: ...


class FixtureDispatchFeed:
    """Reads the versioned PourHold fixture format from a local file."""

    source: Literal["contract_fixture"] = "contract_fixture"
    org_id = "demo-rmc"
    plant_id = "PLANT-01"

    def __init__(self, path: Path) -> None:
        self.path = path

    def read(self) -> DispatchSnapshot:
        try:
            return DispatchSnapshot.model_validate_json(self.path.read_text(encoding="utf-8-sig"))
        except (OSError, UnicodeError, ValidationError):
            raise PourHoldError(503, "DISPATCH_FEED_UNAVAILABLE", "The dispatch feed is unavailable.") from None


class ShadowReviewRequest(BaseModel):
    operation_id: Key
    external_order_id: Key
    external_load_id: Key
    expected_version: Key


def _observation(snapshot: DispatchSnapshot, load: DispatchLoad) -> dict:
    return {
        "event_id": snapshot.event_id, "status": load.status, "version": load.version,
        "observed_at": snapshot.observed_at.isoformat(), "provider_reference": load.provider_reference,
        "source_updated_at": load.source_updated_at.isoformat(),
    }


class DispatchShadow:
    def __init__(self, feed: DispatchFeed, journal: Path, freshness_seconds: int = 60) -> None:
        self.feed = feed
        self.journal = journal
        self.freshness = timedelta(seconds=freshness_seconds)
        journal.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(journal)) as db, db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS shadow_reviews (
                    operation_id TEXT PRIMARY KEY,
                    scope TEXT NOT NULL,
                    request_hash TEXT NOT NULL,
                    payload TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS shadow_observations (
                    operation_id TEXT NOT NULL,
                    event_id TEXT NOT NULL,
                    snapshot_hash TEXT NOT NULL,
                    PRIMARY KEY (operation_id, event_id)
                );
            """)

    def _scope(self, actor: ActorContext) -> str:
        if (actor.role, actor.org_id, actor.plant_scope) != (
            "dispatcher", self.feed.org_id, self.feed.plant_id
        ):
            raise PourHoldError(403, "FORBIDDEN_SCOPE", "The dispatch feed is outside your review scope.")
        return json.dumps([self.feed.source, actor.org_id, actor.plant_scope])

    def _snapshot(self) -> DispatchSnapshot:
        try:
            snapshot = self.feed.read()
        except (OSError, TimeoutError):
            raise PourHoldError(503, "DISPATCH_FEED_UNAVAILABLE", "The dispatch feed is unavailable.") from None
        identities = {(load.external_order_id, load.external_load_id) for load in snapshot.loads}
        if len(identities) != len(snapshot.loads) or any(
            load.source_updated_at > snapshot.observed_at
            or (load.batch_started_at and load.batch_started_at > snapshot.observed_at)
            for load in snapshot.loads
        ):
            raise PourHoldError(503, "INVALID_DISPATCH_SNAPSHOT", "The dispatch snapshot has conflicting identities or times.")
        return snapshot

    def _fresh(self, snapshot: DispatchSnapshot, now: datetime) -> bool:
        return timedelta(0) <= now - snapshot.observed_at <= self.freshness

    def loads(self, actor: ActorContext) -> dict:
        self._scope(actor)
        snapshot = self._snapshot()
        return {
            "source": self.feed.source, "read_only": True, "event_id": snapshot.event_id,
            "observed_at": snapshot.observed_at, "fresh": self._fresh(snapshot, datetime.now(timezone.utc)),
            "loads": [load.model_dump() | {"status": load.status} for load in snapshot.loads],
        }

    def reviews(self, actor: ActorContext) -> list[dict]:
        scope = self._scope(actor)
        with closing(sqlite3.connect(self.journal)) as db:
            return [json.loads(row[0]) for row in db.execute(
                "SELECT payload FROM shadow_reviews WHERE scope = ? ORDER BY rowid", (scope,)
            )]

    def _read_for_review(self, request: ShadowReviewRequest) -> tuple[DispatchSnapshot | None, DispatchLoad | None]:
        try:
            snapshot = self._snapshot()
        except PourHoldError:
            return None, None
        load = next((item for item in snapshot.loads if (
            item.external_order_id, item.external_load_id
        ) == (request.external_order_id, request.external_load_id)), None)
        return snapshot, load

    def submit(self, actor: ActorContext, request: ShadowReviewRequest) -> dict:
        scope = self._scope(actor)
        request_data = request.model_dump()
        request_hash = compute_payload_hash(request_data)
        snapshot, load = self._read_for_review(request)
        now = datetime.now(timezone.utc)
        if snapshot is None:
            decision = "HOLD_STATUS_UNKNOWN"
        elif load is None:
            decision = "UNMAPPED_LOAD"
        elif not self._fresh(snapshot, now):
            decision = "STALE_SNAPSHOT"
        elif load.version != request.expected_version:
            decision = "EXTERNAL_VERSION_CONFLICT"
        elif load.status == "UNKNOWN":
            decision = "HOLD_STATUS_UNKNOWN"
        elif load.status != "QUEUED" or load.batch_started_at is not None:
            decision = "NOT_HOLDABLE"
        else:
            decision = "REVIEW_RECOMMENDED"
        initial_observation = _observation(snapshot, load) if snapshot and load and self._fresh(snapshot, now) else None
        result = {
            **request_data, "source": self.feed.source, "decision": decision,
            "review_required": True, "external_write_attempted": False,
            "created_at": now.isoformat(), "requested_by": actor.actor_id,
            "observed_version": load.version if load else None,
            "snapshot_id": snapshot.event_id if snapshot else None,
            "last_observation": initial_observation,
            "reconciliation_status": "HOLD_STATUS_UNKNOWN" if decision == "HOLD_STATUS_UNKNOWN" else None,
        }
        with closing(sqlite3.connect(self.journal)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            existing = db.execute(
                "SELECT scope, request_hash, payload FROM shadow_reviews WHERE operation_id = ?",
                (request.operation_id,),
            ).fetchone()
            if existing:
                if existing[0] != scope:
                    raise PourHoldError(403, "FORBIDDEN_SCOPE", "This review belongs to a different scope.")
                if existing[1] != request_hash:
                    raise PourHoldError(409, "IDEMPOTENCY_MISMATCH", "This operation ID has different inputs.")
                return json.loads(existing[2])
            db.execute(
                "INSERT INTO shadow_reviews VALUES (?, ?, ?, ?)",
                (request.operation_id, scope, request_hash, json.dumps(result)),
            )
            if snapshot and initial_observation:
                db.execute(
                    "INSERT INTO shadow_observations VALUES (?, ?, ?)",
                    (request.operation_id, snapshot.event_id, compute_payload_hash(snapshot.model_dump(mode="json"))),
                )
        return result

    def reconcile(self, actor: ActorContext, operation_id: str) -> dict:
        scope = self._scope(actor)
        with closing(sqlite3.connect(self.journal)) as db:
            row = db.execute(
                "SELECT payload FROM shadow_reviews WHERE operation_id = ? AND scope = ?", (operation_id, scope)
            ).fetchone()
        if row is None:
            raise PourHoldError(404, "REVIEW_NOT_FOUND", "The dispatch review was not found.")
        request = ShadowReviewRequest.model_validate_json(row[0])
        snapshot, load = self._read_for_review(request)
        fresh = snapshot is not None and load is not None and self._fresh(snapshot, datetime.now(timezone.utc))
        observation = _observation(snapshot, load) if snapshot and load and fresh else None
        with closing(sqlite3.connect(self.journal)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            current = json.loads(db.execute(
                "SELECT payload FROM shadow_reviews WHERE operation_id = ? AND scope = ?", (operation_id, scope)
            ).fetchone()[0])
            if observation and snapshot and load:
                event_hash = compute_payload_hash(snapshot.model_dump(mode="json"))
                seen = db.execute(
                    "SELECT snapshot_hash FROM shadow_observations WHERE operation_id = ? AND event_id = ?",
                    (operation_id, snapshot.event_id),
                ).fetchone()
                if seen and seen[0] != event_hash:
                    raise PourHoldError(409, "SNAPSHOT_ID_CONFLICT", "A dispatch event was reused with different data.")
                if not seen:
                    db.execute("INSERT INTO shadow_observations VALUES (?, ?, ?)",
                               (operation_id, snapshot.event_id, event_hash))
                previous = current["last_observation"]
                if previous and observation["source_updated_at"] == previous["source_updated_at"] and any(
                    observation[key] != previous[key] for key in ("status", "version", "provider_reference")
                ):
                    raise PourHoldError(409, "SOURCE_TIME_CONFLICT", "Different dispatch data share the same source time.")
                if not previous or (not seen and
                    snapshot.observed_at >= datetime.fromisoformat(previous["observed_at"])
                    and load.source_updated_at >= datetime.fromisoformat(previous["source_updated_at"])
                ):
                    current["last_observation"] = observation
            latest = current["last_observation"]
            current["reconciliation_status"] = "OBSERVED" if (
                observation and latest and latest["status"] != "UNKNOWN"
            ) else "HOLD_STATUS_UNKNOWN"
            db.execute("UPDATE shadow_reviews SET payload = ? WHERE operation_id = ?",
                       (json.dumps(current), operation_id))
        return current
