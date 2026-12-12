"""Apply Teras host-pair ACLs to a static Network build."""

import ipaddress
import secrets
import shutil
import subprocess


def blocked_destinations(config: dict) -> dict[str, tuple[str, ...]]:
    """Read the ordered ACL and keep the blocked pairs within each tenant."""
    tenant_by_host = {
        host["name"]: tenant["name"]
        for tenant in config.get("teras:tenants", [])
        for host in tenant.get("hosts", [])
    }
    blocked = {}
    seen = set()
    for rule in config.get("teras:acls", []):
        src, dst, action = rule["src"], rule["dst"], rule["action"]
        if (
            src == dst
            or src not in tenant_by_host
            or dst not in tenant_by_host
            or tenant_by_host[src] != tenant_by_host[dst]
        ):
            raise ValueError(f"ACL {src} to {dst} must use two hosts in the same tenant")
        if action not in ("allow", "block"):
            raise ValueError(f"Unknown ACL action for {src} to {dst}: {action}")
        if (src, dst) not in seen and action == "block":
            blocked.setdefault(src, []).append(dst)
        seen.add((src, dst))
    return {src: tuple(targets) for src, targets in blocked.items()}


def run_command(*args, input_text=None):
    result = subprocess.run(
        args, input=input_text, capture_output=True, text=True, timeout=15
    )
    if result.returncode:
        raise RuntimeError(f"{' '.join(args)} failed: {result.stderr.strip()}")
    return result.stdout.strip()


class AccessControl:
    """Validate the selected backend and track the OVS objects it creates."""

    def __init__(self, config: dict, mode: str):
        if mode not in ("static", "openflow"):
            raise ValueError(f"Unknown ACL mode: {mode}")
        self.mode = mode
        self.token = secrets.token_hex(3)
        self.bridges = []
        self.peers = []
        blocked = blocked_destinations(config)
        hosts = {
            host["name"]: host
            for tenant in config.get("teras:tenants", [])
            for host in tenant.get("hosts", [])
        }
        destination_ips = {}
        for dst in {dst for destinations in blocked.values() for dst in destinations}:
            try:
                addresses = tuple(
                    ipaddress.ip_interface(hosts[dst][f"ipv{version}_address"]).ip
                    for version in (4, 6)
                )
            except (KeyError, ValueError) as error:
                raise ValueError(f"ACL destination {dst} needs valid IPv4 and IPv6 addresses") from error
            if (addresses[0].version, addresses[1].version) != (4, 6):
                raise ValueError(f"ACL destination {dst} needs valid IPv4 and IPv6 addresses")
            destination_ips[dst] = addresses
        self.targets = {
            src: tuple(address for dst in destinations for address in destination_ips[dst])
            for src, destinations in blocked.items()
        }
        if self.targets:
            programs = ("nsenter", "tc") if mode == "static" else ("ovs-vsctl", "ovs-ofctl")
            for program in programs:
                if shutil.which(program) is None:
                    raise RuntimeError(f"{mode} ACL mode needs {program} on the Linux host")
            if mode == "openflow":
                run_command("ovs-vsctl", "--timeout=5", "show")

    def uses_openflow(self, source: str) -> bool:
        return self.mode == "openflow" and source in self.targets

    def apply_static(self, source: str, switch_pid: int, switch_port: str) -> None:
        if self.mode != "static" or source not in self.targets:
            return
        tc = ("nsenter", "--target", str(switch_pid), "--net", "tc")
        run_command(*tc, "qdisc", "add", "dev", switch_port, "clsact")
        for priority, address in enumerate(dict.fromkeys(self.targets[source]), 1):
            protocol = "ip" if address.version == 4 else "ipv6"
            run_command(
                *tc, "filter", "add", "dev", switch_port, "ingress",
                "protocol", protocol, "pref", str(priority), "flower", "skip_hw",
                "dst_ip", str(address), "action", "drop",
            )

    def create_openflow_link(
        self, ipr, index: int, source: str, host_port: str, switch_port: str
    ) -> None:
        if not self.uses_openflow(source):
            raise ValueError(f"No OpenFlow ACL configured for {source}")
        bridge = f"acl{self.token}{index:x}"
        host_peer, switch_peer = f"{bridge}h", f"{bridge}s"

        for edge, peer in ((host_port, host_peer), (switch_port, switch_peer)):
            ipr.link("add", ifname=peer, kind="veth", peer=edge)
            self.peers.append(peer)
            ipr.link("set", index=ipr.link_lookup(ifname=peer)[0], state="up")

        # Keep the two sides of this host link on their own OVS bridge.
        vsctl = ("ovs-vsctl", "--timeout=5")
        run_command(
            *vsctl, "--no-wait", "add-br", bridge, "--", "set", "Bridge", bridge,
            "protocols=OpenFlow13", "fail_mode=secure",
        )
        self.bridges.append(bridge)
        run_command(*vsctl, "add-port", bridge, host_peer, "--", "add-port", bridge, switch_peer)
        host_ofport = int(run_command(*vsctl, "get", "Interface", host_peer, "ofport"))
        switch_ofport = int(run_command(*vsctl, "get", "Interface", switch_peer, "ofport"))
        if not (0 < host_ofport < 0xff00 and 0 < switch_ofport < 0xff00):
            raise RuntimeError(f"Open vSwitch did not create both OpenFlow ports on {bridge}")

        flows = [
            "priority=0,actions=drop",
            f"priority=10,in_port={host_ofport},actions=output:{switch_ofport}",
            f"priority=10,in_port={switch_ofport},actions=output:{host_ofport}",
        ]
        for address in dict.fromkeys(self.targets[source]):
            match = "ip,nw_dst" if address.version == 4 else "ipv6,ipv6_dst"
            flows.append(f"priority=100,in_port={host_ofport},{match}={address},actions=drop")
        run_command(
            "ovs-ofctl", "-O", "OpenFlow13", "add-flows", bridge, "-",
            input_text="\n".join(flows) + "\n",
        )
        print(f"[+] OpenFlow ACL for {source} on {bridge}")

    def close(self, ipr):
        for bridge in self.bridges.copy():
            try:
                run_command("ovs-vsctl", "--timeout=5", "--if-exists", "del-br", bridge)
            except (OSError, RuntimeError, subprocess.TimeoutExpired) as error:
                print(f"[!] Could not remove ACL bridge {bridge}: {error}")
            else:
                self.bridges.remove(bridge)
        for peer in self.peers.copy():
            for index in ipr.link_lookup(ifname=peer):
                ipr.link("del", index=index)
            self.peers.remove(peer)
