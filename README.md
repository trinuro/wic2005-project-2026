# Programmable Network (Docker + VXLAN)

A programmable virtual network builder using **Docker** containers for switches and hosts, **Linux networking** (`veth`, `bridge`, `dummy`, static routes) for the underlay, and **VXLAN** for multi-tenant Layer-2 overlay isolation.

- **Underlay**: `alpine:latest` containers (`network="none"`) wired together with Linux `veth` pairs and loopback (`dummy`) interfaces to provide IP connectivity between switches.
- **Overlay**: Per-tenant Linux bridges (`br_<tenant>_<switch>`) and VXLAN tunnels (`vxl_<tenant><switch>`) that isolate tenant traffic by VNI, allowing independent tenants to reuse overlapping IP subnets.

For architecture details, the provisioning pipeline, addressing math, and verified design assumptions, see [docs/system-design.md](docs/system-design.md).

---

## Prerequisites & Installation

- Linux host with kernel VXLAN, bridge, dummy, and `veth` support
- Docker daemon running with `alpine:latest` available
- Python 3.13+ and root/`sudo` privileges (required for Docker API and cross-namespace Netlink configuration)

Install Python dependencies into a virtual environment:

```bash
python3 -m venv .env
source .env/bin/activate
pip install -r requirements.txt
```

---

## Configuration (`intent.yaml`)

Network topologies are defined declaratively in `config/intent.yaml`.

> **Important:** `config/intent.yaml` is **gitignored** (via `config/.gitignore`). The tracked file `config/intent.yaml.example` is **only an example template**—copy it to `config/intent.yaml` and customize it for your environment:
>
> ```bash
> cp config/intent.yaml.example config/intent.yaml
> ```

### Structure of `intent.yaml`

1. **`underlay`**: Defines the switch fabric and the IPv4/IPv6 CIDR pools used to automatically assign switch loopbacks and switch-to-switch point-to-point links.
   ```yaml
   underlay:
     ipv4_address: 10.0.0.0/8
     ipv6_address: "2001:2616::/48"
     devices:
       - name: S1
         type: bridge
       - name: S2
         type: bridge
       - name: S3
         type: bridge
   ```
   - `devices`: Underlay switches (`type: bridge` or `type: switch`).

2. **`tenants`**: Defines isolated virtual networks, each identified by a unique VXLAN Network Identifier (`vni`) and a list of host containers with static IPv4/IPv6 CIDR addresses.
   ```yaml
   tenants:
     - name: csnet
       vni: 100
       ipv4_address: 10.16.0.0/24
       ipv6_address: "fd00:2616::/64"
       hosts:
         - name: csnet-PC1
           ipv4_address: 10.16.0.1/24
           ipv6_address: "fd00:2616::1/64"
   ```
   - Multiple tenants can safely use overlapping IP ranges (e.g., `10.16.0.0/24`) because each tenant is isolated by its `vni` and per-tenant switch bridge.

3. **`connections`**: Defines physical/virtual cabling between nodes.
   ```yaml
   connections:
     host-to-switch:
       - [csnet-PC1, S1]
       - [csnet-PC2, S2]
     switch-to-switch:
       - [S1, S2]
       - [S1, S3]
       - [S3, S2]
   ```
   - `host-to-switch`: Attaches each host to **exactly one** switch.
   - `switch-to-switch`: Interconnects switches. Static mode currently requires a **full mesh** between all switches.

4. **`acls`** *(Planned)*:
   ```yaml
   acls:
     - src: csnet-PC1
       dst: csnet-PC3
       action: block
   ```
   - Parsed from the intent file as a placeholder for future traffic-filtering support; ACL enforcement is not yet implemented.

---

## How `main.py` Works

`main.py` is the CLI lifecycle controller for the virtual network:

1. **Load & Validate**: Reads the YAML intent file and runs topology checks (`config_verification.py`).
2. **Build (`--static`)**: Calls `Network.build_static()` to create containers, configure underlay loopbacks and `veth` links, attach tenant bridges and VXLAN tunnels, install static underlay routes, and write the resolved state to `config/running_config.txt`.
   > **Note:** `config/running_config.txt` is **gitignored** (via `config/.gitignore`) and is regenerated on every run with that session's allocated IPs, link mappings, and container objects.
3. **Hold & Wait**: Prompts `Exit [y/n]?` while the network remains live for testing.
4. **Teardown**: When `y` or `yes` is entered (or on exit in the `finally` block), `network.shutdown()` stops and removes all created containers.

### Usage

Run with elevated privileges (or via the virtual environment's Python binary):

```bash
sudo .env/bin/python main.py --static
```

| Flag | Description | Default |
| --- | --- | --- |
| `--static` | Builds the static full-mesh network (if omitted, nothing is built). | `False` |
| `-f`, `--intent-file` | Path to the YAML intent file. | `config/intent.yaml` |
| `--underlay` | Underlay IP family (`ipv4` or `ipv6`) for VXLAN VTEP bindings. | `ipv4` |

Example using an IPv6 underlay and explicit intent file path:

```bash
sudo .env/bin/python main.py --static -f config/intent.yaml --underlay ipv6
```

### Verifying Connectivity

While `main.py` is waiting at `Exit [y/n]?`, verify tenant connectivity from another terminal:

```bash
docker exec -it csnet-PC1 ping -c 2 10.16.0.2
```

Hosts in the same tenant (e.g., `csnet-PC1` and `csnet-PC2`) can reach each other across switches, while hosts in different tenants (e.g., `grab-PC2`, even with the same `10.16.0.2` IP) remain isolated.

---

## Documentation

- [System Design, Architecture & Verified Assumptions](docs/system-design.md)
