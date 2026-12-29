from __future__ import annotations

import base64
import io
import json
import os
import shutil
import socket
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from _thread import LockType
from collections import deque
from typing import Any
import ipaddress

import docker
import pyroute2


SWITCH_DOCKERFILE = """FROM alpine:3.19
RUN apk update && apk add --no-cache \\
    openvswitch \\
    frr \\
    frr-pythontools \\
    bash \\
    iproute2 \\
    tcpdump \\
    iptables
RUN printf '#!/bin/bash\\nset -e\\nmkdir -p /var/run/openvswitch /etc/openvswitch\\nif [ ! -f /etc/openvswitch/conf.db ]; then\\n  ovsdb-tool create /etc/openvswitch/conf.db /usr/share/openvswitch/vswitch.ovsschema\\nfi\\novsdb-server --remote=punix:/var/run/openvswitch/db.sock --remote=db:Open_vSwitch,Open_vSwitch,manager_options --pidfile --detach\\novs-vsctl --no-wait init\\novs-vswitchd --pidfile --detach\\ntail -f /dev/null\\n' > /entrypoint.sh \\
    && chmod +x /entrypoint.sh
ENTRYPOINT ["/entrypoint.sh"]
"""


def ensure_switch_image(
    client: docker.DockerClient, image_name: str = "teras-ovs-switch:latest"
) -> str:
    """Build the Alpine + OVS + FRR switch image once if it does not exist locally."""
    try:
        client.images.get(image_name)
        return image_name
    except docker.errors.ImageNotFound:
        print(f"[+] Building OpenFlow switch image {image_name!r}...")
        client.images.build(
            fileobj=io.BytesIO(SWITCH_DOCKERFILE.encode("utf-8")),
            tag=image_name,
            rm=True,
        )
        print(f"[+] Built image {image_name!r}")
        return image_name


def switch_dpid(switch_index: int) -> str:
    """Return a 16-hex-digit DPID string (1-based)."""
    return f"{switch_index:016x}"


def switch_device_id(switch_index: int) -> str:
    """Return ONOS device ID (`of:<dpid>`)."""
    return f"of:{switch_dpid(switch_index)}"

def derive_underlay_mgmt_subnets(
    underlay_cfg: dict[str, Any],
) -> tuple[ipaddress.IPv4Network, ipaddress.IPv6Network]:
    """
    Carve dual-stack management/control subnets from `teras:underlay`.
    Uses the first /24 (IPv4) and first /64 (IPv6) when the underlay is larger.
    """
    v4_raw = underlay_cfg.get("ipv4_address")
    v6_raw = underlay_cfg.get("ipv6_address")
    if not v4_raw or not v6_raw:
        raise ValueError("teras:underlay must define both ipv4_address and ipv6_address.")

    v4_net = ipaddress.ip_network(v4_raw, strict=False)
    v6_net = ipaddress.ip_network(v6_raw, strict=False)

    mgmt_v4 = next(v4_net.subnets(new_prefix=24)) if v4_net.prefixlen < 24 else v4_net
    mgmt_v6 = next(v6_net.subnets(new_prefix=64)) if v6_net.prefixlen < 64 else v6_net

    required = len(underlay_cfg.get("devices", [])) + 4  # network + gw + onos + broadcast
    if mgmt_v4.num_addresses < required or mgmt_v6.num_addresses < required:
        raise ValueError(
            f"Underlay subnets {mgmt_v4} / {mgmt_v6} are too small for {required} endpoints."
        )
    return mgmt_v4, mgmt_v6

