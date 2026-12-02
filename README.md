# FLEXDESK Backend

FastAPI REST backend for the FLEXDESK smart workspace booking POC. It uses PostgreSQL, SQLAlchemy, Pydantic, and Uvicorn.

## Requirements

- Python 3.11+
- PostgreSQL running locally
- Database password configured in `.env`

## Install

From this directory:

```powershell
py -3.11 -m venv .venv311
.\.venv311\Scripts\python.exe -m pip install -r requirements.txt
```

## Automated backend tests

Run the API integration, authorization, concurrency, and migration tests from this directory:

```powershell
.\.venv311\Scripts\python.exe -m unittest discover -s tests -v
```

By default, API tests use a temporary SQLite database; the database-repository test also verifies that its PostgreSQL-only enum migration refuses SQLite. For PostgreSQL row-lock concurrency coverage, set `FLEXDESK_TEST_DATABASE_URL` to an **empty, disposable PostgreSQL database** before running the suite. The tests verify that it is empty, create the schema, and remove that schema afterward. Never point this variable at a development or production database.

## Security controls and database migration

Apply backend migrations from this directory after configuring `DATABASE_URL`:

```powershell
.\.venv311\Scripts\python.exe -m alembic upgrade head
```

Authentication uses 15-minute bearer tokens and a rotating, HTTP-only refresh cookie. Sessions expire after 7 days of inactivity and have a 30-day maximum lifetime; logout, administrator password resets, and employee password changes revoke sessions (password changes keep the current session active). An administrator's **Reset password** action sets the temporary password `Desk123#` and revokes the employee's sessions; the employee should sign in with it and immediately change it from **My Bookings**. Login and password-management attempts are rate-limited per client IP and account. Password setup and forgotten-password resets require administrator verification; employees can change their own password after confirming the current password. Set a stable, private `AUTH_TOKEN_SECRET` of at least 32 characters, set `SSO_COOKIE_SECURE=true` behind HTTPS, and configure exact browser origins in comma-separated `CORS_ALLOWED_ORIGINS` when the frontend is hosted outside the local development origins. In local development, use one hostname consistently (`localhost` or `127.0.0.1`) for the frontend, `VITE_API_URL`, and `MICROSOFT_REDIRECT_URI` so the refresh cookie is sent correctly. Admin employee, booking, and workspace changes are recorded in the protected audit log.

## Data retention and privacy

The backend purges expired refresh-session records 30 days after expiration or revocation, rate-limit buckets after 1 day, login history after 1 year, and administrator audit events after 2 years. Cleanup runs at startup and every 24 hours; an administrator can review eligible counts and run cleanup immediately from **Administration → Privacy & Retention**. Booking history is not automatically purged.

Employees can download a JSON export of their profile, preferences, server-side bookings and login history from **My Bookings → Privacy controls**; the browser adds its locally saved booking copy to the export. They can also request account deletion there. Deletion removes preferences and authentication sessions, clears the account's identifying fields and password, detaches login/audit actor history, and anonymizes employee- and booking-target audit details. Booking rows remain linked to the anonymized account to preserve operational history. Administrator accounts must be managed by an administrator and cannot use self-service deletion. Local browser copies on other devices cannot be remotely removed, so users should clear those devices separately. Sensitive API responses are marked `Cache-Control: no-store`.

Voluntary user feedback is available in **My Bookings** through `GET /api/v1/feedback/me` and `POST /api/v1/feedback`. The survey asks satisfaction (1–5), ease of task completion (1–5), and whether the intended task was completed; consent is required, participation is optional, and there is no free-text field. One response per employee account is allowed. Responses cannot be edited or withdrawn separately after submission; deleting the account removes the linked response. Responses are included in the employee's personal-data export and purged after one year. `GET /api/v1/admin/user-feedback` returns aggregate-only results to administrators; individual responses are never returned by that endpoint, and rating/participation details are suppressed until at least five responses are collected.

Collecting survey responses is not the same as conducting a formal user study. The survey supports initial satisfaction measurement but does not recruit participants, establish a representative sample, or prove usability. Do not claim study completion or user satisfaction conclusions until genuine participant responses have been collected and the sample and method are reviewed.

## Environment

The backend `.env` contains the PostgreSQL connection. The password is requested as hidden input by `start-flexdesk.ps1` and is not stored in the file.

```env
DATABASE_URL=postgresql+psycopg://postgres@127.0.0.1:5432/flexdesk
MICROSOFT_TENANT_ID=
MICROSOFT_CLIENT_ID=
MICROSOFT_CLIENT_SECRET=
MICROSOFT_REDIRECT_URI=http://127.0.0.1:8002/api/v1/auth/sso/callback
FRONTEND_URL=http://localhost:5174
AUTH_TOKEN_SECRET=
SSO_SESSION_SECRET=
SSO_COOKIE_SECURE=false
```

Register a single-tenant Microsoft Entra ID app with a Web redirect URI matching `MICROSOFT_REDIRECT_URI`. Set the tenant ID, client ID, client secret, and two independently generated random secrets in `.env`. Set `ALLOW_DEMO_AUTH=false` when using SSO. Set `SSO_COOKIE_SECURE=true` when deployed over HTTPS. Never commit `.env` or share the client secret.

## Start FLEXDESK

```powershell
..\start-flexdesk.ps1
```

Backend URL: `http://127.0.0.1:8002`

Interactive API documentation: `http://127.0.0.1:8002/docs`

Health check: `http://127.0.0.1:8002/health`

## Seed screenshot locations

