"""Apply the intent's host ACLs with Linux traffic control or OpenFlow."""

from collections import defaultdict
from functools import partial
from ipaddress import IPv4Interface, IPv6Interface
from pathlib import Path
import os
import shutil
import subprocess
import tempfile
from time import perf_counter

import pyroute2


OVS_SCHEMA = Path("/usr/share/openvswitch/vswitch.ovsschema")


def prepare_acls(config, mode):
    """Validate ACLs and group destination addresses by source switch port."""
    entries = config.get("acls", [])
    if entries is None:
        entries = []
    if not isinstance(entries, list):
        raise ValueError("acls must be a list of src, dst and action entries")
    if not entries:
        return {}

    hosts = {
        host["name"]: (tenant["name"], host)
        for tenant in config["tenants"]
        for host in tenant["hosts"]
    }
    connections = config["connections"]
    ports = {}
    for index, (first, second) in enumerate(
        connections["host-to-switch"], start=len(connections["switch-to-switch"])
    ):
        host, switch = (first, second) if first in hosts else (second, first)
        ports[host] = (switch, index)

    plan = defaultdict(lambda: defaultdict(set))
    for number, entry in enumerate(entries, start=1):
        if not isinstance(entry, dict) or entry.get("action") != "block":
            raise ValueError(f"ACL {number} must use action: block")
        src, dst = entry.get("src"), entry.get("dst")
        if not isinstance(src, str) or not isinstance(dst, str) or src == dst:
            raise ValueError(f"ACL {number} must name two different hosts")
        if src not in ports or src not in hosts or dst not in hosts:
            raise ValueError(f"ACL {number} must use hosts from the topology")
        tenant, _ = hosts[src]
        dst_tenant, dst_host = hosts[dst]
        if tenant != dst_tenant:
            raise ValueError(f"ACL {number} must use hosts in the same tenant")
        switch, index = ports[src]
        plan[switch][tenant, index].add((
            str(IPv4Interface(dst_host["ipv4_address"]).ip),
            str(IPv6Interface(dst_host["ipv6_address"]).ip),
        ))

    commands = ("nsenter", "tc") if mode == "static" else (
        "nsenter", "ovsdb-tool", "ovsdb-server", "ovs-vswitchd",
        "ovs-vsctl", "ovs-ofctl", "ovs-appctl",
    )
    missing = [command for command in commands if shutil.which(command) is None]
    if missing:
        raise RuntimeError(f"Install the C3 {mode} tools: {', '.join(missing)}")
    if mode == "openflow" and not OVS_SCHEMA.is_file():
        raise RuntimeError(f"Install the OVS schema at {OVS_SCHEMA}")
    return plan


def _run(*command, stdin=None, env=None):
    try:
        result = subprocess.run(
            command, input=stdin, env=env, capture_output=True, text=True,
            check=True, timeout=15,
        )
    except subprocess.CalledProcessError as error:
        raise RuntimeError(f"{' '.join(command)}: {error.stderr.strip()}") from error
    return result.stdout


def _apply_static(namespace, switch, ports):
    tc = partial(_run, "nsenter", f"--net={namespace}", "--", "tc")
    for (_, index), addresses in ports.items():
        port = f"v{index}-{switch}"
        tc("qdisc", "add", "dev", port, "clsact")
        for ipv4, ipv6 in sorted(addresses):
            for protocol, address in (("ip", ipv4), ("ipv6", ipv6)):
                tc("filter", "add", "dev", port, "ingress", "protocol", protocol,
                   "flower", "skip_hw", "dst_ip", address, "action", "drop")


def _stop_ovs(control, *args):
    if control.exists():
        _run("ovs-appctl", "-T", "5", "-t", str(control), "exit", *args)


