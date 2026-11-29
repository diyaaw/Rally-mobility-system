"""
Regression tests for the P0 WebSocket database session lifecycle fix.

Verifies:
1. Initial DB session is released immediately after authorization + snapshot.
2. Idle connected WebSockets hold 0 DB connections (QueuePool checkedout() == 0).
3. location_update opens and closes a short-lived DB session per persistence call.
4. Redis-only messages (heartbeat, invalid frames) open 0 DB sessions.
5. DB exceptions roll back and close the session without leaking.
6. Unauthorized WebSocket connections close their initial session.
7. Disconnecting a WebSocket releases all resources.
8. 40 simultaneous WebSocket connections succeed against a real SQLAlchemy
   QueuePool(pool_size=5, max_overflow=10) (max 15 connections) with 0 timeouts.
"""

import asyncio
import os
import socket
import tempfile
import threading
import time
import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import fakeredis
import pytest
import uvicorn
import websockets
from fastapi.testclient import TestClient
from geoalchemy2 import Geography
from sqlalchemy import create_engine, event
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import sessionmaker

from app.core.config import settings
from app.core.database import Base
from app.main import app
from app.models.enums import GroupStatus, JourneyMode, MemberRole, MemberStatus, SessionStatus, TripStatus
from app.models.group import Group
from app.models.group_member import GroupMember
from app.models.profile import Profile
from app.models.trip import Trip
from app.websocket.handlers import RateLimiter, TripActiveFlag, handle_client_message
from tests.conftest import DEFAULT_TEST_USER_ID, make_token


class _TrackingSession:
    """Tracks open/close/rollback counts on a fake DB session."""

    def __init__(self, trip=None, member=None, member_rows=None, raise_on_get=False):
        self._trip = trip
        self._member = member
        self._member_rows = member_rows or []
        self._raise_on_get = raise_on_get
        self.closed = False
        self.rolled_back = False

    def get(self, model, pk):
        if self._raise_on_get:
            raise RuntimeError("Simulated DB error")
        return self._trip

    def scalars(self, stmt):
        return SimpleNamespace(first=lambda: self._member)

    def execute(self, stmt):
        return SimpleNamespace(all=lambda: self._member_rows)

    def rollback(self):
        self.rolled_back = True

    def close(self):
        self.closed = True


def _make_trip(trip_id, group_id):
    return SimpleNamespace(id=trip_id, group_id=group_id, status=TripStatus.ACTIVE)


def _make_member(user_id):
    return SimpleNamespace(user_id=user_id, role=MemberRole.MEMBER, status=MemberStatus.ACTIVE)


def test_initial_session_released_after_connect_and_idle_ws_holds_zero_sessions():
    """1 & 2. Initial DB session closes right after snapshot, while WS stays open."""
    trip_id = uuid.uuid4()
    group_id = uuid.uuid4()
    user_id = uuid.UUID(DEFAULT_TEST_USER_ID)
    init_session = _TrackingSession(trip=_make_trip(trip_id, group_id), member=_make_member(user_id))
    sessions_created = []

    def session_factory():
        sessions_created.append(init_session)
        return init_session

    fake_redis = fakeredis.FakeAsyncRedis(decode_responses=True)
    token = make_token(sub=DEFAULT_TEST_USER_ID)
    client = TestClient(app)

    with (
        patch("app.api.websocket.get_redis", return_value=fake_redis),
        patch("app.api.websocket.SessionLocal", side_effect=session_factory),
    ):
        with client.websocket_connect(f"{settings.API_V1_STR}/ws/trips/{trip_id}?token={token}") as ws:
            # Receive initial frame(s) until trip_state is received (presence_update may arrive first)
            snap = None
            for _ in range(5):
                frame = ws.receive_json()
                if frame.get("type") == "trip_state":
                    snap = frame
                    break
            assert snap is not None
            assert snap["type"] == "trip_state"
            # While the WebSocket is STILL OPEN and idle, the initial DB session MUST already be closed!
            assert init_session.closed is True
            assert len(sessions_created) == 1

            # 4. Redis-only heartbeat must NOT open any new DB session
            ws.send_json({"type": "heartbeat"})
            for _ in range(5):
                msg = ws.receive_json()
                if msg["type"] == "heartbeat_ack":
                    break
            assert len(sessions_created) == 1


def test_unauthorized_connection_closes_initial_session():
    """6. Unauthorized WebSocket connections close their DB session."""
    trip_id = uuid.uuid4()
    group_id = uuid.uuid4()
    # Trip exists, but user is NOT a member (member=None)
    init_session = _TrackingSession(trip=_make_trip(trip_id, group_id), member=None)
    fake_redis = fakeredis.FakeAsyncRedis(decode_responses=True)
    token = make_token(sub=DEFAULT_TEST_USER_ID)
    client = TestClient(app)

    with (
        patch("app.api.websocket.get_redis", return_value=fake_redis),
        patch("app.api.websocket.SessionLocal", return_value=init_session),
    ):
        with client.websocket_connect(f"{settings.API_V1_STR}/ws/trips/{trip_id}?token={token}") as ws:
            err = ws.receive_json()
            assert err["type"] == "error"
            assert err["data"]["code"] == "NOT_A_MEMBER"

    assert init_session.closed is True


