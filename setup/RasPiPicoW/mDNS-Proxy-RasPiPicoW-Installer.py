# type: ignore
import os
import sys

# MicroPython環境（Raspberry Pi Pico Wなど）での誤実行を検知して警告する
if sys.implementation.name == "micropython":
    print("\n" + "="*60)
    print("【エラー】このスクリプトは Raspberry Pi Pico W 上では直接実行できません！")
    print("このインストーラーは、お使いのPC（Windows / Mac / Linux等）上の")
    print("通常のPython環境で実行してください。")
    print("="*60 + "\n")
    sys.exit(1)

try:
    import urllib.request
    import json
    import zipfile
    import hashlib
    import subprocess
    import glob
    import shutil
    import base64
except ImportError as e:
    print(f"\n必要なモジュールのインポートに失敗しました: {e}")
    print("PCの通常のPython環境で実行しているか確認してください。")
    sys.exit(1)

import secrets

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
LOCAL_REPO_ROOT = os.path.abspath(os.path.join(BASE_DIR, "..", ".."))
EXTRACT_DIR = os.path.join(BASE_DIR, "extracted_mdns_proxy")


def _get_or_create_wifi_secret(target_dir=None) -> str:
    env_secret = os.environ.get("MDNS_WIFI_AES_KEY", "").strip()
    if env_secret:
        return env_secret
    base = target_dir or BASE_DIR
    key_path = os.path.join(base, ".wifi_key")
    if os.path.exists(key_path):
        with open(key_path, "r", encoding="utf-8") as f:
            existing = f.read().strip()
        if existing:
            return existing
    generated = secrets.token_urlsafe(32)
    os.makedirs(base, exist_ok=True)
    with open(key_path, "w", encoding="utf-8") as f:
        f.write(generated + "\n")
    if os.name != "nt" and hasattr(os, "chmod"):
        try:
            os.chmod(key_path, 0o600)
        except Exception:
            pass
    print(f"[+] ローカル暗号鍵ファイルを自動生成しました: {key_path}")
    return generated


def _derive_aes_key(target_dir=None) -> bytes:
    secret = _get_or_create_wifi_secret(target_dir)
    return hashlib.sha256(secret.encode("utf-8")).digest()[:16]



