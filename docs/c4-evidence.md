sudo .env/bin/python main.py --reconcile -f config/intent.yaml
CREATE container:CAM1: null -> {"kind": "host", "name": "CAM1"}
CREATE container:DOOR1: null -> {"kind": "host", "name": "DOOR1"}
CREATE container:S1: null -> {"kind": "bridge", "name": "S1"}
CREATE container:S2: null -> {"kind": "bridge", "name": "S2"}
CREATE container:S3: null -> {"kind": "bridge", "name": "S3"}
CREATE container:csnet-PC1: null -> {"kind": "host", "name": "csnet-PC1"}
CREATE container:csnet-PC2: null -> {"kind": "host", "name": "csnet-PC2"}
CREATE container:csnet-PC3: null -> {"kind": "host", "name": "csnet-PC3"}
CREATE container:grab-PC1: null -> {"kind": "host", "name": "grab-PC1"}
CREATE container:grab-PC2: null -> {"kind": "host", "name": "grab-PC2"}
CREATE dummy:S1: null -> {"interface": "S1-d0", "ipv4_address": "10.0.0.1/32", "ipv6_address": "2001:2616::1/128"}
CREATE dummy:S2: null -> {"interface": "S2-d0", "ipv4_address": "10.0.0.2/32", "ipv6_address": "2001:2616::2/128"}
CREATE dummy:S3: null -> {"interface": "S3-d0", "ipv4_address": "10.0.0.3/32", "ipv6_address": "2001:2616::3/128"}
CREATE bridge:building:S1: null -> {"interface": "br_building_S1", "switch":
"S1", "tenant": "building"}
CREATE bridge:building:S2: null -> {"interface": "br_building_S2", "switch":
"S2", "tenant": "building"}
CREATE bridge:building:S3: null -> {"interface": "br_building_S3", "switch":
"S3", "tenant": "building"}
CREATE bridge:csnet:S1: null -> {"interface": "br_csnet_S1", "switch": "S1",
"tenant": "csnet"}
CREATE bridge:csnet:S2: null -> {"interface": "br_csnet_S2", "switch": "S2",
"tenant": "csnet"}
CREATE bridge:csnet:S3: null -> {"interface": "br_csnet_S3", "switch": "S3",
"tenant": "csnet"}
CREATE bridge:grab:S1: null -> {"interface": "br_grab_S1", "switch": "S1", "tenant": "grab"}
CREATE bridge:grab:S2: null -> {"interface": "br_grab_S2", "switch": "S2", "tenant": "grab"}
CREATE bridge:grab:S3: null -> {"interface": "br_grab_S3", "switch": "S3", "tenant": "grab"}
CREATE host-link:CAM1: null -> {"bridge": "br_building_S1", "host": "CAM1", "host_interface": "v8-CAM1", "ipv4_address": "10.16.0.1/24", "ipv6_address": "fd00:2616::1/64", "switch": "S1", "switch_interface": "v8-S1", "tenant": "building"}
CREATE host-link:DOOR1: null -> {"bridge": "br_building_S3", "host": "DOOR1", "host_interface": "v9-DOOR1", "ipv4_address": "10.16.0.2/24", "ipv6_address": "fd00:2616::2/64", "switch": "S3", "switch_interface": "v9-S3", "tenant": "building"}
CREATE host-link:csnet-PC1: null -> {"bridge": "br_csnet_S1", "host": "csnet-PC1", "host_interface": "v3-csnet-PC1", "ipv4_address": "10.16.0.1/24", "ipv6_address": "fd00:2616::1/64", "switch": "S1", "switch_interface": "v3-S1", "tenant": "csnet"}
CREATE host-link:csnet-PC2: null -> {"bridge": "br_csnet_S2", "host": "csnet-PC2", "host_interface": "v4-csnet-PC2", "ipv4_address": "10.16.0.2/24", "ipv6_address": "fd00:2616::2/64", "switch": "S2", "switch_interface": "v4-S2", "tenant": "csnet"}
CREATE host-link:csnet-PC3: null -> {"bridge": "br_csnet_S3", "host": "csnet-PC3", "host_interface": "v5-csnet-PC3", "ipv4_address": "10.16.0.3/24", "ipv6_address": "fd00:2616::3/64", "switch": "S3", "switch_interface": "v5-S3", "tenant": "csnet"}
CREATE host-link:grab-PC1: null -> {"bridge": "br_grab_S1", "host": "grab-PC1", "host_interface": "v6-grab-PC1", "ipv4_address": "10.16.0.1/24", "ipv6_address": "fd00:2616::1/64", "switch": "S1", "switch_interface": "v6-S1", "tenant": "grab"}
CREATE host-link:grab-PC2: null -> {"bridge": "br_grab_S2", "host": "grab-PC2", "host_interface": "v7-grab-PC2", "ipv4_address": "10.16.0.2/24", "ipv6_address": "fd00:2616::2/64", "switch": "S2", "switch_interface": "v7-S2", "tenant": "grab"}
CREATE switch-link:S1:S2: null -> {"dst": "S2", "dst_interface": "v0-S2", "dst_ipv4": "10.0.0.130/30", "dst_ipv6": "2001:2616:0:1::2/64", "src": "S1", "src_interface": "v0-S1", "src_ipv4": "10.0.0.129/30", "src_ipv6": "2001:2616:0:1::1/64"}
CREATE switch-link:S1:S3: null -> {"dst": "S3", "dst_interface": "v1-S3", "dst_ipv4": "10.0.0.134/30", "dst_ipv6": "2001:2616:0:2::2/64", "src": "S1", "src_interface": "v1-S1", "src_ipv4": "10.0.0.133/30", "src_ipv6": "2001:2616:0:2::1/64"}
CREATE switch-link:S3:S2: null -> {"dst": "S2", "dst_interface": "v2-S2", "dst_ipv4": "10.0.0.138/30", "dst_ipv6": "2001:2616:0:3::2/64", "src": "S3", "src_interface": "v2-S3", "src_ipv4": "10.0.0.137/30", "src_ipv6": "2001:2616:0:3::1/64"}
CREATE vxlan:building:S1: null -> {"interface": "vxl_buildingS1", "local_ipv4": "10.0.0.1", "local_ipv6": "2001:2616::1", "peers": {"S2": {"ipv4": "10.0.0.2", "ipv6": "2001:2616::2"}, "S3": {"ipv4": "10.0.0.3", "ipv6": "2001:2616::3"}}, "switch": "S1", "tenant": "building", "vni": 102}
CREATE vxlan:building:S2: null -> {"interface": "vxl_buildingS2", "local_ipv4": "10.0.0.2", "local_ipv6": "2001:2616::2", "peers": {"S1": {"ipv4": "10.0.0.1", "ipv6": "2001:2616::1"}, "S3": {"ipv4": "10.0.0.3", "ipv6": "2001:2616::3"}}, "switch": "S2", "tenant": "building", "vni": 102}
CREATE vxlan:building:S3: null -> {"interface": "vxl_buildingS3", "local_ipv4": "10.0.0.3", "local_ipv6": "2001:2616::3", "peers": {"S1": {"ipv4": "10.0.0.1", "ipv6": "2001:2616::1"}, "S2": {"ipv4": "10.0.0.2", "ipv6": "2001:2616::2"}}, "switch": "S3", "tenant": "building", "vni": 102}
CREATE vxlan:csnet:S1: null -> {"interface": "vxl_csnetS1", "local_ipv4": "10.0.0.1", "local_ipv6": "2001:2616::1", "peers": {"S2": {"ipv4": "10.0.0.2", "ipv6": "2001:2616::2"}, "S3": {"ipv4": "10.0.0.3", "ipv6": "2001:2616::3"}},
"switch": "S1", "tenant": "csnet", "vni": 100}
CREATE vxlan:csnet:S2: null -> {"interface": "vxl_csnetS2", "local_ipv4": "10.0.0.2", "local_ipv6": "2001:2616::2", "peers": {"S1": {"ipv4": "10.0.0.1", "ipv6": "2001:2616::1"}, "S3": {"ipv4": "10.0.0.3", "ipv6": "2001:2616::3"}},
"switch": "S2", "tenant": "csnet", "vni": 100}
CREATE vxlan:csnet:S3: null -> {"interface": "vxl_csnetS3", "local_ipv4": "10.0.0.3", "local_ipv6": "2001:2616::3", "peers": {"S1": {"ipv4": "10.0.0.1", "ipv6": "2001:2616::1"}, "S2": {"ipv4": "10.0.0.2", "ipv6": "2001:2616::2"}},
"switch": "S3", "tenant": "csnet", "vni": 100}
CREATE vxlan:grab:S1: null -> {"interface": "vxl_grabS1", "local_ipv4": "10.0.0.1", "local_ipv6": "2001:2616::1", "peers": {"S2": {"ipv4": "10.0.0.2", "ipv6": "2001:2616::2"}, "S3": {"ipv4": "10.0.0.3", "ipv6": "2001:2616::3"}}, "switch": "S1", "tenant": "grab", "vni": 101}
CREATE vxlan:grab:S2: null -> {"interface": "vxl_grabS2", "local_ipv4": "10.0.0.2", "local_ipv6": "2001:2616::2", "peers": {"S1": {"ipv4": "10.0.0.1", "ipv6": "2001:2616::1"}, "S3": {"ipv4": "10.0.0.3", "ipv6": "2001:2616::3"}}, "switch": "S2", "tenant": "grab", "vni": 101}
CREATE vxlan:grab:S3: null -> {"interface": "vxl_grabS3", "local_ipv4": "10.0.0.3", "local_ipv6": "2001:2616::3", "peers": {"S1": {"ipv4": "10.0.0.1", "ipv6": "2001:2616::1"}, "S2": {"ipv4": "10.0.0.2", "ipv6": "2001:2616::2"}}, "switch": "S3", "tenant": "grab", "vni": 101}
CREATE route:S1:10.0.0.2: null -> {"backup_interfaces": ["v1-S1"], "destination": "10.0.0.2/32", "destination_ipv6": "2001:2616::2/128", "gateway_ipv4": "10.0.0.130", "gateway_ipv6": "2001:2616:0:1::2", "interface": "v0-S1", "switch": "S1"}
CREATE route:S1:10.0.0.3: null -> {"backup_interfaces": ["v0-S1"], "destination": "10.0.0.3/32", "destination_ipv6": "2001:2616::3/128", "gateway_ipv4": "10.0.0.134", "gateway_ipv6": "2001:2616:0:2::2", "interface": "v1-S1", "switch": "S1"}
CREATE route:S2:10.0.0.1: null -> {"backup_interfaces": ["v2-S2"], "destination": "10.0.0.1/32", "destination_ipv6": "2001:2616::1/128", "gateway_ipv4": "10.0.0.129", "gateway_ipv6": "2001:2616:0:1::1", "interface": "v0-S2", "switch": "S2"}
CREATE route:S2:10.0.0.3: null -> {"backup_interfaces": ["v0-S2"], "destination": "10.0.0.3/32", "destination_ipv6": "2001:2616::3/128", "gateway_ipv4": "10.0.0.137", "gateway_ipv6": "2001:2616:0:3::1", "interface": "v2-S2", "switch": "S2"}
CREATE route:S3:10.0.0.1: null -> {"backup_interfaces": ["v2-S3"], "destination": "10.0.0.1/32", "destination_ipv6": "2001:2616::1/128", "gateway_ipv4": "10.0.0.133", "gateway_ipv6": "2001:2616:0:2::1", "interface": "v1-S3", "switch": "S3"}
CREATE route:S3:10.0.0.2: null -> {"backup_interfaces": ["v1-S3"], "destination": "10.0.0.2/32", "destination_ipv6": "2001:2616::2/128", "gateway_ipv4": "10.0.0.138", "gateway_ipv6": "2001:2616:0:3::2", "interface": "v2-S3", "switch": "S3"}
Apply this plan? [y/N] y
[+] Applied 47 change(s).
[+] Runtime state matches intent.
Create another plan? [y/N] y
No changes
Apply this plan? [y/N] y
[+] Applied 0 change(s).
[+] Runtime state matches intent.
Create another plan? [y/N] N
Exit [y/n]? n
Exit [y/n]? y
[+] Removing containers...
[+] Removed S1
[+] Removed S2
[+] Removed csnet-PC2
[+] Removed grab-PC1
[+] Removed csnet-PC3
[+] Removed DOOR1
[+] Removed S3
[+] Removed csnet-PC1
[+] Removed grab-PC2
[+] Removed CAM1
[+] Successfully removed the network