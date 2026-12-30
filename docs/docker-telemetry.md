# Running Teras Hub and Grafana

Use a dedicated Linux VM with rootful Docker Engine and the Compose plugin. The API controls the Docker daemon, uses the host PID and network namespaces, and has NET_ADMIN, SYS_ADMIN and SYS_PTRACE. Treat access to the API or this container as host administration. Keep the VM on a trusted network. Only the API gets the Docker socket. The API listens on host loopback port 8000 and Grafana on loopback port 3000. Loki and Alloy use the private Compose network.

**Run one topology owner per daemon.** The existing network shutdown code can stop other containers with the `teras.managed=true` label. Check `sudo docker ps -a --filter label=teras.managed=true` before starting. Never run a second API worker or an interactive topology alongside the API. Restarting or recreating the API can tear down its topology. ONOS publishes ports 8181, 6653 and 8101 using the project's existing settings.

## Start on Ubuntu

Use these commands for a fresh lab in one Bash session at the repository root. If a topology is already running, skip to the dashboards. Check Docker Engine, Compose, Buildx and OVS support first. The example mounts `config/intent.yaml.example` read-only. To use your own file, add `TERAS_INTENT=./config/intent.yaml` after `sudo env`.

The tested Ubuntu lab used two optional settings. The second Compose file disables AppArmor confinement for the API. Use it only on an isolated lab VM that requires it. Otherwise omit `-f compose.ubuntu.yaml`. The example opts into C5 repairs. Set `TERAS_AUTO_REPAIR=false` for the default read-only monitor.

```bash
sudo docker ps -a --filter label=teras.managed=true
sudo docker compose version
sudo docker buildx version
```

If any managed containers appear, check who owns them. Continue only on an unused lab daemon.

```bash
teras_compose() {
    sudo env TERAS_AUTO_REPAIR=true docker compose -f compose.yaml -f compose.ubuntu.yaml "$@"
}
teras_compose config -q
teras_compose build teras-api
```

## API authentication

Create the login file, then set your own `admin` and `reader` passwords in it.

```bash
cp config/api-accounts.yaml.example config/api-accounts.yaml
```

Compose mounts this file read-only and will not start the API without it. The
API also refuses to start while a password is empty. The file is gitignored:
never commit it. Once the API is running, log in to get a token that lasts one
hour.

```bash
curl -sS -X POST http://127.0.0.1:8000/auth/login \
  -H 'Content-Type: application/json' \
  -d '{"username":"admin","password":"YOUR_ADMIN_PASSWORD"}'
```

After changing a password, recreate the API container, which can tear down a
running topology.

Tokens from `python api.py --create-tokens` still work. Their hashes stay in
`/app/config/api-tokens.yaml` within the persistent runtime volume.

| Role | Permissions |
|---|---|
| Anonymous | GET /health, POST /auth/login |
| Reader | Read-only network operations |
| Admin | All operations, including plan approval and audit access |

The API audit log is stored in `/app/logs/audit.log` using a separate
persistent volume. Alloy does not collect this audit log. Live canary
transitions and rollback outcomes are separately written to the telemetry
events stream, so they can be displayed without exposing the audit log.

Grafana login credentials are independent of API tokens.

Start the services.

```bash
teras_compose up -d
teras_compose ps
curl -fsS --retry 5 --retry-connrefused --retry-delay 2 http://127.0.0.1:8000/health
```

The image includes the project's pinned Python dependencies, the IETF modules installed by pyang, and network utilities. The build runs `python main.py --verify`. The Docker host still needs the kernel features in [the project prerequisites](../README.md). For kernel OVS, load the module on the VM before startup. Userspace OVS needs a working TUN device. The topology uses separate Alpine, OVS and ONOS containers. Ensure `alpine:latest` and `onosproject/onos:latest` are available on that daemon and architecture. The first OVS build needs network access.

## Preview, review and apply

Creating and applying plans requires administrator privileges.
Log in as `admin` and enter the `access_token` in the same Bash session.

```bash
read -rsp 'Admin token > ' TERAS_ADMIN_TOKEN
printf '\n'

teras_api() {
    printf 'Authorization: Bearer %s\n' "${TERAS_ADMIN_TOKEN:?Enter admin token first}" | curl -fsS -H @- "$@"
}
```

Preview the proposed changes.

```bash
teras_api -X POST http://127.0.0.1:8000/plans
```

Review the returned changes and the selected intent. Only after approval, substitute the actual plan ID below. See the [API guide](api.md) for stale plans and verification.

```bash
teras_api -X POST http://127.0.0.1:8000/plans/PLAN_ID/apply \
  -H 'Content-Type: application/json' -d '{"approved":true}'
teras_api http://127.0.0.1:8000/verification
unset TERAS_ADMIN_TOKEN
```

Check `verification.matches`. A successful HTTP response can still report drift. No topology is created just by launching Compose. Before a successful OpenFlow build, the summary is zero and the port panels are empty. Static mode has no OpenFlow switch/port metrics, but live canary host health is available when configured.

The first preview may show empty runtime link lists. Review the mounted intent, links and ACLs before approval. After applying, expect `matches: true` and `differences: []`. A second plan should return `no_changes: true`. Do not apply it again. The example has 11 topology containers, 3 online switches and 13 active ports.

## See the dashboards

On the Mac, substitute the VM account and host.

