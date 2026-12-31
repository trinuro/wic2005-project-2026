# C4 Implementation: Safe Network Changes

C4 validates intent, previews a plan, applies it only after approval, and
verifies runtime state. It is available through `api.py` and
`main.py --reconcile`. OpenFlow is the default; `--network-mode static` or
`--reconcile --static` selects static VXLAN.

## Workflow

1. **Validate:** [`network.py`](../../../network.py) reads the intent through
   [`config_verification.py`](../../../config_verification.py), using the YANG model
   and switch-topology checks. Invalid intent fails before network changes.
2. **Plan:** [`change_pipeline.py`](../../../change_pipeline.py) compares desired
   state with observed runtime state. It reports `create`, `update`, or
   `delete` actions; unchanged state produces an empty plan. Dependencies
   determine operation order.
3. **Approve and apply:** `ChangePipeline.apply()` requires explicit approval
   and re-observes state to reject stale plans. OpenFlow ACL-only changes
   synchronize ONOS flows; topology changes currently rebuild the managed
   topology. Static reconciliation applies Docker/pyroute2 resource changes.
4. **Verify:** The pipeline observes runtime again and reports differences.
   OpenFlow checks managed containers, app-owned flows and host veths/up state/
   addresses; static checks Teras-owned containers and interfaces.

For a drift check, approve the initial plan, change a managed runtime resource
by hand, then request another plan. It should propose repair; approval applies
it and verification should match again. See [C4 evidence](c4-evidence.md).

## REST API

[`api.py`](../../../api.py) exposes the same pipeline. The main endpoints are:

| Endpoint | Purpose |
| --- | --- |
| `POST /auth/login` | Exchange a username/password for a bearer token |
| `POST /plans` | Preview active intent; `?intent_id=<id>` selects a saved version |
| `GET /plans/{plan_id}` | Retrieve a plan |
| `POST /plans/{plan_id}/apply` | Apply only with `{"approved": true}` |
| `GET /verification` | Compare live runtime with desired state |
| `POST /intents`, `GET /intents` | Validate/save or list intent versions |
| `POST /acls`, `DELETE /acls/{name}` | Add/remove an ACL and return a plan |
| `POST /tenants/{tenant}/hosts` | Add a host and switch link; return a plan |
| `DELETE /tenants/{tenant}/hosts/{host}` | Remove a host, its links and referencing ACLs |
| `GET /config...` | Read running configuration and individual resources |

Intent mutations save a new version rather than overwriting
`config/intent.yaml`. Identical intent, ACL and host requests are idempotent.
The API uses admin/read bearer roles and audit logging; `/health` and
`/auth/login` are public. See the [API guide](../../api.md) and
[OpenAPI snapshot](../openapi.json).

## Scope and references

- The OpenFlow policy snapshot is not a universal backend mutation API:
  some full-intent fields are not fully represented. Use the supported
  endpoints and inspect the plan before approval.
- Curveball-specific C6 sustained detection, the live canary and rollback are
  documented separately in [curveball implementation](../curveball/curveball-implementation.md).
  The canary's C4 role is also covered in the [demo](demo.md).
- [C4 evidence](c4-evidence.md) records the core workflow and
  host/ACL checks. [C4 ADR](../../adr/c4.md) explains the reconciliation choice.
- [C4 demo](demo.md) includes the live canary and an approved-change failure.
