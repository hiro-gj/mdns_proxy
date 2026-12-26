from contextlib import contextmanager
import os
import sqlite3
import sys

from config import get_base_dir, is_valid_lan_ipv4, normalize_hostname
from logger_config import logger


def _migrate_other_proxies(cursor):
    """旧DBの UNIQUE(ip_address) 二重制約・空文字 node_id=''・重複 (ip_address, port) 行を安全に正規化する"""
    cursor.execute("UPDATE other_proxies SET node_id = NULL WHERE node_id = ''")
    cursor.execute("UPDATE other_proxies SET port = 53080 WHERE port IS NULL")
    cursor.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='other_proxies'")
    row = cursor.fetchone()
    ddl = " ".join((row[0] or "").upper().split()) if row else ""
    if not ddl:
        return

    if "IP_ADDRESS TEXT NOT NULL UNIQUE" in ddl:
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS other_proxies_migrated (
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
        cursor.execute(
            """
            INSERT OR IGNORE INTO other_proxies_migrated
                (proxy_id, node_id, ip_address, port, token, discovery_method, last_seen, is_active)
            SELECT proxy_id, NULLIF(node_id, ''), ip_address, COALESCE(port, 53080),
                   token, discovery_method, last_seen, is_active
            FROM other_proxies
            """
        )
        cursor.execute("DROP TABLE other_proxies")
        cursor.execute("ALTER TABLE other_proxies_migrated RENAME TO other_proxies")

    # 旧環境で蓄積した同一 (ip_address, port) の重複行を最新 proxy_id 優先で除去してからユニークインデックスを作成する
    cursor.execute(
        """
        DELETE FROM other_proxies
        WHERE proxy_id NOT IN (
            SELECT MAX(proxy_id)
            FROM other_proxies
            GROUP BY ip_address, port
        )
        """
    )
    cursor.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='other_records'"
    )
    if cursor.fetchone():
        cursor.execute(
            "DELETE FROM other_records WHERE source_proxy_id NOT IN (SELECT proxy_id FROM other_proxies)"
        )
    cursor.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_other_proxies_ip_port ON other_proxies(ip_address, port)")


