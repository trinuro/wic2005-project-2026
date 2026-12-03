import unittest
from contextlib import redirect_stdout
from io import StringIO
from threading import Event

from monitoring import TunnelMonitor


class Message(dict):
    def get_attr(self, name):
        return self.get(name)


class FakeRoute:
    def __init__(self):
        self.bridge = Message(
            index=4,
            IFLA_IFNAME="br_csnet_S1",
            IFLA_LINKINFO=Message(IFLA_INFO_KIND="bridge"),
        )
        self.tunnel = Message(
            index=5,
            flags=0,
            IFLA_IFNAME="vxl_csnetS1",
            IFLA_ADDRESS="aa:bb:cc:dd:ee:ff",
            IFLA_MASTER=4,
            IFLA_LINKINFO=Message(
                IFLA_INFO_KIND="vxlan", IFLA_INFO_DATA=Message(IFLA_VXLAN_ID=100)
            ),
            IFLA_STATS64={"rx_packets": 7, "tx_packets": 9},
        )
        self.writes = []

    def get_links(self):
        return [self.bridge, self.tunnel]

    def link(self, command, **kwargs):
        self.writes.append((command, kwargs))


class MonitoringTest(unittest.TestCase):
    def setUp(self):
        self.route = FakeRoute()
        self.monitor = TunnelMonitor(
            "S1", "vxl_csnetS1", "br_csnet_S1", 100, (5, 4, "aa:bb:cc:dd:ee:ff")
        )
        self.stop = Event()
        self.output = self.enterContext(redirect_stdout(StringIO()))

    def sample(self, time):
        links = {link.get_attr("IFLA_IFNAME"): link for link in self.route.get_links()}
        return self.monitor.sample(self.route, links, time, self.stop)

    def test_waits_for_two_down_samples_and_confirms_repair(self):
        self.assertIn("DOWN rx_packets=7 tx_packets=9", self.sample(0))
        self.assertEqual(self.route.writes, [])

        self.sample(1)
        self.assertEqual(self.route.writes, [("set", {"index": 5, "state": "up"})])
        self.route.tunnel["flags"] = 1
        self.assertIn("UP rx_packets=7 tx_packets=9", self.sample(2))
        self.assertIn("restored after attempt 1", self.output.getvalue())
        self.assertEqual(len(self.route.writes), 1)

    def test_waits_between_attempts_and_stops_at_the_limit(self):
        for time in (0, 1, 2, 10):
            self.sample(time)
        self.assertEqual(len(self.route.writes), 1)
        self.sample(11)
        self.assertEqual(len(self.route.writes), 2)
        self.assertIn("repair limit reached", self.sample(21))
        self.assertEqual(len(self.route.writes), 2)

    def test_skips_a_port_on_the_wrong_bridge_and_stops_on_request(self):
        self.sample(0)
        self.route.tunnel["IFLA_MASTER"] = 3
        self.assertIn("missing or changed", self.sample(1))
        self.route.tunnel["IFLA_MASTER"] = 4
        self.sample(2)
        self.stop.set()
        self.sample(3)
        self.assertEqual(self.route.writes, [])


if __name__ == "__main__":
    unittest.main()