@pytest.mark.asyncio
async def test_location_update_uses_short_lived_session_and_closes_on_success_and_error():
    """3 & 5. location_update opens+closes a short-lived session on success and rolls back+closes on DB error."""
    trip_id = uuid.uuid4()
    group_id = uuid.uuid4()
    user_id = uuid.UUID(DEFAULT_TEST_USER_ID)
    ctx = SimpleNamespace(trip_id=trip_id, group_id=group_id, user_id=user_id)
    fake_redis = fakeredis.FakeAsyncRedis(decode_responses=True)
    raw_loc = '{"type":"location_update","data":{"latitude":32.24,"longitude":77.18}}'

    # Success case
    ok_session = _TrackingSession(trip=_make_trip(trip_id, group_id))
    with (
        patch("app.websocket.handlers.trip_service.get_trip_by_id", return_value=_make_trip(trip_id, group_id)),
        patch(
            "app.websocket.handlers.location_service.record_location",
            return_value=SimpleNamespace(
                latitude=32.24, longitude=77.18, accuracy=5.0, speed=1.0, heading=0.0,
                recorded_at=MagicMock(isoformat=lambda: "2026-11-29T00:00:00+00:00"),
            ),
        ),
    ):
        res = await handle_client_message(
            raw=raw_loc,
            db=None,
            redis=fake_redis,
            ctx=ctx,
            rate_limiter=RateLimiter(10.0),
            trip_active=TripActiveFlag(True),
            db_factory=lambda: ok_session,
        )
    assert res["type"] == "location_ack"
    assert res["data"]["accepted"] is True
    assert ok_session.closed is True
    assert ok_session.rolled_back is False

    # DB exception case: must roll back and close without leaking
    err_session = _TrackingSession(raise_on_get=True)
    with patch("app.websocket.handlers.trip_service.get_trip_by_id", side_effect=RuntimeError("DB down")):
        res_err = await handle_client_message(
            raw=raw_loc,
            db=None,
            redis=fake_redis,
            ctx=ctx,
            rate_limiter=RateLimiter(10.0),
            trip_active=TripActiveFlag(True),
            db_factory=lambda: err_session,
        )
    assert res_err["type"] == "location_ack"
    assert res_err["data"]["accepted"] is False
    assert err_session.rolled_back is True
    assert err_session.closed is True


