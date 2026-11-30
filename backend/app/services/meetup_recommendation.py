"""AI-Powered Group Meetup Point Recommendation Service.

Pipeline:
  1. Collect & validate live locations for ALL active group members.
  2. Compute geometric median (Weiszfeld) of member coordinates.
  3. Discover real, accessible public POIs via Overpass / Nominatim.
  4. Calculate road distance & ETA from every member via OSRM (with
     haversine road-factor fallback if routing API fails).
  5. Rank candidates by total travel time, max individual travel time,
     accessibility, and safety; explain top 3 via the AI Intelligent Layer.
  6. Confirm & persist selected meetup on Group (+ Meetup table if present)
     and broadcast `meetup_updated` to all group members in real time.
"""

from datetime import datetime, timezone
import logging
import math
from typing import Any, Dict, List, Optional, Sequence, Tuple
from uuid import UUID

import httpx
from redis.asyncio import Redis
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.intelligence.distance import group_center, haversine_distance_meters
from app.intelligence.meetup_explainer import explain_meetup_candidate
from app.models.enums import MemberStatus, SessionStatus, TripStatus
from app.models.group import Group
from app.models.group_member import GroupMember
from app.models.profile import Profile
from app.models.trip import Trip
from app.schemas.meetup import (
    MeetupCandidateRecommendation,
    MeetupConfirmRequest,
    MeetupConfirmResponse,
    MeetupMemberTravel,
    MeetupRecommendationResponse,
    MemberLocationStatus,
)
from app.services import group_service, live_state_service

logger = logging.getLogger("rally.meetup_recommendation")

MAX_LOCATION_AGE_SECONDS = 120
MAX_ACCURACY_METERS = 150.0
DEFAULT_OSRM_BASE = "https://router.project-osrm.org"
OVERPASS_URL = "https://overpass-api.de/api/interpreter"
NOMINATIM_URL = "https://nominatim.openstreetmap.org/search"

# Category -> (safety_score, accessibility_score)
_CATEGORY_SCORES: Dict[str, Tuple[float, float]] = {
    "cafe": (9.0, 9.0),
    "restaurant": (8.8, 8.8),
    "mall": (9.2, 9.4),
    "fuel": (8.5, 9.5),
    "parking": (8.0, 9.6),
    "park": (8.2, 8.5),
    "bus_station": (7.8, 9.2),
    "library": (9.0, 8.5),
    "marketplace": (8.0, 8.6),
    "community_centre": (8.8, 8.6),
    "plaza": (8.4, 8.8),
    "public_place": (8.0, 8.2),
}


def _parse_recorded_at(raw: Any) -> Optional[datetime]:
    if raw is None:
        return None
    if isinstance(raw, datetime):
        return raw if raw.tzinfo else raw.replace(tzinfo=timezone.utc)
    try:
        dt = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except Exception:
        return None


def _is_valid_coords(lat: Any, lon: Any) -> bool:
    if lat is None or lon is None:
        return False
    try:
        flat, flon = float(lat), float(lon)
    except (TypeError, ValueError):
        return False
    if not (math.isfinite(flat) and math.isfinite(flon)):
        return False
    if flat == 0.0 and flon == 0.0:
        return False
    return -90.0 <= flat <= 90.0 and -180.0 <= flon <= 180.0


