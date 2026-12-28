import json
import os
import sys
import threading
import time
import uuid

import config
from config import get_base_dir, get_cfg_non_empty, get_int_cfg, is_valid_lan_ipv4, normalize_hostname
import dns_resolver
from logger_config import logger
import mdns_server

_NODE_ID_CACHE = None
_LAST_HOSTS_MTIME = None
STATIC_HOSTS_RESYNC_CYCLES = 20
_STATIC_HOSTS_SYNC_STATE = {}


def reset_node_id_cache():
    global _NODE_ID_CACHE
    _NODE_ID_CACHE = None
    _STATIC_HOSTS_SYNC_STATE.clear()


def should_sync_static_hosts(endpoint_key, hosts_sig, resync_cycles=STATIC_HOSTS_RESYNC_CYCLES):
    """POST /api/static-hosts を初回・内容変更時・一定周期到達時のみ送信対象とする"""
    if not hosts_sig:
        return False
    state = _STATIC_HOSTS_SYNC_STATE.get(endpoint_key)
    if state is None:
        return True
    prev_sig, elapsed_cycles = state
    if prev_sig != hosts_sig:
        return True
    if elapsed_cycles + 1 >= max(1, int(resync_cycles)):
        return True
    _STATIC_HOSTS_SYNC_STATE[endpoint_key] = (prev_sig, elapsed_cycles + 1)
    return False


def _get_node_id(sys_config):
    """空文字設定 node_id = の場合でも確実に一意UUIDを生成・キャッシュ・保存する"""
    global _NODE_ID_CACHE
    cached = getattr(sys_config, "_cached_node_id", None) if sys_config is not None else None
    if cached:
        return cached

    val = get_cfg_non_empty(sys_config, "system", "node_id", env_key="MDNS_NODE_ID")
    if val:
        if sys_config is not None:
            try:
                sys_config._cached_node_id = val
            except Exception:
                pass
        _NODE_ID_CACHE = val
        return val

    if _NODE_ID_CACHE and sys_config is None:
        return _NODE_ID_CACHE

    val = str(uuid.uuid4())[:8]
    _NODE_ID_CACHE = val
    if sys_config is not None:
        try:
            sys_config._cached_node_id = val
        except Exception:
            pass
        try:
            if not sys_config.has_section("system"):
                sys_config.add_section("system")
            sys_config.set("system", "node_id", val)
            base = get_base_dir()
            ini_path = os.path.join(base, "system.ini") if base else "system.ini"
            with open(ini_path, "w", encoding="utf-8") as f:
                sys_config.write(f)
        except Exception as e:
            logger.warning(f"[_get_node_id] Could not persist node_id to system.ini (using {val}): {e}")
    return val


def _clear_dynamic_cache(db):
    """サービス起動時に古い動的キャッシュレコードを破棄・初期化する"""
    try:
        with db.connection() as conn:
            cursor = conn.cursor()
            cursor.execute("DELETE FROM self_records")
            cursor.execute("DELETE FROM other_records")
            cursor.execute("DELETE FROM merged_records")
            conn.commit()
            logger.info("[Scheduler] Cleared dynamic record tables on startup.")
    except Exception as e:
        logger.error(f"[Scheduler] Failed to clear dynamic cache on startup: {e}")


def _sync_ini_if_changed(db, sys_config):
    global _LAST_HOSTS_MTIME
    try:
        base = get_base_dir()
        ini_path = os.path.join(base, "search_hosts.ini") if base else "search_hosts.ini"
        mtime = None
        if os.path.exists(ini_path):
            try:
                mtime = os.stat(ini_path)[8]
            except Exception:
                mtime = None
        if mtime is not None and _LAST_HOSTS_MTIME is not None and mtime == _LAST_HOSTS_MTIME:
            return
        hosts_cfg = config.load_hosts_config()
        remove_unlisted = _LAST_HOSTS_MTIME is not None
        db.sync_static_hosts(hosts_cfg, sys_config=sys_config, remove_unlisted=remove_unlisted)
        _LAST_HOSTS_MTIME = mtime
    except Exception as ex_sync:
        logger.error(f"[Scheduler] Failed to sync static_hosts from INI: {ex_sync}")


