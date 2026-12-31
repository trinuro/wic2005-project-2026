# Curveball demo: short import and sustained traffic

Start in the repository root directory `wic2005-project-2026` on a Linux
Docker host. The commands below use Bash, `curl`, `jq`, and the project
virtual environment. If `jq` is missing, install it first
(`sudo apt install jq` on Ubuntu). Use an unused lab: do not run this
alongside another managed topology or stop someone else's containers.

## 1. Check Docker and start the real network API

In terminal 1:

```bash
cp -n config/api-accounts.yaml.example config/api-accounts.yaml
```

Creates your local login file if it does not exist. Edit it and set nonempty
`admin` and `reader` passwords; it is gitignored and must not be committed.

```bash
sudo docker ps -a --filter label=teras.managed=true
```

Lists existing Teras-managed containers. If any are running and belong to
someone else, stop here. If they are leftovers from your own earlier demo,
stop them with `sudo docker kill <container-name-or-id>` and then rerun the
listing. Do not kill containers you do not own.

```bash
sudo docker info --format '{{.ServerVersion}}'
```

Confirms Docker is reachable and prints its server version.

```bash
sudo .env/bin/python api.py --intent-file config/intent.yaml --network-mode openflow
```

Starts the API and validates the intent; it does not build the network yet.
Leave this terminal running. It shows C6 block/unblock and canary alerts.

## 2. Log in and preview the initial plan

In terminal 2, from the repository root:

```bash
BASE=http://127.0.0.1:8000
```

Sets the API address for this terminal.

```bash
ADMIN=$(curl -fsS -H 'Content-Type: application/json' \
  -d "$(jq -n --arg password "$ADMIN_PASSWORD" '{username:"admin",password:$password}')" \
  "$BASE/auth/login" | jq -r .access_token)
```

Logs in and saves the admin token. First set `ADMIN_PASSWORD` to your
configured password; do not put it in shell history or commit it.
Use `read -rsp 'Admin password: ' ADMIN_PASSWORD; echo` to enter it safely.

```bash
A=(-H "Authorization: Bearer $ADMIN")
```

Creates the authorization header used in the commands below.

```bash
J=(-H 'Content-Type: application/json')
```

Creates the JSON content-type header for request bodies.

```bash
curl -fsS "$BASE/health"
```

Checks that the API is responding. Expected: `{"status":"ok"}`.

```bash
PLAN=$(curl -fsS "${A[@]}" -X POST "$BASE/plans" | jq -r .plan_id)
```

Creates a plan and saves its ID. This does not build the network yet.

```bash
curl -fsS "${A[@]}" "$BASE/plans/$PLAN" | jq
```

Displays the proposed changes. Expect `no_changes: false` and a create for
`openflow-policy:current`. Review it before approving.

## 3. Approve the plan and confirm the network

Still in terminal 2:

```bash
curl -fsS "${A[@]}" "${J[@]}" -X POST "$BASE/plans/$PLAN/apply" \
  -d '{"approved":true}' | jq
```

Explicitly approves the plan, builds the topology and installs OpenFlow and
C6 rules. The response should report `verification.matches: true`.

```bash
curl -fsS "${A[@]}" "$BASE/verification" | jq
```

Independently checks runtime state against intent. Expect `matches: true`.

```bash
curl -fsS "${A[@]}" "$BASE/health/canary" | jq
```

Checks live host connectivity. Expect the canary to report `healthy`.

```bash
docker ps --format '{{.Names}} {{.Status}}'
```

Lists running containers. Expect `S1`, `S2`, `S3`, `teras-onos`, and the
seven project hosts.

## 4. Apply scaled C6 limits for a short demo

Still in terminal 2:

```bash
curl -fsS "${A[@]}" "$BASE/intents" | jq '.[0]' |
  jq '{intent: (.intent | .["teras:flood-protection"]={
    "packets-per-second":5, "burst":3, "sustained-seconds":2, "block-seconds":5
  })}' |
  curl -fsS "${A[@]}" "${J[@]}" -X POST "$BASE/intents" --data-binary @- \
  > /tmp/teras-demo-intent.json
```

Reads the initial intent, replaces its C6 limits with scaled demo values,
and saves a separate intent version. It does not overwrite
`config/intent.yaml`. The response is saved in `/tmp/teras-demo-intent.json`.
The limits are 5 new requests/second, burst 3, sustained window 2 seconds,
and block 5 seconds. The normal defaults are 1,000 requests/second, burst
100, and a 60-second block.

```bash
VERSION=$(jq -r .intent_id /tmp/teras-demo-intent.json)
```

Extracts the new intent version ID.

```bash
PLAN=$(curl -fsS "${A[@]}" -X POST "$BASE/plans?intent_id=$VERSION" | jq -r .plan_id)
```

Activates that version and creates a plan for it.

```bash
curl -fsS "${A[@]}" "$BASE/plans/$PLAN" | jq
```

Displays the proposed settings-only change. It should show
`flood-protection:current`.

```bash
curl -fsS "${A[@]}" "${J[@]}" -X POST "$BASE/plans/$PLAN/apply" \
  -d '{"approved":true}' | jq
```