async def collect_and_validate_member_locations(
    db: Session,
    redis: Optional[Redis],
    group_id: UUID,
    max_age_seconds: int = MAX_LOCATION_AGE_SECONDS,
    max_accuracy_meters: float = MAX_ACCURACY_METERS,
) -> List[MemberLocationStatus]:
    """Fetch all active group members and validate their latest shared locations."""
    rows = db.execute(
        select(GroupMember, Profile)
        .outerjoin(Profile, GroupMember.user_id == Profile.id)
        .where(GroupMember.group_id == group_id, GroupMember.status == MemberStatus.ACTIVE)
    ).all()

    if not rows:
        return []

    user_ids = [m.user_id for m, _ in rows]

    # Check both group-level live locations and any active trip's live locations
    scope_ids: List[UUID] = [group_id]
    active_trips = db.scalars(
        select(Trip).where(Trip.group_id == group_id, Trip.status == TripStatus.ACTIVE)
    ).all()
    for t in active_trips:
        scope_ids.append(t.id)

    merged_locations: Dict[str, Dict[str, Any]] = {}
    for scope_id in scope_ids:
        locs = await live_state_service.get_live_locations(redis, scope_id, user_ids, db=db)
        for uid_str, loc in locs.items():
            if not _is_valid_coords(loc.get("latitude"), loc.get("longitude")):
                continue
            existing = merged_locations.get(uid_str)
            if existing is None:
                merged_locations[uid_str] = loc
            else:
                new_dt = _parse_recorded_at(loc.get("recorded_at"))
                old_dt = _parse_recorded_at(existing.get("recorded_at"))
                if new_dt and (not old_dt or new_dt > old_dt):
                    merged_locations[uid_str] = loc

    now = datetime.now(timezone.utc)
    statuses: List[MemberLocationStatus] = []

    for member, profile in rows:
        uid_str = str(member.user_id)
        name = (profile.full_name if profile and profile.full_name else None) or f"Member {uid_str[:6]}"
        loc = merged_locations.get(uid_str)

        if not loc or not _is_valid_coords(loc.get("latitude"), loc.get("longitude")):
            statuses.append(
                MemberLocationStatus(
                    user_id=member.user_id,
                    name=name,
                    role=member.role.value,
                    status="MISSING",
                )
            )
            continue

        recorded_dt = _parse_recorded_at(loc.get("recorded_at"))
        age_seconds = max(0.0, (now - recorded_dt).total_seconds()) if recorded_dt else None
        accuracy = float(loc["accuracy"]) if loc.get("accuracy") is not None else None

        if age_seconds is not None and age_seconds > max_age_seconds:
            statuses.append(
                MemberLocationStatus(
                    user_id=member.user_id,
                    name=name,
                    role=member.role.value,
                    status="STALE",
                    latitude=float(loc["latitude"]),
                    longitude=float(loc["longitude"]),
                    accuracy=accuracy,
                    recorded_at=recorded_dt,
                    age_seconds=round(age_seconds, 1),
                )
            )
            continue

        if accuracy is not None and accuracy > max_accuracy_meters:
            statuses.append(
                MemberLocationStatus(
                    user_id=member.user_id,
                    name=name,
                    role=member.role.value,
                    status="INACCURATE",
                    latitude=float(loc["latitude"]),
                    longitude=float(loc["longitude"]),
                    accuracy=accuracy,
                    recorded_at=recorded_dt,
                    age_seconds=round(age_seconds, 1) if age_seconds is not None else None,
                )
            )
            continue

        statuses.append(
            MemberLocationStatus(
                user_id=member.user_id,
                name=name,
                role=member.role.value,
                status="VALID",
                latitude=float(loc["latitude"]),
                longitude=float(loc["longitude"]),
                accuracy=accuracy,
                recorded_at=recorded_dt,
                age_seconds=round(age_seconds, 1) if age_seconds is not None else None,
            )
        )

    return statuses


def geometric_median(points: Sequence[Tuple[float, float]], max_iter: int = 30) -> Tuple[float, float]:
    """Compute the geometric median (Weiszfeld's algorithm) minimizing total distance."""
    if not points:
        raise ValueError("Cannot compute geometric median of empty points")
    if len(points) == 1:
        return points[0]
    curr = group_center(points) or points[0]
    for _ in range(max_iter):
        num_lat = 0.0
        num_lon = 0.0
        denom = 0.0
        for lat, lon in points:
            d = haversine_distance_meters(curr[0], curr[1], lat, lon)
            if d < 1e-3:
                continue
            w = 1.0 / d
            num_lat += w * lat
            num_lon += w * lon
            denom += w
        if denom == 0.0:
            break
        nxt = (num_lat / denom, num_lon / denom)
        if haversine_distance_meters(curr[0], curr[1], nxt[0], nxt[1]) < 5.0:
            return nxt
        curr = nxt
    return curr


