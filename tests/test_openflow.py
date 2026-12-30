import subprocess
import unittest
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

from config_verification import read_config_tmp, verify
from openflow import (
    ONOSController,
    OpenFlowLinkMonitor,
    disable_tx_checksum_offload,
    resolve_ovs_datapath_type,
)
from openflow_network import OpenFlowNetwork


def sample_openflow_config():
    return {
        "teras:underlay": {
            "ipv4_address": "10.0.0.0/8",
            "ipv6_address": "2001:2616::/48",
            "devices": [
                {"name": "S1", "type": "bridge"},
                {"name": "S2", "type": "bridge"},
                {"name": "S3", "type": "bridge"},
            ],
        },
        "teras:connections": {
            "s2s_detailed": [
                {"src": "S1", "dst": "S2", "src_int_name": "v0-S1", "dst_int_name": "v0-S2"},
                {"src": "S1", "dst": "S3", "src_int_name": "v1-S1", "dst_int_name": "v1-S3"},
                {"src": "S3", "dst": "S2", "src_int_name": "v2-S3", "dst_int_name": "v2-S2"},
            ],
            "h2s_detailed": [
                {
                    "host": "csnet-PC1",
                    "switch": "S1",
                    "tenant": "csnet",
                    "switch_port": "v3-S1",
                    "host_port": "v3-csnet-PC1",
                    "mac": "4a:c6:03:71:22:cf",
                },
                {
                    "host": "csnet-PC2",
                    "switch": "S2",
                    "tenant": "csnet",
                    "switch_port": "v4-S2",
                    "host_port": "v4-csnet-PC2",
                    "mac": "7a:2e:d0:d0:7a:2c",
                },
                {
                    "host": "csnet-PC3",
                    "switch": "S3",
                    "tenant": "csnet",
                    "switch_port": "v5-S3",
                    "host_port": "v5-csnet-PC3",
                    "mac": "a2:98:f5:31:89:7f",
                },
            ],
        },
        "teras:acls": [
            {
                "name": "Block-PC1-to-PC3",
                "src": "csnet-PC1",
                "dst": "csnet-PC3",
                "protocol": "tcp",
                "dst-port": 22,
                "action": "block",
            }
        ],
    }


class OpenFlowYangAclTests(unittest.TestCase):
    def test_intent_yaml_passes_yang_validation(self):
        cfg = read_config_tmp("config/intent.yaml")
        self.assertTrue(verify(cfg, ".env"))

    def test_controller_does_not_remove_preexisting_network_or_controller(self):
        client = Mock()
        controller = ONOSController(client, underlay_cfg=sample_openflow_config()["teras:underlay"])
        existing_network = controller.mgmt_network = Mock()
        controller.stop()
        existing_network.remove.assert_not_called()
        client.containers.get.assert_not_called()
        client.containers.get.return_value = Mock()
        client.containers.get.return_value.status = "running"
        with self.assertRaisesRegex(RuntimeError, "Refusing to replace"):
            controller.start()

    def test_controller_waits_for_its_stopped_auto_remove_container(self):
        client = Mock()
        controller = ONOSController(client, underlay_cfg=sample_openflow_config()["teras:underlay"])
        existing = Mock(status="exited", labels={"teras.mode": "openflow"})
        client.containers.get.side_effect = [existing]
        controller._ensure_mgmt_network = Mock()
        controller.mgmt_network = Mock()
        controller._wait_for_ready = Mock(return_value={"org.onosproject.openflow-base", "org.onosproject.lldpprovider"})
        controller.activate_app = Mock()
        controller.deactivate_app = Mock()
        controller.set_component_config = Mock()
        controller.start()
        existing.wait.assert_called_once_with(condition="removed", timeout=15)

    def test_port_without_l4_protocol_is_rejected(self):
        cfg = read_config_tmp("config/intent.yaml")
        cfg["teras:acls"] = [
            {
                "name": "bad-port-rule",
                "src": "csnet-PC1",
                "dst": "csnet-PC3",
                "dst-port": 22,
                "action": "block",
            }
        ]
        self.assertFalse(verify(cfg, ".env"))

    def test_src_and_dst_port_with_tcp_or_udp_are_accepted(self):
        cfg = read_config_tmp("config/intent.yaml")
        cfg["teras:acls"] = [
            {
                "name": "udp-port-rule",
                "src": "csnet-PC1",
                "dst": "csnet-PC3",
                "protocol": "udp",
                "src-port": 5000,
                "dst-port": 53,
                "action": "block",
            }
        ]
        self.assertTrue(verify(cfg, ".env"))


