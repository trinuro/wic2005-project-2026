"""Safe planning and execution of Teras network changes."""

from __future__ import annotations

import ipaddress
import json
from collections import deque
from copy import deepcopy
from dataclasses import dataclass, field
from typing import Any, Callable

from config_verification import validate_switch_topology
from network import Network, read_config


@dataclass(frozen=True)
class NetworkSnapshot:
    resources: dict[str, dict[str, Any]] = field(default_factory=dict)


@dataclass(frozen=True)
class Change:
    action: str
    resource: str
    before: dict[str, Any] | None
    after: dict[str, Any] | None


@dataclass(frozen=True)
class ChangePlan:
    changes: list[Change] = field(default_factory=list)


@dataclass(frozen=True)
class VerificationDifference:
    resource: str
    expected: dict[str, Any] | None
    actual: dict[str, Any] | None


@dataclass(frozen=True)
class VerificationResult:
    matches: bool
    differences: list[VerificationDifference] = field(default_factory=list)


@dataclass(frozen=True)
class ApplyResult:
    applied: list[Change] = field(default_factory=list)


class StalePlanError(RuntimeError):
    pass


def _named_resource(kind: str, *parts: str) -> str:
    return ":".join((kind, *parts))


def build_desired_state(intent: dict[str, Any]) -> NetworkSnapshot:
    """Derive a deterministic resource map without modifying intent."""
    resources: dict[str, dict[str, Any]] = {}
    underlay = intent["teras:underlay"]
    devices = underlay["devices"]
    tenants = intent["teras:tenants"]
    connections = intent["teras:connections"]
    validate_switch_topology(devices, connections["switch-to-switch"])
    switches = [device["name"] for device in devices]

    for device in devices:
        name = device["name"]
        if device["type"] not in ("bridge", "switch"):
            raise ValueError(f"Unsupported underlay device type: {device['type']}")
        resources[_named_resource("container", name)] = {
            "kind": device["type"],
            "name": name,
        }
    for tenant in tenants:
        for host in tenant["hosts"]:
            name = host["name"]
            resources[_named_resource("container", name)] = {
                "kind": "host",
                "name": name,
            }

    ipv4_underlay = ipaddress.ip_network(underlay["ipv4_address"])
    loopback4 = next(ipv4_underlay.subnets(new_prefix=25))
    ipv6_underlay = ipaddress.ip_network(underlay["ipv6_address"])
    ipv6_subnets = ipv6_underlay.subnets(new_prefix=64)
    loopback6 = next(ipv6_subnets)
    dummy_addresses: dict[str, tuple[str, str]] = {}
    for index, name in enumerate(switches, start=1):
        addresses = (f"{loopback4[index]}/32", f"{loopback6[index]}/128")
        dummy_addresses[name] = addresses
        resources[_named_resource("dummy", name)] = {
            "interface": f"{name}-d0",
            "ipv4_address": addresses[0],
            "ipv6_address": addresses[1],
        }

    for tenant in tenants:
        for switch in switches:
            name = f"br_{tenant['name']}_{switch}"
            resources[_named_resource("bridge", tenant["name"], switch)] = {
                "interface": name,
                "switch": switch,
                "tenant": tenant["name"],
            }

    ipv4_links = ipv4_underlay.subnets(new_prefix=30)
    for _ in range(2 ** (30 - 25)):
        next(ipv4_links)
    ipv6_links = ipv6_underlay.subnets(new_prefix=64)
    next(ipv6_links)
    link_interfaces: dict[str, list[dict[str, str]]] = {
        switch: [] for switch in switches
    }
    for index, connection in enumerate(connections["switch-to-switch"]):
        src, dst = connection["src"], connection["dst"]
        subnet4, subnet6 = next(ipv4_links), next(ipv6_links)
        src_name, dst_name = f"v{index}-{src}", f"v{index}-{dst}"
        link = {
            "src": src,
            "dst": dst,
            "src_interface": src_name,
            "dst_interface": dst_name,
            "src_ipv4": f"{subnet4[1]}/30",
            "dst_ipv4": f"{subnet4[2]}/30",
            "src_ipv6": f"{subnet6[1]}/64",
            "dst_ipv6": f"{subnet6[2]}/64",
        }
        resources[_named_resource("switch-link", src, dst)] = link
        link_interfaces[src].append(
            {
                "name": src_name,
                "peer": dst,
                "gateway_ipv4": link["dst_ipv4"],
                "gateway_ipv6": link["dst_ipv6"],
            }
        )
        link_interfaces[dst].append(
            {
                "name": dst_name,
                "peer": src,
                "gateway_ipv4": link["src_ipv4"],
                "gateway_ipv6": link["src_ipv6"],
            }
        )

    host_tenants = {
        host["name"]: tenant["name"]
        for tenant in tenants
        for host in tenant["hosts"]
    }
    host_details = {
        host["name"]: host
        for tenant in tenants
        for host in tenant["hosts"]
    }
    for index, connection in enumerate(connections["host-to-switch"], start=len(connections["switch-to-switch"])):
        src, dst = connection["src"], connection["dst"]
        host = src if src in host_tenants else dst
        switch = dst if host == src else src
        tenant = host_tenants[host]
        host_config = host_details[host]
        resources[_named_resource("host-link", host)] = {
            "host": host,
            "switch": switch,
            "tenant": tenant,
            "host_interface": f"v{index}-{host}",
            "switch_interface": f"v{index}-{switch}",
            "bridge": f"br_{tenant}_{switch}",
            "ipv4_address": str(ipaddress.ip_interface(host_config["ipv4_address"])),
            "ipv6_address": str(ipaddress.ip_interface(host_config["ipv6_address"])),
        }

    for tenant in tenants:
        for switch in switches:
            resources[_named_resource("vxlan", tenant["name"], switch)] = {
                "interface": f"vxl_{tenant['name']}{switch}",
                "switch": switch,
                "tenant": tenant["name"],
                "vni": tenant["vni"],
                "local_ipv4": dummy_addresses[switch][0].split("/")[0],
                "local_ipv6": dummy_addresses[switch][1].split("/")[0],
                "peers": {
                    peer: {
                        "ipv4": dummy_addresses[peer][0].split("/")[0],
                        "ipv6": dummy_addresses[peer][1].split("/")[0],
                    }
                    for peer in switches
                    if peer != switch
                },
            }

    for switch in switches:
        neighbors = link_interfaces[switch]
        for destination in switches:
            if destination == switch:
                continue
            primary = next(
                (link for link in neighbors if link["peer"] == destination),
                None,
            )
            if primary is None:
                continue
            backup_link = _find_backup_link(switch, destination, link_interfaces)
            backup_routes = (
                [
                    {
                        "interface": backup_link["name"],
                        "gateway_ipv4": backup_link["gateway_ipv4"].split("/")[0],
                        "gateway_ipv6": backup_link["gateway_ipv6"].split("/")[0],
                    }
                ]
                if backup_link is not None
                else []
            )
            resources[
                _named_resource(
                    "route", switch, dummy_addresses[destination][0].split("/")[0]
                )
            ] = {
                "switch": switch,
                "destination": dummy_addresses[destination][0],
                "destination_ipv6": dummy_addresses[destination][1],
                "gateway_ipv4": primary["gateway_ipv4"].split("/")[0],
                "gateway_ipv6": primary["gateway_ipv6"].split("/")[0],
                "interface": primary["name"],
                "backup_routes": backup_routes,
            }

    return NetworkSnapshot(resources=resources)


