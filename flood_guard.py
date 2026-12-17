"""C6 protection: detect a flooding host and block it for a short time.

nftables does both the detecting and the blocking, so it works at packet speed
and keeps working if Python or ONOS stops. Python only installs the rules and
prints when a host is blocked or unblocked.

Where the rules go depends on how the switch forwards packets:

- Static mode: in the switch, on the Linux bridge (forward hook).
- OpenFlow mode: on the host's end of its cable (egress hook). Userspace Open
  vSwitch reads packets before an nftables hook on the switch port can drop
  them, so rules on the switch side would have no effect.

Tenants share IP addresses, so a source is tracked by its own port, not by IP
alone. Each port has one host, and packets that do not carry that host's
address are dropped, so blocking the port blocks exactly one host.

Only new requests are counted (ping requests, TCP SYN, all UDP). Ping and TCP
replies are not, or the victim of a flood could be blocked for answering it.
"""

from __future__ import annotations

import ipaddress
import json
import subprocess
from dataclasses import dataclass, field
from threading import Event, Thread
from time import monotonic

TABLE = "ddos_guard"
CONFIG_KEY = "teras:flood-protection"
POLL_SECONDS = 1
COMMAND_TIMEOUT = 15


class FloodGuardError(RuntimeError):
    pass


@dataclass(frozen=True)
class Settings:
    # Same defaults as YANG/teras.yang. Yangson does not fill them in.
    packets_per_second: int = 1000
    burst: int = 100
    block_seconds: int = 60


@dataclass(frozen=True)
class Port:
    host: str
    switch: str
    interface: str
    ipv4: str
    ipv6: str


@dataclass(frozen=True)
class Target:
    """One network namespace that gets its own ddos_guard table."""

    container: str
    family: str  # "bridge" in a switch, "netdev" in a host
    ports: tuple[Port, ...]


def read_settings(config: dict) -> Settings:
    """Return the limits. Protection is always on; a missing section uses the defaults."""
    section = config.get(CONFIG_KEY) or {}
    return Settings(
        packets_per_second=section.get("packets-per-second", Settings.packets_per_second),
        burst=section.get("burst", Settings.burst),
        block_seconds=section.get("block-seconds", Settings.block_seconds),
    )


def build_targets(config: dict, mode: str) -> list[Target]:
    """Work out which container and interface guards each host."""
    if mode not in ("static", "openflow"):
        raise ValueError(f"Unknown flood guard mode: {mode}")
    links = config.get("teras:connections", {}).get("h2s_detailed")
    if not links:
        raise FloodGuardError("Host links are missing. Install the flood guard after they are built.")

    by_container: dict[str, list[Port]] = {}
    for link in links:
        static = mode == "static"
        port = Port(
            host=link["host"],
            switch=link["switch"],
            interface=link["switch_port"] if static else link["host_port"],
            ipv4=str(ipaddress.ip_interface(link["ipv4_address"]).ip),
            ipv6=str(ipaddress.ip_interface(link["ipv6_address"]).ip),
        )
        by_container.setdefault(link["switch"] if static else link["host"], []).append(port)
    family = "bridge" if mode == "static" else "netdev"
    return [Target(name, family, tuple(ports)) for name, ports in by_container.items()]


def render_ruleset(target: Target, settings: Settings) -> str:
    """Build the full nft script for one namespace. Loading it twice is safe."""
    if target.family == "bridge":
        name_match = "iifname"
        hook = "type filter hook forward priority -10; policy accept;"
    else:
        name_match = "oifname"
        hook = (
            f'type filter hook egress device "{target.ports[0].interface}" '
            "priority 0; policy accept;"
        )
    limit = (
        f"update @rate {{ {name_match} limit rate over "
        f"{settings.packets_per_second}/second burst {settings.burst} packets }} "
        f"add @blocked {{ {name_match} }}"
    )

    counters, chains, jumps = [], [], []
    for index, port in enumerate(target.ports):
        counters += [f"  counter requests_{index} {{ }}", f"  counter dropped_{index} {{ }}"]
        jumps.append(f'    {name_match} "{port.interface}" jump port_{index}')
        chains.append(
            f"""  chain count_{index} {{
    counter name requests_{index}
    {limit} counter name dropped_{index} drop
  }}
  chain fake_{index} {{
    counter name requests_{index}
    {limit}
    counter name dropped_{index} drop
  }}
  chain port_{index} {{
    {name_match} @blocked counter name dropped_{index} drop
    ip saddr != {port.ipv4} goto fake_{index}
    ip6 saddr != {{ {port.ipv6}, ::, fe80::/10 }} goto fake_{index}
    icmp type echo-request goto count_{index}
    icmpv6 type echo-request goto count_{index}
    tcp flags & (syn | ack) == syn goto count_{index}
    meta l4proto udp goto count_{index}
  }}"""
        )

    newline = "\n"
    # "add" then "delete" clears an older table without failing on a first run.
    return f"""add table {target.family} {TABLE}
delete table {target.family} {TABLE}
table {target.family} {TABLE} {{
  set rate {{
    type ifname; size 1024; flags dynamic,timeout; timeout 10s;
  }}
  set blocked {{
    type ifname; size 1024; flags dynamic,timeout; timeout {settings.block_seconds}s;
  }}
{newline.join(counters)}
{newline.join(chains)}
  chain guard {{
    {hook}
{newline.join(jumps)}
  }}
}}
"""


