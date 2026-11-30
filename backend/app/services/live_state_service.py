"""
Live (Redis-backed) trip state: current location per user + the set of
users who have one. This is deliberately NOT the historical record —
that's location_history in Postgres (see app/services/location_service.py).
Nothing here is ever treated as durable; every write here has (or is
covered by) a TTL, and losing it entirely just means live tracking
resets, not data loss.
"""

from datetime import datetime, timezone
import json
import logging
import uuid
from typing import Any, Dict, List, Optional

from redis.exceptions import ConnectionError as RedisConnectionError, TimeoutError as RedisTimeoutError
from redis.asyncio import Redis
from sqlalchemy import desc, select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.redis_keys import live_location_key, presence_key, trip_users_key

logger = logging.getLogger("rally.services.live_state")

# Process-local live location cache used when Redis is not configured or temporarily unreachable.
# Enforces timestamp ordering so stale out-of-order points never overwrite newer ones.
_LOCAL_LIVE_LOCATIONS: Dict[str, Dict[str, Dict[str, Any]]] = {}


def _parse_iso_dt(value: Optional[str]) -> Optional[datetime]:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)
    except Exception:
        return None


def _is_older_timestamp(existing_ts: Optional[str], incoming_ts: Optional[str]) -> bool:
    if not existing_ts or not incoming_ts:
        return False
    existing_dt = _parse_iso_dt(existing_ts)
    incoming_dt = _parse_iso_dt(incoming_ts)
    if existing_dt is not None and incoming_dt is not None:
        return incoming_dt < existing_dt
    return existing_ts > incoming_ts


def _extract_numeric_coords(row: Any) -> tuple[Optional[float], Optional[float]]:
    """Extracts numeric (latitude, longitude) floats from a LocationHistory row.
    Falls back to parsing PostGIS WKB/WKT Geography(POINT, 4326) if scalar columns
    are missing, ensuring raw WKB hex strings never leak to Redis/WebSockets."""
    lat = row.latitude
    lon = row.longitude
    if lat is not None and lon is not None:
        return float(lat), float(lon)
    geom = getattr(row, "location", None)
    if geom is not None:
        try:
            from geoalchemy2.shape import to_shape
            pt = to_shape(geom)
            # PostGIS POINT is (x=longitude, y=latitude)
            return float(pt.y), float(pt.x)
        except Exception:
            pass
    return (float(lat) if lat is not None else None), (float(lon) if lon is not None else None)


def _fetch_locations_from_db(
    trip_id: uuid.UUID,
    user_ids: Optional[List[uuid.UUID]] = None,
    db: Optional[Session] = None,
) -> Dict[str, Dict[str, Any]]:
    """Fallback: query active member locations directly from Supabase PostgreSQL tables
    with explicit numeric ST_Y (latitude) / ST_X (longitude) coordinate extraction."""
    def _run_query(session: Session) -> Dict[str, Dict[str, Any]]:
        from geoalchemy2 import Geometry
        from geoalchemy2.functions import ST_X, ST_Y
        from sqlalchemy import cast
        from app.models.location_history import LocationHistory

        # Prefer explicit PostGIS ST_Y (lat) / ST_X (lon) extraction alongside scalar columns
        stmt = (
            select(
                LocationHistory,
                ST_Y(cast(LocationHistory.location, Geometry)).label("geom_lat"),
                ST_X(cast(LocationHistory.location, Geometry)).label("geom_lon"),
            )
            .where(LocationHistory.trip_id == trip_id)
            .order_by(LocationHistory.user_id, desc(LocationHistory.recorded_at))
        )
        if user_ids:
            stmt = stmt.where(LocationHistory.user_id.in_(user_ids))

        results: Dict[str, Dict[str, Any]] = {}
        try:
            rows = session.execute(stmt).all()
            for row, geom_lat, geom_lon in rows:
                uid_str = str(row.user_id)
                if uid_str not in results:
                    lat_val = float(geom_lat) if geom_lat is not None else _extract_numeric_coords(row)[0]
                    lon_val = float(geom_lon) if geom_lon is not None else _extract_numeric_coords(row)[1]
                    if lat_val is None or lon_val is None:
                        continue
                    spd = float(row.speed) if row.speed is not None else None
                    results[uid_str] = {
                        "user_id": uid_str,
                        "trip_id": str(row.trip_id),
                        "latitude": lat_val,
                        "longitude": lon_val,
                        "accuracy": float(row.accuracy) if row.accuracy is not None else None,
                        "speed": spd,
                        "speed_m_s": spd,
                        "heading": float(row.heading) if row.heading is not None else None,
                        "recorded_at": row.recorded_at.isoformat() if hasattr(row.recorded_at, "isoformat") else str(row.recorded_at),
                        "updated_at": row.created_at.isoformat() if hasattr(row.created_at, "isoformat") else str(row.created_at),
                    }
        except Exception:
            # Fallback for non-PostGIS / mocked test sessions
            fallback_stmt = (
                select(LocationHistory)
                .where(LocationHistory.trip_id == trip_id)
                .order_by(LocationHistory.user_id, desc(LocationHistory.recorded_at))
            )
            if user_ids:
                fallback_stmt = fallback_stmt.where(LocationHistory.user_id.in_(user_ids))
            for row in session.scalars(fallback_stmt).all():
                uid_str = str(row.user_id)
                if uid_str not in results:
                    lat_val, lon_val = _extract_numeric_coords(row)
                    if lat_val is None or lon_val is None:
                        continue
                    spd = float(row.speed) if row.speed is not None else None
                    results[uid_str] = {
                        "user_id": uid_str,
                        "trip_id": str(row.trip_id),
                        "latitude": lat_val,
                        "longitude": lon_val,
                        "accuracy": float(row.accuracy) if row.accuracy is not None else None,
                        "speed": spd,
                        "speed_m_s": spd,
                        "heading": float(row.heading) if row.heading is not None else None,
                        "recorded_at": row.recorded_at.isoformat() if hasattr(row.recorded_at, "isoformat") else str(row.recorded_at),
                        "updated_at": row.created_at.isoformat() if hasattr(row.created_at, "isoformat") else str(row.created_at),
                    }
        return results

    if db is not None:
        try:
            return _run_query(db)
        except Exception as exc:
            logger.warning("DB fallback failed to fetch locations for trip %s: %s", trip_id, exc)
            return {}

    try:
        from app.core.database import SessionLocal
        if SessionLocal is None:
            return {}
        with SessionLocal() as session:
            return _run_query(session)
    except Exception as exc:
        logger.warning("DB fallback session failed to fetch locations for trip %s: %s", trip_id, exc)
        return {}