async def _query_overpass_pois(
    center_lat: float, center_lon: float, radius_meters: int
) -> List[Dict[str, Any]]:
    query = f"""
    [out:json][timeout:6];
    (
      node["amenity"~"^(cafe|restaurant|fuel|parking|library|marketplace|bus_station|community_centre)$"]["name"](around:{radius_meters},{center_lat},{center_lon});
      way["amenity"~"^(cafe|restaurant|fuel|parking|library|marketplace|bus_station|community_centre)$"]["name"](around:{radius_meters},{center_lat},{center_lon});
      node["leisure"="park"]["name"](around:{radius_meters},{center_lat},{center_lon});
      node["shop"="mall"]["name"](around:{radius_meters},{center_lat},{center_lon});
      way["shop"="mall"]["name"](around:{radius_meters},{center_lat},{center_lon});
    );
    out center 18;
    """
    try:
        async with httpx.AsyncClient(timeout=7.0) as client:
            resp = await client.post(OVERPASS_URL, data={"data": query})
            if resp.status_code != 200:
                return []
            elements = resp.json().get("elements", [])
    except Exception as exc:
        logger.warning("Overpass POI query failed: %s", exc)
        return []

    candidates: List[Dict[str, Any]] = []
    seen_names: set[str] = set()
    for el in elements:
        tags = el.get("tags") or {}
        name = (tags.get("name") or "").strip()
        if not name or name.lower() in seen_names:
            continue
        lat = el.get("lat") or (el.get("center") or {}).get("lat")
        lon = el.get("lon") or (el.get("center") or {}).get("lon")
        if not _is_valid_coords(lat, lon):
            continue

        category = tags.get("amenity") or tags.get("shop") or tags.get("leisure") or "public_place"
        safety, accessibility = _CATEGORY_SCORES.get(category, _CATEGORY_SCORES["public_place"])

        addr_parts = [
            tags.get("addr:housenumber"),
            tags.get("addr:street"),
            tags.get("addr:suburb") or tags.get("addr:neighbourhood"),
            tags.get("addr:city"),
        ]
        address = ", ".join(p for p in addr_parts if p) or tags.get("addr:full") or f"Near {center_lat:.4f}, {center_lon:.4f}"
        landmark = tags.get("addr:street") or tags.get("operator") or category.replace("_", " ").title()

        seen_names.add(name.lower())
        candidates.append(
            {
                "id": f"osm-{el.get('type', 'n')}-{el.get('id')}",
                "name": name,
                "address": address,
                "landmark": landmark,
                "category": category,
                "latitude": float(lat),
                "longitude": float(lon),
                "safety_score": safety,
                "accessibility_score": accessibility,
            }
        )
    return candidates


async def _query_nominatim_pois(center_lat: float, center_lon: float) -> List[Dict[str, Any]]:
    """Fallback POI search via Nominatim when Overpass returns too few places."""
    candidates: List[Dict[str, Any]] = []
    seen: set[str] = set()
    delta = 0.04  # ~4.4km box
    viewbox = f"{center_lon - delta},{center_lat + delta},{center_lon + delta},{center_lat - delta}"
    headers = {"User-Agent": "RALLY-App/1.0", "Accept-Language": "en"}

    try:
        async with httpx.AsyncClient(timeout=6.0, headers=headers) as client:
            for term in ("cafe", "park", "station"):
                resp = await client.get(
                    NOMINATIM_URL,
                    params={
                        "q": term,
                        "format": "json",
                        "bounded": 1,
                        "viewbox": viewbox,
                        "limit": 5,
                    },
                )
                if resp.status_code != 200:
                    continue
                for item in resp.json():
                    display = item.get("display_name") or ""
                    short_name = display.split(",")[0].strip()
                    if not short_name or short_name.lower() in seen:
                        continue
                    lat, lon = item.get("lat"), item.get("lon")
                    if not _is_valid_coords(lat, lon):
                        continue
                    seen.add(short_name.lower())
                    safety, accessibility = _CATEGORY_SCORES.get(term, (8.0, 8.2))
                    candidates.append(
                        {
                            "id": f"nom-{item.get('place_id')}",
                            "name": short_name,
                            "address": display,
                            "landmark": term.title(),
                            "category": term,
                            "latitude": float(lat),
                            "longitude": float(lon),
                            "safety_score": safety,
                            "accessibility_score": accessibility,
                        }
                    )
    except Exception as exc:
        logger.warning("Nominatim POI fallback failed: %s", exc)
    return candidates