def _nft(pid: int, *args: str, ruleset: str | None = None) -> str:
    try:
        result = subprocess.run(
            ["nsenter", f"--net=/proc/{pid}/ns/net", "nft", *args],
            input=ruleset, text=True, capture_output=True, timeout=COMMAND_TIMEOUT,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise FloodGuardError(f"Could not run nft: {error}") from error
    if result.returncode:
        raise FloodGuardError(f"nft failed: {result.stderr.strip()}")
    return result.stdout


def parse_state(output: str) -> tuple[set[str], dict[str, int]]:
    """Read blocked interface names and packet counters from `nft -j list table`."""
    blocked, counters = set(), {}
    for item in json.loads(output)["nftables"]:
        if "counter" in item:
            counters[item["counter"]["name"]] = item["counter"]["packets"]
        elif "set" in item and item["set"]["name"] == "blocked":
            for element in item["set"].get("elem", []):
                if isinstance(element, dict):
                    element = element["elem"]["val"]
                blocked.add(element)
    return blocked, counters


@dataclass
class _PortState:
    blocked: bool = False
    seen: int = 0
    dropped: int = 0
    dropped_at_block: int = 0


@dataclass
class FloodGuard:
    """Installed rules plus a background thread that reports what they do."""

    targets: list[Target]
    pids: dict[str, int]
    settings: Settings
    _states: dict[str, _PortState] = field(default_factory=dict)
    _errors: dict[str, str] = field(default_factory=dict)
    _last_poll: float | None = None
    _stop: Event = field(default_factory=Event)
    _thread: Thread | None = None

    def poll(self, now: float | None = None) -> list[str]:
        """Read every table once and return a message for each change."""
        now = monotonic() if now is None else now
        elapsed = None if self._last_poll is None else now - self._last_poll
        self._last_poll = now
        messages = []
        for target in self.targets:
            try:
                blocked, counters = parse_state(
                    _nft(self.pids[target.container], "-j", "list", "table", target.family, TABLE)
                )
            except (FloodGuardError, ValueError, KeyError) as error:
                # Report a broken guard once, not every second.
                if self._errors.get(target.container) != str(error):
                    self._errors[target.container] = str(error)
                    messages.append(f"[C6] Cannot read flood guard on {target.container}: {error}")
                continue
            if self._errors.pop(target.container, None):
                messages.append(f"[C6] Flood guard on {target.container} is readable again")
            for index, port in enumerate(target.ports):
                message = self._update(
                    port,
                    port.interface in blocked,
                    counters.get(f"requests_{index}", 0),
                    counters.get(f"dropped_{index}", 0),
                    elapsed,
                )
                if message:
                    messages.append(message)
        return messages

    def _update(self, port, is_blocked, requests, dropped, elapsed) -> str | None:
        state = self._states.setdefault(port.interface, _PortState())
        # After a block, packets are only in "dropped", so add both. The packet
        # that triggers a block is in both, which is too small to matter here.
        seen = requests + dropped
        rate = round((seen - state.seen) / elapsed) if elapsed else None
        was_blocked, dropped_before = state.blocked, state.dropped
        state.blocked, state.seen, state.dropped = is_blocked, seen, dropped

        label = f"[C6] {port.host} ({port.ipv4}) on {port.switch}"
        if is_blocked and not was_blocked:
            state.dropped_at_block = dropped_before
            speed = f", about {rate} packets/s" if rate is not None else ""
            return f"{label} BLOCKED for {self.settings.block_seconds}s{speed}"
        if was_blocked and not is_blocked:
            return f"{label} UNBLOCKED, {dropped - state.dropped_at_block} packets dropped"
        return None

    def start(self) -> None:
        """Print alerts in the background until stop() is called."""
        if self._thread is None:
            self._thread = Thread(target=self._run, name="teras-flood-guard", daemon=True)
            self._thread.start()

    def _run(self) -> None:
        while not self._stop.is_set():
            for message in self.poll():
                print(f"\n{message}", flush=True)
            self._stop.wait(POLL_SECONDS)

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=COMMAND_TIMEOUT)
            self._thread = None


def install(config: dict, client, mode: str) -> FloodGuard:
    """Load the rules for every host. Raise if any host would be left unprotected."""
    settings = read_settings(config)
    targets = build_targets(config, mode)
    pids = {}
    for target in targets:
        pid = client.containers.get(target.container).attrs["State"]["Pid"]
        if not pid:
            raise FloodGuardError(f"{target.container} is not running")
        _nft(pid, "-f", "-", ruleset=render_ruleset(target, settings))
        pids[target.container] = pid
    hosts = sum(len(target.ports) for target in targets)
    print(
        f"[+] C6 flood protection on {hosts} host(s): over {settings.packets_per_second} "
        f"new requests/s (burst {settings.burst}) is blocked for {settings.block_seconds}s"
    )
    return FloodGuard(targets, pids, settings)
