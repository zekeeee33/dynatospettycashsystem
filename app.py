import csv
import click
import io
import json
import os
import re
import sqlite3
import secrets
import zipfile
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from functools import wraps
from pathlib import PurePosixPath

from flask import Flask, g, has_request_context, jsonify, redirect, render_template, request, send_file, session
from openpyxl import Workbook
from reportlab.lib.pagesizes import A4, landscape
from reportlab.graphics import renderPDF
from reportlab.graphics.barcode import qr
from reportlab.graphics.shapes import Drawing
from reportlab.pdfgen import canvas
from werkzeug.security import check_password_hash, generate_password_hash
from werkzeug.utils import secure_filename
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import Request, urlopen
from uuid import UUID

from dotenv import load_dotenv

load_dotenv()

app = Flask(__name__)
default_upload_folder = (
    os.path.join("/tmp", "pcms-uploads")
    if os.getenv("VERCEL")
    else os.path.join(app.root_path, "uploads")
)


def get_session_instance_id():
    configured_instance_id = os.getenv("SESSION_INSTANCE_ID")
    if configured_instance_id:
        return configured_instance_id
    if os.getenv("VERCEL") == "1":
        return os.getenv("VERCEL_URL") or os.getenv("VERCEL_DEPLOYMENT_ID") or secrets.token_urlsafe(32)
    return secrets.token_urlsafe(32)


IS_PRODUCTION = (
    os.getenv("APP_ENV", "").lower() == "production"
    or os.getenv("VERCEL_ENV", "").lower() in {"production", "preview"}
    or os.getenv("VERCEL") == "1"
)
configured_secret = os.getenv("SECRET_KEY")
if IS_PRODUCTION and (not configured_secret or len(configured_secret) < 32):
    raise RuntimeError("SECRET_KEY must be at least 32 characters in production")
if IS_PRODUCTION and os.getenv("PCMS_DEMO_MODE") != "0":
    raise RuntimeError("PCMS_DEMO_MODE=0 must be explicitly configured for production")
trusted_hosts = [host.strip() for host in os.getenv("TRUSTED_HOSTS", "").split(",") if host.strip()]
if not trusted_hosts and os.getenv("VERCEL"):
    vercel_host = (
        os.getenv("VERCEL_PROJECT_PRODUCTION_URL")
        or os.getenv("VERCEL_URL")
        or ""
    ).strip()
    if vercel_host:
        trusted_hosts = [vercel_host]
database_sslmode = os.getenv("DATABASE_SSLMODE", "require" if IS_PRODUCTION else "prefer")
public_base_url = os.getenv("PUBLIC_BASE_URL", "").rstrip("/")
if not public_base_url and os.getenv("VERCEL"):
    vercel_host = (
        os.getenv("VERCEL_PROJECT_PRODUCTION_URL")
        or os.getenv("VERCEL_URL")
        or ""
    ).strip()
    if vercel_host:
        public_base_url = f"https://{vercel_host}"
public_url_parts = urlsplit(public_base_url)
if IS_PRODUCTION and (not trusted_hosts or "*" in trusted_hosts):
    raise RuntimeError("TRUSTED_HOSTS must list the production hostname(s)")
if IS_PRODUCTION and database_sslmode not in {"require", "verify-ca", "verify-full"}:
    raise RuntimeError("DATABASE_SSLMODE must require TLS in production")
if IS_PRODUCTION and (
    public_url_parts.scheme != "https"
    or not public_url_parts.hostname
    or public_url_parts.username
    or public_url_parts.password
):
    raise RuntimeError("PUBLIC_BASE_URL must be an HTTPS URL in production")
app.config.update(
    SECRET_KEY=configured_secret or secrets.token_urlsafe(48),
    SESSION_INSTANCE_ID=get_session_instance_id(),
    APP_ENV="production" if IS_PRODUCTION else "development",
    DATABASE=os.getenv("DATABASE_PATH", os.path.join(app.root_path, "pcms.db")),
    DATABASE_URL=os.getenv("DATABASE_URL") or os.getenv("SUPABASE_DB_URL"),
    DATABASE_SSLMODE=database_sslmode,
    TRUSTED_HOSTS=trusted_hosts or None,
    PUBLIC_BASE_URL=public_base_url or "http://127.0.0.1:5000",
    UPLOAD_FOLDER=os.getenv("UPLOAD_FOLDER", default_upload_folder),
    MAX_CONTENT_LENGTH=15 * 1024 * 1024,
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=os.getenv(
        "COOKIE_SECURE",
        "1" if IS_PRODUCTION else "0",
    ) == "1",
    PREFERRED_URL_SCHEME="https" if IS_PRODUCTION else "http",
)
if IS_PRODUCTION and not app.config["DATABASE_URL"]:
    raise RuntimeError("DATABASE_URL must be configured for production PostgreSQL persistence")
if IS_PRODUCTION and os.getenv("COOKIE_SECURE", "1") != "1":
    raise RuntimeError("COOKIE_SECURE=1 is required for production")
if IS_PRODUCTION and not (
    (os.getenv("SUPABASE_URL") and os.getenv("SUPABASE_SERVICE_ROLE_KEY"))
    or os.getenv("UPLOAD_FOLDER")
):
    raise RuntimeError("Configure private Supabase Storage or a persistent UPLOAD_FOLDER in production")
os.makedirs(app.config["UPLOAD_FOLDER"], exist_ok=True)

MONEY = Decimal("0.01")
ROLES = ("OPERATIONS MANAGER", "ACCOUNTANT", "CASHIER")
VOUCHER_STATUSES = (
    "Draft", "Submitted", "Under Review", "Pending Approval", "Approved",
    "Declined", "For Adjustment", "Adjusted", "Ready for Release",
    "Released", "Pending Liquidation", "Partially Liquidated",
    "Liquidated", "Cancelled", "Voided",
)
DOCUMENT_CATEGORIES = (
    "Generated Voucher", "Signed Voucher", "Official Receipt", "Sales Invoice",
    "Delivery Receipt", "Supporting Documents", "Adjustment Documents", "Other Attachments",
)
PERMISSIONS = (
    "dashboard.view", "fund.view", "fund.manage", "voucher.view", "voucher.create",
    "voucher.submit", "voucher.review", "voucher.approve", "voucher.decline", "voucher.release",
    "voucher.adjust", "voucher.void", "voucher.verify_document", "replenishment.view",
    "replenishment.create", "replenishment.review", "replenishment.approve",
    "replenishment.receive", "replenishment.validate", "liquidation.prepare", "liquidation.review",
    "liquidation.validate", "cash_count.perform", "cash_count.verify",
    "cash_reconciliation.perform", "advance.view", "advance.create", "advance.approve",
    "advance.liquidate", "override.request", "override.authorize", "document.upload",
    "document.view", "document.download", "document.verify", "audit.view", "audit.export",
    "users.manage", "roles.manage", "settings.manage", "reports.view", "ledger.view", "ledger.reverse",
)
DEFAULT_ROLE_PERMISSIONS = {
    "OPERATIONS MANAGER": set(PERMISSIONS),
    "ACCOUNTANT": {
        "dashboard.view", "fund.view", "voucher.view", "voucher.create", "voucher.submit",
        "voucher.review", "voucher.adjust", "voucher.verify_document", "replenishment.view",
        "replenishment.create", "replenishment.validate", "liquidation.prepare", "liquidation.review", "cash_count.verify",
        "cash_reconciliation.perform", "advance.view", "advance.liquidate", "document.upload", "document.view",
        "document.download", "document.verify", "audit.view", "audit.export", "reports.view",
        "ledger.view",
    },
    "CASHIER": {
        "dashboard.view", "fund.view", "voucher.view", "voucher.create", "voucher.submit",
        "voucher.release", "replenishment.view", "replenishment.create", "replenishment.receive",
        "liquidation.prepare", "cash_count.perform", "advance.view", "advance.create",
        "advance.liquidate", "document.upload", "document.view", "document.download", "ledger.view",
    },
}


def money(value):
    if value is None:
        return Decimal("0")
    return Decimal(str(value)).quantize(MONEY, rounding=ROUND_HALF_UP)


@app.errorhandler(InvalidOperation)
def invalid_money_input(error):
    return jsonify(error="Monetary values must be valid decimal amounts"), 400


def valid_date(value):
    try:
        return date.fromisoformat(value).isoformat() == value
    except (TypeError, ValueError):
        return False


def utcnow():
    return datetime.now(timezone.utc).isoformat()


def has_permission(user, permission):
    row = query(
        "SELECT 1 FROM role_permissions WHERE role_name=? AND permission_name=?",
        (user["role"], permission),
        one=True,
    )
    return row is not None


def can_access_fund(user, fund_id):
    if user["role"] in ("OPERATIONS MANAGER", "ACCOUNTANT"):
        return query("SELECT 1 FROM petty_cash_funds WHERE id=?", (fund_id,), one=True) is not None
    return query(
        """SELECT 1 FROM petty_cash_funds f
        LEFT JOIN user_fund_assignments ufa ON ufa.fund_id=f.id AND ufa.user_id=?
        LEFT JOIN petty_cash_fund_assignments pfa ON pfa.fund_id=f.id AND pfa.user_id=? AND pfa.active=1
        WHERE f.id=? AND (f.assigned_cashier_id=? OR ufa.user_id IS NOT NULL OR pfa.user_id IS NOT NULL)""",
        (user["id"], user["id"], fund_id, user["id"]),
        one=True,
    ) is not None


def mandatory_document_requirements(category_id, business_center_id, amount):
    rows = query(
        """SELECT document_category,requirement FROM document_requirements
        WHERE transaction_type='cash_voucher' AND active=1
          AND (expense_category_id IS NULL OR expense_category_id=?)
          AND (business_center_id IS NULL OR business_center_id=?)
          AND CAST(minimum_amount AS NUMERIC)<=CAST(? AS NUMERIC)
          AND (maximum_amount IS NULL OR CAST(maximum_amount AS NUMERIC)>=CAST(? AS NUMERIC))
        ORDER BY ((expense_category_id IS NOT NULL)+(business_center_id IS NOT NULL)) DESC,
          updated_at DESC,id DESC""",
        (category_id, business_center_id, str(amount), str(amount)),
    )
    selected = {}
    for row in rows:
        selected.setdefault(row["document_category"], row["requirement"])
    return [category for category, requirement in selected.items() if requirement == "Mandatory"]


def ledger_balance(fund_id, db=None, through_date=None, before_date=None):
    database = db or get_db()
    sql = "SELECT debit,credit FROM cash_ledger WHERE fund_id=?"
    params = [fund_id]
    if through_date:
        sql += " AND transaction_date<=?"
        params.append(through_date)
    if before_date:
        sql += " AND transaction_date<?"
        params.append(before_date)
    rows = database.execute(sql + " ORDER BY transaction_date,id", params).fetchall()
    return sum((money(row["debit"]) - money(row["credit"]) for row in rows), Decimal("0.00"))


