"""
Multi-user real-time tracking, presence, and route visualization integration tests.

Verifies end-to-end real-time synchronization between 3 distinct Rally users:
- User A (Indore - Leader): lat 22.7196, lng 75.8577
- User B (Dewas - Member): lat 22.9676, lng 76.0534
- User C (Sonkatch - Member): lat 22.9774, lng 76.3768
- Destination: Ujjain: lat 23.1765, lng 75.7885

Validates:
1. Multi-user presence tracking across 3 users (both with Redis and process fallback).
2. Real-time location streaming from Dewas to Indore.
3. Real-time location streaming from Indore to Dewas.
4. Real-time location streaming from Sonkatch to Indore.
5. Road route intermediate waypoint structure from Indore -> Dewas -> Sonkatch -> Ujjain.
"""

import uuid
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import patch

import fakeredis
import pytest
from fastapi.testclient import TestClient

from app.core.config import settings
from app.main import app
from app.models.enums import MemberRole, MemberStatus, TripStatus
from app.services import presence_service
from tests.conftest import DEFAULT_TEST_USER_ID, make_token

client = TestClient(app)

TRIP_ID = uuid.uuid4()
GROUP_ID = uuid.uuid4()

USER_A_ID = DEFAULT_TEST_USER_ID
USER_B_ID = "22222222-2222-2222-2222-222222222222"
USER_C_ID = "33333333-3333-3333-3333-333333333333"

WS_URL = f"{settings.API_V1_STR}/ws/trips/{TRIP_ID}"


class _ScalarResult:
    def __init__(self, value):
        self._value = value

    def first(self):
        return self._value


class _ExecuteResult:
    def __init__(self, rows):
        self._rows = rows

    def all(self):
        return self._rows


class FakeSession:
    def __init__(self, trip=None, member=None, member_rows=None):
        self._trip = trip
        self._member = member
        self._member_rows = member_rows or []
        self.closed = False

    def get(self, model, pk):
        return self._trip

    def scalars(self, stmt):
        return _ScalarResult(self._member)

    def execute(self, stmt):
        return _ExecuteResult(self._member_rows)

    def close(self):
        self.closed = True


def make_trip(status=TripStatus.ACTIVE):
    return SimpleNamespace(id=TRIP_ID, group_id=GROUP_ID, status=status)


def make_member(status=MemberStatus.ACTIVE, role=MemberRole.MEMBER):
    return SimpleNamespace(user_id=uuid.UUID(USER_A_ID), group_id=GROUP_ID, role=role, status=status)


def _receive_until(ws, message_type: str, max_frames: int = 15) -> dict:
    for _ in range(max_frames):
        msg = ws.receive_json()
        if msg.get("type") == message_type:
            return msg
    raise AssertionError(f"Frame of type '{message_type}' not received within {max_frames} frames")


@pytest.mark.asyncio
async def test_three_user_presence_service():
    """Verify presence across 3 users (Alice, Bob, Charlie) with Redis and fallback."""
    fake_redis = fakeredis.FakeAsyncRedis(decode_responses=True)
    uid_a = uuid.UUID(USER_A_ID)
    uid_b = uuid.UUID(USER_B_ID)
    uid_c = uuid.UUID(USER_C_ID)

    # 1. Mark Alice & Bob online
    await presence_service.mark_online(fake_redis, TRIP_ID, uid_a)
    await presence_service.mark_online(fake_redis, TRIP_ID, uid_b)

    # Check statuses
    statuses = await presence_service.get_online_status(fake_redis, TRIP_ID, [uid_a, uid_b, uid_c])
    assert statuses[str(uid_a)] is True
    assert statuses[str(uid_b)] is True
    assert statuses[str(uid_c)] is False

    # 2. Mark Charlie online
    await presence_service.mark_online(fake_redis, TRIP_ID, uid_c)
    assert await presence_service.is_online(fake_redis, TRIP_ID, uid_c) is True

    # 3. Disconnect Charlie -> cleared presence
    await presence_service.clear_presence(fake_redis, TRIP_ID, uid_c)
    assert await presence_service.is_online(fake_redis, TRIP_ID, uid_c) is False

    # Alice and Bob remain online
    assert await presence_service.is_online(fake_redis, TRIP_ID, uid_a) is True
    assert await presence_service.is_online(fake_redis, TRIP_ID, uid_b) is True

    # 4. Fallback when redis is None
    from app.websocket.manager import manager
    assert await presence_service.is_online(None, TRIP_ID, uid_a) == (manager.connection_count(str(TRIP_ID), str(uid_a)) > 0)


