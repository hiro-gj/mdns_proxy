import importlib.util
import os
import sys
import tempfile
import unittest

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
SRC_DIR = os.path.join(REPO_ROOT, "src")
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

import wifi_manager  # noqa: E402


class TestPicoSqliteAndWifiCrypto(unittest.TestCase):
    def test_pico_batch_merge_priority_and_rollback(self):
        from unittest import mock

        import database
        import scheduler

        spec = importlib.util.spec_from_file_location("pico_batch", os.path.join(SRC_DIR, "sqlite3.py"))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        sql = (
            "INSERT INTO other_records (source_proxy_id, hostname, ip_address, record_type, ttl) VALUES (?, ?, ?, ?, ?)"
        )
        masks = [("192.0.2.1", "255.255.255.0")]
        with (
            tempfile.TemporaryDirectory() as tmp,
            mock.patch.object(database, "sqlite3", mod),
            mock.patch.object(scheduler, "_get_my_ips_with_masks", return_value=masks),
        ):
            db = database.Database(db_path=os.path.join(tmp, "batch.sqlite3"))
            db.init_db()
            mod.consume_stats()
            with db.connection() as conn:
                cur = conn.cursor()
                cur.execute(
                    "INSERT INTO self_records (hostname, ip_address, record_type, ttl, resolution_method) "
                    "VALUES ('peer-0', '192.0.2.5', 'A', 90, 'static')"
                )
                cur.executemany(sql, ((1, f"peer-{i}", "198.51.100.2", "A", 20) for i in range(100)))
                self.assertEqual(cur.rowcount, 100)
                cur.executemany(sql, [(2, "peer-1", "192.0.2.7", "A", 60)])
            with self.assertRaises(mod.DatabaseError), db.connection() as conn:
                conn.cursor().executemany(sql, [(3, "extra", "192.0.2.8", "A", 20), (3,)])
            observed = []

            def udp_read():
                with db.connection() as reader:
                    observed.append(len(reader.cursor().execute("SELECT hostname FROM merged_records").fetchall()))

            scheduler._merge_records(db, udp_tick=udp_read)
            self.assertGreaterEqual(len(observed), 25)
            self.assertEqual(set(observed), {0})
            observed.clear()
            scheduler._merge_records(db, udp_tick=udp_read)
            self.assertEqual(set(observed), {100})
            with db.connection() as conn:
                rows = (
                    conn.cursor()
                    .execute("SELECT hostname, ip_address, source_type, source_record_id FROM merged_records")
                    .fetchall()
                )
            self.assertEqual(len(rows), 100)
            self.assertIn(("peer-0", "192.0.2.5", "self", 1), rows)
            self.assertIn(("peer-1", "192.0.2.7", "self", 101), rows)
            self.assertIn(("peer-99", "198.51.100.2", "other", 100), rows)
            stats = mod.consume_stats()
            self.assertEqual((stats["loads"], stats["saves"]), (0, 0))

    def test_pico_sqlite_literal_insert_and_atomic_save(self):
        spec = importlib.util.spec_from_file_location("pico_sqlite3", os.path.join(SRC_DIR, "sqlite3.py"))
        pico_sqlite3 = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(pico_sqlite3)

        with tempfile.TemporaryDirectory() as tmp:
            db_file = os.path.join(tmp, "mdns_proxy.sqlite3")
            json_file = db_file.replace(".sqlite3", ".json")
            conn = pico_sqlite3.connect(db_file)
            cur = conn.cursor()
            cur.execute("CREATE TABLE IF NOT EXISTS self_records (record_id INTEGER PRIMARY KEY)")
            cur.execute(
                "INSERT INTO self_records "
                "(hostname, ip_address, record_type, ttl, resolution_method) "
                "VALUES (?, ?, 'A', ?, ?)",
                ("pico-node", "192.0.2.3", 120, "self_ip"),
            )
            cur.execute(
                "INSERT INTO self_records "
                "(hostname, ip_address, record_type, ttl, resolution_method) "
                "VALUES (?, ?, 'A', ?, ?)",
                ("peer-pc", "192.0.2.53", 120, "pure_mdns"),
            )
            conn.commit()

            cur.execute("DELETE FROM self_records WHERE hostname = ?", ("pico-node",))
            cur.execute(
                "INSERT INTO self_records "
                "(hostname, ip_address, record_type, ttl, resolution_method) "
                "VALUES (?, ?, 'A', ?, ?)",
                ("new-host", "192.0.2.60", 120, "pure_mdns"),
            )
            conn.commit()

            rows = cur.execute(
                "SELECT record_id, hostname, ip_address, record_type, ttl, resolution_method FROM self_records"
            ).fetchall()
            self.assertEqual(len(rows), 2)
            ids = [r[0] for r in rows]
            self.assertEqual(len(set(ids)), 2)
            self.assertEqual(ids, [2, 3])
            for _rid, _h, _ip, rtype, ttl_val, method in rows:
                self.assertEqual(rtype, "A")
                self.assertEqual(ttl_val, 120)
                self.assertIn(method, ("pure_mdns", "self_ip"))

            # 動的テーブル(self_records)のみの変更ではフラッシュへ書き込まない
            self.assertFalse(os.path.exists(json_file))

            # static_hosts 変更時のみフラッシュへアトミック保存し、動的テーブルは含めない
            cur.execute("CREATE TABLE IF NOT EXISTS static_hosts (host_id INTEGER PRIMARY KEY)")
            cur.execute("INSERT INTO static_hosts (hostname, ip_address) VALUES (?, ?)", ("nas-box", "192.0.2.90"))
            conn.commit()
            self.assertTrue(os.path.exists(json_file))
            with open(json_file, "r", encoding="utf-8") as f:
                saved_raw = f.read()
            self.assertIn("static_hosts", saved_raw)
            self.assertNotIn("self_records", saved_raw)

    def test_wifi_random_iv_encryption_compatibility(self):
        installer_path = os.path.join(REPO_ROOT, "setup", "RasPiPicoW", "mDNS-Proxy-RasPiPicoW-Installer.py")
        spec = importlib.util.spec_from_file_location("pico_installer", installer_path)
        pico_installer = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(pico_installer)

        with tempfile.TemporaryDirectory() as tmp:
            key_file = os.path.join(tmp, ".wifi_key")
            with open(key_file, "w", encoding="utf-8") as f:
                f.write("random-test-wifi-aes-secret-key-2026\n")

            sample_pw = "WpA3-Sae#TestPass!9876"
            enc1 = pico_installer.encrypt_password(sample_pw, target_dir=tmp)
            enc2 = pico_installer.encrypt_password(sample_pw, target_dir=tmp)
            self.assertNotEqual(enc1, enc2)
            self.assertTrue(pico_installer.verify_encrypted_password(sample_pw, enc1, target_dir=tmp))
            self.assertEqual(wifi_manager.decrypt_password(enc1, key_file=key_file), sample_pw)
            self.assertEqual(wifi_manager.decrypt_password(enc2, key_file=key_file), sample_pw)

    def test_pico_sqlite_dirty_tracking_and_safe_persist(self):
        from unittest import mock

        spec = importlib.util.spec_from_file_location("pico_sqlite3_dirty", os.path.join(SRC_DIR, "sqlite3.py"))
        pico_sqlite3 = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(pico_sqlite3)

        with tempfile.TemporaryDirectory() as tmp:
            db_file = os.path.join(tmp, "dirty.sqlite3")
            json_file = os.path.join(tmp, "dirty.json")
            bak_file = json_file + ".bak"

            conn = pico_sqlite3.connect(db_file)
            cur = conn.cursor()
            # 未変更時は SELECT でもテーブル生成も保存も行わない
            cur.execute("SELECT hostname FROM merged_records")
            self.assertNotIn("merged_records", conn.tables)
            conn.commit()
            self.assertFalse(os.path.exists(json_file))

            # 変更1回につき保存1回、連続 commit では保存しない
            save_calls = []
            real_atomic = pico_sqlite3.atomic_save_json

            def _counting_save(path, tables):
                save_calls.append(path)
                return real_atomic(path, tables)

            with mock.patch.object(pico_sqlite3, "atomic_save_json", side_effect=_counting_save):
                cur.execute("CREATE TABLE IF NOT EXISTS static_hosts (host_id INTEGER PRIMARY KEY)")
                cur.execute(
                    "INSERT INTO static_hosts (hostname, ip_address) VALUES (?, ?)",
                    ("node-a", "192.0.2.11"),
                )
                conn.commit()
                self.assertEqual(len(save_calls), 1)
                conn.commit()
                self.assertEqual(len(save_calls), 1)

                # 値が変わらない UPDATE や 0件 DELETE は dirty にしない
                cur.execute("UPDATE static_hosts SET ip_address = ? WHERE hostname = ?", ("192.0.2.11", "node-a"))
                cur.execute("DELETE FROM static_hosts WHERE hostname = ?", ("missing",))
                self.assertFalse(conn.dirty)
                conn.commit()
                self.assertEqual(len(save_calls), 1)

            # 保存失敗時は例外を伝播し dirty を維持し、確定表へ未保存の変更を漏らさない
            cur.execute("UPDATE static_hosts SET ip_address = ? WHERE hostname = ?", ("192.0.2.99", "node-a"))
            self.assertTrue(conn.dirty)
            with mock.patch.object(pico_sqlite3, "atomic_save_json", side_effect=MemoryError("oom")):
                with self.assertRaises(MemoryError):
                    conn.commit()
            self.assertTrue(conn.dirty)
            self.assertEqual(conn._store.tables["static_hosts"][0]["ip_address"], "192.0.2.11")
            conn.close()

            # os.replace 非存在時の .bak 退避置換で、新 rename 失敗時に旧版が維持されること
            real_atomic(json_file, {"static_hosts": [{"hostname": "good", "ip_address": "192.0.2.99"}]})
            real_rename = os.rename

            def _fail_second_rename(src, dst):
                if src.endswith(".tmp"):
                    raise OSError(28, "No space left on device")
                return real_rename(src, dst)

            with (
                mock.patch.object(pico_sqlite3.os, "replace", side_effect=AttributeError("no replace")),
                mock.patch.object(pico_sqlite3.os, "rename", side_effect=_fail_second_rename),
            ):
                with self.assertRaises(OSError):
                    real_atomic(json_file, {"static_hosts": []})

            # 旧版が復元されており、破損JSONで上書きされないことを確認（プロセス再起動を reset_connections で模擬）
            self.assertTrue(os.path.exists(json_file))
            pico_sqlite3.reset_connections(db_file)
            reopened = pico_sqlite3.connect(db_file)
            self.assertEqual(reopened.tables["static_hosts"][0]["hostname"], "good")

            # 主ファイル破損時は .bak があれば復旧し、無ければ例外を送出して空DB上書きを防ぐ
            with open(bak_file, "w", encoding="utf-8") as f:
                f.write('{"static_hosts": [{"hostname": "from-bak"}]}')
            with open(json_file, "w", encoding="utf-8") as f:
                f.write("{broken json")
            pico_sqlite3.reset_connections(db_file)
            recovered = pico_sqlite3.connect(db_file)
            self.assertEqual(recovered.tables["static_hosts"][0]["hostname"], "from-bak")

            os.remove(bak_file)
            pico_sqlite3.reset_connections(db_file)
            with self.assertRaises(Exception):
                pico_sqlite3.connect(db_file)

            # commit() 単体利用時に親ディレクトリ未作成でも自動作成されること
            nested_db = os.path.join(tmp, "nested", "sub", "auto.sqlite3")
            nested_conn = pico_sqlite3.connect(nested_db)
            ncur = nested_conn.cursor()
            ncur.execute("CREATE TABLE IF NOT EXISTS t1 (id INTEGER PRIMARY KEY)")
            ncur.execute("INSERT INTO t1 (id) VALUES (?)", (1,))
            nested_conn.commit()
            nested_conn.close()
            self.assertTrue(os.path.exists(nested_db.replace(".sqlite3", ".json")))

            # MemoryError 時は .bak 読込を試みず即再送出すること
            with open(bak_file, "w", encoding="utf-8") as f:
                f.write('{"static_hosts": [{"hostname": "should-not-read"}]}')
            with open(json_file, "w", encoding="utf-8") as f:
                f.write('{"static_hosts": []}')
            pico_sqlite3.reset_connections(db_file)
            seen_reads = []
            orig_read = pico_sqlite3._read_json_file

            def _oom_on_main(path):
                seen_reads.append(path)
                if path == json_file:
                    raise MemoryError("oom during load")
                return orig_read(path)

            with mock.patch.object(pico_sqlite3, "_read_json_file", side_effect=_oom_on_main):
                with self.assertRaises(MemoryError):
                    pico_sqlite3.connect(db_file)
            self.assertEqual(seen_reads, [json_file])

            # 保存失敗直後の rollback() は全表再ロードしないこと
            conn2 = pico_sqlite3.connect(nested_db)
            cur2 = conn2.cursor()
            cur2.execute("INSERT INTO t1 (id) VALUES (?)", (2,))
            with mock.patch.object(pico_sqlite3, "atomic_save_json", side_effect=MemoryError("oom save")):
                with self.assertRaises(MemoryError):
                    conn2.commit()
            with mock.patch.object(
                conn2, "load", side_effect=AssertionError("rollback must not reload after save failure")
            ):
                conn2.rollback()
            self.assertTrue(conn2.dirty)

    def test_closed_connection_releases_tables_with_live_cursor(self):
        import gc
        import weakref

        spec = importlib.util.spec_from_file_location("pico_sqlite_close", os.path.join(SRC_DIR, "sqlite3.py"))
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)

        class Rows(list):
            pass

        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "close.sqlite3")
            db = module.connect(path)
            cur = db.cursor()
            db.tables["probe"] = Rows([{"ttl": 60}])
            ref = weakref.ref(db.tables["probe"])
            cur.execute("UPDATE probe SET ttl = ?", (54,))
            db.close()
            db.close()
            gc.collect()
            self.assertIsNone(ref())
            with self.assertRaises(module.DatabaseError):
                cur.execute("SELECT ttl FROM probe")
            with self.assertRaises(module.DatabaseError):
                db.commit()
            self.assertNotIn("probe", module.connect(path).tables)

    def test_udp_readiness_and_low_memory(self):
        from unittest import mock

        import main

        sock = mock.Mock()
        with mock.patch("select.select", return_value=([], [], [])):
            self.assertIsNone(main._read_udp(sock, 4096))
        sock.recvfrom.assert_not_called()
        addr = ("192.0.2.9", 5353)
        with mock.patch("select.select", return_value=([sock], [], [])):
            sock.recvfrom.side_effect = [MemoryError, (b"q", addr), MemoryError, (b"x" * 513, addr)]
            self.assertEqual(main._read_udp(sock, 4096), (b"q", addr))
            self.assertIsNone(main._read_udp(sock, 4096))
        self.assertEqual(sock.recvfrom.call_args_list, [mock.call(4096), mock.call(513)] * 2)

    def test_pico_http_server_edge_cases(self):
        import types
        from unittest import mock

        fake_impl = types.SimpleNamespace(name="micropython", cache_tag=None)
        fake_usocket = types.SimpleNamespace()
        spec = importlib.util.spec_from_file_location("pico_http_server", os.path.join(SRC_DIR, "http", "server.py"))
        pico_http = importlib.util.module_from_spec(spec)
        with (
            mock.patch.object(sys, "implementation", fake_impl),
            mock.patch.dict(sys.modules, {"usocket": fake_usocket}),
        ):
            spec.loader.exec_module(pico_http)

        class FakeClientSock:
            def __init__(self, chunks):
                self._chunks = list(chunks)
                self.sent = b""
                self.closed = False

            def recv(self, _n):
                if not self._chunks:
                    return b""
                part = self._chunks.pop(0)
                if isinstance(part, OSError):
                    raise part
                return part

            def settimeout(self, value):
                self.timeout = value

            def sendall(self, data):
                self.sent += data

            def close(self):
                self.closed = True

        class RecordingHandler(pico_http.BaseHTTPRequestHandler):
            called = False

            def do_POST(self):
                self.called = True
                body = self.rfile.read()
                self.send_response(200)
                self.end_headers()
                self.wfile.write(body)

        # ヘッダ境界 \r\n\r\n がチャンク境界をまたいでも正しく結合して処理できること
        s_split = FakeClientSock([b"POST /api/test HTTP/1.1\r\nContent-Length: 4\r", b"\n\r\nab", b"cd"])
        h_split = RecordingHandler(s_split, ("192.0.2.1", 12345), None)
        self.assertTrue(h_split.called)
        self.assertTrue(s_split.sent.endswith(b"abcd"))
        self.assertTrue(s_split.closed)

        # 重複 Content-Length を 400 で拒否
        s_dup = FakeClientSock([b"POST /api/test HTTP/1.1\r\nContent-Length: 2\r\nContent-Length: 2\r\n\r\nab"])
        h_dup = RecordingHandler(s_dup, ("192.0.2.1", 12345), None)
        self.assertFalse(h_dup.called)
        self.assertIn(b"400", s_dup.sent)

        # 負値 Content-Length を 400 で拒否
        s_neg = FakeClientSock([b"POST /api/test HTTP/1.1\r\nContent-Length: -1\r\n\r\n"])
        h_neg = RecordingHandler(s_neg, ("192.0.2.1", 12345), None)
        self.assertFalse(h_neg.called)
        self.assertIn(b"400", s_neg.sent)

        # 不正 Content-Length を 400 で拒否
        s_bad = FakeClientSock([b"POST /api/test HTTP/1.1\r\nContent-Length: abc\r\n\r\n"])
        h_bad = RecordingHandler(s_bad, ("192.0.2.1", 12345), None)
        self.assertFalse(h_bad.called)
        self.assertIn(b"400", s_bad.sent)

        # 本文途中切断時は do_POST を呼ばない
        s_trunc = FakeClientSock([b"POST /api/test HTTP/1.1\r\nContent-Length: 10\r\n\r\n1234"])
        h_trunc = RecordingHandler(s_trunc, ("192.0.2.1", 12345), None)
        self.assertFalse(h_trunc.called)
        self.assertTrue(s_trunc.closed)

        # 5秒期限超過時は中断して do_POST を呼ばない
        s_slow = FakeClientSock([b"POST /api/test HTTP/1.1\r\nContent-Length: 4\r\n\r\n", b"12", b"34"])
        with mock.patch.object(pico_http, "_elapsed_ms", side_effect=[0, 6000]):
            h_slow = RecordingHandler(s_slow, ("192.0.2.1", 12345), None)
        self.assertFalse(h_slow.called)
        self.assertTrue(s_slow.closed)

        # 通信待ちの間は同じ接続を保持し、各 tick で最大1回しか読まない。
        hdr = b"POST /api/test HTTP/1.1\r\nContent-Length: 4\r\n\r\na"
        slow = FakeClientSock([hdr, OSError(110), b"bc", b"d"])
        server = pico_http.HTTPServer(("", 0), RecordingHandler)
        server.socket = mock.Mock()
        server.socket.accept.return_value = slow, ("192.0.2.1", 12345)
        for left in (3, 2, 1):
            server.tick()
            self.assertEqual(len(slow._chunks), left)
            self.assertFalse(slow.closed)
            self.assertFalse(slow.sent)
        server.tick()
        server.socket.accept.assert_called_once()
        self.assertTrue(slow.closed)
        self.assertTrue(slow.sent.endswith(b"abcd"))
        self.assertIsNone(server._pending)

        class RefusingHandler(RecordingHandler):
            def prepare_post(self):
                self.send_error(401, "Unauthorized")
                return False, None, None

        denied = FakeClientSock([hdr, b"bcd"])
        handler = RefusingHandler(denied, ("192.0.2.1", 12345), None)
        self.assertFalse(handler.called)
        self.assertIsNone(handler.rfile)
        self.assertEqual(denied._chunks, [b"bcd"])
        self.assertIn(b"401", denied.sent)

        with mock.patch.object(pico_http, "MAX_HEADER_BYTES", len(hdr) - 2):
            long_header = FakeClientSock([hdr])
            self.assertFalse(RecordingHandler(long_header, ("192.0.2.1", 12345), None).called)
            self.assertIn(b"431", long_header.sent)
        for size in (b"+4", b"0_4", b"4\r\nTransfer-Encoding: chunked"):
            sock = FakeClientSock([hdr.replace(b": 4", b": " + size), b"bcd"])
            self.assertFalse(RecordingHandler(sock, ("192.0.2.1", 12345), None).called)
            self.assertIn(b"400", sock.sent)

    def test_pico_udp_pair_and_rejoin_helpers(self):
        from unittest import mock

        import main as proxy_main
        import mdns_server

        seen = []
        turn = False
        for _ in range(2):
            turn = proxy_main.service_udp_pair("m", "l", turn, lambda s, _size: seen.append(s))
        self.assertEqual(seen, ["m", "l", "l", "m"])
        self.assertEqual(proxy_main.rejoin_targets(False, False, True, False), (False, True))
        self.assertEqual(proxy_main.rejoin_targets(False, False, False, True), (True, False))
        self.assertEqual(proxy_main.rejoin_targets(True, False, True, True), (True, True))
        self.assertEqual(proxy_main.rejoin_targets(False, True, True, True), (True, True))

        # 4件満杯ドレイン(full=1)、部分ドレイン + OSError 集計、および結果コード分類の検証
        addr = ("192.0.2.9", 5353)
        stats = [0, 0, 0, 0, 0, 0]
        with (
            mock.patch.object(proxy_main, "_read_udp", side_effect=[(b"1", addr)] * 4),
            mock.patch.object(
                mdns_server,
                "_handle_query",
                side_effect=[
                    mdns_server.R_ANSWERED,
                    mdns_server.R_IGNORED,
                    mdns_server.R_NOT_FOUND,
                    mdns_server.R_SUPPRESSED,
                ],
            ),
        ):
            cnt, _max_ms, full, oserr = proxy_main.drain_udp_socket(object(), False, 4096, None, None, stats)
        self.assertEqual((cnt, full, oserr), (4, 1, 0))
        self.assertEqual(stats[1:], [1, 1, 1, 1, 0])

        with (
            mock.patch.object(proxy_main, "_read_udp", side_effect=[(b"2", addr), OSError("rx err")]),
            mock.patch.object(mdns_server, "handle_query_llmnr", return_value=mdns_server.R_SEND_FAIL),
        ):
            cnt2, _max_ms2, full2, oserr2 = proxy_main.drain_udp_socket(object(), True, 1024, None, None, stats)
        self.assertEqual((cnt2, full2, oserr2), (1, 0, 1))
        self.assertEqual(stats[1:], [1, 1, 1, 1, 1])

    def test_pico_sqlite_ram_resident_zero_io_and_atomic_swap(self):
        import json

        spec = importlib.util.spec_from_file_location("pico_sqlite_ram", os.path.join(SRC_DIR, "sqlite3.py"))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        with tempfile.TemporaryDirectory() as tmp:
            db_file = os.path.join(tmp, "resident.sqlite3")
            json_file = db_file.replace(".sqlite3", ".json")
            # 旧版JSONにトークン等の揮発表が含まれていても、起動時読込1回のみで static_hosts だけ常駐化する
            with open(json_file, "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "static_hosts": [{"host_id": 1, "hostname": "keep-host", "ip_address": None}],
                        "other_proxies": [{"proxy_id": 1, "ip_address": "192.0.2.9", "token": "secret-tok"}],
                        "other_records": [{"record_id": 1, "hostname": "stale", "ip_address": "192.0.2.8"}],
                    },
                    f,
                )

            mod.consume_stats()
            c1 = mod.connect(db_file)
            st_boot = mod.consume_stats()
            self.assertEqual(st_boot["loads"], 1)
            self.assertEqual(st_boot["saves"], 0)
            self.assertIn("static_hosts", c1.tables)
            self.assertNotIn("other_proxies", c1.tables)
            c1.close()

            # close() 後の再接続はプロセス内で同一インスタンスを返し、JSON再読込は0回
            c2 = mod.connect(db_file)
            self.assertIs(c2, c1)
            self.assertEqual(mod.consume_stats()["loads"], 0)

            # 通常周期: 動的3表 + other_proxies の更新・commit・close を繰り返しても読込0回・保存0回
            for cycle in range(3):
                conn = mod.connect(db_file)
                cur = conn.cursor()
                for tbl in ("self_records", "other_records", "merged_records", "other_proxies"):
                    cur.execute(f"CREATE TABLE IF NOT EXISTS {tbl} (id INTEGER PRIMARY KEY)")
                cur.execute("DELETE FROM self_records")
                cur.execute(
                    "INSERT INTO self_records (hostname, ip_address, record_type, ttl, resolution_method) "
                    "VALUES (?, ?, 'A', ?, 'self_ip')",
                    ("self-node", "192.0.2.1", 120 - cycle),
                )
                cur.execute(
                    "INSERT INTO other_proxies (node_id, ip_address, port, token, discovery_method) "
                    "VALUES ('peer0001', '192.0.2.2', 53080, 'tok-not-saved', 'token')"
                )
                cur.execute("DELETE FROM merged_records")
                cur.execute(
                    "INSERT INTO merged_records "
                    "(hostname, ip_address, record_type, ttl, source_type, source_record_id) "
                    "VALUES (?, ?, 'A', ?, 'self', 1)",
                    ("self-node", "192.0.2.1", 120 - cycle),
                )
                conn.commit()
                conn.close()

            st_cycles = mod.consume_stats()
            self.assertEqual(st_cycles["loads"], 0)
            self.assertEqual(st_cycles["saves"], 0)

            # 協調tickからの再入読取時および例外ロールバック時に削除途中の空状態を見せないこと
            outer = mod.connect(db_file)
            ocur = outer.cursor()
            ocur.execute("DELETE FROM merged_records")
            # 外側が未commitのまま再入接続で参照すると、確定済みのレコードが見える
            inner = mod.connect(db_file)
            self.assertIsNot(inner, outer)
            rows_during_update = inner.cursor().execute("SELECT hostname FROM merged_records").fetchall()
            self.assertEqual(rows_during_update, [("self-node",)])
            inner.close()

            # 外側で例外ロールバックしても確定済みの表は無傷で残る
            outer.rollback()
            outer.close()
            verify = mod.connect(db_file)
            self.assertEqual(
                verify.cursor().execute("SELECT hostname FROM merged_records").fetchall(),
                [("self-node",)],
            )

            # static_hosts 変更1回につき保存1回、かつ保存JSONにトークンや動的3表を含めない
            vcur = verify.cursor()
            vcur.execute("INSERT INTO static_hosts (hostname, ip_address) VALUES (?, ?)", ("added-host", None))
            verify.commit()
            verify.close()
            st_static = mod.consume_stats()
            self.assertEqual(st_static["loads"], 0)
            self.assertEqual(st_static["saves"], 1)
            with open(json_file, "r", encoding="utf-8") as f:
                persisted = json.load(f)
            self.assertEqual(list(persisted.keys()), ["static_hosts"])
            self.assertEqual(len(persisted["static_hosts"]), 2)

    def test_pico_lookup_index_parity_reentrancy_and_release(self):
        import gc
        from unittest import mock
        import weakref

        import database
        import mdns_server
        import scheduler

        spec = importlib.util.spec_from_file_location("pico_sqlite_idx", os.path.join(SRC_DIR, "sqlite3.py"))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        class TrackedList(list):
            pass

        masks = [("192.0.2.1", "255.255.255.0")]
        with (
            tempfile.TemporaryDirectory() as tmp,
            mock.patch.object(database, "sqlite3", mod),
            mock.patch.object(scheduler, "_get_my_ips_with_masks", return_value=masks),
        ):
            db = database.Database(db_path=os.path.join(tmp, "idx.sqlite3"))
            db.init_db()
            with db.connection() as conn:
                cur = conn.cursor()
                for i in range(10):
                    cur.execute(
                        "INSERT INTO self_records (hostname, ip_address, record_type, ttl, resolution_method) "
                        "VALUES (?, ?, 'A', 90, 'pure_mdns')",
                        (f"host-{i}", f"192.0.2.{10 + i}"),
                    )
                cur.executemany(
                    "INSERT INTO other_records (source_proxy_id, hostname, ip_address, record_type, ttl) "
                    "VALUES (?, ?, ?, ?, ?)",
                    ((1, f"host-{i}", f"198.51.100.{(i % 200) + 1}", "A", 60) for i in range(10, 100)),
                )
            scheduler._merge_records(db)

            # 100件一致 + 未登録 + 空文字の102照会が全走査(ORDER BY付加で索引バイパス)と完全一致すること
            for i in range(100):
                got = mdns_server._lookup_record(db, f"host-{i}", "local")
                self.assertIsNotNone(got)
                with db.connection() as conn:
                    full_rows = (
                        conn.cursor()
                        .execute(
                            "SELECT ip_address, ttl, source_type, record_type FROM merged_records "
                            "WHERE hostname = ? OR hostname = ? ORDER BY record_id",
                            (f"host-{i}", f"host-{i}.local"),
                        )
                        .fetchall()
                    )
                self.assertEqual((got[0], got[1], got[2]), (full_rows[0][0], full_rows[0][1], full_rows[0][2]))
                if i < 10:
                    self.assertEqual(got[3], "pure_mdns")
            self.assertIsNone(mdns_server._lookup_record(db, "unregistered-host", "local"))
            self.assertIsNone(mdns_server._lookup_record(db, "", "local"))

            # 旧確定表を TrackedList で索引化した後、再マージ中は旧データを返し commit 後は解放されること
            store = mod._STORES[db.db_path.replace(".sqlite3", ".json")]
            tracked_old = TrackedList(store.tables["merged_records"])
            store.tables["merged_records"] = tracked_old
            store.invalidate_index("merged_records")
            self.assertEqual(mdns_server._lookup_record(db, "host-99", "local")[0], "198.51.100.100")
            old_ref = weakref.ref(tracked_old)
            del tracked_old

            with db.connection() as conn:
                conn.cursor().execute("DELETE FROM other_records WHERE hostname = ?", ("host-99",))

            seen_during_merge = []

            def tick_lookup():
                rec = mdns_server._lookup_record(db, "host-99", "local")
                seen_during_merge.append(rec[0] if rec else None)

            scheduler._merge_records(db, udp_tick=tick_lookup)
            self.assertGreaterEqual(len(seen_during_merge), 20)
            self.assertEqual(set(seen_during_merge), {"198.51.100.100"})
            self.assertIsNone(mdns_server._lookup_record(db, "host-99", "local"))

            gc.collect()
            self.assertIsNone(old_ref())


if __name__ == "__main__":
    unittest.main()