class Database:
    def __init__(self, db_path=None):
        if db_path:
            self.db_path = db_path
        else:
            base_dir = get_base_dir()
            db_dir = os.path.join(base_dir, "db") if base_dir else "db"
            self.db_path = os.path.join(db_dir, "mdns_proxy.sqlite3")
        parent = os.path.dirname(self.db_path)
        if parent:
            os.makedirs(parent, exist_ok=True)
            if sys.platform != "rp2" and os.name != "nt" and hasattr(os, "chmod"):
                try:
                    os.chmod(parent, 0o750)
                except Exception:
                    pass

    def get_connection(self):
        return sqlite3.connect(self.db_path, timeout=30.0)

    @contextmanager
    def connection(self):
        conn = sqlite3.connect(self.db_path, timeout=30.0)
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def init_db(self):
        with self.connection() as conn:
            cursor = conn.cursor()
            mode_row = cursor.execute("PRAGMA journal_mode=WAL;").fetchone()
            mode = (mode_row[0] if mode_row else "").lower()
            if mode not in ("wal", "memory"):
                raise RuntimeError(f"Failed to enable WAL mode (actual: {mode})")
            cursor.execute("PRAGMA synchronous=NORMAL;")
            cursor.execute("PRAGMA busy_timeout=15000;")

            cursor.execute(
                """
                CREATE TABLE IF NOT EXISTS static_hosts (
                    host_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    hostname TEXT NOT NULL UNIQUE,
                    ip_address TEXT,
                    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                    updated_at DATETIME DEFAULT CURRENT_TIMESTAMP
                )
                """
            )
            cursor.execute("PRAGMA table_info(static_hosts)")
            columns = [col[1] for col in cursor.fetchall()]
            if "ip_address" not in columns:
                cursor.execute("ALTER TABLE static_hosts ADD COLUMN ip_address TEXT")

            cursor.execute(
                """
                CREATE TABLE IF NOT EXISTS self_records (
                    record_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    hostname TEXT NOT NULL,
                    ip_address TEXT NOT NULL,
                    record_type TEXT NOT NULL,
                    ttl INTEGER NOT NULL,
                    resolution_method TEXT NOT NULL,
                    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                    updated_at DATETIME DEFAULT CURRENT_TIMESTAMP
                )
                """
            )
            cursor.execute(
                """
                CREATE TABLE IF NOT EXISTS other_proxies (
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
            cursor.execute("PRAGMA table_info(other_proxies)")
            op_columns = [col[1] for col in cursor.fetchall()]
            if "node_id" not in op_columns:
                cursor.execute("ALTER TABLE other_proxies ADD COLUMN node_id TEXT")
                cursor.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_other_proxies_node_id ON other_proxies(node_id)")
            if "port" not in op_columns:
                cursor.execute("ALTER TABLE other_proxies ADD COLUMN port INTEGER DEFAULT 53080")

            _migrate_other_proxies(cursor)

            cursor.execute(
                """
                CREATE TABLE IF NOT EXISTS other_records (
                    record_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    source_proxy_id INTEGER NOT NULL,
                    hostname TEXT NOT NULL,
                    ip_address TEXT NOT NULL,
                    record_type TEXT NOT NULL,
                    ttl INTEGER NOT NULL,
                    received_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                    FOREIGN KEY(source_proxy_id) REFERENCES other_proxies(proxy_id)
                )
                """
            )
            cursor.execute(
                """
                CREATE TABLE IF NOT EXISTS merged_records (
                    record_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    hostname TEXT NOT NULL,
                    ip_address TEXT NOT NULL,
                    record_type TEXT NOT NULL,
                    ttl INTEGER NOT NULL,
                    source_type TEXT NOT NULL,
                    source_record_id INTEGER,
                    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                    updated_at DATETIME DEFAULT CURRENT_TIMESTAMP
                )
                """
            )
            conn.commit()

        if sys.platform != "rp2" and os.name != "nt" and hasattr(os, "chmod") and os.path.exists(self.db_path):
            try:
                os.chmod(self.db_path, 0o640)
            except Exception:
                pass

    def sync_static_hosts(self, hosts_config, sys_config=None, remove_unlisted=True):
        """search_hosts.ini の内容を正規化して static_hosts テーブルに同期する"""
        if hosts_config is None or not hosts_config.has_section("hosts"):
            return

        ini_hosts = {}
        for k, v in hosts_config.items("hosts"):
            norm_host = normalize_hostname(k, sys_config)
            if not norm_host:
                logger.warning(f"[Database] Skipping invalid hostname in search_hosts.ini: {k!r}")
                continue
            clean_ip = v.strip() if isinstance(v, str) and v.strip() else None
            if clean_ip and not is_valid_lan_ipv4(clean_ip):
                logger.warning(f"[Database] Skipping invalid static IP for {norm_host}: {clean_ip!r}")
                continue
            ini_hosts[norm_host] = clean_ip

        with self.connection() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT hostname, ip_address FROM static_hosts")
            existing_rows = cursor.fetchall()
            existing_hosts = {}
            for raw_host, ip_val in existing_rows:
                norm_existing = normalize_hostname(raw_host, sys_config)
                if not norm_existing or norm_existing != raw_host:
                    cursor.execute("DELETE FROM static_hosts WHERE hostname = ?", (raw_host,))
                    continue
                existing_hosts[raw_host] = ip_val

            for host, ip in ini_hosts.items():
                if host not in existing_hosts:
                    cursor.execute(
                        "INSERT INTO static_hosts (hostname, ip_address) VALUES (?, ?)",
                        (host, ip),
                    )
                elif existing_hosts[host] != ip:
                    cursor.execute(
                        "UPDATE static_hosts SET ip_address = ?, updated_at = CURRENT_TIMESTAMP WHERE hostname = ?",
                        (ip, host),
                    )

            if remove_unlisted:
                for host in list(existing_hosts.keys()):
                    if host not in ini_hosts:
                        cursor.execute("DELETE FROM static_hosts WHERE hostname = ?", (host,))

            conn.commit()