def run_cycle(db, sys_config, tick_cb=None, ttl_elapsed=None, udp_tick=None):
    """1サイクル分の定期タスクを実行する（CPython / Pico W / --once 共通。tick_cbでシングルコア協調応答を維持）"""

    def _yield_tick():
        if tick_cb is not None:
            try:
                tick_cb()
            except Exception:
                pass

    interval = get_int_cfg(
        sys_config, "system", "interval", env_key="MDNS_INTERVAL", fallback=30, min_val=5, max_val=3600
    )
    cleanup_elapsed = interval if ttl_elapsed is None else ttl_elapsed
    _sync_ini_if_changed(db, sys_config)
    _yield_tick()
    _sync_fixed_proxies(db, sys_config)
    _yield_tick()
    _cleanup_records(db, cleanup_elapsed)
    _yield_tick()
    dns_resolver.resolve_all(db, sys_config, tick_cb=tick_cb, udp_tick=udp_tick)
    _yield_tick()
    _pull_from_others(db, sys_config, tick_cb=tick_cb, udp_tick=udp_tick)
    _yield_tick()
    _sync_to_others(db, sys_config, tick_cb=tick_cb, udp_tick=udp_tick)
    _yield_tick()
    _merge_records(db, sys_config, udp_tick=udp_tick)
    _yield_tick()
    return interval


def loop_task(db, sys_config):
    _clear_dynamic_cache(db)
    try:
        _sync_fixed_proxies(db, sys_config)
    except Exception as e:
        logger.error(f"[Scheduler] Failed to sync fixed proxies at startup: {e}")

    while True:
        interval = get_int_cfg(
            sys_config, "system", "interval", env_key="MDNS_INTERVAL", fallback=30, min_val=5, max_val=3600
        )
        start_ts = time.time()
        try:
            logger.info("[Scheduler] Running periodic tasks...")
            interval = run_cycle(db, sys_config)
        except Exception as e:
            logger.error(f"[Scheduler] Error: {e}")
        elapsed = time.time() - start_ts
        time.sleep(max(1.0, float(interval) - elapsed))


def _sync_fixed_proxies(db, sys_config):
    """設定ファイル上の external_proxies と DB 上の fixed プロキシを過不足なく同期する"""
    my_node_id = _get_node_id(sys_config)
    my_ips = set(mdns_server._get_my_lan_ips(sys_config)) | {"127.0.0.1", "127.0.1.1"}
    raw_list = get_cfg_non_empty(
        sys_config, "network", "external_proxies", env_key="MDNS_EXTERNAL_PROXIES", fallback=""
    )

    configured_endpoints = set()
    for item in raw_list.split(","):
        item = item.strip()
        if not item:
            continue
        if ":" in item:
            ip, p_str = item.split(":", 1)
            try:
                port = int(p_str)
            except ValueError:
                port = 53080
        else:
            ip, port = item, 53080
        ip = ip.strip()
        if port < 1 or port > 65535:
            port = 53080
        if is_valid_lan_ipv4(ip) and ip not in my_ips:
            configured_endpoints.add((ip, port))

    with db.connection() as conn:
        cursor = conn.cursor()
        cursor.execute("DELETE FROM other_proxies WHERE node_id = ?", (my_node_id,))
        for mip in my_ips:
            cursor.execute("DELETE FROM other_proxies WHERE ip_address = ?", (mip,))

        cursor.execute("SELECT proxy_id, ip_address, port, discovery_method FROM other_proxies")
        for pid, pip, pport, method in cursor.fetchall():
            norm_port = int(pport) if pport else 53080
            if method == "fixed" and (pip, norm_port) not in configured_endpoints:
                cursor.execute("DELETE FROM other_records WHERE source_proxy_id = ?", (pid,))
                cursor.execute("DELETE FROM other_proxies WHERE proxy_id = ?", (pid,))

        for ip, port in configured_endpoints:
            cursor.execute("SELECT proxy_id FROM other_proxies WHERE ip_address = ? AND port = ?", (ip, port))
            row = cursor.fetchone()
            if row:
                cursor.execute("UPDATE other_proxies SET is_active = 1 WHERE proxy_id = ?", (row[0],))
            else:
                cursor.execute(
                    "INSERT INTO other_proxies (ip_address, port, token, discovery_method, is_active) "
                    "VALUES (?, ?, ?, 'fixed', 1)",
                    (ip, port, "pending_handshake"),
                )
        conn.commit()


