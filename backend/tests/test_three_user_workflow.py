import uuid
from typing import Any, List, Optional
from unittest.mock import patch
import pytest

import app.models  # noqa: F401
from app.models.enums import GroupStatus, JourneyMode, MemberRole, MemberStatus, SessionStatus, TripStatus
from app.models.group import Group
from app.models.group_member import GroupMember
from app.models.profile import Profile
from app.models.trip import Trip
from app.models.route import Route
from app.schemas.group import GroupCreate
from app.schemas.trip import TripCreate
from app.schemas.route import RouteCreate
from app.services import group_service, trip_service
from app.route import service as route_service


class InMemoryDatabaseSession:
    """Stateful in-memory database session supporting multi-user service operations

    without requiring a live Postgres instance or SQLite PostGIS extensions.
    """

    def __init__(self):
        self.groups: dict[uuid.UUID, Group] = {}
        self.group_members: list[GroupMember] = []
        self.profiles: dict[uuid.UUID, Profile] = {}
        self.trips: dict[uuid.UUID, Trip] = {}
        self.routes: dict[uuid.UUID, Route] = {}
        self.committed = False

    def add(self, obj: Any) -> None:
        if isinstance(obj, Group):
            if not getattr(obj, "id", None):
                obj.id = uuid.uuid4()
            self.groups[obj.id] = obj
        elif isinstance(obj, GroupMember):
            if not getattr(obj, "id", None):
                obj.id = uuid.uuid4()
            self.group_members.append(obj)
        elif isinstance(obj, Profile):
            self.profiles[obj.id] = obj
        elif isinstance(obj, Trip):
            if not getattr(obj, "id", None):
                obj.id = uuid.uuid4()
            self.trips[obj.id] = obj
        elif isinstance(obj, Route):
            if not getattr(obj, "id", None):
                obj.id = uuid.uuid4()
            self.routes[obj.id] = obj

    def flush(self) -> None:
        for g in self.groups.values():
            if not getattr(g, "id", None):
                g.id = uuid.uuid4()
        for gm in self.group_members:
            if not getattr(gm, "id", None):
                gm.id = uuid.uuid4()
        for t in self.trips.values():
            if not getattr(t, "id", None):
                t.id = uuid.uuid4()

    def commit(self) -> None:
        self.committed = True

    def refresh(self, obj: Any) -> None:
        pass

    def get(self, model: Any, ident: Any) -> Any:
        if model is Profile:
            return self.profiles.get(ident)
        if model is Group:
            return self.groups.get(ident)
        if model is Trip:
            return self.trips.get(ident)
        if model is Route:
            return self.routes.get(ident)
        return None

    class QueryResult:
        def __init__(self, items: list):
            self.items = items

        def first(self) -> Any:
            return self.items[0] if self.items else None

        def all(self) -> list:
            return self.items

    def scalars(self, stmt: Any) -> Any:
        # Inspect statement text / representation to filter appropriately
        stmt_str = str(stmt)
        if "FROM groups" in stmt_str or "groups." in stmt_str:
            # Check for join_code lookup
            for g in self.groups.values():
                if f"'{g.join_code}'" in stmt_str or f"= :join_code_1" in stmt_str:
                    return self.QueryResult([g])
            # Check for id lookup
            for g in self.groups.values():
                if str(g.id) in stmt_str:
                    return self.QueryResult([g])
            return self.QueryResult(list(self.groups.values()))

        if "FROM group_members" in stmt_str:
            res = []
            for gm in self.group_members:
                if str(gm.group_id) in stmt_str and str(gm.user_id) in stmt_str:
                    res.append(gm)
            if not res:
                # Match by group id if present
                for gm in self.group_members:
                    if str(gm.group_id) in stmt_str:
                        res.append(gm)
            return self.QueryResult(res)

        if "FROM trips" in stmt_str:
            for t in self.trips.values():
                if str(t.group_id) in stmt_str:
                    return self.QueryResult([t])
            return self.QueryResult(list(self.trips.values()))

        if "FROM routes" in stmt_str:
            for r in self.routes.values():
                if str(r.trip_id) in stmt_str:
                    return self.QueryResult([r])
            return self.QueryResult([])

        return self.QueryResult([])

    def execute(self, stmt: Any) -> Any:
        stmt_str = str(stmt)
        # Handle get_group_members_with_profiles
        if "FROM group_members" in stmt_str and "profiles" in stmt_str:
            results = []
            for gm in self.group_members:
                if gm.status == MemberStatus.ACTIVE:
                    prof = self.profiles.get(gm.user_id, Profile(id=gm.user_id, full_name=f"User {gm.user_id}"))
                    results.append((gm, prof))
            return self.QueryResult(results)
        return self.QueryResult([])


@pytest.fixture
def mock_db():
    return InMemoryDatabaseSession()


