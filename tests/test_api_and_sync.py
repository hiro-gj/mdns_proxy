import json
import os
import sys
import tempfile
import unittest
import urllib.error
import urllib.request
from unittest import mock

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
SRC_DIR = os.path.join(REPO_ROOT, "src")
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

import api_server
import config
import database
import scheduler


class TestHmacApiSyncAndTtl(unittest.TestCase):
    def setUp(self):
        scheduler.reset_node_id_cache()

    def test_hmac_std_vs_micropython_fallback_match(self):
        key = b"super-secret-shared-key-for-proxy-sync"
        msg = b"mDNSProxy_node-alpha_1a2b3c4d"
        std_hex = api_server._hmac_sha256_hex(key, msg)
        with mock.patch.dict(sys.modules, {"hmac": None}):
            fb_hex = api_server._hmac_sha256_hex(key, msg)
        self.assertEqual(std_hex, fb_hex)

    def test_two_node_authenticated_sync_and_ttl_preservation(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_b = database.Database(db_path=os.path.join(tmp, "node_b.sqlite3"))
            db_b.init_db()

            cfg_a = config.SimpleConfigParser()
            cfg_a.add_section("system")
            cfg_a.set("system", "node_id", "nodea111")
            cfg_a.set("system", "ttl", "120")
            cfg_a.set("system", "shared_secret", "shared-hmac-secret-xyz")
            cfg_a.add_section("network")
            cfg_a.set("network", "mdns_hostname", "proxy-seg-a")

            cfg_b = config.SimpleConfigParser()
            cfg_b.add_section("system")
            cfg_b.set("system", "node_id", "nodeb222")
            cfg_b.set("system", "ttl", "120")
            cfg_b.set("system", "shared_secret", "shared-hmac-secret-xyz")
            cfg_b.add_section("network")
            cfg_b.set("network", "mdns_hostname", "proxy-seg-b")

            srv_b = api_server.start_server(db_b, cfg_b, port=0)
            self.assertIsNotNone(srv_b)
            port_b = srv_b.server_address[1]
            try:
                url_get = f"http://127.0.0.1:{port_b}/api/merged-records"
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(url_get, timeout=3)
                self.assertEqual(ctx.exception.code, 401)

                url_post = f"http://127.0.0.1:{port_b}/api/other-records"
                bad_req = urllib.request.Request(
                    url_post,
                    data=b'{"records":[]}',
                    headers={"Content-Type": "application/json", "Authorization": "Token mDNSProxy_fake_1111_deadbeef"},
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx2:
                    urllib.request.urlopen(bad_req, timeout=3)
                self.assertEqual(ctx2.exception.code, 401)

                valid_token = api_server.build_auth_token(cfg_a, "nodea111")
                payload = {
                    "records": [
                        {
                            "hostname": "proxy-seg-a",
                            "ip_address": "192.168.1.12",
                            "record_type": "A",
                            "ttl": 80,
                            "source_type": "self",
                        },
                        {
                            "hostname": "same-seg-pico",
                            "ip_address": "192.168.10.50",
                            "record_type": "A",
                            "ttl": 120,
                            "source_type": "self",
                        },
                        {"hostname": "bad_host!", "ip_address": "192.168.1.99", "record_type": "A", "ttl": 120},
                        {"hostname": "loopback-inject", "ip_address": "127.0.0.1", "record_type": "A", "ttl": 120},
                    ]
                }
                body = json.dumps(payload).encode("utf-8")
                good_req = urllib.request.Request(
                    url_post,
                    data=body,
                    headers={
                        "Content-Type": "application/json",
                        "Authorization": f"Token {valid_token}",
                        "X-Sender-Node-ID": "nodea111",
                        "X-Sender-Port": "53080",
                    },
                    method="POST",
                )
                with mock.patch("mdns_server._get_my_lan_ips", return_value=["192.168.10.237"]), mock.patch(
                    "scheduler._get_my_ips_with_masks", return_value=[("192.168.10.237", "255.255.248.0")]
                ):
                    with urllib.request.urlopen(good_req, timeout=3) as resp:
                        self.assertEqual(resp.status, 201)

                get_req = urllib.request.Request(url_get, headers={"Authorization": f"Token {valid_token}"}, method="GET")
                with urllib.request.urlopen(get_req, timeout=3) as g_resp:
                    merged = {r["hostname"]: r for r in json.loads(g_resp.read().decode("utf-8"))}
                self.assertEqual(len(merged), 2)
                self.assertEqual(merged["proxy-seg-a"]["ip_address"], "192.168.1.12")
                self.assertEqual(merged["proxy-seg-a"]["ttl"], 80)
                self.assertEqual(merged["proxy-seg-a"]["source_type"], "other")
                # 同一サブネット (192.168.8.0/21) のIPは other_records 経由でも 'self' と判定されること (PR #29準拠)
                self.assertEqual(merged["same-seg-pico"]["ip_address"], "192.168.10.50")
                self.assertEqual(merged["same-seg-pico"]["source_type"], "self")
            finally:
                srv_b.shutdown()
                srv_b.server_close()


if __name__ == "__main__":
    unittest.main()
