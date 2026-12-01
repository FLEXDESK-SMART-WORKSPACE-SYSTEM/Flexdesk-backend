import re
from datetime import date, datetime, timedelta, time

from sqlalchemy import and_, or_, select
from sqlalchemy.orm import Session

from .models import Bay, Booking, Location, Preference, Workspace
from .schemas import WorkspaceSearch


def available_workspaces(db: Session, criteria: WorkspaceSearch) -> list[Workspace]:
    query = select(Workspace).where(Workspace.status == "available", Workspace.capacity >= criteria.capacity)
    if criteria.workspace_type:
        query = query.where(Workspace.workspace_type == criteria.workspace_type.lower())
    if criteria.location_id or criteria.floor_id or criteria.bay_id:
        query = query.join(Workspace.bay)
    candidates = list(db.scalars(query).unique())
    if criteria.location_id:
        candidates = [workspace for workspace in candidates if workspace.bay.floor.location_id == criteria.location_id]
    if criteria.floor_id:
        candidates = [workspace for workspace in candidates if workspace.bay.floor_id == criteria.floor_id]
    if criteria.bay_id:
        candidates = [workspace for workspace in candidates if workspace.bay_id == criteria.bay_id]
    facility_map = {"monitor": "has_monitor", "power": "has_power", "window": "has_window", "quiet": "is_quiet"}
    candidates = [workspace for workspace in candidates if all(getattr(workspace, facility_map[facility], False) for facility in criteria.required_facilities if facility in facility_map)]
    conflicts = db.scalars(select(Booking).where(Booking.booking_date == criteria.booking_date, Booking.status == "confirmed", Booking.start_time < criteria.end_time, Booking.end_time > criteria.start_time)).all()
    busy_ids = {booking.workspace_id for booking in conflicts}
    return [workspace for workspace in candidates if workspace.id not in busy_ids]


FACILITY_ATTRIBUTES = {
    "monitor": "has_monitor",
    "power": "has_power",
    "window": "has_window",
    "quiet": "is_quiet",
}


def workspace_recommendation(workspace: Workspace, criteria: WorkspaceSearch, preference: Preference | None, historical_counts: dict[int, int] | None = None) -> tuple[int, list[str]]:
    """Score a workspace and explain the strongest reasons for the match."""
    historical_counts = historical_counts or {}
    score = 20
    reasons = ["Available for the selected time"]

    if criteria.workspace_type and workspace.workspace_type == criteria.workspace_type.lower():
        score += 25
        workspace_label = workspace.workspace_type.value if hasattr(workspace.workspace_type, "value") else str(workspace.workspace_type)
        reasons.append(f"Matches the requested {workspace_label}")
    if workspace.capacity >= criteria.capacity:
        score += 8
        if workspace.capacity == criteria.capacity:
            score += 5
            reasons.append("Fits the requested capacity exactly")

    requested_facilities = {facility.lower() for facility in criteria.required_facilities}
    matched_facilities = [
        facility for facility in requested_facilities
        if getattr(workspace, FACILITY_ATTRIBUTES[facility], False)
    ] if all(facility in FACILITY_ATTRIBUTES for facility in requested_facilities) else []
    if matched_facilities:
        score += min(24, len(matched_facilities) * 8)
        reasons.append("Includes requested " + ", ".join(sorted(matched_facilities)))

    if preference:
        if preference.preferred_type and preference.preferred_type.lower() == str(workspace.workspace_type).lower():
            score += 15
            reasons.append("Matches your preferred workspace type")
        if preference.quiet_preference and workspace.is_quiet:
            score += 8
            reasons.append("Matches your quiet preference")

        saved_facilities = {
            facility.strip().lower()
            for facility in (preference.preferred_facilities or "").split(",")
            if facility.strip()
        }
        saved_matches = [
            facility for facility in saved_facilities
            if facility in FACILITY_ATTRIBUTES
            and getattr(workspace, FACILITY_ATTRIBUTES[facility], False)
        ]
        if saved_matches:
            score += min(12, len(saved_matches) * 4)
            reasons.append("Matches saved preferences")

        location_name = getattr(getattr(getattr(workspace, "bay", None), "floor", None), "location", None)
        location_name = getattr(location_name, "name", None)
        if preference.preferred_location and location_name and preference.preferred_location.lower() == location_name.lower():
            score += 10
            reasons.append("Matches your preferred location")

    historical = historical_counts.get(workspace.id, 0)
    if historical:
        affinity = min(10, historical)
        score += affinity
        reasons.append("Frequently booked by you")

    return min(100, score), reasons[:3]


def score_workspace(workspace: Workspace, criteria: WorkspaceSearch, preference: Preference | None) -> int:
    score, _ = workspace_recommendation(workspace, criteria, preference)
    return score


