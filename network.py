import yaml
import argparse
import pyroute2
import subprocess
import docker
import ipaddress
import traceback
import asyncio
import itertools
from copy import deepcopy
from typing import Iterator, Tuple, Union
import socket

NetworkType = Union[ipaddress.IPv4Network, ipaddress.IPv6Network]

def partition_network(
    cidr_network: Union[str, NetworkType],
    reserved_prefix: int,
    remaining_prefix: int,
) -> Tuple[NetworkType, Iterator[NetworkType]]:
    """
    Reserves the first subnet of size `reserved_prefix` from `cidr_network`,
    and yields the rest of the network divided into subnets of `remaining_prefix`.

    :param cidr_network: Base network (e.g. "10.0.0.0/8" or an ipaddress object).
    :param reserved_prefix: Prefix length of the reserved block (e.g. 24).
    :param remaining_prefix: Prefix length of the remaining subnets (e.g. 30).
    :return: A tuple of (reserved_network, remaining_subnets_iterator).
    """
    # Normalize input into an IPv4Network or IPv6Network object
    if isinstance(cidr_network, str):
        network = ipaddress.ip_network(cidr_network)
    else:
        network = cidr_network

    # Validation
    if not (network.prefixlen <= reserved_prefix <= remaining_prefix <= network.max_prefixlen):
        raise ValueError(
            f"Prefix lengths must satisfy: "
            f"base ({network.prefixlen}) <= reserved ({reserved_prefix}) "
            f"<= remaining ({remaining_prefix}) <= max ({network.max_prefixlen})"
        )

    # 1. Get the first reserved subnet
    reserved_net = next(network.subnets(new_prefix=reserved_prefix))

    # 2. Calculate how many remaining-sized subnets fit inside the reserved block
    subnets_to_skip = 2 ** (remaining_prefix - reserved_prefix)

    # 3. Create lazy generator for all subnets and skip the reserved space
    all_subnets = network.subnets(new_prefix=remaining_prefix)
    remaining_subnets = itertools.islice(all_subnets, subnets_to_skip, None)

    return reserved_net, remaining_subnets

from config_verification import validate_switch_topology, verify, verify_running_config

class InvalidConfigError(Exception):
    pass

def read_config(file: str = "config/intent.yaml", path_to_venv: str = ".env") -> dict:
    try:
        with open(file, "r", encoding="utf-8") as intent_file:
            config = yaml.safe_load(intent_file)
    except (OSError, yaml.YAMLError) as exc:
        raise InvalidConfigError(f"Unable to read intent file {file!r}: {exc}") from exc

    if not isinstance(config, dict):
        raise InvalidConfigError("Intent file must contain a YAML mapping.")

    try:
        verified = verify(config, path_to_venv)
    except Exception as exc:
        raise InvalidConfigError(f"Unable to validate intent file {file!r}: {exc}") from exc
    if not verified:
        raise InvalidConfigError(f"Intent file {file!r} does not match the YANG model.")
    validated_config = deepcopy(config)
    validated_config["docker_containers"] = []
    return validated_config

