import binascii
import os
import time

from config import get_base_dir, get_cfg_non_empty, get_env
from logger_config import logger


def pkcs7_pad(data, block_size=16):
    pad_len = block_size - (len(data) % block_size)
    return data + bytes([pad_len] * pad_len)


def pkcs7_unpad(data):
    if not data or (len(data) % 16) != 0:
        raise ValueError("Invalid padded data length")
    pad_len = data[-1]
    if pad_len < 1 or pad_len > 16:
        raise ValueError("Invalid padding length")
    for i in range(len(data) - pad_len, len(data)):
        if data[i] != pad_len:
            raise ValueError("Invalid padding byte")
    return data[:-pad_len]


def _resolve_key_paths(key_file):
    candidates = [key_file]
    base = get_base_dir()
    if base and not os.path.abspath(key_file).startswith(os.path.abspath(base)):
        candidates.append(os.path.join(base, key_file))
    return candidates


def _load_wifi_secret(key_file=".wifi_key"):
    secret = get_env("MDNS_WIFI_AES_KEY")
    if secret:
        return secret
    for path in _resolve_key_paths(key_file):
        if os.path.exists(path):
            with open(path, "r", encoding="utf-8") as f:
                val = f.read().strip()
            if val:
                return val
    raise ValueError("Wi-Fi encryption key not configured in MDNS_WIFI_AES_KEY or local key file")


def _derive_aes_key(key_file=".wifi_key"):
    try:
        import hashlib as _hl
    except ImportError:
        import uhashlib as _hl
    return _hl.sha256(_load_wifi_secret(key_file).encode("utf-8")).digest()[:16]


