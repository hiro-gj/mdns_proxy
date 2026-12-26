import importlib.util
import os
import sys
import tempfile
import unittest

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
SRC_DIR = os.path.join(REPO_ROOT, "src")
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

import wifi_manager


class TestPicoSqliteAndWifiCrypto(unittest.TestCase):
    def test_pico_sqlite_literal_insert_and_atomic_save(self):
        spec = importlib.util.spec_from_file_location("pico_sqlite3", os.path.join(SRC_DIR, "sqlite3.py"))
        pico_sqlite3 = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(pico_sqlite3)

        with tempfile.TemporaryDirectory() as tmp:
            db_file = os.path.join(tmp, "mdns_proxy.sqlite3")
            conn = pico_sqlite3.connect(db_file)
            cur = conn.cursor()
            cur.execute("CREATE TABLE IF NOT EXISTS self_records (record_id INTEGER PRIMARY KEY)")
            cur.execute(
                "INSERT INTO self_records (hostname, ip_address, record_type, ttl, resolution_method) VALUES (?, ?, 'A', ?, ?)",
                ("pico-node", "192.168.8.3", 120, "self_ip"),
            )
            cur.execute(
                "INSERT INTO self_records (hostname, ip_address, record_type, ttl, resolution_method) VALUES (?, ?, 'A', ?, ?)",
                ("peer-pc", "192.168.8.53", 120, "pure_mdns"),
            )
            conn.commit()

            cur.execute("DELETE FROM self_records WHERE hostname = ?", ("pico-node",))
            cur.execute(
                "INSERT INTO self_records (hostname, ip_address, record_type, ttl, resolution_method) VALUES (?, ?, 'A', ?, ?)",
                ("new-host", "192.168.8.60", 120, "pure_mdns"),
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

            json_file = db_file.replace(".sqlite3", ".json")
            self.assertTrue(os.path.exists(json_file))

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


if __name__ == "__main__":
    unittest.main()
