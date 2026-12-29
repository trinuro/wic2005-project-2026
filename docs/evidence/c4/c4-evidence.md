# C4 Evidence

## Scope

C4 validates, plans, approves, applies, and verifies OpenFlow policy by default.
The same pipeline can target the static VXLAN topology with
`--network-mode static` or `--reconcile --static`.

## Automated validation

The merged implementation was verified with:

```text
.env/bin/python -m unittest discover -s tests -v
Ran 141 tests

OK
```

The updated intent was also validated:

```text
.env/bin/python main.py --verify -f config/intent.yaml
[+] Intent is valid.
```

The tests cover intent validation, deterministic plans, approval, stale-plan
rejection, API behavior, OpenFlow policy snapshots, intent versioning, direct
ACL changes, topology rebuild selection, static backend selection, runtime
observation, host removal, read-only running-config endpoints, API-token roles,
audit logging, and standardized OpenFlow running-config YAML. The generated
OpenAPI snapshot is checked against the live FastAPI schema.

## C4 REST API run

The REST API was started on `127.0.0.1:8000` and exercised without using raw
Docker or pyroute2 commands:

```text
GET /health
{"status":"ok"}

POST /plans
plan_id: 2bd04c86-c4e5-4d3d-939b-91ea9db75a26
no_changes: false
changes: 47 creates

POST /plans/2bd04c86-c4e5-4d3d-939b-91ea9db75a26/apply
applied: 47
verification.matches: true
verification.differences: []

POST /plans
no_changes: true
changes: []

POST /plans/<second-plan-id>/apply
applied: 0
verification.matches: true
```

This demonstrates the approved plan/apply/verify workflow and idempotency for
the static VXLAN backend.

The OpenFlow API also supports:

- `POST /intents` to validate and save a new intent version without replacing
  `config/intent.yaml`;
- `POST /plans?intent_id=<id>` to plan a saved intent;
- `POST /acls` and `DELETE /acls/{name}` to create a new intent version and
  plan an ACL change.

The original intent remains unchanged; generated files are stored under
`config/intents/`.

### Authentication and read-only config

The API was verified with two API tokens:

- `admin` can create intents, create/apply plans, add/delete ACLs, remove
  hosts, and read audit entries;
- `read` can use GET endpoints only.

`GET /health` was reached without a token and returned `200`. A GET to
`/config/devices` without a token returned `401`. A reader token could list
devices, tenant hosts, and device interfaces.

The read-only endpoint set includes:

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

### Host removal and idempotency

A live host-removal sequence was tested with the network already built:

```text
DELETE /tenants/csnet/hosts/csnet-PC1
changed: true
plan: 1 change

POST /plans/<host-removal-plan>/apply
applied: 1
verification.matches: true

DELETE /tenants/csnet/hosts/csnet-PC1
changed: false
plan: no changes, 0 changes

POST /plans/<no-change-plan>/apply
applied: 0
verification.matches: true
```

The host-removal plan rebuilt the OpenFlow topology without the removed host.
The repeated removal returned a no-change plan, and applying that plan made zero
network changes while verification still matched.

The same idempotency rule was tested for ACLs:

- adding the same ACL name/details twice returned `changed: false` on the second
  request and a no-change plan;
- deleting a missing ACL returned `changed: false`;
- adding the same name with different details returned `409`.

Submitting an identical complete intent to `POST /intents` twice returned the
same `intent_id`, with `changed: false` on the second request and no second
file created.

### Host creation and missing-interface diagnosis (2026-12-28)

The branch fast-forwarded from `74b542d` to `origin/main` (`a719cc3`) without
conflicts. The full suite passed after the changes:

```text
.env/bin/python -m unittest discover -s tests -v
Ran 178 tests
OK

.env/bin/python main.py --verify -f config/intent.yaml
[+] Intent is valid.
```

The real FastAPI service was exercised over HTTP using a temporary intent,
tokens, audit log and intent directory. Docker privilege was supplied through a
temporary privileged wrapper because direct `sudo -A` was unavailable. The
test used an isolated management network (`teras-c4-check-mgmt`) and controller
(`teras-c4-check-onos`), and checked that no containers were running and the
pre-existing empty `teras-of-mgmt` network was not modified.

