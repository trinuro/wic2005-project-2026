import yaml
import argparse
import pyroute2
import subprocess
import docker
import ipaddress
import traceback
import asyncio
import itertools
from typing import Iterator, Tuple, Union
import socket
# Use the selected C3 rules on the host links.
from access_control import AccessControl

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

from config_verification import verify

class InvalidConfigError(Exception):
    pass

def read_config(file: str = "config/intent.yaml", path_to_venv: str = ".env"):
    try:
        with open(file, 'r') as file:
            config = yaml.safe_load(file) 
    except FileNotFoundError as e:
        print("[!] intent.yaml not found. Copy intent.yaml.example into intent.yaml and define your desired network topology!")
        return
    except Exception as e:
        print("[!]", str(e))
        return
    
    verified = verify(config, path_to_venv)
    if not verified:
        raise InvalidConfigError("[!] Intent File is wrong!")
        return
    config["docker_containers"] = []
    return config

class Network:

    client = None
    ipr_host = None
    config = None

    def __init__(self, intent_file: str = "config/intent.yaml", path_to_venv: str = ".env"):
        self.client = docker.from_env()
        self.ipr_host = pyroute2.IPRoute()
        self.config = read_config(intent_file, path_to_venv)
        # Keep the ACL resources with the network so shutdown can remove them.
        self.access_control = None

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
                    container = client.containers.run("alpine:latest", network="none", sysctls={"net.ipv4.ip_forward":1, "net.ipv6.conf.all.forwarding":1}, name=host, detach=True, tty=True, remove=True)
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
            # Look up each end by name so it goes into the right switch.
            src_index, = ipr_host.link_lookup(ifname=src_veth_name)
            dst_index, = ipr_host.link_lookup(ifname=dst_veth_name)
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

            # Move the named ends found above to their own switches.
            ipr_host.link('set', index=dst_index, net_ns_fd=f"/proc/{dst_pid}/ns/net")
            ipr_host.link('set', index=src_index, net_ns_fd=f"/proc/{src_pid}/ns/net")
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

            devices = config["teras:underlay"]["devices"]
            for device in devices:
                if device["name"] == src:
                    device.setdefault("interfaces", [])
                    interfaces = device["interfaces"]
                    interfaces.append({"name": src_veth_name, "ipv4_address": f"{str(network_address[1])}/{prefixlen}", "ipv6_address": f"{str(ipv6_net_address[1])}/64"})
                elif device["name"] == dst:
                    device.setdefault("interfaces", [])
                    interfaces = device["interfaces"]
                    interfaces.append({"name": dst_veth_name, "ipv4_address": f"{str(network_address[2])}/{prefixlen}", "ipv6_address": f"{str(ipv6_net_address[2])}/64"})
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

             print(f"[+] Allocated {loopback_ip} and {loopback_ipv6} to dummy int of {switch}")

        

    def _configure_h2s_veth(self, connections: list, previous_veth_index:int =0):
        config, ipr_host, client = self.config, self.ipr_host, self.client
        
        tenant_hosts = {} # tenant_hosts["name"] = [PC1, PC2 ...]
        host_ips = {} # host_ips["PC1"] = x.x.x.x
        host_ipv6 = {}
        switch_list = [d["name"] for d in config["teras:underlay"]["devices"]]
        host_list = []
        tenants = config["teras:tenants"]
        next_veth_index = previous_veth_index

        for tenant in tenants:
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

            # Put OpenFlow in this host's link only when its policy needs it.
            switch_veth_name = f"v{index}-{switch_device}"
            host_veth_name = f"v{index}-{host_device}"
            if self.access_control and self.access_control.uses_openflow(host_device):
                self.access_control.create_openflow_link(
                    ipr_host, index, host_device, host_veth_name, switch_veth_name
                )
            else:
                ipr_host.link("add", ifname=switch_veth_name, kind="veth", peer=host_veth_name)
            host_index, = ipr_host.link_lookup(ifname=host_veth_name)
            switch_index, = ipr_host.link_lookup(ifname=switch_veth_name)
            print(f"[+] Created link ends {switch_veth_name} and {host_veth_name}")


            try:
                switch_pid = client.containers.get(switch_device).attrs["State"]["Pid"]
                host_pid = client.containers.get(host_device).attrs["State"]["Pid"]
                #print(src_pid, dst_pid)
            except docker.errors.NotFound as e:
                print(f"[!] Docker container is not found! {str(e)}")
                return
            except docker.errors.APIError as e:
                print(f"[!] Docker API error. Are you running as root? {str(e)}")

            # Get access to the namespace
            ipr_end_host = pyroute2.IPRoute(netns=f"/proc/{host_pid}/ns/net")
            ipr_switch = pyroute2.IPRoute(netns=f"/proc/{switch_pid}/ns/net")

            # Move the named ends into the host and switch, including OpenFlow links.
            ipr_host.link('set', index=host_index, net_ns_fd=f"/proc/{host_pid}/ns/net")
            ipr_host.link('set', index=switch_index, net_ns_fd=f"/proc/{switch_pid}/ns/net")
            new_name_switch_veth = ipr_switch.get_links(ifname=switch_veth_name)[0]
            br_ifname = f"br_{tenant_host_belong_to}_{switch_device}"
            #print(br_ifname)
            bridge_int = ipr_switch.link_lookup(ifname=br_ifname)[0]
            #print(new_name_switch_veth, type(new_name_switch_veth))
            ipr_switch.link("set", index=new_name_switch_veth["index"], master=bridge_int)

            # Set the static filter before either end can carry traffic.
            if self.access_control:
                self.access_control.apply_static(host_device, switch_pid, switch_veth_name)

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
                
                # Configure backup routes
                # Get backup route
                backup_interface = None
                for interface in interfaces:
                    int_name = interface["name"]
                    if int_name == src_int:
                        continue # skip current int

                    ifindex = ipr.link_lookup(ifname=int_name)[0] 
                    ipr.route("add", dst=dst_ip, oif=ifindex, priority=200)
                    ipr.route("add", dst=dst_ipv6, oif=ifindex, priority=200)
                    print(f"[+] Appended backup routes to {dst_ip} via {int_name}")
                    print(f"[+] Appended backup routes to {dst_ipv6} via {int_name}")
                    break

                
    def dump_running_config(self):
        filename = "config/running_config.txt"
        with open(filename, "w", encoding="utf-8") as file:
            file.write(str(self.config))
        print(f"[+] Dump running config to {filename}")
                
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
        # Remove the ACL bridges before Docker removes their connected links.
        try:
            if self.access_control:
                self.access_control.close(self.ipr_host)
        finally:
            print("[+] Removing containers...")
            asyncio.run(self._shutdown_all(config["docker_containers"]))

        print(f"[+] Successfully removed the network")

    # Both ACL modes use the same underlay and tenant setup.
    def build_static(self, ipv4_underlay: bool = True, acl_mode: str | None = None):
        config = self.config
        
        try:
            # Check the ACL and its tools before starting any containers.
            if acl_mode:
                self.access_control = AccessControl(config, acl_mode)
            self.setup()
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
            # Stop the build if a host link could not be set up.
            if self._configure_h2s_veth(host_to_switch, next_veth_index) is None:
                return False
            self._configure_vxlan(ipv4_underlay)
            self._append_routes_to_switch()
            self.dump_running_config()
            # The CLI can start monitoring once setup has finished.
            return True

        except Exception as e:
            traceback.print_exception(e)
            # Let the CLI report a failed build and clean it up.
            return False
    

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