```bash
ssh -N -o ExitOnForwardFailure=yes -L 13000:127.0.0.1:3000 -L 18000:127.0.0.1:8000 user@VM_IP
```

Open [Network overview](http://localhost:13000/d/teras-network) or [API overview](http://localhost:13000/d/teras-api). On a fresh Grafana volume sign in with `admin` / `admin` and change the password. The dashboards are file-provisioned under **Teras Hub**. Edit their [JSON sources](../observability/grafana/dashboards) to persist changes.

* The first four totals cover the entire managed topology. Switch and port selectors filter the detail panels. A missing switch reports OFFLINE. Failures to read a running switch report UNREACHABLE. Unknown port state is counted separately from administrative DOWN and carrier LINK_DOWN.
* Default collection waits five seconds between passes. Set `TERAS_SAMPLE_SECONDS` to 1–30. Rates use elapsed monotonic time and consecutive packet counts. A new topology, missing counter or reset needs another reading. The panels look back 45 seconds at each point. Brief transitions between polls can be missed.
* With `TERAS_AUTO_REPAIR=true`, the API uses the C5 one-second loop and existing confirmation, identity and cooldown checks. Only a later UP observation counts as restored. Do not run standalone C5 concurrently. Recovery records belong to the integrated monitor. The original CLI still writes to its own console.
* The API dashboard shows HTTP errors (4xx and 5xx), time to response headers, route templates and apply outcomes. A rejected request, failed apply, verification error and verified drift are distinct. Telemetry omits request bodies, query strings, plan IDs and actual ACL names.
* The Network overview dashboard includes **Live canary health**, **Canary alerts** and **Canary rollback outcomes**. Health samples expire after 45 seconds without a sample; transition alerts remain in Loki. Host and tenant labels identify the affected canary without indexing request IDs.
* To generate traffic on the example topology use `sudo docker exec csnet-PC1 ping -c 15 10.16.0.2`. Check both RX and TX panels after two collection cycles.

## Check automatic recovery

On a disposable example topology, verify that `v3-S1` is the healthy host port for csnet-PC1. Select S1 and v3-S1 in Grafana. Only interrupt that port when the lab can tolerate a brief outage.

```bash
sudo docker exec S1 ovs-ofctl -O OpenFlow13 show br0
```

After confirming the port, issue the following once with C5 enabled.

```bash
sudo docker exec S1 ovs-ofctl -O OpenFlow13 mod-port br0 v3-S1 down
sleep 10
sudo docker exec S1 ovs-ofctl -O OpenFlow13 show br0
teras_compose exec -T teras-api tail -n 10 /var/log/teras/events.log
```

Look for DOWN, requested, UP and restored in chronological order. If the port remains down, restore it manually with `sudo docker exec S1 ovs-ofctl -O OpenFlow13 mod-port br0 v3-S1 up`. Verify connectivity with the ping above.

## Storage and troubleshooting

### API authentication troubleshooting

- HTTP 401 indicates a wrong login, or a missing, invalid or expired token. Log in again.
- HTTP 403 indicates insufficient permissions or an unapproved plan.
- If the API fails to start, check the login file, token file and audit log permissions.
- Use the same Compose project to retain credentials and audit records.
- Removing persistent volumes will also remove stored credentials and audit history.

```bash
teras_compose logs --tail 50 teras-api
```

### Monitoring troubleshooting

If current panels are empty, compare `date -u` on the Mac and VM with the UTC timestamps in network.log. With Chrony, inspect `chronyc tracking` and `chronyc sources -v`. A clock offset can hide fresh data from the 45-second queries.

The flow comparison in `openflow_network.py` normalizes hexadecimal EtherType values. Without this, equivalent IPv4 forms such as `0x800` and `0x0800` can report false drift. The regression cases in `tests/test_flow_hash.py` also check that a changed EtherType or TCP port still produces a different hash.

The API writes newline-delimited JSON in `/var/log/teras`. Each of network.log, events.log and api.log rotates at 10 MiB with three backups. Alloy tails active files read-only and persists its positions. Loki retains logs for seven days. Docker volumes also persist Grafana settings and the running configuration. Plans and API intent registrations remain in memory as in the original project.

```bash
teras_compose exec -T teras-api tail -n 5 /var/log/teras/network.log
teras_compose logs --tail 30 teras-api alloy loki grafana
```

In Grafana Explore select **Teras Loki** and query `{job="teras"}` or `{job="teras",kind="port"} | json`. Allow time for file discovery and the first scrape. The API does not wait for Grafana or Loki. Logs can be lost if an outage exceeds buffering or file retention. Stop the stack with `teras_compose down`, which retains named volumes.

## Other entry points and tests

The same image supports the CLI. Run `teras_compose stop teras-api` before starting an interactive CLI topology. This removes the active lab topology. Start supporting commands in a second terminal while that topology is live. They share the runtime volume.

```bash
teras_compose run --rm teras-api python main.py
# Second terminal, choose the required command
teras_compose run --rm teras-api python monitoring.py
teras_compose run --rm teras-api python measure_acl.py --help
```

For regression tests, use an isolated container without host capabilities or the socket.

```bash
sudo docker build -t teras-local-tests .
sudo docker run --rm --network none teras-local-tests python -m unittest discover -s tests
```

For a source checkout outside Compose, the original `python api.py` command keeps telemetry off. To enable it, set `TERAS_LOG_DIR` to a writable directory before starting Python. Alloy needs read access to that same directory if running separately.
