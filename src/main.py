import os
import select
import sys
import time

if sys.platform == "rp2":
    time.sleep(5)


def safe_reboot(delay=5):
    try:
        import machine

        try:
            print(f"Rebooting in {delay} seconds...")
        except Exception:
            pass
        time.sleep(delay)
        machine.reset()
    except ImportError:
        sys.exit(1)


def get_platform():
    if sys.platform == "rp2":
        return "pico"
    try:
        import machine  # noqa: F401

        return "pico"
    except ImportError:
        return "windows" if os.name == "nt" else "linux"


import config  # noqa: E402
from config import get_base_dir, get_int_cfg  # noqa: E402

if get_platform() != "pico":
    base_root = get_base_dir()
    for dir_name in ("log", "db"):
        target_dir = os.path.join(base_root, dir_name) if base_root else dir_name
        os.makedirs(target_dir, exist_ok=True)
        if os.name != "nt" and hasattr(os, "chmod"):
            try:
                os.chmod(target_dir, 0o750)
            except Exception:
                pass

try:
    import api_server
    import cli
    import database
    import scheduler
except ImportError:
    database = None
    scheduler = None
    api_server = None
    cli = None

from logger_config import logger  # noqa: E402
import mdns_server  # noqa: E402

try:
    import argparse
except ImportError:
    argparse = None


def get_lock_file_path():
    if get_platform() == "pico":
        return "mdns_proxy.lock"
    base_dir = get_base_dir()
    return os.path.join(base_dir, "db", "mdns_proxy.lock")


def service_udp_pair(mdns_sock, llmnr_sock, llmnr_first, serve_one):
    """mDNS / LLMNR ソケットを交互優先で1件ずつ処理し、次の優先フラグを返す"""
    if llmnr_first and llmnr_sock is not None:
        serve_one(llmnr_sock, 1024)
    if mdns_sock is not None:
        serve_one(mdns_sock, 1536)
    if not llmnr_first and llmnr_sock is not None:
        serve_one(llmnr_sock, 1024)
    return not llmnr_first


def _read_udp(sock, size):
    # rp2 の recvfrom は待機だけでも引数長の連続領域を要求する。
    if not select.select([sock], [], [], 0)[0]:
        return None
    sock.settimeout(0)
    try:
        return sock.recvfrom(size)
    except MemoryError:
        # 通常の単一質問は小さい。縮小時は切り詰めた電文を処理しない。
        data, addr = sock.recvfrom(513)
        return (data, addr) if len(data) <= 512 else None


def drain_udp_socket(target_sock, is_llmnr, buf_size, db, sys_config, udp_stat, local_ctx=None):
    """単一UDPソケットを最大4件非ブロッキング処理し、(件数, 最大ms, 4件満杯int, OSError件数) を返す"""
    served = 0
    max_ms = 0
    oserr = 0
    for _ in range(4):
        try:
            packet = _read_udp(target_sock, buf_size)
            if packet is None:
                break
            served += 1
            t_udp = _monotonic_ms()
            pkt_data, pkt_addr = packet
            if is_llmnr:
                result = mdns_server.handle_query_llmnr(
                    db, target_sock, pkt_data, pkt_addr, sys_config, local_ctx=local_ctx
                )
            else:
                result = mdns_server._handle_query(db, target_sock, pkt_data, pkt_addr, sys_config, local_ctx=local_ctx)
            udp_stat[result if type(result) is int and 0 < result < 6 else 2] += 1
            udp_dt = _elapsed_ms(t_udp)
            if udp_dt > max_ms:
                max_ms = udp_dt
        except OSError:
            oserr += 1
            break
        except Exception as udp_err:
            tag = "LLMNR" if is_llmnr else "mDNS"
            logger.error(f"{tag} Error in main loop: {udp_err}")
            break
    return served, max_ms, 1 if served == 4 else 0, oserr


def rejoin_targets(ip_changed, reconnected, mdns_ok, llmnr_ok):
    """再接続・IP変更時は両方、片側異常時は異常側のみ再生成対象とする"""
    renew_both = ip_changed or reconnected
    return renew_both or not mdns_ok, renew_both or not llmnr_ok


def _monotonic_ms():
    if hasattr(time, "ticks_ms"):
        return time.ticks_ms()
    return int(time.monotonic() * 1000)


def _elapsed_ms(start_ms):
    if hasattr(time, "ticks_diff"):
        return time.ticks_diff(time.ticks_ms(), start_ms)
    return int(time.monotonic() * 1000) - start_ms


