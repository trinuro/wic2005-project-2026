"""C5: monitor and re-enable managed ports on the ONOS-controlled OVS switches."""

import argparse
import re
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from threading import Event
from time import monotonic
from types import SimpleNamespace


SAMPLE_SECONDS = 1
RETRY_SECONDS = 10

# ovs-ofctl show reports administrative config separately from carrier state.
_PORT = re.compile(
    r"^\s*(\d+)\(([^)]+)\): addr:([0-9a-fA-F:]+)\s+"
    r"config:\s*([^\n]+)\s+state:\s*([^\n]+)", re.MULTILINE
)
_STATS = re.compile(r"port\s+(\d+): rx pkts=(\d+),[^\n]*\n\s*tx pkts=(\d+),")


def _running_config(client, venv):
    import yaml
    from config_verification import verify_running_config

    path = Path("config/running_config.txt")
    if not path.exists():
        raise RuntimeError("Start main.py and wait for the Exit prompt before running C3 or C5.")
    try:
        config = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise RuntimeError(f"Cannot read {path}. Wait for main.py to finish building.") from exc
    if not isinstance(config, dict) or not verify_running_config(config, venv):
        raise RuntimeError(f"Invalid running configuration in {path}.")
    underlay = config["teras:underlay"]
    controller = underlay.get("controller", {}).get("name")
    if not controller or not all(device.get("dpid") for device in underlay["devices"]):
        raise RuntimeError("Start main.py in its default OpenFlow mode first.")

    # Resolve once by name and retain Docker's container IDs for subsequent calls.
    roles = {d["name"]: "switch" for d in underlay["devices"]}
    for tenant in config["teras:tenants"]:
        roles.update({host["name"]: "host" for host in tenant["hosts"]})
    roles[controller] = "controller"
    containers = []
    for name, role in roles.items():
        container = client.containers.get(name)
        labels = container.labels
        if (
            container.status != "running"
            or labels.get("teras.managed") != "true"
            or labels.get("teras.mode") != "openflow"
            or labels.get("teras.role") != role
        ):
            raise RuntimeError(f"{name} is not a running Teras OpenFlow {role}.")
        if role != "controller":
            containers.append(container)
    return {**config, "docker_containers": containers}


@contextmanager
def running_openflow(venv):
    """Share main.py's live topology with C3 and C5. Close only our Docker client."""
    import docker

    try:
        client = docker.from_env()
        try:
            config = _running_config(client, venv)
            print("[+] Using the running ONOS/OVS network from main.py.", flush=True)
            yield SimpleNamespace(config=config)
        finally:
            client.close()
    except docker.errors.DockerException as exc:
        raise RuntimeError(f"Check Docker and the running main.py network: {exc}") from exc


def ofctl(container, command, *args):
    """Issue an OpenFlow 1.3 request to br0 inside the selected switch."""
    code, output = container.exec_run([
        "ovs-ofctl", "-O", "OpenFlow13", "--timeout=3", "--no-names", command, "br0", *args,
    ])
    result = output.decode(errors="replace")
    if code != 0:
        raise RuntimeError(f"{container.name} {command} failed ({code}): {result.strip()}")
    return result


@dataclass(frozen=True)
class _Port:
    number: str
    mac: str
    admin_up: bool
    link_up: bool

    @property
    def state(self):
        if not self.admin_up:
            return "DOWN"
        return "UP" if self.link_up else "LINK_DOWN"


def _read_ports(container, dpid):
    output = ofctl(container, "show")
    found = re.search(r"dpid:([0-9a-fA-F]{16})\b", output)
    if not found or f"of:{found[1].lower()}" != dpid:
        raise RuntimeError("Unexpected OpenFlow datapath on br0")
    return {
        name: _Port(number, mac.lower(), "PORT_DOWN" not in config, "LINK_DOWN" not in state)
        for number, name, mac, config, state in _PORT.findall(output)
    }


def _managed_ports(config):
    connections = config["teras:connections"]
    for link in connections.get("h2s_detailed", []):
        yield link["switch"], link["switch_port"]
    for link in connections.get("s2s_detailed", []):
        yield link["src"], link["src_int_name"]
        yield link["dst"], link["dst_int_name"]


