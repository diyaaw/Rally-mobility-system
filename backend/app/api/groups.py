import uuid
from typing import List

from fastapi import APIRouter, Depends, status
from sqlalchemy import select
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from app.core.config import settings
from app.core.database import get_db
from app.core.rate_limit import rate_limit_by_user
from app.dependencies.auth import get_current_user_id
from app.dependencies.group import require_group_member, require_group_leader
from app.models.group_member import GroupMember
from app.schemas.group import (
    GroupCreate,
    GroupJoin,
    GroupResponse,
    GroupMemberResponse,
    GroupListItem,
    SetMeetupRequest,
    TransferLeadershipRequest,
    UpdateReadinessRequest,
)
from app.services import group_service

router = APIRouter(tags=["Groups"])

# New schemas for Phase 2 actions
from pydantic import BaseModel, Field
from app.models.enums import ArrivalStatus, SessionStatus

class DestinationUpdate(BaseModel):
    name: str = Field(..., max_length=255)
    latitude: float = Field(..., ge=-90, le=90)
    longitude: float = Field(..., ge=-180, le=180)

class MeetupLocationUpdate(BaseModel):
    latitude: float = Field(..., ge=-90, le=90)
    longitude: float = Field(..., ge=-180, le=180)

class ArrivalStatusUpdate(BaseModel):
    status: ArrivalStatus

class SessionTransitionRequest(BaseModel):
    new_status: SessionStatus


@router.post("", response_model=GroupResponse, status_code=status.HTTP_201_CREATED)
def create_group_endpoint(
    group_data: GroupCreate,
    user_id: str = Depends(get_current_user_id),
    db: Session = Depends(get_db),
):
    """Create a new group. Authenticated user becomes the leader."""
    return group_service.create_group(db, uuid.UUID(user_id), group_data)


async def _broadcast_membership_event(
    db: Session,
    group_id: uuid.UUID,
    event_type: str,
    user_id: uuid.UUID,
    disconnect_user: bool = False,
) -> None:
    """Broadcasts member_joined / member_left / member_removed to both the
    group WebSocket channel and any active trip WebSocket channel. When
    `disconnect_user` is True, also clears presence and closes the user's
    sockets immediately."""
    try:
        from app.core.redis import get_redis
        from app.models.enums import TripStatus
        from app.models.trip import Trip
        from app.services import presence_service
        from app.websocket.manager import manager, publish_event

        try:
            redis = get_redis()
        except RuntimeError:
            redis = None

        active_trip_ids = [
            t.id
            for t in db.scalars(
                select(Trip).where(Trip.group_id == group_id, Trip.status == TripStatus.ACTIVE)
            ).all()
        ]
        scopes = [f"group:{group_id}"] + [str(tid) for tid in active_trip_ids]

        if disconnect_user:
            for tid in [group_id] + active_trip_ids:
                try:
                    await presence_service.clear_presence(redis, tid, user_id)
                except Exception:
                    pass
            for scope in scopes:
                await manager.close_user_connections(scope, user_id)

        payload = {
            "type": event_type,
            "data": {
                "group_id": str(group_id),
                "user_id": str(user_id),
            },
        }
        for scope in scopes:
            await publish_event(redis, scope, payload)
    except Exception:
        pass


@router.post(
    "/join",
    response_model=GroupResponse,
    status_code=status.HTTP_200_OK,
    dependencies=[Depends(rate_limit_by_user("join_group", lambda: settings.JOIN_GROUP_RATE_LIMIT_PER_MINUTE))],
)
async def join_group_endpoint(
    join_data: GroupJoin,
    user_id: str = Depends(get_current_user_id),
    db: Session = Depends(get_db),
):
    """Join a group using a join code. Rate-limited per user
    (JOIN_GROUP_RATE_LIMIT_PER_MINUTE) — this is the one endpoint where a
    caller is effectively guessing a secret, so it gets its own stricter
    bound on top of the general API limit; see JOIN CODE PROTECTION in
    the README. A removed member trying to rejoin gets the same generic
    "cannot join this group" 403 as an inactive group, rather than a
    message that confirms they were specifically removed — see
    group_service.join_group."""
    uid = uuid.UUID(user_id)
    group = await run_in_threadpool(group_service.join_group, db, uid, join_data.join_code)
    await _broadcast_membership_event(db, group.id, "member_joined", uid)
    return group


@router.get("", response_model=List[GroupListItem])
def list_my_groups_endpoint(
    user_id: str = Depends(get_current_user_id),
    db: Session = Depends(get_db),
):
    """List all groups the authenticated user is currently active in."""
    return group_service.list_user_groups(db, uuid.UUID(user_id))


@router.get("/{group_id}", response_model=GroupResponse)
def get_group_endpoint(
    group_id: uuid.UUID,
    member: GroupMember = Depends(require_group_member),
    db: Session = Depends(get_db),
):
    """Get group details. Must be an active member."""
    return group_service.get_group(db, group_id)


@router.get("/{group_id}/members", response_model=List[GroupMemberResponse])
def get_group_members_endpoint(
    group_id: uuid.UUID,
    member: GroupMember = Depends(require_group_member),
    db: Session = Depends(get_db),
):
    """Get all active members of the group. Must be an active member."""
    members = group_service.get_group_members_with_profiles(db, group_id)
    return [m if isinstance(m, GroupMemberResponse) else GroupMemberResponse(**m) for m in members]



