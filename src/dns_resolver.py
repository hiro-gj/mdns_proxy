import ipaddress
import os
import socket
import struct
import subprocess
import sys
import time

from config import get_int_cfg, get_mdns_domain, is_valid_lan_ipv4, normalize_hostname
from logger_config import logger
import mdns_server

try:
    import urandom as _rand
except ImportError:
    import random as _rand


def _mono_ms():
    if hasattr(time, "ticks_ms"):
        return time.ticks_ms()
    return int(time.monotonic() * 1000)


def _elapsed_ms(start_ms):
    if hasattr(time, "ticks_diff"):
        return time.ticks_diff(time.ticks_ms(), start_ms)
    return int(time.monotonic() * 1000) - start_ms


def is_loopback(ip_str):
    try:
        return ipaddress.ip_address(ip_str).is_loopback
    except ValueError:
        return False


def _parse_dns_name(data, offset):
    """DNS名前圧縮ポインタおよび破損パケット無限ループ防止に対応した名前パーサ"""
    parts = []
    init_offset = offset
    hopped = False
    visited = set()
    while offset < len(data):
        if offset in visited or len(visited) > 128:
            break
        visited.add(offset)
        length = data[offset]
        if (length & 0xC0) == 0xC0:
            if offset + 1 >= len(data):
                break
            pointer = struct.unpack("!H", data[offset : offset + 2])[0] & 0x3FFF
            if not hopped:
                init_offset = offset + 2
                hopped = True
            offset = pointer
        elif length == 0:
            offset += 1
            break
        else:
            offset += 1
            if offset + length > len(data):
                break
            parts.append(data[offset : offset + length].decode("utf-8", "ignore"))
            offset += length
    if not hopped:
        init_offset = offset
    return ".".join(parts), init_offset


def _send_queries_for_targets(sock, qnames, qclass=0x8001, tick_cb=None):
    for idx, qname in enumerate(qnames):
        if tick_cb is not None and idx > 0 and idx % 2 == 0:
            try:
                tick_cb()
            except Exception:
                pass
        tx_id = _rand.randint(0, 65535)
        qbytes = b"".join(bytes([len(p)]) + p.encode("utf-8") for p in qname.split(".")) + b"\x00"
        pkt = struct.pack("!HHHHHH", tx_id, 0, 1, 0, 0, 0) + qbytes + struct.pack("!HH", 1, qclass)
        try:
            sock.sendto(pkt, (mdns_server.MDNS_ADDR, mdns_server.MDNS_PORT))
        except Exception as e:
            logger.debug(f"[DNS Resolver] sendto failed for {qname}: {e}")
    if tick_cb is not None and qnames:
        try:
            tick_cb()
        except Exception:
            pass


