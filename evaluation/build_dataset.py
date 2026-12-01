"""Build a pseudonymized, time-split evaluation artifact from approved PostgreSQL bookings."""

import argparse
import hashlib
import hmac
import json
import os
import sys
from collections import Counter, defaultdict
from datetime import date, timedelta
from pathlib import Path


BACKEND_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND_ROOT))

from dotenv import load_dotenv

load_dotenv(BACKEND_ROOT / ".env")


def pseudonymize(key: bytes, kind: str, value: object) -> str:
    message = f"flexdesk-evaluation:{kind}:{value}".encode("utf-8")
    return hmac.new(key, message, hashlib.sha256).hexdigest()[:24]


def build_artifact(
    rows: list[tuple[int, date, int, str, int]],
    *,
    cutoff: date,
    start_date: date,
    end_date: date,
    pseudonym_key: bytes,
    workspace_types: list[str] | None = None,
    minimum_train_events: int = 3,
    minimum_recommendation_users: int = 30,
    minimum_holdout_dates: int = 28,
) -> dict:
    if start_date >= cutoff or cutoff > end_date:
        raise ValueError("The date range must satisfy start_date < cutoff <= end_date.")
    if minimum_train_events < 1:
        raise ValueError("minimum_train_events must be at least one.")
    if len(pseudonym_key) < 32:
        raise ValueError("The pseudonymization key must contain at least 32 bytes.")

    ordered_rows = sorted(rows, key=lambda row: (row[1], row[0], row[4]))
    if not ordered_rows:
        raise ValueError("No confirmed booking rows were found in the selected window.")
    if any(not start_date <= row[1] <= end_date for row in ordered_rows):
        raise ValueError("Every booking row must fall inside the requested date range.")

    grouped_by_user: dict[int, list[tuple[int, date, int, str, int]]] = defaultdict(list)
    daily_demand: Counter[tuple[date, str]] = Counter()
    for row in ordered_rows:
        user_id, booking_date, workspace_id, workspace_type, _ = row
        grouped_by_user[user_id].append(row)
        daily_demand[(booking_date, workspace_type)] += 1

    recommendation_cases = []
    for user_id, history in sorted(grouped_by_user.items()):
        training = [row for row in history if row[1] < cutoff]
        held_out = next((row for row in history if row[1] >= cutoff), None)
        if len(training) < minimum_train_events or held_out is None:
            continue

        training_counts = Counter(row[2] for row in training)
        recommendation_cases.append({
            "user_key": pseudonymize(pseudonym_key, "user", user_id),
            "training_event_count": len(training),
            "training_workspace_counts": {
                pseudonymize(pseudonym_key, "workspace", workspace_id): count
                for workspace_id, count in sorted(training_counts.items())
            },
            "holdout_date": held_out[1].isoformat(),
            "held_out_workspace_key": pseudonymize(
                pseudonym_key, "workspace", held_out[2]
            ),
            "held_out_workspace_type": held_out[3],
        })

    training_dates = []
    holdout_dates = []
    current_date = start_date
    while current_date <= end_date:
        target = training_dates if current_date < cutoff else holdout_dates
        target.append(current_date)
        current_date += timedelta(days=1)
    demand_types = sorted(set(workspace_types or []) | {row[3] for row in ordered_rows})
    eligible = (
        len(recommendation_cases) >= minimum_recommendation_users
        and len(holdout_dates) >= minimum_holdout_dates
    )
    warnings = []
    if len(recommendation_cases) < minimum_recommendation_users:
        warnings.append(
            f"Only {len(recommendation_cases)} eligible users; "
            f"{minimum_recommendation_users} required by this protocol."
        )
    if len(holdout_dates) < minimum_holdout_dates:
        warnings.append(
            f"Only {len(holdout_dates)} holdout dates; "
            f"{minimum_holdout_dates} required by this protocol."
        )

    return {
        "schema_version": "1.0",
        "provenance": "authorized_real_confirmed_booking_records",
        "synthetic_data_included": False,
        "evaluation_ready": eligible,
        "protocol": {
            "task": "temporal workspace-affinity and daily-demand baseline evaluation",
            "cutoff_date": cutoff.isoformat(),
            "start_date": start_date.isoformat(),
            "end_date": end_date.isoformat(),
            "training_period": "booking_date < cutoff_date",
            "holdout_period": "booking_date >= cutoff_date",
            "recommendation_case": (
                "Per user, rank previously booked workspaces by training-period "
                "frequency and test the first holdout booking."
            ),
            "minimum_train_events_per_user": minimum_train_events,
            "minimum_recommendation_users": minimum_recommendation_users,
            "minimum_holdout_dates": minimum_holdout_dates,
            "pseudonymization": "HMAC-SHA256 user/workspace keys; key is never written to artifact",
            "limitations": (
                "This is an offline booking-history benchmark, not a usability study, "
                "sensor occupancy feed, or proof of production accuracy."
            ),
        },
        "coverage": {
            "confirmed_booking_events": len(ordered_rows),
            "distinct_users_in_window": len(grouped_by_user),
            "eligible_recommendation_users": len(recommendation_cases),
            "training_calendar_dates": len(training_dates),
            "holdout_calendar_dates": len(holdout_dates),
            "training_event_count": sum(
                row[1] < cutoff for row in ordered_rows
            ),
            "holdout_event_count": sum(
                row[1] >= cutoff for row in ordered_rows
            ),
            "evaluation_ready": eligible,
            "warnings": warnings,
        },
        "daily_demand_counts": [
            {
                "date": booking_date.isoformat(),
                "workspace_type": workspace_type,
                "confirmed_bookings": daily_demand[(booking_date, workspace_type)],
                "split": "training" if booking_date < cutoff else "holdout",
            }
            for booking_date in (
                start_date + timedelta(days=offset)
                for offset in range((end_date - start_date).days + 1)
            )
            for workspace_type in demand_types
        ],
        "recommendation_cases": recommendation_cases,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cutoff", required=True, type=date.fromisoformat)
    parser.add_argument("--start", required=True, type=date.fromisoformat)
    parser.add_argument("--end", type=date.fromisoformat, default=date.today())
    parser.add_argument(
        "--output",
        type=Path,
        default=BACKEND_ROOT / "evaluation" / "datasets" / "bookings-evaluation.json",
    )
    parser.add_argument("--minimum-train-events", type=int, default=3)
    parser.add_argument("--minimum-users", type=int, default=30)
    parser.add_argument("--minimum-holdout-dates", type=int, default=28)
    parser.add_argument(
        "--confirm-authorized-real-data",
        action="store_true",
        help="Confirm the source data is real, authorized for research/evaluation, and approved for this export.",
    )
    parser.add_argument(
        "--overwrite",
        action="store_true",
        help="Replace an existing output file after all validation succeeds.",
    )
    args = parser.parse_args()

    if not args.confirm_authorized_real_data:
        parser.error(
            "refusing to export data without --confirm-authorized-real-data; "
            "synthetic or unapproved data is not a proper evaluation dataset"
        )
    if args.output.exists() and not args.overwrite:
        parser.error(f"{args.output} already exists; choose another path or pass --overwrite")

    database_url = os.getenv("DATABASE_URL", "")
    if not database_url.startswith(("postgresql://", "postgresql+")):
        parser.error("evaluation export requires a PostgreSQL DATABASE_URL")
    pseudonym_secret = os.getenv("FLEXDESK_EVAL_PSEUDONYM_KEY", "").encode("utf-8")
    if len(pseudonym_secret) < 32:
        parser.error("FLEXDESK_EVAL_PSEUDONYM_KEY must be configured with at least 32 characters")

    from sqlalchemy import select

    from app.db import SessionLocal
    from app.models import Booking, Workspace

    with SessionLocal() as db:
        rows = db.execute(
            select(
                Booking.user_id,
                Booking.booking_date,
                Booking.workspace_id,
                Workspace.workspace_type,
                Booking.id,
            )
            .join(Workspace, Booking.workspace_id == Workspace.id)
            .where(
                Booking.status == "confirmed",
                Booking.booking_date >= args.start,
                Booking.booking_date <= args.end,
            )
            .order_by(Booking.booking_date, Booking.user_id, Booking.id)
        ).all()
        workspace_type_rows = db.execute(
            select(Workspace.workspace_type).distinct()
        ).scalars().all()

    artifact = build_artifact(
        [
            (
                user_id,
                booking_date,
                workspace_id,
                getattr(workspace_type, "value", str(workspace_type)),
                booking_id,
            )
            for user_id, booking_date, workspace_id, workspace_type, booking_id in rows
        ],
        cutoff=args.cutoff,
        start_date=args.start,
        end_date=args.end,
        pseudonym_key=pseudonym_secret,
        workspace_types=[
            getattr(workspace_type, "value", str(workspace_type))
            for workspace_type in workspace_type_rows
        ],
        minimum_train_events=args.minimum_train_events,
        minimum_recommendation_users=args.minimum_users,
        minimum_holdout_dates=args.minimum_holdout_dates,
    )

    content = json.dumps(artifact, indent=2, sort_keys=True) + "\n"
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(content, encoding="utf-8")
    print(json.dumps({
        "output": str(args.output),
        "sha256": hashlib.sha256(content.encode("utf-8")).hexdigest(),
        "coverage": artifact["coverage"],
    }, indent=2))
    if not artifact["evaluation_ready"]:
        raise SystemExit(2)


if __name__ == "__main__":
    main()