class ONOSController:
    """Manages an ONOS container, OpenFlow topology discovery, and flow programming."""

    APP_ID = "org.teras.openflow"

    '''def __init__(
        self,
        client: docker.DockerClient,
        *,
        container_name: str = "teras-onos",
        mgmt_network_name: str = "teras-of-mgmt",
        mgmt_subnet: str = "172.28.0.0/16",
        controller_ip: str = "172.28.0.2",
        onos_image: str = "onosproject/onos:latest",
        rest_port: int = 8181,
        openflow_port: int = 6653,
        cli_port: int = 8101,
        username: str = "onos",
        password: str = "rocks",
    ):
        self.client = client
        self.container_name = container_name
        self.mgmt_network_name = mgmt_network_name
        self.mgmt_subnet = mgmt_subnet
        self.controller_ip = controller_ip
        self.onos_image = onos_image
        self.rest_port = rest_port
        self.openflow_port = openflow_port
        self.cli_port = cli_port
        self.username = username
        self.password = password

        self.container = None
        self.mgmt_network = None
        self._auth_header = "Basic " + base64.b64encode(
            f"{self.username}:{self.password}".encode("utf-8")
        ).decode("ascii")'''

    def __init__(
        self,
        client: docker.DockerClient,
        *,
        underlay_cfg: dict[str, Any],
        container_name: str = "teras-onos",
        mgmt_network_name: str = "teras-of-mgmt",
        onos_image: str = "onosproject/onos:latest",
        rest_port: int = 8181,
        openflow_port: int = 6653,
        cli_port: int = 8101,
        username: str = "onos",
        password: str = "rocks",
    ):
        self.client = client
        self.container_name = container_name
        self.mgmt_network_name = mgmt_network_name
        self.onos_image = onos_image
        self.rest_port = rest_port
        self.openflow_port = openflow_port
        self.cli_port = cli_port
        self.username = username
        self.password = password

        self.mgmt_v4_net, self.mgmt_v6_net = derive_underlay_mgmt_subnets(underlay_cfg)
        self.mgmt_subnet = str(self.mgmt_v4_net)
        self.mgmt_subnet_v6 = str(self.mgmt_v6_net)
        self.gateway_ip = str(self.mgmt_v4_net.network_address + 1)
        self.gateway_ipv6 = str(self.mgmt_v6_net.network_address + 1)
        self.controller_ip = str(self.mgmt_v4_net.network_address + 2)
        self.controller_ipv6 = str(self.mgmt_v6_net.network_address + 2)

        self.container = None
        self.mgmt_network = None
        self._owns_mgmt_network = False
        self._auth_header = "Basic " + base64.b64encode(
            f"{self.username}:{self.password}".encode("utf-8")
        ).decode("ascii")

    # ------------------------------------------------------------------
    # Controller lifecycle
    # ------------------------------------------------------------------
    def start(self, timeout: int = 120) -> None:
        try:
            existing = self.client.containers.get(self.container_name)
        except docker.errors.NotFound:
            pass
        else:
            if existing.status != "running" and existing.labels.get("teras.mode") == "openflow":
                try:
                    existing.wait(condition="removed", timeout=15)
                except docker.errors.NotFound:
                    pass
            else:
                raise RuntimeError(f"Refusing to replace existing controller {self.container_name!r}.")
        self._ensure_mgmt_network()

        print(f"[+] Starting ONOS controller {self.container_name!r}...")
        self.container = self.client.containers.run(
            self.onos_image,
            name=self.container_name,
            detach=True,
            remove=True,
            ports={
                "8181/tcp": self.rest_port,
                "6653/tcp": self.openflow_port,
                "8101/tcp": self.cli_port,
            },
            labels={
                "teras.managed": "true",
                "teras.role": "controller",
                "teras.mode": "openflow",
            },
        )

        # Attach to the isolated OpenFlow management network with a deterministic IP.
        #self.mgmt_network.connect(self.container, ipv4_address=self.controller_ip)
        self.mgmt_network.connect(
            self.container,
            ipv4_address=self.controller_ip,
            ipv6_address=self.controller_ipv6,
        )
        self.container.reload()

        '''self._wait_for_ready(timeout=timeout)
        # Activate only the OpenFlow southbound/LLDP provider (NOT fwd, so overlapping
        # tenant IPs and broadcast loops are controlled strictly by our flow compiler).
        #self.activate_app("org.onosproject.openflow")
        # Activate OpenFlow base + LLDP link discovery WITHOUT hostprovider,
        # which otherwise hijacks ARP at priority 40000 to CONTROLLER.
        self.activate_app("org.onosproject.openflow-base")
        self.activate_app("org.onosproject.lldpprovider")
        try:
            self.deactivate_app("org.onosproject.hostprovider")
        except Exception:
            pass'''
        available_apps = self._wait_for_ready(timeout=timeout)

        if {
            "org.onosproject.openflow-base",
            "org.onosproject.lldpprovider",
        }.issubset(available_apps):
            self.activate_app("org.onosproject.openflow-base")
            self.activate_app("org.onosproject.lldpprovider")
        else:
            self.activate_app("org.onosproject.openflow")

        # Prevent HostLocationProvider from hijacking ARP at priority 40000
        if "org.onosproject.hostprovider" in available_apps:
            try:
                self.deactivate_app("org.onosproject.hostprovider")
            except Exception:
                pass
        try:
            self.set_component_config(
                "org.onosproject.provider.host.impl.HostLocationProvider",
                {"requestArp": False, "requestIpv6ND": False},
            )
        except Exception:
            pass

        print(f"[+] ONOS ready at {self.controller_ip}:{self.openflow_port} (REST :{self.rest_port})")

    def stop(self) -> None:
        if self.container is not None:
            try:
                self.container.stop(timeout=10)
                print(f"[+] Stopped ONOS controller {self.container_name!r}")
            except docker.errors.NotFound:
                pass
            except docker.errors.APIError as exc:
                print(f"[!] Failed stopping ONOS container: {exc}")
            finally:
                self.container = None

        if self._owns_mgmt_network and self.mgmt_network is not None:
            try:
                self.mgmt_network.remove()
                print(f"[+] Removed management network {self.mgmt_network_name!r}")
            except docker.errors.NotFound:
                pass
            except docker.errors.APIError as exc:
                print(f"[!] Failed removing management network {self.mgmt_network_name!r}: {exc}")
        self.mgmt_network = None
        self._owns_mgmt_network = False

    '''def _ensure_mgmt_network(self) -> None:
        try:
            self.mgmt_network = self.client.networks.get(self.mgmt_network_name)
        except docker.errors.NotFound:
            ipam_pool = docker.types.IPAMPool(subnet=self.mgmt_subnet)
            ipam_config = docker.types.IPAMConfig(pool_configs=[ipam_pool])
            self.mgmt_network = self.client.networks.create(
                self.mgmt_network_name,
                driver="bridge",
                ipam=ipam_config,
                labels={"teras.managed": "true", "teras.mode": "openflow"},
            )
            self._owns_mgmt_network = True
            print(f"[+] Created management network {self.mgmt_network_name!r} ({self.mgmt_subnet})")'''

    def _ensure_mgmt_network(self) -> None:
        try:
            self.mgmt_network = self.client.networks.get(self.mgmt_network_name)
        except docker.errors.NotFound:
            ipam_pools = [
                docker.types.IPAMPool(
                    subnet=self.mgmt_subnet,
                    gateway=self.gateway_ip,
                ),
                docker.types.IPAMPool(
                    subnet=self.mgmt_subnet_v6,
                    gateway=self.gateway_ipv6,
                ),
            ]
            ipam_config = docker.types.IPAMConfig(pool_configs=ipam_pools)
            self.mgmt_network = self.client.networks.create(
                self.mgmt_network_name,
                driver="bridge",
                enable_ipv6=True,
                ipam=ipam_config,
                labels={"teras.managed": "true", "teras.mode": "openflow"},
            )
            print(
                f"[+] Created dual-stack management network {self.mgmt_network_name!r} "
                f"({self.mgmt_subnet}, {self.mgmt_subnet_v6})"
            )

    def _wait_for_ready(self, timeout: int = 120) -> set[str]:
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                apps = self._request("GET", "/onos/v1/applications").get("applications", [])
                app_names = {app["name"] for app in apps if "name" in app}
                if app_names & {"org.onosproject.openflow", "org.onosproject.openflow-base"}:
                    with socket.create_connection(("127.0.0.1", self.openflow_port), timeout=2):
                        return app_names
            except Exception:
                pass
            time.sleep(2)
        raise TimeoutError(f"ONOS controller did not become ready within {timeout}s.")

    def set_component_config(self, component_name: str, properties: dict[str, Any]) -> None:
        encoded = urllib.parse.quote(component_name, safe="")
        self._request("POST", f"/onos/v1/configuration/{encoded}", properties)

    # ------------------------------------------------------------------
    # ONOS REST helpers
    # ------------------------------------------------------------------
    def _request(self, method: str, path: str, payload: dict | None = None) -> dict:
        url = f"http://127.0.0.1:{self.rest_port}{path}"
        headers = {
            "Authorization": self._auth_header,
            "Accept": "application/json",
        }
        data = None
        if payload is not None:
            data = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json"

        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                raw = resp.read().decode("utf-8").strip()
                return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")
            raise RuntimeError(f"ONOS REST {method} {path} failed ({exc.code}): {body}") from exc

    def activate_app(self, app_name: str) -> None:
        encoded = urllib.parse.quote(app_name, safe="")
        self._request("POST", f"/onos/v1/applications/{encoded}/active")

    def deactivate_app(self, app_name: str) -> None:
        encoded = urllib.parse.quote(app_name, safe="")
        self._request("DELETE", f"/onos/v1/applications/{encoded}/active")

    def get_devices(self) -> list[dict[str, Any]]:
        return self._request("GET", "/onos/v1/devices").get("devices", [])

    def get_device_ports(self, device_id: str) -> list[dict[str, Any]]:
        encoded = urllib.parse.quote(device_id, safe="")
        return self._request("GET", f"/onos/v1/devices/{encoded}/ports").get("ports", [])

    def get_links(self) -> list[dict[str, Any]]:
        return self._request("GET", "/onos/v1/links").get("links", [])

    def get_paths(self, src_device_id: str, dst_device_id: str) -> list[dict[str, Any]]:
        src_enc = urllib.parse.quote(src_device_id, safe="")
        dst_enc = urllib.parse.quote(dst_device_id, safe="")
        return self._request("GET", f"/onos/v1/paths/{src_enc}/{dst_enc}").get("paths", [])

    '''def clear_app_flows(self) -> None:
        encoded = urllib.parse.quote(self.APP_ID, safe="")
        #self._request("DELETE", f"/onos/v1/flows/application/{encoded}")
        try:
            self._request("DELETE", f"/onos/v1/flows/application/{encoded}")
        except ONOSAPIError as exc:
            if exc.status_code == 404:
                return
            raise'''

    def clear_app_flows(self) -> None:
        encoded = urllib.parse.quote(self.APP_ID, safe="")
        try:
            self._request("DELETE", f"/onos/v1/flows/application/{encoded}")
        except RuntimeError as exc:
            # First run before any flows are pushed: appId is not registered yet,
            # so there are no existing flows to clear.
            if "failed (404):" in str(exc) and "Application Id is not found" in str(exc):
                return
            raise

    def push_flows(self, flows: list[dict[str, Any]]) -> dict:
        if not flows:
            return {"flows": []}
        encoded_app = urllib.parse.quote(self.APP_ID, safe="")
        return self._request("POST", f"/onos/v1/flows?appId={encoded_app}", {"flows": flows})

    # ------------------------------------------------------------------
    # Topology discovery & Flow compilation
    # ------------------------------------------------------------------
    def wait_for_topology(
        self,
        switch_to_dpid: dict[str, str],
        expected_s2s: list[dict[str, str]],
        timeout: int = 45,
    ) -> tuple[dict[str, dict[str, str]], dict[tuple[str, str], str]]:
        """
        Wait for ONOS to register all OVS switches, ports, and LLDP links.

        Returns:
            port_map: {switch_name: {linux_port_name: of_port_str}}
            link_ports: {(src_switch, dst_switch): src_of_port_str}
        """
        dpid_to_switch = {dpid: sw for sw, dpid in switch_to_dpid.items()}
        expected_pairs = set()
        for conn in expected_s2s:
            expected_pairs.add((conn["src"], conn["dst"]))
            expected_pairs.add((conn["dst"], conn["src"]))

        deadline = time.time() + timeout
        port_map: dict[str, dict[str, str]] = {}
        link_ports: dict[tuple[str, str], str] = {}

        while time.time() < deadline:
            devices = {
                d["id"]: d for d in self.get_devices() if d.get("available", False)
            }
            if set(dpid_to_switch).issubset(devices):
                port_map.clear()
                for sw, dpid in switch_to_dpid.items():
                    ports = self.get_device_ports(dpid)
                    port_map[sw] = {
                        p.get("annotations", {}).get("portName", ""): str(p["port"])
                        for p in ports
                        if p.get("isEnabled", False) and p.get("annotations", {}).get("portName")
                    }

                link_ports.clear()
                for link in self.get_links():
                    if link.get("state") != "ACTIVE":
                        continue
                    src_dev = link["src"]["device"]
                    dst_dev = link["dst"]["device"]
                    if src_dev in dpid_to_switch and dst_dev in dpid_to_switch:
                        link_ports[(dpid_to_switch[src_dev], dpid_to_switch[dst_dev])] = str(
                            link["src"]["port"]
                        )

                if expected_pairs.issubset(link_ports):
                    return port_map, link_ports
            time.sleep(1.5)

        # Fallback if any LLDP link did not converge in time, using known s2s ports.
        if not port_map:
            raise TimeoutError("Timed out waiting for switches to connect to ONOS.")
        print("[!] Some LLDP links did not converge before timeout; filling from s2s_detailed.")
        for conn in expected_s2s:
            src, dst = conn["src"], conn["dst"]
            src_port = port_map.get(src, {}).get(conn["src_int_name"])
            dst_port = port_map.get(dst, {}).get(conn["dst_int_name"])
            if (src, dst) not in link_ports and src_port:
                link_ports[(src, dst)] = src_port
            if (dst, src) not in link_ports and dst_port:
                link_ports[(dst, src)] = dst_port

        return port_map, link_ports

    def get_live_topology(
        self,
        switch_to_dpid: dict[str, str],
    ) -> tuple[dict[str, dict[str, str]], dict[tuple[str, str], str]]:
        """Snapshot currently enabled switch ports and active inter-switch links from ONOS."""
        dpid_to_switch = {dpid: sw for sw, dpid in switch_to_dpid.items()}
        available = {
            d["id"] for d in self.get_devices() if d.get("available", False)
        }

        port_map: dict[str, dict[str, str]] = {}
        enabled_ports: dict[str, set[str]] = {}
        for sw, dpid in switch_to_dpid.items():
            if dpid not in available:
                port_map[sw] = {}
                enabled_ports[sw] = set()
                continue
            ports = self.get_device_ports(dpid)
            enabled = [p for p in ports if p.get("isEnabled", False)]
            enabled_ports[sw] = {str(p["port"]) for p in enabled if "port" in p}
            port_map[sw] = {
                p.get("annotations", {}).get("portName", ""): str(p["port"])
                for p in enabled
                if p.get("annotations", {}).get("portName")
            }

        link_ports: dict[tuple[str, str], str] = {}
        for link in self.get_links():
            if link.get("state") != "ACTIVE":
                continue
            src_dev = link["src"]["device"]
            dst_dev = link["dst"]["device"]
            if src_dev not in dpid_to_switch or dst_dev not in dpid_to_switch:
                continue
            src_sw = dpid_to_switch[src_dev]
            dst_sw = dpid_to_switch[dst_dev]
            src_port = str(link["src"]["port"])
            dst_port = str(link["dst"]["port"])
            if src_port in enabled_ports.get(src_sw, set()) and dst_port in enabled_ports.get(dst_sw, set()):
                link_ports[(src_sw, dst_sw)] = src_port

        return port_map, link_ports

    def compile_flows(
        self,
        config: dict,
        switch_to_dpid: dict[str, str],
        *,
        live_topology: tuple[dict[str, dict[str, str]], dict[tuple[str, str], str]] | None = None,
    ) -> list[dict[str, Any]]:
        """Compile tenant and ACL rules without changing ONOS."""
        s2s_detailed = config["teras:connections"].get("s2s_detailed", [])
        h2s_detailed = config["teras:connections"].get("h2s_detailed", [])
        acls = config.get("teras:acls") or []

        if live_topology is not None:
            port_map, link_ports = live_topology
        else:
            port_map, link_ports = self.wait_for_topology(switch_to_dpid, s2s_detailed)
        dpid_to_switch = {dpid: sw for sw, dpid in switch_to_dpid.items()}

        # Build host lookup indexed by host name and grouped by tenant.
        hosts_by_name: dict[str, dict[str, Any]] = {}
        hosts_by_tenant: dict[str, list[dict[str, Any]]] = {}
        for item in h2s_detailed:
            of_port = port_map[item["switch"]][item["switch_port"]]
            entry = {**item, "of_port": of_port}
            hosts_by_name[item["host"]] = entry
            hosts_by_tenant.setdefault(item["tenant"], []).append(entry)

        # Build undirected switch adjacency list for spanning-tree flooding.
        adj: dict[str, list[str]] = {sw: [] for sw in switch_to_dpid}
        for src, dst in link_ports:
            if dst not in adj[src] and (dst, src) in link_ports:
                adj[src].append(dst)

        tree_neighbors = self._build_spanning_tree(adj)

        # Index local hosts per (switch, tenant).
        local_tenant_ports: dict[tuple[str, str], list[str]] = {}
        for entry in hosts_by_name.values():
            local_tenant_ports.setdefault(
                (entry["switch"], entry["tenant"]), []
            ).append(entry["of_port"])

        flows: list[dict[str, Any]] = []

        # ------------------------------------------------------------------
        # 1. Loop-free tenant-isolated broadcast (ARP) and multicast (IPv6 NDP)
        #    Priority 100
        # ------------------------------------------------------------------
        for host_entry in hosts_by_name.values():
            origin_sw = host_entry["switch"]
            tenant = host_entry["tenant"]
            src_mac = host_entry["mac"]
            origin_port = host_entry["of_port"]

            # BFS along the spanning tree from the host's ingress switch.
            queue = deque([(origin_sw, origin_port)])
            visited = {origin_sw}

            while queue:
                curr_sw, in_port = queue.popleft()
                out_ports: list[str] = []

                # Local hosts in the SAME tenant only (prevents cross-tenant leakage).
                for p in local_tenant_ports.get((curr_sw, tenant), []):
                    if p != in_port and p not in out_ports:
                        out_ports.append(p)

                # Spanning-tree neighbor switches (prevents broadcast storms in loops).
                for nxt_sw in tree_neighbors.get(curr_sw, []):
                    tree_out_port = link_ports[(curr_sw, nxt_sw)]
                    if tree_out_port != in_port and nxt_sw not in visited:
                        visited.add(nxt_sw)
                        out_ports.append(tree_out_port)
                        queue.append((nxt_sw, link_ports[(nxt_sw, curr_sw)]))

                if not out_ports:
                    continue

                instructions = [{"type": "OUTPUT", "port": p} for p in out_ports]
                dpid = switch_to_dpid[curr_sw]

                # ARP / Ethernet broadcast
                flows.append(
                    self._flow_rule(
                        device_id=dpid,
                        priority=41000,
                        criteria=[
                            {"type": "IN_PORT", "port": in_port},
                            {"type": "ETH_SRC", "mac": src_mac},
                            {"type": "ETH_DST", "mac": "ff:ff:ff:ff:ff:ff"},
                        ],
                        instructions=instructions,
                    )
                )
                # IPv6 Neighbor Discovery (ICMPv6 multicast/solicitation)
                flows.append(
                    self._flow_rule(
                        device_id=dpid,
                        priority=100,
                        criteria=[
                            {"type": "IN_PORT", "port": in_port},
                            {"type": "ETH_SRC", "mac": src_mac},
                            {"type": "ETH_TYPE", "ethType": "0x86dd"},
                            {"type": "IP_PROTO", "protocol": 58},
                        ],
                        instructions=instructions,
                    )
                )

        # ------------------------------------------------------------------
        # 2. Unicast shortest-path forwarding within each tenant
        #    Priority 200
        # ------------------------------------------------------------------
        path_cache: dict[tuple[str, str], list[str]] = {}
        for tenant, tenant_hosts in hosts_by_tenant.items():
            for src_h in tenant_hosts:
                for dst_h in tenant_hosts:
                    if src_h["host"] == dst_h["host"]:
                        continue

                    sw_path = self._shortest_switch_path(
                        src_h["switch"],
                        dst_h["switch"],
                        switch_to_dpid,
                        dpid_to_switch,
                        adj,
                        path_cache,
                    )

                    for idx, sw in enumerate(sw_path):
                        in_port = (
                            src_h["of_port"]
                            if idx == 0
                            else link_ports[(sw, sw_path[idx - 1])]
                        )
                        out_port = (
                            dst_h["of_port"]
                            if idx == len(sw_path) - 1
                            else link_ports[(sw, sw_path[idx + 1])]
                        )
                        flows.append(
                            self._flow_rule(
                                device_id=switch_to_dpid[sw],
                                priority=42000,
                                criteria=[
                                    {"type": "IN_PORT", "port": in_port},
                                    {"type": "ETH_SRC", "mac": src_h["mac"]},
                                    {"type": "ETH_DST", "mac": dst_h["mac"]},
                                ],
                                instructions=[{"type": "OUTPUT", "port": out_port}],
                            )
                        )

        # ------------------------------------------------------------------
        # 3. ACL enforcement (`teras:acls`)
        #    Priority >= 45000 (overrides unicast and NDP rules; ordered-by user)
        # ------------------------------------------------------------------
        for idx, acl in enumerate(acls):
            src_name = acl["src"]
            dst_name = acl["dst"]
            action = acl["action"].lower()
            if src_name not in hosts_by_name or dst_name not in hosts_by_name:
                continue

            src_h = hosts_by_name[src_name]
            dst_h = hosts_by_name[dst_name]
            if src_h["tenant"] != dst_h["tenant"]:
                continue

            priority = 45000 + (len(acls) - 1 - idx)
            base_criteria = [
                {"type": "IN_PORT", "port": src_h["of_port"]},
                {"type": "ETH_SRC", "mac": src_h["mac"]},
                {"type": "ETH_DST", "mac": dst_h["mac"]},
            ]

            if action in ("block", "deny", "drop"):
                instructions: list[dict[str, Any]] = []
            elif action == "allow":
                sw_path = self._shortest_switch_path(
                    src_h["switch"],
                    dst_h["switch"],
                    switch_to_dpid,
                    dpid_to_switch,
                    adj,
                    path_cache,
                )
                out_port = (
                    dst_h["of_port"]
                    if len(sw_path) == 1
                    else link_ports[(src_h["switch"], sw_path[1])]
                )
                instructions = [{"type": "OUTPUT", "port": out_port}]
            else:
                raise ValueError(
                    f"ACL {acl.get('name', '<unnamed>')!r}: unsupported action {acl['action']!r}."
                )

            for l4_suffix in self._acl_l4_criteria(acl):
                flows.append(
                    self._flow_rule(
                        device_id=switch_to_dpid[src_h["switch"]],
                        priority=priority,
                        criteria=base_criteria + l4_suffix,
                        instructions=instructions,
                    )
                )

        return flows

    def sync_flows(
        self,
        config: dict,
        switch_to_dpid: dict[str, str],
        *,
        live_topology: tuple[dict[str, dict[str, str]], dict[tuple[str, str], str]] | None = None,
    ) -> int:
        """Compile and replace this application's OpenFlow rules."""
        flows = self.compile_flows(config, switch_to_dpid, live_topology=live_topology)
        self.clear_app_flows()
        self.push_flows(flows)
        print(f"[+] Installed {len(flows)} OpenFlow rules via ONOS")
        return len(flows)

    def get_app_flows(self) -> list[dict[str, Any]]:
        encoded_app = urllib.parse.quote(self.APP_ID, safe="")
        return self._request(
            "GET",
            f"/onos/v1/flows/application/{encoded_app}",
        ).get("flows", [])

    @staticmethod
    def _acl_l4_criteria(acl: dict[str, Any]) -> list[list[dict[str, Any]]]:
        """Return OpenFlow 1.3 L3/L4 criterion suffixes for an ACL entry."""
        proto = str(acl.get("protocol", "any")).lower()
        raw_sport = acl.get("src-port", "any")
        raw_dport = acl.get("dst-port", "any")
        src_port = None if raw_sport in (None, "any") else int(raw_sport)
        dst_port = None if raw_dport in (None, "any") else int(raw_dport)

        if proto == "any":
            if src_port is not None or dst_port is not None:
                raise ValueError(
                    f"ACL {acl.get('name', '<unnamed>')!r}: src-port/dst-port requires "
                    f"protocol 'tcp' or 'udp', got {proto!r}."
                )
            return [[]]

        if proto == "tcp":
            ip_proto = 6
            sport_type, dport_type, port_key = "TCP_SRC", "TCP_DST", "tcpPort"
        elif proto == "udp":
            ip_proto = 17
            sport_type, dport_type, port_key = "UDP_SRC", "UDP_DST", "udpPort"
        else:
            raise ValueError(
                f"ACL {acl.get('name', '<unnamed>')!r}: unsupported protocol {proto!r}."
            )

        suffixes: list[list[dict[str, Any]]] = []
        for eth_type in ("0x0800", "0x86dd"):
            crit: list[dict[str, Any]] = [
                {"type": "ETH_TYPE", "ethType": eth_type},
                {"type": "IP_PROTO", "protocol": ip_proto},
            ]
            if src_port is not None:
                crit.append({"type": sport_type, port_key: src_port})
            if dst_port is not None:
                crit.append({"type": dport_type, port_key: dst_port})
            suffixes.append(crit)
        return suffixes

    @staticmethod
    def _flow_rule(
        device_id: str,
        priority: int,
        criteria: list[dict[str, Any]],
        instructions: list[dict[str, Any]],
    ) -> dict[str, Any]:
        return {
            "priority": priority,
            "timeout": 0,
            "isPermanent": True,
            "deviceId": device_id,
            "selector": {"criteria": criteria},
            "treatment": {"instructions": instructions},
        }

    @staticmethod
    def _build_spanning_tree(adj: dict[str, list[str]]) -> dict[str, list[str]]:
        tree: dict[str, list[str]] = {sw: [] for sw in adj}
        visited: set[str] = set()
        for start in sorted(adj):
            if start in visited:
                continue
            visited.add(start)
            queue = deque([start])
            while queue:
                curr = queue.popleft()
                for nxt in sorted(adj[curr]):
                    if nxt not in visited:
                        visited.add(nxt)
                        tree[curr].append(nxt)
                        tree[nxt].append(curr)
                        queue.append(nxt)
        return tree

    def _shortest_switch_path(
        self,
        src_sw: str,
        dst_sw: str,
        switch_to_dpid: dict[str, str],
        dpid_to_switch: dict[str, str],
        adj: dict[str, list[str]],
        cache: dict[tuple[str, str], list[str]],
    ) -> list[str]:
        if src_sw == dst_sw:
            return [src_sw]
        if (src_sw, dst_sw) in cache:
            return cache[(src_sw, dst_sw)]

        # Ask ONOS PathService first, but only accept paths using live links in adj.
        try:
            paths = self.get_paths(switch_to_dpid[src_sw], switch_to_dpid[dst_sw])
            if paths:
                links = paths[0].get("links", [])
                if links:
                    sw_path = [dpid_to_switch[links[0]["src"]["device"]]]
                    for link in links:
                        sw_path.append(dpid_to_switch[link["dst"]["device"]])
                    if all(
                        sw_path[i + 1] in adj.get(sw_path[i], [])
                        for i in range(len(sw_path) - 1)
                    ):
                        cache[(src_sw, dst_sw)] = sw_path
                        return sw_path
        except Exception:
            pass

        # Fallback BFS over ONOS-discovered links.
        queue = deque([[src_sw]])
        visited = {src_sw}
        while queue:
            path = queue.popleft()
            curr = path[-1]
            for nxt in adj.get(curr, []):
                if nxt == dst_sw:
                    full = path + [nxt]
                    cache[(src_sw, dst_sw)] = full
                    return full
                if nxt not in visited:
                    visited.add(nxt)
                    queue.append(path + [nxt])

        raise RuntimeError(f"No OpenFlow switch path between {src_sw} and {dst_sw}.")