def _find_backup_link(
    src_switch: str,
    dst_switch: str,
    link_interfaces: dict[str, list[dict[str, str]]],
) -> dict[str, str] | None:
    """Find the first-hop neighbor link from src_switch to dst_switch avoiding the direct edge."""
    queue: deque[tuple[str, dict[str, str] | None]] = deque([(src_switch, None)])
    visited = {src_switch}
    while queue:
        curr, first_link = queue.popleft()
        for link in link_interfaces.get(curr, []):
            nxt = link["peer"]
            if curr == src_switch and nxt == dst_switch:
                continue
            hop = first_link or link
            if nxt == dst_switch:
                return hop
            if nxt not in visited:
                visited.add(nxt)
                queue.append((nxt, hop))
    return None


def create_plan(desired: NetworkSnapshot, actual: NetworkSnapshot) -> ChangePlan:
    changes = []
    resource_ids = set(desired.resources) | set(actual.resources)
    for resource in resource_ids:
        before = actual.resources.get(resource)
        after = desired.resources.get(resource)
        if before == after:
            continue
        action = "create" if before is None else "delete" if after is None else "update"
        changes.append(Change(action, resource, before, after))
    planned = {change.resource: change for change in changes}
    pending = list(changes)
    while pending:
        parent = pending.pop()
        for resource, specification in desired.resources.items():
            if (
                resource in planned
                or resource not in actual.resources
                or not _depends_on(parent, resource, specification)
            ):
                continue
            dependent = Change(
                "update",
                resource,
                actual.resources[resource],
                specification,
            )
            planned[resource] = dependent
            changes.append(dependent)
            pending.append(dependent)
    changes.sort(
        key=lambda change: (
            0 if change.action == "delete" else 1,
            *_change_order(change, deleting=change.action == "delete"),
        )
    )
    return ChangePlan(changes)


