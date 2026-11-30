import logging
import math
import uuid
from datetime import datetime
from typing import List, Optional

from fastapi import APIRouter, Depends, Query, status
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from app.core.config import settings
from app.core.database import get_db
from app.core.rate_limit import rate_limit_by_user
from app.dependencies.auth import get_current_user_id
from app.dependencies.trip import get_trip_membership, require_trip_member
from app.models.trip import Trip
from app.schemas.location import (
    DEFAULT_LOCATION_HISTORY_LIMIT,
    MAX_LOCATION_HISTORY_LIMIT,
    LocationBatchCreate,
    LocationBatchResponse,
    LocationCreate,
    LocationHistoryItem,
    LocationHistoryQuery,
    LocationResponse,
    StandaloneLocationBatchCreate,
    StandaloneLocationCreate,
)
from app.services import location_service, trip_service

router = APIRouter(tags=["Locations"])


# A generous per-minute translation of the same steady-state GPS pacing
# guard the WebSocket path enforces (MAX_LOCATION_UPDATES_PER_SECOND) —
# GPS is high-frequency, legitimate traffic, so this must never be as
# tight as e.g. the join-code/SOS limits. Rounded up so a client sending
# at exactly the configured per-second rate is never spuriously rejected
# by a stricter per-minute rounding. A lambda (re-read on every request,
# not computed once at import time) — see LimitSpec in app/core/rate_limit.py.
def _location_rate_limit_per_minute() -> int:
    return math.ceil(settings.MAX_LOCATION_UPDATES_PER_SECOND * 60)


async def _sync_live_state_and_broadcast(trip: Trip, uid: uuid.UUID, recorded) -> None:
    try:
        from app.core.redis import get_redis
        from app.services import live_state_service, presence_service
        from app.websocket.manager import publish_event
        from app.websocket.schemas import build_location_update_event

        try:
            redis = get_redis()
        except RuntimeError:
            redis = None
        recorded_at_iso = recorded.recorded_at.isoformat() if hasattr(recorded.recorded_at, "isoformat") else str(recorded.recorded_at)
        accepted_live = await live_state_service.set_live_location(
            redis,
            trip.id,
            uid,
            latitude=recorded.latitude,
            longitude=recorded.longitude,
            accuracy=recorded.accuracy,
            speed=recorded.speed,
            heading=recorded.heading,
            recorded_at=recorded_at_iso,
            updated_at=recorded_at_iso,
        )
        await presence_service.mark_online(redis, trip.id, uid)
        if accepted_live:
            event = build_location_update_event(
                user_id=uid,
                latitude=recorded.latitude,
                longitude=recorded.longitude,
                accuracy=recorded.accuracy,
                speed=recorded.speed,
                heading=recorded.heading,
                recorded_at=recorded_at_iso,
            )
            await publish_event(redis, str(trip.id), event, exclude_user_id=str(uid))
    except Exception:
        logging.getLogger("rally.locations").exception(
            "Failed to update live state or broadcast location for trip %s user %s", trip.id, uid
        )


def _reject_null_island(lat: float, lon: float) -> None:
    if lat == 0.0 and lon == 0.0:
        from app.core.errors import AppHTTPException
        raise AppHTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            code="INVALID_LOCATION",
            detail="Invalid (0, 0) Null Island coordinates.",
        )


@router.post(
    "/trips/{trip_id}/locations",
    response_model=LocationResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(rate_limit_by_user("location", _location_rate_limit_per_minute))],
)
async def submit_location_endpoint(
    data: LocationCreate,
    trip: Trip = Depends(require_trip_member),
    user_id: str = Depends(get_current_user_id),
    db: Session = Depends(get_db),
):
    """Record one GPS reading. Requires an active member of the trip's
    group, and the trip must currently be ACTIVE."""
    _reject_null_island(data.latitude, data.longitude)
    uid = uuid.UUID(user_id)
    recorded = await run_in_threadpool(location_service.record_location, db, trip, uid, data)
    await _sync_live_state_and_broadcast(trip, uid, recorded)
    return recorded


@router.post(
    "/trips/{trip_id}/locations/batch",
    response_model=LocationBatchResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(rate_limit_by_user("location", _location_rate_limit_per_minute))],
)
async def submit_location_batch_endpoint(
    data: LocationBatchCreate,
    trip: Trip = Depends(require_trip_member),
    user_id: str = Depends(get_current_user_id),
    db: Session = Depends(get_db),
):
    """Bulk-flush buffered offline GPS pings in chronological order."""
    uid = uuid.UUID(user_id)
    recorded_rows = await run_in_threadpool(location_service.record_location_batch, db, trip, uid, data.locations)
    latest = recorded_rows[-1] if recorded_rows else None
    if latest is not None:
        await _sync_live_state_and_broadcast(trip, uid, latest)
    return LocationBatchResponse(accepted_count=len(recorded_rows), latest=latest)