def _clean_self_from_proxies(db, sys_config):
    _sync_fixed_proxies(db, sys_config)


def _discover_proxies(db, sys_config):
    _sync_fixed_proxies(db, sys_config)


def start(db, sys_config):
    t = threading.Thread(target=loop_task, args=(db, sys_config), daemon=True)
    t.start()
    return t


def normalize_synced_ttl(record, default_ttl=120):
    """同期レコードのTTLを安全な範囲に正規化する（残りTTLを水増しせず引き継ぎ、複数プロキシ間のピンポン無限延命を防ぐ）"""
    raw_ttl = record.get("ttl")
    if not isinstance(raw_ttl, int) or raw_ttl <= 0:
        return default_ttl
    return min(raw_ttl, default_ttl)


def replacement_allowed(status, body_complete, records, rows_valid, max_records):
    return (
        status == 200
        and body_complete is True
        and isinstance(records, list)
        and len(records) <= max_records
        and rows_valid is True
    )


def _http_post_json(url, payload_bytes, headers, is_pico, tick_cb=None, udp_tick=None):
    if sys.platform == "rp2":
        import api_server
        import pico_http

        result = pico_http.exchange(url, headers, payload_bytes, api_server.MAX_BODY_BYTES, tick_cb, udp_tick=udp_tick)
        if not isinstance(result, dict) or result.get("status") != "success":
            raise ValueError("Unconfirmed sync write")
    elif is_pico:
        import urequests

        res = None
        try:
            res = urequests.post(url, data=payload_bytes, headers=headers, timeout=5)
            status_code = getattr(res, "status_code", None)
            if not isinstance(status_code, int) or status_code < 200 or status_code >= 300:
                raise RuntimeError(f"HTTP {status_code}")
        finally:
            if res:
                res.close()
    else:
        import urllib.request

        req = urllib.request.Request(url, data=payload_bytes, method="POST")
        for k, v in headers.items():
            req.add_header(k, v)
        req.add_header("Content-Length", str(len(payload_bytes)))
        with urllib.request.urlopen(req, timeout=5) as resp:
            status_code = getattr(resp, "status", 200)
            if status_code < 200 or status_code >= 300:
                raise RuntimeError(f"HTTP {status_code}")


