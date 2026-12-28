import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from docker.errors import NotFound
from fastapi.testclient import TestClient

from api import create_app
from api_auth import make_account
from change_pipeline import ApplyResult, ChangePlan, VerificationResult
from telemetry import Logs, NetworkTelemetry, record_canary, record_canary_health, record_canary_rollback


class TelemetryTests(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.logs = Logs(self.directory)
        self.addCleanup(self.logs.close)
        self.collector = NetworkTelemetry(self.logs)
        self.switch = SimpleNamespace(name="S1", exec_run=Mock(side_effect=self.execute))
        self.network = SimpleNamespace(config={
            "docker_containers": [self.switch],
            "teras:underlay": {"devices": [{"name": "S1", "dpid": "of:0000000000000001"}]},
            "teras:connections": {"h2s_detailed": [{"switch": "S1", "switch_port": "v1"}]},
        })
        self.down = False
        self.rx = 20

    def execute(self, cmd):
        if "show" in cmd:
            config = "PORT_DOWN" if self.down else "0"
            return 0, (f"dpid:0000000000000001\n 1(v1): addr:aa:bb:cc:dd:ee:ff\n"
                       f" config: {config}\n state: LIVE\n").encode()
        if "dump-ports" in cmd:
            return 0, f"port 1: rx pkts={self.rx}, bytes=100\n tx pkts=3, bytes=32".encode()
        self.fail(f"Unexpected switch write: {cmd}")

    def rows(self, stream):
        return [json.loads(s) for s in (self.directory / f"{stream}.log").read_text().splitlines()]

    def test_read_only_state_transitions_and_rates(self):
        with patch("telemetry.monotonic", side_effect=[1, 6, 11, 16, 21]):
            self.collector.collect(self.network)
            self.rx = 45
            self.down = True
            for _ in range(3):
                self.collector.collect(self.network)
            self.down = False
            self.rx = 1
            self.collector.collect(self.network)
        ports = [s for s in self.rows("network") if s["kind"] == "port"]
        self.assertNotIn("rx_pps", ports[0])
        self.assertEqual(ports[1]["rx_pps"], 5)
        self.assertNotIn("rx_pps", ports[-1])
        self.assertEqual([s["state"] for s in self.rows("events")], ["DOWN", "UP"])

    def test_offline_switch_does_not_turn_missing_data_into_down_ports(self):
        self.switch.exec_run.side_effect = NotFound("gone")
        self.collector.collect(self.network)
        switch, port, summary = self.rows("network")
        self.assertEqual(switch["state"], "OFFLINE")
        self.assertEqual(port["state"], "UNKNOWN")
        self.assertEqual((summary["failed"], summary["unknown"]), (0, 1))

    def test_new_topology_resets_rates(self):
        self.collector.collect(self.network)
        self.network.config["docker_containers"] = [self.switch]
        self.collector.collect(self.network)
        self.assertNotIn("rx_pps", self.rows("network")[-2])

    def test_repair_only_when_enabled_and_restored_only_after_confirmation(self):
        collector = NetworkTelemetry(self.logs, True)

        def repair(cmd):
            if "mod-port" in cmd:
                return 0, b""
            return self.execute(cmd)

        self.switch.exec_run.side_effect = repair
        with patch("monitoring.monotonic", side_effect=[1, 3, 3]):
            collector.collect(self.network)
            self.down = True
            collector.collect(self.network)
            collector.collect(self.network)
            self.down = False
            collector.collect(self.network)
        repairs = [s["result"] for s in self.rows("events") if s["kind"] == "repair"]
        self.assertEqual(repairs, ["requested", "restored"])

    def test_failed_repair_command_is_logged(self):
        collector = NetworkTelemetry(self.logs, True)
        self.switch.exec_run.side_effect = lambda cmd: (
            (1, b"rejected") if "mod-port" in cmd else self.execute(cmd)
        )
        with patch("monitoring.monotonic", side_effect=[1, 3, 3]):
            collector.collect(self.network)
            self.down = True
            collector.collect(self.network)
            collector.collect(self.network)
        self.assertEqual(self.rows("events")[-1]["result"], "failed")

    def client(self, path):
        self.enterContext(patch.dict(os.environ, {"TERAS_LOG_DIR": str(path), "TERAS_AUTO_REPAIR": "false"}))
        self.pipeline = Mock()
        self.pipeline.intent = {}
        self.pipeline.network.config = {"docker_containers": [], "teras:underlay": {"devices": []}}
        self.pipeline.plan.return_value = ChangePlan([])
        self.pipeline.apply.return_value = ApplyResult([])
        self.pipeline.verify.return_value = VerificationResult(matches=False)
        self.audit = Path(self.enterContext(tempfile.TemporaryDirectory())) / "audit.log"
        app = create_app(
            pipeline_factory=lambda *a, **kw: self.pipeline,
            accounts={
                "admin": make_account("admin", "admin", "admin-test-token"),
                "reader": make_account("reader", "read", "reader-test-token"),
            },
            audit_log=str(self.audit),
        )
        return TestClient(app, headers={"Authorization": "Bearer admin-test-token"})

    def test_telemetry_preserves_access_control(self):
        with self.client(self.directory) as client:
            del client.headers["Authorization"]
            self.assertEqual(client.get("/health").status_code, 200)
            self.assertEqual(client.post("/plans").status_code, 401)
            client.headers["Authorization"] = "Bearer reader-test-token"
            self.assertEqual(client.get("/verification").status_code, 200)
            self.assertEqual(client.post("/plans").status_code, 403)
            self.assertEqual(client.get("/audit").status_code, 403)
        self.pipeline.plan.assert_not_called()
        rows = self.rows("api")
        self.assertEqual([row["status"] for row in rows], [200, 401, 200, 403, 403])
        self.assertNotIn("reader-test-token", str(rows))
        self.assertNotIn("reader-test-token", self.audit.read_text())

    def test_requests_are_sanitized_and_apply_drift_is_distinct(self):
        with self.client(self.directory) as client:
            plan = client.post("/plans").json()["plan_id"]
            path = f"/plans/{plan}/apply?secret=sensitive"
            self.assertEqual(client.post(path, json={"approved": False}).status_code, 403)
            self.assertEqual(client.post(path, json={"approved": True}).status_code, 200)
            self.assertEqual(client.get("/verification").status_code, 200)
        self.pipeline.network.shutdown.assert_called_once()
        rows = self.rows("api")
        audit = [json.loads(line) for line in self.audit.read_text().splitlines()]
        self.assertEqual(audit[2]["detail"], {"approved": True, "applied": 0, "verified": False})
        self.assertNotIn("admin-test-token", str(rows))
        self.assertNotIn("sensitive", str(rows))
        self.assertNotIn(plan, str(rows))
        self.assertEqual([s.get("outcome") for s in rows], [None, "rejected", "drift", None])
        self.assertFalse(rows[-1]["matches"])
        self.assertEqual(self.rows("network")[0]["online"], 0)

    def test_logging_setup_failure_does_not_stop_api(self):
        path = self.directory / "file"
        path.touch()
        with self.assertLogs("telemetry", level="ERROR"), self.client(path) as client:
            self.assertEqual(client.get("/health").status_code, 200)

    def test_verify_exception_does_not_hide_successful_apply(self):
        with self.client(self.directory) as client:
            plan = client.post("/plans").json()["plan_id"]
            self.pipeline.verify.side_effect = RuntimeError("verification unavailable")
            with self.assertRaisesRegex(RuntimeError, "verification unavailable"):
                client.post(f"/plans/{plan}/apply", json={"approved": True})
        record = self.rows("api")[-1]
        self.assertEqual((record["status"], record["outcome"]), (500, "verification_error"))

    def test_disabled_by_default(self):
        with self.client("") as client:
            self.assertEqual(client.get("/health").status_code, 200)
        self.assertEqual(list(self.directory.iterdir()), [])

    def test_canary_events_and_health_are_written_to_existing_telemetry_streams(self):
        record_canary(self.logs, {
            "kind": "canary", "time": "ignored", "host": "csnet-PC1", "peer": "csnet-PC2",
            "tenant": "csnet", "state": "degraded", "guard_blocked": True,
        })
        record_canary_health(self.logs, {"hosts": {
            "csnet-PC1": {"host": "csnet-PC1", "peer": "csnet-PC2", "tenant": "csnet",
                           "state": "healthy", "failures": 0},
        }})
        record_canary_rollback(self.logs, {"attempted": True, "succeeded": True})
        events = self.rows("events")
        self.assertEqual([row["kind"] for row in events], ["canary", "canary_rollback"])
        self.assertEqual(events[0]["host"], "csnet-PC1")
        self.assertEqual(events[0]["value"], 0)
        self.assertTrue(events[0]["guard_blocked"])
        self.assertEqual(events[1]["value"], 1)
        health = self.rows("network")[0]
        self.assertEqual((health["kind"], health["host"], health["value"]), ("canary_health", "csnet-PC1", 1))

    def test_api_canary_alert_is_also_sent_to_telemetry(self):
        with self.client(self.directory) as client:
            event = {
                "kind": "canary", "time": "ignored", "host": "csnet-PC1",
                "peer": "csnet-PC2", "tenant": "csnet", "previous": "healthy",
                "state": "degraded", "error": "timeout", "guard_blocked": True,
            }
            with patch("builtins.print"):
                client.app.state.canary.alert(event)
            client.app.state.canary.sample({"hosts": {
                "csnet-PC1": {"host": "csnet-PC1", "peer": "csnet-PC2",
                              "tenant": "csnet", "state": "degraded", "failures": 2},
            }})
        events = [row for row in self.rows("events") if row["kind"] == "canary"]
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["host"], "csnet-PC1")
        health = [row for row in self.rows("network") if row["kind"] == "canary_health"]
        self.assertEqual(health[0]["value"], 0)
        self.assertIn("canary", self.audit.read_text())

    def test_api_rollback_is_also_sent_to_telemetry(self):
        from change_pipeline import Change

        with self.client(self.directory) as client:
            state = client.app.state
            state.intent_versions["new"] = {"path": "new", "intent": {"new": True}}
            state.active_intent_id = "new"
            state.network_built = True
            state.canary.check = Mock(side_effect=[
                {"state": "healthy"}, {"state": "degraded"}, {"state": "healthy"},
            ])
            self.pipeline.verify.return_value = VerificationResult(matches=True)
            self.pipeline.plan.side_effect = [ChangePlan([Change("create", "x", None, {})]), ChangePlan()]
            plan = client.post("/plans").json()["plan_id"]
            response = client.post(f"/plans/{plan}/apply", json={"approved": True})
            self.assertEqual(response.status_code, 503)
        events = [row for row in self.rows("events") if row["kind"] == "canary_rollback"]
        self.assertEqual(len(events), 1)
        self.assertTrue(events[0]["succeeded"])

    def test_network_dashboard_has_canary_health_alerts_and_rollback(self):
        root = Path(__file__).resolve().parents[1]
        dashboard = json.loads((root / "observability/grafana/dashboards/teras-network.json").read_text())
        panels = {panel["title"]: panel for panel in dashboard["panels"]}
        self.assertIn("kind=\"canary_health\"", panels["Live canary health"]["targets"][0]["expr"])
        self.assertIn("kind=\"canary\"", panels["Canary alerts"]["targets"][0]["expr"])
        self.assertIn("kind=\"canary_rollback\"", panels["Canary rollback outcomes"]["targets"][0]["expr"])
        alloy = (root / "observability/config.alloy").read_text()
        self.assertIn('host = "host"', alloy)
        self.assertIn('tenant = "tenant"', alloy)
