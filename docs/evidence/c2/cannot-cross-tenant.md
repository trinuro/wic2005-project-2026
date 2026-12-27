The default network is as shown as below. CSNET tenant has 3 hosts, from 10.16.0.1 to .3. Grab tenant has 2 hosts, 10.16.0.1 and 10.16.0.2. Finally, the building tenant has 2 hosts, 10.16.0.1 and 10.16.0.2.
![network.png](network.png)

First, we will build the network simply using main.py
```
.env/bin/python main.py
```
Output:
```
[+] Created dual-stack management network 'teras-of-mgmt' (10.0.0.0/24, 2001:2616::/64)
[+] Starting ONOS controller 'teras-onos'...
[+] ONOS ready at 10.0.0.2:6653 (REST :8181)
[+] Built S1 (bridge) [10.0.0.3, 2001:2616::3], ID: d97228bf
[+] Built S2 (bridge) [10.0.0.4, 2001:2616::4], ID: 4427db66
[+] Built S3 (bridge) [10.0.0.5, 2001:2616::5], ID: af06d4e6
[+] Built csnet-PC1 (host), ID: c6cb039f
[+] Built csnet-PC2 (host), ID: 4179e2ef
[+] Built csnet-PC3 (host), ID: aa225cb5
[+] Built grab-PC1 (host), ID: 342f1df3
[+] Built grab-PC2 (host), ID: c00fd28c
[+] Built CAM1 (host), ID: ea2db7ae
[+] Built DOOR1 (host), ID: a52be08a
[+] Configured OVS br0 on S1 (DPID of:0000000000000001, datapath=system)
[+] Configured OVS br0 on S2 (DPID of:0000000000000002, datapath=system)
[+] Configured OVS br0 on S3 (DPID of:0000000000000003, datapath=system)
[+] Wired OpenFlow switch link S1:v0-S1 <-> S2:v0-S2
[+] Wired OpenFlow switch link S1:v1-S1 <-> S3:v1-S3
[+] Wired OpenFlow switch link S3:v2-S3 <-> S2:v2-S2
[+] Wired csnet-PC1 (da:d0:34:8e:24:55) -> S1:v3-S1 [tenant=csnet]
[+] Wired csnet-PC2 (5a:b9:b4:31:59:38) -> S2:v4-S2 [tenant=csnet]
[+] Wired csnet-PC3 (22:bd:44:f0:e2:61) -> S3:v5-S3 [tenant=csnet]
[+] Wired grab-PC1 (56:f8:3d:58:7e:8b) -> S1:v6-S1 [tenant=grab]
[+] Wired grab-PC2 (92:32:88:08:65:34) -> S2:v7-S2 [tenant=grab]
[+] Wired CAM1 (4a:46:c4:5a:c8:4f) -> S1:v8-S1 [tenant=building]
[+] Wired DOOR1 (32:e8:ff:5d:c8:57) -> S3:v9-S3 [tenant=building]
[+] C6 flood protection on 7 host(s): over 1000 new requests/s (burst 100) is blocked for 60s
[+] Installed 56 OpenFlow rules via ONOS
[+] Dump running config to config/running_config.txt
Exit [y/n]?
```

We verify that two hosts in the same tenant can ping each other.
```
sudo docker exec csnet-PC1 ping -c 2 10.16.0.3
PING 10.16.0.3 (10.16.0.3): 56 data bytes
64 bytes from 10.16.0.3: seq=0 ttl=64 time=2.074 ms
64 bytes from 10.16.0.3: seq=1 ttl=64 time=0.395 ms

--- 10.16.0.3 ping statistics ---
2 packets transmitted, 2 packets received, 0% packet loss
round-trip min/avg/max = 0.395/1.234/2.074 ms
```

To verify that two hosts in different tenant cannot ping each other, from grab-pc2 ping csnet-pc3.
```
sudo docker exec grab-PC2 ping -c 2 10.16.0.3                                                                                                                                                                                                     
PING 10.16.0.3 (10.16.0.3): 56 data bytes

--- 10.16.0.3 ping statistics ---
2 packets transmitted, 0 packets received, 100% packet loss
```