def _sync_to_others(db, sys_config, tick_cb=None, udp_tick=None):
    import api_server

    my_node_id = _get_node_id(sys_config)
    my_port = get_int_cfg(sys_config, "system", "port", env_key="MDNS_PORT", fallback=53080, min_val=1, max_val=65535)
    my_ips = set(mdns_server._get_my_lan_ips(sys_config)) | {"127.0.0.1", "127.0.1.1"}

    is_pico = sys.platform == "rp2"
    if not is_pico:
        try:
            import urequests as _ur  # noqa: F401

            is_pico = True
        except ImportError:
            pass

    with db.connection() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT hostname, ip_address, record_type, ttl FROM self_records WHERE ttl > 0")
        records = []
        seen_keys = set()
        for host, ip, rtype, ttl_val in cursor.fetchall():
            if is_valid_lan_ipv4(ip):
                records.append(
                    {"hostname": host, "ip_address": ip, "record_type": rtype, "ttl": ttl_val, "source_type": "self"}
                )
                seen_keys.add((host, ip))

        cursor.execute("SELECT proxy_id, node_id, ip_address, port, is_active FROM other_proxies")
        all_proxies = cursor.fetchall()
        valid_proxy_ids = {pid for pid, nid, _ip, _pt, _act in all_proxies if nid is None or nid != my_node_id}
        if udp_tick is not None:
            udp_tick()

        cursor.execute(
            "SELECT source_proxy_id, hostname, ip_address, record_type, ttl FROM other_records WHERE ttl > 0"
        )
        for spid, host, ip, rtype, ttl_val in cursor.fetchall():
            if spid in valid_proxy_ids and is_valid_lan_ipv4(ip) and (host, ip) not in seen_keys:
                records.append(
                    {"hostname": host, "ip_address": ip, "record_type": rtype, "ttl": ttl_val, "source_type": "other"}
                )
                seen_keys.add((host, ip))

        # 動的探索対象ホスト（固定IP未指定）のみを共有対象とする
        cursor.execute("SELECT hostname, ip_address FROM static_hosts")
        static_hosts = [
            {"hostname": row[0]} for row in cursor.fetchall() if row[0] and (not row[1] or not str(row[1]).strip())
        ]

        proxies = [
            (nid, pip, pport)
            for _pid, nid, pip, pport, act in all_proxies
            if bool(act) and pip not in my_ips and (not nid or nid != my_node_id)
        ]

    if not proxies:
        return

    if tick_cb is not None:
        try:
            tick_cb()
        except Exception:
            pass

    token = api_server.build_auth_token(sys_config, my_node_id)
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Token {token}",
        "X-Sender-Node-ID": my_node_id,
        "X-Sender-Port": str(my_port),
    }

    data_records = json.dumps({"records": records}).encode("utf-8") if records else None
    hosts_sig = tuple(sorted(h["hostname"] for h in static_hosts)) if static_hosts else ()
    data_hosts = None
    if tick_cb is not None:
        try:
            tick_cb()
        except Exception:
            pass

    for dest_node_id, proxy_ip, port in proxies:
        if dest_node_id == my_node_id:
            continue
        if ":" in proxy_ip:
            actual_ip, port_str = proxy_ip.split(":", 1)
            try:
                actual_port = int(port_str)
            except ValueError:
                actual_port = 53080
        else:
            actual_ip, actual_port = proxy_ip, (int(port) if port else 53080)

        if not is_valid_lan_ipv4(actual_ip) or actual_ip in my_ips:
            continue

        if data_records:
            url = f"http://{actual_ip}:{actual_port}/api/other-records"
            try:
                if udp_tick is not None:
                    _http_post_json(url, data_records, headers, is_pico, tick_cb, udp_tick=udp_tick)
                else:
                    _http_post_json(url, data_records, headers, is_pico, tick_cb)
            except Exception as e:
                logger.error(f"[_sync_to_others] Failed to sync records with {actual_ip}:{actual_port}: {e}")
            if tick_cb is not None:
                try:
                    tick_cb()
                except Exception:
                    pass

        endpoint_key = (actual_ip, actual_port)
        if hosts_sig and should_sync_static_hosts(endpoint_key, hosts_sig):
            if data_hosts is None:
                data_hosts = json.dumps({"hosts": static_hosts}).encode("utf-8")
            url = f"http://{actual_ip}:{actual_port}/api/static-hosts"
            try:
                if udp_tick is not None:
                    _http_post_json(url, data_hosts, headers, is_pico, tick_cb, udp_tick=udp_tick)
                else:
                    _http_post_json(url, data_hosts, headers, is_pico, tick_cb)
                _STATIC_HOSTS_SYNC_STATE[endpoint_key] = (hosts_sig, 0)
            except Exception as e:
                logger.error(f"[_sync_to_others] Failed to sync static_hosts with {actual_ip}:{actual_port}: {e}")
            if tick_cb is not None:
                try:
                    tick_cb()
                except Exception:
                    pass


def _get_my_ips_with_masks(sys_config=None):
    res = []
    if sys.platform == "rp2":
        try:
            import network

            wlan = network.WLAN(network.STA_IF)
            if wlan.isconnected():
                ifconfig = wlan.ifconfig()
                if is_valid_lan_ipv4(ifconfig[0]):
                    res.append((ifconfig[0], ifconfig[1]))
        except Exception:
            pass
        return res

    if sys.platform != "win32":
        try:
            import subprocess

            out = subprocess.check_output(
                ["ip", "-o", "-4", "addr", "show", "up"], stderr=subprocess.DEVNULL, timeout=2
            ).decode("utf-8", "ignore")
            for line in out.splitlines():
                parts = line.split()
                if "inet" in parts:
                    ip_cidr = parts[parts.index("inet") + 1]
                    if "/" in ip_cidr:
                        ip, cidr = ip_cidr.split("/", 1)
                        if is_valid_lan_ipv4(ip):
                            cidr_num = int(cidr)
                            mask_int = (0xFFFFFFFF << (32 - cidr_num)) & 0xFFFFFFFF if cidr_num > 0 else 0
                            mask = (
                                f"{(mask_int >> 24) & 0xFF}.{(mask_int >> 16) & 0xFF}."
                                f"{(mask_int >> 8) & 0xFF}.{mask_int & 0xFF}"
                            )
                            res.append((ip, mask))
        except Exception:
            pass

    if not res:
        for ip in mdns_server._get_my_lan_ips(sys_config):
            res.append((ip, "255.255.255.0"))
    return res


