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

import logging
import uuid
from typing import Dict, List, Optional

from redis.asyncio import Redis

from app.core.config import settings
from app.core.redis_keys import presence_key

logger = logging.getLogger("rally.presence")


async def mark_online(
    redis: Optional[Redis], trip_id: uuid.UUID, user_id: uuid.UUID, ttl_seconds: Optional[int] = None
) -> None:
    """Sets/refreshes the presence TTL. Safe to call on every heartbeat
    and every location_update — cheap single SETEX."""
    if redis is not None and hasattr(redis, "set"):
        try:
            ttl = ttl_seconds if ttl_seconds is not None else settings.PRESENCE_TTL_SECONDS
            await redis.set(presence_key(trip_id, user_id), "online", ex=ttl)
        except Exception as exc:
            logger.debug("Failed to set presence in Redis: %s", exc)


async def is_online(redis: Optional[Redis], trip_id: uuid.UUID, user_id: uuid.UUID) -> bool:
    if redis is not None and hasattr(redis, "exists"):
        try:
            if await redis.exists(presence_key(trip_id, user_id)) > 0:
                return True
        except Exception:
            pass
    from app.websocket.manager import manager
    return manager.connection_count(str(trip_id), str(user_id)) > 0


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
            res[uid_str] = manager.connection_count(str(trip_id), uid_str) > 0
    return res


async def clear_presence(redis: Optional[Redis], trip_id: uuid.UUID, user_id: uuid.UUID) -> None:
    """Called on a clean disconnect (last connection for this user gone) —
    marks them offline immediately rather than waiting out the TTL."""
    if redis is not None and hasattr(redis, "delete"):
        await redis.delete(presence_key(trip_id, user_id))
