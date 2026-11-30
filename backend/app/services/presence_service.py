"""
Presence: is this user currently reachable on this trip's WebSocket?
Deliberately separate from live_state_service (location freshness) — a
user can be ONLINE with a 45-second-old GPS point, or briefly offline with
a perfectly fresh one. Don't conflate the two.

Presence is a pure TTL key: while `presence_key(trip_id, user_id)` exists,
the user is ONLINE; once it expires (no heartbeat/location for
PRESENCE_TTL_SECONDS), they're STALE/OFFLINE. Nothing here is persisted
to Postgres — presence resets to unknown on every restart, by design.
"""

from datetime import datetime, timezone
import logging
import uuid
from typing import Dict, List, Optional

from redis.asyncio import Redis

from app.core.config import settings
from app.core.redis_keys import last_seen_key, presence_key

logger = logging.getLogger("rally.presence")

_LAST_SEEN_TTL_SECONDS = 7 * 24 * 60 * 60
_LOCAL_LAST_SEEN: Dict[tuple[str, str], str] = {}


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


async def mark_online(
    redis: Optional[Redis], trip_id: uuid.UUID, user_id: uuid.UUID, ttl_seconds: Optional[int] = None
) -> str:
    """Sets/refreshes the presence TTL and last_seen timestamp. Safe to call on
    every heartbeat and every location_update — cheap single pipeline/SETEX."""
    now_iso = _now_iso()
    _LOCAL_LAST_SEEN[(str(trip_id), str(user_id))] = now_iso
    if redis is not None and hasattr(redis, "set"):
        try:
            ttl = ttl_seconds if ttl_seconds is not None else settings.PRESENCE_TTL_SECONDS
            await redis.set(presence_key(trip_id, user_id), "online", ex=ttl)
            await redis.set(last_seen_key(trip_id, user_id), now_iso, ex=_LAST_SEEN_TTL_SECONDS)
        except Exception as exc:
            logger.debug("Failed to set presence in Redis: %s", exc)
    return now_iso


async def is_online(redis: Optional[Redis], trip_id: uuid.UUID, user_id: uuid.UUID) -> bool:
    if redis is not None and hasattr(redis, "exists"):
        try:
            if await redis.exists(presence_key(trip_id, user_id)) > 0:
                return True
        except Exception:
            pass
    from app.websocket.manager import manager
    return manager.has_fresh_connection(str(trip_id), str(user_id), settings.PRESENCE_TTL_SECONDS)


async def get_online_status(redis: Optional[Redis], trip_id: uuid.UUID, user_ids: List[uuid.UUID]) -> Dict[str, bool]:
    """Bulk presence check for building a trip_state snapshot — one
    pipelined round trip instead of one EXISTS per member."""
    if not user_ids:
        return {}
    res: Dict[str, bool] = {}
    if redis is not None and hasattr(redis, "pipeline"):
        try:
            async with redis.pipeline(transaction=False) as pipe:
                for uid in user_ids:
                    pipe.exists(presence_key(trip_id, uid))
                results = await pipe.execute()
            res = {str(uid): bool(exists) for uid, exists in zip(user_ids, results)}
        except Exception:
            res = {}
    from app.websocket.manager import manager
    for uid in user_ids:
        uid_str = str(uid)
        if not res.get(uid_str):
            res[uid_str] = manager.has_fresh_connection(str(trip_id), uid_str, settings.PRESENCE_TTL_SECONDS)
    return res


async def get_last_seen_map(
    redis: Optional[Redis], trip_id: uuid.UUID, user_ids: List[uuid.UUID]
) -> Dict[str, Optional[str]]:
    """Bulk lookup of independent connection last-seen timestamps."""
    if not user_ids:
        return {}
    res: Dict[str, Optional[str]] = {}
    if redis is not None and hasattr(redis, "mget"):
        try:
            keys = [last_seen_key(trip_id, uid) for uid in user_ids]
            values = await redis.mget(keys)
            for uid, raw in zip(user_ids, values):
                if raw is not None:
                    res[str(uid)] = raw.decode("utf-8") if isinstance(raw, bytes) else str(raw)
        except Exception:
            pass
    trip_str = str(trip_id)
    for uid in user_ids:
        uid_str = str(uid)
        if uid_str not in res:
            res[uid_str] = _LOCAL_LAST_SEEN.get((trip_str, uid_str))
    return res


async def clear_presence(redis: Optional[Redis], trip_id: uuid.UUID, user_id: uuid.UUID) -> str:
    """Called on a clean disconnect or idle timeout (last connection for this
    user gone) — marks them offline immediately rather than waiting out the TTL
    and records their exact last_seen timestamp."""
    now_iso = _now_iso()
    _LOCAL_LAST_SEEN[(str(trip_id), str(user_id))] = now_iso
    if redis is not None and hasattr(redis, "delete"):
        await redis.delete(presence_key(trip_id, user_id))
        if hasattr(redis, "set"):
            try:
                await redis.set(last_seen_key(trip_id, user_id), now_iso, ex=_LAST_SEEN_TTL_SECONDS)
            except Exception:
                pass
    return now_iso