def _batch_mdns_query(base_hostnames, ignore_ips, sys_config=None, timeout_sec=2.0, tick_cb=None):
    """全対象ホストへ一括mDNSクエリを送出し、単一タイムアウト窓で (ip, method) マップを収集する"""
    domain = get_mdns_domain(sys_config)
    primary_wanted = {f"{h}.{domain}".lower(): h for h in base_hostnames if h}
    alias_wanted = {}
    for h in base_hostnames:
        if h:
            for sfx in ("-2", "-3"):
                alias_wanted[f"{h}{sfx}.{domain}".lower()] = h

    found = {}
    if not primary_wanted:
        return found

    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.settimeout(0.015 if sys.platform == "rp2" else 0.15)
    try:
        sock.bind(("0.0.0.0" if sys.platform == "rp2" else "", 0))
        ipproto_ip = getattr(socket, "IPPROTO_IP", 0)
        try:
            ip_mcast_loop = getattr(socket, "IP_MULTICAST_LOOP", 11)
            sock.setsockopt(ipproto_ip, ip_mcast_loop, 0)
        except Exception:
            pass
        try:
            lan_ips = mdns_server._get_my_lan_ips(sys_config)
            if lan_ips:
                ip_mcast_if = getattr(socket, "IP_MULTICAST_IF", 9)
                sock.setsockopt(ipproto_ip, ip_mcast_if, mdns_server._inet_aton_bytes(lan_ips[0]))
        except Exception:
            pass

        _send_queries_for_targets(sock, list(primary_wanted.keys()), qclass=0x8001, tick_cb=tick_cb)
        resent = False
        start_ms = _mono_ms()
        timeout_ms = int(timeout_sec * 1000)
        resend_ms = int(min(0.7, timeout_sec * 0.4) * 1000)

        while _elapsed_ms(start_ms) < timeout_ms and len(found) < len(primary_wanted):
            if tick_cb is not None:
                try:
                    tick_cb()
                except Exception:
                    pass
            if not resent and _elapsed_ms(start_ms) >= resend_ms:
                rem_queries = []
                for qn, h in primary_wanted.items():
                    if h not in found:
                        rem_queries.append(qn)
                        rem_queries.append(f"{h}-2.{domain}".lower())
                        rem_queries.append(f"{h}-3.{domain}".lower())
                if rem_queries:
                    _send_queries_for_targets(sock, rem_queries, qclass=0x0001, tick_cb=tick_cb)
                resent = True

            try:
                data, addr = sock.recvfrom(2048)
            except OSError:
                continue

            if addr[0] in ignore_ips or len(data) < 12:
                continue

            try:
                _tx, flags, qdcount, ancount, _ns, _ar = struct.unpack("!HHHHHH", data[:12])
                if (flags & 0x8000) == 0:
                    continue
                idx = 12
                for _ in range(qdcount):
                    if idx >= len(data):
                        break
                    _, idx = _parse_dns_name(data, idx)
                    idx += 4
                for _ in range(ancount):
                    if idx >= len(data):
                        break
                    aname, idx = _parse_dns_name(data, idx)
                    if idx + 10 > len(data):
                        break
                    atype, _aclass, _attl, rdlen = struct.unpack("!HHIH", data[idx : idx + 10])
                    idx += 10
                    if idx + rdlen > len(data):
                        break
                    rdata = data[idx : idx + rdlen]
                    idx += rdlen
                    if atype == 1 and rdlen == 4:
                        key = aname.rstrip(".").lower()
                        ip_str = ".".join(str(b) for b in rdata)
                        if ip_str in ignore_ips or not is_valid_lan_ipv4(ip_str):
                            continue
                        if key in primary_wanted:
                            found[primary_wanted[key]] = (ip_str, "pure_mdns")
                        elif key in alias_wanted and alias_wanted[key] not in found:
                            found[alias_wanted[key]] = (ip_str, "pure_mdns_alias")
            except Exception as parse_err:
                logger.debug(f"[DNS Resolver] packet parse skipped from {addr}: {parse_err}")
    finally:
        sock.close()
    return found


def _fallback_resolve_host(norm_host, ignore_ips, sys_config=None, my_subnets=None, other_synced_ips=None):
    """検証済みの名前だけを OS リゾルバ / ping で短時間再照会する。"""
    if sys.platform == "rp2" or not norm_host or norm_host.startswith("-"):
        return None, None

    target = f"{norm_host}.{get_mdns_domain(sys_config)}"

    def _is_acceptable_local_ip(cand_ip):
        if not cand_ip or cand_ip in ignore_ips or not is_valid_lan_ipv4(cand_ip):
            return False
        if other_synced_ips and cand_ip in other_synced_ips:
            return False
        if my_subnets:
            import scheduler

            if not scheduler.is_in_my_subnet(cand_ip, my_subnets):
                return False
        return True

    try:
        res_ip = socket.gethostbyname(target)
        if _is_acceptable_local_ip(res_ip):
            return res_ip, "os_resolver"
    except Exception:
        pass

    try:
        import re

        if os.name == "nt":
            cmd = ["ping", "-n", "1", "-w", "1000", "-4", target]
        else:
            cmd = ["ping", "-c", "1", "-W", "1", "--", target]
        try:
            out = subprocess.check_output(cmd, stderr=subprocess.STDOUT, timeout=1.5).decode("utf-8", "ignore")
        except Exception as ex:
            raw_out = getattr(ex, "output", b"")
            out = raw_out.decode("utf-8", "ignore") if isinstance(raw_out, bytes) else str(raw_out)
        pattern = r"\[([0-9.]+)\]" if os.name == "nt" else r"\((([0-9]{1,3}\.){3}[0-9]{1,3})\)"
        m = re.search(pattern, out)
        if m:
            cand = m.group(1)
            if _is_acceptable_local_ip(cand):
                return cand, "ping"
    except Exception:
        pass

    return None, None