# --- Pure Python AES-128 Encryption Implementation ---
# 外部ライブラリ無しで動作させるためのAES-128-CBC暗号化（暗号化のみ）
class PureAES128:
    s_box = [
        0x63, 0x7c, 0x77, 0x7b, 0xf2, 0x6b, 0x6f, 0xc5, 0x30, 0x01, 0x67, 0x2b, 0xfe, 0xd7, 0xab, 0x76,
        0xca, 0x82, 0xc9, 0x7d, 0xfa, 0x59, 0x47, 0xf0, 0xad, 0xd4, 0xa2, 0xaf, 0x9c, 0xa4, 0x72, 0xc0,
        0xb7, 0xfd, 0x93, 0x26, 0x36, 0x3f, 0xf7, 0xcc, 0x34, 0xa5, 0xe5, 0xf1, 0x71, 0xd8, 0x31, 0x15,
        0x04, 0xc7, 0x23, 0xc3, 0x18, 0x96, 0x05, 0x9a, 0x07, 0x12, 0x80, 0xe2, 0xeb, 0x27, 0xb2, 0x75,
        0x09, 0x83, 0x2c, 0x1a, 0x1b, 0x6e, 0x5a, 0xa0, 0x52, 0x3b, 0xd6, 0xb3, 0x29, 0xe3, 0x2f, 0x84,
        0x53, 0xd1, 0x00, 0xed, 0x20, 0xfc, 0xb1, 0x5b, 0x6a, 0xcb, 0xbe, 0x39, 0x4a, 0x4c, 0x58, 0xcf,
        0xd0, 0xef, 0xaa, 0xfb, 0x43, 0x4d, 0x33, 0x85, 0x45, 0xf9, 0x02, 0x7f, 0x50, 0x3c, 0x9f, 0xa8,
        0x51, 0xa3, 0x40, 0x8f, 0x92, 0x9d, 0x38, 0xf5, 0xbc, 0xb6, 0xda, 0x21, 0x10, 0xff, 0xf3, 0xd2,
        0xcd, 0x0c, 0x13, 0xec, 0x5f, 0x97, 0x44, 0x17, 0xc4, 0xa7, 0x7e, 0x3d, 0x64, 0x5d, 0x19, 0x73,
        0x60, 0x81, 0x4f, 0xdc, 0x22, 0x2a, 0x90, 0x88, 0x46, 0xee, 0xb8, 0x14, 0xde, 0x5e, 0x0b, 0xdb,
        0xe0, 0x32, 0x3a, 0x0a, 0x49, 0x06, 0x24, 0x5c, 0xc2, 0xd3, 0xac, 0x62, 0x91, 0x95, 0xe4, 0x79,
        0xe7, 0xc8, 0x37, 0x6d, 0x8d, 0xd5, 0x4e, 0xa9, 0x6c, 0x56, 0xf4, 0xea, 0x65, 0x7a, 0xae, 0x08,
        0xba, 0x78, 0x25, 0x2e, 0x1c, 0xa6, 0xb4, 0xc6, 0xe8, 0xdd, 0x74, 0x1f, 0x4b, 0xbd, 0x8b, 0x8a,
        0x70, 0x3e, 0xb5, 0x66, 0x48, 0x03, 0xf6, 0x0e, 0x61, 0x35, 0x57, 0xb9, 0x86, 0xc1, 0x1d, 0x9e,
        0xe1, 0xf8, 0x98, 0x11, 0x69, 0xd9, 0x8e, 0x94, 0x9b, 0x1e, 0x87, 0xe9, 0xce, 0x55, 0x28, 0xdf,
        0x8c, 0xa1, 0x89, 0x0d, 0xbf, 0xe6, 0x42, 0x68, 0x41, 0x99, 0x2d, 0x0f, 0xb0, 0x54, 0xbb, 0x16
    ]

    r_con = [
        0x00, 0x01, 0x02, 0x04, 0x08, 0x10, 0x20, 0x40, 0x80, 0x1b, 0x36
    ]

    def __init__(self, key: bytes):
        if len(key) != 16:
            raise ValueError("Key must be 16 bytes")
        self.round_keys = self._expand_key(key)

    def _expand_key(self, key: bytes):
        w = list(key)
        for i in range(4, 44):
            temp = w[(i-1)*4 : i*4]
            if i % 4 == 0:
                # RotWord
                temp = temp[1:] + temp[:1]
                # SubWord
                temp = [self.s_box[b] for b in temp]
                # XOR Rcon
                temp[0] ^= self.r_con[i // 4]
            # XOR with w[i-4]
            prev = w[(i-4)*4 : (i-3)*4]
            w.extend([x ^ y for x, y in zip(prev, temp)])
        return w

    def _sub_bytes(self, state):
        for i in range(16):
            state[i] = self.s_box[state[i]]

    def _shift_rows(self, state):
        # 0 4 8 12 -> Row 0 (no shift)
        # 1 5 9 13 -> Row 1 (shift left 1) -> 5 9 13 1
        # 2 6 10 14 -> Row 2 (shift left 2) -> 10 14 2 6
        # 3 7 11 15 -> Row 3 (shift left 3) -> 15 3 7 11
        state[1], state[5], state[9], state[13] = state[5], state[9], state[13], state[1]
        state[2], state[6], state[10], state[14] = state[10], state[14], state[2], state[6]
        state[3], state[7], state[11], state[15] = state[15], state[3], state[7], state[11]

    @staticmethod
    def _galois_mul(a, b):
        p = 0
        for _ in range(8):
            if b & 1:
                p ^= a
            hi_bit = a & 0x80
            a = (a << 1) & 0xff
            if hi_bit:
                a ^= 0x1b
            b >>= 1
        return p

    def _mix_columns(self, state):
        for i in range(4):
            col = state[i*4 : (i+1)*4]
            state[i*4]     = self._galois_mul(2, col[0]) ^ self._galois_mul(3, col[1]) ^ col[2] ^ col[3]
            state[i*4 + 1] = col[0] ^ self._galois_mul(2, col[1]) ^ self._galois_mul(3, col[2]) ^ col[3]
            state[i*4 + 2] = col[0] ^ col[1] ^ self._galois_mul(2, col[2]) ^ self._galois_mul(3, col[3])
            state[i*4 + 3] = self._galois_mul(3, col[0]) ^ col[1] ^ col[2] ^ self._galois_mul(2, col[3])

    def _add_round_key(self, state, round_num):
        round_key = self.round_keys[round_num*16 : (round_num+1)*16]
        for i in range(16):
            state[i] ^= round_key[i]

    def encrypt_block(self, block: bytes) -> bytes:
        # Convert state from column-major to our list representation
        # State represents:
        # [s0, s1, s2, s3,
        #  s4, s5, s6, s7,
        #  s8, s9, s10,s11,
        #  s12,s13,s14,s15]
        state = list(block)
        
        self._add_round_key(state, 0)
        
        for r in range(1, 10):
            self._sub_bytes(state)
            self._shift_rows(state)
            self._mix_columns(state)
            self._add_round_key(state, r)
            
        self._sub_bytes(state)
        self._shift_rows(state)
        self._add_round_key(state, 10)
        
        return bytes(state)

    def encrypt_cbc(self, plaintext: bytes, iv: bytes) -> bytes:
        if len(iv) != 16:
            raise ValueError("IV must be 16 bytes")
        
        # PKCS#7 padding
        pad_len = 16 - (len(plaintext) % 16)
        plaintext += bytes([pad_len] * pad_len)
        
        ciphertext = b""
        prev_block = iv
        
        for i in range(0, len(plaintext), 16):
            block = plaintext[i:i+16]
            # XOR with previous block
            xored = bytes(x ^ y for x, y in zip(block, prev_block))
            encrypted_block = self.encrypt_block(xored)
            ciphertext += encrypted_block
            prev_block = encrypted_block
            
        return ciphertext


def _decrypt_pure_aes128(aes_key: bytes, ciphertext: bytes, iv: bytes) -> bytes:
    """
    PureAES128 で暗号化されたデータを復号する（相互チェック用）。
    """
    try:
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

        cipher = Cipher(algorithms.AES(aes_key), modes.CBC(iv))
        decryptor = cipher.decryptor()
        padded = decryptor.update(ciphertext) + decryptor.finalize()
        pad_len = padded[-1]
        return padded[:-pad_len]
    except ImportError:
        pass

    try:
        from Crypto.Cipher import AES
        from Crypto.Util.Padding import unpad

        cipher = AES.new(aes_key, AES.MODE_CBC, iv)
        return unpad(cipher.decrypt(ciphertext), 16)
    except ImportError:
        pass

    pure_aes = PureAES128(aes_key)

    
    # 逆シフト、逆サブバイト、逆ミックスカラムを実装
    inv_s_box = [
        0x52, 0x09, 0x6a, 0xd5, 0x30, 0x36, 0xa5, 0x38, 0xbf, 0x40, 0xa3, 0x9e, 0x81, 0xf3, 0xd7, 0xfb,
        0x7c, 0xe3, 0x39, 0x82, 0x9b, 0x2f, 0xff, 0x87, 0x34, 0x8e, 0x43, 0x44, 0xc4, 0xde, 0xe9, 0xcb,
        0x54, 0x7b, 0x94, 0x32, 0xa6, 0xc2, 0x23, 0x3d, 0xee, 0x4c, 0x95, 0x0b, 0x42, 0xfa, 0xc3, 0x4e,
        0x08, 0x2e, 0xa1, 0x66, 0x28, 0xd9, 0x24, 0xb2, 0x76, 0x5b, 0xa2, 0x49, 0x6d, 0x8b, 0xd1, 0x25,
        0x72, 0xf8, 0xf6, 0x64, 0x86, 0x68, 0x98, 0x16, 0xd4, 0xa4, 0x5c, 0xcc, 0x5d, 0x65, 0xb6, 0x92,
        0x6c, 0x70, 0x48, 0x50, 0xfd, 0xed, 0xb9, 0xda, 0x5e, 0x15, 0x46, 0x57, 0xa7, 0x8d, 0x9d, 0x84,
        0x90, 0xd8, 0xab, 0x00, 0x8c, 0xbc, 0xd3, 0x0a, 0xf7, 0xe4, 0x58, 0x05, 0xb8, 0xb3, 0x45, 0x06,
        0xd0, 0x2c, 0x1e, 0x8f, 0xca, 0x3f, 0x0f, 0x02, 0xc1, 0xaf, 0xbd, 0x03, 0x01, 0x13, 0x8a, 0x6b,
        0x3a, 0x91, 0x11, 0x41, 0x4f, 0x67, 0xdc, 0xea, 0x97, 0xf2, 0xcf, 0xce, 0xf0, 0xb4, 0xe6, 0x73,
        0x96, 0xac, 0x74, 0x22, 0xe7, 0xad, 0x35, 0x85, 0xe2, 0xf9, 0x37, 0xe8, 0x1c, 0x75, 0xdf, 0x6e,
        0x47, 0xf1, 0x1a, 0x71, 0x1d, 0x29, 0xc5, 0x89, 0x6f, 0xb7, 0x62, 0x0e, 0xaa, 0x18, 0xbe, 0x1b,
        0xfc, 0x56, 0x3e, 0x4b, 0xc6, 0xd2, 0x79, 0x20, 0x9a, 0xdb, 0xc0, 0xfe, 0x78, 0xcd, 0x5a, 0xf4,
        0x1f, 0xdd, 0xa8, 0x33, 0x88, 0x07, 0xc7, 0x31, 0xb1, 0x12, 0x10, 0x59, 0x27, 0x80, 0xec, 0x5f,
        0x60, 0x51, 0x7f, 0xa9, 0x19, 0xb5, 0x4a, 0x0d, 0x2d, 0xe5, 0x7a, 0x9f, 0x93, 0xc9, 0x9c, 0xef,
        0xa0, 0xe0, 0x3b, 0x4d, 0xae, 0x2a, 0xf5, 0xb0, 0xc8, 0xeb, 0xbb, 0x3c, 0x83, 0x53, 0x99, 0x61,
        0x17, 0x2b, 0x04, 0x7e, 0xba, 0x77, 0xd6, 0x26, 0xe1, 0x69, 0x14, 0x63, 0x55, 0x21, 0x0c, 0x7d
    ]

    def inv_sub_bytes(state):
        for i in range(16):
            state[i] = inv_s_box[state[i]]

    def inv_shift_rows(state):
        state[1], state[5], state[9], state[13] = state[13], state[1], state[5], state[9]
        state[2], state[6], state[10], state[14] = state[10], state[14], state[2], state[6]
        state[3], state[7], state[11], state[15] = state[7], state[11], state[15], state[3]

    def galois_mul(a, b):
        p = 0
        for _ in range(8):
            if b & 1:
                p ^= a
            hi = a & 0x80
            a = (a << 1) & 0xff
            if hi:
                a ^= 0x1b
            b >>= 1
        return p

    def inv_mix_columns(state):
        for i in range(4):
            col = state[i*4:(i+1)*4]
            state[i*4]     = galois_mul(0x0e, col[0]) ^ galois_mul(0x0b, col[1]) ^ galois_mul(0x0d, col[2]) ^ galois_mul(0x09, col[3])
            state[i*4 + 1] = galois_mul(0x09, col[0]) ^ galois_mul(0x0e, col[1]) ^ galois_mul(0x0b, col[2]) ^ galois_mul(0x0d, col[3])
            state[i*4 + 2] = galois_mul(0x0d, col[0]) ^ galois_mul(0x09, col[1]) ^ galois_mul(0x0e, col[2]) ^ galois_mul(0x0b, col[3])
            state[i*4 + 3] = galois_mul(0x0b, col[0]) ^ galois_mul(0x0d, col[1]) ^ galois_mul(0x09, col[2]) ^ galois_mul(0x0e, col[3])

    def add_round_key(state, round_num):
        rk = pure_aes.round_keys[round_num*16:(round_num+1)*16]
        for i in range(16):
            state[i] ^= rk[i]

    def decrypt_block(block):
        state = list(block)
        add_round_key(state, 10)
        for r in range(9, 0, -1):
            inv_shift_rows(state)
            inv_sub_bytes(state)
            add_round_key(state, r)
            inv_mix_columns(state)
        inv_shift_rows(state)
        inv_sub_bytes(state)
        add_round_key(state, 0)
        return bytes(state)

    plaintext = b""
    prev_block = iv
    for i in range(0, len(ciphertext), 16):
        block = ciphertext[i:i+16]
        decrypted = decrypt_block(block)
        plaintext += bytes(x ^ y for x, y in zip(decrypted, prev_block))
        prev_block = block

    pad_len = plaintext[-1]
    return plaintext[:-pad_len]


def encrypt_password(password: str, target_dir: str = None) -> str:
    """
    毎回16バイトの暗号学的乱数IVを生成して先頭に付与し、AES-128-CBC + Base64で返す。
    """
    aes_key = _derive_aes_key(target_dir)
    iv = os.urandom(16)
    data = password.encode("utf-8")

    try:
        from cryptography.hazmat.primitives import padding
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

        padder = padding.PKCS7(128).padder()
        padded_data = padder.update(data) + padder.finalize()
        cipher = Cipher(algorithms.AES(aes_key), modes.CBC(iv))
        encryptor = cipher.encryptor()
        ciphertext = encryptor.update(padded_data) + encryptor.finalize()
        return base64.b64encode(iv + ciphertext).decode("utf-8")
    except ImportError:
        pass

    try:
        from Crypto.Cipher import AES
        from Crypto.Util.Padding import pad

        cipher = AES.new(aes_key, AES.MODE_CBC, iv)
        ciphertext = cipher.encrypt(pad(data, 16))
        return base64.b64encode(iv + ciphertext).decode("utf-8")
    except ImportError:
        pass

    pure_aes = PureAES128(aes_key)
    ciphertext = pure_aes.encrypt_cbc(data, iv)
    return base64.b64encode(iv + ciphertext).decode("utf-8")


def verify_encrypted_password(password: str, encrypted_b64: str, target_dir: str = None) -> bool:
    """
    暗号化されたパスワード（IV + Ciphertext）が Pico 側 wifi_manager.py と同じ仕様で復号できるか検証する。
    """
    try:
        aes_key = _derive_aes_key(target_dir)
        raw = base64.b64decode(encrypted_b64)
        if len(raw) < 32 or (len(raw) % 16) != 0:
            return False
        iv, ciphertext = raw[:16], raw[16:]
        decrypted = _decrypt_pure_aes128(aes_key, ciphertext, iv)
        return decrypted.decode("utf-8") == password
    except Exception as e:
        print(f"[verify] 暗号化/復号の相互チェックに失敗しました: {e}")
        return False


def get_latest_release_url(repo: str):
    url = f"https://api.github.com/repos/{repo}/releases/latest"
    req = urllib.request.Request(url, headers={"User-Agent": "mDNS-Proxy-Installer/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=15) as response:
            data = json.loads(response.read().decode("utf-8"))
            for asset in data.get("assets", []):
                if asset.get("name", "").endswith(".zip"):
                    return asset.get("browser_download_url")
            tag_name = data.get("tag_name")
            if tag_name:
                return f"https://github.com/{repo}/releases/download/{tag_name}/mdns_proxy-{tag_name}.zip"
    except Exception as e:
        print(f"GitHub APIからの最新リリース情報の取得に失敗しました: {e}")
    return f"https://github.com/{repo}/archive/refs/heads/main.zip"


def download_and_extract():
    if os.path.exists(os.path.join(LOCAL_REPO_ROOT, "src", "main.py")) and not os.environ.get("MDNS_PROXY_REPO"):
        print(f"[+] 同梱のローカルリポジトリソースを使用します: {LOCAL_REPO_ROOT}")
        if not os.path.exists(EXTRACT_DIR):
            os.makedirs(EXTRACT_DIR, exist_ok=True)
            shutil.copytree(os.path.join(LOCAL_REPO_ROOT, "src"), os.path.join(EXTRACT_DIR, "src"))
            for fname in ("system.ini", "search_hosts.ini"):
                src_f = os.path.join(LOCAL_REPO_ROOT, fname)
                if os.path.exists(src_f):
                    shutil.copy2(src_f, os.path.join(EXTRACT_DIR, fname))
        else:
            # src のみ最新同期し、設定編集済みの system.ini / search_hosts.ini / .wifi_key は保護する
            dst_src = os.path.join(EXTRACT_DIR, "src")
            if os.path.exists(dst_src):
                shutil.rmtree(dst_src)
            shutil.copytree(os.path.join(LOCAL_REPO_ROOT, "src"), dst_src)
        return True

    if os.path.exists(EXTRACT_DIR):
        choice = input(f"既に展開されたフォルダ '{EXTRACT_DIR}' が存在します。再ダウンロードして上書きしますか？ (y/N): ").strip().lower()
        if choice not in ["y", "yes"]:
            print("既存のフォルダを使用します。ダウンロードと展開をスキップします。")
            return True
        try:
            shutil.rmtree(EXTRACT_DIR)
        except Exception as e:
            print(f"フォルダの削除中にエラーが発生しました: {e}")

    repo = os.environ.get("MDNS_PROXY_REPO", "").strip()
    if not repo:
        print("エラー: リモートダウンロードには環境変数 MDNS_PROXY_REPO (<owner>/<repo>) の設定が必要です。")
        return False

    print("[1/2] ソースコードのダウンロードと展開...")
    zip_url = get_latest_release_url(repo)
    print(f"ダウンロード元: {zip_url}")
    zip_name = zip_url.split("/")[-1]
    if not zip_name.endswith(".zip"):
        zip_name = "mdns_proxy_latest.zip"
    zip_path = os.path.join(BASE_DIR, zip_name)

    try:
        urllib.request.urlretrieve(zip_url, zip_path)
        expected_sha = os.environ.get("MDNS_PROXY_ZIP_SHA256", "").strip().lower()
        if expected_sha:
            with open(zip_path, "rb") as zf:
                actual_sha = hashlib.sha256(zf.read()).hexdigest().lower()
            if actual_sha != expected_sha:
                os.remove(zip_path)
                print("エラー: ダウンロードしたZIPのSHA-256ハッシュが一致しません。")
                return False
    except Exception as e:
        print(f"ダウンロードに失敗しました: {e}")
        return False

    try:
        with zipfile.ZipFile(zip_path, "r") as zip_ref:
            zip_ref.extractall(EXTRACT_DIR)
        try:
            os.remove(zip_path)
        except OSError:
            pass
        return True
    except Exception as e:
        print(f"展開に失敗しました: {e}")
        return False


def find_target_dir():
    # 展開されたディレクトリを特定する
    if not os.path.exists(EXTRACT_DIR):
        return None
    
    # 展開ディレクトリ直下に system.ini や src がある場合（フラットな展開）
    if os.path.exists(os.path.join(EXTRACT_DIR, "system.ini")) or os.path.exists(os.path.join(EXTRACT_DIR, "src")):
        return EXTRACT_DIR

    dirs = [d for d in os.listdir(EXTRACT_DIR) if os.path.isdir(os.path.join(EXTRACT_DIR, d))]
    if dirs:
        # 最も mdns_proxy らしい名前のディレクトリを選択
        for d in dirs:
            if "mdns_proxy" in d:
                return os.path.join(EXTRACT_DIR, d)
        
        # db や src などの内部フォルダは除外してそれ以外のサブディレクトリを探す
        valid_dirs = [d for d in dirs if d not in ["db", "src", ".git", "__pycache__"]]
        if valid_dirs:
            return os.path.join(EXTRACT_DIR, valid_dirs[0])
            
        return os.path.join(EXTRACT_DIR, dirs[0])
    return None

def update_wifi_settings(target_dir):
    system_ini_path = os.path.join(target_dir, "system.ini")
    if not os.path.exists(system_ini_path):
        print(f"エラー: {system_ini_path} が見つかりません。先に準備を完了させてください。")
        return

    print("Picoのホスト名（mDNSベース名、例: mdns-pico）を設定します。")
    hostname = input("ホスト名を入力してください (スキップするにはEnter): ").strip()
    country_default = os.environ.get("MDNS_WIFI_COUNTRY", "JP").strip() or "JP"
    country = input(f"無線カントリーコードを入力してください (既定 {country_default}): ").strip() or country_default

    ssid = input("Wi-Fi SSIDを入力してください: ")
    password = input("Wi-Fi パスワードを入力してください: ")

    encoded_password = encrypt_password(password, target_dir=target_dir)
    if not verify_encrypted_password(password, encoded_password, target_dir=target_dir):
        print("エラー: Wi-Fiパスワード暗号化の整合性検証に失敗しました。")
        return

    try:
        with open(system_ini_path, "r", encoding="utf-8") as f:
            lines = f.readlines()

        new_lines = []
        has_hostname_field = any(line.strip().startswith("mdns_hostname =") for line in lines)
        has_country_field = any(line.strip().startswith("wifi_country =") for line in lines)
        inserted_hostname = False
        inserted_country = False

        for line in lines:
            stripped = line.strip()
            if stripped.startswith("wifi_ssid ="):
                if not has_country_field and not inserted_country:
                    new_lines.append(f"wifi_country = {country}\n")
                    inserted_country = True
                if not has_hostname_field and hostname and not inserted_hostname:
                    new_lines.append(f"mdns_hostname = {hostname}\n\n")
                    inserted_hostname = True
                new_lines.append(f"wifi_ssid = {ssid}\n")
            elif stripped.startswith("wifi_country ="):
                new_lines.append(f"wifi_country = {country}\n")
                inserted_country = True
            elif stripped.startswith("wifi_password =") or stripped.startswith("wifi_password_encrypted ="):
                new_lines.append(f"wifi_password_encrypted = {encoded_password}\n")
            elif stripped.startswith("mdns_hostname ="):
                new_lines.append(f"mdns_hostname = {hostname}\n" if hostname else line)
                inserted_hostname = True
            else:
                new_lines.append(line)

        if not inserted_country:
            new_lines.append(f"\nwifi_country = {country}\n")
        if hostname and not inserted_hostname:
            new_lines.append(f"\nmdns_hostname = {hostname}\n")

        with open(system_ini_path, "w", encoding="utf-8") as f:
            f.writelines(new_lines)

        print("system.ini の設定を更新しました。")
        if hostname:
            print(f"Hostname (mDNS): {hostname}")
        print(f"Country: {country}")
        print(f"SSID: {ssid}")
        print("Password: [AES-128-CBC (Random IV) 暗号化済み]")
    except Exception as e:
        print(f"system.ini の更新中にエラーが発生しました: {e}")


def check_and_install_mpremote():
    # mpremoteが利用可能かチェック
    try:
        subprocess.run(["mpremote", "version"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True)
        return True
    except (subprocess.CalledProcessError, FileNotFoundError):
        print("mpremote が見つかりません。pipでのインストールを試みます...")
        try:
            subprocess.run([sys.executable, "-m", "pip", "install", "mpremote"], check=True)
            return True
        except subprocess.CalledProcessError:
            print("mpremote のインストールに失敗しました。Python環境とインターネット接続を確認してください。")
            return False

PICO_PORT = None

def run_mpremote(args, **kwargs):
    # PICO_PORT が特定されている場合は connect <port> を自動挿入して実行する
    cmd = ["mpremote"]
    if PICO_PORT and PICO_PORT != "auto":
        cmd.extend(["connect", PICO_PORT])
    cmd.extend(args)
    return subprocess.run(cmd, **kwargs)

def check_pico_connection():
    global PICO_PORT
    if not check_and_install_mpremote():
        return False
    
    print("Raspberry Pi Pico W の接続を確認しています...")
    try:
        # mpremote devs を実行して接続機器を取得
        result = subprocess.run(["mpremote", "devs"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, check=True)
        output = result.stdout
        
        # 各行を解析してポート名を取得
        for line in output.splitlines():
            line_str = line.strip()
            if not line_str:
                continue
            # PicoのUSB VendorID:ProductID(2e8a:0005 等) や 'Raspberry Pi' 'Pico' を探す
            if "2e8a:" in line_str or "Raspberry Pi" in line_str or "Pico" in line_str:
                parts = line_str.split()
                if parts:
                    PICO_PORT = parts[0]
                    print(f"Raspberry Pi Pico W を検出しました (ポート: {PICO_PORT})")
                    return True
        
        # デバイス一覧から見つからない場合でも、直接接続できるか試行する
        test_run = subprocess.run(["mpremote", "exec", "import sys; print(sys.platform)"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=5)
        if test_run.returncode == 0 and "rp2" in test_run.stdout:
            PICO_PORT = "auto"
            print("Raspberry Pi Pico W を検出しました（応答確認成功）。")
            return True
            
        print("【警告】Raspberry Pi Pico W が検出されませんでした。USBケーブルで接続されているか、またMicroPythonが書き込み済みか確認してください。")
        PICO_PORT = None
        return False
    except Exception as e:
        print(f"Picoの接続確認中にエラーが発生しました: {e}")
        PICO_PORT = None
        return False

def _sync_wifi_key_to_pico(target_dir):
    secret = _get_or_create_wifi_secret(target_dir)
    key_script = (
        "with open('.wifi_key', 'w') as f:\n"
        f"    f.write({repr(secret)} + '\\n')\n"
    )
    run_mpremote(["exec", key_script], stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True)


def test_wifi_on_pico(ssid: str, encrypted_password_b64: str, target_dir: str = None, country: str = "JP", timeout: int = 20):
    """
    Pico W上でWPA3/WPA2両対応のWi-Fi接続テストを実行する。
    """
    if not check_pico_connection():
        print("Pico Wが接続されていないため、Wi-Fi接続テストをスキップします。")
        return False

    try:
        _sync_wifi_key_to_pico(target_dir)
    except Exception as e:
        print(f"  [Wi-Fi鍵同期エラー] {e}")
        return False

    test_script = f"""
import binascii
import network
import time
import ucryptolib
try:
    import hashlib as _hl
except ImportError:
    import uhashlib as _hl

SSID = {repr(ssid)}
PASS_ENC = {repr(encrypted_password_b64)}
COUNTRY = {repr(country)}

with open('.wifi_key', 'r') as f:
    secret = f.read().strip()
key = _hl.sha256(secret.encode('utf-8')).digest()[:16]
raw = binascii.a2b_base64(PASS_ENC.strip())
iv, ct = raw[:16], raw[16:]
pt = ucryptolib.aes(key, 2, iv).decrypt(ct)
pad_len = pt[-1]
decoded = pt[:-pad_len].decode('utf-8')

if COUNTRY and hasattr(network, 'country'):
    try:
        network.country(COUNTRY)
    except Exception:
        pass

wlan = network.WLAN(network.STA_IF)
wlan.active(False)
time.sleep(1)
wlan.active(True)
try:
    wlan.config(pm=0xa11140)
except Exception:
    pass
time.sleep(1)

modes = []
if hasattr(wlan, 'SEC_WPA2_WPA3'):
    modes.append(('SEC_WPA2_WPA3', {{'security': wlan.SEC_WPA2_WPA3}}))
if hasattr(wlan, 'SEC_WPA3'):
    modes.append(('SEC_WPA3', {{'security': wlan.SEC_WPA3}}))
modes.append(('DEFAULT_WPA2', {{}}))

for m_name, kw in modes:
    try:
        wlan.disconnect()
        time.sleep(0.5)
    except Exception:
        pass
    try:
        wlan.connect(SSID, decoded, **kw)
    except TypeError:
        wlan.connect(SSID, decoded)
    waited = 0
    while not wlan.isconnected() and waited < {timeout}:
        if wlan.status() < 0:
            break
        time.sleep(0.5)
        waited += 0.5
    if wlan.isconnected():
        print('WIFI_OK:', wlan.ifconfig()[0], m_name)
        break
else:
    print('WIFI_FAIL')
"""
    print("Pico W上でWi-Fi接続テスト（WPA3/WPA2対応）を実行しています...")
    try:
        result = run_mpremote(["exec", test_script], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        output = result.stdout + result.stderr
        if "WIFI_OK:" in output:
            info = output.split("WIFI_OK:")[1].strip().splitlines()[0]
            print(f"  [Wi-Fi接続テスト成功] Pico W: {info}")
            return True
        print("  [Wi-Fi接続テスト失敗] Pico WはWi-Fiに接続できませんでした。")
        return False
    except Exception as e:
        print(f"  [Wi-Fi接続テストエラー] {e}")
        return False


def upload_to_pico(target_dir):
    if not check_pico_connection():
        return

    src_dir = os.path.join(target_dir, "src")
    system_ini_path = os.path.join(target_dir, "system.ini")
    search_hosts_path = os.path.join(target_dir, "search_hosts.ini")

    if not os.path.exists(src_dir):
        print(f"エラー: {src_dir} が存在しません。")
        return

    print("Raspberry Pi Pico Wにファイルを転送しています...")
    py_files = glob.glob(os.path.join(src_dir, "**", "*.py"), recursive=True)

    try:
        for py_file in py_files:
            rel_path = os.path.relpath(py_file, src_dir)
            remote_path = rel_path.replace(os.sep, "/")
            remote_dir = os.path.dirname(remote_path)
            if remote_dir:
                run_mpremote(["fs", "mkdir", remote_dir], stderr=subprocess.PIPE)
            print(f"転送中: {py_file} -> :{remote_path}")
            run_mpremote(["fs", "cp", py_file, f":{remote_path}"], check=True)

        for ini_file in [system_ini_path, search_hosts_path]:
            if os.path.exists(ini_file):
                filename = os.path.basename(ini_file)
                print(f"転送中: {ini_file} -> :{filename}")
                run_mpremote(["fs", "cp", ini_file, f":{filename}"], check=True)
            else:
                print(f"警告: {ini_file} が見つかりません。転送をスキップします。")

        _sync_wifi_key_to_pico(target_dir)
        print("転送中: Wi-Fi復号鍵 -> :.wifi_key")
        print("アップロードが完了しました！")
    except subprocess.CalledProcessError as e:
        print(f"\n[エラー] ファイル転送中にエラーが発生しました: {e}")
        print("\n" + "=" * 60)
        print("【トラブルシューティング：転送エラーへの対策】")
        print("Raspberry Pi Pico W のシリアルポートが他プロセスに占有されていないか確認してください。")
        print("=" * 60 + "\n")
    except Exception as e:
        print(f"予期しないエラーが発生しました: {e}")


def main():
    print("=============================================")
    print(" mDNS-Proxy-RasPiPicoW-Installer")
    print("=============================================")

    # 起動時に無条件で最新版をダウンロードして展開
    if not download_and_extract():
        print("最新版のダウンロードまたは展開に失敗したため、処理を中断します。")
        return

    target_dir = find_target_dir()
    if not target_dir:
        print("展開ディレクトリの特定に失敗したため、処理を中断します。")
        return

    # 起動時に前提としてPico Wの接続状態を確認して表示
    pico_connected = check_pico_connection()
    if not pico_connected:
        print("\n※ Raspberry Pi Pico W が接続されていないようです。")
        print("無線LAN設定(1番)はオフラインで行えますが、Pico Wにアップロードする(2番)前に必ずUSB接続してください。\n")

    while True:
        print("\n--- メニュー ---")
        print("1) 無線LANの設定")
        print("2) mdns_proxyのアップロード")
        print("3) Wi-Fi接続テスト（Pico W上で実行）")
        print("q) 終了")
        
        choice = input("メニュー番号を選択してください: ").strip().lower()
        
        if choice == "1":
            update_wifi_settings(target_dir)
        elif choice == "2":
            upload_to_pico(target_dir)
        elif choice == "3":
            system_ini_path = os.path.join(target_dir, "system.ini")
            test_ssid = None
            test_pass = None
            test_country = os.environ.get("MDNS_WIFI_COUNTRY", "JP").strip() or "JP"
            if os.path.exists(system_ini_path):
                try:
                    with open(system_ini_path, "r", encoding="utf-8") as f:
                        for line in f:
                            line = line.strip()
                            if line.startswith("wifi_ssid ="):
                                test_ssid = line.split("=", 1)[1].strip()
                            elif line.startswith("wifi_password_encrypted ="):
                                test_pass = line.split("=", 1)[1].strip()
                            elif line.startswith("wifi_country ="):
                                val_c = line.split("=", 1)[1].strip()
                                if val_c:
                                    test_country = val_c
                except Exception:
                    pass
            if test_ssid and test_pass:
                test_wifi_on_pico(test_ssid, test_pass, target_dir=target_dir, country=test_country)
            else:
                print("Wi-Fi設定が未入力です。先に「1) 無線LANの設定」を行ってください。")

        elif choice in ["q", "quit", "exit"]:
            print("プログラムを終了します。")
            break
        else:
            print("無効な選択です。もう一度入力してください。")

if __name__ == "__main__":
    main()