class OpenFlowAclCompilationTests(unittest.TestCase):
    def _compile_flows(self, acls):
        cfg = sample_openflow_config()
        cfg["teras:acls"] = acls
        switch_to_dpid = {
            "S1": "of:0000000000000001",
            "S2": "of:0000000000000002",
            "S3": "of:0000000000000003",
        }
        port_map = {
            "S1": {"v0-S1": "1", "v1-S1": "2", "v3-S1": "3"},
            "S2": {"v0-S2": "1", "v2-S2": "2", "v4-S2": "3"},
            "S3": {"v1-S3": "1", "v2-S3": "2", "v5-S3": "3"},
        }
        link_ports = {
            ("S1", "S2"): "1",
            ("S2", "S1"): "1",
            ("S1", "S3"): "2",
            ("S3", "S1"): "1",
            ("S3", "S2"): "2",
            ("S2", "S3"): "2",
        }
        ctrl = ONOSController(Mock(), underlay_cfg=cfg["teras:underlay"])
        ctrl.wait_for_topology = Mock(return_value=(port_map, link_ports))
        ctrl.get_paths = Mock(return_value=[])
        ctrl.clear_app_flows = Mock()
        pushed = []
        ctrl.push_flows = Mock(side_effect=lambda flows: pushed.extend(flows) or {"flows": flows})
        ctrl.sync_flows(cfg, switch_to_dpid)
        return pushed

    def test_tcp_dst_port_acl_only_blocks_that_port_on_ipv4_and_ipv6(self):
        flows = self._compile_flows(sample_openflow_config()["teras:acls"])
        acl_flows = [f for f in flows if f["priority"] >= 45000]
        self.assertEqual(len(acl_flows), 2)
        for f in acl_flows:
            self.assertEqual(f["deviceId"], "of:0000000000000001")
            self.assertEqual(f["treatment"]["instructions"], [])
            criteria = f["selector"]["criteria"]
            self.assertIn({"type": "IP_PROTO", "protocol": 6}, criteria)
            self.assertIn({"type": "TCP_DST", "tcpPort": 22}, criteria)
            self.assertFalse(any(c["type"] == "TCP_SRC" for c in criteria))
        eth_types = {
            c["ethType"]
            for f in acl_flows
            for c in f["selector"]["criteria"]
            if c["type"] == "ETH_TYPE"
        }
        self.assertEqual(eth_types, {"0x0800", "0x86dd"})

    def test_udp_src_and_dst_port_acl_matches_both_ports(self):
        flows = self._compile_flows(
            [
                {
                    "name": "Block-UDP",
                    "src": "csnet-PC1",
                    "dst": "csnet-PC3",
                    "protocol": "udp",
                    "src-port": 5000,
                    "dst-port": 53,
                    "action": "block",
                }
            ]
        )
        acl_flows = [f for f in flows if f["priority"] >= 45000]
        self.assertEqual(len(acl_flows), 2)
        for f in acl_flows:
            criteria = f["selector"]["criteria"]
            self.assertIn({"type": "IP_PROTO", "protocol": 17}, criteria)
            self.assertIn({"type": "UDP_SRC", "udpPort": 5000}, criteria)
            self.assertIn({"type": "UDP_DST", "udpPort": 53}, criteria)

    def test_protocol_any_without_ports_blocks_all_traffic_for_pair(self):
        flows = self._compile_flows(
            [
                {
                    "name": "Block-All",
                    "src": "csnet-PC1",
                    "dst": "csnet-PC3",
                    "protocol": "any",
                    "src-port": "any",
                    "dst-port": "any",
                    "action": "block",
                }
            ]
        )
        acl_flows = [f for f in flows if f["priority"] >= 45000]
        self.assertEqual(len(acl_flows), 1)
        self.assertEqual(
            acl_flows[0]["selector"]["criteria"],
            [
                {"type": "IN_PORT", "port": "3"},
                {"type": "ETH_SRC", "mac": "4a:c6:03:71:22:cf"},
                {"type": "ETH_DST", "mac": "a2:98:f5:31:89:7f"},
            ],
        )
        self.assertEqual(acl_flows[0]["treatment"]["instructions"], [])

    def test_ordered_allow_before_block_uses_higher_priority_output_rule(self):
        flows = self._compile_flows(
            [
                {
                    "name": "Allow-HTTP",
                    "src": "csnet-PC1",
                    "dst": "csnet-PC3",
                    "protocol": "tcp",
                    "dst-port": 80,
                    "action": "allow",
                },
                {
                    "name": "Block-All",
                    "src": "csnet-PC1",
                    "dst": "csnet-PC3",
                    "protocol": "any",
                    "action": "block",
                },
            ]
        )
        acl_flows = [f for f in flows if f["priority"] >= 45000]
        self.assertEqual(len(acl_flows), 3)
        allow_flows = [f for f in acl_flows if f["treatment"]["instructions"]]
        block_flows = [f for f in acl_flows if not f["treatment"]["instructions"]]
        self.assertEqual(len(allow_flows), 2)
        self.assertEqual(len(block_flows), 1)
        self.assertGreater(allow_flows[0]["priority"], block_flows[0]["priority"])
        self.assertEqual(allow_flows[0]["treatment"]["instructions"], [{"type": "OUTPUT", "port": "2"}])

    def test_protocol_any_with_port_raises_value_error(self):
        with self.assertRaisesRegex(ValueError, "src-port/dst-port requires protocol"):
            self._compile_flows(
                [
                    {
                        "name": "Bad",
                        "src": "csnet-PC1",
                        "dst": "csnet-PC3",
                        "protocol": "any",
                        "dst-port": 22,
                        "action": "block",
                    }
                ]
            )


