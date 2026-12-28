# C6 Evidence: Flood (DDoS) Protection


## 1. Test setup

| Item | Value |
| --- | --- |
| Attacker | `grab-PC1` (`10.16.0.1`, on switch `S1`) |
| Victim | `grab-PC2` (`10.16.0.2`) |
| Flood | ICMP ping flood for 3 seconds, sent with `flood_test.py` (uses `hping3 --icmp --flood`) |
| Limits (`teras:flood-protection`) | 1000 new requests per second, burst 100, block 60 seconds |

## 2. Summary

| Step | What happened | Result |
| --- | --- | --- |
| 1 | `grab-PC1` pings `grab-PC2` before the attack | ✅ 2/2 replies |
| 2 | `grab-PC1` floods `grab-PC2` for 3 seconds | 🚫 Blocked, at about 216,762 packets/s |
| 3 | `grab-PC1` pings `grab-PC2` during the block | ❌ 0/2 replies |
| 4 | Block ends after 60 seconds | 🔓 Unblocked, 897,549 packets dropped |
| 5 | `grab-PC1` pings `grab-PC2` again | ✅ 2/2 replies |

## 3. Step 1: Before the attack

`grab-PC1` can reach `grab-PC2` normally:

```console
# docker exec grab-PC1 ping -c 2 10.16.0.2
PING 10.16.0.2 (10.16.0.2): 56 data bytes
64 bytes from 10.16.0.2: seq=0 ttl=64 time=2.669 ms
64 bytes from 10.16.0.2: seq=1 ttl=64 time=4.024 ms

--- 10.16.0.2 ping statistics ---
2 packets transmitted, 2 packets received, 0% packet loss
round-trip min/avg/max = 2.669/3.346/4.024 ms
```

## 4. Step 2: Flood from `grab-PC1` to `grab-PC2`

```console
# .venv/bin/python flood_test.py grab-PC1 grab-PC2
[1] Before: grab-PC1 -> grab-PC2 (10.16.0.2): reply
[2] Flooding for 3 second(s)...
[3] After:  grab-PC1 -> grab-PC2 (10.16.0.2): NO reply
```

The `main.py` terminal shows the flood was detected and `grab-PC1` was blocked:

```text
Exit [y/n]?
[C6] grab-PC1 (10.16.0.1) on S1 BLOCKED for 60s, about 216762 packets/s
```

## 5. Step 3: During the block

`grab-PC1` can no longer reach `grab-PC2`:

```console
# docker exec grab-PC1 ping -c 2 10.16.0.2
PING 10.16.0.2 (10.16.0.2): 56 data bytes

--- 10.16.0.2 ping statistics ---
2 packets transmitted, 0 packets received, 100% packet loss
```

## 6. Step 4: Block ends after 60 seconds

The block expires by itself. No one has to remove it by hand:

```text
[C6] grab-PC1 (10.16.0.1) on S1 UNBLOCKED, 897549 packets dropped
```

## 7. Step 5: After the block

`grab-PC1` can reach `grab-PC2` again:

```console
# docker exec grab-PC1 ping -c 2 10.16.0.2
PING 10.16.0.2 (10.16.0.2): 56 data bytes
64 bytes from 10.16.0.2: seq=0 ttl=64 time=4.167 ms
64 bytes from 10.16.0.2: seq=1 ttl=64 time=1.638 ms

--- 10.16.0.2 ping statistics ---
2 packets transmitted, 2 packets received, 0% packet loss
round-trip min/avg/max = 1.638/2.902/4.167 ms
```

## 8. Conclusion

- The flood from `grab-PC1` was detected and blocked automatically, without any manual step.
- While blocked, `grab-PC1` could not reach `grab-PC2`.
- After 60 seconds the block expired by itself, and normal traffic worked again.

The subsequent [C4 curveball evidence](../curveball/curveball-evidence.md) tests
short busy/quiet versus sustained excess with scaled limits, a separate
canary, and independent health checks for hosts sharing `10.16.0.1`.
