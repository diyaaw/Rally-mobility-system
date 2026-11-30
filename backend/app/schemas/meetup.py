"""Pydantic schemas for AI-powered group meetup point recommendations and confirmation."""

from datetime import datetime
from typing import List, Literal, Optional
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field


class MemberLocationStatus(BaseModel):
    user_id: UUID
    name: str
    role: str
    status: Literal["VALID", "MISSING", "STALE", "INACCURATE"]
    latitude: Optional[float] = None
    longitude: Optional[float] = None
    accuracy: Optional[float] = None
    recorded_at: Optional[datetime] = None
    age_seconds: Optional[float] = None


class MeetupMemberTravel(BaseModel):
    user_id: UUID
    name: str
    distance_meters: float
    duration_seconds: float
    route_source: Literal["osrm", "estimated"] = "osrm"


class MeetupCandidateRecommendation(BaseModel):
    id: str
    name: str
    address: str
    landmark: Optional[str] = None
    category: str = "public_place"
    latitude: float
    longitude: float
    safety_score: float = Field(..., ge=0, le=10)
    accessibility_score: float = Field(..., ge=0, le=10)
    suitability_score: float = Field(..., ge=0, le=100)
    is_best: bool = False
    total_travel_time_seconds: float
    max_travel_time_seconds: float
    total_distance_meters: float
    member_travel: List[MeetupMemberTravel] = Field(default_factory=list)
    ai_explanation: str


class MeetupRecommendationResponse(BaseModel):
    status: Literal["READY", "WAITING_FOR_LOCATIONS", "NO_SUITABLE_LOCATION"]
    group_id: UUID
    total_active_members: int
    ready_members_count: int
    missing_members_count: int
    missing_members: List[MemberLocationStatus] = Field(default_factory=list)
    member_locations: List[MemberLocationStatus] = Field(default_factory=list)
    recommendations: List[MeetupCandidateRecommendation] = Field(default_factory=list)
    message: str
    generated_at: datetime


class MeetupConfirmRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=255)
    address: Optional[str] = Field(None, max_length=512)
    latitude: float = Field(..., ge=-90, le=90)
    longitude: float = Field(..., ge=-180, le=180)
    trip_id: Optional[UUID] = None
    ai_explanation: Optional[str] = None
    is_manual: bool = False


class MeetupConfirmResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    meetup_id: Optional[UUID] = None
    group_id: UUID
    trip_id: Optional[UUID] = None
    meetup_name: str
    address: Optional[str] = None
    latitude: float
    longitude: float
    confirmed: bool = True
    already_confirmed: bool = False
    session_status: str = "MEETUP"
