# OpenFlow SDN Architecture & Flow Table Guide

Running [`main.py`](../main.py) in its default mode (without `--static`, `--reconcile`, or `--verify`) invokes `OpenFlowNetwork` ([`openflow_network.py`](../openflow_network.py)) and `ONOSController` ([`openflow.py`](../openflow.py)).

## Part 1: High-Level Architecture & Plane Separation

Your OpenFlow deployment follows a **Software-Defined Networking (SDN)** architecture, which decouples packet forwarding from network intelligence and container orchestration across three distinct planes:

```text
+-------------------------------------------------------------------------+
| MANAGEMENT PLANE                                                        |
|  - Python Orchestrator (openflow_network.py + Docker + pyroute2)        |
|  - Out-of-band dual-stack Docker bridge: teras-of-mgmt                  |
|    (carved from teras:underlay, e.g. 10.0.0.0/24 & 2001:2616::/64)      |
|  - Lifecycle, veth wiring, OVS bridge creation, REST/CLI configuration  |
+------------------------------------+------------------------------------+
                                     | REST API (:8181) / OVSDB (ovs-vsctl)
                                     v
+-------------------------------------------------------------------------+
| CONTROL PLANE                                                           |
|  - ONOS Controller Container (teras-onos @ .2 / ::2 on teras-of-mgmt)   |
|  - OpenFlow Compiler (openflow.py): computes spanning tree, shortest    |
|    paths, tenant isolation, and ACL drops; pushes rules to ONOS         |
+------------------------------------+------------------------------------+
                                     | OpenFlow 1.3 TCP (:6653) + LLDP/BDDP
                                     v
+-------------------------------------------------------------------------+
| DATA PLANE                                                              |
|  - Alpine Switch Containers (S1, S2, S3 running OVS br0 in netdev mode) |
|  - Alpine Host Containers (csnet-*, grab-*, CAM1, DOOR1)                |
|  - Carries tenant user traffic (10.16.0.0/24, fd00:2616::/64) over veth |
+-------------------------------------------------------------------------+
```

### 1. Data Plane
* **Components:** Alpine switch containers (`S1`, `S2`, `S3` running Open vSwitch bridge `br0`), `veth` point-to-point cables, and Alpine host containers (`csnet-PC1..3`, `grab-PC1..2`, `CAM1`, `DOOR1`).
* **Role of Switches:** Pure stateless packet forwarders. Switches do **not** run MAC learning (`NORMAL` action is not used), spanning-tree algorithms, or routing protocols locally. When a frame arrives on an OVS port, `br0` performs a lookup in `table=0` from highest to lowest `priority` and executes the matched action (`output:<port>`, `drop`, or punt to `CONTROLLER`). Because `fail-mode=secure` is set, unmatched frames are dropped rather than flooded.
* **Role of Hosts:** Standard IP endpoints attached via `veth` links carrying overlapping tenant subnets (`10.16.0.0/24` and `fd00:2616::/64`).

### 2. Control Plane
* **Components:** `teras-onos` (`.2` on `teras-of-mgmt`, OpenFlow `:6653`) and the flow compiler in `openflow.py`.
* **Role of Controller (ONOS + `openflow.py`):**
  1. **Topology Discovery:** ONOS's `lldpprovider` injects LLDP (`0x88cc`) and BDDP (`0x8942`) probes out of switch ports and listens for them back to build a live graph of switches and inter-switch links (`S1–S2`, `S1–S3`, `S2–S3`).
  2. **Path & Policy Computation:** `openflow.py` reads the ONOS graph and `intent.yaml`, computes a loop-free spanning tree (for ARP/NDP), queries ONOS shortest paths (for unicast), enforces per-tenant isolation (despite overlapping IPs), and compiles `teras:acls` into OpenFlow 1.3 rules.
  3. **Southbound Programming:** ONOS maintains persistent TCP `:6653` OpenFlow 1.3 sessions to `S1`, `S2`, and `S3` and installs the compiled flow entries into each switch's `table=0`.
* **Role of Switches:** Establish the OpenFlow 1.3 channel to `172.28.0.2:6653`, report port statuses (`OFPT_PORT_STATUS`), forward LLDP/BDDP control frames up to `CONTROLLER`, and accept `FlowMod` instructions.