async def generate_candidate_places(member_coords: Sequence[Tuple[float, float]]) -> List[Dict[str, Any]]:
    """Discover real, accessible public meetup places near the group's geometric median."""
    if not member_coords:
        return []
    center_lat, center_lon = geometric_median(member_coords)
    candidates = await _query_overpass_pois(center_lat, center_lon, radius_meters=3000)
    if len(candidates) < 3:
        wider = await _query_overpass_pois(center_lat, center_lon, radius_meters=6000)
        seen = {c["name"].lower() for c in candidates}
        for c in wider:
            if c["name"].lower() not in seen:
                candidates.append(c)
                seen.add(c["name"].lower())
    if len(candidates) < 3:
        nom = await _query_nominatim_pois(center_lat, center_lon)
        seen = {c["name"].lower() for c in candidates}
        for c in nom:
            if c["name"].lower() not in seen:
                candidates.append(c)
                seen.add(c["name"].lower())
    return candidates[:12]


async def _compute_osrm_matrix(
    origins: Sequence[Tuple[float, float]],
    destinations: Sequence[Tuple[float, float]],
) -> Optional[Tuple[List[List[Optional[float]]], List[List[Optional[float]]]]]:
    """Call OSRM /table/v1/driving to get (durations, distances) matrix."""
    if not origins or not destinations:
        return None
    osrm_base = (settings.OSRM_URL or DEFAULT_OSRM_BASE).rstrip("/")
    all_pts = list(origins) + list(destinations)
    coord_str = ";".join(f"{lon},{lat}" for lat, lon in all_pts)
    sources_idx = ";".join(str(i) for i in range(len(origins)))
    dest_idx = ";".join(str(len(origins) + j) for j in range(len(destinations)))
    url = f"{osrm_base}/table/v1/driving/{coord_str}"
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            resp = await client.get(
                url,
                params={
                    "sources": sources_idx,
                    "destinations": dest_idx,
                    "annotations": "duration,distance",
                },
            )
            if resp.status_code != 200:
                return None
            data = resp.json()
            if data.get("code") != "Ok":
                return None
            return data.get("durations"), data.get("distances")
    except Exception as exc:
        logger.warning("OSRM table request failed, using haversine fallback: %s", exc)
        return None


