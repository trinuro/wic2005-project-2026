# REST API Guide (`api.py`)

[`api.py`](../api.py) exposes the safe C4 network change pipeline (`ChangePipeline`) over HTTP using FastAPI and Uvicorn. It gives scripts, CI tools, and external clients the same guarantees as `main.py --reconcile`:

- Intent is validated against the YANG model (`YANG/teras.yang`) before serving requests.
- Changes must be previewed as a plan and explicitly approved (`{"approved": true}`).
- Stale plans are rejected with `409 Conflict` if runtime state changed between planning and applying.
- Runtime state is re-verified against intent after applying changes.
- It does **not** expose raw Docker or `pyroute2` operations.
- Every endpoint except `/health` and `/auth/login` requires an API token, with an `admin` (read/write) and a `reader` (read-only) account, and every request is audited (see [Authentication & Auditing](#authentication--auditing)).

For interactive terminal usage, see the [CLI Guide (`main.py`)](cli.md).

---

## Starting the Server

Create the login file, then set your own `admin` and `reader` passwords in it. Clients use them with [`POST /auth/login`](#post-authlogin).

```bash
cp config/api-accounts.yaml.example config/api-accounts.yaml
```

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
| `--underlay` | Underlay IP family (`ipv4` or `ipv6`) for VXLAN VTEP bindings in static mode. | `ipv4` |
| `--network-mode` | C4 backend: `openflow` or `static`. | `openflow` |
| `--token-file` | YAML file with the SHA-256 hashes of the API tokens. | `config/api-tokens.yaml` |
| `--login-file` | YAML file with the usernames and passwords for `POST /auth/login`. | `config/api-accounts.yaml` |
| `--audit-log` | JSON Lines file that records every request. | `logs/audit.log` |
| `--create-tokens` | Create new `admin` and `reader` tokens, print them once, and exit. | — |
| `--force` | With `--create-tokens`, replace an existing token file. | — |

`api.py` also exposes a module-level ASGI `app` created via `create_app()` with default arguments (`config/intent.yaml`, `.env`, `ipv4_underlay=True`, `OpenFlowNetwork`).

### Lifecycle, Concurrency & Security

- **Startup & Shutdown**: During FastAPI lifespan startup, the server initializes `ChangePipeline` (validating intent and building the desired snapshot). When the server stops (`Ctrl+C` / `SIGTERM`), lifespan cleanup calls `pipeline.network.shutdown()` to stop and remove all managed containers.
- **Thread Safety**: All synchronous Docker/`pyroute2` calls run on a dedicated single-worker `ThreadPoolExecutor` serialized behind an `asyncio.Lock` so `pyroute2` never blocks FastAPI's event loop.
- **Security**: The API binds to `127.0.0.1` by default and requires a bearer token on every endpoint except `/health` and `/auth/login`. It does not provide TLS: passwords and tokens travel in plain text, so do not bind it to a public or untrusted interface (`0.0.0.0`) without a TLS reverse proxy in front of it.

---

## Authentication & Auditing

Code: [`api_auth.py`](../api_auth.py).

### Accounts and roles

| Account | Role | Can use |
| --- | --- | --- |
| `admin` | `admin` | Every endpoint, including `POST /plans`, `POST /plans/{id}/apply`, `POST /intents`, `POST /acls`, `DELETE /acls/{name}`, host creation/removal and `GET /audit` |
| `reader` | `read` | `GET /auth/whoami`, `GET /intents`, `GET /plans/{id}`, `GET /verification`, `GET /health/flood-protection`, `GET /health/canary`, and all `GET /config...` endpoints |
| (no token) | — | `GET /health`, `POST /auth/login`, `/docs`, `/openapi.json` |

`POST /plans` is admin-only because it can switch the active intent (`?intent_id=`).

Clients send the token as `Authorization: Bearer <token>`. A missing or wrong token returns **401** (with `WWW-Authenticate: Bearer`); a valid `reader` token on an admin endpoint returns **403**.

### Logging in

`POST /auth/login` accepts the logins in `config/api-accounts.yaml`. Create that file by copying [`config/api-accounts.yaml.example`](../config/api-accounts.yaml.example) and filling in the passwords; the API refuses to start while one is empty. The real file holds **plain-text passwords** and is gitignored: never commit it. Restart the API after editing the file.

Login tokens last one hour and are kept only in memory, so restarting the API ends them.

### Creating long-lived tokens (optional)

Use this for scripts that need a token which does not expire.

```bash
.env/bin/python api.py --create-tokens            # refuses to overwrite an existing file
.env/bin/python api.py --create-tokens --force    # rotate both tokens
```

The two tokens are printed **once**. Only their SHA-256 hashes are written to `config/api-tokens.yaml` (mode `0600`, gitignored; format in [`config/api-tokens.yaml.example`](../config/api-tokens.yaml.example)). Tokens are compared in constant time.

The API **fails closed**: if neither file provides an admin account, if either file is invalid, or if the audit log cannot be written, it refuses to start, before any Docker or Netlink work.

### Audit log

Every request (except `/docs` and `/openapi.json`) is appended as one JSON line to `logs/audit.log` (mode `0600`, gitignored). Tokens and their hashes are never logged.

```json
{"time": "2026-12-22T04:45:49.111+00:00", "account": "admin", "role": "admin", "client": "127.0.0.1",
 "method": "POST", "path": "/plans/50af6eb9-.../apply", "query": null, "status": 200,
 "outcome": "allowed", "reason": null, "detail": {"approved": true, "applied": 1, "verified": true},
 "duration_ms": 1.2}
```

| `outcome` | Meaning |
| --- | --- |
| `public` | Endpoint needs no token (`/health`) |
| `unauthenticated` | Missing or invalid token, or a failed login (`reason` says which); `account` is `anonymous` |
| `denied` | Valid token, but its role cannot use the endpoint |
| `allowed` | Valid token and role; `status` shows what the endpoint returned |

`detail` records what was changed: `plan_id`/`changes` for plans, `approved`/`applied`/`verified` for apply, `intent_id` for intents, and `acl`/`src`/`dst` for ACL changes.

To read it: `GET /audit?limit=N` (admin only, newest last, 1–1000, default 100), or `tail -f logs/audit.log | jq .` on the host.

---

## Interactive Docs & OpenAPI Schema

When the server is running:

- **Swagger UI**: <http://127.0.0.1:8000/docs>. Every endpoint has a badge with the role it needs. Run `POST /auth/login`, then click **Authorize** and paste the `access_token`: a banner then shows the account, its role and lists what it can and cannot do (from `GET /auth/whoami`), and each endpoint is marked **✓ You can use this** or **🔒 Admin only** (locked ones are dimmed). A wrong token shows **Token rejected (401)**; **Logout** clears it. The page code is in [`api_docs.py`](../api_docs.py).
- **OpenAPI 3.1 JSON**: <http://127.0.0.1:8000/openapi.json>

Each operation in the schema carries `x-required-roles` (`[]` = no token, `["admin"]`, or `["admin", "read"]`) and a **Required role** line in its description.

A generated snapshot of the OpenAPI specification (`Teras Hub Network Change API`, v`1.0.0`) is tracked at [evidence/openapi.json](evidence/openapi.json).

---

## Endpoints

### `GET /health`

Check whether the API service is running. No token needed.

- **200 OK**: `{"status": "ok"}`

### `POST /auth/login`

Exchange a username and password for a token. No token needed.

```bash
curl -sS -X POST http://127.0.0.1:8000/auth/login \
  -H 'Content-Type: application/json' \
  -d '{"username":"admin","password":"YOUR_ADMIN_PASSWORD"}'
```

- **200 OK** (`LoginResponse`): `{"access_token": "...", "token_type": "bearer", "expires_in": 3600, "account": "admin", "role": "admin"}`
- **401 Unauthorized**: wrong username or password.

### `GET /health/flood-protection`

Reader/admin endpoint: reports live C6 installation and per-host state keyed
by host name (not just IP), including tenant, switch, interface, addresses,
blocked state, request/excess/drop counters and table errors. It returns
**503** when the guard is absent or a table cannot be read. A legitimately
blocked host does not make the guard itself unhealthy.

### `GET /health/canary`

Reader/admin endpoint: reports live per-host canary state (`waiting`,
`not_configured`, `healthy`, `checking`, `degraded`), peers, last success,
failures and recent transition alerts. It returns **503** when degraded.
The canary runs inside the API alongside the managed network; it does not
start a duplicate network. With `TERAS_LOG_DIR` enabled, its transitions and
health samples also appear in the existing Grafana Network overview dashboard.

### `POST /health/canary/check`

Admin-only: immediately probes the configured same-tenant peers and returns
the same state as `GET /health/canary`.

Approved nonempty plans are checked before and after apply. If a previously
healthy canary degrades after a change, C4 attempts to restore the last
successfully applied intent and reports rollback success/failure in a **503**
response and audit detail. Periodic canary alerts alone do not roll back.

### `GET /auth/whoami`

Return the account and role the token belongs to, and which endpoints that role can and cannot call. Any valid token.

- **200 OK** (`WhoAmIResponse`):
  ```json
  {
    "account": "reader",
    "role": "read",
    "allowed": [
      {"method": "GET", "path": "/verification", "summary": "Compare current runtime state with intent", "required_roles": ["admin", "read"]}
    ],
    "denied": [
      {"method": "POST", "path": "/plans", "summary": "Create a plan from validated intent and observed state", "required_roles": ["admin"]}
    ]
  }
  ```
- **401 Unauthorized**: missing or invalid token

### `GET /audit`

Return the newest audit entries (admin only). Query: `limit` (1–1000, default 100).

### `POST /intents`

Validate and save a new intent version without replacing `config/intent.yaml`.
The response contains a generated `intent_id` and a file under
`config/intents/`.

- **Request Body** (`IntentRequest`): `{"intent": {...}}`
- **201 Created** (`IntentResponse`)
- **200 OK** (`IntentResponse`): the identical intent already exists; `changed` is
  `false` and no new file is created
- **422 Unprocessable Entity**: YANG or ACL validation failed

### `GET /intents`

List the original intent and all saved intent versions currently known by this
API process.

### `POST /acls`

Add a validated ACL to the active intent, save a new intent version, activate
it, and immediately create a plan. The response includes both the new intent
and plan.

- **Request Body** (`ACLRequest`):
  ```json
  {
    "name": "Block-PC1-to-PC2",
    "src": "csnet-PC1",
    "dst": "csnet-PC2",
    "action": "block"
  }
  ```
- If the same ACL name and details are submitted again, the endpoint returns
  `changed: false` and does not create a new intent version.
- **409 Conflict**: the ACL name exists with different details.

### `DELETE /acls/{name}`

Remove an ACL, save a new intent version, activate it, and create a plan.
Deleting a missing ACL is a no-op and returns `changed: false`.

### `POST /tenants/{tenant}/hosts`

Create a host on an existing tenant and connect it to an existing underlay
switch. This admin-only endpoint validates the complete intent, saves a new
version, activates it and returns a plan. It does not apply network changes:
explicitly approve the returned plan through `POST /plans/{plan_id}/apply`.

```bash
curl -sS -H "$ADMIN" -H 'Content-Type: application/json' \
  -X POST http://127.0.0.1:8000/tenants/csnet/hosts \
  -d '{"name":"csnet-PC4","ipv4_address":"10.16.0.4/24","ipv6_address":"fd00:2616::4/64","switch":"S2"}'
```

All fields are required. The host name is globally unique (2–10 Docker-safe
characters); addresses need prefixes and must belong to the tenant subnet when
it is defined, without duplicating another address in that tenant. Different
tenants may use overlapping addresses. The switch must be an underlay device.
Existing hosts, links and ACLs are preserved.

- **201 Created**: new intent and plan, `changed: true`.
- **200 OK**: identical host and connection already exist; `changed: false`,
  with the active intent and an empty no-op plan (no extra intent file).
- **404 Not Found**: tenant does not exist.
- **409 Conflict**: host name belongs to another tenant or a switch, or the
  existing host/connection differs.
- **422 Unprocessable Entity**: missing or invalid fields, addresses, or switch;
  YANG/ACL validation failed.

OpenFlow verification checks that the expected host veth exists, is up and has
the requested addresses. Hosts use Docker `network="none"`: `lo` plus the
Teras veth are expected, not `eth0`. Alpine hosts do not necessarily include
the `ip` command; inspect from the host with
`nsenter -t "$(docker inspect -f '{{.State.Pid}}' csnet-PC4)" -n ip -br addr`.
If an approved apply fails at runtime, the API returns **500** with the
underlying runtime error detail.

### `DELETE /tenants/{tenant}/hosts/{host}`

Remove host `host` from tenant `tenant`. The API also removes:

- host-to-switch connections that reference the host;
- ACL rules whose source or destination is the host.

The API validates the complete intent, saves a new version, activates it, and
creates a plan. Removing a host that is already absent is a no-op:
`changed` is `false`, no new intent file is created, and the plan has no changes.

### `GET /config`

Return the complete running configuration exported by the selected network
backend.

### `GET /config/underlay`

Return the underlay configuration.

### `GET /config/devices`

List all devices.

### `GET /config/devices/{device}`

Read one device.

### `GET /config/devices/{device}/interfaces`

List interfaces/endpoints on one device.

### `GET /config/devices/{device}/endpoints`

Alias of `/config/devices/{device}/interfaces`.

### `GET /config/tenants`

List all tenants.

### `GET /config/tenants/{tenant}`

Read one tenant.

### `GET /config/tenants/{tenant}/hosts`

List hosts in one tenant.

### `GET /config/tenants/{tenant}/hosts/{host}`

Read one host in one tenant.

### `GET /config/connections`

Read all connections.

### `GET /config/acls`

List all ACLs.

### `POST /plans`

Observe current runtime state, diff it against the validated desired state, store the resulting plan under a generated UUID, and return it.

Pass `?intent_id=<id>` to activate a saved intent version before planning.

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
ADMIN='<admin token>'; READER='<reader token>'
A=(-H "Authorization: Bearer $ADMIN"); R=(-H "Authorization: Bearer $READER")

# 1. Health check (no token) and token check
curl -sS http://127.0.0.1:8000/health
curl -sS "${R[@]}" http://127.0.0.1:8000/auth/whoami

# 2. Generate a plan and capture plan_id (admin)
PLAN_ID=$(curl -sS "${A[@]}" -X POST http://127.0.0.1:8000/plans | python3 -c "import sys, json; print(json.load(sys.stdin)['plan_id'])")

# 3. Inspect the generated plan (reader is enough)
curl -sS "${R[@]}" http://127.0.0.1:8000/plans/$PLAN_ID

# 4. Explicitly approve and apply the plan (admin)
curl -sS "${A[@]}" -X POST http://127.0.0.1:8000/plans/$PLAN_ID/apply \
  -H 'Content-Type: application/json' \
  -d '{"approved": true}'

# 5. Verify runtime state independently (reader)
curl -sS "${R[@]}" http://127.0.0.1:8000/verification

# 6. Confirm idempotency (second plan shows no_changes: true, changes: [])
curl -sS "${A[@]}" -X POST http://127.0.0.1:8000/plans

# 7. Read the audit trail (admin)
curl -sS "${A[@]}" "http://127.0.0.1:8000/audit?limit=10"
```

Recorded live output for this sequence is available in [evidence/c4/c4-evidence.md](evidence/c4/c4-evidence.md).
