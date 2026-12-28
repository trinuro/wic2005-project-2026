# C4 Implementation

The C4 pipeline turns validated intent into a reviewed plan, applies approved
changes through APIs, and checks the running network afterward. It can be run
from the CLI (`main.py --reconcile`) or through the FastAPI service in
`api.py`.

C4 reconciles **OpenFlow policy by default** and can still reconcile the
**static VXLAN topology** with `--static --reconcile` or
`--network-mode static`. Running `main.py` without a mode builds OpenFlow once,
without the plan/approve/apply/verify loop.

## 1. Entry point: `main()`

In [`main.py`](../main.py), `main()` selects the requested mode. With
`--reconcile`, it creates a `ChangePipeline` and runs the plan/approval/apply/
verify loop. Without `--static`, `--reconcile`, or `--verify`, it builds the
OpenFlow-managed network (`OpenFlowNetwork`). The separate `--verify` mode
validates intent only, while `--static` runs the legacy one-shot VXLAN builder.
See [cli.md](cli.md) for all CLI options.

For reconciliation, the CLI prints the plan before asking for approval. Saying
no leaves the network unchanged. After an approved apply, the CLI reports
whether runtime verification passed and can create another plan while the
network is still running.

## 2. Build desired state and plan

`ChangePipeline` in [`change_pipeline.py`](../change_pipeline.py) first calls
`read_config()` to validate the intent against the YANG model. Only after that
does it initialize the network API. OpenFlow mode uses
`OpenFlowNetwork.desired_snapshot()` to represent the normalized topology,
ACLs, managed containers, and expected ONOS flow hash. Static mode uses
`build_desired_state()` for containers, underlay interfaces and links, tenant
bridges, VXLAN interfaces, and routes.

`ChangePipeline.plan()` asks the selected network implementation for the
current runtime snapshot, then passes that and the desired snapshot to
`create_plan()`.
`create_plan()` compares resources by ID:

- desired but absent resources become **create** actions;
- actual but no longer desired resources become **delete** actions;
- resources that differ become **update** actions;
- identical resources produce no action.

The plan is ordered so prerequisites are created before dependent resources
and removed after them. `format_plan()` makes those actions readable for
review. If desired and actual state match, it prints `No changes`.

## 3. Apply only after approval

`ChangePipeline.apply()` does nothing unless the caller approves the plan. It
then observes the network again and recomputes the plan. If runtime changed
since preview, it raises `StalePlanError` rather than applying a plan based on
outdated information.

For a current approved plan, `apply_plan()` orders the operations and calls
the selected network's `apply_change()`. OpenFlow ACL-only updates synchronize
the compiled flow set through ONOS. Topology changes safely remove the existing
managed topology and rebuild it from the updated intent. Static updates use
Docker SDK and pyroute2.

## REST API

`api.py` exposes this workflow as HTTP endpoints. It defaults to OpenFlow and
supports `--network-mode static` for the VXLAN backend. FastAPI generates the
interactive API page at `/docs` and the OpenAPI schema at `/openapi.json`.
Clients can create and inspect a plan, explicitly approve it for application,
and request a verification. The API accepts a plan ID instead of accepting
arbitrary resource operations, so callers go through the same stale-plan and
approval checks as the CLI. Synchronous pipeline construction, network
operations, and cleanup run on one dedicated worker thread; this keeps
pyroute2's synchronous event loop outside FastAPI's asynchronous server loop
and serializes access to its network handle.

The development server binds to `127.0.0.1` by default. Every endpoint except
`GET /health` requires an API token:

- `admin` can create intents, create/apply plans, change ACLs, remove hosts,
  and read audit entries;
- `read` can call GET endpoints only.

The API also exposes `GET /auth/whoami` for the caller's role and allowed
endpoints. Tokens are stored as SHA-256 hashes, and every request is written to
an owner-only audit log. Do not expose the server to an untrusted network
without TLS and suitable authentication controls.

See [api.md](api.md) for full endpoint documentation and [evidence/c4/openapi.json](evidence/c4/openapi.json) for the checked-in OpenAPI schema.

### Using the API with curl

Start the OpenFlow API in a terminal and keep it running:

```bash
sudo .env/bin/python api.py --intent-file config/intent.yaml
```

Use `--network-mode static` to run the same workflow against the VXLAN backend.
Create the token file before starting:

```bash
.env/bin/python api.py --create-tokens
```

The command prints the admin and reader tokens once. Use them in requests:

```bash
ADMIN="Authorization: Bearer <admin-token>"
READER="Authorization: Bearer <reader-token>"
```

In another terminal, confirm it is up and ask it to build a plan:

```bash
curl -sS http://127.0.0.1:8000/health
curl -sS -H "$ADMIN" -X POST http://127.0.0.1:8000/plans
```

`POST /plans` returns a `plan_id`, a `no_changes` flag, and the proposed
resource changes. Review them before approving. Use that ID to retrieve the
same plan if needed:

```bash
curl -sS -H "$READER" http://127.0.0.1:8000/plans/PLAN_ID
```

Only after reviewing the plan, explicitly approve it:

