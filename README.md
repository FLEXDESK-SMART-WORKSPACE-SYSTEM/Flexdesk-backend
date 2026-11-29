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

Authentication uses 15-minute bearer tokens and a rotating, HTTP-only refresh cookie. Sessions expire after 7 days of inactivity and have a 30-day maximum lifetime; logout and administrator password resets revoke sessions. Login and password-management attempts are rate-limited per client IP and account. Password setup and resets require administrator verification. Set a stable, private `AUTH_TOKEN_SECRET` of at least 32 characters, set `SSO_COOKIE_SECURE=true` behind HTTPS, and configure exact browser origins in comma-separated `CORS_ALLOWED_ORIGINS` when the frontend is hosted outside the local development origins. In local development, use one hostname consistently (`localhost` or `127.0.0.1`) for the frontend, `VITE_API_URL`, and `MICROSOFT_REDIRECT_URI` so the refresh cookie is sent correctly. Admin employee, booking, and workspace changes are recorded in the protected audit log.

## Data retention and privacy

The backend purges expired refresh-session records 30 days after expiration or revocation, rate-limit buckets after 1 day, login history after 1 year, and administrator audit events after 2 years. Cleanup runs at startup and every 24 hours; an administrator can review eligible counts and run cleanup immediately from **Administration → Privacy & Retention**. Booking history is not automatically purged.

Employees can download a JSON export of their profile, preferences, server-side bookings and login history from **My Bookings → Privacy controls**; the browser adds its locally saved booking copy to the export. They can also request account deletion there. Deletion removes preferences and authentication sessions, clears the account's identifying fields and password, detaches login/audit actor history, and anonymizes employee- and booking-target audit details. Booking rows remain linked to the anonymized account to preserve operational history. Administrator accounts must be managed by an administrator and cannot use self-service deletion. Local browser copies on other devices cannot be remotely removed, so users should clear those devices separately. Sensitive API responses are marked `Cache-Control: no-store`.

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

Sign in with your employee ID and password at `POST /api/v1/auth/login`. Employees without a password can create one at `POST /api/v1/auth/password`; password hashes are salted. Login, failed-login, logout, and password-reset events are stored in `login_history`. The administrator can view employees, bookings, login history, and workspace inventory from the protected Admin page; every `/api/v1/admin/*` route checks the account role on the server.

The frontend keeps the returned bearer token for the browser session and sends it with API requests. Use the Logout button to end the frontend session. If `AUTH_TOKEN_SECRET` is not set, a random signing secret is generated for the backend process and tokens are invalidated when it restarts; set a persistent secret for sessions that should survive restarts.

Employees can create an account from **Create an employee account** on the login page or `POST /api/v1/auth/register`. Registration accepts a 5-digit employee ID, name, and password; employee IDs must be unique, new accounts always receive the employee role, and passwords are validated and hashed by the backend before storage. Registration is rate-limited. Open registration does not verify ownership of an employee ID, so deployments that require verified employee identities should restrict registration or use an invitation/SSO flow.

Hyderabad–Argus Block has open desks, one focus room, and one meeting room on each of its three floors. The catalog bay names must match the seeded database names so the location hierarchy and availability APIs include those rooms.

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
