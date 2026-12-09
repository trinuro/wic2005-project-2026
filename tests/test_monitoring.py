import unittest
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock, patch

from monitoring import VXLANMonitor


class Message(dict):
    def get_attr(self, name):
        return self.get(name)


class FakeRoute:
    def __init__(self):
        self.bridge = Message(
            index=4,
            flags=1,
            IFLA_IFNAME="br_csnet_S1",
            IFLA_LINKINFO=Message(IFLA_INFO_KIND="bridge"),
        )
        self.tunnel = Message(
            index=5,
            flags=1,
            IFLA_IFNAME="vxl_csnetS1",
            IFLA_ADDRESS="aa:bb:cc:dd:ee:ff",
            IFLA_MASTER=4,
            IFLA_LINKINFO=Message(
                IFLA_INFO_KIND="vxlan", IFLA_INFO_DATA=Message(IFLA_VXLAN_ID=100)
            ),
            IFLA_STATS64={"rx_packets": 7, "tx_packets": 9},
        )
        self.link = Mock()
        self.closed = 0

    def get_links(self):
        return [self.bridge, self.tunnel]

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.closed += 1


class MonitoringTest(unittest.TestCase):
    def setUp(self):
        self.route = FakeRoute()
        self.switch = SimpleNamespace(
            id="container-S1", name="S1", attrs={"State": {"Pid": 99}}, reload=Mock(),
        )
        network = SimpleNamespace(config={
            "teras:underlay": {"devices": [{"name": "S1"}]},
            "teras:tenants": [{"name": "csnet", "vni": 100}],
            "docker_containers": [self.switch, SimpleNamespace(name="csnet-PC1")],
        })
        self.monitor = VXLANMonitor(network)
        self.clock = self.enterContext(patch("monitoring.monotonic"))
        self.namespace = self.enterContext(patch("pyroute2.IPRoute", return_value=self.route))

    def sample(self, time):
        self.clock.return_value = time
        [reading] = self.monitor.sample()
        return reading

    def test_reports_live_counters_and_verifies_repair_after_two_samples(self):
        initial = self.sample(0)
        self.assertTrue(initial["admin_up"])
        self.assertEqual((initial["rx_packets"], initial["tx_packets"]), (7, 9))
        self.namespace.assert_called_once_with(netns="/proc/99/ns/net")
        self.assertEqual(self.route.closed, 1)

        self.route.tunnel["flags"] = 0
        self.assertFalse(self.sample(1)["admin_up"])
        self.assertIsNone(self.sample(1.5)["repair"])
        self.route.link.assert_not_called()

        self.assertEqual(self.sample(2)["repair"], "requested")
        self.route.link.assert_called_once_with("set", index=5, state="up")
        self.route.tunnel["flags"] = 1
        self.route.tunnel["IFLA_STATS64"]["tx_packets"] = 11
        restored = self.sample(3)
        self.assertEqual(restored["repair"], "restored")
        self.assertEqual(restored["tx_packets"], 11)

    def test_enforces_cooldown_and_attempt_limit(self):
        self.sample(0)
        self.route.tunnel["flags"] = 0
        self.sample(1)
        self.assertEqual(self.sample(2)["repair"], "requested")
        self.assertEqual(self.sample(3)["repair"], "still_down")
        self.assertIsNone(self.sample(11)["repair"])
        self.assertEqual(self.route.link.call_count, 1)
        self.assertEqual(self.sample(12)["repair"], "requested")
        self.sample(13)
        self.assertEqual(self.sample(22)["repair"], "limit_reached")
        self.assertEqual(self.route.link.call_count, 2)

    def test_skips_initially_disabled_tunnel_and_down_bridge(self):
        self.route.tunnel["flags"] = 0
        for time in (0, 1, 2):
            self.assertFalse(self.sample(time)["admin_up"])
        self.route.tunnel["flags"] = 1
        self.sample(3)

        self.route.tunnel["flags"] = 0
        self.route.bridge["flags"] = 0
        for time in (4, 5, 6):
            self.assertIsNone(self.sample(time)["repair"])
        self.route.link.assert_not_called()

    def test_checks_master_again_before_writing_and_ignores_replacement(self):
        self.sample(0)
        self.route.tunnel["flags"] = 0
        self.sample(1)
        wrong_master = Message(self.route.tunnel, IFLA_MASTER=10)
        with patch.object(self.route, "get_links", side_effect=[
            [self.route.bridge, self.route.tunnel],
            [self.route.bridge, wrong_master],
        ]):
            self.sample(2)
        self.route.link.assert_not_called()

        self.switch.attrs["State"]["Pid"] = 101
        self.assertIn("missing or changed", self.sample(3)["error"])
        self.route.link.assert_not_called()

    def test_repair_error_preserves_attempt_budget(self):
        self.sample(0)
        self.route.tunnel["flags"] = 0
        self.sample(1)
        self.route.link.side_effect = OSError("netlink write failed")
        self.assertIn("netlink write failed", self.sample(2)["error"])
        self.assertEqual(self.sample(3)["repair_attempts"], 1)
        self.assertIsNone(self.sample(11)["repair"])
        self.assertIn("netlink write failed", self.sample(12)["error"])
        self.assertEqual(self.sample(22)["repair_attempts"], 2)
        self.assertEqual(self.sample(23)["repair"], "limit_reached")
        self.assertEqual(self.route.link.call_count, 2)

    def test_missing_tunnel_and_shutdown_leave_network_alone(self):
        with patch.object(self.route, "get_links", return_value=[self.route.bridge]):
            self.assertIn("missing or changed", self.sample(0)["error"])
        stop = Event()
        stop.set()
        self.assertEqual(self.monitor.sample(stop), [])
        self.namespace.assert_called_once()
        self.route.link.assert_not_called()


if __name__ == "__main__":
    unittest.main()
