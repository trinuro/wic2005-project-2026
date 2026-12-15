import json
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import yaml

import flood_guard
from config_verification import verify
from flood_guard import FloodGuard, FloodGuardError, Settings, build_targets, render_ruleset


def link(host, tenant, index, number, switch="S1"):
    return {
        "host": host, "switch": switch, "tenant": tenant,
        "switch_port": f"v{index}-{switch}", "host_port": f"v{index}-{host}",
        "ipv4_address": f"10.16.0.{number}/24", "ipv6_address": f"fd00:2616::{number}/64",
    }


def config(**protection):
    return {
        "teras:connections": {
            "h2s_detailed": [
                link("csnet-PC1", "csnet", 3, 1),
                link("grab-PC1", "grab", 6, 1),
                link("csnet-PC2", "csnet", 4, 2, "S2"),
            ]
        },
        "teras:flood-protection": protection,
    }


def state(blocked=(), **counters):
    items = [{"set": {"name": "blocked", "elem": [{"elem": {"val": b, "expires": 50}} for b in blocked]}}]
    items += [{"counter": {"name": name, "packets": value}} for name, value in counters.items()]
    return json.dumps({"nftables": items})


class SettingsTests(unittest.TestCase):
    def test_protection_is_always_on_with_defaults(self):
        self.assertEqual(flood_guard.read_settings({}), Settings(1000, 100, 60))
        self.assertEqual(flood_guard.read_settings({"teras:flood-protection": None}), Settings())
        self.assertEqual(flood_guard.read_settings(config(burst=5)), Settings(1000, 5, 60))

    def test_empty_section_uses_schema_defaults(self):
        self.assertEqual(flood_guard.read_settings(config()), Settings(1000, 100, 60))

    def test_yang_accepts_intent_without_the_section(self):
        path = Path(__file__).resolve().parents[1] / "config" / "intent.yaml.example"
        intent = yaml.safe_load(path.read_text(encoding="utf-8"))
        intent.pop("teras:flood-protection")
        self.assertTrue(verify(intent, ".env"))

    def test_yang_no_longer_has_an_off_switch(self):
        path = Path(__file__).resolve().parents[1] / "config" / "intent.yaml.example"
        intent = yaml.safe_load(path.read_text(encoding="utf-8"))
        self.assertFalse(verify({**intent, "teras:flood-protection": {"enabled": False}}, ".env"))

    def test_yang_rejects_limits_nftables_cannot_use(self):
        path = Path(__file__).resolve().parents[1] / "config" / "intent.yaml.example"
        intent = yaml.safe_load(path.read_text(encoding="utf-8"))
        self.assertTrue(verify(intent, ".env"))
        for leaf in ("burst", "packets-per-second", "block-seconds"):
            with self.subTest(leaf=leaf):
                bad = {**intent["teras:flood-protection"], leaf: 0}
                self.assertFalse(verify({**intent, "teras:flood-protection": bad}, ".env"))


class RulesetTests(unittest.TestCase):
    def test_static_mode_separates_tenants_that_share_an_address(self):
        targets = {t.container: t for t in build_targets(config(), "static")}
        self.assertEqual(set(targets), {"S1", "S2"})
        self.assertEqual([p.interface for p in targets["S1"].ports], ["v3-S1", "v6-S1"])
        rules = render_ruleset(targets["S1"], Settings())
        self.assertIn('iifname "v3-S1" jump port_0', rules)
        self.assertIn('iifname "v6-S1" jump port_1', rules)
        self.assertIn("hook forward priority -10", rules)

    def test_openflow_mode_guards_the_host_end_of_each_link(self):
        targets = {t.container: t for t in build_targets(config(), "openflow")}
        self.assertEqual(set(targets), {"csnet-PC1", "grab-PC1", "csnet-PC2"})
        rules = render_ruleset(targets["grab-PC1"], Settings())
        self.assertIn('hook egress device "v6-grab-PC1"', rules)
        self.assertNotIn("iifname", rules)

    def test_limits_and_fake_source_rules_are_rendered(self):
        rules = render_ruleset(build_targets(config(), "static")[0], Settings(7, 8, 9))
        self.assertIn("limit rate over 7/second burst 8 packets", rules)
        self.assertIn("timeout 9s", rules)
        self.assertIn("ip saddr != 10.16.0.1 goto fake_0", rules)
        self.assertIn("ip6 saddr != { fd00:2616::1, ::, fe80::/10 } goto fake_0", rules)

    def test_replies_are_not_counted(self):
        rules = render_ruleset(build_targets(config(), "static")[0], Settings())
        self.assertNotIn("echo-reply", rules)
        self.assertIn("tcp flags & (syn | ack) == syn", rules)

    def test_missing_host_links_are_an_error(self):
        with self.assertRaises(FloodGuardError):
            build_targets({"teras:connections": {}}, "static")


class InstallTests(unittest.TestCase):
    def client(self, pid=42):
        container = SimpleNamespace(attrs={"State": {"Pid": pid}})
        return SimpleNamespace(containers=SimpleNamespace(get=lambda name: container))

    def test_install_loads_one_table_per_namespace(self):
        with patch("flood_guard._nft") as nft:
            guard = flood_guard.install(config(), self.client(), "static")
        self.assertEqual(nft.call_count, 2)
        self.assertEqual(guard.pids, {"S1": 42, "S2": 42})

    def test_failure_is_not_reported_as_protected(self):
        failed = SimpleNamespace(returncode=1, stdout="", stderr="no such hook")
        with patch("flood_guard.subprocess.run", return_value=failed):
            with self.assertRaisesRegex(FloodGuardError, "no such hook"):
                flood_guard.install(config(), self.client(), "openflow")
        with self.assertRaisesRegex(FloodGuardError, "not running"):
            flood_guard.install(config(), self.client(pid=0), "static")


class MonitorTests(unittest.TestCase):
    def setUp(self):
        targets = [t for t in build_targets(config(), "static") if t.container == "S1"]
        self.guard = FloodGuard(targets, {"S1": 42}, Settings())

    def poll(self, now, output):
        kwargs = {"side_effect": output} if isinstance(output, Exception) else {"return_value": output}
        with patch("flood_guard._nft", **kwargs):
            return self.guard.poll(now)

    def test_reports_block_and_unblock_once_for_the_right_host(self):
        self.assertEqual(self.poll(0, state(requests_0=10, dropped_0=0)), [])
        blocked = self.poll(1, state(["v3-S1"], requests_0=210, dropped_0=1800))
        self.assertEqual(
            blocked, ["[C6] csnet-PC1 (10.16.0.1) on S1 BLOCKED for 60s, about 2000 packets/s"]
        )
        self.assertEqual(self.poll(2, state(["v3-S1"], requests_0=210, dropped_0=1900)), [])
        self.assertEqual(
            self.poll(61, state(requests_0=210, dropped_0=1900)),
            ["[C6] csnet-PC1 (10.16.0.1) on S1 UNBLOCKED, 1900 packets dropped"],
        )

    def test_read_error_is_reported_once_and_recovers(self):
        error = FloodGuardError("gone")
        self.assertEqual(len(self.poll(0, error)), 1)
        self.assertEqual(self.poll(1, error), [])
        self.assertIn("readable again", self.poll(2, state())[0])


if __name__ == "__main__":
    unittest.main()
