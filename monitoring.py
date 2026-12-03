from dataclasses import dataclass
from time import monotonic


SAMPLE_SECONDS = 1
RETRY_SECONDS = 10
MAX_ATTEMPTS = 2
IFF_UP = 1


def _links_by_name(route):
    return {link.get_attr("IFLA_IFNAME"): link for link in route.get_links()}


def _link_info(link, kind):
    info = link.get_attr("IFLA_LINKINFO")
    if info is not None and info.get_attr("IFLA_INFO_KIND") == kind:
        return info
    return None


def _identity(links, name, bridge_name, vni):
    link = links.get(name)
    bridge = links.get(bridge_name)
    if link is None or bridge is None or link.get_attr("IFLA_MASTER") != bridge["index"]:
        return None
    if _link_info(bridge, "bridge") is None:
        return None
    info = _link_info(link, "vxlan")
    data = info.get_attr("IFLA_INFO_DATA") if info is not None else None
    if data is None or data.get_attr("IFLA_VXLAN_ID") != vni:
        return None
    return (
        link["index"],
        bridge["index"],
        link.get_attr("IFLA_ADDRESS"),
        link.get_attr("IFLA_IFALIAS"),
        bridge.get_attr("IFLA_IFALIAS"),
    )


@dataclass
class _TunnelMonitor:
    name: str
    bridge_name: str
    vni: int
    namespace: tuple
    identity: tuple
    down_since: float | None = None
    attempts: int = 0
    retry_at: float = 0
    checking_repair: bool = False

    def reset_observation(self):
        self.down_since = None
        self.checking_repair = False

    def check(self, route, links, now, stop):
        if self.checking_repair:
            self.checking_repair = False
            if links[self.name]["flags"] & IFF_UP:
                self.down_since = None
                return "restored"
            return "still_down"

        if links[self.name]["flags"] & IFF_UP or not links[self.bridge_name]["flags"] & IFF_UP:
            self.down_since = None
            return None
        if self.down_since is None:
            self.down_since = now
            return None
        if now - self.down_since < SAMPLE_SECONDS or now < self.retry_at:
            return None
        if self.attempts >= MAX_ATTEMPTS:
            return "limit_reached"
        if stop is not None and stop.is_set():
            return None

        # Recheck the real port and its bridge immediately before bringing it up.
        latest = _links_by_name(route)
        if (
            _identity(latest, self.name, self.bridge_name, self.vni) != self.identity
            or latest[self.name]["flags"] & IFF_UP
            or not latest[self.bridge_name]["flags"] & IFF_UP
            or (stop is not None and stop.is_set())
        ):
            self.down_since = None
            return None

        self.attempts += 1
        self.retry_at = now + RETRY_SECONDS
        route.link("set", index=self.identity[0], state="up")
        self.checking_repair = True
        return "requested"