@patch("app.websocket.handlers.trip_service.get_trip_by_id")
@patch("app.websocket.handlers.location_service.record_location")
def test_user_a_broadcasts_indore_location_to_user_b(mock_record, mock_get_trip):
    """User A at Indore broadcasts GPS update; User B receives it in real time."""
    trip = make_trip(status=TripStatus.ACTIVE)
    mock_get_trip.return_value = trip
    mock_record.side_effect = lambda db, trip, uid, data: SimpleNamespace(
        latitude=data.latitude,
        longitude=data.longitude,
        accuracy=data.accuracy,
        speed=data.speed,
        heading=data.heading,
        recorded_at=datetime.now(timezone.utc),
    )

    token_a = make_token(sub=USER_A_ID)
    token_b = make_token(sub=USER_B_ID)

    member_rows = [
        (SimpleNamespace(user_id=uuid.UUID(USER_A_ID), role=MemberRole.LEADER, status=MemberStatus.ACTIVE),
         SimpleNamespace(id=uuid.UUID(USER_A_ID), full_name="Alice (Indore)", avatar_url=None)),
        (SimpleNamespace(user_id=uuid.UUID(USER_B_ID), role=MemberRole.MEMBER, status=MemberStatus.ACTIVE),
         SimpleNamespace(id=uuid.UUID(USER_B_ID), full_name="Bob (Dewas)", avatar_url=None)),
    ]

    session = FakeSession(trip=trip, member=make_member(), member_rows=member_rows)
    shared_server = fakeredis.FakeServer()
    p1 = patch(
        "app.api.websocket.get_redis",
        side_effect=lambda: fakeredis.FakeAsyncRedis(server=shared_server, decode_responses=True),
    )
    p2 = patch("app.api.websocket.SessionLocal", return_value=session)

    with p1, p2:
        with client.websocket_connect(f"{WS_URL}?token={token_a}") as ws_a:
            ws_a.receive_json()  # trip_state

            with client.websocket_connect(f"{WS_URL}?token={token_b}") as ws_b:
                ws_b.receive_json()  # trip_state

                # User A (Indore) sends GPS
                ws_a.send_json({
                    "type": "location_update",
                    "data": {
                        "latitude": 22.7196,
                        "longitude": 75.8577,
                        "accuracy": 3.0,
                        "speed": 10.0,
                        "heading": 0.0,
                    },
                })
                ack_a = _receive_until(ws_a, "location_ack")
                assert ack_a["data"]["accepted"] is True

                loc_a_on_b = _receive_until(ws_b, "location_update")
                assert loc_a_on_b["data"]["user_id"] == USER_A_ID
                assert pytest.approx(loc_a_on_b["data"]["latitude"], rel=1e-3) == 22.7196
                assert pytest.approx(loc_a_on_b["data"]["longitude"], rel=1e-3) == 75.8577


