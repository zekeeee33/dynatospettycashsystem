import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from datetime import date
from decimal import Decimal
from io import BytesIO
from urllib.error import HTTPError
from unittest.mock import patch

import app as app_module


class PCMSAcceptanceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tempdir = tempfile.TemporaryDirectory()

    @classmethod
    def tearDownClass(cls):
        cls.tempdir.cleanup()

    def setUp(self):
        self.test_environment = patch.dict(os.environ, {
            "PCMS_DEMO_MODE": "1",
            "SUPABASE_URL": "",
            "SUPABASE_ANON_KEY": "",
            "SUPABASE_SERVICE_ROLE_KEY": "",
        })
        self.test_environment.start()
        handle, self.database_path = tempfile.mkstemp(suffix=".db", dir=self.tempdir.name)
        os.close(handle)
        app_module.app.config.update(
            TESTING=True,
            DATABASE=self.database_path,
            DATABASE_URL=getattr(self, "database_url", None),
            UPLOAD_FOLDER=os.path.join(self.tempdir.name, f"uploads-{os.path.basename(self.database_path)}"),
            SECRET_KEY="acceptance-test-secret",
        )
        with app_module.app.app_context():
            app_module.init_db()
        self.client = app_module.app.test_client()
        self.csrf_token = None

    def tearDown(self):
        self.test_environment.stop()
        with app_module.app.app_context():
            db = getattr(app_module.g, "_database", None)
            if db is not None:
                db.close()
                del app_module.g._database
        if os.path.exists(self.database_path):
            os.remove(self.database_path)

    def login(self, email="cashier@dynatos.local", password="cashier123"):
        response = self.client.post("/api/login", json={"email": email, "password": password})
        if response.status_code == 200:
            self.csrf_token = self.client.get("/api/me").get_json()["csrf_token"]
        return response

    def post_json(self, url, payload=None):
        return self.client.post(
            url,
            json=payload or {},
            headers={"X-CSRF-Token": self.csrf_token or ""},
        )

    def get_row(self, sql, args=()):
        with app_module.app.app_context():
            row = app_module.get_db().execute(sql, args).fetchone()
            return dict(row) if row else None

    def create_voucher(self, amount="125.50", fund_id=1):
        category = self.get_row("SELECT id FROM expense_categories ORDER BY id LIMIT 1")
        response = self.post_json("/api/vouchers", {
            "fund_id": fund_id,
            "transaction_date": date.today().isoformat(),
            "requestor": "Acceptance Requestor",
            "department": "Operations",
            "payee": "Acceptance Supplier",
            "category_id": category["id"],
            "particulars": "Acceptance test supplies",
            "reference_number": "TEST-REF-01",
            "amount_requested": amount,
        })
        self.assertEqual(response.status_code, 201, response.get_json())
        return response.get_json()["voucher"]["id"]

    def approve_voucher(self, voucher_id, amount="125.50"):
        self.post_json(f"/api/vouchers/{voucher_id}/submit")
        self.login("accountant@dynatos.local", "accountant123")
        reviewed = self.post_json(f"/api/vouchers/{voucher_id}/review", {"remarks": "Documents checked"})
        self.assertEqual(reviewed.status_code, 200, reviewed.get_json())
        self.login("manager@dynatos.local", "manager123")
        approved = self.post_json(f"/api/vouchers/{voucher_id}/approve", {"amount_approved": amount})
        self.assertEqual(approved.status_code, 200, approved.get_json())
        self.login()

    def test_login_dashboard_and_decimal_reference_calculation(self):
        self.assertEqual(self.login().status_code, 200)
        dashboard = self.client.get("/api/dashboard")
        self.assertEqual(dashboard.status_code, 200)
        payload = dashboard.get_json()
        self.assertEqual(len(payload["totals"]), 13)
        self.assertIsInstance(payload["business_centers"], list)
        self.assertIsInstance(payload["analytics"]["expenses_by_category"], list)
        self.assertIsInstance(payload["analytics"]["daily_cash_movement"], list)
        self.assertIsInstance(payload["recent_vouchers"], list)
        beginning = app_module.money("-60.31")
        replenishments = app_module.money("104078.00")
        disbursements = app_module.money("78075.75")
        available = beginning + replenishments
        ending = available - disbursements
        variance = app_module.money("25942.00") - ending
        self.assertEqual(str(available), "104017.69")
        self.assertEqual(str(ending), "25941.94")
        self.assertEqual(str(variance), "0.06")

    def test_dashboard_cash_disbursed_includes_released_cash_advances(self):
        self.login()
        before = self.client.get("/api/dashboard").get_json()["totals"]
        created = self.post_json("/api/cash-advances", {
            "fund_id": 1,
            "requestor": "Employee dashboard test",
            "department": "Operations",
            "purpose": "Dashboard disbursement check",
            "amount_requested": "500.00",
        })
        self.assertEqual(created.status_code, 201, created.get_json())
        advance_id = created.get_json()["advance"]["id"]
        self.login("manager@dynatos.local", "manager123")
        self.assertEqual(self.post_json(f"/api/cash-advances/{advance_id}/approve").status_code, 200)
        self.login()
        self.assertEqual(
            self.post_json(f"/api/cash-advances/{advance_id}/release", {"received_by": "Employee dashboard test"}).status_code,
            200,
        )
        after = self.client.get("/api/dashboard").get_json()["totals"]
        self.assertEqual(
            Decimal(after["cash_disbursed"]) - Decimal(before["cash_disbursed"]),
            Decimal("500.00"),
        )
        self.assertEqual(
            Decimal(before["available_cash"]) - Decimal(after["available_cash"]),
            Decimal("500.00"),
        )

    def test_session_is_invalidated_when_server_instance_changes(self):
        self.assertEqual(self.login().status_code, 200)
        original_instance_id = app_module.app.config["SESSION_INSTANCE_ID"]
        try:
            app_module.app.config["SESSION_INSTANCE_ID"] = "new-server-instance"
            response = self.client.get("/api/me")
            self.assertEqual(response.status_code, 200)
            self.assertIsNone(response.get_json()["user"])
            self.assertIsNone(response.get_json()["csrf_token"])
        finally:
            app_module.app.config["SESSION_INSTANCE_ID"] = original_instance_id

    def test_vercel_session_instance_id_uses_stable_deployment_url(self):
        with patch.dict(os.environ, {
            "SESSION_INSTANCE_ID": "",
            "VERCEL": "1",
            "VERCEL_URL": "deployment-123.vercel.app",
        }):
            with patch.object(app_module.secrets, "token_urlsafe") as generate_id:
                self.assertEqual(
                    app_module.get_session_instance_id(),
                    "deployment-123.vercel.app",
                )
                generate_id.assert_not_called()

    def test_login_page_does_not_show_local_demo_accounts_or_prefilled_passwords(self):
        response = self.client.get("/")
        self.assertEqual(response.status_code, 200)
        self.assertNotIn(b"Local demo accounts", response.data)
        self.assertNotIn(b"@dynatos.local", response.data)
        self.assertIn(b'<img class="login-logo" src="/static/images/dynatos-logo.png"', response.data)
        self.assertIn(b'autocomplete="current-password"', response.data)
        self.assertNotIn(b'value="cashier123"', response.data)
        self.assertIn(b'data-theme-toggle', response.data)

    def test_supplied_logo_is_served_and_used_in_app_shell(self):
        logo = self.client.get("/static/images/dynatos-logo.png")
        self.assertEqual(logo.status_code, 200)
        self.assertEqual(logo.mimetype, "image/png")
        self.assertEqual(self.login().status_code, 200)
        app_shell = self.client.get("/")
        self.assertIn(b'<img class="sidebar-logo" src="/static/images/dynatos-logo.png"', app_shell.data)

    def test_app_shell_includes_user_friendly_fund_dialog(self):
        self.login()
        response = self.client.get("/")
        self.assertEqual(response.status_code, 200)
        self.assertIn(b'id="fundDialog"', response.data)
        self.assertIn(b'name="business_center_id"', response.data)
        self.assertIn(b'id="addBusinessCenterBtn"', response.data)
        self.assertIn(b'id="addExpenseCategoryBtn"', response.data)
        self.assertIn(b'name="fund_code"', response.data)
        self.assertIn(b'name="authorized_amount"', response.data)
        self.assertIn(b'data-theme-toggle', response.data)

    def test_operations_manager_can_create_business_centers(self):
        self.login("manager@dynatos.local", "manager123")
        created = self.post_json("/api/business-centers", {
            "code": " north ",
            "name": "North Center",
        })
        self.assertEqual(created.status_code, 201, created.get_json())
        center = created.get_json()["business_center"]
        self.assertEqual(center["code"], "NORTH")
        self.assertEqual(center["name"], "North Center")
        settings = self.client.get("/api/settings")
        centers = settings.get_json()["business_centers"]
        self.assertTrue(any(
            row["id"] == center["id"] and row["code"] == center["code"]
            for row in centers
        ))

        duplicate = self.post_json("/api/business-centers", {
            "code": "NORTH",
            "name": "Duplicate",
        })
        self.assertEqual(duplicate.status_code, 409)

    def test_non_manager_cannot_create_business_centers(self):
        self.login()
        response = self.post_json("/api/business-centers", {
            "code": "NORTH",
            "name": "North Center",
        })
        self.assertEqual(response.status_code, 403)

    def test_operations_manager_can_create_expense_categories(self):
        self.login("manager@dynatos.local", "manager123")
        created = self.post_json("/api/categories", {"name": "  Travel  "})
        self.assertEqual(created.status_code, 201, created.get_json())
        category = created.get_json()["category"]
        self.assertEqual(category["name"], "Travel")
        categories = self.client.get("/api/settings").get_json()["categories"]
        self.assertTrue(any(row["id"] == category["id"] for row in categories))

        duplicate = self.post_json("/api/categories", {"name": "Travel"})
        self.assertEqual(duplicate.status_code, 409)

    def test_non_manager_cannot_create_expense_categories(self):
        self.login()
        response = self.post_json("/api/categories", {"name": "Travel"})
        self.assertEqual(response.status_code, 403)

    def test_app_shell_includes_generic_action_dialog_without_browser_prompts(self):
        self.login()
        response = self.client.get("/")
        self.assertEqual(response.status_code, 200)
        self.assertIn(b'id="actionDialog"', response.data)
        self.assertIn(b'id="actionDialogFields"', response.data)
        self.assertIn(b'id="notificationBtn"', response.data)
        self.assertIn(b'id="soundToggle"', response.data)
        self.assertIn(b'data-view="notifications"', response.data)
        js_response = self.client.get("/static/js/app.js")
        self.assertEqual(js_response.status_code, 200)
        self.assertNotIn(b"prompt(", js_response.data)
        self.assertNotIn(b"confirm(", js_response.data)
        self.assertIn(b"renderNotifications", js_response.data)
        self.assertIn(b"playNotificationSound", js_response.data)
        self.assertIn(b'addEventListener("click", toggleNotificationSound)', js_response.data)
        self.assertNotIn(b"unlockOnGesture", js_response.data)
        self.assertIn(b"setInterval(pollNotifications, 5000)", js_response.data)
        self.assertIn(b'addEventListener("visibilitychange"', js_response.data)
        self.assertIn(
            b'currentUser.role === "OPERATIONS MANAGER" && advance.status === "Pending Approval"',
            js_response.data,
        )
        self.assertIn(b'data-advance-action="adjust"', js_response.data)
        self.assertIn(b'data-advance-action="decline"', js_response.data)

    def test_table_headers_do_not_use_offset_sticky_positioning(self):
        response = self.client.get("/static/css/app.css")
        self.assertEqual(response.status_code, 200)
        css = response.get_data()
        self.assertNotIn(b"th { position: sticky", css)
        self.assertNotIn(b"th { top:", css)

    def test_sidebar_navigation_is_grouped_into_workflow_sections(self):
        self.login()
        response = self.client.get("/")
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"<summary>Cash operations</summary>", response.data)
        self.assertIn(b"<summary>Review &amp; controls</summary>", response.data)
        self.assertIn(b"<summary>Records &amp; reports</summary>", response.data)
        self.assertIn(b"<summary>Administration</summary>", response.data)

    def test_login_throttles_repeated_bad_passwords(self):
        for _ in range(8):
            failed = self.client.post("/api/login", json={
                "email": "cashier@dynatos.local",
                "password": "incorrect-password",
            })
            self.assertEqual(failed.status_code, 401)
        throttled = self.client.post("/api/login", json={
            "email": "cashier@dynatos.local",
            "password": "cashier123",
        })
        self.assertEqual(throttled.status_code, 429)
        self.assertEqual(throttled.headers["Retry-After"], "900")

    def test_health_check_and_security_headers(self):
        response = self.client.get("/healthz")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json(), {"status": "ok"})
        self.assertEqual(response.headers["X-Content-Type-Options"], "nosniff")
        self.assertEqual(response.headers["X-Frame-Options"], "DENY")
        self.assertIn("frame-ancestors 'none'", response.headers["Content-Security-Policy"])

    def test_audit_entries_include_readable_activity_and_details(self):
        self.login()
        created = self.post_json("/api/cash-advances", {
            "fund_id": 1,
            "requestor": "Audit Test Employee",
            "department": "Operations",
            "purpose": "Check audit descriptions",
            "amount_requested": "125.00",
        })
        self.assertEqual(created.status_code, 201, created.get_json())
        advance = created.get_json()["advance"]
        self.login("accountant@dynatos.local", "accountant123")
        response = self.client.get("/api/audit")
        self.assertEqual(response.status_code, 200)
        entry = next(
            item for item in response.get_json()["entries"]
            if item["action"] == "create"
            and item["entity_type"] == "cash_advance"
            and item["entity_id"] == str(advance["id"])
        )
        self.assertEqual(entry["activity"], f"Created cash advance #{advance['id']}")
        self.assertIn(advance["control_number"], entry["details"])
        self.assertEqual(entry["activity_group"], "transaction")
        sign_in = next(item for item in response.get_json()["entries"] if item["action"] == "login")
        self.assertEqual(sign_in["activity_group"], "authentication")

    def test_development_static_assets_are_not_cached(self):
        response = self.client.get("/static/css/app.css")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["Cache-Control"], "no-store")

    def test_create_admin_cli_bootstraps_first_manager(self):
        handle, bootstrap_db = tempfile.mkstemp(suffix=".db", dir=self.tempdir.name)
        os.close(handle)
        old_database = app_module.app.config["DATABASE"]
        old_database_url = app_module.app.config["DATABASE_URL"]
        app_module.app.config.update(DATABASE=bootstrap_db, DATABASE_URL=None)
        try:
            with patch.dict(os.environ, {
                "PCMS_DEMO_MODE": "0",
                "SUPABASE_URL": "",
                "SUPABASE_ANON_KEY": "",
                "SUPABASE_SERVICE_ROLE_KEY": "",
            }):
                result = app_module.app.test_cli_runner().invoke(
                    args=["create-admin"],
                    input=(
                        "manager@example.test\n"
                        "Initial Manager\n"
                        "correct-horse-battery-123\n"
                        "correct-horse-battery-123\n"
                    ),
                )
            self.assertEqual(result.exit_code, 0, result.output)
            self.assertIn("Operations Manager account created", result.output)
            with app_module.app.app_context():
                user = app_module.query(
                    "SELECT email,role FROM users WHERE email=?",
                    ("manager@example.test",),
                    one=True,
                )
                self.assertEqual(user["role"], "OPERATIONS MANAGER")
                app_module.get_db().close()
                del app_module.g._database
        finally:
            app_module.app.config.update(DATABASE=old_database, DATABASE_URL=old_database_url)
            if os.path.exists(bootstrap_db):
                os.remove(bootstrap_db)

    def test_link_supabase_auth_user_as_first_manager(self):
        handle, bootstrap_db = tempfile.mkstemp(suffix=".db", dir=self.tempdir.name)
        os.close(handle)
        old_database = app_module.app.config["DATABASE"]
        old_database_url = app_module.app.config["DATABASE_URL"]
        app_module.app.config.update(DATABASE=bootstrap_db, DATABASE_URL=None)
        auth_user = {
            "id": "00000000-0000-0000-0000-000000000123",
            "email": "dynatosadmin@local.com",
        }
        try:
            with patch.dict(os.environ, {
                "PCMS_DEMO_MODE": "0",
                "SUPABASE_URL": "https://project.supabase.co",
                "SUPABASE_SERVICE_ROLE_KEY": "test-service-role-key",
            }), patch.object(app_module, "supabase_find_user_by_email", return_value=auth_user):
                result = app_module.app.test_cli_runner().invoke(
                    args=["link-supabase-user"],
                    input="dynatosadmin@local.com\nDynatos Admin\nOPERATIONS MANAGER\n",
                )
                self.assertEqual(result.exit_code, 0, result.output)
                self.assertIn("Linked Supabase Auth user", result.output)
                linked_again = app_module.app.test_cli_runner().invoke(
                    args=["link-supabase-user"],
                    input="dynatosadmin@local.com\nDynatos Admin\nOPERATIONS MANAGER\n",
                )
                self.assertEqual(linked_again.exit_code, 0, linked_again.output)
            with app_module.app.app_context():
                user = app_module.query(
                    "SELECT email,role,auth_user_id FROM users WHERE email=?",
                    ("dynatosadmin@local.com",),
                    one=True,
                )
                self.assertEqual(user["role"], "OPERATIONS MANAGER")
                self.assertEqual(str(user["auth_user_id"]), auth_user["id"])
                self.assertEqual(
                    app_module.query(
                        "SELECT COUNT(*) amount FROM users WHERE email=?",
                        ("dynatosadmin@local.com",),
                        one=True,
                    )["amount"],
                    1,
                )
                app_module.get_db().close()
                del app_module.g._database
        finally:
            app_module.app.config.update(DATABASE=old_database, DATABASE_URL=old_database_url)
            if os.path.exists(bootstrap_db):
                os.remove(bootstrap_db)

    def test_supabase_user_lookup_uses_server_role_and_matches_email(self):
        auth_user = {
            "id": "00000000-0000-0000-0000-000000000123",
            "email": "dynatosadmin@local.com",
        }
        response = BytesIO(json.dumps({"users": [auth_user]}).encode("utf-8"))
        with patch.dict(os.environ, {
            "SUPABASE_URL": "https://project.supabase.co",
            "SUPABASE_SERVICE_ROLE_KEY": "test-service-role-key",
        }), patch.object(app_module, "urlopen", return_value=response) as mocked_urlopen:
            found = app_module.supabase_find_user_by_email("DYNATOSADMIN@LOCAL.COM")
        self.assertEqual(found, auth_user)
        request = mocked_urlopen.call_args.args[0]
        self.assertEqual(request.get_header("Authorization"), "Bearer test-service-role-key")
        self.assertIn("/auth/v1/admin/users?", request.full_url)

    def test_postgres_reference_schema_covers_all_app_tables_and_rls(self):
        root = os.path.dirname(__file__)
        with open(os.path.join(root, "app.py"), encoding="utf-8") as app_file:
            app_source = app_file.read()
        with open(os.path.join(root, "schema.sql"), encoding="utf-8") as schema_file:
            schema = schema_file.read()
        app_tables = set(re.findall(r"CREATE TABLE IF NOT EXISTS\s+(\w+)", app_source, re.IGNORECASE))
        schema_tables = set(re.findall(r"CREATE TABLE IF NOT EXISTS\s+(\w+)", schema, re.IGNORECASE))
        rls_tables = set(re.findall(r"ALTER TABLE\s+(\w+)\s+ENABLE ROW LEVEL SECURITY", schema, re.IGNORECASE))
        policy_tables = set(re.findall(r"CREATE POLICY\s+\w+\s+ON\s+(\w+)", schema, re.IGNORECASE))
        self.assertEqual(app_tables, schema_tables)
        self.assertTrue(schema_tables.issubset(rls_tables))
        self.assertTrue(schema_tables.issubset(policy_tables))
        self.assertIn("CREATE SCHEMA IF NOT EXISTS pcms;", schema)
        self.assertIn("SET search_path TO pcms, public, extensions;", schema)

    def test_production_requires_postgres_demo_off_and_secure_cookies(self):
        root = os.path.dirname(__file__)
        base_env = os.environ.copy()
        for key in (
            "DATABASE_URL", "SUPABASE_DB_URL", "PCMS_DEMO_MODE", "COOKIE_SECURE",
            "TRUSTED_HOSTS", "DATABASE_SSLMODE", "UPLOAD_FOLDER", "PUBLIC_BASE_URL",
        ):
            base_env.pop(key, None)
        base_env.update(
            APP_ENV="production",
            SECRET_KEY="production-config-test-secret-long-enough-123456789",
            PYTHON_DOTENV_DISABLED="1",
            TRUSTED_HOSTS="pcms.example.test",
            DATABASE_SSLMODE="require",
            PUBLIC_BASE_URL="https://pcms.example.test",
            UPLOAD_FOLDER=root,
        )

        def import_app(overrides):
            env = base_env.copy()
            env.update(overrides)
            return subprocess.run(
                [sys.executable, "-c", "import app"],
                cwd=root,
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )

        missing_database = import_app({"PCMS_DEMO_MODE": "0"})
        self.assertNotEqual(missing_database.returncode, 0)
        self.assertIn("DATABASE_URL", missing_database.stderr)
        demo_enabled_by_default = import_app({"DATABASE_URL": "postgresql://test"})
        self.assertNotEqual(demo_enabled_by_default.returncode, 0)
        self.assertIn("PCMS_DEMO_MODE=0", demo_enabled_by_default.stderr)
        insecure_cookie = import_app({
            "DATABASE_URL": "postgresql://test",
            "PCMS_DEMO_MODE": "0",
            "COOKIE_SECURE": "0",
        })
        self.assertNotEqual(insecure_cookie.returncode, 0)
        self.assertIn("COOKIE_SECURE=1", insecure_cookie.stderr)
        valid = import_app({"DATABASE_URL": "postgresql://test", "PCMS_DEMO_MODE": "0"})
        self.assertEqual(valid.returncode, 0, valid.stderr)
        wildcard_host = import_app({
            "DATABASE_URL": "postgresql://test",
            "PCMS_DEMO_MODE": "0",
            "TRUSTED_HOSTS": "*",
        })
        self.assertNotEqual(wildcard_host.returncode, 0)
        malformed_public_url = import_app({
            "DATABASE_URL": "postgresql://test",
            "PCMS_DEMO_MODE": "0",
            "PUBLIC_BASE_URL": "https://",
        })
        self.assertNotEqual(malformed_public_url.returncode, 0)

    def test_voucher_review_approval_release_posts_once(self):
        self.login()
        voucher_id = self.create_voucher()
        self.approve_voucher(voucher_id)
        released = self.post_json(f"/api/vouchers/{voucher_id}/release", {"received_by": "Test Receiver"})
        self.assertEqual(released.status_code, 200, released.get_json())
        self.assertEqual(released.get_json()["current_balance"], "49874.50")
        duplicate = self.post_json(f"/api/vouchers/{voucher_id}/release", {"received_by": "Test Receiver"})
        self.assertEqual(duplicate.status_code, 400)
        ledger = self.get_row("SELECT COUNT(*) amount FROM cash_ledger WHERE reference_type='cash_voucher' AND reference_id=?", (voucher_id,))
        self.assertEqual(ledger["amount"], 1)

    def test_notifications_follow_requests_approvals_declines_and_adjustments(self):
        self.login()
        voucher_id = self.create_voucher()
        self.assertEqual(self.post_json(f"/api/vouchers/{voucher_id}/submit").status_code, 200)
        cashier_inbox = self.client.get("/api/notifications").get_json()
        self.assertEqual(cashier_inbox["notifications"], [])

        self.login("accountant@dynatos.local", "accountant123")
        accountant_inbox = self.client.get("/api/notifications").get_json()
        review_notice = next(
            item for item in accountant_inbox["notifications"]
            if item["entity_type"] == "cash_voucher" and str(item["entity_id"]) == str(voucher_id)
        )
        self.assertEqual(review_notice["category"], "request")
        self.assertGreaterEqual(accountant_inbox["unread_count"], 1)
        count_response = self.client.get("/api/notifications/unread-count").get_json()
        self.assertEqual(count_response["latest_unread_id"], review_notice["id"])
        self.assertEqual(self.post_json(
            f"/api/notifications/{review_notice['id']}/read"
        ).status_code, 200)
        self.assertEqual(self.client.get("/api/notifications/unread-count").get_json()["unread_count"], 0)
        self.assertEqual(self.post_json(
            f"/api/vouchers/{voucher_id}/review", {"remarks": "Checked"}
        ).status_code, 200)

        self.login("manager@dynatos.local", "manager123")
        manager_inbox = self.client.get("/api/notifications").get_json()
        approval_notice = next(
            item for item in manager_inbox["notifications"]
            if item["entity_type"] == "cash_voucher" and str(item["entity_id"]) == str(voucher_id)
        )
        self.assertIn("ready for approval", approval_notice["title"].lower())
        self.assertEqual(self.post_json(
            f"/api/vouchers/{voucher_id}/approve", {"amount_approved": "125.50"}
        ).status_code, 200)

        self.login()
        requester_inbox = self.client.get("/api/notifications").get_json()
        approved_notice = next(
            item for item in requester_inbox["notifications"]
            if item["entity_type"] == "cash_voucher" and item["category"] == "approval"
        )
        self.assertIn("approved", approved_notice["title"].lower())
        self.assertEqual(self.post_json(
            f"/api/vouchers/{voucher_id}/release", {"received_by": "Test recipient"}
        ).status_code, 200)
        adjustment = self.post_json(f"/api/vouchers/{voucher_id}/adjustments", {
            "proposed_amount": "100.00", "reason": "Corrected receipt total",
        })
        self.assertEqual(adjustment.status_code, 201, adjustment.get_json())
        adjustment_id = adjustment.get_json()["adjustment"]["id"]

        self.login("manager@dynatos.local", "manager123")
        manager_inbox = self.client.get("/api/notifications").get_json()
        self.assertTrue(any(
            item["entity_type"] == "voucher_adjustment"
            and str(item["entity_id"]) == str(adjustment_id)
            and item["category"] == "adjustment"
            for item in manager_inbox["notifications"]
        ))
        self.assertEqual(self.post_json(
            f"/api/adjustments/{adjustment_id}/decline", {"remarks": "Original amount is correct"}
        ).status_code, 200)

        self.login()
        requester_inbox = self.client.get("/api/notifications").get_json()
        decline_notice = next(
            item for item in requester_inbox["notifications"]
            if item["entity_type"] == "voucher_adjustment"
            and str(item["entity_id"]) == str(adjustment_id)
        )
        self.assertEqual(decline_notice["category"], "decline")
        self.login("accountant@dynatos.local", "accountant123")
        self.assertEqual(self.post_json(
            f"/api/notifications/{decline_notice['id']}/read"
        ).status_code, 404)
        self.assertEqual(self.post_json("/api/notifications/mark-all-read").status_code, 200)
        self.assertEqual(self.client.get("/api/notifications/unread-count").get_json()["unread_count"], 0)

    def test_adjusted_approved_voucher_can_be_released(self):
        self.login()
        voucher_id = self.create_voucher()
        self.approve_voucher(voucher_id)
        requested = self.post_json(f"/api/vouchers/{voucher_id}/adjustments", {
            "proposed_amount": "100.00",
            "reason": "Supplier discount confirmed",
        })
        self.assertEqual(requested.status_code, 201, requested.get_json())
        adjustment_id = requested.get_json()["adjustment"]["id"]
        self.login("manager@dynatos.local", "manager123")
        approved = self.post_json(f"/api/adjustments/{adjustment_id}/approve", {
            "remarks": "Supporting quote reviewed",
        })
        self.assertEqual(approved.status_code, 200, approved.get_json())
        self.login()
        released = self.post_json(f"/api/vouchers/{voucher_id}/release", {"received_by": "Test Receiver"})
        self.assertEqual(released.status_code, 200, released.get_json())
        self.assertEqual(released.get_json()["current_balance"], "49900.00")

    def test_accountant_cannot_review_own_voucher(self):
        self.login("accountant@dynatos.local", "accountant123")
        voucher_id = self.create_voucher()
        submitted = self.post_json(f"/api/vouchers/{voucher_id}/submit")
        self.assertEqual(submitted.status_code, 200, submitted.get_json())
        reviewed = self.post_json(f"/api/vouchers/{voucher_id}/review", {"remarks": "Self-review attempt"})
        self.assertEqual(reviewed.status_code, 403, reviewed.get_json())

    def test_invalid_monetary_input_returns_client_error(self):
        self.login()
        category = self.get_row("SELECT id FROM expense_categories ORDER BY id LIMIT 1")
        response = self.post_json("/api/vouchers", {
            "fund_id": 1,
            "transaction_date": date.today().isoformat(),
            "requestor": "Requestor",
            "department": "Operations",
            "payee": "Supplier",
            "category_id": category["id"],
            "particulars": "Input validation",
            "amount_requested": "not-a-number",
        })
        self.assertEqual(response.status_code, 400)
        self.assertIn("decimal", response.get_json()["error"])

    def test_manager_can_reverse_latest_disbursement_once(self):
        self.login()
        voucher_id = self.create_voucher(amount="125.50")
        self.approve_voucher(voucher_id)
        released = self.post_json(f"/api/vouchers/{voucher_id}/release", {"received_by": "Test Receiver"})
        self.assertEqual(released.status_code, 200, released.get_json())
        ledger_id = self.get_row(
            "SELECT id FROM cash_ledger WHERE reference_type='cash_voucher' AND reference_id=?",
            (voucher_id,),
        )["id"]
        self.login("manager@dynatos.local", "manager123")
        reversal = self.post_json(f"/api/ledger/{ledger_id}/reverse", {
            "reason": "Payment issued in error",
        })
        self.assertEqual(reversal.status_code, 200, reversal.get_json())
        self.assertEqual(reversal.get_json()["current_balance"], "50000.00")
        self.assertEqual(self.get_row("SELECT status FROM cash_vouchers WHERE id=?", (voucher_id,))["status"], "Voided")
        duplicate = self.post_json(f"/api/ledger/{ledger_id}/reverse", {
            "reason": "Duplicate reversal attempt",
        })
        self.assertEqual(duplicate.status_code, 409)

    def test_cashier_cannot_approve_or_access_unassigned_fund(self):
        self.login()
        self.assertEqual(self.post_json("/api/vouchers/1/approve", {"amount_approved": "1"}).status_code, 403)
        manager = self.login("manager@dynatos.local", "manager123")
        self.assertEqual(manager.status_code, 200)
        cashier = self.post_json("/api/users", {
            "email": "cashier2@example.local",
            "password": "long-test-password",
            "full_name": "Secondary Cashier",
            "role": "CASHIER",
        })
        self.assertEqual(cashier.status_code, 201, cashier.get_json())
        user_id = cashier.get_json()["user"]["id"]
        center = self.get_row("SELECT id FROM business_centers LIMIT 1")
        fund = self.post_json("/api/funds", {
            "fund_code": "PCF-002",
            "fund_name": "Secondary Office Fund",
            "business_center_id": center["id"],
            "assigned_cashier_id": user_id,
            "authorized_amount": "3000.00",
        })
        self.assertEqual(fund.status_code, 201, fund.get_json())
        self.login()
        foreign_voucher = self.post_json("/api/vouchers", {
            "fund_id": fund.get_json()["fund"]["id"],
            "transaction_date": date.today().isoformat(),
            "requestor": "Unauthorized",
            "department": "Ops",
            "payee": "Supplier",
            "category_id": self.get_row("SELECT id FROM expense_categories LIMIT 1")["id"],
            "particulars": "Access test",
            "amount_requested": "10",
        })
        self.assertEqual(foreign_voucher.status_code, 403)
        self.assertEqual(self.client.get("/api/funds").status_code, 200)
        self.assertEqual(len(self.client.get("/api/funds").get_json()["funds"]), 1)
        self.login("manager@dynatos.local", "manager123")
        primary_cashier = self.get_row("SELECT id FROM users WHERE email='cashier@dynatos.local'")
        assigned = self.post_json(f"/api/users/{primary_cashier['id']}/funds", {
            "fund_id": fund.get_json()["fund"]["id"],
        })
        self.assertEqual(assigned.status_code, 200, assigned.get_json())
        self.login()
        funds = self.client.get("/api/funds").get_json()["funds"]
        self.assertEqual(len(funds), 2)
        assigned_voucher = self.create_voucher(amount="10.00", fund_id=fund.get_json()["fund"]["id"])
        listed = self.client.get("/api/vouchers").get_json()["vouchers"]
        self.assertIn(assigned_voucher, [voucher["id"] for voucher in listed])
        advance = self.post_json("/api/cash-advances", {
            "fund_id": fund.get_json()["fund"]["id"],
            "requestor": "Assigned Cashier",
            "department": "Operations",
            "purpose": "Fund assignment acceptance test",
            "amount_requested": "25.00",
        })
        self.assertEqual(advance.status_code, 201, advance.get_json())
        listed_advances = self.client.get("/api/cash-advances").get_json()["advances"]
        self.assertIn(advance.get_json()["advance"]["id"], [item["id"] for item in listed_advances])
        self.approve_voucher(assigned_voucher, amount="10.00")
        released = self.post_json(f"/api/vouchers/{assigned_voucher}/release", {"received_by": "Assigned Cashier"})
        self.assertEqual(released.status_code, 200, released.get_json())
        replenishment = self.post_json("/api/replenishments", {
            "fund_id": fund.get_json()["fund"]["id"],
            "requested_amount": "25.00",
            "source_type": "OTHERS",
            "source_particulars": "Transfer from central cash",
        })
        self.assertEqual(replenishment.status_code, 201, replenishment.get_json())

    def upload_replenishment_document(self, replenishment_id):
        return self.client.post(
            f"/api/replenishments/{replenishment_id}/documents",
            data={"files": (BytesIO(b"%PDF-1.4 supporting evidence"), "source.pdf")},
            content_type="multipart/form-data",
            headers={"X-CSRF-Token": self.csrf_token or ""},
        )

    def test_replenishment_receipt_posts_only_after_independent_validation(self):
        self.login()
        request = self.post_json("/api/replenishments", {
            "fund_id": 1,
            "requested_amount": "125.50",
            "source_type": "CHECK",
            "source_particulars": "Central cash replenishment",
            "source_reference": "CHK-001",
            "source_date": date.today().isoformat(),
        })
        self.assertEqual(request.status_code, 201, request.get_json())
        replenishment_id = request.get_json()["replenishment"]["id"]
        self.assertEqual(self.post_json(f"/api/replenishments/{replenishment_id}/submit").status_code, 400)
        uploaded = self.upload_replenishment_document(replenishment_id)
        self.assertEqual(uploaded.status_code, 201, uploaded.get_json())
        self.assertEqual(self.post_json(f"/api/replenishments/{replenishment_id}/submit").status_code, 200)
        self.login("accountant@dynatos.local", "accountant123")
        self.assertEqual(self.post_json(f"/api/replenishments/{replenishment_id}/review").status_code, 403)
        self.login("manager@dynatos.local", "manager123")
        approval = self.post_json(f"/api/replenishments/{replenishment_id}/approve", {
            "approved_amount": "100.00", "remarks": "Reduced to available funding",
        })
        self.assertEqual(approval.status_code, 200, approval.get_json())
        self.login()
        received = self.post_json(f"/api/replenishments/{replenishment_id}/receive", {
            "received_amount": "90.00", "payment_reference": "PAY-TEST",
        })
        self.assertEqual(received.status_code, 200, received.get_json())
        self.assertNotIn("current_balance", received.get_json())
        self.login("accountant@dynatos.local", "accountant123")
        no_checks = self.post_json(f"/api/replenishments/{replenishment_id}/validate")
        self.assertEqual(no_checks.status_code, 400)
        posted = self.post_json(f"/api/replenishments/{replenishment_id}/validate", {
            "checks": {
                "source_verified": True,
                "receipt_verified": True,
                "documents_verified": True,
            },
            "remarks": "Supporting source and receipt verified",
        })
        self.assertEqual(posted.status_code, 200, posted.get_json())
        self.assertEqual(posted.get_json()["current_balance"], "50090.00")
        self.assertEqual(self.post_json(f"/api/replenishments/{replenishment_id}/receive", {
            "received_amount": "125.50",
        }).status_code, 403)
        self.assertEqual(self.get_row(
            "SELECT COUNT(*) count FROM cash_ledger WHERE transaction_type='Replenishment Received'"
        )["count"], 1)

    def test_replenishment_document_storage_failure_returns_actionable_error(self):
        self.login()
        request = self.post_json("/api/replenishments", {
            "fund_id": 1,
            "requested_amount": "25.00",
            "source_type": "CHECK",
            "source_particulars": "Storage failure test",
            "source_reference": "CHECK-STORAGE-TEST",
            "source_date": date.today().isoformat(),
        })
        self.assertEqual(request.status_code, 201, request.get_json())
        replenishment_id = request.get_json()["replenishment"]["id"]
        with patch.object(
            app_module,
            "save_private_document",
            side_effect=RuntimeError("Private storage bucket was not found"),
        ):
            uploaded = self.upload_replenishment_document(replenishment_id)
        self.assertEqual(uploaded.status_code, 503)
        self.assertEqual(uploaded.get_json()["error"], "Private storage bucket was not found")
        self.assertIsNone(self.get_row(
            "SELECT id FROM documents WHERE replenishment_id=?",
            (replenishment_id,),
        ))

    def test_supabase_storage_error_includes_safe_server_detail(self):
        response = HTTPError(
            "https://storage.example.test/object",
            400,
            "Bad Request",
            {},
            BytesIO(b'{"message":"Bucket not found"}'),
        )
        with patch.dict(os.environ, {
            "SUPABASE_URL": "https://storage.example.test",
            "SUPABASE_SERVICE_ROLE_KEY": "test-key",
            "SUPABASE_STORAGE_BUCKET": "pcms-private",
        }), patch.object(app_module, "urlopen", side_effect=response):
            with self.assertRaisesRegex(RuntimeError, "Bucket not found"):
                app_module.supabase_storage_upload(
                    "Replenishments/2026/test/document.pdf",
                    b"%PDF-1.4 test",
                    "application/pdf",
                )

    def test_management_initiated_replenishment_has_distinct_authorization_and_validation(self):
        self.login("manager@dynatos.local", "manager123")
        created = self.post_json("/api/replenishments", {
            "fund_id": 1,
            "requested_amount": "80.00",
            "source_type": "OTHERS",
            "source_particulars": "Management-directed replenishment",
        })
        self.assertEqual(created.status_code, 201, created.get_json())
        replenishment_id = created.get_json()["replenishment"]["id"]
        row = self.get_row("SELECT * FROM petty_cash_replenishments WHERE id=?", (replenishment_id,))
        self.assertEqual(row["initiation_type"], "MANAGEMENT_INITIATED")
        self.assertEqual(row["initiated_by"], row["prepared_by"])
        self.assertEqual(row["management_initiated"], 1)
        self.assertEqual(self.post_json(f"/api/replenishments/{replenishment_id}/authorize").status_code, 400)
        self.assertEqual(self.upload_replenishment_document(replenishment_id).status_code, 201)
        authorized = self.post_json(f"/api/replenishments/{replenishment_id}/authorize", {
            "approved_amount": "80.00", "remarks": "Authorized by management",
        })
        self.assertEqual(authorized.status_code, 200, authorized.get_json())
        self.assertEqual(self.get_row(
            "SELECT COUNT(*) count FROM cash_ledger WHERE transaction_type='Replenishment Received'"
        )["count"], 0)
        self.login()
        received = self.post_json(f"/api/replenishments/{replenishment_id}/receive", {
            "received_amount": "80.00", "payment_reference": "MGMT-RECEIPT",
        })
        self.assertEqual(received.status_code, 200, received.get_json())
        slip = self.client.get(f"/api/replenishments/{replenishment_id}/slip.pdf")
        self.assertEqual(slip.status_code, 200)
        self.assertEqual(slip.mimetype, "application/pdf")
        self.login("accountant@dynatos.local", "accountant123")
        posted = self.post_json(f"/api/replenishments/{replenishment_id}/validate", {
            "checks": {
                "source_verified": True,
                "receipt_verified": True,
                "documents_verified": True,
            },
        })
        self.assertEqual(posted.status_code, 200, posted.get_json())
        self.assertEqual(self.get_row(
            "SELECT COUNT(*) count FROM replenishment_approvals WHERE replenishment_id=? AND action='Management Authorized'",
            (replenishment_id,),
        )["count"], 1)

    def test_accountant_initiator_cannot_self_validate(self):
        self.login("accountant@dynatos.local", "accountant123")
        created = self.post_json("/api/replenishments", {
            "fund_id": 1,
            "requested_amount": "45.00",
            "source_type": "FORECOURT",
            "source_particulars": "Forecourt reconciliation",
            "source_reference": "ADJ-45",
            "source_date": date.today().isoformat(),
        })
        self.assertEqual(created.status_code, 201, created.get_json())
        replenishment_id = created.get_json()["replenishment"]["id"]
        self.assertEqual(self.upload_replenishment_document(replenishment_id).status_code, 201)
        self.assertEqual(self.post_json(f"/api/replenishments/{replenishment_id}/submit").status_code, 200)
        self.login("manager@dynatos.local", "manager123")
        self.assertEqual(self.post_json(f"/api/replenishments/{replenishment_id}/approve").status_code, 200)
        self.login()
        self.assertEqual(self.post_json(f"/api/replenishments/{replenishment_id}/receive", {
            "received_amount": "45.00",
        }).status_code, 200)
        self.login("accountant@dynatos.local", "accountant123")
        response = self.post_json(f"/api/replenishments/{replenishment_id}/validate", {
            "checks": {
                "source_verified": True,
                "receipt_verified": True,
                "documents_verified": True,
            },
        })
        self.assertEqual(response.status_code, 403)
        self.assertEqual(self.get_row(
            "SELECT status FROM petty_cash_replenishments WHERE id=?", (replenishment_id,)
        )["status"], "Pending Validation")

    def test_manager_monitoring_filters_and_declines_without_posting(self):
        self.login()
        created = self.post_json("/api/replenishments", {
            "fund_id": 1,
            "requested_amount": "30.00",
            "source_type": "C-STORE",
            "source_particulars": "Store cash adjustment",
            "source_reference": "STORE-30",
            "source_date": date.today().isoformat(),
        })
        self.assertEqual(created.status_code, 201, created.get_json())
        replenishment_id = created.get_json()["replenishment"]["id"]
        self.assertEqual(self.upload_replenishment_document(replenishment_id).status_code, 201)
        self.assertEqual(self.post_json(f"/api/replenishments/{replenishment_id}/submit").status_code, 200)
        cashier_id = self.get_row("SELECT id FROM users WHERE email='cashier@dynatos.local'")["id"]
        center_id = self.get_row(
            "SELECT business_center_id FROM petty_cash_funds WHERE id=1"
        )["business_center_id"]
        initiation_date = self.get_row(
            "SELECT initiation_date FROM petty_cash_replenishments WHERE id=?",
            (replenishment_id,),
        )["initiation_date"][:10]
        self.login("manager@dynatos.local", "manager123")
        denied = self.post_json(f"/api/replenishments/{replenishment_id}/decline", {
            "remarks": "Source does not reconcile",
        })
        self.assertEqual(denied.status_code, 200, denied.get_json())
        monitoring = self.client.get(
            f"/api/replenishments/monitoring?initiator={cashier_id}"
            f"&business_center_id={center_id}&start={initiation_date}"
            f"&end={initiation_date}&status=Declined"
        )
        self.assertEqual(monitoring.status_code, 200, monitoring.get_json())
        result = monitoring.get_json()
        self.assertEqual(result["summary"]["cashier_initiated"], 1)
        self.assertEqual(result["summary"]["declined"], 1)
        self.assertEqual(result["summary"]["posted"], 0)
        self.assertEqual([item["id"] for item in result["replenishments"]], [replenishment_id])
        self.assertEqual(self.get_row(
            "SELECT COUNT(*) count FROM cash_ledger WHERE transaction_type='Replenishment Received'"
        )["count"], 0)

    def test_manager_can_request_documents_and_return_for_correction(self):
        self.login()
        created = self.post_json("/api/replenishments", {
            "fund_id": 1,
            "requested_amount": "35.00",
            "source_type": "OTHERS",
            "source_particulars": "Cash transfer reconciliation",
        })
        self.assertEqual(created.status_code, 201, created.get_json())
        replenishment_id = created.get_json()["replenishment"]["id"]
        self.assertEqual(self.upload_replenishment_document(replenishment_id).status_code, 201)
        self.assertEqual(self.post_json(f"/api/replenishments/{replenishment_id}/submit").status_code, 200)

        self.login("manager@dynatos.local", "manager123")
        requested = self.post_json(f"/api/replenishments/{replenishment_id}/request-documents", {
            "remarks": "Attach the signed bank advice",
        })
        self.assertEqual(requested.status_code, 200, requested.get_json())
        self.assertEqual(self.get_row(
            "SELECT status FROM petty_cash_replenishments WHERE id=?", (replenishment_id,)
        )["status"], "Returned")

        self.login()
        self.assertEqual(self.upload_replenishment_document(replenishment_id).status_code, 201)
        self.assertEqual(self.post_json(f"/api/replenishments/{replenishment_id}/submit").status_code, 200)
        self.login("manager@dynatos.local", "manager123")
        returned = self.post_json(f"/api/replenishments/{replenishment_id}/return", {
            "remarks": "Correct the source particulars",
        })
        self.assertEqual(returned.status_code, 200, returned.get_json())
        history = self.client.get(f"/api/replenishments/{replenishment_id}/history").get_json()["history"]
        actions = [item["action"] for item in history]
        self.assertIn("Additional Documents Requested", actions)
        self.assertIn("Returned", actions)

    def test_voucher_print_and_accountant_signed_copy_upload(self):
        self.login()
        voucher_id = self.create_voucher()
        printed = self.client.get(f"/api/vouchers/{voucher_id}/print")
        self.assertEqual(printed.status_code, 200)
        self.assertEqual(printed.mimetype, "application/pdf")
        self.assertIn("inline", printed.headers["Content-Disposition"])
        self.assertTrue(printed.data.startswith(b"%PDF-"))
        printed.close()

        before_release = self.client.post(
            f"/api/vouchers/{voucher_id}/documents",
            data={
                "category": "Signed Voucher",
                "files": (BytesIO(b"%PDF-1.4\npremature signed voucher"), "signed.pdf"),
            },
            headers={"X-CSRF-Token": self.csrf_token},
            content_type="multipart/form-data",
        )
        self.assertEqual(before_release.status_code, 400, before_release.get_json())

        self.approve_voucher(voucher_id)
        released = self.post_json(f"/api/vouchers/{voucher_id}/release", {"received_by": "Receiver"})
        self.assertEqual(released.status_code, 200, released.get_json())
        self.login("manager@dynatos.local", "manager123")
        manager_upload = self.client.post(
            f"/api/vouchers/{voucher_id}/documents",
            data={
                "category": "Signed Voucher",
                "files": (BytesIO(b"%PDF-1.4\nsigned voucher"), "signed.pdf"),
            },
            headers={"X-CSRF-Token": self.csrf_token},
            content_type="multipart/form-data",
        )
        self.assertEqual(manager_upload.status_code, 403, manager_upload.get_json())
        self.login("accountant@dynatos.local", "accountant123")
        uploaded = self.client.post(
            f"/api/vouchers/{voucher_id}/documents",
            data={
                "category": "Signed Voucher",
                "files": (BytesIO(b"%PDF-1.4\nsigned by receiver"), "signed.pdf"),
            },
            headers={"X-CSRF-Token": self.csrf_token},
            content_type="multipart/form-data",
        )
        self.assertEqual(uploaded.status_code, 201, uploaded.get_json())
        document = self.get_row(
            "SELECT category,uploaded_by,verification_status FROM documents WHERE id=?",
            (uploaded.get_json()["documents"][0]["id"],),
        )
        self.assertEqual(document["category"], "Signed Voucher")
        self.assertEqual(document["verification_status"], "Pending Verification")
        self.assertEqual(
            document["uploaded_by"],
            self.get_row("SELECT id FROM users WHERE email='accountant@dynatos.local'")["id"],
        )

    def test_document_upload_verification_and_liquidation(self):
        self.login()
        voucher_id = self.create_voucher()
        self.approve_voucher(voucher_id)
        self.post_json(f"/api/vouchers/{voucher_id}/release", {"received_by": "Receiver"})
        self.login("manager@dynatos.local", "manager123")
        center = self.get_row("SELECT business_center_id FROM petty_cash_funds WHERE id=1")
        configured = self.post_json("/api/document-requirements", {
            "transaction_type": "cash_voucher",
            "document_category": "Signed Voucher",
            "requirement": "Not Applicable",
            "business_center_id": center["business_center_id"],
        })
        self.assertEqual(configured.status_code, 201, configured.get_json())
        with app_module.app.app_context():
            self.assertEqual(
                app_module.mandatory_document_requirements(1, center["business_center_id"], "125.50"),
                ["Official Receipt"],
            )
        self.login()
        upload = self.client.post(
            f"/api/vouchers/{voucher_id}/documents",
            data={
                "category": "Signed Voucher",
                "files": (BytesIO(b"%PDF-1.4\nacceptance signed voucher"), "signed.pdf"),
            },
            headers={"X-CSRF-Token": self.csrf_token},
            content_type="multipart/form-data",
        )
        self.assertEqual(upload.status_code, 201, upload.get_json())
        signed_document_id = upload.get_json()["documents"][0]["id"]
        receipt_upload = self.client.post(
            f"/api/vouchers/{voucher_id}/documents",
            data={
                "category": "Official Receipt",
                "files": (BytesIO(b"%PDF-1.4\nacceptance official receipt"), "receipt.pdf"),
            },
            headers={"X-CSRF-Token": self.csrf_token},
            content_type="multipart/form-data",
        )
        self.assertEqual(receipt_upload.status_code, 201, receipt_upload.get_json())
        receipt_document_id = receipt_upload.get_json()["documents"][0]["id"]
        second_signed_upload = self.client.post(
            f"/api/vouchers/{voucher_id}/documents",
            data={
                "category": "Signed Voucher",
                "files": (BytesIO(b"%PDF-1.4\nrevised signed voucher"), "signed.pdf"),
            },
            headers={"X-CSRF-Token": self.csrf_token},
            content_type="multipart/form-data",
        )
        self.assertEqual(second_signed_upload.status_code, 201, second_signed_upload.get_json())
        second_signed_id = second_signed_upload.get_json()["documents"][0]["id"]
        original_path = self.get_row("SELECT storage_path FROM documents WHERE id=?", (signed_document_id,))["storage_path"]
        revised_path = self.get_row("SELECT storage_path FROM documents WHERE id=?", (second_signed_id,))["storage_path"]
        self.assertNotEqual(original_path, revised_path)
        original_download = self.client.get(f"/api/documents/{signed_document_id}/download")
        revised_download = self.client.get(f"/api/documents/{second_signed_id}/download")
        self.assertEqual(original_download.data, b"%PDF-1.4\nacceptance signed voucher")
        self.assertEqual(revised_download.data, b"%PDF-1.4\nrevised signed voucher")
        original_download.close()
        revised_download.close()
        self.assertEqual(self.post_json(f"/api/documents/{signed_document_id}/verify", {
            "status": "Verified",
            "checks": {key: True for key in ("voucher_number", "payee", "amount", "signatures", "readability", "receipt")},
        }).status_code, 403)
        self.login("accountant@dynatos.local", "accountant123")
        checks = {key: True for key in ("voucher_number", "payee", "amount", "signatures", "readability", "receipt")}
        verified = self.post_json(f"/api/documents/{signed_document_id}/verify", {
            "status": "Verified",
            "checks": checks,
        })
        self.assertEqual(verified.status_code, 200, verified.get_json())
        verified_receipt = self.post_json(f"/api/documents/{receipt_document_id}/verify", {
            "status": "Verified", "checks": checks,
        })
        self.assertEqual(verified_receipt.status_code, 200, verified_receipt.get_json())
        self.login()
        liquidation = self.post_json("/api/liquidations", {
            "fund_id": 1,
            "period_start": date.today().isoformat(),
            "period_end": date.today().isoformat(),
            "actual_cash_count": "49874.50",
            "variance_explanation": "Measured during acceptance test",
        })
        self.assertEqual(liquidation.status_code, 201, liquidation.get_json())
        liquidation_id = liquidation.get_json()["liquidation"]["id"]
        self.login("manager@dynatos.local", "manager123")
        validation = self.post_json(f"/api/liquidations/{liquidation_id}/validate")
        self.assertEqual(validation.status_code, 200, validation.get_json())
        pdf = self.client.get(f"/api/reports/liquidations/{liquidation_id}.pdf")
        self.assertEqual(pdf.status_code, 200)
        self.assertTrue(pdf.data.startswith(b"%PDF"))

    def test_cash_advance_separation_and_reconciliation(self):
        self.login()
        request = self.post_json("/api/cash-advances", {
            "fund_id": 1,
            "requestor": "Employee A",
            "department": "Operations",
            "purpose": "Local delivery",
            "amount_requested": "500.00",
        })
        self.assertEqual(request.status_code, 201, request.get_json())
        advance_id = request.get_json()["advance"]["id"]
        self.login("manager@dynatos.local", "manager123")
        self.assertEqual(self.post_json(f"/api/cash-advances/{advance_id}/approve").status_code, 200)
        self.login()
        self.assertEqual(self.post_json(f"/api/cash-advances/{advance_id}/release", {"received_by": "Employee A"}).status_code, 200)
        self.assertEqual(self.post_json(f"/api/cash-advances/{advance_id}/liquidations", {
            "expense_amount": "400.00", "receipts_submitted": True, "remarks": "Receipts attached",
        }).status_code, 201)
        self.login("accountant@dynatos.local", "accountant123")
        pending = self.get_row("SELECT id FROM cash_advance_liquidations WHERE advance_id=?", (advance_id,))
        self.assertEqual(self.post_json(f"/api/cash-advance-liquidations/{pending['id']}/verify").status_code, 200)
        advances = self.client.get("/api/cash-advances").get_json()["advances"]
        self.assertEqual(advances[0]["outstanding_balance"], "100.00")
        self.login()
        self.assertEqual(self.post_json(f"/api/cash-advances/{advance_id}/returns", {"amount": "100.00"}).status_code, 200)
        self.assertEqual(self.post_json(f"/api/cash-advances/{advance_id}/returns", {"amount": "0.01"}).status_code, 400)
        self.login("accountant@dynatos.local", "accountant123")
        reconciliation = self.post_json("/api/reconciliations", {
            "fund_id": 1,
            "period_start": date.today().isoformat(),
            "period_end": date.today().isoformat(),
            "actual_cash_count": "49500.00",
            "accounting_policy": "cash_on_hand",
            "variance_explanation": "Acceptance test variance",
        })
        self.assertEqual(reconciliation.status_code, 201, reconciliation.get_json())

    def test_cash_advance_accepts_more_liquidation_while_verification_is_pending(self):
        self.login()
        created = self.post_json("/api/cash-advances", {
            "fund_id": 1,
            "requestor": "Employee B",
            "department": "Operations",
            "purpose": "Local delivery",
            "amount_requested": "500.00",
        })
        self.assertEqual(created.status_code, 201, created.get_json())
        advance_id = created.get_json()["advance"]["id"]
        self.login("manager@dynatos.local", "manager123")
        self.assertEqual(self.post_json(f"/api/cash-advances/{advance_id}/approve").status_code, 200)
        self.login()
        self.assertEqual(
            self.post_json(f"/api/cash-advances/{advance_id}/release", {"received_by": "Employee B"}).status_code,
            200,
        )
        first = self.post_json(f"/api/cash-advances/{advance_id}/liquidations", {
            "expense_amount": "200.00", "receipts_submitted": True, "remarks": "First receipts",
        })
        self.assertEqual(first.status_code, 201, first.get_json())
        advances = self.client.get("/api/cash-advances").get_json()["advances"]
        self.assertEqual(advances[0]["outstanding_balance"], "300.00")
        second = self.post_json(f"/api/cash-advances/{advance_id}/liquidations", {
            "expense_amount": "200.00", "receipts_submitted": True, "remarks": "Additional receipts",
        })
        self.assertEqual(second.status_code, 201, second.get_json())
        advances = self.client.get("/api/cash-advances").get_json()["advances"]
        self.assertEqual(advances[0]["outstanding_balance"], "100.00")
        over_balance = self.post_json(f"/api/cash-advances/{advance_id}/liquidations", {
            "expense_amount": "101.00", "receipts_submitted": True, "remarks": "Exceeds remaining balance",
        })
        self.assertEqual(over_balance.status_code, 400, over_balance.get_json())
        self.assertIn("100.00", over_balance.get_json()["error"])

    def test_cash_advance_manager_can_adjust_or_decline_with_audit_and_notifications(self):
        self.login()
        adjusted_request = self.post_json("/api/cash-advances", {
            "fund_id": 1,
            "requestor": "Employee B",
            "department": "Operations",
            "purpose": "Delivery supplies",
            "amount_requested": "500.00",
        })
        self.assertEqual(adjusted_request.status_code, 201, adjusted_request.get_json())
        adjusted_id = adjusted_request.get_json()["advance"]["id"]

        self.login("manager@dynatos.local", "manager123")
        missing_adjustment_reason = self.post_json(
            f"/api/cash-advances/{adjusted_id}/approve",
            {"amount_approved": "350.00", "decision": "adjust"},
        )
        self.assertEqual(missing_adjustment_reason.status_code, 400)
        adjusted = self.post_json(f"/api/cash-advances/{adjusted_id}/approve", {
            "amount_approved": "350.00",
            "decision": "adjust",
            "remarks": "Reduced to match the approved expense estimate",
        })
        self.assertEqual(adjusted.status_code, 200, adjusted.get_json())
        adjusted_row = self.get_row("SELECT * FROM cash_advances WHERE id=?", (adjusted_id,))
        self.assertEqual(adjusted_row["status"], "Approved")
        self.assertEqual(adjusted_row["amount_approved"], "350.00")
        adjustment_audit = self.get_row(
            """SELECT action,after_data FROM audit_logs
            WHERE entity_type='cash_advance' AND entity_id=? ORDER BY id DESC LIMIT 1""",
            (str(adjusted_id),),
        )
        self.assertEqual(adjustment_audit["action"], "adjust_approval")
        self.assertIn("Reduced to match", adjustment_audit["after_data"])

        self.login()
        adjusted_notice = self.client.get("/api/notifications").get_json()["notifications"]
        self.assertTrue(any(
            item["entity_type"] == "cash_advance"
            and str(item["entity_id"]) == str(adjusted_id)
            and item["title"] == "Cash advance adjusted and approved"
            for item in adjusted_notice
        ))

        declined_request = self.post_json("/api/cash-advances", {
            "fund_id": 1,
            "requestor": "Employee C",
            "department": "Operations",
            "purpose": "Travel advance",
            "amount_requested": "200.00",
        })
        self.assertEqual(declined_request.status_code, 201, declined_request.get_json())
        declined_id = declined_request.get_json()["advance"]["id"]
        self.login("manager@dynatos.local", "manager123")
        missing_decline_reason = self.post_json(f"/api/cash-advances/{declined_id}/decline")
        self.assertEqual(missing_decline_reason.status_code, 400)
        declined = self.post_json(f"/api/cash-advances/{declined_id}/decline", {
            "remarks": "Purpose is outside the current advance policy",
        })
        self.assertEqual(declined.status_code, 200, declined.get_json())
        self.assertEqual(
            self.get_row("SELECT status FROM cash_advances WHERE id=?", (declined_id,))["status"],
            "Declined",
        )
        self.login()
        declined_notice = self.client.get("/api/notifications").get_json()["notifications"]
        self.assertTrue(any(
            item["entity_type"] == "cash_advance"
            and str(item["entity_id"]) == str(declined_id)
            and item["category"] == "decline"
            for item in declined_notice
        ))

    def test_reports_and_denied_access(self):
        self.login()
        voucher_id = self.create_voucher()
        self.assertEqual(self.client.get("/api/reports/voucher_register.xlsx").status_code, 403)
        self.login("accountant@dynatos.local", "accountant123")
        excel = self.client.get("/api/reports/voucher_register.xlsx")
        pdf = self.client.get("/api/reports/voucher_register.pdf")
        self.assertEqual(excel.status_code, 200)
        self.assertEqual(pdf.status_code, 200)
        self.assertTrue(excel.data.startswith(b"PK"))
        self.assertTrue(pdf.data.startswith(b"%PDF"))
        for report_type in app_module.REPORT_DEFINITIONS:
            with self.subTest(report=report_type):
                xlsx_response = self.client.get(f"/api/reports/{report_type}.xlsx")
                pdf_response = self.client.get(f"/api/reports/{report_type}.pdf")
                self.assertEqual(xlsx_response.status_code, 200, xlsx_response.get_json(silent=True))
                self.assertEqual(pdf_response.status_code, 200, pdf_response.get_json(silent=True))
        self.assertEqual(self.client.get("/api/audit").status_code, 200)


