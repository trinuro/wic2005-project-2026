import json
import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from fastapi.testclient import TestClient

from api import create_app
from api_auth import (
    AuthConfigError,
    authenticate,
    create_token_file,
    hash_token,
    load_accounts,
    make_account,
)
from change_pipeline import ApplyResult, Change, ChangePlan, VerificationResult

ADMIN_TOKEN = "admin-test-token"
READER_TOKEN = "reader-test-token"

WRITE_ENDPOINTS = [
    ("post", "/plans", None),
    ("post", "/plans/some-plan/apply", {"approved": True}),
    ("post", "/intents", {"intent": {}}),
    ("post", "/acls", {"name": "a", "src": "PC1", "dst": "PC2", "action": "block"}),
    ("delete", "/acls/a", None),
    ("post", "/tenants/tenant/hosts", {"name": "PC2", "ipv4_address": "10.0.0.2/24", "ipv6_address": "fd00::2/64", "switch": "S1"}),
    ("delete", "/tenants/tenant/hosts/PC1", None),
    ("get", "/audit", None),
    ("post", "/health/canary/check", None),
]
READ_ENDPOINTS = [
    "/auth/whoami",
    "/intents",
    "/verification",
    "/health/flood-protection",
    "/health/canary",
    "/config",
    "/config/underlay",
    "/config/devices",
    "/config/devices/S1",
    "/config/devices/S1/interfaces",
    "/config/devices/S1/endpoints",
    "/config/tenants",
    "/config/tenants/tenant",
    "/config/tenants/tenant/hosts",
    "/config/tenants/tenant/hosts/PC1",
    "/config/connections",
    "/config/acls",
]


LOGINS = """
accounts:
  admin: {role: admin, password: "admin-password"}
  reader: {role: read, password: "reader-password"}
"""


def accounts():
    return {
        "admin": make_account("admin", "admin", ADMIN_TOKEN),
        "reader": make_account("reader", "read", READER_TOKEN),
    }


def bearer(token):
    return {"Authorization": f"Bearer {token}"}


class AuthEndpointTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tempdir.cleanup)
        self.audit_path = Path(self.tempdir.name) / "logs" / "audit.log"
        self.pipeline = Mock()
        self.pipeline.intent = {"teras:acls": []}
        self.pipeline.network.flood_guard = Mock()
        self.pipeline.network.flood_guard.status.return_value = {"installed": True, "hosts": {}, "errors": {}}
        change = Change("create", "container:S1", None, {"name": "S1"})
        self.pipeline.plan.return_value = ChangePlan([change])
        self.pipeline.apply.return_value = ApplyResult([change])
        self.pipeline.verify.return_value = VerificationResult(matches=True)
        self.pipeline.network.export_running_config.return_value = {
            "teras:underlay": {
                "devices": [
                    {
                        "name": "S1",
                        "interfaces": [{"name": "v0-S1"}],
                    }
                ]
            },
            "teras:tenants": [
                {"name": "tenant", "hosts": [{"name": "PC1"}]}
            ],
            "teras:connections": {},
            "teras:acls": [],
        }

        login_file = Path(self.tempdir.name) / "logins"
        login_file.write_text(LOGINS, encoding="utf-8")
        context = TestClient(
            create_app(
                login_file=str(login_file),
                pipeline_factory=lambda *a, **k: self.pipeline,
                intent_directory=self.tempdir.name,
                accounts=accounts(),
                audit_log=str(self.audit_path),
            )
        )
        self.client = context.__enter__()
        self.addCleanup(context.__exit__, None, None, None)

    def audit_entries(self):
        lines = self.audit_path.read_text(encoding="utf-8").splitlines()
        return [json.loads(line) for line in lines]

    def test_health_is_public(self):
        self.assertEqual(self.client.get("/health").status_code, 200)

    def login(self, username, password):
        return self.client.post(
            "/auth/login", json={"username": username, "password": password}
        )

    def test_login_token_has_the_role_of_the_account(self):
        for name, role, plan_status in (("admin", "admin", 201), ("reader", "read", 403)):
            with self.subTest(name=name):
                response = self.login(name, f"{name}-password")
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.headers["cache-control"], "no-store")
                body = response.json()
                self.assertEqual((body["account"], body["role"]), (name, role))
                self.assertEqual((body["token_type"], body["expires_in"]), ("bearer", 3600))
                headers = bearer(body["access_token"])
                self.assertEqual(
                    self.client.get("/verification", headers=headers).status_code, 200
                )
                self.assertEqual(
                    self.client.post("/plans", headers=headers).status_code, plan_status
                )

    def test_bad_logins_are_rejected_alike(self):
        for name, password in (
            ("admin", "wrong"), ("admin", ""), ("nobody", ""), ("admin", "reader-password"),
        ):
            with self.subTest(name=name, password=password):
                response = self.login(name, password)
                self.assertEqual(response.status_code, 401)
                self.assertEqual(response.json(), {"detail": "Wrong username or password"})

    def test_login_token_expires(self):
        with patch("api_auth.monotonic", return_value=1000.0) as clock:
            token = self.login("admin", "admin-password").json()["access_token"]
            clock.return_value = 4599.0
            self.assertEqual(
                self.client.get("/verification", headers=bearer(token)).status_code, 200
            )
            clock.return_value = 4600.0
            self.assertEqual(
                self.client.get("/verification", headers=bearer(token)).status_code, 401
            )

    def test_login_is_audited_without_secrets(self):
        token = self.login("admin", "admin-password").json()["access_token"]
        self.login("mistyped-name", "guessed-password")
        good, bad = self.audit_entries()
        self.assertEqual((good["account"], good["outcome"]), ("admin", "allowed"))
        self.assertEqual((bad["account"], bad["reason"]), ("anonymous", "invalid login"))
        text = self.audit_path.read_text(encoding="utf-8")
        for secret in (token, "admin-password", "mistyped-name", "guessed-password"):
            self.assertNotIn(secret, text)

    def test_missing_token_is_rejected(self):
        response = self.client.get("/verification")
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.headers["www-authenticate"], "Bearer")
        self.pipeline.verify.assert_not_called()

    def test_wrong_token_is_rejected(self):
        response = self.client.get("/verification", headers=bearer("not-a-token"))
        self.assertEqual(response.status_code, 401)

    def test_non_bearer_scheme_is_rejected(self):
        response = self.client.get(
            "/verification", headers={"Authorization": f"Basic {ADMIN_TOKEN}"}
        )
        self.assertEqual(response.status_code, 401)

    def test_whoami_reports_account_and_role(self):
        admin = self.client.get("/auth/whoami", headers=bearer(ADMIN_TOKEN)).json()
        reader = self.client.get("/auth/whoami", headers=bearer(READER_TOKEN)).json()
        self.assertEqual((admin["account"], admin["role"]), ("admin", "admin"))
        self.assertEqual((reader["account"], reader["role"]), ("reader", "read"))

    def test_whoami_lists_what_each_role_can_do(self):
        def endpoints(entries):
            return {(e["method"], e["path"]) for e in entries}

        admin = self.client.get("/auth/whoami", headers=bearer(ADMIN_TOKEN)).json()
        reader = self.client.get("/auth/whoami", headers=bearer(READER_TOKEN)).json()
        self.assertEqual(admin["denied"], [])
        self.assertIn(("POST", "/plans/{plan_id}/apply"), endpoints(admin["allowed"]))
        self.assertEqual(
            endpoints(reader["allowed"]),
            {
                ("GET", "/health"),
                ("POST", "/auth/login"),
                ("GET", "/auth/whoami"),
                ("GET", "/intents"),
                ("GET", "/plans/{plan_id}"),
                ("GET", "/verification"),
                ("GET", "/health/flood-protection"),
                ("GET", "/health/canary"),
                ("GET", "/config"),
                ("GET", "/config/underlay"),
                ("GET", "/config/devices"),
                ("GET", "/config/devices/{device}"),
                ("GET", "/config/devices/{device}/interfaces"),
                ("GET", "/config/devices/{device}/endpoints"),
                ("GET", "/config/tenants"),
                ("GET", "/config/tenants/{tenant}"),
                ("GET", "/config/tenants/{tenant}/hosts"),
                ("GET", "/config/tenants/{tenant}/hosts/{host}"),
                ("GET", "/config/connections"),
                ("GET", "/config/acls"),
            },
        )
        self.assertEqual(
            endpoints(reader["denied"]),
            {
                ("POST", "/plans"),
                ("POST", "/plans/{plan_id}/apply"),
                ("POST", "/intents"),
                ("POST", "/acls"),
                ("DELETE", "/acls/{name}"),
                ("POST", "/tenants/{tenant}/hosts"),
                ("DELETE", "/tenants/{tenant}/hosts/{host}"),
                ("GET", "/audit"),
                ("POST", "/health/canary/check"),
            },
        )
        for entry in reader["denied"]:
            self.assertEqual(entry["required_roles"], ["admin"])

    def test_docs_page_has_sign_in_banner_plugin(self):
        response = self.client.get("/docs")
        self.assertEqual(response.status_code, 200)
        self.assertIn("TerasWhoAmIPlugin", response.text)
        self.assertIn("/auth/whoami", response.text)
        self.assertFalse(self.audit_path.exists() and self.audit_path.read_text())

    def test_reader_can_use_read_endpoints(self):
        for path in READ_ENDPOINTS:
            with self.subTest(path=path):
                response = self.client.get(path, headers=bearer(READER_TOKEN))
                self.assertEqual(response.status_code, 200)

    def test_reader_can_fetch_a_plan_made_by_admin(self):
        plan_id = self.client.post("/plans", headers=bearer(ADMIN_TOKEN)).json()["plan_id"]
        response = self.client.get(f"/plans/{plan_id}", headers=bearer(READER_TOKEN))
        self.assertEqual(response.status_code, 200)

    def test_reader_is_forbidden_from_every_write_endpoint(self):
        for method, path, body in WRITE_ENDPOINTS:
            with self.subTest(method=method, path=path):
                response = self.client.request(
                    method, path, json=body, headers=bearer(READER_TOKEN)
                )
                self.assertEqual(response.status_code, 403)
        self.pipeline.plan.assert_not_called()
        self.pipeline.apply.assert_not_called()
        self.pipeline.replace_intent.assert_not_called()
        self.assertEqual(list(Path(self.tempdir.name).glob("*.yaml")), [])

    def test_admin_can_plan_and_apply(self):
        plan_id = self.client.post("/plans", headers=bearer(ADMIN_TOKEN)).json()["plan_id"]
        response = self.client.post(
            f"/plans/{plan_id}/apply",
            json={"approved": True},
            headers=bearer(ADMIN_TOKEN),
        )
        self.assertEqual(response.status_code, 200)
        self.pipeline.apply.assert_called_once()

    def test_every_request_is_audited_with_outcome(self):
        self.client.get("/health")
        self.client.get("/verification")
        self.client.get("/verification", headers=bearer("wrong"))
        self.client.post("/plans", headers=bearer(READER_TOKEN))
        self.client.get("/verification", headers=bearer(READER_TOKEN))

        entries = self.audit_entries()
        summary = [
            (e["method"], e["path"], e["account"], e["status"], e["outcome"])
            for e in entries
        ]
        self.assertEqual(
            summary,
            [
                ("GET", "/health", "anonymous", 200, "public"),
                ("GET", "/verification", "anonymous", 401, "unauthenticated"),
                ("GET", "/verification", "anonymous", 401, "unauthenticated"),
                ("POST", "/plans", "reader", 403, "denied"),
                ("GET", "/verification", "reader", 200, "allowed"),
            ],
        )
        self.assertEqual(entries[1]["reason"], "missing token")
        self.assertEqual(entries[2]["reason"], "invalid token")
        for entry in entries:
            self.assertIn("time", entry)
            self.assertIn("client", entry)
            self.assertIn("duration_ms", entry)

    def test_audit_records_plan_and_apply_details(self):
        plan_id = self.client.post("/plans", headers=bearer(ADMIN_TOKEN)).json()["plan_id"]
        self.client.post(
            f"/plans/{plan_id}/apply",
            json={"approved": True},
            headers=bearer(ADMIN_TOKEN),
        )
        plan_entry, apply_entry = self.audit_entries()
        self.assertEqual(plan_entry["detail"], {"plan_id": plan_id, "changes": 1})
        self.assertEqual(apply_entry["path"], f"/plans/{plan_id}/apply")
        self.assertEqual(
            apply_entry["detail"], {"approved": True, "applied": 1, "verified": True}
        )

    def test_audit_never_contains_tokens(self):
        self.client.get("/auth/whoami", headers=bearer(ADMIN_TOKEN))
        self.client.get("/auth/whoami", headers=bearer(READER_TOKEN))
        self.client.get("/auth/whoami", headers=bearer("guessed-token-123"))
        text = self.audit_path.read_text(encoding="utf-8")
        for secret in (ADMIN_TOKEN, READER_TOKEN, "guessed-token-123"):
            self.assertNotIn(secret, text)
            self.assertNotIn(hash_token(secret), text)

    def test_audit_endpoint_returns_newest_entries_for_admin(self):
        self.client.get("/health")
        self.client.get("/verification", headers=bearer(READER_TOKEN))
        response = self.client.get("/audit?limit=2", headers=bearer(ADMIN_TOKEN))
        self.assertEqual(response.status_code, 200)
        entries = response.json()
        self.assertEqual(len(entries), 2)
        self.assertEqual(entries[-1]["account"], "reader")

    def test_audit_log_is_owner_only(self):
        self.client.get("/health")
        mode = stat.S_IMODE(os.stat(self.audit_path).st_mode)
        self.assertEqual(mode, 0o600)

    def test_openapi_declares_bearer_security(self):
        schema = self.client.get("/openapi.json").json()
        self.assertIn("HTTPBearer", schema["components"]["securitySchemes"])
        self.assertNotIn("security", schema["paths"]["/health"]["get"])
        self.assertIn("security", schema["paths"]["/plans"]["post"])
        self.assertNotIn("/docs", schema["paths"])

    def test_openapi_labels_required_role_on_every_endpoint(self):
        schema = self.client.get("/openapi.json").json()
        paths = schema["paths"]
        self.assertEqual(paths["/health"]["get"]["x-required-roles"], [])
        self.assertEqual(paths["/verification"]["get"]["x-required-roles"], ["admin", "read"])
        self.assertEqual(paths["/plans"]["post"]["x-required-roles"], ["admin"])
        self.assertTrue(
            paths["/plans"]["post"]["description"].startswith("**Required role:** Admin only.")
        )
        for methods in paths.values():
            for operation in methods.values():
                self.assertIn("x-required-roles", operation)


class StartupTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tempdir.cleanup)
        self.factory = Mock()

    def make_app(self, token_file, login_file="missing-logins.yaml"):
        return create_app(
            pipeline_factory=self.factory,
            token_file=token_file,
            login_file=login_file,
            audit_log=str(Path(self.tempdir.name) / "audit.log"),
        )

    def test_missing_token_file_stops_startup_before_network(self):
        app = self.make_app(str(Path(self.tempdir.name) / "missing.yaml"))
        with self.assertRaises(AuthConfigError):
            with TestClient(app):
                pass
        self.factory.assert_not_called()

    def test_missing_login_file_error_points_to_the_example(self):
        app = self.make_app(str(Path(self.tempdir.name) / "missing.yaml"))
        with self.assertRaisesRegex(AuthConfigError, "api-accounts.yaml.example"):
            with TestClient(app):
                pass

    def test_example_login_file_needs_passwords_before_startup(self):
        example = Path(__file__).resolve().parents[1] / "config" / "api-accounts.yaml.example"
        text = example.read_text(encoding="utf-8")
        login_file = Path(self.tempdir.name) / "logins.yaml"
        login_file.write_text(text, encoding="utf-8")
        app = self.make_app(str(Path(self.tempdir.name) / "missing.yaml"), str(login_file))
        with self.assertRaisesRegex(AuthConfigError, "needs a password"):
            with TestClient(app):
                pass
        self.factory.assert_not_called()

        login_file.write_text(
            text.replace('password: ""', 'password: "test-only"'), encoding="utf-8"
        )
        self.factory.return_value.intent = {}
        app = self.make_app(str(Path(self.tempdir.name) / "missing.yaml"), str(login_file))
        with TestClient(app) as client:
            response = client.post(
                "/auth/login", json={"username": "admin", "password": "test-only"}
            )
        self.assertEqual(response.json()["role"], "admin")

    def test_broken_login_file_stops_startup(self):
        path = Path(self.tempdir.name) / "logins.yaml"
        for text in (
            "accounts: {}",
            "accounts: {admin: {role: admin}}",
            "accounts: {admin: {role: boss, password: x}}",
            "accounts: {reader: {role: read, password: x}}",
        ):
            with self.subTest(text=text):
                path.write_text(text, encoding="utf-8")
                app = self.make_app(str(Path(self.tempdir.name) / "missing.yaml"), str(path))
                with self.assertRaises(AuthConfigError):
                    with TestClient(app):
                        pass
        self.factory.assert_not_called()

    def test_generated_token_file_starts_the_api(self):
        path = str(Path(self.tempdir.name) / "tokens.yaml")
        tokens = create_token_file(path)
        self.factory.return_value.intent = {}
        with TestClient(self.make_app(path)) as client:
            response = client.get("/auth/whoami", headers=bearer(tokens["reader"]))
        self.assertEqual(response.json()["role"], "read")


class TokenFileTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tempdir.cleanup)
        self.path = Path(self.tempdir.name) / "tokens.yaml"

    def write(self, text):
        self.path.write_text(text, encoding="utf-8")
        return str(self.path)

    def test_create_stores_only_hashes_with_owner_only_permissions(self):
        tokens = create_token_file(str(self.path))
        text = self.path.read_text(encoding="utf-8")
        self.assertEqual(set(tokens), {"admin", "reader"})
        for token in tokens.values():
            self.assertNotIn(token, text)
            self.assertIn(hash_token(token), text)
        self.assertEqual(stat.S_IMODE(os.stat(self.path).st_mode), 0o600)
        loaded = load_accounts(str(self.path))
        self.assertEqual(loaded["admin"].role, "admin")
        self.assertEqual(loaded["reader"].role, "read")

    def test_create_refuses_to_overwrite_without_force(self):
        create_token_file(str(self.path))
        with self.assertRaises(AuthConfigError):
            create_token_file(str(self.path))
        create_token_file(str(self.path), force=True)

    def test_invalid_files_are_rejected(self):
        good = "a" * 64
        cases = {
            "empty": "",
            "unknown role": f"accounts:\n  x:\n    role: root\n    token_sha256: {good}\n",
            "bad hash": "accounts:\n  x:\n    role: admin\n    token_sha256: abc\n",
            "no admin": f"accounts:\n  x:\n    role: read\n    token_sha256: {good}\n",
            "shared token": (
                f"accounts:\n  a:\n    role: admin\n    token_sha256: {good}\n"
                f"  b:\n    role: read\n    token_sha256: {good}\n"
            ),
        }
        for name, text in cases.items():
            with self.subTest(name), self.assertRaises(AuthConfigError):
                load_accounts(self.write(text))

    def test_example_file_is_valid(self):
        example = Path(__file__).resolve().parents[1] / "config" / "api-tokens.yaml.example"
        self.assertEqual(set(load_accounts(str(example))), {"admin", "reader"})

    def test_authenticate_matches_only_exact_token(self):
        found = accounts()
        self.assertEqual(authenticate(found, ADMIN_TOKEN).name, "admin")
        self.assertIsNone(authenticate(found, ADMIN_TOKEN + "x"))
        self.assertIsNone(authenticate(found, ""))


if __name__ == "__main__":
    unittest.main()
