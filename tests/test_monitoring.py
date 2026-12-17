import unittest
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock, patch

from monitoring import OpenFlowMonitor, main, monitor_network


def description(config="0", state="LIVE", mac="aa:bb:cc:dd:ee:ff", number=3):
    return (f"OFPT_FEATURES_REPLY (OF1.3) (xid=0x2): dpid:0000000000000001\n"
            f" {number}(v3-S1): addr:{mac}\n"
            f"     config:     {config}\n"
            f"     state:      {state}\n"
            " 4(unmanaged): addr:aa:aa:aa:aa:aa:04\n"
            "     config:     PORT_DOWN\n"
            "     state:      LINK_DOWN\n"
            " LOCAL(br0): addr:00:00:00:00:00:01\n"
            "     config:     0\n"
            "     state:      LIVE\n")


UP = description()
DOWN = description("PORT_DOWN", "LINK_DOWN")
STATS = """OFPST_PORT reply (OF1.3) (xid=0x2): 2 ports
  port  3: rx pkts=7, bytes=584, drop=0, errs=0, frame=0, over=0, crc=0
           tx pkts=9, bytes=784, drop=0, errs=0, coll=0
  port LOCAL: rx pkts=0, bytes=0, drop=0, errs=0
           tx pkts=0, bytes=0, drop=0, errs=0
"""


