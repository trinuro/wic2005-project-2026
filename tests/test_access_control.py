import unittest
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

from pyroute2.netlink.rtnl.ifinfmsg import ifinfmsg

from access_control import AccessControl, blocked_destinations
from measure_acl import collect_acl_measurements
from network import Network


def intent():
    def host(name, number):
        return {
            "name": name,
            "ipv4_address": f"10.16.0.{number}/24",
            "ipv6_address": f"fd00:2616::{number}/64",
        }

    return {
        "teras:tenants": [
            {"name": "csnet", "hosts": [host("pc1", 1), host("pc2", 2), host("pc3", 3)]},
            {"name": "grab", "hosts": [host("grab1", 1), host("grab3", 3)]},
        ],
        "teras:acls": [{"src": "pc1", "dst": "pc3", "action": "block"}],
    }


class AccessControlTests(unittest.TestCase):
    def test_first_rule_wins_in_the_same_tenant(self):
        config = intent()
        config["teras:acls"].extend([
            {"src": "pc1", "dst": "pc3", "action": "allow"},
            {"src": "pc1", "dst": "pc2", "action": "allow"},
            {"src": "pc1", "dst": "pc2", "action": "block"},
        ])
        self.assertEqual(blocked_destinations(config), {"pc1": ("pc3",)})

    def test_cross_tenant_rule_is_rejected_despite_overlapping_addresses(self):
        config = intent()
        config["teras:acls"][0]["dst"] = "grab3"
        with patch("access_control.run_command") as run:
            with self.assertRaisesRegex(ValueError, "same tenant"):
                AccessControl(config, "openflow")
        run.assert_not_called()

    @patch("access_control.shutil.which", return_value="/usr/bin/tc")
    @patch("access_control.run_command")
    def test_static_installs_dual_stack_rules_on_only_the_source_port(self, run, which):
        acl = AccessControl(intent(), "static")
        acl.apply_static("pc2", 42, "v4-S1")
        acl.apply_static("grab1", 42, "v6-S1")
        run.assert_not_called()
        acl.apply_static("pc1", 42, "v3-S1")

        self.assertEqual(run.call_count, 3)
        qdisc, ipv4, ipv6 = [call.args for call in run.call_args_list]
        self.assertEqual(qdisc, (
            "nsenter", "--target", "42", "--net", "tc", "qdisc", "add",
            "dev", "v3-S1", "clsact",
        ))
        self.assertEqual(ipv4[-4:], ("dst_ip", "10.16.0.3", "action", "drop"))
        self.assertEqual(ipv6[-4:], ("dst_ip", "fd00:2616::3", "action", "drop"))
        self.assertIn("v3-S1", ipv4)
        self.assertIn("v3-S1", ipv6)

    @patch("access_control.shutil.which", return_value="/usr/bin/ovs-vsctl")
    @patch("access_control.run_command")
    @patch("builtins.print")
    def test_openflow_installs_filters_and_cleans_up_its_bridge(self, output, run, which):
        run.side_effect = ("", "", "", "3", "7", "", "")
        ipr = Mock()
        ipr.link_lookup.return_value = [8]
        acl = AccessControl(intent(), "openflow")
        self.assertTrue(acl.uses_openflow("pc1"))
        self.assertFalse(acl.uses_openflow("grab1"))
        acl.create_openflow_link(ipr, 3, "pc1", "v3-pc1", "v3-S1")
        flows = run.call_args.kwargs["input_text"].splitlines()
        self.assertEqual(flows, [
            "priority=0,actions=drop",
            "priority=10,in_port=3,actions=output:7",
            "priority=10,in_port=7,actions=output:3",
            "priority=100,in_port=3,ip,nw_dst=10.16.0.3,actions=drop",
            "priority=100,in_port=3,ipv6,ipv6_dst=fd00:2616::3,actions=drop",
        ])
        bridge, = acl.bridges
        acl.close(ipr)
        run.assert_called_with("ovs-vsctl", "--timeout=5", "--if-exists", "del-br", bridge)
        self.assertEqual(ipr.link.call_args_list[-1].args, ("del",))
        run.reset_mock()
        ipr.reset_mock()
        acl.close(ipr)
        run.assert_not_called()
        ipr.link.assert_not_called()