def test_three_user_rally_workflow(mock_db):
    """End-to-End multi-user Rally lifecycle test:

    1. User A (Leader) creates group with Solang Valley destination.
       - Verify Creator is automatic first active member with LEADER role.
       - Verify destination point is built and stored.
    2. User B joins using invitation code.
       - Verify active member count becomes 2.
    3. User C joins using invitation code.
       - Verify active member count becomes 3.
    4. Routes section uses primary destination.
       - Add intermediate waypoints without altering primary destination.
       - Verify waypoints sequence and intact group destination.
    5. Verify membership records and consistent state across all clients.
    """
    user_a = uuid.uuid4()
    user_b = uuid.uuid4()
    user_c = uuid.uuid4()

    mock_db.profiles[user_a] = Profile(id=user_a, full_name="Alice Leader")
    mock_db.profiles[user_b] = Profile(id=user_b, full_name="Bob Member")
    mock_db.profiles[user_c] = Profile(id=user_c, full_name="Charlie Member")

    with patch("app.services.group_service.get_or_create_profile"), \
         patch("app.services.group_service.notification_service.notify_group_safely"):

        # 1. User A creates group
        group_in = GroupCreate(
            name="Manali Adventure Convoy",
            destination_name="Solang Valley",
            latitude=32.3166,
            longitude=77.1578,
            journey_mode=JourneyMode.DIRECT_DESTINATION,
        )
        group = group_service.create_group(mock_db, user_a, group_in)

        assert group.name == "Manali Adventure Convoy"
        assert group.destination_name == "Solang Valley"
        assert group.destination == "POINT(77.1578 32.3166)"
        assert group.leader_id == user_a
        assert group.status == GroupStatus.ACTIVE

        # Creator is first active member with LEADER role
        members = group_service.get_group_members_with_profiles(mock_db, group.id)
        assert len(members) == 1
        assert members[0].user_id == user_a
        assert members[0].role == MemberRole.LEADER
        assert members[0].status == MemberStatus.ACTIVE

        # Create associated trip
        trip_in = TripCreate(
            destination_name="Solang Valley",
            latitude=32.3166,
            longitude=77.1578,
        )
        trip = trip_service.create_trip(mock_db, group.id, user_a, trip_in)
        assert trip.destination_name == "Solang Valley"
        assert trip.group_id == group.id

        # 2. User B joins via join_code
        # Configure mock_db to return group for join_code
        join_code = group.join_code
        assert join_code.startswith("RALLY-")
        assert len(join_code) == 11

        joined_b = group_service.join_group(mock_db, user_b, join_code)
        assert joined_b.id == group.id

        members_after_b = group_service.get_group_members_with_profiles(mock_db, group.id)
        assert len(members_after_b) == 2
        member_ids_b = [m.user_id for m in members_after_b]
        assert user_a in member_ids_b
        assert user_b in member_ids_b

        # 3. User C joins via join_code
        joined_c = group_service.join_group(mock_db, user_c, join_code)
        assert joined_c.id == group.id

        members_after_c = group_service.get_group_members_with_profiles(mock_db, group.id)
        assert len(members_after_c) == 3
        member_ids_c = [m.user_id for m in members_after_c]
        assert user_a in member_ids_c
        assert user_b in member_ids_c
        assert user_c in member_ids_c

        # Verify roles
        roles = {m.user_id: m.role for m in members_after_c}
        assert roles[user_a] == MemberRole.LEADER
        assert roles[user_b] == MemberRole.MEMBER
        assert roles[user_c] == MemberRole.MEMBER

        # 4. Route plotting: origin -> intermediate stop 1 -> intermediate stop 2 -> final destination
        # Coordinates in GeoJSON [lon, lat] order
        origin_lat, origin_lon = 31.1048, 77.1734  # Shimla
        dest_lat, dest_lon = 32.3166, 77.1578      # Solang Valley
        stop1_lat, stop1_lon = 31.7087, 76.9320    # Mandi
        stop2_lat, stop2_lon = 31.9579, 77.1095    # Kullu

        route_coords = [
            [origin_lon, origin_lat],
            [stop1_lon, stop1_lat],
            [stop2_lon, stop2_lat],
            [dest_lon, dest_lat],
        ]

        route_in = RouteCreate(
            name="Scenic Mountain Route",
            origin_latitude=origin_lat,
            origin_longitude=origin_lon,
            destination_latitude=dest_lat,
            destination_longitude=dest_lon,
            coordinates=route_coords,
            estimated_duration_seconds=14400,
        )

        route = route_service.create_or_replace_route(mock_db, trip, route_in)
        assert route.destination_latitude == dest_lat
        assert route.destination_longitude == dest_lon
        assert len(route.coordinates) == 4
        # Middle coordinates represent the intermediate stops
        assert route.coordinates[1] == [stop1_lon, stop1_lat]
        assert route.coordinates[2] == [stop2_lon, stop2_lat]

        # Verify the primary destination of group and trip was NOT modified
        assert group.destination_name == "Solang Valley"
        assert group.destination == "POINT(77.1578 32.3166)"
        assert trip.destination_name == "Solang Valley"

        # 5. Reorder intermediate stops: swap Stop 1 and Stop 2
        reordered_coords = [
            [origin_lon, origin_lat],
            [stop2_lon, stop2_lat],
            [stop1_lon, stop1_lat],
            [dest_lon, dest_lat],
        ]
        route_reordered_in = RouteCreate(
            name="Scenic Mountain Route (Reordered)",
            origin_latitude=origin_lat,
            origin_longitude=origin_lon,
            destination_latitude=dest_lat,
            destination_longitude=dest_lon,
            coordinates=reordered_coords,
            estimated_duration_seconds=15000,
        )
        route_updated = route_service.create_or_replace_route(mock_db, trip, route_reordered_in)
        assert route_updated.coordinates[1] == [stop2_lon, stop2_lat]
        assert route_updated.coordinates[2] == [stop1_lon, stop1_lat]
        assert route_updated.destination_latitude == dest_lat
        assert route_updated.destination_longitude == dest_lon

        # Group and trip primary destination remains unchanged
        assert group.destination_name == "Solang Valley"
        assert trip.destination_name == "Solang Valley"