async def score_and_rank_candidates(
    candidates: List[Dict[str, Any]],
    valid_members: List[MemberLocationStatus],
) -> List[MeetupCandidateRecommendation]:
    """Compute road distance & ETA for each member, rank candidates, and attach AI explanations."""
    if not candidates or not valid_members:
        return []

    origins = [(m.latitude, m.longitude) for m in valid_members if m.latitude is not None and m.longitude is not None]
    destinations = [(c["latitude"], c["longitude"]) for c in candidates]
    matrix = await _compute_osrm_matrix(origins, destinations)
    durations_mat = matrix[0] if matrix and matrix[0] else None
    distances_mat = matrix[1] if matrix and matrix[1] else None

    raw_scored: List[Dict[str, Any]] = []
    for c_idx, cand in enumerate(candidates):
        member_travel: List[MeetupMemberTravel] = []
        total_time = 0.0
        max_time = 0.0
        total_dist = 0.0

        for m_idx, member in enumerate(valid_members):
            osrm_dur = (
                durations_mat[m_idx][c_idx]
                if durations_mat and m_idx < len(durations_mat) and c_idx < len(durations_mat[m_idx])
                else None
            )
            osrm_dist = (
                distances_mat[m_idx][c_idx]
                if distances_mat and m_idx < len(distances_mat) and c_idx < len(distances_mat[m_idx])
                else None
            )

            if osrm_dur is not None and osrm_dist is not None:
                dist_m = float(osrm_dist)
                dur_s = float(osrm_dur)
                source = "osrm"
            else:
                straight_m = haversine_distance_meters(
                    member.latitude, member.longitude, cand["latitude"], cand["longitude"]
                )
                dist_m = straight_m * 1.3  # urban road tortuosity estimate
                dur_s = dist_m / 11.1  # ~40 km/h urban driving average
                source = "estimated"

            total_time += dur_s
            total_dist += dist_m
            max_time = max(max_time, dur_s)
            member_travel.append(
                MeetupMemberTravel(
                    user_id=member.user_id,
                    name=member.name,
                    distance_meters=round(dist_m, 1),
                    duration_seconds=round(dur_s, 1),
                    route_source=source,
                )
            )

        raw_scored.append(
            {
                "cand": cand,
                "member_travel": member_travel,
                "total_time": total_time,
                "max_time": max_time,
                "total_dist": total_dist,
            }
        )

    max_total_time = max((r["total_time"] for r in raw_scored), default=1.0) or 1.0
    max_indiv_time = max((r["max_time"] for r in raw_scored), default=1.0) or 1.0

    results: List[Tuple[float, Dict[str, Any]]] = []
    for item in raw_scored:
        cand = item["cand"]
        norm_total = item["total_time"] / max_total_time
        norm_max = item["max_time"] / max_indiv_time
        norm_access = (10.0 - cand["accessibility_score"]) / 10.0
        norm_safety = (10.0 - cand["safety_score"]) / 10.0

        # Weighted penalty (lower = better)
        cost = (norm_total * 0.40) + (norm_max * 0.30) + (norm_access * 0.15) + (norm_safety * 0.15)
        suitability = round(max(1.0, min(100.0, (1.0 - cost) * 100.0)), 1)
        results.append((cost, {**item, "suitability": suitability}))

    results.sort(key=lambda x: x[0])
    top_three = results[:3]

    recommendations: List[MeetupCandidateRecommendation] = []
    for idx, (_cost, item) in enumerate(top_three):
        cand = item["cand"]
        is_best = idx == 0
        explanation = explain_meetup_candidate(
            place_name=cand["name"],
            category=cand["category"],
            address=cand["address"],
            member_travel=item["member_travel"],
            total_travel_time_seconds=item["total_time"],
            max_travel_time_seconds=item["max_time"],
            safety_score=cand["safety_score"],
            accessibility_score=cand["accessibility_score"],
            is_best=is_best,
        )
        recommendations.append(
            MeetupCandidateRecommendation(
                id=cand["id"],
                name=cand["name"],
                address=cand["address"],
                landmark=cand.get("landmark"),
                category=cand["category"],
                latitude=cand["latitude"],
                longitude=cand["longitude"],
                safety_score=cand["safety_score"],
                accessibility_score=cand["accessibility_score"],
                suitability_score=item["suitability"],
                is_best=is_best,
                total_travel_time_seconds=round(item["total_time"], 1),
                max_travel_time_seconds=round(item["max_time"], 1),
                total_distance_meters=round(item["total_dist"], 1),
                member_travel=item["member_travel"],
                ai_explanation=explanation,
            )
        )

    return recommendations


