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
import database  # noqa: E402
import scheduler  # noqa: E402


class TestDatabaseMigration(unittest.TestCase):
    def setUp(self):
        scheduler.reset_node_id_cache()

    def test_legacy_db_migration_and_empty_node_id(self):
        import sqlite3 as std_sqlite3

        with tempfile.TemporaryDirectory() as tmp:
            db_path = os.path.join(tmp, "legacy.sqlite3")
            conn = std_sqlite3.connect(db_path)
            conn.execute(
                """
                CREATE TABLE other_proxies (
                    proxy_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    node_id TEXT UNIQUE,
                    ip_address TEXT NOT NULL UNIQUE,
                    port INTEGER DEFAULT 80,
                    token TEXT NOT NULL,
                    discovery_method TEXT NOT NULL,
                    last_seen DATETIME DEFAULT CURRENT_TIMESTAMP,
                    is_active BOOLEAN DEFAULT 1
                )
                """
            )
            conn.execute(
                "INSERT INTO other_proxies "
                "(node_id, ip_address, port, token, discovery_method) "
                "VALUES ('', '192.168.10.10', 53080, 'tok1', 'fixed')"
            )
            conn.commit()
            conn.close()

            db = database.Database(db_path=db_path)
            db.init_db()

            with db.connection() as c:
                cur = c.cursor()
                cur.execute("SELECT node_id FROM other_proxies WHERE ip_address='192.168.10.10'")
                self.assertIsNone(cur.fetchone()[0])
                cur.execute(
                    "INSERT INTO other_proxies "
                    "(node_id, ip_address, port, token, discovery_method) "
                    "VALUES ('nodeb222', '192.168.10.10', 53081, 'tok2', 'token')"
                )

            with mock.patch.dict(os.environ, {"MDNS_PROXY_BASE_DIR": tmp}, clear=False):
                sys_ini = os.path.join(tmp, "system.ini")
                with open(sys_ini, "w", encoding="utf-8") as f:
                    f.write("[system]\nnode_id = \n[network]\nexternal_proxies = 192.168.20.10:53080\n")
                cfg = config.load_system_config()
                nid = scheduler._get_node_id(cfg)
                self.assertEqual(len(nid), 8)

                scheduler._sync_fixed_proxies(db, cfg)
                with db.connection() as c:
                    rows = c.execute("SELECT ip_address, port FROM other_proxies").fetchall()
                ips_ports = {(r[0], r[1]) for r in rows}
                self.assertIn(("192.168.20.10", 53080), ips_ports)
                self.assertNotIn(("192.168.10.10", 53080), ips_ports)

    def test_duplicate_ip_port_rows_deduplicated_on_init(self):
        import sqlite3 as std_sqlite3

        with tempfile.TemporaryDirectory() as tmp:
            db_path = os.path.join(tmp, "dup_proxies.sqlite3")
            conn = std_sqlite3.connect(db_path)
            conn.execute(
                """
                CREATE TABLE other_proxies (
                    proxy_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    node_id TEXT UNIQUE,
                    ip_address TEXT NOT NULL,
                    port INTEGER DEFAULT 53080,
                    token TEXT NOT NULL,
                    discovery_method TEXT NOT NULL,
                    last_seen DATETIME DEFAULT CURRENT_TIMESTAMP,
                    is_active BOOLEAN DEFAULT 1
                )
                """
            )
            conn.execute(
                "INSERT INTO other_proxies "
                "(ip_address, port, token, discovery_method) "
                "VALUES ('192.168.1.12', 53080, 'old1', 'fixed')"
            )
            conn.execute(
                "INSERT INTO other_proxies "
                "(ip_address, port, token, discovery_method) "
                "VALUES ('192.168.1.12', 53080, 'new2', 'token')"
            )
            conn.commit()
            conn.close()

            db = database.Database(db_path=db_path)
            db.init_db()
            with db.connection() as c:
                rows = c.execute("SELECT ip_address, port, token FROM other_proxies").fetchall()
            self.assertEqual(rows, [("192.168.1.12", 53080, "new2")])


if __name__ == "__main__":
    unittest.main()
