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

import api_server  # noqa: E402
import config  # noqa: E402
import database  # noqa: E402
import scheduler  # noqa: E402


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

        # rp2 経路（動的 import hmac 非実行）および 64B 超の別鍵切替時も標準実装と一致すること
        long_key = b"K" * 80
        std_long = api_server._hmac_sha256_hex(long_key, msg)
        with (
            mock.patch.object(sys, "platform", "rp2"),
            mock.patch.dict(sys.modules, {"hmac": None}),
        ):
            self.assertEqual(api_server._hmac_sha256_hex(key, msg), std_hex)
            self.assertEqual(api_server._hmac_sha256_hex(long_key, msg), std_long)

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

            # テスト用の同期 API はループバックに限定し、LAN へ公開しない。
            server_class = api_server.ProxyHTTPServer
            with mock.patch.object(
                api_server,
                "ProxyHTTPServer",
                side_effect=lambda addr, handler: server_class(("127.0.0.1", addr[1]), handler),
            ):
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
                            "ip_address": "198.51.100.12",
                            "record_type": "A",
                            "ttl": 80,
                            "source_type": "self",
                        },
                        {
                            "hostname": "same-seg-pico",
                            "ip_address": "203.0.113.50",
                            "record_type": "A",
                            "ttl": 120,
                            "source_type": "self",
                        },
                        {"hostname": "bad_host!", "ip_address": "198.51.100.99", "record_type": "A", "ttl": 120},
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
                with (
                    mock.patch("mdns_server._get_my_lan_ips", return_value=["203.0.113.10"]),
                    mock.patch(
                        "scheduler._get_my_ips_with_masks",
                        return_value=[("203.0.113.10", "255.255.255.128")],
                    ),
                ):
                    with urllib.request.urlopen(good_req, timeout=3) as resp:
                        self.assertEqual(resp.status, 201)

                get_req = urllib.request.Request(
                    url_get, headers={"Authorization": f"Token {valid_token}"}, method="GET"
                )
                with urllib.request.urlopen(get_req, timeout=3) as g_resp:
                    merged = {r["hostname"]: r for r in json.loads(g_resp.read().decode("utf-8"))}
                self.assertEqual(len(merged), 2)
                self.assertEqual(merged["proxy-seg-a"]["ip_address"], "198.51.100.12")
                self.assertEqual(merged["proxy-seg-a"]["ttl"], 80)
                self.assertEqual(merged["proxy-seg-a"]["source_type"], "other")
                # 同一サブネット (203.0.113.0/25) のIPは other_records 経由でも 'self' と判定されること (PR #29準拠)
                self.assertEqual(merged["same-seg-pico"]["ip_address"], "203.0.113.50")
                self.assertEqual(merged["same-seg-pico"]["source_type"], "self")
            finally:
                srv_b.shutdown()
                srv_b.server_close()

    def test_pull_preserves_existing_records_on_failure_and_accepts_valid_empty(self):
        self.assertTrue(scheduler.replacement_allowed(200, True, [], True, 500))
        self.assertFalse(scheduler.replacement_allowed(503, True, [], True, 500))
        self.assertFalse(scheduler.replacement_allowed(200, False, [], True, 500))
        self.assertFalse(scheduler.replacement_allowed(200, True, [{}], False, 500))
        self.assertFalse(scheduler.replacement_allowed(200, True, [{}] * 501, True, 500))

        with tempfile.TemporaryDirectory() as tmp:
            db = database.Database(db_path=os.path.join(tmp, "pull.sqlite3"))
            db.init_db()
            with db.connection() as conn:
                cur = conn.cursor()
                cur.execute(
                    "INSERT INTO other_proxies (ip_address, port, token, discovery_method, is_active) "
                    "VALUES ('192.0.2.20', 53080, 'tok', 'fixed', 1)"
                )
                pid = cur.lastrowid
                cur.execute(
                    "INSERT INTO other_records (source_proxy_id, hostname, ip_address, record_type, ttl) "
                    "VALUES (?, 'existing-peer', '192.0.2.21', 'A', 60)",
                    (pid,),
                )

            cfg = config.SimpleConfigParser()
            cfg.add_section("system")
            cfg.set("system", "node_id", "local111")
            cfg.set("system", "ttl", "120")
            cfg.add_section("network")
            cfg.set("network", "mdns_hostname", "local-node")
            cfg.set("network", "external_proxies", "192.0.2.20:53080")

            class FakeResp:
                def __init__(self, status_code, text):
                    self.status_code = status_code
                    self.text = text
                    self.closed = False

                def close(self):
                    self.closed = True

            def _make_fake_urequests(resp):
                class _UR:
                    @staticmethod
                    def get(_url, headers=None, timeout=5):
                        return resp

                return _UR

            with mock.patch("mdns_server._get_my_lan_ips", return_value=["192.0.2.10"]):
                # 503エラー時に既存レコードを消さない
                r503 = FakeResp(503, "[]")
                with mock.patch.dict(sys.modules, {"urequests": _make_fake_urequests(r503)}):
                    scheduler._pull_from_others(db, cfg)
                self.assertTrue(r503.closed)
                with db.connection() as conn:
                    rows = conn.execute("SELECT hostname FROM other_records").fetchall()
                self.assertEqual(rows, [("existing-peer",)])

                # 501件超過時に部分置換しない
                oversized = json.dumps(
                    [
                        {"hostname": f"h{i}", "ip_address": "192.0.2.30", "record_type": "A", "ttl": 60}
                        for i in range(501)
                    ]
                )
                r_over = FakeResp(200, oversized)
                with mock.patch.dict(sys.modules, {"urequests": _make_fake_urequests(r_over)}):
                    scheduler._pull_from_others(db, cfg)
                self.assertTrue(r_over.closed)
                with db.connection() as conn:
                    rows = conn.execute("SELECT hostname FROM other_records").fetchall()
                self.assertEqual(rows, [("existing-peer",)])

                # 不正レコード混入時に既存レコードを保持する
                r_bad = FakeResp(200, json.dumps([{"hostname": "bad host!", "ip_address": "999.0.0.1"}]))
                with mock.patch.dict(sys.modules, {"urequests": _make_fake_urequests(r_bad)}):
                    scheduler._pull_from_others(db, cfg)
                self.assertTrue(r_bad.closed)
                with db.connection() as conn:
                    rows = conn.execute("SELECT hostname FROM other_records").fetchall()
                self.assertEqual(rows, [("existing-peer",)])

                # 正常な200の空配列 [] は0件へ置換される
                r_empty = FakeResp(200, "[]")
                with mock.patch.dict(sys.modules, {"urequests": _make_fake_urequests(r_empty)}):
                    scheduler._pull_from_others(db, cfg)
                self.assertTrue(r_empty.closed)
                with db.connection() as conn:
                    rows = conn.execute("SELECT hostname FROM other_records").fetchall()
                self.assertEqual(rows, [])

                # Content-Length 超過時は res.text を読まずに拒否し、既存レコードを保持する
                with db.connection() as conn:
                    pid = conn.execute("SELECT proxy_id FROM other_proxies").fetchone()[0]
                    conn.execute(
                        "INSERT INTO other_records (source_proxy_id, hostname, ip_address, record_type, ttl) "
                        "VALUES (?, 'keep-cl', '192.0.2.22', 'A', 60)",
                        (pid,),
                    )

                class NoTextResp:
                    def __init__(self, headers):
                        self.status_code = 200
                        self.headers = headers
                        self.closed = False

                    @property
                    def text(self):
                        raise AssertionError("res.text must not be accessed when Content-Length exceeds limit")

                    def close(self):
                        self.closed = True

                r_cl = NoTextResp({"Content-Length": str(api_server.MAX_BODY_BYTES + 1)})
                with mock.patch.dict(sys.modules, {"urequests": _make_fake_urequests(r_cl)}):
                    scheduler._pull_from_others(db, cfg)
                self.assertTrue(r_cl.closed)
                with db.connection() as conn:
                    rows = conn.execute("SELECT hostname FROM other_records").fetchall()
                self.assertEqual(rows, [("keep-cl",)])

                # res.raw ストリームがある場合は小チャンク(<=1024B)で段階読取し、途中切断時は既存を保持すること
                class GuardedStream:
                    def __init__(self, body_bytes):
                        self._data = body_bytes
                        self._pos = 0
                        self.max_req_size = 0

                    def read(self, size=-1):
                        if size is None or size < 0 or size > 1024:
                            raise MemoryError(f"Requested too large single read: {size}")
                        self.max_req_size = max(self.max_req_size, size)
                        out = self._data[self._pos : self._pos + size]
                        self._pos += len(out)
                        return out

                class RawStreamResp:
                    def __init__(self, body_bytes, declared_cl=None):
                        self.status_code = 200
                        self.headers = {} if declared_cl is None else {"Content-Length": str(declared_cl)}
                        self.raw = GuardedStream(body_bytes)
                        self.closed = False

                    def close(self):
                        self.closed = True

                raw_payload = json.dumps(
                    [{"hostname": "stream-ok", "ip_address": "192.0.2.25", "record_type": "A", "ttl": 70}]
                ).encode("utf-8")
                r_raw = RawStreamResp(raw_payload, declared_cl=len(raw_payload))
                with mock.patch.dict(sys.modules, {"urequests": _make_fake_urequests(r_raw)}):
                    scheduler._pull_from_others(db, cfg)
                self.assertTrue(r_raw.closed)
                self.assertLessEqual(r_raw.raw.max_req_size, 1024)
                with db.connection() as conn:
                    rows = conn.execute("SELECT hostname FROM other_records").fetchall()
                self.assertEqual(rows, [("stream-ok",)])

                # Content-Length より途中で切断された場合は既存レコードを保持する
                r_trunc = RawStreamResp(raw_payload[:10], declared_cl=len(raw_payload))
                with mock.patch.dict(sys.modules, {"urequests": _make_fake_urequests(r_trunc)}):
                    scheduler._pull_from_others(db, cfg)
                self.assertTrue(r_trunc.closed)
                with db.connection() as conn:
                    rows = conn.execute("SELECT hostname FROM other_records").fetchall()
                self.assertEqual(rows, [("stream-ok",)])

                # Content-Length なしでも小チャンクで正常取得できること
                raw_payload2 = json.dumps(
                    [{"hostname": "stream-ok", "ip_address": "192.0.2.25", "record_type": "A", "ttl": 75}]
                ).encode("utf-8")
                r_nocl = RawStreamResp(raw_payload2, declared_cl=None)
                with mock.patch.dict(sys.modules, {"urequests": _make_fake_urequests(r_nocl)}):
                    scheduler._pull_from_others(db, cfg)
                self.assertTrue(r_nocl.closed)
                self.assertLessEqual(r_nocl.raw.max_req_size, 1024)
                with db.connection() as conn:
                    rows = conn.execute("SELECT hostname, ttl FROM other_records").fetchall()
                self.assertEqual(rows, [("stream-ok", 75)])

                # CPython urllib.request 経路での 503・上限超過保持と _http_post_json の非2xx例外
                class FakeUrllibResp:
                    def __init__(self, status, body):
                        self.status = status
                        self._body = body

                    def __enter__(self):
                        return self

                    def __exit__(self, *_args):
                        pass

                    def read(self, size=None):
                        return self._body if size is None else self._body[:size]

                with mock.patch.dict(sys.modules, {"urequests": None}):
                    with mock.patch("urllib.request.urlopen", return_value=FakeUrllibResp(503, b"[]")):
                        scheduler._pull_from_others(db, cfg)
                    with db.connection() as conn:
                        rows = conn.execute("SELECT hostname FROM other_records").fetchall()
                    self.assertEqual(rows, [("stream-ok",)])

                    with mock.patch(
                        "urllib.request.urlopen",
                        return_value=FakeUrllibResp(200, b"[" + b" " * api_server.MAX_BODY_BYTES + b"]"),
                    ):
                        scheduler._pull_from_others(db, cfg)
                    with db.connection() as conn:
                        rows = conn.execute("SELECT hostname FROM other_records").fetchall()
                    self.assertEqual(rows, [("stream-ok",)])

                    with mock.patch("urllib.request.urlopen", return_value=FakeUrllibResp(302, b"")):
                        with self.assertRaises(RuntimeError):
                            scheduler._http_post_json("http://192.0.2.20:53080/api/other-records", b"{}", {}, False)

                # _http_post_json (urequests 経路) でも非2xxは例外
                r_post_302 = FakeResp(302, "")

                class _URPost:
                    @staticmethod
                    def post(_url, data=None, headers=None, timeout=5):
                        return r_post_302

                with mock.patch.dict(sys.modules, {"urequests": _URPost}):
                    with self.assertRaises(RuntimeError):
                        scheduler._http_post_json("http://192.0.2.20:53080/api/other-records", b"{}", {}, True)
                self.assertTrue(r_post_302.closed)

    def test_pico_post_stream_and_storage_failure(self):
        import io

        handler = object.__new__(api_server.mDNSProxyAPIHandler)
        handler.server = mock.Mock()
        handler.server.sys_config = config.SimpleConfigParser()
        handler.client_address = ("192.0.2.2", 12345)
        handler.path = "/api/other-records"
        handler._post_auth = (True, "test-token", "sender")
        handler._check_auth = mock.Mock(side_effect=AssertionError("already authenticated"))
        handler._send_json = mock.Mock()
        handler.send_error = mock.Mock()
        handler.server.db.connection.side_effect = MemoryError("test failure")
        with (
            mock.patch.object(sys, "platform", "rp2"),
            mock.patch.object(scheduler, "_get_node_id", return_value="receiver"),
            mock.patch("mdns_server._get_my_lan_ips", return_value=[]),
            mock.patch.object(scheduler, "_merge_records") as merge,
        ):
            for payload, expected in ((b"{}", 400), (b'{"records":[]}', 503)):
                handler.rfile = io.BytesIO(payload)
                handler.headers = {"content-length": str(len(payload))}
                handler.do_POST()
                self.assertIsNone(handler.rfile)
                self.assertEqual(handler.send_error.call_args.args[0], expected)
            handler.server.db.connection.assert_called_once()
            merge.assert_not_called()
            handler._send_json.assert_not_called()

    def test_run_cycle_uses_ttl_elapsed_argument(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = database.Database(db_path=os.path.join(tmp, "ttl_elapsed.sqlite3"))
            db.init_db()
            with db.connection() as conn:
                conn.execute(
                    "INSERT INTO self_records (hostname, ip_address, record_type, ttl, resolution_method) "
                    "VALUES ('aging-host', '192.0.2.40', 'A', 60, 'pure_mdns')"
                )
            cfg = config.SimpleConfigParser()
            cfg.add_section("system")
            cfg.set("system", "interval", "30")
            cfg.set("system", "node_id", "node9999")
            with (
                mock.patch("scheduler._sync_ini_if_changed"),
                mock.patch("scheduler._sync_fixed_proxies"),
                mock.patch("dns_resolver.resolve_all"),
                mock.patch("scheduler._pull_from_others"),
                mock.patch("scheduler._sync_to_others"),
                mock.patch("scheduler._merge_records"),
            ):
                scheduler.run_cycle(db, cfg, ttl_elapsed=15)
            with db.connection() as conn:
                ttl_after = conn.execute("SELECT ttl FROM self_records WHERE hostname = 'aging-host'").fetchone()[0]
            self.assertEqual(ttl_after, 45)

    def test_static_hosts_sync_only_on_change_and_interval(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = database.Database(db_path=os.path.join(tmp, "sync_hosts.sqlite3"))
            db.init_db()
            with db.connection() as conn:
                conn.execute(
                    "INSERT INTO self_records (hostname, ip_address, record_type, ttl, resolution_method) "
                    "VALUES ('local-node', '192.0.2.10', 'A', 120, 'self_ip')"
                )
                conn.execute("INSERT INTO static_hosts (hostname, ip_address) VALUES ('dyn-target-1', NULL)")
                conn.execute(
                    "INSERT INTO other_proxies (ip_address, port, token, discovery_method, is_active) "
                    "VALUES ('192.0.2.20', 53080, 'tok1', 'fixed', 1)"
                )
                conn.execute(
                    "INSERT INTO other_proxies (ip_address, port, token, discovery_method, is_active) "
                    "VALUES ('192.0.2.21', 53080, 'tok2', 'fixed', 1)"
                )

            cfg = config.SimpleConfigParser()
            cfg.add_section("system")
            cfg.set("system", "node_id", "node1234")
            cfg.add_section("network")
            cfg.set("network", "mdns_hostname", "local-node")

            posted_urls = []

            def _fake_post(url, _payload, _headers, _is_pico, _tick=None):
                posted_urls.append(url)

            with (
                mock.patch("mdns_server._get_my_lan_ips", return_value=["192.0.2.10"]),
                mock.patch("scheduler.STATIC_HOSTS_RESYNC_CYCLES", 3),
                mock.patch("scheduler.should_sync_static_hosts", wraps=scheduler.should_sync_static_hosts),
            ):
                # resync_cycles=3 で検証するためパッチ関数でラップ
                orig_should = scheduler.should_sync_static_hosts

                def _should_3(ep, sig, resync_cycles=3):
                    return orig_should(ep, sig, resync_cycles=3)

                with (
                    mock.patch("scheduler.should_sync_static_hosts", side_effect=_should_3),
                    mock.patch("scheduler._http_post_json", side_effect=_fake_post),
                ):
                    # 1周期目: 初回なので other-records(2) + static-hosts(2) = 4本
                    scheduler._sync_to_others(db, cfg)
                    self.assertEqual(sum(1 for u in posted_urls if u.endswith("/api/static-hosts")), 2)
                    self.assertEqual(sum(1 for u in posted_urls if u.endswith("/api/other-records")), 2)

                    # 2周期目: static_hosts 未変更のため static-hosts は0本、other-records 2本のみ
                    posted_urls.clear()
                    scheduler._sync_to_others(db, cfg)
                    self.assertEqual(sum(1 for u in posted_urls if u.endswith("/api/static-hosts")), 0)
                    self.assertEqual(sum(1 for u in posted_urls if u.endswith("/api/other-records")), 2)

                    # 3周期目: 未変更のまま引き続きスキップ
                    posted_urls.clear()
                    scheduler._sync_to_others(db, cfg)
                    self.assertEqual(sum(1 for u in posted_urls if u.endswith("/api/static-hosts")), 0)

                    # 4周期目 (elapsed_cycles+1 == 3): 定期再送タイミングで2本送信
                    posted_urls.clear()
                    scheduler._sync_to_others(db, cfg)
                    self.assertEqual(sum(1 for u in posted_urls if u.endswith("/api/static-hosts")), 2)

                    # 内容変更時は次周期すぐ送信され、片側が失敗した場合はその宛先のみ次周期リトライされること
                    with db.connection() as conn:
                        conn.execute("INSERT INTO static_hosts (hostname, ip_address) VALUES ('dyn-target-2', NULL)")

                    def _fail_one(url, _payload, _headers, _is_pico, _tick=None):
                        if "192.0.2.21" in url and url.endswith("/api/static-hosts"):
                            raise OSError("temp timeout")
                        posted_urls.append(url)

                    posted_urls.clear()
                    with mock.patch("scheduler._http_post_json", side_effect=_fail_one):
                        scheduler._sync_to_others(db, cfg)
                    self.assertEqual(
                        [u for u in posted_urls if u.endswith("/api/static-hosts")],
                        ["http://192.0.2.20:53080/api/static-hosts"],
                    )

                    # 次周期: 前回成功した .20 はスキップされ、失敗した .21 のみリトライ送信される
                    posted_urls.clear()
                    scheduler._sync_to_others(db, cfg)
                    self.assertEqual(
                        [u for u in posted_urls if u.endswith("/api/static-hosts")],
                        ["http://192.0.2.21:53080/api/static-hosts"],
                    )


if __name__ == "__main__":
    unittest.main()
