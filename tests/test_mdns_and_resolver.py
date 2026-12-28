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

import config  # noqa: E402
import database  # noqa: E402
import dns_resolver  # noqa: E402
import mdns_server  # noqa: E402


def _build_dns_query(qname, qtype=1, tx_id=0x1234):
    qbytes = b"".join(bytes([len(p)]) + p.encode("utf-8") for p in qname.split(".")) + b"\x00"
    return struct.pack("!HHHHHH", tx_id, 0x0000, 1, 0, 0, 0) + qbytes + struct.pack("!HH", qtype, 1)


class TestMdnsAndResolver(unittest.TestCase):
    def test_mdns_requires_complete_in_question_and_preserves_qu_any(self):
        query = _build_dns_query("unit-node.local")
        sock = mock.Mock()
        addr = ("192.0.2.90", 57000)
        with (
            mock.patch("mdns_server._get_my_lan_ips", return_value=["192.0.2.10"]),
            mock.patch("mdns_server.get_my_canonical_hostname", return_value="unit-node"),
        ):
            for packet in (
                *(query[:-n] for n in range(1, 6)),
                query[:-2] + b"\x00\x03",
                query[:12] + b"\xc0\x0c" + query[-4:],
                query[:12] + b"\x0funit-node.local\x00" + query[-4:],
                _build_dns_query("unit-node.local", qtype=28),
                query[:8] + b"\x00\x01" + query[10:],
            ):
                mdns_server._handle_query(None, sock, packet, addr)
            sock.sendto.assert_not_called()
            for qtype in (1, 255):
                sock.reset_mock()
                packet = query[:-4] + struct.pack("!HH", qtype, 0x8001)
                mdns_server._handle_query(None, sock, packet, addr)
                self.assertEqual(sock.sendto.call_count, 2)
                answer = sock.sendto.call_args_list[0].args[0]
                self.assertEqual(answer[len(query) - 4 : len(query)], struct.pack("!HH", qtype, 1))
                self.assertEqual(answer[-14:-10], struct.pack("!HH", 1, 1))

    def test_pico_udp_failed_socket_or_join_can_be_retried(self):
        with mock.patch.object(sys, "platform", "rp2"), mock.patch("mdns_server._get_my_lan_ips", return_value=[]):
            with mock.patch("socket.socket", side_effect=OSError(12)):
                self.assertIsNone(mdns_server._setup_socket())
            sock = mock.Mock()
            sock.setsockopt.side_effect = [None, OSError(12)]
            with mock.patch("socket.socket", return_value=sock):
                self.assertIsNone(mdns_server.setup_socket_llmnr())
            sock.bind.assert_called_once_with(("0.0.0.0", 5355))
            sock.close.assert_called_once()

    def test_service_discovery_filter_and_query_response(self):
        self.assertTrue(mdns_server.is_service_discovery_query("_services._dns-sd._udp.local"))
        self.assertTrue(mdns_server.is_service_discovery_query("printer._ipp._tcp.local"))
        self.assertFalse(mdns_server.is_service_discovery_query("my-server.local"))

        with tempfile.TemporaryDirectory() as tmp:
            db = database.Database(db_path=os.path.join(tmp, "test.sqlite3"))
            db.init_db()
            with db.connection() as conn:
                conn.execute(
                    "INSERT INTO merged_records "
                    "(hostname, ip_address, record_type, ttl, source_type, source_record_id) "
                    "VALUES ('remote-box', '198.51.100.55', 'A', 120, 'other', 1)"
                )

            cfg = config.SimpleConfigParser()
            cfg.add_section("network")
            cfg.set("network", "mdns_hostname", "")
            sent_packets = []

            class DummySock:
                def sendto(self, data, addr):
                    sent_packets.append((data, addr))

            with (
                mock.patch("mdns_server._get_my_lan_ips", return_value=["192.0.2.5"]),
                mock.patch("socket.gethostname", return_value="proxy-self.local"),
            ):
                self.assertEqual(mdns_server.get_my_canonical_hostname(cfg), "proxy-self")
                q_self = _build_dns_query("proxy-self.local", qtype=1)
                res_self = mdns_server._handle_query(db, DummySock(), q_self, ("192.0.2.99", 5353), cfg)
                self.assertEqual(res_self, mdns_server.R_ANSWERED)
                self.assertEqual(len(sent_packets), 2)
                self.assertEqual(sent_packets[0][0][-4:], bytes([192, 0, 2, 5]))

                sent_packets.clear()
                q_remote = _build_dns_query("remote-box.local", qtype=1)
                res_remote = mdns_server._handle_query(db, DummySock(), q_remote, ("192.0.2.99", 54321), cfg)
                self.assertEqual(res_remote, mdns_server.R_ANSWERED)
                self.assertEqual(len(sent_packets), 2)
                self.assertEqual(sent_packets[0][0][-4:], bytes([198, 51, 100, 55]))

                # 未登録名・自己5353抑止・送信例外の結果コード確認
                q_miss = _build_dns_query("unknown-host.local", qtype=1)
                self.assertEqual(
                    mdns_server._handle_query(db, DummySock(), q_miss, ("192.0.2.99", 54321), cfg),
                    mdns_server.R_NOT_FOUND,
                )
                self.assertEqual(
                    mdns_server._handle_query(db, DummySock(), q_self, ("192.0.2.5", 5353), cfg),
                    mdns_server.R_SUPPRESSED,
                )
                fail_sock = mock.Mock()
                fail_sock.sendto.side_effect = OSError("tx fail")
                self.assertEqual(
                    mdns_server._handle_query(db, fail_sock, q_self, ("192.0.2.99", 54321), cfg),
                    mdns_server.R_SEND_FAIL,
                )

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
                            "INSERT INTO other_proxies "
                            "(node_id, ip_address, port, token, discovery_method) "
                            "VALUES ('peer1111', '203.0.113.1', 53080, 'tok', 'token')"
                        )
                    concurrent_write_ok.append(True)

                t = threading.Thread(target=writer)
                t.start()
                t.join(timeout=2.0)
                return {"peer-host": "192.0.2.88"}

            with (
                mock.patch("mdns_server._get_my_lan_ips", return_value=["192.0.2.2"]),
                mock.patch("dns_resolver._batch_mdns_query", side_effect=fake_batch_query),
            ):
                dns_resolver.resolve_all(db, cfg)

            self.assertEqual(concurrent_write_ok, [True])
            with db.connection() as conn:
                rows = dict(conn.execute("SELECT hostname, ip_address FROM self_records").fetchall())
            self.assertEqual(rows.get("my-proxy-node"), "192.0.2.2")
            self.assertEqual(rows.get("peer-host"), "192.0.2.88")

            # 単発の未応答では設定済みホストを削除せず TTL で管理する。
            with (
                mock.patch("mdns_server._get_my_lan_ips", return_value=["192.0.2.2"]),
                mock.patch("dns_resolver._batch_mdns_query", return_value={}),
                mock.patch("dns_resolver._fallback_resolve_host", return_value=(None, None)),
            ):
                dns_resolver.resolve_all(db, cfg)

            with db.connection() as conn:
                rows_after_miss = dict(conn.execute("SELECT hostname, ip_address FROM self_records").fetchall())
                self.assertEqual(rows_after_miss.get("peer-host"), "192.0.2.88")
                # static_hosts から管理者が削除したホストは即時削除されること
                conn.execute("DELETE FROM static_hosts WHERE hostname = 'peer-host'")

            with mock.patch("mdns_server._get_my_lan_ips", return_value=["192.0.2.2"]):
                dns_resolver.resolve_all(db, cfg)

            with db.connection() as conn:
                rows_after_remove = dict(conn.execute("SELECT hostname, ip_address FROM self_records").fetchall())
            self.assertNotIn("peer-host", rows_after_remove)

    def test_llmnr_parse_and_type_filtering(self):
        def _build_llmnr_pkt(qname, qtype=1, qclass=1, flags=0, tx_id=0x0011):
            qbytes = b"".join(bytes([len(p)]) + p.encode("utf-8") for p in qname.split(".")) + b"\x00"
            return struct.pack("!6H", tx_id, flags, 1, 0, 0, 0) + qbytes + struct.pack("!HH", qtype, qclass)

        with tempfile.TemporaryDirectory() as tmp:
            db = database.Database(db_path=os.path.join(tmp, "llmnr.sqlite3"))
            db.init_db()
            with db.connection() as conn:
                conn.execute(
                    "INSERT INTO merged_records "
                    "(hostname, ip_address, record_type, ttl, source_type, source_record_id) "
                    "VALUES ('unit-node', '192.0.2.7', 'A', 60, 'other', 1)"
                )

            cfg = config.SimpleConfigParser()
            cfg.add_section("network")
            cfg.set("network", "mdns_hostname", "proxy-unit")
            sent = []

            class DummySock:
                def sendto(self, data, addr):
                    sent.append((data, addr))

            with mock.patch("mdns_server._get_my_lan_ips", return_value=["192.0.2.10"]):
                for qname in ("unit-node", "unit-node.local"):
                    # A(1) / ANY(255) はIPv4 Aレコードを返す（既存のドメイン補完を維持）
                    for qt in (1, 255):
                        sent.clear()
                        req = _build_llmnr_pkt(qname, qtype=qt, tx_id=0x1234)
                        mdns_server.handle_query_llmnr(db, DummySock(), req, ("192.0.2.50", 57000), cfg)
                        self.assertEqual(len(sent), 1)
                        pkt = sent[0][0]
                        self.assertEqual(struct.unpack("!6H", pkt[:12]), (0x1234, 0x8000, 1, 1, 0, 0))
                        self.assertEqual(pkt[12 : len(req)], req[12:])
                        self.assertEqual(struct.unpack("!HHIH", pkt[-14:-4]), (1, 1, 60, 4))
                        self.assertEqual(pkt[-4:], bytes([192, 0, 2, 7]))
                        expected_ans_name = b"\x09unit-node\x05local\x00"
                        self.assertEqual(pkt[len(req) : -14], expected_ans_name)

                    # AAAA(28) はAレコードを誤応答しない（無応答・R_IGNORED）
                    sent.clear()
                    req_aaaa = _build_llmnr_pkt(qname, qtype=28, tx_id=0x5678)
                    res_aaaa = mdns_server.handle_query_llmnr(db, DummySock(), req_aaaa, ("192.0.2.50", 57001), cfg)
                    self.assertEqual(res_aaaa, mdns_server.R_IGNORED)
                    self.assertEqual(sent, [])

                # 未登録名・送信失敗時の LLMNR 結果コード確認
                req_miss = _build_llmnr_pkt("missing-node", qtype=1, tx_id=0x9999)
                self.assertEqual(
                    mdns_server.handle_query_llmnr(db, DummySock(), req_miss, ("192.0.2.50", 57002), cfg),
                    mdns_server.R_NOT_FOUND,
                )
                fail_llmnr_sock = mock.Mock()
                fail_llmnr_sock.sendto.side_effect = OSError("llmnr tx fail")
                req_ok = _build_llmnr_pkt("unit-node", qtype=1, tx_id=0x2222)
                self.assertEqual(
                    mdns_server.handle_query_llmnr(db, fail_llmnr_sock, req_ok, ("192.0.2.50", 57003), cfg),
                    mdns_server.R_SEND_FAIL,
                )

                # 異常パケット・非IN・競合通知・途中切れ・別ドメインは拒否
                self.assertIsNone(mdns_server.parse_llmnr_query(_build_llmnr_pkt("unit-node", qclass=3), cfg))
                self.assertIsNone(mdns_server.parse_llmnr_query(_build_llmnr_pkt("unit-node", flags=0x0400), cfg))
                self.assertIsNone(mdns_server.parse_llmnr_query(_build_llmnr_pkt("unit-node")[:-1], cfg))
                self.assertIsNone(mdns_server.parse_llmnr_query(_build_llmnr_pkt("unit-node.other"), cfg))
                self.assertIsNone(mdns_server.parse_llmnr_query(_build_llmnr_pkt("_services._dns-sd._udp.local"), cfg))
                comp_pkt = struct.pack("!6H", 1, 0, 1, 0, 0, 0) + b"\xc0\x0c" + struct.pack("!HH", 1, 1)
                self.assertIsNone(mdns_server.parse_llmnr_query(comp_pkt, cfg))

    def test_lookup_record_filters_non_a_and_rp2_no_temp_port_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = database.Database(db_path=os.path.join(tmp, "lookup.sqlite3"))
            db.init_db()
            with db.connection() as conn:
                conn.execute(
                    "INSERT INTO merged_records "
                    "(hostname, ip_address, record_type, ttl, source_type, source_record_id) "
                    "VALUES ('only-aaaa', '192.0.2.8', 'AAAA', 60, 'other', 1)"
                )
                conn.execute(
                    "INSERT INTO merged_records "
                    "(hostname, ip_address, record_type, ttl, source_type, source_record_id) "
                    "VALUES ('mixed-host', '192.0.2.9', 'AAAA', 60, 'other', 2)"
                )
                conn.execute(
                    "INSERT INTO merged_records "
                    "(hostname, ip_address, record_type, ttl, source_type, source_record_id) "
                    "VALUES ('mixed-host', '192.0.2.10', 'A', 60, 'other', 3)"
                )
            self.assertIsNone(mdns_server._lookup_record(db, "only-aaaa", "local"))
            rec = mdns_server._lookup_record(db, "mixed-host", "local")
            self.assertIsNotNone(rec)
            self.assertEqual(rec[0], "192.0.2.10")

        class FailBindSock:
            def __init__(self):
                self.closed = False
                self.bind_calls = []

            def setsockopt(self, *_args):
                pass

            def bind(self, addr):
                self.bind_calls.append(addr)
                raise OSError("Address already in use")

            def close(self):
                self.closed = True

        fake_sock = FailBindSock()
        with (
            mock.patch.object(sys, "platform", "rp2"),
            mock.patch("mdns_server._get_my_lan_ips", return_value=[]),
            mock.patch("socket.socket", return_value=fake_sock),
        ):
            res = mdns_server._setup_socket(None)
        self.assertIsNone(res)
        self.assertTrue(fake_sock.closed)
        self.assertTrue(all(addr[1] == 5353 for addr in fake_sock.bind_calls))
        self.assertEqual(fake_sock.bind_calls[0], ("0.0.0.0", 5353))

    def test_query_context_avoids_per_packet_config_lookup_and_updates_on_refresh(self):
        cfg = config.SimpleConfigParser()
        cfg.add_section("system")
        cfg.set("system", "ttl", "90")
        cfg.add_section("network")
        cfg.set("network", "mdns_hostname", "cached-pico")

        ctx1 = mdns_server.build_query_context(cfg, ["192.0.2.31"])
        self.assertEqual(ctx1, ("local", "cached-pico", ("192.0.2.31",), 90))

        sent = []

        class DummySock:
            def sendto(self, data, addr):
                sent.append((data, addr))

        q_mdns = _build_dns_query("cached-pico.local", qtype=1)
        q_llmnr = struct.pack("!6H", 0x2222, 0, 1, 0, 0, 0) + b"\x0bcached-pico\x00" + struct.pack("!HH", 1, 1)
        with (
            mock.patch("mdns_server._get_my_lan_ips", side_effect=AssertionError("must use local_ctx")),
            mock.patch("mdns_server.get_my_canonical_hostname", side_effect=AssertionError("must use local_ctx")),
            mock.patch("mdns_server.get_mdns_domain", side_effect=AssertionError("must use local_ctx")),
        ):
            r1 = mdns_server._handle_query(None, DummySock(), q_mdns, ("192.0.2.80", 54000), cfg, local_ctx=ctx1)
            self.assertEqual(r1, mdns_server.R_ANSWERED)
            self.assertEqual(sent[0][0][-4:], bytes([192, 0, 2, 31]))
            sent.clear()
            r2 = mdns_server.handle_query_llmnr(None, DummySock(), q_llmnr, ("192.0.2.80", 54001), cfg, local_ctx=ctx1)
            self.assertEqual(r2, mdns_server.R_ANSWERED)
            self.assertEqual(sent[0][0][-4:], bytes([192, 0, 2, 31]))

        # 点検時の IP 更新を反映した新コンテキストでは直ちに新 IP で応答すること
        ctx2 = mdns_server.build_query_context(cfg, ["192.0.2.32"])
        sent.clear()
        r3 = mdns_server._handle_query(None, DummySock(), q_mdns, ("192.0.2.80", 54000), cfg, local_ctx=ctx2)
        self.assertEqual(r3, mdns_server.R_ANSWERED)
        self.assertEqual(sent[0][0][-4:], bytes([192, 0, 2, 32]))

        # mDNS 一括照会送信中に2件ごと + 末尾で tick_cb が呼ばれ UDP 受信待ち行列の飽和を防ぐこと
        ticks = []
        tx_sock = DummySock()
        sent.clear()
        dns_resolver._send_queries_for_targets(
            tx_sock,
            [f"target-{i}.local" for i in range(6)],
            qclass=0x0001,
            tick_cb=lambda: ticks.append(len(sent)),
        )
        self.assertEqual(len(sent), 6)
        self.assertEqual(ticks, [2, 4, 6])


if __name__ == "__main__":
    unittest.main()
