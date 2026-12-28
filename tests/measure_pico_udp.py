"""保守枠で明示実行する Pico 直接照会。名前・アドレスと受信データは出力しない。"""

import argparse
import ipaddress
import math
import os
import socket
import struct
import time


def target(role):
    fqdn = os.environ[f"MDNS_TEST_{role}_FQDN"].lower().rstrip(".")
    ip = ipaddress.IPv4Address(os.environ[f"MDNS_TEST_{role}_IP"])
    if not ip.is_private or ip.is_multicast or ip.is_unspecified or ip.is_loopback or ip.is_reserved:
        raise ValueError("Expected a private LAN address")
    labels = fqdn.split(".")
    if len(labels) < 2 or len(fqdn) > 253 or any(not 1 <= len(s) <= 63 for s in labels):
        raise ValueError("Expected an FQDN")
    return [label.encode("ascii") for label in labels], ip


def wire(labels):
    return b"".join(bytes([len(label)]) + label for label in labels) + b"\0"


def query(peer, port, name, expected_ip, tx, qtype):
    question = wire(name if port == 5353 else name[:1]) + struct.pack("!HH", qtype, 1)
    packet = struct.pack("!6H", tx, 0, 1, 0, 0, 0) + question
    # connect した UDP ソケットで、Linux からの代理応答や別ポートの応答を除外する。
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.settimeout(1.5)
        sock.connect((str(peer), port))
        start = time.perf_counter()
        sock.send(packet)
        try:
            reply = sock.recv(1024)
        except socket.timeout:
            return None
        elapsed = (time.perf_counter() - start) * 1000
    if len(reply) < len(packet) + 14:
        return -1
    ident, flags, qd, an, _, _ = struct.unpack("!6H", reply[:12])
    owner = reply[len(packet) : -14]
    rrtype, rrclass, ttl, size = struct.unpack("!HHIH", reply[-14:-4])
    if (
        (ident, flags & 0x820F, qd, an) != (tx, 0x8000, 1, 1)
        or reply[12 : len(packet)] != question
        or owner not in ((wire(name), b"\xc0\x0c") if port == 5353 else (wire(name),))
        or (rrtype, rrclass, size) != (1, 1, 4)
        or ttl == 0
        or reply[-4:] != expected_ip.packed
    ):
        return -1
    return elapsed


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--count", type=int, default=100)
    args = parser.parse_args()
    if not 1 <= args.count <= 100:
        parser.error("count must be 1..100")
    hosts = {role: target(role) for role in ("SELF", "PROXY")}
    cases = {(port, role): [] for port in (5353, 5355) for role in hosts}
    failed = False
    tx = 1000
    seq = 0
    run_t0 = time.perf_counter()
    print(f"START {time.strftime('%Y-%m-%d %H:%M:%S')}", flush=True)
    for n in range(args.count + 1):
        for (port, role), samples in cases.items():
            tx += 1
            qtype = 1 if n < args.count else 28
            start = time.perf_counter()
            try:
                ms = query(hosts["SELF"][1], port, *hosts[role], tx, qtype)
            except OSError:
                ms = -1
            if qtype == 1:
                seq += 1
                samples.append(ms)
                if ms is None:
                    elapsed_s = time.perf_counter() - run_t0
                    print(
                        f"TIMEOUT seq={seq} round={n + 1} port={port} role={role} elapsed_s={elapsed_s:.2f}",
                        flush=True,
                    )
            else:
                valid = sorted(ms_a for ms_a in samples if ms_a is not None and ms_a >= 0)
                p95 = valid[math.ceil(0.95 * len(valid)) - 1] if valid else math.inf
                maximum = max(valid, default=math.inf)
                failed |= len(valid) != len(samples) or p95 > 250 or ms is not None
                print(
                    f"{port} {role}: A={len(valid)}/{len(samples)} timeout={samples.count(None)} "
                    f"invalid={samples.count(-1)} p95_ms={p95:.1f} max_ms={maximum:.1f} "
                    f"AAAA_silent={ms is None}",
                    flush=True,
                )
            time.sleep(max(0, 0.25 - (time.perf_counter() - start)))
    print(f"END {time.strftime('%Y-%m-%d %H:%M:%S')} elapsed_s={time.perf_counter() - run_t0:.2f}", flush=True)
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(main())
