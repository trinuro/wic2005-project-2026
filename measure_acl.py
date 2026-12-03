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
    if sent != count or received > sent or (received and rtt is None):
        raise RuntimeError(f"Incomplete ping results for {label}. {output.strip()}")
    return received, rtt.group(1) if rtt else None


def measure_acl(network, source, allowed_target, blocked_target) -> bool:
    """Measure the same ACL policy in either forwarding mode."""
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
    all_passed = True
    for version in (4, 6):
        addresses = {
            name: ipaddress.ip_interface(hosts[name][f"ipv{version}_address"]).ip
            for name in names
        }
        if len(set(addresses.values())) != 3 or any(ip.version != version for ip in addresses.values()):
            raise ValueError(f"The three test hosts need different IPv{version} addresses.")

        for label, sender, target, should_reply in tests:
            container, address = containers[sender], addresses[target]
            # Warm up the allowed paths so address discovery has time to finish.
            if should_reply:
                _ping(container, address, 3)
            received, mean_rtt = _ping(container, address, count)
            loss = 100 * (count - received) / count
            passed = received == (count if should_reply else 0)
            all_passed = all_passed and passed
            rtt_text = f"{mean_rtt} ms" if mean_rtt is not None else "unavailable"
            status = "PASS" if passed else "FAIL"
            print(
                f"{status} IPv{version} {label} {sender} -> {target} ({address}) | "
                f"{received}/{count} replies | {loss:.0f}% loss | mean RTT {rtt_text}",
                flush=True,
            )

    return all_passed