def _fetch_active_user_ids_from_db(
    trip_id: uuid.UUID,
    db: Optional[Session] = None,
) -> set:
    """Fallback: active user IDs for a trip inferred from location_history."""
    def _run_query(session: Session) -> set:
        from app.models.location_history import LocationHistory

        stmt = select(LocationHistory.user_id).where(LocationHistory.trip_id == trip_id).distinct()
        rows = session.scalars(stmt).all()
        return {str(uid) for uid in rows}

    if db is not None:
        try:
            return _run_query(db)
        except Exception as exc:
            logger.warning("DB fallback failed to fetch active user IDs for trip %s: %s", trip_id, exc)
            return set()

    try:
        from app.core.database import SessionLocal
        if SessionLocal is None:
            return set()
        with SessionLocal() as session:
            return _run_query(session)
    except Exception as exc:
        logger.warning("DB fallback session failed to fetch active user IDs for trip %s: %s", trip_id, exc)
        return set()


def _serialize_location(
    user_id: uuid.UUID,
    trip_id: uuid.UUID,
    latitude: float,
    longitude: float,
    accuracy: Optional[float],
    speed: Optional[float],
    heading: Optional[float],
    recorded_at: str,
    updated_at: str,
) -> str:
    spd = float(speed) if speed is not None else None
    acc = float(accuracy) if accuracy is not None else None
    hdg = float(heading) if heading is not None else None
    return json.dumps(
        {
            "user_id": str(user_id),
            "trip_id": str(trip_id),
            "latitude": float(latitude),
            "longitude": float(longitude),
            "accuracy": acc,
            "accuracy_m": acc,
            "speed": spd,
            "speed_m_s": spd,
            "heading": hdg,
            "heading_deg": hdg,
            "recorded_at": recorded_at,
            "updated_at": updated_at,
        }
    )


