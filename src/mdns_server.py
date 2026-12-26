import socket
import struct
import sys
import time

from config import (
    get_cfg_non_empty,
    get_env,
    get_int_cfg,
    get_mdns_domain,
    is_valid_lan_ipv4,
    normalize_hostname,
)
from logger_config import logger

try:
    import _thread as threading_fallback
except ImportError:
    threading_fallback = None

try:
    import threading

    HAS_THREADING = True
except ImportError:
    HAS_THREADING = False

MDNS_ADDR = "224.0.0.251"
MDNS_PORT = 5353
LLMNR_ADDR = "224.0.0.252"
LLMNR_PORT = 5355


def _is_valid_lan_ipv4(ip_str):
    return is_valid_lan_ipv4(ip_str)


def _get_my_lan_ips(sys_config=None):
    """非ループバック・非リンクローカルの有効IPv4リストを優先順（決定的順序）で返す"""
    ordered = []

    def _add(candidate):
        if _is_valid_lan_ipv4(candidate) and candidate.strip() not in ordered:
            ordered.append(candidate.strip())

    if sys.platform == "rp2":
        try:
            import network

            wlan = network.WLAN(network.STA_IF)
            if wlan.isconnected():
                _add(wlan.ifconfig()[0])
        except Exception:
            pass
        return ordered

    probe_host = get_cfg_non_empty(
        sys_config, "network", "route_probe_host", env_key="MDNS_ROUTE_PROBE_HOST", fallback="192.0.2.1"
    )
    try:
        probe_port = int(get_env("MDNS_ROUTE_PROBE_PORT", "80"))
    except ValueError:
        probe_port = 80

    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect((probe_host, probe_port))
            _add(s.getsockname()[0])
        finally:
            s.close()
    except Exception:
        pass

    if sys.platform != "win32":
        try:
            import subprocess

            out = subprocess.check_output(
                ["ip", "-o", "-4", "addr", "show", "up"], stderr=subprocess.DEVNULL, timeout=2
            ).decode("utf-8", "ignore")
            for line in out.splitlines():
                parts = line.split()
                if "inet" in parts:
                    _add(parts[parts.index("inet") + 1].split("/")[0])
        except Exception:
            pass

    try:
        host = socket.gethostname()
        _add(socket.gethostbyname(host))
        if hasattr(socket, "gethostbyname_ex"):
            for ip in socket.gethostbyname_ex(host)[2]:
                _add(ip)
    except Exception:
        pass

    return ordered


def _get_my_ips(sys_config=None):
    return _get_my_lan_ips(sys_config)


def get_my_canonical_hostname(sys_config=None):
    """自ノードの正規化ベースホスト名（ドメインサフィックスなし）を取得"""
    raw = get_cfg_non_empty(sys_config, "network", "mdns_hostname", env_key="MDNS_HOSTNAME")
    if not raw:
        raw = get_cfg_non_empty(sys_config, "network", "hostname")
    if not raw and sys.platform == "rp2":
        try:
            import network

            if hasattr(network, "hostname"):
                raw = network.hostname()
        except Exception:
            raw = None
    if not raw:
        try:
            raw = socket.gethostname()
        except Exception:
            raw = None
    norm = normalize_hostname(raw, sys_config)
    if norm:
        return norm
    fb = get_cfg_non_empty(sys_config, "system", "default_hostname", env_key="MDNS_DEFAULT_HOSTNAME", fallback="mdns-proxy")
    return normalize_hostname(fb, sys_config) or "mdns-proxy"


def is_service_discovery_query(qname):
    if not qname:
        return True
    return any(part.startswith("_") for part in qname.split("."))


def _inet_aton_bytes(ip_str):
    try:
        return socket.inet_aton(ip_str)
    except Exception:
        return bytes([int(p) for p in ip_str.split(".")])


