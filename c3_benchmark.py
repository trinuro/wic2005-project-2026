"""Measure the same ACL policy in the static and OpenFlow modes."""

import argparse
import hashlib
import ipaddress
import json
import re
from pathlib import Path
from statistics import mean

PROBE_COUNT = 3
REPORT_PREFIX = "[C3 report] "
PACKET_COUNTS = re.compile(r"(\d+) packets? transmitted, (\d+) (?:packets? )?received")
MEAN_RTT = re.compile(r"(?:round-trip|rtt).*?= [\d.]+/([\d.]+)/")


def _test_pairs(config):
    blocked = {(acl["src"], acl["dst"]) for acl in (config.get("acls") or [])
               if acl["action"] == "block"}
    blocked_hosts = {name for pair in blocked for name in pair}
    allowed = set()
    for tenant in config["tenants"]:
        names = {host["name"] for host in tenant["hosts"]}
        for name in sorted(names & blocked_hosts):
            for peer in sorted(names - {name}):
                if (name, peer) not in blocked and (peer, name) not in blocked:
                    # A blocked echo reply would also make a ping fail.
                    allowed.add(tuple(sorted((name, peer))))
                    break
    return blocked, allowed


def _ping(container, family, address, expected):
    command = ["ping", f"-{family}", "-q", "-W", "1"]
    # Give neighbor discovery a chance to finish before saving the measurements.
    container.exec_run([*command, "-c", "1", "-w", "2", address])
    exit_code, output = container.exec_run(
        [*command, "-c", str(PROBE_COUNT), "-w", str(PROBE_COUNT + 1), address]
    )
    output = output.decode(errors="replace")
    counts = PACKET_COUNTS.search(output)
    if exit_code not in (0, 1) or counts is None:
        return {"passed": False, "error": output.strip(), "exit_code": exit_code}

    sent, received = map(int, counts.groups())
    rtt = MEAN_RTT.search(output)
    if sent != PROBE_COUNT or received > sent or (received and rtt is None):
        return {"passed": False, "error": output.strip(), "exit_code": exit_code}

    expected_replies = PROBE_COUNT if expected == "allow" else 0
    return {
        "sent": sent,
        "received": received,
        "loss_percent": round(100 * (sent - received) / sent, 2),
        "mean_rtt_ms": float(rtt.group(1)) if rtt else None,
        "passed": received == expected_replies,
    }


def _measure(config, pairs, expected):
    hosts = {host["name"]: host for tenant in config["tenants"] for host in tenant["hosts"]}
    containers = {container.name: container for container in config["docker_containers"]}
    for source, destination in sorted(pairs):
        for family in (4, 6):
            address = str(ipaddress.ip_interface(hosts[destination][f"ipv{family}_address"]).ip)
            yield {
                "src": source, "dst": destination, "family": family,
                "address": address, "expect": expected,
                **_ping(containers[source], family, address, expected),
            }


def verify_block_baseline(config):
    blocked, _ = _test_pairs(config)
    if not blocked:
        raise ValueError("C3 benchmarking needs at least one block rule")
    print("[C3] Checking the blocked paths before applying ACLs", flush=True)
    results = list(_measure(config, blocked, "allow"))
    for test in results:
        if not test["passed"]:
            raise RuntimeError(f"C3 baseline failed before ACL setup: {test}")
    return results


