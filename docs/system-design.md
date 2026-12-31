# System Design & Architecture

This document covers the technical architecture, provisioning pipeline, addressing scheme, implemented modes, and verified assumptions for the programmable Docker network project.

For quick-start usage, see [README.md](../README.md), the [CLI Guide (`main.py`)](cli.md), and the [REST API Guide (`api.py`)](api.md).

---

## 1. High-Level Architecture

Teras Hub supports **two distinct data/control-plane architectures** driven from the same YANG-validated `config/intent.yaml` intent model:

1. **OpenFlow SDN Network (`OpenFlowNetwork` — `main.py` default)**: L2-switched Open vSwitch (`br0`) containers controlled out-of-band by an ONOS controller container (`teras-onos`) over OpenFlow 1.3.
2. **Static VXLAN Overlay Network (`Network` / `ChangePipeline` — `main.py --static`, `main.py --reconcile --static`, `api.py --network-mode static`)**: Routed IP underlay between `alpine:latest` switches carrying per-tenant Linux bridges and VXLAN (UDP/4789) tunnels.

| Dimension | OpenFlow Network (`main.py` default) | Static / C4 VXLAN Network (`--static`, `--reconcile`, `api.py`) |
| --- | --- | --- |
| **Switch container** | `teras-ovs-switch:latest` (Alpine 3.19 + OVS + FRR), attached to `teras-of-mgmt` (`eth0`) | `alpine:latest` with `network="none"`, IPv4/IPv6 forwarding enabled |
| **Control plane** | ONOS container (`teras-onos`) + C4 policy reconciliation / flow compiler (`openflow.py`) via OpenFlow 1.3 (`:6653`) & REST (`:8181`) | Static `pyroute2` Netlink provisioning (`network.py`) or C4 `ChangePipeline` (`change_pipeline.py`) |
| **Switch forwarding** | Single OVS bridge `br0` (`fail-mode=secure`) programmed with `table=0` OpenFlow rules | Per-tenant Linux bridge `br_<tenant>_<switch>` + VXLAN `vxl_<tenant><switch>` (UDP/4789) + static `/32` & `/128` routes |
| **Switch underlay topology** | Any connected graph (`>= 1` link per switch when `> 1` switch) | Full-mesh switch-to-switch links required |
| **Tenant isolation** | Per-tenant MAC/port unicast & spanning-tree broadcast rules in ONOS | Per-tenant VNI (`vni`), bridge, and VXLAN FDB entries |
| **ACL enforcement** | Priority `45000` OpenFlow 1.3 drop rules on source switch port | `nftables` (`table bridge acl_enforce`) in `--static` mode (`acl_enforce.py`) |

---

### 1.1 OpenFlow SDN Architecture (`main.py` default)

`OpenFlowNetwork` decouples control and forwarding across three planes:

1. **Management Plane**: A dual-stack Docker bridge (`teras-of-mgmt`, carved from `teras:underlay`) connects `teras-onos` (`.2` / `::2`) and each switch's `eth0` (`.3+` / `::3+`) for out-of-band OpenFlow `:6653` and ONOS REST `:8181`. `eth0` is never attached to `br0` and carries no tenant traffic.
2. **Control Plane**: ONOS discovers inter-switch links using LLDP/BDDP (`0x88cc`/`0x8942`), while [`openflow.py`](../openflow.py) compiles loop-free spanning trees (ARP/NDP), shortest-path unicast forwarding, tenant isolation, and `teras:acls` drops into OpenFlow 1.3 rules.
3. **Data Plane**: Switch containers run OVS `br0` (`datapath_type=netdev`, `fail-mode=secure`) interconnected with unaddressed L2 `veth` links (`v<idx>-<node>`). Host containers (`alpine:latest`, `network="none"`) attach directly to their assigned switch's `br0`. There are no dummy loopbacks, per-tenant Linux bridges, or VXLAN tunnels.

```mermaid
flowchart TB
    ONOS["ONOS Controller (teras-onos)<br/>teras-of-mgmt: .2 / ::2 · REST :8181 · OF :6653"]

    subgraph S1["Switch S1 (OVS br0, eth0 on teras-of-mgmt)"]
        s1_br["br0 (OpenFlow 1.3)"]
    end

    subgraph S2["Switch S2 (OVS br0, eth0 on teras-of-mgmt)"]
        s2_br["br0 (OpenFlow 1.3)"]
    end

    H1["Host: csnet-PC1 (10.16.0.1/24)<br/>veth v3-csnet-PC1"]
    H2["Host: csnet-PC2 (10.16.0.2/24)<br/>veth v4-csnet-PC2"]

    ONOS -.->|"OpenFlow 1.3 (:6653) over teras-of-mgmt"| s1_br
    ONOS -.->|"OpenFlow 1.3 (:6653) over teras-of-mgmt"| s2_br
    H1 <-->|"L2 veth"| s1_br
    s1_br <-->|"L2 veth (v0-S1 / v0-S2)"| s2_br
    s2_br <-->|"L2 veth"| H2
```