def _aes128_cbc_crypt(key, iv, data, encrypt=True):
    """MicroPython ucryptolib / CPython cryptography / Pure-Python AES-128-CBC 共通処理"""
    try:
        import ucryptolib

        cipher = ucryptolib.aes(key, 2, iv)
        return cipher.encrypt(data) if encrypt else cipher.decrypt(data)
    except ImportError:
        pass

    try:
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

        cipher = Cipher(algorithms.AES(key), modes.CBC(iv))
        ctx = cipher.encryptor() if encrypt else cipher.decryptor()
        return ctx.update(data) + ctx.finalize()
    except ImportError:
        pass

    # fmt: off
    sbox = [
        0x63, 0x7C, 0x77, 0x7B, 0xF2, 0x6B, 0x6F, 0xC5, 0x30, 0x01, 0x67, 0x2B, 0xFE, 0xD7, 0xAB, 0x76,
        0xCA, 0x82, 0xc9, 0x7D, 0xFA, 0x59, 0x47, 0xF0, 0xAD, 0xD4, 0xA2, 0xAF, 0x9C, 0xA4, 0x72, 0xC0,
        0xB7, 0xFD, 0x93, 0x26, 0x36, 0x3F, 0xF7, 0xCC, 0x34, 0xA5, 0xE5, 0xF1, 0x71, 0xD8, 0x31, 0x15,
        0x04, 0xC7, 0x23, 0xC3, 0x18, 0x96, 0x05, 0x9A, 0x07, 0x12, 0x80, 0xE2, 0xEB, 0x27, 0xB2, 0x75,
        0x09, 0x83, 0x2C, 0x1A, 0x1B, 0x6E, 0x5A, 0xA0, 0x52, 0x3B, 0xD6, 0xB3, 0x29, 0xE3, 0x2F, 0x84,
        0x53, 0xD1, 0x00, 0xED, 0x20, 0xFC, 0xB1, 0x5B, 0x6A, 0xCB, 0xBE, 0x39, 0x4A, 0x4C, 0x58, 0xCF,
        0xD0, 0xEF, 0xAA, 0xFB, 0x43, 0x4D, 0x33, 0x85, 0x45, 0xF9, 0x02, 0x7F, 0x50, 0x3C, 0x9F, 0xA8,
        0x51, 0xA3, 0x40, 0x8F, 0x92, 0x9D, 0x38, 0xF5, 0xBC, 0xB6, 0xDA, 0x21, 0x10, 0xFF, 0xF3, 0xD2,
        0xCD, 0x0C, 0x13, 0xEC, 0x5F, 0x97, 0x44, 0x17, 0xC4, 0xA7, 0x7E, 0x3D, 0x64, 0x5D, 0x19, 0x73,
        0x60, 0x81, 0x4F, 0xDC, 0x22, 0x2A, 0x90, 0x88, 0x46, 0xEE, 0xB8, 0x14, 0xDE, 0x5E, 0x0B, 0xDB,
        0xE0, 0x32, 0x3A, 0x0A, 0x49, 0x06, 0x24, 0x5C, 0xC2, 0xD3, 0xAC, 0x62, 0x91, 0x95, 0xE4, 0x79,
        0xE7, 0xC8, 0x37, 0x6D, 0x8D, 0xD5, 0x4E, 0xA9, 0x6C, 0x56, 0xF4, 0xEA, 0x65, 0x7A, 0xAE, 0x08,
        0xBA, 0x78, 0x25, 0x2E, 0x1C, 0xA6, 0xB4, 0xC6, 0xE8, 0xDD, 0x74, 0x1F, 0x4B, 0xBD, 0x8B, 0x8A,
        0x70, 0x3E, 0xB5, 0x66, 0x48, 0x03, 0xF6, 0x0E, 0x61, 0x35, 0x57, 0xB9, 0x86, 0xC1, 0x1D, 0x9E,
        0xE1, 0xF8, 0x98, 0x11, 0x69, 0xD9, 0x8E, 0x94, 0x9B, 0x1E, 0x87, 0xE9, 0xCE, 0x55, 0x28, 0xDF,
        0x8C, 0xA1, 0x89, 0x0D, 0xBF, 0xE6, 0x42, 0x68, 0x41, 0x99, 0x2D, 0x0F, 0xB0, 0x54, 0xBB, 0x16,
    ]
    # fmt: on
    inv_sbox = [0] * 256
    for idx_s, val_s in enumerate(sbox):
        inv_sbox[val_s] = idx_s
    rcon = [0x00, 0x01, 0x02, 0x04, 0x08, 0x10, 0x20, 0x40, 0x80, 0x1B, 0x36]

    def gmul(a, b):
        p = 0
        for _ in range(8):
            if b & 1:
                p ^= a
            hi = a & 0x80
            a = (a << 1) & 0xFF
            if hi:
                a ^= 0x1B
            b >>= 1
        return p

    w = list(key)
    for i in range(4, 44):
        t = w[(i - 1) * 4 : i * 4]
        if i % 4 == 0:
            t = [sbox[b] for b in (t[1:] + t[:1])]
            t[0] ^= rcon[i // 4]
        w.extend([x ^ y for x, y in zip(w[(i - 4) * 4 : (i - 3) * 4], t)])

    out = b""
    prev = iv
    for off in range(0, len(data), 16):
        blk = data[off : off + 16]
        if encrypt:
            st = [x ^ y ^ k for x, y, k in zip(blk, prev, w[:16])]
            for r in range(1, 10):
                st = [sbox[b] for b in st]
                st[1], st[5], st[9], st[13] = st[5], st[9], st[13], st[1]
                st[2], st[6], st[10], st[14] = st[10], st[14], st[2], st[6]
                st[3], st[7], st[11], st[15] = st[15], st[3], st[7], st[11]
                for c in range(4):
                    col = st[c * 4 : (c + 1) * 4]
                    st[c * 4] = gmul(2, col[0]) ^ gmul(3, col[1]) ^ col[2] ^ col[3]
                    st[c * 4 + 1] = col[0] ^ gmul(2, col[1]) ^ gmul(3, col[2]) ^ col[3]
                    st[c * 4 + 2] = col[0] ^ col[1] ^ gmul(2, col[2]) ^ gmul(3, col[3])
                    st[c * 4 + 3] = gmul(3, col[0]) ^ col[1] ^ col[2] ^ gmul(2, col[3])
                st = [x ^ k for x, k in zip(st, w[r * 16 : (r + 1) * 16])]
            st = [sbox[b] for b in st]
            st[1], st[5], st[9], st[13] = st[5], st[9], st[13], st[1]
            st[2], st[6], st[10], st[14] = st[10], st[14], st[2], st[6]
            st[3], st[7], st[11], st[15] = st[15], st[3], st[7], st[11]
            eb = bytes(x ^ k for x, k in zip(st, w[160:176]))
            out += eb
            prev = eb
        else:
            st = [x ^ k for x, k in zip(blk, w[160:176])]
            for r in range(9, 0, -1):
                st[1], st[5], st[9], st[13] = st[13], st[1], st[5], st[9]
                st[2], st[6], st[10], st[14] = st[10], st[14], st[2], st[6]
                st[3], st[7], st[11], st[15] = st[7], st[11], st[15], st[3]
                st = [inv_sbox[b] ^ k for b, k in zip(st, w[r * 16 : (r + 1) * 16])]
                for c in range(4):
                    col = st[c * 4 : (c + 1) * 4]
                    st[c * 4] = gmul(0x0E, col[0]) ^ gmul(0x0B, col[1]) ^ gmul(0x0D, col[2]) ^ gmul(0x09, col[3])
                    st[c * 4 + 1] = gmul(0x09, col[0]) ^ gmul(0x0E, col[1]) ^ gmul(0x0B, col[2]) ^ gmul(0x0D, col[3])
                    st[c * 4 + 2] = gmul(0x0D, col[0]) ^ gmul(0x09, col[1]) ^ gmul(0x0E, col[2]) ^ gmul(0x0B, col[3])
                    st[c * 4 + 3] = gmul(0x0B, col[0]) ^ gmul(0x0D, col[1]) ^ gmul(0x09, col[2]) ^ gmul(0x0E, col[3])
            st[1], st[5], st[9], st[13] = st[13], st[1], st[5], st[9]
            st[2], st[6], st[10], st[14] = st[10], st[14], st[2], st[6]
            st[3], st[7], st[11], st[15] = st[7], st[11], st[15], st[3]
            st = [inv_sbox[b] ^ k for b, k in zip(st, w[:16])]
            out += bytes(x ^ y for x, y in zip(st, prev))
            prev = blk
    return out


def encrypt_password(plaintext, key_file=".wifi_key"):
    """暗号化ごとに16バイト乱数IVを生成して先頭付与し AES-128-CBC (Base64) で返す"""
    key = _derive_aes_key(key_file)
    iv = os.urandom(16)
    ct = _aes128_cbc_crypt(key, iv, pkcs7_pad(plaintext.encode("utf-8")), encrypt=True)
    return binascii.b2a_base64(iv + ct).decode("utf-8").strip()


def decrypt_password(enc_password_b64, key_file=".wifi_key"):
    """先頭16バイトにランダムIVを格納した AES-128-CBC (Base64) ペイロードを復号する"""
    if not enc_password_b64 or not isinstance(enc_password_b64, str):
        raise ValueError("Empty encrypted Wi-Fi password")
    raw = binascii.a2b_base64(enc_password_b64.strip())
    if len(raw) < 32 or (len(raw) % 16) != 0:
        raise ValueError("Invalid encrypted Wi-Fi password payload")
    iv, ct = raw[:16], raw[16:]
    pt_padded = _aes128_cbc_crypt(_derive_aes_key(key_file), iv, ct, encrypt=False)
    return pkcs7_unpad(pt_padded).decode("utf-8")


def is_wifi_connected():
    try:
        import network

        return network.WLAN(network.STA_IF).isconnected()
    except Exception:
        return True


def connect_wifi_wpa3_compatible(ssid, decoded_password, hostname=None, country="JP", timeout_per_mode=20):
    """WPA3-Personal / WPA2-WPA3 混在 / WPA2 環境すべてに対応する Pico W Wi-Fi 接続関数"""
    import network

    if country and hasattr(network, "country"):
        try:
            network.country(country)
        except Exception:
            pass
    if hostname and hasattr(network, "hostname"):
        try:
            network.hostname(hostname)
            logger.info("[Wi-Fi] Network hostname configured")
        except Exception as e:
            logger.warning(f"[Wi-Fi] Could not set hostname: {e}")

    wlan = network.WLAN(network.STA_IF)
    try:
        wlan.active(False)
        time.sleep(1)
    except Exception:
        pass
    wlan.active(True)
    try:
        if hasattr(network.WLAN, "PM_NONE"):
            wlan.config(pm=network.WLAN.PM_NONE)
        else:
            wlan.config(pm=0xA11140)
    except Exception:
        pass
    time.sleep(1)

    try:
        import machine

        led = machine.Pin("LED", machine.Pin.OUT)
    except Exception:
        led = None

    sec_modes = []
    if hasattr(wlan, "SEC_WPA2_WPA3"):
        sec_modes.append(("SEC_WPA2_WPA3", {"security": wlan.SEC_WPA2_WPA3}))
    if hasattr(wlan, "SEC_WPA3"):
        sec_modes.append(("SEC_WPA3", {"security": wlan.SEC_WPA3}))
    sec_modes.append(("DEFAULT_WPA2", {}))

    stat_wrong_pw = getattr(network, "STAT_WRONG_PASSWORD", -3)
    for mode_name, kwargs in sec_modes:
        try:
            wlan.disconnect()
            time.sleep(0.5)
        except Exception:
            pass
        try:
            logger.info(f"[Wi-Fi] Connecting using {mode_name}...")
            wlan.connect(ssid, decoded_password, **kwargs)
        except TypeError:
            wlan.connect(ssid, decoded_password)

        waited = 0.0
        while not wlan.isconnected() and waited < timeout_per_mode:
            if led:
                led.toggle()
            st = wlan.status()
            if st == stat_wrong_pw:
                if led:
                    led.value(0)
                logger.error("[Wi-Fi] Authentication rejected (STAT_WRONG_PASSWORD).")
                return False
            if st < 0:
                break
            time.sleep(0.5)
            waited += 0.5

        if wlan.isconnected():
            try:
                if hasattr(network.WLAN, "PM_NONE"):
                    wlan.config(pm=network.WLAN.PM_NONE)
            except Exception:
                pass
            if led:
                led.value(1)
            logger.info(f"[Wi-Fi] Connected via {mode_name}")
            return True

    if led:
        led.value(0)
    return False


def connect(
    ssid, password, hostname=None, retries=3, retry_interval=10, country=None, sys_config=None, key_file=".wifi_key"
):
    """暗号化パスワードを復号し、WPA3互換モードでリトライ付きWi-Fi接続を行う"""
    if not ssid or not password:
        logger.error("[Wi-Fi] SSID or encrypted password is empty.")
        return False
    resolved_country = country or get_cfg_non_empty(
        sys_config, "network", "wifi_country", env_key="MDNS_WIFI_COUNTRY", fallback="JP"
    )
    try:
        decoded_password = decrypt_password(password, key_file=key_file)
    except Exception as e:
        logger.error(f"[Wi-Fi] Failed to decrypt Wi-Fi password: {e}")
        return False

    try:
        for attempt in range(1, max(1, retries) + 1):
            if connect_wifi_wpa3_compatible(
                ssid, decoded_password, hostname=hostname, country=resolved_country, timeout_per_mode=20
            ):
                return True
            if attempt < retries:
                logger.warning(f"[Wi-Fi] Attempt {attempt}/{retries} failed. Waiting {retry_interval}s...")
                time.sleep(retry_interval)
        return False
    except ImportError:
        logger.warning("[Wi-Fi] network module not found (MicroPython only).")
        return False
    except Exception as e:
        logger.error(f"[Wi-Fi] Connection error: {e}")
        return False