# ----------------------------------------------------------------------
# OVS Switch Helpers (used by OpenFlowNetwork)
# ----------------------------------------------------------------------
def ensure_ovs_kernel_datapath() -> bool:
    """Return True if the Linux openvswitch kernel module is loaded (loading it via modprobe if needed)."""
    if os.path.exists("/sys/module/openvswitch"):
        return True
    modprobe_bin = shutil.which("modprobe") or next(
        (p for p in ("/sbin/modprobe", "/usr/sbin/modprobe") if os.path.exists(p)),
        None,
    )
    if modprobe_bin:
        subprocess.run([modprobe_bin, "openvswitch"], capture_output=True, text=True)
    return os.path.exists("/sys/module/openvswitch")


def resolve_ovs_datapath_type(requested: str = "auto") -> str:
    """
    Resolve the OVS bridge datapath_type ('system' or 'netdev').

    When 'auto' is requested, prefer the Linux kernel datapath ('system') when
    openvswitch.ko is available and fall back to userspace ('netdev') otherwise.
    """
    if requested == "netdev":
        return "netdev"
    if requested == "system":
        if not ensure_ovs_kernel_datapath():
            raise RuntimeError(
                "OVS kernel datapath ('system') requested, but the 'openvswitch' "
                "kernel module is unavailable."
            )
        return "system"
    if requested != "auto":
        raise ValueError(
            f"Unsupported OVS datapath_type {requested!r}; expected 'auto', 'system', or 'netdev'."
        )
    if ensure_ovs_kernel_datapath():
        return "system"
    print("[!] OVS kernel module unavailable; falling back to datapath_type=netdev")
    return "netdev"