def start_listener(db, sys_config=None):
    if sys.platform == "rp2" or not HAS_THREADING:
        if threading_fallback:
            threading_fallback.start_new_thread(_listen, (db, sys_config))
            threading_fallback.start_new_thread(listen_llmnr, (db, sys_config))
            return True
        _listen(db, sys_config)
        return True
    t = threading.Thread(target=_listen, args=(db, sys_config), daemon=True)
    t.start()
    t2 = threading.Thread(target=listen_llmnr, args=(db, sys_config), daemon=True)
    t2.start()
    return t


def _setup_socket(sys_config=None):
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
    except AttributeError:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    for opt_name in ("SO_REUSEADDR", "SO_REUSEPORT"):
        try:
            opt_val = getattr(socket, opt_name, None)
            if opt_val is not None:
                sock.setsockopt(socket.SOL_SOCKET, opt_val, 1)
        except Exception:
            pass

    lan_ips = _get_my_lan_ips(sys_config)
    primary_ip = lan_ips[0] if lan_ips else ""

    try:
        if sys.platform == "rp2":
            try:
                sock.setsockopt(socket.SOL_SOCKET, getattr(socket, "SO_REUSEPORT", 15), 1)
            except Exception:
                pass
            try:
                sock.bind((MDNS_ADDR, MDNS_PORT))
            except OSError:
                try:
                    sock.bind(("", MDNS_PORT))
                except OSError:
                    if primary_ip:
                        sock.bind((primary_ip, MDNS_PORT))
                    else:
                        raise
        else:
            sock.bind(("", MDNS_PORT))
    except OSError as e:
        logger.warning(f"[mDNS Server] Port 5353 already in use ({e}). Trying temporary port...")
        try:
            sock.bind(("", 0))
        except Exception as e2:
            logger.error(f"[mDNS Server] Temporary bind failed: {e2}")
            try:
                sock.close()
            except Exception:
                pass
            return None

    try:
        ipproto_ip = getattr(socket, "IPPROTO_IP", 0)
        ip_add_membership = getattr(socket, "IP_ADD_MEMBERSHIP", 1024)
        m_if_ip = primary_ip if primary_ip else "0.0.0.0"
        sock.setsockopt(ipproto_ip, ip_add_membership, _inet_aton_bytes(MDNS_ADDR) + _inet_aton_bytes(m_if_ip))
        logger.info(f"[mDNS Server] Joined multicast group {MDNS_ADDR} on interface {m_if_ip}")
    except Exception as e:
        logger.error(f"[mDNS Server] Failed to join multicast group: {e}")
        try:
            sock.close()
        except Exception:
            pass
        return None

    try:
        ipproto_ip = getattr(socket, "IPPROTO_IP", 0)
        sock.setsockopt(ipproto_ip, getattr(socket, "IP_MULTICAST_TTL", 10), 255)
        if primary_ip:
            sock.setsockopt(ipproto_ip, getattr(socket, "IP_MULTICAST_IF", 9), _inet_aton_bytes(primary_ip))
    except Exception:
        pass

    logger.info("[mDNS Server] Listening on UDP 5353...")
    return sock


def _listen(db, sys_config=None):
    sock = None
    bound_ips = []
    last_ip_check = 0.0
    while True:
        now = time.time()
        if sock is None or (now - last_ip_check >= 30.0):
            current_ips = _get_my_lan_ips(sys_config)
            last_ip_check = now
            if sock is None or (current_ips and current_ips != bound_ips):
                if sock is not None:
                    logger.info(f"[mDNS Server] LAN IP changed ({bound_ips} -> {current_ips}), rebinding socket...")
                    try:
                        sock.close()
                    except Exception:
                        pass
                sock = _setup_socket(sys_config)
                bound_ips = current_ips
                if sock is None:
                    time.sleep(5.0)
                    continue
                sock.settimeout(1.0)
        try:
            data, addr = sock.recvfrom(4096)
            _handle_query(db, sock, data, addr, sys_config)
        except OSError:
            continue
        except Exception as e:
            logger.error(f"[mDNS Server] Unexpected error: {e}")


