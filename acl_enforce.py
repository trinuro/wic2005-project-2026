"""C6 protection: enforce config/intent.yaml's `acls:` list, which earlier
versions of this repo only parsed and never applied ("enforcement planned for
future implementation" in docs/system-design.md).

Design note: a rule is scoped to the *source host's own switch port*
(h2s_detailed's switch_port), not just by IP. Tenants are allowed to reuse
identical IP ranges (that's the whole point of per-tenant VXLAN/VNI), so a
rule written as "drop ip saddr 10.16.0.1" would also hit an unrelated host in
a different tenant that happens to share that address. Anchoring the rule to
one host's specific bridge port makes it tenant- and host-exact regardless of
IP overlap, and it only needs to be installed on that host's own switch: an
nftables 'bridge' family forward-hook rule sees the frame the moment it
enters that switch's bridge, before VXLAN ever sends it toward a peer switch.

Requires config["teras:connections"]["h2s_detailed"] (added to
_configure_h2s_veth in network.py) to resolve a host name to its port.
Pure ruleset-building functions have no Docker/root dependency and are unit
tested directly; only apply_acls() touches the live network.

An ACL entry may optionally carry protocol/src-port/dst-port (YANG: teras.yang,
list acls) to block only one service between two hosts instead of the whole
pair, e.g. {src: csnet-PC1, dst: csnet-PC2, action: block, protocol: tcp,
dst-port: 22}. These three leaves are NOT part of the list's key, so two
'block' entries between the same src/dst with different ports would collide
on the existing key (src, dst, action) — a known limitation, not a bug here.
"""
import subprocess

TABLE = "acl_enforce"


class AclResolutionError(Exception):
    pass


def _host_index(config: dict) -> dict:
    """host name -> {"switch": ..., "switch_port": ..., "tenant": ...}"""
    detailed = config.get("teras:connections", {}).get("h2s_detailed")
    if not detailed:
        raise AclResolutionError(
            "config['teras:connections']['h2s_detailed'] is missing or empty. "
            "It is populated by _configure_h2s_veth, so ACL enforcement must "
            "run after that step, not before."
        )
    return {e["host"]: e for e in detailed}


def _host_ips(config: dict) -> dict:
    """host name -> (ipv4_addr_no_mask, ipv6_addr_no_mask)"""
    out = {}
    for t in config.get("teras:tenants", []):
        for h in t.get("hosts", []):
            v4 = h.get("ipv4_address", "").split("/")[0] or None
            v6 = h.get("ipv6_address", "").split("/")[0] or None
            out[h["name"]] = (v4, v6)
    return out


def _l4_match(acl: dict) -> str:
    """Return an nft fragment like 'tcp dport 22', 'meta l4proto tcp' (protocol
    restricted, any port), or '' only if protocol is genuinely 'any' (blocks
    the whole src-dst pair on every protocol, as before).
    src-port/dst-port are "any" by default in the schema, same meaning as
    being absent — both forms mean 'don't restrict on this port'.

    BUG FIXED: previously, "protocol: tcp" with both ports absent/"any" fell
    through to `return ""` — silently discarding the protocol restriction and
    blocking ALL traffic (ICMP, UDP, everything), not just TCP. A rule that
    says "block tcp" must still say so in the generated nft, even with no
    port given."""
    proto = acl.get("protocol", "any")
    sport, dport = acl.get("src-port"), acl.get("dst-port")
    sport = None if sport in (None, "any") else sport
    dport = None if dport in (None, "any") else dport
    if proto == "any":
        if sport is not None or dport is not None:
            raise AclResolutionError(
                f"acl {acl.get('src')!r} -> {acl.get('dst')!r}: src-port/dst-port given "
                f"but protocol is 'any'; it must be 'tcp' or 'udp' to match a port"
            )
        return ""
    if proto not in ("tcp", "udp"):
        raise AclResolutionError(f"acl {acl.get('src')!r} -> {acl.get('dst')!r}: unknown protocol {proto!r}")
    if sport is None and dport is None:
        # Protocol given, no port restriction: block the whole protocol,
        # every port — e.g. "protocol: tcp" alone means "block all TCP".
        return f"meta l4proto {proto}"
    # nft requires the protocol keyword repeated before each of sport/dport
    # when both are given (e.g. "udp sport 5000 udp dport 53") — a single
    # "udp sport 5000 dport 53" fails to parse ("No symbol type information").
    parts = []
    if sport is not None:
        parts.append(f"{proto} sport {sport}")
    if dport is not None:
        parts.append(f"{proto} dport {dport}")
    return " ".join(parts)


