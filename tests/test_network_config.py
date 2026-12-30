import tempfile
import socket
import unittest
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import yaml

from config_verification import validate_switch_topology, verify, verify_running_config
from network import InvalidConfigError, Network, read_config
from openflow_network import OpenFlowNetwork


def minimal_intent():
    return {
        "teras:underlay": {
            "ipv4_address": "10.0.0.0/8",
            "ipv6_address": "2001:db8::/48",
            "devices": [
                {"name": "S1", "type": "bridge"},
                {"name": "S2", "type": "bridge"},
                {"name": "S3", "type": "bridge"},
            ],
        },
        "teras:tenants": [],
        "teras:connections": {
            "switch-to-switch": [
                {"src": "S1", "dst": "S2"},
                {"src": "S1", "dst": "S3"},
                {"src": "S2", "dst": "S3"},
            ],
            "host-to-switch": [],
        },
    }


class IntentLoadingTests(unittest.TestCase):
    def write_intent(self, content):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        path = Path(temporary.name) / "intent.yaml"
        path.write_text(content, encoding="utf-8")
        return str(path)

    def test_validated_intent_is_returned(self):
        path = self.write_intent("teras:underlay: {}\n")
        with patch("network.verify", return_value=True) as validator:
            config = read_config(path, ".env")

        validator.assert_called_once_with({"teras:underlay": {}}, ".env")
        self.assertEqual(config, {"teras:underlay": {}, "docker_containers": []})

    def test_malformed_yaml_raises_clear_validation_error(self):
        path = self.write_intent("teras: [\n")

        with self.assertRaisesRegex(InvalidConfigError, "Unable to read intent"):
            read_config(path)

    def test_non_mapping_intent_is_rejected(self):
        path = self.write_intent("- not a top-level mapping\n")

        with self.assertRaisesRegex(InvalidConfigError, "YAML mapping"):
            read_config(path)

    def test_yang_rejection_raises_validation_error(self):
        path = self.write_intent("teras:underlay: {}\n")
        with patch("network.verify", return_value=False):
            with self.assertRaisesRegex(InvalidConfigError, "does not match"):
                read_config(path)

    def test_invalid_intent_does_not_initialize_docker_api(self):
        path = self.write_intent("not: [valid\n")
        with patch("network.docker.from_env") as docker_factory:
            with self.assertRaises(InvalidConfigError):
                Network(path)

        docker_factory.assert_not_called()