def setup_socket_llmnr(sys_config=None):
    lan_ips = _get_my_lan_ips(sys_config)
    primary_ip = lan_ips[0] if lan_ips else ""
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            if sys.platform == "rp2":
                sock.bind((LLMNR_ADDR, LLMNR_PORT))
            else:
                sock.bind(("", LLMNR_PORT))
        except Exception:
            try:
                sock.bind(("", LLMNR_PORT))
            except Exception as e2:
                logger.error(f"[LLMNR Server] Could not bind to port 5355: {e2}")
                try:
                    sock.close()
                except Exception:
                    pass
                return None

        ipproto_ip = getattr(socket, "IPPROTO_IP", 0)
        ip_add_membership = getattr(socket, "IP_ADD_MEMBERSHIP", 1024)
        m_if_ip = primary_ip if primary_ip else "0.0.0.0"
        sock.setsockopt(ipproto_ip, ip_add_membership, _inet_aton_bytes(LLMNR_ADDR) + _inet_aton_bytes(m_if_ip))
        logger.info(f"[LLMNR Server] Listening on UDP 5355 joined {LLMNR_ADDR} ({m_if_ip})...")
        return sock
    except Exception as e:
        logger.error(f"[LLMNR Server] Init fail: {e}")
        return None


def _lookup_record(db, norm_host, domain):
    if db is None or not norm_host:
        return None
    fqdn = f"{norm_host}.{domain}"
    with db.connection() as conn:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT ip_address, ttl, source_type FROM merged_records WHERE hostname = ? OR hostname = ?",
            (norm_host, fqdn),
        )
        row = cursor.fetchone()
        if row and _is_valid_lan_ipv4(row[0]):
            method = None
            if row[2] == "self":
                cursor.execute(
                    "SELECT resolution_method FROM self_records WHERE hostname = ? OR hostname = ?",
                    (norm_host, fqdn),
                )
                mrow = cursor.fetchone()
                if mrow:
                    method = mrow[0]
            return row[0], row[1], row[2], method
    return None


def handle_query_llmnr(db, sock, data, addr, sys_config=None):
    try:
        if len(data) < 12:
            return
        tx_id, flags, _qd, _an, _ns, _ar = struct.unpack("!HHHHHH", data[:12])
        if flags & 0x8000:
            return

        queried_hostname = _extract_hostname(data)
        if not queried_hostname or is_service_discovery_query(queried_hostname):
            return

        domain = get_mdns_domain(sys_config)
        norm_host = normalize_hostname(queried_hostname, sys_config)
        if not norm_host:
            return

        my_host = get_my_canonical_hostname(sys_config)
        my_lan_ips = _get_my_lan_ips(sys_config)
        default_ttl = get_int_cfg(sys_config, "system", "ttl", env_key="MDNS_TTL", fallback=120, min_val=10)

        ip = None
        ttl = 30
        if norm_host == my_host and my_lan_ips:
            ip = my_lan_ips[0]
            ttl = default_ttl
        else:
            rec = _lookup_record(db, norm_host, domain)
            if rec:
                ip, ttl = rec[0], rec[1]

        if ip and _is_valid_lan_ipv4(ip):
            ip_bytes = bytes([int(p) for p in ip.split(".")])
            header = struct.pack("!HHHHHH", tx_id, 0x8000, 1, 1, 0, 0)

            offset = 12
            while offset < len(data):
                length = data[offset]
                if length == 0:
                    offset += 1
                    break
                if (length & 0xC0) == 0xC0:
                    offset += 2
                    break
                offset += 1 + length
            q_end = offset + 4
            if q_end > len(data):
                return
            question = data[12:q_end]

            ans_name_parts = queried_hostname.strip(".").split(".")
            if len(ans_name_parts) == 1 or ans_name_parts[-1].lower() != domain:
                ans_name_parts.append(domain)

            ans_name_bytes = b"".join(bytes([len(p)]) + p.encode("utf-8") for p in ans_name_parts) + b"\x00"
            safe_ttl = ttl if isinstance(ttl, int) and ttl > 0 else 30
            answer = ans_name_bytes + struct.pack("!HHLH4s", 1, 1, safe_ttl, 4, ip_bytes)

            sock.sendto(header + question + answer, addr)
            logger.info(f"[LLMNR Server] Replied {queried_hostname} -> {ip} to {addr}")
    except Exception as e:
        logger.error(f"[LLMNR Server] Error: {e}")


