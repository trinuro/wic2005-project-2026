import copy
import unittest
from unittest.mock import Mock, patch

from change_pipeline import (
    Change,
    ChangePipeline,
    ChangePlan,
    NetworkSnapshot,
    StalePlanError,
    apply_plan,
    build_desired_state,
    create_plan,
    format_plan,
    verify_network,
)


def sample_intent():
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
        "teras:tenants": [
            {
                "name": "startup",
                "vni": 100,
                "hosts": [
                    {
                        "name": "PC1",
                        "ipv4_address": "10.16.0.1/24",
                        "ipv6_address": "fd00::1/64",
                    }
                ],
            },
            {
                "name": "research",
                "vni": 101,
                "hosts": [
                    {
                        "name": "PC2",
                        "ipv4_address": "10.16.0.1/24",
                        "ipv6_address": "fd00::1/64",
                    }
                ],
            },
        ],
        "teras:connections": {
            "switch-to-switch": [
                {"src": "S1", "dst": "S2"},
                {"src": "S1", "dst": "S3"},
                {"src": "S2", "dst": "S3"},
            ],
            "host-to-switch": [
                {"src": "PC1", "dst": "S1"},
                {"src": "PC2", "dst": "S2"},
            ],
        },
    }


class DesiredStateTests(unittest.TestCase):
    def test_build_is_pure_and_preserves_overlapping_tenant_addresses(self):
        intent = sample_intent()
        intent["teras:tenants"][0]["hosts"][0]["ipv6_address"] = (
            "FD00:0:0:0:0:0:0:1/64"
        )
        original = copy.deepcopy(intent)

        snapshot = build_desired_state(intent)

        self.assertEqual(intent, original)
        startup = snapshot.resources["host-link:PC1"]
        research = snapshot.resources["host-link:PC2"]
        self.assertEqual(startup["ipv4_address"], research["ipv4_address"])
        self.assertEqual(startup["ipv6_address"], "fd00::1/64")
        self.assertNotEqual(
            snapshot.resources["vxlan:startup:S1"]["vni"],
            snapshot.resources["vxlan:research:S1"]["vni"],
        )

    def test_identical_snapshots_produce_no_changes(self):
        snapshot = NetworkSnapshot({"container:S1": {"kind": "bridge"}})

        self.assertEqual(create_plan(snapshot, snapshot), ChangePlan())
        self.assertEqual(format_plan(ChangePlan()), "No changes")

    def test_single_difference_has_stable_plan_order_and_format(self):
        desired = NetworkSnapshot(
            {
                "container:S1": {"kind": "bridge"},
                "container:S2": {"kind": "bridge"},
            }
        )
        actual = NetworkSnapshot({"container:S1": {"kind": "controller"}})

        first = create_plan(desired, actual)
        second = create_plan(desired, actual)

        self.assertEqual(first, second)
        self.assertEqual(
            first.changes,
            [
                Change(
                    "update",
                    "container:S1",
                    {"kind": "controller"},
                    {"kind": "bridge"},
                ),
                Change("create", "container:S2", None, {"kind": "bridge"}),
            ],
        )
        self.assertEqual(format_plan(first), format_plan(second))

    def test_create_plan_orders_dependencies_before_consumers(self):
        desired = build_desired_state(sample_intent())

        plan = create_plan(desired, NetworkSnapshot())
        resource_kinds = [change.resource.split(":", 1)[0] for change in plan.changes]

        self.assertEqual(resource_kinds[0], "container")
        self.assertLess(resource_kinds.index("dummy"), resource_kinds.index("bridge"))
        self.assertLess(resource_kinds.index("bridge"), resource_kinds.index("host-link"))
        self.assertLess(resource_kinds.index("vxlan"), resource_kinds.index("route"))

    def test_routes_use_neighbor_link_addresses_as_gateways(self):
        desired = build_desired_state(sample_intent())

        route = desired.resources["route:S1:10.0.0.2"]

        self.assertEqual(route["gateway_ipv4"], "10.0.0.130")
        self.assertEqual(route["gateway_ipv6"], "2001:db8:0:1::2")
        self.assertEqual(
            route["backup_routes"],
            [
                {
                    "interface": "v1-S1",
                    "gateway_ipv4": "10.0.0.134",
                    "gateway_ipv6": "2001:db8:0:2::2",
                }
            ],
        )

    def test_changed_bridge_replans_attached_tenant_resources(self):
        desired = build_desired_state(sample_intent())
        actual_resources = copy.deepcopy(desired.resources)
        actual_resources["bridge:startup:S1"]["_drifted"] = True

        plan = create_plan(desired, NetworkSnapshot(actual_resources))

        changes = {change.resource: change.action for change in plan.changes}
        self.assertEqual(changes["bridge:startup:S1"], "update")
        self.assertEqual(changes["host-link:PC1"], "update")
        self.assertEqual(changes["vxlan:startup:S1"], "update")

    def test_build_desired_state_rejects_two_switch_topology(self):
        intent = sample_intent()
        intent["teras:underlay"]["devices"] = intent["teras:underlay"]["devices"][:2]
        intent["teras:connections"]["switch-to-switch"] = [{"src": "S1", "dst": "S2"}]

        with self.assertRaisesRegex(ValueError, "At least 3 switches"):
            build_desired_state(intent)


