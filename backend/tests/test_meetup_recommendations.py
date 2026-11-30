"""Tests for AI-Powered Group Meetup Point Recommendation System."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
import uuid

import pytest
from fastapi.testclient import TestClient

from app.core.database import get_db
from app.main import app
from app.models.enums import MemberRole, MemberStatus, SessionStatus
from app.schemas.meetup import MeetupConfirmRequest
from app.services import meetup_recommendation
from tests.conftest import make_token


@pytest.fixture
def mock_db():
    return MagicMock()


@pytest.fixture
def client(mock_db):
    app.dependency_overrides[get_db] = lambda: mock_db
    try:
        with TestClient(app) as c:
            yield c
    finally:
        app.dependency_overrides.pop(get_db, None)


def _make_member_rows(group_id: uuid.UUID, user_ids):
    rows = []
    for idx, uid in enumerate(user_ids):
        member = SimpleNamespace(
            group_id=group_id,
            user_id=uid,
            role=MemberRole.LEADER if idx == 0 else MemberRole.MEMBER,
            status=MemberStatus.ACTIVE,
        )
        profile = SimpleNamespace(id=uid, full_name=f"Rider {idx + 1}")
        rows.append((member, profile))
    return rows


def test_recommendations_require_leader(client, mock_db):
    group_id = uuid.uuid4()
    member_id = uuid.uuid4()
    # require_group_leader queries GroupMember and checks role == LEADER
    mock_db.scalars.return_value.first.return_value = SimpleNamespace(
        group_id=group_id, user_id=member_id, role=MemberRole.MEMBER, status=MemberStatus.ACTIVE
    )
    tok = make_token(str(member_id))
    res = client.get(
        f"/api/v1/groups/{group_id}/meetup/recommendations",
        headers={"Authorization": f"Bearer {tok}"},
    )
    assert res.status_code == 403


def test_waiting_state_when_members_missing_or_stale_or_inaccurate(client, mock_db):
    group_id = uuid.uuid4()
    users = [uuid.uuid4(), uuid.uuid4(), uuid.uuid4()]
    now = datetime.now(timezone.utc)

    # require_group_leader -> leader membership
    mock_db.scalars.return_value.first.return_value = SimpleNamespace(
        group_id=group_id, user_id=users[0], role=MemberRole.LEADER, status=MemberStatus.ACTIVE
    )
    # active trips -> []
    mock_db.scalars.return_value.all.return_value = []
    # active members + profiles
    mock_db.execute.return_value.all.return_value = _make_member_rows(group_id, users)

    fake_locs = {
        str(users[0]): {
            "user_id": str(users[0]),
            "latitude": 19.0760,
            "longitude": 72.8777,
            "accuracy": 15.0,
            "recorded_at": now.isoformat(),
        },
        str(users[1]): {
            "user_id": str(users[1]),
            "latitude": 19.0800,
            "longitude": 72.8800,
            "accuracy": 15.0,
            "recorded_at": (now - timedelta(minutes=10)).isoformat(),
        },
    }

    with patch("app.services.live_state_service.get_live_locations", new=AsyncMock(return_value=fake_locs)):
        res = client.get(
            f"/api/v1/groups/{group_id}/meetup/recommendations",
            headers={"Authorization": f"Bearer {make_token(str(users[0]))}"},
        )

    assert res.status_code == 200
    body = res.json()
    assert body["status"] == "WAITING_FOR_LOCATIONS"
    assert body["total_active_members"] == 3
    assert body["ready_members_count"] == 1
    assert body["missing_members_count"] == 2
    assert body["recommendations"] == []
    statuses = {m["user_id"]: m["status"] for m in body["member_locations"]}
    assert statuses[str(users[0])] == "VALID"
    assert statuses[str(users[1])] == "STALE"
    assert statuses[str(users[2])] == "MISSING"


def test_inaccurate_location_blocks_recommendations(client, mock_db):
    group_id = uuid.uuid4()
    users = [uuid.uuid4(), uuid.uuid4()]
    now = datetime.now(timezone.utc)

    mock_db.scalars.return_value.first.return_value = SimpleNamespace(
        group_id=group_id, user_id=users[0], role=MemberRole.LEADER, status=MemberStatus.ACTIVE
    )
    mock_db.scalars.return_value.all.return_value = []
    mock_db.execute.return_value.all.return_value = _make_member_rows(group_id, users)

    fake_locs = {
        str(users[0]): {
            "user_id": str(users[0]),
            "latitude": 19.0760,
            "longitude": 72.8777,
            "accuracy": 10.0,
            "recorded_at": now.isoformat(),
        },
        str(users[1]): {
            "user_id": str(users[1]),
            "latitude": 19.0800,
            "longitude": 72.8800,
            "accuracy": 500.0,
            "recorded_at": now.isoformat(),
        },
    }

    with patch("app.services.live_state_service.get_live_locations", new=AsyncMock(return_value=fake_locs)):
        res = client.get(
            f"/api/v1/groups/{group_id}/meetup/recommendations",
            headers={"Authorization": f"Bearer {make_token(str(users[0]))}"},
        )

    assert res.status_code == 200
    body = res.json()
    assert body["status"] == "WAITING_FOR_LOCATIONS"
    statuses = {m["user_id"]: m["status"] for m in body["member_locations"]}
    assert statuses[str(users[1])] == "INACCURATE"


def test_recommendations_ranking_and_ai_explanation_with_osrm_fallback(client, mock_db):
    group_id = uuid.uuid4()
    users = [uuid.uuid4(), uuid.uuid4(), uuid.uuid4()]
    now = datetime.now(timezone.utc)

    mock_db.scalars.return_value.first.return_value = SimpleNamespace(
        group_id=group_id, user_id=users[0], role=MemberRole.LEADER, status=MemberStatus.ACTIVE
    )
    mock_db.scalars.return_value.all.return_value = []
    mock_db.execute.return_value.all.return_value = _make_member_rows(group_id, users)

    fake_locs = {
        str(users[0]): {"user_id": str(users[0]), "latitude": 19.0760, "longitude": 72.8777, "accuracy": 10.0, "recorded_at": now.isoformat()},
        str(users[1]): {"user_id": str(users[1]), "latitude": 19.0900, "longitude": 72.8900, "accuracy": 12.0, "recorded_at": now.isoformat()},
        str(users[2]): {"user_id": str(users[2]), "latitude": 19.0650, "longitude": 72.8650, "accuracy": 15.0, "recorded_at": now.isoformat()},
    }

    fake_pois = [
        {"id": "p1", "name": "Central Hub Cafe", "address": "MG Road", "landmark": "MG Road", "category": "cafe", "latitude": 19.0770, "longitude": 72.8775, "safety_score": 9.0, "accessibility_score": 9.0},
        {"id": "p2", "name": "Distant Park", "address": "North Ave", "landmark": "North Ave", "category": "park", "latitude": 19.2000, "longitude": 72.9500, "safety_score": 8.0, "accessibility_score": 8.0},
        {"id": "p3", "name": "City Mall", "address": "Link Road", "landmark": "Link Road", "category": "mall", "latitude": 19.0800, "longitude": 72.8800, "safety_score": 9.2, "accessibility_score": 9.4},
        {"id": "p4", "name": "Fuel Plaza", "address": "Highway 1", "landmark": "Highway 1", "category": "fuel", "latitude": 19.0850, "longitude": 72.8850, "safety_score": 8.5, "accessibility_score": 9.5},
    ]

    with (
        patch("app.services.live_state_service.get_live_locations", new=AsyncMock(return_value=fake_locs)),
        patch("app.services.meetup_recommendation.generate_candidate_places", new=AsyncMock(return_value=fake_pois)),
        patch("app.services.meetup_recommendation._compute_osrm_matrix", new=AsyncMock(return_value=None)),
    ):
        res = client.get(
            f"/api/v1/groups/{group_id}/meetup/recommendations",
            headers={"Authorization": f"Bearer {make_token(str(users[0]))}"},
        )

    assert res.status_code == 200
    body = res.json()
    assert body["status"] == "READY"
    assert len(body["recommendations"]) == 3
    best = body["recommendations"][0]
    assert best["is_best"] is True
    assert best["name"] != "Distant Park"
    assert len(best["member_travel"]) == 3
    assert all(mt["route_source"] == "estimated" for mt in best["member_travel"])
    assert len(best["ai_explanation"]) > 20


def test_no_suitable_location_returned_cleanly(client, mock_db):
    group_id = uuid.uuid4()
    users = [uuid.uuid4(), uuid.uuid4()]
    now = datetime.now(timezone.utc)

    mock_db.scalars.return_value.first.return_value = SimpleNamespace(
        group_id=group_id, user_id=users[0], role=MemberRole.LEADER, status=MemberStatus.ACTIVE
    )
    mock_db.scalars.return_value.all.return_value = []
    mock_db.execute.return_value.all.return_value = _make_member_rows(group_id, users)

    fake_locs = {
        str(users[0]): {"user_id": str(users[0]), "latitude": 19.0760, "longitude": 72.8777, "accuracy": 10.0, "recorded_at": now.isoformat()},
        str(users[1]): {"user_id": str(users[1]), "latitude": 19.0800, "longitude": 72.8800, "accuracy": 10.0, "recorded_at": now.isoformat()},
    }

    with (
        patch("app.services.live_state_service.get_live_locations", new=AsyncMock(return_value=fake_locs)),
        patch("app.services.meetup_recommendation.generate_candidate_places", new=AsyncMock(return_value=[])),
    ):
        res = client.get(
            f"/api/v1/groups/{group_id}/meetup/recommendations",
            headers={"Authorization": f"Bearer {make_token(str(users[0]))}"},
        )
    assert res.status_code == 200
    assert res.json()["status"] == "NO_SUITABLE_LOCATION"


@pytest.mark.asyncio
async def test_confirm_meetup_persists_broadcasts_and_is_idempotent():
    group_id = uuid.uuid4()
    leader_id = uuid.uuid4()
    mock_db = MagicMock()
    group_obj = SimpleNamespace(
        id=group_id,
        leader_id=leader_id,
        meetup_name=None,
        meetup_location=None,
        session_status=SessionStatus.CREATED,
    )
    mock_db.scalars.return_value.first.return_value = group_obj

    payload = MeetupConfirmRequest(
        name="Central Hub Cafe",
        address="MG Road",
        latitude=19.0770,
        longitude=72.8775,
        is_manual=False,
    )

    updated_group = SimpleNamespace(
        id=group_id,
        meetup_name="Central Hub Cafe",
        session_status=SessionStatus.MEETUP,
    )

    with (
        patch("app.services.group_service.set_meetup_location", return_value=updated_group),
        patch("app.websocket.manager.publish_event", new=AsyncMock()) as mock_pub,
    ):
        r1 = await meetup_recommendation.confirm_meetup(mock_db, None, group_id, leader_id, payload)
        assert r1.confirmed is True
        assert r1.already_confirmed is False
        assert r1.meetup_name == "Central Hub Cafe"
        assert mock_pub.await_count >= 1

        # Simulate already confirmed state on group
        group_obj.meetup_name = "Central Hub Cafe"
        group_obj.session_status = SessionStatus.MEETUP
        r2 = await meetup_recommendation.confirm_meetup(mock_db, None, group_id, leader_id, payload)
        assert r2.already_confirmed is True


def test_member_leaving_and_joining_during_meetup_creation(client, mock_db):
    group_id = uuid.uuid4()
    users = [uuid.uuid4(), uuid.uuid4(), uuid.uuid4()]
    now = datetime.now(timezone.utc)

    mock_db.scalars.return_value.first.return_value = SimpleNamespace(
        group_id=group_id, user_id=users[0], role=MemberRole.LEADER, status=MemberStatus.ACTIVE
    )
    mock_db.scalars.return_value.all.return_value = []

    fake_locs = {
        str(users[0]): {"user_id": str(users[0]), "latitude": 19.0760, "longitude": 72.8777, "accuracy": 10.0, "recorded_at": now.isoformat()},
        str(users[1]): {"user_id": str(users[1]), "latitude": 19.0800, "longitude": 72.8800, "accuracy": 10.0, "recorded_at": now.isoformat()},
    }
    fake_pois = [
        {"id": "p1", "name": "Hub Cafe", "address": "Main St", "landmark": "Main St", "category": "cafe", "latitude": 19.0780, "longitude": 72.8790, "safety_score": 9.0, "accessibility_score": 9.0},
    ]

    with (
        patch("app.services.live_state_service.get_live_locations", new=AsyncMock(return_value=fake_locs)),
        patch("app.services.meetup_recommendation.generate_candidate_places", new=AsyncMock(return_value=fake_pois)),
        patch("app.services.meetup_recommendation._compute_osrm_matrix", new=AsyncMock(return_value=None)),
    ):
        # 3 members, only 2 have locations -> WAITING
        mock_db.execute.return_value.all.return_value = _make_member_rows(group_id, users)
        r1 = client.get(f"/api/v1/groups/{group_id}/meetup/recommendations", headers={"Authorization": f"Bearer {make_token(str(users[0]))}"})
        assert r1.json()["status"] == "WAITING_FOR_LOCATIONS"

        # Rider 3 leaves -> 2 active members, both have locations -> READY
        mock_db.execute.return_value.all.return_value = _make_member_rows(group_id, users[:2])
        r2 = client.get(f"/api/v1/groups/{group_id}/meetup/recommendations", headers={"Authorization": f"Bearer {make_token(str(users[0]))}"})
        assert r2.json()["status"] == "READY"

        # Rider 4 joins -> 3 active members, 1 missing -> WAITING_FOR_LOCATIONS
        u4 = uuid.uuid4()
        mock_db.execute.return_value.all.return_value = _make_member_rows(group_id, [users[0], users[1], u4])
        r3 = client.get(f"/api/v1/groups/{group_id}/meetup/recommendations", headers={"Authorization": f"Bearer {make_token(str(users[0]))}"})
        assert r3.json()["status"] == "WAITING_FOR_LOCATIONS"
        assert r3.json()["missing_members_count"] == 1


def test_cancel_meetup_creation(client, mock_db):
    group_id = uuid.uuid4()
    leader_id = uuid.uuid4()
    mock_db.scalars.return_value.first.return_value = SimpleNamespace(
        group_id=group_id, user_id=leader_id, role=MemberRole.LEADER, status=MemberStatus.ACTIVE
    )
    res = client.post(
        f"/api/v1/groups/{group_id}/meetup/cancel",
        headers={"Authorization": f"Bearer {make_token(str(leader_id))}"},
    )
    assert res.status_code == 200
    assert res.json()["status"] == "cancelled"