def listen_llmnr(db, sys_config=None):
    sock = None
    bound_ips = []
    last_ip_check = 0.0
    while True:
        now = time.time()
        if sock is None or (now - last_ip_check >= 30.0):
            current_ips = _get_my_lan_ips(sys_config)
            last_ip_check = now
            if sock is None or (current_ips and current_ips != bound_ips):
                if sock is not None:
                    try:
                        sock.close()
                    except Exception:
                        pass
                sock = setup_socket_llmnr(sys_config)
                bound_ips = current_ips
                if sock is None:
                    time.sleep(5.0)
                    continue
                sock.settimeout(1.0)
        try:
            data, addr = sock.recvfrom(1024)
            handle_query_llmnr(db, sock, data, addr, sys_config)
        except OSError:
            continue
        except Exception as e:
            logger.error(f"[LLMNR Server] Runtime Error: {e}")


def _get_query_type(query_data):
    offset = 12
    while offset < len(query_data):
        length = query_data[offset]
        if length == 0:
            offset += 1
            break
        if (length & 0xC0) == 0xC0:
            offset += 2
            break
        offset += 1 + length
    if offset + 1 < len(query_data):
        return (query_data[offset] << 8) | query_data[offset + 1]
    return 1


def _handle_query(db, sock, data, addr, sys_config=None):
    if len(data) < 12 or (data[2] & 0x80):
        return

    queried_hostname = _extract_hostname(data)
    if not queried_hostname or is_service_discovery_query(queried_hostname):
        return

    # IPv4 Aレコードプロキシとして QTYPE=A(1) または ANY(255) のみに応答し、偽AAAA(::ffff:)によるAvahi衝突リネームを防止
    qtype = _get_query_type(data)
    if qtype not in (1, 255):
        return

    domain = get_mdns_domain(sys_config)
    norm_host = normalize_hostname(queried_hostname, sys_config)
    if not norm_host:
        return

    q_clean = queried_hostname.strip().rstrip(".").lower()
    if q_clean != norm_host and q_clean != f"{norm_host}.{domain}":
        return

    is_loop = addr[0].startswith("127.") or addr[0] == "::1"
    my_lan_ips = _get_my_lan_ips(sys_config)
    my_host = get_my_canonical_hostname(sys_config)
    is_query_for_me = norm_host == my_host
    is_from_self_ip = is_loop or (addr[0] in my_lan_ips)
    nscount = (data[8] << 8) | data[9]

    # RFC 6762 Probe クエリ(nscount>0)や自ノードポート5353からの自己問い合わせには応答しない
    if nscount > 0 or (is_from_self_ip and is_query_for_me and addr[1] == MDNS_PORT):
        return

    default_ttl = get_int_cfg(sys_config, "system", "ttl", env_key="MDNS_TTL", fallback=120, min_val=10)
    ip = None
    ttl = default_ttl
    source_type = "self"
    method = "self_ip"

    if is_query_for_me:
        if my_lan_ips:
            ip = my_lan_ips[0]
    else:
        rec = _lookup_record(db, norm_host, domain)
        if rec:
            ip, ttl, source_type, method = rec

    if not ip or not _is_valid_lan_ipv4(ip):
        return

    # 同一セグメント上で既に自らmDNS応答している他実機(pure_mdns)に対し、外部からのクエリへ重複応答してAvahi衝突を起こすのを防止
    if not is_query_for_me and source_type == "self" and method == "pure_mdns" and not is_from_self_ip:
        return

    logger.info(f"[mDNS Server] Received query for: {queried_hostname} from {addr}")

    include_question = addr[1] != MDNS_PORT
    # プロキシ応答は cache-flush ビットを立てない共有レコード(is_unique=False -> 0x0001)として構築し、実機Avahiとの衝突を防ぐ
    response = _build_response(data, queried_hostname, ip, ttl, False, include_question)
    if not response:
        return

    try:
        sock.sendto(response, addr)
        if not is_from_self_ip:
            try:
                sock.sendto(response, (MDNS_ADDR, MDNS_PORT))
            except Exception as me:
                logger.warning(f"[mDNS Server] Failed to send multicast: {me}")
        logger.info(f"[mDNS Server] Replied to {addr} for {queried_hostname} -> {ip}")
    except Exception as e:
        logger.error(f"[mDNS Server] Failed to send response: {e}")