The 24-location catalog in `app/location_catalog.py` and its workspaces are seeded sample records for the prototype. They are not synchronized with building-management systems and do not provide live physical occupancy. Availability checks only FLEXDESK workspace status and confirmed booking rows for the requested interval.

From this directory, enter the PostgreSQL password at the hidden prompt to synchronize the 24-location master catalog and ensure the administrator account exists. The admin password is stored as a salted hash. Entries outside the catalog are removed, along with bookings tied to their workspaces; employee accounts and preferences are preserved:

```powershell
$securePassword = Read-Host 'PostgreSQL password for user postgres (hidden input)' -AsSecureString
$passwordPointer = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($securePassword)
try {
    $env:PGPASSWORD = [Runtime.InteropServices.Marshal]::PtrToStringBSTR($passwordPointer)
    & '.\.venv311\Scripts\python.exe' seed.py --locations-only
} finally {
    Remove-Item Env:PGPASSWORD -ErrorAction SilentlyContinue
    [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($passwordPointer)
}
```

## Remove all location data

To permanently delete every location, floor, bay, workspace, and booking attached to those workspaces while keeping user accounts and preferences, run this from the backend directory:

```powershell
.\.venv311\Scripts\python.exe clear_locations.py --confirm
```

The command prompts for the PostgreSQL password using hidden input.

## Login

Sign in with your employee ID and password at `POST /api/v1/auth/login`; password hashes are salted. Password setup and forgotten-password resets require administrator verification. Employees can change an existing password from My Bookings after confirming their current password. Login, failed-login, logout, password-reset, and password-change events are stored in `login_history`. The administrator can view employees, bookings, login history, and workspace inventory from the protected Admin page; every `/api/v1/admin/*` route checks the account role on the server.

The frontend keeps the returned bearer token for the browser session and sends it with API requests. Use the Logout button to end the frontend session. If `AUTH_TOKEN_SECRET` is not set, a random signing secret is generated for the backend process and tokens are invalidated when it restarts; set a persistent secret for sessions that should survive restarts.

Employees can create an account from **Create an employee account** on the login page or `POST /api/v1/auth/register`. Registration accepts a 5-digit employee ID, name, and password; employee IDs must be unique, new accounts always receive the employee role, and passwords are validated and hashed by the backend before storage. Registration is rate-limited. Open registration does not verify ownership of an employee ID, so deployments that require verified employee identities should restrict registration or use an invitation/SSO flow. Login, failed-login, logout, password-reset, and password-change events are retained in login history.

Hyderabad–Argus Block has open desks, one focus room, and one meeting room on each of its three floors. The catalog bay names must match the seeded database names so the location hierarchy and availability APIs include those rooms.

Room searches let employees select the number of people: focus rooms support up to 2 people, while meeting and training rooms support up to 20. Each office location has two training rooms on its first catalog floor; the booking page's **Locations with training rooms** selector jumps directly to that floor and bay. The availability, recommendation, and optimization APIs enforce the same room limits.

Map bookings persist lunch and snacks as booking add-ons. Employees can save workspace preferences from **My Bookings**; these preferences feed the recommendation scoring service. The training-room shortcut provides an inline retry when hierarchy data is unavailable or has not loaded yet.

Open-area desks can be booked for up to 10 working days, and meeting rooms for up to 5 working days. The employee selects a date range and FLEXDESK creates a separate booking for the same workspace and time on each weekday, skipping weekends and configured frontend holidays. The authenticated `POST /api/v1/bookings/multi-day` endpoint accepts the workspace IDs, ordered weekday dates, and shared time/add-on values; it checks availability for every date and saves the full request atomically.

The floor-map drawing is illustrative, not an architectural or fire-safety plan, and its visual arrangement may not correspond one-to-one with the workspace catalog. Booking creation always targets a backend workspace ID. Admin demand validation uses representative synthetic booking history, explicitly returns `production_ready: false`, and must not be interpreted as production evidence. Forecast values and the validation-window record counts are exploratory prototype outputs, not live occupancy.

## Intelligence and analytics limitations

FLEXDESK currently uses deterministic rules, not trained machine-learning models. Workspace recommendations rank available workspaces using request criteria, saved preferences, and confirmed booking counts. Group-room allocation first enforces hard constraints, then applies a rule-based score. The assistant parses known keywords and patterns; it is not an LLM. When no time is stated, it searches 09:00-17:00 and returns that assumption with the response.

Demand estimates use a weekday-average baseline and a capped trend from recent confirmed booking counts. The displayed history-volume category is only a count-based proxy, not statistical confidence. The 7-day booking-rate figure normalizes booking records by catalog workspace count and seven days; it is not a time-weighted occupancy percentage and uses no sensors. The utilisation API likewise reports a count ratio, not live occupancy.

Recommendation evaluation is a leave-one-booking-out hit rate at five, retained under the legacy `recommendation_precision_at_5` response key for compatibility and also exposed as `recommendation_hit_rate_at_5`. It measures whether one held-out workspace appears in the user's top five, not general model accuracy. The report includes the eligible-user count because results on a small synthetic sample are descriptive only. Improving these features with trained models requires governed real-world historical outcomes and dedicated evaluation data; LLM integration also requires an explicitly configured provider.

Focus-room bookings are limited to a maximum of 4 hours. The booking form prevents longer and all-day focus-room requests, and both single and batch booking API routes enforce the same limit.

## Main API areas

- Locations, floors, bays, and workspaces
- Workspace availability
- Booking creation and cancellation
- Booking history
- User preferences
- Recommendations and demand prediction
- Workspace assistant queries
- Utilization analytics