def acquire_lock():
    if get_platform() == "pico":
        return True
    lock_path = get_lock_file_path()
    try:
        if os.path.exists(lock_path):
            try:
                with open(lock_path, "r", encoding="utf-8") as f:
                    pid = int(f.read().strip())
                if pid == os.getpid():
                    return True
                if get_platform() == "linux":
                    os.kill(pid, 0)
                elif get_platform() == "windows":
                    import ctypes

                    handle = ctypes.windll.kernel32.OpenProcess(0x0400, False, pid)
                    if handle:
                        ctypes.windll.kernel32.CloseHandle(handle)
                    else:
                        raise OSError()
                logger.error(f"Another instance is already running with PID: {pid}")
                return False
            except (ValueError, OSError):
                try:
                    os.remove(lock_path)
                except Exception:
                    pass

        fd = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        with os.fdopen(fd, "w") as f:
            f.write(str(os.getpid()))
        return True
    except Exception as e:
        logger.error(f"Failed to acquire lock: {e}")
        return False


def release_lock():
    if get_platform() == "pico":
        return
    lock_path = get_lock_file_path()
    try:
        if os.path.exists(lock_path):
            with open(lock_path, "r", encoding="utf-8") as f:
                pid = int(f.read().strip())
            if pid == os.getpid():
                os.remove(lock_path)
    except Exception:
        pass