def assistant_query_has_time(query: str) -> bool:
    normalized = " " + re.sub(r"[^a-z0-9:]+", " ", query.lower()).strip() + " "
    return bool(
        re.search(r"\b(?:[01]?\d|2[0-3]):[0-5]\d\b", query)
        or re.search(r"\b(?:1[0-2]|0?[1-9])\s*(?:am|pm)\b", normalized)
    )


def parse_assistant_query(db: Session, query: str) -> WorkspaceSearch:
    """Parse common workspace booking language into structured search criteria."""
    normalized = " " + re.sub(r"[^a-z0-9]+", " ", query.lower()).strip() + " "

    requested_date = date.today()
    if " tomorrow " in normalized:
        requested_date = date.today() + timedelta(days=1)
    elif " today " in normalized:
        requested_date = date.today()
    else:
        weekdays = {name: index for index, name in enumerate(("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"))}
        for weekday_name, weekday_index in weekdays.items():
            if f" {weekday_name} " in normalized:
                today = date.today()
                requested_date = today + timedelta(days=(weekday_index - today.weekday()) % 7)
                if requested_date == today:
                    requested_date += timedelta(days=7)
                break
    iso_match = re.search(r"\b(20\d{2})-(\d{2})-(\d{2})\b", query)
    if iso_match:
        try:
            requested_date = date.fromisoformat("-".join(iso_match.groups()))
        except ValueError:
            pass

    time_matches = re.findall(r"\b([01]?\d|2[0-3]):([0-5]\d)\b", query)
    meridiem_matches = re.findall(r"\b(1[0-2]|0?[1-9])\s*(am|pm)\b", normalized)
    start_time = time(9, 0)
    end_time = time(17, 0)
    if time_matches:
        start_time = time(int(time_matches[0][0]), int(time_matches[0][1]))
        if len(time_matches) > 1:
            end_time = time(int(time_matches[1][0]), int(time_matches[1][1]))
        elif "hour" in normalized:
            end_time = time(min(23, start_time.hour + 2), start_time.minute)
    elif meridiem_matches:
        hour = int(meridiem_matches[0][0])
        if meridiem_matches[0][1] == "pm" and hour != 12:
            hour += 12
        if meridiem_matches[0][1] == "am" and hour == 12:
            hour = 0
        start_time = time(hour, 0)
        if len(meridiem_matches) > 1:
            end_hour = int(meridiem_matches[1][0])
            if meridiem_matches[1][1] == "pm" and end_hour != 12:
                end_hour += 12
            if meridiem_matches[1][1] == "am" and end_hour == 12:
                end_hour = 0
            end_time = time(end_hour, 0)
        else:
            end_time = time(min(23, start_time.hour + 2), 0)

    workspace_type = None
    for kind in ("meeting room", "focus room", "hot desk", "desk"):
        if f" {kind} " in normalized:
            workspace_type = kind
            break

    facility_aliases = {
        "monitor": ("monitor", "screen", "display"),
        "power": ("power", "plug", "socket"),
        "window": ("window", "natural light", "daylight"),
        "quiet": ("quiet", "silent", "focus", "peaceful"),
    }
    facilities = []
    for facility, aliases in facility_aliases.items():
        if any(f" {alias} " in normalized for alias in aliases):
            facilities.append(facility)

    capacity_match = re.search(r"(?:for\s+(\d{1,3})\s+(?:people|persons|seats)|group\s+(?:of\s+)?(\d{1,3})|(?:people|capacity)\s+(\d{1,3}))", normalized)
    if not capacity_match:
        capacity_match = re.search(r"\bfor\s+(\d{1,3})\b", normalized)
        if capacity_match:
            following = normalized[capacity_match.end():]
            if following.strip().startswith("hours"):
                capacity_match = None
    capacity = int(next((value for value in capacity_match.groups() if value), 1)) if capacity_match else 1

    location_match = None
    location_id = None
    all_locations = db.scalars(select(Location).order_by(Location.name)).all()
    for location in all_locations:
        compact = re.sub(r"[^a-z0-9]+", " ", location.name.lower()).strip()
        if compact and f" {compact} " in normalized:
            location_match = location
            break

    floor_match = None
    floor_id = None
    bay_id = None
    if location_match:
        location_id = location_match.id
        for floor in location_match.floors:
            compact = re.sub(r"[^a-z0-9]+", " ", floor.name.lower()).strip()
            if compact and f" {compact} " in normalized:
                floor_match = floor
                floor_id = floor.id
                break
    if floor_match:
        for bay in floor_match.bays:
            compact = re.sub(r"[^a-z0-9]+", " ", bay.name.lower()).strip()
            if compact and f" {compact} " in normalized:
                bay_id = bay.id
                break

    return WorkspaceSearch(
        booking_date=requested_date,
        start_time=start_time,
        end_time=end_time,
        location_id=location_id,
        floor_id=floor_id,
        bay_id=bay_id,
        workspace_type=workspace_type,
        capacity=capacity,
        required_facilities=facilities,
    )
