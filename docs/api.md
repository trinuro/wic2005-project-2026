# REST API Guide (`api.py`)

[`api.py`](../api.py) exposes the safe C4 network change pipeline (`ChangePipeline`) over HTTP using FastAPI and Uvicorn. It gives scripts, CI tools, and external clients the same guarantees as `main.py --reconcile`:

- Intent is validated against the YANG model (`YANG/teras.yang`) before serving requests.
- Changes must be previewed as a plan and explicitly approved (`{"approved": true}`).
- Stale plans are rejected with `409 Conflict` if runtime state changed between planning and applying.
- Runtime state is re-verified against intent after applying changes.
- It does **not** expose raw Docker or `pyroute2` operations.

For interactive terminal usage, see the [CLI Guide (`main.py`)](cli.md).

---

## Starting the Server

Run `api.py` with privileges sufficient for Docker and cross-namespace Netlink operations:

```bash
sudo .env/bin/python api.py --intent-file config/intent.yaml
```

### Server Options

| Flag | Description | Default |
| --- | --- | --- |
| `--intent-file` | Path to the YAML intent file. | `config/intent.yaml` |
| `--venv` | Path to the Python virtual environment containing `share/yang/modules/ietf`. | `.env` |
| `--host` | Bind address for Uvicorn. | `127.0.0.1` |
| `--port` | TCP port to listen on. | `8000` |
| `--underlay` | Underlay IP family (`ipv4` or `ipv6`) for VXLAN VTEP bindings. | `ipv4` |

`api.py` also exposes a module-level ASGI `app` created via `create_app()` with default arguments (`config/intent.yaml`, `.env`, `ipv4_underlay=True`).

### Lifecycle, Concurrency & Security

- **Startup & Shutdown**: During FastAPI lifespan startup, the server initializes `ChangePipeline` (validating intent and building the desired snapshot). When the server stops (`Ctrl+C` / `SIGTERM`), lifespan cleanup calls `pipeline.network.shutdown()` to stop and remove all managed containers.
- **Thread Safety**: All synchronous Docker/`pyroute2` calls run on a dedicated single-worker `ThreadPoolExecutor` serialized behind an `asyncio.Lock` so `pyroute2` never blocks FastAPI's event loop.
- **Security**: The API binds to `127.0.0.1` by default and has **no built-in authentication or authorization**. Do not bind it to a public or untrusted interface (`0.0.0.0`) without placing authentication/TLS in front of it.

---

## Interactive Docs & OpenAPI Schema

When the server is running:

- **Swagger UI**: <http://127.0.0.1:8000/docs>
- **OpenAPI 3.1 JSON**: <http://127.0.0.1:8000/openapi.json>

A generated snapshot of the OpenAPI specification (`Teras Hub Network Change API`, v`1.0.0`) is tracked at [evidence/openapi.json](evidence/openapi.json).

---

## Endpoints

### `GET /health`

Check whether the API service is running.

- **200 OK**: `{"status": "ok"}`

### `POST /plans`

Observe current runtime state, diff it against the validated desired state, store the resulting plan under a generated UUID, and return it.

- **201 Created** (`PlanResponse`):
  ```json
  {
    "plan_id": "2bd04c86-c4e5-4d3d-939b-91ea9db75a26",
    "no_changes": false,
    "changes": [
      {
        "action": "create",
        "resource": "container:S1",
        "before": null,
        "after": {"kind": "bridge", "name": "S1"}
      }
    ]
  }
  ```

### `GET /plans/{plan_id}`

Retrieve a previously created, unapplied plan.

- **200 OK**: `PlanResponse`
- **404 Not Found**: `{"detail": "Plan not found"}`

### `POST /plans/{plan_id}/apply`

Apply a previously generated plan, **only** if explicitly approved, and return the applied changes along with a fresh verification result. Once applied (or rejected as stale), the stored `plan_id` is removed so it cannot be replayed.

- **Request Body** (`ApplyRequest`):
  ```json
  {"approved": true}
  ```
- **Responses**:
  - **200 OK** (`ApplyResponse`):
    ```json
    {
      "plan_id": "2bd04c86-c4e5-4d3d-939b-91ea9db75a26",
      "applied": [...],
      "verification": {
        "matches": true,
        "differences": []
      }
    }
    ```
  - **403 Forbidden**: `{"detail": "Plan was not approved"}` when `approved` is `false` (the plan remains stored and unapplied).
  - **404 Not Found**: `{"detail": "Plan not found"}` when `plan_id` does not exist or was already applied.
  - **409 Conflict**: Runtime state changed between `POST /plans` and `POST /plans/{plan_id}/apply` (`StalePlanError`). The stale plan is discarded; generate a new plan with `POST /plans`.

### `GET /verification`

Observe current runtime state and compare it against desired intent.

- **200 OK** (`VerificationResponse`):
  ```json
  {
    "matches": false,
    "differences": [
      {
        "resource": "vxlan:csnet:S1",
        "expected": {"...": "..."},
        "actual": {"...": "..."}
      }
    ]
  }
  ```

---

## End-to-End `curl` Walkthrough

Start the server in Terminal 1:

```bash
sudo .env/bin/python api.py --intent-file config/intent.yaml
```

Run the plan/approve/apply/verify cycle in Terminal 2:

```bash
# 1. Health check
curl -sS http://127.0.0.1:8000/health

# 2. Generate a plan and capture plan_id
PLAN_ID=$(curl -sS -X POST http://127.0.0.1:8000/plans | python3 -c "import sys, json; print(json.load(sys.stdin)['plan_id'])")

# 3. Inspect the generated plan
curl -sS http://127.0.0.1:8000/plans/$PLAN_ID

# 4. Explicitly approve and apply the plan
curl -sS -X POST http://127.0.0.1:8000/plans/$PLAN_ID/apply \
  -H 'Content-Type: application/json' \
  -d '{"approved": true}'

# 5. Verify runtime state independently
curl -sS http://127.0.0.1:8000/verification

# 6. Confirm idempotency (second plan shows no_changes: true, changes: [])
curl -sS -X POST http://127.0.0.1:8000/plans
```

Recorded live output for this sequence is available in [evidence/c4-evidence.md](evidence/c4-evidence.md).