def _extract_hostname(data):
    try:
        if len(data) < 12:
            return None
        qdcount = (data[4] << 8) | data[5]
        if qdcount == 0:
            return None

        def _parse_name(offset, visited=None):
            if visited is None:
                visited = set()
            parts = []
            while offset < len(data):
                if offset in visited or len(visited) > 64:
                    return parts, offset
                visited.add(offset)
                length = data[offset]
                if length == 0:
                    return parts, offset + 1
                if (length & 0xC0) == 0xC0:
                    if offset + 1 >= len(data):
                        return parts, offset
                    pointer_offset = ((length & 0x3F) << 8) | data[offset + 1]
                    ref_parts, _ = _parse_name(pointer_offset, visited)
                    parts.extend(ref_parts)
                    return parts, offset + 2
                offset += 1
                if offset + length > len(data):
                    return parts, offset
                parts.append(data[offset : offset + length].decode("utf-8", "ignore"))
                offset += length
            return parts, offset

        parts, _ = _parse_name(12)
        if parts:
            return ".".join(parts)
    except Exception:
        pass
    return None


def _build_response(query_data, hostname, ip, ttl, is_unique=False, include_question=False):
    try:
        if not _is_valid_lan_ipv4(ip):
            return None
        if ttl is None or not isinstance(ttl, int) or ttl <= 0:
            ttl = 120

        tx_id = query_data[0:2]
        flags = (0x8400).to_bytes(2, "big")

        offset = 12
        while offset < len(query_data):
            length = query_data[offset]
            if length == 0:
                offset += 1
                break
            if (length & 0xC0) == 0xC0:
                offset += 2
                break
            offset += 1 + length

        qtype = 1
        if offset + 1 < len(query_data):
            qtype = (query_data[offset] << 8) | query_data[offset + 1]

        qdcount = 1 if include_question else 0
        counts = (
            qdcount.to_bytes(2, "big")
            + (1).to_bytes(2, "big")
            + (0).to_bytes(2, "big")
            + (0).to_bytes(2, "big")
        )
        header = tx_id + flags + counts

        name_parts = hostname.strip(".").split(".")
        qname = b"".join(bytes([len(p)]) + p.encode("utf-8") for p in name_parts if p) + b"\x00"
        question_section = (
            qname + (qtype).to_bytes(2, "big") + (1).to_bytes(2, "big") if include_question else b""
        )

        ans_name = bytes([0xC0, 0x0C]) if include_question else qname
        qclass = 0x8001 if is_unique else 0x0001
        rdata_ipv4 = bytes([int(p) for p in ip.split(".")])

        if qtype == 28:
            type_class = (28).to_bytes(2, "big") + (qclass).to_bytes(2, "big")
            rdlength = (16).to_bytes(2, "big")
            rdata = b"\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\xff\xff" + rdata_ipv4
        else:
            type_class = (1).to_bytes(2, "big") + (qclass).to_bytes(2, "big")
            rdlength = (4).to_bytes(2, "big")
            rdata = rdata_ipv4

        ttl_bytes = ttl.to_bytes(4, "big")
        answer_section = ans_name + type_class + ttl_bytes + rdlength + rdata
        return header + question_section + answer_section
    except Exception as e:
        logger.error(f"[mDNS Server] Failed to build response for hostname={hostname}, ip={ip}: {e}")
        return None