For flow-table priorities and OVS inspection details, see [openflow.md](openflow.md).

---

### 1.2 Static & C4 VXLAN Overlay Architecture (`--static`, `--reconcile`, `api.py`)

`Network` (used by `main.py --static`, `main.py --reconcile`, and `api.py`) separates the topology into a routed IP underlay and a VXLAN L2 overlay:

1. **Underlay Network (Physical Simulation + IP Reachability)**
   - **Switches** (`S1`, `S2`, `S3`, ...) are `alpine:latest` Docker containers launched with `network="none"`, `net.ipv4.ip_forward=1`, and `net.ipv6.conf.all.forwarding=1`.
   - Switches are interconnected using Linux `veth` pairs moved directly into each container's network namespace (`/proc/<pid>/ns/net`) via `pyroute2`.
   - Each switch gets a `dummy` loopback interface (`<switch>-d0`) carrying a `/32` IPv4 and `/128` IPv6 address.
   - Static host routes (`/32` and `/128`) are installed on every switch so all switch loopbacks can reach one another.

2. **Overlay Network (Multi-Tenant L2 over VXLAN)**
   - **Hosts** (e.g., `csnet-PC1`, `grab-PC1`) are `alpine:latest` Docker containers launched with `network="none"`.
   - On every switch, each tenant receives a dedicated Linux bridge (`br_<tenant>_<switch>`) and VXLAN tunnel interface (`vxl_<tenant><switch>`).
   - Each host attaches to its tenant's bridge on its assigned switch via a `veth` pair.
   - VXLAN encapsulates tenant Ethernet frames in UDP (port `4789`) between switch dummy/loopback IPs (VTEPs), keyed by each tenant's VNI (`vni`). This enables independent tenants to use overlapping IP subnets (e.g., both `csnet` and `grab` using `10.16.0.0/24`).
   - In `--static` mode, [`acl_enforce.py`](../acl_enforce.py) installs `nftables` (`table bridge acl_enforce`) drop rules inside each source host's switch namespace.

```mermaid
flowchart LR
    subgraph H1["Host: csnet-PC1 (10.16.0.1/24)"]
        eth1["v3-csnet-PC1"]
    end

    subgraph S1["Switch: S1 (dummy S1-d0: 10.0.0.1/32)"]
        sw_eth1["v3-S1"]
        br1["br_csnet_S1"]
        vxl1["vxl_csnetS1 (VNI 100)"]
        p2p1["v0-S1 (10.0.0.129/30)"]
        sw_eth1 --- br1 --- vxl1
    end

    subgraph S2["Switch: S2 (dummy S2-d0: 10.0.0.2/32)"]
        p2p2["v0-S2 (10.0.0.130/30)"]
        vxl2["vxl_csnetS2 (VNI 100)"]
        br2["br_csnet_S2"]
        sw_eth2["v4-S2"]
        vxl2 --- br2 --- sw_eth2
    end

    subgraph H2["Host: csnet-PC2 (10.16.0.2/24)"]
        eth2["v4-csnet-PC2"]
    end

    eth1 <-->|veth| sw_eth1
    p2p1 <-->|Underlay veth| p2p2
    sw_eth2 <-->|veth| eth2
    vxl1 -.->|"VXLAN UDP/4789 tunnel"| vxl2
```

---

## 2. Codebase Components