class PipelineOperationTests(unittest.TestCase):
    def test_empty_apply_makes_no_network_api_calls(self):
        network = Mock()

        result = apply_plan(network, ChangePlan())

        self.assertEqual(result.applied, [])
        network.apply_change.assert_not_called()

    def test_apply_removes_old_resources_before_ordered_creation(self):
        events = []
        network = Mock()
        network.apply_change.side_effect = lambda change: events.append(
            (change.action, change.resource)
        )
        plan = ChangePlan(
            [
                Change("create", "bridge:tenant:S1", None, {"interface": "br_tenant_S1"}),
                Change("delete", "route:S1:10.0.0.2", {"switch": "S1"}, None),
                Change(
                    "update",
                    "host-link:PC1",
                    {"host": "PC1"},
                    {"host": "PC1", "switch": "S2"},
                ),
            ]
        )

        result = apply_plan(network, plan)

        self.assertEqual(
            events,
            [
                ("delete", "route:S1:10.0.0.2"),
                ("delete", "host-link:PC1"),
                ("create", "bridge:tenant:S1"),
                ("create", "host-link:PC1"),
            ],
        )
        self.assertEqual(len(result.applied), 3)

    def test_pipeline_validates_before_constructing_network(self):
        validated_intent = sample_intent()
        factory = Mock()
        with patch("change_pipeline.read_config", return_value=validated_intent) as loader:
            ChangePipeline("intent.yaml", ".env", factory)

        loader.assert_called_once_with("intent.yaml", ".env")
        factory.assert_called_once_with(validated_config=validated_intent)

    def test_replace_intent_preserves_runtime_details(self):
        intent = sample_intent()
        network = Mock()
        network.config = copy.deepcopy(intent)
        network.config["docker_containers"] = ["container-object"]
        network.config["teras:underlay"]["controller"] = {
            "name": "teras-onos"
        }
        network.config["teras:underlay"]["devices"][0]["dpid"] = "of:1"
        network.config["teras:tenants"][0]["hosts"][0]["mac"] = "02:00:00:00:00:01"
        network.desired_snapshot.return_value = NetworkSnapshot()
        with patch("change_pipeline.read_config", return_value=intent):
            pipeline = ChangePipeline(
                "intent.yaml",
                ".env",
                network_factory=Mock(return_value=network),
            )

        updated = copy.deepcopy(intent)
        updated["teras:acls"] = [
            {
                "name": "block-one",
                "src": "PC1",
                "dst": "PC2",
                "action": "block",
            }
        ]
        pipeline.replace_intent(updated)

        self.assertEqual(
            pipeline.network.config["docker_containers"],
            ["container-object"],
        )
        self.assertEqual(
            pipeline.network.config["teras:underlay"]["controller"]["name"],
            "teras-onos",
        )
        self.assertEqual(
            pipeline.network.config["teras:underlay"]["devices"][0]["dpid"],
            "of:1",
        )
        self.assertEqual(
            pipeline.network.config["teras:tenants"][0]["hosts"][0]["mac"],
            "02:00:00:00:00:01",
        )

    def test_validation_failure_prevents_network_construction(self):
        factory = Mock()
        with patch(
            "change_pipeline.read_config",
            side_effect=ValueError("invalid intent"),
        ):
            with self.assertRaisesRegex(ValueError, "invalid intent"):
                ChangePipeline("intent.yaml", ".env", factory)
        factory.assert_not_called()

    def test_unapproved_pipeline_plan_makes_no_network_api_calls(self):
        network = Mock()
        with patch("change_pipeline.read_config", return_value=sample_intent()):
            pipeline = ChangePipeline(
                "intent.yaml",
                ".env",
                network_factory=Mock(return_value=network),
            )

        result = pipeline.apply(ChangePlan(), approved=False)

        self.assertEqual(result.applied, [])
        network.observe_state.assert_not_called()
        network.apply_change.assert_not_called()

    def test_second_apply_with_matching_state_is_a_no_op(self):
        desired = build_desired_state(sample_intent())
        network = Mock()
        network.observe_state.return_value = desired
        with patch("change_pipeline.read_config", return_value=sample_intent()):
            pipeline = ChangePipeline(
                "intent.yaml",
                ".env",
                network_factory=Mock(return_value=network),
            )

        plan = pipeline.plan()
        result = pipeline.apply(plan, approved=True)

        self.assertEqual(plan, ChangePlan())
        self.assertEqual(result.applied, [])
        network.apply_change.assert_not_called()

    def test_pipeline_refuses_a_stale_plan(self):
        network = Mock()
        network.observe_state.return_value = NetworkSnapshot()
        with patch("change_pipeline.read_config", return_value=sample_intent()):
            pipeline = ChangePipeline(
                "intent.yaml",
                ".env",
                network_factory=Mock(return_value=network),
            )
        stale = ChangePlan([Change("create", "container:S1", None, {"name": "S1"})])

        with self.assertRaisesRegex(StalePlanError, "Runtime state changed"):
            pipeline.apply(stale, approved=True)
        network.apply_change.assert_not_called()

    def test_apply_propagates_api_failure_without_claiming_success(self):
        network = Mock()
        change = Change("create", "container:S1", None, {"kind": "bridge"})
        network.apply_change.side_effect = RuntimeError("Docker failed")

        with self.assertRaisesRegex(RuntimeError, "Docker failed"):
            apply_plan(network, ChangePlan([change]))

    def test_openflow_policy_update_is_applied_once_with_before_and_after(self):
        network = Mock()
        change = Change(
            "update", "openflow-policy:current",
            {"host_interfaces": {"PC1": None}},
            {"host_interfaces": {"PC1": {"up": True}}},
        )
        result = apply_plan(network, ChangePlan([change]))
        network.apply_change.assert_called_once_with(change)
        self.assertEqual(result.applied, [change])

    def test_flood_update_is_applied_once_without_removing_protection(self):
        network = Mock()
        change = Change("update", "flood-protection:current", {"installed": True}, {"installed": True})
        result = apply_plan(network, ChangePlan([change]))
        network.apply_change.assert_called_once_with(change)
        self.assertEqual(result.applied, [change])

    def test_verify_reports_missing_and_changed_resources(self):
        network = Mock()
        network.observe_state.return_value = NetworkSnapshot(
            {"bridge:startup:S1": {"interface": "br_startup_S1"}}
        )
        desired = NetworkSnapshot(
            {
                "bridge:startup:S1": {"interface": "br_startup_S1", "up": True},
                "container:PC1": {"kind": "host"},
            }
        )

        result = verify_network(network, desired)

        self.assertFalse(result.matches)
        self.assertEqual(
            [difference.resource for difference in result.differences],
            ["bridge:startup:S1", "container:PC1"],
        )


if __name__ == "__main__":
    unittest.main()
