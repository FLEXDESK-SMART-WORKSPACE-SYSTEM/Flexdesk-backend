import asyncio
import os
import hashlib
import hmac
import logging
import secrets
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta, time
from collections.abc import AsyncIterator

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request, Response, status
from fastapi.middleware.cors import CORSMiddleware
from authlib.integrations.starlette_client import OAuth
from fastapi.responses import JSONResponse, RedirectResponse
from itsdangerous import BadData, URLSafeTimedSerializer
from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, selectinload
from starlette.middleware.sessions import SessionMiddleware

from .db import Base, SessionLocal, engine, ensure_schema, get_db
from .location_catalog import LOCATION_NAMES, OFFICES
from .models import AdminAuditLog, AuthSession, Bay, Booking, Floor, Location, LoginHistory, Preference, RateLimitBucket, User, UserFeedback, UserRole, Workspace, WorkspaceStatus
from .schemas import AdminEmployeeCreate, AdminEmployeeUpdate, AdminWorkspaceUpdate, AssistantRequest, BookingBatchCreate, BookingCreate, BookingMultiDayCreate, BookingOut, EmployeeRegistrationRequest, FloorOut, LocationOut, LoginRequest, LoginResponse, OptimizationRequest, PasswordCreateRequest, PasswordResetRequest, PreferenceIn, PreferenceOut, RecommendationRequest, UserFeedbackCreate, UserOut, WorkspaceOut, WorkspaceSearch
from .schemas import PasswordChangeRequest
from .security import hash_password, verify_password
from .services import FACILITY_ATTRIBUTES, assistant_query_has_time, available_workspaces, parse_assistant_query, score_workspace, workspace_recommendation

logger = logging.getLogger(__name__)
DEFAULT_EMPLOYEE_PASSWORD = "Desk123#"
RETENTION_DAYS = {
    "auth_sessions": 30,
    "rate_limit_buckets": 1,
    "login_history": 365,
    "admin_audit_logs": 730,
    "user_feedback": 365,
}


def purge_retained_data(db: Session, now: datetime | None = None) -> dict[str, int]:
    now = now or datetime.utcnow()
    session_cutoff = now - timedelta(days=RETENTION_DAYS["auth_sessions"])
    return {
        "auth_sessions": db.execute(
            delete(AuthSession).where(
                (AuthSession.expires_at < session_cutoff)
                | (AuthSession.revoked_at < session_cutoff)
            )
        ).rowcount or 0,
        "rate_limit_buckets": db.execute(
            delete(RateLimitBucket).where(
                RateLimitBucket.window_started_at
                < now - timedelta(days=RETENTION_DAYS["rate_limit_buckets"])
            )
        ).rowcount or 0,
        "login_history": db.execute(
            delete(LoginHistory).where(
                LoginHistory.created_at < now - timedelta(days=RETENTION_DAYS["login_history"])
            )
        ).rowcount or 0,
        "admin_audit_logs": db.execute(
            delete(AdminAuditLog).where(
                AdminAuditLog.created_at < now - timedelta(days=RETENTION_DAYS["admin_audit_logs"])
            )
        ).rowcount or 0,
        "user_feedback": db.execute(
            delete(UserFeedback).where(
                UserFeedback.submitted_at < now - timedelta(days=RETENTION_DAYS["user_feedback"])
            )
        ).rowcount or 0,
    }


def run_retention_cleanup() -> dict[str, int]:
    with SessionLocal() as db:
        counts = purge_retained_data(db)
        db.commit()
        return counts


async def retention_lifespan(_: FastAPI) -> AsyncIterator[None]:
    async def worker() -> None:
        while True:
            try:
                counts = await asyncio.to_thread(run_retention_cleanup)
                if any(counts.values()):
                    logger.info("Privacy retention cleanup removed records: %s", counts)
            except Exception:
                logger.exception("Scheduled privacy retention cleanup failed")
            await asyncio.sleep(24 * 60 * 60)

    task = asyncio.create_task(worker())
    try:
        yield
    finally:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass


Base.metadata.create_all(bind=engine)
ensure_schema()
app = FastAPI(title="FLEXDESK Backend", version="1.0.0", lifespan=retention_lifespan)
allowed_origins = list(dict.fromkeys([
    "http://localhost:5173",
    "http://localhost:5174",
    *(origin.strip() for origin in os.getenv("CORS_ALLOWED_ORIGINS", "").split(",") if origin.strip()),
]))
app.add_middleware(
    CORSMiddleware,
    allow_origins=allowed_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["X-Total-Count"],
)
configured_token_secret = os.getenv("AUTH_TOKEN_SECRET", "").strip()
if configured_token_secret and len(configured_token_secret) < 32:
    raise RuntimeError("AUTH_TOKEN_SECRET must contain at least 32 characters.")
token_secret = configured_token_secret or secrets.token_urlsafe(48)
if not configured_token_secret:
    logger.warning("AUTH_TOKEN_SECRET is unset; access tokens will expire when this backend process restarts")
frontend_url = os.getenv("FRONTEND_URL", "http://localhost:5174").rstrip("/")
tenant_id = os.getenv("MICROSOFT_TENANT_ID", "").strip()
session_secret = os.getenv("SSO_SESSION_SECRET", "")
oauth = OAuth()
LOCATION_CATALOG = {office["location"]: office for office in OFFICES}

if tenant_id and os.getenv("MICROSOFT_CLIENT_ID") and os.getenv("MICROSOFT_CLIENT_SECRET"):
    oauth.register(
        name="microsoft",
        client_id=os.environ["MICROSOFT_CLIENT_ID"],
        client_secret=os.environ["MICROSOFT_CLIENT_SECRET"],
        server_metadata_url=f"https://login.microsoftonline.com/{tenant_id}/v2.0/.well-known/openid-configuration",
        client_kwargs={"scope": "openid profile email"},
    )

if session_secret:
    app.add_middleware(
        SessionMiddleware,
        secret_key=session_secret,
        same_site="lax",
        https_only=os.getenv("SSO_COOKIE_SECURE", "false").lower() == "true",
    )


ACCESS_TOKEN_SECONDS = 15 * 60
REFRESH_TOKEN_DAYS = 7
MAX_SESSION_DAYS = 30
RATE_LIMIT_WINDOW = timedelta(minutes=15)
RATE_LIMITS = {"login": 10, "register": 5, "password_create": 5, "password_reset": 5, "password_change": 5}
IP_RATE_LIMITS = {"login": 60, "register": 20, "password_create": 20, "password_reset": 20, "password_change": 20}
FOCUS_ROOM_MAX_BOOKING = timedelta(hours=4)
REFRESH_COOKIE = "flexdesk_refresh"


def access_token(user: User, session_id: str) -> str:
    return URLSafeTimedSerializer(token_secret, salt="flexdesk-access").dumps(
        {"sub": user.id, "sid": session_id, "jti": secrets.token_urlsafe(16)}
    )


def create_auth_session(user: User, db: Session) -> tuple[str, str]:
    refresh = secrets.token_urlsafe(48)
    session_id = secrets.token_urlsafe(32)
    db.add(AuthSession(
        id=session_id,
        user_id=user.id,
        refresh_token_hash=hashlib.sha256(refresh.encode()).hexdigest(),
        expires_at=datetime.utcnow() + timedelta(days=REFRESH_TOKEN_DAYS),
    ))
    return access_token(user, session_id), refresh


def set_refresh_cookie(response: Response, refresh_token: str) -> None:
    response.set_cookie(
        REFRESH_COOKIE,
        refresh_token,
        max_age=REFRESH_TOKEN_DAYS * 24 * 60 * 60,
        httponly=True,
        secure=os.getenv("SSO_COOKIE_SECURE", "false").lower() == "true",
        samesite="strict",
        path="/api/v1/auth",
    )


def clear_refresh_cookie(response: Response) -> None:
    response.delete_cookie(
        REFRESH_COOKIE,
        httponly=True,
        secure=os.getenv("SSO_COOKIE_SECURE", "false").lower() == "true",
        samesite="strict",
        path="/api/v1/auth",
    )


def apply_security_headers(response: Response) -> Response:
    response.headers["Cache-Control"] = "no-store"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
    if os.getenv("SSO_COOKIE_SECURE", "false").lower() == "true":
        response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
    return response


@app.middleware("http")
async def security_headers(request: Request, call_next):
    return apply_security_headers(await call_next(request))


def enforce_rate_limit(
    request: Request,
    db: Session,
    action: str,
    identity: str,
) -> None:
    client_ip = request.client.host if request.client else "unknown"
    now = datetime.utcnow()
    db.execute(
        delete(RateLimitBucket).where(
            RateLimitBucket.window_started_at < now - timedelta(days=1)
        )
    )
    keys_and_limits = (
        (
            hashlib.sha256(
                f"{action}\0{client_ip}\0{identity.strip().lower()}".encode()
            ).hexdigest(),
            RATE_LIMITS[action],
        ),
        (
            hashlib.sha256(f"{action}\0{client_ip}".encode()).hexdigest(),
            IP_RATE_LIMITS[action],
        ),
    )
    for key, maximum in keys_and_limits:
        bucket = db.scalar(
            select(RateLimitBucket)
            .where(RateLimitBucket.key == key)
            .with_for_update()
        )
        if bucket is None:
            db.add(RateLimitBucket(key=key, window_started_at=now, request_count=1))
            try:
                db.commit()
            except IntegrityError:
                db.rollback()
                bucket = db.scalar(
                    select(RateLimitBucket)
                    .where(RateLimitBucket.key == key)
                    .with_for_update()
                )
                if bucket is None:
                    raise
            else:
                continue

        if bucket.window_started_at <= now - RATE_LIMIT_WINDOW:
            bucket.window_started_at = now
            bucket.request_count = 1
        elif bucket.request_count >= maximum:
            raise HTTPException(
                status_code=429,
                detail="Too many attempts. Please wait before trying again.",
                headers={"Retry-After": str(int(RATE_LIMIT_WINDOW.total_seconds()))},
            )
        else:
            bucket.request_count += 1
        db.commit()