class VethTxOffloadTests(unittest.TestCase):
    def test_disable_tx_checksum_offload_invokes_ethtool_in_netns(self):
        with (
            patch("openflow.shutil.which", return_value="/usr/sbin/ethtool"),
            patch("openflow.subprocess.run") as run_mock,
        ):
            run_mock.return_value = subprocess.CompletedProcess(
                args=[], returncode=0, stdout="", stderr=""
            )
            disable_tx_checksum_offload(1234, "v3-csnet-PC1")

        run_mock.assert_called_once_with(
            ["nsenter", "--net=/proc/1234/ns/net", "/usr/sbin/ethtool", "-K", "v3-csnet-PC1", "tx", "off"],
            capture_output=True,
            text=True,
        )

    def test_h2s_veth_disables_tx_offload_on_both_switch_and_host_ports(self):
        net = OpenFlowNetwork.__new__(OpenFlowNetwork)
        net.config = {
            "teras:underlay": {"devices": [{"name": "S1", "type": "bridge"}]},
            "teras:tenants": [
                {
                    "name": "csnet",
                    "vni": 100,
                    "hosts": [
                        {
                            "name": "csnet-PC1",
                            "ipv4_address": "10.16.0.1/24",
                            "ipv6_address": "fd00:2616::1/64",
                        }
                    ],
                }
            ],
            "teras:connections": {},
        }
        sw_c = SimpleNamespace(attrs={"State": {"Pid": 101}})
        host_c = SimpleNamespace(attrs={"State": {"Pid": 202}})
        net.client = SimpleNamespace(
            containers=SimpleNamespace(get=lambda name: sw_c if name == "S1" else host_c)
        )
        net.ipr_host = Mock()
        net.ipr_host.link_lookup.side_effect = [[10], [11]]

        ns_mock = Mock()
        ns_mock.get_links.return_value = [{"index": 5}]

        with (
            patch("openflow_network.pyroute2.IPRoute", return_value=ns_mock),
            patch("openflow_network.attach_port_to_ovs"),
            patch("openflow_network.read_interface_mac", return_value="aa:bb:cc:dd:ee:ff"),
            patch("openflow_network.disable_tx_checksum_offload") as offload_mock,
        ):
            net.datapath_type = "netdev"
            net._configure_of_h2s_veth([["csnet-PC1", "S1"]], previous_veth_index=3)

        self.assertEqual(
            offload_mock.call_args_list,
            [call(101, "v3-S1"), call(202, "v3-csnet-PC1")],
        )

    def test_h2s_veth_skips_tx_offload_disable_when_using_kernel_datapath(self):
        net = OpenFlowNetwork.__new__(OpenFlowNetwork)
        net.datapath_type = "system"
        net.config = {
            "teras:underlay": {"devices": [{"name": "S1", "type": "bridge"}]},
            "teras:tenants": [
                {
                    "name": "csnet",
                    "vni": 100,
                    "hosts": [
                        {
                            "name": "csnet-PC1",
                            "ipv4_address": "10.16.0.1/24",
                            "ipv6_address": "fd00:2616::1/64",
                        }
                    ],
                }
            ],
            "teras:connections": {},
        }
        sw_c = SimpleNamespace(attrs={"State": {"Pid": 101}})
        host_c = SimpleNamespace(attrs={"State": {"Pid": 202}})
        net.client = SimpleNamespace(
            containers=SimpleNamespace(get=lambda name: sw_c if name == "S1" else host_c)
        )
        net.ipr_host = Mock()
        net.ipr_host.link_lookup.side_effect = [[10], [11]]
        ns_mock = Mock()
        ns_mock.get_links.return_value = [{"index": 5}]

        with (
            patch("openflow_network.pyroute2.IPRoute", return_value=ns_mock),
            patch("openflow_network.attach_port_to_ovs"),
            patch("openflow_network.read_interface_mac", return_value="aa:bb:cc:dd:ee:ff"),
            patch("openflow_network.disable_tx_checksum_offload") as offload_mock,
        ):
            net._configure_of_h2s_veth([["csnet-PC1", "S1"]], previous_veth_index=3)

        offload_mock.assert_not_called()


