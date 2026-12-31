# CLI Guide (`main.py`)

[`main.py`](../main.py) is the command-line lifecycle controller for Teras Hub. It validates `config/intent.yaml` against the YANG model (`YANG/teras.yang`), builds or reconciles the virtual network, keeps it running for inspection and connectivity testing, and tears down all managed containers when you exit.

For automated HTTP workflows, see the [REST API Guide (`api.py`)](api.md).

---

## Command-Line Flags

| Flag | Description | Default |
| --- | --- | --- |
| `--static` | Select the legacy static full-mesh VXLAN network. With `--reconcile`, run C4 against that backend; without it, run a one-shot static build. | `False` |
| `--reconcile` | Preview, approve, apply, and verify an incremental C4 change plan (`ChangePipeline`). | `False` |
| `-f`, `--intent-file` | Path to the YAML intent file. | `config/intent.yaml` |
| `--venv` | Path to the Python virtual environment containing `share/yang/modules/ietf`. | `.env` |
| `--underlay` | Underlay IP family (`ipv4` or `ipv6`) for VXLAN VTEP bindings in `--static` and `--reconcile` modes. | `ipv4` |
| `--verify` | Validate the intent file with `read_config()` without initializing Docker or Netlink APIs. | `False` |

If neither `--static` nor `--reconcile` (nor `--verify`) is passed, `main.py` defaults to building the **OpenFlow-managed network** via `OpenFlowNetwork.build_openflow()`. Using `--reconcile` without `--static` reconciles OpenFlow policy; using both flags reconciles the static VXLAN backend.

---

## Operating Modes

### 1. OpenFlow Mode (Default)

Builds Alpine + Open vSwitch (`br0`) switch containers controlled by an ONOS container (`teras-onos`), discovers switch links via LLDP/BDDP, installs tenant-isolated forwarding and ACL drop rules over OpenFlow 1.3, and writes `config/running_config.txt`.

```bash
sudo .env/bin/python main.py -f config/intent.yaml
```

- Uses `OpenFlowNetwork` ([`openflow_network.py`](../openflow_network.py)) and `ONOSController` ([`openflow.py`](../openflow.py)).
- Builds `teras-ovs-switch:latest` on first run if absent and starts `onosproject/onos:latest` on a dual-stack Docker management network (`teras-of-mgmt`) carved from `teras:underlay`.
- Requires every switch to have at least one `switch-to-switch` link when multiple switches are defined (full mesh is **not** required).
- Prompts `Exit [y/n]?` when ready; entering `y` or `yes` removes the switch, host, and controller containers as well as `teras-of-mgmt`.

See [OpenFlow Architecture & Flow Table Guide](openflow.md) for plane separation, flow priorities, and verification commands.

### 2. Incremental Reconciliation Mode (`--reconcile`)

Runs the C4 safe change pipeline ([`change_pipeline.py`](../change_pipeline.py)) in an interactive plan/approve/apply/verify loop:

```bash
sudo .env/bin/python main.py --reconcile -f config/intent.yaml --underlay ipv4
```

This is the OpenFlow C4 mode. For static VXLAN C4 reconciliation, add
`--static`:

```bash
sudo .env/bin/python main.py --reconcile --static -f config/intent.yaml
```

Execution sequence:

1. **Validate intent**: Calls `read_config()` before initializing Docker or Netlink handles.
2. **Plan**: Compares derived desired state against live `OpenFlowNetwork.observe_state()` (or `Network.observe_state()` with `--static`) and prints the dependency-ordered actions (`CREATE`, `UPDATE`, `DELETE`, or `No changes`).
3. **Approve**: Prompts `Apply this plan? [y/N]`. Answering anything other than `y`/`yes` skips `apply()`.
4. **Stale-plan check & Apply**: Re-observes runtime immediately before applying; if live state drifted since preview, raises `StalePlanError`, refuses to apply, and prompts to create a fresh plan. OpenFlow policy changes are synchronized through ONOS; static changes use Docker SDK and `pyroute2`.
5. **Verify**: Captures a fresh observation and prints whether runtime state matches intent (or lists per-resource differences).
6. **Repeat or Hold**: Prompts `Create another plan? [y/N]`. Saying no drops into `Exit [y/n]?` while the network stays live.

