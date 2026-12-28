import binascii
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import sys
import threading

try:
    import hashlib as _hl
except ImportError:
    import uhashlib as _hl

from config import get_cfg_non_empty, get_env, get_int_cfg, is_valid_lan_ipv4, normalize_hostname
from logger_config import logger
import mdns_server

try:
    from http.server import ThreadingHTTPServer as ProxyHTTPServer
except ImportError:
    ProxyHTTPServer = HTTPServer

MAX_BODY_BYTES = 262144
MAX_RECORDS_PER_REQUEST = 500
_HMAC_PAD_CACHE = (None, None, None)


def _const_time_eq(a_str, b_str):
    if not isinstance(a_str, str) or not isinstance(b_str, str):
        return False
    a = a_str.encode("utf-8")
    b = b_str.encode("utf-8")
    if len(a) != len(b):
        return False
    diff = 0
    for x, y in zip(a, b):
        diff |= x ^ y
    return diff == 0


def _hmac_sha256_hex(key_bytes, msg_bytes):
    global _HMAC_PAD_CACHE
    if sys.platform != "rp2":
        try:
            import hmac as _std_hmac

            if _std_hmac is not None:
                return _std_hmac.new(key_bytes, msg_bytes, _hl.sha256).hexdigest()
        except ImportError:
            pass

    cached_key, i_key_pad, o_key_pad = _HMAC_PAD_CACHE
    if cached_key != key_bytes:
        raw_key = _hl.sha256(key_bytes).digest() if len(key_bytes) > 64 else key_bytes
        key_padded = raw_key + b"\x00" * (64 - len(raw_key))
        o_key_pad = bytes(b ^ 0x5C for b in key_padded)
        i_key_pad = bytes(b ^ 0x36 for b in key_padded)
        _HMAC_PAD_CACHE = (key_bytes, i_key_pad, o_key_pad)
    inner = _hl.sha256(i_key_pad + msg_bytes).digest()
    outer = _hl.sha256(o_key_pad + inner).digest()
    return binascii.hexlify(outer).decode("utf-8")


def _clean_node_id(raw_id):
    if not isinstance(raw_id, str):
        return None
    s = raw_id.strip()
    if not s or len(s) > 64:
        return None
    for ch in s:
        is_ok = ("a" <= ch <= "z") or ("A" <= ch <= "Z") or ("0" <= ch <= "9") or ch == "-"
        if not is_ok:
            return None
    return s


def build_auth_token(sys_config, node_id):
    prefix = get_cfg_non_empty(sys_config, "system", "token_prefix", env_key="MDNS_TOKEN_PREFIX", fallback="mDNSProxy_")
    secret = get_cfg_non_empty(sys_config, "system", "shared_secret", env_key="MDNS_PROXY_SHARED_SECRET")
    host = mdns_server.get_my_canonical_hostname(sys_config)
    base = f"{prefix}{host}_{node_id}"
    if secret:
        sig = _hmac_sha256_hex(secret.encode("utf-8"), base.encode("utf-8"))[:24]
        return f"{base}_{sig}"
    return base


def verify_auth_header(auth_header, sys_config):
    if not auth_header or not isinstance(auth_header, str) or not auth_header.startswith("Token "):
        return False, None
    token = auth_header[6:].strip()
    prefix = get_cfg_non_empty(sys_config, "system", "token_prefix", env_key="MDNS_TOKEN_PREFIX", fallback="mDNSProxy_")
    if not token.startswith(prefix):
        return False, None
    secret = get_cfg_non_empty(sys_config, "system", "shared_secret", env_key="MDNS_PROXY_SHARED_SECRET")
    if secret:
        parts = token.rsplit("_", 1)
        if len(parts) != 2:
            return False, None
        base, recv_sig = parts
        expected = _hmac_sha256_hex(secret.encode("utf-8"), base.encode("utf-8"))[:24]
        if not _const_time_eq(recv_sig, expected):
            return False, None
        rest = base[len(prefix) :]
        node_parts = rest.rsplit("_", 1)
        return True, _clean_node_id(node_parts[-1]) if len(node_parts) == 2 else None
    rest = token[len(prefix) :]
    node_parts = rest.rsplit("_", 1)
    return True, _clean_node_id(node_parts[-1]) if len(node_parts) == 2 else None


