"""Show traffic on the project's VXLAN links and restore an admin-down link."""

from contextlib import ExitStack
from dataclasses import dataclass
from time import monotonic

from docker.errors import APIError
from pyroute2 import IPRoute
from pyroute2.netlink.exceptions import NetlinkError


POLL_SECONDS = 5
DOWN_SAMPLES = 2
REPAIR_COOLDOWN = 30
MAX_REPAIRS = 2
IFF_UP = 0x1


@dataclass
class VxlanPort:
    name: str
    bridge: str
    vni: int
    identity: tuple[int, int] | None = None
    down_samples: int = 0
    attempts: int = 0
    retry_after: float = 0.0

    def find(self, links):
        vxlan = links.get(self.name)
        bridge = links.get(self.bridge)
        if vxlan is None or bridge is None:
            return None
        info = vxlan.get_attr("IFLA_LINKINFO")
        bridge_info = bridge.get_attr("IFLA_LINKINFO")
        if info is None or info.get_attr("IFLA_INFO_KIND") != "vxlan":
            return None
        if bridge_info is None or bridge_info.get_attr("IFLA_INFO_KIND") != "bridge":
            return None
        data = info.get_attr("IFLA_INFO_DATA")
        if data is None or data.get_attr("IFLA_VXLAN_ID") != self.vni:
            return None
        if vxlan.get_attr("IFLA_MASTER") != bridge["index"]:
            return None

        identity = (vxlan["index"], bridge["index"])
        if self.identity is None:
            self.identity = identity
        if identity == self.identity:
            return vxlan
        return None


def _links(ipr):
    return {link.get_attr("IFLA_IFNAME"): link for link in ipr.get_links()}


def _sample(ipr, port, links, stop_event):
    link = port.find(links)
    if link is None:
        port.down_samples = 0
        print(f"[C5] {port.name} is missing or has changed. Repair skipped.", flush=True)
        return

    admin_up = bool(link["flags"] & IFF_UP)
    admin = "up" if admin_up else "down"
    oper = link.get_attr("IFLA_OPERSTATE") or "unknown"
    stats = link.get_attr("IFLA_STATS64") or link.get_attr("IFLA_STATS") or {}
    rx = stats.get("rx_packets", "unavailable")
    tx = stats.get("tx_packets", "unavailable")
    print(f"[C5] {port.name}: admin={admin} oper={oper} rx_packets={rx} tx_packets={tx}", flush=True)

    # An operational fault alone does not call for a change to the admin state.
    port.down_samples = 0 if admin_up else port.down_samples + 1
    if port.down_samples < DOWN_SAMPLES or port.attempts >= MAX_REPAIRS:
        return
    if monotonic() < port.retry_after or stop_event.is_set():
        return

    # Check the same port again before changing it.
    current = port.find(_links(ipr))
    if current is None or current["flags"] & IFF_UP or stop_event.is_set():
        port.down_samples = 0
        return
    port.attempts += 1
    port.retry_after = monotonic() + REPAIR_COOLDOWN
    port.down_samples = 0
    ipr.link("set", index=current["index"], state="up")
    verified = port.find(_links(ipr))
    restored = verified is not None and bool(verified["flags"] & IFF_UP)
    result = "admin state restored" if restored else "admin state still down or unavailable"
    print(f"[C5] {port.name}: {result} (attempt {port.attempts}/{MAX_REPAIRS})", flush=True)


def monitor_network(config, stop_event):
    """Run until the CLI signals teardown. Monitor only switches built this run."""
    switch_names = {device["name"] for device in config["underlay"]["devices"]}
    targets = []
    with ExitStack() as stack:
        for container in config["docker_containers"]:
            switch = container.name
            if switch not in switch_names or stop_event.is_set():
                continue
            try:
                container.reload()
                pid = container.attrs["State"]["Pid"]
                if pid <= 0:
                    print(f"[C5] {switch} is stopped.", flush=True)
                    continue
                ipr = stack.enter_context(IPRoute(netns=f"/proc/{pid}/ns/net"))
            except (APIError, OSError, NetlinkError) as error:
                print(f"[C5] Cannot monitor {switch}: {error}", flush=True)
                continue
            ports = [
                VxlanPort(f"vxl_{t['name']}{switch}", f"br_{t['name']}_{switch}", t["vni"])
                for t in config["tenants"]
            ]
            targets.append((switch, ipr, ports))

        while targets and not stop_event.is_set():
            for switch, ipr, ports in targets:
                try:
                    links = _links(ipr)
                except (OSError, NetlinkError) as error:
                    print(f"[C5] Cannot read links on {switch}: {error}", flush=True)
                    for port in ports:
                        port.down_samples = 0
                    continue
                for port in ports:
                    try:
                        _sample(ipr, port, links, stop_event)
                    except (OSError, NetlinkError) as error:
                        port.down_samples = 0
                        print(f"[C5] {port.name}: could not check or restore link: {error}", flush=True)
            stop_event.wait(POLL_SECONDS)