def audit_admin_action(
    db: Session,
    actor: User,
    action: str,
    target_type: str,
    target_id: str,
    details: dict,
) -> None:
    db.add(AdminAuditLog(
        actor_id=actor.id,
        action=action,
        target_type=target_type,
        target_id=target_id,
        details=details,
    ))


def paginated_scalars(
    db: Session,
    query,
    response: Response,
    limit: int,
    offset: int,
):
    total = db.scalar(
        select(func.count()).select_from(query.order_by(None).subquery())
    ) or 0
    response.headers["X-Total-Count"] = str(total)
    return db.scalars(query.limit(limit).offset(offset)).all()


def paginated_rows(
    db: Session,
    query,
    response: Response,
    limit: int,
    offset: int,
):
    total = db.scalar(
        select(func.count()).select_from(query.order_by(None).subquery())
    ) or 0
    response.headers["X-Total-Count"] = str(total)
    return db.execute(query.limit(limit).offset(offset)).all()


def sso_redirect(fragment: str) -> RedirectResponse:
    return RedirectResponse(f"{frontend_url}/#{fragment}", status_code=303)


def sso_configured() -> bool:
    return bool(
        tenant_id
        and os.getenv("MICROSOFT_CLIENT_ID")
        and os.getenv("MICROSOFT_CLIENT_SECRET")
        and os.getenv("MICROSOFT_REDIRECT_URI")
        and session_secret
        and os.getenv("AUTH_TOKEN_SECRET")
        and oauth.create_client("microsoft")
    )


def current_user(authorization: str | None = Header(default=None), db: Session = Depends(get_db)) -> User:
    token = authorization.removeprefix("Bearer ").strip() if authorization else ""
    try:
        claims = URLSafeTimedSerializer(token_secret, salt="flexdesk-access").loads(
            token,
            max_age=ACCESS_TOKEN_SECONDS,
        )
        user_id = int(claims["sub"])
        session_id = str(claims["sid"])
    except (BadData, KeyError, TypeError, ValueError):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="A valid bearer token is required",
            headers={"WWW-Authenticate": "Bearer"},
        )
    auth_session = db.get(AuthSession, session_id)
    user = db.get(User, user_id)
    if (
        not user
        or not auth_session
        or auth_session.user_id != user_id
        or auth_session.revoked_at is not None
        or auth_session.expires_at <= datetime.utcnow()
        or auth_session.created_at + timedelta(days=MAX_SESSION_DAYS) <= datetime.utcnow()
    ):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="A valid bearer token is required",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return user


def require_admin(user: User = Depends(current_user)) -> User:
    if user.role != "admin":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Administrator access required.")
    return user


@app.post("/api/v1/auth/login", response_model=LoginResponse)
def login(
    payload: LoginRequest,
    request: Request,
    response: Response,
    db: Session = Depends(get_db),
):
    enforce_rate_limit(request, db, "login", payload.employee_id)
    user = db.scalar(select(User).where(User.username == payload.employee_id.strip()))
    if not user or not user.password_hash:
        db.add(LoginHistory(user_id=user.id if user else None, event="failed_login"))
        db.commit()
        raise HTTPException(status_code=401, detail="Invalid employee ID or password.")
    if user and user.password_hash and verify_password(payload.password, user.password_hash):
        token, refresh = create_auth_session(user, db)
        db.add(LoginHistory(user_id=user.id, event="login"))
        db.commit()
        set_refresh_cookie(response, refresh)
        return {"access_token": token, "user": user}
    db.add(LoginHistory(user_id=user.id if user else None, event="failed_login"))
    db.commit()
    raise HTTPException(status_code=401, detail="Invalid employee ID or password.")


@app.post("/api/v1/auth/register", response_model=UserOut, status_code=201)
def register_employee(
    payload: EmployeeRegistrationRequest,
    request: Request,
    db: Session = Depends(get_db),
):
    employee_id = payload.employee_id.strip()
    enforce_rate_limit(request, db, "register", employee_id)
    employee = User(
        username=employee_id,
        name=payload.name,
        password_hash=hash_password(payload.password),
        role=UserRole.EMPLOYEE,
    )
    db.add(employee)
    try:
        db.commit()
        db.refresh(employee)
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=409, detail="Employee ID is already registered.")
    return employee


@app.get("/api/v1/admin/employees")
def admin_employees(
    response: Response,
    employee_id: str | None = None,
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0, le=1_000_000),
    _: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    query = select(User)
    if employee_id:
        query = query.where(User.username == employee_id)
    users = paginated_scalars(db, query.order_by(func.lower(User.name), User.username), response, limit, offset)
    return [{
        "employee_id": user.username,
        "name": user.name,
        "email": user.email,
        "department": user.department,
        "role": user.role,
        "created_at": user.created_at,
    } for user in users]


@app.get("/api/v1/admin/bookings")
def admin_bookings(
    response: Response,
    employee_id: str | None = None,
    location: str | None = None,
    floor: str | None = None,
    booking_date: date | None = None,
    status_filter: str | None = Query(default=None, alias="status"),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0, le=1_000_000),
    _: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    query = (
        select(Booking, User, Workspace, Bay, Floor, Location)
        .join(User, Booking.user_id == User.id)
        .join(Workspace, Booking.workspace_id == Workspace.id)
        .join(Bay, Workspace.bay_id == Bay.id)
        .join(Floor, Bay.floor_id == Floor.id)
        .join(Location, Floor.location_id == Location.id)
    )
    if employee_id:
        query = query.where(User.username == employee_id)
    if location:
        query = query.where(Location.name == location)
    if floor:
        query = query.where(Floor.name == floor)
    if booking_date:
        query = query.where(Booking.booking_date == booking_date)
    if status_filter:
        query = query.where(Booking.status == status_filter)
    rows = paginated_rows(
        db,
        query.order_by(Booking.booking_date.desc(), Booking.start_time, Booking.id),
        response,
        limit,
        offset,
    )
    return [{
        "id": booking.id,
        "employee_id": user.username,
        "location": loc.name,
        "floor": flr.name,
        "bay": bay.name,
        "booking_type": workspace.workspace_type,
        "workspace": workspace.name,
        "date": booking.booking_date,
        "from": booking.start_time,
        "to": booking.end_time,
        "lunch": booking.lunch,
        "snacks": booking.snacks,
        "status": booking.status,
    } for booking, user, workspace, bay, flr, loc in rows]


@app.get("/api/v1/admin/login-history")
def admin_login_history(
    response: Response,
    employee_id: str | None = None,
    event: str | None = None,
    event_date: date | None = None,
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0, le=1_000_000),
    _: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    query = select(LoginHistory, User).outerjoin(User, LoginHistory.user_id == User.id)
    if employee_id:
        query = query.where(User.username == employee_id)
    if event:
        query = query.where(LoginHistory.event == event)
    if event_date:
        query = query.where(func.date(LoginHistory.created_at) == event_date)
    rows = paginated_rows(
        db,
        query.order_by(LoginHistory.created_at.desc(), LoginHistory.id.desc()),
        response,
        limit,
        offset,
    )
    return [{
        "employee_id": user.username if user else None,
        "event": history.event,
        "created_at": history.created_at,
    } for history, user in rows]


@app.get("/api/v1/admin/workspaces")
def admin_workspaces(
    response: Response,
    location: str | None = None,
    floor: str | None = None,
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0, le=1_000_000),
    _: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    query = (
        select(Location, Floor, Bay, Workspace)
        .outerjoin(Floor, Floor.location_id == Location.id)
        .outerjoin(Bay, Bay.floor_id == Floor.id)
        .outerjoin(Workspace, Workspace.bay_id == Bay.id)
    )
    if location:
        query = query.where(Location.name == location)
    if floor:
        query = query.where(Floor.name == floor)
    rows = paginated_rows(
        db,
        query.order_by(Location.name, Floor.floor_number, Bay.name, Workspace.name),
        response,
        limit,
        offset,
    )
    return [{
        "id": workspace.id if workspace else None,
        "location": loc.name,
        "floor": flr.name if flr else None,
        "bay": bay.name if bay else None,
        "bay_type": bay.bay_type if bay else None,
        "workspace": workspace.name if workspace else None,
        "workspace_type": workspace.workspace_type if workspace else None,
        "capacity": workspace.capacity if workspace else None,
        "status": workspace.status if workspace else None,
    } for loc, flr, bay, workspace in rows]


@app.get("/api/v1/admin/audit-log")
def admin_audit_log(
    response: Response,
    action: str | None = None,
    target_type: str | None = None,
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0, le=1_000_000),
    _: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    query = select(AdminAuditLog)
    if action:
        query = query.where(AdminAuditLog.action == action)
    if target_type:
        query = query.where(AdminAuditLog.target_type == target_type)
    entries = paginated_scalars(
        db,
        query.order_by(AdminAuditLog.created_at.desc(), AdminAuditLog.id.desc()),
        response,
        limit,
        offset,
    )
    return [{
        "id": entry.id,
        "actor_id": entry.actor_id,
        "action": entry.action,
        "target_type": entry.target_type,
        "target_id": entry.target_id,
        "details": entry.details,
        "created_at": entry.created_at,
    } for entry in entries]