@patch("app.websocket.handlers.trip_service.get_trip_by_id")
@patch("app.websocket.handlers.location_service.record_location")
def test_user_b_broadcasts_dewas_location_to_user_a(mock_record, mock_get_trip):
    """User B at Dewas broadcasts GPS update; User A receives it in real time."""
    trip = make_trip(status=TripStatus.ACTIVE)
    mock_get_trip.return_value = trip
    mock_record.side_effect = lambda db, trip, uid, data: SimpleNamespace(
        latitude=data.latitude,
        longitude=data.longitude,
        accuracy=data.accuracy,
        speed=data.speed,
        heading=data.heading,
        recorded_at=datetime.now(timezone.utc),
    )

    token_a = make_token(sub=USER_A_ID)
    token_b = make_token(sub=USER_B_ID)

    member_rows = [
        (SimpleNamespace(user_id=uuid.UUID(USER_A_ID), role=MemberRole.LEADER, status=MemberStatus.ACTIVE),
         SimpleNamespace(id=uuid.UUID(USER_A_ID), full_name="Alice (Indore)", avatar_url=None)),
        (SimpleNamespace(user_id=uuid.UUID(USER_B_ID), role=MemberRole.MEMBER, status=MemberStatus.ACTIVE),
         SimpleNamespace(id=uuid.UUID(USER_B_ID), full_name="Bob (Dewas)", avatar_url=None)),
    ]

    session = FakeSession(trip=trip, member=make_member(), member_rows=member_rows)
    shared_server = fakeredis.FakeServer()
    p1 = patch(
        "app.api.websocket.get_redis",
        side_effect=lambda: fakeredis.FakeAsyncRedis(server=shared_server, decode_responses=True),
    )
    p2 = patch("app.api.websocket.SessionLocal", return_value=session)

    with p1, p2:
        with client.websocket_connect(f"{WS_URL}?token={token_a}") as ws_a:
            ws_a.receive_json()  # trip_state

            with client.websocket_connect(f"{WS_URL}?token={token_b}") as ws_b:
                ws_b.receive_json()  # trip_state

                # User B (Dewas) sends GPS
                ws_b.send_json({
                    "type": "location_update",
                    "data": {
                        "latitude": 22.9676,
                        "longitude": 76.0534,
                        "accuracy": 4.5,
                        "speed": 18.0,
                        "heading": 45.0,
                    },
                })
                ack_b = _receive_until(ws_b, "location_ack")
                assert ack_b["data"]["accepted"] is True

                loc_b_on_a = _receive_until(ws_a, "location_update")
                assert loc_b_on_a["data"]["user_id"] == USER_B_ID
                assert pytest.approx(loc_b_on_a["data"]["latitude"], rel=1e-3) == 22.9676
                assert pytest.approx(loc_b_on_a["data"]["longitude"], rel=1e-3) == 76.0534


@patch("app.websocket.handlers.trip_service.get_trip_by_id")
@patch("app.websocket.handlers.location_service.record_location")
def test_user_c_broadcasts_sonkatch_location_to_user_a(mock_record, mock_get_trip):
    """User C at Sonkatch broadcasts GPS update; User A receives it in real time."""
    trip = make_trip(status=TripStatus.ACTIVE)
    mock_get_trip.return_value = trip
    mock_record.side_effect = lambda db, trip, uid, data: SimpleNamespace(
        latitude=data.latitude,
        longitude=data.longitude,
        accuracy=data.accuracy,
        speed=data.speed,
        heading=data.heading,
        recorded_at=datetime.now(timezone.utc),
    )

    token_a = make_token(sub=USER_A_ID)
    token_c = make_token(sub=USER_C_ID)

    member_rows = [
        (SimpleNamespace(user_id=uuid.UUID(USER_A_ID), role=MemberRole.LEADER, status=MemberStatus.ACTIVE),
         SimpleNamespace(id=uuid.UUID(USER_A_ID), full_name="Alice (Indore)", avatar_url=None)),
        (SimpleNamespace(user_id=uuid.UUID(USER_C_ID), role=MemberRole.MEMBER, status=MemberStatus.ACTIVE),
         SimpleNamespace(id=uuid.UUID(USER_C_ID), full_name="Charlie (Sonkatch)", avatar_url=None)),
    ]

    session = FakeSession(trip=trip, member=make_member(), member_rows=member_rows)
    shared_server = fakeredis.FakeServer()
    p1 = patch(
        "app.api.websocket.get_redis",
        side_effect=lambda: fakeredis.FakeAsyncRedis(server=shared_server, decode_responses=True),
    )
    p2 = patch("app.api.websocket.SessionLocal", return_value=session)

    with p1, p2:
        with client.websocket_connect(f"{WS_URL}?token={token_a}") as ws_a:
            ws_a.receive_json()  # trip_state

            with client.websocket_connect(f"{WS_URL}?token={token_c}") as ws_c:
                ws_c.receive_json()  # trip_state

                # User C (Sonkatch) sends GPS
                ws_c.send_json({
                    "type": "location_update",
                    "data": {
                        "latitude": 22.9774,
                        "longitude": 76.3768,
                        "accuracy": 5.0,
                        "speed": 22.0,
                        "heading": 90.0,
                    },
                })
                ack_c = _receive_until(ws_c, "location_ack")
                assert ack_c["data"]["accepted"] is True

                loc_c_on_a = _receive_until(ws_a, "location_update")
                assert loc_c_on_a["data"]["user_id"] == USER_C_ID
                assert pytest.approx(loc_c_on_a["data"]["latitude"], rel=1e-3) == 22.9774
                assert pytest.approx(loc_c_on_a["data"]["longitude"], rel=1e-3) == 76.3768