def is_in_my_subnet(target_ip, my_ips_with_masks):
    if not target_ip or target_ip.startswith("127.") or target_ip == "::1":
        return True
    try:
        t_parts = [int(p) for p in target_ip.split(".")]
        if len(t_parts) != 4:
            return False
        target_int = (t_parts[0] << 24) + (t_parts[1] << 16) + (t_parts[2] << 8) + t_parts[3]
    except Exception:
        return False

    for my_ip, mask in my_ips_with_masks:
        try:
            m_parts = [int(p) for p in my_ip.split(".")]
            k_parts = [int(p) for p in mask.split(".")]
            my_int = (m_parts[0] << 24) + (m_parts[1] << 16) + (m_parts[2] << 8) + m_parts[3]
            mask_int = (k_parts[0] << 24) + (k_parts[1] << 16) + (k_parts[2] << 8) + k_parts[3]
            if (target_int & mask_int) == (my_int & mask_int):
                return True
        except Exception:
            continue
    return False


def _merge_records(db, sys_config=None, udp_tick=None):
    my_ips_with_masks = _get_my_ips_with_masks(sys_config)

    with db.connection() as conn:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT hostname, ip_address, record_type, ttl, resolution_method, updated_at, record_id "
            "FROM self_records WHERE ttl > 0"
        )
        self_rows = cursor.fetchall()
        if udp_tick is not None:
            udp_tick()

        cursor.execute(
            "SELECT hostname, ip_address, record_type, ttl, received_at, record_id FROM other_records WHERE ttl > 0"
        )
        other_rows = cursor.fetchall()
        if udp_tick is not None:
            udp_tick()

        # 1ホストにつき最優先の1件だけを保持。同順位は登録日時、ID の降順で選ぶ。
        best = {}

        def consider(host, ip, rtype, ttl, local, record_id, timestamp, priority):
            key = (-priority, timestamp or "", record_id or 0)
            previous = best.get(host)
            if previous is None or key > previous[0]:
                best[host] = (key, (host, ip, rtype, ttl, "self" if local else "other", record_id or 0))

        for index, row in enumerate(self_rows):
            if udp_tick is not None and index % 4 == 3:
                udp_tick()
            hostname, ip, record_type, ttl, resolution_method, updated_at, record_id = row
            if not is_valid_lan_ipv4(ip):
                continue
            norm_host = normalize_hostname(hostname, sys_config) or hostname
            is_self = resolution_method in ("static", "self_ip") or is_in_my_subnet(ip, my_ips_with_masks)
            if resolution_method == "static":
                priority = 1
            elif is_self:
                priority = 2
            else:
                priority = 3
            consider(norm_host, ip, record_type, ttl, is_self, record_id, updated_at, priority)
        del self_rows

        for index, row in enumerate(other_rows):
            if udp_tick is not None and index % 4 == 3:
                udp_tick()
            hostname, ip, record_type, ttl, received_at, record_id = row
            if not is_valid_lan_ipv4(ip):
                continue
            norm_host = normalize_hostname(hostname, sys_config) or hostname
            # #29: 同一サブネットなら self と表示するが、直接解決より低い優先度を維持。
            is_self = is_in_my_subnet(ip, my_ips_with_masks)
            consider(norm_host, ip, record_type, ttl, is_self, record_id, received_at, 3)
        del other_rows

        if udp_tick is not None:
            udp_tick()
        cursor.execute("DELETE FROM merged_records")
        cursor.executemany(
            "INSERT INTO merged_records (hostname, ip_address, record_type, ttl, source_type, source_record_id) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (row for _, row in best.values()),
        )
        conn.commit()


# 旧 _merge_records は上段の統合実装へ移行済み