def build_switch_rules(config: dict) -> dict:
    """Return {switch_name: [nft rule line, ...]} for every 'block' ACL entry.
    'allow' entries are a no-op: the default forward policy is already accept,
    and a cross-tenant allow should already have been rejected upstream.
    An ACL may optionally restrict the match to a protocol/port pair (e.g.
    block only TCP/22 between two hosts); omitting both ports blocks the
    whole src-dst pair, as before."""
    hidx = _host_index(config)
    ips = _host_ips(config)
    by_switch = {}
    for acl in config.get("teras:acls", []):
        if acl.get("action") != "block":
            continue
        src, dst = acl["src"], acl["dst"]
        if src not in hidx:
            raise AclResolutionError(f"acl src '{src}' has no recorded switch port (not a host, or built before h2s step)")
        if dst not in ips:
            raise AclResolutionError(f"acl dst '{dst}' is not a known host with an address")
        src_switch = hidx[src]["switch"]
        ingress_port = hidx[src]["switch_port"]
        dst_v4, dst_v6 = ips[dst]
        l4 = _l4_match(acl)
        rules = by_switch.setdefault(src_switch, [])
        if dst_v4:
            tail = f" {l4}" if l4 else ""
            rules.append(f'iifname "{ingress_port}" ip daddr {dst_v4}{tail} drop')
        if dst_v6:
            tail = f" {l4}" if l4 else ""
            rules.append(f'iifname "{ingress_port}" ip6 daddr {dst_v6}{tail} drop')
    return by_switch


def render_ruleset(rules: list) -> str:
    """One switch's rules -> a full nft script. Always emits the table, even
    empty, so a previous version of it is replaced rather than left stale."""
    body = "\n".join(f"    {r}" for r in rules)
    return (
        f"table bridge {TABLE} {{\n"
        f"  chain forward {{\n"
        f"    type filter hook forward priority 0; policy accept;\n"
        f"{body}\n"
        f"  }}\n"
        f"}}\n"
    )


def apply_acls(config: dict, client) -> None:
    """Push the computed ruleset into every relevant switch's own network
    namespace, via the host's own nft binary (nsenter --net only, so no
    package needs to exist inside the switch container)."""
    by_switch = build_switch_rules(config)
    all_switches = [d["name"] for d in config["teras:underlay"]["devices"]]
    for switch in all_switches:
        rules = by_switch.get(switch, [])
        ruleset = render_ruleset(rules)
        pid = client.containers.get(switch).attrs["State"]["Pid"]
        # Delete any previous version of the table first so a removed ACL
        # entry actually stops being enforced, not just "not re-added".
        subprocess.run(
            ["nsenter", f"--net=/proc/{pid}/ns/net", "nft", "delete", "table", "bridge", TABLE],
            capture_output=True,
        )  # ignore failure: table may not exist yet on first run
        result = subprocess.run(
            ["nsenter", f"--net=/proc/{pid}/ns/net", "nft", "-f", "-"],
            input=ruleset, text=True, capture_output=True,
        )
        if result.returncode != 0:
            raise RuntimeError(f"nft failed on switch {switch}: {result.stderr}")
        print(f"[+] Applied {len(rules)} ACL rule(s) to {switch}")