class Network:

    def __init__(
        self,
        intent_file: str = "config/intent.yaml",
        path_to_venv: str = ".env",
        *,
        validated_config: dict | None = None,
    ):
        self.config = (
            deepcopy(validated_config)
            if validated_config is not None
            else read_config(intent_file, path_to_venv)
        )
        self.path_to_venv = path_to_venv
        self.config.setdefault("docker_containers", [])
        self.client = docker.from_env()
        self.ipr_host = pyroute2.IPRoute()
        self.ipv4_underlay = True
        # Keep the ACL object so shutdown can remove the OVS bridges it created.
        self.access_control = None
        self._static_build_started = False
        # C6: set by a build when the intent turns flood protection on.
        self.flood_guard = None

    @classmethod
    def from_validated_config(cls, config: dict):
        return cls(validated_config=config)

    def setup(self):
        client, config = self.client, self.config

        container_names = []
        for d in config["teras:underlay"]["devices"]:
            container_names.append((d["type"], d["name"]))
        
        for d in config["teras:tenants"]:
            for h in d["hosts"]:
                container_names.append(("host", h["name"]))
        #print(container_names)
        config["container_names"] = container_names

        for host_type, host in container_names:
            #output = subprocess.run(["docker", "run", "--network=none", "--name", host, "-dit", "alpine:latest"], capture_output=True, text=True)
            try:
                if host_type in ("switch", "bridge"):
                    # Add cap_add=["NET_ADMIN"] if host == "S1" else [], line give S1 an admin role for test, allow S1 to change network interfaces during the C5 test.
                    container = client.containers.run("alpine:latest", network="none", cap_add=["NET_ADMIN"] if host == "S1" else [], sysctls={"net.ipv4.ip_forward":1, "net.ipv6.conf.all.forwarding":1}, name=host, detach=True, tty=True, remove=True)
                elif host_type in "host":
                    container = client.containers.run("alpine:latest", network="none", name=host, detach=True, tty=True, remove=True)
                else:
                    print(f"[!] {host_type} not defined!")
                    return
            except docker.errors.ContainerError:
                print("[!] Container returned with an error! ", str(e))
                return
            except docker.errors.ImageNotFound:
                print(f"[!] Image not found. {str(e)}")
                return
            except docker.errors.APIError as e:
                print(f"[!] Docker API error. Are you running as root? {str(e)}")
                return
            config["docker_containers"].append(container)

            container_id = container.id
            print("[+] Built", host, ", ID:", container_id[:8])

    def _configure_bridge(self):
        config, client = self.config, self.client

        tenants = [t["name"] for t in config["teras:tenants"]]
        #print(tenants)
        
        try:
            switches = [client.containers.get(d["name"]) for d in config["teras:underlay"]["devices"]]
        except docker.errors.APIError as e:
            print(f"[!] Docker API error. Are you running as root? {str(e)}")
        for switch in switches:
            for tenant in tenants:
                pid = switch.attrs["State"]["Pid"]
                ipr = pyroute2.IPRoute(netns=f"/proc/{pid}/ns/net")
                ifname = f"br_{tenant}_{switch.name}"
                ipr.link("add", ifname=ifname, kind="bridge")

                (br_int,) = ipr.poll(ipr.link, 'dump', timeout=5, ifname=ifname)
                ipr.link('set', index=br_int["index"], state='up')

                print(f"[+] Created bridge {ifname} for tenant {tenant} in switch {switch.name}")

    def _configure_s2s_veth(self, connections, previous_veth_index: int = 0):
        
        ipr_host, config, client = self.ipr_host, self.config, self.client

        underlay_address = config["teras:underlay"]["ipv4_address"]
        prefixlen = 30
        # first /24 is for core network
        _, p2p_links = partition_network(underlay_address, 25, 30)

        underlay_address_ipv6 = config["teras:underlay"]["ipv6_address"]
        p2p_ipv6_iterator = ipaddress.ip_network(underlay_address_ipv6).subnets(new_prefix=64)
        # first subnet is reserved for loopback
        next(p2p_ipv6_iterator)
        next_veth_index = previous_veth_index

        for i, c in enumerate(connections):
            src, dst = c
            index = previous_veth_index + i
            src_veth_name = f"v{index}-{src}"
            dst_veth_name = f"v{index}-{dst}"
            try:
                ipr_host.link("add", ifname=src_veth_name, kind="veth", peer=dst_veth_name)
            except pyroute2.netlink.exceptions.NetlinkError as e:
                code = e.code
                if code == 17:
                    # Must be from previous failed attempt to create network
                    print(f"[!] Netlink error code {code}: {str(e)}")
                    ipr_host.link("del", index=ipr_host.link_lookup(ifname=src_veth_name)[0])
                    ipr_host.link("add", ifname=src_veth_name, kind="veth", peer=dst_veth_name)
                else:
                    raise Exception
            dst_veth, src_veth = ipr_host.poll(ipr_host.link, 'dump', timeout=10, ifname=lambda x:x in (src_veth_name, dst_veth_name))
            print(f"[+] Created veth pair {dst_veth_name} and {src_veth_name}")

            try:
                src_pid = client.containers.get(src).attrs["State"]["Pid"]
                dst_pid = client.containers.get(dst).attrs["State"]["Pid"]
                #print(src_pid, dst_pid)
            except docker.errors.NotFound as e:
                print(f"[!] Docker container is not found! {str(e)}")
                return
            except docker.errors.APIError as e:
                print(f"[!] Docker API error. Are you running as root? {str(e)}")
                return

            ipr_host.link('set', index=dst_veth['index'], net_ns_fd=f"/proc/{dst_pid}/ns/net")
            ipr_host.link('set', index=src_veth['index'], net_ns_fd=f"/proc/{src_pid}/ns/net")
            print(f"[+] Set veth interfaces to respective hosts")

            #print(underlay_address[0], underlay_address.prefixlen)
            # Get all the new links and set IP address. Finally, turn it on.
            ipr_src = pyroute2.IPRoute(netns=f"/proc/{src_pid}/ns/net")
            ipr_dst = pyroute2.IPRoute(netns=f"/proc/{dst_pid}/ns/net")
            
            new_name_src = ipr_src.get_links(ifname=src_veth_name)[0]
            new_name_dst = ipr_dst.get_links(ifname=dst_veth_name)[0]
          
            try:
                network_address = next(p2p_links)
                ipv6_net_address = next(p2p_ipv6_iterator)
            except StopIteration:
                print(f"[!] Ran out of usable addresses. Network address is not large enough! Underlay addresses are {underlay_address} and {underlay_address_ipv6}")
                raise Exception
            ipr_src.addr('add', index=new_name_src, address=str(network_address[1]), mask = prefixlen )
            ipr_src.addr('add', index=new_name_src, address=str(ipv6_net_address[1]), mask = 64, family=socket.AF_INET6)
            ipr_src.link('set', index=new_name_src["index"], state='up')
            
            ipr_dst.addr('add', index=new_name_dst, address=str(network_address[2]), mask = prefixlen )
            ipr_dst.addr('add', index=new_name_dst, address=str(ipv6_net_address[2]), mask = 64, family=socket.AF_INET6)
            ipr_dst.link('set', index=new_name_dst["index"], state='up')

            for device_name, veth_name, ipv4_cidr, ipv6_cidr in (
                (src, src_veth_name, f"{str(network_address[1])}/{prefixlen}", f"{str(ipv6_net_address[1])}/64"),
                (dst, dst_veth_name, f"{str(network_address[2])}/{prefixlen}", f"{str(ipv6_net_address[2])}/64"),
            ):
                self._record_device_interface(
                    device_name,
                    veth_name,
                    ipv4_address=ipv4_cidr,
                    ipv6_address=ipv6_cidr,
                )
            #print(network_address)
            print(f"[+] Set IP address on each host")
            next_veth_index += 1
        
            connections = config["teras:connections"]
            connections.setdefault("s2s_detailed",[])
            s2s_info = {"src": src, "dst":dst, "src_int_name": src_veth_name, "dst_int_name": dst_veth_name, "src_ipv4": f"{str(network_address[1])}/{prefixlen}", "dst_ipv4": f"{str(network_address[2])}/{prefixlen}", "subnet_ipv4": str(network_address), "src_ipv6": f"{str(ipv6_net_address[1])}/64", "dst_ipv6": f"{str(ipv6_net_address[2])}/64", "subnet_ipv6": str(ipv6_net_address)}
            connections["s2s_detailed"].append(s2s_info)

        return next_veth_index

    def _configure_dummy(self):
        config, client = self.config, self.client
        
        underlay_address = ipaddress.ip_network(config["teras:underlay"]["ipv4_address"])
        underlay_address_ipv6 = config["teras:underlay"]["ipv6_address"]
        p2p_ipv6_iterator = ipaddress.ip_network(underlay_address_ipv6).subnets(new_prefix=64)
        
        loopback_subnet = list(underlay_address.subnets(new_prefix=25))[0]
        loopback_ipv6_subnet = next(p2p_ipv6_iterator)
        
        for index, device in enumerate(config["teras:underlay"]["devices"]):
             switch = device["name"]
             loopback_ip = str(loopback_subnet[index+1])
             loopback_ipv6 = str(loopback_ipv6_subnet[index+1])
             pid = client.containers.get(switch).attrs["State"]["Pid"]
             ipr = pyroute2.IPRoute(netns=f"/proc/{pid}/ns/net")

             # Create a dummy interface
             ifname = f"{switch}-d0"
             ipr.link("add", ifname=ifname, kind="dummy")
             (dummy_int, ) = ipr.poll(ipr.link, 'dump', timeout=5, ifname=ifname)
             # Configure IP address
             ipr.addr('add', index=dummy_int, address=str(loopback_ip), mask = 32)
             ipr.addr('add', index=dummy_int, address=str(loopback_ipv6), mask = 128)
             # Enable interface
             ipr.link('set', index=dummy_int, state='up')
             
             device["dummy_address"] = f"{str(loopback_ip)}/32"
             device["dummy_ipv6_address"] = f"{str(loopback_ipv6)}/128"
             self._record_device_interface(
                 switch,
                 ifname,
                 ipv4_address=device["dummy_address"],
                 ipv6_address=device["dummy_ipv6_address"],
             )

             print(f"[+] Allocated {loopback_ip} and {loopback_ipv6} to dummy int of {switch}")

        

    def _configure_h2s_veth(self, connections: list, previous_veth_index:int =0):
        config, ipr_host, client = self.config, self.ipr_host, self.client
        
        tenant_hosts = {} # tenant_hosts["name"] = [PC1, PC2 ...]
        tenant_vni = {}
        host_ips = {} # host_ips["PC1"] = x.x.x.x
        host_ipv6 = {}
        switch_list = [d["name"] for d in config["teras:underlay"]["devices"]]
        host_list = []
        tenants = config["teras:tenants"]
        next_veth_index = previous_veth_index

        for tenant in tenants:
            if "vni" in tenant:
                tenant_vni[tenant["name"]] = tenant["vni"]
            host_names = []
            for h in tenant["hosts"]:
                host_ips[h["name"]] = h["ipv4_address"]
                host_ipv6[h["name"]] = h["ipv6_address"]
                host_names.append(h["name"])
                host_list.append(h["name"])

            tenant_hosts[tenant["name"]] = host_names
        #print(tenant_hosts)
        for i, c in enumerate(connections):
            src, dst = c
            index = previous_veth_index + i
            switch_device = None
            host_device = None

            # identify which is switch and host
            if (src in switch_list and dst in switch_list):
                print(f"[!] {src} and {dst} are switches! Place them in switch-to-switch")
                return
            if (src in host_list and dst in host_list):
                print(f"[!] {src} and {dst} are hosts! Hosts cannot be connected hosts.")
                return
            if src in switch_list:
                switch_device = src
            elif dst in switch_list:
                switch_device = dst
            else:
                print("[!] Switch not defined in underlay->devices")
                return

            if dst in host_list:
                host_device = dst
            elif src in host_list:
                host_device = src
            else:
                print("[!] Host not defined in tenants->devices")
                return

            # Retrieve tenant name
            tenant_host_belong_to = None
            for tenant, hosts in tenant_hosts.items():
                if host_device in hosts:
                    tenant_host_belong_to = tenant

            # Check both containers first to avoid making a link for a stopped container.
            switch_pid = client.containers.get(switch_device).attrs["State"]["Pid"]
            host_pid = client.containers.get(host_device).attrs["State"]["Pid"]
            if not switch_pid or not host_pid:
                raise RuntimeError(f"Both {host_device} and {switch_device} must be running.")

            switch_veth_name = f"v{index}-{switch_device}"
            host_veth_name = f"v{index}-{host_device}"
            # Traffic must go through OVS for the OpenFlow rules to work.
            if self.access_control and self.access_control.uses_openflow(host_device):
                self.access_control.create_openflow_link(
                    ipr_host, index, host_device, host_veth_name, switch_veth_name
                )
            else:
                ipr_host.link("add", ifname=switch_veth_name, kind="veth", peer=host_veth_name)
                print(f"[+] Created veth pair {switch_veth_name} and {host_veth_name}")
            # Find each end by name because OVS uses two veth pairs.
            host_index, = ipr_host.link_lookup(ifname=host_veth_name)
            switch_index, = ipr_host.link_lookup(ifname=switch_veth_name)

            ipr_host.link('set', index=host_index, net_ns_fd=f"/proc/{host_pid}/ns/net")
            ipr_host.link('set', index=switch_index, net_ns_fd=f"/proc/{switch_pid}/ns/net")
            # The port is now in the switch namespace. Add the ACL before it goes up.
            if self.access_control:
                self.access_control.apply_static(host_device, switch_pid, switch_veth_name)

            # Get access to the namespace
            ipr_end_host = pyroute2.IPRoute(netns=f"/proc/{host_pid}/ns/net")
            ipr_switch = pyroute2.IPRoute(netns=f"/proc/{switch_pid}/ns/net")

            new_name_switch_veth = ipr_switch.get_links(ifname=switch_veth_name)[0]
            br_ifname = f"br_{tenant_host_belong_to}_{switch_device}"
            #print(br_ifname)
            bridge_int = ipr_switch.link_lookup(ifname=br_ifname)[0]
            #print(new_name_switch_veth, type(new_name_switch_veth))
            ipr_switch.link("set", index=new_name_switch_veth["index"], master=bridge_int)

            # Assign IP address
            new_name_host_veth = ipr_end_host.get_links(ifname=host_veth_name)[0]
            ip_address = host_ips[host_device].split("/")[0]
            mask = int(host_ips[host_device].split("/")[1])
            ipv6_address = host_ipv6[host_device].split("/")[0]
            ipv6_mask = int(host_ipv6[host_device].split("/")[1])
            ipr_end_host.addr('add', index=new_name_host_veth["index"], address=ip_address , mask =mask )
            ipr_end_host.addr('add', index=new_name_host_veth["index"], address=ipv6_address , mask = ipv6_mask )


            # Enable all interfaces
            ipr_switch.link('set', index=new_name_switch_veth, state='up')
            ipr_end_host.link('set', index=new_name_host_veth, state='up')

            host_mac = new_name_host_veth.get_attr("IFLA_ADDRESS")
            if not isinstance(host_mac, str) or not host_mac:
                host_mac = None
            else:
                host_mac = host_mac.lower()

            switch_mac = new_name_switch_veth.get_attr("IFLA_ADDRESS")
            if not isinstance(switch_mac, str) or not switch_mac:
                switch_mac = None
            else:
                switch_mac = switch_mac.lower()

            vxlan_name = f"vxl_{tenant_host_belong_to}{switch_device}"
            vni_value = tenant_vni.get(tenant_host_belong_to)

            self._record_device_interface(switch_device, switch_veth_name, mac=switch_mac)
            self._record_host_runtime_info(
                host_device,
                interface=host_veth_name,
                mac=host_mac,
                vxlan=vxlan_name,
                vni=vni_value,
            )

            # C6: record which switch-side port each host ended up on
            config.setdefault("teras:connections", {}).setdefault("h2s_detailed", [])
            h2s_entry = {
                "host": host_device,
                "switch": switch_device,
                "tenant": tenant_host_belong_to,
                "switch_port": switch_veth_name,
                "host_port": host_veth_name,
                "ipv4_address": host_ips[host_device],
                "ipv6_address": host_ipv6[host_device],
                "vxlan": vxlan_name,
            }
            if vni_value is not None:
                h2s_entry["vni"] = vni_value
            if host_mac:
                h2s_entry["mac"] = host_mac
            config["teras:connections"]["h2s_detailed"].append(h2s_entry)

            next_veth_index += 1
            print(f"[+] Created link from {host_device} to bridge on {switch_device}")
        return next_veth_index

    def _configure_vxlan(self, ipv4_underlay: bool = True):
        config, client = self.config, self.client
        
        tenant_vni = {}
        tenants = []
        for tenant in config["teras:tenants"]:
            tenant_vni.setdefault(tenant["name"], tenant["vni"])
            tenants.append(tenant["name"])
        devices = config["teras:underlay"]["devices"]

        for device in devices:
            switch = device["name"]
            pid = client.containers.get(switch).attrs["State"]["Pid"]
            dummy_address = device["dummy_address"] if ipv4_underlay else device["dummy_ipv6_address"]
            for tenant in tenants:
                ipr = pyroute2.IPRoute(netns=f"/proc/{pid}/ns/net")
                
                ifname = f"vxl_{tenant}{switch}"

                br_int = ipr.link_lookup(ifname=f"{switch}-d0")[0]
                #print(ifname, br_int, dummy_address, tenant_vni[tenant])
                #print(dummy_address)
                if ipv4_underlay:
                    ipr.link("add",ifname=ifname, kind="vxlan", vxlan_link=br_int, vxlan_local=dummy_address.split("/")[0], vxlan_port=4789, vxlan_id=tenant_vni[tenant])
                else:
                    ipr.link("add",ifname=ifname, kind="vxlan", vxlan_link=br_int, vxlan_local6=dummy_address.split("/")[0], vxlan_port=4789, vxlan_id=tenant_vni[tenant])
                (vxlan_int  ,) = ipr.poll(ipr.link, 'dump', timeout=5, ifname=ifname)
                br_int = ipr.link_lookup(ifname=f"br_{tenant}_{switch}")[0]
                ipr.link("set", index= vxlan_int["index"], master=br_int)
                ipr.link('set', index=vxlan_int["index"], state='up')
                self._record_device_interface(switch, ifname)
                print(f"[+] Created VXLAN tunnel {ifname}")

                for peer_device in devices:
                    if peer_device == device:
                        continue
                    target_address = peer_device["dummy_address"] if ipv4_underlay else peer_device["dummy_ipv6_address"]
                    #print(vxlan_int, target_address, tenant_vni[tenant])
                    #print(ipr.fdb('dump', lladdr='00:00:00:00:00:00'))
                    ipr.fdb("append", ifindex=vxlan_int, lladdr="00:00:00:00:00:00", dst=target_address.split("/")[0], port=4789, vni=tenant_vni[tenant])
                    print(f"[+] Created new fdb entry on {switch} to {target_address}")

    def _append_routes_to_switch(self):
        config, client = self.config, self.client

        devices_copy = config["teras:underlay"]["devices"].copy()
        #dummy_addresses = [d["dummy_address"] for d in devices_copy]
        
        detailed_connections = config["teras:connections"]["s2s_detailed"]
        
        # new rule: Network must be FULL MESH for static routes or else it will be too hard to implement. Will research more.
        for device in devices_copy:
            current_dummy_address = device["dummy_address"]
            #current_dummy_ipv6_address = device["dummy_ipv6_address"]
            current_name = device["name"]
            pid = client.containers.get(current_name).attrs["State"]["Pid"]
            ipr = pyroute2.IPRoute(netns=f"/proc/{pid}/ns/net")
            interfaces = device["interfaces"]
            s2s_int_names = {
                conn["src_int_name"]
                for conn in detailed_connections
                if conn["src"] == current_name
            } | {
                conn["dst_int_name"]
                for conn in detailed_connections
                if conn["dst"] == current_name
            }

            for dst_device in devices_copy:
                dst_ip = dst_device["dummy_address"]
                dst_ipv6 = dst_device["dummy_ipv6_address"]
                name = dst_device["name"]

                if current_dummy_address == dst_ip:
                    continue
                
                for conn in detailed_connections:
                    if conn["src"] != current_name and conn["dst"] != current_name:
                        continue
                    elif conn["src"] == name:
                        next_hop_name = name
                        src_int = conn["dst_int_name"]
                        next_hop_ip = conn["src_ipv4"]
                        next_hop_ipv6 = conn["src_ipv6"]
                    elif conn["dst"] == name:
                        next_hop_name = name
                        src_int = conn["src_int_name"]
                        next_hop_ip = conn["dst_ipv4"]
                        next_hop_ipv6 = conn["dst_ipv6"]
                    #print(conn)
                ipr.route("add", dst=dst_ip, gateway=next_hop_ip.split("/")[0], priority=100)
                src_interface = ipr.link_lookup(ifname=src_int)[0]

                #ipr.route("add", dst=dst_ipv6.split("/")[0], dst_len = int(dst_ipv6.split("/")[1]), gateway=next_hop_ipv6.split("/")[0], family=socket.AF_INET6, oif=src_interface, onlink=True)
                ipr.route("add", dst=dst_ipv6, gateway=next_hop_ipv6.split("/")[0], priority=100)

                print(f"[+] Appended route from {current_name} to {dst_ip} via {next_hop_name} ({next_hop_ip})")
                print(f"[+] Appended IPv6 route from {current_name} to {dst_ipv6} via {next_hop_name} ({next_hop_ipv6})")
                
                # Configure backup routes using a path that avoids the direct primary link.
                backup_hop = self._find_backup_next_hop(
                    current_name, name, detailed_connections
                )
                if backup_hop is not None:
                    int_name, gw_v4, gw_v6 = backup_hop
                    ifindex = ipr.link_lookup(ifname=int_name)[0]
                    ipr.route(
                        "add",
                        dst=dst_ip,
                        gateway=gw_v4.split("/")[0],
                        oif=ifindex,
                        priority=200,
                    )
                    ipr.route(
                        "add",
                        dst=dst_ipv6,
                        gateway=gw_v6.split("/")[0],
                        oif=ifindex,
                        priority=200,
                    )
                    print(
                        f"[+] Appended backup routes to {dst_ip} via {int_name} ({gw_v4})"
                    )
                    print(
                        f"[+] Appended backup routes to {dst_ipv6} via {int_name} ({gw_v6})"
                    )

    @staticmethod
    def _find_backup_next_hop(
        src_switch: str,
        dst_switch: str,
        detailed_connections: list[dict],
    ) -> tuple[str, str, str] | None:
        """Return (local_ifname, peer_ipv4, peer_ipv6) for the first hop avoiding direct src-dst."""
        from collections import deque

        adj: dict[str, list[tuple[str, str, str, str]]] = {}
        for conn in detailed_connections:
            u, v = conn["src"], conn["dst"]
            adj.setdefault(u, []).append(
                (v, conn["src_int_name"], conn["dst_ipv4"], conn["dst_ipv6"])
            )
            adj.setdefault(v, []).append(
                (u, conn["dst_int_name"], conn["src_ipv4"], conn["src_ipv6"])
            )

        queue: deque[tuple[str, tuple[str, str, str] | None]] = deque([(src_switch, None)])
        visited = {src_switch}
        while queue:
            curr, first_hop = queue.popleft()
            for nxt, ifname, gw_v4, gw_v6 in adj.get(curr, []):
                if curr == src_switch and nxt == dst_switch:
                    continue
                hop = first_hop or (ifname, gw_v4, gw_v6)
                if nxt == dst_switch:
                    return hop
                if nxt not in visited:
                    visited.add(nxt)
                    queue.append((nxt, hop))
        return None

                
    def _record_device_interface(
        self,
        device_name: str,
        ifname: str,
        *,
        ipv4_address: str | None = None,
        ipv6_address: str | None = None,
        mac: str | None = None,
    ) -> None:
        """Record or update a read-only operational interface on a switch device."""
        for device in self.config.get("teras:underlay", {}).get("devices", []):
            if device["name"] != device_name:
                continue
            interfaces = device.setdefault("interfaces", [])
            entry = next((item for item in interfaces if item["name"] == ifname), None)
            if entry is None:
                entry = {"name": ifname}
                interfaces.append(entry)
            if ipv4_address:
                entry["ipv4_address"] = ipv4_address
            if ipv6_address:
                entry["ipv6_address"] = ipv6_address
            if mac:
                entry["mac"] = mac
            return

    def _record_host_runtime_info(
        self,
        host_name: str,
        *,
        interface: str | None = None,
        mac: str | None = None,
        vxlan: str | None = None,
        vni: int | None = None,
    ) -> None:
        """Record read-only operational interface and VXLAN info on a tenant host."""
        for tenant in self.config.get("teras:tenants", []):
            for host in tenant.get("hosts", []):
                if host["name"] != host_name:
                    continue
                if interface:
                    host["interface"] = interface
                if mac:
                    host["mac"] = mac
                if vxlan:
                    host["vxlan"] = vxlan
                if vni is not None:
                    host["vni"] = vni
                return

    def export_running_config(self) -> dict:
        """Return a clean YANG-conformant copy of config and read-only runtime state."""
        payload = {}
        for key in ("teras:underlay", "teras:tenants", "teras:connections", "teras:acls", "teras:flood-protection"):
            if key in self.config and self.config[key] is not None:
                payload[key] = deepcopy(self.config[key])
        return payload

    def dump_running_config(self, filename: str = "config/running_config.txt") -> dict:
        payload = self.export_running_config()
        venv_path = getattr(self, "path_to_venv", ".env")
        if not verify_running_config(payload, venv_path):
            raise InvalidConfigError(
                "Running configuration does not match the YANG model."
            )
        with open(filename, "w", encoding="utf-8") as file:
            yaml.safe_dump(payload, file, sort_keys=False)
        print(f"[+] Dump running config to {filename}")
        return payload
                
    async def _shutdown_single(self, host):
        name = host.name
        try:
            #output = subprocess.run(["docker", "stop", host], capture_output=True, text=True)
            await asyncio.to_thread(host.stop)
        except docker.errors.APIError as e:
            print(f"[!] Docker API error. Are you running as root? {str(e)}")
            return

        print(f"[+] Removed {name}")

    async def _shutdown_all(self, hosts):
        tasks = []
        async with asyncio.TaskGroup() as tg:
            for host in hosts:
                task = tg.create_task(self._shutdown_single(host))
                tasks.append(task)

    def shutdown(self):
        config = self.config

        if not config:
            print("[+] Network was not initialized.")
            return
        guard = getattr(self, "flood_guard", None)
        if guard is not None:
            guard.stop()
        print("[+] Removing containers...")
        containers = {
            container.id: container for container in config["docker_containers"]
        }
        try:
            # Stopping Docker containers leaves the OVS bridge on the host.
            if self.access_control:
                self.access_control.close(self.ipr_host)
        finally:
            # Stop the containers even if OVS cleanup fails.
            asyncio.run(self._shutdown_all(list(containers.values())))

        print(f"[+] Successfully removed the network")

    def reset_runtime(self):
        self.shutdown()
        self.config["docker_containers"] = []
        self.config["container_names"] = []
        for field in ("s2s_detailed", "h2s_detailed", "switch-to-controller"):
            self.config.get("teras:connections", {}).pop(field, None)

    def build_static(self, ipv4_underlay: bool = True, *, acl_mode: str | None = None) -> bool:
        """Build the topology, returning whether it is ready for probes or monitoring."""
        config = self.config
        
        try:
            # Old containers can give the next build the wrong count.
            if config["docker_containers"]:
                raise RuntimeError("This Network already has containers. Use a fresh instance.")
            # Keep cleanup limited to this run even if the ACL check fails.
            self._static_build_started = True
            validate_switch_topology(
                config["teras:underlay"]["devices"],
                config["teras:connections"]["switch-to-switch"],
            )
            # Check the rules and tools before starting any containers.
            if acl_mode is not None:
                from access_control import AccessControl

                self.access_control = AccessControl(config, acl_mode)
            self.setup()
            # setup() can stop early. Check the count before looking up containers by name.
            if len(config["docker_containers"]) != len(config["container_names"]):
                raise RuntimeError("Could not create all static topology containers.")
            self._configure_dummy()
            
            host_to_switch = []
            for conn in config["teras:connections"]["host-to-switch"]:
                src = conn["src"]
                dst = conn["dst"]

                host_to_switch.append([src, dst]) 

            switch_to_switch = []
            for conn in config["teras:connections"]["switch-to-switch"]:
                src = conn["src"]
                dst = conn["dst"]
                switch_to_switch.append([src, dst]) 
            
            self._configure_bridge()
            next_veth_index = self._configure_s2s_veth(switch_to_switch)
            # Stop here if a link failed so tests and monitoring use a complete network.
            if next_veth_index is None:
                raise RuntimeError("Could not configure the switch links.")
            if self._configure_h2s_veth(host_to_switch, next_veth_index) is None:
                raise RuntimeError("Could not configure the host links.")

            # C6: enforce the acls list (needs h2s_detailed from the step above)
            from acl_enforce import apply_acls
            apply_acls(self.config, self.client)

            # C6: block a host that floods the network
            import flood_guard
            self.flood_guard = flood_guard.install(self.config, self.client, "static")

            self._configure_vxlan(ipv4_underlay)
            self._append_routes_to_switch()
            self.dump_running_config()
            return True

        except Exception as e:
            traceback.print_exception(e)
            return False

    @staticmethod
    def _resource_alias(resource: str) -> str:
        return f"teras-managed:{resource}"

    def desired_snapshot(self):
        from change_pipeline import NetworkSnapshot, build_desired_state
        from flood_guard import read_settings
        from dataclasses import asdict

        snapshot = build_desired_state(self.config)
        if self.config.get("teras:connections", {}).get("host-to-switch"):
            snapshot.resources["flood-protection:current"] = {
                "settings": asdict(read_settings(self.config)), "installed": True,
            }
        return snapshot

    def _flood_snapshot(self) -> dict:
        if getattr(self, "flood_guard", None) is None:
            return {"installed": False}
        status = self.flood_guard.status()
        return {"installed": status["installed"], "settings": status["settings"]}

    def _install_flood_guard(self, mode: str):
        import flood_guard

        if self.flood_guard is not None:
            self.flood_guard.stop()
        self.flood_guard = flood_guard.install(self.config, self.client, mode)
        self.flood_guard.start()

    def _namespace(self, container_name: str):
        container = self.client.containers.get(container_name)
        pid = container.attrs["State"]["Pid"]
        if not pid:
            raise RuntimeError(f"Container {container_name!r} is not running.")
        return pyroute2.IPRoute(netns=f"/proc/{pid}/ns/net")

    @staticmethod
    def _address_parts(cidr: str):
        interface = ipaddress.ip_interface(cidr)
        return str(interface.ip), interface.network.prefixlen

    @staticmethod
    def _link_by_name(ipr, name: str):
        links = ipr.get_links(ifname=name)
        return links[0] if links else None

    @staticmethod
    def _link_kind(link) -> str | None:
        link_info = link.get_attr("IFLA_LINKINFO")
        return link_info.get_attr("IFLA_INFO_KIND") if link_info else None

    @staticmethod
    def _link_alias(link) -> str | None:
        return link.get_attr("IFLA_IFALIAS")

    @staticmethod
    def _interface_addresses(ipr, link) -> set[str]:
        addresses = set()
        for address in ipr.get_addr(index=link["index"]):
            value = address.get_attr("IFA_LOCAL") or address.get_attr("IFA_ADDRESS")
            if value:
                addresses.add(f"{value}/{address['prefixlen']}")
        return addresses

    def observe_state(self):
        """Return a normalized view of labeled containers and Teras-owned links."""
        from change_pipeline import NetworkSnapshot, build_desired_state

        desired = build_desired_state(self.config)
        actual = {}
        containers = self.client.containers.list(
            all=True, filters={"label": "teras.managed=true"}
        )
        managed = {
            container.name: container
            for container in containers
            if container.labels.get("teras.managed") == "true"
        }
        for resource, specification in desired.resources.items():
            if resource.startswith("container:"):
                name = resource.split(":", 1)[1]
                container = managed.get(name)
                if container is not None:
                    expected_role = (
                        "switch"
                        if specification["kind"] in ("switch", "bridge")
                        else "host"
                    )
                    actual[resource] = (
                        specification.copy()
                        if container.status == "running"
                        and container.labels.get("teras.role") == expected_role
                        and container.labels.get("teras.kind")
                        == specification["kind"]
                        else {**specification, "_drifted": True}
                    )

        link_records = {}
        for container_name, container in managed.items():
            role = container.labels.get("teras.role")
            if role not in ("switch", "host") or container.status != "running":
                continue
            ipr = self._namespace(container_name)
            try:
                for link in ipr.get_links():
                    alias = self._link_alias(link)
                    if not alias or not alias.startswith("teras-managed:"):
                        continue
                    resource = alias.removeprefix("teras-managed:")
                    link_records.setdefault(resource, []).append(
                        (container_name, link.get_attr("IFLA_IFNAME"))
                    )
            finally:
                ipr.close()

        for resource, specification in desired.resources.items():
            if resource.startswith(("container:", "route:", "flood-protection:")):
                continue
            for container_name, interface_name in self._resource_endpoints(
                resource, specification
            ):
                container = managed.get(container_name)
                if (
                    container is None
                    or container.status != "running"
                    or container.labels.get("teras.role") not in ("switch", "host")
                ):
                    continue
                ipr = self._namespace(container_name)
                try:
                    link = self._link_by_name(ipr, interface_name)
                    if (
                        link is not None
                        and self._link_alias(link) != self._resource_alias(resource)
                    ):
                        raise RuntimeError(
                            f"Interface {interface_name!r} in {container_name!r} "
                            "exists without its Teras ownership marker."
                        )
                finally:
                    ipr.close()
            records = link_records.get(resource, [])
            if self._observed_resource_matches(resource, specification, records):
                actual[resource] = specification.copy()
            elif records:
                actual[resource] = {**specification, "_drifted": True}

        for resource, records in link_records.items():
            if resource in desired.resources or not records:
                continue
            kind, *parts = resource.split(":")
            if kind == "dummy":
                orphan = {"interface": records[0][1]}
            elif kind == "bridge":
                orphan = {"interface": records[0][1]}
            elif kind == "switch-link" and len(parts) == 2:
                source_records = [
                    record for record in records if record[0] == parts[0]
                ]
                endpoint = source_records[0] if source_records else records[0]
                orphan = {
                    "src": parts[0],
                    "dst": parts[1],
                    "switch": endpoint[0],
                    "src_interface": endpoint[1],
                }
            elif kind == "host-link" and len(parts) == 1:
                host = parts[0]
                switch_records = [
                    record for record in records if record[0] != host
                ]
                if not switch_records:
                    actual[resource] = {"_orphaned": True}
                    continue
                orphan = {
                    "host": host,
                    "switch": switch_records[0][0],
                    "switch_interface": switch_records[0][1],
                }
            elif kind == "vxlan" and len(parts) == 2:
                orphan = {
                    "switch": parts[1],
                    "interface": records[0][1],
                }
            else:
                actual[resource] = {"_orphaned": True}
                continue
            actual[resource] = orphan

        for resource, specification in desired.resources.items():
            if not resource.startswith("route:"):
                continue
            switch = specification["switch"]
            container = managed.get(switch)
            if container is None or container.status != "running":
                continue
            ipr = self._namespace(switch)
            try:
                if self._route_exists(ipr, specification):
                    actual[resource] = specification.copy()
                else:
                    routes = self._routes_for_switch(ipr, specification)
                    if routes:
                        actual[resource] = {**specification, "_drifted": True}
            finally:
                ipr.close()

        underlay4 = ipaddress.ip_network(
            self.config["teras:underlay"]["ipv4_address"]
        )
        underlay6 = ipaddress.ip_network(
            self.config["teras:underlay"]["ipv6_address"]
        )
        loopback4 = next(underlay4.subnets(new_prefix=25))
        loopback6 = next(underlay6.subnets(new_prefix=64))
        for switch, container in managed.items():
            if (
                container.labels.get("teras.role") != "switch"
                or container.status != "running"
            ):
                continue
            ipr = self._namespace(switch)
            try:
                routes4 = [
                    route
                    for route in ipr.get_routes(family=socket.AF_INET)
                    if route["proto"] == 4 and route.get_attr("RTA_DST")
                ]
                for route4 in routes4:
                    destination4 = route4.get_attr("RTA_DST")
                    destination4_ip = ipaddress.ip_address(destination4)
                    if destination4_ip not in loopback4:
                        continue
                    resource = f"route:{switch}:{destination4}"
                    if resource in desired.resources:
                        continue
                    offset = int(destination4_ip) - int(loopback4[0])
                    destination6 = str(loopback6[offset])
                    prefix = route4["dst_len"]
                    routes6 = [
                        route
                        for route in ipr.get_routes(family=socket.AF_INET6)
                        if route["proto"] == 4
                        and route.get_attr("RTA_DST") == destination6
                    ]
                    route6 = next(
                        (
                            route
                            for route in routes6
                            if route.get_attr("RTA_PRIORITY") == 100
                        ),
                        routes6[0] if routes6 else None,
                    )
                    primary4 = next(
                        (route for route in routes4 if route.get_attr("RTA_DST") == destination4 and route.get_attr("RTA_PRIORITY") == 100),
                        route4,
                    )
                    primary6 = route6
                    backup_routes = []
                    for backup4 in routes4:
                        if (
                            backup4.get_attr("RTA_DST") == destination4
                            and backup4.get_attr("RTA_PRIORITY") == 200
                        ):
                            oif = backup4.get_attr("RTA_OIF")
                            interface = ipr.get_links(index=oif)[0]
                            name = interface.get_attr("IFLA_IFNAME")
                            backup6 = next(
                                (
                                    r
                                    for r in routes6
                                    if r.get_attr("RTA_PRIORITY") == 200
                                    and r.get_attr("RTA_OIF") == oif
                                ),
                                None,
                            )
                            backup_routes.append(
                                {
                                    "interface": name,
                                    "gateway_ipv4": backup4.get_attr("RTA_GATEWAY"),
                                    "gateway_ipv6": (
                                        backup6.get_attr("RTA_GATEWAY")
                                        if backup6
                                        else None
                                    ),
                                }
                            )
                    primary_oif = primary4.get_attr("RTA_OIF")
                    primary_interface = (
                        ipr.get_links(index=primary_oif)[0].get_attr("IFLA_IFNAME")
                        if primary_oif
                        else ""
                    )
                    actual[resource] = {
                        "switch": switch,
                        "destination": f"{destination4}/{prefix}",
                        "destination_ipv6": (
                            f"{destination6}/{primary6['dst_len']}"
                            if primary6
                            else f"{destination6}/128"
                        ),
                        "gateway_ipv4": primary4.get_attr("RTA_GATEWAY"),
                        "gateway_ipv6": (
                            primary6.get_attr("RTA_GATEWAY") if primary6 else None
                        ),
                        "interface": primary_interface,
                        "backup_routes": backup_routes,
                    }
            finally:
                ipr.close()

        for container in containers:
            resource = container.labels.get("teras.resource")
            if (
                resource
                and resource.startswith("container:")
                and resource not in desired.resources
            ):
                actual[resource] = {
                    "name": container.name,
                    "kind": container.labels.get("teras.kind", "unknown"),
                }

        if self.config.get("teras:connections", {}).get("host-to-switch"):
            guard = getattr(self, "flood_guard", None)
            if guard is not None:
                actual["flood-protection:current"] = self._flood_snapshot()

        return NetworkSnapshot(resources=actual)

    @staticmethod
    def _resource_endpoints(resource, specification):
        kind = resource.split(":", 1)[0]
        if kind in ("dummy", "bridge"):
            container = (
                resource.split(":")[1]
                if kind == "dummy"
                else specification["switch"]
            )
            return [(container, specification["interface"])]
        if kind == "switch-link":
            return [
                (specification["src"], specification["src_interface"]),
                (specification["dst"], specification["dst_interface"]),
            ]
        if kind == "host-link":
            return [
                (specification["switch"], specification["switch_interface"]),
                (specification["host"], specification["host_interface"]),
            ]
        if kind == "vxlan":
            return [(specification["switch"], specification["interface"])]
        raise ValueError(f"Unsupported resource type: {kind}")

    def _observed_resource_matches(self, resource, specification, records) -> bool:
        kind = resource.split(":", 1)[0]
        if not records:
            return False
        if kind in ("dummy", "bridge", "vxlan"):
            required_names = [specification["interface"]]
        elif kind == "switch-link":
            required_names = [
                specification["src_interface"],
                specification["dst_interface"],
            ]
        elif kind == "host-link":
            required_names = [
                specification["host_interface"],
                specification["switch_interface"],
            ]
        else:
            raise ValueError(f"Unsupported resource type: {kind}")
        found = {interface_name: container_name for container_name, interface_name in records}
        if len(records) != len(required_names) or set(found) != set(required_names):
            return False

        for name in required_names:
            container_name = found[name]
            ipr = self._namespace(container_name)
            try:
                link = self._link_by_name(ipr, name)
                if link is None or not link["flags"] & 1:
                    return False
                expected_kind = {
                    "dummy": "dummy",
                    "bridge": "bridge",
                    "switch-link": "veth",
                    "host-link": "veth",
                    "vxlan": "vxlan",
                }[kind]
                if self._link_kind(link) != expected_kind:
                    return False

                expected_addresses = []
                if kind == "dummy":
                    expected_addresses = [
                        specification["ipv4_address"],
                        specification["ipv6_address"],
                    ]
                elif kind == "switch-link":
                    side = "src" if name == specification["src_interface"] else "dst"
                    expected_addresses = [
                        specification[f"{side}_ipv4"],
                        specification[f"{side}_ipv6"],
                    ]
                elif kind == "host-link" and container_name == specification["host"]:
                    expected_addresses = [
                        specification["ipv4_address"],
                        specification["ipv6_address"],
                    ]
                if expected_addresses and not set(expected_addresses).issubset(
                    self._interface_addresses(ipr, link)
                ):
                    return False

                if kind in ("host-link", "vxlan") and name in (
                    specification.get("switch_interface"),
                    specification.get("interface"),
                ):
                    switch = specification["switch"]
                    expected_master_name = (
                        specification["bridge"]
                        if kind == "host-link"
                        else f"br_{specification['tenant']}_{switch}"
                    )
                    master_ipr = ipr if switch == container_name else self._namespace(switch)
                    try:
                        master_link = self._link_by_name(master_ipr, expected_master_name)
                        if master_link is None or link.get_attr("IFLA_MASTER") != master_link["index"]:
                            return False
                    finally:
                        if master_ipr is not ipr:
                            master_ipr.close()

                if kind == "vxlan":
                    link_info = link.get_attr("IFLA_LINKINFO")
                    info_data = link_info.get_attr("IFLA_INFO_DATA") if link_info else None
                    if not info_data or info_data.get_attr("IFLA_VXLAN_ID") != specification["vni"]:
                        return False
                    expected_local = (
                        specification["local_ipv4"]
                        if self.ipv4_underlay
                        else specification["local_ipv6"]
                    )
                    local_attribute = (
                        "IFLA_VXLAN_LOCAL"
                        if self.ipv4_underlay
                        else "IFLA_VXLAN_LOCAL6"
                    )
                    if info_data.get_attr(local_attribute) != expected_local:
                        return False
                    if info_data.get_attr("IFLA_VXLAN_PORT") != 4789:
                        return False
                    dummy = self._link_by_name(ipr, f"{specification['switch']}-d0")
                    if info_data.get_attr("IFLA_VXLAN_LINK") != dummy["index"]:
                        return False
                    expected_peers = {
                        peer["ipv4" if self.ipv4_underlay else "ipv6"]
                        for peer in specification["peers"].values()
                    }
                    fdb_entries = ipr.fdb("dump", ifindex=link["index"])
                    if not self._vxlan_fdb_matches(
                        expected_peers, specification["vni"], 4789, fdb_entries
                    ):
                        return False
            finally:
                ipr.close()

        return True

    @staticmethod
    def _vxlan_fdb_matches(expected_peers, vni, port, fdb_entries) -> bool:
        return all(
            any(
                entry.get_attr("NDA_DST") == peer
                and entry.get_attr("NDA_VNI") in (None, vni)
                and entry.get_attr("NDA_PORT") in (None, port)
                for entry in fdb_entries
            )
            for peer in expected_peers
        )

    @staticmethod
    def _route_entries(ipr, family):
        return ipr.get_routes(family=family)

    def _routes_for_switch(self, ipr, specification):
        found = []
        for family, destination in (
            (socket.AF_INET, specification["destination"]),
            (socket.AF_INET6, specification["destination_ipv6"]),
        ):
            target = ipaddress.ip_interface(destination)
            for route in self._route_entries(ipr, family):
                route_destination = route.get_attr("RTA_DST")
                if (
                    route_destination == str(target.ip)
                    and route["dst_len"] == target.network.prefixlen
                ):
                    found.append(route)
        return found

    def _route_exists(self, ipr, specification):
        routes = self._routes_for_switch(ipr, specification)
        primary_interface = ipr.link_lookup(ifname=specification["interface"])
        if not primary_interface:
            return False
        for family, destination, gateway in (
            (
                socket.AF_INET,
                specification["destination"],
                specification["gateway_ipv4"],
            ),
            (
                socket.AF_INET6,
                specification["destination_ipv6"],
                specification["gateway_ipv6"],
            ),
        ):
            target = ipaddress.ip_interface(destination)
            if not any(
                route.get_attr("RTA_DST") == str(target.ip)
                and route["dst_len"] == target.network.prefixlen
                and route.get_attr("RTA_GATEWAY") == gateway
                and route.get_attr("RTA_OIF") == primary_interface[0]
                and route.get_attr("RTA_PRIORITY") == 100
                for route in routes
                if route["family"] == family
            ):
                return False
        for backup in specification.get("backup_routes", []):
            interface = ipr.link_lookup(ifname=backup["interface"])
            if not interface:
                return False
            for family, destination, gateway in (
                (socket.AF_INET, specification["destination"], backup["gateway_ipv4"]),
                (socket.AF_INET6, specification["destination_ipv6"], backup["gateway_ipv6"]),
            ):
                target = ipaddress.ip_interface(destination)
                if not any(
                    route["family"] == family
                    and route.get_attr("RTA_DST") == str(target.ip)
                    and route["dst_len"] == target.network.prefixlen
                    and route.get_attr("RTA_GATEWAY") == gateway
                    and route.get_attr("RTA_OIF") == interface[0]
                    and route.get_attr("RTA_PRIORITY") == 200
                    for route in routes
                ):
                    return False
        return True

    def apply_change(self, change):
        """Apply one resource change through Docker and pyroute2 APIs."""
        if change.action not in ("create", "update", "delete"):
            raise ValueError(f"Unsupported change action: {change.action}")
        if change.resource == "flood-protection:current":
            if change.action != "delete":
                self._install_flood_guard("static")
            return
        if change.action == "delete":
            self._delete_resource(change.resource, change.before or {})
            return
        if change.action == "update":
            self._delete_resource(change.resource, change.before or {})
        self._create_resource(change.resource, change.after or {})

    def _create_resource(self, resource, specification):
        kind = resource.split(":", 1)[0]
        if kind == "container":
            name = specification["name"]
            is_switch = specification["kind"] in ("switch", "bridge")
            options = {
                "network": "none",
                "name": name,
                "detach": True,
                "tty": True,
                "remove": True,
                "labels": {
                    "teras.managed": "true",
                    "teras.role": "switch" if is_switch else "host",
                    "teras.resource": resource,
                    "teras.kind": specification["kind"],
                },
            }
            if is_switch:
                options["sysctls"] = {
                    "net.ipv4.ip_forward": 1,
                    "net.ipv6.conf.all.forwarding": 1,
                }
            container = self.client.containers.run("alpine:latest", **options)
            self.config["docker_containers"].append(container)
            return

        if kind == "route":
            ipr = self._namespace(specification["switch"])
            try:
                self._configure_route(ipr, specification)
            finally:
                ipr.close()
            return

        if kind == "switch-link":
            self._create_veth(
                specification["src"],
                specification["dst"],
                specification["src_interface"],
                specification["dst_interface"],
                resource,
                [
                    (specification["src"], specification["src_interface"], specification["src_ipv4"]),
                    (specification["src"], specification["src_interface"], specification["src_ipv6"]),
                    (specification["dst"], specification["dst_interface"], specification["dst_ipv4"]),
                    (specification["dst"], specification["dst_interface"], specification["dst_ipv6"]),
                ],
            )
            return

        if kind == "host-link":
            self._create_veth(
                specification["switch"],
                specification["host"],
                specification["switch_interface"],
                specification["host_interface"],
                resource,
                [
                    (specification["host"], specification["host_interface"], specification["ipv4_address"]),
                    (specification["host"], specification["host_interface"], specification["ipv6_address"]),
                ],
                master=(specification["switch"], specification["switch_interface"], specification["bridge"]),
            )
            return

        container_name = specification.get("switch")
        if kind == "dummy":
            container_name = resource.split(":")[1]
        if kind == "bridge":
            container_name = resource.split(":")[2]
        if kind in ("dummy", "bridge"):
            ipr = self._namespace(container_name)
            try:
                if kind == "dummy":
                    ifname = specification["interface"]
                    ipr.link("add", ifname=ifname, kind="dummy")
                else:
                    ifname = specification["interface"]
                    ipr.link("add", ifname=ifname, kind="bridge")
                link = self._link_by_name(ipr, ifname)
                ipr.link("set", index=link["index"], ifalias=self._resource_alias(resource))
                if kind == "dummy":
                    for cidr in (
                        specification["ipv4_address"],
                        specification["ipv6_address"],
                    ):
                        address, prefix = self._address_parts(cidr)
                        kwargs = {"index": link["index"], "address": address, "mask": prefix}
                        if ipaddress.ip_interface(cidr).version == 6:
                            kwargs["family"] = socket.AF_INET6
                        ipr.addr("add", **kwargs)
                ipr.link("set", index=link["index"], state="up")
            finally:
                ipr.close()
            return

        if kind == "vxlan":
            self._create_vxlan(resource, specification)
            return

        raise ValueError(f"Unsupported resource type: {kind}")

    def _create_veth(
        self,
        first_container,
        second_container,
        first_interface,
        second_interface,
        resource,
        addresses,
        master=None,
    ):
        self.ipr_host.link(
            "add",
            ifname=first_interface,
            kind="veth",
            peer=second_interface,
        )
        links = {
            link.get_attr("IFLA_IFNAME"): link
            for link in self.ipr_host.get_links()
            if link.get_attr("IFLA_IFNAME") in (first_interface, second_interface)
        }
        first_link, second_link = links[first_interface], links[second_interface]
        first_ipr = self._namespace(first_container)
        second_ipr = self._namespace(second_container)
        try:
            self.ipr_host.link(
                "set",
                index=first_link["index"],
                net_ns_fd=f"/proc/{self.client.containers.get(first_container).attrs['State']['Pid']}/ns/net",
            )
            self.ipr_host.link(
                "set",
                index=second_link["index"],
                net_ns_fd=f"/proc/{self.client.containers.get(second_container).attrs['State']['Pid']}/ns/net",
            )
            first_link = self._link_by_name(first_ipr, first_interface)
            second_link = self._link_by_name(second_ipr, second_interface)
            for ipr, link in ((first_ipr, first_link), (second_ipr, second_link)):
                ipr.link("set", index=link["index"], ifalias=self._resource_alias(resource))
            for container, ifname, cidr in addresses:
                ipr = first_ipr if container == first_container else second_ipr
                link = self._link_by_name(ipr, ifname)
                address, prefix = self._address_parts(cidr)
                kwargs = {"index": link["index"], "address": address, "mask": prefix}
                if ipaddress.ip_interface(cidr).version == 6:
                    kwargs["family"] = socket.AF_INET6
                ipr.addr("add", **kwargs)
            if master:
                switch_name, switch_interface, bridge_name = master
                switch_ipr = first_ipr if first_container == switch_name else second_ipr
                switch_link = self._link_by_name(switch_ipr, switch_interface)
                bridge = self._link_by_name(switch_ipr, bridge_name)
                switch_ipr.link(
                    "set", index=switch_link["index"], master=bridge["index"]
                )
            first_ipr.link("set", index=first_link["index"], state="up")
            second_ipr.link("set", index=second_link["index"], state="up")
        finally:
            first_ipr.close()
            second_ipr.close()

    def _create_vxlan(self, resource, specification):
        switch = specification["switch"]
        ipr = self._namespace(switch)
        try:
            dummy = self._link_by_name(ipr, f"{switch}-d0")
            ifname = specification["interface"]
            ipr.link(
                "add",
                ifname=ifname,
                kind="vxlan",
                vxlan_link=dummy["index"],
                **(
                    {"vxlan_local": specification["local_ipv4"]}
                    if self.ipv4_underlay
                    else {"vxlan_local6": specification["local_ipv6"]}
                ),
                vxlan_port=4789,
                vxlan_id=specification["vni"],
            )
            vxlan = self._link_by_name(ipr, ifname)
            bridge = self._link_by_name(
                ipr, f"br_{specification['tenant']}_{switch}"
            )
            ipr.link(
                "set",
                index=vxlan["index"],
                ifalias=self._resource_alias(resource),
                master=bridge["index"],
            )
            ipr.link("set", index=vxlan["index"], state="up")
            peer_addresses = (
                "ipv4" if self.ipv4_underlay else "ipv6"
            )
            for peer in specification["peers"].values():
                ipr.fdb(
                    "append",
                    ifindex=vxlan["index"],
                    lladdr="00:00:00:00:00:00",
                    dst=peer[peer_addresses],
                    port=4789,
                    vni=specification["vni"],
                )
        finally:
            ipr.close()

    def _configure_route(self, ipr, specification):
        primary_interface = ipr.link_lookup(ifname=specification["interface"])[0]
        ipr.route(
            "add",
            dst=specification["destination"],
            gateway=specification["gateway_ipv4"],
            oif=primary_interface,
            priority=100,
            proto=4,
        )
        ipr.route(
            "add",
            dst=specification["destination_ipv6"],
            gateway=specification["gateway_ipv6"],
            oif=primary_interface,
            priority=100,
            family=socket.AF_INET6,
            proto=4,
        )
        for backup in specification.get("backup_routes", []):
            interface = ipr.link_lookup(ifname=backup["interface"])[0]
            ipr.route(
                "add",
                dst=specification["destination"],
                gateway=backup["gateway_ipv4"],
                oif=interface,
                priority=200,
                proto=4,
            )
            ipr.route(
                "add",
                dst=specification["destination_ipv6"],
                gateway=backup["gateway_ipv6"],
                oif=interface,
                priority=200,
                family=socket.AF_INET6,
                proto=4,
            )

    def _delete_resource(self, resource, specification):
        kind = resource.split(":", 1)[0]
        if kind == "container":
            name = specification.get("name", resource.split(":", 1)[1])
            container = self.client.containers.get(name)
            container.remove(force=True)
            self.config["docker_containers"] = [
                item for item in self.config["docker_containers"] if item.name != name
            ]
            return
        if kind == "route":
            ipr = self._namespace(specification["switch"])
            try:
                self._delete_routes(ipr, specification)
            finally:
                ipr.close()
            return

        if kind == "dummy":
            switch = resource.split(":")[1]
            names = [specification.get("interface", f"{switch}-d0")]
        elif kind == "bridge":
            switch = resource.split(":")[2]
            names = [specification.get("interface", f"br_{resource.split(':')[1]}_{switch}")]
        elif kind == "switch-link":
            switch = specification.get(
                "switch", specification.get("src", resource.split(":")[1])
            )
            names = [specification.get("src_interface", "")]
        elif kind == "host-link":
            switch = specification.get("switch")
            names = [specification.get("switch_interface", "")]
        elif kind == "vxlan":
            switch = specification.get("switch")
            names = [specification.get("interface", "")]
        else:
            raise ValueError(f"Unsupported resource type: {kind}")
        ipr = self._namespace(switch)
        try:
            alias = self._resource_alias(resource)
            while True:
                owned_links = [
                    link
                    for link in ipr.get_links()
                    if self._link_alias(link) == alias
                ]
                if not owned_links:
                    break
                ipr.link("del", index=owned_links[0]["index"])
            for name in names:
                link = self._link_by_name(ipr, name)
                if link is not None:
                    if self._link_alias(link) != alias:
                        raise RuntimeError(
                            f"Refusing to delete unowned interface {name!r}."
                        )
                    ipr.link("del", index=link["index"])
        finally:
            ipr.close()

    def _delete_routes(self, ipr, specification):
        for destination, family in (
            (specification["destination"], socket.AF_INET),
            (specification["destination_ipv6"], socket.AF_INET6),
        ):
            target = ipaddress.ip_interface(destination)
            for route in ipr.get_routes(family=family):
                if (
                    route.get_attr("RTA_DST") == str(target.ip)
                    and route["dst_len"] == target.network.prefixlen
                    and route.get_attr("RTA_PRIORITY") in (100, 200)
                    and route["proto"] == 4
                ):
                    route_kwargs = {
                        "dst": destination,
                        "priority": route.get_attr("RTA_PRIORITY"),
                        "family": family,
                        "proto": 4,
                    }
                    gateway = route.get_attr("RTA_GATEWAY")
                    output_interface = route.get_attr("RTA_OIF")
                    if gateway:
                        route_kwargs["gateway"] = gateway
                    if output_interface:
                        route_kwargs["oif"] = output_interface
                    ipr.route("del", **route_kwargs)
    

if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    args = parser.parse_args()
    network = Network()
    try:
        network.build_static()
        while True:
            breakme = input("Exit [y/n]? ")
            if breakme in ("y", "yes"):
                break
    except Exception as e:
        traceback.print_exception(e)

    finally:
        network.shutdown()