def configure_ovs_bridge(
    container,
    dpid: str,
    controller_ip: str,
    openflow_port: int = 6653,
    bridge_name: str = "br0",
    datapath_type: str = "system",
) -> None:
    """Create and connect an OpenFlow 1.3 OVS bridge inside an Alpine switch container."""
    if datapath_type not in ("system", "netdev"):
        raise ValueError(
            f"Unsupported datapath_type {datapath_type!r}; expected 'system' or 'netdev'."
        )

    # Wait briefly until ovsdb-server inside the container is ready.
    deadline = time.time() + 15
    while time.time() < deadline:
        res = container.exec_run("ovs-vsctl show")
        if res.exit_code == 0:
            break
        time.sleep(0.5)
    else:
        raise RuntimeError(f"OVS daemon did not start inside switch {container.name!r}")

    commands = [
        f"ovs-vsctl --may-exist add-br {bridge_name} -- set bridge {bridge_name} datapath_type={datapath_type}",
        f"ovs-vsctl set bridge {bridge_name} other_config:datapath-id={dpid}",
        f"ovs-vsctl set bridge {bridge_name} protocols=OpenFlow13",
        f"ovs-vsctl set-controller {bridge_name} tcp:{controller_ip}:{openflow_port}",
        f"ovs-vsctl set-fail-mode {bridge_name} secure",
        f"ip link set {bridge_name} up",
    ]
    for cmd in commands:
        res = container.exec_run(cmd)
        if res.exit_code != 0:
            raise RuntimeError(
                f"Failed executing {cmd!r} in {container.name}: "
                f"{res.output.decode('utf-8', errors='replace')}"
            )


