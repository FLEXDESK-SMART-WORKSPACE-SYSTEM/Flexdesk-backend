import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from pathlib import Path


BACKEND_ROOT = Path(__file__).resolve().parents[1]
DATABASE_ROOT = BACKEND_ROOT.parent / "Flexdesk-DB"
POSTGRES_TEST_URL = os.getenv("FLEXDESK_TEST_DATABASE_URL")


class ApiIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp_dir = tempfile.TemporaryDirectory(prefix="flexdesk-api-tests-")
        cls.database_path = Path(cls.temp_dir.name) / "api-tests.sqlite"
        cls.original_database_url = os.environ.get("DATABASE_URL")
        cls.original_token_secret = os.environ.get("AUTH_TOKEN_SECRET")
        test_database_url = POSTGRES_TEST_URL or f"sqlite:///{cls.database_path.as_posix()}"
        if POSTGRES_TEST_URL:
            from sqlalchemy import create_engine, inspect

            preflight_engine = create_engine(POSTGRES_TEST_URL)
            try:
                existing_tables = inspect(preflight_engine).get_table_names()
            finally:
                preflight_engine.dispose()
            if existing_tables:
                raise RuntimeError(
                    "FLEXDESK_TEST_DATABASE_URL must point to an empty disposable database."
                )
        os.environ["DATABASE_URL"] = test_database_url
        os.environ["AUTH_TOKEN_SECRET"] = "integration-test-secret-with-at-least-32-chars"

        from fastapi.testclient import TestClient
        from sqlalchemy.orm import sessionmaker

        from app import main
        from app.db import Base, engine
        from app.models import Bay, Floor, Location, User, UserRole, Workspace
        from app.security import hash_password

        cls.main = main
        cls.Base = Base
        cls.engine = engine
        cls.SessionLocal = sessionmaker(bind=engine, expire_on_commit=False)
        cls.models = (Bay, Floor, Location, User, UserRole, Workspace)
        cls.hash_password = hash_password
        Base.metadata.create_all(bind=engine)

        def override_db():
            db = cls.SessionLocal()
            try:
                yield db
            finally:
                db.close()

        main.app.dependency_overrides[main.get_db] = override_db
        cls.client = TestClient(main.app)

        Bay, Floor, Location, User, UserRole, Workspace = cls.models
        with cls.SessionLocal() as db:
            location = Location(name="Integration Office", city="Test City")
            floor = Floor(name="Test Floor", floor_number=1, location=location)
            bay = Bay(name="Open Area", bay_type="open", floor=floor)
            focus_bay = Bay(name="Focus Rooms", bay_type="quiet", floor=floor)
            workspace_a = Workspace(
                name="TEST-DESK-A",
                workspace_type="desk",
                capacity=1,
                status="available",
                bay=bay,
            )
            workspace_b = Workspace(
                name="TEST-DESK-B",
                workspace_type="desk",
                capacity=1,
                status="available",
                bay=bay,
            )
            focus_workspace = Workspace(
                name="TEST-FOCUS-ROOM",
                workspace_type="focus room",
                capacity=2,
                status="available",
                bay=focus_bay,
            )
            admin = User(
                username="admin",
                name="Test Administrator",
                password_hash=hash_password("TestPass123!"),
                role=UserRole.ADMIN,
            )
            employee = User(
                username="12345",
                name="Test Employee",
                password_hash=hash_password("TestPass123!"),
                role=UserRole.EMPLOYEE,
            )
            other_employee = User(
                username="12346",
                name="Other Employee",
                password_hash=hash_password("TestPass123!"),
                role=UserRole.EMPLOYEE,
            )
            db.add_all([workspace_a, workspace_b, focus_workspace, admin, employee, other_employee])
            db.commit()
            cls.workspace_ids = (workspace_a.id, workspace_b.id)
            cls.focus_workspace_id = focus_workspace.id

    @classmethod
    def tearDownClass(cls):
        cls.client.close()
        cls.main.app.dependency_overrides.clear()
        if POSTGRES_TEST_URL:
            cls.Base.metadata.drop_all(bind=cls.engine)
        cls.engine.dispose()
        if cls.original_database_url is None:
            os.environ.pop("DATABASE_URL", None)
        else:
            os.environ["DATABASE_URL"] = cls.original_database_url
        if cls.original_token_secret is None:
            os.environ.pop("AUTH_TOKEN_SECRET", None)
        else:
            os.environ["AUTH_TOKEN_SECRET"] = cls.original_token_secret
        cls.temp_dir.cleanup()

    def setUp(self):
        from app.models import Booking, RateLimitBucket, User, UserRole, Workspace, WorkspaceStatus
        from sqlalchemy import delete, select, update

        with self.SessionLocal() as db:
            db.execute(delete(Booking))
            db.execute(delete(RateLimitBucket))
            db.execute(update(Workspace).values(status=WorkspaceStatus.AVAILABLE))
            db.commit()
            self.admin_id = db.scalar(select(User.id).where(User.username == "admin"))
            self.employee_id = db.scalar(select(User.id).where(User.username == "12345"))
            if self.employee_id is None:
                db.add(User(
                    username="12345",
                    name="Test Employee",
                    password_hash=type(self).hash_password("TestPass123!"),
                    role=UserRole.EMPLOYEE,
                ))
                db.commit()
                self.employee_id = db.scalar(select(User.id).where(User.username == "12345"))

    def token_for(self, employee_id, password="TestPass123!"):
        response = self.client.post(
            "/api/v1/auth/login",
            json={"employee_id": employee_id, "password": password},
        )
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()["access_token"]

    def auth(self, employee_id="12345"):
        return {"Authorization": f"Bearer {self.token_for(employee_id)}"}

    def booking_payload(self, workspace_ids=None, start="09:00:00", end="10:00:00"):
        return {
            "workspace_ids": list(workspace_ids or [self.workspace_ids[0]]),
            "booking_date": str(date.today() + timedelta(days=60)),
            "start_time": start,
            "end_time": end,
        }

    def test_booking_round_trip_updates_live_availability_and_cancellation(self):
        headers = self.auth()
        payload = self.booking_payload()
        created = self.client.post("/api/v1/bookings/batch", headers=headers, json=payload)
        self.assertEqual(created.status_code, 200, created.text)
        booking_id = created.json()[0]["id"]

        query = {
            "booking_date": payload["booking_date"],
            "start_time": payload["start_time"],
            "end_time": payload["end_time"],
        }
        available = self.client.get("/api/v1/workspaces/available", params=query)
        self.assertEqual(available.status_code, 200, available.text)
        self.assertNotIn(self.workspace_ids[0], [item["id"] for item in available.json()])

        cancelled = self.client.delete(f"/api/v1/bookings/{booking_id}", headers=headers)
        self.assertEqual(cancelled.status_code, 200, cancelled.text)
        self.assertEqual(cancelled.json()["status"], "cancelled")
        available_after_cancel = self.client.get("/api/v1/workspaces/available", params=query)
        self.assertIn(self.workspace_ids[0], [item["id"] for item in available_after_cancel.json()])

    def test_focus_room_booking_is_limited_to_four_hours(self):
        headers = self.auth()
        booking_date = str(date.today() + timedelta(days=60))
        within_limit = self.client.post(
            "/api/v1/bookings",
            headers=headers,
            json={
                "workspace_id": self.focus_workspace_id,
                "booking_date": booking_date,
                "start_time": "09:00:00",
                "end_time": "13:00:00",
            },
        )
        self.assertEqual(within_limit.status_code, 201, within_limit.text)

        over_limit = self.client.post(
            "/api/v1/bookings",
            headers=headers,
            json={
                "workspace_id": self.focus_workspace_id,
                "booking_date": booking_date,
                "start_time": "14:00:00",
                "end_time": "18:15:00",
            },
        )
        self.assertEqual(over_limit.status_code, 400, over_limit.text)
        self.assertIn("cannot exceed 4 hours", over_limit.json()["detail"])

    def test_focus_room_batch_booking_is_limited_to_four_hours(self):
        headers = self.auth()
        booking_date = str(date.today() + timedelta(days=60))
        within_limit = self.client.post(
            "/api/v1/bookings/batch",
            headers=headers,
            json={
                "workspace_ids": [self.focus_workspace_id],
                "booking_date": booking_date,
                "start_time": "09:00:00",
                "end_time": "13:00:00",
            },
        )
        self.assertEqual(within_limit.status_code, 200, within_limit.text)

        over_limit = self.client.post(
            "/api/v1/bookings/batch",
            headers=headers,
            json={
                "workspace_ids": [self.focus_workspace_id],
                "booking_date": booking_date,
                "start_time": "14:00:00",
                "end_time": "18:15:00",
            },
        )
        self.assertEqual(over_limit.status_code, 400, over_limit.text)
        self.assertIn("cannot exceed 4 hours", over_limit.json()["detail"])

    def test_booking_routes_require_authentication(self):
        health = self.client.get("/health")
        self.assertEqual(health.headers["X-Content-Type-Options"], "nosniff")
        self.assertEqual(health.headers["X-Frame-Options"], "DENY")
        self.assertEqual(health.headers["Cache-Control"], "no-store")

        response = self.client.post(
            "/api/v1/bookings/batch",
            json=self.booking_payload(),
        )
        self.assertEqual(response.status_code, 401, response.text)

    def test_admin_validation_route_enforces_role(self):
        employee_response = self.client.get(
            "/api/v1/predictions/validation",
            headers=self.auth("12345"),
        )
        self.assertEqual(employee_response.status_code, 403, employee_response.text)

        admin_response = self.client.get(
            "/api/v1/predictions/validation",
            headers=self.auth("admin"),
        )
        self.assertEqual(admin_response.status_code, 200, admin_response.text)

    def test_auth_refresh_rotates_cookie_and_logout_revokes_session(self):
        headers = self.auth()
        login_response = self.client.post(
            "/api/v1/auth/login",
            json={"employee_id": "12345", "password": "TestPass123!"},
        )
        self.assertIn("httponly", login_response.headers.get("set-cookie", "").lower())
        old_token = login_response.json()["access_token"]

        refreshed = self.client.post("/api/v1/auth/refresh")
        self.assertEqual(refreshed.status_code, 200, refreshed.text)
        new_token = refreshed.json()["access_token"]
        self.assertNotEqual(old_token, new_token)

        logout = self.client.post(
            "/api/v1/auth/logout",
            headers={"Authorization": f"Bearer {new_token}"},
        )
        self.assertEqual(logout.status_code, 200, logout.text)
        revoked = self.client.get(
            "/api/v1/auth/me",
            headers={"Authorization": f"Bearer {new_token}"},
        )
        self.assertEqual(revoked.status_code, 401, revoked.text)
        self.assertEqual(self.client.post("/api/v1/auth/refresh").status_code, 401)

    def test_login_is_rate_limited(self):
        for _ in range(10):
            response = self.client.post(
                "/api/v1/auth/login",
                json={"employee_id": "99999", "password": "WrongPass123!"},
            )
            self.assertEqual(response.status_code, 401, response.text)

        limited = self.client.post(
            "/api/v1/auth/login",
            json={"employee_id": "99999", "password": "WrongPass123!"},
        )
        self.assertEqual(limited.status_code, 429, limited.text)
        self.assertIn("Retry-After", limited.headers)

    def test_employee_registration_stores_hashed_password_and_employee_role(self):
        response = self.client.post(
            "/api/v1/auth/register",
            json={
                "employee_id": "67890",
                "name": "  New Employee  ",
                "password": "NewEmployee123!",
            },
        )
        self.assertEqual(response.status_code, 201, response.text)
        self.assertEqual(response.json()["username"], "67890")
        self.assertEqual(response.json()["name"], "New Employee")
        self.assertEqual(response.json()["role"], "employee")
        self.assertNotIn("password_hash", response.json())

        with self.SessionLocal() as db:
            from app.models import User

            employee = db.query(User).filter_by(username="67890").one()
            self.assertNotEqual(employee.password_hash, "NewEmployee123!")
            self.assertTrue(self.main.verify_password("NewEmployee123!", employee.password_hash))

        login = self.client.post(
            "/api/v1/auth/login",
            json={"employee_id": "67890", "password": "NewEmployee123!"},
        )
        self.assertEqual(login.status_code, 200, login.text)
        self.assertEqual(login.json()["user"]["role"], "employee")

    def test_employee_registration_rejects_duplicate_ids_and_weak_passwords(self):
        payload = {
            "employee_id": "67891",
            "name": "New Employee",
            "password": "NewEmployee123!",
        }
        first = self.client.post("/api/v1/auth/register", json=payload)
        self.assertEqual(first.status_code, 201, first.text)

        duplicate = self.client.post("/api/v1/auth/register", json=payload)
        self.assertEqual(duplicate.status_code, 409, duplicate.text)

        weak_password = self.client.post(
            "/api/v1/auth/register",
            json={**payload, "employee_id": "67892", "password": "weak"},
        )
        self.assertEqual(weak_password.status_code, 422, weak_password.text)

    def test_password_reset_requires_admin_and_does_not_change_password(self):
        response = self.client.post(
            "/api/v1/auth/password/reset",
            json={
                "employee_id": "12345",
                "password": "OtherPass123!",
            },
        )
        self.assertEqual(response.status_code, 403, response.text)
        self.assertEqual(
            self.client.post(
                "/api/v1/auth/login",
                json={"employee_id": "12345", "password": "TestPass123!"},
            ).status_code,
            200,
        )

    def test_personal_data_export_and_account_deletion_anonymize_bookings(self):
        headers = self.auth()
        payload = self.booking_payload()
        created = self.client.post(
            "/api/v1/bookings/batch",
            headers=headers,
            json=payload,
        )
        self.assertEqual(created.status_code, 200, created.text)

        preference = self.client.put(
            "/api/v1/preferences",
            headers=headers,
            json={
                "preferred_type": "desk",
                "preferred_location": "Integration Office",
                "preferred_facilities": ["monitor"],
                "quiet_preference": True,
            },
        )
        self.assertEqual(preference.status_code, 200, preference.text)
        from app.models import AdminAuditLog
        booking_id = created.json()[0]["id"]
        with self.SessionLocal() as db:
            db.add_all([
                AdminAuditLog(
                    actor_id=self.admin_id,
                    action="employee.updated",
                    target_type="employee",
                    target_id="12345",
                    details={"before": {"name": "Test Employee"}, "after": {"email": "private@example.test"}},
                ),
                AdminAuditLog(
                    actor_id=self.admin_id,
                    action="booking.cancelled",
                    target_type="booking",
                    target_id=str(booking_id),
                    details={"user_id": self.employee_id, "workspace_id": self.workspace_ids[0]},
                ),
            ])
            db.commit()

        exported = self.client.get("/api/v1/auth/me/export", headers=headers)
        self.assertEqual(exported.status_code, 200, exported.text)
        data = exported.json()
        self.assertEqual(data["profile"]["employee_id"], "12345")
        self.assertEqual(len(data["bookings"]), 1)
        self.assertEqual(data["preferences"]["preferred_type"], "desk")
        self.assertNotIn("password_hash", data["profile"])
        self.assertEqual(exported.headers["Cache-Control"], "no-store")

        deleted = self.client.delete("/api/v1/auth/me", headers=headers)
        self.assertEqual(deleted.status_code, 200, deleted.text)
        self.assertEqual(deleted.json()["retained_booking_records"], 1)
        self.assertEqual(
            self.client.get("/api/v1/auth/me", headers=headers).status_code,
            401,
        )

        from app.models import AdminAuditLog, AuthSession, Booking, LoginHistory, Preference, User
        from sqlalchemy import select

        with self.SessionLocal() as db:
            deleted_user = db.scalar(select(User).where(User.name == "Deleted user"))
            self.assertIsNotNone(deleted_user)
            self.assertIsNone(deleted_user.email)
            self.assertIsNone(deleted_user.password_hash)
            self.assertIsNone(deleted_user.department)
            self.assertTrue(deleted_user.username.startswith("deleted_"))
            self.assertIsNone(db.scalar(select(Preference).where(Preference.user_id == deleted_user.id)))
            self.assertEqual(
                len(db.scalars(select(Booking).where(Booking.user_id == deleted_user.id)).all()),
                1,
            )
            self.assertEqual(
                db.scalar(select(AuthSession).where(AuthSession.user_id == deleted_user.id)),
                None,
            )
            self.assertEqual(
                db.scalar(select(LoginHistory).where(LoginHistory.user_id == deleted_user.id)),
                None,
            )
            deletion_audit = db.scalar(
                select(AdminAuditLog).where(AdminAuditLog.action == "privacy.account_deleted")
            )
            self.assertIsNotNone(deletion_audit)
            self.assertIsNone(deletion_audit.actor_id)
            anonymized_target = db.scalar(
                select(AdminAuditLog).where(
                    AdminAuditLog.action == "employee.updated",
                    AdminAuditLog.target_id == "anonymized",
                )
            )
            self.assertEqual(anonymized_target.target_id, "anonymized")
            self.assertEqual(anonymized_target.details, {"anonymized": True})
            anonymized_booking_audit = db.scalar(
                select(AdminAuditLog).where(
                    AdminAuditLog.action == "booking.cancelled",
                    AdminAuditLog.target_id == str(created.json()[0]["id"]),
                )
            )
            self.assertEqual(anonymized_booking_audit.details, {"anonymized": True})

    def test_retention_policy_and_cleanup_prune_only_expired_categories(self):
        from app.models import AdminAuditLog, AuthSession, LoginHistory, RateLimitBucket
        from sqlalchemy import select

        admin_headers = self.auth("admin")
        denied = self.client.get(
            "/api/v1/admin/privacy/retention",
            headers=self.auth("12345"),
        )
        self.assertEqual(denied.status_code, 403, denied.text)
        old = datetime.utcnow() - timedelta(days=800)
        expired_session = AuthSession(
            id="expired-retention-session",
            user_id=self.employee_id,
            refresh_token_hash="a" * 64,
            created_at=old,
            expires_at=old + timedelta(days=7),
        )
        recent_session = AuthSession(
            id="recent-retention-session",
            user_id=self.employee_id,
            refresh_token_hash="b" * 64,
            created_at=datetime.utcnow(),
            expires_at=datetime.utcnow() + timedelta(days=7),
        )
        old_login = LoginHistory(user_id=self.employee_id, event="login", created_at=old)
        recent_login = LoginHistory(user_id=self.employee_id, event="login", created_at=datetime.utcnow())
        old_audit = AdminAuditLog(
            actor_id=self.admin_id,
            action="test.old",
            target_type="test",
            target_id="old",
            details={},
            created_at=old,
        )
        recent_audit = AdminAuditLog(
            actor_id=self.admin_id,
            action="test.recent",
            target_type="test",
            target_id="recent",
            details={},
            created_at=datetime.utcnow(),
        )
        old_bucket = RateLimitBucket(
            key="old-rate-limit-key",
            window_started_at=old,
            request_count=1,
        )
        recent_bucket = RateLimitBucket(
            key="recent-rate-limit-key",
            window_started_at=datetime.utcnow(),
            request_count=1,
        )
        with self.SessionLocal() as db:
            db.add_all([
                expired_session, recent_session, old_login, recent_login,
                old_audit, recent_audit, old_bucket, recent_bucket,
            ])
            db.commit()

        policy = self.client.get(
            "/api/v1/admin/privacy/retention",
            headers=admin_headers,
        )
        self.assertEqual(policy.status_code, 200, policy.text)
        self.assertEqual(policy.json()["automatic_cleanup"], "At backend startup and every 24 hours")
        self.assertEqual(
            {item["category"]: item["retention_days"] for item in policy.json()["policies"]}[
                "Login history"
            ],
            365,
        )
        cleanup = self.client.post(
            "/api/v1/admin/privacy/retention/run",
            headers=admin_headers,
        )
        self.assertEqual(cleanup.status_code, 200, cleanup.text)
        self.assertEqual(cleanup.json()["removed"]["auth_sessions"], 1)
        self.assertEqual(cleanup.json()["removed"]["rate_limit_buckets"], 1)
        self.assertEqual(cleanup.json()["removed"]["login_history"], 1)
        self.assertEqual(cleanup.json()["removed"]["admin_audit_logs"], 1)

        with self.SessionLocal() as db:
            self.assertIsNotNone(db.get(AuthSession, "recent-retention-session"))
            self.assertIsNotNone(db.get(RateLimitBucket, "recent-rate-limit-key"))
            self.assertIsNotNone(db.scalar(select(LoginHistory).where(LoginHistory.created_at > old)))
            self.assertIsNotNone(db.scalar(select(AdminAuditLog).where(AdminAuditLog.action == "test.recent")))

    def test_retention_cleanup_runs_when_app_starts(self):
        from app.models import LoginHistory
        from sqlalchemy import select
        from fastapi.testclient import TestClient

        with self.SessionLocal() as db:
            db.add(LoginHistory(
                user_id=None,
                event="failed_login",
                created_at=datetime.utcnow() - timedelta(days=366),
            ))
            db.commit()

        with TestClient(self.main.app) as client:
            self.assertEqual(client.get("/health").status_code, 200)
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                with self.SessionLocal() as db:
                    old_entry = db.scalar(
                        select(LoginHistory).where(
                            LoginHistory.created_at < datetime.utcnow() - timedelta(days=365)
                        )
                    )
                if old_entry is None:
                    break
                time.sleep(0.05)

        self.assertIsNone(old_entry)

    def test_admin_account_self_deletion_is_blocked(self):
        admin_delete = self.client.delete(
            "/api/v1/auth/me",
            headers=self.auth("admin"),
        )
        self.assertEqual(admin_delete.status_code, 403, admin_delete.text)

    def test_admin_writes_are_audited_and_lists_are_paginated(self):
        admin_headers = self.auth("admin")
        page = self.client.get(
            "/api/v1/admin/employees?limit=1&offset=0",
            headers=admin_headers,
        )
        self.assertEqual(page.status_code, 200, page.text)
        self.assertEqual(len(page.json()), 1)
        self.assertGreaterEqual(int(page.headers["X-Total-Count"]), 3)

        employee = self.client.post(
            "/api/v1/admin/employees",
            headers=admin_headers,
            json={
                "employee_id": "54321",
                "name": "New Employee",
                "department": "Operations",
            },
        )
        self.assertEqual(employee.status_code, 201, employee.text)
        self.assertEqual(employee.json()["role"], "employee")

        setup_attempt = self.client.post(
            "/api/v1/auth/password",
            json={"employee_id": "54321", "password": "OtherTemp123!"},
        )
        self.assertEqual(setup_attempt.status_code, 403, setup_attempt.text)

        updated = self.client.patch(
            "/api/v1/admin/employees/54321",
            headers=admin_headers,
            json={"department": "Facilities"},
        )
        self.assertEqual(updated.status_code, 200, updated.text)
        self.assertEqual(updated.json()["department"], "Facilities")

        reset = self.client.post(
            "/api/v1/admin/employees/54321/password",
            headers=admin_headers,
            json={"password": "NewTemp123!"},
        )
        self.assertEqual(reset.status_code, 200, reset.text)
        self.assertEqual(
            self.client.post(
                "/api/v1/auth/login",
                json={"employee_id": "54321", "password": "NewTemp123!"},
            ).status_code,
            200,
        )
        employee_token = self.token_for("54321", "NewTemp123!")
        revoked = self.client.post(
            "/api/v1/admin/employees/54321/password",
            headers=admin_headers,
            json={"password": "LastTemp123!"},
        )
        self.assertEqual(revoked.status_code, 200, revoked.text)
        revoked_access = self.client.get(
            "/api/v1/auth/me",
            headers={"Authorization": f"Bearer {employee_token}"},
        )
        self.assertEqual(revoked_access.status_code, 401, revoked_access.text)

        workspace = self.client.patch(
            f"/api/v1/admin/workspaces/{self.workspace_ids[0]}",
            headers=admin_headers,
            json={"status": "maintenance"},
        )
        self.assertEqual(workspace.status_code, 200, workspace.text)
        self.assertEqual(workspace.json()["status"], "maintenance")

        payload = self.booking_payload([self.workspace_ids[1]])
        booking = self.client.post(
            "/api/v1/bookings/batch",
            headers=self.auth("12345"),
            json=payload,
        )
        self.assertEqual(booking.status_code, 200, booking.text)
        cancelled = self.client.post(
            f"/api/v1/admin/bookings/{booking.json()[0]['id']}/cancel",
            headers=admin_headers,
        )
        self.assertEqual(cancelled.status_code, 200, cancelled.text)

        audit = self.client.get(
            "/api/v1/admin/audit-log?limit=20",
            headers=admin_headers,
        )
        self.assertEqual(audit.status_code, 200, audit.text)
        actions = {entry["action"] for entry in audit.json()}
        self.assertTrue({
            "employee.created",
            "employee.updated",
            "employee.password_reset",
            "workspace.status_changed",
            "booking.cancelled",
        }.issubset(actions))

    def test_employee_cannot_cancel_another_users_booking(self):
        payload = self.booking_payload()
        created = self.client.post(
            "/api/v1/bookings/batch",
            headers=self.auth("12345"),
            json=payload,
        )
        self.assertEqual(created.status_code, 200, created.text)
        booking_id = created.json()[0]["id"]

        response = self.client.delete(
            f"/api/v1/bookings/{booking_id}",
            headers=self.auth("12346"),
        )
        self.assertEqual(response.status_code, 404, response.text)

    def test_batch_booking_is_atomic_when_one_workspace_is_unavailable(self):
        payload = self.booking_payload([self.workspace_ids[0]])
        existing = self.client.post(
            "/api/v1/bookings/batch",
            headers=self.auth(),
            json=payload,
        )
        self.assertEqual(existing.status_code, 200, existing.text)

        attempt = self.client.post(
            "/api/v1/bookings/batch",
            headers=self.auth(),
            json=self.booking_payload(self.workspace_ids),
        )
        self.assertEqual(attempt.status_code, 409, attempt.text)

        with self.SessionLocal() as db:
            from app.models import Booking
            from sqlalchemy import select

            second_workspace_bookings = db.scalars(
                select(Booking).where(Booking.workspace_id == self.workspace_ids[1])
            ).all()
            self.assertEqual(second_workspace_bookings, [])

    def test_single_booking_rejects_overlaps_and_batch_rejects_invalid_requests(self):
        headers = self.auth()
        payload = self.booking_payload()
        created = self.client.post(
            "/api/v1/bookings/batch",
            headers=headers,
            json=payload,
        )
        self.assertEqual(created.status_code, 200, created.text)

        overlapping = self.client.post(
            "/api/v1/bookings",
            headers=headers,
            json={
                "workspace_id": self.workspace_ids[0],
                "booking_date": payload["booking_date"],
                "start_time": "09:30:00",
                "end_time": "10:30:00",
            },
        )
        self.assertEqual(overlapping.status_code, 409, overlapping.text)

        invalid_range = self.client.post(
            "/api/v1/bookings/batch",
            headers=headers,
            json=self.booking_payload(start="10:00:00", end="09:00:00"),
        )
        self.assertEqual(invalid_range.status_code, 400, invalid_range.text)

        duplicate_ids = self.client.post(
            "/api/v1/bookings/batch",
            headers=headers,
            json=self.booking_payload([self.workspace_ids[1], self.workspace_ids[1]]),
        )
        self.assertEqual(duplicate_ids.status_code, 400, duplicate_ids.text)

    def test_concurrent_duplicate_bookings_create_at_most_one_booking(self):
        headers = self.auth()
        payload = self.booking_payload()
        barrier = threading.Barrier(2)

        def send_booking():
            barrier.wait(timeout=5)
            return self.client.post("/api/v1/bookings/batch", headers=headers, json=payload)

        with ThreadPoolExecutor(max_workers=2) as executor:
            responses = list(executor.map(lambda _: send_booking(), range(2)))

        self.assertEqual(sorted(response.status_code for response in responses), [200, 409])
        with self.SessionLocal() as db:
            from app.models import Booking
            from sqlalchemy import select

            bookings = db.scalars(
                select(Booking).where(
                    Booking.workspace_id == self.workspace_ids[0],
                    Booking.booking_date == payload["booking_date"],
                )
            ).all()
            self.assertEqual(len(bookings), 1)

    @unittest.skipUnless(
        POSTGRES_TEST_URL and POSTGRES_TEST_URL.startswith(("postgresql://", "postgresql+")),
        "requires an explicitly configured disposable PostgreSQL test database",
    )
    def test_concurrent_overlapping_bookings_are_serialized_by_workspace_lock(self):
        headers = self.auth()
        booking_date = str(date.today() + timedelta(days=60))
        barrier = threading.Barrier(2)
        payloads = [
            {
                "workspace_ids": [self.workspace_ids[0]],
                "booking_date": booking_date,
                "start_time": "09:00:00",
                "end_time": "10:00:00",
            },
            {
                "workspace_ids": [self.workspace_ids[0]],
                "booking_date": booking_date,
                "start_time": "09:30:00",
                "end_time": "10:30:00",
            },
        ]

        def send_booking(payload):
            barrier.wait(timeout=5)
            return self.client.post("/api/v1/bookings/batch", headers=headers, json=payload)

        with ThreadPoolExecutor(max_workers=2) as executor:
            responses = list(executor.map(send_booking, payloads))

        self.assertEqual(sorted(response.status_code for response in responses), [200, 409])
        with self.SessionLocal() as db:
            from app.models import Booking
            from sqlalchemy import select

            bookings = db.scalars(
                select(Booking).where(
                    Booking.workspace_id == self.workspace_ids[0],
                    Booking.booking_date == booking_date,
                )
            ).all()
            self.assertEqual(len(bookings), 1)


