# C6 Evidence: Port-Based ACL Enforcement

## 1. Test Setup

**ACL rules** (`config/intent.yaml`). These block `csnet-PC1` from reaching `csnet-PC2` on TCP ports 22 and 80:

```yaml
teras:acls:
  - src: csnet-PC1
    dst: csnet-PC2
    action: block
    protocol: tcp
    src-port: any
    dst-port: 22
  - src: csnet-PC1
    dst: csnet-PC2
    action: block
    protocol: tcp
    src-port: any
    dst-port: 80
```

**Listeners.** To make sure the connections would succeed if the ACL were not there, listeners were started on `csnet-PC2` for both ports:

```
docker exec -d csnet-PC2 nc -l -p 80
docker exec -d csnet-PC2 nc -l -p 22
```

## 2. Result: Blocked Ports (TCP 22 and 80)

`csnet-PC1` tries to connect to both ports. Both attempts time out because the ACL drops the packets:

```
docker exec csnet-PC1 nc -w 2 -zv 10.16.0.2 80
nc: 10.16.0.2 (10.16.0.2:80): Operation timed out

docker exec csnet-PC1 nc -w 2 -zv 10.16.0.2 22
nc: 10.16.0.2 (10.16.0.2:22): Operation timed out
```

## 3. Result: Non-TCP Traffic Still Allowed (ICMP)

The rules match TCP only, so ping from `csnet-PC1` to `csnet-PC2` still works:

```
docker exec csnet-PC1 ping 10.16.0.2
PING 10.16.0.2 (10.16.0.2): 56 data bytes
64 bytes from 10.16.0.2: seq=0 ttl=64 time=0.108 ms
64 bytes from 10.16.0.2: seq=1 ttl=64 time=0.095 ms
64 bytes from 10.16.0.2: seq=2 ttl=64 time=0.217 ms
64 bytes from 10.16.0.2: seq=3 ttl=64 time=0.336 ms
```