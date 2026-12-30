import argparse
import hashlib
import ipaddress
import json
import socket
import threading
import traceback
import re
from copy import deepcopy
from dataclasses import asdict

import docker
import pyroute2

import flood_guard
from config_verification import validate_switch_topology
from network import Network
from openflow import (
    ONOSController,
    OpenFlowLinkMonitor,
    attach_port_to_ovs,
    configure_ovs_bridge,
    detach_port_from_ovs,
    disable_tx_checksum_offload,
    ensure_switch_image,
    read_interface_mac,
    resolve_ovs_datapath_type,
    switch_device_id,
    switch_dpid,
)


class OpenFlowNetwork(Network):
    """
    OpenFlow-managed variant of Network using Alpine+OVS switch containers
    controlled by an ONOS controller container.

    Static <-> OpenFlow runtime conversion is explicitly disallowed.
    """

    def __init__(
        self,
        intent_file: str = "config/intent.yaml",
        path_to_venv: str = ".env",
        *,
        validated_config: dict | None = None,
        switch_image: str = "teras-ovs-switch:latest",
        datapath_type: str = "auto",
    ):
        super().__init__(
            intent_file=intent_file,
            path_to_venv=path_to_venv,
            validated_config=validated_config,
        )
        self.switch_image = switch_image
        self._requested_datapath_type = datapath_type
        self.datapath_type: str | None = None
        '''self.controller = ONOSController(self.client)
        self.switch_to_dpid: dict[str, str] = {}
        self._openflow_build_started = False'''
        self.controller = ONOSController(
            self.client,
            underlay_cfg=self.config["teras:underlay"],
        )
        self.switch_to_dpid: dict[str, str] = {}
        self._openflow_build_started = False
        self._runtime_acls: list[dict] = []
        self._intent_config = deepcopy(self.config)
        self._flow_lock = threading.Lock()
        self._link_monitor: OpenFlowLinkMonitor | None = None
        self._build_error: Exception | None = None

    def build_static(self, ipv4_underlay: bool = True, *, acl_mode: str | None = None) -> bool:
        raise RuntimeError(
            "OpenFlowNetwork cannot be built or converted into a static network."
        )

    def _validate_switch_connectivity(self, devices: list[dict], switch_to_switch: list[list[str]]) -> None:
        """Verify >= 3 switches, degree >= 2 per switch, and 2-edge-connectivity."""
        validate_switch_topology(devices, switch_to_switch)

    '''def setup(self):
        """Start Alpine+OVS switch containers (on mgmt net) and Alpine hosts (net=none)."""
        client, config = self.client, self.config

        ensure_switch_image(client, self.switch_image)

        container_names = []
        for d in config["teras:underlay"]["devices"]:
            container_names.append((d["type"], d["name"]))

        for t in config["teras:tenants"]:
            for h in t["hosts"]:
                container_names.append(("host", h["name"]))

        config["container_names"] = container_names

        for host_type, host in container_names:
            try:
                if host_type in ("switch", "bridge"):
                    container = client.containers.run(
                        self.switch_image,
                        network=self.controller.mgmt_network_name,
                        privileged=True,
                        sysctls={
                            "net.ipv4.ip_forward": 1,
                            "net.ipv6.conf.all.forwarding": 1,
                        },
                        name=host,
                        detach=True,
                        tty=True,
                        remove=True,
                        labels={
                            "teras.managed": "true",
                            "teras.role": "switch",
                            "teras.resource": f"container:{host}",
                            "teras.kind": host_type,
                            "teras.mode": "openflow",
                        },
                    )
                elif host_type == "host":
                    container = client.containers.run(
                        "alpine:latest",
                        network="none",
                        name=host,
                        detach=True,
                        tty=True,
                        remove=True,
                        labels={
                            "teras.managed": "true",
                            "teras.role": "host",
                            "teras.resource": f"container:{host}",
                            "teras.kind": "host",
                            "teras.mode": "openflow",
                        },
                    )
                else:
                    raise ValueError(f"{host_type!r} not defined!")
            except docker.errors.APIError as exc:
                raise RuntimeError(f"Docker API error creating {host!r}: {exc}") from exc

            config["docker_containers"].append(container)
            print(f"[+] Built {host} ({host_type}), ID: {container.id[:8]}")'''
    def setup(self):
        """Start Alpine+OVS switches (dual-stack underlay) and Alpine hosts (net=none)."""
        client, config = self.client, self.config

        ensure_switch_image(client, self.switch_image)

        container_names = []
        for d in config["teras:underlay"]["devices"]:
            container_names.append((d["type"], d["name"]))

        for t in config["teras:tenants"]:
            for h in t["hosts"]:
                container_names.append(("host", h["name"]))

        config["container_names"] = container_names
        devices_by_name = {d["name"]: d for d in config["teras:underlay"]["devices"]}
        switch_idx = 0

        for host_type, host in container_names:
            try:
                if host_type in ("switch", "bridge"):
                    # .1 = gateway, .2 = ONOS controller, .3+ = switches
                    sw_v4 = str(self.controller.mgmt_v4_net.network_address + 3 + switch_idx)
                    sw_v6 = str(self.controller.mgmt_v6_net.network_address + 3 + switch_idx)
                    switch_idx += 1

                    networking_config = client.api.create_networking_config(
                        {
                            self.controller.mgmt_network_name: client.api.create_endpoint_config(
                                ipv4_address=sw_v4,
                                ipv6_address=sw_v6,
                            )
                        }
                    )
                    host_config = client.api.create_host_config(
                        privileged=True,
                        auto_remove=True,
                        sysctls={
                            "net.ipv4.ip_forward": 1,
                            "net.ipv6.conf.all.forwarding": 1,
                        },
                    )
                    created = client.api.create_container(
                        image=self.switch_image,
                        name=host,
                        tty=True,
                        host_config=host_config,
                        networking_config=networking_config,
                        labels={
                            "teras.managed": "true",
                            "teras.role": "switch",
                            "teras.resource": f"container:{host}",
                            "teras.kind": host_type,
                            "teras.mode": "openflow",
                        },
                    )
                    container = client.containers.get(created["Id"])
                    container.start()
                    container.reload()

                    prefix_v4 = self.controller.mgmt_v4_net.prefixlen
                    prefix_v6 = self.controller.mgmt_v6_net.prefixlen
                    devices_by_name[host]["mgmt_ipv4"] = f"{sw_v4}/{prefix_v4}"
                    devices_by_name[host]["mgmt_ipv6"] = f"{sw_v6}/{prefix_v6}"
                    print(f"[+] Built {host} ({host_type}) [{sw_v4}, {sw_v6}], ID: {container.id[:8]}")

                elif host_type == "host":
                    container = client.containers.run(
                        "alpine:latest",
                        network="none",
                        name=host,
                        detach=True,
                        tty=True,
                        remove=True,
                        labels={
                            "teras.managed": "true",
                            "teras.role": "host",
                            "teras.resource": f"container:{host}",
                            "teras.kind": "host",
                            "teras.mode": "openflow",
                        },
                    )
                    print(f"[+] Built {host} ({host_type}), ID: {container.id[:8]}")
                else:
                    raise ValueError(f"{host_type!r} not defined!")
            except docker.errors.APIError as exc:
                raise RuntimeError(f"Docker API error creating {host!r}: {exc}") from exc

            config["docker_containers"].append(container)

    @staticmethod
    def _safe_interface_mac(pid: int | None, ifname: str) -> str | None:
        if not pid:
            return None
        try:
            mac = read_interface_mac(pid, ifname)
            return mac if isinstance(mac, str) and mac else None
        except Exception:
            return None

    @staticmethod
    def _policy_spec(config: dict) -> dict:
        connections = config["teras:connections"]
        hosts = {
            host["name"] for tenant in config.get("teras:tenants", [])
            for host in tenant.get("hosts", [])
        }
        host_links = []
        for item in connections.get("host-to-switch", []):
            src, dst = item["src"], item["dst"]
            if src in hosts:
                host_links.append({"src": src, "dst": dst})
            elif dst in hosts:
                host_links.append({"src": dst, "dst": src})
            else:
                host_links.append({"src": src, "dst": dst})
        return {
            "switch-to-switch": [
                {"src": item["src"], "dst": item["dst"]}
                for item in connections.get("switch-to-switch", [])
            ],
            "host-to-switch": host_links,
            "acls": sorted(
                (
                    {
                        "name": item["name"],
                        "src": item["src"],
                        "dst": item["dst"],
                        "action": item["action"],
                    }
                    for item in config.get("teras:acls", [])
                ),
                key=lambda item: item["name"],
            ),
        }

    def _runtime_policy_spec(self) -> dict:
        connections = self.config["teras:connections"]
        return {
            "switch-to-switch": [
                {"src": item["src"], "dst": item["dst"]}
                for item in connections.get("s2s_detailed", [])
            ],
            "host-to-switch": [
                {"src": item["host"], "dst": item["switch"]}
                for item in connections.get("h2s_detailed", [])
            ],
            "acls": sorted(
                (
                    {
                        "name": item["name"],
                        "src": item["src"],
                        "dst": item["dst"],
                        "action": item["action"],
                    }
                    for item in self._runtime_acls
                ),
                key=lambda item: item["name"],
            ),
        }

    def set_intent_config(self, intent: dict) -> None:
        self._intent_config = deepcopy(intent)

    def _desired_host_interfaces(self) -> dict:
        config = self.config
        hosts = {
            host["name"]: host
            for tenant in config.get("teras:tenants", [])
            for host in tenant.get("hosts", [])
        }
        connections = config["teras:connections"]
        result = {}
        offset = len(connections.get("switch-to-switch", []))
        for index, link in enumerate(connections.get("host-to-switch", []), start=offset):
            src, dst = link["src"], link["dst"]
            host = src if src in hosts else dst if dst in hosts else None
            if host is None:
                continue
            addresses = hosts[host]
            result[host] = {
                "interface": f"v{index}-{host}",
                "up": True,
                "ipv4": [str(ipaddress.ip_interface(addresses["ipv4_address"]))],
                "ipv6": [str(ipaddress.ip_interface(addresses["ipv6_address"]))],
            }
        return result

    def _observed_host_interfaces(self, containers: dict, expected: dict) -> dict:
        observed = {}
        for host, specification in expected.items():
            container = containers.get(host)
            if container is None or container.status != "running":
                observed[host] = None
                continue
            ipr = self._namespace(host)
            try:
                link = self._link_by_name(ipr, specification["interface"])
                if link is None:
                    observed[host] = None
                    continue
                addresses = {"ipv4": set(), "ipv6": set()}
                for value in self._interface_addresses(ipr, link):
                    address = ipaddress.ip_interface(value)
                    if not address.ip.is_loopback and not address.ip.is_link_local:
                        addresses[f"ipv{address.version}"].add(str(address))
                observed[host] = {
                    "interface": specification["interface"],
                    "up": bool(link.get("flags", 0) & 1),
                    "ipv4": sorted(addresses["ipv4"]),
                    "ipv6": sorted(addresses["ipv6"]),
                }
            finally:
                ipr.close()
        return observed

    @staticmethod
    def _same_topology(desired: dict, runtime: dict) -> bool:
        return all(
            desired.get(key) == runtime.get(key)
            for key in ("switch-to-switch", "host-to-switch")
        )

    @staticmethod
    def _flow_hash(flows: list[dict]) -> str:
        normalized = []
        for flow in flows:
            criteria = []
            for criterion in flow.get("selector", {}).get("criteria", []):
                item = dict(criterion)
                if "port" in item:
                    item["port"] = str(item["port"])
                if "mac" in item:
                    item["mac"] = item["mac"].upper()
                eth_type = item.get("ethType")
                if isinstance(eth_type, str) and re.fullmatch(r"0x[0-9a-f]{1,4}", eth_type, re.I):
                    item["ethType"] = f"0x{int(eth_type, 16):04x}"
                criteria.append(item)
            instructions = []
            for instruction in flow.get("treatment", {}).get(
                "instructions", []
            ):
                item = dict(instruction)
                if item.get("type") == "NOACTION":
                    continue
                if "port" in item:
                    item["port"] = str(item["port"])
                instructions.append(item)
            normalized.append(
                {
                    "priority": flow["priority"],
                    "timeout": flow.get("timeout", 0),
                    "isPermanent": flow.get("isPermanent", True),
                    "deviceId": flow["deviceId"],
                    "selector": {
                        "criteria": sorted(
                            criteria,
                            key=lambda item: json.dumps(
                                item,
                                sort_keys=True,
                                separators=(",", ":"),
                            ),
                        )
                    },
                    "treatment": {
                        "instructions": sorted(
                            instructions,
                            key=lambda item: json.dumps(
                                item,
                                sort_keys=True,
                                separators=(",", ":"),
                            ),
                        )
                    },
                }
            )
        normalized.sort(
            key=lambda item: json.dumps(
                item,
                sort_keys=True,
                separators=(",", ":"),
            )
        )
        encoded = json.dumps(normalized, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(encoded.encode("utf-8")).hexdigest()

    def desired_snapshot(self):
        from change_pipeline import NetworkSnapshot

        policy = self._policy_spec(self.config)
        policy["host_interfaces"] = self._desired_host_interfaces()
        resources = {"openflow-policy:current": policy}
        if self._openflow_build_started and self.config.get("teras:connections", {}).get("host-to-switch"):
            resources["flood-protection:current"] = {
                "settings": asdict(flood_guard.read_settings(self.config)), "installed": True,
            }
        if self._openflow_build_started:
            policy["containers"] = {
                name: "running"
                for name in sorted(
                    {
                        self.controller.container_name,
                        *[
                            device["name"]
                            for device in self.config["teras:underlay"]["devices"]
                        ],
                        *[
                            host["name"]
                            for tenant in self.config["teras:tenants"]
                            for host in tenant["hosts"]
                        ],
                    }
                )
            }
            if self._same_topology(policy, self._runtime_policy_spec()):
                try:
                    policy["flow_hash"] = self._flow_hash(
                        self.controller.compile_flows(
                            self.config,
                            self.switch_to_dpid,
                        )
                    )
                except KeyError as error:
                    if not any(
                        item.get("switch_port") == error.args[0]
                        for item in self.config.get("teras:connections", {}).get("h2s_detailed", [])
                    ):
                        raise
                    policy["_flow_ports_missing"] = True
        return NetworkSnapshot(resources)

    def observe_state(self):
        from change_pipeline import NetworkSnapshot

        if not self._openflow_build_started:
            return NetworkSnapshot()

        policy = self._runtime_policy_spec()
        containers = {
            container.name: container
            for container in self.client.containers.list(
                all=True,
                filters={"label": "teras.mode=openflow"},
            )
        }
        expected_names = {
            self.controller.container_name,
            *[device["name"] for device in self.config["teras:underlay"]["devices"]],
            *[
                host["name"]
                for tenant in self.config["teras:tenants"]
                for host in tenant["hosts"]
            ],
        }
        policy["containers"] = {
            name: containers[name].status
            for name in sorted(expected_names)
            if name in containers
        }
        policy["host_interfaces"] = self._observed_host_interfaces(
            containers, self._desired_host_interfaces()
        )
        if self._same_topology(self._policy_spec(self.config), policy):
            try:
                policy["flow_hash"] = self._flow_hash(self.controller.get_app_flows())
            except (docker.errors.APIError, RuntimeError):
                policy["_drifted"] = True
            if any(
                interface is None or not interface.get("up")
                for interface in policy["host_interfaces"].values()
            ):
                policy["_flow_ports_missing"] = True
        resources = {"openflow-policy:current": policy}
        if self.config.get("teras:connections", {}).get("host-to-switch"):
            resources["flood-protection:current"] = self._flood_snapshot()
        return NetworkSnapshot(resources)

    def apply_change(self, change):
        if change.resource == "flood-protection:current":
            if change.action != "delete":
                self._install_flood_guard("openflow")
            return
        if change.resource != "openflow-policy:current":
            raise ValueError(f"Unsupported OpenFlow resource: {change.resource}")
        if change.action == "create":
            if self._openflow_build_started:
                desired = self._policy_spec(self.config)
                actual = self._runtime_policy_spec()
                if (
                    desired["switch-to-switch"]
                    != actual["switch-to-switch"]
                    or desired["host-to-switch"]
                    != actual["host-to-switch"]
                ):
                    self.rebuild_openflow()
                else:
                    expected = self._desired_host_interfaces()
                    containers = {
                        container.name: container
                        for container in self.client.containers.list(
                            all=True, filters={"label": "teras.mode=openflow"}
                        )
                    }
                    if self._observed_host_interfaces(containers, expected) != expected:
                        self.rebuild_openflow()
                    else:
                        self.reconcile_openflow()
            elif not self.build_openflow():
                raise RuntimeError(f"Failed to build OpenFlow network: {getattr(self, '_build_error', None)}")
            return
        if change.action == "delete":
            return
        if change.action != "update":
            raise ValueError(f"Unsupported OpenFlow change action: {change.action}")

        before = change.before or {}
        after = change.after or {}
        if (
            not self._same_topology(before, after)
            or before.get("host_interfaces") != after.get("host_interfaces")
        ):
            self.rebuild_openflow()
            return
        self.reconcile_openflow()

    def rebuild_openflow(self) -> None:
        self.shutdown()
        self.config = deepcopy(self._intent_config)
        self.config["docker_containers"] = []
        self.config["container_names"] = []
        self._openflow_build_started = False
        self._runtime_acls = []
        self.switch_to_dpid.clear()
        if not self.build_openflow():
            raise RuntimeError(f"Failed to rebuild OpenFlow network: {self._build_error}")

    def _configure_ovs_switches(self) -> None:
        devices = self.config["teras:underlay"]["devices"]
        self.switch_to_dpid.clear()
        ctrl_v4 = f"{self.controller.controller_ip}/{self.controller.mgmt_v4_net.prefixlen}"
        ctrl_v6 = f"{self.controller.controller_ipv6}/{self.controller.mgmt_v6_net.prefixlen}"
        self.config["teras:underlay"]["controller"] = {
            "name": self.controller.container_name,
            "ipv4_address": ctrl_v4,
            "ipv6_address": ctrl_v6,
            "openflow_port": self.controller.openflow_port,
            "rest_port": self.controller.rest_port,
            "mgmt_network": self.controller.mgmt_network_name,
        }
        s2c = self.config.setdefault("teras:connections", {}).setdefault(
            "switch-to-controller", []
        )
        s2c.clear()

        requested_dp = getattr(self, "_requested_datapath_type", "auto")
        datapath_type = resolve_ovs_datapath_type(requested_dp)
        self.datapath_type = datapath_type

        for idx, device in enumerate(devices, start=1):
            sw_name = device["name"]
            dpid = switch_dpid(idx)
            device_id = switch_device_id(idx)
            container = self.client.containers.get(sw_name)

            try:
                configure_ovs_bridge(
                    container,
                    dpid=dpid,
                    controller_ip=self.controller.controller_ip,
                    openflow_port=self.controller.openflow_port,
                    datapath_type=datapath_type,
                )
            except RuntimeError:
                if requested_dp == "auto" and datapath_type == "system" and idx == 1:
                    print(
                        f"[!] OVS kernel datapath failed on {sw_name}; "
                        "falling back to datapath_type=netdev"
                    )
                    container.exec_run("ovs-vsctl --if-exists del-br br0")
                    datapath_type = "netdev"
                    self.datapath_type = datapath_type
                    configure_ovs_bridge(
                        container,
                        dpid=dpid,
                        controller_ip=self.controller.controller_ip,
                        openflow_port=self.controller.openflow_port,
                        datapath_type=datapath_type,
                    )
                else:
                    raise
            self.switch_to_dpid[sw_name] = device_id
            device["dpid"] = device_id

            pid = container.attrs.get("State", {}).get("Pid")
            mgmt_mac = self._safe_interface_mac(pid, "eth0")
            self._record_device_interface(
                sw_name,
                "eth0",
                ipv4_address=device.get("mgmt_ipv4"),
                ipv6_address=device.get("mgmt_ipv6"),
                mac=mgmt_mac,
            )
            s2c_entry = {
                "src": sw_name,
                "dst": self.controller.container_name,
                "dst_ipv4": ctrl_v4,
                "dst_ipv6": ctrl_v6,
                "openflow_port": self.controller.openflow_port,
            }
            if device.get("mgmt_ipv4"):
                s2c_entry["src_ipv4"] = device["mgmt_ipv4"]
            if device.get("mgmt_ipv6"):
                s2c_entry["src_ipv6"] = device["mgmt_ipv6"]
            s2c.append(s2c_entry)

            print(f"[+] Configured OVS br0 on {sw_name} (DPID {device_id}, datapath={datapath_type})")

    def _configure_of_s2s_veth(
        self, connections: list[list[str]], previous_veth_index: int = 0
    ) -> int:
        ipr_host, config, client = self.ipr_host, self.config, self.client
        config["teras:connections"].setdefault("s2s_detailed", [])
        next_veth_index = previous_veth_index

        for i, (src, dst) in enumerate(connections):
            index = previous_veth_index + i
            src_veth_name = f"v{index}-{src}"
            dst_veth_name = f"v{index}-{dst}"

            try:
                ipr_host.link("add", ifname=src_veth_name, kind="veth", peer=dst_veth_name)
            except pyroute2.netlink.exceptions.NetlinkError as exc:
                if exc.code == 17:
                    ipr_host.link("del", index=ipr_host.link_lookup(ifname=src_veth_name)[0])
                    ipr_host.link("add", ifname=src_veth_name, kind="veth", peer=dst_veth_name)
                else:
                    raise

            dst_veth, src_veth = ipr_host.poll(
                ipr_host.link,
                "dump",
                timeout=10,
                ifname=lambda x: x in (src_veth_name, dst_veth_name),
            )

            src_container = client.containers.get(src)
            dst_container = client.containers.get(dst)
            src_pid = src_container.attrs["State"]["Pid"]
            dst_pid = dst_container.attrs["State"]["Pid"]

            ipr_host.link("set", index=src_veth["index"], net_ns_fd=f"/proc/{src_pid}/ns/net")
            ipr_host.link("set", index=dst_veth["index"], net_ns_fd=f"/proc/{dst_pid}/ns/net")

            alias = self._resource_alias(f"switch-link:{src}:{dst}")
            for pid, container, ifname in (
                (src_pid, src_container, src_veth_name),
                (dst_pid, dst_container, dst_veth_name),
            ):
                ipr_sw = pyroute2.IPRoute(netns=f"/proc/{pid}/ns/net")
                try:
                    link = ipr_sw.get_links(ifname=ifname)[0]
                    ipr_sw.link("set", index=link["index"], ifalias=alias)
                    ipr_sw.link("set", index=link["index"], state="up")
                finally:
                    ipr_sw.close()
                if getattr(self, "datapath_type", "netdev") == "netdev":
                    disable_tx_checksum_offload(pid, ifname)
                attach_port_to_ovs(container, ifname)

            for dev_name, dev_pid, ifname in (
                (src, src_pid, src_veth_name),
                (dst, dst_pid, dst_veth_name),
            ):
                self._record_device_interface(
                    dev_name,
                    ifname,
                    mac=self._safe_interface_mac(dev_pid, ifname),
                )

            config["teras:connections"]["s2s_detailed"].append(
                {
                    "src": src,
                    "dst": dst,
                    "src_int_name": src_veth_name,
                    "dst_int_name": dst_veth_name,
                }
            )
            next_veth_index += 1
            print(f"[+] Wired OpenFlow switch link {src}:{src_veth_name} <-> {dst}:{dst_veth_name}")

        return next_veth_index

    def _configure_of_h2s_veth(
        self, connections: list[list[str]], previous_veth_index: int = 0
    ) -> int:
        config, ipr_host, client = self.config, self.ipr_host, self.client
        switch_list = [d["name"] for d in config["teras:underlay"]["devices"]]

        host_tenant: dict[str, str] = {}
        host_vni: dict[str, int] = {}
        host_ipv4: dict[str, str] = {}
        host_ipv6: dict[str, str] = {}
        for tenant in config["teras:tenants"]:
            for h in tenant["hosts"]:
                host_tenant[h["name"]] = tenant["name"]
                if "vni" in tenant:
                    host_vni[h["name"]] = tenant["vni"]
                host_ipv4[h["name"]] = h["ipv4_address"]
                host_ipv6[h["name"]] = h["ipv6_address"]

        config["teras:connections"].setdefault("h2s_detailed", [])
        next_veth_index = previous_veth_index

        for i, (src, dst) in enumerate(connections):
            index = previous_veth_index + i
            if src in switch_list and dst in host_tenant:
                switch_device, host_device = src, dst
            elif dst in switch_list and src in host_tenant:
                switch_device, host_device = dst, src
            else:
                raise ValueError(f"Invalid host-to-switch connection: {src!r} <-> {dst!r}")

            switch_container = client.containers.get(switch_device)
            host_container = client.containers.get(host_device)
            switch_pid = switch_container.attrs["State"]["Pid"]
            host_pid = host_container.attrs["State"]["Pid"]
            if not switch_pid or not host_pid:
                raise RuntimeError(f"Cannot wire {host_device} to {switch_device}: both containers must be running (PIDs: {host_pid}, {switch_pid}).")

            switch_veth_name = f"v{index}-{switch_device}"
            host_veth_name = f"v{index}-{host_device}"

            ipr_host.link("add", ifname=switch_veth_name, kind="veth", peer=host_veth_name)
            host_index, = ipr_host.link_lookup(ifname=host_veth_name)
            switch_index, = ipr_host.link_lookup(ifname=switch_veth_name)

            ipr_host.link("set", index=host_index, net_ns_fd=f"/proc/{host_pid}/ns/net")
            ipr_host.link("set", index=switch_index, net_ns_fd=f"/proc/{switch_pid}/ns/net")

            alias = self._resource_alias(f"host-link:{host_device}")
            ipr_switch = pyroute2.IPRoute(netns=f"/proc/{switch_pid}/ns/net")
            try:
                sw_link = ipr_switch.get_links(ifname=switch_veth_name)[0]
                ipr_switch.link("set", index=sw_link["index"], ifalias=alias)
                ipr_switch.link("set", index=sw_link["index"], state="up")
            finally:
                ipr_switch.close()

            if getattr(self, "datapath_type", "netdev") == "netdev":
                disable_tx_checksum_offload(switch_pid, switch_veth_name)
            attach_port_to_ovs(switch_container, switch_veth_name)

            ipr_host_ns = pyroute2.IPRoute(netns=f"/proc/{host_pid}/ns/net")
            try:
                h_link = ipr_host_ns.get_links(ifname=host_veth_name)[0]
                ipr_host_ns.link("set", index=h_link["index"], ifalias=alias)

                v4_addr, v4_mask = self._address_parts(host_ipv4[host_device])
                v6_addr, v6_mask = self._address_parts(host_ipv6[host_device])
                ipr_host_ns.addr("add", index=h_link["index"], address=v4_addr, mask=v4_mask)
                ipr_host_ns.addr(
                    "add",
                    index=h_link["index"],
                    address=v6_addr,
                    mask=v6_mask,
                    family=socket.AF_INET6,
                )
                ipr_host_ns.link("set", index=h_link["index"], state="up")
            finally:
                ipr_host_ns.close()

            if getattr(self, "datapath_type", "netdev") == "netdev":
                disable_tx_checksum_offload(host_pid, host_veth_name)

            host_mac = read_interface_mac(host_pid, host_veth_name)
            switch_mac = self._safe_interface_mac(switch_pid, switch_veth_name)
            vni_value = host_vni.get(host_device)
            vxlan_name = f"vni-{vni_value}" if vni_value is not None else host_tenant[host_device]

            self._record_device_interface(switch_device, switch_veth_name, mac=switch_mac)
            self._record_host_runtime_info(
                host_device,
                interface=host_veth_name,
                mac=host_mac,
                vxlan=vxlan_name,
                vni=vni_value,
            )

            h2s_entry = {
                "host": host_device,
                "switch": switch_device,
                "tenant": host_tenant[host_device],
                "switch_port": switch_veth_name,
                "host_port": host_veth_name,
                "mac": host_mac,
                "ipv4_address": host_ipv4[host_device],
                "ipv6_address": host_ipv6[host_device],
                "vxlan": vxlan_name,
            }
            if vni_value is not None:
                h2s_entry["vni"] = vni_value
            config["teras:connections"]["h2s_detailed"].append(h2s_entry)
            next_veth_index += 1
            print(
                f"[+] Wired {host_device} ({host_mac}) -> {switch_device}:{switch_veth_name} "
                f"[tenant={host_tenant[host_device]}]"
            )

        return next_veth_index

    def build_openflow(self) -> bool:
        """Build the OpenFlow-managed topology and install ONOS forwarding + ACL flows."""
        config = self.config
        attempted = False
        self._build_error = None
        try:
            if config["docker_containers"]:
                raise RuntimeError("This Network already has containers. Use a fresh instance.")

            switch_to_switch = [
                [conn["src"], conn["dst"]]
                for conn in config["teras:connections"]["switch-to-switch"]
            ]
            host_to_switch = [
                [conn["src"], conn["dst"]]
                for conn in config["teras:connections"]["host-to-switch"]
            ]

            self._validate_switch_connectivity(
                config["teras:underlay"]["devices"], switch_to_switch
            )

            attempted = True
            self.controller.start()
            self.setup()
            if len(config["docker_containers"]) != len(config["container_names"]):
                raise RuntimeError("Could not create all OpenFlow topology containers.")

            self._configure_ovs_switches()
            next_idx = self._configure_of_s2s_veth(switch_to_switch)
            if self._configure_of_h2s_veth(host_to_switch, next_idx) is None:
                raise RuntimeError("Could not configure OpenFlow host interfaces.")
            hosts = {
                host["name"] for tenant in config["teras:tenants"] for host in tenant["hosts"]
            }
            expected_hosts = {
                src if src in hosts else dst for src, dst in host_to_switch
            }
            wired_hosts = {
                item["host"] for item in config["teras:connections"].get("h2s_detailed", [])
            }
            if expected_hosts != wired_hosts:
                raise RuntimeError(f"OpenFlow host interfaces not wired: {sorted(expected_hosts - wired_hosts)}")

            # C6: nftables on each host's link blocks floods, not OpenFlow rules.
            if host_to_switch:
                self._install_flood_guard("openflow")

            with self._flow_lock:
                self.controller.sync_flows(config, self.switch_to_dpid)
            self._runtime_acls = [
                dict(acl) for acl in config.get("teras:acls", [])
            ]
            self._link_monitor = OpenFlowLinkMonitor(
                self.controller,
                config,
                self.switch_to_dpid,
                lock=self._flow_lock,
            )
            self._link_monitor.start()
            self.dump_running_config()
            self._openflow_build_started = True
            return True
        except Exception as exc:
            self._build_error = exc
            self._openflow_build_started = False
            traceback.print_exception(exc)
            if attempted:
                self._cleanup_failed_build()
            return False

    def _cleanup_failed_build(self) -> None:
        if self._link_monitor is not None:
            self._link_monitor.stop()
            self._link_monitor = None
        if self.flood_guard is not None:
            self.flood_guard.stop()
            self.flood_guard = None
        for container in self.config.get("docker_containers", []):
            try:
                container.stop(timeout=10)
            except docker.errors.NotFound:
                pass
            except docker.errors.APIError as exc:
                print(f"[!] Failed to clean up OpenFlow container: {exc}")
        if getattr(self.controller, "container", None) is not None:
            self.controller.stop()
        self.config["docker_containers"] = []
        self.config["container_names"] = []
        for field in ("s2s_detailed", "h2s_detailed", "switch-to-controller"):
            self.config["teras:connections"].pop(field, None)
        self.switch_to_dpid.clear()

    def reset_runtime(self):
        self._openflow_build_started = False
        self._cleanup_failed_build()

    def reconcile_openflow(self) -> int:
        """Recompute and reinstall OpenFlow rules after runtime config/ACL updates."""
        if not self._openflow_build_started:
            raise RuntimeError("OpenFlowNetwork has not been built.")
        with self._flow_lock:
            count = self.controller.sync_flows(self.config, self.switch_to_dpid)
        self._runtime_acls = [
            dict(acl) for acl in self.config.get("teras:acls", [])
        ]
        return count

    def _delete_resource(self, resource, specification):
        kind = resource.split(":", 1)[0]
        if kind == "switch-link":
            src = specification.get("src", "")
            dst = specification.get("dst", "")
            for sw, ifname in (
                (src, specification.get("src_interface", "")),
                (dst, specification.get("dst_interface", "")),
            ):
                if sw and ifname:
                    detach_port_from_ovs(self.client.containers.get(sw), ifname)
        elif kind == "host-link":
            sw = specification.get("switch", "")
            ifname = specification.get("switch_interface", "")
            if sw and ifname:
                detach_port_from_ovs(self.client.containers.get(sw), ifname)
        super()._delete_resource(resource, specification)

    def shutdown(self):
        if getattr(self, "_link_monitor", None) is not None:
            self._link_monitor.stop()
            self._link_monitor = None
        try:
            super().shutdown()
        finally:
            self.controller.stop()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Run Teras OpenFlow-managed network")
    parser.add_argument("-f", "--intent-file", default="config/intent.yaml")
    parser.add_argument("-v", "--venv", default=".env")
    parser.add_argument(
        "--datapath",
        choices=["auto", "system", "netdev"],
        default="auto",
        help="OVS bridge datapath_type (default: auto -> system if kernel module is available, else netdev)",
    )
    args = parser.parse_args()

    network = OpenFlowNetwork(
        intent_file=args.intent_file,
        path_to_venv=args.venv,
        datapath_type=args.datapath,
    )
    try:
        if not network.build_openflow():
            raise RuntimeError("Failed to build OpenFlow network.")
        while True:
            ans = input("Exit [y/n]? ").strip().lower()
            if ans in ("y", "yes"):
                break
    except Exception as exc:
        traceback.print_exception(exc)
    finally:
        network.shutdown()
