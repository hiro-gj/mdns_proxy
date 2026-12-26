#!/bin/bash

# mDNS-Proxy-Ubuntu-Installer.sh
# mDNS Proxy 自動インストールスクリプト (Ubuntu 24.04向け)
# 実行時は環境変数 MDNS_PROXY_REPO="<owner>/<repo>" を指定するか、ローカルZIP/リポジトリ同梱環境から実行してください。

set -euo pipefail

INSTALL_DIR="${MDNS_PROXY_INSTALL_DIR:-/opt/mdns_proxy}"
MDNS_DOMAIN_LABEL="${MDNS_DOMAIN:-local}"
SERVICE_FILE="/etc/systemd/system/mdns_proxy.service"
ENV_FILE="/etc/default/mdns_proxy"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT_CANDIDATE="$(cd "$SCRIPT_DIR/../.." 2>/dev/null && pwd || true)"

echo "=== mDNS Proxy Installer ==="

echo "[1/4] パッケージの更新と必要なツールのインストール..."
sudo apt -y update
sudo apt -y install python3 python3-pip unzip curl jq

echo "[+] /etc/mdns.allow および /etc/nsswitch.conf の設定状態を確認しています..."
MDNS_ALLOW="/etc/mdns.allow"
DOMAIN_ENTRY=".${MDNS_DOMAIN_LABEL#.}"
DOMAIN_ENTRY_DOT="${DOMAIN_ENTRY%.}."
if [ ! -f "$MDNS_ALLOW" ]; then
    echo "[+] $MDNS_ALLOW を作成し、${DOMAIN_ENTRY} 設定を追加します..."
    sudo bash -c "printf '%s\n%s\n' '$DOMAIN_ENTRY' '$DOMAIN_ENTRY_DOT' > '$MDNS_ALLOW'"
else
    if ! grep -Fxq "$DOMAIN_ENTRY" "$MDNS_ALLOW" && ! grep -Fxq "$DOMAIN_ENTRY_DOT" "$MDNS_ALLOW"; then
        echo "[+] $MDNS_ALLOW に ${DOMAIN_ENTRY} 設定を追加します..."
        sudo bash -c "printf '%s\n%s\n' '$DOMAIN_ENTRY' '$DOMAIN_ENTRY_DOT' >> '$MDNS_ALLOW'"
    else
        echo "[+] $MDNS_ALLOW に既に ${DOMAIN_ENTRY} 設定が存在します。"
    fi
fi

NSSWITCH="/etc/nsswitch.conf"
if [ -f "$NSSWITCH" ]; then
    if grep -q "mdns4_minimal" "$NSSWITCH"; then
        echo "[+] $NSSWITCH の hosts 設定を mdns4_minimal から mdns4 へ変更しています..."
        sudo sed -i 's/mdns4_minimal \[NOTFOUND=return\]/mdns4/g' "$NSSWITCH"
        sudo sed -i 's/mdns_minimal \[NOTFOUND=return\]/mdns/g' "$NSSWITCH"
    fi
fi

echo "[2/4] ソースコードの取得と展開..."
TMP_DIR="$(mktemp -d)"
cleanup_tmp() {
    rm -rf "$TMP_DIR"
}
trap cleanup_tmp EXIT
ORIGINAL_PWD="$(pwd)"

LOCAL_ZIP=""
for f in "$ORIGINAL_PWD"/mdns_proxy-*.zip "$ORIGINAL_PWD"/mdns-proxy-*.zip; do
    if [ -f "$f" ]; then
        LOCAL_ZIP="$f"
        break
    fi
done

if [ -n "$LOCAL_ZIP" ]; then
    echo "[+] ローカルZIPファイルを使用します: $(basename "$LOCAL_ZIP")"
    cp "$LOCAL_ZIP" "$TMP_DIR/mdns_proxy.zip"
    if [ -n "${MDNS_PROXY_ZIP_SHA256:-}" ]; then
        echo "${MDNS_PROXY_ZIP_SHA256}  $TMP_DIR/mdns_proxy.zip" | sha256sum -c -
    fi
    cd "$TMP_DIR"
    unzip -q mdns_proxy.zip