def _depends_on(parent: Change, resource: str, specification: dict[str, Any]) -> bool:
    parent_kind = parent.resource.split(":", 1)[0]
    parent_before = parent.before or {}
    parent_after = parent.after or {}
    parent_specs = (parent_before, parent_after)
    kind = resource.split(":", 1)[0]

    if parent_kind == "container":
        name = parent.resource.split(":", 1)[1]
        if kind == "dummy":
            return resource == _named_resource("dummy", name)
        if kind == "bridge":
            return specification.get("switch") == name
        if kind == "switch-link":
            return name in (specification.get("src"), specification.get("dst"))
        if kind == "host-link":
            return name in (specification.get("host"), specification.get("switch"))
        if kind == "vxlan":
            return specification.get("switch") == name
        if kind == "route":
            return specification.get("switch") == name
        return False

    if parent_kind == "dummy":
        switch = parent.resource.split(":")[1]
        return kind == "vxlan" and specification.get("switch") == switch

    if parent_kind == "bridge":
        return (
            kind == "host-link"
            and any(
                specification.get("bridge") == parent_spec.get("interface")
                for parent_spec in parent_specs
            )
        ) or (
            kind == "vxlan"
            and any(
                specification.get("tenant") == parent_spec.get("tenant")
                and specification.get("switch") == parent_spec.get("switch")
                for parent_spec in parent_specs
            )
        )

    if parent_kind == "switch-link" and kind == "route":
        changed_interfaces = {
            interface
            for parent_spec in parent_specs
            for interface in (
                parent_spec.get("src_interface"),
                parent_spec.get("dst_interface"),
            )
            if interface
        }
        route_interfaces = {specification.get("interface")} | {
            backup.get("interface")
            for backup in specification.get("backup_routes", [])
            if backup.get("interface")
        }
        return bool(changed_interfaces & route_interfaces)

    return False


def _change_order(change: Change, deleting: bool) -> tuple[int, str]:
    create_order = {
        "container": 0,
        "dummy": 1,
        "bridge": 2,
        "switch-link": 3,
        "host-link": 3,
        "vxlan": 4,
        "route": 5,
        "flood-protection": 6,
    }
    rank = create_order.get(change.resource.split(":", 1)[0], 99)
    return (-rank if deleting else rank, change.resource)


def format_plan(plan: ChangePlan) -> str:
    if not plan.changes:
        return "No changes"
    return "\n".join(
        f"{change.action.upper()} {change.resource}: "
        f"{json.dumps(change.before, sort_keys=True)} -> "
        f"{json.dumps(change.after, sort_keys=True)}"
        for change in plan.changes
    )


def apply_plan(network: Network, plan: ChangePlan) -> ApplyResult:
    applied = []
    aggregate_updates = {
        change.resource
        for change in plan.changes
        if change.action == "update"
        and change.resource in ("openflow-policy:current", "flood-protection:current")
    }
    ordered_deletions = sorted(
        (
            change for change in plan.changes
            if change.action in ("delete", "update") and change.resource not in aggregate_updates
        ),
        key=lambda change: _change_order(change, deleting=True),
    )
    for change in ordered_deletions:
        network.apply_change(
            Change("delete", change.resource, change.before, None)
        )
        if change.action == "delete":
            applied.append(change)

    ordered_creations = sorted(
        (
            change for change in plan.changes
            if change.action in ("create", "update") and change.resource not in aggregate_updates
        ),
        key=lambda change: _change_order(change, deleting=False),
    )
    for change in ordered_creations:
        network.apply_change(Change("create", change.resource, None, change.after))
        applied.append(change)
    for change in plan.changes:
        if change.action == "update" and change.resource in aggregate_updates:
            network.apply_change(change)
            applied.append(change)
    return ApplyResult(applied)