class RuntimeObservationTests(unittest.TestCase):
    def network_with_containers(self, containers, intent=None):
        network = Network.__new__(Network)
        network.config = intent or minimal_intent()
        network.client = SimpleNamespace(
            containers=SimpleNamespace(
                list=lambda **kwargs: containers,
            )
        )
        return network

    def test_empty_observation_ignores_unmanaged_containers(self):
        unrelated = SimpleNamespace(
            name="other-app",
            status="running",
            labels={"app": "other"},
        )
        network = self.network_with_containers([unrelated])

        snapshot = network.observe_state()

        self.assertEqual(snapshot.resources, {})

    def test_empty_network_does_not_inspect_missing_namespaces(self):
        intent = minimal_intent()
        network = self.network_with_containers([], intent)

        with patch.object(
            network,
            "_namespace",
            side_effect=AssertionError("no managed containers exist yet"),
        ):
            snapshot = network.observe_state()

        self.assertEqual(snapshot.resources, {})

    def test_shutdown_only_removes_tracked_containers(self):
        network = Network.__new__(Network)
        owned = Mock(id="owned")
        network.config = {"docker_containers": [owned]}
        network.client = Mock()
        network.access_control = None
        network._shutdown_all = Mock()
        with patch("network.asyncio.run") as run:
            network.shutdown()
        network.client.containers.list.assert_not_called()
        network._shutdown_all.assert_called_once_with([owned])
        run.assert_called_once()

    def test_static_guard_resource_is_planned_and_applied_without_topology_rebuild(self):
        intent = minimal_intent()
        intent["teras:tenants"] = [{
            "name": "csnet", "vni": 100, "hosts": [{
                "name": "PC1", "ipv4_address": "10.16.0.1/24",
                "ipv6_address": "fd00::1/64",
            }],
        }]
        intent["teras:connections"]["host-to-switch"] = [{"src": "PC1", "dst": "S1"}]
        network = self.network_with_containers([], intent)
        desired = network.desired_snapshot().resources["flood-protection:current"]
        self.assertEqual(desired["settings"]["sustained_seconds"], 2)
        self.assertTrue(desired["installed"])
        self.assertNotIn("flood-protection:current", network.observe_state().resources)
        network._install_flood_guard = Mock()
        network.apply_change(Mock(resource="flood-protection:current", action="update"))
        network._install_flood_guard.assert_called_once_with("static")

    def test_observation_includes_running_labeled_container_only(self):
        switch = SimpleNamespace(
            name="S1",
            status="running",
            labels={
                "teras.managed": "true",
                "teras.role": "switch",
                "teras.kind": "bridge",
            },
        )
        stopped = SimpleNamespace(
            name="S4",
            status="exited",
            labels={"teras.managed": "true", "teras.role": "other"},
        )
        network = self.network_with_containers([switch, stopped])

        namespace = SimpleNamespace(
            get_links=lambda **kwargs: [],
            link_lookup=lambda **kwargs: [],
            get_routes=lambda **kwargs: [],
            close=lambda: None,
        )
        with patch.object(network, "_namespace", return_value=namespace):
            snapshot = network.observe_state()

        self.assertEqual(
            snapshot.resources,
            {"container:S1": {"kind": "bridge", "name": "S1"}},
        )

    def test_stopped_managed_container_is_reported_as_drift(self):
        switch = SimpleNamespace(
            name="S1",
            status="exited",
            labels={
                "teras.managed": "true",
                "teras.role": "switch",
                "teras.kind": "bridge",
            },
        )
        network = self.network_with_containers([switch])

        snapshot = network.observe_state()

        self.assertEqual(
            snapshot.resources,
            {"container:S1": {"kind": "bridge", "name": "S1", "_drifted": True}},
        )

    def test_resource_observer_selects_fields_for_its_kind(self):
        cases = [
            ("dummy:S1", {"interface": "S1-d0"}, [("S1", "S1-d0")]),
            (
                "bridge:startup:S1",
                {"interface": "br_startup_S1"},
                [("S1", "br_startup_S1")],
            ),
            (
                "switch-link:S1:S2",
                {"src_interface": "v0-S1", "dst_interface": "v0-S2"},
                [("S1", "v0-S1"), ("S2", "v0-S2")],
            ),
            (
                "host-link:PC1",
                {"host_interface": "v1-PC1", "switch_interface": "v1-S1"},
                [("PC1", "v1-PC1"), ("S1", "v1-S1")],
            ),
            (
                "vxlan:startup:S1",
                {"interface": "vxl_startupS1"},
                [("S1", "vxl_startupS1")],
            ),
        ]
        network = Network.__new__(Network)
        namespace = SimpleNamespace(
            get_links=lambda **kwargs: [],
            close=lambda: None,
        )

        for resource, specification, records in cases:
            with self.subTest(resource=resource):
                with patch.object(network, "_namespace", return_value=namespace):
                    self.assertFalse(
                        network._observed_resource_matches(
                            resource, specification, records
                        )
                    )

    def test_vxlan_fdb_accepts_implicit_device_vni(self):
        def entry(destination, vni, port):
            return SimpleNamespace(
                get_attr=lambda name: {
                    "NDA_DST": destination,
                    "NDA_VNI": vni,
                    "NDA_PORT": port,
                }[name]
            )

        entries = [
            entry("10.0.0.2", None, None),
            entry("10.0.0.3", None, None),
        ]

        self.assertTrue(
            Network._vxlan_fdb_matches(
                {"10.0.0.2", "10.0.0.3"}, 102, 4789, entries
            )
        )
        self.assertFalse(
            Network._vxlan_fdb_matches(
                {"10.0.0.2", "10.0.0.3"},
                102,
                4789,
                [entry("10.0.0.2", 101, None), entries[1]],
            )
        )
        self.assertFalse(
            Network._vxlan_fdb_matches(
                {"10.0.0.2", "10.0.0.3"},
                102,
                4789,
                [entry("10.0.0.2", None, 8472), entries[1]],
            )
        )

    def test_route_observation_normalizes_pyroute_string_destinations(self):
        switch = SimpleNamespace(
            name="S1",
            status="running",
            labels={
                "teras.managed": "true",
                "teras.role": "switch",
                "teras.kind": "bridge",
            },
        )

        class RouteMessage:
            def get_attr(self, name):
                return "192.0.2.1" if name == "RTA_DST" else None

            def __getitem__(self, name):
                return {"proto": 4, "dst_len": 32}[name]

        route = RouteMessage()
        namespace = SimpleNamespace(
            get_links=lambda **kwargs: [],
            link_lookup=lambda **kwargs: [],
            get_routes=lambda family: [route] if family == socket.AF_INET else [],
            close=lambda: None,
        )
        network = self.network_with_containers([switch])

        with patch.object(network, "_namespace", return_value=namespace):
            snapshot = network.observe_state()

        self.assertIn("container:S1", snapshot.resources)
        self.assertFalse(any(key.startswith("route:") for key in snapshot.resources))


