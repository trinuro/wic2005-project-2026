import asyncio
import json
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock

from fastapi.testclient import TestClient

from api import create_app
from change_pipeline import (
    ApplyResult,
    Change,
    ChangePlan,
    VerificationResult,
)


class ApiTests(unittest.TestCase):
    def setUp(self):
        self.pipeline = Mock()
        self.pipeline.network = Mock()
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

        def pipeline_factory(*args, **kwargs):
            return self.pipeline

        self.client_context = TestClient(
            create_app(pipeline_factory=pipeline_factory)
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
                / "openapi.json"
            ).read_text(encoding="utf-8")
        )
        self.assertEqual(checked_in_schema, schema)

    def test_synchronous_network_lifecycle_runs_off_event_loop(self):
        pipeline = Mock()
        pipeline.network.shutdown.side_effect = lambda: worker_threads.append(
            threading.get_ident()
        )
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
        with TestClient(create_app(pipeline_factory=pipeline_factory)) as client:
            response = client.get("/verification")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(set(worker_threads)), 1)
        self.assertNotEqual(worker_threads[0], caller_thread)


if __name__ == "__main__":
    unittest.main()