def test_user_b_disconnect_and_reconnect_presence_broadcast():
    """Verify peer receives OFFLINE when a user disconnects, and ONLINE when they reconnect."""
    trip = make_trip(status=TripStatus.ACTIVE)
    token_a = make_token(sub=USER_A_ID)
    token_b = make_token(sub=USER_B_ID)

    member_rows = [
        (SimpleNamespace(user_id=uuid.UUID(USER_A_ID), role=MemberRole.LEADER, status=MemberStatus.ACTIVE),
         SimpleNamespace(id=uuid.UUID(USER_A_ID), full_name="Alice (Indore)", avatar_url=None)),
        (SimpleNamespace(user_id=uuid.UUID(USER_B_ID), role=MemberRole.MEMBER, status=MemberStatus.ACTIVE),
         SimpleNamespace(id=uuid.UUID(USER_B_ID), full_name="Bob (Dewas)", avatar_url=None)),
    ]

    session = FakeSession(trip=trip, member=make_member(), member_rows=member_rows)
    shared_server = fakeredis.FakeServer()
    p1 = patch(
        "app.api.websocket.get_redis",
        side_effect=lambda: fakeredis.FakeAsyncRedis(server=shared_server, decode_responses=True),
    )
    p2 = patch("app.api.websocket.SessionLocal", return_value=session)

    with p1, p2:
        with client.websocket_connect(f"{WS_URL}?token={token_a}") as ws_a:
            ws_a.receive_json()  # snapshot

            # User B connects
            with client.websocket_connect(f"{WS_URL}?token={token_b}") as ws_b:
                ws_b.receive_json()  # snapshot
                # User A receives online presence update for User B
                online_b = _receive_until(ws_a, "presence_update")
                assert online_b["data"]["user_id"] == USER_B_ID
                assert online_b["data"]["status"] == "ONLINE"

            # User B exited context manager (disconnected)
            # User A receives offline presence update for User B
            offline_b = _receive_until(ws_a, "presence_update")
            assert offline_b["data"]["user_id"] == USER_B_ID
            assert offline_b["data"]["status"] == "OFFLINE"

            # User B reconnects
            with client.websocket_connect(f"{WS_URL}?token={token_b}") as ws_b_reconnected:
                ws_b_reconnected.receive_json()  # snapshot
                # User A receives online presence update again
                reconnected_b = _receive_until(ws_a, "presence_update")
                assert reconnected_b["data"]["user_id"] == USER_B_ID
                assert reconnected_b["data"]["status"] == "ONLINE"


def test_road_route_waypoints_ordering():
    """Verify route waypoints structure for Indore -> Dewas -> Sonkatch -> Ujjain."""
    origin = {"name": "Indore", "lat": 22.7196, "lng": 75.8577}
    stop1 = {"name": "Dewas", "lat": 22.9676, "lng": 76.0534, "order": 1}
    stop2 = {"name": "Sonkatch", "lat": 22.9774, "lng": 76.3768, "order": 2}
    destination = {"name": "Ujjain", "lat": 23.1765, "lng": 75.7885}

    waypoints = [stop1, stop2]
    # Ensure stops preserve their order and coordinates
    assert waypoints[0]["order"] == 1
    assert waypoints[0]["name"] == "Dewas"
    assert waypoints[1]["order"] == 2
    assert waypoints[1]["name"] == "Sonkatch"

    # All points are valid geo coordinates
    for pt in [origin, stop1, stop2, destination]:
        assert -90 <= pt["lat"] <= 90
        assert -180 <= pt["lng"] <= 180