@app.get("/api/v1/admin/privacy/retention")
def admin_retention_status(
    _: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    now = datetime.utcnow()
    session_cutoff = now - timedelta(days=RETENTION_DAYS["auth_sessions"])
    policies = [
        {
            "category": "Refresh session records",
            "retention_days": RETENTION_DAYS["auth_sessions"],
            "eligible_records": db.scalar(
                select(func.count()).select_from(AuthSession).where(
                    (AuthSession.expires_at < session_cutoff)
                    | (AuthSession.revoked_at < session_cutoff)
                )
            ) or 0,
            "policy": "Purge 30 days after expiration or revocation",
        },
        {
            "category": "Rate-limit records",
            "retention_days": RETENTION_DAYS["rate_limit_buckets"],
            "eligible_records": db.scalar(
                select(func.count()).select_from(RateLimitBucket).where(
                    RateLimitBucket.window_started_at
                    < now - timedelta(days=RETENTION_DAYS["rate_limit_buckets"])
                )
            ) or 0,
            "policy": "Purge after 1 day",
        },
        {
            "category": "Login history",
            "retention_days": RETENTION_DAYS["login_history"],
            "eligible_records": db.scalar(
                select(func.count()).select_from(LoginHistory).where(
                    LoginHistory.created_at
                    < now - timedelta(days=RETENTION_DAYS["login_history"])
                )
            ) or 0,
            "policy": "Purge after 1 year; anonymize account links on account deletion",
        },
        {
            "category": "Administrator audit log",
            "retention_days": RETENTION_DAYS["admin_audit_logs"],
            "eligible_records": db.scalar(
                select(func.count()).select_from(AdminAuditLog).where(
                    AdminAuditLog.created_at
                    < now - timedelta(days=RETENTION_DAYS["admin_audit_logs"])
                )
            ) or 0,
            "policy": "Purge after 2 years",
        },
        {
            "category": "Voluntary user feedback",
            "retention_days": RETENTION_DAYS["user_feedback"],
            "eligible_records": db.scalar(
                select(func.count()).select_from(UserFeedback).where(
                    UserFeedback.submitted_at
                    < now - timedelta(days=RETENTION_DAYS["user_feedback"])
                )
            ) or 0,
            "policy": "Responses are linked to an employee account only to prevent duplicate submissions, shown to administrators only as aggregate summaries, included in personal exports, deleted when the account is deleted, and purged after 1 year.",
        },
        {
            "category": "Booking history",
            "retention_days": None,
            "eligible_records": 0,
            "policy": "Retain for operations; anonymize the employee account on deletion request",
        },
    ]
    return {
        "policies": policies,
        "automatic_cleanup": "At backend startup and every 24 hours",
    }


@app.post("/api/v1/admin/privacy/retention/run")
def admin_run_retention_cleanup(
    actor: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    removed = purge_retained_data(db)
    audit_admin_action(
        db,
        actor,
        "privacy.retention_cleanup",
        "retention",
        "policy",
        {"removed": removed},
    )
    db.commit()
    return {"removed": removed}


@app.post("/api/v1/admin/employees", status_code=201)
def admin_create_employee(
    payload: AdminEmployeeCreate,
    actor: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    if not payload.name.strip():
        raise HTTPException(status_code=422, detail="Employee name cannot be blank.")
    employee = User(
        username=payload.employee_id,
        name=payload.name.strip(),
        email=payload.email.strip().lower() if payload.email else None,
        department=payload.department.strip() if payload.department else None,
        role=UserRole.EMPLOYEE,
    )
    db.add(employee)
    try:
        db.flush()
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=409, detail="Employee ID already exists.")
    audit_admin_action(
        db,
        actor,
        "employee.created",
        "employee",
        employee.username,
        {"role": UserRole.EMPLOYEE.value},
    )
    db.commit()
    return {
        "employee_id": employee.username,
        "name": employee.name,
        "email": employee.email,
        "department": employee.department,
        "role": employee.role,
    }


@app.patch("/api/v1/admin/employees/{employee_id}")
def admin_update_employee(
    employee_id: str,
    payload: AdminEmployeeUpdate,
    actor: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    employee = db.scalar(
        select(User).where(User.username == employee_id).with_for_update()
    )
    if not employee:
        raise HTTPException(status_code=404, detail="Employee not found.")
    changes = payload.model_dump(exclude_unset=True)
    if not changes:
        raise HTTPException(status_code=400, detail="At least one field must be provided.")
    if "role" in changes and changes["role"] != employee.role:
        if employee.id == actor.id and changes["role"] != UserRole.ADMIN.value:
            raise HTTPException(status_code=400, detail="You cannot remove your own administrator role.")
        admin_count = db.scalar(
            select(func.count()).select_from(User).where(User.role == UserRole.ADMIN)
        ) or 0
        if employee.role == UserRole.ADMIN and changes["role"] != UserRole.ADMIN.value and admin_count <= 1:
            raise HTTPException(status_code=409, detail="At least one administrator account must remain.")

    before = {}
    after = {}
    for key, value in changes.items():
        if value is None and key not in {"email", "department"}:
            raise HTTPException(status_code=422, detail=f"{key} cannot be null.")
        if key == "role" and value is not None:
            value = UserRole(value)
        if key in {"name", "email", "department"} and isinstance(value, str):
            value = value.strip() or None
        if key == "name" and value is None:
            raise HTTPException(status_code=422, detail="name cannot be blank.")
        old_value = getattr(employee, key)
        before[key] = old_value.value if isinstance(old_value, UserRole) else old_value
        setattr(employee, key, value)
        after[key] = value.value if isinstance(value, UserRole) else value
    audit_admin_action(
        db,
        actor,
        "employee.updated",
        "employee",
        employee.username,
        {"before": before, "after": after},
    )
    db.commit()
    return {
        "employee_id": employee.username,
        "name": employee.name,
        "email": employee.email,
        "department": employee.department,
        "role": employee.role,
    }


@app.post("/api/v1/admin/employees/{employee_id}/password")
def admin_reset_employee_password(
    employee_id: str,
    actor: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    employee = db.scalar(
        select(User).where(User.username == employee_id).with_for_update()
    )
    if not employee:
        raise HTTPException(status_code=404, detail="Employee not found.")
    employee.password_hash = hash_password(DEFAULT_EMPLOYEE_PASSWORD)
    db.execute(
        select(AuthSession)
        .where(AuthSession.user_id == employee.id, AuthSession.revoked_at.is_(None))
        .with_for_update()
    )
    db.query(AuthSession).filter(
        AuthSession.user_id == employee.id,
        AuthSession.revoked_at.is_(None),
    ).update({"revoked_at": datetime.utcnow()}, synchronize_session=False)
    db.add(LoginHistory(user_id=employee.id, event="password_reset"))
    audit_admin_action(
        db,
        actor,
        "employee.password_reset",
        "employee",
        employee.username,
        {"sessions_revoked": True},
    )
    db.commit()
    return {
        "message": "Password reset. The employee must sign in again and should change the temporary password immediately.",
        "temporary_password": DEFAULT_EMPLOYEE_PASSWORD,
    }


@app.patch("/api/v1/admin/workspaces/{workspace_id}")
def admin_update_workspace(
    workspace_id: int,
    payload: AdminWorkspaceUpdate,
    actor: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    workspace = db.scalar(
        select(Workspace).where(Workspace.id == workspace_id).with_for_update()
    )
    if not workspace:
        raise HTTPException(status_code=404, detail="Workspace not found.")
    previous_status = workspace.status.value if isinstance(workspace.status, WorkspaceStatus) else workspace.status
    workspace.status = WorkspaceStatus(payload.status)
    audit_admin_action(
        db,
        actor,
        "workspace.status_changed",
        "workspace",
        str(workspace.id),
        {"before": previous_status, "after": payload.status},
    )
    db.commit()
    return {"id": workspace.id, "status": workspace.status}


@app.post("/api/v1/admin/bookings/{booking_id}/cancel")
def admin_cancel_booking(
    booking_id: int,
    actor: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    booking = db.scalar(
        select(Booking).where(Booking.id == booking_id).with_for_update()
    )
    if not booking:
        raise HTTPException(status_code=404, detail="Booking not found.")
    if booking.status == "cancelled":
        raise HTTPException(status_code=409, detail="Booking is already cancelled.")
    booking.status = "cancelled"
    audit_admin_action(
        db,
        actor,
        "booking.cancelled",
        "booking",
        str(booking.id),
        {"user_id": booking.user_id, "workspace_id": booking.workspace_id},
    )
    db.commit()
    return {"id": booking.id, "status": booking.status}


@app.post("/api/v1/auth/password")
def create_password(
    payload: PasswordCreateRequest,
    request: Request,
    db: Session = Depends(get_db),
):
    employee_id = payload.employee_id.strip()
    enforce_rate_limit(request, db, "password_create", employee_id)
    db.add(LoginHistory(event="failed_login"))
    db.commit()
    raise HTTPException(
        status_code=403,
        detail="Password setup requires administrator verification. Contact an administrator.",
    )


@app.post("/api/v1/auth/password/reset")
def reset_password(
    payload: PasswordResetRequest,
    request: Request,
    db: Session = Depends(get_db),
):
    enforce_rate_limit(request, db, "password_reset", payload.employee_id)
    if payload.password:
        raise HTTPException(
            status_code=403,
            detail="Password resets require administrator verification. Contact an administrator.",
        )
    return {
        "message": "If the account exists, password reset instructions will be provided by an administrator."
    }


@app.post("/api/v1/auth/password/change")
def change_password(
    payload: PasswordChangeRequest,
    request: Request,
    authorization: str | None = Header(default=None),
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    enforce_rate_limit(request, db, "password_change", user.username)
    if not verify_password(payload.current_password, user.password_hash):
        db.add(LoginHistory(user_id=user.id, event="failed_login"))
        db.commit()
        raise HTTPException(status_code=403, detail="Current password is incorrect.")
    if payload.current_password == payload.new_password:
        raise HTTPException(status_code=400, detail="Choose a new password different from your current password.")

    token = authorization.removeprefix("Bearer ").strip() if authorization else ""
    try:
        claims = URLSafeTimedSerializer(token_secret, salt="flexdesk-access").loads(
            token,
            max_age=ACCESS_TOKEN_SECONDS,
        )
        current_session_id = str(claims["sid"])
    except (BadData, KeyError, TypeError, ValueError) as error:
        raise HTTPException(status_code=401, detail="Your session is invalid. Please sign in again.") from error

    current_session = db.get(AuthSession, current_session_id)
    if not current_session or current_session.user_id != user.id or current_session.revoked_at:
        raise HTTPException(status_code=401, detail="Your session is invalid. Please sign in again.")

    user.password_hash = hash_password(payload.new_password)
    other_sessions = db.scalars(
        select(AuthSession).where(
            AuthSession.user_id == user.id,
            AuthSession.id != current_session_id,
            AuthSession.revoked_at.is_(None),
        )
    ).all()
    now = datetime.utcnow()
    for session in other_sessions:
        session.revoked_at = now
    db.add(LoginHistory(user_id=user.id, event="password_change"))
    db.commit()
    return {"message": "Password changed. Other active sessions have been signed out."}


@app.post("/api/v1/auth/logout")
def logout(
    response: Response,
    authorization: str | None = Header(default=None),
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    token = authorization.removeprefix("Bearer ").strip() if authorization else ""
    try:
        claims = URLSafeTimedSerializer(token_secret, salt="flexdesk-access").loads(
            token,
            max_age=ACCESS_TOKEN_SECONDS,
        )
        auth_session = db.get(AuthSession, str(claims["sid"]))
    except (BadData, KeyError, TypeError, ValueError):
        auth_session = None
    if auth_session and auth_session.user_id == user.id:
        auth_session.revoked_at = datetime.utcnow()
    db.add(LoginHistory(user_id=user.id, event="logout"))
    db.commit()
    clear_refresh_cookie(response)
    return {"message": "Logged out"}


@app.post("/api/v1/auth/refresh")
def refresh_session(
    request: Request,
    response: Response,
    db: Session = Depends(get_db),
):
    origin = request.headers.get("origin")
    if origin and origin not in allowed_origins:
        raise HTTPException(status_code=403, detail="Request origin is not allowed.")
    refresh = request.cookies.get(REFRESH_COOKIE, "")
    token_hash = hashlib.sha256(refresh.encode()).hexdigest() if refresh else ""
    auth_session = db.scalar(
        select(AuthSession)
        .where(AuthSession.refresh_token_hash == token_hash)
        .with_for_update()
    )
    now = datetime.utcnow()
    if (
        not auth_session
        or auth_session.revoked_at is not None
        or auth_session.expires_at <= now
        or auth_session.created_at + timedelta(days=MAX_SESSION_DAYS) <= now
        or not hmac.compare_digest(auth_session.refresh_token_hash, token_hash)
    ):
        clear_refresh_cookie(response)
        return JSONResponse(
            status_code=401,
            content={"detail": "Refresh session is invalid or expired."},
            headers={"WWW-Authenticate": "Bearer", **dict(response.headers)},
        )

    user = db.get(User, auth_session.user_id)
    if not user:
        auth_session.revoked_at = now
        db.commit()
        clear_refresh_cookie(response)
        return JSONResponse(
            status_code=401,
            content={"detail": "Refresh session is invalid or expired."},
            headers={"WWW-Authenticate": "Bearer", **dict(response.headers)},
        )
    rotated_refresh = secrets.token_urlsafe(48)
    auth_session.refresh_token_hash = hashlib.sha256(rotated_refresh.encode()).hexdigest()
    auth_session.expires_at = now + timedelta(days=REFRESH_TOKEN_DAYS)
    auth_session.last_used_at = now
    token = access_token(user, auth_session.id)
    db.commit()
    set_refresh_cookie(response, rotated_refresh)
    return {"access_token": token}


@app.get("/api/v1/auth/me", response_model=UserOut)
def auth_me(user: User = Depends(current_user)):
    return user


@app.get("/api/v1/auth/me/export")
def export_personal_data(
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    preference = db.scalar(
        select(Preference).where(Preference.user_id == user.id)
    )
    bookings = db.scalars(
        select(Booking)
        .where(Booking.user_id == user.id)
        .order_by(Booking.booking_date.desc(), Booking.start_time)
    ).all()
    login_history = db.scalars(
        select(LoginHistory)
        .where(LoginHistory.user_id == user.id)
        .order_by(LoginHistory.created_at.desc())
    ).all()
    audit_entries = db.scalars(
        select(AdminAuditLog)
        .where(AdminAuditLog.actor_id == user.id)
        .order_by(AdminAuditLog.created_at.desc())
    ).all()
    feedback = db.scalar(
        select(UserFeedback).where(UserFeedback.user_id == user.id)
    )
    return {
        "exported_at": datetime.utcnow(),
        "profile": {
            "employee_id": user.username,
            "name": user.name,
            "email": user.email,
            "department": user.department,
            "role": user.role,
            "created_at": user.created_at,
        },
        "preferences": {
            "preferred_type": preference.preferred_type,
            "preferred_location": preference.preferred_location,
            "preferred_facilities": preference.preferred_facilities,
            "quiet_preference": preference.quiet_preference,
        } if preference else None,
        "voluntary_feedback": {
            "satisfaction_rating": feedback.satisfaction_rating,
            "ease_rating": feedback.ease_rating,
            "task_completion": feedback.task_completion,
            "consent_version": feedback.consent_version,
            "submitted_at": feedback.submitted_at,
        } if feedback else None,
        "bookings": [{
            "id": booking.id,
            "workspace": booking.workspace.name,
            "workspace_type": booking.workspace.workspace_type,
            "booking_date": booking.booking_date,
            "start_time": booking.start_time,
            "end_time": booking.end_time,
            "status": booking.status,
            "lunch": booking.lunch,
            "snacks": booking.snacks,
            "created_at": booking.created_at,
        } for booking in bookings],
        "login_history": [{
            "event": history.event,
            "created_at": history.created_at,
        } for history in login_history],
        "administrator_actions": [{
            "action": entry.action,
            "target_type": entry.target_type,
            "created_at": entry.created_at,
        } for entry in audit_entries],
    }


@app.delete("/api/v1/auth/me")
def delete_personal_data(
    response: Response,
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    if user.role == UserRole.ADMIN:
        raise HTTPException(
            status_code=403,
            detail="Administrator accounts cannot be deleted through self-service.",
        )

    original_employee_id = user.username
    booking_ids = db.scalars(
        select(Booking.id).where(Booking.user_id == user.id)
    ).all()
    booking_count = len(booking_ids)
    db.execute(delete(AuthSession).where(AuthSession.user_id == user.id))
    db.execute(delete(Preference).where(Preference.user_id == user.id))
    db.execute(delete(UserFeedback).where(UserFeedback.user_id == user.id))
    db.execute(
        update(LoginHistory)
        .where(LoginHistory.user_id == user.id)
        .values(user_id=None)
    )
    db.execute(
        update(AdminAuditLog)
        .where(AdminAuditLog.actor_id == user.id)
        .values(actor_id=None)
    )
    db.execute(
        update(AdminAuditLog)
        .where(
            AdminAuditLog.target_type == "employee",
            AdminAuditLog.target_id == original_employee_id,
        )
        .values(target_id="anonymized", details={"anonymized": True})
    )
    if booking_ids:
        db.execute(
            update(AdminAuditLog)
            .where(
                AdminAuditLog.target_type == "booking",
                AdminAuditLog.target_id.in_([str(booking_id) for booking_id in booking_ids]),
            )
            .values(details={"anonymized": True})
        )

    user.username = f"deleted_{secrets.token_hex(16)}"
    user.name = "Deleted user"
    user.email = None
    user.entra_subject = None
    user.department = None
    user.password_hash = None
    user.role = UserRole.EMPLOYEE
    db.add(AdminAuditLog(
        actor_id=None,
        action="privacy.account_deleted",
        target_type="user",
        target_id="anonymized",
        details={"retained_bookings": booking_count},
    ))
    db.commit()
    clear_refresh_cookie(response)
    return {
        "message": "Your personal account data was deleted or anonymized.",
        "retained_booking_records": booking_count,
    }


@app.get("/api/v1/auth/sso")
async def microsoft_sso(request: Request):
    if not sso_configured():
        return sso_redirect("sso_error=not_configured")
    return await oauth.microsoft.authorize_redirect(request, os.environ["MICROSOFT_REDIRECT_URI"])


@app.get("/api/v1/auth/sso/callback", name="microsoft_sso_callback")
async def microsoft_sso_callback(request: Request, db: Session = Depends(get_db)):
    if not sso_configured():
        return sso_redirect("sso_error=not_configured")
    try:
        token = await oauth.microsoft.authorize_access_token(request)
        claims = token.get("userinfo") or {}
        claimed_tenant = str(claims.get("tid", "")).lower()
        subject = str(claims.get("oid") or claims.get("sub") or "")
        email = str(claims.get("email") or claims.get("preferred_username") or claims.get("upn") or "").strip().lower()
        if claimed_tenant != tenant_id.lower() or not subject or "@" not in email or len(email) > 255:
            db.add(LoginHistory(event="failed_login"))
            db.commit()
            return sso_redirect("sso_error=identity_not_allowed")

        entra_subject = f"{claimed_tenant}:{subject}"
        user = db.scalar(select(User).where(User.entra_subject == entra_subject))
        if not user:
            user = db.scalar(select(User).where(func.lower(User.email) == email))
            if user and user.entra_subject and user.entra_subject != entra_subject:
                db.add(LoginHistory(user_id=user.id, event="failed_login"))
                db.commit()
                return sso_redirect("sso_error=account_conflict")
            if not user:
                identity_key = hashlib.sha256(entra_subject.encode()).hexdigest()
                user = User(
                    username=f"entra_{identity_key}",
                    name=str(claims.get("name") or email.partition("@")[0])[:120],
                    email=email,
                    department=claims.get("department"),
                    entra_subject=entra_subject,
                )
                db.add(user)
            else:
                user.entra_subject = entra_subject
            if claims.get("name"):
                user.name = str(claims["name"])[:120]
        try:
            db.commit()
        except IntegrityError:
            db.rollback()
            user = db.scalar(select(User).where(User.entra_subject == entra_subject))
            if not user:
                raise
        else:
            db.refresh(user)
        db.add(LoginHistory(user_id=user.id, event="login"))
        signed_token, refresh = create_auth_session(user, db)
        db.commit()
        redirect = sso_redirect(f"access_token={signed_token}")
        set_refresh_cookie(redirect, refresh)
        return redirect
    except Exception:
        db.rollback()
        logger.exception("Microsoft Entra sign-in failed")
        db.add(LoginHistory(event="failed_login"))
        db.commit()
        return sso_redirect("sso_error=authentication_failed")


@app.get("/health")
def health():
    return {"status": "ok", "service": "flexdesk-backend"}


def location_catalog_ready(db: Session) -> bool:
    locations = db.scalars(
        select(Location)
        .options(selectinload(Location.floors).selectinload(Floor.bays))
        .where(Location.name.in_(LOCATION_NAMES))
    ).all()
    if len(locations) != len(LOCATION_NAMES):
        return False
    if {location.name for location in locations} != set(LOCATION_NAMES):
        return False

    for location in locations:
        expected_floors = LOCATION_CATALOG[location.name]["floors"]
        floors = {floor.name: floor for floor in location.floors}
        if len(floors) != len(location.floors) or set(floors) != {
            floor["name"] for floor in expected_floors
        }:
            return False
        for floor_spec in expected_floors:
            bays = floors[floor_spec["name"]].bays
            if not set(floor_spec["bays"]).issubset(
                {bay.name for bay in bays}
            ):
                return False
    return True


def ordered_locations(db: Session) -> list[Location]:
    rows = db.scalars(
        select(Location).where(Location.name.in_(LOCATION_NAMES))
    ).all()
    order = {name: index for index, name in enumerate(LOCATION_NAMES)}
    return sorted(rows, key=lambda location: order[location.name])


@app.get("/api/v1/locations", response_model=list[LocationOut])
def locations(db: Session = Depends(get_db)):
    if not location_catalog_ready(db):
        return []
    return ordered_locations(db)


@app.get("/api/v1/locations/hierarchy")
def location_hierarchy(db: Session = Depends(get_db)):
    if not location_catalog_ready(db):
        return []
    locations = db.scalars(
        select(Location)
        .options(
            selectinload(Location.floors)
            .selectinload(Floor.bays)
            .selectinload(Bay.workspaces)
        )
        .where(Location.name.in_(LOCATION_NAMES))
    ).all()
    locations.sort(key=lambda location: LOCATION_NAMES.index(location.name))

    hierarchy = []
    for location in locations:
        office = LOCATION_CATALOG[location.name]
        floor_order = {floor["name"]: index for index, floor in enumerate(office["floors"])}
        floors_data = []
        for floor in sorted(location.floors, key=lambda item: floor_order[item.name]):
            floor_spec = office["floors"][floor_order[floor.name]]
            bay_order = {name: index for index, name in enumerate(floor_spec["bays"])}
            bays_data = [{
                "id": bay.id,
                "name": bay.name,
                "type": bay.bay_type,
                "workspaces": [{
                    "id": workspace.id,
                    "name": workspace.name,
                    "type": workspace.workspace_type,
                    "capacity": workspace.capacity,
                    "status": workspace.status,
                } for workspace in sorted(bay.workspaces, key=lambda item: item.id)],
            } for bay in sorted(
                (bay for bay in floor.bays if bay.name in bay_order),
                key=lambda item: bay_order[item.name],
            )]
            floors_data.append({
                "id": floor.id,
                "number": floor.floor_number,
                "name": floor.name,
                "bays": bays_data,
            })
        hierarchy.append({
            "id": location.id,
            "name": location.name,
            "city": location.city,
            "address": location.address,
            "floors": floors_data,
        })
    return hierarchy


@app.get("/api/v1/floors", response_model=list[FloorOut])
def floors(location_id: int | None = None, db: Session = Depends(get_db)):
    if not location_catalog_ready(db):
        return []
    query = select(Floor).order_by(Floor.id)
    if location_id:
        query = query.where(
            Floor.location_id == location_id,
            Floor.location_id.in_(
                select(Location.id).where(Location.name.in_(LOCATION_NAMES))
            ),
        )
    else:
        query = query.where(
            Floor.location_id.in_(
                select(Location.id).where(Location.name.in_(LOCATION_NAMES))
            )
        )
    return db.scalars(query).all()


@app.get("/api/v1/workspaces", response_model=list[WorkspaceOut])
def workspaces(db: Session = Depends(get_db)):
    if not location_catalog_ready(db):
        return []
    return db.scalars(
        select(Workspace)
        .where(
            Workspace.bay_id.in_(
                select(Bay.id)
                .join(Floor, Bay.floor_id == Floor.id)
                .join(Location, Floor.location_id == Location.id)
                .where(Location.name.in_(LOCATION_NAMES))
            )
        )
        .order_by(Workspace.id)
    ).all()


@app.get("/api/v1/workspaces/available", response_model=list[WorkspaceOut])
def available(
    booking_date: date,
    start_time: time = time(9, 0),
    end_time: time = time(17, 0),
    location_id: int | None = None,
    floor_id: int | None = None,
    bay_id: int | None = None,
    workspace_type: str | None = None,
    capacity: int = 1,
    required_facilities: list[str] = Query(default=[]),
    db: Session = Depends(get_db),
):
    normalized_type = (workspace_type or "").strip().lower()
    max_capacity = 2 if normalized_type == "focus room" else 20 if normalized_type in {"meeting room", "training room"} else None
    if max_capacity is not None and capacity > max_capacity:
        raise HTTPException(
            status_code=422,
            detail=f"{normalized_type.title()} capacity cannot exceed {max_capacity} people.",
        )
    criteria = WorkspaceSearch(booking_date=booking_date, start_time=start_time, end_time=end_time, location_id=location_id, floor_id=floor_id, bay_id=bay_id, workspace_type=workspace_type, capacity=capacity, required_facilities=required_facilities)
    return available_workspaces(db, criteria)


@app.post("/api/v1/bookings/batch")
def create_booking_batch(payload: BookingBatchCreate, user: User = Depends(current_user), db: Session = Depends(get_db)):
    if payload.end_time <= payload.start_time:
        raise HTTPException(400, "end_time must be later than start_time")
    if len(set(payload.workspace_ids)) != len(payload.workspace_ids):
        raise HTTPException(400, "Duplicate workspace IDs are not allowed")

    workspace_ids = sorted(payload.workspace_ids)
    locked_workspaces = db.scalars(
        select(Workspace)
        .where(Workspace.id.in_(workspace_ids))
        .order_by(Workspace.id)
        .with_for_update()
    ).all()
    if len(locked_workspaces) != len(set(payload.workspace_ids)):
        raise HTTPException(404, "One or more workspaces do not exist")
    validate_focus_room_duration(
        locked_workspaces,
        payload.start_time,
        payload.end_time,
    )

    criteria = WorkspaceSearch(
        booking_date=payload.booking_date,
        start_time=payload.start_time,
        end_time=payload.end_time,
    )
    available_ids = {workspace.id for workspace in available_workspaces(db, criteria)}
    unavailable = [workspace_id for workspace_id in payload.workspace_ids if workspace_id not in available_ids]
    if unavailable:
        raise HTTPException(409, {"code": "workspace_unavailable", "workspace_ids": unavailable})

    try:
        bookings = [
            Booking(
                user_id=user.id,
                workspace_id=workspace_id,
                booking_date=payload.booking_date,
                start_time=payload.start_time,
                end_time=payload.end_time,
                lunch=payload.lunch,
                snacks=payload.snacks,
            )
            for workspace_id in workspace_ids
        ]
        db.add_all(bookings)
        db.commit()
        for booking in bookings:
            db.refresh(booking)
        return [BookingOut.model_validate(booking) for booking in bookings]
    except IntegrityError:
        db.rollback()
        raise HTTPException(409, "One or more workspaces became unavailable")


@app.post("/api/v1/bookings/multi-day", response_model=list[BookingOut])
def create_multi_day_booking(
    payload: BookingMultiDayCreate,
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    if payload.end_time <= payload.start_time:
        raise HTTPException(400, "end_time must be later than start_time")
    if len(set(payload.workspace_ids)) != len(payload.workspace_ids):
        raise HTTPException(400, "Duplicate workspace IDs are not allowed")
    if len(set(payload.booking_dates)) != len(payload.booking_dates):
        raise HTTPException(400, "Duplicate booking dates are not allowed")
    if payload.booking_dates != sorted(payload.booking_dates):
        raise HTTPException(400, "Booking dates must be in chronological order")
    if any(booking_date.weekday() >= 5 for booking_date in payload.booking_dates):
        raise HTTPException(400, "Multi-day bookings can only include weekdays")

    workspace_ids = sorted(payload.workspace_ids)
    workspaces = db.scalars(
        select(Workspace)
        .where(Workspace.id.in_(workspace_ids))
        .order_by(Workspace.id)
        .with_for_update()
    ).all()
    if len(workspaces) != len(workspace_ids):
        raise HTTPException(404, "One or more workspaces do not exist")

    workspace_types = {
        getattr(workspace.workspace_type, "value", workspace.workspace_type)
        for workspace in workspaces
    }
    if workspace_types.issubset({"desk", "hot desk"}) and all(
        getattr(workspace.bay.bay_type, "value", workspace.bay.bay_type) == "open"
        for workspace in workspaces
    ):
        max_working_days = 10
    elif workspace_types == {"meeting room"}:
        max_working_days = 5
    else:
        raise HTTPException(
            400,
            "Multi-day bookings are available only for open-area desks and meeting rooms.",
        )
    if len(payload.booking_dates) > max_working_days:
        raise HTTPException(
            400,
            f"This workspace type allows up to {max_working_days} working days per booking.",
        )

    for booking_date in payload.booking_dates:
        criteria = WorkspaceSearch(
            booking_date=booking_date,
            start_time=payload.start_time,
            end_time=payload.end_time,
        )
        available_ids = {
            workspace.id for workspace in available_workspaces(db, criteria)
        }
        unavailable = [
            workspace_id
            for workspace_id in workspace_ids
            if workspace_id not in available_ids
        ]
        if unavailable:
            raise HTTPException(
                409,
                {
                    "code": "workspace_unavailable",
                    "booking_date": str(booking_date),
                    "workspace_ids": unavailable,
                },
            )

    bookings = [
        Booking(
            user_id=user.id,
            workspace_id=workspace_id,
            booking_date=booking_date,
            start_time=payload.start_time,
            end_time=payload.end_time,
            lunch=payload.lunch,
            snacks=payload.snacks,
        )
        for booking_date in payload.booking_dates
        for workspace_id in workspace_ids
    ]
    try:
        db.add_all(bookings)
        db.commit()
        for booking in bookings:
            db.refresh(booking)
    except IntegrityError:
        db.rollback()
        raise HTTPException(409, "One or more workspaces became unavailable")
    return bookings


@app.post("/api/v1/bookings", response_model=BookingOut, status_code=201)
def create_booking(payload: BookingCreate, user: User = Depends(current_user), db: Session = Depends(get_db)):
    criteria = WorkspaceSearch(booking_date=payload.booking_date, start_time=payload.start_time, end_time=payload.end_time)
    if payload.end_time <= payload.start_time:
        raise HTTPException(400, "end_time must be later than start_time")
    locked_workspace = db.scalar(select(Workspace).where(Workspace.id == payload.workspace_id).with_for_update())
    if not locked_workspace:
        raise HTTPException(404, "Workspace not found")
    validate_focus_room_duration(
        [locked_workspace],
        payload.start_time,
        payload.end_time,
    )
    if payload.workspace_id not in {workspace.id for workspace in available_workspaces(db, criteria)}:
        raise HTTPException(409, "Workspace is unavailable for the requested time")
    booking = Booking(user_id=user.id, **payload.model_dump())
    db.add(booking)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(409, "Workspace is unavailable for the requested time")
    db.refresh(booking)
    return booking


def validate_focus_room_duration(
    workspaces: list[Workspace],
    start_time: time,
    end_time: time,
) -> None:
    has_focus_room = any(
        getattr(workspace.workspace_type, "value", workspace.workspace_type) == "focus room"
        for workspace in workspaces
    )
    duration = datetime.combine(date.min, end_time) - datetime.combine(date.min, start_time)
    if has_focus_room and duration > FOCUS_ROOM_MAX_BOOKING:
        raise HTTPException(
            400,
            "Focus room bookings cannot exceed 4 hours.",
        )


@app.get("/api/v1/bookings", response_model=list[BookingOut])
def bookings(user: User = Depends(current_user), db: Session = Depends(get_db)):
    return db.scalars(select(Booking).where(Booking.user_id == user.id).order_by(Booking.booking_date.desc())).all()


@app.delete("/api/v1/bookings/{booking_id}")
def cancel_booking(booking_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    booking = db.scalar(select(Booking).where(Booking.id == booking_id, Booking.user_id == user.id).with_for_update())
    if not booking:
        raise HTTPException(404, "Booking not found")
    booking.status = "cancelled"
    db.commit()
    return {"id": booking.id, "status": booking.status}


@app.get("/api/v1/preferences", response_model=PreferenceOut)
def get_preferences(user: User = Depends(current_user), db: Session = Depends(get_db)):
    preference = db.scalar(select(Preference).where(Preference.user_id == user.id))
    if not preference:
        preference = Preference(user_id=user.id, preferred_facilities="")
        db.add(preference)
        db.commit()
        db.refresh(preference)
    return preference


@app.put("/api/v1/preferences", response_model=PreferenceOut)
def update_preferences(payload: PreferenceIn, user: User = Depends(current_user), db: Session = Depends(get_db)):
    preference = db.scalar(select(Preference).where(Preference.user_id == user.id)) or Preference(user_id=user.id)
    for key, value in payload.model_dump().items():
        setattr(preference, "preferred_facilities" if key == "preferred_facilities" else key, ",".join(value) if key == "preferred_facilities" else value)
    db.add(preference)
    db.commit()
    db.refresh(preference)
    return preference


@app.get("/api/v1/feedback/me")
def my_feedback_status(user: User = Depends(current_user), db: Session = Depends(get_db)):
    if user.role != UserRole.EMPLOYEE:
        raise HTTPException(status_code=403, detail="Employee access is required for the feedback survey.")
    feedback = db.scalar(select(UserFeedback).where(UserFeedback.user_id == user.id))
    return {
        "submitted": feedback is not None,
        "submitted_at": feedback.submitted_at if feedback else None,
    }


@app.post("/api/v1/feedback", status_code=201)
def submit_user_feedback(
    payload: UserFeedbackCreate,
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    if user.role != UserRole.EMPLOYEE:
        raise HTTPException(status_code=403, detail="Employee access is required for the feedback survey.")
    if db.scalar(select(UserFeedback.id).where(UserFeedback.user_id == user.id)):
        raise HTTPException(status_code=409, detail="You have already submitted feedback.")

    feedback = UserFeedback(
        user_id=user.id,
        satisfaction_rating=payload.satisfaction_rating,
        ease_rating=payload.ease_rating,
        task_completion=payload.task_completion,
        consent_version="feedback-2026-12-01",
    )
    db.add(feedback)
    try:
        db.commit()
        db.refresh(feedback)
    except IntegrityError as error:
        db.rollback()
        raise HTTPException(status_code=409, detail="You have already submitted feedback.") from error
    return {
        "submitted": True,
        "submitted_at": feedback.submitted_at,
        "message": "Thank you. Your voluntary feedback has been recorded.",
    }


@app.get("/api/v1/admin/user-feedback")
def admin_user_feedback_summary(
    _: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    response_count = db.scalar(select(func.count(UserFeedback.id))) or 0
    eligible_employees = db.scalar(
        select(func.count(User.id)).where(
            User.role == UserRole.EMPLOYEE,
            User.username.not_like("deleted_%"),
            or_(User.password_hash.is_not(None), User.entra_subject.is_not(None)),
        )
    ) or 0
    details_suppressed = response_count < 5

    average_satisfaction = None
    average_ease = None
    task_completion_distribution = None
    if not details_suppressed:
        average_satisfaction = db.scalar(select(func.avg(UserFeedback.satisfaction_rating)))
        average_ease = db.scalar(select(func.avg(UserFeedback.ease_rating)))
        completion_counts = db.execute(
            select(UserFeedback.task_completion, func.count(UserFeedback.id))
            .group_by(UserFeedback.task_completion)
        ).all()
        task_completion_distribution = {
            outcome: round(count / response_count * 100, 1)
            for outcome, count in completion_counts
        }

    return {
        "status": "collecting_responses" if details_suppressed else "aggregate_available",
        "survey_title": "FLEXDESK voluntary user feedback",
        "response_count": response_count,
        "eligible_employee_count": eligible_employees if not details_suppressed else None,
        "response_rate_percent": (
            round(response_count / eligible_employees * 100, 1)
            if not details_suppressed and eligible_employees
            else None
        ),
        "minimum_responses_for_summary": 5,
        "details_suppressed": details_suppressed,
        "average_satisfaction_rating": round(float(average_satisfaction), 2) if average_satisfaction is not None else None,
        "average_ease_rating": round(float(average_ease), 2) if average_ease is not None else None,
        "task_completion_distribution_percent": task_completion_distribution,
        "study_completed": False,
        "study_note": (
            "This summary contains voluntary survey responses only. It is not a formal usability study, "
            "and no conclusion about FLEXDESK user satisfaction is justified until real participants respond."
        ),
        "privacy_note": (
            "No individual responses are shown. Rating details and participation rates are withheld until "
            "at least five responses have been collected."
        ),
    }


@app.post("/api/v1/recommendations")
def recommendations(payload: RecommendationRequest, user: User = Depends(current_user), db: Session = Depends(get_db)):
    preference = db.scalar(select(Preference).where(Preference.user_id == user.id))
    candidates = available_workspaces(db, payload)

    history_rows = db.execute(
        select(Booking.workspace_id, func.count(Booking.id))
        .where(Booking.user_id == user.id, Booking.status == "confirmed")
        .group_by(Booking.workspace_id)
    ).all()
    historical_counts = {workspace_id: count for workspace_id, count in history_rows}

    ranked = []
    for workspace in candidates:
        score, reasons = workspace_recommendation(workspace, payload, preference, historical_counts)
        ranked.append({
            "workspace": WorkspaceOut.model_validate(workspace),
            "score": score,
            "reasons": reasons,
            "location_id": workspace.bay.floor.location_id,
            "location_name": workspace.bay.floor.location.name,
            "floor_id": workspace.bay.floor_id,
            "floor_name": workspace.bay.floor.name,
            "bay_id": workspace.bay_id,
            "bay_name": workspace.bay.name,
        })
    ranked.sort(key=lambda item: item["score"], reverse=True)
    return ranked[:payload.limit]


@app.get("/api/v1/predictions/demand")
def demand_prediction(
    location_id: int | None = None,
    floor_id: int | None = None,
    location: str | None = None,
    floor: str | None = None,
    horizon_days: int = Query(default=7, ge=1, le=30),
    _: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    """Forecast demand from confirmed booking history using recent and weekday trends."""
    if location:
        matched_location = db.scalar(select(Location).where(func.lower(Location.name) == location.strip().lower()))
        location_id = matched_location.id if matched_location else -1
    if floor:
        matched_floor_query = select(Floor).where(func.lower(Floor.name) == floor.strip().lower())
        if location_id:
            matched_floor_query = matched_floor_query.where(Floor.location_id == location_id)
        matched_floor = db.scalar(matched_floor_query)
        floor_id = matched_floor.id if matched_floor else -1

    today = date.today()
    recent_start = today - timedelta(days=7)
    prior_start = today - timedelta(days=14)
    history_start = today - timedelta(days=30)

    inventory_query = (
        select(Workspace.workspace_type, func.count(Workspace.id))
        .join(Bay, Workspace.bay_id == Bay.id)
        .join(Floor, Bay.floor_id == Floor.id)
        .join(Location, Floor.location_id == Location.id)
    )
    if location_id:
        inventory_query = inventory_query.where(Location.id == location_id)
    if floor_id:
        inventory_query = inventory_query.where(Floor.id == floor_id)
    inventory_rows = db.execute(inventory_query.group_by(Workspace.workspace_type)).all()

    booking_base = (
        select(Booking.booking_date, Workspace.workspace_type)
        .join(Workspace, Booking.workspace_id == Workspace.id)
        .join(Bay, Workspace.bay_id == Bay.id)
        .join(Floor, Bay.floor_id == Floor.id)
        .join(Location, Floor.location_id == Location.id)
        .where(
            Booking.status == "confirmed",
            Booking.booking_date >= history_start,
            Booking.booking_date <= today,
        )
    )
    if location_id:
        booking_base = booking_base.where(Location.id == location_id)
    if floor_id:
        booking_base = booking_base.where(Floor.id == floor_id)
    booking_rows = db.execute(booking_base).all()

    from collections import defaultdict
    recent = defaultdict(int)
    prior = defaultdict(int)
    history = defaultdict(int)
    weekday_history = defaultdict(lambda: defaultdict(int))
    for booking_date, workspace_type in booking_rows:
        history[workspace_type] += 1
        weekday_history[workspace_type][booking_date.weekday()] += 1
        if booking_date >= recent_start:
            recent[workspace_type] += 1
        elif booking_date >= prior_start:
            prior[workspace_type] += 1

    predictions = []
    for workspace_type, inventory in inventory_rows:
        recent_count = recent[workspace_type]
        prior_count = prior[workspace_type]
        history_count = history[workspace_type]
        recent_daily = recent_count / 7
        prior_daily = prior_count / 7

        if prior_count:
            trend_ratio = recent_daily / prior_daily
            trend_ratio = max(0.5, min(1.5, trend_ratio))
        elif recent_count:
            trend_ratio = 1.15
        else:
            trend_ratio = 1.0

        projected_next_7 = recent_count * trend_ratio
        predicted_demand = round(projected_next_7 * (horizon_days / 7), 2)
        utilization = round((recent_count / (inventory * 7) * 100), 2) if inventory else 0
        daily_forecast = []
        for offset in range(1, horizon_days + 1):
            forecast_date = today + timedelta(days=offset)
            weekday_average = weekday_history[workspace_type][forecast_date.weekday()] / 4
            base = weekday_average if weekday_average else recent_daily
            forecast_bookings = round(base * trend_ratio, 2)
            forecast_capacity = round(min(100, (forecast_bookings / inventory * 100) if inventory else 0), 2)
            daily_forecast.append({
                "date": str(forecast_date),
                "weekday": forecast_date.strftime("%A"),
                "predicted_bookings": forecast_bookings,
                "capacity_percent": forecast_capacity,
            })

        predicted_demand = round(sum(item["predicted_bookings"] for item in daily_forecast), 2)
        trend_percent = round((trend_ratio - 1) * 100, 1)
        if history_count >= 20:
            confidence = "high"
        elif history_count >= 7:
            confidence = "medium"
        else:
            confidence = "low"

        if predicted_demand >= inventory * horizon_days:
            demand_level = "very high"
        elif utilization >= 60:
            demand_level = "high"
        elif utilization >= 30:
            demand_level = "medium"
        else:
            demand_level = "low"

        predictions.append({
            "workspace_type": workspace_type,
            "inventory": inventory,
            "historical_bookings": history_count,
            "recent_7_day_bookings": recent_count,
            "previous_7_day_bookings": prior_count,
            "daily_average": round(recent_daily, 2),
            "predicted_demand": predicted_demand,
            "trend_percent": trend_percent,
            "utilisation_percent": utilization,
            "demand_level": demand_level,
            "history_volume": confidence,
            "confidence": confidence,
            "horizon_days": horizon_days,
            "daily_forecast": daily_forecast,
            "peak_day": max(daily_forecast, key=lambda item: item["predicted_bookings"])["weekday"] if daily_forecast else None,
            "forecast_from": str(today + timedelta(days=1)),
            "forecast_to": str(today + timedelta(days=horizon_days)),
            "forecast_method": "Heuristic weekday-average baseline with a capped recent-booking trend; not a trained model.",
            "utilisation_definition": "Recent confirmed booking records divided by catalog workspaces and 7 days; not time-weighted or live occupancy.",
        })

    predictions.sort(key=lambda item: (-item["predicted_demand"], item["workspace_type"]))
    return predictions


@app.get("/api/v1/predictions/validation")
def demand_validation(_: User = Depends(require_admin), db: Session = Depends(get_db)):
    """Evaluate demand and recommendation baselines using confirmed booking holdouts."""
    import math
    from collections import defaultdict

    rows = db.execute(
        select(
            Booking.booking_date,
            Booking.user_id,
            Booking.workspace_id,
            Workspace.workspace_type,
        )
        .join(Workspace, Booking.workspace_id == Workspace.id)
        .where(
            Booking.status == "confirmed",
            Booking.booking_date >= date.today() - timedelta(days=120),
        )
        .order_by(Booking.booking_date)
    ).all()

    total_confirmed = len(rows)
    distinct_dates = len({row[0] for row in rows})
    date_min = min((row[0] for row in rows), default=None)
    date_max = max((row[0] for row in rows), default=None)
    sufficient_history = total_confirmed >= 56 and distinct_dates >= 28

    mae_values = []
    rmse_values = []
    folds = 0
    if rows:
        daily_counts = defaultdict(int)
        for booking_date, _, _, _ in rows:
            daily_counts[booking_date] += 1

        available_dates = sorted(daily_counts)
        if len(available_dates) >= 35:
            first = available_dates[0]
            fold_start = first + timedelta(days=28)
            fold_end = available_dates[-1] - timedelta(days=6)
            while fold_start <= fold_end:
                test_end = fold_start + timedelta(days=6)
                training_dates = [
                    booking_date for booking_date in daily_counts
                    if fold_start - timedelta(days=28) <= booking_date < fold_start
                ]
                if training_dates:
                    weekday_training = defaultdict(list)
                    for training_date in training_dates:
                        weekday_training[training_date.weekday()].append(daily_counts[training_date])
                    for offset in range(7):
                        test_date = fold_start + timedelta(days=offset)
                        if test_date > test_end:
                            break
                        actual = daily_counts[test_date]
                        weekday_values = weekday_training[test_date.weekday()]
                        predicted = (
                            sum(weekday_values) / len(weekday_values)
                            if weekday_values
                            else sum(daily_counts[d] for d in training_dates) / len(training_dates)
                        )
                        mae_values.append(abs(actual - predicted))
                        rmse_values.append((actual - predicted) ** 2)
                    folds += 1
                fold_start += timedelta(days=7)

    mae = round(sum(mae_values) / len(mae_values), 3) if mae_values else None
    rmse = round(math.sqrt(sum(rmse_values) / len(rmse_values)), 3) if rmse_values else None

    user_history = defaultdict(list)
    for booking_date, user_id, workspace_id, _ in rows:
        user_history[user_id].append((booking_date, workspace_id))

    candidate_workspace_ids = db.scalars(select(Workspace.id)).all()
    candidate_workspace_ids = list(candidate_workspace_ids)

    precision_hits = 0
    eligible_users = 0
    for history in user_history.values():
        history.sort()
        if len(history) < 3:
            continue
        eligible_users += 1
        held_out_id = history[-1][1]
        training_counts = defaultdict(int)
        for _, workspace_id in history[:-1]:
            training_counts[workspace_id] += 1
        ranked_candidates = sorted(
            candidate_workspace_ids,
            key=lambda workspace_id: (-training_counts[workspace_id], workspace_id),
        )[:5]
        if held_out_id in ranked_candidates:
            precision_hits += 1

    precision_at_5 = round(precision_hits / eligible_users, 3) if eligible_users else None

    if not sufficient_history:
        status = "insufficient_real_booking_data"
    elif folds >= 2:
        status = "validated"
    else:
        status = "insufficient_history_for_rolling_validation"

    return {
        "status": status,
        "history_source": "representative_synthetic_database_history",
        "production_ready": False,
        "data_provenance_note": "Representative synthetic booking history; these records do not represent live building occupancy or operational usage.",
        "production_readiness_note": "Not production-ready. Evaluation on real, governed historical booking and recommendation outcome data is required.",
        "model_type": "rule-based weekday-average demand baseline + historical workspace affinity",
        "learned_model": False,
        "evaluation_window_days": 120,
        "total_confirmed_bookings": total_confirmed,
        "distinct_booking_dates": distinct_dates,
        "date_from": str(date_min) if date_min else None,
        "date_to": str(date_max) if date_max else None,
        "sufficient_history": sufficient_history,
        "minimum_confirmed_bookings": 56,
        "minimum_distinct_dates": 28,
        "rolling_folds": folds,
        "mae": mae,
        "rmse": rmse,
        "recommendation_precision_at_5": precision_at_5,
        "recommendation_hit_rate_at_5": precision_at_5,
        "eligible_users": eligible_users,
        "recommendation_metric_note": "Leave-one-booking-out hit rate: the held-out workspace appears among the top five for this user. It is not a learned-model accuracy score.",
        "eligible_user_note": (
            f"Based on {eligible_users} eligible users; this small synthetic sample is descriptive only and does not establish real-world accuracy."
        ),
        "methodology": {
            "demand": "28-day weekday-average baseline with 7-day rolling holdouts",
            "recommendation": "Leave-most-recent-booking-out hit rate at five; repeated workspace is relevant",
            "data_source": "Confirmed bookings in the representative synthetic validation database; cancelled bookings excluded",
        },
    }


@app.post("/api/v1/optimization/allocate")
def optimize_workspace(payload: OptimizationRequest, user: User = Depends(current_user), db: Session = Depends(get_db)):
    """Apply hard allocation constraints, then rank feasible rooms for group booking."""
    allowed_types = {"meeting room", "focus room", "collaboration space", "private workspace", "training room"}
    search = WorkspaceSearch(
        booking_date=payload.booking_date,
        start_time=payload.start_time,
        end_time=payload.end_time,
        location_id=payload.location_id,
        floor_id=payload.floor_id,
        bay_id=payload.bay_id,
        workspace_type=payload.workspace_type,
        capacity=payload.group_size,
        required_facilities=payload.required_facilities,
    )
    candidates = available_workspaces(db, search)

    feasible = []
    for workspace in candidates:
        workspace_type = workspace.workspace_type.value if hasattr(workspace.workspace_type, "value") else str(workspace.workspace_type)
        if workspace_type not in allowed_types:
            continue
        if workspace.capacity < payload.group_size:
            continue

        booking_count = db.scalar(
            select(func.count(Booking.id)).where(
                Booking.workspace_id == workspace.id,
                Booking.status == "confirmed",
                Booking.booking_date >= date.today() - timedelta(days=30),
            )
        ) or 0

        capacity_slack = workspace.capacity - payload.group_size
        exact_capacity = 1 if capacity_slack == 0 else 0
        score = 100 - min(capacity_slack * 5, 30) - min(booking_count * 2, 20)
        score += exact_capacity * 10
        reasons = ["Capacity satisfies the group size"]
        if exact_capacity:
            reasons.append("Capacity matches the group size exactly")
        if booking_count == 0:
            reasons.append("Low recent utilisation")
        elif booking_count <= 5:
            reasons.append("Good recent availability")
        if payload.required_facilities:
            matched = [
                facility for facility in payload.required_facilities
                if getattr(workspace, FACILITY_ATTRIBUTES.get(facility.lower(), ""), False)
            ]
            reasons.append("Has required facilities: " + ", ".join(matched))

        feasible.append({
            "workspace": WorkspaceOut.model_validate(workspace),
            "score": max(0, min(100, score)),
            "reasons": reasons[:3],
            "group_size": payload.group_size,
            "capacity_slack": capacity_slack,
            "recent_booking_count": booking_count,
            "location_name": workspace.bay.floor.location.name,
            "floor_name": workspace.bay.floor.name,
            "bay_name": workspace.bay.name,
        })

    feasible.sort(key=lambda item: (item["capacity_slack"], -item["score"]))
    return {
        "constraints": {
            "group_size": payload.group_size,
            "workspace_type": payload.workspace_type,
            "required_facilities": payload.required_facilities,
            "booking_date": str(payload.booking_date),
            "start_time": str(payload.start_time),
            "end_time": str(payload.end_time),
        },
        "allocation_count": len(feasible[:payload.limit]),
        "allocations": feasible[:payload.limit],
        "ranking_method": "hard constraints followed by a rule-based capacity and recent-booking score",
        "learned_model": False,
        "message": f"Found {len(feasible)} suitable room option{'s' if len(feasible) != 1 else ''}. Confirm a room to complete the booking.",
    }


@app.post("/api/v1/assistant/query")
def assistant(payload: AssistantRequest, user: User = Depends(current_user), db: Session = Depends(get_db)):
    criteria = parse_assistant_query(db, payload.query)
    if criteria.end_time <= criteria.start_time:
        raise HTTPException(
            status_code=400,
            detail="End time must be later than start time. Overnight reservations are not supported; choose a same-day time range.",
        )
    time_assumption = None
    if not assistant_query_has_time(payload.query):
        time_assumption = "No time was stated; the search uses the default 09:00-17:00."
    preference = db.scalar(select(Preference).where(Preference.user_id == user.id))
    options = available_workspaces(db, criteria)

    history_rows = db.execute(
        select(Booking.workspace_id, func.count(Booking.id))
        .where(Booking.user_id == user.id, Booking.status == "confirmed")
        .group_by(Booking.workspace_id)
    ).all()
    historical_counts = {workspace_id: count for workspace_id, count in history_rows}

    room_types = {"meeting room", "focus room", "collaboration space", "private workspace", "training room"}
    if criteria.workspace_type in room_types or criteria.capacity > 1:
        optimization = optimize_workspace(
            OptimizationRequest(
                booking_date=criteria.booking_date,
                start_time=criteria.start_time,
                end_time=criteria.end_time,
                location_id=criteria.location_id,
                floor_id=criteria.floor_id,
                bay_id=criteria.bay_id,
                workspace_type=criteria.workspace_type,
                capacity=criteria.capacity,
                required_facilities=criteria.required_facilities,
                group_size=max(criteria.capacity, 1),
                limit=10,
            ),
            user,
            db,
        )
        ranked = optimization["allocations"]
        if ranked:
            answer = f"The optimization engine found {len(ranked)} room option{'s' if len(ranked) != 1 else ''} that satisfy the group size, facilities and availability constraints."
        else:
            answer = "No room satisfies every hard constraint. Try a smaller group, another location, or fewer facilities."
        return {
            "answer": answer,
            "criteria": criteria.model_dump(mode="json"),
            "recommendations": ranked,
            "optimization": optimization,
            "interpretation_method": "keyword_and_pattern_parser",
            "learned_model": False,
            "time_assumption": time_assumption,
        }

    ranked = []
    for workspace in options:
        score, reasons = workspace_recommendation(workspace, criteria, preference, historical_counts)
        ranked.append({
            "workspace": WorkspaceOut.model_validate(workspace),
            "score": score,
            "reasons": reasons,
            "location_name": workspace.bay.floor.location.name,
            "floor_name": workspace.bay.floor.name,
            "bay_name": workspace.bay.name,
        })
    ranked.sort(key=lambda item: item["score"], reverse=True)
    ranked = ranked[:10]

    if ranked:
        answer = f"I found {len(ranked)} available workspace{'s' if len(ranked) != 1 else ''} for {criteria.booking_date.strftime('%d %b %Y')} from {criteria.start_time.strftime('%H:%M')} to {criteria.end_time.strftime('%H:%M')}."
    else:
        answer = "I could not find an available workspace matching every detail. Try another time, location, or workspace type."

    return {
        "answer": answer,
        "criteria": criteria.model_dump(mode="json"),
        "recommendations": ranked,
        "interpretation_method": "keyword_and_pattern_parser",
        "learned_model": False,
        "time_assumption": time_assumption,
    }


@app.get("/api/v1/analytics/utilisation")
def utilisation(db: Session = Depends(get_db)):
    total = db.scalar(select(func.count(Workspace.id))) or 0
    booked = db.scalar(select(func.count(func.distinct(Booking.workspace_id))).where(Booking.status == "confirmed")) or 0
    return {
        "workspace_count": total,
        "booked_workspace_count": booked,
        "utilisation_percent": round(booked / total * 100, 2) if total else 0,
        "booking_count": db.scalar(select(func.count(Booking.id)).where(Booking.status == "confirmed")) or 0,
        "method": "Count ratio of distinct workspaces with confirmed bookings to total catalog workspaces.",
        "real_time": False,
        "time_weighted": False,
        "sensor_based": False,
    }
