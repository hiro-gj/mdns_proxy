import os
import time

import config
from config import get_base_dir, get_int_cfg, is_valid_lan_ipv4, normalize_hostname
from logger_config import disable_console_logging, enable_console_logging


def run(db, sys_config):
    disable_console_logging()
    while True:
        print("\n--- mDNS Proxy CLI ---")
        print("1. マージ済みレコードの表示")
        print("2. 静的ホストの表示")
        print("3. 静的ホストの追加")
        print("4. 静的ホストの削除")
        print("5. インスタント実行 (Ctrl+Cで終了)")
        print("6. 終了")

        try:
            choice = input("オプションを選択してください (1-6): ").strip()
            if choice == "1":
                _show_merged_records(db)
            elif choice == "2":
                _show_static_hosts(db)
            elif choice == "3":
                _add_static_host(db, sys_config)
            elif choice == "4":
                _remove_static_host(db, sys_config)
            elif choice == "5":
                _instant_execution_mode(db, sys_config)
            elif choice == "6":
                break
            else:
                print("無効な選択です。もう一度お試しください。")
        except (KeyboardInterrupt, EOFError):
            print("\n終了します。")
            break


def _instant_execution_mode(db, sys_config):
    import scheduler

    enable_console_logging()
    print("\n--- インスタント実行モード ---")
    print("Ctrl+C を押すと終了します。")
    try:
        while True:
            print("実行中... (終了するには Ctrl+C)")
            interval = scheduler.run_cycle(db, sys_config)
            time.sleep(max(1, interval))
    except KeyboardInterrupt:
        print("\nインスタント実行モードを終了しました。")
    finally:
        disable_console_logging()


def _show_merged_records(db):
    print("\n--- マージ済みレコード ---")
    with db.connection() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT hostname, ip_address, source_type, ttl FROM merged_records")
        rows = cursor.fetchall()
        if not rows:
            print("レコードが見つかりません。")
        for row in rows:
            print(f"[{row[2]}] {row[0]} -> {row[1]} (TTL: {row[3]}s)")


def _show_static_hosts(db):
    print("\n--- 静的ホスト ---")
    with db.connection() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT host_id, hostname, ip_address FROM static_hosts")
        rows = cursor.fetchall()
        if not rows:
            print("静的ホストが見つかりません。")
        for row in rows:
            ip_part = f" = {row[2]}" if row[2] else ""
            print(f"ID: {row[0]}, ホスト: {row[1]}{ip_part}")


def _persist_hosts_ini_from_db(db):
    base = get_base_dir()
    ini_path = os.path.join(base, "search_hosts.ini") if base else "search_hosts.ini"
    with db.connection() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT hostname, ip_address FROM static_hosts ORDER BY host_id ASC")
        rows = cursor.fetchall()
    try:
        with open(ini_path, "w", encoding="utf-8") as f:
            f.write("[hosts]\n")
            for host, ip in rows:
                if ip:
                    f.write(f"{host} = {ip}\n")
                else:
                    f.write(f"{host}\n")
    except Exception as e:
        print(f"警告: search_hosts.ini への保存に失敗しました: {e}")


def _add_static_host(db, sys_config=None):
    raw_input = input("ホスト名 (または hostname=IP) を入力してください: ").strip()
    if not raw_input:
        return
    static_ip = None
    if "=" in raw_input:
        raw_host, raw_ip = raw_input.split("=", 1)
        static_ip = raw_ip.strip() or None
    else:
        raw_host = raw_input

    norm_host = normalize_hostname(raw_host, sys_config)
    if not norm_host:
        print("エラー: RFC 1123 に準拠した有効なホスト名を入力してください。")
        return
    if static_ip and not is_valid_lan_ipv4(static_ip):
        print("エラー: 有効なLAN IPv4アドレスを指定してください。")
        return

    with db.connection() as conn:
        cursor = conn.cursor()
        try:
            cursor.execute("INSERT INTO static_hosts (hostname, ip_address) VALUES (?, ?)", (norm_host, static_ip))
            conn.commit()
            _persist_hosts_ini_from_db(db)
            print(f"{norm_host} を追加しました。")
        except Exception:
            print("エラー: ホストの追加に失敗しました（既に登録済みの可能性があります）。")


def _remove_static_host(db, sys_config=None):
    _show_static_hosts(db)
    host_id = input("削除するIDを入力してください: ").strip()
    if not host_id.isdigit():
        return
    with db.connection() as conn:
        cursor = conn.cursor()
        cursor.execute("DELETE FROM static_hosts WHERE host_id = ?", (int(host_id),))
        if cursor.rowcount > 0:
            conn.commit()
            _persist_hosts_ini_from_db(db)
            print(f"ID {host_id} を削除しました。")
        else:
            print("指定されたIDは見つかりません。")