async def recommend_meetup(
    db: Session,
    redis: Optional[Redis],
    group_id: UUID,
) -> MeetupRecommendationResponse:
    """Full pipeline: collect & validate all member locations -> generate POIs -> route & rank -> AI explain."""
    now = datetime.now(timezone.utc)
    member_statuses = await collect_and_validate_member_locations(db, redis, group_id)
    missing = [m for m in member_statuses if m.status != "VALID"]
    ready_count = len(member_statuses) - len(missing)

    if not member_statuses:
        return MeetupRecommendationResponse(
            status="WAITING_FOR_LOCATIONS",
            group_id=group_id,
            total_active_members=0,
            ready_members_count=0,
            missing_members_count=0,
            missing_members=[],
            member_locations=[],
            recommendations=[],
            message="No active members found in this group.",
            generated_at=now,
        )

    if missing:
        return MeetupRecommendationResponse(
            status="WAITING_FOR_LOCATIONS",
            group_id=group_id,
            total_active_members=len(member_statuses),
            ready_members_count=ready_count,
            missing_members_count=len(missing),
            missing_members=missing,
            member_locations=member_statuses,
            recommendations=[],
            message=f"Waiting for {len(missing)} group member{'s' if len(missing) != 1 else ''} to share a valid, recent location.",
            generated_at=now,
        )

    coords = [(m.latitude, m.longitude) for m in member_statuses if m.latitude is not None and m.longitude is not None]
    candidates = await generate_candidate_places(coords)
    if not candidates:
        return MeetupRecommendationResponse(
            status="NO_SUITABLE_LOCATION",
            group_id=group_id,
            total_active_members=len(member_statuses),
            ready_members_count=ready_count,
            missing_members_count=0,
            missing_members=[],
            member_locations=member_statuses,
            recommendations=[],
            message="No suitable public meetup places were found nearby. You can manually select a meetup point on the map.",
            generated_at=now,
        )

    ranked = await score_and_rank_candidates(candidates, member_statuses)
    return MeetupRecommendationResponse(
        status="READY",
        group_id=group_id,
        total_active_members=len(member_statuses),
        ready_members_count=ready_count,
        missing_members_count=0,
        missing_members=[],
        member_locations=member_statuses,
        recommendations=ranked,
        message=f"Found top {len(ranked)} meetup recommendations balanced for all {len(member_statuses)} members.",
        generated_at=now,
    )


async def confirm_meetup(
    db: Session,
    redis: Optional[Redis],
    group_id: UUID,
    leader_id: UUID,
    payload: MeetupConfirmRequest,
) -> MeetupConfirmResponse:
    """Confirm and persist the meetup point for the group (+ optional trip) and broadcast in real time."""
    group = db.scalars(select(Group).where(Group.id == group_id)).first()
    if not group:
        from fastapi import HTTPException, status
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Group not found.")

    # Duplicate confirmation guard (idempotent if exact same meetup is already active)
    already_confirmed = False
    if group.meetup_name == payload.name and group.session_status == SessionStatus.MEETUP:
        already_confirmed = True

    updated_group = group_service.set_meetup_location(
        db,
        group_id,
        leader_id,
        payload.name,
        payload.latitude,
        payload.longitude,
    )

    meetup_id: Optional[UUID] = None
    try:
        from app.models.meetup import Meetup
        with db.begin_nested():
            db_meetup = Meetup(
                group_id=group_id,
                creator_id=leader_id,
                name=payload.name,
                address=payload.address,
                latitude=payload.latitude,
                longitude=payload.longitude,
                confirmed=True,
            )
            db.add(db_meetup)
            db.flush()
            meetup_id = db_meetup.id
        db.commit()
    except Exception:
        # Gracefully continue if meetups table migration isn't present in this environment
        pass

    # Associate with provided or active trip if any
    trip_id = payload.trip_id
    if trip_id is None:
        active_trip = db.scalars(
            select(Trip).where(Trip.group_id == group_id, Trip.status.in_([TripStatus.ACTIVE, TripStatus.CREATED]))
        ).first()
        if active_trip:
            trip_id = active_trip.id

    # Broadcast meetup_updated to both group channel and active trip channel
    try:
        from app.websocket.manager import publish_event
        from app.websocket.schemas import build_meetup_updated

        event = build_meetup_updated(
            group_id=group_id,
            meetup_name=payload.name,
            latitude=payload.latitude,
            longitude=payload.longitude,
        )
        await publish_event(redis, f"group:{group_id}", event)
        if trip_id is not None:
            await publish_event(redis, str(trip_id), event)
    except Exception as exc:
        logger.warning("Failed to broadcast meetup_updated for group %s: %s", group_id, exc)

    return MeetupConfirmResponse(
        meetup_id=meetup_id,
        group_id=group_id,
        trip_id=trip_id,
        meetup_name=updated_group.meetup_name or payload.name,
        address=payload.address,
        latitude=payload.latitude,
        longitude=payload.longitude,
        confirmed=True,
        already_confirmed=already_confirmed,
        session_status=(updated_group.session_status.value if updated_group.session_status else "MEETUP"),
    )
