import os
import struct
import sys
import tempfile
import threading
import unittest
from unittest import mock

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
SRC_DIR = os.path.join(REPO_ROOT, "src")
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

import config
import database
import dns_resolver
import mdns_server


def _build_dns_query(qname, qtype=1, tx_id=0x1234):
    qbytes = b"".join(bytes([len(p)]) + p.encode("utf-8") for p in qname.split(".")) + b"\x00"
    return struct.pack("!HHHHHH", tx_id, 0x0000, 1, 0, 0, 0) + qbytes + struct.pack("!HH", qtype, 1)


class TestMdnsAndResolver(unittest.TestCase):
    def test_service_discovery_filter_and_query_response(self):
        self.assertTrue(mdns_server.is_service_discovery_query("_services._dns-sd._udp.local"))
        self.assertTrue(mdns_server.is_service_discovery_query("printer._ipp._tcp.local"))
        self.assertFalse(mdns_server.is_service_discovery_query("my-server.local"))

        with tempfile.TemporaryDirectory() as tmp:
            db = database.Database(db_path=os.path.join(tmp, "test.sqlite3"))
            db.init_db()
            with db.connection() as conn:
                conn.execute(
                    "INSERT INTO merged_records (hostname, ip_address, record_type, ttl, source_type, source_record_id) VALUES ('remote-box', '192.168.20.55', 'A', 120, 'other', 1)"
                )

            cfg = config.SimpleConfigParser()
            cfg.add_section("network")
            cfg.set("network", "mdns_hostname", "")
            sent_packets = []

            class DummySock:
                def sendto(self, data, addr):
                    sent_packets.append((data, addr))

            with mock.patch("mdns_server._get_my_lan_ips", return_value=["192.168.10.5"]), mock.patch(
                "socket.gethostname", return_value="proxy-self.local"
            ):
                self.assertEqual(mdns_server.get_my_canonical_hostname(cfg), "proxy-self")
                q_self = _build_dns_query("proxy-self.local", qtype=1)
                mdns_server._handle_query(db, DummySock(), q_self, ("192.168.10.99", 5353), cfg)
                self.assertEqual(len(sent_packets), 2)
                self.assertEqual(sent_packets[0][0][-4:], bytes([192, 168, 10, 5]))

                sent_packets.clear()
                q_remote = _build_dns_query("remote-box.local", qtype=1)
                mdns_server._handle_query(db, DummySock(), q_remote, ("192.168.10.99", 54321), cfg)
                self.assertEqual(len(sent_packets), 2)
                self.assertEqual(sent_packets[0][0][-4:], bytes([192, 168, 20, 55]))

    def test_resolve_all_registers_self_without_holding_db_lock(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = database.Database(db_path=os.path.join(tmp, "locktest.sqlite3"))
            db.init_db()
            with db.connection() as conn:
                conn.execute("INSERT INTO static_hosts (hostname) VALUES ('peer-host')")

            cfg = config.SimpleConfigParser()
            cfg.add_section("network")
            cfg.set("network", "mdns_hostname", "my-proxy-node")
            concurrent_write_ok = []

            def fake_batch_query(targets, ignore_ips, sys_config=None, timeout_sec=2.0, tick_cb=None):
                def writer():
                    with db.connection() as wconn:
                        wconn.execute(
                            "INSERT INTO other_proxies (node_id, ip_address, port, token, discovery_method) VALUES ('peer1111', '192.168.30.1', 53080, 'tok', 'token')"
                        )
                    concurrent_write_ok.append(True)

                t = threading.Thread(target=writer)
                t.start()
                t.join(timeout=2.0)
                return {"peer-host": "192.168.10.88"}

            with mock.patch("mdns_server._get_my_lan_ips", return_value=["192.168.10.2"]), mock.patch(
                "dns_resolver._batch_mdns_query", side_effect=fake_batch_query
            ):
                dns_resolver.resolve_all(db, cfg)

            self.assertEqual(concurrent_write_ok, [True])
            with db.connection() as conn:
                rows = dict(conn.execute("SELECT hostname, ip_address FROM self_records").fetchall())
            self.assertEqual(rows.get("my-proxy-node"), "192.168.10.2")
            self.assertEqual(rows.get("peer-host"), "192.168.10.88")

            # 単発クエリ未応答サイクルが発生しても、static_hosts に存在する peer-host は即削除されず TTL 管理で保持されること
            with mock.patch("mdns_server._get_my_lan_ips", return_value=["192.168.10.2"]), mock.patch(
                "dns_resolver._batch_mdns_query", return_value={}
            ), mock.patch("dns_resolver._fallback_resolve_host", return_value=(None, None)):
                dns_resolver.resolve_all(db, cfg)

            with db.connection() as conn:
                rows_after_miss = dict(conn.execute("SELECT hostname, ip_address FROM self_records").fetchall())
                self.assertEqual(rows_after_miss.get("peer-host"), "192.168.10.88")
                # static_hosts から管理者が削除したホストは即時削除されること
                conn.execute("DELETE FROM static_hosts WHERE hostname = 'peer-host'")

            with mock.patch("mdns_server._get_my_lan_ips", return_value=["192.168.10.2"]):
                dns_resolver.resolve_all(db, cfg)

            with db.connection() as conn:
                rows_after_remove = dict(conn.execute("SELECT hostname, ip_address FROM self_records").fetchall())
            self.assertNotIn("peer-host", rows_after_remove)


if __name__ == "__main__":
    unittest.main()