```bash
curl -sS -H "$ADMIN" -X POST http://127.0.0.1:8000/plans/PLAN_ID/apply \
  -H 'Content-Type: application/json' \
  -d '{"approved": true}'
```

Replace `PLAN_ID` with the ID returned by `POST /plans`. The response lists
applied changes and includes a verification result. Check runtime state again
or request another plan to demonstrate idempotency:

```bash
curl -sS -H "$READER" http://127.0.0.1:8000/verification
curl -sS -H "$ADMIN" -X POST http://127.0.0.1:8000/plans
```

When nothing has changed, verification returns `"matches": true` and a new
plan returns `"no_changes": true` with an empty `changes` list. Approving and
applying that no-op plan applies zero changes.

### Creating intent versions and changing ACLs

Create a validated intent version without replacing `config/intent.yaml`:

```bash
curl -sS -H "$ADMIN" -X POST http://127.0.0.1:8000/intents \
  -H 'Content-Type: application/json' \
  -d '{"intent": {...}}'
```

Use the returned `intent_id` when creating a plan:

```bash
curl -sS -H "$ADMIN" -X POST \
  "http://127.0.0.1:8000/plans?intent_id=INTENT_ID"
```

To add or delete an ACL, use:

```bash
curl -sS -H "$ADMIN" -X POST http://127.0.0.1:8000/acls \
  -H 'Content-Type: application/json' \
  -d '{"name":"Block-PC1-to-PC2","src":"csnet-PC1","dst":"csnet-PC2","action":"block"}'

curl -sS -H "$ADMIN" -X DELETE \
  http://127.0.0.1:8000/acls/Block-PC1-to-PC2
```

Both operations validate the complete intent, save a new file in
`config/intents/`, activate that version, and return a plan. The original
`config/intent.yaml` remains unchanged.

### Removing a host

Use the tenant and host names to remove one host:

```bash
curl -sS -H "$ADMIN" -X DELETE \
  http://127.0.0.1:8000/tenants/csnet/hosts/csnet-PC1
```

The endpoint removes the host from the tenant, removes host-to-switch
connections that reference it, and removes ACL rules whose source or destination
is the host. It validates and saves a new intent version, activates it, and
returns a plan. Repeating the request is a no-op: `changed` is `false`, no new
intent file is created, and the returned plan has no changes.

### Reading running configuration

The following GET endpoints are available to `admin` and `read` tokens:

```text
GET /config
GET /config/underlay
GET /config/devices
GET /config/devices/{device}
GET /config/devices/{device}/interfaces
GET /config/devices/{device}/endpoints
GET /config/tenants
GET /config/tenants/{tenant}
GET /config/tenants/{tenant}/hosts
GET /config/tenants/{tenant}/hosts/{host}
GET /config/connections
GET /config/acls
```

These endpoints expose the selected backend's exported running configuration
without changing it. The full `GET /config` response is useful for clients that
need all values; the specific endpoints make common reads simpler.

## 4. Observe and verify runtime state

OpenFlow observation reads managed containers and app-owned ONOS flows.
Static observation inspects only resources owned by this pipeline:
containers have Teras labels and network interfaces have Teras aliases. This
ownership boundary avoids adopting or changing unrelated resources.

For each expected resource, the observer checks relevant runtime properties.
For a VXLAN interface, these include whether it is up, its interface type,
bridge attachment, VNI, local endpoint, underlay device, and peer forwarding
entries. If an existing resource fails a check, it is marked as drift in the
observed snapshot. If an expected resource is entirely missing, it stays
absent from the actual snapshot and the planner proposes creating it.

After applying, `ChangePipeline.verify()` calls `verify_network()`, which takes
a fresh observation and compares it with desired state. The CLI reports a
match or lists the resources that still differ.

## OpenFlow runtime export

The default OpenFlow build writes `config/running_config.txt` as YAML. It
includes controller details, switch management addresses and DPIDs, interface
names and MAC addresses, host interfaces and MAC addresses, and OpenFlow link
details. `verify_running_config()` validates this read-only state with
`ContentType.all`; the same data is rejected by intent validation because it
is platform-managed rather than operator-configured.

The OpenFlow runtime export is evidence for the OpenFlow implementation.
OpenFlow C4 observes app-owned ONOS flows and managed containers; static C4
separately compares VXLAN resources through Docker and pyroute2.

## Manual-drift demonstration

To show the observer detecting a hand-made change:

1. Start reconciliation, approve the initial plan, and wait at **Create another
   plan?**. Leave the CLI running so the network stays up.
2. In a second terminal, bring down one managed VXLAN interface in switch
   `S1`'s network namespace:

   ```bash
   PID=$(sudo docker inspect -f '{{.State.Pid}}' S1)
   sudo nsenter -t "$PID" -n ip link set vxl_csnetS1 down
   ```

3. Return to the CLI and answer **y** to create another plan. The observer
   should detect the down interface, and the plan should show an update for
   `vxlan:csnet:S1`.
4. Approve the update. The pipeline recreates the VXLAN interface from intent;
   verification should then report that runtime matches intent.

This briefly interrupts that tenant tunnel. After the demonstration, answer
**y** at the exit prompt to remove the emulated network.

The recorded live execution output is in
[`evidence/c4-evidence.md`](evidence/c4-evidence.md).