def upsert_sender_proxy(cursor, sender_node_id, client_ip, sender_port, token):
    """LIKE 前方一致バグや UNIQUE 制約衝突を起こさず安全に送信元プロキシを特定・更新する"""
    proxy_id = None
    existing_node_id = None
    clean_id = _clean_node_id(sender_node_id)

    if clean_id:
        cursor.execute("SELECT proxy_id, node_id FROM other_proxies WHERE node_id = ?", (clean_id,))
        row = cursor.fetchone()
        if row:
            proxy_id, existing_node_id = row[0], row[1]

    cursor.execute(
        "SELECT proxy_id, node_id FROM other_proxies WHERE ip_address = ? AND port = ?",
        (client_ip, sender_port),
    )
    ip_row = cursor.fetchone()

    if proxy_id and ip_row and ip_row[0] != proxy_id:
        dup_id = ip_row[0]
        cursor.execute("UPDATE other_records SET source_proxy_id = ? WHERE source_proxy_id = ?", (proxy_id, dup_id))
        cursor.execute("DELETE FROM other_proxies WHERE proxy_id = ?", (dup_id,))
    elif not proxy_id and ip_row:
        proxy_id, existing_node_id = ip_row[0], ip_row[1]

    final_node_id = clean_id if clean_id else _clean_node_id(existing_node_id)
    if proxy_id:
        cursor.execute(
            "UPDATE other_proxies SET node_id=?, ip_address=?, port=?, token=?, "
            "last_seen=CURRENT_TIMESTAMP, is_active=1 WHERE proxy_id=?",
            (final_node_id, client_ip, sender_port, token, proxy_id),
        )
        return proxy_id

    cursor.execute(
        "INSERT INTO other_proxies (node_id, ip_address, port, token, discovery_method, is_active) "
        "VALUES (?, ?, ?, ?, 'token', 1)",
        (final_node_id, client_ip, sender_port, token),
    )
    return cursor.lastrowid