Notes:
- OpenFlow C4 observes managed containers, the app-owned ONOS flow set, and runtime topology/policy. Static C4 observes containers labeled `teras.managed=true` and interfaces with `teras-managed:` aliases.
- See [C4 Implementation](evidence/c4/c4-implementation.md) for the workflow and [C4 evidence](evidence/c4/c4-evidence.md) for live drift-repair examples.

### 3. Static Full-Mesh VXLAN Mode (`--static`)

Builds the one-shot VXLAN overlay network (`Network.build_static()` in [`network.py`](../network.py)):

```bash
sudo .env/bin/python main.py --static -f config/intent.yaml --underlay ipv4
```

To use IPv6 VXLAN VTEP endpoints instead:

```bash
sudo .env/bin/python main.py --static -f config/intent.yaml --underlay ipv6
```

What it builds:
1. Creates switch and host `alpine:latest` containers (`network="none"`).
2. Creates `<switch>-d0` dummy loopbacks, per-tenant bridges (`br_<tenant>_<switch>`), `switch-to-switch` and `host-to-switch` `veth` pairs, VXLAN tunnels (`vxl_<tenant><switch>`, UDP port `4789`), and static `/32` & `/128` switch routes.
3. Enforces `teras:acls` `block` rules via [`acl_enforce.py`](../acl_enforce.py) using `nftables` (`table bridge acl_enforce`) anchored to each source host's switch port (`iifname`).
4. Writes the resolved runtime dictionary to `config/running_config.txt` (gitignored).
5. Holds at `Exit [y/n]?` until `y`/`yes`, then stops and removes the containers created in that run.

### 4. Intent Validation Mode (`--verify`)

Validates the YAML file against `YANG/teras.yang` without requiring Docker, Netlink, or `sudo` (assuming the virtual environment and IETF YANG modules are readable):

```bash
.env/bin/python main.py --verify -f config/intent.yaml
```

Exits `0` with `[+] Intent is valid.` on success, or prints the validation error and exits `1`.

---

## Verifying Connectivity While Running

While `main.py` is waiting at `Exit [y/n]?` (or `Create another plan?`), run checks from a second terminal:

```bash
# Same-tenant connectivity (should succeed)
docker exec -it csnet-PC1 ping -c 2 10.16.0.2

# Cross-tenant isolation (grab-PC2 shares 10.16.0.2 in a different tenant)
docker exec -it csnet-PC1 ping -c 2 10.16.0.2
docker exec -it grab-PC1 ping -c 2 10.16.0.2

# ACL-blocked pair from intent.yaml.example (csnet-PC1 -> csnet-PC3 should drop)
docker exec -it csnet-PC1 ping -c 2 10.16.0.3
```

---

## Testing Flood Protection

Flood protection is on by default (see `teras:flood-protection` in [intent-config.md](intent-config.md)). It works in OpenFlow and `--static` mode. `hping3` must be installed on the Linux host. Only run it against your own emulated network.

```bash
PID=$(sudo docker inspect -f '{{.State.Pid}}' csnet-PC1)
sudo nsenter -t "$PID" -n timeout 3 hping3 --icmp --flood 10.16.0.2

sudo docker exec csnet-PC1 ping -c 2 10.16.0.2   # blocked for 60 seconds
sudo docker exec grab-PC1 ping -c 2 10.16.0.2    # same IP, other tenant: still works
```

The `main.py` terminal prints `[C6] ... BLOCKED`, then `[C6] ... UNBLOCKED` when the block ends.

---

## Related Standalone Utility: C5 VXLAN Monitor

[`monitoring.py`](../monitoring.py) provides an optional standalone CLI that builds a static network and continuously samples VXLAN port flags/counters, automatically bringing down interfaces back up up to 2 times (`MAX_ATTEMPTS = 2`):

```bash
sudo .env/bin/python monitoring.py -f config/intent.yaml --underlay ipv4
```
