"""API routes for AI-powered group meetup point recommendations & confirmation."""

from uuid import UUID

from fastapi import APIRouter, Depends, status
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from app.core.database import get_db
from app.core.redis import get_redis
from app.dependencies.group import require_group_leader
from app.models.group_member import GroupMember
from app.schemas.meetup import (
    MeetupConfirmRequest,
    MeetupConfirmResponse,
    MeetupRecommendationResponse,
)
from app.services import meetup_recommendation

router = APIRouter(tags=["Meetups"])


def _optional_redis():
    try:
        return get_redis()
    except RuntimeError:
        return None


@router.get(
    "/groups/{group_id}/meetup/recommendations",
    response_model=MeetupRecommendationResponse,
)
async def get_meetup_recommendations_endpoint(
    group_id: UUID,
    leader: GroupMember = Depends(require_group_leader),
    db: Session = Depends(get_db),
):
    """Collect and validate all active group member locations and return top-3
    AI-ranked meetup point recommendations (or a waiting state if any member
    still needs to share a valid, recent location). Leader-only."""
    redis = _optional_redis()
    return await meetup_recommendation.recommend_meetup(db, redis, group_id)


@router.post(
    "/groups/{group_id}/meetup/confirm",
    response_model=MeetupConfirmResponse,
    status_code=status.HTTP_200_OK,
)
async def confirm_meetup_endpoint(
    group_id: UUID,
    payload: MeetupConfirmRequest,
    leader: GroupMember = Depends(require_group_leader),
    db: Session = Depends(get_db),
):
    """Confirm a recommended or manually chosen meetup point, persist it,
    and broadcast `meetup_updated` to all group members. Leader-only."""
    redis = _optional_redis()
    return await meetup_recommendation.confirm_meetup(db, redis, group_id, leader.user_id, payload)


@router.post(
    "/groups/{group_id}/meetup/cancel",
    status_code=status.HTTP_200_OK,
)
async def cancel_meetup_creation_endpoint(
    group_id: UUID,
    leader: GroupMember = Depends(require_group_leader),
):
    """Cancel an in-progress meetup creation flow. Leader-only."""
    redis = _optional_redis()
    try:
        from app.websocket.manager import publish_event
        await publish_event(
            redis,
            f"group:{group_id}",
            {"type": "meetup_cancelled", "data": {"group_id": str(group_id)}},
        )
    except Exception:
        pass
    return {"status": "cancelled", "group_id": str(group_id)}
