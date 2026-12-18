import unittest

from openflow_network import OpenFlowNetwork


def flow_hash(eth_type, tcp_port=22):
    return OpenFlowNetwork._flow_hash([{
        "deviceId": "of:0000000000000001",
        "priority": 45000,
        "selector": {"criteria": [
            {"type": "ETH_TYPE", "ethType": eth_type},
            {"type": "IP_PROTO", "protocol": 6},
            {"type": "TCP_DST", "tcpPort": tcp_port},
        ]},
        "treatment": {"instructions": [{"type": "OUTPUT", "port": "1"}]},
    }])


class FlowHashTests(unittest.TestCase):
    def test_onos_ipv4_format(self):
        self.assertEqual(flow_hash("0x0800"), flow_hash("0x800"))

    def test_ipv6_hex_case(self):
        self.assertEqual(flow_hash("0x86dd"), flow_hash("0X86DD"))

    def test_changed_ethertype(self):
        self.assertNotEqual(flow_hash("0x0800"), flow_hash("0x86dd"))

    def test_changed_tcp_port(self):
        self.assertNotEqual(flow_hash("0x0800", 22), flow_hash("0x800", 23))