class DatapathSelectionTests(unittest.TestCase):
    def test_auto_prefers_system_when_kernel_module_is_available(self):
        with patch("openflow.ensure_ovs_kernel_datapath", return_value=True):
            self.assertEqual(resolve_ovs_datapath_type("auto"), "system")

    def test_auto_falls_back_to_netdev_when_kernel_module_is_missing(self):
        with patch("openflow.ensure_ovs_kernel_datapath", return_value=False):
            self.assertEqual(resolve_ovs_datapath_type("auto"), "netdev")

    def test_explicit_system_raises_when_kernel_module_is_missing(self):
        with patch("openflow.ensure_ovs_kernel_datapath", return_value=False):
            with self.assertRaisesRegex(RuntimeError, "openvswitch"):
                resolve_ovs_datapath_type("system")

    def test_configure_ovs_switches_falls_back_to_netdev_if_system_bridge_fails(self):
        of_net = OpenFlowNetwork.__new__(OpenFlowNetwork)
        of_net._requested_datapath_type = "auto"
        of_net.switch_to_dpid = {}
        of_net.config = {
            "teras:underlay": {
                "devices": [
                    {"name": "S1", "type": "bridge", "mgmt_ipv4": "10.0.0.3/24", "mgmt_ipv6": "2001:2616::3/64"},
                ]
            },
            "teras:connections": {},
        }
        of_net.controller = SimpleNamespace(
            container_name="teras-onos",
            controller_ip="10.0.0.2",
            controller_ipv6="2001:2616::2",
            mgmt_v4_net=SimpleNamespace(prefixlen=24),
            mgmt_v6_net=SimpleNamespace(prefixlen=64),
            openflow_port=6653,
            rest_port=8181,
            mgmt_network_name="teras-of-mgmt",
        )
        fake_container = SimpleNamespace(attrs={"State": {"Pid": 0}}, exec_run=Mock())
        of_net.client = SimpleNamespace(containers=SimpleNamespace(get=lambda name: fake_container))

        with (
            patch("openflow_network.resolve_ovs_datapath_type", return_value="system"),
            patch(
                "openflow_network.configure_ovs_bridge",
                side_effect=[RuntimeError("no genetlink"), None],
            ) as cfg_mock,
        ):
            of_net._configure_ovs_switches()

        self.assertEqual(of_net.datapath_type, "netdev")
        self.assertEqual(
            [c.kwargs["datapath_type"] for c in cfg_mock.call_args_list],
            ["system", "netdev"],
        )


