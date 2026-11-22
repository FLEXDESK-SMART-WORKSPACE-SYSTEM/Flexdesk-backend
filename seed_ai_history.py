from datetime import date, time, timedelta

from sqlalchemy import select

from app.db import SessionLocal
from app.models import Booking, User, Workspace


def seed_representative_history() -> dict:
    today = date.today()
    with SessionLocal() as db:
        users = db.scalars(select(User).where(User.role == "employee")).all()
        workspaces = db.scalars(select(Workspace).where(Workspace.status == "available")).all()

        if not users:
            users = []
            for index in range(1, 9):
                users.append(User(
                    username=f"ai{index:03d}",
                    name=f"AI Validation Employee {index}",
                    department="Validation",
                    role="employee",
                ))
            db.add_all(users)
            db.flush()

        if not workspaces:
            return {"created": 0, "message": "Seed locations and workspaces before AI history."}

        active_dates = [today - timedelta(days=offset) for offset in range(119, -1, -1)]
        weekday_multipliers = {0: 5, 1: 6, 2: 7, 3: 6, 4: 4, 5: 1, 6: 1}
        created = 0

        for day_index, booking_date in enumerate(active_dates):
            if booking_date > today:
                continue
            target_count = weekday_multipliers[booking_date.weekday()] + (day_index % 3)
            for booking_index in range(target_count):
                user = users[(day_index + booking_index) % len(users)]
                workspace = workspaces[(day_index * 7 + booking_index * 11) % len(workspaces)]
                start = time(9 + (booking_index % 3), 0)
                end = time(start.hour + 2, 0)

                existing = db.scalar(select(Booking).where(
                    Booking.workspace_id == workspace.id,
                    Booking.booking_date == booking_date,
                    Booking.start_time == start,
                    Booking.end_time == end,
                ))
                if existing:
                    continue

                db.add(Booking(
                    user_id=user.id,
                    workspace_id=workspace.id,
                    booking_date=booking_date,
                    start_time=start,
                    end_time=end,
                    status="confirmed",
                ))
                created += 1

        db.commit()

    return {
        "created": created,
        "users": len(users),
        "workspaces": len(workspaces),
        "date_from": str(active_dates[0]),
        "date_to": str(active_dates[-1]),
        "source": "representative_synthetic_database_history",
    }


if __name__ == "__main__":
    print(seed_representative_history())