@unittest.skipUnless(os.getenv("PCMS_TEST_DATABASE_URL"), "set PCMS_TEST_DATABASE_URL to run PostgreSQL acceptance tests")
class PostgresAcceptanceTests(PCMSAcceptanceTests):
    def setUp(self):
        import psycopg

        schema_path = os.path.join(os.path.dirname(__file__), "schema.sql")
        with open(schema_path, encoding="utf-8") as schema_file:
            schema_tables = set(re.findall(
                r"CREATE TABLE IF NOT EXISTS\s+(\w+)",
                schema_file.read(),
                re.IGNORECASE,
            ))
        database_url = os.environ["PCMS_TEST_DATABASE_URL"]
        with psycopg.connect(
            database_url,
            autocommit=True,
            options="-c search_path=pcms,public,extensions",
        ) as connection:
            existing = {
                row[0]
                for row in connection.execute(
                    "SELECT tablename FROM pg_tables WHERE schemaname=current_schema()"
                )
            }
            missing = schema_tables - existing
            if missing:
                self.fail(f"PostgreSQL schema is incomplete; missing tables: {', '.join(sorted(missing))}")
            tables = sorted(schema_tables & existing)
            quoted_tables = ", ".join(f'pcms."{table}"' for table in tables)
            connection.execute(f"TRUNCATE TABLE {quoted_tables} RESTART IDENTITY CASCADE")
        self.database_url = database_url
        super().setUp()


if __name__ == "__main__":
    unittest.main()
