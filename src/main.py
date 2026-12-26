import os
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


import config
from config import get_base_dir, get_int_cfg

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

from logger_config import logger
import mdns_server

try:
    import argparse
except ImportError:
    argparse = None


def get_lock_file_path():
    if get_platform() == "pico":
        return "mdns_proxy.lock"
    base_dir = get_base_dir()
    return os.path.join(base_dir, "db", "mdns_proxy.lock")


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
            import wifi_manager

            scheduler._clear_dynamic_cache(db)
            scheduler._sync_fixed_proxies(db, sys_config)

            mdns_sock = mdns_server._setup_socket(sys_config)
            llmnr_sock = mdns_server.setup_socket_llmnr(sys_config)
            bound_ips = mdns_server._get_my_lan_ips(sys_config)
            last_schedule_time = 0.0
            last_net_check = time.time()

            logger.info("Starting main loop for Pico (mDNS, LLMNR, API & Scheduler)...")
            while True:
                now_ts = time.time()
                if now_ts - last_net_check >= 15.0:
                    last_net_check = now_ts
                    rebind_needed = False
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
                        rebind_needed = reconnected
                    current_ips = mdns_server._get_my_lan_ips(sys_config)
                    if rebind_needed or mdns_sock is None or (current_ips and current_ips != bound_ips):
                        for old_s in (mdns_sock, llmnr_sock):
                            if old_s is not None:
                                try:
                                    old_s.close()
                                except Exception:
                                    pass
                        mdns_sock = mdns_server._setup_socket(sys_config)
                        llmnr_sock = mdns_server.setup_socket_llmnr(sys_config)
                        bound_ips = current_ips

                if server:
                    try:
                        server.tick()
                    except Exception as e:
                        logger.error(f"API Server Error in main loop: {e}")

                if mdns_sock:
                    try:
                        mdns_sock.settimeout(0.05)
                        data, addr = mdns_sock.recvfrom(4096)
                        mdns_server._handle_query(db, mdns_sock, data, addr, sys_config)
                    except OSError:
                        pass
                    except Exception as e:
                        logger.error(f"mDNS Error in main loop: {e}")

                if llmnr_sock:
                    try:
                        llmnr_sock.settimeout(0.05)
                        data, addr = llmnr_sock.recvfrom(1024)
                        mdns_server.handle_query_llmnr(db, llmnr_sock, data, addr, sys_config)
                    except OSError:
                        pass
                    except Exception as e:
                        logger.error(f"LLMNR Error in main loop: {e}")

                def _pico_cooperative_tick():
                    if server:
                        try:
                            server.tick()
                        except Exception:
                            pass
                    if mdns_sock:
                        try:
                            mdns_sock.settimeout(0.01)
                            m_data, m_addr = mdns_sock.recvfrom(4096)
                            mdns_server._handle_query(db, mdns_sock, m_data, m_addr, sys_config)
                        except OSError:
                            pass
                        except Exception:
                            pass

                current_time = time.time()
                interval = get_int_cfg(sys_config, "system", "interval", env_key="MDNS_INTERVAL", fallback=30, min_val=5)
                if last_schedule_time == 0.0 or (current_time - last_schedule_time >= interval):
                    try:
                        scheduler.run_cycle(db, sys_config, tick_cb=_pico_cooperative_tick)
                    except Exception as e:
                        logger.error(f"Scheduler error in main loop: {e}")
                    last_schedule_time = time.time()

                time.sleep(0.01)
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
