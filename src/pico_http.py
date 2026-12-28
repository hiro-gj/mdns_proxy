"""Pico 同期専用の HTTP/1.0 クライアント。固定長の JSON 応答のみ扱う。"""

import errno
import io
import json
import select
import socket
import time

from config import is_valid_lan_ipv4

_WOULD_BLOCK = (errno.EAGAIN, getattr(errno, "EWOULDBLOCK", errno.EAGAIN))
_CONNECTING = _WOULD_BLOCK + (getattr(errno, "EINPROGRESS", 115),)
_ENOMEM = getattr(errno, "ENOMEM", 12)

_STATS = {
    "tcp_out": 0,
    "tcp_fail": 0,
    "enomem_socket": 0,
    "enomem_connect": 0,
    "enomem_send": 0,
    "enomem_recv": 0,
}


def consume_stats():
    snap = dict(_STATS)
    for k in _STATS:
        _STATS[k] = 0
    return snap


def _is_enomem(exc):
    return isinstance(exc, OSError) and bool(exc.args) and exc.args[0] == _ENOMEM


def _now():
    if hasattr(time, "ticks_ms"):
        return time.ticks_ms()
    return int(time.monotonic() * 1000)


def _remaining(start):
    elapsed = time.ticks_diff(_now(), start) if hasattr(time, "ticks_diff") else _now() - start
    if elapsed >= 5000:
        raise OSError(110)
    return 5000 - elapsed


def _wait(sock, writing, start, tick):
    readers, writers = ([], [sock]) if writing else ([sock], [])
    while True:
        delay = min(10, _remaining(start)) / 1000
        ready_in, ready_out, errors = select.select(readers, writers, [sock], delay)
        if ready_in or ready_out:
            _remaining(start)
            return
        if errors:
            raise OSError("Sync socket error")
        if tick is not None:
            tick()


def _send(sock, data, start, tick):
    offset = 0
    view = memoryview(data)
    while offset < len(data):
        _wait(sock, True, start, tick)
        try:
            count = sock.send(view[offset : offset + 512])
        except OSError as exc:
            if exc.args and exc.args[0] in _WOULD_BLOCK:
                continue
            if _is_enomem(exc):
                _STATS["enomem_send"] += 1
            raise
        if not count:
            raise OSError("Incomplete sync request")
        offset += count


def _recv(sock, size, start, tick):
    while True:
        _wait(sock, False, start, tick)
        try:
            return sock.recv(size)
        except OSError as exc:
            if not exc.args or exc.args[0] not in _WOULD_BLOCK:
                if _is_enomem(exc):
                    _STATS["enomem_recv"] += 1
                raise


def _response(sock, expected, limit, start, tick, udp_tick=None):
    head = bytearray()
    while True:
        part = _recv(sock, 512, start, tick)
        if not part:
            raise ValueError("Incomplete HTTP header")
        head.extend(part)
        end = head.find(b"\r\n\r\n")
        if (len(head) if end < 0 else end + 4) > 2048:
            raise ValueError("Oversized HTTP header")
        if end >= 0:
            break
    if udp_tick is not None:
        udp_tick()
    lines = bytes(head[:end]).split(b"\r\n")
    status = lines[0].split()
    if len(status) < 2 or status[0] not in (b"HTTP/1.0", b"HTTP/1.1") or status[1] != str(expected).encode():
        raise ValueError("Unexpected sync status")
    length = None
    for line in lines[1:]:
        key, value = line.split(b":", 1)
        key = key.strip().lower()
        if key == b"transfer-encoding":
            raise ValueError("Unsupported sync encoding")
        if key == b"content-length":
            value = value.strip()
            if length is not None or not 1 <= len(value) <= 9 or any(c < 48 or c > 57 for c in value):
                raise ValueError("Invalid sync length")
            length = int(value)
    if length is None or not 0 < length <= limit:
        raise ValueError("Missing or excessive sync length")
    body = io.BytesIO()
    body.write(head[end + 4 :])
    del head, lines
    # 固定長の本文を受け取った時点で完了。FIN の到着を待たない。
    chunks_read = 0
    while body.tell() < length:
        part = _recv(sock, min(512, length - body.tell()), start, tick)
        if not part:
            break
        body.write(part)
        chunks_read += 1
        if udp_tick is not None and chunks_read % 2 == 0:
            udp_tick()
    if body.tell() != length:
        raise ValueError("Incomplete or excessive sync payload")
    _remaining(start)
    if udp_tick is not None:
        udp_tick()
    body.seek(0)
    return json.load(body)


def exchange(url, headers, payload, limit, tick, udp_tick=None):
    if not url.startswith("http://"):
        raise ValueError("Expected internal HTTP endpoint")
    peer, path = url[7:].split("/", 1)
    ip, port = peer.split(":", 1)
    if not is_valid_lan_ipv4(ip) or not 1 <= int(port) <= 65535:
        raise ValueError("Invalid sync peer")
    method = "GET" if payload is None else "POST"
    if path not in ("api/merged-records", "api/other-records", "api/static-hosts"):
        raise ValueError("Invalid sync path")
    lines = [f"{method} /{path} HTTP/1.0", f"Host: {peer}", "Connection: close"]
    for key, value in headers.items():
        lines.append(f"{key}: {value}")
    if payload is not None:
        if len(payload) > limit:
            raise ValueError("Oversized sync request")
        lines.append(f"Content-Length: {len(payload)}")
    if any("\r" in line or "\n" in line for line in lines):
        raise ValueError("Invalid sync header")
    request = ("\r\n".join(lines) + "\r\n\r\n").encode()
    start = _now()
    sock = None
    for attempt in range(4):
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            break
        except OSError as exc:
            if _is_enomem(exc):
                _STATS["enomem_socket"] += 1
                if tick is not None and attempt < 3:
                    _remaining(start)
                    tick()
                    time.sleep(0.02)
                    continue
            _STATS["tcp_fail"] += 1
            raise
    try:
        sock.setblocking(False)
        try:
            sock.connect((ip, int(port)))
        except OSError as exc:
            # rp2/lwIP: EINPROGRESS。接続完了は書込可能通知と send で確認する。
            if not exc.args or exc.args[0] not in _CONNECTING:
                if _is_enomem(exc):
                    _STATS["enomem_connect"] += 1
                raise
        _send(sock, request, start, tick)
        if udp_tick is not None:
            udp_tick()
        if payload is not None:
            _send(sock, payload, start, tick)
            if udp_tick is not None:
                udp_tick()
        res = _response(sock, 200 if payload is None else 201, limit, start, tick, udp_tick=udp_tick)
        _STATS["tcp_out"] += 1
        return res
    except Exception:
        _STATS["tcp_fail"] += 1
        raise
    finally:
        sock.close()
