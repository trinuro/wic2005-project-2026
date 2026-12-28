import asyncio
import json
import threading
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from fastapi.testclient import TestClient

from api import create_app
from api_auth import make_account
from change_pipeline import (
    ApplyResult,
    Change,
    ChangePlan,
    VerificationResult,
)


ADMIN_TOKEN = "admin-test-token"
READER_TOKEN = "reader-test-token"


def test_accounts():
    return {
        "admin": make_account("admin", "admin", ADMIN_TOKEN),
        "reader": make_account("reader", "read", READER_TOKEN),
    }


class ApiTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tempdir.cleanup)
        self.pipeline = Mock()
        self.pipeline.network = Mock()
        self.pipeline.intent = {
            "teras:underlay": {"devices": []},
            "teras:tenants": [],
            "teras:connections": {
                "switch-to-switch": [],
                "host-to-switch": [],
            },
            "teras:acls": [],
            "docker_containers": ["internal-runtime-object"],
        }
        self.pipeline.plan.return_value = ChangePlan(
            [
                Change(
                    "create",
                    "container:S1",
                    None,
                    {"kind": "bridge", "name": "S1"},
                )
            ]
        )
        self.pipeline.apply.return_value = ApplyResult(
            [
                Change(
                    "create",
                    "container:S1",
                    None,
                    {"kind": "bridge", "name": "S1"},
                )
            ]
        )
        self.pipeline.verify.return_value = VerificationResult(matches=True)
        self.pipeline.network.export_running_config.return_value = {
            "teras:underlay": {
                "devices": [
                    {
                        "name": "S1",
                        "type": "bridge",
                        "interfaces": [
                            {
                                "name": "v0-S1",
                                "ipv4_address": "10.0.0.129/30",
                                "mac": "02:00:00:00:00:01",
                            }
                        ],
                    }
                ]
            },
            "teras:tenants": [
                {
                    "name": "tenant",
                    "hosts": [
                        {
                            "name": "PC1",
                            "ipv4_address": "10.16.0.1/24",
                        }
                    ],
                }
            ],
            "teras:connections": {
                "switch-to-switch": [{"src": "S1", "dst": "S2"}],
                "host-to-switch": [{"src": "PC1", "dst": "S1"}],
            },
            "teras:acls": [
                {
                    "name": "block-one",
                    "src": "PC1",
                    "dst": "PC2",
                    "action": "block",
                }
            ],
        }

        def pipeline_factory(*args, **kwargs):
            return self.pipeline

        self.client_context = TestClient(
            create_app(
                pipeline_factory=pipeline_factory,
                intent_directory=self.tempdir.name,
                accounts=test_accounts(),
                audit_log=str(Path(self.tempdir.name) / "audit.log"),
            ),
            headers={"Authorization": f"Bearer {ADMIN_TOKEN}"},
        )
        self.client = self.client_context.__enter__()
        self.addCleanup(self.client_context.__exit__, None, None, None)

    def test_create_and_fetch_plan(self):
        response = self.client.post("/plans")
        self.assertEqual(response.status_code, 201)
        plan = response.json()
        self.assertFalse(plan["no_changes"])
        self.assertEqual(plan["changes"][0]["resource"], "container:S1")

        fetched = self.client.get(f"/plans/{plan['plan_id']}")
        self.assertEqual(fetched.status_code, 200)
        self.assertEqual(fetched.json(), plan)

    def test_apply_requires_explicit_approval(self):
        plan_id = self.client.post("/plans").json()["plan_id"]

        response = self.client.post(
            f"/plans/{plan_id}/apply",
            json={"approved": False},
        )

        self.assertEqual(response.status_code, 403)
        self.pipeline.apply.assert_not_called()

    def test_approved_plan_applies_and_verifies(self):
        plan_id = self.client.post("/plans").json()["plan_id"]

        response = self.client.post(
            f"/plans/{plan_id}/apply",
            json={"approved": True},
        )

        self.assertEqual(response.status_code, 200)
        result = response.json()
        self.assertEqual(len(result["applied"]), 1)
        self.assertTrue(result["verification"]["matches"])
        self.pipeline.apply.assert_called_once()
        self.pipeline.verify.assert_called_once()

        repeated = self.client.post(
            f"/plans/{plan_id}/apply",
            json={"approved": True},
        )
        self.assertEqual(repeated.status_code, 404)

    def test_stale_plan_returns_conflict_without_apply(self):
        from change_pipeline import StalePlanError

        self.pipeline.apply.side_effect = StalePlanError("Plan is stale")
        plan_id = self.client.post("/plans").json()["plan_id"]

        response = self.client.post(
            f"/plans/{plan_id}/apply",
            json={"approved": True},
        )

        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["detail"], "Plan is stale")

    def test_verification_endpoint_returns_drift_details(self):
        self.pipeline.verify.return_value = VerificationResult(
            matches=False,
            differences=[
                Mock(
                    resource="vxlan:csnet:S1",
                    expected={"up": True},
                    actual={"up": False},
                )
            ],
        )

        response = self.client.get("/verification")

        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.json()["matches"])
        self.assertEqual(
            response.json()["differences"][0]["resource"],
            "vxlan:csnet:S1",
        )

    def test_running_config_read_endpoints(self):
        self.assertEqual(self.client.get("/config").status_code, 200)
        self.assertEqual(
            self.client.get("/config/devices").json()[0]["name"],
            "S1",
        )
        self.assertEqual(
            self.client.get("/config/devices/S1").json()["type"],
            "bridge",
        )
        self.assertEqual(
            self.client.get("/config/devices/S1/interfaces").json()[0]["name"],
            "v0-S1",
        )
        self.assertEqual(
            self.client.get("/config/devices/S1/endpoints").json()[0]["name"],
            "v0-S1",
        )
        self.assertEqual(
            self.client.get("/config/tenants").json()[0]["name"],
            "tenant",
        )
        self.assertEqual(
            self.client.get("/config/tenants/tenant").json()["name"],
            "tenant",
        )
        self.assertEqual(
            self.client.get("/config/tenants/tenant/hosts").json()[0]["name"],
            "PC1",
        )
        self.assertEqual(
            self.client.get("/config/tenants/tenant/hosts/PC1").json()["name"],
            "PC1",
        )
        self.assertEqual(
            self.client.get("/config/connections").json()["host-to-switch"][0]["src"],
            "PC1",
        )
        self.assertEqual(
            self.client.get("/config/acls").json()[0]["name"],
            "block-one",
        )

    def test_running_config_read_endpoints_return_404_for_missing_items(self):
        self.assertEqual(
            self.client.get("/config/devices/missing").status_code,
            404,
        )
        self.assertEqual(
            self.client.get("/config/tenants/missing/hosts").status_code,
            404,
        )
        self.assertEqual(
            self.client.get("/config/tenants/tenant/hosts/missing").status_code,
            404,
        )

    def test_openapi_documents_change_workflow(self):
        schema = self.client.get("/openapi.json").json()

        self.assertIn("/plans", schema["paths"])
        self.assertIn("/plans/{plan_id}/apply", schema["paths"])
        self.assertIn("/verification", schema["paths"])
        checked_in_schema = json.loads(
            (
                Path(__file__).resolve().parents[1]
                / "docs"
                / "evidence"
                / "c4"
                / "openapi.json"
            ).read_text(encoding="utf-8")
        )
        self.assertEqual(checked_in_schema, schema)

    def test_create_intent_version_preserves_original(self):
        intent = {
            **{
                key: value
                for key, value in self.pipeline.intent.items()
                if key != "docker_containers"
            },
            "teras:underlay": {
                "ipv4_address": "10.0.0.0/8",
                "ipv6_address": "2001:db8::/48",
                "devices": [{"name": "S1", "type": "bridge"}],
            },
        }

        with patch("api.read_config", return_value=intent):
            response = self.client.post("/intents", json={"intent": intent})

        self.assertEqual(response.status_code, 201)
        version = response.json()
        self.assertTrue(version["changed"])
        self.assertEqual(version["intent"], intent)
        self.assertTrue(Path(version["path"]).exists())
        self.assertEqual(
            self.client.get("/intents").json()[0]["intent_id"],
            "current",
        )
        self.assertNotIn(
            "docker_containers",
            self.client.get("/intents").json()[0]["intent"],
        )

    def test_create_same_intent_version_is_a_no_op(self):
        intent = {
            **{
                key: value
                for key, value in self.pipeline.intent.items()
                if key != "docker_containers"
            },
            "teras:underlay": {
                "ipv4_address": "10.0.0.0/8",
                "ipv6_address": "2001:db8::/48",
                "devices": [{"name": "S1", "type": "bridge"}],
            },
        }

        with patch("api.read_config", return_value=intent):
            first = self.client.post("/intents", json={"intent": intent})
            second = self.client.post("/intents", json={"intent": intent})

        self.assertEqual(first.status_code, 201)
        self.assertEqual(second.status_code, 200)
        self.assertTrue(first.json()["changed"])
        self.assertFalse(second.json()["changed"])
        self.assertEqual(first.json()["intent_id"], second.json()["intent_id"])
        self.assertEqual(len(list(Path(self.tempdir.name).glob("*.yaml"))), 1)

    def test_delete_acl_creates_new_intent_and_plan(self):
        intent = {
            **self.pipeline.intent,
            "teras:acls": [
                {
                    "name": "block-one",
                    "src": "PC1",
                    "dst": "PC2",
                    "action": "block",
                }
            ],
        }
        self.pipeline.intent = intent
        self.client.app.state.intent_versions["current"]["intent"] = intent

        with patch("api.read_config", return_value=intent):
            response = self.client.delete("/acls/block-one")

        self.assertEqual(response.status_code, 200)
        result = response.json()
        self.assertTrue(result["changed"])
        self.assertEqual(result["intent"]["intent"]["teras:acls"], [])
        self.assertEqual(result["plan"]["changes"][0]["resource"], "container:S1")
        self.pipeline.replace_intent.assert_called_once()

    def test_add_same_acl_is_a_no_op(self):
        intent = {
            **self.pipeline.intent,
            "teras:acls": [
                {
                    "name": "block-one",
                    "src": "PC1",
                    "dst": "PC2",
                    "action": "block",
                }
            ],
        }
        self.pipeline.intent = intent
        self.pipeline.plan.return_value = ChangePlan()
        self.client.app.state.intent_versions["current"]["intent"] = intent

        response = self.client.post(
            "/acls",
            json={
                "name": "block-one",
                "src": "PC1",
                "dst": "PC2",
                "action": "block",
            },
        )

        self.assertEqual(response.status_code, 200)
        result = response.json()
        self.assertFalse(result["changed"])
        self.assertTrue(result["plan"]["no_changes"])
        self.pipeline.replace_intent.assert_not_called()

        apply_response = self.client.post(
            f"/plans/{result['plan']['plan_id']}/apply",
            json={"approved": True},
        )
        self.assertEqual(apply_response.status_code, 200)
        self.assertEqual(apply_response.json()["applied"], [])
        self.pipeline.apply.assert_not_called()

    def test_add_same_acl_name_with_different_details_is_conflict(self):
        intent = {
            **self.pipeline.intent,
            "teras:acls": [
                {
                    "name": "block-one",
                    "src": "PC1",
                    "dst": "PC2",
                    "action": "block",
                }
            ],
        }
        self.pipeline.intent = intent
        self.client.app.state.intent_versions["current"]["intent"] = intent

        response = self.client.post(
            "/acls",
            json={
                "name": "block-one",
                "src": "PC1",
                "dst": "PC3",
                "action": "block",
            },
        )

        self.assertEqual(response.status_code, 409)
        self.pipeline.replace_intent.assert_not_called()

    def test_delete_missing_acl_is_a_no_op(self):
        intent = {
            **self.pipeline.intent,
            "teras:acls": [],
        }
        self.pipeline.intent = intent
        self.pipeline.plan.return_value = ChangePlan()
        self.client.app.state.intent_versions["current"]["intent"] = intent

        response = self.client.delete("/acls/missing")

        self.assertEqual(response.status_code, 200)
        result = response.json()
        self.assertFalse(result["changed"])
        self.assertTrue(result["plan"]["no_changes"])
        self.pipeline.replace_intent.assert_not_called()

    def test_intent_rejects_cross_tenant_acl(self):
        intent = {
            **self.pipeline.intent,
            "teras:tenants": [
                {
                    "name": "one",
                    "hosts": [{"name": "PC1"}],
                },
                {
                    "name": "two",
                    "hosts": [{"name": "PC2"}],
                },
            ],
            "teras:acls": [
                {
                    "name": "cross-tenant",
                    "src": "PC1",
                    "dst": "PC2",
                    "action": "block",
                }
            ],
        }

        with patch("api.read_config", return_value=intent):
            response = self.client.post("/intents", json={"intent": intent})

        self.assertEqual(response.status_code, 422)
        self.assertIn("same tenant", response.json()["detail"])

    def test_remove_host_creates_new_intent_and_plan(self):
        intent = {
            **self.pipeline.intent,
            "teras:tenants": [
                {
                    "name": "tenant",
                    "hosts": [
                        {"name": "PC1"},
                        {"name": "PC2"},
                    ],
                }
            ],
            "teras:connections": {
                "switch-to-switch": [],
                "host-to-switch": [
                    {"src": "PC1", "dst": "S1"},
                    {"src": "PC2", "dst": "S2"},
                ],
            },
            "teras:acls": [
                {
                    "name": "block-one",
                    "src": "PC1",
                    "dst": "PC2",
                    "action": "block",
                }
            ],
        }
        self.pipeline.intent = intent
        self.client.app.state.intent_versions["current"]["intent"] = intent

        with patch("api.read_config", return_value=intent):
            response = self.client.delete("/tenants/tenant/hosts/PC1")

        self.assertEqual(response.status_code, 200)
        result = response.json()
        self.assertTrue(result["changed"])
        updated = result["intent"]["intent"]
        self.assertEqual(
            [item["name"] for item in updated["teras:tenants"][0]["hosts"]],
            ["PC2"],
        )
        self.assertEqual(
            updated["teras:connections"]["host-to-switch"],
            [{"src": "PC2", "dst": "S2"}],
        )
        self.assertNotIn("teras:acls", updated)
        self.pipeline.replace_intent.assert_called_once()

    def test_remove_missing_host_is_a_no_op(self):
        intent = {
            **self.pipeline.intent,
            "teras:tenants": [
                {"name": "tenant", "hosts": [{"name": "PC2"}]}
            ],
        }
        self.pipeline.intent = intent
        self.pipeline.plan.return_value = ChangePlan()
        self.client.app.state.intent_versions["current"]["intent"] = intent

        response = self.client.delete("/tenants/tenant/hosts/PC1")

        self.assertEqual(response.status_code, 200)
        result = response.json()
        self.assertFalse(result["changed"])
        self.assertTrue(result["plan"]["no_changes"])
        self.pipeline.replace_intent.assert_not_called()

    def test_remove_host_from_unknown_tenant_returns_not_found(self):
        response = self.client.delete("/tenants/missing/hosts/PC1")

        self.assertEqual(response.status_code, 404)
        self.pipeline.replace_intent.assert_not_called()

    def test_synchronous_network_lifecycle_runs_off_event_loop(self):
        pipeline = Mock()
        pipeline.network.shutdown.side_effect = lambda: worker_threads.append(
            threading.get_ident()
        )
        pipeline.intent = {}
        pipeline.verify.side_effect = lambda: (
            worker_threads.append(threading.get_ident()),
            VerificationResult(matches=True),
        )[1]
        worker_threads = []

        def pipeline_factory(*args, **kwargs):
            with self.assertRaises(RuntimeError):
                asyncio.get_running_loop()
            worker_threads.append(threading.get_ident())
            return pipeline

        caller_thread = threading.get_ident()
        app = create_app(
            pipeline_factory=pipeline_factory,
            accounts=test_accounts(),
            audit_log=str(Path(self.tempdir.name) / "lifecycle-audit.log"),
        )
        with TestClient(
            app, headers={"Authorization": f"Bearer {READER_TOKEN}"}
        ) as client:
            response = client.get("/verification")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(set(worker_threads)), 1)
        self.assertNotEqual(worker_threads[0], caller_thread)


if __name__ == "__main__":
    unittest.main()