@dataclass
class _PortMonitor:
    name: str
    expected_mac: str | None
    number: str | None = None
    down_since: float | None = None
    attempts: int = 0
    retry_at: float = 0
    checking_repair: bool = False

    def validate(self, port):
        if (
            port is None
            or (self.expected_mac and port.mac != self.expected_mac)
            or (self.number and port.number != self.number)
        ):
            raise RuntimeError("OpenFlow port missing or changed")

    def check(self, container, dpid, port, stop):
        self.validate(port)
        if self.number is None:
            # Only repair ports previously observed healthy in this session.
            if port.state == "UP":
                self.number = port.number
                self.expected_mac = port.mac
            return None

        if port.admin_up:
            # LINK_DOWN alone can mean the peer is disabled. Do not modify this end.
            self.down_since = None
            if not self.checking_repair:
                return None
            if not port.link_up:
                return "waiting_for_link"
            self.checking_repair = False
            return "restored"
        if self.checking_repair:
            self.checking_repair = False
            return "still_down"

        now = monotonic()
        if self.down_since is None:
            self.down_since = now
            return None
        if now - self.down_since < SAMPLE_SECONDS or now < self.retry_at:
            return None
        if stop is not None and stop.is_set():
            return None

        latest = _read_ports(container, dpid).get(self.name)
        self.validate(latest)
        if latest.admin_up or (stop is not None and stop.is_set()):
            self.down_since = None
            return None

        # Rate-limit writes even if the command fails. There is no attempt limit.
        self.attempts += 1
        self.retry_at = monotonic() + RETRY_SECONDS
        ofctl(container, "mod-port", self.name, "up")
        self.checking_repair = True
        return "requested"


class OpenFlowMonitor:
    """Watch only OVS ports wired by OpenFlowNetwork, excluding LOCAL and eth0."""

    def __init__(self, network):
        config = network.config
        devices = {d["name"]: d for d in config["teras:underlay"]["devices"]}
        containers = {c.name: c for c in config["docker_containers"]}
        self.switches = {}
        for switch, name in _managed_ports(config):
            if name in ("eth0", "br0", "LOCAL"):
                raise RuntimeError(f"Refusing to monitor management or local port {switch}/{name}")
            device = devices[switch]
            _, _, ports = self.switches.setdefault(switch, (containers[switch], device["dpid"], {}))
            mac = next((p.get("mac") for p in device.get("interfaces", []) if p["name"] == name), None)
            ports[name] = _PortMonitor(name, mac.lower() if mac else None)

    def sample(self, stop=None, *, auto_repair=True, tolerate_missing=False):
        from docker.errors import DockerException, NotFound

        samples = []
        for switch, (container, dpid, monitors) in self.switches.items():
            if stop is not None and stop.is_set():
                break
            try:
                ports = _read_ports(container, dpid)
                counters = {
                    number: (int(rx), int(tx))
                    for number, rx, tx in _STATS.findall(ofctl(container, "dump-ports"))
                }
            except NotFound as error:
                if tolerate_missing:
                    samples.append({"switch": switch, "error": "Switch missing", "offline": True})
                    continue
                raise RuntimeError(f"{switch} no longer exists. Restart C5 on a live topology.") from error
            except (DockerException, OSError, RuntimeError) as error:
                for monitor in monitors.values():
                    monitor.down_since = None
                samples.append({"switch": switch, "error": str(error)})
                continue

            for name, monitor in monitors.items():
                if stop is not None and stop.is_set():
                    break
                sample = {"switch": switch, "interface": name}
                port = ports.get(name)
                try:
                    if auto_repair:
                        repair = monitor.check(container, dpid, port, stop)
                    else:
                        monitor.validate(port)
                        repair = None
                    rx, tx = counters.get(port.number, (None, None))
                    sample.update(state=port.state, admin_up=port.admin_up,
                                  rx_packets=rx, tx_packets=tx, repair=repair)
                except (DockerException, OSError, RuntimeError) as error:
                    monitor.down_since = None
                    sample["error"] = str(error)
                sample["repair_attempts"] = monitor.attempts
                samples.append(sample)
        return samples


def monitor_network(network, stop):
    monitor = OpenFlowMonitor(network)
    if not monitor.switches:
        raise RuntimeError("No OpenFlow data ports to monitor.")
    previous = {}
    while not stop.is_set():
        current = {}
        for sample in monitor.sample(stop):
            label = sample["switch"]
            if "interface" in sample:
                label += "/" + sample["interface"]
            timestamp = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
            prefix = f"{timestamp} [C5] {label}"
            attempts = sample.get("repair_attempts", 0)
            report = sample.get("state"), sample.get("repair"), attempts, sample.get("error")
            current[label] = report
            if previous.get(label) == report:
                continue
            if "error" in sample:
                print(f"{prefix} error={sample['error']} attempts={attempts}", flush=True)
            else:
                if previous.get(label, (None,))[0] != sample["state"]:
                    print(f"{prefix} {sample['state']} rx_packets={sample['rx_packets']} "
                          f"tx_packets={sample['tx_packets']}", flush=True)
                if sample["repair"]:
                    print(f"{prefix} repair={sample['repair']} attempts={attempts}", flush=True)
        previous = current
        stop.wait(SAMPLE_SECONDS)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Monitor and repair OpenFlow ports on the network started by main.py.")
    parser.add_argument("--venv", default=".env")
    args = parser.parse_args(argv)
    try:
        with running_openflow(args.venv) as network:
            print(f"[C5] OpenFlow 1.3 br0, unlimited attempts, cooldown={RETRY_SECONDS}s", flush=True)
            monitor_network(network, Event())
        return 0
    except KeyboardInterrupt:
        return 130
    except (OSError, RuntimeError) as error:
        print(f"[C5] {error}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
