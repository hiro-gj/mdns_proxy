import os
import sys

DEFAULT_MDNS_TLD = "local"


class SimpleConfigParser:
    """MicroPython (Pico W) 互換の軽量 INI パーサ・ライター"""

    def __init__(self, allow_no_value=False):
        self.allow_no_value = allow_no_value
        self._data = {}

    def read(self, filepath, encoding="utf-8"):
        if not os.path.exists(filepath):
            return []
        with open(filepath, "r", encoding=encoding) as f:
            sec = None
            for raw in f:
                line = raw.strip()
                if not line or line.startswith("#") or line.startswith(";"):
                    continue
                if line.startswith("[") and line.endswith("]"):
                    sec = line[1:-1].strip()
                    self._data.setdefault(sec, {})
                elif sec is not None:
                    if "=" in line:
                        k, v = line.split("=", 1)
                        self._data[sec][k.strip().lower()] = v.strip()
                    elif self.allow_no_value:
                        self._data[sec][line.strip().lower()] = None
        return [filepath]

    def has_section(self, section):
        return section in self._data

    def add_section(self, section):
        self._data.setdefault(section, {})

    def has_option(self, section, option):
        return section in self._data and option.lower() in self._data[section]

    def get(self, section, option, fallback=None):
        opt = option.lower()
        if section in self._data and opt in self._data[section]:
            return self._data[section][opt]
        return fallback

    def set(self, section, option, value=None):
        self._data.setdefault(section, {})[option.lower()] = "" if value is None else str(value)

    def remove_option(self, section, option):
        opt = option.lower()
        if section in self._data and opt in self._data[section]:
            del self._data[section][opt]
            return True
        return False

    def items(self, section):
        return list(self._data.get(section, {}).items())

    def write(self, fp):
        first = True
        for sec, opts in self._data.items():
            if not first:
                fp.write("\n")
            first = False
            fp.write(f"[{sec}]\n")
            for k, v in opts.items():
                fp.write(f"{k}\n" if (v is None and self.allow_no_value) else f"{k} = {v}\n")


def _create_parser(allow_no_value=False):
    if getattr(sys, "implementation", None) and sys.implementation.name == "micropython":
        return SimpleConfigParser(allow_no_value=allow_no_value)
    try:
        import configparser

        return configparser.ConfigParser(allow_no_value=allow_no_value)
    except ImportError:
        return SimpleConfigParser(allow_no_value=allow_no_value)


def get_env(key, default=None):
    env = getattr(os, "environ", None)
    if env is not None:
        val = env.get(key)
        if val is not None and str(val).strip() != "":
            return str(val).strip()
    return default


def get_base_dir():
    env_dir = get_env("MDNS_PROXY_BASE_DIR")
    if env_dir:
        return env_dir
    if sys.platform == "rp2":
        return ""
    file_dir = os.path.dirname(os.path.abspath(__file__))
    return os.path.dirname(file_dir) if os.path.basename(file_dir).lower() == "src" else file_dir


def _join_base(filename):
    base = get_base_dir()
    return os.path.join(base, filename) if base else filename


def get_cfg_non_empty(cfg, section, option, env_key=None, fallback=None):
    if env_key:
        env_val = get_env(env_key)
        if env_val is not None:
            return env_val
    if cfg is not None and cfg.has_section(section) and cfg.has_option(section, option):
        val = cfg.get(section, option)
        if val is not None and str(val).strip() != "":
            return str(val).strip()
    return fallback


def get_int_cfg(cfg, section, option, env_key=None, fallback=0, min_val=None, max_val=None):
    raw = get_cfg_non_empty(cfg, section, option, env_key=env_key)
    try:
        val = int(raw) if raw is not None else int(fallback)
    except (TypeError, ValueError):
        val = int(fallback)
    if min_val is not None and val < min_val:
        val = min_val
    if max_val is not None and val > max_val:
        val = max_val
    return val


def get_mdns_domain(sys_config=None):
    dom = get_cfg_non_empty(sys_config, "system", "mdns_domain", env_key="MDNS_DOMAIN", fallback=DEFAULT_MDNS_TLD)
    cleaned = dom.strip(".").lower()
    return cleaned if cleaned else DEFAULT_MDNS_TLD


def _is_valid_dns_label(label):
    if not label or len(label) > 63 or label[0] == "-" or label[-1] == "-":
        return False
    for ch in label:
        is_alnum = ("a" <= ch <= "z") or ("0" <= ch <= "9") or ("A" <= ch <= "Z")
        if not (is_alnum or ch == "-"):
            return False
    return True


def normalize_hostname(hostname, sys_config=None, domain=None):
    if not hostname or not isinstance(hostname, str):
        return None
    h = hostname.strip().rstrip(".").lower()
    dom = domain if domain is not None else get_mdns_domain(sys_config)
    suffix = "." + dom
    if h.endswith(suffix):
        h = h[: -len(suffix)]
    if not h or len(h) > 253:
        return None
    for lbl in h.split("."):
        if not _is_valid_dns_label(lbl):
            return None
    return h


def is_valid_lan_ipv4(ip_str):
    if not ip_str or not isinstance(ip_str, str):
        return False
    parts = ip_str.strip().split(".")
    if len(parts) != 4:
        return False
    try:
        nums = [int(p) for p in parts]
    except ValueError:
        return False
    if any(n < 0 or n > 255 for n in nums):
        return False
    if nums[0] in (0, 127) or nums[0] >= 224 or (nums[0] == 169 and nums[1] == 254):
        return False
    return True


def load_system_config():
    cfg = _create_parser(allow_no_value=False)
    path = _join_base("system.ini")
    if os.path.exists(path):
        cfg.read(path, encoding="utf-8")
    else:
        cfg.add_section("system")
        cfg.set("system", "interval", "30")
        cfg.set("system", "token_prefix", "mDNSProxy_")
        cfg.set("system", "port", "53080")
        cfg.set("system", "ttl", "120")
        cfg.add_section("network")
        cfg.set("network", "external_proxies", "")
        cfg.set("network", "wifi_ssid", "")
        cfg.set("network", "wifi_password_encrypted", "")
    return cfg


def load_hosts_config():
    cfg = _create_parser(allow_no_value=True)
    path = _join_base("search_hosts.ini")
    if os.path.exists(path):
        cfg.read(path, encoding="utf-8")
    else:
        cfg.add_section("hosts")
    return cfg
