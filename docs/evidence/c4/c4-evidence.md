# C4 evidence: complete real OpenFlow API verification

## Environment and baseline

Date: 2026-12-29/30 (UTC/local +08:00). Branch `teh` at `122ea51` before
verification fixes. Docker daemon `29.9.0`; Docker `python:3.12` privileged
wrapper verified root, `iproute2` 6.1, nftables 1.0.9 and `nsenter` 2.39.3.
No managed containers were running initially. The pre-existing empty
`teras-of-mgmt` network was retained, and the ignored running-config file was
backed up and restored afterward.

```bash
git status --short --branch
docker info --format '{{.ServerVersion}}'
docker ps -a --filter label=teras.managed=true --format '{{.Names}} {{.Status}}'
docker network inspect teras-of-mgmt --format '{{.Name}} {{json .Containers}}'
docker run --rm --privileged --pid=host --network=host \
  -v /:/host -v /proc:/host/proc -v /sys:/host/sys -v /dev:/host/dev \
  -v /run/docker.sock:/host/run/docker.sock python:3.12 chroot /host /bin/sh -c \
  'id; docker info --format "{{.ServerVersion}}"; ip -V; nft --version; nsenter --version'
.env/bin/python -m unittest discover -s tests -v
.env/bin/python main.py --verify -f config/intent.yaml
```

Initial output: `Ran 206 tests ... OK`, `[+] Intent is valid.`
After fixing both live failures below: `Ran 208 tests ... OK`.

## Real API startup and request coverage

The API was started directly against the real `config/intent.yaml` in
OpenFlow mode; no fake network or controller was used. `TOKEN_FILE`,
`AUDIT_LOG` and `INTENT_DIR` below were temporary session paths.

```bash
docker run --rm --privileged --pid=host --network=host \
  -v /:/host -v /proc:/host/proc -v /sys:/host/sys -v /dev:/host/dev \
  -v /run/docker.sock:/host/run/docker.sock python:3.12 chroot /host /bin/sh -c \
  'cd /home/murille/programmable-networks/wic2005-project-2026 && exec .env/bin/python api.py \
   --intent-file config/intent.yaml --token-file TOKEN_FILE \
   --audit-log AUDIT_LOG --intent-directory INTENT_DIR --canary-interval 1'
curl -fsS http://127.0.0.1:8000/health
```

The real HTTP harness recorded **134 requests**. The following table lists
every route shape, including framework documentation and error cases.
`A`/`R` are admin/reader bearer headers; credentials are not reproduced.

| Method/path | Test and observed output |
| --- | --- |
| `GET /health` | Public `200 {"status":"ok"}` |
| `GET /docs`, `GET /openapi.json` | Public `200`, Swagger HTML and OpenAPI 3.1 |
| `POST /auth/login` | Wrong password `401`; admin login `200`, role `admin`, expiry `3600` |
| `GET /auth/whoami` | Reader `200`, role `read`; unauthenticated verification `401` |
| `GET /audit?limit=10` | Admin `200`, request records |
| `GET /intents` | `200`, includes initial `current` version |
| `POST /intents` | Identical `200`; invalid YANG document `422`; new version `201`, UUID YAML exists |
| `POST /plans` | `201`, `no_changes=false` initially; repeated `201`, `no_changes=true`, `changes=[]` |
| `POST /plans?intent_id=<uuid>` | `201`, activates saved version; stale old plan then `409` |
| `GET /plans/{plan_id}` | `200` before apply; applied/unknown ID `404` |
| `POST /plans/{id}/apply` | `{"approved":false}` `403`; true `200`, verification matched; repeat `404` |
| `GET /verification` | `200`, initial and repeated `{"matches":true,"differences":[]}`; manual drift `matches=false` |
| `GET /config` | `200`, contains underlay, tenants, connections and ACLs |
| `GET /config/underlay` | `200`, three switches |
| `GET /config/devices` | `200`, S1/S2/S3 |
| `GET /config/devices/{device}` | S1 `200`; missing `404` |
| `GET /config/devices/{device}/interfaces` | S1 `200`, runtime interfaces |
| `GET /config/devices/{device}/endpoints` | S1 `200`, same interface list |
| `GET /config/tenants` | `200`, `csnet`, `grab`, `building` |
| `GET /config/tenants/{tenant}` | `csnet` `200`; missing `404` |
| `GET /config/tenants/{tenant}/hosts` | `csnet` `200`, three baseline hosts |
| `GET /config/tenants/{tenant}/hosts/{host}` | `csnet-PC1` `200`; missing and deleted `csnet-PC4` `404` |
| `GET /config/connections` | `200`, seven baseline host links |
| `GET /config/acls` | `200`, baseline `Block-PC1-to-PC3` |
| `POST /acls` | New `201`; identical `200` no-op; conflicting name `409` |
| `DELETE /acls/{name}` | Existing `200` changed; repeat `200` no-op |
| `POST /tenants/{tenant}/hosts` | New `201`; identical `200` no-op; name conflict `409`; bad switch `422`; unknown tenant `404` |
| `DELETE /tenants/{tenant}/hosts/{host}` | Existing `200`; repeat `200` no-op |
| `GET /health/flood-protection` | Before build `503`; after build `200`, installed |
| `GET /health/canary` | `200` healthy; `503` during C6 block or drift |
| `POST /health/canary/check` | Admin `200`, healthy |