class NetworkACLTests(unittest.TestCase):
    def test_static_filter_is_installed_before_the_host_link_is_enabled(self):
        network = Network.__new__(Network)
        network.config = intent()
        network.config["teras:underlay"] = {"devices": [{"name": "S1"}]}
        network.access_control = Mock()
        network.access_control.uses_openflow.return_value = False
        network.client = Mock()
        network.client.containers.get.side_effect = [
            SimpleNamespace(attrs={"State": {"Pid": 42}}),
            SimpleNamespace(attrs={"State": {"Pid": 43}}),
        ]
        network.ipr_host = Mock()
        network.ipr_host.link_lookup.side_effect = [[10], [11]]
        host, switch = Mock(), Mock()
        host_link, switch_link = ifinfmsg(), ifinfmsg()
        host_link["index"], switch_link["index"] = 12, 13
        host.get_links.return_value = [host_link]
        switch.get_links.return_value = [switch_link]
        switch.link_lookup.return_value = [14]
        activation = Mock()
        activation.attach_mock(network.ipr_host.link, "root_link")
        activation.attach_mock(network.access_control.apply_static, "filter")
        activation.attach_mock(switch.link, "switch_link")
        activation.attach_mock(host.link, "host_link")

        with patch("network.pyroute2.IPRoute", side_effect=[host, switch]):
            network._configure_h2s_veth([("pc1", "S1")], previous_veth_index=3)

        self.assertEqual(activation.mock_calls, [
            call.root_link("add", ifname="v3-S1", kind="veth", peer="v3-pc1"),
            call.root_link("set", index=10, net_ns_fd="/proc/43/ns/net"),
            call.root_link("set", index=11, net_ns_fd="/proc/42/ns/net"),
            call.filter("pc1", 42, "v3-S1"),
            call.switch_link("set", index=13, master=14),
            call.switch_link("set", index=switch_link, state="up"),
            call.host_link("set", index=host_link, state="up"),
        ])


class ACLMeasurementTests(unittest.TestCase):
    def network(self):
        config = intent()
        config["docker_containers"] = [
            SimpleNamespace(name=name, exec_run=Mock()) for name in ("pc1", "pc2", "pc3")
        ]
        return SimpleNamespace(config=config)

    def test_measurements_cover_allowed_blocked_and_control_probes_on_both_families(self):
        network = self.network()
        source, control, _ = network.config["docker_containers"]

        def ping(command):
            count = int(command[command.index("-c") + 1])
            if command[-1] in ("10.16.0.3", "fd00:2616::3"):
                return 1, f"{count} packets transmitted, 0 packets received\n".encode()
            return 0, reply(count)

        source.exec_run.side_effect = ping
        control.exec_run.side_effect = [(0, reply(count)) for count in (3, 5, 3, 5)]
        measurements = collect_acl_measurements(network, "pc1", "pc2", "pc3")

        self.assertEqual([row["ip_version"] for row in measurements], [4, 4, 4, 6, 6, 6])
        self.assertEqual([row["received"] for row in measurements], [5, 5, 0, 5, 5, 0])
        self.assertTrue(all(row["passed"] for row in measurements))
        self.assertEqual(measurements[1]["mean_rtt_ms"], 0.3)
        self.assertEqual(measurements[-1]["loss_percent"], 100)
        self.assertIsNone(measurements[-1]["mean_rtt_ms"])

    def test_ping_errors_are_not_classified_as_blocked_traffic(self):
        network = self.network()
        control = network.config["docker_containers"][1]
        control.exec_run.return_value = (2, b"ping: invalid option")
        with self.assertRaisesRegex(RuntimeError, "Ping failed"):
            collect_acl_measurements(network, "pc1", "pc2", "pc3")


def reply(count):
    return (
        f"{count} packets transmitted, {count} packets received\n"
        "round-trip min/avg/max = 0.200/0.300/0.400 ms\n"
    ).encode()
