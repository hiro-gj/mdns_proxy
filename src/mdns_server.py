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

R_ANSWERED = 1
R_IGNORED = 2
R_NOT_FOUND = 3
R_SUPPRESSED = 4
R_SEND_FAIL = 5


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
    fb = get_cfg_non_empty(
        sys_config, "system", "default_hostname", env_key="MDNS_DEFAULT_HOSTNAME", fallback="mdns-proxy"
    )
    return normalize_hostname(fb, sys_config) or "mdns-proxy"


def build_query_context(sys_config=None, lan_ips=None):
    """クエリ応答ホットパス向けに (domain, my_host, my_lan_ips, default_ttl) を構築する"""
    domain = get_mdns_domain(sys_config)
    my_host = get_my_canonical_hostname(sys_config)
    ips = tuple(lan_ips) if lan_ips is not None else tuple(_get_my_lan_ips(sys_config))
    default_ttl = get_int_cfg(sys_config, "system", "ttl", env_key="MDNS_TTL", fallback=120, min_val=10)
    return domain, my_host, ips, default_ttl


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
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
        except AttributeError:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    except OSError as exc:
        logger.error(f"[mDNS Server] Socket unavailable: {exc}")
        return None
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
            # 空文字では sendto が EINVAL、グループ限定ではユニキャストが届かない。
            sock.bind(("0.0.0.0", MDNS_PORT))
        else:
            sock.bind(("", MDNS_PORT))
    except OSError as e:
        if sys.platform == "rp2":
            # Pico W では一時ポートへのフォールバックを正常扱いせず None を返し、次周期の再生成対象にする
            logger.error(f"[mDNS Server] Port 5353 bind failed on rp2 ({e})")
            try:
                sock.close()
            except Exception:
                pass
            return None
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
    sock = None
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("0.0.0.0" if sys.platform == "rp2" else "", LLMNR_PORT))

        ipproto_ip = getattr(socket, "IPPROTO_IP", 0)
        ip_add_membership = getattr(socket, "IP_ADD_MEMBERSHIP", 1024)
        m_if_ip = primary_ip if primary_ip else "0.0.0.0"
        sock.setsockopt(ipproto_ip, ip_add_membership, _inet_aton_bytes(LLMNR_ADDR) + _inet_aton_bytes(m_if_ip))
        logger.info(f"[LLMNR Server] Listening on UDP 5355 joined {LLMNR_ADDR} ({m_if_ip})...")
        return sock
    except Exception as e:
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass
        logger.error(f"[LLMNR Server] Init fail: {e}")
        return None


def _lookup_record(db, norm_host, domain):
    if db is None or not norm_host:
        return None
    fqdn = f"{norm_host}.{domain}"
    with db.connection() as conn:
        cursor = conn.cursor()
        # MicroPython互換sqlite3でOR/AND混在を避けるため、record_type='A'の絞り込みはPython側で行う
        cursor.execute(
            "SELECT ip_address, ttl, source_type, record_type FROM merged_records WHERE hostname = ? OR hostname = ?",
            (norm_host, fqdn),
        )
        rows = cursor.fetchall()
        for row in rows:
            if row[3] == "A" and type(row[1]) is int and 0 < row[1] <= 0xFFFFFFFF and _is_valid_lan_ipv4(row[0]):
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


def parse_llmnr_query(data, sys_config=None, domain=None):
    """RFC 4795 の標準単一質問 LLMNR クエリを厳密に解析する（圧縮参照・不正ラベル・途中切れを拒否）"""
    if not 19 <= len(data) <= 271:
        return None
    tx_id, flags, qd, an, ns, ar = struct.unpack("!6H", data[:12])
    # QR、OPCODE、C（競合通知）および非標準カウントを拒否
    if (flags & 0xFC00) or (qd, an, ns, ar) != (1, 0, 0, 0):
        return None

    pos = 12
    labels = []
    while pos < len(data) - 4:
        size = data[pos]
        pos += 1
        if size == 0:
            break
        if size > 63 or pos + size > len(data) - 5:
            return None
        raw = data[pos : pos + size]
        if any(not (48 <= c <= 57 or 65 <= c <= 90 or 97 <= c <= 122 or c == 45) for c in raw):
            return None
        labels.append(raw.decode("utf-8"))
        pos += size

    if not labels or pos + 4 != len(data) or data[pos - 1] != 0:
        return None

    qtype, qclass = struct.unpack("!HH", data[pos:])
    if qclass != 1 or qtype not in (1, 28, 255):
        return None

    name = ".".join(labels).lower()
    dom = domain if domain is not None else get_mdns_domain(sys_config)
    base = normalize_hostname(name, sys_config, domain=dom)
    if not base or "." in base:
        return None
    if name not in (base, f"{base}.{dom}"):
        return None
    return tx_id, name, base, qtype, data[12:pos]


