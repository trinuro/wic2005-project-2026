# Intent Configuration & YANG Validation

Network topologies and policies are declared in YAML (by default `config/intent.yaml`) and validated against [`YANG/teras.yang`](../YANG/teras.yang) via Yangson (`config_verification.py`) before any network operation runs.

> **Note:** `config/intent.yaml` is gitignored (via `config/.gitignore`). Copy the tracked example file to get started:
>
> ```bash
> cp config/intent.yaml.example config/intent.yaml
> ```

---

## YANG Validation Prerequisites

`config_verification.py` loads `YANG/teras-library.json` and requires the imported IETF YANG modules (`ietf-inet-types@2013-07-15.yang` and `ietf-yang-types@2013-07-15.yang`) under `<venv>/share/yang/modules/ietf` (default `.env/share/yang/modules/ietf`).

See [YANG/README.md](../YANG/README.md) for the exact download commands. If Yangson or the IETF modules are missing, validation fails closed and neither `main.py` nor `api.py` touches Docker or Netlink.

You can validate your intent file offline at any time with:

```bash
.env/bin/python main.py --verify -f config/intent.yaml
```

---

## YAML Schema Reference

Top-level keys **must** use the `teras:` module prefix required by Yangson (`teras:underlay`, `teras:tenants`, `teras:connections`, `teras:acls`, `teras:flood-protection`).

### 1. `teras:underlay`

Defines the switch fabric and IPv4/IPv6 CIDR pools used to allocate switch loopbacks, point-to-point links, and (in OpenFlow mode) the management/control subnet.

```yaml
teras:underlay:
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

- `ipv4_address`, `ipv6_address`: Valid `inet:ip-prefix` CIDRs. Static/C4 VXLAN addressing expects IPv4 prefix `<= 25` and IPv6 prefix `<= 64`.
- `devices`: List keyed by `name`.
  - `name`: String, 1–4 characters (kept short so derived Linux interface names stay within the 15-byte `IFNAMSIZ` limit).
  - `type`: `teras.yang` allows `bridge` or `controller`; use `bridge` for switch nodes (`Network` and `OpenFlowNetwork` check for `bridge` / `switch`).

### 2. `teras:tenants`

Defines isolated Layer-2 virtual networks, each identified by a unique VXLAN Network Identifier (`vni`) and a list of host containers.

```yaml
teras:tenants:
  - name: csnet
    vni: 100
    ipv4_address: 10.16.0.0/24
    ipv6_address: "fd00:2616::/64"
    hosts:
      - name: csnet-PC1
        ipv4_address: 10.16.0.1/24
        ipv6_address: "fd00:2616::1/64"
      - name: csnet-PC2
        ipv4_address: 10.16.0.2/24
        ipv6_address: "fd00:2616::2/64"
```

- `name`: String, 1–10 characters.
- `vni`: Integer `1..16777215`.
- `hosts`: List keyed by `name` (1–10 characters), each with CIDR `ipv4_address` and `ipv6_address`.
- Multiple tenants can safely reuse identical IP ranges (for example, `10.16.0.0/24`) because tenant traffic is isolated per VNI/bridge (static/C4) or per tenant host MAC/port graph (OpenFlow).

### 3. `teras:connections`

Defines links between nodes as `{src, dst}` mappings referencing device/host names via YANG `leafref`.

```yaml
teras:connections:
  host-to-switch:
    - src: csnet-PC1
      dst: S1
    - src: csnet-PC2
      dst: S2
  switch-to-switch:
    - src: S1
      dst: S2
    - src: S1
      dst: S3
    - src: S3
      dst: S2
```

- `host-to-switch`: Attaches each host to **one** switch.
- `switch-to-switch`: Interconnects switches.
  - `--static` and `--reconcile` require a **full mesh** between switches because static routes look up direct switch-to-switch links.
  - Default OpenFlow mode (`main.py`) allows arbitrary connected topologies (each switch needs at least one inter-switch link when there are multiple switches).

### 4. `teras:acls`

Defines host-to-host traffic filtering rules.

```yaml
teras:acls:
  - name: Block-PC1-to-PC3
    src: csnet-PC1
    dst: csnet-PC3
    action: block
  - name: Block-PC1-PC2-SSH
    src: csnet-PC1
    dst: csnet-PC2
    action: block
    protocol: tcp
    src-port: any
    dst-port: 22
```

- `name`: Unique rule identifier.
- `src`, `dst`: Source and destination host names.
- `action`: `block` or `allow` (default forwarding permits same-tenant traffic; `block` enforces drops).
- `protocol` *(optional, default `any`)*: `tcp`, `udp`, or `any`. Must be `tcp` or `udp` when `src-port` or `dst-port` is a port number.
- `src-port`, `dst-port` *(optional, default `any`)*: TCP/UDP port number (`1..65535`) or `any`.
- **Uniqueness constraint**: `teras.yang` enforces `unique "src dst action protocol src-port dst-port"`.
- **Enforcement**:
  - In `--static` mode, [`acl_enforce.py`](../acl_enforce.py) installs `nftables` (`table bridge acl_enforce`) drop rules anchored to the source host's switch port (`iifname`) for IPv4/IPv6 destinations and optional L4 protocol/ports.
  - In OpenFlow mode, [`openflow.py`](../openflow.py) compiles `block` entries into priority `45000` OpenFlow 1.3 drop flows on the source host's ingress switch.

### 5. `teras:flood-protection` (optional, always on)

Temporarily blocks a host that sends too many new requests (ping, TCP SYN or UDP, on any port). It is **always on**: leave the section out to use the defaults below, or set your own limits. There is no setting to turn it off.

```yaml
teras:flood-protection:
  packets-per-second: 1000
  burst: 100
  sustained-seconds: 2
  block-seconds: 60
```

- `packets-per-second` (default `1000`): how many new requests per second a host may keep sending.
- `burst` (default `100`): extra requests forgiven in a short spike. It must be at least `1`, because nftables rejects `0`.
- `sustained-seconds` (default `2`, range `1..60`): excess must continue for
  this long before the host is blocked. A one-second gap without excess resets
  the window; short excess is forwarded rather than dropped.
- `block-seconds` (default `60`, range `5..3600`): how long the host loses all its traffic.
- **Enforcement**: [`flood_guard.py`](../flood_guard.py) installs `nftables`
  rules in static and OpenFlow mode, including reconciliation and `api.py`.
  Settings-only changes are applied through `flood-protection:current` without
  rebuilding the topology.