elif [ -n "$REPO_ROOT_CANDIDATE" ] && [ -d "$REPO_ROOT_CANDIDATE/src" ] && [ -f "$REPO_ROOT_CANDIDATE/src/main.py" ]; then
    echo "[+] 同梱のローカルリポジトリソースを使用します: $REPO_ROOT_CANDIDATE"
    cp -r "$REPO_ROOT_CANDIDATE/src" "$TMP_DIR/src"
    [ -f "$REPO_ROOT_CANDIDATE/system.ini" ] && cp "$REPO_ROOT_CANDIDATE/system.ini" "$TMP_DIR/system.ini"
    [ -f "$REPO_ROOT_CANDIDATE/search_hosts.ini" ] && cp "$REPO_ROOT_CANDIDATE/search_hosts.ini" "$TMP_DIR/search_hosts.ini"
    [ -f "$REPO_ROOT_CANDIDATE/LICENSE" ] && cp "$REPO_ROOT_CANDIDATE/LICENSE" "$TMP_DIR/LICENSE"
    cd "$TMP_DIR"
else
    REPO="${MDNS_PROXY_REPO:?環境変数 MDNS_PROXY_REPO (owner/repo) を設定してください}"
    echo "[+] GitHub リポジトリ (${REPO}) から最新リリースをダウンロードします..."
    RELEASE_JSON="$(curl -fsSL "https://api.github.com/repos/${REPO}/releases/latest" || echo "{}")"
    ZIP_URL="$(echo "$RELEASE_JSON" | jq -r '.assets[]? | select(.name | endswith(".zip")) | .browser_download_url' | head -n 1)"

    if [ -z "$ZIP_URL" ] || [ "$ZIP_URL" = "null" ]; then
        TAG_NAME="$(echo "$RELEASE_JSON" | jq -r '.tag_name // empty')"
        if [ -n "$TAG_NAME" ]; then
            ZIP_URL="https://github.com/${REPO}/releases/download/${TAG_NAME}/mdns_proxy-${TAG_NAME}.zip"
        else
            ZIP_URL="https://github.com/${REPO}/archive/refs/heads/main.zip"
        fi
    fi

    curl -fL -o "$TMP_DIR/mdns_proxy.zip" "$ZIP_URL"
    if [ -n "${MDNS_PROXY_ZIP_SHA256:-}" ]; then
        echo "${MDNS_PROXY_ZIP_SHA256}  $TMP_DIR/mdns_proxy.zip" | sha256sum -c -
    fi
    cd "$TMP_DIR"
    unzip -q mdns_proxy.zip
fi


# インストール先の作成
sudo mkdir -p "$INSTALL_DIR"

# 展開されたファイルの構造を自動判定してコピー
# （既存の設定ファイル *.ini や DB ファイルを保護し、差分更新・上書き保護を実施）
SRC_BASE="."
if [ ! -d "src" ]; then
  EXTRACTED_DIR=$(ls -d */ | grep -v "mdns_proxy.zip" | head -n 1)
  if [ -n "$EXTRACTED_DIR" ] && [ -d "${EXTRACTED_DIR}src" ]; then
    SRC_BASE="${EXTRACTED_DIR}"
  else
    echo "[-] ソースコード(srcディレクトリ)が見つかりませんでした。展開に失敗した可能性があります。"
    exit 1
  fi
fi

echo "[+] プログラム本体(src)のコピー..."
if [ "$SRC_BASE" = "." ]; then
  sudo cp -r src "$INSTALL_DIR/"
else
  sudo cp -r "${SRC_BASE}src" "$INSTALL_DIR/"
fi

echo "[+] 設定ファイルおよびデータベースの差分チェック..."
# system.ini が既存の場合は上書きせず、無ければコピー
if [ -f "$INSTALL_DIR/system.ini" ]; then
  echo "[*] 既存の $INSTALL_DIR/system.ini を保持します（上書きしません）。"
  if [ "$SRC_BASE" = "." ]; then
    [ -f "system.ini" ] && sudo cp "system.ini" "$INSTALL_DIR/system.ini.sample"
  else
    [ -f "${SRC_BASE}system.ini" ] && sudo cp "${SRC_BASE}system.ini" "$INSTALL_DIR/system.ini.sample"
  fi
else
  if [ "$SRC_BASE" = "." ]; then
    [ -f "system.ini" ] && sudo cp "system.ini" "$INSTALL_DIR/system.ini"
  else
    [ -f "${SRC_BASE}system.ini" ] && sudo cp "${SRC_BASE}system.ini" "$INSTALL_DIR/system.ini"
  fi
fi

# search_hosts.ini が既存の場合は上書きせず、無ければコピー
if [ -f "$INSTALL_DIR/search_hosts.ini" ]; then
  echo "[*] 既存の $INSTALL_DIR/search_hosts.ini を保持します（上書きしません）。"
  if [ "$SRC_BASE" = "." ]; then
    [ -f "search_hosts.ini" ] && sudo cp "search_hosts.ini" "$INSTALL_DIR/search_hosts.ini.sample"
  else
    [ -f "${SRC_BASE}search_hosts.ini" ] && sudo cp "${SRC_BASE}search_hosts.ini" "$INSTALL_DIR/search_hosts.ini.sample"
  fi
