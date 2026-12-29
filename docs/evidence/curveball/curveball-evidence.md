# C4 curveball evidence: live canary, import and rollback

See [curveball implementation](curveball-implementation.md) for the design.

## Direct live test

The normal project topology was built through `api.py` using the actual
intent (`S1`–`S3`, `csnet`, `grab`, `building`). No duplicate test network
or fake canary tenant was created. The pre-existing empty `teras-of-mgmt`
network was preserved; only containers created by this run were cleaned up.

`tests/live_canary.py` connects to the already-running API. It does not
start another API or network. The live canary service runs inside `api.py`.

```text
LIVE INITIAL BUILD: healthy
LIVE GUARD UPDATE: approved without rebuild
LIVE IMPORT COMPLETE: {'bytes': 512, 'sha256': '5fcad7c7e26758eb29a39e2f5193ce665042d59cda75f4427f0aa1274d5264f9', 'chunks': 16}
LIVE SUSTAINED FLOOD: csnet-PC1 degraded then recovered
LIVE APPROVED CHANGE: canary failure triggered rollback
LIVE FINAL: original intent restored; repeat plan empty
```

The import-like transfer sent 16 deterministic UDP chunks from `csnet-PC1`
to `csnet-PC2`, with acknowledgments and a final checksum. Scaled C6 limits
were 5 requests/s, burst 3, sustained 2 seconds, block 5 seconds. All 512
bytes arrived intact; the short excess did not block the host.

Sustained excess then degraded only `csnet-PC1`; `grab-PC1` and `CAM1`
remained healthy. The live canary emitted a degraded alert with
`guard_blocked: true`, then a recovery alert when access returned.

An approved ACL blocking `csnet-PC1 -> csnet-PC2` was used as a controlled
configuration fault. The post-apply canary failed; C4 automatically restored
the last applied intent, removed that ACL through an inverse plan, and
reverified health. The API returned 503 with rollback success instead of
claiming that the bad change was healthy.

## Automated tests

```text
.env/bin/python -m unittest discover -s tests -v
Ran 206 tests
OK

.env/bin/python main.py --verify -f config/intent.yaml
[+] Intent is valid.
```

The direct test requires an already-running API and an empty managed topology.
It uses temporary tokens/audit/intent storage and leaves the normal intent
file unchanged.
