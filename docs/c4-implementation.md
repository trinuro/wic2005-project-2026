# C4 Implementation

The C4 pipeline turns validated intent into a reviewed plan, applies approved
changes through APIs, and checks the running network afterward. It can be run
from the CLI (`main.py --reconcile`) or through the FastAPI service in
`api.py`.

C4 currently reconciles the **static VXLAN topology**. Running `main.py`
without a mode now builds the separate **OpenFlow topology** through
`OpenFlowNetwork`; the OpenFlow implementation does not use C4's
`ChangePipeline` or API endpoints.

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
does it initialize the network API. `build_desired_state()` converts the
validated intent into a normalized resource map. Resources include containers,
underlay interfaces and links, tenant bridges, VXLAN interfaces, and routes.
The same intent remains valid after the YANG model added read-only OpenFlow
state because those fields are rejected in intent and accepted only in a
running configuration.

`ChangePipeline.plan()` asks `Network.observe_state()` for the current runtime
snapshot, then passes that and the desired snapshot to `create_plan()`.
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
`Network.apply_change()` for each resource. This uses the Docker SDK and
pyroute2 APIs rather than manual network commands. An **update** is applied as
a delete followed by a create from the desired specification. For example, an
updated VXLAN interface is recreated with its intended VNI, local endpoint,
bridge attachment, and peer forwarding entries.

## REST API

`api.py` exposes this workflow as HTTP endpoints. FastAPI generates the
interactive API page at `/docs` and the OpenAPI schema at `/openapi.json`.
Clients can create and inspect a plan, explicitly approve it for application,
and request a verification. The API accepts a plan ID instead of accepting
arbitrary resource operations, so callers go through the same stale-plan and
approval checks as the CLI. Synchronous pipeline construction, network
operations, and cleanup run on one dedicated worker thread; this keeps
pyroute2's synchronous event loop outside FastAPI's asynchronous server loop
and serializes access to its network handle. The API controls the static VXLAN
network, not the default OpenFlow network.

The development server binds to `127.0.0.1` by default and has no
authentication. Do not expose it to other machines or an untrusted network
without adding authentication and authorization.

See [api.md](api.md) for full endpoint documentation and [evidence/openapi.json](evidence/openapi.json) for the checked-in OpenAPI schema.

### Using the API with curl

Start the API in a terminal and keep it running:

```bash
sudo .env/bin/python api.py --intent-file config/intent.yaml
```

In another terminal, confirm it is up and ask it to build a plan:

```bash
curl -sS http://127.0.0.1:8000/health
curl -sS -X POST http://127.0.0.1:8000/plans
```

`POST /plans` returns a `plan_id`, a `no_changes` flag, and the proposed
resource changes. Review them before approving. Use that ID to retrieve the
same plan if needed:

```bash
curl -sS http://127.0.0.1:8000/plans/PLAN_ID
```

Only after reviewing the plan, explicitly approve it:

```bash
curl -sS -X POST http://127.0.0.1:8000/plans/PLAN_ID/apply \
  -H 'Content-Type: application/json' \
  -d '{"approved": true}'
```

Replace `PLAN_ID` with the ID returned by `POST /plans`. The response lists
applied changes and includes a verification result. Check runtime state again
or request another plan to demonstrate idempotency:

```bash
curl -sS http://127.0.0.1:8000/verification
curl -sS -X POST http://127.0.0.1:8000/plans
```

When nothing has changed, verification returns `"matches": true` and a new
plan returns `"no_changes": true` with an empty `changes` list. Approving and
applying that no-op plan applies zero changes.

## 4. Observe and verify runtime state

`Network.observe_state()` inspects only resources owned by this pipeline:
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

The OpenFlow runtime export is evidence for the OpenFlow implementation. C4
verification remains a separate live-state comparison for the static VXLAN
resources it manages.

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