def _normalize_location_dict(data: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Ensures cached Redis JSON always surfaces numeric floats for coordinates."""
    try:
        lat = float(data["latitude"])
        lon = float(data["longitude"])
    except (KeyError, TypeError, ValueError):
        return None
    data["latitude"] = lat
    data["longitude"] = lon
    if data.get("speed") is not None:
        data["speed"] = float(data["speed"])
        data.setdefault("speed_m_s", data["speed"])
    elif data.get("speed_m_s") is not None:
        data["speed_m_s"] = float(data["speed_m_s"])
        data["speed"] = data["speed_m_s"]
    if data.get("accuracy") is not None:
        data["accuracy"] = float(data["accuracy"])
    if data.get("heading") is not None:
        data["heading"] = float(data["heading"])
    return data


def _parse_iso_dt(value: Optional[str]) -> Optional[Any]:
    if not value:
        return None
    try:
        from datetime import datetime, timezone
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        return None


async def add_active_user(redis: Optional[Redis], trip_id: uuid.UUID, user_id: uuid.UUID) -> None:
    """Adds user to the trip's active Redis set (`trip:{trip_id}:users`)."""
    if redis is None or not hasattr(redis, "sadd"):
        return
    try:
        await redis.sadd(trip_users_key(trip_id), str(user_id))
    except Exception as exc:
        logger.debug("Failed to add user %s to trip %s active set: %s", user_id, trip_id, exc)


async def set_live_location(
    redis: Optional[Redis],
    trip_id: uuid.UUID,
    user_id: uuid.UUID,
    *,
    latitude: float,
    longitude: float,
    accuracy: Optional[float],
    speed: Optional[float],
    heading: Optional[float],
    recorded_at: str,
    updated_at: str,
    ttl_seconds: Optional[int] = None,
) -> bool:
    """Overwrites the user's current location and (re)sets its TTL — every
    update refreshes the clock, so an actively-tracking user never goes
    stale mid-trip. Also adds the user to the trip's live-users set.
    Returns False if the incoming timestamp is strictly older than the
    currently stored live location (stale out-of-order rejection)."""
    trip_str = str(trip_id)
    user_str = str(user_id)
    payload_dict = {
        "user_id": user_str,
        "trip_id": trip_str,
        "latitude": float(latitude),
        "longitude": float(longitude),
        "accuracy": float(accuracy) if accuracy is not None else None,
        "speed": float(speed) if speed is not None else None,
        "speed_m_s": float(speed) if speed is not None else None,
        "heading": float(heading) if heading is not None else None,
        "recorded_at": recorded_at,
        "updated_at": updated_at,
    }

    local_trip = _LOCAL_LIVE_LOCATIONS.setdefault(trip_str, {})
    local_existing = local_trip.get(user_str)
    if local_existing and _is_older_timestamp(local_existing.get("recorded_at"), recorded_at):
        return False

    if redis is None:
        local_trip[user_str] = payload_dict
        return True

    ttl = ttl_seconds if ttl_seconds is not None else settings.LIVE_LOCATION_TTL_SECONDS
    payload = _serialize_location(
        user_id, trip_id, latitude, longitude, accuracy, speed, heading, recorded_at, updated_at
    )
    try:
        existing_raw = await redis.get(live_location_key(trip_id, user_id))
        if existing_raw is not None:
            try:
                existing = json.loads(existing_raw)
                if _is_older_timestamp(existing.get("recorded_at"), recorded_at):
                    return False
            except Exception:
                pass
        async with redis.pipeline(transaction=True) as pipe:
            pipe.set(live_location_key(trip_id, user_id), payload, ex=ttl)
            pipe.sadd(trip_users_key(trip_id), user_str)
            await pipe.execute()
        local_trip[user_str] = payload_dict
        return True
    except (RedisTimeoutError, RedisConnectionError, Exception) as exc:
        logger.warning("Redis set_live_location failed for trip %s, user %s: %s", trip_id, user_id, exc)
        local_trip[user_str] = payload_dict
        return True


async def get_live_location(
    redis: Optional[Redis],
    trip_id: uuid.UUID,
    user_id: uuid.UUID,
    db: Optional[Session] = None,
) -> Optional[Dict[str, Any]]:
    redis_failed = redis is None
    if redis is not None:
        try:
            raw = await redis.get(live_location_key(trip_id, user_id))
            if raw is not None:
                parsed = _normalize_location_dict(json.loads(raw))
                if parsed is not None:
                    return parsed
        except (RedisTimeoutError, RedisConnectionError, Exception) as exc:
            logger.warning("Redis get_live_location failed for trip %s, user %s: %s", trip_id, user_id, exc)
            redis_failed = True

    if redis_failed:
        local_hit = _LOCAL_LIVE_LOCATIONS.get(str(trip_id), {}).get(str(user_id))
        if local_hit is not None:
            return dict(local_hit)

    locations = _fetch_locations_from_db(trip_id, [user_id], db=db)
    return locations.get(str(user_id))


async def get_live_locations(
    redis: Optional[Redis],
    trip_id: uuid.UUID,
    user_ids: List[uuid.UUID],
    db: Optional[Session] = None,
) -> Dict[str, Dict[str, Any]]:
    """Bulk read for building a trip_state snapshot — one round trip
    (MGET) instead of one GET per member. Falls back to process-local state
    or PostgreSQL location_history if Redis fails or is unavailable."""
    if not user_ids:
        return {}

    result: Dict[str, Dict[str, Any]] = {}
    redis_failed = False
    if redis is not None:
        try:
            keys = [live_location_key(trip_id, uid) for uid in user_ids]
            values = await redis.mget(keys)
            for user_id, raw in zip(user_ids, values):
                if raw is not None:
                    parsed = _normalize_location_dict(json.loads(raw))
                    if parsed is not None:
                        result[str(user_id)] = parsed
        except (RedisTimeoutError, RedisConnectionError, Exception) as exc:
            logger.warning("Redis get_live_locations (mget) failed for trip %s: %s", trip_id, exc)
            redis_failed = True
    else:
        redis_failed = True

    if redis_failed:
        local_trip = _LOCAL_LIVE_LOCATIONS.get(str(trip_id), {})
        for uid in user_ids:
            uid_str = str(uid)
            if uid_str not in result and uid_str in local_trip:
                result[uid_str] = dict(local_trip[uid_str])

    if redis_failed or len(result) < len(user_ids):
        missing_ids = [uid for uid in user_ids if str(uid) not in result] if not redis_failed else [uid for uid in user_ids if str(uid) not in result]
        if missing_ids:
            db_locations = _fetch_locations_from_db(trip_id, missing_ids, db=db)
            for k, v in db_locations.items():
                if k not in result:
                    result[k] = v

    return result


async def get_active_user_ids(
    redis: Optional[Redis],
    trip_id: uuid.UUID,
    db: Optional[Session] = None,
) -> set:
    if redis is not None:
        try:
            return await redis.smembers(trip_users_key(trip_id))
        except (RedisTimeoutError, RedisConnectionError, Exception) as exc:
            logger.warning("Redis get_active_user_ids (smembers) failed for trip %s: %s", trip_id, exc)

    local_ids = set(_LOCAL_LIVE_LOCATIONS.get(str(trip_id), {}).keys())
    return local_ids | _fetch_active_user_ids_from_db(trip_id, db=db)


async def get_trip_live_snapshot(
    redis: Optional[Redis],
    trip_id: uuid.UUID,
    user_ids: List[uuid.UUID],
    db: Optional[Session] = None,
) -> Dict[str, Dict[str, Any]]:
    """Hydrates initial dashboard/map state directly from Redis hot state:
    1. Merges requested group member IDs with `trip:{trip_id}:users`.
    2. Reads `live_location:{trip_id}:{uid}` (with DB fallback).
    3. Checks `presence:{trip_id}:{uid}` (via presence_service.get_online_status).
    Returns {user_id_str: {user_id, latitude, longitude, speed, heading, updated_at, is_online, status}}."""
    from app.services import presence_service

    active_ids_raw = await get_active_user_ids(redis, trip_id, db=db)
    merged_ids: List[uuid.UUID] = list(user_ids)
    seen = {str(u) for u in merged_ids}
    for raw_uid in active_ids_raw:
        uid_str = str(raw_uid)
        if uid_str not in seen:
            try:
                merged_ids.append(uuid.UUID(uid_str))
                seen.add(uid_str)
            except ValueError:
                continue

    if not merged_ids:
        return {}

    locations = await get_live_locations(redis, trip_id, merged_ids, db=db)
    online_map = await presence_service.get_online_status(redis, trip_id, merged_ids)

    snapshot: Dict[str, Dict[str, Any]] = {}
    for uid in merged_ids:
        uid_str = str(uid)
        loc = locations.get(uid_str)
        is_online = bool(online_map.get(uid_str, False))
        snapshot[uid_str] = {
            "user_id": uid_str,
            "latitude": float(loc["latitude"]) if loc and loc.get("latitude") is not None else None,
            "longitude": float(loc["longitude"]) if loc and loc.get("longitude") is not None else None,
            "accuracy": float(loc["accuracy"]) if loc and loc.get("accuracy") is not None else None,
            "speed": float(loc["speed"]) if loc and loc.get("speed") is not None else None,
            "heading": float(loc["heading"]) if loc and loc.get("heading") is not None else None,
            "recorded_at": loc.get("recorded_at") if loc else None,
            "updated_at": loc.get("updated_at") or loc.get("recorded_at") if loc else None,
            "is_online": is_online,
            "status": "ONLINE" if is_online else "OFFLINE",
        }
    return snapshot


async def clear_trip_state(redis: Optional[Redis], trip_id: uuid.UUID, user_ids: List[uuid.UUID]) -> None:
    """Called when a trip ends (COMPLETED/CANCELLED). Removes every piece
    of live state for the trip — locations, presence, the active-users
    set."""
    _LOCAL_LIVE_LOCATIONS.pop(str(trip_id), None)
    if redis is None:
        return
    keys = [trip_users_key(trip_id)]
    for uid in user_ids:
        keys.append(live_location_key(trip_id, uid))
        keys.append(presence_key(trip_id, uid))
    if keys:
        try:
            await redis.delete(*keys)
        except (RedisTimeoutError, RedisConnectionError, Exception) as exc:
            logger.warning("Redis clear_trip_state failed for trip %s: %s", trip_id, exc)