def resolve_all(db, sys_config, tick_cb=None, udp_tick=None):
    """static_hosts をDBロック非保持で一括名前解決し、自ノード自身のホスト名とともに self_records を更新する"""
    import scheduler

    ttl = get_int_cfg(sys_config, "system", "ttl", env_key="MDNS_TTL", fallback=120, min_val=10, max_val=86400)
    my_lan_ips = mdns_server._get_my_lan_ips(sys_config)
    ignore_ips = set(my_lan_ips) | {"127.0.0.1", "127.0.1.1", "::1"}
    my_host = mdns_server.get_my_canonical_hostname(sys_config)
    my_subnets = scheduler._get_my_ips_with_masks(sys_config)

    with db.connection() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT host_id, hostname, ip_address FROM static_hosts")
        hosts = cursor.fetchall()
        cursor.execute("SELECT hostname, ip_address FROM other_records WHERE ttl > 0")
        other_rows = cursor.fetchall()

    if tick_cb is not None:
        try:
            tick_cb()
        except Exception:
            pass

    other_ips_by_host = {}
    for oh, oip in other_rows:
        nh = normalize_hostname(oh, sys_config)
        if nh and oip:
            other_ips_by_host.setdefault(nh, set()).add(oip)

    resolved_map = {}
    if my_lan_ips and my_host:
        resolved_map[my_host] = (my_lan_ips[0], "self_ip")

    dynamic_targets = []
    configured_hosts = set()
    if my_lan_ips and my_host:
        configured_hosts.add(my_host)

    for _host_id, raw_hostname, static_ip in hosts:
        norm_host = normalize_hostname(raw_hostname, sys_config)
        if not norm_host:
            logger.warning(f"[DNS Resolver] Invalid hostname skipped: {raw_hostname!r}")
            continue
        configured_hosts.add(norm_host)
        if norm_host == my_host and my_lan_ips:
            resolved_map[norm_host] = (my_lan_ips[0], "self_ip")
            continue
        if static_ip and is_valid_lan_ipv4(static_ip):
            resolved_map[norm_host] = (static_ip.strip(), "static")
        elif norm_host not in dynamic_targets:
            dynamic_targets.append(norm_host)

    if dynamic_targets:
        batch_found = _batch_mdns_query(dynamic_targets, ignore_ips, sys_config, timeout_sec=2.0, tick_cb=tick_cb)
        for h, val in batch_found.items():
            if isinstance(val, tuple):
                resolved_map[h] = val
            else:
                resolved_map[h] = (val, "pure_mdns")

    for norm_host in dynamic_targets:
        if norm_host in resolved_map:
            continue
        synced_ips = other_ips_by_host.get(norm_host)
        if synced_ips and my_subnets and all(not scheduler.is_in_my_subnet(sip, my_subnets) for sip in synced_ips):
            continue
        ip, method = _fallback_resolve_host(
            norm_host,
            ignore_ips,
            sys_config=sys_config,
            my_subnets=my_subnets,
            other_synced_ips=synced_ips,
        )
        if ip and is_valid_lan_ipv4(ip):
            resolved_map[norm_host] = (ip, method)

    if tick_cb is not None:
        try:
            tick_cb()
        except Exception:
            pass

    with db.connection() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT hostname FROM self_records")
        existing = set(r[0] for r in cursor.fetchall())

        for idx_w, (host_key, (ip, method)) in enumerate(resolved_map.items()):
            if udp_tick is not None and idx_w > 0 and idx_w % 2 == 0:
                udp_tick()
            if host_key in existing:
                cursor.execute(
                    "UPDATE self_records SET ip_address=?, ttl=?, resolution_method=?, "
                    "updated_at=CURRENT_TIMESTAMP WHERE hostname=?",
                    (ip, ttl, method, host_key),
                )
            else:
                cursor.execute(
                    "INSERT INTO self_records (hostname, ip_address, record_type, ttl, resolution_method) "
                    "VALUES (?, ?, 'A', ?, ?)",
                    (host_key, ip, ttl, method),
                )

        # 設定から削除されたホストのみ即時削除。単発の未応答は TTL で失効させる。
        for removed_host in existing - configured_hosts:
            cursor.execute("DELETE FROM self_records WHERE hostname = ?", (removed_host,))
        conn.commit()
