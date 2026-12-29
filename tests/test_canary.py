import unittest
from unittest.mock import Mock

from canary import CanaryMonitor, discover_targets


def intent():
    return {
        "teras:tenants": [
            {"name": "csnet", "hosts": [
                {"name": "csnet-PC1", "ipv4_address": "10.16.0.1/24"},
                {"name": "csnet-PC2", "ipv4_address": "10.16.0.2/24"},
                {"name": "csnet-PC3", "ipv4_address": "10.16.0.3/24"},
            ]},
            {"name": "grab", "hosts": [
                {"name": "grab-PC1", "ipv4_address": "10.16.0.1/24"},
                {"name": "grab-PC2", "ipv4_address": "10.16.0.2/24"},
            ]},
        ],
        "teras:acls": [{"src": "csnet-PC1", "dst": "csnet-PC3", "action": "block"}],
    }


class CanaryTests(unittest.TestCase):
    def monitor(self, ready=True, threshold=2):
        alert = Mock()
        guard = Mock()
        guard.status.return_value = {"hosts": {"csnet-PC1": {"blocked": True, "available": True}}, "errors": {}}
        monitor = CanaryMonitor(lambda: intent(), lambda: ready, lambda: guard, alert, threshold=threshold)
        monitor._probe = Mock(return_value=(True, None))
        return monitor, alert

    def test_discovers_distinct_hosts_with_same_ip_and_avoids_acl(self):
        targets = discover_targets(intent())
        self.assertEqual([(t.host, t.peer) for t in targets], [
            ("csnet-PC1", "csnet-PC2"), ("grab-PC1", "grab-PC2"),
        ])
        self.assertEqual(targets[0].address, targets[1].address)
        changed = intent()
        changed["teras:acls"].append({"src": "csnet-PC1", "dst": "csnet-PC2", "action": "block"})
        self.assertEqual(discover_targets(changed)[0].host, "grab-PC1")

    def test_alerts_on_degradation_and_recovery_once(self):
        monitor, alert = self.monitor()
        self.assertEqual(monitor.check()["state"], "healthy")
        monitor._probe.side_effect = [(False, "timeout"), (True, None), (False, "timeout"), (True, None), (True, None), (True, None)]
        self.assertEqual(monitor.check()["state"], "checking")
        self.assertEqual(monitor.check()["state"], "degraded")
        alert.assert_called_once()
        self.assertTrue(alert.call_args.args[0]["guard_blocked"])
        self.assertEqual(monitor.check()["state"], "healthy")
        self.assertEqual(alert.call_count, 2)
        self.assertEqual(alert.call_args.args[0]["state"], "healthy")

    def test_waits_for_network_and_immediate_check_retries(self):
        monitor, alert = self.monitor(ready=False)
        self.assertEqual(monitor.check()["state"], "waiting")
        monitor._probe.assert_not_called()
        monitor.ready = lambda: True
        monitor._probe.side_effect = [(False, "timeout"), (False, "timeout"), (True, None)]
        self.assertEqual(monitor.check(immediate=True)["state"], "degraded")
        self.assertEqual(monitor._probe.call_count, 3)

    def test_falls_back_to_unblocked_peer_when_new_acl_blocks_preferred_target(self):
        current = intent()
        current["teras:acls"] = [
            {"src": "csnet-PC1", "dst": "csnet-PC3", "protocol": "tcp", "dst-port": 80, "action": "block"},
        ]
        monitor = CanaryMonitor(lambda: current, lambda: True, lambda: None, Mock(), threshold=1)
        monitor._probe = Mock(return_value=(True, None))
        self.assertEqual(monitor.check()["state"], "healthy")
        self.assertEqual(monitor.check()["hosts"]["csnet-PC1"]["peer"], "csnet-PC2")

        current["teras:acls"].append({"src": "csnet-PC1", "dst": "csnet-PC2", "action": "block"})
        result = monitor.check(immediate=True)
        self.assertEqual(result["state"], "healthy")
        self.assertEqual(result["hosts"]["csnet-PC1"]["peer"], "csnet-PC3")

    def test_omits_host_when_all_peers_are_intentionally_blocked(self):
        current = intent()
        monitor = CanaryMonitor(lambda: current, lambda: True, lambda: None, Mock(), threshold=1)
        monitor._probe = Mock(return_value=(True, None))
        self.assertEqual(monitor.check()["state"], "healthy")

        current["teras:acls"].append({"src": "grab-PC1", "dst": "grab-PC2", "protocol": "icmp", "action": "block"})
        result = monitor.check(immediate=True)
        self.assertEqual(result["state"], "healthy")
        self.assertNotIn("grab-PC1", result["hosts"])

    def test_tcp_block_acl_still_monitors_ping_target(self):
        current = intent()
        monitor = CanaryMonitor(lambda: current, lambda: True, lambda: None, Mock(), threshold=1)
        monitor._probe = Mock(return_value=(True, None))
        self.assertEqual(monitor.check()["state"], "healthy")

        current["teras:acls"].append({
            "src": "csnet-PC1", "dst": "csnet-PC2", "protocol": "tcp", "dst-port": 80, "action": "block",
        })
        monitor._probe.return_value = (False, "timeout")
        result = monitor.check(immediate=True)
        self.assertEqual(result["hosts"]["csnet-PC1"]["peer"], "csnet-PC2")
        self.assertEqual(result["hosts"]["csnet-PC1"]["state"], "degraded")


if __name__ == "__main__":
    unittest.main()
