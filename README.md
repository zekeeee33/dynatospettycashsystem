# Dynatos Petty Cash Management System

A Flask financial control application for petty cash funds, vouchers, replenishments, liquidation,
cash advances, ledger postings, document handling, role-based access, and audit history.

## Run locally

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
python app.py
```

Open <http://127.0.0.1:5000>. Local development runs with Flask's debug reloader by default:
Python changes restart the server automatically, and template/static changes take effect on refresh.
Stopping or restarting Flask invalidates existing sign-ins; users must log in again. Use
`FLASK_DEBUG=0` to disable the reloader. Demo accounts are disabled by default. Set `PCMS_DEMO_MODE=1`
only for a disposable local environment that should seed demo accounts. The login form never
prefills usernames or passwords. The UI offers light pastel and dark themes and remembers the
selected theme in the browser.

## Data storage

SQLite is the default for local development. To use PostgreSQL, set `DATABASE_URL` (or
`SUPABASE_DB_URL`) to a PostgreSQL connection string and apply `schema.sql` before starting Flask.
PostgreSQL startup seeds roles and permissions, creates the notification table if it is missing,
and ensures replenishment-document compatibility columns exist. It does not apply or migrate the
rest of the schema. The app uses a direct database connection and applies authorization in Flask.

The Supabase `/rest/v1/` URL and anon/service-role API keys are **not** PostgreSQL connection
credentials and cannot be used as `DATABASE_URL`. Obtain the connection string from the Supabase
project's Database settings. Use the project SQL editor to apply `schema.sql`. `SUPABASE_URL`, if
used for Auth or Storage, is the project root URL, not a `/rest/v1/` URL. Keep all database
credentials and the Supabase service-role key server-side; never expose or commit them.
PCMS tables are created in a dedicated `pcms` schema to avoid colliding with existing Supabase
tables. In this schema, `pcms.users.id` is PCMS's internal numeric key; the Supabase Auth UUID is
stored separately as `pcms.users.auth_user_id`. `auth.users` and any existing `public.users` table
are left untouched. The app sets its PostgreSQL search path to `pcms,public,extensions`.

## Production deployment

Production startup requires a PostgreSQL connection with TLS, a strong secret, demo mode disabled,
the allowed hostname(s), an HTTPS public URL for voucher verification links, and private persistent
document storage. The production WSGI server is Waitress, not Flask's development server. Run
Waitress behind an HTTPS reverse proxy and restrict its network access.

Example environment configuration (replace placeholders; do not commit secrets):

```dotenv
APP_ENV=production
SECRET_KEY=<at-least-32-random-characters>
PCMS_DEMO_MODE=0
DATABASE_URL=<server-side-postgresql-connection-string>
DATABASE_SSLMODE=require
TRUSTED_HOSTS=pcms.example.com
PUBLIC_BASE_URL=https://pcms.example.com
UPLOAD_FOLDER=D:\pcms-private-uploads
COOKIE_SECURE=1
```

For local Supabase Auth, copy `.env.example` to `.env` and fill only the Supabase values.
Keep `SUPABASE_SERVICE_ROLE_KEY` server-only and never commit `.env`. Obtain the project URL
and anon key from Supabase Project Settings > API, and obtain the service-role key only from
the secured project settings. Restart the app after changing `.env`.

Apply `schema.sql`, then bootstrap the first Operations Manager from a secured terminal. The
password prompt is hidden and the command refuses to create a second active manager:

```powershell
flask --app app create-admin
waitress-serve --listen=127.0.0.1:8080 --call app:create_app
```

For a Supabase Auth account that already exists, link it instead of creating a duplicate. Run the
command once per account; it finds the Auth user by email using the server-side service-role key,
creates or updates the PCMS profile and role, and does not change or request the Supabase password:

```powershell
flask --app app link-supabase-user
```

Link the manager account first, then the accountant and cashier accounts. Assign the cashier to an
active fund from PCMS after the manager signs in; cashier access is intentionally not granted to
any fund automatically.

If Supabase Auth is enabled, configure its URL and anon key; the service-role key is required
server-side to provision the initial Auth user and use Supabase Storage. Create a private bucket
named `pcms-private` before enabling storage, or set `SUPABASE_STORAGE_BUCKET` to the name of the
private bucket you created. Never paste or publish the service-role key.

Schema and workflows have passed integration tests against a PostgreSQL-compatible test server,
but have not been independently validated against the live Supabase project. Verify schema
application, real database connectivity, RLS behavior, storage policies, backups, and reverse-proxy
configuration before handling real financial records. The `/healthz` endpoint checks database
availability. Production startup enforces TLS for PostgreSQL, secure cookies, trusted hosts, and
HTTPS verification links, and adds security response headers. Sign-in is temporarily throttled
after eight failed attempts for the same account and client IP within 15 minutes.

## Financial controls

- Voucher releases post exactly once to the cash ledger.
- Cashiers and Accountants can prepare replenishment slips for Operations Manager approval; the
  Operations Manager can also prepare and directly authorize a management-initiated slip.
- Every replenishment uses the official slip, a unique control number, an approved source
  classification, and supporting documents before approval or authorization.
- The Cashier records the actual amount received. An independent Accountant verifies the source,
  receipt, and documents before the received amount posts to the petty cash ledger.
- Operations Managers can approve a full cash advance, approve a reduced amount with remarks, or
  decline it with a reason; each decision is audited and the requester is notified.
- The Operations Manager dashboard monitors initiation, approval, receipt, validation, and posting
  with initiator, business-center, date, and status filters.
- The in-app notification inbox alerts requesters and relevant reviewers about submissions,
  approvals, declines, returns, and voucher adjustments; each user can manage only their own read
  status. Optional sound alerts can be enabled or muted from the top bar and play when new
  notifications arrive while the app is open. Unread counts poll every five seconds, and an open
  inbox refreshes silently when notifications change. Click the sound control once in each browser
  tab to activate audio; background polling never attempts to start audio without that gesture.
- Approved, released, and received values are stored permanently.
- A user cannot approve their own voucher or replenishment.
- Cashiers can only access their assigned fund.
- Declines and variance explanations require remarks.
- Soft workflow states and permanent audit history prevent silent deletion.

## Tests

```powershell
python -m unittest -v
```

PostgreSQL integration tests require a **disposable** database with `schema.sql` applied. They
truncate all application tables in that database before each test:

```powershell
$env:PCMS_TEST_DATABASE_URL = "postgresql://..."
python -m unittest -v test_app.PostgresAcceptanceTests
```