def _pull_from_others(db, sys_config, tick_cb=None, udp_tick=None):
    import api_server

    raw_list = get_cfg_non_empty(
        sys_config, "network", "external_proxies", env_key="MDNS_EXTERNAL_PROXIES", fallback=""
    )
    if not raw_list:
        return

    my_node_id = _get_node_id(sys_config)
    my_port = get_int_cfg(sys_config, "system", "port", env_key="MDNS_PORT", fallback=53080, min_val=1, max_val=65535)
    default_ttl = get_int_cfg(sys_config, "system", "ttl", env_key="MDNS_TTL", fallback=120, min_val=10, max_val=86400)
    my_ips = set(mdns_server._get_my_lan_ips(sys_config)) | {"127.0.0.1", "127.0.1.1"}
    my_host = mdns_server.get_my_canonical_hostname(sys_config)
    token = api_server.build_auth_token(sys_config, my_node_id)
    headers = {
        "Authorization": f"Token {token}",
        "X-Sender-Node-ID": my_node_id,
        "X-Sender-Port": str(my_port),
    }

    is_pico = sys.platform == "rp2"
    if not is_pico:
        try:
            import urequests as _ur

            is_pico = True
        except ImportError:
            import urllib.request

    for proxy in raw_list.split(","):
        proxy = proxy.strip()
        if not proxy:
            continue
        if ":" in proxy:
            ip, port_str = proxy.split(":", 1)
            try:
                port = int(port_str)
            except ValueError:
                port = 53080
        else:
            ip, port = proxy, 53080
        ip = ip.strip()
        if not is_valid_lan_ipv4(ip) or ip in my_ips:
            continue

        url = f"http://{ip}:{port}/api/merged-records"
        if tick_cb is not None:
            try:
                tick_cb()
            except Exception:
                pass
        try:
            records = None
            status_code = None
            body_complete = False
            if sys.platform == "rp2":
                import pico_http

                records = pico_http.exchange(url, headers, None, api_server.MAX_BODY_BYTES, tick_cb, udp_tick=udp_tick)
                status_code = 200
                body_complete = True
            elif is_pico:
                res = None
                try:
                    res = _ur.get(url, headers=headers, timeout=5)
                    status_code = getattr(res, "status_code", None)
                    if status_code == 200:
                        res_headers = getattr(res, "headers", None) or {}
                        raw_cl = None
                        if isinstance(res_headers, dict):
                            for hk, hv in res_headers.items():
                                if str(hk).lower() == "content-length":
                                    raw_cl = hv
                                    break
                        cl_val = None
                        size_ok = True
                        if raw_cl is not None:
                            try:
                                cl_val = int(raw_cl)
                                if cl_val < 0 or cl_val > api_server.MAX_BODY_BYTES:
                                    size_ok = False
                            except (TypeError, ValueError):
                                size_ok = False

                        if size_ok:
                            raw_stream = getattr(res, "raw", None)
                            if raw_stream is not None and hasattr(raw_stream, "read"):
                                # MicroPython の socket.read(n) は引数長の一括確保を行うため小チャンクで段階読取する
                                chunks = []
                                total_bytes = 0
                                oversized = False
                                truncated = False
                                if cl_val is not None:
                                    remaining = cl_val
                                    while remaining > 0:
                                        chunk = raw_stream.read(min(1024, remaining))
                                        if not chunk:
                                            truncated = True
                                            break
                                        chunks.append(chunk)
                                        total_bytes += len(chunk)
                                        remaining -= len(chunk)
                                else:
                                    while True:
                                        chunk = raw_stream.read(1024)
                                        if not chunk:
                                            break
                                        total_bytes += len(chunk)
                                        if total_bytes > api_server.MAX_BODY_BYTES:
                                            oversized = True
                                            break
                                        chunks.append(chunk)
                                if not oversized and not truncated:
                                    raw_body = b"".join(chunks)
                                    del chunks
                                    records = json.loads(raw_body.decode("utf-8"))
                                    del raw_body
                                    body_complete = True
                                else:
                                    del chunks
                            else:
                                text_data = res.text
                                if isinstance(text_data, str) and len(text_data) <= api_server.MAX_BODY_BYTES:
                                    records = json.loads(text_data)
                                    body_complete = True
                                del text_data
                finally:
                    if res:
                        res.close()
            else:
                req = urllib.request.Request(url, method="GET")
                for hk, hv in headers.items():
                    req.add_header(hk, hv)
                with urllib.request.urlopen(req, timeout=5) as response:
                    status_code = getattr(response, "status", None)
                    if status_code == 200:
                        raw_body = response.read(api_server.MAX_BODY_BYTES + 1)
                        if len(raw_body) <= api_server.MAX_BODY_BYTES:
                            records = json.loads(raw_body.decode("utf-8"))
                            body_complete = True

            if tick_cb is not None:
                try:
                    tick_cb()
                except Exception:
                    pass

            if (
                status_code != 200
                or not body_complete
                or not isinstance(records, list)
                or len(records) > api_server.MAX_RECORDS_PER_REQUEST
            ):
                logger.warning(
                    f"[_pull_from_others] Rejected response from {ip}:{port} "
                    f"(status={status_code}, complete={body_complete})"
                )
                continue

            # 不正要素が1件でも混入した応答は部分反映せず全体拒否（fail-closed）とし、既存レコードを保護する
            validated = []
            rows_valid = True
            invalid_reason = None
            for index, r in enumerate(records):
                if udp_tick is not None and index % 4 == 3:
                    udp_tick()
                if not isinstance(r, dict):
                    rows_valid = False
                    invalid_reason = "non-object row"
                    break
                nh = normalize_hostname(r.get("hostname"), sys_config)
                rip = r.get("ip_address")
                if not nh or not is_valid_lan_ipv4(rip):
                    rows_valid = False
                    invalid_reason = "invalid hostname or ip"
                    break
                cip = rip.strip()
                if nh == my_host or cip in my_ips:
                    continue
                rt = r.get("record_type", "A")
                if rt not in ("A", "AAAA"):
                    rt = "A"
                tv = normalize_synced_ttl(r, default_ttl=default_ttl)
                validated.append((nh, cip, rt, tv))

            if not replacement_allowed(
                status_code, body_complete, records, rows_valid, api_server.MAX_RECORDS_PER_REQUEST
            ):
                logger.warning(
                    f"[_pull_from_others] Invalid record payload ({invalid_reason}); keeping existing records"
                )
                continue

            if udp_tick is not None:
                udp_tick()
            with db.connection() as conn:
                cursor = conn.cursor()
                cursor.execute("SELECT proxy_id FROM other_proxies WHERE ip_address = ? AND port = ?", (ip, port))
                row = cursor.fetchone()
                if row:
                    proxy_id = row[0]
                    cursor.execute(
                        "UPDATE other_proxies SET last_seen = CURRENT_TIMESTAMP, is_active = 1 WHERE proxy_id = ?",
                        (proxy_id,),
                    )
                else:
                    cursor.execute(
                        "INSERT INTO other_proxies (ip_address, port, token, discovery_method, is_active) "
                        "VALUES (?, ?, ?, 'fixed', 1)",
                        (ip, port, "pending_handshake"),
                    )
                    proxy_id = cursor.lastrowid

                cursor.execute("DELETE FROM other_records WHERE source_proxy_id = ?", (proxy_id,))
                cursor.executemany(
                    "INSERT INTO other_records (source_proxy_id, hostname, ip_address, record_type, ttl) "
                    "VALUES (?, ?, ?, ?, ?)",
                    ((proxy_id, nh, cip, rt, tv) for nh, cip, rt, tv in validated),
                )
                conn.commit()
                logger.info(f"[_pull_from_others] Pulled {len(validated)} records from {ip}:{port}")
        except Exception as e:
            logger.error(f"[_pull_from_others] Failed to pull records from {ip}:{port}: {e}")


def _cleanup_records(db, interval):
    try:
        dec_val = int(interval)
    except (TypeError, ValueError):
        return
    if dec_val <= 0:
        return
    with db.connection() as conn:
        cursor = conn.cursor()
        cursor.execute("UPDATE self_records SET ttl = ttl - ?", (dec_val,))
        cursor.execute("DELETE FROM self_records WHERE ttl <= 0")
        deleted_self = cursor.rowcount

        cursor.execute("UPDATE other_records SET ttl = ttl - ?", (dec_val,))
        cursor.execute("DELETE FROM other_records WHERE ttl <= 0")
        deleted_other = cursor.rowcount
        conn.commit()

        total_deleted = deleted_self + deleted_other
        if total_deleted > 0:
            logger.info(f"[Scheduler] Removed {total_deleted} expired records during cleanup")