def _apply_openflow(namespace, switch, ports, resources):
    # Private OVS processes keep the project's switches separate from host OVS.
    folder = Path(resources.enter_context(tempfile.TemporaryDirectory(prefix="wic-", dir="/tmp")))
    database = folder / "conf.db"
    socket = folder / "db.sock"
    db_control = folder / "db.ctl"
    switch_control = folder / "vs.ctl"
    env = {**os.environ, "OVS_RUNDIR": str(folder)}

    _run("ovsdb-tool", "create", str(database), str(OVS_SCHEMA))
    resources.callback(_stop_ovs, db_control)
    _run("ovsdb-server", f"--remote=punix:{socket}", f"--unixctl={db_control}",
         f"--pidfile={folder / 'db.pid'}", "--detach", str(database), env=env)
    vsctl = partial(_run, "ovs-vsctl", "--timeout=5", f"--db=unix:{socket}")
    vsctl("--no-wait", "init")
    resources.callback(_stop_ovs, switch_control, "--cleanup")
    _run("nsenter", f"--net={namespace}", "--", "ovs-vswitchd", f"--unixctl={switch_control}",
         f"--pidfile={folder / 'vs.pid'}", "--detach", f"unix:{socket}", env=env)
    vsctl("add-br", "c3-acl", "--", "set", "Bridge", "c3-acl", "fail_mode=secure",
          "protocols=OpenFlow14")

    flows = []
    with pyroute2.IPRoute(netns=namespace) as ipr:
        for (tenant, index), addresses in ports.items():
            host_port = f"v{index}-{switch}"
            bridge_port, ovs_port = f"c3b{index}", f"c3o{index}"
            (host_index,) = ipr.link_lookup(ifname=host_port)
            (bridge_index,) = ipr.link_lookup(ifname=f"br_{tenant}_{switch}")
            ipr.link("set", index=host_index, master=0)
            ipr.link("add", ifname=bridge_port, kind="veth", peer=ovs_port)
            (bridge_port_index,) = ipr.link_lookup(ifname=bridge_port)
            (ovs_port_index,) = ipr.link_lookup(ifname=ovs_port)
            ipr.link("set", index=bridge_port_index, master=bridge_index, state="up")
            ipr.link("set", index=ovs_port_index, state="up")

            vsctl("add-port", "c3-acl", host_port, "--", "add-port", "c3-acl", ovs_port)
            host_ofport, ovs_ofport = vsctl(
                "get", "Interface", host_port, "ofport", "--", "get", "Interface", ovs_port, "ofport",
            ).split()
            if any(not port.isdecimal() or int(port) < 1 for port in (host_ofport, ovs_ofport)):
                raise RuntimeError(f"OVS could not attach {host_port} and {ovs_port}")
            flows.extend((
                f"priority=10,in_port={host_ofport},actions=output:{ovs_ofport}",
                f"priority=10,in_port={ovs_ofport},actions=output:{host_ofport}",
            ))
            for ipv4, ipv6 in sorted(addresses):
                flows.extend((
                    f"priority=100,in_port={host_ofport},ip,nw_dst={ipv4},actions=drop",
                    f"priority=100,in_port={host_ofport},ipv6,ipv6_dst={ipv6},actions=drop",
                ))

    # New ports stay closed until the whole flow table is ready.
    _run("ovs-ofctl", "-t", "5", "-O", "OpenFlow14", "--bundle", "replace-flows",
         f"unix:{folder / 'c3-acl.mgmt'}", "-", stdin="\n".join(flows) + "\n")


def apply_acls(plan, mode, containers, resources):
    if not plan:
        return 0.0
    start = perf_counter()
    switches = {container.name: container for container in containers}
    for switch, ports in plan.items():
        container = switches[switch]
        container.reload()
        pid = container.attrs["State"]["Pid"]
        if pid <= 0:
            raise RuntimeError(f"ACL switch {switch} is no longer running")
        namespace = f"/proc/{pid}/ns/net"
        if mode == "static":
            _apply_static(namespace, switch, ports)
        else:
            _apply_openflow(namespace, switch, ports, resources)
    elapsed = perf_counter() - start
    print(f"[C3] Applied {mode} ACLs in {elapsed:.3f} seconds", flush=True)
    return elapsed