def verify_network(network: Network, desired: NetworkSnapshot) -> VerificationResult:
    actual = network.observe_state()
    differences = []
    for resource in sorted(set(desired.resources) | set(actual.resources)):
        expected = desired.resources.get(resource)
        observed = actual.resources.get(resource)
        if expected != observed:
            differences.append(VerificationDifference(resource, expected, observed))
    return VerificationResult(matches=not differences, differences=differences)


class ChangePipeline:
    def __init__(
        self,
        intent_file: str = "config/intent.yaml",
        path_to_venv: str = ".env",
        network_factory: Callable[..., Network] = Network,
        ipv4_underlay: bool = True,
    ):
        self.intent = read_config(intent_file, path_to_venv)
        self.network = network_factory(validated_config=self.intent)
        self.network.ipv4_underlay = ipv4_underlay
        self.desired = self._build_desired_state()

    def _build_desired_state(self) -> NetworkSnapshot:
        builder = getattr(self.network, "desired_snapshot", None)
        if builder is not None:
            snapshot = builder()
            if isinstance(snapshot, NetworkSnapshot):
                return snapshot
        return build_desired_state(self.intent)

    def replace_intent(self, intent: dict[str, Any]) -> None:
        """Replace the active desired intent without discarding runtime state."""
        validated = deepcopy(intent)
        current_config = self.network.config
        runtime_connection_fields = {
            "s2s_detailed",
            "h2s_detailed",
            "switch-to-controller",
        }
        merged = deepcopy(validated)
        merged["docker_containers"] = current_config.get("docker_containers", [])
        merged["container_names"] = current_config.get("container_names", [])
        for key in ("teras:underlay", "teras:tenants", "teras:connections"):
            if key not in current_config:
                continue
            if key == "teras:connections":
                merged.setdefault(key, {})
                for detail in runtime_connection_fields:
                    if detail in current_config[key]:
                        merged[key][detail] = deepcopy(current_config[key][detail])
            elif key == "teras:underlay":
                merged.setdefault(key, {})
                if "controller" in current_config[key]:
                    merged[key]["controller"] = deepcopy(
                        current_config[key]["controller"]
                    )
                for device in merged[key].get("devices", []):
                    current_devices = {
                        item["name"]: item for item in current_config[key].get("devices", [])
                    }
                    runtime_device = current_devices.get(device["name"], {})
                    for field in (
                        "dummy_address",
                        "dummy_ipv6_address",
                        "mgmt_ipv4",
                        "mgmt_ipv6",
                        "dpid",
                        "interfaces",
                    ):
                        if field in runtime_device:
                            device[field] = deepcopy(runtime_device[field])
            elif key == "teras:tenants":
                merged.setdefault(key, [])
                current_tenants = {
                    item["name"]: item for item in current_config[key]
                }
                for tenant in merged[key]:
                    current_tenant = current_tenants.get(tenant["name"], {})
                    current_hosts = {
                        item["name"]: item for item in current_tenant.get("hosts", [])
                    }
                    for host in tenant.get("hosts", []):
                        runtime_host = current_hosts.get(host["name"], {})
                        for field in ("interface", "mac", "vxlan", "vni"):
                            if field in runtime_host:
                                host[field] = deepcopy(runtime_host[field])

        self.intent = validated
        self.network.config = merged
        set_intent_config = getattr(self.network, "set_intent_config", None)
        if set_intent_config is not None:
            set_intent_config(validated)
        self.desired = self._build_desired_state()

    def plan(self) -> ChangePlan:
        return create_plan(self.desired, self.network.observe_state())

    def apply(self, plan: ChangePlan, approved: bool) -> ApplyResult:
        if not approved:
            return ApplyResult()
        current = create_plan(self.desired, self.network.observe_state())
        if current != plan:
            raise StalePlanError(
                "Runtime state changed after planning; create a new plan."
            )
        result = apply_plan(self.network, plan)
        self.desired = self._build_desired_state()
        return result

    def verify(self) -> VerificationResult:
        return verify_network(self.network, self.desired)