def attach_port_to_ovs(container, port_name: str, bridge_name: str = "br0") -> None:
    res = container.exec_run(f"ovs-vsctl --may-exist add-port {bridge_name} {port_name}")
    if res.exit_code != 0:
        raise RuntimeError(
            f"Failed adding port {port_name!r} to {bridge_name} in {container.name}: "
            f"{res.output.decode('utf-8', errors='replace')}"
        )


def detach_port_from_ovs(container, port_name: str, bridge_name: str = "br0") -> None:
    container.exec_run(f"ovs-vsctl --if-exists del-port {bridge_name} {port_name}")


def read_interface_mac(pid: int, ifname: str) -> str:
    ipr = pyroute2.IPRoute(netns=f"/proc/{pid}/ns/net")
    try:
        link = ipr.get_links(ifname=ifname)[0]
        return link.get_attr("IFLA_ADDRESS").lower()
    finally:
        ipr.close()


def disable_tx_checksum_offload(pid: int, ifname: str) -> None:
    """
    Disable TX checksum offloading on a veth interface inside a container netns.

    OVS bridges using datapath_type=netdev forward frames in userspace via
    AF_PACKET sockets, stripping Linux CHECKSUM_PARTIAL metadata. Without
    disabling TX checksum offload, TCP/UDP packets arrive with partial checksums
    and are dropped by the peer kernel stack.
    """
    ethtool_bin = shutil.which("ethtool") or next(
        (p for p in ("/usr/sbin/ethtool", "/sbin/ethtool") if os.path.exists(p)),
        None,
    )
    if not ethtool_bin:
        raise RuntimeError(
            "ethtool is required on the host to disable veth TX checksum offloading."
        )

    res = subprocess.run(
        ["nsenter", f"--net=/proc/{pid}/ns/net", ethtool_bin, "-K", ifname, "tx", "off"],
        capture_output=True,
        text=True,
    )
    if res.returncode != 0:
        detail = (res.stderr or res.stdout).strip()
        check = subprocess.run(
            ["nsenter", f"--net=/proc/{pid}/ns/net", ethtool_bin, "-k", ifname],
            capture_output=True,
            text=True,
        )
        if check.returncode == 0 and "tx-checksumming: off" in check.stdout:
            return
        raise RuntimeError(
            f"Failed disabling TX checksum offload on {ifname} (pid {pid}): {detail}"
        )


