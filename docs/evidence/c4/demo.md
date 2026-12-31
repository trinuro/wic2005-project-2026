# C4 demo: preview, approve, verify and canary

Start in the repository root `wic2005-project-2026` on an unused Linux
Docker host. Use Bash, `curl`, `jq` and the project virtual environment.
Do not stop someone else's managed containers. The API is the only topology
owner for this demo.

## 1. Start the API

In terminal 1:

```bash
cp -n config/api-accounts.yaml.example config/api-accounts.yaml
```

Creates your local login file if it does not exist. Edit it and set nonempty
`admin` and `reader` passwords; it is gitignored and must not be committed.

```bash
sudo docker ps -a --filter label=teras.managed=true
```

Lists managed Teras containers. Continue only if none belong to another user.

```bash
sudo .env/bin/python api.py --intent-file config/intent.yaml --network-mode openflow
```

Starts the API and validates intent. It does not build the network until you
approve a plan. Keep this terminal running; it shows canary alerts.

## 2. Log in and preview

In terminal 2:

```bash
BASE=http://127.0.0.1:8000
```

Sets the API address for this terminal.

```bash
ADMIN=$(curl -fsS -H 'Content-Type: application/json' \
  -d "$(jq -n --arg password "$ADMIN_PASSWORD" '{username:"admin",password:$password}')" \
  "$BASE/auth/login" | jq -r .access_token)
```

Logs in and saves the token. First set `ADMIN_PASSWORD` to your configured
password; do not put it in shell history or commit it.
Use `read -rsp 'Admin password: ' ADMIN_PASSWORD; echo` to enter it safely.

```bash
A=(-H "Authorization: Bearer $ADMIN")
J=(-H 'Content-Type: application/json')
```

Creates reusable authorization and JSON headers.

```bash
curl -fsS "$BASE/health"
```

Checks that the API is running. Expected: `{"status":"ok"}`.

```bash
PLAN=$(curl -fsS "${A[@]}" -X POST "$BASE/plans" | jq -r .plan_id)
```

Creates a plan and saves its ID. It does not apply changes.

```bash
curl -fsS "${A[@]}" "$BASE/plans/$PLAN" | jq
```

Displays the proposed changes. For an empty topology, expect
`no_changes: false` and `openflow-policy:current`.

## 3. Approve and verify

```bash
curl -fsS "${A[@]}" "${J[@]}" -X POST "$BASE/plans/$PLAN/apply" \
  -d '{"approved":true}' | jq
```

Approves and applies the plan. Expect `verification.matches: true`.

```bash
curl -fsS "${A[@]}" "$BASE/verification" | jq
```

Independently compares runtime with desired state. Expect `matches: true`.

```bash
curl -fsS "${A[@]}" "$BASE/health/canary" | jq
```

Shows live canary health. Initial peers are `csnet-PC1 -> csnet-PC2`,
`grab-PC1 -> grab-PC2`, and `CAM1 -> DOOR1`.

```bash
PLAN=$(curl -fsS "${A[@]}" -X POST "$BASE/plans" | jq -r .plan_id)
```

Creates another plan from unchanged state.

```bash
curl -fsS "${A[@]}" "$BASE/plans/$PLAN" | jq
```

Expect `no_changes: true` and an empty `changes` list.

## 4. Canary: show an intentional ACL versus an actual fault

The canary is part of C4's safe-change workflow. It checks live connectivity
and reports failures; it does not treat every declared block as an error.

```bash
curl -fsS "${A[@]}" "${J[@]}" -X POST "$BASE/acls" \
  -d '{"name":"demo-intended-block","src":"csnet-PC1","dst":"csnet-PC2","action":"block"}' \
  > /tmp/c4-demo-acl.json
```

Creates and previews an intentional ACL block. It does not apply it yet.

```bash
PLAN=$(jq -r .plan.plan_id /tmp/c4-demo-acl.json)
```

Extracts the plan ID.

```bash
curl -fsS "${A[@]}" "${J[@]}" -X POST "$BASE/plans/$PLAN/apply" \
  -d '{"approved":true}' | jq
```

Approves the ACL. The canary should remain healthy and switch `csnet-PC1`'s
probe to `csnet-PC3` if allowed. The ACL is not rolled back: it is
intentional. The normal `csnet-PC1 -> csnet-PC3` ACL in the example blocks
TCP port 80, not ICMP ping.

```bash
curl -fsS "${A[@]}" -X DELETE "$BASE/acls/demo-intended-block" \
  > /tmp/c4-demo-remove.json
```

Previews removal of the intentional ACL so the original canary target returns.

```bash
PLAN=$(jq -r .plan.plan_id /tmp/c4-demo-remove.json)
```

Extracts the removal plan ID.

```bash
curl -fsS "${A[@]}" "${J[@]}" -X POST "$BASE/plans/$PLAN/apply" \
  -d '{"approved":true}' | jq
```

Restores the original ACL state. The canary should return to `csnet-PC2`.

### Demonstrate an actual connectivity failure

```bash
PID=$(docker inspect -f '{{.State.Pid}}' csnet-PC1)
```

Finds the host's process ID so its network namespace can be inspected.

```bash
IFACE=$(sudo nsenter -t "$PID" -n ip -br addr |
  awk '/^v/{split($1,a,"@"); print a[1]}')
```

Finds the Teras veth on `csnet-PC1`, excluding loopback.

```bash
sudo nsenter -t "$PID" -n ip link set "$IFACE" down
```

Creates a controlled live fault. It is not an ACL and does not change intent.
The canary should report `csnet-PC1` degraded; `grab-PC1` and `CAM1` should
stay healthy.

```bash
curl -sS -H "Authorization: Bearer $ADMIN" "$BASE/health/canary" | jq
```

Reads the live canary result. HTTP 503 is expected while the host is degraded.

```bash
curl -fsS "${A[@]}" "$BASE/verification" | jq
```

Compares runtime to intent. It should report drift for `openflow-policy:current`.

```bash
sudo nsenter -t "$PID" -n ip link set "$IFACE" up
```

Restores the manually changed link. The next canary check should show recovery.

### What happens after an approved change?

For a nonempty approved plan, the API checks the canary after applying. If
it is degraded and a topology has already been built, C4 attempts to restore
the last successfully applied intent and rechecks. It returns HTTP 503 and
reports rollback success/failure. A periodic alert alone does not roll back.
Intentional ACL blocks are excluded from probe selection as shown above.

## 5. Stop the network

In terminal 1, press `Ctrl+C`. The API shuts down its managed topology.

```bash
sudo docker ps -a --filter label=teras.managed=true
```

Confirms no managed containers remain. The pre-existing management network
may remain empty; that does not mean the topology is still running.