@router.post(
    "/locations",
    response_model=LocationResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(rate_limit_by_user("location", _location_rate_limit_per_minute))],
)
async def submit_standalone_location_endpoint(
    data: StandaloneLocationCreate,
    user_id: str = Depends(get_current_user_id),
    db: Session = Depends(get_db),
):
    """Flat REST GPS ingestion endpoint (`POST /api/v1/locations`) with strict
    JWT `sub` user extraction and trip membership verification."""
    _reject_null_island(data.latitude, data.longitude)
    trip = await run_in_threadpool(trip_service.get_trip_by_id, db, data.trip_id)
    if not trip:
        from app.core.errors import AppHTTPException
        raise AppHTTPException(status_code=404, code="TRIP_NOT_FOUND", detail="Trip not found.")
    # Enforce active group membership for this trip
    await run_in_threadpool(lambda: get_trip_membership(user_id=user_id, trip=trip, db=db))
    uid = uuid.UUID(user_id)
    recorded = await run_in_threadpool(location_service.record_location, db, trip, uid, data)
    await _sync_live_state_and_broadcast(trip, uid, recorded)
    return recorded


@router.post(
    "/locations/batch",
    response_model=LocationBatchResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(rate_limit_by_user("location", _location_rate_limit_per_minute))],
)
async def submit_standalone_location_batch_endpoint(
    data: StandaloneLocationBatchCreate,
    user_id: str = Depends(get_current_user_id),
    db: Session = Depends(get_db),
):
    """Flat batch REST GPS ingestion endpoint (`POST /api/v1/locations/batch`)."""
    trip = await run_in_threadpool(trip_service.get_trip_by_id, db, data.trip_id)
    if not trip:
        from app.core.errors import AppHTTPException
        raise AppHTTPException(status_code=404, code="TRIP_NOT_FOUND", detail="Trip not found.")
    await run_in_threadpool(lambda: get_trip_membership(user_id=user_id, trip=trip, db=db))
    uid = uuid.UUID(user_id)
    recorded_rows = await run_in_threadpool(location_service.record_location_batch, db, trip, uid, data.locations)
    latest = recorded_rows[-1] if recorded_rows else None
    if latest is not None:
        await _sync_live_state_and_broadcast(trip, uid, latest)
    return LocationBatchResponse(accepted_count=len(recorded_rows), latest=latest)


@router.get("/trips/{trip_id}/locations/live")
@router.get("/trips/{trip_id}/live")
async def get_live_trip_locations_endpoint(
    trip: Trip = Depends(require_trip_member),
    db: Session = Depends(get_db),
):
    """Initial state hydration endpoint: returns every active member's latest
    live coordinates and online/offline presence directly from Redis."""
    from sqlalchemy import select
    from app.core.redis import get_redis
    from app.models.enums import MemberStatus
    from app.models.group_member import GroupMember
    from app.services import live_state_service

    def _load_member_ids() -> List[uuid.UUID]:
        return list(
            db.scalars(
                select(GroupMember.user_id).where(
                    GroupMember.group_id == trip.group_id,
                    GroupMember.status == MemberStatus.ACTIVE,
                )
            ).all()
        )

    user_ids = await run_in_threadpool(_load_member_ids)
    try:
        redis = get_redis()
    except RuntimeError:
        redis = None
    members_map = await live_state_service.get_trip_live_snapshot(redis, trip.id, user_ids, db=db)
    return {"trip_id": str(trip.id), "members": list(members_map.values())}


@router.get("/trips/{trip_id}/locations", response_model=List[LocationHistoryItem])
def get_location_history_endpoint(
    trip: Trip = Depends(require_trip_member),
    db: Session = Depends(get_db),
    from_: Optional[datetime] = Query(None, alias="from", description="Only points at/after this recorded_at."),
    to: Optional[datetime] = Query(None, description="Only points at/before this recorded_at."),
    user_id: Optional[uuid.UUID] = Query(None, description="Restrict to one group member's points."),
    limit: int = Query(DEFAULT_LOCATION_HISTORY_LIMIT, ge=1, le=MAX_LOCATION_HISTORY_LIMIT),
    cursor: Optional[datetime] = Query(
        None, description="Return only points after this recorded_at (use the last point's recorded_at to page forward)."
    ),
):
    """Chronological (recorded_at ASC) GPS history for the trip. Requires
    an active member of the trip's group — works for any trip status, since
    this also serves a completed trip's history."""
    query = LocationHistoryQuery(from_time=from_, to_time=to, user_id=user_id, limit=limit, cursor=cursor)
    return location_service.get_location_history(db, trip.id, query)
