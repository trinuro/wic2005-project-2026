"""Flood one emulated host from another to demonstrate C6 flood protection.

Start the network with main.py first, then in another terminal:

    sudo .venv/bin/python flood_test.py grab-PC1 grab-PC2

Only hosts named in the intent file can be used, and both must be in the same
tenant, because other tenants reuse the same IP addresses.
"""

import argparse
import ipaddress
import shutil
import subprocess
from pathlib import Path

import yaml

DEFAULT_INTENT = Path(__file__).resolve().parent / "config" / "intent.yaml"


def target_address(config: dict, source: str, target: str) -> str:
    """Return the target's IPv4 address, or raise if the pair is not usable."""
    if source == target:
        raise ValueError("Source and target must be different hosts.")
    tenants = {
        host["name"]: (tenant["name"], host["ipv4_address"])
        for tenant in config["teras:tenants"]
        for host in tenant["hosts"]
    }
    for name in (source, target):
        if name not in tenants:
            raise ValueError(f"Unknown host {name!r}. Choose from: {', '.join(tenants)}")
    if tenants[source][0] != tenants[target][0]:
        raise ValueError(
            f"{source} and {target} are in different tenants, so they cannot reach each other."
        )
    return str(ipaddress.ip_interface(tenants[target][1]).ip)


def ping(container, address: str) -> str:
    code, _ = container.exec_run(["ping", "-c", "2", "-W", "1", address])
    return "reply" if code == 0 else "NO reply"


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Flood one emulated host from another.")
    parser.add_argument("source", help="attacking host, e.g. grab-PC1")
    parser.add_argument("target", help="victim host, e.g. grab-PC2")
    parser.add_argument("--seconds", type=int, default=3, choices=range(1, 11), metavar="1-10")
    parser.add_argument("-f", "--intent-file", default=str(DEFAULT_INTENT))
    args = parser.parse_args(argv)

    try:
        with open(args.intent_file, encoding="utf-8") as file:
            address = target_address(yaml.safe_load(file), args.source, args.target)
    except (OSError, ValueError) as error:
        print(f"[!] {error}")
        return 1
    if shutil.which("hping3") is None:
        print("[!] Install hping3 on this machine first.")
        return 1

    import docker

    try:
        container = docker.from_env().containers.get(args.source)
    except docker.errors.DockerException as error:
        print(f"[!] Cannot use {args.source}. Is main.py running, and did you use sudo? {error}")
        return 1

    print(f"[1] Before: {args.source} -> {args.target} ({address}): {ping(container, address)}")
    print(f"[2] Flooding for {args.seconds} second(s)...")
    result = subprocess.run(
        ["nsenter", "-t", str(container.attrs["State"]["Pid"]), "-n",
         "timeout", str(args.seconds), "hping3", "--icmp", "--flood", address],
        capture_output=True, text=True,
    )
    if result.returncode not in (0, 124):  # 124 means timeout stopped it, as planned
        print(f"[!] The flood did not run: {result.stderr.strip()}")
        return 1
    print(f"[3] After:  {args.source} -> {args.target} ({address}): {ping(container, address)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