class OpenFlowLinkMonitor:
    """Watches ONOS live inter-switch links and resyncs OpenFlow rules on link changes."""

    def __init__(
        self,
        controller: ONOSController,
        config: dict[str, Any],
        switch_to_dpid: dict[str, str],
        *,
        poll_interval: float = 1.5,
        lock: LockType | None = None,
    ):
        self.controller = controller
        self.config = config
        self.switch_to_dpid = switch_to_dpid
        self.poll_interval = poll_interval
        self._lock = lock or threading.Lock()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._last_links: frozenset[tuple[str, str]] | None = None

    def poll_once(self) -> bool:
        """Check live ONOS topology once; resync flows if inter-switch links changed."""
        port_map, link_ports = self.controller.get_live_topology(self.switch_to_dpid)
        current_links = frozenset(
            (src, dst)
            for (src, dst) in link_ports
            if (dst, src) in link_ports
        )
        if self._last_links is None:
            self._last_links = current_links
            return False
        if current_links == self._last_links:
            return False

        removed = sorted(self._last_links - current_links)
        added = sorted(current_links - self._last_links)
        print(
            f"[!] OpenFlow link change detected (removed={removed}, added={added}); "
            "resyncing OpenFlow rules..."
        )
        with self._lock:
            self.controller.sync_flows(
                self.config,
                self.switch_to_dpid,
                live_topology=(port_map, link_ports),
            )
        self._last_links = current_links
        return True

    def _run(self) -> None:
        while not self._stop_event.wait(self.poll_interval):
            try:
                self.poll_once()
            except Exception as exc:
                print(f"[!] OpenFlow link monitor error: {exc}")

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        try:
            self.poll_once()
        except Exception:
            pass
        self._thread = threading.Thread(
            target=self._run,
            name="openflow-link-monitor",
            daemon=True,
        )
        self._thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        self._stop_event.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=timeout)
        self._thread = None