Approves and applies the C6 settings without rebuilding the topology.

```bash
curl -fsS "${A[@]}" "$BASE/health/flood-protection" | jq
```

Confirms the live guard is installed with the scaled settings.

## 5. Run the short synthetic import

Still in terminal 2:

```bash
sudo .env/bin/python -c \
  'import docker; from canary_transfer import transfer; print(transfer(docker.from_env(), "csnet-PC1", "csnet-PC2", "10.16.0.2", port=19001, count=16, size=32, interval=0.05, verbose=True))'
```

This sends 16 numbered UDP chunks from `csnet-PC1` to `csnet-PC2`, with
32 bytes per chunk (512 bytes total), then checks the received checksum.
The command now prints all 16 chunk acknowledgments, so you can verify the
number yourself. Each chunk also has a four-byte sequence number; `size=32`
counts only the payload bytes, not that header. The receiver acknowledges each
chunk. There is no real application import or video file; this is a
deterministic synthetic transfer. Expected output (abbreviated):

```text
UDP import: csnet-PC1 -> csnet-PC2 (10.16.0.2:19001); 16 chunks x 32 bytes, interval=0.05s
Receiver ready: csnet-PC2
chunk 01/16: sent 32 bytes, ACK received
chunk 02/16: sent 32 bytes, ACK received
...
chunk 16/16: sent 32 bytes, ACK received
Verified: 16/16 chunks, 512 bytes, SHA-256=5fcad7c7e26758eb29a39e2f5193ce665042d59cda75f4427f0aa1274d5264f9
{'bytes': 512, 'sha256': '5fcad7c7e26758eb29a39e2f5193ce665042d59cda75f4427f0aa1274d5264f9', 'chunks': 16}
```

It is a short burst, not a two-second pause in the script. The sender waits
0.05 seconds between chunks, plus acknowledgment time. It should complete
even though it exceeds the scaled rate: C6 allows short excess, while a
one-second quiet gap resets the sustained-excess window.

## 6. Generate sustained traffic

In terminal 2:

```bash
docker exec csnet-PC1 ping -c 80 -i 0.05 -W 2 10.16.0.2
```

This sends 80 pings at 0.05-second intervals, about four seconds total.
Excess that persists for roughly two seconds can trigger C6. The command
may print packet loss or `ping: sendto: Network unreachable`; that is
expected for the sustained test, not the short import above.

While it runs, use terminal 3 to check the unaffected tenants:

```bash
docker exec grab-PC1 ping -c 1 -W 2 10.16.0.2
```

Checks that `grab-PC1` can still reach `grab-PC2`.

```bash
docker exec CAM1 ping -c 1 -W 2 10.16.0.2
```

Checks that `CAM1` can still reach `DOOR1`. Both peer checks should succeed:
they share `10.16.0.1` with `csnet-PC1`, but C6 tracks the host interface,
not that shared IP. If terminal 3 is slow to open, run the sustained command
again to repeat the demonstration.

## 7. Observe blocking and recovery

In terminal 3, while the sustained command runs or just after it ends:

```bash
BASE=http://127.0.0.1:8000
```

Sets the API address in terminal 3.

```bash
ADMIN=$(curl -fsS -H 'Content-Type: application/json' \
  -d "$(jq -n --arg password "$ADMIN_PASSWORD" '{username:"admin",password:$password}')" \
  "$BASE/auth/login" | jq -r .access_token)
```

Logs in separately because terminal 3 does not share terminal 2's variables.
Set `ADMIN_PASSWORD` in this terminal too.

```bash
curl -sS -H "Authorization: Bearer $ADMIN" "$BASE/health/canary" | jq
```

Reads live canary health. HTTP 503 is expected while `csnet-PC1` is
degraded; it does not mean the API is down.

```bash
curl -sS -H "Authorization: Bearer $ADMIN" "$BASE/health/flood-protection" |
  jq '.hosts["csnet-PC1"], .hosts["grab-PC1"], .hosts["CAM1"]'
```

Reads the guard for all three hosts. It should show `blocked: true` only for
`csnet-PC1`. The canary uses periodic probes, so its alert may lag C6.

After the sustained command ends, wait for the scaled block to expire:

```bash
sleep 6
```

Waits for the scaled five-second block to expire.

```bash
docker exec csnet-PC1 ping -c 2 -W 2 10.16.0.2
```

Checks that `csnet-PC1` can reach `csnet-PC2` again. It should succeed.

```bash
curl -fsS -H "Authorization: Bearer $ADMIN" "$BASE/health/canary" | jq
```

Confirms canary health returns to `healthy`. Running the 80-ping command
again after recovery can trigger another block; the 15-second wait itself
does not cause failure. With default limits, the block is 60 seconds rather
than 5.

## 8. Stop the network

In terminal 1, press `Ctrl+C`. The API shuts down its managed topology.
Verify in terminal 2:

```bash
sudo docker ps -a --filter label=teras.managed=true
```

It should show no managed containers. The pre-existing management network
may remain; that does not mean the topology is still running.
