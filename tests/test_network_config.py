import tempfile
import socket
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from network import InvalidConfigError, Network, read_config


def minimal_intent():
    return {
        "teras:underlay": {
            "ipv4_address": "10.0.0.0/8",
            "ipv6_address": "2001:db8::/48",
            "devices": [{"name": "S1", "type": "bridge"}],
        },
        "teras:tenants": [],
        "teras:connections": {
            "switch-to-switch": [],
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

    def test_empty_two_switch_network_does_not_inspect_missing_namespaces(self):
        intent = minimal_intent()
        intent["teras:underlay"]["devices"].append(
            {"name": "S2", "type": "bridge"}
        )
        intent["teras:connections"]["switch-to-switch"].append(
            {"src": "S1", "dst": "S2"}
        )
        network = self.network_with_containers([], intent)

        with patch.object(
            network,
            "_namespace",
            side_effect=AssertionError("no managed containers exist yet"),
        ):
            snapshot = network.observe_state()

        self.assertEqual(snapshot.resources, {})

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
            name="S2",
            status="exited",
            labels={"teras.managed": "true", "teras.role": "other"},
        )
        network = self.network_with_containers([switch, stopped])

        namespace = SimpleNamespace(
            get_links=lambda **kwargs: [],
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
            get_routes=lambda family: [route] if family == socket.AF_INET else [],
            close=lambda: None,
        )
        network = self.network_with_containers([switch])

        with patch.object(network, "_namespace", return_value=namespace):
            snapshot = network.observe_state()

        self.assertIn("container:S1", snapshot.resources)
        self.assertFalse(any(key.startswith("route:") for key in snapshot.resources))


if __name__ == "__main__":
    unittest.main()