class YangAndRunningConfigTests(unittest.TestCase):
    def sample_intent(self):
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
            "teras:tenants": [
                {
                    "name": "csnet",
                    "vni": 100,
                    "ipv4_address": "10.16.0.0/24",
                    "ipv6_address": "fd00:2616::/64",
                    "hosts": [
                        {
                            "name": "csnet-PC1",
                            "ipv4_address": "10.16.0.1/24",
                            "ipv6_address": "fd00:2616::1/64",
                        }
                    ],
                }
            ],
            "teras:connections": {
                "host-to-switch": [{"src": "csnet-PC1", "dst": "S1"}],
                "switch-to-switch": [
                    {"src": "S1", "dst": "S2"},
                    {"src": "S1", "dst": "S3"},
                    {"src": "S2", "dst": "S3"},
                ],
            },
        }

    def test_valid_intent_and_repo_example_pass_yang_config_validation(self):
        self.assertTrue(verify(self.sample_intent(), ".env"))
        example_path = Path(__file__).resolve().parents[1] / "config" / "intent.yaml.example"
        example = yaml.safe_load(example_path.read_text(encoding="utf-8"))
        self.assertTrue(verify(example, ".env"))

    def test_controller_device_type_is_rejected_in_intent(self):
        intent = self.sample_intent()
        intent["teras:underlay"]["devices"].append({"name": "C1", "type": "controller"})
        self.assertFalse(verify(intent, ".env"))

    def test_readonly_fields_are_rejected_in_intent(self):
        cases = []
        with_controller = self.sample_intent()
        with_controller["teras:underlay"]["controller"] = {
            "name": "teras-onos",
            "ipv4_address": "10.0.0.2/24",
        }
        cases.append(("controller", with_controller))

        with_ifaces = self.sample_intent()
        with_ifaces["teras:underlay"]["devices"][0]["interfaces"] = [
            {"name": "v0-S1", "ipv4_address": "10.0.1.1/30"}
        ]
        cases.append(("device_interfaces", with_ifaces))

        with_host_vxlan = self.sample_intent()
        with_host_vxlan["teras:tenants"][0]["hosts"][0]["vxlan"] = "vxl_csnetS1"
        cases.append(("host_vxlan", with_host_vxlan))

        with_s2c = self.sample_intent()
        with_s2c["teras:connections"]["switch-to-controller"] = [
            {"src": "S1", "dst": "teras-onos"}
        ]
        cases.append(("switch_to_controller", with_s2c))

        for label, invalid in cases:
            with self.subTest(label=label):
                self.assertFalse(verify(invalid, ".env"))

    def test_openflow_running_config_requires_every_switch_connected_to_controller(self):
        config = self.sample_intent()
        config["teras:underlay"]["controller"] = {
            "name": "teras-onos",
            "ipv4_address": "10.0.0.2/24",
            "ipv6_address": "2001:2616::2/64",
            "openflow_port": 6653,
            "rest_port": 8181,
            "mgmt_network": "teras-of-mgmt",
        }
        config["teras:connections"]["switch-to-controller"] = [
            {
                "src": "S1",
                "dst": "teras-onos",
                "src_ipv4": "10.0.0.3/24",
                "src_ipv6": "2001:2616::3/64",
                "dst_ipv4": "10.0.0.2/24",
                "dst_ipv6": "2001:2616::2/64",
                "openflow_port": 6653,
            }
        ]
        self.assertFalse(verify_running_config(config, ".env"))

        config["teras:connections"]["switch-to-controller"].extend(
            [
                {
                    "src": "S2",
                    "dst": "teras-onos",
                    "src_ipv4": "10.0.0.4/24",
                    "src_ipv6": "2001:2616::4/64",
                    "dst_ipv4": "10.0.0.2/24",
                    "dst_ipv6": "2001:2616::2/64",
                    "openflow_port": 6653,
                },
                {
                    "src": "S3",
                    "dst": "teras-onos",
                    "src_ipv4": "10.0.0.5/24",
                    "src_ipv6": "2001:2616::5/64",
                    "dst_ipv4": "10.0.0.2/24",
                    "dst_ipv6": "2001:2616::2/64",
                    "openflow_port": 6653,
                },
            ]
        )
        self.assertTrue(verify_running_config(config, ".env"))

    def test_dump_running_config_exports_clean_validated_json_and_readonly_state(self):
        network = Network.__new__(Network)
        network.path_to_venv = ".env"
        network.config = deepcopy(self.sample_intent())
        network.config["docker_containers"] = [object()]
        network.config["container_names"] = [("bridge", "S1"), ("bridge", "S2")]

        network.config["teras:underlay"]["devices"][0]["dummy_address"] = "10.0.0.1/32"
        network.config["teras:underlay"]["devices"][0]["dummy_ipv6_address"] = "2001:2616::1/128"
        network._record_device_interface(
            "S1",
            "v0-S1",
            ipv4_address="10.0.0.129/30",
            ipv6_address="2001:2616:0:1::1/64",
        )
        network._record_device_interface("S1", "vxl_csnetS1")
        network._record_host_runtime_info(
            "csnet-PC1",
            interface="v1-csnet-PC1",
            mac="5e:af:1f:aa:b9:44",
            vxlan="vxl_csnetS1",
            vni=100,
        )

        with tempfile.TemporaryDirectory() as tmpdir:
            out_path = Path(tmpdir) / "running_config.txt"
            exported = network.dump_running_config(str(out_path))
            disk_payload = yaml.safe_load(out_path.read_text(encoding="utf-8"))

        self.assertEqual(exported, disk_payload)
        self.assertNotIn("docker_containers", disk_payload)
        self.assertNotIn("container_names", disk_payload)
        host = disk_payload["teras:tenants"][0]["hosts"][0]
        self.assertEqual(host["interface"], "v1-csnet-PC1")
        self.assertEqual(host["ipv4_address"], "10.16.0.1/24")
        self.assertEqual(host["ipv6_address"], "fd00:2616::1/64")
        self.assertEqual(host["vxlan"], "vxl_csnetS1")
        self.assertEqual(host["vni"], 100)
        self.assertTrue(verify_running_config(disk_payload, ".env"))

    def test_openflow_configure_ovs_switches_populates_controller_and_s2c_links(self):
        of_net = OpenFlowNetwork.__new__(OpenFlowNetwork)
        of_net.path_to_venv = ".env"
        of_net.config = deepcopy(self.sample_intent())
        of_net.switch_to_dpid = {}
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
        for idx, dev in enumerate(of_net.config["teras:underlay"]["devices"], start=3):
            dev["mgmt_ipv4"] = f"10.0.0.{idx}/24"
            dev["mgmt_ipv6"] = f"2001:2616::{idx}/64"

        fake_container = SimpleNamespace(attrs={"State": {"Pid": 0}})
        of_net.client = SimpleNamespace(
            containers=SimpleNamespace(get=lambda name: fake_container)
        )

        with patch("openflow_network.configure_ovs_bridge"):
            of_net._configure_ovs_switches()

        with tempfile.TemporaryDirectory() as tmpdir:
            out_path = Path(tmpdir) / "running_config.txt"
            payload = of_net.dump_running_config(str(out_path))

        self.assertEqual(payload["teras:underlay"]["controller"]["name"], "teras-onos")
        s2c = payload["teras:connections"]["switch-to-controller"]
        self.assertEqual(
            [(c["src"], c["dst"]) for c in s2c],
            [("S1", "teras-onos"), ("S2", "teras-onos"), ("S3", "teras-onos")],
        )
        self.assertEqual(
            payload["teras:underlay"]["devices"][0]["interfaces"][0],
            {"name": "eth0", "ipv4_address": "10.0.0.3/24", "ipv6_address": "2001:2616::3/64"},
        )

    def test_openflow_running_config_yaml_contains_standardized_runtime_fields(self):
        config = self.sample_intent()
        config["teras:underlay"]["controller"] = {
            "name": "teras-onos",
            "ipv4_address": "10.0.0.2/24",
            "ipv6_address": "2001:2616::2/64",
            "openflow_port": 6653,
            "rest_port": 8181,
            "mgmt_network": "teras-of-mgmt",
        }
        config["teras:underlay"]["devices"][0].update(
            {
                "dummy_address": "10.0.0.1/32",
                "dummy_ipv6_address": "2001:2616::1/128",
                "mgmt_ipv4": "10.0.0.3/24",
                "mgmt_ipv6": "2001:2616::3/64",
                "dpid": "of:0000000000000001",
                "interfaces": [
                    {
                        "name": "v0-S1",
                        "ipv4_address": "10.0.0.129/30",
                        "ipv6_address": "2001:2616:0:1::1/64",
                        "mac": "02:00:00:00:00:01",
                    }
                ],
            }
        )
        config["teras:connections"]["switch-to-controller"] = [
            {
                "src": "S1",
                "dst": "teras-onos",
                "src_ipv4": "10.0.0.3/24",
                "src_ipv6": "2001:2616::3/64",
                "dst_ipv4": "10.0.0.2/24",
                "dst_ipv6": "2001:2616::2/64",
                "openflow_port": 6653,
            },
            {
                "src": "S2",
                "dst": "teras-onos",
                "src_ipv4": "10.0.0.4/24",
                "src_ipv6": "2001:2616::4/64",
                "dst_ipv4": "10.0.0.2/24",
                "dst_ipv6": "2001:2616::2/64",
                "openflow_port": 6653,
            },
            {
                "src": "S3",
                "dst": "teras-onos",
                "src_ipv4": "10.0.0.5/24",
                "src_ipv6": "2001:2616::5/64",
                "dst_ipv4": "10.0.0.2/24",
                "dst_ipv6": "2001:2616::2/64",
                "openflow_port": 6653,
            },
        ]
        config["teras:tenants"][0]["hosts"][0].update(
            {
                "interface": "v1-csnet-PC1",
                "mac": "02:00:00:00:00:11",
                "vxlan": "vni-100",
                "vni": 100,
            }
        )

        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "running_config.yaml"
            network = Network.__new__(Network)
            network.path_to_venv = ".env"
            network.config = config
            exported = network.dump_running_config(str(path))
            loaded = yaml.safe_load(path.read_text(encoding="utf-8"))

        self.assertEqual(exported, loaded)
        self.assertEqual(
            loaded["teras:underlay"]["devices"][0]["interfaces"][0]["mac"],
            "02:00:00:00:00:01",
        )
        self.assertEqual(
            loaded["teras:tenants"][0]["hosts"][0]["mac"],
            "02:00:00:00:00:11",
        )
        self.assertTrue(verify_running_config(loaded, ".env"))

    def test_openflow_policy_snapshot_tracks_containers_and_flow_hash(self):
        network = OpenFlowNetwork.__new__(OpenFlowNetwork)
        network.config = deepcopy(self.sample_intent())
        network.config["teras:acls"] = [
            {
                "name": "block-one",
                "src": "csnet-PC1",
                "dst": "csnet-PC3",
                "action": "block",
            }
        ]
        network.config["teras:connections"]["s2s_detailed"] = [
            {"src": "S1", "dst": "S2"},
            {"src": "S1", "dst": "S3"},
            {"src": "S2", "dst": "S3"},
        ]
        network.config["teras:connections"]["h2s_detailed"] = [
            {"host": "csnet-PC1", "switch": "S1"}
        ]
        network._openflow_build_started = True
        network._runtime_acls = deepcopy(network.config["teras:acls"])
        network._observed_host_interfaces = Mock(return_value=network._desired_host_interfaces())
        network.controller = SimpleNamespace(
            container_name="teras-onos",
            get_app_flows=lambda: [
                {
                    "priority": 45000,
                    "timeout": 0,
                    "isPermanent": True,
                    "deviceId": "of:1",
                    "tableId": 0,
                    "state": "ADDED",
                    "selector": {
                        "criteria": [
                            {"type": "ETH_DST", "mac": "FF:FF:FF:FF:FF:FF"},
                            {"type": "IN_PORT", "port": 3},
                        ]
                    },
                    "treatment": {
                        "instructions": [{"type": "NOACTION"}],
                        "deferred": [],
                    },
                }
            ],
            compile_flows=lambda config, dpids: [
                {
                    "priority": 45000,
                    "timeout": 0,
                    "isPermanent": True,
                    "deviceId": "of:1",
                    "selector": {
                        "criteria": [
                            {"type": "IN_PORT", "port": "3"},
                            {"type": "ETH_DST", "mac": "ff:ff:ff:ff:ff:ff"},
                        ]
                    },
                    "treatment": {
                        "instructions": []
                    },
                }
            ],
        )
        network.switch_to_dpid = {"S1": "of:1", "S2": "of:2"}
        network.client = SimpleNamespace(
            containers=SimpleNamespace(
                list=lambda **kwargs: [
                    SimpleNamespace(name="teras-onos", status="running"),
                    SimpleNamespace(name="S1", status="running"),
                    SimpleNamespace(name="S2", status="running"),
                    SimpleNamespace(name="csnet-PC1", status="running"),
                ]
            )
        )

        desired = network.desired_snapshot()
        actual = network.observe_state()

        self.assertEqual(desired.resources.keys(), actual.resources.keys())
        self.assertEqual(
            desired.resources["openflow-policy:current"]["flow_hash"],
            actual.resources["openflow-policy:current"]["flow_hash"],
        )
        self.assertEqual(
            actual.resources["openflow-policy:current"]["containers"]["S1"],
            "running",
        )
        self.assertEqual(
            actual.resources["openflow-policy:current"]["switch-to-switch"],
            [
                {"src": "S1", "dst": "S2"},
                {"src": "S1", "dst": "S3"},
                {"src": "S2", "dst": "S3"},
            ],
        )
        self.assertEqual(
            desired.resources["openflow-policy:current"]["switch-to-switch"],
            [
                {"src": "S1", "dst": "S2"},
                {"src": "S1", "dst": "S3"},
                {"src": "S2", "dst": "S3"},
            ],
        )

    def test_openflow_snapshots_keep_intent_and_runtime_topology_separate(self):
        network = OpenFlowNetwork.__new__(OpenFlowNetwork)
        network.config = self.sample_intent()
        network._runtime_acls = []
        network._openflow_build_started = False
        desired = network.desired_snapshot().resources["openflow-policy:current"]
        self.assertEqual(desired["host-to-switch"], [{"src": "csnet-PC1", "dst": "S1"}])
        self.assertEqual(desired["host_interfaces"]["csnet-PC1"], {
            "interface": "v3-csnet-PC1", "up": True,
            "ipv4": ["10.16.0.1/24"], "ipv6": ["fd00:2616::1/64"],
        })
        self.assertEqual(network.observe_state().resources, {})

        network._openflow_build_started = True
        network.config["teras:connections"]["h2s_detailed"] = [
            {"host": "csnet-PC1", "switch": "S2"}
        ]
        network.config["teras:connections"]["s2s_detailed"] = deepcopy(
            network.config["teras:connections"]["switch-to-switch"]
        )
        network.controller = SimpleNamespace(container_name="teras-onos", get_app_flows=Mock())
        network.client = SimpleNamespace(containers=SimpleNamespace(list=lambda **kwargs: []))
        network._observed_host_interfaces = Mock(return_value={"csnet-PC1": None})
        desired = network.desired_snapshot().resources["openflow-policy:current"]
        actual = network.observe_state().resources["openflow-policy:current"]
        self.assertEqual(desired["host-to-switch"], [{"src": "csnet-PC1", "dst": "S1"}])
        self.assertEqual(actual["host-to-switch"], [{"src": "csnet-PC1", "dst": "S2"}])
        self.assertIsNone(actual["host_interfaces"]["csnet-PC1"])
        network.controller.get_app_flows.assert_not_called()

    def test_openflow_observes_missing_and_changed_host_interfaces(self):
        network = OpenFlowNetwork.__new__(OpenFlowNetwork)
        network.config = self.sample_intent()
        expected = network._desired_host_interfaces()
        containers = {"csnet-PC1": SimpleNamespace(status="running")}
        ipr = Mock()
        network._namespace = Mock(return_value=ipr)
        network._link_by_name = Mock(return_value=None)
        self.assertEqual(network._observed_host_interfaces(containers, expected), {"csnet-PC1": None})
        link = {"index": 7, "flags": 1}
        network._link_by_name.return_value = link
        network._interface_addresses = Mock(return_value={
            "10.16.0.9/24", "fd00:2616::1/64", "fe80::1/64",
        })
        self.assertEqual(network._observed_host_interfaces(containers, expected), {
            "csnet-PC1": {
                "interface": "v3-csnet-PC1", "up": True,
                "ipv4": ["10.16.0.9/24"], "ipv6": ["fd00:2616::1/64"],
            }
        })
        link["flags"] = 0
        self.assertFalse(network._observed_host_interfaces(containers, expected)["csnet-PC1"]["up"])
        containers["csnet-PC1"].status = "exited"
        self.assertEqual(network._observed_host_interfaces(containers, expected), {"csnet-PC1": None})

    def test_openflow_interface_drift_rebuilds_but_acl_only_syncs(self):
        network = OpenFlowNetwork.__new__(OpenFlowNetwork)
        network.rebuild_openflow = Mock()
        network.reconcile_openflow = Mock()
        before = {
            "switch-to-switch": [], "host-to-switch": [],
            "host_interfaces": {"PC1": None},
        }
        after = {**before, "host_interfaces": {"PC1": {"up": True}}}
        network.apply_change(Mock(resource="openflow-policy:current", action="update", before=before, after=after))
        network.rebuild_openflow.assert_called_once_with()
        network.reconcile_openflow.assert_not_called()

    def test_openflow_desired_snapshot_tolerates_missing_runtime_host_port(self):
        network = OpenFlowNetwork.__new__(OpenFlowNetwork)
        network.config = self.sample_intent()
        network.config["teras:connections"]["s2s_detailed"] = deepcopy(
            network.config["teras:connections"]["switch-to-switch"]
        )
        network.config["teras:connections"]["h2s_detailed"] = [
            {"host": "csnet-PC1", "switch": "S1", "switch_port": "v3-S1"}
        ]
        network._runtime_acls = []
        network._openflow_build_started = True
        network.switch_to_dpid = {}
        network.controller = SimpleNamespace(container_name="teras-onos", compile_flows=Mock(side_effect=KeyError("v3-S1")))
        policy = network.desired_snapshot().resources["openflow-policy:current"]
        self.assertTrue(policy["_flow_ports_missing"])
        self.assertNotIn("flow_hash", policy)

    def test_openflow_failed_host_setup_clears_runtime_and_surfaces_error(self):
        network = OpenFlowNetwork.__new__(OpenFlowNetwork)
        network.config = self.sample_intent()
        network.config["docker_containers"] = []
        network._openflow_build_started = False
        network._link_monitor = None
        network.flood_guard = None
        network.switch_to_dpid = {}
        network.controller = Mock()
        network._validate_switch_connectivity = Mock()
        network.setup = Mock()
        network._configure_ovs_switches = Mock()
        network._configure_of_s2s_veth = Mock(return_value=3)
        network._configure_of_h2s_veth = Mock(return_value=None)
        network.config["container_names"] = []
        with patch("openflow_network.traceback.print_exception"):
            self.assertFalse(network.build_openflow())
        self.assertFalse(network._openflow_build_started)
        self.assertIn("Could not configure OpenFlow host interfaces", str(network._build_error))
        network.controller.stop.assert_called_once()

    def test_openflow_flood_settings_change_does_not_rebuild(self):
        network = OpenFlowNetwork.__new__(OpenFlowNetwork)
        network._install_flood_guard = Mock()
        network.rebuild_openflow = Mock()
        network.reconcile_openflow = Mock()
        network.apply_change(Mock(resource="flood-protection:current", action="update"))
        network._install_flood_guard.assert_called_once_with("openflow")
        network.rebuild_openflow.assert_not_called()
        network.reconcile_openflow.assert_not_called()

    def test_openflow_policy_update_reconciles_acl_only(self):
        network = OpenFlowNetwork.__new__(OpenFlowNetwork)
        network.reconcile_openflow = Mock(return_value=3)
        before = {
            "switch-to-switch": [{"src": "S1", "dst": "S2"}],
            "host-to-switch": [{"src": "PC1", "dst": "S1"}],
            "acls": [],
        }
        after = {**before, "acls": [{"name": "block-one"}]}

        network.apply_change(
            Mock(
                resource="openflow-policy:current",
                action="update",
                before=before,
                after=after,
            )
        )

        network.reconcile_openflow.assert_called_once_with()

    def test_openflow_policy_update_rebuilds_for_topology_changes(self):
        network = OpenFlowNetwork.__new__(OpenFlowNetwork)
        network.rebuild_openflow = Mock()

        network.apply_change(
            Mock(
                resource="openflow-policy:current",
                action="update",
                before={"switch-to-switch": [], "host-to-switch": []},
                after={
                    "switch-to-switch": [{"src": "S1", "dst": "S2"}],
                    "host-to-switch": [],
                },
            )
        )

        network.rebuild_openflow.assert_called_once_with()

    def test_openflow_policy_create_rebuilds_when_runtime_topology_differs(self):
        network = OpenFlowNetwork.__new__(OpenFlowNetwork)
        network._openflow_build_started = True
        network.config = deepcopy(self.sample_intent())
        network._runtime_acls = []
        network.config["teras:connections"]["s2s_detailed"] = []
        network.config["teras:connections"]["h2s_detailed"] = []
        network.rebuild_openflow = Mock()
        network.reconcile_openflow = Mock()

        network.apply_change(
            Mock(
                resource="openflow-policy:current",
                action="create",
                after=network._policy_spec(network.config),
            )
        )

        network.rebuild_openflow.assert_called_once_with()
        network.reconcile_openflow.assert_not_called()