def main():
    class DummyArgs:
        def __init__(self):
            self.daemon = False
            self.cli = False
            self.once = False

    if argparse is not None:
        parser = argparse.ArgumentParser(description="mDNS Proxy Daemon & CLI Utility")
        group = parser.add_mutually_exclusive_group(required=False)
        group.add_argument("--daemon", action="store_true", help="Run as service daemon")
        group.add_argument("--cli", action="store_true", help="Run interactive CLI only")
        group.add_argument("--once", action="store_true", help="Run scheduler tasks once and exit")
        args = parser.parse_args()
        if not (args.daemon or args.cli or args.once):
            args.cli = True
    else:
        args = DummyArgs()
        args.daemon = True

    sys_config = config.load_system_config()
    hosts_config = config.load_hosts_config()

    if get_platform() == "pico":
        import wifi_manager

        hostname_clean = mdns_server.get_my_canonical_hostname(sys_config)
        wifi_success = False
        for wifi_loop in range(5):
            success = wifi_manager.connect(
                sys_config.get("network", "wifi_ssid"),
                sys_config.get("network", "wifi_password_encrypted"),
                hostname=hostname_clean,
                retries=3,
                retry_interval=10,
                sys_config=sys_config,
            )
            if success:
                wifi_success = True
                break
            logger.error(f"Wi-Fi connection loop {wifi_loop + 1}/5 failed. Retrying in 30 seconds...")
            time.sleep(30)

        if not wifi_success:
            logger.error("Wi-Fi connection failed completely. Rebooting...")
            safe_reboot(5)

    if database is not None:
        db = database.Database()
        db.init_db()
        db.sync_static_hosts(hosts_config, sys_config=sys_config, remove_unlisted=True)
    else:
        db = None

    if args.cli and cli is not None:
        cli.run(db, sys_config)
        return

    if args.once:
        logger.info("Running tasks once...")
        try:
            scheduler.run_cycle(db, sys_config)
            logger.info("One-time tasks completed successfully.")
        except Exception as e:
            logger.error(f"Error during one-time execution: {e}")
            sys.exit(1)
        return

    logger.info("mDNS Proxy Starting in Daemon Mode...")
    if not acquire_lock():
        sys.exit(1)

    try:
        port = get_int_cfg(sys_config, "system", "port", env_key="MDNS_PORT", fallback=53080, min_val=1, max_val=65535)
        server = api_server.start_server(db, sys_config, port=port)
        if server is None:
            logger.error("API Server failed to start. Exiting.")
            sys.exit(1)

        if get_platform() == "pico":
            import gc
            import pico_http
            import sqlite3
            import wifi_manager

            if hasattr(gc, "threshold"):
                gc.threshold(max(24576, gc.mem_free() // 2))
            scheduler._clear_dynamic_cache(db)
            scheduler._sync_fixed_proxies(db, sys_config)

            mdns_sock = mdns_server._setup_socket(sys_config)
            llmnr_sock = mdns_server.setup_socket_llmnr(sys_config)
            bound_ips = mdns_server._get_my_lan_ips(sys_config)
            local_ctx = mdns_server.build_query_context(sys_config, bound_ips)
            if hasattr(sqlite3, "consume_stats"):
                sqlite3.consume_stats()
            pico_http.consume_stats()
            if hasattr(server, "consume_stats"):
                server.consume_stats()

            last_schedule_ms = None
            last_net_check_ms = _monotonic_ms()
            llmnr_first = False
            in_coop_tick = False
            cycle_min_free = gc.mem_free()
            cycle_udp_count = 0
            cycle_udp_max_ms = 0
            cycle_udp_full = 0
            cycle_udp_oserr = 0
            udp_stat = [0, 0, 0, 0, 0, 0]
            udp_tick_max_ms = 0
            wait_gap_ms = 0
            last_udp_poll = _monotonic_ms()
            last_udp_end = last_udp_poll
            poll_gap_ms = 0

            def _track_free_mem():
                nonlocal cycle_min_free
                free_now = gc.mem_free()
                if free_now < cycle_min_free:
                    cycle_min_free = free_now

            def _serve_udp_once(target_sock, buf_size):
                nonlocal cycle_udp_count, cycle_udp_max_ms, cycle_udp_full, cycle_udp_oserr
                cnt, max_dt, full, oserr = drain_udp_socket(
                    target_sock,
                    target_sock is llmnr_sock,
                    buf_size,
                    db,
                    sys_config,
                    udp_stat,
                    local_ctx=local_ctx,
                )
                cycle_udp_count += cnt
                if max_dt > cycle_udp_max_ms:
                    cycle_udp_max_ms = max_dt
                cycle_udp_full += full
                cycle_udp_oserr += oserr
                return cnt > 0

            def _udp_tick():
                # DB 更新や受信ハンドラーの途中では HTTP 処理に再入しない。
                nonlocal last_udp_poll, last_udp_end, poll_gap_ms, wait_gap_ms, udp_tick_max_ms, llmnr_first
                poll_gap_ms = max(poll_gap_ms, _elapsed_ms(last_udp_poll))
                wait_gap_ms = max(wait_gap_ms, _elapsed_ms(last_udp_end))
                last_udp_poll = _monotonic_ms()
                for _ in range(2):
                    prev_cnt = cycle_udp_count
                    llmnr_first = service_udp_pair(mdns_sock, llmnr_sock, llmnr_first, _serve_udp_once)
                    if cycle_udp_count == prev_cnt:
                        break
                udp_tick_max_ms = max(udp_tick_max_ms, _elapsed_ms(last_udp_poll))
                last_udp_end = _monotonic_ms()

            server.udp_tick = _udp_tick

            def _pico_cooperative_tick():
                nonlocal in_coop_tick
                if in_coop_tick:
                    return
                in_coop_tick = True
                try:
                    for _ in range(4):
                        if server:
                            try:
                                server.tick()
                            except Exception:
                                pass
                        _udp_tick()
                        if not server or getattr(server, "_pending", None) is None:
                            break
                    _track_free_mem()
                finally:
                    in_coop_tick = False

            logger.info("Starting main loop for Pico (mDNS, LLMNR, API & Scheduler)...")
            while True:
                if _elapsed_ms(last_net_check_ms) >= 15000:
                    last_net_check_ms = _monotonic_ms()
                    reconnected = False
                    if not wifi_manager.is_wifi_connected():
                        logger.warning("[Pico Main] Wi-Fi disconnected. Attempting auto-reconnect...")
                        reconnected = wifi_manager.connect(
                            sys_config.get("network", "wifi_ssid"),
                            sys_config.get("network", "wifi_password_encrypted"),
                            hostname=mdns_server.get_my_canonical_hostname(sys_config),
                            retries=2,
                            retry_interval=5,
                            sys_config=sys_config,
                        )
                    current_ips = mdns_server._get_my_lan_ips(sys_config)
                    ip_changed = bool(current_ips and current_ips != bound_ips)
                    rejoin_mdns, rejoin_llmnr = rejoin_targets(
                        ip_changed, reconnected, mdns_sock is not None, llmnr_sock is not None
                    )
                    if rejoin_mdns:
                        if mdns_sock is not None:
                            try:
                                mdns_sock.close()
                            except Exception:
                                pass
                        mdns_sock = mdns_server._setup_socket(sys_config)
                    if rejoin_llmnr:
                        if llmnr_sock is not None:
                            try:
                                llmnr_sock.close()
                            except Exception:
                                pass
                        llmnr_sock = mdns_server.setup_socket_llmnr(sys_config)
                    if rejoin_mdns or rejoin_llmnr:
                        bound_ips = current_ips
                    local_ctx = mdns_server.build_query_context(sys_config, current_ips or bound_ips)
                    _udp_tick()

                if server:
                    try:
                        server.tick()
                    except Exception as e:
                        logger.error(f"API Server Error in main loop: {e}")

                _udp_tick()
                _track_free_mem()

                interval = get_int_cfg(
                    sys_config, "system", "interval", env_key="MDNS_INTERVAL", fallback=30, min_val=5
                )
                elapsed_since_sched_ms = None if last_schedule_ms is None else _elapsed_ms(last_schedule_ms)
                if elapsed_since_sched_ms is None or elapsed_since_sched_ms >= interval * 1000:
                    ttl_elapsed = interval if elapsed_since_sched_ms is None else max(1, elapsed_since_sched_ms // 1000)
                    # TTL は周期開始間の実経過時間（前周期の同期処理時間を含む）で減算する。
                    last_schedule_ms = _monotonic_ms()
                    cycle_start_ms = last_schedule_ms
                    try:
                        scheduler.run_cycle(
                            db, sys_config, tick_cb=_pico_cooperative_tick, ttl_elapsed=ttl_elapsed, udp_tick=_udp_tick
                        )
                    except Exception as e:
                        logger.error(f"Scheduler error in main loop: {e}")
                    _track_free_mem()
                    cycle_ms = _elapsed_ms(cycle_start_ms)
                    db_st = sqlite3.consume_stats() if hasattr(sqlite3, "consume_stats") else {}
                    ht_st = pico_http.consume_stats()
                    sv_st = server.consume_stats() if hasattr(server, "consume_stats") else {}
                    enomem_summary = "%d/%d/%d/%d/%d" % (
                        ht_st.get("enomem_socket", 0),
                        ht_st.get("enomem_connect", 0),
                        ht_st.get("enomem_send", 0) + ht_st.get("enomem_recv", 0),
                        sv_st.get("enomem_accept", 0),
                        db_st.get("db_oom", 0),
                    )
                    logger.info(
                        "[Pico Metrics] cycle_ms=%d db_loads=%d db_saves=%d save_failures=%d save_max_ms=%d "
                        "min_free=%d tcp_out=%d tcp_fail=%d tcp_in=%d udp_cnt=%d udp_max_ms=%d poll_gap_ms=%d "
                        "enomem=%s udp_ans=%d udp_ign=%d udp_miss=%d udp_sup=%d udp_txfail=%d udp_full=%d "
                        "udp_oserr=%d udp_tick_max_ms=%d wait_gap_ms=%d"
                        % (
                            cycle_ms,
                            db_st.get("loads", 0),
                            db_st.get("saves", 0),
                            db_st.get("save_failures", 0),
                            db_st.get("max_save_ms", 0),
                            cycle_min_free,
                            ht_st.get("tcp_out", 0),
                            ht_st.get("tcp_fail", 0),
                            sv_st.get("tcp_in", 0),
                            cycle_udp_count,
                            cycle_udp_max_ms,
                            poll_gap_ms,
                            enomem_summary,
                            udp_stat[1],
                            udp_stat[2],
                            udp_stat[3],
                            udp_stat[4],
                            udp_stat[5],
                            cycle_udp_full,
                            cycle_udp_oserr,
                            udp_tick_max_ms,
                            wait_gap_ms,
                        )
                    )
                    cycle_min_free = gc.mem_free()
                    cycle_udp_count = 0
                    cycle_udp_max_ms = 0
                    cycle_udp_full = 0
                    cycle_udp_oserr = 0
                    for idx_st in range(1, 6):
                        udp_stat[idx_st] = 0
                    udp_tick_max_ms = 0
                    wait_gap_ms = 0
                    poll_gap_ms = 0
                    _udp_tick()

                if hasattr(time, "sleep_ms"):
                    time.sleep_ms(2)
                else:
                    time.sleep(0.002)
        else:
            mdns_thread = mdns_server.start_listener(db, sys_config)
            if mdns_thread is None or (hasattr(mdns_thread, "is_alive") and not mdns_thread.is_alive()):
                logger.error("mDNS Listener failed to start. Exiting.")
                sys.exit(1)

            scheduler.start(db, sys_config)
            while True:
                time.sleep(3600)
    except KeyboardInterrupt:
        logger.info("Shutting down...")
    finally:
        release_lock()


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        if get_platform() == "pico":
            try:
                print(f"Fatal error: {e}")
            except Exception:
                pass
            try:
                import machine

                led = machine.Pin("LED", machine.Pin.OUT)
                for _ in range(40):
                    led.toggle()
                    time.sleep(0.25)
            except ImportError:
                time.sleep(5)
            safe_reboot(1)
        else:
            raise