class MonitoringTest(unittest.TestCase):
    def setUp(self):
        self.desc = UP
        self.write = Mock(return_value=(0, b""))
        self.switch = SimpleNamespace(name="S1", exec_run=Mock(side_effect=self.execute))
        self.network = SimpleNamespace(config={
            "teras:underlay": {"devices": [{
                "name": "S1", "dpid": "of:0000000000000001",
                "interfaces": [{"name": "v3-S1", "mac": "aa:bb:cc:dd:ee:ff"}],
            }]},
            "teras:connections": {"h2s_detailed": [{"switch": "S1", "switch_port": "v3-S1"}]},
            "docker_containers": [self.switch, SimpleNamespace(name="csnet-PC1")],
        })
        self.monitor = OpenFlowMonitor(self.network)
        self.clock = self.enterContext(patch("monitoring.monotonic"))

    def execute(self, command):
        self.assertEqual(command[:3], ["ovs-ofctl", "-O", "OpenFlow13"])
        if command[-2:] == ["show", "br0"]:
            return 0, self.desc.encode()
        if command[-2:] == ["dump-ports", "br0"]:
            return 0, STATS.encode()
        self.assertEqual(command[-4:], ["mod-port", "br0", "v3-S1", "up"])
        return self.write()

    def sample(self, now, desc=None):
        self.clock.return_value = now
        if desc is not None:
            self.desc = desc
        [reading] = self.monitor.sample()
        return reading

    def test_recovers_five_times_and_checks_counters(self):
        initial = self.sample(0)
        self.assertEqual(initial["state"], "UP")
        self.assertEqual((initial["rx_packets"], initial["tx_packets"]), (7, 9))
        for i in range(5):
            t = i * 12 + 1
            self.assertEqual(self.sample(t, DOWN)["state"], "DOWN")
            self.assertIsNone(self.sample(t + 0.5)["repair"])
            self.assertEqual(self.sample(t + 1)["repair"], "requested")
            self.assertEqual(self.write.call_count, i + 1)
            restored = self.sample(t + 2, UP)
            self.assertEqual(restored["repair"], "restored")
            self.assertEqual(restored["repair_attempts"], i + 1)

    def test_persistent_failure_retries_after_cooldown_without_limit(self):
        self.sample(0)
        self.sample(1, DOWN)
        for i in range(6):
            t = 2 + 10 * i
            self.assertEqual(self.sample(t)["repair"], "requested")
            self.assertEqual(self.sample(t + 1)["repair"], "still_down")
            self.assertIsNone(self.sample(t + 9)["repair"])
            self.assertEqual(self.write.call_count, i + 1)

    def test_command_failure_retries_and_does_not_claim_restoration(self):
        self.write.return_value = (1, b"rejected")
        self.sample(0)
        self.sample(1, DOWN)
        self.assertIn("rejected", self.sample(2)["error"])
        self.assertIsNone(self.sample(3)["repair"])
        self.assertIsNone(self.sample(11)["repair"])
        self.write.return_value = (0, b"")
        self.assertEqual(self.sample(12)["repair"], "requested")
        self.assertEqual(self.sample(13, description(state="LINK_DOWN"))["repair"], "waiting_for_link")
        self.assertEqual(self.sample(14, UP)["repair"], "restored")

    def test_ignores_initially_disabled_and_peer_only_link_failures(self):
        self.sample(0, DOWN)
        self.sample(2)
        self.sample(4, UP)
        self.assertEqual(self.sample(5, description(state="LINK_DOWN"))["state"], "LINK_DOWN")
        self.sample(10)
        self.write.assert_not_called()

    def test_management_ports_are_never_repair_targets(self):
        for name in ("eth0", "LOCAL", "br0"):
            self.network.config["teras:connections"]["h2s_detailed"][0]["switch_port"] = name
            with self.assertRaisesRegex(RuntimeError, "management or local"):
                OpenFlowMonitor(self.network)
        self.switch.exec_run.assert_not_called()

    def test_does_not_repair_replaced_or_missing_ports(self):
        self.sample(0)
        self.sample(1, DOWN)
        for desc in (description("PORT_DOWN", number=5), DOWN.replace("v3-S1", "other"),
                     description("PORT_DOWN", mac="aa:bb:cc:dd:ee:00")):
            self.assertIn("missing or changed", self.sample(2, desc)["error"])
        self.assertIn("datapath", self.sample(3, DOWN.replace("dpid:", "invalid:"))["error"])
        self.write.assert_not_called()

    def test_rechecks_before_writing_and_respects_stop(self):
        self.sample(0)
        self.sample(1, DOWN)
        self.switch.exec_run.side_effect = [(0, DOWN.encode()), (0, STATS.encode()), (0, UP.encode())]
        self.assertIsNone(self.sample(2)["repair"])
        stop = Event()
        stop.set()
        self.assertEqual(self.monitor.sample(stop), [])
        self.write.assert_not_called()

    def test_monitors_both_ends_of_switch_links(self):
        cfg = self.network.config
        cfg["teras:connections"] = {"s2s_detailed": [
            {"src": "S1", "src_int_name": "v0-S1", "dst": "S2", "dst_int_name": "v0-S2"},
        ]}
        cfg["teras:underlay"]["devices"].append({
            "name": "S2", "dpid": "of:0000000000000002", "interfaces": [],
        })
        self.switch.exec_run.side_effect = [(0, UP.replace("v3-S1", "v0-S1").encode()), (0, STATS.encode())]
        peer = UP.replace("0000000000000001", "0000000000000002").replace("v3-S1", "v0-S2")
        cfg["docker_containers"].append(SimpleNamespace(
            name="S2", exec_run=Mock(side_effect=[(0, peer.encode()), (0, STATS.encode())]),
        ))
        self.assertEqual([s["interface"] for s in OpenFlowMonitor(self.network).sample()],
                         ["v0-S1", "v0-S2"])

    def test_temporary_read_failure_does_not_trigger_a_write(self):
        self.sample(0)
        self.sample(1, DOWN)
        self.switch.exec_run.side_effect = OSError("busy")
        self.assertIn("busy", self.sample(2)["error"])
        self.switch.exec_run.side_effect = self.execute
        self.assertIsNone(self.sample(3)["repair"])
        self.write.assert_not_called()

    def test_recovery_log_has_no_attempt_cap(self):
        stop = Event()
        def advance(_):
            self.clock.return_value += 1
            if self.clock.return_value == 4:
                stop.set()
            self.desc = DOWN if self.clock.return_value in (1, 2) else UP

        self.clock.return_value = 0
        with patch.object(stop, "wait", side_effect=advance), patch("builtins.print") as output:
            monitor_network(self.network, stop)
        lines = [c.args[0] for c in output.call_args_list]
        self.assertTrue(any(line.endswith("repair=restored attempts=1") for line in lines))
        self.assertTrue(any("S1/v3-S1 UP rx_packets=7 tx_packets=9" in line for line in lines))

    @patch("monitoring.monitor_network")
    @patch("monitoring._running_config", side_effect=RuntimeError("Start main.py"))
    @patch("docker.from_env")
    def test_cli_needs_running_network(self, docker, load, monitor):
        self.assertEqual(main([]), 1)
        monitor.assert_not_called()
        docker.return_value.close.assert_called_once_with()

    @patch("monitoring._running_config")
    @patch("docker.from_env")
    @patch("monitoring.monitor_network", side_effect=KeyboardInterrupt)
    def test_cli_keeps_main_running(self, monitor, docker, load):
        load.return_value = self.network.config
        self.assertEqual(main([]), 130)
        self.assertIs(monitor.call_args.args[0].config, self.network.config)
        self.assertEqual(docker.return_value.method_calls, [unittest.mock.call.close()])


if __name__ == "__main__":
    unittest.main()
