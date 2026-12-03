# Static ACLs by default (C3)

## Context

Teras Hub needs to block traffic from one host to another in the same tenant. Tenants can reuse IP addresses, so the filters match the source host's switch port as well as the destination host's configured IPv4 or IPv6 address. Both modes read the same directional `block` rules from the YAML intent and use the existing tenant VXLAN overlays.

## Options considered

Linux `tc` installs static ingress filters on the source host's existing switch port.

OpenFlow 1.4 adds one Open vSwitch bridge per affected switch and one veth pair per affected source port. Higher-priority flows drop packets that match a block rule. Explicit forwarding flows carry permitted traffic to and from the tenant bridge.

## Decision and evidence

We kept Linux `tc` as the default for this topology. Both modes passed all six policy checks, and the static mode installed its ACLs faster.

We tested both modes on Ubuntu with the same example intent and an IPv4 underlay. For IPv4 and IPv6 traffic, ping loss from `csnet-PC1` to `csnet-PC3` rose from 0% to 100% after we installed the ACLs. The allowed paths from `csnet-PC1` to `csnet-PC2` and from `csnet-PC2` to `csnet-PC3` had 0% loss with either address family.

| Mode | Policy checks passed | ACL setup | Mean allowed RTT |
| --- | ---: | ---: | ---: |
| Static (`tc`) | 6/6 | 15.479 ms | 0.250 ms |
| OpenFlow | 6/6 | 93.879 ms | 0.331 ms |

## Consequences

The static filters run directly in the Linux kernel. The OpenFlow setup time for this deployment includes starting private OVS processes and adding links. Both modes load their rules at startup. If Teras Hub needs a controller to update policy while the network is running, revisit OpenFlow.