def handle_query_llmnr(db, sock, data, addr, sys_config=None, local_ctx=None):
    try:
        ctx_domain = local_ctx[0] if local_ctx is not None else None
        parsed = parse_llmnr_query(data, sys_config, domain=ctx_domain)
        if parsed is None:
            return R_IGNORED
        tx_id, queried_hostname, norm_host, qtype, wire_name = parsed

        # IPv4専用プロキシとして A(1) / ANY(255) のみ応答候補とし、AAAA(28) 等への誤った A レコード応答を防止
        if qtype not in (1, 255):
            return R_IGNORED

        if is_service_discovery_query(queried_hostname):
            return R_IGNORED

        if local_ctx is not None:
            domain, my_host, my_lan_ips, default_ttl = local_ctx
        else:
            domain = get_mdns_domain(sys_config)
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

        if not ip or not _is_valid_lan_ipv4(ip):
            return R_NOT_FOUND

        ip_bytes = bytes([int(p) for p in ip.split(".")])
        if ip != ".".join(str(b) for b in ip_bytes):
            return R_NOT_FOUND
        header = struct.pack("!HHHHHH", tx_id, 0x8000, 1, 1, 0, 0)
        question = wire_name + struct.pack("!HH", qtype, 1)

        ans_name_parts = queried_hostname.strip(".").split(".")
        if len(ans_name_parts) == 1 or ans_name_parts[-1].lower() != domain:
            ans_name_parts.append(domain)

        ans_name_bytes = b"".join(bytes([len(p)]) + p.encode("utf-8") for p in ans_name_parts) + b"\x00"
        safe_ttl = ttl if type(ttl) is int and 0 < ttl <= 0xFFFFFFFF else 30
        answer = ans_name_bytes + struct.pack("!HHLH4s", 1, 1, safe_ttl, 4, ip_bytes)
    except Exception as e:
        logger.error(f"[LLMNR Server] Error: {e}")
        return R_IGNORED

    try:
        sock.sendto(header + question + answer, addr)
        if sys.platform != "rp2":
            logger.debug("[LLMNR Server] Sent A response")
        return R_ANSWERED
    except Exception as e:
        logger.error(f"[LLMNR Server] Error: {e}")
        return R_SEND_FAIL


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


def _parse_mdns_question(data):
    # 最初の質問名には前方に参照可能な名前がない。部分名・圧縮参照は採用しない。
    if len(data) < 19 or data[2] & 0xF8 or not (data[4] or data[5]):
        return None
    offset = 12
    labels = []
    while offset < len(data) - 4 and offset < 12 + 255:
        length = data[offset]
        offset += 1
        if length == 0:
            qtype, qclass = struct.unpack("!HH", data[offset : offset + 4])
            if not labels or qtype not in (1, 255) or qclass not in (1, 0x8001):
                return None
            return ".".join(labels), qtype
        if length > 63 or offset + length > len(data) - 5 or data[offset] == 95:
            return None
        label = data[offset : offset + length]
        if any(not (48 <= c <= 57 or 65 <= c <= 90 or 97 <= c <= 122 or c == 45) for c in label):
            return None
        labels.append(label.decode("utf-8"))
        offset += length
    return None


def _handle_query(db, sock, data, addr, sys_config=None, local_ctx=None):
    parsed = _parse_mdns_question(data)
    if parsed is None:
        return R_IGNORED
    queried_hostname, qtype = parsed

    if local_ctx is not None:
        domain, my_host, my_lan_ips, default_ttl = local_ctx
    else:
        domain = get_mdns_domain(sys_config)
        my_host = None
        my_lan_ips = None
        default_ttl = None
    norm_host = normalize_hostname(queried_hostname, sys_config, domain=domain)
    if not norm_host:
        return R_IGNORED

    q_clean = queried_hostname.strip().rstrip(".").lower()
    if q_clean != norm_host and q_clean != f"{norm_host}.{domain}":
        return R_IGNORED

    is_loop = addr[0].startswith("127.") or addr[0] == "::1"
    if my_lan_ips is None:
        my_lan_ips = _get_my_lan_ips(sys_config)
        my_host = get_my_canonical_hostname(sys_config)
    is_query_for_me = norm_host == my_host
    is_from_self_ip = is_loop or (addr[0] in my_lan_ips)
    nscount = (data[8] << 8) | data[9]

    # RFC 6762 Probe クエリ(nscount>0)や自ノードポート5353からの自己問い合わせには応答しない
    if nscount > 0 or (is_from_self_ip and is_query_for_me and addr[1] == MDNS_PORT):
        return R_SUPPRESSED

    if default_ttl is None:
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
        return R_NOT_FOUND

    # 同一セグメントの実機と重複応答しない。
    if not is_query_for_me and source_type == "self" and method == "pure_mdns" and not is_from_self_ip:
        return R_SUPPRESSED

    include_question = addr[1] != MDNS_PORT
    response = _build_response(data[:2], queried_hostname, ip, ttl, qtype, include_question)
    if not response:
        return R_IGNORED

    try:
        sock.sendto(response, addr)
        if not is_from_self_ip:
            try:
                sock.sendto(response, (MDNS_ADDR, MDNS_PORT))
            except Exception as me:
                logger.warning(f"[mDNS Server] Failed to send multicast: {me}")
        if sys.platform != "rp2":
            logger.debug("[mDNS Server] Sent A response")
        return R_ANSWERED
    except Exception as e:
        logger.error(f"[mDNS Server] Failed to send response: {e}")
        return R_SEND_FAIL


def _build_response(tx_id, hostname, ip, ttl, qtype, include_question):
    try:
        if qtype not in (1, 255) or not _is_valid_lan_ipv4(ip):
            return None
        if type(ttl) is not int or not 0 < ttl <= 0xFFFFFFFF:
            return None
        header = tx_id + struct.pack("!5H", 0x8400, int(include_question), 1, 0, 0)
        qname = b"".join(bytes([len(p)]) + p.encode("utf-8") for p in hostname.split(".")) + b"\x00"
        question = qname + struct.pack("!HH", qtype, 1) if include_question else b""
        owner = b"\xc0\x0c" if include_question else qname
        # 共有 A のみ。キャッシュフラッシュや疑似 AAAA を生成しない。
        return header + question + owner + struct.pack("!HHLH4s", 1, 1, ttl, 4, _inet_aton_bytes(ip))
    except Exception as e:
        logger.error(f"[mDNS Server] Failed to build response: {e}")
        return None
