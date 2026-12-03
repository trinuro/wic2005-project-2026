from contextlib import ExitStack
from dataclasses import dataclass
from time import monotonic


SAMPLE_SECONDS = 1
DOWN_SAMPLES = 2
RETRY_SECONDS = 10
MAX_ATTEMPTS = 2
IFF_UP = 1


def _links_by_name(route):
    return {link.get_attr("IFLA_IFNAME"): link for link in route.get_links()}


def _identity(links, name, bridge_name, vni):
    link = links.get(name)
    bridge = links.get(bridge_name)
    if link is None or bridge is None or link.get_attr("IFLA_MASTER") != bridge["index"]:
        return None
    bridge_info = bridge.get_attr("IFLA_LINKINFO")
    if bridge_info is None or bridge_info.get_attr("IFLA_INFO_KIND") != "bridge":
        return None
    info = link.get_attr("IFLA_LINKINFO")
    if info is None or info.get_attr("IFLA_INFO_KIND") != "vxlan":
        return None
    data = info.get_attr("IFLA_INFO_DATA")
    if data is None or data.get_attr("IFLA_VXLAN_ID") != vni:
        return None
    return link["index"], bridge["index"], link.get_attr("IFLA_ADDRESS")


@dataclass
class TunnelMonitor:
    switch: str
    name: str
    bridge_name: str
    vni: int
    identity: tuple
    down_samples: int = 0
    attempts: int = 0
    retry_at: float = 0
    checking_repair: bool = False

    def sample(self, route, links, now, stop):
        label = f"{self.switch}/{self.name}"
        if _identity(links, self.name, self.bridge_name, self.vni) != self.identity:
            self.down_samples = 0
            self.checking_repair = False
            return f"{label} missing or changed"

        link = links[self.name]
        up = bool(link["flags"] & IFF_UP)
        stats = link.get_attr("IFLA_STATS64") or link.get_attr("IFLA_STATS") or {}
        received = stats.get("rx_packets", "n/a")
        sent = stats.get("tx_packets", "n/a")
        state = "UP" if up else "DOWN"
        status = f"{label} {state} rx_packets={received} tx_packets={sent}"

        if self.checking_repair:
            result = "restored" if up else "still down"
            print(f"[C5] {label} {result} after attempt {self.attempts}", flush=True)
            self.checking_repair = False

        self.down_samples = 0 if up else self.down_samples + 1
        if self.down_samples < DOWN_SAMPLES or now < self.retry_at or stop.is_set():
            return status
        if self.attempts >= MAX_ATTEMPTS:
            return f"{status} repair limit reached"

        # Check the link again just before changing it.
        latest = _links_by_name(route)
        if (
            _identity(latest, self.name, self.bridge_name, self.vni) != self.identity
            or latest[self.name]["flags"] & IFF_UP
            or stop.is_set()
        ):
            self.down_samples = 0
            return status

        self.attempts += 1
        self.retry_at = now + RETRY_SECONDS
        print(f"[C5] Bringing {label} up (attempt {self.attempts}/{MAX_ATTEMPTS})", flush=True)
        route.link("set", index=self.identity[0], state="up")
        self.checking_repair = True
        return status


def monitor_network(network, stop):
    """Watch the VXLAN ports created by the current network run."""
    from pyroute2 import IPRoute
    from pyroute2.netlink.exceptions import NetlinkError

    config = network.config
    tenants = config["teras:tenants"]
    switches = {device["name"] for device in config["teras:underlay"]["devices"]}
    with ExitStack() as resources:
        watched = []
        for container in config["docker_containers"]:
            if stop.is_set():
                return
            if container.name not in switches:
                continue
            switch = container.name
            container.reload()
            pid = container.attrs["State"]["Pid"]
            if pid <= 0:
                print(f"[C5] {switch} is not running", flush=True)
                continue

            # Keep one socket in this namespace for the full run.
            route = resources.enter_context(IPRoute(netns=f"/proc/{pid}/ns/net"))
            links = _links_by_name(route)
            monitors = []
            for tenant in tenants:
                tenant_name = tenant["name"]
                name = f"vxl_{tenant_name}{switch}"
                bridge_name = f"br_{tenant_name}_{switch}"
                identity = _identity(links, name, bridge_name, tenant["vni"])
                if identity is None:
                    print(f"[C5] {switch}/{name} missing or changed at startup", flush=True)
                    continue
                monitors.append(TunnelMonitor(switch, name, bridge_name, tenant["vni"], identity))
            if monitors:
                watched.append((route, monitors))

        while watched and not stop.is_set():
            for route, monitors in watched:
                if stop.is_set():
                    return
                try:
                    links = _links_by_name(route)
                except (OSError, NetlinkError) as error:
                    print(f"[C5] Could not read {monitors[0].switch}: {error}", flush=True)
                    for monitor in monitors:
                        monitor.down_samples = 0
                        monitor.checking_repair = False
                    continue
                for monitor in monitors:
                    try:
                        print(f"[C5] {monitor.sample(route, links, monotonic(), stop)}", flush=True)
                    except (OSError, NetlinkError) as error:
                        print(f"[C5] Could not check or fix {monitor.switch}/{monitor.name}: {error}", flush=True)
            stop.wait(SAMPLE_SECONDS)