@pytest.mark.asyncio
async def test_40_simultaneous_websockets_with_real_queue_pool_of_15():
    """8. 40 simultaneous WebSocket clients connect, stay idle, exchange heartbeats &
    GPS updates, and disconnect against a REAL SQLAlchemy QueuePool(pool_size=5, max_overflow=10)
    (max 15 DB connections) with 0 QueuePool timeouts and 0 leaked connections."""

    @compiles(Geography, "sqlite")
    def _c_geog(t, c, **kw):
        return "TEXT"

    @compiles(JSONB, "sqlite")
    def _c_jsonb(t, c, **kw):
        return "JSON"

    @compiles(ARRAY, "sqlite")
    def _c_array(t, c, **kw):
        return "JSON"

    from sqlalchemy.sql import sqltypes as _sqltypes
    orig_bind = _sqltypes.Uuid.bind_processor

    def _safe_uuid_bind(self, dialect):
        proc = orig_bind(self, dialect)
        if proc is None:
            return None
        return lambda v: proc(uuid.UUID(v) if isinstance(v, str) else v)

    tmp_db = os.path.join(tempfile.gettempdir(), f"rally_ws_pool_test_{os.getpid()}_{uuid.uuid4().hex[:6]}.db")
    engine = create_engine(
        f"sqlite:///{tmp_db}",
        connect_args={"check_same_thread": False, "timeout": 30},
        pool_size=5,
        max_overflow=10,
        pool_timeout=5,
    )

    @event.listens_for(engine, "connect")
    def _setup_sqlite(dbapi_conn, _):
        dbapi_conn.execute("PRAGMA journal_mode=WAL")
        dbapi_conn.execute("ATTACH DATABASE ':memory:' AS auth")
        dbapi_conn.execute("PRAGMA foreign_keys=OFF")
        dbapi_conn.create_function("CreateSpatialIndex", 2, lambda *a: 1)
        dbapi_conn.create_function("RecoverGeometryColumn", 5, lambda *a: 1)
        dbapi_conn.create_function("DiscardGeometryColumn", 2, lambda *a: 1)
        dbapi_conn.create_function("AsBinary", 1, lambda v: v)
        dbapi_conn.create_function("AsEWKB", 1, lambda v: v)
        dbapi_conn.create_function("ST_GeomFromText", 1, lambda v: v)
        dbapi_conn.create_function("ST_GeomFromText", 2, lambda v, s: v)
        dbapi_conn.create_function("ST_GeogFromText", 1, lambda v: v)
        dbapi_conn.create_function("ST_GeogFromText", 2, lambda v, s: v)

    Base.metadata.create_all(engine)
    PoolSessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False, future=True)

    # Seed 8 groups × 5 users = 40 users + 8 active trips
    users = []
    with PoolSessionLocal() as db:
        for g_idx in range(8):
            leader_id = uuid.uuid4()
            db.add(Profile(id=leader_id, full_name=f"Leader-{g_idx}"))
            grp = Group(
                name=f"PoolGroup-{g_idx}",
                join_code=f"RALLY-P{g_idx:04d}",
                leader_id=leader_id,
                destination_name="Manali",
                status=GroupStatus.ACTIVE,
                journey_mode=JourneyMode.DIRECT_DESTINATION,
                session_status=SessionStatus.ACTIVE,
            )
            db.add(grp)
            db.flush()
            db.add(GroupMember(group_id=grp.id, user_id=leader_id, role=MemberRole.LEADER, status=MemberStatus.ACTIVE))
            trip = Trip(group_id=grp.id, started_by=leader_id, destination_name="Manali", status=TripStatus.ACTIVE)
            db.add(trip)
            db.flush()
            users.append((leader_id, trip.id))
            for m_idx in range(4):
                mid = uuid.uuid4()
                db.add(Profile(id=mid, full_name=f"Mem-{g_idx}-{m_idx}"))
                db.add(GroupMember(group_id=grp.id, user_id=mid, role=MemberRole.MEMBER, status=MemberStatus.ACTIVE))
                users.append((mid, trip.id))
        db.commit()

    # After seeding, pool must have 0 checkedout connections
    assert engine.pool.checkedout() == 0

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]

    server_redis_holder = {"client": None}

    def _init_server_redis():
        server_redis_holder["client"] = fakeredis.FakeAsyncRedis(decode_responses=True)
        return server_redis_holder["client"]

    def _get_server_redis():
        if server_redis_holder["client"] is None:
            server_redis_holder["client"] = fakeredis.FakeAsyncRedis(decode_responses=True)
        return server_redis_holder["client"]

    import app.api.websocket as ws_mod
    import app.core.database as db_mod
    import app.core.redis as redis_mod
    import app.main as main_mod
    from app.websocket.manager import manager as ws_manager

    ws_manager._connections.clear()
    ws_manager._subscriber_tasks.clear()

    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
    server = uvicorn.Server(config)
    t = threading.Thread(target=server.run, daemon=True)

    with (
        patch.object(_sqltypes.Uuid, "bind_processor", _safe_uuid_bind),
        patch.object(db_mod, "SessionLocal", PoolSessionLocal),
        patch.object(ws_mod, "SessionLocal", PoolSessionLocal),
        patch.object(ws_mod, "get_redis", _get_server_redis),
        patch.object(redis_mod, "get_redis", _get_server_redis),
        patch.object(main_mod, "init_redis", _init_server_redis),
    ):
        t.start()
        for _ in range(50):
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.5):
                    break
            except OSError:
                time.sleep(0.05)

        try:
            connected_sockets = []
            ready_event = asyncio.Event()
            release_event = asyncio.Event()

            async def run_40_clients():
                async def client_task(uid: uuid.UUID, tid: uuid.UUID):
                    tok = make_token(sub=str(uid))
                    url = f"ws://localhost:{port}{settings.API_V1_STR}/ws/trips/{tid}?token={tok}"
                    async with websockets.connect(url, proxy=None, open_timeout=25) as ws:
                        # Receive initial trip_state
                        while True:
                            msg = await asyncio.wait_for(ws.recv(), timeout=15)
                            import json
                            if json.loads(msg)["type"] == "trip_state":
                                break
                        connected_sockets.append(ws)
                        if len(connected_sockets) == 40:
                            ready_event.set()
                        await release_event.wait()

                        # Send a Redis-only heartbeat + a DB-persisted location_update
                        import json
                        await ws.send(json.dumps({"type": "heartbeat"}))
                        await ws.send(json.dumps({"type": "location_update", "data": {"latitude": 32.24, "longitude": 77.18}}))
                        got_ack = False
                        deadline = time.perf_counter() + 15.0
                        while time.perf_counter() < deadline and not got_ack:
                            raw = await asyncio.wait_for(ws.recv(), timeout=15)
                            if json.loads(raw).get("type") == "location_ack":
                                got_ack = True
                        assert got_ack is True

                tasks = [asyncio.create_task(client_task(uid, tid)) for uid, tid in users]
                await asyncio.wait_for(ready_event.wait(), timeout=25)
                # Allow server coroutines a tick to exit their init_db finally block
                await asyncio.sleep(0.1)
                # CRITICAL ASSERTION: All 40 WebSockets are simultaneously open and idle,
                # yet QueuePool(5+10=15) has 0 checked-out DB connections!
                assert len(connected_sockets) == 40
                assert engine.pool.checkedout() == 0
                release_event.set()
                await asyncio.gather(*tasks)

            await run_40_clients()
            # After all 40 disconnect, 0 connections remain checked out
            assert engine.pool.checkedout() == 0
        finally:
            server.should_exit = True
            t.join(timeout=3)
            engine.dispose()
            if os.path.exists(tmp_db):
                try:
                    os.remove(tmp_db)
                except OSError:
                    pass
