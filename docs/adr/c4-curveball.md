# C4 curveball decision: live canary and rollback

## Problem

During an approved import, `csnet-PC1` lost access for about a minute and
recovered by itself. C6 previously blocked a host on its first excess packet;
the block lasted 60 seconds. We interpret the import as legitimate traffic
from `csnet-PC1`, not as an API intent submission. The project has no import
application, so we verify completion with a deterministic synthetic transfer.

## Options compared

| Option | Benefit | Cost / decision |
| --- | --- | --- |
| A. Keep immediate C6 blocking, raise limits globally, or re-enable links | Simple | Rejected: legitimate short bursts still fail; disabling protection is unacceptable; a link-up script cannot remove an nft block. |
| B. Standalone canary/test network only | Easy to reproduce | Rejected and removed: it does not monitor the running network or protect approved changes. |
| C. Kernel sustained detection plus a live API-owned canary and rollback | Protection stays packet-speed; a live sentinel alerts and a bad approved change is restored | Chosen. It adds probe traffic and rollback may rebuild topology; a short malicious burst can pass. |

## Chosen behavior

- C6 forwards short excess and blocks after configurable sustained excess
  (default 2 seconds); a one-second quiet gap resets the window. It remains
  keyed by host interface, so `csnet-PC1`, `grab-PC1`, and `CAM1` remain
  independent despite sharing `10.16.0.1`.
- `api.py` owns a live canary. It probes existing same-tenant peers at a low
  rate, records host-specific health and emits transition alerts. It does not
  create another network or add fake tenant hosts.
- The canary checks before and after approved nonempty plans. If a previously
  healthy check degrades, C4 restores the last successfully applied intent,
  applies the inverse plan and rechecks. A failed rollback is reported, not
  hidden. Periodic alerts alone do not roll back unrelated runtime drift.
- Reader-only `GET /health/canary` exposes health and alerts; admin
  `POST /health/canary/check` runs an immediate check. The existing C6 health
  endpoint reports nft state; the canary also correlates failures with C6
  blocks and unaffected peers.

## Reflection

We initially confused a standalone test network with a live sentinel. That
code and its evidence were removed. The live service is now part of the
running API, and a direct test uses the normal project topology and real
hosts. The synthetic transfer verifies all bytes and a checksum, not just
ping replies. See [implementation](../evidence/curveball/curveball-implementation.md)
and [live evidence](../evidence/curveball/curveball-evidence.md).
