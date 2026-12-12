"""Probe both ACL backends through the same Network host containers."""

import ipaddress
import re

from access_control import blocked_destinations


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


def main(argv=None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description="Build the C3 network and measure its ACL rules.")
    parser.add_argument("--acl", choices=("static", "openflow"), required=True)
    parser.add_argument("-f", "--intent-file", default="config/intent.yaml")
    parser.add_argument("--venv", default=".env")
    parser.add_argument("--underlay", choices=("ipv4", "ipv6"), default="ipv4")
    parser.add_argument("source")
    parser.add_argument("allowed_target")
    parser.add_argument("blocked_target")
    args = parser.parse_args(argv)

    from network import Network

    network = Network(args.intent_file, args.venv)
    try:
        if not network.build_static(ipv4_underlay=args.underlay == "ipv4", acl_mode=args.acl):
            return 1
        passed = measure_acl(network, args.source, args.allowed_target, args.blocked_target)
        return 0 if passed else 1
    except KeyboardInterrupt:
        return 130
    finally:
        network.shutdown()


if __name__ == "__main__":
    raise SystemExit(main())
