# System Design & Architecture

This document covers the technical architecture, provisioning pipeline, addressing scheme, known roadmap items, and verified assumptions for the programmable Docker + VXLAN network project.

For setup instructions and a quick-start overview, see [README.md](../README.md).

---

## 1. High-Level Architecture

The project programmatically provisions an isolated virtual network on a single Linux host by separating the topology into two layers:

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
| `main.py` | CLI entry point (`--static`, `-f/--intent-file`, `--underlay ipv4\|ipv6`), interactive wait loop (`Exit [y/n]?`), and guaranteed `network.shutdown()` cleanup in `finally`. |
| `network.py` | Core `Network` class: YAML loading, container creation, netns `pyroute2` interface/bridge/VXLAN/route provisioning, `running_config.txt` dump, and async teardown. |
| `config_verification.py` | Pre-build topology validation (`verify`, `_verify_connections`) for switch redundancy and single-homed host rules. |
| `requirements.txt` | Pinned Python package dependencies for `pip install -r requirements.txt`. |
| `config/intent.yaml.example` | Tracked example topology template (reference only). |
| `config/intent.yaml` | Active user-defined network intent (**gitignored** via `config/.gitignore`). |
| `config/running_config.txt` | Auto-generated snapshot of the resolved `config` dictionary (**gitignored** via `config/.gitignore`; regenerated on every run with that run's allocated IPs, links, and container objects). |

---

## 3. Build & Teardown Pipeline

When `python main.py --static` runs, `Network` executes the following sequence:

1. **`read_config(intent_file)` & `verify(config)`** (`network.py`, `config_verification.py`)
   - Loads YAML via `yaml.safe_load`.
   - Validates `connections`:
     - Recognizes switches where `device["type"] in ("bridge", "switch")`.
     - If more than 2 switches exist, verifies every switch appears in at least 2 `switch-to-switch` links.
     - Verifies every host in `tenants[*].hosts` appears **exactly once** in `host-to-switch`, and rejects host-to-host connections.

2. **`Network.setup()`** (`network.py`)
   - Starts an `alpine:latest` container (`network="none"`, `detach=True`, `tty=True`, `remove=True`) for each underlay device and each tenant host.
   - Enables both `net.ipv4.ip_forward=1` and `net.ipv6.conf.all.forwarding=1` via `sysctls` on switches (`type` in `("switch", "bridge")`).

3. **`Network._configure_dummy()`** (`network.py`)
   - Creates `<switch>-d0` (`kind="dummy"`) inside each switch's network namespace.
   - Assigns sequential `/32` IPv4 and `/128` IPv6 addresses from the reserved loopback blocks.

4. **`Network._configure_bridge()`** (`network.py`)
   - Creates a Linux bridge `br_<tenant>_<switch>` inside **every** switch for **every** tenant, and sets each bridge `up`.

5. **`Network._configure_s2s_veth()`** (`network.py`)
   - Creates `v<index>-<src>` and `v<index>-<dst>` `veth` pairs for each `switch-to-switch` link, moves them into the switch namespaces, assigns `/30` IPv4 and `/64` IPv6 point-to-point addresses, and records link details in `config["connections"]["s2s_detailed"]`.
   - If `NetlinkError` code `17` (`EEXIST`) occurs on link creation, deletes the stale host-namespace interface and retries.

6. **`Network._configure_h2s_veth()`** (`network.py`)
   - Continues `veth` indexing from `switch-to-switch`.
   - Creates `v<index>-<switch>` and `v<index>-<host>` for each `host-to-switch` entry, attaches the switch side to `br_<tenant>_<switch>`, and assigns the host's configured `ipv4_address` and `ipv6_address` to the host side.

7. **`Network._configure_vxlan(ipv4_underlay)`** (`network.py`)
   - On every switch and for every tenant, creates `vxl_<tenant><switch>` bound to `<switch>-d0` (`vxlan_port=4789`, `vxlan_id=tenant["vni"]`).
   - Uses either `vxlan_local` (switch IPv4 dummy IP) or `vxlan_local6` (switch IPv6 dummy IP) depending on `--underlay`.
   - Attaches the VXLAN interface to `br_<tenant>_<switch>`.
   - Adds static FDB head-end replication entries (`lladdr="00:00:00:00:00:00"`, `port=4789`, `vni`) pointing to every peer switch's dummy IP so BUM (Broadcast, Unknown-unicast, Multicast) frames replicate across all VTEPs.

8. **`Network._append_routes_to_switch()`** (`network.py`)
   - For every `(current_device, dst_device)` pair, locates the direct link in `s2s_detailed` and installs a static `/32` IPv4 route and `/128` IPv6 route to `dst_device`'s dummy address via the neighbor's point-to-point IP.

9. **`Network.dump_running_config()`** (`network.py`)
   - Writes `str(self.config)` to `config/running_config.txt` (gitignored and unique per execution).

10. **`Network.shutdown()`** (`network.py`)
    - On exit, concurrently stops all containers in `config["docker_containers"]` using `asyncio.TaskGroup` and `asyncio.to_thread(host.stop)`. Because containers are created with `remove=True`, Docker automatically deletes them and destroys their network namespaces (along with in-namespace veths, bridges, dummies, and VXLAN devices).

---

## 4. Addressing & Interface Naming

### IP Allocation Strategy

- **Underlay IPv4** (e.g., `10.0.0.0/8`):
  - **Loopbacks (`_configure_dummy`)**: Takes the first `/25` subnet (`10.0.0.0/25`, `.0`–`.127`) and assigns `.1`, `.2`, `.3`, ... as `/32` dummy addresses.
  - **Switch-to-Switch Links (`_configure_s2s_veth`)**: Calls `partition_network(underlay_address, reserved_prefix=25, remaining_prefix=30)`, skipping the same first `/25` (`10.0.0.0/25`) and allocating `/30` subnets starting at `10.0.0.128/30` (`.129` for `src`, `.130` for `dst`).
- **Underlay IPv6** (e.g., `2001:2616::/48`):
  - **Loopbacks**: Takes the first `/64` (`2001:2616::/64`) and assigns `::1/128`, `::2/128`, ...
  - **Switch-to-Switch Links**: Skips the first `/64` and allocates sequential `/64` subnets (`2001:2616:0:1::/64`, `2001:2616:0:2::/64`, ...) with `::1` on `src` and `::2` on `dst`.
- **Overlay / Tenant Hosts**:
  - Manually specified per host in `config/intent.yaml` (`ipv4_address` and `ipv6_address` with CIDR masks).
  - Because each tenant has its own VNI and bridge, different tenants can reuse identical IP subnets (e.g., `10.16.0.0/24`).

### Interface Naming Convention

| Object | Pattern | Example |
| --- | --- | --- |
| Switch dummy interface | `<switch>-d0` | `S1-d0` |
| Tenant bridge on switch | `br_<tenant>_<switch>` | `br_csnet_S1` |
| VXLAN tunnel interface | `vxl_<tenant><switch>` | `vxl_csnetS1` |
| Switch-to-switch veth | `v<idx>-<switch>` | `v0-S1`, `v0-S2` |
| Host-to-switch veth | `v<idx>-<switch>` / `v<idx>-<host>` | `v3-S1`, `v3-csnet-PC1` |

---

## 5. Planned Work & Roadmap Notes

- **Full-mesh verification**: `config_verification.py` currently validates that switches have `>= 2` links when there are more than 2 switches; explicit full-mesh verification for `--static` mode is planned for future work.
- **ACL enforcement**: `acls` entries in `config/intent.yaml` (`src`, `dst`, `action`) are parsed and recorded in `config/running_config.txt`, with packet/frame filtering enforcement planned for future implementation.
- **Dynamic underlay / routing modes**: Only `--static` mode is implemented; omitting `--static` prints `[!] Nothing is built!`.

---

## 6. Verified Assumptions (Explicit & Implicit)

### Explicit Assumptions
1. **Full-mesh switch underlay in static mode**: Documented in `intent.yaml.example` and `network.py`; `_append_routes_to_switch` looks up a direct link between every pair of switches rather than computing multi-hop shortest paths.
2. **Single-homed hosts**: `config_verification.py` enforces that every host connects to exactly one switch and never directly to another host.
3. **Minimum switch connectivity (>2 switches)**: `config_verification.py` requires each switch to have at least 2 `switch-to-switch` links when more than 2 switches are defined.
4. **Standard VXLAN over UDP/4789 with static BUM replication**: VXLAN uses port `4789` and static `00:00:00:00:00:00` FDB entries rather than BGP EVPN or IP multicast.
5. **Root / privileged Docker + Netlink access**: Operations require privileges sufficient for Docker API calls and cross-namespace Netlink operations.

### Implicit Assumptions
1. **Linux host with kernel VXLAN/bridge/veth/dummy modules & `alpine:latest`**: Executed on a Linux host with `alpine:latest` available.
2. **Linux 15-character interface name limit (`IFNAMSIZ`)**: Interface names (`br_<tenant>_<switch>`, `vxl_<tenant><switch>`, `v<idx>-<host>`) are constructed directly from YAML identifiers and must stay within 15 bytes (accepted for now).
3. **Both IPv4 and IPv6 addresses are always required**:
   - `underlay` must specify both `ipv4_address` (prefix `<= 25`) and `ipv6_address` (prefix `<= 64`), regardless of `--underlay`.
   - Every host under `tenants[*].hosts` must specify both `ipv4_address` and `ipv6_address` in `<ip>/<prefix>` CIDR format.
4. **Uniform tenant presence across all switches**: Every switch gets a bridge and VXLAN interface for every tenant, regardless of whether hosts for that tenant are connected to that switch.
5. **Pure L2 per tenant (for now)**: Hosts within a tenant communicate at Layer 2 over a single bridged VXLAN segment; there is no inter-tenant or L3 gateway routing yet.
6. **Unique names & ephemeral process-bound lifecycle**: All switch and host `name` values must be globally unique across Docker containers on the host, and the network lives for the duration of `main.py` until `Exit [y/n]?` triggers `shutdown()`.

## 7. C4 Safe Change Pipeline

`main.py --reconcile` uses `change_pipeline.py` instead of calling the legacy
bulk builder. It validates the intent once before creating the Docker/Netlink
interface, derives a canonical desired resource map, and compares it with a
fresh observation. The ordered plan covers labeled containers, dummy interfaces,
tenant bridges, veth links, VXLAN interfaces and FDB peers, and static routes.

The operator must approve each plan. Immediately before applying, the pipeline
observes the runtime again and rejects a stale plan. Each planned resource is
created, updated, or removed with Docker SDK and pyroute2 calls. An empty plan
causes no API calls. After applying, a new observation is compared with desired
state; missing or changed resources are reported. The CLI keeps the network
alive for another plan/apply/verify cycle, and removes containers only when the
operator exits.

Only resources labeled or aliased as managed by the C4 path are observed and
reconciled. The legacy `--static` builder remains available but its unlabeled
resources are not adopted by `--reconcile`. Runtime validation requires the
IETF YANG modules documented in [YANG/README.md](../YANG/README.md).

### FastAPI interface

`api.py` exposes plan creation, plan retrieval, explicit plan approval and
application, and runtime verification over HTTP. It calls the same
`ChangePipeline` as the CLI rather than exposing raw Docker or pyroute2
operations. FastAPI serves interactive documentation at `/docs` and an
OpenAPI document at `/openapi.json`; the generated schema is also checked in
at [openapi.json](openapi.json). The development server binds to localhost by
default and has no authentication, so it must not be exposed to an untrusted
network.
