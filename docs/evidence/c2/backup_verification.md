Start openflow network
```
.env/bin/python main.py 
```

Verify baseline ping when S1->S2 direct link is still online
```
sudo docker exec csnet-PC1 ping -c 2 10.16.0.2
[sudo] password for kali: 
PING 10.16.0.2 (10.16.0.2): 56 data bytes
64 bytes from 10.16.0.2: seq=0 ttl=64 time=2.329 ms
64 bytes from 10.16.0.2: seq=1 ttl=64 time=0.208 ms

--- 10.16.0.2 ping statistics ---
2 packets transmitted, 2 packets received, 0% packet loss
round-trip min/avg/max = 0.208/1.268/2.329 ms
```

```
sudo docker exec S1 ovs-ofctl -O OpenFlow13 dump-flows br0 | grep "in_port="
 cookie=0xb30000c970168d, duration=82.202s, table=0, n_packets=0, n_bytes=0, send_flow_rem priority=45000,tcp,in_port=3,dl_src=06:a1:f5:d8:af:f4,dl_dst=6e:45:ed:1a:a8:25,tp_dst=80 actions=drop
 cookie=0xb300002cafdc8c, duration=82.202s, table=0, n_packets=0, n_bytes=0, send_flow_rem priority=45000,tcp6,in_port=3,dl_src=06:a1:f5:d8:af:f4,dl_dst=6e:45:ed:1a:a8:25,tp_dst=80 actions=drop
 cookie=0xb30000908faaa1, duration=82.202s, table=0, n_packets=0, n_bytes=0, send_flow_rem priority=42000,in_port=4,dl_src=46:05:b1:f1:93:31,dl_dst=8a:39:89:b4:12:10 actions=output:1
 cookie=0xb30000d6d63fdd, duration=82.202s, table=0, n_packets=0, n_bytes=0, send_flow_rem priority=42000,in_port=1,dl_src=8a:39:89:b4:12:10,dl_dst=46:05:b1:f1:93:31 actions=output:4
 cookie=0xb3000090f9f1c6, duration=82.202s, table=0, n_packets=0, n_bytes=0, send_flow_rem priority=41000,in_port=5,dl_src=9a:a8:c4:99:bd:3d,dl_dst=ff:ff:ff:ff:ff:ff actions=output:1,output:2
 cookie=0xb300001f93620a, duration=82.202s, table=0, n_packets=0, n_bytes=0, send_flow_rem priority=41000,in_port=1,dl_src=6e:23:b8:89:f4:4b,dl_dst=ff:ff:ff:ff:ff:ff actions=output:3,output:2
 cookie=0xb30000475c3ae6, duration=82.202s, table=0, n_packets=4, n_bytes=280, send_flow_rem priority=42000,in_port=1,dl_src=6e:23:b8:89:f4:4b,dl_dst=06:a1:f5:d8:af:f4 actions=output:3
 cookie=0xb300009c525be0, duration=82.202s, table=0, n_packets=0, n_bytes=0, send_flow_rem priority=42000,in_port=2,dl_src=9a:e6:47:64:27:9e,dl_dst=9a:a8:c4:99:bd:3d actions=output:5
 cookie=0xb30000944c76b9, duration=82.202s, table=0, n_packets=0, n_bytes=0, send_flow_rem priority=42000,in_port=3,dl_src=06:a1:f5:d8:af:f4,dl_dst=6e:45:ed:1a:a8:25 actions=output:2
 cookie=0xb300004588388e, duration=82.202s, table=0, n_packets=3, n_bytes=238, send_flow_rem priority=42000,in_port=3,dl_src=06:a1:f5:d8:af:f4,dl_dst=6e:23:b8:89:f4:4b actions=output:1
 cookie=0xb300004e09097c, duration=82.202s, table=0, n_packets=0, n_bytes=0, send_flow_rem priority=41000,in_port=1,dl_src=8a:39:89:b4:12:10,dl_dst=ff:ff:ff:ff:ff:ff actions=output:4,output:2
 cookie=0xb3000076727524, duration=82.202s, table=0, n_packets=0, n_bytes=0, send_flow_rem priority=42000,in_port=5,dl_src=9a:a8:c4:99:bd:3d,dl_dst=9a:e6:47:64:27:9e actions=output:2
 cookie=0xb30000231f27e8, duration=82.202s, table=0, n_packets=0, n_bytes=0, send_flow_rem priority=41000,in_port=2,dl_src=9a:e6:47:64:27:9e,dl_dst=ff:ff:ff:ff:ff:ff actions=output:5,output:1
 cookie=0xb300008669ed5d, duration=82.202s, table=0, n_packets=0, n_bytes=0, send_flow_rem priority=42000,in_port=2,dl_src=6e:45:ed:1a:a8:25,dl_dst=06:a1:f5:d8:af:f4 actions=output:3
 cookie=0xb300002c194a12, duration=82.202s, table=0, n_packets=0, n_bytes=0, send_flow_rem priority=41000,in_port=4,dl_src=46:05:b1:f1:93:31,dl_dst=ff:ff:ff:ff:ff:ff actions=output:1,output:2
 cookie=0xb300006b7b2474, duration=82.202s, table=0, n_packets=1, n_bytes=42, send_flow_rem priority=41000,in_port=3,dl_src=06:a1:f5:d8:af:f4,dl_dst=ff:ff:ff:ff:ff:ff actions=output:1,output:2
 cookie=0xb30000af157e28, duration=82.202s, table=0, n_packets=0, n_bytes=0, send_flow_rem priority=41000,in_port=2,dl_src=6e:45:ed:1a:a8:25,dl_dst=ff:ff:ff:ff:ff:ff actions=output:3,output:1
 cookie=0xb300001b6a2e53, duration=82.202s, table=0, n_packets=5, n_bytes=390, send_flow_rem priority=100,icmp6,in_port=4,dl_src=46:05:b1:f1:93:31 actions=output:1,output:2
 cookie=0xb3000032775f1e, duration=82.202s, table=0, n_packets=4, n_bytes=280, send_flow_rem priority=100,icmp6,in_port=5,dl_src=9a:a8:c4:99:bd:3d actions=output:1,output:2
 cookie=0xb30000716a9aa6, duration=82.202s, table=0, n_packets=4, n_bytes=280, send_flow_rem priority=100,icmp6,in_port=2,dl_src=9a:e6:47:64:27:9e actions=output:5,output:1
 cookie=0xb300008b8362a8, duration=82.202s, table=0, n_packets=4, n_bytes=280, send_flow_rem priority=100,icmp6,in_port=3,dl_src=06:a1:f5:d8:af:f4 actions=output:1,output:2
 cookie=0xb3000067b94a35, duration=82.202s, table=0, n_packets=4, n_bytes=280, send_flow_rem priority=100,icmp6,in_port=2,dl_src=6e:45:ed:1a:a8:25 actions=output:3,output:1
 cookie=0xb30000688ca91f, duration=82.202s, table=0, n_packets=4, n_bytes=280, send_flow_rem priority=100,icmp6,in_port=1,dl_src=8a:39:89:b4:12:10 actions=output:4,output:2
 cookie=0xb300007eaf4ffe, duration=82.202s, table=0, n_packets=4, n_bytes=280, send_flow_rem priority=100,icmp6,in_port=1,dl_src=6e:23:b8:89:f4:4b actions=output:3,output:2
```

Break the s1<->s2 veth pair to simulate broken connection.
```
sudo docker exec S1 ip link del v0-S1
```

We immediately see changes in the routes
```
[!] OpenFlow link change detected (removed=[('S1', 'S2'), ('S2', 'S1')], added=[]); resyncing OpenFlow rules...
[+] Installed 64 OpenFlow rules via ONOS
```

Ping again. It should use the backup path.
```
sudo docker exec csnet-PC1 ping -c 2 10.16.0.2                              
PING 10.16.0.2 (10.16.0.2): 56 data bytes
64 bytes from 10.16.0.2: seq=0 ttl=64 time=1.461 ms
64 bytes from 10.16.0.2: seq=1 ttl=64 time=0.224 ms

--- 10.16.0.2 ping statistics ---
2 packets transmitted, 2 packets received, 0% packet loss
round-trip min/avg/max = 0.224/0.842/1.461 ms

```
