# Curveball evidence: live OpenFlow isolation and rollback

## Setup and reproduction

The real project API was run with `config/intent.yaml` and OpenFlow, not a
duplicate topology. Baseline unit run: `206` passed; after fixes: `208` passed.
The canary interval was 1 second for observation. Temporary admin/reader
tokens and audit/intent storage were used; no credentials are reproduced.

```bash
.env/bin/python -m unittest discover -s tests -v
.env/bin/python main.py --verify -f config/intent.yaml
curl -fsS -H "Authorization: Bearer $ADMIN" "$BASE/health/canary"
curl -fsS -H "Authorization: Bearer $ADMIN" "$BASE/health/flood-protection"
curl -sS -H "Authorization: Bearer $ADMIN" -H 'Content-Type: application/json' \
  -X POST "$BASE/intents" -d '{"intent":<original intent with scaled limits>}'
curl -sS -H "Authorization: Bearer $ADMIN" -X POST "$BASE/plans?intent_id=$VERSION"
curl -sS -H "Authorization: Bearer $ADMIN" -H 'Content-Type: application/json' \
  -X POST "$BASE/plans/$PLAN/apply" -d '{"approved":true}'
```

Scaled C6 limits: `packets-per-second=5`, `burst=3`,
`sustained-seconds=2`, `block-seconds=5`. The settings update was an
approved `flood-protection:current` plan; verification matched.

## Scenario A: short import vs sustained excess

The real transfer helper sends 16 deterministic UDP chunks from `csnet-PC1`
to `csnet-PC2`, waits for acknowledgments and checks all 512 bytes:

```bash
PYTHONPATH=. .env/bin/python -c \
 'import docker; from canary_transfer import transfer; print(transfer(docker.from_env(),"csnet-PC1","csnet-PC2","10.16.0.2"))'
docker exec csnet-PC1 ping -c 80 -i 0.05 -W 2 10.16.0.2
docker exec grab-PC1 ping -c 1 -W 2 10.16.0.2
docker exec CAM1 ping -c 1 -W 2 10.16.0.2
```

```text
import: {"bytes":512,"sha256":"5fcad7c7e26758eb29a39e2f5193ce665042d59cda75f4427f0aa1274d5264f9","chunks":16}
csnet-PC1: sustained excess -> C6 blocked=true, canary degraded (503)
grab-PC1: healthy; CAM1: healthy (both share 10.16.0.1)
csnet-PC1: recovered after the block; canary healthy (200)
```

## Scenario B: approved ACL fault triggers rollback

```bash
curl -sS -H "Authorization: Bearer $ADMIN" -H 'Content-Type: application/json' \
  -X POST "$BASE/acls" \
  -d '{"name":"verify-rollback","src":"csnet-PC1","dst":"csnet-PC2","action":"block"}'
curl -sS -H "Authorization: Bearer $ADMIN" -H 'Content-Type: application/json' \
  -X POST "$BASE/plans/$PLAN/apply" -d '{"approved":true}'
curl -sS -H "Authorization: Bearer $ADMIN" "$BASE/config/acls"
curl -sS -H "Authorization: Bearer $ADMIN" "$BASE/health/canary"
```

```text
POST /acls: 201
POST /plans/<id>/apply: 503
{"attempted":true,"succeeded":true,"intent_id":"89ed2ac3-b36c-4c75-a2c5-657c704a40d3"}
GET /config/acls: verify-rollback absent
GET /health/canary: healthy; csnet-PC1, grab-PC1, CAM1 all healthy
```

The canary recorded `guard_blocked=false` for this ACL fault, unlike
scenario A where it recorded `guard_blocked=true`.

## Scenario C: baseline already degraded

Sustained C6 traffic was started on `csnet-PC1` and confirmed blocked before
an unrelated approved ACL (`baseline-fault`, allow `csnet-PC1 -> csnet-PC3`)
was applied. The API did not roll back that ACL; the canary remained
degraded, while `grab-PC1` and `CAM1` stayed healthy. After stopping the
traffic, C6 expired and the canary recovered. The ACL was then deleted and
verification matched. This was observed before the later main change that
checks the canary after every nonempty approved plan and attempts rollback
when it is degraded, even if it was already degraded before the plan.
Periodic alerts alone still do not trigger rollback.

## Scenario D: host topology change preserves baseline health

```bash
curl -sS -H "Authorization: Bearer $ADMIN" -H 'Content-Type: application/json' \
  -X POST "$BASE/tenants/csnet/hosts" \
  -d '{"name":"csnet-PC4","ipv4_address":"10.16.0.4/24","ipv6_address":"fd00:2616::4/64","switch":"S2"}'
curl -sS -H "Authorization: Bearer $ADMIN" -H 'Content-Type: application/json' \
  -X POST "$BASE/plans/$PLAN/apply" -d '{"approved":true}'
curl -sS -H "Authorization: Bearer $ADMIN" -X DELETE "$BASE/tenants/csnet/hosts/csnet-PC4"
```

Both add and delete were approved and verified; `csnet-PC1`, `grab-PC1`, and
`CAM1` were healthy afterward. A real `csnet-PC3` veth deletion was also
detected and repaired in the [C4 evidence](../c4/c4-evidence.md).

## Fixes found during verification

- Controller auto-removal race: topology rebuild could return `500` because
  the stopped controller was still visible. The controller now waits for its
  own stopped auto-remove container, but still refuses a running unrelated
  controller.
- Planning during a manually down host veth originally raised
  `KeyError: 'v3-S1'`. The snapshot now records missing runtime switch ports
  and can plan repair without crashing.

The final direct run passed all scenarios. Cleanup stopped the API and
topology; no managed containers remained and the pre-existing empty
`teras-of-mgmt` network was preserved.