class OpenFlowFailoverTests(unittest.TestCase):
    def _sample_switch_to_dpid(self):
        return {
            "S1": "of:0000000000000001",
            "S2": "of:0000000000000002",
            "S3": "of:0000000000000003",
        }

    def test_get_live_topology_ignores_links_with_disabled_ports(self):
        cfg = sample_openflow_config()
        ctrl = ONOSController(Mock(), underlay_cfg=cfg["teras:underlay"])
        switch_to_dpid = self._sample_switch_to_dpid()
        ctrl.get_devices = Mock(
            return_value=[{"id": dpid, "available": True} for dpid in switch_to_dpid.values()]
        )
        # v0-S1 on S1 is disabled (isEnabled=False), simulating deleted veth before LLDP expiry.
        ports_by_dpid = {
            switch_to_dpid["S1"]: [
                {"port": "1", "isEnabled": False, "annotations": {"portName": "v0-S1"}},
                {"port": "2", "isEnabled": True, "annotations": {"portName": "v1-S1"}},
                {"port": "3", "isEnabled": True, "annotations": {"portName": "v3-S1"}},
            ],
            switch_to_dpid["S2"]: [
                {"port": "1", "isEnabled": True, "annotations": {"portName": "v0-S2"}},
                {"port": "2", "isEnabled": True, "annotations": {"portName": "v2-S2"}},
                {"port": "3", "isEnabled": True, "annotations": {"portName": "v4-S2"}},
            ],
            switch_to_dpid["S3"]: [
                {"port": "1", "isEnabled": True, "annotations": {"portName": "v1-S3"}},
                {"port": "2", "isEnabled": True, "annotations": {"portName": "v2-S3"}},
                {"port": "3", "isEnabled": True, "annotations": {"portName": "v5-S3"}},
            ],
        }
        ctrl.get_device_ports = Mock(side_effect=lambda dpid: ports_by_dpid[dpid])
        ctrl.get_links = Mock(
            return_value=[
                {"state": "ACTIVE", "src": {"device": switch_to_dpid["S1"], "port": "1"}, "dst": {"device": switch_to_dpid["S2"], "port": "1"}},
                {"state": "ACTIVE", "src": {"device": switch_to_dpid["S2"], "port": "1"}, "dst": {"device": switch_to_dpid["S1"], "port": "1"}},
                {"state": "ACTIVE", "src": {"device": switch_to_dpid["S1"], "port": "2"}, "dst": {"device": switch_to_dpid["S3"], "port": "1"}},
                {"state": "ACTIVE", "src": {"device": switch_to_dpid["S3"], "port": "1"}, "dst": {"device": switch_to_dpid["S1"], "port": "2"}},
                {"state": "ACTIVE", "src": {"device": switch_to_dpid["S3"], "port": "2"}, "dst": {"device": switch_to_dpid["S2"], "port": "2"}},
                {"state": "ACTIVE", "src": {"device": switch_to_dpid["S2"], "port": "2"}, "dst": {"device": switch_to_dpid["S3"], "port": "2"}},
            ]
        )

        port_map, link_ports = ctrl.get_live_topology(switch_to_dpid)

        self.assertNotIn("v0-S1", port_map["S1"])
        self.assertNotIn(("S1", "S2"), link_ports)
        self.assertNotIn(("S2", "S1"), link_ports)
        self.assertEqual(link_ports[("S1", "S3")], "2")
        self.assertEqual(link_ports[("S3", "S2")], "2")

    def test_link_monitor_resyncs_to_backup_path_when_direct_link_drops(self):
        cfg = sample_openflow_config()
        cfg["teras:acls"] = []
        switch_to_dpid = self._sample_switch_to_dpid()
        ctrl = ONOSController(Mock(), underlay_cfg=cfg["teras:underlay"])

        full_ports = {
            "S1": {"v0-S1": "1", "v1-S1": "2", "v3-S1": "3"},
            "S2": {"v0-S2": "1", "v2-S2": "2", "v4-S2": "3"},
            "S3": {"v1-S3": "1", "v2-S3": "2", "v5-S3": "3"},
        }
        full_links = {
            ("S1", "S2"): "1", ("S2", "S1"): "1",
            ("S1", "S3"): "2", ("S3", "S1"): "1",
            ("S3", "S2"): "2", ("S2", "S3"): "2",
        }
        degraded_ports = {
            "S1": {"v1-S1": "2", "v3-S1": "3"},
            "S2": {"v2-S2": "2", "v4-S2": "3"},
            "S3": {"v1-S3": "1", "v2-S3": "2", "v5-S3": "3"},
        }
        degraded_links = {
            ("S1", "S3"): "2", ("S3", "S1"): "1",
            ("S3", "S2"): "2", ("S2", "S3"): "2",
        }

        ctrl.get_live_topology = Mock(
            side_effect=[
                (full_ports, full_links),
                (full_ports, full_links),
                (degraded_ports, degraded_links),
            ]
        )
        # Simulate stale ONOS PathService still returning direct S1->S2 link; compiler must ignore it.
        ctrl.get_paths = Mock(
            return_value=[
                {"links": [{"src": {"device": switch_to_dpid["S1"]}, "dst": {"device": switch_to_dpid["S2"]}}]}
            ]
        )
        ctrl.clear_app_flows = Mock()
        pushed = []
        ctrl.push_flows = Mock(side_effect=lambda flows: pushed.extend(flows) or {"flows": flows})

        monitor = OpenFlowLinkMonitor(ctrl, cfg, switch_to_dpid)
        self.assertFalse(monitor.poll_once())  # initial seed
        self.assertFalse(monitor.poll_once())  # unchanged
        self.assertTrue(monitor.poll_once())   # S1<->S2 dropped -> resync!

        # Verify csnet-PC1 -> csnet-PC2 on S1 now outputs on port "2" (v1-S1 -> S3), not "1" (v0-S1).
        pc1_to_pc2_on_s1 = [
            f
            for f in pushed
            if f["deviceId"] == switch_to_dpid["S1"]
            and f["priority"] == 42000
            and {"type": "ETH_SRC", "mac": "4a:c6:03:71:22:cf"} in f["selector"]["criteria"]
            and {"type": "ETH_DST", "mac": "7a:2e:d0:d0:7a:2c"} in f["selector"]["criteria"]
        ]
        self.assertEqual(len(pc1_to_pc2_on_s1), 1)
        self.assertEqual(pc1_to_pc2_on_s1[0]["treatment"]["instructions"], [{"type": "OUTPUT", "port": "2"}])

        # Verify S3 forwards csnet-PC1 -> csnet-PC2 out port "2" (v2-S3 -> S2).
        pc1_to_pc2_on_s3 = [
            f
            for f in pushed
            if f["deviceId"] == switch_to_dpid["S3"]
            and f["priority"] == 42000
            and {"type": "ETH_SRC", "mac": "4a:c6:03:71:22:cf"} in f["selector"]["criteria"]
            and {"type": "ETH_DST", "mac": "7a:2e:d0:d0:7a:2c"} in f["selector"]["criteria"]
        ]
        self.assertEqual(len(pc1_to_pc2_on_s3), 1)
        self.assertEqual(pc1_to_pc2_on_s3[0]["treatment"]["instructions"], [{"type": "OUTPUT", "port": "2"}])


if __name__ == "__main__":
    unittest.main()