### 3. Management Plane
* **Components:** `openflow_network.py` (using Docker SDK and `pyroute2`), `teras-of-mgmt` (dual-stack subnet derived from `teras:underlay` via `derive_underlay_mgmt_subnets()`), and ONOS REST/CLI endpoints (`:8181`, `:8101`).
* **Role of Controller:** Exposes REST APIs (`:8181`) so `openflow.py` can activate/deactivate ONOS apps, disable `HostLocationProvider` ARP hijacking, inspect devices/links/paths, and push/clear flow batches (`appId=org.teras.openflow`).
* **Role of Switches:** Each switch has an `eth0` interface on `teras-of-mgmt` (`.3+` / `::3+` in `teras:underlay`'s management block) strictly for out-of-band reachability to ONOS. This management interface is **not** attached to `br0` and never sees tenant traffic.

---

## Part 2: Explaining the `S1` Flow Table (`ovs-ofctl dump-flows br0`)

```
docker exec S1 ovs-ofctl -O OpenFlow13 dump-flows br0
OFPST_FLOW reply (OF1.3) (xid=0x2):
cookie=0xb3000011a84316, duration=164.407s, table=0, n_packets=7, n_bytes=518, send_flow_rem priority=42000,in_port=4,dl_src=4a:4e:b4:78:99:a7,dl_dst=42:f1:5b:5a:eb:72 actions=output:1
cookie=0xb30000a42d8700, duration=164.407s, table=0, n_packets=8, n_bytes=560, send_flow_rem priority=42000,in_port=1,dl_src=42:f1:5b:5a:eb:72,dl_dst=4a:4e:b4:78:99:a7 actions=output:4
cookie=0xb30000d1e16f91, duration=164.407s, table=0, n_packets=3, n_bytes=238, send_flow_rem priority=42000,in_port=3,dl_src=66:09:64:7d:f7:1b,dl_dst=aa:77:bc:5b:94:03 actions=output:1
cookie=0xb30000c1f1e12d, duration=164.406s, table=0, n_packets=10, n_bytes=852, send_flow_rem priority=42000,in_port=2,dl_src=82:49:55:4e:97:d4,dl_dst=8e:0b:f5:be:ec:83 actions=output:5
cookie=0xb30000ebf9b358, duration=164.406s, table=0, n_packets=1, n_bytes=42, send_flow_rem priority=42000,in_port=2,dl_src=62:1c:5c:fe:26:13,dl_dst=66:09:64:7d:f7:1b actions=output:3
cookie=0xb300005308ffbc, duration=164.406s, table=0, n_packets=2, n_bytes=84, send_flow_rem priority=41000,in_port=3,dl_src=66:09:64:7d:f7:1b,dl_dst=ff:ff:ff:ff:ff:ff actions=output:1,output:2
cookie=0xb30000cff14544, duration=164.406s, table=0, n_packets=2, n_bytes=196, send_flow_rem priority=45000,in_port=3,dl_src=66:09:64:7d:f7:1b,dl_dst=62:1c:5c:fe:26:13 actions=drop
cookie=0xb30000f55c7609, duration=164.406s, table=0, n_packets=4, n_bytes=168, send_flow_rem priority=41000,in_port=4,dl_src=4a:4e:b4:78:99:a7,dl_dst=ff:ff:ff:ff:ff:ff actions=output:1,output:2
cookie=0xb300009a6f2489, duration=164.406s, table=0, n_packets=8, n_bytes=716, send_flow_rem priority=42000,in_port=5,dl_src=8e:0b:f5:be:ec:83,dl_dst=82:49:55:4e:97:d4 actions=output:2
cookie=0xb30000794dc122, duration=164.406s, table=0, n_packets=0, n_bytes=0, send_flow_rem priority=41000,in_port=1,dl_src=aa:77:bc:5b:94:03,dl_dst=ff:ff:ff:ff:ff:ff actions=output:3,output:2
cookie=0xb300005426f41b, duration=164.406s, table=0, n_packets=0, n_bytes=0, send_flow_rem priority=41000,in_port=2,dl_src=82:49:55:4e:97:d4,dl_dst=ff:ff:ff:ff:ff:ff actions=output:5,output:1
cookie=0xb3000000c50d11, duration=164.406s, table=0, n_packets=1, n_bytes=42, send_flow_rem priority=41000,in_port=5,dl_src=8e:0b:f5:be:ec:83,dl_dst=ff:ff:ff:ff:ff:ff actions=output:1,output:2
cookie=0xb30000036bd46e, duration=164.406s, table=0, n_packets=4, n_bytes=280, send_flow_rem priority=42000,in_port=1,dl_src=aa:77:bc:5b:94:03,dl_dst=66:09:64:7d:f7:1b actions=output:3
cookie=0xb3000044a53fc4, duration=164.406s, table=0, n_packets=0, n_bytes=0, send_flow_rem priority=41000,in_port=1,dl_src=42:f1:5b:5a:eb:72,dl_dst=ff:ff:ff:ff:ff:ff actions=output:4,output:2
cookie=0xb3000009ab6fb9, duration=164.406s, table=0, n_packets=0, n_bytes=0, send_flow_rem priority=42000,in_port=3,dl_src=66:09:64:7d:f7:1b,dl_dst=62:1c:5c:fe:26:13 actions=output:2
cookie=0xb30000626df4b8, duration=164.406s, table=0, n_packets=0, n_bytes=0, send_flow_rem priority=41000,in_port=2,dl_src=62:1c:5c:fe:26:13,dl_dst=ff:ff:ff:ff:ff:ff actions=output:3,output:1
cookie=0x100007a585b6f, duration=168.932s, table=0, n_packets=110, n_bytes=15070, send_flow_rem priority=40000,dl_type=0x8942 actions=CONTROLLER:65535,clear_actions
cookie=0x100009465555a, duration=168.932s, table=0, n_packets=110, n_bytes=15070, send_flow_rem priority=40000,dl_type=0x88cc actions=CONTROLLER:65535,clear_actions
cookie=0xb30000def239df, duration=164.407s, table=0, n_packets=8, n_bytes=656, send_flow_rem priority=100,icmp6,in_port=5,dl_src=8e:0b:f5:be:ec:83 actions=output:1,output:2
cookie=0xb300002ec825ed, duration=164.407s, table=0, n_packets=5, n_bytes=350, send_flow_rem priority=100,icmp6,in_port=3,dl_src=66:09:64:7d:f7:1b actions=output:1,output:2
cookie=0xb3000058f9d6d4, duration=164.406s, table=0, n_packets=5, n_bytes=350, send_flow_rem priority=100,icmp6,in_port=4,dl_src=4a:4e:b4:78:99:a7 actions=output:1,output:2
cookie=0xb300006b76ca16, duration=164.406s, table=0, n_packets=5, n_bytes=350, send_flow_rem priority=100,icmp6,in_port=1,dl_src=aa:77:bc:5b:94:03 actions=output:3,output:2
cookie=0xb30000e0b119f3, duration=164.406s, table=0, n_packets=5, n_bytes=350, send_flow_rem priority=100,icmp6,in_port=1,dl_src=42:f1:5b:5a:eb:72 actions=output:4,output:2
cookie=0xb30000aead9c92, duration=164.406s, table=0, n_packets=6, n_bytes=460, send_flow_rem priority=100,icmp6,in_port=2,dl_src=82:49:55:4e:97:d4 actions=output:5,output:1
cookie=0xb300002df1fd2c, duration=164.406s, table=0, n_packets=5, n_bytes=350, send_flow_rem priority=100,icmp6,in_port=2,dl_src=62:1c:5c:fe:26:13 actions=output:3,output:1
```

### Step 1: Port & MAC Mapping on `S1`
From your `intent.yaml` and the flow rules in `S1`, each OVS port and MAC address maps as follows:

| OVS Port on `S1` | Connected To | Node MAC Address | Tenant |
| :--- | :--- | :--- | :--- |
| **`port 1`** | `S2` (inter-switch link) | *Remote hosts on `S2`:* `aa:77:bc:5b:94:03` (`csnet-PC2`), `42:f1:5b:5a:eb:72` (`grab-PC2`) | Trunk |
| **`port 2`** | `S3` (inter-switch link) | *Remote hosts on `S3`:* `62:1c:5c:fe:26:13` (`csnet-PC3`), `82:49:55:4e:97:d4` (`DOOR1`) | Trunk |
| **`port 3`** | `csnet-PC1` (local) | `66:09:64:7d:f7:1b` | `csnet` |
| **`port 4`** | `grab-PC1` (local) | `4a:4e:b4:78:99:a7` | `grab` |
| **`port 5`** | `CAM1` (local) | `8e:0b:f5:be:ec:83` | `building` |

---

### Step 2: How to Read Each Field
Taking one line as an example:
```text
cookie=0xb30000cff14544, duration=164.406s, table=0, n_packets=2, n_bytes=196, send_flow_rem priority=45000,in_port=3,dl_src=66:09:64:7d:f7:1b,dl_dst=62:1c:5c:fe:26:13 actions=drop
```
* **`cookie=0xb30000...` vs `0x10000...`:** Tag assigned by ONOS identifying the owning application. `0xb3...` flows belong to your compiler (`org.teras.openflow`); `0x10...` flows belong to ONOS core/LLDP (`appId=1`).
* **`duration=164.406s`:** How long the rule has been active in `br0`. (Notice the LLDP rules at `168.932s` were installed ~4.5s earlier when `S1` first connected to ONOS, before `sync_flows()` pushed your rules).
* **`table=0`:** OpenFlow pipeline table 0.
* **`n_packets` / `n_bytes`:** Live hit counters proving which rules actually processed traffic.
* **`send_flow_rem`:** Tells OVS to notify ONOS if this flow is ever removed or expires.
* **`priority`:** Tie-breaker when multiple rules match the same packet—**higher number wins**.

---

### Step 3: Breakdown of All 5 Rule Tiers on `S1`

#### 1. Priority `45000` — ACL Enforcement (`teras:acls`)
```text
priority=45000,in_port=3,dl_src=66:09:64:7d:f7:1b,dl_dst=62:1c:5c:fe:26:13 actions=drop  (n_packets=2, n_bytes=196)
```
* **Meaning:** Drops any frame entering `S1` from `csnet-PC1` (`port 3`, `66:09:64:7d:f7:1b`) destined for `csnet-PC3` (`62:1c:5c:fe:26:13`).
* **Evidence in counters:** `n_packets=2, n_bytes=196` equals two 98-byte ICMP Echo Request packets (`ping -c 2 10.16.0.3`). Meanwhile, the matching lower-priority `42000` forwarding rule (`cookie=0xb3000009ab6fb9 ... actions=output:2`) has **`n_packets=0`**, proving `priority=45000` intercepted and dropped them first.
* Because the ACL is unidirectional (`src: csnet-PC1, dst: csnet-PC3`), the reverse rule (`in_port=2, dl_src=csnet-PC3, dl_dst=csnet-PC1 -> output:3` at `priority=42000`) was allowed and shows `n_packets=1, n_bytes=42` (the 42-byte unicast ARP reply from `csnet-PC3`).

#### 2. Priority `42000` — Tenant Unicast Shortest-Path Forwarding
```text
priority=42000,in_port=4,dl_src=4a:4e:b4:78:99:a7,dl_dst=42:f1:5b:5a:eb:72 actions=output:1  (n_packets=7)
priority=42000,in_port=1,dl_src=42:f1:5b:5a:eb:72,dl_dst=4a:4e:b4:78:99:a7 actions=output:4  (n_packets=8)
```
* **Meaning:** Bidirectional Layer-2 unicast paths calculated from ONOS's shortest-path graph:
  * `grab-PC1` (`port 4`) $\leftrightarrow$ `grab-PC2` via `S2` (`port 1`): `7` / `8` packets (ARP replies + ICMP pings).
  * `CAM1` (`port 5`) $\leftrightarrow$ `DOOR1` via `S3` (`port 2`): `8` / `10` packets.
  * `csnet-PC1` (`port 3`) $\leftrightarrow$ `csnet-PC2` via `S2` (`port 1`): `3` / `4` packets.
* Notice **zero** `42000` rules exist between hosts of different tenants (e.g., `grab-PC1` and `csnet-PC2`). Cross-tenant unicast traffic has no matching rule and is dropped by `S1`.

#### 3. Priority `41000` — Tenant-Scoped ARP Broadcast (Spanning Tree)
```text
priority=41000,in_port=4,dl_src=4a:4e:b4:78:99:a7,dl_dst=ff:ff:ff:ff:ff:ff actions=output:1,output:2
priority=41000,in_port=2,dl_src=82:49:55:4e:97:d4,dl_dst=ff:ff:ff:ff:ff:ff actions=output:5,output:1
```
* **Meaning:** Controls Ethernet broadcasts (`ff:ff:ff:ff:ff:ff`, used by ARP) without causing loops or cross-tenant leaks:
  * When `grab-PC1` (`port 4`) broadcasts, `S1` sends it out `port 1` (`S2`) and `port 2` (`S3`), **excluding** `port 3` (`csnet-PC1`) and `port 5` (`CAM1`) because they belong to different tenants.
  * When `DOOR1` (`82:49:55:4e:97:d4`, tenant `building`) broadcasts from `S3` (`port 2`), `S1` delivers it **only** to `port 5` (`CAM1`, same tenant) and `port 1` (its spanning-tree link toward `S2`). Notice it does **not** send it back out `port 2` or to `port 3`/`4`.
  * Even though `csnet`, `grab`, and `building` all share `10.16.0.0/24`, ARP requests never cross tenant boundaries.

#### 4. Priority `40000` — ONOS Topology Discovery (LLDP & BDDP)
```text
priority=40000,dl_type=0x8942 actions=CONTROLLER:65535,clear_actions  (n_packets=110)
priority=40000,dl_type=0x88cc actions=CONTROLLER:65535,clear_actions  (n_packets=110)
```
* **Meaning:** Installed automatically by ONOS (`lldpprovider`). Any Link Layer Discovery Protocol (`0x88cc`) or Broadcast Domain Discovery Protocol (`0x8942`) frame arriving on `S1` is sent up to ONOS (`CONTROLLER:65535`) so ONOS continuously verifies that links `S1–S2` and `S1–S3` are alive (`110` periodic probes received over ~168s).

#### 5. Priority `100` — Tenant-Scoped IPv6 NDP (`icmp6`)
```text
priority=100,icmp6,in_port=5,dl_src=8e:0b:f5:be:ec:83 actions=output:1,output:2  (n_packets=8)
```
* **Meaning:** Same tenant-isolated, spanning-tree flooding logic as `priority=41000`, applied to ICMPv6 (`icmp6`, IP protocol `58`) for IPv6 Neighbor Discovery (Solicitations/Advertisements) and `ping6` multicast traffic.
* **Small observation:** In your dump, these `icmp6` rules are still at `priority=100` while your ARP broadcast rules are at `41000`. Since `HostLocationProvider` is disabled, `priority=100` is working (`n_packets=5..8`), though raising `icmp6` in `openflow.py` to `41000` as well keeps ARP and IPv6 NDP symmetrically above `40000`.

## 3. Checks
1. Check underlay
```
docker exec S1 ip addr show eth0
docker exec S1 ping -c 2 10.0.0.2
docker exec S1 ping6 -c 2 2001:2616::2
docker exec S1 ping -c 2 10.0.0.4
docker exec S1 ping6 -c 2 2001:2616::4
```
2. Check overlay
```
# Same-tenant connectivity (should succeed):
docker exec csnet-PC1 ping -c 2 10.16.0.2
docker exec grab-PC1 ping -c 2 10.16.0.2
docker exec CAM1 ping -c 2 10.16.0.2
docker exec CAM1 ping6 -c 2 fd00:2616::2

# ACL-blocked traffic (should fail / 100% packet loss):
docker exec csnet-PC1 ping -c 2 10.16.0.3

# Inspect installed OpenFlow 1.3 rules on S1:
docker exec S1 ovs-ofctl -O OpenFlow13 dump-flows br0
```