class mDNSProxyAPIHandler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        logger.debug(f"[API HTTP] {self.client_address[0]} - {fmt % args}")

    def _send_json(self, status_code, payload):
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status_code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _check_auth(self):
        auth_header = self.headers.get("authorization")
        ok, token_node_id = verify_auth_header(auth_header, self.server.sys_config)
        if not ok:
            logger.warning(f"[API Security] Unauthorized access rejected from {self.client_address[0]} on {self.path}")
            self.send_error(401, "Unauthorized")
            return False, None, None
        token = auth_header[6:].strip()
        return True, token, token_node_id

    def do_GET(self):
        if self.path != "/api/merged-records":
            self.send_error(404, "Not Found")
            return

        udp_tick = getattr(self.server, "udp_tick", None) if sys.platform == "rp2" else None
        if get_env("MDNS_ALLOW_UNAUTH_GET") != "1":
            ok, _token, _node_id = self._check_auth()
            if not ok:
                return
        if udp_tick is not None:
            udp_tick()

        try:
            with self.server.db.connection() as conn:
                cursor = conn.cursor()
                cursor.execute("SELECT hostname, ip_address, record_type, ttl, source_type FROM merged_records")
                records = [
                    {
                        "hostname": row[0],
                        "ip_address": row[1],
                        "record_type": row[2],
                        "ttl": row[3],
                        "source_type": row[4],
                    }
                    for row in cursor.fetchall()
                ]
            if udp_tick is not None:
                udp_tick()
            self._send_json(200, records)
        except Exception as e:
            logger.error(f"[API Server] GET /api/merged-records error from {self.client_address[0]}: {e}")
            self.send_error(500, "Internal Server Error")

    def prepare_post(self):
        # Pico は本文のバッファを確保する前に呼び出す。
        if self.path not in ("/api/other-records", "/api/static-hosts"):
            self.send_error(404, "Not Found")
            return False, None, None
        return self._check_auth()

    def do_POST(self):
        import scheduler

        ok, token, token_node_id = getattr(self, "_post_auth", None) or self.prepare_post()
        if not ok:
            return

        try:
            content_length = int(self.headers.get("content-length", 0))
        except (TypeError, ValueError):
            content_length = -1

        if content_length <= 0 or content_length > MAX_BODY_BYTES:
            logger.warning(
                f"[API Security] Invalid Content-Length ({content_length}) from {self.client_address[0]} on {self.path}"
            )
            self.send_error(413 if content_length > MAX_BODY_BYTES else 400, "Invalid Payload Size")
            return

        my_node_id = scheduler._get_node_id(self.server.sys_config)
        header_node_id = _clean_node_id(self.headers.get("x-sender-node-id"))
        sender_node_id = header_node_id or token_node_id

        sender_port_str = self.headers.get("x-sender-port")
        try:
            sender_port = int(sender_port_str) if sender_port_str else 53080
            if sender_port < 1 or sender_port > 65535:
                sender_port = 53080
        except ValueError:
            sender_port = 53080

        if sender_node_id and sender_node_id == my_node_id:
            self._send_json(201, {"status": "success", "message": "Ignored self loopback"})
            return

        try:
            if sys.platform == "rp2":
                # HTTP 互換層が受信済みの本文だけを保持する。再コピーせず解析する。
                data = json.load(self.rfile)
                self.rfile.close()
                self.rfile = None
                udp_tick = getattr(self.server, "udp_tick", None)
                if udp_tick is not None:
                    udp_tick()
            else:
                body = self.rfile.read(content_length)
                if len(body) != content_length:
                    raise ValueError("Incomplete request")
                data = json.loads(body.decode("utf-8"))
            if not isinstance(data, dict):
                raise ValueError("JSON root must be an object")
        except MemoryError:
            self.send_error(503, "Insufficient memory")
            return
        except Exception as e:
            logger.warning(f"[API Security] Malformed JSON from {self.client_address[0]} on {self.path}: {e}")
            self.send_error(400, "Bad Request")
            return

        if self.path == "/api/other-records":
            self._handle_post_other_records(data, sender_node_id, sender_port, token)
        else:
            self._handle_post_static_hosts(data, sender_node_id, sender_port, token)

    def _handle_post_other_records(self, data, sender_node_id, sender_port, token):
        import scheduler

        raw_records = data.pop("records", None)
        if not isinstance(raw_records, list) or len(raw_records) > MAX_RECORDS_PER_REQUEST:
            logger.warning(f"[API Security] Invalid records list from {self.client_address[0]}")
            self.send_error(400, "Bad Request")
            return

        default_ttl = get_int_cfg(
            self.server.sys_config, "system", "ttl", env_key="MDNS_TTL", fallback=120, min_val=10, max_val=86400
        )
        my_lan_ips = set(mdns_server._get_my_lan_ips(self.server.sys_config))
        my_host = mdns_server.get_my_canonical_hostname(self.server.sys_config)
        validated_records = []
        udp_tick = getattr(self.server, "udp_tick", None) if sys.platform == "rp2" else None
        for index, rec in enumerate(raw_records):
            if udp_tick is not None and index % 4 == 0:
                udp_tick()
            if not isinstance(rec, dict):
                continue
            norm_host = normalize_hostname(rec.get("hostname"), self.server.sys_config)
            ip_val = rec.get("ip_address")
            if not norm_host or not is_valid_lan_ipv4(ip_val):
                logger.warning("[API Security] Rejected invalid record")
                continue
            clean_ip = ip_val.strip()
            if norm_host == my_host or clean_ip in my_lan_ips:
                continue
            rtype = rec.get("record_type", "A")
            if rtype not in ("A", "AAAA"):
                rtype = "A"
            ttl_val = scheduler.normalize_synced_ttl(rec, default_ttl=default_ttl)
            validated_records.append((norm_host, clean_ip, rtype, ttl_val))

        del raw_records
        try:
            if udp_tick is not None:
                udp_tick()
            with self.server.db.connection() as conn:
                cursor = conn.cursor()
                proxy_id = upsert_sender_proxy(cursor, sender_node_id, self.client_address[0], sender_port, token)
                cursor.execute("DELETE FROM other_records WHERE source_proxy_id = ?", (proxy_id,))
                cursor.executemany(
                    "INSERT INTO other_records (source_proxy_id, hostname, ip_address, record_type, ttl) "
                    "VALUES (?, ?, ?, ?, ?)",
                    ((proxy_id, nh, cip, rt, tv) for nh, cip, rt, tv in validated_records),
                )
                conn.commit()
            del validated_records
            if udp_tick is not None:
                udp_tick()
            scheduler._merge_records(self.server.db, self.server.sys_config, udp_tick=udp_tick)
            if udp_tick is not None:
                udp_tick()
            self._send_json(201, {"status": "success"})
        except Exception as e:
            logger.error(f"[API Server] DB error in /api/other-records from {self.client_address[0]}: {e}")
            self.send_error(503, "Database unavailable")

    def _handle_post_static_hosts(self, data, sender_node_id, sender_port, token):
        raw_hosts = data.get("hosts", [])
        if not isinstance(raw_hosts, list) or len(raw_hosts) > MAX_RECORDS_PER_REQUEST:
            logger.warning(f"[API Security] Invalid hosts list from {self.client_address[0]}")
            self.send_error(400, "Bad Request")
            return

        valid_hosts = []
        for item in raw_hosts:
            if not isinstance(item, dict):
                continue
            nh = normalize_hostname(item.get("hostname"), self.server.sys_config)
            if nh and nh not in valid_hosts:
                valid_hosts.append(nh)

        try:
            with self.server.db.connection() as conn:
                cursor = conn.cursor()
                upsert_sender_proxy(cursor, sender_node_id, self.client_address[0], sender_port, token)
                cursor.execute("SELECT hostname FROM static_hosts")
                existing_hosts = set(r[0] for r in cursor.fetchall())
                for nh in valid_hosts:
                    if nh not in existing_hosts:
                        cursor.execute("INSERT INTO static_hosts (hostname) VALUES (?)", (nh,))
                        existing_hosts.add(nh)
                conn.commit()
            self._send_json(201, {"status": "success"})
        except Exception as e:
            logger.error(f"[API Server] DB error in /api/static-hosts from {self.client_address[0]}: {e}")
            self.send_error(503, "Database unavailable")


def start_server(db, sys_config, port=53080):
    try:
        if sys.platform == "rp2":
            server = HTTPServer(("", port), mDNSProxyAPIHandler)
            server.db = db
            server.sys_config = sys_config
            import usocket as socket

            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            s.bind(("", port))
            s.listen(2)
            s.settimeout(0)
            server.socket = s
            logger.info(f"[API Server] (Single-Core Non-blocking) Listening on port {port}...")
        else:
            ProxyHTTPServer.allow_reuse_address = True
            server = ProxyHTTPServer(("", port), mDNSProxyAPIHandler)
            server.daemon_threads = True
            server.db = db
            server.sys_config = sys_config
            t = threading.Thread(target=server.serve_forever, daemon=True)
            t.start()
            logger.info(f"[API Server] Listening on port {port}...")
        return server
    except Exception as e:
        logger.error(f"[API Server] Failed to start: {e}")
        return None