```text
POST /plans -> 1 create (openflow-policy:current)
POST /plans/<initial>/apply {"approved":true} -> 1 applied, matches=true
GET /verification -> matches=true
POST /plans; apply -> 0 applied, matches=true

POST /tenants/csnet/hosts
{"name":"csnet-PC4","ipv4_address":"10.16.0.4/24","ipv6_address":"fd00:2616::4/64","switch":"S2"}
-> 201, changed=true, 1 planned update
POST /plans/<host-plan>/apply {"approved":true} -> 1 applied, matches=true
POST /tenants/csnet/hosts (same payload) -> 200, changed=false, empty plan
POST /plans/<no-op>/apply {"approved":true} -> 0 applied, matches=true

Manually delete csnet-PC4's v10-csnet-PC4 veth from its namespace:
GET /verification -> matches=false; actual host_interfaces["csnet-PC4"]=null
POST /plans; apply {"approved":true} -> matches=true
GET /verification -> matches=true
```

Live namespace checks (`nsenter` + `ip -br addr`) found all seven original
hosts with their Teras veths up and IPv4/IPv6 assigned. After creation,
`csnet-PC4` had `v10-csnet-PC4` up with `10.16.0.4/24` and
`fd00:2616::4/64`; original hosts were still present and configured. The
manually deleted veth was recreated and verification matched again. The
isolated controller/network and all test containers were removed afterward.

The manual fault also exposed an actual repair bug: the generic pipeline split
an aggregate OpenFlow update into delete/create, discarding the before-state
and causing `reconcile_openflow()` to recompile rules for a missing OVS port
(`KeyError: 'v10-S2'`). Aggregate OpenFlow updates now pass through once with
their before/after state, so missing host interfaces trigger a topology
rebuild instead. The initial setup did not reproduce an absent host interface;
the manual fault does reproduce and verify detection/repair. Alpine hosts use
`network="none"` and therefore have `lo` plus the Teras veth, not `eth0`.
If `docker exec <host> ip addr` reports `ip: not found`, inspect from the
host as above instead; Alpine's base image does not guarantee `ip`.

## OpenFlow C4 API run

The API was run with `--network-mode openflow` in a privileged container.
The live sequence was:

```text
POST /plans
changes: 1 create (openflow-policy:current)

POST /plans/<plan-id>/apply
applied: 1
verification.matches: true

DELETE /acls/Block-PC1-to-PC3
intent_id: 81feb61a-084c-4897-867e-f72634a40c37
plan changes: 1 update (openflow-policy:current)

POST /plans/<acl-plan-id>/apply
applied: 1
verification.matches: true

GET /verification
matches: true
```

After the ACL deletion, ONOS reported 54 app-owned flows and zero priority
`45000` ACL-drop rules. The original `config/intent.yaml` still contained the
ACL, while the generated version at
`config/intents/81feb61a-084c-4897-867e-f72634a40c37.yaml` contained
`teras:acls: []`. The API shutdown removed the ONOS controller, switches,
hosts, and management network.

### OpenFlow topology rebuild

A second live API run created a validated two-switch intent version, planned
one `openflow-policy:current` update, and approved it. The pipeline:

1. removed the existing three-switch topology;
2. recreated ONOS and the two-switch topology;
3. installed 26 OpenFlow rules;
4. verified runtime state matched the new intent.

The rebuilt runtime contained `S1` and `S2` but no `S3`, and `/verification`
reported no differences. The API shutdown removed the rebuilt topology.

## OpenFlow live run

The default OpenFlow build was run with the corrected intent on 2026-12-15.
The run started:

- one `teras-onos` controller;
- three OVS switches (`S1`, `S2`, `S3`);
- seven Alpine hosts (`csnet-PC1..3`, `grab-PC1..2`, `CAM1`, `DOOR1`);
- the dual-stack `teras-of-mgmt` network.

It wired three switch links and seven host links, installed **55 OpenFlow
rules**, and wrote `config/running_config.txt` as YAML. The exported runtime
configuration passed `verify_running_config()` with `ContentType.all`.

The live runtime fields included controller addresses and ports, switch
management addresses and DPIDs, interface names and MAC addresses, and host
interface, MAC, VXLAN domain, and VNI fields.

### Connectivity checks

```text
csnet-PC1 -> csnet-PC2
2 packets transmitted, 2 received, 0% packet loss

csnet-PC1 -> csnet-PC3 (ACL-blocked)
2 packets transmitted, 0 received, 100% packet loss

Raw cross-tenant frame:
csnet-PC1 MAC -> grab-PC2 MAC
No matching OpenFlow flow was installed.
```

The raw cross-tenant check used `csnet-PC1`'s MAC as the source and `grab-PC2`'s
MAC as the destination on `S1`'s OVS port. No rule matched that source/destination
pair, so it was not forwarded across tenant boundaries.

The run exited normally and removed all topology containers, the ONOS
controller, and `teras-of-mgmt`.