class VXLANMonitor:
    """Read and repair VXLAN ports on one populated Network instance."""

    def __init__(self, network):
        self.network = network
        self.tunnels = {}

    def sample(self, stop=None) -> list[dict]:
        """Return one snapshot of counters and repair outcomes. Serialize calls."""
        from docker.errors import DockerException
        from pyroute2 import IPRoute
        from pyroute2.netlink.exceptions import NetlinkError

        config = self.network.config
        switches = {device["name"] for device in config["teras:underlay"]["devices"]}
        samples = []
        for container in tuple(config["docker_containers"]):
            if stop is not None and stop.is_set():
                break
            switch = container.name
            if switch not in switches:
                continue
            try:
                container.reload()
                pid = container.attrs["State"]["Pid"]
                if pid <= 0:
                    raise OSError("switch is not running")
                with IPRoute(netns=f"/proc/{pid}/ns/net") as route:
                    links = _links_by_name(route)
                    for tenant in config["teras:tenants"]:
                        if stop is not None and stop.is_set():
                            break
                        try:
                            samples.append(
                                self._sample_tunnel(
                                    route, links, switch, (container.id, pid), tenant, stop
                                )
                            )
                        except (OSError, NetlinkError) as error:
                            name = f"vxl_{tenant['name']}{switch}"
                            monitor = self.tunnels.get((switch, name))
                            if monitor is not None:
                                monitor.reset_observation()
                            samples.append({"switch": switch, "interface": name, "error": str(error)})
            except (DockerException, OSError, NetlinkError) as error:
                for (name, _), monitor in self.tunnels.items():
                    if name == switch:
                        monitor.reset_observation()
                samples.append({"switch": switch, "error": str(error)})
        return samples

    def _sample_tunnel(self, route, links, switch, namespace, tenant, stop):
        tenant_name, vni = tenant["name"], tenant["vni"]
        name, bridge_name = f"vxl_{tenant_name}{switch}", f"br_{tenant_name}_{switch}"
        key = (switch, name)
        identity = _identity(links, name, bridge_name, vni)
        sample = {"switch": switch, "interface": name}
        monitor = self.tunnels.get(key)
        if identity is None or (
            monitor is not None and (monitor.namespace != namespace or monitor.identity != identity)
        ):
            if monitor is not None:
                monitor.reset_observation()
            return {**sample, "error": "VXLAN port missing or changed"}

        link = links[name]
        admin_up = bool(link["flags"] & IFF_UP)
        stats = link.get_attr("IFLA_STATS64") or link.get_attr("IFLA_STATS") or {}
        sample.update(
            admin_up=admin_up,
            rx_packets=stats.get("rx_packets"),
            tx_packets=stats.get("tx_packets"),
            repair_attempts=0,
            repair=None,
        )
        if monitor is None:
            # Enroll only ports observed healthy in this run.
            if admin_up and links[bridge_name]["flags"] & IFF_UP:
                self.tunnels[key] = _TunnelMonitor(name, bridge_name, vni, namespace, identity)
            return sample

        sample["repair"] = monitor.check(route, links, monotonic(), stop)
        sample["repair_attempts"] = monitor.attempts
        return sample


def monitor_network(network, stop):
    """Show the first reading and any changes until the caller sets its stop Event."""
    monitor = VXLANMonitor(network)
    previous_reports = {}
    while not stop.is_set():
        samples = monitor.sample(stop)
        if not samples and not stop.is_set():
            raise RuntimeError("No running switch VXLAN ports to monitor.")
        current_reports = {}
        for sample in samples:
            label = sample["switch"]
            if "interface" in sample:
                label = f"{label}/{sample['interface']}"
            previous_state, previous_repair = previous_reports.get(label, (None, None))
            if "error" in sample:
                error = sample["error"]
                state = f"error: {error}"
                current_reports[label] = (state, None)
                if state != previous_state:
                    print(f"[C5] {label} {error}", flush=True)
                continue
            state = "UP" if sample["admin_up"] else "DOWN"
            if state != previous_state:
                print(
                    f"[C5] {label} {state} rx_packets={sample['rx_packets']} "
                    f"tx_packets={sample['tx_packets']}",
                    flush=True,
                )
            repair = sample["repair"]
            # Keep the last repair message so the same limit does not fill the log.
            repair_event = previous_repair
            if repair is not None:
                attempts = sample["repair_attempts"]
                repair_event = (repair, attempts)
                if repair_event != previous_repair:
                    print(
                        f"[C5] {label} repair={repair} attempts={attempts}/{MAX_ATTEMPTS}",
                        flush=True,
                    )
            current_reports[label] = (state, repair_event)
        previous_reports = current_reports
        stop.wait(SAMPLE_SECONDS)


def main(argv=None) -> int:
    import argparse
    from threading import Event

    parser = argparse.ArgumentParser(description="Build the C5 network and monitor its VXLAN ports.")
    parser.add_argument("-f", "--intent-file", default="config/intent.yaml")
    parser.add_argument("--venv", default=".env")
    parser.add_argument("--underlay", choices=("ipv4", "ipv6"), default="ipv4")
    args = parser.parse_args(argv)

    from network import Network

    network = Network(args.intent_file, args.venv)
    try:
        if not network.build_static(ipv4_underlay=args.underlay == "ipv4"):
            return 1
        monitor_network(network, Event())
        return 0
    except KeyboardInterrupt:
        return 130
    finally:
        network.shutdown()


if __name__ == "__main__":
    raise SystemExit(main())