Reader `POST /plans` was `403`; unauthenticated verification was `401`.
The three baseline hosts all had an up veth and their configured IPv4/IPv6
addresses. The temporary host `csnet-PC4` had `v10-csnet-PC4` up with
`10.16.0.4/24` and `fd00:2616::4/64`; its removal and repeated removal passed.

## Real drift and fixes

```bash
PID=$(docker inspect -f '{{.State.Pid}}' csnet-PC3)
IFACE=$(nsenter -t "$PID" -n ip -br addr | awk '/^v/{split($1,a,"@"); print a[1]}')
nsenter -t "$PID" -n ip link del "$IFACE"
curl -sS -H "Authorization: Bearer $ADMIN" "$BASE/verification"
curl -sS -H "Authorization: Bearer $ADMIN" -X POST "$BASE/plans"
curl -sS -H "Authorization: Bearer $ADMIN" -H 'Content-Type: application/json' \
  -X POST "$BASE/plans/$PLAN_ID/apply" -d '{"approved":true}'
```

Output: verification `matches=false`, `openflow-policy:current`; the next
approved plan restored the veth; `csnet-PC3` regained `10.16.0.3/24`; a
repeat plan was empty. Real host add/delete and drift repair also found two
bugs that were fixed:

1. Controller auto-removal could still be visible after `stop()` when a
   topology rebuild immediately restarted it: `500`, `Refusing to replace
   existing controller 'teras-onos'`. The controller now waits for its own
   exited auto-remove container before restarting; a running unrelated
   controller is still refused. Regression test added.
2. A manually down host veth could cause planning an ACL change to fail with
   `KeyError: 'v3-S1'`. Desired observation now records missing runtime
   switch ports explicitly, letting C4 plan/repair the existing drift instead
   of crashing. Regression test added.

Cleanup: stopped the direct API wrapper; `docker ps -a --filter
label=teras.managed=true` was empty, and `teras-of-mgmt` remained empty.
See [curveball evidence](../curveball/curveball-evidence.md).

## Earlier evidence retained for historical coverage

An earlier static VXLAN API run (2026-12-22) reported 47 planned resource
creates, 47 applied, and verification matched; a second plan/apply made zero
changes and still matched. The latest exhaustive run above targets OpenFlow.

An earlier OpenFlow baseline (2026-12-15) installed 55 app-owned rules and
reported `csnet-PC1 -> csnet-PC2` connectivity (2/2 replies) and
`csnet-PC1 -> csnet-PC3` ACL blocking (0/2 replies). A raw cross-tenant
frame from `csnet-PC1` to `grab-PC2` had no matching forwarding rule.
An earlier ACL deletion also reduced 55 to 54 app-owned flows. These are
historical observations, not a claim that the latest run retested static
VXLAN or raw cross-tenant frames.
