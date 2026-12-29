# Curveball Implementation: Live Canary and Rollback

## Problem and fix

`csnet-PC1` lost access for about a minute during a legitimate short import.
C6 previously blocked on the first excess request and dropped excess packets
immediately. The fix allows short excess to pass, but blocks sustained excess
after a configurable window (default 2 seconds); a one-second quiet gap resets
the window. The normal block duration remains 60 seconds by default.

Protection stays enabled. It is keyed by each host's interface, not by IP:
`csnet-PC1`, `grab-PC1`, and `CAM1` share `10.16.0.1` but are isolated.

## Decision

| Option | Outcome |
| --- | --- |
| Keep immediate blocking, raise limits globally, or re-enable links | Rejected: short legitimate bursts still fail; disabling protection is unacceptable; a link-up script cannot remove an nft block. |
| Standalone canary/test network only | Rejected and removed: it does not monitor the running network or protect approved changes. |
| Kernel sustained detection plus a live API-owned canary and rollback | Chosen: protection stays packet-speed, a live sentinel alerts, and a bad approved change is restored. Tradeoffs: probes add traffic, rollback may rebuild topology, and short malicious bursts can pass. |

## Live canary

[`canary.py`](../../../canary.py) runs inside `api.py` alongside the real
network; it does not start a duplicate network or add fake hosts. It probes
same-tenant peers at a low rate:

| Source | Peer |
| --- | --- |
| `csnet-PC1` | `csnet-PC2` |
| `grab-PC1` | `grab-PC2` |
| `CAM1` | `DOOR1` |

It records per-host health, last success, failures and transition alerts.
When a probe fails, it correlates the failure with the live C6 guard so a
blocked host can be distinguished from a connectivity or guard-read error.
Periodic alerts alone do not roll back changes.
The same transition alerts are mirrored to the existing telemetry `events.log`
stream when `TERAS_LOG_DIR` is enabled; periodic health samples go to
`network.log`. Grafana's Network overview shows live canary health, alerts and
rollback outcomes. The audit log and stdout alerts remain available.

## Approved-change rollback

For a nonempty approved plan, the API checks canary health before and after
apply. If a previously healthy check degrades, C4 restores the last
successfully applied intent, computes and applies the inverse plan, and
rechecks runtime and canary health. The API returns **503** with rollback
success/failure rather than claiming a bad change is healthy. Pre-existing
failures are not silently rolled back; if no distinct previous intent exists,
the API reports that rollback was not possible.

| Endpoint | Role | Purpose |
| --- | --- | --- |
| `GET /health/canary` | reader/admin | Live per-host status and recent alerts |
| `POST /health/canary/check` | admin | Trigger an immediate check |
| `GET /health/flood-protection` | reader/admin | Live nft installation, blocks and counters |

## Synthetic import verification

No import application exists in the repository. The direct test
[`tests/live_canary.py`](../../../tests/live_canary.py) connects to an
already-running project API; it does not build a separate network.
[`canary_transfer.py`](../../../canary_transfer.py) sends deterministic UDP
chunks from `csnet-PC1` to `csnet-PC2`, waits for acknowledgments, and checks
the complete payload and SHA-256 checksum. The test also verifies sustained
excess protection, unaffected peers and rollback after an approved ACL fault.

We initially confused a standalone test network with a live sentinel; that
code and evidence were removed. The live service now runs inside the API and
checks the real topology. See [live evidence](curveball-evidence.md) and the
[API guide](../../api.md).
