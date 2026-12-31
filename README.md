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

First create your login file, then set your own `admin` and `reader` passwords in it:

```bash
cp config/api-accounts.yaml.example config/api-accounts.yaml
```

`config/api-accounts.yaml` is gitignored: never commit it. The API refuses to
start while a password is empty. Then start the API:

```bash
sudo .env/bin/python api.py --intent-file config/intent.yaml
```

Log in with your admin password to get a token that lasts one hour:

```bash
curl -sS -X POST http://127.0.0.1:8000/auth/login \
  -H 'Content-Type: application/json' \
  -d '{"username":"admin","password":"YOUR_ADMIN_PASSWORD"}'
```

Every endpoint except `/health` and `/auth/login` needs `Authorization: Bearer <token>`. The
`admin` token can do everything; the `reader` token can only read (GET). Every
request is recorded in `logs/audit.log`.

The API defaults to OpenFlow C4. Add `--network-mode static` to use the
static VXLAN backend.

By default it listens on `127.0.0.1:8000` (interactive Swagger UI at <http://127.0.0.1:8000/docs> and OpenAPI schema at <http://127.0.0.1:8000/openapi.json>).

Typical workflow from another terminal:

```bash
ADMIN='<access_token from the admin login>'; READER='<access_token from the reader login>'
curl -sS -X POST http://127.0.0.1:8000/plans -H "Authorization: Bearer $ADMIN"
curl -sS -X POST http://127.0.0.1:8000/plans/PLAN_ID/apply \
  -H "Authorization: Bearer $ADMIN" \
  -H 'Content-Type: application/json' \
  -d '{"approved": true}'
curl -sS http://127.0.0.1:8000/verification -H "Authorization: Bearer $READER"
```

For full endpoint specifications, status codes, options, and examples, see [docs/api.md](docs/api.md).

The live API runs a canary alongside the managed network and reports per-host
health and alerts. See the [curveball implementation](docs/evidence/curveball/curveball-implementation.md).

---

## WIC2005 Project Purpose

### Address used
We used JL's matric number, thus the network prefix is 10.16.0.0/24 and fd00:2616::3/64

### Agreement
| Area | Agreement & Protocol |
| :--- | :--- |
| **Meeting Schedule** | Held **as needed** rather than on a fixed schedule (eg when issues arise). |
| **Primary Communication** | **WhatsApp** group chat for day-to-day updates, quick queries, and initial discussions. |
| **Dispute Resolution (Step 1)** | Open discussion in the WhatsApp group to share perspectives and seek alignment. |
| **Dispute Resolution (Step 2)** | Schedule a direct meeting (in-person or video call) if text discussion does not resolve the issue. |
| **Final Resolution** | Team consensus; if tied, decide via majority vote. |

### Task Distribution

| Person | Area in charge |
| :--- | :--- |
| ZJ | C1 and C2 |
| JL | C3 and C5 |
| LC | C4 |
| KY | C6 |

### AI Use
Level 3 (Open)
In accordance with the project guidelines, our team used Generative AI tools to assist with development, ideation, and drafting documentation. All AI-generated outputs were critically reviewed, verified, and edited by the team. All final design, implementation, and editorial decisions remain entirely our own.

| Tool | Purpose / What it did |
| :--- | :--- |
| **GitHub Copilot** | Assisted with code generation, syntax suggestions, and boilerplate implementation. |
| **Google Gemini** | Used for brainstorming ideas, exploring alternative approaches, and drafting sections of the report. |
| **Anthropic Claude** | Used for bouncing ideas, structuring arguments, and refining text during report generation. |

---

## Documentation

- **Interfaces**
  - [CLI Guide (`main.py`)](docs/cli.md)
  - [REST API Guide (`api.py`)](docs/api.md)
  - [Intent Configuration & YANG Validation](docs/intent-config.md)
- **Architecture & Subsystems**
  - [System Design & Architecture](docs/system-design.md)
  - [C4 Safe Change Pipeline](docs/evidence/c4/c4-implementation.md)
  - [OpenFlow SDN Architecture & Flow Table Guide](docs/openflow.md)
  - [One-Page Design Overview](docs/index.html)
- **Reference & Evidence**
  - [OpenAPI Schema Snapshot](docs/evidence/openapi.json)
  - [Curveball Implementation](docs/evidence/curveball/curveball-implementation.md)
  - [YANG Module Setup](YANG/README.md)
  - [Architecture Decision Records](docs/adr/)