def benchmark(config, mode, apply_seconds, baseline, *, ipv4_underlay=True):
    """Print and return measurements from a built network with its ACLs applied."""
    blocked, allowed = _test_pairs(config)
    underlay = config["underlay"]
    topology = {
        "underlay": "ipv4" if ipv4_underlay else "ipv6",
        "pools": [underlay["ipv4_address"], underlay["ipv6_address"]],
        "switches": [(device["name"], device["type"]) for device in underlay["devices"]],
        "switch_links": config["connections"]["switch-to-switch"],
        "host_links": config["connections"]["host-to-switch"],
        "tenants": config["tenants"],
        "block_rules": sorted(blocked),
    }
    signature = hashlib.sha256(json.dumps(topology, sort_keys=True).encode()).hexdigest()

    print(f"Running C3 {mode} checks ({2 * (len(allowed) + len(blocked))} ping tests)...",
          flush=True)
    results = [*_measure(config, allowed, "allow"), *_measure(config, blocked, "block")]
    uncovered = sorted({name for pair in blocked for name in pair}
                       - {name for pair in allowed for name in pair})
    report = {
        "mode": mode,
        "topology_sha256": signature,
        "probe_count": PROBE_COUNT,
        "acl_apply_seconds": round(apply_seconds, 6),
        "baseline": baseline,
        "blocked_hosts_without_allowed_control": uncovered,
        "tests": results,
    }
    print(REPORT_PREFIX + json.dumps(report), flush=True)
    return report


def _load_report(path):
    contents = path.read_text(encoding="utf-8").strip()
    if contents.startswith("{"):
        return json.loads(contents)
    reports = [line[len(REPORT_PREFIX):] for line in contents.splitlines()
               if line.startswith(REPORT_PREFIX)]
    if len(reports) != 1:
        raise ValueError(f"{path} must contain exactly one C3 report")
    return json.loads(reports[0])


def _print_comparison(static, openflow):
    if (static["mode"], openflow["mode"]) != ("static", "openflow"):
        raise ValueError("Give the static run first and the OpenFlow run second")
    for key in ("topology_sha256", "probe_count"):
        if static[key] != openflow[key]:
            raise ValueError("Use the same intent, underlay family, and probe count in both runs")

    def test_keys(report):
        return [tuple(test[key] for key in ("src", "dst", "family", "address", "expect"))
                for test in report["tests"]]

    if test_keys(static) != test_keys(openflow):
        raise ValueError("Use the same ping tests in both runs")

    passing = []
    for report in (static, openflow):
        tests = report["tests"]
        key_fields = ("src", "dst", "family", "address")
        baseline = {tuple(test[key] for key in key_fields)
                    for test in report["baseline"] if test["passed"]}
        blocked = {tuple(test[key] for key in key_fields)
                   for test in tests if test["expect"] == "block"}
        if blocked != baseline:
            raise ValueError("Every blocked path must pass before ACL setup")
        allowed_rtts = [test["mean_rtt_ms"] for test in tests
                        if test["expect"] == "allow" and test.get("mean_rtt_ms") is not None]
        rtt = f"{mean(allowed_rtts):.3f} ms" if allowed_rtts else "unavailable"
        passed = sum(test["passed"] for test in tests)
        print(f"{report['mode']}: {passed}/{len(tests)} checks passed, "
              f"ACL setup {report['acl_apply_seconds']:.6f} s, mean allowed RTT {rtt}")
        if tests and passed == len(tests):
            passing.append(report)

    if (not any(test["expect"] == "block" for test in static["tests"])
            or static["blocked_hosts_without_allowed_control"]):
        raise ValueError("Include a block rule and an allowed ping control for each blocked host")
    if any("error" in test for report in (static, openflow) for test in report["tests"]):
        raise ValueError("Fix the ping errors and repeat both runs")
    if not passing:
        raise ValueError("Both modes failed their policy checks")
    if len(passing) == 1:
        print(f"Recommend {passing[0]['mode']}. It passed every policy check.")
        return
    if static["acl_apply_seconds"] == openflow["acl_apply_seconds"]:
        print("Both modes passed and ACL setup times tied at the recorded precision.")
        return
    faster = min(passing, key=lambda report: report["acl_apply_seconds"])
    print(f"Recommend {faster['mode']} for this topology when faster ACL setup matters. "
          "Both modes passed every policy check.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Compare measured C3 results.")
    parser.add_argument("static_log", type=Path)
    parser.add_argument("openflow_log", type=Path)
    args = parser.parse_args()
    try:
        _print_comparison(_load_report(args.static_log), _load_report(args.openflow_log))
    except (OSError, ValueError, KeyError) as error:
        parser.error(str(error))