@router.post("/{group_id}/leave", status_code=status.HTTP_204_NO_CONTENT)
async def leave_group_endpoint(
    group_id: uuid.UUID,
    member: GroupMember = Depends(require_group_member),
    db: Session = Depends(get_db),
):
    """Leave the group. Leader must transfer leadership first."""
    await run_in_threadpool(group_service.leave_group, db, group_id, member.user_id)
    await _broadcast_membership_event(db, group_id, "member_left", member.user_id, disconnect_user=True)


@router.delete("/{group_id}/members/{target_user_id}", status_code=status.HTTP_204_NO_CONTENT)
async def remove_member_endpoint(
    group_id: uuid.UUID,
    target_user_id: uuid.UUID,
    leader: GroupMember = Depends(require_group_leader),
    db: Session = Depends(get_db),
):
    """Remove a member from the group. Must be the leader."""
    await run_in_threadpool(group_service.remove_member, db, group_id, target_user_id, leader.user_id)
    await _broadcast_membership_event(db, group_id, "member_removed", target_user_id, disconnect_user=True)


@router.patch("/{group_id}/destination", response_model=GroupResponse)
def update_destination_endpoint(
    group_id: uuid.UUID,
    update: DestinationUpdate,
    leader: GroupMember = Depends(require_group_leader),
    db: Session = Depends(get_db),
):
    """Leader updates official destination for the group."""
    group = group_service.set_official_destination(
        db, group_id, leader.user_id, update.name, update.latitude, update.longitude
    )
    db.commit()
    db.refresh(group)
    return group


@router.patch("/{group_id}/meetup-location", response_model=GroupResponse)
def update_meetup_location_endpoint(
    group_id: uuid.UUID,
    update: MeetupLocationUpdate,
    leader: GroupMember = Depends(require_group_leader),
    db: Session = Depends(get_db),
):
    """Leader sets meetup location (MEETUP_FIRST mode)."""
    return group_service.set_meetup_location(
        db, group_id, leader.user_id, update.latitude, update.longitude
    )


@router.patch("/{group_id}/arrival", response_model=GroupMemberResponse)
def update_arrival_status_endpoint(
    group_id: uuid.UUID,
    update: ArrivalStatusUpdate,
    member: GroupMember = Depends(require_group_member),
    db: Session = Depends(get_db),
):
    """Member updates their own arrival status."""
    return group_service.update_arrival_status(
        db, group_id, member.user_id, update.status
    )


@router.post("/{group_id}/session/transition", response_model=GroupResponse)
def transition_session_status_endpoint(
    group_id: uuid.UUID,
    request: SessionTransitionRequest,
    leader: GroupMember = Depends(require_group_leader),
    db: Session = Depends(get_db),
):
    """Leader drives session lifecycle transitions."""
    return group_service.transition_session_status(
        db, group_id, leader.user_id, request.new_status
    )


@router.post("/{group_id}/transfer-leadership", status_code=status.HTTP_204_NO_CONTENT)
def transfer_leadership_endpoint(
    group_id: uuid.UUID,
    request: TransferLeadershipRequest,
    leader: GroupMember = Depends(require_group_leader),
    db: Session = Depends(get_db),
):
    """Transfer leadership to another active member. Must be current leader."""
    group_service.transfer_leadership(db, group_id, leader.user_id, request.new_leader_id)


@router.post("/{group_id}/meetup", response_model=GroupResponse)
async def set_meetup_endpoint(
    group_id: uuid.UUID,
    request: SetMeetupRequest,
    leader: GroupMember = Depends(require_group_leader),
    db: Session = Depends(get_db),
):
    """Set or update the common meetup location. Must be the group leader."""
    updated = await run_in_threadpool(
        group_service.set_meetup_location,
        db, group_id, leader.user_id, request.meetup_name, request.latitude, request.longitude,
    )
    try:
        from app.core.redis import get_redis
        from app.models.enums import TripStatus
        from app.models.trip import Trip
        from app.websocket.manager import publish_event
        from app.websocket.schemas import build_meetup_updated

        try:
            redis = get_redis()
        except RuntimeError:
            redis = None

        event = build_meetup_updated(
            group_id=group_id,
            meetup_name=request.meetup_name,
            latitude=request.latitude,
            longitude=request.longitude,
        )
        await publish_event(redis, f"group:{group_id}", event)
        active_trips = db.scalars(
            select(Trip).where(Trip.group_id == group_id, Trip.status == TripStatus.ACTIVE)
        ).all()
        for t in active_trips:
            await publish_event(redis, str(t.id), event)
    except Exception:
        pass
    return updated


@router.post("/{group_id}/readiness", response_model=GroupMemberResponse)
def update_readiness_endpoint(
    group_id: uuid.UUID,
    request: UpdateReadinessRequest,
    member: GroupMember = Depends(require_group_member),
    db: Session = Depends(get_db),
):
    """Update own arrival and readiness status for the meetup phase."""
    return group_service.update_member_readiness(db, group_id, member.user_id, request.arrival_status)


@router.get("/{group_id}/readiness")
def get_readiness_endpoint(
    group_id: uuid.UUID,
    member: GroupMember = Depends(require_group_member),
    db: Session = Depends(get_db),
):
    """Get group meetup readiness statistics. Must be an active member."""
    return group_service.get_group_readiness(db, group_id)