class BackupTopologyValidationTests(unittest.TestCase):
    def _intent_with_topology(self, switch_names, links):
        return {
            "teras:underlay": {
                "ipv4_address": "10.0.0.0/8",
                "ipv6_address": "2001:2616::/48",
                "devices": [{"name": name, "type": "bridge"} for name in switch_names],
            },
            "teras:tenants": [],
            "teras:connections": {
                "host-to-switch": [],
                "switch-to-switch": [{"src": s, "dst": d} for s, d in links],
            },
        }

    def test_two_switches_are_rejected(self):
        intent = self._intent_with_topology(["S1", "S2"], [("S1", "S2")])
        self.assertFalse(verify(intent, ".env"))
        with self.assertRaisesRegex(ValueError, "At least 3 switches"):
            validate_switch_topology(
                intent["teras:underlay"]["devices"],
                intent["teras:connections"]["switch-to-switch"],
            )

    def test_switch_with_fewer_than_two_links_is_rejected(self):
        intent = self._intent_with_topology(
            ["S1", "S2", "S3"], [("S1", "S2"), ("S1", "S3")]
        )
        self.assertFalse(verify(intent, ".env"))
        with self.assertRaisesRegex(ValueError, "at least 2 links"):
            validate_switch_topology(
                intent["teras:underlay"]["devices"],
                intent["teras:connections"]["switch-to-switch"],
            )

    def test_duplicate_reverse_link_does_not_satisfy_backup_requirement(self):
        intent = self._intent_with_topology(
            ["S1", "S2", "S3"],
            [("S1", "S2"), ("S2", "S1"), ("S1", "S3"), ("S2", "S3")],
        )
        self.assertFalse(verify(intent, ".env"))
        with self.assertRaisesRegex(ValueError, "Duplicate switch-to-switch link"):
            validate_switch_topology(
                intent["teras:underlay"]["devices"],
                intent["teras:connections"]["switch-to-switch"],
            )

    def test_disconnected_triangles_are_rejected(self):
        intent = self._intent_with_topology(
            ["S1", "S2", "S3", "S4", "S5", "S6"],
            [
                ("S1", "S2"), ("S1", "S3"), ("S2", "S3"),
                ("S4", "S5"), ("S4", "S6"), ("S5", "S6"),
            ],
        )
        self.assertFalse(verify(intent, ".env"))
        with self.assertRaisesRegex(ValueError, "connected"):
            validate_switch_topology(
                intent["teras:underlay"]["devices"],
                intent["teras:connections"]["switch-to-switch"],
            )

    def test_bridge_link_without_backup_path_is_rejected(self):
        # Two triangles joined by a single bridge S3-S4: every switch has degree >= 2,
        # but S3-S4 has no backup path if it fails.
        intent = self._intent_with_topology(
            ["S1", "S2", "S3", "S4", "S5", "S6"],
            [
                ("S1", "S2"), ("S1", "S3"), ("S2", "S3"),
                ("S3", "S4"),
                ("S4", "S5"), ("S4", "S6"), ("S5", "S6"),
            ],
        )
        self.assertFalse(verify(intent, ".env"))
        with self.assertRaisesRegex(ValueError, "bridge"):
            validate_switch_topology(
                intent["teras:underlay"]["devices"],
                intent["teras:connections"]["switch-to-switch"],
            )

    def test_valid_three_switch_triangle_and_four_switch_ring_pass(self):
        triangle = self._intent_with_topology(
            ["S1", "S2", "S3"], [("S1", "S2"), ("S1", "S3"), ("S2", "S3")]
        )
        ring4 = self._intent_with_topology(
            ["S1", "S2", "S3", "S4"],
            [("S1", "S2"), ("S2", "S3"), ("S3", "S4"), ("S4", "S1")],
        )
        self.assertTrue(verify(triangle, ".env"))
        self.assertTrue(verify(ring4, ".env"))

    def test_runtime_builders_reject_two_switch_topology_before_setup(self):
        of_net = OpenFlowNetwork.__new__(OpenFlowNetwork)
        with self.assertRaisesRegex(ValueError, "At least 3 switches"):
            of_net._validate_switch_connectivity(
                [{"name": "S1"}, {"name": "S2"}], [["S1", "S2"]]
            )

        static_net = Network.__new__(Network)
        static_net.config = self._intent_with_topology(["S1", "S2"], [("S1", "S2")])
        static_net.config["docker_containers"] = []
        with patch.object(static_net, "setup") as setup_mock:
            ok = static_net.build_static()
        self.assertFalse(ok)
        setup_mock.assert_not_called()

    def test_static_configure_route_includes_gateway_on_backup_routes(self):
        net = Network.__new__(Network)
        ipr = Mock()
        ipr.link_lookup.side_effect = lambda ifname: [10] if ifname == "v0-S1" else [11]
        spec = {
            "switch": "S1",
            "destination": "10.0.0.2/32",
            "destination_ipv6": "2001:db8::2/128",
            "gateway_ipv4": "10.0.0.130",
            "gateway_ipv6": "2001:db8:0:1::2",
            "interface": "v0-S1",
            "backup_routes": [
                {
                    "interface": "v1-S1",
                    "gateway_ipv4": "10.0.0.134",
                    "gateway_ipv6": "2001:db8:0:2::2",
                }
            ],
        }

        net._configure_route(ipr, spec)

        backup_calls = [
            c.kwargs for c in ipr.route.call_args_list if c.kwargs.get("priority") == 200
        ]
        self.assertEqual(len(backup_calls), 2)
        self.assertEqual(backup_calls[0]["gateway"], "10.0.0.134")
        self.assertEqual(backup_calls[0]["oif"], 11)
        self.assertEqual(backup_calls[1]["gateway"], "2001:db8:0:2::2")
        self.assertEqual(backup_calls[1]["oif"], 11)

    def test_find_backup_next_hop_picks_alternate_path_avoiding_direct_link(self):
        conns = [
            {
                "src": "S1", "dst": "S2",
                "src_int_name": "v0-S1", "dst_int_name": "v0-S2",
                "src_ipv4": "10.0.0.129/30", "dst_ipv4": "10.0.0.130/30",
                "src_ipv6": "2001:db8:0:1::1/64", "dst_ipv6": "2001:db8:0:1::2/64",
            },
            {
                "src": "S1", "dst": "S3",
                "src_int_name": "v1-S1", "dst_int_name": "v1-S3",
                "src_ipv4": "10.0.0.133/30", "dst_ipv4": "10.0.0.134/30",
                "src_ipv6": "2001:db8:0:2::1/64", "dst_ipv6": "2001:db8:0:2::2/64",
            },
            {
                "src": "S3", "dst": "S2",
                "src_int_name": "v2-S3", "dst_int_name": "v2-S2",
                "src_ipv4": "10.0.0.137/30", "dst_ipv4": "10.0.0.138/30",
                "src_ipv6": "2001:db8:0:3::1/64", "dst_ipv6": "2001:db8:0:3::2/64",
            },
        ]
        hop = Network._find_backup_next_hop("S1", "S2", conns)
        self.assertEqual(hop, ("v1-S1", "10.0.0.134/30", "2001:db8:0:2::2/64"))


if __name__ == "__main__":
    unittest.main()