class MigrationTests(unittest.TestCase):
    def test_backend_alembic_chain_upgrades_legacy_sqlite_schema(self):
        with tempfile.TemporaryDirectory(prefix="flexdesk-migration-tests-") as temp_dir:
            database_path = Path(temp_dir) / "migration.sqlite"
            connection = sqlite3.connect(database_path)
            try:
                connection.execute(
                    "CREATE TABLE users ("
                    "id INTEGER PRIMARY KEY, "
                    "username VARCHAR(80) NOT NULL UNIQUE, "
                    "email VARCHAR(255) NOT NULL UNIQUE)"
                )
                connection.execute(
                    "INSERT INTO users (username, email) VALUES (?, ?)",
                    ("admin", "admin@example.test"),
                )
                connection.commit()
            finally:
                connection.close()

            env = os.environ.copy()
            env["DATABASE_URL"] = f"sqlite:///{database_path.as_posix()}"
            env["AUTH_TOKEN_SECRET"] = "migration-test-secret"
            result = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "alembic",
                    "-c",
                    str(BACKEND_ROOT / "alembic.ini"),
                    "upgrade",
                    "head",
                ],
                cwd=BACKEND_ROOT,
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

            connection = sqlite3.connect(database_path)
            try:
                columns = {
                    row[1] for row in connection.execute("PRAGMA table_info(users)")
                }
                self.assertIn("role", columns)
                self.assertEqual(
                    connection.execute(
                        "SELECT role FROM users WHERE username = 'admin'"
                    ).fetchone()[0],
                    "admin",
                )
                revision = connection.execute(
                    "SELECT version_num FROM alembic_version"
                ).fetchone()[0]
                self.assertEqual(revision, "20261122_0003")
                self.assertIn(
                    "auth_sessions",
                    {
                        row[0] for row in connection.execute(
                            "SELECT name FROM sqlite_master WHERE type = 'table'"
                        )
                    },
                )
            finally:
                connection.close()

            downgrade = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "alembic",
                    "-c",
                    str(BACKEND_ROOT / "alembic.ini"),
                    "downgrade",
                    "20261007_0002",
                ],
                cwd=BACKEND_ROOT,
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(downgrade.returncode, 0, downgrade.stdout + downgrade.stderr)
            connection = sqlite3.connect(database_path)
            try:
                tables = {
                    row[0] for row in connection.execute(
                        "SELECT name FROM sqlite_master WHERE type = 'table'"
                    )
                }
                self.assertNotIn("auth_sessions", tables)
                self.assertNotIn("rate_limit_buckets", tables)
                self.assertNotIn("admin_audit_logs", tables)
            finally:
                connection.close()

    def test_backend_migration_is_safe_after_application_created_tables(self):
        with tempfile.TemporaryDirectory(prefix="flexdesk-migration-existing-") as temp_dir:
            database_path = Path(temp_dir) / "existing-schema.sqlite"
            env = os.environ.copy()
            env["DATABASE_URL"] = f"sqlite:///{database_path.as_posix()}"
            env["AUTH_TOKEN_SECRET"] = "migration-test-secret"
            create_schema = subprocess.run(
                [
                    sys.executable,
                    "-c",
                    "from app.db import Base, engine; import app.models; Base.metadata.create_all(bind=engine); engine.dispose()",
                ],
                cwd=BACKEND_ROOT,
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(create_schema.returncode, 0, create_schema.stdout + create_schema.stderr)

            migration = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "alembic",
                    "-c",
                    str(BACKEND_ROOT / "alembic.ini"),
                    "upgrade",
                    "head",
                ],
                cwd=BACKEND_ROOT,
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(migration.returncode, 0, migration.stdout + migration.stderr)

            connection = sqlite3.connect(database_path)
            try:
                revision = connection.execute(
                    "SELECT version_num FROM alembic_version"
                ).fetchone()[0]
                self.assertEqual(revision, "20261122_0003")
            finally:
                connection.close()

    def test_database_repository_initial_migration_and_postgres_only_guard(self):
        with tempfile.TemporaryDirectory(prefix="flexdesk-db-migration-tests-") as temp_dir:
            database_path = Path(temp_dir) / "schema.sqlite"
            env = os.environ.copy()
            env["DATABASE_URL"] = f"sqlite:///{database_path.as_posix()}"

            baseline = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "alembic",
                    "-c",
                    str(DATABASE_ROOT / "alembic.ini"),
                    "upgrade",
                    "20261007_0001",
                ],
                cwd=DATABASE_ROOT,
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(baseline.returncode, 0, baseline.stdout + baseline.stderr)

            unsupported_upgrade = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "alembic",
                    "-c",
                    str(DATABASE_ROOT / "alembic.ini"),
                    "upgrade",
                    "head",
                ],
                cwd=DATABASE_ROOT,
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertNotEqual(unsupported_upgrade.returncode, 0)
            self.assertIn(
                "FLEXDESK enum migrations require PostgreSQL",
                unsupported_upgrade.stdout + unsupported_upgrade.stderr,
            )

            connection = sqlite3.connect(database_path)
            try:
                self.assertIn(
                    "workspaces",
                    {
                        row[0]
                        for row in connection.execute(
                            "SELECT name FROM sqlite_master WHERE type = 'table'"
                        )
                    },
                )
                revision = connection.execute(
                    "SELECT version_num FROM flexdesk_db_alembic_version"
                ).fetchone()[0]
                self.assertEqual(revision, "20261007_0001")
            finally:
                connection.close()


if __name__ == "__main__":
    unittest.main()
