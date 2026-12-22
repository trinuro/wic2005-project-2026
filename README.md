# Teras Hub — Programmable Network

A programmable virtual network builder for multi-tenant Layer-2 topologies on Linux using **Docker** containers, **YANG/Yangson** intent validation, **OpenFlow (OVS + ONOS)** or **VXLAN** overlays, and **per-host ACL enforcement**.

---

## Prerequisites & Installation

- Linux host with Docker daemon running (`alpine:latest` available; OpenFlow mode also builds `teras-ovs-switch:latest` and uses `onosproject/onos:latest`)
- Kernel support for `veth`, `bridge`, `dummy`, and `vxlan` (plus `nft` on the host for static-mode ACLs)
- Python 3.12+ with root/`sudo` privileges for Docker and cross-namespace Netlink configuration

1. Create a virtual environment and install dependencies:

   ```bash
   python3 -m venv .env
   source .env/bin/activate
   pip install -r requirements.txt
   ```

2. Install the required IETF YANG modules under `.env/share/yang/modules/ietf` (see [YANG/README.md](YANG/README.md) for the exact download commands; validation fails closed if missing).

3. Create your local intent file from the tracked example template:

   ```bash
   cp config/intent.yaml.example config/intent.yaml
   ```

   For the full YAML schema and YANG constraints, see [docs/intent-config.md](docs/intent-config.md).

---

## Using the Tool

Teras Hub provides two first-class interfaces that share the same YANG-validated intent configuration (`config/intent.yaml`):

### 1. CLI (`main.py`)

Use [`main.py`](main.py) for interactive lifecycle management across all network modes:

```bash
# Default: OpenFlow-managed OVS switches + ONOS controller
sudo .env/bin/python main.py -f config/intent.yaml

# C4 OpenFlow policy pipeline (preview -> approve -> apply -> verify)
sudo .env/bin/python main.py --reconcile -f config/intent.yaml

# C4 static VXLAN pipeline
sudo .env/bin/python main.py --reconcile --static -f config/intent.yaml

# Legacy static full-mesh VXLAN network + nftables ACLs
sudo .env/bin/python main.py --static -f config/intent.yaml

# Validate intent only (no Docker or Netlink changes)
.env/bin/python main.py --verify -f config/intent.yaml
```

While running, verify tenant isolation or ACLs from another terminal:

```bash
docker exec -it csnet-PC1 ping -c 2 10.16.0.2
```

For all flags, modes, and workflows, see [docs/cli.md](docs/cli.md).

### 2. REST API (`api.py`)

Use [`api.py`](api.py) to drive the safe C4 change pipeline (`ChangePipeline`) over HTTP for scripts and automation:

```bash
# Once: create the admin and read-only tokens (printed once, only hashes are saved)
.env/bin/python api.py --create-tokens

sudo .env/bin/python api.py --intent-file config/intent.yaml
```

Every endpoint except `/health` needs `Authorization: Bearer <token>`. The
`admin` token can do everything; the `reader` token can only read (GET). Every
request is recorded in `logs/audit.log`.

The API defaults to OpenFlow C4. Add `--network-mode static` to use the
static VXLAN backend.

By default it listens on `127.0.0.1:8000` (interactive Swagger UI at <http://127.0.0.1:8000/docs> and OpenAPI schema at <http://127.0.0.1:8000/openapi.json>).

Typical workflow from another terminal:

```bash
ADMIN='<admin token>'; READER='<reader token>'
curl -sS -X POST http://127.0.0.1:8000/plans -H "Authorization: Bearer $ADMIN"
curl -sS -X POST http://127.0.0.1:8000/plans/PLAN_ID/apply \
  -H "Authorization: Bearer $ADMIN" \
  -H 'Content-Type: application/json' \
  -d '{"approved": true}'
curl -sS http://127.0.0.1:8000/verification -H "Authorization: Bearer $READER"
```

For full endpoint specifications, status codes, options, and examples, see [docs/api.md](docs/api.md).

---

## Documentation

- **Interfaces**
  - [CLI Guide (`main.py`)](docs/cli.md)
  - [REST API Guide (`api.py`)](docs/api.md)
  - [Intent Configuration & YANG Validation](docs/intent-config.md)
- **Architecture & Subsystems**
  - [System Design & Architecture](docs/system-design.md)
  - [C4 Safe Change Pipeline](docs/c4-implementation.md)
  - [OpenFlow SDN Architecture & Flow Table Guide](docs/openflow.md)
  - [One-Page Design Overview](docs/index.html)
- **Reference & Evidence**
  - [OpenAPI Schema Snapshot](docs/evidence/openapi.json)
  - [YANG Module Setup](YANG/README.md)
  - [Architecture Decision Records](docs/adr/)
