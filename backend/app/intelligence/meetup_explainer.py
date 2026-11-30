"""AI Intelligent Layer explainer for group meetup recommendations.

Uses the deterministic geospatial, routing, and POI metrics already computed
by the recommendation engine to produce clear, grounded explanations — never
relying on an LLM to compute coordinates, distances, or invent places.
"""

from typing import List

from app.schemas.meetup import MeetupMemberTravel


def _format_duration(seconds: float) -> str:
    mins = max(1, round(seconds / 60))
    if mins < 60:
        return f"{mins} min"
    hours = mins // 60
    rem = mins % 60
    return f"{hours}h {rem}m" if rem else f"{hours}h"


def _format_distance(meters: float) -> str:
    if meters < 1000:
        return f"{round(meters)} m"
    return f"{meters / 1000:.1f} km"


def explain_meetup_candidate(
    *,
    place_name: str,
    category: str,
    address: str,
    member_travel: List[MeetupMemberTravel],
    total_travel_time_seconds: float,
    max_travel_time_seconds: float,
    safety_score: float,
    accessibility_score: float,
    is_best: bool,
) -> str:
    """Generate a grounded AI intelligence explanation for a candidate meetup point."""
    member_count = len(member_travel)
    avg_time = total_travel_time_seconds / member_count if member_count else 0.0
    min_time = min((m.duration_seconds for m in member_travel), default=0.0)
    spread_seconds = max(0.0, max_travel_time_seconds - min_time)

    category_label = category.replace("_", " ").strip() or "public location"
    reasons: List[str] = []

    if is_best:
        reasons.append(
            f"Best overall balance for all {member_count} active members"
            if member_count > 1
            else "Best accessible public meetup point near you"
        )
    else:
        reasons.append(f"Strong {category_label} alternative at {address}")

    if member_count > 1:
        reasons.append(
            f"average travel time is {_format_duration(avg_time)} with a maximum wait of "
            f"{_format_duration(max_travel_time_seconds)} (travel spread {_format_duration(spread_seconds)})"
        )
    elif member_travel:
        m = member_travel[0]
        reasons.append(
            f"{_format_distance(m.distance_meters)} away (~{_format_duration(m.duration_seconds)} drive)"
        )

    if safety_score >= 8.0 and accessibility_score >= 8.0:
        reasons.append(
            f"high public safety ({safety_score:.1f}/10) and easy road/parking access ({accessibility_score:.1f}/10)"
        )
    elif accessibility_score >= 7.5:
        reasons.append(f"good road accessibility ({accessibility_score:.1f}/10)")
    elif safety_score >= 7.5:
        reasons.append(f"well-established public venue (safety {safety_score:.1f}/10)")

    return ". ".join(reasons) + "."

