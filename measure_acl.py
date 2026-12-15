"""Run the same dual-stack ACL checks on static VXLAN or main.py's ONOS network."""

import ipaddress
import re
from pathlib import Path

from access_control import blocked_destinations, run_command
from monitoring import ofctl, running_openflow


def _ping(container, address, count):
    label = f"{container.name} -> {address}"
    exit_code, output = container.exec_run([
        "busybox", "ping", f"-{address.version}", "-q", "-c", str(count),
        "-W", "1", "-w", str(count + 2), str(address),
    ])
    output = output.decode(errors="replace")
    counts = re.search(r"(\d+) packets transmitted, (\d+) packets received", output)
    rtt = re.search(r"round-trip min/avg/max = [\d.]+/([\d.]+)/[\d.]+ ms", output)
    if exit_code not in (0, 1) or counts is None:
        raise RuntimeError(f"Ping failed for {label} (exit {exit_code}). {output.strip()}")

    sent, received = map(int, counts.groups())
    if (
        sent != count
        or received > sent
        or (received and rtt is None)
        or (exit_code == 0 and received == 0)
    ):
        raise RuntimeError(f"Incomplete ping results for {label}. {output.strip()}")
    return received, float(rtt.group(1)) if rtt else None


def collect_acl_measurements(
    network, source: str, allowed_target: str, blocked_target: str
) -> list[dict]:
    """Return six measurements as JSON-compatible rows from a running ACL build."""
    config = network.config
    names = {source, allowed_target, blocked_target}
    if len(names) != 3:
        raise ValueError("Use three different hosts for the ACL test.")

    hosts = {}
    for tenant in config["teras:tenants"]:
        tenant_hosts = {host["name"]: host for host in tenant["hosts"]}
        if names <= tenant_hosts.keys():
            hosts = tenant_hosts
            break
    if not hosts:
        raise ValueError("The ACL test hosts must belong to the same tenant.")

    blocked = blocked_destinations(config)
    if blocked_target not in blocked.get(source, ()):
        raise ValueError(f"The ACL must block {source} -> {blocked_target} for this test.")

    allowed_paths = (
        (allowed_target, blocked_target), (blocked_target, allowed_target),
        (source, allowed_target), (allowed_target, source),
    )
    for sender, target in allowed_paths:
        if target in blocked.get(sender, ()):
            raise ValueError(f"The ACL must allow {sender} -> {target} for this test.")

    containers = {container.name: container for container in config["docker_containers"]}
    if not names <= containers.keys():
        raise RuntimeError("Start the network before running the ACL test.")

    tests = (
        ("target check", allowed_target, blocked_target, True),
        ("allow", source, allowed_target, True),
        ("block", source, blocked_target, False),
    )
    count = 5
    results = []
    for version in (4, 6):
        addresses = {
            name: ipaddress.ip_interface(hosts[name][f"ipv{version}_address"]).ip
            for name in names
        }
        if len(set(addresses.values())) != 3 or any(
            ip.version != version for ip in addresses.values()
        ):
            raise ValueError(f"The three test hosts need different IPv{version} addresses.")

        for label, sender, target, should_reply in tests:
            container, address = containers[sender], addresses[target]
            # Warm up the allowed paths so address discovery has time to finish.
            if should_reply:
                _ping(container, address, 3)
            received, mean_rtt = _ping(container, address, count)
            results.append({
                "check": label,
                "ip_version": version,
                "source": sender,
                "target": target,
                "address": str(address),
                "sent": count,
                "received": received,
                "loss_percent": 100 * (count - received) / count,
                "mean_rtt_ms": mean_rtt,
                "passed": received == (count if should_reply else 0),
            })
    return results


def measure_acl(network, source: str, allowed_target: str, blocked_target: str) -> bool:
    """Print the checks and return whether every measurement met its expectation."""
    results = collect_acl_measurements(network, source, allowed_target, blocked_target)
    for row in results:
        mean_rtt = row["mean_rtt_ms"]
        rtt_text = f"{mean_rtt:.3f} ms" if mean_rtt is not None else "unavailable"
        status = "PASS" if row["passed"] else "FAIL"
        print(
            f"{status} IPv{row['ip_version']} {row['check']} "
            f"{row['source']} -> {row['target']} ({row['address']}) | "
            f"{row['received']}/{row['sent']} replies | {row['loss_percent']:.0f}% loss | "
            f"mean RTT {rtt_text}",
            flush=True,
        )
    return all(row["passed"] for row in results)


def _save_rules(network, source, mode, path):
    config = network.config
    link = next(link for link in config["teras:connections"]["h2s_detailed"]
                if link["host"] == source)
    switch = link["switch"]
    container = next(c for c in config["docker_containers"] if c.name == switch)
    if mode == "openflow":
        rules = ofctl(container, "dump-flows")
        label = f"{switch}/br0 flow table"
    else:
        from acl_enforce import TABLE

        port = link["switch_port"]
        container.reload()
        pid = container.attrs["State"]["Pid"]
        if not pid:
            raise RuntimeError(f"{switch} is not running")
        ns = ("nsenter", "--target", str(pid), "--net")
        tc = run_command(*ns, "tc", "-s", "filter", "show", "dev", port, "ingress")
        if not tc:
            raise RuntimeError(f"No ingress filters found on {switch}/{port}")
        nft = run_command(*ns, "nft", "list", "table", "bridge", TABLE)
        rules = f"# {switch}/{port} ingress (tc -s)\n{tc}\n\n# {switch} nftables\n{nft}\n"
        label = f"{switch}/{port} static rules"
    path.write_text(rules, encoding="utf-8")
    print(f"[C3] Saved {label} to {path}", flush=True)


def main(argv=None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description="Test ACLs on the running main.py OpenFlow network or a separate static baseline.")
    parser.add_argument("--acl", choices=("static", "openflow"), required=True)
    parser.add_argument("-f", "--intent-file", help="Static VXLAN only (default: config/intent.yaml)")
    parser.add_argument("--venv", default=".env")
    parser.add_argument("--underlay", choices=("ipv4", "ipv6"), help="Static VXLAN only")
    parser.add_argument("--rules-log", type=Path, help="Overwrite with tc/nftables rules or OpenFlow flows after probing")
    parser.add_argument("source")
    parser.add_argument("allowed_target")
    parser.add_argument("blocked_target")
    args = parser.parse_args(argv)

    if args.acl == "openflow" and (args.underlay or args.intent_file):
        parser.error("Pass -f to main.py for OpenFlow. --underlay applies only to --acl static.")
    hosts = (args.source, args.allowed_target, args.blocked_target)
    try:
        if args.acl == "openflow":
            with running_openflow(args.venv) as network:
                passed = measure_acl(network, *hosts)
                if args.rules_log:
                    _save_rules(network, args.source, args.acl, args.rules_log)
                return 0 if passed else 1

        from network import Network

        network = Network(args.intent_file or "config/intent.yaml", args.venv)
        try:
            if not network.build_static(ipv4_underlay=args.underlay != "ipv6", acl_mode="static"):
                return 1
            passed = measure_acl(network, *hosts)
            if args.rules_log:
                _save_rules(network, args.source, args.acl, args.rules_log)
            return 0 if passed else 1
        finally:
            network.shutdown()
    except KeyboardInterrupt:
        return 130
    except (OSError, RuntimeError) as error:
        print(f"[C3] {error}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