else
  if [ "$SRC_BASE" = "." ]; then
    [ -f "search_hosts.ini" ] && sudo cp "search_hosts.ini" "$INSTALL_DIR/search_hosts.ini"
  else
    [ -f "${SRC_BASE}search_hosts.ini" ] && sudo cp "${SRC_BASE}search_hosts.ini" "$INSTALL_DIR/search_hosts.ini"
  fi
fi

# その他ルート直下の補助ファイル（LICENSE, README.md 等）の更新コピー
SRC_FILES_PATH="$SRC_BASE"
if [ "$SRC_BASE" = "." ]; then
  SRC_FILES_PATH="./"
fi
for f in ${SRC_FILES_PATH}*; do
  filename=$(basename "$f")
  if [ "$filename" != "src" ] && [ "$filename" != "db" ] && [ "$filename" != "system.ini" ] && [ "$filename" != "search_hosts.ini" ] && [ "$filename" != "mdns_proxy.zip" ]; then
    if [ -f "$f" ]; then
      sudo cp "$f" "$INSTALL_DIR/"
    fi
  fi
done

# Linux環境では不要なPico用ポリフィルファイルを削除
echo "[+] Linux環境向けにPico用ポリフィルファイルを削除します..."
sudo rm -f "$INSTALL_DIR/src/sqlite3.py"
sudo rm -f "$INSTALL_DIR/src/threading.py"
sudo rm -f "$INSTALL_DIR/src/uuid.py"
sudo rm -f "$INSTALL_DIR/src/socketserver.py"
sudo rm -f "$INSTALL_DIR/src/contextlib.py"
sudo rm -f "$INSTALL_DIR/src/subprocess.py"
sudo rm -f "$INSTALL_DIR/src/ipaddress.py"
sudo rm -f "$INSTALL_DIR/src/os.py"
sudo rm -rf "$INSTALL_DIR/src/http"
sudo rm -rf "$INSTALL_DIR/src/urllib"

# 最小権限の原則に基づきディレクトリ・DB権限を設定 (750 / 640)
sudo mkdir -p "$INSTALL_DIR/db" "$INSTALL_DIR/log"
sudo chmod 750 "$INSTALL_DIR/db" "$INSTALL_DIR/log"
if [ -f "$INSTALL_DIR/db/mdns_proxy.sqlite3" ]; then
    sudo chmod 640 "$INSTALL_DIR/db/mdns_proxy.sqlite3"
fi

if [ ! -f "$ENV_FILE" ]; then
    echo "[+] 環境変数ファイル ($ENV_FILE) を作成しています..."
    sudo bash -c "cat > '$ENV_FILE'" << 'EOF'
# mDNS Proxy Environment Configuration
# プロキシ間HMAC認証用の共有シークレット（全プロキシで同一のランダム文字列を設定推奨）
# MDNS_PROXY_SHARED_SECRET=
# mDNS対象ドメインラベル（デフォルト: local）
# MDNS_DOMAIN=local
EOF
    sudo chmod 600 "$ENV_FILE"
fi

cd "$ORIGINAL_PWD"

echo "[3/4] systemdサービスファイルの作成..."
sudo bash -c "cat > '$SERVICE_FILE'" << EOF
[Unit]
Description=mDNS Proxy Service
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=root
WorkingDirectory=${INSTALL_DIR}
EnvironmentFile=-${ENV_FILE}
ExecStart=/usr/bin/python3 ${INSTALL_DIR}/src/main.py --daemon
Restart=always
RestartSec=5
NoNewPrivileges=yes
ProtectSystem=strict
ReadWritePaths=${INSTALL_DIR}

[Install]
WantedBy=multi-user.target
EOF

echo "[4/4] systemdデーモンのリロード..."
sudo systemctl daemon-reload

echo "=== インストール完了 ==="
echo "インストール先: $INSTALL_DIR"
echo "環境変数設定: $ENV_FILE"
echo "手動起動(対話メニュー): sudo python3 $INSTALL_DIR/src/main.py --cli"
echo "サービスファイル: $SERVICE_FILE"
echo ""
echo "※ サービスの起動は手動で行ってください。"
echo "自動起動の有効化と起動コマンド："
echo "sudo systemctl enable mdns_proxy.service"
echo "sudo systemctl start mdns_proxy.service"
