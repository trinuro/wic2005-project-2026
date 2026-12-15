# C4 Evidence

## Scope

C4 validates, plans, approves, applies, and verifies the static VXLAN
topology. The default `main.py` mode now builds the separate OpenFlow topology;
the OpenFlow build has its own runtime export and connectivity evidence.

## Automated validation

The merged implementation was verified with:

```text
.env/bin/python -m unittest discover -s tests -v
Ran 55 tests in 0.762s

OK
```

The updated intent was also validated:

```text
.env/bin/python main.py --verify -f config/intent.yaml
[+] Intent is valid.
```

The tests cover intent validation, deterministic plans, approval, stale-plan
rejection, API behavior, runtime observation, and standardized OpenFlow
running-config YAML. The generated OpenAPI snapshot is checked against the live
FastAPI schema.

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

This demonstrates the approved plan/apply/verify workflow and idempotency:
the first approved plan created 47 resources, while the next plan made no
changes and remained verified.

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
