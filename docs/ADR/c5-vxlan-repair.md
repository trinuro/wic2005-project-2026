# Recovering a VXLAN port in place (C5)

## Context

When a VXLAN port goes administratively down, traffic between switches for that tenant can stop. Teras Hub needs to see whether packets are flowing and keep any repair local to the affected port.

## Options considered

- An alert lets an operator investigate the fault. Recovery depends on when they can respond.
- An automatic rebuild can recreate the link. It also interrupts healthy tenants and resets network state.
- Bringing the existing port back up changes one interface and leaves the tenant's bridge and VXLAN configuration intact.

## Decision and evidence

With `--monitor`, the project reads Netlink about every five seconds. It logs each VXLAN port's administrative and operational state along with its RX and TX packet counts. When two consecutive samples show a port is administratively down, the monitor checks that the port and bridge indexes, VNI, and bridge membership still match. It brings the port back up and checks its administrative state again. Each port gets up to two attempts per run, at least 30 seconds apart.

In the Ubuntu test, we brought `vxl_csnetS1` down twice. Each time, the monitor logged two down samples followed by `admin state restored`. Later samples showed `admin=up` and higher packet counts.

| Attempt | RX / TX while down | RX / TX after repair |
| --- | ---: | ---: |
| 1 | 49 / 54 | 50 / 68 |
| 2 | 51 / 68 | 56 / 88 |

## Consequences

The project process must stay up to restore an administratively down port. Missing ports, VNI changes, and underlay faults need separate fixes. Confirming end-to-end recovery requires a separate ping. If traffic fails while the port stays administratively up, revisit what the monitor checks.