| File | Responsibility |
| --- | --- |
| [`main.py`](../main.py) | CLI entry point (default OpenFlow, `--reconcile`, `--static`, `--verify`, `-f/--intent-file`, `--venv`, `--underlay ipv4\|ipv6`), interactive wait loop (`Exit [y/n]?`), and guaranteed `network.shutdown()` cleanup in `finally`. |
| [`api.py`](../api.py) | FastAPI REST API (`ChangePipeline` over HTTP: `/health`, `/plans`, `/plans/{plan_id}`, `/plans/{plan_id}/apply`, `/verification`) with OpenAPI docs at `/docs` and `/openapi.json`. |
| [`change_pipeline.py`](../change_pipeline.py) | C4 safe change pipeline (`ChangePipeline`, `build_desired_state`, `create_plan`, `apply_plan`, `verify_network`, `StalePlanError`). |
| [`network.py`](../network.py) | Core `Network` class: YAML/YANG loading (`read_config`), container creation, netns `pyroute2` interface/bridge/VXLAN/route provisioning, C4 `observe_state()`/`apply_change()`, `running_config.txt` dump, and async teardown. |
| [`openflow_network.py`](../openflow_network.py) | `OpenFlowNetwork` subclass: builds Alpine+OVS switches and hosts wired to an ONOS controller container. |
| [`openflow.py`](../openflow.py) | `ONOSController` lifecycle, dual-stack management subnet carving, LLDP topology wait, spanning-tree/shortest-path/ACL OpenFlow 1.3 flow compilation, and OVS helpers. |
| [`acl_enforce.py`](../acl_enforce.py) | C6 static-mode ACL enforcement using `nftables` (`table bridge acl_enforce`) anchored to each source host's switch port (`iifname`). |
| [`flood_guard.py`](../flood_guard.py) | C6 flood protection using `nftables` (`table bridge ddos_guard` in static switches, `table netdev ddos_guard` in OpenFlow hosts), plus block/unblock alerts. |
| [`monitoring.py`](../monitoring.py) | C5 VXLAN port monitor (`VXLANMonitor`, `monitor_network`) that samples tunnel state/counters and auto-repairs down VXLAN ports up to 2 attempts. |
| [`access_control.py`](../access_control.py) | C3 ACL backend comparison helpers (`tc flower` vs host OVS OpenFlow bridges) used by `Network.build_static(..., acl_mode=...)` and `measure_acl.py`. |
| [`config_verification.py`](../config_verification.py) | Pre-build intent validation (`verify`, `yang_verification`) against `YANG/teras-library.json` using Yangson. |
| [`YANG/teras.yang`](../YANG/teras.yang) | YANG 1.1 data model defining `teras:underlay`, `teras:tenants`, `teras:connections`, and `teras:acls`. |
| [`requirements.txt`](../requirements.txt) | Pinned Python package dependencies for `pip install -r requirements.txt`. |
| [`config/intent.yaml.example`](../config/intent.yaml.example) | Tracked example topology template (reference only). |
| `config/intent.yaml` | Active user-defined network intent (**gitignored** via `config/.gitignore`). |
| `config/running_config.txt` | Auto-generated snapshot of the resolved `config` dictionary (**gitignored** via `config/.gitignore`; regenerated on every build with that run's allocated IPs, links, and container objects). |

---

## 3. Build & Teardown Pipelines

### 3.1 OpenFlow SDN Pipeline (`main.py` default)

When `python main.py` runs without `--static`, `--reconcile`, or `--verify`, `OpenFlowNetwork.build_openflow()` ([`openflow_network.py`](../openflow_network.py)) executes:

1. **`read_config(intent_file, path_to_venv)` & `_validate_switch_connectivity()`**: Validates intent against `YANG/teras-library.json` and verifies each switch has at least one `switch-to-switch` link when multiple switches exist.
2. **`ONOSController.start()`** (`openflow.py`): Creates the dual-stack `teras-of-mgmt` Docker bridge from `teras:underlay`, starts `onosproject/onos:latest` (`teras-onos`), activates `openflow-base`/`lldpprovider`, and disables `HostLocationProvider` ARP/NDP hijacking.
3. **`OpenFlowNetwork.setup()`**: Builds `teras-ovs-switch:latest` if needed, starts privileged OVS switch containers attached to `teras-of-mgmt` (`.3+` / `::3+`), and starts `alpine:latest` host containers with `network="none"`.
4. **`_configure_ovs_switches()`**: Creates `br0` (`datapath_type=netdev`, `protocols=OpenFlow13`, `fail-mode=secure`, `datapath-id=<16-hex>`) on each switch pointed at `tcp:<controller_ip>:6653`.
5. **`_configure_of_s2s_veth()` & `_configure_of_h2s_veth()`**: Creates L2 `veth` pairs (`v<idx>-<node>`), sets `teras-managed:` aliases, attaches switch-side ports to `br0` via `ovs-vsctl`, configures host IPv4/IPv6 addresses, and records host MACs in `h2s_detailed`.
6. **`ONOSController.sync_flows()`**: Waits for LLDP switch/link discovery in ONOS, then installs spanning-tree broadcast/NDP, shortest-path unicast, and priority-`45000` ACL drop rules via ONOS REST (`POST /onos/v1/flows?appId=org.teras.openflow`).
7. **`dump_running_config()` & `shutdown()`**: Writes `config/running_config.txt`, waits at `Exit [y/n]?`, then stops containers and tears down `teras-onos` and `teras-of-mgmt`.

### 3.2 Static VXLAN Pipeline (`main.py --static`)

When `python main.py --static` runs, `Network.build_static()` executes the following sequence:

1. **`read_config(intent_file, path_to_venv)` & `verify(config, dest_to_venv)`** (`network.py`, `config_verification.py`)
   - Loads YAML via `yaml.safe_load`.
   - Validates the configuration against `YANG/teras-library.json` and the imported IETF modules (`<venv>/share/yang/modules/ietf`) via Yangson (`yang_verification`).

2. **`Network.setup()`** (`network.py`)
   - Starts an `alpine:latest` container (`network="none"`, `detach=True`, `tty=True`, `remove=True`) for each underlay device and each tenant host.
   - Enables both `net.ipv4.ip_forward=1` and `net.ipv6.conf.all.forwarding=1` via `sysctls` on switches (`type` in `("switch", "bridge")`).

3. **`Network._configure_dummy()`** (`network.py`)
   - Creates `<switch>-d0` (`kind="dummy"`) inside each switch's network namespace.
   - Assigns sequential `/32` IPv4 and `/128` IPv6 addresses from the reserved loopback blocks.

4. **`Network._configure_bridge()`** (`network.py`)
   - Creates a Linux bridge `br_<tenant>_<switch>` inside **every** switch for **every** tenant, and sets each bridge `up`.

5. **`Network._configure_s2s_veth()`** (`network.py`)
   - Creates `v<index>-<src>` and `v<index>-<dst>` `veth` pairs for each `switch-to-switch` link, moves them into the switch namespaces, assigns `/30` IPv4 and `/64` IPv6 point-to-point addresses, and records link details in `config["teras:connections"]["s2s_detailed"]`.
   - If `NetlinkError` code `17` (`EEXIST`) occurs on link creation, deletes the stale host-namespace interface and retries.

6. **`Network._configure_h2s_veth()`** (`network.py`)
   - Continues `veth` indexing from `switch-to-switch`.
   - Creates `v<index>-<switch>` and `v<index>-<host>` for each `host-to-switch` entry, attaches the switch side to `br_<tenant>_<switch>`, assigns the host's configured `ipv4_address` and `ipv6_address` to the host side, and records port mappings in `config["teras:connections"]["h2s_detailed"]`.

7. **`apply_acls(config, client)`** (`acl_enforce.py`)
   - Reads `teras:acls` and installs `nftables` (`table bridge acl_enforce`, forward hook) drop rules inside each relevant switch namespace, scoped by `iifname` (source host's switch port) and destination host IPv4/IPv6 (plus optional `protocol`, `src-port`, and `dst-port`).

8. **`Network._configure_vxlan(ipv4_underlay)`** (`network.py`)
   - On every switch and for every tenant, creates `vxl_<tenant><switch>` bound to `<switch>-d0` (`vxlan_port=4789`, `vxlan_id=tenant["vni"]`).
   - Uses either `vxlan_local` (switch IPv4 dummy IP) or `vxlan_local6` (switch IPv6 dummy IP) depending on `--underlay`.
   - Attaches the VXLAN interface to `br_<tenant>_<switch>`.
   - Adds static FDB head-end replication entries (`lladdr="00:00:00:00:00:00"`, `port=4789`, `vni`) pointing to every peer switch's dummy IP so BUM (Broadcast, Unknown-unicast, Multicast) frames replicate across all VTEPs.

9. **`Network._append_routes_to_switch()`** (`network.py`)
   - For every `(current_device, dst_device)` pair, locates the direct link in `s2s_detailed` and installs a static `/32` IPv4 route and `/128` IPv6 route to `dst_device`'s dummy address via the neighbor's point-to-point IP.

10. **`Network.dump_running_config()`** (`network.py`)
    - Writes `str(self.config)` to `config/running_config.txt` (gitignored and unique per execution).

11. **`Network.shutdown()`** (`network.py`)
    - On exit, concurrently stops all containers in `config["docker_containers"]` using `asyncio.TaskGroup` and `asyncio.to_thread(host.stop)`. Because containers are created with `remove=True`, Docker automatically deletes them and destroys their network namespaces (along with in-namespace veths, bridges, dummies, and VXLAN devices).

---

## 4. Addressing & Interface Naming

### IP Allocation Strategy

- **Static / C4 VXLAN Underlay IPv4** (e.g., `10.0.0.0/8`):
  - **Loopbacks (`_configure_dummy`)**: Takes the first `/25` subnet (`10.0.0.0/25`, `.0`–`.127`) and assigns `.1`, `.2`, `.3`, ... as `/32` dummy addresses.
  - **Switch-to-Switch Links (`_configure_s2s_veth`)**: Calls `partition_network(underlay_address, reserved_prefix=25, remaining_prefix=30)`, skipping the same first `/25` (`10.0.0.0/25`) and allocating `/30` subnets starting at `10.0.0.128/30` (`.129` for `src`, `.130` for `dst`).
- **Static / C4 VXLAN Underlay IPv6** (e.g., `2001:2616::/48`):
  - **Loopbacks**: Takes the first `/64` (`2001:2616::/64`) and assigns `::1/128`, `::2/128`, ...
  - **Switch-to-Switch Links**: Skips the first `/64` and allocates sequential `/64` subnets (`2001:2616:0:1::/64`, `2001:2616:0:2::/64`, ...) with `::1` on `src` and `::2` on `dst`.
- **OpenFlow Management Network (`teras-of-mgmt`)**:
  - `derive_underlay_mgmt_subnets()` (`openflow.py`) carves the first `/24` IPv4 (e.g., `10.0.0.0/24`) and first `/64` IPv6 (e.g., `2001:2616::/64`) from `teras:underlay`: `.1`/`::1` is the bridge gateway, `.2`/`::2` is `teras-onos`, and `.3+`/`::3+` are assigned to switch `eth0` interfaces. Data-plane `br0` and `veth` ports carry no IP addresses.
- **Overlay / Tenant Hosts (Both Modes)**:
  - Manually specified per host in `config/intent.yaml` (`ipv4_address` and `ipv6_address` with CIDR masks).
  - Different tenants can reuse identical IP subnets (e.g., `10.16.0.0/24`) in both VXLAN mode (isolated per VNI/bridge) and OpenFlow mode (isolated per tenant MAC/port flow rules).

### Interface Naming Convention

| Object | Pattern | Example | Mode |
| --- | --- | --- | --- |
| OVS bridge on switch | `br0` | `br0` | OpenFlow |
| Switch management port | `eth0` | `eth0` | OpenFlow |
| Switch dummy interface | `<switch>-d0` | `S1-d0` | Static / C4 VXLAN |
| Tenant bridge on switch | `br_<tenant>_<switch>` | `br_csnet_S1` | Static / C4 VXLAN |
| VXLAN tunnel interface | `vxl_<tenant><switch>` | `vxl_csnetS1` | Static / C4 VXLAN |
| Switch-to-switch veth | `v<idx>-<switch>` | `v0-S1`, `v0-S2` | Both |
| Host-to-switch veth | `v<idx>-<switch>` / `v<idx>-<host>` | `v3-S1`, `v3-csnet-PC1` | Both |

---

## 5. Implemented Modes & Scope Notes

- **Control/data-plane modes**:
  - **OpenFlow (default `main.py`)**: Uses `OpenFlowNetwork` (`openflow_network.py`) + ONOS (`openflow.py`) with OVS `br0` switches, LLDP discovery, spanning-tree ARP/NDP, shortest-path unicast forwarding, and priority-`45000` ACL drops. See [openflow.md](openflow.md).
  - **C4 Safe Change Pipeline (`main.py --reconcile` and `api.py`)**: Uses `ChangePipeline` (`change_pipeline.py`) for dependency-ordered plan/approve/apply/verify reconciliation. See [c4-implementation.md](evidence/c4/c4-implementation.md) and [api.md](api.md).
  - **Static VXLAN (`main.py --static`)**: One-shot VXLAN full-mesh build with C6 `nftables` ACL enforcement (`acl_enforce.py`).
  - **C5 VXLAN Auto-Repair (`monitoring.py`)**: Standalone monitor that repairs down VXLAN ports up to 2 attempts (`MAX_ATTEMPTS = 2`).
- **Remaining scope boundaries**:
  - Static and C4 VXLAN modes expect a full-mesh switch underlay for direct `/32` and `/128` routes (`OpenFlowNetwork` supports any connected switch topology).
  - C4 `ChangePipeline` reconciles containers, dummy interfaces, bridges, veth links, VXLAN tunnels, and routes; `teras:acls` enforcement currently runs in `--static` (`acl_enforce.py`) and default OpenFlow (`openflow.py`) builds.
  - Hosts within a tenant communicate at Layer 2; inter-tenant / L3 gateway routing is out of scope.

---

## 6. Verified Assumptions (Explicit & Implicit)

### Explicit Assumptions
1. **Full-mesh switch underlay in static/C4 VXLAN modes**: `_append_routes_to_switch` looks up a direct link between every pair of switches rather than computing multi-hop shortest paths. (In OpenFlow mode, `OpenFlowNetwork._validate_switch_connectivity` requires only that each switch has at least 1 inter-switch link when multiple switches exist.)
2. **Single-homed hosts**: Each host in `teras:tenants[*].hosts` connects to a single switch in `teras:connections.host-to-switch`.
3. **Standard VXLAN over UDP/4789 with static BUM replication (static/C4)**: VXLAN uses port `4789` and static `00:00:00:00:00:00` FDB entries rather than BGP EVPN or IP multicast.
4. **Root / privileged Docker + Netlink access**: Operations require privileges sufficient for Docker API calls and cross-namespace Netlink operations.

### Implicit Assumptions
1. **Linux host with kernel VXLAN/bridge/veth/dummy modules & `alpine:latest`**: Executed on a Linux host with `alpine:latest` available (plus `nft` for `--static` ACLs, and `onosproject/onos:latest` for OpenFlow mode).
2. **Linux 15-character interface name limit (`IFNAMSIZ`)**: Interface names (`br_<tenant>_<switch>`, `vxl_<tenant><switch>`, `v<idx>-<host>`) are constructed directly from YAML identifiers (`teras.yang` caps device names at 4 chars and tenant/host names at 10 chars).
3. **Both IPv4 and IPv6 addresses are always required**:
   - `teras:underlay` must specify both `ipv4_address` and `ipv6_address` (static/C4 VXLAN addressing expects IPv4 prefix `<= 25` and IPv6 prefix `<= 64`), regardless of `--underlay`.
   - Every host under `teras:tenants[*].hosts` must specify both `ipv4_address` and `ipv6_address` in `<ip>/<prefix>` CIDR format.
4. **Uniform tenant presence across all switches (static/C4)**: Every switch gets a bridge and VXLAN interface for every tenant, regardless of whether hosts for that tenant are connected to that switch.
5. **Pure L2 per tenant**: Hosts within a tenant communicate at Layer 2; there is no inter-tenant or L3 gateway routing.
6. **Unique names & ephemeral process-bound lifecycle**: All switch and host `name` values must be globally unique across Docker containers on the host, and the network lives for the duration of `main.py` or `api.py` until shutdown cleanup runs.

## 7. C4 Safe Change Pipeline

`main.py --reconcile` uses `change_pipeline.py` and defaults to OpenFlow.
It validates intent before creating the network interface, derives a canonical
desired policy snapshot, and compares it with managed containers and app-owned
ONOS flows. With `--static`, the same pipeline instead derives the legacy
VXLAN resource map and compares it with Docker/Netlink runtime state.

The operator must approve each plan. Immediately before applying, the pipeline
observes the runtime again and rejects a stale plan. OpenFlow policy updates synchronize the compiled flow set through ONOS.
Topology changes are rejected until the network is rebuilt. Static resources
are created, updated, or removed with Docker SDK and pyroute2 calls. An empty
plan causes no API calls. After applying, a new observation is compared with
desired state; missing or changed resources are reported.

OpenFlow C4 observes managed containers and app-owned ONOS flows. Static C4
observes resources labeled or aliased as managed by the C4 path. The legacy
`--static` builder remains available but its unlabeled resources are not
adopted by static reconciliation. Runtime validation requires the IETF YANG
modules documented in [YANG/README.md](../YANG/README.md).

### FastAPI interface

`api.py` exposes plan creation, plan retrieval, explicit plan approval and
application, and runtime verification over HTTP. It calls the same
`ChangePipeline` as the CLI rather than exposing raw Docker or pyroute2
operations. FastAPI serves interactive documentation at `/docs` and an
OpenAPI document at `/openapi.json`; the generated schema is also checked in
at [evidence/openapi.json](evidence/openapi.json). The development server
binds to localhost by default and requires bearer tokens except for `/health`
and `/auth/login`; it must not be exposed to an untrusted network without TLS.
For full endpoint details, see [api.md](api.md).
