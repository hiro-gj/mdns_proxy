import os
import sys
import tempfile
import unittest
from unittest import mock

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
SRC_DIR = os.path.join(REPO_ROOT, "src")
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

import config  # noqa: E402


class TestConfigAndValidation(unittest.TestCase):
    def test_normalize_hostname_and_domain_env(self):
        self.assertEqual(config.normalize_hostname("Host-01.LOCAL."), "host-01")
        self.assertEqual(config.normalize_hostname("sub.device-2"), "sub.device-2")
        self.assertIsNone(config.normalize_hostname(""))
        self.assertIsNone(config.normalize_hostname("-bad-flag"))
        self.assertIsNone(config.normalize_hostname("bad-end-"))
        self.assertIsNone(config.normalize_hostname("_ipp._tcp.local"))
        self.assertIsNone(config.normalize_hostname("bad;rm -rf /"))
        self.assertIsNone(config.normalize_hostname("a" * 64))

        with mock.patch.dict(os.environ, {"MDNS_DOMAIN": "corp"}, clear=False):
            self.assertEqual(config.get_mdns_domain(), "corp")
            self.assertEqual(config.normalize_hostname("node1.corp"), "node1")

    def test_is_valid_lan_ipv4(self):
        self.assertTrue(config.is_valid_lan_ipv4("192.168.1.12"))
        self.assertTrue(config.is_valid_lan_ipv4("10.0.0.5"))
        bad_list = (
            "",
            "localhost",
            "127.0.0.1",
            "127.0.1.1",
            "169.254.10.20",
            "224.0.0.251",
            "255.255.255.255",
            "0.0.0.0",
            "999.1.1.1",
        )
        for bad_ip in bad_list:
            self.assertFalse(config.is_valid_lan_ipv4(bad_ip), f"Expected False for {bad_ip}")

    def test_simple_config_parser_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            ini_file = os.path.join(tmp, "test.ini")
            with open(ini_file, "w", encoding="utf-8") as f:
                f.write("[hosts]\nhost-a\nhost-b = 192.168.1.50\n")
            p = config.SimpleConfigParser(allow_no_value=True)
            p.read(ini_file)
            self.assertTrue(p.has_section("hosts"))
            items = dict(p.items("hosts"))
            self.assertIsNone(items["host-a"])
            self.assertEqual(items["host-b"], "192.168.1.50")
            p.set("system", "node_id", "abcd1234")
            out_file = os.path.join(tmp, "out.ini")
            with open(out_file, "w", encoding="utf-8") as f:
                p.write(f)
            p2 = config.SimpleConfigParser(allow_no_value=True)
            p2.read(out_file)
            self.assertEqual(p2.get("system", "node_id"), "abcd1234")

    def test_no_prohibited_hardcodes(self):
        banned_patterns = [
            "hiro-gj",
            "8.8.8.8",
            "mDNSProxyPicoKey",
            "mDNSProxyPico_IV",
            "mdns-pico1.local",
            "chmod 777",
            "chmod 666",
        ]
        check_targets = []
        for sub in ("src", "setup", ".github"):
            root_sub = os.path.join(REPO_ROOT, sub)
            for dirpath, _dirs, files in os.walk(root_sub):
                for fn in files:
                    if fn.endswith((".py", ".sh", ".yml", ".yaml")):
                        check_targets.append(os.path.join(dirpath, fn))
        check_targets.append(os.path.join(REPO_ROOT, "system.ini"))
        check_targets.append(os.path.join(REPO_ROOT, "search_hosts.ini"))

        for fpath in check_targets:
            with open(fpath, "r", encoding="utf-8") as f:
                text = f.read()
            for pat in banned_patterns:
                self.assertNotIn(pat, text, f"Found prohibited hardcode {pat!r} in {fpath}")


if __name__ == "__main__":
    unittest.main()