def post_ledger(fund_id, transaction_type, reference_type, reference_id, reference_number,
                cash_in="0.00", cash_out="0.00", actor_id=None, remarks=""):
    cash_in = money(cash_in)
    cash_out = money(cash_out)
    if cash_in < 0 or cash_out < 0 or (cash_in and cash_out):
        raise ValueError("Ledger entries must be one-directional non-negative movements")
    db = get_db()
    if getattr(db, "is_postgres", False):
        row = db.execute(
            """SELECT ledger_id,balance_after FROM post_cash_ledger(?,?,?,?,?,?,?,?,?)""",
            (fund_id, transaction_type, reference_type, reference_id, reference_number,
             str(cash_in), str(cash_out), actor_id or current_user()["id"], remarks),
        ).fetchone()
        return row["ledger_id"], money(row["balance_after"])
    current = ledger_balance(fund_id)
    after = current + cash_in - cash_out
    now = utcnow()
    cur = execute(
        """INSERT INTO cash_ledger(fund_id,transaction_date,transaction_type,reference_type,reference_id,
        reference_number,debit,credit,balance_after,actor_id,remarks,created_at)
        VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
        (fund_id, date.today().isoformat(), transaction_type, reference_type, reference_id,
         reference_number, str(cash_in), str(cash_out), str(after), actor_id or current_user()["id"],
         remarks, now),
    )
    execute("UPDATE petty_cash_funds SET current_balance=? WHERE id=?", (str(after), fund_id))
    return cur.lastrowid, after


class PostgresRow(dict):
    def __init__(self, row):
        super().__init__(
            (key, value.isoformat() if isinstance(value, (date, datetime)) else value)
            for key, value in row.items()
        )

    def __getitem__(self, key):
        if isinstance(key, int):
            return tuple(self.values())[key]
        return super().__getitem__(key)


class PostgresCursor:
    def __init__(self, cursor, lastrowid=None):
        self._cursor = cursor
        self.lastrowid = lastrowid
        self.rowcount = cursor.rowcount

    def fetchone(self):
        row = self._cursor.fetchone()
        return PostgresRow(row) if row is not None else None

    def fetchall(self):
        return [PostgresRow(row) for row in self._cursor.fetchall()]


class PostgresConnection:
    is_postgres = True
    _idless_tables = {
        "roles", "permissions", "role_permissions", "user_profiles",
        "user_fund_assignments", "user_business_center_assignments",
        "control_number_sequences",
    }

    def __init__(self, connection):
        self._connection = connection

    @staticmethod
    def _translate(sql):
        sql = re.sub(r"\?", "%s", sql)
        sql = re.sub(
            r"(%s)\s+IS\s+NULL\b",
            r"CAST(\1 AS TEXT) IS NULL",
            sql,
            flags=re.IGNORECASE,
        )
        sql = re.sub(r"\bchar\(\s*10\s*\)", "chr(10)", sql, flags=re.IGNORECASE)
        sql = re.sub(
            r"\bsubstr\(\s*([\w.]+)\s*,",
            r"substr(CAST(\1 AS TEXT),",
            sql,
            flags=re.IGNORECASE,
        )
        sql = re.sub(
            r"\(\((\w+) IS NOT NULL\)\s*\+\s*\((\w+) IS NOT NULL\)\)",
            r"(((\1 IS NOT NULL)::integer)+((\2 IS NOT NULL)::integer))",
            sql,
            flags=re.IGNORECASE,
        )
        replace = re.match(
            r"\s*INSERT\s+OR\s+REPLACE\s+INTO\s+(\w+)\s*\(([^)]+)\)(.*)",
            sql,
            flags=re.IGNORECASE | re.DOTALL,
        )
        if replace:
            table, columns, tail = replace.groups()
            keys = {
                "user_fund_assignments": ("user_id", "fund_id"),
                "petty_cash_fund_assignments": ("fund_id", "user_id"),
            }
            conflict = keys.get(table.lower())
            if not conflict:
                raise ValueError(f"PostgreSQL replacement is not configured for {table}")
            names = [name.strip() for name in columns.split(",")]
            updates = [name for name in names if name not in conflict]
            if not updates:
                action = "DO NOTHING"
            else:
                action = "DO UPDATE SET " + ", ".join(
                    f"{name}=EXCLUDED.{name}" for name in updates
                )
            sql = f"INSERT INTO {table} ({columns}){tail} ON CONFLICT ({', '.join(conflict)}) {action}"
        else:
            sql = re.sub(
                r"^\s*INSERT\s+OR\s+IGNORE\s+INTO\b",
                "INSERT INTO",
                sql,
                count=1,
                flags=re.IGNORECASE,
            )
            if re.match(r"\s*INSERT\s+INTO\b", sql, flags=re.IGNORECASE) and not re.search(
                r"\bON\s+CONFLICT\b", sql, flags=re.IGNORECASE
            ):
                sql = sql.rstrip().rstrip(";") + " ON CONFLICT DO NOTHING"
        return sql

    def execute(self, sql, args=(), capture_lastrowid=False):
        translated = self._translate(sql)
        insert = re.match(r"\s*INSERT\s+INTO\s+(\w+)\b", translated, flags=re.IGNORECASE)
        if capture_lastrowid and insert and insert.group(1).lower() not in self._idless_tables:
            translated = translated.rstrip().rstrip(";") + " RETURNING id"
        try:
            cursor = self._connection.execute(translated, args)
            lastrowid = None
            if capture_lastrowid and insert and insert.group(1).lower() not in self._idless_tables:
                row = cursor.fetchone()
                lastrowid = row["id"] if row is not None else None
            return PostgresCursor(cursor, lastrowid)
        except Exception as error:
            try:
                import psycopg
            except ImportError:
                raise
            if isinstance(error, psycopg.IntegrityError):
                raise sqlite3.IntegrityError(str(error)) from error
            raise

    def commit(self):
        self._connection.commit()

    def rollback(self):
        self._connection.rollback()

    def close(self):
        self._connection.close()


def get_db():
    conn = getattr(g, "_database", None)
    if conn is None:
        if app.config.get("DATABASE_URL"):
            import psycopg
            from psycopg.rows import dict_row

            native = psycopg.connect(
                app.config["DATABASE_URL"],
                autocommit=True,
                prepare_threshold=None,
                row_factory=dict_row,
                connect_timeout=10,
                sslmode=app.config["DATABASE_SSLMODE"],
                options="-c search_path=pcms,public,extensions",
            )
            conn = PostgresConnection(native)
        else:
            conn = sqlite3.connect(app.config["DATABASE"], timeout=30)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys = ON")
            conn.execute("PRAGMA busy_timeout = 30000")
        g._database = conn
    return conn


def close_db(exception=None):
    conn = getattr(g, "_database", None)
    if conn is not None:
        conn.close()


app.teardown_appcontext(close_db)


@app.after_request
def set_security_headers(response):
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    response.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
    response.headers.setdefault(
        "Content-Security-Policy",
        "default-src 'self'; base-uri 'self'; object-src 'none'; frame-ancestors 'none'; "
        "form-action 'self'; img-src 'self' data:; style-src 'self'; script-src 'self'; "
        "connect-src 'self'; font-src 'self'",
    )
    if request.path.startswith("/api/"):
        response.headers["Cache-Control"] = "no-store"
    elif not IS_PRODUCTION and request.path.startswith("/static/"):
        response.headers["Cache-Control"] = "no-store"
    if IS_PRODUCTION:
        response.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
    return response


@app.get("/healthz")
def health_check():
    try:
        query("SELECT 1")
    except Exception:
        app.logger.exception("Health check could not reach the application database")
        return jsonify(status="unavailable"), 503
    return jsonify(status="ok")


@contextmanager
def atomic():
    db = get_db()
    depth = getattr(g, "_transaction_depth", 0)
    if depth:
        g._transaction_depth = depth + 1
        try:
            yield db
        finally:
            g._transaction_depth -= 1
        return
    db.execute("BEGIN" if getattr(db, "is_postgres", False) else "BEGIN IMMEDIATE")
    g._transaction_depth = 1
    try:
        yield db
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        g._transaction_depth = 0


def query(sql, args=(), one=False):
    rows = get_db().execute(sql, args).fetchall()
    return (rows[0] if rows else None) if one else rows


def execute(sql, args=()):
    db = get_db()
    cur = (
        db.execute(sql, args, capture_lastrowid=True)
        if getattr(db, "is_postgres", False)
        else db.execute(sql, args)
    )
    if not getattr(g, "_transaction_depth", 0):
        get_db().commit()
    return cur


def ensure_postgres_notification_storage(db):
    existing = db.execute(
        """SELECT 1 FROM information_schema.tables
        WHERE table_schema=current_schema() AND table_name='notifications'"""
    ).fetchone()
    if existing:
        return
    db.execute(
        """CREATE TABLE IF NOT EXISTS notifications (
            id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            recipient_id bigint NOT NULL REFERENCES users(id),
            notification_key text NOT NULL UNIQUE,
            category text NOT NULL,
            title text NOT NULL,
            message text NOT NULL,
            entity_type text,
            entity_id text,
            created_at timestamptz NOT NULL DEFAULT now(),
            read_at timestamptz
        )"""
    )
    db.execute(
        """CREATE INDEX IF NOT EXISTS idx_notifications_recipient_read_created
        ON notifications(recipient_id,read_at,id)"""
    )
    db.execute("ALTER TABLE notifications ENABLE ROW LEVEL SECURITY")
    policies = (
        (
            "pcms_notifications_recipient_read",
            "CREATE POLICY pcms_notifications_recipient_read ON notifications "
            "FOR SELECT USING (recipient_id=current_app_user_id())",
        ),
        (
            "pcms_notifications_recipient_update",
            "CREATE POLICY pcms_notifications_recipient_update ON notifications "
            "FOR UPDATE USING (recipient_id=current_app_user_id()) "
            "WITH CHECK (recipient_id=current_app_user_id())",
        ),
    )
    for policy_name, statement in policies:
        policy = db.execute(
            """SELECT 1 FROM pg_policies
            WHERE schemaname=current_schema() AND tablename='notifications' AND policyname=?""",
            (policy_name,),
        ).fetchone()
        if not policy:
            db.execute(statement)
    db.commit()


def ensure_postgres_replenishment_document_storage(db):
    db.execute(
        """ALTER TABLE documents
        ADD COLUMN IF NOT EXISTS replenishment_id bigint REFERENCES petty_cash_replenishments(id)"""
    )
    db.execute("ALTER TABLE documents ADD COLUMN IF NOT EXISTS file_size bigint")
    db.execute("ALTER TABLE documents ADD COLUMN IF NOT EXISTS storage_path text")
    db.execute(
        """ALTER TABLE documents ADD COLUMN IF NOT EXISTS
        verification_status text NOT NULL DEFAULT 'Pending Verification'"""
    )
    db.execute("ALTER TABLE documents ADD COLUMN IF NOT EXISTS verification_remarks text")
    db.execute(
        """CREATE INDEX IF NOT EXISTS idx_documents_replenishment
        ON documents(replenishment_id)"""
    )
    db.commit()


def ensure_postgres_replenishment_compatibility(db):
    columns = (
        ("approved_amount", "numeric(18,2)"),
        ("initiated_by", "bigint REFERENCES users(id)"),
        ("initiation_type", "text NOT NULL DEFAULT 'CASHIER_INITIATED'"),
        ("initiation_date", "text"),
        ("approval_date", "text"),
        ("approval_remarks", "text NOT NULL DEFAULT ''"),
        ("received_by", "bigint REFERENCES users(id)"),
        ("receipt_date", "text"),
        ("validated_by", "bigint REFERENCES users(id)"),
        ("validation_date", "text"),
        ("management_initiated", "integer NOT NULL DEFAULT 0"),
        ("source_type", "text NOT NULL DEFAULT 'OTHERS'"),
        ("source_particulars", "text NOT NULL DEFAULT ''"),
        ("source_reference", "text"),
        ("source_date", "text"),
        ("payment_reference", "text"),
    )
    for name, definition in columns:
        db.execute(
            f"ALTER TABLE petty_cash_replenishments ADD COLUMN IF NOT EXISTS {name} {definition}"
        )
    timestamp_columns = ("initiation_date", "approval_date", "receipt_date", "validation_date", "received_at")
    for name in timestamp_columns:
        column_type = db.execute(
            """SELECT data_type FROM information_schema.columns
            WHERE table_schema=current_schema()
              AND table_name='petty_cash_replenishments'
              AND column_name=%s""",
            (name,),
        ).fetchone()
        if column_type and column_type["data_type"] in {"text", "character varying", "character"}:
            db.execute(
                f"""ALTER TABLE petty_cash_replenishments
                ALTER COLUMN {name} TYPE timestamptz
                USING NULLIF(BTRIM({name}::text), '')::timestamptz"""
            )
    for name in ("requested_amount", "approved_amount", "received_amount"):
        column_type = db.execute(
            """SELECT data_type FROM information_schema.columns
            WHERE table_schema=current_schema()
              AND table_name='petty_cash_replenishments'
              AND column_name=%s""",
            (name,),
        ).fetchone()
        if column_type and column_type["data_type"] in {"text", "character varying", "character"}:
            db.execute(
                f"""ALTER TABLE petty_cash_replenishments
                ALTER COLUMN {name} TYPE numeric(18,2)
                USING NULLIF(BTRIM({name}::text), '')::numeric(18,2)"""
            )
    column_type = db.execute(
        """SELECT data_type FROM information_schema.columns
        WHERE table_schema=current_schema()
          AND table_name='petty_cash_replenishments'
          AND column_name='management_initiated'"""
    ).fetchone()
    if column_type and column_type["data_type"] == "boolean":
        db.execute(
            """ALTER TABLE petty_cash_replenishments
            ALTER COLUMN management_initiated DROP DEFAULT"""
        )
        db.execute(
            """ALTER TABLE petty_cash_replenishments
            ALTER COLUMN management_initiated TYPE integer
            USING CASE WHEN management_initiated THEN 1 ELSE 0 END"""
        )
        db.execute(
            """ALTER TABLE petty_cash_replenishments
            ALTER COLUMN management_initiated SET DEFAULT 0"""
        )
    db.execute(
        """UPDATE petty_cash_replenishments r
        SET initiated_by=COALESCE(r.initiated_by,r.prepared_by),
            initiation_date=COALESCE(r.initiation_date,r.request_date::timestamptz),
            initiation_type=CASE
                WHEN r.management_initiated=1 THEN 'MANAGEMENT_INITIATED'
                ELSE COALESCE(r.initiation_type,'CASHIER_INITIATED')
            END,
            management_initiated=CASE
                WHEN u.role='OPERATIONS MANAGER' THEN 1
                ELSE COALESCE(r.management_initiated,0)
            END
        FROM users u
        WHERE u.id=r.prepared_by"""
    )
    db.commit()


def init_db():
    db = get_db()
    if getattr(db, "is_postgres", False):
        ensure_postgres_replenishment_compatibility(db)
        ensure_postgres_replenishment_document_storage(db)
        ensure_postgres_notification_storage(db)
        seed_db(db)
        return
    db.executescript("""
    CREATE TABLE IF NOT EXISTS users (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        email TEXT UNIQUE NOT NULL,
        password_hash TEXT NOT NULL,
        full_name TEXT NOT NULL,
        role TEXT NOT NULL CHECK(role IN ('OPERATIONS MANAGER','ACCOUNTANT','CASHIER')),
        active INTEGER NOT NULL DEFAULT 1,
        created_at TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS business_centers (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        code TEXT UNIQUE NOT NULL,
        name TEXT NOT NULL,
        active INTEGER NOT NULL DEFAULT 1
    );
    CREATE TABLE IF NOT EXISTS petty_cash_funds (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        fund_code TEXT UNIQUE NOT NULL,
        fund_name TEXT NOT NULL,
        business_center_id INTEGER NOT NULL REFERENCES business_centers(id),
        assigned_cashier_id INTEGER REFERENCES users(id),
        authorized_amount NUMERIC NOT NULL,
        current_balance NUMERIC NOT NULL,
        status TEXT NOT NULL DEFAULT 'Active',
        created_at TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS expense_categories (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT UNIQUE NOT NULL,
        active INTEGER NOT NULL DEFAULT 1
    );
    CREATE TABLE IF NOT EXISTS cash_vouchers (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        control_number TEXT UNIQUE NOT NULL,
        fund_id INTEGER NOT NULL REFERENCES petty_cash_funds(id),
        transaction_date TEXT NOT NULL,
        requestor TEXT NOT NULL,
        department TEXT NOT NULL,
        payee TEXT NOT NULL,
        category_id INTEGER NOT NULL REFERENCES expense_categories(id),
        particulars TEXT NOT NULL,
        reference_number TEXT,
        amount_requested NUMERIC NOT NULL,
        amount_approved NUMERIC,
        amount_released NUMERIC,
        payment_method TEXT NOT NULL DEFAULT 'Cash',
        prepared_by INTEGER NOT NULL REFERENCES users(id),
        reviewed_by INTEGER REFERENCES users(id),
        approved_by INTEGER REFERENCES users(id),
        released_by INTEGER REFERENCES users(id),
        received_by TEXT,
        status TEXT NOT NULL,
        remarks TEXT,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        verification_token TEXT UNIQUE
    );
    CREATE TABLE IF NOT EXISTS voucher_status_history (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        voucher_id INTEGER NOT NULL REFERENCES cash_vouchers(id),
        status TEXT NOT NULL,
        remarks TEXT,
        actor_id INTEGER NOT NULL REFERENCES users(id),
        created_at TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS voucher_approvals (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        voucher_id INTEGER NOT NULL REFERENCES cash_vouchers(id),
        actor_id INTEGER NOT NULL REFERENCES users(id),
        action TEXT NOT NULL,
        remarks TEXT,
        created_at TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS documents (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        voucher_id INTEGER REFERENCES cash_vouchers(id),
        replenishment_id INTEGER REFERENCES petty_cash_replenishments(id),
        category TEXT NOT NULL,
        original_name TEXT NOT NULL,
        stored_name TEXT NOT NULL,
        mime_type TEXT,
        uploaded_by INTEGER NOT NULL REFERENCES users(id),
        verified INTEGER NOT NULL DEFAULT 0,
        version INTEGER NOT NULL DEFAULT 1,
        created_at TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS petty_cash_replenishments (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        control_number TEXT UNIQUE NOT NULL,
        fund_id INTEGER NOT NULL REFERENCES petty_cash_funds(id),
        request_date TEXT NOT NULL,
        requested_amount NUMERIC NOT NULL,
        approved_amount NUMERIC,
        received_amount NUMERIC,
        prepared_by INTEGER NOT NULL REFERENCES users(id),
        initiated_by INTEGER REFERENCES users(id),
        initiation_type TEXT NOT NULL DEFAULT 'CASHIER_INITIATED',
        initiation_date TEXT,
        reviewed_by INTEGER REFERENCES users(id),
        approved_by INTEGER REFERENCES users(id),
        approval_date TEXT,
        approval_remarks TEXT NOT NULL DEFAULT '',
        received_by INTEGER REFERENCES users(id),
        receipt_date TEXT,
        validated_by INTEGER REFERENCES users(id),
        validation_date TEXT,
        management_initiated INTEGER NOT NULL DEFAULT 0,
        source_type TEXT NOT NULL DEFAULT 'OTHERS',
        source_particulars TEXT NOT NULL DEFAULT '',
        source_reference TEXT,
        source_date TEXT,
        payment_reference TEXT,
        received_at TEXT,
        status TEXT NOT NULL,
        remarks TEXT,
        created_at TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS petty_cash_liquidations (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        control_number TEXT UNIQUE NOT NULL,
        fund_id INTEGER NOT NULL REFERENCES petty_cash_funds(id),
        period_start TEXT,
        period_end TEXT,
        liquidation_date TEXT NOT NULL,
        beginning_balance NUMERIC NOT NULL,
        total_replenishments NUMERIC NOT NULL,
        total_disbursements NUMERIC NOT NULL,
        ending_balance NUMERIC NOT NULL,
        actual_cash_count NUMERIC,
        cash_variance NUMERIC,
        variance_explanation TEXT,
        prepared_by INTEGER NOT NULL REFERENCES users(id),
        checked_by INTEGER REFERENCES users(id),
        validated_by INTEGER REFERENCES users(id),
        status TEXT NOT NULL,
        created_at TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS liquidation_items (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        liquidation_id INTEGER NOT NULL REFERENCES petty_cash_liquidations(id),
        voucher_id INTEGER NOT NULL REFERENCES cash_vouchers(id),
        amount NUMERIC NOT NULL
    );
    CREATE TABLE IF NOT EXISTS cash_ledger (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        fund_id INTEGER NOT NULL REFERENCES petty_cash_funds(id),
        transaction_date TEXT NOT NULL,
        transaction_type TEXT NOT NULL,
        reference_type TEXT,
        reference_id INTEGER,
        reference_number TEXT,
        debit NUMERIC NOT NULL DEFAULT 0,
        credit NUMERIC NOT NULL DEFAULT 0,
        balance_after NUMERIC NOT NULL,
        actor_id INTEGER NOT NULL REFERENCES users(id),
        remarks TEXT,
        created_at TEXT NOT NULL,
        UNIQUE(reference_type, reference_id)
    );
    CREATE TABLE IF NOT EXISTS adjustments (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        control_number TEXT UNIQUE NOT NULL,
        voucher_id INTEGER NOT NULL REFERENCES cash_vouchers(id),
        original_amount TEXT,
        adjusted_amount NUMERIC NOT NULL,
        reason TEXT NOT NULL,
        requested_by INTEGER NOT NULL REFERENCES users(id),
        authorized_by INTEGER REFERENCES users(id),
        status TEXT NOT NULL,
        prior_status TEXT,
        created_at TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS audit_logs (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        actor_id INTEGER REFERENCES users(id),
        action TEXT NOT NULL,
        entity_type TEXT NOT NULL,
        entity_id TEXT,
        before_data TEXT,
        after_data TEXT,
        ip_address TEXT,
        created_at TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS notifications (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        recipient_id INTEGER NOT NULL REFERENCES users(id),
        notification_key TEXT NOT NULL UNIQUE,
        category TEXT NOT NULL,
        title TEXT NOT NULL,
        message TEXT NOT NULL,
        entity_type TEXT,
        entity_id TEXT,
        created_at TEXT NOT NULL,
        read_at TEXT
    );
    CREATE INDEX IF NOT EXISTS idx_notifications_recipient_read_created
        ON notifications(recipient_id,read_at,id);
    CREATE TABLE IF NOT EXISTS roles (
        name TEXT PRIMARY KEY CHECK(name IN ('OPERATIONS MANAGER','ACCOUNTANT','CASHIER'))
    );
    CREATE TABLE IF NOT EXISTS permissions (
        name TEXT PRIMARY KEY,
        description TEXT NOT NULL DEFAULT ''
    );
    CREATE TABLE IF NOT EXISTS role_permissions (
        role_name TEXT NOT NULL REFERENCES roles(name),
        permission_name TEXT NOT NULL REFERENCES permissions(name),
        PRIMARY KEY(role_name, permission_name)
    );
    CREATE TABLE IF NOT EXISTS user_profiles (
        user_id INTEGER PRIMARY KEY REFERENCES users(id),
        department TEXT,
        phone TEXT,
        title TEXT,
        created_at TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS user_fund_assignments (
        user_id INTEGER NOT NULL REFERENCES users(id),
        fund_id INTEGER NOT NULL REFERENCES petty_cash_funds(id),
        assigned_by INTEGER NOT NULL REFERENCES users(id),
        created_at TEXT NOT NULL,
        PRIMARY KEY(user_id, fund_id)
    );
    CREATE TABLE IF NOT EXISTS user_business_center_assignments (
        user_id INTEGER NOT NULL REFERENCES users(id),
        business_center_id INTEGER NOT NULL REFERENCES business_centers(id),
        assigned_by INTEGER NOT NULL REFERENCES users(id),
        created_at TEXT NOT NULL,
        PRIMARY KEY(user_id, business_center_id)
    );
    CREATE TABLE IF NOT EXISTS petty_cash_fund_assignments (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        fund_id INTEGER NOT NULL REFERENCES petty_cash_funds(id),
        user_id INTEGER NOT NULL REFERENCES users(id),
        assigned_by INTEGER NOT NULL REFERENCES users(id),
        active INTEGER NOT NULL DEFAULT 1,
        created_at TEXT NOT NULL,
        UNIQUE(fund_id,user_id)
    );
    CREATE TABLE IF NOT EXISTS system_settings (
        setting_key TEXT PRIMARY KEY,
        setting_value TEXT NOT NULL,
        updated_by INTEGER REFERENCES users(id),
        updated_at TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS approval_limits (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        business_center_id INTEGER REFERENCES business_centers(id),
        expense_category_id INTEGER REFERENCES expense_categories(id),
        minimum_amount TEXT NOT NULL DEFAULT '0.00',
        maximum_amount TEXT,
        requires_override INTEGER NOT NULL DEFAULT 0,
        created_by INTEGER NOT NULL REFERENCES users(id),
        updated_at TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS fund_adjustments (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        control_number TEXT UNIQUE NOT NULL,
        fund_id INTEGER NOT NULL REFERENCES petty_cash_funds(id),
        old_authorized_amount TEXT NOT NULL,
        new_authorized_amount TEXT NOT NULL,
        reason TEXT NOT NULL,
        requested_by INTEGER NOT NULL REFERENCES users(id),
        authorized_by INTEGER REFERENCES users(id),
        status TEXT NOT NULL,
        created_at TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS cash_voucher_items (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        voucher_id INTEGER NOT NULL REFERENCES cash_vouchers(id),
        description TEXT NOT NULL,
        quantity TEXT NOT NULL DEFAULT '1',
        unit_cost TEXT NOT NULL,
        line_total TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS cash_disbursements (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        voucher_id INTEGER NOT NULL UNIQUE REFERENCES cash_vouchers(id),
        amount TEXT NOT NULL,
        released_by INTEGER NOT NULL REFERENCES users(id),
        received_by TEXT NOT NULL,
        released_at TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS document_versions (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        document_id INTEGER NOT NULL REFERENCES documents(id),
        version INTEGER NOT NULL,
        stored_name TEXT NOT NULL,
        original_name TEXT NOT NULL,
        file_size INTEGER NOT NULL,
        mime_type TEXT NOT NULL,
        uploaded_by INTEGER NOT NULL REFERENCES users(id),
        created_at TEXT NOT NULL,
        UNIQUE(document_id,version)
    );
    CREATE TABLE IF NOT EXISTS document_verifications (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        document_id INTEGER NOT NULL REFERENCES documents(id),
        verifier_id INTEGER NOT NULL REFERENCES users(id),
        status TEXT NOT NULL,
        remarks TEXT NOT NULL,
        created_at TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS document_requirements (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        transaction_type TEXT NOT NULL,
        expense_category_id INTEGER REFERENCES expense_categories(id),
        minimum_amount TEXT NOT NULL DEFAULT '0.00',
        maximum_amount TEXT,
        document_category TEXT NOT NULL,
        requirement TEXT NOT NULL CHECK(requirement IN ('Mandatory','Optional','Not Applicable')),
        business_center_id INTEGER REFERENCES business_centers(id),
        active INTEGER NOT NULL DEFAULT 1,
        updated_by INTEGER NOT NULL REFERENCES users(id),
        updated_at TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS replenishment_items (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        replenishment_id INTEGER NOT NULL REFERENCES petty_cash_replenishments(id),
        voucher_id INTEGER NOT NULL REFERENCES cash_vouchers(id),
        amount TEXT NOT NULL,
        UNIQUE(replenishment_id,voucher_id)
    );
    CREATE TABLE IF NOT EXISTS replenishment_approvals (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        replenishment_id INTEGER NOT NULL REFERENCES petty_cash_replenishments(id),
        actor_id INTEGER NOT NULL REFERENCES users(id),
        action TEXT NOT NULL,
        remarks TEXT NOT NULL DEFAULT '',
        created_at TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS replenishment_receipts (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        replenishment_id INTEGER NOT NULL UNIQUE REFERENCES petty_cash_replenishments(id),
        received_amount TEXT NOT NULL,
        received_by INTEGER NOT NULL REFERENCES users(id),
        payment_reference TEXT,
        document_id INTEGER REFERENCES documents(id),
        received_at TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS liquidation_approvals (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        liquidation_id INTEGER NOT NULL REFERENCES petty_cash_liquidations(id),
        actor_id INTEGER NOT NULL REFERENCES users(id),
        action TEXT NOT NULL,
        remarks TEXT NOT NULL DEFAULT '',
        created_at TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS cash_counts (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        fund_id INTEGER NOT NULL REFERENCES petty_cash_funds(id),
        liquidation_id INTEGER REFERENCES petty_cash_liquidations(id),
        count_total TEXT NOT NULL,
        performed_by INTEGER NOT NULL REFERENCES users(id),
        verified_by INTEGER REFERENCES users(id),
        remarks TEXT,
        created_at TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS cash_count_denominations (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        cash_count_id INTEGER NOT NULL REFERENCES cash_counts(id),
        denomination TEXT NOT NULL,
        quantity INTEGER NOT NULL CHECK(quantity >= 0),
        line_total TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS cash_reconciliations (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        control_number TEXT UNIQUE NOT NULL,
        fund_id INTEGER NOT NULL REFERENCES petty_cash_funds(id),
        period_start TEXT NOT NULL,
        period_end TEXT NOT NULL,
        authorized_fund TEXT NOT NULL,
        beginning_cash TEXT NOT NULL,
        replenishments TEXT NOT NULL,
        disbursements TEXT NOT NULL,
        ending_book_balance TEXT NOT NULL,
        actual_cash TEXT NOT NULL,
        accountable_advances TEXT NOT NULL,
        eligible_unreplenished_expenses TEXT NOT NULL,
        shortage TEXT NOT NULL,
        overage TEXT NOT NULL,
        variance_explanation TEXT,
        accounting_policy TEXT NOT NULL,
        prepared_by INTEGER NOT NULL REFERENCES users(id),
        reviewed_by INTEGER REFERENCES users(id),
        status TEXT NOT NULL,
        created_at TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS cash_advances (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        control_number TEXT UNIQUE NOT NULL,
        fund_id INTEGER NOT NULL REFERENCES petty_cash_funds(id),
        requestor TEXT NOT NULL,
        department TEXT NOT NULL,
        purpose TEXT NOT NULL,
        amount_requested TEXT NOT NULL,
        amount_approved TEXT,
        amount_released TEXT,
        approved_by INTEGER REFERENCES users(id),
        prepared_by INTEGER NOT NULL REFERENCES users(id),
        released_by INTEGER REFERENCES users(id),
        status TEXT NOT NULL,
        due_date TEXT,
        created_at TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS cash_advance_liquidations (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        advance_id INTEGER NOT NULL REFERENCES cash_advances(id),
        expense_amount TEXT NOT NULL,
        receipts_submitted INTEGER NOT NULL DEFAULT 0,
        verified_by INTEGER REFERENCES users(id),
        remarks TEXT NOT NULL,
        status TEXT NOT NULL,
        created_at TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS cash_advance_returns (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        advance_id INTEGER NOT NULL REFERENCES cash_advances(id),
        amount TEXT NOT NULL,
        received_by INTEGER NOT NULL REFERENCES users(id),
        received_at TEXT NOT NULL,
        ledger_entry_id INTEGER REFERENCES cash_ledger(id)
    );
    CREATE TABLE IF NOT EXISTS ledger_reversals (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        original_ledger_id INTEGER NOT NULL UNIQUE REFERENCES cash_ledger(id),
        reversal_ledger_id INTEGER NOT NULL UNIQUE REFERENCES cash_ledger(id),
        reason TEXT NOT NULL,
        authorized_by INTEGER NOT NULL REFERENCES users(id),
        created_at TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS financial_adjustments (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        control_number TEXT UNIQUE NOT NULL,
        fund_id INTEGER NOT NULL REFERENCES petty_cash_funds(id),
        source_type TEXT NOT NULL,
        source_id INTEGER NOT NULL,
        amount TEXT NOT NULL,
        reason TEXT NOT NULL,
        requested_by INTEGER NOT NULL REFERENCES users(id),
        authorized_by INTEGER REFERENCES users(id),
        ledger_entry_id INTEGER REFERENCES cash_ledger(id),
        status TEXT NOT NULL,
        created_at TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS transaction_overrides (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        control_number TEXT UNIQUE NOT NULL,
        transaction_type TEXT NOT NULL,
        transaction_id INTEGER NOT NULL,
        override_type TEXT NOT NULL,
        original_value TEXT,
        proposed_value TEXT,
        reason TEXT NOT NULL,
        requested_by INTEGER NOT NULL REFERENCES users(id),
        authorized_by INTEGER REFERENCES users(id),
        status TEXT NOT NULL,
        created_at TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS override_approvals (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        override_id INTEGER NOT NULL REFERENCES transaction_overrides(id),
        actor_id INTEGER NOT NULL REFERENCES users(id),
        action TEXT NOT NULL,
        remarks TEXT NOT NULL,
        created_at TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS control_number_sequences (
        prefix TEXT NOT NULL,
        year INTEGER NOT NULL,
        last_number INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY(prefix,year)
    );
    CREATE TABLE IF NOT EXISTS login_history (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER REFERENCES users(id),
        email TEXT NOT NULL,
        success INTEGER NOT NULL,
        ip_address TEXT,
        user_agent TEXT,
        created_at TEXT NOT NULL
    );
    CREATE INDEX IF NOT EXISTS idx_vouchers_fund_status ON cash_vouchers(fund_id,status);
    CREATE INDEX IF NOT EXISTS idx_ledger_fund_date ON cash_ledger(fund_id,transaction_date);
    CREATE INDEX IF NOT EXISTS idx_documents_voucher ON documents(voucher_id,category);
    CREATE INDEX IF NOT EXISTS idx_audit_created_at ON audit_logs(created_at);
    CREATE INDEX IF NOT EXISTS idx_login_history_email_attempt ON login_history(email,success,created_at);
    CREATE UNIQUE INDEX IF NOT EXISTS idx_liquidation_voucher_once
        ON liquidation_items(voucher_id);
    """)
    db.commit()
    ensure_sqlite_columns(db)
    seed_db(db)


def ensure_sqlite_columns(db):
    migrations = {
        "users": [("auth_user_id", "TEXT")],
        "petty_cash_funds": [
            ("beginning_balance", "TEXT NOT NULL DEFAULT '0.00'"),
            ("approved_by", "INTEGER REFERENCES users(id)"),
            ("date_established", "TEXT"),
        ],
        "petty_cash_liquidations": [
            ("period_start", "TEXT"),
            ("period_end", "TEXT"),
        ],
        "fund_adjustments": [("control_number", "TEXT")],
        "cash_vouchers": [
            ("business_center_id", "INTEGER REFERENCES business_centers(id)"),
            ("subject_to_adjustment", "INTEGER NOT NULL DEFAULT 0"),
            ("liquidated_amount", "TEXT NOT NULL DEFAULT '0.00'"),
            ("verification_token", "TEXT"),
        ],
        "adjustments": [
            ("control_number", "TEXT"),
            ("original_amount", "TEXT"),
            ("prior_status", "TEXT"),
        ],
        "documents": [
            ("replenishment_id", "INTEGER REFERENCES petty_cash_replenishments(id)"),
            ("file_size", "INTEGER NOT NULL DEFAULT 0"),
            ("storage_path", "TEXT"),
            ("verification_status", "TEXT NOT NULL DEFAULT 'Pending Verification'"),
            ("verification_remarks", "TEXT"),
        ],
        "petty_cash_replenishments": [
            ("approved_amount", "TEXT"),
            ("initiated_by", "INTEGER REFERENCES users(id)"),
            ("initiation_type", "TEXT NOT NULL DEFAULT 'CASHIER_INITIATED'"),
            ("initiation_date", "TEXT"),
            ("approval_date", "TEXT"),
            ("approval_remarks", "TEXT NOT NULL DEFAULT ''"),
            ("received_by", "INTEGER REFERENCES users(id)"),
            ("receipt_date", "TEXT"),
            ("validated_by", "INTEGER REFERENCES users(id)"),
            ("validation_date", "TEXT"),
            ("management_initiated", "INTEGER NOT NULL DEFAULT 0"),
            ("source_type", "TEXT NOT NULL DEFAULT 'OTHERS'"),
            ("source_particulars", "TEXT NOT NULL DEFAULT ''"),
            ("source_reference", "TEXT"),
            ("source_date", "TEXT"),
        ],
    }
    for table, columns in migrations.items():
        present = {row["name"] for row in db.execute(f"PRAGMA table_info({table})")}
        for column, definition in columns:
            if column not in present:
                db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")
    db.execute(
        """UPDATE petty_cash_replenishments
        SET initiated_by=COALESCE(initiated_by,prepared_by),
            initiation_date=COALESCE(initiation_date,request_date),
            initiation_type=CASE
                WHEN management_initiated=1 THEN 'MANAGEMENT_INITIATED'
                WHEN (SELECT role FROM users WHERE id=prepared_by)='ACCOUNTANT' THEN 'ACCOUNTANT_INITIATED'
                ELSE 'CASHIER_INITIATED' END,
            management_initiated=CASE
                WHEN (SELECT role FROM users WHERE id=prepared_by)='OPERATIONS MANAGER' THEN 1
                ELSE management_initiated END,
            approved_amount=CASE
                WHEN approved_amount IS NULL AND status IN ('Approved','Received','Pending Validation','Posted')
                THEN requested_amount ELSE approved_amount END,
            received_by=COALESCE(received_by,(SELECT received_by FROM replenishment_receipts
                WHERE replenishment_id=petty_cash_replenishments.id)),
            receipt_date=COALESCE(receipt_date,received_at),
            approval_date=COALESCE(approval_date,(SELECT created_at FROM replenishment_approvals
                WHERE replenishment_id=petty_cash_replenishments.id AND action='Approved'
                ORDER BY id DESC LIMIT 1))
        WHERE initiated_by IS NULL OR initiation_date IS NULL OR approved_amount IS NULL
           OR received_by IS NULL OR receipt_date IS NULL OR approval_date IS NULL"""
    )
    db.execute(
        """UPDATE petty_cash_replenishments SET status=CASE
            WHEN EXISTS (SELECT 1 FROM cash_ledger l
                WHERE l.reference_type='replenishment' AND l.reference_id=petty_cash_replenishments.id)
            THEN 'Posted' ELSE 'Pending Validation' END
        WHERE status='Received'"""
    )
    db.execute(
        "UPDATE petty_cash_replenishments SET status='Submitted' WHERE status='Pending Approval'"
    )
    db.execute(
        """UPDATE petty_cash_replenishments
        SET status='Returned',
            approval_remarks=CASE WHEN approval_remarks='' THEN
                'Please complete the source particulars and supporting documents required by the current replenishment workflow.'
                ELSE approval_remarks END
        WHERE status IN ('Draft','Submitted','Approved')
          AND TRIM(COALESCE(source_particulars,''))=''"""
    )
    db.execute(
        "CREATE INDEX IF NOT EXISTS idx_replenishments_initiator_date ON petty_cash_replenishments(initiated_by,initiation_date,status)"
    )
    db.commit()
    db.execute(
        """UPDATE petty_cash_funds SET beginning_balance=CAST(current_balance AS TEXT)
        WHERE beginning_balance='0.00'
          AND NOT EXISTS (SELECT 1 FROM cash_ledger l WHERE l.fund_id=petty_cash_funds.id)"""
    )


def seed_db(db):
    for role in ROLES:
        db.execute("INSERT OR IGNORE INTO roles(name) VALUES(?)", (role,))
    for permission in PERMISSIONS:
        db.execute("INSERT OR IGNORE INTO permissions(name) VALUES(?)", (permission,))
    for role, allowed in DEFAULT_ROLE_PERMISSIONS.items():
        for permission in allowed:
            db.execute("INSERT OR IGNORE INTO role_permissions(role_name,permission_name) VALUES(?,?)", (role, permission))
    if db.execute("SELECT COUNT(*) FROM users").fetchone()[0] == 0 and os.getenv("PCMS_DEMO_MODE", "0") == "1":
        now = utcnow()
        users = (
            ("manager@dynatos.local", "manager123", "Operations Manager", "OPERATIONS MANAGER"),
            ("accountant@dynatos.local", "accountant123", "Lead Accountant", "ACCOUNTANT"),
            ("cashier@dynatos.local", "cashier123", "Fund Cashier", "CASHIER"),
        )
        for email, password, name, role in users:
            db.execute(
                "INSERT INTO users(email,password_hash,full_name,role,active,created_at) VALUES(?,?,?,?,?,?)",
                (email, generate_password_hash(password), name, role, 1, now),
            )
        db.execute("INSERT INTO business_centers(code,name) VALUES(?,?)", ("MAIN", "Main Office"))
        db.execute("INSERT INTO expense_categories(name) VALUES(?)", ("Office Supplies",))
        db.execute("INSERT INTO expense_categories(name) VALUES(?)", ("Transportation",))
        db.execute("INSERT INTO expense_categories(name) VALUES(?)", ("Utilities",))
        cashier_id = db.execute("SELECT id FROM users WHERE role='CASHIER'").fetchone()[0]
        db.execute(
            """INSERT INTO petty_cash_funds(fund_code,fund_name,business_center_id,assigned_cashier_id,
            authorized_amount,current_balance,beginning_balance,approved_by,date_established,status,created_at)
            VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
            ("PCF-001", "Main Office Petty Cash", 1, cashier_id, "50000.00", "50000.00",
             "50000.00", 1, now[:10], "Active", now),
        )
        fund_id = db.execute("SELECT id FROM petty_cash_funds WHERE fund_code='PCF-001'").fetchone()[0]
        db.execute(
            "INSERT OR IGNORE INTO user_fund_assignments(user_id,fund_id,assigned_by,created_at) VALUES(?,?,?,?)",
            (cashier_id, fund_id, cashier_id, now),
        )
        db.execute(
            "INSERT OR IGNORE INTO petty_cash_fund_assignments(fund_id,user_id,assigned_by,created_at) VALUES(?,?,?,?)",
            (fund_id, cashier_id, cashier_id, now),
        )
        db.commit()
    db.execute(
        """INSERT OR IGNORE INTO user_fund_assignments(user_id,fund_id,assigned_by,created_at)
        SELECT assigned_cashier_id,id,assigned_cashier_id,created_at FROM petty_cash_funds
        WHERE assigned_cashier_id IS NOT NULL"""
    )
    db.execute(
        """INSERT OR IGNORE INTO petty_cash_fund_assignments(fund_id,user_id,assigned_by,created_at)
        SELECT id,assigned_cashier_id,assigned_cashier_id,created_at FROM petty_cash_funds
        WHERE assigned_cashier_id IS NOT NULL"""
    )
    manager = db.execute("SELECT id FROM users WHERE role='OPERATIONS MANAGER' ORDER BY id LIMIT 1").fetchone()
    if manager and db.execute("SELECT COUNT(*) FROM document_requirements").fetchone()[0] == 0:
        for category in ("Signed Voucher", "Official Receipt"):
            db.execute(
                """INSERT INTO document_requirements(transaction_type,document_category,requirement,
                active,updated_by,updated_at) VALUES('cash_voucher',?,'Mandatory',1,?,?)""",
                (category, manager["id"], utcnow()),
            )
    for fund in db.execute("SELECT id,beginning_balance,assigned_cashier_id,created_at,fund_code FROM petty_cash_funds").fetchall():
        has_opening = db.execute(
            "SELECT id FROM cash_ledger WHERE reference_type='fund_opening' AND reference_id=?",
            (fund["id"],),
        ).fetchone()
        if not has_opening:
            opening = money(fund["beginning_balance"])
            actor_id = fund["assigned_cashier_id"] or manager["id"]
            db.execute(
                """INSERT INTO cash_ledger(fund_id,transaction_date,transaction_type,reference_type,reference_id,
                reference_number,debit,credit,balance_after,actor_id,remarks,created_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                (fund["id"], fund["created_at"][:10], "Opening Balance", "fund_opening", fund["id"],
                 fund["fund_code"], str(opening), "0.00", str(opening), actor_id,
                 "Initial authorized fund balance", fund["created_at"]),
            )
        db.execute(
            "UPDATE petty_cash_funds SET current_balance=? WHERE id=?",
            (str(ledger_balance(fund["id"], db)), fund["id"]),
        )
    db.commit()


def current_user():
    user_id = session.get("user_id")
    if not user_id:
        return None
    user = query("SELECT id,email,full_name,role,active FROM users WHERE id=?", (user_id,), one=True)
    return user if user and user["active"] else None


def role_required(*roles):
    def decorator(fn):
        @wraps(fn)
        def wrapped(*args, **kwargs):
            user = current_user()
            if not user:
                return jsonify(error="Authentication required"), 401
            if user["role"] not in roles:
                return jsonify(error="Forbidden"), 403
            return fn(*args, **kwargs)
        return wrapped
    return decorator


def permission_required(permission):
    def decorator(fn):
        @wraps(fn)
        def wrapped(*args, **kwargs):
            user = current_user()
            if not user:
                return jsonify(error="Authentication required"), 401
            if not has_permission(user, permission):
                return jsonify(error=f"Permission required: {permission}"), 403
            return fn(*args, **kwargs)
        return wrapped
    return decorator


def supabase_authenticate(email, password):
    base_url = os.getenv("SUPABASE_URL", "").rstrip("/")
    anon_key = os.getenv("SUPABASE_ANON_KEY", "")
    if not base_url or not anon_key:
        return None, "Supabase Auth is not configured"
    payload = json.dumps({"email": email, "password": password}).encode("utf-8")
    req = Request(
        f"{base_url}/auth/v1/token?grant_type=password",
        data=payload,
        headers={"apikey": anon_key, "Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urlopen(req, timeout=15) as response:
            return json.loads(response.read().decode("utf-8")), None
    except HTTPError as exc:
        return None, "Invalid Supabase credentials" if exc.code in (400, 401) else "Supabase Auth service error"
    except (URLError, TimeoutError):
        return None, "Supabase Auth service is unavailable"


def database_auth_user_id(auth_user_id):
    value = str(auth_user_id)
    return UUID(value) if getattr(get_db(), "is_postgres", False) else value


def supabase_create_user(email, password, full_name, role):
    base_url = os.getenv("SUPABASE_URL", "").rstrip("/")
    service_key = os.getenv("SUPABASE_SERVICE_ROLE_KEY", "")
    if not base_url or not service_key:
        return None
    payload = json.dumps({
        "email": email,
        "password": password,
        "email_confirm": True,
        "user_metadata": {"full_name": full_name, "pcms_role": role},
    }).encode("utf-8")
    req = Request(
        f"{base_url}/auth/v1/admin/users",
        data=payload,
        headers={
            "apikey": service_key,
            "Authorization": f"Bearer {service_key}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    try:
        with urlopen(req, timeout=20) as response:
            return database_auth_user_id(json.loads(response.read().decode("utf-8"))["id"])
    except HTTPError as exc:
        if exc.code == 422:
            raise ValueError("Supabase Auth user already exists") from exc
        raise RuntimeError("Could not provision Supabase Auth user") from exc
    except (URLError, TimeoutError, KeyError) as exc:
        raise RuntimeError("Supabase Auth user provisioning failed") from exc


def supabase_find_user_by_email(email):
    email = (email or "").strip().lower()
    base_url = os.getenv("SUPABASE_URL", "").rstrip("/")
    service_key = os.getenv("SUPABASE_SERVICE_ROLE_KEY", "")
    if not base_url or not service_key:
        raise RuntimeError("SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY are required")
    page = 1
    per_page = 1000
    while True:
        query_string = urlencode({"page": page, "per_page": per_page})
        req = Request(
            f"{base_url}/auth/v1/admin/users?{query_string}",
            headers={
                "apikey": service_key,
                "Authorization": f"Bearer {service_key}",
            },
        )
        try:
            with urlopen(req, timeout=20) as response:
                payload = json.loads(response.read().decode("utf-8"))
        except HTTPError as exc:
            raise RuntimeError("Could not look up Supabase Auth users") from exc
        except (URLError, TimeoutError, json.JSONDecodeError) as exc:
            raise RuntimeError("Supabase Auth user lookup failed") from exc
        users = payload.get("users") if isinstance(payload, dict) else None
        if not isinstance(users, list):
            raise RuntimeError("Supabase Auth returned an unexpected user list")
        for user in users:
            if (user.get("email") or "").strip().lower() == email:
                if not user.get("id"):
                    raise RuntimeError("Supabase Auth user is missing its ID")
                return user
        if len(users) < per_page:
            return None
        page += 1


def supabase_storage_upload(storage_path, file_bytes, mime_type):
    base_url = os.getenv("SUPABASE_URL", "").rstrip("/")
    service_key = os.getenv("SUPABASE_SERVICE_ROLE_KEY", "")
    bucket = os.getenv("SUPABASE_STORAGE_BUCKET", "pcms-private")
    if not base_url or not service_key:
        return None
    path = "/".join(PurePosixPath(storage_path).parts)
    req = Request(
        f"{base_url}/storage/v1/object/{bucket}/{path}",
        data=file_bytes,
        headers={
            "apikey": service_key,
            "Authorization": f"Bearer {service_key}",
            "Content-Type": mime_type,
            "x-upsert": "false",
        },
        method="POST",
    )
    try:
        with urlopen(req, timeout=30) as response:
            if response.status not in (200, 201):
                raise RuntimeError("Storage service rejected document upload")
        return path
    except HTTPError as exc:
        if exc.code == 409:
            raise ValueError("A document already exists at that storage path") from exc
        if exc.code in (401, 403):
            raise RuntimeError("Private storage rejected access; check the configured service credentials") from exc
        if exc.code == 404:
            raise RuntimeError("Private storage bucket was not found; check SUPABASE_STORAGE_BUCKET") from exc
        try:
            response_body = json.loads(exc.read().decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            response_body = {}
        detail = ""
        if isinstance(response_body, dict):
            detail = response_body.get("message") or response_body.get("error") or ""
        if isinstance(detail, str):
            detail = " ".join(detail.split())[:240]
        else:
            detail = ""
        message = f"Private storage upload failed with HTTP {exc.code}"
        if detail:
            message = f"{message}: {detail}"
        raise RuntimeError(message) from exc
    except URLError as exc:
        raise RuntimeError("Private storage service is unavailable") from exc


def supabase_signed_url(storage_path, expires_in=300):
    base_url = os.getenv("SUPABASE_URL", "").rstrip("/")
    service_key = os.getenv("SUPABASE_SERVICE_ROLE_KEY", "")
    bucket = os.getenv("SUPABASE_STORAGE_BUCKET", "pcms-private")
    if not base_url or not service_key:
        return None
    path = "/".join(PurePosixPath(storage_path).parts)
    payload = json.dumps({"expiresIn": expires_in}).encode("utf-8")
    req = Request(
        f"{base_url}/storage/v1/object/sign/{bucket}/{path}",
        data=payload,
        headers={
            "apikey": service_key,
            "Authorization": f"Bearer {service_key}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    try:
        with urlopen(req, timeout=15) as response:
            body = json.loads(response.read().decode("utf-8"))
        signed = body.get("signedURL")
        return f"{base_url}/storage/v1{signed}" if signed and signed.startswith("/") else signed
    except (HTTPError, URLError, TimeoutError) as exc:
        raise RuntimeError("Could not create a private document link") from exc


@app.before_request
def invalidate_stale_session():
    if session.get("user_id") and session.get("session_instance_id") != app.config["SESSION_INSTANCE_ID"]:
        session.clear()


@app.before_request
def enforce_csrf():
    if request.path.startswith("/api/") and request.method in {"POST", "PUT", "PATCH", "DELETE"}:
        if request.path == "/api/login" or not session.get("user_id"):
            return None
        token = session.get("csrf_token")
        if not token or request.headers.get("X-CSRF-Token") != token:
            return jsonify(error="CSRF token missing or invalid"), 403
    return None


AUDIT_ENTITY_LABELS = {
    "approval_limit": "approval limit",
    "business_center": "business center",
    "cash_advance": "cash advance",
    "cash_advance_liquidation": "cash advance liquidation",
    "cash_ledger": "cash ledger entry",
    "cash_reconciliation": "cash reconciliation",
    "cash_voucher": "cash voucher",
    "document": "document",
    "document_requirement": "document requirement",
    "expense_category": "expense category",
    "fund_adjustment": "fund adjustment",
    "liquidation": "petty cash liquidation",
    "override": "override request",
    "petty_cash_fund": "petty cash fund",
    "replenishment": "replenishment",
    "role": "role",
    "user": "user account",
    "voucher_adjustment": "voucher adjustment",
}

AUDIT_ACTION_LABELS = {
    "activate": "Activated",
    "advance_return": "Recorded unused cash return for",
    "approve": "Approved",
    "approve_adjustment": "Approved",
    "adjust_approval": "Adjusted and approved",
    "assign_fund": "Assigned fund to",
    "authorize_fund_adjustment": "Authorized",
    "authorize_management_initiated": "Authorized",
    "authorize_override": "Authorized",
    "bootstrap_admin": "Created administrator account",
    "change_role": "Changed role for",
    "configure_document_requirement": "Configured",
    "create": "Created",
    "decline": "Declined",
    "decline_adjustment": "Declined",
    "deactivate": "Deactivated",
    "download": "Downloaded",
    "link_supabase_auth_user": "Linked authentication for",
    "login": "Signed in",
    "login_failed": "Sign-in failed",
    "logout": "Signed out",
    "print_slip": "Printed",
    "receive": "Recorded cash receipt for",
    "request_adjustment": "Requested",
    "request_documents": "Requested documents for",
    "request_fund_adjustment": "Requested amount adjustment for",
    "request_override": "Requested",
    "release": "Released",
    "return": "Returned",
    "reverse": "Reversed",
    "review": "Reviewed",
    "submit": "Submitted",
    "submit_liquidation": "Submitted liquidation for",
    "update": "Updated",
    "update_permissions": "Updated permissions for",
    "update_status": "Changed status for",
    "upload": "Uploaded",
    "upload_replenishment_support": "Uploaded supporting documents for",
    "validate": "Validated",
    "validate_and_post": "Validated and posted",
    "verify_advance_liquidation": "Verified",
    "verify_document": "Verified",
}


def describe_audit_entry(entry):
    action = entry["action"]
    entity_type = entry["entity_type"]
    entity_label = AUDIT_ENTITY_LABELS.get(entity_type, entity_type.replace("_", " "))
    entity_id = entry.get("entity_id")
    if entity_id is not None:
        entity_reference = f"#{entity_id}" if str(entity_id).isdigit() else str(entity_id)
        entity = f"{entity_label} {entity_reference}"
    else:
        entity = entity_label

    action_label = AUDIT_ACTION_LABELS.get(action, action.replace("_", " ").capitalize())
    if action in {"login", "login_failed", "logout"}:
        activity = action_label
    else:
        activity = f"{action_label} {entity}"

    before = str(entry.get("before_data") or "").strip()
    after = str(entry.get("after_data") or "").strip()
    if action == "login":
        details = "Authentication succeeded."
    elif action == "logout":
        details = "Session ended."
    elif action == "login_failed":
        details = "Authentication was unsuccessful."
    elif action == "reverse" and before and after:
        details = f"Original entry #{before}; reversal entry #{after}."
    elif action in {"release", "validate_and_post"} and before and after:
        details = f"Cash balance changed from {money(before):,.2f} to {money(after):,.2f}."
    elif action == "release" and after:
        details = f"Cash balance after release: {money(after):,.2f}."
    elif action in {"receive", "submit_liquidation", "advance_return"} and after:
        details = f"Amount: {money(after):,.2f}."
    elif action == "authorize_management_initiated" and after:
        details = f"Authorized amount: {money(after):,.2f}."
    elif action in {"request_adjustment", "request_fund_adjustment", "authorize_fund_adjustment"} and before and after:
        details = f"Amount changed from {money(before):,.2f} to {money(after):,.2f}."
    elif before and after:
        details = f"Changed from “{before}” to “{after}”."
    elif after and action == "create":
        details = f"Reference: {after}."
    elif after:
        details = f"Details: {after}."
    else:
        details = "No additional details were recorded."
    return activity, details


def audit(action, entity_type, entity_id=None, before=None, after=None):
    user = current_user() if has_request_context() else None
    execute(
        "INSERT INTO audit_logs(actor_id,action,entity_type,entity_id,before_data,after_data,ip_address,created_at) VALUES(?,?,?,?,?,?,?,?)",
        (
            user["id"] if user else None, action, entity_type, str(entity_id) if entity_id is not None else None,
            before, after, request.remote_addr if has_request_context() else None, utcnow(),
        ),
    )


def notify_users(recipient_ids, category, title, message, entity_type, entity_id, event_key):
    now = utcnow()
    for recipient_id in set(filter(None, recipient_ids)):
        execute(
            """INSERT INTO notifications(
                recipient_id,notification_key,category,title,message,entity_type,entity_id,created_at)
            VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(notification_key) DO NOTHING""",
            (
                recipient_id, f"{event_key}:{recipient_id}", category, title, message,
                entity_type, str(entity_id) if entity_id is not None else None, now,
            ),
        )


def notify_user(recipient_id, category, title, message, entity_type, entity_id, event_key):
    if recipient_id is not None:
        notify_users(
            [recipient_id], category, title, message, entity_type, entity_id, event_key,
        )


def notify_roles(roles, category, title, message, entity_type, entity_id, event_key, exclude=()):
    role_names = tuple(roles)
    if not role_names:
        return
    placeholders = ",".join("?" for _ in role_names)
    recipients = query(
        f"SELECT id FROM users WHERE active=1 AND role IN ({placeholders})",
        role_names,
    )
    excluded = set(exclude)
    notify_users(
        (row["id"] for row in recipients if row["id"] not in excluded),
        category, title, message, entity_type, entity_id, event_key,
    )


def notify_fund_cashiers(fund_id, category, title, message, entity_type, entity_id, event_key):
    recipients = query(
        """SELECT DISTINCT u.id FROM users u
        LEFT JOIN petty_cash_funds f ON f.id=?
        LEFT JOIN user_fund_assignments ufa ON ufa.fund_id=f.id AND ufa.user_id=u.id
        LEFT JOIN petty_cash_fund_assignments pfa ON pfa.fund_id=f.id AND pfa.user_id=u.id AND pfa.active=1
        WHERE u.active=1 AND u.role='CASHIER'
          AND (f.assigned_cashier_id=u.id OR ufa.user_id IS NOT NULL OR pfa.user_id IS NOT NULL)""",
        (fund_id,),
    )
    notify_users(
        (row["id"] for row in recipients), category, title, message,
        entity_type, entity_id, event_key,
    )


def next_control(prefix, table, column):
    year = datetime.now(timezone.utc).year
    with atomic() as db:
        if getattr(db, "is_postgres", False):
            return db.execute(
                "SELECT next_control_number(?) control_number",
                (prefix,),
            ).fetchone()["control_number"]
        row = db.execute(
            "SELECT last_number FROM control_number_sequences WHERE prefix=? AND year=?",
            (prefix, year),
        ).fetchone()
        if row is None:
            legacy = db.execute(
                f"SELECT MAX(CAST(substr({column}, -6) AS INTEGER)) FROM {table} WHERE {column} LIKE ?",
                (f"{prefix}-{year}-%",),
            ).fetchone()[0]
            db.execute(
                "INSERT INTO control_number_sequences(prefix,year,last_number) VALUES(?,?,?)",
                (prefix, year, legacy or 0),
            )
        db.execute(
            "UPDATE control_number_sequences SET last_number=last_number+1 WHERE prefix=? AND year=?",
            (prefix, year),
        )
        number = db.execute(
            "SELECT last_number FROM control_number_sequences WHERE prefix=? AND year=?",
            (prefix, year),
        ).fetchone()[0]
    return f"{prefix}-{year}-{number:06d}"


def voucher_to_dict(row):
    if not row:
        return None
    return {
        "id": row["id"], "control_number": row["control_number"],
        "transaction_date": row["transaction_date"], "requestor": row["requestor"],
        "department": row["department"], "payee": row["payee"],
        "particulars": row["particulars"], "reference_number": row["reference_number"],
        "amount_requested": str(row["amount_requested"]),
        "amount_approved": str(row["amount_approved"]) if row["amount_approved"] is not None else None,
        "amount_released": str(row["amount_released"]) if row["amount_released"] is not None else None,
        "status": row["status"], "remarks": row["remarks"],
    }


def generate_voucher_pdf_bytes(voucher, verification_token):
    output = io.BytesIO()
    pdf = canvas.Canvas(output, pagesize=A4)
    width, height = A4
    pdf.setTitle(f"Petty Cash Voucher {voucher['control_number']}")
    pdf.setFont("Helvetica-Bold", 17)
    pdf.drawCentredString(width / 2, height - 55, "PETTY CASH VOUCHER")
    pdf.setFont("Helvetica", 10)
    fields = (
        ("PCV Number", voucher["control_number"]),
        ("Transaction Date", voucher["transaction_date"]),
        ("Business Center", voucher.get("business_center", "")),
        ("Fund", voucher.get("fund_name", "")),
        ("Requestor / Department", f"{voucher['requestor']} / {voucher['department']}"),
        ("Payee", voucher["payee"]),
        ("Expense Category", voucher.get("category_name", "")),
        ("Reference Number", voucher.get("reference_number") or "N/A"),
        ("Particulars", voucher["particulars"]),
        ("Amount Requested", f"PHP {money(voucher['amount_requested']):,.2f}"),
        ("Amount Approved", f"PHP {money(voucher['amount_approved']):,.2f}" if voucher.get("amount_approved") is not None else "Pending approval"),
        ("Amount Released", f"PHP {money(voucher['amount_released']):,.2f}" if voucher.get("amount_released") is not None else "Not released"),
        ("Cash Recipient", voucher.get("received_by") or "To be completed at release"),
        ("Status", voucher.get("status", "Draft")),
    )
    y = height - 95
    for label, value in fields:
        pdf.setFont("Helvetica-Bold", 10)
        pdf.drawString(55, y, f"{label}:")
        pdf.setFont("Helvetica", 10)
        pdf.drawString(190, y, str(value)[:100])
        y -= 26
    pdf.setStrokeColorRGB(.7, .74, .71)
    pdf.line(55, y - 10, width - 55, y - 10)
    y -= 42
    signature_labels = ("Prepared By", "Reviewed By", "Approved By", "Released By", "Received By (Print Name / Signature)")
    for label in signature_labels:
        pdf.drawString(55, y, f"{label}: ______________________________")
        y -= 34
    widget = qr.QrCodeWidget(
        f"{app.config['PUBLIC_BASE_URL']}/api/public/vouchers/verify/{verification_token}"
    )
    bounds = widget.getBounds()
    qr_drawing = Drawing(72, 72, transform=[72 / (bounds[2]-bounds[0]), 0, 0,
                                           72 / (bounds[3]-bounds[1]), 0, 0])
    qr_drawing.add(widget)
    renderPDF.draw(qr_drawing, pdf, width - 130, 65)
    pdf.setFont("Helvetica", 8)
    pdf.drawString(55, 75, "Scan QR code to verify the voucher reference.")
    pdf.save()
    return output.getvalue()


def generate_replenishment_slip_pdf_bytes(replenishment):
    output = io.BytesIO()
    pdf = canvas.Canvas(output, pagesize=landscape(A4))
    width, height = landscape(A4)
    pdf.setTitle(f"Petty Cash Replenishment Slip {replenishment['control_number']}")
    pdf.setFont("Helvetica-Bold", 18)
    pdf.drawCentredString(width / 2, height - 42, "PETTY CASH REPLENISHMENT SLIP")
    pdf.setFont("Helvetica-Bold", 10)
    pdf.drawString(45, height - 68, f"Control No.: {replenishment['control_number']}")
    pdf.drawRightString(width - 45, height - 68, f"Date: {str(replenishment['initiation_date'] or '')[:10]}")
    pdf.setFont("Helvetica", 9)
    pdf.drawString(45, height - 86, f"Fund: {replenishment['fund_code']} - {replenishment['fund_name']}")
    pdf.drawString(45, height - 102, f"Business Center: {replenishment['business_center']}")
    if replenishment["management_initiated"]:
        pdf.setFont("Helvetica-Bold", 10)
        pdf.drawRightString(width - 45, height - 86, "MANAGEMENT-INITIATED")
    left, top = 45, height - 125
    table_width = width - 90
    source_width, detail_width = 145, table_width - 145 - 115
    amount_width = 115
    header_height, row_height = 25, 45
    columns = [left, left + source_width, left + source_width + detail_width, left + table_width]
    pdf.setStrokeColorRGB(.35, .43, .39)
    pdf.setFillColorRGB(.91, .95, .92)
    pdf.rect(left, top - header_height, table_width, header_height, stroke=1, fill=1)
    pdf.setFillColorRGB(.12, .17, .15)
    pdf.setFont("Helvetica-Bold", 9)
    pdf.drawString(left + 8, top - 16, "SOURCE OF FUND")
    pdf.drawString(columns[1] + 8, top - 16, "PARTICULARS")
    pdf.drawString(columns[2] + 8, top - 16, "AMOUNT")
    for column in columns[1:-1]:
        pdf.line(column, top, column, top - header_height - 4 * row_height)
    pdf.setFont("Helvetica", 9)
    for index, source_type in enumerate(("CHECK", "FORECOURT", "C-STORE", "OTHERS")):
        row_top = top - header_height - index * row_height
        row_bottom = row_top - row_height
        pdf.rect(left, row_bottom, table_width, row_height, stroke=1, fill=0)
        marker = "[X]" if replenishment["source_type"] == source_type else "[ ]"
        pdf.drawString(left + 8, row_top - 18, f"{marker} {source_type}")
        if replenishment["source_type"] == source_type:
            particulars = str(replenishment["source_particulars"] or "")
            reference = str(replenishment["source_reference"] or "")
            source_date = str(replenishment["source_date"] or "")[:10]
            detail = " / ".join(part for part in (
                particulars,
                f"Reference: {reference}" if reference else "",
                f"Date: {source_date}" if source_date else "",
            ) if part)
            pdf.drawString(columns[1] + 8, row_top - 18, detail[:100])
            pdf.drawRightString(columns[3] - 8, row_top - 18, f"{money(replenishment['requested_amount']):,.2f}")
    total_y = top - header_height - 4 * row_height - 20
    pdf.setFont("Helvetica-Bold", 10)
    pdf.drawRightString(columns[2] - 10, total_y, "TOTAL")
    pdf.drawRightString(columns[3] - 8, total_y, f"PHP {money(replenishment['requested_amount']):,.2f}")
    if replenishment["approved_amount"] is not None:
        pdf.setFont("Helvetica", 9)
        pdf.drawString(left, total_y, f"Approved: PHP {money(replenishment['approved_amount']):,.2f}")
    pdf.setFont("Helvetica", 9)
    pdf.drawString(left, total_y - 20, f"Status: {replenishment['status']}")
    pdf.drawString(
        left, total_y - 37,
        f"Actual amount received: PHP {money(replenishment['received_amount'] or 0):,.2f}",
    )
    if replenishment.get("approval_remarks"):
        pdf.drawString(left, total_y - 54, f"Approval remarks: {str(replenishment['approval_remarks'])[:115]}")
    signatories = (
        ("Prepared By", replenishment.get("prepared_by_name")),
        ("Approved By", replenishment.get("approved_by_name")),
        ("Received By", replenishment.get("received_by_name")),
        ("Checked & Validated By", replenishment.get("validated_by_name")),
    )
    signature_y = 70
    signature_width = (width - 90) / len(signatories)
    for index, (label, name) in enumerate(signatories):
        x = left + index * signature_width
        pdf.line(x, signature_y + 22, x + signature_width - 20, signature_y + 22)
        pdf.setFont("Helvetica", 8)
        pdf.drawString(x, signature_y + 8, str(name or ""))
        pdf.setFont("Helvetica-Bold", 8)
        pdf.drawString(x, signature_y - 5, label)
    pdf.save()
    return output.getvalue()


def save_private_document(storage_path, file_bytes, mime_type):
    stored_path = supabase_storage_upload(storage_path, file_bytes, mime_type)
    if stored_path:
        return stored_path
    safe_parts = [secure_filename(part) for part in PurePosixPath(storage_path).parts]
    target = os.path.abspath(os.path.join(app.config["UPLOAD_FOLDER"], *safe_parts))
    root = os.path.abspath(app.config["UPLOAD_FOLDER"])
    if os.path.commonpath((root, target)) != root:
        raise ValueError("Invalid private document path")
    os.makedirs(os.path.dirname(target), exist_ok=True)
    with open(target, "wb") as target_file:
        target_file.write(file_bytes)
    return storage_path


def document_path_for_voucher(voucher, category, version=1, extension=".pdf", file_key=None):
    category_prefix = {
        "Generated Voucher": "01_Generated_Voucher",
        "Signed Voucher": "02_Signed_Voucher",
        "Official Receipt": "03_Official_Receipt",
        "Sales Invoice": "04_Sales_Invoice",
        "Delivery Receipt": "05_Delivery_Receipt",
        "Supporting Documents": "06_Supporting_Documents",
        "Adjustment Documents": "07_Adjustment_Documents",
        "Other Attachments": "08_Other_Attachments",
    }.get(category, "08_Other_Attachments")
    suffix = f"_v{version}" if version > 1 else ""
    unique = f"_{file_key}" if file_key else ""
    return f"PCV/{voucher['transaction_date'][:4]}/{voucher['control_number']}/{category_prefix}{suffix}{unique}{extension}"


@app.route("/")
def index():
    if not current_user():
        return render_template(
            "login.html",
            show_demo_credentials=not IS_PRODUCTION and os.getenv("PCMS_DEMO_MODE", "0") == "1",
        )
    return render_template("app.html")


@app.post("/api/login")
def login():
    data = request.get_json(silent=True) or request.form
    email = (data.get("email") or "").strip().lower()
    password = data.get("password") or ""
    window_start = (datetime.now(timezone.utc) - timedelta(minutes=15)).isoformat()
    ip_address = request.remote_addr
    throttle_sql = """SELECT COUNT(*) attempts FROM login_history
        WHERE email=? AND success=0 AND created_at>=?"""
    throttle_args = [email, window_start]
    if ip_address:
        throttle_sql += " AND ip_address=?"
        throttle_args.append(ip_address)
    else:
        throttle_sql += " AND ip_address IS NULL"
    recent_failures = query(throttle_sql, tuple(throttle_args), one=True)["attempts"]
    if recent_failures >= 8:
        return (
            jsonify(error="Too many sign-in attempts. Please wait 15 minutes and try again."),
            429,
            {"Retry-After": "900"},
        )
    supabase_session = None
    if os.getenv("SUPABASE_URL") and os.getenv("SUPABASE_ANON_KEY"):
        supabase_session, auth_error = supabase_authenticate(email, password)
        user = query("SELECT * FROM users WHERE email=? AND active=1", (email,), one=True) if supabase_session else None
        if user and str(user["auth_user_id"] or "") != supabase_session.get("user", {}).get("id"):
            user = None
    else:
        user = query("SELECT * FROM users WHERE email=? AND active=1", (email,), one=True)
        if user and not check_password_hash(user["password_hash"], password):
            user = None
        auth_error = None
    if not user:
        execute(
            "INSERT INTO login_history(user_id,email,success,ip_address,user_agent,created_at) VALUES(NULL,?,0,?,?,?)",
            (email, request.remote_addr, request.user_agent.string[:500], utcnow()),
        )
        audit("login_failed", "user", email, after=auth_error or "invalid credentials")
        return jsonify(error="Invalid credentials"), 401
    session.clear()
    session["user_id"] = user["id"]
    session["session_instance_id"] = app.config["SESSION_INSTANCE_ID"]
    session["csrf_token"] = secrets.token_urlsafe(32)
    if supabase_session:
        session["supabase_access_token"] = supabase_session["access_token"]
    execute(
        "INSERT INTO login_history(user_id,email,success,ip_address,user_agent,created_at) VALUES(?,?,1,?,?,?)",
        (user["id"], email, request.remote_addr, request.user_agent.string[:500], utcnow()),
    )
    audit("login", "user", user["id"], after="authenticated")
    return jsonify(user={"id": user["id"], "email": user["email"], "full_name": user["full_name"], "role": user["role"]})


@app.post("/api/logout")
def logout():
    audit("logout", "user", session.get("user_id"))
    session.clear()
    return jsonify(ok=True)


@app.get("/api/me")
def me():
    user = current_user()
    if not user:
        return jsonify(user=None, csrf_token=session.get("csrf_token"))
    permissions = [row["permission_name"] for row in query(
        "SELECT permission_name FROM role_permissions WHERE role_name=? ORDER BY permission_name",
        (user["role"],),
    )]
    return jsonify(user=dict(user), permissions=permissions, csrf_token=session.get("csrf_token"))


@app.get("/api/notifications")
def list_notifications():
    user = current_user()
    if not user:
        return jsonify(error="Authentication required"), 401
    notifications = query(
        """SELECT id,category,title,message,entity_type,entity_id,created_at,read_at
        FROM notifications WHERE recipient_id=? ORDER BY id DESC LIMIT 100""",
        (user["id"],),
    )
    unread_count = query(
        "SELECT COUNT(*) FROM notifications WHERE recipient_id=? AND read_at IS NULL",
        (user["id"],), one=True,
    )[0]
    return jsonify(notifications=[dict(row) for row in notifications], unread_count=unread_count)


@app.get("/api/notifications/unread-count")
def notification_unread_count():
    user = current_user()
    if not user:
        return jsonify(error="Authentication required"), 401
    result = query(
        """SELECT COUNT(*) unread_count,COALESCE(MAX(id),0) latest_unread_id
        FROM notifications WHERE recipient_id=? AND read_at IS NULL""",
        (user["id"],), one=True,
    )
    return jsonify(
        unread_count=int(result["unread_count"]),
        latest_unread_id=int(result["latest_unread_id"]),
    )


@app.post("/api/notifications/<int:notification_id>/read")
def mark_notification_read(notification_id):
    user = current_user()
    if not user:
        return jsonify(error="Authentication required"), 401
    updated = execute(
        """UPDATE notifications SET read_at=COALESCE(read_at,?)
        WHERE id=? AND recipient_id=?""",
        (utcnow(), notification_id, user["id"]),
    )
    if updated.rowcount != 1:
        return jsonify(error="Notification not found"), 404
    return jsonify(ok=True)


@app.post("/api/notifications/mark-all-read")
def mark_all_notifications_read():
    user = current_user()
    if not user:
        return jsonify(error="Authentication required"), 401
    execute(
        "UPDATE notifications SET read_at=? WHERE recipient_id=? AND read_at IS NULL",
        (utcnow(), user["id"]),
    )
    return jsonify(ok=True)


@app.get("/api/approvals")
@role_required("OPERATIONS MANAGER", "ACCOUNTANT")
def approvals_queue():
    vouchers = query(
        """SELECT v.*,f.fund_name,c.name category_name FROM cash_vouchers v
        JOIN petty_cash_funds f ON f.id=v.fund_id JOIN expense_categories c ON c.id=v.category_id
        WHERE v.status IN ('Submitted','Under Review','Pending Approval') ORDER BY v.id"""
    )
    replenishments = query(
        """SELECT * FROM petty_cash_replenishments
        WHERE status='Submitted'
           OR (management_initiated=1 AND status IN ('Draft','Returned'))
        ORDER BY id"""
    )
    advances = query("SELECT * FROM cash_advances WHERE status='Pending Approval' ORDER BY id")
    return jsonify(
        vouchers=[{**voucher_to_dict(row), "fund_id": row["fund_id"], "fund_name": row["fund_name"],
                   "category_name": row["category_name"], "prepared_by": row["prepared_by"]} for row in vouchers],
        replenishments=[dict(row) for row in replenishments],
        advances=[dict(row) for row in advances],
    )


@app.get("/api/dashboard")
def dashboard():
    user = current_user()
    if not user:
        return jsonify(error="Authentication required"), 401
    start = request.args.get("start")
    end = request.args.get("end")
    center_id = request.args.get("business_center_id")
    if start and not valid_date(start) or end and not valid_date(end):
        return jsonify(error="Dates must use YYYY-MM-DD format"), 400
    funds = query(
        """SELECT DISTINCT f.* FROM petty_cash_funds f
        LEFT JOIN user_fund_assignments ufa ON ufa.fund_id=f.id AND ufa.user_id=?
        LEFT JOIN petty_cash_fund_assignments pfa ON pfa.fund_id=f.id AND pfa.user_id=? AND pfa.active=1
        WHERE (?!='CASHIER' OR f.assigned_cashier_id=? OR ufa.user_id IS NOT NULL OR pfa.user_id IS NOT NULL)
          AND (? IS NULL OR f.business_center_id=?)""",
        (user["id"], user["id"], user["role"], user["id"], center_id, center_id),
    )
    fund_ids = [row["id"] for row in funds]
    placeholders = ",".join("?" for _ in fund_ids) or "NULL"
    def scalar(sql, params=()):
        return query(sql, tuple(params), one=True)[0]
    voucher_args = tuple(fund_ids)
    date_filter = ""
    date_args = []
    if start:
        date_filter += " AND transaction_date>=?"
        date_args.append(start)
    if end:
        date_filter += " AND transaction_date<=?"
        date_args.append(end)
    ledger_rows = query(
        f"SELECT * FROM cash_ledger WHERE fund_id IN ({placeholders}){date_filter} ORDER BY transaction_date,id",
        voucher_args + tuple(date_args),
    )
    vouchers = query(
        f"""SELECT v.*,c.name category_name,b.name business_center
        FROM cash_vouchers v JOIN petty_cash_funds f ON f.id=v.fund_id
        JOIN expense_categories c ON c.id=v.category_id
        JOIN business_centers b ON b.id=f.business_center_id
        WHERE v.fund_id IN ({placeholders}){date_filter.replace('transaction_date','v.transaction_date')}
          AND v.status IN ('Released','Pending Liquidation','Partially Liquidated')""",
        voucher_args + tuple(date_args),
    )
    def group_sum(items, key, amount_key):
        grouped = {}
        for item in items:
            label = str(item[key] or "Unspecified")
            grouped[label] = grouped.get(label, Decimal("0.00")) + money(item[amount_key])
        return [{"label": label, "amount": str(amount)} for label, amount in sorted(grouped.items())]
    advances = query(
        f"""SELECT a.amount_released,
          COALESCE((SELECT SUM(CAST(l.expense_amount AS NUMERIC)) FROM cash_advance_liquidations l
            WHERE l.advance_id=a.id AND l.status='Verified'),0) expenses,
          COALESCE((SELECT SUM(CAST(r.amount AS NUMERIC)) FROM cash_advance_returns r WHERE r.advance_id=a.id),0) returns
          FROM cash_advances a WHERE a.fund_id IN ({placeholders}) AND a.status NOT IN ('Draft','Declined','Cancelled')""",
        voucher_args,
    )
    outstanding_advances = sum(
        (max(Decimal("0.00"), money(row["amount_released"] or "0") - money(row["expenses"]) - money(row["returns"])) for row in advances),
        Decimal("0.00"),
    )
    total_authorized = sum((money(r["authorized_amount"]) for r in funds), Decimal("0.00"))
    total_available = sum((ledger_balance(r["id"]) for r in funds), Decimal("0.00"))
    disbursed = sum(
        (money(r["credit"]) for r in ledger_rows
         if r["transaction_type"] in ("Cash Disbursement", "Cash Advance Released")),
        Decimal("0.00"),
    )
    replenished = sum((money(r["debit"]) for r in ledger_rows if r["transaction_type"] == "Replenishment Received"), Decimal("0.00"))
    shortages = sum((money(r["shortage"]) for r in query(
        f"SELECT shortage FROM cash_reconciliations WHERE fund_id IN ({placeholders}) AND shortage!='0.00'",
        voucher_args,
    )), Decimal("0.00"))
    overages = sum((money(r["overage"]) for r in query(
        f"SELECT overage FROM cash_reconciliations WHERE fund_id IN ({placeholders}) AND overage!='0.00'",
        voucher_args,
    )), Decimal("0.00"))
    pending_count = scalar(
        f"SELECT COUNT(*) FROM cash_vouchers WHERE fund_id IN ({placeholders}) AND status IN ('Submitted','Under Review','Pending Approval')",
        voucher_args,
    )
    result = {
        "totals": {
            "authorized_funds": str(total_authorized),
            "available_cash": str(total_available),
            "cash_disbursed": str(disbursed),
            "replenishments_received": str(replenished),
            "pending_vouchers": pending_count,
            "pending_approvals": scalar(f"SELECT COUNT(*) FROM cash_vouchers WHERE fund_id IN ({placeholders}) AND status='Pending Approval'", voucher_args),
            "declined_vouchers": scalar(f"SELECT COUNT(*) FROM cash_vouchers WHERE fund_id IN ({placeholders}) AND status='Declined'", voucher_args),
            "vouchers_for_adjustment": scalar(f"SELECT COUNT(*) FROM cash_vouchers WHERE fund_id IN ({placeholders}) AND status='For Adjustment'", voucher_args),
            "pending_replenishments": scalar(
                f"""SELECT COUNT(*) FROM petty_cash_replenishments WHERE fund_id IN ({placeholders})
                AND (status='Submitted' OR (management_initiated=1 AND status IN ('Draft','Returned')))""",
                voucher_args,
            ),
            "outstanding_cash_advances": str(outstanding_advances),
            "unliquidated_cash_advances": scalar(f"SELECT COUNT(*) FROM cash_advances WHERE fund_id IN ({placeholders}) AND status IN ('Released','Pending Liquidation','Partially Liquidated')", voucher_args),
            "cash_shortages": str(shortages),
            "cash_overages": str(overages),
        },
        "analytics": {
            "daily_cash_movement": [
                {"date": r["transaction_date"], "cash_in": str(money(r["debit"])), "cash_out": str(money(r["credit"]))}
                for r in ledger_rows
            ],
            "expenses_by_category": group_sum(vouchers, "category_name", "amount_released"),
            "expenses_by_payee": group_sum(vouchers, "payee", "amount_released"),
            "expenses_by_department": group_sum(vouchers, "department", "amount_released"),
            "expenses_by_business_center": group_sum(vouchers, "business_center", "amount_released"),
            "replenishment_trends": [
                {"date": r["transaction_date"], "amount": str(money(r["debit"]))}
                for r in ledger_rows if r["transaction_type"] == "Replenishment Received"
            ],
            "petty_cash_utilization": [
                {"fund": f["fund_name"], "available": str(ledger_balance(f["id"])),
                 "authorized": str(money(f["authorized_amount"]))}
                for f in funds
            ],
            "cash_variance_monitoring": [
                dict(r) for r in query(f"""SELECT control_number,shortage,overage,status
                    FROM cash_reconciliations WHERE fund_id IN ({placeholders})
                    ORDER BY id DESC LIMIT 20""", voucher_args)
            ],
        },
        "funds": [dict(r) for r in funds],
        "business_centers": [dict(r) for r in query(
            f"""SELECT DISTINCT b.id,b.name FROM business_centers b
            JOIN petty_cash_funds f ON f.business_center_id=b.id
            WHERE f.id IN ({placeholders}) ORDER BY b.name""",
            voucher_args,
        )],
        "recent_vouchers": [voucher_to_dict(r) for r in query(
            f"SELECT * FROM cash_vouchers WHERE fund_id IN ({placeholders}) ORDER BY id DESC LIMIT 8",
            voucher_args,
        )],
    }
    return jsonify(result)


@app.get("/api/funds")
def funds():
    user = current_user()
    if not user:
        return jsonify(error="Authentication required"), 401
    if user["role"] == "CASHIER":
        rows = query(
            """SELECT DISTINCT f.*,b.name business_center FROM petty_cash_funds f
            JOIN business_centers b ON b.id=f.business_center_id
            LEFT JOIN user_fund_assignments ufa ON ufa.fund_id=f.id AND ufa.user_id=?
            LEFT JOIN petty_cash_fund_assignments pfa ON pfa.fund_id=f.id AND pfa.user_id=? AND pfa.active=1
            WHERE f.assigned_cashier_id=? OR ufa.user_id IS NOT NULL OR pfa.user_id IS NOT NULL""",
            (user["id"], user["id"], user["id"]),
        )
    else:
        rows = query("SELECT f.*,b.name business_center FROM petty_cash_funds f JOIN business_centers b ON b.id=f.business_center_id")
    return jsonify(funds=[dict(r) for r in rows])


@app.post("/api/vouchers")
@role_required("CASHIER", "ACCOUNTANT")
@permission_required("voucher.create")
def create_voucher():
    data = request.get_json(silent=True) or {}
    user = current_user()
    fund = query("SELECT * FROM petty_cash_funds WHERE id=?", (data.get("fund_id"),), one=True)
    if not fund:
        return jsonify(error="Petty cash fund not found"), 400
    if not can_access_fund(user, fund["id"]):
        return jsonify(error="Fund is not assigned to this cashier"), 403
    if fund["status"] != "Active":
        return jsonify(error="Voucher creation is disabled for this fund"), 400
    transaction_date = data.get("transaction_date", date.today().isoformat())
    if not valid_date(transaction_date) or transaction_date > date.today().isoformat():
        return jsonify(error="Transaction date must be a valid date no later than today"), 400
    amount = money(data.get("amount_requested", "0"))
    if amount <= 0:
        return jsonify(error="Amount must be greater than zero"), 400
    if amount > money(fund["current_balance"]):
        return jsonify(error="Amount exceeds available fund balance"), 400
    required = ("requestor", "department", "payee", "particulars", "category_id")
    if any(not str(data.get(field, "")).strip() for field in required):
        return jsonify(error="Requestor, department, payee, category, and particulars are required"), 400
    if not query("SELECT id FROM expense_categories WHERE id=? AND active=1", (data["category_id"],), one=True):
        return jsonify(error="Active expense category is required"), 400
    control = next_control("PCV", "cash_vouchers", "control_number")
    verification_token = secrets.token_urlsafe(24)
    now = utcnow()
    voucher_for_pdf = {
        "control_number": control,
        "transaction_date": transaction_date,
        "business_center": query("SELECT name FROM business_centers WHERE id=?", (fund["business_center_id"],), one=True)["name"],
        "fund_name": fund["fund_name"],
        "requestor": data["requestor"].strip(),
        "department": data["department"].strip(),
        "payee": data["payee"].strip(),
        "category_name": query("SELECT name FROM expense_categories WHERE id=?", (data["category_id"],), one=True)["name"],
        "reference_number": data.get("reference_number"),
        "particulars": data["particulars"].strip(),
        "amount_requested": str(amount),
        "status": "Draft",
    }
    pdf_bytes = generate_voucher_pdf_bytes(voucher_for_pdf, verification_token)
    path = document_path_for_voucher(voucher_for_pdf, "Generated Voucher")
    stored_name = secrets.token_hex(16)
    with atomic():
        cur = execute(
            """INSERT INTO cash_vouchers(control_number,fund_id,transaction_date,requestor,department,payee,category_id,
            particulars,reference_number,amount_requested,payment_method,prepared_by,status,created_at,updated_at,
            business_center_id,verification_token)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                control, fund["id"], transaction_date,
                data["requestor"].strip(), data["department"].strip(), data["payee"].strip(), data["category_id"],
                data["particulars"].strip(), data.get("reference_number"), str(amount),
                data.get("payment_method", "Cash"), user["id"], "Draft", now, now,
                fund["business_center_id"], verification_token,
            ),
        )
        save_private_document(path, pdf_bytes, "application/pdf")
        execute(
            "INSERT INTO voucher_status_history(voucher_id,status,remarks,actor_id,created_at) VALUES(?,?,?,?,?)",
            (cur.lastrowid, "Draft", "Voucher created", user["id"], now),
        )
        document = execute(
            """INSERT INTO documents(voucher_id,category,original_name,stored_name,mime_type,uploaded_by,
            verified,version,created_at,file_size,storage_path,verification_status)
            VALUES(?,?,?,?,?,?,1,1,?,?,?,'Verified')""",
            (cur.lastrowid, "Generated Voucher", "01_Generated_Voucher.pdf", stored_name,
             "application/pdf", user["id"], now, len(pdf_bytes), path),
        )
        execute(
            """INSERT INTO document_versions(document_id,version,stored_name,original_name,file_size,mime_type,
            uploaded_by,created_at) VALUES(?,?,?,?,?,?,?,?)""",
            (document.lastrowid, 1, stored_name, "01_Generated_Voucher.pdf",
             len(pdf_bytes), "application/pdf", user["id"], now),
        )
    audit("create", "cash_voucher", cur.lastrowid, after=control)
    return jsonify(voucher={"id": cur.lastrowid, "control_number": control}), 201


@app.get("/api/vouchers")
def list_vouchers():
    user = current_user()
    if not user:
        return jsonify(error="Authentication required"), 401
    status = request.args.get("status")
    params = []
    sql = """SELECT DISTINCT v.*,f.assigned_cashier_id FROM cash_vouchers v
      JOIN petty_cash_funds f ON f.id=v.fund_id
      LEFT JOIN user_fund_assignments ufa ON ufa.fund_id=f.id AND ufa.user_id=?
      LEFT JOIN petty_cash_fund_assignments pfa ON pfa.fund_id=f.id AND pfa.user_id=? AND pfa.active=1"""
    params.extend([user["id"], user["id"]])
    conditions = []
    if user["role"] == "CASHIER":
        conditions.append("(f.assigned_cashier_id=? OR ufa.user_id IS NOT NULL OR pfa.user_id IS NOT NULL)")
        params.append(user["id"])
    if status:
        conditions.append("v.status=?")
        params.append(status)
    if conditions:
        sql += " WHERE " + " AND ".join(conditions)
    sql += " ORDER BY v.id DESC LIMIT 200"
    rows = query(sql, tuple(params))
    return jsonify(vouchers=[{**voucher_to_dict(r), "fund_id": r["fund_id"]} for r in rows])


@app.get("/api/vouchers/<int:voucher_id>/print")
@permission_required("voucher.view")
def print_voucher(voucher_id):
    row = query(
        """SELECT v.*,f.fund_name,b.name business_center,c.name category_name
        FROM cash_vouchers v
        JOIN petty_cash_funds f ON f.id=v.fund_id
        JOIN business_centers b ON b.id=f.business_center_id
        JOIN expense_categories c ON c.id=v.category_id
        WHERE v.id=?""",
        (voucher_id,), one=True,
    )
    if not row:
        return jsonify(error="Voucher not found"), 404
    if not can_access_fund(current_user(), row["fund_id"]):
        return jsonify(error="Fund access denied"), 403
    pdf_bytes = generate_voucher_pdf_bytes(dict(row), row["verification_token"])
    audit("print_voucher", "cash_voucher", voucher_id)
    return send_file(
        io.BytesIO(pdf_bytes),
        mimetype="application/pdf",
        as_attachment=False,
        download_name=f"{row['control_number']}.pdf",
    )


def set_voucher_status(voucher_id, status, remarks=None):
    user = current_user()
    row = query("SELECT * FROM cash_vouchers WHERE id=?", (voucher_id,), one=True)
    if not row:
        return None, ("Voucher not found", 404)
    now = utcnow()
    execute("UPDATE cash_vouchers SET status=?,remarks=?,updated_at=? WHERE id=?", (status, remarks, now, voucher_id))
    execute(
        "INSERT INTO voucher_status_history(voucher_id,status,remarks,actor_id,created_at) VALUES(?,?,?,?,?)",
        (voucher_id, status, remarks, user["id"], now),
    )
    return row, None


@app.post("/api/vouchers/<int:voucher_id>/submit")
@role_required("CASHIER", "ACCOUNTANT")
@permission_required("voucher.submit")
def submit_voucher(voucher_id):
    row = query("SELECT v.*,f.assigned_cashier_id FROM cash_vouchers v JOIN petty_cash_funds f ON f.id=v.fund_id WHERE v.id=?", (voucher_id,), one=True)
    if not row:
        return jsonify(error="Voucher not found"), 404
    if current_user()["role"] == "CASHIER" and not can_access_fund(current_user(), row["fund_id"]):
        return jsonify(error="Fund is not assigned to this cashier"), 403
    if row["prepared_by"] != current_user()["id"] and current_user()["role"] == "CASHIER":
        return jsonify(error="Only the preparer may submit this voucher"), 403
    if row["status"] not in ("Draft", "For Adjustment", "Adjusted"):
        return jsonify(error="Only draft or returned vouchers can be submitted"), 400
    now = utcnow()
    with atomic():
        set_voucher_status(voucher_id, "Submitted")
        notify_roles(
            ("ACCOUNTANT",), "request", "Voucher submitted for review",
            f"{row['control_number']} was submitted and is waiting for Accountant review.",
            "cash_voucher", voucher_id, f"voucher:{voucher_id}:submitted:{now}",
            exclude=(current_user()["id"],),
        )
    audit("submit", "cash_voucher", voucher_id)
    return jsonify(ok=True)


@app.post("/api/vouchers/<int:voucher_id>/review")
@role_required("ACCOUNTANT")
@permission_required("voucher.review")
def review_voucher(voucher_id):
    row = query("SELECT * FROM cash_vouchers WHERE id=?", (voucher_id,), one=True)
    if not row:
        return jsonify(error="Voucher not found"), 404
    if row["prepared_by"] == current_user()["id"]:
        return jsonify(error="You cannot review a voucher you prepared"), 403
    if row["status"] not in ("Submitted", "Under Review"):
        return jsonify(error="Only submitted vouchers can be reviewed"), 400
    remarks = (request.get_json(silent=True) or {}).get("remarks", "").strip()
    now = utcnow()
    with atomic():
        execute(
            "UPDATE cash_vouchers SET status='Pending Approval',reviewed_by=?,remarks=?,updated_at=? WHERE id=?",
            (current_user()["id"], remarks, now, voucher_id),
        )
        execute(
            "INSERT INTO voucher_status_history(voucher_id,status,remarks,actor_id,created_at) VALUES(?,?,?,?,?)",
            (voucher_id, "Pending Approval", remarks or "Accountant review complete", current_user()["id"], now),
        )
        execute(
            "INSERT INTO voucher_approvals(voucher_id,actor_id,action,remarks,created_at) VALUES(?,?,?,?,?)",
            (voucher_id, current_user()["id"], "Reviewed", remarks, now),
        )
        notify_roles(
            ("OPERATIONS MANAGER",), "request", "Voucher ready for approval",
            f"{row['control_number']} completed Accountant review and is awaiting Operations Manager approval.",
            "cash_voucher", voucher_id, f"voucher:{voucher_id}:reviewed:{now}",
            exclude=(current_user()["id"],),
        )
    audit("review", "cash_voucher", voucher_id, before=row["status"], after="Pending Approval")
    return jsonify(ok=True)


@app.post("/api/vouchers/<int:voucher_id>/return")
@role_required("ACCOUNTANT", "OPERATIONS MANAGER")
def return_voucher(voucher_id):
    remarks = ((request.get_json(silent=True) or {}).get("remarks") or "").strip()
    if not remarks:
        return jsonify(error="Remarks are required when returning a voucher"), 400
    row = query("SELECT * FROM cash_vouchers WHERE id=?", (voucher_id,), one=True)
    if not row:
        return jsonify(error="Voucher not found"), 404
    if row["status"] not in ("Submitted", "Under Review", "Pending Approval"):
        return jsonify(error="Voucher cannot be returned from its current status"), 400
    now = utcnow()
    with atomic():
        execute(
            "UPDATE cash_vouchers SET status='For Adjustment',remarks=?,updated_at=? WHERE id=?",
            (remarks, now, voucher_id),
        )
        execute(
            "INSERT INTO voucher_status_history(voucher_id,status,remarks,actor_id,created_at) VALUES(?,?,?,?,?)",
            (voucher_id, "For Adjustment", remarks, current_user()["id"], now),
        )
        execute(
            "INSERT INTO voucher_approvals(voucher_id,actor_id,action,remarks,created_at) VALUES(?,?,?,?,?)",
            (voucher_id, current_user()["id"], "Returned", remarks, now),
        )
        notify_user(
            row["prepared_by"], "request", "Voucher returned for correction",
            f"{row['control_number']} was returned. Reason: {remarks}",
            "cash_voucher", voucher_id, f"voucher:{voucher_id}:returned:{now}",
        )
    audit("return", "cash_voucher", voucher_id, before=row["status"], after="For Adjustment")
    return jsonify(ok=True)


@app.post("/api/vouchers/<int:voucher_id>/approve")
@role_required("OPERATIONS MANAGER")
@permission_required("voucher.approve")
def approve_voucher(voucher_id):
    data = request.get_json(silent=True) or {}
    row = query("SELECT * FROM cash_vouchers WHERE id=?", (voucher_id,), one=True)
    if not row:
        return jsonify(error="Voucher not found"), 404
    if row["prepared_by"] == current_user()["id"]:
        return jsonify(error="Cannot approve your own transaction"), 403
    if row["status"] != "Pending Approval":
        return jsonify(error="Voucher must complete accountant review before approval"), 400
    approved = money(data.get("amount_approved", row["amount_requested"]))
    requested = money(row["amount_requested"])
    if approved <= 0 or approved > requested:
        return jsonify(error="Approved amount must be between zero and the requested amount"), 400
    remarks = data.get("remarks")
    if approved != requested and not remarks:
        return jsonify(error="Remarks are required for a reduced approval"), 400
    now = utcnow()
    with atomic():
        execute(
            "UPDATE cash_vouchers SET amount_approved=?,approved_by=?,status='Approved',remarks=?,updated_at=? WHERE id=? AND status='Pending Approval'",
            (str(approved), current_user()["id"], remarks, now, voucher_id),
        )
        execute(
            "INSERT INTO voucher_approvals(voucher_id,actor_id,action,remarks,created_at) VALUES(?,?,?,?,?)",
            (voucher_id, current_user()["id"], "Approved", remarks or "", now),
        )
        execute(
            "INSERT INTO voucher_status_history(voucher_id,status,remarks,actor_id,created_at) VALUES(?,?,?,?,?)",
            (voucher_id, "Approved", remarks, current_user()["id"], now),
        )
        notify_user(
            row["prepared_by"], "approval", "Voucher approved",
            f"{row['control_number']} was approved for {money(approved):,.2f}."
            + (f" Remarks: {remarks}" if remarks else ""),
            "cash_voucher", voucher_id, f"voucher:{voucher_id}:approved:{now}",
        )
    audit("approve", "cash_voucher", voucher_id, before=row["status"], after="Approved")
    return jsonify(ok=True)


@app.post("/api/vouchers/<int:voucher_id>/decline")
@role_required("OPERATIONS MANAGER")
@permission_required("voucher.decline")
def decline_voucher(voucher_id):
    data = request.get_json(silent=True) or {}
    remarks = (data.get("remarks") or "").strip()
    if not remarks:
        return jsonify(error="Remarks are required to decline a voucher"), 400
    row = query("SELECT * FROM cash_vouchers WHERE id=?", (voucher_id,), one=True)
    if not row:
        return jsonify(error="Voucher not found"), 404
    if row["status"] != "Pending Approval" or row["prepared_by"] == current_user()["id"]:
        return jsonify(error="Voucher is not eligible for approval decision"), 400
    now = utcnow()
    with atomic():
        set_voucher_status(voucher_id, "Declined", remarks)
        execute("INSERT INTO voucher_approvals(voucher_id,actor_id,action,remarks,created_at) VALUES(?,?,?,?,?)",
                (voucher_id, current_user()["id"], "Declined", remarks, now))
        notify_user(
            row["prepared_by"], "decline", "Voucher declined",
            f"{row['control_number']} was declined. Reason: {remarks}",
            "cash_voucher", voucher_id, f"voucher:{voucher_id}:declined:{now}",
        )
    audit("decline", "cash_voucher", voucher_id, before=row["status"], after="Declined")
    return jsonify(ok=True)


@app.post("/api/vouchers/<int:voucher_id>/release")
@role_required("CASHIER")
@permission_required("voucher.release")
def release_voucher(voucher_id):
    data = request.get_json(silent=True) or {}
    received_by = (data.get("received_by") or "").strip()
    row = query("SELECT v.*,f.assigned_cashier_id,f.current_balance FROM cash_vouchers v JOIN petty_cash_funds f ON f.id=v.fund_id WHERE v.id=?", (voucher_id,), one=True)
    if not row:
        return jsonify(error="Voucher not found"), 404
    if not can_access_fund(current_user(), row["fund_id"]):
        return jsonify(error="Fund is not assigned to this cashier"), 403
    if row["status"] not in ("Approved", "Adjusted"):
        return jsonify(error="Voucher must be approved before release"), 400
    amount = money(row["amount_approved"])
    if not received_by:
        return jsonify(error="Cash recipient is required"), 400
    now = utcnow()
    with atomic() as db:
        locked = db.execute("SELECT status FROM cash_vouchers WHERE id=?", (voucher_id,)).fetchone()
        if not locked or locked["status"] not in ("Approved", "Adjusted"):
            return jsonify(error="Voucher has already changed state"), 409
        before_balance = ledger_balance(row["fund_id"], db)
        if amount > before_balance:
            return jsonify(error="Insufficient petty cash balance"), 400
        updated = execute(
            "UPDATE cash_vouchers SET amount_released=?,released_by=?,received_by=?,status='Released',updated_at=? WHERE id=? AND status IN ('Approved','Adjusted')",
            (str(amount), current_user()["id"], received_by, now, voucher_id),
        )
        if updated.rowcount != 1:
            return jsonify(error="Voucher has already changed state"), 409
        execute(
            "INSERT INTO cash_disbursements(voucher_id,amount,released_by,received_by,released_at) VALUES(?,?,?,?,?)",
            (voucher_id, str(amount), current_user()["id"], received_by, now),
        )
        _, after_balance = post_ledger(
            row["fund_id"], "Cash Disbursement", "cash_voucher", voucher_id, row["control_number"],
            cash_out=amount, actor_id=current_user()["id"], remarks="Approved cash released",
        )
        execute(
            "INSERT INTO voucher_status_history(voucher_id,status,remarks,actor_id,created_at) VALUES(?,?,?,?,?)",
            (voucher_id, "Released", "Cash released", current_user()["id"], now),
        )
    audit("release", "cash_voucher", voucher_id, before=str(before_balance), after=str(after_balance))
    return jsonify(ok=True, amount=str(amount), current_balance=str(after_balance))


@app.post("/api/replenishments")
@role_required("CASHIER", "ACCOUNTANT", "OPERATIONS MANAGER")
@permission_required("replenishment.create")
def create_replenishment():
    data = request.get_json(silent=True) or {}
    user = current_user()
    fund = query("SELECT * FROM petty_cash_funds WHERE id=?", (data.get("fund_id"),), one=True)
    if not fund or not can_access_fund(user, fund["id"]):
        return jsonify(error="Authorized fund not found"), 403
    try:
        details = parse_replenishment_details(data)
        amount = money(data.get("requested_amount"))
    except (InvalidOperation, ValueError) as error:
        return jsonify(error=str(error)), 400
    if amount <= 0:
        return jsonify(error="Requested amount must be greater than zero"), 400
    control = next_control("PCR", "petty_cash_replenishments", "control_number")
    now = utcnow()
    initiation_type = {
        "CASHIER": "CASHIER_INITIATED",
        "ACCOUNTANT": "ACCOUNTANT_INITIATED",
        "OPERATIONS MANAGER": "MANAGEMENT_INITIATED",
    }[user["role"]]
    with atomic():
        cur = execute(
            """INSERT INTO petty_cash_replenishments(
                control_number,fund_id,request_date,requested_amount,prepared_by,initiated_by,
                initiation_type,initiation_date,management_initiated,source_type,source_particulars,
                source_reference,source_date,status,created_at)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (control, fund["id"], date.today().isoformat(), str(amount), user["id"], user["id"],
             initiation_type, now, int(user["role"] == "OPERATIONS MANAGER"), details["source_type"],
             details["source_particulars"], details["source_reference"], details["source_date"],
             "Draft", now),
        )
        execute(
            "INSERT INTO replenishment_approvals(replenishment_id,actor_id,action,remarks,created_at) VALUES(?,?,?,?,?)",
            (cur.lastrowid, user["id"], "Created", "Management-initiated" if user["role"] == "OPERATIONS MANAGER" else "", now),
        )
    audit("create", "replenishment", cur.lastrowid, after=f"{control}:{initiation_type}")
    return jsonify(replenishment={"id": cur.lastrowid, "control_number": control}), 201


def parse_replenishment_details(data):
    source_type = (data.get("source_type") or "").strip().upper()
    valid_sources = {"CHECK", "FORECOURT", "C-STORE", "OTHERS"}
    if source_type not in valid_sources:
        raise ValueError("Select CHECK, FORECOURT, C-STORE, or OTHERS as the source")
    particulars = (data.get("source_particulars") or "").strip()
    reference = (data.get("source_reference") or "").strip()
    raw_source_date = data.get("source_date")
    source_date = (
        raw_source_date.isoformat()
        if isinstance(raw_source_date, date)
        else (raw_source_date or "").strip()
    ) or None
    if not particulars:
        raise ValueError("Source particulars are required")
    if len(particulars) > 500 or len(reference) > 120:
        raise ValueError("Source particulars or reference are too long")
    if source_type in {"CHECK", "FORECOURT", "C-STORE"} and not reference:
        raise ValueError("Bank/check number or adjustment slip number is required")
    if source_type in {"CHECK", "FORECOURT", "C-STORE"} and not valid_date(source_date):
        raise ValueError("A valid source date is required")
    if source_date and not valid_date(source_date):
        raise ValueError("Source date must use YYYY-MM-DD format")
    return {
        "source_type": source_type,
        "source_particulars": particulars,
        "source_reference": reference or None,
        "source_date": source_date,
    }


def replenishment_has_supporting_documents(replenishment_id):
    return query(
        """SELECT 1 FROM documents
        WHERE replenishment_id=? AND category='Supporting Documents' LIMIT 1""",
        (replenishment_id,), one=True,
    ) is not None


def replenishment_source_error(replenishment):
    try:
        parse_replenishment_details(dict(replenishment))
    except ValueError as error:
        return str(error)
    return None


@app.put("/api/replenishments/<int:replenishment_id>")
@role_required("CASHIER", "ACCOUNTANT", "OPERATIONS MANAGER")
@permission_required("replenishment.create")
def update_replenishment(replenishment_id):
    row = query("SELECT * FROM petty_cash_replenishments WHERE id=?", (replenishment_id,), one=True)
    if not row:
        return jsonify(error="Replenishment not found"), 404
    if row["prepared_by"] != current_user()["id"] or row["status"] not in ("Draft", "Returned"):
        return jsonify(error="Only the preparer can edit a draft or returned replenishment"), 403
    data = request.get_json(silent=True) or {}
    fund = query("SELECT id FROM petty_cash_funds WHERE id=?", (data.get("fund_id"),), one=True)
    if not fund or not can_access_fund(current_user(), fund["id"]):
        return jsonify(error="Authorized fund not found"), 403
    try:
        details = parse_replenishment_details(data)
        amount = money(data.get("requested_amount"))
    except (InvalidOperation, ValueError) as error:
        return jsonify(error=str(error)), 400
    if amount <= 0:
        return jsonify(error="Requested amount must be greater than zero"), 400
    now = utcnow()
    with atomic():
        execute(
            """UPDATE petty_cash_replenishments SET fund_id=?,requested_amount=?,source_type=?,
                source_particulars=?,source_reference=?,source_date=?,status='Draft'
            WHERE id=? AND status IN ('Draft','Returned')""",
            (fund["id"], str(amount), details["source_type"], details["source_particulars"],
             details["source_reference"], details["source_date"], replenishment_id),
        )
        execute(
            "INSERT INTO replenishment_approvals(replenishment_id,actor_id,action,remarks,created_at) VALUES(?,?,?,?,?)",
            (replenishment_id, current_user()["id"], "Updated", "", now),
        )
    audit("update", "replenishment", replenishment_id, before=row["status"], after="Draft")
    return jsonify(ok=True)


@app.get("/api/replenishments")
def list_replenishments():
    user = current_user()
    if not user:
        return jsonify(error="Authentication required"), 401
    if user["role"] == "CASHIER":
        rows = query(
            """SELECT r.*,f.fund_code,f.fund_name,b.name business_center,
                iu.full_name initiator_name,pu.full_name prepared_by_name,
                au.full_name approved_by_name,ru.full_name received_by_name,
                vu.full_name validated_by_name
            FROM petty_cash_replenishments r JOIN petty_cash_funds f ON f.id=r.fund_id
            JOIN business_centers b ON b.id=f.business_center_id
            LEFT JOIN users iu ON iu.id=r.initiated_by
            LEFT JOIN users pu ON pu.id=r.prepared_by
            LEFT JOIN users au ON au.id=r.approved_by
            LEFT JOIN users ru ON ru.id=r.received_by
            LEFT JOIN users vu ON vu.id=r.validated_by
            LEFT JOIN user_fund_assignments ufa ON ufa.fund_id=f.id AND ufa.user_id=?
            LEFT JOIN petty_cash_fund_assignments pfa ON pfa.fund_id=f.id AND pfa.user_id=? AND pfa.active=1
            WHERE f.assigned_cashier_id=? OR ufa.user_id IS NOT NULL OR pfa.user_id IS NOT NULL ORDER BY r.id DESC""",
            (user["id"], user["id"], user["id"]),
        )
    else:
        rows = query(
            """SELECT r.*,f.fund_code,f.fund_name,b.name business_center,
                iu.full_name initiator_name,pu.full_name prepared_by_name,
                au.full_name approved_by_name,ru.full_name received_by_name,
                vu.full_name validated_by_name
            FROM petty_cash_replenishments r JOIN petty_cash_funds f ON f.id=r.fund_id
            JOIN business_centers b ON b.id=f.business_center_id
            LEFT JOIN users iu ON iu.id=r.initiated_by
            LEFT JOIN users pu ON pu.id=r.prepared_by
            LEFT JOIN users au ON au.id=r.approved_by
            LEFT JOIN users ru ON ru.id=r.received_by
            LEFT JOIN users vu ON vu.id=r.validated_by
            ORDER BY r.id DESC"""
        )
    return jsonify(replenishments=[dict(r) for r in rows])


@app.get("/api/replenishments/<int:replenishment_id>/history")
def replenishment_history(replenishment_id):
    user = current_user()
    if not user:
        return jsonify(error="Authentication required"), 401
    row = query(
        "SELECT id,fund_id FROM petty_cash_replenishments WHERE id=?",
        (replenishment_id,), one=True,
    )
    if not row:
        return jsonify(error="Replenishment not found"), 404
    if user["role"] == "CASHIER" and not can_access_fund(user, row["fund_id"]):
        return jsonify(error="Fund access denied"), 403
    history = query(
        """SELECT a.action,a.remarks,a.created_at,u.full_name actor_name,u.role actor_role
        FROM replenishment_approvals a JOIN users u ON u.id=a.actor_id
        WHERE a.replenishment_id=? ORDER BY a.id""",
        (replenishment_id,),
    )
    return jsonify(history=[dict(item) for item in history])


@app.get("/api/replenishments/monitoring")
@role_required("OPERATIONS MANAGER")
def replenishment_monitoring():
    filters = []
    params = []
    initiator_id = request.args.get("initiator")
    center_id = request.args.get("business_center_id")
    start = request.args.get("start")
    end = request.args.get("end")
    status = request.args.get("status")
    for label, value in (("Initiator", initiator_id), ("Business center", center_id)):
        if value and not value.isdigit():
            return jsonify(error=f"{label} filter must be a valid ID"), 400
    if start and not valid_date(start) or end and not valid_date(end):
        return jsonify(error="Dates must use YYYY-MM-DD format"), 400
    if start and end and start > end:
        return jsonify(error="Start date must not be after end date"), 400
    statuses = ("Draft", "Submitted", "Approved", "Returned", "Declined", "Pending Validation", "Posted", "Reversed")
    if status and status not in statuses:
        return jsonify(error="Unsupported replenishment status"), 400
    if initiator_id:
        filters.append("r.initiated_by=?")
        params.append(int(initiator_id))
    if center_id:
        filters.append("f.business_center_id=?")
        params.append(int(center_id))
    if start:
        filters.append("r.initiation_date>=?")
        params.append(start)
    if end:
        filters.append("r.initiation_date<?")
        params.append((date.fromisoformat(end) + timedelta(days=1)).isoformat())
    if status:
        filters.append("r.status=?")
        params.append(status)
    where = f" WHERE {' AND '.join(filters)}" if filters else ""
    summary = query(
        f"""SELECT
            SUM(CASE WHEN r.status='Submitted' THEN 1 ELSE 0 END) pending_requests,
            SUM(CASE WHEN r.initiation_type='CASHIER_INITIATED' THEN 1 ELSE 0 END) cashier_initiated,
            SUM(CASE WHEN r.initiation_type='ACCOUNTANT_INITIATED' THEN 1 ELSE 0 END) accountant_initiated,
            SUM(CASE WHEN r.initiation_type='MANAGEMENT_INITIATED' THEN 1 ELSE 0 END) management_initiated,
            SUM(CASE WHEN r.status='Approved' THEN 1 ELSE 0 END) approved,
            SUM(CASE WHEN r.status='Declined' THEN 1 ELSE 0 END) declined,
            SUM(CASE WHEN r.status='Approved' THEN 1 ELSE 0 END) awaiting_receipt,
            SUM(CASE WHEN r.status='Pending Validation' THEN 1 ELSE 0 END) pending_validation,
            SUM(CASE WHEN r.status='Posted' THEN 1 ELSE 0 END) posted
        FROM petty_cash_replenishments r JOIN petty_cash_funds f ON f.id=r.fund_id{where}""",
        tuple(params), one=True,
    )
    rows = query(
        f"""SELECT r.*,f.fund_code,f.fund_name,b.name business_center,
            iu.full_name initiator_name,pu.full_name prepared_by_name,
            au.full_name approved_by_name,ru.full_name received_by_name,
            vu.full_name validated_by_name
        FROM petty_cash_replenishments r JOIN petty_cash_funds f ON f.id=r.fund_id
        JOIN business_centers b ON b.id=f.business_center_id
        LEFT JOIN users iu ON iu.id=r.initiated_by
        LEFT JOIN users pu ON pu.id=r.prepared_by
        LEFT JOIN users au ON au.id=r.approved_by
        LEFT JOIN users ru ON ru.id=r.received_by
        LEFT JOIN users vu ON vu.id=r.validated_by{where}
        ORDER BY r.id DESC""",
        tuple(params),
    )
    return jsonify(
        summary={key: int(summary[key] or 0) for key in (
            "pending_requests", "cashier_initiated", "accountant_initiated",
            "management_initiated", "approved", "declined", "awaiting_receipt",
            "pending_validation", "posted",
        )},
        replenishments=[dict(row) for row in rows],
        initiators=[dict(row) for row in query(
            """SELECT id,full_name,role FROM users
            WHERE active=1 AND role IN ('CASHIER','ACCOUNTANT','OPERATIONS MANAGER')
            ORDER BY full_name"""
        )],
        business_centers=[dict(row) for row in query(
            "SELECT id,name FROM business_centers WHERE active=1 ORDER BY name"
        )],
        statuses=statuses,
    )


@app.get("/api/replenishments/<int:replenishment_id>/slip.pdf")
@permission_required("replenishment.view")
def download_replenishment_slip(replenishment_id):
    row = query(
        """SELECT r.*,f.fund_code,f.fund_name,b.name business_center,
            pu.full_name prepared_by_name,au.full_name approved_by_name,
            ru.full_name received_by_name,vu.full_name validated_by_name
        FROM petty_cash_replenishments r
        JOIN petty_cash_funds f ON f.id=r.fund_id
        JOIN business_centers b ON b.id=f.business_center_id
        LEFT JOIN users pu ON pu.id=r.prepared_by
        LEFT JOIN users au ON au.id=r.approved_by
        LEFT JOIN users ru ON ru.id=r.received_by
        LEFT JOIN users vu ON vu.id=r.validated_by
        WHERE r.id=?""",
        (replenishment_id,), one=True,
    )
    if not row:
        return jsonify(error="Replenishment not found"), 404
    row = dict(row)
    if not can_access_fund(current_user(), row["fund_id"]):
        return jsonify(error="Fund access denied"), 403
    output = io.BytesIO(generate_replenishment_slip_pdf_bytes(row))
    audit("print_slip", "replenishment", replenishment_id)
    return send_file(
        output, mimetype="application/pdf", as_attachment=True,
        download_name=f"{row['control_number']}_Replenishment_Slip.pdf",
    )


@app.post("/api/replenishments/<int:replenishment_id>/documents")
@role_required("OPERATIONS MANAGER", "ACCOUNTANT", "CASHIER")
@permission_required("document.upload")
def upload_replenishment_documents(replenishment_id):
    replenishment = query(
        "SELECT * FROM petty_cash_replenishments WHERE id=?",
        (replenishment_id,), one=True,
    )
    if not replenishment:
        return jsonify(error="Replenishment not found"), 404
    if replenishment["prepared_by"] != current_user()["id"] or replenishment["status"] not in ("Draft", "Returned"):
        return jsonify(error="Only the preparer can add supporting documents to a draft or returned slip"), 403
    if not can_access_fund(current_user(), replenishment["fund_id"]):
        return jsonify(error="Fund access denied"), 403
    files = request.files.getlist("files") or ([request.files["file"]] if "file" in request.files else [])
    if not files or any(not item.filename for item in files):
        return jsonify(error="At least one named supporting document is required"), 400
    uploads = []
    for uploaded in files:
        original_name = secure_filename(uploaded.filename)
        extension = os.path.splitext(original_name)[1].lower()
        if extension not in {".pdf", ".jpg", ".jpeg", ".png"}:
            return jsonify(error="Only PDF, JPG, JPEG, and PNG documents are allowed"), 400
        content = uploaded.read()
        if not content or len(content) > app.config["MAX_CONTENT_LENGTH"]:
            return jsonify(error="Document is empty or exceeds the 15 MB limit"), 413
        valid_signature = (
            (extension == ".pdf" and content.startswith(b"%PDF-"))
            or (extension in (".jpg", ".jpeg") and content.startswith(b"\xff\xd8\xff"))
            or (extension == ".png" and content.startswith(b"\x89PNG\r\n\x1a\n"))
        )
        if not valid_signature:
            return jsonify(error=f"File content does not match {extension} format"), 400
        mime_type = {".pdf": "application/pdf", ".jpg": "image/jpeg",
                     ".jpeg": "image/jpeg", ".png": "image/png"}[extension]
        version = query(
            """SELECT COALESCE(MAX(version),0) version FROM documents
            WHERE replenishment_id=? AND category='Supporting Documents' AND original_name=?""",
            (replenishment_id, original_name), one=True,
        )["version"] + 1
        stored_name = secrets.token_hex(16)
        year = str(replenishment["initiation_date"] or replenishment["request_date"])[:4]
        storage_path = (
            f"Replenishments/{year}/{replenishment['control_number']}/"
            f"{stored_name}{extension}"
        )
        try:
            save_private_document(storage_path, content, mime_type)
        except RuntimeError as error:
            app.logger.exception("Private storage rejected a replenishment document upload")
            return jsonify(error=str(error)), 503
        except OSError:
            app.logger.exception("Could not save a replenishment document")
            return jsonify(error="Supporting document storage is unavailable. Check the private storage configuration and retry."), 503
        uploads.append((original_name, content, mime_type, storage_path, stored_name, version))
    now = utcnow()
    created = []
    with atomic():
        for original_name, content, mime_type, storage_path, stored_name, version in uploads:
            cur = execute(
                """INSERT INTO documents(voucher_id,replenishment_id,category,original_name,stored_name,
                    mime_type,uploaded_by,verified,version,created_at,file_size,storage_path,verification_status)
                VALUES(NULL,?,'Supporting Documents',?,?,?,?,0,?,?,?,?,'Pending Verification')""",
                (replenishment_id, original_name, stored_name, mime_type, current_user()["id"],
                 version, now, len(content), storage_path),
            )
            execute(
                """INSERT INTO document_versions(document_id,version,stored_name,original_name,file_size,
                    mime_type,uploaded_by,created_at) VALUES(?,?,?,?,?,?,?,?)""",
                (cur.lastrowid, version, stored_name, original_name, len(content), mime_type,
                 current_user()["id"], now),
            )
            created.append({"id": cur.lastrowid, "original_name": original_name, "version": version})
            audit("upload_replenishment_support", "document", cur.lastrowid,
                  after=f"{replenishment['control_number']}:{original_name}:v{version}")
    return jsonify(documents=created), 201


@app.post("/api/replenishments/<int:replenishment_id>/submit")
@role_required("CASHIER", "ACCOUNTANT")
@permission_required("replenishment.create")
def submit_replenishment(replenishment_id):
    row = query("SELECT * FROM petty_cash_replenishments WHERE id=?", (replenishment_id,), one=True)
    if not row:
        return jsonify(error="Replenishment not found"), 404
    if row["prepared_by"] != current_user()["id"] or row["status"] not in ("Draft", "Returned"):
        return jsonify(error="Only the preparer can submit a draft or returned replenishment"), 403
    if row["management_initiated"]:
        return jsonify(error="Management-initiated slips must be authorized directly by the Operations Manager"), 400
    source_error = replenishment_source_error(row)
    if source_error:
        return jsonify(error=source_error), 400
    if not replenishment_has_supporting_documents(replenishment_id):
        return jsonify(error="Upload at least one supporting document before submitting"), 400
    now = utcnow()
    with atomic():
        execute(
            "UPDATE petty_cash_replenishments SET status='Submitted' WHERE id=? AND status IN ('Draft','Returned')",
            (replenishment_id,),
        )
        execute(
            "INSERT INTO replenishment_approvals(replenishment_id,actor_id,action,remarks,created_at) VALUES(?,?,?,?,?)",
            (replenishment_id, current_user()["id"], "Submitted", row["approval_remarks"] or "", now),
        )
        notify_roles(
            ("OPERATIONS MANAGER",), "request", "Replenishment awaiting approval",
            f"{row['control_number']} was submitted for Operations Manager review.",
            "replenishment", replenishment_id,
            f"replenishment:{replenishment_id}:submitted:{now}",
            exclude=(current_user()["id"],),
        )
    audit("submit", "replenishment", replenishment_id, before=row["status"], after="Submitted")
    return jsonify(ok=True)


@app.post("/api/replenishments/<int:replenishment_id>/approve")
@role_required("OPERATIONS MANAGER")
@permission_required("replenishment.approve")
def approve_replenishment(replenishment_id):
    data = request.get_json(silent=True) or {}
    row = query("SELECT * FROM petty_cash_replenishments WHERE id=?", (replenishment_id,), one=True)
    if not row:
        return jsonify(error="Replenishment not found"), 404
    if row["management_initiated"] or row["status"] != "Submitted":
        return jsonify(error="Only submitted non-management replenishments can be approved here"), 400
    if row["prepared_by"] == current_user()["id"]:
        return jsonify(error="Cannot approve your own replenishment"), 403
    source_error = replenishment_source_error(row)
    if source_error:
        return jsonify(error=source_error), 400
    if not replenishment_has_supporting_documents(replenishment_id):
        return jsonify(error="Supporting documents are required before approval"), 400
    approved = money(data.get("approved_amount", row["requested_amount"]))
    requested = money(row["requested_amount"])
    remarks = (data.get("remarks") or "").strip()
    if approved <= 0 or approved > requested:
        return jsonify(error="Approved amount must be greater than zero and cannot exceed the requested amount"), 400
    if approved < requested and not remarks:
        return jsonify(error="Approval remarks are required when approving a reduced amount"), 400
    now = utcnow()
    with atomic():
        updated = execute(
            """UPDATE petty_cash_replenishments SET status='Approved',approved_amount=?,approved_by=?,
                approval_date=?,approval_remarks=?,remarks=?
            WHERE id=? AND status='Submitted'""",
            (str(approved), current_user()["id"], now, remarks, remarks, replenishment_id),
        )
        if updated.rowcount != 1:
            return jsonify(error="Replenishment has already changed state"), 409
        execute(
            "INSERT INTO replenishment_approvals(replenishment_id,actor_id,action,remarks,created_at) VALUES(?,?,?,?,?)",
            (replenishment_id, current_user()["id"], "Approved", remarks, now),
        )
        notify_user(
            row["prepared_by"], "approval", "Replenishment approved",
            f"{row['control_number']} was approved for {approved:,.2f}."
            + (f" Remarks: {remarks}" if remarks else ""),
            "replenishment", replenishment_id,
            f"replenishment:{replenishment_id}:approved:{now}",
        )
        notify_fund_cashiers(
            row["fund_id"], "request", "Replenishment awaiting receipt",
            f"{row['control_number']} was approved and is awaiting physical receipt.",
            "replenishment", replenishment_id,
            f"replenishment:{replenishment_id}:awaiting-receipt:{now}",
        )
    audit("approve", "replenishment", replenishment_id, before=row["status"], after=f"Approved:{approved}")
    return jsonify(ok=True, approved_amount=str(approved))


@app.post("/api/replenishments/<int:replenishment_id>/authorize")
@role_required("OPERATIONS MANAGER")
@permission_required("replenishment.approve")
def authorize_management_replenishment(replenishment_id):
    data = request.get_json(silent=True) or {}
    row = query("SELECT * FROM petty_cash_replenishments WHERE id=?", (replenishment_id,), one=True)
    if not row:
        return jsonify(error="Replenishment not found"), 404
    if not row["management_initiated"] or row["prepared_by"] != current_user()["id"] or row["status"] not in ("Draft", "Returned"):
        return jsonify(error="Only the Operations Manager who prepared this management-initiated slip can authorize it"), 403
    source_error = replenishment_source_error(row)
    if source_error:
        return jsonify(error=source_error), 400
    if not replenishment_has_supporting_documents(replenishment_id):
        return jsonify(error="Supporting documents are required before authorization"), 400
    approved = money(data.get("approved_amount", row["requested_amount"]))
    requested = money(row["requested_amount"])
    remarks = (data.get("remarks") or "").strip()
    if approved <= 0 or approved > requested:
        return jsonify(error="Authorized amount must be greater than zero and cannot exceed the requested amount"), 400
    if approved < requested and not remarks:
        return jsonify(error="Remarks are required when authorizing a reduced amount"), 400
    now = utcnow()
    with atomic():
        updated = execute(
            """UPDATE petty_cash_replenishments SET status='Approved',approved_amount=?,approved_by=?,
                approval_date=?,approval_remarks=?,remarks=?
            WHERE id=? AND status IN ('Draft','Returned') AND management_initiated=1""",
            (str(approved), current_user()["id"], now, remarks, remarks, replenishment_id),
        )
        if updated.rowcount != 1:
            return jsonify(error="Replenishment has already changed state"), 409
        execute(
            "INSERT INTO replenishment_approvals(replenishment_id,actor_id,action,remarks,created_at) VALUES(?,?,?,?,?)",
            (replenishment_id, current_user()["id"], "Management Authorized", remarks, now),
        )
        notify_fund_cashiers(
            row["fund_id"], "approval", "Management replenishment authorized",
            f"{row['control_number']} was authorized by the Operations Manager and is awaiting physical receipt.",
            "replenishment", replenishment_id,
            f"replenishment:{replenishment_id}:management-authorized:{now}",
        )
    audit("authorize_management_initiated", "replenishment", replenishment_id, after=str(approved))
    return jsonify(ok=True, approved_amount=str(approved))


@app.post("/api/replenishments/<int:replenishment_id>/decline")
@role_required("OPERATIONS MANAGER")
@permission_required("replenishment.approve")
def decline_replenishment(replenishment_id):
    remarks = ((request.get_json(silent=True) or {}).get("remarks") or "").strip()
    if not remarks:
        return jsonify(error="Decline remarks are required"), 400
    row = query("SELECT * FROM petty_cash_replenishments WHERE id=?", (replenishment_id,), one=True)
    if not row:
        return jsonify(error="Replenishment not found"), 404
    if row["management_initiated"] or row["prepared_by"] == current_user()["id"] or row["status"] != "Submitted":
        return jsonify(error="Only a submitted replenishment prepared by someone else can be declined"), 400
    now = utcnow()
    with atomic():
        execute(
            """UPDATE petty_cash_replenishments SET status='Declined',approved_by=?,approval_date=?,
                approval_remarks=?,remarks=? WHERE id=? AND status='Submitted'""",
            (current_user()["id"], now, remarks, remarks, replenishment_id),
        )
        execute(
            "INSERT INTO replenishment_approvals(replenishment_id,actor_id,action,remarks,created_at) VALUES(?,?,?,?,?)",
            (replenishment_id, current_user()["id"], "Declined", remarks, now),
        )
        notify_user(
            row["prepared_by"], "decline", "Replenishment declined",
            f"{row['control_number']} was declined. Reason: {remarks}",
            "replenishment", replenishment_id,
            f"replenishment:{replenishment_id}:declined:{now}",
        )
    audit("decline", "replenishment", replenishment_id, before="Submitted", after="Declined")
    return jsonify(ok=True)


@app.post("/api/replenishments/<int:replenishment_id>/return")
@role_required("OPERATIONS MANAGER")
@permission_required("replenishment.approve")
def return_replenishment(replenishment_id):
    remarks = ((request.get_json(silent=True) or {}).get("remarks") or "").strip()
    if not remarks:
        return jsonify(error="Return remarks are required"), 400
    row = query("SELECT * FROM petty_cash_replenishments WHERE id=?", (replenishment_id,), one=True)
    if not row:
        return jsonify(error="Replenishment not found"), 404
    if row["management_initiated"] or row["prepared_by"] == current_user()["id"] or row["status"] != "Submitted":
        return jsonify(error="Only a submitted replenishment prepared by someone else can be returned"), 400
    now = utcnow()
    with atomic():
        execute(
            """UPDATE petty_cash_replenishments SET status='Returned',approved_by=?,approval_date=?,
                approval_remarks=?,remarks=? WHERE id=? AND status='Submitted'""",
            (current_user()["id"], now, remarks, remarks, replenishment_id),
        )
        execute(
            "INSERT INTO replenishment_approvals(replenishment_id,actor_id,action,remarks,created_at) VALUES(?,?,?,?,?)",
            (replenishment_id, current_user()["id"], "Returned", remarks, now),
        )
        notify_user(
            row["prepared_by"], "request", "Replenishment returned for correction",
            f"{row['control_number']} was returned. Correction required: {remarks}",
            "replenishment", replenishment_id,
            f"replenishment:{replenishment_id}:returned:{now}",
        )
    audit("return", "replenishment", replenishment_id, before="Submitted", after="Returned")
    return jsonify(ok=True)


@app.post("/api/replenishments/<int:replenishment_id>/request-documents")
@role_required("OPERATIONS MANAGER")
@permission_required("replenishment.approve")
def request_replenishment_documents(replenishment_id):
    remarks = ((request.get_json(silent=True) or {}).get("remarks") or "").strip()
    if not remarks:
        return jsonify(error="Describe the additional documents required"), 400
    row = query("SELECT * FROM petty_cash_replenishments WHERE id=?", (replenishment_id,), one=True)
    if not row:
        return jsonify(error="Replenishment not found"), 404
    if row["management_initiated"] or row["prepared_by"] == current_user()["id"] or row["status"] != "Submitted":
        return jsonify(error="Only a submitted replenishment prepared by someone else can request additional documents"), 400
    now = utcnow()
    with atomic():
        execute(
            """UPDATE petty_cash_replenishments SET status='Returned',approved_by=?,approval_date=?,
                approval_remarks=?,remarks=? WHERE id=? AND status='Submitted'""",
            (current_user()["id"], now, remarks, remarks, replenishment_id),
        )
        execute(
            "INSERT INTO replenishment_approvals(replenishment_id,actor_id,action,remarks,created_at) VALUES(?,?,?,?,?)",
            (replenishment_id, current_user()["id"], "Additional Documents Requested", remarks, now),
        )
        notify_user(
            row["prepared_by"], "request", "Additional replenishment documents requested",
            f"{row['control_number']} needs additional documents: {remarks}",
            "replenishment", replenishment_id,
            f"replenishment:{replenishment_id}:documents-requested:{now}",
        )
    audit("request_documents", "replenishment", replenishment_id, before="Submitted", after="Returned")
    return jsonify(ok=True)


@app.post("/api/replenishments/<int:replenishment_id>/review")
@role_required("ACCOUNTANT")
@permission_required("replenishment.review")
def review_replenishment(replenishment_id):
    return jsonify(error="Replenishments are reviewed directly by the Operations Manager"), 410


@app.post("/api/replenishments/<int:replenishment_id>/receive")
@role_required("CASHIER")
@permission_required("replenishment.receive")
def receive_replenishment(replenishment_id):
    data = request.get_json(silent=True) or {}
    row = query(
        "SELECT r.*,f.assigned_cashier_id,f.current_balance FROM petty_cash_replenishments r JOIN petty_cash_funds f ON f.id=r.fund_id WHERE r.id=?",
        (replenishment_id,), one=True,
    )
    if not row:
        return jsonify(error="Replenishment not found"), 404
    if not can_access_fund(current_user(), row["fund_id"]):
        return jsonify(error="Fund is not assigned to this cashier"), 403
    if row["status"] != "Approved":
        return jsonify(error="Replenishment must be approved before receipt"), 400
    amount = money(data.get("received_amount", row["requested_amount"]))
    if amount <= 0:
        return jsonify(error="Received amount must be greater than zero"), 400
    if amount > money(row["approved_amount"] or row["requested_amount"]):
        return jsonify(error="Actual receipt cannot exceed the approved amount"), 400
    now = utcnow()
    with atomic():
        locked = query("SELECT status FROM petty_cash_replenishments WHERE id=?", (replenishment_id,), one=True)
        if not locked or locked["status"] != "Approved":
            return jsonify(error="Replenishment has already changed state"), 409
        execute(
            """UPDATE petty_cash_replenishments SET received_amount=?,received_by=?,receipt_date=?,
                payment_reference=?,received_at=?,status='Pending Validation'
            WHERE id=? AND status='Approved'""",
            (str(amount), current_user()["id"], now, data.get("payment_reference"), now, replenishment_id),
        )
        execute(
            "INSERT INTO replenishment_receipts(replenishment_id,received_amount,received_by,payment_reference,received_at) VALUES(?,?,?,?,?)",
            (replenishment_id, str(amount), current_user()["id"], data.get("payment_reference"), now),
        )
        notify_roles(
            ("ACCOUNTANT",), "request", "Replenishment awaiting validation",
            f"{row['control_number']} receipt was recorded for {amount:,.2f}; independent validation is required.",
            "replenishment", replenishment_id,
            f"replenishment:{replenishment_id}:received:{now}",
            exclude=(current_user()["id"],),
        )
    audit("receive", "replenishment", replenishment_id, after=str(amount))
    return jsonify(ok=True, received=str(amount), status="Pending Validation")


@app.post("/api/replenishments/<int:replenishment_id>/validate")
@role_required("ACCOUNTANT")
@permission_required("replenishment.validate")
def validate_replenishment(replenishment_id):
    row = query(
        """SELECT r.*,f.current_balance FROM petty_cash_replenishments r
        JOIN petty_cash_funds f ON f.id=r.fund_id WHERE r.id=?""",
        (replenishment_id,), one=True,
    )
    if not row:
        return jsonify(error="Replenishment not found"), 404
    if row["status"] != "Pending Validation":
        return jsonify(error="Only received replenishments can be validated"), 400
    if row["initiated_by"] == current_user()["id"]:
        return jsonify(error="The initiating accountant cannot independently validate their own replenishment"), 403
    source_error = replenishment_source_error(row)
    if source_error:
        return jsonify(error=source_error), 400
    if not replenishment_has_supporting_documents(replenishment_id):
        return jsonify(error="Supporting documents are required before validation"), 400
    data = request.get_json(silent=True) or {}
    checks = data.get("checks") or {}
    required_checks = ("source_verified", "receipt_verified", "documents_verified")
    if not all(checks.get(name) is True for name in required_checks):
        return jsonify(error="Confirm the source, actual receipt, and supporting documents before validation"), 400
    amount = money(row["received_amount"])
    if amount <= 0 or amount > money(row["approved_amount"]):
        return jsonify(error="Received amount is invalid against the approved amount"), 400
    now = utcnow()
    with atomic():
        locked = query("SELECT status FROM petty_cash_replenishments WHERE id=?", (replenishment_id,), one=True)
        if not locked or locked["status"] != "Pending Validation":
            return jsonify(error="Replenishment has already changed state"), 409
        updated = execute(
            """UPDATE petty_cash_replenishments SET status='Posted',validated_by=?,validation_date=?
            WHERE id=? AND status='Pending Validation'""",
            (current_user()["id"], now, replenishment_id),
        )
        if updated.rowcount != 1:
            return jsonify(error="Replenishment has already changed state"), 409
        _, after = post_ledger(
            row["fund_id"], "Replenishment Received", "replenishment", replenishment_id,
            row["control_number"], cash_in=amount, actor_id=current_user()["id"],
            remarks="Received and independently validated",
        )
        execute(
            "INSERT INTO replenishment_approvals(replenishment_id,actor_id,action,remarks,created_at) VALUES(?,?,?,?,?)",
            (replenishment_id, current_user()["id"], "Validated and Posted",
             (data.get("remarks") or "").strip(), now),
        )
        notify_users(
            (row["prepared_by"], row["received_by"], row["approved_by"]),
            "approval", "Replenishment validated and posted",
            f"{row['control_number']} was independently validated and posted to the petty cash ledger for {amount:,.2f}.",
            "replenishment", replenishment_id,
            f"replenishment:{replenishment_id}:posted:{now}",
        )
    audit("validate_and_post", "replenishment", replenishment_id,
          before=str(row["current_balance"]), after=str(after))
    return jsonify(ok=True, received=str(amount), current_balance=str(after), status="Posted")


@app.get("/api/liquidations")
def list_liquidations():
    user = current_user()
    if not user:
        return jsonify(error="Authentication required"), 401
    if user["role"] == "CASHIER":
        rows = query(
            """SELECT l.* FROM petty_cash_liquidations l JOIN petty_cash_funds f ON f.id=l.fund_id
            LEFT JOIN user_fund_assignments ufa ON ufa.fund_id=f.id AND ufa.user_id=?
            LEFT JOIN petty_cash_fund_assignments pfa ON pfa.fund_id=f.id AND pfa.user_id=? AND pfa.active=1
            WHERE f.assigned_cashier_id=? OR ufa.user_id IS NOT NULL OR pfa.user_id IS NOT NULL ORDER BY l.id DESC""",
            (user["id"], user["id"], user["id"]),
        )
    else:
        rows = query("SELECT * FROM petty_cash_liquidations ORDER BY id DESC")
    return jsonify(liquidations=[dict(r) for r in rows])


@app.post("/api/liquidations")
@role_required("CASHIER")
@permission_required("liquidation.prepare")
def create_liquidation():
    data = request.get_json(silent=True) or {}
    user = current_user()
    fund = query("SELECT * FROM petty_cash_funds WHERE id=?", (data.get("fund_id"),), one=True)
    if not fund or not can_access_fund(user, fund["id"]):
        return jsonify(error="Authorized fund not found"), 403
    period_start = data.get("period_start", date.today().isoformat())
    period_end = data.get("period_end", date.today().isoformat())
    if not valid_date(period_start) or not valid_date(period_end) or period_start > period_end:
        return jsonify(error="A valid liquidation date range is required"), 400
    previous = query(
        "SELECT ending_balance FROM petty_cash_liquidations WHERE fund_id=? AND liquidation_date<? AND status='Validated' ORDER BY liquidation_date DESC,id DESC LIMIT 1",
        (fund["id"], period_start), one=True,
    )
    beginning = money(previous["ending_balance"]) if previous else money(fund["beginning_balance"])
    replenishment_rows = query(
        "SELECT * FROM petty_cash_replenishments WHERE fund_id=? AND status='Posted' AND substr(received_at,1,10)>=? AND substr(received_at,1,10)<=?",
        (fund["id"], period_start, period_end),
    )
    total_replenishments = sum((money(r["received_amount"]) for r in replenishment_rows), Decimal("0.00"))
    vouchers = query(
        """SELECT v.*,c.name category_name FROM cash_vouchers v
        JOIN cash_ledger l ON l.reference_type='cash_voucher' AND l.reference_id=v.id
        JOIN expense_categories c ON c.id=v.category_id
        WHERE v.fund_id=? AND l.transaction_date>=? AND l.transaction_date<=?
          AND v.status IN ('Pending Liquidation','Partially Liquidated')
          AND NOT EXISTS (SELECT 1 FROM liquidation_items li WHERE li.voucher_id=v.id)
          AND NOT EXISTS (
            SELECT 1 FROM replenishment_items ri JOIN petty_cash_replenishments r
              ON r.id=ri.replenishment_id
            WHERE ri.voucher_id=v.id
              AND r.status IN ('Draft','Submitted','Pending Approval','Approved','Pending Validation','Posted')
          )
        ORDER BY v.id""",
        (fund["id"], period_start, period_end),
    )
    mandatory_missing = []
    for voucher in vouchers:
        mandatory = mandatory_document_requirements(
            voucher["category_id"], fund["business_center_id"], voucher["amount_requested"]
        )
        for document_category in mandatory:
            verified = query(
                """SELECT 1 FROM documents WHERE voucher_id=? AND category=?
                AND verification_status='Verified' LIMIT 1""",
                (voucher["id"], document_category), one=True,
            )
            if not verified:
                mandatory_missing.append(f"{voucher['control_number']}: {document_category}")
    if mandatory_missing:
        return jsonify(error="Mandatory voucher documents are not verified", missing=mandatory_missing), 400
    total_disbursements = sum((money(r["amount_released"]) for r in vouchers), Decimal("0.00"))
    available = beginning + total_replenishments
    ending = available - total_disbursements
    denominations = data.get("denominations") or {}
    allowed_denominations = ("1000", "500", "200", "100", "50", "20", "10", "5", "1")
    if denominations and any(key not in allowed_denominations for key in denominations):
        return jsonify(error="Unsupported cash denomination"), 400
    count_total = Decimal("0.00")
    for denomination, quantity in denominations.items():
        try:
            quantity = int(quantity)
        except (ValueError, TypeError):
            return jsonify(error="Denomination quantities must be whole non-negative numbers"), 400
        if quantity < 0:
            return jsonify(error="Denomination quantities cannot be negative"), 400
        count_total += Decimal(denomination) * quantity
    actual = money(count_total if denominations else data.get("actual_cash_count", ending))
    if actual < 0:
        return jsonify(error="Actual cash count cannot be negative"), 400
    variance = actual - ending
    if variance != 0 and not data.get("variance_explanation"):
        return jsonify(error="Variance explanation is required"), 400
    control = next_control("PCLS", "petty_cash_liquidations", "control_number")
    now = utcnow()
    with atomic():
        if vouchers:
            ids = [voucher["id"] for voucher in vouchers]
            placeholders = ",".join("?" for _ in ids)
            reserved = query(
                f"SELECT voucher_id FROM liquidation_items WHERE voucher_id IN ({placeholders})",
                tuple(ids),
            )
            if reserved:
                return jsonify(error="At least one voucher was added to another liquidation"), 409
            replenishment_reserved = query(
                f"""SELECT ri.voucher_id FROM replenishment_items ri
                JOIN petty_cash_replenishments r ON r.id=ri.replenishment_id
                WHERE ri.voucher_id IN ({placeholders})
                  AND r.status IN ('Draft','Submitted','Pending Approval','Approved','Pending Validation','Posted')""",
                tuple(ids),
            )
            if replenishment_reserved:
                return jsonify(error="At least one voucher is reserved for replenishment"), 409
        cur = execute(
            """INSERT INTO petty_cash_liquidations(control_number,fund_id,period_start,period_end,liquidation_date,beginning_balance,total_replenishments,
            total_disbursements,ending_balance,actual_cash_count,cash_variance,variance_explanation,prepared_by,status,created_at)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (control, fund["id"], period_start, period_end, period_end, str(beginning), str(total_replenishments), str(total_disbursements),
             str(ending), str(actual), str(variance), data.get("variance_explanation"), user["id"], "Draft", now),
        )
        for voucher in vouchers:
            execute(
                "INSERT INTO liquidation_items(liquidation_id,voucher_id,amount) VALUES(?,?,?)",
                (cur.lastrowid, voucher["id"], str(money(voucher["amount_released"]))),
            )
        cash_count = execute(
            "INSERT INTO cash_counts(fund_id,liquidation_id,count_total,performed_by,remarks,created_at) VALUES(?,?,?,?,?,?)",
            (fund["id"], cur.lastrowid, str(actual), user["id"], data.get("variance_explanation"), now),
        )
        for denomination, quantity in denominations.items():
            execute(
                "INSERT INTO cash_count_denominations(cash_count_id,denomination,quantity,line_total) VALUES(?,?,?,?)",
                (cash_count.lastrowid, denomination, int(quantity), str(Decimal(denomination) * int(quantity))),
            )
    audit("create", "liquidation", cur.lastrowid, after=control)
    return jsonify(liquidation={
        "id": cur.lastrowid, "control_number": control, "beginning_balance": str(beginning),
        "total_replenishments": str(total_replenishments), "total_disbursements": str(total_disbursements),
        "ending_balance": str(ending), "actual_cash_count": str(actual), "cash_variance": str(variance),
    }), 201


@app.post("/api/liquidations/<int:liquidation_id>/validate")
@role_required("OPERATIONS MANAGER")
@permission_required("liquidation.validate")
def validate_liquidation(liquidation_id):
    row = query("SELECT * FROM petty_cash_liquidations WHERE id=?", (liquidation_id,), one=True)
    if not row:
        return jsonify(error="Liquidation not found"), 404
    if row["prepared_by"] == current_user()["id"]:
        return jsonify(error="You cannot validate a liquidation you prepared"), 403
    if row["status"] != "Draft":
        return jsonify(error="Only draft liquidations can be validated"), 400
    if money(row["cash_variance"]) and not row["variance_explanation"]:
        return jsonify(error="Variance explanation is required"), 400
    now = utcnow()
    with atomic():
        execute("UPDATE petty_cash_liquidations SET status='Validated',validated_by=? WHERE id=? AND status='Draft'",
                (current_user()["id"], liquidation_id))
        execute(
            "INSERT INTO liquidation_approvals(liquidation_id,actor_id,action,remarks,created_at) VALUES(?,?,?,?,?)",
            (liquidation_id, current_user()["id"], "Validated", row["variance_explanation"] or "", now),
        )
        for item in query("SELECT voucher_id FROM liquidation_items WHERE liquidation_id=?", (liquidation_id,)):
            execute("UPDATE cash_vouchers SET status='Liquidated',updated_at=? WHERE id=? AND status='Pending Liquidation'",
                    (now, item["voucher_id"]))
    audit("validate", "liquidation", liquidation_id, before=row["status"], after="Validated")
    return jsonify(ok=True)


@app.get("/api/ledger")
def ledger():
    user = current_user()
    if not user:
        return jsonify(error="Authentication required"), 401
    if user["role"] == "CASHIER":
        rows = query(
            """SELECT l.* FROM cash_ledger l JOIN petty_cash_funds f ON f.id=l.fund_id
            LEFT JOIN user_fund_assignments ufa ON ufa.fund_id=f.id AND ufa.user_id=?
            LEFT JOIN petty_cash_fund_assignments pfa ON pfa.fund_id=f.id AND pfa.user_id=? AND pfa.active=1
            WHERE f.assigned_cashier_id=? OR ufa.user_id IS NOT NULL OR pfa.user_id IS NOT NULL ORDER BY l.id DESC""",
            (user["id"], user["id"], user["id"]),
        )
    else:
        rows = query("SELECT * FROM cash_ledger ORDER BY id DESC")
    return jsonify(entries=[dict(r) for r in rows])


@app.post("/api/ledger/<int:ledger_id>/reverse")
@role_required("OPERATIONS MANAGER")
@permission_required("ledger.reverse")
def reverse_ledger_entry(ledger_id):
    reason = ((request.get_json(silent=True) or {}).get("reason") or "").strip()
    if not reason:
        return jsonify(error="A reversal reason is required"), 400
    with atomic():
        original = query("SELECT * FROM cash_ledger WHERE id=?", (ledger_id,), one=True)
        if not original:
            return jsonify(error="Ledger entry not found"), 404
        if original["reference_type"] in ("fund_opening", "ledger_reversal"):
            return jsonify(error="Opening balances and reversals cannot be reversed"), 400
        if query("SELECT 1 FROM ledger_reversals WHERE original_ledger_id=?", (ledger_id,), one=True):
            return jsonify(error="Ledger entry has already been reversed"), 409
        latest = query(
            "SELECT id FROM cash_ledger WHERE fund_id=? ORDER BY id DESC LIMIT 1",
            (original["fund_id"],), one=True,
        )
        if not latest or latest["id"] != ledger_id:
            return jsonify(error="Only the latest ledger entry for a fund can be reversed"), 409

        source = None
        if original["reference_type"] == "cash_voucher":
            source = query("SELECT * FROM cash_vouchers WHERE id=?", (original["reference_id"],), one=True)
            if not source or source["status"] not in ("Released", "Pending Liquidation"):
                return jsonify(error="Voucher is not eligible for reversal"), 409
            linked_liquidation = query(
                "SELECT 1 FROM liquidation_items WHERE voucher_id=? LIMIT 1",
                (source["id"],), one=True,
            )
            linked_replenishment = query(
                """SELECT 1 FROM replenishment_items WHERE voucher_id=? LIMIT 1""",
                (source["id"],), one=True,
            )
            if linked_liquidation or linked_replenishment:
                return jsonify(error="Voucher already belongs to a liquidation or replenishment"), 409
        elif original["reference_type"] == "replenishment":
            source = query(
                "SELECT * FROM petty_cash_replenishments WHERE id=?",
                (original["reference_id"],), one=True,
            )
            if not source or source["status"] != "Posted":
                return jsonify(error="Replenishment is not eligible for reversal"), 409
        elif original["reference_type"] == "cash_advance":
            source = query("SELECT * FROM cash_advances WHERE id=?", (original["reference_id"],), one=True)
            if not source or source["status"] != "Released":
                return jsonify(error="Cash advance is not eligible for reversal"), 409
            has_liquidations = query(
                "SELECT 1 FROM cash_advance_liquidations WHERE advance_id=? LIMIT 1",
                (source["id"],), one=True,
            )
            has_returns = query(
                "SELECT 1 FROM cash_advance_returns WHERE advance_id=? LIMIT 1",
                (source["id"],), one=True,
            )
            if has_liquidations or has_returns:
                return jsonify(error="Cash advance already has liquidation activity"), 409
        elif original["reference_type"] == "financial_adjustment":
            source = query(
                "SELECT * FROM financial_adjustments WHERE id=?",
                (original["reference_id"],), one=True,
            )
            if not source or source["status"] != "Posted":
                return jsonify(error="Financial adjustment is not eligible for reversal"), 409
        else:
            return jsonify(error="This ledger entry type cannot be reversed"), 400

        cash_in = money(original["credit"])
        cash_out = money(original["debit"])
        if cash_out > ledger_balance(original["fund_id"]):
            return jsonify(error="Reversal would make the fund balance negative"), 409
        now = utcnow()
        reversal_ledger_id, balance = post_ledger(
            original["fund_id"], "Ledger Reversal", "ledger_reversal", ledger_id,
            original["reference_number"], cash_in=cash_in, cash_out=cash_out,
            actor_id=current_user()["id"], remarks=reason,
        )
        execute(
            """INSERT INTO ledger_reversals
            (original_ledger_id,reversal_ledger_id,reason,authorized_by,created_at)
            VALUES(?,?,?,?,?)""",
            (ledger_id, reversal_ledger_id, reason, current_user()["id"], now),
        )
        if original["reference_type"] == "cash_voucher":
            execute(
                "UPDATE cash_vouchers SET status='Voided',remarks=?,updated_at=? WHERE id=?",
                (reason, now, source["id"]),
            )
            execute(
                """INSERT INTO voucher_status_history(voucher_id,status,remarks,actor_id,created_at)
                VALUES(?,?,?,?,?)""",
                (source["id"], "Voided", reason, current_user()["id"], now),
            )
        elif original["reference_type"] == "replenishment":
            execute(
                "UPDATE petty_cash_replenishments SET status='Reversed',remarks=? WHERE id=?",
                (reason, source["id"]),
            )
        elif original["reference_type"] == "cash_advance":
            execute("UPDATE cash_advances SET status='Cancelled' WHERE id=?", (source["id"],))
        else:
            execute(
                "UPDATE financial_adjustments SET status='Reversed' WHERE id=?",
                (source["id"],),
            )
        audit("reverse", "cash_ledger", ledger_id, before=str(ledger_id), after=str(reversal_ledger_id))
    return jsonify(ok=True, reversal_ledger_id=reversal_ledger_id, current_balance=str(balance))


@app.post("/api/vouchers/<int:voucher_id>/documents")
@role_required("OPERATIONS MANAGER", "ACCOUNTANT", "CASHIER")
@permission_required("document.upload")
def upload_document(voucher_id):
    voucher = query("SELECT * FROM cash_vouchers WHERE id=?", (voucher_id,), one=True)
    if not voucher:
        return jsonify(error="Voucher not found"), 404
    if not can_access_fund(current_user(), voucher["fund_id"]):
        return jsonify(error="Fund is not assigned to this user"), 403
    category = request.form.get("category", "Supporting Documents")
    if category not in DOCUMENT_CATEGORIES:
        return jsonify(error="Unsupported document category"), 400
    if category == "Signed Voucher":
        if current_user()["role"] not in ("CASHIER", "ACCOUNTANT"):
            return jsonify(error="Only a Cashier or Accountant may upload the signed voucher"), 403
        if voucher["status"] not in ("Released", "Pending Liquidation"):
            return jsonify(error="The signed voucher can only be uploaded after cash is released"), 400
    files = request.files.getlist("files") or ([request.files["file"]] if "file" in request.files else [])
    if not files or any(not item.filename for item in files):
        return jsonify(error="At least one named file is required"), 400
    uploads = []
    for uploaded in files:
        original_name = secure_filename(uploaded.filename)
        extension = os.path.splitext(original_name)[1].lower()
        if extension not in {".pdf", ".jpg", ".jpeg", ".png"}:
            return jsonify(error="Only PDF, JPG, JPEG, and PNG documents are allowed"), 400
        content = uploaded.read()
        if not content or len(content) > app.config["MAX_CONTENT_LENGTH"]:
            return jsonify(error="Document is empty or exceeds the 15 MB limit"), 413
        valid_signature = (
            (extension == ".pdf" and content.startswith(b"%PDF-"))
            or (extension in (".jpg", ".jpeg") and content.startswith(b"\xff\xd8\xff"))
            or (extension == ".png" and content.startswith(b"\x89PNG\r\n\x1a\n"))
        )
        if not valid_signature:
            return jsonify(error=f"File content does not match {extension} format"), 400
        mime_type = {".pdf": "application/pdf", ".jpg": "image/jpeg",
                     ".jpeg": "image/jpeg", ".png": "image/png"}[extension]
        current_version = query(
            "SELECT COALESCE(MAX(version),0) version FROM documents WHERE voucher_id=? AND category=? AND original_name=?",
            (voucher_id, category, original_name), one=True,
        )["version"]
        version = current_version + 1
        stored_name = secrets.token_hex(16)
        folder_path = document_path_for_voucher(voucher, category, version, extension, stored_name)
        save_private_document(folder_path, content, mime_type)
        uploads.append((original_name, content, mime_type, folder_path, stored_name, version))
    now = utcnow()
    created = []
    with atomic():
        for original_name, content, mime_type, storage_path, stored_name, version in uploads:
            cur = execute(
                """INSERT INTO documents(voucher_id,category,original_name,stored_name,mime_type,uploaded_by,
                verified,version,created_at,file_size,storage_path,verification_status)
                VALUES(?,?,?,?,?,?,0,?,?,?,?,'Pending Verification')""",
                (voucher_id, category, original_name, stored_name, mime_type, current_user()["id"],
                 version, now, len(content), storage_path),
            )
            execute(
                """INSERT INTO document_versions(document_id,version,stored_name,original_name,file_size,
                mime_type,uploaded_by,created_at) VALUES(?,?,?,?,?,?,?,?)""",
                (cur.lastrowid, version, stored_name, original_name, len(content), mime_type,
                 current_user()["id"], now),
            )
            created.append({"id": cur.lastrowid, "original_name": original_name, "version": version})
            audit("upload", "document", cur.lastrowid, after=f"{voucher['control_number']}:{category}:v{version}")
    return jsonify(documents=created), 201


@app.get("/api/audit")
@role_required("OPERATIONS MANAGER", "ACCOUNTANT")
def audit_list():
    rows = query("SELECT a.*,u.full_name actor_name,u.role actor_role FROM audit_logs a LEFT JOIN users u ON u.id=a.actor_id ORDER BY a.id DESC LIMIT 500")
    entries = []
    for row in rows:
        entry = dict(row)
        entry["activity"], entry["details"] = describe_audit_entry(entry)
        entry["activity_group"] = (
            "authentication" if entry["action"] in {"login", "login_failed", "logout"} else "transaction"
        )
        entries.append(entry)
    return jsonify(entries=entries)


@app.get("/api/users")
@role_required("OPERATIONS MANAGER")
def users_list():
    rows = query("SELECT id,email,full_name,role,active,created_at FROM users ORDER BY id")
    return jsonify(users=[dict(r) for r in rows])


@app.post("/api/users")
@role_required("OPERATIONS MANAGER")
def create_user():
    data = request.get_json(silent=True) or {}
    role = data.get("role")
    if role not in ROLES:
        return jsonify(error="Invalid role"), 400
    email = (data.get("email") or "").strip().lower()
    password = data.get("password") or ""
    full_name = (data.get("full_name") or "").strip()
    if not email or len(password) < 12 or not full_name:
        return jsonify(error="Full name, email, and a password of at least 12 characters are required"), 400
    if query("SELECT id FROM users WHERE email=?", (email,), one=True):
        return jsonify(error="Email already exists"), 409
    auth_user_id = None
    if os.getenv("SUPABASE_URL") and os.getenv("SUPABASE_SERVICE_ROLE_KEY"):
        try:
            auth_user_id = supabase_create_user(email, password, full_name, role)
        except (ValueError, RuntimeError) as exc:
            return jsonify(error=str(exc)), 502
    now = utcnow()
    with atomic():
        cur = execute(
            "INSERT INTO users(email,password_hash,full_name,role,active,created_at,auth_user_id) VALUES(?,?,?,?,?,?,?)",
            (email, generate_password_hash(password), full_name, role, 1, now, auth_user_id),
        )
        execute("INSERT INTO user_profiles(user_id,created_at) VALUES(?,?)", (cur.lastrowid, now))
    audit("create", "user", cur.lastrowid, after=email)
    return jsonify(user={"id": cur.lastrowid, "email": email, "role": role}), 201


@app.patch("/api/users/<int:user_id>/active")
@role_required("OPERATIONS MANAGER")
def set_user_active(user_id):
    data = request.get_json(silent=True) or {}
    if "active" not in data or not isinstance(data["active"], bool):
        return jsonify(error="active must be true or false"), 400
    if user_id == current_user()["id"] and not data["active"]:
        return jsonify(error="You cannot deactivate your own account"), 400
    row = query("SELECT id,active FROM users WHERE id=?", (user_id,), one=True)
    if not row:
        return jsonify(error="User not found"), 404
    execute("UPDATE users SET active=? WHERE id=?", (int(data["active"]), user_id))
    audit("activate" if data["active"] else "deactivate", "user", user_id, before=str(row["active"]), after=str(int(data["active"])))
    return jsonify(ok=True)


@app.patch("/api/users/<int:user_id>/role")
@role_required("OPERATIONS MANAGER")
def change_user_role(user_id):
    role = (request.get_json(silent=True) or {}).get("role")
    if role not in ROLES:
        return jsonify(error="Role must be one of the three predefined roles"), 400
    row = query("SELECT id,role FROM users WHERE id=?", (user_id,), one=True)
    if not row:
        return jsonify(error="User not found"), 404
    if user_id == current_user()["id"] and role != "OPERATIONS MANAGER":
        return jsonify(error="You cannot remove your own manager role"), 400
    execute("UPDATE users SET role=? WHERE id=?", (role, user_id))
    audit("change_role", "user", user_id, before=row["role"], after=role)
    return jsonify(ok=True)


@app.post("/api/users/<int:user_id>/funds")
@role_required("OPERATIONS MANAGER")
def assign_user_fund(user_id):
    data = request.get_json(silent=True) or {}
    user = query("SELECT id,role FROM users WHERE id=? AND active=1", (user_id,), one=True)
    fund = query("SELECT id FROM petty_cash_funds WHERE id=?", (data.get("fund_id"),), one=True)
    if not user or user["role"] != "CASHIER" or not fund:
        return jsonify(error="An active cashier and valid fund are required"), 400
    now = utcnow()
    with atomic():
        execute(
            "INSERT OR REPLACE INTO user_fund_assignments(user_id,fund_id,assigned_by,created_at) VALUES(?,?,?,?)",
            (user_id, fund["id"], current_user()["id"], now),
        )
        execute(
            "INSERT OR REPLACE INTO petty_cash_fund_assignments(fund_id,user_id,assigned_by,active,created_at) VALUES(?,?,?,?,?)",
            (fund["id"], user_id, current_user()["id"], 1, now),
        )
    audit("assign_fund", "user", user_id, after=str(fund["id"]))
    return jsonify(ok=True)


@app.get("/api/roles/permissions")
@role_required("OPERATIONS MANAGER")
def role_permissions_list():
    rows = query("SELECT role_name,permission_name FROM role_permissions ORDER BY role_name,permission_name")
    mapping = {role: [] for role in ROLES}
    for row in rows:
        mapping[row["role_name"]].append(row["permission_name"])
    return jsonify(roles=ROLES, available_permissions=PERMISSIONS, assignments=mapping)


@app.put("/api/roles/<role_name>/permissions")
@role_required("OPERATIONS MANAGER")
def update_role_permissions(role_name):
    if role_name not in ROLES:
        return jsonify(error="Only the three predefined roles can be configured"), 400
    requested = (request.get_json(silent=True) or {}).get("permissions")
    if not isinstance(requested, list) or not all(p in PERMISSIONS for p in requested):
        return jsonify(error="permissions must be a list of supported permission names"), 400
    if role_name == "OPERATIONS MANAGER" and set(requested) != set(PERMISSIONS):
        return jsonify(error="Operations Manager must retain all system permissions"), 400
    with atomic():
        execute("DELETE FROM role_permissions WHERE role_name=?", (role_name,))
        for permission in set(requested):
            execute("INSERT INTO role_permissions(role_name,permission_name) VALUES(?,?)", (role_name, permission))
    audit("update_permissions", "role", role_name, after=json.dumps(sorted(set(requested))))
    return jsonify(ok=True)


@app.get("/api/categories")
@permission_required("voucher.view")
def categories():
    return jsonify(categories=[dict(r) for r in query("SELECT * FROM expense_categories WHERE active=1 ORDER BY name")])


@app.post("/api/categories")
@role_required("OPERATIONS MANAGER")
def create_category():
    name = ((request.get_json(silent=True) or {}).get("name") or "").strip()
    if not name:
        return jsonify(error="Category name is required"), 400
    try:
        cur = execute("INSERT INTO expense_categories(name) VALUES(?)", (name,))
    except sqlite3.IntegrityError:
        return jsonify(error="Expense category already exists"), 409
    audit("create", "expense_category", cur.lastrowid, after=name)
    return jsonify(category={"id": cur.lastrowid, "name": name}), 201


@app.post("/api/business-centers")
@role_required("OPERATIONS MANAGER")
def create_business_center():
    data = request.get_json(silent=True) or {}
    code = (data.get("code") or "").strip().upper()
    name = (data.get("name") or "").strip()
    if not code or not name:
        return jsonify(error="Center code and name are required"), 400
    try:
        cur = execute("INSERT INTO business_centers(code,name) VALUES(?,?)", (code, name))
    except sqlite3.IntegrityError:
        return jsonify(error="Business center code already exists"), 409
    audit("create", "business_center", cur.lastrowid, after=name)
    return jsonify(business_center={"id": cur.lastrowid, "code": code, "name": name}), 201


@app.get("/api/approval-limits")
@role_required("OPERATIONS MANAGER", "ACCOUNTANT")
def approval_limits_list():
    return jsonify(limits=[dict(row) for row in query(
        """SELECT a.*,b.name business_center,c.name expense_category
        FROM approval_limits a
        LEFT JOIN business_centers b ON b.id=a.business_center_id
        LEFT JOIN expense_categories c ON c.id=a.expense_category_id
        ORDER BY a.id"""
    )])


@app.post("/api/approval-limits")
@role_required("OPERATIONS MANAGER")
def create_approval_limit():
    data = request.get_json(silent=True) or {}
    minimum = money(data.get("minimum_amount", "0"))
    maximum = money(data["maximum_amount"]) if data.get("maximum_amount") else None
    if minimum < 0 or (maximum is not None and maximum < minimum):
        return jsonify(error="Approval limit range is invalid"), 400
    cur = execute(
        """INSERT INTO approval_limits(business_center_id,expense_category_id,minimum_amount,maximum_amount,
        requires_override,created_by,updated_at) VALUES(?,?,?,?,?,?,?)""",
        (data.get("business_center_id"), data.get("expense_category_id"), str(minimum),
         str(maximum) if maximum is not None else None, int(bool(data.get("requires_override"))),
         current_user()["id"], utcnow()),
    )
    audit("create", "approval_limit", cur.lastrowid)
    return jsonify(id=cur.lastrowid), 201


@app.post("/api/funds/<int:fund_id>/adjustments")
@role_required("ACCOUNTANT", "CASHIER", "OPERATIONS MANAGER")
def request_fund_adjustment(fund_id):
    data = request.get_json(silent=True) or {}
    reason = (data.get("reason") or "").strip()
    new_amount = money(data.get("new_authorized_amount", "0"))
    fund = query("SELECT * FROM petty_cash_funds WHERE id=?", (fund_id,), one=True)
    if not fund or new_amount <= 0 or not reason:
        return jsonify(error="Fund, positive amount, and adjustment reason are required"), 400
    if not can_access_fund(current_user(), fund_id):
        return jsonify(error="Fund is not assigned to this user"), 403
    control = next_control("FAD", "fund_adjustments", "control_number")
    now = utcnow()
    with atomic():
        cur = execute(
            "INSERT INTO fund_adjustments(control_number,fund_id,old_authorized_amount,new_authorized_amount,reason,requested_by,status,created_at) VALUES(?,?,?,?,?,?,?,?)",
            (control, fund_id, str(money(fund["authorized_amount"])), str(new_amount), reason, current_user()["id"], "Pending Authorization", now),
        )
        notify_roles(
            ("OPERATIONS MANAGER",), "adjustment", "Fund adjustment requested",
            f"Fund adjustment {control} was requested for {fund['fund_name']}: {reason}",
            "fund_adjustment", cur.lastrowid,
            f"fund-adjustment:{cur.lastrowid}:requested:{now}",
            exclude=(current_user()["id"],),
        )
    audit("request_fund_adjustment", "fund_adjustment", cur.lastrowid, before=fund["authorized_amount"], after=str(new_amount))
    return jsonify(adjustment={"id": cur.lastrowid, "control_number": control}), 201


@app.post("/api/fund-adjustments/<int:adjustment_id>/authorize")
@role_required("OPERATIONS MANAGER")
def authorize_fund_adjustment(adjustment_id):
    data = request.get_json(silent=True) or {}
    row = query("SELECT * FROM fund_adjustments WHERE id=?", (adjustment_id,), one=True)
    reason = (data.get("remarks") or "").strip()
    if not row or row["status"] != "Pending Authorization":
        return jsonify(error="Pending fund adjustment not found"), 404
    if row["requested_by"] == current_user()["id"]:
        return jsonify(error="A manager cannot authorize their own fund adjustment"), 403
    if not reason:
        return jsonify(error="Authorization remarks are required"), 400
    with atomic():
        execute("UPDATE fund_adjustments SET authorized_by=?,status='Authorized',reason=reason||char(10)||? WHERE id=?", (current_user()["id"], reason, adjustment_id))
        execute("UPDATE petty_cash_funds SET authorized_amount=? WHERE id=?", (row["new_authorized_amount"], row["fund_id"]))
        notify_user(
            row["requested_by"], "approval", "Fund adjustment authorized",
            f"Fund adjustment {row['control_number']} was authorized. Remarks: {reason}",
            "fund_adjustment", adjustment_id,
            f"fund-adjustment:{adjustment_id}:authorized:{utcnow()}",
        )
    audit("authorize_fund_adjustment", "fund_adjustment", adjustment_id, before=row["old_authorized_amount"], after=row["new_authorized_amount"])
    return jsonify(ok=True)


@app.patch("/api/funds/<int:fund_id>/status")
@role_required("OPERATIONS MANAGER")
def update_fund_status(fund_id):
    data = request.get_json(silent=True) or {}
    status = data.get("status")
    if status not in {"Active", "Suspended", "Closed", "Pending Approval"}:
        return jsonify(error="Invalid fund status"), 400
    remarks = (data.get("remarks") or "").strip()
    if status in {"Suspended", "Closed"} and not remarks:
        return jsonify(error="Remarks are required to suspend or close a fund"), 400
    fund = query("SELECT status FROM petty_cash_funds WHERE id=?", (fund_id,), one=True)
    if not fund:
        return jsonify(error="Fund not found"), 404
    execute("UPDATE petty_cash_funds SET status=? WHERE id=?", (status, fund_id))
    audit("update_status", "petty_cash_fund", fund_id, before=fund["status"], after=f"{status}: {remarks}")
    return jsonify(ok=True)


@app.get("/api/fund-adjustments")
@role_required("OPERATIONS MANAGER", "ACCOUNTANT")
def list_fund_adjustments():
    return jsonify(adjustments=[dict(row) for row in query(
        "SELECT * FROM fund_adjustments ORDER BY id DESC"
    )])


@app.post("/api/vouchers/<int:voucher_id>/adjustments")
@role_required("ACCOUNTANT", "CASHIER")
def request_voucher_adjustment(voucher_id):
    data = request.get_json(silent=True) or {}
    reason = (data.get("reason") or "").strip()
    proposed = money(data.get("proposed_amount", "0"))
    voucher = query(
        "SELECT v.*,f.assigned_cashier_id FROM cash_vouchers v JOIN petty_cash_funds f ON f.id=v.fund_id WHERE v.id=?",
        (voucher_id,), one=True,
    )
    if not voucher:
        return jsonify(error="Voucher not found"), 404
    if not can_access_fund(current_user(), voucher["fund_id"]):
        return jsonify(error="Fund is not assigned to this user"), 403
    if voucher["status"] not in ("Approved", "Released", "For Adjustment", "Adjusted"):
        return jsonify(error="Only approved or posted vouchers can be adjusted"), 400
    if proposed <= 0 or not reason:
        return jsonify(error="A positive proposed amount and reason are required"), 400
    pending = query("SELECT 1 FROM adjustments WHERE voucher_id=? AND status='Pending Approval'", (voucher_id,), one=True)
    if pending:
        return jsonify(error="This voucher already has a pending adjustment"), 409
    control = next_control("CAV", "adjustments", "control_number")
    now = utcnow()
    original_amount = money(voucher["amount_released"] or voucher["amount_approved"] or voucher["amount_requested"])
    with atomic():
        cur = execute(
            """INSERT INTO adjustments(control_number,voucher_id,original_amount,adjusted_amount,reason,
            requested_by,status,prior_status,created_at) VALUES(?,?,?,?,?,?,?,?,?)""",
            (control, voucher_id, str(original_amount), str(proposed), reason, current_user()["id"],
             "Pending Approval", voucher["status"], now),
        )
        execute(
            "UPDATE cash_vouchers SET status='For Adjustment',subject_to_adjustment=1,remarks=?,updated_at=? WHERE id=?",
            (reason, now, voucher_id),
        )
        execute(
            "INSERT INTO voucher_status_history(voucher_id,status,remarks,actor_id,created_at) VALUES(?,?,?,?,?)",
            (voucher_id, "For Adjustment", reason, current_user()["id"], now),
        )
        notify_roles(
            ("OPERATIONS MANAGER",), "adjustment", "Voucher adjustment requested",
            f"Adjustment {control} was requested for voucher {voucher['control_number']}: {reason}",
            "voucher_adjustment", cur.lastrowid,
            f"voucher-adjustment:{cur.lastrowid}:requested:{now}",
            exclude=(current_user()["id"],),
        )
    audit("request_adjustment", "voucher_adjustment", cur.lastrowid, before=str(voucher["amount_released"] or voucher["amount_approved"]), after=str(proposed))
    return jsonify(adjustment={"id": cur.lastrowid, "control_number": control}), 201


@app.get("/api/adjustments")
@role_required("OPERATIONS MANAGER", "ACCOUNTANT")
def list_adjustments():
    rows = query(
        """SELECT a.*,v.control_number voucher_number,v.amount_requested,v.amount_released,v.fund_id
        FROM adjustments a JOIN cash_vouchers v ON v.id=a.voucher_id ORDER BY a.id DESC"""
    )
    return jsonify(adjustments=[dict(row) for row in rows])


@app.post("/api/adjustments/<int:adjustment_id>/approve")
@role_required("OPERATIONS MANAGER")
@permission_required("voucher.adjust")
def approve_adjustment(adjustment_id):
    data = request.get_json(silent=True) or {}
    remarks = (data.get("remarks") or "").strip()
    row = query(
        """SELECT a.*,v.amount_released,v.fund_id,v.control_number voucher_number
        FROM adjustments a JOIN cash_vouchers v ON v.id=a.voucher_id WHERE a.id=?""",
        (adjustment_id,), one=True,
    )
    if not row or row["status"] != "Pending Approval":
        return jsonify(error="Pending adjustment not found"), 404
    if row["requested_by"] == current_user()["id"]:
        return jsonify(error="You cannot authorize your own adjustment"), 403
    if not remarks:
        return jsonify(error="Authorization remarks are required"), 400
    old_amount = money(row["original_amount"] or row["amount_released"] or row["amount_requested"])
    new_amount = money(row["adjusted_amount"])
    delta = new_amount - old_amount
    if row["amount_released"] is not None and delta > ledger_balance(row["fund_id"]):
        return jsonify(error="Adjustment exceeds available fund cash"), 400
    now = utcnow()
    with atomic():
        execute(
            "UPDATE adjustments SET authorized_by=?,status='Approved',reason=reason||char(10)||? WHERE id=?",
            (current_user()["id"], remarks, adjustment_id),
        )
        if row["amount_released"] is not None and delta:
            cur = execute(
                """INSERT INTO financial_adjustments(control_number,fund_id,source_type,source_id,amount,reason,
                requested_by,authorized_by,status,created_at) VALUES(?,?,?,?,?,?,?,?,?,?)""",
                (next_control("FAD", "financial_adjustments", "control_number"),
                 row["fund_id"], "voucher_adjustment", adjustment_id, str(delta), remarks,
                 row["requested_by"], current_user()["id"], "Posted", now),
            )
            post_ledger(
                row["fund_id"], "Voucher Adjustment", "financial_adjustment", cur.lastrowid,
                row["voucher_number"], cash_in=max(delta, Decimal("0.00")),
                cash_out=max(-delta, Decimal("0.00")), actor_id=current_user()["id"],
                remarks=remarks,
            )
        elif row["amount_released"] is None:
            execute("UPDATE cash_vouchers SET amount_approved=? WHERE id=?", (str(new_amount), row["voucher_id"]))
        execute(
            "UPDATE cash_vouchers SET status='Adjusted',subject_to_adjustment=0,updated_at=? WHERE id=?",
            (now, row["voucher_id"]),
        )
        execute(
            "INSERT INTO voucher_status_history(voucher_id,status,remarks,actor_id,created_at) VALUES(?,?,?,?,?)",
            (row["voucher_id"], "Adjusted", remarks, current_user()["id"], now),
        )
        notify_user(
            row["requested_by"], "approval", "Voucher adjustment approved",
            f"Adjustment {row['control_number']} for voucher {row['voucher_number']} was approved. Remarks: {remarks}",
            "voucher_adjustment", adjustment_id,
            f"voucher-adjustment:{adjustment_id}:approved:{now}",
        )
    audit("approve_adjustment", "voucher_adjustment", adjustment_id, before="Pending Approval", after="Approved")
    return jsonify(ok=True, difference=str(delta))


@app.post("/api/adjustments/<int:adjustment_id>/decline")
@role_required("OPERATIONS MANAGER")
def decline_adjustment(adjustment_id):
    remarks = ((request.get_json(silent=True) or {}).get("remarks") or "").strip()
    if not remarks:
        return jsonify(error="Decline reason is required"), 400
    row = query("SELECT * FROM adjustments WHERE id=?", (adjustment_id,), one=True)
    if not row or row["status"] != "Pending Approval":
        return jsonify(error="Pending adjustment not found"), 404
    if row["requested_by"] == current_user()["id"]:
        return jsonify(error="You cannot decline an adjustment you requested"), 403
    now = utcnow()
    with atomic():
        execute("UPDATE adjustments SET authorized_by=?,status='Declined',reason=reason||char(10)||? WHERE id=?",
                (current_user()["id"], remarks, adjustment_id))
        execute(
            "UPDATE cash_vouchers SET status=?,subject_to_adjustment=0,updated_at=? WHERE id=? AND status='For Adjustment'",
            (row["prior_status"] or "Released", now, row["voucher_id"]),
        )
        execute(
            "INSERT INTO voucher_status_history(voucher_id,status,remarks,actor_id,created_at) VALUES(?,?,?,?,?)",
            (row["voucher_id"], row["prior_status"] or "Released", remarks, current_user()["id"], now),
        )
        notify_user(
            row["requested_by"], "decline", "Voucher adjustment declined",
            f"Adjustment {row['control_number']} was declined. Reason: {remarks}",
            "voucher_adjustment", adjustment_id,
            f"voucher-adjustment:{adjustment_id}:declined:{now}",
        )
    audit("decline_adjustment", "voucher_adjustment", adjustment_id, before="Pending Approval", after="Declined")
    return jsonify(ok=True)


@app.post("/api/overrides")
@role_required("ACCOUNTANT", "CASHIER")
def request_override():
    data = request.get_json(silent=True) or {}
    reason = (data.get("reason") or "").strip()
    override_type = (data.get("override_type") or "").strip()
    transaction_type = (data.get("transaction_type") or "").strip()
    transaction_id = data.get("transaction_id")
    if not all((reason, override_type, transaction_type, transaction_id)):
        return jsonify(error="Transaction, override type, and reason are required"), 400
    control = next_control("OVR", "transaction_overrides", "control_number")
    now = utcnow()
    with atomic():
        cur = execute(
            """INSERT INTO transaction_overrides(control_number,transaction_type,transaction_id,override_type,
            original_value,proposed_value,reason,requested_by,status,created_at) VALUES(?,?,?,?,?,?,?,?,?,?)""",
            (control, transaction_type, transaction_id, override_type, data.get("original_value"),
             data.get("proposed_value"), reason, current_user()["id"], "Pending Approval", now),
        )
        notify_roles(
            ("OPERATIONS MANAGER",), "request", "Override request submitted",
            f"Override request {control} requires Operations Manager authorization: {reason}",
            "override", cur.lastrowid, f"override:{cur.lastrowid}:requested:{now}",
            exclude=(current_user()["id"],),
        )
    audit("request_override", "override", cur.lastrowid, after=control)
    return jsonify(override={"id": cur.lastrowid, "control_number": control}), 201


@app.get("/api/overrides")
@role_required("OPERATIONS MANAGER", "ACCOUNTANT")
def list_overrides():
    return jsonify(overrides=[dict(row) for row in query("SELECT * FROM transaction_overrides ORDER BY id DESC")])


@app.post("/api/overrides/<int:override_id>/authorize")
@role_required("OPERATIONS MANAGER")
@permission_required("override.authorize")
def authorize_override(override_id):
    data = request.get_json(silent=True) or {}
    reason = (data.get("remarks") or "").strip()
    row = query("SELECT * FROM transaction_overrides WHERE id=?", (override_id,), one=True)
    if not row or row["status"] != "Pending Approval":
        return jsonify(error="Pending override not found"), 404
    if row["requested_by"] == current_user()["id"]:
        return jsonify(error="You cannot authorize your own override request"), 403
    if not reason:
        return jsonify(error="Authorization justification is required"), 400
    now = utcnow()
    with atomic():
        execute("UPDATE transaction_overrides SET authorized_by=?,status='Authorized',reason=reason||char(10)||? WHERE id=?",
                (current_user()["id"], reason, override_id))
        execute("INSERT INTO override_approvals(override_id,actor_id,action,remarks,created_at) VALUES(?,?,?,?,?)",
                (override_id, current_user()["id"], "Authorized", reason, now))
        notify_user(
            row["requested_by"], "approval", "Override request authorized",
            f"Override request {row['control_number']} was authorized. Remarks: {reason}",
            "override", override_id, f"override:{override_id}:authorized:{now}",
        )
    audit("authorize_override", "override", override_id, before="Pending Approval", after="Authorized")
    return jsonify(ok=True)


@app.post("/api/cash-advances")
@role_required("CASHIER", "ACCOUNTANT")
@permission_required("advance.create")
def create_cash_advance():
    data = request.get_json(silent=True) or {}
    fund_id = data.get("fund_id")
    amount = money(data.get("amount_requested", "0"))
    requestor = (data.get("requestor") or "").strip()
    purpose = (data.get("purpose") or "").strip()
    department = (data.get("department") or "").strip()
    due_date = data.get("due_date")
    if amount <= 0 or not requestor or not purpose or not department:
        return jsonify(error="Fund, requestor, department, purpose, and positive amount are required"), 400
    if due_date is not None and (not valid_date(due_date) or due_date < date.today().isoformat()):
        return jsonify(error="Due date must be a valid date no earlier than today"), 400
    fund = query("SELECT * FROM petty_cash_funds WHERE id=?", (fund_id,), one=True)
    if not fund or not can_access_fund(current_user(), fund_id):
        return jsonify(error="Fund is not assigned to this user"), 403
    control = next_control("CAA", "cash_advances", "control_number")
    now = utcnow()
    with atomic():
        cur = execute(
            """INSERT INTO cash_advances(control_number,fund_id,requestor,department,purpose,amount_requested,
            prepared_by,status,due_date,created_at) VALUES(?,?,?,?,?,?,?,?,?,?)""",
            (control, fund_id, requestor, department, purpose, str(amount), current_user()["id"],
             "Pending Approval", due_date, now),
        )
        notify_roles(
            ("OPERATIONS MANAGER",), "request", "Cash advance awaiting approval",
            f"Cash advance {control} was submitted for Operations Manager approval.",
            "cash_advance", cur.lastrowid, f"cash-advance:{cur.lastrowid}:requested:{now}",
            exclude=(current_user()["id"],),
        )
    audit("create", "cash_advance", cur.lastrowid, after=control)
    return jsonify(advance={"id": cur.lastrowid, "control_number": control}), 201


@app.get("/api/cash-advances")
def list_cash_advances():
    user = current_user()
    if not user:
        return jsonify(error="Authentication required"), 401
    sql = """SELECT a.*,f.fund_name,
        COALESCE((SELECT SUM(CAST(l.expense_amount AS NUMERIC)) FROM cash_advance_liquidations l
          WHERE l.advance_id=a.id AND l.status IN ('Pending Verification','Verified')),0) committed_expenses,
        COALESCE((SELECT SUM(CAST(r.amount AS NUMERIC)) FROM cash_advance_returns r
          WHERE r.advance_id=a.id),0) returned_cash
        FROM cash_advances a JOIN petty_cash_funds f ON f.id=a.fund_id"""
    args = ()
    if user["role"] == "CASHIER":
        sql += """ LEFT JOIN user_fund_assignments ufa ON ufa.fund_id=f.id AND ufa.user_id=?
            LEFT JOIN petty_cash_fund_assignments pfa ON pfa.fund_id=f.id AND pfa.user_id=? AND pfa.active=1
            WHERE f.assigned_cashier_id=? OR ufa.user_id IS NOT NULL OR pfa.user_id IS NOT NULL"""
        args = (user["id"], user["id"], user["id"])
    sql += " ORDER BY a.id DESC"
    rows = query(sql, args)
    result = []
    for row in rows:
        amount_released = money(row["amount_released"] or "0")
        used = money(row["committed_expenses"]) + money(row["returned_cash"])
        result.append({**dict(row), "outstanding_balance": str(max(Decimal("0.00"), amount_released-used))})
    return jsonify(advances=result)


@app.post("/api/cash-advances/<int:advance_id>/approve")
@role_required("OPERATIONS MANAGER")
@permission_required("advance.approve")
def approve_cash_advance(advance_id):
    data = request.get_json(silent=True) or {}
    raw_remarks = data.get("remarks")
    remarks = raw_remarks.strip() if isinstance(raw_remarks, str) else ""
    decision = data.get("decision", "approve")
    if decision not in ("approve", "adjust"):
        return jsonify(error="Invalid cash advance decision"), 400
    with atomic():
        advance = query("SELECT * FROM cash_advances WHERE id=?", (advance_id,), one=True)
        if not advance or advance["status"] != "Pending Approval":
            return jsonify(error="Pending cash advance not found"), 404
        if advance["prepared_by"] == current_user()["id"]:
            return jsonify(error="You cannot approve your own cash advance"), 403
        requested_amount = money(advance["amount_requested"])
        amount = money(data.get("amount_approved", advance["amount_requested"]))
        if amount <= 0 or amount > requested_amount:
            return jsonify(error="Approved amount must be positive and no greater than requested"), 400
        adjusted = amount < requested_amount
        if decision == "adjust" and not adjusted:
            return jsonify(error="Adjusted amount must be lower than the requested amount"), 400
        if adjusted and not remarks:
            return jsonify(error="Remarks are required when approving a reduced amount"), 400
        updated = execute(
            """UPDATE cash_advances SET amount_approved=?,approved_by=?,status='Approved'
            WHERE id=? AND status='Pending Approval'""",
            (str(amount), current_user()["id"], advance_id),
        )
        if updated.rowcount != 1:
            return jsonify(error="Cash advance is no longer pending approval"), 409
        now = utcnow()
        notify_user(
            advance["prepared_by"], "approval",
            "Cash advance adjusted and approved" if adjusted else "Cash advance approved",
            f"Cash advance {advance['control_number']} was approved for {amount:,.2f}."
            + (f" Requested amount was {requested_amount:,.2f}. Reason: {remarks}" if adjusted else ""),
            "cash_advance", advance_id, f"cash-advance:{advance_id}:approved:{now}",
        )
    audit(
        "adjust_approval" if adjusted else "approve",
        "cash_advance",
        advance_id,
        before=str(requested_amount),
        after=f"{amount}; {remarks}" if adjusted else str(amount),
    )
    return jsonify(ok=True)


@app.post("/api/cash-advances/<int:advance_id>/decline")
@role_required("OPERATIONS MANAGER")
@permission_required("advance.approve")
def decline_cash_advance(advance_id):
    data = request.get_json(silent=True) or {}
    raw_remarks = data.get("remarks")
    remarks = raw_remarks.strip() if isinstance(raw_remarks, str) else ""
    if not remarks:
        return jsonify(error="A reason is required to decline a cash advance"), 400
    with atomic():
        advance = query("SELECT * FROM cash_advances WHERE id=?", (advance_id,), one=True)
        if not advance or advance["status"] != "Pending Approval":
            return jsonify(error="Pending cash advance not found"), 404
        if advance["prepared_by"] == current_user()["id"]:
            return jsonify(error="You cannot decide your own cash advance"), 403
        updated = execute(
            """UPDATE cash_advances SET status='Declined'
            WHERE id=? AND status='Pending Approval'""",
            (advance_id,),
        )
        if updated.rowcount != 1:
            return jsonify(error="Cash advance is no longer pending approval"), 409
        now = utcnow()
        notify_user(
            advance["prepared_by"], "decline", "Cash advance declined",
            f"Cash advance {advance['control_number']} was declined. Reason: {remarks}",
            "cash_advance", advance_id, f"cash-advance:{advance_id}:declined:{now}",
        )
    audit("decline", "cash_advance", advance_id, before="Pending Approval", after=remarks)
    return jsonify(ok=True)


@app.post("/api/cash-advances/<int:advance_id>/release")
@role_required("CASHIER")
@permission_required("advance.create")
def release_cash_advance(advance_id):
    data = request.get_json(silent=True) or {}
    received_by = (data.get("received_by") or "").strip()
    if not received_by:
        return jsonify(error="Cash recipient is required"), 400
    with atomic():
        advance = query("SELECT * FROM cash_advances WHERE id=?", (advance_id,), one=True)
        if not advance or advance["status"] != "Approved":
            return jsonify(error="Approved cash advance not found"), 404
        if not can_access_fund(current_user(), advance["fund_id"]):
            return jsonify(error="Fund is not assigned to this cashier"), 403
        amount = money(advance["amount_approved"])
        if amount > ledger_balance(advance["fund_id"]):
            return jsonify(error="Insufficient petty cash balance"), 400
        updated = execute(
            "UPDATE cash_advances SET amount_released=?,released_by=?,status='Released' WHERE id=? AND status='Approved'",
            (str(amount), current_user()["id"], advance_id),
        )
        if updated.rowcount != 1:
            return jsonify(error="Cash advance is no longer approved"), 409
        _, balance = post_ledger(
            advance["fund_id"], "Cash Advance Released", "cash_advance", advance_id,
            advance["control_number"], cash_out=amount, actor_id=current_user()["id"],
            remarks=f"Accountable cash issued to {received_by}",
        )
        notify_user(
            advance["prepared_by"], "approval", "Cash advance released",
            f"Cash advance {advance['control_number']} was released to {received_by}.",
            "cash_advance", advance_id, f"cash-advance:{advance_id}:released:{utcnow()}",
        )
    audit("release", "cash_advance", advance_id, after=str(balance))
    return jsonify(ok=True, current_balance=str(balance))


@app.post("/api/cash-advances/<int:advance_id>/liquidations")
@role_required("CASHIER", "ACCOUNTANT")
@permission_required("advance.liquidate")
def submit_advance_liquidation(advance_id):
    data = request.get_json(silent=True) or {}
    amount = money(data.get("expense_amount", "0"))
    receipts = bool(data.get("receipts_submitted"))
    reason = (data.get("remarks") or "").strip()
    if amount <= 0 or not receipts or not reason:
        return jsonify(error="Positive expenses, receipt submission, and remarks are required"), 400
    with atomic():
        advance = query("SELECT * FROM cash_advances WHERE id=?", (advance_id,), one=True)
        if not advance or advance["status"] not in ("Released", "Pending Liquidation", "Partially Liquidated"):
            return jsonify(error="Released cash advance not found"), 404
        if not can_access_fund(current_user(), advance["fund_id"]):
            return jsonify(error="Fund is not assigned to this user"), 403
        used = query(
            """SELECT COALESCE(SUM(CAST(expense_amount AS NUMERIC)),0)
            FROM cash_advance_liquidations
            WHERE advance_id=? AND status IN ('Pending Verification','Verified')""",
            (advance_id,), one=True,
        )[0]
        returns = query(
            "SELECT COALESCE(SUM(CAST(amount AS NUMERIC)),0) FROM cash_advance_returns WHERE advance_id=?",
            (advance_id,), one=True,
        )[0]
        remaining = money(advance["amount_released"]) - money(used) - money(returns)
        if amount > remaining:
            return jsonify(error=f"Liquidation exceeds the outstanding accountable amount of {remaining:,.2f}"), 400
        now = utcnow()
        cur = execute(
            """INSERT INTO cash_advance_liquidations
            (advance_id,expense_amount,receipts_submitted,remarks,status,created_at)
            VALUES(?,?,?,?,?,?)""",
            (advance_id, str(amount), 1, reason, "Pending Verification", now),
        )
        execute("UPDATE cash_advances SET status='Pending Liquidation' WHERE id=?", (advance_id,))
        notify_roles(
            ("ACCOUNTANT",), "request", "Cash advance liquidation awaiting verification",
            f"Cash advance {advance['control_number']} has a liquidation of {amount:,.2f} awaiting Accountant verification.",
            "cash_advance_liquidation", cur.lastrowid,
            f"cash-advance-liquidation:{cur.lastrowid}:submitted:{now}",
            exclude=(current_user()["id"], advance["prepared_by"]),
        )
    audit("submit_liquidation", "cash_advance", advance_id, after=str(amount))
    return jsonify(liquidation_id=cur.lastrowid, status="Pending Verification"), 201


@app.post("/api/cash-advance-liquidations/<int:liquidation_id>/verify")
@role_required("ACCOUNTANT")
@permission_required("document.verify")
def verify_advance_liquidation(liquidation_id):
    row = query(
        "SELECT l.*,a.prepared_by,a.id advance_id FROM cash_advance_liquidations l JOIN cash_advances a ON a.id=l.advance_id WHERE l.id=?",
        (liquidation_id,), one=True,
    )
    if not row or row["status"] != "Pending Verification":
        return jsonify(error="Pending cash advance liquidation not found"), 404
    if row["prepared_by"] == current_user()["id"]:
        return jsonify(error="Preparer cannot verify their own liquidation"), 403
    remarks = (request.get_json(silent=True) or {}).get("remarks", "").strip()
    now = utcnow()
    with atomic():
        execute("UPDATE cash_advance_liquidations SET status='Verified',verified_by=?,remarks=remarks||char(10)||? WHERE id=?",
                (current_user()["id"], remarks, liquidation_id))
        total = query(
            "SELECT COALESCE(SUM(CAST(expense_amount AS NUMERIC)),0) FROM cash_advance_liquidations WHERE advance_id=? AND status='Verified'",
            (row["advance_id"],), one=True,
        )[0]
        returned = query("SELECT COALESCE(SUM(CAST(amount AS NUMERIC)),0) FROM cash_advance_returns WHERE advance_id=?", (row["advance_id"],), one=True)[0]
        closed = money(total) + money(returned) >= money(query(
            "SELECT amount_released FROM cash_advances WHERE id=?", (row["advance_id"],), one=True
        )["amount_released"])
        execute("UPDATE cash_advances SET status=? WHERE id=?",
                ("Liquidated" if closed else "Partially Liquidated", row["advance_id"]))
        notify_user(
            row["prepared_by"], "approval", "Cash advance liquidation verified",
            f"Your cash advance liquidation of {money(row['expense_amount']):,.2f} was verified.",
            "cash_advance_liquidation", liquidation_id,
            f"cash-advance-liquidation:{liquidation_id}:verified:{now}",
        )
    audit("verify_advance_liquidation", "cash_advance_liquidation", liquidation_id, after="Verified")
    return jsonify(ok=True)


@app.post("/api/cash-advances/<int:advance_id>/returns")
@role_required("CASHIER")
def return_advance_cash(advance_id):
    data = request.get_json(silent=True) or {}
    amount = money(data.get("amount", "0"))
    if amount <= 0:
        return jsonify(error="Return amount must be positive"), 400
    with atomic():
        advance = query("SELECT * FROM cash_advances WHERE id=?", (advance_id,), one=True)
        if not advance or advance["status"] not in ("Released", "Pending Liquidation", "Partially Liquidated"):
            return jsonify(error="Cash advance is not open for return"), 400
        if not can_access_fund(current_user(), advance["fund_id"]):
            return jsonify(error="Fund is not assigned to this cashier"), 403
        expenses = query(
            """SELECT COALESCE(SUM(CAST(expense_amount AS NUMERIC)),0)
            FROM cash_advance_liquidations WHERE advance_id=? AND status='Verified'""",
            (advance_id,), one=True,
        )[0]
        previous_returns = query(
            "SELECT COALESCE(SUM(CAST(amount AS NUMERIC)),0) FROM cash_advance_returns WHERE advance_id=?",
            (advance_id,), one=True,
        )[0]
        outstanding = money(advance["amount_released"]) - money(expenses) - money(previous_returns)
        if amount > outstanding:
            return jsonify(error="Return exceeds unused advance balance"), 400
        now = utcnow()
        cur = execute(
            "INSERT INTO cash_advance_returns(advance_id,amount,received_by,received_at) VALUES(?,?,?,?)",
            (advance_id, str(amount), current_user()["id"], now),
        )
        ledger_id, _ = post_ledger(
            advance["fund_id"], "Cash Advance Return", "cash_advance_return", cur.lastrowid,
            advance["control_number"], cash_in=amount, actor_id=current_user()["id"],
            remarks="Unused accountable cash returned",
        )
        execute("UPDATE cash_advance_returns SET ledger_entry_id=? WHERE id=?", (ledger_id, cur.lastrowid))
    audit("advance_return", "cash_advance", advance_id, after=str(amount))
    return jsonify(ok=True)


@app.post("/api/reconciliations")
@role_required("ACCOUNTANT")
@permission_required("cash_reconciliation.perform")
def create_reconciliation():
    data = request.get_json(silent=True) or {}
    fund_id = data.get("fund_id")
    period_start = data.get("period_start")
    period_end = data.get("period_end")
    if (not fund_id or not valid_date(period_start) or not valid_date(period_end)
            or period_start > period_end):
        return jsonify(error="Fund and valid date range are required"), 400
    fund = query("SELECT * FROM petty_cash_funds WHERE id=?", (fund_id,), one=True)
    if not fund:
        return jsonify(error="Fund not found"), 404
    actual = money(data.get("actual_cash_count", "0"))
    if actual < 0:
        return jsonify(error="Physical cash count cannot be negative"), 400
    beginning = ledger_balance(fund_id, before_date=period_start)
    movements = query(
        "SELECT transaction_type,debit,credit FROM cash_ledger WHERE fund_id=? AND transaction_date>=? AND transaction_date<=?",
        (fund_id, period_start, period_end),
    )
    replenishments = sum((money(r["debit"]) for r in movements if r["transaction_type"] == "Replenishment Received"), Decimal("0.00"))
    disbursements = sum((money(r["credit"]) for r in movements if r["transaction_type"] in ("Cash Disbursement", "Cash Advance Released")), Decimal("0.00"))
    ending = ledger_balance(fund_id, through_date=period_end)
    advances = query(
        """SELECT a.amount_released,
        COALESCE((SELECT SUM(CAST(l.expense_amount AS NUMERIC)) FROM cash_advance_liquidations l
          WHERE l.advance_id=a.id AND l.status='Verified'),0) expenses,
        COALESCE((SELECT SUM(CAST(r.amount AS NUMERIC)) FROM cash_advance_returns r WHERE r.advance_id=a.id),0) returns
        FROM cash_advances a WHERE a.fund_id=? AND a.status NOT IN ('Draft','Declined','Cancelled')""",
        (fund_id,),
    )
    outstanding_advances = sum(
        (max(Decimal("0.00"), money(row["amount_released"] or 0) - money(row["expenses"]) - money(row["returns"])) for row in advances),
        Decimal("0.00"),
    )
    eligible = query(
        """SELECT v.amount_released FROM cash_vouchers v
        WHERE v.fund_id=? AND v.status IN ('Released','Pending Liquidation','Partially Liquidated')
          AND NOT EXISTS (SELECT 1 FROM replenishment_items ri JOIN petty_cash_replenishments r
            ON r.id=ri.replenishment_id WHERE ri.voucher_id=v.id AND r.status='Posted')""",
        (fund_id,),
    )
    unreplenished = sum((money(row["amount_released"]) for row in eligible), Decimal("0.00"))
    policy = data.get("accounting_policy", "imprest")
    if policy not in ("imprest", "cash_on_hand"):
        return jsonify(error="Accounting policy must be imprest or cash_on_hand"), 400
    if policy == "imprest":
        reconciliation_delta = money(fund["authorized_amount"]) - actual - unreplenished - outstanding_advances
    else:
        reconciliation_delta = ending - actual
    shortage = max(Decimal("0.00"), reconciliation_delta if policy == "imprest" else -reconciliation_delta)
    overage = max(Decimal("0.00"), -reconciliation_delta if policy == "imprest" else reconciliation_delta)
    variance_explanation = (data.get("variance_explanation") or "").strip()
    if (shortage or overage) and not variance_explanation:
        return jsonify(error="Variance explanation is required"), 400
    control = next_control("PCRN", "cash_reconciliations", "control_number")
    now = utcnow()
    cur = execute(
        """INSERT INTO cash_reconciliations(control_number,fund_id,period_start,period_end,authorized_fund,
        beginning_cash,replenishments,disbursements,ending_book_balance,actual_cash,accountable_advances,
        eligible_unreplenished_expenses,shortage,overage,variance_explanation,accounting_policy,prepared_by,status,created_at)
        VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (control, fund_id, period_start, period_end, str(money(fund["authorized_amount"])), str(beginning),
         str(replenishments), str(disbursements), str(ending), str(actual), str(outstanding_advances),
         str(unreplenished), str(shortage), str(overage), variance_explanation, policy, current_user()["id"],
         "Pending Review" if shortage or overage else "Balanced", now),
    )
    audit("create", "cash_reconciliation", cur.lastrowid, after=control)
    return jsonify(reconciliation={
        "id": cur.lastrowid, "control_number": control, "authorized_fund": str(money(fund["authorized_amount"])),
        "beginning_cash": str(beginning), "replenishments": str(replenishments), "disbursements": str(disbursements),
        "ending_book_balance": str(ending), "actual_cash": str(actual), "accountable_advances": str(outstanding_advances),
        "eligible_unreplenished_expenses": str(unreplenished), "shortage": str(shortage), "overage": str(overage),
    }), 201


@app.get("/api/reconciliations")
@role_required("OPERATIONS MANAGER", "ACCOUNTANT")
def list_reconciliations():
    return jsonify(reconciliations=[dict(row) for row in query("SELECT * FROM cash_reconciliations ORDER BY id DESC")])


@app.get("/api/documents")
@permission_required("document.view")
def documents():
    user = current_user()
    sql = """SELECT d.id,d.voucher_id,d.replenishment_id,d.category,d.original_name,d.mime_type,
        d.uploaded_by,d.verified,d.version,d.created_at,d.file_size,d.verification_status,
        d.verification_remarks,COALESCE(v.control_number,r.control_number) control_number
        FROM documents d
        LEFT JOIN cash_vouchers v ON v.id=d.voucher_id
        LEFT JOIN petty_cash_replenishments r ON r.id=d.replenishment_id"""
    params = ()
    if user["role"] == "CASHIER":
        sql += """ JOIN petty_cash_funds f ON f.id=COALESCE(v.fund_id,r.fund_id)
        LEFT JOIN user_fund_assignments ufa ON ufa.fund_id=f.id AND ufa.user_id=?
        LEFT JOIN petty_cash_fund_assignments pfa ON pfa.fund_id=f.id AND pfa.user_id=? AND pfa.active=1
        WHERE (f.assigned_cashier_id=? OR ufa.user_id IS NOT NULL OR pfa.user_id IS NOT NULL)"""
        params = (user["id"], user["id"], user["id"])
    sql += " ORDER BY d.id DESC"
    rows = query(sql, params)
    return jsonify(documents=[dict(r) for r in rows])


@app.post("/api/documents/<int:document_id>/verify")
@role_required("ACCOUNTANT")
@permission_required("document.verify")
def verify_document(document_id):
    data = request.get_json(silent=True) or {}
    document = query(
        """SELECT d.*,v.control_number,v.payee,v.amount_requested,v.amount_released,v.fund_id,
        v.category_id,f.business_center_id FROM documents d
        JOIN cash_vouchers v ON v.id=d.voucher_id
        JOIN petty_cash_funds f ON f.id=v.fund_id WHERE d.id=?""",
        (document_id,), one=True,
    )
    if not document:
        return jsonify(error="Voucher document not found"), 404
    if document["uploaded_by"] == current_user()["id"]:
        return jsonify(error="You cannot verify a document you uploaded"), 403
    decision = data.get("status")
    remarks = (data.get("remarks") or "").strip()
    if decision not in ("Verified", "Rejected Document"):
        return jsonify(error="Document status must be Verified or Rejected Document"), 400
    checks = data.get("checks") or {}
    required_checks = ("voucher_number", "payee", "amount", "signatures", "readability", "receipt")
    if decision == "Verified" and not all(checks.get(name) is True for name in required_checks):
        return jsonify(error="All PCV, payee, amount, signature, readability, and receipt checks must pass"), 400
    if decision == "Rejected Document" and not remarks:
        return jsonify(error="A rejection reason is required"), 400
    now = utcnow()
    with atomic():
        execute(
            "UPDATE documents SET verified=?,verification_status=?,verification_remarks=? WHERE id=?",
            (int(decision == "Verified"), decision, remarks, document_id),
        )
        execute(
            "INSERT INTO document_verifications(document_id,verifier_id,status,remarks,created_at) VALUES(?,?,?,?,?)",
            (document_id, current_user()["id"], decision, remarks, now),
        )
        if decision == "Verified":
            required = mandatory_document_requirements(
                document["category_id"], document["business_center_id"], document["amount_requested"]
            )
            for document_category in required:
                exists = query(
                    """SELECT 1 FROM documents WHERE voucher_id=? AND category=?
                    AND verification_status='Verified' LIMIT 1""",
                    (document["voucher_id"], document_category), one=True,
                )
                if not exists:
                    break
            else:
                execute(
                    "UPDATE cash_vouchers SET status='Pending Liquidation',updated_at=? WHERE id=? AND status IN ('Released','Adjusted')",
                    (now, document["voucher_id"]),
                )
    audit("verify_document", "document", document_id, after=decision)
    return jsonify(ok=True, status=decision)


@app.get("/api/documents/<int:document_id>/download")
@permission_required("document.download")
def download_document(document_id):
    document = query(
        """SELECT d.*,COALESCE(v.fund_id,r.fund_id) fund_id
        FROM documents d LEFT JOIN cash_vouchers v ON v.id=d.voucher_id
        LEFT JOIN petty_cash_replenishments r ON r.id=d.replenishment_id WHERE d.id=?""",
        (document_id,), one=True,
    )
    if not document:
        return jsonify(error="Document not found"), 404
    if document["fund_id"] is not None and not can_access_fund(current_user(), document["fund_id"]):
        return jsonify(error="Document access denied"), 403
    if not document["storage_path"]:
        return jsonify(error="Document storage path is missing"), 404
    signed_url = supabase_signed_url(document["storage_path"])
    if signed_url:
        audit("download", "document", document_id)
        return jsonify(url=signed_url, expires_in=300)
    safe_parts = [secure_filename(part) for part in PurePosixPath(document["storage_path"]).parts]
    target = os.path.abspath(os.path.join(app.config["UPLOAD_FOLDER"], *safe_parts))
    if os.path.commonpath((os.path.abspath(app.config["UPLOAD_FOLDER"]), target)) != os.path.abspath(app.config["UPLOAD_FOLDER"]):
        return jsonify(error="Document path is invalid"), 400
    if not os.path.isfile(target):
        return jsonify(error="Document file is missing"), 404
    audit("download", "document", document_id)
    return send_file(target, mimetype=document["mime_type"], as_attachment=True,
                     download_name=document["original_name"])


@app.get("/api/document-requirements")
@role_required("OPERATIONS MANAGER", "ACCOUNTANT")
def list_document_requirements():
    return jsonify(requirements=[dict(row) for row in query(
        "SELECT * FROM document_requirements WHERE active=1 ORDER BY id"
    )])


@app.post("/api/document-requirements")
@role_required("OPERATIONS MANAGER")
def configure_document_requirement():
    data = request.get_json(silent=True) or {}
    category = data.get("document_category")
    requirement = data.get("requirement")
    if category not in DOCUMENT_CATEGORIES or requirement not in ("Mandatory", "Optional", "Not Applicable"):
        return jsonify(error="Valid document category and requirement state are required"), 400
    minimum = money(data.get("minimum_amount", "0"))
    maximum = money(data["maximum_amount"]) if data.get("maximum_amount") else None
    if maximum is not None and maximum < minimum:
        return jsonify(error="Maximum amount cannot be less than minimum amount"), 400
    cur = execute(
        """INSERT INTO document_requirements(transaction_type,expense_category_id,minimum_amount,maximum_amount,
        document_category,requirement,business_center_id,active,updated_by,updated_at)
        VALUES(?,?,?,?,?,?,?,1,?,?)""",
        (data.get("transaction_type", "cash_voucher"), data.get("expense_category_id"), str(minimum),
         str(maximum) if maximum is not None else None, category, requirement,
         data.get("business_center_id"), current_user()["id"], utcnow()),
    )
    audit("configure_document_requirement", "document_requirement", cur.lastrowid)
    return jsonify(id=cur.lastrowid), 201


@app.get("/api/public/vouchers/verify/<token>")
def public_verify_voucher(token):
    row = query("SELECT control_number,status,verification_token FROM cash_vouchers WHERE verification_token=?", (token,), one=True)
    if not row:
        return jsonify(valid=False), 404
    return jsonify(valid=True, control_number=row["control_number"], status=row["status"])


@app.get("/api/reports/export.csv")
@role_required("OPERATIONS MANAGER", "ACCOUNTANT")
def export_csv():
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(("Control Number", "Fund ID", "Transaction Date", "Payee", "Amount Requested", "Amount Released", "Status"))
    for row in query("SELECT * FROM cash_vouchers ORDER BY id"):
        writer.writerow((row["control_number"], row["fund_id"], row["transaction_date"], row["payee"],
                         row["amount_requested"], row["amount_released"] or "", row["status"]))
    response = io.BytesIO(output.getvalue().encode("utf-8-sig"))
    return send_file(response, mimetype="text/csv", as_attachment=True, download_name="cash-vouchers.csv")


@app.get("/api/reports/export.xlsx")
@role_required("OPERATIONS MANAGER", "ACCOUNTANT")
def export_xlsx():
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Cash Vouchers"
    sheet.append(("Control Number", "Fund ID", "Transaction Date", "Payee", "Amount Requested", "Amount Released", "Status"))
    for row in query("SELECT * FROM cash_vouchers ORDER BY id"):
        sheet.append((row["control_number"], row["fund_id"], row["transaction_date"], row["payee"],
                      float(money(row["amount_requested"])), float(money(row["amount_released"])) if row["amount_released"] else None,
                      row["status"]))
    output = io.BytesIO()
    workbook.save(output)
    output.seek(0)
    return send_file(output, mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                     as_attachment=True, download_name="cash-vouchers.xlsx")


REPORT_DEFINITIONS = {
    "daily_liquidation": (
        """SELECT control_number,fund_id,liquidation_date,beginning_balance,total_replenishments,
        total_disbursements,ending_balance,actual_cash_count,cash_variance,status FROM petty_cash_liquidations""",
        "liquidation_date", "fund_id", None, None, None,
    ),
    "monthly_liquidation": (
        """SELECT substr(liquidation_date,1,7) period,fund_id,
        SUM(CAST(total_replenishments AS NUMERIC)) total_replenishments,
        SUM(CAST(total_disbursements AS NUMERIC)) total_disbursements,
        SUM(CAST(ending_balance AS NUMERIC)) ending_balance,
        SUM(CAST(cash_variance AS NUMERIC)) cash_variance FROM petty_cash_liquidations
        GROUP BY substr(liquidation_date,1,7),fund_id""",
        "period", "fund_id", None, None, None,
    ),
    "voucher_register": (
        """SELECT v.control_number,v.transaction_date,v.fund_id,b.id business_center_id,b.name business_center,
        v.requestor,v.department,v.payee,c.id category_id,c.name expense_category,v.particulars,v.reference_number,
        v.amount_requested,v.amount_approved,v.amount_released,v.status
        FROM cash_vouchers v JOIN petty_cash_funds f ON f.id=v.fund_id
        JOIN business_centers b ON b.id=f.business_center_id JOIN expense_categories c ON c.id=v.category_id""",
        "v.transaction_date", "v.fund_id", "v.payee", "v.category_id", "v.status",
    ),
    "replenishment_register": (
        """SELECT control_number,request_date,fund_id,requested_amount,received_amount,payment_reference,status
        FROM petty_cash_replenishments""",
        "request_date", "fund_id", None, None, "status",
    ),
    "cash_ledger": (
        """SELECT transaction_date date,fund_id,reference_number reference,transaction_type particulars,
        debit cash_in,credit cash_out,balance_after balance FROM cash_ledger""",
        "transaction_date", "fund_id", None, None, None,
    ),
    "expense_summary": (
        """SELECT v.transaction_date,v.fund_id,v.payee,v.department,c.id category_id,c.name expense_category,
        v.amount_released amount,v.status FROM cash_vouchers v
        JOIN expense_categories c ON c.id=v.category_id WHERE v.amount_released IS NOT NULL""",
        "v.transaction_date", "v.fund_id", "v.payee", "c.id", "v.status",
    ),
    "expense_classification": (
        """SELECT v.transaction_date,v.fund_id,c.id category_id,c.name expense_category,
        v.payee,v.department,v.control_number,v.amount_released amount,v.status
        FROM cash_vouchers v JOIN expense_categories c ON c.id=v.category_id""",
        "v.transaction_date", "v.fund_id", "v.payee", "c.id", "v.status",
    ),
    "outstanding_advances": (
        """SELECT a.control_number,a.fund_id,a.requestor,a.department,a.purpose,a.amount_released,
        a.status,a.due_date FROM cash_advances a
        WHERE a.status IN ('Released','Pending Liquidation','Partially Liquidated')""",
        "a.created_at", "a.fund_id", "a.requestor", None, "a.status",
    ),
    "unliquidated_advances": (
        """SELECT a.control_number,a.fund_id,a.requestor,a.purpose,a.amount_released,a.due_date,a.status
        FROM cash_advances a WHERE a.status IN ('Released','Pending Liquidation','Partially Liquidated')""",
        "a.created_at", "a.fund_id", "a.requestor", None, "a.status",
    ),
    "cash_variance": (
        """SELECT control_number,fund_id,period_start,period_end,ending_book_balance,actual_cash,
        accountable_advances,eligible_unreplenished_expenses,shortage,overage,status
        FROM cash_reconciliations""",
        "period_end", "fund_id", None, None, "status",
    ),
    "adjustments": (
        """SELECT a.control_number,v.control_number voucher_number,v.fund_id,a.original_amount,a.adjusted_amount,
        a.reason,a.status,a.created_at FROM adjustments a JOIN cash_vouchers v ON v.id=a.voucher_id""",
        "a.created_at", "v.fund_id", "v.payee", "v.category_id", "a.status",
    ),
    "overrides": (
        """SELECT control_number,transaction_type,transaction_id,override_type,original_value,proposed_value,
        reason,status,created_at FROM transaction_overrides""",
        "created_at", None, None, None, "status",
    ),
    "missing_documents": (
        """SELECT v.control_number,v.fund_id,v.payee,v.amount_requested,v.status,r.document_category
        FROM cash_vouchers v JOIN document_requirements r ON r.transaction_type='cash_voucher'
        AND r.requirement='Mandatory' AND r.active=1
        WHERE NOT EXISTS (SELECT 1 FROM documents d WHERE d.voucher_id=v.id AND d.category=r.document_category
          AND d.verification_status='Verified')""",
        "v.transaction_date", "v.fund_id", "v.payee", "v.category_id", "v.status",
    ),
    "signed_verification": (
        """SELECT d.original_name,d.category,d.verification_status,d.verification_remarks,d.created_at,
        v.control_number,v.payee,v.amount_requested,v.fund_id FROM documents d
        JOIN cash_vouchers v ON v.id=d.voucher_id""",
        "d.created_at", "v.fund_id", "v.payee", "v.category_id", "d.verification_status",
    ),
    "approval_history": (
        """SELECT a.created_at,a.action,a.remarks,a.actor_id,v.control_number,v.payee,v.fund_id
        FROM voucher_approvals a JOIN cash_vouchers v ON v.id=a.voucher_id""",
        "a.created_at", "v.fund_id", "v.payee", None, "a.action",
    ),
    "user_activity": (
        """SELECT a.created_at,a.actor_id,u.full_name actor,a.action,a.entity_type,a.entity_id,
        a.before_data,a.after_data,a.ip_address FROM audit_logs a LEFT JOIN users u ON u.id=a.actor_id""",
        "a.created_at", None, None, None, "a.action",
    ),
    "fund_utilization": (
        """SELECT f.fund_code,f.fund_name,b.id business_center_id,b.name business_center,
        f.authorized_amount,f.current_balance current_book_balance,
        CASE WHEN CAST(f.authorized_amount AS NUMERIC)=0 THEN '0'
        ELSE CAST((CAST(f.authorized_amount AS NUMERIC)-CAST(f.current_balance AS NUMERIC))*100/
          CAST(f.authorized_amount AS NUMERIC) AS TEXT) END utilization_percent
        FROM petty_cash_funds f JOIN business_centers b ON b.id=f.business_center_id""",
        None, "f.id", None, None, "f.status",
    ),
}


def build_report(report_type, filters):
    definition = REPORT_DEFINITIONS.get(report_type)
    if not definition:
        raise ValueError("Unsupported report type")
    base_sql, date_column, fund_column, payee_column, category_column, status_column = definition
    grouped = " GROUP BY " in base_sql.upper()
    if grouped:
        base_sql = f"SELECT * FROM ({base_sql}) report"
        if report_type == "monthly_liquidation":
            date_column, fund_column = "period", "fund_id"
    clauses, params = [], []
    start, end = filters.get("start"), filters.get("end")
    if (start and not valid_date(start)) or (end and not valid_date(end)) or (start and end and start > end):
        raise ValueError("Invalid report date range")
    if start and date_column:
        if report_type == "monthly_liquidation":
            start = start[:7]
        clauses.append(f"{date_column}>=?")
        params.append(start)
    if end and date_column:
        if report_type == "monthly_liquidation":
            end = end[:7]
        clauses.append(f"{date_column}<=?")
        params.append(end)
    if filters.get("fund") and fund_column:
        clauses.append(f"{fund_column}=?")
        params.append(filters["fund"])
    if filters.get("payee") and payee_column:
        clauses.append(f"{payee_column} LIKE ?")
        params.append(f"%{filters['payee']}%")
    if filters.get("category") and category_column:
        clauses.append(f"{category_column}=?")
        params.append(filters["category"])
    if filters.get("status") and status_column:
        clauses.append(f"{status_column}=?")
        params.append(filters["status"])
    if filters.get("business_center"):
        matching_funds = query(
            "SELECT id FROM petty_cash_funds WHERE business_center_id=?",
            (filters["business_center"],),
        )
        fund_ids = [row["id"] for row in matching_funds]
        if fund_column and fund_ids:
            clauses.append(f"{fund_column} IN ({','.join('?' for _ in fund_ids)})")
            params.extend(fund_ids)
        elif fund_column:
            clauses.append("1=0")
        elif report_type not in ("user_activity", "overrides"):
            clauses.append("1=0")
    sql = base_sql
    if clauses:
        if " WHERE " in sql.upper():
            sql += " AND " + " AND ".join(clauses)
        else:
            sql += " WHERE " + " AND ".join(clauses)
    sql += " ORDER BY 1 DESC LIMIT 10000"
    rows = query(sql, tuple(params))
    headers = list(rows[0].keys()) if rows else ["No matching records"]
    return headers, rows


@app.get("/api/reports/<report_type>.xlsx")
@role_required("OPERATIONS MANAGER", "ACCOUNTANT")
def export_report_xlsx(report_type):
    try:
        headers, rows = build_report(report_type, request.args)
    except ValueError as exc:
        return jsonify(error=str(exc)), 400
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = report_type[:31].replace("_", " ").title()
    sheet.append(headers)
    for row in rows:
        sheet.append([str(value) if value is not None else "" for value in row])
    sheet.freeze_panes = "A2"
    sheet.auto_filter.ref = sheet.dimensions
    for column in sheet.columns:
        sheet.column_dimensions[column[0].column_letter].width = min(
            max(max(len(str(cell.value or "")) for cell in column) + 2, 12), 42
        )
    output = io.BytesIO()
    workbook.save(output)
    output.seek(0)
    return send_file(
        output,
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        as_attachment=True,
        download_name=f"{report_type}.xlsx",
    )


@app.get("/api/reports/<report_type>.pdf")
@role_required("OPERATIONS MANAGER", "ACCOUNTANT")
def export_report_pdf(report_type):
    try:
        headers, rows = build_report(report_type, request.args)
    except ValueError as exc:
        return jsonify(error=str(exc)), 400
    output = io.BytesIO()
    pdf = canvas.Canvas(output, pagesize=A4, pageCompression=1)
    width, height = A4
    pdf.setTitle(report_type.replace("_", " ").title())
    def draw_page_header(page_number):
        pdf.setFont("Helvetica-Bold", 13)
        pdf.drawString(40, height - 42, f"{report_type.replace('_', ' ').title()} Report")
        pdf.setFont("Helvetica", 8)
        pdf.drawString(40, height - 56, f"Generated: {utcnow()} | Page {page_number}")
        return height - 78
    page_number, y = 1, draw_page_header(1)
    pdf.setFont("Helvetica-Bold", 7)
    pdf.drawString(35, y, " | ".join(headers)[:130])
    y -= 13
    pdf.setFont("Helvetica", 7)
    for index, row in enumerate(rows):
        if y < 45:
            pdf.showPage()
            page_number += 1
            y = draw_page_header(page_number)
        values = [str(value) if value is not None else "" for value in row]
        pdf.drawString(35, y, " | ".join(values)[:130])
        y -= 11
    pdf.save()
    output.seek(0)
    return send_file(output, mimetype="application/pdf", as_attachment=True,
                     download_name=f"{report_type}.pdf")


@app.get("/api/reports/liquidations/<int:liquidation_id>.pdf")
@role_required("OPERATIONS MANAGER", "ACCOUNTANT", "CASHIER")
def liquidation_pdf(liquidation_id):
    row = query(
        "SELECT l.*,f.fund_name,b.name business_center,u.full_name prepared_name FROM petty_cash_liquidations l JOIN petty_cash_funds f ON f.id=l.fund_id JOIN business_centers b ON b.id=f.business_center_id JOIN users u ON u.id=l.prepared_by WHERE l.id=?",
        (liquidation_id,), one=True,
    )
    if not row:
        return jsonify(error="Liquidation not found"), 404
    if not can_access_fund(current_user(), row["fund_id"]):
        return jsonify(error="Liquidation access denied"), 403
    output = io.BytesIO()
    pdf = canvas.Canvas(output, pagesize=A4)
    width, height = A4
    pdf.setTitle(f"Petty Cash Liquidation {row['control_number']}")
    company = query("SELECT setting_value FROM system_settings WHERE setting_key='company_name'", one=True)
    company_name = company["setting_value"] if company else "Dynatos Ventures"
    logo_path = os.getenv("COMPANY_LOGO_PATH")
    if logo_path and os.path.isfile(logo_path):
        try:
            pdf.drawImage(logo_path, 48, height - 82, width=52, height=42, preserveAspectRatio=True, mask="auto")
        except (OSError, ValueError):
            app.logger.exception("Configured company logo could not be rendered")
    pdf.setFont("Helvetica-Bold", 15)
    pdf.drawCentredString(width / 2, height - 55, company_name[:80])
    pdf.setFont("Helvetica-Bold", 13)
    pdf.drawCentredString(width / 2, height - 74, "PETTY CASH LIQUIDATION SLIP")
    pdf.setFont("Helvetica", 9)
    pdf.drawString(50, height - 100, f"Control No.: {row['control_number']}")
    pdf.drawString(50, height - 114, f"Business Center: {row['business_center']}")
    pdf.drawString(50, height - 128, f"Fund: {row['fund_name']} | Custodian: {row['prepared_name']}")
    pdf.drawString(50, height - 142, f"Period: {row['period_start'] or row['liquidation_date']} to {row['period_end'] or row['liquidation_date']}")
    y = height - 174
    pdf.setFont("Helvetica-Bold", 10)
    pdf.drawString(50, y, "ADD: REPLENISHMENTS RECEIVED")
    y -= 17
    pdf.setFont("Helvetica", 8)
    replenishments = query(
        """SELECT control_number,received_amount,payment_reference FROM petty_cash_replenishments
        WHERE fund_id=? AND status='Posted' AND substr(received_at,1,10)>=? AND substr(received_at,1,10)<=?
        ORDER BY id""",
        (row["fund_id"], row["period_start"] or row["liquidation_date"], row["period_end"] or row["liquidation_date"]),
    )
    pdf.drawString(55, y, "Document No. / Source")
    pdf.drawRightString(width - 55, y, "Amount")
    y -= 13
    for replenishment in replenishments:
        pdf.drawString(55, y, f"{replenishment['control_number']} / {replenishment['payment_reference'] or 'Replenishment'}")
        pdf.drawRightString(width - 55, y, f"{money(replenishment['received_amount']):,.2f}")
        y -= 13
    pdf.setFont("Helvetica-Bold", 9)
    pdf.drawString(55, y, "Total Replenishments")
    pdf.drawRightString(width - 55, y, f"{money(row['total_replenishments']):,.2f}")
    y -= 23
    pdf.setFont("Helvetica-Bold", 10)
    pdf.drawString(50, y, "LESS: DISBURSEMENTS")
    y -= 16
    headers = ("#", "Voucher", "Payee", "Reference", "Particulars", "Amount")
    columns = (48, 73, 142, 225, 300, 540)
    pdf.setFont("Helvetica-Bold", 7)
    for x, label in zip(columns, headers):
        pdf.drawString(x, y, label)
    y -= 13
    items = query(
        """SELECT li.amount,v.control_number,v.payee,v.reference_number,v.particulars
        FROM liquidation_items li JOIN cash_vouchers v ON v.id=li.voucher_id
        WHERE li.liquidation_id=? ORDER BY li.id""",
        (liquidation_id,),
    )
    pdf.setFont("Helvetica", 7)
    for index, item in enumerate(items, 1):
        if y < 72:
            pdf.showPage()
            y = height - 55
            pdf.setFont("Helvetica-Bold", 7)
            for x, label in zip(columns, headers):
                pdf.drawString(x, y, label)
            y -= 13
            pdf.setFont("Helvetica", 7)
        pdf.drawString(columns[0], y, str(index))
        pdf.drawString(columns[1], y, item["control_number"][:16])
        pdf.drawString(columns[2], y, item["payee"][:17])
        pdf.drawString(columns[3], y, (item["reference_number"] or "")[:13])
        pdf.drawString(columns[4], y, item["particulars"][:32])
        pdf.drawRightString(width - 50, y, f"{money(item['amount']):,.2f}")
        y -= 12
    y -= 12
    lines = (
        ("Cash Balance Beginning", row["beginning_balance"]),
        ("Total Replenishments", row["total_replenishments"]),
        ("Total Cash Available", money(row["beginning_balance"]) + money(row["total_replenishments"])),
        ("Total Disbursements", row["total_disbursements"]),
        ("Cash Balance End", row["ending_balance"]),
        ("Actual Cash Count", row["actual_cash_count"]),
        ("Difference (Short)/Over", row["cash_variance"]),
    )
    pdf.setFont("Helvetica-Bold", 9)
    for label, value in lines:
        if y < 125:
            pdf.showPage()
            y = height - 60
        pdf.drawString(55, y, label)
        pdf.drawRightString(width - 60, y, f"{money(value):,.2f}")
        y -= 16
    signatories = (
        ("PREPARED BY", row["prepared_name"]),
        ("CHECKED BY", query("SELECT full_name FROM users WHERE id=?", (row["checked_by"],), one=True)["full_name"] if row["checked_by"] else ""),
        ("VALIDATED BY", query("SELECT full_name FROM users WHERE id=?", (row["validated_by"],), one=True)["full_name"] if row["validated_by"] else ""),
    )
    y -= 24
    for label, name in signatories:
        pdf.setFont("Helvetica-Bold", 8)
        pdf.drawString(50, y, label)
        pdf.setFont("Helvetica", 8)
        pdf.drawString(50, y - 16, name or "______________________")
        pdf.line(50, y - 20, 200, y - 20)
        pdf.drawString(50, y - 34, "Signature / date")
        y -= 75
    pdf.save()
    output.seek(0)
    return send_file(output, mimetype="application/pdf", as_attachment=True,
                     download_name=f"{row['control_number']}.pdf")


@app.post("/api/funds")
@role_required("OPERATIONS MANAGER")
def create_fund():
    data = request.get_json(silent=True) or {}
    amount = money(data.get("authorized_amount", "0"))
    fund_code = (data.get("fund_code") or "").strip()
    fund_name = (data.get("fund_name") or "").strip()
    business_center_id = data.get("business_center_id")
    cashier_id = data.get("assigned_cashier_id")
    if amount <= 0 or not fund_code or not fund_name or not business_center_id:
        return jsonify(error="Fund code, name, business center, and positive authorized amount are required"), 400
    center = query(
        "SELECT id FROM business_centers WHERE id=? AND active=1",
        (business_center_id,), one=True,
    )
    if not center:
        return jsonify(error="Active business center not found"), 400
    if cashier_id is not None:
        cashier = query(
            "SELECT id FROM users WHERE id=? AND role='CASHIER' AND active=1",
            (cashier_id,), one=True,
        )
        if not cashier:
            return jsonify(error="Assigned user must be an active cashier"), 400
    now = utcnow()
    try:
        with atomic():
            cur = execute(
                """INSERT INTO petty_cash_funds(fund_code,fund_name,business_center_id,assigned_cashier_id,
                authorized_amount,current_balance,beginning_balance,approved_by,date_established,status,created_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                (fund_code, fund_name, business_center_id, cashier_id,
                 str(amount), str(amount), str(amount), current_user()["id"],
                 date.today().isoformat(), "Active", now),
            )
            if cashier_id:
                execute(
                    "INSERT INTO user_fund_assignments(user_id,fund_id,assigned_by,created_at) VALUES(?,?,?,?)",
                    (cashier_id, cur.lastrowid, current_user()["id"], now),
                )
                execute(
                    "INSERT INTO petty_cash_fund_assignments(fund_id,user_id,assigned_by,created_at) VALUES(?,?,?,?)",
                    (cur.lastrowid, cashier_id, current_user()["id"], now),
                )
            execute(
                """INSERT INTO cash_ledger(fund_id,transaction_date,transaction_type,reference_type,
                reference_id,reference_number,debit,credit,balance_after,actor_id,remarks,created_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                (cur.lastrowid, date.today().isoformat(), "Opening Balance", "fund_opening", cur.lastrowid,
                 fund_code, str(amount), "0.00", str(amount), current_user()["id"],
                 "Initial authorized fund balance", now),
            )
    except sqlite3.IntegrityError:
        return jsonify(error="Fund code must be unique and all references must remain valid"), 400
    audit("create", "petty_cash_fund", cur.lastrowid)
    return jsonify(fund={"id": cur.lastrowid}), 201


@app.get("/api/settings")
@role_required("OPERATIONS MANAGER")
def settings():
    return jsonify(
        business_centers=[dict(r) for r in query("SELECT * FROM business_centers ORDER BY name")],
        categories=[dict(r) for r in query("SELECT * FROM expense_categories ORDER BY name")],
        roles=list(ROLES),
    )


def create_app():
    with app.app_context():
        init_db()
    return app


@app.cli.command("init-db")
def init_db_command():
    init_db()
    print("Database initialized.")


@app.cli.command("create-admin")
@click.option("--email", prompt=True)
@click.option("--full-name", prompt="Full name")
@click.option("--password", prompt=True, hide_input=True, confirmation_prompt=True)
def create_admin_command(email, full_name, password):
    init_db()
    email = email.strip().lower()
    full_name = full_name.strip()
    if "@" not in email or len(email) > 254:
        raise click.ClickException("Enter a valid administrator email address.")
    if not full_name or len(password) < 12:
        raise click.ClickException("A name and password of at least 12 characters are required.")
    if query("SELECT id FROM users WHERE role='OPERATIONS MANAGER' AND active=1", one=True):
        raise click.ClickException("An active Operations Manager already exists.")
    if query("SELECT id FROM users WHERE email=?", (email,), one=True):
        raise click.ClickException("That email already belongs to a user.")

    supabase_auth_enabled = bool(os.getenv("SUPABASE_URL") and os.getenv("SUPABASE_ANON_KEY"))
    auth_user_id = None
    stored_password = password
    if supabase_auth_enabled:
        if not os.getenv("SUPABASE_SERVICE_ROLE_KEY"):
            raise click.ClickException("SUPABASE_SERVICE_ROLE_KEY is required to provision the Supabase Auth account.")
        try:
            auth_user_id = supabase_create_user(email, password, full_name, "OPERATIONS MANAGER")
        except (ValueError, RuntimeError) as error:
            raise click.ClickException(str(error)) from error
        stored_password = secrets.token_urlsafe(48)

    with atomic():
        cur = execute(
            """INSERT INTO users(email,password_hash,full_name,role,active,auth_user_id,created_at)
            VALUES(?,?,?,?,1,?,?)""",
            (email, generate_password_hash(stored_password), full_name,
             "OPERATIONS MANAGER", auth_user_id, utcnow()),
        )
        execute("INSERT INTO user_profiles(user_id,created_at) VALUES(?,?)", (cur.lastrowid, utcnow()))
    audit("bootstrap_admin", "user", cur.lastrowid, after=email)
    click.echo(f"Operations Manager account created for {email}.")


@app.cli.command("link-supabase-user")
@click.option("--email", prompt=True)
@click.option("--full-name", prompt="Full name")
@click.option("--role", type=click.Choice(ROLES, case_sensitive=False), prompt=True)
def link_supabase_user_command(email, full_name, role):
    init_db()
    email = email.strip().lower()
    full_name = full_name.strip()
    role = role.upper()
    if "@" not in email or len(email) > 254:
        raise click.ClickException("Enter a valid user email address.")
    if not full_name:
        raise click.ClickException("A full name is required.")
    if not os.getenv("SUPABASE_URL") or not os.getenv("SUPABASE_SERVICE_ROLE_KEY"):
        raise click.ClickException("SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY are required.")
    try:
        auth_user = supabase_find_user_by_email(email)
    except RuntimeError as error:
        raise click.ClickException(str(error)) from error
    if not auth_user:
        raise click.ClickException(f"No Supabase Auth user was found for {email}.")

    existing = query(
        "SELECT id,auth_user_id FROM users WHERE email=?",
        (email,),
        one=True,
    )
    if existing and existing["auth_user_id"] and str(existing["auth_user_id"]) != str(auth_user["id"]):
        raise click.ClickException("That PCMS email is already linked to a different Supabase Auth user.")
    database_auth_id = database_auth_user_id(auth_user["id"])
    manager_id = existing["id"] if existing else -1
    if role == "OPERATIONS MANAGER" and query(
        "SELECT id FROM users WHERE role='OPERATIONS MANAGER' AND active=1 AND id<>?",
        (manager_id,),
        one=True,
    ):
        raise click.ClickException("An active Operations Manager already exists.")

    with atomic():
        if existing:
            user_id = existing["id"]
            execute(
                """UPDATE users SET full_name=?,role=?,active=1,auth_user_id=?
                WHERE id=?""",
                (full_name, role, database_auth_id, user_id),
            )
        else:
            cur = execute(
                """INSERT INTO users(email,password_hash,full_name,role,active,auth_user_id,created_at)
                VALUES(?,?,?,?,1,?,?)""",
                (
                    email,
                    generate_password_hash(secrets.token_urlsafe(48)),
                    full_name,
                    role,
                    database_auth_id,
                    utcnow(),
                ),
            )
            user_id = cur.lastrowid
        if not query("SELECT user_id FROM user_profiles WHERE user_id=?", (user_id,), one=True):
            execute("INSERT INTO user_profiles(user_id,created_at) VALUES(?,?)", (user_id, utcnow()))
    audit("link_supabase_auth_user", "user", user_id, after=f"{email}:{role}")
    click.echo(f"Linked Supabase Auth user {email} to PCMS role {role}.")


if __name__ == "__main__":
    if IS_PRODUCTION:
        raise RuntimeError("Do not use Flask's development server in production; run the Waitress WSGI server.")
    with app.app_context():
        init_db()
    debug_mode = os.getenv("FLASK_DEBUG", "1") == "1"
    app.run(
        host="127.0.0.1",
        port=int(os.getenv("PORT", "5000")),
        debug=debug_mode,
        use_reloader=debug_mode,
    )
