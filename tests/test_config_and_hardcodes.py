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
        self.assertTrue(config.is_valid_lan_ipv4("192.168.0.1"))
        self.assertTrue(config.is_valid_lan_ipv4("172.16.0.1"))
        self.assertTrue(config.is_valid_lan_ipv4("10.0.0.5"))
        self.assertTrue(config.is_valid_lan_ipv4("192.0.2.1"))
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
                f.write("[hosts]\nhost-a\nhost-b = 192.0.2.50\n")
            p = config.SimpleConfigParser(allow_no_value=True)
            p.read(ini_file)
            self.assertTrue(p.has_section("hosts"))
            items = dict(p.items("hosts"))
            self.assertIsNone(items["host-a"])
            self.assertEqual(items["host-b"], "192.0.2.50")
            p.set("system", "node_id", "abcd1234")
            out_file = os.path.join(tmp, "out.ini")
            with open(out_file, "w", encoding="utf-8") as f:
                p.write(f)
            p2 = config.SimpleConfigParser(allow_no_value=True)
            p2.read(out_file)
            self.assertEqual(p2.get("system", "node_id"), "abcd1234")

    def test_no_prohibited_hardcodes(self):
        import re

        banned_patterns = [
            "hiro-gj",
            "8.8.8.8",
            "mDNSProxyPicoKey",
            "mDNSProxyPico_IV",
            "mdns-pico1.local",
            "chmod 777",
            "chmod 666",
        ]
        private_ipv4_re = re.compile(
            r"\b(?:10(?:\.\d{1,3}){3}|172\.(?:1[6-9]|2\d|3[01])(?:\.\d{1,3}){2}|192\.168(?:\.\d{1,3}){2})\b"
        )
        self_path = os.path.abspath(__file__)
        check_targets = []
        for sub in ("src", "setup", ".github", "tests"):
            root_sub = os.path.join(REPO_ROOT, sub)
            for dirpath, _dirs, files in os.walk(root_sub):
                for fn in files:
                    if fn.endswith((".py", ".sh", ".yml", ".yaml")):
                        fpath = os.path.abspath(os.path.join(dirpath, fn))
                        if fpath != self_path:
                            check_targets.append(fpath)
        ini_targets = [
            os.path.join(REPO_ROOT, "system.ini"),
            os.path.join(REPO_ROOT, "search_hosts.ini"),
        ]

        for fpath in check_targets + ini_targets:
            with open(fpath, "r", encoding="utf-8") as f:
                text = f.read()
            for pat in banned_patterns:
                self.assertNotIn(pat, text, f"Found prohibited hardcode {pat!r} in {fpath}")
            scan_text = (
                "\n".join(line for line in text.splitlines() if not line.lstrip().startswith(("#", ";")))
                if fpath.endswith(".ini")
                else text
            )
            match = private_ipv4_re.search(scan_text)
            self.assertIsNone(
                match,
                f"Found private IPv4 literal {match.group(0) if match else ''!r} in {fpath}; use RFC 5737 TEST-NET",
            )
            if os.path.abspath(fpath).startswith(os.path.abspath(SRC_DIR)) and os.path.basename(fpath) != "sqlite3.py":
                self.assertNotIn(
                    ".tables[",
                    text,
                    f"Direct table mutation via .tables[...] is prohibited in src: {fpath}",
                )


if __name__ == "__main__":
    unittest.main()
